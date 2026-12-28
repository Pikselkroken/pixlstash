"""Containment of stored paths before they reach a destructive operation (#776).

A snapshot's ``relative_path`` and a ``Picture.file_path`` are database values.
A wrong one, written by a faulty import or a bug, previously reached an
unattended ``os.remove``. These tests assert BOTH directions at every sink that
deletes or overwrites:

- a stored path that escapes the vault root is refused at snapshot delete, GFS
  retention and the scrapheap purge, and a fabricated sidecar column cannot
  redirect a write; and
- ordinary in-root paths are still deleted and written, and a picture under a
  reference folder OUTSIDE the image root is still purged, because
  over-blocking a delete strands files and is its own regression.

Reads are contained too, against the same roots: a restored archive can carry a
picture row naming any file on disk, and the serve route would stream it to a
holder of that picture's scope. The roots a picture may live under are the
library folder and the validated reference folders, followed through symlinks,
so a false refusal is limited to a file that really lies outside them.
"""

import base64
import builtins
import contextlib
import errno
import json
import logging
import ntpath
import os
import shutil
import subprocess
import tempfile
import threading
import time
import types
import zipfile
from io import BytesIO
from pathlib import Path
from datetime import datetime, timedelta, timezone

import cv2
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from PIL.PngImagePlugin import PngInfo
from sqlmodel import delete, select

import pixlstash.vault as vault_module
from pixlstash.db_models import (
    Character,
    CharacterProjectMember,
    Face,
    Picture,
    PictureProjectMember,
    PictureSet,
    PictureSetMember,
    PictureSetProjectMember,
    Tag,
)
from pixlstash.db_models.project import Project
from pixlstash.db_models.reference_folder import ReferenceFolder, ReferenceFolderStatus
from pixlstash.db_models.snapshot import Snapshot
from pixlstash.event_types import EventType
from pixlstash.hub import bootstrap as hub_bootstrap
from pixlstash.hub import registry as hub_registry
from pixlstash.routes.pictures import _misc, _thumbnails
from pixlstash.server import Server
from pixlstash.services import folder_structure_commit_service, share_service
from pixlstash.services.operation_log_service import apply_orientation
from pixlstash.tasks import reference_folder_scan_task
from pixlstash.tasks.missing_thumbnail_finder import MissingThumbnailFinder
from pixlstash.tasks.base_task import TaskStatus
from pixlstash.tasks.anomaly_region_task import (
    AnomalyRegionOutcome,
    AnomalyRegionResult,
)
from pixlstash.tasks.missing_file_purge_task import MissingFilePurgeTask
from pixlstash.tasks.reference_folder_scan_finder import ReferenceFolderScanFinder
from pixlstash.tasks.reference_folder_scan_task import ReferenceFolderScanTask
from pixlstash.tasks.missing_watch_folder_import_finder import (
    watch_folder_overlap_roots,
)
from pixlstash.services.scrapheap_service import (
    remove_picture_files,
    remove_picture_files_and_reconcile_ledger,
)
from pixlstash.utils.library_layout import DEFAULT_LAYOUT, format_layout
from pixlstash.utils.library_roots import watch_and_reference_folders
from pixlstash.utils.path_mapper import PathMapper
from pixlstash.utils.path_utils import LibraryRootsUnavailable
from pixlstash.utils.caption_file_utils import SIDECAR_TYPE_TAGS, writeback_path
from pixlstash.utils.image_processing import ffmpeg_utils
from pixlstash.utils.image_processing.image_utils import (
    ORIENTED_CACHE_SUFFIX,
    WATERMARK_CACHE_SUFFIX,
)
from pixlstash.utils.image_processing.orientation import read_orientation
from pixlstash.utils.media_files import has_hidden_component
from pixlstash.utils.image_processing.image_utils import ImageUtils
from pixlstash.utils import reference_folder_validator
from pixlstash.utils.path_utils import (
    lexically_within,
    path_is_within,
    real_path,
    strip_windows_namespace,
)
from pixlstash.utils.reference_folder_validator import (
    canonical_path,
    own_folder_refusal,
    validate_reference_folder_accessible,
    validate_reference_folder_path,
    validate_reference_root,
    whole_disk_refusal,
)
from pixlstash.utils.service.caption_utils import sync_picture_sidecar
from tests.utils import bearer_client, mint_read_token, named_pipe


@pytest.fixture(scope="module")
def server():
    with tempfile.TemporaryDirectory() as tmp:
        config_path = os.path.join(tmp, "server-config.json")
        with open(config_path, "w") as fh:
            json.dump({"disable_background_workers": True}, fh)
        with Server(server_config_path=config_path) as srv:
            yield srv


@pytest.fixture(autouse=True)
def clean_db(server):
    def _wipe(session):
        session.exec(delete(Snapshot))
        session.exec(delete(Picture))
        session.exec(delete(ReferenceFolder))
        session.commit()

    def _forget_lookups():
        # Looked up through ``os``, which some tests here replace.
        reference_folder_validator._system_folder_keys.cache_clear()
        server.vault._own_folder_cache = None
        server.vault._root_checks = (None, {})
        server.vault._root_keys = {}

    _forget_lookups()
    server.vault.db.run_task(_wipe)
    yield
    _forget_lookups()
    server.vault.db.run_task(_wipe)


def _add_reference_folder(server, folder: str) -> int:
    def _do(session):
        rf = ReferenceFolder(
            folder=folder, label="ext", status=ReferenceFolderStatus.ACTIVE
        )
        session.add(rf)
        session.commit()
        return rf.id

    return server.vault.db.run_task(_do)


def _write_png(path: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    Image.new("RGB", (8, 8), (200, 30, 30)).save(path, format="PNG")


# ---------------------------------------------------------------------------
# path_is_within
# ---------------------------------------------------------------------------


def test_path_is_within_accepts_containment_and_refuses_escape(tmp_path):
    base = str(tmp_path / "root")
    os.makedirs(base)
    assert path_is_within(os.path.join(base, "a", "b.png"), base)
    assert path_is_within(base, base)
    assert not path_is_within(str(tmp_path / "elsewhere.png"), base)
    assert not path_is_within(os.path.join(base, "..", "escape.png"), base)
    # An empty side is never contained, rather than matching everything.
    assert not path_is_within("", base)
    assert not path_is_within(str(tmp_path / "x.png"), "")


def test_path_is_within_follows_a_symlinked_root(tmp_path):
    real = tmp_path / "real-root"
    real.mkdir()
    link = tmp_path / "linked-root"
    try:
        link.symlink_to(real, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available here")
    # The same directory spelled through its alias is still contained.
    assert path_is_within(str(real / "pic.png"), str(link))


_EXTENDED = "\\\\?\\"


@pytest.mark.parametrize(
    "given, first, expected",
    [
        # Missing, on a drive and on a share: the plain spelling, resolved again.
        (
            "C:\\lib\\new\\x.bin",
            _EXTENDED + "C:\\lib\\new\\x.bin",
            "again C:\\lib\\new\\x.bin",
        ),
        (
            "\\\\host\\share\\new\\x.bin",
            _EXTENDED + "UNC\\host\\share\\new\\x.bin",
            "again \\\\host\\share\\new\\x.bin",
        ),
        # A volume GUID path has no plain spelling to fall back to.
        (
            "C:\\mnt\\x.bin",
            _EXTENDED + "Volume{00000000-0000-0000-0000-000000000000}\\x.bin",
            _EXTENDED + "Volume{00000000-0000-0000-0000-000000000000}\\x.bin",
        ),
        # A prefix the caller wrote, in either slash, is theirs to keep.
        (
            "//?/C:/lib/x.bin",
            _EXTENDED + "C:\\lib\\x.bin",
            _EXTENDED + "C:\\lib\\x.bin",
        ),
        # Nothing was added.
        ("C:\\lib\\x.bin", "C:\\lib\\x.bin", "C:\\lib\\x.bin"),
    ],
    ids=["drive", "share", "volume-guid", "given", "none-added"],
)
def test_real_path_drops_only_a_prefix_realpath_added(
    given, first, expected, monkeypatch
):
    """Wrong if a missing path keeps the extended-length prefix CPython's
    Windows realpath leaves on it when a folder is made mid-call: ``commonpath``
    then refuses to compare it with a plain root and the path reads as outside
    it. Wrong too if the plain spelling is returned unresolved: a folder made in
    between as a junction would be compared by its own name."""
    answers = iter([first])
    with monkeypatch.context() as patched:
        patched.setattr(os, "name", "nt")
        patched.setattr(
            os.path, "realpath", lambda path: next(answers, f"again {path}")
        )
        resolved = real_path(given)
    assert resolved == expected


@pytest.mark.parametrize(
    "given, plain",
    [
        (_EXTENDED + "C:\\Lib\\x", "C:\\Lib\\x"),
        ("//?/c:/Lib/x", "c:\\Lib\\x"),
        ("\\\\.\\C:\\Lib", "C:\\Lib"),
        (_EXTENDED + "UNC\\host\\share\\a", "\\\\host\\share\\a"),
        ("//./unc/host/share", "\\\\host\\share"),
        # The prefix on a bare drive names its root, not its working folder.
        (_EXTENDED + "C:", "C:\\"),
        # No plain spelling: kept as given.
        (_EXTENDED + "Volume{00000000-0000-0000-0000-000000000000}\\x",) * 2,
        (_EXTENDED + "GLOBALROOT\\Device\\x",) * 2,
        ("\\\\.\\PhysicalDrive0",) * 2,
        # Already plain.
        ("C:\\Lib", "C:\\Lib"),
        ("\\\\host\\share", "\\\\host\\share"),
    ],
)
def test_strip_windows_namespace_gives_the_plain_spelling(given, plain):
    assert strip_windows_namespace(given) == plain


def _as_windows(patched):
    """Make ``os`` answer as on Windows for the code under test."""
    patched.setattr(os, "name", "nt")
    patched.setattr(os, "path", ntpath)
    # Windows' realpath keeps a prefix the caller wrote; this stands in for it.
    patched.setattr(ntpath, "realpath", ntpath.normpath)


@pytest.mark.parametrize(
    "path, base, within",
    [
        (_EXTENDED + "C:\\Lib", "C:\\Lib", True),
        (_EXTENDED + "C:\\Lib\\watch", "c:\\lib", True),
        ("C:\\Lib", _EXTENDED + "C:\\Lib", True),
        ("C:\\Lib\\watch", "//?/C:/Lib", True),
        (_EXTENDED + "UNC\\nas\\share\\lib\\in", "\\\\nas\\share\\lib", True),
        # Controls: the prefix must not make a different folder match.
        (_EXTENDED + "C:\\Other", "C:\\Lib", False),
        (_EXTENDED + "D:\\Lib", "C:\\Lib", False),
        (_EXTENDED + "C:\\Library", "C:\\Lib", False),
        (
            _EXTENDED + "Volume{00000000-0000-0000-0000-000000000000}\\Lib",
            "C:\\Lib",
            False,
        ),
    ],
)
def test_path_is_within_sees_through_a_windows_namespace_prefix(
    path, base, within, monkeypatch
):
    """Wrong if ``\\\\?\\C:\\Lib`` is not within ``C:\\Lib``: ``commonpath``
    read the prefix as another drive, so the overlap guard let a watch folder
    with "delete after import" sit over the library folder (#1223)."""
    with monkeypatch.context() as patched:
        _as_windows(patched)
        answer = path_is_within(path, base)
    assert answer is within


def test_the_hub_sees_a_prefixed_folder_overlap_a_library(monkeypatch):
    """Wrong if a library or a watch folder spelled with ``\\\\?\\`` passes the
    hub's overlap checks against the same folder spelled plainly."""
    with monkeypatch.context() as patched:
        _as_windows(patched)
        within = hub_registry._is_within(_EXTENDED + "C:\\Lib\\in", "C:\\Lib")
        contains = hub_registry._is_within("C:\\Lib\\in", _EXTENDED + "C:\\Lib")
        apart = hub_registry._is_within(_EXTENDED + "C:\\Other", "C:\\Lib")
        overlap = hub_bootstrap._folders_overlap(_EXTENDED + "C:\\Lib", "c:\\lib")
        no_overlap = hub_bootstrap._folders_overlap(_EXTENDED + "C:\\Other", "C:\\Lib")
    assert (within, contains, apart) == (True, True, False)
    assert (overlap, no_overlap) == (True, False)


@pytest.mark.skipif(os.name != "nt", reason="the real Windows path resolution")
def test_path_is_within_a_real_prefixed_folder_on_windows(tmp_path):
    library = tmp_path / "library"
    (library / "watch").mkdir(parents=True)
    prefixed = _EXTENDED + str(library / "watch")
    assert path_is_within(prefixed, str(library))
    assert path_is_within(str(library / "watch"), _EXTENDED + str(library))
    assert not path_is_within(_EXTENDED + str(tmp_path), str(library))


def test_blocklist_refuses_a_symlink_pointing_into_a_restricted_directory(tmp_path):
    """A link the caller owns must not launder a blocked target past the check.

    The blocklist compares literal strings, so before this was resolved the
    link's own path matched no entry and the route behind the check went on to
    operate on the target. Every caller that passed the string it was given -
    most of them - inherited that.
    """
    link = tmp_path / "innocent-looking"
    try:
        link.symlink_to("/etc", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available here")
    if not os.path.isdir("/etc"):
        pytest.skip("no /etc on this platform")

    assert validate_reference_folder_path(str(link)) is not None
    # Through the link's own children too, not only the root of it.
    assert validate_reference_folder_path(str(link / "ssl")) is not None


def test_blocklist_allows_a_resolved_alias_that_is_not_a_system_directory():
    """Resolving turns three ordinary locations into blocked-looking ones.

    macOS resolves `/tmp` to `/private/tmp` and `$TMPDIR` under
    `/private/var/folders`, which the `/private` entry would then swallow;
    FreeBSD and TrueNAS ship `/home` as a symlink to `/usr/home`, which `/usr`
    would swallow and strand the whole library. `/tmp` and `/home/me` were
    accepted before paths were resolved and must stay accepted; their resolved
    spellings were refused when typed literally and now pass, which is the
    widening this buys - one directory answering the same way under both of its
    names. Asserted on Linux, where `/usr` is blocked, so the exception is
    exercised on the CI platform rather than only on the one with no runner.
    """
    assert validate_reference_folder_path("/usr/home/me/Pictures") is None
    assert validate_reference_folder_path("/usr/home") is None

    # The exception is a prefix, not a substring: the rest of /usr still goes.
    assert validate_reference_folder_path("/usr/lib/x") is not None
    assert validate_reference_folder_path("/usr/homework") is not None


def test_blocklist_allows_a_removable_drive_under_run_media():
    """udisks2 mounts a removable drive at `/run/media/<user>` on Fedora and Arch.

    Debian and Ubuntu mount the same drive at `/media/<user>`, which is not
    blocked, so the drive must be accepted under either. The rest of `/run` is
    runtime state and still refuses.
    """
    assert validate_reference_folder_path("/run/media/me/USB/Pictures") is None
    assert validate_reference_folder_path("/run/media") is None

    assert validate_reference_folder_path("/run") is not None
    assert validate_reference_folder_path("/run/user/1000") is not None
    assert validate_reference_folder_path("/run/mediax") is not None


def test_macos_private_prefix_blocks_system_paths_but_not_the_temp_aliases(
    monkeypatch,
):
    """The macOS rule asserted on Linux, because the gate has no macOS runner.

    `/private` cannot leave the macOS list - it is the only entry that catches
    `/etc` once that resolves to `/private/etc` - so the temp aliases underneath
    it have to be excepted by name. Both halves are asserted: the system
    subtrees still refuse, the two temp locations do not.
    """
    from pixlstash.utils import reference_folder_validator as validator

    monkeypatch.setattr(validator, "_get_blocklist", lambda: validator._MACOS_BLOCKLIST)

    assert validator.validate_reference_folder_path("/private/etc/ssl") is not None
    assert validator.validate_reference_folder_path("/private/var/db") is not None
    assert validator.validate_reference_folder_path("/Library/Preferences") is not None

    assert validator.validate_reference_folder_path("/private/tmp/export") is None
    assert (
        validator.validate_reference_folder_path("/private/var/folders/ab/T/x") is None
    )


def test_blocklist_still_accepts_an_ordinary_folder_and_a_benign_symlink(tmp_path):
    """Over-blocking is its own regression: resolution must not refuse the normal case."""
    ordinary = tmp_path / "pictures"
    ordinary.mkdir()
    assert validate_reference_folder_path(str(ordinary)) is None

    link = tmp_path / "shortcut"
    try:
        link.symlink_to(ordinary, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available here")
    assert validate_reference_folder_path(str(link)) is None

    # A path that does not exist yet still resolves as far as it goes, so the
    # Docker pending-mount callers keep working rather than being refused.
    assert validate_reference_folder_path(str(ordinary / "not-created-yet")) is None

    # A relative path is still refused before any resolution happens, so it can
    # never be quietly resolved against the server's working directory.
    assert validate_reference_folder_path("pictures") is not None


def test_a_folder_the_server_cannot_list_is_not_accessible(
    tmp_path, monkeypatch, caplog
):
    """The folder is opened, not asked about: ``os.access`` passes a folder
    whose listing a Windows access list or a macOS privacy denial refuses.
    The log keeps the refusal."""
    refused = tmp_path / "refused"
    refused.mkdir()
    ordinary = tmp_path / "ordinary"
    ordinary.mkdir()
    refused_path = os.path.realpath(refused)
    scandir = os.scandir

    def refuse_listing(path="."):
        if path == refused_path:
            raise PermissionError(f"listing refused: {path}")
        return scandir(path)

    monkeypatch.setattr(os, "scandir", refuse_listing)
    assert os.access(refused_path, os.R_OK | os.X_OK)

    with caplog.at_level(
        logging.DEBUG, logger="pixlstash.utils.reference_folder_validator"
    ):
        assert (
            validate_reference_folder_accessible(str(refused))
            == f"Path is not readable: {refused_path}"
        )
    assert any("listing refused" in r.getMessage() for r in caplog.records)
    assert validate_reference_folder_accessible(str(ordinary)) is None


class _CaseFoldingOsPath:
    """``os.path`` with ``normcase`` folding, as it does on Windows and macOS."""

    normcase = staticmethod(str.lower)

    def __getattr__(self, name):
        return getattr(os.path, name)


class _CaseFoldingOs:
    """``os`` carrying the folding ``path`` above; everything else falls through.

    The validator module's own ``os`` name is swapped for this, rather than
    ``os.path.normcase`` being patched in place. ``os.path`` is one object for
    the whole process, and the gate's servers run background workers that walk
    paths, so folding it globally would change their behaviour for as long as
    the patch was up. Falling through by ``__getattr__`` rather than listing the
    attributes keeps a validator function this test does not call from dying on
    a missing name if one runs concurrently.
    """

    path = _CaseFoldingOsPath()

    def __getattr__(self, name):
        return getattr(os, name)


def test_has_hidden_component_answers_for_the_root_and_for_outside_it():
    """#1194 review. The helper decides which picture rows a reference-folder
    scan *keeps* instead of hard-deleting, so both of `relpath`'s non-name
    answers have to be deliberate rather than fall through `is_hidden_entry`.

    `path == root` gives `"."`, which is dot-prefixed: the helper called its own
    root hidden, contradicting the one thing its docstring promises. A path
    outside root gives `".."`, also dot-prefixed, and that one stays `True` on
    purpose - the caller subtracts this set from the rows it is about to
    delete, so it is the answer that keeps a row the walk never covered.
    """
    # The root is not examined, however it is spelled.
    assert has_hidden_component("/a/b", "/a/b") is False
    assert has_hidden_component("/a/b", "/a/b/") is False
    # ...including a library whose own folder is dotted, which is the sentence
    # the docstring makes and the case the "." answer used to break.
    assert has_hidden_component("/a/.hidden", "/a/.hidden") is False
    assert has_hidden_component("/a/.hidden/pics/x.jpg", "/a/.hidden") is False

    # Ordinary containment, both directions.
    assert has_hidden_component("/a/b/pics/x.jpg", "/a/b") is False
    assert has_hidden_component("/a/b/.cache/x.jpg", "/a/b") is True

    # Outside the root: kept, not deleted. Asserted so that flipping it to
    # False - which reads like a tidy-up - has to be a deliberate choice about
    # a hard-delete rather than a quiet consequence.
    assert has_hidden_component("/a/c/x.jpg", "/a/b") is True


def test_canonical_path_folds_case_where_the_filesystem_does(tmp_path, monkeypatch):
    """#1194 review. `canonical_path` is how two reference folder roots are
    compared, and Windows and macOS spell one directory in several cases. Left
    case-sensitive, a registered root matches nothing under another spelling:
    the path is accepted as free and two scans then index the same files.

    `normcase` is identity on this POSIX gate - `CaseRoot` and `CASEROOT` really
    are two directories here - so the folding platform is simulated. Without
    that the assertion passes with or without the fix and pins nothing.
    """
    from pixlstash.utils import reference_folder_validator

    real = tmp_path / "CaseRoot"
    real.mkdir()
    shouted = str(tmp_path / "CASEROOT")

    # Identity on POSIX, which is the over-refusal control: two directories that
    # differ only in case are two directories here, and must stay distinct.
    assert canonical_path(str(real)) != canonical_path(shouted)

    monkeypatch.setattr(reference_folder_validator, "os", _CaseFoldingOs())

    assert canonical_path(str(real)) == canonical_path(shouted)


class _WindowsOsPath:
    r"""``ntpath``, with a ``realpath`` that reads nothing from disk.

    Windows' ``realpath`` keeps a ``\\?\`` prefix the caller wrote, and so does
    ``normpath``. The real one would open the path: on a Windows runner a share
    name becomes a network lookup.
    """

    realpath = staticmethod(ntpath.normpath)

    def __getattr__(self, name):
        return getattr(ntpath, name)


class _WindowsOs:
    """``os`` with Windows' path rules, for the validator module alone.

    Swapped in for the module's own ``os`` name, for the reason
    :class:`_CaseFoldingOs` gives.
    """

    path = _WindowsOsPath()
    sep = "\\"

    def __getattr__(self, name):
        return getattr(os, name)


@pytest.fixture
def windows_validator(monkeypatch):
    """The validator on Windows path rules, with the Windows blocklist.

    ``plain_path`` is given its Windows answer, ``strip_windows_namespace``,
    because it asks ``os.name``, and that is one value for the whole process.
    """
    monkeypatch.setattr(reference_folder_validator, "os", _WindowsOs())
    monkeypatch.setattr(
        reference_folder_validator, "plain_path", strip_windows_namespace
    )
    monkeypatch.setattr(
        reference_folder_validator,
        "_get_blocklist",
        lambda: reference_folder_validator._WINDOWS_BLOCKLIST,
    )


def test_canonical_path_drops_an_extended_prefix_the_caller_wrote(windows_validator):
    """A link's target and each library folder are compared through
    `canonical_path`, and Windows `realpath` keeps a ``\\\\?\\`` prefix the
    caller wrote. Kept, ``\\\\?\\C:\\Library`` and ``C:\\Library`` lie on two
    different drives to `commonpath`, so a link from a reference folder into
    the library is not refused.
    """
    assert canonical_path("\\\\?\\C:\\Library\\x.png") == canonical_path(
        "C:\\Library\\x.png"
    )
    # normcase lowercases the UNC marker, so the prefix comes off first.
    assert canonical_path("\\\\?\\UNC\\host\\share\\lib") == canonical_path(
        "\\\\host\\share\\lib"
    )


def test_a_picture_on_a_volume_guid_path_is_not_refused(windows_validator):
    """Wrong if `canonical_path` drops the prefix of a volume GUID path (a
    volume mounted without a drive letter): ``Volume{...}\\Photos\\a.jpg`` is
    relative, and every picture in such a reference folder is refused as
    "Path must be absolute."
    """
    path = "\\\\?\\Volume{00000000-0000-0000-0000-000000000000}\\Photos\\a.jpg"
    assert reference_folder_validator.reference_link_refusal(path, []) is None


@pytest.mark.parametrize("drive", ["\\\\?\\E:", "E:\\"])
def test_a_bare_drive_contains_a_reference_folder_on_it(
    server, windows_validator, drive
):
    """A whole drive and ``\\\\?\\E:\\Photos`` are compared in one spelling, so
    the registered folder is found inside the drive. Wrong if `canonical_path`
    drops the prefix of one and keeps it on the other, or if the drive's own
    ``\\`` gets a second separator behind it.
    """
    _add_reference_folder(server, "\\\\?\\E:\\Photos")

    def _conflict(session):
        return reference_folder_validator.validate_reference_folder_conflicts(
            session, drive, ""
        )

    assert server.vault.db.run_task(_conflict) == (
        "An existing reference folder is inside this path: \\\\?\\E:\\Photos"
    )


def test_a_whole_drive_holding_an_own_folder_is_refused(windows_validator):
    """A whole drive ends in a separator already. Wrong if a second one is put
    behind it: the drive then holds nothing, and a library on it is indexed as
    reference pictures. Positive control: another drive."""
    assert own_folder_refusal("E:\\", ["E:\\Library"])
    assert own_folder_refusal("F:\\", ["E:\\Library"]) is None


@pytest.mark.parametrize(
    "path",
    [
        "\\\\?\\C:\\Windows\\System32",
        "//?/c:/program files/App",
        "\\\\.\\C:\\Windows",
    ],
)
def test_the_windows_blocklist_refuses_a_system_folder_behind_a_namespace_prefix(
    path, windows_validator
):
    r"""Wrong if ``\\?\C:\Windows`` passes: it names ``C:\Windows``, and the
    route behind the check goes on to list, scan or write there."""
    assert validate_reference_folder_path(path) is not None


@pytest.mark.parametrize(
    "path", ["\\\\?\\C:\\Pictures", "\\\\.\\C:\\Pictures", "\\\\?\\C:\\Windows2"]
)
def test_the_windows_blocklist_accepts_an_ordinary_folder_behind_a_namespace_prefix(
    path, windows_validator
):
    """The prefix is not itself a refusal, nor a reason to match a neighbour."""
    assert validate_reference_folder_path(path) is None


@pytest.mark.parametrize(
    "prefixed, plain",
    [
        ("\\\\?\\C:\\Photos", "C:\\Photos"),
        ("\\\\.\\c:\\photos", "C:\\Photos"),
        ("\\\\?\\UNC\\nas.invalid\\photos", "\\\\nas.invalid\\photos"),
        ("\\\\.\\UNC\\nas.invalid\\photos", "\\\\nas.invalid\\photos"),
        ("//./unc/nas.invalid/photos", "\\\\NAS.invalid\\Photos"),
    ],
)
def test_canonical_path_reads_a_namespace_prefix_as_the_folder_it_names(
    prefixed, plain, windows_validator
):
    r"""Wrong if ``\\?\C:\Photos`` and ``C:\Photos`` compare unequal: a second
    reference folder over the same files, or one inside the data folder, is
    then accepted as free. A share is compared as a string while it is offline,
    so ``\\.\UNC\nas\photos`` must come out as ``\\nas\photos`` too."""
    assert canonical_path(prefixed) == canonical_path(plain)


@pytest.mark.parametrize(
    "prefixed, plain",
    [
        ("\\\\?\\C:\\Photos2", "C:\\Photos"),
        ("\\\\?\\D:\\Photos", "C:\\Photos"),
        ("\\\\?\\UNC\\nas.invalid\\other", "\\\\nas.invalid\\photos"),
        (
            "\\\\?\\Volume{00000000-0000-0000-0000-000000000000}\\Photos",
            "C:\\Photos",
        ),
    ],
)
def test_canonical_path_keeps_a_different_folder_behind_a_prefix_different(
    prefixed, plain, windows_validator
):
    """Over-matching control: dropping the prefix must not make two folders
    one. A volume GUID path has no plain spelling, so it stays as given."""
    assert canonical_path(prefixed) != canonical_path(plain)


class _StoredFolders:
    """A session holding *folders* as reference folder rows, and nothing else."""

    def __init__(self, *folders: str):
        self._rows = [
            ReferenceFolder(id=index, folder=folder)
            for index, folder in enumerate(folders, start=1)
        ]

    def exec(self, _statement):
        return types.SimpleNamespace(all=lambda: list(self._rows))


@pytest.mark.parametrize(
    "candidate, refusal",
    [
        ("\\\\?\\C:\\Photos", "already exists"),
        ("\\\\?\\C:\\Photos\\Trips", "inside an existing"),
        ("\\\\.\\C:\\Archive", "is inside this path"),
        ("\\\\?\\UNC\\nas.invalid\\share\\in", "inside an existing"),
    ],
)
def test_a_prefixed_new_folder_conflicts_with_a_plain_stored_one(
    candidate, refusal, windows_validator
):
    r"""Wrong if ``\\?\C:\Photos\Trips`` is accepted next to a stored
    ``C:\Photos``: two scans then index the same files, each believing it owns
    them."""
    session = _StoredFolders(
        "C:\\Photos", "C:\\Archive\\2020", "\\\\nas.invalid\\share"
    )
    error = reference_folder_validator.validate_reference_folder_conflicts(
        session, candidate, ""
    )
    assert error is not None and refusal in error


def test_a_prefixed_new_folder_conflicts_with_the_plain_data_folder(
    windows_validator,
):
    """The same through the library's own folder, in both directions."""
    validate = reference_folder_validator.validate_reference_folder_conflicts
    session = _StoredFolders()
    assert validate(session, "\\\\?\\C:\\Lib\\in", "C:\\Lib") is not None
    assert validate(session, "\\\\?\\C:\\Data", "C:\\Data\\Lib") is not None
    assert validate(session, "\\\\?\\C:\\Library", "C:\\Lib") is None


# ---------------------------------------------------------------------------
# Snapshot retention + delete
# ---------------------------------------------------------------------------


def _add_snapshot_row(server, kind, created_at, rel_path, manifest_rel):
    def _do(session):
        session.add(
            Snapshot(
                kind=kind,
                created_at=created_at,
                relative_path=rel_path,
                manifest_relative_path=manifest_rel,
                byte_size=1,
                picture_count=0,
                schema_version="test",
            )
        )
        session.commit()

    server.vault.db.run_task(_do)


def test_gfs_retention_refuses_deletes_outside_the_vault_root(server, tmp_path):
    vault_root = server.vault.image_root
    now = datetime.now(timezone.utc)

    victim = tmp_path / "victim-gfs.sqlite"
    victim.write_bytes(b"keep me")
    victim_manifest = tmp_path / "victim-gfs.manifest.json"
    victim_manifest.write_bytes(b"keep me too")
    hostile_rel = os.path.relpath(str(victim), vault_root)
    hostile_manifest_rel = os.path.relpath(str(victim_manifest), vault_root)
    assert hostile_rel.startswith("..")

    # Oldest row is hostile; second-oldest is a legitimate in-root snapshot
    # whose files retention MUST still clean up (the positive direction).
    legit_rel = "snapshots/legit-old.sqlite.zst"
    legit_manifest_rel = "snapshots/legit-old.manifest.json"
    legit_abs = os.path.join(vault_root, legit_rel)
    legit_manifest_abs = os.path.join(vault_root, legit_manifest_rel)
    os.makedirs(os.path.dirname(legit_abs), exist_ok=True)
    for p in (legit_abs, legit_manifest_abs):
        with open(p, "wb") as fh:
            fh.write(b"old snapshot bits")

    _add_snapshot_row(
        server, "DAILY", now - timedelta(days=30), hostile_rel, hostile_manifest_rel
    )
    _add_snapshot_row(
        server, "DAILY", now - timedelta(days=20), legit_rel, legit_manifest_rel
    )
    for i in range(7):
        _add_snapshot_row(
            server,
            "DAILY",
            now - timedelta(days=i),
            f"snapshots/recent-{i}.sqlite.zst",
            f"snapshots/recent-{i}.manifest.json",
        )

    server.vault.snapshot_service._apply_gfs_retention(now)

    # Hostile files survived; the legitimate pruned snapshot's files are gone.
    assert victim.read_bytes() == b"keep me"
    assert victim_manifest.read_bytes() == b"keep me too"
    assert not os.path.exists(legit_abs)
    assert not os.path.exists(legit_manifest_abs)
    remaining = server.vault.db.run_immediate_read_task(
        lambda s: s.exec(select(Snapshot)).all()
    )
    assert len(remaining) == 7


def test_delete_snapshot_refuses_files_outside_the_vault_root(server, tmp_path):
    vault_root = server.vault.image_root
    victim = tmp_path / "victim-delete.sqlite"
    victim.write_bytes(b"still here")
    hostile_rel = os.path.relpath(str(victim), vault_root)
    _add_snapshot_row(
        server,
        "MANUAL",
        datetime.now(timezone.utc),
        hostile_rel,
        hostile_rel + ".manifest.json",
    )
    snap_id = server.vault.db.run_immediate_read_task(
        lambda s: s.exec(select(Snapshot.id)).one()
    )
    assert server.vault.snapshot_service.delete_snapshot(snap_id) is True
    assert victim.read_bytes() == b"still here"


def test_delete_snapshot_still_removes_in_root_files(server):
    vault_root = server.vault.image_root
    rel = "snapshots/deletable.sqlite.zst"
    manifest_rel = "snapshots/deletable.manifest.json"
    abs_path = os.path.join(vault_root, rel)
    abs_manifest = os.path.join(vault_root, manifest_rel)
    os.makedirs(os.path.dirname(abs_path), exist_ok=True)
    for p in (abs_path, abs_manifest):
        with open(p, "wb") as fh:
            fh.write(b"snapshot bits")
    _add_snapshot_row(server, "MANUAL", datetime.now(timezone.utc), rel, manifest_rel)
    snap_id = server.vault.db.run_immediate_read_task(
        lambda s: s.exec(select(Snapshot.id)).one()
    )
    assert server.vault.snapshot_service.delete_snapshot(snap_id) is True
    assert not os.path.exists(abs_path)
    assert not os.path.exists(abs_manifest)


# ---------------------------------------------------------------------------
# Scrapheap purge delete
# ---------------------------------------------------------------------------


def test_scrapheap_purge_refuses_out_of_root_targets(tmp_path):
    image_root = str(tmp_path / "library")
    os.makedirs(image_root)
    victim = tmp_path / "victim-purge.png"
    victim.write_bytes(b"precious")
    unconfirmed = remove_picture_files(image_root, [(1, str(victim), False, None)])
    unconfirmed += remove_picture_files(
        image_root, [(2, "../victim-purge.png", False, None)]
    )
    assert victim.read_bytes() == b"precious"
    # Refused is reported as not-confirmed-gone, so the ledger is corrected and
    # restore can still resurrect the row.
    assert len(unconfirmed) == 2


def test_scrapheap_purge_still_removes_in_root_files(tmp_path):
    image_root = str(tmp_path / "library")
    doomed = os.path.join(image_root, "doomed.png")
    _write_png(doomed)
    unconfirmed = remove_picture_files(image_root, [(1, "doomed.png", False, None)])
    assert not os.path.exists(doomed)
    assert unconfirmed == []


def test_scrapheap_purge_still_removes_reference_folder_files(tmp_path):
    """Over-blocking regression: reference-folder pictures live outside the
    image root and must still be deleted by delete-forever."""
    image_root = str(tmp_path / "library")
    ref_root = str(tmp_path / "external-refs")
    os.makedirs(image_root)
    doomed = os.path.join(ref_root, "sub", "ref.png")
    _write_png(doomed)
    doomed_sha = ImageUtils.calculate_hash_from_file_path(doomed)
    unconfirmed = remove_picture_files(
        image_root, [(1, doomed, True, doomed_sha)], (ref_root,)
    )
    assert not os.path.exists(doomed)
    assert unconfirmed == []


def test_scrapheap_purge_removes_the_path_it_checked_not_the_one_a_link_reaches(
    tmp_path,
):
    """N2: a row `nas/../x.png` with `nas` an owner's symlink out of the library
    is checked as `<library>/x.png`, so that is the file removed, thumbnail
    included. The kernel's reading, through the link, is never followed."""
    image_root = tmp_path / "library"
    outside = tmp_path / "outside"
    (outside / "photos").mkdir(parents=True)
    image_root.mkdir()
    os.symlink(outside / "photos", image_root / "nas")
    victim = outside / "victim.png"
    victim.write_bytes(b"precious")
    victim_thumb = outside / "victim_thumb.webp"
    victim_thumb.write_bytes(b"precious thumb")
    checked = image_root / "victim.png"
    _write_png(str(checked))
    checked_thumb = image_root / "victim_thumb.webp"
    checked_thumb.write_bytes(b"legacy thumb")

    unconfirmed = remove_picture_files(
        str(image_root), [(1, "nas/../victim.png", False, None)]
    )

    assert victim.read_bytes() == b"precious"
    assert victim_thumb.read_bytes() == b"precious thumb"
    assert not checked.exists(), "the path the check passed is the one removed"
    assert not checked_thumb.exists()
    assert unconfirmed == []


def test_a_legacy_thumbnail_is_never_looked_for_outside_the_library(tmp_path):
    """The legacy sibling of a row that climbs out with `..` is not the
    library's: no delete (the start-up missing-file sweep) or move (the
    thumbnail route) may follow it."""
    image_root = tmp_path / "library"
    image_root.mkdir()
    outside_thumb = tmp_path / "victim_thumb.webp"
    outside_thumb.write_bytes(b"precious thumb")

    assert ImageUtils.legacy_thumbnail_paths(str(image_root), "../victim.png") == []
    ImageUtils.remove_thumbnail(str(image_root), "../victim.png")
    assert ImageUtils.find_thumbnail(str(image_root), "../victim.png") is None

    assert outside_thumb.read_bytes() == b"precious thumb"
    assert ImageUtils.legacy_thumbnail_paths(str(image_root), "a/b.png") == [
        str(image_root / "a" / "b_thumb.webp")
    ]


def test_a_cached_render_is_never_deleted_outside_the_library(tmp_path):
    """A render cached beside a picture goes with it, but a row climbing out
    with `..` names no render of the library's. Positive control: an
    in-library picture's cached render is still removed."""
    image_root = tmp_path / "library"
    (image_root / "a").mkdir(parents=True)
    outside = tmp_path / f"victim{WATERMARK_CACHE_SUFFIX}.png"
    outside.write_bytes(b"precious")
    inside = image_root / "a" / f"b{ORIENTED_CACHE_SUFFIX}.png"
    inside.write_bytes(b"cached render")

    ImageUtils.remove_thumbnail(str(image_root), "../victim.png")
    ImageUtils.remove_thumbnail(str(image_root), "a/b.png")

    assert outside.read_bytes() == b"precious"
    assert not inside.exists()


def test_vault_supplies_the_reference_roots_the_purge_needs(server, tmp_path):
    """The wiring: the roots the purge is handed come from the folder table."""
    ref_root = str(tmp_path / "vault-refs")
    os.makedirs(ref_root)
    _add_reference_folder(server, ref_root)
    assert ref_root in server.vault.reference_folder_roots()


def test_a_reference_folder_overlapping_an_own_folder_is_refused(tmp_path):
    """#4495. Inside, equal to or holding a folder of PixlStash's own, and
    judged where a link leads. Positive control: an unrelated folder passes."""
    own = tmp_path / "own"
    (own / "inner").mkdir(parents=True)
    elsewhere = tmp_path / "photos"
    elsewhere.mkdir()
    link = tmp_path / "link"
    link.symlink_to(own / "inner")

    for folder in (own, own / "inner", tmp_path, link):
        assert str(own) in own_folder_refusal(str(folder), ["/nowhere", str(own)])
    assert own_folder_refusal(str(elsewhere), [str(own)]) is None


def test_own_folders_are_looked_up_once_while_the_library_list_stays_the_same(
    server, tmp_path, monkeypatch
):
    """Every read of a reference picture lists the reference folders, so a lookup
    of PixlStash's own folders for each of them, or for each read, slows every
    picture down."""
    looked_up = []
    real = reference_folder_validator._file_number
    monkeypatch.setattr(
        reference_folder_validator,
        "_file_number",
        lambda path: looked_up.append(path) or real(path),
    )
    library = os.path.realpath(server.vault.image_root)
    folders, lookups = [], []
    for name in ("one", "two", "three"):
        (tmp_path / name).mkdir()
        folders.append(str(tmp_path / name))
        _add_reference_folder(server, folders[-1])
        looked_up.clear()
        assert server.vault.reference_folder_roots() == tuple(folders)
        lookups.append(looked_up.count(library))

    assert lookups[0] and lookups[1:] == [0, 0]


def test_a_new_library_in_the_hub_is_checked_at_the_next_read(server, tmp_path):
    """The own folders are kept between reads, so a library registered later
    must still drop a reference folder inside it at once. Positive control:
    before that the folder is a root."""
    library = tmp_path / "later-library"
    folder = library / "refs"
    folder.mkdir(parents=True)
    _add_reference_folder(server, str(folder))
    assert str(folder) in server.vault.reference_folder_roots()

    now = datetime.now(timezone.utc).isoformat()
    with server.hub.transaction() as conn:
        conn.execute(
            "INSERT INTO library (uuid, name, path, created_at, attached_at) "
            "VALUES (?, ?, ?, ?, ?)",
            ("test-later-library", "test-later-library", str(library), now, now),
        )
    try:
        assert str(folder) not in server.vault.reference_folder_roots()
    finally:
        with server.hub.transaction() as conn:
            conn.execute("DELETE FROM library WHERE uuid = 'test-later-library'")


def test_an_unusable_reference_folder_is_logged_once_not_on_every_read(
    server, tmp_path, monkeypatch, caplog
):
    """Every thumbnail lists the reference folders, so a refusal logged on each
    list filled the log. It is logged again when the folder changes."""
    own = tmp_path / "pixlstash-data"
    own.mkdir()
    monkeypatch.setattr("pixlstash.vault.user_data_dir", lambda *a, **k: str(own))
    folder = own / "refs"
    folder.mkdir()
    _add_reference_folder(server, str(folder))

    def refusals():
        return [r for r in caplog.records if str(folder) in r.getMessage()]

    with caplog.at_level(logging.WARNING, logger="pixlstash.vault"):
        for _ in range(3):
            assert str(folder) not in server.vault.reference_folder_roots()
        assert len(refusals()) == 1

        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        _swap_for_a_link(folder, elsewhere)
        assert str(folder) in server.vault.reference_folder_roots()
        folder.unlink()
        folder.mkdir()
        assert str(folder) not in server.vault.reference_folder_roots()
        assert len(refusals()) == 2


def _swap_for_a_link(folder: Path, target: Path) -> None:
    shutil.rmtree(folder)
    folder.symlink_to(target, target_is_directory=True)


def test_a_reference_folder_swapped_for_a_link_into_an_own_folder_is_not_served(
    server, tmp_path, monkeypatch
):
    """#4495. A reference folder replaced by a link into PixlStash's data
    folder after it was added is no longer a library root, so no picture is
    served from it. Positive control: before the swap it is."""
    own = tmp_path / "pixlstash-data"
    _write_distinct_png(own / "private.png")
    monkeypatch.setattr("pixlstash.vault.user_data_dir", lambda *a, **k: str(own))
    folder = tmp_path / "swapped-refs"
    _write_distinct_png(folder / "private.png")
    _add_reference_folder(server, str(folder))
    stored = str(folder / "private.png")

    assert str(folder) in server.vault.reference_folder_roots()
    assert server.vault.library_picture_path(stored) == stored

    _swap_for_a_link(folder, own)

    assert str(folder) not in server.vault.reference_folder_roots()
    assert str(folder) in server.vault.reference_folder_roots(validated=False)
    assert server.vault.library_picture_path(stored) is None
    assert server.vault.contained_picture_path(stored) is None
    with pytest.raises(OSError):
        server.vault.open_contained_picture(stored)


def test_a_mapped_reference_folder_swapped_for_a_link_into_an_own_folder_is_dropped(
    server, tmp_path, monkeypatch
):
    """#4495, Docker. The stored host path does not exist in the container, so
    the mapped folder is the one checked. Positive control: before the swap it
    is a root."""
    own = tmp_path / "mapped-pixlstash-data"
    own.mkdir()
    monkeypatch.setattr("pixlstash.vault.user_data_dir", lambda *a, **k: str(own))
    folder = tmp_path / "mapped-refs"
    folder.mkdir()
    host = "/host-only/refs"
    mapper = PathMapper({host: str(folder)})
    monkeypatch.setattr(server.vault, "_path_mapper", mapper)
    _add_reference_folder(server, host)
    mapped = mapper.resolve(host)

    assert mapped in server.vault.reference_folder_roots()

    _swap_for_a_link(folder, own)

    assert mapped not in server.vault.reference_folder_roots()
    assert host not in server.vault.reference_folder_roots()


def test_the_scan_refuses_a_reference_folder_swapped_for_a_link_into_an_own_folder(
    server, tmp_path, monkeypatch
):
    """#4495. The scan marks the swapped folder unreachable instead of indexing
    PixlStash's own files. Positive control: before the swap it is scanned."""
    own = tmp_path / "pixlstash-config"
    own.mkdir()
    monkeypatch.setattr("pixlstash.vault.user_data_dir", lambda *a, **k: str(own))
    folder = tmp_path / "scanned-refs"
    folder.mkdir()
    rf_id = _add_reference_folder(server, str(folder))
    finder = ReferenceFolderScanFinder(
        database=server.vault.db,
        path_mapper=PathMapper(),
        root_refusal=server.vault.reference_root_refusal,
    )

    task = finder.find_task()
    assert task is not None and task.params["folder_id"] == rf_id

    _swap_for_a_link(folder, own)

    assert finder.find_task() is None
    status = server.vault.db.run_task(
        lambda session: session.get(ReferenceFolder, rf_id).status
    )
    assert status == ReferenceFolderStatus.MOUNT_ERROR


def test_an_unreadable_reference_folder_table_raises_rather_than_reporting_none(
    server, monkeypatch
):
    """#1177 item 59. ``()`` means "none are configured" and nothing else.

    The same list is an allowlist for the purge (empty is safe) and a blocklist
    for the export destination and views roots (empty permits). One value
    cannot be safe in both directions, so a read failure is made distinguishable
    and each caller decides.
    """

    def _explode(_task, *args, **kwargs):
        raise RuntimeError("test-induced reference folder read failure")

    monkeypatch.setattr(server.vault.db, "run_immediate_read_task", _explode)
    with pytest.raises(LibraryRootsUnavailable):
        server.vault.reference_folder_roots()


def test_a_purge_whose_reference_roots_are_unreadable_deletes_only_in_root(
    server, tmp_path, monkeypatch
):
    """The allowlist direction, both ways at once.

    Not knowing the roots must not widen what the unattended ``os.remove`` may
    follow a stored path to (the negative), and must not stop it clearing the
    image root either, or a failed read strands every file (the over-blocking
    regression).
    """
    image_root = server.vault.image_root
    doomed = os.path.join(image_root, "purge-in-root.png")
    _write_png(doomed)
    spared = str(tmp_path / "unreadable-refs" / "ref.png")
    _write_png(spared)

    def _explode():
        raise LibraryRootsUnavailable("test-induced read failure")

    monkeypatch.setattr(server.vault, "reference_folder_roots", _explode)
    remove_picture_files_and_reconcile_ledger(
        server.vault,
        [(1, "purge-in-root.png", False, None), (2, spared, True, None)],
        set(),
    )
    assert not os.path.exists(doomed), "an in-root file must still be deleted"
    assert os.path.exists(spared), "an unprovable root must not be deleted from"


def test_a_purge_whose_database_is_unreadable_still_removes_its_files(
    server, monkeypatch
):
    """The rows are purged before the files go, so a failed read must not stop
    the removal; a file at a render's name, which cannot then be told from a
    picture renamed there, stays."""
    image_root = server.vault.image_root
    doomed = os.path.join(image_root, "purge-unreadable-db.png")
    _write_png(doomed)
    render = ImageUtils.render_cache_path(
        image_root, "purge-unreadable-db.png", ORIENTED_CACHE_SUFFIX
    )
    _write_png(render)

    def _explode(_task, *args, **kwargs):
        raise RuntimeError("test-induced database read failure")

    monkeypatch.setattr(server.vault.db, "run_immediate_read_task", _explode)
    remove_picture_files_and_reconcile_ledger(
        server.vault, [(1, "purge-unreadable-db.png", False, None)], set()
    )
    assert not os.path.exists(doomed), "the purged picture's file must still go"
    assert os.path.exists(render), "an unclassified render must stay"


# ---------------------------------------------------------------------------
# Caption sidecar write-back
# ---------------------------------------------------------------------------


def test_writeback_ignores_fabricated_existing_path(tmp_path):
    image_root = str(tmp_path / "library")
    os.makedirs(image_root)
    image = os.path.join(image_root, "img.png")
    # A tags_file column pointing anywhere else must not become a write target;
    # the suffix-derived sidecar path is used instead.
    assert writeback_path(
        image, SIDECAR_TYPE_TAGS, "_tags.txt", str(tmp_path / "authorized_keys")
    ) == os.path.join(image_root, "img_tags.txt")


def test_writeback_honours_a_legitimate_existing_path(tmp_path):
    image_root = str(tmp_path / "library")
    os.makedirs(image_root)
    image = os.path.join(image_root, "img.png")
    recorded = os.path.join(image_root, "img_tags.txt")
    assert writeback_path(image, SIDECAR_TYPE_TAGS, None, recorded) == recorded


# ---------------------------------------------------------------------------
# In-place rotate - the first sink that overwrites an ORIGINAL file (#950)
# ---------------------------------------------------------------------------


def _add_picture(server, file_path: str, reference_folder_id=None, **fields) -> int:
    def _do(session):
        pic = Picture(
            file_path=file_path, reference_folder_id=reference_folder_id, **fields
        )
        session.add(pic)
        session.commit()
        return pic.id

    return server.vault.db.run_task(_do)


def _rotate_in_session(
    server, picture_id: int, orientation: int, image_root: str | None = None
) -> bool:
    def _do(session):
        turned = apply_orientation(
            session,
            picture_id,
            orientation,
            image_root=image_root or server.vault.image_root,
        )
        session.commit()
        return turned

    return server.vault.db.run_task(_do)


@pytest.mark.parametrize("escape", ["absolute", "dot-dot"])
def test_rotate_refuses_to_overwrite_a_file_outside_the_vault_root(
    server, tmp_path, escape
):
    """`Picture.file_path` is a database value, and rotate WRITES to it.

    `resolve_picture_path` hands an absolute path straight back and joins a
    relative one without normalising, so a wrong row - a faulty import, an
    edited DB - resolves wherever it says. Every sibling destructive sink checks
    containment first; this one overwrites the user's original bytes, so it is
    the last place that should take the row's word for it.
    """
    victim = tmp_path / "outside" / "not-in-the-library.png"
    _write_png(str(victim))
    untouched = victim.read_bytes()

    stored = (
        str(victim)
        if escape == "absolute"
        else os.path.relpath(str(victim), server.vault.image_root)
    )
    picture_id = _add_picture(server, stored)

    assert _rotate_in_session(server, picture_id, 6) is False
    assert victim.read_bytes() == untouched
    assert read_orientation(str(victim)) == 1


def test_rotate_still_turns_an_ordinary_in_root_picture(server):
    """Over-blocking regression: the containment check must not refuse the
    normal case, which is every picture in the library."""
    in_root = os.path.join(server.vault.image_root, "rotatable.png")
    _write_png(in_root)
    picture_id = _add_picture(server, "rotatable.png")

    assert _rotate_in_session(server, picture_id, 6) is True
    assert read_orientation(in_root) == 6


def test_rotate_refuses_a_reference_folder_file_at_the_sink(server, tmp_path):
    """Refused in the applier, not only in the route, so undo inherits it.

    A picture rotated while library-managed and later re-homed to a reference
    folder would otherwise have its external file rewritten by an undo.
    """
    ref_root = str(tmp_path / "external-refs")
    external = os.path.join(ref_root, "theirs.png")
    _write_png(external)
    folder_id = _add_reference_folder(server, ref_root)
    picture_id = _add_picture(server, external, reference_folder_id=folder_id)

    assert _rotate_in_session(server, picture_id, 6) is False
    assert read_orientation(external) == 1


def _cleanup(*paths) -> None:
    """Undo what a test left in the module-scoped vault: `clean_db` wipes rows,
    not files, and a symlink pointing out of the library must not outlive its
    test."""
    for path in paths:
        if not os.path.lexists(path):
            continue
        # Windows removes a directory symlink with rmdir; POSIX with unlink.
        if os.name == "nt" and os.path.islink(path) and os.path.isdir(path):
            os.rmdir(path)
        else:
            os.unlink(path)


def test_rotate_accepts_a_library_root_reached_through_a_symlink(server, tmp_path):
    """Over-blocking guard for the strict check, not a demonstration of it.

    `path_is_within` already accepted an aliased root, so this passes either
    way; it is here so that a future tightening cannot refuse every library
    whose folder is reached through a symlink without a test going red.
    """
    linked_root = tmp_path / "linked-root"
    try:
        linked_root.symlink_to(server.vault.image_root, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available here")

    in_root = os.path.join(server.vault.image_root, "aliased.png")
    _write_png(in_root)
    picture_id = _add_picture(server, "aliased.png")
    try:
        assert _rotate_in_session(server, picture_id, 6, image_root=str(linked_root))
        assert read_orientation(in_root) == 6
    finally:
        _cleanup(in_root)


def test_rotate_refuses_a_symlink_inside_the_root_that_points_outside(server, tmp_path):
    """The topology `path_is_within` accepts on purpose and a write sink cannot.

    The harm is a read escape, not a write one: `os.replace` replaces a symlink
    rather than following it, so the outside file is never rewritten - but
    `read_orientation` follows it, and the rotate then lands a copy of that
    file's bytes inside the library under the link's name, carrying its mode and
    owner across. Asserting the link is still a link is what fails on the
    lexical check; the byte assertion holds either way and is kept as the
    statement of what must never become true.
    """
    victim = tmp_path / "outside" / "theirs.png"
    _write_png(str(victim))
    untouched = victim.read_bytes()

    link = os.path.join(server.vault.image_root, "looks-in-root.png")
    try:
        os.symlink(str(victim), link)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available here")
    picture_id = _add_picture(server, "looks-in-root.png")

    try:
        turned = _rotate_in_session(server, picture_id, 6)
        assert os.path.islink(link), "the outside file was read into the library"
        assert victim.read_bytes() == untouched
        assert turned is False
    finally:
        _cleanup(link)


def test_rotate_declines_a_symlinked_subfolder_inside_the_root(server, tmp_path):
    """The deliberate cost of the strict check, pinned so it is not a surprise.

    Realpath containment cannot tell a planted link from photos legitimately
    kept on a second disk, so both are refused. Rotate declines the picture and
    logs why; nothing else about it changes. If this ever has to be relaxed,
    relax it here and not in `path_is_within`.
    """
    elsewhere = tmp_path / "second-disk"
    elsewhere.mkdir()
    _write_png(str(elsewhere / "beach.png"))

    linked_sub = os.path.join(server.vault.image_root, "2024")
    try:
        os.symlink(str(elsewhere), linked_sub, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available here")
    picture_id = _add_picture(server, os.path.join("2024", "beach.png"))

    try:
        assert _rotate_in_session(server, picture_id, 6) is False
        assert read_orientation(str(elsewhere / "beach.png")) == 1
    finally:
        _cleanup(linked_sub)


def test_a_row_climbing_into_a_reference_folder_has_no_render_cached_there(
    server, tmp_path
):
    """The route serves a relative row whose `..` lands in a reference folder,
    but renders it per request: nothing removes a render written there."""
    folder = tmp_path / "refs"
    folder.mkdir()
    picture = folder / "turned.png"
    _write_png(str(picture))
    _add_reference_folder(server, str(folder))
    pic_id = _add_picture(
        server, os.path.relpath(str(picture), server.vault.image_root)
    )

    def _turn(session):
        pic = session.get(Picture, pic_id)
        pic.orientation = 6
        session.add(pic)
        session.commit()

    server.vault.db.run_task(_turn)
    owner = _log_in(server)
    try:
        served = owner.get(f"/pictures/{pic_id}.png")
    finally:
        owner.close()

    assert served.status_code == 200, served.text
    assert sorted(os.listdir(folder)) == ["turned.png"]


# ---------------------------------------------------------------------------
# A stored root row is checked before anything trusts it (restored archives)
# ---------------------------------------------------------------------------


def test_reference_root_refuses_the_filesystem_root_and_account_containers():
    assert validate_reference_root("/") is not None
    assert validate_reference_root("/home") is not None
    assert validate_reference_root("/Users") is not None
    # Browsing still walks the root and the account container: that check is
    # the wider one, and it must keep answering for them.
    assert validate_reference_folder_path("/") is None
    assert validate_reference_folder_path("/home") is None


def test_reference_root_still_accepts_an_ordinary_folder_and_its_children(tmp_path):
    assert validate_reference_root(str(tmp_path)) is None
    assert validate_reference_root(os.path.join(os.sep, "home", "x", "Photos")) is None


@pytest.mark.parametrize(
    "path",
    [
        "C:\\",
        "c:/",
        "\\\\?\\C:\\",
        "C:\\Users",
        "c:/users/",
        "C:/Users\\",
        "\\\\?\\c:\\USERS",
        "\\\\.\\C:\\Users",
        # Admin shares of this machine are the drive itself.
        "\\\\localhost\\C$",
        "\\\\127.0.0.1\\c$\\",
        "\\\\127.0.0.2\\c$",
        "\\\\?\\UNC\\localhost\\c$",
        "\\\\.\\UNC\\localhost\\c$\\Users",
        "\\\\LOCALHOST\\c$\\Users",
        "//localhost/c$/users/",
        # Windows drops trailing dots and spaces from a name.
        "C:\\Users.",
        "C:\\Users ",
        "C:\\Users. .",
        "\\\\localhost\\c$.\\Users.",
    ],
)
def test_reference_root_refuses_the_windows_system_drive_and_its_users(path):
    """N5: the system drive's root and its Users folder, in any case, separator
    or extended-path spelling, are the whole disk or every account's files."""
    assert whole_disk_refusal(path, ntpath, "C:") is not None


@pytest.mark.parametrize(
    "path",
    [
        "E:\\",
        "e:/",
        "\\\\nas\\photos",
        "\\\\nas\\photos\\",
        "//nas/photos",
        "\\\\?\\UNC\\nas\\photos",
        "\\\\.\\UNC\\nas\\photos",
        "C:\\Users\\me",
        "C:\\Photos",
        "D:\\Users",
        "\\\\localhost\\D$",
        "\\\\localhost\\photos",
        "\\\\nas\\c$",
        "C:\\Users.\\me",
    ],
)
def test_reference_root_accepts_other_windows_drives_and_shares(path):
    """N5 over-blocking control: a photo drive or a whole NAS share is an
    ordinary reference folder on Windows, and so is one account's folder."""
    assert whole_disk_refusal(path, ntpath, "C:") is None


def test_reference_root_maps_this_machines_own_name_to_its_drives(monkeypatch):
    from pixlstash.utils import reference_folder_validator

    monkeypatch.setattr(
        reference_folder_validator,
        "socket",
        types.SimpleNamespace(gethostname=lambda: "MyBox"),
    )
    assert whole_disk_refusal("\\\\MYBOX\\c$", ntpath, "C:") is not None
    assert whole_disk_refusal("\\\\mybox\\C$\\Users", ntpath, "C:") is not None
    assert whole_disk_refusal("\\\\otherbox\\c$", ntpath, "C:") is None


def test_reference_root_reads_the_system_drive_from_the_environment(monkeypatch):
    monkeypatch.setenv("SystemDrive", "D:")
    assert whole_disk_refusal("D:\\", ntpath) is not None
    assert whole_disk_refusal("d:\\users", ntpath) is not None
    assert whole_disk_refusal("C:\\", ntpath) is None
    monkeypatch.delenv("SystemDrive")
    assert whole_disk_refusal("C:\\", ntpath) is not None


def test_vault_drops_a_stored_root_row_naming_the_filesystem_root(server, tmp_path):
    ordinary = tmp_path / "photos"
    ordinary.mkdir()
    _add_reference_folder(server, "/")
    _add_reference_folder(server, str(ordinary))

    roots = server.vault.reference_folder_roots()

    assert "/" not in roots, "a restored root of / is not a library root"
    assert str(ordinary) in roots, "the ordinary folder is still one"


def test_scrapheap_purge_does_not_delete_under_a_restored_root_of_slash(
    server, tmp_path
):
    """FS-2: a restored row of "/" must not make a purge's os.remove reach
    every file on the disk. Positive control: an ordinary validated folder's
    picture is still deleted by the same purge."""
    image_root = str(tmp_path / "library")
    os.makedirs(image_root)
    victim = tmp_path / "restored-victim.png"
    _write_distinct_png(victim)
    victim_bytes = victim.read_bytes()
    ordinary = tmp_path / "photos"
    doomed = ordinary / "doomed.png"
    _write_png(str(doomed))
    _add_reference_folder(server, "/")
    _add_reference_folder(server, str(ordinary))

    unconfirmed = remove_picture_files(
        image_root,
        [
            # The row's own hash, so the hash guard would let it go: only the
            # refused root keeps it.
            (
                1,
                str(victim),
                False,
                ImageUtils.calculate_hash_from_file_path(str(victim)),
            ),
            (
                2,
                str(doomed),
                True,
                ImageUtils.calculate_hash_from_file_path(str(doomed)),
            ),
        ],
        server.vault.reference_folder_roots(),
    )

    assert victim.read_bytes() == victim_bytes
    assert len(unconfirmed) == 1, "the refused row is unconfirmed; the other is gone"
    assert not doomed.exists(), "the validated folder is still purged"


def _log_in(server) -> TestClient:
    owner = TestClient(server.api)
    login = owner.post(
        "/login", json={"username": "testuser", "password": "testpassword"}
    )
    assert login.status_code == 200, login.text
    return owner


def test_a_stored_path_outside_the_library_and_its_reference_folders_is_not_served(
    server, tmp_path
):
    """FS-3: a row whose absolute path names a file no library root holds is
    refused with the same 404 as a missing file. Positive control: a picture
    under a reference folder is still served."""
    outside_file = tmp_path / "outside" / "elsewhere.png"
    _write_png(str(outside_file))
    folder = tmp_path / "refs"
    folder.mkdir()
    ok = folder / "ok.png"
    _write_png(str(ok))
    rf_id = _add_reference_folder(server, str(folder))
    outside_id = _add_picture(server, str(outside_file))
    inside_id = _add_picture(server, str(ok), rf_id)

    owner = _log_in(server)
    try:
        refused = owner.get(f"/pictures/{outside_id}.png")
        served = owner.get(f"/pictures/{inside_id}.png")
    finally:
        owner.close()

    assert refused.status_code == 404
    assert outside_file.read_bytes() not in refused.content
    assert served.status_code == 200
    assert served.content == ok.read_bytes()


def test_an_owner_symlink_in_a_reference_folder_is_served_through_the_link(
    server, tmp_path
):
    """The owner's own on-disk links keep working: the stored path is inside the
    folder, so it is served, and the bytes are the link's target's. Containment
    judges the stored path, not where a link the owner made points."""
    target = tmp_path / "elsewhere" / "target.png"
    _write_distinct_png(target)
    folder = tmp_path / "refs"
    folder.mkdir()
    link = folder / "link.png"
    os.symlink(target, link)
    rf_id = _add_reference_folder(server, str(folder))
    link_id = _add_picture(server, str(link), rf_id)

    owner = _log_in(server)
    try:
        served = owner.get(f"/pictures/{link_id}.png")
    finally:
        owner.close()

    assert served.status_code == 200
    assert served.content == target.read_bytes()


def test_a_reference_link_into_the_library_or_a_system_folder_is_not_served(
    server, tmp_path, monkeypatch
):
    """A link in a reference folder that leads into the library's folder,
    another folder PixlStash keeps its own files in or a system folder is
    refused to a share token scoped to that picture, and by every derived reader
    (`library_picture_path`). Positive controls: the token is still served an
    ordinary file, and the owner a link to an ordinary location."""
    secret = Path(server.vault.image_root) / "link-target" / "private.png"
    secret.parent.mkdir()
    Image.new("RGB", (8, 8), (90, 10, 200)).save(secret, format="PNG")
    secret_bytes = secret.read_bytes()
    # Beside server-config.json and hub.db, which the library is a subfolder of.
    beside_config = Path(server.vault._server_config_path).parent / "private.png"
    app_data = tmp_path / "app-data"
    monkeypatch.setattr("pixlstash.vault.user_data_dir", lambda _app: str(app_data))
    for path in (beside_config, app_data / "private.png"):
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(secret_bytes)
    elsewhere = tmp_path / "elsewhere" / "target.png"
    _write_distinct_png(elsewhere)
    folder = tmp_path / "refs"
    folder.mkdir()
    _write_png(str(folder / "ok.png"))
    os.symlink(elsewhere, folder / "link.png")
    os.symlink(secret, folder / "into-data.png")
    os.symlink(beside_config, folder / "into-config.png")
    os.symlink(app_data / "private.png", folder / "into-app-data.png")
    os.symlink("/etc/hosts", folder / "into-system.png")
    rf_id = _add_reference_folder(server, str(folder))
    refused = (
        "into-data.png",
        "into-config.png",
        "into-app-data.png",
        "into-system.png",
    )
    names = ("ok.png", "link.png", *refused)
    ids = {name: _add_picture(server, str(folder / name), rf_id) for name in names}

    owner = _log_in(server)
    try:
        served = {}
        for name, pic_id in ids.items():
            token = mint_read_token(
                owner,
                name,
                resource_type="picture",
                resource_id=pic_id,
                watermark=False,
                strip_metadata=False,
            )
            client = bearer_client(server, token)
            served[name] = client.get(f"/pictures/{pic_id}.png")
            client.close()
        owner_link = owner.get(f"/pictures/{ids['link.png']}.png")
        readable = {
            name: server.vault.library_picture_path(str(folder / name))
            for name in names
        }
    finally:
        owner.close()
        shutil.rmtree(secret.parent)
        beside_config.unlink()

    for name in refused:
        assert served[name].status_code == 404, name
        assert secret_bytes not in served[name].content, name
        assert readable[name] is None, name
    assert served["ok.png"].status_code == 200
    assert served["ok.png"].content == (folder / "ok.png").read_bytes()
    assert owner_link.status_code == 200
    assert owner_link.content == elsewhere.read_bytes()
    assert readable["ok.png"] and readable["link.png"]


def test_a_reference_folder_inside_the_config_folder_is_read_but_not_past_it(server):
    """The folder nearest to the file decides. A reference folder that lies in
    the folder of ``server-config.json`` is still read, by the owner and for a
    share link, and a link from it to a file beside that configuration is not."""
    config_folder = Path(server.vault._server_config_path).parent
    folder = config_folder / "refs"
    folder.mkdir()
    beside_config = config_folder / "private.png"
    _write_png(str(beside_config))
    _write_png(str(folder / "ok.png"))
    os.symlink(beside_config, folder / "up.png")
    _add_reference_folder(server, str(folder))
    try:
        assert server.vault.library_picture_path(str(folder / "ok.png"))
        server.vault.open_picture(str(folder / "ok.png")).close()
        server.vault.open_contained_picture(str(folder / "ok.png")).close()
        assert server.vault.library_picture_path(str(folder / "up.png")) is None
        with pytest.raises(OSError, match="is refused"):
            server.vault.open_picture(str(folder / "up.png"))
    finally:
        shutil.rmtree(folder)
        beside_config.unlink()


@pytest.mark.parametrize("name", ["shown.png", "album/shown.png"])
def test_a_link_put_in_after_the_check_never_reaches_the_settings_folder(
    server, tmp_path, monkeypatch, name
):
    """§13. The folder of ``server-config.json`` can lie inside a reference
    folder. A link into it that takes a picture's place once the picture has been
    checked stays inside that reference folder, and is refused all the same."""
    folder = tmp_path / "refs"
    private = folder / "settings" / "private.png"
    shown = folder / name
    for path in (private, shown):
        path.parent.mkdir(parents=True, exist_ok=True)
        _write_png(str(path))
    _add_reference_folder(server, str(folder))
    monkeypatch.setattr(
        server.vault, "_server_config_path", str(private.with_name("config.json"))
    )
    server.vault.open_contained_picture(str(shown)).close()
    target, holding = os.path.realpath(shown), vault_module.folder_holding

    def _checked_then_swapped(path, folders, *known):
        held = holding(path, folders, *known)
        if path == target:
            shown.unlink()
            shown.symlink_to(private)
        return held

    monkeypatch.setattr(vault_module, "folder_holding", _checked_then_swapped)
    with pytest.raises(OSError):
        server.vault.open_contained_picture(str(shown))
    assert shown.is_symlink(), "never swapped"


class _CaseInsensitiveDriveOs:
    """``os`` on a drive that ignores letter case, as a Mac's does.

    ``stat`` finds a file under any capitals. ``realpath`` keeps the capitals it
    was given and ``normcase`` changes nothing, as on macOS.
    """

    def __getattr__(self, name):
        return getattr(os, name)

    @staticmethod
    def stat(path):
        found = os.sep
        for part in Path(path).parts[1:]:
            names = [n for n in os.listdir(found) if n.lower() == part.lower()]
            found = os.path.join(found, part if part in names else (names or [part])[0])
        return os.stat(found)


def test_other_capitals_do_not_get_past_a_protected_folder(tmp_path, monkeypatch):
    """On a drive that ignores letter case, a path in other capitals names the
    same folder. It is refused for a PixlStash folder and for a system folder,
    for a link and for a whole reference folder. Positive controls: a reference
    folder inside the protected one, in other capitals too, and an unrelated
    folder."""
    library = tmp_path / "library"
    (library / "refs").mkdir(parents=True)
    (tmp_path / "elsewhere").mkdir()
    shouted = tmp_path / "LIBRARY"
    if not shouted.exists():
        monkeypatch.setattr(reference_folder_validator, "os", _CaseInsensitiveDriveOs())
    refusal = reference_folder_validator.reference_link_refusal

    assert refusal(str(shouted / "private.png"), [str(library)])
    assert not refusal(
        str(shouted / "REFS" / "a.png"), [str(library)], [str(library / "refs")]
    )
    assert not refusal(str(tmp_path / "elsewhere" / "a.png"), [str(library)])

    # A reference folder that is, lies in or holds a PixlStash folder.
    assert own_folder_refusal(str(shouted), [str(library)])
    assert own_folder_refusal(str(shouted / "refs"), [str(library)])
    assert own_folder_refusal(str(shouted), [str(library / "refs")])
    assert own_folder_refusal(str(tmp_path / "elsewhere"), [str(library)]) is None

    monkeypatch.setattr(
        reference_folder_validator, "_get_blocklist", lambda: frozenset([str(library)])
    )
    assert validate_reference_folder_path(str(shouted / "private")) is not None
    assert validate_reference_folder_path(str(tmp_path / "elsewhere")) is None


def test_the_reference_scan_does_not_index_a_link_into_a_library_folder(
    server, tmp_path
):
    """The scan refuses a reference folder's link into any registered
    library's folder, so no row or thumbnail is made from the file it leads to.
    Positive controls: an ordinary file and a link to an ordinary location are
    indexed."""
    other = server.library_registry.create(str(tmp_path / "other"), "Other")
    secret = Path(other.path) / "private.png"
    Image.new("RGB", (8, 8), (90, 10, 200)).save(secret, format="PNG")
    elsewhere = tmp_path / "elsewhere" / "target.png"
    _write_distinct_png(elsewhere)
    folder = tmp_path / "refs"
    folder.mkdir()
    _write_png(str(folder / "ok.png"))
    os.symlink(elsewhere, folder / "link.png")
    os.symlink(secret, folder / "into-data.png")
    # A video's date is read from its header, by a path of its own.
    secret_clip = Path(other.path) / "private.mp4"
    secret_clip.write_bytes(b"\0\0\0\x0cfreeprv1")
    (folder / "clip.mp4").write_bytes(b"\0\0\0\x0cfreeown1")
    os.symlink(secret_clip, folder / "into-data.mp4")
    rf_id = _add_reference_folder(server, str(folder))
    try:
        ReferenceFolderScanTask(
            database=server.vault.db,
            folder_id=rf_id,
            folder_path=str(folder),
            resolved_path=str(folder),
            open_picture=server.vault.open_picture,
        )._run_task()
    finally:
        server.library_registry.forget(other.id)

    indexed = server.vault.db.run_task(
        lambda session: session.exec(
            select(Picture.file_path).where(Picture.reference_folder_id == rf_id)
        ).all()
    )
    assert sorted(os.path.basename(path) for path in indexed) == [
        "clip.mp4",
        "link.png",
        "ok.png",
    ]


def test_a_reference_link_target_swapped_after_its_check_is_not_read(
    tmp_path, monkeypatch
):
    """A link put in place of the target between the check and the open fails
    the open."""
    allowed = tmp_path / "allowed"
    library = allowed / "library"
    library.mkdir(parents=True)
    secret = library / "private.png"
    secret.write_bytes(b"private")
    target = allowed / "target.png"
    target.write_bytes(b"ordinary")
    folder = tmp_path / "refs"
    folder.mkdir()
    os.symlink(target, folder / "link.png")
    check = reference_folder_validator.reference_link_refusal

    def check_then_swap(path, *folders):
        refusal = check(path, *folders)
        target.unlink()
        os.symlink(secret, target)
        return refusal

    monkeypatch.setattr(
        reference_folder_validator, "reference_link_refusal", check_then_swap
    )
    with pytest.raises(OSError, match="changed after it was checked"):
        reference_folder_validator.open_reference_picture(
            str(folder / "link.png"), [str(library)]
        ).close()


def test_a_stored_path_that_climbs_out_of_the_library_is_not_served(server, tmp_path):
    """A stored path whose `..` leads out of the library is refused by its
    spelling. The outside file exists, so a 404 here is the containment answer and not
    a missing file."""
    outside_file = tmp_path / "elsewhere.png"
    _write_distinct_png(outside_file)
    # `x` must exist: a missing intermediate folder makes the file unreachable by
    # the kernel as well, and the 404 would then prove nothing about containment.
    (tmp_path / "x").mkdir()
    climbing = os.path.join(str(tmp_path), "x", "..", "elsewhere.png")
    pic_id = _add_picture(server, climbing)
    assert server.vault.library_picture_path(climbing) is None
    owner = _log_in(server)
    try:
        refused = owner.get(f"/pictures/{pic_id}.png")
    finally:
        owner.close()
    assert refused.status_code == 404
    assert outside_file.read_bytes() not in refused.content


def test_a_library_symlink_pointing_outside_is_served_through_the_link(
    server, tmp_path
):
    """N5 positive control: a picture the owner symlinked into the library from
    elsewhere is served, as it was before containment was tightened."""
    target = tmp_path / "linked.png"
    _write_distinct_png(target)
    rel = "fs5-linked/library-link.png"
    full = os.path.join(server.vault.image_root, rel)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    os.symlink(target, full)
    try:
        pic_id = _add_picture(server, rel)
        owner = _log_in(server)
        try:
            served = owner.get(f"/pictures/{pic_id}.png")
        finally:
            owner.close()
        assert served.status_code == 200
        assert served.content == target.read_bytes()
        # The same stored path through the thumbnail route, which reads it via
        # library_picture_path: a symlink the owner made is not refused there.
        owner = _log_in(server)
        try:
            thumb = owner.get(f"/pictures/thumbnails/{pic_id}.webp")
        finally:
            owner.close()
        assert thumb.status_code == 200
    finally:
        shutil.rmtree(
            os.path.join(server.vault.image_root, "fs5-linked"), ignore_errors=True
        )


def test_a_library_picture_stored_relative_is_still_served(server):
    """Positive control for the library root: a relative path resolves under
    image_root and is served, as before."""
    rel = "fs3-positive/library-picture.png"
    full = os.path.join(server.vault.image_root, rel)
    _write_png(full)
    try:
        pic_id = _add_picture(server, rel)
        owner = _log_in(server)
        try:
            served = owner.get(f"/pictures/{pic_id}.png")
        finally:
            owner.close()
        assert served.status_code == 200
        assert served.content == Path(full).read_bytes()
    finally:
        shutil.rmtree(
            os.path.join(server.vault.image_root, "fs3-positive"), ignore_errors=True
        )


# ---------------------------------------------------------------------------
# Every derivative reads a stored path through one containment answer
# ---------------------------------------------------------------------------


def test_library_picture_path_is_the_containment_every_derivative_uses(
    server, tmp_path, monkeypatch
):
    folder = tmp_path / "refs"
    folder.mkdir()
    ok = folder / "ok.png"
    _write_png(str(ok))
    outside_file = tmp_path / "outside" / "elsewhere.png"
    _write_png(str(outside_file))
    _add_reference_folder(server, str(folder))

    assert server.vault.library_picture_path(str(ok)) == str(ok)
    assert server.vault.library_picture_path(str(outside_file)) is None
    assert server.vault.library_picture_path("sub/x.png") == os.path.join(
        server.vault.image_root, "sub/x.png"
    )

    def unreadable(*args, **kwargs):
        raise LibraryRootsUnavailable("test: the folder list cannot be read")

    monkeypatch.setattr(server.vault, "reference_folder_roots", unreadable)
    assert server.vault.library_picture_path(str(ok)) is None, "unknown refuses"


def _write_distinct_png(path, pnginfo=None) -> None:
    """A PNG whose bytes differ from _write_png's, so a byte match means a leak."""
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (8, 8), (10, 200, 90)).save(path, format="PNG", pnginfo=pnginfo)


def test_thumbnails_are_built_for_a_reference_picture_and_never_for_an_outside_one(
    server, tmp_path
):
    """FS-3 siblings, thumbnail side. Positive control: the reference picture
    still gets its thumbnail."""
    folder = tmp_path / "refs"
    folder.mkdir()
    ok = folder / "ok.png"
    _write_png(str(ok))
    outside_file = tmp_path / "outside" / "elsewhere.png"
    _write_distinct_png(outside_file)
    rf_id = _add_reference_folder(server, str(folder))
    ok_id = _add_picture(server, str(ok), rf_id)
    outside_id = _add_picture(server, str(outside_file))

    owner = _log_in(server)
    try:
        served = owner.get(f"/pictures/thumbnails/{ok_id}.webp")
        refused = owner.get(f"/pictures/thumbnails/{outside_id}.webp")
    finally:
        owner.close()

    assert served.status_code == 200
    assert served.content[:4] == b"RIFF"
    assert refused.status_code != 200


def test_a_cached_thumbnail_looks_up_none_of_pixlstash_own_folders(
    server, tmp_path, monkeypatch
):
    """A grid asks for a thumbnail per picture. Each one looked up every
    library's folder, and every folder above it, so every thumbnail was slow,
    and very slow for a hub copied from another computer. A library picture
    needs no folder looked up at all; a reference picture needs only its own
    path and the reference folders."""
    folder = tmp_path / "refs"
    _write_png(str(folder / "ref.png"))
    rf_id = _add_reference_folder(server, str(folder))
    ref_id = _add_picture(server, str(folder / "ref.png"), rf_id)
    _write_png(os.path.join(server.vault.image_root, "cached", "lib.png"))
    lib_id = _add_picture(server, "cached/lib.png")
    data = {canonical_path(f) for f in server.vault.data_folders()}
    looked_up = []
    real = reference_folder_validator._file_number

    owner = _log_in(server)
    try:
        for pic_id in (lib_id, ref_id):
            # The first request makes the thumbnail and looks the folders up.
            assert owner.get(f"/pictures/thumbnails/{pic_id}.webp").status_code == 200
        monkeypatch.setattr(
            reference_folder_validator,
            "_file_number",
            lambda path: looked_up.append(path) or real(path),
        )
        served = owner.get(f"/pictures/thumbnails/{lib_id}.webp")
        library_lookups = list(looked_up)
        served_ref = owner.get(f"/pictures/thumbnails/{ref_id}.webp")
    finally:
        owner.close()

    assert served.status_code == 200 and served_ref.status_code == 200
    assert library_lookups == []
    assert looked_up, "the reference picture is still checked"
    assert not data & set(looked_up)


def test_a_missing_folder_is_looked_up_at_most_once_across_many_thumbnails(
    server, tmp_path, monkeypatch
):
    """A hub or library copied from another computer names folders that are
    not here. On a Mac each lookup of such a path asks the automounter, and
    every thumbnail looked them all up. A missing library or reference folder
    is now looked up on the first request and not on the next ones. Positive
    control: the first request does look it up, and the thumbnail of a picture
    in the missing folder is still served from the cache."""
    missing_refs = "/home/you/old-refs"
    now = datetime.now(timezone.utc).isoformat()
    with server.hub.transaction() as conn:
        conn.execute(
            "INSERT INTO library (uuid, name, path, created_at, attached_at) "
            "VALUES (?, ?, ?, ?, ?)",
            ("test-old-library", "test-old-library", "/home/you/old-library", now, now),
        )
    try:
        folder = tmp_path / "refs"
        _write_png(str(folder / "ref.png"))
        ref_id = _add_picture(
            server, str(folder / "ref.png"), _add_reference_folder(server, str(folder))
        )
        gone = f"{missing_refs}/gone.png"
        gone_id = _add_picture(
            server, gone, _add_reference_folder(server, missing_refs)
        )
        buffer = BytesIO()
        Image.new("RGB", (8, 8)).save(buffer, format="WEBP")
        ImageUtils.write_thumbnail_bytes(
            server.vault.image_root, gone, buffer.getvalue()
        )
        _write_png(os.path.join(server.vault.image_root, "cached", "lib.png"))
        lib_id = _add_picture(server, "cached/lib.png")

        lookups = []
        for name in ("stat", "lstat"):
            real = getattr(os, name)

            def counted(path, *args, _real=real, **kwargs):
                if str(path).startswith("/home/you"):
                    lookups.append(path)
                return _real(path, *args, **kwargs)

            monkeypatch.setattr(os, name, counted)

        owner = _log_in(server)
        try:
            first = [
                owner.get(f"/pictures/thumbnails/{i}.webp").status_code
                for i in (lib_id, ref_id, gone_id)
            ]
            first_lookups = len(lookups)
            # Inside the recheck window however slow the runner is.
            monkeypatch.setattr(
                vault_module, "MISSING_REFERENCE_FOLDER_RECHECK_S", 3600
            )
            for _ in range(5):
                for pic_id in (lib_id, ref_id, gone_id):
                    served = owner.get(f"/pictures/thumbnails/{pic_id}.webp")
                    assert served.status_code == 200
        finally:
            owner.close()
            monkeypatch.undo()
    finally:
        with server.hub.transaction() as conn:
            conn.execute("DELETE FROM library WHERE uuid = 'test-old-library'")

    assert first == [200, 200, 200]
    assert first_lookups, "the first request looks the missing folders up"
    assert lookups[first_lookups:] == []


def _serve_a_cached_thumbnail_from(
    server, folder, name="private.png"
) -> tuple[str, int]:
    """Register *folder* as a reference folder holding *name*, give the picture
    a cached thumbnail and serve it once, as the grid does. Answers the stored
    path and the picture id. The folder may be missing: the cached thumbnail is
    served all the same."""
    stored = str(folder / name)
    pic_id = _add_picture(server, stored, _add_reference_folder(server, str(folder)))
    buffer = BytesIO()
    Image.new("RGB", (8, 8)).save(buffer, format="WEBP")
    ImageUtils.write_thumbnail_bytes(server.vault.image_root, stored, buffer.getvalue())
    owner = _log_in(server)
    try:
        assert owner.get(f"/pictures/thumbnails/{pic_id}.webp").status_code == 200
    finally:
        owner.close()
    return stored, pic_id


def test_a_link_that_appears_in_a_missing_reference_folder_is_followed_by_every_read(
    server, tmp_path, monkeypatch
):
    """A cached thumbnail does not look up a missing reference folder again for
    a moment. Everything that reads the original still does: a link into
    PixlStash's own folder put in its place meanwhile is refused for the
    owner's raw readers (export, plugins, a move all take this path), at the
    checked open and for a share link. Positive control: the cached thumbnail
    is still served."""
    monkeypatch.setattr(vault_module, "MISSING_REFERENCE_FOLDER_RECHECK_S", 3600)
    own = tmp_path / "pixlstash-data"
    _write_distinct_png(own / "private.png")
    monkeypatch.setattr("pixlstash.vault.user_data_dir", lambda *a, **k: str(own))
    unplugged = tmp_path / "unplugged"
    stored, pic_id = _serve_a_cached_thumbnail_from(server, unplugged)

    unplugged.symlink_to(own, target_is_directory=True)

    owner = _log_in(server)
    try:
        cached = owner.get(f"/pictures/thumbnails/{pic_id}.webp")
    finally:
        owner.close()
    assert cached.status_code == 200, "the cached thumbnail is still served"
    assert server.vault.library_picture_path(stored) is None
    with pytest.raises(OSError):
        server.vault.open_picture(stored)
    assert server.vault.contained_picture_path(stored) is None
    with pytest.raises(OSError):
        server.vault.open_contained_picture(stored)
    assert str(unplugged) not in server.vault.reference_folder_roots()
    assert server.vault.cached_bitmap_source(stored) is None, "looked up since"


def test_a_purge_never_deletes_through_a_link_that_appears_in_a_missing_folder(
    server, tmp_path, monkeypatch
):
    """Found in the security review of #5218. A cached thumbnail leaves a
    missing reference folder unlooked-up for a moment. A purge in that moment
    must still look it up: a link into PixlStash's own folder put in its place
    would otherwise let it delete a file there. Positive control: a purge of a
    file in a reference folder that is there deletes it."""
    monkeypatch.setattr(vault_module, "MISSING_REFERENCE_FOLDER_RECHECK_S", 3600)
    own = tmp_path / "pixlstash-data"
    private = own / "private.png"
    _write_distinct_png(private)
    sha = ImageUtils.calculate_hash_from_file_path(str(private))
    monkeypatch.setattr("pixlstash.vault.user_data_dir", lambda *a, **k: str(own))
    unplugged = tmp_path / "unplugged"
    stored, _ = _serve_a_cached_thumbnail_from(server, unplugged)
    present = tmp_path / "present"
    doomed = present / "doomed.png"
    _write_distinct_png(doomed)
    _add_reference_folder(server, str(present))

    unplugged.symlink_to(own, target_is_directory=True)
    remove_picture_files_and_reconcile_ledger(
        server.vault, [(None, stored, True, sha), (None, str(doomed), True, sha)], set()
    )

    assert private.exists()
    assert not doomed.exists()


def test_a_present_folder_without_file_numbers_is_not_missing(
    server, tmp_path, monkeypatch
):
    """Some filesystems give every file the number 0. A folder there is not
    missing: its links are followed and a rotated picture's thumbnail is
    dropped. Found in the security review of #5218."""
    folder = tmp_path / "numberless"
    _write_png(str(folder / "private.png"))
    real_stat = os.stat

    def numberless(path, *args, **kwargs):
        found = real_stat(path, *args, **kwargs)
        if not str(path).startswith(str(folder)):
            return found
        fields = list(found[:10])
        fields[1] = 0
        return os.stat_result(fields)

    monkeypatch.setattr(os, "stat", numberless)
    stored, _ = _serve_a_cached_thumbnail_from(server, folder)
    assert reference_folder_validator._file_number(str(folder)) is None

    assert not server.vault.in_missing_reference_folder(stored)


def _reporting_the_number_of(monkeypatch, path: Path, number) -> None:
    """Make ``os.stat`` of *path* report the device and file number *number*,
    as a filesystem does that gives a deleted folder's number to a new one."""
    real_stat = os.stat

    def reused(target, *args, **kwargs):
        found = real_stat(target, *args, **kwargs)
        if os.path.normpath(str(target)) != str(path):
            return found
        fields = list(found[:10])
        fields[1], fields[2] = number[1], number[0]
        return os.stat_result(fields)

    monkeypatch.setattr(os, "stat", reused)


def test_a_new_folder_with_a_deleted_library_folders_number_is_a_root(
    server, tmp_path, monkeypatch
):
    """A filesystem gives a deleted folder's file number to the next folder
    made. PixlStash's own folders are kept as they were looked up, so a new
    reference folder with the number of a library folder deleted since was
    refused as that library's (the e2e run of #5218). Positive control:
    before the library folder is deleted, a folder inside it is refused."""
    own = tmp_path / "archive-library"
    own.mkdir()
    monkeypatch.setattr("pixlstash.vault.user_data_dir", lambda *a, **k: str(own))
    inside = own / "refs"
    inside.mkdir()
    _add_reference_folder(server, str(inside))
    assert str(inside) not in server.vault.reference_folder_roots()
    found = os.stat(own)
    number = (found.st_dev, found.st_ino)

    shutil.rmtree(own)
    new = tmp_path / "new-refs"
    new.mkdir()
    _reporting_the_number_of(monkeypatch, new, number)
    _add_reference_folder(server, str(new))

    assert str(new) in server.vault.reference_folder_roots()


@pytest.mark.parametrize("reader", ["path", "open"])
def test_a_link_into_a_folder_with_a_deleted_library_folders_number_is_read(
    server, tmp_path, monkeypatch, reader
):
    """The same file number reuse, for one picture: a reference picture that is
    a link into a new folder with a deleted library folder's number is not
    refused as that library's. Positive control: while the library folder is
    there, a link into it is refused."""
    own = tmp_path / "archive-library"
    _write_distinct_png(own / "private.png")
    monkeypatch.setattr("pixlstash.vault.user_data_dir", lambda *a, **k: str(own))
    refs = tmp_path / "refs"
    refs.mkdir()
    _add_reference_folder(server, str(refs))
    (refs / "linked.png").symlink_to(own / "private.png")
    stored = str(refs / "linked.png")
    assert server.vault.library_picture_path(stored) is None
    found = os.stat(own)
    number = (found.st_dev, found.st_ino)

    shutil.rmtree(own)
    elsewhere = tmp_path / "elsewhere"
    _write_distinct_png(elsewhere / "private.png")
    _reporting_the_number_of(monkeypatch, elsewhere, number)
    (refs / "linked.png").unlink()
    (refs / "linked.png").symlink_to(elsewhere / "private.png")

    if reader == "path":
        assert server.vault.library_picture_path(stored) == stored
    else:
        server.vault.open_picture(stored).close()


def test_a_library_moved_and_replaced_by_a_link_is_seen_without_a_restart(
    server, tmp_path, monkeypatch
):
    """PixlStash's own folders are kept as they were looked up while their list
    stays the same. A library folder copied into a reference folder and
    replaced by a link to the copy is seen at the next look, without a
    restart. Positive control: before the move the reference folder is a root.
    Found in the security review of #5218."""
    own = tmp_path / "library-data"
    own.mkdir()
    monkeypatch.setattr("pixlstash.vault.user_data_dir", lambda *a, **k: str(own))
    refs = tmp_path / "refs"
    refs.mkdir()
    _add_reference_folder(server, str(refs))
    assert str(refs) in server.vault.reference_folder_roots()

    shutil.move(str(own), str(refs / "library-data"))
    own.symlink_to(refs / "library-data", target_is_directory=True)
    monkeypatch.setattr(vault_module, "OWN_FOLDER_RECHECK_S", 0)

    assert str(refs) not in server.vault.reference_folder_roots()


def test_the_thumbnail_sweep_never_renders_an_outside_file(server, tmp_path):
    """N3: the background sweep (off in this module, so run here by hand)
    renders the reference picture and writes nothing for the outside one, and
    after it the thumbnail route still refuses it."""
    folder = tmp_path / "refs"
    folder.mkdir()
    ok = folder / "ok.png"
    _write_png(str(ok))
    outside_file = tmp_path / "outside" / "elsewhere.png"
    _write_distinct_png(outside_file)
    rf_id = _add_reference_folder(server, str(folder))
    _add_picture(server, str(ok), rf_id)
    outside_id = _add_picture(server, str(outside_file))
    image_root = server.vault.image_root

    finder = MissingThumbnailFinder(server.vault.db, server.vault.library_picture_path)
    task = finder.find_task()
    assert task is not None and outside_id in task.params["picture_ids"]
    try:
        task._run_task()
    finally:
        finder.on_task_complete(task, None)

    assert os.path.isfile(ImageUtils.get_thumbnail_path(image_root, str(ok)))
    assert not os.path.exists(
        ImageUtils.get_thumbnail_path(image_root, str(outside_file))
    )
    owner = _log_in(server)
    try:
        refused = owner.get(f"/pictures/thumbnails/{outside_id}.webp")
    finally:
        owner.close()
    assert refused.status_code == 404


def test_a_cached_bitmap_of_an_outside_file_is_never_served(server, tmp_path):
    """N3: whatever put it there (an older sweep, a restored archive), a bitmap
    cached under a refused row's path is not served: the thumbnail and the
    storyboard answer 404. Positive control: a reference video's cached
    storyboard is served."""
    folder = tmp_path / "refs"
    folder.mkdir()
    ok = folder / "ok.mp4"
    ok.write_bytes(b"not decoded: the cache is served first")
    outside_file = tmp_path / "outside" / "elsewhere.mp4"
    outside_file.parent.mkdir()
    outside_file.write_bytes(b"outside")
    rf_id = _add_reference_folder(server, str(folder))
    ok_id = _add_picture(server, str(ok), rf_id)
    outside_id = _add_picture(server, str(outside_file))
    image_root = server.vault.image_root
    cached = b"RIFF-cached-bitmap-of-the-outside-file"
    ImageUtils.write_thumbnail_bytes(image_root, str(outside_file), cached)
    for stored in (str(outside_file), str(ok)):
        ImageUtils.write_derived_media_bytes(image_root, stored, "storyboard", cached)

    owner = _log_in(server)
    try:
        thumb = owner.get(f"/pictures/thumbnails/{outside_id}.webp")
        board = owner.get(f"/pictures/storyboards/{outside_id}.webp")
        served = owner.get(f"/pictures/storyboards/{ok_id}.webp")
    finally:
        owner.close()
    assert thumb.status_code == 404
    assert board.status_code == 404
    assert served.status_code == 200
    assert served.content == cached


def test_the_export_zip_holds_a_reference_picture_and_not_an_outside_one(
    server, tmp_path
):
    """FS-3 siblings, export side. Positive control: the reference picture is
    in the zip with its own bytes."""
    from tests.utils import API_PREFIX

    folder = tmp_path / "refs"
    folder.mkdir()
    ok = folder / "ok.png"
    _write_png(str(ok))
    outside_file = tmp_path / "outside" / "elsewhere.png"
    _write_distinct_png(outside_file)
    rf_id = _add_reference_folder(server, str(folder))
    _add_picture(server, str(ok), rf_id)
    _add_picture(server, str(outside_file))

    owner = _log_in(server)
    try:
        started = owner.get("/pictures/export")
        assert started.status_code == 200, started.text
        task_id = started.json()["task_id"]
        status = {}
        for _ in range(300):
            status = owner.get(
                f"{API_PREFIX}/pictures/export/status", params={"task_id": task_id}
            ).json()
            if status.get("status") in ("completed", "failed"):
                break
            time.sleep(0.1)
        assert status.get("status") == "completed", status
        downloaded = owner.get(f"{API_PREFIX}/pictures/export/download/{task_id}")
    finally:
        owner.close()

    with zipfile.ZipFile(BytesIO(downloaded.content)) as zf:
        contents = [zf.read(name) for name in zf.namelist()]
    assert ok.read_bytes() in contents
    assert outside_file.read_bytes() not in contents


def test_the_project_export_holds_a_reference_picture_and_not_an_outside_one(
    server, tmp_path
):
    """The project ZIP takes a person's and a set's pictures from a reference
    folder too, and still leaves out a file outside the library's folders.
    Two people, sets or attachments whose names are one path on Windows or macOS
    stay apart."""
    folder = tmp_path / "refs"
    folder.mkdir()
    ok = folder / "ok.png"
    _write_png(str(ok))
    outside_file = tmp_path / "outside" / "elsewhere.png"
    _write_distinct_png(outside_file)
    rf_id = _add_reference_folder(server, str(folder))
    picture_ids = [
        _add_picture(server, str(ok), rf_id),
        _add_picture(server, str(outside_file)),
    ]

    def _file_under_project(session):
        project = Project(name="Export refs")
        session.add(project)
        session.flush()
        for face_index, (person_name, set_name) in enumerate(
            [("Ada/B", "Trip/a"), ("ada:b", "trip:A")]
        ):
            person = Character(name=person_name)
            picture_set = PictureSet(name=set_name)
            session.add_all([person, picture_set])
            session.flush()
            session.add_all(
                [
                    CharacterProjectMember(
                        character_id=person.id, project_id=project.id
                    ),
                    PictureSetProjectMember(
                        set_id=picture_set.id, project_id=project.id
                    ),
                ]
            )
            for picture_id in picture_ids:
                session.add_all(
                    [
                        Face(
                            picture_id=picture_id,
                            face_index=face_index,
                            character_id=person.id,
                        ),
                        PictureSetMember(set_id=picture_set.id, picture_id=picture_id),
                    ]
                )
        session.commit()
        return project.id

    project_id = server.vault.db.run_task(_file_under_project)
    owner = _log_in(server)
    try:
        for name in ("Notes.txt", "notes.txt"):
            added = owner.post(
                f"/projects/{project_id}/attachments",
                files={"file": (name, name.encode(), "text/plain")},
            )
            assert added.status_code in (200, 201), added.text
        resp = owner.get(f"/projects/{project_id}/export")
    finally:
        owner.close()

    assert resp.status_code == 200, resp.text
    with zipfile.ZipFile(BytesIO(resp.content)) as zf:
        members = {n: zf.read(n) for n in zf.namelist()}
    attachments = {n: data for n, data in members.items() if "/attachments/" in n}
    assert attachments == {
        "Export refs/attachments/Notes.txt": b"Notes.txt",
        "Export refs/attachments/notes (1).txt": b"notes.txt",
    }
    pictures = [(n, data) for n, data in members.items() if "/pictures/" in n]
    assert sorted(pictures) == [
        (f"Export refs/{member}", ok.read_bytes())
        for member in (
            "characters/Ada_B/pictures/Ada_B_001.png",
            "characters/ada_b (1)/pictures/ada_b_001.png",
            "picture_sets/Trip_a/pictures/Trip_a_001.png",
            "picture_sets/trip_A (1)/pictures/trip_A_001.png",
        )
    ]


def test_the_location_view_check_reads_a_reference_picture_and_not_an_outside_one(
    server, tmp_path
):
    from pixlstash.services import location_angles

    folder = tmp_path / "refs"
    folder.mkdir()
    ok = folder / "ok.png"
    _write_png(str(ok))
    outside_file = tmp_path / "outside" / "elsewhere.png"
    _write_distinct_png(outside_file)
    ok_id = _add_picture(server, str(ok), _add_reference_folder(server, str(folder)))
    outside_id = _add_picture(server, str(outside_file))

    (view,) = location_angles.check_restored(server, ok_id, [(ok_id, ok_id)])
    assert view["restored_id"] == ok_id
    with pytest.raises(location_angles.SheetUnreadable):
        location_angles.check_restored(server, outside_id, [(ok_id, ok_id)])


def test_a_plugin_run_reads_a_reference_picture_and_not_an_outside_one(
    server, tmp_path
):
    from pixlstash.image_plugins.service import _load_input_images

    folder = tmp_path / "refs"
    folder.mkdir()
    ok = folder / "ok.png"
    _write_png(str(ok))
    outside_file = tmp_path / "outside" / "elsewhere.png"
    _write_distinct_png(outside_file)
    ok_id = _add_picture(server, str(ok), _add_reference_folder(server, str(folder)))
    outside_id = _add_picture(server, str(outside_file))

    ((_picture, _image, _format, read),) = _load_input_images(server, [ok_id])
    assert read == str(ok)
    with pytest.raises(ValueError, match="Picture file missing"):
        _load_input_images(server, [outside_id])


def test_the_location_shots_read_a_reference_video_and_not_an_outside_one(
    server, tmp_path, monkeypatch
):
    from pixlstash.services import location_angles

    read = []

    def sharpest_frames(path, ends_on_picture=False):
        read.append(path)
        raise location_angles.ShotsNotFound("Stop after the read.")

    monkeypatch.setattr(location_angles, "sharpest_frames", sharpest_frames)
    folder = tmp_path / "refs"
    folder.mkdir()
    ok = folder / "ok.mp4"
    ok.write_bytes(b"video")
    outside_file = tmp_path / "outside" / "elsewhere.mp4"
    outside_file.parent.mkdir()
    outside_file.write_bytes(b"video")
    ok_id = _add_picture(server, str(ok), _add_reference_folder(server, str(folder)))
    outside_id = _add_picture(server, str(outside_file))

    with pytest.raises(location_angles.ShotsNotFound):
        location_angles.frames_of_video(server, ok_id, 2)
    with pytest.raises(location_angles.SheetUnreadable):
        location_angles.frames_of_video(server, outside_id, 2)
    assert read == [str(ok)]


def test_the_things_view_reads_a_reference_picture_and_not_an_outside_one(
    server, tmp_path, monkeypatch
):
    from pixlstash.services import location_angles

    read = []

    def describe_regions(paths):
        read.extend(paths)
        return {}

    monkeypatch.setattr(
        server.vault,
        "_engine",
        types.SimpleNamespace(describe_regions=describe_regions),
        raising=False,
    )
    folder = tmp_path / "refs"
    folder.mkdir()
    ok = folder / "ok.png"
    _write_png(str(ok))
    outside_file = tmp_path / "outside" / "elsewhere.png"
    _write_distinct_png(outside_file)
    ok_id = _add_picture(server, str(ok), _add_reference_folder(server, str(folder)))
    outside_id = _add_picture(server, str(outside_file))

    assert location_angles.things_in_picture(server, ok_id) == []
    with pytest.raises(location_angles.SheetUnreadable):
        location_angles.things_in_picture(server, outside_id)
    assert read == [str(ok)]


# ---------------------------------------------------------------------------
# The blocklists and the reachability verdicts read the rows as stored
# ---------------------------------------------------------------------------


def test_the_blocklists_keep_an_invalid_root_row_that_the_allowlists_drop(
    server, tmp_path
):
    ordinary = tmp_path / "photos"
    ordinary.mkdir()
    _add_reference_folder(server, "/")
    _add_reference_folder(server, str(ordinary))

    assert "/" not in server.vault.reference_folder_roots()
    assert "/" in server.vault.reference_folder_roots(validated=False)
    assert "/" in watch_and_reference_folders(server.vault), "export blocklist"
    assert "/" in watch_folder_overlap_roots(server.vault)[1], "watch-folder blocklist"


class _RecordingWatcher:
    def __init__(self):
        self.watched = []

    def watch_folder(self, folder_id, path):
        self.watched.append(path)


def test_the_fs_watch_setup_never_watches_an_invalid_root(
    server, tmp_path, monkeypatch
):
    ordinary = tmp_path / "photos"
    ordinary.mkdir()
    _add_reference_folder(server, "/")
    _add_reference_folder(server, str(ordinary))
    watcher = _RecordingWatcher()
    monkeypatch.setattr(server.vault, "_ref_folder_watcher", watcher)

    server.vault._start_existing_folder_watches()

    assert "/" not in watcher.watched, "a watch on the whole disk"
    assert str(ordinary) in watcher.watched, "the ordinary folder is still watched"


# ---------------------------------------------------------------------------
# A reference original is deleted only when it is the file its row describes
# ---------------------------------------------------------------------------


def test_a_symlinked_reference_original_is_hashed_through_the_link_and_only_the_link_is_removed(
    tmp_path,
):
    """The hash the row is checked against is taken from what is read through
    the link, and the delete removes the link, never the file it points at.
    Positive: the link's content matches the row, so the link goes and its
    target stays. Negative: a link whose target differs from the row's hash is
    kept."""
    target = tmp_path / "elsewhere" / "real.png"
    _write_distinct_png(target)
    target_bytes = target.read_bytes()
    folder = tmp_path / "refs"
    folder.mkdir()
    link = folder / "link.png"
    os.symlink(target, link)
    image_root = str(tmp_path / "library")
    os.makedirs(image_root)
    sha = ImageUtils.calculate_hash_from_file_path(str(link))
    assert sha == ImageUtils.calculate_hash_from_file_path(str(target))

    unconfirmed = remove_picture_files(
        image_root, [(1, str(link), True, sha)], (str(folder),)
    )
    assert unconfirmed == []
    assert not os.path.lexists(link), "the link is removed"
    assert target.read_bytes() == target_bytes, "the target is untouched"

    other = tmp_path / "elsewhere" / "other.png"
    _write_png(str(other))
    stray = folder / "stray.png"
    os.symlink(other, stray)
    unconfirmed = remove_picture_files(
        image_root, [(2, str(stray), True, sha)], (str(folder),)
    )
    assert os.path.lexists(stray), "a link to a different file is kept"
    assert len(unconfirmed) == 1


def test_scrapheap_purge_keeps_a_reference_file_whose_content_is_not_its_rows(
    server, tmp_path
):
    """FS-2 / N6. A row naming a file under a valid reference root, whose hash
    is that of some other file, does not get its file deleted. Positive
    control: the same file, under the hash its row really stores, is deleted."""
    ordinary = tmp_path / "photos"
    ref = ordinary / "ref.png"
    _write_png(str(ref))
    other = tmp_path / "elsewhere" / "other.png"
    _write_distinct_png(other)
    image_root = str(tmp_path / "library")
    os.makedirs(image_root)
    other_sha = ImageUtils.calculate_hash_from_file_path(str(other))

    unconfirmed = remove_picture_files(
        image_root, [(1, str(ref), True, other_sha)], (str(ordinary),)
    )
    assert ref.is_file(), "a file that is not the row's picture is kept"
    assert len(unconfirmed) == 1

    unconfirmed = remove_picture_files(
        image_root, [(2, str(ref), True, None)], (str(ordinary),)
    )
    assert ref.is_file(), "a row with no hash proves nothing, so the file is kept"
    assert len(unconfirmed) == 1

    own_sha = ImageUtils.calculate_hash_from_file_path(str(ref))
    unconfirmed = remove_picture_files(
        image_root, [(3, str(ref), True, own_sha)], (str(ordinary),)
    )
    assert not ref.exists(), "the file its row really names is still purged"
    assert unconfirmed == []


def _miss_first_stats(monkeypatch, path, count):
    """Make the first *count* ``os.stat`` of *path* fail and later ones work, as
    on a network share that drops out for a moment. Returns the failed calls."""
    stat, missed = os.stat, []

    def flaky(name=".", *args, **kwargs):
        if name == path and len(missed) < count:
            missed.append(name)
            raise OSError(errno.EIO, "Input/output error", name)
        return stat(name, *args, **kwargs)

    monkeypatch.setattr(os, "stat", flaky)
    return missed


def test_scrapheap_purge_checks_a_reference_file_the_disk_missed_once(
    tmp_path, monkeypatch
):
    """A failed look at a reference file is not "no file there": taken as one it
    skips the content check, and the next look, which works, removes a file that
    is not the row's picture."""
    folder = tmp_path / "photos"
    ref = str(folder / "ref.png")
    _write_png(ref)
    image_root = str(tmp_path / "library")
    os.makedirs(image_root)
    missed = _miss_first_stats(monkeypatch, ref, 1)

    unconfirmed = remove_picture_files(
        image_root, [(1, ref, True, "another picture's hash")], (str(folder),)
    )

    assert missed
    assert os.path.isfile(ref)
    assert len(unconfirmed) == 1


@pytest.mark.parametrize("count", [1, 2])
def test_scrapheap_purge_does_not_report_a_file_the_disk_missed_as_gone(
    tmp_path, monkeypatch, count
):
    """The file is there, so either it goes or it is reported as kept."""
    image_root = str(tmp_path / "library")
    doomed = os.path.join(image_root, "doomed.png")
    _write_png(doomed)
    missed = _miss_first_stats(monkeypatch, doomed, count)

    unconfirmed = remove_picture_files(image_root, [(1, "doomed.png", False, None)])

    assert missed
    assert os.path.exists(doomed) == bool(unconfirmed)


# ---------------------------------------------------------------------------
# The public share link reads a stored path through the same containment
# ---------------------------------------------------------------------------


def test_the_share_link_serves_a_reference_picture_and_refuses_an_outside_path(
    server, tmp_path, monkeypatch
):
    """FS-3 / N7. The share route is auth-excluded and resolves its token through
    three share_service functions, which are stood in for here so the route's own
    containment is what is under test. Positive control: the reference picture is
    served with its bytes."""
    from types import SimpleNamespace

    from pixlstash.services import share_service

    folder = tmp_path / "refs"
    folder.mkdir()
    ok = folder / "ok.png"
    _write_png(str(ok))
    outside_file = tmp_path / "outside" / "elsewhere.png"
    _write_distinct_png(outside_file)
    rf_id = _add_reference_folder(server, str(folder))
    ok_id = _add_picture(server, str(ok), rf_id)
    outside_id = _add_picture(server, str(outside_file))

    tokens = {
        "tok-ok": SimpleNamespace(resource_id=ok_id, watermark=False, user_id=None),
        "tok-out": SimpleNamespace(
            resource_id=outside_id, watermark=False, user_id=None
        ),
    }
    pictures = {
        ok_id: SimpleNamespace(id=ok_id, format="png", file_path=str(ok)),
        outside_id: SimpleNamespace(
            id=outside_id, format="png", file_path=str(outside_file)
        ),
    }
    monkeypatch.setattr(
        share_service,
        "validate_picture_share_token",
        lambda auth, name: tokens.get(name),
    )
    monkeypatch.setattr(
        share_service, "share_token_is_for_active_library", lambda auth, tok: True
    )
    monkeypatch.setattr(
        share_service, "get_shared_picture", lambda vault, pid: pictures[pid]
    )

    client = TestClient(server.api)
    try:
        # Absolute, so the conftest leaves the path unprefixed (as the share tests do).
        served = client.get("http://testserver/share/tok-ok.png")
        refused = client.get("http://testserver/share/tok-out.png")
    finally:
        client.close()

    assert served.status_code == 200
    assert served.content == ok.read_bytes()
    assert refused.status_code == 404
    assert outside_file.read_bytes() not in refused.content


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no named pipes on Windows")
def test_a_named_pipe_swapped_in_after_the_file_check_holds_no_request(
    server, monkeypatch
):
    """The picture and share routes test the path with ``os.path.isfile``
    before they read it, so a named pipe reaches their reads only if it is
    swapped in after that check; the check is made to pass here in place of the
    swap. Each read, and the anomaly route's, refuses the pipe instead of
    waiting for a writer. Positive control: a regular picture is still read by
    each."""
    root = server.vault.image_root
    pipe_path = os.path.join(root, "pipe.png")
    _write_png(os.path.join(root, "ok.png"))
    is_file = os.path.isfile
    monkeypatch.setattr(os.path, "isfile", lambda p: p == pipe_path or is_file(p))
    # Orientation 6 sends a PNG through the decode; a token that strips the
    # metadata sends an upright one through the strip's read.
    ids = {
        (name, orientation): _add_picture(server, name, orientation=orientation)
        for name in ("pipe.png", "ok.png")
        for orientation in (6, 1)
    }
    tokens = {
        f"tok-{name}-{orientation}": types.SimpleNamespace(
            resource_id=pic_id,
            watermark=False,
            user_id=None,
            strip_metadata=orientation == 1,
        )
        for (name, orientation), pic_id in ids.items()
    }
    monkeypatch.setattr(
        share_service, "validate_picture_share_token", lambda auth, n: tokens.get(n)
    )
    monkeypatch.setattr(
        share_service, "share_token_is_for_active_library", lambda auth, tok: True
    )
    monkeypatch.setattr(
        server.vault,
        "_engine",
        types.SimpleNamespace(
            pixlstash_tagger_service=types.SimpleNamespace(version=lambda: 1)
        ),
    )
    region = {"boxes": [], "diffuse": True, "heatmap": None}
    monkeypatch.setattr(
        server.vault,
        "_task_runner",
        types.SimpleNamespace(
            submit_and_wait=lambda task, timeout: AnomalyRegionResult(
                AnomalyRegionOutcome.OK, region, 1
            )
        ),
    )

    owner = _log_in(server)
    try:
        with named_pipe(pipe_path) as freed:
            answers = {}
            for name in ("pipe.png", "ok.png"):
                turned, upright = ids[(name, 6)], ids[(name, 1)]
                stripping = bearer_client(
                    server,
                    mint_read_token(
                        owner,
                        name,
                        resource_type="picture",
                        resource_id=upright,
                        watermark=False,
                        strip_metadata=True,
                    ),
                )
                answers[name] = [
                    owner.get(f"/pictures/{turned}.png").status_code,
                    stripping.get(f"/pictures/{upright}.png").status_code,
                    owner.get(
                        f"/pictures/{turned}/anomaly_region", params={"tag": "hand"}
                    ).status_code,
                ] + [
                    # Absolute, so the conftest leaves the path unprefixed.
                    owner.get(f"http://testserver/share/tok-{name}-{o}.png").status_code
                    for o in (6, 1)
                ]
                stripping.close()
    finally:
        owner.close()

    assert freed == []
    assert answers["pipe.png"] == [500, 404, 404, 404, 404]
    assert answers["ok.png"] == [200] * 5


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no named pipes on Windows")
def test_a_named_pipe_in_a_pictures_place_holds_no_set_or_character_thumbnail(
    server,
):
    """The set collage and a character's face thumbnail read a picture with no
    file check before it. A named pipe there is refused instead of waited on:
    its card in the collage is left blank and its face thumbnail answers 404.
    Positive control: a regular picture is still drawn by both."""
    root = server.vault.image_root
    Image.new("RGB", (64, 64), (220, 20, 20)).save(os.path.join(root, "ok.png"))
    ids = {name: _add_picture(server, name) for name in ("pipe.png", "ok.png")}

    def _add_face(session, picture_id, character_id):
        session.add(
            Face(
                picture_id=picture_id,
                frame_index=0,
                face_index=0,
                character_id=character_id,
                bbox=[0, 0, 32, 32],
            )
        )
        session.commit()

    def _wipe(session):
        session.exec(delete(Face))
        session.exec(delete(PictureSetMember))
        session.exec(delete(Character))
        session.exec(delete(PictureSet))
        session.commit()

    owner = _log_in(server)
    try:
        with named_pipe(os.path.join(root, "pipe.png")) as freed:
            made = owner.post("/picture_sets", json={"name": "Fan"})
            set_id = made.json()["picture_set"]["id"]
            for pic_id in ids.values():
                owner.post(f"/picture_sets/{set_id}/members/{pic_id}")
            fan = owner.get(f"/picture_sets/{set_id}/thumbnail")
            faces = {}
            for name, pic_id in ids.items():
                made = owner.post("/characters", json={"name": name})
                char_id = made.json()["character"]["id"]
                server.vault.db.run_task(_add_face, pic_id, char_id)
                faces[name] = owner.get(f"/characters/{char_id}/thumbnail")
    finally:
        owner.close()
        server.vault.db.run_task(_wipe)

    assert freed == []
    assert fan.status_code == 200
    fan_pixels = Image.open(BytesIO(fan.content)).convert("RGB").getdata()
    assert any(r > 200 and g < 60 and b < 60 for r, g, b in fan_pixels)
    assert faces["pipe.png"].status_code == 404
    assert faces["ok.png"].status_code == 200
    r, g, b = (
        Image.open(BytesIO(faces["ok.png"].content)).convert("RGB").getpixel((128, 128))
    )
    assert r > 200 and g < 60 and b < 60, (r, g, b)


_SECRET_GRAPH = {
    "4": {
        "class_type": "CheckpointLoaderSimple",
        "inputs": {"ckpt_name": "example-secret.safetensors"},
    }
}


def _reference_links(server, tmp_path):
    """A reference folder holding two links: ``out`` to a file outside every
    library root, which carries a ComfyUI graph, and ``in`` to a file beside it
    in the folder. Returns the two picture ids and the two targets."""
    outside = tmp_path / "outside" / "secret.png"
    graph = PngInfo()
    graph.add_text("prompt", json.dumps(_SECRET_GRAPH))
    _write_distinct_png(outside, graph)
    folder = tmp_path / "refs"
    folder.mkdir()
    inside = folder / "kept.png"
    _write_png(str(inside))
    os.symlink(outside, folder / "out.png")
    os.symlink(inside, folder / "in.png")
    rf_id = _add_reference_folder(server, str(folder))
    ids = {
        name: _add_picture(server, str(folder / f"{name}.png"), rf_id, format="PNG")
        for name in ("out", "in")
    }
    return ids, {"out": outside.read_bytes(), "in": inside.read_bytes()}


def test_a_share_recipient_is_not_sent_a_file_a_link_leads_to_outside_the_library(
    server, tmp_path
):
    """§13. A link in a reference folder whose target lies outside every library
    root is served to the owner and refused to a share link's recipient, on the
    share route and on the picture route with a token tied to the picture.
    Positive control: a link that stays in the folder is served to both, and a
    byte range of it too."""
    ids, targets = _reference_links(server, tmp_path)

    owner = _log_in(server)
    anonymous = TestClient(server.api)
    served = {}
    try:
        for name, pid in ids.items():
            token = mint_read_token(
                owner,
                f"link {name}",
                resource_type="picture",
                resource_id=pid,
                watermark=False,
                strip_metadata=False,
            )
            recipient = bearer_client(server, token)
            try:
                served[name] = {
                    "owner": owner.get(f"/pictures/{pid}.png"),
                    "token": recipient.get(f"/pictures/{pid}.png"),
                    # Absolute, so the conftest leaves the path unprefixed.
                    "share link": anonymous.get(f"http://testserver/share/{token}.png"),
                    "range": recipient.get(
                        f"/pictures/{pid}.png", headers={"Range": "bytes=0-3"}
                    ),
                }
            finally:
                recipient.close()
    finally:
        anonymous.close()
        owner.close()

    out, kept = served["out"], served["in"]
    assert out["owner"].status_code == 200
    assert out["owner"].content == targets["out"]
    for route in ("token", "share link", "range"):
        assert out[route].status_code == 404, route
        assert targets["out"] not in out[route].content, route
    for route in ("owner", "token", "share link"):
        assert kept[route].status_code == 200, route
        assert kept[route].content == targets["in"], route
    assert kept["range"].status_code == 206
    assert kept["range"].content == targets["in"][:4]


def test_a_share_recipient_is_sent_the_whole_picture_for_a_range_too_long_to_read(
    server,
):
    """A ``Range`` number of more digits than ``int`` accepts is a header the
    server cannot read, so both share routes send the whole picture. Positive
    control: a range it can read is answered with those bytes alone."""
    picture = Path(server.vault.image_root) / "long-range.png"
    _write_png(str(picture))
    pid = _add_picture(server, str(picture), format="PNG")
    digits = "9" * 5000

    owner = _log_in(server)
    token = mint_read_token(
        owner,
        "long range",
        resource_type="picture",
        resource_id=pid,
        watermark=False,
        strip_metadata=False,
    )
    recipient = bearer_client(server, token)
    anonymous = TestClient(server.api)
    # The share link is absolute, so the conftest leaves the path unprefixed.
    routes = (
        (recipient, f"/pictures/{pid}.png"),
        (anonymous, f"http://testserver/share/{token}.png"),
    )
    try:
        for client, url in routes:
            part = client.get(url, headers={"Range": "bytes=0-3"})
            assert part.status_code == 206, url
            assert part.content == picture.read_bytes()[:4], url
            for span in (f"{digits}-", f"0-{digits}", f"-{digits}"):
                whole = client.get(url, headers={"Range": f"bytes={span}"})
                assert whole.status_code == 200, url
                assert whole.content == picture.read_bytes(), url
    finally:
        anonymous.close()
        recipient.close()
        owner.close()


def test_a_share_recipient_is_not_sent_a_cached_render_of_a_file_outside_the_library(
    server, tmp_path
):
    """§13. The link check runs before the render cache is looked up, so a turned
    copy cached beside a picture whose file leads outside the library is refused
    on both routes. Positive control: the cached copy of a picture inside the
    library is sent, so the cache is what would have answered."""
    root = server.vault.image_root
    outside = tmp_path / "outside" / "turned.png"
    _write_distinct_png(outside)
    inside = Path(root) / "cached-render-in.png"
    _write_png(str(inside))
    link = Path(root) / "cached-render-out.png"
    os.symlink(outside, link)
    renders = {}
    ids = {}
    for name, stored in (("in", inside), ("out", link)):
        ids[name] = _add_picture(server, stored.name, format="PNG", orientation=6)
        render = ImageUtils.render_cache_path(root, stored.name, ORIENTED_CACHE_SUFFIX)
        # Not a picture: only a cache hit can send these bytes.
        renders[name] = f"cached render of {name}".encode()
        Path(render).write_bytes(renders[name])

    owner = _log_in(server)
    anonymous = TestClient(server.api)
    served = {}
    try:
        for name, pid in ids.items():
            token = mint_read_token(
                owner,
                f"cached {name}",
                resource_type="picture",
                resource_id=pid,
                watermark=False,
                strip_metadata=False,
            )
            recipient = bearer_client(server, token)
            try:
                served[name] = {
                    "token": recipient.get(f"/pictures/{pid}.png"),
                    # Absolute, so the conftest leaves the path unprefixed.
                    "share link": anonymous.get(f"http://testserver/share/{token}.png"),
                }
            finally:
                recipient.close()
    finally:
        anonymous.close()
        owner.close()

    for route in ("token", "share link"):
        assert served["in"][route].status_code == 200, route
        assert served["in"][route].content == renders["in"], route
        assert served["out"][route].status_code == 404, route
        assert renders["out"] not in served["out"][route].content, route


def test_a_share_recipient_is_not_sent_a_library_file_a_reference_link_leads_to(
    server, tmp_path
):
    """§13. A reference picture is held only by a reference folder: a link in
    one that leads into the library's own folder is refused to a share link's
    recipient, original and preview. Positive control: the library file itself,
    shared as a library picture, is sent."""
    name = "reference-link-target.png"
    library_file = os.path.join(server.vault.image_root, name)
    _write_distinct_png(Path(library_file))
    folder = tmp_path / "refs"
    folder.mkdir()
    os.symlink(library_file, folder / "link.png")
    rf_id = _add_reference_folder(server, str(folder))
    link_id = _add_picture(server, str(folder / "link.png"), rf_id, format="PNG")
    library_id = _add_picture(server, name, format="PNG")
    target = Path(library_file).read_bytes()

    owner = _log_in(server)
    anonymous = TestClient(server.api)
    served = {}
    try:
        for pid in (link_id, library_id):
            token = mint_read_token(
                owner,
                f"picture {pid}",
                resource_type="picture",
                resource_id=pid,
                watermark=False,
                strip_metadata=False,
            )
            recipient = bearer_client(server, token)
            try:
                served[pid] = {
                    "token": recipient.get(f"/pictures/{pid}.png"),
                    # Absolute, so the conftest leaves the path unprefixed.
                    "share link": anonymous.get(f"http://testserver/share/{token}.png"),
                    "thumbnail": recipient.get(f"/pictures/thumbnails/{pid}.webp"),
                }
            finally:
                recipient.close()
    finally:
        anonymous.close()
        owner.close()

    refused, sent = served[link_id], served[library_id]
    statuses = {route: answer.status_code for route, answer in refused.items()}
    assert statuses == dict.fromkeys(refused, 404)
    for route in ("token", "share link"):
        assert target not in refused[route].content, route
        assert sent[route].status_code == 200, route
        assert sent[route].content == target, route


def test_a_share_recipient_is_not_sent_a_library_file_through_a_folder_holding_the_library(
    server,
):
    """§13. A reference folder that holds the library's own folder holds no
    reference picture for a share link's recipient: a link at its top that
    leads to a library file is refused."""
    name = "outer-link-target.png"
    library_file = os.path.join(server.vault.image_root, name)
    _write_distinct_png(Path(library_file))
    outer = os.path.dirname(server.vault.image_root)
    link = os.path.join(outer, "outer-link.png")
    os.symlink(library_file, link)
    try:
        rf_id = _add_reference_folder(server, outer)
        link_id = _add_picture(server, link, rf_id, format="PNG")
        owner = _log_in(server)
        anonymous = TestClient(server.api)
        try:
            token = mint_read_token(
                owner,
                f"picture {link_id}",
                resource_type="picture",
                resource_id=link_id,
                watermark=False,
                strip_metadata=False,
            )
            recipient = bearer_client(server, token)
            try:
                answers = {
                    "token": recipient.get(f"/pictures/{link_id}.png"),
                    # Absolute, so the conftest leaves the path unprefixed.
                    "share link": anonymous.get(f"http://testserver/share/{token}.png"),
                }
            finally:
                recipient.close()
        finally:
            anonymous.close()
            owner.close()
    finally:
        os.remove(link)

    target = Path(library_file).read_bytes()
    for route, answer in answers.items():
        assert answer.status_code == 404, route
        assert target not in answer.content, route


def test_a_share_recipient_gets_nothing_built_from_a_file_a_link_leads_outside(
    server, tmp_path
):
    """§13, the routes that build something from the file. Through a link whose
    target lies outside every library root, the owner gets the thumbnail, the
    file's metadata and its ComfyUI graph; a share link's recipient gets none of
    them, though the owner's read cached the thumbnail first. Positive control:
    the recipient gets the thumbnail of the link that stays inside."""
    ids, _ = _reference_links(server, tmp_path)
    secret = "example-secret.safetensors"

    owner = _log_in(server)
    try:
        answers = {}
        for name, pid in ids.items():
            token = mint_read_token(
                owner,
                f"link {name}",
                resource_type="picture",
                resource_id=pid,
                watermark=False,
                strip_metadata=False,
            )
            recipient = bearer_client(server, token)
            try:
                for who, client in (("owner", owner), ("token", recipient)):
                    answers[name, who] = {
                        "thumbnail": client.get(f"/pictures/thumbnails/{pid}.webp"),
                        "metadata": client.get(f"/pictures/{pid}/metadata"),
                        "graph": client.get(f"/comfyui/pictures/{pid}/workflow"),
                    }
            finally:
                recipient.close()
    finally:
        owner.close()

    owned, shared = answers["out", "owner"], answers["out", "token"]
    assert owned["thumbnail"].status_code == 200
    assert secret in owned["metadata"].text
    assert owned["graph"].status_code == 200
    assert secret in owned["graph"].text
    assert shared["thumbnail"].status_code == 404
    assert shared["metadata"].status_code == 200
    assert secret not in shared["metadata"].text
    assert shared["graph"].status_code == 404
    assert secret not in shared["graph"].text
    assert answers["in", "token"]["thumbnail"].status_code == 200


def _exported(client) -> list[bytes]:
    """The files in the export of every picture *client* may see."""
    from tests.utils import API_PREFIX

    # Kept, so each member is its file's bytes and a match means that file.
    params = {"caption_mode": "none", "keep_generation_data": "true"}
    started = client.get("/pictures/export", params=params)
    assert started.status_code == 200, started.text
    task_id = started.json()["task_id"]
    status = {}
    for _ in range(300):
        status = client.get(
            f"{API_PREFIX}/pictures/export/status", params={"task_id": task_id}
        ).json()
        if status.get("status") in ("completed", "failed"):
            break
        time.sleep(0.1)
    assert status.get("status") == "completed", status
    downloaded = client.get(f"{API_PREFIX}/pictures/export/download/{task_id}")
    with zipfile.ZipFile(BytesIO(downloaded.content)) as zf:
        return [zf.read(name) for name in zf.namelist()]


def test_a_share_recipients_export_leaves_out_a_file_a_link_leads_to_outside(
    server, tmp_path
):
    """§13, the zip export. The owner's export holds the outside target through
    the link; a share link's recipient's export of the same picture does not.
    Positive control: the recipient's export of the link that stays inside
    holds its target."""
    ids, targets = _reference_links(server, tmp_path)

    owner = _log_in(server)
    exported = {"owner": _exported(owner)}
    try:
        for name, pid in ids.items():
            token = mint_read_token(
                owner,
                f"link {name}",
                resource_type="picture",
                resource_id=pid,
                watermark=False,
                strip_metadata=False,
            )
            recipient = bearer_client(server, token)
            try:
                exported[name] = _exported(recipient)
            finally:
                recipient.close()
    finally:
        owner.close()

    assert targets["out"] in exported["owner"]
    assert exported["out"] == []
    assert exported["in"] == [targets["in"]]


def _file_in_a_project(server, name: str, picture_ids) -> int:
    """A project holding the pictures, directly and through one set."""

    def _add(session):
        project = Project(name=name)
        picture_set = PictureSet(name="Trip")
        session.add_all([project, picture_set])
        session.flush()
        session.add(
            PictureSetProjectMember(set_id=picture_set.id, project_id=project.id)
        )
        for picture_id in picture_ids:
            session.add_all(
                [
                    PictureProjectMember(picture_id=picture_id, project_id=project.id),
                    PictureSetMember(set_id=picture_set.id, picture_id=picture_id),
                ]
            )
        session.commit()
        return project.id

    return server.vault.db.run_task(_add)


def _project_export_pictures(client, project_id) -> list[bytes]:
    """The bytes of every picture in the project's exported ZIP."""
    resp = client.get(f"/projects/{project_id}/export")
    assert resp.status_code == 200, resp.text
    with zipfile.ZipFile(BytesIO(resp.content)) as zf:
        return sorted(zf.read(n) for n in zf.namelist() if "/pictures/" in n)


def test_a_share_recipients_project_export_leaves_out_a_file_a_link_leads_to_outside(
    server, tmp_path
):
    """§13, the project export. A project share link's ZIP holds the project's
    reference pictures, also through a link that stays in the folder, and not the
    file outside the library a link leads to. The owner's ZIP holds all three."""
    ids, targets = _reference_links(server, tmp_path)
    plain = tmp_path / "refs" / "plain.png"
    Image.new("RGB", (8, 8), (12, 34, 56)).save(plain)
    rf_id = server.vault.db.run_task(
        lambda session: session.get(Picture, ids["in"]).reference_folder_id
    )
    ids["plain"] = _add_picture(server, str(plain), rf_id)
    project_id = _file_in_a_project(server, "Shared links", ids.values())
    owner = _log_in(server)
    try:
        token = mint_read_token(
            owner,
            "project link",
            resource_type="project",
            resource_id=project_id,
            watermark=False,
            strip_metadata=False,
        )
        recipient = bearer_client(server, token)
        try:
            shared = _project_export_pictures(recipient, project_id)
            picture = recipient.get(f"/pictures/{ids['out']}.png")
        finally:
            recipient.close()
        owned = _project_export_pictures(owner, project_id)
    finally:
        owner.close()

    # Refused by the picture route too, so the two routes agree.
    assert picture.status_code == 404
    assert shared == sorted([targets["in"], plain.read_bytes()])
    assert owned == sorted([*targets.values(), plain.read_bytes()])


def test_a_project_export_logs_missing_files_in_one_line(server, tmp_path, caplog):
    """An unplugged reference drive is one line per export, and a picture outside
    the library is logged once, with the reason."""
    folder = tmp_path / "refs"
    folder.mkdir()
    rf_id = _add_reference_folder(server, str(folder))
    outside = tmp_path / "outside" / "elsewhere.png"
    _write_distinct_png(outside)
    project_id = _file_in_a_project(
        server,
        "Unplugged",
        [
            _add_picture(server, str(folder / "gone_1.png"), rf_id),
            _add_picture(server, str(folder / "gone_2.png"), rf_id),
            _add_picture(server, str(outside)),
        ],
    )
    owner = _log_in(server)
    caplog.clear()
    try:
        assert _project_export_pictures(owner, project_id) == []
    finally:
        owner.close()

    lines = [record.getMessage() for record in caplog.records]
    assert [line for line in lines if "gone_" in line] == [
        f"Project {project_id} export: left out 2 picture file(s) that are not on "
        f"disk, the first {folder / 'gone_1.png'}"
    ]
    assert len([line for line in lines if "elsewhere.png" in line]) == 1


def test_lexical_containment_refuses_a_path_that_climbs_out_of_its_root(tmp_path):
    """A path that begins with the root's spelling but whose `..` leads out is
    outside. Positive control: the same `..` that stays inside is inside."""
    root = str(tmp_path / "library")
    assert not lexically_within(
        os.path.join(root, "x", "..", "..", "elsewhere.png"), [root]
    )
    assert lexically_within(os.path.join(root, "x", "..", "ok.png"), [root])
    assert lexically_within(os.path.join(root, "a", "b.png"), [root])


def test_an_owner_symlink_with_a_dotdot_row_is_not_served_outside_the_library(
    server, tmp_path
):
    """FS-3 / N5 follow-up. The owner's link `fs6-nas` inside the library points
    at `outside/photos`. A row `fs6-nas/../fs6-outside_file.png` would reach
    `outside/fs6-outside_file.png` if the kernel followed the link and then `..`, but
    the stored path lexically names `fs6-outside_file.png` in the library, which does
    not exist. Expect the same 404 as a missing file and none of the outside_file's
    bytes."""
    outside = tmp_path / "outside"
    photos = outside / "photos"
    photos.mkdir(parents=True)
    outside_file = outside / "fs6-outside_file.png"
    _write_distinct_png(outside_file)
    link = os.path.join(server.vault.image_root, "fs6-nas")
    os.symlink(photos, link)
    try:
        pic_id = _add_picture(server, "fs6-nas/../fs6-outside_file.png")
        owner = _log_in(server)
        try:
            refused = owner.get(f"/pictures/{pic_id}.png")
        finally:
            owner.close()
        assert refused.status_code == 404
        assert outside_file.read_bytes() not in refused.content
    finally:
        _cleanup(link)


def test_rotate_reads_the_orientation_of_a_reference_picture_and_not_an_outside_one(
    server, tmp_path, monkeypatch
):
    """Rotate reads a file's orientation only from inside the library: neither
    the orientation it fills in for a new row nor the one it turns from.
    Positive control: a reference picture's orientation is read, and the picture
    is then declined as every reference picture is."""
    from pixlstash.routes.pictures import _crud

    folder = tmp_path / "refs"
    ok = folder / "ok.jpg"
    outside_new = tmp_path / "outside" / "new.jpg"
    outside_known = tmp_path / "outside" / "known.jpg"
    exif = Image.Exif()
    exif[0x0112] = 6
    for path in (ok, outside_new, outside_known):
        path.parent.mkdir(exist_ok=True)
        Image.new("RGB", (8, 8)).save(path, "JPEG", exif=exif.tobytes())
    ok_id = _add_picture(server, str(ok), _add_reference_folder(server, str(folder)))
    new_id = _add_picture(server, str(outside_new))
    known_id = _add_picture(server, str(outside_known))

    def _known_orientation(session):
        session.get(Picture, known_id).orientation = 6
        session.commit()

    server.vault.db.run_task(_known_orientation)
    read = []

    def _read_orientation(path):
        read.append(path)
        return read_orientation(path)

    monkeypatch.setattr(_crud, "read_orientation", _read_orientation)

    resp = _log_in(server).post(
        "/pictures/rotate",
        json={"picture_ids": [ok_id, new_id, known_id], "direction": "cw"},
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["unsupported_picture_ids"] == [ok_id]
    assert resp.json()["skipped_picture_ids"] == [new_id, known_id]
    orientations = server.vault.db.run_immediate_read_task(
        lambda session: {
            pid: session.get(Picture, pid).orientation
            for pid in (ok_id, new_id, known_id)
        }
    )
    assert orientations == {ok_id: 6, new_id: None, known_id: 6}
    assert read == [str(ok)]


# ---------------------------------------------------------------------------
# A reference folder replaced by a link into PixlStash's own folders (#4495)
# ---------------------------------------------------------------------------


def _swap_for_link(folder: Path, target: Path) -> None:
    """What anyone who can write beside *folder* can do after it was added."""
    folder.rename(folder.with_name(folder.name + "-gone"))
    os.symlink(target, folder, target_is_directory=True)


def _put_back(folder: Path) -> None:
    os.unlink(folder)
    folder.with_name(folder.name + "-gone").rename(folder)


# What the folder is replaced by a link to. In "above" the folder that holds the
# reference folder is the one replaced.
_OWN_PLACES = ("settings", "library", "other library", "holds a library", "above")


@pytest.fixture
def swapped(server, tmp_path, request):
    """Three reference folders, with ``swap()`` to replace one of them.

    ``replaced`` is the folder that ``swap()`` replaces by a link into one of
    PixlStash's own places, where ``private.png`` waits under the name one of
    its pictures has. The positive controls are ``ordinary``, which nothing
    happens to, and ``linked``, stored under the name of a link the owner made
    to an ordinary place.
    """
    place = getattr(request, "param", "settings")
    settings = Path(os.path.realpath(server.vault._server_config_path)).parent
    other = None
    if place in ("other library", "holds a library"):
        root = tmp_path / "shelf" / "other"
        other = server.library_registry.create(str(root), "Other")
    base = tmp_path / "photos"
    replaced = base / "above" / "refs" if place == "above" else base / "replaced"
    target, swap_at = {
        "settings": (settings, replaced),
        "library": (Path(server.vault.image_root), replaced),
        "in the library": (Path(server.vault.image_root) / "album", replaced),
        "reference folder": (settings / "more-refs", replaced),
        "other library": (tmp_path / "shelf" / "other", replaced),
        "holds a library": (tmp_path / "shelf", replaced),
        "above": (settings, replaced.parent),
    }[place]
    secret = target / "private.png"
    if place == "above":
        secret = target / replaced.name / "private.png"
    _write_distinct_png(secret)

    (base / "elsewhere").mkdir(parents=True)
    os.symlink(base / "elsewhere", base / "linked", target_is_directory=True)
    folders = {
        "replaced": replaced,
        "ordinary": base / "ordinary",
        "linked": base / "linked",
    }
    folder_ids, picture_ids = {}, {}
    for name, folder in folders.items():
        _write_png(str(folder / "private.png"))
        folder_ids[name] = _add_reference_folder(server, str(folder))
        picture_ids[name] = _add_picture(
            server, str(folder / "private.png"), folder_ids[name], format="png"
        )
    try:
        yield types.SimpleNamespace(
            folders=folders,
            folder_ids=folder_ids,
            picture_ids=picture_ids,
            secret=secret,
            ordinary_bytes=(folders["ordinary"] / "private.png").read_bytes(),
            swap=lambda: _swap_for_link(swap_at, target),
            put_back=lambda: _put_back(swap_at),
        )
    finally:
        secret.unlink(missing_ok=True)
        if place in ("above", "in the library", "reference folder"):
            shutil.rmtree(secret.parent)
        if other is not None:
            server.library_registry.forget(other.id)


def _folder_status(server, folder_id: int) -> str:
    return server.vault.db.run_immediate_read_task(
        lambda session: session.get(ReferenceFolder, folder_id).status
    )


def _picture_paths(server) -> dict[int, str]:
    """The pictures of the library, without those in the Scrapheap."""
    return server.vault.db.run_immediate_read_task(
        lambda session: {
            p.id: p.file_path
            for p in session.exec(
                select(Picture).where(Picture.deleted.is_(False))
            ).all()
        }
    )


def _description(server, picture_id: int) -> str | None:
    return server.vault.db.run_immediate_read_task(
        lambda session: session.get(Picture, picture_id).description
    )


def _own_captions(server, *picture_ids: int) -> None:
    """Give each picture a description and a tag of the owner's."""

    def write(session):
        for pid in picture_ids:
            session.get(Picture, pid).description = "my own words"
            session.add(Tag(picture_id=pid, tag="my own tag"))
        session.commit()

    server.vault.db.run_task(write)


def _tags(server, picture_id: int) -> list[str]:
    return server.vault.db.run_immediate_read_task(
        lambda session: sorted(
            session.exec(select(Tag.tag).where(Tag.picture_id == picture_id)).all()
        )
    )


def _scan(server, folder_id: int, folder: Path, changed: tuple[str, ...] = ()) -> dict:
    return ReferenceFolderScanTask(
        database=server.vault.db,
        folder_id=folder_id,
        folder_path=str(folder),
        resolved_path=str(folder),
        open_picture=server.vault.open_picture,
        root_refusal=server.vault.reference_root_refusal,
        changed_paths=frozenset(changed),
    )._run_task()


@pytest.mark.parametrize("swapped", _OWN_PLACES, indirect=True)
def test_a_folder_replaced_by_a_link_into_pixlstash_s_own_is_not_served(
    server, swapped
):
    """Neither the owner, a picture's token nor its share link reads through the
    link, as an original or as a thumbnail. Positive controls: an ordinary
    folder, and one reached through the owner's own link to an ordinary place."""
    swapped.swap()

    owner = _log_in(server)
    answers = {}
    try:
        for name, pid in swapped.picture_ids.items():
            token = mint_read_token(
                owner,
                f"swap {name}",
                resource_type="picture",
                resource_id=pid,
                watermark=False,
                strip_metadata=False,
            )
            recipient = bearer_client(server, token)
            answers[name] = {
                "owner original": owner.get(f"/pictures/{pid}.png"),
                "token original": recipient.get(f"/pictures/{pid}.png"),
                "share link": recipient.get(f"http://testserver/share/{token}.png"),
                "token thumbnail": recipient.get(f"/pictures/thumbnails/{pid}.webp"),
                "owner thumbnail": owner.get(f"/pictures/thumbnails/{pid}.webp"),
            }
            recipient.close()
    finally:
        owner.close()

    secret = swapped.secret.read_bytes()
    assert {n: a.status_code for n, a in answers["replaced"].items()} == dict.fromkeys(
        answers["replaced"], 404
    )
    assert all(secret not in a.content for a in answers["replaced"].values())
    for name in ("ordinary", "linked"):
        assert {n: a.status_code for n, a in answers[name].items()} == dict.fromkeys(
            answers[name], 200
        ), name
        for reader in ("owner original", "token original", "share link"):
            assert answers[name][reader].content == swapped.ordinary_bytes, (
                name,
                reader,
            )


@pytest.mark.parametrize("reader, listing", [("owner", 1), ("recipient", 2)])
def test_a_folder_replaced_after_it_was_checked_is_not_read_in_the_library(
    server, tmp_path, monkeypatch, reader, listing
):
    """The link appears right after a read listed the folders it may use, for the
    last time. That read and the next one stay out of the library. Positive
    control: the next read follows a link to an ordinary place."""
    inside, ordinary = Path(server.vault.image_root) / "inside", tmp_path / "ordinary"
    listed = server.vault.reference_folder_roots

    def read_picture(stored):
        try:
            if reader == "recipient":
                with server.vault.open_contained_picture(stored) as fh:
                    return fh.read()
            path = server.vault.library_picture_path(stored)
            return path and Path(path).read_bytes()
        except OSError as exc:
            return str(exc)

    read = {}
    try:
        for target in (inside, ordinary):
            folder = tmp_path / f"refs-{target.name}"
            stored = str(folder / "private.png")
            _write_png(stored)
            _write_distinct_png(target / "private.png")
            _add_reference_folder(server, str(folder))
            listings = []

            def swap_after_the_listing(**kwargs):
                roots = listed(**kwargs)
                listings.append(roots)
                if len(listings) == listing:
                    _swap_for_link(folder, target)
                return roots

            monkeypatch.setattr(
                server.vault, "reference_folder_roots", swap_after_the_listing
            )
            swapped_during = read_picture(stored)
            assert os.path.islink(folder)
            monkeypatch.setattr(server.vault, "reference_folder_roots", listed)
            read[target] = (swapped_during, read_picture(stored))
        library_file = (inside / "private.png").read_bytes()
    finally:
        shutil.rmtree(inside)

    assert library_file not in read[inside]
    assert read[ordinary][1] == (ordinary / "private.png").read_bytes()


def test_an_export_leaves_out_a_folder_replaced_by_a_link(server, swapped):
    """The zip holds the two ordinary folders' pictures and not the file the
    link leads to."""
    swapped.swap()

    owner = _log_in(server)
    try:
        exported = _exported(owner)
    finally:
        owner.close()

    assert exported == [swapped.ordinary_bytes] * 2


@pytest.mark.parametrize("swapped", _OWN_PLACES, indirect=True)
def test_the_finder_skips_a_folder_replaced_by_a_link_and_scans_it_when_back(
    server, swapped, caplog
):
    """The folder gets no scan, is shown as a mount error and logs why. The
    other two are scanned. Put back, it is scanned again."""
    swapped.swap()
    finder = ReferenceFolderScanFinder(
        database=server.vault.db,
        path_mapper=server.path_mapper,
        root_refusal=server.vault.reference_root_refusal,
    )

    def scanned() -> list[int]:
        found = []
        # One turn hands out one folder's task and stamps nothing, so each folder
        # handed out is marked as its scan would leave it before the next turn.
        for _ in range(4):
            task = finder.find_task()
            if task is None:
                break
            found.append(task.params["folder_id"])

            def stamp(session, folder_id=found[-1]):
                folder = session.get(ReferenceFolder, folder_id)
                folder.status = ReferenceFolderStatus.ACTIVE
                folder.last_scanned = time.time()
                session.commit()

            server.vault.db.run_task(stamp)
        return sorted(found)

    with caplog.at_level(logging.WARNING):
        assert scanned() == sorted(
            [swapped.folder_ids["ordinary"], swapped.folder_ids["linked"]]
        )
    assert "is not scanned: The path is a link to" in caplog.text
    replaced_id = swapped.folder_ids["replaced"]
    assert _folder_status(server, replaced_id) == ReferenceFolderStatus.MOUNT_ERROR

    swapped.put_back()

    def make_due(session):
        session.get(ReferenceFolder, replaced_id).last_scanned = None
        session.commit()

    server.vault.db.run_task(make_due)
    assert scanned() == [replaced_id]


@pytest.mark.parametrize("swapped", _OWN_PLACES, indirect=True)
def test_a_scan_of_a_folder_replaced_while_it_was_queued_changes_no_picture(
    server, swapped
):
    """The task was handed out before the swap. It adds nothing from the place
    the link leads to, reads no caption file there and removes nothing. First
    every picture of the folder has a file of its name there, so nothing looks
    deleted. Then one has none."""
    folder_id, folder = swapped.folder_ids["replaced"], swapped.folders["replaced"]
    swapped.swap()
    caption = swapped.secret.with_suffix(".caption")
    caption.write_text("A sentence kept among PixlStash's own files.")

    try:
        for missing in ([], ["only-here.png"]):
            for name in missing:
                _add_picture(server, str(folder / name), folder_id)
            before = _picture_paths(server)

            result = _scan(server, folder_id, folder)

            assert result == {"status": "mount_error", "folder_id": folder_id}
            status = _folder_status(server, folder_id)
            assert status == ReferenceFolderStatus.MOUNT_ERROR
            assert _picture_paths(server) == before
            assert _description(server, swapped.picture_ids["replaced"]) is None
    finally:
        caption.unlink()


def test_a_folder_replaced_while_it_is_scanned_keeps_its_pictures(
    server, swapped, monkeypatch
):
    """The link appears after the scan's first look. Every picture of the folder
    is then missing from where its record says, and none was deleted. Positive
    control: the same scan of an ordinary folder removes the deleted picture."""
    kept = {}
    for name in ("replaced", "ordinary"):
        path = str(swapped.folders[name] / "only-here.png")
        kept[name] = _add_picture(server, path, swapped.folder_ids[name])
    _write_png(str(swapped.folders["replaced"] / "only-here.png"))
    real = reference_folder_scan_task.folder_unreadable

    def swap_after_the_first_look(path):
        unreadable = real(path)
        if path == str(swapped.folders["replaced"]) and not os.path.islink(path):
            swapped.swap()
        return unreadable

    monkeypatch.setattr(
        reference_folder_scan_task, "folder_unreadable", swap_after_the_first_look
    )
    for name in ("replaced", "ordinary"):
        _scan(server, swapped.folder_ids[name], swapped.folders[name])

    assert os.path.islink(swapped.folders["replaced"])
    left = _picture_paths(server)
    assert kept["replaced"] in left
    assert kept["ordinary"] not in left


def test_a_vanished_picture_is_not_forgotten_for_a_file_behind_a_link(
    server, swapped, monkeypatch
):
    """The files of two pictures in the Scrapheap are back, and one folder is
    replaced by a link after the walk. The other file behind the link says
    nothing about the picture, whose record waits on. Positive control: the
    picture in the ordinary folder leaves the Scrapheap."""
    paths = {
        name: str(swapped.folders[name] / "private.png")
        for name in ("replaced", "ordinary")
    }
    real = ImageUtils.calculate_hash_from_file_path

    def vanish(session):
        now = datetime.now(timezone.utc)
        for name, path in paths.items():
            picture = session.get(Picture, swapped.picture_ids[name])
            picture.pixel_sha = real(path)
            picture.size_bytes = os.path.getsize(path)
            picture.deleted = True
            picture.deleted_at = picture.vanished_at = now
        session.commit()

    server.vault.db.run_task(vanish)

    def swap_before_the_read(path):
        if path == paths["replaced"] and not os.path.islink(
            swapped.folders["replaced"]
        ):
            swapped.swap()
        return real(path)

    monkeypatch.setattr(
        ImageUtils, "calculate_hash_from_file_path", staticmethod(swap_before_the_read)
    )
    status = {
        name: _scan(server, swapped.folder_ids[name], swapped.folders[name])["status"]
        for name in paths
    }

    assert status == {"replaced": "mount_error", "ordinary": "active"}
    waiting = server.vault.db.run_immediate_read_task(
        lambda session: session.exec(
            select(Picture.file_path).where(Picture.vanished_at.is_not(None))
        ).all()
    )
    assert waiting == [paths["replaced"]]
    assert _picture_paths(server)[swapped.picture_ids["ordinary"]] == paths["ordinary"]


@pytest.mark.parametrize("swapped", ["library"], indirect=True)
@pytest.mark.parametrize("sync", [False, True])
@pytest.mark.parametrize("when", ["before the walk", "at the captions"])
def test_a_scan_keeps_to_the_captions_of_the_folder_it_began_in(
    server, swapped, monkeypatch, sync, when
):
    """The link into the library appears during the scan. The library has a file
    for every picture, so nothing looks deleted. No caption or picture is read
    there, no caption is written there, and none of the folder's own is
    forgotten. Positive control: the same scan of the ordinary folder reads a
    caption file and, with sync on, writes one."""
    library = swapped.secret.parent
    first, second = {}, {}
    for name in ("replaced", "ordinary"):
        folder = swapped.folders[name]
        first[name] = swapped.picture_ids[name]
        _write_png(str(folder / "second.png"))
        own = folder / "second.txt"
        own.write_text("my own tag")
        second[name] = _add_picture(
            server,
            str(folder / "second.png"),
            swapped.folder_ids[name],
            format="png",
            tags_file=str(own),
            tags_file_mtime=own.stat().st_mtime,
        )
        _own_captions(server, first[name], second[name])
    (swapped.folders["ordinary"] / "private.txt").write_text("red square, from a file")

    def set_sync(session):
        for folder_id in swapped.folder_ids.values():
            folder = session.get(ReferenceFolder, folder_id)
            folder.sync_tags = folder.sync_descriptions = sync
        session.commit()

    server.vault.db.run_task(set_sync)
    hook = "folder_unreadable" if when == "before the walk" else "recorded_sidecar"
    real = getattr(reference_folder_scan_task, hook)

    def swap_first(path, *args):
        folder = swapped.folders["replaced"]
        if path_is_within(path, str(folder)) and not os.path.islink(folder):
            swapped.swap()
        return real(path, *args)

    monkeypatch.setattr(reference_folder_scan_task, hook, swap_first)
    _write_distinct_png(library / "second.png")
    (library / "private.txt").write_text("library tag, another library tag")
    (library / "private.caption").write_text("A sentence kept in the library.")
    before = set(os.listdir(library))
    try:
        for name in ("replaced", "ordinary"):
            folder = swapped.folders[name]
            changed = (str(folder / "private.png"),)
            _scan(server, swapped.folder_ids[name], folder, changed)
        written = set(os.listdir(library)) - before
    finally:
        for path in (*library.glob("private*"), *library.glob("second*")):
            path.unlink()

    assert os.path.islink(swapped.folders["replaced"])
    assert written == set()
    for pid in (first["replaced"], second["replaced"]):
        assert _tags(server, pid) == ["my own tag"]
        assert _description(server, pid) == "my own words"

    def stored(session):
        return (
            session.get(Picture, second["replaced"]).tags_file,
            session.get(ReferenceFolder, swapped.folder_ids["replaced"]).tags_suffix,
            session.get(Picture, first["replaced"]).pixel_sha,
            session.get(Picture, first["ordinary"]).pixel_sha,
        )

    tags_file, tags_suffix, sha, ordinary_sha = server.vault.db.run_immediate_read_task(
        stored
    )
    assert tags_file == str(swapped.folders["replaced"] / "second.txt")
    assert ordinary_sha is not None
    if when == "before the walk":
        assert (tags_suffix, sha) == (None, None)
    assert "from a file" in _tags(server, first["ordinary"])
    written = swapped.folders["ordinary"] / "private_description.txt"
    assert written.exists() is sync


def test_an_edit_is_kept_after_a_scan_that_stopped_once_it_wrote_the_caption_file(
    server, swapped, monkeypatch
):
    """The folder is replaced right after the scan wrote the tags file, and put
    back before the next scan. A tag edit made in between goes into that file,
    so the next scan does not read the old tags in over it. The description
    file the picture had looked deleted behind the link and is not forgotten."""
    folder, folder_id = swapped.folders["replaced"], swapped.folder_ids["replaced"]
    pid = swapped.picture_ids["replaced"]
    described = folder / "private_description.txt"
    described.write_text("my own words")
    _own_captions(server, pid)

    def sync_both(session):
        row = session.get(ReferenceFolder, folder_id)
        row.sync_tags = row.sync_descriptions = True
        picture = session.get(Picture, pid)
        picture.description_file = str(described)
        picture.description_file_mtime = described.stat().st_mtime
        session.commit()

    server.vault.db.run_task(sync_both)
    real = ReferenceFolderScanTask._write_sidecar

    def swap_after_the_write(task, *args):
        written = real(task, *args)
        if not os.path.islink(folder):
            swapped.swap()
        return written

    with monkeypatch.context() as patch:
        patch.setattr(ReferenceFolderScanTask, "_write_sidecar", swap_after_the_write)
        assert _scan(server, folder_id, folder)["status"] == "mount_error"
    swapped.put_back()
    tags_file = folder / "private_tags.txt"
    assert tags_file.read_text() == "my own tag"

    def retag(session):
        session.exec(delete(Tag).where(Tag.picture_id == pid))
        session.add(Tag(picture_id=pid, tag="a later tag"))
        session.commit()
        return session.get(Picture, pid).description_file

    assert server.vault.db.run_task(retag) == str(described)
    sync_picture_sidecar(server, pid, edited_tags=["my own tag", "a later tag"])
    assert _scan(server, folder_id, folder)["status"] == "active"

    assert _tags(server, pid) == ["a later tag"]
    assert tags_file.read_text() == "a later tag"
    assert _description(server, pid) == "my own words"


@pytest.mark.parametrize(
    "when, step, removed, imported, captioned",
    [
        ("removals", (MissingFilePurgeTask, "_separate_our_own_moves"), 0, 0, 0),
        ("captions", (ReferenceFolderScanTask, "_insert_pictures"), 1, 1, 0),
        ("end", (ReferenceFolderScanTask, "_write_sidecar"), 1, 1, 1),
    ],
)
def test_a_scan_that_stops_part_way_announces_what_it_had_done(
    server, swapped, monkeypatch, when, step, removed, imported, captioned
):
    """The folder is replaced before the scan's look ahead of the removals, of
    the captions or of its end. What the scan did by then is in the library, so
    it is announced as after a whole scan. Positive control: the same scan of
    the ordinary folder does and announces all of it."""
    old = time.time() - 3600
    moved, gone = {}, {}
    for name in ("replaced", "ordinary"):
        folder, folder_id = swapped.folders[name], swapped.folder_ids[name]
        for number, stem in enumerate(("after", "new"), 1):
            side = 32 * number
            Image.new("RGB", (side, side), (0, side, 0)).save(folder / f"{stem}.png")
            os.utime(folder / f"{stem}.png", (old, old))
        after = str(folder / "after.png")
        moved[name] = _add_picture(
            server,
            str(folder / "before.png"),
            folder_id,
            format="png",
            pixel_sha=ImageUtils.calculate_hash_from_file_path(after),
            size_bytes=os.path.getsize(after),
        )
        gone[name] = _add_picture(
            server, str(folder / "gone.png"), folder_id, format="png"
        )
        _own_captions(server, swapped.picture_ids[name])

    def lay_out(session):
        for folder_id in swapped.folder_ids.values():
            row = session.get(ReferenceFolder, folder_id)
            row.sync_tags = True
            row.layout = format_layout(DEFAULT_LAYOUT)
        session.commit()

    server.vault.db.run_task(lay_out)
    real = getattr(*step)

    def swap_after_the_step(*args):
        done = real(*args)
        if not os.path.islink(swapped.folders["replaced"]):
            swapped.swap()
        return done

    monkeypatch.setattr(*step, swap_after_the_step)
    announced = []
    monkeypatch.setattr(
        server.vault, "notify", lambda event, data=None: announced.append((event, data))
    )
    monkeypatch.setattr(
        server.vault,
        "_queue_changed_tags_notification",
        lambda ids: announced.append((EventType.CHANGED_TAGS, ids)),
    )
    for name, status, counts in (
        ("replaced", "mount_error", (removed, imported, captioned)),
        ("ordinary", "active", (1, 1, 1)),
    ):
        announced.clear()
        result = _scan(server, swapped.folder_ids[name], swapped.folders[name])
        server.vault._on_task_completed(
            types.SimpleNamespace(
                type="ReferenceFolderScanTask",
                status=TaskStatus.COMPLETED,
                result=result,
            ),
            None,
        )

        assert result["status"] == status
        by_path = {path: pid for pid, path in _picture_paths(server).items()}
        folder = swapped.folders[name]
        new = [by_path[p] for p in (str(folder / "new.png"),) if p in by_path]
        assert by_path[str(folder / "after.png")] == moved[name]
        assert (gone[name] not in by_path.values(), len(new)) == counts[:2]
        assert result["removed_count"] == counts[0]
        expected = [
            (EventType.CHANGED_PICTURES, [moved[name]]),
            (EventType.EXTERNAL_MOVES_PENDING, [moved[name]]),
        ]
        if counts[0]:
            to_scrapheap = {
                "picture_ids": [gone[name]],
                "origin_client_id": None,
                "change_kind": "removed",
            }
            expected += [(EventType.CHANGED_PICTURES, to_scrapheap)]
        if counts[1]:
            expected += [
                (EventType.CHANGED_PICTURES, new),
                (EventType.PICTURE_IMPORTED, new),
            ]
        if counts[2]:
            expected += [(EventType.CHANGED_TAGS, [swapped.picture_ids[name]])]
        assert sorted(announced, key=str) == sorted(expected, key=str)


@pytest.mark.parametrize("column", ["folder", "mount_points"])
def test_a_stored_path_with_a_nul_does_not_stop_the_scan_or_delete_forever(
    server, swapped, column
):
    """No route stores such a path, but a restored archive can hold one. It
    names nothing, so the folders beside it are used as before, and the routes
    refuse the folder itself."""
    drive = swapped.folders["ordinary"] / "drive"
    drive.mkdir()
    bad_id = _add_reference_folder(server, str(swapped.folders["ordinary"]) + "-bad")

    def restore(session):
        bad = session.get(ReferenceFolder, bad_id)
        ordinary = session.get(ReferenceFolder, swapped.folder_ids["ordinary"])
        ordinary.mount_points = json.dumps(["drive"])
        if column == "folder":
            bad.folder += "\x00"
        else:
            ordinary.mount_points = json.dumps(["drive", "bad\x00"])
        session.commit()

    server.vault.db.run_task(restore)
    path = str(swapped.folders["ordinary"] / "private.png")
    sha = ImageUtils.calculate_hash_from_file_path(path)

    scanned = _scan(server, swapped.folder_ids["ordinary"], swapped.folders["ordinary"])
    assert scanned["status"] == "active"
    assert server.vault.reference_folder_mount_points() == (str(drive),)
    remove_picture_files_and_reconcile_ledger(
        server.vault, [(1, path, True, sha)], set()
    )
    assert not os.path.exists(path)
    if column == "folder":
        with _log_in(server) as owner:
            answer = owner.post(
                f"/reference-folders/{bad_id}/metadata/export", json={"types": ["tags"]}
            )
        assert answer.status_code == 400, answer.text


_SWEEPS = ("start-up cleanup", "purge")


def _sweep(server, sweep: str, picture_ids) -> dict[int, str]:
    """Run one of the sweeps for missing files; the pictures left in the library."""
    if sweep == "purge":
        pictures = server.vault.db.run_immediate_read_task(
            lambda session: [session.get(Picture, pid) for pid in picture_ids]
        )
        # With the folders the vault hands its work planner.
        MissingFilePurgeTask(
            database=server.vault.db,
            pictures=pictures,
            reference_folder_roots=lambda: server.vault.reference_folder_roots(
                validated=False
            ),
            reference_folder_mount_points=server.vault.reference_folder_mount_points,
        )._run_task()
    else:
        server._cleanup_missing_pictures()
    return _picture_paths(server)


@pytest.mark.parametrize("target_is_a_mount", [False, True])
@pytest.mark.parametrize("sweep", _SWEEPS)
def test_the_sweeps_keep_the_pictures_of_a_folder_replaced_by_a_link(
    server, swapped, monkeypatch, sweep, target_is_a_mount
):
    """Both sweeps look for files that are gone, and behind the link none of the
    folder's own files is there. In Docker the place it leads to can itself be a
    mount point. Positive controls: a file deleted from an ordinary folder, and
    from one under a link's own name whose drive is mounted, is still reaped."""
    gone = {
        name: _add_picture(
            server, str(folder / "gone.png"), swapped.folder_ids[name], format="png"
        )
        for name, folder in swapped.folders.items()
    }

    def record_mount(session):
        folder = session.get(ReferenceFolder, swapped.folder_ids["linked"])
        folder.mount_points = json.dumps(["."])
        session.commit()

    server.vault.db.run_task(record_mount)
    swapped.swap()
    mounted = {os.path.realpath(swapped.folders["linked"])}
    if target_is_a_mount:
        mounted.add(os.path.realpath(swapped.folders["replaced"]))
    # As the real one: the link itself is never a mount point.
    monkeypatch.setattr(os.path, "ismount", lambda path: str(path) in mounted)

    left = _sweep(server, sweep, gone.values())
    assert {name: pid in left for name, pid in gone.items()} == {
        "replaced": True,
        "ordinary": False,
        "linked": False,
    }


@pytest.mark.parametrize("was_a_mount", [False, True])
@pytest.mark.parametrize("sweep", _SWEEPS)
@pytest.mark.parametrize(
    "swapped", ["library", "in the library", "reference folder"], indirect=True
)
def test_the_sweeps_still_reap_a_deleted_picture_the_replaced_folder_leads_to(
    server, swapped, sweep, was_a_mount
):
    """Only a picture stored under the replaced folder is out of reach. The place
    the link leads to holds pictures of its own, stored under their own paths,
    and one of those whose file was deleted is gone. The same when the scan had
    recorded the replaced folder as a mount point."""
    place = swapped.secret.parent
    image_root = os.path.realpath(server.vault.image_root)
    if place.is_relative_to(image_root):
        stored, folder_id = os.path.relpath(place / "gone.png", image_root), None
    else:
        stored = str(place / "gone.png")
        folder_id = _add_reference_folder(server, str(place))
    deleted = _add_picture(server, stored, folder_id, format="png")
    replaced_id = swapped.folder_ids["replaced"]
    kept = _add_picture(
        server,
        str(swapped.folders["replaced"] / "gone.png"),
        replaced_id,
        format="png",
    )
    if was_a_mount:

        def record_mount(session):
            session.get(ReferenceFolder, replaced_id).mount_points = json.dumps(["."])
            session.commit()

        server.vault.db.run_task(record_mount)
    swapped.swap()

    left = _sweep(server, sweep, [deleted, kept])
    assert (deleted in left, kept in left) == (False, True)


@pytest.mark.parametrize("sweep", _SWEEPS)
def test_a_folder_the_link_leads_to_is_not_what_an_unplugged_one_is_judged_by(
    server, swapped, sweep
):
    """The link leads to a folder that holds another reference folder, on a drive
    that is not plugged in. What the link leads to is there and is not empty, and
    that says nothing about the pictures on the drive."""
    unplugged = swapped.secret.parent / "unplugged"
    folder_id = _add_reference_folder(server, str(unplugged))
    away = _add_picture(server, str(unplugged / "away.png"), folder_id, format="png")
    swapped.swap()

    assert away in _sweep(server, sweep, [away])


@pytest.mark.parametrize("swapped", ["library"], indirect=True)
def test_delete_forever_does_not_take_a_library_file_through_a_replaced_folder(
    server, swapped
):
    """The replaced folder's picture now names a file of the library itself, one
    that needs no hash check to be deleted. It stays even when it is a copy of
    the folder's picture. Positive controls: the ordinary folder's own file
    goes, and so does a library picture."""
    swapped.swap()
    own = Path(server.vault.image_root) / "own.png"
    _write_png(str(own))
    replaced, ordinary = (
        str(swapped.folders[name] / "private.png") for name in ("replaced", "ordinary")
    )
    sha = ImageUtils.calculate_hash_from_file_path(ordinary)

    copy_sha = ImageUtils.calculate_hash_from_file_path(str(swapped.secret))

    for roots, stored_sha in (
        (server.vault.reference_folder_roots(), copy_sha),
        # Judged by the path even when the folder is still a root.
        (
            (*server.vault.reference_folder_roots(), str(swapped.folders["replaced"])),
            sha,
        ),
    ):
        unconfirmed = remove_picture_files(
            server.vault.image_root, [(1, replaced, True, stored_sha)], roots
        )
        assert swapped.secret.is_file()
        assert len(unconfirmed) == 1

    assert not remove_picture_files(
        server.vault.image_root,
        [(2, ordinary, True, sha), (3, "own.png", False, None)],
        server.vault.reference_folder_roots(),
    )
    assert not os.path.exists(ordinary)
    assert not own.exists()


def test_delete_forever_does_not_take_a_library_file_through_a_linked_sub_folder(
    server, tmp_path
):
    """A folder below the reference folder is the link, and the library holds a
    copy of the picture, so path and content both fit. Positive controls: the
    file in an ordinary sub-folder goes, and so does one in a sub-folder that is
    a link to an ordinary place."""
    folder = tmp_path / "refs"
    inside = Path(server.vault.image_root) / "inside"
    targets = {"library": inside, "ordinary": tmp_path / "ordinary"}
    for sub in ("library", "ordinary", "real"):
        _write_png(str(folder / sub / "copy.png"))
    _add_reference_folder(server, str(folder))
    sha = ImageUtils.calculate_hash_from_file_path(str(folder / "real" / "copy.png"))
    for sub, target in targets.items():
        _write_png(str(target / "copy.png"))
        _swap_for_link(folder / sub, target)

    remove_picture_files_and_reconcile_ledger(
        server.vault,
        [
            (number, str(folder / sub / "copy.png"), True, sha)
            for number, sub in enumerate(("library", "ordinary", "real"), 1)
        ],
        set(),
    )

    kept = (inside / "copy.png").is_file()
    shutil.rmtree(inside)
    assert kept
    assert not (targets["ordinary"] / "copy.png").exists()
    assert not (folder / "real" / "copy.png").exists()


def test_caption_files_are_not_written_through_a_replaced_folder(server, swapped):
    """A caption edit writes beside the picture. It writes nothing beside
    PixlStash's own files, and still does in the two ordinary folders."""

    def describe(session):
        for folder_id in swapped.folder_ids.values():
            session.get(ReferenceFolder, folder_id).sync_descriptions = True
        for pid in swapped.picture_ids.values():
            session.get(Picture, pid).description = "A red square."
        session.commit()

    server.vault.db.run_task(describe)
    swapped.swap()
    beside_secret = set(os.listdir(swapped.secret.parent))
    for pid in swapped.picture_ids.values():
        sync_picture_sidecar(server, pid)

    written = set(os.listdir(swapped.secret.parent)) - beside_secret
    for name in written:
        (swapped.secret.parent / name).unlink()
    assert written == set()
    for name in ("ordinary", "linked"):
        assert len(os.listdir(swapped.folders[name])) == 2, name


@pytest.mark.parametrize(
    "act",
    ["relocate", "move from", "move into", "export captions", "import captions"],
)
def test_the_folder_routes_refuse_a_folder_replaced_by_a_link(
    server, swapped, tmp_path, act
):
    """Each would move, read or write files behind the link. Positive control:
    the same request about the ordinary folder is accepted."""
    swapped.swap()
    empty = tmp_path / "empty"
    empty.mkdir()
    before = sorted(os.listdir(swapped.secret.parent))

    def send(client, name):
        folder_id, pid = swapped.folder_ids[name], swapped.picture_ids[name]
        linked_id = swapped.folder_ids["linked"]
        path, body = {
            "relocate": (
                f"{folder_id}/relocate",
                {"destination_folder": str(empty / name)},
            ),
            "move from": (f"{linked_id}/move-pictures", {"picture_ids": [pid]}),
            "move into": (
                f"{folder_id}/move-pictures",
                {"picture_ids": [swapped.picture_ids["linked"]]},
            ),
            "export captions": (f"{folder_id}/metadata/export", {"types": ["tags"]}),
            "import captions": (f"{folder_id}/metadata/import", {"types": ["tags"]}),
        }[act]
        return client.post(f"/reference-folders/{path}", json=body)

    owner = _log_in(server)
    try:
        refused = send(owner, "replaced")
        accepted = send(owner, "ordinary")
    finally:
        owner.close()

    assert refused.status_code == 400, refused.text
    assert "The path is a link to" in refused.json()["detail"]
    assert sorted(os.listdir(swapped.secret.parent)) == before
    assert accepted.status_code == 200, accepted.text


@pytest.mark.parametrize("swapped", ["library"], indirect=True)
@pytest.mark.parametrize("act", ["export", "import"])
def test_a_folder_replaced_during_a_caption_export_or_import_is_left_alone(
    server, swapped, monkeypatch, act
):
    """The link appears right after the route checked the folder. Positive
    control: the same request about the ordinary folder."""
    library, folder = swapped.secret.parent, swapped.folders["replaced"]
    _own_captions(server, *swapped.picture_ids.values())
    for place in (library, swapped.folders["ordinary"]):
        (place / "private.txt").write_text("red square, from a file")
    checked = server.vault.reference_root_refusal

    def swap_after_the_check(stored, *place):
        refusal = checked(stored, *place)
        if stored == str(folder) and not os.path.islink(folder):
            swapped.swap()
        return refusal

    monkeypatch.setattr(server.vault, "reference_root_refusal", swap_after_the_check)
    owner = _log_in(server)
    try:
        for name in ("replaced", "ordinary"):
            answer = owner.post(
                f"/reference-folders/{swapped.folder_ids[name]}/metadata/{act}",
                json={"types": ["tags"]},
            )
            assert answer.status_code == 200, answer.text
        in_library = {
            path.name: path.read_text() for path in library.glob("private*.txt")
        }
    finally:
        owner.close()
        for path in library.glob("private*.txt"):
            path.unlink()

    assert os.path.islink(folder)
    assert in_library == {"private.txt": "red square, from a file"}
    assert _tags(server, swapped.picture_ids["replaced"]) == ["my own tag"]
    if act == "export":
        written = swapped.folders["ordinary"] / "private_tags.txt"
        assert written.read_text() == "my own tag"
    else:
        assert "from a file" in _tags(server, swapped.picture_ids["ordinary"])


def test_a_folder_route_answers_503_when_the_library_list_cannot_be_read(
    server, swapped, monkeypatch
):
    """It cannot tell then whether a folder overlaps a library, a link or not.
    Positive control: once the list can be read, the ordinary folder is
    exported and the replaced one is refused for what it is."""
    swapped.swap()

    def unreadable():
        raise LibraryRootsUnavailable("the hub is locked")

    def export() -> dict[str, int]:
        return {
            name: owner.post(
                f"/reference-folders/{swapped.folder_ids[name]}/metadata/export",
                json={"types": ["tags"]},
            ).status_code
            for name in ("replaced", "ordinary")
        }

    owner = _log_in(server)
    try:
        with monkeypatch.context() as patched:
            patched.setattr(server.vault, "own_folders", unreadable)
            unread = export()
        read = export()
    finally:
        owner.close()

    assert unread == {"replaced": 503, "ordinary": 503}
    assert read == {"replaced": 400, "ordinary": 200}


def test_no_scan_runs_while_the_library_list_cannot_be_read(
    server, tmp_path, monkeypatch
):
    """Neither one that is due nor one already queued. The folder is not shown
    as a mount error, since nothing is known to be wrong with it. Positive
    control: once the list can be read, the same scan adds the new picture."""
    folder = tmp_path / "photos"
    _write_png(str(folder / "new.png"))
    folder_id = _add_reference_folder(server, str(folder))
    finder = ReferenceFolderScanFinder(
        database=server.vault.db,
        path_mapper=server.path_mapper,
        root_refusal=server.vault.reference_root_refusal,
    )

    def unreadable():
        raise LibraryRootsUnavailable("the hub is locked")

    with monkeypatch.context() as patched:
        patched.setattr(server.vault, "own_folders", unreadable)
        assert finder.find_task() is None
        _scan(server, folder_id, folder)
        assert _picture_paths(server) == {}
        assert _folder_status(server, folder_id) == ReferenceFolderStatus.ACTIVE

    # Still due: the stopped scan did not count as one that was done.
    task = finder.find_task()
    assert task is not None and task.params["folder_id"] == folder_id
    _scan(server, folder_id, folder)
    assert list(_picture_paths(server).values()) == [str(folder / "new.png")]


def test_a_folder_that_holds_a_library_is_refused_without_a_link(
    server, tmp_path, monkeypatch
):
    """Such a row can come from a restored copy, or the library was made there
    later. Positive control: the folder beside it is served, scanned, watched
    and exported."""
    shelf, beside = tmp_path / "shelf", tmp_path / "beside"
    other = server.library_registry.create(str(shelf / "other"), "Other")
    watcher = _RecordingWatcher()
    monkeypatch.setattr(server.vault, "_ref_folder_watcher", watcher)
    owner = _log_in(server)
    seen = {}
    try:
        for folder in (shelf, beside):
            stored = str(folder / "private.png")
            _write_png(stored)
            folder_id = _add_reference_folder(server, str(folder))
            server.vault.watch_reference_folder(folder_id, str(folder))
            scan = _scan(server, folder_id, folder)
            exported = owner.post(
                f"/reference-folders/{folder_id}/metadata/export",
                json={"types": ["tags"]},
            )
            seen[folder] = (
                server.vault.library_picture_path(stored),
                stored in _picture_paths(server).values(),
                str(folder) in watcher.watched,
                scan["status"] == "mount_error",
                exported.status_code,
            )
    finally:
        owner.close()
        server.library_registry.forget(other.id)

    assert seen[shelf] == (None, False, False, True, 400)
    assert seen[beside] == (str(beside / "private.png"), True, True, False, 200)


# "above" leads inside the settings folder but over no library: the check for
# folders that overlap a library already refuses the other places.
@pytest.mark.parametrize("swapped", ["above"], indirect=True)
def test_saving_a_replaced_folder_unchanged_does_not_store_where_the_link_leads(
    server, swapped
):
    """The edit route stores the resolved path. A folder sent back as it was is
    not a new choice, so the link's target must not become the folder. Positive
    control: the folder under the owner's own link is resolved, as before."""

    def stored(name):
        return server.vault.db.run_immediate_read_task(
            lambda s: s.get(ReferenceFolder, swapped.folder_ids[name]).folder
        )

    swapped.swap()
    owner = _log_in(server)
    try:
        answers = {
            name: owner.patch(
                f"/reference-folders/{swapped.folder_ids[name]}",
                json={"folder": str(swapped.folders[name])},
            )
            for name in ("replaced", "linked")
        }
    finally:
        owner.close()

    assert answers["replaced"].status_code == 400, answers["replaced"].text
    assert "The path is a link to" in answers["replaced"].json()["detail"]
    assert stored("replaced") == str(swapped.folders["replaced"])
    assert answers["linked"].status_code == 200, answers["linked"].text
    assert stored("linked") == os.path.realpath(swapped.folders["linked"])


def test_a_resumed_folder_import_does_not_register_a_replaced_folder(server, tmp_path):
    """A folder-structure import can be finished days after its folder was read.
    Positive control: an ordinary folder is registered."""
    settings = Path(os.path.realpath(server.vault._server_config_path)).parent
    inside = settings / "inside"
    inside.mkdir()
    read, ordinary = tmp_path / "read", tmp_path / "ordinary"
    read.mkdir()
    ordinary.mkdir()
    _swap_for_link(read, inside)
    try:
        with pytest.raises(
            folder_structure_commit_service.CommitError, match="is a link to"
        ):
            folder_structure_commit_service.register_reference_folder(
                server, str(read), task_id="resumed"
            )
        added = folder_structure_commit_service.register_reference_folder(
            server, str(ordinary), task_id="resumed"
        )
    finally:
        inside.rmdir()

    assert added.folder == str(ordinary)
    assert server.vault.reference_folder_roots(validated=False) == (str(ordinary),)


def test_a_replaced_folder_is_not_watched(server, swapped, monkeypatch):
    """Neither at start-up nor when its watch is asked for by itself. Positive
    controls: the other two folders are watched."""
    swapped.swap()
    watcher = _RecordingWatcher()
    monkeypatch.setattr(server.vault, "_ref_folder_watcher", watcher)

    server.vault._start_existing_folder_watches()
    server.vault.watch_reference_folder(
        swapped.folder_ids["replaced"], str(swapped.folders["replaced"])
    )

    # The library's own folder is watched as well.
    assert set(watcher.watched) - {server.vault.image_root} == {
        str(swapped.folders[name]) for name in ("ordinary", "linked")
    }


def test_a_mapped_folder_replaced_by_a_link_is_refused(server, tmp_path, monkeypatch):
    """In Docker the row names the host path, and the folder that can be
    replaced is the container's. Positive control: before that, the mapped
    folder is a root and its picture is read."""
    host, container = tmp_path / "host" / "refs", tmp_path / "container" / "refs"
    _write_png(str(container / "private.png"))
    mapper = PathMapper({str(host): str(container)})
    monkeypatch.setattr(server.vault, "_path_mapper", mapper)
    monkeypatch.setattr(server, "path_mapper", mapper)
    _add_reference_folder(server, str(host))
    stored = str(container / "private.png")
    # The map names a mapped folder itself as "<folder>/.".
    roots = [os.path.normpath(r) for r in server.vault.reference_folder_roots()]
    assert roots == [str(host), str(container)]
    assert server.vault.library_picture_path(stored) == stored
    assert server.vault.reference_folder_mount_points() == ()

    settings = Path(os.path.realpath(server.vault._server_config_path)).parent
    secret = settings / "private.png"
    _write_distinct_png(secret)
    _swap_for_link(container, settings)
    try:
        assert server.vault.reference_folder_roots() == ()
        assert server.vault.library_picture_path(stored) is None
        [mount] = server.vault.reference_folder_mount_points()
        assert os.path.normpath(mount) == str(container)
    finally:
        secret.unlink()


def test_a_library_folder_that_is_a_link_changes_nothing_for_other_folders(
    server, tmp_path
):
    """A library reached through a link is protected where it really is. A
    folder replaced by a link to it is refused under either name. Positive
    control: an ordinary folder beside it is not."""
    real_library = tmp_path / "disk" / "library"
    real_library.mkdir(parents=True)
    named = tmp_path / "library"
    os.symlink(real_library, named, target_is_directory=True)
    for name, target in (("by-link", named), ("by-place", real_library)):
        os.symlink(target, tmp_path / name, target_is_directory=True)
        assert validate_reference_root(str(tmp_path / name), lambda: [str(named)])
    beside = tmp_path / "disk" / "photos"
    beside.mkdir()
    os.symlink(beside, tmp_path / "to-photos", target_is_directory=True)
    for folder in (beside, tmp_path / "to-photos"):
        assert validate_reference_root(str(folder), lambda: [str(named)]) is None


def test_the_library_list_is_not_read_for_a_folder_at_its_own_place(tmp_path):
    """The second list is asked for only when a folder leads elsewhere: the
    roots are read for every picture that is served."""

    def unread():
        raise AssertionError("the hub was read")

    assert validate_reference_root(os.path.realpath(tmp_path), unread) is None


# ---------------------------------------------------------------------------
# A share visitor's file is opened once
# ---------------------------------------------------------------------------

_FACE_BOX = [0, 0, 32, 32]


def _write_shared_media(clip: Path, photo: Path, colour, seconds: int, model: str):
    """A clip and a PNG in one flat *colour*, each carrying a graph that names
    *model*; the clip runs 10 frames a second and has an audio track."""
    graph = json.dumps(
        {"4": {"class_type": "LoraLoaderModelOnly", "inputs": {"lora_name": model}}}
    )
    clip.parent.mkdir(parents=True, exist_ok=True)
    info = PngInfo()
    info.add_text("prompt", graph)
    Image.new("RGB", (64, 64), colour).save(photo, pnginfo=info)
    exe = ffmpeg_utils.ffmpeg_executable()
    assert exe, "No ffmpeg found: put ffmpeg on PATH or set PIXLSTASH_FFMPEG."
    cmd = [exe, "-y", "-loglevel", "error", "-f", "lavfi"]
    cmd += ["-i", f"color=c=0x{bytes(colour).hex()}:d={seconds}:s=64x64:r=10"]
    cmd += ["-f", "lavfi", "-i", f"sine=d={seconds}", "-shortest"]
    cmd += ["-c:v", "mpeg4", "-c:a", "aac", "-movflags", "use_metadata_tags"]
    subprocess.run([*cmd, "-metadata", f"prompt={graph}", str(clip)], check=True)


def _seen(answer) -> object:
    """What a picture answer shows: the shared file's green, the secret's red."""
    if answer.status_code != 200:
        return answer.status_code
    pixels = Image.open(BytesIO(answer.content)).convert("RGB").getdata()
    green = any(g > 120 and r < 90 and b < 90 for r, g, b in pixels)
    red = any(r > 120 and g < 90 and b < 90 for r, g, b in pixels)
    return ("shared" if green else "") + ("secret" if red else "")


def _seen_metadata(answer) -> object:
    body = answer.json()
    named = [name for name in ("shared", "secret") if name in answer.text]
    return answer.status_code, named, body["frame_count"]


def _seen_json(*keys):
    return lambda answer: (
        [answer.json()[key] for key in keys]
        if answer.status_code == 200
        else answer.status_code
    )


# name -> (how the answer reads, the answer for the shared file, the answer when
# the file is refused). The name's suffix is the shared file's.
_SHARED_READS = {
    "face.mp4": (_seen, "shared", 404),
    "face.png": (_seen, "shared", 404),
    "cover.png": (_seen, "shared", ""),
    "thumbnail.mp4": (_seen, "shared", 404),
    "thumbnail.png": (_seen, "shared", 404),
    "storyboard.mp4": (_seen, "shared", 404),
    "anomaly.png": (_seen, "shared", 404),
    "waveform.mp4": (
        lambda answer: (
            round(answer.json()["duration"] or 0)
            if answer.status_code == 200
            else answer.status_code
        ),
        1,
        404,
    ),
    "status.mp4": (
        _seen_json("state", "duration_seconds"),
        ["none", 1.0],
        ["unavailable", None],
    ),
    "metadata.mp4": (_seen_metadata, (200, ["shared"], 10), (200, [], None)),
    "metadata.png": (_seen_metadata, (200, ["shared"], 1), (200, [], None)),
    "graph.mp4": (lambda a: "shared" in a.text, True, False),
    "graph.png": (lambda a: "shared" in a.text, True, False),
    "loras.mp4": (
        lambda a: [lora["name"] for lora in a.json()[0]["variants"][0]["loras"] or []],
        ["shared"],
        [],
    ),
}


@pytest.fixture
def shared_reads(server, tmp_path, monkeypatch):
    """Every route that reads a picture for a share link's visitor, each with a
    file of its own in a reference folder.

    Yields ``read(name)``, what the visitor is given for that file; the files,
    by name; and ``put(name, kind)``, which puts a link or a named pipe in a
    file's place.
    """
    folder = tmp_path / "refs"
    _write_shared_media(
        folder / "own.mp4", folder / "own.png", (20, 170, 20), 1, "shared"
    )
    secrets = {
        "protected": Path(server.vault.image_root) / "secret",
        "outside": tmp_path / "outside" / "secret",
    }
    for stem in secrets.values():
        _write_shared_media(
            stem.with_suffix(".mp4"),
            stem.with_suffix(".png"),
            (190, 20, 20),
            2,
            "secret",
        )
    rf_id = _add_reference_folder(server, str(folder))
    files, ids = {}, {}
    for name in _SHARED_READS:
        files[name] = folder / name
        shutil.copy(folder / f"own{files[name].suffix}", files[name])
        ids[name] = _add_picture(
            server,
            str(files[name]),
            rf_id,
            width=64,
            height=64,
            run_workflow_id="wf" if name == "loras.mp4" else None,
        )

    # The localiser needs a model; the file it was handed is what is asked here.
    def _localised(task, timeout):
        shown = BytesIO()
        task._rgb_image.save(shown, format="PNG")
        region = {
            "box": None,
            "diffuse": True,
            "heatmap": base64.b64encode(shown.getvalue()).decode(),
        }
        return AnomalyRegionResult(AnomalyRegionOutcome.OK, region, 1)

    monkeypatch.setattr(
        server.vault,
        "_engine",
        types.SimpleNamespace(
            pixlstash_tagger_service=types.SimpleNamespace(version=lambda: 1)
        ),
    )
    monkeypatch.setattr(
        server.vault, "_task_runner", types.SimpleNamespace(submit_and_wait=_localised)
    )
    monkeypatch.setattr(_misc, "run_filed_workflow_ids", lambda hub: ["wf"])

    owner = _log_in(server)
    set_id = owner.post("/picture_sets", json={"name": "Shared"}).json()["picture_set"][
        "id"
    ]
    owner.post(f"/picture_sets/{set_id}/members/{ids['cover.png']}")
    characters = {
        name: owner.post("/characters", json={"name": name}).json()["character"]["id"]
        for name in ("face.mp4", "face.png")
    }

    def _add_faces(session):
        for name, character_id in characters.items():
            session.add(
                Face(
                    picture_id=ids[name],
                    frame_index=0,
                    face_index=0,
                    character_id=character_id,
                    bbox=_FACE_BOX,
                )
            )
        session.commit()

    def _wipe(session):
        for model in (Face, PictureSetMember, Character, PictureSet):
            session.exec(delete(model))
        session.commit()

    server.vault.db.run_task(_add_faces)

    def _read(name):
        pid, kind = ids[name], name.partition(".")[0]
        scope = {"resource_type": "picture", "resource_id": pid}
        params = {}
        if kind == "face":
            scope = {
                "resource_type": "character",
                "resource_id": characters[name],
            }
            url = f"/characters/{characters[name]}/thumbnail"
        elif kind == "cover":
            scope = {"resource_type": "picture_set", "resource_id": set_id}
            url = f"/picture_sets/{set_id}/thumbnail"
        elif kind == "anomaly":
            url, params = f"/pictures/{pid}/anomaly_region", {"tag": "hand"}
        else:
            url = {
                "thumbnail": f"/pictures/thumbnails/{pid}.webp",
                "storyboard": f"/pictures/storyboards/{pid}.webp",
                "waveform": f"/pictures/waveforms/{pid}.json",
                "status": f"/pictures/video-copies/{pid}/status",
                "metadata": f"/pictures/{pid}/metadata",
                "graph": f"/comfyui/pictures/{pid}/workflow",
                "loras": "/pictures/workflows",
            }[kind]
        token = mint_read_token(
            owner, name, watermark=False, strip_metadata=False, **scope
        )
        visitor = bearer_client(server, token)
        try:
            answer = visitor.get(url, params=params)
        finally:
            visitor.close()
        if kind == "anomaly" and answer.status_code == 200:
            answer = types.SimpleNamespace(
                status_code=200, content=base64.b64decode(answer.json()["heatmap"])
            )
        return _SHARED_READS[name][0](answer)

    with contextlib.ExitStack() as pipes:

        def put(name, kind) -> list:
            """Put *kind* in the file's place. For a pipe, the reads it freed."""
            if kind == "pipe":
                os.unlink(files[name])
                return pipes.enter_context(named_pipe(files[name]))
            link = tmp_path / f"link-{name}"
            os.symlink(secrets[kind].with_suffix(files[name].suffix), link)
            os.replace(link, files[name])
            return []

        yield _read, files, put

    owner.close()
    server.vault.db.run_task(_wipe)


_SWAPS = [
    "protected",
    "outside",
    pytest.param(
        "pipe",
        marks=pytest.mark.skipif(
            not hasattr(os, "mkfifo"), reason="no named pipes on Windows"
        ),
    ),
]


def _swap_before_the_first_open(server, monkeypatch, pending, put):
    """Have the first call that opens a file of *pending* (name -> path),
    whatever call that is, run ``put(name)`` first."""

    def _swapping_first(real):
        def _opened(*args, **kwargs):
            first = args[0] if args else None
            named = first if isinstance(first, list) else [first]
            for name in [n for n, path in pending.items() if path in map(str, named)]:
                del pending[name]
                put(name)
            return real(*args, **kwargs)

        return _opened

    for owner, call in (
        (cv2, "VideoCapture"),
        (Image, "open"),
        (subprocess, "Popen"),
        (builtins, "open"),
        (vault_module, "open_checked"),
        (reference_folder_validator, "open_checked"),
        (server.vault, "open_picture"),
    ):
        monkeypatch.setattr(owner, call, _swapping_first(getattr(owner, call)))


@pytest.mark.parametrize("kind", _SWAPS)
def test_a_file_swapped_before_a_share_visitors_read_opens_it_is_refused(
    server, shared_reads, monkeypatch, kind
):
    """§13. The path is checked, and then the file is swapped for a link that
    leads out of the shared folder or for a named pipe, just before the first
    call that opens it, whatever call that is. The visitor gets the answer for a
    missing file, and nothing waits on the pipe."""
    read, files, put = shared_reads
    pending, freed = {}, []
    _swap_before_the_first_open(
        server, monkeypatch, pending, lambda name: freed.append(put(name, kind))
    )

    answers = {}
    for name, path in files.items():
        pending[name] = os.path.realpath(path)
        answers[name] = read(name)

    assert pending == {}, "never opened, so never swapped"
    assert answers == {name: refused for name, (_, _, refused) in _SHARED_READS.items()}
    assert [reads for reads in freed if reads] == []


@pytest.mark.parametrize("kind", [_SWAPS[0], _SWAPS[2]])
def test_a_file_swapped_before_the_thumbnail_sweep_opens_it_gets_no_thumbnail(
    server, shared_reads, monkeypatch, kind
):
    """§13. The background sweep renders the bitmaps a share visitor is sent. A
    file swapped, before the sweep opens it, for a link into a protected folder
    or for a named pipe is not rendered; the rest of the batch is."""
    _, files, put = shared_reads
    finder = MissingThumbnailFinder(
        server.vault.db,
        server.vault.library_picture_path,
        open_picture=server.vault.open_picture,
    )
    task = finder.find_task()
    swapped = ("thumbnail.mp4", "thumbnail.png")
    pending = {name: os.path.realpath(files[name]) for name in swapped}
    freed = []
    _swap_before_the_first_open(
        server, monkeypatch, pending, lambda name: freed.append(put(name, kind))
    )

    try:
        task._run_task()
    finally:
        finder.on_task_complete(task, None)

    assert pending == {}, "never opened, so never swapped"
    rendered = {
        name
        for name, path in files.items()
        if os.path.isfile(
            ImageUtils.get_thumbnail_path(server.vault.image_root, str(path))
        )
    }
    assert rendered == set(files) - set(swapped)
    assert [reads for reads in freed if reads] == []


@pytest.mark.parametrize("kind", [_SWAPS[0], _SWAPS[2]])
def test_a_video_swapped_before_its_playable_copy_is_made_gets_no_copy(
    server, shared_reads, monkeypatch, kind
):
    """§13. A share visitor can be sent the playable copy the owner had made. A
    video swapped, before the copy opens it, for a link into a protected folder
    or for a named pipe is not copied."""
    _, files, put = shared_reads
    source = str(files["status.mp4"])
    pid = server.vault.db.run_immediate_read_task(
        lambda session: session.exec(
            select(Picture.id).where(Picture.file_path == source)
        ).one()
    )
    pending, freed, swap_now = {}, [], threading.Event()
    _swap_before_the_first_open(
        server, monkeypatch, pending, lambda name: freed.append(put(name, kind))
    )
    # One copy runs at a time, so this holds the next one back until the route
    # has read the file it was asked about.
    _thumbnails._copy_executor.submit(swap_now.wait, 60)
    owner = _log_in(server)
    try:
        started = owner.post(f"/pictures/video-copies/{pid}", json={"confirm": True})
        pending["status.mp4"] = os.path.realpath(source)
        swap_now.set()
        _thumbnails._copy_executor.submit(lambda: None).result(timeout=60)
    finally:
        swap_now.set()
        owner.close()

    assert started.json()["state"] == "preparing"
    assert pending == {}, "never opened, so never swapped"
    assert not os.path.exists(ImageUtils.video_copy_path(server.vault.image_root, pid))
    assert [reads for reads in freed if reads] == []


@pytest.mark.parametrize("kind", [None, *_SWAPS])
def test_a_share_visitor_reads_the_file_that_was_checked(
    server, shared_reads, monkeypatch, kind
):
    """§13. The file is swapped once the contained open has returned it. Every
    route answers from the file that was opened, and none opens the path again.
    With no swap (``None``) the visitor gets the same answers."""
    read, files, put = shared_reads
    pending, freed = {}, []
    contained_open = server.vault.open_contained_picture

    def _opened_then_swapped(stored_path):
        handle = contained_open(stored_path)
        for name in [n for n, path in pending.items() if path == stored_path]:
            del pending[name]
            try:
                freed.append(put(name, kind))
            except PermissionError:
                # Windows lets nobody replace a file while it is open.
                assert os.name == "nt"
        return handle

    if kind is not None:
        monkeypatch.setattr(
            server.vault, "open_contained_picture", _opened_then_swapped
        )

    answers = {}
    for name, path in files.items():
        if kind is not None:
            pending[name] = str(path)
        answers[name] = read(name)

    assert answers == {name: shared for name, (_, shared, _) in _SHARED_READS.items()}
    assert pending == {}, "not read through the contained open"
    assert [reads for reads in freed if reads] == []
