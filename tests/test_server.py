"""Worker-heavy REST tests: upload, stacking, sets, projects, search.

These tests each used to build their own ``Server`` inside a
``tempfile.TemporaryDirectory``. Booting a Server (migrations, vault start-up,
route registration) plus minting credentials costs ~1.8 s per test and buys
nothing here: no test in this module asserts anything about server construction
or authentication. The module therefore shares one ``server`` and one logged-in
``client`` and resets the *library* between tests (``clean_library``), the same
trade already made in :mod:`tests.test_server_simple` and
:mod:`tests.test_authentication`.

Module-scoped, not class-scoped: the gate shards individual tests
(``--ci-shard``, tests/conftest.py), so a narrower scope would be rebuilt once
per shard per group and give most of the saving back.

``clean_library`` is autouse and is also the integrity check for the sharing.
It runs before *every* test rather than as a trailing "runs last" canary
precisely because the sharder splits this module across shards, so no single
test is guaranteed to run after the ones it would be watching.
"""

import contextlib
import numpy as np
import logging
import os
import json
import random
import shutil
import sqlite3
import tempfile
import threading
import time
import tomllib
from datetime import datetime, timezone
from types import SimpleNamespace
import zipfile

import gc
import psutil
import tracemalloc
import collections
import concurrent.futures

import pytest
from PIL import Image
from fastapi.testclient import TestClient
from io import BytesIO
from pathlib import Path
from sqlalchemy import event as sa_event
from sqlalchemy import insert as sa_insert
from sqlalchemy import text
from sqlmodel import Session, delete, select, update
from urllib.parse import quote

from pixlstash.database import OCR_TEXT_MATCH_WEIGHT, SEARCH_MATCH_FLOORS
from pixlstash.db_models import (
    Character,
    DeletedFileLog,
    Face,
    GuestScore,
    GuestSession,
    ImportFolder,
    MetaData,
    Picture,
    PictureLikeness,
    PictureLikenessQueue,
    PictureProjectMember,
    PictureSet,
    PictureSetMember,
    PictureStack,
    Project,
    ProjectAttachment,
    Quality,
    ReferenceFolder,
    Tag,
    TagPrediction,
)
import pixlstash.routes.pictures as pictures_routes
from pixlstash.inference.cpu_query_encoders import (
    LOAD_FAILED_DETAIL,
    CpuQueryEncodersNotReadyError,
)
from pixlstash.pixl_logging import get_logger
from pixlstash.services.library_settings_service import set_caption_sync
from pixlstash.routes.pictures import _misc as pictures_misc
from pixlstash.tasks.tag_task import TagTask
from pixlstash.tasks.task_type import TaskType
from pixlstash.utils.insightface_model_utils import DEFAULT_MODEL_PACK
from pixlstash.server import BuildAssets, Server
from pixlstash.utils.service.picture_stats import clear_stats_cache
from tests.utils import (
    bearer_client,
    random_png,
    seed_likeness_stable,
    upload_pictures_and_wait,
    wait_for_faces,
)

logger = get_logger(__name__)

_REGRESSION_DIR = Path(__file__).resolve().parent / "regression"

# CI runs in a reduced-size mode, but some tests intentionally reference
# fixture indices up to 15.
TEST_SIZE = 16 if os.getenv("GITHUB_ACTIONS") == "true" else 50
random_images = [random_png(i) for i in range(TEST_SIZE)]
total_bytes = sum(len(img) for img in random_images)


def get_project_version():
    pyproject_path = os.path.join(os.path.dirname(__file__), "../pyproject.toml")
    with open(pyproject_path, "rb") as f:
        data = tomllib.load(f)
    return data["project"]["version"]


def log_resources(label):
    process = psutil.Process()
    rss = process.memory_info().rss / (1024 * 1024)
    logger.info(f"[RESOURCE] {label}: RSS={rss:.2f}MB, Threads={process.num_threads()}")
    logger.info(f"[RESOURCE] {label}: gc objects={len(gc.get_objects())}")
    counter = collections.Counter(type(obj) for obj in gc.get_objects())
    logger.info(f"[RESOURCE] {label}: Top object types: {counter.most_common(5)}")
    if tracemalloc.is_tracing():
        logger.info(
            f"[RESOURCE] {label}: Tracemalloc current={tracemalloc.get_traced_memory()[0] / (1024 * 1024):.2f}MB, peak={tracemalloc.get_traced_memory()[1] / (1024 * 1024):.2f}MB"
        )


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, ensure_ascii=False, sort_keys=True)
        handle.write("\n")


def _write_semantic_regression_temp_artifact(actual: dict, device_tag: str) -> Path:
    temp_root = Path(tempfile.gettempdir()) / "pixlstash" / "semantic-regression"
    temp_root.mkdir(parents=True, exist_ok=True)
    artifact_path = temp_root / (
        f"semantic_search_{device_tag}_actual_{int(time.time() * 1000)}.json"
    )
    _write_json(artifact_path, actual)
    return artifact_path


_SEMANTIC_SCORE_TOLERANCE = 0.005


def _check_semantic_search_regression(
    regression_path: Path, actual: dict, device_tag: str
) -> None:
    """Compare *actual* against the baseline in *regression_path*.

    Scores are compared with ``_SEMANTIC_SCORE_TOLERANCE`` tolerance so that
    minor floating-point drift (e.g. from GPU non-determinism or occasional
    CPU spillover) does not produce false failures.  Baselines are treated as
    read-only by tests: when the baseline is missing or results diverge,
    the current payload is written to a temporary artifact and an AssertionError
    is raised so the developer can review and update the baseline intentionally.
    """
    if not regression_path.exists():
        artifact_path = _write_semantic_regression_temp_artifact(actual, device_tag)
        raise AssertionError(
            f"Semantic search baseline is missing for device='{device_tag}'.\n"
            f"Expected baseline: {regression_path}\n"
            f"Captured actual payload: {artifact_path}"
        )

    with open(regression_path, encoding="utf-8") as fh:
        baseline = json.load(fh)

    failures: list[str] = []

    baseline_queries = {row["query"]: row for row in baseline.get("queries", [])}
    for row in actual.get("queries", []):
        query = row["query"]
        if query not in baseline_queries:
            failures.append(f"New query not in baseline: {query!r}")
            continue
        base_row = baseline_queries[query]
        if row.get("top_description") != base_row.get("top_description"):
            failures.append(
                f"top_description changed for query {query!r}:\n"
                f"  baseline: {base_row.get('top_description')!r}\n"
                f"  actual:   {row.get('top_description')!r}"
            )
        score_delta = abs(float(row["top_score"]) - float(base_row["top_score"]))
        if score_delta > _SEMANTIC_SCORE_TOLERANCE:
            failures.append(
                f"top_score moved by {score_delta:.4f} (tolerance {_SEMANTIC_SCORE_TOLERANCE}) "
                f"for query {query!r}: baseline={base_row['top_score']} actual={row['top_score']}"
            )

    for key in ("avg_top_score", "min_top_score"):
        base_val = float(baseline.get("summary", {}).get(key, 0))
        actual_val = float(actual.get("summary", {}).get(key, 0))
        delta = abs(actual_val - base_val)
        if delta > _SEMANTIC_SCORE_TOLERANCE:
            failures.append(
                f"summary.{key} moved by {delta:.4f} (tolerance {_SEMANTIC_SCORE_TOLERANCE}): "
                f"baseline={base_val} actual={actual_val}"
            )

    if failures:
        artifact_path = _write_semantic_regression_temp_artifact(actual, device_tag)
        raise AssertionError(
            f"Semantic search regression detected for device='{device_tag}'.\n"
            f"Baseline file was not modified: {regression_path.name}.\n"
            f"Captured actual payload: {artifact_path}\n\n" + "\n".join(failures)
        )


# Library tables emptied before every test. Child rows before parent rows so
# FK constraints are satisfied even with enforcement on. ``User``/``UserToken``
# are deliberately absent: the module shares one logged-in client, and wiping
# identity would cost a ~0.45 s credential re-mint per test for no benefit -
# nothing here asserts anything about authentication.
_LIBRARY_TABLES = [
    PictureLikenessQueue,
    PictureLikeness,
    PictureProjectMember,
    PictureSetMember,
    TagPrediction,
    Face,
    Quality,
    MetaData,
    DeletedFileLog,
    ProjectAttachment,
    PictureStack,
    Picture,
    PictureSet,
    Project,
    Character,
    ReferenceFolder,
    ImportFolder,
    Tag,
    GuestScore,
    GuestSession,
]

_DB_BASENAMES = {"vault.db", "vault.db-wal", "vault.db-shm", "vault.db-journal"}


@pytest.fixture(scope="module")
def server():
    """One Server for the whole module.

    Construction (DB migrations, vault start-up, route registration) is the
    single largest per-test cost in this file and none of the tests below
    assert anything about it, so it is paid once. ``clean_library`` restores a
    pristine library between tests.
    """
    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = os.path.join(temp_dir, "server_config.json")
        with Server(server_config_path=server_config_path) as srv:
            yield srv


@pytest.fixture(scope="module")
def client(server):
    """One logged-in client for the whole module.

    The first login also *sets* the password, exactly as it did per test
    before. Both the hash on set and the hash on verify are deliberately slow
    (~0.15 s each), so the session is established once and reused; the identity
    tables are excluded from ``clean_library`` to keep it valid. The session is
    re-proven before every test - see ``clean_library``.
    """
    api_client = TestClient(server.api)
    response = api_client.post(
        "/login", json={"username": "testuser", "password": "testpassword"}
    )
    assert response.status_code == 200, response.text
    return api_client


def _reset_pipeline_bookkeeping(vault) -> None:
    """Drop every in-memory record of work that the stopped schedulers held.

    Both structures below are drained on the *completion* path of a task, and a
    task cancelled by ``TaskRunner.stop`` never gets there. Left behind, they
    are not merely untidy - emptying ``picture`` makes SQLite hand out ids from
    1 again, so stale entries name the *next* test's pictures:

    * ``WorkPlanner._inflight_by_finder`` keeps a count that never returns to
      zero, so a finder sitting at its in-flight cap stops submitting and any
      finder that ``depends_on`` it never runs at all;
    * ``BaseTaskFinder._claimed_picture_ids`` keeps ids claimed forever, and
      ``_filter_and_claim`` then skips exactly the pictures the next test just
      uploaded - they never get an embedding, likeness parameters or faces, and
      a test waiting on the pipeline waits until its timeout.

    Both were observed: leaving them behind cost two tests a 180 s
    ``likeness pipeline did not settle`` timeout and lost a third one picture's
    faces. ``UnprocessableImageRegistry`` needs no help - it re-stats the file
    it recorded, and the reset deleted it, so a recycled id prunes itself.
    """
    planner = vault._work_planner
    if planner is not None:
        with planner._lock:
            planner._inflight_by_finder.clear()
            planner._finder_by_task_id.clear()
            planner._finder_exhausted.clear()
    for finder in (vault._planner_work_finders or {}).values():
        claim_lock = getattr(finder, "_claim_lock", None)
        if claim_lock is None:
            continue
        with claim_lock:
            finder._claimed_picture_ids.clear()


@pytest.fixture(autouse=True)
def clean_library(request, server, client):
    """Empty the shared library before each test, then prove it is empty.

    Restores what a fresh ``Server`` used to give each test:

    * the work planner and task runner are stopped, so no background task from
      the previous test is alive while the next one runs. That is not just
      tidiness: emptying ``picture`` makes SQLite reuse ids from 1, so a
      surviving face-extraction or quality task writes its result onto a
      *different* picture that happens to hold the id it captured. Stopping is
      exactly what ``Server.__exit__`` used to do between tests here;
    * every library table is emptied;
    * every file under ``image_root`` except the SQLite database is deleted, so
      disk state matches the database;
    * the scheduler's in-memory work bookkeeping is cleared before it restarts
      (``_reset_pipeline_bookkeeping``). A fresh Server started with all of it
      empty; a cancelled task never reaches the code that would drain it.

    The assertions afterwards are what make sharing safe to rely on, and they
    check *identity* rather than counts: an absent object and a refused request
    produce the same status code, so "the library is empty" and "the credential
    is live" have to be established separately. A test asserting
    ``pic_b not in ids`` would otherwise pass just as happily against a query
    that was denied or a wipe that silently did nothing.
    """
    vault = server.vault
    planner, runner = vault._work_planner, vault._task_runner
    if planner is not None:
        # Handing over a tag task waits for its model, which took 15-20 s on a
        # CPU runner.
        assert planner.stop(timeout_s=120), "the planner is still handing over a task"
    if runner is not None:
        runner.stop()

    def _wipe(session: Session):
        # ``picture.stack_id -> picturestack.id`` and ``picture.source_picture_id
        # -> picture.id`` are the references no delete order below satisfies, so
        # they are nulled first and the remaining tables delete children before
        # parents. That UPDATE is also what opens the transaction: pysqlite
        # emits BEGIN lazily on the first DML, and ``defer_foreign_keys`` only
        # holds for the transaction it is set in, so issued ahead of any
        # statement it runs in autocommit and is gone again by COMMIT (#822
        # measured it reading back 0). The pragma is therefore a safety net over
        # an order that already holds, and the assertion proves it engaged
        # rather than assuming it. Preferred over toggling ``foreign_keys`` off
        # and on: it is scoped to this transaction and resets itself, so a
        # delete that raises cannot leave enforcement disabled on a pooled
        # connection for the rest of the module. Removing the pragma from this
        # exact order was tried and stays green, which is what makes it a net
        # rather than the thing correctness rests on.
        session.exec(update(Picture).values(stack_id=None, source_picture_id=None))
        session.exec(text("PRAGMA defer_foreign_keys = ON"))
        assert session.exec(text("PRAGMA defer_foreign_keys")).one()[0] == 1, (
            "deferred FK enforcement did not engage; the deletes below would be "
            "order-sensitive without it"
        )
        for model in _LIBRARY_TABLES:
            session.exec(delete(model))
        session.commit()

    vault.db.run_task(_wipe)

    image_root = vault.image_root
    for entry in os.listdir(image_root):
        if entry in _DB_BASENAMES:
            continue
        path = os.path.join(image_root, entry)
        if os.path.isdir(path):
            shutil.rmtree(path, ignore_errors=True)
        else:
            try:
                os.remove(path)
            except OSError as exc:
                logger.warning(
                    f"Could not delete {path} during library reset: {exc}. "
                    "A stale file here can make a later import report 'duplicate'."
                )

    _reset_pipeline_bookkeeping(vault)
    if runner is not None:
        runner.start()
    if planner is not None:
        planner.start()

    protected = client.get("/protected")
    assert protected.status_code == 200, (
        f"the shared session is no longer authenticated ({protected.status_code}: "
        f"{protected.text}) - every assertion below would prove nothing"
    )
    for endpoint in ("/pictures", "/characters", "/picture_sets", "/projects"):
        remaining = client.get(endpoint)
        assert remaining.status_code == 200, remaining.text
        assert remaining.json() == [], (
            f"{endpoint} is not empty after the reset: {remaining.json()} - a "
            "previous test leaked state into this one"
        )

    log_resources(f"START {request.node.name}")
    yield
    gc.collect()
    log_resources(f"END {request.node.name}")


def test_upload_existing_picture(client):
    """Test uploading an existing picture."""
    # Create a new picture
    img_bytes = random_images[0]
    images = [("file", ("master.png", img_bytes, "image/png"))]
    import_status = upload_pictures_and_wait(client, images)
    assert import_status["status"] == "completed"
    assert import_status["results"][0]["status"] == "success"
    picture_id_1 = import_status["results"][0]["picture_id"]

    # Fetch the picture and check it
    fetch_r1 = client.get(f"/pictures/{picture_id_1}/metadata")
    assert 200 == fetch_r1.status_code, "Error: " + fetch_r1.text
    fetched_picture = fetch_r1.json()
    assert fetched_picture["id"] == picture_id_1
    # A still PNG is one frame; the lightbox hides the Frames row for it.
    assert fetched_picture["frame_count"] == 1

    # Upload a new file
    img_bytes2 = random_images[1]
    files2 = [("file", ("iteration2.png", img_bytes2, "image/png"))]
    import_status_2 = upload_pictures_and_wait(client, files2)
    assert import_status_2["status"] == "completed"
    assert import_status_2["results"][0]["status"] == "success"
    picture_id_2 = import_status_2["results"][0]["picture_id"]

    # Fetch the new picture and check association
    fetch_r2 = client.get(f"/pictures/{picture_id_2}/metadata")
    assert 200 == fetch_r2.status_code, "Error: " + fetch_r2.text
    fetched_picture_2 = fetch_r2.json()
    logger.info(f"Fetched picture 2 metadata: {fetched_picture_2}")
    assert fetched_picture_2["id"] == picture_id_2

    # Upload the first picture again. Should report duplicate
    files3 = [("file", ("random_name.png", img_bytes, "image/png"))]
    import_status_3 = upload_pictures_and_wait(client, files3)
    assert import_status_3["status"] == "completed"
    assert import_status_3["results"][0]["status"] == "duplicate"

    image_bytes3 = random_images[2]
    # Upload two pictures at once, one existing and one new
    files4 = [
        files2[0],
        ("file", ("random_name2.png", image_bytes3, "image/png")),
    ]
    import_status_4 = upload_pictures_and_wait(client, files4)
    assert import_status_4["status"] == "completed"
    for i, result in enumerate(import_status_4["results"]):
        if i == 0:
            assert result["status"] == "duplicate"  # Existing picture
        else:
            assert result["status"] == "success"  # New picture


def test_duplicate_import_updates_project_context(client):
    """Duplicate imports should still apply project association context."""
    img_bytes = random_images[0]
    files = [("file", ("duplicate-project.png", img_bytes, "image/png"))]

    first_import = upload_pictures_and_wait(client, files)
    assert first_import["status"] == "completed"
    assert first_import["results"][0]["status"] == "success"
    picture_id = first_import["results"][0]["picture_id"]

    unrelated_import = upload_pictures_and_wait(
        client,
        [("file", ("unrelated.png", random_images[1], "image/png"))],
    )
    assert unrelated_import["status"] == "completed"
    assert unrelated_import["results"][0]["status"] == "success"
    unrelated_picture_id = unrelated_import["results"][0]["picture_id"]

    project_resp = client.post(
        "/projects",
        json={"name": "Import Context Project"},
    )
    assert project_resp.status_code == 200
    project_id = project_resp.json()["id"]

    duplicate_import = upload_pictures_and_wait(
        client,
        files,
        form_data={"project_id": str(project_id)},
    )
    assert duplicate_import["status"] == "completed"
    assert duplicate_import["results"][0]["status"] == "duplicate"
    assert duplicate_import["results"][0]["picture_id"] == picture_id

    metadata_resp = client.get(f"/pictures/{picture_id}/metadata")
    assert metadata_resp.status_code == 200
    assert metadata_resp.json().get("project_id") == project_id

    unrelated_metadata_resp = client.get(f"/pictures/{unrelated_picture_id}/metadata")
    assert unrelated_metadata_resp.status_code == 200
    assert unrelated_metadata_resp.json().get("project_id") is None


def test_set_project_for_existing_pictures_bulk(client):
    """Bulk project assignment endpoint should update only targeted pictures and support unassign."""
    first_import = upload_pictures_and_wait(
        client,
        [("file", ("bulk-project-a.png", random_images[2], "image/png"))],
    )
    second_import = upload_pictures_and_wait(
        client,
        [("file", ("bulk-project-b.png", random_images[3], "image/png"))],
    )

    pic_a = first_import["results"][0]["picture_id"]
    pic_b = second_import["results"][0]["picture_id"]

    project_resp = client.post(
        "/projects",
        json={"name": "Bulk Set Project"},
    )
    assert project_resp.status_code == 200
    project_id = project_resp.json()["id"]

    set_resp = client.patch(
        "/pictures/project",
        json={"picture_ids": [pic_a], "project_id": project_id},
    )
    assert set_resp.status_code == 200
    assert set_resp.json().get("updated_count") == 1

    meta_a = client.get(f"/pictures/{pic_a}/metadata")
    meta_b = client.get(f"/pictures/{pic_b}/metadata")
    assert meta_a.status_code == 200
    assert meta_b.status_code == 200
    assert meta_a.json().get("project_id") == project_id
    assert meta_b.json().get("project_id") is None

    unset_resp = client.patch(
        "/pictures/project",
        json={"picture_ids": [pic_a], "project_id": None},
    )
    assert unset_resp.status_code == 200
    assert unset_resp.json().get("updated_count") == 1

    meta_a_after = client.get(f"/pictures/{pic_a}/metadata")
    assert meta_a_after.status_code == 200
    assert meta_a_after.json().get("project_id") is None


def test_set_project_reconciles_project_set_membership(client):
    """Adding another project membership should not remove existing set memberships."""
    imported = upload_pictures_and_wait(
        client,
        [
            (
                "file",
                (
                    "project-membership-reconcile.png",
                    random_images[12],
                    "image/png",
                ),
            )
        ],
    )
    pic_id = imported["results"][0]["picture_id"]

    project_a_resp = client.post("/projects", json={"name": "Membership Project A"})
    project_b_resp = client.post("/projects", json={"name": "Membership Project B"})
    assert project_a_resp.status_code == 200
    assert project_b_resp.status_code == 200
    project_a_id = project_a_resp.json()["id"]
    project_b_id = project_b_resp.json()["id"]

    set_resp = client.post(
        "/picture_sets",
        json={"name": "Membership Set A", "project_id": project_a_id},
    )
    assert set_resp.status_code == 200
    set_id = (set_resp.json().get("picture_set") or {}).get("id")
    assert set_id is not None

    add_resp = client.post(f"/picture_sets/{set_id}/members/{pic_id}")
    assert add_resp.status_code == 200

    assign_a_resp = client.patch(
        "/pictures/project",
        json={"picture_ids": [pic_id], "project_id": project_a_id},
    )
    assert assign_a_resp.status_code == 200

    before_members_resp = client.get(f"/picture_sets/{set_id}/members")
    assert before_members_resp.status_code == 200
    assert pic_id in set(before_members_resp.json().get("picture_ids") or [])

    move_resp = client.patch(
        "/pictures/project",
        json={"picture_ids": [pic_id], "project_id": project_b_id},
    )
    assert move_resp.status_code == 200

    after_members_resp = client.get(f"/picture_sets/{set_id}/members")
    assert after_members_resp.status_code == 200
    assert pic_id in set(after_members_resp.json().get("picture_ids") or [])

    project_a_pictures_resp = client.get(
        "/pictures",
        params={"project_id": str(project_a_id)},
    )
    project_b_pictures_resp = client.get(
        "/pictures",
        params={"project_id": str(project_b_id)},
    )
    assert project_a_pictures_resp.status_code == 200
    assert project_b_pictures_resp.status_code == 200
    project_a_ids = {p.get("id") for p in project_a_pictures_resp.json()}
    project_b_ids = {p.get("id") for p in project_b_pictures_resp.json()}
    assert pic_id in project_a_ids
    assert pic_id in project_b_ids

    metadata_resp = client.get(f"/pictures/{pic_id}/metadata")
    assert metadata_resp.status_code == 200
    assert metadata_resp.json().get("project_id") == project_b_id


def test_unassigned_picture_query_respects_project_filter(client):
    """UNASSIGNED picture queries should honor project scope filters."""
    first_import = upload_pictures_and_wait(
        client,
        [("file", ("unassigned-project-a.png", random_images[4], "image/png"))],
    )
    second_import = upload_pictures_and_wait(
        client,
        [("file", ("unassigned-project-b.png", random_images[5], "image/png"))],
    )

    pic_a = first_import["results"][0]["picture_id"]
    pic_b = second_import["results"][0]["picture_id"]

    project_resp = client.post(
        "/projects",
        json={"name": "Unassigned Scoped Query Project"},
    )
    assert project_resp.status_code == 200
    project_id = project_resp.json()["id"]

    set_resp = client.patch(
        "/pictures/project",
        json={"picture_ids": [pic_a], "project_id": project_id},
    )
    assert set_resp.status_code == 200

    scoped_resp = client.get(
        "/pictures",
        params={"character_id": "UNASSIGNED", "project_id": str(project_id)},
    )
    assert scoped_resp.status_code == 200
    scoped_ids = {item.get("id") for item in scoped_resp.json()}
    assert pic_a in scoped_ids
    assert pic_b not in scoped_ids

    unassigned_project_resp = client.get(
        "/pictures",
        params={"character_id": "UNASSIGNED", "project_id": "UNASSIGNED"},
    )
    assert unassigned_project_resp.status_code == 200
    unassigned_project_ids = {item.get("id") for item in unassigned_project_resp.json()}
    assert pic_b in unassigned_project_ids
    assert pic_a not in unassigned_project_ids

    summary_scoped_resp = client.get(
        "/characters/UNASSIGNED/summary",
        params={"project_id": str(project_id)},
    )
    assert summary_scoped_resp.status_code == 200
    assert summary_scoped_resp.json().get("image_count") == 1

    summary_unassigned_project_resp = client.get(
        "/characters/UNASSIGNED/summary",
        params={"project_id": "UNASSIGNED"},
    )
    assert summary_unassigned_project_resp.status_code == 200
    assert summary_unassigned_project_resp.json().get("image_count") == 1


def test_unassigned_excludes_stack_when_any_member_is_in_set(client):
    """Unassigned should exclude the entire stack if any member is in a picture set."""
    first_import = upload_pictures_and_wait(
        client,
        [
            (
                "file",
                ("unassigned-stack-set-a.png", random_images[6], "image/png"),
            )
        ],
    )
    second_import = upload_pictures_and_wait(
        client,
        [
            (
                "file",
                ("unassigned-stack-set-b.png", random_images[7], "image/png"),
            )
        ],
    )

    pic_a = first_import["results"][0]["picture_id"]
    pic_b = second_import["results"][0]["picture_id"]

    stack_resp = client.post("/stacks", json={"picture_ids": [pic_a, pic_b]})
    assert stack_resp.status_code == 200

    set_resp = client.post(
        "/picture_sets",
        json={"name": "Unassigned Stack Exclusion Set"},
    )
    assert set_resp.status_code == 200
    set_id = (set_resp.json().get("picture_set") or {}).get("id")
    assert set_id is not None

    add_member_resp = client.post(f"/picture_sets/{set_id}/members/{pic_a}")
    assert add_member_resp.status_code == 200

    unassigned_resp = client.get("/pictures", params={"character_id": "UNASSIGNED"})
    assert unassigned_resp.status_code == 200
    unassigned_ids = {item.get("id") for item in unassigned_resp.json()}
    assert pic_a not in unassigned_ids
    assert pic_b not in unassigned_ids

    summary_resp = client.get("/characters/UNASSIGNED/summary")
    assert summary_resp.status_code == 200
    assert summary_resp.json().get("image_count") == 0


def test_unassigned_by_splits_no_character_from_no_set(server, client):
    """``unassigned_by`` narrows UNASSIGNED to one half (#1488): ``character``
    ignores sets, ``set`` ignores named faces, and leaving it out keeps both.
    ``stack_mate`` has no named face but is stacked with ``named``, so the
    stack rule excludes it from the character half only. (Sets need no such
    case: set membership is stack-atomic, so a set member's mate is a member.)"""
    ids = {}
    for index, name in enumerate(("named", "in_set", "stack_mate", "neither")):
        imported = upload_pictures_and_wait(
            client,
            [
                (
                    "file",
                    (f"unassigned-by-{name}.png", random_images[index], "image/png"),
                )
            ],
        )
        ids[name] = imported["results"][0]["picture_id"]

    character_resp = client.post("/characters", json={"name": "Unassigned By"})
    assert character_resp.status_code == 200
    character_id = character_resp.json()["character"]["id"]

    def create_face(session):
        session.add(
            Face(
                picture_id=ids["named"],
                frame_index=0,
                face_index=0,
                character_id=character_id,
                bbox=[0, 0, 16, 16],
            )
        )
        session.commit()

    server.vault.db.run_task(create_face)

    set_resp = client.post("/picture_sets", json={"name": "Unassigned By Set"})
    assert set_resp.status_code == 200
    set_id = set_resp.json()["picture_set"]["id"]
    member_resp = client.post(f"/picture_sets/{set_id}/members/{ids['in_set']}")
    assert member_resp.status_code == 200
    stack_resp = client.post(
        "/stacks", json={"picture_ids": [ids["named"], ids["stack_mate"]]}
    )
    assert stack_resp.status_code == 200

    expected = {
        None: {"neither"},
        "character": {"in_set", "neither"},
        "set": {"named", "stack_mate", "neither"},
    }
    for unassigned_by, names in expected.items():
        params = {"character_id": "UNASSIGNED"}
        if unassigned_by:
            params["unassigned_by"] = unassigned_by
        listed = client.get("/pictures", params=params)
        assert listed.status_code == 200
        listed_ids = {item["id"] for item in listed.json()}
        assert listed_ids & set(ids.values()) == {ids[n] for n in names}, params
        counted = client.get("/pictures/count", params=params)
        assert counted.status_code == 200
        assert counted.json()["count"] == len(names), params

    # A set filter keeps the No character view to the set.
    params = {
        "character_id": "UNASSIGNED",
        "unassigned_by": "character",
        "set_id": set_id,
    }
    listed = client.get("/pictures", params=params)
    assert listed.status_code == 200
    assert {item["id"] for item in listed.json()} & set(ids.values()) == {ids["in_set"]}
    assert client.get("/pictures/count", params=params).json()["count"] == 1

    bad = client.get(
        "/pictures", params={"character_id": "UNASSIGNED", "unassigned_by": "both"}
    )
    assert bad.status_code == 422


def test_unassigned_ignores_a_stack_sibling_in_the_scrapheap(server, client):
    """A Scrapheap picture keeps its stack, face and set, but does not assign
    its live sibling. ``named`` has a named face and is stacked with ``loose``,
    both in one set. Once ``named`` is in the Scrapheap and ``loose`` has left
    the set (which leaves a Scrapheap member alone), ``loose`` is in neither."""
    ids = {}
    for index, name in enumerate(("named", "loose")):
        imported = upload_pictures_and_wait(
            client,
            [
                (
                    "file",
                    (
                        f"unassigned-binned-{name}.png",
                        random_images[index],
                        "image/png",
                    ),
                )
            ],
        )
        ids[name] = imported["results"][0]["picture_id"]

    character_resp = client.post("/characters", json={"name": "Binned Sibling"})
    assert character_resp.status_code == 200
    character_id = character_resp.json()["character"]["id"]

    def create_face(session):
        session.add(
            Face(
                picture_id=ids["named"],
                frame_index=0,
                face_index=0,
                character_id=character_id,
                bbox=[0, 0, 16, 16],
            )
        )
        session.commit()

    server.vault.db.run_task(create_face)
    stack_resp = client.post("/stacks", json={"picture_ids": list(ids.values())})
    assert stack_resp.status_code == 200
    set_resp = client.post("/picture_sets", json={"name": "Binned Sibling Set"})
    assert set_resp.status_code == 200
    set_id = set_resp.json()["picture_set"]["id"]
    # Adding one stack member adds the whole stack.
    member_resp = client.post(f"/picture_sets/{set_id}/members/{ids['named']}")
    assert member_resp.status_code == 200

    def unassigned(unassigned_by: str) -> set[int]:
        params = {"character_id": "UNASSIGNED", "unassigned_by": unassigned_by}
        listed = client.get("/pictures", params=params)
        assert listed.status_code == 200
        found = {item["id"] for item in listed.json()} & set(ids.values())
        counted = client.get("/pictures/count", params=params)
        assert counted.status_code == 200
        assert counted.json()["count"] == len(found), params
        return found

    assert unassigned("character") == set()
    assert unassigned("set") == set()

    assert client.delete(f"/pictures/{ids['named']}").status_code == 200
    removed = client.delete(f"/picture_sets/{set_id}/members/{ids['loose']}")
    assert removed.status_code == 200

    assert unassigned("character") == {ids["loose"]}
    assert unassigned("set") == {ids["loose"]}

    # The Scrapheap keeps to a set filter too: ``named`` is still a member.
    assert client.delete(f"/pictures/{ids['loose']}").status_code == 200
    params = {"only_deleted": "true", "set_id": set_id}
    binned = client.get("/pictures", params=params)
    assert binned.status_code == 200
    assert {item["id"] for item in binned.json()} & set(ids.values()) == {ids["named"]}
    assert client.get("/pictures/count", params=params).json()["count"] == 1


def test_unassigned_lists_the_stack_member_a_picture_link_shares(server, client):
    """A link to one stack member shows that member on the No character and No
    set grids although the stack's cover is outside the link; the owner sees
    the cover."""
    ids = []
    for index in range(2):
        imported = upload_pictures_and_wait(
            client,
            [
                (
                    "file",
                    (
                        f"unassigned-shared-member-{index}.png",
                        random_images[index],
                        "image/png",
                    ),
                )
            ],
        )
        ids.append(imported["results"][0]["picture_id"])
    assert client.post("/stacks", json={"picture_ids": ids}).status_code == 200

    def stack_positions(session):
        rows = session.exec(
            select(Picture.stack_position, Picture.id).where(Picture.id.in_(ids))
        ).all()
        return dict(rows)

    positions = server.vault.db.run_task(stack_positions)
    cover, member = positions[0], positions[1]

    minted = client.post(
        "/users/me/token",
        json={
            "description": "one stack member",
            "scope": "READ",
            "resource_type": "picture",
            "resource_id": member,
        },
    )
    assert minted.status_code == 200, minted.text
    shared = bearer_client(server, minted.json()["token"])
    try:
        for unassigned_by in ("character", "set"):
            params = {
                "character_id": "UNASSIGNED",
                "unassigned_by": unassigned_by,
                "fields": "grid",
            }

            def listed(reader) -> set[int]:
                response = reader.get("/pictures", params=params)
                assert response.status_code == 200, response.text
                return {item["id"] for item in response.json()} & set(ids)

            assert listed(client) == {cover}, unassigned_by
            assert listed(shared) == {member}, unassigned_by
    finally:
        revoked = client.delete(f"/users/me/token/{minted.json()['token_id']}")
        assert revoked.status_code == 200, revoked.text


def test_stacking_unions_project_membership_across_members(client):
    """Stack membership is atomic: stacking pictures from different projects
    unions their project memberships so every member belongs to every project
    the stack touches. The (unassigned) stack then appears in each project's
    UNASSIGNED grid, collapsed to a single leader, regardless of which member
    is the leader."""
    import_a = upload_pictures_and_wait(
        client,
        [
            (
                "file",
                (
                    "unassigned-project-stack-a.png",
                    random_images[0],
                    "image/png",
                ),
            )
        ],
    )
    import_b = upload_pictures_and_wait(
        client,
        [
            (
                "file",
                (
                    "unassigned-project-stack-b.png",
                    random_images[1],
                    "image/png",
                ),
            )
        ],
    )

    pic_a = import_a["results"][0]["picture_id"]
    pic_b = import_b["results"][0]["picture_id"]

    project_a_resp = client.post("/projects", json={"name": "Project A"})
    project_b_resp = client.post("/projects", json={"name": "Project B"})
    assert project_a_resp.status_code == 200
    assert project_b_resp.status_code == 200
    project_a_id = project_a_resp.json()["id"]
    project_b_id = project_b_resp.json()["id"]

    assign_resp = client.patch(
        "/pictures/project",
        json={
            "picture_ids": [pic_a, pic_b],
            "project_id": project_a_id,
        },
    )
    assert assign_resp.status_code == 200

    clear_b_resp = client.patch(
        "/pictures/project",
        json={"picture_ids": [pic_b], "project_id": None},
    )
    assert clear_b_resp.status_code == 200

    assign_b_resp = client.patch(
        "/pictures/project",
        json={"picture_ids": [pic_b], "project_id": project_b_id},
    )
    assert assign_b_resp.status_code == 200

    stack_resp = client.post("/stacks", json={"picture_ids": [pic_a, pic_b]})
    assert stack_resp.status_code == 200
    stack_id = stack_resp.json().get("id")
    assert stack_id is not None

    # Force pic_b to be the stack leader.
    reorder_resp = client.patch(
        f"/stacks/{stack_id}/order",
        json={"picture_ids": [pic_b, pic_a]},
    )
    assert reorder_resp.status_code == 200

    # Union: stacking pic_a (project A) with pic_b (project B) makes both
    # pictures belong to BOTH projects.
    def project_ids(project_id):
        resp = client.get("/pictures", params={"project_id": str(project_id)})
        assert resp.status_code == 200
        return {item.get("id") for item in resp.json()}

    assert {pic_a, pic_b} <= project_ids(project_a_id)
    assert {pic_a, pic_b} <= project_ids(project_b_id)

    # The unassigned (no character/set) stack appears in project A's
    # UNASSIGNED grid, collapsed to a single leader.
    grid_resp = client.get(
        "/pictures",
        params={
            "character_id": "UNASSIGNED",
            "project_id": str(project_a_id),
            "fields": "grid",
        },
    )
    assert grid_resp.status_code == 200
    grid_ids = {item.get("id") for item in grid_resp.json()}
    assert len(grid_ids & {pic_a, pic_b}) == 1


def test_unassigned_project_scope_uses_project_character_and_set_membership_only(
    server, client
):
    """Project-scoped UNASSIGNED should ignore assignments from other projects."""
    imported = upload_pictures_and_wait(
        client,
        [
            (
                "file",
                (
                    "project-scope-assignment.png",
                    random_images[2],
                    "image/png",
                ),
            )
        ],
    )
    pic_id = imported["results"][0]["picture_id"]

    project_a_resp = client.post("/projects", json={"name": "Project Scope A"})
    project_b_resp = client.post("/projects", json={"name": "Project Scope B"})
    assert project_a_resp.status_code == 200
    assert project_b_resp.status_code == 200
    project_a_id = project_a_resp.json()["id"]
    project_b_id = project_b_resp.json()["id"]

    assign_project_resp = client.patch(
        "/pictures/project",
        json={"picture_ids": [pic_id], "project_id": project_a_id},
    )
    assert assign_project_resp.status_code == 200

    character_resp = client.post(
        "/characters",
        json={"name": "Other Project Character", "project_id": project_b_id},
    )
    assert character_resp.status_code == 200
    character_id = (character_resp.json().get("character") or {}).get("id")
    assert character_id is not None

    def create_face(session, picture_id, target_character_id):
        face = Face(
            picture_id=picture_id,
            frame_index=0,
            face_index=0,
            character_id=target_character_id,
            bbox=[0, 0, 16, 16],
        )
        session.add(face)
        session.commit()
        return face.id

    created_face_id = server.vault.db.run_task(create_face, pic_id, character_id)
    assert created_face_id is not None

    set_resp = client.post(
        "/picture_sets",
        json={
            "name": "Other Project Set",
            "project_id": project_b_id,
        },
    )
    assert set_resp.status_code == 200
    other_project_set_id = (set_resp.json().get("picture_set") or {}).get("id")
    assert other_project_set_id is not None

    def force_set_member(session, target_set_id: int, target_picture_id: int):
        exists = session.exec(
            select(PictureSetMember).where(
                PictureSetMember.set_id == target_set_id,
                PictureSetMember.picture_id == target_picture_id,
            )
        ).first()
        if not exists:
            session.add(
                PictureSetMember(
                    set_id=target_set_id,
                    picture_id=target_picture_id,
                )
            )
            session.commit()

    server.vault.db.run_task(force_set_member, other_project_set_id, pic_id)

    # Global unassigned should exclude this picture (it is globally assigned).
    global_unassigned_resp = client.get(
        "/pictures",
        params={"character_id": "UNASSIGNED"},
    )
    assert global_unassigned_resp.status_code == 200
    global_unassigned_ids = {item.get("id") for item in global_unassigned_resp.json()}
    assert pic_id not in global_unassigned_ids

    # Project-A-scoped unassigned should include it because assignments are
    # only to project-B character/set.
    project_unassigned_resp = client.get(
        "/pictures",
        params={"character_id": "UNASSIGNED", "project_id": str(project_a_id)},
    )
    assert project_unassigned_resp.status_code == 200
    project_unassigned_ids = {item.get("id") for item in project_unassigned_resp.json()}
    assert pic_id in project_unassigned_ids

    summary_resp = client.get(
        "/characters/UNASSIGNED/summary",
        params={"project_id": str(project_a_id)},
    )
    assert summary_resp.status_code == 200
    assert summary_resp.json().get("image_count") == 1


def test_unassigned_project_scope_ignores_global_character_and_set_assignments(
    server, client
):
    """Project-scoped UNASSIGNED should include pictures assigned only to global groups."""
    imported = upload_pictures_and_wait(
        client,
        [
            (
                "file",
                (
                    "project-scope-global-assignment.png",
                    random_images[9],
                    "image/png",
                ),
            )
        ],
    )
    pic_id = imported["results"][0]["picture_id"]

    project_resp = client.post("/projects", json={"name": "Project Scope Global Test"})
    assert project_resp.status_code == 200
    project_id = project_resp.json()["id"]

    assign_project_resp = client.patch(
        "/pictures/project",
        json={"picture_ids": [pic_id], "project_id": project_id},
    )
    assert assign_project_resp.status_code == 200

    global_character_resp = client.post(
        "/characters",
        json={"name": "Global Character", "project_id": None},
    )
    assert global_character_resp.status_code == 200
    global_character_id = (global_character_resp.json().get("character") or {}).get(
        "id"
    )
    assert global_character_id is not None

    def create_face(session, picture_id, target_character_id):
        face = Face(
            picture_id=picture_id,
            frame_index=0,
            face_index=0,
            character_id=target_character_id,
            bbox=[0, 0, 16, 16],
        )
        session.add(face)
        session.commit()
        return face.id

    created_face_id = server.vault.db.run_task(create_face, pic_id, global_character_id)
    assert created_face_id is not None

    global_set_resp = client.post(
        "/picture_sets",
        json={"name": "Global Set", "project_id": None},
    )
    assert global_set_resp.status_code == 200
    global_set_id = (global_set_resp.json().get("picture_set") or {}).get("id")
    assert global_set_id is not None

    add_member_resp = client.post(f"/picture_sets/{global_set_id}/members/{pic_id}")
    assert add_member_resp.status_code == 200

    project_unassigned_resp = client.get(
        "/pictures",
        params={"character_id": "UNASSIGNED", "project_id": str(project_id)},
    )
    assert project_unassigned_resp.status_code == 200
    project_unassigned_ids = {item.get("id") for item in project_unassigned_resp.json()}
    assert pic_id in project_unassigned_ids

    summary_resp = client.get(
        "/characters/UNASSIGNED/summary",
        params={"project_id": str(project_id)},
    )
    assert summary_resp.status_code == 200
    assert summary_resp.json().get("image_count") == 1


def test_project_scoped_picture_set_counts_only_include_project_pictures(
    server, client
):
    """Project-scoped set counts should include only members in that project."""
    imported_a = upload_pictures_and_wait(
        client,
        [("file", ("set-project-a.png", random_images[3], "image/png"))],
    )
    imported_b = upload_pictures_and_wait(
        client,
        [("file", ("set-project-b.png", random_images[4], "image/png"))],
    )
    pic_a = imported_a["results"][0]["picture_id"]
    pic_b = imported_b["results"][0]["picture_id"]

    project_a_resp = client.post("/projects", json={"name": "Set Count Project A"})
    project_b_resp = client.post("/projects", json={"name": "Set Count Project B"})
    assert project_a_resp.status_code == 200
    assert project_b_resp.status_code == 200
    project_a_id = project_a_resp.json()["id"]
    project_b_id = project_b_resp.json()["id"]

    assign_project_resp = client.patch(
        "/pictures/project",
        json={"picture_ids": [pic_a], "project_id": project_a_id},
    )
    assign_other_resp = client.patch(
        "/pictures/project",
        json={"picture_ids": [pic_b], "project_id": project_b_id},
    )
    assert assign_project_resp.status_code == 200
    assert assign_other_resp.status_code == 200

    set_resp = client.post(
        "/picture_sets",
        json={"name": "Project Scoped Set", "project_id": project_a_id},
    )
    assert set_resp.status_code == 200
    set_id = (set_resp.json().get("picture_set") or {}).get("id")
    assert set_id is not None

    def force_members(session, target_set_id: int, picture_ids: list[int]):
        for pid in picture_ids:
            exists = session.exec(
                select(PictureSetMember).where(
                    PictureSetMember.set_id == target_set_id,
                    PictureSetMember.picture_id == pid,
                )
            ).first()
            if exists:
                continue
            session.add(PictureSetMember(set_id=target_set_id, picture_id=pid))
        session.commit()

    server.vault.db.run_task(force_members, set_id, [pic_a, pic_b])

    all_sets_resp = client.get("/picture_sets")
    assert all_sets_resp.status_code == 200
    all_set = next(s for s in all_sets_resp.json() if s.get("id") == set_id)
    assert all_set.get("picture_count") == 2

    scoped_sets_resp = client.get(
        "/picture_sets",
        params={"project_id": str(project_a_id)},
    )
    assert scoped_sets_resp.status_code == 200
    scoped_set = next(s for s in scoped_sets_resp.json() if s.get("id") == set_id)
    assert scoped_set.get("picture_count") == 1

    scoped_set_view_resp = client.get(
        f"/picture_sets/{set_id}",
        params={"project_id": str(project_a_id)},
    )
    assert scoped_set_view_resp.status_code == 200
    scoped_ids = {
        p.get("id") for p in (scoped_set_view_resp.json().get("pictures") or [])
    }
    assert pic_a in scoped_ids
    assert pic_b not in scoped_ids


def test_pictures_endpoint_supports_set_intersection_filter(client):
    """/pictures should support set_ids + set_mode=intersection filters."""
    imported_a = upload_pictures_and_wait(
        client,
        [("file", ("set-intersection-a.png", random_images[8], "image/png"))],
    )
    imported_b = upload_pictures_and_wait(
        client,
        [("file", ("set-intersection-b.png", random_images[9], "image/png"))],
    )
    pic_a = imported_a["results"][0]["picture_id"]
    pic_b = imported_b["results"][0]["picture_id"]

    set_a_resp = client.post("/picture_sets", json={"name": "Set A"})
    set_b_resp = client.post("/picture_sets", json={"name": "Set B"})
    assert set_a_resp.status_code == 200
    assert set_b_resp.status_code == 200
    set_a_id = (set_a_resp.json().get("picture_set") or {}).get("id")
    set_b_id = (set_b_resp.json().get("picture_set") or {}).get("id")
    assert set_a_id is not None
    assert set_b_id is not None

    assert client.post(f"/picture_sets/{set_a_id}/members/{pic_a}").status_code == 200
    assert client.post(f"/picture_sets/{set_a_id}/members/{pic_b}").status_code == 200
    assert client.post(f"/picture_sets/{set_b_id}/members/{pic_b}").status_code == 200

    union_resp = client.get(
        "/pictures",
        params=[("set_ids", str(set_a_id)), ("set_ids", str(set_b_id))],
    )
    assert union_resp.status_code == 200
    union_ids = {item.get("id") for item in union_resp.json()}
    assert pic_a in union_ids
    assert pic_b in union_ids

    intersection_resp = client.get(
        "/pictures",
        params=[
            ("set_ids", str(set_a_id)),
            ("set_ids", str(set_b_id)),
            ("set_mode", "intersection"),
        ],
    )
    assert intersection_resp.status_code == 200
    intersection_ids = {item.get("id") for item in intersection_resp.json()}
    assert pic_b in intersection_ids
    assert pic_a not in intersection_ids


def test_add_picture_to_project_set_aligns_picture_project_membership(client):
    """Adding to a project set should not overwrite existing project memberships."""
    imported = upload_pictures_and_wait(
        client,
        [
            (
                "file",
                ("set-align-project.png", random_images[5], "image/png"),
            )
        ],
    )
    pic_id = imported["results"][0]["picture_id"]

    project_a_resp = client.post("/projects", json={"name": "Set Align Project A"})
    project_b_resp = client.post("/projects", json={"name": "Set Align Project B"})
    assert project_a_resp.status_code == 200
    assert project_b_resp.status_code == 200
    project_a_id = project_a_resp.json()["id"]
    project_b_id = project_b_resp.json()["id"]

    assign_other_resp = client.patch(
        "/pictures/project",
        json={"picture_ids": [pic_id], "project_id": project_b_id},
    )
    assert assign_other_resp.status_code == 200

    set_resp = client.post(
        "/picture_sets",
        json={"name": "Set Align Project", "project_id": project_a_id},
    )
    assert set_resp.status_code == 200
    set_id = (set_resp.json().get("picture_set") or {}).get("id")
    assert set_id is not None

    add_resp = client.post(f"/picture_sets/{set_id}/members/{pic_id}")
    assert add_resp.status_code == 200

    metadata_resp = client.get(f"/pictures/{pic_id}/metadata")
    assert metadata_resp.status_code == 200
    # Adding a picture to a project-scoped set aligns its primary
    # project to that set's project.
    assert metadata_resp.json().get("project_id") == project_a_id

    project_a_resp = client.get(
        "/pictures",
        params={"project_id": str(project_a_id)},
    )
    assert project_a_resp.status_code == 200
    project_a_ids = {p.get("id") for p in project_a_resp.json()}
    assert pic_id in project_a_ids

    # Existing membership to project B should remain alongside the
    # aligned primary project.
    project_b_resp = client.get(
        "/pictures",
        params={"project_id": str(project_b_id)},
    )
    assert project_b_resp.status_code == 200
    project_b_ids = {p.get("id") for p in project_b_resp.json()}
    assert pic_id in project_b_ids


def test_all_picture_query_respects_project_filter(client):
    """ALL picture queries should honor project_id filters."""
    first_import = upload_pictures_and_wait(
        client,
        [("file", ("all-project-a.png", random_images[6], "image/png"))],
    )
    second_import = upload_pictures_and_wait(
        client,
        [("file", ("all-project-b.png", random_images[7], "image/png"))],
    )

    pic_a = first_import["results"][0]["picture_id"]
    pic_b = second_import["results"][0]["picture_id"]

    project_resp = client.post(
        "/projects",
        json={"name": "All Scoped Query Project"},
    )
    assert project_resp.status_code == 200
    project_id = project_resp.json()["id"]

    set_resp = client.patch(
        "/pictures/project",
        json={"picture_ids": [pic_a], "project_id": project_id},
    )
    assert set_resp.status_code == 200

    scoped_resp = client.get(
        "/pictures",
        params={"project_id": str(project_id)},
    )
    assert scoped_resp.status_code == 200
    scoped_ids = {item.get("id") for item in scoped_resp.json()}
    assert pic_a in scoped_ids
    assert pic_b not in scoped_ids

    unassigned_project_resp = client.get(
        "/pictures",
        params={"project_id": "UNASSIGNED"},
    )
    assert unassigned_project_resp.status_code == 200
    unassigned_ids = {item.get("id") for item in unassigned_project_resp.json()}
    assert pic_b in unassigned_ids
    assert pic_a not in unassigned_ids


def test_unassigned_project_filter_with_id_returns_matching_picture(client):
    """Regression: `?id=<pic>&project_id=UNASSIGNED` must return the matching
    unassigned picture, not an empty list.

    The `id` filter arrives as a string query param while the UNASSIGNED branch
    builds an int id list from `select(Picture.id)`; intersecting the two
    without normalising types silently yielded an empty set (`{'5'} & {5}`), so
    the endpoint returned nothing instead of the picture."""
    unassigned_import = upload_pictures_and_wait(
        client,
        [("file", ("id-unassigned.png", random_images[14], "image/png"))],
    )
    assigned_import = upload_pictures_and_wait(
        client,
        [("file", ("id-assigned.png", random_images[15], "image/png"))],
    )

    pic_unassigned = unassigned_import["results"][0]["picture_id"]
    pic_assigned = assigned_import["results"][0]["picture_id"]

    project_resp = client.post(
        "/projects",
        json={"name": "Id Unassigned Filter Project"},
    )
    assert project_resp.status_code == 200
    project_id = project_resp.json()["id"]

    set_resp = client.patch(
        "/pictures/project",
        json={"picture_ids": [pic_assigned], "project_id": project_id},
    )
    assert set_resp.status_code == 200

    # The core regression: filtering by the unassigned picture's own id
    # while scoping to UNASSIGNED must return it, not an empty list.
    resp = client.get(
        "/pictures",
        params={"id": str(pic_unassigned), "project_id": "UNASSIGNED"},
    )
    assert resp.status_code == 200
    returned_ids = {item.get("id") for item in resp.json()}
    assert pic_unassigned in returned_ids

    # An assigned picture's id under UNASSIGNED scope stays excluded.
    resp_assigned = client.get(
        "/pictures",
        params={"id": str(pic_assigned), "project_id": "UNASSIGNED"},
    )
    assert resp_assigned.status_code == 200
    assert pic_assigned not in {item.get("id") for item in resp_assigned.json()}


def test_shared_only_with_nothing_shared_empties_the_unassigned_view(client):
    """With no picture shared, "Shared only" leaves the "No character" view empty.

    The filter narrows the view to the shared ids, and an owner who shares
    nothing narrows it to none: an empty scope, not an absent one.
    """
    picture = upload_pictures_and_wait(
        client, [("file", ("unshared.png", random_images[0], "image/png"))]
    )["results"][0]["picture_id"]
    view = {"character_id": "UNASSIGNED"}
    shared = {**view, "shared_only": "true"}
    assert client.get("/pictures", params={"shared_only": "true"}).json() == []
    assert picture in {p["id"] for p in client.get("/pictures", params=view).json()}

    assert client.get("/pictures", params=shared).json() == []
    assert client.get("/pictures/count", params=shared).json() == {"count": 0}


def test_stack_query_respects_project_filter(server, client):
    """Stack endpoint should honor project_id filters when building candidates."""
    imports = [
        upload_pictures_and_wait(
            client,
            [("file", ("stack-proj-a1.png", random_images[8], "image/png"))],
        ),
        upload_pictures_and_wait(
            client,
            [("file", ("stack-proj-a2.png", random_images[9], "image/png"))],
        ),
        upload_pictures_and_wait(
            client,
            [("file", ("stack-proj-b1.png", random_images[10], "image/png"))],
        ),
        upload_pictures_and_wait(
            client,
            [("file", ("stack-proj-b2.png", random_images[11], "image/png"))],
        ),
    ]

    pic_a1 = imports[0]["results"][0]["picture_id"]
    pic_a2 = imports[1]["results"][0]["picture_id"]
    pic_b1 = imports[2]["results"][0]["picture_id"]
    pic_b2 = imports[3]["results"][0]["picture_id"]

    project_a_resp = client.post(
        "/projects",
        json={"name": "Stacks Project A"},
    )
    project_b_resp = client.post(
        "/projects",
        json={"name": "Stacks Project B"},
    )
    assert project_a_resp.status_code == 200
    assert project_b_resp.status_code == 200
    project_a_id = project_a_resp.json()["id"]
    project_b_id = project_b_resp.json()["id"]

    set_a_resp = client.patch(
        "/pictures/project",
        json={"picture_ids": [pic_a1, pic_a2], "project_id": project_a_id},
    )
    set_b_resp = client.patch(
        "/pictures/project",
        json={"picture_ids": [pic_b1, pic_b2], "project_id": project_b_id},
    )
    assert set_a_resp.status_code == 200
    assert set_b_resp.status_code == 200

    def seed_likeness(session):
        a1, a2 = sorted([pic_a1, pic_a2])
        b1, b2 = sorted([pic_b1, pic_b2])
        session.add(
            PictureLikeness(
                picture_id_a=a1,
                picture_id_b=a2,
                likeness=0.99,
                metric="test",
            )
        )
        session.add(
            PictureLikeness(
                picture_id_a=b1,
                picture_id_b=b2,
                likeness=0.99,
                metric="test",
            )
        )
        session.commit()

    # The background likeness pipeline both wipes pairs
    # (reset_likeness_for_pictures) and writes its own real ones, so seed
    # only once it is quiescent and on a wiped slate.
    seed_likeness_stable(server, seed_likeness)

    stacks_a_resp = client.get(
        "/pictures/likeness-groups",
        params={"threshold": 0.9, "project_id": str(project_a_id)},
    )
    assert stacks_a_resp.status_code == 200
    stacks_a_ids = {item.get("id") for item in stacks_a_resp.json()}
    assert pic_a1 in stacks_a_ids
    assert pic_a2 in stacks_a_ids
    assert pic_b1 not in stacks_a_ids
    assert pic_b2 not in stacks_a_ids

    stacks_b_resp = client.get(
        "/pictures/likeness-groups",
        params={"threshold": 0.9, "project_id": str(project_b_id)},
    )
    assert stacks_b_resp.status_code == 200
    stacks_b_ids = {item.get("id") for item in stacks_b_resp.json()}
    assert pic_b1 in stacks_b_ids
    assert pic_b2 in stacks_b_ids
    assert pic_a1 not in stacks_b_ids
    assert pic_a2 not in stacks_b_ids


def test_smart_score_query_respects_project_filter(client):
    """SMART_SCORE queries should honor project_id filters when selecting candidates."""
    first_import = upload_pictures_and_wait(
        client,
        [("file", ("smart-project-a.png", random_images[12], "image/png"))],
    )
    second_import = upload_pictures_and_wait(
        client,
        [("file", ("smart-project-b.png", random_images[13], "image/png"))],
    )

    pic_a = first_import["results"][0]["picture_id"]
    pic_b = second_import["results"][0]["picture_id"]

    project_resp = client.post(
        "/projects",
        json={"name": "Smart Score Scoped Project"},
    )
    assert project_resp.status_code == 200
    project_id = project_resp.json()["id"]

    set_resp = client.patch(
        "/pictures/project",
        json={"picture_ids": [pic_a], "project_id": project_id},
    )
    assert set_resp.status_code == 200

    scoped_resp = client.get(
        "/pictures",
        params={"sort": "SMART_SCORE", "project_id": str(project_id)},
    )
    assert scoped_resp.status_code == 200
    scoped_ids = {item.get("id") for item in scoped_resp.json()}
    assert pic_a in scoped_ids
    assert pic_b not in scoped_ids

    unassigned_resp = client.get(
        "/pictures",
        params={"sort": "SMART_SCORE", "project_id": "UNASSIGNED"},
    )
    assert unassigned_resp.status_code == 200
    unassigned_ids = {item.get("id") for item in unassigned_resp.json()}
    assert pic_b in unassigned_ids
    assert pic_a not in unassigned_ids


def test_character_likeness_query_respects_project_filter(client, monkeypatch):
    """CHARACTER_LIKENESS queries should honor project_id candidate scoping."""
    # Create reference character required by CHARACTER_LIKENESS sort.
    char_resp = client.post("/characters", json={"name": "Ref Character"})
    assert char_resp.status_code == 200
    reference_character_id = char_resp.json()["character"]["id"]

    first_import = upload_pictures_and_wait(
        client,
        [("file", ("likeness-project-a.png", random_images[14], "image/png"))],
    )
    second_import = upload_pictures_and_wait(
        client,
        [("file", ("likeness-project-b.png", random_images[15], "image/png"))],
    )

    pic_a = first_import["results"][0]["picture_id"]
    pic_b = second_import["results"][0]["picture_id"]

    project_resp = client.post(
        "/projects",
        json={"name": "Likeness Scoped Project"},
    )
    assert project_resp.status_code == 200
    project_id = project_resp.json()["id"]

    set_resp = client.patch(
        "/pictures/project",
        json={"picture_ids": [pic_a], "project_id": project_id},
    )
    assert set_resp.status_code == 200

    def fake_find_pictures_by_character_likeness_sql(
        _server,
        _character_id,
        _reference_character_id,
        _offset,
        _limit,
        _descending,
        candidate_ids=None,
        deleted_only=False,
        stack_leaders_only=False,
        use_cache=False,
    ):
        ids = sorted(set(candidate_ids or []))
        return [
            {
                "id": pid,
                "score": 0.0,
                "character_likeness": 0.0,
            }
            for pid in ids
        ]

    monkeypatch.setattr(
        pictures_routes._listing,
        "find_pictures_by_character_likeness_sql",
        fake_find_pictures_by_character_likeness_sql,
    )

    scoped_resp = client.get(
        "/pictures",
        params={
            "sort": "CHARACTER_LIKENESS",
            "reference_character_id": str(reference_character_id),
            "project_id": str(project_id),
        },
    )
    assert scoped_resp.status_code == 200
    scoped_ids = {item.get("id") for item in scoped_resp.json()}
    assert pic_a in scoped_ids
    assert pic_b not in scoped_ids

    unassigned_resp = client.get(
        "/pictures",
        params={
            "sort": "CHARACTER_LIKENESS",
            "reference_character_id": str(reference_character_id),
            "project_id": "UNASSIGNED",
        },
    )
    assert unassigned_resp.status_code == 200
    unassigned_ids = {item.get("id") for item in unassigned_resp.json()}
    assert pic_b in unassigned_ids
    assert pic_a not in unassigned_ids


def test_the_likeness_sort_narrows_a_person_to_the_id_scope(server, client):
    """Under the likeness sort, "Shared only" lists and counts only the shared
    picture of a person, and ``id`` only the named one, as under every other
    sort."""
    shared, other = (
        result["picture_id"]
        for result in upload_pictures_and_wait(
            client,
            [
                ("file", ("likeness-shared.png", random_images[14], "image/png")),
                ("file", ("likeness-other.png", random_images[15], "image/png")),
            ],
        )["results"]
    )
    person = client.post("/characters", json={"name": "Likeness Scope"}).json()[
        "character"
    ]["id"]

    def create_faces(session):
        for picture in (shared, other):
            session.add(
                Face(
                    picture_id=picture,
                    frame_index=0,
                    face_index=0,
                    character_id=person,
                    bbox=[0, 0, 16, 16],
                    features=np.ones(8, np.float32).tobytes(),
                    # The current pack: any other makes the model-refresh sweep
                    # re-detect this picture and delete the face as undetected.
                    model_pack=DEFAULT_MODEL_PACK,
                )
            )
        session.commit()

    server.vault.db.run_task(create_faces)
    minted = client.post(
        "/users/me/token",
        json={
            "description": "likeness scope",
            "scope": "READ",
            "resource_type": "picture",
            "resource_id": shared,
        },
    )
    assert minted.status_code == 200, minted.text
    view = {
        "sort": "CHARACTER_LIKENESS",
        "character_id": person,
        "reference_character_id": person,
    }
    try:
        listed = client.get("/pictures", params=view)
        assert sorted(p["id"] for p in listed.json()) == sorted([shared, other])

        shared_only = {**view, "shared_only": "true"}
        assert [
            p["id"] for p in client.get("/pictures", params=shared_only).json()
        ] == [shared]
        assert client.get("/pictures/count", params=shared_only).json() == {"count": 1}
        named = client.get("/pictures", params={**view, "id": other})
        assert [p["id"] for p in named.json()] == [other]
    finally:
        # The module's server keeps tokens between tests, and a later test's
        # picture can reuse this picture's id.
        revoked = client.delete(f"/users/me/token/{minted.json()['token_id']}")
        assert revoked.status_code == 200, revoked.text


def test_the_likeness_sort_lists_a_projects_no_character_view_like_the_default_sort(
    server, client
):
    """A project's No character view counts only the people in that project, so
    a stack whose pictures each show an unnamed face and someone from outside
    it is listed and counted under the likeness sort as under the default sort."""
    stack = [
        result["picture_id"]
        for result in upload_pictures_and_wait(
            client,
            [
                ("file", ("likeness-project-a.png", random_images[12], "image/png")),
                ("file", ("likeness-project-b.png", random_images[13], "image/png")),
            ],
        )["results"]
    ]
    project = client.post("/projects", json={"name": "Likeness Project"}).json()["id"]
    moved = client.patch(
        "/pictures/project", json={"picture_ids": stack, "project_id": project}
    )
    assert moved.status_code == 200, moved.text
    stacked = client.post("/stacks", json={"picture_ids": stack})
    assert stacked.status_code == 200, stacked.text
    outsider = client.post("/characters", json={"name": "Outside Project"}).json()[
        "character"
    ]["id"]

    def create_faces(session):
        for picture in stack:
            for face_index, character_id in enumerate((outsider, None)):
                session.add(
                    Face(
                        picture_id=picture,
                        frame_index=0,
                        face_index=face_index,
                        character_id=character_id,
                        bbox=[0, 0, 16, 16],
                        features=np.ones(8, np.float32).tobytes(),
                        model_pack=DEFAULT_MODEL_PACK,
                    )
                )
        session.commit()

    server.vault.db.run_task(create_faces)
    view = {
        "character_id": "UNASSIGNED",
        "unassigned_by": "character",
        "project_id": project,
        "fields": "grid",
        "stack_leaders_only": "true",
    }
    likeness = {**view, "sort": "CHARACTER_LIKENESS"}
    ranked = {**likeness, "reference_character_id": outsider}

    def listed(params):
        return [p["id"] for p in client.get("/pictures", params=params).json()]

    def counted(params):
        return client.get("/pictures/count", params=params).json()["count"]

    default = listed(view)
    assert len(default) == 1 and default[0] in stack and counted(view) == 1
    assert {
        "listed": listed(ranked),
        "counted": counted(ranked),
        "counted without a reference": counted(likeness),
    } == {"listed": default, "counted": 1, "counted without a reference": 1}


def _tag_sources(server, picture_id):
    rows = server.vault.db.run_task(
        lambda s: s.exec(select(Tag).where(Tag.picture_id == picture_id)).all()
    )
    return {row.tag: row.source for row in rows}


@pytest.fixture
def caption_tags_on(server):
    """The library's caption tags switch, on for one test. A ``.txt`` beside
    an imported picture is read only while it is on. Set through the service,
    so no root rescan is queued.

    The suffix is named and cleared again. The planner's own root scan stores
    ``_tags.txt`` over an unset one while the switch is on, and every later
    test on this server would then have its ``.txt`` ignored."""
    set_caption_sync(server.vault.db, sync_tags=True, tags_suffix=".txt")
    try:
        yield
    finally:
        set_caption_sync(
            server.vault.db,
            sync_tags=False,
            tags_suffix=None,
            description_suffix=None,
        )


def test_import_sidecar_txt_tags_for_matching_image(server, client, caption_tags_on):
    """Import should apply matching sidecar .txt tags and ignore orphan .txt files."""
    image_name = "sidecar_sample.png"
    files = [
        ("file", (image_name, random_images[0], "image/png")),
        (
            "file",
            (
                "sidecar_sample.txt",
                b"1girl, blue_eyes, smiling",
                "text/plain",
            ),
        ),
        (
            "file",
            (
                "orphan_only.txt",
                b"1girl, blue_eyes, smiling",
                "text/plain",
            ),
        ),
    ]

    import_status = upload_pictures_and_wait(client, files)
    assert import_status["status"] == "completed"
    assert import_status["results"][0]["status"] == "success"
    picture_id = import_status["results"][0]["picture_id"]

    metadata_resp = client.get(f"/pictures/{picture_id}/metadata")
    assert metadata_resp.status_code == 200
    tags = {
        (entry.get("tag") or "").strip().lower()
        for entry in (metadata_resp.json().get("tags") or [])
        if isinstance(entry, dict)
    }
    assert "1girl" in tags
    assert "blue eyes" in tags
    assert "smiling" in tags
    # #3910: a caption file's tag is a person's, so Reset tags keeps it.
    assert _tag_sources(server, picture_id)["blue eyes"] == "human"


def test_import_zip_sidecar_txt_tags_for_matching_image(client, caption_tags_on):
    """Zip import should apply matching sidecar .txt tags and ignore orphan .txt files."""
    zip_buffer = BytesIO()
    with zipfile.ZipFile(zip_buffer, "w") as zip_file:
        zip_file.writestr("dataset/zip_sidecar.png", random_images[1])
        zip_file.writestr(
            "dataset/zip_sidecar.txt",
            "1girl, blue_eyes, smiling",
        )
        zip_file.writestr(
            "dataset/orphan_sidecar.txt",
            "1girl, blue_eyes, smiling",
        )

    files = [
        (
            "file",
            (
                "dataset.zip",
                zip_buffer.getvalue(),
                "application/zip",
            ),
        )
    ]

    import_status = upload_pictures_and_wait(client, files)
    assert import_status["status"] == "completed"
    assert import_status["results"][0]["status"] == "success"
    picture_id = import_status["results"][0]["picture_id"]

    metadata_resp = client.get(f"/pictures/{picture_id}/metadata")
    assert metadata_resp.status_code == 200
    tags = {
        (entry.get("tag") or "").strip().lower()
        for entry in (metadata_resp.json().get("tags") or [])
        if isinstance(entry, dict)
    }
    assert "1girl" in tags
    assert "blue eyes" in tags
    assert "smiling" in tags


def test_duplicate_import_with_sidecar_replaces_existing_tags(
    server, client, caption_tags_on
):
    """Duplicate import with sidecar captions should replace existing tags atomically."""
    # First import creates a picture.
    first_files = [("file", ("replace_tags.png", random_images[2], "image/png"))]
    first_import = upload_pictures_and_wait(client, first_files)
    assert first_import["status"] == "completed"
    assert first_import["results"][0]["status"] == "success"
    picture_id = first_import["results"][0]["picture_id"]

    # Seed a pre-existing manual tag that should be removed on duplicate+sidecar import.
    add_resp = client.post(
        f"/pictures/{picture_id}/tags",
        json={"tag": "legacy tag"},
    )
    assert add_resp.status_code == 200
    server.vault.db.run_task(
        lambda s: (
            s.add(Tag(picture_id=picture_id, tag="smiling", source="model")),
            s.commit(),
        )
    )
    # A tag task that read the picture before the sidecar replaced its tags.
    stale = TagTask(
        database=server.vault.db,
        tagging_workflow=None,
        pictures=[SimpleNamespace(id=picture_id)],
    )

    dup_files = [
        ("file", ("replace_tags.png", random_images[2], "image/png")),
        (
            "file",
            (
                "replace_tags.txt",
                b"1girl, blue_eyes, smiling",
                "text/plain",
            ),
        ),
    ]
    dup_import = upload_pictures_and_wait(client, dup_files)
    assert dup_import["status"] == "completed"
    assert dup_import["results"][0]["status"] == "duplicate"
    assert dup_import["results"][0]["picture_id"] == picture_id

    metadata_resp = client.get(f"/pictures/{picture_id}/metadata")
    assert metadata_resp.status_code == 200
    tags = {
        (entry.get("tag") or "").strip().lower()
        for entry in (metadata_resp.json().get("tags") or [])
        if isinstance(entry, dict)
    }
    assert "legacy tag" not in tags
    assert "1girl" in tags
    assert "blue eyes" in tags
    assert "smiling" in tags
    # #3910: the file's tags are a person's, except one the tagger already wrote.
    assert _tag_sources(server, picture_id) == {
        "1girl": "human",
        "blue eyes": "human",
        "smiling": "model",
    }
    # #1361: the replacement is a reset, so the older task's write is dropped.
    assert (
        server.vault.db.run_task(
            stale._add_tags_unless_reset,
            [{"pic_id": picture_id, "tags": ["stale-model-tag"]}],
        )
        == []
    )


def test_characters_summary(server, client):
    """Test /characters/summary endpoint returns 200 and valid structure."""
    src_dir = os.path.join(os.path.dirname(__file__), "../pictures")
    image_files = [
        f
        for f in os.listdir(src_dir)
        if f.lower().endswith((".png", ".jpg", ".jpeg", ".webp"))
    ]

    server.vault.import_default_data()

    # Get Esmeralda Vault character ID
    resp = client.get("/characters")
    assert resp.status_code == 200
    chars = resp.json()
    esmeralda_id = None
    for c in chars:
        if c.get("name") == "Esmeralda Vault":
            esmeralda_id = c["id"]
            break
    assert esmeralda_id is not None, "Esmeralda Vault character not found"

    # Upload all images as new pictures
    picture_ids = []
    for fname in image_files:
        with open(os.path.join(src_dir, fname), "rb") as f:
            files = [("file", (fname, f.read(), "image/png"))]
            import_status = upload_pictures_and_wait(client, files)
        assert import_status["status"] == "completed"
        assert import_status["results"][0]["status"] == "success"
        picture_ids.append(import_status["results"][0]["picture_id"])

    # Wait for facial features to be processed and associate Esmeralda Vault with largest face in each picture
    for pid in picture_ids:
        faces_data = wait_for_faces(client, pid, timeout_s=60)
        if not faces_data:
            continue

        def face_area(face):
            bbox = face.get("bbox")
            if bbox and len(bbox) == 4:
                return (bbox[2] - bbox[0]) * (bbox[3] - bbox[1])
            return 0

        largest_face = max(faces_data, key=face_area)
        face_id = largest_face.get("id")
        assert face_id is not None
        assoc_resp = client.post(
            f"/characters/{esmeralda_id}/faces",
            json={"face_ids": [face_id]},
        )
        assert assoc_resp.status_code == 200, (
            f"Failed to associate face {face_id} with Esmeralda Vault: {assoc_resp.text}"
        )
        assoc_data = assoc_resp.json()
        assert assoc_data["status"] == "success"

        # Query the character-face association to verify
        check_assoc_resp = client.get(f"/characters/{esmeralda_id}/faces")
        assert check_assoc_resp.status_code == 200, (
            f"Failed to fetch faces for character {esmeralda_id} after association"
        )
        faces_data = check_assoc_resp.json().get("faces", [])
        face_ids = [f.get("id") for f in faces_data]
        assert face_id in face_ids, (
            f"Face ID {face_id} not found in Esmeralda Vault character association: {face_ids}"
        )
        logging.debug(
            f"Verified Esmeralda Vault character association for face {face_id}"
        )

    # Call /characters/summary and check count
    summary_resp = client.get(f"/characters/{str(esmeralda_id)}/summary")
    assert summary_resp.status_code == 200
    summary = summary_resp.json()
    # Accept dict or list, but check count
    if isinstance(summary, dict):
        count = summary.get("image_count")
    elif isinstance(summary, list):
        count = len(summary)
    else:
        count = None
    assert count is not None and count >= len(picture_ids), (
        f"Expected at least {len(picture_ids)} pictures for Esmeralda Vault, got {count}"
    )


def test_pictures_likeness_groups_supports_set_intersection_filter(server, client):
    """/pictures/likeness-groups should support repeated set_ids with intersection mode."""
    imported_a = upload_pictures_and_wait(
        client,
        [
            (
                "file",
                (
                    "set-intersection-a.png",
                    random_images[10],
                    "image/png",
                ),
            )
        ],
    )
    imported_b = upload_pictures_and_wait(
        client,
        [
            (
                "file",
                (
                    "set-intersection-b.png",
                    random_images[11],
                    "image/png",
                ),
            )
        ],
    )
    imported_c = upload_pictures_and_wait(
        client,
        [
            (
                "file",
                (
                    "set-intersection-c.png",
                    random_images[12],
                    "image/png",
                ),
            )
        ],
    )

    pic_a = imported_a["results"][0]["picture_id"]
    pic_b = imported_b["results"][0]["picture_id"]
    pic_c = imported_c["results"][0]["picture_id"]

    set_a_resp = client.post("/picture_sets", json={"name": "Set A"})
    set_b_resp = client.post("/picture_sets", json={"name": "Set B"})
    assert set_a_resp.status_code == 200
    assert set_b_resp.status_code == 200
    set_a_id = (set_a_resp.json().get("picture_set") or {}).get("id")
    set_b_id = (set_b_resp.json().get("picture_set") or {}).get("id")
    assert set_a_id is not None
    assert set_b_id is not None

    # /pictures/likeness-groups groups are built from likeness edges, so seed a chain.
    def seed_likeness_edges(session):
        ab_a, ab_b = sorted((pic_a, pic_b))
        bc_a, bc_b = sorted((pic_b, pic_c))
        session.add(
            PictureLikeness(
                picture_id_a=ab_a,
                picture_id_b=ab_b,
                likeness=0.95,
                metric="clip",
            )
        )
        session.add(
            PictureLikeness(
                picture_id_a=bc_a,
                picture_id_b=bc_b,
                likeness=0.95,
                metric="clip",
            )
        )
        session.commit()

    # The background likeness pipeline both wipes pairs
    # (reset_likeness_for_pictures) and writes its own real ones, so seed
    # only once it is quiescent and on a wiped slate.
    seed_likeness_stable(server, seed_likeness_edges)

    assert client.post(f"/picture_sets/{set_a_id}/members/{pic_b}").status_code == 200
    assert client.post(f"/picture_sets/{set_a_id}/members/{pic_c}").status_code == 200
    assert client.post(f"/picture_sets/{set_b_id}/members/{pic_b}").status_code == 200
    assert client.post(f"/picture_sets/{set_b_id}/members/{pic_c}").status_code == 200

    union_resp = client.get(
        "/pictures/likeness-groups",
        params=[("set_ids", str(set_a_id)), ("set_ids", str(set_b_id))],
    )
    assert union_resp.status_code == 200
    union_ids = {item.get("id") for item in union_resp.json()}
    assert pic_b in union_ids
    assert pic_c in union_ids

    intersection_resp = client.get(
        "/pictures/likeness-groups",
        params=[
            ("set_ids", str(set_a_id)),
            ("set_ids", str(set_b_id)),
            ("set_mode", "intersection"),
            ("min_group_size", 1),
        ],
    )
    assert intersection_resp.status_code == 200
    intersection_ids = {item.get("id") for item in intersection_resp.json()}
    assert pic_b in intersection_ids
    assert pic_c in intersection_ids
    assert pic_a not in intersection_ids


def test_an_unknown_api_path_answers_404_and_a_page_path_the_page(
    server, client, tmp_path, monkeypatch
):
    """The SPA fallback serves the page for page paths only, never for /api/v1."""
    (tmp_path / "index.html").write_text("<html>example-spa-page</html>")
    monkeypatch.setattr(server, "_get_frontend_dist_dir", lambda: str(tmp_path))

    resp = client.get("/api/v1/no-such-route")
    assert resp.status_code == 404
    assert resp.json() == {"detail": "Not Found"}

    # request(), not get(): the suite's get() prefixes bare paths with /api/v1.
    resp = client.request("GET", "/some/page")
    assert resp.status_code == 200
    assert "example-spa-page" in resp.text


def test_the_page_route_serves_only_files_inside_the_build(
    server, client, tmp_path, monkeypatch
):
    """A sibling folder sharing the build's name prefix, or a link inside the
    build leading out, gets the page; a file in the build is served."""
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html>example-spa-page</html>")
    (dist / "example-asset.txt").write_text("example-asset")
    outside = tmp_path / "dist-sibling"
    outside.mkdir()
    (outside / "example-secret.txt").write_text("example-secret")
    (dist / "example-link").symlink_to(outside, target_is_directory=True)
    monkeypatch.setattr(server, "_get_frontend_dist_dir", lambda: str(dist))

    def served(path):
        return client.request("GET", path).text

    assert served("/%2e%2e/dist-sibling/example-secret.txt") == (
        "<html>example-spa-page</html>"
    )
    assert served("/example-link/example-secret.txt") == (
        "<html>example-spa-page</html>"
    )
    assert served("/%00") == "<html>example-spa-page</html>"
    assert served("/example-asset.txt%00") == "<html>example-spa-page</html>"
    assert served("/example-asset.txt") == "example-asset"
    linked_build = tmp_path / "linked-dist"
    linked_build.symlink_to(dist, target_is_directory=True)
    monkeypatch.setattr(server, "_get_frontend_dist_dir", lambda: str(linked_build))
    assert served("/example-asset.txt") == "example-asset"


@pytest.mark.parametrize(
    "name",
    [
        "COM1.js",
        "nul",
        "Con .txt",
        "aux.min.css",
        "LPT\u00b9",
        "CONIN$",
        "nul:",
        "con:",
        "COM1:x",
        "C:NUL",
        " nul",
    ],
)
def test_the_page_route_never_resolves_a_windows_device_name(
    server, client, tmp_path, monkeypatch, name
):
    """On Windows a device name in any component opens the device, so such a
    path is never resolved: it gets the page. Off Windows files named that way
    can exist, so serving one would show the check is gone; on Windows the
    name is the device itself, so no such file is made."""
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<html>example-spa-page</html>")
    (dist / "example-asset.txt").write_text("example-asset")
    if os.name != "nt":
        (dist / name).write_text("example-device")
        (dist / "assets" / name).write_text("example-device")
    monkeypatch.setattr(server, "_get_frontend_dist_dir", lambda: str(dist))

    assert client.request("GET", f"/{name}").text == "<html>example-spa-page</html>"
    # With a built frontend installed, /assets is the static mount, which
    # answers 404 instead of the page; either way the file is never served.
    response = client.request("GET", f"/assets/{name}")
    assert response.status_code in (200, 404), response.text
    assert response.text != "example-device"
    assert client.request("GET", "/example-asset.txt").text == "example-asset"


@pytest.mark.parametrize("name", ["COM1.js", "nul", " nul", "nul:", "C:NUL"])
def test_the_assets_mount_never_resolves_a_windows_device_name(tmp_path, name):
    """The ``/assets`` mount resolves and stats its path like the page route
    did, so it refuses a device name the same way and still finds an asset."""
    (tmp_path / "example-asset.js").write_text("example-asset")
    if os.name != "nt":
        (tmp_path / name).write_text("example-device")
    assets = BuildAssets(directory=str(tmp_path))

    assert assets.lookup_path(name) == ("", None)
    assert assets.lookup_path("example-asset.js")[1] is not None


def test_post_logo_identical_upload(server, client):
    server.vault.import_default_data()

    logo_path = os.path.join(os.path.dirname(__file__), "../Logo.png")
    with open(logo_path, "rb") as f:
        img_bytes = f.read()
        files = [("file", ("identical_logo.png", img_bytes, "image/png"))]
    import_status = upload_pictures_and_wait(client, files)
    assert import_status["status"] == "completed"
    assert import_status["results"][0]["status"] == "duplicate"


def test_post_logo_altered_pixel_upload(client):
    logo_path = os.path.join(os.path.dirname(__file__), "../Logo.png")
    img = Image.open(logo_path).convert("RGBA")
    arr = np.array(img)
    arr[0, 0] = [255, 0, 0, 255]  # Red pixel
    altered_img = Image.fromarray(arr)
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
        altered_img.save(tmp.name)
        tmp_path = tmp.name
    img_bytes = None
    with open(tmp_path, "rb") as f:
        img_bytes = f.read()
    files = [("file", ("altered_logo.png", img_bytes, "image/png"))]
    import_status = upload_pictures_and_wait(client, files)
    assert import_status["status"] == "completed"
    assert import_status["results"][0]["status"] == "success"
    assert import_status["results"][0]["picture_id"]
    os.remove(tmp_path)


def test_benchmark_add_images_by_binary_upload(client):
    start = time.time()
    ids = []
    files = []
    for i, img_bytes in enumerate(random_images):
        file = ("file", (f"image_{i:04d}.png", img_bytes, "image/png"))
        files.append(file)

    import_status = upload_pictures_and_wait(client, files, timeout_s=60)
    end = time.time()

    assert import_status["status"] == "completed"
    assert len(import_status["results"]) == TEST_SIZE
    for result in import_status["results"]:
        assert result["status"] == "success"
        ids.append(result["picture_id"])

    print(
        f"Upload Benchmark: Added {TEST_SIZE} images in {end - start:.2f} seconds or {total_bytes / (end - start) / 1024 / 1024:.2f} MB/s"
    )

    # Read back and check a few images
    random_indices = random.sample(range(TEST_SIZE), 3)
    for check_idx in random_indices:
        pic_id = ids[check_idx]
        img_resp = client.get(f"/pictures/{pic_id}.png")
        assert img_resp.status_code == 200
        assert img_resp.content[:1024] == random_images[check_idx][:1024]


def test_semantic_search(server, client, request):
    """Test: Add all images from pictures folder, wait for tagging, perform semantic search, print results, assert count."""
    src_dir = os.path.join(os.path.dirname(__file__), "../pictures")
    image_files = [
        f
        for f in os.listdir(src_dir)
        if f.lower().endswith((".png", ".jpg", ".jpeg", ".webp"))
    ]

    server.vault.import_default_data()

    # Get Esmeralda's character ID
    resp = client.get("/characters")
    assert resp.status_code == 200
    chars = resp.json()
    esmeralda_id = None
    barbara_id = None
    barry_id = None
    cassandra_id = None
    for c in chars:
        if c.get("name") == "Esmeralda Vault":
            esmeralda_id = c["id"]
        elif c.get("name") == "Barbara Vault":
            barbara_id = c["id"]
        elif c.get("name") == "Barry Vault":
            barry_id = c["id"]
        elif c.get("name") == "Cassandra Vault":
            cassandra_id = c["id"]

    assert esmeralda_id is not None, "Esmeralda Vault character not found"
    assert barbara_id is not None, "Barbara Vault character not found"
    assert barry_id is not None, "Barry Vault character not found"
    assert cassandra_id is not None, "Cassandra Vault character not found"

    # Upload all images as new pictures
    picture_ids = []
    embeddings_futures = []
    for fname in image_files:
        with open(os.path.join(src_dir, fname), "rb") as f:
            files = [("file", (fname, f.read(), "image/png"))]
            import_status = upload_pictures_and_wait(client, files)
        assert import_status["status"] == "completed"
        assert import_status["results"][0]["status"] == "success"
        picture_ids.append(import_status["results"][0]["picture_id"])
        embeddings_futures.append(
            server.vault.get_worker_future(
                TaskType.TEXT_EMBEDDING,
                Picture,
                picture_ids[-1],
                "text_embedding",
            )
        )

    tag_futures = [
        server.vault.get_worker_future(
            TaskType.TAGGER,
            Picture,
            pic_id,
            "tags",
        )
        for pic_id in picture_ids
    ]
    description_futures = [
        server.vault.get_worker_future(
            TaskType.DESCRIPTION,
            Picture,
            pic_id,
            "description",
        )
        for pic_id in picture_ids
    ]

    def wait_for_imported_at(timeout_s=60, poll_interval=0.5):
        start = time.time()
        pending = set(picture_ids)
        while pending and (time.time() - start) < timeout_s:
            completed = set()
            for pid in pending:
                meta_resp = client.get(f"/pictures/{pid}/metadata")
                if meta_resp.status_code != 200:
                    continue
                meta = meta_resp.json()
                if meta.get("imported_at"):
                    completed.add(pid)
            pending -= completed
            if pending:
                time.sleep(poll_interval)
        assert not pending, (
            f"Timed out waiting for imported_at for picture ids: {sorted(pending)}"
        )

    wait_for_imported_at()

    # Wait for facial features to be processed and associate Esmeralda Vault with largest face in each picture
    picture_ids_with_chars: set[int] = set()
    for pid in picture_ids:
        # Fetch faces for this picture - poll because face extraction is async
        faces_data = wait_for_faces(client, pid, timeout_s=60)
        logging.debug(f"Received face data for picture ID {pid}: {faces_data}")
        logging.debug(f"Picture ID {pid} has {len(faces_data)} faces detected")
        if not faces_data:
            continue  # No faces detected

        # Order faces left to right
        faces_ordered = sorted(faces_data, key=lambda f: f.get("bbox", [0, 0, 0, 0])[0])
        if len(faces_ordered) == 1:
            face_id = faces_ordered[0].get("id")
            assert face_id is not None, (
                f"No face id found for largest face in picture {pid}"
            )
            # Associate Esmeralda Vault with this face
            assoc_resp = client.post(
                f"/characters/{esmeralda_id}/faces",
                json={"face_ids": [face_id]},
            )
            assert assoc_resp.status_code == 200, (
                f"Failed to associate face {face_id} with Esmeralda Vault: {assoc_resp.text}"
            )
            assoc_data = assoc_resp.json()
            assert assoc_data["status"] == "success"
            logging.debug(
                f"Associated face ID {face_id} in picture {pid} with Esmeralda Vault character ID {esmeralda_id}"
            )

            # Query the character-face association to verify
            check_assoc_resp = client.get(f"/characters/{esmeralda_id}/faces")
            assert check_assoc_resp.status_code == 200, (
                f"Failed to fetch faces for character {esmeralda_id} after association due to {check_assoc_resp.text}"
            )
            faces_data = check_assoc_resp.json().get("faces", [])
            assert len(faces_data) > 0, (
                f"No faces found for character {esmeralda_id} after association"
            )
            face_ids = [f.get("id") for f in faces_data]
            assert face_id in face_ids, (
                f"Face ID {face_id} not found in Esmeralda Vault character association: {face_ids} and {faces_data}"
            )
            logging.debug(
                f"Verified Esmeralda Vault character association for face {face_id}"
            )
            picture_ids_with_chars.add(pid)
        elif len(faces_ordered) >= 3:
            # Associate Barbara, Barry, Cassandra with left, center, right faces
            face_ids = [
                faces_ordered[0].get("id"),
                faces_ordered[len(faces_ordered) // 2].get("id"),
                faces_ordered[-1].get("id"),
            ]
            char_ids = [barbara_id, barry_id, cassandra_id]
            for face_id, char_id in zip(face_ids, char_ids):
                assert face_id is not None, (
                    f"No face id found for face in picture {pid} for character {char_id}"
                )
                assoc_resp = client.post(
                    f"/characters/{char_id}/faces",
                    json={"face_ids": [face_id]},
                )
                assert assoc_resp.status_code == 200, (
                    f"Failed to associate face {face_id} with character {char_id}: {assoc_resp.text}"
                )
                assoc_data = assoc_resp.json()
                assert assoc_data["status"] == "success"
                logging.debug(
                    f"Associated face ID {face_id} in picture {pid} with character ID {char_id}"
                )
            picture_ids_with_chars.add(pid)

    # Assert that character associations persisted in the DB.
    for pid in picture_ids_with_chars:
        faces_check_resp = client.get(f"/pictures/{pid}/faces")
        assert faces_check_resp.status_code == 200, (
            f"Failed to fetch faces for picture {pid} after character association"
        )
        faces_check = faces_check_resp.json().get("faces", [])
        assigned = [f for f in faces_check if f.get("character_id") is not None]
        assert assigned, (
            f"Picture {pid} has no faces with character_id after association - association did not persist"
        )

    # Replace embedding futures: the originals may have resolved before
    # character association (and clear_field) ran, so they could be stale.
    # We need fresh futures that will only resolve after the re-embedding.
    embeddings_futures = [
        server.vault.get_worker_future(
            TaskType.TEXT_EMBEDDING,
            Picture,
            pid,
            "text_embedding",
        )
        for pid in picture_ids
    ]

    # No caption starts before every picture has its faces and tags, so a limit
    # per stage measures how fast the runner is. Fail when nothing finishes.
    pending = {*description_futures, *tag_futures, *embeddings_futures}
    while pending:
        done, pending = concurrent.futures.wait(
            pending, timeout=120, return_when=concurrent.futures.FIRST_COMPLETED
        )
        assert done, f"no picture was processed for 120 s; {len(pending)} results due"
        for future in done:
            future.result()

    def wait_for_semantic_ready(timeout_s=80, poll_interval=0.5):
        start = time.time()
        pending = set(picture_ids)
        while pending and (time.time() - start) < timeout_s:
            completed = set()
            for pid in pending:
                meta_resp = client.get(f"/pictures/{pid}/metadata")
                if meta_resp.status_code != 200:
                    continue
                meta = meta_resp.json()
                if not meta.get("description"):
                    continue
                embed_resp = client.get(f"/pictures/{pid}/text_embedding")
                if embed_resp.status_code != 200:
                    continue
                if embed_resp.json().get("text_embedding") is None:
                    continue
                completed.add(pid)
            pending -= completed
            if pending:
                time.sleep(poll_interval)
        assert not pending, (
            f"Timed out waiting for semantic readiness for picture ids: {sorted(pending)}"
        )

    wait_for_semantic_ready()

    # Inspect embeddings for each picture after embedding futures complete
    for pid in picture_ids:
        meta_resp = client.get(f"/pictures/{pid}/text_embedding")
        assert meta_resp.status_code == 200
        meta = meta_resp.json()
        embedding_b64 = meta.get("text_embedding")
        if embedding_b64:
            import base64
            import numpy as np

            emb_bytes = base64.b64decode(embedding_b64)
            emb = np.frombuffer(emb_bytes, dtype=np.float32)
            print(
                f"Picture {pid} embedding: shape={emb.shape}, norm={np.linalg.norm(emb):.4f}, sample={emb[:5]}"
            )
        else:
            print(f"Picture {pid} has no embedding!")

    # Perform semantic search
    search_texts = [
        "It was a bright rainy day but Esmeralda needed to get out and get some fresh air, so she dressed for the weather, brought an umbrella and walked out into the countryside.",
        "Esmeralda smiles as she sits across me in the cafe wearing her grey sweater. The sunlight filters through the window of the empty cafe",
        "It was a bright winter morning, and Esmeralda decided to go for a walk in the woods. The snow had fallen the night before, and she enjoyed the glistening trees and the crisp air. She was glad to have her scarf and her warm coat to keep her cozy.",
        "Esmeralda spent hours in her garden tending to her grass and bushes wearing her dungarees. The greenery made her smile. Especially when the sky was blue",
        "Do I look like a man? Esmeralda asked, raising an eyebrow as she posed with her grey business suit, complete with shirt, jacket and tie.",
        "Esmeralda sat down on the wooden park bench and considered her predicament. She was in serious trouble.",
    ]

    query_rows = []

    for search_text in search_texts:
        search_resp = client.get(
            f"/pictures/search?query={quote(search_text)}&threshold=0.4"
        )
        assert search_resp.status_code == 200
        results = search_resp.json()

        assert 1 <= len(results), (
            f"Expected at least one results, got {len(results)} for the text '{search_text}'"
        )
        print("===== Semantic Search Result =====")
        print(f"Search text:\n{search_text}\n")
        print(f"Number of results: {len(results)}\n")
        for r in results:
            print(f"Match: {r['description']}")
            print(f"Similarity: {r['likeness_score']:.4f}.")

        query_rows.append(
            {
                "query": search_text,
                "top_score": round(float(results[0]["likeness_score"]), 4),
                "top_description": results[0].get("description", ""),
            }
        )

    summary = {
        "total_queries": len(query_rows),
        "avg_top_score": round(
            float(
                sum(row["top_score"] for row in query_rows) / max(1, len(query_rows))
            ),
            4,
        ),
        "min_top_score": round(float(min(row["top_score"] for row in query_rows)), 4),
    }

    device_tag = "cpu" if Server.DEFAULT_FORCE_CPU else "gpu"
    regression_payload = {
        "meta": {
            "device": device_tag,
            "query_threshold": 0.4,
            "schema_version": 1,
        },
        "summary": summary,
        "queries": query_rows,
    }

    regression_path = _REGRESSION_DIR / f"semantic_search_{device_tag}.json"

    if request.config.getoption("--fast-captions", default=False):
        logger.info(
            "Skipping semantic search regression comparison: --fast-captions produces truncated "
            "descriptions that differ from the full-caption baseline."
        )
    else:
        _check_semantic_search_regression(
            regression_path, regression_payload, device_tag
        )


def _record_query_encoding(server, monkeypatch):
    """Replace the query encoders and ``Picture.semantic_search`` with spies.

    Each fake encoder records the text it was given and the thread it ran on,
    and returns an array of its own, so a test can check both where the encode
    happened and that its result is what reached ``semantic_search``.

    Returns:
        ``(encodes, searches, writer)``: ``encodes`` collects
        ``(encoder, text, thread, embedding)`` per encode, ``searches`` the
        keyword arguments of each ``semantic_search`` call, and ``writer`` is
        the database writer thread no encode may run on. An encode inside a
        read-path task (``run_immediate_read_task``) records ``writer`` too:
        it holds a pooled connection and the restore fence for a model call.
    """
    writer = server.vault.db._task_worker
    assert writer is not None and writer.is_alive(), "no live DB writer thread"
    encodes = []
    searches = []
    in_read_task = threading.local()
    real_read_task = server.vault.db.run_immediate_read_task

    def flagged_read_task(func, *args, **kwargs):
        def flagged(session, *a, **k):
            in_read_task.on = True
            try:
                return func(session, *a, **k)
            finally:
                in_read_task.on = False

        return real_read_task(flagged, *args, **kwargs)

    def encoding_thread():
        if getattr(in_read_task, "on", False):
            return writer
        return threading.current_thread()

    def fake_text_embedding(text):
        embedding = np.full(384, 0.5, dtype=np.float32)
        encodes.append(("sbert", text, encoding_thread(), embedding))
        return embedding

    def fake_clip_text_embedding(text):
        embedding = np.full(512, 0.25, dtype=np.float32)
        encodes.append(("clip", text, encoding_thread(), embedding))
        return embedding

    real_semantic_search = Picture.semantic_search

    def spy_semantic_search(cls, session, *args, **kwargs):
        searches.append(kwargs)
        return real_semantic_search(session, *args, **kwargs)

    monkeypatch.setattr(server.vault, "generate_text_embedding", fake_text_embedding)
    monkeypatch.setattr(
        server.vault, "generate_clip_text_embedding", fake_clip_text_embedding
    )
    monkeypatch.setattr(Picture, "semantic_search", classmethod(spy_semantic_search))
    monkeypatch.setattr(server.vault.db, "run_immediate_read_task", flagged_read_task)

    # Positive control for the thread identity: an encode made inside a
    # database task records ``writer``, so the ``is not writer`` checks in the
    # tests can fail.
    server.vault.db.run_task(
        lambda session: server.vault.generate_text_embedding("control")
    )
    _, _, control_thread, _ = encodes.pop()
    assert control_thread is writer, (
        f"an encode inside a database task ran on {control_thread!r}, not on "
        f"the DB writer {writer!r}"
    )
    server.vault.db.run_immediate_read_task(
        lambda session: server.vault.generate_text_embedding("control")
    )
    _, _, control_thread, _ = encodes.pop()
    assert control_thread is writer, "an encode inside a read task was not caught"
    return encodes, searches, writer


def test_text_search_encodes_the_query_off_the_db_writer_thread(
    server, client, monkeypatch
):
    """``GET /pictures/search`` encodes its query before the search's database task.

    An encode inside that task holds a pooled connection and the restore fence
    (or, on the writer, every database write) for the length of a model call.
    """
    encodes, searches, writer = _record_query_encoding(server, monkeypatch)

    resp = client.get(
        "/pictures/search", params={"query": "a red bicycle", "threshold": 0.0}
    )
    assert resp.status_code == 200, resp.text

    assert [(name, text) for name, text, _, _ in encodes] == [
        ("sbert", "a red bicycle"),
        ("clip", "a red bicycle"),
    ], "search must encode the query once per encoder, SBERT first"
    for name, _, thread, _ in encodes:
        assert thread is not writer, (
            f"the {name} query encode ran on the DB writer thread"
        )
    assert len(searches) == 1, searches
    assert searches[0]["query_embedding"] is encodes[0][3]
    assert searches[0]["clip_query_embedding"] is encodes[1][3]


def test_text_search_reads_offset_and_limit_as_the_route_types_them(
    server, client, monkeypatch
):
    """``offset=1.0`` passes the route's int, so the search reads that value
    rather than parsing the raw text again."""
    _, searches, _ = _record_query_encoding(server, monkeypatch)

    resp = client.get(
        "/pictures/search",
        params={"query": "a red bicycle", "offset": "1.0", "limit": "1.0"},
    )
    assert resp.status_code == 200, resp.text
    assert [(s["offset"], s["limit"]) for s in searches] == [(1, 1)]


def test_export_by_query_encodes_the_query_off_the_db_writer_thread(
    server, client, monkeypatch
):
    """``GET /pictures/export?query=`` encodes its query before queuing the
    search, and searches as ``/pictures/search`` does: both encoders on the
    query as typed, the read-text weight and the match floors.
    """
    encodes, searches, writer = _record_query_encoding(server, monkeypatch)

    _run_export(server, client, {"query": "a red bicycle"})

    assert [(name, text) for name, text, _, _ in encodes] == [
        ("sbert", "a red bicycle"),
        ("clip", "a red bicycle"),
    ], "export must encode the query once per encoder, SBERT first"
    for name, _, thread, _ in encodes:
        assert thread is not writer, (
            f"the {name} export query encode ran on the DB writer thread"
        )
    assert len(searches) == 1, searches
    assert searches[0]["query_embedding"] is encodes[0][3]
    assert searches[0]["clip_query_embedding"] is encodes[1][3]
    assert searches[0]["match_floors"] == SEARCH_MATCH_FLOORS
    assert searches[0]["text_match_weight"] == OCR_TEXT_MATCH_WEIGHT


def _run_export(server, client, params):
    """Start an export with *params*, wait for it to settle and return its status."""
    resp = client.get("/pictures/export", params=params)
    assert resp.status_code == 200, resp.text
    task_id = resp.json()["task_id"]
    try:
        deadline = time.monotonic() + 30
        while True:
            status = client.get("/pictures/export/status", params={"task_id": task_id})
            assert status.status_code == 200, status.text
            if status.json()["status"] != "in_progress":
                return status.json()
            assert time.monotonic() < deadline, "export did not finish within 30 s"
            time.sleep(0.1)
    finally:
        server.export_tasks.pop(task_id, None)


@pytest.mark.parametrize("failing", ["sbert", "clip"])
def test_text_search_answers_503_when_its_encoders_failed_to_load(
    server, client, monkeypatch, caplog, failing
):
    """A search whose query cannot be encoded is a 503, not a 500, whichever
    encoder refuses.

    The warning names the reason and leaves the search text out of the log.
    """
    reason = LOAD_FAILED_DETAIL

    def not_ready(text):
        raise CpuQueryEncodersNotReadyError(reason)

    if failing == "sbert":
        monkeypatch.setattr(server.vault, "generate_text_embedding", not_ready)
    else:
        monkeypatch.setattr(
            server.vault,
            "generate_text_embedding",
            lambda text: np.full(384, 0.5, dtype=np.float32),
        )
        monkeypatch.setattr(server.vault, "generate_clip_text_embedding", not_ready)
    query = "private holiday snaps"
    with caplog.at_level(logging.WARNING, logger="pixlstash.routes.pictures._search"):
        resp = client.get("/pictures/search", params={"query": query})

    assert resp.status_code == 503, resp.text
    assert resp.json()["detail"] == reason
    warnings = [
        r.getMessage()
        for r in caplog.records
        if r.name == "pixlstash.routes.pictures._search"
        and r.levelno == logging.WARNING
    ]
    assert any(reason in message for message in warnings), warnings
    assert not any(query in message for message in warnings), warnings


# A scope larger than SQLite's variable limit as the tests below cap it.
_LARGE_SCOPE_SIZE = 1200
_OUTSIDE_SCOPE_SIZE = 50
_CAPPED_VARIABLE_LIMIT = 999
_HIDDEN_TAG = "test-hidden"


def _seed_large_scope(server, client, *, with_hidden_tags):
    """Seed file-less pictures whose text-search order is known in advance.

    The fake SBERT query embedding points along ``ones``; each picture's text
    embedding is ``ones + t * alternating`` (the two are orthogonal), so its
    score falls strictly as ``t`` grows. ``t`` is handed out in a shuffled
    order, so the score order is not the id order. Pictures outside the scope
    get the smallest ``t`` and so the best scores: a scope that leaked would
    put them first.

    Every in-scope picture is in one picture set and has a face of one person.
    With ``with_hidden_tags`` every tenth in-scope picture also carries
    ``_HIDDEN_TAG``; it is left off otherwise because a tag adds to the score.

    Returns:
        ``(set_id, character_id, ranked, hidden)``: ``ranked`` lists the
        in-scope ids best score first, ``hidden`` the ids carrying the tag.
    """
    set_resp = client.post("/picture_sets", json={"name": "test-large-scope"})
    assert set_resp.status_code == 200, set_resp.text
    set_id = set_resp.json()["picture_set"]["id"]
    char_resp = client.post("/characters", json={"name": "test-large-scope"})
    assert char_resp.status_code == 200, char_resp.text
    character_id = char_resp.json()["character"]["id"]

    in_scope = list(range(1, _LARGE_SCOPE_SIZE + 1))
    outside = list(
        range(_LARGE_SCOPE_SIZE + 1, _LARGE_SCOPE_SIZE + _OUTSIDE_SCOPE_SIZE + 1)
    )
    ranks = list(range(_LARGE_SCOPE_SIZE))
    random.Random(20261123).shuffle(ranks)
    rank_of = dict(zip(in_scope, ranks))
    ones = np.ones(384, dtype=np.float32)
    alternating = np.resize(np.array([1.0, -1.0], dtype=np.float32), 384)

    def embedding(t):
        return (ones + np.float32(t) * alternating).astype(np.float32).tobytes()

    t_of = {pid: 0.1 + 0.8 * rank_of[pid] / _LARGE_SCOPE_SIZE for pid in in_scope}
    t_of.update(
        {pid: 0.01 + 0.08 * j / _OUTSIDE_SCOPE_SIZE for j, pid in enumerate(outside)}
    )
    hidden = set(in_scope[::10]) if with_hidden_tags else set()

    def seed(session):
        session.execute(
            sa_insert(Picture),
            [
                {
                    "id": pid,
                    "deleted": False,
                    "file_path": f"/home/me/pictures/fake-{pid}.png",
                    "text_embedding": embedding(t_of[pid]),
                }
                for pid in in_scope + outside
            ],
        )
        session.execute(
            sa_insert(PictureSetMember),
            [{"set_id": set_id, "picture_id": pid} for pid in in_scope],
        )
        session.execute(
            sa_insert(Face),
            [{"picture_id": pid, "character_id": character_id} for pid in in_scope],
        )
        if hidden:
            session.execute(
                sa_insert(Tag),
                [{"picture_id": pid, "tag": _HIDDEN_TAG} for pid in sorted(hidden)],
            )
        session.commit()

    server.vault.db.run_task(seed)
    ranked = sorted(in_scope, key=rank_of.__getitem__)
    return set_id, character_id, ranked, hidden


@contextlib.contextmanager
def _background_work_stopped(server):
    """Keep the planner and runner off the file-less seeded pictures."""
    vault = server.vault
    workers = (vault._work_planner, vault._task_runner)
    for worker in workers:
        if worker is not None:
            worker.stop()
    try:
        yield
    finally:
        for worker in reversed(workers):
            if worker is not None:
                worker.start()


@contextlib.contextmanager
def _sqlite_variables_capped(server):
    """Cap every new vault connection's bound-variable limit inside the block.

    SQLite's default limit is 32766 and this machine's build may allow far
    more, so the test caps it below the seeded scope instead of seeding that
    many pictures.
    """
    engine = server.vault.db._engine

    def _cap_variables(dbapi_conn, _record):
        dbapi_conn.setlimit(
            sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, _CAPPED_VARIABLE_LIMIT
        )

    sa_event.listen(engine, "connect", _cap_variables)
    engine.dispose()
    try:
        yield
    finally:
        sa_event.remove(engine, "connect", _cap_variables)
        engine.dispose()


@pytest.mark.parametrize(
    "variant", ["set", "set-sorted", "person", "people", "hidden-tags"]
)
def test_text_search_over_a_scope_beyond_the_sqlite_variable_limit(
    server, client, monkeypatch, variant
):
    """A text search scoped to more pictures than SQLite will bind succeeds.

    Each variant reaches a different read of the whole scope: the set scope
    inside the search itself, the sorted re-read of the results, a person's
    pictures, several people's pictures, and the hidden-tags check on the
    results. The search is run once on the normal connection limit and once
    with every new connection capped below the scope size; both must answer
    the same rows, in the same order, with the same scores, and that order
    must be the one the seeded embeddings define.
    """
    vault = server.vault
    with contextlib.ExitStack() as cleanup:
        cleanup.enter_context(_background_work_stopped(server))
        monkeypatch.setattr(
            vault,
            "generate_text_embedding",
            lambda text: np.full(384, 0.5, dtype=np.float32),
        )
        monkeypatch.setattr(
            vault,
            "generate_clip_text_embedding",
            lambda text: np.full(512, 0.25, dtype=np.float32),
        )
        set_id, character_id, ranked, hidden = _seed_large_scope(
            server, client, with_hidden_tags=variant == "hidden-tags"
        )
        params = {"query": "test query", "threshold": 0.0}
        expected = ranked
        if variant == "set":
            params["set_id"] = set_id
        elif variant == "set-sorted":
            # No picture has a size, so the sort falls through to its id
            # tie-break: ascending ids, unlike the score order.
            params.update(set_id=set_id, sort="IMAGE_SIZE", descending="false")
            expected = sorted(ranked)
        elif variant == "person":
            params["character_id"] = character_id
        elif variant == "people":
            params.update(character_ids=character_id, character_mode="union")
        else:
            cleanup.enter_context(_hidden_tags_configured(client))
            params.update(set_id=set_id, apply_tag_filter="true")
            expected = [pid for pid in ranked if pid not in hidden]
            assert hidden and len(expected) > _CAPPED_VARIABLE_LIMIT

        def search():
            resp = client.get("/pictures/search", params=params)
            assert resp.status_code == 200, resp.text
            return [(row["id"], row["likeness_score"]) for row in resp.json()]

        uncapped = search()
        assert [pid for pid, _ in uncapped] == expected

        with _sqlite_variables_capped(server):
            capped = search()
        assert capped == uncapped


# Stacks inside the large set: (cover, member) pairs clear of the ids the
# hidden-tags seed tags, and one stack whose cover is outside the set.
_PAIR_STACKS = [(cover, cover + 1) for cover in range(3, 1000, 20)]
_STRADDLING_STACK = (_LARGE_SCOPE_SIZE + 1, _LARGE_SCOPE_SIZE - 1)


def _stack_large_scope(server):
    """Stack pictures seeded by ``_seed_large_scope``, cover first."""
    stacks = [*_PAIR_STACKS, _STRADDLING_STACK]
    now = datetime.now(timezone.utc)

    def seed(session):
        session.execute(
            sa_insert(PictureStack),
            [
                {"id": stack_id, "created_at": now, "updated_at": now}
                for stack_id in range(1, len(stacks) + 1)
            ],
        )
        session.execute(
            update(Picture),
            [
                {"id": pid, "stack_id": stack_id, "stack_position": position}
                for stack_id, members in enumerate(stacks, start=1)
                for position, pid in enumerate(members)
            ],
        )
        session.commit()

    server.vault.db.run_task(seed)


@contextlib.contextmanager
def _hidden_tags_configured(client):
    """Hide ``_HIDDEN_TAG`` for the owner inside the block."""
    resp = client.patch("/users/me/config", json={"hidden_tags": [_HIDDEN_TAG]})
    assert resp.status_code == 200, resp.text
    try:
        yield
    finally:
        resp = client.patch("/users/me/config", json={"hidden_tags": []})
        assert resp.status_code == 200, resp.text


@contextlib.contextmanager
def _set_link_client(server, client, set_id):
    """A client holding a read-only link to the picture set *set_id*."""
    minted = client.post(
        "/users/me/token",
        json={
            "description": "large set",
            "scope": "READ",
            "resource_type": "picture_set",
            "resource_id": set_id,
        },
    )
    assert minted.status_code == 200, minted.text
    try:
        yield bearer_client(server, minted.json()["token"])
    finally:
        revoked = client.delete(f"/users/me/token/{minted.json()['token_id']}")
        assert revoked.status_code == 200, revoked.text


@pytest.mark.parametrize(
    "variant", ["collapsed", "expanded", "hidden-tags", "set-link", "smart-score"]
)
def test_set_listing_over_a_scope_beyond_the_sqlite_variable_limit(
    server, client, variant
):
    """Opening a set of more pictures than SQLite will bind succeeds.

    The set holds 50 two-picture stacks and the second member of a stack
    whose cover is outside the set. The listing reads the set's ids once and
    then passes them, all at once, through the hidden-tags check, the stack
    expansion, the stack-leader collapse and the final read. Sorted by smart
    score, they also pass through the scoring reads. It is run once on the
    normal connection limit and once with every new connection capped below
    the set size; both must list the same pictures.

    The owner's collapsed listing shows each stack's cover, the outside one
    included, which the stack expansion adds. A link to the set cannot see
    that cover, so the straddling stack must show its member inside the set.
    """
    with contextlib.ExitStack() as cleanup:
        cleanup.enter_context(_background_work_stopped(server))
        set_id, _, ranked, hidden = _seed_large_scope(
            server, client, with_hidden_tags=variant == "hidden-tags"
        )
        _stack_large_scope(server)
        in_scope = set(ranked)
        outside_cover, straddling_member = _STRADDLING_STACK
        collapsed = (in_scope | {outside_cover}) - {
            member for _, member in _PAIR_STACKS
        }
        collapsed.discard(straddling_member)
        reader = client
        params = {}
        if variant == "collapsed":
            expected = collapsed
        elif variant == "expanded":
            params["expand_stacks"] = "true"
            expected = in_scope | {outside_cover}
        elif variant == "hidden-tags":
            cleanup.enter_context(_hidden_tags_configured(client))
            params["apply_tag_filter"] = "true"
            expected = collapsed - hidden
        elif variant == "set-link":
            reader = cleanup.enter_context(_set_link_client(server, client, set_id))
            expected = (collapsed - {outside_cover}) | {straddling_member}
        else:
            # Only pictures with an image embedding are scored.
            def embed_set(session):
                session.execute(
                    text(
                        "UPDATE picture SET image_embedding = :blob WHERE id <= :last"
                    ),
                    {
                        "blob": np.ones(512, dtype=np.float32).tobytes(),
                        "last": _LARGE_SCOPE_SIZE,
                    },
                )
                session.commit()

            server.vault.db.run_task(embed_set)
            params.update(sort="SMART_SCORE", expand_stacks="true")
            expected = in_scope | {outside_cover}
        assert len(expected) > _CAPPED_VARIABLE_LIMIT

        def listed():
            resp = reader.get(f"/picture_sets/{set_id}", params=params)
            assert resp.status_code == 200, resp.text
            return sorted(row["id"] for row in resp.json()["pictures"])

        uncapped = listed()
        assert uncapped == sorted(expected)

        with _sqlite_variables_capped(server):
            capped = listed()
        assert capped == uncapped


def test_set_and_person_menus_over_a_selection_beyond_the_sqlite_variable_limit(
    server, client
):
    """The set and person menus answer for more pictures than SQLite will bind.

    Each menu first asks which of the selected pictures are already in a set or
    on a person. Removing the person from all of them then passes the same ids.
    """
    with _background_work_stopped(server):
        set_id, character_id, ranked, _ = _seed_large_scope(
            server, client, with_hidden_tags=False
        )
        ids = sorted(ranked)
        with _sqlite_variables_capped(server):
            in_sets = client.post("/picture_sets/membership", json={"picture_ids": ids})
            on_people = client.post("/characters/membership", json={"picture_ids": ids})
            removed = client.request(
                "DELETE",
                f"/api/v1/characters/{character_id}/faces",
                json={"picture_ids": ids},
            )
            left = client.post("/characters/membership", json={"picture_ids": ids})
    assert in_sets.status_code == 200, in_sets.text
    assert sorted(in_sets.json()[str(set_id)]) == ids
    assert on_people.status_code == 200, on_people.text
    assert sorted(on_people.json()["character_assignments"][str(character_id)]) == ids
    assert removed.status_code == 200, removed.text
    assert left.json()["character_assignments"] == {}


def test_person_listing_over_a_scope_beyond_the_sqlite_variable_limit(server, client):
    """Opening a person on more pictures than SQLite will bind succeeds.

    The listing is narrowed to pictures outside every project, so both the
    project check and the final read take the person's ids at once. It is run
    once on the normal connection limit and once with every new connection
    capped below the person's picture count; both must list the same pictures.
    """
    with _background_work_stopped(server):
        _, character_id, ranked, _ = _seed_large_scope(
            server, client, with_hidden_tags=False
        )
        params = {"character_id": character_id, "project_id": "UNASSIGNED"}

        def listed():
            resp = client.get("/pictures", params=params)
            assert resp.status_code == 200, resp.text
            return sorted(row["id"] for row in resp.json())

        uncapped = listed()
        assert uncapped == sorted(ranked)

        with _sqlite_variables_capped(server):
            capped = listed()
        assert capped == uncapped


@pytest.mark.parametrize("variant", ["grid", "count", "set", "set-unassigned"])
def test_likeness_sort_over_a_set_beyond_the_sqlite_variable_limit(
    server, client, variant
):
    """Sorting a set of more pictures than SQLite will bind by likeness succeeds.

    The grid ranks the set's faces and keeps one picture per stack in one
    query, and a count without a reference counts them the same way. The
    set's own listing reads their faces and, sorted for unassigned faces,
    which of those pictures are free. Each takes the set's ids at once. It is
    run once on the normal connection limit and once with every new
    connection capped below the set size; both must answer the same.
    """
    with _background_work_stopped(server):
        set_id, character_id, ranked, _ = _seed_large_scope(
            server, client, with_hidden_tags=False
        )
        features = np.ones(512, dtype=np.float32).tobytes()

        def add_features(session):
            session.execute(
                text("UPDATE face SET features = :blob"), {"blob": features}
            )
            if variant == "set-unassigned":
                # An unnamed second face on each picture. Each picture also has
                # a named face and is in the set, so none of them is free.
                session.execute(
                    sa_insert(Face),
                    [
                        {"picture_id": pid, "face_index": 1, "features": features}
                        for pid in ranked
                    ],
                )
            session.commit()

        server.vault.db.run_task(add_features)
        likeness = {
            "sort": "CHARACTER_LIKENESS",
            "reference_character_id": character_id,
        }
        url = f"/picture_sets/{set_id}"
        expected = sorted(ranked)
        if variant == "grid":
            url = "/pictures"
            params = {**likeness, "set_ids": set_id, "fields": "grid"}
        elif variant == "count":
            url = "/pictures/count"
            params = {
                "sort": "CHARACTER_LIKENESS",
                "set_ids": set_id,
                "stack_leaders_only": "true",
            }
            expected = len(ranked)
        elif variant == "set":
            params = likeness
        else:
            params = {**likeness, "character_id": "UNASSIGNED"}
            expected = []

        def answer():
            # The grid keeps its ranking for a while; each run must rank again.
            server.vault.likeness_rankings.clear()
            resp = client.get(url, params=params)
            assert resp.status_code == 200, resp.text
            body = resp.json()
            if variant == "count":
                return body["count"]
            rows = body if variant == "grid" else body["pictures"]
            return sorted(row["id"] for row in rows)

        uncapped = answer()
        assert uncapped == expected

        with _sqlite_variables_capped(server):
            capped = answer()
        assert capped == uncapped


def test_likeness_groups_of_a_person_beyond_the_sqlite_variable_limit(server, client):
    """Likeness groups over more pictures than SQLite will bind are listed.

    The person's pictures fall into groups of six, and five of each six are
    in a stack of their own, so the person's pictures, the grouped pictures,
    their stacks and the "unrated" filter's pictures are each read at once.
    It is run once on the normal connection limit and once with every new
    connection capped below the person's picture count; both must list the
    same groups.
    """
    with _background_work_stopped(server):
        _, character_id, ranked, _ = _seed_large_scope(
            server, client, with_hidden_tags=False
        )
        stacked = [pid for pid in sorted(ranked) if pid % 6]
        assert len(stacked) > _CAPPED_VARIABLE_LIMIT
        now = datetime.now(timezone.utc)

        def group_and_stack(session):
            session.execute(
                sa_insert(PictureLikeness),
                [
                    {
                        "picture_id_a": pid,
                        "picture_id_b": pid + 1,
                        "likeness": 0.95,
                        "metric": "clip",
                    }
                    for pid in stacked
                ],
            )
            session.execute(
                sa_insert(PictureStack),
                [{"id": pid, "created_at": now, "updated_at": now} for pid in stacked],
            )
            session.execute(
                update(Picture),
                [{"id": pid, "stack_id": pid, "stack_position": 0} for pid in stacked],
            )
            session.commit()

        server.vault.db.run_task(group_and_stack)
        params = {"character_id": character_id, "unscored": "true"}

        def groups():
            resp = client.get("/pictures/likeness-groups", params=params)
            assert resp.status_code == 200, resp.text
            by_index = collections.defaultdict(set)
            for row in resp.json():
                by_index[row["stack_index"]].add(row["id"])
            return sorted(sorted(group) for group in by_index.values())

        uncapped = groups()
        assert uncapped == [
            list(range(first, first + 6)) for first in range(1, len(ranked), 6)
        ]

        with _sqlite_variables_capped(server):
            capped = groups()
        assert capped == uncapped


@pytest.mark.parametrize("variant", ["set", "set-faces"])
def test_export_over_a_scope_beyond_the_sqlite_variable_limit(server, client, variant):
    """Exporting a set of more pictures than SQLite will bind finishes.

    A full export with a bounding-box sidecar reads every picture's
    detections at once, and a face export every picture's faces. The export
    runs once on the normal connection limit and once with every new
    connection capped below the set size; both must finish with the same
    count. The seeded pictures have no files, so the face export has nothing
    to write.
    """
    with _background_work_stopped(server):
        set_id, _, ranked, _ = _seed_large_scope(server, client, with_hidden_tags=False)
        if variant == "set":
            params = {"set_id": set_id, "bbox_mode": "coco-json"}
            expected_total = len(ranked)
        else:
            params = {"set_id": set_id, "export_type": "face"}
            expected_total = 0

        uncapped = _run_export(server, client, params)
        assert uncapped["status"] == "completed", uncapped
        assert uncapped["total"] == expected_total, uncapped

        with _sqlite_variables_capped(server):
            capped = _run_export(server, client, params)
        assert capped["status"] == "completed", capped
        assert capped["total"] == expected_total, capped


def test_training_preview_of_a_person_beyond_the_sqlite_variable_limit(server, client):
    """The Train dialog's preview of a person on more pictures than SQLite
    will bind answers.

    The preview reads the person's pictures, then the faces in them named as
    somebody else, each across the whole dataset. Only pictures whose file
    exists count, so the seeded pictures get empty files in the library.
    """
    with _background_work_stopped(server):
        _, character_id, ranked, _ = _seed_large_scope(
            server, client, with_hidden_tags=False
        )

        def give_files(session):
            session.execute(
                text(
                    "UPDATE picture SET file_path = 'large-' || id || '.png'"
                    " WHERE id <= :last"
                ),
                {"last": _LARGE_SCOPE_SIZE},
            )
            session.commit()

        server.vault.db.run_task(give_files)
        for pid in ranked:
            open(
                os.path.join(server.vault.image_root, f"large-{pid}.png"), "wb"
            ).close()
        params = {"character_id": character_id}

        uncapped = client.get("/training/dataset", params=params)
        assert uncapped.status_code == 200, uncapped.text
        assert uncapped.json()["count"] == len(ranked)
        assert uncapped.json()["other_people"] == 0

        with _sqlite_variables_capped(server):
            capped = client.get("/training/dataset", params=params)
        assert capped.status_code == 200, capped.text
        assert capped.json() == uncapped.json()


def test_training_suggestion_for_a_person_beyond_the_sqlite_variable_limit(
    server, client
):
    """The training-set picker ranks a person in more stacks than SQLite binds.

    Every picture is the cover of a stack of its own, and the first stack has a
    second member that is never trained on. The picker runs once on the normal
    connection limit and once with every new connection capped below the number
    of stacks; both must suggest the same.
    """
    with _background_work_stopped(server):
        _, character_id, ranked, _ = _seed_large_scope(
            server, client, with_hidden_tags=False
        )
        now = datetime.now(timezone.utc)

        def stack_each(session):
            session.execute(
                sa_insert(PictureStack),
                [{"id": pid, "created_at": now, "updated_at": now} for pid in ranked],
            )
            stack_of = {pid: (pid, 0) for pid in ranked}
            stack_of[2] = (1, 1)
            session.execute(
                update(Picture),
                [
                    {"id": pid, "stack_id": stack, "stack_position": position}
                    for pid, (stack, position) in stack_of.items()
                ],
            )
            session.commit()

        server.vault.db.run_task(stack_each)
        params = {"character_id": character_id}

        uncapped = client.get("/training/character_set_suggestion", params=params)
        assert uncapped.status_code == 200, uncapped.text
        assert uncapped.json()["stills"]["candidates"] == len(ranked) - 1

        with _sqlite_variables_capped(server):
            capped = client.get("/training/character_set_suggestion", params=params)
        assert capped.status_code == 200, capped.text
        assert capped.json() == uncapped.json()


@pytest.mark.parametrize("variant", ["set", "people", "cluster", "set-link"])
def test_stats_over_a_scope_beyond_the_sqlite_variable_limit(
    server, client, monkeypatch, variant
):
    """The stats of a view of more pictures than SQLite will bind are counted.

    Each variant narrows the stats by a different list of the pictures: a
    set's, several people's, a face cluster's, and the ones a link may read.
    "Unrated" makes the rating matrix build that scope a second time. The
    stats run once on the normal connection limit and once with every new
    connection capped below the scope size; both must count the same.
    """
    with contextlib.ExitStack() as cleanup:
        cleanup.enter_context(_background_work_stopped(server))
        set_id, character_id, ranked, _ = _seed_large_scope(
            server, client, with_hidden_tags=False
        )
        reader = client
        params = {"unscored": "true"}
        if variant == "set":
            params["set_id"] = set_id
        elif variant == "people":
            params.update(character_ids=character_id, character_mode="union")
        elif variant == "cluster":
            monkeypatch.setattr(
                pictures_misc, "_face_cluster_ids", lambda *_args: set(ranked)
            )
        else:
            reader = cleanup.enter_context(_set_link_client(server, client, set_id))

        def stats():
            clear_stats_cache()
            resp = reader.get("/pictures/stats", params=params)
            assert resp.status_code == 200, resp.text
            return resp.json()

        uncapped = stats()
        assert uncapped["total"] == len(ranked)

        with _sqlite_variables_capped(server):
            capped = stats()
        assert capped == uncapped


@pytest.mark.parametrize("kind", ["likeness", "face"])
def test_similarity_search_in_a_set_beyond_the_sqlite_variable_limit(
    server, client, kind
):
    """Find-similar and face search work inside a set SQLite cannot bind.

    The likeness search also starts from the set itself and counts its usual
    tags, so it reads the whole set three times. It is run once on the normal
    connection limit and once with every new connection capped below the set
    size; both must find the same number of pictures, all from the set.
    """
    with _background_work_stopped(server):
        set_id, _, ranked, _ = _seed_large_scope(server, client, with_hidden_tags=False)
        blob = np.ones(512, dtype=np.float32).tobytes()

        def embed_all(session):
            session.execute(
                text("UPDATE picture SET image_embedding = :blob"), {"blob": blob}
            )
            session.execute(text("UPDATE face SET features = :blob"), {"blob": blob})
            session.execute(
                sa_insert(Tag),
                [{"picture_id": pid, "tag": "test-usual"} for pid in ranked],
            )
            session.commit()

        server.vault.db.run_task(embed_all)
        params = {"set_id": set_id, "top_n": 500, "threshold": 0.5}
        if kind == "likeness":
            params.update(source_set_id=set_id, include_tag_counts="true")
        else:
            params["source_picture_id"] = ranked[0]

        def search():
            resp = client.post(f"/pictures/{kind}-search", params=params)
            assert resp.status_code == 200, resp.text
            rows = resp.json()
            assert {row["picture_id"] for row in rows} <= set(ranked)
            if kind == "likeness":
                assert {row["tags_total"] for row in rows} == {1}
            return len(rows)

        uncapped = search()
        assert uncapped == params["top_n"]

        with _sqlite_variables_capped(server):
            capped = search()
        assert capped == uncapped
