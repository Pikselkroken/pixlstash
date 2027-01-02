"""The v1.11 Phase 3 folder-structure commit.

One module-scoped ``Server`` covers the whole flow: run a real Phase 2 read
over a tiny real folder tree, accept a mapping over it, commit, and check what
came out the other side - a reference folder indexed in place, the accepted
projects/people/sets/tags, every picture linked, and **the release's headline,
asserted rather than eyeballed: not one file on disk moved, was renamed, or
changed a byte.**
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import time
from types import SimpleNamespace

import pytest
from sqlmodel import select

from pixlstash.db_models import Picture, Tag
from pixlstash.services.library_settings_service import (
    get_caption_sync,
    set_caption_sync,
)
from pixlstash.server import Server
from tests.utils import named_pipe
from tests.authz_guard import assert_real_route, no_spa_fallback  # noqa: F401

API = "/api/v1"
_READ = f"{API}/folder-structure/read"
_READ_STATUS = f"{API}/folder-structure/read/status"
_COMMIT = f"{API}/folder-structure/commit"
_COMMIT_STATUS = f"{API}/folder-structure/commit/status"

pytestmark = pytest.mark.usefixtures("no_spa_fallback")


def _make_tree(root: str, spec: dict) -> None:
    """Real (tiny) files on disk - see test_folder_structure_read.py's twin."""
    from PIL import Image

    for rel, files in spec.items():
        folder = os.path.join(root, *rel.split("/")) if rel else root
        os.makedirs(folder, exist_ok=True)
        for name in files:
            path = os.path.join(folder, name)
            if os.path.splitext(name)[1].lower() in (".jpg", ".jpeg", ".png"):
                Image.new("RGB", (16, 16), (32, 64, 96)).save(path)
            else:
                with open(path, "w") as fh:
                    fh.write("a caption")


def _snapshot(root: str) -> dict:
    """Every file under *root*: relative path -> (size, content hash).

    Not mtime - a read-only walk must not perturb it, but asserting on it
    anyway would be asserting on noise the OS itself introduces (atime-linked
    mtime updates on some filesystems). Content is what "not one byte changed"
    actually means.
    """
    out = {}
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in sorted(filenames):
            path = os.path.join(dirpath, name)
            rel = os.path.relpath(path, root).replace(os.sep, "/")
            with open(path, "rb") as fh:
                digest = hashlib.sha256(fh.read()).hexdigest()
            out[rel] = (os.path.getsize(path), digest)
    return out


@pytest.fixture(scope="module")
def owner_env():
    tmp = tempfile.TemporaryDirectory()
    cfg = os.path.join(tmp.name, "server-config.json")
    with open(cfg, "w") as fh:
        json.dump({"port": 8000, "trusted_proxies": ["testclient"]}, fh)
    server = Server(cfg)
    server.__enter__()
    try:
        from starlette.testclient import TestClient

        owner = TestClient(server.api, raise_server_exceptions=True)
        login = owner.post(
            f"{API}/login",
            json={"username": "owner", "password": "example-owner-password"},
        )
        assert login.status_code == 200, login.text
        yield {"server": server, "owner": owner, "tmp": tmp.name}
    finally:
        server.__exit__(None, None, None)
        tmp.cleanup()


def _drain_read(owner, task_id, timeout_s: float = 30.0):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        response = owner.get(_READ_STATUS, params={"task_id": task_id})
        assert response.status_code == 200, response.text
        body = response.json()
        if body["status"] in ("completed", "failed", "cancelled"):
            return body
        time.sleep(0.02)
    pytest.fail(f"the read never settled: {body}")


def _drain_commit(owner, task_id, timeout_s: float = 30.0):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        response = owner.get(_COMMIT_STATUS, params={"task_id": task_id})
        assert response.status_code == 200, response.text
        body = response.json()
        if body["status"] in ("completed", "failed"):
            return body
        time.sleep(0.02)
    pytest.fail(f"the commit never settled: {body}")


def test_every_route_this_file_names_is_a_real_route(owner_env):
    app = owner_env["server"].api
    assert_real_route(app, "POST", _COMMIT)
    assert_real_route(app, "GET", _COMMIT_STATUS)


def test_committing_moves_renames_and_copies_zero_files(owner_env):
    """The release's headline. Real folders, real files, hashed before and after."""
    owner = owner_env["owner"]
    root = os.path.join(owner_env["tmp"], "zero-move-library")
    _make_tree(
        root,
        {
            "2024 Shoots/mira": ["a.jpg", "b.jpg"],
            "2024 Shoots/jonas": ["c.jpg"],
            "Datasets/mira-lora-v3": ["d.jpg", "d.txt"],
            "final": ["e.jpg"],
        },
    )
    before = _snapshot(root)
    assert len(before) == 6

    started = owner.post(_READ, json={"path": root})
    assert started.status_code == 200, started.text
    read_task_id = started.json()["task_id"]
    read_body = _drain_read(owner, read_task_id)
    assert read_body["status"] == "completed", read_body

    commit_started = owner.post(
        _COMMIT,
        json={
            "task_id": read_task_id,
            "assignments": [
                {"relative_path": "2024 Shoots", "kind": "project"},
                {"relative_path": "2024 Shoots/mira", "kind": "person"},
                {"relative_path": "2024 Shoots/jonas", "kind": "person"},
                {"relative_path": "Datasets/mira-lora-v3", "kind": "set"},
                {"relative_path": "final", "kind": "tag"},
            ],
        },
    )
    assert commit_started.status_code == 200, commit_started.text
    commit_task_id = commit_started.json()["task_id"]
    commit_body = _drain_commit(owner, commit_task_id, timeout_s=60.0)
    assert commit_body["status"] == "completed", commit_body
    result = commit_body["result"]
    # 5 images, not the 6 files in `before` - the caption sidecar (`d.txt`)
    # is not a picture and gets no Picture row of its own.
    assert result["pictures_indexed"] == 5
    assert result["projects_created"] == 1
    assert result["people_created"] == 2
    assert result["sets_created"] == 1
    assert result["tags_created"] == 1

    after = _snapshot(root)
    assert after == before, "the folder tree changed - the release's headline broke"


def test_the_accepted_mapping_actually_attaches_the_pictures(owner_env):
    owner = owner_env["owner"]
    root = os.path.join(owner_env["tmp"], "mapping-effect")
    _make_tree(root, {"2025/ines": ["a.jpg", "b.jpg"], "2025/raw": ["c.jpg"]})

    started = owner.post(_READ, json={"path": root})
    task_id = started.json()["task_id"]
    _drain_read(owner, task_id)

    commit_started = owner.post(
        _COMMIT,
        json={
            "task_id": task_id,
            "assignments": [
                {"relative_path": "2025", "kind": "project"},
                {"relative_path": "2025/ines", "kind": "person"},
                {"relative_path": "2025/raw", "kind": "tag"},
            ],
        },
    )
    commit_task_id = commit_started.json()["task_id"]
    body = _drain_commit(owner, commit_task_id, timeout_s=60.0)
    assert body["status"] == "completed", body

    projects = owner.get(f"{API}/projects").json()
    assert any(p["name"] == "2025" for p in projects)

    characters = owner.get(f"{API}/characters").json()
    names = {c["name"] for c in characters}
    assert "ines" in names


def test_recommitting_a_completed_read_is_refused_and_creates_nothing_twice(owner_env):
    """The one-shot invariant integration_architecture.md §20.2 documents.

    Not vacuous: without the `committed` guard this would create a second
    "2026" Project and a second "kai" Character, so the count assertions
    below fail if the guard is ever removed or the check-and-set race reopens.
    """
    owner = owner_env["owner"]
    root = os.path.join(owner_env["tmp"], "recommit-refused")
    _make_tree(root, {"2026/kai": ["a.jpg", "b.jpg"]})

    started = owner.post(_READ, json={"path": root})
    task_id = started.json()["task_id"]
    _drain_read(owner, task_id)

    assignments = [
        {"relative_path": "2026", "kind": "project"},
        {"relative_path": "2026/kai", "kind": "person"},
    ]
    first = owner.post(_COMMIT, json={"task_id": task_id, "assignments": assignments})
    assert first.status_code == 200, first.text
    body = _drain_commit(owner, first.json()["task_id"], timeout_s=60.0)
    assert body["status"] == "completed", body

    second = owner.post(_COMMIT, json={"task_id": task_id, "assignments": assignments})
    assert second.status_code == 409, second.text

    projects = [p for p in owner.get(f"{API}/projects").json() if p["name"] == "2026"]
    assert len(projects) == 1, "recommitting duplicated the Project"
    characters = [
        c for c in owner.get(f"{API}/characters").json() if c["name"] == "kai"
    ]
    assert len(characters) == 1, "recommitting duplicated the Character"


def test_a_malformed_commit_does_not_burn_the_read_s_one_commit(owner_env):
    """A 400 on bad input must not mark the read committed - the owner has
    to be able to fix `assignments` and try again."""
    owner = owner_env["owner"]
    root = os.path.join(owner_env["tmp"], "malformed-then-retry")
    _make_tree(root, {"": ["a.jpg"]})

    started = owner.post(_READ, json={"path": root})
    task_id = started.json()["task_id"]
    _drain_read(owner, task_id)

    bad = owner.post(
        _COMMIT,
        json={
            "task_id": task_id,
            "assignments": [{"relative_path": "", "kind": "nope"}],
        },
    )
    assert bad.status_code == 400, bad.text

    good = owner.post(_COMMIT, json={"task_id": task_id, "assignments": []})
    assert good.status_code == 200, good.text
    _drain_commit(owner, good.json()["task_id"], timeout_s=60.0)


def test_committing_a_path_already_registered_and_scanned_is_refused(owner_env):
    """Backend §24.2's reuse-vs-refuse rule: a folder that already completed a scan
    (an unrelated reference folder, or an earlier commit of the same path
    from a since-cancelled read run again) must not be silently reused -
    that would apply the new mapping to whatever is indexed already, not to
    what this read found."""
    owner = owner_env["owner"]
    root = os.path.join(owner_env["tmp"], "already-a-reference-folder")
    _make_tree(root, {"": ["a.jpg"]})

    add = owner.post(f"{API}/reference-folders", json={"folder": root})
    assert add.status_code == 200, add.text

    def _scanned():
        r = owner.get(f"{API}/reference-folders")
        assert r.status_code == 200, r.text
        row = next(rf for rf in r.json()["folders"] if rf["folder"] == root)
        return row["last_scanned"] is not None

    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline and not _scanned():
        time.sleep(0.05)
    assert _scanned(), "the plain reference-folder route never finished its own scan"

    started = owner.post(_READ, json={"path": root})
    task_id = started.json()["task_id"]
    _drain_read(owner, task_id)

    commit_started = owner.post(_COMMIT, json={"task_id": task_id, "assignments": []})
    assert commit_started.status_code == 200, commit_started.text
    body = _drain_commit(owner, commit_started.json()["task_id"], timeout_s=60.0)
    assert body["status"] == "failed", body
    assert "already a reference folder" in body["error"]


def test_a_second_commit_while_one_runs_is_a_409(owner_env, monkeypatch):
    import pixlstash.services.folder_structure_commit_service as commit_service

    owner = owner_env["owner"]
    root = os.path.join(owner_env["tmp"], "concurrent-commit")
    _make_tree(root, {"": ["a.jpg"]})

    started = owner.post(_READ, json={"path": root})
    task_id = started.json()["task_id"]
    _drain_read(owner, task_id)

    release = {"go": False}
    real_wait = commit_service.wait_for_first_scan

    def blocked_wait(*args, **kwargs):
        deadline = time.monotonic() + 5.0
        while not release["go"] and time.monotonic() < deadline:
            time.sleep(0.01)
        return real_wait(*args, **kwargs)

    monkeypatch.setattr(commit_service, "wait_for_first_scan", blocked_wait)

    first = owner.post(_COMMIT, json={"task_id": task_id, "assignments": []})
    assert first.status_code == 200, first.text
    try:
        second = owner.post(_COMMIT, json={"task_id": task_id, "assignments": []})
        assert second.status_code == 409, second.text
    finally:
        release["go"] = True
        _drain_commit(owner, first.json()["task_id"], timeout_s=60.0)


def test_a_commit_whose_worker_cannot_start_is_not_left_running(owner_env, monkeypatch):
    """A switch refused for another reason must not name this commit."""
    import pixlstash.services.folder_structure_commit_service as svc
    from pixlstash.routes import folder_structure as folder_routes

    class _Unstartable:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            raise RuntimeError("can't start new thread")

    server = owner_env["server"]
    owner = owner_env["owner"]
    root = os.path.join(owner_env["tmp"], "unstartable-commit")
    _make_tree(root, {"": ["a.jpg"]})
    started = owner.post(_READ, json={"path": root})
    read_task_id = started.json()["task_id"]
    _drain_read(owner, read_task_id)

    monkeypatch.setattr(
        folder_routes, "threading", SimpleNamespace(Thread=_Unstartable)
    )
    with pytest.raises(RuntimeError, match="can't start new thread"):
        owner.post(_COMMIT, json={"task_id": read_task_id, "assignments": []})
    task_id = server.folder_structure_commit["task_id"]
    try:
        status = owner.get(_COMMIT_STATUS, params={"task_id": task_id})
        assert status.json()["status"] == "failed", status.json()
        assert server.library_switch._what_is_holding_the_library() is None
    finally:
        svc.settle_pending_commit(server, task_id, "abandoned")


def test_a_commit_can_be_given_the_read_s_own_result(owner_env):
    """The desktop's first run reads the folder on one server process and
    restarts the backend onto the GPU runtime before the owner answers the
    mapping questions, so the task that produced the answer is gone. The
    result is what survives, and it is enough to commit."""
    owner = owner_env["owner"]
    root = os.path.join(owner_env["tmp"], "handed-back-result")
    _make_tree(root, {"2024 Shoots/mira": ["a.jpg", "b.jpg"]})

    started = owner.post(_READ, json={"path": root})
    read_task_id = started.json()["task_id"]
    read_body = _drain_read(owner, read_task_id)
    assert read_body["status"] == "completed", read_body
    result = read_body["result"]

    # The task is never named: this is the request a restarted server sees.
    commit_started = owner.post(
        _COMMIT,
        json={
            "read_result": result,
            "assignments": [
                {"relative_path": "2024 Shoots", "kind": "project"},
                {"relative_path": "2024 Shoots/mira", "kind": "person"},
            ],
        },
    )
    assert commit_started.status_code == 200, commit_started.text
    commit_body = _drain_commit(owner, commit_started.json()["task_id"], timeout_s=60.0)
    assert commit_body["status"] == "completed", commit_body
    assert commit_body["result"]["projects_created"] == 1
    assert commit_body["result"]["people_created"] == 1


def test_a_commit_needs_exactly_one_of_the_two(owner_env):
    owner = owner_env["owner"]

    neither = owner.post(_COMMIT, json={"assignments": []})
    assert neither.status_code == 400, neither.text
    assert "either" in neither.json()["detail"].lower()

    both = owner.post(
        _COMMIT,
        json={
            "task_id": "read-1",
            "read_result": {"root": {"path": "/tmp"}},
            "assignments": [],
        },
    )
    assert both.status_code == 400, both.text


def test_a_handed_back_result_without_a_root_is_refused(owner_env):
    """Refused here with a 400, rather than inside the task with a traceback."""
    owner = owner_env["owner"]

    response = owner.post(
        _COMMIT, json={"read_result": {"picture_count": 3}, "assignments": []}
    )

    assert response.status_code == 400, response.text
    assert "root" in response.json()["detail"].lower()


def test_a_handed_back_result_without_a_usable_picture_count_is_refused(owner_env):
    """Missing, text, or past SQLite's integer range: each is a 400, before
    the commit slot is taken. A count SQLite cannot store would otherwise
    fail after the slot is set, and every later commit would get a 409."""
    owner = owner_env["owner"]
    root = os.path.join(owner_env["tmp"], "no-usable-count")
    _make_tree(root, {"": ["a.jpg"]})

    for picture_count in (None, "abc", 2**63):
        read_result = {"root": {"path": root}}
        if picture_count is not None:
            read_result["picture_count"] = picture_count
        response = owner.post(
            _COMMIT, json={"read_result": read_result, "assignments": []}
        )
        assert response.status_code == 400, (picture_count, response.text)
        assert "picture count" in response.json()["detail"].lower()


def test_an_unknown_read_task_id_is_a_404(owner_env):
    r = owner_env["owner"].post(_COMMIT, json={"task_id": "nope", "assignments": []})
    assert r.status_code == 404, r.text


def test_an_unsettled_read_is_refused(owner_env):
    """A commit against a read still `running` is refused, not queued.

    The background read has already settled by the time this test forces the
    slot's status back to `running` - nothing else will touch it again - so
    the override is restored afterwards rather than "drained": there is
    nothing left to drain.
    """
    owner = owner_env["owner"]
    server = owner_env["server"]
    root = os.path.join(owner_env["tmp"], "still-scanning")
    _make_tree(root, {"": ["a.jpg"]})

    started = owner.post(_READ, json={"path": root})
    task_id = started.json()["task_id"]
    _drain_read(owner, task_id)
    with server.folder_structure_lock:
        server.folder_structure_read["status"] = "running"
    try:
        r = owner.post(_COMMIT, json={"task_id": task_id, "assignments": []})
        assert r.status_code == 409, r.text
    finally:
        with server.folder_structure_lock:
            server.folder_structure_read["status"] = "completed"


def test_an_unknown_commit_status_task_id_is_a_404(owner_env):
    r = owner_env["owner"].get(_COMMIT_STATUS, params={"task_id": "nope"})
    assert r.status_code == 404, r.text


def test_local_import_mode_imports_as_managed_pictures_and_assigns(owner_env):
    """`mode="local_import"`: the "Add a library" bugfix. Pictures already
    inside the library's own `image_root` become ordinary MANAGED pictures -
    no reference folder - with the same entity-assignment semantics as
    `mode="reference"`."""
    server = owner_env["server"]
    owner = owner_env["owner"]
    root = os.path.join(server.vault.image_root, "local-import-library")
    _make_tree(root, {"2027/nova": ["a.jpg", "b.jpg"], "2027/raw": ["c.jpg"]})
    before = _snapshot(root)
    assert len(before) == 3

    started = owner.post(_READ, json={"path": root})
    assert started.status_code == 200, started.text
    read_task_id = started.json()["task_id"]
    _drain_read(owner, read_task_id)

    before_refs = owner.get(f"{API}/reference-folders").json()["folders"]

    commit_started = owner.post(
        _COMMIT,
        json={
            "task_id": read_task_id,
            "mode": "local_import",
            "assignments": [
                {"relative_path": "2027", "kind": "project"},
                {"relative_path": "2027/nova", "kind": "person"},
                {"relative_path": "2027/raw", "kind": "tag"},
            ],
        },
    )
    assert commit_started.status_code == 200, commit_started.text
    body = _drain_commit(owner, commit_started.json()["task_id"], timeout_s=60.0)
    assert body["status"] == "completed", body
    result = body["result"]
    assert result["reference_folder_id"] is None, (
        "local_import must not use a ref folder"
    )
    assert result["pictures_indexed"] == 3
    assert result["projects_created"] == 1
    assert result["people_created"] == 1
    assert result["tags_created"] == 1

    after_refs = owner.get(f"{API}/reference-folders").json()["folders"]
    assert [f["id"] for f in after_refs] == [f["id"] for f in before_refs], (
        "local_import must not register a reference folder"
    )

    projects = owner.get(f"{API}/projects").json()
    assert any(p["name"] == "2027" for p in projects)
    characters = owner.get(f"{API}/characters").json()
    assert any(c["name"] == "nova" for c in characters)

    # The originals are untouched - no move, rename or copy, and since #1164
    # not even a thumbnail beside them: those land in the library's own
    # `.pixlstash-thumbnails/`, one per imported image.
    assert _snapshot(root) == before, (
        "local_import must move, rename, copy or write zero files in the folder"
    )
    from pixlstash.utils.image_processing.image_utils import ImageUtils

    for relative in ("2027/nova/a.jpg", "2027/nova/b.jpg", "2027/raw/c.jpg"):
        stored = f"local-import-library/{relative}"
        thumb = ImageUtils.get_thumbnail_path(server.vault.image_root, stored)
        assert os.path.isfile(thumb), f"{relative} should have a thumbnail at {thumb}"


def test_local_import_reads_the_confirmed_caption_files(owner_env):
    """The owner's answers decide what a caption file is: a confirmed tags
    file becomes the picture's tags, a confirmed description file its
    description, and an ignored pattern is never opened however tag-like it
    reads. A picture with no tags file waits for the tagger under the
    sentinel."""
    from sqlmodel import select

    from pixlstash.db_models import Picture, Tag
    from pixlstash.db_models.tag import TAG_PENDING_SENTINEL

    server = owner_env["server"]
    owner = owner_env["owner"]
    root = os.path.join(server.vault.image_root, "captioned-library")
    _make_tree(root, {"": ["a.jpg", "a.txt", "a_notes.txt", "b.jpg", "b_caption.txt"]})
    with open(os.path.join(root, "a.txt"), "w") as fh:
        fh.write("1girl, red_hair, solo\n")
    with open(os.path.join(root, "a_notes.txt"), "w") as fh:
        fh.write("reshoot, tighter crop\n")
    with open(os.path.join(root, "b_caption.txt"), "w") as fh:
        fh.write("A woman by a window.\n")

    started = owner.post(_READ, json={"path": root})
    read_task_id = started.json()["task_id"]
    read = _drain_read(owner, read_task_id)
    assert {row["suffix"] for row in read["result"]["captions"]} == {
        ".txt",
        "_notes.txt",
        "_caption.txt",
    }

    commit_started = owner.post(
        _COMMIT,
        json={
            "task_id": read_task_id,
            "mode": "local_import",
            "assignments": [],
            "captions": [
                {"suffix": ".txt", "kind": "tags"},
                {"suffix": "_notes.txt", "kind": "ignore"},
                {"suffix": "_caption.txt", "kind": "description"},
            ],
        },
    )
    assert commit_started.status_code == 200, commit_started.text
    body = _drain_commit(owner, commit_started.json()["task_id"], timeout_s=60.0)
    assert body["status"] == "completed", body

    def read_rows(session):
        pics = {
            os.path.basename(p.file_path): p
            for p in session.exec(
                select(Picture).where(
                    Picture.file_path.startswith("captioned-library/")
                )
            )
        }
        tags = {
            name: {
                t.tag: t.source
                for t in session.exec(select(Tag).where(Tag.picture_id == pic.id))
            }
            for name, pic in pics.items()
        }
        return pics, tags

    pics, tags = server.vault.db.run_task(read_rows)
    assert tags["a.jpg"] == {"1girl": "human", "red hair": "human", "solo": "human"}
    assert pics["a.jpg"].tags_file == os.path.join(root, "a.txt")
    assert pics["a.jpg"].description is None, "an ignored pattern is never read"
    assert tags["b.jpg"] == {TAG_PENDING_SENTINEL: None}
    assert pics["b.jpg"].description == "A woman by a window."


def test_local_import_does_not_read_a_caption_linked_out_of_the_library(
    owner_env, tmp_path
):
    """A caption file that is a link to a file outside the library is not
    read into the picture; a caption file in the library still is."""
    server = owner_env["server"]
    owner = owner_env["owner"]
    secret = str(tmp_path / "secret.txt")
    with open(secret, "w") as fh:
        fh.write("test-hunter2 is the password\n")
    root = os.path.join(server.vault.image_root, "linked-caption-library")
    _make_tree(root, {"": ["a.jpg", "b.jpg", "b_caption.txt"]})
    os.symlink(secret, os.path.join(root, "a_caption.txt"))
    with open(os.path.join(root, "b_caption.txt"), "w") as fh:
        fh.write("A woman by a window.\n")

    started = owner.post(_READ, json={"path": root})
    read_task_id = started.json()["task_id"]
    _drain_read(owner, read_task_id)
    commit_started = owner.post(
        _COMMIT,
        json={
            "task_id": read_task_id,
            "mode": "local_import",
            "assignments": [],
            "captions": [{"suffix": "_caption.txt", "kind": "description"}],
        },
    )
    assert commit_started.status_code == 200, commit_started.text
    body = _drain_commit(owner, commit_started.json()["task_id"], timeout_s=60.0)
    assert body["status"] == "completed", body

    pics = server.vault.db.run_task(
        lambda session: {
            os.path.basename(p.file_path): p
            for p in session.exec(
                select(Picture).where(
                    Picture.file_path.startswith("linked-caption-library/")
                )
            )
        }
    )
    assert (pics["a.jpg"].description, pics["a.jpg"].description_file) == (None, None)
    assert pics["b.jpg"].description == "A woman by a window."


def test_local_import_with_no_caption_answer_follows_the_library_switch(owner_env):
    """A commit that carries no caption answer reads what the library's
    caption switches allow. Wrong if, with them off, a ComfyUI prompt beside
    the picture becomes its tags."""
    server = owner_env["server"]
    owner = owner_env["owner"]
    before = get_caption_sync(server.vault.db)
    set_caption_sync(server.vault.db, sync_tags=False, sync_descriptions=False)
    try:
        root = os.path.join(server.vault.image_root, "unanswered-captions")
        _make_tree(root, {"": ["p.jpg", "p.txt"]})
        with open(os.path.join(root, "p.txt"), "w") as fh:
            fh.write("masterpiece, (score_9:1.2), <lora:test-style:0.8>\n")

        read_task_id = owner.post(_READ, json={"path": root}).json()["task_id"]
        _drain_read(owner, read_task_id)
        commit_started = owner.post(
            _COMMIT,
            json={"task_id": read_task_id, "mode": "local_import", "assignments": []},
        )
        assert commit_started.status_code == 200, commit_started.text
        body = _drain_commit(owner, commit_started.json()["task_id"], timeout_s=60.0)
        assert body["status"] == "completed", body

        def read(session):
            pic = session.exec(
                select(Picture).where(
                    Picture.file_path.startswith("unanswered-captions/")
                )
            ).one()
            tags = session.exec(select(Tag.tag).where(Tag.picture_id == pic.id))
            return pic.tags_file, set(tags.all())

        tags_file, tags = server.vault.db.run_task(read)
        assert tags_file is None, "the prompt file was read as a tags file"
        assert "masterpiece" not in tags, tags
    finally:
        set_caption_sync(server.vault.db, **before)


def test_captions_are_refused_in_reference_mode_and_validated(owner_env):
    from pixlstash.services import folder_structure_commit_service as commit_service

    owner = owner_env["owner"]
    root = os.path.join(owner_env["tmp"], "captions-reference")
    _make_tree(root, {"": ["a.jpg", "a.txt"]})
    started = owner.post(_READ, json={"path": root})
    read_task_id = started.json()["task_id"]
    _drain_read(owner, read_task_id)

    refused = owner.post(
        _COMMIT, json={"task_id": read_task_id, "mode": "reference", "captions": []}
    )
    assert refused.status_code == 400, refused.text
    assert "local_import" in refused.json()["detail"]

    for bad in (
        [{"suffix": "../x", "kind": "tags"}],
        [{"suffix": ".txt", "kind": "x"}],
    ):
        with pytest.raises(commit_service.CommitError):
            commit_service.parse_captions(bad)
    assert commit_service.parse_captions(None) is None
    assert commit_service.parse_captions([]) == []


def test_local_import_wakes_the_planner_as_each_chunk_lands(
    owner_env, monkeypatch, caplog
):
    """Workers must start on the first indexed chunk, not on the commit's end.

    The planner sweeps only on a wake or when its backoff expires, and an idle
    library has it parked at `MAX_INTERVAL_S`. The chunk inserts alone never
    woke it, so every finder sat out the whole indexing stage and the AI work
    began on the end-of-commit notify - measured: first task submitted the
    same second the commit reported `done`, for imports up to ten seconds long.
    """
    from pixlstash.services import folder_structure_commit_service as commit_service

    server = owner_env["server"]
    root = os.path.join(server.vault.image_root, "local-import-wakes")
    _make_tree(root, {"": ["a.jpg", "b.jpg"]})

    wakes = []
    monkeypatch.setattr(server.vault, "wake", lambda: wakes.append(1))
    with caplog.at_level("INFO", logger=commit_service.logger.name):
        ids = commit_service.local_import_pictures(server, root, expected_pictures=2)

    assert len(ids) == 2
    assert wakes, "the chunk landed without waking the WorkPlanner"
    # The pass summary that says where an import's time went, read next to
    # the planner's [PIPELINE_PASS] line.
    summary = [
        r.getMessage() for r in caplog.records if "[IMPORT_PASS]" in r.getMessage()
    ]
    assert summary and "pictures=2 reused=0" in summary[-1], summary


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no named pipes on Windows")
def test_local_import_does_not_read_a_named_pipe(owner_env):
    """Opening a named pipe to read waits for a writer, so one named like a
    picture would hold the import at its hash."""
    from pixlstash.services import folder_structure_commit_service as commit_service

    server = owner_env["server"]
    root = os.path.join(server.vault.image_root, "local-import-pipe")
    _make_tree(root, {"": ["a.jpg"]})

    with named_pipe(os.path.join(root, "pipe.jpg")) as freed:
        ids = commit_service.local_import_pictures(server, root, expected_pictures=1)

    assert freed == [], "the import opened the named pipe"
    assert len(ids) == 1


@pytest.mark.skipif(sys.platform != "linux", reason="needs a non-UTF-8 file name")
def test_a_name_that_cannot_be_stored_is_left_out_of_picker_read_and_import(owner_env):
    """One such name used to stop the folder picker, the read's status and the
    import for everything beside it."""
    server, owner = owner_env["server"], owner_env["owner"]
    root = os.path.join(server.vault.image_root, "odd-names")
    _make_tree(root, {"": ["a.jpg"], "Trip": ["b.jpg"], "odd": ["c.jpg"]})
    raw = os.fsencode(root)
    with open(os.path.join(raw, b"a.jpg"), "rb") as source:
        picture = source.read()
    for name in (b"caf\xe9.jpg", b"a_\xe9.txt"):
        with open(os.path.join(raw, name), "wb") as target:
            target.write(picture)
    os.rename(os.path.join(raw, b"odd"), os.path.join(raw, b"\xe9t\xe9"))

    listing = owner.get(f"{API}/filesystem/browse", params={"path": root})
    assert listing.status_code == 200, listing.text
    assert [entry["name"] for entry in listing.json()["entries"]] == ["Trip"]

    started = owner.post(_READ, json={"path": root})
    read = _drain_read(owner, started.json()["task_id"])
    assert read["result"]["picture_count"] == 2, read
    committed = owner.post(
        _COMMIT,
        json={
            "task_id": started.json()["task_id"],
            "mode": "local_import",
            "assignments": [],
        },
    )
    body = _drain_commit(owner, committed.json()["task_id"])
    assert body["status"] == "completed", body
    assert body["result"]["pictures_indexed"] == 2


def test_local_import_skips_dot_folders(owner_env):
    """A vault's own caches (`.ref_thumbs/`, `.pixlstash` sidecars) can sit
    right inside `image_root`, which `local_import`'s root commonly IS. A
    `.webp` thumbnail in one of those is a supported extension - without the
    same dot-folder prune the Phase 2 read already does, local_import would
    walk straight into it and import PixlStash's own cache files as if they
    were the owner's pictures."""
    server = owner_env["server"]
    owner = owner_env["owner"]
    root = os.path.join(server.vault.image_root, "dot-folder-prune")
    _make_tree(root, {"visible": ["a.jpg"]})
    hidden_dir = os.path.join(root, ".ref_thumbs")
    os.makedirs(hidden_dir, exist_ok=True)
    from PIL import Image

    Image.new("RGB", (16, 16), (1, 2, 3)).save(os.path.join(hidden_dir, "cached.webp"))

    started = owner.post(_READ, json={"path": root})
    assert started.status_code == 200, started.text
    task_id = started.json()["task_id"]
    _drain_read(owner, task_id)

    commit_started = owner.post(
        _COMMIT, json={"task_id": task_id, "mode": "local_import", "assignments": []}
    )
    assert commit_started.status_code == 200, commit_started.text
    body = _drain_commit(owner, commit_started.json()["task_id"], timeout_s=30.0)
    assert body["status"] == "completed", body
    assert body["result"]["pictures_indexed"] == 1, (
        "the hidden folder's file must not be imported"
    )


def test_local_import_skips_the_librarys_own_folders(owner_env):
    """`tmp/` holds the set and face thumbnail caches; `snapshots/` the vault
    copies. Neither is the owner's pictures. A real import of a library root
    indexed 24 cache thumbnails as pictures before this."""
    owner, server = owner_env["owner"], owner_env["server"]
    root = server.vault.image_root
    _make_tree(
        root,
        {
            "own-folders/Trip": ["a.jpg"],
            "tmp/set_thumbnails": ["picture_set_1.webp"],
            "tmp/face_thumbnails": ["character_1.png"],
            "snapshots/2026-01-01": ["stray.jpg"],
        },
    )

    started = owner.post(_READ, json={"path": root})
    read_task_id = started.json()["task_id"]
    read = _drain_read(owner, read_task_id)
    assert read["status"] == "completed", read
    walked = {
        f["relative_path"]
        for level in read["result"]["levels"]
        for f in level["folders"]
    }
    assert not any(p == "tmp" or p.startswith("tmp/") for p in walked), walked
    assert not any(p == "snapshots" or p.startswith("snapshots/") for p in walked)

    commit_started = owner.post(
        _COMMIT,
        json={"task_id": read_task_id, "assignments": [], "mode": "local_import"},
    )
    assert commit_started.status_code == 200, commit_started.text
    assert (
        _drain_commit(owner, commit_started.json()["task_id"], timeout_s=60.0)["status"]
        == "completed"
    )

    from sqlmodel import select

    from pixlstash.db_models.picture import Picture

    paths = server.vault.db.run_immediate_read_task(
        lambda s: [p for p in s.exec(select(Picture.file_path)).all()]
    )
    assert "own-folders/Trip/a.jpg" in paths
    assert not any(p.startswith(("tmp/", "snapshots/")) for p in paths), [
        p for p in paths if p.startswith(("tmp/", "snapshots/"))
    ]


def test_the_read_and_the_local_import_agree_about_cached_renders(owner_env):
    """The read's count is the commit's total, and a local import does not
    index the renders the picture route caches beside the library's pictures."""
    from sqlmodel import select

    from pixlstash.db_models.picture import Picture

    owner, server = owner_env["owner"], owner_env["server"]
    root = os.path.join(server.vault.image_root, "render-parity")
    _make_tree(root, {"Trip": ["a.jpg", "a_oriented-v2.jpg", "a_watermarked-v3.jpg"]})

    started = owner.post(_READ, json={"path": root})
    assert started.status_code == 200, started.text
    read_task_id = started.json()["task_id"]
    read = _drain_read(owner, read_task_id)
    assert read["status"] == "completed", read

    commit_started = owner.post(
        _COMMIT,
        json={"task_id": read_task_id, "assignments": [], "mode": "local_import"},
    )
    assert commit_started.status_code == 200, commit_started.text
    body = _drain_commit(owner, commit_started.json()["task_id"], timeout_s=60.0)
    assert body["status"] == "completed", body

    indexed = server.vault.db.run_immediate_read_task(
        lambda s: [
            p
            for p in s.exec(select(Picture.file_path)).all()
            if p and p.startswith("render-parity/")
        ]
    )
    assert indexed == ["render-parity/Trip/a.jpg"], indexed
    assert read["result"]["picture_count"] == len(indexed)


def test_local_import_mode_refuses_a_root_outside_image_root(owner_env):
    """local_import must never be reachable against an external folder - that
    is exactly what mode="reference" (register_reference_folder) is for, and
    routes.reference_folders already refuses the opposite direction (a
    reference folder that equals or contains image_root)."""
    owner = owner_env["owner"]
    root = os.path.join(owner_env["tmp"], "outside-image-root-for-local-import")
    _make_tree(root, {"": ["a.jpg"]})

    started = owner.post(_READ, json={"path": root})
    assert started.status_code == 200, started.text
    task_id = started.json()["task_id"]
    _drain_read(owner, task_id)

    commit_started = owner.post(
        _COMMIT,
        json={"task_id": task_id, "mode": "local_import", "assignments": []},
    )
    assert commit_started.status_code == 200, commit_started.text
    body = _drain_commit(owner, commit_started.json()["task_id"], timeout_s=30.0)
    assert body["status"] == "failed", body
    assert "library's own folder" in body["error"], body


def test_reference_mode_refuses_the_librarys_own_folder(owner_env):
    """The mirror of the test above: the library's own storage is indexed in
    place and never registered as a reference folder. The wizard used to
    default to mode="reference", and pointed at image_root it registered the
    whole library as one reference folder - with absolute paths on every row
    and "remove" on that folder deleting all of them. Refused at the route."""
    server = owner_env["server"]
    owner = owner_env["owner"]
    root = os.path.join(server.vault.image_root, "own-folder-as-reference")
    _make_tree(root, {"2028/shoot": ["a.jpg"]})

    started = owner.post(_READ, json={"path": root})
    assert started.status_code == 200, started.text
    task_id = started.json()["task_id"]
    _drain_read(owner, task_id)

    before_refs = owner.get(f"{API}/reference-folders").json()["folders"]
    refused = owner.post(
        _COMMIT, json={"task_id": task_id, "mode": "reference", "assignments": []}
    )
    assert refused.status_code == 400, refused.text
    assert "library's own storage" in refused.json()["detail"]
    after_refs = owner.get(f"{API}/reference-folders").json()["folders"]
    assert [f["id"] for f in after_refs] == [f["id"] for f in before_refs], (
        "the refusal must register nothing"
    )

    # The same read still commits the right way.
    accepted = owner.post(
        _COMMIT, json={"task_id": task_id, "mode": "local_import", "assignments": []}
    )
    assert accepted.status_code == 200, accepted.text
    body = _drain_commit(owner, accepted.json()["task_id"], timeout_s=60.0)
    assert body["status"] == "completed", body


def test_a_picture_frozen_by_a_locked_set_is_skipped_not_filed(owner_env):
    """`local_import` may be handed pictures indexed before the wizard ran, so
    some can already sit in a locked set. Those are skipped; the rest of the
    folder is still filed."""
    from pixlstash.db_models.picture import Picture
    from pixlstash.db_models.picture_set import PictureSet, PictureSetMember
    from pixlstash.db_models.tag import Tag
    from pixlstash.services.folder_structure_commit_service import (
        Assignment,
        CommitResult,
        _link_pictures,
    )
    from sqlmodel import select

    server = owner_env["server"]
    image_root = server.vault.image_root

    def scenario(session):
        frozen = Picture(file_path="locked-set-skip/gallery/frozen.jpg")
        free = Picture(file_path="locked-set-skip/gallery/free.jpg")
        session.add(frozen)
        session.add(free)
        session.flush()
        locked_set = PictureSet(name="frozen-by-a-lock", locked=True)
        session.add(locked_set)
        session.flush()
        session.add(PictureSetMember(set_id=locked_set.id, picture_id=frozen.id))
        session.flush()

        _link_pictures(
            session,
            [frozen, free],
            [Assignment(relative_path="gallery", kind="tag")],
            os.path.join(image_root, "locked-set-skip"),
            image_root,
            CommitResult(),
        )
        session.commit()

        tagged = set(
            session.exec(
                select(Tag.picture_id).where(Tag.picture_id.in_([frozen.id, free.id]))
            ).all()
        )
        return frozen.id, free.id, tagged

    frozen_id, free_id, tagged = server.vault.db.run_task(scenario)
    assert free_id in tagged, "an unlocked picture must still be filed"
    assert frozen_id not in tagged, "a picture frozen by a locked set must be skipped"


def test_a_folder_matched_to_a_locked_set_adds_no_member(owner_env):
    """A folder accepted as an existing set that is locked files its pictures
    into no set; a folder matched to an unlocked set still does."""
    from pixlstash.db_models.picture import Picture
    from pixlstash.db_models.picture_set import PictureSet, PictureSetMember
    from pixlstash.services.folder_structure_commit_service import (
        Assignment,
        CommitResult,
        _link_pictures,
    )
    from sqlmodel import select

    server = owner_env["server"]
    image_root = server.vault.image_root

    def scenario(session):
        into_locked = Picture(file_path="locked-target/frozen/a.jpg")
        into_open = Picture(file_path="locked-target/open/b.jpg")
        locked_set = PictureSet(name="locked-target-frozen", locked=True)
        open_set = PictureSet(name="locked-target-open")
        session.add_all([into_locked, into_open, locked_set, open_set])
        session.flush()

        _link_pictures(
            session,
            [into_locked, into_open],
            [
                Assignment(relative_path="frozen", kind="set", match_id=locked_set.id),
                Assignment(relative_path="open", kind="set", match_id=open_set.id),
            ],
            os.path.join(image_root, "locked-target"),
            image_root,
            result,
        )
        session.commit()

        def members(set_id):
            return session.exec(
                select(PictureSetMember.picture_id).where(
                    PictureSetMember.set_id == set_id
                )
            ).all()

        return (
            members(locked_set.id),
            members(open_set.id),
            into_open.id,
            locked_set.id,
        )

    result = CommitResult()
    locked_members, open_members, into_open_id, locked_set_id = (
        server.vault.db.run_task(scenario)
    )
    assert locked_members == [], "a locked set's membership cannot change"
    assert open_members == [into_open_id], "an unlocked set must still be filed"
    assert result.as_dict()["skipped_locked_set_ids"] == [locked_set_id], (
        "the result must say which matched set was locked"
    )


def test_a_folder_tag_survives_the_tagger_reaching_the_picture(owner_env):
    """The commit runs while the tagger is still draining the import.

    Every freshly indexed picture carries TAG_PENDING_SENTINEL, and when
    `TagTask` reaches one it deletes the picture's whole Tag set and rewrites
    it from `model_tags | human_POS - human_NEG`. A folder tag the owner just
    accepted is not a model tag, so unless the commit records it in the human
    label ledger the tagger silently deletes it minutes later. Without the
    `record_human_label` call in `_link_pictures` this test fails on the
    "gallery" assertion: only the model's own tag comes back.
    """
    from pixlstash.db_models.picture import Picture
    from pixlstash.db_models.tag import Tag, TAG_PENDING_SENTINEL
    from pixlstash.services.folder_structure_commit_service import (
        Assignment,
        CommitResult,
        _link_pictures,
    )
    from pixlstash.tasks.tag_task import TagTask
    from sqlmodel import select

    server = owner_env["server"]
    image_root = server.vault.image_root

    def scenario(session):
        pic = Picture(file_path="tag-survives-tagger/gallery/kept.jpg")
        session.add(pic)
        session.flush()
        # Exactly what the indexing step leaves behind for the tagger.
        session.add(Tag(picture_id=pic.id, tag=TAG_PENDING_SENTINEL))
        session.flush()

        _link_pictures(
            session,
            [pic],
            [Assignment(relative_path="gallery", kind="tag")],
            os.path.join(image_root, "tag-survives-tagger"),
            image_root,
            CommitResult(),
        )
        session.commit()

        # The tagger reaching this picture, with a model call that knows
        # nothing about the folder the owner filed it under.
        TagTask._add_tags_bulk(session, [{"pic_id": pic.id, "tags": ["outdoor"]}])

        return pic.id, set(
            session.exec(select(Tag.tag).where(Tag.picture_id == pic.id)).all()
        )

    pic_id, tags = server.vault.db.run_task(scenario)
    assert "gallery" in tags, f"the tagger erased the folder tag on {pic_id}: {tags}"
    assert "outdoor" in tags, "the tagger's own tag must still be applied"
    assert TAG_PENDING_SENTINEL not in tags, (
        "the tagger clears the sentinel it acted on"
    )


def test_a_person_lands_on_faces_extracted_before_the_mapping(owner_env):
    """Workers start while the import is still indexing, so a picture's faces
    routinely exist BEFORE the mapping assigns its folder to a person. The
    deferred `pending_character_id` was only ever resolved by the face task's
    own completion hook, which had already run; the mapping must resolve it
    itself for those pictures - and leave a not-yet-extracted picture pending
    rather than let the resolver discard it as "no faces found"."""
    from pixlstash.db_models.character import Character
    from pixlstash.db_models.face import Face
    from pixlstash.db_models.picture import Picture
    from pixlstash.services.folder_structure_commit_service import (
        Assignment,
        apply_local_mapping,
    )
    from sqlmodel import select

    server = owner_env["server"]
    image_root = server.vault.image_root
    root = os.path.join(image_root, "faces-before-mapping")

    def seed(session):
        early = Picture(file_path="faces-before-mapping/pending-person/early.jpg")
        late = Picture(file_path="faces-before-mapping/pending-person/late.jpg")
        session.add(early)
        session.add(late)
        session.flush()
        session.add(Face(picture_id=early.id, face_index=0))
        session.commit()
        return early.id, late.id

    early_id, late_id = server.vault.db.run_task(seed)

    apply_local_mapping(
        server,
        [early_id, late_id],
        [Assignment(relative_path="pending-person", kind="person")],
        root,
    )

    def check(session):
        character = session.exec(
            select(Character).where(Character.name == "pending-person")
        ).one()
        face = session.exec(select(Face).where(Face.picture_id == early_id)).one()
        early = session.get(Picture, early_id)
        late = session.get(Picture, late_id)
        return (
            character.id,
            face.character_id,
            early.pending_character_id,
            late.pending_character_id,
        )

    character_id, face_character, early_pending, late_pending = (
        server.vault.db.run_task(check)
    )
    assert face_character == character_id, "the face that already existed is assigned"
    assert early_pending is None
    assert late_pending == character_id, "a picture not yet extracted stays pending"


def test_a_mapped_person_never_takes_a_face_that_names_someone(owner_env, caplog):
    """A picture the library already had may have its faces named. The mapped
    person goes to its largest unnamed face, and a picture with a face already
    naming the person is left as it is. A picture whose every face names
    someone else keeps its faces, and the dropped person is logged."""
    from pixlstash.db_models.character import Character
    from pixlstash.db_models.face import Face
    from pixlstash.db_models.picture import Picture
    from pixlstash.services.folder_structure_commit_service import (
        Assignment,
        apply_local_mapping,
    )
    from sqlmodel import select

    server = owner_env["server"]
    root = os.path.join(server.vault.image_root, "named-faces")

    def seed(session):
        bob = Character(name="Bob")
        mira = Character(name="Mira")
        group = Picture(file_path="named-faces/mira/group.jpg")
        already = Picture(file_path="named-faces/mira/already.jpg")
        taken = Picture(file_path="named-faces/mira/taken.jpg")
        session.add_all([bob, mira, group, already, taken])
        session.flush()
        session.add_all(
            [
                Face(
                    picture_id=group.id,
                    face_index=0,
                    character_id=bob.id,
                    bbox=[0, 0, 60, 60],
                ),
                Face(picture_id=group.id, face_index=1, bbox=[0, 0, 20, 20]),
                Face(picture_id=already.id, face_index=0, bbox=[0, 0, 60, 60]),
                Face(
                    picture_id=already.id,
                    face_index=1,
                    character_id=mira.id,
                    bbox=[0, 0, 20, 20],
                ),
                Face(
                    picture_id=taken.id,
                    face_index=0,
                    character_id=bob.id,
                    bbox=[0, 0, 60, 60],
                ),
            ]
        )
        session.commit()
        return bob.id, mira.id, group.id, already.id, taken.id

    bob_id, mira_id, group_id, already_id, taken_id = server.vault.db.run_task(seed)

    with caplog.at_level("INFO", logger="pixlstash.vault"):
        apply_local_mapping(
            server,
            [group_id, already_id, taken_id],
            [Assignment(relative_path="mira", kind="person", match_id=mira_id)],
            root,
        )

    def names(session, picture_id):
        faces = session.exec(
            select(Face).where(Face.picture_id == picture_id).order_by(Face.face_index)
        ).all()
        return [face.character_id for face in faces]

    assert server.vault.db.run_task(names, group_id) == [bob_id, mira_id]
    assert server.vault.db.run_task(names, already_id) == [None, mira_id]
    assert server.vault.db.run_task(names, taken_id) == [bob_id]
    dropped = [
        r.getMessage()
        for r in caplog.records
        if r.name == "pixlstash.vault" and "is dropped" in r.getMessage()
    ]
    assert dropped == [
        f"Picture {taken_id}: every face already names someone, so "
        f"pending person {mira_id} is dropped."
    ]


# ===========================================================================
# The durable record: a commit that is interrupted is finished, not lost
# ===========================================================================


def test_a_read_survives_a_library_switch_and_commits_into_the_new_library(
    owner_env,
):
    """The Add-library flow: read the folder BEFORE it is a library, then add
    it, switch to it, and commit the pre-switch read as `local_import`. The
    read lives on the Server, not the vault, so the switch must not lose it."""
    from sqlmodel import select

    from pixlstash.db_models.picture import Picture

    server = owner_env["server"]
    owner = owner_env["owner"]
    original = server.library_registry.active_library()
    root = os.path.join(owner_env["tmp"], "future-library")
    _make_tree(root, {"2028/vega": ["a.jpg", "b.jpg"], "2028/raw": ["c.jpg"]})

    started = owner.post(_READ, json={"path": root, "match_existing": False})
    assert started.status_code == 200, started.text
    read_task_id = started.json()["task_id"]
    assert _drain_read(owner, read_task_id)["status"] == "completed"

    try:
        added = owner.post(f"{API}/libraries", json={"path": root, "name": "Future"})
        assert added.status_code == 201, added.text
        switched = owner.post(
            f"{API}/libraries/active", json={"uuid": added.json()["uuid"]}
        )
        assert switched.status_code == 200, switched.text
        assert os.path.realpath(server.vault.image_root) == os.path.realpath(root)

        commit_started = owner.post(
            _COMMIT,
            json={
                "task_id": read_task_id,
                "mode": "local_import",
                "assignments": [
                    {"relative_path": "2028", "kind": "project"},
                    {"relative_path": "2028/vega", "kind": "person"},
                ],
            },
        )
        assert commit_started.status_code == 200, commit_started.text
        body = _drain_commit(owner, commit_started.json()["task_id"], timeout_s=60.0)
        assert body["status"] == "completed", body
        assert body["result"]["pictures_indexed"] == 3
        assert body["result"]["reference_folder_id"] is None

        rows = server.vault.db.run_immediate_read_task(
            lambda session: session.exec(
                select(Picture.file_path, Picture.reference_folder_id)
            ).all()
        )
        assert len(rows) == 3, rows
        assert all(not os.path.isabs(fp) and ref is None for fp, ref in rows), rows
        assert any(c["name"] == "vega" for c in owner.get(f"{API}/characters").json())

        again = owner.post(
            _COMMIT, json={"task_id": read_task_id, "mode": "local_import"}
        )
        assert again.status_code == 409, again.text
        assert "already been committed" in again.json()["detail"]
    finally:
        server.library_switch.switch_to(original.uuid)


def _records(server):
    from sqlmodel import select

    from pixlstash.db_models.folder_mapping_commit import FolderMappingCommit

    return server.vault.db.run_immediate_read_task(
        lambda session: [
            {"task_id": r.task_id, "state": r.state, "stage": r.stage, "mode": r.mode}
            for r in session.exec(
                select(FolderMappingCommit).order_by(FolderMappingCommit.id)
            ).all()
        ]
    )


def _record_for(server, task_id):
    return next((r for r in _records(server) if r["task_id"] == task_id), None)


def test_a_finished_commit_settles_its_record_in_the_same_transaction(owner_env):
    """`done` is written by the assigning transaction, not after it.

    The whole exactly-once argument rests on this: a record still marked
    pending after its entities were created would be resumed at the next
    start-up and create every one of them a second time.
    """
    owner, server = owner_env["owner"], owner_env["server"]
    root = os.path.join(owner_env["tmp"], "settled-record")
    _make_tree(root, {"Anna": ["a.jpg"], "Trips": ["b.jpg"]})

    started = owner.post(_READ, json={"path": root})
    read_task_id = started.json()["task_id"]
    assert _drain_read(owner, read_task_id)["status"] == "completed"

    commit_started = owner.post(
        _COMMIT,
        json={
            "task_id": read_task_id,
            "assignments": [{"relative_path": "Anna", "kind": "person"}],
        },
    )
    assert commit_started.status_code == 200, commit_started.text
    task_id = commit_started.json()["task_id"]
    assert _drain_commit(owner, task_id, timeout_s=60.0)["status"] == "completed"

    record = _record_for(server, task_id)
    assert record is not None, "the commit was never written down"
    assert record["state"] == "done"


def test_an_interrupted_commit_is_recorded_pending_with_what_it_needs(owner_env):
    """The record carries enough to finish the job without the read.

    A restart has no read to go back to - the result only ever lived in server
    memory - so everything the resume needs (root, mode, and the accepted
    assignments themselves) has to be in the row.
    """
    from pixlstash.services import folder_structure_commit_service as svc

    server = owner_env["server"]
    root = os.path.join(owner_env["tmp"], "interrupted-record")
    _make_tree(root, {"Anna": ["a.jpg"]})

    svc.record_pending_commit(
        server,
        task_id="test-interrupted",
        root_path=root,
        mode="reference",
        label="Interrupted",
        expected_pictures=1,
        assignments=svc.parse_assignments(
            [{"relative_path": "Anna", "kind": "person"}]
        ),
        captions=svc.parse_captions([{"suffix": ".txt", "kind": "ignore"}]),
    )
    try:
        pending = svc.pending_commit(server)
        assert pending is not None, "an interrupted commit must survive the process"
        assert pending["task_id"] == "test-interrupted"
        assert pending["root_path"] == root
        assert pending["mode"] == "reference"
        assert [a.relative_path for a in pending["assignments"]] == ["Anna"]
        assert [a.kind for a in pending["assignments"]] == ["person"]
        assert pending["captions"] == [svc.CaptionPattern(".txt", "ignore")]
    finally:
        svc.settle_pending_commit(server, "test-interrupted", "abandoned")

    # By identity, not by "nothing is pending": a commit that FAILED
    # deliberately leaves its own record pending so the next start-up retries
    # it, and this module's shared server has run several by now.
    assert _record_for(server, "test-interrupted")["state"] == "abandoned"
    resumable = svc.pending_commit(server)
    assert resumable is None or resumable["task_id"] != "test-interrupted", (
        "a settled record is never resumed"
    )


def test_stopping_a_commit_that_is_over_reports_what_it_actually_is(owner_env):
    """Same honesty as the read's cancel: no claim the client cannot check."""
    owner, server = owner_env["owner"], owner_env["server"]
    root = os.path.join(owner_env["tmp"], "stop-after-the-fact")
    _make_tree(root, {"Bea": ["a.jpg"]})

    started = owner.post(_READ, json={"path": root})
    read_task_id = started.json()["task_id"]
    assert _drain_read(owner, read_task_id)["status"] == "completed"
    commit_started = owner.post(
        _COMMIT,
        json={
            "task_id": read_task_id,
            "assignments": [{"relative_path": "Bea", "kind": "person"}],
        },
    )
    task_id = commit_started.json()["task_id"]
    assert _drain_commit(owner, task_id, timeout_s=60.0)["status"] == "completed"

    stopped = owner.request("DELETE", _COMMIT, params={"task_id": task_id})
    assert stopped.status_code == 200, stopped.text
    assert stopped.json()["status"] == "completed", "a finished commit is not stoppable"
    assert _record_for(server, task_id)["state"] == "done", "and it stays done"


def test_stopping_an_unknown_commit_is_a_404(owner_env):
    response = owner_env["owner"].request(
        "DELETE", _COMMIT, params={"task_id": "no-such-commit"}
    )
    assert response.status_code == 404


def test_the_stop_route_is_a_real_route(owner_env):
    assert_real_route(owner_env["server"].api, "DELETE", _COMMIT)


def test_a_pending_commit_is_finished_by_the_next_start_up(tmp_path):
    """The point of the whole record: a killed import finishes itself.

    Its own ``Server`` pair rather than the module's shared one, because the
    thing under test *is* the process boundary - the resume runs as the router
    is built, so it cannot be provoked inside a server that is already up.
    """
    from sqlmodel import select

    from pixlstash.db_models.character import Character
    from pixlstash.db_models.picture import Picture
    from pixlstash.services import folder_structure_commit_service as svc

    cfg = str(tmp_path / "server-config.json")
    with open(cfg, "w") as fh:
        json.dump({"port": 8000, "trusted_proxies": ["testclient"]}, fh)

    with Server(cfg) as first:
        image_root = first.vault.image_root
        _make_tree(image_root, {"Anna": ["a.jpg", "b.jpg"]})
        # Exactly the state a kill between the two phases leaves behind: the
        # mapping accepted and written down, nothing indexed, nothing linked.
        svc.record_pending_commit(
            first,
            task_id="killed-mid-import",
            root_path=image_root,
            mode="local_import",
            label=None,
            expected_pictures=2,
            assignments=svc.parse_assignments(
                [{"relative_path": "Anna", "kind": "person"}]
            ),
        )
        assert (
            first.vault.db.run_immediate_read_task(
                lambda s: s.exec(select(Picture.id)).all()
            )
            == []
        ), "nothing may be indexed yet, or this proves nothing"

    with Server(cfg) as second:
        deadline = time.monotonic() + 60.0
        while time.monotonic() < deadline:
            record = _record_for(second, "killed-mid-import")
            if record and record["state"] != "pending":
                break
            time.sleep(0.05)
        assert record is not None and record["state"] == "done", (
            f"start-up did not finish the interrupted commit: {record}"
        )

        def read(session):
            return (
                len(session.exec(select(Picture.id)).all()),
                [c.name for c in session.exec(select(Character)).all()],
            )

        indexed, people = second.vault.db.run_immediate_read_task(read)
        assert indexed == 2, "the pictures the killed import never got to index"
        assert people == ["Anna"], "and the person its assignments named"


def test_a_start_up_with_background_workers_off_does_not_resume(tmp_path):
    """A read-only deployment finishes nobody's import (#2352).

    The guard used to read a ``Vault`` attribute that did not exist, so it
    never fired and this server resumed the commit like any other.
    """
    from pixlstash.services import folder_structure_commit_service as svc

    cfg = str(tmp_path / "server-config.json")
    with open(cfg, "w") as fh:
        json.dump({"port": 8000, "trusted_proxies": ["testclient"]}, fh)

    with Server(cfg) as first:
        image_root = first.vault.image_root
        _make_tree(image_root, {"Anna": ["a.jpg"]})
        svc.record_pending_commit(
            first,
            task_id="left-for-a-worker",
            root_path=image_root,
            mode="local_import",
            label=None,
            expected_pictures=1,
            assignments=svc.parse_assignments(
                [{"relative_path": "Anna", "kind": "person"}]
            ),
        )

    # Keep whatever the first start-up wrote to the config; only add the flag.
    with open(cfg) as fh:
        config = json.load(fh)
    config["disable_background_workers"] = True
    with open(cfg, "w") as fh:
        json.dump(config, fh)
    with Server(cfg) as second:
        assert second.vault.disable_background_workers is True
        # The resume claims the commit slot synchronously, as the router is
        # built, before its thread starts - so an empty slot here means it
        # did not run, with nothing to wait for.
        assert second.folder_structure_commit is None
        assert _record_for(second, "left-for-a-worker")["state"] == "pending"


def test_a_taken_project_name_does_not_wedge_the_commit(owner_env):
    """`Project.name` is unique case-insensitively across the library. Marking a
    folder as a project and choosing "start a new one" while that name is taken
    raised IntegrityError, which is neither CommitError nor CommitStopped - so
    the route left the durable record *pending*, every start-up resumed it,
    re-walked and re-hashed the whole root, and failed identically for ever.

    The owner asked for a new one, so they get a new one under a free name.
    """
    from pixlstash.db_models.picture import Picture
    from pixlstash.db_models.project import Project
    from pixlstash.services.folder_structure_commit_service import (
        Assignment,
        CommitResult,
        _link_pictures,
    )
    from sqlmodel import select

    server = owner_env["server"]
    image_root = server.vault.image_root

    def scenario(session):
        session.add(Project(name="Taken Name"))
        session.flush()
        pic = Picture(file_path="name-clash/Taken Name/a.jpg")
        session.add(pic)
        session.flush()

        _link_pictures(
            session,
            [pic],
            [Assignment(relative_path="Taken Name", kind="project")],
            os.path.join(image_root, "name-clash"),
            image_root,
            CommitResult(),
        )
        session.commit()
        names = sorted(
            session.exec(
                select(Project.name).where(Project.name.like("Taken Name%"))
            ).all()
        )
        return names, session.get(Picture, pic.id).project_id

    names, project_id = server.vault.db.run_task(scenario)
    assert names == ["Taken Name", "Taken Name (2)"], names
    assert project_id is not None, "the picture must still be filed"


def test_committing_the_same_folder_twice_is_idempotent(owner_env):
    """A resumed or re-run commit re-links pictures that already carry their
    assignments. PictureProjectMember and PictureSetMember have composite
    primary keys and Tag a (picture_id, tag) unique constraint, so the second
    pass raised IntegrityError and wedged the record pending."""
    from pixlstash.db_models.picture import Picture
    from pixlstash.db_models.tag import Tag
    from pixlstash.services.folder_structure_commit_service import (
        Assignment,
        CommitResult,
        _link_pictures,
    )
    from sqlmodel import select

    server = owner_env["server"]
    image_root = server.vault.image_root

    def scenario(session):
        pic = Picture(file_path="twice/gallery/b.jpg")
        session.add(pic)
        session.flush()
        assignments = [Assignment(relative_path="gallery", kind="tag")]
        for _ in range(2):
            _link_pictures(
                session,
                [pic],
                assignments,
                os.path.join(image_root, "twice"),
                image_root,
                CommitResult(),
            )
            session.commit()
        return session.exec(select(Tag).where(Tag.picture_id == pic.id)).all()

    tags = server.vault.db.run_task(scenario)
    assert len(tags) == 1, f"the second commit must not duplicate the tag: {tags}"


def test_a_folder_tag_is_stored_the_way_it_reads(owner_env):
    """A folder name becomes a tag in the form a typed tag has.

    A macOS folder name is NFD, so "Café" there must be the same tag as an NFC
    "café"; "Raw_Shots" is the tagger's "raw shots", and a picture that already
    holds an older spelling of it does not gain a second one.
    """
    from pixlstash.db_models.picture import Picture
    from pixlstash.db_models.tag import Tag
    from pixlstash.services.folder_structure_commit_service import (
        Assignment,
        CommitResult,
        _link_pictures,
    )
    from sqlmodel import select

    server = owner_env["server"]
    image_root = server.vault.image_root

    def scenario(session):
        fresh = Picture(file_path="norm-tags/Raw_Shots/Cafe\u0301/a.jpg")
        legacy = Picture(file_path="norm-tags/Raw_Shots/Cafe\u0301/b.jpg")
        session.add_all([fresh, legacy])
        session.flush()
        session.add(Tag(picture_id=legacy.id, tag="Raw Shots"))
        session.flush()
        result = CommitResult()
        _link_pictures(
            session,
            [fresh, legacy],
            [
                Assignment(relative_path="Raw_Shots", kind="tag"),
                Assignment(relative_path="Raw_Shots/Cafe\u0301", kind="tag"),
            ],
            os.path.join(image_root, "norm-tags"),
            image_root,
            result,
        )
        session.commit()

        def tags(pic):
            return set(
                session.exec(select(Tag.tag).where(Tag.picture_id == pic.id)).all()
            )

        return tags(fresh), tags(legacy), result.tags_created

    fresh_tags, legacy_tags, created = server.vault.db.run_task(scenario)
    assert fresh_tags == {"raw shots", "caf\u00e9"}
    assert legacy_tags == {"Raw Shots", "caf\u00e9"}
    assert created == 2


def test_a_folder_tag_labels_the_spelling_the_picture_holds(owner_env):
    """The human label goes on the stored spelling, not on the normal form.

    The tagger adds every human POS the picture lacks, by exact text. A POS on
    "raw shots" for a picture that holds "Raw Shots" would add a second tag, and
    would bring the tag back after the owner removed it.
    """
    from pixlstash.db_models.picture import Picture
    from pixlstash.db_models.tag import Tag, TAG_PENDING_SENTINEL
    from pixlstash.services.bulk_tag_remove_service import remove_tag_in_session
    from pixlstash.services.folder_structure_commit_service import (
        Assignment,
        CommitResult,
        _link_pictures,
    )
    from pixlstash.tasks.tag_task import TagTask
    from sqlmodel import select

    server = owner_env["server"]
    image_root = server.vault.image_root

    def scenario(session):
        pic = Picture(file_path="label-spelling/Raw_Shots/a.jpg")
        session.add(pic)
        session.flush()
        session.add(Tag(picture_id=pic.id, tag="Raw Shots"))
        session.flush()
        _link_pictures(
            session,
            [pic],
            [Assignment(relative_path="Raw_Shots", kind="tag")],
            os.path.join(image_root, "label-spelling"),
            image_root,
            CommitResult(),
        )
        session.commit()

        def retag():
            session.add(Tag(picture_id=pic.id, tag=TAG_PENDING_SENTINEL))
            session.commit()
            TagTask._add_tags_bulk(session, [{"pic_id": pic.id, "tags": ["outdoor"]}])
            return set(
                session.exec(select(Tag.tag).where(Tag.picture_id == pic.id)).all()
            )

        kept = retag()
        remove_tag_in_session(session, [pic.id], "Raw Shots")
        session.commit()
        return kept, retag()

    kept, removed = server.vault.db.run_task(scenario)
    assert kept == {"Raw Shots", "outdoor"}
    assert removed == {"outdoor"}


def test_the_commit_holds_a_library_lease_for_its_whole_run(owner_env, monkeypatch):
    """The commit thread re-reads `server.vault` at every step and used to hold
    no lease, so `LibraryGenerationCoordinator.begin_switch` saw zero readers
    and let a switch through mid run. A commit against library A that survived
    one created A's projects, people, sets and tags inside B, linked B's rows to
    them, and wrote A's durable record into B - so B resumed A's commit at the
    next start-up. The window is INDEX_TIMEOUT_S: thirty minutes.

    A lease held for the thread's life makes `begin_switch` wait and then fail
    instead of proceeding, which is the honest answer: the library is busy.
    """
    from pixlstash.services import (
        folder_structure_commit_service as commit_service_module,
    )

    owner = owner_env["owner"]
    server = owner_env["server"]
    root = os.path.join(owner_env["tmp"], "lease-library")
    _make_tree(root, {"Shoots/mira": ["a.jpg"]})

    read_task_id = owner.post(_READ, json={"path": root}).json()["task_id"]
    assert _drain_read(owner, read_task_id)["status"] == "completed"

    real_acquire = server.library_coordinator.acquire_read
    real_release = server.library_coordinator.release_read
    held: list = []
    released: list = []
    # Readers seen by the coordinator at the moment the commit does its work.
    # This is the number `begin_switch` waits on, so a zero here is the bug.
    readers_during_work: list = []
    real_stage = commit_service_module.record_commit_stage

    def watched_acquire():
        lease = real_acquire()
        held.append(lease)
        return lease

    def watched_release(lease):
        released.append(lease)
        return real_release(lease)

    def watched_stage(srv, task_id, stage, *args, **kwargs):
        # "assigning" is the step both modes reach and the one that writes the
        # projects, people, sets and tags into whatever vault is active.
        if stage == "assigning":
            coordinator = server.library_coordinator
            readers_during_work.append(
                coordinator._readers.get(coordinator.generation, 0)
            )
        return real_stage(srv, task_id, stage, *args, **kwargs)

    monkeypatch.setattr(server.library_coordinator, "acquire_read", watched_acquire)
    monkeypatch.setattr(server.library_coordinator, "release_read", watched_release)
    monkeypatch.setattr(commit_service_module, "record_commit_stage", watched_stage)

    started = owner.post(
        _COMMIT,
        json={
            "task_id": read_task_id,
            "assignments": [{"relative_path": "Shoots", "kind": "project"}],
        },
    )
    assert started.status_code == 200, started.text
    settled = _drain_commit(owner, started.json()["task_id"], timeout_s=60.0)
    assert settled["status"] == "completed", settled

    assert held and held[0] is not None, "the commit must take a library lease"
    assert released, "and must give it back when it finishes"
    assert readers_during_work, "the commit never reached the assigning step"
    assert readers_during_work[0] > 0, (
        "a switch would have been let through while the commit was working: "
        f"begin_switch saw {readers_during_work[0]} reader(s)"
    )


def test_a_switch_refused_by_a_running_commit_says_why(owner_env):
    """The refusal is the intended behaviour, so it has to read like one.

    `begin_switch` raises "Timed out waiting for active-library readers", which
    is the right mechanism and the wrong sentence to hand an owner who simply
    pressed Switch while a mapping was still being organised.
    """
    server = owner_env["server"]

    with server.folder_structure_commit_lock:
        server.folder_structure_commit = {
            "task_id": "pretend-running",
            "status": "running",
            "stage": "assigning",
            "processed": 0,
            "total": 1,
            "error": None,
            "result": None,
            "stop": None,
        }
    try:
        assert (
            server.library_switch._what_is_holding_the_library()
            == "a folder mapping is still being organised"
        )
    finally:
        with server.folder_structure_commit_lock:
            server.folder_structure_commit = None

    # With nothing running there is nothing to name, and the caller falls back
    # to the coordinator's own words rather than inventing a reason.
    assert server.library_switch._what_is_holding_the_library() is None


def test_a_switch_refused_by_a_one_shot_import_says_why(owner_env):
    """A one-shot import is marked ``in_progress`` until it ends. It holds the
    library only once it has its read lease, which records the library."""
    server = owner_env["server"]
    task = {"status": "in_progress", "stage": "queued"}
    server.import_tasks["pretend-import"] = task
    try:
        assert server.library_switch._what_is_holding_the_library() is None
        task["library_uuid"] = server.library_registry.active_library().uuid
        assert (
            server.library_switch._what_is_holding_the_library()
            == "an import is still running"
        )
    finally:
        server.import_tasks.pop("pretend-import")


def _insert_reference_folder(server, folder: str, *, last_scanned):
    """A registered reference folder row, without running a scan for it.

    Direct, because every case below is about what `register_reference_folder`
    decides when a row is *already* there, and a real scan would make the state
    under test arrive whenever the planner got to it.
    """
    from pixlstash.db_models.reference_folder import (
        ReferenceFolder,
        ReferenceFolderStatus,
    )

    def write(session):
        row = ReferenceFolder(
            folder=folder,
            label=os.path.basename(folder),
            status=ReferenceFolderStatus.ACTIVE,
            last_scanned=last_scanned,
        )
        session.add(row)
        session.commit()
        session.refresh(row)
        return row.id

    return server.vault.db.run_task(write)


def _forget_reference_folder(server, folder_id: int) -> None:
    from pixlstash.db_models.reference_folder import ReferenceFolder

    def write(session):
        row = session.get(ReferenceFolder, folder_id)
        if row is not None:
            session.delete(row)
            session.commit()

    server.vault.db.run_task(write)


def test_a_commit_interrupted_after_its_scan_finished_is_still_resumable(owner_env):
    """#1177 item 17. A reference-mode commit killed between "the scan is done"
    and "the mapping is applied" used to wedge for ever: the resume called
    `register_reference_folder` again, found its own row with `last_scanned`
    set, and refused it as if it belonged to somebody else - so the record
    stayed `pending` and every start-up failed the same way.

    The rule that separates the two: only a record that got past
    ``registering`` owns the row at its root. Both directions asserted, because
    a resume that adopts anything it finds would silently apply the mapping to
    whatever is indexed under a folder the owner already had.
    """
    from pixlstash.services import folder_structure_commit_service as svc

    server = owner_env["server"]
    root = os.path.join(owner_env["tmp"], "resumable-after-scan")
    _make_tree(root, {"Anna": ["a.jpg"]})
    folder_id = _insert_reference_folder(server, root, last_scanned=time.time())
    svc.record_pending_commit(
        server,
        task_id="resume-after-scan",
        root_path=root,
        mode="reference",
        label=None,
        expected_pictures=1,
        assignments=svc.parse_assignments(
            [{"relative_path": "Anna", "kind": "person"}]
        ),
    )
    try:
        # Still at `registering`: nothing here registered that folder, so it is
        # someone else's and the refusal stands.
        with pytest.raises(svc.CommitError, match="already a reference folder"):
            svc.register_reference_folder(server, root, task_id="resume-after-scan")

        # Past it: this commit registered the row itself and only the assigning
        # step is left, which is the whole reason the record exists.
        svc.record_commit_stage(server, "resume-after-scan", "indexing")
        adopted = svc.register_reference_folder(
            server, root, task_id="resume-after-scan"
        )
        assert adopted.id == folder_id

        # And it is the record that decides, not the path: another commit's id
        # over the same root is refused exactly as an unknown one is.
        with pytest.raises(svc.CommitError, match="already a reference folder"):
            svc.register_reference_folder(server, root, task_id="some-other-commit")
    finally:
        svc.settle_pending_commit(server, "resume-after-scan", "abandoned")
        _forget_reference_folder(server, folder_id)


def test_a_newer_accepted_mapping_supersedes_the_older_pending_one(owner_env):
    """#1177 item 18. A failed commit leaves its record pending on purpose and
    clears the in-memory slot, so the owner can accept a second mapping over
    the same library. Both rows were then pending: the newest was resumed
    first, and the start-up after that resumed the older one and re-applied a
    mapping the owner had already replaced.
    """
    from pixlstash.services import folder_structure_commit_service as svc

    server = owner_env["server"]
    root = os.path.join(owner_env["tmp"], "superseded-record")
    _make_tree(root, {"Anna": ["a.jpg"]})
    common = dict(
        root_path=root,
        mode="local_import",
        label=None,
        expected_pictures=1,
    )
    svc.record_pending_commit(
        server,
        task_id="older-mapping",
        assignments=svc.parse_assignments(
            [{"relative_path": "Anna", "kind": "person"}]
        ),
        **common,
    )
    svc.record_pending_commit(
        server,
        task_id="newer-mapping",
        assignments=svc.parse_assignments([{"relative_path": "Anna", "kind": "tag"}]),
        **common,
    )
    try:
        assert _record_for(server, "older-mapping")["state"] == "superseded"
        pending = svc.pending_commit(server)
        assert pending is not None and pending["task_id"] == "newer-mapping"
    finally:
        svc.settle_pending_commit(server, "newer-mapping", "abandoned")

    # The point of the whole item: with the newer one settled, the older must
    # not become resumable again.
    resumable = svc.pending_commit(server)
    assert resumable is None or resumable["task_id"] != "older-mapping", resumable


def test_a_reference_commit_refuses_a_root_that_swallows_another(owner_env):
    """#1177 item 19. `register_reference_folder` ran no conflict check at all,
    so a reference-mode commit accepted a root that CONTAINS `image_root` (the
    route only refuses one equal to or inside it) or that contains, or sits
    inside, another registered folder - two scan tasks each believing they own
    the same files. Both entry points share
    `validate_reference_folder_conflicts` now.
    """
    from pixlstash.services import folder_structure_commit_service as svc

    server = owner_env["server"]
    outer = os.path.join(owner_env["tmp"], "swallowing-root")
    inner = os.path.join(outer, "already-registered")
    _make_tree(inner, {"": ["a.jpg"]})
    folder_id = _insert_reference_folder(server, inner, last_scanned=time.time())
    try:
        # Both directions are refused by `refuse_overlapping_folder` one step
        # ahead of `validate_reference_folder_conflicts` since #1223 closed the
        # watch-folder half of the same rule; it names the folder in the way,
        # which is what these assert on.
        with pytest.raises(svc.CommitError, match="overlaps one of your watch") as up:
            svc.register_reference_folder(server, outer)
        assert inner in str(up.value)
        with pytest.raises(svc.CommitError, match="overlaps one of your watch") as down:
            svc.register_reference_folder(server, os.path.join(inner, "deeper-still"))
        assert inner in str(down.value)
    finally:
        _forget_reference_folder(server, folder_id)

    # The direction the commit route's own guard misses: a root ABOVE the
    # library's own storage, which would index every managed picture a second
    # time under an absolute path. Refused as overlapping the library's folder,
    # which runs before the conflict check's own "data folder" refusal (#1223).
    with pytest.raises(svc.CommitError, match="overlaps a library"):
        svc.register_reference_folder(
            server, os.path.dirname(os.path.normpath(server.vault.image_root))
        )


def test_a_reference_commit_refuses_a_symlink_to_a_registered_root(owner_env):
    """The conflict check is a string comparison, and two names for one
    directory do not compare equal. The "add a reference folder" route stores
    rows resolved and the commit path stored them merely normalised, so a
    symlink pointing at a registered root matched no row, was accepted as a
    free path, and left two scan tasks indexing the same files. Both sides are
    resolved before they are compared now, and the row this path writes is
    stored resolved like the route's.
    """
    from pixlstash.services import folder_structure_commit_service as svc

    server = owner_env["server"]
    real = os.path.join(owner_env["tmp"], "the-real-root")
    _make_tree(real, {"": ["a.jpg"]})
    link = os.path.join(owner_env["tmp"], "a-link-to-it")
    try:
        os.symlink(real, link, target_is_directory=True)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"this filesystem will not make a symlink: {exc}")

    folder_id = _insert_reference_folder(server, real, last_scanned=time.time())
    try:
        # Refused as the scanned root it resolves to, rather than accepted as a
        # free path. Which of the two refusals it is does not matter; that it is
        # refused at all is the whole finding.
        with pytest.raises(svc.CommitError, match="already a reference folder"):
            svc.register_reference_folder(server, link)
    finally:
        _forget_reference_folder(server, folder_id)

    # And with nothing registered, the row it writes names the directory the
    # scan will walk - not the link, which could be repointed afterwards at
    # somewhere no check ever saw.
    rf = svc.register_reference_folder(server, link)
    try:
        assert rf.folder == os.path.realpath(real)
    finally:
        _forget_reference_folder(server, rf.id)


def test_the_read_and_the_reference_scan_agree_about_dot_folders(owner_env):
    """#1177 item 20. The Phase 2 read prunes dot-folders; the reference scan
    that indexes the very same root did not, so the two passes over one tree
    disagreed about what was in it - the read's count excluded a vault's own
    cache and the scan indexed every file in it as a picture, which the
    mapping then filed.
    """
    from sqlmodel import select

    from pixlstash.db_models.picture import Picture

    owner, server = owner_env["owner"], owner_env["server"]
    root = os.path.join(owner_env["tmp"], "dot-folder-parity")
    _make_tree(root, {"visible": ["a.jpg"]})
    hidden = os.path.join(root, ".pixlstash-thumbnails")
    os.makedirs(hidden, exist_ok=True)
    from PIL import Image

    Image.new("RGB", (16, 16), (9, 9, 9)).save(os.path.join(hidden, "cached.webp"))

    started = owner.post(_READ, json={"path": root})
    assert started.status_code == 200, started.text
    read_task_id = started.json()["task_id"]
    read = _drain_read(owner, read_task_id)
    assert read["status"] == "completed", read
    assert read["result"]["picture_count"] == 1, "the read counts only the visible one"

    commit_started = owner.post(
        _COMMIT, json={"task_id": read_task_id, "assignments": []}
    )
    assert commit_started.status_code == 200, commit_started.text
    body = _drain_commit(owner, commit_started.json()["task_id"], timeout_s=60.0)
    assert body["status"] == "completed", body

    indexed = server.vault.db.run_immediate_read_task(
        lambda s: [
            p
            for p in s.exec(select(Picture.file_path)).all()
            if p and p.startswith(root)
        ]
    )
    assert indexed == [os.path.join(root, "visible", "a.jpg")], indexed


def test_linking_a_large_import_costs_a_bounded_number_of_statements(owner_env):
    """#1177 items 21 and 55. Nothing pinned this step's cost, and it was one
    indexed SELECT per (picture, tag) plus unchunked IN lists over the whole
    import. Counted rather than timed: a statement count is the thing that
    actually changed, and it does not depend on the machine.

    The two sizes are the assertion. An absolute bound would pass a
    per-picture implementation on a small enough tree; twenty times the
    pictures costing the same handful of statements is what "batched" means.
    """
    from sqlalchemy import event
    from sqlmodel import select

    from pixlstash.db_models.picture import Picture
    from pixlstash.db_models.tag import Tag
    from pixlstash.services.folder_structure_commit_service import (
        Assignment,
        CommitResult,
        _link_pictures,
    )

    server = owner_env["server"]
    image_root = server.vault.image_root

    def measure(session, count: int) -> tuple[int, int]:
        prefix = f"bounded-{count}"
        pictures = [
            Picture(file_path=f"{prefix}/gallery/{index}.jpg") for index in range(count)
        ]
        session.add_all(pictures)
        session.flush()

        statements: list[str] = []
        connection = session.connection()

        def before(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)

        event.listen(connection, "before_cursor_execute", before)
        try:
            _link_pictures(
                session,
                pictures,
                [Assignment(relative_path="gallery", kind="tag")],
                os.path.join(image_root, prefix),
                image_root,
                CommitResult(),
            )
        finally:
            event.remove(connection, "before_cursor_execute", before)
        session.commit()
        tagged = len(
            session.exec(
                select(Tag).where(
                    Tag.picture_id.in_([p.id for p in pictures]), Tag.tag == "gallery"
                )
            ).all()
        )
        return len(statements), tagged

    small, small_tagged = server.vault.db.run_task(lambda s: measure(s, 20))
    large, large_tagged = server.vault.db.run_task(lambda s: measure(s, 400))
    assert (small_tagged, large_tagged) == (20, 400), "every picture must be tagged"
    assert large <= small + 2, (
        f"the link step still scales with the import: {small} statements for 20 "
        f"pictures, {large} for 400"
    )
    assert large < 20, f"{large} statements to link 400 pictures"


@pytest.fixture
def first_import(owner_env):
    """A folder mid-first-import, made active the way "Add a library" does.

    Switched back afterwards, and the folder's row forgotten if it survived, so
    the module's other tests keep their own library.
    """
    server = owner_env["server"]
    registry = server.library_registry
    original = registry.active_library()
    folder = os.path.join(owner_env["tmp"], f"first-import-{time.monotonic_ns()}")
    _make_tree(folder, {"Holiday": ["a.jpg", "b.jpg"]})
    as_found = _snapshot(folder)
    library = registry.create(folder, os.path.basename(folder), pending_import=True)
    server.library_switch.switch_to(library.uuid)
    yield registry.by_uuid(library.uuid), as_found
    if registry.active_library().uuid != original.uuid:
        server.library_switch.switch_to(original.uuid)
    if registry.by_uuid(library.uuid) is not None:
        registry.detach(library.id)


def _commit_first_import(owner, folder: str) -> str:
    read_task_id = owner.post(_READ, json={"path": folder}).json()["task_id"]
    assert _drain_read(owner, read_task_id)["status"] == "completed"
    started = owner.post(
        _COMMIT,
        json={"task_id": read_task_id, "mode": "local_import", "assignments": []},
    )
    assert started.status_code == 200, started.text
    return started.json()["task_id"]


def _settled_status(owner, task_id, timeout_s: float = 60.0) -> dict:
    """The commit's status once its stage is ``done`` - after the settle step."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        body = owner.get(_COMMIT_STATUS, params={"task_id": task_id}).json()
        if body["stage"] == "done" and body["status"] not in ("queued", "running"):
            return body
        time.sleep(0.02)
    pytest.fail(f"the commit never settled: {body}")


def test_a_finished_first_import_makes_the_folder_a_library(owner_env, first_import):
    """Finishing promotes the temporary vault BEFORE reporting completed."""
    from pixlstash.hub.registry import TEMP_VAULT_FILENAME, VAULT_FILENAME

    owner, server = owner_env["owner"], owner_env["server"]
    library, before = first_import
    folder = library.path

    body = _settled_status(owner, _commit_first_import(owner, folder))

    assert body["status"] == "completed", body
    assert os.path.isfile(os.path.join(folder, VAULT_FILENAME)), "not promoted"
    assert not os.path.exists(os.path.join(folder, TEMP_VAULT_FILENAME))
    assert server.library_registry.by_uuid(library.uuid).pending_import_at is None
    assert server.vault.image_root == folder, "the session serves the new library"
    after = _snapshot(folder)
    assert {rel: after.get(rel) for rel in before} == before, "a picture changed"


def _stop_first_import(owner, folder: str, stop: str, monkeypatch) -> str:
    """Commit *folder* and stop it; returns the task id.

    Holds the commit at "indexing" until the stop is in, so it is seen at the
    pre-assign check however fast the tiny import runs.
    """
    import threading

    from pixlstash.services import (
        folder_structure_commit_service as commit_service_module,
    )

    reached, proceed = threading.Event(), threading.Event()
    real_stage = commit_service_module.record_commit_stage

    def held_stage(srv, task_id, stage, *args, **kwargs):
        result = real_stage(srv, task_id, stage, *args, **kwargs)
        if stage == "indexing":
            reached.set()
            assert proceed.wait(30), "the test never released the commit"
        return result

    monkeypatch.setattr(commit_service_module, "record_commit_stage", held_stage)

    task_id = _commit_first_import(owner, folder)
    assert reached.wait(30), "the commit never reached indexing"
    stopped = owner.request(
        "DELETE", _COMMIT, params={"task_id": task_id, "stop": stop}
    )
    proceed.set()
    assert stopped.status_code == 200, stopped.text
    return task_id


def test_organising_a_first_import_later_keeps_the_library(
    owner_env, first_import, monkeypatch
):
    """Stopping with ``defer`` promotes; unpromoted, the next start deletes it all."""
    from pixlstash.hub.registry import VAULT_FILENAME

    owner, server = owner_env["owner"], owner_env["server"]
    library, before = first_import
    folder = library.path

    task_id = _stop_first_import(owner, folder, "defer", monkeypatch)
    body = _settled_status(owner, task_id)

    assert body["status"] == "deferred", body
    assert os.path.isfile(os.path.join(folder, VAULT_FILENAME)), "not promoted"
    assert server.library_registry.by_uuid(library.uuid).pending_import_at is None
    assert server.vault.image_root == folder, "the session serves the new library"
    after = _snapshot(folder)
    assert {rel: after.get(rel) for rel in before} == before, "a picture changed"

    # "Finish organising…" sends the same read back, now with the mapping.
    monkeypatch.undo()
    resumed = owner.post(
        _COMMIT,
        json={
            "task_id": server.folder_structure_read["task_id"],
            "mode": "local_import",
            "assignments": [{"relative_path": "Holiday", "kind": "set"}],
        },
    )
    assert resumed.status_code == 200, resumed.text
    body = _settled_status(owner, resumed.json()["task_id"])
    assert body["status"] == "completed", body
    assert body["result"]["sets_created"] == 1
    assert body["result"]["pictures_indexed"] == 2


def test_an_abandoned_first_import_gives_the_folder_back(
    owner_env, first_import, monkeypatch
):
    """Aborting a first import discards it: no library, the folder as found."""
    owner, server = owner_env["owner"], owner_env["server"]
    library, before = first_import
    folder = library.path

    task_id = _stop_first_import(owner, folder, "abort", monkeypatch)
    body = _settled_status(owner, task_id)

    assert body["status"] == "abandoned", body
    assert server.library_registry.by_uuid(library.uuid) is None, "still registered"
    assert server.vault.image_root != folder, "the session is still on the folder"
    assert _snapshot(folder) == before, (
        "the folder must be exactly as found: pictures untouched, and no "
        "database or thumbnails left behind"
    )


def test_a_reference_commit_organised_later_can_be_finished(owner_env, monkeypatch):
    """ "Finish organising…" after "Organise later" on an added folder.

    The deferred commit registered the folder and its scan ran on to the end.
    The retry is a new commit over that row, and it used to be refused as if
    the folder belonged to somebody else.
    """
    import threading

    from pixlstash.db_models.reference_folder import ReferenceFolder
    from pixlstash.services import (
        folder_structure_commit_service as commit_service_module,
    )

    owner, server = owner_env["owner"], owner_env["server"]
    root = os.path.join(owner_env["tmp"], "reference-organised-later")
    _make_tree(root, {"Trips": ["a.jpg", "b.jpg"]})
    read_task_id = owner.post(_READ, json={"path": root}).json()["task_id"]
    assert _drain_read(owner, read_task_id)["status"] == "completed"

    reached, proceed = threading.Event(), threading.Event()
    real_stage = commit_service_module.record_commit_stage

    def held_stage(srv, task_id, stage, *args, **kwargs):
        result = real_stage(srv, task_id, stage, *args, **kwargs)
        if stage == "indexing":
            reached.set()
            assert proceed.wait(30), "the test never released the commit"
        return result

    monkeypatch.setattr(commit_service_module, "record_commit_stage", held_stage)
    started = owner.post(_COMMIT, json={"task_id": read_task_id, "assignments": []})
    assert started.status_code == 200, started.text
    assert reached.wait(30), "the commit never reached indexing"
    stopped = owner.request(
        "DELETE",
        _COMMIT,
        params={"task_id": started.json()["task_id"], "stop": "defer"},
    )
    proceed.set()
    assert stopped.status_code == 200, stopped.text
    assert _settled_status(owner, started.json()["task_id"])["status"] == "deferred"
    monkeypatch.undo()

    def last_scanned(session):
        row = session.exec(
            select(ReferenceFolder).where(
                ReferenceFolder.folder == os.path.realpath(root)
            )
        ).first()
        return row.last_scanned if row is not None else None

    deadline = time.monotonic() + 60
    while server.vault.db.run_immediate_read_task(last_scanned) is None:
        assert time.monotonic() < deadline, "the folder's scan never finished"
        time.sleep(0.05)

    resumed = owner.post(
        _COMMIT,
        json={
            "task_id": read_task_id,
            "assignments": [{"relative_path": "Trips", "kind": "set"}],
        },
    )
    assert resumed.status_code == 200, resumed.text
    body = _drain_commit(owner, resumed.json()["task_id"], timeout_s=60.0)
    assert body["status"] == "completed", body
    assert body["result"]["sets_created"] == 1


def _stop_reference_commit(owner, root: str, stop: str, monkeypatch) -> str:
    """Read *root*, commit it as a reference folder and stop it with *stop*.

    Holds the commit at "indexing" until the stop is in. Returns the read's
    task id, which "Finish organising…" sends back.
    """
    import threading

    from pixlstash.services import (
        folder_structure_commit_service as commit_service_module,
    )

    read_task_id = owner.post(_READ, json={"path": root}).json()["task_id"]
    assert _drain_read(owner, read_task_id)["status"] == "completed"

    reached, proceed = threading.Event(), threading.Event()
    real_stage = commit_service_module.record_commit_stage

    def held_stage(srv, task_id, stage, *args, **kwargs):
        result = real_stage(srv, task_id, stage, *args, **kwargs)
        if stage == "indexing":
            reached.set()
            assert proceed.wait(30), "the test never released the commit"
        return result

    monkeypatch.setattr(commit_service_module, "record_commit_stage", held_stage)
    started = owner.post(_COMMIT, json={"task_id": read_task_id, "assignments": []})
    assert started.status_code == 200, started.text
    assert reached.wait(30), "the commit never reached indexing"
    stopped = owner.request(
        "DELETE",
        _COMMIT,
        params={"task_id": started.json()["task_id"], "stop": stop},
    )
    proceed.set()
    assert stopped.status_code == 200, stopped.text
    wanted = "abandoned" if stop == "abort" else "deferred"
    assert _settled_status(owner, started.json()["task_id"])["status"] == wanted
    monkeypatch.undo()
    return read_task_id


def _scanned_reference_folder(owner, root: str, timeout_s: float = 60.0) -> int:
    """The id of the reference folder at *root*, once its first scan is done."""
    deadline = time.monotonic() + timeout_s
    while True:
        r = owner.get(f"{API}/reference-folders")
        assert r.status_code == 200, r.text
        row = next(
            (
                rf
                for rf in r.json()["folders"]
                if os.path.realpath(rf["folder"]) == os.path.realpath(root)
            ),
            None,
        )
        if row is not None and row["last_scanned"] is not None:
            return row["id"]
        assert time.monotonic() < deadline, "the folder's scan never finished"
        time.sleep(0.05)


def test_an_aborted_reference_commit_cannot_be_committed_again(owner_env, monkeypatch):
    """Abort leaves the folder registered, so a retry is refused at once.

    Released, the retry was accepted, then refused as a folder that belongs to
    somebody else, and its record stayed pending for every start-up to retry.
    """
    owner = owner_env["owner"]
    root = os.path.join(owner_env["tmp"], "reference-aborted")
    _make_tree(root, {"Trips": ["a.jpg", "b.jpg"]})
    read_task_id = _stop_reference_commit(owner, root, "abort", monkeypatch)

    retried = owner.post(
        _COMMIT,
        json={
            "task_id": read_task_id,
            "assignments": [{"relative_path": "Trips", "kind": "set"}],
        },
    )
    assert retried.status_code == 409, retried.text


def test_a_deferred_commit_does_not_claim_a_folder_added_again_later(
    owner_env, monkeypatch
):
    """ "Finish organising…" adopts the row the deferred commit registered only.

    Once that folder is removed and a new one is added at the same path, the
    retry must be refused like any existing reference folder, or a mapping
    read for the old folder lands on the new one.
    """
    owner = owner_env["owner"]
    root = os.path.join(owner_env["tmp"], "reference-deferred-then-replaced")
    _make_tree(root, {"Trips": ["a.jpg", "b.jpg"]})
    read_task_id = _stop_reference_commit(owner, root, "defer", monkeypatch)

    first_id = _scanned_reference_folder(owner, root)
    removed = owner.delete(f"{API}/reference-folders/{first_id}")
    assert removed.status_code == 200, removed.text
    added = owner.post(f"{API}/reference-folders", json={"folder": root})
    assert added.status_code == 200, added.text
    _scanned_reference_folder(owner, root)

    retried = owner.post(
        _COMMIT,
        json={
            "task_id": read_task_id,
            "assignments": [{"relative_path": "Trips", "kind": "set"}],
        },
    )
    assert retried.status_code == 200, retried.text
    body = _drain_commit(owner, retried.json()["task_id"], timeout_s=60.0)
    assert body["status"] == "failed", body
    assert "already a reference folder" in body["error"]
