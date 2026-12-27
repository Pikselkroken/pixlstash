"""Tests for SnapshotService - creation, listing, deletion, and GFS retention."""

import errno
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import closing, contextmanager
from types import SimpleNamespace

import pytest
from sqlalchemy import event, text, update as sa_update
from sqlalchemy.engine import Engine
from sqlmodel import select

from pixlstash.database import DBPriority, _compute_picture_metadata_hash
from pixlstash.db_models import Picture, User
from pixlstash.db_models.picture_likeness import (
    PictureLikeness,
    PictureLikenessFrontier,
    PictureLikenessQueue,
)
from pixlstash.db_models.snapshot import Snapshot
from pixlstash.server import Server
from pixlstash.services import snapshot_service
from pixlstash.services.snapshot_service import GFS_KEEP_MONTHLY, GFS_KEEP_WEEKLY
from pixlstash.utils.snapshot_compression import materialize_snapshot
from tests.utils import wipe_tables


@contextmanager
def _open_snapshot(server, cp):
    """Yield a sqlite3 connection to a snapshot, decompressing if compressed.

    Snapshots are stored zstd-compressed on disk, so tests that want to peek
    at the raw rows must materialize a plain .sqlite first.
    """
    abs_path = os.path.join(server.vault.image_root, cp.relative_path)
    tmp_dir = tempfile.mkdtemp(prefix="pixlstash_test_snap_")
    tmp_sqlite = os.path.join(tmp_dir, "snap.sqlite")
    try:
        materialize_snapshot(abs_path, tmp_sqlite)
        with closing(sqlite3.connect(tmp_sqlite)) as conn:
            yield conn
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


@pytest.fixture(scope="module")
def server():
    with tempfile.TemporaryDirectory() as tmp:
        config_path = f"{tmp}/server-config.json"
        # Disable background workers so finders (QualityTask etc.) don't write
        # to `picture` between a test's last write and the restore call.
        with open(config_path, "w") as fh:
            json.dump({"disable_background_workers": True}, fh)
        with Server(config_path) as srv:
            yield srv


@pytest.fixture(autouse=True)
def clean_db(server):
    """Wipe DB rows and snapshot files before each test."""

    server.vault.db.run_task(
        wipe_tables,
        [
            Snapshot,
            PictureLikeness,
            PictureLikenessQueue,
            PictureLikenessFrontier,
            Picture,
        ],
    )

    cp_dir = os.path.join(server.vault.image_root, "snapshots")
    if os.path.isdir(cp_dir):
        shutil.rmtree(cp_dir)
    yield


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _count_db_snapshots(server) -> int:
    from sqlmodel import func, select

    return server.vault.db.run_immediate_read_task(
        lambda s: s.exec(select(func.count()).select_from(Snapshot)).one()
    )


def test_new_snapshot_contains_no_portable_identity_and_is_private(server):
    marker = "NEW-SNAPSHOT-PORTABLE-SECRET-19ab"

    def _seed(session):
        session.add(
            User(
                username=f"user-{marker}",
                password_hash=f"password-{marker}",
                hidden_tags=f'["{marker}"]',
            )
        )
        session.commit()

    server.vault.db.run_task(_seed)
    try:
        snapshot = server.vault.snapshot_service.create_snapshot("MANUAL")
        archive = os.path.join(server.vault.image_root, snapshot.relative_path)
        if os.name != "nt":
            # Windows synthesises st_mode from the read-only attribute (0o666
            # for any writable file), so no chmod can ever make this hold
            # there; access is the directory ACL's job. The identity
            # assertions below are the test's point and run everywhere.
            assert os.stat(archive).st_mode & 0o777 == 0o600
        with _open_snapshot(server, snapshot) as connection:
            for table in ("user", "usertoken", "guest_session", "guest_score"):
                assert connection.execute(
                    f"SELECT COUNT(*) FROM {table}"
                ).fetchone() == (0,)
            database_path = connection.execute("PRAGMA database_list").fetchone()[2]
            assert marker.encode() not in Path(database_path).read_bytes()
    finally:
        server.vault.db.run_task(
            lambda session: (
                session.exec(text("DELETE FROM user")),
                session.commit(),
            )
        )


def _add_pictures(server, count: int = 3):
    def _do(session):
        for i in range(count):
            session.add(Picture(file_path=f"pic_{i}.jpg", filename=f"pic_{i}.jpg"))
        session.commit()

    server.vault.db.run_task(_do)


# ---------------------------------------------------------------------------
# create_snapshot: files and DB row are created
# ---------------------------------------------------------------------------


def test_create_manual_snapshot_creates_files_and_row(server):
    cp = server.vault.snapshot_service.create_snapshot("MANUAL", label="my label")

    assert cp.id is not None
    assert cp.kind == "MANUAL"
    assert cp.label == "my label"

    abs_snapshot = os.path.join(server.vault.image_root, cp.relative_path)
    assert os.path.isfile(abs_snapshot), "Snapshot .sqlite must exist on disk"

    abs_manifest = os.path.join(server.vault.image_root, cp.manifest_relative_path)
    assert os.path.isfile(abs_manifest), "Manifest .json must exist on disk"


def test_snapshot_manifest_contains_expected_keys(server):
    _add_pictures(server, count=2)
    cp = server.vault.snapshot_service.create_snapshot("MANUAL")

    abs_manifest = os.path.join(server.vault.image_root, cp.manifest_relative_path)
    with open(abs_manifest) as fh:
        manifest = json.load(fh)

    assert "picture_count" in manifest
    assert "picture_ids" in manifest
    assert "schema_version" in manifest


def test_snapshot_picture_count_matches(server):
    _add_pictures(server, count=4)
    cp = server.vault.snapshot_service.create_snapshot("MANUAL")

    assert cp.picture_count == 4

    abs_manifest = os.path.join(server.vault.image_root, cp.manifest_relative_path)
    with open(abs_manifest) as fh:
        manifest = json.load(fh)
    assert manifest["picture_count"] == 4
    assert len(manifest["picture_ids"]) == 4


def test_null_hashes_cost_a_few_statements_per_batch_not_per_picture(server):
    """A library upgraded across the hash resets keeps NULL ``metadata_hash``
    on untouched pictures until a snapshot hashes them. 1,080 NULL rows (three
    batches of 500), interleaved with stored ones, must cost a handful of
    statements, not five per picture, and the sidecar must still hold the
    per-picture helper's digest for each one."""
    _add_pictures(server, count=1200)
    table = Picture.__table__

    def _null_most_hashes(session):
        ids = list(session.exec(select(Picture.id).order_by(Picture.id)).all())
        null_ids = [pid for index, pid in enumerate(ids) if index % 10]
        session.execute(
            sa_update(table).where(table.c.id.in_(null_ids)).values(metadata_hash=None)
        )
        session.commit()
        stored = dict(session.exec(select(Picture.id, Picture.metadata_hash)).all())
        return {
            str(pid): stored[pid] or _compute_picture_metadata_hash(session, pid)
            for pid in ids
        }

    expected = server.vault.db.run_task(_null_most_hashes)
    statements = []

    def _record(_conn, _cursor, statement, _params, _context, _many):
        statements.append(statement)

    # Every engine: the manifest is read from the snapshot's copy, not the live one.
    event.listen(Engine, "before_cursor_execute", _record)
    try:
        snapshot = server.vault.snapshot_service.create_snapshot("MANUAL")
    finally:
        event.remove(Engine, "before_cursor_execute", _record)

    assert len(statements) <= 40, f"{len(statements)} statements for 1,080 NULLs"
    assert server.vault.snapshot_service.load_picture_hashes(snapshot.id) == expected


def test_a_snapshot_stores_the_hashes_it_computes(server):
    """The hashes a snapshot computes for NULL rows are stored on the live
    rows, so the next snapshot and the restore preview read them instead of
    hashing the whole library again."""
    _add_pictures(server, count=3)

    def _null_all_hashes(session):
        session.execute(sa_update(Picture.__table__).values(metadata_hash=None))
        session.commit()

    server.vault.db.run_task(_null_all_hashes)
    snapshot = server.vault.snapshot_service.create_snapshot("MANUAL")

    stored = server.vault.db.run_immediate_read_task(
        lambda session: session.exec(select(Picture.id, Picture.metadata_hash)).all()
    )
    assert {str(pid): h for pid, h in stored} == (
        server.vault.snapshot_service.load_picture_hashes(snapshot.id)
    )


# ---------------------------------------------------------------------------
# list_snapshots and get_snapshot
# ---------------------------------------------------------------------------


def test_list_snapshots_returns_all(server):
    server.vault.snapshot_service.create_snapshot("MANUAL")
    server.vault.snapshot_service.create_snapshot("OPPORTUNISTIC")

    cps = server.vault.snapshot_service.list_snapshots()
    assert len(cps) == 2


def test_list_snapshots_ordered_newest_first(server):
    cp1 = server.vault.snapshot_service.create_snapshot("MANUAL", label="first")
    cp2 = server.vault.snapshot_service.create_snapshot("MANUAL", label="second")

    cps = server.vault.snapshot_service.list_snapshots()
    assert cps[0].id == cp2.id, "Newest snapshot should be first"
    assert cps[1].id == cp1.id


def test_get_snapshot_returns_correct_row(server):
    cp = server.vault.snapshot_service.create_snapshot("MANUAL")
    fetched = server.vault.snapshot_service.get_snapshot(cp.id)

    assert fetched is not None
    assert fetched.id == cp.id
    assert fetched.kind == "MANUAL"


def test_get_snapshot_nonexistent_returns_none(server):
    result = server.vault.snapshot_service.get_snapshot(9999)
    assert result is None


# ---------------------------------------------------------------------------
# delete_snapshot removes row and files
# ---------------------------------------------------------------------------


def test_delete_snapshot_removes_row_and_files(server):
    cp = server.vault.snapshot_service.create_snapshot("MANUAL")
    abs_snapshot = os.path.join(server.vault.image_root, cp.relative_path)
    abs_manifest = os.path.join(server.vault.image_root, cp.manifest_relative_path)
    abs_hashes = os.path.join(
        server.vault.image_root,
        server.vault.snapshot_service._hashes_relative_path(cp.manifest_relative_path),
    )
    assert os.path.isfile(abs_snapshot)
    assert os.path.isfile(abs_manifest)
    assert os.path.isfile(abs_hashes), "Hash sidecar should be written"

    deleted = server.vault.snapshot_service.delete_snapshot(cp.id)

    assert deleted is True
    assert server.vault.snapshot_service.get_snapshot(cp.id) is None
    assert not os.path.isfile(abs_snapshot), "Snapshot file should be removed"
    assert not os.path.isfile(abs_manifest), "Manifest file should be removed"
    assert not os.path.isfile(abs_hashes), "Hash sidecar should be removed"


def test_delete_nonexistent_snapshot_returns_false(server):
    result = server.vault.snapshot_service.delete_snapshot(9999)
    assert result is False


# ---------------------------------------------------------------------------
# A snapshot that fails leaves nothing behind
# ---------------------------------------------------------------------------


def _snapshot_files(server) -> set[str]:
    root = os.path.join(server.vault.image_root, "snapshots")
    return {
        os.path.join(folder, name)
        for folder, _dirs, names in os.walk(root)
        for name in names
    }


@pytest.mark.parametrize("failing_step", ["compression", "row"])
def test_a_snapshot_that_fails_leaves_no_files(server, monkeypatch, failing_step):
    # No row is recorded for a failed snapshot, so nothing would ever remove
    # what it wrote: a full disk would keep a partial archive for good.
    maps_dir = os.path.join(server.vault.image_root, snapshot_service.SKIN_DETAIL_DIR)
    os.makedirs(maps_dir, exist_ok=True)
    layer = Path(maps_dir, "test-failed-snapshot-layer.npz")
    layer.write_bytes(b"test-map")

    if failing_step == "compression":
        expected = OSError

        def _fail(src_sqlite_path, dst_zst_path):
            with open(dst_zst_path, "wb") as dst:
                dst.write(b"test-partial-archive")
            raise OSError(errno.ENOSPC, "No space left on device", dst_zst_path)

        monkeypatch.setattr(snapshot_service, "compress_snapshot", _fail)
    else:
        expected = sqlite3.OperationalError

        def _fail(**_fields):
            raise sqlite3.OperationalError("database or disk is full")

        monkeypatch.setattr(snapshot_service, "Snapshot", _fail)

    try:
        with pytest.raises(expected):
            server.vault.snapshot_service.create_snapshot("MANUAL")
        assert _snapshot_files(server) == set()
        assert _count_db_snapshots(server) == 0
        assert layer.exists(), "the clean-up removed the live skin-detail map"
    finally:
        layer.unlink(missing_ok=True)


def test_a_snapshot_whose_library_closes_while_it_compresses_leaves_no_files(
    monkeypatch,
):
    compress = snapshot_service.compress_snapshot
    with tempfile.TemporaryDirectory() as tmp:
        config_path = f"{tmp}/server-config.json"
        with open(config_path, "w") as fh:
            json.dump({"disable_background_workers": True}, fh)
        with Server(config_path) as closing_server:

            def _compress_then_close(src_sqlite_path, dst_zst_path):
                byte_size = compress(src_sqlite_path, dst_zst_path)
                closing_server.vault.db.close()
                return byte_size

            monkeypatch.setattr(
                snapshot_service, "compress_snapshot", _compress_then_close
            )
            with pytest.raises(RuntimeError, match="closed"):
                closing_server.vault.snapshot_service.create_snapshot("MANUAL")
            assert _snapshot_files(closing_server) == set()


# ---------------------------------------------------------------------------
# Files that no row names are settled when the vault opens
# ---------------------------------------------------------------------------


def _drop_row(server, cp) -> None:
    """Leave the files of *cp* as a stop just before its row was saved does."""

    def _do(session):
        session.delete(session.get(Snapshot, cp.id))
        session.commit()

    server.vault.db.run_task(_do)


def _pass_the_age_limit(monkeypatch) -> None:
    later = time.time() + snapshot_service.SNAPSHOT_SCRATCH_MAX_AGE_SECONDS + 3600
    monkeypatch.setattr(snapshot_service, "time", SimpleNamespace(time=lambda: later))


def _write_test_map(server) -> Path:
    layer = Path(
        server.vault.image_root,
        snapshot_service.SKIN_DETAIL_DIR,
        "test-unlisted-snapshot-layer.npz",
    )
    layer.parent.mkdir(exist_ok=True)
    layer.write_bytes(b"test-map")
    return layer


def test_the_next_start_settles_what_a_stopped_snapshot_left(monkeypatch):
    class _Killed(BaseException):
        """The process ends here, so no clean-up runs."""

    def _half_written(_src_sqlite_path, dst_zst_path):
        Path(dst_zst_path).write_bytes(b"test-partial-archive")
        raise _Killed

    with tempfile.TemporaryDirectory() as tmp:
        config_path = f"{tmp}/server-config.json"
        with open(config_path, "w") as fh:
            json.dump({"disable_background_workers": True}, fh)
        with Server(config_path) as first:
            service = first.vault.snapshot_service
            _write_test_map(first)
            _add_pictures(first, count=2)
            listed = service.create_snapshot("MANUAL")
            stopped = service.create_snapshot("DAILY")
            _drop_row(first, stopped)
            whole = _snapshot_files(first)
            with monkeypatch.context() as patched:
                patched.setattr(snapshot_service, "compress_snapshot", _half_written)
                with pytest.raises(_Killed):
                    service.create_snapshot("MANUAL")
            half = _snapshot_files(first) - whole
            assert {name.rsplit(".", 1)[1] for name in half} == {"zst", "npz"}

        _pass_the_age_limit(monkeypatch)
        with Server(config_path) as second:
            rows = {
                row.relative_path: row
                for row in second.vault.snapshot_service.list_snapshots()
            }
            assert set(rows) == {listed.relative_path, stopped.relative_path}
            again = rows[stopped.relative_path]
            for field in (
                "kind",
                "created_at",
                "manifest_relative_path",
                "byte_size",
                "picture_count",
                "schema_version",
            ):
                assert getattr(again, field) == getattr(stopped, field), field
            assert _snapshot_files(second) == whole


@pytest.mark.parametrize(
    "case",
    [
        "another library",
        "an older version",
        "still being written",
        "a link",
        "another name",
        "the rows cannot be read",
    ],
)
def test_settling_leaves_files_that_are_not_its_own_to_remove(
    server, monkeypatch, case
):
    service = server.vault.snapshot_service
    image_root = server.vault.image_root
    listed = service.create_snapshot("MANUAL")
    # Listed, so it stays even without its manifest.
    Path(image_root, listed.manifest_relative_path).unlink()
    cp = service.create_snapshot("MANUAL")
    archive = Path(image_root, cp.relative_path)
    manifest = Path(image_root, cp.manifest_relative_path)
    if case == "another name":
        service.delete_snapshot(cp.id)
    else:
        _drop_row(server, cp)
    if case != "still being written":
        _pass_the_age_limit(monkeypatch)

    if case in ("another library", "an older version"):
        written = json.loads(manifest.read_text(encoding="utf-8"))
        assert written.pop("library_uuid")
        if case == "another library":
            written["library_uuid"] = str(uuid.uuid4())
        manifest.write_text(json.dumps(written), encoding="utf-8")
    elif case == "another name":
        name = f"{uuid.uuid4()}.sqlite.zst"
        for path in (
            archive.with_name(f"{name}.part"),
            archive.with_name("test-copy.sqlite.zst"),
            Path(image_root, "snapshots", name),
        ):
            path.write_bytes(b"test-not-a-snapshot")
    else:
        manifest.unlink()
        if case == "a link":
            if os.name == "nt":
                pytest.skip("making a link needs a privilege on Windows")
            target = archive.rename(archive.with_name("test-link-target"))
            archive.symlink_to(target)
    before = _snapshot_files(server)

    with monkeypatch.context() as patched:
        if case == "the rows cannot be read":

            def _fail(_read):
                raise sqlite3.OperationalError("disk I/O error")

            patched.setattr(server.vault.db, "run_immediate_read_task", _fail)
        service.settle_unlisted_files()

    assert _snapshot_files(server) == before
    assert [row.id for row in service.list_snapshots()] == [listed.id]


@pytest.mark.parametrize("other_process", ["starts too", "is saving its row"])
def test_two_processes_list_one_archive_once(server, monkeypatch, other_process):
    service = server.vault.snapshot_service
    if other_process == "starts too":
        cp = service.create_snapshot("MANUAL")
        _drop_row(server, cp)
        settle_set = service._settle_unlisted_set

        def _listed_there_first(*args):
            row = settle_set(*args)
            twin = Snapshot(**row.model_dump())

            def _save(session):
                session.add(twin)
                session.commit()

            server.vault.db.run_task(_save)
            return row

        monkeypatch.setattr(service, "_settle_unlisted_set", _listed_there_first)
        service.settle_unlisted_files()
    else:
        fsync = os.fsync
        listed_there: list[int] = []

        def _start_here(fd):
            # The manifest is the last file that makes a snapshot whole.
            fsync(fd)
            service.settle_unlisted_files()
            listed_there.append(_count_db_snapshots(server))

        with monkeypatch.context() as patched:
            patched.setattr(os, "fsync", _start_here)
            cp = service.create_snapshot("MANUAL", label="test-label")
        assert listed_there[-1] == 1, "the files were not listed before their row"

    rows = service.list_snapshots()
    assert [row.relative_path for row in rows] == [cp.relative_path]
    assert rows[0].label == cp.label


def test_a_delete_that_stops_halfway_is_finished_at_the_next_start(server, monkeypatch):
    service = server.vault.snapshot_service
    layer = _write_test_map(server)
    try:
        cp = service.create_snapshot("MANUAL")

        def _stopped(*_args):
            raise RuntimeError("server stopped during the delete")

        with monkeypatch.context() as patched:
            patched.setattr(snapshot_service, "_remove_snapshot_maps", _stopped)
            with pytest.raises(RuntimeError, match="server stopped"):
                service.delete_snapshot(cp.id)
        assert _snapshot_files(server), "nothing was left to finish"

        _pass_the_age_limit(monkeypatch)
        service.settle_unlisted_files()

        assert _snapshot_files(server) == set()
        assert _count_db_snapshots(server) == 0
        assert layer.exists(), "the clean-up removed the live skin-detail map"
    finally:
        layer.unlink(missing_ok=True)


def test_a_snapshot_is_on_disk_before_its_row_is_saved(server, monkeypatch):
    flushed: set[int] = set()
    flushed_before_row: list[set[int]] = []
    fsync = os.fsync

    def _record_fsync(fd):
        fsync(fd)
        flushed.add(os.fstat(fd).st_ino)

    def _record_row(*_args):
        flushed_before_row.append(set(flushed))

    monkeypatch.setattr(os, "fsync", _record_fsync)
    event.listen(Snapshot, "before_insert", _record_row)
    try:
        cp = server.vault.snapshot_service.create_snapshot("MANUAL")
    finally:
        event.remove(Snapshot, "before_insert", _record_row)

    for rel_path in (cp.relative_path, cp.manifest_relative_path):
        path = os.path.join(server.vault.image_root, rel_path)
        assert os.stat(path).st_ino in flushed_before_row[0], rel_path


def test_a_write_lands_while_a_snapshot_compresses_and_stays_out_of_it(
    server, monkeypatch
):
    _add_pictures(server, count=2)
    compressing = threading.Event()
    release = threading.Event()
    compress = snapshot_service.compress_snapshot

    def _held_compress(src_sqlite_path, dst_zst_path):
        compressing.set()
        release.wait(60)
        return compress(src_sqlite_path, dst_zst_path)

    def _add_late_picture(session):
        session.add(Picture(file_path="late.jpg", filename="late.jpg"))
        session.commit()

    monkeypatch.setattr(snapshot_service, "compress_snapshot", _held_compress)
    with ThreadPoolExecutor(max_workers=1) as pool:
        taken = pool.submit(server.vault.snapshot_service.create_snapshot, "MANUAL")
        try:
            assert compressing.wait(60)
            write = server.vault.db.submit_task(_add_late_picture)
            done, _ = wait([write], timeout=5)
            assert write in done, "the write waited for the snapshot's compression"
        finally:
            release.set()
        snapshot = taken.result(timeout=60)

    with open(
        os.path.join(server.vault.image_root, snapshot.manifest_relative_path)
    ) as fh:
        manifest = json.load(fh)
    with _open_snapshot(server, snapshot) as connection:
        archived = sorted(
            row[0] for row in connection.execute("SELECT id FROM picture")
        )
    assert snapshot.picture_count == manifest["picture_count"] == 2
    assert archived == sorted(manifest["picture_ids"])


def test_a_write_lands_while_a_snapshot_copies_the_database_and_stays_out_of_it(
    server, monkeypatch
):
    _add_pictures(server, count=2)
    copied = threading.Event()
    release = threading.Event()
    vacuum_into = snapshot_service.SnapshotService._vacuum_into

    def _held_vacuum_into(self, abs_snapshot):
        vacuum_into(self, abs_snapshot)
        copied.set()
        release.wait(60)

    def _add_late_picture(session):
        session.add(Picture(file_path="late.jpg", filename="late.jpg"))
        session.commit()

    monkeypatch.setattr(
        snapshot_service.SnapshotService, "_vacuum_into", _held_vacuum_into
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        taken = pool.submit(server.vault.snapshot_service.create_snapshot, "MANUAL")
        try:
            assert copied.wait(60)
            write = server.vault.db.submit_task(_add_late_picture)
            done, _ = wait([write], timeout=5)
            assert write in done, "the write waited for the snapshot's copy"
        finally:
            release.set()
        snapshot = taken.result(timeout=60)

    with open(
        os.path.join(server.vault.image_root, snapshot.manifest_relative_path)
    ) as fh:
        manifest = json.load(fh)
    with _open_snapshot(server, snapshot) as connection:
        archived = sorted(
            row[0] for row in connection.execute("SELECT id FROM picture")
        )
    assert snapshot.picture_count == manifest["picture_count"] == 2
    assert archived == sorted(manifest["picture_ids"])


def test_a_write_lands_between_the_batches_that_store_missing_hashes(
    server, monkeypatch
):
    """The hashes are stored before the copy, one short write per batch, so an
    edit waits for one batch at most and the archive carries every hash."""
    _add_pictures(server, count=4)

    def _clear(session):
        session.execute(sa_update(Picture.__table__).values(metadata_hash=None))
        session.commit()

    server.vault.db.run_task(_clear)
    compute = snapshot_service._compute_picture_metadata_hashes
    order = []
    edits = []

    def _recorded(session, picture_ids):
        order.append(len(picture_ids))
        if not edits:
            edits.append(
                server.vault.db.submit_task(
                    lambda _session: order.append("edit"),
                    priority=DBPriority.IMMEDIATE,
                )
            )
        return compute(session, picture_ids)

    monkeypatch.setattr(snapshot_service, "_NULL_HASH_BATCH", 2)
    monkeypatch.setattr(snapshot_service, "_compute_picture_metadata_hashes", _recorded)
    snapshot = server.vault.snapshot_service.create_snapshot("MANUAL")

    assert order == [2, "edit", 2]
    with _open_snapshot(server, snapshot) as connection:
        archived = connection.execute("SELECT metadata_hash FROM picture").fetchall()
    assert len(archived) == 4
    assert all(row[0] for row in archived)


def test_a_restore_swap_waits_for_a_running_snapshot_copy(server, monkeypatch):
    copying = threading.Event()
    release = threading.Event()
    vacuum_into = snapshot_service.SnapshotService._vacuum_into

    def _held_vacuum_into(self, abs_snapshot):
        copying.set()
        release.wait(60)
        vacuum_into(self, abs_snapshot)

    def _swap():
        # As ``_swap_database`` does: a control task that holds the engine
        # exclusively while it replaces the live file.
        with server.vault.db.exclusive_engine_access():
            pass

    monkeypatch.setattr(
        snapshot_service.SnapshotService, "_vacuum_into", _held_vacuum_into
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        taken = pool.submit(server.vault.snapshot_service.create_snapshot, "MANUAL")
        try:
            assert copying.wait(60)
            swap = server.vault.db.submit_control_task(_swap)
            done, _ = wait([swap], timeout=1)
            assert not done, "the swap ran while a snapshot copied the database"
        finally:
            release.set()
        swap.result(timeout=60)
        taken.result(timeout=60)


def test_a_second_snapshot_returns_only_once_the_first_has_its_row(server, monkeypatch):
    """A full restore lists the rows right after its own safety snapshot."""
    _add_pictures(server, count=1)
    service = server.vault.snapshot_service
    rows_before = len(service.list_snapshots())
    first_compressing = threading.Event()
    second_returned = threading.Event()
    compress = snapshot_service.compress_snapshot
    calls = []

    def _first_held_compress(src_sqlite_path, dst_zst_path):
        calls.append(dst_zst_path)
        if len(calls) == 1:
            first_compressing.set()
            second_returned.wait(3)
        return compress(src_sqlite_path, dst_zst_path)

    monkeypatch.setattr(snapshot_service, "compress_snapshot", _first_held_compress)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(service.create_snapshot, "MANUAL")
        assert first_compressing.wait(60)
        service.create_snapshot("MANUAL")
        rows_when_second_returned = len(service.list_snapshots())
        second_returned.set()
        first.result(timeout=60)

    assert rows_when_second_returned == rows_before + 2


def test_a_purge_warning_names_a_snapshot_still_being_archived(server, monkeypatch):
    _add_pictures(server, count=1)
    ids = server.vault.db.run_task(
        lambda session: session.exec(select(Picture.id)).all()
    )
    service = server.vault.snapshot_service
    compressing = threading.Event()
    release = threading.Event()
    compress = snapshot_service.compress_snapshot

    def _held_compress(src_sqlite_path, dst_zst_path):
        compressing.set()
        release.wait(60)
        return compress(src_sqlite_path, dst_zst_path)

    monkeypatch.setattr(snapshot_service, "compress_snapshot", _held_compress)
    with ThreadPoolExecutor(max_workers=2) as pool:
        taken = pool.submit(service.create_snapshot, "MANUAL")
        try:
            assert compressing.wait(60)
            named = pool.submit(service.snapshots_containing, ids)
            wait([named], timeout=1)
        finally:
            release.set()
        snapshot = taken.result(timeout=60)
        assert snapshot.id in [entry["id"] for entry in named.result(timeout=60)]


def test_a_failed_automatic_snapshot_waits_before_it_is_tried_again(
    server, monkeypatch
):
    # A failed snapshot records no row, so its tier stays due. A failure that
    # does not go away by itself, such as a full disk, must not cost a whole
    # snapshot attempt at every five-minute check.
    from pixlstash.tasks import base_task_finder, ensure_gfs_snapshot_finder
    from pixlstash.tasks.ensure_gfs_snapshot_finder import (
        _CHECK_INTERVAL_S,
        EnsureGfsSnapshotFinder,
    )

    now = [1000.0]
    clock = SimpleNamespace(monotonic=lambda: now[0])
    monkeypatch.setattr(base_task_finder, "time", clock)
    monkeypatch.setattr(ensure_gfs_snapshot_finder, "time", clock, raising=False)

    def _disk_full(src_sqlite_path, dst_zst_path):
        raise OSError(errno.ENOSPC, "No space left on device", dst_zst_path)

    monkeypatch.setattr(snapshot_service, "compress_snapshot", _disk_full)

    finder = EnsureGfsSnapshotFinder(server.vault)
    task = finder.find_task()
    with pytest.raises(OSError) as failure:
        task.run()
    finder.on_task_complete(task, failure.value)

    now[0] += _CHECK_INTERVAL_S
    assert finder.find_task() is None, "the failed snapshot was tried again at once"

    now[0] += 24 * 3600
    assert finder.find_task() is not None, "the failed snapshot was never tried again"


# ---------------------------------------------------------------------------
# snapshot_if_due: skips when a recent snapshot exists
# ---------------------------------------------------------------------------


def test_snapshot_if_due_creates_when_none_exist(server):
    result = server.vault.snapshot_service.snapshot_if_due("test")
    assert result is not None
    assert _count_db_snapshots(server) == 1


def test_snapshot_if_due_skips_when_recent(server):
    server.vault.snapshot_service.create_snapshot("OPPORTUNISTIC")
    assert _count_db_snapshots(server) == 1

    result = server.vault.snapshot_service.snapshot_if_due("test")

    assert result is None, "Should skip - a snapshot was just taken"
    assert _count_db_snapshots(server) == 1


# ---------------------------------------------------------------------------
# GFS retention: DAILY snapshots beyond the keep limit are pruned
# ---------------------------------------------------------------------------


def test_gfs_retention_prunes_oldest_daily(server):
    """Creating > GFS_KEEP_DAILY DAILY snapshots prunes the oldest.

    The prune happens at the tail of ``create_snapshot``. We backdate the
    created_at on the older snapshots so the prune has a deterministic
    notion of "oldest" (creating them back-to-back can collapse to the
    same microsecond).
    """
    from datetime import datetime, timedelta, timezone

    from pixlstash.services.snapshot_service import GFS_KEEP_DAILY

    cps = []
    for i in range(GFS_KEEP_DAILY + 2):
        cp = server.vault.snapshot_service.create_snapshot("DAILY")
        cps.append(cp)
        # Backdate this snapshot so the next create's prune sees clear ordering.

        def _backdate(session, cp_id=cp.id, i=i):
            row = session.get(Snapshot, cp_id)
            if row is not None:
                row.created_at = datetime.now(timezone.utc) - timedelta(
                    days=GFS_KEEP_DAILY + 2 - i
                )
                session.add(row)
                session.commit()

        server.vault.db.run_task(_backdate)

    # Trigger one more prune by creating a final DAILY snapshot.
    server.vault.snapshot_service.create_snapshot("DAILY")

    surviving = [
        s for s in server.vault.snapshot_service.list_snapshots() if s.kind == "DAILY"
    ]
    assert len(surviving) == GFS_KEEP_DAILY, (
        f"Expected exactly {GFS_KEEP_DAILY} DAILY snapshots after prune, "
        f"got {len(surviving)}"
    )

    # The two oldest of our original batch must have been pruned.
    surviving_ids = {s.id for s in surviving}
    assert cps[0].id not in surviving_ids
    assert cps[1].id not in surviving_ids


@pytest.mark.parametrize(
    "kind, keep",
    [
        ("WEEKLY", GFS_KEEP_WEEKLY),
        ("MONTHLY", GFS_KEEP_MONTHLY),
    ],
)
def test_gfs_retention_prunes_oldest_weekly_and_monthly(server, kind, keep):
    """The promised GFS caps for WEEKLY (4) and MONTHLY (12) prune the oldest
    once the keep limit is exceeded."""
    from datetime import datetime, timedelta, timezone

    cps = []
    for i in range(keep + 2):
        cp = server.vault.snapshot_service.create_snapshot(kind)
        cps.append(cp)

        def _backdate(session, cp_id=cp.id, i=i):
            row = session.get(Snapshot, cp_id)
            if row is not None:
                row.created_at = datetime.now(timezone.utc) - timedelta(
                    days=(keep + 2 - i) * 7
                )
                session.add(row)
                session.commit()

        server.vault.db.run_task(_backdate)

    # Trigger one more prune.
    server.vault.snapshot_service.create_snapshot(kind)

    surviving = [
        s for s in server.vault.snapshot_service.list_snapshots() if s.kind == kind
    ]
    assert len(surviving) == keep, (
        f"Expected exactly {keep} {kind} snapshots after prune, got {len(surviving)}"
    )
    surviving_ids = {s.id for s in surviving}
    assert cps[0].id not in surviving_ids, f"Oldest {kind} must be pruned"
    assert cps[1].id not in surviving_ids


# ---------------------------------------------------------------------------
# GFS retention: OPPORTUNISTIC snapshots are capped to GFS_KEEP_OPPORTUNISTIC
# ---------------------------------------------------------------------------


def test_gfs_retention_prunes_oldest_opportunistic(server):
    """OPPORTUNISTIC snapshots accumulate from safety-snapshot-before-restore
    and ``snapshot_if_due()``. Without a cap they grow unbounded.
    """
    from datetime import datetime, timedelta, timezone

    from pixlstash.services.snapshot_service import GFS_KEEP_OPPORTUNISTIC

    cps = []
    for i in range(GFS_KEEP_OPPORTUNISTIC + 2):
        cp = server.vault.snapshot_service.create_snapshot("OPPORTUNISTIC")
        cps.append(cp)

        def _backdate(session, cp_id=cp.id, i=i):
            row = session.get(Snapshot, cp_id)
            if row is not None:
                row.created_at = datetime.now(timezone.utc) - timedelta(
                    hours=GFS_KEEP_OPPORTUNISTIC + 2 - i
                )
                session.add(row)
                session.commit()

        server.vault.db.run_task(_backdate)

    # Trigger one more prune by creating a final OPPORTUNISTIC.
    server.vault.snapshot_service.create_snapshot("OPPORTUNISTIC")

    surviving = [
        s
        for s in server.vault.snapshot_service.list_snapshots()
        if s.kind == "OPPORTUNISTIC"
    ]
    assert len(surviving) == GFS_KEEP_OPPORTUNISTIC, (
        f"Expected exactly {GFS_KEEP_OPPORTUNISTIC} OPPORTUNISTIC after prune, "
        f"got {len(surviving)}"
    )
    surviving_ids = {s.id for s in surviving}
    assert cps[0].id not in surviving_ids
    assert cps[1].id not in surviving_ids


def test_gfs_retention_does_not_prune_manual(server):
    """MANUAL snapshots are user-curated and must never be auto-pruned, even
    when many of them exist."""
    cps = [
        server.vault.snapshot_service.create_snapshot("MANUAL", label=f"m{i}")
        for i in range(10)
    ]
    # Triggering another snapshot must not touch the MANUAL ones.
    server.vault.snapshot_service.create_snapshot("MANUAL", label="trigger")

    surviving_manual = [
        s for s in server.vault.snapshot_service.list_snapshots() if s.kind == "MANUAL"
    ]
    assert len(surviving_manual) == 11
    surviving_ids = {s.id for s in surviving_manual}
    for cp in cps:
        assert cp.id in surviving_ids, (
            f"MANUAL snapshot {cp.id} was pruned but MANUAL must never auto-prune"
        )


# ---------------------------------------------------------------------------
# Snapshot regenerable-BLOB stripping
# ---------------------------------------------------------------------------


def test_create_snapshot_keeps_regenerable_picture_columns(server):
    """Snapshots must now CARRY the expensive regenerable Picture blobs
    (CLIP image/text embeddings) and derived scores. They used to be
    stripped to save disk, but that forced a full GPU re-embedding pass on
    every restore; the whole archive is zstd-compressed instead, so keeping
    them is affordable and a restore comes back fully populated.

    Set the columns on a live picture, take a snapshot, then decompress the
    archive and verify those columns survived alongside user-editable fields.
    """
    from sqlalchemy import update as sa_update

    from pixlstash.db_models import Picture

    pic_id = _add_picture_with_blobs(server)

    def _populate_derived(session):
        session.execute(
            sa_update(Picture)
            .where(Picture.id == pic_id)
            .values(
                description="user-set",
                text_embedding=b"\x01" * 4096,
                image_embedding=b"\x02" * 4096,
                smart_score=0.42,
                text_score=0.31,
                aesthetic_score=0.55,
            )
        )
        session.commit()

    server.vault.db.run_task(_populate_derived)

    cp = server.vault.snapshot_service.create_snapshot("MANUAL")
    snap_path = os.path.join(server.vault.image_root, cp.relative_path)
    assert os.path.isfile(snap_path)
    assert snap_path.endswith(".sqlite.zst"), "Snapshot must be compressed on disk"

    with _open_snapshot(server, cp) as conn:
        row = conn.execute(
            "SELECT description, text_embedding, image_embedding, "
            "smart_score, text_score, aesthetic_score "
            "FROM picture WHERE id = ?",
            (pic_id,),
        ).fetchone()

    assert row is not None, "Snapshot must contain the picture row"
    desc, te, ie, ss, ts, aest = row
    assert desc == "user-set", (
        f"user-editable column must survive; got description={desc!r}"
    )
    assert te == b"\x01" * 4096, "text_embedding must be kept in the snapshot"
    assert ie == b"\x02" * 4096, "image_embedding must be kept in the snapshot"
    assert ss == 0.42, "smart_score must be kept in the snapshot"
    assert ts == 0.31, "text_score must be kept in the snapshot"
    assert aest == 0.55, "aesthetic_score must be kept in the snapshot"


def test_create_snapshot_drops_likeness_pipeline_tables(server):
    """The likeness graph (``picturelikeness``) plus its progress-tracking
    siblings (``picturelikenessqueue`` / ``picturelikenessfrontier``)
    must be dropped from the snapshot file. The graph is regenerable
    and O(N²); the progress tables are LIVE pipeline state that the
    restore replays from a fresh capture rather than from the snapshot.
    """
    pic_id = _add_picture_with_blobs(server)

    # Seed the three tables with live rows so we can prove they
    # disappear in the snapshot file.
    pic_id_b = _add_picture_with_blobs_named(server, "blobs_b.jpg")

    def _seed(session):
        a, b = sorted([pic_id, pic_id_b])
        session.add(
            PictureLikeness(
                picture_id_a=a, picture_id_b=b, likeness=0.77, metric="clip_cosine"
            )
        )
        session.add(PictureLikenessQueue(picture_id=pic_id))
        session.add(PictureLikenessFrontier(picture_id_a=pic_id, j_max=pic_id_b))
        session.commit()

    server.vault.db.run_task(_seed)

    cp = server.vault.snapshot_service.create_snapshot("MANUAL")

    with _open_snapshot(server, cp) as conn:
        likeness_n = conn.execute("SELECT COUNT(*) FROM picturelikeness").fetchone()[0]
        queue_n = conn.execute("SELECT COUNT(*) FROM picturelikenessqueue").fetchone()[
            0
        ]
        frontier_n = conn.execute(
            "SELECT COUNT(*) FROM picturelikenessfrontier"
        ).fetchone()[0]
        pic_n = conn.execute("SELECT COUNT(*) FROM picture").fetchone()[0]

    assert pic_n >= 2, "Snapshot must still contain the picture rows"
    assert likeness_n == 0, (
        f"picturelikeness must be empty in snapshot; got {likeness_n}"
    )
    assert queue_n == 0, (
        f"picturelikenessqueue must be empty in snapshot; got {queue_n}"
    )
    assert frontier_n == 0, (
        f"picturelikenessfrontier must be empty in snapshot; got {frontier_n}"
    )


def _add_picture_with_blobs(server) -> int:
    """Helper: add one picture and return its id."""

    def _do(session):
        p = Picture(file_path="blobs.jpg", filename="blobs.jpg")
        session.add(p)
        session.commit()
        session.refresh(p)
        return p.id

    return server.vault.db.run_task(_do)


def _add_picture_with_blobs_named(server, filename: str) -> int:
    """Helper: add one picture with the given filename, return its id."""

    def _do(session):
        p = Picture(file_path=filename, filename=filename)
        session.add(p)
        session.commit()
        session.refresh(p)
        return p.id

    return server.vault.db.run_task(_do)
