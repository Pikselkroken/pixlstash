"""The move invariant (shelf plan B7), and what a crash in the middle of it leaves.

**copy → verify by SHA-256 → repoint the row and commit → then unlink.** Every
other order has a window whose residue is a ``model_file`` row naming a path
where no file is, and the shelf's whole tombstone design rests on a row that
names a file always naming a file that exists.

The two crash-window tests here are the acceptance bar (plan §6 item 3). They do
not assert the happy path and then claim a guarantee: each one **interrupts** the
mover inside a specific window and then reads the disk and the hub to see what
survived. The interruption is raised as a ``BaseException`` subclass on purpose -
``except Exception`` handlers do not catch it and no cleanup runs, so what the
test observes is what a killed process would have left, not what an error handler
tidied up.

Both windows must leave a **duplicate** - the file readable at both paths, and the
row naming one of them that exists. Neither may leave a dangling row.

Environment: no ``Server``. A hub is a stdlib sqlite3 file and the fixtures are
two directories and a few small files, so the whole module costs milliseconds;
standing up a server would cost 1.35 s and prove nothing extra. The route half
(both authz directions) lives in the warm ``tests/test_model_shelf_api.py``.
"""

from __future__ import annotations

import errno
import hashlib
import logging
import os
import shutil
import sqlite3
import stat
from types import SimpleNamespace

import pytest

from pixlstash.hub.db import HubDatabase
from pixlstash.routes import model_moves
from pixlstash.services import model_dir_mover as dir_mover_module
from pixlstash.services import model_mover as mover_module
from pixlstash.services.model_dir_mover import (
    execute_directory_move,
    plan_directory_move,
)
from pixlstash.services.model_mover import (
    PARTIAL_SUFFIX,
    STATUS_CANCELLED,
    STATUS_COPIED,
    STATUS_FAILED,
    STATUS_MOVED,
    STATUS_SKIPPED,
    STATUS_SOURCE_KEPT,
    ModelMover,
    MoveRefused,
)
from pixlstash.utils.path_utils import JUNCTION_TAG
from tests.utils import named_pipe


class Crash(BaseException):
    """A process death, as far as the code under test can tell.

    ``BaseException`` rather than ``Exception`` deliberately: the mover catches
    ``OSError`` to report a failed file and would otherwise turn the simulated
    crash into a tidy, cleaned-up error - which is precisely the state a real
    crash does *not* leave behind.
    """


def register_folder(hub, path, kind="user"):
    with hub.transaction() as conn:
        cursor = conn.execute(
            "INSERT INTO model_folder (path, kind, movable, created_at) "
            "VALUES (?, ?, 'per_item', '2026-08-09T00:00:00+00:00')",
            (str(path), kind),
        )
        return int(cursor.lastrowid)


def register_file(hub, folder_id, path, relpath, *, sha256="auto"):
    """Put a real file on disk and the two rows that describe it in the hub."""
    # Seeded by the whole relpath, not the basename: two copies at the same
    # basename in different subdirectories are two *different* adapters here, and
    # ``model.sha256`` is UNIQUE.
    body = relpath.encode() * 512
    abs_path = os.path.join(str(path), relpath)
    os.makedirs(os.path.dirname(abs_path), exist_ok=True)
    with open(abs_path, "wb") as handle:
        handle.write(body)
    if sha256 == "auto":
        sha256 = hashlib.sha256(body).hexdigest()
    with hub.transaction() as conn:
        cursor = conn.execute(
            "INSERT INTO model (file_kind, kind, sha256, filename, provenance, "
            "file_size, created_at) VALUES ('adapter', 'lora', ?, ?, 'external', "
            "?, '2026-08-09T00:00:00+00:00')",
            (sha256, os.path.basename(relpath), len(body)),
        )
        model_id = int(cursor.lastrowid)
        conn.execute(
            "INSERT INTO model_file (model_id, model_folder_id, relpath, state, "
            "seen_at, file_mtime) VALUES (?, ?, ?, 'present', "
            "'2026-08-09T00:00:00+00:00', ?)",
            (model_id, folder_id, relpath, os.stat(abs_path).st_mtime_ns),
        )
    return model_id, abs_path


def locations(hub):
    """``{(folder_id, relpath): row}`` - every registered copy."""
    return {
        (row["model_folder_id"], row["relpath"]): row
        for row in hub.fetchall("SELECT * FROM model_file")
    }


def assert_no_dangling_rows(hub):
    """Every registered copy names a file that is on disk.

    The single property the ordering exists to preserve, asserted directly
    rather than inferred from a status string.
    """
    dangling = []
    for row in hub.fetchall(
        "SELECT f.path, mf.relpath FROM model_file mf "
        "JOIN model_folder f ON f.id = mf.model_folder_id"
    ):
        full = os.path.join(row["path"], row["relpath"])
        if not os.path.exists(full):
            dangling.append(full)
    assert not dangling, f"model_file row(s) name files that do not exist: {dangling}"


@pytest.fixture
def two_folders(hub, tmp_path):
    """A source folder with one adapter in it, and an empty destination."""
    source_dir = tmp_path / "loras"
    destination_dir = tmp_path / "archive"
    source_dir.mkdir()
    destination_dir.mkdir()
    source_id = register_folder(hub, source_dir)
    destination_id = register_folder(hub, destination_dir)
    model_id, source_path = register_file(
        hub, source_id, source_dir, "alice.safetensors"
    )
    return {
        "hub": hub,
        "source_dir": source_dir,
        "destination_dir": destination_dir,
        "source_id": source_id,
        "destination_id": destination_id,
        "model_id": model_id,
        "source_path": source_path,
        "destination_path": str(destination_dir / "alice.safetensors"),
    }


def _lost_at_each_removal(monkeypatch, source, destination):
    """What a power cut would have lost of the copy, each time an original goes.

    A power cut cannot be staged, so this notes what was flushed: a file by its
    bytes, and its name by a flush of the folder it is in while it had that
    name. Every removal under *source* adds a list to the returned one, of what
    was in *destination* and not on disk by then.
    """
    flushed_files, flushed_names, removals = set(), {}, []
    real_fsync = os.fsync

    def fsync(fd):
        info = os.fstat(fd)
        if stat.S_ISDIR(info.st_mode):
            flushed_names[info.st_ino] = set(os.listdir(fd))
        else:
            flushed_files.add(info.st_ino)
        return real_fsync(fd)

    def noting(real):
        def remove(path, *args, **kwargs):
            if str(path).startswith(str(source) + os.sep):
                lost = []
                for folder, dirs, files in os.walk(destination):
                    on_disk = flushed_names.get(os.stat(folder).st_ino, set())
                    lost += [n for n in dirs + files if n not in on_disk]
                    paths = [os.path.join(folder, name) for name in files]
                    lost += [p for p in paths if os.stat(p).st_ino not in flushed_files]
                removals.append(lost)
            return real(path, *args, **kwargs)

        return remove

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "unlink", noting(os.unlink))
    monkeypatch.setattr(shutil, "rmtree", noting(shutil.rmtree))
    return removals


@pytest.fixture
def cross_device(monkeypatch):
    """Force the copy path.

    ``tmp_path`` puts both directories on one filesystem on every machine this
    suite runs on, so without this the mover would correctly choose ``rename``
    and the copy/verify/commit/unlink invariant - the thing under test - would
    never execute.
    """
    monkeypatch.setattr(mover_module, "same_device", lambda *_: False)


# ===========================================================================
# The two crash windows - the acceptance bar (plan §6 item 3)
# ===========================================================================


def test_crash_after_the_copy_and_before_the_commit_leaves_a_duplicate(
    two_folders, cross_device, monkeypatch
):
    """Window 1. The bytes are at both paths; the row still names the source.

    Nothing has been unlinked, because the unlink is last. The residue is a
    duplicate - one content row, one location row, and a second file on disk
    that the next scan of the destination folder will register as a second
    location of the same model, which is exactly what a duplicate is here.
    That scan may be ten minutes off (a watch can miss it), so the residue has
    to be serviceable on its own and not merely repairable.
    """
    monkeypatch.setattr(
        ModelMover,
        "_repoint",
        lambda *args, **kwargs: (_ for _ in ()).throw(Crash("killed after the copy")),
    )
    mover = ModelMover(two_folders["hub"])
    plan = mover.plan(
        [(two_folders["source_id"], "alice.safetensors")], two_folders["destination_id"]
    )

    with pytest.raises(Crash):
        mover.execute(plan)

    assert os.path.exists(two_folders["source_path"]), (
        "the source was unlinked before the commit - the invariant is inverted"
    )
    assert os.path.exists(two_folders["destination_path"])
    rows = locations(two_folders["hub"])
    assert set(rows) == {(two_folders["source_id"], "alice.safetensors")}
    assert_no_dangling_rows(two_folders["hub"])


def test_crash_after_the_commit_and_before_the_unlink_leaves_a_duplicate(
    two_folders, cross_device, monkeypatch
):
    """Window 2. The bytes are at both paths; the row names the destination.

    This is the window the ordering was chosen for. Reverse commit and unlink and
    the residue here becomes a row naming a file that no longer exists, which is
    the dangling row the shelf must never produce.
    """
    monkeypatch.setattr(
        mover_module,
        "unlink_source",
        lambda *args: (_ for _ in ()).throw(Crash("killed after the commit")),
    )
    mover = ModelMover(two_folders["hub"])
    plan = mover.plan(
        [(two_folders["source_id"], "alice.safetensors")], two_folders["destination_id"]
    )

    with pytest.raises(Crash):
        mover.execute(plan)

    assert os.path.exists(two_folders["source_path"])
    assert os.path.exists(two_folders["destination_path"])
    rows = locations(two_folders["hub"])
    assert set(rows) == {(two_folders["destination_id"], "alice.safetensors")}, (
        "the row was not repointed before the unlink was attempted"
    )
    assert_no_dangling_rows(two_folders["hub"])


def test_the_steps_happen_in_the_only_safe_order(
    two_folders, cross_device, monkeypatch
):
    """Structural, so a refactor that keeps every test above passing but reorders
    the steps still fails. The two crash tests can only observe the boundaries
    they interrupt; this one observes the whole sequence."""
    events: list[str] = []

    original_copy = mover_module.copy_and_digest
    original_digest = mover_module.file_digest
    original_repoint = ModelMover._repoint
    original_unlink = mover_module.unlink_source

    def traced_copy(source, destination, **kwargs):
        events.append("copy")
        return original_copy(source, destination, **kwargs)

    def traced_digest(path, **kwargs):
        events.append("verify")
        return original_digest(path, **kwargs)

    def traced_repoint(self, *args, **kwargs):
        events.append("commit")
        return original_repoint(self, *args, **kwargs)

    def traced_unlink(path, copied):
        events.append("unlink")
        return original_unlink(path, copied)

    monkeypatch.setattr(mover_module, "copy_and_digest", traced_copy)
    monkeypatch.setattr(mover_module, "file_digest", traced_digest)
    monkeypatch.setattr(ModelMover, "_repoint", traced_repoint)
    monkeypatch.setattr(mover_module, "unlink_source", traced_unlink)

    mover = ModelMover(two_folders["hub"])
    plan = mover.plan(
        [(two_folders["source_id"], "alice.safetensors")], two_folders["destination_id"]
    )
    mover.execute(plan)

    assert events == ["copy", "verify", "commit", "unlink"], events


@pytest.mark.skipif(os.name == "nt", reason="Windows has no folder fsync")
def test_the_copy_is_on_disk_before_the_source_is_unlinked(
    two_folders, cross_device, monkeypatch
):
    """Across drives no journal orders the unlink after the copy's bytes and
    name reach the disk; only fsync does. A power cut cannot be staged here, so
    this checks what had been flushed when the unlink ran."""
    destination = two_folders["destination_path"]
    flushed: list[tuple[int, int, bool]] = []
    flushed_at_unlink: list[tuple[int, int, bool]] = []
    real_fsync = os.fsync
    real_unlink = mover_module.unlink_source

    def recording_fsync(fd):
        info = os.fstat(fd)
        flushed.append((info.st_dev, info.st_ino, os.path.exists(destination)))
        return real_fsync(fd)

    def recording_unlink(path, copied):
        flushed_at_unlink.extend(flushed)
        return real_unlink(path, copied)

    monkeypatch.setattr(os, "fsync", recording_fsync)
    monkeypatch.setattr(mover_module, "unlink_source", recording_unlink)

    mover = ModelMover(two_folders["hub"])
    plan = mover.plan(
        [(two_folders["source_id"], "alice.safetensors")], two_folders["destination_id"]
    )
    mover.execute(plan)

    assert not os.path.exists(two_folders["source_path"])
    copy = os.stat(destination)
    assert (copy.st_dev, copy.st_ino) in [entry[:2] for entry in flushed_at_unlink]
    # The folder is flushed once the copy has its final name, not only its
    # temporary one.
    folder = os.stat(two_folders["destination_dir"])
    assert (folder.st_dev, folder.st_ino, True) in flushed_at_unlink


def test_a_copy_whose_folder_cannot_be_flushed_leaves_the_name_free(
    two_folders, cross_device, monkeypatch
):
    """The failed move keeps the source, and its copy does not refuse the retry."""

    def refused(path):
        raise OSError(errno.EINVAL, os.strerror(errno.EINVAL), path)

    monkeypatch.setattr(mover_module, "_fsync_directory", refused)
    mover = ModelMover(two_folders["hub"])
    report = mover.execute(
        mover.plan(
            [(two_folders["source_id"], "alice.safetensors")],
            two_folders["destination_id"],
        )
    )

    assert [outcome.status for outcome in report.outcomes] == [STATUS_FAILED]
    assert os.path.exists(two_folders["source_path"])
    assert not os.path.lexists(two_folders["destination_path"])


def test_a_file_put_at_the_source_name_after_the_copy_is_not_unlinked(
    two_folders, cross_device, monkeypatch
):
    """ComfyUI or the owner can put another file at the name mid-move. Only the
    file that was copied is removed, even when the new one matches its size and
    mtime."""
    copy = mover_module.copy_and_digest

    def replaced_after_the_copy(source, destination, **kwargs):
        digest = copy(source, destination, **kwargs)
        before = os.stat(source)
        replacement = source + ".new"
        with open(replacement, "wb") as handle:
            handle.write(b"x" * before.st_size)
        os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
        os.replace(replacement, source)
        return digest

    monkeypatch.setattr(mover_module, "copy_and_digest", replaced_after_the_copy)
    mover = ModelMover(two_folders["hub"])
    plan = mover.plan(
        [(two_folders["source_id"], "alice.safetensors")], two_folders["destination_id"]
    )
    report = mover.execute(plan)

    with open(two_folders["source_path"], "rb") as handle:
        assert set(handle.read()) == {ord("x")}
    assert os.path.exists(two_folders["destination_path"])
    assert [outcome.status for outcome in report.outcomes] == [STATUS_SOURCE_KEPT]
    assert not _taken_aside(two_folders["source_path"])


def _taken_aside(source_path: str) -> list[str]:
    folder = os.path.dirname(source_path)
    return [name for name in os.listdir(folder) if name.endswith(".pixlstash-removing")]


def test_a_file_written_at_the_source_name_after_the_check_is_not_unlinked(
    tmp_path, monkeypatch
):
    """The identity check and the removal are one step (#2932): a file that
    lands at the name once the copied file has been checked is not removed."""
    source = tmp_path / "alice.safetensors"
    source.write_bytes(b"a" * 1024)
    copied = mover_module.file_signature(str(source))
    real_signature = mover_module.file_signature

    def written_again_after_the_check(path):
        signature = real_signature(path)
        if path != str(source):  # the check that decides the removal
            source.write_bytes(b"new")  # a new file at the name, after it
        return signature

    monkeypatch.setattr(mover_module, "file_signature", written_again_after_the_check)

    assert mover_module.unlink_source(str(source), copied) is True
    assert source.read_bytes() == b"new"
    assert not _taken_aside(str(source))


def test_a_source_with_a_long_name_is_unlinked(tmp_path):
    """A name near the 255-byte limit still has room to be taken aside."""
    source = tmp_path / ("a" * 228 + ".safetensors")
    source.write_bytes(b"a" * 1024)
    copied = mover_module.file_signature(str(source))

    assert mover_module.unlink_source(str(source), copied) is True
    assert os.listdir(tmp_path) == []


def test_a_source_that_cannot_be_removed_is_reported_as_kept(
    two_folders, cross_device, monkeypatch
):
    """Windows refuses to rename a model ComfyUI holds open. The copy is already
    registered, so the move is not a failure, and not a clean move either."""

    def held_open(source, destination):
        raise PermissionError(13, "in use", source)

    monkeypatch.setattr(mover_module.os, "rename", held_open)
    mover = ModelMover(two_folders["hub"])
    report = mover.execute(
        mover.plan(
            [(two_folders["source_id"], "alice.safetensors")],
            two_folders["destination_id"],
        )
    )

    assert [outcome.status for outcome in report.outcomes] == [STATUS_SOURCE_KEPT]
    assert os.path.exists(two_folders["source_path"])
    assert os.path.exists(two_folders["destination_path"])
    rows = locations(two_folders["hub"])
    assert set(rows) == {(two_folders["destination_id"], "alice.safetensors")}


def test_a_source_swapped_for_a_link_at_its_copy_is_not_read(
    two_folders, cross_device, hub, tmp_path, monkeypatch
):
    """The move is planned in the POST and copied later on the worker: a link
    put at the source name by the open must not bring its target onto the
    shelf. An unhashed checkpoint has no recorded hash that would refuse it."""
    with hub.transaction() as conn:
        conn.execute("UPDATE model SET sha256 = NULL, file_kind = 'checkpoint'")
    secret = tmp_path / "private.safetensors"
    secret.write_bytes(b"secret" * 512)
    source = two_folders["source_path"]

    def swapped_at_the_open(path, *args, **kwargs):
        if path == source and not os.path.islink(source):
            os.unlink(source)
            os.symlink(secret, source)
        return open(path, *args, **kwargs)

    monkeypatch.setattr(mover_module, "open", swapped_at_the_open, raising=False)
    mover = ModelMover(two_folders["hub"])
    report = mover.execute(
        mover.plan(
            [(two_folders["source_id"], "alice.safetensors")],
            two_folders["destination_id"],
        )
    )

    assert os.path.islink(source)
    assert [outcome.status for outcome in report.outcomes] == [STATUS_FAILED]
    assert not os.path.exists(two_folders["destination_path"])
    assert not os.path.exists(two_folders["destination_path"] + PARTIAL_SUFFIX)


def test_a_copy_takes_its_times_and_mode_from_the_file_it_read(tmp_path):
    """Another file can take the source name while the copy runs. The copy
    carries the mtime and mode of the bytes it holds, not of that file."""
    source = tmp_path / "alice.safetensors"
    source.write_bytes(b"a" * 4096)
    os.chmod(source, 0o644)
    os.utime(source, ns=(1_000_000_000_000_000_000, 1_000_000_000_000_000_000))
    stranger = tmp_path / "stranger.safetensors"
    stranger.write_bytes(b"b" * 4096)
    os.chmod(stranger, 0o600)
    os.utime(stranger, ns=(2_000_000_000_000_000_000, 2_000_000_000_000_000_000))
    destination = tmp_path / "copy.safetensors"

    def renamed_over_mid_copy(_length):
        if stranger.exists():
            os.replace(stranger, source)

    mover_module.copy_and_digest(
        str(source), str(destination), on_bytes=renamed_over_mid_copy
    )

    copied = os.stat(destination)
    assert copied.st_mtime_ns == 1_000_000_000_000_000_000
    assert copied.st_mode & 0o777 == 0o644


def test_a_source_that_could_not_be_identified_is_not_unlinked(tmp_path):
    """With no signature from before the copy there is nothing to prove the
    file at the name is the one copied, so it stays."""
    link = tmp_path / "alice.safetensors"
    os.symlink(tmp_path / "missing.safetensors", link)

    assert mover_module.unlink_source(str(link), None) is False
    assert os.path.islink(link)


def _swap_for_a_link(folder, outside):
    """Put a link to *outside* where *folder* was, keeping the real one aside."""
    os.rename(folder, f"{folder}.real")
    os.symlink(outside, folder, target_is_directory=True)


@pytest.mark.parametrize("force_copy", [False, True], ids=["rename", "copy"])
def test_a_folder_swapped_for_a_link_after_the_plan_is_not_moved_through(
    two_folders, hub, tmp_path, monkeypatch, force_copy
):
    """The plan holds the resolved source and the worker acts on it after the
    files before it. A folder on that path replaced by a link since then must
    not bring the file of that name behind the link onto the shelf, nor remove
    it from there. An unhashed checkpoint has no recorded hash to refuse it."""
    if force_copy:
        monkeypatch.setattr(mover_module, "same_device", lambda *_: False)
    relpath = os.path.join("sub", "bob.safetensors")
    register_file(hub, two_folders["source_id"], two_folders["source_dir"], relpath)
    with hub.transaction() as conn:
        conn.execute("UPDATE model SET sha256 = NULL, file_kind = 'checkpoint'")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "bob.safetensors").write_bytes(b"outside" * 512)
    mover = ModelMover(hub)
    plan = mover.plan(
        [(two_folders["source_id"], relpath)], two_folders["destination_id"]
    )
    _swap_for_a_link(two_folders["source_dir"] / "sub", outside)

    report = mover.execute(plan)

    assert [outcome.status for outcome in report.outcomes] == [STATUS_FAILED]
    assert (outside / "bob.safetensors").read_bytes() == b"outside" * 512
    assert not os.path.lexists(two_folders["destination_dir"] / "bob.safetensors")


def test_samples_behind_a_folder_swapped_during_the_copy_are_not_carried(
    two_folders, cross_device, hub, tmp_path, monkeypatch
):
    """The samples go after the model's copy, long after the check at its start:
    a folder on the path swapped for a link meanwhile must not bring the samples
    directory of that name behind the link onto the shelf."""
    relpath = os.path.join("sub", "bob.safetensors")
    register_file(hub, two_folders["source_id"], two_folders["source_dir"], relpath)
    (two_folders["source_dir"] / "sub" / "bob_samples").mkdir()
    outside = tmp_path / "outside"
    (outside / "bob_samples").mkdir(parents=True)
    (outside / "bob_samples" / "1712345678901__000000500_0.png").write_bytes(b"outside")
    copy = mover_module.copy_and_digest

    def swapped_during_the_copy(*args, **kwargs):
        written = copy(*args, **kwargs)
        _swap_for_a_link(two_folders["source_dir"] / "sub", outside)
        return written

    monkeypatch.setattr(mover_module, "copy_and_digest", swapped_during_the_copy)
    mover = ModelMover(hub)
    report = mover.execute(
        mover.plan([(two_folders["source_id"], relpath)], two_folders["destination_id"])
    )

    assert "not carried" in report.outcomes[0].detail
    assert not os.path.lexists(two_folders["destination_dir"] / "bob_samples")
    assert (outside / "bob_samples" / "1712345678901__000000500_0.png").exists()


def test_a_model_in_a_folder_reached_through_a_link_still_moves(hub, tmp_path):
    """A registered folder that is itself a link (models kept on another drive)
    was resolved when planned, so the move and its samples still go."""
    real = tmp_path / "big-drive" / "loras"
    real.mkdir(parents=True)
    linked = tmp_path / "loras"
    os.symlink(real, linked, target_is_directory=True)
    destination = tmp_path / "archive"
    destination.mkdir()
    source_id = register_folder(hub, linked)
    destination_id = register_folder(hub, destination)
    relpath = os.path.join("sub", "bob.safetensors")
    register_file(hub, source_id, linked, relpath)
    (real / "sub" / "bob_samples").mkdir()
    (real / "sub" / "bob_samples" / "1712345678901__000000500_0.png").write_bytes(
        b"png"
    )

    mover = ModelMover(hub)
    report = mover.execute(mover.plan([(source_id, relpath)], destination_id))

    assert [outcome.status for outcome in report.outcomes] == [STATUS_MOVED]
    assert (destination / "bob_samples" / "1712345678901__000000500_0.png").exists()


# ===========================================================================
# The move itself
# ===========================================================================


def test_a_cross_device_move_ends_with_one_copy_and_a_repointed_row(
    two_folders, cross_device
):
    mover = ModelMover(two_folders["hub"])
    before = os.stat(two_folders["source_path"]).st_mtime_ns
    report = mover.execute(
        mover.plan(
            [(two_folders["source_id"], "alice.safetensors")],
            two_folders["destination_id"],
        )
    )

    assert [outcome.status for outcome in report.outcomes] == [STATUS_MOVED]
    assert not os.path.exists(two_folders["source_path"])
    assert os.path.exists(two_folders["destination_path"])
    assert not os.path.exists(two_folders["destination_path"] + PARTIAL_SUFFIX)
    rows = locations(two_folders["hub"])
    assert set(rows) == {(two_folders["destination_id"], "alice.safetensors")}
    assert (
        rows[(two_folders["destination_id"], "alice.safetensors")]["state"] == "present"
    )
    # Preserved, or the next scan re-hashes every byte it just moved: the scan's
    # short circuit compares st_mtime_ns against the stored value.
    assert os.stat(two_folders["destination_path"]).st_mtime_ns == before
    assert_no_dangling_rows(two_folders["hub"])


def test_a_copy_reports_its_bytes_as_they_are_copied_and_verified(
    two_folders, cross_device
):
    """A single large file must fill the progress bar while it copies, rather
    than sitting at ``0 / 1`` until it lands. Every byte is counted once by the
    copy and once by the read-back that verifies it, and the count arrives in
    chunks, before the outcome does."""
    size = os.path.getsize(two_folders["source_path"])
    counts: list[int] = []
    decided_after: list[int] = []
    mover = ModelMover(two_folders["hub"])
    mover.execute(
        mover.plan(
            [(two_folders["source_id"], "alice.safetensors")],
            two_folders["destination_id"],
        ),
        on_bytes=counts.append,
        on_progress=lambda _outcome: decided_after.append(sum(counts)),
    )

    assert size > 0
    assert sum(counts) == 2 * size
    assert decided_after == [2 * size], "the bytes were reported after the outcome"


def test_a_rename_reports_no_bytes(two_folders):
    counts: list[int] = []
    mover = ModelMover(two_folders["hub"])
    mover.execute(
        mover.plan(
            [(two_folders["source_id"], "alice.safetensors")],
            two_folders["destination_id"],
        ),
        on_bytes=counts.append,
    )
    assert counts == []


def test_a_same_drive_move_is_a_rename_and_copies_nothing(two_folders):
    """The ruling: same drive skips the copy, the verify and the space check.
    Proved by the inode surviving - a copy would allocate a new one - and by no
    partial file ever appearing."""
    source_inode = os.stat(two_folders["source_path"]).st_ino

    mover = ModelMover(two_folders["hub"])
    plan = mover.plan(
        [(two_folders["source_id"], "alice.safetensors")], two_folders["destination_id"]
    )
    assert plan.bytes_to_copy == 0, "a rename must not be counted as bytes to copy"
    assert plan.moves[0].same_device is True
    mover.execute(plan)

    # A copy allocates a new inode; a rename does not. This is the whole claim.
    assert os.stat(two_folders["destination_path"]).st_ino == source_inode
    assert not os.path.exists(two_folders["destination_path"] + PARTIAL_SUFFIX)
    assert not os.path.exists(two_folders["source_path"])
    assert_no_dangling_rows(two_folders["hub"])


def test_a_copy_that_does_not_verify_leaves_the_original_alone(
    two_folders, cross_device, monkeypatch
):
    """A bad write must cost the copy, never the original. The failure is
    reported per file and the source is still exactly where the row says."""
    # The destination reads back as something else entirely.
    monkeypatch.setattr(mover_module, "file_digest", lambda path, **_: "0" * 64)
    mover = ModelMover(two_folders["hub"])
    report = mover.execute(
        mover.plan(
            [(two_folders["source_id"], "alice.safetensors")],
            two_folders["destination_id"],
        )
    )

    assert [outcome.status for outcome in report.outcomes] == [STATUS_FAILED]
    assert os.path.exists(two_folders["source_path"])
    assert not os.path.exists(two_folders["destination_path"])
    assert not os.path.exists(two_folders["destination_path"] + PARTIAL_SUFFIX)
    assert set(locations(two_folders["hub"])) == {
        (two_folders["source_id"], "alice.safetensors")
    }
    assert_no_dangling_rows(two_folders["hub"])


def test_a_stale_recorded_hash_stops_the_move(two_folders, cross_device, hub):
    """``model.sha256`` is the interop identity: the Civitai lookup and the
    public ``{sha256}/file`` route both resolve on it. Carrying a hash that no
    longer names the bytes to a new path would spread the lie rather than fix
    it, so the move refuses and asks for a rescan."""
    with hub.transaction() as conn:
        conn.execute("UPDATE model SET sha256 = ?", ("f" * 64,))
    mover = ModelMover(hub)
    report = mover.execute(
        mover.plan(
            [(two_folders["source_id"], "alice.safetensors")],
            two_folders["destination_id"],
        )
    )
    assert [outcome.status for outcome in report.outcomes] == [STATUS_FAILED]
    assert "registered as" in report.outcomes[0].detail
    assert os.path.exists(two_folders["source_path"])
    assert not os.path.exists(two_folders["destination_path"])


def test_an_unhashed_checkpoint_still_verifies(two_folders, cross_device, hub):
    """A 24 GB checkpoint registers with ``sha256`` NULL. There is no recorded
    hash to compare against, so the verification is source-stream digest against
    destination re-read - which is the part that actually proves the copy."""
    with hub.transaction() as conn:
        conn.execute("UPDATE model SET sha256 = NULL, file_kind = 'checkpoint'")
    mover = ModelMover(hub)
    report = mover.execute(
        mover.plan(
            [(two_folders["source_id"], "alice.safetensors")],
            two_folders["destination_id"],
        )
    )
    assert [outcome.status for outcome in report.outcomes] == [STATUS_MOVED]
    assert os.path.exists(two_folders["destination_path"])
    assert_no_dangling_rows(hub)


# ===========================================================================
# The samples follow the file
# ===========================================================================
#
# A trained checkpoint's previews live beside it in ``<stem>_samples/``, put
# there by the ai-toolkit import. A move that left them behind would strand them
# in a folder the model no longer sits in, which is how they get deleted next.


def _with_samples(two_folders, *names):
    """Give the fixture's adapter a samples directory, as an import would."""
    samples = two_folders["source_dir"] / "alice_samples"
    samples.mkdir()
    for name in names:
        (samples / name).write_bytes(name.encode())
    return samples


@pytest.mark.parametrize("force_copy", [False, True], ids=["rename", "copy"])
def test_a_move_carries_the_samples_directory(two_folders, monkeypatch, force_copy):
    """Both paths, because both are real: same-drive is a rename and cross-drive
    is the copy/verify/commit/unlink invariant, and the samples ride inside each
    of them rather than being handled by one."""
    _with_samples(two_folders, "1712345678901__000000500_0.jpg")
    if force_copy:
        monkeypatch.setattr(mover_module, "same_device", lambda *_: False)

    mover = ModelMover(two_folders["hub"])
    report = mover.execute(
        mover.plan(
            [(two_folders["source_id"], "alice.safetensors")],
            two_folders["destination_id"],
        )
    )

    assert [outcome.status for outcome in report.outcomes] == [STATUS_MOVED]
    assert report.outcomes[0].detail is None
    moved = two_folders["destination_dir"] / "alice_samples"
    assert os.listdir(moved) == ["1712345678901__000000500_0.jpg"]
    assert not (two_folders["source_dir"] / "alice_samples").exists()
    assert not (moved.parent / ("alice_samples" + PARTIAL_SUFFIX)).exists()


@pytest.mark.skipif(os.name == "nt", reason="Windows has no folder fsync")
def test_copied_samples_are_on_disk_before_the_originals_go(
    two_folders, cross_device, monkeypatch
):
    _with_samples(two_folders, "a.jpg", "b.jpg")
    lost = _lost_at_each_removal(
        monkeypatch, two_folders["source_dir"], two_folders["destination_dir"]
    )

    mover = ModelMover(two_folders["hub"])
    items = [(two_folders["source_id"], "alice.safetensors")]
    mover.execute(mover.plan(items, two_folders["destination_id"]))

    assert lost and not any(lost), lost
    assert os.listdir(two_folders["source_dir"]) == []
    moved = two_folders["destination_dir"] / "alice_samples"
    assert sorted(os.listdir(moved)) == ["a.jpg", "b.jpg"]


def test_samples_whose_copy_cannot_be_flushed_stay_behind(
    two_folders, cross_device, monkeypatch
):
    samples = _with_samples(two_folders, "a.jpg")
    flush = mover_module._fsync_directory

    def refused(path):
        if "alice_samples" in path:
            raise OSError(errno.EIO, os.strerror(errno.EIO), path)
        flush(path)

    monkeypatch.setattr(mover_module, "_fsync_directory", refused)
    mover = ModelMover(two_folders["hub"])
    items = [(two_folders["source_id"], "alice.safetensors")]
    report = mover.execute(mover.plan(items, two_folders["destination_id"]))

    assert [outcome.status for outcome in report.outcomes] == [STATUS_MOVED]
    assert "not carried" in (report.outcomes[0].detail or "")
    assert os.listdir(samples) == ["a.jpg"]
    assert os.listdir(two_folders["destination_dir"]) == ["alice.safetensors"]


def test_the_samples_are_counted_into_the_space_check(two_folders, monkeypatch):
    """15 MB per run against a 1.9 GB copy: small, and not nothing when the
    destination is nearly full. Only on the copy path - a rename copies nothing,
    samples included."""
    _with_samples(two_folders, "a.jpg", "b.jpg")
    weights = os.path.getsize(two_folders["source_path"])
    previews = sum(
        os.path.getsize(two_folders["source_dir"] / "alice_samples" / name)
        for name in ("a.jpg", "b.jpg")
    )

    mover = ModelMover(two_folders["hub"])
    items = [(two_folders["source_id"], "alice.safetensors")]
    assert mover.plan(items, two_folders["destination_id"]).bytes_to_copy == 0

    monkeypatch.setattr(mover_module, "same_device", lambda *_: False)
    assert (
        mover.plan(items, two_folders["destination_id"]).bytes_to_copy
        == weights + previews
    )


@pytest.mark.parametrize("force_copy", [False, True], ids=["rename", "copy"])
def test_a_failed_samples_move_still_leaves_the_model_moved(
    two_folders, monkeypatch, force_copy
):
    """Non-fatal, and asserted rather than assumed: losing a preview must not
    cost the weights. The destination directory is occupied by something the
    move must not write over, so the carry genuinely fails."""
    _with_samples(two_folders, "1712345678901__000000500_0.jpg")
    squatter = two_folders["destination_dir"] / "alice_samples"
    squatter.mkdir()
    (squatter / "mine.jpg").write_bytes(b"somebody else's file")
    if force_copy:
        monkeypatch.setattr(mover_module, "same_device", lambda *_: False)

    mover = ModelMover(two_folders["hub"])
    report = mover.execute(
        mover.plan(
            [(two_folders["source_id"], "alice.safetensors")],
            two_folders["destination_id"],
        )
    )

    assert [outcome.status for outcome in report.outcomes] == [STATUS_MOVED]
    assert "not carried" in (report.outcomes[0].detail or "")
    # The file moved and its row committed; only the previews stayed behind.
    assert os.path.exists(two_folders["destination_path"])
    assert not os.path.exists(two_folders["source_path"])
    assert os.listdir(squatter) == ["mine.jpg"]
    assert_no_dangling_rows(two_folders["hub"])


@pytest.mark.parametrize("force_copy", [False, True], ids=["rename", "copy"])
def test_an_empty_samples_directory_at_the_destination_is_not_replaced(
    two_folders, monkeypatch, force_copy
):
    """The one case where the two platforms disagreed, pinned on both.

    ``os.rename`` over an **empty** existing directory silently replaces it on
    POSIX and raises ``FileExistsError`` on Windows, where four CI shards run.
    The non-empty squatter above therefore proves nothing about it: it fails
    everywhere. Carrying the samples checks the name first, so the owner's
    directory survives on every platform and the move still lands.
    """
    _with_samples(two_folders, "1712345678901__000000500_0.jpg")
    (two_folders["destination_dir"] / "alice_samples").mkdir()
    if force_copy:
        monkeypatch.setattr(mover_module, "same_device", lambda *_: False)

    mover = ModelMover(two_folders["hub"])
    report = mover.execute(
        mover.plan(
            [(two_folders["source_id"], "alice.safetensors")],
            two_folders["destination_id"],
        )
    )

    assert [outcome.status for outcome in report.outcomes] == [STATUS_MOVED]
    assert "already exists" in (report.outcomes[0].detail or "")
    assert os.listdir(two_folders["destination_dir"] / "alice_samples") == []
    assert os.listdir(two_folders["source_dir"] / "alice_samples") == [
        "1712345678901__000000500_0.jpg"
    ], "the previews were moved into, or over, a directory already at that name"
    assert os.path.exists(two_folders["destination_path"])


def test_previews_that_arrived_are_not_reported_as_lost(two_folders, monkeypatch):
    """The source removal is the LAST step, so it can fail with the previews
    already at the destination.

    Reporting that as "not carried" sends the owner hunting for previews that
    are exactly where they should be - and their obvious next move, re-running
    the move, hits the destination-exists refusal above. What is actually left
    is a duplicate at the source, which is the residue every other interruption
    in this module leaves and which belongs in the log, not the receipt.
    """
    _with_samples(two_folders, "1712345678901__000000500_0.jpg")
    monkeypatch.setattr(mover_module, "same_device", lambda *_: False)

    real_rmtree = mover_module.shutil.rmtree

    def fail_on_the_source(path, *args, **kwargs):
        if str(path) == str(two_folders["source_dir"] / "alice_samples"):
            raise OSError("the source directory is locked")
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(mover_module.shutil, "rmtree", fail_on_the_source)

    mover = ModelMover(two_folders["hub"])
    report = mover.execute(
        mover.plan(
            [(two_folders["source_id"], "alice.safetensors")],
            two_folders["destination_id"],
        )
    )

    assert [outcome.status for outcome in report.outcomes] == [STATUS_MOVED]
    assert report.outcomes[0].detail is None, (
        "previews that arrived were reported as lost; the receipt counts this "
        "as a file that moved without its training previews"
    )
    assert os.listdir(two_folders["destination_dir"] / "alice_samples") == [
        "1712345678901__000000500_0.jpg"
    ]
    # The duplicate the failed removal left. Logged, not reported.
    assert os.path.isdir(two_folders["source_dir"] / "alice_samples")


def test_a_model_with_no_samples_directory_moves_as_before(two_folders):
    """The common case, pinned: nothing is created beside a model that never had
    previews."""
    mover = ModelMover(two_folders["hub"])
    mover.execute(
        mover.plan(
            [(two_folders["source_id"], "alice.safetensors")],
            two_folders["destination_id"],
        )
    )
    assert os.listdir(two_folders["destination_dir"]) == ["alice.safetensors"]


# ===========================================================================
# Refused before the first byte
# ===========================================================================


def _pretend_junction(monkeypatch, directory):
    """Make *directory* read as a Windows junction: on Python 3.11 the only
    sign is the reparse tag ``lstat`` reports, so ``lstat`` reports it."""
    real_lstat = os.lstat

    def lstat(path, *args, **kwargs):
        if os.fspath(path) == str(directory):
            return SimpleNamespace(
                st_mode=stat.S_IFDIR,
                st_size=0,
                st_mtime_ns=0,
                st_reparse_tag=JUNCTION_TAG,
            )
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", lstat)


def test_a_junction_in_the_samples_keeps_them_behind_on_a_copy(
    two_folders, cross_device, monkeypatch
):
    """``copytree`` copies a junction as a folder holding what it points at, so
    the previews stay behind and the detail names the junction. The model
    still moves."""
    junction = _with_samples(two_folders, "a.jpg") / "elsewhere"
    junction.mkdir()
    (junction / "theirs.txt").write_bytes(b"not ours")
    _pretend_junction(monkeypatch, junction)

    mover = ModelMover(two_folders["hub"])
    report = mover.execute(
        mover.plan(
            [(two_folders["source_id"], "alice.safetensors")],
            two_folders["destination_id"],
        )
    )

    assert [outcome.status for outcome in report.outcomes] == [STATUS_MOVED]
    assert str(junction) in (report.outcomes[0].detail or "")
    assert os.listdir(two_folders["destination_dir"]) == ["alice.safetensors"]
    assert (junction / "theirs.txt").read_bytes() == b"not ours"


def test_space_is_checked_before_anything_is_written(
    two_folders, cross_device, monkeypatch
):
    """Per-file checking would fill the disk and fail on file 1,500 of 1,806,
    having already moved 1,499 - and there is no undo for shelf operations."""
    import shutil

    monkeypatch.setattr(
        mover_module.shutil,
        "disk_usage",
        lambda path: shutil._ntuple_diskusage(total=1, used=1, free=1),
    )
    mover = ModelMover(two_folders["hub"])
    with pytest.raises(MoveRefused) as excinfo:
        mover.plan(
            [(two_folders["source_id"], "alice.safetensors")],
            two_folders["destination_id"],
        )

    assert excinfo.value.status_code == 507
    assert os.path.exists(two_folders["source_path"])
    assert os.listdir(two_folders["destination_dir"]) == []


def test_a_relpath_that_escapes_its_folder_is_refused_not_unlinked(hub, tmp_path):
    """Containment (#776) on the delete/write path. ``model_file.relpath`` is a
    database value: a faulty scan, a restored hub or a bug can put anything in
    it, and this module is the one that unlinks what it names."""
    source_dir = tmp_path / "loras"
    destination_dir = tmp_path / "archive"
    source_dir.mkdir()
    destination_dir.mkdir()
    outsider = tmp_path / "precious.safetensors"
    outsider.write_bytes(b"not the shelf's to delete")

    source_id = register_folder(hub, source_dir)
    destination_id = register_folder(hub, destination_dir)
    with hub.transaction() as conn:
        cursor = conn.execute(
            "INSERT INTO model (file_kind, kind, sha256, filename, provenance, "
            "file_size, created_at) VALUES ('adapter', 'lora', ?, 'precious.safetensors',"
            " 'external', 25, '2026-08-09T00:00:00+00:00')",
            ("a" * 64,),
        )
        conn.execute(
            "INSERT INTO model_file (model_id, model_folder_id, relpath, state, "
            "seen_at) VALUES (?, ?, '../precious.safetensors', 'present', "
            "'2026-08-09T00:00:00+00:00')",
            (int(cursor.lastrowid), source_id),
        )

    mover = ModelMover(hub)
    with pytest.raises(MoveRefused, match="outside its registered folder"):
        mover.plan([(source_id, "../precious.safetensors")], destination_id)

    assert outsider.exists(), "a row outside the folder was acted on"
    assert os.listdir(destination_dir) == []


@pytest.mark.parametrize("force_copy", [False, True], ids=["rename", "copy"])
def test_a_destination_taken_after_planning_is_refused_not_clobbered(
    two_folders, monkeypatch, force_copy
):
    """The plan-time check is not enough, on either path.

    ``plan`` runs inside the POST and the write runs minutes later on the worker
    thread. Before the execution-time re-check this destroyed the file that
    arrived in between and reported ``moved``. Reproduced deterministically -
    write the destination between ``plan`` and ``execute`` - rather than by
    threading, because the window is the whole gap and needs no timing to enter.

    Publication refuses this too (the test below), so the detail is asserted as
    well as the status: it is the re-check's message, and it is what keeps this
    a refusal naming the file rather than a failure on the worker thread.
    """
    if force_copy:
        monkeypatch.setattr(mover_module, "same_device", lambda *_: False)
    mover = ModelMover(two_folders["hub"])
    plan = mover.plan(
        [(two_folders["source_id"], "alice.safetensors")], two_folders["destination_id"]
    )

    arrived = b"written after the move was planned"
    with open(two_folders["destination_path"], "wb") as handle:
        handle.write(arrived)

    report = mover.execute(plan)

    assert [outcome.status for outcome in report.outcomes] == [STATUS_FAILED]
    assert "already exists in the destination folder" in (
        report.outcomes[0].detail or ""
    ), "the refusal did not come from the execution-time re-check"
    with open(two_folders["destination_path"], "rb") as handle:
        assert handle.read() == arrived, "the move overwrote a file it never named"
    assert os.path.exists(two_folders["source_path"])
    assert set(locations(two_folders["hub"])) == {
        (two_folders["source_id"], "alice.safetensors")
    }
    assert_no_dangling_rows(two_folders["hub"])


@pytest.mark.parametrize("force_copy", [False, True], ids=["rename", "copy"])
def test_a_destination_created_at_publication_time_is_refused_not_clobbered(
    two_folders, monkeypatch, force_copy
):
    """The window the execution-time check cannot close (#1012).

    The check above runs *before* a copy and digest that takes minutes on a real
    checkpoint; publication happens after it. A file written into the destination
    name inside that gap was silently replaced by ``os.replace`` (copy path) or
    ``os.rename`` (rename path), and the move reported ``moved`` and removed the
    source. Only the publication itself can refuse it, which is what
    ``publish_no_clobber`` does.

    Entered deterministically at the instant that matters - the destination is
    created from inside the publication call, after the copy has been written and
    verified - rather than by threading. That barrier proves the refusal happens
    at publication rather than at the check minutes earlier; it cannot prove the
    claim is one syscall, because nothing in-process can be scheduled between a
    syscall's entry and its return. The two tests below cover what a claim that
    is not one syscall would leave behind instead.
    """
    if force_copy:
        monkeypatch.setattr(mover_module, "same_device", lambda *_: False)
    original_publish = mover_module.publish_no_clobber
    arrived = b"written by a trainer while the move was copying"

    def racing_publish(temporary_path, destination_path):
        with open(destination_path, "wb") as handle:
            handle.write(arrived)
        return original_publish(temporary_path, destination_path)

    monkeypatch.setattr(mover_module, "publish_no_clobber", racing_publish)
    with open(two_folders["source_path"], "rb") as handle:
        source_bytes = handle.read()

    mover = ModelMover(two_folders["hub"])
    report = mover.execute(
        mover.plan(
            [(two_folders["source_id"], "alice.safetensors")],
            two_folders["destination_id"],
        )
    )

    assert [outcome.status for outcome in report.outcomes] == [STATUS_FAILED]
    with open(two_folders["destination_path"], "rb") as handle:
        assert handle.read() == arrived, "the move overwrote a file it never named"
    with open(two_folders["source_path"], "rb") as handle:
        assert handle.read() == source_bytes, "the source did not survive the refusal"
    assert not os.path.exists(two_folders["destination_path"] + PARTIAL_SUFFIX)
    # No hub row moved, so no receipt claiming this file is in the destination.
    assert set(locations(two_folders["hub"])) == {
        (two_folders["source_id"], "alice.safetensors")
    }
    assert_no_dangling_rows(two_folders["hub"])


@pytest.mark.parametrize("force_copy", [False, True], ids=["rename", "copy"])
def test_a_publication_that_cannot_drop_its_source_leaves_the_name_free(
    two_folders, monkeypatch, force_copy
):
    """The half-state a single ``os.rename`` could not produce.

    On POSIX, publication is a claim and then a drop, and the drop can fail: a
    folder refuses the deletion, as a read-only folder does. Leaving the claim
    behind would put an unregistered copy at the destination *and* make that name
    refuse every later move of the same model - a move that fails and then cannot
    be retried. So the claim is removed and the failure reported. Windows
    publishes with one ``os.rename``, which fails on a file another process holds
    open, as ComfyUI holds a loaded model; there nothing is claimed, and the name
    has to be free all the same.
    """
    if force_copy:
        monkeypatch.setattr(mover_module, "same_device", lambda *_: False)

    # Only the publication fails: the first rename of the run on Windows, the
    # first unlink (the drop) elsewhere. The rollback's own unlink has to work,
    # which is the whole thing under test, and patching ``os.unlink`` wholesale
    # would break it and pass for the wrong reason.
    refused = "rename" if os.name == "nt" else "unlink"
    real_call = getattr(os, refused)
    calls = []

    def refuse_the_first_call(path, *rest):
        calls.append(path)
        if len(calls) == 1:
            raise PermissionError(f"{path} is held open by another process")
        real_call(path, *rest)

    monkeypatch.setattr(mover_module.os, refused, refuse_the_first_call)
    with open(two_folders["source_path"], "rb") as handle:
        source_bytes = handle.read()

    mover = ModelMover(two_folders["hub"])
    report = mover.execute(
        mover.plan(
            [(two_folders["source_id"], "alice.safetensors")],
            two_folders["destination_id"],
        )
    )

    assert [outcome.status for outcome in report.outcomes] == [STATUS_FAILED]
    with open(two_folders["source_path"], "rb") as handle:
        assert handle.read() == source_bytes
    assert not os.path.exists(two_folders["destination_path"]), (
        "the destination name is still claimed, so the move can never be retried"
    )
    assert set(locations(two_folders["hub"])) == {
        (two_folders["source_id"], "alice.safetensors")
    }
    assert_no_dangling_rows(two_folders["hub"])


@pytest.mark.parametrize("force_copy", [False, True], ids=["rename", "copy"])
def test_a_move_still_lands_where_hard_links_are_refused(
    two_folders, monkeypatch, force_copy
):
    """exFAT, a share, or ``fs.protected_hardlinks`` over a file of another uid.

    ``os.rename`` never needed a link - only write on the two directories - so
    refusing to move at all would be this fix breaking folders that worked. The
    reservation is the second attempt and is no-clobber for the same reason:
    ``O_CREAT|O_EXCL`` either creates the name or raises.
    """
    if force_copy:
        monkeypatch.setattr(mover_module, "same_device", lambda *_: False)

    def no_hard_links(*args, **kwargs):
        raise PermissionError("the destination filesystem has no hard links")

    monkeypatch.setattr(mover_module.os, "link", no_hard_links)
    with open(two_folders["source_path"], "rb") as handle:
        source_bytes = handle.read()

    mover = ModelMover(two_folders["hub"])
    report = mover.execute(
        mover.plan(
            [(two_folders["source_id"], "alice.safetensors")],
            two_folders["destination_id"],
        )
    )

    assert [outcome.status for outcome in report.outcomes] == [STATUS_MOVED]
    with open(two_folders["destination_path"], "rb") as handle:
        assert handle.read() == source_bytes
    assert not os.path.exists(two_folders["source_path"])
    assert set(locations(two_folders["hub"])) == {
        (two_folders["destination_id"], "alice.safetensors")
    }
    assert_no_dangling_rows(two_folders["hub"])


def test_the_reservation_refuses_a_taken_name_too(two_folders, monkeypatch):
    """The fallback is only worth having if it is no-clobber as well.

    Without this, a filesystem that cannot hard-link would quietly get the
    check-then-replace behaviour #1012 is about.
    """

    def no_hard_links(*args, **kwargs):
        raise PermissionError("the destination filesystem has no hard links")

    monkeypatch.setattr(mover_module.os, "link", no_hard_links)
    arrived = b"already at the destination name"
    with open(two_folders["destination_path"], "wb") as handle:
        handle.write(arrived)
    partial = two_folders["destination_path"] + PARTIAL_SUFFIX
    with open(partial, "wb") as handle:
        handle.write(b"the finished copy, waiting to be published")

    with pytest.raises(FileExistsError, match="was created while PixlStash"):
        mover_module.publish_no_clobber(partial, two_folders["destination_path"])

    with open(two_folders["destination_path"], "rb") as handle:
        assert handle.read() == arrived
    assert os.path.exists(partial), "the caller still owns its own copy"


def test_a_symlink_is_published_as_the_link(tmp_path):
    """A symlink moves as itself, as a rename moves it, and not as a second
    name for the file it points at."""
    real = tmp_path / "real.safetensors"
    real.write_bytes(b"weights")
    link = tmp_path / "link.safetensors"
    os.symlink(real, link)
    published = str(tmp_path / "moved.safetensors")

    mover_module.publish_no_clobber(str(link), published)

    assert os.readlink(published) == str(real)
    assert not os.path.lexists(link)


@pytest.mark.skipif(os.name == "nt", reason="Windows publishes with one rename")
def test_a_file_saved_at_the_old_name_after_the_link_is_kept(tmp_path, monkeypatch):
    """Between the link and the drop, another program saves over the old name,
    as an editor saving in place does: that file is not the one that moved."""
    source = tmp_path / "cat.png"
    source.write_bytes(b"the moved file")
    real_claim = mover_module._claim_destination

    def claim_then_save_over_the_old_name(temporary_path, destination_path):
        linked = real_claim(temporary_path, destination_path)
        saved = tmp_path / "saved.tmp"
        saved.write_bytes(b"another file")
        os.replace(saved, temporary_path)
        return linked

    monkeypatch.setattr(
        mover_module, "_claim_destination", claim_then_save_over_the_old_name
    )

    mover_module.publish_no_clobber(str(source), str(tmp_path / "moved.png"))

    assert {path.name: path.read_bytes() for path in tmp_path.iterdir()} == {
        "cat.png": b"another file",
        "moved.png": b"the moved file",
    }


@pytest.mark.skipif(os.name == "nt", reason="Windows publishes with one rename")
def test_a_file_saved_at_the_new_name_before_the_rollback_is_kept(
    tmp_path, monkeypatch
):
    """The drop fails, and before the claim is given back another program has
    saved over the new name: the rollback must not remove that file."""
    source = tmp_path / "cat.png"
    source.write_bytes(b"the moved file")
    destination = tmp_path / "moved.png"
    real_unlink = os.unlink
    calls = []

    def save_over_the_new_name_and_refuse_the_drop(path, *rest, **kwargs):
        calls.append(path)
        if len(calls) > 1:
            return real_unlink(path, *rest, **kwargs)
        saved = tmp_path / "saved.tmp"
        saved.write_bytes(b"another file")
        os.replace(saved, destination)
        raise PermissionError(f"{path} is in a read-only folder")

    monkeypatch.setattr(
        mover_module.os, "unlink", save_over_the_new_name_and_refuse_the_drop
    )

    with pytest.raises(PermissionError):
        mover_module.publish_no_clobber(str(source), str(destination))

    assert {path.name: path.read_bytes() for path in tmp_path.iterdir()} == {
        "cat.png": b"the moved file",
        "moved.png": b"another file",
    }


@pytest.mark.skipif(os.name == "nt", reason="Windows publishes with one rename")
def test_a_file_saved_over_the_reservation_is_kept_when_the_rename_fails(
    tmp_path, monkeypatch
):
    """Without hard links the name is reserved with an empty file, and a move
    to another drive then fails its rename with EXDEV: a file another program
    saved over the reservation meanwhile is not the reservation."""
    source = tmp_path / "cat.png"
    source.write_bytes(b"the moved file")
    destination = tmp_path / "moved.png"
    real_replace = os.replace

    def no_hard_links(*args, **kwargs):
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    def save_over_the_reservation_and_refuse(temporary_path, destination_path):
        saved = tmp_path / "saved.tmp"
        saved.write_bytes(b"another file")
        real_replace(saved, destination_path)
        raise OSError(errno.EXDEV, "Invalid cross-device link", temporary_path)

    monkeypatch.setattr(mover_module.os, "link", no_hard_links)
    monkeypatch.setattr(
        mover_module.os, "replace", save_over_the_reservation_and_refuse
    )

    with pytest.raises(OSError) as raised:
        mover_module.publish_no_clobber(str(source), str(destination))

    assert raised.value.errno == errno.EXDEV
    assert {path.name: path.read_bytes() for path in tmp_path.iterdir()} == {
        "cat.png": b"the moved file",
        "moved.png": b"another file",
    }


@pytest.mark.parametrize("force_copy", [False, True], ids=["rename", "copy"])
def test_a_destination_row_that_appears_at_commit_time_leaves_no_dangling_row(
    two_folders, hub, monkeypatch, force_copy
):
    """The second-order damage the ordering is supposed to make impossible.

    A rescan writes ``model_file`` and is deliberately **not** under
    ``SHELF_IO_LOCK``, so a row can appear at the destination key after the
    execution-time check and before the commit. ``_repoint``'s UPDATE then
    violates ``UNIQUE(model_folder_id, relpath)``, and an ``IntegrityError`` is
    not an ``OSError``: it used to escape the per-file handler entirely, so the
    source was never unlinked and - on the rename path - never put back either,
    leaving a committed row naming content it does not describe.

    Simulated by inserting the racing row from inside ``_repoint``, which is the
    exact instant the race has to land on.
    """
    if force_copy:
        monkeypatch.setattr(mover_module, "same_device", lambda *_: False)
    original_repoint = ModelMover._repoint

    def racing_repoint(self, move, plan, **kwargs):
        with hub.transaction() as conn:
            intruder = int(
                conn.execute(
                    "INSERT INTO model (file_kind, kind, sha256, filename, "
                    "provenance, file_size, created_at) VALUES ('adapter', "
                    "'lora', ?, 'alice.safetensors', 'external', 9, "
                    "'2026-08-09T00:00:00+00:00')",
                    ("b" * 64,),
                ).lastrowid
            )
            conn.execute(
                "INSERT INTO model_file (model_id, model_folder_id, relpath, "
                "state, seen_at) VALUES (?, ?, 'alice.safetensors', 'present', "
                "'2026-08-09T00:00:00+00:00')",
                (intruder, two_folders["destination_id"]),
            )
        return original_repoint(self, move, plan, **kwargs)

    monkeypatch.setattr(ModelMover, "_repoint", racing_repoint)
    mover = ModelMover(hub)
    report = mover.execute(
        mover.plan(
            [(two_folders["source_id"], "alice.safetensors")],
            two_folders["destination_id"],
        )
    )

    assert [outcome.status for outcome in report.outcomes] == [STATUS_FAILED]
    # The file is back where its row says it is, on both paths: renamed back
    # after the rename, or the copy discarded after the copy.
    assert os.path.exists(two_folders["source_path"])
    assert not os.path.exists(two_folders["destination_path"])
    assert (two_folders["source_id"], "alice.safetensors") in locations(hub)
    # The racing row is left for the rescan that owns it - deleting somebody
    # else's bookkeeping from inside a failed move is how a tombstone goes
    # missing - so ``assert_no_dangling_rows`` is deliberately not used here.
    assert (two_folders["destination_id"], "alice.safetensors") in locations(hub)


@pytest.mark.parametrize("force_copy", [False, True], ids=["rename", "copy"])
def test_forgetting_the_source_folder_mid_move_never_unlinks_the_source(
    two_folders, hub, monkeypatch, force_copy
):
    """Forget lands *inside* the move: the commit must refuse, not report zero rows.

    ``DELETE /model-folders/{id}`` drops the folder and every ``model_file`` row
    in it. If that lands after the copy and before ``_repoint``, the UPDATE
    matches nothing - and SQL calls that success, so the mover used to unlink the
    source and report ``moved`` with the destination bytes registered nowhere at
    all (#1017). That is the dangling residue inverted: a file no row names,
    after the only other copy was deleted.

    Simulated by running the forget from inside ``_repoint``, which is the exact
    instant it has to land on. The route cannot reach here any more - it takes
    ``SHELF_IO_LOCK`` - so this pins the mover's own half of the guard, which is
    what has to hold for a delete, a restored hub or a bug that gets there by
    another door.
    """
    if force_copy:
        monkeypatch.setattr(mover_module, "same_device", lambda *_: False)
    original_repoint = ModelMover._repoint

    def forget_then_repoint(self, move, plan, **kwargs):
        with hub.transaction() as conn:
            conn.execute(
                "DELETE FROM model_file WHERE model_folder_id = ?",
                (two_folders["source_id"],),
            )
            conn.execute(
                "DELETE FROM model_folder WHERE id = ?", (two_folders["source_id"],)
            )
        return original_repoint(self, move, plan, **kwargs)

    monkeypatch.setattr(ModelMover, "_repoint", forget_then_repoint)
    mover = ModelMover(hub)
    report = mover.execute(
        mover.plan(
            [(two_folders["source_id"], "alice.safetensors")],
            two_folders["destination_id"],
        )
    )

    assert [outcome.status for outcome in report.outcomes] == [STATUS_FAILED], (
        "a move whose registration vanished reported success"
    )
    # The bytes are where the forget left every other file in that folder: on
    # disk at the source path, unregistered. Renamed back on the rename path,
    # the copy discarded on the copy path - the undo the ordering already had.
    assert os.path.exists(two_folders["source_path"]), (
        "the source was unlinked on the strength of a commit that moved no row"
    )
    assert not os.path.exists(two_folders["destination_path"])
    assert not os.path.exists(two_folders["destination_path"] + PARTIAL_SUFFIX)
    assert locations(hub) == {}, "the forget's own deletion did not stand"
    assert_no_dangling_rows(hub)


@pytest.mark.parametrize(
    "failure", [mover_module.RepointLost, sqlite3.IntegrityError], ids=["lost", "taken"]
)
def test_a_failed_repoint_does_not_discard_the_file_through_a_swapped_folder(
    two_folders, cross_device, hub, monkeypatch, failure
):
    """Both undos remove the published copy by name. A folder on the way to it
    swapped for a link to the source's folder by then would have the source
    removed in its place."""

    def swap_then_fail(self, move, plan, **kwargs):
        _swap_for_a_link(two_folders["destination_dir"], two_folders["source_dir"])
        raise failure("simulated: the repoint failed")

    monkeypatch.setattr(ModelMover, "_repoint", swap_then_fail)
    mover = ModelMover(hub)
    report = mover.execute(
        mover.plan(
            [(two_folders["source_id"], "alice.safetensors")],
            two_folders["destination_id"],
        )
    )

    assert os.path.exists(two_folders["source_path"])
    assert [outcome.status for outcome in report.outcomes] == [STATUS_FAILED]
    assert "leads elsewhere" in report.outcomes[0].detail


def test_the_source_is_kept_when_the_copys_folder_is_swapped_after_the_repoint(
    two_folders, cross_device, hub, monkeypatch
):
    """The source goes after the row names the copy. A folder on the way to the
    copy swapped for a link to the source's folder by then leaves the row naming
    the source, so removing it would leave the row naming nothing."""
    repoint = ModelMover._repoint

    def repoint_then_a_swap(self, *args, **kwargs):
        repoint(self, *args, **kwargs)
        _swap_for_a_link(two_folders["destination_dir"], two_folders["source_dir"])

    monkeypatch.setattr(ModelMover, "_repoint", repoint_then_a_swap)
    mover = ModelMover(hub)
    report = mover.execute(
        mover.plan(
            [(two_folders["source_id"], "alice.safetensors")],
            two_folders["destination_id"],
        )
    )

    assert os.path.exists(two_folders["source_path"])
    assert [outcome.status for outcome in report.outcomes] == [STATUS_SOURCE_KEPT]
    assert_no_dangling_rows(hub)


def test_a_destination_reached_through_a_link_still_has_the_source_removed(
    two_folders, cross_device, hub
):
    """A registered folder that is itself a link was resolved when planned, so
    the copy's folder still leads where the plan found it."""
    destination_dir = two_folders["destination_dir"]
    _swap_for_a_link(destination_dir, f"{destination_dir}.real")
    mover = ModelMover(hub)
    report = mover.execute(
        mover.plan(
            [(two_folders["source_id"], "alice.safetensors")],
            two_folders["destination_id"],
        )
    )

    assert [outcome.status for outcome in report.outcomes] == [STATUS_MOVED]
    assert not os.path.exists(two_folders["source_path"])


@pytest.mark.parametrize("force_copy", [False, True], ids=["rename", "copy"])
def test_a_duplicate_fold_during_the_move_does_not_fail_it(
    two_folders, hub, monkeypatch, force_copy
):
    """The over-blocking direction of the #1017 guard, and it is the live one.

    ``CheckpointHashTask`` folds two rows that hash the same by rewriting
    ``model_file.model_id`` to the survivor, on the task runner and deliberately
    outside ``SHELF_IO_LOCK``, so it overlaps a multi-minute copy freely. The row
    is still there and still names this file - only its model was consolidated -
    so the move must commit.

    An earlier revision of the guard matched on ``model_id`` as well as the
    source key, which turned every one of these into a failed move with a
    finished copy thrown away. The key is ``PRIMARY KEY (model_folder_id,
    relpath)``: it already matches at most one row, so the extra predicate could
    only ever miss.
    """
    if force_copy:
        monkeypatch.setattr(mover_module, "same_device", lambda *_: False)
    original_repoint = ModelMover._repoint

    def fold_then_repoint(self, move, plan, **kwargs):
        with hub.transaction() as conn:
            survivor = int(
                conn.execute(
                    "INSERT INTO model (file_kind, kind, sha256, filename, "
                    "provenance, file_size, created_at) VALUES ('adapter', "
                    "'lora', ?, 'alice.safetensors', 'external', 9, "
                    "'2026-08-09T00:00:00+00:00')",
                    ("d" * 64,),
                ).lastrowid
            )
            conn.execute(
                "UPDATE model_file SET model_id = ? WHERE model_id = ?",
                (survivor, two_folders["model_id"]),
            )
        return original_repoint(self, move, plan, **kwargs)

    monkeypatch.setattr(ModelMover, "_repoint", fold_then_repoint)
    mover = ModelMover(hub)
    report = mover.execute(
        mover.plan(
            [(two_folders["source_id"], "alice.safetensors")],
            two_folders["destination_id"],
        )
    )

    assert [outcome.status for outcome in report.outcomes] == [STATUS_MOVED], (
        "a legitimate move was failed because another writer consolidated the "
        "row's model_id"
    )
    assert not os.path.exists(two_folders["source_path"])
    assert os.path.exists(two_folders["destination_path"])
    assert set(locations(hub)) == {(two_folders["destination_id"], "alice.safetensors")}
    assert_no_dangling_rows(hub)


def test_forgetting_the_source_folder_before_the_move_refuses_at_plan_time(
    two_folders, hub, cross_device
):
    """The other ordering, and the one that was always safe.

    Forget first and there is no folder to plan from, so the batch is refused
    before the first byte rather than half-executed. Pinned because the fix for
    the interleaved ordering must not be read as the only thing standing between
    a forgotten folder and a lost file.
    """
    with hub.transaction() as conn:
        conn.execute(
            "DELETE FROM model_file WHERE model_folder_id = ?",
            (two_folders["source_id"],),
        )
        conn.execute(
            "DELETE FROM model_folder WHERE id = ?", (two_folders["source_id"],)
        )

    with pytest.raises(MoveRefused):
        ModelMover(hub).plan(
            [(two_folders["source_id"], "alice.safetensors")],
            two_folders["destination_id"],
        )
    assert os.path.exists(two_folders["source_path"])
    assert not os.path.exists(two_folders["destination_path"])


def test_an_existing_destination_file_is_never_overwritten(two_folders, cross_device):
    """There is no undo for shelf operations, so a move must not destroy a file
    the caller never named."""
    existing = os.path.join(two_folders["destination_dir"], "alice.safetensors")
    with open(existing, "wb") as handle:
        handle.write(b"somebody else's adapter")

    mover = ModelMover(two_folders["hub"])
    with pytest.raises(MoveRefused, match="already exists"):
        mover.plan(
            [(two_folders["source_id"], "alice.safetensors")],
            two_folders["destination_id"],
        )

    with open(existing, "rb") as handle:
        assert handle.read() == b"somebody else's adapter"
    assert os.path.exists(two_folders["source_path"])


def test_a_symlink_at_the_destination_name_is_refused_not_written_through(
    two_folders, cross_device
):
    """The destination containment is **reachable**, and this is the case that
    proves it.

    ``basename`` neutralises ``..``; it does nothing about a symlink standing at
    the destination filename, and ``resolve_path_within`` calls ``realpath``. A
    *dangling* link is the sharp case: ``os.path.exists`` is False for it, so the
    collision check waves it through, and without the containment the copy would
    ``os.replace`` straight through the link and write outside the registered
    folder.
    """
    outside = two_folders["destination_dir"].parent / "outside"
    outside.mkdir()
    os.symlink(
        str(outside / "alice.safetensors"),
        os.path.join(two_folders["destination_dir"], "alice.safetensors"),
    )

    mover = ModelMover(two_folders["hub"])
    with pytest.raises(MoveRefused, match="outside the destination folder"):
        mover.plan(
            [(two_folders["source_id"], "alice.safetensors")],
            two_folders["destination_id"],
        )

    assert not (outside / "alice.safetensors").exists(), "written outside the folder"
    assert os.path.exists(two_folders["source_path"])


def test_two_files_that_would_collide_are_refused_before_either_moves(hub, tmp_path):
    """Filenames are flattened to the basename, so two copies in different
    subdirectories can land on one name. Refused as a batch: moving the first and
    failing the second would be a half-done operation with no undo."""
    source_dir = tmp_path / "loras"
    destination_dir = tmp_path / "archive"
    source_dir.mkdir()
    destination_dir.mkdir()
    source_id = register_folder(hub, source_dir)
    destination_id = register_folder(hub, destination_dir)
    register_file(hub, source_id, source_dir, os.path.join("v1", "alice.safetensors"))
    register_file(hub, source_id, source_dir, os.path.join("v2", "alice.safetensors"))

    mover = ModelMover(hub)
    with pytest.raises(MoveRefused, match="would both land on"):
        mover.plan(
            [
                (source_id, os.path.join("v1", "alice.safetensors")),
                (source_id, os.path.join("v2", "alice.safetensors")),
            ],
            destination_id,
        )
    assert os.listdir(destination_dir) == []


def test_a_source_folder_is_never_written_into(hub, tmp_path):
    """``kind='source'`` is an ai-toolkit output root: taken from, never
    catalogued in place, and never a destination."""
    source_dir = tmp_path / "loras"
    output_root = tmp_path / "output"
    source_dir.mkdir()
    output_root.mkdir()
    source_id = register_folder(hub, source_dir)
    output_id = register_folder(hub, output_root, kind="source")
    register_file(hub, source_id, source_dir, "alice.safetensors")

    with pytest.raises(MoveRefused, match="taken from"):
        ModelMover(hub).plan([(source_id, "alice.safetensors")], output_id)


def _row_without_a_file(hub, folder_id, relpath, state, model_id=None):
    """A location row with no file behind it, of *model_id* or of a new model."""
    with hub.transaction() as conn:
        if model_id is None:
            model_id = int(
                conn.execute(
                    "INSERT INTO model (file_kind, kind, sha256, filename, "
                    "display_name, provenance, file_size, created_at) VALUES "
                    "('adapter', 'lora', ?, ?, 'Named by its owner', 'external', "
                    "9, '2026-08-09T00:00:00+00:00')",
                    (
                        hashlib.sha256(f"gone {relpath}".encode()).hexdigest(),
                        os.path.basename(relpath),
                    ),
                ).lastrowid
            )
        conn.execute(
            "INSERT INTO model_file (model_id, model_folder_id, relpath, state, "
            "seen_at) VALUES (?, ?, ?, ?, '2026-08-09T00:00:00+00:00')",
            (model_id, folder_id, relpath, state),
        )
    return model_id


@pytest.mark.parametrize("delete_source", [True, False], ids=["move", "copy"])
@pytest.mark.parametrize("state", ["missing", "removed"])
@pytest.mark.parametrize("same_model", [False, True], ids=["other-model", "same-model"])
def test_a_model_moves_onto_a_name_whose_file_is_gone(
    two_folders, hub, same_model, state, delete_source
):
    """No scan ever deletes the row of a file that is gone, so refusing on it
    refused the name for good. The row is taken over, another model's too: that
    model keeps its own row and what its owner entered."""
    model_id = two_folders["model_id"]
    listed = _row_without_a_file(
        hub,
        two_folders["destination_id"],
        "alice.safetensors",
        state,
        model_id if same_model else None,
    )

    mover = ModelMover(hub)
    report = mover.execute(
        mover.plan(
            [(two_folders["source_id"], "alice.safetensors")],
            two_folders["destination_id"],
        ),
        delete_source=delete_source,
    )

    assert [outcome.status for outcome in report.outcomes] == [
        STATUS_MOVED if delete_source else STATUS_COPIED
    ]
    row = locations(hub)[(two_folders["destination_id"], "alice.safetensors")]
    assert (row["model_id"], row["state"]) == (model_id, "present")
    assert_no_dangling_rows(hub)
    if not same_model:
        kept = hub.fetchone("SELECT display_name FROM model WHERE id = ?", (listed,))
        assert kept["display_name"] == "Named by its owner"


@pytest.mark.parametrize("state", ["present", "unreachable"])
def test_a_name_whose_file_nobody_could_look_for_is_refused_at_plan_time(
    two_folders, hub, state
):
    """An unplugged drive says nothing about its files, so its rows keep their
    names, and the refusal says what helps. It comes before the first byte:
    ``_repoint`` would otherwise walk into ``UNIQUE`` after the whole copy."""
    _row_without_a_file(
        hub,
        two_folders["destination_id"],
        "alice.safetensors",
        state,
        two_folders["model_id"],
    )

    with pytest.raises(MoveRefused, match="connect the drive"):
        ModelMover(hub).plan(
            [(two_folders["source_id"], "alice.safetensors")],
            two_folders["destination_id"],
        )
    assert os.path.exists(two_folders["source_path"])
    assert not os.path.exists(two_folders["destination_path"])


def test_a_move_that_fails_at_commit_time_keeps_the_row_it_would_have_replaced(
    two_folders, hub, monkeypatch
):
    """The gone file's row goes in the transaction that takes its name, so a
    move that is undone puts it back."""
    listed = _row_without_a_file(
        hub, two_folders["destination_id"], "alice.safetensors", "missing"
    )
    original_repoint = ModelMover._repoint

    def forgotten_meanwhile(self, move, plan, **kwargs):
        with hub.transaction() as conn:
            conn.execute(
                "DELETE FROM model_file WHERE model_folder_id = ?",
                (two_folders["source_id"],),
            )
        return original_repoint(self, move, plan, **kwargs)

    monkeypatch.setattr(ModelMover, "_repoint", forgotten_meanwhile)
    mover = ModelMover(hub)
    report = mover.execute(
        mover.plan(
            [(two_folders["source_id"], "alice.safetensors")],
            two_folders["destination_id"],
        )
    )

    assert [outcome.status for outcome in report.outcomes] == [STATUS_FAILED]
    row = locations(hub)[(two_folders["destination_id"], "alice.safetensors")]
    assert (row["model_id"], row["state"]) == (listed, "missing")


def test_a_file_already_in_the_destination_is_reported_skipped_not_dropped(
    two_folders,
):
    """A mixed selection dropped onto a folder must do the obvious thing rather
    than error on the files that are already there - **and say so**.

    Dropping them from the plan silently made ``STATUS_SKIPPED`` dead code and
    left a client unable to reconcile the items it sent against the results it
    got: three items in, two results out, no way to tell which one went missing
    or why. ``total`` counts them too, so ``done == total`` still means finished.
    """
    mover = ModelMover(two_folders["hub"])
    plan = mover.plan(
        [(two_folders["source_id"], "alice.safetensors")], two_folders["source_id"]
    )
    assert plan.moves == []
    assert plan.total == 1, "an item the caller sent vanished from the tally"

    seen = []
    report = mover.execute(plan, on_progress=seen.append)
    assert [
        (o.source_folder_id, o.source_relpath, o.status) for o in report.outcomes
    ] == [(two_folders["source_id"], "alice.safetensors", STATUS_SKIPPED)]
    assert seen == report.outcomes, "a skipped item never reached the progress hook"
    assert report.outcomes[0].detail


def test_a_file_at_the_root_moves_into_a_subfolder_of_its_own_folder(hub, tmp_path):
    """The case #2204 was filed for: LoRAs at the root of a StabilityMatrix
    ``Models`` folder dropped onto ``Models/Lora``. One registered folder, so the
    old "already there" test - folder ids alone - skipped them and nothing moved.

    A rename, because it is one filesystem, and the row keeps its model: the
    sets and people hung off that model come along by construction.
    """
    models = tmp_path / "Models"
    (models / "Lora").mkdir(parents=True)
    folder_id = register_folder(hub, models)
    model_id, source_path = register_file(hub, folder_id, models, "alice.safetensors")

    mover = ModelMover(hub)
    plan = mover.plan(
        [(folder_id, "alice.safetensors")], folder_id, destination_subpath="Lora"
    )
    assert plan.skipped == [], "a root file was taken as already in Lora"
    assert plan.destination_subpath == "Lora"
    assert [move.same_device for move in plan.moves] == [True]

    report = mover.execute(plan)

    assert [outcome.status for outcome in report.outcomes] == [STATUS_MOVED]
    assert not os.path.exists(source_path)
    assert (models / "Lora" / "alice.safetensors").exists()
    relpath = os.path.join("Lora", "alice.safetensors")
    assert set(locations(hub)) == {(folder_id, relpath)}
    assert locations(hub)[(folder_id, relpath)]["model_id"] == model_id
    assert_no_dangling_rows(hub)


def test_a_file_already_in_the_target_subfolder_is_skipped(hub, tmp_path):
    """The skip rule's other half: a file directly in ``Lora`` dropped onto
    ``Lora`` is nothing to do, and one in ``Lora/old`` is not already there."""
    models = tmp_path / "Models"
    (models / "Lora" / "old").mkdir(parents=True)
    folder_id = register_folder(hub, models)
    here = os.path.join("Lora", "here.safetensors")
    deeper = os.path.join("Lora", "old", "deeper.safetensors")
    register_file(hub, folder_id, models, here)
    register_file(hub, folder_id, models, deeper)

    plan = ModelMover(hub).plan(
        [(folder_id, here), (folder_id, deeper)],
        folder_id,
        destination_subpath="Lora",
    )

    assert [(o.source_relpath, o.status) for o in plan.skipped] == [
        (here, STATUS_SKIPPED)
    ]
    assert [move.destination_relpath for move in plan.moves] == [
        os.path.join("Lora", "deeper.safetensors")
    ]


def test_a_cross_device_move_into_a_subfolder_copies_there(
    two_folders, cross_device, monkeypatch
):
    """The copy path lands in the subfolder too, and the space check is made
    against the directory the bytes go to."""
    hub = two_folders["hub"]
    (two_folders["destination_dir"] / "Lora").mkdir()
    checked = []
    real_require_space = mover_module.require_space

    def spy(path, needed):
        checked.append((path, needed))
        return real_require_space(path, needed)

    monkeypatch.setattr(mover_module, "require_space", spy)
    mover = ModelMover(hub)
    plan = mover.plan(
        [(two_folders["source_id"], "alice.safetensors")],
        two_folders["destination_id"],
        destination_subpath="Lora",
    )
    landing = os.path.realpath(two_folders["destination_dir"] / "Lora")
    assert checked == [(landing, plan.bytes_to_copy)]
    assert plan.bytes_to_copy > 0

    report = mover.execute(plan)

    assert [outcome.status for outcome in report.outcomes] == [STATUS_MOVED]
    relpath = os.path.join("Lora", "alice.safetensors")
    assert (two_folders["destination_dir"] / relpath).exists()
    assert set(locations(hub)) == {(two_folders["destination_id"], relpath)}
    assert_no_dangling_rows(hub)


def test_two_files_landing_on_one_name_in_a_subfolder_are_refused(hub, tmp_path):
    """The duplicate-destination check holds with a subpath: ``v1/a`` and
    ``v2/a`` both flatten to ``Lora/a``."""
    models = tmp_path / "Models"
    (models / "Lora").mkdir(parents=True)
    folder_id = register_folder(hub, models)
    first = os.path.join("v1", "alice.safetensors")
    second = os.path.join("v2", "alice.safetensors")
    register_file(hub, folder_id, models, first)
    register_file(hub, folder_id, models, second)

    with pytest.raises(MoveRefused, match="would both land on"):
        ModelMover(hub).plan(
            [(folder_id, first), (folder_id, second)],
            folder_id,
            destination_subpath="Lora",
        )


def test_an_existing_file_in_the_subfolder_is_never_overwritten(two_folders):
    """The free check is made at the subfolder's name, not the root's."""
    lora = two_folders["destination_dir"] / "Lora"
    lora.mkdir()
    (lora / "alice.safetensors").write_bytes(b"theirs")

    with pytest.raises(MoveRefused, match="already exists"):
        ModelMover(two_folders["hub"]).plan(
            [(two_folders["source_id"], "alice.safetensors")],
            two_folders["destination_id"],
            destination_subpath="Lora",
        )
    assert (lora / "alice.safetensors").read_bytes() == b"theirs"


@pytest.mark.parametrize(
    "subpath",
    [
        "..",
        "../loras",
        "Lora/../..",
        "/etc",
        "Lora/",
        "./Lora",
        "Lora\\x",
        "out",
        "inner",
        ".hidden",
    ],
    ids=[
        "dotdot",
        "dotdot-sibling",
        "dotdot-nested",
        "absolute",
        "trailing",
        "dot",
        "backslash",
        "symlink-out",
        "symlink-inside",
        "hidden",
    ],
)
def test_a_subpath_that_leaves_the_folder_is_refused(two_folders, subpath):
    """Every escape is a 400 before anything is written. ``out`` is a symlink
    inside the destination pointing at the source folder: plain by name, and
    only ``resolve_path_within`` can see where it leads. ``inner`` links to
    ``Lora`` and ``.hidden`` is a dot-name: both stay inside, and both are
    refused because the listing never offers them and a rescan would not find
    a file moved through the link."""
    destination_dir = two_folders["destination_dir"]
    (destination_dir / "Lora").mkdir()
    (destination_dir / ".hidden").mkdir()
    os.symlink(two_folders["source_dir"], destination_dir / "out")
    os.symlink(destination_dir / "Lora", destination_dir / "inner")

    with pytest.raises(MoveRefused) as refused:
        ModelMover(two_folders["hub"]).plan(
            [(two_folders["source_id"], "alice.safetensors")],
            two_folders["destination_id"],
            destination_subpath=subpath,
        )
    assert refused.value.status_code == 400
    assert os.path.exists(two_folders["source_path"])
    assert sorted(os.listdir(destination_dir / "Lora")) == []


def test_a_subfolder_removed_after_the_plan_is_not_recreated(two_folders):
    """The plan saw ``Lora``; it is gone by the time the worker writes. The
    file fails and stays where it was, and no ``Lora`` appears."""
    lora = two_folders["destination_dir"] / "Lora"
    lora.mkdir()
    mover = ModelMover(two_folders["hub"])
    plan = mover.plan(
        [(two_folders["source_id"], "alice.safetensors")],
        two_folders["destination_id"],
        destination_subpath="Lora",
    )
    lora.rmdir()

    report = mover.execute(plan)

    assert [outcome.status for outcome in report.outcomes] == [STATUS_FAILED]
    assert not lora.exists()
    assert os.path.exists(two_folders["source_path"])
    assert_no_dangling_rows(two_folders["hub"])


def test_a_missing_subfolder_is_refused_not_created(two_folders):
    with pytest.raises(MoveRefused, match="Create it first") as refused:
        ModelMover(two_folders["hub"]).plan(
            [(two_folders["source_id"], "alice.safetensors")],
            two_folders["destination_id"],
            destination_subpath="Lora",
        )
    assert refused.value.status_code == 409
    assert not (two_folders["destination_dir"] / "Lora").exists()


@pytest.mark.parametrize("movable", ["root_only", "fixed"])
def test_a_locked_destination_is_refused(two_folders, movable):
    """The managed store, the HuggingFace cache and the InsightFace packs take
    no drop: files do not leave them one at a time, and none arrive either."""
    hub = two_folders["hub"]
    with hub.transaction() as conn:
        conn.execute(
            "UPDATE model_folder SET movable = ? WHERE id = ?",
            (movable, two_folders["destination_id"]),
        )

    with pytest.raises(MoveRefused, match="locked") as refused:
        ModelMover(hub).plan(
            [(two_folders["source_id"], "alice.safetensors")],
            two_folders["destination_id"],
        )
    assert refused.value.status_code == 409
    assert os.path.exists(two_folders["source_path"])


def test_a_relocation_cannot_target_a_subfolder(hub, tmp_path):
    store = tmp_path / "store"
    target = tmp_path / "elsewhere"
    store.mkdir()
    (target / "sub").mkdir(parents=True)
    store_id = register_folder(hub, store)
    target_id = register_folder(hub, target)
    register_file(hub, store_id, store, "model.safetensors")

    with pytest.raises(MoveRefused, match="relocation"):
        ModelMover(hub).plan(
            [(store_id, "model.safetensors")],
            target_id,
            destination_subpath="sub",
            flatten=False,
            relocating=True,
        )


def test_a_cancel_after_a_skipped_item_still_cancels_every_move(hub, tmp_path):
    """The skipped items lead the report, so the cancelled tail must be indexed
    off ``plan.moves`` and not off how many outcomes exist. Off by the number of
    skipped items, the last file would silently never be reported at all."""
    source_dir = tmp_path / "loras"
    destination_dir = tmp_path / "archive"
    source_dir.mkdir()
    destination_dir.mkdir()
    source_id = register_folder(hub, source_dir)
    destination_id = register_folder(hub, destination_dir)
    register_file(hub, destination_id, destination_dir, "already.safetensors")
    for name in ("one.safetensors", "two.safetensors"):
        register_file(hub, source_id, source_dir, name)

    mover = ModelMover(hub)
    plan = mover.plan(
        [
            (destination_id, "already.safetensors"),
            (source_id, "one.safetensors"),
            (source_id, "two.safetensors"),
        ],
        destination_id,
    )
    report = mover.execute(plan, should_cancel=lambda: True)

    assert report.cancelled
    assert [outcome.status for outcome in report.outcomes] == [
        STATUS_SKIPPED,
        STATUS_CANCELLED,
        STATUS_CANCELLED,
    ]
    assert len(report.outcomes) == plan.total


def test_relocating_a_folder_keeps_its_subdirectories(hub, tmp_path, cross_device):
    """``flatten=False``: a folder that moves as a unit moves as a tree.

    Flattened, ``runA/model.safetensors`` and ``runB/model.safetensors`` collide
    on one name, which refuses the relocation permanently - and the refusal's
    advice ("move them separately") names a verb the shelf does not have.
    """
    store = tmp_path / "store"
    target = tmp_path / "elsewhere"
    store.mkdir()
    target.mkdir()
    store_id = register_folder(hub, store)
    target_id = register_folder(hub, target)
    nested = [
        os.path.join("runA", "model.safetensors"),
        os.path.join("runB", "model.safetensors"),
    ]
    for relpath in nested:
        register_file(hub, store_id, store, relpath)

    mover = ModelMover(hub)
    # Flattened, this same batch is the permanent 400.
    with pytest.raises(MoveRefused, match="would both land on"):
        mover.plan([(store_id, relpath) for relpath in nested], target_id)

    report = mover.execute(
        mover.plan(
            [(store_id, relpath) for relpath in nested], target_id, flatten=False
        )
    )

    assert [outcome.status for outcome in report.outcomes] == [STATUS_MOVED] * 2
    for relpath in nested:
        assert os.path.exists(os.path.join(target, relpath))
        assert not os.path.exists(os.path.join(store, relpath))
    assert set(locations(hub)) == {(target_id, relpath) for relpath in nested}
    assert_no_dangling_rows(hub)


@pytest.mark.skipif(os.name == "nt", reason="Windows has no folder fsync")
def test_the_folders_a_relocation_makes_are_on_disk_before_an_original_goes(
    hub, tmp_path, cross_device, monkeypatch
):
    """The copy's own folder is flushed with it; the folders above it hold the
    only name that leads there."""
    store, target = tmp_path / "store", tmp_path / "elsewhere"
    store.mkdir()
    target.mkdir()
    store_id = register_folder(hub, store)
    target_id = register_folder(hub, target)
    nested = os.path.join("trained", "runA", "model.safetensors")
    register_file(hub, store_id, store, nested)
    lost = _lost_at_each_removal(monkeypatch, store, target)

    mover = ModelMover(hub)
    mover.execute(mover.plan([(store_id, nested)], target_id, flatten=False))

    assert lost and not any(lost), lost
    assert (target / nested).is_file()
    assert not (store / nested).exists()


# ===========================================================================
# Cancel
# ===========================================================================


def test_cancel_stops_the_queue_and_rolls_nothing_back(hub, tmp_path, cross_device):
    """The ruling. The files already moved stay moved - there is no undo, and a
    rollback would need its own crash-window argument."""
    source_dir = tmp_path / "loras"
    destination_dir = tmp_path / "archive"
    source_dir.mkdir()
    destination_dir.mkdir()
    source_id = register_folder(hub, source_dir)
    destination_id = register_folder(hub, destination_dir)
    for name in ("a.safetensors", "b.safetensors", "c.safetensors"):
        register_file(hub, source_id, source_dir, name)

    cancelled_after = []

    def should_cancel():
        return bool(cancelled_after)

    def on_progress(outcome):
        cancelled_after.append(outcome)

    mover = ModelMover(hub)
    report = mover.execute(
        mover.plan(
            [
                (source_id, name)
                for name in ("a.safetensors", "b.safetensors", "c.safetensors")
            ],
            destination_id,
        ),
        should_cancel=should_cancel,
        on_progress=on_progress,
    )

    assert report.cancelled is True
    assert [outcome.status for outcome in report.outcomes] == [
        STATUS_MOVED,
        STATUS_CANCELLED,
        STATUS_CANCELLED,
    ]
    # Not rolled back: the first file is where the shelf now says it is.
    assert os.path.exists(destination_dir / "a.safetensors")
    assert not os.path.exists(source_dir / "a.safetensors")
    assert os.path.exists(source_dir / "b.safetensors")
    assert set(locations(hub)) == {
        (destination_id, "a.safetensors"),
        (source_id, "b.safetensors"),
        (source_id, "c.safetensors"),
    }
    assert_no_dangling_rows(hub)


def test_a_root_only_folder_refuses_a_per_item_move(tmp_path):
    """The containment site for the HuggingFace cache.

    That cache is `blobs/` under content hashes with `snapshots/` symlinking
    names onto them, it is shared with every other HF tool on the machine, and a
    declared row's relpath there is a whole repo directory. Moving one out does
    not relocate a model, it breaks HuggingFace's bookkeeping for ComfyUI too.
    `root_only` is the column that already says "this relocates as a whole", so
    the refusal is keyed on it and covers PixlStash's own engines and the
    InsightFace packs by the same stroke.
    """
    from pixlstash.services.model_mover import ModelMover, MoveRefused

    source = tmp_path / "hf-cache"
    source.mkdir()
    (source / "models--org--thing").mkdir()
    destination = tmp_path / "loras"
    destination.mkdir()

    hub = HubDatabase(str(tmp_path / "hub.db"))
    try:
        with hub.transaction() as conn:
            conn.execute(
                "INSERT INTO model_folder (id, path, kind, owner, movable, "
                "created_at) VALUES (1, ?, 'foreign', 'pixlstash', 'root_only', "
                "'2026-08-12T00:00:00Z')",
                (str(source),),
            )
            conn.execute(
                "INSERT INTO model_folder (id, path, kind, movable, created_at) "
                "VALUES (2, ?, 'user', 'per_item', '2026-08-12T00:00:00Z')",
                (str(destination),),
            )
            cursor = conn.execute(
                "INSERT INTO model (file_kind, kind, display_name, filename, "
                "provenance, file_size, created_at) VALUES ('engine', 'model', "
                "'org/thing', 'models--org--thing', 'builtin', 10, "
                "'2026-08-12T00:00:00Z')"
            )
            conn.execute(
                "INSERT INTO model_file (model_id, model_folder_id, relpath, "
                "state, seen_at) VALUES (?, 1, 'models--org--thing', 'present', "
                "'2026-08-12T00:00:00Z')",
                (int(cursor.lastrowid),),
            )

        mover = ModelMover(hub)
        with pytest.raises(MoveRefused) as refused:
            mover.plan([(1, "models--org--thing")], 2)
        assert "not moved one at a time" in str(refused.value)

        # The positive control: over-blocking is its own regression, so a
        # per_item folder must still move out in the same environment.
        (destination / "a.safetensors").write_bytes(b"x" * 10)
        with hub.transaction() as conn:
            # `sha256` is not optional on an adapter: the hub's CHECK is what
            # makes a tombstone re-linkable by content.
            cursor = conn.execute(
                "INSERT INTO model (file_kind, kind, sha256, display_name, "
                "filename, provenance, file_size, created_at) VALUES "
                "('adapter', 'lora', ?, 'A', 'a.safetensors', 'external', 10, "
                "'2026-08-12T00:00:00Z')",
                ("b" * 64,),
            )
            conn.execute(
                "INSERT INTO model_file (model_id, model_folder_id, relpath, "
                "state, seen_at) VALUES (?, 2, 'a.safetensors', 'present', "
                "'2026-08-12T00:00:00Z')",
                (int(cursor.lastrowid),),
            )
        # Into a third, unlocked folder: a locked one takes no drop (#2204).
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        with hub.transaction() as conn:
            conn.execute(
                "INSERT INTO model_folder (id, path, kind, movable, created_at) "
                "VALUES (3, ?, 'user', 'per_item', '2026-08-12T00:00:00Z')",
                (str(elsewhere),),
            )
        plan = mover.plan([(2, "a.safetensors")], 3)
        assert len(plan.moves) == 1, "a per_item source was wrongly refused"
    finally:
        hub.close()


# ===========================================================================
# Moving and renaming a directory inside a model folder (#2206)
# ===========================================================================
#
# A directory moves whole: its models, their `<stem>_samples/` and the files the
# shelf does not list. Every row under it is repointed in one transaction, and a
# refusal touches nothing. The route half is in tests/test_model_shelf_api.py.


@pytest.fixture
def dir_tree(hub, tmp_path):
    """``loras/sdxl`` with one catalogued model, its samples and a note, and an
    empty ``archive`` folder, both registered."""
    source_dir = tmp_path / "loras"
    destination_dir = tmp_path / "archive"
    source_dir.mkdir()
    destination_dir.mkdir()
    source_id = register_folder(hub, source_dir)
    destination_id = register_folder(hub, destination_dir)
    relpath = os.path.join("sdxl", "alice.safetensors")
    model_id, _ = register_file(hub, source_id, source_dir, relpath)
    samples = source_dir / "sdxl" / "alice_samples"
    samples.mkdir()
    (samples / "step_100.png").write_bytes(b"png")
    (source_dir / "sdxl" / "notes.txt").write_text("trained on 40 pictures")
    return {
        "hub": hub,
        "source_dir": source_dir,
        "destination_dir": destination_dir,
        "source_id": source_id,
        "destination_id": destination_id,
        "model_id": model_id,
        "relpath": relpath,
    }


@pytest.fixture
def dir_cross_device(monkeypatch):
    """Force the directory mover's copy path; see ``cross_device``."""
    monkeypatch.setattr(dir_mover_module, "same_device", lambda *_: False)


def _move_sdxl(tree, **kwargs):
    plan = plan_directory_move(
        tree["hub"],
        tree["source_id"],
        "sdxl",
        tree["destination_id"],
        kwargs.pop("destination_subpath", ""),
        kwargs.pop("new_name", None),
    )
    return plan, execute_directory_move(tree["hub"], plan, **kwargs)


def _assert_moved_to(tree, folder_dir, folder_id, new_dir):
    moved = folder_dir / new_dir
    assert (moved / "alice.safetensors").is_file()
    assert (moved / "alice_samples" / "step_100.png").read_bytes() == b"png"
    assert (moved / "notes.txt").read_text() == "trained on 40 pictures"
    assert not (tree["source_dir"] / "sdxl").exists()
    assert set(locations(tree["hub"])) == {
        (folder_id, os.path.join(new_dir, "alice.safetensors"))
    }
    row = locations(tree["hub"])[
        (folder_id, os.path.join(new_dir, "alice.safetensors"))
    ]
    assert row["model_id"] == tree["model_id"], "the move lost the model's curation"
    assert not list(folder_dir.glob("*" + PARTIAL_SUFFIX))
    assert_no_dangling_rows(tree["hub"])


def test_a_same_drive_directory_move_renames_and_repoints_every_row(dir_tree):
    plan, outcome = _move_sdxl(dir_tree)
    assert plan.same_drive is True
    assert (plan.models, plan.files, plan.other_files) == (1, 3, 2)
    assert outcome.status == STATUS_MOVED, outcome.detail
    _assert_moved_to(
        dir_tree, dir_tree["destination_dir"], dir_tree["destination_id"], "sdxl"
    )


def test_a_cross_drive_directory_move_copies_verifies_and_removes(
    dir_tree, dir_cross_device
):
    plan, outcome = _move_sdxl(dir_tree)
    assert plan.same_drive is False
    assert plan.bytes_to_copy == plan.bytes > 0
    assert outcome.status == STATUS_MOVED, outcome.detail
    _assert_moved_to(
        dir_tree, dir_tree["destination_dir"], dir_tree["destination_id"], "sdxl"
    )


@pytest.mark.skipif(os.name == "nt", reason="Windows has no folder fsync")
def test_a_copied_directory_is_on_disk_before_the_original_goes(
    dir_tree, dir_cross_device, monkeypatch
):
    destination_dir = dir_tree["destination_dir"]
    lost = _lost_at_each_removal(monkeypatch, dir_tree["source_dir"], destination_dir)

    _plan, outcome = _move_sdxl(dir_tree)

    assert (outcome.status, outcome.detail) == (STATUS_MOVED, None)
    assert lost and not any(lost), lost
    _assert_moved_to(dir_tree, destination_dir, dir_tree["destination_id"], "sdxl")


@pytest.mark.parametrize(
    "folder",
    [os.path.join("sdxl" + PARTIAL_SUFFIX, "alice_samples"), ""],
    ids=["inside the copy", "around the copy"],
)
def test_a_directory_copy_that_cannot_be_flushed_is_dropped(
    dir_tree, dir_cross_device, monkeypatch, folder
):
    """The move fails with the original and its row as they were, and the name
    is free for the next try."""
    destination_dir = dir_tree["destination_dir"]
    refuses = os.path.normpath(os.path.join(destination_dir, folder))
    flush = mover_module._fsync_directory

    def refused(path):
        if path == refuses:
            raise OSError(errno.EIO, os.strerror(errno.EIO), path)
        flush(path)

    monkeypatch.setattr(mover_module, "_fsync_directory", refused)

    _plan, outcome = _move_sdxl(dir_tree)

    assert outcome.status == STATUS_FAILED
    assert os.listdir(destination_dir) == []
    source = dir_tree["source_dir"] / "sdxl"
    assert sorted(os.listdir(source)) == [
        "alice.safetensors",
        "alice_samples",
        "notes.txt",
    ]
    assert os.listdir(source / "alice_samples") == ["step_100.png"]
    assert set(locations(dir_tree["hub"])) == {
        (dir_tree["source_id"], dir_tree["relpath"])
    }


def test_a_folder_swapped_for_a_link_during_a_directory_copy_is_left_alone(
    dir_tree, dir_cross_device, tmp_path, monkeypatch
):
    """The copy and its verify can take minutes, and the source is removed by
    name after them. A folder on the way swapped for a link to identical files
    meanwhile passes every size and time comparison, so only the resolved path
    tells them apart. The swap comes during the verify, the last of the wait."""
    outside = tmp_path / "outside"
    dir_mover_module.shutil.copytree(dir_tree["source_dir"], outside)
    digest = dir_mover_module.file_digest

    def swapped_during_the_verify(*args, **kwargs):
        if not os.path.islink(dir_tree["source_dir"]):
            _swap_for_a_link(dir_tree["source_dir"], outside)
        return digest(*args, **kwargs)

    monkeypatch.setattr(dir_mover_module, "file_digest", swapped_during_the_verify)
    _plan, outcome = _move_sdxl(dir_tree)

    assert outcome.status == STATUS_FAILED, outcome.detail
    assert (outside / "sdxl" / "alice.safetensors").is_file()
    assert (outside / "sdxl" / "notes.txt").read_text() == "trained on 40 pictures"
    assert not os.path.lexists(dir_tree["destination_dir"] / "sdxl")
    assert not list(dir_tree["destination_dir"].glob("*" + PARTIAL_SUFFIX))


def test_a_folder_swapped_for_a_link_to_the_copy_is_not_removed_through(
    dir_tree, dir_cross_device, monkeypatch
):
    """The source is removed by name after the rows are repointed. A folder on
    the way swapped for a link to the copy by then passes the size and time
    comparison, and removing the source through it would remove the copy."""
    repoint = dir_mover_module._repoint

    def repoint_then_a_swap(hub, plan):
        moved = repoint(hub, plan)
        _swap_for_a_link(dir_tree["source_dir"], dir_tree["destination_dir"])
        return moved

    monkeypatch.setattr(dir_mover_module, "_repoint", repoint_then_a_swap)
    _plan, outcome = _move_sdxl(dir_tree)

    copy = dir_tree["destination_dir"] / "sdxl"
    assert (copy / "alice.safetensors").is_file()
    assert (copy / "notes.txt").read_text() == "trained on 40 pictures"
    assert outcome.status == STATUS_MOVED
    assert "could not be removed" in outcome.detail


def test_a_subfolder_swapped_for_a_link_to_the_copy_is_not_removed_through(
    dir_tree, dir_cross_device, monkeypatch
):
    """The same one level down. The source is removed file by file from a list
    made before, and a subfolder swapped for a link to its copy since then would
    have the copy's samples removed through it."""
    listing = dir_mover_module._tree_listing
    samples = dir_tree["source_dir"] / "sdxl" / "alice_samples"
    copy = dir_tree["destination_dir"] / "sdxl"

    def list_then_a_swap(path):
        found = listing(path)
        if path.endswith(os.path.join("loras", "sdxl")):
            _swap_for_a_link(samples, copy / "alice_samples")
        return found

    monkeypatch.setattr(dir_mover_module, "_tree_listing", list_then_a_swap)
    _plan, outcome = _move_sdxl(dir_tree)

    assert (copy / "alice_samples" / "step_100.png").read_bytes() == b"png"
    assert outcome.status == STATUS_MOVED
    assert "could not be removed" in outcome.detail


def test_a_subfolder_swapped_during_the_sweep_is_not_emptied_through(
    dir_tree, dir_cross_device, monkeypatch
):
    """The empty folders left after the files go are removed by name, deepest
    first. A folder swapped for a link to its copy after the walk reached it
    would have the copy's empty folder removed through it."""
    empty = dir_tree["source_dir"] / "sdxl" / "portraits"
    (empty / "unsorted").mkdir(parents=True)
    copy = dir_tree["destination_dir"] / "sdxl"
    walk = os.walk

    def walk_then_a_swap(top, *args, **kwargs):
        for root, dirs, names in walk(top, *args, **kwargs):
            # Only the sweep walks bottom-up, so the listing and copy are untouched.
            if kwargs.get("topdown") is False and root == str(empty / "unsorted"):
                _swap_for_a_link(empty, copy / "portraits")
            yield root, dirs, names

    monkeypatch.setattr(dir_mover_module.os, "walk", walk_then_a_swap)
    _plan, outcome = _move_sdxl(dir_tree)

    assert (copy / "portraits" / "unsorted").is_dir()
    assert outcome.status == STATUS_MOVED
    assert "leads elsewhere" in outcome.detail
    assert "emptied folders were left" in outcome.detail


def test_a_destination_swapped_for_a_link_to_the_source_is_not_compared_with_it(
    dir_tree, dir_cross_device, monkeypatch
):
    """The copy is compared with the source by name before the source is
    removed. A folder on the way to the copy swapped for a link to the source's
    folder by then compares the source with itself."""
    repoint = dir_mover_module._repoint

    def repoint_then_a_swap(hub, plan):
        moved = repoint(hub, plan)
        _swap_for_a_link(dir_tree["destination_dir"], dir_tree["source_dir"])
        return moved

    monkeypatch.setattr(dir_mover_module, "_repoint", repoint_then_a_swap)
    _plan, outcome = _move_sdxl(dir_tree)

    source = dir_tree["source_dir"] / "sdxl"
    assert (source / "alice.safetensors").is_file()
    assert (source / "notes.txt").read_text() == "trained on 40 pictures"
    assert outcome.status == STATUS_MOVED
    assert "leads elsewhere" in outcome.detail


def test_a_destination_folder_reached_through_a_link_still_moves_across_drives(
    dir_tree, dir_cross_device, tmp_path
):
    """A registered folder that is itself a link was resolved when planned, so
    the copy's path still leads where the plan found it."""
    real = tmp_path / "big-drive" / "archive"
    real.mkdir(parents=True)
    linked = tmp_path / "linked-archive"
    os.symlink(real, linked, target_is_directory=True)
    linked_id = register_folder(dir_tree["hub"], linked)
    plan = plan_directory_move(
        dir_tree["hub"], dir_tree["source_id"], "sdxl", linked_id, ""
    )

    outcome = execute_directory_move(dir_tree["hub"], plan)

    assert outcome.status == STATUS_MOVED, outcome.detail
    _assert_moved_to(dir_tree, real, linked_id, "sdxl")


def test_a_junction_in_a_directory_fails_its_cross_drive_move(
    dir_tree, dir_cross_device, monkeypatch
):
    """A copy would turn the junction into a folder holding what it points at,
    so the move fails naming it, before anything is copied."""
    junction = dir_tree["source_dir"] / "sdxl" / "alice_samples" / "elsewhere"
    junction.mkdir()
    _pretend_junction(monkeypatch, junction)
    before = locations(dir_tree["hub"])

    _plan, outcome = _move_sdxl(dir_tree)

    assert outcome.status == STATUS_FAILED
    assert str(junction) in outcome.detail
    assert not list(dir_tree["destination_dir"].iterdir())
    assert locations(dir_tree["hub"]).keys() == before.keys()


def test_a_junction_in_a_directory_still_moves_by_rename(dir_tree, monkeypatch):
    """A rename keeps the junction a junction, so only a copy refuses it."""
    junction = dir_tree["source_dir"] / "sdxl" / "alice_samples" / "elsewhere"
    junction.mkdir()
    _pretend_junction(monkeypatch, junction)

    _plan, outcome = _move_sdxl(dir_tree)

    assert outcome.status == STATUS_MOVED, outcome.detail


def test_renaming_a_directory_is_a_move_into_its_own_parent(dir_tree):
    plan = plan_directory_move(
        dir_tree["hub"],
        dir_tree["source_id"],
        "sdxl",
        dir_tree["source_id"],
        "",
        "sdxl-1.0",
    )
    outcome = execute_directory_move(dir_tree["hub"], plan)
    assert outcome.status == STATUS_MOVED, outcome.detail
    _assert_moved_to(
        dir_tree, dir_tree["source_dir"], dir_tree["source_id"], "sdxl-1.0"
    )


def test_a_taken_name_is_refused_and_nothing_is_merged(dir_tree):
    (dir_tree["destination_dir"] / "sdxl").mkdir()
    (dir_tree["destination_dir"] / "sdxl" / "theirs.txt").write_text("keep")
    before = locations(dir_tree["hub"])
    with pytest.raises(MoveRefused) as refused:
        _move_sdxl(dir_tree)
    assert refused.value.status_code == 409
    assert (dir_tree["source_dir"] / "sdxl" / "alice.safetensors").is_file()
    assert sorted(p.name for p in (dir_tree["destination_dir"] / "sdxl").iterdir()) == [
        "theirs.txt"
    ]
    assert locations(dir_tree["hub"]).keys() == before.keys()


@pytest.mark.parametrize("state", ["missing", "removed"])
def test_a_directory_moves_onto_names_whose_files_are_gone(dir_tree, state):
    """Only the rows whose names the move needs are replaced."""
    hub, folder_id = dir_tree["hub"], dir_tree["destination_id"]
    bob = os.path.join("sdxl", "bob.safetensors")
    _row_without_a_file(hub, folder_id, dir_tree["relpath"], state)
    listed = _row_without_a_file(hub, folder_id, bob, state)

    _, outcome = _move_sdxl(dir_tree)

    assert outcome.status == STATUS_MOVED, outcome.detail
    rows = locations(hub)
    assert set(rows) == {(folder_id, dir_tree["relpath"]), (folder_id, bob)}
    moved = rows[(folder_id, dir_tree["relpath"])]
    assert (moved["model_id"], moved["state"]) == (dir_tree["model_id"], "present")
    assert rows[(folder_id, bob)]["model_id"] == listed


@pytest.mark.parametrize("state", ["present", "unreachable"])
def test_a_directory_whose_new_place_nobody_could_look_at_is_refused(dir_tree, state):
    _row_without_a_file(
        dir_tree["hub"], dir_tree["destination_id"], dir_tree["relpath"], state
    )
    with pytest.raises(MoveRefused, match="connect the drive") as refused:
        _move_sdxl(dir_tree)
    assert refused.value.status_code == 409
    assert (dir_tree["source_dir"] / "sdxl" / "alice.safetensors").is_file()


def test_a_directory_cannot_move_into_itself_or_below(dir_tree):
    (dir_tree["source_dir"] / "sdxl" / "inner").mkdir()
    for into in ("sdxl", "sdxl/inner"):
        with pytest.raises(MoveRefused) as refused:
            plan_directory_move(
                dir_tree["hub"],
                dir_tree["source_id"],
                "sdxl",
                dir_tree["source_id"],
                into,
            )
        assert refused.value.status_code == 400, into
    assert (dir_tree["source_dir"] / "sdxl" / "alice.safetensors").is_file()


def test_the_registered_root_and_a_locked_folder_are_refused(dir_tree):
    hub = dir_tree["hub"]
    with pytest.raises(MoveRefused) as refused:
        plan_directory_move(
            hub, dir_tree["source_id"], "", dir_tree["destination_id"], ""
        )
    assert refused.value.status_code == 400
    assert "registered folder itself" in str(refused.value)
    with hub.transaction() as conn:
        conn.execute(
            "UPDATE model_folder SET movable = 'root_only' WHERE id = ?",
            (dir_tree["destination_id"],),
        )
    with pytest.raises(MoveRefused) as refused:
        _move_sdxl(dir_tree)
    assert refused.value.status_code == 409


def test_a_directory_holding_a_registered_folder_is_refused(dir_tree):
    nested = dir_tree["source_dir"] / "sdxl" / "watched"
    nested.mkdir()
    register_folder(dir_tree["hub"], nested)
    with pytest.raises(MoveRefused) as refused:
        _move_sdxl(dir_tree)
    assert refused.value.status_code == 409
    assert nested.is_dir()


def test_a_cancelled_cross_drive_move_leaves_no_partial_and_repoints_nothing(
    dir_tree, dir_cross_device
):
    before = locations(dir_tree["hub"])
    _, outcome = _move_sdxl(dir_tree, should_cancel=lambda: True)
    assert outcome.status == STATUS_CANCELLED
    assert not list(dir_tree["destination_dir"].iterdir()), "the partial was left"
    assert (dir_tree["source_dir"] / "sdxl" / "alice.safetensors").is_file()
    assert locations(dir_tree["hub"]).keys() == before.keys()
    assert_no_dangling_rows(dir_tree["hub"])


def test_a_copy_that_does_not_verify_is_discarded_and_the_source_kept(
    dir_tree, dir_cross_device, monkeypatch
):
    monkeypatch.setattr(dir_mover_module, "file_digest", lambda path, **_: "0" * 64)
    before = locations(dir_tree["hub"])
    _, outcome = _move_sdxl(dir_tree)
    assert outcome.status == STATUS_FAILED
    assert "registered as" in outcome.detail
    assert not list(dir_tree["destination_dir"].iterdir())
    assert (dir_tree["source_dir"] / "sdxl" / "alice.safetensors").is_file()
    assert locations(dir_tree["hub"]).keys() == before.keys()


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no named pipes on Windows")
def test_a_named_pipe_in_the_directory_fails_the_copy_and_keeps_the_source(
    dir_tree, dir_cross_device
):
    """Opening a named pipe to read waits for a writer, which would hold the
    copy, and its cancel, for good."""
    pipe = dir_tree["source_dir"] / "sdxl" / "pipe.safetensors"
    with named_pipe(str(pipe)) as freed:
        _, outcome = _move_sdxl(dir_tree)
        # Inside the block: a move that went through takes the pipe with it.
        assert outcome.status == STATUS_FAILED, outcome.detail
    assert freed == [], "the copy opened the named pipe"
    assert "not a regular file" in outcome.detail
    assert not list(dir_tree["destination_dir"].iterdir())
    assert (dir_tree["source_dir"] / "sdxl" / "alice.safetensors").is_file()


def test_a_failed_repoint_renames_the_directory_back(dir_tree, monkeypatch):
    def lost(hub, plan):
        raise mover_module.RepointLost("simulated: the rows went away")

    monkeypatch.setattr(dir_mover_module, "_repoint", lost)
    _, outcome = _move_sdxl(dir_tree)
    assert outcome.status == STATUS_FAILED
    assert (dir_tree["source_dir"] / "sdxl" / "alice.safetensors").is_file()
    assert not (dir_tree["destination_dir"] / "sdxl").exists()
    assert_no_dangling_rows(dir_tree["hub"])


def test_a_failed_repoint_after_a_cross_drive_copy_discards_the_copy(
    dir_tree, dir_cross_device, monkeypatch
):
    def lost(hub, plan):
        raise mover_module.RepointLost("simulated: the rows went away")

    monkeypatch.setattr(dir_mover_module, "_repoint", lost)
    _, outcome = _move_sdxl(dir_tree)
    assert outcome.status == STATUS_FAILED
    assert (dir_tree["source_dir"] / "sdxl" / "alice.safetensors").is_file()
    assert not list(dir_tree["destination_dir"].iterdir())
    assert_no_dangling_rows(dir_tree["hub"])


def test_a_failed_repoint_does_not_discard_the_folder_through_a_swapped_one(
    dir_tree, dir_cross_device, monkeypatch
):
    """A failed repoint removes the published copy by name. A folder on the way
    to it swapped for a link to the source's folder by then would have the
    source removed in its place."""

    def swap_then_lost(hub, plan):
        _swap_for_a_link(dir_tree["destination_dir"], dir_tree["source_dir"])
        raise mover_module.RepointLost("simulated: the rows went away")

    monkeypatch.setattr(dir_mover_module, "_repoint", swap_then_lost)
    _, outcome = _move_sdxl(dir_tree)

    source = dir_tree["source_dir"] / "sdxl"
    assert (source / "alice.safetensors").is_file()
    assert (source / "notes.txt").read_text() == "trained on 40 pictures"
    assert outcome.status == STATUS_FAILED
    assert "leads elsewhere" in outcome.detail


def test_a_row_added_after_the_plan_is_repointed_too(dir_tree):
    """The rows are re-read inside the repoint: a rescan is not under the lock."""
    plan = plan_directory_move(
        dir_tree["hub"], dir_tree["source_id"], "sdxl", dir_tree["destination_id"], ""
    )
    register_file(
        dir_tree["hub"],
        dir_tree["source_id"],
        dir_tree["source_dir"],
        os.path.join("sdxl", "late.safetensors"),
    )
    assert execute_directory_move(dir_tree["hub"], plan).status == STATUS_MOVED
    assert_no_dangling_rows(dir_tree["hub"])


def test_a_file_written_into_the_source_during_the_copy_keeps_the_source(
    dir_tree, dir_cross_device, monkeypatch
):
    """The verify only knows the catalogued files; the removal must not take a
    preview a running job saved into the source after the copy began."""
    verify = dir_mover_module._verify
    late = dir_tree["source_dir"] / "sdxl" / "alice_samples" / "step_200.png"

    def verify_then_a_job_writes(plan, copy_root, **kwargs):
        verify(plan, copy_root, **kwargs)
        late.write_bytes(b"written mid-move")

    monkeypatch.setattr(dir_mover_module, "_verify", verify_then_a_job_writes)
    _, outcome = _move_sdxl(dir_tree)
    assert outcome.status == STATUS_MOVED
    assert "original was kept" in outcome.detail
    assert late.read_bytes() == b"written mid-move"
    assert (dir_tree["destination_dir"] / "sdxl" / "alice.safetensors").is_file()
    assert_no_dangling_rows(dir_tree["hub"])


def test_a_cross_drive_folder_move_reports_its_bytes(dir_tree, dir_cross_device):
    """Every file in the tree is counted as it copies, and the hashed model is
    counted again as it is read back - so a folder holding one large model
    fills the bar instead of sitting at ``0 / 1``."""
    sdxl = dir_tree["source_dir"] / "sdxl"
    tree_bytes = sum(p.stat().st_size for p in sdxl.rglob("*") if p.is_file())
    model_bytes = (sdxl / "alice.safetensors").stat().st_size
    counts: list[int] = []

    _, outcome = _move_sdxl(dir_tree, on_bytes=counts.append)

    assert outcome.status == STATUS_MOVED
    assert model_bytes > 0
    assert sum(counts) == tree_bytes + model_bytes


def test_a_file_rewritten_at_the_same_size_during_the_copy_keeps_the_source(
    dir_tree, dir_cross_device, monkeypatch
):
    """Size alone cannot tell a same-size rewrite from the file that was copied,
    so the source is kept when a file was written to after its copy began."""
    real_copy = dir_mover_module.copy_and_digest
    notes = dir_tree["source_dir"] / "sdxl" / "notes.txt"

    def copy_then_a_job_rewrites(source, destination, **kwargs):
        copied = real_copy(source, destination, **kwargs)
        if source == str(notes):
            notes.write_text("trained on 41 pictures")
            stat = notes.stat()
            os.utime(notes, ns=(stat.st_atime_ns, stat.st_mtime_ns + 10**9))
        return copied

    monkeypatch.setattr(dir_mover_module, "copy_and_digest", copy_then_a_job_rewrites)
    _, outcome = _move_sdxl(dir_tree)
    assert outcome.status == STATUS_MOVED
    assert "original was kept" in outcome.detail
    assert notes.read_text() == "trained on 41 pictures"
    assert_no_dangling_rows(dir_tree["hub"])


def test_a_partial_that_appeared_after_the_plan_is_not_discarded(
    dir_tree, dir_cross_device
):
    """The plan refuses a left-over partial; one that appears after it is not
    this move's, and the failed move must not remove it."""
    plan = plan_directory_move(
        dir_tree["hub"], dir_tree["source_id"], "sdxl", dir_tree["destination_id"], ""
    )
    foreign = dir_tree["destination_dir"] / ("sdxl" + PARTIAL_SUFFIX)
    foreign.mkdir()
    (foreign / "theirs.txt").write_text("keep")
    outcome = execute_directory_move(dir_tree["hub"], plan)
    assert outcome.status == STATUS_FAILED
    assert (foreign / "theirs.txt").read_text() == "keep"
    assert (dir_tree["source_dir"] / "sdxl" / "alice.safetensors").is_file()
    assert_no_dangling_rows(dir_tree["hub"])


def test_a_file_written_after_the_final_check_is_left_not_deleted(
    dir_tree, dir_cross_device, monkeypatch
):
    """The source goes file by file from the list just compared, never by
    ``rmtree``: a file that lands after that list is in no copy, so it stays."""
    listing = dir_mover_module._tree_listing
    late = dir_tree["source_dir"] / "sdxl" / "alice_samples" / "step_300.png"

    def list_then_a_job_writes(path):
        found = listing(path)
        if path == str(dir_tree["source_dir"] / "sdxl") or path.endswith(
            os.path.join("loras", "sdxl")
        ):
            late.write_bytes(b"written after the check")
        return found

    monkeypatch.setattr(dir_mover_module, "_tree_listing", list_then_a_job_writes)
    _, outcome = _move_sdxl(dir_tree)
    assert outcome.status == STATUS_MOVED
    assert "left there" in outcome.detail
    assert late.read_bytes() == b"written after the check"
    assert not (dir_tree["source_dir"] / "sdxl" / "alice.safetensors").exists()
    assert (dir_tree["destination_dir"] / "sdxl" / "alice.safetensors").is_file()
    assert_no_dangling_rows(dir_tree["hub"])


def test_an_empty_folder_made_after_the_final_check_is_left_not_swept(
    dir_tree, dir_cross_device, monkeypatch
):
    """An empty directory has no file to compare, so the sweep that tidies the
    source after the move must not take one the copy does not have."""
    listing = dir_mover_module._tree_listing
    made = dir_tree["source_dir"] / "sdxl" / "portraits"

    def list_then_a_folder_is_made(path):
        found = listing(path)
        if path.endswith(os.path.join("loras", "sdxl")):
            made.mkdir(exist_ok=True)
        return found

    monkeypatch.setattr(dir_mover_module, "_tree_listing", list_then_a_folder_is_made)
    _, outcome = _move_sdxl(dir_tree)
    assert outcome.status == STATUS_MOVED
    assert "left there" in outcome.detail
    assert made.is_dir()
    assert (dir_tree["destination_dir"] / "sdxl" / "alice.safetensors").is_file()
    assert_no_dangling_rows(dir_tree["hub"])


def test_a_kept_source_goes_back_by_rename_where_there_are_no_hard_links(
    tmp_path, monkeypatch
):
    """FAT, exFAT and some network mounts have no hard links: a file that fails
    the check after it was taken aside is renamed back rather than stranded."""
    source = tmp_path / "alice.safetensors"
    source.write_bytes(b"a" * 1024)
    copied = mover_module.file_signature(str(source))
    real_signature = mover_module.file_signature

    def changed_once_aside(path):
        found = real_signature(path)
        return found if path == str(source) else (0, 0, 0, 0)

    def no_hard_links(*args, **kwargs):
        raise PermissionError(1, "no hard links", args[0])

    monkeypatch.setattr(mover_module, "file_signature", changed_once_aside)
    monkeypatch.setattr(mover_module.os, "link", no_hard_links)

    assert mover_module.unlink_source(str(source), copied) is False
    assert source.read_bytes() == b"a" * 1024
    assert not _taken_aside(str(source))


def test_relocating_the_download_folder_never_overwrites_a_registered_copy(
    tmp_path,
):
    """A kept original has the name of its registered copy at the destination:
    carrying the folder's leftovers across must not move it on top (#2932)."""
    from pixlstash.routes.model_moves import _move_leftovers

    old, new = tmp_path / "old", tmp_path / "new"
    old.mkdir()
    new.mkdir()
    (old / "alice.safetensors").write_bytes(b"kept original")
    (new / "alice.safetensors").write_bytes(b"registered copy")
    (old / "selected_tags.csv").write_text("companion")

    _move_leftovers(str(old), str(new))

    assert (new / "alice.safetensors").read_bytes() == b"registered copy"
    assert (old / "alice.safetensors").read_bytes() == b"kept original"
    assert (new / "selected_tags.csv").read_text() == "companion"


@pytest.fixture
def leftovers(tmp_path, cross_device, monkeypatch):
    """An old and a new download folder on two drives, and a companion file."""
    old, new = tmp_path / "old", tmp_path / "new"
    (old / "wd14").mkdir(parents=True)
    new.mkdir()
    (old / "wd14" / "selected_tags.csv").write_text("companion")
    rename = os.rename

    def across_drives(source, destination, *args, **kwargs):
        if str(source).startswith(str(old)):
            raise OSError(errno.EXDEV, os.strerror(errno.EXDEV), source)
        return rename(source, destination, *args, **kwargs)

    monkeypatch.setattr(os, "rename", across_drives)
    return old, new


@pytest.mark.skipif(os.name == "nt", reason="Windows has no folder fsync")
def test_a_download_folders_leftovers_are_on_disk_before_the_originals_go(
    leftovers, monkeypatch
):
    old, new = leftovers
    lost = _lost_at_each_removal(monkeypatch, old, new)

    model_moves._move_leftovers(str(old), str(new))

    assert lost and not any(lost), lost
    assert (new / "wd14" / "selected_tags.csv").read_text() == "companion"
    assert not (old / "wd14" / "selected_tags.csv").exists()


def test_a_leftover_whose_copy_cannot_be_flushed_stays_behind(leftovers, monkeypatch):
    old, new = leftovers

    def refused(path):
        raise OSError(errno.EIO, os.strerror(errno.EIO), path)

    monkeypatch.setattr(model_moves, "_fsync_directory", refused)

    model_moves._move_leftovers(str(old), str(new))

    assert (old / "wd14" / "selected_tags.csv").read_text() == "companion"
    assert os.listdir(new / "wd14") == []


def test_a_kept_source_linked_back_is_not_reported_stranded(
    tmp_path, monkeypatch, caplog
):
    """Once the link has put the file back, failing to drop the private name
    is a leftover, not a file stranded away from its name."""
    source = tmp_path / "alice.safetensors"
    source.write_bytes(b"a" * 1024)
    copied = mover_module.file_signature(str(source))
    real_signature = mover_module.file_signature
    real_unlink = os.unlink

    def changed_once_aside(path):
        found = real_signature(path)
        return found if path == str(source) else (0, 0, 0, 0)

    def aside_held_open(path, *args, **kwargs):
        if str(path).endswith(".pixlstash-removing"):
            raise PermissionError(13, "in use", path)
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(mover_module, "file_signature", changed_once_aside)
    monkeypatch.setattr(mover_module.os, "unlink", aside_held_open)

    with caplog.at_level(logging.WARNING, logger=mover_module.logger.name):
        assert mover_module.unlink_source(str(source), copied) is False
    assert source.read_bytes() == b"a" * 1024
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
