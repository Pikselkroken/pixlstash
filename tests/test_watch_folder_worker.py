import builtins
import errno
import io
import logging
import os
import runpy
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlmodel import select

from pixlstash.server import Server
from pixlstash.task_runner import TaskRunner
from pixlstash.work_planner import WorkPlanner
from pixlstash.event_types import EventType
from pixlstash.services import comfyui_service
from pixlstash.services.library_settings_service import set_caption_sync
from pixlstash.db_models.character import Character
from pixlstash.db_models.import_folder import ImportFolder
from pixlstash.db_models.picture import Picture
from pixlstash.db_models.picture_project import PictureProjectMember
from pixlstash.db_models.picture_set import PictureSet, PictureSetMember
from pixlstash.db_models.picture_stack import PictureStack
from pixlstash.db_models.project import Project
from pixlstash.db_models.tag import TAG_PENDING_SENTINEL, Tag
from pixlstash.db_models.reference_folder import ReferenceFolder
from pixlstash.db_models.tag_prediction import TagPrediction
from pixlstash.services.scrapheap_service import purge_scrapheap_pictures
from pixlstash.tasks import (
    TaskType,
    missing_watch_folder_import_finder,
    watch_folder_import_task,
)
from pixlstash.tasks.watch_folder_import_task import WatchFolderImportTask
from pixlstash.utils import caption_file_utils, path_utils, reference_folder_validator
from pixlstash.utils.image_processing.image_utils import ImageUtils
from tests.utils import named_pipe

API_PREFIX = "/api/v1"

# Upper bound for "the watcher eventually imports the file" polls below. These
# loops break as soon as the expected pictures appear, so a generous bound costs
# a passing run nothing and only bounds the failing case. It has to be generous:
# CI runs the backend gate as 8 concurrent shards (plus 4 Windows), so a runner
# is far more contended than when these waits were written against a single
# sequential job, and a scan cycle can take much longer in wall-clock terms.
_IMPORT_WAIT_SECONDS = 60


def test_watch_folder():
    """Test watching a folder for changes."""
    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = f"{temp_dir}/server-config.json"
        pictures_dir = os.path.abspath(
            os.path.join(os.path.dirname(__file__), "..", "pictures")
        )
        assert os.path.isdir(pictures_dir), "Pictures directory not found"
        image_files = [
            f
            for dirpath, _, filenames in os.walk(pictures_dir)
            for f in filenames
            if f.lower().endswith((".png", ".jpg", ".jpeg", ".webp"))
        ]
        assert image_files, "No images found in pictures directory"

        with Server(server_config_path) as server:
            with TestClient(server.api) as client:
                # First login to set the password
                response = client.post(
                    f"{API_PREFIX}/login",
                    json={"username": "testuser", "password": "testpassword"},
                )
                assert response.status_code == 200
                assert (
                    response.json()["message"]
                    == "Username and password set successfully."
                )

                create_folder = client.post(
                    f"{API_PREFIX}/import-folders",
                    json={
                        "folder": pictures_dir,
                        "delete_after_import": False,
                    },
                )
                assert create_folder.status_code == 200

                start = time.monotonic()
                pictures = []
                expected_count = len(image_files)
                while time.monotonic() - start < _IMPORT_WAIT_SECONDS:
                    pictures = server.vault.db.run_task(
                        lambda session: Picture.find(session)
                    )
                    if len(pictures) >= expected_count:
                        break
                    time.sleep(0.25)

                assert len(pictures) == expected_count, (
                    f"Expected {expected_count} pictures, got {len(pictures)}"
                )
                assert all(pic.import_source_folder == pictures_dir for pic in pictures)

                filtered = client.get(
                    f"{API_PREFIX}/pictures",
                    params={
                        "fields": "grid",
                        "import_source_folder": pictures_dir,
                    },
                )
                assert filtered.status_code == 200
                assert len(filtered.json()) == expected_count

                empty_filtered = client.get(
                    f"{API_PREFIX}/pictures",
                    params={
                        "fields": "grid",
                        "import_source_folder": os.path.join(pictures_dir, "_missing"),
                    },
                )
                assert empty_filtered.status_code == 200
                assert empty_filtered.json() == []

                _assert_inbox_round_trip(client, server, pictures)


def _assert_inbox_round_trip(client, server, pictures):
    """The Inbox is what was added within its period and has no person or set."""
    ids = sorted(pic.id for pic in pictures)

    def inbox_ids(period="14d", **extra):
        listed = client.get(
            f"{API_PREFIX}/pictures",
            params={"fields": "grid", "inbox": period, **extra},
        )
        assert listed.status_code == 200, listed.text
        return sorted(row["id"] for row in listed.json())

    def inbox_count(period="14d"):
        counted = client.get(f"{API_PREFIX}/pictures/count", params={"inbox": period})
        assert counted.status_code == 200, counted.text
        return counted.json()["count"]

    # Just imported and filed nowhere: every period holds all of them.
    assert inbox_ids() == ids
    assert inbox_ids("24h") == ids
    assert inbox_ids("all") == ids
    assert inbox_count() == len(ids)
    (row,) = client.get(f"{API_PREFIX}/import-folders").json()["folders"]
    assert "unseen_count" not in row
    assert row["last_imported_at"] is not None
    assert row["missing"] is False
    # The Inbox is both halves of "unassigned", whatever a filter asks for.
    assert inbox_ids(character_id="UNASSIGNED", unassigned_by="character") == ids
    # An unknown period is refused rather than read as no Inbox at all.
    refused = client.get(f"{API_PREFIX}/pictures", params={"inbox": "2w"})
    assert refused.status_code == 422, refused.text

    # Rating is not filing: the picture stays.
    rated = client.post(
        f"{API_PREFIX}/pictures/apply-scores",
        json={"scores": {str(ids[0]): 4}, "only_unscored": False},
    )
    assert rated.status_code == 200, rated.text
    assert ids[0] in inbox_ids()

    # Filing in a set takes it out of the Inbox, not out of the library.
    created = client.post(f"{API_PREFIX}/picture_sets", json={"name": "Inbox test"})
    assert created.status_code == 200, created.text
    set_id = created.json()["picture_set"]["id"]
    filed = client.post(f"{API_PREFIX}/picture_sets/{set_id}/members/{ids[0]}")
    assert filed.status_code == 200, filed.text
    left = inbox_ids()
    assert ids[0] not in left and left
    assert inbox_count() == len(left)
    everything = client.get(f"{API_PREFIX}/pictures", params={"fields": "grid"})
    assert sorted(row["id"] for row in everything.json()) == ids

    # Added three weeks ago: outside the default fortnight, inside 30 days.
    aged = left[0]

    def backdate(session):
        picture = session.get(Picture, aged)
        picture.imported_at = datetime.now(timezone.utc) - timedelta(days=21)
        session.add(picture)
        session.commit()

    server.vault.db.run_task(backdate)
    assert aged not in inbox_ids()
    assert aged in inbox_ids("30d")
    assert inbox_count("30d") == inbox_count() + 1

    # The stats sidebar reads the same Inbox.
    stats = client.get(f"{API_PREFIX}/pictures/stats", params={"inbox": "14d"})
    assert stats.status_code == 200, stats.text
    assert stats.json()["total"] == inbox_count()


def test_watch_folder_delete_after_import():
    """Test watch folder delete_after_import removes source files after import."""
    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = f"{temp_dir}/server-config.json"
        source_dir = os.path.abspath(
            os.path.join(os.path.dirname(__file__), "..", "pictures")
        )
        assert os.path.isdir(source_dir), "Pictures directory not found"
        image_files = [
            os.path.join(dirpath, f)
            for dirpath, _, filenames in os.walk(source_dir)
            for f in filenames
            if f.lower().endswith((".png", ".jpg", ".jpeg", ".webp"))
        ]
        assert image_files, "No images found in pictures directory"

        watch_dir = os.path.join(temp_dir, "watch")
        os.makedirs(watch_dir, exist_ok=True)
        # One file named as a manual workflow's run saves it (#1688).
        manual = "manual:" + "a" * 32
        for index, src_path in enumerate(image_files):
            rel = os.path.relpath(src_path, source_dir)
            if index == 0:
                stem, ext = os.path.splitext(rel)
                rel = f"{stem}__wf_{'a' * 32}_00001_{ext}"
            dst = os.path.join(watch_dir, rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(src_path, dst)

        with Server(server_config_path) as server:
            with TestClient(server.api) as client:
                response = client.post(
                    f"{API_PREFIX}/login",
                    json={"username": "testuser", "password": "testpassword"},
                )
                assert response.status_code == 200

                create_folder = client.post(
                    f"{API_PREFIX}/import-folders",
                    json={
                        "folder": watch_dir,
                        "delete_after_import": True,
                    },
                )
                assert create_folder.status_code == 200

                expected_count = len(image_files)
                start = time.monotonic()
                pictures = []
                while time.monotonic() - start < _IMPORT_WAIT_SECONDS:
                    pictures = server.vault.db.run_task(
                        lambda session: Picture.find(session)
                    )
                    remaining_files = [
                        os.path.join(dp, f)
                        for dp, _, fnames in os.walk(watch_dir)
                        for f in fnames
                        if f.lower().endswith((".png", ".jpg", ".jpeg", ".webp"))
                    ]
                    if len(pictures) >= expected_count and not remaining_files:
                        break
                    time.sleep(0.25)

                assert len(pictures) == expected_count, (
                    f"Expected {expected_count} pictures, got {len(pictures)}"
                )
                assert all(pic.import_source_folder == watch_dir for pic in pictures)
                assert sorted(pic.run_workflow_id or "" for pic in pictures) == (
                    [""] * (expected_count - 1) + [manual]
                )
                remaining_files = [
                    os.path.join(dp, f)
                    for dp, _, fnames in os.walk(watch_dir)
                    for f in fnames
                    if f.lower().endswith((".png", ".jpg", ".jpeg", ".webp"))
                ]
                assert not remaining_files, "Watch folder did not delete source files"


def test_watch_folder_imports_copied_files_with_old_mtime_after_initial_scan():
    """Copied files with preserved old mtime should still be imported.

    Regression test: after the first scan advances import_folder.last_checked,
    copying in files whose mtime is older than last_checked must still be
    discovered by the import finder.
    """
    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = f"{temp_dir}/server-config.json"
        source_dir = os.path.abspath(
            os.path.join(os.path.dirname(__file__), "..", "pictures")
        )
        assert os.path.isdir(source_dir), "Pictures directory not found"
        image_files = [
            os.path.join(dirpath, f)
            for dirpath, _, filenames in os.walk(source_dir)
            for f in filenames
            if f.lower().endswith((".png", ".jpg", ".jpeg", ".webp"))
        ]
        assert len(image_files) >= 2, "Need at least two images for this test"

        watch_dir = os.path.join(temp_dir, "watch")
        os.makedirs(watch_dir, exist_ok=True)

        first_src = image_files[0]
        second_src = image_files[1]
        first_dst = os.path.join(watch_dir, os.path.basename(first_src))
        second_dst = os.path.join(watch_dir, os.path.basename(second_src))

        shutil.copy2(first_src, first_dst)

        with Server(server_config_path) as server:
            with TestClient(server.api) as client:
                response = client.post(
                    f"{API_PREFIX}/login",
                    json={"username": "testuser", "password": "testpassword"},
                )
                assert response.status_code == 200

                create_folder = client.post(
                    f"{API_PREFIX}/import-folders",
                    json={
                        "folder": watch_dir,
                        "delete_after_import": False,
                    },
                )
                assert create_folder.status_code == 200

                # Wait for initial import to complete.
                start = time.monotonic()
                while time.monotonic() - start < _IMPORT_WAIT_SECONDS:
                    pictures = server.vault.db.run_task(
                        lambda session: Picture.find(session)
                    )
                    if len(pictures) >= 1:
                        break
                    time.sleep(0.25)

                initial_pictures = server.vault.db.run_task(
                    lambda session: Picture.find(session)
                )
                assert len(initial_pictures) == 1

                # Copy another file and force its mtime far in the past to
                # mimic file-manager copy behavior that preserves source mtime.
                shutil.copy2(second_src, second_dst)
                old_ts = time.time() - (7 * 24 * 60 * 60)
                os.utime(second_dst, (old_ts, old_ts))

                # The second file should still be discovered and imported.
                start = time.monotonic()
                while time.monotonic() - start < _IMPORT_WAIT_SECONDS:
                    pictures = server.vault.db.run_task(
                        lambda session: Picture.find(session)
                    )
                    if len(pictures) >= 2:
                        break
                    time.sleep(0.25)

                final_pictures = server.vault.db.run_task(
                    lambda session: Picture.find(session)
                )
                assert len(final_pictures) == 2, (
                    "Expected second copied file to be imported even with old mtime"
                )


def test_watch_folder_retries_after_transient_hash_failure(monkeypatch):
    """A transient hash failure must not drop a watched file permanently.

    Regression test (platform-independent): the finder marks a candidate as
    "seen" at discovery time. If hashing then fails once and the file carries a
    copy-preserved old mtime, the old code left it in the seen-set forever, so it
    could never become a candidate again. The fix has the task report the failed
    path back to the finder, which forgets it and re-discovers it on the next
    scan. We simulate the transient failure by making
    ``ImageUtils.calculate_hash_from_bytes`` raise once for the target file,
    then succeed, and assert the file is eventually imported.
    """
    from pixlstash.utils.image_processing.image_utils import ImageUtils

    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = f"{temp_dir}/server-config.json"
        source_dir = os.path.abspath(
            os.path.join(os.path.dirname(__file__), "..", "pictures")
        )
        assert os.path.isdir(source_dir), "Pictures directory not found"
        image_files = [
            os.path.join(dirpath, f)
            for dirpath, _, filenames in os.walk(source_dir)
            for f in filenames
            if f.lower().endswith((".png", ".jpg", ".jpeg", ".webp"))
        ]
        assert image_files, "No images found in pictures directory"

        watch_dir = os.path.join(temp_dir, "watch")
        os.makedirs(watch_dir, exist_ok=True)

        target_src = image_files[0]
        target_dst = os.path.join(watch_dir, os.path.basename(target_src))
        shutil.copy2(target_src, target_dst)
        # Preserve an old mtime, mimicking file-manager copies. This is what
        # makes the failure permanent without the fix: seen_ts <= last_checked,
        # so the only path back to candidacy is is_new_path being True again.
        old_ts = time.time() - (7 * 24 * 60 * 60)
        os.utime(target_dst, (old_ts, old_ts))

        target_bytes = Path(target_dst).read_bytes()
        real_calculate_hash = ImageUtils.calculate_hash_from_bytes
        failed_once = {"done": False}

        def flaky_calculate_hash(image_bytes, source_label=None):
            if not failed_once["done"] and image_bytes == target_bytes:
                failed_once["done"] = True
                raise PermissionError("[Errno 13] Permission denied (simulated)")
            return real_calculate_hash(image_bytes, source_label)

        monkeypatch.setattr(
            ImageUtils,
            "calculate_hash_from_bytes",
            staticmethod(flaky_calculate_hash),
        )

        with Server(server_config_path) as server:
            with TestClient(server.api) as client:
                response = client.post(
                    f"{API_PREFIX}/login",
                    json={"username": "testuser", "password": "testpassword"},
                )
                assert response.status_code == 200

                create_folder = client.post(
                    f"{API_PREFIX}/import-folders",
                    json={
                        "folder": watch_dir,
                        "delete_after_import": False,
                    },
                )
                assert create_folder.status_code == 200

                # The first hash attempt fails; the file must still be imported
                # on a later scan after the finder re-discovers it.
                start = time.monotonic()
                pictures = []
                while time.monotonic() - start < _IMPORT_WAIT_SECONDS:
                    pictures = server.vault.db.run_task(
                        lambda session: Picture.find(session)
                    )
                    if len(pictures) >= 1:
                        break
                    time.sleep(0.25)

                assert failed_once["done"], (
                    "Expected the simulated transient hash failure to fire"
                )
                assert len(pictures) == 1, (
                    "Expected the watched file to be imported after a transient "
                    "hash failure (retry on a later scan)"
                )


def test_watch_folder_waits_for_a_file_to_finish_being_written():
    """A file still being written must not be imported until it settles.

    Regression test: the finder scans every 50ms, so it can see a file that is
    still being copied into the watch folder. ``pixel_sha`` is a digest of the
    raw file bytes, so hashing a half-written file yields a hash that does not
    describe the finished file. The duplicate check therefore missed it and the
    settled file was imported a *second* time, leaving one truncated picture
    plus a duplicate. This reproduced as an intermittent CI failure in
    ``test_watch_folder_imports_copied_files_with_old_mtime_after_initial_scan``
    (3 pictures for 2 files).

    The file is left incomplete *before* the folder is registered, so the very
    first scan sees it unfinished, and a background thread keeps bumping its
    mtime until the test is ready to finish the copy. That churn is what makes
    this deterministic: the finder sees a stat signature that never repeats, so
    it cannot claim the file however often it scans. An earlier version left the
    file short but *static* and relied on writing the last bytes before the next
    scan, a race a contended runner loses (it failed on a Windows shard with 2
    pictures).

    The file is short by only its last few bytes, which keeps it decodable.
    That is precisely the case the duplicate check cannot catch, because a
    truncated file that fails to decode is not imported, and is offered again
    once the rest of it arrives and changes its stat signature.

    The finder's own quiet-window rule is pinned separately, without a server,
    by ``test_claim_if_settled_requires_a_wall_clock_quiet_window``.
    """
    from pixlstash.db_models.import_folder import ImportFolder
    from pixlstash.utils.image_processing.image_utils import ImageUtils
    from sqlmodel import select

    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = f"{temp_dir}/server-config.json"
        source_dir = os.path.abspath(
            os.path.join(os.path.dirname(__file__), "..", "pictures")
        )
        assert os.path.isdir(source_dir), "Pictures directory not found"
        image_files = [
            os.path.join(dirpath, f)
            for dirpath, _, filenames in os.walk(source_dir)
            for f in filenames
            if f.lower().endswith((".png", ".jpg", ".jpeg", ".webp"))
        ]
        assert image_files, "No images found in pictures directory"

        watch_dir = os.path.join(temp_dir, "watch")
        os.makedirs(watch_dir, exist_ok=True)

        src = image_files[0]
        dst = os.path.join(watch_dir, os.path.basename(src))

        with open(src, "rb") as source_handle:
            payload = source_handle.read()
        assert len(payload) > 4, "Need a non-trivial image for this test"

        # The copy is "in flight": everything but the last few bytes is on disk.
        with open(dst, "wb") as out:
            out.write(payload[:-4])
            out.flush()
            os.fsync(out.fileno())

        stop_touching = threading.Event()
        touch_errors: list[OSError] = []
        stamp_base = time.time() - (24 * 60 * 60)

        def keep_the_copy_in_flight():
            """Bump the file's mtime until the test finishes the copy.

            The finder claims a path only once its ``(size, mtime, ctime)``
            signature has held still, so a moving mtime stands in for a copy
            that is still dribbling bytes in. Each bump is a distinct integer
            timestamp, so this works regardless of the filesystem's timestamp
            granularity.
            """
            bump = 0
            while not stop_touching.is_set():
                bump += 1
                try:
                    os.utime(dst, (stamp_base + bump, stamp_base + bump))
                except OSError as exc:
                    touch_errors.append(exc)
                    return
                stop_touching.wait(0.05)

        toucher = threading.Thread(target=keep_the_copy_in_flight, daemon=True)
        toucher.start()
        try:
            with Server(server_config_path) as server:
                with TestClient(server.api) as client:
                    response = client.post(
                        f"{API_PREFIX}/login",
                        json={"username": "testuser", "password": "testpassword"},
                    )
                    assert response.status_code == 200

                    create_folder = client.post(
                        f"{API_PREFIX}/import-folders",
                        json={
                            "folder": watch_dir,
                            "delete_after_import": False,
                        },
                    )
                    assert create_folder.status_code == 200

                    # ``last_checked`` only advances once a scan has completed,
                    # so this proves the finder has already looked at the
                    # partial file.
                    def read_folder(session):
                        return session.exec(select(ImportFolder)).first()

                    scanned = False
                    start = time.monotonic()
                    while time.monotonic() - start < _IMPORT_WAIT_SECONDS:
                        folder_row = server.vault.db.run_task(read_folder)
                        if (
                            folder_row is not None
                            and (folder_row.last_checked or 0) > 0
                        ):
                            scanned = True
                            break
                        time.sleep(0.1)
                    assert scanned, "Finder never completed a scan of the partial file"
                    assert not touch_errors, (
                        f"Could not keep the copy in flight: {touch_errors[0]!r}"
                    )

                    # Finish the copy, then mimic a file manager restoring the
                    # source mtime (which bumps ctime and re-exposes the file to
                    # the finder).
                    stop_touching.set()
                    toucher.join(timeout=10)
                    assert not toucher.is_alive(), "Touch thread failed to stop"
                    with open(dst, "ab") as out:
                        out.write(payload[-4:])
                        out.flush()
                        os.fsync(out.fileno())
                    old_ts = time.time() - (7 * 24 * 60 * 60)
                    os.utime(dst, (old_ts, old_ts))

                    start = time.monotonic()
                    pictures = []
                    while time.monotonic() - start < _IMPORT_WAIT_SECONDS:
                        pictures = server.vault.db.run_task(
                            lambda session: Picture.find(session)
                        )
                        if len(pictures) >= 1:
                            break
                        time.sleep(0.25)

                    # Give a second, erroneous import a chance to land before
                    # asserting there is only one picture.
                    time.sleep(3.0)
                    pictures = server.vault.db.run_task(
                        lambda session: Picture.find(session)
                    )

                    assert len(pictures) == 1, (
                        "Expected exactly one picture for one watched file; a "
                        "half-written import would add a duplicate (got "
                        f"{len(pictures)})"
                    )
                    settled_sha = ImageUtils.calculate_hash_from_file_path(dst)
                    assert pictures[0].pixel_sha == settled_sha, (
                        "Imported picture must carry the hash of the settled "
                        "file, not of the bytes written so far"
                    )
                    assert pictures[0].size_bytes == os.path.getsize(dst), (
                        "Imported picture must record the settled file size"
                    )
        finally:
            stop_touching.set()
            toucher.join(timeout=10)


def test_claim_if_settled_requires_a_wall_clock_quiet_window():
    """A signature that merely repeats across two scans is not settled yet.

    The planner polls as often as ``WorkPlanner.MIN_INTERVAL_S`` (50ms), so
    "unchanged since the previous scan" can mean "unchanged for 50ms", which a
    copy that pauses mid-write clears easily. The file is then hashed
    half-written, and imported a *second* time once it really finishes, because
    the settled bytes hash differently and the duplicate check misses them. The
    claim therefore has to be gated on wall-clock quiet, not on scan count.
    """
    from pixlstash.tasks.missing_watch_folder_import_finder import (
        MissingWatchFolderImportFinder,
    )

    finder = MissingWatchFolderImportFinder(database=None)
    settle = MissingWatchFolderImportFinder.SETTLE_SECONDS
    path = os.path.normcase(os.path.abspath("watch/in-flight.png"))
    partial = (1024, 100.0, 100.0)
    complete = (2048, 101.0, 100.0)

    # First sighting never claims, and neither does a fast follow-up scan.
    assert finder._claim_if_settled(path, partial, 0.0) is False
    assert finder._claim_if_settled(path, partial, 0.05) is False
    assert finder._claim_if_settled(path, partial, settle - 0.01) is False

    # The write resumes: the quiet window restarts from this observation.
    assert finder._claim_if_settled(path, complete, settle) is False
    assert finder._claim_if_settled(path, complete, 2 * settle - 0.01) is False

    # Quiet for the full window: now it is safe to hand over.
    assert finder._claim_if_settled(path, complete, 2 * settle) is True

    # Claimed once. Later scans of the same bytes must not offer it again.
    assert finder._claim_if_settled(path, complete, 2 * settle + 60.0) is False


def test_watch_folder_listing_refuses_rather_than_reporting_none():
    """#1177 item 59's import-folder sibling, from the review of #1201.

    `get_import_folder_paths` used to answer a failed read with `[]`, which is
    exactly what "no watch folders are configured" looks like. In the export
    route that turned a destination check off silently; here it is a plainer
    lie - the owner is told they watch nothing, which is how someone re-adds a
    folder they already have or concludes their folders were lost. It now
    raises, and this route turns that into a 503 rather than an unhandled 500.
    """
    from unittest import mock

    from pixlstash.utils.path_utils import LibraryRootsUnavailable

    with tempfile.TemporaryDirectory() as temp_dir:
        with Server(f"{temp_dir}/server-config.json") as server:
            with TestClient(server.api) as client:
                response = client.post(
                    f"{API_PREFIX}/login",
                    json={"username": "testuser", "password": "testpassword"},
                )
                assert response.status_code == 200, response.text

                # The positive control first, so a 503 below cannot be the
                # route being broken outright: a readable table still lists.
                ok = client.get(f"{API_PREFIX}/server-config/watch-folders")
                assert ok.status_code == 200, ok.text
                assert isinstance(ok.json()["watch_folders"], list)

                def _explode(_vault):
                    raise LibraryRootsUnavailable("test-induced read failure")

                with mock.patch(
                    "pixlstash.routes.config.config_service.get_import_folder_paths",
                    _explode,
                ):
                    refused = client.get(f"{API_PREFIX}/server-config/watch-folders")
                assert refused.status_code == 503, refused.text
                assert "watched folders" in refused.json()["detail"]

                # And it recovers: the refusal is about this read, not a latch.
                again = client.get(f"{API_PREFIX}/server-config/watch-folders")
                assert again.status_code == 200, again.text


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no named pipes on Windows")
def test_a_named_pipe_in_a_watch_folder_is_not_opened(tmp_path):
    """The finder hands over any name it can stat, and opening a named pipe to
    read waits for a writer, which would hold the import task for good."""
    pipe = str(tmp_path / "pipe.png")
    with named_pipe(pipe) as freed:
        task = WatchFolderImportTask(
            None,
            [{"file_path": pipe, "resolved_folder": str(tmp_path)}],
            total_candidates=1,
        )
        result = task.run()

    assert freed == [], "the import opened the named pipe"
    assert result["imported_picture_ids"] == []


def _import_watch_folder(tmp_path, monkeypatch, watch):
    """Scan *watch* twice, import what it offers and return the pictures."""
    rows = [ImportFolder(id=1, folder=str(watch), label="watch")]
    with Server(str(tmp_path / "server-config.json")) as server:
        _read_captions(server)
        finder = missing_watch_folder_import_finder.MissingWatchFolderImportFinder(
            server.vault.db
        )
        monkeypatch.setattr(finder, "SETTLE_SECONDS", 0)
        finder._find_task_from_db(rows)
        finder._find_task_from_db(rows).run()
        return server.vault.db.run_task(lambda session: Picture.find(session))


def test_files_a_stopped_import_did_not_reach_are_offered_again(tmp_path, monkeypatch):
    """A restore stops a running import and restarts the same planner, so the
    finder that handed the batch out lives on. Wrong if the file the import
    stopped before is not offered by a later scan, or the one it imported is."""
    watch = tmp_path / "watch"
    watch.mkdir()
    for name, colour in (("first.png", (200, 0, 0)), ("second.png", (0, 200, 0))):
        Image.new("RGB", (8, 8), color=colour).save(watch / name)
    rows = [ImportFolder(id=1, folder=str(watch), label="watch")]

    with Server(str(tmp_path / "server-config.json")) as server:
        finder = missing_watch_folder_import_finder.MissingWatchFolderImportFinder(
            server.vault.db
        )
        monkeypatch.setattr(finder, "SETTLE_SECONDS", 0)
        finder._find_task_from_db(rows)
        task = finder._find_task_from_db(rows)
        real_calculate_hash = ImageUtils.calculate_hash_from_bytes

        def hash_then_stop(image_bytes, source_label=None):
            task.on_cancel()
            return real_calculate_hash(image_bytes, source_label)

        # The stop lands while the first file is read, so it is imported.
        monkeypatch.setattr(
            ImageUtils, "calculate_hash_from_bytes", staticmethod(hash_then_stop)
        )
        task.run()
        unreached = task.candidate_paths[1:]

        finder._find_task_from_db(rows)
        retry = finder._find_task_from_db(rows)
        assert retry is not None
        assert retry.candidate_paths == unreached
        retry.run()
        pictures = server.vault.db.run_task(lambda session: Picture.find(session))

    assert sorted(pic.original_file_name for pic in pictures) == [
        "first.png",
        "second.png",
    ]


def test_files_of_an_import_cancelled_while_queued_are_offered_again(
    tmp_path, monkeypatch
):
    """A full restore drains the queue and restarts the same planner, so the
    finder that handed the batch out lives on. Wrong if the files of an import
    that never ran are not offered by a later scan."""
    watch = tmp_path / "watch"
    watch.mkdir()
    Image.new("RGB", (8, 8), color=(200, 0, 0)).save(watch / "first.png")
    rows = [ImportFolder(id=1, folder=str(watch), label="watch")]

    with Server(str(tmp_path / "server-config.json")) as server:
        finder = missing_watch_folder_import_finder.MissingWatchFolderImportFinder(
            server.vault.db
        )
        monkeypatch.setattr(finder, "SETTLE_SECONDS", 0)
        monkeypatch.setattr(
            finder, "find_task", lambda: finder._find_task_from_db(rows)
        )
        finder.find_task()
        # No workers are started, so the task can only leave through the drain.
        runner = TaskRunner(name="watch-cancel-test", num_workers=1)
        planner = WorkPlanner(task_runner=runner, task_finders=[finder])
        runner.add_task_complete_callback(planner.on_task_complete)
        try:
            assert planner._run_finders_once() is True
            assert runner.cancel_pending_tasks() == 1
        finally:
            runner.stop()

        finder.find_task()
        retry = finder.find_task()
        assert retry is not None, "the cancelled import's file was not offered"
        retry.run()
        pictures = server.vault.db.run_task(lambda session: Picture.find(session))

    assert [pic.original_file_name for pic in pictures] == ["first.png"]


def test_an_import_whose_save_fails_leaves_no_copy_and_is_offered_again(
    tmp_path, monkeypatch
):
    """The import writes each new file into the library before it saves the
    rows. Wrong if a failed save leaves those copies behind, where each retry
    while the failure lasts would add another, if a later scan does not offer
    the files again, or if a failure after the save removes saved files."""
    watch = tmp_path / "watch"
    watch.mkdir()
    Image.new("RGB", (8, 8), color=(200, 0, 0)).save(watch / "first.png")
    rows = [ImportFolder(id=1, folder=str(watch), label="watch")]

    with Server(str(tmp_path / "server-config.json")) as server:
        db = server.vault.db
        finder = missing_watch_folder_import_finder.MissingWatchFolderImportFinder(db)
        monkeypatch.setattr(finder, "SETTLE_SECONDS", 0)
        finder._find_task_from_db(rows)
        task = finder._find_task_from_db(rows)
        written = []
        real_create = ImageUtils.create_picture_from_bytes
        real_run_task = db.run_task

        def create_and_note(*args, **kwargs):
            picture = real_create(*args, **kwargs)
            written.append(picture.file_path)
            return picture

        def the_save_fails(fn, *args, **kwargs):
            if fn.__name__ == "insert_pictures":
                raise sqlite3.OperationalError("test-induced disk I/O error")
            return real_run_task(fn, *args, **kwargs)

        with monkeypatch.context() as patched:
            patched.setattr(
                ImageUtils, "create_picture_from_bytes", staticmethod(create_and_note)
            )
            patched.setattr(db, "run_task", the_save_fails)
            with pytest.raises(sqlite3.OperationalError) as failed:
                task.run()
        # What the task runner hands the finder for a task that raised.
        finder.on_task_complete(task, failed.value)

        assert written, "the import never wrote a library copy"
        for file_path in written:
            copy = ImageUtils.resolve_picture_path(db.image_root, file_path)
            assert not os.path.exists(copy), "a copy with no row was left"
            thumbnail = ImageUtils.get_thumbnail_path(db.image_root, file_path)
            assert not os.path.exists(thumbnail), "its thumbnail was left"

        finder._find_task_from_db(rows)
        retry = finder._find_task_from_db(rows)
        assert retry is not None, "the failed import's file was not offered"
        assert retry.candidate_paths == task.candidate_paths

        def a_step_after_the_save_fails(fn, *args, **kwargs):
            if fn.__name__ == "update_last_checked":
                raise sqlite3.OperationalError("test-induced disk I/O error")
            return real_run_task(fn, *args, **kwargs)

        with monkeypatch.context() as patched:
            patched.setattr(db, "run_task", a_step_after_the_save_fails)
            with pytest.raises(sqlite3.OperationalError):
                retry.run()
        pictures = db.run_task(lambda session: Picture.find(session))
        assert [pic.original_file_name for pic in pictures] == ["first.png"]
        saved = ImageUtils.resolve_picture_path(db.image_root, pictures[0].file_path)
        assert os.path.exists(saved), "the saved picture's file was removed"


def test_a_copy_the_library_scan_indexed_before_the_save_is_one_picture(
    tmp_path, monkeypatch
):
    """A batch slower than the library scan's settle window can have a copy
    indexed by that scan before the batch saves. Wrong if the save adds a
    second picture for the same file."""
    watch = tmp_path / "watch"
    watch.mkdir()
    Image.new("RGB", (8, 8), color=(200, 0, 0)).save(watch / "first.png")
    rows = [ImportFolder(id=1, folder=str(watch), label="watch")]

    with Server(str(tmp_path / "server-config.json")) as server:
        db = server.vault.db
        finder = missing_watch_folder_import_finder.MissingWatchFolderImportFinder(db)
        monkeypatch.setattr(finder, "SETTLE_SECONDS", 0)
        finder._find_task_from_db(rows)
        task = finder._find_task_from_db(rows)
        real_run_task = db.run_task
        indexed = []

        def the_scan_indexes_a_copy_first(fn, *args, **kwargs):
            if fn.__name__ == "insert_pictures":
                copy = args[0][0]

                # The row the library scan writes for a settled file in the root.
                def index_as_the_scan_does(session):
                    session.add(
                        Picture(
                            file_path=copy.file_path,
                            pixel_sha=copy.pixel_sha,
                            format=copy.format,
                            width=copy.width,
                            height=copy.height,
                            size_bytes=copy.size_bytes,
                            original_file_name=os.path.basename(copy.file_path),
                            imported_at=datetime.now(timezone.utc),
                        )
                    )
                    session.commit()

                real_run_task(index_as_the_scan_does)
                indexed.append(copy.file_path)
            return real_run_task(fn, *args, **kwargs)

        with monkeypatch.context() as patched:
            patched.setattr(db, "run_task", the_scan_indexes_a_copy_first)
            task.run()
        pictures = db.run_task(lambda session: Picture.find(session))

    assert indexed, "the import never reached its save"
    assert [pic.file_path for pic in pictures] == indexed


@pytest.mark.parametrize("scan_row", ["plain", "locked", "described"])
def test_a_copy_the_library_scan_indexed_first_keeps_what_the_import_read(
    tmp_path, monkeypatch, scan_row
):
    """The scan cannot read the watched file's name, sidecars, source folder or
    workflow id from the library copy. Wrong if the picture that keeps the
    scan's row does not get them from the import (its name, date, captions,
    description and sidecars only when no locked set freezes them), if a
    description written on that row before the save is replaced, if it loses
    the thumbnail and crop the scan measured, or if a picture saved fresh
    beside it does not keep its own values."""
    watch = tmp_path / "watch"
    watch.mkdir()
    workflow_hex = "0123456789abcdef" * 2
    name = f"first__wf_{workflow_hex}.png"
    stem = os.path.splitext(name)[0]
    Image.new("RGB", (8, 8), color=(200, 0, 0)).save(watch / name)
    (watch / f"{stem}_tags.txt").write_text("hat, sky")
    (watch / f"{stem}_description.txt").write_text("A calm lake at dawn.")
    Image.new("RGB", (8, 8), color=(0, 0, 200)).save(watch / "second.png")
    rows = [ImportFolder(id=1, folder=str(watch), label="watch")]
    scan_measured = {
        "thumbnail_width": 111,
        "thumbnail_height": 222,
        "square_crop_x": 1,
        "square_crop_y": 2,
        "square_crop_side": 3,
    }

    with Server(str(tmp_path / "server-config.json")) as server:
        db = server.vault.db
        set_caption_sync(db, sync_tags=True, sync_descriptions=True)
        finder = missing_watch_folder_import_finder.MissingWatchFolderImportFinder(db)
        monkeypatch.setattr(finder, "SETTLE_SECONDS", 0)
        finder._find_task_from_db(rows)
        task = finder._find_task_from_db(rows)
        real_run_task = db.run_task
        indexed = []
        import_dates = []
        scan_date = datetime(2020, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        fresh_measured = {}

        def the_scan_indexes_the_first_copy(fn, *args, **kwargs):
            if fn.__name__ == "insert_pictures":
                copies = {pic.original_file_name: pic for pic in args[0]}
                copy = copies[name]
                fresh_measured.update(
                    {c: getattr(copies["second.png"], c) for c in scan_measured}
                )

                # The row the library scan writes for a settled file in the root.
                def index_as_the_scan_does(session):
                    row = Picture(
                        file_path=copy.file_path,
                        pixel_sha=copy.pixel_sha,
                        format=copy.format,
                        width=copy.width,
                        height=copy.height,
                        size_bytes=copy.size_bytes,
                        original_file_name=os.path.basename(copy.file_path),
                        created_at=scan_date,
                        imported_at=datetime.now(timezone.utc),
                        **scan_measured,
                    )
                    session.add(row)
                    session.flush()
                    session.add(Tag(picture_id=row.id, tag=TAG_PENDING_SENTINEL))
                    if scan_row == "described":
                        # Typed on the scan's row while the import was running.
                        row.description = "Typed by the owner."
                    if scan_row == "locked":
                        picture_set = PictureSet(name="frozen", locked=True)
                        session.add(picture_set)
                        session.flush()
                        session.add(
                            PictureSetMember(set_id=picture_set.id, picture_id=row.id)
                        )
                    session.commit()

                real_run_task(index_as_the_scan_does)
                indexed.append(copy.file_path)
                import_dates.append(copy.created_at)
            return real_run_task(fn, *args, **kwargs)

        with monkeypatch.context() as patched:
            patched.setattr(db, "run_task", the_scan_indexes_the_first_copy)
            task.run()

        def read(session):
            return {
                pic.file_path: {
                    **{c: getattr(pic, c) for c in scan_measured},
                    "original_file_name": pic.original_file_name,
                    "created_at": pic.created_at,
                    "description": pic.description,
                    "tags_file": pic.tags_file and os.path.basename(pic.tags_file),
                    "description_file": pic.description_file
                    and os.path.basename(pic.description_file),
                    "import_source_folder": pic.import_source_folder,
                    "run_workflow_id": pic.run_workflow_id,
                    "tags": set(
                        session.exec(select(Tag.tag).where(Tag.picture_id == pic.id))
                    ),
                }
                for pic in Picture.find(session)
            }

        stored = db.run_task(read)

    assert indexed, "the import never reached its save"
    adopted = stored.pop(indexed[0])
    [fresh] = stored.values()
    from_the_file = {"original_file_name": name, "created_at": import_dates[0]}
    if scan_row == "locked":
        from_the_file = {
            "original_file_name": os.path.basename(indexed[0]),
            "created_at": scan_date,
        }
        labels = {
            "tags": {TAG_PENDING_SENTINEL},
            "description": None,
            "tags_file": None,
            "description_file": None,
        }
    elif scan_row == "described":
        labels = {
            "tags": {"hat", "sky"},
            "description": "Typed by the owner.",
            "tags_file": f"{stem}_tags.txt",
            "description_file": None,
        }
    else:
        labels = {
            "tags": {"hat", "sky"},
            "description": "A calm lake at dawn.",
            "tags_file": f"{stem}_tags.txt",
            "description_file": f"{stem}_description.txt",
        }
    assert adopted == {
        **labels,
        **from_the_file,
        "import_source_folder": str(watch),
        "run_workflow_id": f"manual:{workflow_hex}",
        **scan_measured,
    }
    assert fresh["tags"] == {TAG_PENDING_SENTINEL}
    assert fresh["original_file_name"] == "second.png"
    assert fresh["import_source_folder"] == str(watch)
    assert {c: fresh[c] for c in scan_measured} == fresh_measured


def test_a_flaw_tag_the_import_adds_clears_the_scanned_rows_smart_score(
    tmp_path, monkeypatch
):
    """The picture the library scan indexed first can be scored before the
    import saves. Wrong if a flaw tag the import adds from the caption file
    leaves that picture's stored smart score in place."""
    watch = tmp_path / "watch"
    watch.mkdir()
    Image.new("RGB", (8, 8), color=(200, 0, 0)).save(watch / "first.png")
    (watch / "first_tags.txt").write_text("watermark, sky")
    rows = [ImportFolder(id=1, folder=str(watch), label="watch")]

    with Server(str(tmp_path / "server-config.json")) as server:
        db = server.vault.db
        set_caption_sync(db, sync_tags=True)
        finder = missing_watch_folder_import_finder.MissingWatchFolderImportFinder(db)
        monkeypatch.setattr(finder, "SETTLE_SECONDS", 0)
        finder._find_task_from_db(rows)
        task = finder._find_task_from_db(rows)
        real_run_task = db.run_task
        indexed = []

        def the_scan_indexes_and_scores_a_copy_first(fn, *args, **kwargs):
            if fn.__name__ == "insert_pictures":
                copy = args[0][0]

                # The scan's row, already scored, with the tagger's prediction.
                def index_and_score_as_the_scan_does(session):
                    row = Picture(
                        file_path=copy.file_path,
                        pixel_sha=copy.pixel_sha,
                        format=copy.format,
                        width=copy.width,
                        height=copy.height,
                        size_bytes=copy.size_bytes,
                        original_file_name=os.path.basename(copy.file_path),
                        imported_at=datetime.now(timezone.utc),
                        smart_score=0.5,
                    )
                    session.add(row)
                    session.flush()
                    session.add(
                        TagPrediction(
                            picture_id=row.id,
                            tag="watermark",
                            confidence=0.9,
                            model_version="test-v1",
                            status="PENDING",
                            predicted_at=datetime.now(timezone.utc),
                        )
                    )
                    session.commit()

                real_run_task(index_and_score_as_the_scan_does)
                indexed.append(copy.file_path)
            return real_run_task(fn, *args, **kwargs)

        with monkeypatch.context() as patched:
            patched.setattr(db, "run_task", the_scan_indexes_and_scores_a_copy_first)
            task.run()

        def read(session):
            [pic] = Picture.find(session)
            tags = set(session.exec(select(Tag.tag).where(Tag.picture_id == pic.id)))
            return pic.smart_score, tags

        smart_score, tags = db.run_task(read)

    assert indexed, "the import never reached its save"
    assert tags == {"watermark", "sky"}
    assert smart_score is None


def test_a_failed_import_keeps_a_copy_the_library_scan_indexed(tmp_path, monkeypatch):
    """A batch slower than the library scan's settle window can have its first
    copies indexed by that scan before the save fails. Wrong if the cleanup
    removes the file or thumbnail under the scan's picture, or if the retry
    adds a second picture for the same file."""
    watch = tmp_path / "watch"
    watch.mkdir()
    Image.new("RGB", (8, 8), color=(200, 0, 0)).save(watch / "first.png")
    rows = [ImportFolder(id=1, folder=str(watch), label="watch")]

    with Server(str(tmp_path / "server-config.json")) as server:
        db = server.vault.db
        finder = missing_watch_folder_import_finder.MissingWatchFolderImportFinder(db)
        monkeypatch.setattr(finder, "SETTLE_SECONDS", 0)
        finder._find_task_from_db(rows)
        task = finder._find_task_from_db(rows)
        real_run_task = db.run_task
        indexed = []

        def the_scan_indexes_a_copy_then_the_save_fails(fn, *args, **kwargs):
            if fn.__name__ != "insert_pictures":
                return real_run_task(fn, *args, **kwargs)
            copy = args[0][0]

            # The row the library scan writes for a settled file in the root.
            def index_as_the_scan_does(session):
                session.add(
                    Picture(
                        file_path=copy.file_path,
                        pixel_sha=copy.pixel_sha,
                        format=copy.format,
                        width=copy.width,
                        height=copy.height,
                        size_bytes=copy.size_bytes,
                        original_file_name=os.path.basename(copy.file_path),
                        imported_at=datetime.now(timezone.utc),
                    )
                )
                session.commit()

            real_run_task(index_as_the_scan_does)
            indexed.append(copy.file_path)
            raise sqlite3.OperationalError("test-induced disk I/O error")

        with monkeypatch.context() as patched:
            patched.setattr(db, "run_task", the_scan_indexes_a_copy_then_the_save_fails)
            with pytest.raises(sqlite3.OperationalError) as failed:
                task.run()
        finder.on_task_complete(task, failed.value)

        assert indexed, "the import never reached its save"
        copy = ImageUtils.resolve_picture_path(db.image_root, indexed[0])
        assert os.path.exists(copy), "the file under the scan's picture was removed"
        thumbnail = ImageUtils.get_thumbnail_path(db.image_root, indexed[0])
        assert os.path.exists(thumbnail), "the scan's picture lost its thumbnail"

        finder._find_task_from_db(rows)
        retry = finder._find_task_from_db(rows)
        assert retry is not None, "the failed import's file was not offered"
        retry.run()
        pictures = db.run_task(lambda session: Picture.find(session))

    assert [pic.file_path for pic in pictures] == indexed


def test_a_file_whose_import_fails_after_its_copy_is_written_leaves_no_copy(
    tmp_path, monkeypatch
):
    """The import writes a file's library copy, then reads its sidecars before
    it lists the copy for saving. Wrong if a failure in between leaves the copy
    or its thumbnail behind, where each retry would add another."""
    watch = tmp_path / "watch"
    watch.mkdir()
    Image.new("RGB", (8, 8), color=(200, 0, 0)).save(watch / "first.png")
    rows = [ImportFolder(id=1, folder=str(watch), label="watch")]

    with Server(str(tmp_path / "server-config.json")) as server:
        db = server.vault.db
        finder = missing_watch_folder_import_finder.MissingWatchFolderImportFinder(db)
        monkeypatch.setattr(finder, "SETTLE_SECONDS", 0)
        finder._find_task_from_db(rows)
        task = finder._find_task_from_db(rows)
        written = []
        real_create = ImageUtils.create_picture_from_bytes

        def create_and_note(*args, **kwargs):
            picture = real_create(*args, **kwargs)
            written.append(picture.file_path)
            return picture

        def the_sidecar_read_fails(*args, **kwargs):
            raise OSError("test-induced sidecar read error")

        monkeypatch.setattr(
            ImageUtils, "create_picture_from_bytes", staticmethod(create_and_note)
        )
        monkeypatch.setattr(
            watch_folder_import_task, "attach_sidecars", the_sidecar_read_fails
        )
        task.run()

        assert written, "the import never wrote a library copy"
        copy = ImageUtils.resolve_picture_path(db.image_root, written[0])
        assert not os.path.exists(copy), "a copy with no row was left"
        thumbnail = ImageUtils.get_thumbnail_path(db.image_root, written[0])
        assert not os.path.exists(thumbnail), "its thumbnail was left"


def test_a_watched_file_that_is_not_a_picture_waits_until_it_changes(
    tmp_path, monkeypatch
):
    """Reading a file that is not a picture again gives the same answer, and
    each try reads, hashes and copies the whole file. Wrong if a later scan
    offers it again while it is unchanged, or does not once it changes."""
    watch = tmp_path / "watch"
    watch.mkdir()
    broken = watch / "broken.png"
    broken.write_bytes(b"not a picture")
    rows = [ImportFolder(id=1, folder=str(watch), label="watch")]

    with Server(str(tmp_path / "server-config.json")) as server:
        finder = missing_watch_folder_import_finder.MissingWatchFolderImportFinder(
            server.vault.db
        )
        monkeypatch.setattr(finder, "SETTLE_SECONDS", 0)
        finder._find_task_from_db(rows)
        finder._find_task_from_db(rows).run()

        finder._find_task_from_db(rows)
        assert finder._find_task_from_db(rows) is None, "the file was offered again"

        Image.new("RGB", (8, 8), color=(200, 0, 0)).save(broken)
        finder._find_task_from_db(rows)
        changed = finder._find_task_from_db(rows)
        assert changed is not None, "the file was not offered once it changed"


def test_a_link_in_a_watch_folder_to_a_file_inside_it_is_imported(
    tmp_path, monkeypatch
):
    """A link is refused for where it leads, not for being a link. Wrong if a
    picture the scan reaches only through a link to a file inside the folder,
    or the sidecar linked beside it, is not imported."""
    watch = tmp_path / "watch"
    store = watch / "store"
    store.mkdir(parents=True)
    # Not a picture extension, so the scan finds it only through the link.
    Image.new("RGB", (8, 8), color=(0, 200, 0)).save(store / "kept.bin", "PNG")
    (store / "notes.md").write_text("A calm lake at dawn.")
    try:
        (watch / "linked.png").symlink_to(store / "kept.bin")
        (watch / "linked.txt").symlink_to(store / "notes.md")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available here")

    pictures = _import_watch_folder(tmp_path, monkeypatch, watch)

    imported = {(pic.original_file_name, pic.description) for pic in pictures}
    assert imported == {("linked.png", "A calm lake at dawn.")}


def test_two_copies_of_a_new_file_in_one_pass_add_one_picture(
    tmp_path, monkeypatch, caplog
):
    """A pass saves its new pictures after its last file, so the library has
    none of them while it runs. Wrong if a copy of a file the same pass already
    took is added as a second picture, or is left in the folder unexplained."""
    watch = tmp_path / "watch"
    watch.mkdir()
    Image.new("RGB", (8, 8), color=(0, 0, 200)).save(watch / "first.png")
    shutil.copy2(watch / "first.png", watch / "second.png")

    with caplog.at_level(logging.INFO, logger=WatchFolderImportTask.__module__):
        pictures = _import_watch_folder(tmp_path, monkeypatch, watch)

    assert len(pictures) == 1
    skipped = ({"first.png", "second.png"} - {pictures[0].original_file_name}).pop()
    said = [
        r
        for r in caplog.records
        if r.levelno >= logging.INFO and skipped in r.getMessage()
    ]
    assert len(said) == 1, "the copy left behind is named once"
    assert pictures[0].original_file_name in said[0].getMessage()


def test_a_watched_copy_of_a_picture_in_the_library_is_named_when_skipped(
    tmp_path, monkeypatch, caplog
):
    """With delete-after-import on, a copy of a picture the library already has
    stays in the folder. Wrong if nothing above debug says which file was
    skipped and why."""
    watch = tmp_path / "watch"
    watch.mkdir()
    Image.new("RGB", (8, 8), color=(0, 0, 200)).save(watch / "first.png")
    _import_watch_folder(tmp_path, monkeypatch, watch)
    (watch / "first.png").rename(watch / "again.png")

    with caplog.at_level(logging.INFO, logger=WatchFolderImportTask.__module__):
        pictures = _import_watch_folder(tmp_path, monkeypatch, watch)

    assert [pic.original_file_name for pic in pictures] == ["first.png"]
    said = [
        r
        for r in caplog.records
        if r.levelno >= logging.INFO and "again.png" in r.getMessage()
    ]
    assert len(said) == 1
    assert f"picture {pictures[0].id}" in said[0].getMessage()


def _scan_with_a_new_finder(server, monkeypatch, rows):
    """Scan *rows* with a finder that has seen nothing, as after a restart, and
    run the import it hands out."""
    finder = missing_watch_folder_import_finder.MissingWatchFolderImportFinder(
        server.vault.db
    )
    monkeypatch.setattr(finder, "SETTLE_SECONDS", 0)
    finder._find_task_from_db(rows)
    task = finder._find_task_from_db(rows)
    assert task is not None, "the new finder offered no file"
    task.run()


def _bin(session, picture_ids):
    for picture_id in picture_ids:
        picture = session.get(Picture, picture_id)
        picture.deleted = True
        picture.deleted_at = datetime.now(timezone.utc)
    session.commit()


def test_a_watched_file_deleted_forever_is_not_imported_after_a_restart(
    tmp_path, monkeypatch, caplog
):
    """With delete-after-import off the file stays in the folder, and the
    finder forgets what it handed over when the server stops. Wrong if the next
    server imports a file whose picture was deleted forever; or refuses a file
    the library never had, or one whose deleted picture had no content hash to
    record; or refuses that content in a folder that deletes after import,
    where a file is one put in on purpose."""
    watch = tmp_path / "watch"
    watch.mkdir()
    drop = tmp_path / "drop"
    drop.mkdir()
    Image.new("RGB", (8, 8), color=(200, 0, 0)).save(watch / "deleted.png")
    Image.new("RGB", (8, 8), color=(0, 200, 0)).save(watch / "unhashed.png")
    rows = [ImportFolder(id=1, folder=str(watch), label="watch")]

    with Server(str(tmp_path / "server-config.json")) as server:
        _scan_with_a_new_finder(server, monkeypatch, rows)

        def bin_all(session):
            pictures = session.exec(select(Picture)).all()
            for picture in pictures:
                if picture.original_file_name == "unhashed.png":
                    picture.pixel_sha = None
            ids = [picture.id for picture in pictures]
            _bin(session, ids)
            return ids

        ids = server.vault.db.run_task(bin_all)
        outcome = purge_scrapheap_pictures(server.vault, ids, include_protected=False)
        assert outcome.deleted_count == 2
        Image.new("RGB", (8, 8), color=(0, 0, 200)).save(watch / "new.png")
        shutil.copyfile(watch / "deleted.png", drop / "again.png")
        rows.append(
            ImportFolder(id=2, folder=str(drop), label="drop", delete_after_import=True)
        )

        with caplog.at_level(logging.INFO, logger=WatchFolderImportTask.__module__):
            _scan_with_a_new_finder(server, monkeypatch, rows)
        pictures = server.vault.db.run_task(lambda session: Picture.find(session))

    assert sorted(pic.original_file_name for pic in pictures) == [
        "again.png",
        "new.png",
        "unhashed.png",
    ]
    assert not (drop / "again.png").exists()
    said = [r.getMessage() for r in caplog.records if "deleted.png" in r.getMessage()]
    assert len(said) == 1
    assert "sampled hash matches a picture removed from the library" in said[0]
    assert "dropped when its file went missing" in said[0]


def test_a_watched_file_whose_picture_is_in_the_scrapheap_is_not_imported_again(
    tmp_path, monkeypatch
):
    """A picture in the Scrapheap still has its row. Wrong if a new finder
    imports its file in the watch folder as a second picture."""
    watch = tmp_path / "watch"
    watch.mkdir()
    Image.new("RGB", (8, 8), color=(200, 0, 0)).save(watch / "binned.png")
    rows = [ImportFolder(id=1, folder=str(watch), label="watch")]

    with Server(str(tmp_path / "server-config.json")) as server:
        _scan_with_a_new_finder(server, monkeypatch, rows)
        [binned] = server.vault.db.run_task(lambda session: Picture.find(session))
        server.vault.db.run_task(_bin, [binned.id])

        _scan_with_a_new_finder(server, monkeypatch, rows)
        pictures = server.vault.db.run_task(
            lambda session: Picture.find(session, include_deleted=True)
        )

    assert [(pic.id, pic.deleted) for pic in pictures] == [(binned.id, True)]


def test_two_new_files_that_share_a_sampled_hash_add_two_pictures(
    tmp_path, monkeypatch
):
    """The sampled hash reads eight chunks of a file over 128 KiB. Wrong if a
    new file that differs from another of the same pass only between those
    chunks is skipped as its copy."""
    watch = tmp_path / "watch"
    watch.mkdir()
    Image.new("RGB", (8, 8), color=(0, 0, 200)).save(watch / "first.png")
    padded = bytearray((watch / "first.png").read_bytes())
    padded.extend(bytes(256 * 1024 - len(padded)))
    (watch / "first.png").write_bytes(padded)
    # Byte 20000 lies between the first two sampled chunks.
    padded[20000] = 1
    (watch / "second.png").write_bytes(padded)
    assert ImageUtils.calculate_hash_from_file_path(
        str(watch / "first.png")
    ) == ImageUtils.calculate_hash_from_file_path(str(watch / "second.png"))

    pictures = _import_watch_folder(tmp_path, monkeypatch, watch)

    assert sorted(pic.original_file_name for pic in pictures) == [
        "first.png",
        "second.png",
    ]


def test_a_file_edited_while_it_is_imported_is_stored_under_the_hash_of_its_copy(
    tmp_path, monkeypatch
):
    """The picture hash, the full hash and the library copy are taken from one
    read of the file. Wrong if an edit made while the file is imported leaves
    the new picture under a hash its copy does not have, so a later scan of
    the kept file adds it a second time."""
    watch = tmp_path / "watch"
    watch.mkdir()
    Image.new("RGB", (8, 8), color=(0, 200, 200)).save(watch / "first.png")
    padded = bytearray((watch / "first.png").read_bytes())
    padded.extend(bytes(256 * 1024 - len(padded)))
    (watch / "first.png").write_bytes(padded)
    real_open_within = watch_folder_import_task.open_within

    class EditedAfterFirstRead(io.BufferedReader):
        edited = False

        def read(self, size=-1):
            data = super().read(size)
            if not self.edited:
                self.edited = True
                with open(watch / "first.png", "r+b") as handle:
                    # Byte 4096 lies in the first sampled chunk.
                    handle.seek(4096)
                    handle.write(b"\x01")
            return data

    def open_then_edit(file_path, folder):
        return EditedAfterFirstRead(real_open_within(file_path, folder).detach())

    rows = [ImportFolder(id=1, folder=str(watch), label="watch")]
    with Server(str(tmp_path / "server-config.json")) as server:
        db = server.vault.db
        finder = missing_watch_folder_import_finder.MissingWatchFolderImportFinder(db)
        monkeypatch.setattr(finder, "SETTLE_SECONDS", 0)
        monkeypatch.setattr(watch_folder_import_task, "open_within", open_then_edit)
        finder._find_task_from_db(rows)
        finder._find_task_from_db(rows).run()
        [picture] = db.run_task(lambda session: Picture.find(session))
        copy_path = ImageUtils.resolve_picture_path(db.image_root, picture.file_path)

        assert picture.pixel_sha == ImageUtils.calculate_hash_from_file_path(copy_path)


def test_a_new_file_that_shares_a_sampled_hash_with_a_library_picture_is_added(
    tmp_path, monkeypatch
):
    """The library lookup confirms a sampled-hash match with the full hash.
    Wrong if a new file that differs from a picture already in the library only
    between the sampled chunks is skipped as its copy, or if the kept original
    is added a second time when the folder is scanned again."""
    watch = tmp_path / "watch"
    watch.mkdir()
    Image.new("RGB", (8, 8), color=(0, 0, 200)).save(watch / "first.png")
    padded = bytearray((watch / "first.png").read_bytes())
    padded.extend(bytes(256 * 1024 - len(padded)))
    (watch / "first.png").write_bytes(padded)
    _import_watch_folder(tmp_path, monkeypatch, watch)
    # Byte 20000 lies between the first two sampled chunks.
    padded[20000] = 1
    (watch / "second.png").write_bytes(padded)

    pictures = _import_watch_folder(tmp_path, monkeypatch, watch)

    assert sorted(pic.original_file_name for pic in pictures) == [
        "first.png",
        "second.png",
    ]


@pytest.mark.skipif(sys.platform != "win32", reason="junctions are Windows-only")
def test_a_junction_in_a_watch_folder_to_a_folder_outside_it_is_not_imported(
    tmp_path, monkeypatch
):
    """A junction needs no symlink privilege, so anyone who can write to the
    folder can make one. Wrong if a picture reached through a junction to a
    folder outside is imported, or if the folder's own picture is not."""
    import _winapi

    outside = tmp_path / "outside"
    watch = tmp_path / "watch"
    outside.mkdir()
    watch.mkdir()
    Image.new("RGB", (8, 8), color=(200, 0, 0)).save(outside / "secret.png")
    Image.new("RGB", (8, 8), color=(0, 0, 200)).save(watch / "own.png")
    _winapi.CreateJunction(str(outside), str(watch / "linked"))
    assert os.path.isfile(watch / "linked" / "secret.png")

    pictures = _import_watch_folder(tmp_path, monkeypatch, watch)

    assert {pic.original_file_name for pic in pictures} == {"own.png"}


def test_a_watch_folder_the_path_rules_refuse_is_not_scanned(
    tmp_path, monkeypatch, caplog
):
    """A saved row can lead somewhere the path rules refuse. Wrong if the
    refused folder is walked, if the refusal is logged on every scan or not
    again once the folder has been missing and is back, or if the other folder
    stops being scanned."""
    refused = tmp_path / "refused"
    allowed = tmp_path / "allowed"
    for folder in (refused, allowed):
        folder.mkdir()
        (folder / "picture.png").write_bytes(b"png")
    monkeypatch.setattr(
        reference_folder_validator,
        "_get_blocklist",
        lambda: frozenset({os.path.realpath(refused)}),
    )
    # macOS keeps tmp_path under /private/var, which the aliases let through.
    monkeypatch.setattr(reference_folder_validator, "_RESOLVED_ALIASES", frozenset())
    finder = missing_watch_folder_import_finder.MissingWatchFolderImportFinder(None)
    monkeypatch.setattr(finder, "SETTLE_SECONDS", 0)
    monkeypatch.setattr(finder, "_persist_db_last_checked", lambda updates: None)
    rows = [
        ImportFolder(id=1, folder=str(refused), label="refused"),
        ImportFolder(id=2, folder=str(allowed), label="allowed"),
    ]
    logger_name = missing_watch_folder_import_finder.logger.name

    with caplog.at_level(logging.WARNING, logger=logger_name):
        assert finder._find_task_from_db(rows) is None
        task = finder._find_task_from_db(rows)
        finder._find_task_from_db(rows)
        # The refused folder goes missing, as on an unplugged drive, then is back.
        refused.rename(tmp_path / "away")
        finder._find_task_from_db(rows)
        (tmp_path / "away").rename(refused)
        finder._find_task_from_db(rows)

    scanned = [c["import_source_folder"] for c in task._candidate_files]
    assert scanned == [str(allowed)]
    refusals = [r for r in caplog.records if str(refused) in r.getMessage()]
    assert len(refusals) == 2


def test_a_finder_without_a_vault_says_its_scan_skips_the_overlap_check(
    tmp_path, monkeypatch, caplog
):
    """A finder built without a vault cannot list the libraries and reference
    folders, so it scans with the path rules alone. Wrong if it says nothing,
    or says it again for each folder or each scan."""
    rows = []
    for index, name in enumerate(("one", "two"), 1):
        (tmp_path / name).mkdir()
        rows.append(ImportFolder(id=index, folder=str(tmp_path / name), label=name))
    finder = missing_watch_folder_import_finder.MissingWatchFolderImportFinder(None)
    monkeypatch.setattr(finder, "_persist_db_last_checked", lambda updates: None)
    logger_name = missing_watch_folder_import_finder.logger.name

    with caplog.at_level(logging.WARNING, logger=logger_name):
        finder._find_task_from_db(rows)
        finder._find_task_from_db(rows)

    said = [r for r in caplog.records if "path rules only" in r.getMessage()]
    assert len(said) == 1


def test_a_watch_folder_is_walked_at_the_path_that_was_checked(tmp_path, monkeypatch):
    """The scan walks the folder's resolved path, the one the path rules
    checked, not the saved link. Wrong if the files are found through the
    link."""
    real = tmp_path / "real"
    real.mkdir()
    (real / "picture.png").write_bytes(b"png")
    link = tmp_path / "link"
    try:
        link.symlink_to(real, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available here")
    finder = missing_watch_folder_import_finder.MissingWatchFolderImportFinder(None)
    monkeypatch.setattr(finder, "SETTLE_SECONDS", 0)
    monkeypatch.setattr(finder, "_persist_db_last_checked", lambda updates: None)
    rows = [ImportFolder(id=1, folder=str(link), label="link")]
    finder._find_task_from_db(rows)
    task = finder._find_task_from_db(rows)

    assert [c["file_path"] for c in task._candidate_files] == [
        os.path.join(os.path.realpath(real), "picture.png")
    ]


@pytest.mark.skipif(sys.platform != "linux", reason="needs a non-UTF-8 file name")
def test_a_name_that_cannot_be_stored_is_left_out_of_a_watch_folder(
    tmp_path, monkeypatch, caplog
):
    """A file or folder whose name is not UTF-8 cannot be stored. Wrong if it is
    offered for import, if the files beside it are not, or if it is logged on
    every scan rather than once."""
    (tmp_path / "picture.png").write_bytes(b"png")
    raw = os.fsencode(tmp_path)
    (Path(os.fsdecode(os.path.join(raw, b"caf\xe9.png")))).write_bytes(b"png")
    odd_dir = os.path.join(raw, b"\xe9t\xe9")
    os.mkdir(odd_dir)
    Path(os.fsdecode(os.path.join(odd_dir, b"inside.png"))).write_bytes(b"png")
    finder = missing_watch_folder_import_finder.MissingWatchFolderImportFinder(None)
    monkeypatch.setattr(finder, "SETTLE_SECONDS", 0)
    monkeypatch.setattr(finder, "_persist_db_last_checked", lambda updates: None)
    rows = [ImportFolder(id=1, folder=str(tmp_path), label="odd")]

    with caplog.at_level(logging.WARNING):
        finder._find_task_from_db(rows)
        task = finder._find_task_from_db(rows)
        finder._find_task_from_db(rows)

    assert [c["file_path"] for c in task._candidate_files] == [
        os.path.join(os.path.realpath(tmp_path), "picture.png")
    ]
    said = [r for r in caplog.records if "cannot be stored" in r.getMessage()]
    assert len(said) == 1, said


def test_a_watch_folder_that_leads_into_the_library_is_not_scanned(
    tmp_path, monkeypatch
):
    """A watch folder's saved path can be a link re-pointed after the folder
    was added. Wrong if the scan walks a folder that now leads to, into or
    above the data folder, a reference folder or another watch folder, where a
    file without a picture row is imported and, with delete after import,
    deleted; or if a folder that overlaps none of them is not scanned; or if a
    pass reads the reference folders again for each watch folder."""
    reference = tmp_path / "reference"
    watched = tmp_path / "watched"
    plain = tmp_path / "plain"
    for folder in (reference, reference / "sub", watched, plain):
        folder.mkdir()
        Image.new("RGB", (8, 8), color=(0, 0, 200)).save(folder / "own.png")

    # In its own folder, so a link to the folder above the data folder holds
    # nothing else the test scans.
    with Server(str(tmp_path / "server" / "server-config.json")) as server:
        image_root = server.vault.image_root
        Image.new("RGB", (8, 8), color=(200, 0, 0)).save(
            os.path.join(image_root, "stray.png")
        )
        try:
            (tmp_path / "to-data").symlink_to(image_root, target_is_directory=True)
            (tmp_path / "above-data").symlink_to(
                os.path.dirname(image_root), target_is_directory=True
            )
            (tmp_path / "to-reference").symlink_to(reference, target_is_directory=True)
            (tmp_path / "in-reference").symlink_to(
                reference / "sub", target_is_directory=True
            )
            (tmp_path / "to-watched").symlink_to(watched, target_is_directory=True)
        except (OSError, NotImplementedError):
            pytest.skip("symlinks are not available here")

        def add_reference_folder(session):
            session.add(ReferenceFolder(folder=str(reference), label="reference"))
            session.commit()

        server.vault.db.run_task(add_reference_folder)
        reads = []
        read_roots = server.vault.reference_folder_roots

        # Only this thread's: the reference folder scan runs beside it, and reads
        # the folders for each picture it opens.
        scan_thread = threading.get_ident()

        def count_reads(**kwargs):
            if threading.get_ident() == scan_thread:
                reads.append(1)
            return read_roots(**kwargs)

        monkeypatch.setattr(server.vault, "reference_folder_roots", count_reads)
        finder = server.vault._planner_work_finders[TaskType.WATCH_FOLDERS]
        monkeypatch.setattr(finder, "SETTLE_SECONDS", 0)
        monkeypatch.setattr(finder, "_persist_db_last_checked", lambda updates: None)
        rows = [
            ImportFolder(id=index, folder=str(tmp_path / name), label=name)
            for index, name in enumerate(
                (
                    "to-data",
                    "above-data",
                    "to-reference",
                    "in-reference",
                    "to-watched",
                    "watched",
                    "plain",
                ),
                1,
            )
        ]
        scanned = []
        for _ in range(2):
            task = finder._find_task_from_db(rows)
            if task is not None:
                scanned += [c["file_path"] for c in task._candidate_files]

    assert scanned == [os.path.join(os.path.realpath(plain), "own.png")]
    assert len(reads) == 2


@pytest.fixture(scope="module")
def listing_server():
    """One logged-in server for the tests that read the import folder list or
    import by hand. In its own folder, so the data folder does not contain the
    tests' folders.

    The finders are taken out of the planner, which keeps running: the
    watch-folder scan keeps state by import folder id, and the tests add and
    remove those rows; the others would read the pictures the tests import."""
    with tempfile.TemporaryDirectory() as temp_dir:
        with Server(f"{temp_dir}/server-config.json") as server:
            finders = server.vault._planner_work_finders
            server.vault._work_planner.detach_finders(list(finders))
            finders.clear()
            with TestClient(server.api) as client:
                response = client.post(
                    f"{API_PREFIX}/login",
                    json={"username": "testuser", "password": "testpassword"},
                )
                assert response.status_code == 200, response.text
                yield server, client


def _list_import_folders(listing_server, folders: dict[str, str]) -> dict:
    """Save ``folders`` (label to path) as import folders, read the list and
    remove them again. Returns the listed rows of those labels, by label."""
    server, client = listing_server

    def add_rows(session):
        rows = [
            ImportFolder(folder=folder, label=label)
            for label, folder in folders.items()
        ]
        session.add_all(rows)
        session.commit()
        return [row.id for row in rows]

    def remove_rows(session):
        for row_id in row_ids:
            session.delete(session.get(ImportFolder, row_id))
        session.commit()

    row_ids = server.vault.db.run_task(add_rows)
    try:
        response = client.get(f"{API_PREFIX}/import-folders")
    finally:
        server.vault.db.run_task(remove_rows)
    assert response.status_code == 200, response.text
    return {
        row["label"]: row
        for row in response.json()["folders"]
        if row["label"] in folders
    }


def test_the_import_folder_list_says_why_the_scan_refuses_a_folder(
    tmp_path, monkeypatch, listing_server
):
    """A saved watch folder the scan refuses imports nothing (#3040). Wrong if
    the list gives no reason for a folder on a blocked path, one inside the
    data folder or one inside another watch folder, or gives one for a folder
    the scan walks; or if a reason names a library's path, which a remote
    owner is not shown, or asks the owner to choose another folder."""
    blocked = tmp_path / "blocked"
    plain = tmp_path / "plain"
    outer = tmp_path / "outer"
    inner = outer / "inner"
    for folder in (blocked, plain, outer, inner):
        folder.mkdir()
    monkeypatch.setattr(
        reference_folder_validator,
        "_get_blocklist",
        lambda: frozenset({os.path.realpath(blocked)}),
    )
    # macOS keeps tmp_path under /private/var, which the aliases let through.
    monkeypatch.setattr(reference_folder_validator, "_RESOLVED_ALIASES", frozenset())

    server, _ = listing_server
    in_data = os.path.join(server.vault.image_root, "inbox")
    os.mkdir(in_data)
    try:
        listed = _list_import_folders(
            listing_server,
            {
                "blocked": str(blocked),
                "in-data": in_data,
                "plain": str(plain),
                "outer": str(outer),
                "inner": str(inner),
            },
        )
    finally:
        os.rmdir(in_data)

    refused = {label: row.get("refused") for label, row in listed.items()}
    assert refused["blocked"] == (
        f"Path is in a restricted system directory: {os.path.realpath(blocked)}"
    )
    assert refused["in-data"] == (
        "This folder overlaps a library's folder. A watch folder must not be "
        "inside a library or contain one."
    )
    assert refused["inner"] == (
        f"This folder overlaps another watch or reference folder ({outer}). "
        "Two of them must not cover the same files."
    )
    assert refused["plain"] is None


# A folder is locked with `chmod 000`. Windows does not honour it and root reads
# through it, so the tests that need a folder the server cannot read skip there.
_CANNOT_LOCK_A_FOLDER = os.name == "nt" or os.geteuid() == 0
_LOCK_SKIP_REASON = "chmod 000 does not lock a folder on Windows or for root"
_CANNOT_READ_REASON = (
    "PixlStash cannot read this folder. Check that the account it runs as may "
    "open this folder and every folder above it."
)


@pytest.mark.skipif(_CANNOT_LOCK_A_FOLDER, reason=_LOCK_SKIP_REASON)
def test_a_watch_folder_the_server_cannot_read_is_said_once(
    tmp_path, monkeypatch, caplog
):
    """A watch folder, or a folder in it, that the server may not list imports
    nothing. Wrong if the scan says nothing about it, passes over a folder
    behind a parent it may not enter as missing, says it again on every scan,
    leaves out a folder in it that it could not list, or stops importing the
    rest of the watch folder."""
    locked = tmp_path / "locked"
    behind = tmp_path / "gate" / "watch"
    part = tmp_path / "part"
    unlisted = (part / "sub", part / "other")
    for folder in (locked, behind, *unlisted):
        folder.mkdir(parents=True)
    (part / "picture.png").write_bytes(b"png")
    finder = missing_watch_folder_import_finder.MissingWatchFolderImportFinder(None)
    monkeypatch.setattr(finder, "SETTLE_SECONDS", 0)
    monkeypatch.setattr(finder, "_persist_db_last_checked", lambda updates: None)
    rows = [
        ImportFolder(id=index, folder=str(folder), label=folder.name)
        for index, folder in enumerate((locked, behind, part), 1)
    ]
    locks = (locked, behind.parent, *unlisted)
    logger_name = missing_watch_folder_import_finder.logger.name

    try:
        for folder in locks:
            folder.chmod(0)
        with caplog.at_level(logging.WARNING, logger=logger_name):
            finder._find_task_from_db(rows)
            task = finder._find_task_from_db(rows)
            finder._find_task_from_db(rows)
    finally:
        for folder in locks:
            folder.chmod(0o755)

    said = {
        folder.name: sum(str(folder) in r.getMessage() for r in caplog.records)
        for folder in (locked, behind, part)
    }
    assert said == {"locked": 1, "watch": 1, "part": 1}
    (part_said,) = [
        r.getMessage() for r in caplog.records if str(part) in r.getMessage()
    ]
    for folder in unlisted:
        assert os.path.join(os.path.realpath(part), folder.name) in part_said
    assert [c["file_path"] for c in task._candidate_files] == [
        os.path.join(os.path.realpath(part), "picture.png")
    ]


@pytest.mark.skipif(_CANNOT_LOCK_A_FOLDER, reason=_LOCK_SKIP_REASON)
def test_the_import_folder_list_says_the_server_cannot_read_a_folder(
    tmp_path, listing_server
):
    """Wrong if a folder the server may not list reads as one with nothing new
    in it, one behind a parent the server may not enter reads as not found, or
    one it may list but not enter (``r`` without ``x``) reads as healthy,
    although no file in it can be opened."""
    locked = tmp_path / "locked"
    behind = tmp_path / "gate" / "watch"
    unentered = tmp_path / "unentered"
    plain = tmp_path / "plain"
    for folder in (locked, behind, unentered, plain):
        folder.mkdir(parents=True)

    locks = (locked, behind.parent, unentered)
    try:
        for folder in (locked, behind.parent):
            folder.chmod(0)
        unentered.chmod(0o400)
        listed = _list_import_folders(
            listing_server,
            {folder.name: str(folder) for folder in (locked, behind, unentered, plain)},
        )
    finally:
        for folder in locks:
            folder.chmod(0o755)

    assert {
        label: (row["missing"], row["refused"]) for label, row in listed.items()
    } == {
        "locked": (False, _CANNOT_READ_REASON),
        "watch": (False, _CANNOT_READ_REASON),
        "unentered": (False, _CANNOT_READ_REASON),
        "plain": (False, None),
    }


def test_a_watch_folder_on_a_mount_that_stopped_answering_reads_as_missing(
    tmp_path, monkeypatch, caplog
):
    """A dropped network share or FUSE mount fails ``stat`` with an error that
    is not a refusal. Wrong if such a folder reads as there, which sends it on
    to the refusal and its advice about permissions, or if the log does not
    keep the error."""
    folder = tmp_path / "share"
    folder.mkdir()
    real_stat = os.stat

    def stat(path, *args, **kwargs):
        if os.fspath(path) == str(folder):
            raise OSError(errno.ENOTCONN, os.strerror(errno.ENOTCONN), str(folder))
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", stat)
    logger_name = missing_watch_folder_import_finder.logger.name
    with caplog.at_level(logging.DEBUG, logger=logger_name):
        assert missing_watch_folder_import_finder.watch_folder_missing(str(folder))
    assert any(os.strerror(errno.ENOTCONN) in r.getMessage() for r in caplog.records)


def test_the_import_folder_list_says_a_folder_the_system_will_not_list_cannot_be_read(
    tmp_path, monkeypatch, listing_server
):
    """On Windows ``os.access`` reads only the read-only flag, not the folder's
    access list, and on macOS it does not see a privacy (TCC) denial, so it
    calls such a folder readable while listing it fails. Wrong if the row of a
    folder whose listing is refused says nothing, or if a folder that lists is
    refused."""
    denied = tmp_path / "denied"
    plain = tmp_path / "plain"
    for folder in (denied, plain):
        folder.mkdir()
    refused_path = os.path.realpath(denied)
    scandir = os.scandir

    def refuse_listing(path="."):
        if os.fspath(path) == refused_path:
            raise PermissionError(errno.EPERM, os.strerror(errno.EPERM), path)
        return scandir(path)

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", refuse_listing)
        assert os.access(refused_path, os.R_OK | os.X_OK)
        listed = _list_import_folders(
            listing_server, {folder.name: str(folder) for folder in (denied, plain)}
        )

    assert {
        label: (row["missing"], row["refused"]) for label, row in listed.items()
    } == {
        "denied": (False, _CANNOT_READ_REASON),
        "plain": (False, None),
    }


def test_a_watched_caption_files_tags_are_a_persons(tmp_path, monkeypatch):
    """#3910: Reset tags keeps the tags that came from a caption file."""
    watch = tmp_path / "watch"
    watch.mkdir()
    Image.new("RGB", (8, 8), color=(0, 0, 200)).save(watch / "cat.png")
    (watch / "cat.txt").write_text("cat, black cat, whiskers")
    rows = [ImportFolder(id=1, folder=str(watch), label="watch")]

    with Server(str(tmp_path / "server-config.json")) as server:
        _read_captions(server)
        finder = missing_watch_folder_import_finder.MissingWatchFolderImportFinder(
            server.vault.db
        )
        monkeypatch.setattr(finder, "SETTLE_SECONDS", 0)
        finder._find_task_from_db(rows)
        finder._find_task_from_db(rows).run()
        tags = server.vault.db.run_task(
            lambda s: {row.tag: row.source for row in s.exec(select(Tag))}
        )

    assert tags == {"cat": "human", "black cat": "human", "whiskers": "human"}


def test_a_link_in_a_watch_folder_to_a_file_outside_it_is_not_imported(
    tmp_path, monkeypatch
):
    """Anyone who can write to the folder can link to any file the server may
    read. Wrong if a picture whose file or sidecar leads outside the folder is
    imported, whatever the file outside holds and even if nothing is there or
    it is a folder; if anything outside is opened; or if the folder's own
    picture and sidecar are not imported."""
    outside = tmp_path / "outside"
    watch = tmp_path / "watch"
    outside.mkdir()
    watch.mkdir()
    Image.new("RGB", (8, 8), color=(200, 0, 0)).save(outside / "secret.png")
    (outside / "notes.txt").write_text("Private notes kept outside the folder.")
    (outside / "settings.json").write_text('{"theme": "dark"}')
    Image.new("RGB", (8, 8), color=(0, 200, 0)).save(watch / "captioned.png")
    Image.new("RGB", (8, 8), color=(200, 200, 0)).save(watch / "configured.png")
    Image.new("RGB", (8, 8), color=(0, 200, 200)).save(watch / "dangling.png")
    Image.new("RGB", (8, 8), color=(200, 0, 200)).save(watch / "foldered.png")
    Image.new("RGB", (8, 8), color=(0, 0, 200)).save(watch / "own.png")
    (watch / "own.txt").write_text("A calm lake at dawn.")
    try:
        (watch / "linked.png").symlink_to(outside / "secret.png")
        (watch / "captioned.txt").symlink_to(outside / "notes.txt")
        (watch / "configured.txt").symlink_to(outside / "settings.json")
        (watch / "dangling.txt").symlink_to(outside / "gone.txt")
        (watch / "foldered.txt").symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available here")
    rows = [ImportFolder(id=1, folder=str(watch), label="watch")]
    real_outside = outside.resolve()
    opened_outside = []
    real_open = builtins.open

    def recording_open(file, *args, **kwargs):
        if isinstance(file, (str, os.PathLike)):
            target = Path(os.path.realpath(file))
            if target.is_relative_to(real_outside):
                opened_outside.append(target)
        return real_open(file, *args, **kwargs)

    with Server(str(tmp_path / "server-config.json")) as server:
        _read_captions(server)
        finder = missing_watch_folder_import_finder.MissingWatchFolderImportFinder(
            server.vault.db
        )
        monkeypatch.setattr(finder, "SETTLE_SECONDS", 0)
        finder._find_task_from_db(rows)
        task = finder._find_task_from_db(rows)
        with monkeypatch.context() as patch:
            patch.setattr(builtins, "open", recording_open)
            task.run()
        pictures = server.vault.db.run_task(lambda session: Picture.find(session))

    imported = {(pic.original_file_name, pic.description) for pic in pictures}
    assert imported == {("own.png", "A calm lake at dawn.")}
    assert opened_outside == []


# A junction needs no symlink privilege on Windows, so the swap tests make the
# link both ways.
_FOLDER_LINKS = [
    "symlink",
    pytest.param(
        "junction",
        marks=pytest.mark.skipif(
            sys.platform != "win32", reason="junctions are Windows-only"
        ),
    ),
]


def _link_folder(link, target, kind):
    if kind == "junction":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


@pytest.mark.parametrize("link", _FOLDER_LINKS)
def test_a_watch_folder_swapped_for_a_link_after_the_scan_is_not_imported(
    tmp_path, monkeypatch, link
):
    """Anyone who can write to a watch folder's parent can replace the folder
    with a link between the scan and the import. Wrong if a file where the
    link leads is imported or, with delete after import, deleted, or if the
    folder's own file is not imported once the folder is put back."""
    watch = tmp_path / "watch"
    elsewhere = tmp_path / "elsewhere"
    for folder, colour in ((watch, (0, 0, 200)), (elsewhere, (200, 0, 0))):
        folder.mkdir()
        Image.new("RGB", (8, 8), color=colour).save(folder / "picture.png")
    rows = [
        ImportFolder(id=1, folder=str(watch), label="watch", delete_after_import=True)
    ]

    with Server(str(tmp_path / "server-config.json")) as server:
        finder = missing_watch_folder_import_finder.MissingWatchFolderImportFinder(
            server.vault.db
        )
        monkeypatch.setattr(finder, "SETTLE_SECONDS", 0)
        finder._find_task_from_db(rows)
        task = finder._find_task_from_db(rows)
        watch.rename(tmp_path / "scanned")
        try:
            _link_folder(watch, elsewhere, link)
        except (OSError, NotImplementedError):
            pytest.skip(f"{link}s are not available here")
        task.run()
        pictures = server.vault.db.run_task(lambda session: Picture.find(session))
        assert pictures == []
        assert (elsewhere / "picture.png").exists()

        watch.unlink()
        (tmp_path / "scanned").rename(watch)
        finder._find_task_from_db(rows)
        retry = finder._find_task_from_db(rows)
        assert retry is not None
        retry.run()
        pictures = server.vault.db.run_task(lambda session: Picture.find(session))

    assert len(pictures) == 1
    assert not (watch / "picture.png").exists()
    assert (elsewhere / "picture.png").exists()


def test_a_file_in_a_watch_folder_swapped_for_a_link_is_outside_it(tmp_path):
    """The import's link check takes the watch folder as the scan stored it.
    Wrong if a file in a folder since replaced by a link counts as inside it,
    as it does when the check resolves the folder again: the task's earlier
    folder check refuses the swap, so a task run cannot show this."""
    # The scan stores the folder resolved. A tmp_path spelled another way (a
    # Windows short name such as RUNNER~1) puts the file outside even unlinked.
    root = Path(os.path.realpath(tmp_path))
    watch = root / "watch"
    elsewhere = root / "elsewhere"
    elsewhere.mkdir()
    Image.new("RGB", (8, 8), color=(200, 0, 0)).save(elsewhere / "picture.png")
    try:
        watch.symlink_to(elsewhere, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available here")
    file_path = str(watch / "picture.png")

    outside = WatchFolderImportTask._input_outside_folder(file_path, str(watch))

    assert outside == file_path


@pytest.mark.parametrize("moment", ["read", "check"])
@pytest.mark.parametrize("link", _FOLDER_LINKS)
@pytest.mark.parametrize("swapped", ["above", "above/watch", "above/watch/sub"])
def test_a_watch_folder_swapped_for_a_link_during_the_import_is_not_deleted_from(
    tmp_path, monkeypatch, swapped, link, moment
):
    """Delete after import removes a batch's files once the whole batch is in.
    Wrong if the watch folder, a folder in it or one above it, replaced by a
    link after its file was read, or after the removal checked the file's
    folder, has the file where the link leads deleted."""
    watch = tmp_path / "above" / "watch"
    swapped = tmp_path / swapped
    held = swapped if swapped.is_relative_to(watch) else watch
    elsewhere = tmp_path / "elsewhere"
    led_to = elsewhere / held.relative_to(swapped)
    for folder, colour in ((held, (0, 0, 200)), (led_to, (200, 0, 0))):
        folder.mkdir(parents=True)
        Image.new("RGB", (8, 8), color=colour).save(folder / "picture.png")
    rows = [
        ImportFolder(id=1, folder=str(watch), label="watch", delete_after_import=True)
    ]
    try:
        _link_folder(tmp_path / "probe", elsewhere, link)
    except (OSError, NotImplementedError):
        pytest.skip(f"{link}s are not available here")
    create_picture = ImageUtils.create_picture_from_bytes
    resolves_within = watch_folder_import_task._resolves_within
    checked = os.path.realpath(held)
    refused = []

    def swap():
        swapped.rename(tmp_path / "scanned")
        _link_folder(swapped, elsewhere, link)

    def create_then_swap(**kwargs):
        picture = create_picture(**kwargs)
        _swap_unless_held_open(swap, refused)
        return picture

    def check_then_swap(path, folder):
        inside = resolves_within(path, folder)
        if path == checked:
            swap()
        return inside

    with Server(str(tmp_path / "server-config.json")) as server:
        finder = missing_watch_folder_import_finder.MissingWatchFolderImportFinder(
            server.vault.db
        )
        monkeypatch.setattr(finder, "SETTLE_SECONDS", 0)
        finder._find_task_from_db(rows)
        task = finder._find_task_from_db(rows)
        if moment == "read":
            monkeypatch.setattr(
                ImageUtils, "create_picture_from_bytes", create_then_swap
            )
        else:
            monkeypatch.setattr(
                watch_folder_import_task, "_resolves_within", check_then_swap
            )
        task.run()

    if refused:
        pytest.skip(_HELD_OPEN)
    assert (tmp_path / "scanned").exists()
    assert (led_to / "picture.png").exists()


def test_the_folder_walk_asks_only_to_pass_through_where_there_is_no_o_path(
    monkeypatch,
):
    """macOS has O_SEARCH and no O_PATH. Wrong if the walk there opens each
    folder for reading, which a folder that cannot be listed refuses."""
    search = 0x40100000  # macOS's O_SEARCH
    monkeypatch.delattr(os, "O_PATH", raising=False)
    monkeypatch.setattr(os, "O_SEARCH", search, raising=False)

    flags = runpy.run_path(path_utils.__file__)["_WALK_FLAGS"]

    assert flags & search == search


@pytest.mark.skipif(
    not (hasattr(os, "O_PATH") or hasattr(os, "O_SEARCH")) or os.geteuid() == 0,
    reason="needs O_PATH or O_SEARCH, and a user a traverse-only folder refuses",
)
def test_a_watch_folder_under_a_folder_that_cannot_be_listed_is_deleted_from(
    tmp_path, monkeypatch
):
    """Delete after import opens every folder from the root down. Wrong if a
    folder above the watch folder that may be passed through but not listed,
    such as another user's 0711 home, keeps the imported file."""
    above = tmp_path / "above"
    watch = above / "watch"
    watch.mkdir(parents=True)
    Image.new("RGB", (8, 8), color=(0, 0, 200)).save(watch / "picture.png")
    rows = [
        ImportFolder(id=1, folder=str(watch), label="watch", delete_after_import=True)
    ]

    with Server(str(tmp_path / "server-config.json")) as server:
        finder = missing_watch_folder_import_finder.MissingWatchFolderImportFinder(
            server.vault.db
        )
        monkeypatch.setattr(finder, "SETTLE_SECONDS", 0)
        above.chmod(0o111)
        try:
            finder._find_task_from_db(rows)
            finder._find_task_from_db(rows).run()
        finally:
            above.chmod(0o755)

    assert not (watch / "picture.png").exists()


def test_a_watched_file_with_no_folder_to_check_is_refused_alone(tmp_path):
    """The link check needs the folder a file was found in, and only the
    finder fills it in. Wrong if a file handed over without one is imported,
    or stops the rest of its batch from importing."""
    watch = tmp_path / "watch"
    watch.mkdir()
    Image.new("RGB", (8, 8), color=(200, 0, 0)).save(watch / "unchecked.png")
    Image.new("RGB", (8, 8), color=(0, 200, 0)).save(watch / "checked.png")

    with Server(str(tmp_path / "server-config.json")) as server:
        WatchFolderImportTask(
            server.vault.db,
            [
                {"file_path": str(watch / "unchecked.png")},
                {
                    "file_path": str(watch / "checked.png"),
                    "resolved_folder": str(watch),
                },
            ],
            total_candidates=2,
        ).run()
        pictures = server.vault.db.run_task(lambda session: Picture.find(session))

    assert [pic.original_file_name for pic in pictures] == ["checked.png"]


_HELD_OPEN = (
    "Windows refuses to rename or replace a file, or a folder above it, while "
    "the import holds the file open, so this swap cannot happen there"
)


def _swap_unless_held_open(swap, refused):
    """Run *swap*. On Windows, record a refusal from the open file instead.

    The test then skips with `_HELD_OPEN`. Only a refusal skips it, so the
    swap is tested again if the import stops holding the file open.
    """
    try:
        swap()
    except PermissionError as exc:
        if os.name != "nt":
            raise
        refused.append(exc)


def _read_captions(server):
    """Switch both caption kinds on, unconfirmed: the opt-in a watch folder
    import needs before it reads any file beside a picture."""
    set_caption_sync(server.vault.db, sync_tags=True, sync_descriptions=True)


def test_a_watch_folder_reads_no_prompt_file_while_the_caption_switch_is_off(
    tmp_path, monkeypatch
):
    """A ComfyUI save node writes the prompt to a ``.txt`` beside the picture.
    Wrong if, with the library's caption switches off, the prompt becomes the
    picture's tags or description, or the picture does not wait for the
    tagger. Switched on, the same file is read."""
    watch = tmp_path / "watch"
    watch.mkdir()
    Image.new("RGB", (8, 8), color=(0, 90, 0)).save(watch / "comfy.png")
    (watch / "comfy.txt").write_text("masterpiece, (score_9:1.2), <lora:test:0.8>")

    def tags_of(read_captions):
        rows = [ImportFolder(id=1, folder=str(watch), label="watch")]
        config = tmp_path / f"server-{read_captions}" / "server-config.json"
        config.parent.mkdir()
        with Server(str(config)) as server:
            if read_captions:
                _read_captions(server)
            finder = missing_watch_folder_import_finder.MissingWatchFolderImportFinder(
                server.vault.db
            )
            monkeypatch.setattr(finder, "SETTLE_SECONDS", 0)
            finder._find_task_from_db(rows)
            finder._find_task_from_db(rows).run()

            def read(session):
                [pic] = Picture.find(session)
                tags = session.exec(select(Tag.tag).where(Tag.picture_id == pic.id))
                return pic.description, set(tags.all())

            return server.vault.db.run_task(read)

    assert tags_of(False) == (None, {TAG_PENDING_SENTINEL})
    description, tags = tags_of(True)
    assert "masterpiece" in tags and TAG_PENDING_SENTINEL not in tags, tags


@pytest.mark.parametrize(
    ("tags_file", "expected"),
    [(None, {TAG_PENDING_SENTINEL}), ("dog, beach", {"dog", "beach"})],
    ids=["prompt-only", "prompt-and-tags"],
)
def test_a_watch_folder_reads_tags_by_the_librarys_stored_suffix(
    tmp_path, monkeypatch, tags_file, expected
):
    """With ``_tags.txt`` stored as the library's tag suffix, tags come from
    ``comfy_tags.txt`` only. Wrong if the ComfyUI prompt in ``comfy.txt``
    becomes the tags: a watch folder probed every convention, whatever was
    stored."""
    watch = tmp_path / "watch"
    watch.mkdir()
    Image.new("RGB", (8, 8), color=(0, 0, 90)).save(watch / "comfy.png")
    (watch / "comfy.txt").write_text("masterpiece, (score_9:1.2), <lora:test:0.8>")
    if tags_file is not None:
        (watch / "comfy_tags.txt").write_text(tags_file)
    rows = [ImportFolder(id=1, folder=str(watch), label="watch")]
    with Server(str(tmp_path / "server-config.json")) as server:
        server.vault._planner_work_finders.pop(TaskType.TAGGER, None)
        server.vault._work_planner.detach_finders((TaskType.TAGGER,))
        set_caption_sync(
            server.vault.db,
            sync_tags=True,
            tags_suffix="_tags.txt",
            sync_descriptions=False,
        )
        finder = missing_watch_folder_import_finder.MissingWatchFolderImportFinder(
            server.vault.db
        )
        monkeypatch.setattr(finder, "SETTLE_SECONDS", 0)
        finder._find_task_from_db(rows)
        finder._find_task_from_db(rows).run()

        def read(session):
            [pic] = Picture.find(session)
            tags = session.exec(select(Tag.tag).where(Tag.picture_id == pic.id))
            return set(tags.all())

        assert server.vault.db.run_task(read) == expected


def _run_watch_import(tmp_path, monkeypatch, watch, hook, delete_after_import=False):
    """Scan *watch*, call *hook* once the task is built, import, and return the
    pictures."""
    rows = [
        ImportFolder(
            id=1,
            folder=str(watch),
            label="watch",
            delete_after_import=delete_after_import,
        )
    ]
    with Server(str(tmp_path / "server-config.json")) as server:
        _read_captions(server)
        finder = missing_watch_folder_import_finder.MissingWatchFolderImportFinder(
            server.vault.db
        )
        monkeypatch.setattr(finder, "SETTLE_SECONDS", 0)
        finder._find_task_from_db(rows)
        task = finder._find_task_from_db(rows)
        assert task is not None
        hook()
        task.run()
        return server.vault.db.run_task(lambda session: Picture.find(session))


@pytest.mark.parametrize(
    "moment",
    [
        "check",
        pytest.param(
            "resolve",
            marks=pytest.mark.skipif(
                os.name == "nt", reason="Windows checks the handle, not a walk"
            ),
        ),
    ],
)
@pytest.mark.parametrize("swapped_in", ["link", "file", "folder"])
def test_a_watched_file_swapped_after_its_check_is_read_as_it_is_opened(
    tmp_path, monkeypatch, moment, swapped_in
):
    """The import checks a file by its path, then opens it. Anyone who can
    write to the folder can swap the file in between: after the link check
    (*check*), or after the open resolved the path and before it walked to it
    (*resolve*). Wrong if a link to a file outside swapped in, or the file's
    folder swapped for a link to a folder outside, is imported, or if a plain
    file swapped in is not imported as the file it now is."""
    root = Path(os.path.realpath(tmp_path))
    watch = root / "watch"
    outside = root / "outside"
    (watch / "sub").mkdir(parents=True)
    outside.mkdir()
    Image.new("RGB", (8, 8), color=(200, 0, 0)).save(outside / "secret.png")
    Image.new("RGB", (8, 8), color=(200, 0, 0)).save(outside / "picture.png")
    Image.new("RGB", (8, 8), color=(0, 0, 200)).save(watch / "sub" / "picture.png")
    Image.new("RGB", (8, 8), color=(0, 200, 0)).save(root / "replacement.png")
    target = str(watch / "sub" / "picture.png")
    try:
        (root / "probe").symlink_to(outside / "secret.png")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available here")
    swapped = []

    def swap():
        swapped.append(target)
        if swapped_in == "folder":
            (watch / "sub").rename(root / "scanned")
            (watch / "sub").symlink_to(outside, target_is_directory=True)
            return
        os.remove(target)
        if swapped_in == "link":
            os.symlink(outside / "secret.png", target)
        else:
            shutil.copy(root / "replacement.png", target)

    def hook():
        if moment == "check":
            check = WatchFolderImportTask._input_outside_folder

            def check_then_swap(file_path, folder):
                outside_found = check(file_path, folder)
                if file_path == target and not swapped:
                    swap()
                return outside_found

            monkeypatch.setattr(
                WatchFolderImportTask,
                "_input_outside_folder",
                staticmethod(check_then_swap),
            )
        else:
            resolve = path_utils.real_path

            def resolve_then_swap(path):
                resolved = resolve(path)
                if path == target and not swapped:
                    swap()
                return resolved

            monkeypatch.setattr(path_utils, "real_path", resolve_then_swap)

    pictures = _run_watch_import(tmp_path, monkeypatch, watch, hook)

    assert swapped == [target], "the swap hook never ran"
    if swapped_in == "file":
        assert [pic.pixel_sha for pic in pictures] == [
            ImageUtils.calculate_hash_from_file_path(str(root / "replacement.png"))
        ]
    else:
        assert pictures == []


@pytest.mark.skipif(sys.platform != "win32", reason="junctions are Windows-only")
def test_a_watch_folder_named_with_the_extended_prefix_imports_only_its_own_files(
    tmp_path, monkeypatch
):
    """A folder can be named with the ``\\\\?\\`` prefix, and Windows spells an
    open file's path without it. Wrong if a file in the folder is not imported
    or, with delete after import, not deleted, or if a file whose folder is
    swapped for a junction leading out after it was resolved is imported."""
    import _winapi

    root = Path(os.path.realpath(tmp_path))
    watch = root / "watch"
    outside = root / "outside"
    (watch / "sub").mkdir(parents=True)
    outside.mkdir()
    Image.new("RGB", (8, 8), color=(0, 0, 200)).save(watch / "own.png")
    Image.new("RGB", (8, 8), color=(0, 200, 0)).save(watch / "sub" / "picture.png")
    Image.new("RGB", (8, 8), color=(200, 0, 0)).save(outside / "picture.png")
    prefixed = "\\\\?\\" + str(watch)
    target = os.path.join(prefixed, "sub", "picture.png")
    swapped = []

    def hook():
        resolve = path_utils.real_path

        def resolve_then_swap(path):
            resolved = resolve(path)
            if path == target and not swapped:
                swapped.append(path)
                (watch / "sub").rename(root / "scanned")
                _winapi.CreateJunction(str(outside), str(watch / "sub"))
            return resolved

        monkeypatch.setattr(path_utils, "real_path", resolve_then_swap)

    pictures = _run_watch_import(
        tmp_path, monkeypatch, prefixed, hook, delete_after_import=True
    )

    assert swapped == [target], "the swap hook never ran"
    assert [pic.original_file_name for pic in pictures] == ["own.png"]
    assert not (watch / "own.png").exists()
    assert (outside / "picture.png").exists()


def test_a_sidecar_swapped_for_a_link_after_its_check_is_not_read(
    tmp_path, monkeypatch
):
    """A sidecar is checked by its path, then read. Anyone who can write to the
    folder can show every check a plain file and every read a link. Wrong if
    the file outside the link leads to is read into the picture, or if the
    picture beside it is not imported."""
    root = Path(os.path.realpath(tmp_path))
    watch = root / "watch"
    outside = root / "outside"
    watch.mkdir()
    outside.mkdir()
    (outside / "notes.txt").write_text("Private notes kept outside the folder.")
    Image.new("RGB", (8, 8), color=(0, 0, 200)).save(watch / "own.png")
    Image.new("RGB", (8, 8), color=(0, 200, 0)).save(watch / "honest.png")
    (watch / "honest.txt").write_text("A quiet forest at noon.")
    sidecar = str(watch / "own.txt")
    (watch / "own.txt").write_text("A calm lake at dawn.")
    try:
        (root / "probe").symlink_to(outside / "notes.txt")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available here")
    swapped = []

    def hook():
        check = caption_file_utils._out_of_bounds

        def check_plain_then_link(path, folder, **kwargs):
            if path != sidecar:
                return check(path, folder, **kwargs)
            os.remove(sidecar)
            Path(sidecar).write_text("A calm lake at dawn.")
            refused = check(path, folder, **kwargs)
            os.remove(sidecar)
            os.symlink(outside / "notes.txt", sidecar)
            swapped.append(path)
            return refused

        monkeypatch.setattr(caption_file_utils, "_out_of_bounds", check_plain_then_link)

    pictures = _run_watch_import(tmp_path, monkeypatch, watch, hook)

    assert swapped, "the swap hook never ran"
    assert {(pic.original_file_name, pic.description) for pic in pictures} == {
        ("honest.png", "A quiet forest at noon."),
        ("own.png", None),
    }


def test_a_watch_folder_swapped_for_a_link_before_its_sidecars_are_read(
    tmp_path, monkeypatch
):
    """A picture's sidecars are read after its file. Anyone who can write to the
    watch folder's parent can swap the folder for a link in between. Wrong if a
    sidecar is then read from where the link leads, because the bound moved
    with the folder."""
    root = Path(os.path.realpath(tmp_path))
    watch = root / "watch"
    elsewhere = root / "elsewhere"
    watch.mkdir()
    elsewhere.mkdir()
    Image.new("RGB", (8, 8), color=(0, 0, 200)).save(watch / "own.png")
    (elsewhere / "own.txt").write_text("Private notes kept outside the folder.")
    try:
        (root / "probe").symlink_to(elsewhere, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available here")
    swapped = []
    refused = []

    def swap():
        watch.rename(root / "scanned")
        watch.symlink_to(elsewhere, target_is_directory=True)
        swapped.append(str(watch))

    def hook():
        attach = watch_folder_import_task.attach_sidecars

        def swap_then_attach(*args, **kwargs):
            _swap_unless_held_open(swap, refused)
            return attach(*args, **kwargs)

        monkeypatch.setattr(
            watch_folder_import_task, "attach_sidecars", swap_then_attach
        )

    pictures = _run_watch_import(tmp_path, monkeypatch, watch, hook)

    if refused:
        pytest.skip(_HELD_OPEN)
    assert swapped == [str(watch)], "the swap hook never ran"
    assert [(pic.original_file_name, pic.description) for pic in pictures] == [
        ("own.png", None)
    ]


def test_delete_after_import_leaves_a_file_put_in_place_of_the_imported_one(
    tmp_path, monkeypatch
):
    """Delete after import runs once the whole batch is saved, by name. Wrong
    if a new file put under the imported file's name in the meantime is
    deleted, though it was never imported, or if an unchanged file is kept."""
    root = Path(os.path.realpath(tmp_path))
    watch = root / "watch"
    watch.mkdir()
    Image.new("RGB", (8, 8), color=(0, 0, 200)).save(watch / "replaced.png")
    Image.new("RGB", (8, 8), color=(200, 0, 0)).save(watch / "kept.png")
    Image.new("RGB", (8, 8), color=(0, 200, 0)).save(root / "replacement.png")
    replaced = str(watch / "replaced.png")
    replaced_with = []
    refused = []

    def replace():
        replaced_with.append(replaced)
        shutil.copy(root / "replacement.png", root / "incoming.png")
        os.replace(root / "incoming.png", replaced)

    def hook():
        create = ImageUtils.create_picture_from_bytes

        def create_then_replace(**kwargs):
            picture = create(**kwargs)
            if kwargs.get("original_file_name") == "replaced.png":
                _swap_unless_held_open(replace, refused)
            return picture

        monkeypatch.setattr(
            ImageUtils, "create_picture_from_bytes", create_then_replace
        )

    pictures = _run_watch_import(
        tmp_path, monkeypatch, watch, hook, delete_after_import=True
    )

    if refused:
        pytest.skip(_HELD_OPEN)
    assert replaced_with == [replaced], "the replacement hook never ran"
    assert sorted(pic.original_file_name for pic in pictures) == [
        "kept.png",
        "replaced.png",
    ]
    assert not (watch / "kept.png").exists()
    assert ImageUtils.calculate_hash_from_file_path(replaced) == (
        ImageUtils.calculate_hash_from_file_path(str(root / "replacement.png"))
    )


def test_delete_after_import_leaves_a_file_that_changed_since_it_was_read(
    tmp_path, monkeypatch
):
    """A copy that pauses is imported as far as it got, and can go on before
    delete after import runs. Wrong if the original is deleted though it grew,
    or was saved over in place, since the import read it, or if a later scan
    does not import its new content."""
    watch = Path(os.path.realpath(tmp_path)) / "watch"
    watch.mkdir()
    grown, saved_over = watch / "grown.png", watch / "saved_over.png"
    Image.new("RGB", (8, 8), color=(0, 0, 200)).save(grown)
    Image.new("RGB", (8, 8), color=(200, 0, 0)).save(saved_over)
    changed = {
        "grown.png": grown.read_bytes() + bytes(4096),
        "saved_over.png": saved_over.read_bytes()[:-1] + b"\x00",
    }
    create = ImageUtils.create_picture_from_bytes

    def create_then_change(**kwargs):
        picture = create(**kwargs)
        with open(watch / kwargs["original_file_name"], "r+b") as handle:
            handle.write(changed[kwargs["original_file_name"]])
        return picture

    rows = [
        ImportFolder(id=1, folder=str(watch), label="watch", delete_after_import=True)
    ]
    with Server(str(tmp_path / "server-config.json")) as server:
        db = server.vault.db
        finder = missing_watch_folder_import_finder.MissingWatchFolderImportFinder(db)
        monkeypatch.setattr(finder, "SETTLE_SECONDS", 0)
        finder._find_task_from_db(rows)
        with monkeypatch.context() as patch:
            patch.setattr(ImageUtils, "create_picture_from_bytes", create_then_change)
            finder._find_task_from_db(rows).run()
        left = {path.name: path.read_bytes() for path in watch.iterdir()}

        finder._find_task_from_db(rows)
        again = finder._find_task_from_db(rows)
        if again is not None:
            again.run()
        shas = db.run_task(
            lambda session: {pic.pixel_sha for pic in Picture.find(session)}
        )

    assert left == changed
    assert {
        ImageUtils.calculate_hash_from_bytes(data) for data in changed.values()
    } <= shas
    assert not list(watch.iterdir())


@pytest.mark.parametrize("flush_fails", [False, True])
def test_delete_after_import_removes_a_file_only_once_its_copy_is_on_disk(
    tmp_path, monkeypatch, flush_fails
):
    """Delete after import removes a watched file the library has just copied.
    A copy still only in memory is lost to a power cut, and the file with it.
    Wrong if the file is removed before its copy is flushed to disk, or if it is
    removed when that flush fails."""
    root = Path(os.path.realpath(tmp_path))
    watch = root / "watch"
    watch.mkdir()
    Image.new("RGB", (8, 8), color=(0, 0, 200)).save(watch / "moved.png")
    source = str(watch / "moved.png")
    copies = []
    events = []

    def hook():
        create = ImageUtils.create_picture_from_bytes
        fsync = os.fsync
        remove = watch_folder_import_task._remove_within

        def create_and_note(**kwargs):
            picture = create(**kwargs)
            copy = ImageUtils.resolve_picture_path(
                kwargs["image_root_path"], picture.file_path
            )
            with open(copy, "rb") as handle:
                info = os.fstat(handle.fileno())
            copies.append((info.st_dev, info.st_ino))
            return picture

        def note_fsync(fd):
            info = os.fstat(fd)
            events.append(("flushed", (info.st_dev, info.st_ino)))
            if flush_fails and (info.st_dev, info.st_ino) in copies:
                raise OSError("the disk refused the flush")
            fsync(fd)

        def note_remove(file_path, folder, imported):
            events.append(("removed", file_path))
            remove(file_path, folder, imported)

        monkeypatch.setattr(ImageUtils, "create_picture_from_bytes", create_and_note)
        monkeypatch.setattr(os, "fsync", note_fsync)
        monkeypatch.setattr(watch_folder_import_task, "_remove_within", note_remove)

    pictures = _run_watch_import(
        tmp_path, monkeypatch, watch, hook, delete_after_import=True
    )

    assert [pic.original_file_name for pic in pictures] == ["moved.png"]
    assert len(copies) == 1
    flushed = ("flushed", copies[0])
    if flush_fails:
        assert flushed in events
        assert ("removed", source) not in events
        assert os.path.exists(source)
    else:
        assert ("removed", source) in events
        assert flushed in events[: events.index(("removed", source))]
        assert not os.path.exists(source)


def _png(colour) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), color=colour).save(buffer, format="PNG")
    return buffer.getvalue()


def _take_in(server, folder, name, data) -> int:
    """Import one file the way the watch-folder scan does, and return its id."""
    folder.mkdir(exist_ok=True)
    (folder / name).write_bytes(data)
    result = WatchFolderImportTask(
        server.vault.db,
        [
            {
                "file_path": str(folder / name),
                "resolved_folder": os.path.realpath(folder),
                "import_source_folder": str(folder),
            }
        ],
        total_candidates=1,
    ).run()
    (picture_id,) = result["imported_picture_ids"]
    return picture_id


def _add(server, row) -> int | None:
    """Store one row and return its id, or None for a row that has none."""

    def add(session):
        session.add(row)
        session.commit()
        return getattr(row, "id", None)

    return server.vault.db.run_task(add)


def _change(server, picture_id, **fields) -> None:
    def change(session):
        picture = session.get(Picture, picture_id)
        for name, value in fields.items():
            setattr(picture, name, value)
        session.add(picture)
        session.commit()

    server.vault.db.run_task(change)


def _filing(server, picture_id) -> dict:
    """What a picture is filed as, for the tests of a run's pictures."""

    def read(session):
        picture = session.get(Picture, picture_id)
        return {
            "sets": set(
                session.exec(
                    select(PictureSetMember.set_id).where(
                        PictureSetMember.picture_id == picture_id
                    )
                )
            ),
            "projects": set(
                session.exec(
                    select(PictureProjectMember.project_id).where(
                        PictureProjectMember.picture_id == picture_id
                    )
                )
            ),
            "person": picture.pending_character_id,
            "stack": picture.stack_id,
            "source": picture.source_picture_id,
            "workflow": (picture.run_workflow_id, picture.run_workflow_version),
            "deleted": picture.deleted,
        }

    return server.vault.db.run_task(read)


_NOT_FILED = {
    "sets": set(),
    "projects": set(),
    "person": None,
    "stack": None,
    "source": None,
    "workflow": (None, None),
    "deleted": False,
}


@pytest.fixture
def watched_run(listing_server, monkeypatch, tmp_path):
    """Run a workflow on a source picture, which is in a set, into another set,
    a project, a stack and a person. ``run(outputs, meanwhile)`` hands the poller
    *outputs*, bytes by the file name ComfyUI saved them under, once *meanwhile*
    has been called, which is after the run began."""
    server, _client = listing_server
    source_set_id, set_id, project_id, person_id, stack_id = (
        _add(server, row)
        for row in (
            PictureSet(name="the source's"),
            PictureSet(name="asked for"),
            Project(name=f"asked for {tmp_path.name}"),
            Character(name="the LoRA's person"),
            PictureStack(),
        )
    )
    colour = list(os.urandom(3))

    def png(offset) -> bytes:
        return _png((colour[0], colour[1], (colour[2] + offset) % 256))

    source_id = _take_in(server, tmp_path / "own", "source.png", png(0))
    _change(server, source_id, stack_id=stack_id, stack_position=0)
    _add(server, PictureSetMember(set_id=source_set_id, picture_id=source_id))
    detailed, events = [], []
    real_notify = server.vault.notify

    def notify(kind, data=None):
        events.append((kind, data))
        return real_notify(kind, data)

    monkeypatch.setattr(server.vault, "notify", notify)
    monkeypatch.setattr(
        comfyui_service.skin_detail_service,
        "then_on_outputs",
        lambda _server, _pinned, _source, ids, _spec: detailed.extend(ids),
    )

    def run(outputs, meanwhile, **kwargs):
        waiting = [meanwhile]

        def download(_base_url, entry):
            if waiting:
                waiting.pop()()
            return outputs[entry["filename"]], ".png"

        monkeypatch.setattr(
            comfyui_service,
            "_wait_for_comfyui_outputs",
            lambda *a, **k: ([{"filename": name} for name in outputs], None),
        )
        monkeypatch.setattr(comfyui_service, "_download_comfyui_image", download)
        events.clear()
        detailed.clear()
        comfyui_service._process_comfyui_outputs(
            server,
            "http://comfy",
            tmp_path.name,
            None,
            stack_id,
            source_id,
            {"set_id": set_id, "project_id": project_id},
            run_workflow_id="a" * 32,
            run_workflow_version=3,
            lora_character_ids=[person_id],
            skin_detail={"spec": True},
            **kwargs,
        )
        outcome = comfyui_service.run_outcome(tmp_path.name)
        assert outcome["status"] == "completed", outcome
        return outcome

    return SimpleNamespace(
        run=run,
        server=server,
        png=png,
        watch=tmp_path / "output",
        detailed=detailed,
        events=events,
        named=lambda kind: [data for got, data in events if got == kind],
        filed={
            "sets": {source_set_id, set_id},
            "projects": {project_id},
            "person": person_id,
            "stack": stack_id,
            "source": source_id,
            "workflow": ("a" * 32, 3),
            "deleted": False,
        },
    )


@pytest.mark.parametrize(
    "name", ["early.png", "early__stack_{stack}__src_{source}.png"]
)
def test_a_runs_picture_the_watch_folder_took_in_first_is_filed_with_the_run(
    watched_run, name
):
    """ComfyUI lists a prompt's files when the whole prompt is done, so a
    watched output folder can import an early one before the run's poller. Wrong
    if that picture misses the set, project, person, source, stack or skin
    detail the run was given, the run does not count it as its own, or a tab
    that already shows it is not told to read its view again."""
    w = watched_run
    name = name.format(**w.filed)
    taken = []
    outcome = w.run(
        {name: w.png(1), "last.png": w.png(2)},
        lambda: taken.append(_take_in(w.server, w.watch, name, w.png(1))),
    )

    early, last = outcome["picture_ids"]
    assert [early] == taken
    assert _filing(w.server, early) == w.filed
    assert _filing(w.server, last) == w.filed
    assert w.detailed == [early, last]
    assert outcome["message"] is None, "the run's own picture is no duplicate"
    (event,) = w.named(EventType.PICTURE_IMPORTED)
    assert event["ids"] == [early, last]
    # A tab skips an import event's picture it already shows. These fields make
    # it read its view again, as after a stack edit.
    (changed,) = w.named(EventType.CHANGED_PICTURES)
    assert changed == {
        "picture_ids": [early],
        "source": "ui",
        "change_kind": "updated",
        "fields": ["stack_count", "stack_id"],
    }


def test_a_run_lists_its_pictures_in_the_order_it_saved_them(watched_run):
    """A caller takes a run's last picture as its result, and only the folder
    that one is saved to may be watched. Wrong if the picture the watched folder
    took in first is listed before one the run saved earlier."""
    w = watched_run
    taken = []
    outcome = w.run(
        {"first.png": w.png(1), "last.png": w.png(2)},
        lambda: taken.append(_take_in(w.server, w.watch, "last.png", w.png(2))),
    )

    first, last = outcome["picture_ids"]
    assert [last] == taken
    assert w.detailed == [first, last]
    (event,) = w.named(EventType.PICTURE_IMPORTED)
    assert event["ids"] == [first, last]


@pytest.mark.parametrize("hold", [False, True])
def test_a_run_leaves_a_picture_the_library_held_before_it_as_it_was(watched_run, hold):
    """Wrong if a run that makes a picture the library already had files it,
    announces it, or holds it in the Scrapheap."""
    w = watched_run
    older = _take_in(w.server, w.watch, "older.png", w.png(1))
    outcome = w.run({"older.png": w.png(1)}, lambda: None, hold=hold)

    assert _filing(w.server, older) == _NOT_FILED
    assert outcome["picture_ids"] == w.detailed == []
    assert "already has" in outcome["message"]
    assert not w.named(EventType.PICTURE_IMPORTED)
    assert not w.named(EventType.CHANGED_PICTURES)


@pytest.mark.parametrize("restacked", [True, False])
def test_a_run_keeps_what_its_owner_did_to_a_picture_taken_in_first(
    watched_run, restacked
):
    """Wrong if filing the picture drops the owner's own tag or set, or puts it
    back in the stack they took it out of."""
    w = watched_run
    own_set, own_stack = (
        _add(w.server, row) for row in (PictureSet(name="own"), PictureStack())
    )
    own_stack = own_stack if restacked else None

    name = "early__stack_{stack}__src_{source}.png".format(**w.filed)

    def meanwhile():
        picture_id = _take_in(w.server, w.watch, name, w.png(1))
        assert _filing(w.server, picture_id)["stack"] == w.filed["stack"]
        _change(w.server, picture_id, stack_id=own_stack, stack_position=None)
        _add(w.server, PictureSetMember(set_id=own_set, picture_id=picture_id))
        _add(w.server, Tag(tag="own tag", picture_id=picture_id))

    (picture_id,) = w.run({name: w.png(1)}, meanwhile)["picture_ids"]
    filing = _filing(w.server, picture_id)
    assert filing == {
        **w.filed,
        "sets": w.filed["sets"] | {own_set},
        "stack": own_stack,
    }
    tags = w.server.vault.db.run_task(
        lambda s: s.exec(select(Tag.tag).where(Tag.picture_id == picture_id)).all()
    )
    assert "own tag" in tags


def test_a_run_does_not_bring_back_a_picture_thrown_away_meanwhile(watched_run):
    """Wrong if a picture the watch folder took in and its owner put in the
    Scrapheap is filed, restored or imported a second time when the run ends.
    One thrown away before the run began does not stop the run from adding its
    own copy."""
    w = watched_run
    binned = {}

    def throw_away(when, data):
        binned[when] = _take_in(w.server, w.watch, f"{when}.png", data)
        w.server.vault.db.run_task(_bin, [binned[when]])

    throw_away("before", w.png(1))
    outcome = w.run(
        {"before.png": w.png(1), "during.png": w.png(2)},
        lambda: throw_away("during", w.png(2)),
    )

    (added,) = outcome["picture_ids"]
    assert added not in binned.values()
    assert _filing(w.server, added) == w.filed
    for picture_id in binned.values():
        assert _filing(w.server, picture_id) == {**_NOT_FILED, "deleted": True}
    data = w.png(2)
    copies = w.server.vault.db.run_task(
        lambda s: s.exec(
            select(Picture.id).where(
                Picture.pixel_sha == ImageUtils.calculate_hash_from_bytes(data)
            )
        ).all()
    )
    assert copies == [binned["during"]]


@pytest.mark.parametrize("hold", [False, True])
@pytest.mark.parametrize("came_in", ["by its run", "by its file", "by upload"])
def test_a_run_leaves_a_picture_another_run_made_meanwhile_as_it_was(
    watched_run, hold, came_in
):
    """Two runs can make the same bytes at the same time. Wrong if the second
    one files, announces or puts in the Scrapheap the picture of the first,
    whether that run imported it, a folder took in its file, or it was uploaded
    under a name the second run used too."""
    w = watched_run
    others = []

    def meanwhile():
        if came_in == "by its run":
            new_ids, _duplicates = comfyui_service._import_comfyui_outputs(
                w.server, [(w.png(1), ".png")]
            )
            others.extend(new_ids)
            return
        name = "other.png" if came_in == "by its file" else "mine.png"
        others.append(_take_in(w.server, w.watch, name, w.png(1)))
        if came_in == "by upload":
            _change(w.server, others[0], import_source_folder=None)

    outcome = w.run({"mine.png": w.png(1)}, meanwhile, hold=hold)

    (other,) = others
    assert _filing(w.server, other) == _NOT_FILED
    assert outcome["picture_ids"] == w.detailed == []
    assert not w.named(EventType.PICTURE_IMPORTED)
    assert not w.named(EventType.CHANGED_PICTURES)


def test_a_run_adds_its_own_copy_of_a_picture_another_run_holds(watched_run):
    """Wrong if a picture that another run made meanwhile, and that waits in the
    Scrapheap, keeps this run from adding its own."""
    w = watched_run
    held = []

    def meanwhile():
        new_ids, _duplicates = comfyui_service._import_comfyui_outputs(
            w.server, [(w.png(1), ".png")]
        )
        held.extend(new_ids)
        w.server.vault.db.run_task(_bin, new_ids)

    (added,) = w.run({"mine.png": w.png(1)}, meanwhile)["picture_ids"]
    assert added not in held
    assert _filing(w.server, added) == w.filed
    assert _filing(w.server, held[0]) == {**_NOT_FILED, "deleted": True}


@pytest.mark.parametrize("in_reference_folder", [False, True])
def test_a_held_run_holds_a_picture_the_watch_folder_took_in_first(
    watched_run, tmp_path, in_reference_folder
):
    """A held run's pictures wait in the Scrapheap. Wrong if the one a watched
    folder took in first stays in the library, or is missing from the run. The
    owner's own file in a reference folder is not put in the Scrapheap, which
    would delete it when it is emptied."""
    w = watched_run
    taken = []

    def meanwhile():
        taken.append(_take_in(w.server, w.watch, "early.png", w.png(1)))
        if in_reference_folder:
            folder = ReferenceFolder(folder=str(tmp_path / "reference"))
            _change(
                w.server,
                taken[0],
                reference_folder_id=_add(w.server, folder),
                import_source_folder=None,
            )

    outcome = w.run({"early.png": w.png(1)}, meanwhile, hold=True)
    assert outcome["picture_ids"] == taken
    assert _filing(w.server, taken[0])["deleted"] is not in_reference_folder
    changed = [
        (data["picture_ids"], data["change_kind"])
        for data in w.named(EventType.CHANGED_PICTURES)
    ]
    announced = [data["ids"] for data in w.named(EventType.PICTURE_IMPORTED)]
    assert changed == [(taken, "updated" if in_reference_folder else "removed")]
    assert announced == ([taken] if in_reference_folder else [])
