"""The library's own picture root is scanned like a reference folder.

Since v1.11 a layout turns the root into a folder tree the owner reorganises
by hand. A rename nobody follows was a row the purge sweep deleted an hour
later, tags and all. ``ReferenceFolderScanTask`` with ``folder_id=None`` walks
the root, follows moves by pixel hash, indexes what the owner dropped in and
drops what they deleted - the same code path a reference folder gets, with
``Picture.file_path`` kept relative to the root.
"""

import builtins
import contextlib
import errno
import ntpath
import os
import shutil
import tempfile
import time
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlmodel import Session, delete, select

from pixlstash.db_models import (
    Character,
    DeletedFileLog,
    Picture,
    ReferenceFolder,
    Tag,
)
from pixlstash.db_models.external_move_review import ExternalMoveReview
from pixlstash.db_models.folder_mapping_commit import (
    STATE_DEFERRED,
    FolderMappingCommit,
)
from pixlstash.db_models.library_settings import LibrarySettings
from pixlstash.db_models.picture_move import PictureMove
from pixlstash.server import Server
from pixlstash.services import folder_structure_commit_service as commit_service
from pixlstash.services import move_reconciliation_service
from pixlstash.services.folder_structure_service import FolderStructureRead
from pixlstash.services.layout_move_service import pictures_at_renders
from pixlstash.services.scrapheap_service import (
    ScrapheapPurgePlan,
    other_spellings_in_session,
    purge_scrapheap_pictures,
)
from pixlstash.tasks import TaskType, reference_folder_scan_task
from pixlstash.tasks.missing_file_purge_finder import MissingFilePurgeFinder
from pixlstash.tasks.reference_folder_scan_finder import ReferenceFolderScanFinder
from pixlstash.tasks.reference_folder_scan_task import ReferenceFolderScanTask
from pixlstash.utils import path_utils
from pixlstash.utils.image_processing.image_utils import (
    ORIENTED_CACHE_SUFFIX,
    RENDER_CACHE_SUFFIXES,
    WATERMARK_CACHE_SUFFIX,
    ImageUtils,
)
from pixlstash.utils.library_layout import DEFAULT_LAYOUT, format_layout
from pixlstash.utils.media_files import in_library_data_folder
from pixlstash.utils.path_mapper import PathMapper
from tests.utils import named_pipe

# Same reasoning as tests/test_reference_folder_moves.py: the planner is live
# for the module server, and each of these would race a scan run by hand.
_CONFLICTING_FINDERS = (
    TaskType.THUMBNAIL_GENERATION,
    TaskType.REFERENCE_FOLDER_SCAN,
    TaskType.MISSING_FILE_PURGE,
    TaskType.TAGGER,
    # Moves a file at a picture's legacy thumbnail name into the cache.
    TaskType.COLOUR_SHARES,
)


@pytest.fixture(scope="module")
def server():
    with tempfile.TemporaryDirectory() as temp_dir:
        config_path = os.path.join(temp_dir, "server-config.json")
        with Server(config_path) as srv:
            for task_type in _CONFLICTING_FINDERS:
                srv.vault._planner_work_finders.pop(task_type)
            srv.vault._work_planner.detach_finders(_CONFLICTING_FINDERS)

            # The root scan waits for the first import offer to be answered
            # (tests/test_root_scan_first_import.py); this module runs scans
            # by hand on a vault that starts empty, so answer it once for all.
            def answer(session: Session):
                session.add(
                    FolderMappingCommit(
                        task_id="answered-by-test",
                        root_path=srv.vault.image_root,
                        mode="local_import",
                        state=STATE_DEFERRED,
                    )
                )
                session.commit()

            srv.vault.db.run_task(answer)
            yield srv


def _make_image(path, color, *, settled=True):
    """A flat image at *path*, backdated past the root scan's settle window
    unless ``settled=False`` - a fresh file is left to whoever is writing it."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    Image.new("RGB", (8, 8), color=color).save(path, format="PNG")
    if settled:
        old = time.time() - 600
        os.utime(path, (old, old))
    return path


def _run_root_scan(server, changed_paths=frozenset()):
    """Scan the root; *changed_paths* are the files the watcher reported, and
    ``unread`` in the result the ones this scan leaves for the next."""
    root = server.vault.image_root
    task = ReferenceFolderScanTask(
        database=server.vault.db,
        folder_id=None,
        folder_path=root,
        resolved_path=root,
        changed_paths=changed_paths,
    )
    return {**task._run_task(), "unread": task.changed_paths}


def _managed(server, prefix):
    """Managed pictures under *prefix* (root-relative), oldest id first."""
    return server.vault.db.run_task(
        lambda s: list(
            s.exec(
                select(Picture)
                .where(Picture.reference_folder_id.is_(None))
                .where(Picture.file_path.startswith(prefix))
                .order_by(Picture.id)
            ).all()
        )
    )


def _live_managed(server, prefix):
    """``_managed`` without the Scrapheap: a picture whose file vanished goes
    there rather than being deleted."""
    return [p for p in _managed(server, prefix) if not p.deleted]


def _tag(server, picture_id, tag):
    def _add(session: Session):
        session.add(Tag(picture_id=picture_id, tag=tag))
        session.commit()

    server.vault.db.run_task(_add)


def _tags(server, picture_id):
    rows = server.vault.db.run_task(
        lambda s: s.exec(select(Tag).where(Tag.picture_id == picture_id)).all()
    )
    return sorted(t.tag for t in rows if not t.tag.startswith("__"))


def _bin(server, *picture_ids):
    for picture_id in picture_ids:
        _update_picture(
            server, picture_id, deleted=True, deleted_at=datetime.now(timezone.utc)
        )


def _ignore_capitals(monkeypatch, root):
    """Make file calls under *root* find a name in any capitals, as a Windows or
    macOS disk does, so a case-sensitive runner can test that disk."""
    listdir = os.listdir

    def on_disk(path):
        if not isinstance(path, (str, os.PathLike)):
            return path
        relative = os.path.relpath(os.fspath(path), root)
        if relative.split(os.sep)[0] in (os.curdir, os.pardir):
            return path
        found = root
        for part in relative.split(os.sep):
            try:
                names = listdir(found)
            except (FileNotFoundError, NotADirectoryError):
                names = []
            alike = [name for name in names if name.casefold() == part.casefold()]
            found = os.path.join(found, part if part in names else (*alike, part)[0])
        return found

    def patch(module, name):
        real = getattr(module, name)
        monkeypatch.setattr(
            module, name, lambda path=".", *a, **k: real(on_disk(path), *a, **k)
        )

    for name in ("stat", "lstat", "remove", "listdir", "scandir"):
        patch(os, name)
    patch(builtins, "open")


def test_a_file_dropped_into_the_root_is_indexed_as_a_managed_picture(server):
    root = server.vault.image_root
    _make_image(os.path.join(root, "drop", "Mira", "one.png"), (10, 20, 30))

    result = _run_root_scan(server)

    assert result["status"] == "active"
    (pic,) = _managed(server, "drop/")
    assert pic.file_path == "drop/Mira/one.png", "stored relative, / joined"
    assert pic.reference_folder_id is None
    assert pic.pixel_sha, "hashed on import, so a later rename can be followed"
    thumb = ImageUtils.get_thumbnail_path(root, pic.file_path)
    assert os.path.isfile(thumb), thumb
    assert not os.path.exists(os.path.join(root, "drop", "Mira", "one_thumb.webp"))


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no named pipes on Windows")
@pytest.mark.parametrize("nth", [1, 2], ids=["to hash it", "to index it"])
def test_a_named_pipe_swapped_in_before_an_open_does_not_hold_up_the_root_scan(
    server, monkeypatch, nth
):
    """A new file is opened to hash it and again to index it. A named pipe put in
    its place just before either open is not waited on, and the file beside it
    is indexed."""
    folder = os.path.join(server.vault.image_root, f"swap{nth}")
    _make_image(os.path.join(folder, "kept.png"), (40, 20, nth))
    swapped = _make_image(os.path.join(folder, "swapped.png"), (50, 20, nth))
    opens = []
    reads = []

    with contextlib.ExitStack() as pipes:

        def swapping(real):
            def opened(path, *args, **kwargs):
                if path == os.path.realpath(swapped):
                    opens.append(path)
                    if len(opens) == nth:
                        os.remove(path)
                        reads.append(pipes.enter_context(named_pipe(path)))
                return real(path, *args, **kwargs)

            return opened

        monkeypatch.setattr(builtins, "open", swapping(open))
        monkeypatch.setattr(path_utils, "open_within", swapping(path_utils.open_within))
        _run_root_scan(server)

    assert reads == [[]], "the pipe was never put in place, or the scan waited on it"
    assert [p.file_path for p in _managed(server, f"swap{nth}/")] == [
        f"swap{nth}/kept.png"
    ]


def test_a_rename_in_the_root_keeps_the_row_and_carries_the_thumbnail(server):
    root = server.vault.image_root
    original = _make_image(os.path.join(root, "ren", "Mira", "a.png"), (1, 2, 3))
    _run_root_scan(server)
    (pic,) = _managed(server, "ren/")
    _tag(server, pic.id, "portrait")
    old_thumb = ImageUtils.get_thumbnail_path(root, pic.file_path)
    assert os.path.isfile(old_thumb)

    renamed = os.path.join(root, "ren", "Mira", "angela2.png")
    os.rename(original, renamed)
    result = _run_root_scan(server)

    assert pic.id in result["moved_picture_ids"]
    (after,) = _managed(server, "ren/")
    assert after.id == pic.id, "the row followed the file; nothing was re-imported"
    assert after.file_path == "ren/Mira/angela2.png"
    assert after.original_file_name == "angela2.png"
    assert _tags(server, pic.id) == ["portrait"]
    new_thumb = ImageUtils.get_thumbnail_path(root, after.file_path)
    assert os.path.isfile(new_thumb), "the bitmap moved with the picture"
    assert not os.path.exists(old_thumb)
    assert after.thumbnail_width is not None, "carried, so nothing to re-render"


def test_a_folder_renamed_in_other_capitals_keeps_its_rows(server, monkeypatch):
    """On a disk that ignores capitals both spellings are the same files. A
    binned picture and identical copies must not come in a second time."""
    root = server.vault.image_root
    names = ("binned.png", "one.png", "twin_a.png", "twin_b.png")
    for name, red in zip(names, (201, 202, 203, 203)):
        _make_image(os.path.join(root, "holiday", name), (red, 7, 7))
    _run_root_scan(server)
    before = {p.id: os.path.basename(p.file_path) for p in _managed(server, "holiday/")}
    assert sorted(before.values()) == sorted(names)
    for picture_id, name in before.items():
        _tag(server, picture_id, f"tag of {name}")
    binned = next(i for i, name in before.items() if name == "binned.png")
    _bin(server, binned)

    os.rename(os.path.join(root, "holiday"), os.path.join(root, "Holiday"))
    _ignore_capitals(monkeypatch, root)
    _run_root_scan(server)
    _run_root_scan(server)

    after = _managed(server, "Holiday/")  # LIKE: finds rows in either spelling
    assert {p.id: p.file_path for p in after} == {
        picture_id: f"Holiday/{name}" for picture_id, name in before.items()
    }
    assert [p.id for p in after if p.deleted] == [binned]
    for picture_id, name in before.items():
        assert _tags(server, picture_id) == [f"tag of {name}"]


@pytest.mark.parametrize("own_file", [True, False], ids=["own-file", "other-file"])
def test_a_vanished_picture_returns_in_other_capitals_only_for_its_own_file(
    server, monkeypatch, own_file
):
    """Its file was gone, so the name alone does not say that the file there now
    is the picture's: another file is another picture."""
    root = server.vault.image_root
    old, new = f"away-{own_file}", f"Away-{own_file}"
    # A file that stays, as in test_a_file_deleted_from_the_root_drops_its_row.
    _make_image(os.path.join(root, f"stays-{own_file}", "keep.png"), (213, 2, 2))
    path = _make_image(os.path.join(root, old, "a.png"), (211, int(own_file), 1))
    _run_root_scan(server)
    [picture] = _managed(server, f"{old}/")
    os.remove(path)
    _run_root_scan(server)
    [vanished] = _managed(server, f"{old}/")
    assert vanished.id == picture.id and vanished.deleted

    os.rename(os.path.join(root, old), os.path.join(root, new))
    _make_image(
        os.path.join(root, new, "a.png"),
        (211, int(own_file), 1) if own_file else (212, 9, 9),
    )
    _ignore_capitals(monkeypatch, root)
    _run_root_scan(server)

    [live] = [p for p in _managed(server, f"{new}/") if not p.deleted]
    assert live.file_path == f"{new}/a.png"
    assert (live.id == picture.id) is own_file


@pytest.mark.parametrize("first_scan", ["settled", "still-settling", "unreadable"])
def test_an_edit_is_read_when_its_folder_is_renamed_in_other_capitals(
    server, monkeypatch, first_scan
):
    """The watcher names the edited file in either spelling. The scan that
    follows the rename stores the new hash, or the one after it if the file
    could not be read yet. So the next real rename is followed too, and a binned
    picture keeps the hash it was binned with."""
    root = server.vault.image_root
    old, new = (f"edited-{first_scan}", f"Edited-{first_scan}")
    settled, green = first_scan != "still-settling", len(first_scan)
    names = ("reported_old.png", "reported_new.png", "binned.png")
    for name, red in zip(names, (205, 206, 207)):
        _make_image(os.path.join(root, old, name), (red, green, 1))
    _run_root_scan(server)
    before = {os.path.basename(p.file_path): p for p in _managed(server, f"{old}/")}
    assert sorted(before) == sorted(names)
    for name, picture in before.items():
        _tag(server, picture.id, name)
    _bin(server, before["binned.png"].id)

    for name, red in zip(names, (208, 209, 210)):
        _make_image(os.path.join(root, old, name), (red, green, 1), settled=settled)
    os.rename(os.path.join(root, old), os.path.join(root, new))
    reported = frozenset(
        os.path.join(root, folder, name) for folder, name in zip((old, new, old), names)
    )
    with monkeypatch.context() as patch:
        _ignore_capitals(patch, root)
        for refuse in (first_scan == "unreadable", False):  # two scans
            with monkeypatch.context() as unreadable:
                if refuse:
                    unreadable.setattr(
                        ImageUtils,
                        "calculate_hash_from_file_path",
                        Mock(side_effect=PermissionError("held by another program")),
                    )
                reported = _run_root_scan(server, reported)["unread"]
            for name in names:
                os.utime(os.path.join(root, new, name), (1_700_000_000,) * 2)
    assert not reported

    edited = {os.path.basename(p.file_path): p for p in _managed(server, f"{new}/")}
    assert {name: p.id for name, p in edited.items()} == {
        name: p.id for name, p in before.items()
    }
    for name, picture in edited.items():
        assert picture.file_path == f"{new}/{name}"
        read = ImageUtils.calculate_hash_from_file_path(os.path.join(root, new, name))
        expected = before[name].pixel_sha if name == "binned.png" else read
        assert picture.pixel_sha == expected, name

    os.rename(os.path.join(root, new), os.path.join(root, f"moved-{first_scan}"))
    _run_root_scan(server)
    after = {
        os.path.basename(p.file_path): p.id
        for p in _managed(server, f"moved-{first_scan}/")
        if p.id in {picture.id for picture in before.values()}
    }
    for name in names[:2]:
        assert after[name] == before[name].id, "the edited picture was deleted"
        assert _tags(server, after[name]) == [name]


def test_names_in_other_capitals_stay_two_pictures_on_a_case_sensitive_disk(server):
    """There ``X.png`` and ``x.png`` are two files: neither takes the other's
    row when one goes, and deleting one for good leaves the other."""
    root = server.vault.image_root
    folder = os.path.join(root, "two-cases")
    upper = _make_image(os.path.join(folder, "X.png"), (204, 1, 1))
    lower = os.path.join(folder, "x.png")
    if os.path.exists(lower):
        pytest.skip("this disk ignores capitals")
    _make_image(os.path.join(folder, "keep.png"), (204, 2, 2))
    _run_root_scan(server)
    first_id = {p.file_path: p.id for p in _managed(server, "two-cases/")}[
        "two-cases/X.png"
    ]

    os.remove(upper)
    _make_image(lower, (204, 3, 3))
    _run_root_scan(server)
    ids = {p.file_path: p.id for p in _managed(server, "two-cases/") if not p.deleted}
    assert ids.keys() == {"two-cases/keep.png", "two-cases/x.png"}
    assert ids["two-cases/x.png"] != first_id, "another file is another picture"

    _make_image(upper, (204, 4, 4))
    _run_root_scan(server)
    ids = {p.file_path: p.id for p in _managed(server, "two-cases/")}
    assert ids.keys() == {"two-cases/keep.png", "two-cases/x.png", "two-cases/X.png"}

    _bin(server, ids["two-cases/X.png"])
    purge_scrapheap_pictures(server.vault, [ids["two-cases/X.png"]], False)
    assert not os.path.exists(upper), "its own file goes"
    assert os.path.isfile(lower)


def test_a_move_keeps_the_pictures_at_its_old_render_names(server):
    """A file at one of a moved picture's old render names may be a picture:
    the moved one itself, or another renamed in the same scan."""
    root = server.vault.image_root
    suffix = ORIENTED_CACHE_SUFFIX
    folder = os.path.join(root, "rnd")
    a = _make_image(os.path.join(folder, "a.png"), (150, 1, 1))
    c = _make_image(os.path.join(folder, "c.png"), (150, 2, 2))
    d = _make_image(os.path.join(folder, "d.png"), (150, 3, 3))
    _run_root_scan(server)
    ids = {p.file_path: p.id for p in _managed(server, "rnd/")}

    os.rename(a, os.path.join(folder, f"a{suffix}.png"))
    os.rename(c, os.path.join(folder, "b.png"))
    os.rename(d, os.path.join(folder, f"c{suffix}.png"))
    _run_root_scan(server)

    after = {p.id: p.file_path for p in _managed(server, "rnd/")}
    assert after == {
        ids["rnd/a.png"]: f"rnd/a{suffix}.png",
        ids["rnd/c.png"]: "rnd/b.png",
        ids["rnd/d.png"]: f"rnd/c{suffix}.png",
    }
    missing = [p for p in after.values() if not os.path.isfile(os.path.join(root, p))]
    assert missing == []


def test_a_move_keeps_a_picture_renamed_to_its_render_name_unfollowed(server):
    """A rename the scan cannot follow, because the file has an identical
    copy, still leaves the owner's file at the render name it was given."""
    root = server.vault.image_root
    folder = os.path.join(root, "unfollowed")
    a = _make_image(os.path.join(folder, "a.png"), (175, 1, 1))
    c = _make_image(os.path.join(folder, "c.png"), (175, 2, 2))
    _make_image(os.path.join(folder, "d.png"), (175, 2, 2))
    _run_root_scan(server)
    moved_id = {p.file_path: p.id for p in _managed(server, "unfollowed/")}[
        "unfollowed/a.png"
    ]
    with open(c, "rb") as fh:
        owners_bytes = fh.read()

    renamed = os.path.join(folder, f"a{ORIENTED_CACHE_SUFFIX}.png")
    os.rename(a, os.path.join(folder, "b.png"))
    os.rename(c, renamed)
    result = _run_root_scan(server)

    assert moved_id in result["moved_picture_ids"]
    assert os.path.isfile(renamed)
    with open(renamed, "rb") as fh:
        assert fh.read() == owners_bytes


@pytest.mark.parametrize("vanish, red", [("moved", 160), ("deleted", 165)])
def test_a_vanished_pictures_renders_are_not_served_for_the_next_file_there(
    server, vanish, red
):
    """A cached render is used while it is not older than the picture, so one
    left at a moved or deleted picture's old name is served for an older file
    put there. A deleted picture waits in the Scrapheap with its renders, and
    gives them up with its path when a different file arrives there."""
    root = server.vault.image_root
    folder = os.path.join(root, f"rehome-{vanish}")
    old = _make_image(os.path.join(folder, "a.png"), (red, 1, 1))
    # A file that stays, as in test_a_file_deleted_from_the_root_drops_its_row.
    _make_image(os.path.join(folder, "keep.png"), (red, 2, 2))
    _run_root_scan(server)
    known = {p.id for p in _managed(server, f"rehome-{vanish}/")}
    renders = []
    for shade, suffix in enumerate((ORIENTED_CACHE_SUFFIX, WATERMARK_CACHE_SUFFIX)):
        render = ImageUtils.render_cache_path(root, f"rehome-{vanish}/a.png", suffix)
        _make_image(render, (red, 9, shade))
        recent = time.time() - 120  # settled, and newer than the file below
        os.utime(render, (recent, recent))
        renders.append(render)
    with open(renders[0], "rb") as fh:
        stale = fh.read()

    if vanish == "moved":
        os.rename(old, os.path.join(folder, "b.png"))
    else:
        os.remove(old)
    _run_root_scan(server)
    _make_image(old, (red, 5, 5))
    _run_root_scan(server)
    left_behind = [r for r in renders if os.path.exists(r)]
    (newcomer,) = [
        p for p in _managed(server, f"rehome-{vanish}/") if p.id not in known
    ]
    assert newcomer.file_path == f"rehome-{vanish}/a.png"

    def _turn(session: Session):
        pic = session.get(Picture, newcomer.id)
        pic.orientation = 6
        session.add(pic)
        session.commit()

    server.vault.db.run_task(_turn)
    client = TestClient(server.api)
    try:
        login = client.post(
            "/login", json={"username": "testuser", "password": "testpassword"}
        )
        assert login.status_code == 200, login.text
        served = client.get(f"/pictures/{newcomer.id}.png")
    finally:
        client.close()
        # The route caches a render as it serves: a young file, and while one
        # settles the root scan keeps every vanished row, in later tests too.
        if os.path.exists(renders[0]):
            settled = time.time() - 600
            os.utime(renders[0], (settled, settled))

    assert served.status_code == 200, served.text
    assert served.content != stale
    assert left_behind == []


def test_a_move_keeps_files_that_only_look_like_its_renders(server):
    """Only the names the picture route caches this picture's renders under
    go; an owner's file with a retired or another picture's render name stays."""
    root = server.vault.image_root
    folder = os.path.join(root, "lookalike")
    old = _make_image(os.path.join(folder, "a.png"), (170, 1, 1))
    names = ("a_oriented.png", "a_watermarked.png", f"a{ORIENTED_CACHE_SUFFIX}.jpg")
    owners = [
        _make_image(os.path.join(folder, name), (170, 2, shade))
        for shade, name in enumerate(names)
    ]
    _run_root_scan(server)

    os.rename(old, os.path.join(folder, "b.png"))
    _run_root_scan(server)

    assert "lookalike/b.png" in [p.file_path for p in _managed(server, "lookalike/")]
    assert [p for p in owners if not os.path.isfile(p)] == []


def test_a_file_deleted_from_the_root_drops_its_row(server):
    root = server.vault.image_root
    path = _make_image(os.path.join(root, "gone", "b.png"), (4, 5, 6))
    # A file that stays: a scan finding nothing at all is read as an
    # unmounted root and keeps every row, so the root must not be empty.
    keeper = _make_image(os.path.join(root, "gone", "keep.png"), (7, 7, 7))
    _run_root_scan(server)
    assert len(_managed(server, "gone/")) == 2

    os.remove(path)
    _run_root_scan(server)

    assert [p.file_path for p in _live_managed(server, "gone/")] == ["gone/keep.png"]
    assert os.path.isfile(keeper)


def test_a_deletion_keeps_a_picture_renamed_to_its_render_name(server):
    """A file at a deleted picture's render name may be another picture,
    renamed there in the same pass."""
    folder = os.path.join(server.vault.image_root, "rnd-gone")
    a = _make_image(os.path.join(folder, "a.png"), (155, 1, 1))
    c = _make_image(os.path.join(folder, "c.png"), (155, 2, 2))
    _run_root_scan(server)
    (c_id,) = [
        p.id for p in _managed(server, "rnd-gone/") if p.file_path.endswith("c.png")
    ]
    renamed = os.path.join(folder, f"a{ORIENTED_CACHE_SUFFIX}.png")

    os.remove(a)
    os.rename(c, renamed)
    _run_root_scan(server)

    after = {p.id: p.file_path for p in _live_managed(server, "rnd-gone/")}
    assert after == {c_id: f"rnd-gone/a{ORIENTED_CACHE_SUFFIX}.png"}
    assert os.path.isfile(renamed)


def test_a_deletion_keeps_a_picture_renamed_to_its_render_name_unfollowed(server):
    """A rename the scan cannot follow, because an identical copy vanished in
    the same pass, still leaves the owner's file at the render name."""
    folder = os.path.join(server.vault.image_root, "unfollowed-gone")
    a = _make_image(os.path.join(folder, "a.png"), (185, 1, 1))
    copy = _make_image(os.path.join(folder, "b.png"), (185, 1, 1))
    _make_image(os.path.join(folder, "keep.png"), (185, 2, 2))
    _run_root_scan(server)
    renamed = os.path.join(folder, f"a{ORIENTED_CACHE_SUFFIX}.png")

    os.rename(a, renamed)
    os.remove(copy)
    _run_root_scan(server)

    assert [p.file_path for p in _live_managed(server, "unfollowed-gone/")] == [
        "unfollowed-gone/keep.png"
    ]
    assert os.path.isfile(renamed)


def test_a_deletion_keeps_a_picture_renamed_to_its_legacy_thumbnail_name(server):
    """The scan never indexes a legacy thumbnail's name, so a picture renamed
    there is not followed, and its file stays. A file at a deleted picture's
    legacy thumbnail name stays too: it may be another tool's. The picture
    goes to the Scrapheap, which shows its cached thumbnail."""
    root = server.vault.image_root
    folder = os.path.join(root, "legacy-thumb-gone")
    a = _make_image(os.path.join(folder, "a.png"), (195, 1, 1))
    b = _make_image(os.path.join(folder, "b.png"), (195, 2, 2))
    c = os.path.join(folder, "c.webp")
    Image.new("RGB", (8, 8), color=(195, 3, 3)).save(c, format="WEBP")
    os.utime(c, (time.time() - 600, time.time() - 600))
    _make_image(os.path.join(folder, "keep.png"), (195, 4, 4))
    _run_root_scan(server)
    (renamed,) = ImageUtils.legacy_thumbnail_paths(root, "legacy-thumb-gone/a.png")
    (sibling,) = ImageUtils.legacy_thumbnail_paths(root, "legacy-thumb-gone/b.png")
    _make_image(sibling, (195, 5, 5))
    thumbnail = ImageUtils.get_thumbnail_path(root, "legacy-thumb-gone/b.png")
    _make_image(thumbnail, (195, 6, 6))

    os.remove(a)
    os.remove(b)
    os.rename(c, renamed)
    _run_root_scan(server)
    assert os.path.isfile(sibling)

    assert [p.file_path for p in _live_managed(server, "legacy-thumb-gone/")] == [
        "legacy-thumb-gone/keep.png"
    ]
    assert os.path.isfile(renamed)
    assert os.path.isfile(thumbnail)


def test_delete_forever_keeps_a_picture_renamed_to_its_render_name(server):
    """A file at a destroyed picture's render name may be another picture the
    owner renamed there; the picture's ordinary render still goes."""
    root = server.vault.image_root
    folder = os.path.join(root, "rnd-purged")
    _make_image(os.path.join(folder, "a.png"), (195, 1, 1))
    c = _make_image(os.path.join(folder, "c.png"), (195, 2, 2))
    _run_root_scan(server)
    a_id = {p.file_path: p.id for p in _managed(server, "rnd-purged/")}[
        "rnd-purged/a.png"
    ]
    renamed = os.path.join(folder, f"a{ORIENTED_CACHE_SUFFIX}.png")
    os.rename(c, renamed)
    _run_root_scan(server)
    render = ImageUtils.render_cache_path(
        root, "rnd-purged/a.png", WATERMARK_CACHE_SUFFIX
    )
    _make_image(render, (195, 9, 9))

    def _bin(session: Session):
        pic = session.get(Picture, a_id)
        pic.deleted = True
        pic.deleted_at = datetime.now(timezone.utc)
        session.add(pic)
        session.commit()

    server.vault.db.run_task(_bin)
    purge_scrapheap_pictures(server.vault, [a_id], include_protected=False)

    assert [p.file_path for p in _managed(server, "rnd-purged/")] == [
        f"rnd-purged/a{ORIENTED_CACHE_SUFFIX}.png"
    ]
    assert os.path.isfile(renamed)
    assert not os.path.exists(render)


def _file_removed(server, stored):
    """What the ledger says of the file of a purged row that named *stored*."""
    return server.vault.db.run_task(
        lambda s: s.exec(
            select(DeletedFileLog.file_removed).where(
                DeletedFileLog.path_sha == DeletedFileLog.hash_path(stored)
            )
        ).one()
    )


def test_delete_forever_keeps_a_file_another_row_names_in_other_capitals(
    server, monkeypatch
):
    """An older version could give one file two rows. The file belongs to the
    picture that stays, and goes with the last of them."""
    root = server.vault.image_root
    path = _make_image(os.path.join(root, "Doubled", "\u00c9t\u00e9.png"), (205, 1, 1))
    _run_root_scan(server)
    (kept,) = _managed(server, "Doubled/")
    double = "doubled/\u00e9t\u00e9.png"
    double_id = _insert_managed(server, double, pixel_sha=kept.pixel_sha)
    thumbnail = _make_image(ImageUtils.get_thumbnail_path(root, double), (205, 2, 2))
    (beside,) = ImageUtils.legacy_thumbnail_paths(root, kept.file_path)
    _make_image(beside, (205, 3, 3))
    _ignore_capitals(monkeypatch, root)

    _bin(server, double_id)
    purge_scrapheap_pictures(server.vault, [double_id], include_protected=False)

    assert [p.id for p in _managed(server, "Doubled/")] == [kept.id]
    assert os.path.isfile(path)
    assert not os.path.exists(thumbnail), "the purged row's own thumbnail goes"
    assert os.path.isfile(beside), "the thumbnail beside the kept picture stays"
    assert _file_removed(server, double) is False, "recorded as kept"

    _bin(server, kept.id)
    purge_scrapheap_pictures(server.vault, [kept.id], include_protected=False)
    assert not os.path.exists(path)


@pytest.mark.parametrize("unread", ["one.png", ""], ids=["file", "folder"])
def test_delete_forever_keeps_a_file_when_the_disk_cannot_say_whose_it_is(
    server, monkeypatch, unread
):
    """A network share can fail to answer for a moment. That says nothing about
    whether the two names are one file, so nothing may be removed on it."""
    root = server.vault.image_root
    folder = f"Unread-{unread or 'folder'}"
    path = _make_image(os.path.join(root, folder, "one.png"), (207, len(unread), 1))
    _run_root_scan(server)
    (kept,) = _managed(server, f"{folder}/")
    double = f"{folder.lower()}/ONE.png"
    double_id = _insert_managed(server, double, pixel_sha=kept.pixel_sha)
    _ignore_capitals(monkeypatch, root)
    silent = path if unread else os.path.dirname(path)
    stat, asked = os.stat, []

    def no_answer(name=".", *args, **kwargs):
        if name == silent:
            asked.append(name)
            raise OSError(errno.EIO, "Input/output error", name)
        return stat(name, *args, **kwargs)

    _bin(server, double_id)
    with monkeypatch.context() as disk:
        disk.setattr(os, "stat", no_answer)
        purge_scrapheap_pictures(server.vault, [double_id], include_protected=False)

    assert asked, "the purge asked the disk about the other name"
    assert os.path.isfile(path)
    assert _file_removed(server, double) is False, "recorded as kept"


def test_delete_forever_counts_a_file_that_is_gone_as_gone(server):
    """A remaining row may name a file that is gone too. There is nothing to
    keep for it, so the purge still records the file as removed."""
    _make_image(os.path.join(server.vault.image_root, "Gone", "other.png"), (208, 1, 1))
    _insert_managed(server, "Gone/one.png")
    double_id = _insert_managed(server, "gone/ONE.png")

    _bin(server, double_id)
    purge_scrapheap_pictures(server.vault, [double_id], include_protected=False)

    assert _file_removed(server, "gone/ONE.png") is True


def test_the_purge_compares_paths_with_either_separator(server):
    """An older row on Windows can hold ``\\`` where a newer one holds ``/``."""
    _insert_managed(server, "separators/X.png")
    double = "Separators\\x.png"
    plan = ScrapheapPurgePlan(removal_targets=[(1, double, False, None)])

    assert server.vault.db.run_task(other_spellings_in_session, plan) == {
        double: ["separators/X.png"]
    }


@pytest.mark.parametrize(
    "name", [f"a{WATERMARK_CACHE_SUFFIX}.png", "a_thumb.webp"], ids=["render", "thumb"]
)
def test_a_file_at_a_render_name_the_disk_cannot_read_is_kept(
    server, monkeypatch, name
):
    """No answer about a file at a render's name does not mean no picture is
    there, so the purge has to be told to keep it."""
    root = server.vault.image_root
    path = _make_image(os.path.join(root, "unread-render", name), (209, 1, 1))
    stat = os.stat

    def no_answer(asked=".", *args, **kwargs):
        if asked == path:
            raise OSError(errno.EIO, "Input/output error", asked)
        return stat(asked, *args, **kwargs)

    with monkeypatch.context() as disk:
        disk.setattr(os, "stat", no_answer)
        pictures = server.vault.db.run_task(
            pictures_at_renders, root, ["unread-render/a.png"]
        )

    assert pictures == {f"unread-render/{name}"}


@pytest.mark.parametrize(
    "names", [("X.png", "x.png"), ("A/x.png", "a/x.png")], ids=["file", "folder"]
)
def test_delete_forever_removes_each_of_two_hard_links(server, names):
    """Where capitals count, two hard links are one file under two names. Each
    name goes with its own picture, so nothing is left behind."""
    root = server.vault.image_root
    paths = [f"linked-{names[0][0]}/{name}" for name in names]
    links = [os.path.join(root, path) for path in paths]
    _make_image(links[0], (206, len(names[0]), 1))
    if os.path.exists(links[1]):
        pytest.skip("this disk ignores capitals")
    os.makedirs(os.path.dirname(links[1]), exist_ok=True)
    os.link(*links)
    _run_root_scan(server)
    ids = {p.file_path: p.id for p in _managed(server, "linked-")}
    assert set(paths) <= ids.keys()

    for path, left in zip(paths, ([links[1]], [])):
        _bin(server, ids[path])
        purge_scrapheap_pictures(server.vault, [ids[path]], False)
        assert [link for link in links if os.path.exists(link)] == left


def test_the_startup_cleanup_keeps_a_picture_renamed_to_its_render_name(server):
    """The owner deletes one picture and renames another to its render name
    while the server is stopped; the start-up cleanup drops both rows and
    keeps the renamed file."""
    root = server.vault.image_root
    folder = os.path.join(root, "rnd-startup")
    a = _make_image(os.path.join(folder, "a.png"), (200, 1, 1))
    c = _make_image(os.path.join(folder, "c.png"), (200, 2, 2))
    _run_root_scan(server)
    render = ImageUtils.render_cache_path(
        root, "rnd-startup/a.png", WATERMARK_CACHE_SUFFIX
    )
    _make_image(render, (200, 9, 9))
    renamed = os.path.join(folder, f"a{ORIENTED_CACHE_SUFFIX}.png")

    os.remove(a)
    os.rename(c, renamed)
    server._cleanup_missing_pictures()

    assert _managed(server, "rnd-startup/") == []
    assert os.path.isfile(renamed)
    assert not os.path.exists(render)


def test_a_freshly_written_file_is_left_to_its_writer(server):
    """PixlStash's own import writes the file, then the row. A scan in between
    must not claim the file; the owner's drop is picked up once it settles."""
    root = server.vault.image_root
    path = _make_image(os.path.join(root, "fresh", "f.png"), (3, 3, 3), settled=False)

    _run_root_scan(server)
    assert _managed(server, "fresh/") == []

    old = time.time() - 600
    os.utime(path, (old, old))
    _run_root_scan(server)
    assert [p.file_path for p in _managed(server, "fresh/")] == ["fresh/f.png"]


def test_a_file_dated_in_the_future_is_indexed(server, monkeypatch):
    """A camera with a wrong clock dates its files ahead. Wrong if the scan
    waits for that date instead of for the copy to settle."""
    monkeypatch.setattr(reference_folder_scan_task, "_ROOT_SETTLE_S", 0.0)
    path = _make_image(
        os.path.join(server.vault.image_root, "ahead", "f.png"), (4, 3, 3)
    )
    ahead = time.time() + 86400
    os.utime(path, (ahead, ahead))

    _run_root_scan(server)
    assert [p.file_path for p in _managed(server, "ahead/")] == ["ahead/f.png"]


def test_a_removal_waits_while_a_copy_is_still_settling(server):
    """Copy-then-delete across filesystems is a removal plus a young file; the
    row is kept so the next scan can pair them."""
    root = server.vault.image_root
    original = _make_image(os.path.join(root, "cp", "g.png"), (5, 6, 7))
    _run_root_scan(server)
    (pic,) = _managed(server, "cp/")

    with open(original, "rb") as fh:
        payload = fh.read()
    os.remove(original)
    with open(os.path.join(root, "cp", "g-copy.png"), "wb") as fh:
        fh.write(payload)  # fresh mtime: settling

    _run_root_scan(server)
    assert [p.id for p in _managed(server, "cp/")] == [pic.id]


def test_the_root_scan_never_indexes_what_pixlstash_writes_itself(server):
    root = server.vault.image_root
    for folder in (".pixlstash-thumbnails", ".staging", "snapshots", "tmp"):
        _make_image(os.path.join(root, folder, "internal.png"), (7, 8, 9))

    _run_root_scan(server)

    for folder in (".pixlstash-thumbnails", ".staging", "snapshots", "tmp"):
        assert _managed(server, f"{folder}/") == [], folder


def test_project_uploads_and_training_runs_are_never_the_owners_pictures(server):
    """Both hold PixlStash's own files in the library folder. A scan listed them
    as pictures, and deleting such a picture for good deleted the file."""
    root = server.vault.image_root
    run = "0123456789abcdef0123456789abcdef"
    upload = _make_image(os.path.join(root, "projects/3/attachments/u.png"), (70, 1, 1))
    sample = _make_image(os.path.join(root, f"training/{run}/probe/s.png"), (70, 2, 2))
    # The owner's own folders may carry the same names.
    owned = ["projects/3/mine.png", "training/2024/mine.png"]
    for shade, path in enumerate(owned):
        _make_image(os.path.join(root, path), (70, 3, shade))

    def found():
        return sorted(
            p.file_path
            for prefix in ("projects/", "training/")
            for p in _managed(server, prefix)
        )

    for top in ("projects", "training"):
        folder = os.path.join(root, top)
        read = FolderStructureRead(
            folder, exclude=commit_service.library_own_folders(root), in_library=True
        ).run()
        assert (read["folder_count"], read["picture_count"]) == (2, 1), top
        commit_service.local_import_pictures(server, folder, expected_pictures=1)
    assert found() == owned
    _run_root_scan(server)
    assert found() == owned

    # An older version already listed them: the row goes, the file stays.
    stale = [
        _insert_managed(
            server,
            os.path.relpath(path, root),
            deleted=True,
            deleted_at=datetime.now(timezone.utc),
        )
        for path in (upload, sample)
    ]
    purge_scrapheap_pictures(server.vault, stale, include_protected=False)
    assert found() == owned
    assert os.path.isfile(upload) and os.path.isfile(sample)


def test_a_picture_on_another_windows_drive_is_not_a_library_data_file(monkeypatch):
    """The purge asks this of reference pictures too, which may be on any drive."""
    monkeypatch.setattr(os.path, "relpath", ntpath.relpath)
    assert not in_library_data_folder("D:\\Photos\\a.png", "C:\\Library")


def test_the_root_scan_skips_the_picture_routes_cached_renders(server):
    root = server.vault.image_root
    _make_image(os.path.join(root, "renders", "a.png"), (90, 10, 10))
    # Distinct pixels, so no render can be taken for a copy of another file.
    for shade, suffix in enumerate(RENDER_CACHE_SUFFIXES):
        _make_image(os.path.join(root, "renders", f"a{suffix}.png"), (90, 20, shade))

    _run_root_scan(server)

    assert [p.file_path for p in _managed(server, "renders/")] == ["renders/a.png"]


def test_a_local_import_of_the_root_skips_the_cached_renders(server):
    root = server.vault.image_root
    _make_image(os.path.join(root, "imported", "a.png"), (93, 10, 10))
    _make_image(os.path.join(root, "imported", "a_oriented-v2.png"), (93, 20, 10))

    commit_service.local_import_pictures(
        server, os.path.join(root, "imported"), expected_pictures=1
    )

    assert [p.file_path for p in _managed(server, "imported/")] == ["imported/a.png"]


def test_a_local_import_takes_a_render_name_with_no_picture_beside_it(server):
    """An unversioned render suffix also ends ordinary names, so a file with
    one is a render only beside the picture it renders."""
    root = server.vault.image_root
    _make_image(os.path.join(root, "owners", "a.png"), (95, 10, 10))
    _make_image(os.path.join(root, "owners", "a_oriented.png"), (95, 20, 10))
    _make_image(os.path.join(root, "owners", "beach_oriented.png"), (95, 30, 10))

    commit_service.local_import_pictures(
        server, os.path.join(root, "owners"), expected_pictures=2
    )

    assert sorted(p.file_path for p in _managed(server, "owners/")) == [
        "owners/a.png",
        "owners/beach_oriented.png",
    ]


def test_a_render_named_file_in_a_reference_folder_is_indexed(server):
    """Renders are cached in the library's own folder only, so in a reference
    folder a file with a render's name is the owner's."""
    folder_dir = os.path.join(os.path.dirname(server.vault.image_root), "refs")
    path = _make_image(os.path.join(folder_dir, "b_watermarked.png"), (91, 10, 10))

    def _add(session: Session):
        folder = ReferenceFolder(folder=folder_dir, label="refs", status="active")
        session.add(folder)
        session.commit()
        return folder.id

    def _drop(session: Session):
        session.exec(delete(Picture).where(Picture.reference_folder_id == folder_id))
        session.exec(delete(ReferenceFolder).where(ReferenceFolder.id == folder_id))
        session.commit()

    folder_id = server.vault.db.run_task(_add)
    try:
        ReferenceFolderScanTask(
            database=server.vault.db,
            folder_id=folder_id,
            folder_path=folder_dir,
            resolved_path=folder_dir,
        )._run_task()

        indexed = server.vault.db.run_task(
            lambda s: s.exec(
                select(Picture.file_path).where(
                    Picture.reference_folder_id == folder_id
                )
            ).all()
        )
    finally:
        # The module shares one server, and its purge-sweep test needs every
        # picture to be root-owned.
        server.vault.db.run_task(_drop)
    assert indexed == [path]


def test_a_cached_render_indexed_as_a_picture_keeps_its_row(server):
    """A row at a render's name is a picture: the scan skips only renders
    nobody indexed, so the row and its tags stay."""
    root = server.vault.image_root
    _make_image(os.path.join(root, "kept", "c.png"), (92, 10, 10))
    _make_image(os.path.join(root, "kept", "c_watermarked.png"), (92, 20, 10))
    render_id = _insert_managed(
        server, "kept/c_watermarked.png", pixel_sha="kept-render", size_bytes=1
    )

    _run_root_scan(server)

    assert [p.file_path for p in _managed(server, "kept/")] == [
        "kept/c_watermarked.png",
        "kept/c.png",
    ]
    assert _managed(server, "kept/")[0].id == render_id


def test_a_picture_renamed_to_a_render_name_keeps_its_row(server):
    root = server.vault.image_root
    original = _make_image(os.path.join(root, "rnr", "a.png"), (94, 10, 10))
    _run_root_scan(server)
    (pic,) = _managed(server, "rnr/")
    _tag(server, pic.id, "portrait")

    os.rename(original, os.path.join(root, "rnr", "a_watermarked.png"))
    result = _run_root_scan(server)

    assert pic.id in result["moved_picture_ids"]
    (after,) = _managed(server, "rnr/")
    assert after.id == pic.id
    assert after.file_path == "rnr/a_watermarked.png"
    assert _tags(server, pic.id) == ["portrait"]


def test_an_owner_move_in_a_laid_out_root_is_queued_for_review(server):
    root = server.vault.image_root

    def _lay_out(session: Session):
        settings = session.exec(select(LibrarySettings)).first()
        if settings is None:
            settings = LibrarySettings()
        settings.layout = format_layout(DEFAULT_LAYOUT)
        session.add(settings)
        session.add(Character(name="Mira"))
        session.commit()

    server.vault.db.run_task(_lay_out)
    original = _make_image(os.path.join(root, "Unassigned", "c.png"), (9, 9, 9))
    _run_root_scan(server)
    (pic,) = _managed(server, "Unassigned/c.png")

    os.makedirs(os.path.join(root, "Mira"), exist_ok=True)
    os.rename(original, os.path.join(root, "Mira", "c.png"))
    result = _run_root_scan(server)

    assert pic.id in result["external_moved_picture_ids"]
    assert pic.id in result["external_moves_queued_for_review"]
    reviews = server.vault.db.run_task(
        lambda s: s.exec(
            select(ExternalMoveReview).where(ExternalMoveReview.picture_id == pic.id)
        ).all()
    )
    assert [(r.old_path, r.new_path) for r in reviews] == [
        ("Unassigned/c.png", "Mira/c.png")
    ], "queued in the stored (relative) form"
    # And the queue can read it: the root is found through image_root, and
    # the folder Mira names a person the picture is not yet a member of.
    summary = server.vault.db.run_task(
        move_reconciliation_service.pending_summary_in_session, root
    )
    queued = [
        entry
        for bucket in summary.values()
        for entry in bucket
        if entry["picture_id"] == pic.id
    ]
    assert len(queued) == 1, summary
    assert any(a["name"] == "Mira" for a in queued[0]["additions"]), queued[0]


def test_the_finder_hands_out_the_root_scan_once_per_interval(server):
    finder = ReferenceFolderScanFinder(
        database=server.vault.db,
        path_mapper=PathMapper(),
        image_root=server.vault.image_root,
    )
    assert finder.root_scan_complete() is False

    task = finder.find_task()
    assert task is not None and task.params["folder_id"] is None
    assert finder.find_task() is None, "not again inside the rescan interval"

    finder.mark_root_due()
    assert finder.find_task() is not None, "a filesystem event makes it due"

    finder._note_root_scanned()
    assert finder.root_scan_complete() is True


def test_the_purge_sweep_waits_for_the_first_root_scan():
    assert MissingFilePurgeFinder(None, is_ready=lambda: False).find_task() is None
    assert (
        ReferenceFolderScanFinder(
            None, PathMapper(), image_root=None
        ).root_scan_complete()
        is True
    ), "no root to scan means nothing to wait for"


def test_the_root_scan_marks_itself_complete_when_it_finishes(server):
    seen = []
    root = server.vault.image_root
    ReferenceFolderScanTask(
        database=server.vault.db,
        folder_id=None,
        folder_path=root,
        resolved_path=root,
        on_root_scanned=lambda: seen.append(time.time()),
    )._run_task()
    assert len(seen) == 1


def _settle_root(root):
    """Backdate every file under *root* past the settle window, so the scan's
    copy-in-flight deferral is not what a test is accidentally measuring."""
    old = time.time() - 600
    for base, _dirs, files in os.walk(root):
        for name in files:
            # The server's own background work (a snapshot's temporary copy)
            # creates and removes files under the root while this walks it.
            try:
                os.utime(os.path.join(base, name), (old, old))
            except FileNotFoundError:
                continue


def _insert_managed(server, relative_path, **columns):
    """A managed Picture row at *relative_path*, inserted directly."""

    def _add(session: Session):
        pic = Picture(file_path=relative_path, reference_folder_id=None, **columns)
        session.add(pic)
        session.commit()
        session.refresh(pic)
        return pic.id

    return server.vault.db.run_task(_add)


def _update_picture(server, picture_id, **columns):
    def _set(session: Session):
        pic = session.get(Picture, picture_id)
        for name, value in columns.items():
            setattr(pic, name, value)
        session.add(pic)
        session.commit()

    server.vault.db.run_task(_set)


def test_an_empty_root_is_not_read_as_a_deleted_library(server):
    """An unmounted drive is an empty directory that exists and is readable -
    Vault.__init__ creates the mount point - so a scan that finds nothing must
    not conclude the owner deleted everything."""
    root = server.vault.image_root
    _make_image(os.path.join(root, "mount", "m.png"), (11, 12, 13))
    _run_root_scan(server)
    (pic,) = _managed(server, "mount/")

    with tempfile.TemporaryDirectory() as empty_root:
        result = ReferenceFolderScanTask(
            database=server.vault.db,
            folder_id=None,
            folder_path=empty_root,
            resolved_path=empty_root,
        )._run_task()

    assert result["removed_count"] == 0, "nothing was scanned, so nothing is gone"
    assert [p.id for p in _managed(server, "mount/")] == [pic.id]


def test_rows_under_a_folder_the_scan_never_entered_are_kept(server):
    """`snapshots/` and `tmp/` are pruned, and so are dot-folders. A row whose
    file lies under one was never looked for; its absence from the listing is a
    question nobody asked, not a deletion."""
    root = server.vault.image_root
    kept = {}
    for folder in ("snapshots", "tmp", ".hidden"):
        relative = f"{folder}/kept.png"
        _make_image(os.path.join(root, folder, "kept.png"), (21, 22, 23))
        kept[relative] = _insert_managed(
            server, relative, pixel_sha=f"kept-{folder}", size_bytes=1
        )
    _settle_root(root)

    _run_root_scan(server)

    for relative, picture_id in kept.items():
        assert [p.id for p in _managed(server, relative)] == [picture_id], relative


def test_a_link_in_the_root_whose_target_is_outside_is_indexed_as_before(
    server, tmp_path
):
    """The owner's own on-disk links are indexed, as on HEAD: a link inside the
    library folder whose target is elsewhere is a picture of this folder."""
    root = server.vault.image_root
    outside = _make_image(str(tmp_path / "elsewhere" / "private.png"), (1, 2, 3))
    link_dir = os.path.join(root, "fs4-link")
    _make_image(os.path.join(link_dir, "ordinary.png"), (10, 20, 30))
    os.symlink(outside, os.path.join(link_dir, "linked.png"))
    try:
        _run_root_scan(server)
        indexed = sorted(p.file_path for p in _managed(server, "fs4-link/"))
    finally:
        shutil.rmtree(link_dir, ignore_errors=True)

    assert indexed == ["fs4-link/linked.png", "fs4-link/ordinary.png"]


def test_a_gif_in_the_root_is_indexed_and_kept(server):
    """Import accepts GIF and TIFF; a scan that did not list them hard-deleted
    every such row on boot (#1349)."""
    root = server.vault.image_root
    for name, fmt in (("a.gif", "GIF"), ("b.tiff", "TIFF")):
        path = os.path.join(root, "anim", name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        Image.new("RGB", (8, 8), color=(40, 50, 60)).save(path, format=fmt)
    _settle_root(root)

    _run_root_scan(server)
    first = [(p.id, p.file_path) for p in _managed(server, "anim/")]
    _run_root_scan(server)

    assert first == [(first[0][0], "anim/a.gif"), (first[1][0], "anim/b.tiff")]
    assert [(p.id, p.file_path) for p in _managed(server, "anim/")] == first


def test_unsupported_file_row_is_kept_until_file_is_deleted(server):
    root = server.vault.image_root
    keeper = _make_image(os.path.join(root, "odd", "keep.png"), (31, 32, 33))
    legacy_path = _make_image(os.path.join(root, "odd", "photo.tga"), (34, 35, 36))
    picture_id = _insert_managed(
        server, "odd/photo.tga", pixel_sha="odd-tga", size_bytes=1
    )

    _run_root_scan(server)

    assert [p.id for p in _managed(server, "odd/photo.tga")] == [picture_id]

    # Unsupported files are not discovered by the walk, but their row is only
    # protected while the file is actually still present. Keep another supported
    # file so the empty-library safeguard is not what preserves the stale row.
    os.remove(legacy_path)
    _settle_root(root)
    _run_root_scan(server)

    assert _live_managed(server, "odd/photo.tga") == []
    assert os.path.isfile(keeper)


def test_a_move_pixlstash_recorded_is_repointed_not_deleted(server):
    """LayoutMoveTask journals the pair before it renames anything. A scan that
    lands inside that window sees a vanished path; with an identical file
    elsewhere in the root, hash pairing refuses, and without the journal the row
    (tags, sets, score) is hard-deleted just before the engine repoints it."""
    root = server.vault.image_root
    original = _make_image(os.path.join(root, "jrn", "a.png"), (31, 32, 33))
    twin = os.path.join(root, "jrn", "twin.png")
    with open(original, "rb") as fh:
        payload = fh.read()
    with open(twin, "wb") as fh:
        fh.write(payload)
    old = time.time() - 600
    os.utime(twin, (old, old))
    _run_root_scan(server)
    moving = next(p for p in _managed(server, "jrn/") if p.file_path == "jrn/a.png")
    _tag(server, moving.id, "keepme")

    renamed = os.path.join(root, "jrn", "a2.png")
    os.rename(original, renamed)

    def _journal(session: Session):
        session.add(
            PictureMove(
                picture_id=moving.id,
                old_path="jrn/a.png",
                new_path="jrn/a2.png",
                moved_at=datetime.now(timezone.utc),
            )
        )
        session.commit()

    server.vault.db.run_task(_journal)
    _settle_root(root)

    result = _run_root_scan(server)

    assert moving.id not in result["moved_picture_ids"], (
        "the twin makes hash pairing refuse"
    )
    after = _managed(server, "jrn/")
    assert sorted(p.file_path for p in after) == ["jrn/a2.png", "jrn/twin.png"], (
        "the journal says PixlStash moved it: repointed, not deleted and "
        "re-imported as a second row"
    )
    assert next(p for p in after if p.file_path == "jrn/a2.png").id == moving.id
    assert _tags(server, moving.id) == ["keepme"]
    # Our own move landing. Queueing a review here would have Phase 5 undo
    # Phase 4b's own write, which is what the journal exists to prevent.
    reviews = server.vault.db.run_task(
        lambda s: s.exec(
            select(ExternalMoveReview).where(ExternalMoveReview.picture_id == moving.id)
        ).all()
    )
    assert reviews == []


def test_an_owner_move_back_the_journal_catches_is_still_queued_for_review(server):
    """The same journal fallback, entered from the other end.

    Hash pairing refuses (a twin), so the move-pairing block queues nothing and
    the vanished path falls through to the journal check this scan shares with
    ``MissingFilePurgeTask``. The file is back at the row's ``old_path``, which
    is the owner undoing what PixlStash filed - repointing it and stopping is
    what loses the reconciliation for good, because the next scan then sees no
    move to follow.
    """
    root = server.vault.image_root

    def _lay_out(session: Session):
        settings = session.exec(select(LibrarySettings)).first()
        if settings is None:
            settings = LibrarySettings()
        settings.layout = format_layout(DEFAULT_LAYOUT)
        session.add(settings)
        if (
            session.exec(select(Character).where(Character.name == "Mira")).first()
            is None
        ):
            session.add(Character(name="Mira"))
        session.commit()

    server.vault.db.run_task(_lay_out)
    filed = _make_image(os.path.join(root, "Mira", "back.png"), (51, 52, 53))
    twin = os.path.join(root, "Mira", "back_twin.png")
    with open(filed, "rb") as fh:
        payload = fh.read()
    with open(twin, "wb") as fh:
        fh.write(payload)
    old = time.time() - 600
    os.utime(twin, (old, old))
    _run_root_scan(server)
    moved = next(p for p in _managed(server, "Mira/") if p.file_path == "Mira/back.png")

    # PixlStash filed it there itself; the owner drags it back out.
    def _journal(session: Session):
        session.add(
            PictureMove(
                picture_id=moved.id,
                old_path="Unassigned/back.png",
                new_path="Mira/back.png",
                moved_at=datetime.now(timezone.utc),
            )
        )
        session.commit()

    server.vault.db.run_task(_journal)
    os.makedirs(os.path.join(root, "Unassigned"), exist_ok=True)
    os.rename(filed, os.path.join(root, "Unassigned", "back.png"))
    _settle_root(root)

    result = _run_root_scan(server)

    assert moved.id not in result["moved_picture_ids"], (
        "the twin makes hash pairing refuse, so this reaches the journal check"
    )
    assert (
        server.vault.db.run_task(lambda s: s.get(Picture, moved.id)).file_path
        == "Unassigned/back.png"
    ), "repointed rather than deleted and re-imported"
    reviews = server.vault.db.run_task(
        lambda s: s.exec(
            select(ExternalMoveReview).where(ExternalMoveReview.picture_id == moved.id)
        ).all()
    )
    assert [(r.old_path, r.new_path) for r in reviews] == [
        ("Mira/back.png", "Unassigned/back.png")
    ], "the owner's move must reach the review queue, not only the repoint"


def test_one_unhashed_scrapheap_row_does_not_block_every_rename(server):
    """MissingPixelShaFinder skips deleted rows, so a scrapheap row with a NULL
    pixel_sha never gets one. Refusing every move while any unhashed file sits
    in the root would make that permanent, for the whole library."""
    root = server.vault.image_root
    stray = _make_image(os.path.join(root, "unh", "stray.png"), (41, 42, 43))
    original = _make_image(os.path.join(root, "unh", "m.png"), (44, 45, 46))
    Image.new("RGB", (64, 64), color=(41, 42, 43)).save(stray, format="PNG")
    old = time.time() - 600
    os.utime(stray, (old, old))
    assert os.path.getsize(stray) != os.path.getsize(original), "distinct sizes"
    _run_root_scan(server)
    scrapped = next(
        p for p in _managed(server, "unh/") if p.file_path.endswith("stray.png")
    )
    moving = next(p for p in _managed(server, "unh/") if p.file_path.endswith("m.png"))
    # A scrapheap row whose file is still on disk and whose hash will never be
    # backfilled: exactly the row that used to freeze move-following for good.
    _update_picture(server, scrapped.id, deleted=True, pixel_sha=None)

    os.rename(original, os.path.join(root, "unh", "m2.png"))
    _settle_root(root)
    result = _run_root_scan(server)

    assert moving.id in result["moved_picture_ids"]
    after = _managed(server, "unh/")
    assert {p.id for p in after} == {moving.id, scrapped.id}, "nothing re-imported"
    assert next(p for p in after if p.id == moving.id).file_path == "unh/m2.png"


def test_the_purge_sweep_leaves_root_owned_rows_to_the_scan(server):
    """The gate is not a one-shot: once a root scan owns the root, the hourly
    sweep must never delete a root-owned row, or it races the scan's deferral
    and writes file_removed=True on a file the owner only renamed."""
    root = server.vault.image_root
    _make_image(os.path.join(root, "swp", "s.png"), (51, 52, 53))
    _run_root_scan(server)
    assert _managed(server, "swp/")

    db = server.vault.db
    assert MissingFilePurgeFinder(db).find_task() is not None, (
        "without a root scan the sweep is still the only reader"
    )
    assert MissingFilePurgeFinder(db, is_ready=lambda: True).find_task() is None, (
        "every picture here is root-owned, so the sweep has nothing to do"
    )
