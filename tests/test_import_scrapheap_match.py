"""Import must SEE the Scrapheap, and restore a match rather than re-import it.

``Picture.find`` defaults ``include_deleted=False``, and the one-shot import
called it that way, so a scrapheaped picture was invisible to import dedup:
re-importing a file whose picture sits in the Scrapheap created a brand-new
second row while the original was still there. A bulk "Keep cover only" cleanup
puts hundreds of pictures in the Scrapheap in one gesture, all of them copies of
files the user still has on disk, so the next import would silently undo the
cleanup and roughly double the bytes.

These tests pin both directions:

* a scrapheaped match is NOT imported again, is reported in its own bucket, and
  is restored: re-importing a file means the user wants that picture back;
* a genuinely new file still imports: over-matching is its own regression;
* a permanently purged (and ledgered) file is not resurrected: with no row left
  there is nothing to match, so a deliberate re-import is a NEW picture;
* the buckets are disjoint and sum to the file total, on every path.
"""

from datetime import datetime, timezone
import io
import os
import tempfile
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import update
from sqlmodel import select

from pixlstash.db_models import (
    DeletedFileLog,
    Picture,
    PictureProjectMember,
    PictureSet,
    PictureSetMember,
    Tag,
)
from pixlstash.database import _compute_picture_metadata_hash
from pixlstash.db_models.tag import TAG_PENDING_SENTINEL
from pixlstash.image_plugins import service as plugin_service
from pixlstash.server import Server
from pixlstash.services import import_dedup_service, scrapheap_service
from pixlstash.services.comfyui_service import _import_comfyui_outputs
from pixlstash.services.import_dedup_service import _has_fine_timestamps
from pixlstash.services.library_settings_service import set_caption_sync
from pixlstash.tasks import TaskType
from pixlstash.tasks import picture_import_task
from pixlstash.tasks.missing_face_extraction_finder import MissingFaceExtractionFinder
from pixlstash.utils.image_processing.image_utils import ImageUtils
from tests.authz_guard import no_spa_fallback  # noqa: F401


API = "/api/v1"

pytestmark = pytest.mark.usefixtures("no_spa_fallback")


def _png_bytes(color=(100, 149, 237)) -> bytes:
    img = Image.new("RGB", (48, 48), color=color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _bmp_bytes(color=(100, 149, 237), size=(48, 48)) -> bytes:
    """Uncompressed images make equal/different byte-size cases deterministic."""
    img = Image.new("RGB", size, color=color)
    buf = io.BytesIO()
    img.save(buf, format="BMP")
    return buf.getvalue()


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


# ---------------------------------------------------------------------------
# Helpers: the two import paths
# ---------------------------------------------------------------------------


def _wait_for_stage(client, staging_id, target=("completed", "failed"), timeout_s=30):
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


def _staging_import(client, files, target=("completed",)):
    """Run the streaming-staging import over ``files`` and return its status."""
    staging_id = client.post(f"{API}/pictures/import/staging", json={}).json()[
        "staging_id"
    ]
    r = client.post(
        f"{API}/pictures/import/staging/{staging_id}/files",
        files=[("file", (name, data, "image/png")) for name, data in files],
    )
    assert r.status_code == 200, r.text
    r = client.post(f"{API}/pictures/import/staging/{staging_id}/commit")
    assert r.status_code == 200, r.text
    return _wait_for_stage(client, staging_id, target=target)


def _wait_for_import_task(client, task_id, timeout_s=30):
    deadline = time.time() + timeout_s
    last = None
    while time.time() < deadline:
        r = client.get(f"{API}/pictures/import/status", params={"task_id": task_id})
        assert r.status_code == 200, r.text
        last = r.json()
        if last["status"] in ("completed", "failed"):
            return last
        time.sleep(0.1)
    raise AssertionError(f"Import task {task_id} did not finish: {last}")


def _one_shot_import(client, files):
    """Run the one-shot ``POST /pictures/import`` and return its final status."""
    r = client.post(
        f"{API}/pictures/import",
        files=[("file", (name, data, "image/png")) for name, data in files],
    )
    assert r.status_code == 200, r.text
    return _wait_for_import_task(client, r.json()["task_id"])


def _picture_ids(srv, deleted=None):
    def _do(session):
        query = select(Picture.id)
        if deleted is not None:
            query = query.where(Picture.deleted.is_(deleted))
        return list(session.exec(query).all())

    return sorted(int(i) for i in srv.vault.db.run_task(_do))


def _row_count(srv) -> int:
    return srv.vault.db.run_task(lambda s: s.query(Picture).count())


def _scrapheap(client, picture_id):
    r = client.delete(f"{API}/pictures/{picture_id}")
    assert r.status_code == 200, r.text
    return r.json()


def _purge_forever(client, ids):
    """Preview → redeem the confirm token → delete forever."""
    r = client.post(f"{API}/pictures/scrapheap/delete-preview", json={"ids": ids})
    assert r.status_code == 200, r.text
    token = r.json()["confirm_token"]
    r = client.request(
        "DELETE",
        f"{API}/pictures/scrapheap",
        json={"ids": ids, "confirm_token": token, "include_protected": True},
    )
    assert r.status_code == 200, r.text
    return r.json()


# ---------------------------------------------------------------------------
# The bug: a scrapheaped match must not become a second row
# ---------------------------------------------------------------------------


def test_staging_reimport_of_scrapheaped_picture_creates_no_second_row(owner_server):
    """Streaming-staging path: the match is reported in its own bucket."""
    srv, client = owner_server
    data = _png_bytes(color=(11, 22, 33))

    status = _staging_import(client, [("a.png", data)])
    assert status["imported_count"] == 1, status
    original_id = _picture_ids(srv)[0]

    _scrapheap(client, original_id)
    assert _picture_ids(srv, deleted=True) == [original_id]

    status = _staging_import(client, [("a-again.png", data)])
    assert status["imported_count"] == 0, status
    # NOT an ordinary duplicate: a distinct outcome the user can act on.
    assert status["duplicate_count"] == 0, status
    assert status["scrapheaped_count"] == 1, status
    assert status["scrapheaped_picture_ids"] == [original_id], status

    assert _row_count(srv) == 1, "The scrapheaped picture must not be duplicated"
    assert _picture_ids(srv, deleted=False) == [original_id], (
        "Re-importing a scrapheaped picture must restore it"
    )


def test_one_shot_reimport_of_scrapheaped_picture_creates_no_second_row(owner_server):
    """One-shot ``POST /pictures/import``: the path that carried the bug."""
    srv, client = owner_server
    data = _png_bytes(color=(44, 55, 66))

    status = _one_shot_import(client, [("a.png", data)])
    assert status["imported_count"] == 1, status
    original_id = _picture_ids(srv)[0]

    _scrapheap(client, original_id)

    status = _one_shot_import(client, [("a-again.png", data)])
    assert status["imported_count"] == 0, status
    assert status["duplicate_count"] == 0, status
    assert status["scrapheaped_count"] == 1, status
    assert status["scrapheaped_picture_ids"] == [original_id], status
    assert [entry["status"] for entry in status["results"]] == ["scrapheaped"], status

    assert _row_count(srv) == 1, "The scrapheaped picture must not be duplicated"
    assert _picture_ids(srv, deleted=False) == [original_id], (
        "Re-importing a scrapheaped picture must restore it"
    )


# ---------------------------------------------------------------------------
# The other direction: over-matching is its own regression
# ---------------------------------------------------------------------------


def test_new_file_still_imports_next_to_a_scrapheaped_match(owner_server):
    """A genuinely new file must still import while a sibling matches the heap."""
    srv, client = owner_server
    old = _png_bytes(color=(1, 2, 3))
    fresh = _png_bytes(color=(250, 240, 230))

    _staging_import(client, [("old.png", old)])
    original_id = _picture_ids(srv)[0]
    _scrapheap(client, original_id)

    status = _staging_import(client, [("old-again.png", old), ("fresh.png", fresh)])
    assert status["imported_count"] == 1, status
    assert status["scrapheaped_count"] == 1, status
    assert status["duplicate_count"] == 0, status
    assert status["failed_count"] == 0, status
    assert _row_count(srv) == 2, "The new file must still become a picture"
    assert len(_picture_ids(srv, deleted=False)) == 2


def test_buckets_are_disjoint_and_sum_to_the_file_total(owner_server):
    """new + live duplicate + scrapheaped match, in one batch."""
    srv, client = owner_server
    live = _png_bytes(color=(9, 9, 9))
    heaped = _png_bytes(color=(80, 80, 80))
    fresh = _png_bytes(color=(200, 30, 30))

    _staging_import(client, [("live.png", live), ("heaped.png", heaped)])
    ids = _picture_ids(srv)
    heaped_id = srv.vault.db.run_task(
        lambda s: s.exec(
            select(Picture.id).where(Picture.original_file_name == "heaped.png")
        ).first()
    )
    assert heaped_id in ids
    _scrapheap(client, heaped_id)

    status = _staging_import(
        client,
        [("live2.png", live), ("heaped2.png", heaped), ("fresh.png", fresh)],
    )
    assert status["imported_count"] == 1, status
    assert status["duplicate_count"] == 1, status
    assert status["scrapheaped_count"] == 1, status
    assert status["failed_count"] == 0, status
    assert (
        status["imported_count"]
        + status["duplicate_count"]
        + status["scrapheaped_count"]
        + status["failed_count"]
        + (status["cancelled_count"] or 0)
        == status["total"]
        == 3
    ), status


def test_one_shot_buckets_sum_to_the_file_total(owner_server):
    """Same arithmetic on the one-shot path (imported + duplicate + scrapheaped)."""
    srv, client = owner_server
    live = _png_bytes(color=(7, 7, 7))
    heaped = _png_bytes(color=(70, 70, 70))
    fresh = _png_bytes(color=(170, 30, 30))

    _one_shot_import(client, [("live.png", live), ("heaped.png", heaped)])
    heaped_id = srv.vault.db.run_task(
        lambda s: s.exec(
            select(Picture.id).where(Picture.original_file_name == "heaped.png")
        ).first()
    )
    _scrapheap(client, heaped_id)

    status = _one_shot_import(
        client,
        [("live2.png", live), ("heaped2.png", heaped), ("fresh.png", fresh)],
    )
    assert status["imported_count"] == 1, status
    assert status["duplicate_count"] == 1, status
    assert status["scrapheaped_count"] == 1, status
    assert (
        status["imported_count"]
        + status["duplicate_count"]
        + status["scrapheaped_count"]
        == status["total"]
        == 3
    ), status


# ---------------------------------------------------------------------------
# Edge cases settled deliberately
# ---------------------------------------------------------------------------


def test_several_copies_of_one_scrapheaped_picture_count_per_file(owner_server):
    """Counts are per FILE; the restored ids are per PICTURE."""
    srv, client = owner_server
    data = _png_bytes(color=(123, 45, 67))

    _staging_import(client, [("a.png", data)])
    original_id = _picture_ids(srv)[0]
    _scrapheap(client, original_id)

    status = _staging_import(
        client, [("a1.png", data), ("a2.png", data), ("a3.png", data)]
    )
    assert status["scrapheaped_count"] == 3, status
    assert status["scrapheaped_picture_ids"] == [original_id], status
    assert status["imported_count"] == 0 and status["duplicate_count"] == 0, status
    assert _row_count(srv) == 1
    assert _picture_ids(srv, deleted=False) == [original_id]


def test_purged_and_ledgered_file_imports_as_new_and_is_not_resurrected(owner_server):
    """Delete-forever removes the row, so a re-import is a NEW picture."""
    srv, client = owner_server
    data = _png_bytes(color=(210, 105, 30))

    _staging_import(client, [("gone.png", data)])
    original_id = _picture_ids(srv)[0]
    original_path = srv.vault.db.run_task(
        lambda s: s.get(Picture, original_id).file_path
    )
    _scrapheap(client, original_id)
    outcome = _purge_forever(client, [original_id])
    assert outcome["deleted_count"] == 1, outcome
    assert _row_count(srv) == 0

    ledger_before = srv.vault.db.run_task(lambda s: s.query(DeletedFileLog).count())
    assert ledger_before >= 1, "the purge must have written the permanent-delete ledger"

    status = _staging_import(client, [("gone.png", data)])
    # Nothing to match and nothing to restore: the ledger stops a SNAPSHOT
    # RESTORE resurrecting the destroyed row, not the owner re-importing a file
    # they still have.
    assert status["scrapheaped_count"] == 0, status
    assert status["duplicate_count"] == 0, status
    assert status["imported_count"] == 1, status

    new_ids = _picture_ids(srv)
    assert len(new_ids) == 1
    # SQLite hands the emptied table's rowid back out, so identity is judged on
    # the vault file, not on the integer id: a resurrected row would carry the
    # destroyed picture's path, a fresh import gets its own uuid.
    fresh = srv.vault.db.run_task(lambda s: s.get(Picture, new_ids[0]))
    assert fresh.file_path != original_path, (
        "the purged row must not come back; this is a new picture"
    )
    assert fresh.deleted is False
    assert (
        srv.vault.db.run_task(lambda s: s.query(DeletedFileLog).count())
        == ledger_before
    ), "a fresh import must not retract the permanent-deletion ledger"


def test_live_row_wins_over_a_scrapheaped_row_with_the_same_hash(owner_server):
    """Both rows can exist (the old bug made them). A live match is a duplicate."""
    srv, client = owner_server
    data = _png_bytes(color=(15, 240, 90))

    _staging_import(client, [("a.png", data)])
    live_id = _picture_ids(srv)[0]

    # Forge the pre-fix state: a second, soft-deleted row with the same content.
    def _clone_as_deleted(session):
        live = session.get(Picture, live_id)
        clone = Picture(
            file_path=live.file_path,
            pixel_sha=live.pixel_sha,
            size_bytes=live.size_bytes,
            deleted=True,
        )
        session.add(clone)
        session.commit()
        session.refresh(clone)
        return clone.id

    heaped_id = srv.vault.db.run_task(_clone_as_deleted)

    status = _staging_import(client, [("a-again.png", data)])
    assert status["duplicate_count"] == 1, status
    assert status["scrapheaped_count"] == 0, status
    assert status["scrapheaped_picture_ids"] == [], status
    assert _row_count(srv) == 2, "no third row"
    assert _picture_ids(srv, deleted=True) == [heaped_id]


def test_scrapheaped_member_of_a_locked_set_is_still_matched(owner_server):
    """A lock freezes edits and destruction, not the fact that content exists.

    Detection must not consult locks: hiding the match would put the re-imported
    copy back on disk, which is the exact doubling this change exists to stop.
    """
    srv, client = owner_server
    data = _png_bytes(color=(60, 20, 180))

    _staging_import(client, [("a.png", data)])
    original_id = _picture_ids(srv)[0]
    _scrapheap(client, original_id)

    def _lock_set_around(session, picture_id):
        picture_set = PictureSet(name="frozen")
        session.add(picture_set)
        session.commit()
        session.refresh(picture_set)
        session.add(PictureSetMember(set_id=picture_set.id, picture_id=picture_id))
        picture_set.locked = True
        session.add(picture_set)
        session.commit()
        return picture_set.id

    srv.vault.db.run_task(_lock_set_around, original_id)

    status = _staging_import(client, [("a-again.png", data)])
    assert status["scrapheaped_count"] == 1, status
    assert status["scrapheaped_picture_ids"] == [original_id], status
    assert _row_count(srv) == 1


def test_scrapheaped_stack_member_refolds_when_the_import_restores_it(owner_server):
    """A stacked match is re-folded into its stack ordering by the restore."""
    srv, client = owner_server
    leader = _png_bytes(color=(5, 5, 5))
    member = _png_bytes(color=(6, 6, 6))

    _staging_import(client, [("leader.png", leader), ("member.png", member)])

    leader_id, member_id = _picture_ids(srv)
    r = client.post(f"{API}/stacks", json={"picture_ids": [leader_id, member_id]})
    assert r.status_code == 200, r.text
    stack_id = srv.vault.db.run_task(lambda s: s.get(Picture, leader_id).stack_id)
    assert stack_id is not None
    _scrapheap(client, member_id)

    status = _staging_import(client, [("member-again.png", member)])
    assert status["scrapheaped_count"] == 1, status
    assert status["scrapheaped_picture_ids"] == [member_id], status
    assert _row_count(srv) == 2, "no third row inside the stack"
    assert _picture_ids(srv, deleted=False) == [leader_id, member_id]

    positions = srv.vault.db.run_task(
        lambda s: {
            int(p.id): p.stack_position
            for p in s.exec(select(Picture).where(Picture.stack_id == stack_id)).all()
        }
    )
    assert set(positions) == {leader_id, member_id}
    assert sorted(positions.values()) == [0, 1], (
        f"restore must re-fold the member into the stack ordering: {positions}"
    )


# ---------------------------------------------------------------------------
# The restore is the shipped one: recorded, and undoable
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("importer", ["staging", "one_shot"])
def test_import_restore_is_one_undoable_operation(owner_server, importer):
    """Undoing the import's restore puts the picture back in the Scrapheap."""
    srv, client = owner_server
    run_import = _staging_import if importer == "staging" else _one_shot_import
    data = _png_bytes(color=(33, 99, 200))

    run_import(client, [("a.png", data)])
    original_id = _picture_ids(srv)[0]
    _scrapheap(client, original_id)

    run_import(client, [("a-again.png", data)])
    assert _picture_ids(srv, deleted=False) == [original_id]

    r = client.get(
        f"{API}/operations", params={"op_type": "pictures.scrapheap.restore"}
    )
    assert r.status_code == 200, r.text
    assert [op["target_ids"] for op in r.json()] == [[original_id]], r.json()

    r = client.post(f"{API}/operations/undo")
    assert r.status_code == 200, r.text
    assert _picture_ids(srv, deleted=True) == [original_id]


def test_one_shot_restore_leaves_the_picture_as_it_was(owner_server):
    """A restored match does not join the import's project: it comes back as it
    was, as on the staging path (it may sit in a locked set)."""
    srv, client = owner_server
    data = _png_bytes(color=(150, 10, 220))

    _one_shot_import(client, [("a.png", data)])
    original_id = _picture_ids(srv)[0]
    _scrapheap(client, original_id)

    r = client.post(f"{API}/projects", json={"name": "restored-into"})
    assert r.status_code == 200, r.text
    project_id = r.json()["id"]

    r = client.post(
        f"{API}/pictures/import",
        files=[("file", ("a-again.png", data, "image/png"))],
        data={"project_id": str(project_id)},
    )
    assert r.status_code == 200, r.text
    status = _wait_for_import_task(client, r.json()["task_id"])
    assert status["scrapheaped_picture_ids"] == [original_id], status
    assert _picture_ids(srv, deleted=False) == [original_id]

    members = srv.vault.db.run_task(
        lambda s: list(
            s.exec(
                select(PictureProjectMember.picture_id).where(
                    PictureProjectMember.project_id == project_id
                )
            ).all()
        )
    )
    assert members == []


def test_restore_reports_only_the_pictures_it_restored(owner_server):
    """A match purged before the restore lands is not reported as restored."""
    srv, client = owner_server
    _staging_import(
        client, [("a.png", _png_bytes((1, 1, 200))), ("b.png", _png_bytes((2, 2, 201)))]
    )
    heaped_id, purged_id = _picture_ids(srv)
    _scrapheap(client, heaped_id)
    _scrapheap(client, purged_id)
    _purge_forever(client, [purged_id])

    restored = scrapheap_service.restore_pictures(srv.vault, [heaped_id, purged_id])
    assert restored == [heaped_id]


# ---------------------------------------------------------------------------
# Authz: import status is owner data, not a progress counter
#
# Both status routes were declared ANY_TOKEN on the grounds that they return
# "progress/stage/counts only". They do not: the completed payloads carry
# `results[].picture_id`, `results[].file` (the vault-relative filename) and
# `scrapheaped_picture_ids`, for pictures anywhere in the vault. A resource-
# scoped READ token that is refused a picture's thumbnail was handed that same
# picture's id and filename here. Both are now OWNER_ONLY at the gate.
#
# Both directions, on both entry points a share token has (the Authorization
# header and the ?token= query parameter), because a gate that covered one is a
# hole rather than a policy. The owner side is asserted on a REAL completed task
# so this cannot pass by returning 404 to everyone.
# ---------------------------------------------------------------------------


def _scoped_read_token(client, srv, picture_id) -> str:
    """A READ token scoped to a picture set holding exactly *picture_id*."""
    r = client.post(f"{API}/picture_sets", json={"name": "shared-with-a-guest"})
    assert r.status_code == 200, r.text
    set_id = r.json()["picture_set"]["id"]

    def add_member(session):
        session.add(PictureSetMember(set_id=set_id, picture_id=picture_id))
        session.commit()

    srv.vault.db.run_task(add_member)
    r = client.post(
        f"{API}/users/me/token",
        json={
            "description": "share",
            "scope": "READ",
            "resource_type": "picture_set",
            "resource_id": set_id,
        },
    )
    assert r.status_code == 200, r.text
    return r.json()["token"]


def test_import_status_is_owner_only_and_leaks_no_out_of_scope_ids(owner_server):
    """Out-of-scope (scoped READ token) → 403; the owner still reads it → 200."""
    srv, owner = owner_server
    r = owner.post(
        f"{API}/pictures/import",
        files=[
            ("file", ("shared.png", _png_bytes((9, 9, 9)), "image/png")),
            ("file", ("private.png", _png_bytes((77, 88, 99)), "image/png")),
        ],
    )
    assert r.status_code == 200, r.text
    task_id = r.json()["task_id"]
    status = _wait_for_import_task(owner, task_id)
    assert status["status"] == "completed", status

    shared_id, private_id = _picture_ids(srv)
    token = _scoped_read_token(owner, srv, shared_id)
    scoped = TestClient(srv.api, raise_server_exceptions=True)

    # The scope is real: the token reaches its own picture and not the other.
    assert (
        scoped.get(
            f"{API}/pictures/{shared_id}/metadata",
            headers={"Authorization": f"Bearer {token}"},
        ).status_code
        == 200
    )
    assert (
        scoped.get(
            f"{API}/pictures/{private_id}/metadata",
            headers={"Authorization": f"Bearer {token}"},
        ).status_code
        == 403
    )

    # ...so it must not read the import receipt naming that same picture, on
    # either entry point a share token has.
    status_url = f"{API}/pictures/import/status"
    by_header = scoped.get(
        status_url,
        params={"task_id": task_id},
        headers={"Authorization": f"Bearer {token}"},
    )
    by_query = scoped.get(status_url, params={"task_id": task_id, "token": token})
    for r in (by_header, by_query):
        assert r.status_code == 403, (
            f"a scoped READ token must not read import status, got "
            f"{r.status_code}: {r.text}"
        )
        assert str(private_id) not in r.text

    # The owner is not over-blocked, and the payload really is per-object data.
    r = owner.get(f"{API}/pictures/import/status", params={"task_id": task_id})
    assert r.status_code == 200, r.text
    body = r.json()
    assert {entry["picture_id"] for entry in body["results"]} == {
        shared_id,
        private_id,
    }, body
    assert all(entry.get("file") for entry in body["results"]), body


def test_staging_status_is_owner_only_and_the_owner_still_polls_it(owner_server):
    """Same contract on the async staging sibling, both directions."""
    srv, owner = owner_server
    staging_id = owner.post(f"{API}/pictures/import/staging", json={}).json()[
        "staging_id"
    ]
    r = owner.post(
        f"{API}/pictures/import/staging/{staging_id}/files",
        files=[("file", ("a.png", _png_bytes((5, 6, 7)), "image/png"))],
    )
    assert r.status_code == 200, r.text
    assert owner.post(f"{API}/pictures/import/staging/{staging_id}/commit").status_code
    _wait_for_stage(owner, staging_id, target=("completed",))

    picture_id = _picture_ids(srv)[0]
    token = _scoped_read_token(owner, srv, picture_id)
    scoped = TestClient(srv.api, raise_server_exceptions=True)
    url = f"{API}/pictures/import/staging/{staging_id}/status"

    r = scoped.get(url, headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 403, r.text
    r = scoped.get(url, params={"token": token})
    assert r.status_code == 403, r.text

    # The owner is not over-blocked: the same poll the import UI runs still works.
    r = owner.get(url)
    assert r.status_code == 200, r.text
    assert r.json()["stage"] == "completed", r.json()


# ---------------------------------------------------------------------------
# Sampled SHA is a candidate key, never final file identity
# ---------------------------------------------------------------------------


def test_one_shot_same_size_sampled_collision_imports_both(owner_server, monkeypatch):
    srv, client = owner_server
    first = _bmp_bytes((1, 2, 3))
    second = _bmp_bytes((4, 5, 6))
    assert len(first) == len(second)
    monkeypatch.setattr(
        ImageUtils,
        "calculate_hash_from_bytes",
        staticmethod(lambda _data: "forced-sampled-collision"),
    )

    status = _one_shot_import(client, [("a.bmp", first), ("b.bmp", second)])

    assert status["imported_count"] == 2, status
    assert status["duplicate_count"] == 0, status
    assert _row_count(srv) == 2


def test_one_shot_different_size_sampled_collision_imports_both(
    owner_server, monkeypatch
):
    srv, client = owner_server
    first = _bmp_bytes((7, 8, 9), (48, 48))
    second = _bmp_bytes((7, 8, 9), (49, 48))
    assert len(first) != len(second)
    monkeypatch.setattr(
        ImageUtils,
        "calculate_hash_from_bytes",
        staticmethod(lambda _data: "forced-sampled-collision"),
    )

    status = _one_shot_import(client, [("a.bmp", first), ("b.bmp", second)])

    assert status["imported_count"] == 2, status
    assert status["duplicate_count"] == 0, status
    assert _row_count(srv) == 2


def test_full_hash_mismatch_does_not_restore_from_the_scrapheap(
    owner_server, monkeypatch
):
    srv, client = owner_server
    old = _bmp_bytes((10, 20, 30))
    different = _bmp_bytes((30, 20, 10))
    assert len(old) == len(different)
    monkeypatch.setattr(
        ImageUtils,
        "calculate_hash_from_bytes",
        staticmethod(lambda _data: "forced-sampled-collision"),
    )

    assert _one_shot_import(client, [("old.bmp", old)])["imported_count"] == 1
    _scrapheap(client, _picture_ids(srv)[0])
    status = _one_shot_import(client, [("different.bmp", different)])

    assert status["imported_count"] == 1, status
    assert status["scrapheaped_count"] == 0, status
    assert status["scrapheaped_picture_ids"] == [], status
    assert _row_count(srv) == 2


def test_staging_and_comfy_batches_keep_sampled_collisions_distinct(
    owner_server, monkeypatch
):
    srv, client = owner_server
    first = _bmp_bytes((40, 50, 60))
    second = _bmp_bytes((60, 50, 40))
    assert len(first) == len(second)
    monkeypatch.setattr(
        ImageUtils,
        "calculate_hash_from_file_path",
        staticmethod(lambda _path: "forced-staging-collision"),
    )

    status = _staging_import(client, [("a.bmp", first), ("b.bmp", second)])
    assert status["imported_count"] == 2, status
    assert status["duplicate_count"] == 0, status

    monkeypatch.setattr(
        ImageUtils,
        "calculate_hash_from_bytes",
        staticmethod(lambda _data: "forced-comfy-collision"),
    )
    third = _bmp_bytes((70, 80, 90))
    fourth = _bmp_bytes((90, 80, 70))
    new_ids, duplicate_ids = _import_comfyui_outputs(
        srv, [(third, ".bmp"), (fourth, ".bmp")]
    )
    assert len(new_ids) == 2
    assert duplicate_ids == []

    repeated_new, repeated_duplicates = _import_comfyui_outputs(
        srv, [(third, ".bmp"), (fourth, ".bmp")]
    )
    assert repeated_new == []
    assert sorted(repeated_duplicates) == sorted(new_ids)


def test_restore_announces_exactly_the_pictures_it_restored(owner_server):
    """The ``restored`` event names what came back; a no-op restore says nothing."""
    srv, client = owner_server
    _staging_import(client, [("a.png", _png_bytes((3, 3, 202)))])
    heaped_id = _picture_ids(srv)[0]
    _scrapheap(client, heaped_id)

    emitted: list[dict] = []
    real_notify = srv.vault.notify

    def _capture(event_type, data=None):
        if isinstance(data, dict) and data.get("change_kind") == "restored":
            emitted.append(data)
        return real_notify(event_type, data)

    srv.vault.notify = _capture
    try:
        # Restore-all: no ids in the request, the real one in the event.
        r = client.post(f"{API}/pictures/scrapheap/restore")
        assert r.status_code == 200, r.text
        assert [event["picture_ids"] for event in emitted] == [[heaped_id]]

        emitted.clear()
        r = client.post(
            f"{API}/pictures/scrapheap/restore", json={"picture_ids": [heaped_id]}
        )
        assert r.json()["restored_count"] == 0, r.text
        assert emitted == []
    finally:
        srv.vault.notify = real_notify


# ---------------------------------------------------------------------------
# The stored full hash: a re-import confirms without re-reading the library
# ---------------------------------------------------------------------------

# Windows never trusts a stored hash (its st_ctime is the creation time, so the
# guard cannot see an in-place edit whose mtime was put back): every confirm
# there reads the library file, exactly as before the column existed.
_STORED_READS = 1 if os.name == "nt" else 0


def _import_once(path, srv, client, data) -> str:
    """Import *data* by *path* and return ``new`` or ``duplicate``."""
    if path == "comfy":
        new_ids, duplicate_ids = _import_comfyui_outputs(srv, [(data, ".png")])
        return "new" if new_ids else "duplicate" if duplicate_ids else "neither"
    run_import = _staging_import if path == "staging" else _one_shot_import
    status = run_import(client, [("same.png", data)])
    if status["imported_count"] == 1:
        return "new"
    return "duplicate" if status["duplicate_count"] == 1 else "neither"


def _count_library_reads(monkeypatch, library_file):
    """Count full-hash reads of *library_file* (not of staged/incoming files)."""
    reads = []
    real = ImageUtils.calculate_full_hash_from_file_path

    def counting(file_path):
        if os.path.realpath(file_path) == os.path.realpath(library_file):
            reads.append(file_path)
        return real(file_path)

    monkeypatch.setattr(
        ImageUtils, "calculate_full_hash_from_file_path", staticmethod(counting)
    )
    return reads


def _library_file(srv, picture_id) -> str:
    file_path = srv.vault.db.run_task(lambda s: s.get(Picture, picture_id).file_path)
    return ImageUtils.resolve_picture_path(srv.vault.image_root, file_path)


@pytest.mark.parametrize("path", ["staging", "one_shot", "comfy"])
def test_reimport_confirms_from_the_stored_hash(owner_server, monkeypatch, path):
    """New pictures store their hash; a confirm that had to read stores it too."""
    srv, client = owner_server
    data = _png_bytes(color=(17, 171, 71))

    assert _import_once(path, srv, client, data) == "new"
    (picture_id,) = _picture_ids(srv)
    stored = srv.vault.db.run_task(lambda s: s.get(Picture, picture_id))
    assert stored.full_sha == ImageUtils.calculate_full_hash_from_bytes(data)
    assert stored.full_sha_stat

    reads = _count_library_reads(monkeypatch, _library_file(srv, picture_id))
    assert _import_once(path, srv, client, data) == "duplicate"
    assert len(reads) == _STORED_READS, reads

    # A picture from before the column: the confirm reads it once, stores what
    # it learned, and the next re-import reads nothing.
    def forget(session):
        session.exec(update(Picture).values(full_sha=None, full_sha_stat=None))
        session.commit()

    srv.vault.db.run_task(forget)
    reads.clear()
    assert _import_once(path, srv, client, data) == "duplicate"
    assert len(reads) == 1, reads
    reads.clear()
    assert _import_once(path, srv, client, data) == "duplicate"
    assert len(reads) == _STORED_READS, reads
    assert _row_count(srv) == 1


@pytest.mark.skipif(os.name == "nt", reason="the stored hash is off on Windows")
def test_library_file_edited_with_mtime_put_back_is_not_a_duplicate(owner_server):
    """The guard sees an in-place edit that kept size, mtime and inode (ctime)."""
    srv, client = owner_server
    original = _bmp_bytes((120, 10, 10))
    edited = _bmp_bytes((10, 10, 120))
    assert len(original) == len(edited)

    assert _one_shot_import(client, [("a.bmp", original)])["imported_count"] == 1
    (picture_id,) = _picture_ids(srv)
    library_file = _library_file(srv, picture_id)
    stored = srv.vault.db.run_task(lambda s: s.get(Picture, picture_id))
    assert stored.full_sha == ImageUtils.calculate_full_hash_from_bytes(original)

    before = os.stat(library_file)
    with open(library_file, "r+b") as handle:
        handle.write(edited)
    os.utime(library_file, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = os.stat(library_file)
    assert (after.st_size, after.st_mtime_ns, after.st_ino) == (
        before.st_size,
        before.st_mtime_ns,
        before.st_ino,
    )
    # ctime is the only field left to notice the edit; without this the test
    # could pass on a clock that never ticked.
    assert after.st_ctime_ns != before.st_ctime_ns

    # The library no longer holds the original bytes, so they are new again.
    status = _one_shot_import(client, [("a-again.bmp", original)])
    assert status["imported_count"] == 1, status
    assert status["duplicate_count"] == 0, status
    assert _row_count(srv) == 2


def test_missing_library_file_with_a_stored_hash_is_not_a_match(owner_server):
    """A stored hash never stands in for a file that is gone."""
    srv, client = owner_server
    data = _png_bytes(color=(201, 13, 99))

    assert _one_shot_import(client, [("a.png", data)])["imported_count"] == 1
    (picture_id,) = _picture_ids(srv)
    assert srv.vault.db.run_task(lambda s: s.get(Picture, picture_id).full_sha)
    os.remove(_library_file(srv, picture_id))

    status = _one_shot_import(client, [("a-again.png", data)])
    assert status["imported_count"] == 1, status
    assert status["duplicate_count"] == 0, status


def test_coarse_timestamps_never_trust_a_stored_hash():
    """FAT/exFAT-style whole-millisecond clocks fall back to reading the file."""
    fine = 1_700_000_000_123_456_789
    coarse = 1_700_000_000_120_000_000
    assert _has_fine_timestamps(SimpleNamespace(st_mtime_ns=fine, st_ctime_ns=fine))
    assert not _has_fine_timestamps(
        SimpleNamespace(st_mtime_ns=coarse, st_ctime_ns=fine)
    )
    assert not _has_fine_timestamps(
        SimpleNamespace(st_mtime_ns=fine, st_ctime_ns=coarse)
    )


# ---------------------------------------------------------------------------
# The library scan indexes a written file before the import saves its row
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["staging", "one_shot", "comfy"])
def test_file_the_scan_indexed_first_keeps_one_row(owner_server, monkeypatch, path):
    """An import writes the file, then saves the row; the root scan can land
    in between. The import must adopt the scan's row, not add a second one."""
    srv, client = owner_server
    data = _png_bytes(color=(66, 133, 199))
    builder = (
        "create_picture_from_file" if path == "staging" else "create_picture_from_bytes"
    )
    real = getattr(ImageUtils, builder)
    scanned: list[int] = []

    def scan_gets_there_first(*args, **kwargs):
        picture = real(*args, **kwargs)

        def index(session):
            row = Picture(
                file_path=picture.file_path,
                pixel_sha=picture.pixel_sha,
                size_bytes=picture.size_bytes,
            )
            session.add(row)
            session.commit()
            return row.id

        scanned.append(srv.vault.db.run_task(index))
        return picture

    monkeypatch.setattr(ImageUtils, builder, staticmethod(scan_gets_there_first))

    if path == "comfy":
        new_ids, _duplicates = _import_comfyui_outputs(srv, [(data, ".png")])
        assert new_ids == scanned
    else:
        run_import = _staging_import if path == "staging" else _one_shot_import
        status = run_import(client, [("a.png", data)])
        assert status["imported_count"] == 1, status

    assert _picture_ids(srv) == scanned, "one file, one row: the scan's"
    stored = srv.vault.db.run_task(lambda s: s.get(Picture, scanned[0]))
    assert stored.full_sha == ImageUtils.calculate_full_hash_from_bytes(data)


@pytest.mark.parametrize("tagger_adds", [False, True], ids=["captions", "and-tagger"])
def test_adopted_row_takes_the_staged_sidecar_captions(
    owner_server, monkeypatch, tagger_adds
):
    """The scan's row has the pending sentinel but cannot see a sidecar that
    sits in staging; adopting it must give it the captions instead, and keep
    the sentinel only when the tagger also runs on captioned pictures."""
    srv, client = owner_server
    srv.vault._planner_work_finders.pop(TaskType.TAGGER, None)
    srv.vault._work_planner.detach_finders((TaskType.TAGGER,))
    set_caption_sync(srv.vault.db, sync_tags=True, tagger_adds_to_captions=tagger_adds)
    real = ImageUtils.create_picture_from_file
    scanned: list[int] = []

    def scan_gets_there_first(*args, **kwargs):
        picture = real(*args, **kwargs)

        def index(session):
            row = Picture(
                file_path=picture.file_path,
                pixel_sha=picture.pixel_sha,
                size_bytes=picture.size_bytes,
            )
            session.add(row)
            session.flush()
            session.add(Tag(picture_id=row.id, tag=TAG_PENDING_SENTINEL))
            session.commit()
            return row.id

        scanned.append(srv.vault.db.run_task(index))
        return picture

    monkeypatch.setattr(
        ImageUtils, "create_picture_from_file", staticmethod(scan_gets_there_first)
    )
    status = _staging_import(
        client,
        [("a.png", _png_bytes(color=(12, 34, 56))), ("a.txt", b"hat, sky")],
    )
    assert status["imported_count"] == 1, status
    assert _picture_ids(srv) == scanned

    tags = srv.vault.db.run_task(
        lambda s: {
            row.tag: row.source
            for row in s.exec(select(Tag).where(Tag.picture_id == scanned[0]))
        }
    )
    expected = {"hat": "human", "sky": "human"}
    if tagger_adds:
        expected[TAG_PENDING_SENTINEL] = None
    assert tags == expected, tags
    stored = srv.vault.db.run_task(lambda s: s.get(Picture, scanned[0]))
    assert stored.original_file_name == "a.png"


def _tags_of(srv, picture_ids):
    def read(session):
        return {
            pid: set(session.exec(select(Tag.tag).where(Tag.picture_id == pid)))
            for pid in picture_ids
        }

    return srv.vault.db.run_task(read)


def _lock_in_a_set(session, picture_id):
    picture_set = PictureSet(name="frozen", locked=True)
    session.add(picture_set)
    session.flush()
    session.add(PictureSetMember(set_id=picture_set.id, picture_id=picture_id))


@pytest.mark.parametrize("path", ["staging", "one_shot"])
def test_an_import_leaves_the_tags_of_a_locked_adopted_row_alone(
    owner_server, monkeypatch, path
):
    """A locked set freezes its pictures' tags, the pending sentinel included,
    so a caption does not reach a scan's row that is in one; the other adopted
    row still takes its caption."""
    srv, client = owner_server
    set_caption_sync(srv.vault.db, sync_tags=True)
    builder = (
        "create_picture_from_file" if path == "staging" else "create_picture_from_bytes"
    )
    real = getattr(ImageUtils, builder)
    scanned: list[int] = []
    locked: list[int] = []

    def scan_gets_there_first(*args, **kwargs):
        picture = real(*args, **kwargs)

        def index(session):
            row = Picture(
                file_path=picture.file_path,
                pixel_sha=picture.pixel_sha,
                size_bytes=picture.size_bytes,
            )
            session.add(row)
            session.flush()
            session.add(Tag(picture_id=row.id, tag=TAG_PENDING_SENTINEL))
            if not locked:
                _lock_in_a_set(session, row.id)
                locked.append(row.id)
            session.commit()
            return row.id

        scanned.append(srv.vault.db.run_task(index))
        return picture

    monkeypatch.setattr(ImageUtils, builder, staticmethod(scan_gets_there_first))
    run_import = _staging_import if path == "staging" else _one_shot_import
    status = run_import(
        client,
        [
            ("a.png", _png_bytes(color=(12, 34, 56))),
            ("a.txt", b"hat, sky"),
            ("b.png", _png_bytes(color=(65, 43, 21))),
            ("b.txt", b"hat, sky"),
        ],
    )
    assert status["imported_count"] == 2, status
    assert sorted(_picture_ids(srv)) == sorted(scanned)

    tags = _tags_of(srv, scanned)
    (frozen,) = locked
    (unlocked,) = set(scanned) - {frozen}
    assert tags[frozen] == {TAG_PENDING_SENTINEL}, tags
    assert tags[unlocked] == {"hat", "sky"}, tags


def test_a_duplicate_upload_leaves_the_tags_of_a_locked_picture_alone(owner_server):
    """A duplicate's caption replaces the picture's tags, unless a locked set
    freezes them."""
    srv, client = owner_server
    set_caption_sync(srv.vault.db, sync_tags=True)
    frozen_png = _png_bytes(color=(10, 200, 30))
    unlocked_png = _png_bytes(color=(200, 10, 30))
    frozen = _one_shot_import(client, [("frozen.png", frozen_png)])["results"][0][
        "picture_id"
    ]
    unlocked = _one_shot_import(client, [("unlocked.png", unlocked_png)])["results"][0][
        "picture_id"
    ]

    def tag_both_and_lock_one(session):
        session.add(Tag(picture_id=frozen, tag="legacy"))
        session.add(Tag(picture_id=unlocked, tag="legacy"))
        _lock_in_a_set(session, frozen)
        session.commit()

    srv.vault.db.run_task(tag_both_and_lock_one)
    before = _tags_of(srv, [frozen])[frozen]
    assert "legacy" in before

    status = _one_shot_import(
        client,
        [
            ("frozen.png", frozen_png),
            ("frozen.txt", b"hat, sky"),
            ("unlocked.png", unlocked_png),
            ("unlocked.txt", b"hat, sky"),
        ],
    )
    assert status["duplicate_count"] == 2, status

    tags = _tags_of(srv, [frozen, unlocked])
    assert tags[frozen] == before, tags
    assert tags[unlocked] == {"hat", "sky"}, tags


@pytest.mark.parametrize("path", ["staging", "one_shot"])
def test_adopted_row_that_already_has_its_captions_is_rehashed(
    owner_server, monkeypatch, path
):
    """When the scan's row already carries every caption tag, adopting it
    removes only the pending sentinel. The sentinel is hashed, so the stored
    hash must not keep describing the row with it."""
    srv, client = owner_server
    # A background pass that writes the picture would rehash it and hide the
    # import's own write, so none runs. Face extraction stays registered, or
    # the import is refused, but finds nothing.
    finders = [
        task_type
        for task_type in srv.vault._planner_work_finders
        if task_type != TaskType.FACE_EXTRACTION
    ]
    srv.vault._work_planner.detach_finders(finders)
    for task_type in finders:
        srv.vault._planner_work_finders.pop(task_type)
    monkeypatch.setattr(MissingFaceExtractionFinder, "find_task", lambda self: None)
    set_caption_sync(srv.vault.db, sync_tags=True, tagger_adds_to_captions=False)
    builder = (
        "create_picture_from_file" if path == "staging" else "create_picture_from_bytes"
    )
    real = getattr(ImageUtils, builder)
    scanned: list[int] = []

    def scan_gets_there_first(*args, **kwargs):
        picture = real(*args, **kwargs)

        def index(session):
            # The scan stamps the import time, as the library scan does.
            row = Picture(
                file_path=picture.file_path,
                pixel_sha=picture.pixel_sha,
                size_bytes=picture.size_bytes,
                imported_at=datetime.now(timezone.utc),
            )
            session.add(row)
            session.flush()
            for tag in (TAG_PENDING_SENTINEL, "hat", "sky"):
                session.add(Tag(picture_id=row.id, tag=tag))
            session.commit()
            return row.id

        scanned.append(srv.vault.db.run_task(index))
        return picture

    monkeypatch.setattr(ImageUtils, builder, staticmethod(scan_gets_there_first))
    run_import = _staging_import if path == "staging" else _one_shot_import
    status = run_import(
        client,
        [("a.png", _png_bytes(color=(21, 43, 65))), ("a.txt", b"hat, sky")],
    )
    assert status["imported_count"] == 1, status
    assert _picture_ids(srv) == scanned

    def _read(session):
        tags = set(session.exec(select(Tag.tag).where(Tag.picture_id == scanned[0])))
        stored = session.get(Picture, scanned[0]).metadata_hash
        return tags, stored, _compute_picture_metadata_hash(session, scanned[0])

    tags, stored, current = srv.vault.db.run_task(_read)
    assert tags == {"hat", "sky"}, tags
    assert stored in (None, current), "the stored hash still counts the sentinel"


def test_staged_import_saves_its_rows_in_batches(owner_server, monkeypatch):
    """Rows are saved while the import runs, so none waits out the scan's
    settle window; the last partial batch is saved too."""
    srv, client = owner_server
    monkeypatch.setattr(picture_import_task, "_INSERT_BATCH", 2)
    real = import_dedup_service.insert_or_adopt_in_session
    batch_sizes: list[int] = []

    def counting(session, pictures):
        batch_sizes.append(len(pictures))
        return real(session, pictures)

    monkeypatch.setattr(import_dedup_service, "insert_or_adopt_in_session", counting)

    files = [(f"{i}.png", _png_bytes(color=(i, 2 * i, 3 * i))) for i in range(1, 6)]
    status = _staging_import(client, files)

    assert status["imported_count"] == 5, status
    assert batch_sizes == [2, 2, 1], batch_sizes
    assert len(_picture_ids(srv)) == 5


# ---------------------------------------------------------------------------
# A failed save leaves no file in the library
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["staging", "one_shot", "comfy", "plugin"])
def test_a_failed_save_removes_the_files_it_wrote(owner_server, monkeypatch, path):
    """The import writes each new file before saving its row. When the save
    fails the files go too, or the library scan indexes them as pictures; a
    file the scan indexed first is the scan's picture and stays."""
    srv, client = owner_server
    writer = (
        "create_picture_from_file" if path == "staging" else "create_picture_from_bytes"
    )
    real = getattr(ImageUtils, writer)
    written: list[str] = []
    scanned: list[int] = []

    def write_and_index_the_first(*args, **kwargs):
        picture = real(*args, **kwargs)
        written.append(picture.file_path)
        if len(written) == 1:

            def index(session):
                row = Picture(
                    file_path=picture.file_path,
                    pixel_sha=picture.pixel_sha,
                    size_bytes=picture.size_bytes,
                )
                session.add(row)
                session.commit()
                return row.id

            scanned.append(srv.vault.db.run_task(index))
        return picture

    real_insert = import_dedup_service.insert_or_adopt_in_session

    def insert_then_fail(session, pictures):
        real_insert(session, pictures)
        raise RuntimeError("test-insert-failure")

    monkeypatch.setattr(ImageUtils, writer, staticmethod(write_and_index_the_first))
    monkeypatch.setattr(
        import_dedup_service, "insert_or_adopt_in_session", insert_then_fail
    )

    files = [("a.png", _png_bytes((1, 2, 3))), ("b.png", _png_bytes((4, 5, 6)))]
    if path == "staging":
        status = _staging_import(client, files, target=("completed", "failed"))
        assert status["stage"] == "failed", status
    elif path == "one_shot":
        status = _one_shot_import(client, files)
        assert status["status"] == "failed", status
    else:
        if path == "plugin":
            # The plugin import saves its own rows: they fail at the tag each
            # new picture gets.
            def tag_then_fail(**_kwargs):
                raise RuntimeError("test-insert-failure")

            monkeypatch.setattr(plugin_service, "Tag", tag_then_fail)
        run = (
            _import_comfyui_outputs
            if path == "comfy"
            else plugin_service._import_output_images
        )
        with pytest.raises(RuntimeError, match="test-insert-failure"):
            run(srv, [(data, ".png") for _name, data in files])

    assert _picture_ids(srv) == scanned
    root = srv.vault.image_root
    on_disk = {
        file_path: (
            os.path.exists(ImageUtils.resolve_picture_path(root, file_path)),
            os.path.exists(ImageUtils.get_thumbnail_path(root, file_path)),
        )
        for file_path in written
    }
    assert on_disk == {written[0]: (True, True), written[1]: (False, False)}


def test_a_comfy_output_that_cannot_be_stored_leaves_the_others_in(
    owner_server, monkeypatch
):
    """An output that cannot be stored is left out of the run's import; the
    outputs around it still become pictures, so no file the import wrote is
    left in the library without a row."""
    srv, _client = owner_server
    real = ImageUtils.create_picture_from_bytes
    written: list[str] = []

    def record(*args, **kwargs):
        picture = real(*args, **kwargs)
        written.append(picture.file_path)
        return picture

    monkeypatch.setattr(ImageUtils, "create_picture_from_bytes", staticmethod(record))

    new_ids, duplicate_ids = _import_comfyui_outputs(
        srv,
        [
            (_png_bytes((7, 8, 9)), ".png"),
            (b"not a picture", ".png"),
            (_png_bytes((10, 11, 12)), ".png"),
        ],
    )

    assert duplicate_ids == []
    assert len(written) == 2
    saved = srv.vault.db.run_immediate_read_task(
        lambda session: [session.get(Picture, pid).file_path for pid in new_ids]
    )
    assert sorted(saved) == sorted(written)


def test_a_failed_plugin_run_removes_the_edit_it_wrote_beside_the_original(
    owner_server, tmp_path
):
    """A reference-folder picture's edit is written beside it. When a later
    output of the run cannot be stored the run fails, and the edit already
    written goes too; the original stays."""
    srv, _client = owner_server
    (tmp_path / "cat.png").write_bytes(_png_bytes((1, 2, 3)))

    with pytest.raises(ValueError):
        plugin_service._import_output_images(
            srv,
            [(_png_bytes((7, 8, 9)), ".png"), (b"not a picture", ".png")],
            output_dirs=[str(tmp_path), str(tmp_path)],
            source_file_names=["cat", "cat"],
        )

    assert os.listdir(tmp_path) == ["cat.png"]
    assert _row_count(srv) == 0


# ---------------------------------------------------------------------------
# What an import leaves behind for the background workers
# ---------------------------------------------------------------------------


def test_one_shot_import_leaves_no_face_watcher_behind(owner_server, monkeypatch):
    """Nothing waits on a new picture's faces, so the import registers no
    watcher for them; one left behind goes only when an extraction reports
    that picture. The import still builds the engine on a vault without one."""
    srv, client = owner_server
    # Registered, or the import is refused; idle, so no extraction reports
    # the new picture.
    monkeypatch.setattr(MissingFaceExtractionFinder, "find_task", lambda self: None)
    assert srv.vault._engine is None

    status = _one_shot_import(client, [("watch.png", _png_bytes((9, 99, 199)))])

    assert status["imported_count"] == 1, status
    assert srv.vault._planner_watchers == {}
    assert srv.vault._engine is not None
