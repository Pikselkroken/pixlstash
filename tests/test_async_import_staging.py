"""Tests for the async streaming-staging import (#459).

Covers the two-phase flow end to end:

* Phase A (unsafe window): open a staging session, stream files into it.
* Phase B (safe window): commit hands off to a background ``PictureImportTask``
  on the shared task runner; progress is polled via the staging status endpoint.

Also covers both authz directions on the owner-only mutating routes: a READ
scoped token is denied (403) and the owner is allowed (200 / works) - over-blocking
the owner would be its own regression.
"""

import asyncio
import errno
import functools
import io
import logging
import os
import queue
import tempfile
import threading
import time
import zipfile

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from PIL import Image
from sqlmodel import select

from pixlstash.db_models import (
    Character,
    Face,
    Picture,
    PictureProjectMember,
    PictureSet,
    PictureSetMember,
    PictureStack,
    Tag,
)
from pixlstash.db_models.tag import TAG_PENDING_SENTINEL
from pixlstash.event_types import EventType
from pixlstash.routes.pictures import _import as import_routes
from pixlstash.routes.pictures._helpers import _create_picture_imports
from pixlstash.server import Server
from pixlstash.services import model_mover
from pixlstash.services.library_settings_service import set_caption_sync
from pixlstash.services.library_switch_service import LibrarySwitchError
from pixlstash.tasks import TaskType
from pixlstash.tasks import picture_import_task
from pixlstash.tasks.missing_face_extraction_finder import MissingFaceExtractionFinder
from pixlstash.tasks.reference_folder_scan_task import _ROOT_SETTLE_S
from pixlstash.utils import atomic_write
from pixlstash.utils.image_processing import image_utils
from pixlstash.utils.image_processing.image_utils import ImageUtils
from tests.authz_guard import no_spa_fallback  # noqa: F401
from tests.utils import upload_pictures_and_wait, wait_for_import_task

API = "/api/v1"

# The SPA catch-all answers unmatched GETs with 200, so a wrong URL can make a
# positive assertion vacuous. See tests/authz_guard.py.
pytestmark = pytest.mark.usefixtures("no_spa_fallback")


def _png_bytes(color=(100, 149, 237)) -> bytes:
    img = Image.new("RGB", (48, 48), color=color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_set(srv, name="drop-set") -> int:
    def _do(session):
        s = PictureSet(name=name)
        session.add(s)
        session.commit()
        session.refresh(s)
        return s.id

    return srv.vault.db.run_task(_do)


def _make_character(srv, name="drop-char") -> int:
    def _do(session):
        c = Character(name=name)
        session.add(c)
        session.commit()
        session.refresh(c)
        return c.id

    return srv.vault.db.run_task(_do)


def _set_member_ids(srv, set_id) -> set:
    return set(
        srv.vault.db.run_task(
            lambda s: [
                m.picture_id
                for m in s.exec(
                    select(PictureSetMember).where(PictureSetMember.set_id == set_id)
                ).all()
            ]
        )
    )


def _tags_for(srv, picture_id) -> set:
    return set(
        srv.vault.db.run_task(
            lambda s: [
                t.tag
                for t in s.exec(select(Tag).where(Tag.picture_id == picture_id)).all()
            ]
        )
    )


def _read_captions(srv, *, tagger_adds_to_captions=False):
    """Switch the library's caption tags on, the opt-in every import that
    reads a ``.txt`` now needs. Holds the tagger off, so a pending-tag
    sentinel a test looks for is not consumed under it. The suffix is named,
    because the root scan stores ``_tags.txt`` over an unset one once the
    library holds a picture, and a second import would then skip its ``.txt``."""
    srv.vault._planner_work_finders.pop(TaskType.TAGGER, None)
    srv.vault._work_planner.detach_finders((TaskType.TAGGER,))
    set_caption_sync(
        srv.vault.db,
        sync_tags=True,
        tags_suffix=".txt",
        tagger_adds_to_captions=tagger_adds_to_captions,
    )


@pytest.fixture
def owner_server():
    """A fresh Server with a claimed owner account and an authed client."""
    with tempfile.TemporaryDirectory() as tmp:
        config_path = os.path.join(tmp, "server-config.json")
        with Server(config_path) as srv:
            client = TestClient(srv.api, raise_server_exceptions=True)
            r = client.post(
                f"{API}/login",
                json={"username": "owner", "password": "example-owner-password"},
            )
            assert r.status_code == 200, r.text
            yield srv, client


def _wait_for_stage(client, staging_id, target=("completed", "failed"), timeout_s=30):
    """Poll the staging status until it reaches a terminal stage."""
    deadline = time.time() + timeout_s
    last = None
    while time.time() < deadline:
        r = client.get(f"{API}/pictures/import/staging/{staging_id}/status")
        assert r.status_code == 200, r.text
        last = r.json()
        if last["stage"] in target:
            return last
        time.sleep(0.1)
    raise AssertionError(f"Staging {staging_id} did not reach {target}: {last}")


def _wait_for_import(client, task_id, timeout_s=30):
    """Poll a one-shot import until it ends; it must end as completed."""
    deadline = time.time() + timeout_s
    last = None
    while time.time() < deadline:
        r = client.get(f"{API}/pictures/import/status", params={"task_id": task_id})
        last = r.json()
        if last.get("status") in ("completed", "failed"):
            break
        time.sleep(0.1)
    assert last.get("status") == "completed", last


def test_staging_import_happy_path(owner_server):
    """Open → stream one file → commit → the background task imports it."""
    _srv, client = owner_server

    r = client.post(f"{API}/pictures/import/staging", json={"total_files": 1})
    assert r.status_code == 200, r.text
    staging_id = r.json()["staging_id"]
    assert r.json()["safe_threshold"] == 1

    r = client.post(
        f"{API}/pictures/import/staging/{staging_id}/files",
        files=[("file", ("photo.png", _png_bytes(), "image/png"))],
    )
    assert r.status_code == 200, r.text
    assert r.json()["staged"] == 1
    assert r.json()["received"] == ["photo.png"]

    r = client.post(f"{API}/pictures/import/staging/{staging_id}/commit")
    assert r.status_code == 200, r.text
    assert r.json()["staged_count"] == 1
    assert r.json()["task_id"]

    status = _wait_for_stage(client, staging_id, target=("completed",))
    assert status["stage"] == "completed", status
    assert status["imported_count"] == 1
    assert status["duplicate_count"] == 0

    # The picture is really in the vault, and the staging dir is cleaned up.
    r = client.get(f"{API}/pictures")
    assert r.status_code == 200
    assert len(r.json()) == 1
    staging_dir = os.path.join(_srv.vault.image_root, ".staging", staging_id)
    assert not os.path.isdir(staging_dir), "Staging dir must be removed after import"


def test_a_staged_file_is_moved_into_the_library_so_no_second_copy_needs_room(
    owner_server, monkeypatch
):
    """A volume with room for the staged files once takes the commit, and the
    library file is the staged file itself, moved rather than copied. It gets a
    fresh modification time, so the library root scan leaves it to the import
    however long ago it was staged."""
    srv, client = owner_server
    r = client.post(f"{API}/pictures/import/staging", json={"total_files": 1})
    assert r.status_code == 200, r.text
    staging_id = r.json()["staging_id"]
    r = client.post(
        f"{API}/pictures/import/staging/{staging_id}/files",
        files=[("file", ("moved-in.png", _png_bytes((223, 101, 17)), "image/png"))],
    )
    assert r.status_code == 200, r.text
    (entry,) = srv.staging_sessions[staging_id]["staged_files"]
    staged_long_ago = time.time() - 2 * _ROOT_SETTLE_S
    os.utime(entry["file_path"], (staged_long_ago, staged_long_ago))
    staged = os.stat(entry["file_path"])
    real_disk_usage = import_routes.shutil.disk_usage

    def room_for_one_copy(path):
        usage = real_disk_usage(path)
        if path != srv.vault.image_root:
            return usage
        return usage._replace(free=staged.st_size)

    with monkeypatch.context() as patch:
        patch.setattr(import_routes.shutil, "disk_usage", room_for_one_copy)
        r = client.post(f"{API}/pictures/import/staging/{staging_id}/commit")
    assert r.status_code == 200, r.text
    _wait_for_stage(client, staging_id, target=("completed",))

    (file_path,) = srv.vault.db.run_task(
        lambda s: s.exec(
            select(Picture.file_path).where(
                Picture.original_file_name == "moved-in.png"
            )
        ).all()
    )
    published = os.stat(os.path.join(srv.vault.image_root, *file_path.split("/")))
    assert (published.st_dev, published.st_ino) == (staged.st_dev, staged.st_ino)
    assert time.time() - published.st_mtime < _ROOT_SETTLE_S


def test_a_file_staged_on_another_filesystem_than_its_folder_is_written_out(
    tmp_path, monkeypatch
):
    """A layout folder can be a mount inside the library root, and a rename
    cannot cross into it: the picture is written there from its bytes."""
    staged = tmp_path / "staged.png"
    staged.write_bytes(_png_bytes((40, 160, 90)))
    library = tmp_path / "library"
    library.mkdir()
    real_replace = os.replace

    def no_rename_across_the_mount(src, dst, *args, **kwargs):
        if os.fspath(src) == str(staged):
            raise OSError(errno.EXDEV, "Invalid cross-device link", os.fspath(src))
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(model_mover, "same_device", lambda *_: False)
    monkeypatch.setattr(os, "replace", no_rename_across_the_mount)
    pic = ImageUtils.create_picture_from_file(
        str(library), str(staged), move_source=True
    )

    assert (library / pic.file_path).read_bytes() == staged.read_bytes()


@pytest.mark.parametrize("move", [True, False])
def test_a_failed_write_or_rename_leaves_no_claimed_file_behind(
    tmp_path, monkeypatch, move
):
    """A rename refused at the last step (a bind mount of the same drive, a
    virus scan holding the file) or a failed write raises, and the name it
    claimed is gone: no empty file stays in the library."""
    staged = tmp_path / "staged.png"
    staged.write_bytes(_png_bytes((90, 40, 160)))
    library = tmp_path / "library"
    library.mkdir()
    monkeypatch.setattr(model_mover, "same_device", lambda *_: move)

    def refused(*_args, **_kwargs):
        raise PermissionError(errno.EACCES, "held by another program")

    real_open = open

    def claim_that_cannot_be_written(path, mode="r", *args, **kwargs):
        handle = real_open(path, mode, *args, **kwargs)
        if mode == "xb":
            handle.write = refused
        return handle

    if move:
        monkeypatch.setattr(os, "replace", refused)
    else:
        monkeypatch.setattr(
            image_utils, "open", claim_that_cannot_be_written, raising=False
        )
    with pytest.raises(PermissionError):
        ImageUtils.create_picture_from_file(str(library), str(staged), move_source=True)

    assert os.listdir(library) == []
    assert staged.exists()


def _replace_held_for(monkeypatch, refusals):
    """Make ``os.replace`` refuse its first *refusals* calls as Windows does
    while a virus scanner holds the file, and turn on the Windows retry."""
    real_replace = os.replace
    calls = []

    def held_then_free(src, dst, *args, **kwargs):
        calls.append((os.fspath(src), os.fspath(dst)))
        if len(calls) <= refusals:
            raise PermissionError(errno.EACCES, "Access is denied", os.fspath(src))
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", held_then_free)
    monkeypatch.setattr(atomic_write, "_REPLACE_WAITS_OUT_LOCKS", True)
    monkeypatch.setattr(atomic_write.time, "sleep", lambda _s: None)
    return calls


def test_a_staged_file_held_for_a_moment_on_windows_still_imports(
    tmp_path, monkeypatch, caplog
):
    """A scanner opening the staged file just as the import moves it in makes
    Windows refuse the rename once; the import waits and moves it in."""
    staged = tmp_path / "staged.png"
    data = _png_bytes((120, 30, 200))
    staged.write_bytes(data)
    library = tmp_path / "library"
    library.mkdir()
    monkeypatch.setattr(model_mover, "same_device", lambda *_: True)
    calls = _replace_held_for(monkeypatch, refusals=1)

    with caplog.at_level(logging.WARNING, logger=atomic_write.logger.name):
        pic = ImageUtils.create_picture_from_file(
            str(library), str(staged), move_source=True
        )

    assert (library / pic.file_path).read_bytes() == data
    assert not staged.exists()
    assert calls[:2] == [(str(staged), str(library / pic.file_path))] * 2
    assert any(
        "attempt 1 of" in r.getMessage() and str(staged) in r.getMessage()
        for r in caplog.records
    )


def test_a_file_held_past_every_retry_still_fails(tmp_path, monkeypatch):
    """The wait is bounded: a file that stays held raises the original error,
    after a few attempts, and the import leaves no claimed name behind."""
    staged = tmp_path / "staged.png"
    staged.write_bytes(_png_bytes((200, 120, 30)))
    library = tmp_path / "library"
    library.mkdir()
    monkeypatch.setattr(model_mover, "same_device", lambda *_: True)
    calls = _replace_held_for(monkeypatch, refusals=100)

    with pytest.raises(PermissionError, match="Access is denied"):
        ImageUtils.create_picture_from_file(str(library), str(staged), move_source=True)

    assert len(calls) == len(atomic_write._REPLACE_RETRY_DELAYS_S) + 1
    assert os.listdir(library) == []
    assert staged.exists()


def test_a_thumbnail_held_for_a_moment_on_windows_is_still_written(
    tmp_path, monkeypatch
):
    """The thumbnail's temp file goes through the same wait."""
    _replace_held_for(monkeypatch, refusals=1)

    written = ImageUtils.write_thumbnail_bytes(str(tmp_path), "a.png", b"webp")

    assert written is not None
    with open(written, "rb") as handle:
        assert handle.read() == b"webp"


def test_a_staged_link_is_written_out_not_moved_in_as_a_link(tmp_path):
    """A link in the staging folder is read through, as a copy did, so the
    library gets the picture and not a link to it."""
    target = tmp_path / "target.png"
    target.write_bytes(_png_bytes((10, 200, 30)))
    staged = tmp_path / "staged.png"
    try:
        staged.symlink_to(target)
    except OSError as exc:
        pytest.skip(f"cannot create a symlink here: {exc}")
    library = tmp_path / "library"
    library.mkdir()

    pic = ImageUtils.create_picture_from_file(
        str(library), str(staged), move_source=True
    )

    published = library / pic.file_path
    assert not published.is_symlink()
    assert published.read_bytes() == target.read_bytes()


def test_staging_import_dedupes_identical_files(owner_server):
    """Two byte-identical staged files import once; the second is a duplicate.

    Each file is streamed with the client's own ``key``, and the status names
    every file's outcome by that key (#2512), so the grid can mark the tile
    that turned out to be a duplicate rather than report a total at the end.
    """
    _srv, client = owner_server
    data = _png_bytes(color=(10, 200, 30))

    r = client.post(f"{API}/pictures/import/staging", json={})
    staging_id = r.json()["staging_id"]

    r = client.post(
        f"{API}/pictures/import/staging/{staging_id}/files",
        files=[
            ("file", ("a.png", data, "image/png")),
            ("file", ("b.png", data, "image/png")),
        ],
        data={"key": ["tile-a", "tile-b"]},
    )
    assert r.status_code == 200, r.text
    assert r.json()["staged"] == 2

    r = client.post(f"{API}/pictures/import/staging/{staging_id}/commit")
    assert r.status_code == 200, r.text

    status = _wait_for_stage(client, staging_id, target=("completed",))
    assert status["imported_count"] == 1, status
    assert status["duplicate_count"] == 1, status
    assert status["outcomes"] == [
        {"key": "tile-a", "outcome": "new", "picture_id": None},
        {"key": "tile-b", "outcome": "duplicate", "picture_id": None},
    ], status

    # The caller asks only for what it has not seen yet.
    r = client.get(
        f"{API}/pictures/import/staging/{staging_id}/status",
        params={"outcomes_from": 1},
    )
    assert r.status_code == 200, r.text
    assert [o["key"] for o in r.json()["outcomes"]] == ["tile-b"]

    # A second import of the same content is a duplicate OF that picture, and
    # says which one, so the tile can link to it.
    picture_id = _only_picture_id(_srv)
    r = client.post(f"{API}/pictures/import/staging", json={})
    again_id = r.json()["staging_id"]
    r = client.post(
        f"{API}/pictures/import/staging/{again_id}/files",
        files=[("file", ("c.png", data, "image/png"))],
        data={"key": ["tile-c"]},
    )
    assert r.status_code == 200, r.text
    r = client.post(f"{API}/pictures/import/staging/{again_id}/commit")
    assert r.status_code == 200, r.text
    status = _wait_for_stage(client, again_id, target=("completed",))
    assert status["outcomes"] == [
        {"key": "tile-c", "outcome": "duplicate", "picture_id": picture_id},
    ], status

    imported = _srv.vault.db.run_task(lambda s: s.query(Picture).count())
    assert imported == 1


def test_staging_files_rejects_unsupported_extension(owner_server):
    """A non-media file is skipped and reported, not staged."""
    _srv, client = owner_server
    r = client.post(f"{API}/pictures/import/staging", json={})
    staging_id = r.json()["staging_id"]

    r = client.post(
        f"{API}/pictures/import/staging/{staging_id}/files",
        files=[("file", ("notes.exe", b"nope", "application/octet-stream"))],
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["staged"] == 0
    assert body["skipped"] == ["notes.exe"]

    # Committing an empty session is a 400.
    r = client.post(f"{API}/pictures/import/staging/{staging_id}/commit")
    assert r.status_code == 400, r.text


def test_staging_cancel_discards_without_importing(owner_server):
    """Cancelling before commit removes the staged files and imports nothing."""
    _srv, client = owner_server
    r = client.post(f"{API}/pictures/import/staging", json={})
    staging_id = r.json()["staging_id"]
    staging_dir = os.path.join(_srv.vault.image_root, ".staging", staging_id)

    client.post(
        f"{API}/pictures/import/staging/{staging_id}/files",
        files=[("file", ("x.png", _png_bytes(), "image/png"))],
    )
    assert os.path.isdir(staging_dir)

    r = client.delete(f"{API}/pictures/import/staging/{staging_id}")
    assert r.status_code == 200, r.text
    assert r.json()["stage"] == "cancelled"
    assert not os.path.isdir(staging_dir), "Cancel must remove the staging dir"

    # Session is gone (404), and no pictures were imported.
    r = client.get(f"{API}/pictures/import/staging/{staging_id}/status")
    assert r.status_code == 404
    assert client.get(f"{API}/pictures").json() == []


def test_staging_cancel_after_commit_keeps_what_already_arrived(
    owner_server, monkeypatch
):
    """Cancelling a committed import stops it; what it brought in stays."""
    srv, client = owner_server
    reached = threading.Event()
    release = threading.Event()
    real_hash = ImageUtils.calculate_hash_from_file_path
    calls = []

    def held_hash(file_path):
        # Hold the task on its second file until the test has cancelled.
        calls.append(file_path)
        if len(calls) == 2:
            reached.set()
            assert release.wait(10), "the test never released the import"
        return real_hash(file_path)

    monkeypatch.setattr(
        ImageUtils, "calculate_hash_from_file_path", staticmethod(held_hash)
    )

    r = client.post(f"{API}/pictures/import/staging", json={})
    staging_id = r.json()["staging_id"]
    colors = [(200, 10, 10), (10, 200, 10), (10, 10, 200), (200, 200, 10)]
    r = client.post(
        f"{API}/pictures/import/staging/{staging_id}/files",
        files=[
            ("file", (f"p{i}.png", _png_bytes(color), "image/png"))
            for i, color in enumerate(colors)
        ],
    )
    assert r.json()["staged"] == 4, r.text
    r = client.post(f"{API}/pictures/import/staging/{staging_id}/commit")
    assert r.status_code == 200, r.text
    assert reached.wait(10), "the import never reached its second file"

    r = client.delete(f"{API}/pictures/import/staging/{staging_id}")
    assert r.status_code == 200, r.text
    assert r.json()["stage"] == "importing"
    release.set()

    status = _wait_for_stage(client, staging_id, target=("completed", "failed"))
    assert status["stage"] == "completed", status
    # The file being hashed when the cancel came finishes; the rest never start.
    assert status["imported_count"] == 2, status
    assert status["cancelled_count"] == 2, status
    assert len(client.get(f"{API}/pictures").json()) == 2
    staging_dir = os.path.join(srv.vault.image_root, ".staging", staging_id)
    assert not os.path.isdir(staging_dir), "the dropped files must not linger"

    # A finished import has nothing left to cancel.
    r = client.delete(f"{API}/pictures/import/staging/{staging_id}")
    assert r.status_code == 409, r.text


def test_staging_cancel_after_the_import_ended_is_refused_unpolled(owner_server):
    """An import that already ended has nothing to stop, even before a poll."""
    srv, client = owner_server
    r = client.post(f"{API}/pictures/import/staging", json={})
    staging_id = r.json()["staging_id"]
    client.post(
        f"{API}/pictures/import/staging/{staging_id}/files",
        files=[("file", ("x.png", _png_bytes(), "image/png"))],
    )
    r = client.post(f"{API}/pictures/import/staging/{staging_id}/commit")
    assert r.status_code == 200, r.text
    task = srv.staging_sessions[staging_id]["task"]
    assert task._done_event.wait(30), "the import never finished"

    r = client.delete(f"{API}/pictures/import/staging/{staging_id}")
    assert r.status_code == 409, r.text
    assert _wait_for_stage(client, staging_id)["imported_count"] == 1


def test_an_upload_import_cancelled_while_queued_gives_the_library_back(
    owner_server, monkeypatch
):
    """A queued import cancelled before it runs, as a full restore drains the
    queue, still gives back the library lease its commit took."""
    srv, client = owner_server
    runner = srv.vault._task_runner
    # A queue no worker reads, so the committed import stays queued.
    monkeypatch.setattr(runner, "_queue", queue.PriorityQueue())
    staging_id = client.post(f"{API}/pictures/import/staging", json={}).json()[
        "staging_id"
    ]
    client.post(
        f"{API}/pictures/import/staging/{staging_id}/files",
        files=[("file", ("x.png", _png_bytes(), "image/png"))],
    )
    r = client.post(f"{API}/pictures/import/staging/{staging_id}/commit")
    assert r.status_code == 200, r.text
    coordinator = srv.library_coordinator
    assert coordinator._readers.get(coordinator.generation, 0) == 1

    runner.cancel_pending_tasks()
    assert srv.staging_sessions[staging_id]["task"].status.value == "cancelled"
    assert coordinator._readers.get(coordinator.generation, 0) == 0


def test_commit_that_fails_to_submit_leaves_the_session_staging(
    owner_server, monkeypatch
):
    """A submit that raises puts the session back, so it can be cancelled."""
    srv, client = owner_server
    staging_id = client.post(f"{API}/pictures/import/staging", json={}).json()[
        "staging_id"
    ]
    client.post(
        f"{API}/pictures/import/staging/{staging_id}/files",
        files=[("file", ("x.png", _png_bytes(), "image/png"))],
    )

    def broken_submit(task):
        raise RuntimeError("test-runner refused the task")

    monkeypatch.setattr(srv.vault, "submit_task", broken_submit)
    failing = TestClient(srv.api, raise_server_exceptions=False)
    failing.cookies = client.cookies
    r = failing.post(f"{API}/pictures/import/staging/{staging_id}/commit")
    assert r.status_code == 500, r.text

    session = srv.staging_sessions[staging_id]
    assert session["stage"] == "staging"
    assert session["task"] is None
    # The library lease the commit took for the import is given back.
    coordinator = srv.library_coordinator
    assert coordinator._readers.get(coordinator.generation, 0) == 0
    r = client.delete(f"{API}/pictures/import/staging/{staging_id}")
    assert r.json()["stage"] == "cancelled", r.text


def test_a_commit_still_checking_reads_committing_and_keeps_its_files(
    owner_server, monkeypatch
):
    """A client whose commit got no answer cannot take a slow one for one that
    never started; once the commit is refused the status says why and the
    session can be cancelled."""
    srv, client = owner_server
    staging_id = client.post(f"{API}/pictures/import/staging", json={}).json()[
        "staging_id"
    ]
    client.post(
        f"{API}/pictures/import/staging/{staging_id}/files",
        files=[("file", ("x.png", _png_bytes(), "image/png"))],
    )
    staging_dir = os.path.join(srv.vault.image_root, ".staging", staging_id)
    reached = threading.Event()
    release = threading.Event()

    def slow_refusal(_task_type):
        reached.set()
        assert release.wait(10), "the test never released the commit"
        return "test-face worker down"

    monkeypatch.setattr(srv.vault, "worker_unavailable_reason", slow_refusal)
    answers = []
    committer = threading.Thread(
        target=lambda: answers.append(
            client.post(f"{API}/pictures/import/staging/{staging_id}/commit")
        )
    )
    committer.start()
    try:
        assert reached.wait(10), "the commit never reached its checks"
        r = client.get(f"{API}/pictures/import/staging/{staging_id}/status")
        assert r.json()["stage"] == "committing", r.text
        r = client.delete(f"{API}/pictures/import/staging/{staging_id}")
        assert r.status_code == 409, r.text
        assert os.path.isdir(staging_dir)
    finally:
        release.set()
        committer.join(30)

    assert answers[0].status_code == 400, answers[0].text
    r = client.get(f"{API}/pictures/import/staging/{staging_id}/status")
    assert r.json()["stage"] == "staging", r.text
    assert r.json()["error"] == "Cannot import: test-face worker down.", r.text
    r = client.delete(f"{API}/pictures/import/staging/{staging_id}")
    assert r.json()["stage"] == "cancelled", r.text


def test_a_commit_that_fails_after_a_refusal_gives_no_old_reason(
    owner_server, monkeypatch
):
    """A refusal's reason is that commit's: when the next commit fails without
    a refusal, the status does not give the old reason."""
    srv, client = owner_server
    staging_id = client.post(f"{API}/pictures/import/staging", json={}).json()[
        "staging_id"
    ]
    client.post(
        f"{API}/pictures/import/staging/{staging_id}/files",
        files=[("file", ("x.png", _png_bytes(), "image/png"))],
    )
    worker_unavailable_reason = srv.vault.worker_unavailable_reason
    monkeypatch.setattr(
        srv.vault, "worker_unavailable_reason", lambda _: "test-face worker down"
    )
    r = client.post(f"{API}/pictures/import/staging/{staging_id}/commit")
    assert r.status_code == 400, r.text

    def broken_submit(task):
        raise RuntimeError("test-runner refused the task")

    monkeypatch.setattr(
        srv.vault, "worker_unavailable_reason", worker_unavailable_reason
    )
    monkeypatch.setattr(srv.vault, "submit_task", broken_submit)
    failing = TestClient(srv.api, raise_server_exceptions=False)
    failing.cookies = client.cookies
    r = failing.post(f"{API}/pictures/import/staging/{staging_id}/commit")
    assert r.status_code == 500, r.text

    r = client.get(f"{API}/pictures/import/staging/{staging_id}/status")
    assert r.json()["stage"] == "staging", r.text
    assert r.json()["error"] is None, r.text
    r = client.delete(f"{API}/pictures/import/staging/{staging_id}")
    assert r.json()["stage"] == "cancelled", r.text


def test_staging_status_unknown_session_404(owner_server):
    _srv, client = owner_server
    r = client.get(f"{API}/pictures/import/staging/does-not-exist/status")
    assert r.status_code == 404


# ---------------------------------------------------------------------------
# Authz - both directions on the owner-only mutating routes
# ---------------------------------------------------------------------------


def _read_token(client) -> str:
    r = client.post(
        f"{API}/users/me/token",
        json={"description": "read", "scope": "READ"},
    )
    assert r.status_code == 200, r.text
    return r.json()["token"]


def test_staging_open_denied_for_read_token_allowed_for_owner(owner_server):
    """Out-of-scope (READ token) → 403; in-scope (owner) → 200 (not over-blocked)."""
    _srv, owner = owner_server
    token = _read_token(owner)

    scoped = TestClient(_srv.api, raise_server_exceptions=True)
    r = scoped.post(
        f"{API}/pictures/import/staging",
        json={},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r.status_code == 403, (
        f"READ token must not open a staging session, got {r.status_code}: {r.text}"
    )

    # The owner is not over-blocked.
    r = owner.post(f"{API}/pictures/import/staging", json={})
    assert r.status_code == 200, r.text


def test_staging_files_and_commit_denied_for_read_token(owner_server):
    """READ token is blocked from streaming into and committing a session."""
    _srv, owner = owner_server
    token = _read_token(owner)
    auth = {"Authorization": f"Bearer {token}"}

    # Owner opens a real session (so the routes exist to attack).
    staging_id = owner.post(f"{API}/pictures/import/staging", json={}).json()[
        "staging_id"
    ]

    scoped = TestClient(_srv.api, raise_server_exceptions=True)
    r = scoped.post(
        f"{API}/pictures/import/staging/{staging_id}/files",
        files=[("file", ("x.png", _png_bytes(), "image/png"))],
        headers=auth,
    )
    assert r.status_code == 403, r.text

    r = scoped.post(f"{API}/pictures/import/staging/{staging_id}/commit", headers=auth)
    assert r.status_code == 403, r.text

    r = scoped.delete(f"{API}/pictures/import/staging/{staging_id}", headers=auth)
    assert r.status_code == 403, r.text


def test_scrapheap_delete_preview_denied_for_read_token_allowed_for_owner(owner_server):
    """The delete-preview route returns per-object absolute on-disk paths, so it is
    OWNER_ONLY: a READ token → 403, the owner → 200 (empty scrapheap, not over-blocked)."""
    _srv, owner = owner_server
    token = _read_token(owner)

    scoped = TestClient(_srv.api, raise_server_exceptions=True)
    r = scoped.post(
        f"{API}/pictures/scrapheap/delete-preview",
        json={},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r.status_code == 403, (
        f"READ token must not preview scrapheap deletions (leaks on-disk paths), "
        f"got {r.status_code}: {r.text}"
    )

    # The owner is not over-blocked - an empty scrapheap previews as zero counts.
    r = owner.post(f"{API}/pictures/scrapheap/delete-preview", json={})
    assert r.status_code == 200, r.text


# ---------------------------------------------------------------------------
# Addition 1 - server-side set / character association
# ---------------------------------------------------------------------------


def _import_one(client, open_body, filename="a.png", data=None):
    """Open → stream one image → commit → wait; return the imported picture id."""
    data = data if data is not None else _png_bytes()
    staging_id = client.post(f"{API}/pictures/import/staging", json=open_body).json()[
        "staging_id"
    ]
    r = client.post(
        f"{API}/pictures/import/staging/{staging_id}/files",
        files=[("file", (filename, data, "image/png"))],
    )
    assert r.status_code == 200, r.text
    r = client.post(f"{API}/pictures/import/staging/{staging_id}/commit")
    assert r.status_code == 200, r.text
    _wait_for_stage(client, staging_id, target=("completed",))
    return staging_id


def _only_picture_id(srv):
    return srv.vault.db.run_task(lambda s: s.exec(select(Picture.id)).first())


def test_drop_to_set_associates_imported_pictures(owner_server):
    srv, client = owner_server
    set_id = _make_set(srv)
    _import_one(client, {"set_id": set_id})
    pic_id = _only_picture_id(srv)
    assert pic_id in _set_member_ids(srv, set_id), "Imported picture must join the set"


def test_drop_to_character_sets_pending_assignment(owner_server):
    srv, client = owner_server
    character_id = _make_character(srv)
    _import_one(client, {"character_id": character_id})
    pic_id = _only_picture_id(srv)
    pending = srv.vault.db.run_task(
        lambda s: s.get(Picture, pic_id).pending_character_id
    )
    assert pending == character_id, (
        "Imported picture must carry the pending character assignment "
        "(resolved after face extraction)"
    )


def test_drop_to_set_and_character_together(owner_server):
    srv, client = owner_server
    set_id = _make_set(srv)
    character_id = _make_character(srv)
    _import_one(client, {"set_id": set_id, "character_id": character_id})
    pic_id = _only_picture_id(srv)
    assert pic_id in _set_member_ids(srv, set_id)
    assert (
        srv.vault.db.run_task(lambda s: s.get(Picture, pic_id).pending_character_id)
        == character_id
    )


def test_a_set_locked_during_the_import_gains_no_members(owner_server, monkeypatch):
    """The commit checks the lock, but the set can be locked while the files
    import: the pictures still import and stay out of the set."""
    srv, client = owner_server
    set_id = _make_set(srv)
    create_picture = ImageUtils.create_picture_from_file

    def lock_the_set_then_create(*args, **kwargs):
        def lock(session):
            session.get(PictureSet, set_id).locked = True
            session.commit()

        srv.vault.db.run_task(lock)
        return create_picture(*args, **kwargs)

    monkeypatch.setattr(
        ImageUtils, "create_picture_from_file", staticmethod(lock_the_set_then_create)
    )
    _import_one(client, {"set_id": set_id})

    imported = _only_picture_id(srv)
    assert (imported is not None, _set_member_ids(srv, set_id)) == (True, set())


@pytest.mark.parametrize(
    "one_shot, creates_with",
    [(False, "create_picture_from_file"), (True, "create_picture_from_bytes")],
)
def test_a_project_deleted_during_the_import_does_not_stop_it(
    owner_server, monkeypatch, one_shot, creates_with
):
    """The project is checked before the files are read, but it can be deleted
    while they import: every picture is still imported, outside the project."""
    srv, client = owner_server
    project_id = srv.vault.db.run_task(_make_project)
    create_picture = getattr(ImageUtils, creates_with)
    deletions = []

    def delete_the_project_then_create(*args, **kwargs):
        if not deletions:
            deletions.append(client.delete(f"{API}/projects/{project_id}").status_code)
        return create_picture(*args, **kwargs)

    monkeypatch.setattr(
        ImageUtils, creates_with, staticmethod(delete_the_project_then_create)
    )
    # One database write per picture, so that files are left when it is gone.
    monkeypatch.setattr(picture_import_task, "_INSERT_BATCH", 1)
    files = [
        ("file", (f"p{n}.png", _png_bytes((n, n, 90)), "image/png")) for n in range(3)
    ]
    if one_shot:
        r = client.post(
            f"{API}/pictures/import",
            files=files,
            data={"project_id": str(project_id)},
        )
        assert r.status_code == 200, r.text
        _wait_for_import(client, r.json()["task_id"])
    else:
        staging = f"{API}/pictures/import/staging"
        r = client.post(staging, json={"project_id": project_id})
        staging = f"{staging}/{r.json()['staging_id']}"
        assert client.post(f"{staging}/files", files=files).status_code == 200
        assert client.post(f"{staging}/commit").status_code == 200
        status = _wait_for_stage(client, r.json()["staging_id"])
        assert status["stage"] == "completed", status

    assert deletions == [200]
    projects = srv.vault.db.run_task(lambda s: s.exec(select(Picture.project_id)).all())
    assert projects == [None] * 3


def test_project_id_still_associates(owner_server):
    srv, client = owner_server
    project_id = srv.vault.db.run_task(_make_project)
    _import_one(client, {"project_id": project_id})
    pic_id = _only_picture_id(srv)
    assert (
        srv.vault.db.run_task(lambda s: s.get(Picture, pic_id).project_id) == project_id
    )


def _picture_ids(srv) -> list[int]:
    return srv.vault.db.run_task(
        lambda s: s.exec(select(Picture.id).order_by(Picture.id)).all()
    )


def test_a_known_file_joins_the_target_it_is_dropped_on(owner_server):
    """A file the library already has joins the set and the project like a new
    one, with its whole stack, and one Undo takes all of them out again."""
    srv, client = owner_server
    _import_one(client, {}, data=_png_bytes((10, 20, 30)))
    _import_one(client, {}, data=_png_bytes((30, 20, 10)))
    known, stack_mate = _picture_ids(srv)

    def stack_them(session):
        stack = PictureStack()
        session.add(stack)
        session.flush()
        for position, picture_id in enumerate((known, stack_mate)):
            picture = session.get(Picture, picture_id)
            picture.stack_id = stack.id
            picture.stack_position = position
        session.commit()

    srv.vault.db.run_task(stack_them)
    set_id = _make_set(srv)
    project_id = srv.vault.db.run_task(_make_project)

    def project_members():
        return sorted(
            srv.vault.db.run_task(
                lambda s: s.exec(
                    select(PictureProjectMember.picture_id).where(
                        PictureProjectMember.project_id == project_id
                    )
                ).all()
            )
        )

    target = {"set_id": set_id, "project_id": project_id}
    for _again in range(2):
        _import_one(client, target, data=_png_bytes((10, 20, 30)))
        assert _picture_ids(srv) == [known, stack_mate]
        assert _set_member_ids(srv, set_id) == {known, stack_mate}
        assert project_members() == [known, stack_mate]

    r = client.post(f"{API}/operations/undo")
    assert r.status_code == 200, r.text
    assert _set_member_ids(srv, set_id) == set()
    assert project_members() == []


def test_a_known_file_joins_the_person_it_is_dropped_on(owner_server, monkeypatch):
    """Nothing reads the pending id of a picture whose faces are already in, so
    its face takes the person during the import, whoever it named. Undo gives
    the face back."""
    srv, client = owner_server
    # The finder has to stay registered, or the import is refused. It only must
    # not look at this test's pictures.
    monkeypatch.setattr(MissingFaceExtractionFinder, "find_task", lambda self: None)
    _import_one(client, {}, data=_png_bytes((10, 20, 30)))
    _import_one(client, {}, data=_png_bytes((30, 20, 10)))
    extracted, waiting = _picture_ids(srv)
    other = _make_character(srv, "somebody-else")
    person = _make_character(srv)

    def add_face(session):
        session.add(
            Face(
                picture_id=extracted,
                face_index=0,
                character_id=other,
                bbox=[0, 0, 10, 10],
            )
        )
        session.commit()

    srv.vault.db.run_task(add_face)

    def people():
        def read(session):
            face = session.exec(
                select(Face.character_id).where(Face.picture_id == extracted)
            ).one()
            return (
                face,
                session.get(Picture, extracted).pending_character_id,
                session.get(Picture, waiting).pending_character_id,
            )

        return srv.vault.db.run_task(read)

    staging_id = client.post(
        f"{API}/pictures/import/staging", json={"character_id": person}
    ).json()["staging_id"]
    for name, color in (("a.png", (10, 20, 30)), ("b.png", (30, 20, 10))):
        r = client.post(
            f"{API}/pictures/import/staging/{staging_id}/files",
            files=[("file", (name, _png_bytes(color), "image/png"))],
        )
        assert r.status_code == 200, r.text
    r = client.post(f"{API}/pictures/import/staging/{staging_id}/commit")
    assert r.status_code == 200, r.text
    _wait_for_stage(client, staging_id, target=("completed",))
    assert people() == (person, None, person)

    r = client.post(f"{API}/operations/undo")
    assert r.status_code == 200, r.text
    assert people() == (other, None, None)


def _make_project(session):
    from pixlstash.db_models import Project

    p = Project(name="drop-project")
    session.add(p)
    session.commit()
    session.refresh(p)
    return p.id


def test_open_with_nonexistent_set_errors(owner_server):
    _srv, client = owner_server
    r = client.post(f"{API}/pictures/import/staging", json={"set_id": 999999})
    assert r.status_code == 404, r.text


def test_open_with_nonexistent_character_errors(owner_server):
    _srv, client = owner_server
    r = client.post(f"{API}/pictures/import/staging", json={"character_id": 999999})
    assert r.status_code == 404, r.text


# ---------------------------------------------------------------------------
# Addition 2 - zip archives + .txt caption sidecars
# ---------------------------------------------------------------------------


def _zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def test_staging_zip_imports_all_images(owner_server):
    srv, client = owner_server
    zip_data = _zip_bytes(
        {
            "one.png": _png_bytes(color=(10, 20, 30)),
            "two.png": _png_bytes(color=(200, 100, 50)),
            "three.png": _png_bytes(color=(5, 150, 250)),
        }
    )
    staging_id = client.post(f"{API}/pictures/import/staging", json={}).json()[
        "staging_id"
    ]
    r = client.post(
        f"{API}/pictures/import/staging/{staging_id}/files",
        files=[("file", ("bundle.zip", zip_data, "application/zip"))],
    )
    assert r.status_code == 200, r.text
    assert r.json()["staged"] == 3, r.json()
    assert r.json()["received"] == ["bundle.zip"]

    r = client.post(f"{API}/pictures/import/staging/{staging_id}/commit")
    assert r.status_code == 200, r.text
    status = _wait_for_stage(client, staging_id, target=("completed",))
    assert status["imported_count"] == 3, status
    assert srv.vault.db.run_task(lambda s: s.query(Picture).count()) == 3


def _broken_zip_bytes(fault: str, broken: tuple[int, ...]) -> bytes:
    """A zip of three pictures; those at the ``broken`` positions cannot be read."""
    method = zipfile.ZIP_DEFLATED if fault == "bad data" else zipfile.ZIP_STORED
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", method) as zf:
        for index in range(3):
            zf.writestr(f"{index}.png", _png_bytes(color=(10 * index, 50, 90)))
        infos = zf.infolist()
    raw = bytearray(buf.getvalue())
    central = raw.index(b"PK\x01\x02")
    for index, info in enumerate(infos):
        local = info.header_offset
        if index in broken and fault in ("bad checksum", "bad data"):
            start = local + 30 + len(info.filename) + 8
            for at in range(start, start + 12):
                raw[at] ^= 0xFF
        elif index in broken and fault == "password":
            raw[local + 6] |= 1
            raw[central + 8] |= 1
        elif index in broken and fault == "unknown method":
            raw[local + 8] = raw[central + 10] = 97
        elif index in broken and fault == "damaged name":
            raw[local + 7] |= 0x08  # the name is UTF-8, which 0xFF never is
            raw[local + 30] = 0xFF
        central += 46 + len(info.filename)
    return bytes(raw)


ZIP_FAULTS = ["bad checksum", "bad data", "password", "unknown method", "damaged name"]


@pytest.mark.parametrize("fault", ZIP_FAULTS)
def test_an_unreadable_picture_in_a_zip_fails_alone(owner_server, fault):
    """The pictures after it still come in, and the import counts it as failed."""
    _srv, client = owner_server
    staging_id = client.post(f"{API}/pictures/import/staging", json={}).json()[
        "staging_id"
    ]
    r = client.post(
        f"{API}/pictures/import/staging/{staging_id}/files",
        data={"key": ["zip-key"]},
        files=[("file", ("bundle.zip", _broken_zip_bytes(fault, (1,))))],
    )
    assert r.status_code == 200, r.text
    assert r.json()["received"] == ["bundle.zip"], r.json()
    assert r.json()["skipped"] == [], r.json()

    r = client.post(f"{API}/pictures/import/staging/{staging_id}/commit")
    assert r.status_code == 200, r.text
    status = _wait_for_stage(client, staging_id, target=("completed",))
    assert status["imported_count"] == 2, status
    assert status["failed_count"] == 1, status
    assert sorted((o["key"], o["outcome"]) for o in status["outcomes"]) == [
        ("zip-key", "failed"),
        ("zip-key", "new"),
        ("zip-key", "new"),
    ], status

    # With nothing readable in it, the zip itself is the file that is refused.
    staging_id = client.post(f"{API}/pictures/import/staging", json={}).json()[
        "staging_id"
    ]
    r = client.post(
        f"{API}/pictures/import/staging/{staging_id}/files",
        files=[("file", ("bundle.zip", _broken_zip_bytes(fault, (0, 1, 2))))],
    )
    assert r.status_code == 200, r.text
    assert r.json()["skipped"] == ["bundle.zip"], r.json()
    assert r.json()["staged"] == 0, r.json()

    # The one-shot import takes all or nothing, so it refuses the zip.
    r = client.post(
        f"{API}/pictures/import",
        files=[("file", ("bundle.zip", _broken_zip_bytes(fault, (1,))))],
    )
    assert r.status_code == 400, r.text


def test_a_zip_whose_file_list_is_damaged_is_refused_by_name(owner_server):
    """The other files of the request still come in."""
    _srv, client = owner_server
    raw = bytearray(_zip_bytes({"one.png": _png_bytes()}))
    central = raw.index(b"PK\x01\x02")
    raw[central + 9] |= 0x08  # the name is UTF-8, which 0xFF never is
    raw[central + 46] = 0xFF

    staging_id = client.post(f"{API}/pictures/import/staging", json={}).json()[
        "staging_id"
    ]
    r = client.post(
        f"{API}/pictures/import/staging/{staging_id}/files",
        files=[
            ("file", ("bundle.zip", bytes(raw))),
            ("file", ("after.png", _png_bytes(color=(9, 9, 9)))),
        ],
    )
    assert r.status_code == 200, r.text
    assert r.json()["skipped"] == ["bundle.zip"], r.json()
    assert r.json()["received"] == ["after.png"], r.json()

    r = client.post(
        f"{API}/pictures/import", files=[("file", ("bundle.zip", bytes(raw)))]
    )
    assert r.status_code == 400, r.text


def test_unreadable_pictures_in_a_zip_count_towards_the_file_limit(
    owner_server, monkeypatch
):
    """Two readable pictures and one damaged one are three files."""
    srv, client = owner_server
    bundle = _broken_zip_bytes("bad checksum", (1,))
    for limit, answer in ((2, 413), (3, 200)):
        monkeypatch.setattr(import_routes, "_STAGING_MAX_FILES", limit)
        staging_id = client.post(f"{API}/pictures/import/staging", json={}).json()[
            "staging_id"
        ]
        r = client.post(
            f"{API}/pictures/import/staging/{staging_id}/files",
            files=[("file", ("bundle.zip", bundle))],
        )
        assert r.status_code == answer, r.text
        assert len(srv.staging_sessions[staging_id]["staged_files"]) <= limit
        client.delete(f"{API}/pictures/import/staging/{staging_id}")


def test_a_picture_in_a_zip_that_cannot_be_written_counts_as_failed(
    owner_server, monkeypatch
):
    """A disk that fills up mid-zip must not leave pictures out unannounced."""
    _srv, client = owner_server
    zip_data = _zip_bytes(
        {f"{i}.png": _png_bytes(color=(10 * i, 60, 90)) for i in range(3)}
    )
    staging_id = client.post(f"{API}/pictures/import/staging", json={}).json()[
        "staging_id"
    ]
    real_open = open
    staged = []

    def disk_full_at_the_second(path, mode="r", *args, **kwargs):
        if mode == "wb" and staging_id in str(path):
            staged.append(path)
            if len(staged) == 2:
                raise OSError(errno.ENOSPC, "No space left on device")
        return real_open(path, mode, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(import_routes, "open", disk_full_at_the_second, raising=False)
        r = client.post(
            f"{API}/pictures/import/staging/{staging_id}/files",
            files=[("file", ("bundle.zip", zip_data))],
        )
    assert r.status_code == 200, r.text
    assert len(staged) == 3
    r = client.post(f"{API}/pictures/import/staging/{staging_id}/commit")
    assert r.status_code == 200, r.text
    status = _wait_for_stage(client, staging_id, target=("completed",))
    assert status["imported_count"] == 2, status
    assert status["failed_count"] == 1, status


def test_macos_side_files_in_a_zip_are_not_pictures(owner_server):
    """Finder adds ``__MACOSX/._name`` beside each file; it holds no picture."""
    _srv, client = owner_server
    zip_data = _zip_bytes(
        {
            "holiday/a.png": _png_bytes(),
            "__MACOSX/holiday/._a.png": b"\x00\x05\x16\x07\x00\x02\x00\x00"
            b"Mac OS X        ",
        }
    )
    staging_id = client.post(f"{API}/pictures/import/staging", json={}).json()[
        "staging_id"
    ]
    r = client.post(
        f"{API}/pictures/import/staging/{staging_id}/files",
        files=[("file", ("bundle.zip", zip_data))],
    )
    assert r.status_code == 200, r.text
    r = client.post(f"{API}/pictures/import/staging/{staging_id}/commit")
    assert r.status_code == 200, r.text
    status = _wait_for_stage(client, staging_id, target=("completed",))
    assert status["imported_count"] == 1, status
    assert status["failed_count"] == 0, status


def _loop_running() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def test_staging_zip_unpacks_off_the_event_loop(owner_server, monkeypatch):
    """A multi-GB zip takes minutes to unpack; on the loop it froze the app."""
    _srv, client = owner_server
    zip_data = _zip_bytes({"a.png": _png_bytes()})
    on_loop = []
    real_zipfile = zipfile.ZipFile

    def recording_zipfile(*args, **kwargs):
        on_loop.append(_loop_running())
        return real_zipfile(*args, **kwargs)

    monkeypatch.setattr(import_routes.zipfile, "ZipFile", recording_zipfile)
    staging_id = client.post(f"{API}/pictures/import/staging", json={}).json()[
        "staging_id"
    ]
    r = client.post(
        f"{API}/pictures/import/staging/{staging_id}/files",
        files=[("file", ("bundle.zip", zip_data))],
    )
    assert r.status_code == 200, r.text
    assert r.json()["staged"] == 1, r.json()
    assert on_loop == [False]


def test_staging_zip_stops_unpacking_when_cancelled(owner_server, monkeypatch):
    """A cancel during extraction stops it instead of filling a removed dir."""
    srv, client = owner_server
    zip_data = _zip_bytes(
        {"one.png": _png_bytes((1, 2, 3)), "two.png": _png_bytes((4, 5, 6))}
    )
    staging_id = client.post(f"{API}/pictures/import/staging", json={}).json()[
        "staging_id"
    ]
    real_zipfile = zipfile.ZipFile

    def cancelling_zipfile(*args, **kwargs):
        srv.staging_sessions[staging_id]["stage"] = "cancelled"
        return real_zipfile(*args, **kwargs)

    monkeypatch.setattr(import_routes.zipfile, "ZipFile", cancelling_zipfile)
    r = client.post(
        f"{API}/pictures/import/staging/{staging_id}/files",
        files=[
            ("file", ("bundle.zip", zip_data)),
            ("file", ("after.png", _png_bytes((7, 8, 9)), "image/png")),
        ],
    )
    assert r.status_code == 200, r.text
    assert r.json()["staged"] == 0, r.json()
    # The upload after the zip is not tried against the removed dir either.
    assert r.json()["skipped"] == ["bundle.zip"], r.json()
    assert r.json()["received"] == [], r.json()
    assert not os.path.isdir(srv.staging_sessions[staging_id]["staging_dir"])


def test_staging_txt_sidecar_sets_tags(owner_server):
    srv, client = owner_server
    _read_captions(srv)
    staging_id = client.post(f"{API}/pictures/import/staging", json={}).json()[
        "staging_id"
    ]
    # Comma-separated .txt = tag list (the legacy single-shot sidecar rule).
    r = client.post(
        f"{API}/pictures/import/staging/{staging_id}/files",
        files=[
            ("file", ("kitten.png", _png_bytes(), "image/png")),
            ("file", ("kitten.txt", b"cat, cute, fluffy", "text/plain")),
        ],
    )
    assert r.status_code == 200, r.text
    assert r.json()["staged"] == 1
    assert r.json()["sidecars"] == 1

    client.post(f"{API}/pictures/import/staging/{staging_id}/commit")
    _wait_for_stage(client, staging_id, target=("completed",))
    pic_id = _only_picture_id(srv)
    tags = _tags_for(srv, pic_id)
    assert {"cat", "cute", "fluffy"} <= tags, f"Sidecar tags missing: {tags}"
    # #3910: a caption file's tag is a person's, so Reset tags keeps it.
    sources = srv.vault.db.run_task(
        lambda s: s.exec(
            select(Tag.source).where(
                Tag.picture_id == pic_id, Tag.tag.in_(["cat", "cute", "fluffy"])
            )
        ).all()
    )
    assert set(sources) == {"human"}


def test_staging_orphan_sidecar_is_skipped_gracefully(owner_server):
    srv, client = owner_server
    staging_id = client.post(f"{API}/pictures/import/staging", json={}).json()[
        "staging_id"
    ]
    # Sidecar whose stem matches no staged image.
    r = client.post(
        f"{API}/pictures/import/staging/{staging_id}/files",
        files=[
            ("file", ("photo.png", _png_bytes(), "image/png")),
            ("file", ("nomatch.txt", b"alpha, beta", "text/plain")),
        ],
    )
    assert r.status_code == 200, r.text
    assert r.json()["staged"] == 1
    assert r.json()["sidecars"] == 1

    r = client.post(f"{API}/pictures/import/staging/{staging_id}/commit")
    assert r.status_code == 200, r.text
    status = _wait_for_stage(client, staging_id, target=("completed",))
    assert status["imported_count"] == 1, status
    # The image imported fine; the orphan sidecar contributed no tags.
    pic_id = _only_picture_id(srv)
    assert {"alpha", "beta"} & _tags_for(srv, pic_id) == set()


# A ``.txt`` beside a picture is read only while the library's caption tags
# switch is on. ComfyUI save nodes write the prompt there; read as tags, it put
# the prompt's weights, LoRA names and negative prompt on the picture and kept
# the tagger off it. "Also run the tagger" keeps the pending sentinel beside
# the caption's tags.

_PROMPT_FILE = b"masterpiece, (score_9:1.2), <lora:test-style:0.8>, a cat"


def _staged_prompt_import(client, stem):
    return _open_stage_commit(
        client,
        lambda c, sid: c.post(
            f"{API}/pictures/import/staging/{sid}/files",
            files=[
                ("file", (f"{stem}.png", _png_bytes(), "image/png")),
                ("file", (f"{stem}.txt", _PROMPT_FILE, "text/plain")),
            ],
        ),
    )


def _one_shot_prompt_import(client, stem):
    r = client.post(
        f"{API}/pictures/import",
        files=[
            ("file", (f"{stem}.png", _png_bytes((3, 4, 5)), "image/png")),
            ("file", (f"{stem}.txt", _PROMPT_FILE, "text/plain")),
        ],
    )
    assert r.status_code == 200, r.text
    assert wait_for_import_task(client, r.json()["task_id"])["status"] == "completed"


@pytest.mark.parametrize(
    "importer",
    [_staged_prompt_import, _one_shot_prompt_import],
    ids=["staged", "one-shot"],
)
def test_a_prompt_file_is_not_read_while_the_caption_switch_is_off(
    owner_server, importer
):
    srv, client = owner_server
    srv.vault._planner_work_finders.pop(TaskType.TAGGER, None)
    srv.vault._work_planner.detach_finders((TaskType.TAGGER,))
    set_caption_sync(srv.vault.db, sync_tags=False)

    importer(client, "comfy-prompt")

    tags = _tags_for(srv, _only_picture_id(srv))
    assert tags == {TAG_PENDING_SENTINEL}, f"the prompt became tags: {tags}"


@pytest.mark.parametrize(
    "importer",
    [_staged_prompt_import, _one_shot_prompt_import],
    ids=["staged", "one-shot"],
)
def test_the_tagger_also_runs_on_a_captioned_picture_when_asked(owner_server, importer):
    srv, client = owner_server
    _read_captions(srv, tagger_adds_to_captions=True)

    importer(client, "captioned")

    tags = _tags_for(srv, _only_picture_id(srv))
    assert {"a cat", "masterpiece"} <= tags, tags
    assert TAG_PENDING_SENTINEL in tags, "the tagger is not queued"


def test_a_caption_on_a_reimported_duplicate_keeps_the_tagger_queued(owner_server):
    """A duplicate uploaded again with its caption has its tags replaced by
    the caption's. With the tagger switch on, the replacement keeps it queued."""
    srv, client = owner_server
    _read_captions(srv, tagger_adds_to_captions=True)
    _one_shot_prompt_import(client, "again")
    picture_id = _only_picture_id(srv)
    _give_tags(srv, picture_id, "tagged-by-model")

    _one_shot_prompt_import(client, "again")

    tags = _tags_for(srv, picture_id)
    assert "tagged-by-model" not in tags and "a cat" in tags, tags
    assert TAG_PENDING_SENTINEL in tags, "the replaced caption skipped the tagger"


def _staged_suffix_import(client, stem, sidecars):
    return _open_stage_commit(
        client,
        lambda c, sid: c.post(
            f"{API}/pictures/import/staging/{sid}/files",
            files=[
                ("file", (f"{stem}.png", _png_bytes(), "image/png")),
                *(
                    ("file", (f"{stem}{suffix}", text, "text/plain"))
                    for suffix, text in sidecars
                ),
            ],
        ),
    )


def _one_shot_suffix_import(client, stem, sidecars):
    r = client.post(
        f"{API}/pictures/import",
        files=[
            ("file", (f"{stem}.png", _png_bytes((3, 4, 5)), "image/png")),
            *(
                ("file", (f"{stem}{suffix}", text, "text/plain"))
                for suffix, text in sidecars
            ),
        ],
    )
    assert r.status_code == 200, r.text
    assert wait_for_import_task(client, r.json()["task_id"])["status"] == "completed"


@pytest.mark.parametrize(
    "importer",
    [_staged_suffix_import, _one_shot_suffix_import],
    ids=["staged", "one-shot"],
)
@pytest.mark.parametrize(
    ("sidecars", "expected"),
    [
        ([(".txt", _PROMPT_FILE)], {TAG_PENDING_SENTINEL}),
        ([(".txt", _PROMPT_FILE), ("_tags.txt", b"dog, beach")], {"dog", "beach"}),
    ],
    ids=["prompt-only", "prompt-and-tags"],
)
def test_an_upload_reads_tags_by_the_librarys_stored_suffix(
    owner_server, importer, sidecars, expected
):
    """With ``_tags.txt`` stored, tags come from ``img_tags.txt`` only.
    Wrong if the ComfyUI prompt in ``img.txt`` becomes the tags, as it did
    when an upload probed every convention whatever was stored."""
    srv, client = owner_server
    _read_captions(srv)
    set_caption_sync(srv.vault.db, tags_suffix="_tags.txt")

    importer(client, "suffixed", sidecars)

    tags = _tags_for(srv, _only_picture_id(srv))
    assert tags == expected, tags


def _give_tags(srv, picture_id, *tags):
    def write(session):
        for tag in session.exec(select(Tag).where(Tag.picture_id == picture_id)):
            session.delete(tag)
        session.add_all(Tag(picture_id=picture_id, tag=t) for t in tags)
        session.commit()

    srv.vault.db.run_task(write)


def test_a_captioned_picture_skips_the_tagger_by_default(owner_server):
    srv, client = owner_server
    _read_captions(srv)

    _one_shot_prompt_import(client, "captioned-default")

    tags = _tags_for(srv, _only_picture_id(srv))
    assert "a cat" in tags and TAG_PENDING_SENTINEL not in tags, tags


# A caption sidecar tags only the pictures in its own folder. A dropped folder
# tree names each file's folder in a ``relpath`` field; a zip names it in the
# member path. Two folders that both hold ``x.png`` and ``x.txt`` keep their own
# captions.


def _sized_png(side, color) -> bytes:
    img = Image.new("RGB", (side, side), color=color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _two_folder_tree(stem) -> dict:
    """``a/`` and ``b/`` each hold ``<stem>.png`` and its caption. The pictures
    are sized apart (31 and 33 px) so a test can tell which one is which."""
    return {
        f"a/{stem}.png": _sized_png(31, (201, 1, 1)),
        f"a/{stem}.txt": b"test-tag-a, test-folder-a",
        f"b/{stem}.png": _sized_png(33, (201, 1, 2)),
        f"b/{stem}.txt": b"test-tag-b, test-folder-b",
    }


def _pictures_by_width(srv, name) -> dict:
    return dict(
        srv.vault.db.run_task(
            lambda s: [
                (p.width, p.id)
                for p in s.exec(
                    select(Picture).where(Picture.original_file_name == name)
                ).all()
            ]
        )
    )


def _assert_each_folder_kept_its_caption(srv, name):
    by_width = _pictures_by_width(srv, name)
    assert set(by_width) == {31, 33}, by_width
    tags_a = _tags_for(srv, by_width[31])
    tags_b = _tags_for(srv, by_width[33])
    assert {"test-tag-a", "test-folder-a"} <= tags_a, tags_a
    assert {"test-tag-b", "test-folder-b"} <= tags_b, tags_b
    assert not {"test-tag-b", "test-folder-b"} & tags_a, tags_a
    assert not {"test-tag-a", "test-folder-a"} & tags_b, tags_b


def _stage_tree(client, staging_id, tree):
    """Send a dropped folder tree as the browser does: one ``file`` part per
    file, named by its basename, and one ``relpath`` field per file, in order,
    holding the path the drop gave it."""
    parts = [
        ("file", (path.rsplit("/", 1)[-1], data, "application/octet-stream"))
        for path, data in tree.items()
    ]
    return client.post(
        f"{API}/pictures/import/staging/{staging_id}/files",
        files=parts,
        data={"relpath": [f"/{path}" for path in tree]},
    )


def _open_stage_commit(client, upload):
    """Open a session, stage ``upload(client, staging_id)``, commit and wait."""
    staging_id = client.post(f"{API}/pictures/import/staging", json={}).json()[
        "staging_id"
    ]
    r = upload(client, staging_id)
    assert r.status_code == 200, r.text
    r = client.post(f"{API}/pictures/import/staging/{staging_id}/commit")
    assert r.status_code == 200, r.text
    return _wait_for_stage(client, staging_id, target=("completed",))


def test_a_staged_zip_keeps_each_folders_caption_with_that_folders_picture(
    owner_server,
):
    srv, client = owner_server
    archive = _zip_bytes(_two_folder_tree("fd-staged-zip"))
    _read_captions(srv)

    status = _open_stage_commit(
        client,
        lambda c, sid: c.post(
            f"{API}/pictures/import/staging/{sid}/files",
            files=[("file", ("tree.zip", archive, "application/zip"))],
        ),
    )

    assert status["imported_count"] == 2, status
    _assert_each_folder_kept_its_caption(srv, "fd-staged-zip.png")


def test_a_dropped_folder_tree_keeps_each_folders_caption(owner_server):
    srv, client = owner_server
    _read_captions(srv)
    tree = _two_folder_tree("fd-staged-tree")

    status = _open_stage_commit(client, lambda c, sid: _stage_tree(c, sid, tree))

    assert status["imported_count"] == 2, status
    _assert_each_folder_kept_its_caption(srv, "fd-staged-tree.png")


def test_the_one_shot_import_keeps_each_zip_folders_caption(owner_server):
    srv, client = owner_server
    _read_captions(srv)
    archive = _zip_bytes(_two_folder_tree("fd-one-shot-zip"))

    r = client.post(
        f"{API}/pictures/import",
        files=[("file", ("tree.zip", archive, "application/zip"))],
    )
    assert r.status_code == 200, r.text
    assert wait_for_import_task(client, r.json()["task_id"])["status"] == "completed"

    _assert_each_folder_kept_its_caption(srv, "fd-one-shot-zip.png")


def _staged_upload(client, files):
    _open_stage_commit(
        client,
        lambda c, sid: c.post(
            f"{API}/pictures/import/staging/{sid}/files", files=files
        ),
    )


def _one_shot_upload(client, files):
    r = client.post(f"{API}/pictures/import", files=files)
    assert r.status_code == 200, r.text
    assert wait_for_import_task(client, r.json()["task_id"])["status"] == "completed"


@pytest.mark.parametrize("zipped", [False, True], ids=["files", "zip"])
@pytest.mark.parametrize(
    "importer", [_staged_upload, _one_shot_upload], ids=["staged", "one-shot"]
)
def test_an_uploaded_caption_gives_every_tag_whatever_its_encoding(
    owner_server, importer, zipped
):
    """A caption saved by Windows Notepad starts with a byte order mark or is
    Windows-1252. The mark used to cost the first tag and the encoding its
    accented letters, and a tag of four words or with brackets was left out."""
    srv, client = owner_server
    _read_captions(srv)
    caption = "ohwx man, café, hand on own hip, hatsune miku (cosplay)"
    tree = {
        "mark.png": _sized_png(31, (9, 1, 1)),
        "mark.txt": caption.encode("utf-8-sig"),
        "ansi.png": _sized_png(33, (9, 1, 2)),
        "ansi.txt": caption.encode("cp1252"),
        "word.png": _sized_png(35, (9, 1, 3)),
        "word.txt": b"ohwx",
        "prose.png": _sized_png(37, (9, 1, 4)),
        "prose.txt": b"She waits at the door. It rains outside.",
        "meta.png": _sized_png(39, (9, 1, 5)),
        "meta.txt": b'{"seed": 123, "steps": 20}',
    }
    if zipped:
        tree = {"captions.zip": _zip_bytes(tree)}

    importer(
        client,
        [
            ("file", (name, data, "application/octet-stream"))
            for name, data in tree.items()
        ],
    )

    for name, width in (("mark.png", 31), ("ansi.png", 33)):
        tags = _tags_for(srv, _pictures_by_width(srv, name)[width])
        assert tags == set(caption.split(", ")), name
    # One tag alone is still a tag list. A sentence and metadata are not.
    word = _tags_for(srv, _pictures_by_width(srv, "word.png")[35])
    assert word == {"ohwx"}
    for name, width in (("prose.png", 37), ("meta.png", 39)):
        tags = _tags_for(srv, _pictures_by_width(srv, name)[width])
        assert tags == {TAG_PENDING_SENTINEL}, name


def test_a_zip_dropped_in_a_folder_takes_captions_from_that_folder(owner_server):
    srv, client = owner_server
    _read_captions(srv)
    tree = {
        "shoot/fd-zipped.txt": b"test-tag-zipped, test-shoot",
        "shoot/bundle.zip": _zip_bytes({"fd-zipped.png": _sized_png(37, (205, 1, 1))}),
    }

    status = _open_stage_commit(client, lambda c, sid: _stage_tree(c, sid, tree))

    assert status["imported_count"] == 1, status
    [picture_id] = _pictures_by_width(srv, "fd-zipped.png").values()
    assert {"test-tag-zipped", "test-shoot"} <= _tags_for(srv, picture_id)


def test_a_zip_in_a_dropped_folder_keeps_its_folders_apart_from_the_drops(
    owner_server,
):
    srv, client = owner_server
    _read_captions(srv)
    tree = _two_folder_tree("fd-nested")
    # The b/ half moves into a zip under shoot/ and is renamed a/ there, so the
    # drop holds an a/ at the top and another inside shoot/tree.zip.
    zipped = {
        "a/fd-nested.png": tree.pop("b/fd-nested.png"),
        "a/fd-nested.txt": tree.pop("b/fd-nested.txt"),
    }
    tree["shoot/tree.zip"] = _zip_bytes(zipped)

    status = _open_stage_commit(client, lambda c, sid: _stage_tree(c, sid, tree))

    assert status["imported_count"] == 2, status
    _assert_each_folder_kept_its_caption(srv, "fd-nested.png")


def test_a_relpath_that_climbs_is_refused_before_anything_is_staged(owner_server):
    srv, client = owner_server
    staging_id = client.post(f"{API}/pictures/import/staging", json={}).json()[
        "staging_id"
    ]
    staging_dir = srv.staging_sessions[staging_id]["staging_dir"]

    r = client.post(
        f"{API}/pictures/import/staging/{staging_id}/files",
        files=[
            ("file", ("ok.png", _png_bytes((211, 7, 1)), "image/png")),
            ("file", ("bad.png", _png_bytes((211, 7, 2)), "image/png")),
        ],
        data={"relpath": ["/ok/ok.png", "/a/../../bad.png"]},
    )

    assert r.status_code == 400, r.text
    assert r.json()["detail"]["code"] == "invalid_relpath", r.json()
    # Refused before a byte was written, the good file of the batch included.
    assert srv.staging_sessions[staging_id]["staged_files"] == []
    assert os.listdir(staging_dir) == []


@pytest.mark.parametrize(
    "relpath",
    [
        "../../etc/x.png",
        "/a/../../x.png",
        "/a/\x00/x.png",
        "/" + "a" * 4090 + "/x.png",  # 1 + 4090 + 6 == 4097
    ],
    ids=["climbs", "climbs-from-a-folder", "nul", "one-over-the-limit"],
)
def test_relpath_folder_refuses_a_climbing_or_malformed_value(relpath):
    with pytest.raises(HTTPException) as caught:
        import_routes._relpath_folder(relpath)
    assert caught.value.status_code == 400
    assert caught.value.detail["code"] == "invalid_relpath"


@pytest.mark.parametrize(
    ("relpath", "folder"),
    [
        ("/etc/x.png", "etc"),
        ("..\\..\\etc\\x.png", ""),
        ("//a//./b/x.png", "a/b"),
        ("x.png", ""),
        ("", ""),
        ("/" + "a" * 4089 + "/x.png", "a" * 4089),  # 1 + 4089 + 6 == 4096
    ],
    ids=["absolute", "backslashes", "untidy", "bare-name", "empty", "at-the-limit"],
)
def test_relpath_folder_is_only_a_label(relpath, folder):
    assert import_routes._relpath_folder(relpath) == folder


# ---------------------------------------------------------------------------
# Round 3 - project_id fail-fast (H2) and the staging-session reaper (H1)
# ---------------------------------------------------------------------------


def test_open_with_nonexistent_project_errors(owner_server):
    _srv, client = owner_server
    r = client.post(f"{API}/pictures/import/staging", json={"project_id": 999999})
    assert r.status_code == 404, r.text


def test_an_open_declaring_more_files_than_the_cap_is_refused(
    owner_server, monkeypatch
):
    """The refusal comes before any file is sent, and opens nothing."""
    srv, client = owner_server
    monkeypatch.setattr(import_routes, "_STAGING_MAX_FILES", 3)
    sessions_before = set(srv.staging_sessions)

    r = client.post(f"{API}/pictures/import/staging", json={"total_files": 4})

    assert r.status_code == 413, r.text
    assert set(srv.staging_sessions) == sessions_before
    r = client.post(f"{API}/pictures/import/staging", json={"total_files": 3})
    assert r.status_code == 200, r.text
    client.delete(f"{API}/pictures/import/staging/{r.json()['staging_id']}")


def test_an_open_declaring_a_negative_file_count_is_refused(owner_server):
    """A count below zero is not a count, so it opens nothing."""
    srv, client = owner_server
    sessions_before = set(srv.staging_sessions)

    r = client.post(f"{API}/pictures/import/staging", json={"total_files": -5})

    assert r.status_code == 422, r.text
    assert set(srv.staging_sessions) == sessions_before


def test_direct_import_with_nonexistent_project_errors(owner_server):
    """The direct multipart endpoint fails fast on a stale project id too.

    It used to skip the check the staging path runs, so the id only failed at
    the membership INSERT - after every file had been imported and committed.
    The caller (the ComfyUI saver node, which stores the project as
    "<name> #<id>" and so replays whatever id was current when the workflow was
    authored) was told the import failed while the pictures were already in the
    vault.
    """
    srv, client = owner_server
    r = client.post(
        f"{API}/pictures/import",
        files=[("file", ("a.png", _png_bytes(), "image/png"))],
        data={"project_id": "999999"},
    )
    assert r.status_code == 404, r.text
    assert "999999" in r.text
    # And nothing was imported on the way to the refusal.
    assert srv.vault.db.run_task(lambda s: s.exec(select(Picture.id)).first()) is None


def _direct_import(client, files: dict[str, bytes]) -> dict:
    r = client.post(
        f"{API}/pictures/import",
        files=[("file", (name, data, "image/png")) for name, data in files.items()],
    )
    assert r.status_code == 200, r.text
    return wait_for_import_task(client, r.json()["task_id"])


def test_direct_import_leaves_out_an_unreadable_file_and_says_why(owner_server):
    srv, client = owner_server
    status = _direct_import(
        client,
        {
            "a.png": _png_bytes((10, 20, 30)),
            "broken.png": b"not a picture",
            "c.png": _png_bytes((200, 10, 10)),
        },
    )

    assert status["status"] == "completed", status
    assert (status["imported_count"], status["failed_count"]) == (2, 1), status
    assert [e for e in status["results"] if e["status"] == "failed"] == [
        {
            "status": "failed",
            "picture_id": None,
            "file": "broken.png",
            "error": import_routes.FILE_UNREADABLE_REASON,
        }
    ]
    assert len(srv.vault.db.run_task(lambda s: s.exec(select(Picture.id)).all())) == 2


def test_direct_import_of_readable_files_reports_no_failures(owner_server):
    _srv, client = owner_server
    status = _direct_import(
        client,
        {f"{i}.png": _png_bytes((30 + 60 * i, 90, 9)) for i in range(3)},
    )

    assert status["status"] == "completed", status
    assert (status["imported_count"], status["failed_count"]) == (3, 0), status
    assert all(e["status"] == "success" for e in status["results"]), status


def test_direct_import_of_only_unreadable_files_fails_and_says_why(owner_server):
    """A caller sending one file per import (the ComfyUI node) sees it fail."""
    _srv, client = owner_server
    status = _direct_import(client, {"broken.png": b"not a picture"})

    assert status["status"] == "failed", status
    assert f"broken.png: {import_routes.FILE_UNREADABLE_REASON}" in status["error"]


def test_direct_import_counts_a_repeated_unreadable_file_once(owner_server, caplog):
    """Two copies of one unreadable file are two failures, not one and a duplicate."""
    caplog.set_level(logging.INFO, logger=import_routes.__name__)
    _srv, client = owner_server
    _direct_import(
        client,
        {
            "a.png": _png_bytes(),
            "broken-1.png": b"not a picture",
            "broken-2.png": b"not a picture",
        },
    )

    [deduplicated] = [
        record.getMessage()
        for record in caplog.records
        if "stage=deduplicated" in record.getMessage()
    ]
    assert deduplicated.endswith("processed=3/3"), deduplicated


def test_an_error_that_is_not_the_files_stops_the_import(owner_server):
    """Only a file's own write or read failure is filed against the file.

    The progress report runs outside the file's try, so even an OSError from
    it stops the import.
    """
    srv, _client = owner_server
    failed = []

    def _broken_progress():
        raise OSError("progress bug")

    with pytest.raises(OSError, match="progress bug"):
        _create_picture_imports(
            srv,
            [(_png_bytes((10, 20, 30)), ".png", "a.png")],
            srv.vault.image_root,
            progress_callback=_broken_progress,
            on_file_failed=lambda index, exc: failed.append(index),
        )
    assert failed == []


def test_a_failure_that_is_not_a_read_or_write_stops_the_import(
    owner_server, monkeypatch
):
    """A bug in the import code is not filed against the file it was reading."""
    srv, _client = owner_server
    failed = []

    def _import_bug(**_kwargs):
        raise RuntimeError("import bug")

    monkeypatch.setattr(
        ImageUtils, "create_picture_from_bytes", staticmethod(_import_bug)
    )
    with pytest.raises(RuntimeError, match="import bug"):
        _create_picture_imports(
            srv,
            [(_png_bytes((10, 20, 30)), ".png", "a.png")],
            srv.vault.image_root,
            on_file_failed=lambda index, exc: failed.append(index),
        )
    assert failed == []


def test_reaper_evicts_stale_session_and_dir(owner_server):
    from pixlstash.routes.pictures import _import as import_mod

    srv, client = owner_server
    staging_id = client.post(f"{API}/pictures/import/staging", json={}).json()[
        "staging_id"
    ]
    staging_dir = os.path.join(srv.vault.image_root, ".staging", staging_id)
    # Drop a marker so we can prove the dir is really removed.
    with open(os.path.join(staging_dir, "marker.png"), "wb") as fh:
        fh.write(_png_bytes())
    assert os.path.isdir(staging_dir)

    # Backdate the session well past the idle TTL, then run the reaper.
    session = srv.staging_sessions[staging_id]
    session["last_update_epoch_ms"] = int(time.time() * 1000) - (
        (import_mod._STAGING_SESSION_TTL_S + 60) * 1000
    )
    import_mod._reap_staging_sessions(srv)

    assert staging_id not in srv.staging_sessions, "Stale session must be evicted"
    assert not os.path.isdir(staging_dir), "Reaper must remove the staging dir"


def test_reaper_keeps_fresh_session(owner_server):
    from pixlstash.routes.pictures import _import as import_mod

    srv, client = owner_server
    staging_id = client.post(f"{API}/pictures/import/staging", json={}).json()[
        "staging_id"
    ]
    # A just-opened session is within TTL and must survive the reaper.
    import_mod._reap_staging_sessions(srv)
    assert staging_id in srv.staging_sessions, "Fresh session must not be evicted"


def test_a_finished_one_shot_import_is_dropped_after_its_last_poll(owner_server):
    """The next one-shot import drops a finished task past the grace; a running
    one, or one that ended within the grace, stays."""
    srv, client = owner_server
    now_ms = int(time.time() * 1000)
    stale_ms = now_ms - (import_routes._STAGING_TERMINAL_GRACE_S + 60) * 1000
    srv.import_tasks.update(
        {
            "ended": {"status": "completed", "last_update_epoch_ms": stale_ms},
            "running": {"status": "in_progress", "last_update_epoch_ms": stale_ms},
            "just-ended": {"status": "failed", "last_update_epoch_ms": now_ms},
        }
    )

    r = client.post(
        f"{API}/pictures/import",
        files=[("file", ("a.png", _png_bytes(), "image/png"))],
    )
    assert r.status_code == 200, r.text
    assert wait_for_import_task(client, r.json()["task_id"])["status"] == "completed"

    assert {"ended", "running", "just-ended"} & set(srv.import_tasks) == {
        "running",
        "just-ended",
    }


def test_an_import_ending_after_a_long_stage_survives_the_next_import(
    owner_server, monkeypatch
):
    """A task whose last stage outlasted the grace is not dropped by an import
    that starts the moment it ends."""
    srv, client = owner_server
    grace_s = import_routes._STAGING_TERMINAL_GRACE_S

    class _LaterClock:
        """``time`` as the import route sees it, moved forward on demand."""

        offset_s = 0

        def __getattr__(self, name):
            return getattr(time, name)

        def time(self):
            return time.time() + self.offset_s

    clock = _LaterClock()
    next_import_started = threading.Event()
    next_import = queue.Queue()

    class _Task(dict):
        def __setitem__(self, key, value):
            super().__setitem__(key, value)
            if (
                key == "last_update_epoch_ms"
                and self.get("stage") == "finalizing_import_context"
                and not clock.offset_s
            ):
                # The stage runs past the grace with no progress to report.
                clock.offset_s = grace_s + 60
            elif (
                key == "status"
                and value != "in_progress"
                and not next_import_started.is_set()
            ):
                # Set before posting: the next import's own end starts nothing.
                next_import_started.set()
                next_import.put(
                    client.post(
                        f"{API}/pictures/import",
                        files=[("file", ("b.png", _png_bytes((1, 2, 3)), "image/png"))],
                    )
                )

    class _Tasks(dict):
        def __setitem__(self, key, value):
            super().__setitem__(key, _Task(value))

    monkeypatch.setattr(import_routes, "time", clock)
    monkeypatch.setattr(srv, "import_tasks", _Tasks(srv.import_tasks))

    r = client.post(
        f"{API}/pictures/import",
        files=[("file", ("a.png", _png_bytes(), "image/png"))],
    )
    assert r.status_code == 200, r.text
    assert wait_for_import_task(client, r.json()["task_id"])["status"] == "completed"
    # The first import reads as completed before the next one is answered.
    response = next_import.get(timeout=30)
    assert response.status_code == 200, response.text
    next_task_id = response.json()["task_id"]
    assert wait_for_import_task(client, next_task_id)["status"] == "completed"


def test_a_one_shot_import_announces_its_pictures_before_it_reports_completed(
    owner_server, monkeypatch
):
    """A caller that polls until "completed" has already been sent the
    import's announcements, so a watcher it installs next sees none of them."""
    srv, client = owner_server
    delivered = []
    real_notify = srv.vault.notify

    def slow_notify(kind, payload=None):
        if kind in (EventType.CHANGED_PICTURES, EventType.PICTURE_IMPORTED):
            time.sleep(0.5)  # a slow listener
        delivered.append((kind, payload))
        return real_notify(kind, payload)

    monkeypatch.setattr(srv.vault, "notify", slow_notify)
    files = [("file", ("a.png", _png_bytes(), "image/png"))]

    status = upload_pictures_and_wait(client, files)
    assert EventType.PICTURE_IMPORTED in [kind for kind, _ in delivered]

    # Importing the file again after scrapheaping its picture restores it and
    # imports nothing new.
    picture_id = status["results"][0]["picture_id"]
    assert client.delete(f"{API}/pictures/{picture_id}").status_code == 200
    delivered.clear()
    upload_pictures_and_wait(client, files)
    restored = {
        "source": "external",
        "origin_client_id": None,
        "change_kind": "updated",
    }
    assert (EventType.CHANGED_PICTURES, restored) in delivered


def test_a_staged_import_announces_its_pictures_before_it_reports_completed(
    owner_server, monkeypatch
):
    """The staged import's task is COMPLETED before the vault announces its
    pictures, so the status waits for the announcement to say "completed"."""
    srv, client = owner_server
    delivered = []
    real_notify = srv.vault.notify

    def slow_notify(kind, payload=None):
        if kind in (EventType.CHANGED_PICTURES, EventType.PICTURE_IMPORTED):
            time.sleep(0.5)  # a slow listener
        delivered.append(kind)
        return real_notify(kind, payload)

    monkeypatch.setattr(srv.vault, "notify", slow_notify)
    staging_id = client.post(f"{API}/pictures/import/staging", json={}).json()[
        "staging_id"
    ]
    client.post(
        f"{API}/pictures/import/staging/{staging_id}/files",
        files=[("file", ("a.png", _png_bytes((7, 77, 177)), "image/png"))],
    )
    r = client.post(f"{API}/pictures/import/staging/{staging_id}/commit")
    assert r.status_code == 200, r.text

    status = _wait_for_stage(client, staging_id, target=("completed",))
    assert status["imported_count"] == 1, status
    assert EventType.PICTURE_IMPORTED in delivered


def _record_planner_holds(srv, monkeypatch) -> tuple:
    """Record every hold and release on the server's work planner.

    Returns:
        ``(planner, holds, releases)``: the planner and the owner keys passed to
        each ``hold`` and ``release`` call, in order. The real methods still run.
    """
    planner = srv.vault._work_planner
    assert planner is not None, "the test server must run its work planner"
    holds: list[str] = []
    releases: list[str] = []
    real_hold, real_release = planner.hold, planner.release

    def hold(owner, seconds):
        holds.append(owner)
        real_hold(owner, seconds)

    def release(owner):
        releases.append(owner)
        real_release(owner)

    monkeypatch.setattr(planner, "hold", hold)
    monkeypatch.setattr(planner, "release", release)
    return planner, holds, releases


def test_staged_import_holds_background_work_until_it_ends(owner_server, monkeypatch):
    """The import keeps background lanes off the CPU, renewed per file (#2842)."""
    srv, client = owner_server
    planner, holds, releases = _record_planner_holds(srv, monkeypatch)
    staging_id = client.post(f"{API}/pictures/import/staging", json={}).json()[
        "staging_id"
    ]
    client.post(
        f"{API}/pictures/import/staging/{staging_id}/files",
        files=[
            ("file", ("a.png", _png_bytes((1, 2, 3)), "image/png")),
            ("file", ("b.png", _png_bytes((4, 5, 6)), "image/png")),
        ],
    )
    r = client.post(f"{API}/pictures/import/staging/{staging_id}/commit")
    assert r.status_code == 200, r.text
    owner = f"import:{r.json()['task_id']}"

    status = _wait_for_stage(client, staging_id, target=("completed",))
    assert status["imported_count"] == 2, status
    # Taken once, then renewed for each of the two files.
    assert holds.count(owner) >= 3, holds
    assert owner in releases, releases
    assert owner not in planner._holds


def test_failed_staged_import_still_releases_background_work(owner_server, monkeypatch):
    """An import that raises hands the workers back at once, not after a lease."""
    srv, client = owner_server
    planner, _holds, releases = _record_planner_holds(srv, monkeypatch)

    def broken_placement(*_args, **_kwargs):
        raise RuntimeError("test-placement refused")

    monkeypatch.setattr(picture_import_task, "resolve_placement", broken_placement)
    staging_id = client.post(f"{API}/pictures/import/staging", json={}).json()[
        "staging_id"
    ]
    client.post(
        f"{API}/pictures/import/staging/{staging_id}/files",
        files=[("file", ("a.png", _png_bytes(), "image/png"))],
    )
    r = client.post(f"{API}/pictures/import/staging/{staging_id}/commit")
    assert r.status_code == 200, r.text
    owner = f"import:{r.json()['task_id']}"

    status = _wait_for_stage(client, staging_id, target=("completed", "failed"))
    assert status["stage"] == "failed", status
    assert owner in releases, releases
    assert owner not in planner._holds


def test_one_shot_import_holds_background_work_until_it_ends(owner_server, monkeypatch):
    """``POST /pictures/import`` yields the CPU the same way the staged path does."""
    srv, client = owner_server
    planner, holds, releases = _record_planner_holds(srv, monkeypatch)
    r = client.post(
        f"{API}/pictures/import",
        files=[("file", ("a.png", _png_bytes(), "image/png"))],
    )
    assert r.status_code == 200, r.text
    task_id = r.json()["task_id"]
    owner = f"import:{task_id}"

    deadline = time.time() + 30
    status = None
    while time.time() < deadline:
        status = client.get(
            f"{API}/pictures/import/status", params={"task_id": task_id}
        ).json()
        if status.get("status") in ("completed", "failed"):
            break
        time.sleep(0.1)
    assert status.get("status") == "completed", status
    # The release runs in the worker's finally, just after the status flips.
    deadline = time.time() + 5
    while owner not in releases and time.time() < deadline:
        time.sleep(0.05)
    # Taken once, then renewed when the one file was written.
    assert holds.count(owner) >= 2, holds
    assert owner in releases, releases
    assert owner not in planner._holds


def test_a_library_switch_waits_for_a_committed_upload_import(
    owner_server, monkeypatch, tmp_path
):
    """A switch would stop the import half way and delete its staged files."""
    srv, client = owner_server
    other = srv.library_registry.create(str(tmp_path / "other"), "Other")
    original_root = srv.vault.image_root
    coordinator = srv.library_coordinator
    monkeypatch.setattr(
        coordinator,
        "begin_switch",
        functools.partial(coordinator.begin_switch, timeout=0.5),
    )
    started = threading.Event()
    finish = threading.Event()
    real_import = picture_import_task.PictureImportTask._import_staged_files

    def import_when_told(task):
        started.set()
        # A switch that goes ahead cancels the task; stop waiting then.
        while not finish.wait(0.05) and not task._stop_event.is_set():
            continue
        return real_import(task)

    monkeypatch.setattr(
        picture_import_task.PictureImportTask, "_import_staged_files", import_when_told
    )
    staging_id = client.post(f"{API}/pictures/import/staging", json={}).json()[
        "staging_id"
    ]
    client.post(
        f"{API}/pictures/import/staging/{staging_id}/files",
        files=[("file", ("a.png", _png_bytes(), "image/png"))],
    )
    r = client.post(f"{API}/pictures/import/staging/{staging_id}/commit")
    assert r.status_code == 200, r.text
    assert started.wait(10), "the import never started"
    try:
        with pytest.raises(LibrarySwitchError, match="an import is still running"):
            srv.library_switch.switch_to(other.uuid)
    finally:
        finish.set()
    assert srv.vault.image_root == original_root

    status = _wait_for_stage(client, staging_id, target=("completed", "failed"))
    assert status["stage"] == "completed", status
    assert status["imported_count"] == 1, status
    # The import gave the library back when it ended.
    srv.library_switch.switch_to(other.uuid)
    assert srv.vault.image_root == other.path


def _zip_bytes(members: dict[str, bytes], compression=zipfile.ZIP_STORED) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression) as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


def test_zip_budget_refuses_a_member_whose_real_bytes_exceed_the_cap():
    """DC-3: the cap counts the bytes a member decompresses to, not its declared
    size, so a member that is honestly declared but holds more is refused."""
    raw = _zip_bytes({"big.png": b"\0" * (4 * 1024 * 1024)}, zipfile.ZIP_DEFLATED)
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        budget = import_routes._ZipReadBudget(
            "bundle.zip", total_bytes=10**9, per_member_bytes=1024 * 1024
        )
        with pytest.raises(HTTPException) as refused:
            budget.read_member(zf, zf.infolist()[0])
    assert refused.value.status_code == 413


def test_zip_budget_reads_members_within_the_cap_exactly():
    """Positive control: members inside the cap come back byte for byte, and the
    total is drawn down across members."""
    first, second = b"x" * 3000, b"y" * 2000
    raw = _zip_bytes({"a.png": first, "b.png": second})
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        a, b = zf.infolist()
        budget = import_routes._ZipReadBudget(
            "ok.zip", total_bytes=5000, per_member_bytes=4000
        )
        assert budget.read_member(zf, a) == first
        assert budget.read_member(zf, b) == second


def test_zip_budget_total_is_shared_across_members():
    raw = _zip_bytes({"a.png": b"x" * 3000, "b.png": b"y" * 2000})
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        a, b = zf.infolist()
        budget = import_routes._ZipReadBudget(
            "over.zip", total_bytes=4000, per_member_bytes=4000
        )
        budget.read_member(zf, a)
        with pytest.raises(HTTPException) as refused:
            budget.read_member(zf, b)
    assert refused.value.status_code == 413
