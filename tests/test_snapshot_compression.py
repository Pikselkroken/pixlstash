"""Unit tests for the snapshot zstd compression helpers."""

import errno
import json
import logging
import os
import sqlite3
import sys
import tempfile
import time
import types
from pathlib import Path

import pytest
import zstandard

from pixlstash.server import Server
from pixlstash.utils.snapshot_compression import (
    COMPRESSED_SUFFIX,
    RESTORE_SCRATCH_PREFIX,
    SNAPSHOT_SCRATCH_MAX_AGE_SECONDS,
    SNAPSHOT_SCRATCH_PREFIX,
    compress_snapshot,
    decompress_snapshot,
    is_compressed,
    materialize_snapshot,
    sweep_snapshot_scratch,
)

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import recover_human_labels_from_snapshot as recover_labels  # noqa: E402


def _sample_bytes() -> bytes:
    # A header of random bytes plus a long compressible run - exercises both
    # that compression runs and that the round-trip is byte-exact.
    return os.urandom(2048) + (b"pixlstash" * 20000)


def test_is_compressed_suffix():
    assert is_compressed("a/b/c.sqlite.zst")
    assert is_compressed(f"x{COMPRESSED_SUFFIX}")
    assert not is_compressed("a/b/c.sqlite")


def test_compress_decompress_roundtrip(tmp_path):
    data = _sample_bytes()
    src = tmp_path / "snap.sqlite"
    src.write_bytes(data)

    archive = tmp_path / f"snap{COMPRESSED_SUFFIX}"
    size = compress_snapshot(str(src), str(archive))
    assert size == os.path.getsize(archive) > 0
    # The compressible payload must actually shrink.
    assert size < len(data), "Archive should be smaller than the source"

    out = tmp_path / "out.sqlite"
    decompress_snapshot(str(archive), str(out))
    assert out.read_bytes() == data, "Round-trip must be byte-exact"


def test_a_changed_byte_in_an_archive_is_refused(tmp_path):
    """A byte changed on disk decompressed to a different database, silently."""
    data = os.urandom(64 * 1024)
    src = tmp_path / "snap.sqlite"
    src.write_bytes(data)
    archive = tmp_path / f"snap{COMPRESSED_SUFFIX}"
    compress_snapshot(str(src), str(archive))
    stored = bytearray(archive.read_bytes())
    # Random bytes do not compress, so zstd stores them as they are.
    at = stored.find(data[32768:32832])
    assert at > 0, "zstd no longer stores incompressible bytes as they are"
    stored[at] ^= 1
    archive.write_bytes(stored)

    with pytest.raises(zstandard.ZstdError):
        decompress_snapshot(str(archive), str(tmp_path / "out.sqlite"))


def test_materialize_handles_compressed_and_plain(tmp_path):
    data = _sample_bytes()
    src = tmp_path / "snap.sqlite"
    src.write_bytes(data)
    archive = tmp_path / f"snap{COMPRESSED_SUFFIX}"
    compress_snapshot(str(src), str(archive))

    # Compressed → decompresses.
    from_zst = tmp_path / "from_zst.sqlite"
    materialize_snapshot(str(archive), str(from_zst))
    assert from_zst.read_bytes() == data

    # Plain → copies byte-for-byte.
    from_plain = tmp_path / "from_plain.sqlite"
    materialize_snapshot(str(src), str(from_plain))
    assert from_plain.read_bytes() == data


def test_sweep_removes_only_old_scratch_named_by_its_writers(tmp_path, caplog):
    scratch = tmp_path / "snapshots" / ".tmp"
    # Named as tempfile.mkdtemp names them: the prefix and eight characters.
    old_capture = scratch / f"{SNAPSHOT_SCRATCH_PREFIX}capture1"
    old_restore = scratch / f"{RESTORE_SCRATCH_PREFIX}restore1"
    fresh = scratch / f"{RESTORE_SCRATCH_PREFIX}restore2"
    stranger = scratch / "kept-by-hand"
    owners = scratch / f"{SNAPSHOT_SCRATCH_PREFIX}kept-by-hand"
    longer = scratch / f"{SNAPSHOT_SCRATCH_PREFIX}capture1-mine"
    elsewhere = tmp_path / "elsewhere"
    for folder in (
        old_capture,
        old_restore,
        fresh,
        stranger,
        owners,
        longer,
        elsewhere,
    ):
        folder.mkdir(parents=True)
        (folder / "snapshot.sqlite").write_bytes(b"test-scratch")
    link = scratch / f"{SNAPSHOT_SCRATCH_PREFIX}symlink1"
    link.symlink_to(elsewhere, target_is_directory=True)
    past = time.time() - SNAPSHOT_SCRATCH_MAX_AGE_SECONDS - 60
    for folder in (old_capture, old_restore, stranger, owners, longer, elsewhere):
        os.utime(folder, (past, past))

    with caplog.at_level(
        logging.WARNING, logger="pixlstash.utils.snapshot_compression"
    ):
        sweep_snapshot_scratch(str(tmp_path))

    # Followed, the link reads as an old scratch dir; rmtree refuses a link and
    # the sweep logs that, so the link surviving does not show it was skipped.
    assert not caplog.records
    assert not old_capture.exists()
    assert not old_restore.exists()
    assert (fresh / "snapshot.sqlite").exists()
    assert (stranger / "snapshot.sqlite").exists()
    assert (owners / "snapshot.sqlite").exists()
    assert (longer / "snapshot.sqlite").exists()
    assert link.is_symlink() and (elsewhere / "snapshot.sqlite").exists()


@pytest.mark.parametrize("linked", ["snapshots", "snapshots/.tmp"])
def test_sweep_refuses_a_scratch_folder_linked_outside_the_library(
    tmp_path, caplog, linked
):
    library = tmp_path / "library"
    outside = tmp_path / "outside"
    link = library / linked
    scratch = library / "snapshots" / ".tmp"
    found = outside / scratch.relative_to(link) / f"{SNAPSHOT_SCRATCH_PREFIX}capture1"
    found.mkdir(parents=True)
    past = time.time() - SNAPSHOT_SCRATCH_MAX_AGE_SECONDS - 60
    os.utime(found, (past, past))
    link.parent.mkdir(parents=True)
    link.symlink_to(outside, target_is_directory=True)

    with caplog.at_level(
        logging.WARNING, logger="pixlstash.utils.snapshot_compression"
    ):
        sweep_snapshot_scratch(str(library))

    assert found.exists()
    assert "outside the library" in caplog.text


def test_sweep_follows_links_that_stay_inside_the_library(tmp_path):
    library = tmp_path / "library"
    kept_elsewhere = library / "kept-elsewhere"
    old = kept_elsewhere / ".tmp" / f"{SNAPSHOT_SCRATCH_PREFIX}capture1"
    old.mkdir(parents=True)
    past = time.time() - SNAPSHOT_SCRATCH_MAX_AGE_SECONDS - 60
    os.utime(old, (past, past))
    (library / "snapshots").symlink_to(kept_elsewhere, target_is_directory=True)
    library_link = tmp_path / "library-link"
    library_link.symlink_to(library, target_is_directory=True)

    sweep_snapshot_scratch(str(library_link))

    assert not old.exists()


def test_sweep_goes_on_past_an_entry_whose_type_cannot_be_read(tmp_path, monkeypatch):
    """When the listing gives no entry type, ``is_dir`` stats the entry, and
    that can fail. The sweep runs while the server starts, so such an entry is
    skipped and the next one is still removed."""
    scratch = tmp_path / "snapshots" / ".tmp"
    unprobed = scratch / f"{SNAPSHOT_SCRATCH_PREFIX}unprobed"
    old = scratch / f"{RESTORE_SCRATCH_PREFIX}restore1"
    past = time.time() - SNAPSHOT_SCRATCH_MAX_AGE_SECONDS - 60
    for folder in (unprobed, old):
        folder.mkdir(parents=True)
        os.utime(folder, (past, past))

    def _probe_fails(follow_symlinks=True):
        raise PermissionError(errno.EACCES, "Permission denied", str(unprobed))

    real_scandir = os.scandir

    def _scandir(path="."):
        if path != str(scratch):
            return real_scandir(path)
        with real_scandir(path) as listing:
            rest = [entry for entry in listing if entry.name == old.name]
        first = types.SimpleNamespace(
            name=unprobed.name, path=str(unprobed), is_dir=_probe_fails
        )
        return [first, *rest]

    monkeypatch.setattr(os, "scandir", _scandir)

    sweep_snapshot_scratch(str(tmp_path))

    assert unprobed.exists()
    assert not old.exists()


def test_server_start_sweeps_the_library_scratch(tmp_path):
    image_root = tmp_path / "library"
    scratch = image_root / "snapshots" / ".tmp"
    scratch.mkdir(parents=True)
    old = tempfile.mkdtemp(prefix=SNAPSHOT_SCRATCH_PREFIX, dir=scratch)
    past = time.time() - SNAPSHOT_SCRATCH_MAX_AGE_SECONDS - 60
    os.utime(old, (past, past))
    config_path = tmp_path / "server-config.json"
    config_path.write_text(
        json.dumps({"image_root": str(image_root), "disable_background_workers": True})
    )

    with Server(str(config_path)):
        assert not os.path.exists(old)


def test_recover_labels_script_reads_a_compressed_baseline(tmp_path, monkeypatch):
    """SQLite cannot attach the archive itself, so every current baseline failed."""
    live = tmp_path / "vault.db"
    baseline = tmp_path / "snapshots" / "baseline.sqlite"
    baseline.parent.mkdir()
    for path, tags in ((live, ["bad anatomy"]), (baseline, ["blurry"])):
        conn = sqlite3.connect(path)
        conn.executescript(
            "CREATE TABLE picture (id INTEGER PRIMARY KEY);"
            "CREATE TABLE tag (picture_id INTEGER, tag TEXT);"
            "CREATE TABLE tag_prediction (id INTEGER PRIMARY KEY, picture_id INTEGER,"
            " tag TEXT, confidence REAL, model_version TEXT, status TEXT,"
            " predicted_at TEXT, label_state TEXT, label_source TEXT, labeled_at TEXT,"
            " label_model_version TEXT, label_confidence REAL);"
            "CREATE TABLE snapshot (id INTEGER, relative_path TEXT, created_at TEXT);"
            "INSERT INTO snapshot VALUES"
            " (1, 'snapshots/baseline.sqlite.zst', '2026-01-01 00:00:00');"
            "INSERT INTO picture VALUES (1);"
        )
        conn.executemany("INSERT INTO tag VALUES (1, ?)", [(tag,) for tag in tags])
        conn.commit()
        conn.close()
    compress_snapshot(str(baseline), f"{baseline}.zst")
    baseline.unlink()
    monkeypatch.setattr(
        sys, "argv", ["recover", str(live), "--all-projects", "--apply"]
    )
    monkeypatch.setattr(recover_labels, "ANOMALY_LABELS", {"bad anatomy", "blurry"})

    recover_labels.main()

    conn = sqlite3.connect(live)
    labels = conn.execute("SELECT tag, label_state FROM tag_prediction").fetchall()
    conn.close()
    assert sorted(labels) == [("bad anatomy", "POS"), ("blurry", "NEG")]
    assert os.listdir(tmp_path / "snapshots" / ".tmp") == []
