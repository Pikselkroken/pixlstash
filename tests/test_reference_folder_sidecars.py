"""Tests for the split tags/description sidecar feature on reference folders.

Covers the pure caption-file utilities (classification, resolution, detection)
and the end-to-end scan/export/write-back behaviour through a real Server:

- a scan reads tags and descriptions from separate sidecar files;
- enabling sync exports a picture's tags/descriptions to new sidecar files;
- empty content never creates a sidecar;
- tag write-back updates only the tags sidecar, leaving the description alone.
"""

import errno
import json
import logging
import math
import os
import shutil
import stat
import struct
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from PIL import Image
from sqlmodel import Session, delete, select

from pixlstash.db_models import (
    Picture,
    PictureMove,
    PictureSet,
    PictureSetMember,
    ReferenceFolder,
    Tag,
)
from pixlstash.db_models.picture_move import RETENTION_S
from pixlstash.event_types import EventType
from pixlstash.routes.reference_folders import (
    _move_and_flush,
    _validate_sidecar_suffix,
)
from pixlstash.routes import reference_folders as reference_folders_routes
from pixlstash.routes.pictures import _crud as crud_routes
from pixlstash.server import Server
from pixlstash.services.model_mover import publish_no_clobber, unlink_source
from pixlstash.services.scrapheap_service import (
    purge_scrapheap_pictures,
    scrapheap_vanished_pictures_in_session,
)
from pixlstash.tasks import TaskType, reference_folder_scan_task
from pixlstash.tasks.base_task import TaskStatus
from pixlstash.tasks.missing_description_finder import MissingDescriptionFinder
from pixlstash.tasks.missing_file_purge_task import MissingFilePurgeTask
from pixlstash.tasks.reference_folder_scan_task import ReferenceFolderScanTask
from pixlstash.tasks.tag_task import TagTask
from pixlstash.utils import caption_file_utils, reference_folder_validator
from pixlstash.utils.caption_file_utils import (
    SIDECAR_TYPE_TAGS,
    CaptionOwners,
    attach_sidecars,
    classify_sidecar,
    detect_folder_suffixes,
    is_safe_sidecar_suffix,
    read_caption_text,
    resolve_typed_sidecar,
    sidecar_path,
    sniff_caption,
    write_sidecar,
    writeback_path,
)
from pixlstash.utils.image_processing.image_utils import ImageUtils
from pixlstash.utils.path_mapper import PathMapper
from pixlstash.utils.service.caption_utils import (
    read_in_outside_description,
    sync_picture_sidecar,
)
from tests.utils import named_pipe


# ---------------------------------------------------------------------------
# Pure utility tests (no Server needed)
# ---------------------------------------------------------------------------


def _write(path, content):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content)


def test_classify_sidecar_by_name(tmp_path):
    tags = tmp_path / "a_tags.txt"
    desc = tmp_path / "a_description.txt"
    caption = tmp_path / "a.caption"
    _write(str(tags), "anything at all")
    _write(str(desc), "1girl, solo")  # name wins over content
    _write(str(caption), "free text")
    assert classify_sidecar(str(tags), str(tmp_path)) == "tags"
    assert classify_sidecar(str(desc), str(tmp_path)) == "description"
    assert classify_sidecar(str(caption), str(tmp_path)) == "description"


def test_classify_bare_txt_by_content(tmp_path):
    tags_like = tmp_path / "a.txt"
    prose_like = tmp_path / "b.txt"
    _write(str(tags_like), "1girl, solo, long hair, looking at viewer, smile")
    _write(
        str(prose_like),
        "A young woman with long hair stands in a sunlit field, smiling at the camera.",
    )
    assert classify_sidecar(str(tags_like), str(tmp_path)) == "tags"
    assert classify_sidecar(str(prose_like), str(tmp_path)) == "description"


def test_resolve_typed_sidecar_routes_bare_txt(tmp_path):
    img = tmp_path / "photo.png"
    img.write_bytes(b"x")
    _write(str(tmp_path / "photo.txt"), "cat, dog, tree")
    # The bare .txt classifies as tags, so it resolves for tags and not for descriptions.
    folder = str(tmp_path)
    assert resolve_typed_sidecar(str(img), "tags", None, folder) == str(
        tmp_path / "photo.txt"
    )
    assert resolve_typed_sidecar(str(img), "description", None, folder) is None
    # An explicit suffix is matched exactly (and not found here).
    assert resolve_typed_sidecar(str(img), "tags", "_tags.txt", folder) is None


def test_detect_folder_suffixes(tmp_path):
    for stem in ("one", "two", "three"):
        (tmp_path / f"{stem}.png").write_bytes(b"x")
        _write(str(tmp_path / f"{stem}_tags.txt"), "a, b, c")
        _write(str(tmp_path / f"{stem}_description.txt"), "A sentence about it.")
    result = detect_folder_suffixes(str(tmp_path))
    assert result["tags_suffix"] == "_tags.txt"
    assert result["description_suffix"] == "_description.txt"
    assert result["found_tags"] is True
    assert result["found_descriptions"] is True


def test_detect_folder_suffixes_empty(tmp_path):
    (tmp_path / "lonely.png").write_bytes(b"x")
    result = detect_folder_suffixes(str(tmp_path))
    assert result == {
        "tags_suffix": None,
        "description_suffix": None,
        "found_tags": False,
        "found_descriptions": False,
    }


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no named pipes on Windows")
def test_detect_folder_suffixes_does_not_open_a_named_pipe(tmp_path):
    """Opening a named pipe to read waits for a writer, so one named like a
    caption would hold up the scan that probes the folder."""
    for stem in ("one", "two"):
        (tmp_path / f"{stem}.png").write_bytes(b"x")
    _write(str(tmp_path / "one_tags.txt"), "a, b, c")

    with named_pipe(str(tmp_path / "two_description.txt")) as freed:
        result = detect_folder_suffixes(str(tmp_path))

    assert freed == [], "the probe opened the named pipe"
    assert result["tags_suffix"] == "_tags.txt"
    assert result["found_descriptions"] is False


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no named pipes on Windows")
def test_write_sidecar_does_not_open_a_named_pipe_at_its_name(tmp_path):
    """Opening a named pipe to read waits for a writer, so the read that
    compares the old content would hold up the write-back."""
    target = tmp_path / "photo_tags.txt"

    with named_pipe(str(target)) as freed:
        written = write_sidecar(str(target), "cat, dog", str(tmp_path))
        content = target.read_text(encoding="utf-8")

    assert freed == [], "the compare read opened the named pipe"
    assert written is not None
    assert content == "cat, dog"


def test_write_sidecar_does_not_compare_through_a_link_out_of_its_folder(tmp_path):
    """The compare read is bounded by the folder, as the import's read is, so
    whether a link out of it is written over does not depend on what the file
    it leads to holds. That file is left as it is."""
    folder = tmp_path / "refs"
    folder.mkdir()
    _write(str(tmp_path / "secret.txt"), "test-hunter2")
    link = folder / "photo_tags.txt"
    os.symlink(tmp_path / "secret.txt", link)

    assert write_sidecar(str(link), "test-hunter2", str(folder)) is not None

    assert not link.is_symlink()
    assert link.read_text(encoding="utf-8") == "test-hunter2"
    assert (tmp_path / "secret.txt").read_text(encoding="utf-8") == "test-hunter2"


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
def test_write_sidecar_leaves_a_caption_other_users_can_read(tmp_path):
    """A new caption gets the mode any new file gets here, and a rewritten one
    keeps its own, so a trainer or a share run by another user still reads it."""
    beside = tmp_path / "beside.txt"
    beside.write_text("")
    shared = tmp_path / "photo_tags.txt"
    shared.write_text("cat")
    shared.chmod(0o664)
    private = tmp_path / "private_tags.txt"
    private.write_text("cat")
    private.chmod(0o600)

    new = tmp_path / "new_tags.txt"
    for path in (new, shared, private):
        assert write_sidecar(str(path), "cat, dog", str(tmp_path)) is not None

    def mode(path):
        return stat.S_IMODE(path.stat().st_mode)

    assert mode(new) == mode(beside)
    assert mode(shared) == 0o664
    assert mode(private) == 0o600


@pytest.mark.skipif(sys.platform != "linux", reason="Linux access lists")
def test_write_sidecar_keeps_a_caption_access_list(tmp_path):
    """Wrong if a caption shared with one user through an access list loses the
    list: that user can no longer read it, and the file's group can."""
    caption = tmp_path / "photo_tags.txt"
    caption.write_text("cat")
    caption.chmod(0o600)
    # What ``setfacl -m u:1234:r`` stores: (tag, permissions, user id) for the
    # owner, user 1234, the group (nothing), the mask and everyone else.
    no_id = 0xFFFFFFFF
    entries = [(1, 6, no_id), (2, 4, 1234), (4, 0, no_id), (16, 4, no_id)]
    access_list = struct.pack("<I", 2) + b"".join(
        struct.pack("<HHI", *entry) for entry in [*entries, (32, 0, no_id)]
    )
    try:
        os.setxattr(caption, "system.posix_acl_access", access_list)
    except OSError as exc:
        pytest.skip(f"this file system has no access lists: {exc}")

    assert write_sidecar(str(caption), "cat, dog", str(tmp_path)) is not None

    assert os.getxattr(caption, "system.posix_acl_access") == access_list


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
@pytest.mark.skipif(os.name != "posix", reason="POSIX file groups")
def test_write_sidecar_keeps_the_group_of_a_caption(tmp_path):
    """Wrong if a caption shared through its group ends up in another group: the
    people it was shared with can no longer read it, and others can."""
    caption = tmp_path / "photo_tags.txt"
    caption.write_text("cat")
    others = [gid for gid in os.getgroups() if gid != caption.stat().st_gid]
    if not others:
        pytest.skip("this user is in one group only")
    os.chown(caption, -1, others[0])
    caption.chmod(0o640)

    assert write_sidecar(str(caption), "cat, dog", str(tmp_path)) is not None

    after = caption.stat()
    assert (after.st_gid, stat.S_IMODE(after.st_mode)) == (others[0], 0o640)


@pytest.mark.skipif(os.name != "posix", reason="POSIX file groups")
@pytest.mark.parametrize(("before", "after"), [(0o640, 0o600), (0o644, 0o644)])
def test_write_sidecar_gives_another_group_only_what_everyone_had(
    tmp_path, monkeypatch, before, after
):
    """Wrong if a caption that cannot keep its group gives that group's access
    to the group the new file is in: those people could not read it before."""
    caption = tmp_path / "photo_tags.txt"
    caption.write_text("cat")
    caption.chmod(before)

    def refuse(*_args, **_kwargs):
        raise PermissionError("not a member of the group")

    monkeypatch.setattr(os, "chown", refuse)

    assert write_sidecar(str(caption), "cat, dog", str(tmp_path)) is not None

    assert stat.S_IMODE(caption.stat().st_mode) == after


def test_write_sidecar_gives_an_emptied_caption_a_new_time(tmp_path):
    """Wrong if a caption that loses its last tag keeps its old modification
    time, so a backup or another tool misses the change."""
    caption = tmp_path / "photo_tags.txt"
    caption.write_text("cat")
    os.utime(caption, (1_000_000_000, 1_000_000_000))

    assert write_sidecar(str(caption), "", str(tmp_path)) > 1_000_000_000


def test_write_sidecar_writes_on_a_drive_that_refuses_permissions(
    tmp_path, monkeypatch
):
    """Some network and FAT drives refuse ``chmod``. The text is still written."""
    caption = tmp_path / "photo_tags.txt"
    caption.write_text("cat")

    def refuse(*_args, **_kwargs):
        raise PermissionError("chmod refused")

    monkeypatch.setattr(os, "chmod", refuse)

    assert write_sidecar(str(caption), "cat, dog", str(tmp_path)) is not None
    assert caption.read_text() == "cat, dog"


def test_write_sidecar_writes_over_a_caption_that_is_not_utf8(tmp_path):
    """A caption another tool saved in a legacy encoding is replaced by new
    text that holds no U+FFFD."""
    target = tmp_path / "photo_tags.txt"
    target.write_bytes("café, dog".encode("cp1252"))

    written = write_sidecar(str(target), "cat, dog", str(tmp_path))

    assert written is not None
    assert target.read_text(encoding="utf-8") == "cat, dog"


def test_write_sidecar_does_not_write_u_fffd_over_a_caption_that_is_not_utf8(
    tmp_path, caplog
):
    """Text read in with U+FFFD for the characters of a legacy caption would
    lose those characters from the file, so the file is left as it is."""
    target = tmp_path / "photo_tags.txt"
    target.write_bytes("café, dog".encode("cp1252"))

    with caplog.at_level(logging.WARNING, logger="pixlstash.utils.caption_file_utils"):
        assert write_sidecar(str(target), "caf\ufffd, dog, cat", str(tmp_path)) is None

    assert target.read_bytes() == "café, dog".encode("cp1252")
    assert any(
        "Not writing caption file" in m and str(target) in m for m in caplog.messages
    )


def test_write_sidecar_leaves_a_cp1252_caption_that_holds_the_text(tmp_path):
    """The compare read decodes the file as the import does, so writing the
    text it already holds leaves it as it is."""
    target = tmp_path / "photo_tags.txt"
    target.write_bytes("café, dog".encode("cp1252"))

    assert write_sidecar(str(target), "café, dog", str(tmp_path)) is not None
    assert target.read_bytes() == "café, dog".encode("cp1252")


def test_a_byte_order_mark_is_not_read_into_a_caption_that_is_not_utf8(tmp_path):
    """A byte order mark is dropped on the Windows-1252 read too, so it does
    not start the first tag."""
    target = tmp_path / "photo_tags.txt"
    target.write_bytes(b"\xef\xbb\xbf" + "café, dog".encode("cp1252"))

    assert read_caption_text(str(target), str(tmp_path)) == "café, dog"


def test_sniff_caption_reads_a_caption_that_is_not_utf8(tmp_path):
    """A Windows-1252 caption shows its accents, and a UTF-8 caption whose
    read limit cuts a character in two still reads as UTF-8."""
    legacy = tmp_path / "a_tags.txt"
    legacy.write_bytes("café, dog".encode("cp1252"))
    long_utf8 = tmp_path / "b_description.txt"
    long_utf8.write_bytes(("x" + "é" * 3000).encode("utf-8"))

    assert sniff_caption(str(legacy), str(tmp_path)) == ("tags", "café, dog")
    assert sniff_caption(str(long_utf8), str(tmp_path)) == (
        "description",
        "x" + "é" * 99,
    )


# ---------------------------------------------------------------------------
# Sidecar suffix is a path component - it must not allow traversal (CWE-22)
# ---------------------------------------------------------------------------


def test_sidecar_path_allows_clean_suffix():
    assert sidecar_path("/refs/f/photo.png", "_tags.txt") == "/refs/f/photo_tags.txt"
    assert sidecar_path("/refs/f/photo.png", ".caption") == "/refs/f/photo.caption"
    assert sidecar_path("/refs/f/photo.png", ".txt") == "/refs/f/photo.txt"


@pytest.mark.parametrize(
    "evil_suffix",
    [
        "_t.txt/../../../../etc/cron.d/evil",
        "_t.txt/../../sibling.txt",
        "/../../etc/passwd",
        "../escape.txt",
    ],
)
def test_sidecar_path_rejects_traversal(evil_suffix):
    """A suffix that would redirect the write outside the image's own directory
    must be rejected at the sink (defence in depth behind the API validator)."""
    with pytest.raises(ValueError):
        sidecar_path("/refs/f/photo.png", evil_suffix)


def test_validate_sidecar_suffix_accepts_known_conventions():
    for good in ("_tags.txt", "_description.txt", "_wd14.txt", ".caption", ".txt"):
        _validate_sidecar_suffix(good)  # must not raise


@pytest.mark.parametrize(
    "evil_suffix",
    [
        "_t.txt/../../../../etc/cron.d/evil",
        "../escape.txt",
        "a/b.txt",
        "a\\b.txt",
        "..",
        "_t..txt",
        "x" * 65,  # over the length cap
        "_t .txt",  # space is not allowed
    ],
)
def test_validate_sidecar_suffix_rejects_dangerous(evil_suffix):
    """The API trust-boundary validator rejects anything that is not a bare
    filename fragment, returning a 400 rather than storing a traversal path."""
    with pytest.raises(HTTPException) as exc:
        _validate_sidecar_suffix(evil_suffix)
    assert exc.value.status_code == 400


def test_detect_folder_suffixes_ignores_cross_directory_match(tmp_path):
    """A sidecar in a *subdirectory* must not be claimed by an image above it.

    ``detect_folder_suffixes`` walks subdirectories, so matching an image stem
    against a sidecar path by bare string prefix let ``/root/a.png`` claim
    ``/root/ab/c.txt`` and derive the suffix ``"b/c.txt"`` - a separator-bearing
    value that would then be persisted as the folder's convention and appended
    to every image stem. Only same-directory stems may match.
    """
    root = str(tmp_path)
    Image.new("RGB", (8, 8)).save(os.path.join(root, "a.png"), format="PNG")
    os.makedirs(os.path.join(root, "ab"), exist_ok=True)
    _write(os.path.join(root, "ab", "c.txt"), "cat, calm")

    detected = detect_folder_suffixes(root)

    for key in ("tags_suffix", "description_suffix"):
        suffix = detected[key]
        assert suffix is None or is_safe_sidecar_suffix(suffix), (key, suffix)


def test_detect_folder_suffixes_still_finds_same_directory_convention(tmp_path):
    """The dirname restriction must not break ordinary detection."""
    root = str(tmp_path)
    Image.new("RGB", (8, 8)).save(os.path.join(root, "a.png"), format="PNG")
    _write(os.path.join(root, "a_tags.txt"), "cat, calm, sitting")

    detected = detect_folder_suffixes(root)

    assert detected["tags_suffix"] == "_tags.txt"
    assert detected["found_tags"] is True


@pytest.mark.parametrize(
    "unsafe", ["b/c.txt", "../escape.txt", "a\\b.txt", "..", "x" * 65]
)
def test_is_safe_sidecar_suffix_rejects_unsafe(unsafe):
    assert is_safe_sidecar_suffix(unsafe) is False


@pytest.mark.parametrize(
    "good", ["_tags.txt", "_description.txt", "_wd14.txt", ".caption", ".txt"]
)
def test_is_safe_sidecar_suffix_accepts_conventions(good):
    assert is_safe_sidecar_suffix(good) is True


def test_writeback_path_returns_none_for_unusable_configured_suffix():
    """A folder configured before the rule was enforced everywhere must not
    raise through the caller and wedge a scan - it reports 'no path'."""
    assert (
        writeback_path("/refs/f/photo.png", SIDECAR_TYPE_TAGS, "../escape.txt", None)
        is None
    )
    # An already-resolved existing path is still honoured when it is the image
    # stem plus a safe suffix (the only shape a legitimately recorded sidecar
    # path can have - see #776 for why anything else is refused).
    assert (
        writeback_path(
            "/refs/f/photo.png",
            SIDECAR_TYPE_TAGS,
            "../escape.txt",
            "/refs/f/photo_tags.txt",
        )
        == "/refs/f/photo_tags.txt"
    )
    # An existing path that is NOT stem+suffix (e.g. a fabricated tags_file
    # column) is ignored; with no usable configured suffix either, no path.
    assert (
        writeback_path(
            "/refs/f/photo.png", SIDECAR_TYPE_TAGS, "../escape.txt", "/refs/f/ok.txt"
        )
        is None
    )
    # And a clean suffix is unaffected.
    assert (
        writeback_path("/refs/f/photo.png", SIDECAR_TYPE_TAGS, "_tags.txt", None)
        == "/refs/f/photo_tags.txt"
    )


def test_resolve_typed_sidecar_returns_none_for_unusable_configured_suffix():
    assert (
        resolve_typed_sidecar(
            "/refs/f/photo.png", SIDECAR_TYPE_TAGS, "../escape.txt", "/refs/f"
        )
        is None
    )


def test_a_caption_linked_out_of_its_folder_is_not_read(tmp_path):
    """A caption file that is a link to a file outside the folder being read
    is neither read nor sniffed; an ordinary caption and a link that stays
    inside the folder still are."""
    folder = tmp_path / "refs"
    (folder / "captions").mkdir(parents=True)
    _write(str(tmp_path / "secret.txt"), "test-hunter2, key")
    _write(str(folder / "captions" / "cat.txt"), "cat, whiskers")
    _write(str(folder / "dog_tags.txt"), "dog")
    os.symlink(tmp_path / "secret.txt", folder / "out_tags.txt")
    os.symlink(folder / "captions" / "cat.txt", folder / "in_tags.txt")

    refs = str(folder)
    assert read_caption_text(str(folder / "out_tags.txt"), refs) is None
    assert sniff_caption(str(folder / "out_tags.txt"), refs) is None
    assert read_caption_text(str(folder / "in_tags.txt"), refs) == "cat, whiskers"
    assert sniff_caption(str(folder / "in_tags.txt"), refs) == (
        "tags",
        "cat, whiskers",
    )
    assert read_caption_text(str(folder / "dog_tags.txt"), refs) == "dog"


def test_a_caption_linked_out_of_its_folder_is_logged_once(tmp_path, caplog):
    """A scan asks about the same caption file on every pass, so a link out of
    the folder is logged the first time it is refused, and again only after it
    has read in bounds."""
    folder = tmp_path / "refs"
    folder.mkdir()
    _write(str(tmp_path / "secret.txt"), "test-hunter2")
    _write(str(folder / "dog.txt"), "dog")
    link = folder / "cat_tags.txt"
    os.symlink(tmp_path / "secret.txt", link)
    refs = str(folder)

    def logged() -> int:
        return sum("Not reading caption file" in m for m in caplog.messages)

    with caplog.at_level(logging.WARNING, logger="pixlstash.utils.caption_file_utils"):
        for _ in range(2):
            assert read_caption_text(str(link), refs) is None
            assert sniff_caption(str(link), refs) is None
        assert logged() == 1
        link.unlink()
        os.symlink(folder / "dog.txt", link)
        assert read_caption_text(str(link), refs) == "dog"
        link.unlink()
        os.symlink(tmp_path / "secret.txt", link)
        assert read_caption_text(str(link), refs) is None
        assert logged() == 2


def test_a_caption_refused_for_another_reason_is_logged_again(
    tmp_path, caplog, monkeypatch
):
    """A refusal is logged again when its reason changes, and not when only the
    spelling of the folder does."""
    if not os.path.isfile("/etc/hosts"):
        pytest.skip("no /etc/hosts on this platform")
    monkeypatch.setattr(caption_file_utils, "_refused_captions", {})
    folder = tmp_path / "refs"
    folder.mkdir()
    os.symlink(folder, tmp_path / "alias")
    link = folder / "cat_tags.txt"
    os.symlink("/etc/hosts", link)

    def logged() -> int:
        return sum("Not reading caption file" in m for m in caplog.messages)

    with caplog.at_level(logging.WARNING, logger="pixlstash.utils.caption_file_utils"):
        assert read_caption_text(str(link), str(folder)) is None
        assert read_caption_text(str(link), str(tmp_path / "alias")) is None
        assert logged() == 1
        # Read from "/", the link stays in the folder but leads into /etc.
        assert read_caption_text(str(link), "/") is None
        assert logged() == 2
        assert read_caption_text(str(link), str(folder)) is None
        assert logged() == 3


def test_refused_captions_are_cleared_past_the_cap(tmp_path, monkeypatch):
    """A link deleted while refused is never read again, so the map of
    refusals is cleared once it is full rather than kept growing."""
    monkeypatch.setattr(caption_file_utils, "_refused_captions", {})
    monkeypatch.setattr(caption_file_utils, "_REFUSED_CAPTIONS_CAP", 2)
    folder = tmp_path / "refs"
    folder.mkdir()
    _write(str(tmp_path / "secret.txt"), "test-hunter2")
    for name in ("a", "b", "c"):
        os.symlink(tmp_path / "secret.txt", folder / f"{name}_tags.txt")
        assert read_caption_text(str(folder / f"{name}_tags.txt"), str(folder)) is None
    assert list(caption_file_utils._refused_captions) == [str(folder / "c_tags.txt")]


def test_a_caption_linked_into_a_system_directory_is_not_read(tmp_path):
    """A folder can hold a system directory (a folder read rooted at ``/``),
    so a link into one stays inside it: it is still not read, and an ordinary
    caption under the same folder still is."""
    if not os.path.isfile("/etc/hosts"):
        pytest.skip("no /etc/hosts on this platform")
    os.symlink("/etc/hosts", tmp_path / "a_tags.txt")
    _write(str(tmp_path / "b_tags.txt"), "dog")

    assert read_caption_text(str(tmp_path / "a_tags.txt"), "/") is None
    assert sniff_caption(str(tmp_path / "a_tags.txt"), "/") is None
    assert read_caption_text(str(tmp_path / "b_tags.txt"), "/") == "dog"


def test_a_caption_in_a_folder_under_a_blocked_prefix_is_read(tmp_path, monkeypatch):
    """A folder inside a blocked prefix, such as a library configured under
    ``/run/media``, is bounded by itself: its captions are read, and a link
    out of it, still under the prefix, is not."""
    blocked = tmp_path / "run"
    folder = blocked / "media" / "library"
    folder.mkdir(parents=True)
    monkeypatch.setattr(
        reference_folder_validator,
        "_get_blocklist",
        lambda: frozenset({os.path.realpath(blocked)}),
    )
    # macOS keeps tmp_path under /private/var, which the aliases let through.
    monkeypatch.setattr(reference_folder_validator, "_RESOLVED_ALIASES", frozenset())
    _write(str(blocked / "other.txt"), "cat")
    _write(str(folder / "dog_tags.txt"), "dog")
    os.symlink(blocked / "other.txt", folder / "out_tags.txt")

    library = str(folder)
    assert read_caption_text(str(folder / "dog_tags.txt"), library) == "dog"
    assert sniff_caption(str(folder / "dog_tags.txt"), library) == ("tags", "dog")
    assert read_caption_text(str(folder / "out_tags.txt"), library) is None


# ---------------------------------------------------------------------------
# Server-backed scan / export / write-back tests
# ---------------------------------------------------------------------------

# Backfill finders whose tasks open a picture's file. Windows refuses to remove
# or rename a file that another handle has open, so one of them reading the
# picture a test is moving fails the move with WinError 32.
_PICTURE_READING_FINDERS = (
    TaskType.QUALITY,
    TaskType.COMFYUI_EXTRACTION,
    TaskType.TEXT_SCORE,
    TaskType.THUMBNAIL_GENERATION,
    TaskType.ORIENTATION,
    TaskType.LIKENESS_PARAMETERS,
)


@pytest.fixture(scope="module")
def server():
    with tempfile.TemporaryDirectory() as temp_dir:
        config_path = os.path.join(temp_dir, "server-config.json")
        # Most tests here log in, which is over the 120 a minute one address
        # gets when a fast machine runs the whole file.
        with open(config_path, "w", encoding="utf-8") as fh:
            json.dump({"port": 8000, "disable_rate_limit": True}, fh)
        with Server(config_path) as srv:
            # ``_make_folder``'s stamp keeps the planner's scan away only until a
            # PATCH to a new path clears ``last_scanned``. Its scan then runs
            # beside ``_run_scan`` and can apply a stale read of a sidecar between
            # a tag edit and that edit's write-back.
            srv.vault._planner_work_finders.pop(TaskType.REFERENCE_FOLDER_SCAN)
            srv.vault._work_planner.detach_finders((TaskType.REFERENCE_FOLDER_SCAN,))
            for task_type in _PICTURE_READING_FINDERS:
                srv.vault._planner_work_finders.pop(task_type)
            srv.vault._work_planner.detach_finders(_PICTURE_READING_FINDERS)
            yield srv


@pytest.fixture(autouse=True)
def clean_folders(server):
    """Wipe reference folders / pictures / tags before each test."""

    def _wipe(session: Session):
        session.exec(delete(Tag))
        session.exec(delete(Picture))
        session.exec(delete(ReferenceFolder))
        session.commit()

    server.vault.db.run_task(_wipe)
    yield


def _make_folder(server, folder_dir, **kwargs):
    """Register a reference folder that the background scanner will leave alone.

    A folder with ``last_scanned`` NULL is due for a scan at once, so the
    module server's planner can import its files before ``_run_scan`` does,
    which then reports ``new_count == 0``. Stamping it puts the folder outside
    ``ReferenceFolderScanFinder``'s rescan interval from the moment it exists;
    see ``tests/test_reference_folder_moves.py::_make_folder``.
    """
    os.makedirs(folder_dir, exist_ok=True)

    def _insert(session: Session):
        folder = ReferenceFolder(
            folder=folder_dir,
            label="refs",
            status="active",
            last_scanned=time.time(),
            **kwargs,
        )
        session.add(folder)
        session.commit()
        session.refresh(folder)
        return folder.id

    return server.vault.db.run_task(_insert)


def _make_image(folder_dir, file_name, color=(10, 20, 30)):
    path = os.path.join(folder_dir, file_name)
    Image.new("RGB", (8, 8), color=color).save(path, format="PNG")
    # Past the scan's settle window, so the scan indexes it.
    old = time.time() - 600
    os.utime(path, (old, old))
    return path


def _index_picture(server, folder_id, file_path, *, tags=None, description=None):
    pixel_sha = ImageUtils.calculate_hash_from_file_path(file_path)

    def _insert(session: Session):
        pic = Picture(
            file_path=file_path,
            reference_folder_id=folder_id,
            pixel_sha=pixel_sha,
            format="PNG",
            width=8,
            height=8,
            original_file_name=os.path.basename(file_path),
            description=description,
        )
        session.add(pic)
        session.commit()
        session.refresh(pic)
        for tag in tags or []:
            session.add(Tag(picture_id=pic.id, tag=tag))
        session.commit()
        return pic.id

    return server.vault.db.run_task(_insert)


def _run_scan(server, folder_id, folder_dir):
    from pixlstash.tasks.reference_folder_scan_task import ReferenceFolderScanTask

    task = ReferenceFolderScanTask(
        database=server.vault.db,
        folder_id=folder_id,
        folder_path=folder_dir,
        resolved_path=folder_dir,
        path_mapper=server.path_mapper,
    )
    return task._run_task()


def _picture_tags(server, pic_id):
    rows = server.vault.db.run_task(
        lambda s: s.exec(select(Tag).where(Tag.picture_id == pic_id)).all()
    )
    return sorted(t.tag for t in rows if not t.tag.startswith("__"))


def _tag_sources(server, pic_id):
    rows = server.vault.db.run_task(
        lambda s: s.exec(select(Tag).where(Tag.picture_id == pic_id)).all()
    )
    return {t.tag: t.source for t in rows}


def _picture(server, pic_id):
    return server.vault.db.run_task(lambda s: s.get(Picture, pic_id))


def _announced_descriptions(server, monkeypatch):
    """The picture ids of each descriptions_changed event sent from now on.

    The grid's rail and an open lightbox re-read a picture's description on
    that event.
    """
    announced: list = []
    real_notify = server.vault.notify

    def _capture(event_type, data=None):
        if event_type == EventType.CHANGED_DESCRIPTIONS:
            announced.append(data["picture_ids"])
        return real_notify(event_type, data)

    monkeypatch.setattr(server.vault, "notify", _capture)
    return announced


def _set_picture_sidecars(server, pic_id, *, tags_file=None, description_file=None):
    def _update(session: Session):
        pic = session.get(Picture, pic_id)
        if tags_file is not None:
            pic.tags_file = tags_file
            pic.tags_file_mtime = os.stat(tags_file).st_mtime
        if description_file is not None:
            pic.description_file = description_file
            pic.description_file_mtime = os.stat(description_file).st_mtime
        session.add(pic)
        session.commit()

    server.vault.db.run_task(_update)


def _read(path):
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


def _lock_picture(server, pic_id):
    def _lock(session: Session):
        picture_set = PictureSet(name="frozen", locked=True)
        session.add(picture_set)
        session.commit()
        session.refresh(picture_set)
        session.add(PictureSetMember(set_id=picture_set.id, picture_id=pic_id))
        session.commit()

    server.vault.db.run_task(_lock)


def _login_client(server):
    client = TestClient(server.api)
    resp = client.post(
        "/login", json={"username": "testuser", "password": "testpassword"}
    )
    assert resp.status_code == 200
    return client


def _make_read_token(client, *, resource_type=None, resource_id=None):
    payload = {"description": "read-only", "scope": "READ"}
    if resource_type is not None:
        payload["resource_type"] = resource_type
        payload["resource_id"] = resource_id
    resp = client.post(
        "/users/me/token",
        json=payload,
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["token"]


def _tag_task_reading(server, pic_id):
    """A tag task that has read *pic_id* and has not written yet."""
    return TagTask(
        database=server.vault.db,
        tagging_workflow=None,
        pictures=[SimpleNamespace(id=pic_id)],
    )


def _late_tag_write(server, task, pic_id):
    """Land *task*'s tag write now; answers the ids it wrote."""
    return server.vault.db.run_task(
        task._add_tags_unless_reset,
        [{"pic_id": pic_id, "tags": ["stale-model-tag"]}],
    )


def test_scan_sidecar_sync_drops_a_tag_task_that_read_the_old_tags(server, tmp_path):
    """#1361: a sidecar replacing an existing picture's tags is a reset, so a
    task that read the picture before it must not add its tags beside them."""
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    img = _make_image(folder_dir, "cat.png")
    pic_id = _index_picture(server, folder_id, img, tags=["old"])
    task = _tag_task_reading(server, pic_id)
    _write(os.path.splitext(img)[0] + "_tags.txt", "sidecar tag")

    _run_scan(server, folder_id, folder_dir)

    assert _picture_tags(server, pic_id) == ["sidecar tag"]
    assert _late_tag_write(server, task, pic_id) == []
    assert _picture_tags(server, pic_id) == ["sidecar tag"]


def test_metadata_import_drops_a_tag_task_that_read_the_old_tags(server, tmp_path):
    """#1361, through the metadata import route."""
    client = _login_client(server)
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    img = _make_image(folder_dir, "cat.png")
    pic_id = _index_picture(server, folder_id, img, tags=["old"])
    task = _tag_task_reading(server, pic_id)
    _write(os.path.splitext(img)[0] + "_tags.txt", "sidecar tag")

    resp = client.post(
        f"/reference-folders/{folder_id}/metadata/import",
        json={"scope_path": folder_dir, "types": ["tags"]},
    )

    assert resp.status_code == 200, resp.text
    assert _picture_tags(server, pic_id) == ["sidecar tag"]
    assert _late_tag_write(server, task, pic_id) == []
    assert _picture_tags(server, pic_id) == ["sidecar tag"]


@pytest.mark.parametrize("how", ["scan", "metadata import"])
def test_reset_tags_keeps_the_tags_a_caption_file_gave(server, tmp_path, how):
    """#3910: a caption file's tag is a person's. PixlStash writes the picture's
    tags to the same file, so one read back from it keeps the source it had: the
    tagger's, or unknown for a tag from before sources were recorded."""
    client = _login_client(server)
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    img = _make_image(folder_dir, "cat.png")
    pic_id = _index_picture(server, folder_id, img, tags=["dropped"])

    def _tagger_writes(session: Session):
        session.add(Tag(picture_id=pic_id, tag="tagger tag", source="model"))
        session.add(Tag(picture_id=pic_id, tag="older tag", source=None))
        session.commit()

    server.vault.db.run_task(_tagger_writes)
    _write(os.path.splitext(img)[0] + "_tags.txt", "tagger tag, older tag, file tag")

    if how == "scan":
        _run_scan(server, folder_id, folder_dir)
    else:
        resp = client.post(
            f"/reference-folders/{folder_id}/metadata/import",
            json={"scope_path": folder_dir, "types": ["tags"]},
        )
        assert resp.status_code == 200, resp.text
    assert _tag_sources(server, pic_id) == {
        "tagger tag": "model",
        "older tag": None,
        "file tag": "human",
    }

    resp = client.post("/pictures/reset_tags", json={"picture_ids": [pic_id]})
    assert resp.status_code == 200, resp.text
    assert _picture_tags(server, pic_id) == ["file tag"]


def test_scan_reads_separate_tags_and_description_sidecars(server, tmp_path):
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    img = _make_image(folder_dir, "cat.png")
    _write(os.path.splitext(img)[0] + "_tags.txt", "cat, black cat, whiskers")
    _write(
        os.path.splitext(img)[0] + "_description.txt",
        "A black cat sitting on a windowsill.",
    )

    result = _run_scan(server, folder_id, folder_dir)
    assert result["new_count"] == 1

    pic_id = server.vault.db.run_task(
        lambda s: s.exec(
            select(Picture.id).where(Picture.reference_folder_id == folder_id)
        ).first()
    )
    assert _tag_sources(server, pic_id) == {
        "black cat": "human",
        "cat": "human",
        "whiskers": "human",
    }
    pic = _picture(server, pic_id)
    assert pic.description == "A black cat sitting on a windowsill."
    assert pic.tags_file.endswith("_tags.txt")
    assert pic.description_file.endswith("_description.txt")


def test_scan_does_not_read_a_sidecar_linked_out_of_its_folder(server, tmp_path):
    """A new picture's sidecar that is a link to a file outside the folder is
    not read into its tags or description; a link inside the folder still is."""
    secret = str(tmp_path / "secret.txt")
    _write(secret, "test-hunter2, key")
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(
        server,
        folder_dir,
        tags_suffix="_tags.txt",
        description_suffix="_description.txt",
    )
    img = _make_image(folder_dir, "cat.png")
    stem = os.path.splitext(img)[0]
    os.symlink(secret, stem + "_description.txt")
    os.makedirs(os.path.join(folder_dir, "captions"))
    shared = os.path.join(folder_dir, "captions", "cat.txt")
    _write(shared, "cat, whiskers")
    os.symlink(shared, stem + "_tags.txt")

    _run_scan(server, folder_id, folder_dir)

    pic_id = server.vault.db.run_task(
        lambda s: s.exec(select(Picture.id).where(Picture.file_path == img)).first()
    )
    pic = _picture(server, pic_id)
    assert (pic.description, pic.description_file) == (None, None)
    assert _picture_tags(server, pic_id) == ["cat", "whiskers"]
    assert pic.tags_file == stem + "_tags.txt"


def test_scan_does_not_reread_a_sidecar_linked_out_of_its_folder(server, tmp_path):
    """A recorded sidecar replaced by a link to a file outside the folder is
    not read in by the next scan; one rewritten in place still is."""
    secret = str(tmp_path / "secret.txt")
    _write(secret, "test-hunter2, key")
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    linked = _make_image(folder_dir, "cat.png")
    edited = _make_image(folder_dir, "dog.png")
    linked_id = _index_picture(server, folder_id, linked, tags=["cat"])
    edited_id = _index_picture(server, folder_id, edited, tags=["dog"])
    linked_tags = os.path.splitext(linked)[0] + "_tags.txt"
    edited_tags = os.path.splitext(edited)[0] + "_tags.txt"
    then = time.time() - 100
    for path, content in ((linked_tags, "cat"), (edited_tags, "dog")):
        _write(path, content)
        os.utime(path, (then, then))
    _set_picture_sidecars(server, linked_id, tags_file=linked_tags)
    _set_picture_sidecars(server, edited_id, tags_file=edited_tags)
    os.remove(linked_tags)
    os.symlink(secret, linked_tags)
    _write(edited_tags, "dog, puppy")

    _run_scan(server, folder_id, folder_dir)

    assert _picture_tags(server, linked_id) == ["cat"]
    assert _picture_tags(server, edited_id) == ["dog", "puppy"]


def test_metadata_import_does_not_read_a_sidecar_linked_out_of_its_folder(
    server, tmp_path
):
    """The metadata import does not read a sidecar that is a link to a file
    outside the folder; a sidecar in the folder still is read."""
    client = _login_client(server)
    secret = str(tmp_path / "secret.txt")
    _write(secret, "test-hunter2, key")
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    linked = _make_image(folder_dir, "cat.png")
    genuine = _make_image(folder_dir, "dog.png")
    linked_id = _index_picture(server, folder_id, linked, tags=["old"])
    genuine_id = _index_picture(server, folder_id, genuine, tags=["old"])
    os.symlink(secret, os.path.splitext(linked)[0] + "_tags.txt")
    os.symlink(secret, os.path.splitext(linked)[0] + "_description.txt")
    _write(os.path.splitext(genuine)[0] + "_tags.txt", "dog")
    _write(os.path.splitext(genuine)[0] + "_description.txt", "A dog.")

    resp = client.post(
        f"/reference-folders/{folder_id}/metadata/import",
        json={"scope_path": folder_dir, "types": ["tags", "descriptions"]},
    )

    assert resp.status_code == 200, resp.text
    assert _picture_tags(server, linked_id) == ["old"]
    assert _picture(server, linked_id).description is None
    assert _picture_tags(server, genuine_id) == ["dog"]
    assert _picture(server, genuine_id).description == "A dog."


def test_scan_exports_missing_sidecars_when_sync_enabled(server, tmp_path):
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir, sync_tags=True, sync_descriptions=True)
    img = _make_image(folder_dir, "dog.png")
    pic_id = _index_picture(
        server,
        folder_id,
        img,
        tags=["dog", "puppy"],
        description="A happy puppy.",
    )

    _run_scan(server, folder_id, folder_dir)

    tags_path = os.path.splitext(img)[0] + "_tags.txt"
    desc_path = os.path.splitext(img)[0] + "_description.txt"
    assert os.path.isfile(tags_path), "tags sidecar should be exported"
    assert os.path.isfile(desc_path), "description sidecar should be exported"
    assert _read(tags_path) == "dog, puppy"
    assert _read(desc_path) == "A happy puppy."

    pic = _picture(server, pic_id)
    assert pic.tags_file == tags_path
    assert pic.description_file == desc_path


def test_scan_does_not_create_empty_sidecars(server, tmp_path):
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir, sync_tags=True, sync_descriptions=True)
    img = _make_image(folder_dir, "blank.png")
    _index_picture(server, folder_id, img, tags=[], description=None)

    _run_scan(server, folder_id, folder_dir)

    assert not os.path.isfile(os.path.splitext(img)[0] + "_tags.txt")
    assert not os.path.isfile(os.path.splitext(img)[0] + "_description.txt")


def test_write_back_updates_tags_sidecar_only(server, tmp_path):
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir, sync_tags=True, sync_descriptions=True)
    img = _make_image(folder_dir, "bird.png")
    pic_id = _index_picture(
        server, folder_id, img, tags=["bird", "blue"], description="A blue bird."
    )

    # First write-back creates both sidecars.
    sync_picture_sidecar(server, pic_id)
    tags_path = os.path.splitext(img)[0] + "_tags.txt"
    desc_path = os.path.splitext(img)[0] + "_description.txt"
    assert _read(tags_path) == "bird, blue"
    assert _read(desc_path) == "A blue bird."
    desc_mtime = os.stat(desc_path).st_mtime

    # Change only the tags, then write-back again.
    def _retag(session: Session):
        session.exec(delete(Tag).where(Tag.picture_id == pic_id))
        session.add(Tag(picture_id=pic_id, tag="bird"))
        session.commit()

    server.vault.db.run_task(_retag)
    sync_picture_sidecar(server, pic_id)

    assert _read(tags_path) == "bird"
    assert _read(desc_path) == "A blue bird."  # untouched
    assert os.stat(desc_path).st_mtime == desc_mtime


def test_a_tag_edit_keeps_the_accents_of_a_cp1252_tags_file(server, tmp_path):
    """A tags file another tool saved in Windows-1252 keeps its accented
    characters through a scan and a tag edit; only the encoding changes."""
    client = _login_client(server)
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir, sync_tags=True)
    img = _make_image(folder_dir, "cake.png")
    tags_path = os.path.splitext(img)[0] + "_tags.txt"
    with open(tags_path, "wb") as fh:
        fh.write("café, crème brûlée, dog".encode("cp1252"))
    _run_scan(server, folder_id, folder_dir)
    pic_id = server.vault.db.run_task(
        lambda s: s.exec(
            select(Picture.id).where(Picture.reference_folder_id == folder_id)
        ).first()
    )

    resp = client.post(f"/pictures/{pic_id}/tags", json={"tag": "cat"})
    assert resp.status_code == 200, resp.text

    with open(tags_path, "rb") as fh:
        assert fh.read() == "café, crème brûlée, dog, cat".encode("utf-8")


def _misread(server, tmp_path, *, tags=None, description=None, sync=True):
    """A picture with Windows-1252 sidecars an older build read as UTF-8.

    *tags* and *description* are ``(in the file, in the library)`` pairs.
    """
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir, sync_tags=sync, sync_descriptions=sync)
    img = _make_image(folder_dir, "cake.png")
    pic_id = _index_picture(
        server,
        folder_id,
        img,
        tags=_split(tags[1]) if tags else [],
        description=description[1] if description else None,
    )
    paths = {}
    for kind, pair in (("tags", tags), ("description", description)):
        if pair:
            paths[kind] = Path(os.path.splitext(img)[0] + f"_{kind}.txt")
            paths[kind].write_bytes(pair[0].encode("cp1252"))
            os.utime(paths[kind], (1_700_000_000, 1_700_000_000))
    _set_picture_sidecars(
        server,
        pic_id,
        tags_file=str(paths["tags"]) if tags else None,
        description_file=str(paths["description"]) if description else None,
    )
    return SimpleNamespace(
        pic_id=pic_id,
        scan=lambda: _run_scan(server, folder_id, folder_dir),
        **paths,
    )


@pytest.mark.parametrize("sync", [True, False])
def test_scan_restores_captions_an_older_build_misread(server, tmp_path, sync):
    """The characters come back, and a file nobody edited is not touched."""
    cake = _misread(
        server,
        tmp_path,
        tags=("Café, dog", "caf\ufffd, dog"),
        description=("Crème brûlée.\r\nThé", "Cr\ufffdme br\ufffdl\ufffde.\nTh\ufffd"),
        sync=sync,
    )
    result = cake.scan()
    assert result["caption_updated_picture_ids"] == [cake.pic_id]
    # What the rail and an open lightbox re-read the description on.
    assert result["description_updated_picture_ids"] == [cake.pic_id]
    assert _picture_tags(server, cake.pic_id) == ["café", "dog"]
    assert _picture(server, cake.pic_id).description == "Crème brûlée.\nThé"
    assert cake.tags.read_bytes() == "Café, dog".encode("cp1252")
    assert cake.description.read_bytes() == "Crème brûlée.\r\nThé".encode("cp1252")
    assert cake.scan()["caption_updated_picture_ids"] == []


def test_restored_captions_keep_edits_and_reach_their_files(server, tmp_path):
    """Edits made while the captions were damaged stay and are written out."""
    cake = _misread(
        server,
        tmp_path,
        tags=("café, crème, dog", "caf\ufffd, cr\ufffdme, cat"),
        description=("Un café noir", "Un caf\ufffd, tout noir"),
    )
    cake.scan()
    assert _picture_tags(server, cake.pic_id) == ["café", "cat", "crème"]
    assert sorted(_split(cake.tags.read_text("utf-8"))) == ["café", "cat", "crème"]
    assert _picture(server, cake.pic_id).description == "Un café, tout noir"
    assert cake.description.read_text("utf-8") == "Un café, tout noir"
    # The scan knows its own write: nothing is left to read in.
    assert cake.scan()["caption_updated_picture_ids"] == []


def test_restored_tags_of_an_unsynced_folder_do_not_reach_the_file(server, tmp_path):
    cake = _misread(server, tmp_path, tags=("café, dog", "caf\ufffd, cat"), sync=False)
    cake.scan()
    assert _picture_tags(server, cake.pic_id) == ["café", "cat"]
    assert cake.tags.read_bytes() == "café, dog".encode("cp1252")


def test_an_edit_committed_while_a_scan_restores_captions_is_kept(
    server, tmp_path, monkeypatch
):
    """A caption changed after the scan read it is left for the next scan."""
    cake = _misread(
        server,
        tmp_path,
        tags=("café", "caf\ufffd"),
        description=("Thé", "Th\ufffd"),
        sync=False,
    )

    def edit_after(restore, edit):
        def wrapper(*args):
            result = restore(*args)
            server.vault.db.run_task(edit)
            return result

        return wrapper

    def add_tag(session: Session):
        session.add(Tag(picture_id=cake.pic_id, tag="cat"))
        session.commit()

    def describe(session: Session):
        session.get(Picture, cake.pic_id).description = "Th\ufffd vert"
        session.commit()

    for name, edit in (
        ("restore_misread_tags", add_tag),
        ("restore_misread_description", describe),
    ):
        with monkeypatch.context() as patch:
            patch.setattr(
                reference_folder_scan_task,
                name,
                edit_after(getattr(caption_file_utils, name), edit),
            )
            assert cake.scan()["caption_updated_picture_ids"] == []

    cake.scan()
    assert _picture_tags(server, cake.pic_id) == ["café", "cat"]
    assert _picture(server, cake.pic_id).description == "Thé vert"


def test_a_locked_picture_keeps_its_misread_captions(server, tmp_path):
    cake = _misread(
        server,
        tmp_path,
        tags=("café, dog", "caf\ufffd, cat"),
        description=("Thé", "Th\ufffd noir"),
    )
    _lock_picture(server, cake.pic_id)
    cake.scan()
    assert _picture_tags(server, cake.pic_id) == ["caf\ufffd", "cat"]
    assert _picture(server, cake.pic_id).description == "Th\ufffd noir"
    assert cake.tags.read_bytes() == "café, dog".encode("cp1252")


@pytest.mark.parametrize(
    ("raw", "tags", "expected"),
    [
        pytest.param(
            "thé, thè".encode("cp1252"),
            ["th\ufffd"],
            (["thé", "thè"], False),
            id="two tags the old read made one",
        ),
        pytest.param(
            "thé".encode("cp1252"),
            ["th\ufffd", "Thé"],
            (["Thé"], True),
            id="the right tag was typed in since",
        ),
        pytest.param(
            b"\xef\xbb\xbfth\xe9, \x81",
            ["th\ufffd"],
            (["thé"], True),
            id="a byte order mark, and a byte Windows-1252 lacks",
        ),
        pytest.param(
            b"caf\xc3\xa9, \xf6l",
            ["café", "\ufffdl"],
            (["café", "öl"], False),
            id="a tag in UTF-8 in the same file",
        ),
        pytest.param(
            b"caf\xe9, \xa0, cat",
            ["caf\ufffd", "\ufffd", "cat"],
            (["cat", "café"], False),
            id="a no-break space is no tag",
        ),
        pytest.param(
            "th\ufffd".encode(), ["th\ufffd"], None, id="the file holds U+FFFD itself"
        ),
        pytest.param(
            "dog, é".encode("cp1252"),
            ["th\ufffd", "dog"],
            None,
            id="not a tag of the file",
        ),
    ],
)
def test_restore_misread_tags(tmp_path, raw, tags, expected):
    path = tmp_path / "cat_tags.txt"
    path.write_bytes(raw)
    assert (
        caption_file_utils.restore_misread_tags(tags, str(path), str(tmp_path))
        == expected
    )


def test_restore_misread_description_keeps_a_character_read_right(tmp_path):
    """UTF-8 and Windows-1252 in one word: only the damaged byte is changed."""
    path = tmp_path / "cat_description.txt"
    path.write_bytes("a 😀".encode() + b"\xe9t\xe9")
    assert caption_file_utils.restore_misread_description(
        "a 😀\ufffdt\ufffd", str(path), str(tmp_path)
    ) == ("a 😀été", False)


def test_restore_misread_description_leaves_a_word_it_cannot_tell(tmp_path):
    path = tmp_path / "cat_description.txt"
    path.write_bytes("thé ou thè, café".encode("cp1252"))

    def restore(text):
        return caption_file_utils.restore_misread_description(
            text, str(path), str(tmp_path)
        )

    assert restore("th\ufffd ou th\ufffd, caf\ufffd") == ("thé ou thè, café", False)
    assert restore("caf\ufffd, th\ufffd") == ("café, th\ufffd", True)
    assert restore("th\ufffd") is None


def _changed_outside(server, folder_id, folder_dir, tags, description):
    """A picture whose sidecars were read in and then edited outside PixlStash.

    *tags* and *description* are ``(read in, edited to)`` pairs, ``None`` for
    no file of that kind.
    """
    img = _make_image(folder_dir, "cat.png")
    pic_id = _index_picture(
        server,
        folder_id,
        img,
        tags=_split(tags[0]) if tags else [],
        description=description[0] if description else None,
    )
    paths = {}
    # Distinct mtimes: two writes inside one clock tick can share one.
    now = time.time()
    for kind, pair in (("tags", tags), ("description", description)):
        if pair is None:
            continue
        paths[kind] = os.path.splitext(img)[0] + f"_{kind}.txt"
        _write(paths[kind], pair[0])
        os.utime(paths[kind], (now - 100, now - 100))
    _set_picture_sidecars(
        server,
        pic_id,
        tags_file=paths.get("tags"),
        description_file=paths.get("description"),
    )
    for kind, pair in (("tags", tags), ("description", description)):
        if pair is None:
            continue
        _write(paths[kind], pair[1])
        os.utime(paths[kind], (now - 50, now - 50))
    return pic_id, paths


def _split(text):
    return sorted(text.split(", ")) if text else []


def test_a_tag_edit_keeps_a_tags_file_changed_outside_pixlstash(server, tmp_path):
    """A tag edit over a tags file edited outside since it was read in keeps both.

    The file is read in and the added tag applied over it; the description
    file, which the edit did not touch, is left for the scan.
    """
    client = _login_client(server)
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir, sync_tags=True, sync_descriptions=True)
    pic_id, paths = _changed_outside(
        server, folder_id, folder_dir, ("cat", "cat, black"), ("A cat.", "A black cat.")
    )

    resp = client.post(f"/pictures/{pic_id}/tags", json={"tag": "tabby"})
    assert resp.status_code == 200, resp.text
    assert sorted(t["tag"] for t in resp.json()["tags"]) == ["black", "cat", "tabby"]

    assert _split(_read(paths["tags"])) == ["black", "cat", "tabby"]
    assert _tag_sources(server, pic_id)["black"] == "human"
    assert _read(paths["description"]) == "A black cat."
    _run_scan(server, folder_id, folder_dir)
    assert _picture_tags(server, pic_id) == ["black", "cat", "tabby"]
    assert _picture(server, pic_id).description == "A black cat."


def test_an_edit_that_leaves_the_tags_leaves_a_changed_tags_file_for_the_scan(
    server, tmp_path
):
    """Only a tag edit reads a changed tags file in; a tag removed outside stays removed."""
    client = _login_client(server)
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir, sync_tags=True, sync_descriptions=True)
    pic_id, paths = _changed_outside(
        server, folder_id, folder_dir, ("cat, black", "cat"), None
    )

    resp = client.patch(f"/pictures/{pic_id}", json={"description": "A cat."})
    assert resp.status_code == 200, resp.text

    assert _read(paths["tags"]) == "cat"
    _run_scan(server, folder_id, folder_dir)
    assert _picture_tags(server, pic_id) == ["cat"]


def test_a_tag_removed_in_pixlstash_stays_removed_over_a_changed_tags_file(
    server, tmp_path
):
    """Removing a tag the changed file still lists removes it from both."""
    client = _login_client(server)
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir, sync_tags=True)
    pic_id, paths = _changed_outside(
        server, folder_id, folder_dir, ("cat", "cat, black"), None
    )
    tag_id = next(
        t["id"]
        for t in client.get(f"/pictures/{pic_id}/tags").json()["tags"]
        if t["tag"] == "cat"
    )

    resp = client.delete(f"/pictures/{pic_id}/tags/{tag_id}")
    assert resp.status_code == 200, resp.text
    assert [t["tag"] for t in resp.json()["tags"]] == ["black"]

    assert _read(paths["tags"]) == "black"
    _run_scan(server, folder_id, folder_dir)
    assert _picture_tags(server, pic_id) == ["black"]


def test_a_tag_removed_outside_stays_removed_over_a_tag_edit(server, tmp_path, caplog):
    """A tag the changed file dropped is not written back by a tag added in PixlStash."""
    client = _login_client(server)
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir, sync_tags=True)
    pic_id, paths = _changed_outside(
        server, folder_id, folder_dir, ("cat, black", "cat"), None
    )

    with caplog.at_level(logging.INFO, logger="pixlstash.utils.service.caption_utils"):
        resp = client.post(f"/pictures/{pic_id}/tags", json={"tag": "tabby"})
    assert resp.status_code == 200, resp.text
    assert (
        f"Picture {pic_id}: read in tags file {paths['tags']} changed outside "
        "PixlStash: added [], removed ['black']"
    ) in caplog.messages
    assert sorted(t["tag"] for t in resp.json()["tags"]) == ["cat", "tabby"]

    assert _split(_read(paths["tags"])) == ["cat", "tabby"]
    _run_scan(server, folder_id, folder_dir)
    assert _picture_tags(server, pic_id) == ["cat", "tabby"]


def test_a_tag_list_saved_over_a_changed_tags_file_applies_only_its_change(
    server, tmp_path
):
    """PATCH replaces the picture's old tags with its new ones in the file read in."""
    client = _login_client(server)
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir, sync_tags=True)
    pic_id, paths = _changed_outside(
        server, folder_id, folder_dir, ("cat", "cat, black"), None
    )

    resp = client.patch(f"/pictures/{pic_id}", json={"tags": ["tabby"]})
    assert resp.status_code == 200, resp.text

    assert _split(_read(paths["tags"])) == ["black", "tabby"]
    _run_scan(server, folder_id, folder_dir)
    assert _picture_tags(server, pic_id) == ["black", "tabby"]


def test_a_tags_file_changed_a_second_after_a_write_back_is_read_in(server, tmp_path):
    """An outside edit within a second of PixlStash's own write is kept."""
    client = _login_client(server)
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir, sync_tags=True)
    img = _make_image(folder_dir, "cat.png")
    pic_id = _index_picture(server, folder_id, img, tags=["cat"])
    resp = client.post(f"/pictures/{pic_id}/tags", json={"tag": "black"})
    assert resp.status_code == 200, resp.text
    tags_path = os.path.splitext(img)[0] + "_tags.txt"
    assert _read(tags_path) == "cat, black"
    written = _picture(server, pic_id).tags_file_mtime
    _write(tags_path, "cat, black, dog")
    os.utime(tags_path, (written + 1, written + 1))

    resp = client.post(f"/pictures/{pic_id}/tags", json={"tag": "tabby"})
    assert resp.status_code == 200, resp.text
    assert sorted(t["tag"] for t in resp.json()["tags"]) == [
        "black",
        "cat",
        "dog",
        "tabby",
    ]

    assert _split(_read(tags_path)) == ["black", "cat", "dog", "tabby"]
    _run_scan(server, folder_id, folder_dir)
    assert _picture_tags(server, pic_id) == ["black", "cat", "dog", "tabby"]


def test_a_tag_with_capitals_removed_in_pixlstash_stays_removed_over_a_changed_tags_file(
    server, tmp_path
):
    """Tags compare as the file's are read, so ``Tabby`` is the file's ``tabby``.

    A tag nobody edited keeps the spelling it was added with.
    """
    client = _login_client(server)
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir, sync_tags=True)
    img = _make_image(folder_dir, "cat.png")
    pic_id = _index_picture(server, folder_id, img, tags=["long_hair"])
    resp = client.post(f"/pictures/{pic_id}/tags", json={"tag": "Tabby"})
    assert resp.status_code == 200, resp.text
    tag_id = next(t["id"] for t in resp.json()["tags"] if t["tag"] == "Tabby")
    tags_path = os.path.splitext(img)[0] + "_tags.txt"
    assert _read(tags_path) == "long_hair, Tabby"
    written = _picture(server, pic_id).tags_file_mtime
    _write(tags_path, "long_hair, Tabby, dog")
    os.utime(tags_path, (written + 50, written + 50))

    resp = client.delete(f"/pictures/{pic_id}/tags/{tag_id}")
    assert resp.status_code == 200, resp.text
    assert sorted(t["tag"] for t in resp.json()["tags"]) == ["dog", "long_hair"]

    assert _split(_read(tags_path)) == ["dog", "long_hair"]
    _run_scan(server, folder_id, folder_dir)
    assert _picture_tags(server, pic_id) == ["dog", "long_hair"]


def test_a_locked_picture_keeps_its_tags_when_its_tags_file_changed_outside(
    server, tmp_path
):
    """A locked picture's tags are frozen: an edit that reaches the write-back adds none."""
    client = _login_client(server)
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir, sync_tags=True)
    pic_id, paths = _changed_outside(
        server, folder_id, folder_dir, ("cat", "cat, black"), None
    )
    _lock_picture(server, pic_id)

    # The tag is already there, so the route changes nothing and does not refuse.
    resp = client.post(f"/pictures/{pic_id}/tags", json={"tag": "cat"})
    assert resp.status_code == 200, resp.text

    assert _picture_tags(server, pic_id) == ["cat"]
    assert _read(paths["tags"]) == "cat, black"


def test_a_description_edit_reads_in_a_description_file_changed_outside(
    server, tmp_path, caplog, monkeypatch
):
    """A description edit over a file edited outside is refused once, with the file read in.

    Saving again replaces the file, and the next scan keeps that text. The
    read-in and the save each announce a description change: the grid's rail
    re-reads a picture's description only on that event.
    """
    client = _login_client(server)
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir, sync_descriptions=True)
    pic_id, paths = _changed_outside(
        server, folder_id, folder_dir, None, ("A cat.", "A black cat.")
    )
    announced = _announced_descriptions(server, monkeypatch)

    with caplog.at_level(logging.INFO, logger="pixlstash.utils.service.caption_utils"):
        resp = client.patch(f"/pictures/{pic_id}", json={"description": "A tabby."})
    assert resp.status_code == 409, resp.text
    assert announced == [[pic_id]]
    assert _picture(server, pic_id).description == "A black cat."
    assert (
        f"Picture {pic_id}: read in description file {paths['description']} "
        "changed outside PixlStash: 12 characters"
    ) in caplog.messages
    # The owner's text stays out of the INFO log.
    assert not [m for m in caplog.messages if "black cat" in m]
    assert _read(paths["description"]) == "A black cat."

    resp = client.patch(f"/pictures/{pic_id}", json={"description": "A tabby."})
    assert resp.status_code == 200, resp.text
    assert announced == [[pic_id], [pic_id]]
    assert _read(paths["description"]) == "A tabby."
    _run_scan(server, folder_id, folder_dir)
    assert _picture(server, pic_id).description == "A tabby."


def test_an_edit_does_not_read_in_a_sidecar_swapped_for_a_link_out_of_its_folder(
    server, tmp_path
):
    """A recorded tags or description file replaced by a link to a file
    outside the folder is not read in by an edit: the edit is kept and the
    file is not written through. An ordinary changed file still is read in
    (`test_a_tag_edit_keeps_a_tags_file_changed_outside_pixlstash`,
    `test_a_description_edit_reads_in_a_description_file_changed_outside`)."""
    client = _login_client(server)
    secret = str(tmp_path / "secret.txt")
    _write(secret, "test-hunter2, key")
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir, sync_tags=True, sync_descriptions=True)
    pic_id, paths = _changed_outside(
        server, folder_id, folder_dir, ("cat", "cat"), ("A cat.", "A cat.")
    )
    for path in paths.values():
        os.remove(path)
        os.symlink(secret, path)

    resp = client.patch(f"/pictures/{pic_id}", json={"description": "A tabby."})
    assert resp.status_code == 200, resp.text
    resp = client.post(f"/pictures/{pic_id}/tags", json={"tag": "tabby"})
    assert resp.status_code == 200, resp.text

    assert _picture(server, pic_id).description == "A tabby."
    assert _picture_tags(server, pic_id) == ["cat", "tabby"]
    assert _read(secret) == "test-hunter2, key"


def test_a_description_edit_reads_in_a_changed_file_in_a_mapped_folder(
    server, tmp_path, monkeypatch
):
    """Under a path map the read-in is bounded by the folder's container path,
    where its pictures are, not by the host path it is saved under."""
    client = _login_client(server)
    host_dir = str(tmp_path / "host" / "refs")
    folder_dir = str(tmp_path / "container" / "refs")
    os.makedirs(folder_dir)
    monkeypatch.setattr(server, "path_mapper", PathMapper({host_dir: folder_dir}))
    folder_id = _make_folder(server, host_dir, sync_descriptions=True)
    pic_id, _ = _changed_outside(
        server, folder_id, folder_dir, None, ("A cat.", "A black cat.")
    )

    resp = client.patch(f"/pictures/{pic_id}", json={"description": "A tabby."})
    assert resp.status_code == 409, resp.text
    assert _picture(server, pic_id).description == "A black cat."


def test_a_description_edit_started_from_an_older_description_is_refused(
    server, tmp_path, caplog
):
    """A captioner wrote a description after the editor opened: the edit is
    refused with the description now stored, and nothing it carries is saved.
    The INFO log names the lengths, never the owner's text."""
    client = _login_client(server)
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    img = _make_image(folder_dir, "cat.png")
    pic_id = _index_picture(
        server, folder_id, img, tags=["cat"], description="A black cat."
    )

    # The database logger names a refused task too.
    with (
        caplog.at_level(logging.INFO, logger="pixlstash.routes.pictures._crud"),
        caplog.at_level(logging.INFO, logger="pixlstash.database"),
    ):
        resp = client.patch(
            f"/pictures/{pic_id}",
            json={
                "description": "A tabby.",
                "base_description": "A cat.",
                "tags": ["tabby"],
            },
        )

    assert resp.status_code == 409, resp.text
    assert (
        f"Picture {pic_id}: refused a description edit started from "
        "6 characters; the description now has 12"
    ) in caplog.messages
    assert not [m for m in caplog.messages if "cat." in m]
    assert resp.json()["detail"] == {
        "code": "description_changed",
        "message": "This description changed after you started editing.",
        "description": "A black cat.",
    }
    assert _picture(server, pic_id).description == "A black cat."
    assert _picture_tags(server, pic_id) == ["cat"]


def test_a_description_written_while_an_edit_is_saved_is_kept(
    server, tmp_path, monkeypatch
):
    """A caption committed after the route first read the picture, and before
    it writes, is compared in the write's own transaction: the edit is refused
    with the caption, and the caption stays."""
    client = _login_client(server)
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    img = _make_image(folder_dir, "cat.png")
    pic_id = _index_picture(server, folder_id, img, tags=["cat"])

    def _caption_lands(srv, picture_id):
        def _write(session: Session):
            session.get(Picture, picture_id).description = "A black cat."
            session.commit()

        srv.vault.db.run_task(_write)
        return False

    monkeypatch.setattr(crud_routes, "read_in_outside_description", _caption_lands)

    resp = client.patch(
        f"/pictures/{pic_id}",
        json={"description": "A tabby.", "base_description": "", "tags": ["tabby"]},
    )

    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"]["code"] == "description_changed"
    assert resp.json()["detail"]["description"] == "A black cat."
    assert _picture(server, pic_id).description == "A black cat."
    assert _picture_tags(server, pic_id) == ["cat"]


def test_an_edit_whose_text_was_saved_while_it_ran_is_no_conflict(
    server, tmp_path, monkeypatch
):
    """The same text saved by another tab after the route first read the
    picture is no conflict: the change the edit asks for is already made."""
    client = _login_client(server)
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    img = _make_image(folder_dir, "cat.png")
    pic_id = _index_picture(server, folder_id, img)

    def _same_text_lands(srv, picture_id):
        def _write(session: Session):
            session.get(Picture, picture_id).description = "A tabby."
            session.commit()

        srv.vault.db.run_task(_write)
        return False

    monkeypatch.setattr(crud_routes, "read_in_outside_description", _same_text_lands)

    resp = client.patch(
        f"/pictures/{pic_id}",
        json={"description": "A tabby.", "base_description": ""},
    )

    assert resp.status_code == 200, resp.text
    assert _picture(server, pic_id).description == "A tabby."


def test_a_description_edit_with_repeated_tags_saves_both_at_once(server, tmp_path):
    """A request that names a tag twice saves the tag once, with its
    description, and an undo takes the whole request back in one step."""
    client = _login_client(server)
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    img = _make_image(folder_dir, "cat.png")
    pic_id = _index_picture(
        server, folder_id, img, tags=["cat"], description="A black cat."
    )

    resp = client.patch(
        f"/pictures/{pic_id}",
        json={
            "description": "A tabby.",
            "base_description": "A black cat.",
            "tags": ["tabby", "striped", "tabby"],
        },
    )

    assert resp.status_code == 200, resp.text
    assert _picture(server, pic_id).description == "A tabby."
    assert _picture_tags(server, pic_id) == ["striped", "tabby"]

    resp = client.post("/operations/undo")

    assert resp.status_code == 200, resp.text
    assert _picture(server, pic_id).description == "A black cat."
    assert _picture_tags(server, pic_id) == ["cat"]


@pytest.mark.parametrize(
    "body",
    [
        {"tags": ["tabby"]},
        {"description": "A tabby."},
        {"description": "A tabby.", "tags": ["tabby"]},
    ],
    ids=["tags", "fields", "fields-and-tags"],
)
def test_a_saved_edit_answers_with_the_whole_picture(server, tmp_path, body):
    """The answer to a saved edit carries the picture as it is now."""
    client = _login_client(server)
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    img = _make_image(folder_dir, "cat.png")
    pic_id = _index_picture(
        server, folder_id, img, tags=["cat"], description="A black cat."
    )

    resp = client.patch(f"/pictures/{pic_id}", json=body)

    assert resp.status_code == 200, resp.text
    picture = resp.json()["picture"]
    assert picture["id"] == pic_id
    assert picture["description"] == body.get("description", "A black cat.")


@pytest.mark.parametrize(
    ("stored", "base"),
    [
        ("A black cat.", "A black cat."),
        (None, ""),
        ("", None),
        ("__description::florence", None),
        (None, "__description::florence"),
    ],
)
def test_a_description_edit_started_from_the_stored_description_is_saved(
    server, tmp_path, stored, base
):
    """A base that matches is saved. NULL, "" and a pending caption are all
    "no description", so an edit started from one saves over another."""
    client = _login_client(server)
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    img = _make_image(folder_dir, "cat.png")
    pic_id = _index_picture(server, folder_id, img, description=stored)

    resp = client.patch(
        f"/pictures/{pic_id}",
        json={"description": "A tabby.", "base_description": base},
    )

    assert resp.status_code == 200, resp.text
    assert _picture(server, pic_id).description == "A tabby."


def _newest_operation(client):
    resp = client.get("/operations", params={"limit": 1})
    assert resp.status_code == 200, resp.text
    return resp.json()


@pytest.mark.parametrize("locked", [False, True], ids=["unlocked", "locked"])
@pytest.mark.parametrize("base", ["A black cat.", ""], ids=["same-base", "older-base"])
def test_a_save_of_the_stored_description_writes_nothing(
    server, tmp_path, monkeypatch, base, locked
):
    """A save that sends the description already stored has nothing to do:
    the change was made already (RFC 9110 §13.1.1). It answers 200, even from
    an older base and on a locked picture, and records, announces and writes
    nothing."""
    client = _login_client(server)
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir, sync_descriptions=True)
    img = _make_image(folder_dir, "cat.png")
    pic_id = _index_picture(server, folder_id, img, description="A black cat.")
    description_file = os.path.splitext(img)[0] + "_description.txt"
    _write(description_file, "A black cat.")
    _set_picture_sidecars(server, pic_id, description_file=description_file)
    if locked:
        _lock_picture(server, pic_id)
    file_mtime = os.stat(description_file).st_mtime_ns
    newest = _newest_operation(client)
    announced = _announced_descriptions(server, monkeypatch)

    resp = client.patch(
        f"/pictures/{pic_id}",
        json={"description": "A black cat.", "base_description": base},
    )

    assert resp.status_code == 200, resp.text
    assert _picture(server, pic_id).description == "A black cat."
    assert announced == []
    assert _newest_operation(client) == newest
    assert os.stat(description_file).st_mtime_ns == file_mtime


def test_a_description_edit_without_a_base_is_saved_over_any_description(
    server, tmp_path
):
    """An older client sends no base and saves as before."""
    client = _login_client(server)
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    img = _make_image(folder_dir, "cat.png")
    pic_id = _index_picture(server, folder_id, img, description="A black cat.")

    resp = client.patch(f"/pictures/{pic_id}", json={"description": "A tabby."})

    assert resp.status_code == 200, resp.text
    assert _picture(server, pic_id).description == "A tabby."


@pytest.mark.parametrize("draft", ["A tabby.", "A cat."], ids=["edited", "as-started"])
def test_a_description_edit_with_a_base_over_a_file_changed_outside_is_refused_once(
    server, tmp_path, draft
):
    """The file read in is newer than the editor's base: one 409 that names
    it, not the file's 409 and then a second one on the next save. A draft
    still holding the base is compared with the text read in, not with the
    picture as it was before."""
    client = _login_client(server)
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir, sync_descriptions=True)
    pic_id, paths = _changed_outside(
        server, folder_id, folder_dir, None, ("A cat.", "A black cat.")
    )

    resp = client.patch(
        f"/pictures/{pic_id}",
        json={"description": draft, "base_description": "A cat."},
    )

    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"]["code"] == "description_changed"
    assert resp.json()["detail"]["description"] == "A black cat."
    assert _picture(server, pic_id).description == "A black cat."

    resp = client.patch(f"/pictures/{pic_id}", json={"description": draft})
    assert resp.status_code == 200, resp.text
    assert _read(paths["description"]) == draft


def _waiting_for_a_caption(server, pic_ids):
    """Which of *pic_ids* the captioner's finder would hand out."""
    rows = server.vault.db.run_immediate_read_task(
        lambda s: MissingDescriptionFinder._fetch_missing_descriptions(s, 100)
    )
    return sorted(pic.id for pic in rows if pic.id in pic_ids)


def test_a_cleared_description_stays_cleared_through_its_description_file(
    server, tmp_path
):
    """A clear is stored as "", which the captioner leaves alone, and the
    metadata import reads the emptied file it writes back as cleared too.
    A picture with no description (NULL) is still captioned."""
    client = _login_client(server)
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir, sync_descriptions=True)
    img = _make_image(folder_dir, "cat.png")
    pic_id = _index_picture(server, folder_id, img, description="A cat.")
    description_file = os.path.splitext(img)[0] + "_description.txt"
    _write(description_file, "A cat.")
    _set_picture_sidecars(server, pic_id, description_file=description_file)
    never_captioned = _index_picture(
        server, folder_id, _make_image(folder_dir, "dog.png")
    )

    resp = client.patch(f"/pictures/{pic_id}", json={"description": ""})

    assert resp.status_code == 200, resp.text
    assert _picture(server, pic_id).description == ""
    assert _read(description_file) == ""
    assert _waiting_for_a_caption(server, {pic_id, never_captioned}) == [
        never_captioned
    ]

    resp = client.post(
        f"/reference-folders/{folder_id}/metadata/import",
        json={"scope_path": folder_dir, "types": ["descriptions"]},
    )

    assert resp.status_code == 200, resp.text
    assert _picture(server, pic_id).description == ""
    assert _waiting_for_a_caption(server, {pic_id, never_captioned}) == [
        never_captioned
    ]


def test_scan_reads_an_emptied_description_file_as_cleared(server, tmp_path):
    """A description file the picture tracks, emptied outside PixlStash, is a
    clear: the scan stores "", not NULL, so the captioner leaves it alone."""
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    pic_id, _ = _changed_outside(server, folder_id, folder_dir, None, ("A cat.", ""))

    _run_scan(server, folder_id, folder_dir)

    assert _picture(server, pic_id).description == ""
    assert _waiting_for_a_caption(server, {pic_id}) == []


def test_scan_leaves_the_description_for_an_empty_file_it_did_not_track(
    server, tmp_path
):
    """An empty caption file the picture never read in is no clear, even
    when the file the description was read from is gone: the scan keeps the
    description rather than wiping it."""
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    pic_id, paths = _changed_outside(
        server, folder_id, folder_dir, None, ("A cat.", "A cat.")
    )
    os.remove(paths["description"])
    stem = os.path.splitext(paths["description"])[0][: -len("_description")]
    _write(stem + ".caption", "")

    _run_scan(server, folder_id, folder_dir)

    assert _picture(server, pic_id).description == "A cat."


def test_a_description_edit_reads_in_an_emptied_description_file_as_cleared(
    server, tmp_path
):
    """The edit's read-in of a file emptied outside stores "", not NULL."""
    client = _login_client(server)
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir, sync_descriptions=True)
    pic_id, _ = _changed_outside(server, folder_id, folder_dir, None, ("A cat.", ""))

    resp = client.patch(f"/pictures/{pic_id}", json={"description": "A tabby."})

    assert resp.status_code == 409, resp.text
    assert _picture(server, pic_id).description == ""
    assert _waiting_for_a_caption(server, {pic_id}) == []


def _mapped_folder(server, tmp_path, monkeypatch):
    """A folder saved by its host path, whose pictures are at its container path."""
    host_dir = str(tmp_path / "host" / "refs")
    folder_dir = str(tmp_path / "container" / "refs")
    os.makedirs(folder_dir)
    monkeypatch.setattr(server, "path_mapper", PathMapper({host_dir: folder_dir}))
    return _make_folder(server, host_dir), folder_dir


def test_metadata_export_writes_the_captions_of_a_mapped_folder(
    server, tmp_path, monkeypatch
):
    client = _login_client(server)
    folder_id, folder_dir = _mapped_folder(server, tmp_path, monkeypatch)
    img = _make_image(folder_dir, "cat.png")
    _index_picture(server, folder_id, img, tags=["cat"])

    resp = client.post(
        f"/reference-folders/{folder_id}/metadata/export", json={"types": ["tags"]}
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["tags_count"] == 1
    assert _read(os.path.join(folder_dir, "cat_tags.txt")) == "cat"


def test_metadata_import_reads_the_captions_of_a_mapped_folder(
    server, tmp_path, monkeypatch
):
    client = _login_client(server)
    folder_id, folder_dir = _mapped_folder(server, tmp_path, monkeypatch)
    img = _make_image(folder_dir, "cat.png")
    pic_id = _index_picture(server, folder_id, img, tags=["old"])
    _write(os.path.join(folder_dir, "cat_tags.txt"), "black cat")

    resp = client.post(
        f"/reference-folders/{folder_id}/metadata/import", json={"types": ["tags"]}
    )

    assert resp.status_code == 200, resp.text
    assert _picture_tags(server, pic_id) == ["black cat"]


def test_metadata_export_takes_a_scope_by_the_host_path_of_a_mapped_folder(
    server, tmp_path, monkeypatch
):
    """The folder is saved by its host path, so a subfolder named by it is in scope."""
    client = _login_client(server)
    folder_id, folder_dir = _mapped_folder(server, tmp_path, monkeypatch)
    sub_dir = os.path.join(folder_dir, "sub")
    os.makedirs(sub_dir)
    _index_picture(server, folder_id, _make_image(sub_dir, "in.png"), tags=["cat"])
    _index_picture(server, folder_id, _make_image(folder_dir, "out.png"), tags=["dog"])

    resp = client.post(
        f"/reference-folders/{folder_id}/metadata/export",
        json={"scope_path": str(tmp_path / "host" / "refs" / "sub"), "types": ["tags"]},
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["tags_count"] == 1
    assert _read(os.path.join(sub_dir, "in_tags.txt")) == "cat"
    assert not os.path.exists(os.path.join(folder_dir, "out_tags.txt"))


def test_metadata_export_takes_a_container_path_scope_a_host_prefix_also_covers(
    server, tmp_path, monkeypatch
):
    """A host prefix can also start the container path. A scope already inside
    the container root is taken as given, not mapped a second time."""
    client = _login_client(server)
    host_dir = str(tmp_path / "refs")
    folder_dir = str(tmp_path / "refs" / "mounted")
    sub_dir = os.path.join(folder_dir, "sub")
    os.makedirs(sub_dir)
    monkeypatch.setattr(server, "path_mapper", PathMapper({host_dir: folder_dir}))
    folder_id = _make_folder(server, host_dir)
    _index_picture(server, folder_id, _make_image(sub_dir, "in.png"), tags=["cat"])

    resp = client.post(
        f"/reference-folders/{folder_id}/metadata/export",
        json={"scope_path": sub_dir, "types": ["tags"]},
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["tags_count"] == 1


def test_metadata_export_refuses_a_host_path_scope_outside_a_mapped_folder(
    server, tmp_path, monkeypatch
):
    """A host path that leaves the folder by "..", or that no map covers, is refused."""
    client = _login_client(server)
    folder_id, _folder_dir = _mapped_folder(server, tmp_path, monkeypatch)
    os.makedirs(tmp_path / "host" / "other")
    os.makedirs(tmp_path / "elsewhere")

    for scope in (
        str(tmp_path / "host" / "refs" / ".." / "other"),
        str(tmp_path / "elsewhere"),
    ):
        resp = client.post(
            f"/reference-folders/{folder_id}/metadata/export",
            json={"scope_path": scope, "types": ["tags"]},
        )
        assert resp.status_code == 400, (scope, resp.text)


def test_move_reference_picture_moves_a_picture_of_a_mapped_folder(
    server, tmp_path, monkeypatch
):
    """Under a path map both folders are saved by their host paths and the
    picture and its sidecar are at container paths. The move takes them."""
    client = _login_client(server)
    host_root = str(tmp_path / "host")
    container_root = str(tmp_path / "container")
    monkeypatch.setattr(server, "path_mapper", PathMapper({host_root: container_root}))
    source_dir = os.path.join(container_root, "source")
    dest_dir = os.path.join(container_root, "dest")
    os.makedirs(source_dir)
    os.makedirs(dest_dir)
    source_folder_id = _make_folder(server, os.path.join(host_root, "source"))
    dest_folder_id = _make_folder(server, os.path.join(host_root, "dest"))
    img = _make_image(source_dir, "cat.png")
    tags_path = os.path.join(source_dir, "cat_tags.txt")
    _write(tags_path, "cat")
    pic_id = _index_picture(server, source_folder_id, img, tags=["cat"])
    _set_picture_sidecars(server, pic_id, tags_file=tags_path)

    resp = client.post(
        f"/reference-folders/{dest_folder_id}/move-pictures",
        json={"picture_ids": [pic_id]},
    )

    assert resp.status_code == 200, resp.text
    pic = _picture(server, pic_id)
    assert pic.reference_folder_id == dest_folder_id
    assert pic.file_path == os.path.join(dest_dir, "cat.png")
    assert pic.tags_file == os.path.join(dest_dir, "cat_tags.txt")
    assert os.path.isfile(pic.file_path)
    assert _read(pic.tags_file) == "cat"
    assert not os.path.exists(img)
    assert not os.path.exists(tags_path)


def test_move_reference_picture_refuses_a_picture_outside_its_mapped_folder(
    server, tmp_path, monkeypatch
):
    """The source check still holds under a map: a picture of a mapped folder
    that sits outside the folder's container path is not moved."""
    client = _login_client(server)
    host_root = str(tmp_path / "host")
    container_root = str(tmp_path / "container")
    monkeypatch.setattr(server, "path_mapper", PathMapper({host_root: container_root}))
    other_dir = os.path.join(container_root, "other")
    dest_dir = os.path.join(container_root, "dest")
    os.makedirs(os.path.join(container_root, "source"))
    os.makedirs(other_dir)
    os.makedirs(dest_dir)
    source_folder_id = _make_folder(server, os.path.join(host_root, "source"))
    dest_folder_id = _make_folder(server, os.path.join(host_root, "dest"))
    img = _make_image(other_dir, "cat.png")
    pic_id = _index_picture(server, source_folder_id, img)

    resp = client.post(
        f"/reference-folders/{dest_folder_id}/move-pictures",
        json={"picture_ids": [pic_id]},
    )

    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"]["failures"] == [
        {"picture_id": pic_id, "reason": "source_path_outside_root"}
    ]
    assert os.path.isfile(img)
    assert os.listdir(dest_dir) == []
    assert _picture(server, pic_id).file_path == img


def test_repointing_a_mapped_folder_rewrites_its_picture_paths(
    server, tmp_path, monkeypatch
):
    """Repointing a folder saved by its host path rewrites its pictures, which
    are stored by their container paths, to the new container path."""
    monkeypatch.setattr(server, "running_in_docker", lambda: True)
    client = _login_client(server)
    host_root = str(tmp_path / "host")
    container_root = str(tmp_path / "container")
    monkeypatch.setattr(server, "path_mapper", PathMapper({host_root: container_root}))
    old_dir = os.path.join(container_root, "old")
    new_dir = os.path.join(container_root, "new")
    os.makedirs(old_dir)
    folder_id = _make_folder(server, os.path.join(host_root, "old"))
    img = _make_image(old_dir, "cat.png")
    tags_path = os.path.join(old_dir, "cat_tags.txt")
    _write(tags_path, "cat")
    pic_id = _index_picture(server, folder_id, img, tags=["cat"])
    _set_picture_sidecars(server, pic_id, tags_file=tags_path)
    shutil.move(old_dir, new_dir)

    resp = client.patch(
        f"/reference-folders/{folder_id}",
        json={"folder": os.path.join(host_root, "new")},
    )

    assert resp.status_code == 200, resp.text
    pic = _picture(server, pic_id)
    assert pic.file_path == os.path.join(new_dir, "cat.png")
    assert pic.tags_file == os.path.join(new_dir, "cat_tags.txt")


def test_a_scan_that_reads_in_a_description_file_announces_it(
    server, tmp_path, monkeypatch
):
    """A description file edited outside is read in by the scan, and announced."""
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir, sync_descriptions=True)
    pic_id, _paths = _changed_outside(
        server, folder_id, folder_dir, None, ("A cat.", "A black cat.")
    )
    announced = _announced_descriptions(server, monkeypatch)

    result = _run_scan(server, folder_id, folder_dir)
    server.vault._on_task_completed(
        SimpleNamespace(
            type="ReferenceFolderScanTask", status=TaskStatus.COMPLETED, result=result
        ),
        None,
    )

    assert _picture(server, pic_id).description == "A black cat."
    assert announced == [[pic_id]]


def test_a_locked_picture_keeps_its_description_when_its_file_changed_outside(
    server, tmp_path
):
    """A locked picture's changed description file is not read in; the edit is refused as locked."""
    client = _login_client(server)
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir, sync_descriptions=True)
    pic_id, paths = _changed_outside(
        server, folder_id, folder_dir, None, ("A cat.", "A black cat.")
    )
    _lock_picture(server, pic_id)

    resp = client.patch(f"/pictures/{pic_id}", json={"description": "A tabby."})
    assert resp.status_code == 423, resp.text
    assert _picture(server, pic_id).description == "A cat."
    assert _read(paths["description"]) == "A black cat."


def test_edits_after_a_copy_that_dropped_the_mtimes_are_written(
    server, tmp_path, monkeypatch
):
    """A copy that gives every sidecar a new mtime, with the same text, is not an outside edit.

    A tag edit and a description edit are both written to the copied files, and
    the next scan keeps them.
    """
    monkeypatch.setattr(server, "running_in_docker", lambda: False)
    client = _login_client(server)
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir, sync_tags=True, sync_descriptions=True)
    img = _make_image(folder_dir, "cat.png")
    pic_id = _index_picture(server, folder_id, img, tags=["cat"], description="A cat.")
    recorded = time.time() - 100
    paths = {}
    for kind, content in (("tags", "cat"), ("description", "A cat.")):
        paths[kind] = os.path.join(folder_dir, f"cat_{kind}.txt")
        _write(paths[kind], content)
        os.utime(paths[kind], (recorded, recorded))
    _set_picture_sidecars(
        server, pic_id, tags_file=paths["tags"], description_file=paths["description"]
    )
    new_dir = str(tmp_path / "copied")
    shutil.copytree(folder_dir, new_dir, copy_function=shutil.copyfile)
    shutil.rmtree(folder_dir)
    resp = client.patch(f"/reference-folders/{folder_id}", json={"folder": new_dir})
    assert resp.status_code == 200, resp.text

    resp = client.post(f"/pictures/{pic_id}/tags", json={"tag": "tabby"})
    assert resp.status_code == 200, resp.text
    resp = client.patch(f"/pictures/{pic_id}", json={"description": "A tabby."})
    assert resp.status_code == 200, resp.text
    assert _split(_read(os.path.join(new_dir, "cat_tags.txt"))) == ["cat", "tabby"]
    assert _read(os.path.join(new_dir, "cat_description.txt")) == "A tabby."
    _run_scan(server, folder_id, new_dir)
    assert _picture_tags(server, pic_id) == ["cat", "tabby"]
    assert _picture(server, pic_id).description == "A tabby."


@pytest.mark.parametrize("how", ["patch", "relocate", "move-pictures"])
def test_moving_sidecars_leaves_one_changed_outside_for_the_scan(
    server, tmp_path, monkeypatch, how
):
    """Repointing or moving a reference folder's files keeps the recorded mtimes.

    A move keeps a file's mtime, so the recorded one still tells an edit made
    outside before the move from what PixlStash read in; an unchanged sidecar is
    still written back after the move.
    """
    monkeypatch.setattr(server, "running_in_docker", lambda: False)
    client = _login_client(server)
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir, sync_tags=True)
    now = time.time()
    pic_ids = {}
    for name in ("cat", "dog"):
        img = _make_image(folder_dir, f"{name}.png")
        pic_ids[name] = _index_picture(server, folder_id, img, tags=[name])
        tags_path = os.path.splitext(img)[0] + "_tags.txt"
        _write(tags_path, name)
        os.utime(tags_path, (now - 100, now - 100))
        _set_picture_sidecars(server, pic_ids[name], tags_file=tags_path)
    _write(os.path.join(folder_dir, "cat_tags.txt"), "cat, black")
    os.utime(os.path.join(folder_dir, "cat_tags.txt"), (now - 50, now - 50))

    new_dir = str(tmp_path / "moved")
    if how == "patch":
        shutil.move(folder_dir, new_dir)
        resp = client.patch(f"/reference-folders/{folder_id}", json={"folder": new_dir})
    elif how == "relocate":
        resp = client.post(
            f"/reference-folders/{folder_id}/relocate",
            json={"destination_folder": new_dir},
        )
    else:
        folder_id = _make_folder(server, new_dir, sync_tags=True)
        resp = client.post(
            f"/reference-folders/{folder_id}/move-pictures",
            json={"picture_ids": list(pic_ids.values())},
        )
    assert resp.status_code == 200, resp.text

    _run_scan(server, folder_id, new_dir)
    assert _picture_tags(server, pic_ids["cat"]) == ["black", "cat"]
    for name, tag in (("cat", "tabby"), ("dog", "brown")):
        resp = client.post(f"/pictures/{pic_ids[name]}/tags", json={"tag": tag})
        assert resp.status_code == 200, resp.text
    on_disk = {
        name: sorted(_read(os.path.join(new_dir, f"{name}_tags.txt")).split(", "))
        for name in pic_ids
    }
    assert on_disk == {"cat": ["black", "cat", "tabby"], "dog": ["brown", "dog"]}


def test_an_edit_after_a_move_that_rounded_the_mtimes_is_written(
    server, tmp_path, monkeypatch
):
    """An edit after a move onto FAT, which keeps mtimes to 2 s, is written.

    The moved sidecars' mtimes no longer match the recorded ones, so the edit
    reads them in first; their text is unchanged, the edit is written back,
    and the next scan keeps it.
    """
    monkeypatch.setattr(server, "running_in_docker", lambda: False)
    client = _login_client(server)
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir, sync_tags=True, sync_descriptions=True)
    img = _make_image(folder_dir, "cat.png")
    pic_id = _index_picture(
        server, folder_id, img, tags=["cat", "black"], description="A black cat."
    )
    recorded = int(time.time()) - 99.5
    tags_path = os.path.join(folder_dir, "cat_tags.txt")
    desc_path = os.path.join(folder_dir, "cat_description.txt")
    for path, content in ((tags_path, "cat, black"), (desc_path, "A black cat.")):
        _write(path, content)
        os.utime(path, (recorded, recorded))
    _set_picture_sidecars(
        server, pic_id, tags_file=tags_path, description_file=desc_path
    )
    new_dir = str(tmp_path / "moved")
    shutil.move(folder_dir, new_dir)
    rounded = 2 * math.ceil(recorded / 2)
    for name in ("cat_tags.txt", "cat_description.txt"):
        os.utime(os.path.join(new_dir, name), (rounded, rounded))
    resp = client.patch(f"/reference-folders/{folder_id}", json={"folder": new_dir})
    assert resp.status_code == 200, resp.text

    resp = client.patch(
        f"/pictures/{pic_id}", json={"tags": ["black"], "description": "A dog."}
    )
    assert resp.status_code == 200, resp.text
    assert _read(os.path.join(new_dir, "cat_tags.txt")) == "black"
    assert _read(os.path.join(new_dir, "cat_description.txt")) == "A dog."
    _run_scan(server, folder_id, new_dir)
    assert _picture_tags(server, pic_id) == ["black"]
    assert _picture(server, pic_id).description == "A dog."


def test_an_edit_while_the_drive_is_away_is_kept_once_it_is_back(server, tmp_path):
    """An absent drive leaves its empty folder behind. An edit made then writes no
    caption file there: its recorded time would make the older file on the drive
    read as edited outside, and the next scan would put the old text back."""
    client = _login_client(server)
    folder_dir = str(tmp_path / "refs")
    drive = str(tmp_path / "drive")
    folder_id = _make_folder(server, folder_dir, sync_tags=True, sync_descriptions=True)
    img = _make_image(folder_dir, "cat.png")
    pic_id = _index_picture(
        server, folder_id, img, tags=["cat"], description="An old text."
    )
    tags_path = os.path.join(folder_dir, "cat_tags.txt")
    desc_path = os.path.join(folder_dir, "cat_description.txt")
    recorded = time.time() - 300
    for path, content in ((tags_path, "cat"), (desc_path, "An old text.")):
        _write(path, content)
        os.utime(path, (recorded, recorded))
    _set_picture_sidecars(
        server, pic_id, tags_file=tags_path, description_file=desc_path
    )

    os.rename(folder_dir, drive)
    os.mkdir(folder_dir)
    resp = client.post(f"/pictures/{pic_id}/tags", json={"tag": "new"})
    assert resp.status_code == 200, resp.text
    resp = client.patch(f"/pictures/{pic_id}", json={"description": "A new text."})
    assert resp.status_code == 200, resp.text
    left_behind = os.listdir(folder_dir)
    shutil.rmtree(folder_dir)
    os.rename(drive, folder_dir)

    _run_scan(server, folder_id, folder_dir)
    assert _picture_tags(server, pic_id) == ["cat", "new"]
    assert _picture(server, pic_id).description == "A new text."
    assert left_behind == []

    # The files on the drive get the edits with the next change.
    resp = client.post(f"/pictures/{pic_id}/tags", json={"tag": "tabby"})
    assert resp.status_code == 200, resp.text
    assert _split(_read(tags_path)) == ["cat", "new", "tabby"]
    assert _read(desc_path) == "A new text."


def test_a_scan_that_read_a_picture_before_another_scan_keeps_a_later_tag_edit(
    server, tmp_path, monkeypatch
):
    """Another scan reads the tags file in while this one is between its read
    and its apply, and a tag is added after it. Applying this scan's read would
    undo that tag, and no later scan would bring it back."""
    client = _login_client(server)
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    pic_id, _paths = _changed_outside(
        server, folder_id, folder_dir, ("cat", "cat, black"), None
    )

    def read_then_scan_and_tag(path, folder):
        raw = read_caption_text(path, folder)
        monkeypatch.setattr(
            "pixlstash.tasks.reference_folder_scan_task.read_caption_text",
            read_caption_text,
        )
        _run_scan(server, folder_id, folder_dir)
        resp = client.post(f"/pictures/{pic_id}/tags", json={"tag": "tabby"})
        assert resp.status_code == 200, resp.text
        return raw

    monkeypatch.setattr(
        "pixlstash.tasks.reference_folder_scan_task.read_caption_text",
        read_then_scan_and_tag,
    )
    _run_scan(server, folder_id, folder_dir)
    assert _picture_tags(server, pic_id) == ["black", "cat", "tabby"]


def test_a_tag_edit_committed_while_a_scan_reads_its_tags_file_is_kept(
    server, tmp_path, monkeypatch
):
    """A tag edit commits between a scan's read and its apply, and its
    write-back runs after the apply. The write-back reads the changed file in
    and keeps the edit, unless the apply has replaced the tags first."""
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir, sync_tags=True)
    pic_id, paths = _changed_outside(
        server, folder_id, folder_dir, ("cat", "cat, black"), None
    )

    def add_tag(session: Session):
        session.add(Tag(picture_id=pic_id, tag="tabby"))
        session.commit()

    def read_then_tag(path, folder):
        raw = read_caption_text(path, folder)
        server.vault.db.run_task(add_tag)
        return raw

    monkeypatch.setattr(
        "pixlstash.tasks.reference_folder_scan_task.read_caption_text", read_then_tag
    )
    result = _run_scan(server, folder_id, folder_dir)
    # Left for the next scan, so not announced as changed.
    assert result["caption_updated_picture_ids"] == []
    sync_picture_sidecar(server, pic_id, edited_tags=["tabby"])
    assert _picture_tags(server, pic_id) == ["black", "cat", "tabby"]
    assert _split(_read(paths["tags"])) == ["black", "cat", "tabby"]


def test_move_reference_picture_moves_file_sidecars_and_updates_row(server, tmp_path):
    client = _login_client(server)
    source_dir = str(tmp_path / "source")
    dest_dir = str(tmp_path / "dest")
    source_folder_id = _make_folder(
        server, source_dir, sync_tags=True, sync_descriptions=True
    )
    dest_folder_id = _make_folder(server, dest_dir)
    img = _make_image(source_dir, "cat.png")
    tags_path = os.path.splitext(img)[0] + "_tags.txt"
    desc_path = os.path.splitext(img)[0] + "_description.txt"
    _write(tags_path, "cat, calm")
    _write(desc_path, "A calm cat.")
    pic_id = _index_picture(
        server,
        source_folder_id,
        img,
        tags=["cat", "calm"],
        description="A calm cat.",
    )
    _set_picture_sidecars(
        server,
        pic_id,
        tags_file=tags_path,
        description_file=desc_path,
    )
    before = os.stat(img)

    resp = client.post(
        f"/reference-folders/{dest_folder_id}/move-pictures",
        json={"picture_ids": [pic_id]},
    )
    assert resp.status_code == 200
    assert resp.json()["moved_count"] == 1

    moved_img = os.path.join(dest_dir, "cat.png")
    assert os.path.isfile(moved_img)
    # On one drive the move is a rename: the same file, not a copy.
    assert os.path.samestat(os.stat(moved_img), before)
    assert os.path.isfile(os.path.join(dest_dir, "cat_tags.txt"))
    assert os.path.isfile(os.path.join(dest_dir, "cat_description.txt"))
    assert not os.path.exists(img)
    pic = _picture(server, pic_id)
    assert pic.reference_folder_id == dest_folder_id
    assert pic.file_path == moved_img
    assert pic.tags_file == os.path.join(dest_dir, "cat_tags.txt")
    assert pic.description_file == os.path.join(dest_dir, "cat_description.txt")


def test_move_reference_picture_auto_renames_on_collision(server, tmp_path):
    client = _login_client(server)
    source_dir = str(tmp_path / "source")
    dest_dir = str(tmp_path / "dest")
    source_folder_id = _make_folder(server, source_dir)
    dest_folder_id = _make_folder(server, dest_dir)
    img = _make_image(source_dir, "same.png")
    _make_image(dest_dir, "same.png")
    pic_id = _index_picture(server, source_folder_id, img)

    resp = client.post(
        f"/reference-folders/{dest_folder_id}/move-pictures",
        json={"picture_ids": [pic_id]},
    )
    assert resp.status_code == 200
    pic = _picture(server, pic_id)
    assert pic.file_path == os.path.join(dest_dir, "same_1.png")
    assert os.path.isfile(pic.file_path)


@pytest.mark.skipif(
    os.name == "nt",
    reason="Windows normalises cat\\.. away before it follows a link, and so does "
    "ntpath.realpath: the sidecar stays in the destination",
)
def test_move_reference_picture_blocks_sidecar_escaping_destination(server, tmp_path):
    """A sidecar suffix must not relocate the sidecar out of the destination.

    ``_sidecar_suffix_for_move`` compares ``normpath(dirname(...))`` on both
    sides, so a non-normalized ``tags_file`` yields a separator-bearing suffix
    that still passes the source-side check. That suffix is net-zero traversal,
    so it stays contained on a plain destination - but if the destination holds
    a symlink named after the incoming image stem, concatenating the suffix
    onto the stem resolves *through* the symlink and lands outside the folder.
    Joining via ``resolve_path_within`` resolves the symlink first and refuses.
    """
    client = _login_client(server)
    source_dir = str(tmp_path / "source")
    dest_dir = str(tmp_path / "dest")
    outside_dir = str(tmp_path / "outside")
    source_folder_id = _make_folder(server, source_dir)
    dest_folder_id = _make_folder(server, dest_dir)
    os.makedirs(outside_dir, exist_ok=True)

    img = _make_image(source_dir, "cat.png")
    # The real sidecar sits beside the image, but is recorded by a path that
    # detours through a directory named after the image stem.
    _write(os.path.join(source_dir, "notes.txt"), "cat, calm")
    os.makedirs(os.path.join(source_dir, "cat"), exist_ok=True)
    detoured = os.path.join(source_dir, "cat", "..", "notes.txt")
    pic_id = _index_picture(server, source_folder_id, img)
    _set_picture_sidecars(server, pic_id, tags_file=detoured)

    # The destination stem is a symlink out of the folder: this is what turns
    # the net-zero suffix into an escape under plain concatenation.
    os.symlink(outside_dir, os.path.join(dest_dir, "cat"))

    resp = client.post(
        f"/reference-folders/{dest_folder_id}/move-pictures",
        json={"picture_ids": [pic_id]},
    )
    assert resp.status_code == 400, resp.text

    # Nothing was written outside the destination folder.
    assert os.listdir(outside_dir) == []
    # And the image was rolled back to its source path, not left half-moved.
    assert os.path.isfile(img)
    assert not os.path.exists(os.path.join(dest_dir, "cat.png"))
    assert _picture(server, pic_id).file_path == img


def _cat_to_move(server, tmp_path, *, with_tags=False):
    source_dir = str(tmp_path / "source")
    dest_dir = str(tmp_path / "dest")
    source_folder_id = _make_folder(server, source_dir)
    dest_folder_id = _make_folder(server, dest_dir)
    img = _make_image(source_dir, "cat.png")
    pic_id = _index_picture(server, source_folder_id, img)
    if with_tags:
        tags_path = os.path.join(source_dir, "cat_tags.txt")
        _write(tags_path, "cat, calm")
        _set_picture_sidecars(server, pic_id, tags_file=tags_path)
    with open(img, "rb") as fh:
        picture = fh.read()
    return source_dir, dest_dir, dest_folder_id, img, pic_id, picture


def _contents(folder):
    contents = {}
    for name in sorted(os.listdir(folder)):
        with open(os.path.join(folder, name), "rb") as fh:
            contents[name] = fh.read()
    return contents


def _arrives_after_every_check(monkeypatch, path):
    """Put another file at *path* while ``os.path.exists`` still answers False
    for it, as when another writer gets there right after each check."""
    _write(path, "another file")
    real_exists = os.path.exists
    monkeypatch.setattr(
        os.path, "exists", lambda p: False if p == path else real_exists(p)
    )


def _as_if_on_another_drive(monkeypatch, path):
    """Refuse to rename or hard-link *path* out of its folder, as when it is on
    another drive."""
    real_replace, real_rename, real_link = os.replace, os.rename, os.link

    def across(real):
        def put(src, dst, **kwargs):
            if src == path and os.path.dirname(dst) != os.path.dirname(path):
                raise OSError(errno.EXDEV, "Invalid cross-device link", src)
            return real(src, dst, **kwargs)

        return put

    monkeypatch.setattr(os, "replace", across(real_replace))
    monkeypatch.setattr(os, "rename", across(real_rename))
    monkeypatch.setattr(os, "link", across(real_link))


def test_move_keeps_a_file_that_arrives_at_the_chosen_name(
    server, tmp_path, monkeypatch
):
    client = _login_client(server)
    _, dest_dir, dest_folder_id, _, pic_id, picture = _cat_to_move(
        server, tmp_path, with_tags=True
    )
    _arrives_after_every_check(monkeypatch, os.path.join(dest_dir, "cat.png"))

    resp = client.post(
        f"/reference-folders/{dest_folder_id}/move-pictures",
        json={"picture_ids": [pic_id]},
    )
    assert resp.status_code == 200, resp.text

    # The picture takes the next name, and its sidecar follows that name.
    assert _contents(dest_dir) == {
        "cat.png": b"another file",
        "cat_1.png": picture,
        "cat_1_tags.txt": b"cat, calm",
    }
    pic = _picture(server, pic_id)
    assert (pic.file_path, pic.tags_file) == (
        os.path.join(dest_dir, "cat_1.png"),
        os.path.join(dest_dir, "cat_1_tags.txt"),
    )


def test_move_keeps_a_file_saved_at_the_name_as_the_picture_lands(
    server, tmp_path, monkeypatch
):
    """Another program saves at the chosen name in the instant before the
    picture is put there. Its file stays and the picture takes the next name."""
    client = _login_client(server)
    source_dir, dest_dir, dest_folder_id, img, pic_id, picture = _cat_to_move(
        server, tmp_path
    )
    chosen = os.path.join(dest_dir, "cat.png")
    saved = []

    def another_save_first(put):
        def put_after_it(src, dst, **kwargs):
            if src == img and dst == chosen and not saved:
                saved.append(dst)
                _save_by_rename(dst)
            return put(src, dst, **kwargs)

        return put_after_it

    monkeypatch.setattr(os, "replace", another_save_first(os.replace))
    monkeypatch.setattr(os, "rename", another_save_first(os.rename))
    monkeypatch.setattr(os, "link", another_save_first(os.link))

    resp = client.post(
        f"/reference-folders/{dest_folder_id}/move-pictures",
        json={"picture_ids": [pic_id]},
    )
    assert resp.status_code == 200, resp.text

    assert (_contents(source_dir), _contents(dest_dir)) == (
        {},
        {"cat.png": b"another file", "cat_1.png": picture},
    )
    assert _picture(server, pic_id).file_path == os.path.join(dest_dir, "cat_1.png")


@pytest.mark.skipif(
    os.name == "nt", reason="Windows moves the picture with one rename, not a link"
)
def test_move_keeps_the_picture_when_its_old_name_goes_as_it_lands(
    server, tmp_path, monkeypatch
):
    """Another program removes the picture's old name right after the picture
    is linked at its new one. The new name is then its only name, and it stays."""
    client = _login_client(server)
    source_dir, dest_dir, dest_folder_id, img, pic_id, picture = _cat_to_move(
        server, tmp_path
    )
    chosen = os.path.join(dest_dir, "cat.png")
    real_link = os.link

    def link_then_another_removes_the_old_name(src, dst, **kwargs):
        real_link(src, dst, **kwargs)
        if src == img and dst == chosen:
            os.remove(img)

    monkeypatch.setattr(os, "link", link_then_another_removes_the_old_name)

    resp = client.post(
        f"/reference-folders/{dest_folder_id}/move-pictures",
        json={"picture_ids": [pic_id]},
    )
    assert resp.status_code == 200, resp.text

    assert (_contents(source_dir), _contents(dest_dir)) == ({}, {"cat.png": picture})
    assert _picture(server, pic_id).file_path == chosen


def test_move_keeps_a_file_that_arrives_at_the_sidecar_name(
    server, tmp_path, monkeypatch
):
    client = _login_client(server)
    _, dest_dir, dest_folder_id, _, pic_id, picture = _cat_to_move(
        server, tmp_path, with_tags=True
    )
    _arrives_after_every_check(monkeypatch, os.path.join(dest_dir, "cat_tags.txt"))

    resp = client.post(
        f"/reference-folders/{dest_folder_id}/move-pictures",
        json={"picture_ids": [pic_id]},
    )
    assert resp.status_code == 200, resp.text

    assert _contents(dest_dir) == {
        "cat.png": picture,
        "cat_tags.txt": b"another file",
        "cat_tags_1.txt": b"cat, calm",
    }
    assert _picture(server, pic_id).tags_file == os.path.join(
        dest_dir, "cat_tags_1.txt"
    )


def test_move_rollback_keeps_a_file_that_arrives_at_the_source_name(
    server, tmp_path, monkeypatch
):
    """A rolled-back move does not put a file back over one that took its old
    name meanwhile; the moved file stays at its destination instead."""
    client = _login_client(server)
    source_dir, dest_dir, dest_folder_id, img, pic_id, picture = _cat_to_move(
        server, tmp_path
    )
    moved = os.path.join(dest_dir, "cat.png")
    real_hash = ImageUtils.calculate_hash_from_file_path

    def another_file_arrives_and_the_hash_differs(path):
        if path != moved:
            return real_hash(path)
        _write(img, "another file")
        return "0" * 64

    monkeypatch.setattr(
        ImageUtils,
        "calculate_hash_from_file_path",
        another_file_arrives_and_the_hash_differs,
    )

    resp = client.post(
        f"/reference-folders/{dest_folder_id}/move-pictures",
        json={"picture_ids": [pic_id]},
    )
    assert resp.status_code == 409, resp.text

    assert (_contents(source_dir), _contents(dest_dir)) == (
        {"cat.png": b"another file"},
        {"cat.png": picture},
    )


@pytest.mark.skipif(
    os.name == "nt" or os.getuid() == 0,
    reason="Windows and root still delete files in a read-only folder",
)
@pytest.mark.parametrize("another_drive", [False, True], ids=["same", "another"])
def test_a_failed_move_leaves_nothing_at_the_destination(
    server, tmp_path, monkeypatch, another_drive
):
    """A picture in a folder the server cannot delete from cannot be moved, and
    the move leaves no file at the name it chose, on the same drive or after a
    copy to another one."""
    client = _login_client(server)
    source_dir, dest_dir, dest_folder_id, img, pic_id, picture = _cat_to_move(
        server, tmp_path
    )
    if another_drive:
        _as_if_on_another_drive(monkeypatch, img)

    os.chmod(source_dir, 0o555)
    try:
        resp = client.post(
            f"/reference-folders/{dest_folder_id}/move-pictures",
            json={"picture_ids": [pic_id]},
        )
    finally:
        os.chmod(source_dir, 0o755)
    assert resp.status_code == 500, resp.text

    assert (_contents(source_dir), _contents(dest_dir)) == ({"cat.png": picture}, {})


@pytest.mark.skipif(
    os.name != "nt", reason="Windows refuses to delete a read-only file"
)
def test_move_carries_a_read_only_picture_on_one_drive(server, tmp_path):
    """A read-only picture moves to another folder on its drive. Windows
    renames a read-only file but will not delete one."""
    client = _login_client(server)
    source_dir, dest_dir, dest_folder_id, img, pic_id, picture = _cat_to_move(
        server, tmp_path
    )
    os.chmod(img, stat.S_IREAD)

    resp = client.post(
        f"/reference-folders/{dest_folder_id}/move-pictures",
        json={"picture_ids": [pic_id]},
    )
    assert resp.status_code == 200, resp.text

    assert (_contents(source_dir), _contents(dest_dir)) == ({}, {"cat.png": picture})
    assert _picture(server, pic_id).file_path == os.path.join(dest_dir, "cat.png")


def test_move_carries_a_symlinked_picture_to_another_filesystem(server, tmp_path):
    """A symlinked picture moves to a folder on another filesystem as a link;
    ``/dev/shm`` stands in for a second drive."""
    if (
        not os.path.isdir("/dev/shm")
        or os.stat("/dev/shm").st_dev == os.stat(tmp_path).st_dev
    ):
        pytest.skip("needs /dev/shm on a filesystem apart from tmp_path")
    client = _login_client(server)
    other_drive = tempfile.mkdtemp(dir="/dev/shm")
    try:
        source_dir = os.path.join(other_drive, "source")
        dest_dir = str(tmp_path / "dest")
        source_folder_id = _make_folder(server, source_dir)
        dest_folder_id = _make_folder(server, dest_dir)
        real = _make_image(source_dir, "real.png")
        link = os.path.join(source_dir, "cat.png")
        os.symlink(real, link)
        pic_id = _index_picture(server, source_folder_id, link)

        resp = client.post(
            f"/reference-folders/{dest_folder_id}/move-pictures",
            json={"picture_ids": [pic_id]},
        )
        assert resp.status_code == 200, resp.text

        moved = os.path.join(dest_dir, "cat.png")
        assert (os.listdir(source_dir), os.listdir(dest_dir)) == (
            ["real.png"],
            ["cat.png"],
        )
        assert os.readlink(moved) == real
        assert _picture(server, pic_id).file_path == moved
    finally:
        shutil.rmtree(other_drive)


def _save_by_rename(path):
    _write(path + ".new", "another file")
    os.replace(path + ".new", path)


def _copy_onto_a_full_disk(src, dst, **kwargs):
    _write(dst, "part of the picture")
    raise OSError(errno.ENOSPC, "No space left on device", dst)


# What a move's copy to another drive calls to copy the bytes.
_COPY_BYTES = "copy2" if os.name == "nt" and sys.version_info >= (3, 12) else "copyfile"


def test_a_copy_to_another_drive_takes_the_next_name_when_a_file_is_saved_at_it(
    server, tmp_path, monkeypatch
):
    """Another program saves at the chosen name while the move copies the
    picture to another drive. Its file stays and the picture takes the next
    name."""
    client = _login_client(server)
    source_dir, dest_dir, dest_folder_id, img, pic_id, picture = _cat_to_move(
        server, tmp_path
    )
    real_copy = getattr(shutil, _COPY_BYTES)

    def save_at_the_name_during_the_copy(src, dst, **kwargs):
        _save_by_rename(os.path.join(dest_dir, "cat.png"))
        return real_copy(src, dst, **kwargs)

    _as_if_on_another_drive(monkeypatch, img)
    monkeypatch.setattr(shutil, _COPY_BYTES, save_at_the_name_during_the_copy)

    resp = client.post(
        f"/reference-folders/{dest_folder_id}/move-pictures",
        json={"picture_ids": [pic_id]},
    )
    assert resp.status_code == 200, resp.text

    assert (_contents(source_dir), _contents(dest_dir)) == (
        {},
        {"cat.png": b"another file", "cat_1.png": picture},
    )
    assert _picture(server, pic_id).file_path == os.path.join(dest_dir, "cat_1.png")


def test_a_failed_copy_to_another_drive_keeps_a_file_saved_at_the_name(
    server, tmp_path, monkeypatch
):
    """Another program saves at the chosen name and the copy to another drive
    then fails. The move fails and both files stay."""
    client = _login_client(server)
    source_dir, dest_dir, dest_folder_id, img, pic_id, picture = _cat_to_move(
        server, tmp_path
    )

    def save_at_the_name_then_fill_the_disk(src, dst, **kwargs):
        _save_by_rename(os.path.join(dest_dir, "cat.png"))
        return _copy_onto_a_full_disk(src, dst, **kwargs)

    _as_if_on_another_drive(monkeypatch, img)
    monkeypatch.setattr(shutil, _COPY_BYTES, save_at_the_name_then_fill_the_disk)

    resp = client.post(
        f"/reference-folders/{dest_folder_id}/move-pictures",
        json={"picture_ids": [pic_id]},
    )
    assert resp.status_code == 500, resp.text

    assert (_contents(source_dir), _contents(dest_dir)) == (
        {"cat.png": picture},
        {"cat.png": b"another file"},
    )


def test_a_copy_to_another_drive_stays_when_the_source_goes(
    server, tmp_path, monkeypatch
):
    """Another program removes the picture once the move has copied its
    bytes to another drive. The copy is the one left, so it stays and the row
    names it."""
    client = _login_client(server)
    source_dir, dest_dir, dest_folder_id, img, pic_id, picture = _cat_to_move(
        server, tmp_path
    )
    real_copy = getattr(shutil, _COPY_BYTES)

    def remove_the_source_after_its_bytes(src, dst, **kwargs):
        copied = real_copy(src, dst, **kwargs)
        os.remove(src)
        return copied

    _as_if_on_another_drive(monkeypatch, img)
    monkeypatch.setattr(shutil, _COPY_BYTES, remove_the_source_after_its_bytes)

    resp = client.post(
        f"/reference-folders/{dest_folder_id}/move-pictures",
        json={"picture_ids": [pic_id]},
    )
    assert resp.status_code == 200, resp.text

    assert (_contents(source_dir), _contents(dest_dir)) == ({}, {"cat.png": picture})
    assert _picture(server, pic_id).file_path == os.path.join(dest_dir, "cat.png")


def test_a_copy_to_another_drive_keeps_a_file_saved_at_the_source_name(
    server, tmp_path, monkeypatch
):
    """Another program saves a new file at the picture's name once the move
    has copied the picture to another drive. The new file stays, and the copy
    is the moved picture."""
    client = _login_client(server)
    source_dir, dest_dir, dest_folder_id, img, pic_id, picture = _cat_to_move(
        server, tmp_path
    )
    real_copy = getattr(shutil, _COPY_BYTES)

    def save_at_the_source_name_after_its_bytes(src, dst, **kwargs):
        copied = real_copy(src, dst, **kwargs)
        _save_by_rename(src)
        return copied

    _as_if_on_another_drive(monkeypatch, img)
    monkeypatch.setattr(shutil, _COPY_BYTES, save_at_the_source_name_after_its_bytes)

    resp = client.post(
        f"/reference-folders/{dest_folder_id}/move-pictures",
        json={"picture_ids": [pic_id]},
    )
    assert resp.status_code == 200, resp.text

    assert (_contents(source_dir), _contents(dest_dir)) == (
        {"cat.png": b"another file"},
        {"cat.png": picture},
    )
    assert _picture(server, pic_id).file_path == os.path.join(dest_dir, "cat.png")


def test_a_failed_copy_to_another_drive_keeps_a_file_saved_over_the_copy(
    server, tmp_path, monkeypatch
):
    """Another program saves a file over the picture's copy on another drive
    as soon as the copy lands, and the picture then cannot be removed. The
    move fails and both files stay."""
    client = _login_client(server)
    source_dir, dest_dir, dest_folder_id, img, pic_id, picture = _cat_to_move(
        server, tmp_path
    )

    def save_over_the_copy(src, dst):
        publish_no_clobber(src, dst)
        if src != img:
            _save_by_rename(dst)

    def keep_the_source(path, copied):
        return False if path == img else unlink_source(path, copied)

    _as_if_on_another_drive(monkeypatch, img)
    monkeypatch.setattr(
        "pixlstash.routes.reference_folders.publish_no_clobber", save_over_the_copy
    )
    monkeypatch.setattr(
        "pixlstash.routes.reference_folders.unlink_source", keep_the_source
    )

    resp = client.post(
        f"/reference-folders/{dest_folder_id}/move-pictures",
        json={"picture_ids": [pic_id]},
    )
    assert resp.status_code == 500, resp.text

    assert (_contents(source_dir), _contents(dest_dir)) == (
        {"cat.png": picture},
        {"cat.png": b"another file"},
    )


def test_a_failed_copy_to_another_drive_says_a_new_file_id_keeps_the_copy(
    server, tmp_path, monkeypatch, caplog
):
    """On FAT or exFAT the rename that publishes the copy gives it a new file
    id, so the copy no longer reads as the one made and a move whose picture
    cannot be removed keeps it. The warning gives that reason."""
    client = _login_client(server)
    source_dir, dest_dir, dest_folder_id, img, pic_id, picture = _cat_to_move(
        server, tmp_path
    )

    def publish_with_a_new_file_id(src, dst):
        publish_no_clobber(src, dst)
        if src != img:
            shutil.copy2(dst, dst + ".new")
            os.replace(dst + ".new", dst)

    def keep_the_source(path, copied):
        return False if path == img else unlink_source(path, copied)

    _as_if_on_another_drive(monkeypatch, img)
    monkeypatch.setattr(
        "pixlstash.routes.reference_folders.publish_no_clobber",
        publish_with_a_new_file_id,
    )
    monkeypatch.setattr(
        "pixlstash.routes.reference_folders.unlink_source", keep_the_source
    )

    with caplog.at_level(logging.WARNING, logger="pixlstash.routes.reference_folders"):
        resp = client.post(
            f"/reference-folders/{dest_folder_id}/move-pictures",
            json={"picture_ids": [pic_id]},
        )
    assert resp.status_code == 500, resp.text

    assert (_contents(source_dir), _contents(dest_dir)) == (
        {"cat.png": picture},
        {"cat.png": picture},
    )
    assert "FAT or exFAT" in caplog.text


def test_a_copy_to_another_drive_takes_the_next_name_when_its_source_goes(
    server, tmp_path, monkeypatch
):
    """Another program removes the picture once the move has copied its bytes
    to another drive, then saves a file at the chosen name just before the copy
    lands there. The copy is the one left of the picture, so it takes the next
    name."""
    client = _login_client(server)
    source_dir, dest_dir, dest_folder_id, img, pic_id, picture = _cat_to_move(
        server, tmp_path
    )
    real_copy = getattr(shutil, _COPY_BYTES)

    def remove_the_source_after_its_bytes(src, dst, **kwargs):
        copied = real_copy(src, dst, **kwargs)
        os.remove(src)
        return copied

    def save_at_the_name_as_the_copy_lands(src, dst):
        if src != img and dst == os.path.join(dest_dir, "cat.png"):
            _save_by_rename(dst)
        publish_no_clobber(src, dst)

    _as_if_on_another_drive(monkeypatch, img)
    monkeypatch.setattr(shutil, _COPY_BYTES, remove_the_source_after_its_bytes)
    monkeypatch.setattr(
        "pixlstash.routes.reference_folders.publish_no_clobber",
        save_at_the_name_as_the_copy_lands,
    )

    resp = client.post(
        f"/reference-folders/{dest_folder_id}/move-pictures",
        json={"picture_ids": [pic_id]},
    )
    assert resp.status_code == 200, resp.text

    assert (_contents(source_dir), _contents(dest_dir)) == (
        {},
        {"cat.png": b"another file", "cat_1.png": picture},
    )
    assert _picture(server, pic_id).file_path == os.path.join(dest_dir, "cat_1.png")


def test_a_copy_to_another_drive_that_cannot_be_published_stays_when_its_source_goes(
    server, tmp_path, monkeypatch, caplog
):
    """A copy that cannot be put at its name is removed while the picture is
    still in place. Once another program has removed the picture after its
    bytes were copied, the copy is the one left of it, so it stays, and the
    warning names it."""
    client = _login_client(server)
    source_dir, dest_dir, dest_folder_id, img, pic_id, picture = _cat_to_move(
        server, tmp_path
    )
    real_copy = getattr(shutil, _COPY_BYTES)
    remove_the_source = False

    def copy_then_maybe_remove_the_source(src, dst, **kwargs):
        copied = real_copy(src, dst, **kwargs)
        if remove_the_source:
            os.remove(src)
        return copied

    def refuse_to_publish_the_copy(src, dst):
        if src != img:
            raise PermissionError(errno.EACCES, "Permission denied", dst)
        publish_no_clobber(src, dst)

    _as_if_on_another_drive(monkeypatch, img)
    monkeypatch.setattr(shutil, _COPY_BYTES, copy_then_maybe_remove_the_source)
    monkeypatch.setattr(
        "pixlstash.routes.reference_folders.publish_no_clobber",
        refuse_to_publish_the_copy,
    )

    resp = client.post(
        f"/reference-folders/{dest_folder_id}/move-pictures",
        json={"picture_ids": [pic_id]},
    )
    assert resp.status_code == 500, resp.text
    assert (_contents(source_dir), _contents(dest_dir)) == ({"cat.png": picture}, {})

    remove_the_source = True
    with caplog.at_level(logging.WARNING, logger="pixlstash.routes.reference_folders"):
        resp = client.post(
            f"/reference-folders/{dest_folder_id}/move-pictures",
            json={"picture_ids": [pic_id]},
        )
    assert resp.status_code == 500, resp.text

    assert _contents(source_dir) == {}
    kept = _contents(dest_dir)
    assert list(kept.values()) == [picture]
    assert os.path.join(dest_dir, *kept) in caplog.text


@pytest.mark.skipif(
    os.name != "nt" or sys.version_info < (3, 12),
    reason="named streams are an NTFS feature that copy2 keeps from Python 3.12",
)
def test_a_copy_to_another_drive_keeps_the_pictures_named_streams(
    server, tmp_path, monkeypatch
):
    """A move to another drive keeps the picture's named streams, such as the
    Zone.Identifier a downloaded file carries."""
    client = _login_client(server)
    _, dest_dir, dest_folder_id, img, pic_id, _ = _cat_to_move(server, tmp_path)
    _write(img + ":pixlstash.test", "a named stream")
    _as_if_on_another_drive(monkeypatch, img)

    resp = client.post(
        f"/reference-folders/{dest_folder_id}/move-pictures",
        json={"picture_ids": [pic_id]},
    )
    assert resp.status_code == 200, resp.text

    with open(os.path.join(dest_dir, "cat.png:pixlstash.test"), encoding="utf-8") as fh:
        assert fh.read() == "a named stream"


def test_scan_refuses_to_persist_unsafe_detected_suffix(server, tmp_path):
    """The scan is the second door into the folder's suffix columns.

    A suffix the API would reject with a 400 must not reach the DB through
    auto-detection either; the column stays NULL so the module default is used.
    """
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    task = ReferenceFolderScanTask(server.vault.db, folder_id, folder_dir, folder_dir)

    task._persist_suffixes(
        {"tags_suffix": "b/c.txt", "description_suffix": "../escape.txt"}
    )

    def _read(session: Session):
        rf = session.get(ReferenceFolder, folder_id)
        return rf.tags_suffix, rf.description_suffix

    assert server.vault.db.run_task(_read) == (None, None)


def test_scan_persists_a_safe_detected_suffix(server, tmp_path):
    """The guard must not block a legitimate detected convention."""
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    task = ReferenceFolderScanTask(server.vault.db, folder_id, folder_dir, folder_dir)

    task._persist_suffixes(
        {"tags_suffix": "_tags.txt", "description_suffix": "_description.txt"}
    )

    def _read(session: Session):
        rf = session.get(ReferenceFolder, folder_id)
        return rf.tags_suffix, rf.description_suffix

    assert server.vault.db.run_task(_read) == ("_tags.txt", "_description.txt")


def test_move_reference_picture_rejects_non_reference_picture(server, tmp_path):
    client = _login_client(server)
    dest_dir = str(tmp_path / "dest")
    dest_folder_id = _make_folder(server, dest_dir)
    standalone = _make_image(str(tmp_path), "loose.png")
    pic_id = _index_picture(server, None, standalone)

    resp = client.post(
        f"/reference-folders/{dest_folder_id}/move-pictures",
        json={"picture_ids": [pic_id]},
    )
    assert resp.status_code == 400
    assert resp.json()["detail"]["failures"][0]["reason"] == "not_reference_picture"


def test_relocate_reference_folder_moves_contents_and_updates_rows(
    server, tmp_path, monkeypatch
):
    monkeypatch.setattr(server, "running_in_docker", lambda: False)
    client = _login_client(server)
    old_root = tmp_path / "old"
    new_root = tmp_path / "new"
    sub = old_root / "sub"
    sub.mkdir(parents=True)
    folder_id = _make_folder(server, str(old_root))
    img = _make_image(str(sub), "bird.png")
    tags_path = sub / "bird_tags.txt"
    _write(str(tags_path), "bird, blue")
    (old_root / "notes.md").write_text("keep me", encoding="utf-8")
    pic_id = _index_picture(server, folder_id, img, tags=["bird", "blue"])
    _set_picture_sidecars(server, pic_id, tags_file=str(tags_path))
    before = os.stat(img)

    resp = client.post(
        f"/reference-folders/{folder_id}/relocate",
        json={"destination_folder": str(new_root)},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["old_folder"] == str(old_root)
    assert body["new_folder"] == str(new_root)
    assert body["rewritten_count"] == 1
    assert body["moved_picture_ids"] == [pic_id]

    assert not os.path.exists(img)
    assert (new_root / "sub" / "bird.png").is_file()
    # On one drive the move is a rename: the same file, not a copy.
    assert os.path.samestat(os.stat(new_root / "sub" / "bird.png"), before)
    assert (new_root / "sub" / "bird_tags.txt").is_file()
    assert (new_root / "notes.md").read_text(encoding="utf-8") == "keep me"

    pic = _picture(server, pic_id)
    assert pic.file_path == str(new_root / "sub" / "bird.png")
    assert pic.tags_file == str(new_root / "sub" / "bird_tags.txt")
    folder = server.vault.db.run_task(lambda s: s.get(ReferenceFolder, folder_id))
    assert folder.folder == str(new_root)


def test_relocate_reference_folder_rejects_non_empty_destination(
    server, tmp_path, monkeypatch
):
    monkeypatch.setattr(server, "running_in_docker", lambda: False)
    client = _login_client(server)
    old_root = tmp_path / "old"
    new_root = tmp_path / "new"
    folder_id = _make_folder(server, str(old_root))
    _make_image(str(old_root), "cat.png")
    new_root.mkdir()
    (new_root / "existing.txt").write_text("occupied", encoding="utf-8")

    resp = client.post(
        f"/reference-folders/{folder_id}/relocate",
        json={"destination_folder": str(new_root)},
    )
    assert resp.status_code == 409
    assert os.path.isfile(old_root / "cat.png")


def test_relocate_reference_folder_rolls_back_on_apply_failure(
    server, tmp_path, monkeypatch
):
    """A failure while applying the DB rewrite must move every entry back and
    remove the freshly-created destination root, and surface a 500."""
    monkeypatch.setattr(server, "running_in_docker", lambda: False)
    client = _login_client(server)
    old_root = tmp_path / "old"
    new_root = tmp_path / "new"
    sub = old_root / "sub"
    sub.mkdir(parents=True)
    folder_id = _make_folder(server, str(old_root))
    img = _make_image(str(sub), "bird.png")
    (old_root / "notes.md").write_text("keep me", encoding="utf-8")
    _index_picture(server, folder_id, img, tags=["bird"])

    original_run_task = server.vault.db.run_task

    def failing_run_task(func, *args, **kwargs):
        # Files have already been moved by the time apply_relocation runs; make
        # it raise a non-HTTPException to exercise the generic rollback branch.
        if getattr(func, "__name__", "") == "apply_relocation":
            raise RuntimeError("boom during apply_relocation")
        return original_run_task(func, *args, **kwargs)

    monkeypatch.setattr(server.vault.db, "run_task", failing_run_task)

    resp = client.post(
        f"/reference-folders/{folder_id}/relocate",
        json={"destination_folder": str(new_root)},
    )
    assert resp.status_code == 500
    assert "Relocation failed" in resp.text

    # Every entry is moved back to the original root.
    assert os.path.isfile(img)
    assert (old_root / "notes.md").read_text(encoding="utf-8") == "keep me"
    # The freshly-created destination root is removed during rollback.
    assert not new_root.exists()
    # The folder row is untouched (never committed to the new path).
    folder = server.vault.db.run_task(lambda s: s.get(ReferenceFolder, folder_id))
    assert folder.folder == str(old_root)


def _curate(server, pic_id):
    """Give the picture what only its row and its thumbnail hold."""

    def _update(session: Session):
        picture = session.get(Picture, pic_id)
        picture.score = 5
        best = PictureSet(name="best")
        session.add_all([picture, best, Tag(picture_id=pic_id, tag="mine")])
        session.flush()
        session.add(PictureSetMember(set_id=best.id, picture_id=pic_id))
        path = picture.file_path
        session.commit()
        return path

    path = server.vault.db.run_task(_update)
    thumbnail = ImageUtils.get_thumbnail_path(server.vault.image_root, path)
    os.makedirs(os.path.dirname(thumbnail), exist_ok=True)
    _make_image(*os.path.split(thumbnail))


def _assert_curated_at(server, pic_id, path):
    """The one row at *path* is the curated one, and no move of it is open."""

    def _read(session: Session):
        return (
            session.exec(
                select(Picture.id, Picture.deleted).where(Picture.file_path == path)
            ).all(),
            session.exec(
                select(Picture.score, PictureSet.name)
                .join(PictureSetMember, PictureSetMember.picture_id == Picture.id)
                .join(PictureSet, PictureSet.id == PictureSetMember.set_id)
                .where(Picture.id == pic_id)
            ).all(),
            session.exec(
                select(PictureMove.id).where(PictureMove.picture_id == pic_id)
            ).all(),
        )

    assert server.vault.db.run_task(_read) == (
        [(pic_id, False)],
        [(5, "best")],
        [],
    )
    assert _picture_tags(server, pic_id) == ["mine"]
    assert os.path.isfile(path)
    assert os.path.isfile(ImageUtils.get_thumbnail_path(server.vault.image_root, path))


def _scan_before_the_rows_change(
    server, monkeypatch, *folders, fail, then=lambda: None
):
    """Scan *folders* once a route has moved its files and before it updates
    their rows, as the folder watcher can, and call *then*. With *fail* the
    update then fails."""
    real_run_task = server.vault.db.run_task

    def run_task(func, *args, **kwargs):
        if getattr(
            func, "__module__", ""
        ) == "pixlstash.routes.reference_folders" and func.__name__ in (
            "apply_moves",
            "apply_relocation",
        ):
            for folder_id, folder_dir in folders:
                _run_scan(server, folder_id, folder_dir)
            then()
            if fail:
                raise RuntimeError("the rows could not be updated")
        return real_run_task(func, *args, **kwargs)

    monkeypatch.setattr(server.vault.db, "run_task", run_task)


@pytest.mark.parametrize("fail", [False, True], ids=["moved", "put-back"])
def test_a_scan_during_a_relocation_keeps_the_pictures_data(
    server, tmp_path, monkeypatch, fail
):
    """The files move before the rows, so a scan between two entries finds the
    first one's pictures gone. That is not a deletion, and a real one after the
    move still is."""
    monkeypatch.setattr(server, "running_in_docker", lambda: False)
    client = _login_client(server)
    old_root, new_root = str(tmp_path / "old"), str(tmp_path / "new")
    folder_id = _make_folder(server, old_root)
    pictures = {}
    for name in ("2023", "2024"):
        os.makedirs(os.path.join(old_root, name))
        img = _make_image(os.path.join(old_root, name), "bird.png")
        pictures[_index_picture(server, folder_id, img)] = name
    for pic_id in pictures:
        _curate(server, pic_id)

    def move_then_scan(source, destination):
        _move_and_flush(source, destination)
        _run_scan(server, folder_id, old_root)

    monkeypatch.setattr(
        "pixlstash.routes.reference_folders._move_and_flush", move_then_scan
    )
    _scan_before_the_rows_change(server, monkeypatch, fail=fail)

    resp = client.post(
        f"/reference-folders/{folder_id}/relocate",
        json={"destination_folder": new_root},
    )

    assert resp.status_code == (500 if fail else 200), resp.text
    if not fail:
        assert sorted(resp.json()["moved_picture_ids"]) == sorted(pictures)
    root = old_root if fail else new_root
    paths = {i: os.path.join(root, name, "bird.png") for i, name in pictures.items()}
    for pic_id, path in paths.items():
        _assert_curated_at(server, pic_id, path)
    _run_scan(server, folder_id, root)
    for pic_id, path in paths.items():
        _assert_curated_at(server, pic_id, path)

    deleted, kept = paths
    os.remove(paths[deleted])
    _run_scan(server, folder_id, root)
    assert _picture(server, deleted).deleted
    _assert_curated_at(server, kept, paths[kept])


@pytest.mark.parametrize("fail", [False, True], ids=["moved", "put-back"])
def test_a_scan_during_move_pictures_keeps_the_pictures_data(
    server, tmp_path, monkeypatch, fail
):
    """Neither folder's scan takes the picture for deleted or for a new one."""
    client = _login_client(server)
    source_dir, dest_dir, dest_id, img, pic_id, _ = _cat_to_move(server, tmp_path)
    source_id = _picture(server, pic_id).reference_folder_id
    folders = ((dest_id, dest_dir), (source_id, source_dir))
    for _, folder_dir in folders:  # a scan never empties a folder it finds bare
        _make_image(folder_dir, "other.png")
    _curate(server, pic_id)
    _scan_before_the_rows_change(server, monkeypatch, *folders, fail=fail)

    resp = client.post(
        f"/reference-folders/{dest_id}/move-pictures",
        json={"picture_ids": [pic_id]},
    )

    assert resp.status_code == (500 if fail else 200), resp.text
    path = img if fail else os.path.join(dest_dir, "cat.png")
    _assert_curated_at(server, pic_id, path)
    owner = source_id if fail else dest_id
    assert _picture(server, pic_id).reference_folder_id == owner
    for folder in folders:
        _run_scan(server, *folder)
    _assert_curated_at(server, pic_id, path)

    os.remove(path)
    for folder in folders:
        _run_scan(server, *folder)
    assert _picture(server, pic_id).deleted


def test_a_move_taken_back_gives_a_picture_the_name_and_thumbnail_it_had(
    server, tmp_path, monkeypatch
):
    """A scan follows a move within one folder as it follows any rename, name
    and thumbnail included, and the move then fails."""
    client = _login_client(server)
    folder_dir = str(tmp_path / "ref")
    folder_id = _make_folder(server, folder_dir)
    img = _make_image(folder_dir, "cat.png")
    pic_id = _index_picture(server, folder_id, img)
    os.makedirs(os.path.join(folder_dir, "sub"))
    _make_image(os.path.join(folder_dir, "sub"), "cat.png", color=(200, 0, 0))
    _curate(server, pic_id)

    def _size(session: Session):
        # A scan follows a rename by hash and size.
        session.get(Picture, pic_id).size_bytes = os.path.getsize(img)
        session.commit()

    server.vault.db.run_task(_size)
    _scan_before_the_rows_change(
        server, monkeypatch, (folder_id, folder_dir), fail=True
    )

    resp = client.post(
        f"/reference-folders/{folder_id}/move-pictures",
        json={"picture_ids": [pic_id], "destination_subpath": "sub"},
    )

    assert resp.status_code == 500, resp.text
    _assert_curated_at(server, pic_id, img)
    assert _picture(server, pic_id).original_file_name == "cat.png"


@pytest.mark.parametrize("late", ["scan", "sweep"])
def test_a_repair_written_after_the_file_was_put_back_does_not_last(
    server, tmp_path, monkeypatch, late
):
    """A scan or a sweep finds the file at its new place and writes that down
    only once the move has failed and the file is back. After the scan the move
    has ended, so nothing is written. After the sweep the move could not be
    ended, so the next scan puts it right. Neither write looks at the disk: on
    a hung share that would hold up every other write."""
    client = _login_client(server)
    source_dir, dest_dir, dest_id, img, pic_id, _ = _cat_to_move(server, tmp_path)
    source_id = _picture(server, pic_id).reference_folder_id
    for folder_dir in (source_dir, dest_dir):
        _make_image(folder_dir, "other.png")
    _curate(server, pic_id)
    real_run_task = server.vault.db.run_task
    repairs = []

    def run_task(func, *args, **kwargs):
        name = getattr(func, "__name__", "")
        if name == "_repair_moved_pictures":
            repairs.append((func, args))
            return 0
        if getattr(func, "__module__", "") == "pixlstash.routes.reference_folders":
            if name == "apply_moves":
                if late == "scan":
                    _run_scan(server, source_id, source_dir)
                else:
                    MissingFilePurgeTask(
                        database=server.vault.db, pictures=[_picture(server, pic_id)]
                    )._run_task()
                raise RuntimeError("the rows could not be updated")
            if name == "close" and late == "sweep":
                raise RuntimeError("the move could not be ended")
        return real_run_task(func, *args, **kwargs)

    monkeypatch.setattr(server.vault.db, "run_task", run_task)
    resp = client.post(
        f"/reference-folders/{dest_id}/move-pictures",
        json={"picture_ids": [pic_id]},
    )
    assert resp.status_code == 500, resp.text
    assert os.path.isfile(img)
    monkeypatch.setattr(server.vault.db, "run_task", real_run_task)

    [(repair, args)] = repairs
    looked_at = []
    with monkeypatch.context() as patch:
        for name in ("stat", "lstat"):

            def look(path, *args, _real=getattr(os, name), **kwargs):
                if str(path).startswith(str(tmp_path)):
                    looked_at.append(path)
                return _real(path, *args, **kwargs)

            patch.setattr(os, name, look)
        assert real_run_task(repair, *args) == (0 if late == "scan" else 1)
    assert looked_at == []

    for folder in ((source_id, source_dir), (dest_id, dest_dir)):
        _run_scan(server, *folder)
    picture = _picture(server, pic_id)
    assert (picture.file_path, picture.reference_folder_id) == (img, source_id)
    assert (picture.score, _picture_tags(server, pic_id)) == (5, ["mine"])


@pytest.mark.parametrize("scanned", [False, True], ids=["unseen", "scanned"])
def test_a_file_saved_at_the_old_name_does_not_get_the_pictures_data(
    server, tmp_path, monkeypatch, scanned
):
    """The move failed, and another program had saved a file at the picture's
    old name by then, so the picture stays where it was moved to."""
    client = _login_client(server)
    source_dir, dest_dir, dest_id, img, pic_id, cat = _cat_to_move(server, tmp_path)
    folders = (
        (_picture(server, pic_id).reference_folder_id, source_dir),
        (dest_id, dest_dir),
    )
    for _, folder_dir in folders:
        _make_image(folder_dir, "other.png")
    _curate(server, pic_id)
    _scan_before_the_rows_change(
        server,
        monkeypatch,
        *(folders if scanned else ()),
        fail=True,
        then=lambda: _make_image(source_dir, "cat.png", color=(200, 0, 0)),
    )

    resp = client.post(
        f"/reference-folders/{dest_id}/move-pictures",
        json={"picture_ids": [pic_id]},
    )

    assert resp.status_code == 500, resp.text
    landed = os.path.join(dest_dir, "cat.png")
    _assert_curated_at(server, pic_id, landed)
    assert _contents(dest_dir)["cat.png"] == cat
    assert _picture(server, pic_id).reference_folder_id == dest_id
    for folder in folders:
        _run_scan(server, *folder)
    _assert_curated_at(server, pic_id, landed)


def test_files_saved_at_the_old_names_do_not_get_a_relocated_pictures_data(
    server, tmp_path, monkeypatch
):
    """The same for a relocation, of a picture in a folder and of one that is
    not. The last one to move is not seen by any scan. The files are in no
    reference folder then, so removing the one they left is refused. Once their
    place is a reference folder, the removal files them there."""
    monkeypatch.setattr(server, "running_in_docker", lambda: False)
    client = _login_client(server)
    old_root, new_root = str(tmp_path / "old"), str(tmp_path / "new")
    folder_id = _make_folder(server, old_root)
    pictures = {}
    os.makedirs(os.path.join(old_root, "2023"))
    for name in ("cat.png", os.path.join("2023", "bird.png")):
        img = _make_image(old_root, name)
        pictures[_index_picture(server, folder_id, img)] = name
    for pic_id in pictures:
        _curate(server, pic_id)

    def move_then_scan(source, destination):
        _move_and_flush(source, destination)
        _run_scan(server, folder_id, old_root)

    def save_others():
        os.makedirs(os.path.join(old_root, "2023"))
        for name in pictures.values():
            _make_image(old_root, name, color=(200, 0, 0))

    monkeypatch.setattr(
        "pixlstash.routes.reference_folders._move_and_flush", move_then_scan
    )
    _scan_before_the_rows_change(server, monkeypatch, fail=True, then=save_others)

    resp = client.post(
        f"/reference-folders/{folder_id}/relocate",
        json={"destination_folder": new_root},
    )

    assert resp.status_code == 500, resp.text
    for _ in range(2):
        for pic_id, name in pictures.items():
            _assert_curated_at(server, pic_id, os.path.join(new_root, name))
            with Image.open(os.path.join(old_root, name)) as other:
                assert other.getpixel((0, 0)) == (200, 0, 0)
        _run_scan(server, folder_id, old_root)

    def others():
        paths = [os.path.join(old_root, name) for name in pictures.values()]
        return server.vault.db.run_task(
            lambda s: s.exec(
                select(Picture.id).where(Picture.file_path.in_(paths))
            ).all()
        )

    assert len(others()) == 2
    resp = client.delete(f"/reference-folders/{folder_id}")
    assert resp.status_code == 409, resp.text
    assert new_root in resp.json()["detail"]
    assert len(others()) == 2, "a refused removal deletes nothing"
    resp = client.post("/reference-folders", json={"folder": new_root})
    assert resp.status_code == 200, resp.text
    new_id = resp.json()["id"]
    _run_scan(server, new_id, new_root)
    resp = client.delete(f"/reference-folders/{folder_id}")
    assert resp.status_code == 200, resp.text
    assert others() == []
    _run_scan(server, new_id, new_root)
    for pic_id, name in pictures.items():
        _assert_curated_at(server, pic_id, os.path.join(new_root, name))
        assert _picture(server, pic_id).reference_folder_id == new_id


@pytest.mark.parametrize(
    "file_is",
    ["moved", "moved-name-taken", "away", "not-moved", "half-copied", "long-gone"],
)
def test_a_folder_removed_while_a_move_is_open_keeps_the_moved_picture(
    server, tmp_path, monkeypatch, file_is
):
    """A crash left the move open and no scan has looked at it yet, so the
    picture still has its old path. Only a file seen there and not at its new
    path, where a cut-off copy can be, is the folder's. An old journal row says
    nothing any more."""
    monkeypatch.setattr(server, "running_in_docker", lambda: False)
    client = _login_client(server)
    old_root, new_root = str(tmp_path / "old"), str(tmp_path / "new")
    folder_id = _make_folder(server, old_root)
    img = _make_image(old_root, "cat.png")
    pic_id = _index_picture(server, folder_id, img)
    _curate(server, pic_id)
    os.makedirs(new_root)
    landed = os.path.join(new_root, "cat.png")

    def _open(session: Session):
        session.add(
            PictureMove(
                picture_id=pic_id,
                old_path=img,
                new_path=landed,
                reason="folder",
                moved_at=datetime.now(timezone.utc)
                - timedelta(seconds=RETENTION_S * 2 if file_is == "long-gone" else 0),
            )
        )
        session.commit()

    server.vault.db.run_task(_open)
    away = str(tmp_path / "away.png")
    if file_is == "half-copied":
        Path(landed).write_bytes(Path(img).read_bytes()[:20])
    elif file_is != "not-moved":
        os.rename(img, away if file_is in ("away", "long-gone") else landed)
    if file_is == "moved-name-taken":
        _make_image(old_root, "cat.png", color=(200, 0, 0))

    resp = client.delete(f"/reference-folders/{folder_id}")

    if file_is in ("not-moved", "half-copied", "long-gone"):
        assert resp.status_code == 200, resp.text
        assert _picture(server, pic_id) is None
        return
    assert resp.status_code == 409, resp.text
    assert landed in resp.json()["detail"]
    assert _picture(server, pic_id).file_path == img
    if file_is == "away":
        os.rename(away, landed)
    new_id = _make_folder(server, new_root)
    resp = client.delete(f"/reference-folders/{folder_id}")
    assert resp.status_code == 200, resp.text
    _run_scan(server, new_id, new_root)
    picture = _picture(server, pic_id)
    assert (picture.file_path, picture.reference_folder_id) == (landed, new_id)
    assert not picture.deleted
    assert (picture.score, _picture_tags(server, pic_id)) == (5, ["mine"])
    assert os.path.isfile(
        ImageUtils.get_thumbnail_path(server.vault.image_root, landed)
    )


@pytest.mark.parametrize(
    "saved", ["unmounted", "link", "vanished", "dead-share", "other-system"]
)
def test_a_folder_that_no_file_was_moved_out_of_is_removed(
    server, tmp_path, monkeypatch, saved
):
    """A picture's path outside the folder does not always mean that its file
    is elsewhere: in Docker the folder is known by its host path alone once its
    mount is gone, a folder can be saved by a link to it, and a file that was
    left behind by a move may since have been deleted. A library brought from
    another system has that system's separators. A folder that holds all
    its pictures by their paths goes without a look at its disk."""
    monkeypatch.setattr(server, "running_in_docker", lambda: saved == "unmounted")
    client = _login_client(server)
    files = str(tmp_path / "files")
    os.makedirs(files)
    img = _make_image(files, "cat.png")
    folder_dir = files if saved == "dead-share" else str(tmp_path / "saved")
    if saved == "link":
        try:
            os.symlink(files, folder_dir, target_is_directory=True)
        except OSError as exc:
            pytest.skip(f"cannot make a link here: {exc}")
    folder_id = _make_folder(server, folder_dir)
    pic_id = _index_picture(server, folder_id, img)
    if saved == "vanished":
        os.remove(img)
        server.vault.db.run_task(
            scrapheap_vanished_pictures_in_session, [(pic_id, img)], "test"
        )
        assert _picture(server, pic_id).deleted
    if saved == "dead-share":

        def _no_answer(path):
            raise AssertionError(f"looked at the disk of {path}")

        monkeypatch.setattr(reference_folders_routes, "real_path", _no_answer)
    if saved == "other-system":

        def _from_windows(session: Session):
            session.get(ReferenceFolder, folder_id).folder = "C:\\photos"
            session.get(Picture, pic_id).file_path = "C:\\photos\\cat.png"
            session.commit()

        server.vault.db.run_task(_from_windows)

    resp = client.delete(f"/reference-folders/{folder_id}")

    assert resp.status_code == 200, resp.text
    assert _picture(server, pic_id) is None


@pytest.mark.parametrize("file_is", ["away", "back"])
def test_a_picture_whose_moved_file_went_away_keeps_its_data(
    server, tmp_path, monkeypatch, file_is
):
    """The move fails and the roll-back does not find the file at its new path:
    the drive dropped out, or something else had put the file back. The next
    scan points the picture at the file, and neither is a deletion."""
    client = _login_client(server)
    source_dir, dest_dir, dest_id, img, pic_id, _ = _cat_to_move(server, tmp_path)
    source_id = _picture(server, pic_id).reference_folder_id
    _make_image(source_dir, "other.png")
    _curate(server, pic_id)
    landed = os.path.join(dest_dir, "cat.png")
    gone = (dest_dir, dest_dir + "-away") if file_is == "away" else (landed, img)
    _scan_before_the_rows_change(
        server, monkeypatch, fail=True, then=lambda: os.rename(*gone)
    )

    resp = client.post(
        f"/reference-folders/{dest_id}/move-pictures",
        json={"picture_ids": [pic_id]},
    )

    assert resp.status_code == 500, resp.text
    _run_scan(server, source_id, source_dir)
    assert not _picture(server, pic_id).deleted, "read as a deletion"
    if file_is == "away":
        os.rename(*reversed(gone))
    _run_scan(server, source_id, source_dir)
    _run_scan(server, dest_id, dest_dir)
    picture = _picture(server, pic_id)
    assert not picture.deleted, "read as a deletion"
    assert picture.file_path == (landed if file_is == "away" else img)
    assert (picture.score, _picture_tags(server, pic_id)) == (5, ["mine"])


@pytest.mark.parametrize("why", ["denied", "taken"])
def test_a_name_a_picture_never_got_is_not_kept_for_it(
    server, tmp_path, monkeypatch, why
):
    """A move that was refused, and a first name that another file had, leave
    no open move behind once the request has failed."""
    client = _login_client(server)
    _, dest_dir, dest_id, img, pic_id, _ = _cat_to_move(server, tmp_path)
    _curate(server, pic_id)
    if why == "taken":
        # Back from another drive the picture is a new file.
        _arrives_after_every_check(monkeypatch, os.path.join(dest_dir, "cat.png"))
        _as_if_on_another_drive(monkeypatch, img)
    else:

        def refuse(src, dst):
            _write(dst, "the start of a copy")
            raise PermissionError(errno.EACCES, "Permission denied", dst)

        monkeypatch.setattr(
            "pixlstash.routes.reference_folders.publish_no_clobber", refuse
        )
    _scan_before_the_rows_change(server, monkeypatch, fail=True)

    resp = client.post(
        f"/reference-folders/{dest_id}/move-pictures",
        json={"picture_ids": [pic_id]},
    )

    assert resp.status_code == 500, resp.text
    _assert_curated_at(server, pic_id, img)


@pytest.mark.parametrize("mapped", [False, True], ids=["plain", "path-map"])
def test_a_picture_that_cannot_be_put_back_keeps_its_data(
    server, tmp_path, monkeypatch, mapped
):
    """The move failed and so did moving the file back, so the picture is
    pointed at the file and at the folder that holds it: removing the
    folder it left does not take it along. With a path map the folders are
    saved under other paths than their pictures."""
    client = _login_client(server)
    source_dir, dest_dir, dest_id, img, pic_id, _ = _cat_to_move(server, tmp_path)
    source_id = _picture(server, pic_id).reference_folder_id
    _make_image(source_dir, "other.png")
    _curate(server, pic_id)
    if mapped:
        host_root = str(tmp_path / "host")

        def _save_under_host_paths(session: Session):
            for folder_id, name in ((source_id, "source"), (dest_id, "dest")):
                folder = session.get(ReferenceFolder, folder_id)
                folder.folder = os.path.join(host_root, name)
                session.add(folder)
            session.commit()

        server.vault.db.run_task(_save_under_host_paths)
        mapper = PathMapper({host_root: str(tmp_path)})
        monkeypatch.setattr(server, "path_mapper", mapper)
    _scan_before_the_rows_change(server, monkeypatch, fail=True)

    def refuse_the_way_back(src, dst):
        if dst == img:
            raise PermissionError(errno.EACCES, "Permission denied", dst)
        publish_no_clobber(src, dst)

    monkeypatch.setattr(
        "pixlstash.routes.reference_folders.publish_no_clobber", refuse_the_way_back
    )
    resp = client.post(
        f"/reference-folders/{dest_id}/move-pictures",
        json={"picture_ids": [pic_id]},
    )
    assert resp.status_code == 500, resp.text
    assert not os.path.exists(img)

    _run_scan(server, source_id, source_dir)

    picture = _picture(server, pic_id)
    assert not picture.deleted, "read as a deletion"
    assert picture.file_path == os.path.join(dest_dir, "cat.png")
    assert (picture.score, _picture_tags(server, pic_id)) == (5, ["mine"])
    assert picture.reference_folder_id == dest_id
    resp = client.delete(f"/reference-folders/{source_id}")
    assert resp.status_code == 200, resp.text
    assert not _picture(server, pic_id).deleted


def test_a_move_a_crash_left_open_holds_its_name_back_only_until_it_expires(
    server, tmp_path
):
    """A file at either end of an open move is not imported as a new one, and
    a move that never ended does not keep the names for ever."""
    folder_dir = str(tmp_path / "ref")
    folder_id = _make_folder(server, folder_dir)
    ends = [_make_image(folder_dir, name) for name in ("bird.png", "new.png")]
    move = PictureMove(old_path=ends[0], new_path=ends[1], reason="folder")

    def _save(session: Session):
        session.merge(move)
        session.commit()

    def _indexed(session: Session):
        return session.exec(
            select(Picture.file_path)
            .where(Picture.file_path.in_(ends))
            .order_by(Picture.file_path)
        ).all()

    move.id = 987654
    server.vault.db.run_task(_save)
    _run_scan(server, folder_id, folder_dir)
    assert server.vault.db.run_task(_indexed) == []

    move.moved_at -= timedelta(seconds=RETENTION_S + 60)
    server.vault.db.run_task(_save)
    _run_scan(server, folder_id, folder_dir)
    assert server.vault.db.run_task(_indexed) == ends


def _moves_across_drives(monkeypatch, root, moves, fail_folder_flush_with=None):
    """Make every rename or hard link under ``root`` out of its folder fail as
    it does between two drives, so a move copies and then removes the source.

    Returns a dict that gets an entry for each path in ``moves`` when it is
    removed: whether its copy, at ``moves[path]``, was on disk by then. That
    is, every file in the copy was flushed and, except on Windows, which does
    not flush folders, every name in the copy, its own included, was in the
    last flush of its folder, as was the name of each folder above it that
    did not exist yet. A flush is matched to a file by inode while the file
    lives, since a removed file's inode number can come back on a new file. A
    rename within the folder, as a move takes a source aside to remove it,
    counts as a removal. Flushing the folder of ``fail_folder_flush_with``
    while that name is in it raises."""
    removed = {}
    flushed_files = set()
    folder_flushes = {}
    existing = {folder for folder, _subfolders, _files in os.walk(root)}
    rename, replace, link = os.rename, os.replace, os.link
    fsync, unlink, rmtree = os.fsync, os.unlink, shutil.rmtree

    def identity(info):
        return info.st_dev, info.st_ino

    def named(path):
        if os.name == "nt":
            return True
        folder = os.path.dirname(path)
        names = folder_flushes.get(identity(os.stat(folder)), ())
        return os.path.basename(path) in names and (folder in existing or named(folder))

    def on_disk(path):
        if os.path.isdir(path):
            contents = (os.path.join(path, name) for name in os.listdir(path))
            return all(on_disk(content) for content in contents) and named(path)
        if not os.path.lexists(path):
            return False
        return identity(os.lstat(path)) in flushed_files and named(path)

    def note_removal(path):
        path = os.fspath(path)
        if path in moves:
            removed[path] = on_disk(moves[path])

    def note_fsync(fd):
        info = os.fstat(fd)
        if stat.S_ISDIR(info.st_mode):
            names = set(os.listdir(fd))
            failing = fail_folder_flush_with
            if (
                failing is not None
                and os.path.basename(failing) in names
                and os.path.samestat(info, os.stat(os.path.dirname(failing)))
            ):
                raise OSError(errno.EIO, "the disk refused the flush")
            fsync(fd)
            folder_flushes[identity(info)] = names
        else:
            fsync(fd)
            flushed_files.add(identity(info))

    def across(real, removes):
        def put(src, dst, *args, **kwargs):
            src, dst = os.fspath(src), os.fspath(dst)
            if src.startswith(str(root)) and os.path.dirname(dst) != os.path.dirname(
                src
            ):
                raise OSError(errno.EXDEV, os.strerror(errno.EXDEV), src)
            if removes:
                note_removal(src)
            return real(src, dst, *args, **kwargs)

        return put

    def note_unlink(path, *, dir_fd=None):
        if dir_fd is None:
            info = os.lstat(path)
            if info.st_nlink == 1:
                flushed_files.discard(identity(info))
            note_removal(path)
        unlink(path, dir_fd=dir_fd)

    def note_rmtree(path, *args, **kwargs):
        note_removal(path)
        rmtree(path, *args, **kwargs)

    monkeypatch.setattr(os, "rename", across(rename, removes=True))
    monkeypatch.setattr(os, "replace", across(replace, removes=True))
    monkeypatch.setattr(os, "link", across(link, removes=False))
    monkeypatch.setattr(os, "fsync", note_fsync)
    monkeypatch.setattr(os, "unlink", note_unlink)
    monkeypatch.setattr(shutil, "rmtree", note_rmtree)
    return removed


_FAILED_FOLDER_FLUSH = pytest.param(
    True,
    marks=pytest.mark.skipif(os.name == "nt", reason="Windows does not flush folders"),
)


@pytest.mark.parametrize("flush_fails", [False, _FAILED_FOLDER_FLUSH])
def test_a_move_between_drives_removes_a_file_only_once_its_copy_is_on_disk(
    server, tmp_path, monkeypatch, flush_fails
):
    """Between two drives a move copies each file and removes the source. A
    copy whose bytes or name are still only in memory is lost to a power cut,
    and the source with it. Wrong if a source is removed before its copy is on
    disk, if a failed flush removes it or leaves its copy, or if rolling back
    the files moved before it removes their copies before the copies back are
    on disk. A read-only file still moves."""
    client = _login_client(server)
    source_dir = str(tmp_path / "source")
    dest_dir = str(tmp_path / "dest")
    source_folder_id = _make_folder(server, source_dir)
    dest_folder_id = _make_folder(server, dest_dir)
    first = _make_image(source_dir, "first.png")
    tags = os.path.join(source_dir, "first_tags.txt")
    _write(tags, "cat")
    second = _make_image(source_dir, "second.png")
    first_id = _index_picture(server, source_folder_id, first)
    second_id = _index_picture(server, source_folder_id, second)
    if os.name != "nt":
        # Windows will not remove a read-only file, so there it is not moved.
        os.chmod(second, 0o444)
    _set_picture_sidecars(server, first_id, tags_file=tags)
    moves = {
        first: os.path.join(dest_dir, "first.png"),
        tags: os.path.join(dest_dir, "first_tags.txt"),
        second: os.path.join(dest_dir, "second.png"),
    }
    removed = _moves_across_drives(
        monkeypatch,
        tmp_path,
        {**moves, **{copy: source for source, copy in moves.items()}},
        fail_folder_flush_with=moves[second] if flush_fails else None,
    )

    resp = client.post(
        f"/reference-folders/{dest_folder_id}/move-pictures",
        json={"picture_ids": [first_id, second_id]},
    )

    if flush_fails:
        assert resp.status_code == 500
        assert os.path.isfile(second)
        assert _contents(dest_dir) == {}
        assert removed[moves[first]] and removed[moves[tags]]
    else:
        assert resp.status_code == 200, resp.text
        assert [removed.get(source) for source in moves] == [True, True, True]


@pytest.mark.parametrize("flush_fails", [False, _FAILED_FOLDER_FLUSH])
def test_a_relocation_between_drives_removes_a_folder_only_once_its_copy_is_on_disk(
    server, tmp_path, monkeypatch, flush_fails
):
    """Between two drives a relocation copies each subfolder and removes it.
    Wrong if the subfolder is removed before its copy is on disk, with the
    names of the folders in it and of the new folder the relocation made, or
    if a failed flush removes it."""
    monkeypatch.setattr(server, "running_in_docker", lambda: False)
    client = _login_client(server)
    old_root = tmp_path / "old"
    new_root = tmp_path / "new"
    (old_root / "sub" / "deep").mkdir(parents=True)
    folder_id = _make_folder(server, str(old_root))
    img = _make_image(str(old_root / "sub" / "deep"), "bird.png")
    _index_picture(server, folder_id, img)
    sub = str(old_root / "sub")
    copy = str(new_root / "sub" / "deep" / "bird.png")
    removed = _moves_across_drives(
        monkeypatch,
        tmp_path,
        {sub: str(new_root / "sub")},
        fail_folder_flush_with=copy if flush_fails else None,
    )

    resp = client.post(
        f"/reference-folders/{folder_id}/relocate",
        json={"destination_folder": str(new_root)},
    )

    if flush_fails:
        assert resp.status_code == 500
        assert os.path.isfile(img)
    else:
        assert removed.get(sub) is True


def test_a_failed_relocation_between_drives_moves_a_folder_back_once_it_is_on_disk(
    server, tmp_path, monkeypatch
):
    """A relocation whose database step fails moves each folder back, which
    between two drives copies it back and removes the new one. Wrong if the
    new one is removed before the copy back is on disk."""
    monkeypatch.setattr(server, "running_in_docker", lambda: False)
    client = _login_client(server)
    old_root = tmp_path / "old"
    new_root = tmp_path / "new"
    (old_root / "sub" / "deep").mkdir(parents=True)
    folder_id = _make_folder(server, str(old_root))
    img = _make_image(str(old_root / "sub" / "deep"), "bird.png")
    _index_picture(server, folder_id, img)
    sub, moved = str(old_root / "sub"), str(new_root / "sub")
    removed = _moves_across_drives(monkeypatch, tmp_path, {sub: moved, moved: sub})
    original_run_task = server.vault.db.run_task

    def failing_run_task(func, *args, **kwargs):
        if getattr(func, "__name__", "") == "apply_relocation":
            raise RuntimeError("the database step failed")
        return original_run_task(func, *args, **kwargs)

    monkeypatch.setattr(server.vault.db, "run_task", failing_run_task)

    resp = client.post(
        f"/reference-folders/{folder_id}/relocate",
        json={"destination_folder": str(new_root)},
    )

    assert resp.status_code == 500
    assert os.path.isfile(img)
    assert removed.get(moved) is True


@pytest.mark.skipif(os.name == "nt", reason="Windows needs a privilege to make links")
def test_a_relocation_into_one_of_its_own_folders_keeps_that_folder(
    server, tmp_path, monkeypatch
):
    """Another account swaps the empty destination for a link to a folder of
    the reference folder once the relocation has checked it, so that folder
    would move into itself. Its rename fails, and a copy must refuse it too:
    wrong if the folder, or the picture in it, is lost."""
    monkeypatch.setattr(server, "running_in_docker", lambda: False)
    client = _login_client(server)
    old_root = tmp_path / "old"
    new_root = tmp_path / "new"
    (old_root / "sub" / "deep").mkdir(parents=True)
    new_root.mkdir()
    folder_id = _make_folder(server, str(old_root))
    img = _make_image(str(old_root / "sub" / "deep"), "bird.png")
    _index_picture(server, folder_id, img)
    real_listdir = os.listdir

    def swap_the_destination_for_a_link(path="."):
        names = real_listdir(path)
        if str(path) == str(new_root):
            # Just after the check that the destination is empty.
            os.rmdir(new_root)
            os.symlink(old_root / "sub", new_root)
        return names

    monkeypatch.setattr(os, "listdir", swap_the_destination_for_a_link)

    resp = client.post(
        f"/reference-folders/{folder_id}/relocate",
        json={"destination_folder": str(new_root)},
    )

    assert os.path.isfile(img), resp.text
    assert resp.status_code == 500, resp.text


@pytest.mark.parametrize("folder", [False, _FAILED_FOLDER_FLUSH])
def test_a_failed_flush_keeps_a_copy_whose_source_went(
    server, tmp_path, monkeypatch, folder
):
    """Another program removes the picture once the move has copied its bytes
    to another drive, and then the copy's flush, or its folder's, fails. The
    move fails, and the copy, the one left of the picture, stays with its
    mode."""
    client = _login_client(server)
    source_dir, dest_dir, dest_folder_id, img, pic_id, picture = _cat_to_move(
        server, tmp_path
    )
    if os.name != "nt":
        # Windows will not remove a read-only file.
        os.chmod(img, 0o444)
    real_copy, real_fsync = getattr(shutil, _COPY_BYTES), os.fsync

    def remove_the_source_after_its_bytes(src, dst, **kwargs):
        copied = real_copy(src, dst, **kwargs)
        # As copy2 would; copystat then finds the source gone.
        shutil.copymode(src, dst)
        os.remove(src)
        return copied

    def refuse_the_flush(fd):
        # The folder's flush fails once the copy has the picture's name.
        is_folder = stat.S_ISDIR(os.fstat(fd).st_mode)
        if is_folder == folder and (not folder or "cat.png" in os.listdir(fd)):
            raise OSError(errno.EIO, "the disk refused the flush")
        real_fsync(fd)

    _as_if_on_another_drive(monkeypatch, img)
    monkeypatch.setattr(shutil, _COPY_BYTES, remove_the_source_after_its_bytes)
    monkeypatch.setattr(os, "fsync", refuse_the_flush)

    resp = client.post(
        f"/reference-folders/{dest_folder_id}/move-pictures",
        json={"picture_ids": [pic_id]},
    )
    assert resp.status_code == 500, resp.text

    assert (_contents(source_dir), list(_contents(dest_dir).values())) == (
        {},
        [picture],
    )
    if os.name != "nt":
        (kept,) = os.listdir(dest_dir)
        assert stat.S_IMODE(os.stat(os.path.join(dest_dir, kept)).st_mode) == 0o444


@pytest.mark.skipif(
    os.name == "nt" or os.getuid() == 0,
    reason="Windows modes have no read bit, and root opens any file",
)
def test_a_move_between_drives_keeps_a_picture_whose_copy_its_owner_cannot_read(
    server, tmp_path, monkeypatch
):
    """A picture another account owns can be readable through its group alone
    (mode 0o040). Its copy on another drive keeps that mode but belongs to the
    server's account, which then cannot open it to flush it. The move fails
    and the picture stays where it was."""
    client = _login_client(server)
    source_dir, dest_dir, dest_folder_id, img, pic_id, picture = _cat_to_move(
        server, tmp_path
    )
    real_copystat = shutil.copystat

    def as_a_group_readable_file_of_another_account(src, dst, **kwargs):
        real_copystat(src, dst, **kwargs)
        os.chmod(dst, 0o040)

    _as_if_on_another_drive(monkeypatch, img)
    monkeypatch.setattr(shutil, "copystat", as_a_group_readable_file_of_another_account)

    resp = client.post(
        f"/reference-folders/{dest_folder_id}/move-pictures",
        json={"picture_ids": [pic_id]},
    )
    assert resp.status_code == 500, resp.text

    assert (_contents(source_dir), os.listdir(dest_dir)) == ({"cat.png": picture}, [])
    assert _picture(server, pic_id).file_path == img


@pytest.mark.skipif(
    os.name == "nt", reason="Windows sets a copy's read-only attribute by name"
)
def test_a_link_put_at_the_name_of_a_copy_being_flushed_does_not_get_its_mode(
    server, tmp_path, monkeypatch
):
    """Another account that can rename files in the destination puts a link at
    the copy's name while the copy is flushed, to a file of the server's
    account outside it. Wrong if that file gets the copy's mode, or if the
    picture is lost."""
    client = _login_client(server)
    source_dir, dest_dir, dest_folder_id, img, pic_id, picture = _cat_to_move(
        server, tmp_path
    )
    outside = tmp_path / "private" / "secret.key"
    outside.parent.mkdir()
    outside.write_bytes(b"secret")
    outside.chmod(0o600)
    real_open = os.open

    def put_a_link_at_the_copy(path, flags, *args, **kwargs):
        # Just before the flush opens the copy to write it to disk.
        if flags & os.O_RDWR and str(path).endswith(".part"):
            os.unlink(path)
            os.symlink(outside, path)
        return real_open(path, flags, *args, **kwargs)

    _as_if_on_another_drive(monkeypatch, img)
    monkeypatch.setattr(os, "open", put_a_link_at_the_copy)

    resp = client.post(
        f"/reference-folders/{dest_folder_id}/move-pictures",
        json={"picture_ids": [pic_id]},
    )

    assert stat.S_IMODE(os.stat(outside).st_mode) == 0o600
    assert resp.status_code == 500, resp.text
    assert _contents(source_dir) == {"cat.png": picture}


def test_reference_folder_file_operations_reject_read_tokens(server, tmp_path):
    owner_client = _login_client(server)
    token_client = TestClient(server.api)
    source_dir = str(tmp_path / "source")
    dest_dir = str(tmp_path / "dest")
    folder_id = _make_folder(server, source_dir)
    dest_id = _make_folder(server, dest_dir)
    img = _make_image(source_dir, "cat.png")
    pic_id = _index_picture(server, folder_id, img)
    read_token = _make_read_token(
        owner_client,
        resource_type="picture",
        resource_id=pic_id,
    )
    headers = {"Authorization": f"Bearer {read_token}"}

    move_resp = token_client.post(
        f"/reference-folders/{dest_id}/move-pictures",
        json={"picture_ids": [pic_id]},
        headers=headers,
    )
    assert move_resp.status_code == 403

    relocate_resp = token_client.post(
        f"/reference-folders/{folder_id}/relocate",
        json={"destination_folder": str(tmp_path / "new-root")},
        headers=headers,
    )
    assert relocate_resp.status_code == 403

    mkdir_resp = token_client.post(
        "/filesystem/folders",
        json={"path": str(tmp_path / "new-folder")},
        headers=headers,
    )
    assert mkdir_resp.status_code == 403


def test_relocate_reference_folder_preserves_relative_paths_and_hash(server, tmp_path):
    client = _login_client(server)
    old_root = tmp_path / "old"
    new_root = tmp_path / "new"
    sub = old_root / "sub"
    sub.mkdir(parents=True)
    (new_root / "sub").mkdir(parents=True)
    folder_id = _make_folder(server, str(old_root))
    img = _make_image(str(sub), "bird.png")
    _write(str(sub / "bird_tags.txt"), "bird, blue")
    pic_id = _index_picture(server, folder_id, img, tags=["bird", "blue"])
    _set_picture_sidecars(server, pic_id, tags_file=str(sub / "bird_tags.txt"))
    shutil.move(img, str(new_root / "sub" / "bird.png"))
    shutil.move(str(sub / "bird_tags.txt"), str(new_root / "sub" / "bird_tags.txt"))

    resp = client.patch(
        f"/reference-folders/{folder_id}",
        json={"folder": str(new_root), "label": "moved"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["folder"] == str(new_root)
    assert body["relocation"]["rewritten_count"] == 1
    assert body["relocation"]["missing_count"] == 0
    assert body["relocation"]["unmatched_count"] == 0
    pic = _picture(server, pic_id)
    assert pic.file_path == str(new_root / "sub" / "bird.png")
    assert pic.tags_file == str(new_root / "sub" / "bird_tags.txt")


def test_metadata_export_and_import_tags_and_descriptions_by_subfolder(
    server, tmp_path, monkeypatch
):
    client = _login_client(server)
    folder_dir = str(tmp_path / "refs")
    sub_dir = os.path.join(folder_dir, "sub")
    os.makedirs(sub_dir, exist_ok=True)
    folder_id = _make_folder(server, folder_dir)
    in_scope_img = _make_image(sub_dir, "in.png")
    out_scope_img = _make_image(folder_dir, "out.png")
    in_pic_id = _index_picture(
        server,
        folder_id,
        in_scope_img,
        tags=["first", "tag"],
        description="First description.",
    )
    out_pic_id = _index_picture(
        server,
        folder_id,
        out_scope_img,
        tags=["outside"],
        description="Outside description.",
    )

    export_resp = client.post(
        f"/reference-folders/{folder_id}/metadata/export",
        json={"scope_path": sub_dir, "types": ["tags", "descriptions"]},
    )
    assert export_resp.status_code == 200
    assert export_resp.json()["tags_count"] == 1
    assert export_resp.json()["descriptions_count"] == 1
    assert _read(os.path.join(sub_dir, "in_tags.txt")) == "first, tag"
    assert _read(os.path.join(sub_dir, "in_description.txt")) == "First description."
    assert not os.path.exists(os.path.join(folder_dir, "out_tags.txt"))

    _write(os.path.join(sub_dir, "in_tags.txt"), "changed, tags")
    _write(os.path.join(sub_dir, "in_description.txt"), "Changed description.")
    announced = _announced_descriptions(server, monkeypatch)
    import_resp = client.post(
        f"/reference-folders/{folder_id}/metadata/import",
        json={"scope_path": sub_dir, "types": ["tags", "descriptions"]},
    )
    assert import_resp.status_code == 200
    assert _picture_tags(server, in_pic_id) == ["changed", "tags"]
    assert _picture(server, in_pic_id).description == "Changed description."
    assert announced == [[in_pic_id]]
    assert _picture_tags(server, out_pic_id) == ["outside"]


# ---------------------------------------------------------------------------
# Two pictures with one name share the name of their caption files
# ---------------------------------------------------------------------------

_KINDS = ("tags", "description")


def _pair(server, tmp_path, *, recorded=(), sync=True, files=True):
    """``photo.jpg`` (cat) and ``photo.png`` (dog), whose caption files would
    both be ``photo_tags.txt`` and ``photo_description.txt``.

    *files* writes those two with the text of ``photo.jpg``, and the pictures in
    *recorded* have them as their recorded files.
    """
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir, sync_tags=sync, sync_descriptions=sync)
    shared = {kind: os.path.join(folder_dir, f"photo_{kind}.txt") for kind in _KINDS}
    if files:
        for kind, text in (("tags", "cat"), ("description", "A cat.")):
            _write(shared[kind], text)
            os.utime(shared[kind], (1_700_000_000, 1_700_000_000))
    ids = {}
    for ext, animal in (("jpg", "cat"), ("png", "dog")):
        ids[ext] = _index_picture(
            server,
            folder_id,
            _make_image(folder_dir, f"photo.{ext}"),
            tags=[animal],
            description=f"A {animal}.",
        )
        if ext in recorded:
            _set_picture_sidecars(
                server,
                ids[ext],
                tags_file=shared["tags"],
                description_file=shared["description"],
            )
    return SimpleNamespace(
        **ids,
        folder_id=folder_id,
        folder_dir=folder_dir,
        shared=shared,
        own={
            kind: os.path.join(folder_dir, f"photo.png_{kind}.txt") for kind in _KINDS
        },
        scan=lambda: _run_scan(server, folder_id, folder_dir),
    )


def _texts(server, pic_id):
    return _picture_tags(server, pic_id), _picture(server, pic_id).description


def _files(server, pic_id):
    pic = _picture(server, pic_id)
    return {"tags": pic.tags_file, "description": pic.description_file}


def _contents_of(paths):
    return [_read(path) for path in paths.values()]


@pytest.mark.parametrize("recorded", [("jpg",), ("jpg", "png"), ("png",), ()])
def test_scan_keeps_the_captions_of_two_pictures_with_one_name(
    server, tmp_path, recorded
):
    """The shared file stays with one picture and the other gets its own.

    With both recorded, the library is one an earlier version scanned: neither
    file name nor owner may change from scan to scan.
    """
    pair = _pair(server, tmp_path, recorded=recorded)
    before = {pic_id: _texts(server, pic_id) for pic_id in (pair.jpg, pair.png)}
    owner, other = (
        (pair.png, pair.jpg) if recorded == ("png",) else (pair.jpg, pair.png)
    )
    own = pair.own
    if other == pair.jpg:
        own = {kind: path.replace(".png_", ".jpg_") for kind, path in own.items()}

    for _ in range(3):
        pair.scan()
        assert {pic_id: _texts(server, pic_id) for pic_id in before} == before
        assert _contents_of(pair.shared) == ["cat", "A cat."]
        assert _files(server, owner) == pair.shared
        assert _files(server, other) == own
        assert _contents_of(own) == [", ".join(before[other][0]), before[other][1]]


@pytest.mark.parametrize("recorded", [("jpg",), ("jpg", "png")])
def test_an_edit_leaves_the_caption_file_of_another_picture_alone(
    server, tmp_path, recorded
):
    """Typing for each picture reaches a file of its own, and stays put."""
    client = _login_client(server)
    pair = _pair(server, tmp_path, recorded=recorded)

    for pic_id, tag, text in (
        (pair.png, "puppy", "A puppy."),
        (pair.jpg, "kitten", "A kitten."),
    ):
        resp = client.post(f"/pictures/{pic_id}/tags", json={"tag": tag})
        assert resp.status_code == 200, resp.text
        resp = client.patch(f"/pictures/{pic_id}", json={"description": text})
        assert resp.status_code == 200, resp.text

    for _ in range(2):
        assert _texts(server, pair.png) == (["dog", "puppy"], "A puppy.")
        assert _texts(server, pair.jpg) == (["cat", "kitten"], "A kitten.")
        assert _split(_read(pair.own["tags"])) == ["dog", "puppy"]
        assert _read(pair.own["description"]) == "A puppy."
        assert _split(_read(pair.shared["tags"])) == ["cat", "kitten"]
        assert _read(pair.shared["description"]) == "A kitten."
        pair.scan()


@pytest.mark.parametrize("sync", [True, False])
@pytest.mark.parametrize("when", [1_750_000_000, 1_600_000_000])
def test_an_outside_edit_reaches_only_the_picture_the_file_belongs_to(
    server, tmp_path, when, sync
):
    """Also when the new file is older than the one read in, as a restored
    backup is: the file does not go over to the other picture."""
    pair = _pair(server, tmp_path, recorded=("jpg", "png"), sync=sync)
    for kind, text in (("tags", "kitten"), ("description", "A kitten.")):
        _write(pair.shared[kind], text)
        os.utime(pair.shared[kind], (when, when))

    for _ in range(3):
        pair.scan()
        assert _texts(server, pair.jpg) == (["kitten"], "A kitten.")
        assert _texts(server, pair.png) == (["dog"], "A dog.")


def test_an_edit_does_not_read_in_the_changed_file_of_another_picture(server, tmp_path):
    pair = _pair(server, tmp_path, recorded=("jpg", "png"))
    _write(pair.shared["tags"], "kitten")
    _write(pair.shared["description"], "A kitten.")

    assert not read_in_outside_description(server, pair.png)
    sync_picture_sidecar(server, pair.png, edited_tags=["dog"])
    assert _texts(server, pair.png) == (["dog"], "A dog.")
    assert _contents_of(pair.shared) == ["kitten", "A kitten."]

    # The picture the file belongs to still takes the outside edit.
    assert read_in_outside_description(server, pair.jpg)
    assert _picture(server, pair.jpg).description == "A kitten."


def test_a_restored_caption_is_not_written_over_another_pictures_file(server, tmp_path):
    """The folder's suffix, saved by an older build, names no usable file, so
    the scan cannot give the second picture a file of its own first."""
    pair = _pair(server, tmp_path)
    caption = "Un café".encode("cp1252")
    Path(pair.shared["description"]).write_bytes(caption)

    def _damage(session: Session):
        session.get(ReferenceFolder, pair.folder_id).description_suffix = "/x.txt"
        for pic_id, text in ((pair.jpg, "Un caf\ufffd"), (pair.png, "Mon caf\ufffd")):
            session.get(Picture, pic_id).description = text
        session.commit()

    server.vault.db.run_task(_damage)
    for pic_id in (pair.jpg, pair.png):
        _set_picture_sidecars(
            server, pic_id, description_file=pair.shared["description"]
        )

    pair.scan()
    assert _picture(server, pair.jpg).description == "Un café"
    # Its text was read from that file too, so its lost character is there.
    assert _picture(server, pair.png).description == "Mon café"
    assert Path(pair.shared["description"]).read_bytes() == caption


def test_a_caption_is_not_restored_from_another_pictures_changed_file(server, tmp_path):
    pair = _pair(server, tmp_path, recorded=("jpg", "png"), sync=False)

    def _damage(session: Session):
        pic = session.get(Picture, pair.png)
        pic.description = "Mon caf\ufffd"
        session.add(Tag(picture_id=pair.png, tag="caf\ufffd"))
        session.commit()

    server.vault.db.run_task(_damage)
    for path in pair.shared.values():
        Path(path).write_bytes("cafè".encode("cp1252"))

    pair.scan()
    assert _texts(server, pair.jpg) == (["cafè"], "cafè")
    assert _texts(server, pair.png) == (["caf\ufffd", "dog"], "Mon caf\ufffd")


def test_metadata_export_and_import_keep_two_pictures_with_one_name_apart(
    server, tmp_path
):
    client = _login_client(server)
    pair = _pair(server, tmp_path, recorded=("jpg", "png"), sync=False)
    metadata = f"/reference-folders/{pair.folder_id}/metadata"
    body = {"scope_path": pair.folder_dir, "types": ["tags", "descriptions"]}

    def _import(texts):
        for path, text in texts.items():
            _write(path, text)
        resp = client.post(f"{metadata}/import", json=body)
        assert resp.status_code == 200, resp.text

    _import({pair.shared["tags"]: "kitten", pair.shared["description"]: "A kitten."})
    assert _texts(server, pair.jpg) == (["kitten"], "A kitten.")
    assert _texts(server, pair.png) == (["dog"], "A dog.")

    resp = client.post(f"{metadata}/export", json=body)
    assert resp.status_code == 200, resp.text
    assert (resp.json()["tags_count"], resp.json()["descriptions_count"]) == (2, 2)
    assert _contents_of(pair.shared) == ["kitten", "A kitten."]
    assert _contents_of(pair.own) == ["dog", "A dog."]

    _import({pair.own["tags"]: "puppy", pair.own["description"]: "A puppy."})
    assert _texts(server, pair.jpg) == (["kitten"], "A kitten.")
    assert _texts(server, pair.png) == (["puppy"], "A puppy.")


def test_a_moved_picture_leaves_the_caption_file_of_another_picture_behind(
    server, tmp_path
):
    client = _login_client(server)
    pair = _pair(server, tmp_path, recorded=("jpg", "png"))
    dest = {}
    for ext in ("png", "jpg"):
        dest_dir = str(tmp_path / f"dest-{ext}")
        dest_id = _make_folder(server, dest_dir)
        resp = client.post(
            f"/reference-folders/{dest_id}/move-pictures",
            json={"picture_ids": [getattr(pair, ext)]},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["moved_count"] == 1
        dest[ext] = {
            kind: os.path.join(dest_dir, f"photo_{kind}.txt") for kind in _KINDS
        }
        if ext == "png":
            assert _files(server, pair.png) == {"tags": None, "description": None}
            assert _contents_of(pair.shared) == ["cat", "A cat."]
            assert not any(map(os.path.exists, dest["png"].values()))
    # The picture the files belong to takes them along.
    assert _files(server, pair.jpg) == dest["jpg"]
    assert _contents_of(dest["jpg"]) == ["cat", "A cat."]
    assert _texts(server, pair.png) == (["dog"], "A dog.")


def test_a_new_picture_reads_the_caption_file_of_its_full_name_first(server, tmp_path):
    """Only when another picture has its name: for any other picture that file
    is as unknown as before."""
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    for name in ("photo.jpg", "photo.png", "solo.png", "a.jpg", "a.png", "a.png.jpg"):
        _make_image(folder_dir, name)
    for name, tags in {
        "photo_tags.txt": "cat",
        "photo.png_tags.txt": "dog",
        "solo_tags.txt": "bird",
        "solo.png_tags.txt": "stray",
        # Of a.png.jpg, the picture it is named after.
        "a.png_tags.txt": "fish",
    }.items():
        _write(os.path.join(folder_dir, name), tags)
    _run_scan(server, folder_id, folder_dir)

    def _ids(session: Session):
        return {
            os.path.basename(p.file_path): p.id for p in session.exec(select(Picture))
        }

    ids = server.vault.db.run_task(_ids)
    assert {name: _picture_tags(server, pic_id) for name, pic_id in ids.items()} == {
        "photo.jpg": ["cat"],
        "photo.png": ["dog"],
        "solo.png": ["bird"],
        "a.jpg": [],
        "a.png": [],
        "a.png.jpg": ["fish"],
    }


def test_a_new_picture_reads_the_file_that_was_written_for_it(server, tmp_path):
    """``a.png`` writes ``a.png__tags.txt`` beside ``a.png.jpg``, so that is the
    file it reads when the folder is added again."""
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir, sync_tags=True)
    ids = {
        name: _index_picture(
            server, folder_id, _make_image(folder_dir, name), tags=[name]
        )
        for name in ("a.jpg", "a.png", "a.png.jpg")
    }
    _run_scan(server, folder_id, folder_dir)
    for name in ids:
        picture = Picture(file_path=os.path.join(folder_dir, name))
        assert attach_sidecars(picture, picture.file_path, folder_dir) == [name]


def test_a_new_picture_without_caption_files_asks_for_no_other_picture(
    tmp_path, monkeypatch
):
    """Looking for another picture takes a lookup per media extension, and a
    first scan of a slow drive does it for every picture."""
    folder_dir = str(tmp_path)
    image_path = _make_image(folder_dir, "photo.png")
    asked = []
    isfile = os.path.isfile

    def _record(path):
        asked.append(os.path.basename(path))
        return isfile(path)

    monkeypatch.setattr(os.path, "isfile", _record)
    assert attach_sidecars(Picture(file_path=image_path), image_path, folder_dir) == []
    assert asked
    assert [name for name in asked if not name.endswith((".txt", ".caption"))] == []


def test_a_caption_file_named_after_a_full_file_name_has_one_owner(server, tmp_path):
    """``a.png_tags.txt`` is the short name for ``a.png.jpg`` and would be the
    long one for ``a.png``, which shares its short name with ``a.jpg``."""
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir, sync_tags=True)
    ids = {
        name: _index_picture(
            server, folder_id, _make_image(folder_dir, name), tags=[name]
        )
        for name in ("a.jpg", "a.png", "a.png.jpg")
    }
    for _ in range(2):
        _run_scan(server, folder_id, folder_dir)
        files = {
            name: _picture(server, pic_id).tags_file for name, pic_id in ids.items()
        }
        assert {os.path.basename(path) for path in files.values()} == {
            "a_tags.txt",
            "a.png__tags.txt",
            "a.png_tags.txt",
        }
        assert {name: _read(path) for name, path in files.items()} == {
            name: name for name in ids
        }
        assert all(_picture_tags(server, pic_id) == [n] for n, pic_id in ids.items())


def test_an_edit_leaves_a_file_with_another_pictures_full_name_alone(server, tmp_path):
    """``a.png.jpg`` read ``a.png_tags.txt`` in, which ``a.png`` had written."""
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir, sync_tags=True)
    shared = os.path.join(folder_dir, "a.png_tags.txt")
    _write(shared, "fish")
    ids = {}
    for name in ("a.jpg", "a.png", "a.png.jpg"):
        img = _make_image(folder_dir, name)
        tag = "bird" if name == "a.png.jpg" else "fish"
        ids[name] = _index_picture(server, folder_id, img, tags=[tag])
        if name != "a.jpg":
            _set_picture_sidecars(server, ids[name], tags_file=shared)

    sync_picture_sidecar(server, ids["a.png.jpg"])
    assert _read(shared) == "fish"
    assert _picture(server, ids["a.png"]).tags_file == shared
    assert _read(os.path.join(folder_dir, "a.png.jpg_tags.txt")) == "bird"


def test_a_caption_file_left_behind_is_not_read_into_the_other_picture(
    server, tmp_path
):
    pair = _pair(server, tmp_path, recorded=("jpg",))
    os.remove(os.path.join(pair.folder_dir, "photo.jpg"))
    for _ in range(2):
        pair.scan()
        assert _texts(server, pair.png) == (["dog"], "A dog.")
        assert _files(server, pair.png) == pair.own
        assert _contents_of(pair.shared) == ["cat", "A cat."]


def _delete_for_good(server, pic_id, *, keep_file=False):
    """Empty the Scrapheap of *pic_id*. Its caption files stay on disk, and with
    *keep_file* its own file does too, as one saved over it meanwhile does."""
    path = _picture(server, pic_id).file_path
    if keep_file:
        Image.new("RGB", (8, 8), color=(1, 2, 3)).save(path, format="PNG")
        os.utime(path, (time.time() - 600,) * 2)

    def _scrapheap(session: Session):
        session.get(Picture, pic_id).deleted = True
        session.commit()

    server.vault.db.run_task(_scrapheap)
    purge_scrapheap_pictures(server.vault, [pic_id], include_protected=True)
    assert _picture(server, pic_id) is None
    assert os.path.exists(path) == keep_file


def _edited_outside(server, pair):
    """``photo.jpg``'s files are edited outside PixlStash and read in, so that
    a record ``photo.png`` has of them is of an older version."""
    for path, text in zip(pair.shared.values(), ("kitten", "A kitten.")):
        _write(path, text)
        os.utime(path, (1_750_000_000, 1_750_000_000))
    _set_picture_sidecars(
        server,
        pair.jpg,
        tags_file=pair.shared["tags"],
        description_file=pair.shared["description"],
    )


@pytest.mark.parametrize("sync", [False, True])
@pytest.mark.parametrize("recorded", [("jpg",), ("jpg", "png")])
def test_the_scan_leaves_the_caption_file_of_a_picture_deleted_for_good_alone(
    server, tmp_path, recorded, sync
):
    pair = _pair(server, tmp_path, recorded=recorded, sync=sync)
    _edited_outside(server, pair)
    _delete_for_good(server, pair.jpg)

    for _ in range(2):
        pair.scan()
        assert _texts(server, pair.png) == (["dog"], "A dog.")
        assert _contents_of(pair.shared) == ["kitten", "A kitten."]
        if sync:
            assert _files(server, pair.png) == pair.own
            assert _contents_of(pair.own) == ["dog", "A dog."]


@pytest.mark.parametrize("gone", ["for good", "scrapheap"])
def test_an_edit_leaves_the_caption_file_of_a_picture_that_is_gone_alone(
    server, tmp_path, gone
):
    """Also of a picture in the Scrapheap whose own file is gone, which no file
    beside the edited picture tells about."""
    pair = _pair(server, tmp_path, recorded=("jpg", "png"))
    _edited_outside(server, pair)
    if gone == "for good":
        _delete_for_good(server, pair.jpg)
    else:
        os.remove(os.path.join(pair.folder_dir, "photo.jpg"))

        def _scrapheap(session: Session):
            session.get(Picture, pair.jpg).deleted = True
            session.commit()

        server.vault.db.run_task(_scrapheap)

    assert not read_in_outside_description(server, pair.png)
    sync_picture_sidecar(server, pair.png, edited_tags=["dog"])
    assert _texts(server, pair.png) == (["dog"], "A dog.")
    assert _contents_of(pair.shared) == ["kitten", "A kitten."]
    assert _files(server, pair.png) == pair.own
    assert _contents_of(pair.own) == ["dog", "A dog."]


def test_metadata_export_and_import_leave_the_file_of_a_deleted_picture_alone(
    server, tmp_path
):
    client = _login_client(server)
    pair = _pair(server, tmp_path, recorded=("jpg", "png"), sync=False)
    _edited_outside(server, pair)
    _delete_for_good(server, pair.jpg)
    for action in ("import", "export"):
        resp = client.post(
            f"/reference-folders/{pair.folder_id}/metadata/{action}",
            json={"scope_path": pair.folder_dir, "types": ["tags", "descriptions"]},
        )
        assert resp.status_code == 200, resp.text
        assert _texts(server, pair.png) == (["dog"], "A dog.")
        assert _contents_of(pair.shared) == ["kitten", "A kitten."]
    assert _contents_of(pair.own) == ["dog", "A dog."]


@pytest.mark.parametrize("keep_file", [False, True])
@pytest.mark.parametrize("recorded", [("jpg",), ("jpg", "png")])
def test_a_caption_file_written_after_the_deletion_is_read_in(
    server, tmp_path, recorded, keep_file
):
    """It is for the picture that is still there, except beside the kept file
    of the deleted one when it was never that picture's."""
    pair = _pair(server, tmp_path, recorded=recorded, sync=False)
    _delete_for_good(server, pair.jpg, keep_file=keep_file)
    for path, text in zip(pair.shared.values(), ("puppy", "A puppy.")):
        _write(path, text)
        os.utime(path, (time.time() + 1,) * 2)

    pair.scan()
    unknown = keep_file and "png" not in recorded
    assert _texts(server, pair.png) == (
        (["dog"], "A dog.") if unknown else (["puppy"], "A puppy.")
    )


def test_a_picture_keeps_its_caption_file_when_the_other_one_is_deleted_for_good(
    server, tmp_path
):
    pair = _pair(server, tmp_path, recorded=("png",))
    _delete_for_good(server, pair.jpg)

    sync_picture_sidecar(server, pair.png)
    assert _files(server, pair.png) == pair.shared
    assert _contents_of(pair.shared) == ["dog", "A dog."]


def test_the_last_deletion_at_a_path_says_whose_the_caption_file_is(server, tmp_path):
    """A picture moved to the place of a deleted one writes its captions after
    that deletion, and is then deleted itself."""
    pair = _pair(server, tmp_path, files=False, sync=False)
    path = _picture(server, pair.jpg).file_path
    _delete_for_good(server, pair.jpg)
    _make_image(pair.folder_dir, "photo.jpg")
    again = _index_picture(server, pair.folder_id, path)
    _write(pair.shared["tags"], "cat")
    os.utime(pair.shared["tags"], (time.time(),) * 2)
    _set_picture_sidecars(server, again, tags_file=pair.shared["tags"])
    _delete_for_good(server, again)

    pair.scan()
    assert _picture_tags(server, pair.png) == ["dog"]


@pytest.mark.parametrize("settling", [False, True])
def test_a_caption_file_that_comes_with_a_new_picture_is_only_that_ones(
    server, tmp_path, settling
):
    """The picture that was there first has no caption file. A new picture that
    was just written is left for the next scan; its caption file is as well."""
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    cat = _index_picture(
        server, folder_id, _make_image(folder_dir, "photo.jpg"), tags=["cat"]
    )
    dog = _make_image(folder_dir, "photo.png")
    _write(os.path.join(folder_dir, "photo_tags.txt"), "dog")
    if settling:
        os.utime(dog)
        assert _run_scan(server, folder_id, folder_dir)["new_count"] == 0
        assert _picture_tags(server, cat) == ["cat"]
        os.utime(dog, (time.time() - 600,) * 2)

    result = _run_scan(server, folder_id, folder_dir)
    _run_scan(server, folder_id, folder_dir)
    assert _picture_tags(server, *result["imported_picture_ids"]) == ["dog"]
    assert _picture_tags(server, cat) == ["cat"]


def test_a_metadata_import_reads_the_recorded_file_of_each_picture(server, tmp_path):
    """Both short names are taken here, one by each picture."""
    client = _login_client(server)
    pair = _pair(server, tmp_path, recorded=("jpg",), sync=False)
    bare = os.path.join(pair.folder_dir, "photo.txt")
    _write(bare, "dog")
    _set_picture_sidecars(server, pair.png, tags_file=bare)
    _write(pair.shared["tags"], "kitten")
    _write(bare, "puppy")

    resp = client.post(
        f"/reference-folders/{pair.folder_id}/metadata/import",
        json={"scope_path": pair.folder_dir, "types": ["tags"]},
    )
    assert resp.status_code == 200, resp.text
    assert _picture_tags(server, pair.jpg) == ["kitten"]
    assert _picture_tags(server, pair.png) == ["puppy"]


@pytest.mark.parametrize(
    "jpg, png",
    [
        ({"deleted": True}, {}),
        ({"tags_file": "photo.jpg_tags.txt"}, {}),
        (
            {"tags_file": "../old/photo_tags.txt", "tags_file_mtime": 2.0},
            {"tags_file": "photo_tags.txt", "tags_file_mtime": 1.0},
        ),
    ],
    ids=["in the Scrapheap", "has a file of its own", "recorded in another folder"],
)
def test_the_picture_added_first_does_not_always_have_the_short_name(
    tmp_path, jpg, png
):
    rows = {}
    for number, (ext, record) in enumerate((("jpg", jpg), ("png", png)), start=1):
        row = SimpleNamespace(
            id=number,
            deleted=False,
            tags_file=None,
            tags_file_mtime=None,
            description_file=None,
            description_file_mtime=None,
        )
        vars(row).update(record)
        if row.tags_file:
            row.tags_file = os.path.normpath(tmp_path / row.tags_file)
        rows[str(tmp_path / f"photo.{ext}")] = row
    owners = CaptionOwners(rows)
    assert [
        owners.own_sidecar(row, path, SIDECAR_TYPE_TAGS, None)[1]
        for path, row in rows.items()
    ] == [".jpg", ""]


def test_one_picture_with_a_name_keeps_its_caption_file_name(server, tmp_path):
    """Nothing changes for it: the short name is written and read, and a file
    under its full name is not its caption."""
    client = _login_client(server)
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir, sync_tags=True, sync_descriptions=True)
    img = _make_image(folder_dir, "photo.png")
    _make_image(folder_dir, "photo2.png")
    pic_id = _index_picture(server, folder_id, img, tags=["cat"], description="A cat.")
    _write(f"{img}_tags.txt", "stray")
    paths = {
        kind: os.path.join(folder_dir, f"photo_{kind}.txt")
        for kind in ("tags", "description")
    }

    resp = client.post(f"/pictures/{pic_id}/tags", json={"tag": "tabby"})
    assert resp.status_code == 200, resp.text
    assert _split(_read(paths["tags"])) == ["cat", "tabby"]
    _run_scan(server, folder_id, folder_dir)
    assert _files(server, pic_id) == paths
    _write(paths["tags"], "kitten")
    _write(paths["description"], "A kitten.")
    os.utime(paths["tags"], (1_600_000_000, 1_600_000_000))
    os.utime(paths["description"], (1_600_000_000, 1_600_000_000))
    _run_scan(server, folder_id, folder_dir)
    assert _texts(server, pic_id) == (["kitten"], "A kitten.")
    assert _files(server, pic_id) == paths
    assert _read(f"{img}_tags.txt") == "stray"


def test_a_picture_in_the_scrapheap_does_not_keep_the_caption_file(server, tmp_path):
    """Both recorded the file. The picture still in the library has it, though
    the other one was indexed first."""
    pair = _pair(server, tmp_path, recorded=("jpg", "png"))

    def _delete(session: Session):
        session.get(Picture, pair.jpg).deleted = True
        session.commit()

    server.vault.db.run_task(_delete)
    _write(pair.shared["tags"], "puppy")
    pair.scan()
    assert _texts(server, pair.png) == (["puppy"], "A dog.")
    assert _files(server, pair.png) == pair.shared
    assert _texts(server, pair.jpg) == (["cat"], "A cat.")


def test_a_bare_txt_with_one_pictures_tags_is_not_anothers_description(
    server, tmp_path
):
    """``photo.txt`` can be either kind; the picture that recorded it has it."""
    pair = _pair(server, tmp_path, files=False)
    bare = os.path.join(pair.folder_dir, "photo.txt")
    text = "A cat sleeps on a very old chair in the warm sun."
    _write(bare, text)
    _set_picture_sidecars(server, pair.jpg, tags_file=bare)

    pair.scan()
    assert _texts(server, pair.png) == (["dog"], "A dog.")
    # The first scan reads prose in it, and takes ".txt" for the folder's
    # description suffix.
    folder = server.vault.db.run_immediate_read_task(
        lambda session: session.get(ReferenceFolder, pair.folder_id)
    )
    assert folder.description_suffix == ".txt"
    assert _files(server, pair.png) == {
        "tags": pair.own["tags"],
        "description": os.path.join(pair.folder_dir, "photo.png.txt"),
    }
    assert _files(server, pair.jpg)["tags"] == bare
    assert _read(bare) == text


def test_recorded_files_of_a_moved_folder_still_say_whose_they_are(server, tmp_path):
    """After a folder moved outside PixlStash the recorded paths are of the old
    place; the names still tell which picture had the file."""
    pair = _pair(server, tmp_path)

    def _record_elsewhere(session: Session):
        pic = session.get(Picture, pair.png)
        pic.tags_file = str(tmp_path / "old" / "photo_tags.txt")
        pic.tags_file_mtime = 1_700_000_000.0
        session.commit()

    server.vault.db.run_task(_record_elsewhere)
    _write(pair.shared["tags"], "puppy")
    pair.scan()
    assert _picture_tags(server, pair.png) == ["puppy"]
    assert _picture_tags(server, pair.jpg) == ["cat"]


def test_detect_suffixes_reads_a_full_file_name_as_a_picture_name(tmp_path):
    """The longer names PixlStash writes for a picture and a video of one name
    are not a suffix of their own."""
    for name in ("a.jpg", "b.jpg", "c.jpg", "a.mov", "b.mov", "c.mov"):
        (tmp_path / name).write_bytes(b"")
    for stem in ("a", "b", "c"):
        (tmp_path / f"{stem}.mov_tags.txt").write_text("dog", encoding="utf-8")
        (tmp_path / f"{stem}.mov_description.txt").write_text("A.", encoding="utf-8")
    found = detect_folder_suffixes(str(tmp_path))
    assert found["tags_suffix"] == "_tags.txt"
    assert found["description_suffix"] == "_description.txt"


@pytest.mark.parametrize("backwards", [False, True])
def test_detect_suffixes_takes_the_longest_full_file_name(
    tmp_path, monkeypatch, backwards
):
    """``a.tiff_tags.txt`` starts with ``a.tif`` too, whatever is listed first."""
    for name in ("a.tif", "a.tiff"):
        (tmp_path / name).write_bytes(b"")
    (tmp_path / "a.tiff_tags.txt").write_text("dog", encoding="utf-8")
    names = sorted(os.listdir(tmp_path), reverse=backwards)
    monkeypatch.setattr(
        caption_file_utils.os, "walk", lambda top, **_: iter([(top, [], names)])
    )
    assert detect_folder_suffixes(str(tmp_path))["tags_suffix"] == "_tags.txt"


def test_detect_suffixes_keeps_the_suffix_of_pictures_with_a_name_of_their_own(
    tmp_path,
):
    """A folder in which every caption has the full name, as other tools write
    it: the pictures with a partner do not outvote the others, whose captions
    are found only with the file type in the suffix."""
    names = ["b.jpg", "c.jpg", "d.jpg", "a.jpg", "a.png", "e.jpg", "e.png"]
    for name in names:
        (tmp_path / name).write_bytes(b"")
        (tmp_path / f"{name}_tags.txt").write_text("dog", encoding="utf-8")
    assert detect_folder_suffixes(str(tmp_path))["tags_suffix"] == ".jpg_tags.txt"
