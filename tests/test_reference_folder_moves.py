"""The reference-folder scan follows a file moved inside the folder.

A move is one path disappearing and another appearing in the same scan pass.
Handled as a removal plus an import it costs the picture id, and with it the
tags, score, faces and set/stack membership hanging off it, so reorganizing
your own folders used to wipe everything PixlStash had added. The scan now
matches the two halves by pixel hash and updates ``file_path`` instead.

Ambiguous matches are deliberately not followed: identical pixels at several
paths are copies whose rows can differ, and guessing would move one picture's
work onto another picture's file.
"""

import os
import shutil
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlmodel import Session, select

from pixlstash.db_models import (
    DeletedFileLog,
    Picture,
    PictureProjectMember,
    PictureSet,
    PictureSetMember,
    Project,
    ReferenceFolder,
    ReferenceFolderStatus,
    Tag,
)
from pixlstash.db_models.external_move_review import ExternalMoveReview
from pixlstash.db_models.operation import Operation
from pixlstash.server import Server
from pixlstash.services.scrapheap_service import file_location_is_unreachable
from pixlstash.services import move_reconciliation_service
from pixlstash.services.scrapheap_service import remove_picture_files
from pixlstash.task_runner import TaskCancelledError
from pixlstash.utils.image_processing.image_utils import (
    ORIENTED_CACHE_SUFFIX,
    ImageUtils,
)
from pixlstash.utils.library_layout import DEFAULT_LAYOUT, format_layout
from pixlstash.tasks import TaskType, reference_folder_scan_task
from pixlstash.tasks.missing_file_purge_task import MissingFilePurgeTask
from pixlstash.tasks.reference_folder_scan_task import ReferenceFolderScanTask
from tests.utils import named_pipe

# ``Server.__init__`` calls ``vault.start()``, so the planner is live for the
# whole life of a module-scoped server and its sweeps land *inside* these tests
# rather than sitting in the long backoff a freshly built per-test vault had.
# Each of these owns something a test here writes by hand or asserts on:
_CONFLICTING_FINDERS = (
    # ThumbnailGenerationTask selects on ``thumbnail_width IS NULL`` and writes
    # the regenerated bitmap's dimensions back, so it can both repopulate a row
    # this module expects to stay blank and re-render a bitmap whose absence is
    # being asserted. Same reasoning as tests/test_inline_rotate.py.
    TaskType.THUMBNAIL_GENERATION,
    # ReferenceFolderScanFinder scans the same folders these tests scan by hand.
    # A sweep between ``_make_folder`` and ``_run_scan`` imports the files first,
    # and the manual scan then imports them again: duplicate rows for one path,
    # which breaks ``len(...) == 1`` and strands the curated row at the dead path
    # because ``existing_by_path`` keeps only the last row per file_path.
    TaskType.REFERENCE_FOLDER_SCAN,
    # MissingFilePurgeTask deletes any picture whose file is absent. Between the
    # ``os.rename`` and the scan that follows it, the moved picture is exactly
    # that, so the sweep destroys the row under test.
    TaskType.MISSING_FILE_PURGE,
    # TagTask deletes a picture's existing Tag rows before writing its own, so a
    # sweep landing after ``_tag`` removes the seeded label ``_tags`` asserts on.
    TaskType.TAGGER,
)


@pytest.fixture(scope="module")
def server():
    with tempfile.TemporaryDirectory() as temp_dir:
        config_path = os.path.join(temp_dir, "server-config.json")
        with Server(config_path) as srv:
            # Kept, not dropped: the share-link tests below take a task from
            # the vault's own finder, so they exercise the wiring it is built
            # with.
            srv.detached_finders = {
                task_type: srv.vault._planner_work_finders.pop(task_type)
                for task_type in _CONFLICTING_FINDERS
            }
            # detach_finders() edits the planner's structures under its own lock,
            # so this is safe against the loop thread running right now.
            srv.vault._work_planner.detach_finders(_CONFLICTING_FINDERS)
            # The scan finder has a folder watched, and a file changed in a
            # watched folder makes that folder due. A later test would then be
            # handed the scan of an earlier test's folder.
            srv.vault._ref_folder_watcher.stop()
            srv.vault._ref_folder_watcher = None
            yield srv


def _make_folder(server, folder_dir, layout=None):
    """Register a reference folder that the background scanner will leave alone.

    ``ReferenceFolderScanFinder`` selects on ``last_scanned``, not on status: a
    row with NULL there is due for a scan *immediately*, and every folder in the
    database is a candidate. So between this insert and the first ``_run_scan``
    the planner is free to scan the same folder concurrently, and both passes
    import the same files - the CI gate failed on exactly that, twice, with
    ``assert 2 == 1`` and ``assert 4 == 2``: every row doubled.

    Stamping ``last_scanned`` now puts the folder outside the finder's rescan
    interval from the moment it exists, which closes the window by construction
    rather than by relying on the finder staying detached. That matters because
    the detachment is done once against the vault the fixture saw, and a vault
    can be rebuilt underneath it (``library_switch_service`` assigns a freshly
    built one, with every finder re-attached). The scan task itself re-stamps
    the column when it completes, so later scans stay outside the interval too.
    """
    os.makedirs(folder_dir, exist_ok=True)

    def _insert(session: Session):
        folder = ReferenceFolder(
            folder=folder_dir,
            label="refs",
            status="active",
            last_scanned=time.time(),
            layout=layout,
        )
        session.add(folder)
        session.commit()
        session.refresh(folder)
        return folder.id

    return server.vault.db.run_task(_insert)


def _make_image(path, color, size=8, *, settled=True):
    """A flat image at ``path``. ``size`` is the square edge in pixels.

    A large flat BMP is how a sampled-hash collision is produced on purpose: the
    format is uncompressed, so the file is far past the 128 KiB sampling
    threshold and every sampled window is the same repeated pixel.

    Backdated past the scan's settle window unless ``settled=False``: a fresh
    file is left to whoever is writing it.
    """
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fmt = "BMP" if path.lower().endswith(".bmp") else "PNG"
    Image.new("RGB", (size, size), color=color).save(path, format=fmt)
    if settled:
        old = time.time() - 600
        os.utime(path, (old, old))
    return path


def _run_scan(server, folder_id, folder_dir, database=None, revoke_removed=None):
    task = ReferenceFolderScanTask(
        database=database or server.vault.db,
        folder_id=folder_id,
        folder_path=folder_dir,
        resolved_path=folder_dir,
        revoke_removed=revoke_removed,
    )
    return task._run_task()


def _pictures(server, folder_dir):
    """Every picture indexed under this test's folder, newest id last.

    Scoped by path rather than by ``reference_folder_id`` because each test
    makes its own folder row against the shared module server, so a query by
    folder id would still have to be told which id, and the path each test
    already owns says it directly. ``tmp_path`` is per-test, so the prefix
    cannot collide with another test in this module.
    """
    return server.vault.db.run_task(
        lambda s: list(
            s.exec(
                select(Picture)
                .where(Picture.file_path.startswith(folder_dir))
                .order_by(Picture.id)
            ).all()
        )
    )


def _live(server, folder_dir):
    """The pictures under this test's folder that are not in the Scrapheap.

    A picture whose file vanished goes to the Scrapheap rather than being
    deleted, so its row is still among ``_pictures``.
    """
    return [p for p in _pictures(server, folder_dir) if not p.deleted]


def _tag(server, picture_id, tag):
    def _add(session: Session):
        session.add(Tag(picture_id=picture_id, tag=tag))
        session.commit()

    server.vault.db.run_task(_add)


def _mark(server, picture_id, marker):
    """Stamp a field the scan never writes, so a re-imported row is detectable.

    SQLite reuses free rowids, so a deleted-and-re-added picture can come back
    with the same id: an id assertion alone would pass for the very behaviour
    these tests exist to catch. A marker only the test writes cannot survive a
    re-import.
    """

    def _update(session: Session):
        pic = session.get(Picture, picture_id)
        pic.description = marker
        session.add(pic)
        session.commit()

    server.vault.db.run_task(_update)


def _tags(server, picture_id):
    rows = server.vault.db.run_task(
        lambda s: s.exec(select(Tag).where(Tag.picture_id == picture_id)).all()
    )
    return sorted(t.tag for t in rows if not t.tag.startswith("__"))


def _curate(server, picture_id, set_name):
    """Give a picture what losing its row would cost: a tag, a score, a set."""
    _tag(server, picture_id, "mira")
    _mark(server, picture_id, "keepme")

    def _add(session: Session):
        pic = session.get(Picture, picture_id)
        pic.score = 4
        session.add(pic)
        picture_set = PictureSet(name=set_name)
        session.add(picture_set)
        session.commit()
        session.add(PictureSetMember(set_id=picture_set.id, picture_id=picture_id))
        session.commit()
        return picture_set.id

    return server.vault.db.run_task(_add)


def _curation(server, picture_id):
    """The row's path and what ``_curate`` gave it; ``None`` once the row is gone."""

    def _read(session: Session):
        pic = session.get(Picture, picture_id)
        if pic is None:
            return None
        members = session.exec(
            select(PictureSetMember).where(PictureSetMember.picture_id == picture_id)
        ).all()
        return {
            "file_path": pic.file_path,
            "reference_folder_id": pic.reference_folder_id,
            "description": pic.description,
            "score": pic.score,
            "set_ids": sorted(m.set_id for m in members),
        }

    state = server.vault.db.run_task(_read)
    if state is not None:
        state["tags"] = _tags(server, picture_id)
    return state


def _repoint(server, picture_id, file_path, folder_id):
    """Write what the move-pictures route writes once it has moved the file."""

    def _update(session: Session):
        pic = session.get(Picture, picture_id)
        pic.file_path = file_path
        pic.reference_folder_id = folder_id
        pic.original_file_name = os.path.basename(file_path)
        session.add(pic)
        session.commit()

    server.vault.db.run_task(_update)


def _ledger_rows(server, file_path):
    """Deletion-ledger rows recorded for ``file_path``."""
    path_sha = DeletedFileLog.hash_path(file_path)
    return server.vault.db.run_task(
        lambda s: s.exec(
            select(DeletedFileLog).where(DeletedFileLog.path_sha == path_sha)
        ).all()
    )


class _WriteBetween:
    """Lands another write between a sweep's read and its own write.

    The scan and the purge sweep both read rows, judge them against the disk,
    and only then queue the write that acts on the judgement. Whatever the
    library commits in between, such as the move-pictures route, lands on a
    row that has already been judged. Handed to the task as its database, this
    makes that window deterministic: when the task submits the database
    callback named ``callback_name``, a write or a read, ``before`` runs first.
    """

    def __init__(self, db, callback_name, before):
        self._db = db
        self._callback_name = callback_name
        self._before = before
        self.fired = False

    def __getattr__(self, name):
        return getattr(self._db, name)

    def _run_before(self, func):
        if not self.fired and getattr(func, "__name__", None) == self._callback_name:
            self.fired = True
            self._before()

    def run_task(self, func, *args, **kwargs):
        self._run_before(func)
        return self._db.run_task(func, *args, **kwargs)

    def run_immediate_read_task(self, func, *args, **kwargs):
        self._run_before(func)
        return self._db.run_immediate_read_task(func, *args, **kwargs)


def test_a_new_file_is_indexed_once_it_has_settled(server, tmp_path):
    """A file written moments ago may still be being copied in, and a row made
    from it keeps a hash and size that match nothing once the copy completes,
    so its next rename finds no pair and costs its tags. Wrong if a scan indexes
    a file younger than the settle window, or if the first scan after that
    window does not."""
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    path = _make_image(
        os.path.join(folder_dir, "arriving.png"), (10, 20, 30), settled=False
    )

    _run_scan(server, folder_id, folder_dir)
    assert _pictures(server, folder_dir) == []

    old = time.time() - 600
    os.utime(path, (old, old))
    _run_scan(server, folder_id, folder_dir)
    assert [p.file_path for p in _pictures(server, folder_dir)] == [path]


def test_the_first_scan_indexes_a_file_still_settling(server, tmp_path):
    """A folder mapping is applied to what the first scan indexed. Wrong if that
    scan leaves a young file for later: it would miss its project and tags."""
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    path = _make_image(
        os.path.join(folder_dir, "young.png"), (10, 20, 30), settled=False
    )

    def _never_scanned(session: Session):
        session.get(ReferenceFolder, folder_id).last_scanned = None
        session.commit()

    server.vault.db.run_task(_never_scanned)
    _run_scan(server, folder_id, folder_dir)
    assert [p.file_path for p in _pictures(server, folder_dir)] == [path]


def test_a_file_that_settles_during_the_scan_is_picked_up_next(
    server, tmp_path, monkeypatch
):
    """The scan leaves a young file for the rescan its last write wakes. Wrong if
    a wake that comes while the scan still runs is lost under the scan's own
    stamp: the picture then stays out of the library for the five minutes until
    the routine rescan."""
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    path = _make_image(
        os.path.join(folder_dir, "arriving.png"), (10, 20, 30), settled=False
    )
    match_moved_paths = ReferenceFolderScanTask._match_moved_paths

    def _settle_and_wake(*args):
        # A slow scan: the quiet time passes, and the watcher calls in.
        old = time.time() - 600
        os.utime(path, (old, old))
        server.vault._on_reference_folder_fs_changed(folder_id)
        return match_moved_paths(*args)

    with monkeypatch.context() as slow_scan:
        slow_scan.setattr(
            ReferenceFolderScanTask, "_match_moved_paths", _settle_and_wake
        )
        _run_scan(server, folder_id, folder_dir)
    assert _pictures(server, folder_dir) == []

    due = server.detached_finders[TaskType.REFERENCE_FOLDER_SCAN].find_task()
    assert due is not None, "the wake was lost, so no scan is due"
    assert due.params["folder_id"] == folder_id
    due._run_task()
    assert [p.file_path for p in _pictures(server, folder_dir)] == [path]


def test_a_new_file_dated_in_the_future_is_indexed(server, tmp_path, monkeypatch):
    """A camera with a wrong clock dates its files ahead. Wrong if the scan
    waits for that date instead of for the copy to settle."""
    monkeypatch.setattr(reference_folder_scan_task, "_DEBOUNCE_S", 0.0)
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    path = _make_image(os.path.join(folder_dir, "ahead.png"), (10, 20, 30))
    ahead = time.time() + 86400
    os.utime(path, (ahead, ahead))

    _run_scan(server, folder_id, folder_dir)
    assert [p.file_path for p in _pictures(server, folder_dir)] == [path]


def test_moved_file_keeps_its_picture(server, tmp_path):
    """Moving a file into a subfolder must not cost the row or its tags."""
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    original = _make_image(os.path.join(folder_dir, "mira_042.png"), (10, 20, 30))

    _run_scan(server, folder_id, folder_dir)
    indexed = _pictures(server, folder_dir)
    assert [os.path.basename(p.file_path) for p in indexed] == ["mira_042.png"]
    picture_id = indexed[0].id
    thumb_width = indexed[0].thumbnail_width
    assert thumb_width is not None, "the import must have rendered a thumbnail"
    _tag(server, picture_id, "mira")
    _mark(server, picture_id, "keepme")

    # Renamed as well as relocated, so the basename genuinely changes: the
    # download name is taken from it, and the explicit move route resets it too.
    moved_to = os.path.join(folder_dir, "Characters", "Mira", "final", "final_042.png")
    os.makedirs(os.path.dirname(moved_to), exist_ok=True)
    os.rename(original, moved_to)

    _run_scan(server, folder_id, folder_dir)

    after = _pictures(server, folder_dir)
    assert len(after) == 1, "a move must not leave a second row behind"
    assert after[0].description == "keepme", "the row itself must survive the move"
    assert after[0].id == picture_id
    assert after[0].file_path == moved_to
    assert _tags(server, picture_id) == ["mira"]
    # The thumbnail lives at sha256(file_path), so it has to travel with the
    # file. Nothing sweeps .ref_thumbs by anything but a row's current
    # file_path, so a bitmap left at the old name would never be collected.
    image_root = server.vault.db.image_root
    assert not os.path.exists(ImageUtils.get_thumbnail_path(image_root, original)), (
        "the bitmap at the old path-derived name would be an unreachable orphan"
    )
    assert os.path.exists(ImageUtils.get_thumbnail_path(image_root, moved_to))
    assert after[0].thumbnail_width == thumb_width, (
        "the bitmap was carried, so it must not be blanked for re-rendering"
    )
    assert after[0].original_file_name == "final_042.png", (
        "a renamed file must not keep downloading under its old name"
    )


def test_a_file_saved_over_after_indexing_keeps_its_picture_when_moved(
    server, monkeypatch, tmp_path
):
    """A move is paired by the stored hash and size, so the scan after the
    watcher reports an edited file stores that file's new hash, and the
    file's next move is still followed."""
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    original = _make_image(os.path.join(folder_dir, "edited.png"), (10, 20, 30))
    _run_scan(server, folder_id, folder_dir)
    [indexed] = _pictures(server, folder_dir)
    _mark(server, indexed.id, "keepme")

    _make_image(original, (200, 40, 90), size=64)
    finder = server.detached_finders[TaskType.REFERENCE_FOLDER_SCAN]
    monkeypatch.setitem(
        server.vault._planner_work_finders, TaskType.REFERENCE_FOLDER_SCAN, finder
    )
    server.vault._on_reference_folder_fs_changed(folder_id, {original})
    task = finder.find_task()
    assert isinstance(task, ReferenceFolderScanTask), task
    assert task.params["folder_id"] == folder_id
    task._run_task()

    moved_to = os.path.join(folder_dir, "final", "edited.png")
    os.makedirs(os.path.dirname(moved_to))
    os.rename(original, moved_to)
    _run_scan(server, folder_id, folder_dir)

    [after] = _pictures(server, folder_dir)
    assert after.description == "keepme", "the edited file's row was deleted"
    assert after.file_path == moved_to


def test_changed_files_a_scan_did_not_read_go_to_the_next_scan(
    server, monkeypatch, tmp_path
):
    """A scan that stops before it reads the reported files (here, one dropped
    before submission) hands them back, so the folder's next scan hashes them."""
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    edited = _make_image(os.path.join(folder_dir, "edited.png"), (10, 20, 30))
    _run_scan(server, folder_id, folder_dir)
    finder = server.detached_finders[TaskType.REFERENCE_FOLDER_SCAN]
    monkeypatch.setitem(
        server.vault._planner_work_finders, TaskType.REFERENCE_FOLDER_SCAN, finder
    )
    server.vault._on_reference_folder_fs_changed(folder_id, {edited})
    dropped = finder.find_task()
    assert dropped.params["folder_id"] == folder_id
    finder.on_task_complete(dropped, TaskCancelledError("dropped before submission"))

    retried = finder.find_task()
    assert retried.params["folder_id"] == folder_id
    assert retried.changed_paths == {edited}, "the reported file was forgotten"
    # Run it, so the module's later tests do not find this folder due.
    retried._run_task()


@pytest.mark.parametrize("unreadable", ["file", "folder"])
def test_a_changed_file_that_could_not_be_read_is_hashed_at_the_next_scan(
    server, monkeypatch, tmp_path, unreadable
):
    """A reported file the scan fails to read (held open by another program,
    say), or whose folder it cannot list, goes back to the finder, so the
    folder's next scan stores its hash."""
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    edited = _make_image(os.path.join(folder_dir, "sub", "edited.png"), (10, 20, 30))
    _run_scan(server, folder_id, folder_dir)
    _make_image(edited, (200, 40, 90), size=64)
    finder = server.detached_finders[TaskType.REFERENCE_FOLDER_SCAN]
    monkeypatch.setitem(
        server.vault._planner_work_finders, TaskType.REFERENCE_FOLDER_SCAN, finder
    )
    server.vault._on_reference_folder_fs_changed(folder_id, {edited})
    task = finder.find_task()

    def in_use(path):
        raise PermissionError(13, "in use by another process", path)

    if unreadable == "file":
        with monkeypatch.context() as m:
            m.setattr(ImageUtils, "calculate_hash_from_file_path", in_use)
            task._run_task()
    else:
        os.chmod(os.path.dirname(edited), 0o000)
        try:
            task._run_task()
        finally:
            os.chmod(os.path.dirname(edited), 0o755)
    finder.on_task_complete(task, None)

    # A later event makes the folder due again; it reports no file itself.
    server.vault._on_reference_folder_fs_changed(folder_id, ())
    retried = finder.find_task()
    assert retried.params["folder_id"] == folder_id
    retried._run_task()

    [after] = _pictures(server, folder_dir)
    assert after.pixel_sha == ImageUtils.calculate_hash_from_file_path(edited), (
        "the file that could not be read was never hashed again"
    )


def test_a_file_saved_over_a_binned_picture_is_kept_by_delete_forever(server, tmp_path):
    """Delete forever removes a reference-folder file only while it matches
    the hash its row stores, so a binned picture keeps the hash it was binned
    with when the watcher reports its file changed."""
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    original = _make_image(os.path.join(folder_dir, "binned.png"), (10, 20, 30))
    _run_scan(server, folder_id, folder_dir)
    [indexed] = _pictures(server, folder_dir)

    def _scrapheap(session: Session):
        pic = session.get(Picture, indexed.id)
        pic.deleted = True
        session.add(pic)
        session.commit()

    server.vault.db.run_task(_scrapheap)
    _make_image(original, (200, 40, 90), size=64)
    ReferenceFolderScanTask(
        database=server.vault.db,
        folder_id=folder_id,
        folder_path=folder_dir,
        resolved_path=folder_dir,
        changed_paths=frozenset({original}),
    )._run_task()

    [binned] = _pictures(server, folder_dir)
    remove_picture_files(
        server.vault.db.image_root,
        [(binned.id, binned.file_path, False, binned.pixel_sha)],
        reference_roots=(folder_dir,),
    )
    assert os.path.exists(original), "the file saved over a binned one was deleted"


def test_deleted_file_is_still_removed(server, tmp_path):
    """The rescue must not turn a genuine deletion into a kept row.

    The deletion is paired with an unrelated *addition* so the matcher is
    actually entered. Without one, ``new_paths`` is empty and
    ``_match_moved_paths`` returns on its first line, which would test the
    early return rather than the pairing this is about.
    """
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    doomed = _make_image(os.path.join(folder_dir, "gone.png"), (10, 20, 30))
    _make_image(os.path.join(folder_dir, "kept.png"), (200, 100, 50))

    _run_scan(server, folder_id, folder_dir)
    assert sorted(
        os.path.basename(p.file_path) for p in _pictures(server, folder_dir)
    ) == ["gone.png", "kept.png"]

    os.remove(doomed)
    # Different pixels, so this is not the deleted file arriving elsewhere.
    _make_image(os.path.join(folder_dir, "unrelated.png"), (7, 200, 90))
    _run_scan(server, folder_id, folder_dir)

    remaining = _pictures(server, folder_dir)
    live = [p for p in remaining if not p.deleted]
    assert sorted(os.path.basename(p.file_path) for p in live) == [
        "kept.png",
        "unrelated.png",
    ]
    [binned] = [p for p in remaining if p.deleted]
    assert binned.file_path == doomed, "the vanished picture waits in the Scrapheap"


def _vanish_curated(server, tmp_path):
    """A curated picture whose file the owner moves out of the folder.

    A second file stays, so the folder is not read as an unplugged drive.
    Returns ``(folder_id, folder_dir, picture_id, set_id, home, away)``.
    """
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    home = _make_image(os.path.join(folder_dir, "mira_7.png"), (31, 41, 59))
    _make_image(os.path.join(folder_dir, "stays.png"), (200, 100, 50))
    _run_scan(server, folder_id, folder_dir)
    [pic] = [p for p in _pictures(server, folder_dir) if p.file_path == home]
    set_id = _curate(server, pic.id, f"vanish-{pic.id}")
    away = str(tmp_path / "elsewhere" / "mira_7.png")
    os.makedirs(os.path.dirname(away))
    os.rename(home, away)
    return folder_id, folder_dir, pic.id, set_id, home, away


def _scrapheap_state(server, picture_id):
    pic = server.vault.db.run_task(lambda s: s.get(Picture, picture_id))
    return pic.deleted, pic.deleted_at, pic.vanished_at


def test_a_file_moved_out_of_the_folder_sends_its_picture_to_the_scrapheap(
    server, tmp_path
):
    """Moving a file out in a file manager must not cost its tags, score or sets.

    The scan used to delete the row, and the whole curation went with it.
    """
    folder_id, folder_dir, pic_id, set_id, home, _away = _vanish_curated(
        server, tmp_path
    )
    result = _run_scan(server, folder_id, folder_dir)

    assert result["scrapheaped_picture_ids"] == [pic_id], result
    deleted, deleted_at, vanished_at = _scrapheap_state(server, pic_id)
    assert deleted is True
    assert deleted_at is not None and vanished_at == deleted_at
    assert _curation(server, pic_id) == {
        "file_path": home,
        "reference_folder_id": folder_id,
        "description": "keepme",
        "score": 4,
        "set_ids": [set_id],
        "tags": ["mira"],
    }
    assert _ledger_rows(server, home) == [], (
        "nothing is permanent until the Scrapheap empties"
    )

    # A later scan leaves it in the Scrapheap rather than deleting it.
    again = _run_scan(server, folder_id, folder_dir)
    assert again["scrapheaped_picture_ids"] == [], again
    assert _scrapheap_state(server, pic_id)[0] is True
    assert _curation(server, pic_id) is not None


def test_a_vanished_picture_comes_back_when_its_file_returns(server, tmp_path):
    """Retention would otherwise empty it and remove the file put back."""
    folder_id, folder_dir, pic_id, set_id, home, away = _vanish_curated(
        server, tmp_path
    )
    _run_scan(server, folder_id, folder_dir)
    assert _scrapheap_state(server, pic_id)[0] is True

    os.rename(away, home)
    result = _run_scan(server, folder_id, folder_dir)

    assert result["returned_picture_ids"] == [pic_id], result
    assert _scrapheap_state(server, pic_id) == (False, None, None)
    assert _curation(server, pic_id)["set_ids"] == [set_id]
    assert [p.id for p in _pictures(server, folder_dir) if p.file_path == home] == [
        pic_id
    ], "the file is the picture's again, not a second import"


def test_a_vanished_picture_follows_its_file_back_under_a_new_name(server, tmp_path):
    folder_id, folder_dir, pic_id, set_id, _home, away = _vanish_curated(
        server, tmp_path
    )
    _run_scan(server, folder_id, folder_dir)
    assert _scrapheap_state(server, pic_id)[0] is True

    renamed = os.path.join(folder_dir, "sorted", "mira_7_best.png")
    os.makedirs(os.path.dirname(renamed))
    os.rename(away, renamed)
    result = _run_scan(server, folder_id, folder_dir)

    assert result["returned_picture_ids"] == [pic_id], result
    assert _scrapheap_state(server, pic_id) == (False, None, None)
    state = _curation(server, pic_id)
    assert state["file_path"] == renamed
    assert state["set_ids"] == [set_id] and state["tags"] == ["mira"]
    assert [p.id for p in _pictures(server, folder_dir) if p.file_path == renamed] == [
        pic_id
    ]


def test_a_different_file_at_a_vanished_pictures_path_is_imported(server, tmp_path):
    """A new file at a vanished picture's path is not that picture. It must
    not bring the binned picture back, and must not hide behind its row: Delete
    forever would later remove it as the row's own file."""
    folder_id, folder_dir, pic_id, _set_id, home, _away = _vanish_curated(
        server, tmp_path
    )
    _run_scan(server, folder_id, folder_dir)
    assert _scrapheap_state(server, pic_id)[0] is True

    _make_image(home, (250, 1, 1))  # different pixels, same name
    result = _run_scan(server, folder_id, folder_dir)

    assert result["returned_picture_ids"] == [], result
    assert _curation(server, pic_id) is None, "the binned row gave up the path"
    [newcomer] = [p for p in _live(server, folder_dir) if p.file_path == home]
    assert newcomer.id != pic_id and newcomer.description is None
    assert os.path.isfile(home)


def test_a_file_renamed_onto_a_vanished_pictures_path_keeps_its_own_picture(
    server, tmp_path
):
    """Renumbering a sequence after deleting one of it: the renamed file is a
    move of its own picture, not a new import plus a vanished picture."""
    folder_id, folder_dir, pic_id, _set_id, home, _away = _vanish_curated(
        server, tmp_path
    )
    other = _make_image(os.path.join(folder_dir, "other.png"), (5, 5, 200))
    _run_scan(server, folder_id, folder_dir)
    assert _scrapheap_state(server, pic_id)[0] is True
    [other_pic] = [p for p in _live(server, folder_dir) if p.file_path == other]

    os.rename(other, home)
    _run_scan(server, folder_id, folder_dir)

    assert _curation(server, pic_id) is None, "the binned row gave up the path"
    assert [p.id for p in _live(server, folder_dir) if p.file_path == home] == [
        other_pic.id
    ]
    assert _scrapheap_state(server, other_pic.id)[0] is False


def test_a_replaced_vanished_picture_has_its_share_links_ended(server, tmp_path):
    """A link can be minted while a picture is in the Scrapheap. Deleting the
    row frees its id for the file imported in the same pass, so the link must
    end with the row."""
    folder_id, folder_dir, pic_id, _set_id, home, _away = _vanish_curated(
        server, tmp_path
    )
    _run_scan(server, folder_id, folder_dir)
    assert _scrapheap_state(server, pic_id)[0] is True

    revoked = []
    _make_image(home, (250, 1, 1))
    _run_scan(
        server,
        folder_id,
        folder_dir,
        revoke_removed=lambda kind, ids: revoked.append((kind, list(ids))),
    )

    assert _curation(server, pic_id) is None
    assert ("picture", [pic_id]) in revoked, revoked


def test_a_vanished_picture_with_no_hash_comes_back_with_its_file(server, tmp_path):
    """A row never hashed cannot be told from its own file come back. It is
    restored, not deleted with its curation."""
    folder_id, folder_dir, pic_id, set_id, home, away = _vanish_curated(
        server, tmp_path
    )
    _run_scan(server, folder_id, folder_dir)
    assert _scrapheap_state(server, pic_id)[0] is True

    def _unhash(session: Session):
        row = session.get(Picture, pic_id)
        row.pixel_sha = None
        session.add(row)
        session.commit()

    server.vault.db.run_task(_unhash)
    os.rename(away, home)
    result = _run_scan(server, folder_id, folder_dir)

    assert result["returned_picture_ids"] == [pic_id], result
    assert _scrapheap_state(server, pic_id) == (False, None, None)
    assert _curation(server, pic_id)["set_ids"] == [set_id]


def test_a_replaced_vanished_picture_with_a_generated_child_gives_up_its_path(
    server, tmp_path
):
    """source_picture_id has no ON DELETE action, so the row's children must
    let go of it first, or the delete fails and the folder never imports."""
    folder_id, folder_dir, pic_id, _set_id, home, _away = _vanish_curated(
        server, tmp_path
    )
    child_path = _make_image(os.path.join(folder_dir, "child.png"), (5, 200, 5))
    _run_scan(server, folder_id, folder_dir)
    assert _scrapheap_state(server, pic_id)[0] is True
    [child] = [p for p in _live(server, folder_dir) if p.file_path == child_path]

    def _link(session: Session):
        row = session.get(Picture, child.id)
        row.source_picture_id = pic_id
        session.add(row)
        session.commit()

    server.vault.db.run_task(_link)
    _make_image(home, (250, 1, 1))
    _run_scan(server, folder_id, folder_dir)

    assert _curation(server, pic_id) is None, "the binned row gave up the path"
    assert [p.id for p in _live(server, folder_dir) if p.file_path == home]
    assert (
        server.vault.db.run_task(
            lambda session: session.get(Picture, child.id).source_picture_id
        )
        is None
    )


def test_a_picture_the_owner_binned_stays_binned_beside_its_file(server, tmp_path):
    """Only a picture a sweep binned for a missing file comes back by itself.

    One the owner binned has its file present all along. One the owner binned
    again after a sweep brought it back carries a stale marker that no longer
    matches its bin time.
    """
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    binned = _make_image(os.path.join(folder_dir, "binned.png"), (10, 20, 30))
    stale = _make_image(os.path.join(folder_dir, "stale.png"), (90, 20, 30))
    _run_scan(server, folder_id, folder_dir)
    ids = {os.path.basename(p.file_path): p.id for p in _pictures(server, folder_dir)}

    def _bin(session: Session):
        now = datetime.now(timezone.utc)
        for name in ("binned.png", "stale.png"):
            pic = session.get(Picture, ids[name])
            pic.deleted = True
            pic.deleted_at = now
            session.add(pic)
        session.get(Picture, ids["stale.png"]).vanished_at = now - timedelta(days=1)
        session.commit()

    server.vault.db.run_task(_bin)
    result = _run_scan(server, folder_id, folder_dir)

    assert result["returned_picture_ids"] == [], result
    assert _scrapheap_state(server, ids["binned.png"])[0] is True
    assert _scrapheap_state(server, ids["stale.png"])[0] is True
    assert os.path.isfile(binned) and os.path.isfile(stale)


def test_the_missing_file_purge_sends_a_vanished_picture_to_the_scrapheap(
    server, tmp_path
):
    folder_id, folder_dir, pic_id, set_id, home, _away = _vanish_curated(
        server, tmp_path
    )
    finder = server.detached_finders[TaskType.MISSING_FILE_PURGE]
    finder._is_ready = lambda: True  # the root scan finder is detached here
    finder._cooldown_start = 0.0
    finder._cursor_id = pic_id - 1
    task = finder.find_task()
    assert task is not None
    result = task._run_task()

    assert pic_id in result["scrapheaped_picture_ids"], result
    deleted, deleted_at, vanished_at = _scrapheap_state(server, pic_id)
    assert deleted is True and vanished_at == deleted_at
    assert _curation(server, pic_id)["set_ids"] == [set_id]
    assert _ledger_rows(server, home) == []

    # The next pass does not pick it up again: retention owns it now.
    finder._cooldown_start = 0.0
    finder._cursor_id = pic_id - 1
    later = finder.find_task()
    assert later is None or pic_id not in [p.id for p in later._pictures]


def test_a_removal_overtaken_by_a_move_keeps_the_picture(server, tmp_path):
    """A row the move route repointed after the scan read it is not deleted.

    The move-pictures route moves the file first and repoints the row after.
    A scan of the source folder that walks after the file left, reads the row
    before the repoint, and deletes after it, would delete a row that now
    names a live file in the destination folder. Its tags, score and sets go
    with it.
    """
    source_dir = str(tmp_path / "refs")
    source_id = _make_folder(server, source_dir)
    destination_dir = str(tmp_path / "dest")
    destination_id = _make_folder(server, destination_dir)
    original = _make_image(os.path.join(source_dir, "mira_042.png"), (10, 20, 30))
    _make_image(os.path.join(source_dir, "kept.png"), (200, 100, 50))
    _run_scan(server, source_id, source_dir)
    picture_id = next(
        p.id for p in _pictures(server, source_dir) if p.file_path == original
    )
    set_id = _curate(server, picture_id, "Moved during a scan")

    # The route's file move, then its row update inside the window.
    landed = os.path.join(destination_dir, "mira_042.png")
    os.rename(original, landed)
    database = _WriteBetween(
        server.vault.db,
        "scrapheap_removed",
        lambda: _repoint(server, picture_id, landed, destination_id),
    )
    result = _run_scan(server, source_id, source_dir, database=database)

    assert database.fired, "the repoint must land inside the window under test"
    expected = {
        "file_path": landed,
        "reference_folder_id": destination_id,
        "description": "keepme",
        "score": 4,
        "set_ids": [set_id],
        "tags": ["mira"],
    }
    assert _curation(server, picture_id) == expected, (
        "a row pointed at a live file after the scan read it must not be deleted"
    )
    assert result["removed_count"] == 0, result

    # The destination's scan finds the row already there: nothing to import.
    assert _run_scan(server, destination_id, destination_dir)["new_count"] == 0
    assert _curation(server, picture_id) == expected


def test_a_removal_is_not_made_on_a_file_that_came_back(server, tmp_path):
    """A row whose file is back at its path by the time the delete is queued
    is kept.

    The removal rests on the file being absent. A file put back at the same
    path leaves the row exactly as the scan read it, so only a fresh look at
    the disk shows the decision no longer holds. The file comes back while the
    scan reads the move journal, after the walk and before that look.
    """
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    original = _make_image(os.path.join(folder_dir, "mira_042.png"), (10, 20, 30))
    _make_image(os.path.join(folder_dir, "kept.png"), (200, 100, 50))
    _run_scan(server, folder_id, folder_dir)
    picture_id = next(
        p.id for p in _pictures(server, folder_dir) if p.file_path == original
    )
    set_id = _curate(server, picture_id, "Returned during a scan")

    # Out of the folder, so the scan sees a removal with nothing to pair it with.
    parked = str(tmp_path / "parked" / "mira_042.png")
    os.makedirs(os.path.dirname(parked))
    os.rename(original, parked)
    database = _WriteBetween(
        server.vault.db, "_load_move_journal", lambda: os.rename(parked, original)
    )
    result = _run_scan(server, folder_id, folder_dir, database=database)

    assert database.fired, "the file must come back inside the window under test"
    assert _curation(server, picture_id) == {
        "file_path": original,
        "reference_folder_id": folder_id,
        "description": "keepme",
        "score": 4,
        "set_ids": [set_id],
        "tags": ["mira"],
    }, "a row whose file is back must not be deleted"
    assert result["removed_count"] == 0, result

    rescan = _run_scan(server, folder_id, folder_dir)
    assert rescan["new_count"] == 0, rescan
    assert rescan["removed_count"] == 0, rescan


def test_a_removal_is_not_made_in_a_folder_that_dropped_after_the_walk(
    server, tmp_path
):
    """A share that drops after the walk keeps the rows of the files it did
    not list.

    A share can list a folder short without an error, so a file on it is
    missing from the walk. When the share then drops before the delete, the
    fresh look at the path finds nothing either; only the folder being
    unreachable shows that the absence says nothing about the file.
    """
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    original = _make_image(os.path.join(folder_dir, "mira_042.png"), (10, 20, 30))
    _make_image(os.path.join(folder_dir, "kept.png"), (200, 100, 50))
    _run_scan(server, folder_id, folder_dir)
    picture_id = next(
        p.id for p in _pictures(server, folder_dir) if p.file_path == original
    )

    # Out of the folder for the walk: the listing that came back short.
    parked = str(tmp_path / "parked" / "mira_042.png")
    os.makedirs(os.path.dirname(parked))
    os.rename(original, parked)
    away = str(tmp_path / "away")

    def share_drops():
        os.rename(parked, original)
        os.rename(folder_dir, away)

    database = _WriteBetween(server.vault.db, "_load_move_journal", share_drops)
    try:
        result = _run_scan(server, folder_id, folder_dir, database=database)
    finally:
        os.rename(away, folder_dir)

    assert database.fired, "the share must drop inside the window under test"
    assert result["removed_count"] == 0, result
    assert server.vault.db.run_task(lambda s: s.get(Picture, picture_id)), (
        "a row in a folder that dropped before the delete must be kept"
    )


def test_a_dangling_folder_link_keeps_its_pictures(server, tmp_path):
    """A folder link whose drive is unplugged keeps its rows; a deleted folder does not."""
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    _make_image(os.path.join(folder_dir, "kept.png"), (200, 100, 50))
    _make_image(os.path.join(folder_dir, "ext", "away.png"), (10, 20, 30))
    _make_image(os.path.join(folder_dir, "gone", "deleted.png"), (7, 200, 90))
    _run_scan(server, folder_id, folder_dir)
    assert len(_pictures(server, folder_dir)) == 3

    # `ext` becomes a link to a drive that is then unplugged.
    drive = str(tmp_path / "drive" / "ext")
    os.renames(os.path.join(folder_dir, "ext"), drive)
    os.symlink(drive, os.path.join(folder_dir, "ext"))
    os.rename(str(tmp_path / "drive"), str(tmp_path / "unplugged"))
    os.remove(os.path.join(folder_dir, "gone", "deleted.png"))
    os.rmdir(os.path.join(folder_dir, "gone"))
    _run_scan(server, folder_id, folder_dir)

    assert sorted(
        os.path.relpath(p.file_path, folder_dir) for p in _live(server, folder_dir)
    ) == [os.path.join("ext", "away.png"), "kept.png"]


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no named pipes on Windows")
def test_a_named_pipe_does_not_hold_up_the_scan(server, tmp_path):
    """A named pipe named like a picture is not read: opening one waits for a
    writer. A removal rides along so the move matcher, which hashes the new
    files too, is entered."""
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    gone = _make_image(os.path.join(folder_dir, "gone.png"), (10, 20, 30))
    _run_scan(server, folder_id, folder_dir)
    os.remove(gone)
    _make_image(os.path.join(folder_dir, "new.png"), (7, 200, 90))

    with named_pipe(os.path.join(folder_dir, "pipe.png")) as freed:
        # Settled, so the scan reaches the pipe rather than holding it back.
        old = time.time() - 600
        os.utime(os.path.join(folder_dir, "pipe.png"), (old, old))
        _run_scan(server, folder_id, folder_dir)

    assert freed == [], "the scan opened the named pipe"
    assert [os.path.basename(p.file_path) for p in _live(server, folder_dir)] == [
        "new.png"
    ]


@pytest.mark.skipif(sys.platform != "linux", reason="needs a non-UTF-8 file name")
def test_a_name_that_cannot_be_stored_is_left_out_of_the_scan(server, tmp_path, caplog):
    """One such name used to stop the scan of the whole folder.

    A picture renamed to such a name reads as gone, so it goes to the Scrapheap
    with its row kept, and it comes back once its name can be stored again.
    """
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    renamed = _make_image(os.path.join(folder_dir, "renamed.png"), (10, 20, 30))
    _make_image(os.path.join(folder_dir, "sub", "deep", "moved.png"), (90, 5, 60), 9)
    _make_image(os.path.join(folder_dir, "sub", "both.png"), (30, 90, 220), 17)
    _run_scan(server, folder_id, folder_dir)

    raw = os.fsencode(folder_dir)
    odd = os.path.join(raw, b"caf\xe9.png")
    os.rename(os.fsencode(renamed), odd)
    os.rename(os.path.join(raw, b"sub"), os.path.join(raw, b"\xe9t\xe9"))
    os.rename(
        os.path.join(raw, b"\xe9t\xe9", b"both.png"),
        os.path.join(raw, b"\xe9t\xe9", b"b\xe9.png"),
    )
    _make_image(os.path.join(folder_dir, "new.png"), (7, 200, 90))
    caplog.clear()
    _run_scan(server, folder_id, folder_dir)

    assert [os.path.basename(p.file_path) for p in _live(server, folder_dir)] == [
        "new.png"
    ]
    binned = [p for p in _pictures(server, folder_dir) if p.deleted]
    assert sorted(os.path.basename(p.file_path) for p in binned) == [
        "both.png",
        "moved.png",
        "renamed.png",
    ]
    assert all(p.vanished_at is not None for p in binned)
    left_out = [m for m in caplog.messages if "cannot be stored; rename" in m]
    assert len(left_out) == 1 and r"caf\xe9.png" in left_out[0], left_out

    os.rename(odd, os.fsencode(renamed))
    _run_scan(server, folder_id, folder_dir)
    assert sorted(os.path.basename(p.file_path) for p in _live(server, folder_dir)) == [
        "new.png",
        "renamed.png",
    ]


def _remover(server, removal, folder_id, folder_dir, pic):
    """A test for whether ``pic`` goes when one of the four removals runs.

    The scan and the purge must move it to the Scrapheap and keep its row; only
    the start-up clean-up and the restore drop it. The snapshot a restore judges
    is taken here, so the row must still exist.
    """
    restore, root = server.vault.restore_service, server.vault.image_root
    snapshot = server.vault.snapshot_service.create_snapshot("MANUAL")

    def is_removed():
        if removal == "restore":
            opened = restore._upgrade_snapshot_schema(
                os.path.join(root, snapshot.relative_path)
            )
            missing, total = restore._find_missing_file_ids(opened, root, set())
            shutil.rmtree(os.path.dirname(opened))
            preview = restore.preview_full(snapshot.id)
            assert total and preview.summary["missing_files"] == len(missing)
            return pic.id in missing
        if removal == "scan":
            _run_scan(server, folder_id, folder_dir)
        elif removal == "purge":
            _purge_with(server, server.vault.db, [pic])
        else:
            server._cleanup_missing_pictures()
        row = server.vault.db.run_task(lambda s: s.get(Picture, pic.id))
        if removal == "startup":
            return row is None
        assert row is not None, f"the {removal} deleted the row of picture {pic.id}"
        return row.deleted and row.vanished_at is not None

    return is_removed


@pytest.mark.skipif(sys.platform != "linux", reason="needs a non-UTF-8 file name")
@pytest.mark.parametrize("removal", ["scan", "purge"])
def test_an_odd_name_does_not_keep_a_deleted_picture_out_of_the_scrapheap(
    server, tmp_path, removal
):
    """The scan and the purge only move a vanished picture to the Scrapheap,
    which a returning file undoes. An odd name elsewhere in the folder does not
    hold that back."""
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    gone = _make_image(os.path.join(folder_dir, "sub", "a.png"), (10, 20, 30))
    _make_image(os.path.join(folder_dir, "sub", "stays.png"), (200, 100, 50), 30)
    _run_scan(server, folder_id, folder_dir)
    [pic] = [p for p in _pictures(server, folder_dir) if p.file_path == gone]
    with open(gone, "rb") as source:
        content = source.read()
    os.remove(gone)
    with open(os.path.join(os.fsencode(folder_dir), b"caf\xe9.png"), "wb") as odd:
        odd.write(content)
    is_removed = _remover(server, removal, folder_id, folder_dir, pic)

    assert is_removed()

    with open(gone, "wb") as back:
        back.write(content)
    _run_scan(server, folder_id, folder_dir)
    assert gone in [p.file_path for p in _live(server, folder_dir)]


@pytest.mark.skipif(sys.platform != "linux", reason="needs a non-UTF-8 file name")
@pytest.mark.parametrize("removal", ["startup", "restore"])
def test_a_move_to_a_name_that_cannot_be_stored_keeps_the_picture(
    server, tmp_path, caplog, removal
):
    """No scan lists a file under such a name, so a picture moved to one looks
    deleted. The steps that delete a row for good do not delete it while the
    library folder holds one, however far from the old path; once no such name
    is left, a missing file is a deleted one again."""
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    moved = _make_image(os.path.join(folder_dir, "sub", "a.png"), (10, 20, 30))
    _make_image(os.path.join(folder_dir, "sub", "stays.png"), (200, 100, 50), 30)
    _run_scan(server, folder_id, folder_dir)
    [pic] = [p for p in _pictures(server, folder_dir) if p.file_path == moved]
    odd = os.path.join(os.fsencode(folder_dir), b"caf\xe9.png")
    os.rename(os.fsencode(moved), odd)
    is_removed = _remover(server, removal, folder_id, folder_dir, pic)

    caplog.clear()
    assert not is_removed()
    kept = [m for m in caplog.messages if "Keeping the pictures missing" in m]
    assert any(folder_dir in m and r"caf\xe9.png" in m for m in kept), kept

    os.remove(odd)
    assert is_removed()


@pytest.mark.parametrize("unseen", ["unlisted", "unplugged"])
@pytest.mark.parametrize("removal", ["scan", "purge", "startup", "restore"])
def test_a_part_of_the_folder_nobody_could_look_in_keeps_a_missing_picture(
    server, tmp_path, monkeypatch, caplog, removal, unseen
):
    """A missing picture may have been moved into a folder that cannot be
    listed, or onto a drive that is not mounted now, so the steps that delete a
    row for good keep it until all of the library folder was looked at. The
    scan and the purge move it to the Scrapheap all the same: only the pictures
    under the part nobody could look in stay out of it."""
    if unseen == "unlisted" and getattr(os, "getuid", lambda: 0)() == 0:
        pytest.skip("needs permission bits, which root and Windows ignore")
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    moved = _make_image(os.path.join(folder_dir, "sub", "a.png"), (10, 20, 30))
    _make_image(os.path.join(folder_dir, "sub", "stays.png"), (200, 100, 50), 30)
    box = os.path.join(folder_dir, "box")
    os.makedirs(box)
    real_ismount = os.path.ismount
    plugged = unseen == "unplugged"
    monkeypatch.setattr(
        os.path,
        "ismount",
        lambda path: (
            plugged if os.fspath(path) == os.path.realpath(box) else real_ismount(path)
        ),
    )
    _run_scan(server, folder_id, folder_dir)
    [pic] = [p for p in _pictures(server, folder_dir) if p.file_path == moved]
    # On the drive, or in the folder, where a look finds nothing now.
    os.rename(moved, str(tmp_path / "a.png"))
    is_removed = _remover(server, removal, folder_id, folder_dir, pic)
    binned_anyway = removal in ("scan", "purge")

    caplog.clear()
    plugged = False
    if unseen == "unlisted":
        os.chmod(box, 0o111)
    try:
        assert is_removed() == binned_anyway
    finally:
        os.chmod(box, 0o755)
    if not binned_anyway:
        kept = [m for m in caplog.messages if "Keeping the pictures missing" in m]
        assert any(folder_dir in m and box in m for m in kept), kept

    plugged = unseen == "unplugged"
    assert is_removed()


@pytest.mark.skipif(
    getattr(os, "getuid", lambda: 0)() == 0,
    reason="needs permission bits, which root and Windows ignore",
)
@pytest.mark.parametrize("removal", ["startup", "restore"])
def test_a_folder_of_the_file_system_does_not_keep_a_missing_picture(
    server, tmp_path, removal
):
    """The top of a drive holds a folder of the file system that nobody may
    list, and no one moves a picture into it. A picture deleted from such a
    drive still leaves the library."""
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    gone = _make_image(os.path.join(folder_dir, "a.png"), (10, 20, 30))
    _make_image(os.path.join(folder_dir, "stays.png"), (200, 100, 50), 30)
    _run_scan(server, folder_id, folder_dir)
    [pic] = [p for p in _pictures(server, folder_dir) if p.file_path == gone]
    os.remove(gone)
    is_removed = _remover(server, removal, folder_id, folder_dir, pic)

    os.mkdir(os.path.join(folder_dir, "lost+found"), 0o000)
    try:
        assert is_removed()
    finally:
        os.chmod(os.path.join(folder_dir, "lost+found"), 0o755)


@pytest.mark.skipif(sys.platform != "linux", reason="needs a non-UTF-8 file name")
@pytest.mark.parametrize("inside", ["linked", "hidden"])
@pytest.mark.parametrize("removal", ["startup", "restore"])
def test_an_odd_name_in_a_folder_no_walk_enters_keeps_its_picture(
    server, tmp_path, removal, inside
):
    """A walk of the library folder goes into no linked and no hidden folder,
    but a picture indexed before the folder became one still has its row."""
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    ext = os.path.join(folder_dir, "ext")
    moved = _make_image(os.path.join(ext, "deep", "a.png"), (10, 20, 30))
    _make_image(os.path.join(ext, "deep", "stays.png"), (200, 100, 50), 30)
    _make_image(os.path.join(folder_dir, "kept.png"), (7, 200, 90), 20)
    _run_scan(server, folder_id, folder_dir)
    [pic] = [p for p in _pictures(server, folder_dir) if p.file_path == moved]
    if inside == "linked":
        drive = str(tmp_path / "drive")
        os.rename(ext, drive)
        os.symlink(drive, ext)
        # Links that lead back up, which a walk that followed links never leaves.
        os.symlink(folder_dir, os.path.join(drive, "up"))
        os.symlink(drive, os.path.join(drive, "deep", "round"))
    else:
        os.rename(ext, os.path.join(folder_dir, ".ext"))
        moved = os.path.join(folder_dir, ".ext", "deep", "a.png")

        def repoint(session):
            row = session.get(Picture, pic.id)
            row.file_path = moved
            session.add(row)
            session.commit()
            session.refresh(row)
            return row

        pic = server.vault.db.run_task(repoint)
    odd = os.path.join(os.path.dirname(os.fsencode(moved)), b"caf\xe9.png")
    os.rename(os.fsencode(moved), odd)
    is_removed = _remover(server, removal, folder_id, folder_dir, pic)

    assert not is_removed()

    os.remove(odd)
    assert is_removed()


@pytest.mark.skipif(sys.platform != "linux", reason="needs a non-UTF-8 file name")
def test_a_restore_looks_for_an_odd_name_where_the_picture_is_now(server, tmp_path):
    """The snapshot has the folder the picture was in before. No odd name is in
    that one, only in the folder the picture was moved to since."""
    before, after = str(tmp_path / "before"), str(tmp_path / "after")
    before_id = _make_folder(server, before)
    after_id = _make_folder(server, after)
    path = _make_image(os.path.join(before, "a.png"), (10, 20, 30))
    for folder_dir in (before, after):
        _make_image(os.path.join(folder_dir, "stays.png"), (200, 100, 50), 30)
    _run_scan(server, before_id, before)
    [pic] = [p for p in _pictures(server, before) if p.file_path == path]
    snapshot = server.vault.snapshot_service.create_snapshot("MANUAL")

    def missing():
        preview = server.vault.restore_service.preview_full(snapshot.id)
        return preview.summary["missing_files"]

    # The server is shared, so other tests' pictures may be missing as well.
    others = missing()

    def move(session):
        row = session.get(Picture, pic.id)
        row.file_path = os.path.join(after, "a.png")
        row.reference_folder_id = after_id
        session.add(row)
        session.commit()

    server.vault.db.run_task(move)
    odd = os.path.join(os.fsencode(after), b"caf\xe9.png")
    os.rename(os.fsencode(path), odd)

    assert missing() == others

    os.remove(odd)
    assert missing() == others + 1


def test_a_sampled_hash_collision_of_a_different_size_is_not_a_move(server, tmp_path):
    """The size is part of the key, so an equal digest alone cannot pair two files.

    ``calculate_hash_from_file_path`` samples 8 x 8 KiB windows of anything over
    128 KiB and does not mix the size into the digest, which its own docstring
    says makes it a candidate key rather than an identity. Driving the matcher
    directly is what pins that: a collision between two real image files is
    awkward to construct on purpose, and the guard has to hold regardless of how
    the stored ``pixel_sha`` came to be written.
    """
    folder_dir = str(tmp_path / "refs")
    os.makedirs(folder_dir, exist_ok=True)
    arrived = _make_image(os.path.join(folder_dir, "arrived.png"), (10, 20, 30))
    task = ReferenceFolderScanTask(
        database=server.vault.db,
        folder_id=0,
        folder_path=folder_dir,
        resolved_path=folder_dir,
    )
    gone = os.path.join(folder_dir, "gone.png")
    sha = ImageUtils.calculate_hash_from_file_path(arrived)
    real_size = os.path.getsize(arrived)

    def _match(size_bytes):
        return task._match_moved_paths(
            {gone: Picture(file_path=gone, pixel_sha=sha, size_bytes=size_bytes)},
            {arrived},
            {gone},
        )

    assert _match(real_size) == {gone: arrived}, (
        "the same digest and the same size is the move this feature follows"
    )
    assert _match(real_size + 1) == {}, (
        "the same digest at a different size is a different file; pairing them "
        "would rebind one picture's tags and memberships onto another's file"
    )


def test_a_removal_keeps_a_picture_a_locked_set_holds(server, tmp_path):
    """A locked set's membership cannot change, so a vanished file leaves its
    picture's row; one in an unlocked set beside it is still removed."""
    folder_dir = str(tmp_path / "refs-locked-removal")
    folder_id = _make_folder(server, folder_dir)
    frozen = _make_image(os.path.join(folder_dir, "frozen.png"), (10, 20, 30))
    loose = _make_image(os.path.join(folder_dir, "loose.png"), (90, 160, 40))
    # A folder left with no files at all reads as unmounted and keeps its rows.
    kept = _make_image(os.path.join(folder_dir, "kept.png"), (200, 100, 50))
    _run_scan(server, folder_id, folder_dir)
    ids = {os.path.basename(p.file_path): p.id for p in _pictures(server, folder_dir)}

    def _add_sets(session: Session):
        frozen_set = PictureSet(name="Frozen removal set", locked=True)
        open_set = PictureSet(name="Open removal set")
        session.add_all([frozen_set, open_set])
        session.commit()
        session.add(
            PictureSetMember(set_id=frozen_set.id, picture_id=ids["frozen.png"])
        )
        session.add(PictureSetMember(set_id=open_set.id, picture_id=ids["loose.png"]))
        session.commit()
        return frozen_set.id

    frozen_set = server.vault.db.run_task(_add_sets)

    os.remove(frozen)
    os.remove(loose)
    result = _run_scan(server, folder_id, folder_dir)

    assert {p.id: p.file_path for p in _live(server, folder_dir)} == {
        ids["frozen.png"]: frozen,
        ids["kept.png"]: kept,
    }
    set_ids = server.vault.db.run_task(
        lambda s: s.exec(
            select(PictureSetMember.set_id).where(
                PictureSetMember.picture_id == ids["frozen.png"]
            )
        ).all()
    )
    assert set_ids == [frozen_set]
    assert result["removed_count"] == 1


def test_a_scrapheap_row_does_not_swallow_an_unrelated_new_file(server, tmp_path):
    """A soft-deleted row must not claim a new file of the same content.

    ``fetch_existing`` loads ``deleted=True`` rows on purpose, so without the
    exclusion a hidden scrapheap picture whose file really was deleted pairs
    with an unrelated arrival: the new path is taken out of ``new_paths`` as a
    move, and what the user gets is not a new picture but a soft-deleted one
    they cannot see.
    """
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    doomed = _make_image(os.path.join(folder_dir, "binned.png"), (10, 20, 30))

    _run_scan(server, folder_id, folder_dir)
    indexed = _pictures(server, folder_dir)
    assert [os.path.basename(p.file_path) for p in indexed] == ["binned.png"]

    def _scrapheap(session: Session):
        pic = session.get(Picture, indexed[0].id)
        pic.deleted = True
        session.add(pic)
        session.commit()

    server.vault.db.run_task(_scrapheap)

    # The binned file goes, and an unrelated file of the same content arrives.
    os.remove(doomed)
    _make_image(os.path.join(folder_dir, "fresh.png"), (10, 20, 30))
    _run_scan(server, folder_id, folder_dir)

    live = [p for p in _pictures(server, folder_dir) if not p.deleted]
    assert [os.path.basename(p.file_path) for p in live] == ["fresh.png"], (
        "the arrival is its own picture, not a scrapheap row quietly relabelled"
    )


def test_an_unhashed_unchanged_file_blocks_matching(server, tmp_path):
    """A stable row with no pixel_sha means 'unknown collision', not 'no collision'.

    ``pixel_sha`` is nullable and backfilled in the background, so a present
    unchanged file can be invisible to the ambiguity count - and it is exactly
    the file whose existence would have refused the match.
    """
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    doomed = _make_image(os.path.join(folder_dir, "a.png"), (10, 20, 30))
    twin = _make_image(os.path.join(folder_dir, "b.png"), (10, 20, 30))

    _run_scan(server, folder_id, folder_dir)
    indexed = _pictures(server, folder_dir)
    assert sorted(os.path.basename(p.file_path) for p in indexed) == ["a.png", "b.png"]
    doomed_id = next(p.id for p in indexed if p.file_path == doomed)
    _mark(server, doomed_id, "keepme")

    # The twin loses its hash the way an un-backfilled row would have it.
    def _blank_sha(session: Session):
        pic = session.exec(select(Picture).where(Picture.file_path == twin)).one()
        pic.pixel_sha = None
        session.add(pic)
        session.commit()

    server.vault.db.run_task(_blank_sha)

    os.remove(doomed)
    _make_image(os.path.join(folder_dir, "c.png"), (10, 20, 30))
    _run_scan(server, folder_id, folder_dir)

    after = _live(server, folder_dir)
    assert not any(p.description == "keepme" for p in after), (
        "the unchanged twin is invisible to the count while its hash is NULL, "
        "so the match cannot be shown to be 1:1 and must not be followed"
    )


def test_an_unchanged_twin_makes_the_match_ambiguous(server, tmp_path):
    """A stable file sharing the key blocks the pairing, not just a new one.

    Deleting one copy and separately adding another looks 1:1 when only the
    removed and new sets are counted, but an untouched identical file in the
    folder means there is no telling which row the arrival belongs to.
    """
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    doomed = _make_image(os.path.join(folder_dir, "a.png"), (10, 20, 30))
    _make_image(os.path.join(folder_dir, "b.png"), (10, 20, 30))  # the stable twin

    _run_scan(server, folder_id, folder_dir)
    indexed = _pictures(server, folder_dir)
    assert sorted(os.path.basename(p.file_path) for p in indexed) == ["a.png", "b.png"]
    doomed_id = next(p.id for p in indexed if p.file_path == doomed)
    _mark(server, doomed_id, "keepme")

    os.remove(doomed)
    _make_image(os.path.join(folder_dir, "c.png"), (10, 20, 30))
    _run_scan(server, folder_id, folder_dir)

    after = _live(server, folder_dir)
    assert sorted(os.path.basename(p.file_path) for p in after) == ["b.png", "c.png"]
    assert not any(p.description == "keepme" for p in after), (
        "an unchanged file shares the key, so the arrival cannot be attributed "
        "to the removal; re-import rather than guess"
    )


def test_ambiguous_pixel_match_is_not_followed(server, tmp_path):
    """Two copies moved at once must not have their rows paired by guess."""
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    # Same colour, so both files carry the same pixel hash.
    first = _make_image(os.path.join(folder_dir, "copy_a.png"), (10, 20, 30))
    second = _make_image(os.path.join(folder_dir, "copy_b.png"), (10, 20, 30))

    _run_scan(server, folder_id, folder_dir)
    indexed = _pictures(server, folder_dir)
    assert sorted(os.path.basename(p.file_path) for p in indexed) == [
        "copy_a.png",
        "copy_b.png",
    ]
    _mark(server, indexed[0].id, "keepme")

    sub_dir = os.path.join(folder_dir, "sub")
    os.makedirs(sub_dir, exist_ok=True)
    os.rename(first, os.path.join(sub_dir, "copy_a.png"))
    os.rename(second, os.path.join(sub_dir, "copy_b.png"))
    _run_scan(server, folder_id, folder_dir)

    after = _live(server, folder_dir)
    assert len(after) == 2
    assert not any(p.description == "keepme" for p in after), (
        "a 2:2 pixel match is ambiguous; the scan must re-import rather than "
        "bind one picture's row to the other's file"
    )


def test_a_move_in_a_laid_out_folder_is_queued_for_reconciliation(server, tmp_path):
    """v1.11 Phase 5: a laid-out root's move is a fact worth reconciling.

    The queue only needs the file to have moved and the root to have a
    layout - classifying what it means happens later, live, in
    move_reconciliation_service (see tests/test_library_layout.py).
    """
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir, layout=format_layout(DEFAULT_LAYOUT))
    original = _make_image(
        os.path.join(folder_dir, "2024 Shoots", "mira.png"), (10, 20, 30)
    )
    _run_scan(server, folder_id, folder_dir)
    picture_id = _pictures(server, folder_dir)[0].id

    moved_to = os.path.join(folder_dir, "Client Nordvik", "mira.png")
    os.makedirs(os.path.dirname(moved_to), exist_ok=True)
    os.rename(original, moved_to)
    result = _run_scan(server, folder_id, folder_dir)

    assert result["external_moved_picture_ids"] == [picture_id]
    assert result["external_moves_queued_for_review"] == [picture_id]

    rows = server.vault.db.run_task(
        lambda s: s.exec(
            select(ExternalMoveReview).where(
                ExternalMoveReview.picture_id == picture_id
            )
        ).all()
    )
    assert len(rows) == 1
    assert rows[0].old_path == original
    assert rows[0].new_path == moved_to


def test_a_move_in_a_folder_without_a_layout_is_not_queued(server, tmp_path):
    """The move is still followed; there is just nothing to reconcile it against."""
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    original = _make_image(
        os.path.join(folder_dir, "2024 Shoots", "mira.png"), (10, 20, 30)
    )
    _run_scan(server, folder_id, folder_dir)
    picture_id = _pictures(server, folder_dir)[0].id

    moved_to = os.path.join(folder_dir, "Client Nordvik", "mira.png")
    os.makedirs(os.path.dirname(moved_to), exist_ok=True)
    os.rename(original, moved_to)
    result = _run_scan(server, folder_id, folder_dir)

    assert result["external_moved_picture_ids"] == [picture_id]
    assert result["external_moves_queued_for_review"] == []

    rows = server.vault.db.run_task(
        lambda s: s.exec(
            select(ExternalMoveReview).where(
                ExternalMoveReview.picture_id == picture_id
            )
        ).all()
    )
    assert rows == []


def _make_project(server, name):
    def _insert(session: Session):
        project = Project(name=name)
        session.add(project)
        session.commit()
        session.refresh(project)
        return project.id

    return server.vault.db.run_task(_insert)


def _assign_project(server, picture_id, project_id):
    def _update(session: Session):
        pic = session.get(Picture, picture_id)
        pic.project_id = project_id
        session.add(pic)
        session.add(PictureProjectMember(picture_id=picture_id, project_id=project_id))
        session.commit()

    server.vault.db.run_task(_update)


def _pending_review(server, picture_id):
    return server.vault.db.run_task(
        lambda s: s.exec(
            select(ExternalMoveReview).where(
                ExternalMoveReview.picture_id == picture_id
            )
        ).first()
    )


def test_applying_an_unambiguous_move_swaps_the_project_and_clears_the_queue(
    server, tmp_path
):
    """The end-to-end path: scan queues it, apply reconciles it, undo is recorded."""
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir, layout=format_layout(DEFAULT_LAYOUT))
    old_project = _make_project(server, "2024 Shoots")
    new_project = _make_project(server, "Client Nordvik")
    original = _make_image(
        os.path.join(folder_dir, "2024 Shoots", "mira.png"), (10, 20, 30)
    )
    _run_scan(server, folder_id, folder_dir)
    picture_id = _pictures(server, folder_dir)[0].id
    _assign_project(server, picture_id, old_project)

    moved_to = os.path.join(folder_dir, "Client Nordvik", "mira.png")
    os.makedirs(os.path.dirname(moved_to), exist_ok=True)
    os.rename(original, moved_to)
    _run_scan(server, folder_id, folder_dir)

    review = _pending_review(server, picture_id)
    assert review is not None

    result = move_reconciliation_service.apply_reviews(server.vault, [review.id])
    assert result["applied_picture_ids"] == [picture_id]

    picture = server.vault.db.run_task(lambda s: s.get(Picture, picture_id))
    assert picture.project_id == new_project

    memberships = server.vault.db.run_task(
        lambda s: sorted(
            m.project_id
            for m in s.exec(
                select(PictureProjectMember).where(
                    PictureProjectMember.picture_id == picture_id
                )
            ).all()
        )
    )
    assert memberships == [new_project]
    assert _pending_review(server, picture_id) is None, "the row must clear either way"

    operations = server.vault.db.run_task(
        lambda s: s.exec(
            select(Operation).where(
                Operation.op_type
                == move_reconciliation_service.OP_EXTERNAL_MOVE_RECONCILE
            )
        ).all()
    )
    assert len(operations) == 1, (
        "an applied reconciliation must be one undoable operation"
    )


def test_dismissing_a_move_clears_the_queue_without_changing_membership(
    server, tmp_path
):
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir, layout=format_layout(DEFAULT_LAYOUT))
    old_project = _make_project(server, "2024 Shoots (dismiss)")
    original = _make_image(
        os.path.join(folder_dir, "2024 Shoots (dismiss)", "mira.png"), (10, 20, 30)
    )
    _run_scan(server, folder_id, folder_dir)
    picture_id = _pictures(server, folder_dir)[0].id
    _assign_project(server, picture_id, old_project)

    moved_to = os.path.join(folder_dir, "Client Nordvik (dismiss)", "mira.png")
    os.makedirs(os.path.dirname(moved_to), exist_ok=True)
    os.rename(original, moved_to)
    _run_scan(server, folder_id, folder_dir)

    review = _pending_review(server, picture_id)
    assert review is not None

    result = move_reconciliation_service.dismiss_reviews(server.vault, [review.id])
    assert result["dismissed_review_ids"] == [review.id]

    picture = server.vault.db.run_task(lambda s: s.get(Picture, picture_id))
    assert picture.project_id == old_project, "dismissing must not touch any assignment"
    assert _pending_review(server, picture_id) is None


def test_the_http_routes_round_trip_an_unambiguous_move(server, tmp_path):
    """GET /moves/pending, POST /moves/apply - the wiring, not the classification.

    Everything about *what* gets classified is tested at the service level
    above; this is the one place that proves the route table, the response
    models and the authz gate actually agree on the shape.
    """
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir, layout=format_layout(DEFAULT_LAYOUT))
    old_project = _make_project(server, "2024 Shoots (http)")
    new_project = _make_project(server, "Client Nordvik (http)")
    original = _make_image(
        os.path.join(folder_dir, "2024 Shoots (http)", "mira.png"), (10, 20, 30)
    )
    _run_scan(server, folder_id, folder_dir)
    picture_id = _pictures(server, folder_dir)[0].id
    _assign_project(server, picture_id, old_project)

    moved_to = os.path.join(folder_dir, "Client Nordvik (http)", "mira.png")
    os.makedirs(os.path.dirname(moved_to), exist_ok=True)
    os.rename(original, moved_to)
    _run_scan(server, folder_id, folder_dir)

    client = TestClient(server.api)
    login = client.post(
        "/login", json={"username": "testuser", "password": "testpassword"}
    )
    assert login.status_code == 200, login.text

    pending = client.get("/api/v1/moves/pending")
    assert pending.status_code == 200, pending.text
    body = pending.json()
    review_ids = [
        item["review_id"]
        for item in body["unambiguous"]
        if item["picture_id"] == picture_id
    ]
    assert review_ids, body

    applied = client.post("/api/v1/moves/apply", json={"review_ids": review_ids})
    assert applied.status_code == 200, applied.text
    assert applied.json()["applied_picture_ids"] == [picture_id]
    assert applied.json()["skipped_moves"] == []

    picture = server.vault.db.run_task(lambda s: s.get(Picture, picture_id))
    assert picture.project_id == new_project

    dismiss_empty = client.post("/api/v1/moves/dismiss", json={"review_ids": []})
    assert dismiss_empty.status_code == 200
    assert dismiss_empty.json()["dismissed_review_ids"] == []


def test_applying_a_move_to_a_non_unique_set_name_is_skipped_not_guessed(
    server, tmp_path
):
    """Set names are not DB-unique - a collision must be refused, not applied.

    The refusal happens at entity resolution, after the picture already left
    the queue by review_id, so the caller has to be able to tell "applied
    nothing because it was refused" apart from "applied nothing because there
    was nothing to apply".
    """

    def _make_duplicate_sets(session):
        first = PictureSet(name="Summer (skip)")
        second = PictureSet(name="Summer (skip)")
        session.add_all([first, second])
        session.commit()

    server.vault.db.run_task(_make_duplicate_sets)

    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir, layout=format_layout(DEFAULT_LAYOUT))
    project_id = _make_project(server, "2024 Shoots (skip)")
    original = _make_image(
        os.path.join(folder_dir, "2024 Shoots (skip)", "mira.png"), (10, 20, 30)
    )
    _run_scan(server, folder_id, folder_dir)
    picture_id = _pictures(server, folder_dir)[0].id
    _assign_project(server, picture_id, project_id)

    moved_to = os.path.join(
        folder_dir, "2024 Shoots (skip)", "Summer (skip)", "mira.png"
    )
    os.makedirs(os.path.dirname(moved_to), exist_ok=True)
    os.rename(original, moved_to)
    _run_scan(server, folder_id, folder_dir)

    review = _pending_review(server, picture_id)
    assert review is not None

    result = move_reconciliation_service.apply_reviews(server.vault, [review.id])
    assert result["applied_picture_ids"] == []
    assert result["skipped_review_ids"] == [review.id]
    assert result["skipped_moves"] == [
        {
            "review_id": review.id,
            "reasons": [
                'Nothing was changed: set "Summer (skip)" could not be added, as '
                "more than one set has that name."
            ],
        }
    ]

    members = server.vault.db.run_task(
        lambda s: s.exec(
            select(PictureSetMember).where(PictureSetMember.picture_id == picture_id)
        ).all()
    )
    assert members == [], "a non-unique name must never be guessed"
    assert _pending_review(server, picture_id) is None, "the row must clear either way"


def test_applying_a_move_leaves_a_locked_sets_members_as_they_are(server, tmp_path):
    """Moving a file into or out of a locked set's folder changes no membership
    at all, not even of an unlocked set at the other end; a move into an
    unlocked set's folder from no set still applies."""

    def _make_sets(session):
        frozen = PictureSet(name="Frozen (lock)")
        open_set = PictureSet(name="Open (lock)")
        session.add_all([frozen, open_set])
        session.commit()
        return int(frozen.id), int(open_set.id)

    frozen_id, open_id = server.vault.db.run_task(_make_sets)
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir, layout=format_layout(DEFAULT_LAYOUT))
    project_id = _make_project(server, "Shoots (lock)")
    shoots = os.path.join(folder_dir, "Shoots (lock)")
    _make_image(os.path.join(shoots, "into-frozen.png"), (10, 20, 30))
    _make_image(os.path.join(shoots, "into-open.png"), (40, 50, 60))
    _make_image(
        os.path.join(shoots, "Frozen (lock)", "out-of-frozen.png"), (70, 80, 90)
    )
    _make_image(
        os.path.join(shoots, "Frozen (lock)", "frozen-to-open.png"), (15, 25, 35)
    )
    _make_image(os.path.join(shoots, "Open (lock)", "open-to-frozen.png"), (45, 55, 65))
    _run_scan(server, folder_id, folder_dir)
    ids = {
        os.path.basename(p.file_path): int(p.id) for p in _pictures(server, folder_dir)
    }
    for picture_id in ids.values():
        _assign_project(server, picture_id, project_id)

    def _lock_with_member(session):
        session.add_all(
            [
                PictureSetMember(set_id=frozen_id, picture_id=ids["out-of-frozen.png"]),
                PictureSetMember(
                    set_id=frozen_id, picture_id=ids["frozen-to-open.png"]
                ),
                PictureSetMember(set_id=open_id, picture_id=ids["open-to-frozen.png"]),
            ]
        )
        frozen = session.get(PictureSet, frozen_id)
        frozen.locked = True
        session.add(frozen)
        session.commit()

    server.vault.db.run_task(_lock_with_member)

    for old, new in (
        ("into-frozen.png", os.path.join("Frozen (lock)", "into-frozen.png")),
        ("into-open.png", os.path.join("Open (lock)", "into-open.png")),
        (os.path.join("Frozen (lock)", "out-of-frozen.png"), "out-of-frozen.png"),
        (
            os.path.join("Frozen (lock)", "frozen-to-open.png"),
            os.path.join("Open (lock)", "frozen-to-open.png"),
        ),
        (
            os.path.join("Open (lock)", "open-to-frozen.png"),
            os.path.join("Frozen (lock)", "open-to-frozen.png"),
        ),
    ):
        os.makedirs(os.path.dirname(os.path.join(shoots, new)), exist_ok=True)
        os.rename(os.path.join(shoots, old), os.path.join(shoots, new))
    _run_scan(server, folder_id, folder_dir)
    reviews = {name: _pending_review(server, pid) for name, pid in ids.items()}
    assert all(reviews.values()), reviews

    result = move_reconciliation_service.apply_reviews(
        server.vault, [review.id for review in reviews.values()]
    )

    def members(set_id):
        return server.vault.db.run_task(
            lambda s: sorted(
                int(m.picture_id)
                for m in s.exec(
                    select(PictureSetMember).where(PictureSetMember.set_id == set_id)
                ).all()
            )
        )

    assert members(frozen_id) == sorted(
        [ids["out-of-frozen.png"], ids["frozen-to-open.png"]]
    )
    assert members(open_id) == sorted([ids["into-open.png"], ids["open-to-frozen.png"]])
    assert result["applied_picture_ids"] == [ids["into-open.png"]]
    assert sorted(result["skipped_review_ids"]) == sorted(
        review.id for name, review in reviews.items() if name != "into-open.png"
    )
    assert {
        entry["review_id"]: entry["reasons"] for entry in result["skipped_moves"]
    } == {
        review.id: ['Nothing was changed: set "Frozen (lock)" is locked.']
        for name, review in reviews.items()
        if name != "into-open.png"
    }


def test_a_reference_folder_cannot_be_given_a_layout_over_http(server, tmp_path):
    """v1.11 ships the field disarmed.

    Arming it turns the automatic mover loose inside a tree the owner curates
    by hand, with no UI, no preview and no migration route in front of it. The
    Phase 5 machinery behind it is still exercised at the service level above -
    those tests insert the layout directly - so refusing here disarms the
    reachable surface without giving up the coverage.
    """
    folder_dir = str(tmp_path / "refs-layout")
    folder_id = _make_folder(server, folder_dir)

    client = TestClient(server.api)
    login = client.post(
        "/login", json={"username": "testuser", "password": "testpassword"}
    )
    assert login.status_code == 200, login.text

    armed = client.patch(
        f"/api/v1/reference-folders/{folder_id}",
        json={"layout": format_layout(DEFAULT_LAYOUT)},
    )
    assert armed.status_code == 400, armed.text
    assert "curate yourself" in armed.json()["detail"]

    # Turning it off stays available - that is the default and the way back.
    disarmed = client.patch(
        f"/api/v1/reference-folders/{folder_id}", json={"layout": None}
    )
    assert disarmed.status_code == 200, disarmed.text

    row = server.vault.db.run_task(lambda s: s.get(ReferenceFolder, folder_id))
    assert row.layout is None

    # An unrelated edit is not collateral damage.
    relabelled = client.patch(
        f"/api/v1/reference-folders/{folder_id}", json={"label": "still editable"}
    )
    assert relabelled.status_code == 200, relabelled.text


def test_removing_a_folder_deletes_its_pictures_and_keeps_its_files(server, tmp_path):
    """DELETE /reference-folders/{id} deletes the rows, never the files (#2355).

    The pictures go for good, curation included, not to the Scrapheap. A second
    folder's picture is the control: removal is scoped to the folder named.
    """
    doomed_dir = str(tmp_path / "refs-removed")
    kept_dir = str(tmp_path / "refs-kept")
    doomed_folder = _make_folder(server, doomed_dir)
    kept_folder = _make_folder(server, kept_dir)
    doomed_file = _make_image(os.path.join(doomed_dir, "gone.png"), (10, 20, 30))
    _make_image(os.path.join(kept_dir, "kept.png"), (200, 100, 50))
    _run_scan(server, doomed_folder, doomed_dir)
    _run_scan(server, kept_folder, kept_dir)
    doomed_id = _pictures(server, doomed_dir)[0].id
    kept_id = _pictures(server, kept_dir)[0].id
    _tag(server, doomed_id, "curated")

    def _add_to_set(session: Session):
        picture_set = PictureSet(name="Removed folder set")
        session.add(picture_set)
        session.commit()
        session.add(PictureSetMember(set_id=picture_set.id, picture_id=doomed_id))
        session.commit()

    server.vault.db.run_task(_add_to_set)

    client = _owner(server)
    doomed_link = _share(client, doomed_id)
    kept_link = _share(client, kept_id)
    assert _link_status(server, doomed_link, doomed_id) == 200
    removed = client.delete(f"/api/v1/reference-folders/{doomed_folder}")
    assert removed.status_code == 200, removed.text
    assert _link_status(server, doomed_link, doomed_id) in {401, 403}, (
        "a removed folder's picture kept its share link"
    )
    assert _link_status(server, kept_link, kept_id) == 200

    assert server.vault.db.run_task(lambda s: s.get(Picture, doomed_id)) is None, (
        "the row must be deleted outright, not kept or sent to the Scrapheap"
    )
    assert _tags(server, doomed_id) == []
    members = server.vault.db.run_task(
        lambda s: s.exec(
            select(PictureSetMember).where(PictureSetMember.picture_id == doomed_id)
        ).all()
    )
    assert members == []
    assert (
        server.vault.db.run_task(lambda s: s.get(ReferenceFolder, doomed_folder))
        is None
    )
    assert os.path.exists(doomed_file), "the owner's file must stay on disk"

    assert server.vault.db.run_task(lambda s: s.get(Picture, kept_id)) is not None


@pytest.mark.parametrize("removal", ["folder", "scan", "purge", "startup"])
def test_removing_a_picture_keeps_the_one_made_from_it(server, tmp_path, removal):
    """A generated picture names the picture it was made from until a face is
    matched, so for good when it has no face. Every way a vanished picture's row
    is deleted must let go of that link instead of failing on it. The scan and
    the purge only move the row to the Scrapheap, so the link stays with it."""
    source_dir = str(tmp_path / "refs-source")
    made_dir = str(tmp_path / "refs-made")
    source_folder = _make_folder(server, source_dir)
    made_folder = _make_folder(server, made_dir)
    source_file = _make_image(os.path.join(source_dir, "source.png"), (11, 22, 33))
    _make_image(os.path.join(source_dir, "other.png"), (90, 10, 70))
    _make_image(os.path.join(made_dir, "made.png"), (44, 55, 66))
    _run_scan(server, source_folder, source_dir)
    _run_scan(server, made_folder, made_dir)
    [source] = [
        p for p in _pictures(server, source_dir) if p.file_path.endswith("source.png")
    ]
    [made] = _pictures(server, made_dir)

    def _link(session: Session):
        session.get(Picture, made.id).source_picture_id = source.id
        session.commit()

    server.vault.db.run_task(_link)

    if removal == "folder":
        removed = _owner(server).delete(f"/api/v1/reference-folders/{source_folder}")
        assert removed.status_code == 200, removed.text
    else:
        os.remove(source_file)
        if removal == "scan":
            _run_scan(server, source_folder, source_dir)
        elif removal == "purge":
            task = MissingFilePurgeTask(server.vault.db, [source])
            assert task._run_task()["purged"] == 1
        else:
            server._cleanup_missing_pictures()

    kept = server.vault.db.run_task(lambda s: s.get(Picture, made.id))
    assert kept is not None
    if removal in ("scan", "purge"):
        assert _scrapheap_state(server, source.id)[0] is True
        assert kept.source_picture_id == source.id
        return
    assert server.vault.db.run_task(lambda s: s.get(Picture, source.id)) is None
    assert kept.source_picture_id is None


def test_removing_a_folder_refuses_while_a_locked_set_freezes_its_pictures(
    server, tmp_path
):
    """The removal deletes pictures for good, so a locked set's picture refuses
    it as its soft delete does; once the set is unlocked the folder goes."""
    folder_dir = str(tmp_path / "refs-locked")
    folder_id = _make_folder(server, folder_dir)
    _make_image(os.path.join(folder_dir, "frozen.png"), (10, 20, 30))
    _run_scan(server, folder_id, folder_dir)
    picture_id = _pictures(server, folder_dir)[0].id

    def _add_to_set(session: Session):
        picture_set = PictureSet(name="Frozen folder set")
        session.add(picture_set)
        session.commit()
        session.add(PictureSetMember(set_id=picture_set.id, picture_id=picture_id))
        session.commit()
        return picture_set.id

    set_id = server.vault.db.run_task(_add_to_set)

    def _set_locked(locked):
        def _write(session: Session):
            picture_set = session.get(PictureSet, set_id)
            picture_set.locked = locked
            session.add(picture_set)
            session.commit()

        server.vault.db.run_task(_write)

    _set_locked(True)
    client = _owner(server)

    refused = client.delete(f"/api/v1/reference-folders/{folder_id}")
    assert refused.status_code == 423, refused.text
    assert refused.json()["detail"]["code"] == "pictures_locked"
    assert server.vault.db.run_task(lambda s: s.get(Picture, picture_id)) is not None
    assert server.vault.db.run_task(lambda s: s.get(ReferenceFolder, folder_id))

    _set_locked(False)
    removed = client.delete(f"/api/v1/reference-folders/{folder_id}")
    assert removed.status_code == 200, removed.text
    assert server.vault.db.run_task(lambda s: s.get(Picture, picture_id)) is None
    assert server.vault.db.run_task(lambda s: s.get(ReferenceFolder, folder_id)) is None


# ---------------------------------------------------------------------------
# Share links die the moment a sweep deletes their picture
# ---------------------------------------------------------------------------


def _owner(server):
    client = TestClient(server.api)
    login = client.post(
        "/login", json={"username": "testuser", "password": "testpassword"}
    )
    assert login.status_code == 200, login.text
    return client


def _share(owner, picture_id):
    r = owner.post(
        "/api/v1/users/me/token",
        json={
            "description": "sweep link",
            "scope": "READ",
            "resource_type": "picture",
            "resource_id": picture_id,
        },
    )
    assert r.status_code == 200, r.text
    return r.json()["token"]


def _link_status(server, token, picture_id):
    return (
        TestClient(server.api)
        .get(
            f"/api/v1/pictures/{picture_id}/metadata",
            headers={"Authorization": f"Bearer {token}"},
        )
        .status_code
    )


def test_a_scan_closes_a_vanished_pictures_link_and_keeps_its_id(server, tmp_path):
    """The scan moves a vanished file's picture to the Scrapheap, then imports
    new files in the same pass. The row stays, so no newcomer can take its id,
    and the sweep closes its share links. The task comes from the vault's own
    finder."""
    owner = _owner(server)
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    doomed = _make_image(os.path.join(folder_dir, "gone.png"), (10, 20, 30))
    _run_scan(server, folder_id, folder_dir)
    [old] = _pictures(server, folder_dir)
    link = _share(owner, old.id)
    assert _link_status(server, link, old.id) == 200

    os.remove(doomed)
    _make_image(os.path.join(folder_dir, "newcomer.png"), (7, 200, 90))

    def _make_due(session: Session):
        session.get(ReferenceFolder, folder_id).last_scanned = None
        session.commit()

    server.vault.db.run_task(_make_due)
    finder = server.detached_finders[TaskType.REFERENCE_FOLDER_SCAN]
    task = finder.find_task()
    assert isinstance(task, ReferenceFolderScanTask), task
    assert task.params["folder_id"] == folder_id
    task._run_task()

    [new] = _live(server, folder_dir)
    assert new.file_path.endswith("newcomer.png")
    assert new.id != old.id, "the binned picture keeps its id"
    assert _scrapheap_state(server, old.id)[0] is True
    assert _link_status(server, link, old.id) in {401, 403}, (
        "a link opened a picture in the Scrapheap"
    )


def test_the_missing_file_purge_closes_a_vanished_pictures_link(server, tmp_path):
    owner = _owner(server)
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    doomed = _make_image(os.path.join(folder_dir, "gone.png"), (40, 50, 60))
    _run_scan(server, folder_id, folder_dir)
    [pic] = _pictures(server, folder_dir)
    # The folder still lists something, so the picture was deleted rather than
    # left behind on an unplugged drive.
    with open(os.path.join(folder_dir, "notes.txt"), "w") as handle:
        handle.write("kept")
    link = _share(owner, pic.id)
    assert _link_status(server, link, pic.id) == 200

    os.remove(doomed)
    finder = server.detached_finders[TaskType.MISSING_FILE_PURGE]
    finder._is_ready = lambda: True  # the root scan finder is detached here
    finder._cooldown_start = 0.0
    finder._cursor_id = pic.id - 1
    task = finder.find_task()
    assert task is not None
    assert task._run_task()["purged"] >= 1
    assert _scrapheap_state(server, pic.id)[0] is True
    assert _link_status(server, link, pic.id) in {401, 403}, (
        "a link opened a picture in the Scrapheap"
    )


def test_the_missing_file_purge_keeps_the_pictures_of_an_empty_mount_point(
    server, tmp_path
):
    """An unplugged drive often leaves its mount point behind, empty: a
    reference folder that lists nothing keeps its pictures."""
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    away = _make_image(os.path.join(folder_dir, "away.png"), (70, 80, 90))
    _run_scan(server, folder_id, folder_dir)
    [pic] = _pictures(server, folder_dir)

    os.remove(away)
    finder = server.detached_finders[TaskType.MISSING_FILE_PURGE]
    finder._is_ready = lambda: True  # the root scan finder is detached here
    finder._cooldown_start = 0.0
    finder._cursor_id = pic.id - 1
    task = finder.find_task()
    assert task is not None
    task._run_task()
    assert server.vault.db.run_task(lambda s: s.get(Picture, pic.id)) is not None


def test_the_missing_file_purge_bins_the_last_file_deleted_from_a_subfolder(
    server, tmp_path
):
    """Below a reference folder that is there, a missing file was deleted,
    even when it leaves its own folder empty."""
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    _make_image(os.path.join(folder_dir, "kept.png"), (10, 20, 30))
    gone = _make_image(os.path.join(folder_dir, "sub", "gone.png"), (70, 80, 90))
    _run_scan(server, folder_id, folder_dir)
    [pic] = [p for p in _pictures(server, folder_dir) if p.file_path == gone]

    os.remove(gone)
    finder = server.detached_finders[TaskType.MISSING_FILE_PURGE]
    finder._is_ready = lambda: True  # the root scan finder is detached here
    finder._cooldown_start = 0.0
    finder._cursor_id = pic.id - 1
    task = finder.find_task()
    assert task is not None
    task._run_task()
    assert _scrapheap_state(server, pic.id)[0] is True


def test_the_missing_file_purge_keeps_a_binned_pictures_thumbnail(server, tmp_path):
    """The Scrapheap shows the thumbnail; emptying it removes the thumbnail.
    A file beside the picture with its render's name is the owner's own and
    stays."""
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    owners = _make_image(
        os.path.join(folder_dir, f"gone{ORIENTED_CACHE_SUFFIX}.png"), (10, 20, 30)
    )
    gone = _make_image(os.path.join(folder_dir, "gone.png"), (95, 1, 1))
    _run_scan(server, folder_id, folder_dir)
    [pic] = [p for p in _pictures(server, folder_dir) if p.file_path == gone]
    thumbnail = ImageUtils.get_thumbnail_path(server.vault.image_root, gone)
    assert os.path.isfile(thumbnail)

    os.remove(gone)
    assert _purge_with(server, server.vault.db, [pic])["purged"] == 1
    assert os.path.isfile(thumbnail)
    assert os.path.isfile(owners)


# ---------------------------------------------------------------------------
# A deleted picture's hold goes with it: the next picture can take its id
# ---------------------------------------------------------------------------


def test_removing_a_folder_drops_the_holds_on_its_pictures(server, tmp_path):
    """The files stay on disk, so a hold on one of them would never lift."""
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    path = _make_image(os.path.join(folder_dir, "pic.png"), (10, 20, 30))
    _run_scan(server, folder_id, folder_dir)
    [pic] = _pictures(server, folder_dir)
    holds = server.vault.db.unprocessable_images
    holds.mark_unprocessable(pic.id, path)
    assert holds.is_suppressed(pic.id)

    removed = _owner(server).delete(f"/api/v1/reference-folders/{folder_id}")
    assert removed.status_code == 200, removed.text
    assert not holds.is_suppressed(pic.id)


def _held_in_an_emptied_subfolder(server, folder_dir, monkeypatch):
    """A picture whose file was the last in its subfolder, held as unreachable.

    The hold judges by the library folders as it last read them, which can be
    from before this reference folder was added. It then reads the empty
    subfolder as an unplugged drive, while the scan, the purge and the
    start-up cleanup judge the file deleted. The registry is pinned to that
    stale read, so the hold lasts until something drops it.
    """
    holds = server.vault.db.unprocessable_images
    monkeypatch.setattr(holds, "_read_library_locations", None)
    monkeypatch.setattr(holds, "_library_locations", ((server.vault.image_root,), ()))
    folder_id = _make_folder(server, folder_dir)
    _make_image(os.path.join(folder_dir, "kept.png"), (10, 20, 30))
    gone = _make_image(os.path.join(folder_dir, "sub", "gone.png"), (70, 80, 90))
    _run_scan(server, folder_id, folder_dir)
    [pic] = [p for p in _pictures(server, folder_dir) if p.file_path == gone]
    os.remove(gone)
    holds.mark_unreachable(pic.id, gone)
    assert holds.is_suppressed(pic.id)
    return folder_id, pic


def test_a_scan_drops_the_hold_on_a_picture_it_bins(server, tmp_path, monkeypatch):
    folder_dir = str(tmp_path / "refs")
    folder_id, pic = _held_in_an_emptied_subfolder(server, folder_dir, monkeypatch)

    _run_scan(server, folder_id, folder_dir)
    assert _scrapheap_state(server, pic.id)[0] is True
    assert not server.vault.db.unprocessable_images.is_suppressed(pic.id)


def test_the_missing_file_purge_drops_the_hold_on_a_picture_it_bins(
    server, tmp_path, monkeypatch
):
    _, pic = _held_in_an_emptied_subfolder(server, str(tmp_path / "refs"), monkeypatch)

    assert _purge_with(server, server.vault.db, [pic])["purged"] == 1
    assert not server.vault.db.unprocessable_images.is_suppressed(pic.id)


def test_the_startup_cleanup_drops_the_hold_on_a_picture_it_deletes(
    server, tmp_path, monkeypatch
):
    """The background jobs start before ``--cleanup-missing-pictures`` runs."""
    _, pic = _held_in_an_emptied_subfolder(server, str(tmp_path / "refs"), monkeypatch)

    server._cleanup_missing_pictures()
    assert server.vault.db.run_task(lambda s: s.get(Picture, pic.id)) is None
    assert not server.vault.db.unprocessable_images.is_suppressed(pic.id)


def _purge_with(server, database, snapshot):
    """A purge task wired as the vault's finder wires it, on ``database``."""
    return MissingFilePurgeTask(
        database=database,
        pictures=snapshot,
        reference_folder_roots=lambda: server.vault.reference_folder_roots(
            validated=False
        ),
        reference_folder_mount_points=server.vault.reference_folder_mount_points,
    )._run_task()


def test_the_purge_sweep_keeps_a_picture_moved_after_it_looked(server, tmp_path):
    """The purge sweep reads a batch and deletes by id later: the same window.

    The move-pictures route moves the file, so the sweep finds the old path
    empty, and then repoints the row before the sweep's write runs. Deleting
    then removes a row that names a live file, and also writes a
    ``file_removed=True`` ledger row that stops the old path from being
    imported again. A stale decision writes neither.
    """
    source_dir = str(tmp_path / "refs")
    source_id = _make_folder(server, source_dir)
    destination_dir = str(tmp_path / "dest")
    destination_id = _make_folder(server, destination_dir)
    original = _make_image(os.path.join(source_dir, "mira_042.png"), (10, 20, 30))
    _make_image(os.path.join(source_dir, "kept.png"), (200, 100, 50))
    _run_scan(server, source_id, source_dir)
    picture_id = next(
        p.id for p in _pictures(server, source_dir) if p.file_path == original
    )
    set_id = _curate(server, picture_id, "Moved during a purge")

    snapshot = server.vault.db.run_immediate_read_task(
        lambda s: [s.get(Picture, picture_id)]
    )
    landed = os.path.join(destination_dir, "mira_042.png")
    os.rename(original, landed)
    database = _WriteBetween(
        server.vault.db,
        "_purge_pictures",
        lambda: _repoint(server, picture_id, landed, destination_id),
    )
    result = _purge_with(server, database, snapshot)

    assert database.fired, "the repoint must land inside the window under test"
    assert _curation(server, picture_id) == {
        "file_path": landed,
        "reference_folder_id": destination_id,
        "description": "keepme",
        "score": 4,
        "set_ids": [set_id],
        "tags": ["mira"],
    }, "a row pointed at a live file after the sweep read it must not be purged"
    assert result == {
        "purged": 0,
        "repaired": 0,
        "deferred": 0,
        "scrapheaped_picture_ids": [],
    }, result
    assert _ledger_rows(server, original) == [], (
        "a purge that did not happen must not bar the old path from import"
    )


def test_the_purge_sweep_keeps_a_row_whose_file_came_back(server, tmp_path):
    """A file back at its path by the time the purge is queued keeps its row.

    The row is untouched, so only a fresh look at the disk shows the purge no
    longer holds. Purging anyway would also write a ``file_removed=True``
    ledger row that keeps the live file out of the library for good. The file
    comes back while the sweep reads the move journal, after its first look.
    """
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    original = _make_image(os.path.join(folder_dir, "mira_042.png"), (10, 20, 30))
    _make_image(os.path.join(folder_dir, "kept.png"), (200, 100, 50))
    _run_scan(server, folder_id, folder_dir)
    picture_id = next(
        p.id for p in _pictures(server, folder_dir) if p.file_path == original
    )
    set_id = _curate(server, picture_id, "Returned during a purge")

    snapshot = server.vault.db.run_immediate_read_task(
        lambda s: [s.get(Picture, picture_id)]
    )
    parked = str(tmp_path / "parked" / "mira_042.png")
    os.makedirs(os.path.dirname(parked))
    os.rename(original, parked)
    database = _WriteBetween(
        server.vault.db, "_load_move_journal", lambda: os.rename(parked, original)
    )
    result = _purge_with(server, database, snapshot)

    assert database.fired, "the file must come back inside the window under test"
    assert _curation(server, picture_id) == {
        "file_path": original,
        "reference_folder_id": folder_id,
        "description": "keepme",
        "score": 4,
        "set_ids": [set_id],
        "tags": ["mira"],
    }, "a row whose file is back must not be purged"
    assert result == {
        "purged": 0,
        "repaired": 0,
        "deferred": 0,
        "scrapheaped_picture_ids": [],
    }, result
    assert _ledger_rows(server, original) == [], (
        "a purge that did not happen must not bar the path from import"
    )


def test_the_purge_sweep_keeps_the_rows_of_a_folder_that_dropped_before_its_write(
    server, tmp_path, monkeypatch
):
    """A share that drops after the location check keeps its rows.

    The sweep looks at the file, then at its folder, then queues the purge. A
    share that is away for the first look, answers the location check and
    drops again makes every file on it read as deleted. Purging would also
    write a ``file_removed=True`` ledger row that keeps the file out of the
    library once the share is back.
    """
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    on_share = _make_image(os.path.join(folder_dir, "mira_042.png"), (10, 20, 30))
    _make_image(os.path.join(folder_dir, "kept.png"), (200, 100, 50))
    _run_scan(server, folder_id, folder_dir)
    [pic] = [p for p in _pictures(server, folder_dir) if p.file_path == on_share]

    away = str(tmp_path / "away")
    os.rename(folder_dir, away)
    answers = []

    def share_answers_once(file_path, roots, mount_points=()):
        if answers:
            return file_location_is_unreachable(file_path, roots, mount_points)
        os.rename(away, folder_dir)
        try:
            answers.append(file_location_is_unreachable(file_path, roots, mount_points))
        finally:
            os.rename(folder_dir, away)
        return answers[0]

    monkeypatch.setattr(
        "pixlstash.tasks.missing_file_purge_task.file_location_is_unreachable",
        share_answers_once,
    )
    try:
        result = _purge_with(server, server.vault.db, [pic])
    finally:
        os.rename(away, folder_dir)

    assert answers == [False], "the share must answer the location check"
    assert result == {
        "purged": 0,
        "repaired": 0,
        "deferred": 0,
        "scrapheaped_picture_ids": [],
    }, result
    assert server.vault.db.run_task(lambda s: s.get(Picture, pic.id)), (
        "a row in a folder that dropped before the purge must be kept"
    )
    assert _ledger_rows(server, on_share) == [], (
        "a purge that did not happen must not bar the path from import"
    )


@pytest.mark.parametrize(
    ("sweep", "module", "last_ask"),
    [
        ("purge", "pixlstash.tasks.missing_file_purge_task", 2),
        ("start", "pixlstash.services.scrapheap_service", 1),
        ("scan", "pixlstash.tasks.reference_folder_scan_task", 1),
    ],
)
def test_a_share_that_is_back_when_its_folder_is_asked_keeps_its_rows(
    server, tmp_path, monkeypatch, sweep, module, last_ask
):
    """A share is away when a sweep looks for a file and back when it asks the
    folder. The folder answers, but the look before it found nothing only
    because the share was away."""
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    on_share = _make_image(os.path.join(folder_dir, "mira_042.png"), (10, 20, 30))
    _make_image(os.path.join(folder_dir, "kept.png"), (200, 100, 50))
    _run_scan(server, folder_id, folder_dir)
    [pic] = [p for p in _pictures(server, folder_dir) if p.file_path == on_share]
    away = str(tmp_path / "mira_042.png")
    os.rename(on_share, away)
    asked = []

    def share_is_back(file_path, roots, mount_points=()):
        # The start-up sweep asks about the rows other tests left behind too.
        if file_path == on_share:
            asked.append(file_path)
            if len(asked) == last_ask:
                os.rename(away, on_share)
        return file_location_is_unreachable(file_path, roots, mount_points)

    monkeypatch.setattr(f"{module}.file_location_is_unreachable", share_is_back)
    if sweep == "purge":
        _purge_with(server, server.vault.db, [pic])
    elif sweep == "start":
        server._cleanup_missing_pictures()
    else:
        _run_scan(server, folder_id, folder_dir)

    assert asked == [on_share] * last_ask
    assert server.vault.db.run_task(lambda s: s.get(Picture, pic.id)) is not None
    assert _ledger_rows(server, on_share) == []


def _looked_from(monkeypatch, check, path):
    """Record the thread each ``os.path.<check>`` call on *path* runs on."""
    threads = []
    real = getattr(os.path, check)

    def recording(candidate):
        if candidate == path:
            threads.append(threading.current_thread())
        return real(candidate)

    monkeypatch.setattr(os.path, check, recording)
    return threads


def test_the_scan_looks_at_the_disk_before_its_write_not_in_it(
    server, tmp_path, monkeypatch
):
    """A stat inside the write would hold up every write while a share hangs."""
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    gone = _make_image(os.path.join(folder_dir, "gone.png"), (10, 20, 30))
    _make_image(os.path.join(folder_dir, "kept.png"), (200, 100, 50))
    _run_scan(server, folder_id, folder_dir)
    os.remove(gone)
    writer = server.vault.db.run_task(lambda _session: threading.current_thread())

    looked_from = _looked_from(monkeypatch, "lexists", gone)
    assert _run_scan(server, folder_id, folder_dir)["removed_count"] == 1

    assert looked_from, "no look at the path was recorded"
    assert writer not in looked_from, "the scan looked at the disk inside its write"


def test_the_scan_asks_about_each_folder_once_before_its_write(
    server, tmp_path, monkeypatch
):
    """On a share each location check lists the folder over the network."""
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    gone = [
        _make_image(os.path.join(folder_dir, f"gone_{n}.png"), (10 * n, 20, 30))
        for n in range(1, 4)
    ]
    _make_image(os.path.join(folder_dir, "kept.png"), (200, 100, 50))
    _run_scan(server, folder_id, folder_dir)
    for path in gone:
        os.remove(path)
    asked = []

    def recording(file_path, roots, mount_points=()):
        asked.append(file_path)
        return file_location_is_unreachable(file_path, roots, mount_points)

    monkeypatch.setattr(
        "pixlstash.tasks.reference_folder_scan_task.file_location_is_unreachable",
        recording,
    )
    assert _run_scan(server, folder_id, folder_dir)["removed_count"] == 3

    assert len(asked) == 1, asked


def test_the_scan_asks_about_a_folder_after_its_last_look_in_it(
    server, tmp_path, monkeypatch
):
    """A folder's location check comes after the last look at a file in it.

    A share lists a folder short, so two files on it are missing from the
    walk: one was deleted meanwhile, the other is still there. A share that
    drops after answering for the deleted file makes a later look at the
    other find nothing, and the earlier answer says nothing about that look.
    """
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    on_share = [
        _make_image(os.path.join(folder_dir, f"mira_{n}.png"), (10 * n, 20, 30))
        for n in (1, 2)
    ]
    _make_image(os.path.join(folder_dir, "kept.png"), (200, 100, 50))
    _run_scan(server, folder_id, folder_dir)

    # Out of the folder for the walk: the listing that came back short.
    os.makedirs(tmp_path / "parked")
    parked = {
        path: str(tmp_path / "parked" / os.path.basename(path)) for path in on_share
    }
    for path, aside in parked.items():
        os.rename(path, aside)
    deleted = []
    real_lexists = os.path.lexists

    def first_look_finds_it_deleted(path):
        # The scan looks at the files in a set's order, so whichever it looks
        # at first is the deleted one; the other is back on the share by then.
        if path in parked and not deleted:
            deleted.append(path)
            [other] = set(parked) - {path}
            os.rename(parked[other], other)
        return real_lexists(path)

    away = str(tmp_path / "away")
    answers = []

    def share_drops_after_answering(file_path, roots, mount_points=()):
        answers.append(file_location_is_unreachable(file_path, roots, mount_points))
        if len(answers) == 1:
            os.rename(folder_dir, away)
        return answers[-1]

    monkeypatch.setattr(os.path, "lexists", first_look_finds_it_deleted)
    monkeypatch.setattr(
        "pixlstash.tasks.reference_folder_scan_task.file_location_is_unreachable",
        share_drops_after_answering,
    )
    try:
        _run_scan(server, folder_id, folder_dir)
    finally:
        os.rename(away, folder_dir)

    assert answers == [False], "the share must answer the location check"
    [back] = set(parked) - set(deleted)
    assert sorted(
        os.path.basename(p.file_path) for p in _live(server, folder_dir)
    ) == sorted(["kept.png", os.path.basename(back)]), (
        "a file still on the share must keep its row"
    )


def test_the_purge_sweep_looks_at_the_disk_before_its_write_not_in_it(
    server, tmp_path, monkeypatch
):
    """A stat inside the write would hold up every write while a share hangs."""
    folder_dir = str(tmp_path / "refs")
    folder_id = _make_folder(server, folder_dir)
    gone = _make_image(os.path.join(folder_dir, "gone.png"), (10, 20, 30))
    _make_image(os.path.join(folder_dir, "kept.png"), (200, 100, 50))
    _run_scan(server, folder_id, folder_dir)
    [pic] = [p for p in _pictures(server, folder_dir) if p.file_path == gone]
    os.remove(gone)
    writer = server.vault.db.run_task(lambda _session: threading.current_thread())

    looked_from = _looked_from(monkeypatch, "isfile", gone)
    assert _purge_with(server, server.vault.db, [pic])["purged"] == 1

    assert looked_from, "no look at the path was recorded"
    assert writer not in looked_from, "the sweep looked at the disk inside its write"


class _RecordingWatcher:
    """Notes what the vault asks its folder watcher for."""

    def __init__(self):
        self.watched = []
        self.unwatched = []

    def watch_folder(self, folder_id, path):
        self.watched.append((folder_id, path))

    def unwatch_folder(self, folder_id, keep_pending=False):
        # With how many watches were set by then, so a test sees the order.
        self.unwatched.append((folder_id, len(self.watched), keep_pending))


def test_a_reference_folder_is_watched_again_once_its_drive_is_back(
    server, tmp_path, monkeypatch
):
    """The watch is asked for before every scan, which does nothing while one
    runs. A folder that was unreachable gets a new one.

    Wrong if a folder missing at start-up, or gone and back since, has no new
    watch when it is scanned; or if a watch that could not be renewed once is
    never asked for again.
    """
    folder_dir = str(tmp_path / "drive" / "photos")
    folder_id = _make_folder(server, folder_dir)
    finder = server.detached_finders[TaskType.REFERENCE_FOLDER_SCAN]
    watcher = _RecordingWatcher()
    monkeypatch.setattr(server.vault, "_ref_folder_watcher", watcher)

    def scan_offered(status):
        def make_due(session: Session):
            row = session.get(ReferenceFolder, folder_id)
            row.status = status
            row.last_scanned = None
            session.commit()

        server.vault.db.run_task(make_due)
        task = finder.find_task()
        return task is not None and task.params["folder_id"] == folder_id

    watch = (folder_id, folder_dir)
    try:
        # Back before any scan saw it missing: start-up left it without a watch.
        assert scan_offered(ReferenceFolderStatus.ACTIVE)
        assert (watcher.watched, watcher.unwatched) == ([watch], [])

        os.rmdir(folder_dir)
        assert not scan_offered(ReferenceFolderStatus.ACTIVE)
        os.mkdir(folder_dir)
        assert scan_offered(ReferenceFolderStatus.MOUNT_ERROR)
        assert watcher.unwatched == [(folder_id, 1, True)], (
            "the old watch goes first, and the changes it saw are still reported"
        )
        assert watcher.watched == [watch, watch]

        with monkeypatch.context() as broken:

            def unwatch_fails(folder_id, keep_pending=False):
                raise OSError("the old watch could not be closed")

            broken.setattr(watcher, "unwatch_folder", unwatch_fails)
            assert scan_offered(ReferenceFolderStatus.MOUNT_ERROR)
        assert watcher.watched == [watch, watch]
        assert scan_offered(ReferenceFolderStatus.ACTIVE)
        assert watcher.watched == [watch, watch, watch], "asked again"
    finally:
        # Not left due, or a later test's finder would take this folder first.
        def settle(session: Session):
            session.get(ReferenceFolder, folder_id).last_scanned = time.time()
            session.commit()

        server.vault.db.run_task(settle)
