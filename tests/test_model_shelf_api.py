"""The model shelf's read API (shelf plan B5): behaviour and both authz directions.

Environment sharing
-------------------
One ``Server`` per module, built once. The shelf's own data lives in the **hub**
and is written here with plain SQL, which costs microseconds; the expensive part
is the server boot, so it is paid once. Per test, the autouse fixture wipes and
re-seeds the three shelf tables and the vault's ``adapter_attachment`` rows, and
re-mints every credential - so no test can inherit another test's token, and a
negative assertion cannot pass because the credential was dead rather than
because the scope was refused.

The seeded shelf is deliberately shaped around the three decisions B5 had to
make, so a regression in any of them is a failing assertion rather than a
judgement call:

* two adapters **with** a base model and two **without** - a null base model is a
  bulk state (37 % of a measured 91-file folder), so it is carried by the filter
  as an explicit ``UNASSIGNED`` rather than dropped;
* one ``file_kind='unknown'``, which must appear in neither list by default and
  must **never** be returned by ``/checkpoints``;
* one checkpoint with ``sha256`` NULL, which is what a 24 GB file looks like
  before ``MissingCheckpointHashFinder`` has read it: listable, carrying a stable
  ``model.id``, and not addressable by hash.

Both authz directions on every route, per §16.1: the owner cookie 200s (over-
blocking is its own regression) and every scoped/unscoped share token is 403'd by
the gate's ``OWNER_ONLY`` declaration - with an in-scope positive control proving
the refused token is live.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from types import SimpleNamespace
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient
from send2trash import TrashPermissionError
from sqlmodel import Session, delete

from pixlstash import auth
from pixlstash import vault as vault_module
from pixlstash.authz.policy import AccessPolicy
from pixlstash.authz.registry import ROUTE_POLICIES
from pixlstash.database import DBPriority
from pixlstash.db_models.adapter_attachment import AdapterAttachment
from pixlstash.db_models.picture import Picture
from pixlstash.routes import config as config_routes
from pixlstash.routes import model_files as model_files_routes
from pixlstash.routes import model_folders as model_folders_routes
from pixlstash.tasks import model_folder_scan_task
from pixlstash.tasks.base_task import TaskStatus
from pixlstash.tasks.model_folder_scan_finder import (
    ModelFolderScanFinder,
    scanned_folders,
)
from pixlstash.routes import model_shelf as model_shelf_routes
from pixlstash.routes import model_imports as model_imports_routes
from pixlstash.routes.model_imports import (
    model_sample_path_within,
    sample_path_within,
)
from pixlstash.training_plugins.ai_toolkit.adapter import AiToolkitPlugin
from pixlstash.routes.model_shelf import MAX_ATTACHMENTS_PER_MODEL
from pixlstash.services.model_kind_suggestions import (
    loader_offers,
    may_refile_by_name,
)
from pixlstash.server import Server
from pixlstash.services import builtin_caches, builtin_models, comfyui_service
from pixlstash.services import civitai_lookup
from pixlstash.services import model_downloads, model_mover
from pixlstash.services import model_shelf_service, model_workflow_sets
from pixlstash.services import model_folder_scanner, stack_detector
from pixlstash.services.model_folder_scanner import ModelFolderScanner
from pixlstash.utils import reference_folder_validator
from pixlstash.utils.image_processing.image_utils import ImageUtils
from pixlstash.utils.path_utils import JUNCTION_TAG
from pixlstash.services.model_mover import SHELF_IO_LOCK
from pixlstash.services.run_importer import RunImporter
from pixlstash.services import workflow_set_verdicts as verdicts
from pixlstash.services import workflow_templates
from tests.authz_guard import assert_real_route, no_spa_fallback  # noqa: F401
from tests.network_vectors import LAN_IPV4
from tests.utils import (
    bearer_client,
    mint_read_token,
    quiesce_background_work,
    serve_bytes,
    tensor_entry,
    write_adapter,
    write_checkpoint,
    write_safetensors,
)

API = "/api/v1"

# The SPA catch-all answers an unmatched GET with 200, which would make a
# positive assertion vacuous if a path were misspelled.
pytestmark = pytest.mark.usefixtures("no_spa_fallback")

_SHELF_ROUTES = (
    ("GET", "/api/v1/adapters"),
    ("GET", "/api/v1/adapters/{sha256}"),
    ("GET", "/api/v1/checkpoints"),
    ("GET", "/api/v1/models/base-models"),
    ("POST", "/api/v1/models/companions"),
    ("PUT", "/api/v1/models/hidden"),
    ("POST", "/api/v1/models/base-model-lookup"),
    ("GET", "/api/v1/favourites"),
    ("PUT", "/api/v1/favourites"),
    ("GET", "/api/v1/workflow-operations"),
    ("PUT", "/api/v1/workflow-operations/{operation}"),
    ("POST", "/api/v1/workflow-operations/{operation}/steps"),
    ("GET", "/api/v1/models/workflow-sets"),
    ("POST", "/api/v1/models/workflow-sets"),
    ("PATCH", "/api/v1/models/workflow-sets/{set_id}"),
    ("DELETE", "/api/v1/models/workflow-sets/{set_id}"),
    ("POST", "/api/v1/models/workflow-sets/{set_id}/members"),
    ("POST", "/api/v1/models/workflow-sets/{set_id}/members/remove"),
    ("PUT", "/api/v1/models/workflow-sets/{set_id}/declines"),
    ("PUT", "/api/v1/models/workflow-sets/hidden"),
    ("PUT", "/api/v1/models/workflow-sets/verdicts/{combo_key}"),
    ("DELETE", "/api/v1/models/workflow-sets/verdicts/{combo_key}"),
    ("PUT", "/api/v1/models/workflow-sets/verdicts/{combo_key}/members/{model_id}"),
    (
        "DELETE",
        "/api/v1/models/workflow-sets/verdicts/{combo_key}/members/{model_id}",
    ),
)


# Hashes are only ever compared, never interpreted, so a readable stand-in beats
# 64 characters of hex. Padded to full length so nothing accidentally depends on
# the shape.
def _h(name: str) -> str:
    return (name + "0" * 64)[:64]


ADAPTER_WITH_BASE = _h("adapterbase")
ADAPTER_WITH_BASE_2 = _h("adapterbase2")
ADAPTER_NO_BASE = _h("adapternobase")
ADAPTER_NO_BASE_2 = _h("adapternobase2")
UNKNOWN_HASH = _h("unknownfile")
CHECKPOINT_HASHED = _h("checkpointhashed")

# The stack the sorting tests need. Two of the four adapters are one subject's
# run, so "a row never sorts by a number it does not display" is assertable:
# a stacked row must sort by the stack's total size and its newest member's
# date, not by the cover's own.
STACK_ID = 7

# (sha256, file_kind, kind, display_name, filename, base_model, created_at,
#  file_size, file_mtime, stack_position)
#
# Every sortable column is given a *different* order from every other, so a sort
# that silently fell back to id order, or read the wrong column, cannot pass.
_SEED_MODELS = (
    (
        ADAPTER_WITH_BASE,
        "adapter",
        "lora",
        "Alice",
        "alice.safetensors",
        "SDXL 1.0",
        "2026-08-01T00:00:00Z",
        1000,
        11,
        0,
    ),
    (
        ADAPTER_WITH_BASE_2,
        "adapter",
        "lokr",
        "Bob",
        "bob.safetensors",
        "Flux.1 dev",
        "2026-08-02T00:00:00Z",
        5000,
        55,
        None,
    ),
    (
        ADAPTER_NO_BASE,
        "adapter",
        "lora",
        None,
        "sd_xl_noname.safetensors",
        None,
        "2026-08-03T00:00:00Z",
        2000,
        22,
        None,
    ),
    (
        ADAPTER_NO_BASE_2,
        "adapter",
        "lora",
        "Dana",
        "dana.safetensors",
        None,
        "2026-08-04T00:00:00Z",
        3000,
        44,
        1,
    ),
    (
        UNKNOWN_HASH,
        "unknown",
        None,
        None,
        "mystery.safetensors",
        None,
        "2026-08-05T00:00:00Z",
        100,
        5,
        None,
    ),
    (
        CHECKPOINT_HASHED,
        "checkpoint",
        None,
        "Base XL",
        "base_xl.safetensors",
        "SDXL 1.0",
        "2026-08-06T00:00:00Z",
        9000,
        66,
        None,
    ),
    # The one that has no hash yet: a 24 GB file the hash finder has not read.
    (
        None,
        "checkpoint",
        None,
        None,
        "huge_unhashed.safetensors",
        None,
        "2026-08-07T00:00:00Z",
        24000,
        77,
        None,
    ),
)


def _seed_hub(server) -> dict[str, int]:
    """Write the shelf tables from scratch. Returns filename -> model.id."""
    with server.hub.transaction() as conn:
        # Sets first: their members reference `model`, so a set left by one
        # test would block the model wipe (or hide a row from the next test,
        # the hide keyed by a key that is stable across tests).
        conn.execute("DELETE FROM model_workflow_set_member")
        conn.execute("DELETE FROM model_workflow_set_decline")
        conn.execute("DELETE FROM model_workflow_set_seen")
        conn.execute("DELETE FROM model_workflow_set")
        conn.execute("DELETE FROM workflow_set_hidden")
        # Both children of `model` before the parent: foreign keys are on for
        # the hub, so a leftover row aborts the wipe rather than lingering.
        conn.execute("DELETE FROM model_file")
        conn.execute("DELETE FROM model_capability")
        # ComfyUI runs name model ids, and the ids are about to be reissued.
        conn.execute("DELETE FROM comfyui_history_model")
        # The owner's set verdicts are keyed by model ids too. AUTOINCREMENT
        # never reissues one, but a verdict left by one test must not be
        # served to the next.
        conn.execute("DELETE FROM model_set_verdict")
        conn.execute("DELETE FROM model_set_member_verdict")
        # A hide is keyed by a model id too, and must not reach the next test.
        conn.execute("DELETE FROM model_hidden")
        # Favourites are keyed by hash and set key, which every test reuses.
        conn.execute("DELETE FROM favourite")
        # So is each operation's workflow menu.
        conn.execute("DELETE FROM workflow_operation_choice")
        conn.execute("DELETE FROM model")
        conn.execute("DELETE FROM model_folder")
        conn.execute("DELETE FROM adapter_stack")
        conn.execute(
            "INSERT INTO model_folder (id, path, kind, movable, created_at) "
            "VALUES (1, '/models/loras', 'user', 'per_item', '2026-08-09T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO adapter_stack (id, name, created_at) "
            "VALUES (?, 'Alice run', '2026-08-01T00:00:00Z')",
            (STACK_ID,),
        )
        ids: dict[str, int] = {}
        for row in _SEED_MODELS:
            (
                sha,
                file_kind,
                kind,
                display_name,
                filename,
                base_model,
                created_at,
                file_size,
                file_mtime,
                stack_position,
            ) = row
            cursor = conn.execute(
                "INSERT INTO model (file_kind, kind, sha256, display_name, filename, "
                "base_model, provenance, file_size, created_at, stack_id, "
                "stack_position) VALUES (?, ?, ?, ?, ?, ?, 'external', ?, ?, ?, ?)",
                (
                    file_kind,
                    kind,
                    sha,
                    display_name,
                    filename,
                    base_model,
                    file_size,
                    created_at,
                    None if stack_position is None else STACK_ID,
                    stack_position,
                ),
            )
            model_id = int(cursor.lastrowid)
            ids[filename] = model_id
            conn.execute(
                "INSERT INTO model_file (model_id, model_folder_id, relpath, state, "
                "seen_at, file_mtime) VALUES (?, 1, ?, 'present', ?, ?)",
                (model_id, filename, "2026-08-09T00:00:00Z", file_mtime),
            )
    return ids


def _clear_attachments(server) -> None:
    def wipe(session: Session):
        session.exec(delete(AdapterAttachment))
        session.commit()

    server.vault.db.run_task(wipe, priority=DBPriority.IMMEDIATE)


def _attach(server, sha256: str, entity_type: str, entity_id: int) -> None:
    def add(session: Session):
        session.add(
            AdapterAttachment(
                adapter_sha256=sha256, entity_type=entity_type, entity_id=entity_id
            )
        )
        session.commit()

    server.vault.db.run_task(add, priority=DBPriority.IMMEDIATE)


@pytest.fixture(scope="module")
def shelf_env():
    """One Server, one owner login, one character and one set to attach to."""
    tmp = tempfile.TemporaryDirectory()
    config_path = f"{tmp.name}/server-config.json"
    # trusted_proxies lets a test spoof the real client IP through
    # X-Forwarded-For, which is the only way to exercise the LOCAL_OWNER_ONLY
    # locality half. Without the header the in-process peer reads as loopback,
    # so it changes nothing for the other tests.
    with open(config_path, "w") as handle:
        json.dump({"port": 8000, "trusted_proxies": ["testclient"]}, handle)
    server = Server(config_path)
    server.__enter__()
    try:
        owner = TestClient(server.api, raise_server_exceptions=True)
        r = owner.post(
            f"{API}/login",
            json={"username": "owner", "password": "example-owner-password"},
        )
        assert r.status_code == 200, r.text

        r = owner.post(f"{API}/characters", json={"name": "Shelf Character"})
        assert r.status_code in {200, 201}, r.text
        character_id = r.json().get("id") or r.json()["character"]["id"]

        r = owner.post(f"{API}/picture_sets", json={"name": "Shelf Set"})
        assert r.status_code in {200, 201}, r.text
        set_id = r.json()["picture_set"]["id"]

        # Before any test writes a picture: see `quiesce_background_work`.
        quiesce_background_work(server)

        yield SimpleNamespace(
            server=server, owner=owner, character_id=character_id, set_id=set_id
        )
    finally:
        server.__exit__(None, None, None)
        tmp.cleanup()


@pytest.fixture(autouse=True)
def fresh_shelf(shelf_env):
    """Re-seed the shelf and re-mint credentials before every test.

    Identity, not counts: every assertion below names the rows it expects, so
    accumulated state in the shared server cannot make one pass for the wrong
    reason.
    """
    server = shelf_env.server
    shelf_env.model_ids = _seed_hub(server)
    _clear_attachments(server)
    # The seed deletes model_folder rows behind the API's back, so the rowids it
    # frees can come back attached to a different folder. Drop the remembered
    # scans with them, as DELETE /model-folders does on the real path.
    with model_folder_scan_task._scans_lock:
        model_folder_scan_task._scans.clear()
    # The owner session is what every positive control runs on; prove it is live
    # before any refusal is measured against it.
    r = shelf_env.owner.get(f"{API}/adapters")
    assert r.status_code == 200, (
        f"the shared owner session cannot read the shelf ({r.status_code}: "
        f"{r.text}) - every refusal below would prove nothing"
    )
    yield shelf_env


def _names(payload: list[dict]) -> set[str]:
    return {row["filename"] for row in payload}


# ===========================================================================
# Declarations - the registry entry is the route's only authorization
# ===========================================================================


def test_every_shelf_route_is_declared_owner_only():
    """§16.1: the declaration IS the enforcement. A missing entry is a 403 at
    runtime and a red guardrail, so pin the three cells explicitly."""
    for key in _SHELF_ROUTES:
        assert key in ROUTE_POLICIES, f"{key} has no ROUTE_POLICIES entry"
        declared = ROUTE_POLICIES[key]
        assert declared.policy is AccessPolicy.OWNER_ONLY, (
            f"{key} declares {declared.policy}, not OWNER_ONLY"
        )
        assert declared.library_independent is False, (
            f"{key} exempts itself from the library pin; the shelf joins hub "
            "content to the active vault's attachments and must stay pinned"
        )


# ===========================================================================
# The list, and the three decisions B5 had to make
# ===========================================================================


def test_adapters_list_returns_adapters_only(shelf_env):
    r = shelf_env.owner.get(f"{API}/adapters")
    assert r.status_code == 200, r.text
    assert _names(r.json()["adapters"]) == {
        "alice.safetensors",
        "bob.safetensors",
        "sd_xl_noname.safetensors",
        "dana.safetensors",
    }


def test_null_base_model_rows_are_listed_not_dropped(shelf_env):
    """DoD 5: a null base model is a bulk state. It must reach the client as
    ``null`` on a listed row, never as a dropped row or a coerced string."""
    rows = shelf_env.owner.get(f"{API}/adapters").json()["adapters"]
    by_name = {row["filename"]: row for row in rows}
    assert by_name["sd_xl_noname.safetensors"]["base_model"] is None
    assert by_name["dana.safetensors"]["base_model"] is None
    assert by_name["alice.safetensors"]["base_model"] == "SDXL 1.0"


def test_base_model_filter_carries_not_set_as_an_explicit_value(shelf_env):
    """The picker's "Not set" option selects exactly the null rows, and the
    named-value filter excludes them."""
    r = shelf_env.owner.get(f"{API}/adapters", params={"base_model": "UNASSIGNED"})
    assert r.status_code == 200, r.text
    assert _names(r.json()["adapters"]) == {
        "sd_xl_noname.safetensors",
        "dana.safetensors",
    }

    r = shelf_env.owner.get(f"{API}/adapters", params={"base_model": "SDXL 1.0"})
    assert _names(r.json()["adapters"]) == {"alice.safetensors"}


def test_the_family_filter_takes_every_base_model_in_the_family(shelf_env):
    """``base_model_family`` narrows to what fits, not to one spelling: Krea 2
    covers Raw and Turbo, named by the family, its label or a member."""
    ids = shelf_env.model_ids
    with shelf_env.server.hub.transaction() as conn:
        conn.execute(
            "UPDATE model SET base_model = 'Krea 2 Turbo' WHERE id = ?",
            (ids["alice.safetensors"],),
        )
        conn.execute(
            "UPDATE model SET base_model = 'krea 2 RAW' WHERE id = ?",
            (ids["bob.safetensors"],),
        )
    try:
        rows = shelf_env.owner.get(f"{API}/adapters").json()["adapters"]
        labels = {row["filename"]: row["base_model_family_label"] for row in rows}
        assert labels["alice.safetensors"] == labels["bob.safetensors"] == "Krea 2"
        assert labels["dana.safetensors"] is None
        for value in ("krea2", "Krea 2", "Krea 2 Turbo"):
            r = shelf_env.owner.get(
                f"{API}/adapters", params={"base_model_family": value}
            )
            assert r.status_code == 200, r.text
            assert _names(r.json()["adapters"]) == {
                "alice.safetensors",
                "bob.safetensors",
            }, value
        r = shelf_env.owner.get(
            f"{API}/adapters", params={"base_model_family": "not a family"}
        )
        assert r.json()["adapters"] == []
    finally:
        with shelf_env.server.hub.transaction() as conn:
            for name, base in (
                ("alice.safetensors", "SDXL 1.0"),
                ("bob.safetensors", "Flux.1 dev"),
            ):
                conn.execute(
                    "UPDATE model SET base_model = ? WHERE id = ?", (base, ids[name])
                )


def test_base_model_completions_carry_the_shipped_labels_and_the_users_own(
    shelf_env,
):
    """The field completes against both halves, and neither hides the other.

    A fresh install has no recorded base model at all, which is why the shipped
    labels are in the list; a string this machine invented is nowhere in that
    table, which is why the distinct column is in it too. Asserted on identity
    rather than on a count, because the shipped half grows every few months.
    """
    with shelf_env.server.hub.transaction() as conn:
        conn.execute(
            "UPDATE model SET base_model = 'Clementine ZIB 3B' "
            "WHERE filename = 'dana.safetensors'"
        )

    r = shelf_env.owner.get(f"{API}/models/base-models")
    assert r.status_code == 200, r.text
    offered = r.json()["base_models"]

    assert "Clementine ZIB 3B" in offered, (
        "a base model this machine recorded is not offered back; the user's own "
        "vocabulary is half of what makes the field completable"
    )
    assert "SDXL 1.0" in offered, "the shipped labels are missing"
    # `SDXL 1.0` is seeded on two rows AND is a shipped label: neither path may
    # produce a duplicate, or the dropdown offers one value twice.
    assert len(offered) == len(set(offered))
    assert "" not in offered


def test_unknown_is_neither_adapter_nor_checkpoint_by_default(shelf_env):
    """DoD 5: ``unknown`` never renders as a checkpoint. It is absent from both
    lists until it is asked for by name, and ``/checkpoints`` never serves it."""
    adapters = shelf_env.owner.get(f"{API}/adapters").json()["adapters"]
    assert "mystery.safetensors" not in _names(adapters)

    checkpoints = shelf_env.owner.get(f"{API}/checkpoints").json()["checkpoints"]
    assert "mystery.safetensors" not in _names(checkpoints)
    assert all(row["file_kind"] == "checkpoint" for row in checkpoints)

    r = shelf_env.owner.get(f"{API}/adapters", params={"file_kind": "unknown"})
    assert r.status_code == 200, r.text
    assert _names(r.json()["adapters"]) == {"mystery.safetensors"}


def test_the_checkpoint_list_says_which_shelf_its_ids_are_of(shelf_env):
    """A row id means nothing on another PixlStash, so the list names the
    shelf beside it (#1912): one id, made once and the same from then on."""
    first = shelf_env.owner.get(f"{API}/checkpoints").json()["shelf"]
    assert re.fullmatch(r"[0-9a-f]{32}", first), first
    assert shelf_env.owner.get(f"{API}/checkpoints").json()["shelf"] == first
    assert model_shelf_service.shelf_uuid(shelf_env.server.hub) == first
    rows = shelf_env.server.hub.fetchall("SELECT uuid FROM shelf_identity")
    assert [row["uuid"] for row in rows] == [first]


def test_checkpoint_cannot_be_requested_from_the_adapter_block(shelf_env):
    r = shelf_env.owner.get(f"{API}/adapters", params={"file_kind": "checkpoint"})
    assert r.status_code == 400, r.text
    assert "GET /checkpoints" in r.text


def test_the_adapter_block_serves_upscalers(shelf_env):
    # The pack's Upscale Model Loader browses and fetches them through it.
    r = shelf_env.owner.get(f"{API}/adapters", params={"file_kind": "upscaler"})
    assert r.status_code == 200, r.text


def test_unhashed_checkpoint_is_listed_and_addressed_by_id(shelf_env):
    """A checkpoint registers with ``sha256`` NULL. It must still be listable,
    and ``model.id`` (AUTOINCREMENT, never reissued) is its only identifier."""
    rows = shelf_env.owner.get(f"{API}/checkpoints").json()["checkpoints"]
    by_name = {row["filename"]: row for row in rows}
    assert set(by_name) == {"base_xl.safetensors", "huge_unhashed.safetensors"}

    unhashed = by_name["huge_unhashed.safetensors"]
    assert unhashed["sha256"] is None
    assert unhashed["id"] == shelf_env.model_ids["huge_unhashed.safetensors"]
    # The hash worker owes this one a digest; a row that has one is owed nothing.
    assert unhashed["hash_pending"] is True
    assert by_name["base_xl.safetensors"]["hash_pending"] is False


def test_checkpoint_hash_is_not_served_by_the_adapter_detail_route(shelf_env):
    """The blocks stay separate: a hashed checkpoint is a real row, but it is not
    an adapter, and serving it from ``/adapters/{sha256}`` would fold the two."""
    r = shelf_env.owner.get(f"{API}/adapters/{CHECKPOINT_HASHED}")
    assert r.status_code == 404, r.text
    assert "checkpoint" in r.text


def test_adapter_detail_carries_locations(shelf_env):
    r = shelf_env.owner.get(f"{API}/adapters/{ADAPTER_WITH_BASE}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["filename"] == "alice.safetensors"
    assert body["locations"] == [
        {
            "folder_id": 1,
            "folder_path": "/models/loras",
            "relpath": "alice.safetensors",
            "state": "present",
            "file_mtime": 11,
        }
    ]
    # An unknown is hashed on sight, so it is addressable here too.
    assert shelf_env.owner.get(f"{API}/adapters/{UNKNOWN_HASH}").status_code == 200


def test_search_escapes_sqlite_like_wildcards(shelf_env):
    """``sd_xl`` must not also match ``sdaxl``: an unescaped ``_`` is a wildcard."""
    r = shelf_env.owner.get(f"{API}/adapters", params={"q": "sd_xl"})
    assert _names(r.json()["adapters"]) == {"sd_xl_noname.safetensors"}
    r = shelf_env.owner.get(f"{API}/adapters", params={"q": "sdaxl"})
    assert r.json()["adapters"] == []


# ===========================================================================
# The cross-database filter - hub query + vault query, joined in Python
# ===========================================================================


def test_character_and_set_filters_read_the_vault_attachment_table(shelf_env):
    server = shelf_env.server
    _attach(server, ADAPTER_WITH_BASE, "character", shelf_env.character_id)
    _attach(server, ADAPTER_NO_BASE, "set", shelf_env.set_id)

    r = shelf_env.owner.get(
        f"{API}/adapters", params={"character_id": shelf_env.character_id}
    )
    assert r.status_code == 200, r.text
    assert _names(r.json()["adapters"]) == {"alice.safetensors"}

    r = shelf_env.owner.get(f"{API}/adapters", params={"set_id": shelf_env.set_id})
    assert _names(r.json()["adapters"]) == {"sd_xl_noname.safetensors"}

    # And an entity with nothing attached filters to empty rather than to all.
    r = shelf_env.owner.get(f"{API}/adapters", params={"character_id": 999999})
    assert r.json()["adapters"] == []


def test_attachments_are_returned_on_the_list_not_one_row_at_a_time(shelf_env):
    """The shelf shows who uses a LoRA. Serving that on the list is what keeps
    F3 from issuing one detail request per row."""
    _attach(shelf_env.server, ADAPTER_WITH_BASE, "character", shelf_env.character_id)
    rows = shelf_env.owner.get(f"{API}/adapters").json()["adapters"]
    by_name = {row["filename"]: row for row in rows}
    assert by_name["alice.safetensors"]["attachments"] == [
        {"entity_type": "character", "entity_id": shelf_env.character_id}
    ]
    assert by_name["dana.safetensors"]["attachments"] == []


def test_the_shelf_lists_answer_while_the_vault_writer_is_held(shelf_env):
    """The Models tab's vault reads do not queue on the writer (#3230).

    A library still being tagged keeps the writer busy, and the tab's list
    requests waiting behind it ran past the client's 60 s timeout.
    """
    server = shelf_env.server
    _attach(server, ADAPTER_WITH_BASE, "character", shelf_env.character_id)
    release_writer = threading.Event()
    writer_started = threading.Event()

    def long_low_slice(_session):
        writer_started.set()
        assert release_writer.wait(timeout=20)

    writer = server.vault.db.submit_task(long_low_slice, priority=DBPriority.LOW)
    executor = ThreadPoolExecutor(max_workers=3)
    try:
        assert writer_started.wait(timeout=20)
        listed = executor.submit(shelf_env.owner.get, f"{API}/adapters")
        filtered = executor.submit(
            shelf_env.owner.get,
            f"{API}/adapters",
            params={"character_id": shelf_env.character_id},
        )
        checkpoints = executor.submit(shelf_env.owner.get, f"{API}/checkpoints")
        rows = {r["filename"]: r for r in listed.result(timeout=5).json()["adapters"]}
        assert rows["alice.safetensors"]["attachments"] == [
            {"entity_type": "character", "entity_id": shelf_env.character_id}
        ]
        assert rows["alice.safetensors"]["trigger_words"] == ["Shelf Character"]
        r = filtered.result(timeout=5)
        assert _names(r.json()["adapters"]) == {"alice.safetensors"}
        assert checkpoints.result(timeout=5).status_code == 200
        assert writer.done() is False
    finally:
        release_writer.set()
        executor.shutdown(wait=True)
        writer.result(timeout=5)


def test_character_and_set_filters_are_mutually_exclusive(shelf_env):
    r = shelf_env.owner.get(
        f"{API}/adapters",
        params={"character_id": shelf_env.character_id, "set_id": shelf_env.set_id},
    )
    assert r.status_code == 400, r.text


# ===========================================================================
# Authorization - both directions, on every route
# ===========================================================================


def _shelf_paths() -> list[str]:
    """Every OWNER_ONLY shelf GET.

    One list, three tests: the owner reaches all of them, a resource-scoped
    share token reaches none, and an unscoped READ token reaches none. Adding a
    route here is what makes that completeness arithmetic rather than a
    judgement call, so a new GET belongs in this list on the day it ships.
    """
    return [
        f"{API}/adapters",
        f"{API}/adapters/{ADAPTER_WITH_BASE}",
        f"{API}/checkpoints",
        f"{API}/favourites",
        f"{API}/workflow-operations",
        f"{API}/model-stacks/proposals",
        f"{API}/models/base-models",
    ]


def test_owner_reaches_every_shelf_route(shelf_env):
    """The positive direction. Over-blocking is its own regression."""
    for path in _shelf_paths():
        r = shelf_env.owner.get(path)
        assert r.status_code == 200, (
            f"{path} refused the owner: {r.status_code} {r.text}"
        )


def test_resource_scoped_share_token_is_refused_on_every_shelf_route(shelf_env):
    """The negative direction, with a live-credential control in front of it: the
    same token performs an in-scope read first, so a 403 below is a scope
    refusal and not a dead token."""
    token = mint_read_token(
        shelf_env.owner,
        "shelf character token",
        resource_type="character",
        resource_id=shelf_env.character_id,
    )
    client = bearer_client(shelf_env.server, token)

    control = client.get(f"{API}/pictures")
    assert control.status_code == 200, (
        f"the freshly minted scoped token cannot do an in-scope read "
        f"({control.status_code}: {control.text}) - the refusals below would "
        "prove nothing"
    )

    for path in _shelf_paths():
        r = client.get(path)
        assert r.status_code == 403, (
            f"{path} served a resource-scoped share token: {r.status_code} {r.text}"
        )


def test_unscoped_read_token_is_refused_on_every_shelf_route(shelf_env):
    """``OWNER_ONLY`` rejects an unscoped READ token too, not only a
    resource-scoped one - this is the sibling vector that the scope-filter
    policies (``SCOPED_LIST``) would let through."""
    token = mint_read_token(shelf_env.owner, "shelf global read token")
    client = bearer_client(shelf_env.server, token)

    control = client.get(f"{API}/pictures")
    assert control.status_code == 200, (
        f"the unscoped READ token cannot read at all ({control.status_code}: "
        f"{control.text}) - the refusals below would prove nothing"
    )

    for path in _shelf_paths():
        r = client.get(path)
        assert r.status_code == 403, (
            f"{path} served an unscoped READ token: {r.status_code} {r.text}"
        )


def test_unauthenticated_is_refused_on_every_shelf_route(shelf_env):
    anon = TestClient(shelf_env.server.api)
    for path in _shelf_paths():
        r = anon.get(path)
        assert r.status_code == 401, (
            f"{path} answered an unauthenticated caller: {r.status_code} {r.text}"
        )


def test_rows_carry_the_header_facts_and_fold_family_from_the_base_model(shelf_env):
    """`family` follows a corrected base model; `quant` is folded on the way out.

    The column holds whichever source wrote it - the header's own dtype
    (`f16`) for a `.safetensors`, the filename's precision (`fp16`) for a
    `.gguf` - and the response serves the ONE canonical id either way, or a
    row scanned before today would read `f16` beside one scanned after it
    reading `FP16` for the same precision.
    """
    alice = shelf_env.model_ids["alice.safetensors"]
    with shelf_env.server.hub.transaction() as conn:
        conn.execute(
            "UPDATE model SET family = 'vae_4ch', quant = 'f16', weights_id = 'w' "
            "WHERE id = ?",
            (alice,),
        )

    rows = {
        row["id"]: row
        for row in shelf_env.owner.get(f"{API}/adapters").json()["adapters"]
    }

    assert rows[alice]["family"] == "sdxl"
    assert (rows[alice]["quant"], rows[alice]["weights_id"]) == ("fp16", "w")
    dana = rows[shelf_env.model_ids["dana.safetensors"]]
    assert (dana["family"], dana["quant"], dana["weights_id"]) == (None, None, None)


def test_companions_answers_the_owner_and_refuses_a_share_token(shelf_env):
    """Both directions on the one POST read. The route is exercised in depth in
    `tests/test_workflow_library.py`; this pins that it resolves and is gated."""
    alice = shelf_env.model_ids["alice.safetensors"]
    body = {"ids": [alice]}

    r = shelf_env.owner.post(f"{API}/models/companions", json=body)
    assert r.status_code == 200, r.text
    answer = r.json()
    assert isinstance(answer.pop("unrecorded"), int)
    assert answer == {
        "orphaned": [],
        "shared": [],
        "unknown": [],
        "in_use": [],
        "no_evidence": [alice],
    }

    token = mint_read_token(
        shelf_env.owner,
        "companions character token",
        resource_type="character",
        resource_id=shelf_env.character_id,
    )
    client = bearer_client(shelf_env.server, token)
    assert client.get(f"{API}/pictures").status_code == 200
    r = client.post(f"{API}/models/companions", json=body)
    assert r.status_code == 403, r.text
    assert (
        TestClient(shelf_env.server.api)
        .post(f"{API}/models/companions", json=body)
        .status_code
        == 401
    )


# ---------------------------------------------------------------------------
# The set grid's read (#1438), end to end through the route.
#
# Seeded at the TABLES rather than by importing a picture, because what needs
# exercising here is the route's own mapping - `_cover_strip`, the cache-buster
# and the service-dict-to-schema hop - and an import would spend a scan and a
# hash to reach the same three rows. The grouping itself is exercised against
# real graphs in `tests/test_workflow_library.py`.
# ---------------------------------------------------------------------------


def _seed_recipe(server, structural_hash: str, assets: list[tuple[str, str]]) -> None:
    """One recipe on the hub, naming *assets* as ``(widget_name, filename)``."""
    with server.hub.transaction() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO workflow_topology "
            "(topology_hash, hash_version, node_count, first_seen_at) "
            "VALUES (?, 'v1', 3, '2026-09-01T00:00:00Z')",
            (f"topo-{structural_hash}",),
        )
        conn.execute(
            "INSERT OR IGNORE INTO workflow_recipe "
            "(structural_hash, topology_hash, hash_version, node_count, first_seen_at) "
            "VALUES (?, ?, 'v1', 3, '2026-09-01T00:00:00Z')",
            (structural_hash, f"topo-{structural_hash}"),
        )
        conn.executemany(
            "INSERT OR IGNORE INTO workflow_recipe_asset "
            "(structural_hash, widget_name, normalized_filename) VALUES (?, ?, ?)",
            [(structural_hash, widget, name) for widget, name in assets],
        )


# One counter for the whole module, so every seeded picture gets a path of its
# own. Two pictures of one recipe sharing a `file_path` is the kind of fixture
# that passes until something downstream dedupes on it.
_SEEDED_PICTURES = itertools.count(1)


def _seed_picture(server, structural_hash: str, **fields) -> int:
    """One kept picture made by *structural_hash*, with the bitmap fields the
    cover URL's cache key is computed from."""

    def insert(session: Session):
        picture = Picture(
            file_path=f"{structural_hash}-{next(_SEEDED_PICTURES)}.png",
            deleted=False,
            workflow_structural_hash=structural_hash,
            **fields,
        )
        session.add(picture)
        session.commit()
        return picture.id

    return server.vault.db.run_task(insert, priority=DBPriority.IMMEDIATE)


def _wipe_recipes(server) -> None:
    with server.hub.transaction() as conn:
        for table in (
            "workflow_recipe_asset",
            "workflow_recipe",
            "workflow_topology_core",
            "workflow_topology",
        ):
            conn.execute(f"DELETE FROM {table}")

    def wipe(session: Session):
        session.exec(delete(Picture))
        session.commit()

    server.vault.db.run_task(wipe, priority=DBPriority.IMMEDIATE)


def test_workflow_sets_answers_the_owner_and_refuses_a_share_token(shelf_env):
    """Both directions on the read behind the set grid. The grouping itself is
    exercised in depth in `tests/test_workflow_library.py`; this pins that the
    route resolves, is gated, and draws the models no recipe names.

    The seeded shelf has no pictures and no recipes, so every model is in no
    set - which is the honesty rule's own case: nothing is omitted for lacking
    a pairing.
    """
    r = shelf_env.owner.get(f"{API}/models/workflow-sets")
    assert r.status_code == 200, r.text
    answer = r.json()
    assert answer["combinations"] == []
    assert set(answer["no_set"]) == set(shelf_env.model_ids.values())

    token = mint_read_token(
        shelf_env.owner,
        "workflow sets character token",
        resource_type="character",
        resource_id=shelf_env.character_id,
    )
    client = bearer_client(shelf_env.server, token)
    assert client.get(f"{API}/pictures").status_code == 200
    # **Which layer refused, named.** A 403 here is the READ-token belt's
    # (`auth.py`'s `READ_BLOCKED_GET_PATHS`), which runs ahead of routing - so it
    # answers the same way for a path that does not exist, and on its own this
    # assertion would pass against a renamed route. `assert_real_route` is what
    # makes it a refusal of THIS route rather than of nothing. The gate holds it
    # independently (proven by mutation, #1479 security review) and
    # `test_every_shelf_route_is_declared_owner_only` is what pins the tier.
    assert_real_route(shelf_env.server.api, "GET", "/api/v1/models/workflow-sets")
    assert client.get(f"{API}/models/workflow-sets").status_code == 403
    assert (
        TestClient(shelf_env.server.api).get(f"{API}/models/workflow-sets").status_code
        == 401
    )


def test_workflow_sets_serves_the_whole_card_through_the_route(shelf_env):
    """**The route's own mapping, executed.** Everything below the service is
    shape: `_cover_strip` builds the thumbnail URL and its cache-buster, and the
    handler copies a dict of Python into three Pydantic models. A test that only
    ever sees `combinations: []` exercises none of it, so a renamed key would be
    a 500 in front of the reader and a green suite here.
    """
    ids = shelf_env.model_ids
    # One of PixlStash's own downloads, for the `no_set` exclusion below. Added
    # here rather than to `_SEED_MODELS`, so no other test's counts move.
    with shelf_env.server.hub.transaction() as conn:
        engine_id = conn.execute(
            "INSERT INTO model (file_kind, kind, sha256, filename, provenance, "
            "created_at) VALUES ('engine', 'tagger', ?, 'wd-tagger.onnx', "
            "'internal', '2026-08-08T00:00:00Z')",
            (_h("enginetagger"),),
        ).lastrowid
    try:
        _seed_recipe(
            shelf_env.server,
            "sh-base",
            [
                ("ckpt_name", "base_xl.safetensors"),
                ("lora_name", "alice.safetensors"),
            ],
        )
        # Two pictures, so the count is not 1 by accident, and different scores
        # so the cover order is a real ordering rather than insertion order.
        best = _seed_picture(
            shelf_env.server,
            "sh-base",
            score=5,
            thumbnail_width=320,
            thumbnail_height=240,
            orientation=1,
        )
        worst = _seed_picture(
            shelf_env.server,
            "sh-base",
            score=1,
            thumbnail_width=64,
            thumbnail_height=64,
        )

        r = shelf_env.owner.get(f"{API}/models/workflow-sets")
        assert r.status_code == 200, r.text
        body = r.json()
        assert len(body["combinations"]) == 1
        card = body["combinations"][0]

        # The key, and the member list in the server's own order: the checkpoint
        # names the set, the adapter comes last.
        assert card["key"] == ",".join(
            str(i)
            for i in sorted([ids["base_xl.safetensors"], ids["alice.safetensors"]])
        )
        assert [(m["name"], m["kind"]) for m in card["models"]] == [
            ("Base XL", "checkpoint"),
            ("Alice", "adapter"),
        ]
        assert card["models"][0]["filename"] == "base_xl.safetensors"
        assert card["models"][0]["file_size"] == 9000
        assert all(m["ambiguous"] is False for m in card["models"])
        assert (card["recipes"], card["picture_count"]) == (1, 2)

        # The covers: the higher-scored picture first, each carrying the SAME
        # cache key the picture grid's own tiles use - so a cover the browser
        # holds is not fetched twice and a regenerated one is not served stale.
        #
        # **Data, not a path.** This route deliberately serves no URL: an
        # `<img src>` never reaches the client's Axios interceptor, so a path
        # built here arrives with no API base and no share token and the browser
        # asks the page origin for a route it does not serve. The client builds it
        # with `pictureThumbnailUrl`, the one place that path is spelled.
        assert [c["picture_id"] for c in card["covers"]] == [best, worst]
        best_path = shelf_env.server.vault.db.run_task(
            lambda session: session.get(Picture, best).file_path,
            priority=DBPriority.IMMEDIATE,
        )
        assert card["covers"][0]["version"] == ImageUtils.thumbnail_cache_version(
            320, 240, 1, file_path=best_path
        )
        assert card["covers"][1]["version"]
        assert "url" not in card["covers"][0]

        # Every model NOT in the set - and no engine. PixlStash's own downloads
        # can never appear in a generation graph, so "no picture was made with
        # this" is not an unproven claim about a tagger, it is a false one; the
        # card that states it must not be padded with them.
        assert ids["mystery.safetensors"] in body["no_set"]
        assert ids["base_xl.safetensors"] not in body["no_set"]
        assert engine_id not in body["no_set"]
    finally:
        _wipe_recipes(shelf_env.server)
        with shelf_env.server.hub.transaction() as conn:
            conn.execute("DELETE FROM model WHERE id = ?", (engine_id,))


def test_workflow_sets_orders_the_strongest_evidence_first(shelf_env):
    """The grid opens on the combinations the library leans on, so the order is
    part of the contract rather than whatever the dict iterated as."""
    try:
        for name, pictures in (("sh-small", 1), ("sh-big", 4)):
            _seed_recipe(shelf_env.server, name, [("ckpt_name", "base_xl.safetensors")])
            # A second asset apiece, so the two are different combinations.
            _seed_recipe(
                shelf_env.server,
                name,
                [
                    (
                        "lora_name",
                        f"{'alice' if name == 'sh-big' else 'dana'}.safetensors",
                    )
                ],
            )
            for _ in range(pictures):
                _seed_picture(shelf_env.server, name, score=3)

        body = shelf_env.owner.get(f"{API}/models/workflow-sets").json()

        assert [c["picture_count"] for c in body["combinations"]] == [4, 1]
    finally:
        _wipe_recipes(shelf_env.server)


def _seed_workflow_of(server, workflow_id: str, structural_hash: str) -> None:
    """Place the variant *structural_hash* in the manual workflow *workflow_id*,
    the way the hub files a variant under a workflow it is in."""
    with server.hub.transaction() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO workflow_group (workflow_id, kind) "
            "VALUES (?, 'manual')",
            (workflow_id,),
        )
        conn.execute(
            "INSERT OR IGNORE INTO workflow_group_member (topology_hash, workflow_id) "
            "VALUES (?, ?)",
            (f"topo-{structural_hash}", workflow_id),
        )
        conn.execute(
            "INSERT INTO workflow_variant "
            "(structural_hash, topology_hash, workflow_key, key_version) "
            "VALUES (?, ?, ?, 'v1')",
            (structural_hash, f"topo-{structural_hash}", f"key-{structural_hash}"),
        )


def _unseed_workflows(server) -> None:
    with server.hub.transaction() as conn:
        conn.execute("DELETE FROM workflow_group_member")
        conn.execute("DELETE FROM workflow_variant")
        conn.execute("DELETE FROM workflow_group")


def test_workflow_sets_name_each_combinations_workflows_and_newest_pictures(
    shelf_env,
):
    """The three facts a combination carries beyond its counts, off the same
    kept pictures as `picture_count`.

    One combination, three recipes naming the same files:
    * `sh-wf-a`: 11 pictures in workflow A, dated May 1 to May 11;
    * `sh-wf-c`: 2 pictures in workflow B, dated June 1 and June 2;
    * `sh-wf-b`: 1 picture in no workflow, dated July 1.

    So picture_count is 14, workflows sum to 13 (the workflow-less picture
    counts toward none), and `latest` is the ten newest of the 14 - including
    the workflow-less one - so the four oldest of workflow A's are not in it.
    A workflow with no card on this hub is named by its id.
    """
    try:
        assets = [
            ("ckpt_name", "base_xl.safetensors"),
            ("lora_name", "alice.safetensors"),
        ]
        for name in ("sh-wf-a", "sh-wf-b", "sh-wf-c"):
            _seed_recipe(shelf_env.server, name, assets)
        _seed_workflow_of(shelf_env.server, "manual:wf-a", "sh-wf-a")
        _seed_workflow_of(shelf_env.server, "manual:wf-b", "sh-wf-c")

        a_ids = [
            _seed_picture(
                shelf_env.server,
                "sh-wf-a",
                created_at=datetime(2026, 5, 1 + day, tzinfo=timezone.utc),
            )
            for day in range(11)
        ]
        c_ids = [
            _seed_picture(
                shelf_env.server,
                "sh-wf-c",
                created_at=datetime(2026, 6, 1 + day, tzinfo=timezone.utc),
            )
            for day in range(2)
        ]
        b_id = _seed_picture(
            shelf_env.server,
            "sh-wf-b",
            created_at=datetime(2026, 7, 1, tzinfo=timezone.utc),
        )

        body = shelf_env.owner.get(f"{API}/models/workflow-sets").json()
        assert len(body["combinations"]) == 1
        card = body["combinations"][0]

        assert card["picture_count"] == 14
        assert card["workflows"] == [
            {"id": "manual:wf-a", "name": "manual:wf-a", "picture_count": 11},
            {"id": "manual:wf-b", "name": "manual:wf-b", "picture_count": 2},
        ]
        assert (
            sum(w["picture_count"] for w in card["workflows"]) <= card["picture_count"]
        )

        assert (
            card["last_used_at"]
            == datetime(2026, 7, 1, tzinfo=timezone.utc).isoformat()
        )
        expected = [b_id, *reversed(c_ids), *reversed(a_ids[4:])]
        assert [p["picture_id"] for p in card["latest"]] == expected
        assert len(card["latest"]) == 10
        assert (
            card["latest"][0]["at"]
            == datetime(2026, 7, 1, tzinfo=timezone.utc).isoformat()
        )
        assert (
            card["latest"][-1]["at"]
            == datetime(2026, 5, 5, tzinfo=timezone.utc).isoformat()
        )
    finally:
        _unseed_workflows(shelf_env.server)
        _wipe_recipes(shelf_env.server)


def test_workflow_sets_flags_a_member_two_shelf_rows_answer_to(shelf_env):
    """A filename-only match is drawn, and said to be one. The route has to
    carry the flag out: a card that dropped it would claim a certainty the
    recipe does not have."""
    try:
        # Two shelf rows recording the same basename. `model.filename` rather
        # than `model_file.relpath`, because that table is keyed
        # `(model_folder_id, relpath)` and so cannot hold the collision twice in
        # one folder - while `recipe_asset_index` reads both, which is exactly
        # why the ambiguity is reachable at all.
        with shelf_env.server.hub.transaction() as conn:
            conn.executemany(
                "UPDATE model SET filename = 'twin.safetensors' WHERE id = ?",
                [
                    (shelf_env.model_ids["alice.safetensors"],),
                    (shelf_env.model_ids["dana.safetensors"],),
                ],
            )
        # With a checkpoint: a set with no base model is not served.
        _seed_recipe(
            shelf_env.server,
            "sh-twin",
            [("ckpt_name", "base_xl.safetensors"), ("lora_name", "twin.safetensors")],
        )
        _seed_picture(shelf_env.server, "sh-twin", score=3)

        body = shelf_env.owner.get(f"{API}/models/workflow-sets").json()

        card = body["combinations"][0]
        base = shelf_env.model_ids["base_xl.safetensors"]
        twins = [m for m in card["models"] if m["id"] != base]
        assert {m["name"] for m in twins} == {"Alice", "Dana"}
        assert all(m["ambiguous"] is True for m in twins)
    finally:
        _wipe_recipes(shelf_env.server)


def _seed_run(server, prompt_id: str, model_ids) -> None:
    """One finished ComfyUI run, as `record_comfyui_history` stores it (#1518)."""
    with server.hub.transaction() as conn:
        conn.executemany(
            "INSERT INTO comfyui_history_model (prompt_id, model_id) VALUES (?, ?)",
            [(prompt_id, model_id) for model_id in model_ids],
        )


def _key(*model_ids) -> str:
    return ",".join(str(m) for m in sorted(model_ids))


def _vae_and_encoder(shelf_env) -> tuple[int, int]:
    """A VAE and a text encoder beside the seeded checkpoint; the next test's
    seed wipes them with every other model row."""
    return (
        _add_model(shelf_env, "vae", "sdxl_vae.safetensors", _h("vaefile")),
        _add_model(shelf_env, "text_encoder", "clip_l.safetensors", _h("clipfile")),
    )


def test_workflow_sets_serve_a_set_that_only_ran_in_comfyui(shelf_env):
    """#1565: a checkpoint + VAE + text encoder no picture was made with, but
    that ComfyUI ran, is a set with no cover - not three files in `no_set`."""
    ckpt = shelf_env.model_ids["base_xl.safetensors"]
    vae, encoder = _vae_and_encoder(shelf_env)
    _seed_run(shelf_env.server, "run-1", [ckpt, vae, encoder])

    body = shelf_env.owner.get(f"{API}/models/workflow-sets").json()

    card = {c["key"]: c for c in body["combinations"]}[_key(ckpt, vae, encoder)]
    assert (card["picture_count"], card["recipes"], card["history_runs"]) == (0, 0, 1)
    assert card["covers"] == []
    assert card["models"][0]["id"] == ckpt
    assert not {ckpt, vae, encoder} & set(body["no_set"])


def test_workflow_sets_count_runs_apart_from_recipes(shelf_env):
    ckpt = shelf_env.model_ids["base_xl.safetensors"]
    vae, encoder = _vae_and_encoder(shelf_env)
    try:
        _seed_recipe(
            shelf_env.server,
            "hr-both",
            [
                ("ckpt_name", "base_xl.safetensors"),
                ("vae_name", "sdxl_vae.safetensors"),
                ("clip_name", "clip_l.safetensors"),
            ],
        )
        _seed_picture(shelf_env.server, "hr-both", score=3)
        for prompt_id in ("run-a", "run-b"):
            _seed_run(shelf_env.server, prompt_id, [ckpt, vae, encoder])

        body = shelf_env.owner.get(f"{API}/models/workflow-sets").json()

        card = {c["key"]: c for c in body["combinations"]}[_key(ckpt, vae, encoder)]
        assert (card["recipes"], card["history_runs"], card["picture_count"]) == (
            1,
            2,
            1,
        )
    finally:
        _wipe_recipes(shelf_env.server)


def test_workflow_sets_never_mark_a_run_ambiguous(shelf_env):
    """A run was resolved to exact ids when it was stored, so it carries no
    doubt - even while a recipe makes one of its members' basenames a guess."""
    ids = shelf_env.model_ids
    try:
        with shelf_env.server.hub.transaction() as conn:
            conn.executemany(
                "UPDATE model SET filename = 'twin.safetensors' WHERE id = ?",
                [(ids["alice.safetensors"],), (ids["dana.safetensors"],)],
            )
        _seed_recipe(
            shelf_env.server,
            "hr-twin",
            [("ckpt_name", "base_xl.safetensors"), ("lora_name", "twin.safetensors")],
        )
        _seed_picture(shelf_env.server, "hr-twin", score=3)
        _seed_run(
            shelf_env.server,
            "run-exact",
            [ids["base_xl.safetensors"], ids["alice.safetensors"]],
        )

        body = shelf_env.owner.get(f"{API}/models/workflow-sets").json()

        by_key = {c["key"]: c for c in body["combinations"]}
        twin = by_key[
            _key(
                ids["base_xl.safetensors"],
                ids["alice.safetensors"],
                ids["dana.safetensors"],
            )
        ]
        assert all(
            m["ambiguous"]
            for m in twin["models"]
            if m["id"] != ids["base_xl.safetensors"]
        )
        run = by_key[_key(ids["base_xl.safetensors"], ids["alice.safetensors"])]
        assert [m["ambiguous"] for m in run["models"]] == [False, False]
    finally:
        _wipe_recipes(shelf_env.server)


def test_workflow_sets_skip_a_run_member_the_shelf_forgot(shelf_env):
    """The history row outlived its model: the run counts for what is left,
    and a run of nothing left is no set at all."""
    ckpt = shelf_env.model_ids["base_xl.safetensors"]
    gone = max(shelf_env.model_ids.values()) + 1000
    _seed_run(shelf_env.server, "run-partial", [ckpt, gone])
    _seed_run(shelf_env.server, "run-empty", [gone])

    body = shelf_env.owner.get(f"{API}/models/workflow-sets").json()

    by_key = {c["key"]: c for c in body["combinations"]}
    assert by_key[_key(ckpt)]["history_runs"] == 1
    assert all(gone not in {m["id"] for m in c["models"]} for c in body["combinations"])


def test_workflow_sets_order_run_only_sets_by_their_runs(shelf_env):
    ids = shelf_env.model_ids
    base = ids["base_xl.safetensors"]
    _seed_run(shelf_env.server, "run-once", [base, ids["dana.safetensors"]])
    for n in range(2):
        _seed_run(shelf_env.server, f"run-often-{n}", [base, ids["bob.safetensors"]])

    body = shelf_env.owner.get(f"{API}/models/workflow-sets").json()

    keys = [c["key"] for c in body["combinations"]]
    assert keys.index(_key(base, ids["bob.safetensors"])) < keys.index(
        _key(base, ids["dana.safetensors"])
    )


def test_workflow_sets_order_a_run_only_set_after_every_pictured_one(shelf_env):
    ids = shelf_env.model_ids
    try:
        _seed_recipe(
            shelf_env.server,
            "hr-pictured",
            [("ckpt_name", "base_xl.safetensors"), ("lora_name", "alice.safetensors")],
        )
        _seed_picture(shelf_env.server, "hr-pictured", score=3)
        # More runs than the pictured set has anything: still second.
        for n in range(3):
            _seed_run(
                shelf_env.server,
                f"run-{n}",
                [ids["base_xl.safetensors"], ids["dana.safetensors"]],
            )

        body = shelf_env.owner.get(f"{API}/models/workflow-sets").json()

        assert [c["key"] for c in body["combinations"]] == [
            _key(ids["base_xl.safetensors"], ids["alice.safetensors"]),
            _key(ids["base_xl.safetensors"], ids["dana.safetensors"]),
        ]
    finally:
        _wipe_recipes(shelf_env.server)


# ---------------------------------------------------------------------------
# Hand-made workflow sets (#1520)
# ---------------------------------------------------------------------------


def _wipe_sets(server) -> None:
    with server.hub.transaction() as conn:
        conn.execute("DELETE FROM model_workflow_set_member")
        conn.execute("DELETE FROM model_workflow_set_decline")
        conn.execute("DELETE FROM model_workflow_set_seen")
        conn.execute("DELETE FROM model_workflow_set")
        conn.execute("DELETE FROM workflow_set_hidden")


def _new_set(shelf_env, **body) -> dict:
    r = shelf_env.owner.post(f"{API}/models/workflow-sets", json=body)
    assert r.status_code == 201, r.text
    return r.json()


def _hand_made(shelf_env) -> dict[int, dict]:
    r = shelf_env.owner.get(f"{API}/models/workflow-sets")
    assert r.status_code == 200, r.text
    return {entry["id"]: entry for entry in r.json()["hand_made"]}


def _add_model(shelf_env, file_kind, filename, sha256, **columns) -> int:
    with shelf_env.server.hub.transaction() as conn:
        return conn.execute(
            "INSERT INTO model (file_kind, kind, sha256, filename, display_name, "
            "provenance, created_at) VALUES (?, ?, ?, ?, ?, 'external', "
            "'2026-08-08T00:00:00Z')",
            (
                file_kind,
                columns.get("kind"),
                sha256,
                filename,
                columns.get("display_name"),
            ),
        ).lastrowid


def test_hand_made_set_routes_answer_the_owner_and_refuse_tokens(shelf_env):
    """Both directions on every set mutator, each against a route that exists."""
    ids = shelf_env.model_ids
    try:
        made = _new_set(
            shelf_env,
            members=[
                {"model_id": ids["base_xl.safetensors"]},
                {"model_id": ids["alice.safetensors"]},
            ],
        )
        set_id = made["id"]
        twin = _new_set(shelf_env, members=[{"model_id": ids["base_xl.safetensors"]}])
        routes = (
            ("POST", "/api/v1/models/workflow-sets", None, {"json": {}}),
            (
                "PUT",
                "/api/v1/models/workflow-sets/hidden",
                None,
                {"json": {"keys": ["hand:1"], "hidden": True}},
            ),
            (
                "PUT",
                "/api/v1/models/hidden",
                None,
                {"json": {"ids": [ids["alice.safetensors"]], "hidden": True}},
            ),
            (
                "PATCH",
                f"/api/v1/models/workflow-sets/{set_id}",
                "/api/v1/models/workflow-sets/{set_id}",
                {"json": {"name": "x"}},
            ),
            (
                "POST",
                f"/api/v1/models/workflow-sets/{set_id}/members",
                "/api/v1/models/workflow-sets/{set_id}/members",
                {"json": {"members": [{"model_id": ids["bob.safetensors"]}]}},
            ),
            (
                "POST",
                f"/api/v1/models/workflow-sets/{set_id}/members/remove",
                "/api/v1/models/workflow-sets/{set_id}/members/remove",
                {"json": {"sha256": [ADAPTER_WITH_BASE_2]}},
            ),
            (
                "PUT",
                f"/api/v1/models/workflow-sets/{set_id}/declines",
                "/api/v1/models/workflow-sets/{set_id}/declines",
                {"json": {"sha256": [ADAPTER_WITH_BASE_2]}},
            ),
            (
                "PUT",
                f"/api/v1/models/workflow-sets/{set_id}/seen",
                "/api/v1/models/workflow-sets/{set_id}/seen",
                {"json": {"sha256": [ADAPTER_WITH_BASE_2]}},
            ),
            (
                "POST",
                f"/api/v1/models/workflow-sets/{set_id}/merge",
                "/api/v1/models/workflow-sets/{set_id}/merge",
                {"json": {"set_ids": [twin["id"]]}},
            ),
            (
                "DELETE",
                f"/api/v1/models/workflow-sets/{set_id}",
                "/api/v1/models/workflow-sets/{set_id}",
                {},
            ),
        )
        scoped = bearer_client(
            shelf_env.server,
            mint_read_token(
                shelf_env.owner,
                "hand-made sets character token",
                resource_type="character",
                resource_id=shelf_env.character_id,
            ),
        )
        unscoped = bearer_client(
            shelf_env.server,
            mint_read_token(shelf_env.owner, "hand-made sets read token"),
        )
        anon = TestClient(shelf_env.server.api)
        for client in (scoped, unscoped):
            assert client.get(f"{API}/pictures").status_code == 200
        for method, path, template, kwargs in routes:
            assert_real_route(shelf_env.server.api, method, path, template or "")
            for client in (scoped, unscoped):
                r = client.request(method, path, **kwargs)
                assert r.status_code == 403, f"{method} {path}: {r.status_code}"
            r = anon.request(method, path, **kwargs)
            assert r.status_code == 401, f"{method} {path}: {r.status_code}"
            # The positive control, last, so DELETE runs after the refusals.
            r = shelf_env.owner.request(method, path, **kwargs)
            assert r.status_code in (200, 201), f"{method} {path}: {r.text}"
        assert not {set_id, twin["id"]} & set(_hand_made(shelf_env))
    finally:
        _wipe_sets(shelf_env.server)


def test_workflow_templates_answer_the_owner_and_a_made_set_covers_its_template(
    shelf_env, monkeypatch
):
    """Both directions on the picker's read, and the set's template round trip:
    made with it, it covers that template, and its delete snapshot carries it."""
    monkeypatch.setattr(
        workflow_templates,
        "load_templates",
        lambda: {
            "version": "test",
            "templates": [
                {
                    "name": "image_example",
                    "title": "Example",
                    "min_comfyui_version": "0.11.0",
                    "kind": "image",
                    "tags": [],
                    "models": [],
                    "files": [
                        {
                            "name": "example_bf16.safetensors",
                            "url": "",
                            "directory": "diffusion_models",
                        }
                    ],
                }
            ],
        },
    )
    path = "/api/v1/models/workflow-templates"
    try:
        r = shelf_env.owner.get(path)
        assert r.status_code == 200, r.text
        (variant,) = r.json()["rows"][0]["variants"]
        assert variant["covered_by"] is None and not variant["complete"]
        # No ComfyUI answered: nothing to compare with, so no flag.
        assert variant["needs_comfyui"] is None

        # One that answers older than the template wants flags it; numerically,
        # so 0.9 is older than 0.11. A newer one does not.
        # "0.11" is the same release as "0.11.0", not an older one.
        for answered, flagged in (
            ("0.9.2", "0.11.0"),
            ("0.12.0", None),
            ("0.11", None),
        ):
            monkeypatch.setattr(
                model_shelf_routes, "_comfyui_version", lambda _url, v=answered: v
            )
            (variant,) = shelf_env.owner.get(path).json()["rows"][0]["variants"]
            assert variant["needs_comfyui"] == flagged, answered
        assert (
            shelf_env.owner.get(f"{API}/models/workflow-sets").json()[
                "templates_new_ready"
            ]
            == 0
        )

        made = _new_set(shelf_env, name="Example", template="image_example")
        assert made["template"] == "image_example"
        (variant,) = shelf_env.owner.get(path).json()["rows"][0]["variants"]
        assert variant["covered_by"] == {"id": made["id"], "name": "Example"}

        r = shelf_env.owner.delete(f"{API}/models/workflow-sets/{made['id']}")
        assert r.json()["deleted"]["template"] == "image_example"

        assert_real_route(shelf_env.server.api, "GET", path)
        scoped = bearer_client(
            shelf_env.server,
            mint_read_token(
                shelf_env.owner,
                "templates character token",
                resource_type="character",
                resource_id=shelf_env.character_id,
            ),
        )
        unscoped = bearer_client(
            shelf_env.server, mint_read_token(shelf_env.owner, "templates read")
        )
        for client in (scoped, unscoped):
            assert client.get(f"{API}/pictures").status_code == 200
            assert client.get(path).status_code == 403
        assert TestClient(shelf_env.server.api).get(path).status_code == 401
    finally:
        _wipe_sets(shelf_env.server)


def test_hiding_a_workflow_set_is_the_librarys_own_answer(shelf_env, monkeypatch):
    """A hidden set is per-library (#1869): the same hub, another library, and
    the set is still on the grid - and the key the grid hides it under is the
    set's own, whether it was computed or hand-made."""
    server = shelf_env.server
    here = server.vault.library_uuid
    assert here

    made = _new_set(shelf_env, name="Hidden here")
    hand_key = f"hand:{made['id']}"
    other_key = _key(*shelf_env.model_ids.values())

    r = shelf_env.owner.put(
        f"{API}/models/workflow-sets/hidden",
        json={"keys": [hand_key, other_key], "hidden": True},
    )
    assert r.status_code == 200, r.text
    assert set(r.json()["hidden_sets"]) == {hand_key, other_key}
    # The list route carries it, so the grid draws the hide without a second read.
    assert set(
        shelf_env.owner.get(f"{API}/models/workflow-sets").json()["hidden_sets"]
    ) == {hand_key, other_key}

    # Showing one leaves the other alone, and the answer is this library's alone.
    r = shelf_env.owner.put(
        f"{API}/models/workflow-sets/hidden",
        json={"keys": [hand_key], "hidden": False},
    )
    assert r.json()["hidden_sets"] == [other_key]
    monkeypatch.setattr(server.vault, "_library_uuid", _h("another-library"))
    assert (
        shelf_env.owner.get(f"{API}/models/workflow-sets").json()["hidden_sets"] == []
    )


def _hidden_flags(shelf_env) -> dict[int, bool]:
    """``model.id`` -> the ``hidden`` flag its row is served with, every list."""
    owner = shelf_env.owner
    rows = [
        *owner.get(f"{API}/adapters").json()["adapters"],
        *owner.get(f"{API}/checkpoints").json()["checkpoints"],
    ]
    return {row["id"]: row["hidden"] for row in rows}


def test_hiding_a_model_is_the_librarys_own_answer(shelf_env, monkeypatch):
    """A hidden model is per library: its row says so in the library that hid
    it and nowhere else, the row is still served (a recipe that uses it must
    be able to name it), and showing it again is the same call."""
    server = shelf_env.server
    assert server.vault.library_uuid
    alice = shelf_env.model_ids["alice.safetensors"]
    base = shelf_env.model_ids["base_xl.safetensors"]
    bob = shelf_env.model_ids["bob.safetensors"]
    assert not any(_hidden_flags(shelf_env).values())

    # An id that names no model is skipped, not refused, and writes no row.
    r = shelf_env.owner.put(
        f"{API}/models/hidden", json={"ids": [alice, base, 999_999], "hidden": True}
    )
    assert r.status_code == 200, r.text
    assert r.json()["hidden_models"] == sorted([alice, base])
    flags = _hidden_flags(shelf_env)
    assert (flags[alice], flags[base], flags[bob]) == (True, True, False)
    # The set payload carries the whole list, so the grid needs no second read.
    sets = shelf_env.owner.get(f"{API}/models/workflow-sets").json()
    assert sets["hidden_models"] == sorted([alice, base])

    # Showing one leaves the other hidden.
    r = shelf_env.owner.put(
        f"{API}/models/hidden", json={"ids": [alice], "hidden": False}
    )
    assert r.json()["hidden_models"] == [base]
    flags = _hidden_flags(shelf_env)
    assert (flags[alice], flags[base]) == (False, True)

    # Another library on the same hub hides nothing of this one's.
    monkeypatch.setattr(server.vault, "_library_uuid", _h("another-library"))
    assert not any(_hidden_flags(shelf_env).values())
    sets = shelf_env.owner.get(f"{API}/models/workflow-sets").json()
    assert sets["hidden_models"] == []


def test_favourites_are_marked_and_unmarked_per_kind(shelf_env):
    """A favourite is a hub row keyed by kind and key: marking is idempotent,
    unmarking one leaves its siblings, the kinds never mix, and a key that
    names nothing on the shelf is kept so it comes back with its model."""
    owner = shelf_env.owner
    empty = {"model": [], "workflow": [], "set": []}
    assert owner.get(f"{API}/favourites").json() == empty

    gone = _h("forgottenmodel")
    r = owner.put(
        f"{API}/favourites",
        json={"kind": "model", "keys": [ADAPTER_WITH_BASE, gone], "favourite": True},
    )
    assert r.status_code == 200, r.text
    assert r.json()["model"] == sorted([ADAPTER_WITH_BASE, gone])
    # The same key under another kind is another favourite.
    owner.put(
        f"{API}/favourites",
        json={"kind": "set", "keys": ["hand:3", "hand:3"], "favourite": True},
    )
    again = owner.put(
        f"{API}/favourites",
        json={"kind": "model", "keys": [ADAPTER_WITH_BASE], "favourite": True},
    ).json()
    assert again == {
        "model": sorted([ADAPTER_WITH_BASE, gone]),
        "workflow": [],
        "set": ["hand:3"],
    }

    r = owner.put(
        f"{API}/favourites",
        json={"kind": "model", "keys": [ADAPTER_WITH_BASE], "favourite": False},
    )
    assert r.json()["model"] == [gone]
    assert owner.get(f"{API}/favourites").json()["set"] == ["hand:3"]


def test_favourites_refuse_an_unknown_kind_and_an_empty_write(shelf_env):
    owner = shelf_env.owner
    for body in (
        {"kind": "picture", "keys": ["1"], "favourite": True},
        {"kind": "model", "keys": [], "favourite": True},
        {"kind": "model", "keys": [""], "favourite": True},
    ):
        r = owner.put(f"{API}/favourites", json=body)
        assert r.status_code == 422, (body, r.status_code, r.text)
    assert owner.get(f"{API}/favourites").json()["model"] == []


def test_a_share_token_cannot_write_a_favourite(shelf_env):
    """The PUT's negative direction, beside the GET's in `_shelf_paths`: both
    token shapes are refused and nothing is written, with the owner's own write
    as the positive control. Every non-owner token is READ, so this 403 is the
    method belt in `auth.py`; the gate's OWNER_ONLY is the belt behind it."""
    scoped = mint_read_token(
        shelf_env.owner,
        "favourite character token",
        resource_type="character",
        resource_id=shelf_env.character_id,
    )
    unscoped = mint_read_token(shelf_env.owner, "favourite global token")
    body = {"kind": "model", "keys": [ADAPTER_NO_BASE], "favourite": True}
    for token in (scoped, unscoped):
        client = bearer_client(shelf_env.server, token)
        assert client.get(f"{API}/pictures").status_code == 200
        r = client.put(f"{API}/favourites", json=body)
        assert r.status_code == 403, r.text
    assert shelf_env.owner.get(f"{API}/favourites").json()["model"] == []
    r = shelf_env.owner.put(f"{API}/favourites", json=body)
    assert r.json()["model"] == [ADAPTER_NO_BASE]


def test_an_operation_menu_is_stored_in_order_and_replaced_whole(shelf_env):
    """Each operation keeps its own menu: the owner's ids in their order,
    repeats dropped, the built-ins switched off and the default. A write
    replaces that operation's menu and leaves the others alone."""
    owner = shelf_env.owner
    before = owner.get(f"{API}/workflow-operations").json()["operations"]
    assert before["outpaint"] == {"listed": [], "off": [], "default_id": None}

    body = {
        "listed": ["manual:b", "auto:a", "manual:b"],
        "off": ["manual:built"],
        "default_id": "auto:a",
    }
    r = owner.put(f"{API}/workflow-operations/inpaint", json=body)
    assert r.status_code == 200, r.text
    inpaint = r.json()["operations"]["inpaint"]
    assert inpaint == {
        "listed": ["manual:b", "auto:a"],
        "off": ["manual:built"],
        "default_id": "auto:a",
    }
    assert r.json()["operations"]["outpaint"] == before["outpaint"]

    r = owner.put(f"{API}/workflow-operations/inpaint", json={"listed": ["auto:a"]})
    assert r.json()["operations"]["inpaint"] == {
        "listed": ["auto:a"],
        "off": [],
        "default_id": None,
    }
    again = owner.get(f"{API}/workflow-operations").json()["operations"]
    assert again["inpaint"]["listed"] == ["auto:a"]

    r = owner.put(
        f"{API}/workflow-operations/face_detailer", json={"listed": ["manual:d"]}
    )
    assert r.status_code == 200, r.text
    assert r.json()["operations"]["face_detailer"]["listed"] == ["manual:d"]


def test_an_operation_menu_refuses_an_unknown_operation_and_bad_ids(shelf_env):
    owner = shelf_env.owner
    assert owner.put(f"{API}/workflow-operations/upscale", json={}).status_code == 422
    # Image to Image is one: the Edit tab lists only what its menu does.
    assert owner.put(f"{API}/workflow-operations/img2img", json={}).status_code == 200
    for body in ({"listed": [""]}, {"listed": ["x"] * 501}, {"extra": 1}):
        r = owner.put(f"{API}/workflow-operations/object_sheet", json=body)
        assert r.status_code == 422, (r.status_code, r.text)
    menu = owner.get(f"{API}/workflow-operations").json()["operations"]
    assert menu["object_sheet"]["listed"] == []


def test_a_share_token_cannot_choose_an_operation_menu(shelf_env):
    """The PUT's negative direction, with the owner's write as the control."""
    scoped = mint_read_token(
        shelf_env.owner,
        "operations character token",
        resource_type="character",
        resource_id=shelf_env.character_id,
    )
    unscoped = mint_read_token(shelf_env.owner, "operations global token")
    body = {"listed": ["manual:mine"]}
    for token in (scoped, unscoped):
        client = bearer_client(shelf_env.server, token)
        assert client.get(f"{API}/pictures").status_code == 200
        r = client.put(f"{API}/workflow-operations/character_sheet", json=body)
        assert r.status_code == 403, r.text
    owner = shelf_env.owner
    menu = owner.get(f"{API}/workflow-operations").json()["operations"]
    assert menu["character_sheet"]["listed"] == []
    r = owner.put(f"{API}/workflow-operations/character_sheet", json=body)
    assert r.json()["operations"]["character_sheet"]["listed"] == ["manual:mine"]


_STEPS_GRAPH = {
    "1": {"class_type": "LoadImage", "inputs": {"image": "a.png"}},
    "2": {"class_type": "VAEEncode", "inputs": {"pixels": ["1", 0]}},
    "3": {"class_type": "SaveImage", "inputs": {"images": ["1", 0]}},
}


def test_the_steps_say_what_a_graph_lacks_and_where_the_guide_is(
    shelf_env, monkeypatch
):
    """Wrong if the guide's address is given on the desktop window's own port,
    which changes with the install, or withheld on the configured one."""
    url = f"{API}/workflow-operations/inpaint/steps"
    r = shelf_env.owner.post(url, json={"graph": _STEPS_GRAPH})
    assert r.status_code == 200, r.text
    body = r.json()
    assert [(s["id"], s["done"]) for s in body["steps"]] == [
        ("picture", True),
        ("mask-node", False),
        ("mask-wire", False),
        ("save", False),
    ]
    assert body["steps"][1]["node_id"] == "2"
    path = "/guide/build-workflows?view=docs&task=inpaint"
    assert body["guide_path"] == path

    monkeypatch.setenv("PIXLSTASH_INSTALL_TYPE", "electron")
    config = shelf_env.server._server_config
    # A TestClient arrives on port 80.
    for port, expected in ((9537, None), (80, path)):
        monkeypatch.setitem(config, "port", port)
        r = shelf_env.owner.post(url, json={"graph": _STEPS_GRAPH})
        assert r.json()["guide_path"] == expected, port


def test_the_steps_refuse_what_they_cannot_read(shelf_env):
    url = f"{API}/workflow-operations/inpaint/steps"
    owner = shelf_env.owner
    many = {str(n): {"class_type": "Note", "inputs": {}} for n in range(2001)}
    assert owner.post(url, json={"graph": many}).status_code == 413
    for body in (
        {"graph": {"1": {"class_type": 3}}},
        {"graph": []},
        {"graph": _STEPS_GRAPH, "extra": 1},
    ):
        assert owner.post(url, json=body).status_code == 422, body
    # A shelf id is digits, and Python refuses to read more than 4300 of them.
    loader = {"class_type": "UNETLoader", "inputs": {"unet_name": "9" * 5000}}
    sheet = f"{API}/workflow-operations/object_sheet/steps"
    assert owner.post(sheet, json={"graph": {"1": loader}}).status_code == 422
    unknown = f"{API}/workflow-operations/upscale/steps"
    assert owner.post(unknown, json={"graph": _STEPS_GRAPH}).status_code == 422


def test_a_share_token_cannot_ask_for_the_steps(shelf_env):
    """The negative direction, with the owner's own call as the control."""
    url = f"{API}/workflow-operations/inpaint/steps"
    token = mint_read_token(shelf_env.owner, "steps global token")
    client = bearer_client(shelf_env.server, token)
    assert client.get(f"{API}/pictures").status_code == 200
    body = {"graph": _STEPS_GRAPH}
    assert client.post(url, json=body).status_code == 403
    assert shelf_env.owner.post(url, json=body).status_code == 200


def test_a_model_hide_with_no_library_writes_nothing(shelf_env):
    """There is no library to hide it in, so nothing is written."""
    hub = shelf_env.server.hub
    alice = shelf_env.model_ids["alice.safetensors"]
    assert model_shelf_service.set_models_hidden(hub, None, [alice], True) == []
    assert hub.fetchall("SELECT 1 FROM model_hidden") == []


def test_forgetting_a_model_forgets_every_librarys_hide_of_it(shelf_env):
    """A model id is never reissued, so the row would name nothing."""
    hub = shelf_env.server.hub
    here = shelf_env.server.vault.library_uuid
    alice = shelf_env.model_ids["alice.safetensors"]
    bob = shelf_env.model_ids["bob.safetensors"]
    for library in (here, _h("another-library")):
        model_shelf_service.set_models_hidden(hub, library, [alice, bob], True)
    _set_states(shelf_env, alice, "missing")

    r = shelf_env.owner.post(f"{API}/models/forget", json={"ids": [alice]})
    assert r.json()["forgotten"] == [alice], r.text

    left = hub.fetchall("SELECT DISTINCT model_id FROM model_hidden")
    assert [row["model_id"] for row in left] == [bob]


def test_a_set_hide_with_no_library_or_no_keys_writes_nothing(shelf_env):
    """No library hides nothing, and no keys is a question: both answer the
    library's current list and leave every row where it was."""
    hub = shelf_env.server.hub
    here = shelf_env.server.vault.library_uuid
    held = "hand:held-set"
    assert model_workflow_sets.set_sets_hidden(hub, here, [held], True) == [held]
    rows_before = [
        tuple(row)
        for row in hub.fetchall("SELECT library_uuid, set_key FROM workflow_set_hidden")
    ]

    assert model_workflow_sets.set_sets_hidden(hub, None, [held], True) == []
    assert model_workflow_sets.set_sets_hidden(hub, None, [held], False) == []
    assert model_workflow_sets.set_sets_hidden(hub, here, [], False) == [held]
    assert model_workflow_sets.set_sets_hidden(hub, here, [], True) == [held]

    rows_after = [
        tuple(row)
        for row in hub.fetchall("SELECT library_uuid, set_key FROM workflow_set_hidden")
    ]
    assert rows_after == rows_before == [(here, held)]


def test_deleting_a_hand_made_set_forgets_its_hide(shelf_env):
    """A set's id is AUTOINCREMENT, never reused, so a stale hide row is dead
    state - and it goes with the set rather than naming nothing."""
    server = shelf_env.server
    made = _new_set(shelf_env, name="Soon gone")
    key = f"hand:{made['id']}"
    r = shelf_env.owner.put(
        f"{API}/models/workflow-sets/hidden", json={"keys": [key], "hidden": True}
    )
    assert r.status_code == 200, r.text
    # The row the delete is meant to forget is really there first, or the
    # `is None` below would pass on a hide that never landed.
    assert server.hub.fetchone(
        "SELECT 1 FROM workflow_set_hidden WHERE set_key = ?", (key,)
    )

    assert (
        shelf_env.owner.delete(f"{API}/models/workflow-sets/{made['id']}").status_code
        == 200
    )
    assert (
        server.hub.fetchone(
            "SELECT 1 FROM workflow_set_hidden WHERE set_key = ?", (key,)
        )
        is None
    )


def test_an_empty_unnamed_set_is_a_set(shelf_env):
    try:
        made = _new_set(shelf_env, name="   ")
        assert made["name"] is None
        assert made["members"] == []
        assert made["incomplete"] is True
        assert made["checkpoint_ids"] == []
        assert (made["picture_count"], made["recipes"], made["covers"]) == (0, 0, [])
        assert _hand_made(shelf_env)[made["id"]] == made
    finally:
        _wipe_sets(shelf_env.server)


def test_members_take_their_slot_from_their_kind_and_sort_by_name(shelf_env):
    """Mixed case on purpose: `ALPHA` must sort after `Alice`, not before."""
    ids = shelf_env.model_ids
    with shelf_env.server.hub.transaction() as conn:
        conn.execute(
            "UPDATE model SET display_name = 'ALPHA' WHERE id = ?",
            (ids["dana.safetensors"],),
        )
    try:
        made = _new_set(
            shelf_env,
            name="Night shots",
            members=[
                {"model_id": ids["dana.safetensors"]},
                {"model_id": ids["mystery.safetensors"]},
                {"model_id": ids["alice.safetensors"]},
                {"model_id": ids["base_xl.safetensors"]},
            ],
        )
        assert [(m["name"], m["slot"]) for m in made["members"]] == [
            ("Base XL", "checkpoint"),
            ("Alice", "lora"),
            ("ALPHA", "lora"),
            ("mystery.safetensors", "other"),
        ]
        assert made["checkpoint_ids"] == [ids["base_xl.safetensors"]]
        assert made["incomplete"] is False
        alice = made["members"][1]
        assert alice == {
            "sha256": ADAPTER_WITH_BASE,
            "slot": "lora",
            "label": "Alice",
            "on_shelf": True,
            "id": ids["alice.safetensors"],
            "name": "Alice",
            "filename": "alice.safetensors",
            "kind": "adapter",
            "base_model": "SDXL 1.0",
            "file_size": 1000,
            # No picture ran with it, so only the owner put it there.
            "origin": "added",
            "stored": True,
            "new": False,
            "recipes": 0,
            "picture_count": 0,
        }
    finally:
        _wipe_sets(shelf_env.server)


def test_an_unclassified_file_may_be_the_checkpoint_and_a_lora_may_not(shelf_env):
    ids = shelf_env.model_ids
    try:
        made = _new_set(
            shelf_env,
            members=[{"model_id": ids["mystery.safetensors"], "slot": "checkpoint"}],
        )
        assert made["checkpoint_ids"] == [ids["mystery.safetensors"]]
        r = shelf_env.owner.post(
            f"{API}/models/workflow-sets",
            json={
                "members": [
                    {"model_id": ids["alice.safetensors"], "slot": "checkpoint"}
                ]
            },
        )
        assert r.status_code == 409, r.text
        assert set(_hand_made(shelf_env)) == {made["id"]}
    finally:
        _wipe_sets(shelf_env.server)


def test_an_engine_an_unhashed_file_and_an_unknown_id_are_refused(shelf_env):
    engine = _add_model(
        shelf_env, "engine", "wd-tagger.onnx", _h("enginetagger"), kind="tagger"
    )
    try:
        refusals = (
            (engine, 409, "wd-tagger.onnx isn't a model file a workflow loads."),
            (shelf_env.model_ids["huge_unhashed.safetensors"], 409, None),
            (999_999, 404, None),
        )
        for model_id, status, detail in refusals:
            r = shelf_env.owner.post(
                f"{API}/models/workflow-sets",
                json={"name": "doomed", "members": [{"model_id": model_id}]},
            )
            assert r.status_code == status, r.text
            if detail:
                assert r.json()["detail"] == detail
        # All or nothing: no set was left behind by any refusal.
        assert _hand_made(shelf_env) == {}
    finally:
        _wipe_sets(shelf_env.server)
        with shelf_env.server.hub.transaction() as conn:
            conn.execute("DELETE FROM model WHERE id = ?", (engine,))


def test_adding_twice_is_a_no_op_and_a_second_checkpoint_joins(shelf_env):
    ids = shelf_env.model_ids
    try:
        set_id = _new_set(
            shelf_env, members=[{"model_id": ids["base_xl.safetensors"]}]
        )["id"]
        url = f"{API}/models/workflow-sets/{set_id}/members"
        alice = {"members": [{"model_id": ids["alice.safetensors"]}]}

        r = shelf_env.owner.post(url, json=alice)
        assert r.status_code == 200, r.text
        assert r.json()["added"] == [ADAPTER_WITH_BASE]
        r = shelf_env.owner.post(url, json=alice)
        assert r.status_code == 200, r.text
        assert r.json()["added"] == []
        assert len(r.json()["set"]["members"]) == 2

        # A two-model workflow (a Wan 2.2 high/low pair) loads two (#1690).
        r = shelf_env.owner.post(
            url,
            json={
                "members": [
                    {"model_id": ids["mystery.safetensors"], "slot": "checkpoint"}
                ]
            },
        )
        assert r.status_code == 200, r.text
        assert r.json()["added"] == [UNKNOWN_HASH]
        made = _hand_made(shelf_env)[set_id]
        assert sorted(made["checkpoint_ids"]) == sorted(
            [ids["base_xl.safetensors"], ids["mystery.safetensors"]]
        )
        assert [m["slot"] for m in made["members"]].count("checkpoint") == 2
    finally:
        _wipe_sets(shelf_env.server)


def test_removing_members_reports_them_and_keeps_an_emptied_set(shelf_env):
    ids = shelf_env.model_ids
    try:
        set_id = _new_set(
            shelf_env,
            members=[
                {"model_id": ids["base_xl.safetensors"]},
                {"model_id": ids["alice.safetensors"]},
            ],
        )["id"]
        url = f"{API}/models/workflow-sets/{set_id}/members/remove"

        r = shelf_env.owner.post(url, json={"sha256": [CHECKPOINT_HASHED.upper()]})
        assert r.status_code == 200, r.text
        assert r.json()["removed"] == [
            {"sha256": CHECKPOINT_HASHED, "slot": "checkpoint", "label": "Base XL"}
        ]
        assert r.json()["set"]["incomplete"] is True

        r = shelf_env.owner.post(
            url, json={"sha256": [ADAPTER_WITH_BASE, ADAPTER_NO_BASE]}
        )
        assert [m["sha256"] for m in r.json()["removed"]] == [ADAPTER_WITH_BASE]
        assert r.json()["set"]["members"] == []
        assert set_id in _hand_made(shelf_env)

        assert (
            shelf_env.owner.post(
                f"{API}/models/workflow-sets/999999/members/remove",
                json={"sha256": [ADAPTER_WITH_BASE]},
            ).status_code
            == 404
        )
        # A string that cannot be a digest is refused, not silently ignored.
        assert (
            shelf_env.owner.post(url, json={"sha256": ["not-a-digest"]}).status_code
            == 422
        )
    finally:
        _wipe_sets(shelf_env.server)


def test_a_set_is_renamed_and_its_name_cleared(shelf_env):
    try:
        set_id = _new_set(shelf_env, name="first")["id"]
        url = f"{API}/models/workflow-sets/{set_id}"

        r = shelf_env.owner.patch(url, json={"name": "  Night shots  "})
        assert r.status_code == 200, r.text
        assert r.json()["name"] == "Night shots"
        r = shelf_env.owner.patch(url, json={"name": None})
        assert r.status_code == 200, r.text
        assert r.json()["name"] is None
        assert _hand_made(shelf_env)[set_id]["name"] is None

        assert (
            shelf_env.owner.patch(
                f"{API}/models/workflow-sets/999999", json={"name": "x"}
            ).status_code
            == 404
        )
    finally:
        _wipe_sets(shelf_env.server)


def test_undo_puts_a_member_back_even_after_its_file_was_re_kinded(shelf_env):
    """The sha256 form restores a member as it was. Re-applying the kind rules
    there refused a checkpoint the owner had since re-kinded, rolled back the
    whole re-post and lost the set (#1520 review)."""
    ids = shelf_env.model_ids
    server = shelf_env.server
    ckpt = ids["base_xl.safetensors"]
    sha = hashlib.sha256(b"Base XL re-kinded").hexdigest()
    before = server.hub.fetchone(
        "SELECT sha256, file_kind, kind FROM model WHERE id = ?", (ckpt,)
    )
    with server.hub.transaction() as conn:
        conn.execute("UPDATE model SET sha256 = ? WHERE id = ?", (sha, ckpt))
    try:
        set_id = _new_set(shelf_env, members=[{"model_id": ckpt}])["id"]
        snapshot = shelf_env.owner.delete(
            f"{API}/models/workflow-sets/{set_id}"
        ).json()["deleted"]
        with server.hub.transaction() as conn:
            conn.execute(
                "UPDATE model SET file_kind = 'adapter', kind = 'lora' WHERE id = ?",
                (ckpt,),
            )

        restored = _new_set(
            shelf_env,
            members=[
                {"sha256": m["sha256"], "slot": m["slot"], "label": m["label"]}
                for m in snapshot["members"]
            ],
        )

        assert [(m["sha256"], m["slot"]) for m in restored["members"]] == [
            (sha, "checkpoint")
        ]
    finally:
        _wipe_sets(server)
        with server.hub.transaction() as conn:
            conn.execute(
                "UPDATE model SET sha256 = ?, file_kind = ?, kind = ? WHERE id = ?",
                (before["sha256"], before["file_kind"], before["kind"], ckpt),
            )


def test_a_deleted_set_comes_back_whole_from_its_snapshot(shelf_env):
    """Undo is a re-post of the snapshot, and a member whose file has left the
    shelf since is put back as not on shelf, then reconnects by hash."""
    ids = shelf_env.model_ids
    server = shelf_env.server
    # Real digests here: the sha256 member form accepts hex only, and the
    # module's readable stand-ins are not.
    ckpt_sha = hashlib.sha256(b"base xl").hexdigest()
    alice_sha = hashlib.sha256(b"alice").hexdigest()
    with server.hub.transaction() as conn:
        conn.executemany(
            "UPDATE model SET sha256 = ? WHERE id = ?",
            [
                (ckpt_sha, ids["base_xl.safetensors"]),
                (alice_sha, ids["alice.safetensors"]),
            ],
        )
    try:
        set_id = _new_set(
            shelf_env,
            name="Portraits",
            members=[
                {"model_id": ids["base_xl.safetensors"]},
                {"model_id": ids["alice.safetensors"]},
            ],
        )["id"]

        r = shelf_env.owner.delete(f"{API}/models/workflow-sets/{set_id}")
        assert r.status_code == 200, r.text
        snapshot = r.json()["deleted"]
        assert snapshot["id"] == set_id and snapshot["name"] == "Portraits"
        assert set_id not in _hand_made(shelf_env)
        # The shelf is untouched by a set delete.
        assert server.hub.fetchone(
            "SELECT id FROM model WHERE id = ?", (ids["alice.safetensors"],)
        )
        assert (
            shelf_env.owner.delete(f"{API}/models/workflow-sets/{set_id}").status_code
            == 404
        )

        # Alice leaves the shelf before the undo.
        with server.hub.transaction() as conn:
            conn.execute(
                "DELETE FROM model_file WHERE model_id = ?",
                (ids["alice.safetensors"],),
            )
            conn.execute("DELETE FROM model WHERE id = ?", (ids["alice.safetensors"],))

        restored = _new_set(
            shelf_env,
            name=snapshot["name"],
            members=[
                {"sha256": m["sha256"], "slot": m["slot"], "label": m["label"]}
                for m in snapshot["members"]
            ],
        )
        assert restored["id"] != set_id
        by_sha = {m["sha256"]: m for m in restored["members"]}
        assert by_sha[ckpt_sha]["on_shelf"] is True
        assert restored["checkpoint_ids"] == [ids["base_xl.safetensors"]]
        gone = by_sha[alice_sha]
        assert (gone["on_shelf"], gone["id"], gone["name"], gone["kind"]) == (
            False,
            None,
            "Alice",
            None,
        )
        assert (gone["slot"], gone["label"]) == ("lora", "Alice")

        back = _add_model(
            shelf_env, "adapter", "alice.safetensors", alice_sha, kind="lora"
        )
        member = next(
            m
            for m in _hand_made(shelf_env)[restored["id"]]["members"]
            if m["sha256"] == alice_sha
        )
        assert (member["on_shelf"], member["id"]) == (True, back)
    finally:
        _wipe_sets(server)


def test_a_cloned_set_says_so_and_its_snapshot_keeps_the_mark(shelf_env):
    """The mark is what lets a copy of a set from pictures stay while it still
    matches that set, so it is served and comes back with a delete's snapshot."""
    try:
        made = _new_set(shelf_env, name="Copy", cloned=True)
        assert made["cloned"] is True
        plain = _new_set(shelf_env, name="By hand")
        assert plain["cloned"] is False
        listed = _hand_made(shelf_env)
        assert (listed[made["id"]]["cloned"], listed[plain["id"]]["cloned"]) == (
            True,
            False,
        )
        r = shelf_env.owner.delete(f"{API}/models/workflow-sets/{made['id']}")
        assert r.status_code == 200, r.text
        assert r.json()["deleted"]["cloned"] is True
    finally:
        _wipe_sets(shelf_env.server)


def test_a_set_made_by_edit_set_names_the_card_it_replaces(shelf_env):
    """`replaces` is how the grid draws an edited set in its card's place, so it
    is served on the set, in the list, and on a delete's snapshot for an Undo."""
    try:
        key = "missing:gone.safetensors"
        made = _new_set(shelf_env, name="Edited", replaces=key)
        assert made["replaces"] == key
        plain = _new_set(shelf_env, name="By hand")
        assert plain["replaces"] is None
        listed = _hand_made(shelf_env)
        assert (listed[made["id"]]["replaces"], listed[plain["id"]]["replaces"]) == (
            key,
            None,
        )
        r = shelf_env.owner.delete(f"{API}/models/workflow-sets/{made['id']}")
        assert r.status_code == 200, r.text
        assert r.json()["deleted"]["replaces"] == key
        r = shelf_env.owner.post(
            f"{API}/models/workflow-sets", json={"name": "x", "replaces": ""}
        )
        assert r.status_code == 422, r.text
    finally:
        _wipe_sets(shelf_env.server)


def _held(entry) -> dict[str, dict]:
    """What a served set holds, by member name."""
    return {m["name"]: m for m in entry["members"]}


def test_a_set_on_a_checkpoint_covers_its_pictures_and_holds_what_they_used(
    shelf_env,
):
    """#1972: a set holding only a checkpoint holds every model the pictures
    on it ran with, covers every combination it heads (so the automatic card
    leaves the grid), counts their pictures, and reads automatic."""
    ids = shelf_env.model_ids
    server = shelf_env.server
    try:
        _seed_recipe(
            server,
            "lv-held",
            [("ckpt_name", "base_xl.safetensors"), ("lora_name", "alice.safetensors")],
        )
        _seed_recipe(
            server,
            "lv-extra",
            [
                ("ckpt_name", "base_xl.safetensors"),
                ("lora_name", "alice.safetensors"),
                ("lora_name", "dana.safetensors"),
            ],
        )
        # No picture in THIS library: the set is a hub fact, so it holds the
        # model, but counts nothing for it here.
        _seed_recipe(
            server,
            "lv-elsewhere",
            [
                ("ckpt_name", "base_xl.safetensors"),
                ("model_name", "mystery.safetensors"),
            ],
        )
        for _ in range(2):
            _seed_picture(server, "lv-held", thumbnail_width=64, thumbnail_height=64)
        _seed_picture(server, "lv-extra")

        made = _new_set(
            shelf_env, seen=True, members=[{"model_id": ids["base_xl.safetensors"]}]
        )
        loners = _new_set(
            shelf_env, members=[{"model_id": ids["mystery.safetensors"]}]
        )["id"]

        body = shelf_env.owner.get(f"{API}/models/workflow-sets").json()
        assert [c["covered_by"] for c in body["combinations"]] == [
            [made["id"]],
            [made["id"]],
        ]
        sets = {entry["id"]: entry for entry in body["hand_made"]}
        entry = sets[made["id"]]
        assert (entry["picture_count"], entry["recipes"]) == (3, 2)
        assert entry["covers"]
        held = _held(entry)
        assert set(held) == {"Base XL", "Alice", "Dana", "mystery.safetensors"}
        assert (held["Base XL"]["stored"], held["Base XL"]["origin"]) == (
            True,
            "pictures",
        )
        assert (held["Alice"]["stored"], held["Alice"]["origin"]) == (
            False,
            "pictures",
        )
        assert (held["Alice"]["recipes"], held["Alice"]["picture_count"]) == (2, 3)
        assert (held["Dana"]["picture_count"], held["Dana"]["slot"]) == (1, "lora")
        assert held["mystery.safetensors"]["picture_count"] == 0
        # Made from the card it holds: nothing in it is new to the owner.
        assert not any(m["new"] for m in entry["members"])
        # An undo's create asks nothing of the kind: its models stay new.
        undo = _new_set(
            shelf_env,
            members=[{"model_id": ids["base_xl.safetensors"]}],
            declined=[ADAPTER_NO_BASE_2],
        )
        assert [m["name"] for m in undo["members"] if m["new"]] == [
            "Alice",
            "mystery.safetensors",
        ]
        # And it comes back with what its owner removed, in the one create.
        assert (undo["declined"], [m["name"] for m in undo["removed"]]) == (
            [ADAPTER_NO_BASE_2],
            ["Dana"],
        )
        shelf_env.owner.delete(f"{API}/models/workflow-sets/{undo['id']}")
        assert (entry["automatic"], entry["added"], entry["removed"]) == (
            True,
            0,
            [],
        )
        # The create answered with the same set.
        assert {m["name"] for m in made["members"]} == set(held)

        # A checkpoint no picture used: nothing added, so automatic (#1972).
        bare = _new_set(
            shelf_env,
            members=[{"model_id": ids["mystery.safetensors"], "slot": "checkpoint"}],
        )
        assert (bare["automatic"], bare["added"]) == (True, 0)
        shelf_env.owner.delete(f"{API}/models/workflow-sets/{bare['id']}")
        # No checkpoint: nothing to follow, and not automatic.
        assert loners not in {i for c in body["combinations"] for i in c["covered_by"]}
        assert sets[loners]["picture_count"] == 0
        assert [m["name"] for m in sets[loners]["members"]] == ["mystery.safetensors"]
        assert sets[loners]["automatic"] is False
        assert [entry["id"] for entry in body["hand_made"]] == [loners, made["id"]]

        for name in ("alice.safetensors", "dana.safetensors", "mystery.safetensors"):
            assert ids[name] not in body["no_set"]
        assert ids["bob.safetensors"] in body["no_set"]
    finally:
        _wipe_sets(server)
        _wipe_recipes(server)


def test_a_removed_model_stays_out_and_an_added_one_makes_the_set_custom(shelf_env):
    """Removing a model the pictures used keeps it out of the set however the
    pictures go on using it; Restore and Reset bring the set back to
    automatic by themselves. Adding a removed model brings it back, and the
    add's answer says so, for its undo."""
    ids = shelf_env.model_ids
    server = shelf_env.server
    try:
        for recipe, lora in (("rm-alice", "alice"), ("rm-dana", "dana")):
            _seed_recipe(
                server,
                recipe,
                [
                    ("ckpt_name", "base_xl.safetensors"),
                    ("lora_name", f"{lora}.safetensors"),
                ],
            )
            _seed_picture(server, recipe)
        set_id = _new_set(
            shelf_env, members=[{"model_id": ids["base_xl.safetensors"]}]
        )["id"]

        body = _declines(shelf_env, set_id, [ADAPTER_WITH_BASE])
        assert body["previous"] == []
        entry = body["set"]
        assert "Alice" not in _held(entry)
        assert [m["name"] for m in entry["removed"]] == ["Alice"]
        assert entry["removed"][0]["picture_count"] == 1
        assert entry["automatic"] is False
        # Still the pictures of its checkpoint, every one of them.
        assert entry["picture_count"] == 2
        # Survives a fresh read: nothing about it lives in the client.
        assert "Alice" not in _held(_hand_made(shelf_env)[set_id])

        entry = _declines(shelf_env, set_id, [])["set"]
        assert ("Alice" in _held(entry), entry["automatic"]) == (True, True)

        r = shelf_env.owner.post(
            f"{API}/models/workflow-sets/{set_id}/members",
            json={"members": [{"model_id": ids["bob.safetensors"]}]},
        )
        assert r.status_code == 200, r.text
        entry = r.json()["set"]
        assert _held(entry)["Bob"]["origin"] == "added"
        assert (entry["automatic"], entry["added"]) == (False, 1)
        r = shelf_env.owner.post(
            f"{API}/models/workflow-sets/{set_id}/members/remove",
            json={"sha256": [ADAPTER_WITH_BASE_2]},
        )
        assert r.json()["set"]["automatic"] is True

        # Through the members route too: a model the pictures use is kept out,
        # not deleted and drawn straight back from the base.
        r = shelf_env.owner.post(
            f"{API}/models/workflow-sets/{set_id}/members/remove",
            json={"sha256": [ADAPTER_NO_BASE_2]},
        )
        assert r.status_code == 200, r.text
        assert r.json()["set"]["declined"] == [ADAPTER_NO_BASE_2]
        assert "Dana" not in _held(r.json()["set"])
        r = shelf_env.owner.post(
            f"{API}/models/workflow-sets/{set_id}/members",
            json={"members": [{"model_id": ids["dana.safetensors"]}]},
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert (body["added"], body["undeclined"]) == (
            [ADAPTER_NO_BASE_2],
            [ADAPTER_NO_BASE_2],
        )
        assert body["set"]["declined"] == []
        assert "Dana" in _held(body["set"])
    finally:
        _wipe_sets(server)
        _wipe_recipes(server)


def test_a_model_new_pictures_bring_in_is_new_until_seen(shelf_env):
    ids = shelf_env.model_ids
    server = shelf_env.server
    try:
        _seed_recipe(
            server,
            "nw-old",
            [("ckpt_name", "base_xl.safetensors"), ("lora_name", "alice.safetensors")],
        )
        _seed_picture(server, "nw-old")
        set_id = _new_set(
            shelf_env, seen=True, members=[{"model_id": ids["base_xl.safetensors"]}]
        )["id"]
        _seed_recipe(
            server,
            "nw-new",
            [("ckpt_name", "base_xl.safetensors"), ("lora_name", "dana.safetensors")],
        )
        _seed_picture(server, "nw-new")

        held = _held(_hand_made(shelf_env)[set_id])
        assert (held["Alice"]["new"], held["Dana"]["new"]) == (False, True)
        # Joining by itself is not an owner's change.
        assert _hand_made(shelf_env)[set_id]["automatic"] is True

        r = shelf_env.owner.put(
            f"{API}/models/workflow-sets/{set_id}/seen",
            json={"sha256": [ADAPTER_NO_BASE_2]},
        )
        assert r.status_code == 200, r.text
        assert r.json()["seen"] == [ADAPTER_NO_BASE_2]
        assert _held(_hand_made(shelf_env)[set_id])["Dana"]["new"] is False

        # The delete's snapshot carries what was seen, so an undo can put it
        # back rather than mark it New again.
        r = shelf_env.owner.delete(f"{API}/models/workflow-sets/{set_id}")
        assert r.status_code == 200, r.text
        assert r.json()["deleted"]["seen"] == sorted(
            [ADAPTER_NO_BASE_2, ADAPTER_WITH_BASE]
        )

        r = shelf_env.owner.put(
            f"{API}/models/workflow-sets/999999/seen",
            json={"sha256": [ADAPTER_NO_BASE_2]},
        )
        assert r.status_code == 404, r.text
    finally:
        _wipe_sets(server)
        _wipe_recipes(server)


def test_a_set_holding_the_support_files_does_not_take_a_missing_base_set(shelf_env):
    """Pictures made on a checkpoint the shelf lacks are not credited to a
    hand-made set that merely holds the same LoRA: they keep their own card,
    named after the missing file."""
    server, ids = shelf_env.server, shelf_env.model_ids
    try:
        _seed_recipe(
            server,
            "hm-gone",
            [
                ("ckpt_name", "not-here.safetensors"),
                ("lora_name", "alice.safetensors"),
            ],
        )
        _seed_picture(server, "hm-gone", score=3)
        holder = _new_set(shelf_env, members=[{"model_id": ids["alice.safetensors"]}])[
            "id"
        ]

        body = shelf_env.owner.get(f"{API}/models/workflow-sets").json()

        (gone,) = [c for c in body["combinations"] if c["missing"]]
        assert [m["name"] for m in gone["missing"]] == ["not-here.safetensors"]
        assert gone["covered_by"] == []
        sets = {entry["id"]: entry for entry in body["hand_made"]}
        assert sets[holder]["picture_count"] == 0
    finally:
        _wipe_sets(server)
        _wipe_recipes(server)


def _declines(shelf_env, set_id, sha256s) -> dict:
    r = shelf_env.owner.put(
        f"{API}/models/workflow-sets/{set_id}/declines", json={"sha256": sha256s}
    )
    assert r.status_code == 200, r.text
    return r.json()


@pytest.mark.parametrize("held_twin", [0, 1, None])
def test_a_set_holds_one_of_two_text_encoder_namesakes(shelf_env, held_twin):
    """A recipe naming a text encoder by basename reaches every shelf row of
    that name, but ran with one file: the set holds the one it already has,
    or else the first, never both."""
    ids = shelf_env.model_ids
    server = shelf_env.server
    twins = [
        _add_model(shelf_env, "text_encoder", "qwen3vl_4b.safetensors", sha)
        for sha in ("e1" * 32, "e2" * 32)
    ]
    try:
        _seed_recipe(
            server,
            "twin-te",
            [
                ("ckpt_name", "base_xl.safetensors"),
                ("clip_name", "qwen3vl_4b.safetensors"),
            ],
        )
        _seed_picture(server, "twin-te")
        members = [{"model_id": ids["base_xl.safetensors"]}]
        if held_twin is not None:
            members.append({"model_id": twins[held_twin]})
        set_id = _new_set(shelf_env, members=members)["id"]

        entry = _hand_made(shelf_env)[set_id]
        held = [m["id"] for m in entry["members"] if m["slot"] == "text_encoder"]
        assert held == [twins[held_twin or 0]]
        assert entry["picture_count"] == 1
        assert entry["automatic"] is True
    finally:
        _wipe_sets(server)
        _wipe_recipes(server)
        with server.hub.transaction() as conn:
            conn.executemany("DELETE FROM model WHERE id = ?", [(i,) for i in twins])


def test_a_namesake_reached_through_a_copy_name_is_not_held(shelf_env):
    """A row answers to its copies' basenames too, so two models with
    different stored filenames can both be reached by one recipe name. The
    namesake is the resolver's grouping, not a filename match."""
    ids = shelf_env.model_ids
    server = shelf_env.server
    own = _add_model(shelf_env, "text_encoder", "qwen3vl_4b.safetensors", "e3" * 32)
    alias = _add_model(
        shelf_env, "text_encoder", "qwen3vl_4b_old.safetensors", "e4" * 32
    )
    with server.hub.transaction() as conn:
        conn.execute(
            "INSERT INTO model_file (model_id, model_folder_id, relpath, state, "
            "seen_at) VALUES (?, 1, 'copies/qwen3vl_4b.safetensors', 'present', "
            "'2026-08-09T00:00:00Z')",
            (alias,),
        )
    try:
        _seed_recipe(
            server,
            "alias-te",
            [
                ("ckpt_name", "base_xl.safetensors"),
                ("clip_name", "qwen3vl_4b.safetensors"),
            ],
        )
        _seed_picture(server, "alias-te")
        set_id = _new_set(
            shelf_env,
            members=[{"model_id": ids["base_xl.safetensors"]}, {"model_id": own}],
        )["id"]

        entry = _hand_made(shelf_env)[set_id]
        assert alias not in {m["id"] for m in entry["members"]}
        assert entry["picture_count"] == 1
    finally:
        _wipe_sets(server)
        _wipe_recipes(server)
        with server.hub.transaction() as conn:
            conn.execute("DELETE FROM model_file WHERE model_id = ?", (alias,))
            conn.executemany("DELETE FROM model WHERE id = ?", [(own,), (alias,)])


@pytest.mark.parametrize("held_twin", [0, 1])
def test_a_set_on_either_checkpoint_namesake_holds_its_pictures(shelf_env, held_twin):
    """Two checkpoints one recipe name reaches: the combination is headed by
    whichever comes first, and a set holding either one is its own. It holds
    the LoRAs the pictures used, never the other checkpoint."""
    ids = shelf_env.model_ids
    server = shelf_env.server
    twins = [
        _add_model(shelf_env, "checkpoint", "twin_ckpt.safetensors", sha)
        for sha in ("c1" * 32, "c2" * 32)
    ]
    try:
        _seed_recipe(
            server,
            "twin-ckpt",
            [
                ("ckpt_name", "twin_ckpt.safetensors"),
                ("lora_name", "alice.safetensors"),
                ("lora_name", "dana.safetensors"),
            ],
        )
        _seed_picture(server, "twin-ckpt")
        set_id = _new_set(shelf_env, members=[{"model_id": twins[held_twin]}])["id"]

        body = shelf_env.owner.get(f"{API}/models/workflow-sets").json()
        entry = {e["id"]: e for e in body["hand_made"]}[set_id]
        assert {m["id"] for m in entry["members"]} == {
            twins[held_twin],
            ids["alice.safetensors"],
            ids["dana.safetensors"],
        }
        assert [c["covered_by"] for c in body["combinations"]] == [[set_id]]
    finally:
        _wipe_sets(server)
        _wipe_recipes(server)
        with server.hub.transaction() as conn:
            conn.executemany("DELETE FROM model WHERE id = ?", [(i,) for i in twins])


def test_two_sets_on_one_checkpoint_share_its_pictures(shelf_env):
    """Any number of sets may be on one checkpoint; each follows the same
    pictures and counts them, and the owner's additions keep them apart."""
    ids = shelf_env.model_ids
    server = shelf_env.server
    try:
        _seed_recipe(
            server,
            "two-sets",
            [("ckpt_name", "base_xl.safetensors"), ("lora_name", "alice.safetensors")],
        )
        _seed_picture(server, "two-sets")
        plain = _new_set(shelf_env, members=[{"model_id": ids["base_xl.safetensors"]}])[
            "id"
        ]
        kit = _new_set(
            shelf_env,
            members=[
                {"model_id": ids["base_xl.safetensors"]},
                {"model_id": ids["bob.safetensors"]},
            ],
        )["id"]

        body = shelf_env.owner.get(f"{API}/models/workflow-sets").json()
        assert [sorted(c["covered_by"]) for c in body["combinations"]] == [
            sorted([plain, kit])
        ]
        sets = {e["id"]: e for e in body["hand_made"]}
        assert sets[plain]["picture_count"] == sets[kit]["picture_count"] == 1
        assert (sets[plain]["automatic"], sets[kit]["automatic"]) == (True, False)
        assert set(_held(sets[kit])) == {"Base XL", "Alice", "Bob"}
    finally:
        _wipe_sets(server)
        _wipe_recipes(server)


def test_a_two_checkpoint_set_holds_each_checkpoints_pictures(shelf_env):
    """#1690: a set holding a two-model workflow's pair follows the pictures
    of either checkpoint, and a second checkpoint the pictures used joins the
    Checkpoint slot after the set's own, which still names the set. A
    combination is the checkpoint's that heads it, as the grid names its card:
    the refiner sorts after Base XL here."""
    ids = shelf_env.model_ids
    server = shelf_env.server
    _add_model(
        shelf_env,
        "checkpoint",
        "refiner_xl.safetensors",
        _h("refinerfile"),
        display_name="Refiner XL",
    )
    try:
        _seed_recipe(
            server,
            "tc-pair",
            [
                ("ckpt_name", "base_xl.safetensors"),
                ("ckpt_name", "refiner_xl.safetensors"),
            ],
        )
        _seed_recipe(
            server,
            "tc-second",
            [
                ("unet_name", "mystery.safetensors"),
                ("lora_name", "dana.safetensors"),
            ],
        )
        _seed_picture(server, "tc-pair")
        _seed_picture(server, "tc-second")

        single = _new_set(
            shelf_env, members=[{"model_id": ids["base_xl.safetensors"]}]
        )["id"]
        checkpoints = [
            m["name"]
            for m in _hand_made(shelf_env)[single]["members"]
            if m["slot"] == "checkpoint"
        ]
        assert checkpoints == ["Base XL", "Refiner XL"]
        _wipe_sets(server)

        pair = _new_set(
            shelf_env,
            members=[
                {"model_id": ids["base_xl.safetensors"]},
                {"model_id": ids["mystery.safetensors"], "slot": "checkpoint"},
            ],
        )["id"]
        entry = _hand_made(shelf_env)[pair]
        assert set(_held(entry)) == {
            "Base XL",
            "mystery.safetensors",
            "Refiner XL",
            "Dana",
        }
        assert entry["picture_count"] == 2
    finally:
        _wipe_sets(server)
        _wipe_recipes(server)


def test_a_run_only_combination_joins_the_set(shelf_env):
    """#1565: a combination only ComfyUI ran is evidence like any other, so
    the set on its checkpoint covers it and holds its models."""
    ids = shelf_env.model_ids
    server = shelf_env.server
    try:
        _seed_run(
            server, "run-near", [ids["base_xl.safetensors"], ids["dana.safetensors"]]
        )
        _seed_run(server, "run-held", [ids["base_xl.safetensors"]])
        set_id = _new_set(
            shelf_env, members=[{"model_id": ids["base_xl.safetensors"]}]
        )["id"]

        body = shelf_env.owner.get(f"{API}/models/workflow-sets").json()

        entry = {e["id"]: e for e in body["hand_made"]}[set_id]
        assert set(_held(entry)) == {"Base XL", "Dana"}
        assert entry["history_runs"] == 2
        assert all(c["covered_by"] == [set_id] for c in body["combinations"])
    finally:
        _wipe_sets(server)


def _merge_sets(shelf_env, set_id, others):
    return shelf_env.owner.post(
        f"{API}/models/workflow-sets/{set_id}/merge", json={"set_ids": others}
    )


def test_sets_on_one_checkpoint_merge_and_keep_what_any_of_them_held(shelf_env):
    """A merge joins every member; a model stays removed only if every set had
    removed it; the survivor stays hidden only if every set was. Sets on
    different checkpoints are refused, and the answer is the undo."""
    ids = shelf_env.model_ids
    server = shelf_env.server
    base = {"model_id": ids["base_xl.safetensors"]}
    try:
        kit = _new_set(
            shelf_env, name="Kit", members=[base, {"model_id": ids["bob.safetensors"]}]
        )["id"]
        plain = _new_set(shelf_env, name="Plain", members=[base])["id"]
        elsewhere = _new_set(
            shelf_env,
            members=[{"model_id": ids["mystery.safetensors"], "slot": "checkpoint"}],
        )["id"]
        empty = _new_set(shelf_env)["id"]
        _declines(shelf_env, kit, [ADAPTER_WITH_BASE])
        _declines(shelf_env, plain, [ADAPTER_WITH_BASE, ADAPTER_NO_BASE_2])
        r = shelf_env.owner.put(
            f"{API}/models/workflow-sets/hidden",
            json={"keys": [f"hand:{kit}"], "hidden": True},
        )
        assert r.status_code == 200, r.text

        for others in ([elsewhere], [plain, elsewhere], [empty]):
            r = _merge_sets(shelf_env, kit, others)
            assert r.status_code == 409, r.text
            assert "different checkpoints" in r.json()["detail"]
        assert _merge_sets(shelf_env, kit, [kit]).status_code == 409
        assert _merge_sets(shelf_env, kit, [999999]).status_code == 404
        # A refusal changed nothing.
        assert {kit, plain, elsewhere, empty} <= set(_hand_made(shelf_env))

        r = _merge_sets(shelf_env, kit, [plain])
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["set"]["name"] == "Kit"
        assert body["set"]["declined"] == [ADAPTER_WITH_BASE]
        assert body["previous_declined"] == [ADAPTER_WITH_BASE]
        assert body["added"] == []
        assert body["was_hidden"] is True
        (snapshot,) = body["merged"]
        assert (snapshot["name"], snapshot["hidden"]) == ("Plain", False)
        assert snapshot["declined"] == sorted([ADAPTER_WITH_BASE, ADAPTER_NO_BASE_2])
        sets = _hand_made(shelf_env)
        assert plain not in sets
        assert "Bob" in _held(sets[kit])
        hidden = shelf_env.owner.get(f"{API}/models/workflow-sets").json()[
            "hidden_sets"
        ]
        assert f"hand:{kit}" not in hidden

        # A row its own set had removed does not come in with the merge.
        aside = _new_set(
            shelf_env,
            members=[base, {"model_id": ids["mystery.safetensors"]}],
            declined=[UNKNOWN_HASH],
        )["id"]
        body = _merge_sets(shelf_env, kit, [aside]).json()
        assert body["added"] == []
        assert "mystery.safetensors" not in _held(body["set"])

        # Every one hidden: the result stays hidden.
        again = _new_set(
            shelf_env, members=[base, {"model_id": ids["alice.safetensors"]}]
        )["id"]
        shelf_env.owner.put(
            f"{API}/models/workflow-sets/hidden",
            json={"keys": [f"hand:{kit}", f"hand:{again}"], "hidden": True},
        )
        body = _merge_sets(shelf_env, kit, [again]).json()
        assert body["added"] == [ADAPTER_WITH_BASE]
        assert body["merged"][0]["hidden"] is True
        hidden = shelf_env.owner.get(f"{API}/models/workflow-sets").json()[
            "hidden_sets"
        ]
        assert f"hand:{kit}" in hidden
        assert f"hand:{again}" not in hidden
    finally:
        _wipe_sets(server)


def test_declines_refuse_an_unknown_set_and_a_short_digest(shelf_env):
    r = shelf_env.owner.put(
        f"{API}/models/workflow-sets/999999/declines", json={"sha256": []}
    )
    assert r.status_code == 404, r.text
    try:
        set_id = _new_set(shelf_env)["id"]
        r = shelf_env.owner.put(
            f"{API}/models/workflow-sets/{set_id}/declines", json={"sha256": ["ab"]}
        )
        assert r.status_code == 422, r.text
        # A deleted set takes its declines with it (the hub enforces the key).
        _declines(shelf_env, set_id, [ADAPTER_NO_BASE_2])
        r = shelf_env.owner.delete(f"{API}/models/workflow-sets/{set_id}")
        assert r.status_code == 200, r.text
        # What the owner removed is part of the set, so the undo has it.
        assert r.json()["deleted"]["declined"] == [ADAPTER_NO_BASE_2]
        assert (
            shelf_env.server.hub.fetchone(
                "SELECT COUNT(*) AS n FROM model_workflow_set_decline WHERE set_id = ?",
                (set_id,),
            )["n"]
            == 0
        )
    finally:
        _wipe_sets(shelf_env.server)


# ===========================================================================
# model_folder CRUD + rescan (shelf plan B5, part 2)
# ===========================================================================


# ===========================================================================
# Workflow sets: PixlStash's check and the owner's verdicts
# (docs/ideas/workflow-set-verdicts.md)
# ===========================================================================


def test_check_state_follows_the_spec_table_at_every_boundary():
    """Pure: every state, and each threshold just above and just below."""
    state = verdicts.check_state
    # (together, checked, passing, awaiting, scorer running)
    assert state(0, 0, 0, 0, True) == "none"
    assert state(4, 1, 1, 3, True) == "pending"
    # Nothing left that the scorer could ever score: not pending forever.
    assert state(4, 3, 3, 0, True) == "pass"
    # Still to score, but no scorer: says what it has, never "pending".
    assert state(4, 0, 0, 4, False) == "unavailable"
    # Kept but never checkable (no prompt, or -1.0): unavailable, not pending.
    assert state(2, 0, 0, 0, True) == "unavailable"
    assert state(5, 2, 2, 0, True) == "too_few"
    assert state(5, 3, 0, 0, True) == "fail"
    # The pass share is >= half: exactly half passes, one short of it fails.
    assert state(10, 4, 2, 0, True) == "pass"
    assert state(10, 5, 2, 0, True) == "fail"
    assert state(10, 3, 2, 0, True) == "pass"
    assert state(10, 3, 1, 0, True) == "fail"


def test_a_suspect_needs_every_threshold_and_each_one_alone_refuses_it():
    """Pure: the baseline sits ON every threshold; each case below misses
    exactly one of them by one."""
    suspect = verdicts.is_suspect
    # with 3/5 = 60 % failing, without 1/5 = 20 %: a 40-point gap, 3 failures.
    assert suspect(3, 5, 1, 5)
    # Fewer than 5 pictures with it (3/4 = 75 % vs 20 %: the gap is not why).
    assert not suspect(3, 4, 1, 5)
    # Fewer than 5 without it (3/5 vs 0/4: 60 points, still refused).
    assert not suspect(3, 5, 0, 4)
    # Only 2 failures with it (2/5 = 40 % vs 0/5: 40 points, still refused).
    assert not suspect(2, 5, 0, 5)
    # A 39-point gap: 60 % vs 21 %; 20 % is the 40-point boundary again.
    assert not suspect(3, 5, 21, 100)
    assert suspect(3, 5, 20, 100)


def test_combo_key_is_the_sorted_ids_and_only_that_spelling_is_accepted():
    assert verdicts.combo_key([12, 3, 7]) == "3,7,12"
    assert verdicts.combo_key({7, 12, 3}) == verdicts.combo_key((3, 12, 7, 3))
    assert verdicts.parse_combo_key("3,7,12") == [3, 7, 12]
    for bad in ("7,3", "3,3", "03,7", "", "3,,7", "a", "3, 7", "-1", "0"):
        with pytest.raises(ValueError):
            verdicts.parse_combo_key(bad)


def test_set_checks_sum_every_recipe_holding_the_whole_set():
    """Pure: evidence is the recipes whose models include ALL the members
    (more is fine), a suspect compares those against the recipes holding every
    other member but not it, and a verdict reads its exact key only."""
    # Base 1 with LoRA 2 fails; base 1 alone, and base 1 with LoRA 3, pass.
    recipe_models = {
        "with-2": {1, 2},
        "with-2-and-3": {1, 2, 3},
        "base-only": {1},
        "with-3": {1, 3},
        "another-library": {1, 2},
    }
    evidence = {
        # (kept, checked, passing, awaiting)
        "with-2": (6, 5, 1, 0),
        "with-2-and-3": (2, 2, 0, 0),
        "base-only": (6, 6, 5, 0),
        "with-3": (1, 1, 1, 0),
        # "another-library" made no kept picture here: absent.
    }
    checks = {
        check["combo_key"]: check
        for check in verdicts.set_checks(
            [{2, 1}, [1, 2], {1, 2, 3}, set()],
            recipe_models,
            evidence,
            {"1,2": "no", "1,2,3": "yes"},
            {"1,2": {1: "not_problem"}, "1,2,3": {2: "problem"}},
            scorer_available=True,
        )
    }
    # One entry per distinct set; the empty one is no set.
    assert set(checks) == {"1,2", "1,2,3"}

    pair = checks["1,2"]
    assert pair["member_ids"] == [1, 2]
    assert pair["evidence"] == {"together": 8, "checked": 7, "passing": 1}
    assert pair["check"] == "fail"
    assert pair["verdict"] == "no"
    # LoRA 2: 6 of 7 fail with it, 1 of 7 without it (base-only + with-3).
    assert pair["suspects"] == [
        {
            "model_id": 2,
            "with_failed": 6,
            "with_total": 7,
            "without_failed": 1,
            "without_total": 7,
            "verdict": None,
        }
    ]
    # Base 1 is no suspect (there is nothing "with 2, without 1"), but the
    # owner's answer about it is still served: counts moving never drop one.
    assert pair["member_verdicts"] == [{"model_id": 1, "verdict": "not_problem"}]

    triple = checks["1,2,3"]
    assert triple["evidence"] == {"together": 2, "checked": 2, "passing": 0}
    assert triple["check"] == "too_few"
    # The members changed, so the pair's "no" is not this set's verdict.
    assert triple["verdict"] == "yes"
    assert triple["suspects"] == []  # 2 checked: below every suspect floor
    assert triple["member_verdicts"] == [{"model_id": 2, "verdict": "problem"}]


def test_suspects_are_served_biggest_gap_first():
    """Pure: 9 of 10 fail with all three. Without LoRA 2, 2 of 5 fail (a
    50-point gap); without LoRA 3, none do (90 points), so 3 leads."""
    (check,) = verdicts.set_checks(
        [{1, 2, 3}],
        {"all": {1, 2, 3}, "no-2": {1, 3}, "no-3": {1, 2}},
        {"all": (10, 10, 1, 0), "no-2": (5, 5, 3, 0), "no-3": (5, 5, 5, 0)},
        {},
        {},
        scorer_available=True,
    )
    assert [s["model_id"] for s in check["suspects"]] == [3, 2]


def test_a_changed_member_set_has_no_verdict_and_the_old_one_is_kept():
    checks = verdicts.set_checks(
        [{1, 2, 3}],
        {"r": {1, 2, 3}},
        {"r": (1, 1, 1, 0)},
        {"1,2": "yes"},
        {"1,2": {2: "problem"}},
        scorer_available=True,
    )
    assert checks[0]["verdict"] is None
    assert checks[0]["member_verdicts"] == []


def _scored(server, structural_hash: str, scores) -> list[int]:
    """One picture per score: a float is its prompt match, ``"unscored"`` a
    picture with a prompt not scored yet, ``"no prompt"`` one with none."""
    ids = []
    for score in scores:
        fields = {"comfyui_positive_prompt": "a cat on a sofa"}
        if score == "no prompt":
            fields = {}
        elif score != "unscored":
            fields["prompt_match"] = score
        ids.append(_seed_picture(server, structural_hash, **fields))
    return ids


def _checks(shelf_env) -> dict[str, dict]:
    r = shelf_env.owner.get(f"{API}/models/workflow-sets")
    assert r.status_code == 200, r.text
    return {check["combo_key"]: check for check in r.json()["set_checks"]}


def _adapter_row(shelf_env, filename: str) -> dict:
    rows = shelf_env.owner.get(f"{API}/adapters").json()["adapters"]
    return next(row for row in rows if row["filename"] == filename)


def test_only_what_the_scorer_will_pick_up_is_awaiting(shelf_env):
    """A prompted, unscored picture without an image embedding is never
    scored, so it must not hold its sets pending forever."""
    server = shelf_env.server
    try:
        _seed_picture(server, "sh-await", comfyui_positive_prompt="a cat")
        _seed_picture(
            server,
            "sh-await",
            comfyui_positive_prompt="a cat",
            image_embedding=b"\x00" * 8,
        )
        evidence = server.vault.db.run_immediate_read_task(verdicts.recipe_evidence)
        # (kept, checked, passing, awaiting)
        assert evidence["sh-await"] == (2, 0, 0, 1)
    finally:
        _wipe_recipes(server)


def test_the_grid_serves_each_cards_check_and_the_verdicts_round_trip(shelf_env):
    """Through the route: the card's members are the union of its
    combinations, the counts skip the unscorable, and every verdict written is
    read back where the frontend looks for it, then cleared."""
    ids = shelf_env.model_ids
    base, alice = ids["base_xl.safetensors"], ids["alice.safetensors"]
    try:
        _seed_recipe(
            shelf_env.server,
            "sh-alice",
            [("ckpt_name", "base_xl.safetensors"), ("lora_name", "alice.safetensors")],
        )
        # 3 pass, 1 fails, 1 failed to score (-1), 1 has no prompt: 6 kept,
        # 4 checked, 3 passing. The scorer is detached in this module, so the
        # unscored one cannot make it pending.
        _scored(
            shelf_env.server,
            "sh-alice",
            [0.9, 0.95, 0.8, 0.1, -1.0, "no prompt"],
        )
        _seed_recipe(
            shelf_env.server, "sh-base", [("ckpt_name", "base_xl.safetensors")]
        )
        _scored(shelf_env.server, "sh-base", [0.9])

        key = verdicts.combo_key([base, alice])
        check = _checks(shelf_env)[key]
        assert check["member_ids"] == sorted([base, alice])
        assert check["evidence"] == {"together": 6, "checked": 4, "passing": 3}
        assert check["check"] == "pass"
        assert check["verdict"] is None
        assert check["suspects"] == []

        url = f"{API}/models/workflow-sets/verdicts/{key}"
        r = shelf_env.owner.put(url, json={"verdict": "yes"})
        assert r.status_code == 200, r.text
        assert r.json() == {"combo_key": key, "verdict": "yes", "previous": None}
        r = shelf_env.owner.put(url, json={"verdict": "no"})
        assert r.json()["previous"] == "yes"
        assert _checks(shelf_env)[key]["verdict"] == "no"

        member_url = f"{url}/members/{alice}"
        r = shelf_env.owner.put(member_url, json={"verdict": "problem"})
        assert r.status_code == 200, r.text
        assert r.json() == {
            "combo_key": key,
            "model_id": alice,
            "verdict": "problem",
            "previous": None,
        }
        assert _checks(shelf_env)[key]["member_verdicts"] == [
            {"model_id": alice, "verdict": "problem"}
        ]
        # The model's own card, on the list and on the detail, names the set
        # base model first.
        mark = {"combo_key": key, "names": ["Base XL", "Alice"], "verdict": "problem"}
        assert _adapter_row(shelf_env, "alice.safetensors")["set_verdicts"] == [mark]
        detail = shelf_env.owner.get(f"{API}/adapters/{ADAPTER_WITH_BASE}").json()
        assert detail["set_verdicts"] == [mark]
        # A member's answer marks THAT model, not the others in the set.
        assert _adapter_row(shelf_env, "bob.safetensors")["set_verdicts"] == []

        r = shelf_env.owner.delete(member_url)
        assert r.json()["previous"] == "problem"
        assert r.json()["verdict"] is None
        assert _adapter_row(shelf_env, "alice.safetensors")["set_verdicts"] == []
        r = shelf_env.owner.delete(url)
        assert r.json() == {"combo_key": key, "verdict": None, "previous": "no"}
        assert _checks(shelf_env)[key]["verdict"] is None
    finally:
        _wipe_recipes(shelf_env.server)


def test_a_card_whose_members_change_has_no_verdict_and_keeps_the_old_row(
    shelf_env,
):
    ids = shelf_env.model_ids
    base, alice, dana = (
        ids["base_xl.safetensors"],
        ids["alice.safetensors"],
        ids["dana.safetensors"],
    )
    try:
        _seed_recipe(
            shelf_env.server,
            "sh-alice",
            [("ckpt_name", "base_xl.safetensors"), ("lora_name", "alice.safetensors")],
        )
        _scored(shelf_env.server, "sh-alice", [0.9])
        old = verdicts.combo_key([base, alice])
        url = f"{API}/models/workflow-sets/verdicts/{old}"
        assert shelf_env.owner.put(url, json={"verdict": "yes"}).status_code == 200

        # Dana joins the card: a second combination under the same base.
        _seed_recipe(
            shelf_env.server,
            "sh-dana",
            [("ckpt_name", "base_xl.safetensors"), ("lora_name", "dana.safetensors")],
        )
        _scored(shelf_env.server, "sh-dana", [0.9])
        checks = _checks(shelf_env)
        new = verdicts.combo_key([base, alice, dana])
        assert old not in checks
        assert checks[new]["verdict"] is None
        # No picture used all three together: the spec's "no evidence" state.
        assert checks[new]["check"] == "none"
        # Nothing auto-clears: the old combination's answer is still stored.
        assert (
            shelf_env.server.hub.fetchone(
                "SELECT verdict FROM model_set_verdict WHERE combo_key = ?", (old,)
            )["verdict"]
            == "yes"
        )
    finally:
        _wipe_recipes(shelf_env.server)


def test_a_suspect_member_is_served_with_its_counts(shelf_env):
    """Base alone passes; with Alice it fails. Alice is the suspect, the base
    is not, and the owner's answer rides on the suspect entry."""
    ids = shelf_env.model_ids
    base, alice = ids["base_xl.safetensors"], ids["alice.safetensors"]
    try:
        _seed_recipe(
            shelf_env.server,
            "sh-alice",
            [("ckpt_name", "base_xl.safetensors"), ("lora_name", "alice.safetensors")],
        )
        _scored(shelf_env.server, "sh-alice", [0.1, 0.1, 0.1, 0.1, 0.9])
        _seed_recipe(
            shelf_env.server, "sh-base", [("ckpt_name", "base_xl.safetensors")]
        )
        _scored(shelf_env.server, "sh-base", [0.9, 0.9, 0.9, 0.9, 0.1])
        key = verdicts.combo_key([base, alice])
        assert (
            shelf_env.owner.put(
                f"{API}/models/workflow-sets/verdicts/{key}/members/{alice}",
                json={"verdict": "not_problem"},
            ).status_code
            == 200
        )
        check = _checks(shelf_env)[key]
        assert check["check"] == "fail"
        assert check["suspects"] == [
            {
                "model_id": alice,
                "with_failed": 4,
                "with_total": 5,
                "without_failed": 1,
                "without_total": 5,
                "verdict": "not_problem",
            }
        ]
    finally:
        _wipe_recipes(shelf_env.server)


def test_a_verdict_refuses_a_key_it_cannot_store_and_a_model_not_in_it(shelf_env):
    ids = shelf_env.model_ids
    base, alice, bob = (
        ids["base_xl.safetensors"],
        ids["alice.safetensors"],
        ids["bob.safetensors"],
    )
    root = f"{API}/models/workflow-sets/verdicts"
    unsorted = f"{max(base, alice)},{min(base, alice)}"
    for path in (f"{root}/{unsorted}", f"{root}/{base},{base}", f"{root}/x"):
        r = shelf_env.owner.put(path, json={"verdict": "yes"})
        assert r.status_code == 422, f"{path}: {r.status_code} {r.text}"
    key = verdicts.combo_key([base, alice])
    # A verdict word from the other vocabulary is a 422 too.
    assert (
        shelf_env.owner.put(f"{root}/{key}", json={"verdict": "problem"}).status_code
        == 422
    )
    # Bob is on the shelf but not in the set; 999999 is not on the shelf.
    r = shelf_env.owner.put(f"{root}/{key}/members/{bob}", json={"verdict": "problem"})
    assert r.status_code == 404, r.text
    r = shelf_env.owner.put(f"{root}/{base},999999", json={"verdict": "yes"})
    assert r.status_code == 404, r.text
    assert shelf_env.server.hub.fetchall("SELECT * FROM model_set_verdict") == []
    assert shelf_env.server.hub.fetchall("SELECT * FROM model_set_member_verdict") == []
    # An answer naming a model that left the shelf can still be cleared.
    gone = f"{base},999999"
    with shelf_env.server.hub.transaction() as conn:
        conn.execute("INSERT INTO model_set_verdict VALUES (?, 'yes', 'then')", (gone,))
        conn.execute(
            "INSERT INTO model_set_member_verdict VALUES (?, 999999, 'problem', 'then')",
            (gone,),
        )
    r = shelf_env.owner.delete(f"{root}/{gone}/members/999999")
    assert r.status_code == 200, r.text
    assert r.json()["previous"] == "problem"
    r = shelf_env.owner.delete(f"{root}/{gone}")
    assert r.status_code == 200, r.text
    assert r.json()["previous"] == "yes"
    assert shelf_env.server.hub.fetchall("SELECT * FROM model_set_verdict") == []
    assert shelf_env.server.hub.fetchall("SELECT * FROM model_set_member_verdict") == []


def test_verdict_routes_answer_the_owner_and_refuse_tokens(shelf_env):
    """Both directions on all four verdict routes, each against a real route,
    with an in-scope read in front of every refusal."""
    ids = shelf_env.model_ids
    base, alice = ids["base_xl.safetensors"], ids["alice.safetensors"]
    key = verdicts.combo_key([base, alice])
    set_path = f"/api/v1/models/workflow-sets/verdicts/{key}"
    member_path = f"{set_path}/members/{alice}"
    set_template = "/api/v1/models/workflow-sets/verdicts/{combo_key}"
    member_template = f"{set_template}/members/{{model_id}}"
    routes = (
        ("PUT", set_path, set_template, {"json": {"verdict": "yes"}}),
        ("PUT", member_path, member_template, {"json": {"verdict": "problem"}}),
        ("DELETE", member_path, member_template, {}),
        ("DELETE", set_path, set_template, {}),
    )
    scoped = bearer_client(
        shelf_env.server,
        mint_read_token(
            shelf_env.owner,
            "verdicts character token",
            resource_type="character",
            resource_id=shelf_env.character_id,
        ),
    )
    unscoped = bearer_client(
        shelf_env.server, mint_read_token(shelf_env.owner, "verdicts read token")
    )
    anon = TestClient(shelf_env.server.api)
    for client in (scoped, unscoped):
        assert client.get(f"{API}/pictures").status_code == 200
    for method, path, template, kwargs in routes:
        assert_real_route(shelf_env.server.api, method, path, template)
        for client in (scoped, unscoped):
            r = client.request(method, path, **kwargs)
            assert r.status_code == 403, f"{method} {path}: {r.status_code}"
        r = anon.request(method, path, **kwargs)
        assert r.status_code == 401, f"{method} {path}: {r.status_code}"
        r = shelf_env.owner.request(method, path, **kwargs)
        assert r.status_code == 200, f"{method} {path}: {r.text}"
    # The refusals wrote nothing: only the owner's PUTs did, and the DELETEs
    # took them out again.
    assert shelf_env.server.hub.fetchall("SELECT * FROM model_set_verdict") == []
    for client in (scoped, unscoped):
        assert client.get(f"{API}/models/workflow-sets").status_code == 403


def _new_folder_path(tmp_root: str, name: str) -> str:
    path = os.path.join(tmp_root, name)
    os.makedirs(path, exist_ok=True)
    return path


def test_registering_a_folder_derives_movable_and_owner(shelf_env, tmp_path):
    """``movable`` and ``owner`` follow from ``kind`` and are not caller inputs:
    offering them would let a caller register a combination that means nothing."""
    r = shelf_env.owner.post(
        f"{API}/model-folders",
        json={"path": _new_folder_path(str(tmp_path), "loras")},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["kind"], body["movable"], body["owner"]) == ("user", "per_item", None)

    r = shelf_env.owner.post(
        f"{API}/model-folders",
        json={"path": _new_folder_path(str(tmp_path), "runs"), "kind": "source"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["kind"], body["movable"], body["owner"]) == (
        "source",
        "external",
        "ai-toolkit",
    )


def test_managed_and_foreign_folders_are_not_creatable_over_http(shelf_env, tmp_path):
    """PixlStash registers those for itself (tagger artifacts, InsightFace, the
    HuggingFace cache); a hand-made row would collide with that registration."""
    for kind in ("managed", "foreign", "nonsense"):
        r = shelf_env.owner.post(
            f"{API}/model-folders",
            json={"path": _new_folder_path(str(tmp_path), f"k-{kind}"), "kind": kind},
        )
        assert r.status_code == 400, f"{kind}: {r.status_code} {r.text}"


def test_registering_the_same_folder_twice_conflicts(shelf_env, tmp_path):
    path = _new_folder_path(str(tmp_path), "dupe")
    assert (
        shelf_env.owner.post(f"{API}/model-folders", json={"path": path}).status_code
        == 200
    )
    r = shelf_env.owner.post(f"{API}/model-folders", json={"path": path})
    assert r.status_code == 409, r.text


def test_a_system_directory_is_refused(shelf_env):
    r = shelf_env.owner.post(f"{API}/model-folders", json={"path": "/etc"})
    assert r.status_code == 400, r.text


def test_a_symlink_into_a_system_directory_is_refused(shelf_env, tmp_path):
    """The blocklist is a string comparison, so it has to run on the resolved
    path: ``/home/u/models-link -> /etc`` passes the lexical check, and the scan
    then walks /etc because ``os.walk`` follows the *top-level* link. ``GET
    /adapters`` is reachable from any network location, so the walk's filenames
    leave the host.
    """
    assert_real_route(shelf_env.server.api, "POST", f"{API}/model-folders")
    link = tmp_path / "models-link"
    try:
        link.symlink_to("/etc", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available here")

    r = shelf_env.owner.post(f"{API}/model-folders", json={"path": str(link)})
    assert r.status_code == 400, r.text
    # The refusal must be the blocklist's, not an incidental 4xx: a generic
    # failure here would leave the bypass open the moment the incident changed.
    assert "restricted system directory" in r.json()["detail"], r.text
    registered = {
        row["path"]
        for row in shelf_env.owner.get(f"{API}/model-folders").json()["folders"]
    }
    assert registered == {"/models/loras"}, registered


def test_a_symlink_to_an_allowed_folder_registers_at_its_resolved_path(
    shelf_env, tmp_path
):
    """The positive direction: resolving must refuse system directories without
    refusing a symlinked model folder, which is an ordinary way to keep adapters
    on a second drive. The row stores the resolved path, so it names the
    directory the scanner actually walks."""
    real = tmp_path / "real-loras"
    real.mkdir()
    link = tmp_path / "linked-loras"
    try:
        link.symlink_to(real, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available here")

    r = shelf_env.owner.post(f"{API}/model-folders", json={"path": str(link)})
    assert r.status_code == 200, r.text
    assert r.json()["path"] == os.path.realpath(str(real))

    assert _await_scan(shelf_env, r.json()["id"])["scan_status"] == "completed"


def test_pick_up_registers_a_late_file_only_when_asked(shelf_env, tmp_path):
    """A model that landed after its folder's last scan (#1985): looking finds
    it and writes nothing, registering puts it on the shelf, a folder that is
    taken from or built in is never looked in, a file still arriving is left,
    and a running move holds the registration back."""
    hub = shelf_env.server.hub
    loras = tmp_path / "loras"
    downloads = tmp_path / "downloads"
    builtin = tmp_path / "builtin"
    for folder in (loras, downloads, builtin):
        folder.mkdir()
    with hub.transaction() as conn:
        folder_id = conn.execute(
            "INSERT INTO model_folder (path, kind, movable, created_at) "
            "VALUES (?, 'user', 'per_item', '2026-08-09T00:00:00Z')",
            (str(loras),),
        ).lastrowid
        conn.execute(
            "INSERT INTO model_folder (path, kind, movable, created_at) "
            "VALUES (?, 'downloads', 'external', '2026-08-09T00:00:00Z')",
            (str(downloads),),
        )
        conn.execute(
            "INSERT INTO model_folder (path, kind, owner, movable, created_at) "
            "VALUES (?, 'user', ?, 'per_item', '2026-08-09T00:00:00Z')",
            (str(builtin), builtin_models.BUILTIN_OWNER),
        )
    settled = time.time() - 60
    for folder in (loras, downloads, builtin):
        os.utime(
            write_adapter(folder / "Late.safetensors", name="Late"), (settled,) * 2
        )
    write_adapter(loras / "arriving.safetensors", name="Arriving")
    url = f"{API}/model-folders/pick-up"
    assert_real_route(shelf_env.server.api, "POST", url)
    body = {"files": ["sdxl\\late.safetensors", "arriving.safetensors"]}

    looked = shelf_env.owner.post(url, json=body)

    assert looked.status_code == 200, looked.text
    assert looked.json()["files"] == [
        {"folder_id": folder_id, "relpath": "Late.safetensors", "model_id": None}
    ]
    count = "SELECT COUNT(*) AS n FROM model_file WHERE model_folder_id = ?"
    assert hub.fetchone(count, (folder_id,))["n"] == 0

    with SHELF_IO_LOCK:
        held = shelf_env.owner.post(url, json={**body, "add": True})
    assert held.json()["files"][0]["model_id"] is None
    assert hub.fetchone(count, (folder_id,))["n"] == 0

    picked = shelf_env.owner.post(url, json={**body, "add": True})

    assert picked.status_code == 200, picked.text
    (file,) = picked.json()["files"]
    row = hub.fetchone(
        "SELECT model_id, state FROM model_file WHERE model_folder_id = ?",
        (folder_id,),
    )
    assert (row["model_id"], row["state"]) == (file["model_id"], "present")
    assert shelf_env.owner.post(url, json=body).json()["files"] == []


def test_pick_up_does_not_look_in_a_folder_the_path_rules_now_refuse(
    shelf_env, tmp_path, monkeypatch
):
    """The rules are checked when a folder is saved, so a row saved before a rule
    existed, or whose link has come to lead where they refuse, would otherwise
    be walked; the folder beside it is still looked in."""
    hub = shelf_env.server.hub
    folder_ids = {}
    for name in ("refused", "allowed"):
        folder = tmp_path / name
        folder.mkdir()
        late = write_adapter(folder / "Late.safetensors", name="Late")
        os.utime(late, (time.time() - 60,) * 2)
        with hub.transaction() as conn:
            folder_ids[name] = conn.execute(
                "INSERT INTO model_folder (path, kind, movable, created_at) "
                "VALUES (?, 'user', 'per_item', '2026-08-09T00:00:00Z')",
                (str(folder),),
            ).lastrowid
    # On macOS tmp_path is under /private/var/folders, which the aliases allow.
    monkeypatch.setattr(reference_folder_validator, "_RESOLVED_ALIASES", frozenset())
    monkeypatch.setattr(
        reference_folder_validator,
        "_get_blocklist",
        lambda: frozenset({os.path.realpath(tmp_path / "refused")}),
    )

    looked = shelf_env.owner.post(
        f"{API}/model-folders/pick-up", json={"files": ["late.safetensors"]}
    )

    assert looked.status_code == 200, looked.text
    assert [file["folder_id"] for file in looked.json()["files"]] == [
        folder_ids["allowed"]
    ]


def test_the_list_says_why_the_path_rules_refuse_a_folder(
    shelf_env, tmp_path, monkeypatch
):
    """The scan skips a refused folder with only a log line, so the list carries
    the reason; the folder beside it carries none."""
    hub = shelf_env.server.hub
    folder_ids = {}
    for name in ("refused", "allowed"):
        folder = tmp_path / name
        folder.mkdir()
        with hub.transaction() as conn:
            folder_ids[name] = conn.execute(
                "INSERT INTO model_folder (path, kind, movable, created_at) "
                "VALUES (?, 'user', 'per_item', '2026-08-09T00:00:00Z')",
                (str(folder),),
            ).lastrowid
    monkeypatch.setattr(reference_folder_validator, "_RESOLVED_ALIASES", frozenset())
    monkeypatch.setattr(
        reference_folder_validator,
        "_get_blocklist",
        lambda: frozenset({os.path.realpath(tmp_path / "refused")}),
    )

    r = shelf_env.owner.get(f"{API}/model-folders")

    assert r.status_code == 200, r.text
    refused = {row["id"]: row.get("refused") for row in r.json()["folders"]}
    assert "restricted system directory" in (refused[folder_ids["refused"]] or "")
    assert refused[folder_ids["allowed"]] is None


def test_a_path_that_is_not_a_directory_is_refused(shelf_env, tmp_path):
    """An existing directory or nothing: a file or a missing path registers a
    folder that can only ever scan as unreachable."""
    a_file = tmp_path / "adapter.safetensors"
    a_file.write_bytes(b"not a folder")
    for candidate in (str(a_file), str(tmp_path / "does-not-exist")):
        r = shelf_env.owner.post(f"{API}/model-folders", json={"path": candidate})
        assert r.status_code == 400, f"{candidate}: {r.status_code} {r.text}"
        assert "not a directory" in r.json()["detail"], r.text


def test_the_filesystem_root_is_refused(shelf_env):
    """``/`` is absolute, is no blocklist entry and is prefixed by none, so the
    blocklist alone admits it - and a rescan of it then stats every file on every
    mounted volume and SHA-256s every adapter on the machine, with a server
    restart as the only off switch. It is refused for containing the vault."""
    assert_real_route(shelf_env.server.api, "POST", f"{API}/model-folders")
    r = shelf_env.owner.post(f"{API}/model-folders", json={"path": "/"})
    assert r.status_code == 409, r.text
    detail = r.json()["detail"]
    assert shelf_env.server.vault.image_root in detail, r.text
    assert "is inside this folder" in detail, r.text


class _FolderPaths:
    """``requests.get`` stand-in answering ComfyUI's ``/internal/folder_paths``."""

    def __init__(self, folder_paths: dict):
        self.folder_paths = folder_paths
        self.urls: list[str] = []

    def __call__(self, url, timeout=None, allow_redirects=True, proxies=None):
        assert allow_redirects is False, "a redirect names a host nobody vetted"
        assert proxies == comfyui_service.NO_PROXY
        self.urls.append(url)
        return SimpleNamespace(status_code=200, json=lambda: self.folder_paths)


def test_comfyui_model_roots_collapse_categories_to_their_root(monkeypatch):
    """Two categories under one parent make that parent the root; a category
    alone keeps itself, so a ``loras:`` entry pointing at a home folder does not
    put the whole home folder on the shelf. ``custom_nodes`` names the install,
    and a node pack's own bundled folders never make the pack a models root."""
    fake = _FolderPaths(
        {
            "checkpoints": ["/comfy/models/checkpoints"],
            "loras": ["/comfy/models/loras", "/data/my-loras", "/comfy/custom_nodes2"],
            "vae": ["/comfy/models/vae", "/comfy/models/vae/extra"],
            "custom_nodes": ["/comfy/custom_nodes"],
            "kjnodes_fonts": ["/comfy/custom_nodes/comfyui-kjnodes/fonts"],
            "intrinsic_loras": ["/comfy/custom_nodes/comfyui-kjnodes/intrinsic_loras"],
            "configs": "not a list",
        }
    )
    monkeypatch.setattr(comfyui_service.requests, "get", fake)
    assert comfyui_service.comfyui_model_roots("http://comfy:8188") == [
        "/comfy/custom_nodes2",
        "/comfy/models",
        "/data/my-loras",
    ]
    assert fake.urls == ["http://comfy:8188/internal/folder_paths"]


def test_comfyui_model_roots_group_by_category_not_by_folder_count(monkeypatch):
    """Two folders of one category under a parent are not a models root: the
    parent is somebody's home or data drive. A Windows ComfyUI's paths group
    the same way on any backend, and its node-pack folders are matched without
    regard to case."""
    fake = _FolderPaths(
        {
            "loras": ["/home/me/loras-a", "/home/me/loras-b"],
            "checkpoints": ["C:\\ComfyUI\\models\\checkpoints"],
            "vae": ["C:\\ComfyUI\\models\\vae"],
            "custom_nodes": ["C:\\ComfyUI\\custom_nodes"],
            "kjnodes_fonts": ["c:\\COMFYUI\\Custom_Nodes\\kj\\fonts"],
            "intrinsic_loras": ["c:\\COMFYUI\\Custom_Nodes\\kj\\loras"],
        }
    )
    monkeypatch.setattr(comfyui_service.requests, "get", fake)
    assert comfyui_service.comfyui_model_roots("http://comfy:8188/") == [
        "/home/me/loras-a",
        "/home/me/loras-b",
        "C:\\ComfyUI\\models",
    ]
    assert fake.urls == ["http://comfy:8188/internal/folder_paths"]


def test_comfyui_model_roots_is_empty_when_comfyui_cannot_be_asked(monkeypatch):
    def refuse(url, **kwargs):
        raise comfyui_service.requests.ConnectionError("refused")

    monkeypatch.setattr(comfyui_service.requests, "get", refuse)
    assert comfyui_service.comfyui_model_roots("http://comfy:8188") == []


def test_saving_a_comfyui_url_puts_its_model_folder_on_the_shelf(
    shelf_env, tmp_path, monkeypatch
):
    """The connect gesture registers ComfyUI's models root as a user folder and
    queues its scan. A path ComfyUI reports that this machine cannot see is
    skipped, not an error: the URL save still succeeds."""
    models = tmp_path / "ComfyUI" / "models"
    for category in ("checkpoints", "loras"):
        (models / category).mkdir(parents=True)
    fake = _FolderPaths(
        {
            "checkpoints": [str(models / "checkpoints")],
            "loras": [str(models / "loras"), str(tmp_path / "not-here" / "x" / "y")],
        }
    )
    monkeypatch.setattr(comfyui_service.requests, "get", fake)

    def registered() -> dict[str, dict]:
        r = shelf_env.owner.get(f"{API}/model-folders")
        assert r.status_code == 200, r.text
        return {row["path"]: row for row in r.json()["folders"]}

    root = os.path.realpath(str(models))
    try:
        r = shelf_env.owner.patch(
            f"{API}/users/me/config", json={"comfyui_url": "http://127.0.0.1:18188/"}
        )
        assert r.status_code == 200, r.text
        deadline = time.monotonic() + 10
        while root not in registered() and time.monotonic() < deadline:
            time.sleep(0.05)
        folders = registered()
        assert root in folders, folders
        assert fake.urls == ["http://127.0.0.1:18188/internal/folder_paths"]
        assert folders[root]["kind"] == "user"
        assert folders[root]["scan_status"] is not None, folders[root]
        assert not any("not-here" in path for path in folders), folders
    finally:
        shelf_env.owner.patch(f"{API}/users/me/config", json={"comfyui_url": None})


def test_only_a_comfyui_on_this_computer_names_model_folders(shelf_env, monkeypatch):
    """The paths are ComfyUI's own filesystem's. From another host they name
    directories on a machine this is not, so they are not even asked for."""
    fake = _FolderPaths({"checkpoints": ["/home/me/models/checkpoints"]})
    monkeypatch.setattr(comfyui_service.requests, "get", fake)
    for elsewhere in ("http://8.8.8.8:8188/", f"http://{LAN_IPV4}:8188/"):
        assert (
            model_folders_routes.register_comfyui_model_folders(
                shelf_env.server, elsewhere
            )
            == []
        )
    assert fake.urls == []


def test_the_home_folder_from_comfyui_is_never_put_on_the_shelf(
    shelf_env, tmp_path, monkeypatch
):
    """Two categories directly under the home folder collapse to the home
    folder itself: a scan of everything the person owns. Nothing else refuses
    it (``/`` is already refused for containing the library), so this rule is
    the one under test. HOME points at a stand-in so a failure cannot walk the
    real one."""
    home = tmp_path / "home"
    for name in ("checkpoints", "loras"):
        (home / name).mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    fake = _FolderPaths(
        {"checkpoints": [str(home / "checkpoints")], "loras": [str(home / "loras")]}
    )
    monkeypatch.setattr(comfyui_service.requests, "get", fake)
    before = {
        row["path"]
        for row in shelf_env.owner.get(f"{API}/model-folders").json()["folders"]
    }
    try:
        assert (
            model_folders_routes.register_comfyui_model_folders(
                shelf_env.server, "http://127.0.0.1:18188"
            )
            == []
        )
    finally:
        after = {
            row["path"]: row["id"]
            for row in shelf_env.owner.get(f"{API}/model-folders").json()["folders"]
        }
        for path, folder_id in after.items():
            if path not in before:
                shelf_env.owner.delete(f"{API}/model-folders/{folder_id}")
    assert set(after) == before, after


def test_a_comfyui_root_that_is_not_a_directory_is_skipped_and_the_rest_added(
    shelf_env, tmp_path, monkeypatch
):
    """ComfyUI's answer is an outside party's: a root with a NUL byte in it
    names no directory and sorts ahead of the real models root here."""
    models = tmp_path / "ComfyUI" / "models"
    for category in ("checkpoints", "loras"):
        (models / category).mkdir(parents=True)
    fake = _FolderPaths(
        {
            "checkpoints": [str(models / "checkpoints")],
            "loras": [str(models / "loras")],
            "vae": [f"{tmp_path}{os.sep}0\x00vae"],
        }
    )
    monkeypatch.setattr(comfyui_service.requests, "get", fake)
    root = os.path.realpath(str(models))
    try:
        added = model_folders_routes.register_comfyui_model_folders(
            shelf_env.server, "http://127.0.0.1:18188"
        )
    finally:
        folders = {
            row["path"]: row["id"]
            for row in shelf_env.owner.get(f"{API}/model-folders").json()["folders"]
        }
        if root in folders:
            shelf_env.owner.delete(f"{API}/model-folders/{folders[root]}")
    assert added == [folders[root]]


def test_the_vault_data_folder_is_refused(shelf_env):
    image_root = shelf_env.server.vault.image_root
    r = shelf_env.owner.post(f"{API}/model-folders", json={"path": image_root})
    assert r.status_code == 409, r.text
    assert r.json()["detail"] == f"This is the PixlStash data folder ({image_root}).", (
        r.text
    )


def test_a_folder_containing_the_vault_data_folder_names_it(shelf_env):
    """The reported case (#1986): the library kept inside Downloads, and
    Downloads offered as a model folder."""
    image_root = shelf_env.server.vault.image_root
    downloads = os.path.dirname(os.path.normpath(image_root))
    r = shelf_env.owner.post(f"{API}/model-folders", json={"path": downloads})
    assert r.status_code == 409, r.text
    assert r.json()["detail"] == (
        f"The PixlStash data folder ({image_root}) is inside this folder. "
        "Pick a folder that does not contain your library."
    ), r.text


def test_a_folder_inside_the_vault_data_folder_names_it(shelf_env):
    """The refusal says which folder and which way round (#1986): a library
    kept inside Downloads used to answer a bare "overlaps"."""
    image_root = shelf_env.server.vault.image_root
    inner = os.path.join(image_root, "issue-1986-models")
    os.makedirs(inner, exist_ok=True)
    try:
        r = shelf_env.owner.post(f"{API}/model-folders", json={"path": inner})
    finally:
        os.rmdir(inner)
    assert r.status_code == 409, r.text
    assert r.json()["detail"] == (
        f"This folder is inside the PixlStash data folder ({image_root})."
    ), r.text


def test_a_folder_overlapping_a_registered_one_is_refused_in_both_directions(
    shelf_env, tmp_path
):
    """Two roots over the same files give every file a ``model_file`` row per
    root: double-counted in ``file_count`` and in a model's locations, and walked
    twice by the scanner. Nesting is refused whichever way round it arrives."""
    parent = _new_folder_path(str(tmp_path), "nest")
    child = _new_folder_path(parent, "inner")
    grandparent = str(tmp_path)

    assert (
        shelf_env.owner.post(f"{API}/model-folders", json={"path": parent}).status_code
        == 200
    )

    r = shelf_env.owner.post(f"{API}/model-folders", json={"path": child})
    assert r.status_code == 409, r.text
    assert "inside a registered model folder" in r.json()["detail"], r.text

    r = shelf_env.owner.post(f"{API}/model-folders", json={"path": grandparent})
    assert r.status_code == 409, r.text
    assert "is inside this path" in r.json()["detail"], r.text


def test_a_folder_beside_a_registered_one_still_registers(shelf_env, tmp_path):
    """The positive control for the containment rule: siblings do not overlap,
    and refusing them would be its own regression."""
    assert (
        shelf_env.owner.post(
            f"{API}/model-folders", json={"path": _new_folder_path(str(tmp_path), "a")}
        ).status_code
        == 200
    )
    r = shelf_env.owner.post(
        f"{API}/model-folders", json={"path": _new_folder_path(str(tmp_path), "b")}
    )
    assert r.status_code == 200, r.text


def test_folder_list_counts_copies_and_reports_the_seeded_folder(shelf_env):
    r = shelf_env.owner.get(f"{API}/model-folders")
    assert r.status_code == 200, r.text
    folders = {row["path"]: row for row in r.json()["folders"]}
    assert folders["/models/loras"]["file_count"] == len(_SEED_MODELS)


def _folder_tools(shelf_env) -> dict[str, object]:
    r = shelf_env.owner.get(f"{API}/model-folders")
    assert r.status_code == 200, r.text
    return {row["path"]: row["tool"] for row in r.json()["folders"]}


def test_the_huggingface_cache_is_ours_only_while_it_holds_only_our_repos(
    shelf_env, tmp_path, monkeypatch
):
    """The cache is shared with every other tool on the machine, so one repo
    PixlStash did not download is enough to make it HuggingFace's."""
    cache = tmp_path / "hf-cache"
    cache.mkdir()
    monkeypatch.setenv(builtin_caches.HUGGINGFACE_CACHE_DIR_ENV, str(cache))
    with shelf_env.server.hub.transaction() as conn:
        conn.execute(
            "INSERT INTO model_folder (id, path, kind, owner, movable, created_at) "
            "VALUES (7, ?, 'foreign', 'pixlstash', 'fixed', "
            "'2026-08-16T00:00:00Z')",
            (str(cache),),
        )
    # Holding nothing yet is not evidence that it is ours.
    assert _folder_tools(shelf_env)[str(cache)] == "HuggingFace"

    with shelf_env.server.hub.transaction() as conn:
        engine = conn.execute(
            "INSERT INTO model (file_kind, filename, provenance, created_at) "
            "VALUES ('engine', 'ours', 'builtin', '2026-08-16T00:00:00Z')"
        ).lastrowid
        conn.execute(
            "INSERT INTO model_file (model_id, model_folder_id, relpath, state, "
            "seen_at) VALUES (?, 7, 'models--ours', 'present', "
            "'2026-08-16T00:00:00Z')",
            (engine,),
        )
    assert _folder_tools(shelf_env)[str(cache)] == "PixlStash"

    with shelf_env.server.hub.transaction() as conn:
        theirs = conn.execute(
            "INSERT INTO model (file_kind, filename, provenance, created_at) "
            "VALUES ('checkpoint', 'theirs', 'builtin', '2026-08-16T00:00:00Z')"
        ).lastrowid
        conn.execute(
            "INSERT INTO model_file (model_id, model_folder_id, relpath, state, "
            "seen_at) VALUES (?, 7, 'models--theirs', 'present', "
            "'2026-08-16T00:00:00Z')",
            (theirs,),
        )
    assert _folder_tools(shelf_env)[str(cache)] == "HuggingFace"


def test_a_stability_matrix_models_folder_is_labelled_through_its_symlink(
    shelf_env, tmp_path, monkeypatch
):
    """StabilityMatrix's ``Models`` is often a symlink to a bigger drive, and a
    folder is registered at its resolved path, so the library alone would miss
    it. Its ComfyUI package's folders sit inside the library itself."""
    library = tmp_path / "StabilityMatrix"
    comfy_models = library / "Packages" / "ComfyUI" / "models"
    comfy_models.mkdir(parents=True)
    drive = tmp_path / "drive" / "StabilityMatrix"
    drive.mkdir(parents=True)
    (library / "Models").symlink_to(drive, target_is_directory=True)
    config = tmp_path / "config" / "StabilityMatrix"
    config.mkdir(parents=True)
    (config / "library.json").write_text(json.dumps({"LibraryPath": str(library)}))
    monkeypatch.setattr(
        model_folders_routes, "user_config_dir", lambda *a, **k: str(config)
    )

    for path, kind in (
        (str(library / "Models"), "user"),
        (str(comfy_models), "user"),
        (_new_folder_path(str(tmp_path), "loras"), "user"),
        (_new_folder_path(str(tmp_path), "runs"), "source"),
    ):
        r = shelf_env.owner.post(
            f"{API}/model-folders", json={"path": path, "kind": kind}
        )
        assert r.status_code == 200, r.text

    tools = _folder_tools(shelf_env)
    assert tools[os.path.realpath(drive)] == "StabilityMatrix"
    assert tools[os.path.realpath(comfy_models)] == "StabilityMatrix"
    assert tools[os.path.realpath(tmp_path / "loras")] is None
    assert tools[os.path.realpath(tmp_path / "runs")] == "ai-toolkit"

    # A relative library path would resolve against the server's working
    # directory, so it labels nothing rather than the wrong folders.
    (config / "library.json").write_text(json.dumps({"LibraryPath": "StabilityMatrix"}))
    monkeypatch.chdir(tmp_path)
    assert _folder_tools(shelf_env)[os.path.realpath(comfy_models)] is None


def test_patch_changes_the_bind_path_but_never_the_registered_path(shelf_env):
    r = shelf_env.owner.patch(
        f"{API}/model-folders/1",
        json={"host_path": "/host/models", "delete_after_import": True},
    )
    assert r.status_code == 200, r.text
    assert r.json()["host_path"] == "/host/models"
    assert r.json()["delete_after_import"] is True
    assert r.json()["path"] == "/models/loras"

    # `path` is not a field on the update schema at all: relocating a folder is
    # a copy-verify-repoint operation (B7), not an edit.
    r = shelf_env.owner.patch(f"{API}/model-folders/1", json={"path": "/elsewhere"})
    assert r.status_code == 422, r.text


def test_forgetting_a_folder_tombstones_and_keeps_every_model(shelf_env):
    """Shelf plan §7: removal drops the location rows and keeps the model rows
    with their curation, which is what lets it skip a confirmation prompt. If
    this ever hard-deletes, the confirmation has to come back."""
    before = shelf_env.owner.get(f"{API}/adapters").json()["adapters"]
    assert _names(before) == {
        "alice.safetensors",
        "bob.safetensors",
        "sd_xl_noname.safetensors",
        "dana.safetensors",
    }

    r = shelf_env.owner.delete(f"{API}/model-folders/1")
    assert r.status_code == 200, r.text
    assert r.json()["tombstoned_files"] == len(_SEED_MODELS)

    after = shelf_env.owner.get(f"{API}/adapters").json()["adapters"]
    assert _names(after) == _names(before), (
        "forgetting a folder deleted model rows; the shelf's no-confirmation "
        "rule depends on this being a tombstone"
    )
    assert all(row["locations"] == [] for row in after)
    # Identity, not just count: the curation survived, which is the whole point.
    assert {row["filename"]: row["display_name"] for row in after} == {
        row["filename"]: row["display_name"] for row in before
    }
    assert shelf_env.owner.get(f"{API}/model-folders").json()["folders"] == []


def test_a_scan_of_a_missing_folder_completes_and_does_not_raise(shelf_env):
    """The seeded folder does not exist on disk, so the scan marks it
    unreachable."""
    row = shelf_env.server.hub.fetchone(
        "SELECT path, kind FROM model_folder WHERE id = 1"
    )
    assert model_folders_routes.queue_model_folder_scan(
        shelf_env.server, 1, row["path"], row["kind"]
    )
    assert _await_scan(shelf_env, 1)["scan_status"] == "completed", (
        "an unreadable folder is a scan that succeeded and recorded "
        "'unreachable', not a scan that failed"
    )


def test_a_source_folder_is_never_scanned(shelf_env, tmp_path):
    """`source` folders are taken FROM, never catalogued in place: registering
    one queues no scan, and the background scan never picks it."""
    r = shelf_env.owner.post(
        f"{API}/model-folders",
        json={"path": _new_folder_path(str(tmp_path), "src"), "kind": "source"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["scan_status"] is None, r.text
    assert r.json()["id"] not in {
        row["id"] for row in scanned_folders(shelf_env.server.hub)
    }
    # The positive control: a plain folder is both.
    r = shelf_env.owner.post(
        f"{API}/model-folders", json={"path": _new_folder_path(str(tmp_path), "own")}
    )
    assert r.json()["scan_status"] in {"pending", "running", "completed"}, r.text
    assert r.json()["id"] in {
        row["id"] for row in scanned_folders(shelf_env.server.hub)
    }


def test_the_background_scan_of_the_huggingface_cache_drops_a_deleted_repo(
    shelf_env, tmp_path, monkeypatch
):
    """The cache is declared, never walked, so its background scan is the
    declaration again. Before it was, a repo deleted from the cache stayed
    `present` until the server restarted."""
    import huggingface_hub

    cache = tmp_path / "hf-rescan"
    cache.mkdir()
    monkeypatch.setenv(builtin_caches.HUGGINGFACE_CACHE_DIR_ENV, str(cache))

    def _repo(name, size):
        return SimpleNamespace(
            repo_id=f"org/{name}",
            repo_type="model",
            repo_path=str(cache / f"models--org--{name}"),
            size_on_disk=size,
            revisions=(),
        )

    repos = [_repo("keep", 100), _repo("drop", 32_000)]
    monkeypatch.setattr(
        huggingface_hub,
        "scan_cache_dir",
        lambda _path: SimpleNamespace(repos=list(repos)),
    )
    folder_id = builtin_caches.declare_huggingface_cache(
        shelf_env.server.hub, str(cache)
    )

    def _states():
        return {
            row["relpath"]: row["state"]
            for row in shelf_env.server.hub.fetchall(
                "SELECT relpath, state FROM model_file WHERE model_folder_id = ?",
                (folder_id,),
            )
        }

    try:
        assert _states() == {
            "models--org--keep": "present",
            "models--org--drop": "present",
        }
        repos.pop()

        # The finder hands it out like any folder, on the timer.
        finder = ModelFolderScanFinder(shelf_env.server.hub)
        finder._due = lambda _interval: True
        with shelf_env.server.hub.transaction() as conn:
            conn.execute(
                "UPDATE model_folder SET last_checked = NULL WHERE id = ?",
                (folder_id,),
            )
        task = None
        while (candidate := finder.find_task()) is not None:
            if candidate.folder_id == folder_id:
                task = candidate
            candidate.status = TaskStatus.COMPLETED
        assert task is not None, "the cache was never handed out"

        # A move holds the slot: that pass is skipped, not declared under it.
        monkeypatch.setattr(model_folder_scan_task, "_REDECLARE_WAIT_S", 0.01)
        with SHELF_IO_LOCK:
            assert task._run_task()["declared"] is False
        assert _states()["models--org--drop"] == "present"

        assert task._run_task()["declared"] is True
        assert _states() == {
            "models--org--keep": "present",
            "models--org--drop": "missing",
        }
    finally:
        rows = shelf_env.server.hub.fetchall(
            "SELECT model_id FROM model_file WHERE model_folder_id = ?", (folder_id,)
        )
        with shelf_env.server.hub.transaction() as conn:
            conn.execute(
                "UPDATE model_file SET state = 'missing' WHERE model_folder_id = ?",
                (folder_id,),
            )
        model_shelf_service.forget_models(
            shelf_env.server.hub, [int(row["model_id"]) for row in rows]
        )
        with shelf_env.server.hub.transaction() as conn:
            conn.execute("DELETE FROM model_folder WHERE id = ?", (folder_id,))


def test_one_downloads_folder_is_taken_from_and_never_scanned(shelf_env, tmp_path):
    """The Downloads folder is watched, not catalogued: its models are moved
    into the default folder, so a scan or a destination there means nothing."""
    r = shelf_env.owner.post(
        f"{API}/model-folders",
        json={"path": _new_folder_path(str(tmp_path), "dl"), "kind": "downloads"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["kind"], body["movable"], body["is_default"]) == (
        "downloads",
        "external",
        False,
    )
    # The owner's own folder, labelled by its kind: no tool chip, and above all
    # not "PixlStash", which a downloads row would get by falling through.
    assert body["tool"] is None, body
    folder_id = body["id"]

    r = shelf_env.owner.post(
        f"{API}/model-folders",
        json={"path": _new_folder_path(str(tmp_path), "dl2"), "kind": "downloads"},
    )
    assert r.status_code == 409, r.text
    # The positive control: the refusal is about the kind, not the path.
    r = shelf_env.owner.post(
        f"{API}/model-folders", json={"path": _new_folder_path(str(tmp_path), "dl2")}
    )
    assert r.status_code == 200, r.text

    assert body["scan_status"] is None, body
    assert folder_id not in {row["id"] for row in scanned_folders(shelf_env.server.hub)}
    r = shelf_env.owner.patch(
        f"{API}/model-folders/{folder_id}", json={"is_default": True}
    )
    assert r.status_code == 400, r.text


def test_a_downloads_folder_that_loses_a_race_is_a_409(
    shelf_env, tmp_path, monkeypatch
):
    """Another registration landing between the route's check and its insert
    is refused by the hub's index and reported as the same 409, not a 500."""
    rival = _new_folder_path(str(tmp_path), "rival")
    real_conflicts = model_folders_routes._validate_folder_conflicts

    def rival_lands_first(server, path):
        real_conflicts(server, path)
        with server.hub.transaction() as conn:
            conn.execute(
                "INSERT INTO model_folder (path, kind, movable, created_at) "
                "VALUES (?, 'downloads', 'external', '2026-10-14T00:00:00Z')",
                (rival,),
            )

    monkeypatch.setattr(
        model_folders_routes, "_validate_folder_conflicts", rival_lands_first
    )
    r = shelf_env.owner.post(
        f"{API}/model-folders",
        json={"path": _new_folder_path(str(tmp_path), "mine"), "kind": "downloads"},
    )
    assert r.status_code == 409, r.text
    assert "Downloads folder is already set" in r.json()["detail"]
    rows = shelf_env.owner.get(f"{API}/model-folders").json()["folders"]
    assert [row["path"] for row in rows if row["kind"] == "downloads"] == [rival]


def test_exactly_one_folder_is_the_default_and_it_moves(shelf_env, tmp_path):
    """Marking a folder unmarks the last one; unmarking hands it back."""
    ids = [
        shelf_env.owner.post(
            f"{API}/model-folders",
            json={"path": _new_folder_path(str(tmp_path), name)},
        ).json()["id"]
        for name in ("first", "second")
    ]

    def defaults():
        rows = shelf_env.owner.get(f"{API}/model-folders").json()["folders"]
        return [row["id"] for row in rows if row["is_default"]]

    # The seeded hub has no managed store, so nothing is the default yet.
    assert defaults() == []
    for folder_id in (ids[0], ids[1]):
        r = shelf_env.owner.patch(
            f"{API}/model-folders/{folder_id}", json={"is_default": True}
        )
        assert r.status_code == 200, r.text
        assert r.json()["is_default"] is True
        assert defaults() == [folder_id]

    r = shelf_env.owner.patch(
        f"{API}/model-folders/{ids[1]}", json={"is_default": False}
    )
    assert r.status_code == 200, r.text
    assert defaults() == []


def test_downloads_follow_the_default_until_a_folder_is_marked(shelf_env, tmp_path):
    """The download folder is the default folder until the owner marks one;
    unmarking hands it back, and a folder taken from cannot be it."""
    ids = [
        shelf_env.owner.post(
            f"{API}/model-folders",
            json={"path": _new_folder_path(str(tmp_path), name)},
        ).json()["id"]
        for name in ("default", "downloads-here")
    ]

    def targets():
        rows = shelf_env.owner.get(f"{API}/model-folders").json()["folders"]
        return [row["id"] for row in rows if row["is_download_target"]]

    shelf_env.owner.patch(f"{API}/model-folders/{ids[0]}", json={"is_default": True})
    assert targets() == [ids[0]]
    r = shelf_env.owner.patch(
        f"{API}/model-folders/{ids[1]}", json={"is_download_target": True}
    )
    assert r.status_code == 200, r.text
    assert r.json()["is_download_target"] is True
    assert targets() == [ids[1]]
    # Unmarking another folder leaves the mark where it is.
    shelf_env.owner.patch(
        f"{API}/model-folders/{ids[0]}", json={"is_download_target": False}
    )
    assert targets() == [ids[1]]
    shelf_env.owner.patch(
        f"{API}/model-folders/{ids[1]}", json={"is_download_target": False}
    )
    assert targets() == [ids[0]]

    source_id = shelf_env.owner.post(
        f"{API}/model-folders",
        json={"path": _new_folder_path(str(tmp_path), "src"), "kind": "source"},
    ).json()["id"]
    r = shelf_env.owner.patch(
        f"{API}/model-folders/{source_id}", json={"is_download_target": True}
    )
    assert r.status_code == 400, r.text
    assert targets() == [ids[0]]


def test_a_model_download_lands_on_the_shelf_and_is_reported(
    shelf_env, tmp_path, monkeypatch
):
    """Started over the API, followed in /workers/progress, registered when done."""
    folder = _new_folder_path(str(tmp_path), "dl")
    folder_id = shelf_env.owner.post(
        f"{API}/model-folders", json={"path": folder}
    ).json()["id"]
    shelf_env.owner.patch(
        f"{API}/model-folders/{folder_id}", json={"is_download_target": True}
    )
    os.makedirs(os.path.join(folder, "loras"))
    source = tmp_path / "source.safetensors"
    write_adapter(source)
    with serve_bytes(source.read_bytes()) as url:
        monkeypatch.setattr(
            model_downloads,
            "download_source",
            lambda file: {"url": url, "directory": "loras"},
        )
        r = shelf_env.owner.post(
            f"{API}/model-downloads", json={"file": "Fetched.safetensors"}
        )
        assert r.status_code == 200, r.text
        download_id = r.json()["id"]
        deadline = time.monotonic() + 20
        while True:
            progress = shelf_env.owner.get(f"{API}/workers/progress").json()
            mine = [d for d in progress["downloads"] if d["id"] == download_id]
            assert mine, progress["downloads"]
            if mine[0]["status"] != "running" or time.monotonic() > deadline:
                break
            time.sleep(0.1)
    assert mine[0]["status"] == "done", mine
    assert os.path.isfile(os.path.join(folder, "loras", "Fetched.safetensors"))
    row = shelf_env.server.hub.fetchone(
        "SELECT model_id FROM model_file WHERE model_folder_id = ? AND relpath = ?",
        (folder_id, "loras/Fetched.safetensors"),
    )
    assert row is not None and row["model_id"] == mine[0]["model_id"]

    monkeypatch.undo()
    r = shelf_env.owner.post(
        f"{API}/model-downloads", json={"file": "my_own_merge_v3.safetensors"}
    )
    assert r.status_code == 404, r.text
    # A link is never taken from the caller.
    r = shelf_env.owner.post(
        f"{API}/model-downloads",
        json={"file": "x.safetensors", "url": "https://example.com/x"},
    )
    assert r.status_code == 422, r.text


def test_a_patch_whose_second_write_fails_moves_no_default(shelf_env, tmp_path):
    """The default flag and the other fields commit together: a write that
    fails part-way (simulated by a trigger) leaves the default where it was."""
    folder_id = shelf_env.owner.post(
        f"{API}/model-folders", json={"path": _new_folder_path(str(tmp_path), "t")}
    ).json()["id"]
    with shelf_env.server.hub.transaction() as conn:
        conn.execute(
            "CREATE TRIGGER test_refuse_delete_after_import BEFORE UPDATE OF "
            "delete_after_import ON model_folder BEGIN "
            "SELECT RAISE(ABORT, 'simulated write failure'); END"
        )
    try:
        with pytest.raises(Exception, match="simulated write failure"):
            shelf_env.owner.patch(
                f"{API}/model-folders/{folder_id}",
                json={"is_default": True, "delete_after_import": True},
            )
    finally:
        with shelf_env.server.hub.transaction() as conn:
            conn.execute("DROP TRIGGER IF EXISTS test_refuse_delete_after_import")
    rows = shelf_env.owner.get(f"{API}/model-folders").json()["folders"]
    assert [row["id"] for row in rows if row["is_default"]] == []


def test_a_refused_patch_changes_nothing(shelf_env, tmp_path):
    """A body that is refused in part is refused whole: the default does not
    move when the host path beside it is rejected, nor onto a folder that
    cannot be one."""
    folder_id = shelf_env.owner.post(
        f"{API}/model-folders", json={"path": _new_folder_path(str(tmp_path), "f")}
    ).json()["id"]
    r = shelf_env.owner.patch(
        f"{API}/model-folders/{folder_id}",
        json={"is_default": True, "host_path": "relative/path"},
    )
    assert r.status_code == 400, r.text
    source_id = shelf_env.owner.post(
        f"{API}/model-folders",
        json={"path": _new_folder_path(str(tmp_path), "src"), "kind": "source"},
    ).json()["id"]
    r = shelf_env.owner.patch(
        f"{API}/model-folders/{source_id}", json={"is_default": True}
    )
    assert r.status_code == 400, r.text
    rows = shelf_env.owner.get(f"{API}/model-folders").json()["folders"]
    assert [row["id"] for row in rows if row["is_default"]] == []


def test_unknown_folder_id_is_404_on_every_mutator(shelf_env):
    assert (
        shelf_env.owner.patch(f"{API}/model-folders/999999", json={}).status_code == 404
    )
    assert shelf_env.owner.delete(f"{API}/model-folders/999999").status_code == 404


# ---- authorization: the read tier vs the §16.3 locality tier ---------------

_FOLDER_MUTATORS = (
    ("POST", f"{API}/model-folders", {"json": {"path": "/tmp/pixlstash-authz-probe"}}),
    ("PATCH", f"{API}/model-folders/1", {"json": {}}),
    ("DELETE", f"{API}/model-folders/1", {}),
    (
        "POST",
        f"{API}/model-folders/pick-up",
        {"json": {"files": ["probe.safetensors"]}},
    ),
    # The seeded folder's path is not on disk, so the local positive control
    # answers 404 here and creates nothing.
    (
        "POST",
        f"{API}/model-folders/1/dirs",
        {"json": {"path": "", "name": "authz-probe"}},
    ),
    # A dry run of a directory that does not exist: 404, and it reads nothing.
    (
        "POST",
        f"{API}/model-folders/1/dirs/remove",
        {"json": {"path": "authz-probe", "dry_run": True}},
    ),
)


def _xff(ip: str) -> dict:
    return {"X-Forwarded-For": ip}


def test_folder_list_is_owner_only_in_both_directions(shelf_env):
    assert shelf_env.owner.get(f"{API}/model-folders").status_code == 200

    token = mint_read_token(shelf_env.owner, "folder list probe")
    client = bearer_client(shelf_env.server, token)
    assert client.get(f"{API}/pictures").status_code == 200, (
        "the READ token is dead; the refusal below would prove nothing"
    )
    assert client.get(f"{API}/model-folders").status_code == 403


def test_local_owner_reaches_every_folder_mutator(shelf_env):
    """The positive direction of the §16.3 tier: loopback, RFC1918 LAN and
    Tailscale CGNAT all pass. Over-blocking is its own regression, and the
    Tailscale case is the one that was a false deny before the scoped predicate."""
    for method, path, kwargs in _FOLDER_MUTATORS:
        for headers in ({}, _xff(LAN_IPV4), _xff("100.64.0.5")):
            r = shelf_env.owner.request(method, path, headers=headers, **kwargs)
            assert "restricted to local" not in r.text, (
                f"{method} {path} from {headers or 'loopback'} was refused as "
                f"non-local: {r.status_code} {r.text}"
            )


def test_remote_owner_is_refused_on_every_folder_mutator_naming_the_flag(shelf_env):
    """The negative direction. A public client IP is 403'd and the message names
    ``allow_remote_host_ops``, exactly as the reference-folder block does."""
    for method, path, kwargs in _FOLDER_MUTATORS:
        r = shelf_env.owner.request(method, path, headers=_xff("8.8.8.8"), **kwargs)
        assert r.status_code == 403, f"{method} {path}: {r.status_code} {r.text}"
        assert "allow_remote_host_ops" in r.text, (
            f"{method} {path} denied without naming the setting that enables it: "
            f"{r.text}"
        )


def test_remote_owner_is_admitted_when_the_flag_is_set(shelf_env):
    """The flag is what separates this tier from the loopback red line; if it did
    nothing here, the tier would silently be the stricter one."""
    config = shelf_env.server.auth._server_config
    previous = config.get("allow_remote_host_ops")
    config["allow_remote_host_ops"] = True
    try:
        for method, path, kwargs in _FOLDER_MUTATORS:
            r = shelf_env.owner.request(method, path, headers=_xff("8.8.8.8"), **kwargs)
            assert "restricted to local" not in r.text, (
                f"{method} {path} stayed refused with allow_remote_host_ops=true: "
                f"{r.status_code} {r.text}"
            )
    finally:
        if previous is None:
            config.pop("allow_remote_host_ops", None)
        else:
            config["allow_remote_host_ops"] = previous


def test_share_tokens_never_reach_a_folder_mutator(shelf_env):
    """No share token reaches these four, and this pins **which layer** says so.

    Be precise about what this proves, because the alternative is a decorative
    test. All four mutators are non-GET, and the auth middleware blocks every
    non-GET for a READ token ahead of routing; every resource-scoped token is a
    READ token (``ALL``+``resource_type`` is refused at mint and fail-closed at
    the middleware). So the 403 below is the **middleware's**, and the gate's
    ``LOCAL_OWNER_ONLY`` owner half is defence in depth that no HTTP request can
    observe independently - there exists no credential that reaches the gate on
    these routes and fails its owner check. Verified by mutation: deleting
    ``_enforce_unscoped_owner`` from the gate's ``LOCAL_OWNER_ONLY`` branch does
    **not** turn this file red, and that is a property of the system rather than
    a hole in this test. It is flagged to the adversarial review rather than
    papered over, and it is not specific to the shelf.

    **What is NOT true - corrected by the 2026-08-09 security review:** the tier
    is not all non-GET. ``GET /filesystem/browse`` and
    ``GET /reference-folders/detect-sidecars`` are both ``LOCAL_OWNER_ONLY``, and
    for those two the middleware's non-GET rule says nothing. What refuses a
    share token there is ``READ_BLOCKED_GET_PATHS``, a hand-maintained frozenset
    with no guardrail tying it to ``ROUTE_POLICIES``: the review dropped one path
    from it and a resource-scoped READ token got a full host filesystem listing
    (200, not 403). So the reasoning above holds for **these four routes**
    because they are non-GET, not for the tier. A GET added to the tier without
    a matching ``READ_BLOCKED_GET_PATHS`` entry is a real hole and nothing goes
    red. Tracked as a follow-up; do not read this docstring as saying the tier
    is safe by construction.

    **Updated 2026-08-15:** "nothing goes red" is no longer true of this file.
    ``test_no_share_token_can_download_a_model_file`` covers a GET on this tier
    directly - ``GET /adapters/{sha256}/file``, whose templated path
    ``READ_BLOCKED_GET_PATHS`` could not match in any case - and deleting
    ``_enforce_unscoped_owner`` from the gate's ``LOCAL_OWNER_ONLY`` branch
    fails it. The gap the paragraph above describes is real for a *new*
    undeclared GET; it is not currently unmeasured.

    What this test does own: the block is real, the credential is live, and the
    routes exist. ``assert_real_route`` is load-bearing - middleware answers 403
    before routing, so a renamed route would 403 identically and the assertion
    would dissolve into nothing.
    """
    token = mint_read_token(
        shelf_env.owner,
        "folder mutator probe",
        resource_type="character",
        resource_id=shelf_env.character_id,
    )
    client = bearer_client(shelf_env.server, token)
    assert client.get(f"{API}/pictures").status_code == 200, (
        "the scoped token is dead; the refusals below would prove nothing"
    )
    for method, path, kwargs in _FOLDER_MUTATORS:
        assert_real_route(shelf_env.server.api, method, path)
        r = client.request(method, path, **kwargs)
        assert r.status_code == 403, f"{method} {path}: {r.status_code} {r.text}"


# ===========================================================================
# A scan is a task, not a thread
# ===========================================================================

_TERMINAL_SCAN_STATES = ("completed", "failed", "cancelled")


def _register_folder_with_adapters(shelf_env, tmp_path, name, count) -> tuple[int, str]:
    """Register a folder holding *count* real adapters, which queues its first
    scan. Returns ``(id, path)``."""
    folder = tmp_path / name
    folder.mkdir()
    for index in range(count):
        write_adapter(folder / f"a{index}.safetensors")
    r = shelf_env.owner.post(f"{API}/model-folders", json={"path": str(folder)})
    assert r.status_code == 200, r.text
    return r.json()["id"], str(folder)


def _await_scan(shelf_env, folder_id, timeout=30.0) -> dict:
    """Poll the folder list until this folder's scan reaches a terminal state."""
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        for row in shelf_env.owner.get(f"{API}/model-folders").json()["folders"]:
            if row["id"] != folder_id:
                continue
            last = row
            if row["scan_status"] in _TERMINAL_SCAN_STATES:
                return row
        time.sleep(0.02)
    raise AssertionError(f"the scan never settled; last seen: {last}")


def test_a_scan_is_a_task_with_progress_a_denominator_and_one_scan_per_folder(
    shelf_env, tmp_path, monkeypatch
):
    """The three things the bare daemon thread could not give.

    It ran unobserved: a 57 GB folder is minutes of hashing with nothing to
    show, a crash looked exactly like a slow read, and the thread was alive at
    interpreter shutdown - the shape #856's teardown gate exists to catch. As a
    ``TaskRunner`` task the scan reports file progress on the same
    ``/workers/progress`` lane every other task uses, and the runner owns its
    lifecycle.

    The scan is held inside ``_describe`` so the in-flight assertions are made
    against a genuinely running task rather than a race. Registering the folder
    is what queues it.
    """
    started = threading.Event()
    release = threading.Event()
    ran_on = []
    original = ModelFolderScanner._describe

    def blocking(self, abs_path, relpath, known, result):
        ran_on.append(threading.current_thread().name)
        started.set()
        assert release.wait(30), "the held scan was never released"
        return original(self, abs_path, relpath, known, result)

    monkeypatch.setattr(ModelFolderScanner, "_describe", blocking)

    folder_id, path = _register_folder_with_adapters(shelf_env, tmp_path, "held", 3)
    try:
        assert started.wait(30), "the submitted task never reached the scanner"

        # The task runner owns it. Not a thread this route spawned and forgot.
        assert ran_on[0].startswith("vault-task-runner"), ran_on

        lane = shelf_env.owner.get(f"{API}/workers/progress").json()["workers"][
            "ModelFolderScanTask"
        ]
        assert lane["running"] is True, lane
        # The denominator is known before the first (potentially multi-GB) hash,
        # which is the whole point of materialising the walk.
        assert (lane["total"], lane["current"]) == (3, 0), lane

        # One scan per folder: the background scan cannot claim a second one
        # while this is running, rather than reading the same bytes again.
        assert (
            model_folder_scan_task.claim_scan(
                shelf_env.server.hub, folder_id, path, "user"
            )
            is None
        )
        assert not model_folders_routes.queue_model_folder_scan(
            shelf_env.server, folder_id, path, "user"
        )
    finally:
        # Inside the try, so an assertion that fires still releases the held
        # scan instead of parking a TaskRunner slot on release.wait(30). The
        # wait for it to settle belongs in here too: released but unawaited,
        # the scan is still running on the same progress lane the next test
        # reads.
        release.set()
        row = _await_scan(shelf_env, folder_id)

    assert row["scan_status"] == "completed", row
    assert row["scan_error"] is None, row
    assert row["file_count"] == 3, row
    assert row["last_checked"] is not None, row

    # Terminal, so the lane goes quiet again - over-reporting a finished scan as
    # running is its own regression.
    lane = shelf_env.owner.get(f"{API}/workers/progress").json()["workers"][
        "ModelFolderScanTask"
    ]
    assert lane["running"] is False, lane


def test_a_crashed_scan_reports_failed_rather_than_looking_slow(
    shelf_env, tmp_path, monkeypatch
):
    """The scanner logs its exception and returns without stamping
    ``last_checked``, so a timestamp cannot tell a crash from a slow read - which
    is why the UI had to guess with a ten-minute ceiling. The task's status can.
    """

    def die(self, *args, **kwargs):
        raise RuntimeError("the drive went away mid-scan")

    monkeypatch.setattr(ModelFolderScanner, "scan_folder", die)

    folder_id, _ = _register_folder_with_adapters(shelf_env, tmp_path, "doomed", 2)

    row = _await_scan(shelf_env, folder_id)
    assert row["scan_status"] == "failed", row
    assert "the drive went away mid-scan" in (row["scan_error"] or ""), row
    # The evidence that the timestamp alone was never enough.
    assert row["last_checked"] is None, row


def test_a_scan_counts_the_links_it_skipped(shelf_env, tmp_path, monkeypatch):
    """``system`` stands in for ``/etc``. A link skipped on a folder's first
    scan gets no row, so the folder's answer is the one place to count it."""
    system = tmp_path / "system"
    system.mkdir()
    write_adapter(system / "inside.safetensors")
    monkeypatch.setattr(
        model_folder_scanner, "_LINK_BLOCKLIST", (os.path.realpath(system),)
    )
    folder = tmp_path / "linked"
    folder.mkdir()
    try:
        (folder / "inside.safetensors").symlink_to(system / "inside.safetensors")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available here")

    r = shelf_env.owner.post(f"{API}/model-folders", json={"path": str(folder)})
    assert r.status_code == 200, r.text

    row = _await_scan(shelf_env, r.json()["id"])
    assert row["scan_status"] == "completed", row
    assert row["skipped_links"] == 1, row


def test_forgetting_a_folder_forgets_the_scan_recorded_against_it(shelf_env, tmp_path):
    """SQLite reuses rowids, so a remembered scan outliving its folder would let
    a folder registered later inherit a previous one's outcome."""
    folder_id, _ = _register_folder_with_adapters(shelf_env, tmp_path, "shortlived", 1)
    assert _await_scan(shelf_env, folder_id)["scan_status"] == "completed"

    r = shelf_env.owner.delete(f"{API}/model-folders/{folder_id}")
    assert r.status_code == 200, r.text
    assert model_folder_scan_task.scan_state(folder_id) == (None, None, None)


# ===========================================================================
# PUT /adapters/{sha256}/attachments - the assignment path (B5, part 3)
# ===========================================================================


def _attachments_url(sha256: str) -> str:
    return f"{API}/adapters/{sha256}/attachments"


def test_put_attachments_replaces_the_whole_set(shelf_env):
    """PUT, not PATCH: the shelf hands over the state it wants. Computing a delta
    client-side would let two open tabs interleave into a set neither chose."""
    _attach(shelf_env.server, ADAPTER_WITH_BASE, "set", shelf_env.set_id)

    r = shelf_env.owner.put(
        _attachments_url(ADAPTER_WITH_BASE),
        json=[{"entity_type": "character", "entity_id": shelf_env.character_id}],
    )
    assert r.status_code == 200, r.text
    assert r.json()["attachments"] == [
        {"entity_type": "character", "entity_id": shelf_env.character_id}
    ], "the pre-existing set attachment survived a full replacement"

    # And the list route agrees, which is what the shelf will actually render.
    rows = shelf_env.owner.get(f"{API}/adapters").json()["adapters"]
    by_name = {row["filename"]: row for row in rows}
    assert by_name["alice.safetensors"]["attachments"] == [
        {"entity_type": "character", "entity_id": shelf_env.character_id}
    ]


def test_put_empty_list_detaches_everything(shelf_env):
    _attach(shelf_env.server, ADAPTER_WITH_BASE, "character", shelf_env.character_id)
    r = shelf_env.owner.put(_attachments_url(ADAPTER_WITH_BASE), json=[])
    assert r.status_code == 200, r.text
    assert r.json()["attachments"] == []


def test_put_deduplicates_on_the_composite_key(shelf_env):
    r = shelf_env.owner.put(
        _attachments_url(ADAPTER_WITH_BASE),
        json=[
            {"entity_type": "character", "entity_id": shelf_env.character_id},
            {"entity_type": "character", "entity_id": shelf_env.character_id},
        ],
    )
    assert r.status_code == 200, r.text
    assert len(r.json()["attachments"]) == 1


def test_put_refuses_an_entity_that_does_not_exist_and_writes_nothing(shelf_env):
    """``adapter_attachment`` carries no foreign key - it cannot, its other end
    is in the hub - so a typo'd id would sit there invisible and permanent.
    The check runs before the delete, so a refused call is a no-op."""
    _attach(shelf_env.server, ADAPTER_WITH_BASE, "character", shelf_env.character_id)

    r = shelf_env.owner.put(
        _attachments_url(ADAPTER_WITH_BASE),
        json=[{"entity_type": "character", "entity_id": 999999}],
    )
    assert r.status_code == 404, r.text

    r = shelf_env.owner.get(f"{API}/adapters/{ADAPTER_WITH_BASE}")
    assert r.json()["attachments"] == [
        {"entity_type": "character", "entity_id": shelf_env.character_id}
    ], "a refused attachment write still wiped the existing set"


def test_put_refuses_a_list_longer_than_the_ceiling(shelf_env):
    """Every element is a ``session.get`` inside one ``DBPriority.IMMEDIATE``
    vault transaction, which is the queue every other write waits behind, so an
    unbounded body is a stall any authenticated caller can trigger. Refused by
    validation, before the handler opens that transaction."""
    over = [
        {"entity_type": "character", "entity_id": shelf_env.character_id}
        for _ in range(MAX_ATTACHMENTS_PER_MODEL + 1)
    ]
    r = shelf_env.owner.put(_attachments_url(ADAPTER_WITH_BASE), json=over)
    assert r.status_code == 422, r.text

    # The positive control: a list at the ceiling still writes. Over-blocking a
    # legitimate assignment would be its own regression.
    at_limit = over[:MAX_ATTACHMENTS_PER_MODEL]
    r = shelf_env.owner.put(_attachments_url(ADAPTER_WITH_BASE), json=at_limit)
    assert r.status_code == 200, r.text


def test_put_refuses_an_attachment_carrying_an_unrecognised_key(shelf_env):
    """The response model allows extra keys so an old client keeps reading a
    newer server. A request is the other direction: an unrecognised key is a
    typo, and accepting it silently turns a misspelled ``entity_id`` into a
    no-op the user reads as success."""
    r = shelf_env.owner.put(
        _attachments_url(ADAPTER_WITH_BASE),
        json=[
            {
                "entity_type": "character",
                "entity_id": shelf_env.character_id,
                "entitiy_id": 999999,
            }
        ],
    )
    assert r.status_code == 422, r.text


def test_put_refuses_an_unknown_entity_type(shelf_env):
    r = shelf_env.owner.put(
        _attachments_url(ADAPTER_WITH_BASE),
        json=[{"entity_type": "project", "entity_id": 1}],
    )
    assert r.status_code == 400, r.text


def test_put_refuses_a_checkpoint_and_an_unknown_hash(shelf_env):
    """Attachment means "this character uses this LoRA". A base model is not
    something a character uses in that sense, and the table is keyed by a hash a
    checkpoint may not have yet."""
    r = shelf_env.owner.put(_attachments_url(CHECKPOINT_HASHED), json=[])
    assert r.status_code == 400, r.text

    r = shelf_env.owner.put(_attachments_url(_h("nosuchmodel")), json=[])
    assert r.status_code == 404, r.text


def test_put_attaches_an_unclassified_file(shelf_env):
    """An ``unknown`` is hashed on sight and is most likely an adapter format we
    have not met yet, so it must be assignable while it waits for a correction."""
    r = shelf_env.owner.put(
        _attachments_url(UNKNOWN_HASH),
        json=[{"entity_type": "set", "entity_id": shelf_env.set_id}],
    )
    assert r.status_code == 200, r.text
    assert r.json()["attachments"] == [
        {"entity_type": "set", "entity_id": shelf_env.set_id}
    ]


def test_attachment_write_is_owner_only_in_both_directions(shelf_env):
    """Positive: the owner writes. Negative: no share token does.

    Same caveat as the folder mutators - PUT is a non-GET, so the middleware's
    READ-token write block answers before the gate's ``OWNER_ONLY`` check. The
    block is the live enforcement; ``assert_real_route`` is what stops a renamed
    route from 403ing identically and making this vacuous.
    """
    assert (
        shelf_env.owner.put(_attachments_url(ADAPTER_WITH_BASE), json=[]).status_code
        == 200
    )

    for description, restriction in (
        (
            "attachment scoped probe",
            {"resource_type": "character", "resource_id": shelf_env.character_id},
        ),
        ("attachment unscoped probe", {}),
    ):
        token = mint_read_token(shelf_env.owner, description, **restriction)
        client = bearer_client(shelf_env.server, token)
        assert client.get(f"{API}/pictures").status_code == 200, (
            f"{description} is dead; the refusal below would prove nothing"
        )
        assert_real_route(
            shelf_env.server.api, "PUT", _attachments_url(ADAPTER_WITH_BASE)
        )
        r = client.put(_attachments_url(ADAPTER_WITH_BASE), json=[])
        assert r.status_code == 403, f"{description}: {r.status_code} {r.text}"


def test_a_trained_runs_move_touches_only_its_own_row_in_one_write(
    shelf_env, monkeypatch
):
    """A finishing run moves its set's LoRA in one writer task. A read followed
    by a full replacement wrote back the list it read, so an attachment edit
    queued between the two was undone."""
    server, set_entity = shelf_env.server, ("set", shelf_env.set_id)
    _attach(server, ADAPTER_WITH_BASE, *set_entity)
    _attach(server, ADAPTER_WITH_BASE, "character", shelf_env.character_id)
    _attach(server, UNKNOWN_HASH, "character", shelf_env.character_id)
    tasks = []
    run_task = server.vault.db.run_task
    monkeypatch.setattr(
        server.vault.db,
        "run_task",
        lambda *a, **k: tasks.append(a) or run_task(*a, **k),
    )

    model_shelf_service.move_attachment(
        server.vault, set_entity, [ADAPTER_WITH_BASE], UNKNOWN_HASH
    )

    assert len(tasks) == 1
    monkeypatch.undo()
    held = model_shelf_service.fetch_attachments(server.vault)
    character = {"entity_type": "character", "entity_id": shelf_env.character_id}
    assert held[ADAPTER_WITH_BASE] == [character]
    assert sorted(held[UNKNOWN_HASH], key=lambda a: a["entity_type"]) == [
        character,
        {"entity_type": "set", "entity_id": shelf_env.set_id},
    ]

    # Again changes nothing; an unknown entity is refused and its delete rolls
    # back. Its row has no foreign key, so it can outlive the set it names.
    model_shelf_service.move_attachment(
        server.vault, set_entity, [ADAPTER_WITH_BASE], UNKNOWN_HASH
    )
    _attach(server, UNKNOWN_HASH, "set", 999999)
    held = model_shelf_service.fetch_attachments(server.vault)
    assert {"entity_type": "set", "entity_id": 999999} in held[UNKNOWN_HASH]
    with pytest.raises(model_shelf_service.UnknownAttachmentEntityError):
        model_shelf_service.move_attachment(
            server.vault, ("set", 999999), [UNKNOWN_HASH], ADAPTER_WITH_BASE
        )
    assert model_shelf_service.fetch_attachments(server.vault) == held


# ===========================================================================
# Sorting (B7) - the aggregates are in the list query, not per row
# ===========================================================================


def _order(shelf_env, **params) -> list[str]:
    r = shelf_env.owner.get(f"{API}/adapters", params=params)
    assert r.status_code == 200, r.text
    return [row["filename"] for row in r.json()["adapters"]]


def test_sort_keys_are_exactly_the_five_that_were_ruled():
    """The route's ``Literal`` and the SQL builder's map are two spellings of
    one decision. If they drift, an accepted query key builds no ORDER BY, or a
    ruled key becomes a 422."""
    from typing import get_args

    from pixlstash.routes.model_shelf import SortKey
    from pixlstash.services.model_shelf_service import SORT_KEYS

    assert set(get_args(SortKey)) == set(SORT_KEYS)
    assert set(SORT_KEYS) == {
        "added_at",
        "file_mtime",
        "name",
        "size",
        "base_model",
    }


def test_default_sort_is_newest_added_first(shelf_env):
    """Ruled default. Alice and Dana are one stack, so both carry the stack's
    newest member date (Dana's, 08-04) and lead - Alice's own 08-01 would put her
    last, which is exactly the per-row reading this must not do."""
    assert _order(shelf_env) == [
        "alice.safetensors",
        "dana.safetensors",
        "sd_xl_noname.safetensors",
        "bob.safetensors",
    ]


def test_a_stacked_row_sorts_by_the_stack_total_not_the_cover(shelf_env):
    """Size is the sum of all members and is displayed as such, because a cover
    understates a run by about six times in the column the shelf exists to
    answer. Alice's own file is the *smallest* of the four; her stack's total is
    second largest, and that is where she must land."""
    assert _order(shelf_env, sort="size") == [
        "bob.safetensors",  # 5000, unstacked
        "alice.safetensors",  # stack total 4000, own file 1000
        "dana.safetensors",  # same stack, same total; tie-broken by name
        "sd_xl_noname.safetensors",  # 2000
    ]


def test_stack_aggregates_are_on_the_row(shelf_env):
    """The numbers the row displays come back with it, so the shelf never has to
    ask a second question per row."""
    rows = {
        row["filename"]: row
        for row in shelf_env.owner.get(f"{API}/adapters").json()["adapters"]
    }
    alice = rows["alice.safetensors"]
    assert alice["stack_id"] == STACK_ID
    assert alice["member_count"] == 2
    assert alice["total_size"] == 4000
    assert alice["newest_member_at"] == "2026-08-04T00:00:00Z"

    standalone = rows["bob.safetensors"]
    assert standalone["member_count"] is None
    assert standalone["total_size"] is None
    assert standalone["newest_member_at"] is None


def test_nulls_sort_last_in_both_directions(shelf_env):
    """Two of six rows in the design's own mock have no name and no base model,
    and 37 % of a measured real folder records neither. A user who flips the
    direction is not asking for 900 unnamed rows at the top."""
    ascending = _order(shelf_env, sort="name", direction="asc")
    descending = _order(shelf_env, sort="name", direction="desc")
    assert ascending == [
        "alice.safetensors",
        "bob.safetensors",
        "dana.safetensors",
        "sd_xl_noname.safetensors",
    ]
    assert descending == [
        "dana.safetensors",
        "bob.safetensors",
        "alice.safetensors",
        "sd_xl_noname.safetensors",
    ]
    assert ascending[-1] == descending[-1] == "sd_xl_noname.safetensors"


def test_file_modified_sorts_on_the_newest_present_copy(shelf_env):
    """``file_mtime`` is per *copy*, and a model can have several. It is also the
    one date that is NOT stack-aggregated: a stack's members were written at
    different times and the row shows the newest of its own copies."""
    assert _order(shelf_env, sort="file_mtime") == [
        "bob.safetensors",  # 55
        "dana.safetensors",  # 44
        "sd_xl_noname.safetensors",  # 22
        "alice.safetensors",  # 11
    ]


def test_a_missing_copy_contributes_no_modification_date(shelf_env):
    """A ``missing`` row's mtime is the last thing we saw, not the last thing
    that happened, so it must not answer "when was this modified". With no
    present copy the row has no date and sorts last in either direction."""
    with shelf_env.server.hub.transaction() as conn:
        conn.execute(
            "UPDATE model_file SET state = 'missing' WHERE relpath = 'bob.safetensors'"
        )
    rows = {
        row["filename"]: row
        for row in shelf_env.owner.get(f"{API}/adapters").json()["adapters"]
    }
    assert rows["bob.safetensors"]["newest_file_mtime"] is None
    assert rows["dana.safetensors"]["newest_file_mtime"] == 44
    for direction in ("asc", "desc"):
        assert (
            _order(shelf_env, sort="file_mtime", direction=direction)[-1]
            == "bob.safetensors"
        )


def test_base_model_sort_puts_the_unrecorded_rows_last(shelf_env):
    assert _order(shelf_env, sort="base_model", direction="asc") == [
        "bob.safetensors",  # Flux.1 dev
        "alice.safetensors",  # SDXL 1.0
        "dana.safetensors",  # none; tie-broken by name, nulls last
        "sd_xl_noname.safetensors",  # none, and no name either
    ]


def test_checkpoints_sort_too(shelf_env):
    r = shelf_env.owner.get(f"{API}/checkpoints", params={"sort": "size"})
    assert r.status_code == 200, r.text
    assert [row["filename"] for row in r.json()["checkpoints"]] == [
        "huge_unhashed.safetensors",
        "base_xl.safetensors",
    ]


def test_an_unknown_sort_key_is_refused_before_it_reaches_the_sql(shelf_env):
    r = shelf_env.owner.get(f"{API}/adapters", params={"sort": "id; DROP TABLE model"})
    assert r.status_code == 422, r.text
    assert shelf_env.owner.get(f"{API}/adapters").status_code == 200


def test_sorting_by_an_aggregate_is_still_two_hub_queries(shelf_env):
    """The claim B5 left standing and B7 had to keep: the list is one SELECT for
    the rows and one for the locations, whatever the sort and *whatever the row
    count*. 1,806 rows sorted by "the total size of the stack this row belongs
    to" is otherwise the textbook N+1."""
    import threading

    server = shelf_env.server
    calls: list[str] = []
    original = server.hub.fetchall

    # Count the REQUEST's queries by naming the thread that serves them, not by
    # listing the ones that must not count. The server is shared, so background
    # workers run against this same hub throughout, and every one of their
    # queries landing in the tally fails this assertion for a reason that has
    # nothing to do with the list query.
    #
    # A denylist was tried twice and lost twice. It began as `model-move`, gained
    # `model-folder-rescan` when a rescan outlived the test that started it, and
    # was still short: `TaskRunner` names its workers `<name>-cpu-<i>` and
    # `<name>-gpu` (task_runner.py:423), and `CHECKPOINT_HASH` works on the hub
    # - so it slipped through and this failed with "3 hub queries for 24 rows"
    # on an unrelated PR. Every future worker would have to be remembered here.
    #
    # An allowlist cannot go stale that way: Starlette serves the handler on its
    # own threadpool, whose threads are named "AnyIO worker thread", and nothing
    # else in this process is. It also cannot rot into a dead assertion - the
    # tally is asserted to be an exact number, so a naming change that matched
    # nothing would fail loudly rather than pass silently.
    #
    # That number is five: the rows, the locations, the capabilities, the
    # owner's member verdicts for the cards' marks (one read while nobody has
    # answered, as here; a second for the names once someone has), and the
    # models this library hides. What
    # this test actually guards is that the tally does not MOVE WITH THE ROW
    # COUNT, which is why both sides are compared as well as pinned - a whole-
    # page query added on purpose changes the constant, a per-row lookup breaks
    # the equality.
    request_thread_prefix = "AnyIO worker thread"

    def counting(sql, params=()):
        if threading.current_thread().name.startswith(request_thread_prefix):
            calls.append(sql)
        return original(sql, params)

    server.hub.fetchall = counting
    try:
        assert (
            shelf_env.owner.get(f"{API}/adapters", params={"sort": "size"}).status_code
            == 200
        )
        with_four_rows = len(calls)

        # Twenty more adapters, ten of them in a second stack.
        calls.clear()
        with server.hub.transaction() as conn:
            conn.execute("INSERT INTO adapter_stack (id, name) VALUES (99, 'Bulk run')")
            for index in range(20):
                cursor = conn.execute(
                    "INSERT INTO model (file_kind, kind, sha256, filename, "
                    "provenance, file_size, created_at, stack_id, stack_position) "
                    "VALUES ('adapter', 'lora', ?, ?, 'external', ?, ?, ?, ?)",
                    (
                        _h(f"bulk{index}z"),
                        f"bulk_{index}.safetensors",
                        1000 + index,
                        f"2026-07-{index + 1:02d}T00:00:00Z",
                        99 if index < 10 else None,
                        index if index < 10 else None,
                    ),
                )
                conn.execute(
                    "INSERT INTO model_file (model_id, model_folder_id, relpath, "
                    "state, seen_at, file_mtime) VALUES (?, 1, ?, 'present', ?, ?)",
                    (
                        int(cursor.lastrowid),
                        f"bulk_{index}.safetensors",
                        "2026-08-09T00:00:00Z",
                        index,
                    ),
                )
        calls.clear()
        r = shelf_env.owner.get(f"{API}/adapters", params={"sort": "size"})
        assert r.status_code == 200, r.text
        assert len(r.json()["adapters"]) == 24
        assert len(calls) == with_four_rows == 5, (
            f"{len(calls)} hub queries for 24 rows vs {with_four_rows} for 4 - "
            "the list has grown a per-row lookup"
        )
    finally:
        server.hub.fetchall = original


# ===========================================================================
# Moves (B7) - behaviour at the route, and both authz directions
# ===========================================================================

_MOVE_ROUTES = (
    ("POST", f"{API}/model-moves", {"json": {"destination_folder_id": 1, "items": []}}),
    ("GET", f"{API}/model-moves", {}),
    ("DELETE", f"{API}/model-moves", {}),
    (
        "POST",
        f"{API}/model-folders/1/dirs/move",
        {"json": {"path": "probe", "destination_folder_id": 1}},
    ),
)


@pytest.fixture
def move_folders(shelf_env, tmp_path):
    """A real source folder with a real file in it, and a real destination.

    Registered directly in the hub, because ``POST /model-folders`` validates
    against the system-directory blocklist and a pytest tmp dir is not the thing
    under test here. Reset by the autouse re-seed like everything else.
    """
    from pixlstash.routes import model_moves

    model_moves._job = None
    source_dir = tmp_path / "loras"
    destination_dir = tmp_path / "archive"
    source_dir.mkdir()
    destination_dir.mkdir()
    (source_dir / "moving.safetensors").write_bytes(b"moving" * 1024)

    server = shelf_env.server
    with server.hub.transaction() as conn:
        source_id = int(
            conn.execute(
                "INSERT INTO model_folder (path, kind, movable, created_at) "
                "VALUES (?, 'user', 'per_item', '2026-08-09T00:00:00Z')",
                (str(source_dir),),
            ).lastrowid
        )
        destination_id = int(
            conn.execute(
                "INSERT INTO model_folder (path, kind, movable, created_at) "
                "VALUES (?, 'user', 'per_item', '2026-08-09T00:00:00Z')",
                (str(destination_dir),),
            ).lastrowid
        )
        model_id = int(
            conn.execute(
                "INSERT INTO model (file_kind, kind, sha256, filename, provenance, "
                "file_size, created_at) VALUES ('adapter', 'lora', ?, "
                "'moving.safetensors', 'external', ?, '2026-08-09T00:00:00Z')",
                (_h("movingfile"), 6 * 1024),
            ).lastrowid
        )
        conn.execute(
            "INSERT INTO model_file (model_id, model_folder_id, relpath, state, "
            "seen_at, file_mtime) VALUES (?, ?, 'moving.safetensors', 'present', "
            "'2026-08-09T00:00:00Z', 1)",
            (model_id, source_id),
        )
    return SimpleNamespace(
        source_dir=source_dir,
        destination_dir=destination_dir,
        source_id=source_id,
        destination_id=destination_id,
    )


def _await_move(shelf_env, timeout=10.0):
    """Poll the status route until the job stops running."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        body = shelf_env.owner.get(f"{API}/model-moves").json()
        if body["status"] != "running":
            return body
        time.sleep(0.02)
    raise AssertionError("the move never finished")


@pytest.mark.parametrize("mutate", ["_record_result", "_finish_job"])
def test_the_move_worker_writes_the_job_under_the_readers_lock(mutate):
    """The worker thread must not touch ``_job`` while a reader holds the lock.

    ``_snapshot`` reads the dict in several steps - ``done`` from
    ``len(results)``, then ``results`` itself, then ``status`` - so a write
    landing between two of them hands the client a snapshot that contradicts
    itself. Asserted as blocking rather than by racing for real: hold
    ``_job_lock``, run the worker's write on another thread, and require that it
    has *not* happened until the lock is released. Drop the ``with _job_lock``
    from either helper and the write lands immediately and this goes red.

    No server and no fixture: it is a claim about one module's locking.
    """
    from pixlstash.routes import model_moves
    from pixlstash.services.model_mover import MoveOutcome

    job = {"results": [], "status": "running", "finished_at": None}
    write = (
        (
            lambda: model_moves._record_result(
                job, MoveOutcome(1, "a.safetensors", "moved")
            )
        )
        if mutate == "_record_result"
        else (lambda: model_moves._finish_job(job))
    )
    landed = threading.Event()

    def worker():
        write()
        landed.set()

    with model_moves._job_lock:
        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        assert not landed.wait(0.25), (
            f"{mutate} wrote to the job while a reader held _job_lock"
        )
        assert job["results"] == [] and job["status"] == "running", (
            "the reader saw a half-written job"
        )
    assert landed.wait(5.0), f"{mutate} never completed after the lock was released"
    thread.join(5.0)
    if mutate == "_record_result":
        assert [r["relpath"] for r in job["results"]] == ["a.safetensors"]
    else:
        assert job["status"] == "finished" and job["finished_at"] is not None


def test_every_move_route_is_declared_local_owner_only():
    """§16.3: the shelf's first block that writes and unlinks host files. The
    GET is on the tier too, deliberately - see the coverage-matrix rationale."""
    for method, path, _ in _MOVE_ROUTES:
        key = (
            method,
            path.replace(API, "/api/v1").replace(
                "/model-folders/1/", "/model-folders/{folder_id}/"
            ),
        )
        assert key in ROUTE_POLICIES, f"{key} has no ROUTE_POLICIES entry"
        declared = ROUTE_POLICIES[key]
        assert declared.policy is AccessPolicy.LOCAL_OWNER_ONLY, (
            f"{key} declares {declared.policy}, not LOCAL_OWNER_ONLY"
        )
        assert declared.justification, f"{key} is on the §16.3 tier with no reason"


def test_a_move_relocates_the_file_and_the_row(shelf_env, move_folders):
    r = shelf_env.owner.post(
        f"{API}/model-moves",
        json={
            "destination_folder_id": move_folders.destination_id,
            "items": [
                {"folder_id": move_folders.source_id, "relpath": "moving.safetensors"}
            ],
        },
    )
    assert r.status_code == 202, r.text
    assert r.json()["total"] == 1

    body = _await_move(shelf_env)
    assert [item["status"] for item in body["results"]] == ["moved"]
    assert not (move_folders.source_dir / "moving.safetensors").exists()
    assert (move_folders.destination_dir / "moving.safetensors").exists()

    row = shelf_env.owner.get(f"{API}/adapters/{_h('movingfile')}").json()
    assert [location["folder_id"] for location in row["locations"]] == [
        move_folders.destination_id
    ]


def test_a_cross_drive_move_reports_bytes_done(shelf_env, move_folders, monkeypatch):
    """The status carries byte progress, so one big file does not read as stuck."""
    from pixlstash.services import model_mover

    monkeypatch.setattr(model_mover, "same_device", lambda *_: False)
    source = move_folders.source_dir / "moving.safetensors"
    size = source.stat().st_size
    # The fixture's hash is a stand-in; a copy is verified against it, so give
    # the row the file's real one.
    with shelf_env.server.hub.transaction() as conn:
        conn.execute(
            "UPDATE model SET sha256 = ? WHERE sha256 = ?",
            (model_mover.file_digest(str(source)), _h("movingfile")),
        )
    r = shelf_env.owner.post(
        f"{API}/model-moves",
        json={
            "destination_folder_id": move_folders.destination_id,
            "items": [
                {"folder_id": move_folders.source_id, "relpath": "moving.safetensors"}
            ],
        },
    )
    assert r.status_code == 202, r.text

    body = _await_move(shelf_env)
    assert [item["status"] for item in body["results"]] == ["moved"]
    assert body["bytes_to_copy"] == size
    assert body["bytes_done"] == 2 * size


def test_a_move_into_a_subfolder_lands_there_and_says_so(shelf_env, move_folders):
    """``destination_subpath`` reaches the mover and comes back in the status."""
    (move_folders.destination_dir / "Lora").mkdir()
    r = shelf_env.owner.post(
        f"{API}/model-moves",
        json={
            "destination_folder_id": move_folders.destination_id,
            "destination_subpath": "Lora",
            "items": [
                {"folder_id": move_folders.source_id, "relpath": "moving.safetensors"}
            ],
        },
    )
    assert r.status_code == 202, r.text
    assert r.json()["destination_subpath"] == "Lora"

    body = _await_move(shelf_env)
    assert body["destination_subpath"] == "Lora"
    assert [item["status"] for item in body["results"]] == ["moved"]
    assert (move_folders.destination_dir / "Lora" / "moving.safetensors").exists()


def test_a_move_is_refused_before_the_first_byte_when_it_cannot_work(
    shelf_env, move_folders
):
    """Validation is in the POST, not in the background job: a mistake is an
    immediate error, not 1,499 files moved and no undo."""
    r = shelf_env.owner.post(
        f"{API}/model-moves",
        json={
            "destination_folder_id": move_folders.destination_id,
            "items": [
                {"folder_id": move_folders.source_id, "relpath": "nope.safetensors"}
            ],
        },
    )
    assert r.status_code == 404, r.text
    assert (move_folders.source_dir / "moving.safetensors").exists()
    assert list(move_folders.destination_dir.iterdir()) == []

    r = shelf_env.owner.post(
        f"{API}/model-moves",
        json={"destination_folder_id": 999999, "items": []},
    )
    assert r.status_code == 404, r.text


def test_a_move_and_an_import_share_one_job_slot(
    shelf_env, move_folders, import_folders
):
    """They used to hold **separate** locks, which serialized each against
    itself and neither against the other: both could find one destination
    filename free and whichever wrote second won in silence.

    Held deterministically rather than by racing two threads - the slot is the
    contract, and a timing test would prove less and flake more. Both directions
    plus a positive control, so a 409 cannot pass because the request was bad.
    """
    assert SHELF_IO_LOCK.acquire(blocking=False), "the slot was left held"
    move_body = {
        "destination_folder_id": move_folders.destination_id,
        "items": [
            {"folder_id": move_folders.source_id, "relpath": "moving.safetensors"}
        ],
    }
    import_body = {
        "source_folder_id": import_folders.source_id,
        "run_name": "Clementine",
        "destination_folder_id": import_folders.destination_id,
    }
    try:
        for url, body in (
            (f"{API}/model-moves", move_body),
            (f"{API}/model-imports", import_body),
        ):
            r = shelf_env.owner.post(url, json=body)
            assert r.status_code == 409, f"{url} ran while the slot was taken: {r.text}"
            assert "already running" in r.text
        assert (move_folders.source_dir / "moving.safetensors").exists()
        assert list(import_folders.destination_dir.iterdir()) == []
    finally:
        SHELF_IO_LOCK.release()

    # Positive control: with the slot free, the same import is accepted.
    assert shelf_env.owner.post(
        f"{API}/model-imports", json=import_body
    ).status_code == (200)


def test_cancelling_when_nothing_runs_is_a_conflict_not_a_silent_success(shelf_env):
    from pixlstash.routes import model_moves

    model_moves._job = None
    assert shelf_env.owner.get(f"{API}/model-moves").json()["status"] == "idle"
    assert shelf_env.owner.delete(f"{API}/model-moves").status_code == 409


def test_move_routes_refuse_every_share_token(shelf_env):
    """The negative direction, with a live positive control on each token so a
    refusal cannot pass because the credential was dead."""
    for description, restriction in (
        ("move scoped probe", {"resource_type": "character", "resource_id": 1}),
        ("move unscoped probe", {}),
    ):
        token = mint_read_token(shelf_env.owner, description, **restriction)
        client = bearer_client(shelf_env.server, token)
        assert client.get(f"{API}/pictures").status_code == 200, (
            f"{description} is dead; the refusals below would prove nothing"
        )
        for method, path, kwargs in _MOVE_ROUTES:
            assert_real_route(shelf_env.server.api, method, path)
            r = client.request(method, path, **kwargs)
            assert r.status_code == 403, (
                f"{description} reached {method} {path}: {r.status_code} {r.text}"
            )


def test_local_owner_reaches_every_move_route(shelf_env):
    """Over-blocking is its own regression: loopback, RFC1918 LAN and Tailscale
    CGNAT must all pass the locality half."""
    for method, path, kwargs in _MOVE_ROUTES:
        for headers in ({}, _xff(LAN_IPV4), _xff("100.64.0.5")):
            r = shelf_env.owner.request(method, path, headers=headers, **kwargs)
            assert "restricted to local" not in r.text, (
                f"{method} {path} from {headers or 'loopback'} was refused as "
                f"non-local: {r.status_code} {r.text}"
            )


def test_remote_owner_is_refused_on_every_move_route_naming_the_flag(shelf_env):
    for method, path, kwargs in _MOVE_ROUTES:
        r = shelf_env.owner.request(method, path, headers=_xff("8.8.8.8"), **kwargs)
        assert r.status_code == 403, f"{method} {path}: {r.status_code} {r.text}"
        assert "allow_remote_host_ops" in r.text, (
            f"{method} {path} denied without naming the setting that enables it: "
            f"{r.text}"
        )


# ===========================================================================
# ai-toolkit import (B7) - the route, and both authz directions
# ===========================================================================

_IMPORT_ROUTES = (
    ("GET", f"{API}/model-folders/1/runs", {}),
    (
        "POST",
        f"{API}/model-imports",
        {
            "json": {
                "source_folder_id": 1,
                "run_name": "Clementine",
                "destination_folder_id": 1,
            }
        },
    ),
    # The imported previews, read back off the shelf. On the same locality tier
    # as the rest of this block: the byte route serves raw bytes out of a
    # registered model folder, which is `GET /adapters/{sha256}/file`'s class,
    # and the listing walks one directory inside that folder.
    ("GET", f"{API}/models/1/samples", {}),
    ("GET", f"{API}/models/1/samples/a.png", {}),
    ("DELETE", f"{API}/model-folders/1/runs/Clementine", {}),
)


def _write_run_adapter(path, seed):
    """A header-only safetensors with LoRA markers and a distinguishing payload."""
    header = {f"blocks.{i}.lora_A.weight": tensor_entry([8, 16]) for i in range(2)}
    header["blocks.0.lora_B.weight"] = tensor_entry([8, 16])
    write_safetensors(path, header, {"format": "pt"}, payload=seed)


@pytest.fixture
def import_folders(shelf_env, tmp_path):
    """A registered ai-toolkit output root with one run, and a destination."""
    output_root = tmp_path / "output"
    run_dir = output_root / "Clementine"
    run_dir.mkdir(parents=True)
    _write_run_adapter(run_dir / "Clementine.safetensors", b"final")
    _write_run_adapter(run_dir / "Clementine_000000500.safetensors", b"step500")
    # Not "loras": ``move_folders`` claims that name under the same ``tmp_path``,
    # and ``model_folder.path`` is UNIQUE, so one test may want both fixtures.
    destination_dir = tmp_path / "imported"
    destination_dir.mkdir()

    with shelf_env.server.hub.transaction() as conn:
        source_id = int(
            conn.execute(
                "INSERT INTO model_folder (path, kind, owner, movable, "
                "delete_after_import, created_at) VALUES (?, 'source', "
                "'ai-toolkit', 'external', 0, '2026-08-09T00:00:00Z')",
                (str(output_root),),
            ).lastrowid
        )
        destination_id = int(
            conn.execute(
                "INSERT INTO model_folder (path, kind, movable, created_at) "
                "VALUES (?, 'user', 'per_item', '2026-08-09T00:00:00Z')",
                (str(destination_dir),),
            ).lastrowid
        )
    return SimpleNamespace(
        output_root=output_root,
        run_dir=run_dir,
        destination_dir=destination_dir,
        source_id=source_id,
        destination_id=destination_id,
    )


def test_every_import_route_is_declared_local_owner_only():
    for method, path in (
        ("GET", "/api/v1/model-folders/{folder_id}/runs"),
        (
            "GET",
            "/api/v1/model-folders/{folder_id}/runs/{run_name}/samples/{filename}",
        ),
        ("POST", "/api/v1/model-imports"),
        ("DELETE", "/api/v1/model-folders/{folder_id}/runs/{run_name}"),
        # NOT owner_only, which is what the plan for the samples change asked
        # for on the grounds that a model.id crosses the wire and a host path
        # does not. That is the argument the matrix records as *not* the
        # argument: GET /adapters/{sha256}/file takes no host path either and is
        # on this tier, because the tier follows the authority exercised -
        # reading bytes out of a folder the owner registered.
        ("GET", "/api/v1/models/{model_id}/samples"),
        ("GET", "/api/v1/models/{model_id}/samples/{filename}"),
    ):
        declared = ROUTE_POLICIES.get((method, path))
        assert declared is not None, f"({method}, {path}) has no ROUTE_POLICIES entry"
        assert declared.policy is AccessPolicy.LOCAL_OWNER_ONLY, (
            f"{method} {path} declares {declared.policy}, not LOCAL_OWNER_ONLY"
        )
        assert declared.justification, f"{method} {path} is on the tier with no reason"


def test_listing_runs_describes_them_without_importing_anything(
    shelf_env, import_folders
):
    r = shelf_env.owner.get(f"{API}/model-folders/{import_folders.source_id}/runs")
    assert r.status_code == 200, r.text
    runs = r.json()["runs"]
    assert [run["name"] for run in runs] == ["Clementine"]
    assert len(runs[0]["checkpoints"]) == 2
    # Nothing was taken: the card grid is drawn before any decision.
    assert list(import_folders.destination_dir.iterdir()) == []
    assert shelf_env.owner.get(f"{API}/adapters").json()["adapters"] != []


def test_a_folder_that_is_catalogued_in_place_holds_no_runs(shelf_env, import_folders):
    """A `user` folder is a library of models, not a place runs are taken from."""
    r = shelf_env.owner.get(f"{API}/model-folders/{import_folders.destination_id}/runs")
    assert r.status_code == 400, r.text


# ── The sample route's containment (F6) ─────────────────────────────────────
#
# This is the one route on the shelf that serves file BYTES from a path the
# caller helped name, so it is the one whose containment has to be proved rather
# than reasoned about. Both directions: the positive control is here so a fix
# that over-blocks is caught as its own regression.


def _sample(env, folders, run_name, filename):
    """Request one sample, percent-encoding both names."""
    return env.owner.get(
        f"{API}/model-folders/{folders.source_id}/runs"
        f"/{quote(run_name, safe='')}/samples/{quote(filename, safe='')}"
    )


def test_the_sample_route_resolves_before_any_negative_is_trusted(
    shelf_env, import_folders
):
    """A request to a path that does not route returns the same 404 a refusal
    does, so every negative below is worthless unless the route is known to
    exist. This is that proof."""
    samples = import_folders.run_dir / "samples"
    samples.mkdir(exist_ok=True)
    (samples / "probe.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    r = _sample(shelf_env, import_folders, "Clementine", "probe.png")
    assert r.status_code == 200, r.text


def test_a_sample_inside_the_registered_root_is_served(shelf_env, import_folders):
    """The positive control. Over-blocking is its own regression."""
    samples = import_folders.run_dir / "samples"
    samples.mkdir(exist_ok=True)
    # A one-pixel PNG: real bytes, so the media type is not the only thing
    # asserted about what comes back.
    (samples / "sample_000000500_0.png").write_bytes(
        b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    )

    r = _sample(shelf_env, import_folders, "Clementine", "sample_000000500_0.png")
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "image/png"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.content.startswith(b"\x89PNG")


def test_the_sample_join_refuses_a_name_that_climbs_out(tmp_path):
    """The containment itself, asserted where it can actually be made to fail.

    **Not over HTTP, and that is the finding rather than a shortcut.** Starlette
    percent-decodes the path before matching, so `{filename}` is structurally
    incapable of carrying a `/`: a literal `../` is collapsed by the client, and
    `..%2F` becomes an extra path segment that matches no route. Three
    measurements got this wrong before it was pinned down -

      1. the plain-`../` version stayed green with `resolve_path_within` deleted;
      2. so did the percent-encoded version;
      3. and `tests/authz_guard.py::no_spa_fallback` then caught the reason on
         CI: the request was not reaching the API at all, it was being answered
         **200 by the SPA catch-all**. It passed locally only because a dev
         checkout has no built frontend to fall back to.

    So an HTTP-level traversal test here asserts nothing and was removed rather
    than kept as reassurance. The guard is still real and still load-bearing on
    **Windows**, where a backslash is both an ordinary URL character and a path
    separator, and where four CI shards run - which is why this asserts the join
    directly, and why it fails on every platform when the guard is removed.

    If either path segment is ever changed to a `:path` converter, the HTTP
    traversal becomes reachable everywhere and this file needs a test for it.
    """
    run_dir = tmp_path / "Clementine"
    (run_dir / "samples").mkdir(parents=True)
    (run_dir / "samples" / "ok.png").write_bytes(b"\x89PNG")
    (run_dir / "private.png").write_bytes(b"\x89PNG")

    # Positive control: over-blocking is its own regression.
    assert sample_path_within(str(run_dir), "ok.png") == str(
        run_dir / "samples" / "ok.png"
    )

    for escape in ("../private.png", "..", "../../etc/passwd", "/etc/passwd"):
        with pytest.raises(ValueError):
            sample_path_within(str(run_dir), escape)


def test_the_filename_segment_cannot_carry_a_slash_through_routing(shelf_env):
    """Pin the routing SHAPE, which is what makes the HTTP traversal unreachable.

    The test that used to assert this over HTTP was deleted: the request never
    reached the API, so it asserted nothing (see the docstring above). The
    adversarial review of #878 asked for a structural replacement, on the
    grounds that `{filename}` matching one path segment was left guarded by a
    prose comment alone.

    Measured while writing it, the property turns out to be guarded twice, and
    the stronger guard is the one nobody wrote for this purpose: switching to
    `{filename:path}` changes the route's *effective path*, which then no longer
    matches its `ROUTE_POLICIES` key, and `AuthzGate.enforce_startup` refuses to
    boot the server at all. The deny-by-default registry pins the route shape as
    a side effect of pinning its policy.

    This test is kept anyway, because that guard only fires while the two
    disagree: someone changing the route AND the registry key together would
    satisfy it, and this says the shape itself is the requirement.
    """
    from tests.authz_guard import resolves_to_real_route

    app = shelf_env.server.api
    # The legitimate shape resolves...
    assert resolves_to_real_route(
        app, "GET", f"{API}/model-folders/1/runs/Clementine/samples/a.png"
    )
    # ...and one carrying a separator does not, because it is an extra segment.
    assert not resolves_to_real_route(
        app, "GET", f"{API}/model-folders/1/runs/Clementine/samples/../a.png"
    )


def test_a_symlinked_samples_directory_is_not_its_own_safe_base(tmp_path):
    """A planted `samples` symlink must not become the containment root.

    `resolve_path_within` derives its safe base by `realpath`-ing the base it is
    handed, so containing the filename against `run_dir/samples` directly makes
    a symlinked `samples` its own safe base and turns this route into an
    arbitrary-image reader for any allowlisted extension.

    Not hypothetical for a `source` folder. Every other registered path is one
    the owner chose; a source folder's *contents* are third-party tool output
    the owner merely pointed at, and both tarballs and git repositories carry
    symlinks. A directory symlink or an NTFS junction does the same on Windows,
    where four CI shards run.

    Found by the adversarial review of this PR, which is the point of having
    one: the author had already convinced himself the containment held, and the
    module docstring said so.
    """
    run_dir = tmp_path / "Clementine"
    run_dir.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "private.png").write_bytes(b"\x89PNG\r\n\x1a\nsecret")
    (run_dir / "samples").symlink_to(outside, target_is_directory=True)

    with pytest.raises(ValueError):
        sample_path_within(str(run_dir), "private.png")


def test_a_symlinked_sample_file_is_refused_too(tmp_path):
    """The sibling case, kept so a fix to the directory hinge cannot quietly
    drop the file hinge: a real `samples/` holding a symlink OUT is the other
    half, and it was already closed."""
    run_dir = tmp_path / "Clementine"
    (run_dir / "samples").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "private.png").write_bytes(b"\x89PNG\r\n\x1a\nsecret")
    (run_dir / "samples" / "innocent.png").symlink_to(outside / "private.png")

    with pytest.raises(ValueError):
        sample_path_within(str(run_dir), "innocent.png")


def test_a_video_models_clip_preview_is_served_as_mp4(shelf_env, import_folders):
    """A video model's previews are MP4 clips; refusing them left a motion
    run's board with nothing on it."""
    samples = import_folders.run_dir / "samples"
    samples.mkdir(exist_ok=True)
    (samples / "1712345678901__000000500_0.mp4").write_bytes(
        b"\x00\x00\x00\x18ftypmp42"
    )

    r = _sample(
        shelf_env, import_folders, "Clementine", "1712345678901__000000500_0.mp4"
    )
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "video/mp4"
    assert r.content[4:8] == b"ftyp"


def test_a_file_that_is_not_an_image_is_never_served_from_our_origin(
    shelf_env, import_folders
):
    """An allowlist, not a guess. `samples/` is a directory on the owner's disk
    and anything can be dropped into it; `mimetypes` would label this text/html
    and serve it same-origin."""
    samples = import_folders.run_dir / "samples"
    samples.mkdir(exist_ok=True)
    (samples / "note.html").write_text("<script>alert(1)</script>")

    r = _sample(shelf_env, import_folders, "Clementine", "note.html")
    assert r.status_code == 400, r.text
    assert b"script" not in r.content


def test_a_sample_that_is_not_there_is_a_404_and_not_a_500(shelf_env, import_folders):
    r = _sample(shelf_env, import_folders, "Clementine", "nothing.png")
    assert r.status_code == 404, r.text


def test_only_a_source_folder_serves_samples(shelf_env, import_folders):
    """Same gate as the listing: a folder catalogued in place is not taken from."""
    r = shelf_env.owner.get(
        f"{API}/model-folders/{import_folders.destination_id}"
        f"/runs/Clementine/samples/a.png"
    )
    assert r.status_code == 400, r.text


def test_importing_a_run_registers_it_as_one_stack(shelf_env, import_folders):
    r = shelf_env.owner.post(
        f"{API}/model-imports",
        json={
            "source_folder_id": import_folders.source_id,
            "run_name": "Clementine",
            "destination_folder_id": import_folders.destination_id,
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert [f["status"] for f in body["files"]] == ["imported", "imported"]
    assert body["deleted_source"] is False
    assert body["stack_id"] is not None

    # delete_after_import is off, so the run keeps its own copy.
    assert (import_folders.run_dir / "Clementine.safetensors").exists()
    assert (import_folders.destination_dir / "Clementine.safetensors").exists()

    rows = {
        row["filename"]: row
        for row in shelf_env.owner.get(f"{API}/adapters").json()["adapters"]
    }
    cover = rows["Clementine.safetensors"]
    assert cover["provenance"] == "trained"
    assert cover["stack_position"] == 0
    assert cover["member_count"] == 2


# ── The imported samples, read back off the shelf ───────────────────────────
#
# Imports before 2026-10-30 copied a run's previews into `<stem>_samples/`
# beside each checkpoint, and these routes still read them there. The
# containment story is the run routes' one, with the run replaced by a
# `model_file` row.


def _import_clementine(env, folders, *, steps=None):
    """Import the fixture run and return `{filename: model_id}`."""
    body = {
        "source_folder_id": folders.source_id,
        "run_name": "Clementine",
        "destination_folder_id": folders.destination_id,
    }
    if steps is not None:
        body["steps"] = steps
    r = env.owner.post(f"{API}/model-imports", json=body)
    assert r.status_code == 200, r.text
    return {f["filename"]: f["model_id"] for f in r.json()["files"]}, r.json()["files"]


def _run_samples(folders, *pairs):
    """Write `(step, index)` previews into the fixture run's `samples/`."""
    samples = folders.run_dir / "samples"
    samples.mkdir(exist_ok=True)
    for step, index in pairs:
        (samples / f"1712345678901__{step:09d}_{index}.jpg").write_bytes(
            b"\xff\xd8\xff" + f"{step}-{index}".encode()
        )


def test_an_import_leaves_the_samples_and_an_earlier_copy_is_still_served(
    shelf_env, import_folders
):
    """An import takes the weights only: the previews stay in the run. A
    `<stem>_samples/` an earlier import copied is still listed and served, which
    is the positive control for both routes."""
    _run_samples(import_folders, (500, 0), (500, 1))
    ids, files = _import_clementine(shelf_env, import_folders)
    assert all("sample_count" not in f for f in files)
    assert not list(import_folders.destination_dir.glob("*_samples")), (
        "the import copied the run's previews onto the shelf"
    )
    assert len(list((import_folders.run_dir / "samples").iterdir())) == 2

    final = ids["Clementine.safetensors"]
    earlier = import_folders.destination_dir / "Clementine_samples"
    earlier.mkdir()
    for sample in (import_folders.run_dir / "samples").iterdir():
        (earlier / sample.name).write_bytes(sample.read_bytes())

    listed = shelf_env.owner.get(f"{API}/models/{final}/samples")
    assert listed.status_code == 200, listed.text
    assert listed.json()["samples"] == [
        "1712345678901__000000500_0.jpg",
        "1712345678901__000000500_1.jpg",
    ]

    served = shelf_env.owner.get(
        f"{API}/models/{final}/samples/1712345678901__000000500_1.jpg"
    )
    assert served.status_code == 200, served.text
    assert served.headers["content-type"] == "image/jpeg"
    assert served.headers["x-content-type-options"] == "nosniff"
    assert served.content == b"\xff\xd8\xff500-1"


def test_a_model_with_no_previews_lists_none(shelf_env):
    """An empty list, not a 404: the model exists and simply has no previews."""
    model_id = shelf_env.model_ids["alice.safetensors"]
    r = shelf_env.owner.get(f"{API}/models/{model_id}/samples")
    assert r.status_code == 200, r.text
    assert r.json()["samples"] == []
    assert shelf_env.owner.get(
        f"{API}/models/{model_id}/samples/a.jpg"
    ).status_code == (404)


def test_the_sample_routes_serve_previews_and_not_the_owners_own_pictures(
    shelf_env, real_files
):
    """The directory is found by name, so anything can be in it.

    Both routes therefore key on the trainer's `<timestamp>__<step>_<index>`
    shape rather than on "it is an image in a directory whose name matched" -
    the same test the delete verb uses to decide the directory is the model's.
    Without it these routes read the owner's own pictures back out over HTTP and
    the response describes them as the run's previews.
    """
    model_id = shelf_env.model_ids["alice.safetensors"]
    directory = real_files / "alice_samples"
    directory.mkdir()
    (directory / "1712345678901__000000500_0.jpg").write_bytes(b"\xff\xd8\xff")
    (directory / "holiday-photo.jpg").write_bytes(b"\xff\xd8\xffprivate")

    listed = shelf_env.owner.get(f"{API}/models/{model_id}/samples")
    assert listed.status_code == 200, listed.text
    assert listed.json()["samples"] == ["1712345678901__000000500_0.jpg"], (
        "a picture the owner left in the directory was listed as a run preview"
    )

    served = shelf_env.owner.get(f"{API}/models/{model_id}/samples/holiday-photo.jpg")
    assert served.status_code == 400, served.text
    assert b"private" not in served.content


def test_an_unknown_model_id_is_a_404_on_both_sample_routes(shelf_env):
    """An unmatched path is *also* a 404, so this assertion is worthless unless
    the routes are known to exist. `assert_real_route` is that proof, and
    without it the test would pass verbatim against a renamed or deleted
    route - the 403-shaped trap in its 404 form."""
    for path in ("samples", "samples/a.jpg"):
        url = f"{API}/models/9999999/{path}"
        assert_real_route(shelf_env.server.api, "GET", url)
        r = shelf_env.owner.get(url)
        assert r.status_code == 404, f"{path}: {r.status_code} {r.text}"


def test_a_non_image_in_a_models_samples_is_never_served_or_listed(
    shelf_env, import_folders
):
    """Same allowlist as the run route, for the same reason: the directory is on
    the owner's disk and anything can be dropped into it, and `mimetypes` would
    label this text/html and serve it from our own origin."""
    ids, _ = _import_clementine(shelf_env, import_folders, steps=[None])
    model_id = ids["Clementine.safetensors"]
    samples = import_folders.destination_dir / "Clementine_samples"
    samples.mkdir()
    (samples / "1712345678901__000000500_0.jpg").write_bytes(b"\xff\xd8\xff")
    (samples / "note.html").write_text("<script>alert(1)</script>")

    listed = shelf_env.owner.get(f"{API}/models/{model_id}/samples")
    assert "note.html" not in listed.json()["samples"], (
        "the listing advertised a name the byte route refuses"
    )
    served = shelf_env.owner.get(f"{API}/models/{model_id}/samples/note.html")
    assert served.status_code == 400, served.text
    assert b"script" not in served.content


def test_the_model_sample_join_refuses_a_name_that_climbs_out(tmp_path):
    """The containment, asserted where it can be made to fail.

    Not over HTTP, for the reason the run-sample twin of this test records at
    length: Starlette percent-decodes before matching, so `{filename}` cannot
    carry a `/` and a traversal never reaches the handler on POSIX. The guard is
    still real on Windows, where a backslash is both an ordinary URL character
    and a path separator, and where four CI shards run.
    """
    folder = tmp_path / "loras"
    (folder / "Clementine_samples").mkdir(parents=True)
    (folder / "Clementine_samples" / "ok.jpg").write_bytes(b"\xff\xd8\xff")
    (folder / "Clementine.safetensors").write_bytes(b"weights")

    # Positive control: over-blocking is its own regression.
    assert model_sample_path_within(
        str(folder), "Clementine.safetensors", "ok.jpg"
    ) == str(folder / "Clementine_samples" / "ok.jpg")

    for escape in (
        "../Clementine.safetensors",
        "..",
        "../../etc/passwd",
        "/etc/passwd",
    ):
        with pytest.raises(ValueError):
            model_sample_path_within(str(folder), "Clementine.safetensors", escape)


def test_a_symlinked_model_samples_directory_is_not_its_own_safe_base(tmp_path):
    """The hinge the run-sample route had to learn twice.

    `resolve_path_within` realpaths the base it is handed, so containing the
    filename against the derived directory alone would make a symlinked
    `<stem>_samples` its own safe base - an arbitrary-image reader for any
    allowlisted extension. Registered model folders are less exposed than a
    `source` folder, whose contents are third-party tool output, but the
    directory name here is derived rather than chosen and the owner's disk is
    still the owner's disk.
    """
    folder = tmp_path / "loras"
    folder.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "private.jpg").write_bytes(b"\xff\xd8\xffsecret")
    (folder / "Clementine_samples").symlink_to(outside, target_is_directory=True)

    with pytest.raises(ValueError):
        model_sample_path_within(str(folder), "Clementine.safetensors", "private.jpg")


def test_a_run_name_that_escapes_the_output_root_is_refused(shelf_env, import_folders):
    """The body names a run, never a path. A name that resolves outside the
    registered root is refused rather than read."""
    r = shelf_env.owner.post(
        f"{API}/model-imports",
        json={
            "source_folder_id": import_folders.source_id,
            "run_name": "../../etc",
            "destination_folder_id": import_folders.destination_id,
        },
    )
    assert r.status_code == 400, r.text
    assert list(import_folders.destination_dir.iterdir()) == []


# ── Clearing a run: DELETE /model-folders/{id}/runs/{name} ─────────────────


@pytest.fixture
def run_trash(monkeypatch, tmp_path):
    """A trash we can look inside, standing in for the OS one."""
    bin_dir = tmp_path / "run-trash"
    bin_dir.mkdir()

    def send(path):
        os.replace(path, bin_dir / os.path.basename(path))

    monkeypatch.setattr(model_imports_routes, "send2trash", send)
    return bin_dir


def _trash_run(env, folders, name):
    return env.owner.delete(f"{API}/model-folders/{folders.source_id}/runs/{name}")


def test_clearing_a_run_moves_its_folder_to_the_trash(
    shelf_env, import_folders, run_trash
):
    r = _trash_run(shelf_env, import_folders, "Clementine")
    assert r.status_code == 200, r.text
    assert r.json()["run_name"] == "Clementine"
    assert not import_folders.run_dir.exists()
    assert (run_trash / "Clementine" / "Clementine.safetensors").exists()
    listed = shelf_env.owner.get(
        f"{API}/model-folders/{import_folders.source_id}/runs"
    ).json()["runs"]
    assert listed == []


def test_clearing_refuses_what_is_not_a_run(shelf_env, import_folders, run_trash):
    """A folder with no checkpoint is not a run the grid shows, a link is not
    followed, and a name outside the root is not read: each is left alone."""
    not_a_run = import_folders.output_root / "notes"
    not_a_run.mkdir()
    (not_a_run / "todo.txt").write_text("keep")
    outside = import_folders.output_root.parent / "elsewhere"
    outside.mkdir()
    _write_run_adapter(outside / "elsewhere.safetensors", b"x")
    (import_folders.output_root / "escapes").symlink_to(
        outside, target_is_directory=True
    )
    # Inside the root, so containment passes: trashing it would take the run
    # it points at, not the link the card was drawn from.
    (import_folders.output_root / "alias").symlink_to(
        import_folders.run_dir, target_is_directory=True
    )

    assert _trash_run(shelf_env, import_folders, "notes").status_code == 404
    assert _trash_run(shelf_env, import_folders, "missing").status_code == 404
    assert _trash_run(shelf_env, import_folders, "escapes").status_code == 400
    assert _trash_run(shelf_env, import_folders, "alias").status_code == 409
    assert import_folders.run_dir.exists()
    assert _trash_run(shelf_env, import_folders, "a%5Cb").status_code == 400
    assert (not_a_run / "todo.txt").exists()
    assert (outside / "elsewhere.safetensors").exists()
    assert list(run_trash.iterdir()) == []
    # Over-blocking is its own regression: a real run beside them still goes.
    assert _trash_run(shelf_env, import_folders, "Clementine").status_code == 200


def test_clearing_refuses_a_run_a_job_still_writes_into(
    shelf_env, import_folders, run_trash
):
    uuid = "0123456789abcdef0123456789abcdef"
    save_root = AiToolkitPlugin.handle_for(
        "", uuid, "Busy run", training_folder=str(import_folders.output_root)
    ).save_root
    run_dir = import_folders.output_root / os.path.basename(save_root)
    run_dir.mkdir()
    _write_run_adapter(run_dir / f"{run_dir.name}_000000100.safetensors", b"busy")
    hub = shelf_env.server.hub
    with hub.transaction() as conn:
        conn.execute(
            "INSERT INTO training_run (uuid, library_uuid, name, status, "
            "training_folder, created_at) VALUES (?, 'lib', 'Busy run', "
            "'running', ?, '2026-11-03T00:00:00+00:00')",
            (uuid, str(import_folders.output_root)),
        )
    try:
        r = _trash_run(shelf_env, import_folders, run_dir.name)
        assert r.status_code == 409, r.text
        assert "Busy run" in r.text
        assert run_dir.exists()
        # The run it does not touch still goes, and so does this one once the
        # job has ended.
        assert _trash_run(shelf_env, import_folders, "Clementine").status_code == 200
        with hub.transaction() as conn:
            conn.execute(
                "UPDATE training_run SET status = 'error' WHERE uuid = ?", (uuid,)
            )
        r = _trash_run(shelf_env, import_folders, run_dir.name)
        assert r.status_code == 200, r.text
        assert (run_trash / run_dir.name).exists()
    finally:
        with hub.transaction() as conn:
            conn.execute("DELETE FROM training_run WHERE uuid = ?", (uuid,))


def test_clearing_takes_the_same_slot_as_an_import(
    shelf_env, import_folders, run_trash
):
    assert SHELF_IO_LOCK.acquire(blocking=False)
    try:
        r = _trash_run(shelf_env, import_folders, "Clementine")
        assert r.status_code == 409, r.text
        assert import_folders.run_dir.exists()
    finally:
        SHELF_IO_LOCK.release()


def test_import_routes_refuse_every_share_token(shelf_env):
    for description, restriction in (
        ("import scoped probe", {"resource_type": "character", "resource_id": 1}),
        ("import unscoped probe", {}),
    ):
        token = mint_read_token(shelf_env.owner, description, **restriction)
        client = bearer_client(shelf_env.server, token)
        assert client.get(f"{API}/pictures").status_code == 200, (
            f"{description} is dead; the refusals below would prove nothing"
        )
        for method, path, kwargs in _IMPORT_ROUTES:
            assert_real_route(shelf_env.server.api, method, path)
            r = client.request(method, path, **kwargs)
            assert r.status_code == 403, (
                f"{description} reached {method} {path}: {r.status_code} {r.text}"
            )


def test_local_owner_reaches_every_import_route(shelf_env):
    for method, path, kwargs in _IMPORT_ROUTES:
        for headers in ({}, _xff(LAN_IPV4), _xff("100.64.0.5")):
            r = shelf_env.owner.request(method, path, headers=headers, **kwargs)
            assert "restricted to local" not in r.text, (
                f"{method} {path} from {headers or 'loopback'} was refused as "
                f"non-local: {r.status_code} {r.text}"
            )


def test_remote_owner_is_refused_on_every_import_route_naming_the_flag(shelf_env):
    for method, path, kwargs in _IMPORT_ROUTES:
        r = shelf_env.owner.request(method, path, headers=_xff("8.8.8.8"), **kwargs)
        assert r.status_code == 403, f"{method} {path}: {r.status_code} {r.text}"
        assert "allow_remote_host_ops" in r.text, (
            f"{method} {path} denied without naming the setting that enables it: "
            f"{r.text}"
        )


# ===========================================================================
# The managed store (B7) - it is always there, and it does not go away
# ===========================================================================


@pytest.fixture
def managed_folder(shelf_env, tmp_path):
    """A managed row and a plain user row, so both delete directions are live.

    Registered here rather than relied on from server start, because the autouse
    re-seed wipes ``model_folder`` before every test - which is what keeps the
    shelf assertions above deterministic.
    """
    store = tmp_path / "managed"
    plain = tmp_path / "plain"
    store.mkdir()
    plain.mkdir()
    with shelf_env.server.hub.transaction() as conn:
        managed_id = int(
            conn.execute(
                "INSERT INTO model_folder (path, kind, owner, movable, created_at) "
                "VALUES (?, 'managed', 'pixlstash', 'root_only', "
                "'2026-08-09T00:00:00Z')",
                (str(store),),
            ).lastrowid
        )
        plain_id = int(
            conn.execute(
                "INSERT INTO model_folder (path, kind, movable, created_at) "
                "VALUES (?, 'user', 'per_item', '2026-08-09T00:00:00Z')",
                (str(plain),),
            ).lastrowid
        )
    return SimpleNamespace(managed_id=managed_id, plain_id=plain_id)


def test_the_managed_store_cannot_be_forgotten(shelf_env, managed_folder):
    """409, not 403: the owner is fully authorized and the request is well
    formed. What refuses it is the state of the target row."""
    r = shelf_env.owner.delete(f"{API}/model-folders/{managed_folder.managed_id}")
    assert r.status_code == 409, r.text
    assert (
        shelf_env.server.hub.fetchone(
            "SELECT id FROM model_folder WHERE id = ?", (managed_folder.managed_id,)
        )
        is not None
    )


def test_forgetting_an_ordinary_folder_still_works(shelf_env, managed_folder):
    """The other direction. Over-blocking is its own regression, and a refusal
    that also caught `user` folders would break the shelf's only tombstone."""
    r = shelf_env.owner.delete(f"{API}/model-folders/{managed_folder.plain_id}")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "success"
    assert (
        shelf_env.server.hub.fetchone(
            "SELECT id FROM model_folder WHERE id = ?", (managed_folder.plain_id,)
        )
        is None
    )


def test_forgetting_a_folder_takes_the_same_job_slot_as_a_move_and_an_import(
    shelf_env, managed_folder
):
    """One shelf I/O slot machine-wide (#1017).

    Forgetting a folder deletes exactly the ``model_file`` rows a running move is
    repointing. Let it interleave and the move's UPDATE matches nothing, which
    SQL reports as success - so the source got unlinked and the destination bytes
    ended up registered nowhere. The mover refuses such a commit on its own side
    too; this is the half that stops the interleaving from ever starting.
    """
    assert SHELF_IO_LOCK.acquire(blocking=False), "the slot was left held"
    try:
        r = shelf_env.owner.delete(f"{API}/model-folders/{managed_folder.plain_id}")
        assert r.status_code == 409, r.text
        # Which 409: this route has three, and the other two are permanent
        # refusals of the row rather than "try again in a moment".
        assert "move or an import is running" in r.json()["detail"], r.text
        assert (
            shelf_env.server.hub.fetchone(
                "SELECT id FROM model_folder WHERE id = ?", (managed_folder.plain_id,)
            )
            is not None
        ), "the folder was forgotten despite the 409"
    finally:
        SHELF_IO_LOCK.release()

    # Positive control: with the slot free the same forget is accepted, and the
    # slot is handed back rather than stranded for the life of the process.
    assert (
        shelf_env.owner.delete(
            f"{API}/model-folders/{managed_folder.plain_id}"
        ).status_code
        == 200
    )
    assert SHELF_IO_LOCK.acquire(blocking=False), "the slot was not released"
    SHELF_IO_LOCK.release()


def test_the_managed_kind_cannot_be_created_over_http(shelf_env, tmp_path):
    """The refusal above is only worth anything if a second managed row cannot
    be made in the first place."""
    r = shelf_env.owner.post(
        f"{API}/model-folders",
        json={"path": str(tmp_path / "second-store"), "kind": "managed"},
    )
    assert r.status_code == 400, r.text


# ===========================================================================
# Relocating the managed store - a B7 move of every file it holds
# ===========================================================================


@pytest.fixture
def relocatable_store(shelf_env, tmp_path):
    """A managed store with two adapters in it, and an empty target drive."""
    from pixlstash.routes import model_moves

    model_moves._job = None
    store = tmp_path / "store"
    target = tmp_path / "big-drive" / "models"
    store.mkdir()
    with shelf_env.server.hub.transaction() as conn:
        managed_id = int(
            conn.execute(
                "INSERT INTO model_folder (path, kind, owner, movable, created_at) "
                "VALUES (?, 'managed', 'pixlstash', 'root_only', "
                "'2026-08-09T00:00:00Z')",
                (str(store),),
            ).lastrowid
        )
        for index, name in enumerate(("one.safetensors", "two.safetensors")):
            (store / name).write_bytes(name.encode() * 512)
            model_id = int(
                conn.execute(
                    "INSERT INTO model (file_kind, kind, sha256, filename, "
                    "provenance, file_size, created_at) VALUES ('adapter', 'lora', "
                    "?, ?, 'external', ?, '2026-08-09T00:00:00Z')",
                    (_h(f"stored{index}z"), name, 512 * len(name)),
                ).lastrowid
            )
            conn.execute(
                "INSERT INTO model_file (model_id, model_folder_id, relpath, "
                "state, seen_at, file_mtime) VALUES (?, ?, ?, 'present', "
                "'2026-08-09T00:00:00Z', 1)",
                (model_id, managed_id, name),
            )
        # A tombstone: a file the store once held and no longer has. It must
        # survive the relocation rather than be dropped with the old row.
        ghost = int(
            conn.execute(
                "INSERT INTO model (file_kind, kind, sha256, filename, "
                "provenance, file_size, created_at) VALUES ('adapter', 'lora', "
                "?, 'ghost.safetensors', 'external', 10, '2026-08-09T00:00:00Z')",
                (_h("ghostz"),),
            ).lastrowid
        )
        conn.execute(
            "INSERT INTO model_file (model_id, model_folder_id, relpath, state, "
            "seen_at) VALUES (?, ?, 'ghost.safetensors', 'missing', "
            "'2026-08-09T00:00:00Z')",
            (ghost, managed_id),
        )
    return SimpleNamespace(store=store, target=target, managed_id=managed_id)


def _managed_rows(shelf_env):
    return shelf_env.server.hub.fetchall(
        "SELECT id, path, kind FROM model_folder WHERE kind = 'managed' ORDER BY id"
    )


def test_relocating_the_store_moves_its_files_and_keeps_one_managed_row(
    shelf_env, relocatable_store
):
    r = shelf_env.owner.post(
        f"{API}/model-folders/{relocatable_store.managed_id}/relocate",
        json={"path": str(relocatable_store.target)},
    )
    assert r.status_code == 202, r.text
    body = _await_move(shelf_env)
    assert [item["status"] for item in body["results"]] == ["moved", "moved"]

    assert sorted(p.name for p in relocatable_store.target.iterdir()) == [
        "one.safetensors",
        "two.safetensors",
    ]
    assert not relocatable_store.store.exists(), "the vacated directory was tidied"

    managed = _managed_rows(shelf_env)
    assert len(managed) == 1, "exactly one managed folder, always"
    assert managed[0]["path"] == str(relocatable_store.target)
    assert managed[0]["id"] != relocatable_store.managed_id, (
        "the new row is the store now; the old one is gone"
    )

    # Every row the old store held now belongs to the new one - including the
    # tombstone, which came across rather than being dropped with the old row:
    # the store moving is not news about whether that file came back. (The
    # module's own seeded folder 1 is not part of this and is excluded.)
    rows = shelf_env.server.hub.fetchall(
        "SELECT relpath, state FROM model_file WHERE model_folder_id = ? "
        "ORDER BY relpath",
        (managed[0]["id"],),
    )
    assert {row["relpath"]: row["state"] for row in rows} == {
        "ghost.safetensors": "missing",
        "one.safetensors": "present",
        "two.safetensors": "present",
    }
    assert (
        shelf_env.server.hub.fetchall(
            "SELECT relpath FROM model_file WHERE model_folder_id = ?",
            (relocatable_store.managed_id,),
        )
        == []
    )


def test_a_relocation_interrupted_before_the_promotion_leaves_one_managed_row(
    shelf_env, relocatable_store, monkeypatch
):
    """The crash window that is specific to relocation. Every file may already
    have moved and the promotion may not have run - and that must still leave
    exactly one managed folder and no row naming a file that is gone."""
    from pixlstash.routes import model_moves

    monkeypatch.setattr(
        model_moves,
        "_finish_relocation",
        lambda *args, **kwargs: None,  # the process died before the promotion
    )
    r = shelf_env.owner.post(
        f"{API}/model-folders/{relocatable_store.managed_id}/relocate",
        json={"path": str(relocatable_store.target)},
    )
    assert r.status_code == 202, r.text
    _await_move(shelf_env)

    managed = _managed_rows(shelf_env)
    assert len(managed) == 1, "a half-done relocation must never leave two stores"
    assert managed[0]["id"] == relocatable_store.managed_id, (
        "the old store is still the store until the promotion commits"
    )
    # Every present row this relocation touched still names a file that exists.
    # Scoped to the two folders involved: the module's seeded folder 1 is a
    # fixture with no files behind it and is not what this asserts about.
    for row in shelf_env.server.hub.fetchall(
        "SELECT f.path, mf.relpath FROM model_file mf "
        "JOIN model_folder f ON f.id = mf.model_folder_id "
        "WHERE mf.state = 'present' AND f.path IN (?, ?)",
        (str(relocatable_store.store), str(relocatable_store.target)),
    ):
        assert os.path.exists(os.path.join(row["path"], row["relpath"])), (
            f"{row['relpath']} is registered but is not on disk"
        )


def test_a_symlink_into_a_system_directory_is_refused_not_followed(
    shelf_env, relocatable_store, tmp_path
):
    """The blocklist is canonicalized, not lexical.

    Two reviews disagreed. The security sign-off filed the lexical check under
    "explicitly not a finding" because owner-chosen paths are trusted and an
    owner who may name ``/usr`` directly gains nothing by naming a link to it.
    That is right about boundaries and beside the point about *this* check:
    there is no non-owner principal, so the blocklist is not a boundary, it is
    the guard against the owner relocating the store onto a system directory by
    accident - and a symlink is exactly the accident the owner cannot see in the
    path they typed. Lexically checked, this route would ``makedirs`` under
    ``/usr``, move every file of the store there, and ``rmdir`` around it.
    """
    link = tmp_path / "big-drive-link"
    os.symlink("/usr", str(link))
    url = f"{API}/model-folders/{relocatable_store.managed_id}/relocate"

    r = shelf_env.owner.post(url, json={"path": str(link / "models")})
    assert r.status_code == 400, f"a link into /usr was accepted: {r.status_code}"
    assert "restricted system directory" in r.text, r.text
    assert not os.path.exists("/usr/models"), "the relocation wrote through the link"
    assert sorted(p.name for p in relocatable_store.store.iterdir()) == [
        "one.safetensors",
        "two.safetensors",
    ]

    # Positive control, because over-blocking is its own regression: a link to
    # an ordinary directory still relocates, and the store is registered at the
    # location it really landed in rather than at the name it was reached by.
    alias = tmp_path / "alias"
    os.symlink(str(relocatable_store.target.parent), str(alias))
    assert (
        shelf_env.owner.post(url, json={"path": str(alias / "models")}).status_code
        == 202
    )
    _await_move(shelf_env)
    assert [row["path"] for row in _managed_rows(shelf_env)] == [
        str(relocatable_store.target)
    ]


def test_a_relocation_cannot_put_the_store_inside_a_reference_folder(
    shelf_env, relocatable_store, tmp_path
):
    """A store inside a reference folder would put its files under a root the
    library indexes and serves. Refused with nothing moved. Positive control: a
    destination outside that folder still relocates."""
    from pixlstash.db_models.reference_folder import (
        ReferenceFolder,
        ReferenceFolderStatus,
    )

    photos = tmp_path / "photos"
    photos.mkdir()

    def _add(session):
        session.add(
            ReferenceFolder(
                folder=str(photos), label="photos", status=ReferenceFolderStatus.ACTIVE
            )
        )
        session.commit()

    shelf_env.server.vault.db.run_task(_add)
    url = f"{API}/model-folders/{relocatable_store.managed_id}/relocate"

    inside = photos / "models"
    r = shelf_env.owner.post(url, json={"path": str(inside)})
    assert r.status_code == 409, r.text
    assert "reference folder" in r.text, r.text
    assert not inside.exists()
    assert sorted(p.name for p in relocatable_store.store.iterdir()) == [
        "one.safetensors",
        "two.safetensors",
    ]

    assert (
        shelf_env.owner.post(
            url, json={"path": str(relocatable_store.target)}
        ).status_code
        == 202
    )
    _await_move(shelf_env)
    assert [row["path"] for row in _managed_rows(shelf_env)] == [
        str(relocatable_store.target)
    ]


def test_a_relocation_cannot_put_the_store_around_a_reference_folder(
    shelf_env, relocatable_store, tmp_path
):
    """The reverse direction: a destination that contains a reference folder is
    refused too, since the store would sit over a root the library indexes.
    Nothing moves. Positive control: the same store still relocates to a
    destination that contains no reference folder."""
    from pixlstash.db_models.reference_folder import (
        ReferenceFolder,
        ReferenceFolderStatus,
    )

    photos = tmp_path / "photos"
    refs = photos / "refs"
    refs.mkdir(parents=True)

    def _add(session):
        session.add(
            ReferenceFolder(
                folder=str(refs), label="refs", status=ReferenceFolderStatus.ACTIVE
            )
        )
        session.commit()

    shelf_env.server.vault.db.run_task(_add)
    url = f"{API}/model-folders/{relocatable_store.managed_id}/relocate"

    r = shelf_env.owner.post(url, json={"path": str(photos)})
    assert r.status_code == 409, r.text
    assert "reference folder" in r.text, r.text
    assert not (photos / "models").exists()
    assert sorted(p.name for p in relocatable_store.store.iterdir()) == [
        "one.safetensors",
        "two.safetensors",
    ]

    assert (
        shelf_env.owner.post(
            url, json={"path": str(relocatable_store.target)}
        ).status_code
        == 202
    )
    _await_move(shelf_env)
    assert [row["path"] for row in _managed_rows(shelf_env)] == [
        str(relocatable_store.target)
    ]


def test_a_relocation_target_must_be_absolute_and_off_the_system_blocklist(
    shelf_env, relocatable_store
):
    """The only caller-supplied host path in the whole B7 stack, and it had no
    test at all: nulling the guard left the suite green.

    Owner-chosen paths are trusted here (the reference-folder precedent), so the
    guard is narrow on purpose - absolute, and not a system directory - but it
    is the difference between relocating the store onto ``/etc`` and not. Both
    refusals plus the positive control below, because over-blocking would make
    the store unmovable.
    """
    url = f"{API}/model-folders/{relocatable_store.managed_id}/relocate"
    for path, why in (
        ("/etc/pixlstash-models", "restricted system directory"),
        ("relative/models", "absolute"),
    ):
        r = shelf_env.owner.post(url, json={"path": path})
        assert r.status_code == 400, f"{path} was accepted: {r.status_code} {r.text}"
        assert why in r.text, f"{path} was refused without saying why: {r.text}"
    # Nothing moved and the store is still the store.
    assert sorted(p.name for p in relocatable_store.store.iterdir()) == [
        "one.safetensors",
        "two.safetensors",
    ]
    assert [row["id"] for row in _managed_rows(shelf_env)] == [
        relocatable_store.managed_id
    ]

    # Positive control: an ordinary absolute path is still accepted.
    assert (
        shelf_env.owner.post(
            url, json={"path": str(relocatable_store.target)}
        ).status_code
        == 202
    )
    _await_move(shelf_env)


def test_only_the_managed_store_can_be_relocated(shelf_env, tmp_path):
    """An ordinary folder is one the owner registered; moving it is the owner's
    own act, and re-registering is how the shelf hears about it."""
    plain = tmp_path / "plain"
    plain.mkdir()
    with shelf_env.server.hub.transaction() as conn:
        plain_id = int(
            conn.execute(
                "INSERT INTO model_folder (path, kind, movable, created_at) "
                "VALUES (?, 'user', 'per_item', '2026-08-09T00:00:00Z')",
                (str(plain),),
            ).lastrowid
        )
    r = shelf_env.owner.post(
        f"{API}/model-folders/{plain_id}/relocate",
        json={"path": str(tmp_path / "elsewhere")},
    )
    assert r.status_code == 409, r.text


def test_relocate_is_owner_only_and_local_only(shelf_env, relocatable_store):
    path = f"{API}/model-folders/{relocatable_store.managed_id}/relocate"
    body = {"json": {"path": str(relocatable_store.target)}}

    token = mint_read_token(shelf_env.owner, "relocate probe")
    client = bearer_client(shelf_env.server, token)
    assert client.get(f"{API}/pictures").status_code == 200, (
        "the READ token is dead; the refusal below would prove nothing"
    )
    assert_real_route(shelf_env.server.api, "POST", path)
    assert client.post(path, **body).status_code == 403

    remote = shelf_env.owner.post(path, headers=_xff("8.8.8.8"), **body)
    assert remote.status_code == 403, remote.text
    assert "allow_remote_host_ops" in remote.text

    # Positive control: the local owner is not blocked.
    local = shelf_env.owner.post(path, headers=_xff(LAN_IPV4), **body)
    assert "restricted to local" not in local.text, local.text
    # Accepted, and then waited for. The status code is asserted because
    # `_await_move` cannot tell "the job finished" from "there was never a job":
    # the fixture nulls `_job`, and a snapshot of nothing reads `idle`, so a
    # positive control that regressed to a 409 would be awaited in name only.
    # And it is waited for because it really relocates - the job runs on a
    # daemon thread whose ending repoints folder rows, and for the download
    # folder, which shares this route, records a machine-global location. Left
    # running it finishes inside whichever test comes next.
    assert local.status_code == 202, local.text
    _await_move(shelf_env)


def test_relocating_keeps_the_stores_subdirectories(shelf_env, relocatable_store):
    """The store is ``movable='root_only'`` - it moves as a unit - so its tree
    has to arrive as a tree. Flattened, two runs holding a same-named checkpoint
    collide and the store can never be relocated at all."""
    with shelf_env.server.hub.transaction() as conn:
        for run in ("runA", "runB"):
            nested = relocatable_store.store / run
            nested.mkdir()
            (nested / "model.safetensors").write_bytes(run.encode() * 512)
            model_id = int(
                conn.execute(
                    "INSERT INTO model (file_kind, kind, sha256, filename, "
                    "provenance, file_size, created_at) VALUES ('adapter', 'lora', "
                    "?, 'model.safetensors', 'external', ?, '2026-08-09T00:00:00Z')",
                    (_h(f"nested{run}"), 512 * len(run)),
                ).lastrowid
            )
            conn.execute(
                "INSERT INTO model_file (model_id, model_folder_id, relpath, "
                "state, seen_at, file_mtime) VALUES (?, ?, ?, 'present', "
                "'2026-08-09T00:00:00Z', 1)",
                (model_id, relocatable_store.managed_id, f"{run}/model.safetensors"),
            )

    r = shelf_env.owner.post(
        f"{API}/model-folders/{relocatable_store.managed_id}/relocate",
        json={"path": str(relocatable_store.target)},
    )
    assert r.status_code == 202, r.text
    body = _await_move(shelf_env)
    assert [item["status"] for item in body["results"]] == ["moved"] * 4, body

    for run in ("runA", "runB"):
        assert (relocatable_store.target / run / "model.safetensors").exists()
    managed = _managed_rows(shelf_env)
    assert len(managed) == 1
    assert managed[0]["path"] == str(relocatable_store.target)
    relpaths = {
        row["relpath"]
        for row in shelf_env.server.hub.fetchall(
            "SELECT relpath FROM model_file WHERE model_folder_id = ? AND "
            "state = 'present'",
            (managed[0]["id"],),
        )
    }
    assert relpaths == {
        "one.safetensors",
        "two.safetensors",
        "runA/model.safetensors",
        "runB/model.safetensors",
    }
    assert not relocatable_store.store.exists(), "the emptied tree was not tidied"


def test_a_relocation_with_a_failed_file_does_not_promote_the_new_folder(
    shelf_env, relocatable_store, monkeypatch
):
    """The promotion is the point of no return, so it must not run over a
    half-moved store. One unverifiable file and the managed row stays exactly
    where it was, with whatever moved catalogued under an ordinary folder."""
    from pixlstash.services import model_mover

    monkeypatch.setattr(model_mover, "same_device", lambda *_: False)
    monkeypatch.setattr(model_mover, "file_digest", lambda path, **_: "0" * 64)

    r = shelf_env.owner.post(
        f"{API}/model-folders/{relocatable_store.managed_id}/relocate",
        json={"path": str(relocatable_store.target)},
    )
    assert r.status_code == 202, r.text
    body = _await_move(shelf_env)
    assert {item["status"] for item in body["results"]} == {"failed"}

    managed = _managed_rows(shelf_env)
    assert len(managed) == 1
    assert managed[0]["id"] == relocatable_store.managed_id, (
        "the store was promoted despite files that never arrived"
    )
    assert (relocatable_store.store / "one.safetensors").exists()


def test_relocating_the_store_onto_a_folder_the_shelf_knows_finishes(
    shelf_env, relocatable_store
):
    """The owner copied part of the store over by hand first, and registered it.
    The store's own row for that file is a tombstone of the copy that is there."""
    target = relocatable_store.target
    target.mkdir(parents=True)
    write_adapter(target / "ghost.safetensors")
    r = shelf_env.owner.post(f"{API}/model-folders", json={"path": str(target)})
    assert r.status_code in (200, 201), r.text
    target_id = r.json()["id"]
    ModelFolderScanner(shelf_env.server.hub).scan_folder(target_id, str(target), "user")

    r = shelf_env.owner.post(
        f"{API}/model-folders/{relocatable_store.managed_id}/relocate",
        json={"path": str(target)},
    )
    assert r.status_code == 202, r.text
    _await_move(shelf_env)

    assert [row["id"] for row in _managed_rows(shelf_env)] == [target_id]
    rows = shelf_env.server.hub.fetchall(
        "SELECT relpath, state FROM model_file WHERE model_folder_id = ?",
        (target_id,),
    )
    assert {row["relpath"]: row["state"] for row in rows} == {
        "ghost.safetensors": "present",
        "one.safetensors": "present",
        "two.safetensors": "present",
    }


def test_relocating_the_store_keeps_downloads_going_to_it(
    shelf_env, relocatable_store, tmp_path
):
    default_id = shelf_env.owner.post(
        f"{API}/model-folders",
        json={"path": _new_folder_path(str(tmp_path), "default")},
    ).json()["id"]
    for folder_id, mark in (
        (default_id, "is_default"),
        (relocatable_store.managed_id, "is_download_target"),
    ):
        r = shelf_env.owner.patch(f"{API}/model-folders/{folder_id}", json={mark: True})
        assert r.status_code == 200, r.text

    r = shelf_env.owner.post(
        f"{API}/model-folders/{relocatable_store.managed_id}/relocate",
        json={"path": str(relocatable_store.target)},
    )
    assert r.status_code == 202, r.text
    _await_move(shelf_env)

    folders = shelf_env.owner.get(f"{API}/model-folders").json()["folders"]
    assert [f["path"] for f in folders if f["is_download_target"]] == [
        str(relocatable_store.target)
    ]


# ===========================================================================
# Relocating PixlStash's own download folder (#905, closing #112)
# ===========================================================================


@pytest.fixture
def relocatable_downloads(shelf_env, tmp_path, monkeypatch):
    """The download folder as it really is: one engine, and a companion.

    The companion is the whole reason this needs its own coverage. The
    declaration gives a ``model_file`` row to the engine file alone, so the mover
    - which moves rows - never sees the label set beside it. A relocation that
    only moved the rows would leave a tagger that cannot load and would be
    downloaded again, which is the failure #905 exists to prevent.

    ``_pixlstash_data_dir`` is redirected rather than the env override, because
    the override wins over the recorded location and this fixture is here to
    watch that recording happen.
    """
    from pixlstash.routes import model_moves
    from pixlstash.services import builtin_models

    model_moves._job = None
    data_dir = tmp_path / "userdata"
    monkeypatch.setattr(builtin_models, "_pixlstash_data_dir", lambda: str(data_dir))
    downloads = data_dir / builtin_models.BUILTIN_DIRNAME
    downloads.mkdir(parents=True)
    assert builtin_models.builtin_model_dir() == str(downloads)

    (downloads / "pixlstash-anomaly-tagger.safetensors").write_bytes(b"weights" * 64)
    (downloads / "pixlstash-anomaly-tagger_meta.json").write_text('{"labels": []}')
    folder_id = builtin_models.declare_builtin_models(
        shelf_env.server.hub, str(downloads)
    )
    return SimpleNamespace(
        downloads=downloads,
        target=tmp_path / "big-drive" / "models",
        folder_id=folder_id,
        pointer=data_dir / builtin_models.BUILTIN_MODEL_DIR_POINTER,
    )


def test_relocating_the_download_folder_takes_the_companions_with_it(
    shelf_env, relocatable_downloads
):
    """A declared engine has a row; the files it needs beside it do not."""
    r = shelf_env.owner.post(
        f"{API}/model-folders/{relocatable_downloads.folder_id}/relocate",
        json={"path": str(relocatable_downloads.target)},
    )
    assert r.status_code == 202, r.text
    body = _await_move(shelf_env)
    assert [item["status"] for item in body["results"]] == ["moved"]

    assert sorted(p.name for p in relocatable_downloads.target.iterdir()) == [
        "pixlstash-anomaly-tagger.safetensors",
        "pixlstash-anomaly-tagger_meta.json",
    ]
    assert not relocatable_downloads.downloads.exists()


def test_the_download_folder_can_move_into_a_folder_inside_itself(
    shelf_env, relocatable_downloads
):
    target = relocatable_downloads.downloads / "engines"
    r = shelf_env.owner.post(
        f"{API}/model-folders/{relocatable_downloads.folder_id}/relocate",
        json={"path": str(target)},
    )
    assert r.status_code == 202, r.text
    assert [i["status"] for i in _await_move(shelf_env)["results"]] == ["moved"]
    assert sorted(p.name for p in target.iterdir()) == [
        "pixlstash-anomaly-tagger.safetensors",
        "pixlstash-anomaly-tagger_meta.json",
    ]


def test_a_download_folder_swapped_for_a_link_during_its_relocation_is_left_alone(
    shelf_env, relocatable_downloads, tmp_path, monkeypatch
):
    """The companions follow by name once every engine is copied, which can take
    minutes. The folder swapped for a link meanwhile must not send the files
    behind the link to the new location."""
    downloads = relocatable_downloads.downloads
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "notes.txt").write_text("not a download")
    copy = model_mover.copy_and_digest

    def swapped_during_the_copy(*args, **kwargs):
        written = copy(*args, **kwargs)
        os.rename(downloads, f"{downloads}.real")
        os.symlink(outside, downloads, target_is_directory=True)
        return written

    monkeypatch.setattr(model_mover, "same_device", lambda *_: False)
    monkeypatch.setattr(model_mover, "copy_and_digest", swapped_during_the_copy)
    r = shelf_env.owner.post(
        f"{API}/model-folders/{relocatable_downloads.folder_id}/relocate",
        json={"path": str(relocatable_downloads.target)},
    )
    assert r.status_code == 202, r.text
    assert [item["status"] for item in _await_move(shelf_env)["results"]] == [
        "source_kept"
    ]
    assert (outside / "notes.txt").read_text() == "not a download"
    assert not (relocatable_downloads.target / "notes.txt").exists()


def test_an_empty_download_folder_still_relocates(shelf_env, relocatable_downloads):
    """The obvious first thing to do on a fresh install: send the downloads to
    the big drive BEFORE anything is fetched. Nothing to move is not nothing to
    do - the location still has to be recorded, or the first download lands in
    the folder the owner just moved away from."""
    from pixlstash.services import builtin_models

    for leftover in relocatable_downloads.downloads.iterdir():
        leftover.unlink()
    with shelf_env.server.hub.transaction() as conn:
        conn.execute(
            "UPDATE model_file SET state = 'missing' WHERE model_folder_id = ?",
            (relocatable_downloads.folder_id,),
        )

    r = shelf_env.owner.post(
        f"{API}/model-folders/{relocatable_downloads.folder_id}/relocate",
        json={"path": str(relocatable_downloads.target)},
    )
    assert r.status_code == 202, r.text
    assert _await_move(shelf_env)["results"] == []
    assert builtin_models.builtin_model_dir() == str(relocatable_downloads.target)


def test_a_relocated_download_folder_is_where_the_next_download_goes(
    shelf_env, relocatable_downloads
):
    """The point of the whole change. If the accessor still named the old path,
    every engine would be fetched again into the folder just emptied."""
    from pixlstash.services import builtin_models

    r = shelf_env.owner.post(
        f"{API}/model-folders/{relocatable_downloads.folder_id}/relocate",
        json={"path": str(relocatable_downloads.target)},
    )
    assert r.status_code == 202, r.text
    _await_move(shelf_env)

    assert builtin_models.builtin_model_dir() == str(relocatable_downloads.target)
    assert relocatable_downloads.pointer.read_text().strip() == str(
        relocatable_downloads.target
    )
    # And the shelf agrees: one row for the folder, at the new path, still ours.
    rows = shelf_env.server.hub.fetchall(
        "SELECT path, kind, owner, movable FROM model_folder WHERE owner = 'pixlstash' "
        "AND kind = 'foreign'"
    )
    assert [dict(row) for row in rows] == [
        {
            "path": str(relocatable_downloads.target),
            "kind": "foreign",
            "owner": "pixlstash",
            "movable": "root_only",
        }
    ]


def test_a_root_only_folder_with_no_relocate_route_is_still_refused(
    shelf_env, relocatable_downloads, tmp_path
):
    """The InsightFace packs carry the same kind, owner and `movable` as the
    download folder - `declare_folder` writes all three the same way - so the
    route cannot key on those columns. #906 is what opens this one."""
    packs = tmp_path / "insightface" / "models"
    packs.mkdir(parents=True)
    with shelf_env.server.hub.transaction() as conn:
        packs_id = int(
            conn.execute(
                "INSERT INTO model_folder (path, kind, owner, movable, created_at) "
                "VALUES (?, 'foreign', 'pixlstash', 'root_only', "
                "'2026-08-09T00:00:00Z')",
                (str(packs),),
            ).lastrowid
        )
    r = shelf_env.owner.post(
        f"{API}/model-folders/{packs_id}/relocate",
        json={"path": str(tmp_path / "elsewhere")},
    )
    assert r.status_code == 409, r.text

    # ...and the list says so up front, so the UI offers Move on neither.
    folders = {
        row["id"]: row["relocatable"]
        for row in shelf_env.owner.get(f"{API}/model-folders").json()["folders"]
    }
    assert folders[packs_id] is False
    assert folders[relocatable_downloads.folder_id] is True


# ===========================================================================
# The verb layer (F3): PATCH /models and POST /models/forget
# ===========================================================================


def _model_row(shelf_env, model_id: int) -> dict:
    row = shelf_env.server.hub.fetchone("SELECT * FROM model WHERE id = ?", (model_id,))
    assert row is not None, f"model {model_id} is gone"
    return dict(row)


def _set_states(shelf_env, model_id: int, state: str) -> None:
    with shelf_env.server.hub.transaction() as conn:
        conn.execute(
            "UPDATE model_file SET state = ? WHERE model_id = ?", (state, model_id)
        )


def test_an_edit_writes_only_the_fields_it_names(shelf_env):
    """Three verbs share one route, so the field that is NOT sent is the whole
    contract: setting a base model across a selection must not blank the names
    in it."""
    alice = shelf_env.model_ids["alice.safetensors"]
    bob = shelf_env.model_ids["bob.safetensors"]
    before = {mid: _model_row(shelf_env, mid) for mid in (alice, bob)}

    r = shelf_env.owner.patch(
        f"{API}/models", json={"ids": [alice, bob], "base_model": "FLUX.2"}
    )
    assert r.status_code == 200, r.text
    assert r.json() == {"updated": sorted([alice, bob]), "fields": ["base_model"]}

    for mid in (alice, bob):
        after = _model_row(shelf_env, mid)
        assert after["base_model"] == "FLUX.2"
        assert after["display_name"] == before[mid]["display_name"], (
            "an unmentioned column was written"
        )
        assert after["kind"] == before[mid]["kind"]


def test_an_explicit_null_clears_the_column(shelf_env):
    """Distinct from "not sent". Clearing a wrong base model back to unset is a
    correction the owner is entitled to make, and it is what puts the row back
    in the filter's `not set` bucket."""
    alice = shelf_env.model_ids["alice.safetensors"]
    r = shelf_env.owner.patch(
        f"{API}/models", json={"ids": [alice], "base_model": None}
    )
    assert r.status_code == 200, r.text
    assert r.json()["fields"] == ["base_model"]
    assert _model_row(shelf_env, alice)["base_model"] is None


def _adapter(shelf_env, sha256: str) -> dict:
    r = shelf_env.owner.get(f"{API}/adapters/{sha256}")
    assert r.status_code == 200, r.text
    return r.json()


def test_trigger_words_are_set_across_a_selection_and_served_as_a_list(shelf_env):
    """One training run's checkpoints share a trigger, so this verb is a bulk
    one. Blanks and repeats are dropped; the order the owner gave is kept."""
    alice = shelf_env.model_ids["alice.safetensors"]
    bob = shelf_env.model_ids["bob.safetensors"]

    r = shelf_env.owner.patch(
        f"{API}/models",
        json={"ids": [alice, bob], "trigger_words": [" ohwx ", "", "woman", "ohwx"]},
    )
    assert r.status_code == 200, r.text
    assert r.json() == {"updated": sorted([alice, bob]), "fields": ["trigger_words"]}

    for sha256 in (ADAPTER_WITH_BASE, ADAPTER_WITH_BASE_2):
        served = _adapter(shelf_env, sha256)
        assert served["trigger_words"] == ["ohwx", "woman"]
        assert served["trigger_words_source"] == "recorded"
    assert _model_row(shelf_env, alice)["display_name"] == "Alice", (
        "an unmentioned column was written"
    )
    # Untouched rows say nothing rather than an empty default of some kind.
    untouched = _adapter(shelf_env, ADAPTER_NO_BASE)
    assert untouched["trigger_words"] == []
    assert untouched["trigger_words_source"] is None


@pytest.mark.parametrize("cleared", [[], ["  "]])
def test_an_empty_list_is_stored_as_no_trigger_word_not_left_for_a_scan(
    shelf_env, cleared
):
    """Not every LoRA has a trigger word, so "none" is an answer. The scanner
    upserts ``COALESCE(model.trigger_words, excluded…)``: stored as NULL, the
    next scan would put the header's tag table straight back."""
    alice = shelf_env.model_ids["alice.safetensors"]
    with shelf_env.server.hub.transaction() as conn:
        conn.execute(
            "UPDATE model SET trigger_words = ? WHERE id = ?",
            ('["portrait", "solo"]', alice),
        )
    assert _adapter(shelf_env, ADAPTER_WITH_BASE)["trigger_words"] == [
        "portrait",
        "solo",
    ]

    r = shelf_env.owner.patch(
        f"{API}/models", json={"ids": [alice], "trigger_words": cleared}
    )
    assert r.status_code == 200, r.text
    assert _model_row(shelf_env, alice)["trigger_words"] == "[]"
    served = _adapter(shelf_env, ADAPTER_WITH_BASE)
    assert served["trigger_words"] == []
    assert served["trigger_words_source"] is None


def test_a_model_with_no_trigger_word_takes_its_persons_name(shelf_env):
    """The default is served, never stored: it has to follow the assignment.
    A set is not a subject, and a recorded word always wins."""
    server = shelf_env.server
    alice = shelf_env.model_ids["alice.safetensors"]
    _attach(server, ADAPTER_WITH_BASE, "character", shelf_env.character_id)
    # A set carrying the person's own row id: ids are per table, and reading
    # this one as a character would hand a set's LoRA that person's name.
    _attach(server, ADAPTER_WITH_BASE_2, "set", shelf_env.character_id)
    # An attachment whose person is gone names nobody.
    _attach(server, ADAPTER_NO_BASE, "character", 999999)

    rows = {
        row["filename"]: (row["trigger_words"], row["trigger_words_source"])
        for row in shelf_env.owner.get(f"{API}/adapters").json()["adapters"]
    }
    assert rows["alice.safetensors"] == (["Shelf Character"], "character")
    assert rows["bob.safetensors"] == ([], None)
    assert rows["sd_xl_noname.safetensors"] == ([], None)
    assert rows["dana.safetensors"] == ([], None)
    assert _model_row(shelf_env, alice)["trigger_words"] is None, (
        "the default was written to the row"
    )
    # The detail route answers the same way as the list.
    assert _adapter(shelf_env, ADAPTER_WITH_BASE)["trigger_words"] == [
        "Shelf Character"
    ]

    r = shelf_env.owner.patch(
        f"{API}/models", json={"ids": [alice], "trigger_words": ["ohwx"]}
    )
    assert r.status_code == 200, r.text
    served = _adapter(shelf_env, ADAPTER_WITH_BASE)
    assert served["trigger_words"] == ["ohwx"]
    assert served["trigger_words_source"] == "recorded"


def test_a_blank_trigger_word_stays_blank_on_a_model_with_a_person(shelf_env):
    """The person's name is a default for a model nobody has answered for. An
    owner who empties the field has answered - a style LoRA attached to a
    person needs no trigger word, and the name must not come back."""
    alice = shelf_env.model_ids["alice.safetensors"]
    _attach(shelf_env.server, ADAPTER_WITH_BASE, "character", shelf_env.character_id)
    assert _adapter(shelf_env, ADAPTER_WITH_BASE)["trigger_words"] == [
        "Shelf Character"
    ]

    r = shelf_env.owner.patch(
        f"{API}/models", json={"ids": [alice], "trigger_words": []}
    )
    assert r.status_code == 200, r.text
    served = _adapter(shelf_env, ADAPTER_WITH_BASE)
    assert served["trigger_words"] == []
    assert served["trigger_words_source"] is None
    listed = {
        row["filename"]: row["trigger_words"]
        for row in shelf_env.owner.get(f"{API}/adapters").json()["adapters"]
    }
    assert listed["alice.safetensors"] == []

    # Null is the other empty: back to "not set", where the default applies.
    r = shelf_env.owner.patch(
        f"{API}/models", json={"ids": [alice], "trigger_words": None}
    )
    assert r.status_code == 200, r.text
    assert _model_row(shelf_env, alice)["trigger_words"] is None
    served = _adapter(shelf_env, ADAPTER_WITH_BASE)
    assert served["trigger_words"] == ["Shelf Character"]
    assert served["trigger_words_source"] == "character"


def test_the_person_default_is_only_for_models_a_prompt_calls_up(shelf_env):
    """A VAE can be attached to a person as well, and has no trigger word for
    their name to stand in for."""
    vae = _h("vaeattached")
    _add_model(shelf_env, "vae", "person_vae.safetensors", vae)
    _attach(shelf_env.server, vae, "character", shelf_env.character_id)
    _attach(shelf_env.server, UNKNOWN_HASH, "character", shelf_env.character_id)

    served = _adapter(shelf_env, vae)
    assert served["attachments"], "the VAE was not attached, so this proves nothing"
    assert served["trigger_words"] == []
    assert served["trigger_words_source"] is None
    # An unclassified file is as likely a LoRA as anything, and keeps it.
    assert _adapter(shelf_env, UNKNOWN_HASH)["trigger_words"] == ["Shelf Character"]


def test_a_model_with_several_people_takes_the_first_ones_name(shelf_env):
    """The lowest character id, whatever order the attachments come back in, so
    the word does not move between two requests."""
    r = shelf_env.owner.post(f"{API}/characters", json={"name": "Second Person"})
    assert r.status_code in {200, 201}, r.text
    second = r.json().get("id") or r.json()["character"]["id"]
    assert second > shelf_env.character_id
    try:
        # Newest first, so insertion order would name the wrong one.
        _attach(shelf_env.server, ADAPTER_WITH_BASE, "character", second)
        _attach(
            shelf_env.server, ADAPTER_WITH_BASE, "character", shelf_env.character_id
        )
        assert _adapter(shelf_env, ADAPTER_WITH_BASE)["trigger_words"] == [
            "Shelf Character"
        ]
    finally:
        shelf_env.owner.delete(f"{API}/characters/{second}")


def test_checkpoints_serve_trigger_words_as_a_list_too(shelf_env):
    rows = shelf_env.owner.get(f"{API}/checkpoints").json()["checkpoints"]
    assert rows, "no checkpoint was listed, so this proves nothing"
    assert {
        (type(row["trigger_words"]), row["trigger_words_source"]) for row in rows
    } == {(list, None)}


def test_a_trigger_word_outside_ascii_is_found_by_the_search(shelf_env):
    """The search is a LIKE over the stored column, so the word has to be
    stored as typed and not as a JSON escape."""
    alice = shelf_env.model_ids["alice.safetensors"]
    r = shelf_env.owner.patch(
        f"{API}/models", json={"ids": [alice], "trigger_words": ["café"]}
    )
    assert r.status_code == 200, r.text
    r = shelf_env.owner.get(f"{API}/adapters", params={"q": "café"})
    assert _names(r.json()["adapters"]) == {"alice.safetensors"}


def test_a_stored_value_that_is_not_a_list_of_words_is_decoded_safely():
    decode = model_shelf_service.decode_trigger_words
    assert decode(None) == []
    assert decode('["ohwx", 2, "  ", " woman "]') == ["ohwx", "woman"]
    assert decode('{"a": 1}') == []
    # Not JSON at all: served as the one word it is rather than dropped.
    assert decode("ohwx") == ["ohwx"]


def test_trigger_words_are_bounded(shelf_env):
    alice = shelf_env.model_ids["alice.safetensors"]
    limit = model_shelf_routes.MAX_TRIGGER_WORD_LENGTH
    r = shelf_env.owner.patch(
        f"{API}/models", json={"ids": [alice], "trigger_words": ["x" * (limit + 1)]}
    )
    assert r.status_code == 422, r.text
    r = shelf_env.owner.patch(
        f"{API}/models", json={"ids": [alice], "trigger_words": ["x" * limit]}
    )
    assert r.status_code == 200, r.text
    # A file's whole tag table comes back from the dialog it seeded, so the
    # list bound has to sit above one; past it is an unbounded body.
    count = model_shelf_routes.MAX_TRIGGER_WORDS
    words = [f"tag{i}" for i in range(count + 1)]
    r = shelf_env.owner.patch(
        f"{API}/models", json={"ids": [alice], "trigger_words": words}
    )
    assert r.status_code == 422, r.text
    r = shelf_env.owner.patch(
        f"{API}/models", json={"ids": [alice], "trigger_words": words[:count]}
    )
    assert r.status_code == 200, r.text
    assert len(_adapter(shelf_env, ADAPTER_WITH_BASE)["trigger_words"]) == count


def test_a_rename_is_refused_across_a_selection(shelf_env):
    """A name is a fact about one file. In bulk it would give every selected row
    the same name, and there is no undo to walk that back."""
    alice = shelf_env.model_ids["alice.safetensors"]
    bob = shelf_env.model_ids["bob.safetensors"]

    r = shelf_env.owner.patch(
        f"{API}/models", json={"ids": [alice, bob], "display_name": "Both"}
    )
    assert r.status_code == 400
    assert "one model, or on the members of one stack" in r.text
    assert _model_row(shelf_env, alice)["display_name"] == "Alice", (
        "the refusal still wrote"
    )

    # Positive control: one id is the rename, and it works.
    ok = shelf_env.owner.patch(
        f"{API}/models", json={"ids": [alice], "display_name": "Alice Prime"}
    )
    assert ok.status_code == 200, ok.text
    assert _model_row(shelf_env, alice)["display_name"] == "Alice Prime"


def test_a_rename_names_every_member_of_one_stack(shelf_env):
    """A collapsed stack is one row on the shelf, and renaming it sends every
    member it shows. That is one name for one run, not a bulk rename, so it is
    written to all of them - and only when they really are one stack."""
    alice = shelf_env.model_ids["alice.safetensors"]
    dana = shelf_env.model_ids["dana.safetensors"]
    bob = shelf_env.model_ids["bob.safetensors"]
    assert _model_row(shelf_env, alice)["stack_id"] == STACK_ID
    assert _model_row(shelf_env, dana)["stack_id"] == STACK_ID
    assert _model_row(shelf_env, bob)["stack_id"] is None

    # A stack member plus an outsider is still a selection, and still refused.
    r = shelf_env.owner.patch(
        f"{API}/models", json={"ids": [alice, dana, bob], "display_name": "Run"}
    )
    assert r.status_code == 400, r.text
    assert _model_row(shelf_env, dana)["display_name"] == "Dana"
    # Two unstacked models share no stack either: "no stack" is not one stack.
    noname = shelf_env.model_ids["sd_xl_noname.safetensors"]
    r = shelf_env.owner.patch(
        f"{API}/models", json={"ids": [bob, noname], "display_name": "Run"}
    )
    assert r.status_code == 400, r.text
    assert _model_row(shelf_env, bob)["display_name"] == "Bob"

    r = shelf_env.owner.patch(
        f"{API}/models", json={"ids": [alice, dana], "display_name": "Run"}
    )
    assert r.status_code == 200, r.text
    assert sorted(r.json()["updated"]) == sorted([alice, dana])
    assert _model_row(shelf_env, alice)["display_name"] == "Run"
    assert _model_row(shelf_env, dana)["display_name"] == "Run"
    assert _model_row(shelf_env, bob)["display_name"] == "Bob"

    # A filter can hide members, so the shelf sends only the ones it shows.
    # The name still goes to the whole run: here Dana is not sent at all (the
    # other id names nothing) and is renamed with Alice.
    ghost = max(shelf_env.model_ids.values()) + 1000
    r = shelf_env.owner.patch(
        f"{API}/models", json={"ids": [alice, ghost], "display_name": "Whole"}
    )
    assert r.status_code == 200, r.text
    assert sorted(r.json()["updated"]) == sorted([alice, dana])
    assert _model_row(shelf_env, dana)["display_name"] == "Whole"


def test_an_unhashed_checkpoint_cannot_be_called_an_adapter(shelf_env):
    """The hub's own CHECK would reject it. Left to SQLite that is a 500 naming
    a constraint, which says nothing about the file the owner picked."""
    unhashed = shelf_env.model_ids["huge_unhashed.safetensors"]
    r = shelf_env.owner.patch(
        f"{API}/models", json={"ids": [unhashed], "file_kind": "adapter"}
    )
    assert r.status_code == 400, r.text
    assert "huge_unhashed.safetensors" in r.text
    assert "hashed" in r.text
    assert _model_row(shelf_env, unhashed)["file_kind"] == "checkpoint"


def test_clearing_the_algorithm_of_an_adapter_is_refused(shelf_env):
    """Named no `file_kind` at all, so it never looked like the CHECK guard's
    business - and the row is already an adapter, so `kind = NULL` violates
    `CHECK (file_kind <> 'adapter' OR kind IS NOT NULL)`. Reported by the CSO
    review of #869; it was a 500 before the guard read the post-write state."""
    alice = shelf_env.model_ids["alice.safetensors"]
    r = shelf_env.owner.patch(f"{API}/models", json={"ids": [alice], "kind": None})
    assert r.status_code == 400, r.text
    assert "alice.safetensors" in r.text
    assert "algorithm" in r.text
    assert _model_row(shelf_env, alice)["kind"] == "lora"


def test_clearing_the_algorithm_while_naming_adapter_is_refused(shelf_env):
    """The sibling of the case above: this one DID reach the guard and passed,
    because the guard read the STORED kind rather than the one about to be
    written."""
    alice = shelf_env.model_ids["alice.safetensors"]
    r = shelf_env.owner.patch(
        f"{API}/models",
        json={"ids": [alice], "kind": None, "file_kind": "adapter"},
    )
    assert r.status_code == 400, r.text
    assert "algorithm" in r.text
    row = _model_row(shelf_env, alice)
    assert (row["file_kind"], row["kind"]) == ("adapter", "lora")


def test_clearing_the_algorithm_of_a_checkpoint_is_allowed(shelf_env):
    """The positive control for the two refusals above: the constraint only
    binds adapters, so over-blocking here would be its own regression."""
    base = shelf_env.model_ids["base_xl.safetensors"]
    r = shelf_env.owner.patch(f"{API}/models", json={"ids": [base], "kind": None})
    assert r.status_code == 200, r.text
    assert _model_row(shelf_env, base)["kind"] is None


def test_forget_reads_its_gate_inside_the_write_transaction(shelf_env):
    """The gate and the DELETE must be one critical section.

    `hub.fetchall` takes and releases the hub lock per call, so a gate read
    through it leaves a window in which a background scan can flip a row from
    `missing` back to `present` before the DELETE lands - and the model is
    forgotten anyway. Counting the reads that go OUTSIDE the transaction is the
    assertion, because the race itself cannot be scheduled reliably. Reported by
    the CSO review of #869.

    **Counted per THREAD, and that is what makes the count mean anything.**
    `hub.fetchall` is patched on the shared, module-scoped server, so every
    caller in the process goes through it - including the background finders,
    and `MissingCheckpointHashFinder` queries `model` on the hub in both
    `progress()` and `find_task()`. A sweep landing inside the request window
    put its SQL in this list and failed the test with a diagnostic pointing at
    the forget, which had done nothing wrong. Measured: red once in four runs of
    a loaded four-file combination.

    The allowlist is the same one the N+1 guard above uses, and for the same
    reason: Starlette serves a sync handler on its own threadpool, whose threads
    are named "AnyIO worker thread", and nothing else in this process is. A
    denylist of background worker names was tried twice there and lost twice.

    Pinning to the TEST's thread id instead does not work and is worth recording
    - it was tried here first. The handler is `def`, so FastAPI runs it in that
    threadpool rather than on the caller, which means an ident match excludes
    every read the request makes and turns this into a green assertion about
    nothing. It was caught by moving the builtin gate out of the transaction and
    watching the test stay green.

    **This assertion is satisfied by an empty list, and that is intended**: a
    correct `forget_models` makes NO `hub.fetchall` call at all, because every
    read it needs happens on the transaction's own connection. So there is no
    in-test way to prove the allowlist still matches - an added "we saw at least
    one" check fails on correct code. Liveness is proved by the N+1 guard above,
    which uses the same prefix and asserts an exact count, so a renamed
    threadpool goes red there rather than silently emptying this."""
    alice = shelf_env.model_ids["alice.safetensors"]
    _set_states(shelf_env, alice, "missing")

    hub = shelf_env.server.hub
    original = hub.fetchall
    outside: list[str] = []
    request_thread_prefix = "AnyIO worker thread"

    def counting(sql, params=()):
        if "model" in sql and threading.current_thread().name.startswith(
            request_thread_prefix
        ):
            outside.append(sql)
        return original(sql, params)

    hub.fetchall = counting
    try:
        r = shelf_env.owner.post(f"{API}/models/forget", json={"ids": [alice]})
    finally:
        hub.fetchall = original

    assert r.status_code == 200, r.text
    assert r.json()["forgotten"] == [alice]
    assert outside == [], (
        f"the forget read its gate outside the write transaction: {outside}"
    )


def test_an_unknown_is_corrected_to_an_adapter_when_it_can_be(shelf_env):
    """The positive direction, and the reason `unknown` is a stored value rather
    than a guess: it is one UPDATE away from correct, and the correction is
    never re-derived away by a later scan."""
    unknown = shelf_env.model_ids["mystery.safetensors"]
    r = shelf_env.owner.patch(
        f"{API}/models",
        json={"ids": [unknown], "file_kind": "adapter", "kind": "lora"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["fields"] == ["kind", "file_kind"]
    row = _model_row(shelf_env, unknown)
    assert (row["file_kind"], row["kind"]) == ("adapter", "lora")

    # ...and it now appears in the adapters list, which is the point of it.
    listed = shelf_env.owner.get(f"{API}/adapters").json()["adapters"]
    assert unknown in {row["id"] for row in listed}


def test_an_edit_naming_no_field_is_refused(shelf_env):
    r = shelf_env.owner.patch(
        f"{API}/models", json={"ids": [shelf_env.model_ids["alice.safetensors"]]}
    )
    assert r.status_code == 400
    assert "at least one" in r.text


def test_file_kind_cannot_be_cleared_only_corrected(shelf_env):
    """Every file is something, and `unknown` is how the shelf says so. A null
    would leave a row that neither list block matches."""
    alice = shelf_env.model_ids["alice.safetensors"]
    r = shelf_env.owner.patch(f"{API}/models", json={"ids": [alice], "file_kind": None})
    assert r.status_code == 400
    assert "unknown" in r.text
    assert _model_row(shelf_env, alice)["file_kind"] == "adapter"


# ---------------------------------------------------------------------------
# The kind a model's workflows load it as (#1962). Hand-written recipes again:
# what is under test is which loads count as agreeing, not how a graph files.
# ---------------------------------------------------------------------------


def _seed_loader(server, structural_hash: str, widget: str, name: str, cls: str):
    """One recipe whose only loader, of class *cls*, names *name* by *widget*.

    Its own core hash, so two recipes are two workflows.
    """
    _seed_recipe(server, structural_hash, [(widget, name)])
    with server.hub.transaction() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO workflow_topology_core "
            "(topology_hash, core_hash, core_version, slots) VALUES (?, ?, 'v1', ?)",
            (
                f"topo-{structural_hash}",
                f"core-{structural_hash}",
                json.dumps(
                    [
                        {
                            "label": "l1",
                            "class_type": cls,
                            "widget": widget,
                            "is_lora": False,
                        }
                    ]
                ),
            ),
        )


def _unclassified(shelf_env) -> dict[int, dict]:
    r = shelf_env.owner.get(f"{API}/adapters", params={"file_kind": "unknown"})
    assert r.status_code == 200, r.text
    return {row["id"]: row for row in r.json()["adapters"]}


@pytest.fixture
def gguf_encoder(shelf_env):
    """An Unclassified GGUF, named in mixed case as a download names it."""
    model_id = _add_model(shelf_env, "unknown", "T5-XXL-Q8_0.gguf", None)
    yield model_id
    _wipe_recipes(shelf_env.server)


def test_a_model_every_workflow_loads_as_a_text_encoder_is_offered_it(
    shelf_env, gguf_encoder
):
    server = shelf_env.server
    _seed_loader(server, "r-te-1", "clip_name", "t5-xxl-q8_0.gguf", "CLIPLoaderGGUF")
    _seed_loader(server, "r-te-2", "clip_name1", "t5-xxl-q8_0.gguf", "DualCLIPLoader")

    row = _unclassified(shelf_env)[gguf_encoder]
    assert row["file_kind"] == "unknown", "an offer must never re-file the model"
    assert row["suggested_kind"] == "text_encoder"
    assert row["suggested_by"] == 2
    assert row["suggested_fields"] == ["clip_name", "clip_name1"]
    assert row["kind_decided"] is False


def test_workflows_that_disagree_offer_nothing(shelf_env, gguf_encoder):
    server = shelf_env.server
    _seed_loader(server, "r-te", "clip_name", "t5-xxl-q8_0.gguf", "CLIPLoader")
    _seed_loader(server, "r-vae", "vae_name", "t5-xxl-q8_0.gguf", "VAELoader")

    row = _unclassified(shelf_env)[gguf_encoder]
    assert row["suggested_kind"] is None
    assert row["suggested_by"] == 0


def test_a_load_in_any_other_slot_disagrees(shelf_env, gguf_encoder):
    """Every workflow that loads it, not every one that loads it as a kind."""
    server = shelf_env.server
    _seed_loader(server, "r-te", "clip_name", "t5-xxl-q8_0.gguf", "CLIPLoader")
    _seed_loader(server, "r-lora", "lora_name", "t5-xxl-q8_0.gguf", "LoraLoader")
    assert _unclassified(shelf_env)[gguf_encoder]["suggested_kind"] is None


def test_a_vision_loader_is_not_a_text_encoder_and_disagrees(shelf_env, gguf_encoder):
    """`clip_name` on a CLIP Vision loader names an image encoder."""
    server = shelf_env.server
    _seed_loader(
        server, "r-vision", "clip_name", "t5-xxl-q8_0.gguf", "CLIPVisionLoader"
    )
    assert _unclassified(shelf_env)[gguf_encoder]["suggested_kind"] is None

    _seed_loader(server, "r-te", "clip_name", "t5-xxl-q8_0.gguf", "CLIPLoader")
    assert _unclassified(shelf_env)[gguf_encoder]["suggested_kind"] is None


def test_a_name_two_shelf_models_share_is_evidence_for_neither(shelf_env, gguf_encoder):
    twin = _add_model(shelf_env, "unknown", "t5-xxl-q8_0.gguf", None)
    _seed_loader(
        shelf_env.server, "r-te", "clip_name", "t5-xxl-q8_0.gguf", "CLIPLoader"
    )
    rows = _unclassified(shelf_env)
    assert rows[gguf_encoder]["suggested_kind"] is None
    assert rows[twin]["suggested_kind"] is None


def test_a_model_the_shelf_already_files_is_offered_nothing(shelf_env):
    """Only a checkpoint or an Unclassified file is re-filed: a LoRA's header
    said what it is, and a workflow loading it oddly is the odd one."""
    alice = shelf_env.model_ids["alice.safetensors"]
    _seed_loader(
        shelf_env.server, "r-lora", "vae_name", "alice.safetensors", "VAELoader"
    )
    try:
        r = shelf_env.owner.get(f"{API}/adapters")
        row = {row["id"]: row for row in r.json()["adapters"]}[alice]
        assert row["suggested_kind"] is None
    finally:
        _wipe_recipes(shelf_env.server)


def test_deciding_the_kind_stops_the_offer_and_suggest_again_restores_it(
    shelf_env, gguf_encoder
):
    _seed_loader(
        shelf_env.server, "r-te", "clip_name", "t5-xxl-q8_0.gguf", "CLIPLoader"
    )

    def patch(**body):
        r = shelf_env.owner.patch(f"{API}/models", json={"ids": [gguf_encoder], **body})
        assert r.status_code == 200, r.text

    # Don't suggest: the mark only. The kind stays, and the suggestion is
    # still served so the shelf can offer it again.
    patch(suggest_kind=False)
    row = _unclassified(shelf_env)[gguf_encoder]
    assert row["kind_decided"] is True
    assert row["suggested_kind"] == "text_encoder"

    patch(suggest_kind=True)
    assert _unclassified(shelf_env)[gguf_encoder]["kind_decided"] is False

    # Picking a kind is deciding it, even the kind it already has.
    patch(file_kind="unknown")
    assert _unclassified(shelf_env)[gguf_encoder]["kind_decided"] is True


def test_a_loader_is_offered_its_models_suggestion_only_where_it_takes_that_kind(
    shelf_env, gguf_encoder
):
    """The Workflow tab's offer (#1962): the shelf's suggestion, on the loaders
    of its kind, until somebody decides."""
    server = shelf_env.server
    _seed_loader(server, "r-te", "clip_name", "t5-xxl-q8_0.gguf", "CLIPLoader")
    loaders = [
        ("core:a/clip_name", "text_encoder", "T5-XXL-Q8_0.gguf"),
        ("core:b/vae_name", "vae", "t5-xxl-q8_0.gguf"),
    ]
    offers = loader_offers(server.hub, loaders)
    assert list(offers) == ["core:a/clip_name"]
    model_id, suggestion = offers["core:a/clip_name"]
    assert model_id == gguf_encoder
    assert (suggestion.file_kind, suggestion.kind) == ("unknown", "text_encoder")

    r = shelf_env.owner.patch(
        f"{API}/models", json={"ids": [gguf_encoder], "suggest_kind": False}
    )
    assert r.status_code == 200, r.text
    assert loader_offers(server.hub, loaders) == {}


def test_a_name_match_is_refiled_only_where_no_workflow_says_otherwise(
    shelf_env, gguf_encoder
):
    """The weaker evidence (#1962 after #1966) gives way to any recorded load
    of the file under its own name, and to the owner's say."""
    hub = shelf_env.server.hub
    assert may_refile_by_name(hub, gguf_encoder, "text_encoder")
    _seed_loader(shelf_env.server, "r-vae", "vae_name", "t5-xxl-q8_0.gguf", "VAELoader")
    assert not may_refile_by_name(hub, gguf_encoder, "text_encoder")
    assert may_refile_by_name(hub, gguf_encoder, "vae")
    r = shelf_env.owner.patch(
        f"{API}/models", json={"ids": [gguf_encoder], "suggest_kind": False}
    )
    assert r.status_code == 200, r.text
    assert not may_refile_by_name(hub, gguf_encoder, "vae")
    alice = shelf_env.model_ids["alice.safetensors"]
    assert not may_refile_by_name(hub, alice, "vae"), "a LoRA is not re-filed"


def test_suggest_kind_cannot_be_null(shelf_env, gguf_encoder):
    r = shelf_env.owner.patch(
        f"{API}/models", json={"ids": [gguf_encoder], "suggest_kind": None}
    )
    assert r.status_code == 400
    assert _model_row(shelf_env, gguf_encoder)["file_kind_decided"] == 0


def test_forget_takes_a_model_whose_every_copy_is_missing(shelf_env):
    """The verb's whole purpose. It destroys curation, which is why it is one of
    the two confirmations."""
    alice = shelf_env.model_ids["alice.safetensors"]
    _set_states(shelf_env, alice, "missing")

    r = shelf_env.owner.post(f"{API}/models/forget", json={"ids": [alice]})
    assert r.status_code == 200, r.text
    assert r.json() == {"forgotten": [alice], "refused": []}

    assert (
        shelf_env.server.hub.fetchone("SELECT id FROM model WHERE id = ?", (alice,))
        is None
    )
    assert (
        shelf_env.server.hub.fetchone(
            "SELECT model_id FROM model_file WHERE model_id = ?", (alice,)
        )
        is None
    ), "the location rows outlived the model they point at"


def test_forget_refuses_a_model_that_is_still_there(shelf_env):
    """`present` means the file is on the disk. Forgetting it would destroy the
    curation and the next scan would rebuild the row blank from the file."""
    alice = shelf_env.model_ids["alice.safetensors"]
    r = shelf_env.owner.post(f"{API}/models/forget", json={"ids": [alice]})
    assert r.status_code == 200, r.text
    assert r.json() == {
        "forgotten": [],
        "refused": [{"id": alice, "reason": "still_has_a_copy"}],
    }
    assert _model_row(shelf_env, alice)["display_name"] == "Alice"


def test_forget_refuses_a_model_we_could_not_look_for(shelf_env):
    """The one that matters. `unreachable` is "we could not look" - an unplugged
    NAS - and treating it as a deletion would wipe the curation for a whole
    drive on one call."""
    alice = shelf_env.model_ids["alice.safetensors"]
    _set_states(shelf_env, alice, "unreachable")

    r = shelf_env.owner.post(f"{API}/models/forget", json={"ids": [alice]})
    assert r.status_code == 200, r.text
    assert r.json()["forgotten"] == []
    assert r.json()["refused"] == [{"id": alice, "reason": "still_has_a_copy"}]
    assert _model_row(shelf_env, alice)["display_name"] == "Alice"


def test_a_mixed_selection_forgets_what_it_can_and_reports_the_rest(shelf_env):
    """Reported, not raised: the selection was made against a list that may be
    seconds old, and failing the whole call because one file came back is the
    wrong answer to good news."""
    gone = shelf_env.model_ids["alice.safetensors"]
    here = shelf_env.model_ids["bob.safetensors"]
    _set_states(shelf_env, gone, "missing")

    r = shelf_env.owner.post(
        f"{API}/models/forget", json={"ids": [gone, here, 999_999]}
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["forgotten"] == [gone]
    assert body["refused"] == [
        {"id": here, "reason": "still_has_a_copy"},
        {"id": 999_999, "reason": "no_such_model"},
    ]
    assert _model_row(shelf_env, here)["display_name"] == "Bob"


def test_forget_leaves_a_models_copies_in_other_folders_alone(shelf_env):
    """A model with a copy in two folders, one of them gone, is not forgettable:
    the file is still on the disk under the other folder."""
    alice = shelf_env.model_ids["alice.safetensors"]
    with shelf_env.server.hub.transaction() as conn:
        conn.execute(
            "INSERT INTO model_folder (id, path, kind, movable, created_at) "
            "VALUES (2, '/models/spare', 'user', 'per_item', '2026-08-09T00:00:00Z')"
        )
        conn.execute(
            "UPDATE model_file SET state = 'missing' WHERE model_id = ?", (alice,)
        )
        conn.execute(
            "INSERT INTO model_file (model_id, model_folder_id, relpath, state, "
            "seen_at, file_mtime) VALUES (?, 2, 'alice.safetensors', 'present', "
            "'2026-08-09T00:00:00Z', 11)",
            (alice,),
        )

    r = shelf_env.owner.post(f"{API}/models/forget", json={"ids": [alice]})
    assert r.status_code == 200, r.text
    assert r.json()["refused"] == [{"id": alice, "reason": "still_has_a_copy"}]


def test_the_verb_routes_are_owner_only_in_both_directions(shelf_env):
    alice = shelf_env.model_ids["alice.safetensors"]
    calls = (
        ("PATCH", f"{API}/models", {"json": {"ids": [alice], "base_model": "SDXL"}}),
        ("POST", f"{API}/models/forget", {"json": {"ids": [alice]}}),
        # Alice has a base model, so the owner's call asks Civitai nothing.
        ("POST", f"{API}/models/base-model-lookup", {"json": {"ids": [alice]}}),
    )

    token = mint_read_token(shelf_env.owner, "verb probe")
    client = bearer_client(shelf_env.server, token)
    assert client.get(f"{API}/pictures").status_code == 200, (
        "the READ token is dead; the refusals below would prove nothing"
    )

    for method, path, kwargs in calls:
        assert_real_route(shelf_env.server.api, method, path)
        assert client.request(method, path, **kwargs).status_code == 403, (
            f"{method} {path} served a scoped READ token"
        )
        # Positive control: the owner is not blocked on the same call.
        assert shelf_env.owner.request(method, path, **kwargs).status_code == 200


# ===========================================================================
# GET /model-folders/devices - the drive bands' capacity meter (F2)
# ===========================================================================


def _devices(shelf_env) -> list[dict]:
    r = shelf_env.owner.get(f"{API}/model-folders/devices")
    assert r.status_code == 200, r.text
    return r.json()["devices"]


def test_two_folders_on_one_drive_share_one_band(shelf_env, tmp_path):
    """The band is a drive, not a path. Both folders here are under `tmp_path`
    and therefore one filesystem, so a path-keyed implementation would draw two
    meters for one drive and let the same free space be read twice."""
    first, first_path = _register_folder_with_adapters(shelf_env, tmp_path, "driveA", 2)
    second, second_path = _register_folder_with_adapters(
        shelf_env, tmp_path, "driveB", 1
    )
    assert os.stat(first_path).st_dev == os.stat(second_path).st_dev, (
        "the two folders are not on one filesystem here, so this machine "
        "cannot prove the grouping"
    )

    bands = [d for d in _devices(shelf_env) if first in d["folder_ids"]]
    assert len(bands) == 1, f"the drive was reported {len(bands)} times: {bands}"
    band = bands[0]
    assert second in band["folder_ids"], (
        "two folders on one filesystem were split across bands"
    )
    assert band["folder_ids"] == sorted(band["folder_ids"]), "folder ids are unordered"
    assert band["total_bytes"] > 0 and band["free_bytes"] > 0
    assert band["free_bytes"] <= band["total_bytes"]
    assert band["mount_point"], "the band has no label to draw"


def test_the_meter_counts_present_bytes_and_ignores_missing_ones(shelf_env, tmp_path):
    """`shelf_bytes` answers "how much of this drive is the shelf". A `missing`
    row names bytes that are not on the drive any more, so counting it would
    report space the drive itself does not agree is in use."""
    folder_id, folder_path = _register_folder_with_adapters(
        shelf_env, tmp_path, "metered", 3
    )
    assert _await_scan(shelf_env, folder_id)["scan_status"] == "completed"

    band = next(d for d in _devices(shelf_env) if folder_id in d["folder_ids"])
    on_disk = sum(
        os.path.getsize(os.path.join(folder_path, name))
        for name in os.listdir(folder_path)
    )
    assert band["shelf_bytes"] >= on_disk, (
        f"the meter reported {band['shelf_bytes']} bytes for {on_disk} on disk"
    )

    with shelf_env.server.hub.transaction() as conn:
        conn.execute(
            "UPDATE model_file SET state = 'missing' WHERE model_folder_id = ?",
            (folder_id,),
        )
    after = next(d for d in _devices(shelf_env) if folder_id in d["folder_ids"])
    assert after["shelf_bytes"] == 0, (
        f"vanished files still counted toward the meter: {after['shelf_bytes']}"
    )


def test_an_unmeasurable_folder_still_gets_a_band(shelf_env, tmp_path):
    """An offline drive is the normal case this has to survive: the folder must
    keep somewhere to sit, and its capacity must read as unknown rather than as
    zero, which would draw a full meter."""
    folder_id, folder_path = _register_folder_with_adapters(
        shelf_env, tmp_path, "goingaway", 1
    )
    for name in os.listdir(folder_path):
        os.unlink(os.path.join(folder_path, name))
    os.rmdir(folder_path)

    band = next(d for d in _devices(shelf_env) if folder_id in d["folder_ids"])
    assert band["device_id"] is None
    assert band["total_bytes"] is None and band["free_bytes"] is None, (
        "an unmeasurable drive reported a capacity"
    )
    assert band["folder_ids"] == [folder_id], (
        "two folders we cannot stat were merged into one band, which claims a "
        "sameness nothing measured"
    )
    assert band["mount_point"] == folder_path


def test_devices_is_owner_only_in_both_directions(shelf_env):
    path = f"{API}/model-folders/devices"
    assert shelf_env.owner.get(path).status_code == 200

    token = mint_read_token(shelf_env.owner, "device list probe")
    client = bearer_client(shelf_env.server, token)
    assert client.get(f"{API}/pictures").status_code == 200, (
        "the READ token is dead; the refusal below would prove nothing"
    )
    assert_real_route(shelf_env.server.api, "GET", path)
    assert client.get(path).status_code == 403


def test_devices_is_not_restricted_to_a_local_caller(shelf_env):
    """The meter is `owner_only`, not the §16.3 locality tier: a remote owner
    already reads every registered path from `GET /model-folders`, so blocking
    this one would cost the drive bands and withhold nothing."""
    r = shelf_env.owner.get(f"{API}/model-folders/devices", headers=_xff("8.8.8.8"))
    assert r.status_code == 200, r.text


_LINUX_ONLY = pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason=(
        "the label lookup is per-platform: /dev/disk/by-label and /proc/mounts "
        "are Linux's answer, and the Windows and macOS branches read a volume "
        "API and a mount name that no fixture here can stand in for"
    ),
)


@_LINUX_ONLY
def test_a_band_is_named_by_its_volume_label_when_it_has_one(
    shelf_env, tmp_path, monkeypatch
):
    """A Linux mount point runs to `/media/<user>/A1B2C3D4E5F60789`, which
    crowds a band header out. The volume's own name is what the owner recognises;
    the mount point stays on the response for the tooltip."""
    from pixlstash.utils import system_utils

    folder_id, folder_path = _register_folder_with_adapters(
        shelf_env, tmp_path, "labelled", 1
    )
    mount_point = system_utils.mount_point_of(folder_path)

    by_label = tmp_path / "by-label"
    by_label.mkdir()
    device = tmp_path / "fake-device"
    device.write_text("")
    # udev escapes a space as \x20, so a label with one proves the decoding too.
    os.symlink(device, by_label / "Model\\x20Drive")
    mounts = tmp_path / "mounts"
    mounts.write_text(
        f"{device} {mount_point.replace(' ', chr(92) + '040')} ext4 rw 0 0\n"
    )

    monkeypatch.setattr(system_utils, "_BY_LABEL_DIR", str(by_label))
    monkeypatch.setattr(system_utils, "_MOUNTS_FILE", str(mounts))

    band = next(d for d in _devices(shelf_env) if folder_id in d["folder_ids"])
    assert band["label"] == "Model Drive"
    assert band["mount_point"] == mount_point, (
        "the precise string must survive for the tooltip"
    )


def test_a_mount_point_holding_a_backslash_still_matches_its_device():
    """`/proc/mounts` escapes a literal backslash as `\\134`, which a pattern
    written for `\\040` and `\\011` does not cover. Left undecoded the mount
    point never matches its device and the drive silently loses its label.
    Reported by the review of #868."""
    from pixlstash.utils.system_utils import _unescape_mount_field

    assert _unescape_mount_field(r"/mnt/My\040Disk") == "/mnt/My Disk"
    assert _unescape_mount_field(r"/mnt/back\134slash") == "/mnt/back\\slash"
    assert _unescape_mount_field(r"/mnt/tab\011here") == "/mnt/tab\there"
    # A path with nothing to decode comes back untouched.
    assert _unescape_mount_field("/mnt/models") == "/mnt/models"


@_LINUX_ONLY
@pytest.mark.parametrize(
    ("device", "fstype", "expected"),
    [
        # The connection IS the fact, whatever is spinning at the far end.
        ("/dev/nowhere", "nfs4", "network"),
        ("nas:/models", "cifs", "network"),
        ("me@host:/models", "fuse.sshfs", "network"),
        ("tmpfs", "tmpfs", "ramdisk"),
        ("/dev/fake-disk", "ext4", "local"),
        # A fuse filesystem we do not recognise, backed by nothing in /dev:
        # `local` would be a guess about somebody's cloud mount, so it is null.
        ("portal", "fuse.portal", None),
    ],
)
def test_a_band_reads_its_kind_off_the_mount_table(
    tmp_path, monkeypatch, device, fstype, expected
):
    """The four kinds come from the filesystem type and the block device, both
    already in `/proc/mounts`. Nothing here infers a MEDIUM: an unrecognised
    filesystem reports null rather than claiming to be a local disk."""
    from pixlstash.utils import system_utils

    mounts = tmp_path / "mounts"
    mounts.write_text(f"{device} /mnt/models {fstype} rw 0 0\n")
    monkeypatch.setattr(system_utils, "_MOUNTS_FILE", str(mounts))
    monkeypatch.setattr(system_utils, "_SYS_BLOCK_CLASS", str(tmp_path / "no-sysfs"))

    assert system_utils._linux_device_kind("/mnt/models") == expected


@_LINUX_ONLY
def test_a_stick_is_removable_and_the_disk_beside_it_is_not(tmp_path, monkeypatch):
    """`removable` is one byte udev maintains on the DISK, so a partition finds
    it one directory up. A false here is deliberately weak - an SSD in a USB
    enclosure reports 0 and is called a local disk, which claims nothing about
    speed rather than claiming the wrong thing."""
    from pixlstash.utils import system_utils

    sysfs = tmp_path / "block"
    (sysfs / "sdb").mkdir(parents=True)
    (sysfs / "sdb" / "removable").write_text("1\n")
    # The partition's directory is a child of the disk's, which is what makes
    # `..` the right place to look.
    (sysfs / "sdb" / "sdb1").mkdir()
    os.symlink(sysfs / "sdb" / "sdb1", sysfs / "sdb1")
    (sysfs / "sda").mkdir()
    (sysfs / "sda" / "removable").write_text("0\n")

    mounts = tmp_path / "mounts"
    mounts.write_text(
        "/dev/sdb1 /mnt/stick ext4 rw 0 0\n/dev/sda /mnt/disk ext4 rw 0 0\n"
    )
    monkeypatch.setattr(system_utils, "_MOUNTS_FILE", str(mounts))
    monkeypatch.setattr(system_utils, "_SYS_BLOCK_CLASS", str(sysfs))

    assert system_utils._linux_device_kind("/mnt/stick") == "removable"
    assert system_utils._linux_device_kind("/mnt/disk") == "local"


@_LINUX_ONLY
def test_the_band_carries_its_kind_to_the_api(shelf_env, tmp_path, monkeypatch):
    """The field has to reach the response, and a drive we cannot classify has
    to arrive as null rather than as a string the band would print."""
    from pixlstash.utils import system_utils

    folder_id, folder_path = _register_folder_with_adapters(
        shelf_env, tmp_path, "kinded", 1
    )
    mount_point = system_utils.mount_point_of(folder_path)
    mounts = tmp_path / "kind-mounts"
    mounts.write_text(f"nas:/models {mount_point} nfs4 rw 0 0\n")
    monkeypatch.setattr(system_utils, "_MOUNTS_FILE", str(mounts))

    band = next(d for d in _devices(shelf_env) if folder_id in d["folder_ids"])
    assert band["kind"] == "network"

    monkeypatch.setattr(system_utils, "_MOUNTS_FILE", str(tmp_path / "gone"))
    band = next(d for d in _devices(shelf_env) if folder_id in d["folder_ids"])
    assert band["kind"] is None, "an unreadable mount table says nothing, not 'local'"


@_LINUX_ONLY
def test_a_drive_with_no_label_reports_null_rather_than_a_guess(
    shelf_env, tmp_path, monkeypatch
):
    """The band then falls back to the mount point, which is never wrong, only
    long. Inventing a name from the path would be neither."""
    from pixlstash.utils import system_utils

    folder_id, _ = _register_folder_with_adapters(shelf_env, tmp_path, "unlabelled", 1)
    empty = tmp_path / "no-labels"
    empty.mkdir()
    monkeypatch.setattr(system_utils, "_BY_LABEL_DIR", str(empty))

    band = next(d for d in _devices(shelf_env) if folder_id in d["folder_ids"])
    assert band["label"] is None
    assert band["mount_point"]


# ===========================================================================
# Built-in engines: listed for completeness, refused by every verb
# ===========================================================================


def _declare_engine(shelf_env, display_name="PixlStash anomaly tagger") -> int:
    """An `engine` row in a folder PixlStash owns. Returns its model id."""
    with shelf_env.server.hub.transaction() as conn:
        conn.execute(
            "INSERT INTO model_folder (id, path, kind, owner, movable, created_at) "
            "VALUES (9, '/engines', 'foreign', 'pixlstash', 'root_only', "
            "'2026-08-11T00:00:00Z')"
        )
        cursor = conn.execute(
            "INSERT INTO model (file_kind, kind, display_name, filename, "
            "provenance, file_size, created_at) VALUES ('engine', 'tagger', ?, "
            "'tagger.safetensors', 'builtin', 99, '2026-08-11T00:00:00Z')",
            (display_name,),
        )
        model_id = int(cursor.lastrowid)
        conn.execute(
            "INSERT INTO model_file (model_id, model_folder_id, relpath, state, "
            "seen_at) VALUES (?, 9, 'tagger.safetensors', 'present', "
            "'2026-08-11T00:00:00Z')",
            (model_id,),
        )
    return model_id


def test_an_engine_is_listed_only_when_asked_for(shelf_env):
    """It rides the adapters block as `unknown` does, under an explicit
    `file_kind`. The shelf's first question is which LoRA, not which tagger."""
    engine = _declare_engine(shelf_env)

    default = shelf_env.owner.get(f"{API}/adapters").json()["adapters"]
    assert engine not in {row["id"] for row in default}

    asked = shelf_env.owner.get(
        f"{API}/adapters", params={"file_kind": "engine"}
    ).json()["adapters"]
    listed = {row["id"]: row for row in asked}
    assert engine in listed
    assert listed[engine]["kind"] == "tagger", "the role is what the row shows"


def test_an_engine_is_never_served_as_a_checkpoint(shelf_env):
    """The same rule `unknown` has: a file we downloaded for ourselves is not a
    base model, and must not read as one."""
    engine = _declare_engine(shelf_env)
    served = shelf_env.owner.get(f"{API}/checkpoints").json()["checkpoints"]
    assert engine not in {row["id"] for row in served}


def test_every_editing_verb_refuses_an_engine(shelf_env):
    """409, not 403: the caller is authorized and the request is well formed.
    What refuses it is what the target IS."""
    engine = _declare_engine(shelf_env)
    for change in (
        {"display_name": "Mine now"},
        {"base_model": "SDXL 1.0"},
        {"file_kind": "adapter", "kind": "lora"},
    ):
        r = shelf_env.owner.patch(f"{API}/models", json={"ids": [engine], **change})
        assert r.status_code == 409, f"{change} was allowed: {r.text}"
        assert "PixlStash downloaded" in r.text

    row = _model_row(shelf_env, engine)
    assert (row["display_name"], row["file_kind"]) == (
        "PixlStash anomaly tagger",
        "engine",
    )


def _capabilities(shelf_env, model_id: int) -> list:
    return [
        row["capability"]
        for row in shelf_env.server.hub.fetchall(
            "SELECT capability FROM model_capability WHERE model_id = ? ORDER BY rowid",
            (model_id,),
        )
    ]


def test_the_features_a_model_serves_are_the_owners_to_set(shelf_env):
    """The Kind column has always shown `Captioning` and `Faces` on rows
    PixlStash classified, and the editor offered nothing but file kinds - a
    value on screen the owner could not correct. The set is REPLACED, not
    merged: it is two entries long, and a merge would leave no way to take one
    off."""
    model_id = shelf_env.model_ids["alice.safetensors"]

    r = shelf_env.owner.patch(
        f"{API}/models",
        json={"ids": [model_id], "capabilities": ["captioner", "detector"]},
    )
    assert r.status_code == 200, r.text
    assert r.json()["fields"] == ["capabilities"]
    assert _capabilities(shelf_env, model_id) == ["captioner", "detector"]

    # Ordered as sent, so `Captioning` stays the primary word the row reads by.
    shelf_env.owner.patch(
        f"{API}/models", json={"ids": [model_id], "capabilities": ["face"]}
    )
    assert _capabilities(shelf_env, model_id) == ["face"]

    # And empty clears it, which is how a row says it is not a tool.
    shelf_env.owner.patch(f"{API}/models", json={"ids": [model_id], "capabilities": []})
    assert _capabilities(shelf_env, model_id) == []


def test_a_feature_this_build_has_never_heard_of_is_refused(shelf_env):
    """`model_capability` carries no CHECK, so a typo stored silently would head
    a feature group nothing else in the app has ever heard of. `checkpoint` is
    refused with it: that is what the file IS, and the same dialog asks it as a
    file kind."""
    model_id = shelf_env.model_ids["alice.safetensors"]

    for bad in (["captionr"], ["checkpoint"], ["other"]):
        r = shelf_env.owner.patch(
            f"{API}/models", json={"ids": [model_id], "capabilities": bad}
        )
        assert r.status_code == 400, f"{bad} was allowed: {r.text}"
        assert "is not a feature" in r.text
    assert _capabilities(shelf_env, model_id) == []


def test_setting_the_file_kind_and_the_features_at_once_keeps_both(shelf_env):
    """Correcting a file kind clears the capabilities we guessed - but not when
    the same call states them, which is the owner answering both questions at
    once. One dialog sends both, so the order inside the transaction is the
    difference between the feature landing and vanishing."""
    model_id = shelf_env.model_ids["alice.safetensors"]

    r = shelf_env.owner.patch(
        f"{API}/models",
        json={
            "ids": [model_id],
            "file_kind": "unknown",
            "capabilities": ["captioner"],
        },
    )
    assert r.status_code == 200, r.text
    assert _capabilities(shelf_env, model_id) == ["captioner"]


def test_a_model_in_a_shared_cache_that_we_did_not_choose_is_the_owners_to_correct(
    shelf_env,
):
    """The refusal above is right about an engine and was wrong about everything
    else in the HuggingFace cache, which is shared with every other tool on the
    machine. Setting the Kind of a checkpoint the OWNER downloaded came back "1
    of these are engines PixlStash downloaded for itself", about a file
    PixlStash has never loaded. `builtin_caches` no longer calls those rows
    engines, so the guard no longer reaches them."""
    with shelf_env.server.hub.transaction() as conn:
        conn.execute(
            "INSERT INTO model_folder (id, path, kind, owner, movable, created_at) "
            "VALUES (9, '/hf', 'foreign', 'pixlstash', 'fixed', "
            "'2026-08-11T00:00:00Z')"
        )
        model_id = int(
            conn.execute(
                "INSERT INTO model (file_kind, display_name, filename, provenance, "
                "file_size, created_at) VALUES ('unknown', 'krea/Krea-2-Raw', "
                "'models--krea--Krea-2-Raw', 'builtin', 99, '2026-08-11T00:00:00Z')"
            ).lastrowid
        )
        conn.execute(
            "INSERT INTO model_file (model_id, model_folder_id, relpath, state, "
            "seen_at) VALUES (?, 9, 'models--krea--Krea-2-Raw', 'present', "
            "'2026-08-11T00:00:00Z')",
            (model_id,),
        )
        conn.execute(
            "INSERT INTO model_capability (model_id, capability) VALUES (?, 'other')",
            (model_id,),
        )

    r = shelf_env.owner.patch(
        f"{API}/models", json={"ids": [model_id], "file_kind": "checkpoint"}
    )
    assert r.status_code == 200, r.text
    assert _model_row(shelf_env, model_id)["file_kind"] == "checkpoint"
    # And the guess it overrules goes with it, or the shelf's Feature axis would
    # keep filing the row under `Other` while its Kind column read `Checkpoint`.
    assert (
        shelf_env.server.hub.fetchall(
            "SELECT capability FROM model_capability WHERE model_id = ?", (model_id,)
        )
        == []
    )


def test_forget_reports_an_engine_rather_than_deleting_it(shelf_env):
    """Reported like every other refusal rather than raised, and refused inside
    the same transaction as the state gate - forgetting one would delete a row
    that the next start-up declares straight back.

    `not_downloaded` is the state that says so: declared, and nothing has needed
    it yet."""
    engine = _declare_engine(shelf_env)
    _set_states(shelf_env, engine, "not_downloaded")

    r = shelf_env.owner.post(f"{API}/models/forget", json={"ids": [engine]})
    assert r.status_code == 200, r.text
    assert r.json() == {
        "forgotten": [],
        "refused": [{"id": engine, "reason": "is_a_builtin_engine"}],
    }
    assert _model_row(shelf_env, engine)["display_name"] == "PixlStash anomaly tagger"


def test_forget_reads_a_removed_copy_as_gone_rather_than_as_still_declared(
    shelf_env,
):
    """The engine gate's predicate is "something still declares it", spelled as
    "not missing" - and `removed` satisfies that while meaning the opposite
    (#1439).

    Left in, an engine every copy of which had been merged away would be refused
    forever as declared, with no verb able to clear the row. Closed here, by
    construction: it is unreachable today only because the merge refuses an engine
    outright, which is a gate in another file, and "dead by argument" is the class
    this repo keeps shipping.
    """
    engine = _declare_engine(shelf_env, display_name="Tongyi-MAI/Z-Image-Turbo")
    _set_states(shelf_env, engine, "removed")

    r = shelf_env.owner.post(f"{API}/models/forget", json={"ids": [engine]})
    assert r.status_code == 200, r.text
    assert r.json() == {"forgotten": [engine], "refused": []}


def test_forget_clears_an_engine_row_nothing_declares_any_more(shelf_env):
    """The other half of that gate, and the reason it cannot be `file_kind`
    alone. `declare_folder` writes `missing` onto a row exactly when its
    declaration stopped naming it - a repo dropped by `huggingface-cli
    delete-cache`, a deleted InsightFace pack - and nothing fetches those back.
    Refusing them left a row the shelf draws as a fault that no verb could
    clear."""
    engine = _declare_engine(shelf_env, display_name="Tongyi-MAI/Z-Image-Turbo")
    _set_states(shelf_env, engine, "missing")

    r = shelf_env.owner.post(f"{API}/models/forget", json={"ids": [engine]})
    assert r.status_code == 200, r.text
    assert r.json() == {"forgotten": [engine], "refused": []}
    assert (
        shelf_env.server.hub.fetchone("SELECT id FROM model WHERE id = ?", (engine,))
        is None
    )


def test_the_folder_pixlstash_owns_cannot_be_forgotten_or_scanned(shelf_env):
    """Scanning especially: the scanner yields only `.safetensors` and sweeps what
    it did not see to `missing`, so pointing it at a folder of ONNX and `.pth`
    engines would mark them all missing on every pass."""
    _declare_engine(shelf_env)

    forgotten = shelf_env.owner.delete(f"{API}/model-folders/9")
    assert forgotten.status_code == 409, forgotten.text
    assert "downloaded for itself" in forgotten.text

    assert 9 not in {row["id"] for row in scanned_folders(shelf_env.server.hub)}


# ===========================================================================
# base_model_folded - the fold applied on the way out
# ===========================================================================


def test_a_row_carries_the_canonical_label_beside_the_raw_one(shelf_env):
    """Both, never one. The raw string is what the file says and is what the
    shelf displays; the folded one is what a grouping or a facet should key on,
    so `sdxl_base_v1-0` and `SDXL` land in one bucket rather than two."""
    alice = shelf_env.model_ids["alice.safetensors"]
    with shelf_env.server.hub.transaction() as conn:
        conn.execute(
            "UPDATE model SET base_model = 'sdxl_base_v1-0' WHERE id = ?", (alice,)
        )

    row = next(
        r
        for r in shelf_env.owner.get(f"{API}/adapters").json()["adapters"]
        if r["id"] == alice
    )
    assert row["base_model"] == "sdxl_base_v1-0", "the raw spelling was rewritten"
    assert row["base_model_folded"] == "SDXL 1.0"


def test_two_spellings_of_one_base_fold_together(shelf_env):
    """The whole point: the shelf can group on this and get one row per base
    rather than one per spelling."""
    alice = shelf_env.model_ids["alice.safetensors"]
    bob = shelf_env.model_ids["bob.safetensors"]
    with shelf_env.server.hub.transaction() as conn:
        conn.execute("UPDATE model SET base_model = 'SDXL' WHERE id = ?", (alice,))
        conn.execute(
            "UPDATE model SET base_model = 'stable diffusion xl' WHERE id = ?", (bob,)
        )

    folded = {
        r["id"]: r["base_model_folded"]
        for r in shelf_env.owner.get(f"{API}/adapters").json()["adapters"]
    }
    assert folded[alice] == "SDXL 1.0"
    assert folded[bob] == folded[alice], "two spellings of one base did not meet"


def test_an_unrecognised_base_model_folds_to_null_and_is_still_served(shelf_env):
    """Not an error, and not a reason to drop or rewrite the row: an unknown
    string is stored verbatim, displayed verbatim, and simply has no canonical
    label yet."""
    alice = shelf_env.model_ids["alice.safetensors"]
    with shelf_env.server.hub.transaction() as conn:
        conn.execute(
            "UPDATE model SET base_model = 'my private base v3' WHERE id = ?",
            (alice,),
        )

    row = next(
        r
        for r in shelf_env.owner.get(f"{API}/adapters").json()["adapters"]
        if r["id"] == alice
    )
    assert row["base_model"] == "my private base v3"
    assert row["base_model_folded"] is None


def test_a_row_with_no_base_model_folds_to_null(shelf_env):
    """37% of real adapters record nothing. Null in, null out, no exception."""
    row = next(
        r
        for r in shelf_env.owner.get(f"{API}/adapters").json()["adapters"]
        if r["id"] == shelf_env.model_ids["sd_xl_noname.safetensors"]
    )
    assert row["base_model"] is None
    assert row["base_model_folded"] is None


def test_the_identified_base_model_is_served_filtered_and_sorted_on(shelf_env):
    """``base_model_canonical`` answers for a row whose file said nothing: it
    is served with its source, the filter finds the row under the label, the
    not-set filter no longer does, and a caller holding the trainer's raw
    spelling still gets its rows."""
    noname = shelf_env.model_ids["sd_xl_noname.safetensors"]
    alice = shelf_env.model_ids["alice.safetensors"]
    with shelf_env.server.hub.transaction() as conn:
        conn.execute(
            "UPDATE model SET base_model_canonical = 'SDXL 1.0', "
            "base_model_source = 'filename_fuzzy' WHERE id = ?",
            (noname,),
        )
        conn.execute(
            "UPDATE model SET base_model = 'sdxl_base_v1-0', "
            "base_model_canonical = 'SDXL 1.0', base_model_source = 'declared' "
            "WHERE id = ?",
            (alice,),
        )

    rows = shelf_env.owner.get(f"{API}/adapters").json()["adapters"]
    row = next(r for r in rows if r["id"] == noname)
    assert (row["base_model"], row["base_model_canonical"]) == (None, "SDXL 1.0")
    assert row["base_model_source"] == "filename_fuzzy"
    # A guess never becomes the family the swap UI states as compatibility;
    # a stated base model does.
    assert row["family"] is None, row["family"]
    alice_row = next(r for r in rows if r["id"] == alice)
    assert alice_row["family"] == "sdxl"
    # What narrowing reads does take the guess: the shelf already shows the
    # row as SDXL, and a LoRA whose base model came from its filename would
    # otherwise narrow nothing (the Create with LoRA picker).
    assert row["base_model_family"] == "sdxl", row["base_model_family"]
    assert alice_row["base_model_family"] == "sdxl"
    dana = next(r for r in rows if r["filename"] == "dana.safetensors")
    assert dana["base_model_family"] is None
    assert row["matched_name"] is None, "an adapter's name is never its base"

    r = shelf_env.owner.get(f"{API}/adapters", params={"base_model": "SDXL 1.0"})
    assert _names(r.json()["adapters"]) == {
        "sd_xl_noname.safetensors",
        "alice.safetensors",
    }
    r = shelf_env.owner.get(f"{API}/adapters", params={"base_model": "UNASSIGNED"})
    assert _names(r.json()["adapters"]) == {"dana.safetensors"}
    r = shelf_env.owner.get(f"{API}/adapters", params={"base_model": "sdxl_base_v1-0"})
    assert _names(r.json()["adapters"]) == {"alice.safetensors"}

    r = shelf_env.owner.get(
        f"{API}/adapters", params={"sort": "base_model", "direction": "asc"}
    )
    order = [row["filename"] for row in r.json()["adapters"]]
    # Sorted under the label, so the unset row goes last, not the guessed one.
    assert order[-1] == "dana.safetensors", order


def test_a_checkpoint_named_after_its_base_model_is_matched_by_name(shelf_env):
    """``flux1-dev.safetensors`` says FLUX.1 dev; a guess never names a row."""
    huge = shelf_env.model_ids["huge_unhashed.safetensors"]
    with shelf_env.server.hub.transaction() as conn:
        conn.execute(
            "UPDATE model SET filename = 'Flux1-Dev-FP8.safetensors', "
            "base_model_canonical = 'FLUX.1 dev', base_model_source = 'filename' "
            "WHERE id = ?",
            (huge,),
        )

    def matched():
        rows = shelf_env.owner.get(f"{API}/checkpoints").json()["checkpoints"]
        return next(r for r in rows if r["id"] == huge)["matched_name"]

    assert matched() == "FLUX.1 dev"
    # Civitai's answer for these bytes is not a guess either (#1517).
    with shelf_env.server.hub.transaction() as conn:
        conn.execute(
            "UPDATE model SET base_model_source = 'civitai' WHERE id = ?", (huge,)
        )
    assert matched() == "FLUX.1 dev"
    with shelf_env.server.hub.transaction() as conn:
        conn.execute(
            "UPDATE model SET base_model_source = 'filename_fuzzy' WHERE id = ?",
            (huge,),
        )
    assert matched() is None


def test_a_row_carries_the_tile_a_workflow_card_draws_it_with(shelf_env):
    """The server names the tile (#1951), so every client draws the same one:
    a known release by its short name and role, an adapter of it by its base's
    tile and its own tab, and a row of no known base model not at all."""
    huge = shelf_env.model_ids["huge_unhashed.safetensors"]
    alice = shelf_env.model_ids["alice.safetensors"]
    with shelf_env.server.hub.transaction() as conn:
        conn.execute(
            "UPDATE model SET filename = 'sd_xl_refiner_1.0.safetensors', "
            "base_model_canonical = 'SDXL 1.0', base_model_source = 'filename' "
            "WHERE id = ?",
            (huge,),
        )
        conn.execute(
            "UPDATE model SET base_model = 'Qwen-Image-Edit', "
            "display_name = 'Lightning 4steps V1.0' WHERE id = ?",
            (alice,),
        )

    checkpoint = next(
        r
        for r in shelf_env.owner.get(f"{API}/checkpoints").json()["checkpoints"]
        if r["id"] == huge
    )
    assert (checkpoint["mark"], checkpoint["mark_tab"]) == (["SDXL", "1.0"], "REFI")
    assert checkpoint["mark_colors"] == ["#9d39ff", "#e80000"]
    adapters = shelf_env.owner.get(f"{API}/adapters").json()["adapters"]
    adapter = next(r for r in adapters if r["id"] == alice)
    assert (adapter["mark"], adapter["mark_tab"]) == (["Qwen"], "\u26a14")
    assert (adapter["mark_icon"], adapter["mark_band"]) == ("qwen", True)
    dana = next(r for r in adapters if r["filename"] == "dana.safetensors")
    assert dana["mark"] is dana["mark_tab"] is dana["mark_colors"] is None


# ── Stack detection over HTTP (shelf plan F5) ───────────────────────────────


def test_every_stack_route_is_declared_owner_only():
    """Not the §16.3 locality tier its shelf neighbours are on: no route here
    takes, walks, writes or unlinks a host path."""
    for method, path in (
        ("GET", "/api/v1/model-stacks/proposals"),
        ("POST", "/api/v1/model-stacks"),
        ("DELETE", "/api/v1/model-stacks/{stack_id}"),
        ("PATCH", "/api/v1/model-stacks/{stack_id}/cover"),
        ("DELETE", "/api/v1/model-stacks/{stack_id}/members/{model_id}"),
    ):
        declared = ROUTE_POLICIES.get((method, path))
        assert declared is not None, f"({method}, {path}) has no ROUTE_POLICIES entry"
        assert declared.policy is AccessPolicy.OWNER_ONLY, (
            f"{method} {path} declares {declared.policy}, not OWNER_ONLY"
        )
        assert declared.justification, f"{method} {path} declares no reason"


def test_the_dry_run_proposes_without_writing(shelf_env):
    """The house rule over HTTP: reading the proposals changes nothing.

    Asserted against the shelf's own rows rather than a purpose-built fixture,
    so it also proves detection is safe to call on a real shelf.
    """
    before = shelf_env.owner.get(f"{API}/adapters").json()["adapters"]
    stacked_before = [a for a in before if a.get("stack_id") is not None]

    r = shelf_env.owner.get(f"{API}/model-stacks/proposals")
    assert r.status_code == 200, r.text
    assert isinstance(r.json()["proposals"], list)

    after = shelf_env.owner.get(f"{API}/adapters").json()["adapters"]
    stacked_after = [a for a in after if a.get("stack_id") is not None]
    assert len(stacked_after) == len(stacked_before)


def test_applying_a_stack_needs_at_least_two_models(shelf_env):
    bob = shelf_env.model_ids["bob.safetensors"]
    r = shelf_env.owner.post(f"{API}/model-stacks", json={"model_ids": [bob]})
    assert r.status_code == 400, r.text


def test_applying_refuses_more_than_one_run_is_worth(shelf_env):
    """A training run has tens of steps, not thousands."""
    r = shelf_env.owner.post(
        f"{API}/model-stacks", json={"model_ids": list(range(1, 500))}
    )
    assert r.status_code == 400, r.text


def test_the_ceiling_counts_unique_ids_not_repeats(shelf_env):
    """`apply_stack` de-dupes, so the guard has to as well.

    A client that repeated an id would otherwise be told it sent too many
    models while its actual selection was two. Reported by the review of #882.
    """
    bob = shelf_env.model_ids["bob.safetensors"]
    noname = shelf_env.model_ids["sd_xl_noname.safetensors"]
    r = shelf_env.owner.post(
        f"{API}/model-stacks",
        json={"model_ids": [bob, noname] * 400},
    )
    assert r.status_code != 400, r.text

    if r.status_code == 200:
        with shelf_env.server.hub.transaction() as conn:
            conn.execute(
                "UPDATE model SET stack_id = NULL, stack_position = NULL "
                "WHERE id IN (?, ?)",
                (bob, noname),
            )
            conn.execute(
                "DELETE FROM adapter_stack WHERE id = ?", (r.json()["stack_id"],)
            )


def test_applying_a_stack_collapses_the_rows_and_reports_the_count(shelf_env):
    # The two seeded adapters that are NOT already in a stack. `alice` and
    # `dana` carry a `stack_position`, so naming them here would be testing the
    # refusal below rather than the write.
    bob = shelf_env.model_ids["bob.safetensors"]
    noname = shelf_env.model_ids["sd_xl_noname.safetensors"]

    r = shelf_env.owner.post(
        f"{API}/model-stacks", json={"model_ids": [bob, noname], "name": "Duo"}
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["member_count"] == 2

    # A second attempt on the same rows is refused by state, not by shape: they
    # are in a stack now, so fewer than two survive the in-transaction re-read.
    again = shelf_env.owner.post(
        f"{API}/model-stacks", json={"model_ids": [bob, noname]}
    )
    assert again.status_code == 409, again.text

    # Put them back, so the module-scoped shelf is unchanged for other tests.
    with shelf_env.server.hub.transaction() as conn:
        conn.execute(
            "UPDATE model SET stack_id = NULL, stack_position = NULL "
            "WHERE id IN (?, ?)",
            (bob, noname),
        )
        conn.execute("DELETE FROM adapter_stack WHERE id = ?", (body["stack_id"],))


def test_fusing_two_stacks_over_http_leaves_one(shelf_env):
    """Stacking two stacks fuses them, and the emptied rows are removed.

    Restores the shelf afterwards, because the environment is module-scoped and
    the seeded stack is what several other tests read.
    """
    bob = shelf_env.model_ids["bob.safetensors"]
    noname = shelf_env.model_ids["sd_xl_noname.safetensors"]
    alice = shelf_env.model_ids["alice.safetensors"]
    seeded = shelf_env.server.hub.fetchone(
        "SELECT stack_id FROM model WHERE id = ?", (alice,)
    )["stack_id"]
    assert seeded is not None, "this test needs alice to be in the seeded stack"

    built = shelf_env.owner.post(
        f"{API}/model-stacks", json={"model_ids": [bob, noname], "name": "Duo"}
    ).json()

    # Two stacks named by ONE member each, and `fuse` on.
    r = shelf_env.owner.post(
        f"{API}/model-stacks",
        json={"model_ids": [bob, alice], "name": "Fused", "fuse": True},
    )
    assert r.status_code == 200, r.text
    fused = r.json()["stack_id"]

    # Every member of both came along, including the ones not named.
    members = {
        int(row["id"])
        for row in shelf_env.server.hub.fetchall(
            "SELECT id FROM model WHERE stack_id = ?", (fused,)
        )
    }
    assert {bob, noname, alice} <= members
    # And neither absorbed stack is left behind as an empty row.
    for gone in (built["stack_id"], seeded):
        assert (
            shelf_env.server.hub.fetchone(
                "SELECT id FROM adapter_stack WHERE id = ?", (gone,)
            )
            is None
        )

    # Restore: unstack the fused row, then rebuild the seeded stack exactly.
    assert shelf_env.owner.delete(f"{API}/model-stacks/{fused}").status_code == 200
    with shelf_env.server.hub.transaction() as conn:
        conn.execute(
            "INSERT INTO adapter_stack (id, name, created_at, updated_at) "
            "VALUES (?, 'Seeded', '2026-08-11T00:00:00Z', '2026-08-11T00:00:00Z')",
            (seeded,),
        )
        for position, model_id in enumerate(_seeded_stack_members(shelf_env)):
            conn.execute(
                "UPDATE model SET stack_id = ?, stack_position = ? WHERE id = ?",
                (seeded, position, model_id),
            )


def _seeded_stack_members(shelf_env):
    """The ids the shelf fixture puts in its one stack, cover first."""
    return [
        shelf_env.model_ids["alice.safetensors"],
        shelf_env.model_ids["dana.safetensors"],
    ]


def test_unstacking_an_unknown_stack_is_a_404(shelf_env):
    """A wrong address, not a shelf that moved - so 404 rather than the
    apply's 409, and nothing is written on the way to saying so."""
    r = shelf_env.owner.delete(f"{API}/model-stacks/999999")
    assert r.status_code == 404, r.text


def test_choosing_a_cover_over_http_reorders_the_run(shelf_env):
    """The owner overruling the filenames, end to end.

    The seeded stack covers with `alice` because that is where the fixture put
    position 0; this asks for `dana` instead and reads the order back off the
    listing the shelf actually draws from.
    """
    alice = shelf_env.model_ids["alice.safetensors"]
    dana = shelf_env.model_ids["dana.safetensors"]

    r = shelf_env.owner.patch(
        f"{API}/model-stacks/{STACK_ID}/cover", json={"model_id": dana}
    )
    assert r.status_code == 200, r.text
    assert r.json()["model_ids"] == [dana, alice]

    rows = {
        row["id"]: row
        for row in shelf_env.owner.get(f"{API}/adapters").json()["adapters"]
    }
    assert rows[dana]["stack_position"] == 0
    assert rows[alice]["stack_position"] == 1


def test_choosing_a_trained_runs_cover_moves_its_lora(shelf_env):
    """A cover picked on the shelf is "Use this step": the set the run trained
    for loads the new cover. A run of another library, whose set id names
    nothing in this vault, is any other stack's pick: everything the old cover
    carries moves."""
    server = shelf_env.server
    alice = shelf_env.model_ids["alice.safetensors"]
    dana = shelf_env.model_ids["dana.safetensors"]
    the_set = [{"entity_type": "set", "entity_id": shelf_env.set_id}]
    _attach(server, ADAPTER_WITH_BASE, "set", shelf_env.set_id)
    with server.hub.transaction() as conn:
        run_id = conn.execute(
            "INSERT INTO training_run (uuid, library_uuid, name, status, set_id, "
            "created_at) VALUES ('alice-run', ?, 'Alice run', 'completed', ?, "
            "'2026-08-01T00:00:00Z')",
            (server.vault.library_uuid, shelf_env.set_id),
        ).lastrowid
        conn.execute(
            "UPDATE model SET training_run_id = ? WHERE stack_id = ?",
            (run_id, STACK_ID),
        )

    def pick(model_id):
        r = shelf_env.owner.patch(
            f"{API}/model-stacks/{STACK_ID}/cover", json={"model_id": model_id}
        )
        assert r.status_code == 200, r.text
        rows = shelf_env.owner.get(f"{API}/adapters").json()["adapters"]
        return {row["id"]: row["attachments"] for row in rows}

    try:
        attached = pick(dana)
        assert (attached[dana], attached[alice]) == (the_set, [])

        # Attached by hand: a pick of this library's run would leave it on
        # dana, and any other pick moves it with the set.
        _attach(server, ADAPTER_NO_BASE_2, "character", shelf_env.character_id)
        with server.hub.transaction() as conn:
            conn.execute(
                "UPDATE training_run SET library_uuid = 'another-library' WHERE id = ?",
                (run_id,),
            )
        attached = pick(alice)
        assert attached[dana] == []
        assert sorted(attached[alice], key=lambda row: row["entity_type"]) == [
            {"entity_type": "character", "entity_id": shelf_env.character_id},
            *the_set,
        ]

        # A set deleted since the run leaves its id on the run: a 409 naming
        # it, as "Use this step" answers, and the cover stays.
        with server.hub.transaction() as conn:
            conn.execute(
                "UPDATE training_run SET library_uuid = ?, set_id = ? WHERE id = ?",
                (server.vault.library_uuid, shelf_env.set_id + 1000, run_id),
            )
        r = shelf_env.owner.patch(
            f"{API}/model-stacks/{STACK_ID}/cover", json={"model_id": dana}
        )
        assert r.status_code == 409, r.text
        rows = shelf_env.owner.get(f"{API}/adapters").json()["adapters"]
        assert {row["id"]: row["stack_position"] for row in rows}[alice] == 0
    finally:
        with server.hub.transaction() as conn:
            conn.execute(
                "UPDATE model SET training_run_id = NULL WHERE training_run_id = ?",
                (run_id,),
            )
            conn.execute("DELETE FROM training_run WHERE id = ?", (run_id,))


def test_a_cover_pick_leaves_the_row_of_another_deleted_set(shelf_env):
    """The model picked still carries a set deleted since. That row is no part
    of the move: the model takes the run's set beside it and is the cover."""
    server = shelf_env.server
    alice = shelf_env.model_ids["alice.safetensors"]
    dana = shelf_env.model_ids["dana.safetensors"]
    r = shelf_env.owner.post(f"{API}/picture_sets", json={"name": "Deleted since"})
    assert r.status_code in {200, 201}, r.text
    deleted = r.json()["picture_set"]["id"]
    _attach(server, ADAPTER_WITH_BASE, "set", shelf_env.set_id)
    _attach(server, ADAPTER_NO_BASE_2, "set", deleted)
    r = shelf_env.owner.delete(f"{API}/picture_sets/{deleted}")
    assert r.status_code == 200, r.text
    with server.hub.transaction() as conn:
        run_id = conn.execute(
            "INSERT INTO training_run (uuid, library_uuid, name, status, set_id, "
            "created_at) VALUES ('beside-run', ?, 'Beside run', 'completed', ?, "
            "'2026-08-01T00:00:00Z')",
            (server.vault.library_uuid, shelf_env.set_id),
        ).lastrowid
        conn.execute(
            "UPDATE model SET training_run_id = ? WHERE stack_id = ?",
            (run_id, STACK_ID),
        )
    try:
        r = shelf_env.owner.patch(
            f"{API}/model-stacks/{STACK_ID}/cover", json={"model_id": dana}
        )

        assert r.status_code == 200, r.text
        rows = {
            row["id"]: row
            for row in shelf_env.owner.get(f"{API}/adapters").json()["adapters"]
        }
        assert rows[alice]["attachments"] == []
        assert {a["entity_id"] for a in rows[dana]["attachments"]} == {
            shelf_env.set_id,
            deleted,
        }
        assert rows[dana]["stack_position"] == 0
    finally:
        with server.hub.transaction() as conn:
            conn.execute(
                "UPDATE model SET training_run_id = NULL WHERE training_run_id = ?",
                (run_id,),
            )
            conn.execute("DELETE FROM training_run WHERE id = ?", (run_id,))


def test_a_cover_pick_whose_model_leaves_the_stack_meanwhile_moves_nothing(
    shelf_env, monkeypatch
):
    """Another request takes the model picked out of the stack after the run's
    set moved to it and before the cover moves: the pick is a 404, and the set
    is back on the LoRA it was on."""
    server = shelf_env.server
    alice = shelf_env.model_ids["alice.safetensors"]
    dana = shelf_env.model_ids["dana.safetensors"]
    the_set = [{"entity_type": "set", "entity_id": shelf_env.set_id}]
    _attach(server, ADAPTER_WITH_BASE, "set", shelf_env.set_id)
    with server.hub.transaction() as conn:
        run_id = conn.execute(
            "INSERT INTO training_run (uuid, library_uuid, name, status, set_id, "
            "created_at) VALUES ('released-run', ?, 'Released run', 'completed', ?, "
            "'2026-08-01T00:00:00Z')",
            (server.vault.library_uuid, shelf_env.set_id),
        ).lastrowid
        conn.execute(
            "UPDATE model SET training_run_id = ? WHERE stack_id = ?",
            (run_id, STACK_ID),
        )

    def released_first(hub, stack_id, model_id):
        stack_detector.remove_member(hub, stack_id, model_id)
        return stack_detector.set_cover(hub, stack_id, model_id)

    monkeypatch.setattr(vault_module, "set_cover", released_first)
    try:
        r = shelf_env.owner.patch(
            f"{API}/model-stacks/{STACK_ID}/cover", json={"model_id": dana}
        )

        assert r.status_code == 404, r.text
        rows = shelf_env.owner.get(f"{API}/adapters").json()["adapters"]
        attached = {row["id"]: row["attachments"] for row in rows}
        assert (attached[alice], attached[dana]) == (the_set, [])
    finally:
        with server.hub.transaction() as conn:
            conn.execute(
                "UPDATE model SET training_run_id = NULL WHERE training_run_id = ?",
                (run_id,),
            )
            conn.execute("DELETE FROM training_run WHERE id = ?", (run_id,))


def _a_stack_whose_cover_carries_a_set_and_a_character(shelf_env):
    """The two loose LoRAs, stacked by `apply_stack`, of no training run. The
    cover carries the shelf's set and character, the other member a set of
    its own.

    Returns:
        The stack id, the cover's and the other member's rows (``id``,
        ``sha256``), and the other member's set id.
    """
    server = shelf_env.server
    stack_id = stack_detector.apply_stack(
        server.hub,
        [
            shelf_env.model_ids["bob.safetensors"],
            shelf_env.model_ids["sd_xl_noname.safetensors"],
        ],
        "Duo",
    )
    cover, other = server.hub.fetchall(
        "SELECT id, sha256 FROM model WHERE stack_id = ? ORDER BY stack_position",
        (stack_id,),
    )
    r = shelf_env.owner.post(f"{API}/picture_sets", json={"name": "Other member"})
    assert r.status_code in {200, 201}, r.text
    own_set = r.json()["picture_set"]["id"]
    _attach(server, cover["sha256"], "set", shelf_env.set_id)
    _attach(server, cover["sha256"], "character", shelf_env.character_id)
    _attach(server, other["sha256"], "set", own_set)
    return stack_id, cover, other, own_set


def _attachments_by_model(shelf_env) -> dict[int, set[tuple[str, int]]]:
    rows = shelf_env.owner.get(f"{API}/adapters").json()["adapters"]
    return {
        row["id"]: {(a["entity_type"], a["entity_id"]) for a in row["attachments"]}
        for row in rows
    }


def test_a_cover_picked_on_the_shelf_takes_over_the_old_covers_attachments(
    shelf_env,
):
    """On a stack of no training run the sets and characters the old cover
    was attached to load the new cover, which keeps its own set."""
    stack_id, old, new, own_set = _a_stack_whose_cover_carries_a_set_and_a_character(
        shelf_env
    )

    r = shelf_env.owner.patch(
        f"{API}/model-stacks/{stack_id}/cover", json={"model_id": new["id"]}
    )

    assert r.status_code == 200, r.text
    attached = _attachments_by_model(shelf_env)
    assert attached[new["id"]] == {
        ("set", own_set),
        ("set", shelf_env.set_id),
        ("character", shelf_env.character_id),
    }
    assert attached[old["id"]] == set()


def test_a_shelf_cover_pick_the_hub_refuses_moves_no_attachment(shelf_env, monkeypatch):
    """The hub stays locked after the attachments moved: the pick is a 500,
    and every model carries what it carried before."""
    stack_id, _old, new, _own_set = _a_stack_whose_cover_carries_a_set_and_a_character(
        shelf_env
    )
    before = _attachments_by_model(shelf_env)

    def locked(hub, stack_id, model_id):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(vault_module, "set_cover", locked)
    failing = TestClient(shelf_env.server.api, raise_server_exceptions=False)
    failing.cookies = shelf_env.owner.cookies
    r = failing.patch(
        f"{API}/model-stacks/{stack_id}/cover", json={"model_id": new["id"]}
    )

    assert r.status_code == 500, r.text
    assert _attachments_by_model(shelf_env) == before


def test_a_refused_shelf_cover_pick_puts_back_no_row_of_a_person_deleted_meanwhile(
    shelf_env, monkeypatch
):
    """Deleting a person deletes their rows, and the next person created gets
    their id. One deleted while the hub refuses the cover gets no row back;
    the rest go back as they were."""
    stack_id, old, new, _own_set = _a_stack_whose_cover_carries_a_set_and_a_character(
        shelf_env
    )
    r = shelf_env.owner.post(f"{API}/characters", json={"name": "Deleted meanwhile"})
    assert r.status_code in {200, 201}, r.text
    gone = r.json().get("id") or r.json()["character"]["id"]
    _attach(shelf_env.server, old["sha256"], "character", gone)
    before = _attachments_by_model(shelf_env)

    def deleted_then_locked(hub, stack_id, model_id):
        r = shelf_env.owner.delete(f"{API}/characters/{gone}")
        assert r.status_code == 200, r.text
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(vault_module, "set_cover", deleted_then_locked)
    failing = TestClient(shelf_env.server.api, raise_server_exceptions=False)
    failing.cookies = shelf_env.owner.cookies
    r = failing.patch(
        f"{API}/model-stacks/{stack_id}/cover", json={"model_id": new["id"]}
    )

    assert r.status_code == 500, r.text
    assert _attachments_by_model(shelf_env) == {
        model_id: rows - {("character", gone)} for model_id, rows in before.items()
    }


def test_a_shelf_cover_pick_leaves_a_deleted_sets_row_where_it_was(shelf_env):
    """Deleting a set leaves its rows. One on the old cover neither refuses
    the pick nor moves: the live set and character move, and it stays."""
    stack_id, old, new, own_set = _a_stack_whose_cover_carries_a_set_and_a_character(
        shelf_env
    )
    r = shelf_env.owner.post(f"{API}/picture_sets", json={"name": "Deleted since"})
    assert r.status_code in {200, 201}, r.text
    deleted = r.json()["picture_set"]["id"]
    _attach(shelf_env.server, old["sha256"], "set", deleted)
    r = shelf_env.owner.delete(f"{API}/picture_sets/{deleted}")
    assert r.status_code == 200, r.text

    r = shelf_env.owner.patch(
        f"{API}/model-stacks/{stack_id}/cover", json={"model_id": new["id"]}
    )

    assert r.status_code == 200, r.text
    attached = _attachments_by_model(shelf_env)
    assert attached[new["id"]] == {
        ("set", own_set),
        ("set", shelf_env.set_id),
        ("character", shelf_env.character_id),
    }
    assert attached[old["id"]] == {("set", deleted)}


def test_a_refused_cover_pick_does_not_undo_a_later_one(shelf_env, monkeypatch):
    """Two cover picks overlap and the first one is refused: the run's set ends
    on the second pick's LoRA alone, not also back on the one it left."""
    server = shelf_env.server
    alice = shelf_env.model_ids["alice.safetensors"]
    bob = shelf_env.model_ids["bob.safetensors"]
    dana = shelf_env.model_ids["dana.safetensors"]
    the_set = [{"entity_type": "set", "entity_id": shelf_env.set_id}]
    _attach(server, ADAPTER_WITH_BASE, "set", shelf_env.set_id)
    with server.hub.transaction() as conn:
        run_id = conn.execute(
            "INSERT INTO training_run (uuid, library_uuid, name, status, set_id, "
            "created_at) VALUES ('overlap-run', ?, 'Overlap run', 'completed', ?, "
            "'2026-08-01T00:00:00Z')",
            (server.vault.library_uuid, shelf_env.set_id),
        ).lastrowid
        conn.execute(
            "UPDATE model SET stack_id = ?, stack_position = 2 WHERE id = ?",
            (STACK_ID, bob),
        )
        conn.execute(
            "UPDATE model SET training_run_id = ? WHERE stack_id = ?",
            (run_id, STACK_ID),
        )
    first_moved, second_done = threading.Event(), threading.Event()
    real_set_cover = vault_module.set_cover

    def first_refused(hub, stack_id, model_id):
        if model_id != dana:
            return real_set_cover(hub, stack_id, model_id)
        first_moved.set()
        # Refused once the second pick is done, or after a second when the
        # second pick waits for this one to finish.
        second_done.wait(timeout=1.0)
        raise stack_detector.StackRefused("left the stack", reason="not_a_member")

    def pick_first():
        with pytest.raises(stack_detector.StackRefused):
            server.vault.choose_stack_cover(STACK_ID, dana)

    monkeypatch.setattr(vault_module, "set_cover", first_refused)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(pick_first)
            assert first_moved.wait(timeout=10.0)
            server.vault.choose_stack_cover(STACK_ID, bob)
            second_done.set()
            first.result(timeout=10.0)

        rows = shelf_env.owner.get(f"{API}/adapters").json()["adapters"]
        attached = {row["id"]: row["attachments"] for row in rows}
        assert (attached[alice], attached[dana], attached[bob]) == ([], [], the_set)
    finally:
        with server.hub.transaction() as conn:
            conn.execute(
                "UPDATE model SET training_run_id = NULL WHERE training_run_id = ?",
                (run_id,),
            )
            conn.execute("DELETE FROM training_run WHERE id = ?", (run_id,))


def test_choosing_a_cover_that_is_not_in_the_stack_is_a_404(shelf_env):
    """A member of somebody else's run is a wrong address, and writes nothing."""
    bob = shelf_env.model_ids["bob.safetensors"]
    alice = shelf_env.model_ids["alice.safetensors"]

    r = shelf_env.owner.patch(
        f"{API}/model-stacks/{STACK_ID}/cover", json={"model_id": bob}
    )
    assert r.status_code == 404, r.text

    rows = {
        row["id"]: row
        for row in shelf_env.owner.get(f"{API}/adapters").json()["adapters"]
    }
    assert rows[alice]["stack_position"] == 0
    assert rows[bob]["stack_id"] is None


def test_taking_the_last_pair_apart_dissolves_the_run(shelf_env):
    """Removing one of two leaves a stack of one, which is not a stack.

    Both files come loose and the `adapter_stack` row goes, which is what the
    `dissolved` flag in the receipt is for.
    """
    alice = shelf_env.model_ids["alice.safetensors"]
    dana = shelf_env.model_ids["dana.safetensors"]

    r = shelf_env.owner.delete(f"{API}/model-stacks/{STACK_ID}/members/{dana}")
    assert r.status_code == 200, r.text
    assert r.json() == {"released": 2, "dissolved": True}

    rows = {
        row["id"]: row
        for row in shelf_env.owner.get(f"{API}/adapters").json()["adapters"]
    }
    for model_id in (alice, dana):
        assert rows[model_id]["stack_id"] is None
        assert rows[model_id]["stack_position"] is None
    assert (
        shelf_env.server.hub.fetchone(
            "SELECT id FROM adapter_stack WHERE id = ?", (STACK_ID,)
        )
        is None
    )


def test_taking_a_member_out_of_a_bigger_run_keeps_the_rest(shelf_env):
    """The ordinary case: one file leaves, the run keeps a cover.

    Built by fusing a pair onto the seeded stack, because the fixture's own
    stack has exactly two members and the interesting path needs three.
    """
    alice = shelf_env.model_ids["alice.safetensors"]
    dana = shelf_env.model_ids["dana.safetensors"]
    bob = shelf_env.model_ids["bob.safetensors"]
    fused = shelf_env.owner.post(
        f"{API}/model-stacks",
        json={"model_ids": [alice, bob], "fuse": True},
    )
    assert fused.status_code == 200, fused.text
    stack_id = fused.json()["stack_id"]

    r = shelf_env.owner.delete(f"{API}/model-stacks/{stack_id}/members/{bob}")
    assert r.status_code == 200, r.text
    assert r.json() == {"released": 1, "dissolved": False}

    rows = {
        row["id"]: row
        for row in shelf_env.owner.get(f"{API}/adapters").json()["adapters"]
    }
    assert rows[bob]["stack_id"] is None
    # Contiguous from 0, so the run still has exactly one cover.
    assert sorted(rows[model_id]["stack_position"] for model_id in (alice, dana)) == [
        0,
        1,
    ]


def test_removing_a_file_from_the_stack_an_import_is_filling_waits(
    shelf_env, import_folders, monkeypatch
):
    """#3990: the first file of a run was taken out of its stack while the rest
    were still being imported. That deleted the stack and the rest failed."""
    import_one = RunImporter._import_one
    during = []

    def remove_the_first(self, *args, **kwargs):
        outcome = import_one(self, *args, **kwargs)
        if not during:
            url = f"{API}/model-stacks/{kwargs['stack_id']}"
            member = f"{url}/members/{outcome.model_id}"
            during.extend(shelf_env.owner.delete(u) for u in (member, url))
        return outcome

    monkeypatch.setattr(RunImporter, "_import_one", remove_the_first)
    ids, files = _import_clementine(shelf_env, import_folders)

    assert [r.status_code for r in during] == [409, 409]
    assert "already running" in during[0].json()["detail"]
    assert [f["status"] for f in files] == ["imported", "imported"]
    stacks = {
        row["id"]: row["stack_id"]
        for row in shelf_env.owner.get(f"{API}/adapters").json()["adapters"]
        if row["id"] in ids.values()
    }
    assert len(stacks) == 2
    (stack_id,) = set(stacks.values())
    assert stack_id is not None

    # Once the import is over, the same request goes through.
    member = ids["Clementine.safetensors"]
    r = shelf_env.owner.delete(f"{API}/model-stacks/{stack_id}/members/{member}")
    assert r.json() == {"released": 2, "dissolved": True}


def test_forgetting_a_model_in_the_stack_an_import_is_filling_waits(
    shelf_env, import_folders, monkeypatch
):
    """A stack an import is filling can hold a model whose file is gone.
    Forgetting that model deleted the stack and the rest of the run failed."""
    import_one = RunImporter._import_one
    during = []

    def forget_the_first(self, *args, **kwargs):
        outcome = import_one(self, *args, **kwargs)
        if not during:
            _set_states(shelf_env, outcome.model_id, "missing")
            body = {"ids": [outcome.model_id]}
            during.append(shelf_env.owner.post(f"{API}/models/forget", json=body))
        return outcome

    monkeypatch.setattr(RunImporter, "_import_one", forget_the_first)
    ids, files = _import_clementine(shelf_env, import_folders)

    assert [f["status"] for f in files] == ["imported", "imported"], files
    assert [r.status_code for r in during] == [409]
    assert "already running" in during[0].json()["detail"]

    # Once the import is over, the same request goes through.
    gone = ids["Clementine.safetensors"]
    r = shelf_env.owner.post(f"{API}/models/forget", json={"ids": [gone]})
    assert r.json() == {"forgotten": [gone], "refused": []}


def test_fusing_is_refused_while_the_shelf_is_busy_but_stacking_is_not(shelf_env):
    """A fuse deletes the stacks it absorbs; stacking loose files deletes none."""
    alice = shelf_env.model_ids["alice.safetensors"]
    bob = shelf_env.model_ids["bob.safetensors"]
    noname = shelf_env.model_ids["sd_xl_noname.safetensors"]
    url = f"{API}/model-stacks"

    with SHELF_IO_LOCK:
        fused = shelf_env.owner.post(
            url, json={"model_ids": [alice, bob], "fuse": True}
        )
        stacked = shelf_env.owner.post(url, json={"model_ids": [bob, noname]})

    assert fused.status_code == 409, fused.text
    assert "already running" in fused.json()["detail"]
    assert stacked.status_code == 200, stacked.text
    undone = shelf_env.owner.delete(f"{url}/{stacked.json()['stack_id']}")
    assert undone.status_code == 200, undone.text


def test_the_two_curating_routes_are_owner_only_in_both_directions(shelf_env):
    """A READ token is refused and the owner is not, on the same two calls.

    The declaration test above reads `ROUTE_POLICIES`; this one issues the
    requests, which is the half that proves the gate is wired to the routes
    rather than merely described beside them.
    """
    alice = shelf_env.model_ids["alice.safetensors"]
    dana = shelf_env.model_ids["dana.safetensors"]
    calls = (
        (
            "PATCH",
            f"{API}/model-stacks/{STACK_ID}/cover",
            {"json": {"model_id": dana}},
        ),
        ("DELETE", f"{API}/model-stacks/{STACK_ID}/members/{alice}", {}),
    )

    token = mint_read_token(shelf_env.owner, "curate probe")
    client = bearer_client(shelf_env.server, token)
    assert client.get(f"{API}/pictures").status_code == 200, (
        "the READ token is dead; the refusals below would prove nothing"
    )

    for method, path, kwargs in calls:
        # A renamed route 403s through the middleware exactly as a refusal
        # does, so the path is proved to resolve before the refusal is read.
        assert_real_route(shelf_env.server.api, method, path)
        assert client.request(method, path, **kwargs).status_code == 403, (
            f"{method} {path} served a scoped READ token"
        )
        # Positive control: the owner is not blocked on the same call.
        assert shelf_env.owner.request(method, path, **kwargs).status_code == 200


def test_forgetting_one_member_renumbers_the_run_behind_it(shelf_env):
    """A member can leave a run without this module being asked.

    Forget deletes the `model` row through `_purge`, which knows nothing about
    stacks - so the repair is what stops the run being left numbered 0, 2, 3,
    or with no cover at all when the cover is what went.
    """
    alice = shelf_env.model_ids["alice.safetensors"]
    dana = shelf_env.model_ids["dana.safetensors"]
    bob = shelf_env.model_ids["bob.safetensors"]
    # A three-member run, so removing one leaves a run rather than dissolving.
    fused = shelf_env.owner.post(
        f"{API}/model-stacks", json={"model_ids": [alice, bob], "fuse": True}
    )
    assert fused.status_code == 200, fused.text
    stack_id = fused.json()["stack_id"]
    # Forget refuses anything with a copy on disk, so the cover's copy has to
    # be recorded as gone first - which is the state the verb exists for.
    with shelf_env.server.hub.transaction() as conn:
        conn.execute(
            "UPDATE model_file SET state = 'missing' WHERE model_id = ?", (alice,)
        )

    r = shelf_env.owner.post(f"{API}/models/forget", json={"ids": [alice]})
    assert r.status_code == 200, r.text
    assert r.json()["forgotten"] == [alice]

    rows = shelf_env.server.hub.fetchall(
        "SELECT id, stack_position FROM model WHERE stack_id = ? "
        "ORDER BY stack_position",
        (stack_id,),
    )
    assert [int(row["stack_position"]) for row in rows] == [0, 1]
    assert {int(row["id"]) for row in rows} == {bob, dana}


def test_forgetting_down_to_one_member_dissolves_the_run(shelf_env):
    """One file is not a run, however it came to be the last one."""
    alice = shelf_env.model_ids["alice.safetensors"]
    dana = shelf_env.model_ids["dana.safetensors"]
    with shelf_env.server.hub.transaction() as conn:
        conn.execute(
            "UPDATE model_file SET state = 'missing' WHERE model_id = ?", (alice,)
        )

    r = shelf_env.owner.post(f"{API}/models/forget", json={"ids": [alice]})
    assert r.status_code == 200, r.text

    survivor = shelf_env.server.hub.fetchone(
        "SELECT stack_id, stack_position FROM model WHERE id = ?", (dana,)
    )
    assert survivor["stack_id"] is None
    assert survivor["stack_position"] is None
    assert (
        shelf_env.server.hub.fetchone(
            "SELECT id FROM adapter_stack WHERE id = ?", (STACK_ID,)
        )
        is None
    )


def test_taking_out_a_model_that_is_not_in_that_stack_is_a_404(shelf_env):
    bob = shelf_env.model_ids["bob.safetensors"]
    r = shelf_env.owner.delete(f"{API}/model-stacks/{STACK_ID}/members/{bob}")
    assert r.status_code == 404, r.text
    assert (
        shelf_env.server.hub.fetchone(
            "SELECT COUNT(*) AS n FROM model WHERE stack_id = ?", (STACK_ID,)
        )["n"]
        == 2
    )


# ── The icon verb over HTTP (shelf plan, the sixth verb) ────────────────────

_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


def test_every_icon_route_is_declared_owner_only():
    """Not §16.3: the store is PixlStash's own directory beside the hub, and no
    route here takes, walks or serves a caller-supplied host path."""
    for method, path in (
        ("POST", "/api/v1/models/{model_id}/icon"),
        ("GET", "/api/v1/model-icons/{sha256}"),
        ("POST", "/api/v1/models/icons/clear"),
    ):
        declared = ROUTE_POLICIES.get((method, path))
        assert declared is not None, f"({method}, {path}) has no ROUTE_POLICIES entry"
        assert declared.policy is AccessPolicy.OWNER_ONLY, (
            f"{method} {path} declares {declared.policy}, not OWNER_ONLY"
        )
        assert declared.justification, f"{method} {path} declares no reason"


def test_setting_an_icon_surfaces_it_on_the_list(shelf_env):
    alice = shelf_env.model_ids["alice.safetensors"]
    r = shelf_env.owner.post(
        f"{API}/models/{alice}/icon",
        files={"file": ("logo.png", _PNG, "image/png")},
    )
    assert r.status_code == 200, r.text
    digest = r.json()["icon_sha256"]

    rows = shelf_env.owner.get(f"{API}/adapters").json()["adapters"]
    row = next(a for a in rows if a["id"] == alice)
    assert row["icon_sha256"] == digest

    served = shelf_env.owner.get(f"{API}/model-icons/{digest}")
    assert served.status_code == 200, served.text
    assert served.headers["content-type"] == "image/png"
    assert served.headers["x-content-type-options"] == "nosniff"
    assert served.content == _PNG

    shelf_env.owner.post(f"{API}/models/icons/clear", json={"ids": [alice]})


def test_two_models_given_one_logo_share_a_single_file(shelf_env):
    """The dedup that makes an icon the right object for a base-model mark:
    forty Flux checkpoints wanting one logo is the normal case."""
    alice = shelf_env.model_ids["alice.safetensors"]
    bob = shelf_env.model_ids["bob.safetensors"]
    first = shelf_env.owner.post(
        f"{API}/models/{alice}/icon", files={"file": ("a.png", _PNG, "image/png")}
    ).json()["icon_sha256"]
    second = shelf_env.owner.post(
        f"{API}/models/{bob}/icon", files={"file": ("b.png", _PNG, "image/png")}
    ).json()["icon_sha256"]
    assert first == second

    icons = os.path.join(os.path.dirname(shelf_env.server.hub.path), "icons")
    assert os.listdir(icons) == [f"{first}.webp"]

    shelf_env.owner.post(f"{API}/models/icons/clear", json={"ids": [alice, bob]})


def test_a_non_image_upload_is_refused(shelf_env):
    """Checked on the bytes, not on the filename or the declared type - both of
    which say `image/png` here."""
    alice = shelf_env.model_ids["alice.safetensors"]
    r = shelf_env.owner.post(
        f"{API}/models/{alice}/icon",
        files={"file": ("logo.png", b"<script>alert(1)</script>", "image/png")},
    )
    assert r.status_code == 400, r.text
    row = _model_row(shelf_env, alice)
    assert row["icon_sha256"] is None


def test_an_icon_path_that_is_not_a_digest_is_refused(shelf_env):
    """400 rather than 404: the segment is not an icon address at all."""
    r = shelf_env.owner.get(f"{API}/model-icons/not-a-digest")
    assert r.status_code == 400, r.text


def test_clearing_reports_what_changed_not_what_was_sent(shelf_env):
    """A selection of two where one had an icon is "1 cleared", not "2"."""
    alice = shelf_env.model_ids["alice.safetensors"]
    bob = shelf_env.model_ids["bob.safetensors"]
    shelf_env.owner.post(
        f"{API}/models/{alice}/icon", files={"file": ("a.png", _PNG, "image/png")}
    )

    r = shelf_env.owner.post(f"{API}/models/icons/clear", json={"ids": [alice, bob]})
    assert r.status_code == 200, r.text
    assert r.json()["cleared"] == [alice]
    assert _model_row(shelf_env, alice)["icon_sha256"] is None


def test_clearing_leaves_the_stored_file_for_the_rows_still_using_it(shelf_env):
    """The store is shared, so a clear must not delete a mark forty rows use."""
    alice = shelf_env.model_ids["alice.safetensors"]
    bob = shelf_env.model_ids["bob.safetensors"]
    digest = shelf_env.owner.post(
        f"{API}/models/{alice}/icon", files={"file": ("a.png", _PNG, "image/png")}
    ).json()["icon_sha256"]
    shelf_env.owner.post(
        f"{API}/models/{bob}/icon", files={"file": ("b.png", _PNG, "image/png")}
    )

    shelf_env.owner.post(f"{API}/models/icons/clear", json={"ids": [alice]})

    still = shelf_env.owner.get(f"{API}/model-icons/{digest}")
    assert still.status_code == 200, "bob's mark was deleted with alice's clear"
    assert _model_row(shelf_env, bob)["icon_sha256"] == digest

    shelf_env.owner.post(f"{API}/models/icons/clear", json={"ids": [bob]})


# ===========================================================================
# Add file (F6's remainder) - the loose-file path onto the shelf
# ===========================================================================
#
# The one shelf route that takes a host path in its body, because the file it
# adds is by definition in a folder nobody registered. Both authz directions are
# asserted below, and so is the ruling that makes it a *copy*: the owner's own
# file is not ours to unlink.

_ADD_FILE_ROUTE = (
    "POST",
    f"{API}/model-files",
    {"json": {"path": "/nowhere.safetensors"}},
)


@pytest.fixture
def loose_file(shelf_env, tmp_path):
    """A managed store to add into, and one adapter sitting outside every folder."""
    store = tmp_path / "managed"
    store.mkdir()
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    source = downloads / "loose.safetensors"
    write_adapter(source, name="Loose LoRA")

    with shelf_env.server.hub.transaction() as conn:
        store_id = int(
            conn.execute(
                "INSERT INTO model_folder (path, kind, owner, movable, created_at) "
                "VALUES (?, 'managed', 'pixlstash', 'root_only', "
                "'2026-08-12T00:00:00Z')",
                (str(store),),
            ).lastrowid
        )
    return SimpleNamespace(store=store, store_id=store_id, source=source)


def test_the_add_file_route_is_declared_local_owner_only():
    declared = ROUTE_POLICIES.get(("POST", "/api/v1/model-files"))
    assert declared is not None, (
        "(POST, /api/v1/model-files) has no ROUTE_POLICIES entry"
    )
    assert declared.policy is AccessPolicy.LOCAL_OWNER_ONLY, (
        f"POST /model-files declares {declared.policy}, not LOCAL_OWNER_ONLY"
    )
    assert declared.justification, "POST /model-files is on the tier with no reason"


def test_a_loose_file_lands_in_the_managed_store_and_is_listed_without_a_rescan(
    shelf_env, loose_file
):
    """The whole of F6's `Add file`: one call, and the row is there.

    No `destination_folder_id`, so this also pins the ruled default - the managed
    store - rather than the caller having to name it.
    """
    r = shelf_env.owner.post(
        f"{API}/model-files", json={"path": str(loose_file.source)}
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["filename"] == "loose.safetensors"
    assert body["folder_id"] == loose_file.store_id

    assert (loose_file.store / "loose.safetensors").exists()
    # A copy: the owner's own file is not ours to unlink.
    assert loose_file.source.exists()
    # And no rescan: the row is on the shelf as the call returns.
    listed = shelf_env.owner.get(f"{API}/adapters").json()["adapters"]
    assert "loose.safetensors" in _names(listed)


def test_a_file_already_inside_a_registered_folder_is_refused_not_duplicated(
    shelf_env, loose_file
):
    """A second copy under the same name, forever, is not what the owner meant."""
    inside = loose_file.store / "already-there.safetensors"
    write_adapter(inside)

    r = shelf_env.owner.post(f"{API}/model-files", json={"path": str(inside)})
    assert r.status_code == 409, r.text
    assert "scans by itself" in r.text
    assert sorted(p.name for p in loose_file.store.iterdir()) == [
        "already-there.safetensors"
    ]


def test_a_file_inside_a_folder_registered_in_another_case_is_refused(
    shelf_env, loose_file, monkeypatch
):
    """Windows spells one folder in any case: a folder registered as
    ``C:\\Models`` holds ``c:\\models\\x``. Simulated here with Windows'
    ``normcase``; wrong if the file is copied in a second time."""
    inside = loose_file.store / "already-there.safetensors"
    write_adapter(inside)
    with shelf_env.server.hub.transaction() as conn:
        conn.execute(
            "UPDATE model_folder SET path = ? WHERE id = ?",
            (str(loose_file.store).upper(), loose_file.store_id),
        )
    monkeypatch.setattr(os.path, "normcase", str.lower)

    r = shelf_env.owner.post(f"{API}/model-files", json={"path": str(inside)})
    assert r.status_code == 409, r.text
    assert "scans by itself" in r.text


def test_add_file_lands_in_the_folder_marked_default(shelf_env, loose_file, tmp_path):
    """With a folder marked default it is the destination; unmarked, the
    managed store is again, and the list says so on exactly one row."""
    chosen = tmp_path / "chosen"
    chosen.mkdir()
    chosen_id = shelf_env.owner.post(
        f"{API}/model-folders", json={"path": str(chosen)}
    ).json()["id"]
    r = shelf_env.owner.patch(
        f"{API}/model-folders/{chosen_id}", json={"is_default": True}
    )
    assert r.status_code == 200, r.text

    r = shelf_env.owner.post(
        f"{API}/model-files", json={"path": str(loose_file.source)}
    )
    assert r.status_code == 200, r.text
    assert r.json()["folder_id"] == chosen_id
    assert (chosen / "loose.safetensors").exists()

    shelf_env.owner.patch(
        f"{API}/model-folders/{loose_file.store_id}", json={"is_default": True}
    )
    rows = shelf_env.owner.get(f"{API}/model-folders").json()["folders"]
    assert [row["id"] for row in rows if row["is_default"]] == [loose_file.store_id]


def test_add_file_refuses_a_default_folder_the_path_rules_now_refuse(
    shelf_env, loose_file, tmp_path, monkeypatch
):
    """The default folder's path was checked when it was saved, so a rule added
    since, or a link swapped in, would otherwise be written through; once the
    rules allow it the file is added."""
    chosen = tmp_path / "chosen"
    chosen.mkdir()
    chosen_id = shelf_env.owner.post(
        f"{API}/model-folders", json={"path": str(chosen)}
    ).json()["id"]
    r = shelf_env.owner.patch(
        f"{API}/model-folders/{chosen_id}", json={"is_default": True}
    )
    assert r.status_code == 200, r.text
    # On macOS tmp_path is under /private/var/folders, which the aliases allow.
    monkeypatch.setattr(reference_folder_validator, "_RESOLVED_ALIASES", frozenset())
    monkeypatch.setattr(
        reference_folder_validator,
        "_get_blocklist",
        lambda: frozenset({os.path.realpath(chosen)}),
    )

    r = shelf_env.owner.post(
        f"{API}/model-files", json={"path": str(loose_file.source)}
    )
    assert r.status_code == 409, r.text
    assert "not allowed now" in r.text
    assert list(chosen.iterdir()) == []

    monkeypatch.setattr(reference_folder_validator, "_get_blocklist", frozenset)
    r = shelf_env.owner.post(
        f"{API}/model-files", json={"path": str(loose_file.source)}
    )
    assert r.status_code == 200, r.text
    assert (chosen / "loose.safetensors").exists()


def test_a_file_in_the_downloads_folder_can_still_be_added(shelf_env, loose_file):
    """The Downloads folder is registered but catalogues nothing, so `Add file`
    from it is not the duplicate the registered-folder refusal guards against."""
    r = shelf_env.owner.post(
        f"{API}/model-folders",
        json={"path": str(loose_file.source.parent), "kind": "downloads"},
    )
    assert r.status_code == 200, r.text
    downloads_id = r.json()["id"]

    r = shelf_env.owner.post(
        f"{API}/model-files", json={"path": str(loose_file.source)}
    )
    assert r.status_code == 200, r.text
    assert r.json()["folder_id"] == loose_file.store_id

    # And it is never a destination.
    r = shelf_env.owner.post(
        f"{API}/model-files",
        json={"path": str(loose_file.source), "destination_folder_id": downloads_id},
    )
    assert r.status_code == 400, r.text


def test_a_file_that_is_not_a_model_is_refused_before_anything_is_copied(
    shelf_env, loose_file, tmp_path
):
    notes = tmp_path / "downloads" / "notes.txt"
    notes.write_text("not a model")
    r = shelf_env.owner.post(f"{API}/model-files", json={"path": str(notes)})
    assert r.status_code == 400, r.text
    assert list(loose_file.store.iterdir()) == []

    r = shelf_env.owner.post(
        f"{API}/model-files", json={"path": str(tmp_path / "nope.safetensors")}
    )
    assert r.status_code == 404, r.text
    assert list(loose_file.store.iterdir()) == []

    # No file name holds a NUL byte, so that path names no file either.
    r = shelf_env.owner.post(
        f"{API}/model-files", json={"path": f"{loose_file.source}\x00"}
    )
    assert r.status_code == 404, r.text
    assert list(loose_file.store.iterdir()) == []


def test_adding_the_same_name_twice_is_refused_rather_than_overwritten(
    shelf_env, loose_file, tmp_path
):
    """Nothing on the shelf overwrites bytes it did not write, this included."""
    assert (
        shelf_env.owner.post(
            f"{API}/model-files", json={"path": str(loose_file.source)}
        ).status_code
        == 200
    )
    second = tmp_path / "elsewhere"
    second.mkdir()
    twin = second / "loose.safetensors"
    write_adapter(twin, name="A different LoRA", pad=3)

    r = shelf_env.owner.post(f"{API}/model-files", json={"path": str(twin)})
    assert r.status_code == 409, r.text
    assert (
        loose_file.store / "loose.safetensors"
    ).stat().st_size == loose_file.source.stat().st_size, (
        "the second file was written over the first"
    )


def test_a_source_folder_is_never_a_destination_for_a_loose_file(
    shelf_env, loose_file, tmp_path
):
    output_root = tmp_path / "aitk-output"
    output_root.mkdir()
    with shelf_env.server.hub.transaction() as conn:
        source_id = int(
            conn.execute(
                "INSERT INTO model_folder (path, kind, owner, movable, created_at) "
                "VALUES (?, 'source', 'ai-toolkit', 'external', "
                "'2026-08-12T00:00:00Z')",
                (str(output_root),),
            ).lastrowid
        )
    r = shelf_env.owner.post(
        f"{API}/model-files",
        json={"path": str(loose_file.source), "destination_folder_id": source_id},
    )
    assert r.status_code == 400, r.text
    assert list(output_root.iterdir()) == []


def test_add_file_takes_the_same_job_slot_as_a_move_and_an_import(
    shelf_env, loose_file
):
    """One shelf I/O slot machine-wide: two writers would race for the filename."""
    assert SHELF_IO_LOCK.acquire(blocking=False), "the slot was left held"
    try:
        r = shelf_env.owner.post(
            f"{API}/model-files", json={"path": str(loose_file.source)}
        )
        assert r.status_code == 409, r.text
        assert "already running" in r.text
        assert list(loose_file.store.iterdir()) == []
    finally:
        SHELF_IO_LOCK.release()

    # Positive control: with the slot free, the same add is accepted.
    assert (
        shelf_env.owner.post(
            f"{API}/model-files", json={"path": str(loose_file.source)}
        ).status_code
        == 200
    )


def test_add_file_refuses_every_share_token(shelf_env):
    method, path, kwargs = _ADD_FILE_ROUTE
    for description, restriction in (
        ("add-file scoped probe", {"resource_type": "character", "resource_id": 1}),
        ("add-file unscoped probe", {}),
    ):
        token = mint_read_token(shelf_env.owner, description, **restriction)
        client = bearer_client(shelf_env.server, token)
        assert client.get(f"{API}/pictures").status_code == 200, (
            f"{description} is dead; the refusal below would prove nothing"
        )
        assert_real_route(shelf_env.server.api, method, path)
        r = client.request(method, path, **kwargs)
        assert r.status_code == 403, (
            f"{description} reached {method} {path}: {r.status_code} {r.text}"
        )


def test_add_file_is_reachable_locally_and_refused_remotely(shelf_env):
    """Both directions of the locality half: over-blocking is its own regression."""
    method, path, kwargs = _ADD_FILE_ROUTE
    for headers in ({}, _xff(LAN_IPV4), _xff("100.64.0.5")):
        r = shelf_env.owner.request(method, path, headers=headers, **kwargs)
        assert "restricted to local" not in r.text, (
            f"{method} {path} from {headers or 'loopback'} was refused as "
            f"non-local: {r.status_code} {r.text}"
        )

    r = shelf_env.owner.request(method, path, headers=_xff("8.8.8.8"), **kwargs)
    assert r.status_code == 403, f"{method} {path}: {r.status_code} {r.text}"
    assert "allow_remote_host_ops" in r.text


def test_the_picker_lists_model_files_only_when_it_is_asked_to(shelf_env, loose_file):
    """`Add file` needs files in the listing; every other picker needs them out.

    Both directions, because the flag is opt-in for a reason: a folder of 1,800
    adapters would bury its subfolders in them for a caller choosing a directory.
    """
    downloads = loose_file.source.parent
    (downloads / "notes.txt").write_text("not a model")
    (downloads / "sub").mkdir()

    plain = shelf_env.owner.get(
        f"{API}/filesystem/browse", params={"path": str(downloads)}
    )
    assert plain.status_code == 200, plain.text
    assert [entry["name"] for entry in plain.json()["entries"]] == ["sub"]

    picker = shelf_env.owner.get(
        f"{API}/filesystem/browse",
        params={"path": str(downloads), "include_model_files": True},
    )
    assert picker.status_code == 200, picker.text
    entries = picker.json()["entries"]
    # Directories first, then the model file - and never the .txt beside it.
    assert [entry["name"] for entry in entries] == ["sub", "loose.safetensors"]
    assert entries[1]["is_file"] is True
    assert entries[0]["is_dir"] is True


def test_the_picker_lists_a_directory_symlink_that_leaves_the_tree(
    shelf_env, loose_file, tmp_path
):
    """`Models -> /vault/Models` has to be clickable, or it cannot be registered.

    A launcher keeping its models off the system disk is the ordinary case, and
    the entry-level containment check dropped every one of them - silently, so
    the folder simply was not in the listing. Nothing is loosened by listing it:
    the route browses any directory the owner names, so the target is reachable
    by typing its path already.

    A file symlink leaving the tree still goes, which is the other half of the
    assertion: a listed file is one this route is offering to read.
    """
    home = loose_file.source.parent
    outside = tmp_path / "vault"
    outside.mkdir()
    (outside / "VAE").mkdir()
    (outside / "secret.safetensors").write_bytes(b"not yours")

    (home / "Models").symlink_to(outside, target_is_directory=True)
    (home / "escaping.safetensors").symlink_to(outside / "secret.safetensors")

    r = shelf_env.owner.get(
        f"{API}/filesystem/browse",
        params={"path": str(home), "include_model_files": True},
    )
    assert r.status_code == 200, r.text
    entries = {entry["name"]: entry for entry in r.json()["entries"]}

    assert "Models" in entries, "the symlinked folder was dropped from the picker"
    assert entries["Models"]["is_dir"] is True
    # The resolved target, so browsing into it (and registering it) works.
    assert entries["Models"]["path"] == os.path.realpath(str(outside))
    assert "escaping.safetensors" not in entries

    # And it can be browsed once clicked.
    into = shelf_env.owner.get(
        f"{API}/filesystem/browse", params={"path": entries["Models"]["path"]}
    )
    assert into.status_code == 200, into.text
    assert [entry["name"] for entry in into.json()["entries"]] == ["VAE"]


def test_the_picker_can_reach_every_drive_and_stops_at_a_drives_top(
    shelf_env, tmp_path
):
    """#3665: on Windows the picker could not leave the drive it opened on.

    The up row looped from ``C:\\`` back to ``C:\\`` (the dirname of a drive's
    top is itself) and nothing listed the other drives. Now a drive's top has no
    parent, and ``/filesystem/places`` lists the drives for the picker's rail.
    """
    folder = os.path.realpath(tmp_path)
    drive = os.path.realpath(os.path.splitdrive(folder)[0] + os.sep)

    top = shelf_env.owner.get(f"{API}/filesystem/browse", params={"path": drive})
    assert top.status_code == 200, top.text
    assert top.json()["parent"] is None

    inside = shelf_env.owner.get(f"{API}/filesystem/browse", params={"path": folder})
    assert inside.status_code == 200, inside.text
    assert inside.json()["parent"] == os.path.dirname(folder)

    r = shelf_env.owner.get(f"{API}/filesystem/places")
    assert r.status_code == 200, r.text
    drives = {item["path"]: item for item in r.json()["drives"]}
    assert drive in drives, f"{drive} missing from {sorted(drives)}"
    assert drives[drive]["ready"] is True
    home = os.path.realpath(os.path.expanduser("~"))
    places = {item["kind"]: item["path"] for item in r.json()["places"]}
    assert places.get("home") == home

    # A configured root is the top: no parent above it, and the rail offers
    # nothing the picker would then refuse to open.
    config = shelf_env.server._server_config
    saved = config.get("filesystem_roots")
    config["filesystem_roots"] = [folder]
    try:
        at_root = shelf_env.owner.get(
            f"{API}/filesystem/browse", params={"path": folder}
        )
        assert at_root.status_code == 200, at_root.text
        assert at_root.json()["parent"] is None
        confined = shelf_env.owner.get(f"{API}/filesystem/places")
        assert confined.status_code == 200, confined.text
        assert drive not in {item["path"] for item in confined.json()["drives"]}
    finally:
        if saved is None:
            config.pop("filesystem_roots", None)
        else:
            config["filesystem_roots"] = saved


def test_the_copy_is_hashed_on_its_way_in_and_never_read_again(
    shelf_env, loose_file, monkeypatch
):
    """One read of the bytes, not two.

    The copy is hashed as it is written and the written file is read back once
    to verify it, so the digest is already known and proven when the row is
    registered. A scanner that hashed again would read a gigabyte a third time
    with the caller still waiting on the response. Asserted by counting, because
    the wrong version is *correct* - only slower - and would never fail an
    assertion about the row.
    """
    from pixlstash.services import model_folder_scanner

    rehashed = []
    monkeypatch.setattr(
        model_folder_scanner,
        "sha256_file",
        lambda path, *_: rehashed.append(path) or "0" * 64,
    )

    r = shelf_env.owner.post(
        f"{API}/model-files", json={"path": str(loose_file.source)}
    )
    assert r.status_code == 200, r.text
    assert rehashed == [], (
        "the file was read again to compute a digest the copy already had"
    )

    expected = hashlib.sha256(loose_file.source.read_bytes()).hexdigest()
    row = shelf_env.server.hub.fetchone(
        "SELECT sha256 FROM model WHERE id = ?", (r.json()["model_id"],)
    )
    assert row["sha256"] == expected, "the row does not name the bytes on disk"


def test_a_checkpoint_added_this_way_keeps_the_digest_rather_than_deferring_it(
    shelf_env, loose_file, tmp_path
):
    """A scan leaves a checkpoint unhashed because reading 24 GB is the cost it
    exists to defer. Here the bytes went through a hash on their way in, so the
    read is already paid for and deferring would only schedule a second one."""
    source = tmp_path / "downloads" / "big.safetensors"
    write_checkpoint(source)

    r = shelf_env.owner.post(f"{API}/model-files", json={"path": str(source)})
    assert r.status_code == 200, r.text
    row = shelf_env.server.hub.fetchone(
        "SELECT file_kind, sha256 FROM model WHERE id = ?", (r.json()["model_id"],)
    )
    assert row["file_kind"] == "checkpoint"
    assert row["sha256"] == hashlib.sha256(source.read_bytes()).hexdigest()


# --- Capabilities on the wire (#903) ----------------------------------------


def test_a_row_carries_every_feature_it_serves_not_just_the_first(shelf_env):
    """The contract the shelf's feature axis and capability filter are built on.

    `kind` keeps the primary label so every existing reader is unchanged, and
    `capabilities` carries the whole ordered set beside it - primary first, so
    the two agree rather than telling a reader two different stories.
    """
    server = shelf_env.server
    model_id = shelf_env.model_ids["alice.safetensors"]
    with server.hub.transaction() as conn:
        for capability in ("captioner", "detector"):
            conn.execute(
                "INSERT INTO model_capability (model_id, capability) VALUES (?, ?)",
                (model_id, capability),
            )

    r = shelf_env.owner.get(f"{API}/adapters")
    assert r.status_code == 200, r.text
    rows = {row["filename"]: row for row in r.json()["adapters"]}
    assert rows["alice.safetensors"]["capabilities"] == ["captioner", "detector"]
    assert rows["alice.safetensors"]["kind"] == "lora"
    # A row that declares none says so with an empty list, never a null: an
    # adapter's `kind` is an algorithm, which is not a capability.
    assert rows["bob.safetensors"]["capabilities"] == []


def test_the_detail_route_answers_with_the_same_set_as_the_list(shelf_env):
    """The two shapes cannot drift apart - the list is what the shelf renders
    and the detail route is what a client fetching one model reads."""
    server = shelf_env.server
    model_id = shelf_env.model_ids["alice.safetensors"]
    with server.hub.transaction() as conn:
        conn.execute(
            "INSERT INTO model_capability (model_id, capability) VALUES (?, 'search')",
            (model_id,),
        )

    listed = {
        row["filename"]: row
        for row in shelf_env.owner.get(f"{API}/adapters").json()["adapters"]
    }["alice.safetensors"]
    detail = shelf_env.owner.get(f"{API}/adapters/{listed['sha256']}")
    assert detail.status_code == 200, detail.text
    assert detail.json()["capabilities"] == listed["capabilities"] == ["search"]


# ===========================================================================
# GET /adapters/{sha256}/file - the shelf's one route that serves bytes
# ===========================================================================
#
# The route exists so a generator on another machine can *use* an adapter this
# one catalogues. `locations[].folder_path` is this host's path and means
# nothing over there, which is why "the client can just read the path" was
# never an answer.
#
# It is the only shelf read off the OWNER_ONLY tier - raw bytes out of a
# registered model folder is the ai-toolkit sample route's authority class - so
# both halves of LOCAL_OWNER_ONLY are asserted below, and the share-token
# direction matters more here than on the folder mutators: this is a **GET**,
# so the middleware's non-GET block says nothing about it and the gate's owner
# check is the only thing refusing. That is precisely the hole
# `test_share_tokens_never_reach_a_folder_mutator` warns a new GET on this tier
# can open, so it is asserted rather than assumed.

_FILE_ROUTE = ("GET", "/api/v1/adapters/{sha256}/file")


def _file_url(sha256: str) -> str:
    return f"{API}/adapters/{sha256}/file"


def _seeded_folder_at(server, path: str) -> None:
    """Repoint the seeded folder (id 1) at a real directory, and record the
    size and mtime of each of its files there, as a scan would."""
    with server.hub.transaction() as conn:
        conn.execute("UPDATE model_folder SET path = ? WHERE id = 1", (path,))
        rows = conn.execute(
            "SELECT model_id, relpath FROM model_file WHERE model_folder_id = 1"
        ).fetchall()
        for model_id, relpath in rows:
            file = os.path.join(path, relpath)
            if not os.path.isfile(file):
                continue
            status = os.stat(file)
            conn.execute(
                "UPDATE model SET file_size = ? WHERE id = ?",
                (status.st_size, model_id),
            )
            conn.execute(
                "UPDATE model_file SET file_mtime = ? "
                "WHERE model_folder_id = 1 AND relpath = ?",
                (status.st_mtime_ns, relpath),
            )


def _relpath_of(server, filename: str, relpath: str) -> None:
    with server.hub.transaction() as conn:
        conn.execute(
            "UPDATE model_file SET relpath = ? WHERE model_id = "
            "(SELECT id FROM model WHERE filename = ?)",
            (relpath, filename),
        )


def test_the_download_serves_the_bytes_the_named_hash_stands_for(shelf_env, tmp_path):
    """The whole point of the route, end to end against a real scan.

    Asserting the digest rather than the length is what makes this real: the
    caller addressed the file by content, and a route that served *a* file of
    the right size would pass a length check and hand a generator the wrong
    weights.
    """
    folder_id, folder_path = _register_folder_with_adapters(
        shelf_env, tmp_path, "downloadable", 1
    )
    _await_scan(shelf_env, folder_id)

    listed = [
        row
        for row in shelf_env.owner.get(f"{API}/adapters").json()["adapters"]
        if row["filename"] == "a0.safetensors"
    ]
    assert listed, "the scan registered nothing to download"
    sha = listed[0]["sha256"]

    r = shelf_env.owner.get(_file_url(sha))
    assert r.status_code == 200, r.text
    assert hashlib.sha256(r.content).hexdigest() == sha
    with open(os.path.join(folder_path, "a0.safetensors"), "rb") as handle:
        assert r.content == handle.read()


def test_the_bytes_are_served_as_an_attachment_and_never_as_a_document(
    shelf_env, tmp_path
):
    """`attachment` is what keeps these bytes from being rendered as a document
    on our own origin, and nosniff keeps a browser from guessing another type
    for them."""
    folder = tmp_path / "disp"
    folder.mkdir()
    write_adapter(folder / "alice.safetensors")
    _seeded_folder_at(shelf_env.server, str(folder))

    r = shelf_env.owner.get(_file_url(ADAPTER_WITH_BASE))
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "application/octet-stream"
    assert r.headers["content-disposition"].startswith("attachment")
    assert r.headers["x-content-type-options"] == "nosniff"


def test_a_hash_the_shelf_has_never_seen_is_404(shelf_env):
    r = shelf_env.owner.get(_file_url(_h("neverseen")))
    assert r.status_code == 404, r.text


def test_a_checkpoint_hash_is_not_downloadable_here(shelf_env):
    """Same refusal as the detail route beside it: the two blocks stay separate,
    and a 24 GB base model is not what this route is for."""
    r = shelf_env.owner.get(_file_url(CHECKPOINT_HASHED))
    assert r.status_code == 404, r.text
    assert "checkpoint" in r.text


def test_a_known_adapter_with_no_readable_copy_is_409_not_404(shelf_env):
    """The distinction the caller cannot make for itself.

    404 means "no such adapter" and tells a client to stop asking. This is the
    other case - the shelf knows the adapter and the drive is unplugged or the
    file was deleted - and it is worth a different code, because retrying later
    is the right move for exactly one of the two. The seeded folder points at
    `/models/loras`, which does not exist.
    """
    r = shelf_env.owner.get(_file_url(ADAPTER_WITH_BASE))
    assert r.status_code == 409, r.text


def test_a_copy_the_scan_marked_missing_is_never_served(shelf_env, tmp_path):
    """`present` is the whole filter, and it is load-bearing rather than
    decorative: a forgotten folder leaves its rows tombstoned rather than
    deleted, so serving on state alone would hand out bytes from a folder the
    owner un-registered."""
    folder = tmp_path / "stale"
    folder.mkdir()
    write_adapter(folder / "alice.safetensors")
    _seeded_folder_at(shelf_env.server, str(folder))

    # The file is right there and the row is the only thing that says otherwise.
    assert shelf_env.owner.get(_file_url(ADAPTER_WITH_BASE)).status_code == 200

    with shelf_env.server.hub.transaction() as conn:
        conn.execute("UPDATE model_file SET state = 'missing'")
    assert shelf_env.owner.get(_file_url(ADAPTER_WITH_BASE)).status_code == 409


def test_a_relpath_that_escapes_its_folder_is_refused_rather_than_served(
    shelf_env, tmp_path
):
    """Containment on a read, and the reason it is not paranoia.

    Neither half of the join is caller-supplied - `folder_path` is registered
    and `relpath` is the scanner's - so a `..` can only arrive from a faulty
    scan, a restored hub or a bug. But this route streams the result to the
    network, so that bug would be an arbitrary-file reader rather than a wrong
    row. The positive control in the same test is what proves the refusal is
    the containment check and not a broken fixture.
    """
    folder = tmp_path / "contained"
    folder.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    write_adapter(folder / "alice.safetensors")
    write_adapter(outside / "stolen.safetensors")
    secret = (outside / "stolen.safetensors").read_bytes()
    _seeded_folder_at(shelf_env.server, str(folder))

    _relpath_of(shelf_env.server, "alice.safetensors", "../outside/stolen.safetensors")
    r = shelf_env.owner.get(_file_url(ADAPTER_WITH_BASE))
    assert r.status_code == 409, r.text
    assert r.content != secret, "the route read a file outside the registered folder"

    _relpath_of(shelf_env.server, "alice.safetensors", "alice.safetensors")
    assert shelf_env.owner.get(_file_url(ADAPTER_WITH_BASE)).status_code == 200


def test_a_model_symlinked_into_the_folder_is_still_served(shelf_env, tmp_path):
    """Symlinking a large model into a models directory is ordinary practice.

    The containment is lexical first for exactly this reason: realpath-only
    containment would refuse every such file as an escape attempt, which is an
    over-block, and over-blocking is its own regression.
    """
    folder = tmp_path / "linked"
    folder.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    real = elsewhere / "real.safetensors"
    write_adapter(real)
    os.symlink(real, folder / "alice.safetensors")
    _seeded_folder_at(shelf_env.server, str(folder))

    r = shelf_env.owner.get(_file_url(ADAPTER_WITH_BASE))
    assert r.status_code == 200, r.text
    assert r.content == real.read_bytes()


def test_a_link_repointed_since_the_scan_is_not_served(shelf_env, tmp_path):
    """The scan recorded the file the link pointed at then. Pointed at another
    file since, the copy is refused rather than followed. The positive control
    first proves the refusal is the check and not the fixture."""
    folder = tmp_path / "linked"
    folder.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    write_adapter(elsewhere / "real.safetensors")
    other = elsewhere / "other.safetensors"
    other.write_bytes(b"not the file the scan recorded")
    link = folder / "alice.safetensors"
    os.symlink(elsewhere / "real.safetensors", link)
    _seeded_folder_at(shelf_env.server, str(folder))
    assert shelf_env.owner.get(_file_url(ADAPTER_WITH_BASE)).status_code == 200

    link.unlink()
    os.symlink(other, link)
    r = shelf_env.owner.get(_file_url(ADAPTER_WITH_BASE))
    assert r.status_code == 409, r.text
    assert r.content != other.read_bytes()


# ---- authorization: this route is on the §16.3 locality tier ---------------


def test_the_download_is_declared_local_owner_only(shelf_env):
    """§16.1: the declaration IS the enforcement, so pin the cell itself. It is
    deliberately not the OWNER_ONLY tier every other shelf read sits on."""
    assert _FILE_ROUTE in ROUTE_POLICIES, f"{_FILE_ROUTE} has no ROUTE_POLICIES entry"
    declared = ROUTE_POLICIES[_FILE_ROUTE]
    assert declared.policy is AccessPolicy.LOCAL_OWNER_ONLY, declared.policy
    assert declared.justification, (
        "LOCAL_OWNER_ONLY requires a justification; the gate boot-fails without one"
    )


def test_a_local_owner_downloads_from_loopback_lan_and_tailscale(shelf_env, tmp_path):
    """The positive half of the tier. The Tailscale case is the one that was a
    false deny before the scoped predicate, and it is the realistic deployment
    for this route: a generator on the owner's own network."""
    folder = tmp_path / "local"
    folder.mkdir()
    write_adapter(folder / "alice.safetensors")
    _seeded_folder_at(shelf_env.server, str(folder))

    for headers in ({}, _xff(LAN_IPV4), _xff("100.64.0.5")):
        r = shelf_env.owner.get(_file_url(ADAPTER_WITH_BASE), headers=headers)
        assert r.status_code == 200, (
            f"{headers or 'loopback'} was refused: {r.status_code} {r.text}"
        )


def test_a_remote_owner_is_refused_and_the_message_names_the_flag(shelf_env, tmp_path):
    folder = tmp_path / "remote"
    folder.mkdir()
    write_adapter(folder / "alice.safetensors")
    _seeded_folder_at(shelf_env.server, str(folder))

    r = shelf_env.owner.get(_file_url(ADAPTER_WITH_BASE), headers=_xff("8.8.8.8"))
    assert r.status_code == 403, r.text
    assert "allow_remote_host_ops" in r.text


def test_a_remote_owner_downloads_when_the_flag_is_set(shelf_env, tmp_path):
    """The flag is what separates this tier from the loopback red line. If it
    did nothing here the route would silently be on the stricter one."""
    folder = tmp_path / "flagged"
    folder.mkdir()
    write_adapter(folder / "alice.safetensors")
    _seeded_folder_at(shelf_env.server, str(folder))

    config = shelf_env.server.auth._server_config
    previous = config.get("allow_remote_host_ops")
    config["allow_remote_host_ops"] = True
    try:
        r = shelf_env.owner.get(_file_url(ADAPTER_WITH_BASE), headers=_xff("8.8.8.8"))
        assert r.status_code == 200, r.text
    finally:
        if previous is None:
            config.pop("allow_remote_host_ops", None)
        else:
            config["allow_remote_host_ops"] = previous


def test_no_share_token_can_download_a_model_file(shelf_env, tmp_path):
    """The direction that has to be asserted rather than reasoned about.

    `test_share_tokens_never_reach_a_folder_mutator` explains why its own
    refusals come from the auth middleware's non-GET rule, and warns in as many
    words that a **GET** added to this tier without a `READ_BLOCKED_GET_PATHS`
    entry is a real hole that turns nothing red. This route is that GET, and its
    path is templated, so that frozenset - which matches literal paths - could
    not cover it even if one were added. So the gate's owner check is the only
    thing standing here, and this is the test that says whether it holds.

    Both share-token shapes, each with a live-credential control in front of it,
    against a file that genuinely serves 200 for the owner in the same test.
    """
    folder = tmp_path / "shared"
    folder.mkdir()
    write_adapter(folder / "alice.safetensors")
    _seeded_folder_at(shelf_env.server, str(folder))
    weights = (folder / "alice.safetensors").read_bytes()
    url = _file_url(ADAPTER_WITH_BASE)
    assert shelf_env.owner.get(url).status_code == 200, (
        "the owner cannot download it either; the refusals below would prove nothing"
    )
    assert_real_route(shelf_env.server.api, "GET", url)

    scoped = mint_read_token(
        shelf_env.owner,
        "adapter download probe",
        resource_type="character",
        resource_id=shelf_env.character_id,
    )
    unscoped = mint_read_token(shelf_env.owner, "adapter download global read")
    for name, token in (("resource-scoped", scoped), ("unscoped READ", unscoped)):
        client = bearer_client(shelf_env.server, token)
        assert client.get(f"{API}/pictures").status_code == 200, (
            f"the {name} token is dead; the refusal below would prove nothing"
        )
        r = client.get(url)
        assert r.status_code == 403, (
            f"a {name} share token downloaded a model file: {r.status_code} {r.text}"
        )
        assert r.content != weights, "the file's bytes were served anyway"


def test_an_unauthenticated_caller_cannot_download(shelf_env, tmp_path):
    folder = tmp_path / "anon"
    folder.mkdir()
    write_adapter(folder / "alice.safetensors")
    _seeded_folder_at(shelf_env.server, str(folder))

    anon = TestClient(shelf_env.server.api)
    assert anon.get(_file_url(ADAPTER_WITH_BASE)).status_code == 401


# ===========================================================================
# Delete from disk (#933) - the shelf's one destructive verb
# ===========================================================================
#
# `POST /model-files/delete` is the only shelf route that destroys the owner's
# bytes, so the tests below are mostly about what it REFUSES. The trash is
# faked rather than real: a CI runner has no desktop trash, and what is under
# test is which path is handed to it and in what order, not whether
# `send2trash` works. The permanent half unlinks for real, because that one has
# nothing to fake.

_DELETE_ROUTE = ("POST", f"{API}/model-files/delete", {"json": {"ids": [1]}})


@pytest.fixture
def real_files(shelf_env, tmp_path):
    """The seeded folder (id 1, `user`), pointed at a directory that exists.

    The seed writes `present` rows against `/models/loras`, which is nobody's
    real path. Delete is the one verb that has to find the file, so it gets a
    real directory with the two adapters it names actually in it.
    """
    folder = tmp_path / "loras"
    folder.mkdir()
    for filename in ("alice.safetensors", "bob.safetensors"):
        write_adapter(folder / filename)
    _seeded_folder_at(shelf_env.server, str(folder))
    return folder


@pytest.fixture
def fake_trash(monkeypatch, tmp_path):
    """A trash we can look inside, standing in for the OS one."""
    bin_dir = tmp_path / "trash"
    bin_dir.mkdir()

    def send(path):
        os.replace(path, bin_dir / os.path.basename(path))

    monkeypatch.setattr(model_files_routes, "send2trash", send)
    return bin_dir


def _delete(shelf_env, ids, **body):
    return shelf_env.owner.post(f"{API}/model-files/delete", json={"ids": ids, **body})


def test_delete_moves_the_file_to_the_trash_and_takes_the_row_with_it(
    shelf_env, real_files, fake_trash
):
    """The default gesture: the bytes go where the OS can give them back, and
    the shelf stops naming them."""
    alice = shelf_env.model_ids["alice.safetensors"]

    r = _delete(shelf_env, [alice])
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["deleted"] == [alice]
    assert body["files_removed"] == 1
    assert body["permanent"] is False
    assert body["refused"] == []
    # Where the bytes went comes from the machine they are ON, not from the
    # browser that asked.
    assert body["trash_name"] == ("Recycle Bin" if sys.platform == "win32" else "Trash")

    assert not (real_files / "alice.safetensors").exists()
    assert (fake_trash / "alice.safetensors").exists(), "the file was not trashed"
    assert (real_files / "bob.safetensors").exists(), "an unnamed file was deleted"
    assert (
        shelf_env.server.hub.fetchone("SELECT id FROM model WHERE id = ?", (alice,))
        is None
    )
    assert (
        shelf_env.server.hub.fetchone(
            "SELECT model_id FROM model_file WHERE model_id = ?", (alice,)
        )
        is None
    ), "the location rows outlived the model they point at"


@pytest.mark.parametrize("permanent", [False, True], ids=["trash", "permanent"])
def test_delete_takes_a_directory_of_nothing_but_previews_with_the_model(
    shelf_env, real_files, fake_trash, permanent
):
    """The lifecycle the import opens and a move carries has to close here.

    A delete that skipped `<stem>_samples/` would leave a directory no route
    lists and no rescan registers - and, worse, one that then refuses the
    owner's **whole** re-import of that run, with the remedy only available
    outside the app. Both gestures, because the trash path and the unlink path
    remove it by different calls.
    """
    alice = shelf_env.model_ids["alice.safetensors"]
    samples = real_files / "alice_samples"
    samples.mkdir()
    (samples / "1712345678901__000000500_0.jpg").write_bytes(b"\xff\xd8\xff")
    (samples / "1712345678901__000000500_1.jpg").write_bytes(b"\xff\xd8\xff")
    bystander = real_files / "bob_samples"
    bystander.mkdir()
    (bystander / "1712345678901__000000500_0.jpg").write_bytes(b"\xff\xd8\xff")

    r = _delete(shelf_env, [alice], permanent=permanent)
    assert r.status_code == 200, r.text
    assert r.json()["deleted"] == [alice]

    assert not samples.exists(), "the previews were orphaned in the folder"
    assert bystander.exists(), "another model's previews were deleted"
    assert (bystander / "1712345678901__000000500_0.jpg").exists()


@pytest.mark.parametrize("permanent", [False, True], ids=["trash", "permanent"])
def test_delete_never_touches_a_directory_pixlstash_did_not_write(
    shelf_env, real_files, fake_trash, permanent
):
    """**The one that matters.** The directory name is derived by string
    manipulation and recorded nowhere, so "there is a folder called
    `<stem>_samples` beside the file" is a guess about who made it. What settles
    it is what is inside: ai-toolkit names every preview
    `<timestamp>__<step>_<index>`, so one file that is not shaped like that
    means the directory is the owner's and the model does not take it.

    An owner who keeps favourite generations in `alice_samples/` beside a model
    is doing the natural thing, and on `permanent=true` this route would `rmtree`
    it with no trash and no undo. The importer refuses the mirror image of the
    same guess - it will not merge into a directory "they may have put there
    themselves" - so without this the two halves of one PR contradict each other.

    Deliberately **not** keyed on `provenance`: that is a fact about the model's
    *content*, one value shared by every copy of it, while the risk is per
    *copy*. A trained model with a second copy a rescan registered elsewhere
    would have taken that folder's contents with it.
    """
    alice = shelf_env.model_ids["alice.safetensors"]
    mine = real_files / "alice_samples"
    mine.mkdir()
    # One file that is not a trainer preview is all it takes.
    (mine / "1712345678901__000000500_0.jpg").write_bytes(b"\xff\xd8\xff")
    (mine / "my-favourite-render.jpg").write_bytes(b"\xff\xd8\xff")

    r = _delete(shelf_env, [alice], permanent=permanent)
    assert r.status_code == 200, r.text
    assert r.json()["deleted"] == [alice]

    assert not (real_files / "alice.safetensors").exists(), "the file was not deleted"
    assert (mine / "my-favourite-render.jpg").exists(), (
        "a directory the owner made was destroyed with the model beside it"
    )
    assert (mine / "1712345678901__000000500_0.jpg").exists(), (
        "the previews were removed one by one out of a directory kept whole"
    )


@pytest.mark.parametrize("permanent", [False, True], ids=["trash", "permanent"])
def test_a_symlinked_previews_directory_is_left_alone(
    shelf_env, real_files, fake_trash, tmp_path, permanent
):
    """`os.path.isdir` follows the link, so without an explicit check what
    happens is decided by which branch runs - `rmtree` refuses a symlinked root,
    `send2trash` moves the link. Neither is promised by either function, and an
    `ignore_errors=True` added later would turn the first into a deletion
    somewhere else entirely.

    **The trash case is the one that proves the guard**, and the first version
    of this test omitted it and therefore proved nothing: `rmtree` refuses a
    symlinked root on its own, so the permanent branch stays green with the
    guard mutated out - an adversarial pass demonstrated exactly that.
    `send2trash` has no such scruple, it moves the link, so only this
    parametrisation goes red when the guard goes.
    """
    alice = shelf_env.model_ids["alice.safetensors"]
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    # Trainer-shaped, so it is not the contents check sparing this - the link is.
    (elsewhere / "1712345678901__000000500_0.jpg").write_bytes(b"\xff\xd8\xff")
    (real_files / "alice_samples").symlink_to(elsewhere, target_is_directory=True)

    r = _delete(shelf_env, [alice], permanent=permanent)
    assert r.status_code == 200, r.text
    assert r.json()["deleted"] == [alice]
    assert (elsewhere / "1712345678901__000000500_0.jpg").exists(), (
        "the removal followed the link out of the registered folder"
    )
    assert (real_files / "alice_samples").is_symlink(), "the link itself was removed"


def test_previews_that_will_not_delete_do_not_fail_the_deletion(
    shelf_env, real_files, fake_trash, monkeypatch
):
    """Non-fatal, unlike the file itself: the weights are what was asked for.

    Turning "the previews are stuck" into a refused deletion would leave the
    model on the shelf naming a file that is already gone.
    """
    alice = shelf_env.model_ids["alice.safetensors"]
    samples = real_files / "alice_samples"
    samples.mkdir()
    (samples / "a.jpg").write_bytes(b"\xff\xd8\xff")

    real_send = model_files_routes.send2trash

    def refuse_the_directory(path):
        if os.path.isdir(path):
            raise OSError("the previews directory is locked")
        return real_send(path)

    monkeypatch.setattr(model_files_routes, "send2trash", refuse_the_directory)

    r = _delete(shelf_env, [alice])
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["deleted"] == [alice], "a stuck previews directory failed the delete"
    assert body["refused"] == []
    assert not (real_files / "alice.safetensors").exists()
    assert samples.exists(), "the fixture did not exercise the failure it meant to"


def test_a_permanent_delete_unlinks_the_file_rather_than_trashing_it(
    shelf_env, real_files, monkeypatch
):
    """Shift+Delete, the file-manager gesture. Nothing gets these bytes back, so
    the trash must not be reached at all."""
    alice = shelf_env.model_ids["alice.safetensors"]
    monkeypatch.setattr(
        model_files_routes,
        "send2trash",
        lambda path: pytest.fail(f"a permanent delete went to the trash: {path}"),
    )

    r = _delete(shelf_env, [alice], permanent=True)
    assert r.status_code == 200, r.text
    assert r.json()["deleted"] == [alice]
    assert r.json()["permanent"] is True
    assert not (real_files / "alice.safetensors").exists()


def test_delete_refuses_a_model_pixlstash_downloaded_for_itself(
    shelf_env, real_files, fake_trash
):
    """An engine is declared again on every start, so deleting one removes a file
    that comes straight back - after the feature that needed it has broken."""
    engine = _declare_engine(shelf_env)

    r = _delete(shelf_env, [engine])
    assert r.status_code == 200, r.text
    assert r.json()["deleted"] == []
    assert r.json()["refused"] == [{"id": engine, "reason": "is_a_builtin_engine"}]
    assert _model_row(shelf_env, engine)["file_kind"] == "engine"


def test_delete_refuses_a_copy_in_a_folder_that_is_not_the_owners(
    shelf_env, real_files, fake_trash, tmp_path
):
    """The HuggingFace cache is a symlink store shared with every other tool on
    the machine, and the InsightFace packs are PixlStash's. The shelf lists them
    so the owner can see what they cost, not so it can unlink them."""
    cache = tmp_path / "hf-cache"
    cache.mkdir()
    write_adapter(cache / "shared.safetensors")
    alice = shelf_env.model_ids["alice.safetensors"]
    with shelf_env.server.hub.transaction() as conn:
        conn.execute(
            "INSERT INTO model_folder (id, path, kind, owner, movable, created_at) "
            "VALUES (7, ?, 'foreign', 'huggingface', 'fixed', "
            "'2026-08-16T00:00:00Z')",
            (str(cache),),
        )
        # One model, two copies: one the owner's, one in the cache. Half-deleting
        # it would unlink the owner's copy and leave the row the shelf shows.
        conn.execute(
            "INSERT INTO model_file (model_id, model_folder_id, relpath, state, "
            "seen_at) VALUES (?, 7, 'shared.safetensors', 'present', "
            "'2026-08-16T00:00:00Z')",
            (alice,),
        )

    r = _delete(shelf_env, [alice])
    assert r.status_code == 200, r.text
    assert r.json()["refused"] == [{"id": alice, "reason": "not_a_user_folder"}]
    assert (real_files / "alice.safetensors").exists(), "the owner's copy went anyway"
    assert (cache / "shared.safetensors").exists(), "a file in the cache was unlinked"
    assert list(fake_trash.iterdir()) == []


def test_delete_takes_a_leftover_out_of_the_folder_we_download_into(
    shelf_env, fake_trash, tmp_path, monkeypatch
):
    """The other side of that line, and the reason #927 declared these rows.

    PixlStash's download folder is `foreign` exactly as the HuggingFace cache
    is, so the kind cannot separate them and the path does. What protects the
    ENGINES in it is being engines; a file we merely found beside them is the
    owner's, and Forget will not touch it while it is still on the disk."""
    root = tmp_path / "data"
    downloads = root / "downloaded_models"
    downloads.mkdir(parents=True)
    write_adapter(downloads / "best.pt")
    monkeypatch.setattr(builtin_models, "_pixlstash_data_dir", lambda: str(root))

    with shelf_env.server.hub.transaction() as conn:
        conn.execute(
            "INSERT INTO model_folder (id, path, kind, owner, movable, created_at) "
            "VALUES (8, ?, 'foreign', 'pixlstash', 'root_only', "
            "'2026-08-16T00:00:00Z')",
            (str(downloads),),
        )
        cursor = conn.execute(
            "INSERT INTO model (file_kind, filename, provenance, file_size, "
            "created_at) VALUES ('unknown', 'best.pt', 'builtin', 99, "
            "'2026-08-16T00:00:00Z')"
        )
        leftover = int(cursor.lastrowid)
        conn.execute(
            "INSERT INTO model_file (model_id, model_folder_id, relpath, state, "
            "seen_at) VALUES (?, 8, 'best.pt', 'present', '2026-08-16T00:00:00Z')",
            (leftover,),
        )

    r = _delete(shelf_env, [leftover])
    assert r.status_code == 200, r.text
    assert r.json()["deleted"] == [leftover]
    assert not (downloads / "best.pt").exists()
    assert (fake_trash / "best.pt").exists()
    assert (
        shelf_env.server.hub.fetchone("SELECT id FROM model WHERE id = ?", (leftover,))
        is None
    )


def test_delete_still_refuses_an_engine_in_that_same_folder(
    shelf_env, fake_trash, tmp_path, monkeypatch
):
    """The leftover above and the tagger beside it sit in one folder, so the
    folder cannot be what decides this: an engine is refused for being ours, and
    deleting one would remove a file PixlStash re-downloads."""
    root = tmp_path / "data"
    downloads = root / "downloaded_models"
    downloads.mkdir(parents=True)
    write_adapter(downloads / "tagger.safetensors")
    monkeypatch.setattr(builtin_models, "_pixlstash_data_dir", lambda: str(root))

    engine = _declare_engine(shelf_env)
    with shelf_env.server.hub.transaction() as conn:
        conn.execute("UPDATE model_folder SET path = ? WHERE id = 9", (str(downloads),))

    r = _delete(shelf_env, [engine])
    assert r.status_code == 200, r.text
    assert r.json()["refused"] == [{"id": engine, "reason": "is_a_builtin_engine"}]
    assert (downloads / "tagger.safetensors").exists()
    assert list(fake_trash.iterdir()) == []


def test_delete_refuses_a_model_on_a_drive_we_could_not_look_at(
    shelf_env, real_files, fake_trash
):
    """The one that matters. `unreachable` is "we could not look" - an unplugged
    NAS - and deleting the row would leave those bytes orphaned with nothing on
    the shelf naming them."""
    alice = shelf_env.model_ids["alice.safetensors"]
    _set_states(shelf_env, alice, "unreachable")

    r = _delete(shelf_env, [alice])
    assert r.status_code == 200, r.text
    assert r.json()["refused"] == [{"id": alice, "reason": "unreachable_copy"}]
    assert _model_row(shelf_env, alice)["display_name"] == "Alice"
    assert (real_files / "alice.safetensors").exists()


def test_a_model_whose_file_is_already_gone_is_simply_dropped(
    shelf_env, real_files, fake_trash
):
    """`missing` is a fact: the folder was readable and the file was not in it.
    There is nothing to unlink and the row is exactly what the owner asked to be
    rid of."""
    alice = shelf_env.model_ids["alice.safetensors"]
    _set_states(shelf_env, alice, "missing")
    os.remove(real_files / "alice.safetensors")

    r = _delete(shelf_env, [alice])
    assert r.status_code == 200, r.text
    assert r.json()["deleted"] == [alice]
    assert r.json()["files_removed"] == 0
    assert (
        shelf_env.server.hub.fetchone("SELECT id FROM model WHERE id = ?", (alice,))
        is None
    )


def test_a_mixed_selection_deletes_what_it_can_and_reports_the_rest(
    shelf_env, real_files, fake_trash
):
    """Reported, not raised: the selection was made against a list that may be
    seconds old, and failing the whole call because one row moved would be the
    wrong answer to good news."""
    alice = shelf_env.model_ids["alice.safetensors"]
    engine = _declare_engine(shelf_env)

    r = _delete(shelf_env, [alice, engine, 999_999])
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["deleted"] == [alice]
    assert body["refused"] == [
        {"id": engine, "reason": "is_a_builtin_engine"},
        {"id": 999_999, "reason": "no_such_model"},
    ]
    assert (fake_trash / "alice.safetensors").exists()


def test_no_trash_on_this_machine_is_a_refusal_not_a_quiet_permanent_delete(
    shelf_env, real_files, monkeypatch
):
    """A server in a container has nowhere to put a trashed file. The one thing
    that must not happen then is the unlink the owner did not ask for."""
    alice = shelf_env.model_ids["alice.safetensors"]

    def refuse(path):
        raise model_files_routes.TrashPermissionError(path)

    monkeypatch.setattr(model_files_routes, "send2trash", refuse)

    r = _delete(shelf_env, [alice])
    assert r.status_code == 200, r.text
    assert r.json()["deleted"] == []
    assert r.json()["refused"] == [{"id": alice, "reason": "trash_unavailable"}]
    assert (real_files / "alice.safetensors").exists(), "it was deleted anyway"
    assert _model_row(shelf_env, alice)["display_name"] == "Alice"


def test_a_failed_unlink_keeps_the_rows_that_still_name_the_file(
    shelf_env, real_files, monkeypatch
):
    """Bytes first, rows second. A row dropped for a file that is still there is
    a file nothing on the shelf can ever see again."""
    alice = shelf_env.model_ids["alice.safetensors"]

    def refuse(path):
        raise PermissionError(13, "read-only file system", path)

    monkeypatch.setattr(model_files_routes, "send2trash", refuse)

    r = _delete(shelf_env, [alice])
    assert r.status_code == 200, r.text
    assert r.json()["refused"] == [{"id": alice, "reason": "delete_failed"}]
    assert _model_row(shelf_env, alice)["display_name"] == "Alice"
    assert (
        shelf_env.server.hub.fetchone(
            "SELECT model_id FROM model_file WHERE model_id = ?", (alice,)
        )
        is not None
    )


def test_a_relpath_that_escapes_its_folder_is_refused_not_unlinked(
    shelf_env, real_files, fake_trash, tmp_path
):
    """A row naming a path outside its registered folder is a broken row, never a
    request to delete somebody's file elsewhere on the disk."""
    outsider = tmp_path / "not-on-the-shelf.safetensors"
    write_adapter(outsider)
    alice = shelf_env.model_ids["alice.safetensors"]
    _relpath_of(shelf_env.server, "alice.safetensors", f"../{outsider.name}")

    r = _delete(shelf_env, [alice])
    assert r.status_code == 200, r.text
    assert r.json()["refused"] == [{"id": alice, "reason": "escapes_its_folder"}]
    assert outsider.exists(), "a file outside the registered folder was deleted"
    assert list(fake_trash.iterdir()) == []


def test_delete_takes_the_same_job_slot_as_a_move_and_an_import(
    shelf_env, real_files, fake_trash
):
    """One shelf I/O slot machine-wide: a move copying into the folder this is
    emptying would race the unlink for the row it is repointing."""
    alice = shelf_env.model_ids["alice.safetensors"]
    assert SHELF_IO_LOCK.acquire(blocking=False), "the slot was left held"
    try:
        r = _delete(shelf_env, [alice])
        assert r.status_code == 409, r.text
        assert (real_files / "alice.safetensors").exists()
    finally:
        SHELF_IO_LOCK.release()

    # Positive control: with the slot free, the same delete is accepted.
    assert _delete(shelf_env, [alice]).status_code == 200


def test_the_delete_route_is_declared_local_owner_only():
    declared = ROUTE_POLICIES.get(("POST", "/api/v1/model-files/delete"))
    assert declared is not None, (
        "(POST, /api/v1/model-files/delete) has no ROUTE_POLICIES entry"
    )
    assert declared.policy is AccessPolicy.LOCAL_OWNER_ONLY, (
        f"POST /model-files/delete declares {declared.policy}, not LOCAL_OWNER_ONLY"
    )
    assert declared.justification, (
        "POST /model-files/delete is on the tier with no reason"
    )


def test_delete_refuses_every_share_token(shelf_env, real_files, fake_trash):
    method, path, kwargs = _DELETE_ROUTE
    alice = shelf_env.model_ids["alice.safetensors"]
    kwargs = {"json": {"ids": [alice]}}
    for description, restriction in (
        ("delete scoped probe", {"resource_type": "character", "resource_id": 1}),
        ("delete unscoped probe", {}),
    ):
        token = mint_read_token(shelf_env.owner, description, **restriction)
        client = bearer_client(shelf_env.server, token)
        assert client.get(f"{API}/pictures").status_code == 200, (
            f"{description} is dead; the refusal below would prove nothing"
        )
        assert_real_route(shelf_env.server.api, method, path)
        r = client.request(method, path, **kwargs)
        assert r.status_code == 403, (
            f"a share token deleted model files: {r.status_code} {r.text}"
        )
    assert (real_files / "alice.safetensors").exists(), "a refused call still deleted"
    # Positive control: the owner is not blocked on the same call.
    assert shelf_env.owner.request(method, path, **kwargs).status_code == 200


def test_a_symlinked_model_loses_the_link_and_not_the_file_it_points_at(
    shelf_env, real_files, fake_trash, tmp_path
):
    """A symlinked model is ordinary practice on this shelf - the download route
    serves one - so deleting one has to behave like a file manager: the name the
    shelf catalogues goes, and the bytes it points at are somebody else's."""
    target = tmp_path / "real-weights.safetensors"
    write_adapter(target)
    link = real_files / "linked.safetensors"
    os.symlink(target, link)
    alice = shelf_env.model_ids["alice.safetensors"]
    _relpath_of(shelf_env.server, "alice.safetensors", "linked.safetensors")

    r = _delete(shelf_env, [alice])
    assert r.status_code == 200, r.text
    assert r.json()["deleted"] == [alice]
    assert not os.path.lexists(link), "the link the shelf catalogued is still there"
    assert target.exists(), (
        "the file the link pointed at was deleted; only the link is ours to remove"
    )


def test_a_copy_that_fails_after_another_one_went_says_so(
    shelf_env, real_files, monkeypatch, tmp_path
):
    """The one refusal that has already destroyed something.

    Reporting `delete_failed` here would tell the reader nothing happened while
    one of the model's copies was in fact gone, which is the worst sentence this
    route could produce.
    """
    spare = tmp_path / "spare"
    spare.mkdir()
    write_adapter(spare / "alice.safetensors")
    alice = shelf_env.model_ids["alice.safetensors"]
    with shelf_env.server.hub.transaction() as conn:
        conn.execute(
            "INSERT INTO model_folder (id, path, kind, movable, created_at) "
            "VALUES (5, ?, 'user', 'per_item', '2026-08-16T00:00:00Z')",
            (str(spare),),
        )
        conn.execute(
            "INSERT INTO model_file (model_id, model_folder_id, relpath, state, "
            "seen_at) VALUES (?, 5, 'alice.safetensors', 'present', "
            "'2026-08-16T00:00:00Z')",
            (alice,),
        )

    removed = []

    def one_then_fail(path):
        if removed:
            raise PermissionError(13, "read-only file system", path)
        removed.append(path)
        os.remove(path)

    monkeypatch.setattr(model_files_routes, "send2trash", one_then_fail)

    r = _delete(shelf_env, [alice])
    assert r.status_code == 200, r.text
    assert r.json()["deleted"] == []
    assert r.json()["files_removed"] == 1
    assert r.json()["refused"] == [{"id": alice, "reason": "partly_deleted"}]
    # The rows stay, so the shelf still names the copy that did not go.
    assert _model_row(shelf_env, alice)["display_name"] == "Alice"
    assert (
        shelf_env.server.hub.fetchone(
            "SELECT model_id FROM model_file WHERE model_id = ?", (alice,)
        )
        is not None
    )


def test_a_copy_registered_while_the_files_went_keeps_its_model_alive(
    shelf_env, real_files, fake_trash, tmp_path
):
    """The other half of the window the plan cannot hold a transaction across.

    A scan can register a copy between the gate and the purge - the unlink is
    disk I/O and cannot run under the hub's write lock. Purging the model row
    anyway would leave a file on disk that nothing on the shelf names, which is
    the one thing the tombstone design forbids.
    """
    spare = tmp_path / "reappeared"
    spare.mkdir()
    write_adapter(spare / "alice.safetensors")
    alice = shelf_env.model_ids["alice.safetensors"]
    original = model_files_routes._plan_deletions

    def plan_then_register(hub, ids):
        planned = original(hub, ids)
        with hub.transaction() as conn:
            conn.execute(
                "INSERT INTO model_folder (id, path, kind, movable, created_at) "
                "VALUES (6, ?, 'user', 'per_item', '2026-08-16T00:00:00Z')",
                (str(spare),),
            )
            conn.execute(
                "INSERT INTO model_file (model_id, model_folder_id, relpath, "
                "state, seen_at) VALUES (?, 6, 'alice.safetensors', 'present', "
                "'2026-08-16T00:00:00Z')",
                (alice,),
            )
        return planned

    model_files_routes._plan_deletions = plan_then_register
    try:
        r = _delete(shelf_env, [alice])
    finally:
        model_files_routes._plan_deletions = original

    assert r.status_code == 200, r.text
    assert not (real_files / "alice.safetensors").exists(), "the planned copy stayed"
    assert _model_row(shelf_env, alice)["display_name"] == "Alice", (
        "the model row was purged while a registered copy was still on disk"
    )
    assert (spare / "alice.safetensors").exists()


@pytest.fixture
def os_trash(monkeypatch, tmp_path):
    """send2trash's real freedesktop trash, kept under tmp_path, so the undo
    has a real `.trashinfo` record to find the file by."""
    if sys.platform in ("win32", "darwin"):
        pytest.skip("freedesktop trash only")
    from send2trash import plat_other  # imports os.getuid: not on Windows

    data_home = tmp_path / "share"
    monkeypatch.setattr(plat_other, "XDG_DATA_HOME", os.fsencode(data_home))
    monkeypatch.setattr(plat_other, "HOMETRASH_B", os.fsencode(data_home / "Trash"))
    monkeypatch.setattr(plat_other, "get_dev", lambda path: 0)
    monkeypatch.setattr(model_files_routes, "send2trash", plat_other.send2trash)
    return data_home / "Trash"


def test_undo_puts_a_trashed_model_back_under_the_same_id(
    shelf_env, real_files, os_trash
):
    """Undo brings the file out of the trash and the row back as it was, so a
    Redo is the same delete again; the token is spent by its undo."""
    alice = shelf_env.model_ids["alice.safetensors"]
    with shelf_env.server.hub.transaction() as conn:
        conn.execute(
            "UPDATE model SET display_name = 'Alice v2' WHERE id = ?", (alice,)
        )

    body = _delete(shelf_env, [alice]).json()
    assert body["deleted"] == [alice]
    token = body["undo_token"]
    assert token

    r = shelf_env.owner.post(f"{API}/model-files/delete/undo", json={"token": token})
    assert r.status_code == 200, r.text
    assert r.json() == {"restored": [alice], "partly_restored": [], "refused": []}
    assert (real_files / "alice.safetensors").exists(), "the file stayed trashed"
    assert list((os_trash / "info").iterdir()) == []
    row = shelf_env.server.hub.fetchone(
        "SELECT display_name FROM model WHERE id = ?", (alice,)
    )
    assert row is not None and row["display_name"] == "Alice v2"
    assert shelf_env.server.hub.fetchone(
        "SELECT 1 FROM model_file WHERE model_id = ?", (alice,)
    ), "the model came back without its copy"

    again = shelf_env.owner.post(
        f"{API}/model-files/delete/undo", json={"token": token}
    )
    assert again.status_code == 404

    # Redo: the same delete, the same id.
    assert _delete(shelf_env, [alice]).json()["deleted"] == [alice]


def test_undo_of_an_emptied_trash_leaves_the_model_deleted(
    shelf_env, real_files, os_trash
):
    alice = shelf_env.model_ids["alice.safetensors"]
    token = _delete(shelf_env, [alice]).json()["undo_token"]
    for sub in ("files", "info"):
        for entry in (os_trash / sub).iterdir():
            entry.unlink()

    r = shelf_env.owner.post(f"{API}/model-files/delete/undo", json={"token": token})
    assert r.status_code == 200, r.text
    assert r.json() == {
        "restored": [],
        "partly_restored": [],
        "refused": [{"id": alice, "reason": "not_in_trash"}],
    }
    assert (
        shelf_env.server.hub.fetchone("SELECT id FROM model WHERE id = ?", (alice,))
        is None
    ), "a row came back naming a file that is not there"


def test_undo_is_declared_local_owner_only_and_refuses_every_share_token(
    shelf_env, real_files, os_trash
):
    """The undo writes the same folders the delete emptied, so the same tier;
    a share token is refused, and the owner's token still undoes."""
    declared = ROUTE_POLICIES.get(("POST", "/api/v1/model-files/delete/undo"))
    assert declared is not None and declared.justification
    assert declared.policy is AccessPolicy.LOCAL_OWNER_ONLY
    alice = shelf_env.model_ids["alice.safetensors"]
    token = _delete(shelf_env, [alice]).json()["undo_token"]
    path = f"{API}/model-files/delete/undo"
    for description, restriction in (
        ("undo scoped probe", {"resource_type": "character", "resource_id": 1}),
        ("undo unscoped probe", {}),
    ):
        client = bearer_client(
            shelf_env.server,
            mint_read_token(shelf_env.owner, description, **restriction),
        )
        assert client.get(f"{API}/pictures").status_code == 200, description
        assert_real_route(shelf_env.server.api, "POST", path)
        r = client.post(path, json={"token": token})
        assert r.status_code == 403, f"{description}: {r.status_code} {r.text}"
    assert not (real_files / "alice.safetensors").exists(), "a refused undo restored"
    # Positive control: the token was not spent by the refusals.
    r = shelf_env.owner.post(path, json={"token": token})
    assert r.status_code == 200 and r.json()["restored"] == [alice], r.text


def test_a_refused_undo_leaves_the_previews_in_the_trash(
    shelf_env, real_files, os_trash
):
    """Previews come back only beside a copy that did: a refused model must
    not leave them orphaned in the folder."""
    alice = shelf_env.model_ids["alice.safetensors"]
    samples = real_files / "alice_samples"
    samples.mkdir()
    (samples / "1712345678901__000000500_0.jpg").write_bytes(b"\xff\xd8\xff")
    token = _delete(shelf_env, [alice]).json()["undo_token"]
    assert not samples.exists()
    (os_trash / "files" / "alice.safetensors").unlink()

    r = shelf_env.owner.post(f"{API}/model-files/delete/undo", json={"token": token})
    assert r.json()["refused"] == [{"id": alice, "reason": "not_in_trash"}]
    assert not samples.exists(), "a refused model's previews came back alone"
    assert (os_trash / "files" / "alice_samples").exists()


def test_a_permanent_delete_offers_no_undo(shelf_env, real_files, fake_trash):
    alice = shelf_env.model_ids["alice.safetensors"]
    body = _delete(shelf_env, [alice], permanent=True).json()
    assert body["deleted"] == [alice]
    assert body["undo_token"] is None


# ===========================================================================
# Open in file manager (#933) - the shelf's one host-shell verb
# ===========================================================================
#
# `POST /models/{model_id}/open-location` changes nothing, which is exactly why
# its tests are about the gate and the refusals rather than about an effect:
# what it does is hand a path to the machine's own desktop, and a test that let
# that spawn run would open a file manager window on whoever's box the suite is
# running on. So the opener is stubbed everywhere below and what is asserted is
# WHICH path reaches it, and when it is not reached at all.

_OPEN_ROUTE = ("POST", "/api/v1/models/{model_id}/open-location")


@pytest.fixture
def opener(monkeypatch):
    """The host spawn, replaced by a list of the paths it was asked to show."""
    opened: list[str] = []

    def fake(path):
        opened.append(path)
        return True

    monkeypatch.setattr(model_shelf_routes, "show_in_file_manager", fake)
    return opened


def _open_location(shelf_env, model_id):
    return shelf_env.owner.post(f"{API}/models/{model_id}/open-location")


def test_open_location_shows_the_model_file_selected(shelf_env, real_files, opener):
    """The present copy's file, not its folder: the file manager selects it,
    and a model folder can hold hundreds of files (#4383)."""
    alice = shelf_env.model_ids["alice.safetensors"]

    r = _open_location(shelf_env, alice)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "ok"
    assert opener == [str(real_files / "alice.safetensors")], opener


def test_open_location_refuses_a_model_with_no_readable_copy(
    shelf_env, opener, tmp_path
):
    """409, not 404: the shelf row is real and the bytes are not.

    The folder is repointed at a directory that is *known* not to exist rather
    than relying on the seed's `/models/loras`: an ML box or a container may
    well have `/models` mounted, and this assertion would then be measuring the
    host's disk instead of the route.
    """
    _seeded_folder_at(shelf_env.server, str(tmp_path / "never-registered"))
    alice = shelf_env.model_ids["alice.safetensors"]

    r = _open_location(shelf_env, alice)
    assert r.status_code == 409, r.text
    assert opener == [], "a folder that is not there was handed to the desktop"


def test_open_location_404s_a_model_that_is_not_on_the_shelf(shelf_env, opener):
    r = _open_location(shelf_env, 999999)
    assert r.status_code == 404, r.text
    assert opener == []


def test_a_host_with_no_file_manager_says_so_rather_than_answering_ok(
    shelf_env, real_files, monkeypatch
):
    """A headless or containerised server has nothing to open. The click has no
    visible result either way, so a 200 there would be indistinguishable from
    success and the reader would press it again."""
    monkeypatch.setattr(model_shelf_routes, "show_in_file_manager", lambda path: False)
    alice = shelf_env.model_ids["alice.safetensors"]

    r = _open_location(shelf_env, alice)
    assert r.status_code == 500, r.text


def test_the_open_location_route_is_declared_loopback_owner_only():
    """The red line is a declaration, not a check in the handler: the route
    spawns a process on the host's desktop, so LAN and Tailscale are as far
    outside it as the open internet, and `allow_remote_host_ops` never applies.
    The locality halves themselves are asserted against a real gate in
    tests/test_authz_host_capability_16_3.py."""
    declared = ROUTE_POLICIES.get(_OPEN_ROUTE)
    assert declared is not None, f"{_OPEN_ROUTE} has no ROUTE_POLICIES entry"
    assert declared.policy is AccessPolicy.LOOPBACK_OWNER_ONLY, (
        f"POST /models/{{model_id}}/open-location declares {declared.policy}, "
        "not LOOPBACK_OWNER_ONLY"
    )
    assert declared.justification, "a red-line route with no reason written down"


def test_open_location_refuses_every_share_token(shelf_env, real_files, opener):
    """Both belts, in the direction that matters: a token that is not the owner
    may not drive the owner's desktop. The owner's own 200 is the positive
    control beside it, so this cannot pass by the route being dead."""
    alice = shelf_env.model_ids["alice.safetensors"]
    for description, restriction in (
        ("open scoped probe", {"resource_type": "character", "resource_id": 1}),
        ("open unscoped probe", {}),
    ):
        token = mint_read_token(shelf_env.owner, description, **restriction)
        client = bearer_client(shelf_env.server, token)
        assert client.get(f"{API}/pictures").status_code == 200, (
            f"{description} is dead; the refusal below would prove nothing"
        )
        refused = client.post(f"{API}/models/{alice}/open-location")
        assert refused.status_code == 403, (
            f"{description} reached the host file manager: {refused.status_code}"
        )
    assert opener == [], "a share token spawned something on the host"
    assert _open_location(shelf_env, alice).status_code == 200, (
        "the owner lost a verb they are meant to have"
    )


def test_the_spawn_helper_reports_a_path_that_is_not_there(tmp_path):
    """A path that does not exist must never reach the shell, on any platform."""
    from pixlstash.utils import host_open

    assert host_open.open_in_file_manager(str(tmp_path / "gone")) is False
    assert host_open.open_in_file_manager("") is False


@pytest.mark.skipif(
    sys.platform.startswith("win"), reason="the exit status is a POSIX opener's"
)
def test_the_spawn_helper_reads_the_openers_exit_status(tmp_path):
    """The whole reason this helper exists rather than a fourth inline copy.

    A headless or containerised Linux host normally *has* `xdg-open` - it is a
    shell script - and it exits non-zero when there is no desktop session to
    hand the path to. The three inline copies pass `check=False` and discard
    that, so they report success for precisely the deployment where nothing
    opened; this one must not, or the route's 500 branch is unreachable and
    every sentence written about it is false.
    """
    from unittest import mock

    from pixlstash.utils import host_open

    opener = "open" if sys.platform == "darwin" else "xdg-open"
    with mock.patch.object(host_open.subprocess, "run") as run:
        run.return_value = SimpleNamespace(returncode=0)
        assert host_open.open_in_file_manager(str(tmp_path)) is True
        run.assert_called_once_with([opener, str(tmp_path)], check=False)

        run.return_value = SimpleNamespace(returncode=3)
        assert host_open.open_in_file_manager(str(tmp_path)) is False, (
            "a refusing opener was reported as a window that opened"
        )

        run.side_effect = FileNotFoundError(opener)
        assert host_open.open_in_file_manager(str(tmp_path)) is False


def test_show_in_file_manager_selects_the_file_where_the_os_can(tmp_path):
    """Each desktop is asked for the file, by a call that says whether it worked."""
    from unittest import mock

    from pixlstash.utils import host_open

    picture = tmp_path / "a, b's.png"
    picture.write_bytes(b"x")
    assert host_open.show_in_file_manager(str(tmp_path / "gone.png")) is False

    # The Windows shell gets a plain path: it refuses a namespace prefix.
    api = mock.MagicMock()
    with (
        mock.patch.object(host_open, "win32", return_value=api),
        mock.patch.object(host_open.os.path, "isfile", return_value=True),
        mock.patch.object(host_open.sys, "platform", "win32"),
    ):
        assert host_open.show_in_file_manager("\\\\?\\C:\\pics\\a, b.png") is True
    assert api.SHParseDisplayName.call_args.args[0] == "C:\\pics\\a, b.png"
    api.SHOpenFolderAndSelectItems.assert_called_once()
    api.CoUninitialize.assert_called_once_with()

    with mock.patch.object(host_open.subprocess, "run") as run:
        run.return_value = SimpleNamespace(returncode=1)
        with mock.patch.object(host_open.sys, "platform", "darwin"):
            assert host_open.show_in_file_manager(str(picture)) is False
            run.return_value = SimpleNamespace(returncode=0)
            assert host_open.show_in_file_manager(str(picture)) is True
        run.assert_called_with(["open", "-R", str(picture)], check=False)

        run.reset_mock()
        with mock.patch.object(host_open.sys, "platform", "linux"):
            assert host_open.show_in_file_manager(str(picture)) is True
    argv = run.call_args.args[0]
    assert argv[0] == "gdbus"
    # Percent-encoded, so neither the quote nor the comma can end the list early.
    assert argv[-2:] == [f"['{tmp_path.as_uri()}/a%2C%20b%27s.png']", ""]


@pytest.mark.parametrize(
    "refusal",
    [
        FileNotFoundError("gdbus"),
        subprocess.CalledProcessError(1, "gdbus", stderr="ServiceUnknown"),
        subprocess.TimeoutExpired("gdbus", 15),
    ],
    ids=["no gdbus", "no file manager on the bus", "no answer"],
)
def test_a_desktop_that_cannot_select_the_file_opens_its_folder(tmp_path, refusal):
    from unittest import mock

    from pixlstash.utils import host_open

    picture = tmp_path / "a.png"
    picture.write_bytes(b"x")
    with (
        mock.patch.object(host_open.sys, "platform", "linux"),
        mock.patch.object(host_open.subprocess, "run") as run,
    ):
        run.side_effect = [refusal, SimpleNamespace(returncode=0)]
        assert host_open.show_in_file_manager(str(picture)) is True
        assert run.call_args.args[0] == ["xdg-open", str(tmp_path)]
        # Neither works on a host with no desktop, and that is still a refusal.
        run.side_effect = [refusal, SimpleNamespace(returncode=3)]
        assert host_open.show_in_file_manager(str(picture)) is False


# ---------------------------------------------------------------------------
# The folder tree's `Open in file manager`: the same spawn, for a directory
# ---------------------------------------------------------------------------

_FOLDER_OPEN_ROUTE = ("POST", "/api/v1/model-folders/{folder_id}/open")


@pytest.fixture
def folder_opener(monkeypatch):
    """The host spawn behind the folder route, replaced by a list of paths."""
    opened: list[str] = []

    def fake(path):
        opened.append(path)
        return True

    monkeypatch.setattr(model_folders_routes, "open_in_file_manager", fake)
    return opened


def _open_folder(client, folder_id=1, path=None, **kwargs):
    params = {} if path is None else {"path": path}
    return client.post(f"{API}/model-folders/{folder_id}/open", params=params, **kwargs)


def test_open_folder_hands_the_root_or_the_named_directory_to_the_file_manager(
    shelf_env, tmp_path, folder_opener
):
    root = tmp_path / "loras"
    (root / "sub" / "deep").mkdir(parents=True)
    _seeded_folder_at(shelf_env.server, str(root))

    r = _open_folder(shelf_env.owner)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "ok"
    r = _open_folder(shelf_env.owner, path="sub/deep")
    assert r.status_code == 200, r.text
    assert folder_opener == [
        os.path.realpath(root),
        os.path.realpath(root / "sub" / "deep"),
    ], folder_opener


def test_open_folder_spawns_nothing_for_a_path_it_will_not_open(
    shelf_env, tmp_path, folder_opener
):
    """Outside the folder is 400, not there is 404, and neither reaches the
    desktop. The escape through a link is the one the string check cannot see."""
    root = tmp_path / "loras"
    root.mkdir()
    (root / "notes.txt").write_text("not a folder")
    os.symlink(tmp_path, root / "escape")
    _seeded_folder_at(shelf_env.server, str(root))

    for bad in ("..", "../loras", "/etc", "a//b", "escape"):
        r = _open_folder(shelf_env.owner, path=bad)
        assert r.status_code == 400, f"{bad!r} answered {r.status_code}: {r.text}"
    assert _open_folder(shelf_env.owner, path="missing").status_code == 404
    assert _open_folder(shelf_env.owner, path="notes.txt").status_code == 404
    assert _open_folder(shelf_env.owner, folder_id=999).status_code == 404
    assert folder_opener == [], folder_opener


def test_open_folder_on_a_host_with_no_file_manager_is_500(
    shelf_env, tmp_path, monkeypatch
):
    _seeded_folder_at(shelf_env.server, str(tmp_path))
    monkeypatch.setattr(
        model_folders_routes, "open_in_file_manager", lambda path: False
    )
    assert _open_folder(shelf_env.owner).status_code == 500


def test_open_folder_is_loopback_owner_only(shelf_env, tmp_path, folder_opener):
    """Declared on the red line, and refused from the LAN, where a
    ``LOCAL_OWNER_ONLY`` route would answer. The owner's loopback 200 is the
    positive control, so the refusal cannot pass on a dead route. A READ token
    is not probed: the middleware refuses its POST by method before the gate."""
    declared = ROUTE_POLICIES.get(_FOLDER_OPEN_ROUTE)
    assert declared is not None, f"{_FOLDER_OPEN_ROUTE} has no ROUTE_POLICIES entry"
    assert declared.policy is AccessPolicy.LOOPBACK_OWNER_ONLY, declared.policy
    _seeded_folder_at(shelf_env.server, str(tmp_path))

    r = _open_folder(shelf_env.owner, headers={"X-Forwarded-For": LAN_IPV4})
    assert r.status_code == 403, f"a LAN caller reached the host desktop: {r.text}"
    assert folder_opener == [], "a refused caller spawned something on the host"
    assert _open_folder(shelf_env.owner).status_code == 200, (
        "the owner lost a verb they are meant to have"
    )


# ===========================================================================
# Merge duplicate copies (#1439) - keep one, resolve the rest at use
# ===========================================================================
#
# `POST /model-files/merge` destroys bytes like the delete above it, and differs
# in the one way that matters: **no row goes**. The removed copies keep their
# `model_file` row at `state = 'removed'`, which is what makes the model's
# identity outlive the files - so most of these tests assert on what SURVIVES,
# and the sweep test in `tests/test_model_folder_scanner.py` proves the next scan
# does not quietly re-label that fact as `missing`.

_MERGE_ROUTE = ("POST", f"{API}/model-files/merge")


@pytest.fixture
def two_copies(shelf_env, tmp_path, real_files):
    """Alice registered twice - the shipped shape of a duplicate.

    One `model` row, two `model_file` rows, both `present`, in two registered
    `user` folders. `real_files` supplies the first, at folder 1; the second is a
    folder of its own so the two can be told apart by id.
    """
    second = tmp_path / "loras-two"
    second.mkdir()
    write_adapter(second / "alice-copy.safetensors")
    alice = shelf_env.model_ids["alice.safetensors"]
    with shelf_env.server.hub.transaction() as conn:
        conn.execute(
            "INSERT INTO model_folder (id, path, kind, movable, created_at) "
            "VALUES (2, ?, 'user', 'per_item', '2026-08-09T00:00:00Z')",
            (str(second),),
        )
        conn.execute(
            "INSERT INTO model_file (model_id, model_folder_id, relpath, state, "
            "seen_at, file_mtime) VALUES (?, 2, 'alice-copy.safetensors', "
            "'present', '2026-08-09T00:00:00Z', 11)",
            (alice,),
        )
    return SimpleNamespace(
        model_id=alice,
        first=real_files / "alice.safetensors",
        second=second / "alice-copy.safetensors",
    )


def _merge(shelf_env, model_id, folder_id, relpath, **body):
    return shelf_env.owner.post(
        f"{API}/model-files/merge",
        json={
            "keep": [
                {"model_id": model_id, "folder_id": folder_id, "relpath": relpath}
            ],
            **body,
        },
    )


def _states(server, model_id) -> dict[int, str]:
    return {
        int(row["model_folder_id"]): row["state"]
        for row in server.hub.fetchall(
            "SELECT model_folder_id, state FROM model_file WHERE model_id = ?",
            (model_id,),
        )
    }


def test_merge_removes_the_other_copy_and_keeps_every_row(
    shelf_env, two_copies, fake_trash
):
    """The whole feature: the redundant bytes go, the identity does not.

    The `model` row survives with its curation, and so does the removed copy's
    `model_file` row - at `removed`, which is what a recipe naming that filename
    still resolves through.
    """
    r = _merge(shelf_env, two_copies.model_id, 1, "alice.safetensors")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["merged"] == [two_copies.model_id]
    assert body["files_removed"] == 1
    assert body["permanent"] is False
    assert body["dry_run"] is False
    assert body["refused"] == []

    assert two_copies.first.exists(), "the copy that was kept was deleted"
    assert not two_copies.second.exists(), "the redundant copy is still on disk"
    assert (fake_trash / "alice-copy.safetensors").exists(), "it was not trashed"

    assert (
        shelf_env.server.hub.fetchone(
            "SELECT display_name FROM model WHERE id = ?", (two_copies.model_id,)
        )["display_name"]
        == "Alice"
    ), "the shelf row lost its curation"
    assert _states(shelf_env.server, two_copies.model_id) == {
        1: "present",
        2: "removed",
    }


def test_merge_keeps_the_removed_copys_name_resolving_to_the_model(
    shelf_env, two_copies, fake_trash
):
    """The reason the row is kept, asserted on the two readers that use it.

    `recipe_asset_index` is what a picture's recipe panel resolves a filename
    through, and `model_ghost_names` is what decides whether a recipe's name is
    a ghost the owner may forget forever. A merge that dropped the row would
    break the first and make the second call the name a ghost - which is the
    failure this design exists to avoid.
    """
    from pixlstash.hub.workflows import _shelf_model_names
    from pixlstash.services.model_shelf_service import recipe_asset_index

    assert (
        _merge(shelf_env, two_copies.model_id, 1, "alice.safetensors").status_code
        == 200
    )

    by_name, _by_digest, _filenames, _names = recipe_asset_index(shelf_env.server.hub)
    assert by_name.get("alice-copy.safetensors") == {two_copies.model_id}, (
        "the removed copy's filename no longer names the model it was"
    )
    assert "alice-copy.safetensors" in _shelf_model_names(
        shelf_env.server.hub.fetchall
    ), "the removed copy's name became a ghost the owner can forget forever"


def test_merge_offers_the_surviving_copy_as_the_name_to_load(
    shelf_env, two_copies, fake_trash
):
    """What the submit-time swap is aimed with.

    After the merge the removed copy's name has to point at the one that is
    left, and the one that is left must not offer itself: a substitution onto
    the name that was already refused is a report of something that did not
    happen.
    """
    from pixlstash.services.model_shelf_service import model_name_aliases

    assert (
        _merge(shelf_env, two_copies.model_id, 1, "alice.safetensors").status_code
        == 200
    )

    aliases = model_name_aliases(shelf_env.server.hub)
    assert aliases["alice-copy.safetensors"] == ["alice.safetensors"]
    assert "alice-copy.safetensors" not in aliases.get("alice.safetensors", [])

    # The KEY is folded and the candidate is not, which is the pairing the swap
    # depends on: `apply_model_swap` folds its lookup the same way, and ComfyUI
    # compares the candidate exactly. Asserted on a mixed-case name, because a
    # shelf of lowercase fixtures cannot tell the two halves apart - and getting
    # this wrong made the feature a silent no-op for most real filenames.
    with shelf_env.server.hub.transaction() as conn:
        conn.execute(
            "UPDATE model_file SET relpath = 'Alice-Kept.safetensors' "
            "WHERE model_folder_id = 1 AND model_id = ?",
            (two_copies.model_id,),
        )
    aliases = model_name_aliases(shelf_env.server.hub)
    assert aliases["alice-copy.safetensors"] == ["Alice-Kept.safetensors"]


def test_a_name_two_models_share_is_never_offered_as_a_substitution(
    shelf_env, two_copies, fake_trash
):
    """**The one that could substitute the wrong weights.**

    Two unrelated models called the same thing is ordinary (`model.safetensors`
    out of two trainers), and a name that matches two rows names neither of them
    - the rule `picture_recipe_service` already applies when it resolves a
    recipe's filename. Offering a candidate from a coin flip would load somebody
    else's weights into a run and report it as the same model.
    """
    from pixlstash.services.model_shelf_service import model_name_aliases

    assert (
        _merge(shelf_env, two_copies.model_id, 1, "alice.safetensors").status_code
        == 200
    )
    assert model_name_aliases(shelf_env.server.hub)["alice-copy.safetensors"] == [
        "alice.safetensors"
    ]

    # A second, unrelated model now also called `alice-copy.safetensors`.
    with shelf_env.server.hub.transaction() as conn:
        conn.execute(
            "UPDATE model SET filename = 'alice-copy.safetensors' WHERE id = ?",
            (shelf_env.model_ids["bob.safetensors"],),
        )

    assert "alice-copy.safetensors" not in model_name_aliases(shelf_env.server.hub), (
        "a name two models share was still resolved to one of them"
    )


def test_merge_will_not_act_on_a_keeper_the_shelf_cannot_find(
    shelf_env, two_copies, fake_trash
):
    """**The refusal that makes this safe.** Removing every other copy on the
    word of one the shelf does not have is a 20 GB redownload."""
    with shelf_env.server.hub.transaction() as conn:
        conn.execute(
            "UPDATE model_file SET state = 'missing' WHERE model_folder_id = 1 "
            "AND model_id = ?",
            (two_copies.model_id,),
        )

    r = _merge(shelf_env, two_copies.model_id, 1, "alice.safetensors")
    assert r.status_code == 200, r.text
    assert r.json()["merged"] == []
    assert r.json()["refused"] == [
        {"id": two_copies.model_id, "reason": "keeper_not_present"}
    ]
    assert two_copies.second.exists(), "a copy went on the word of a missing keeper"


def test_merge_refuses_to_remove_the_file_it_is_keeping(
    shelf_env, two_copies, fake_trash, tmp_path
):
    """**The one that would destroy the weights.**

    Two `model_file` rows are one `model` row whenever the bytes match, and a
    symlink makes them match *because they are the same file* - which is ordinary
    practice on this shelf, and which `_contained_path` deliberately unlinks the
    link of rather than the target's. Right for the whole-model delete, where
    every copy goes anyway; exactly inverted here. Keep the link, remove the
    target, and the bytes are gone while the shelf still calls the keeper
    `present`.
    """
    target = two_copies.second
    link = tmp_path / "loras" / "alice-link.safetensors"
    os.symlink(target, link)
    with shelf_env.server.hub.transaction() as conn:
        conn.execute(
            "UPDATE model_file SET relpath = 'alice-link.safetensors' "
            "WHERE model_folder_id = 1 AND model_id = ?",
            (two_copies.model_id,),
        )

    r = _merge(shelf_env, two_copies.model_id, 1, "alice-link.safetensors")
    assert r.status_code == 200, r.text
    assert r.json()["merged"] == []
    assert r.json()["refused"] == [
        {"id": two_copies.model_id, "reason": "keeper_is_that_copy"}
    ]
    assert target.exists(), "the merge deleted the bytes the keeper points at"
    assert os.path.lexists(link), "the keeper is a dangling link"

    # And the other direction is refused too: keeping the target and removing
    # the link is the same one file, so there is nothing here to reclaim.
    r = _merge(shelf_env, two_copies.model_id, 2, "alice-copy.safetensors")
    assert r.json()["refused"] == [
        {"id": two_copies.model_id, "reason": "keeper_is_that_copy"}
    ]


def test_merge_refuses_a_body_that_names_one_model_twice(shelf_env, two_copies):
    """Two keepers for one model is a client bug, not a choice to make for it.

    Planning it twice would remove its copies and then plan it again against rows
    that had just gone; keeping the first silently would make a destructive
    decision on a confused client's behalf and report nothing.
    """
    r = shelf_env.owner.post(
        f"{API}/model-files/merge",
        json={
            "keep": [
                {
                    "model_id": two_copies.model_id,
                    "folder_id": 1,
                    "relpath": "alice.safetensors",
                },
                {
                    "model_id": two_copies.model_id,
                    "folder_id": 2,
                    "relpath": "alice-copy.safetensors",
                },
            ]
        },
    )
    assert r.status_code == 400, r.text
    assert two_copies.first.exists() and two_copies.second.exists()


def test_a_merge_that_half_failed_still_records_what_went(
    shelf_env, two_copies, monkeypatch, tmp_path
):
    """The copies that DID go are recorded, though the model is refused.

    They are gone either way. Leaving them `present` would draw the owner a
    broken row for a file they successfully removed - and lose, for exactly the
    copies that were destroyed, the record the whole design rests on.
    """
    third = tmp_path / "loras-three"
    third.mkdir()
    write_adapter(third / "alice-third.safetensors")
    with shelf_env.server.hub.transaction() as conn:
        conn.execute(
            "INSERT INTO model_folder (id, path, kind, movable, created_at) "
            "VALUES (4, ?, 'user', 'per_item', '2026-08-09T00:00:00Z')",
            (str(third),),
        )
        conn.execute(
            "INSERT INTO model_file (model_id, model_folder_id, relpath, state, "
            "seen_at) VALUES (?, 4, 'alice-third.safetensors', 'present', "
            "'2026-08-09T00:00:00Z')",
            (two_copies.model_id,),
        )

    removed: list[str] = []

    def send(path):
        # The first copy goes; the second one fails, which is `partly_deleted`.
        if removed:
            raise OSError("the disk went away")
        removed.append(path)
        os.remove(path)

    monkeypatch.setattr(model_files_routes, "send2trash", send)

    r = _merge(shelf_env, two_copies.model_id, 1, "alice.safetensors")
    assert r.status_code == 200, r.text
    assert r.json()["merged"] == []
    assert r.json()["refused"] == [
        {"id": two_copies.model_id, "reason": "partly_deleted"}
    ]
    assert r.json()["files_removed"] == 1

    states = _states(shelf_env.server, two_copies.model_id)
    assert states[1] == "present", "the keeper was touched"
    gone = os.path.basename(removed[0])
    went, stayed = (2, 4) if gone == "alice-copy.safetensors" else (4, 2)
    assert states[went] == "removed", "the copy that was destroyed still reads present"
    assert states[stayed] == "present", "a copy that is still there was written off"


def test_merge_leaves_the_training_previews_of_a_model_that_survives(
    shelf_env, two_copies, fake_trash, tmp_path
):
    """The whole-model delete takes `<stem>_samples/`; this must not.

    That call is licensed by the model going with its previews - the directory is
    then an orphan no route lists. Here the model stays on the shelf, and the copy
    carrying the previews is usually the *imported* one, which is exactly the copy
    somebody tidying a folder is likely to remove. `permanent=true` would
    `rmtree` them.
    """
    previews = tmp_path / "loras-two" / "alice-copy_samples"
    previews.mkdir()
    (previews / "1712345678901__000000500_0.jpg").write_bytes(b"\xff\xd8\xff")

    r = _merge(shelf_env, two_copies.model_id, 1, "alice.safetensors")
    assert r.status_code == 200, r.text
    assert r.json()["merged"] == [two_copies.model_id]
    assert not two_copies.second.exists(), "the redundant copy is still there"
    assert previews.is_dir(), "the merge destroyed the previews of a model it kept"
    assert (previews / "1712345678901__000000500_0.jpg").exists()


@pytest.mark.parametrize("permanent", [False, True], ids=["trash", "permanent"])
def test_merge_honours_the_permanent_gesture(
    shelf_env, two_copies, fake_trash, permanent
):
    """The irreversible path, exercised rather than described.

    The trash and the unlink are two different calls, and only one of them has an
    undo - so "it went" is not enough: the test has to say WHERE.
    """
    r = _merge(
        shelf_env, two_copies.model_id, 1, "alice.safetensors", permanent=permanent
    )
    assert r.status_code == 200, r.text
    assert r.json()["permanent"] is permanent
    assert r.json()["merged"] == [two_copies.model_id]
    assert not two_copies.second.exists()
    trashed = fake_trash / "alice-copy.safetensors"
    assert trashed.exists() is (not permanent), (
        "a permanent merge put the file in the trash, or a trashing one did not"
    )


def test_merge_keeps_the_rows_when_this_machine_has_no_trash(
    shelf_env, two_copies, monkeypatch
):
    """A machine with no trash we can reach refuses rather than unlinking instead.

    That substitution is the one this route could not take back, and it is the
    same refusal the whole-model delete makes.
    """

    def no_trash(path):
        raise TrashPermissionError("no trash on this machine")

    monkeypatch.setattr(model_files_routes, "send2trash", no_trash)

    r = _merge(shelf_env, two_copies.model_id, 1, "alice.safetensors")
    assert r.status_code == 200, r.text
    assert r.json()["merged"] == []
    assert r.json()["refused"] == [
        {"id": two_copies.model_id, "reason": "trash_unavailable"}
    ]
    assert two_copies.second.exists(), "it was unlinked when the trash refused"
    assert _states(shelf_env.server, two_copies.model_id) == {
        1: "present",
        2: "present",
    }


def test_a_copy_the_scan_re_pointed_is_not_written_off_as_a_duplicate(
    shelf_env, two_copies, fake_trash, monkeypatch
):
    """**The concurrency predicate, held by a test rather than by an argument.**

    The unlink cannot run inside the planning transaction, and the scanner does
    not take `SHELF_IO_LOCK`. In that window a scan can re-point this
    `(folder_id, relpath)` at a different model, because the owner replaced the
    file. Without `AND model_id = ?` the merge then stamps THAT model's row
    `removed` - a row saying the owner deleted a duplicate, over a file that was
    somebody else's only copy.
    """
    other = _h("another-model")
    with shelf_env.server.hub.transaction() as conn:
        conn.execute(
            "INSERT INTO model (file_kind, kind, sha256, filename, provenance) "
            "VALUES ('adapter', 'lora', ?, 'replacement.safetensors', 'external')",
            (other,),
        )
    other_id = int(
        shelf_env.server.hub.fetchone(
            "SELECT id FROM model WHERE sha256 = ?", (other,)
        )["id"]
    )

    real_remove = model_files_routes._remove

    def remove_then_rescan(path, *, permanent):
        real_remove(path, permanent=permanent)
        # What a scan does when the owner has put a different file at that name.
        with shelf_env.server.hub.transaction() as conn:
            conn.execute(
                "UPDATE model_file SET model_id = ? WHERE model_folder_id = 2 "
                "AND relpath = 'alice-copy.safetensors'",
                (other_id,),
            )

    monkeypatch.setattr(model_files_routes, "_remove", remove_then_rescan)

    r = _merge(shelf_env, two_copies.model_id, 1, "alice.safetensors")
    assert r.status_code == 200, r.text

    state = shelf_env.server.hub.fetchone(
        "SELECT model_id, state FROM model_file WHERE model_folder_id = 2 "
        "AND relpath = 'alice-copy.safetensors'"
    )
    assert int(state["model_id"]) == other_id
    assert state["state"] == "present", (
        "the merge wrote off another model's only copy as a removed duplicate"
    )


def test_merge_refuses_when_it_cannot_tell_two_copies_apart(
    shelf_env, two_copies, fake_trash, monkeypatch
):
    """`_same_file` fails closed, and that branch is the difference between
    refusing and unlinking on a guess.

    It is also what catches a keeper that vanished between the scan and the call:
    the answer is a refusal either way, which is the only answer that cannot
    destroy anything.
    """

    def cannot_stat(one, other):
        raise OSError("the mount went away")

    monkeypatch.setattr(model_files_routes.os.path, "samefile", cannot_stat)

    r = _merge(shelf_env, two_copies.model_id, 1, "alice.safetensors")
    assert r.status_code == 200, r.text
    assert r.json()["refused"] == [
        {"id": two_copies.model_id, "reason": "keeper_is_that_copy"}
    ]
    assert two_copies.first.exists() and two_copies.second.exists()


def test_a_relpath_that_escapes_its_folder_removes_nothing(
    shelf_env, two_copies, fake_trash, tmp_path
):
    """The property the route's authz justification rests on, as a negative.

    The body's `relpath` is only ever an equality key against rows the scanner
    wrote, and every path that reaches the removal is rebuilt from the matched
    row - so a `..` in the body cannot name a file outside a registered folder.
    Asserted from both ends: a traversal in the *body* matches no row, and a
    traversal that is somehow IN a row is refused as the broken row it is.
    """
    outsider = tmp_path / "not-a-model.safetensors"
    write_adapter(outsider)

    r = _merge(shelf_env, two_copies.model_id, 1, "../not-a-model.safetensors")
    assert r.status_code == 200, r.text
    assert r.json()["refused"] == [
        {"id": two_copies.model_id, "reason": "no_such_copy"}
    ]

    with shelf_env.server.hub.transaction() as conn:
        conn.execute(
            "UPDATE model_file SET relpath = '../not-a-model.safetensors' "
            "WHERE model_folder_id = 2"
        )
    r = _merge(shelf_env, two_copies.model_id, 1, "alice.safetensors")
    assert r.json()["refused"] == [
        {"id": two_copies.model_id, "reason": "escapes_its_folder"}
    ]
    assert outsider.exists(), "a relpath escaped its folder and was unlinked"


def test_a_comfyui_that_cannot_be_asked_still_merges(
    shelf_env, two_copies, fake_trash, monkeypatch
):
    """An unreachable ComfyUI warns about nothing and blocks nothing.

    The read is also outside `SHELF_IO_LOCK`, which is what stops a 15 s timeout
    refusing every move and import on the machine with a sentence about a move
    that is not running.
    """

    def unreachable(url):
        raise RuntimeError("connection refused")

    monkeypatch.setattr(model_files_routes, "fetch_object_info", unreachable)
    monkeypatch.setattr(config_routes, "register_comfyui_model_folders", lambda *a: [])
    r = shelf_env.owner.patch(
        f"{API}/users/me/config", json={"comfyui_url": "http://localhost:18193"}
    )
    assert r.status_code == 200, r.text
    try:
        r = _merge(shelf_env, two_copies.model_id, 1, "alice.safetensors")
        assert r.status_code == 200, r.text
        assert r.json()["merged"] == [two_copies.model_id]
        assert r.json()["comfyui_reads"] == []
    finally:
        shelf_env.owner.patch(f"{API}/users/me/config", json={"comfyui_url": ""})


def test_merge_refuses_a_copy_that_is_not_registered(shelf_env, two_copies, fake_trash):
    """The keeper is addressed, not searched for: a stale client naming a copy
    that has moved must not be read as naming some other one."""
    r = _merge(shelf_env, two_copies.model_id, 1, "not-registered.safetensors")
    assert r.status_code == 200, r.text
    assert r.json()["refused"] == [
        {"id": two_copies.model_id, "reason": "no_such_copy"}
    ]
    assert two_copies.first.exists() and two_copies.second.exists()


def test_merge_refuses_a_model_with_only_one_copy(shelf_env, real_files, fake_trash):
    """Nothing to merge is a refusal with a reason rather than a success that
    removed nothing - the client's duplicate list may be seconds old."""
    bob = shelf_env.model_ids["bob.safetensors"]
    r = _merge(shelf_env, bob, 1, "bob.safetensors")
    assert r.status_code == 200, r.text
    assert r.json()["refused"] == [{"id": bob, "reason": "not_a_duplicate"}]
    assert (real_files / "bob.safetensors").exists()


def test_merge_refuses_a_model_with_an_unreachable_copy(
    shelf_env, two_copies, fake_trash
):
    """An unplugged drive is not a deletion, and the shelf cannot know whether
    the copy on it is one of the two this call is about to reduce to one."""
    with shelf_env.server.hub.transaction() as conn:
        conn.execute(
            "INSERT INTO model_folder (id, path, kind, movable, created_at) "
            "VALUES (3, '/mnt/unplugged', 'user', 'per_item', '2026-08-09T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO model_file (model_id, model_folder_id, relpath, state, "
            "seen_at) VALUES (?, 3, 'alice.safetensors', 'unreachable', "
            "'2026-08-09T00:00:00Z')",
            (two_copies.model_id,),
        )

    r = _merge(shelf_env, two_copies.model_id, 1, "alice.safetensors")
    assert r.status_code == 200, r.text
    assert r.json()["refused"] == [
        {"id": two_copies.model_id, "reason": "unreachable_copy"}
    ]
    assert two_copies.second.exists(), "a copy went while another was out of reach"


def test_merge_refuses_to_unlink_out_of_a_folder_that_is_not_the_owners(
    shelf_env, two_copies, fake_trash
):
    """The removal is gated on the folder it unlinks FROM, which is the one way
    this differs from the whole-model delete: keeping the copy in the shared
    HuggingFace cache and removing a user-folder one is a legitimate merge, and
    the reverse is not ours to do."""
    with shelf_env.server.hub.transaction() as conn:
        conn.execute("UPDATE model_folder SET kind = 'foreign' WHERE id = 2")

    r = _merge(shelf_env, two_copies.model_id, 1, "alice.safetensors")
    assert r.status_code == 200, r.text
    assert r.json()["refused"] == [
        {"id": two_copies.model_id, "reason": "not_a_user_folder"}
    ]
    assert two_copies.second.exists()

    # The other direction is allowed: that copy may be KEPT while the one in the
    # owner's own folder goes.
    r = _merge(shelf_env, two_copies.model_id, 2, "alice-copy.safetensors")
    assert r.status_code == 200, r.text
    assert r.json()["merged"] == [two_copies.model_id]
    assert not two_copies.first.exists()
    assert two_copies.second.exists()


def test_merge_refuses_one_of_pixlstashs_own_engines(shelf_env, two_copies, fake_trash):
    """Declared again on every start, so removing a copy of one removes a file
    PixlStash re-downloads the moment something needs it."""
    with shelf_env.server.hub.transaction() as conn:
        conn.execute(
            "UPDATE model SET file_kind = 'engine' WHERE id = ?",
            (two_copies.model_id,),
        )

    r = _merge(shelf_env, two_copies.model_id, 1, "alice.safetensors")
    assert r.status_code == 200, r.text
    assert r.json()["refused"] == [
        {"id": two_copies.model_id, "reason": "is_a_builtin_engine"}
    ]
    assert two_copies.second.exists()


def test_a_dry_run_plans_it_and_removes_nothing(shelf_env, two_copies, fake_trash):
    """What the confirmation is built on: the same planner, the same refusals,
    and both files still there afterwards."""
    r = _merge(shelf_env, two_copies.model_id, 1, "alice.safetensors", dry_run=True)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["dry_run"] is True
    assert body["merged"] == []
    assert body["files_removed"] == 0
    assert body["refused"] == []
    assert two_copies.first.exists() and two_copies.second.exists()
    assert _states(shelf_env.server, two_copies.model_id) == {
        1: "present",
        2: "present",
    }

    # And a dry run reports the refusal the real call would make.
    r = _merge(
        shelf_env, two_copies.model_id, 1, "not-registered.safetensors", dry_run=True
    )
    assert r.json()["refused"] == [
        {"id": two_copies.model_id, "reason": "no_such_copy"}
    ]


def test_a_dry_run_warns_that_comfyui_reads_the_copy_being_removed(
    shelf_env, two_copies, monkeypatch
):
    """The warning the scope requires, asked of ComfyUI rather than of the disk.

    PixlStash holds a ComfyUI URL and no path into its `models/` tree, so the
    only honest answer is the combo list that install publishes - the same source
    the submit-time swap verifies against.
    """
    listed: list[list[str]] = [["alice-copy.safetensors"]]

    def advertise(names):
        listed[0] = names

    monkeypatch.setattr(
        model_files_routes,
        "fetch_object_info",
        lambda url: {"LoraLoader": {"input": {"required": {"lora_name": [listed[0]]}}}},
    )
    monkeypatch.setattr(config_routes, "register_comfyui_model_folders", lambda *a: [])
    r = shelf_env.owner.patch(
        f"{API}/users/me/config", json={"comfyui_url": "http://localhost:18193"}
    )
    assert r.status_code in {200, 204}, r.text
    try:
        r = _merge(shelf_env, two_copies.model_id, 1, "alice.safetensors", dry_run=True)
        assert r.status_code == 200, r.text
        assert r.json()["comfyui_reads"] == [
            {
                "model_id": two_copies.model_id,
                "folder_id": 2,
                "relpath": "alice-copy.safetensors",
                "keeper_relpath": "alice.safetensors",
                # That ComfyUI does not list the keeper, so PixlStash cannot
                # substitute it either - which is a different warning from one
                # it can.
                "keeper_advertised": False,
            }
        ]

        # It lists both: the warning stays - a graph queued IN ComfyUI still
        # names the file that went - but PixlStash can substitute the keeper, so
        # the sentence the client shows is the other one.
        advertise(["alice-copy.safetensors", "alice.safetensors"])
        reads = _merge(
            shelf_env, two_copies.model_id, 1, "alice.safetensors", dry_run=True
        ).json()["comfyui_reads"]
        assert [item["keeper_advertised"] for item in reads] == [True]

        # And it lists only the copy being KEPT: nothing that ComfyUI reads is
        # going, so there is nothing to warn about.
        advertise(["alice.safetensors"])
        assert (
            _merge(
                shelf_env, two_copies.model_id, 1, "alice.safetensors", dry_run=True
            ).json()["comfyui_reads"]
            == []
        )
    finally:
        shelf_env.owner.patch(f"{API}/users/me/config", json={"comfyui_url": ""})


def test_no_comfyui_url_warns_about_nothing_and_says_nothing_about_comfyui(
    shelf_env, two_copies, monkeypatch
):
    """An unconfigured ComfyUI is never asked, and the empty warning list is the
    absence of a question rather than a promise that nothing reads the file."""
    asked: list[str] = []

    def never(url):
        asked.append(url)
        raise AssertionError("ComfyUI was asked with no URL configured")

    monkeypatch.setattr(model_files_routes, "fetch_object_info", never)
    r = _merge(shelf_env, two_copies.model_id, 1, "alice.safetensors", dry_run=True)
    assert r.status_code == 200, r.text
    assert r.json()["comfyui_reads"] == []
    assert asked == []


def test_merge_takes_the_same_job_slot_as_a_move_and_an_import(
    shelf_env, two_copies, fake_trash
):
    """One shelf I/O slot machine-wide, for the delete's own reason."""
    assert SHELF_IO_LOCK.acquire(blocking=False), "the slot was left held"
    try:
        r = _merge(shelf_env, two_copies.model_id, 1, "alice.safetensors")
        assert r.status_code == 409, r.text
        assert two_copies.second.exists()
    finally:
        SHELF_IO_LOCK.release()

    assert (
        _merge(shelf_env, two_copies.model_id, 1, "alice.safetensors").status_code
        == 200
    )


def test_the_merge_route_is_declared_local_owner_only():
    declared = ROUTE_POLICIES.get(("POST", "/api/v1/model-files/merge"))
    assert declared is not None, (
        "(POST, /api/v1/model-files/merge) has no ROUTE_POLICIES entry"
    )
    assert declared.policy is AccessPolicy.LOCAL_OWNER_ONLY, (
        f"POST /model-files/merge declares {declared.policy}, not LOCAL_OWNER_ONLY"
    )
    assert declared.justification, (
        "POST /model-files/merge is on the tier with no reason"
    )


def test_merge_refuses_every_share_token(shelf_env, two_copies, fake_trash):
    method, path = _MERGE_ROUTE
    kwargs = {
        "json": {
            "keep": [
                {
                    "model_id": two_copies.model_id,
                    "folder_id": 1,
                    "relpath": "alice.safetensors",
                }
            ]
        }
    }
    for description, restriction in (
        ("merge scoped probe", {"resource_type": "character", "resource_id": 1}),
        ("merge unscoped probe", {}),
    ):
        token = mint_read_token(shelf_env.owner, description, **restriction)
        client = bearer_client(shelf_env.server, token)
        assert client.get(f"{API}/pictures").status_code == 200, (
            f"{description} is dead; the refusal below would prove nothing"
        )
        assert_real_route(shelf_env.server.api, method, path)
        r = client.request(method, path, **kwargs)
        assert r.status_code == 403, (
            f"a share token merged model copies: {r.status_code} {r.text}"
        )
    assert two_copies.second.exists(), "a refused call still removed a copy"
    # Positive control: the owner is not blocked on the same call.
    assert shelf_env.owner.request(method, path, **kwargs).status_code == 200


def test_a_set_with_a_template_head_is_offered_the_rest_and_can_answer_it(
    shelf_env, monkeypatch
):
    """#1999 §3 through the routes: the offer is served, its on-shelf model is
    added by the members route, and a file off the shelf is kept out by the
    declines route under the key the offer gave it."""
    monkeypatch.setattr(
        workflow_templates,
        "load_templates",
        lambda: {
            "version": "test",
            "templates": [
                {
                    "name": "image_base_xl",
                    "title": "Base XL",
                    "kind": "image",
                    "tags": [],
                    "models": [],
                    "files": [
                        {
                            "name": "base_xl.safetensors",
                            "url": "",
                            "directory": "checkpoints",
                        },
                        {
                            "name": "alice.safetensors",
                            "url": "",
                            "directory": "loras",
                        },
                        {
                            "name": "base_xl_vae.safetensors",
                            "url": "https://example.com/base_xl_vae.safetensors",
                            "directory": "vae",
                        },
                    ],
                }
            ],
        },
    )
    ids = shelf_env.model_ids
    try:
        made = _new_set(
            shelf_env,
            members=[{"model_id": ids["base_xl.safetensors"], "slot": "checkpoint"}],
        )
        offer = _hand_made(shelf_env)[made["id"]]["offer"]
        assert offer["source"] == "template"
        assert offer["template"] == {"name": "image_base_xl", "title": "Base XL"}
        assert [(m["id"], m["slot"]) for m in offer["models"]] == [
            (ids["alice.safetensors"], "lora")
        ]
        (download,) = offer["downloads"]
        assert download["url"] == "https://example.com/base_xl_vae.safetensors"

        r = shelf_env.owner.post(
            f"{API}/models/workflow-sets/{made['id']}/members",
            json={"members": [{"model_id": m["id"]} for m in offer["models"]]},
        )
        assert r.status_code == 200, r.text
        offer = _hand_made(shelf_env)[made["id"]]["offer"]
        assert offer["models"] == [] and offer["downloads"] == [download]

        r = shelf_env.owner.put(
            f"{API}/models/workflow-sets/{made['id']}/declines",
            json={"sha256": [download["sha256"]]},
        )
        assert r.status_code == 200, r.text
        entry = _hand_made(shelf_env)[made["id"]]
        assert entry["offer"] is None
        assert entry["declined"] == [download["sha256"]]
    finally:
        _wipe_sets(shelf_env.server)


# ===========================================================================
# Browsing a model folder by directory (#2203)
# ===========================================================================
#
# The tree lists one directory level per call. The names come from the disk,
# because the scanner records files and never an empty directory; the counts
# come from the hub's `present` copies beneath each entry. Each test lays out
# both: a real tree under tmp_path, and the copies the hub says sit in it.


def _add_folder(server, folder_id: int, path: str, kind: str, movable: str, owner):
    with server.hub.transaction() as conn:
        conn.execute(
            "INSERT INTO model_folder (id, path, kind, owner, movable, created_at) "
            "VALUES (?, ?, ?, ?, ?, '2026-08-09T00:00:00Z')",
            (folder_id, path, kind, owner, movable),
        )


def _set_copies(shelf_env, folder_id: int, copies) -> None:
    """Make one folder hold exactly these `present` copies.

    Each copy is ``(relpath, size)`` or ``(relpath, size, model_key)``; copies
    that share a ``model_key`` are two copies of one model. The seed's rows for
    the folder are dropped first, so a count names only what this test wrote.
    """
    with shelf_env.server.hub.transaction() as conn:
        conn.execute("DELETE FROM model_file WHERE model_folder_id = ?", (folder_id,))
        model_ids: dict[str, int] = {}
        for copy in copies:
            relpath, size = copy[0], copy[1]
            key = copy[2] if len(copy) > 2 else relpath
            if key not in model_ids:
                model_ids[key] = conn.execute(
                    "INSERT INTO model (file_kind, kind, sha256, filename, provenance, "
                    "file_size, created_at) VALUES ('adapter', 'lora', ?, ?, 'external', ?, "
                    "'2026-08-08T00:00:00Z')",
                    (_h(f"dirs-{folder_id}-{key}"), relpath.rsplit("/", 1)[-1], size),
                ).lastrowid
            conn.execute(
                "INSERT INTO model_file (model_id, model_folder_id, relpath, state, "
                "seen_at, file_mtime) VALUES (?, ?, ?, 'present', "
                "'2026-08-09T00:00:00Z', 0)",
                (model_ids[key], folder_id, relpath),
            )


def _listing(shelf_env, folder_id: int = 1, path: str | None = None):
    params = {} if path is None else {"path": path}
    return shelf_env.owner.get(f"{API}/model-folders/{folder_id}/dirs", params=params)


def _by_name(body: dict) -> dict[str, dict]:
    return {entry["name"]: entry for entry in body["dirs"]}


def test_dirs_count_every_copy_beneath_each_entry(shelf_env, tmp_path):
    """Counts are recursive, distinct by model and summed by copy.

    The file two levels down counts at the root and in its parent, but directly
    only in its own directory. Two copies of
    one model count once by model and twice by bytes. An empty directory shows.
    """
    root = tmp_path / "loras"
    (root / "people" / "alice").mkdir(parents=True)
    (root / "people" / "empty").mkdir()
    (root / "style").mkdir()
    _seeded_folder_at(shelf_env.server, str(root))
    _set_copies(
        shelf_env,
        1,
        [
            ("top.safetensors", 10),
            ("people/b.safetensors", 5, "b"),
            ("people/b-copy.safetensors", 5, "b"),
            ("people/alice/a.safetensors", 20),
        ],
    )

    body = _listing(shelf_env).json()
    assert (body["path"], body["locked"]) == ("", False)
    assert (body["model_count"], body["bytes"]) == (3, 40)
    assert body["direct_model_count"] == 1
    dirs = _by_name(body)
    assert list(dirs) == ["people", "style"]
    assert (dirs["people"]["model_count"], dirs["people"]["bytes"]) == (2, 30)
    assert dirs["people"]["direct_model_count"] == 1
    assert dirs["people"]["path"] == "people"
    assert dirs["people"]["has_dirs"] is True
    assert (dirs["style"]["model_count"], dirs["style"]["bytes"]) == (0, 0)
    assert dirs["style"]["has_dirs"] is False

    body = _listing(shelf_env, path="people").json()
    assert (body["path"], body["model_count"], body["bytes"]) == ("people", 2, 30)
    assert body["direct_model_count"] == 1
    dirs = _by_name(body)
    assert list(dirs) == ["alice", "empty"]
    assert (dirs["alice"]["model_count"], dirs["alice"]["bytes"]) == (1, 20)
    assert dirs["alice"]["direct_model_count"] == 1
    assert dirs["alice"]["path"] == "people/alice"
    assert dirs["alice"]["has_dirs"] is False
    assert (dirs["empty"]["model_count"], dirs["empty"]["bytes"]) == (0, 0)


def test_dot_dirs_symlinks_and_files_are_not_offered(shelf_env, tmp_path):
    root = tmp_path / "loras"
    (root / "real").mkdir(parents=True)
    (root / ".cache").mkdir()
    (root / "style").mkdir()
    (tmp_path / "outside").mkdir()
    (root / "linked").symlink_to(tmp_path / "outside", target_is_directory=True)
    (root / "alias").symlink_to(root / "style", target_is_directory=True)
    (root / "notes.txt").write_text("not a folder")
    _seeded_folder_at(shelf_env.server, str(root))
    _set_copies(shelf_env, 1, [("real/a.safetensors", 4)])

    body = _listing(shelf_env).json()
    assert [entry["name"] for entry in body["dirs"]] == ["real", "style"]


def test_a_samples_directory_is_hidden_beside_its_model_and_shown_without_one(
    shelf_env, tmp_path
):
    root = tmp_path / "loras"
    (root / "alice_samples").mkdir(parents=True)
    (root / "bob_samples").mkdir()
    (root / "people" / "alice_samples").mkdir(parents=True)
    _seeded_folder_at(shelf_env.server, str(root))
    _set_copies(shelf_env, 1, [("alice.safetensors", 3), ("people/x.safetensors", 1)])

    root_names = [entry["name"] for entry in _listing(shelf_env).json()["dirs"]]
    assert root_names == ["bob_samples", "people"]
    # The rule is per directory: alice beside the root does not hide the
    # previews of an alice inside people/, where no model of that name sits.
    people_names = [
        entry["name"] for entry in _listing(shelf_env, path="people").json()["dirs"]
    ]
    assert people_names == ["alice_samples"]


def test_has_dirs_ignores_a_samples_directory_its_own_model_hides(shelf_env, tmp_path):
    root = tmp_path / "loras"
    (root / "parent" / "alice_samples").mkdir(parents=True)
    (root / "other" / "deep").mkdir(parents=True)
    _seeded_folder_at(shelf_env.server, str(root))
    _set_copies(shelf_env, 1, [("parent/alice.safetensors", 2)])

    dirs = _by_name(_listing(shelf_env).json())
    assert dirs["parent"]["has_dirs"] is False
    assert dirs["other"]["has_dirs"] is True


def test_a_locked_folder_answers_its_counts_and_no_directories(shelf_env, tmp_path):
    source = tmp_path / "ai-toolkit"
    (source / "run" / "sub").mkdir(parents=True)
    _add_folder(shelf_env.server, 2, str(source), "source", "external", "ai-toolkit")
    _set_copies(shelf_env, 2, [("run/x.safetensors", 9)])

    body = _listing(shelf_env, folder_id=2).json()
    assert (body["locked"], body["dirs"]) == (True, [])
    assert (body["model_count"], body["bytes"]) == (1, 9)
    body = _listing(shelf_env, folder_id=2, path="run").json()
    assert (body["locked"], body["dirs"]) == (True, [])
    assert (body["path"], body["model_count"], body["bytes"]) == ("run", 1, 9)
    # Nothing on disk is read, so a path the disk does not hold is not a 404.
    r = _listing(shelf_env, folder_id=2, path="not-on-disk")
    assert r.status_code == 200 and r.json()["locked"] is True, r.text


def test_a_path_that_escapes_or_is_not_plain_is_refused_with_400(shelf_env, tmp_path):
    root = tmp_path / "loras"
    (root / "inside").mkdir(parents=True)
    (tmp_path / "outside").mkdir()
    (root / "escape").symlink_to(tmp_path / "outside", target_is_directory=True)
    _seeded_folder_at(shelf_env.server, str(root))

    assert _listing(shelf_env, path="inside").status_code == 200, (
        "the positive control: a plain subpath must list"
    )
    for bad in (
        "..",
        "../x",
        "a/../../x",
        "inside/..",
        "/etc",
        "inside//x",
        "./inside",
        "inside/",
        "escape",
    ):
        r = _listing(shelf_env, path=bad)
        assert r.status_code == 400, f"{bad!r} answered {r.status_code}: {r.text}"


def test_an_unknown_folder_or_a_path_that_is_not_a_directory_is_404(
    shelf_env, tmp_path
):
    root = tmp_path / "loras"
    (root / "sub").mkdir(parents=True)
    (root / "notes.txt").write_text("not a folder")
    _seeded_folder_at(shelf_env.server, str(root))

    assert _listing(shelf_env, path="sub").status_code == 200, (
        "the positive control: a directory must list"
    )
    assert _listing(shelf_env, folder_id=999).status_code == 404
    assert _listing(shelf_env, path="missing").status_code == 404
    assert _listing(shelf_env, path="notes.txt").status_code == 404


def test_an_unreadable_directory_is_409_and_its_parent_still_lists(
    shelf_env, tmp_path, monkeypatch
):
    root = tmp_path / "loras"
    (root / "denied" / "inner").mkdir(parents=True)
    (root / "peek_denied" / "deep").mkdir(parents=True)
    _seeded_folder_at(shelf_env.server, str(root))
    real_root = os.path.realpath(root)
    refused = {
        os.path.join(real_root, "denied"),
        os.path.join(real_root, "peek_denied"),
    }
    real_scandir = os.scandir

    def scandir(path=".", *args, **kwargs):
        if os.fspath(path) in refused:
            raise PermissionError(13, "Permission denied", os.fspath(path))
        return real_scandir(path, *args, **kwargs)

    monkeypatch.setattr(os, "scandir", scandir)

    r = _listing(shelf_env, path="denied")
    assert r.status_code == 409, r.text
    r = _listing(shelf_env)
    assert r.status_code == 200, r.text
    dirs = _by_name(r.json())
    assert set(dirs) == {"denied", "peek_denied"}
    # A child that cannot be peeked reports has_dirs false; it is not a 409
    # for the listing that found it.
    assert dirs["peek_denied"]["has_dirs"] is False


def test_the_folder_listing_is_local_owner_only_and_refuses_share_tokens(
    shelf_env, tmp_path, monkeypatch
):
    root = tmp_path / "loras"
    (root / "sub").mkdir(parents=True)
    _seeded_folder_at(shelf_env.server, str(root))
    url = f"{API}/model-folders/1/dirs"
    assert_real_route(
        shelf_env.server.api,
        "GET",
        url,
        template=f"{API}/model-folders/{{folder_id}}/dirs",
    )
    assert shelf_env.owner.get(url).status_code == 200, (
        "the owner cannot list it either; the refusals below would prove nothing"
    )

    # Both READ belts are emptied, so every refusal below is the gate's own.
    monkeypatch.setattr(auth, "READ_BLOCKED_GET_PATHS", frozenset())
    monkeypatch.setattr(auth, "READ_BLOCKED_GET_PREFIXES", ())
    scoped = mint_read_token(
        shelf_env.owner,
        "folder dirs probe",
        resource_type="character",
        resource_id=shelf_env.character_id,
    )
    unscoped = mint_read_token(shelf_env.owner, "folder dirs global read")
    for name, token in (("resource-scoped", scoped), ("unscoped READ", unscoped)):
        client = bearer_client(shelf_env.server, token)
        assert client.get(f"{API}/pictures").status_code == 200, (
            f"the {name} token is dead; the refusal below would prove nothing"
        )
        r = client.get(url)
        assert r.status_code == 403, (
            f"a {name} share token listed a model folder: {r.status_code} {r.text}"
        )


def test_a_remote_owner_is_refused_the_folder_listing_naming_the_flag(
    shelf_env, tmp_path
):
    """The locality half of the tier: a public address is refused, naming the flag,
    and the flag admits it. Without this an OWNER_ONLY declaration would pass every
    other test in this block."""
    root = tmp_path / "loras"
    (root / "sub").mkdir(parents=True)
    _seeded_folder_at(shelf_env.server, str(root))
    url = f"{API}/model-folders/1/dirs"
    assert _listing(shelf_env).status_code == 200, "the positive control"
    assert shelf_env.owner.get(url, headers=_xff(LAN_IPV4)).status_code == 200

    r = shelf_env.owner.get(url, headers=_xff("8.8.8.8"))
    assert r.status_code == 403, r.text
    assert "allow_remote_host_ops" in r.text, r.text

    config = shelf_env.server.auth._server_config
    previous = config.get("allow_remote_host_ops")
    config["allow_remote_host_ops"] = True
    try:
        r = shelf_env.owner.get(url, headers=_xff("8.8.8.8"))
        assert r.status_code == 200, r.text
    finally:
        if previous is None:
            config.pop("allow_remote_host_ops", None)
        else:
            config["allow_remote_host_ops"] = previous


# ===========================================================================
# Creating, renaming and moving a folder inside a model folder (#2206)
# ===========================================================================
#
# The service half - same drive, another drive, cancel, collisions - is in
# tests/test_model_move.py, which needs no server. These are the routes: the
# create's refusals, the move's 202 on the shared job slot, and both tiers.


def _create_dir(shelf_env, name: str, path: str = "", **kwargs):
    return shelf_env.owner.post(
        f"{API}/model-folders/1/dirs", json={"path": path, "name": name}, **kwargs
    )


@pytest.mark.parametrize(
    "name, reason",
    [
        ("con", "Windows reserves"),
        ("CON.txt", "Windows reserves"),
        ("a/b", "cannot contain"),
        ("a\\b", "cannot contain"),
        ("..", "not a folder name"),
        (".hidden", "hidden"),
        ("trailing.", "cannot end with"),
        ("trailing ", "cannot end with"),
        ("   ", "needs a name"),
        ("", "needs a name"),
    ],
)
def test_a_folder_name_the_drive_cannot_hold_is_refused_with_the_reason(
    shelf_env, tmp_path, name, reason
):
    root = tmp_path / "loras"
    root.mkdir()
    _seeded_folder_at(shelf_env.server, str(root))
    r = _create_dir(shelf_env, name)
    assert r.status_code == 400, r.text
    assert reason in r.json()["detail"], r.text
    assert list(root.iterdir()) == [], "a refused name still made a folder"


def test_creating_a_folder_makes_it_and_answers_its_path(shelf_env, tmp_path):
    root = tmp_path / "loras"
    (root / "people").mkdir(parents=True)
    _seeded_folder_at(shelf_env.server, str(root))

    r = _create_dir(shelf_env, "flux", path="people")
    assert r.status_code == 201, r.text
    assert r.json() == {"folder_id": 1, "path": "people/flux"}
    assert (root / "people" / "flux").is_dir()
    listed = _by_name(_listing(shelf_env, path="people").json())
    assert "flux" in listed, "the tree does not show the folder it just made"


def test_creating_a_taken_name_is_a_conflict_and_touches_nothing(shelf_env, tmp_path):
    root = tmp_path / "loras"
    (root / "flux").mkdir(parents=True)
    (root / "flux" / "keep.txt").write_text("mine")
    os.symlink(str(tmp_path / "nowhere"), str(root / "dangling"))
    _seeded_folder_at(shelf_env.server, str(root))

    assert _create_dir(shelf_env, "flux").status_code == 409
    assert (root / "flux" / "keep.txt").read_text() == "mine"
    # A dangling link is a taken name, never a path to create through.
    assert _create_dir(shelf_env, "dangling").status_code == 409
    assert not (tmp_path / "nowhere").exists()


def test_creating_in_a_locked_folder_is_refused(shelf_env, tmp_path):
    root = tmp_path / "store"
    root.mkdir()
    _seeded_folder_at(shelf_env.server, str(root))
    with shelf_env.server.hub.transaction() as conn:
        conn.execute("UPDATE model_folder SET movable = 'root_only' WHERE id = 1")
    assert _create_dir(shelf_env, "flux").status_code == 409
    assert list(root.iterdir()) == []


def test_creating_under_a_missing_or_escaping_parent_is_refused(shelf_env, tmp_path):
    root = tmp_path / "loras"
    root.mkdir()
    (tmp_path / "outside").mkdir()
    os.symlink(str(tmp_path / "outside"), str(root / "out"))
    _seeded_folder_at(shelf_env.server, str(root))

    assert _create_dir(shelf_env, "x", path="nope").status_code == 404
    assert _create_dir(shelf_env, "x", path="../outside").status_code == 400
    assert _create_dir(shelf_env, "x", path="out").status_code == 400
    assert list((tmp_path / "outside").iterdir()) == []


def test_creating_a_folder_is_refused_in_docker(shelf_env, tmp_path, monkeypatch):
    root = tmp_path / "loras"
    root.mkdir()
    _seeded_folder_at(shelf_env.server, str(root))
    monkeypatch.setattr(shelf_env.server, "running_in_docker", lambda: True)
    assert _create_dir(shelf_env, "flux").status_code == 403
    assert list(root.iterdir()) == []


def _wait_for_move(shelf_env) -> dict:
    for _ in range(200):
        body = shelf_env.owner.get(f"{API}/model-moves").json()
        if body["status"] != "running":
            return body
        time.sleep(0.02)
    raise AssertionError(f"the folder move never finished: {body}")


def test_a_folder_move_runs_on_the_move_job_and_reports_its_kind(shelf_env, tmp_path):
    """The route end to end: 202, the shared job, ``kind: folder``, rows moved."""
    from pixlstash.routes import model_moves

    model_moves._job = None
    root = tmp_path / "loras"
    (root / "sdxl").mkdir(parents=True)
    (root / "people").mkdir()
    (root / "sdxl" / "a.safetensors").write_bytes(b"a" * 64)
    _seeded_folder_at(shelf_env.server, str(root))
    _set_copies(shelf_env, 1, [(os.path.join("sdxl", "a.safetensors"), 64)])

    plan = shelf_env.owner.post(
        f"{API}/model-folders/1/dirs/move",
        json={
            "path": "sdxl",
            "destination_folder_id": 1,
            "destination_path": "people",
            "dry_run": True,
        },
    )
    assert plan.status_code == 200, plan.text
    assert plan.json()["same_drive"] is True
    assert (plan.json()["models"], plan.json()["files"]) == (1, 1)
    assert (root / "sdxl").is_dir(), "a dry run moved the folder"

    r = shelf_env.owner.post(
        f"{API}/model-folders/1/dirs/move",
        json={"path": "sdxl", "destination_folder_id": 1, "destination_path": "people"},
    )
    assert r.status_code == 202, r.text
    assert r.json()["kind"] == "folder"
    # Undeclared on MoveStatusResponse, carried by its extra="allow".
    assert (r.json()["name"], r.json()["files"]) == ("sdxl", 1)
    body = _wait_for_move(shelf_env)
    assert body["kind"] == "folder"
    assert (body["name"], body["files"]) == ("sdxl", 1)
    assert body["destination_subpath"] == "people/sdxl"
    assert [item["status"] for item in body["results"]] == ["moved"], body
    assert (root / "people" / "sdxl" / "a.safetensors").is_file()
    relpaths = {
        row["relpath"]
        for row in shelf_env.server.hub.fetchall(
            "SELECT relpath FROM model_file WHERE model_folder_id = 1"
        )
    }
    assert relpaths == {os.path.join("people", "sdxl", "a.safetensors")}


def test_a_folder_move_refusal_is_answered_before_the_job_starts(shelf_env, tmp_path):
    from pixlstash.routes import model_moves

    model_moves._job = None
    root = tmp_path / "loras"
    (root / "a" / "b").mkdir(parents=True)
    _seeded_folder_at(shelf_env.server, str(root))
    url = f"{API}/model-folders/1/dirs/move"

    root_move = shelf_env.owner.post(url, json={"path": "", "destination_folder_id": 1})
    assert root_move.status_code == 400, root_move.text
    into_itself = shelf_env.owner.post(
        url, json={"path": "a", "destination_folder_id": 1, "destination_path": "a/b"}
    )
    assert into_itself.status_code == 400, into_itself.text
    bad_name = shelf_env.owner.post(
        url, json={"path": "a", "destination_folder_id": 1, "new_name": "con"}
    )
    assert bad_name.status_code == 400, bad_name.text
    assert model_moves._job is None, "a refused folder move still took the job slot"
    assert (root / "a" / "b").is_dir()


# ---------------------------------------------------------------------------
# POST /model-folders/{id}/rename - renaming the registered folder itself
# ---------------------------------------------------------------------------

_RENAME = f"{API}/model-folders/1/rename"


def _rename_root(shelf_env, tmp_path, name: str = "Loras", **kwargs):
    """Folder 1 at ``<tmp>/loras`` holding one catalogued copy, renamed."""
    root = tmp_path / "loras"
    (root / "sdxl").mkdir(parents=True)
    (root / "sdxl" / "a.safetensors").write_bytes(b"a" * 64)
    _seeded_folder_at(shelf_env.server, str(root))
    _set_copies(shelf_env, 1, [(os.path.join("sdxl", "a.safetensors"), 64)])
    return root, shelf_env.owner.post(_RENAME, json={"name": name}, **kwargs)


def _folder_one(shelf_env) -> dict:
    return dict(
        shelf_env.server.hub.fetchone(
            "SELECT path, is_default FROM model_folder WHERE id = 1"
        )
    )


def test_renaming_a_folder_renames_it_on_disk_and_repoints_its_row(shelf_env, tmp_path):
    with shelf_env.server.hub.transaction() as conn:
        conn.execute("UPDATE model_folder SET is_default = 1 WHERE id = 1")
    root, r = _rename_root(shelf_env, tmp_path)
    assert r.status_code == 200, r.text
    renamed = tmp_path / "Loras"
    assert r.json()["path"] == str(renamed)
    assert not root.exists() and (renamed / "sdxl" / "a.safetensors").is_file()
    # The settings dialog and the tree read the row; the default mark is by id.
    assert _folder_one(shelf_env) == {"path": str(renamed), "is_default": 1}
    listed = {
        f["id"]: f
        for f in shelf_env.owner.get(f"{API}/model-folders").json()["folders"]
    }
    assert listed[1]["path"] == str(renamed)
    # The copies name their folder by id and their file by relpath: untouched.
    rows = shelf_env.server.hub.fetchall(
        "SELECT relpath, state FROM model_file WHERE model_folder_id = 1"
    )
    assert [(row["relpath"], row["state"]) for row in rows] == [
        (os.path.join("sdxl", "a.safetensors"), "present")
    ]
    assert _listing(shelf_env).status_code == 200, "the tree cannot list it now"
    # The slot it held for the rename is free again.
    claim = model_folder_scan_task.claim_scan(
        shelf_env.server.hub, 1, str(renamed), "user"
    )
    assert claim is not None, "the rename left the folder's scan slot held"
    model_folder_scan_task.release_scan(claim)


@pytest.mark.parametrize("name", ["con", "a/b", "..", ".hidden", ""])
def test_a_root_rename_to_a_name_the_drive_cannot_hold_is_refused(
    shelf_env, tmp_path, name
):
    root, r = _rename_root(shelf_env, tmp_path, name)
    assert r.status_code == 400, r.text
    assert root.is_dir() and _folder_one(shelf_env)["path"] == str(root)


def test_a_root_rename_onto_a_taken_name_merges_nothing(shelf_env, tmp_path):
    (tmp_path / "Loras").mkdir()
    root, r = _rename_root(shelf_env, tmp_path)
    assert r.status_code == 409, r.text
    assert (root / "sdxl" / "a.safetensors").is_file()
    assert list((tmp_path / "Loras").iterdir()) == [], "an empty target was replaced"
    assert _folder_one(shelf_env)["path"] == str(root)


def test_a_root_rename_onto_a_dangling_link_is_a_conflict(shelf_env, tmp_path):
    os.symlink(str(tmp_path / "nowhere"), str(tmp_path / "Loras"))
    root, r = _rename_root(shelf_env, tmp_path)
    assert r.status_code == 409, r.text
    assert root.is_dir() and os.path.islink(tmp_path / "Loras")
    assert _folder_one(shelf_env)["path"] == str(root)


def test_a_root_rename_onto_a_registered_path_on_an_unplugged_drive_is_refused(
    shelf_env, tmp_path
):
    with shelf_env.server.hub.transaction() as conn:
        conn.execute(
            "INSERT INTO model_folder (path, kind, movable, created_at) "
            "VALUES (?, 'user', 'per_item', '2026-08-09T00:00:00Z')",
            (str(tmp_path / "Loras"),),
        )
    root, r = _rename_root(shelf_env, tmp_path)
    assert r.status_code == 409, r.text
    assert root.is_dir() and not (tmp_path / "Loras").exists()


@pytest.mark.parametrize(
    "column, value", [("movable", "root_only"), ("owner", "pixlstash")]
)
def test_a_locked_folder_is_not_renamed(shelf_env, tmp_path, column, value):
    root = tmp_path / "loras"
    root.mkdir()
    _seeded_folder_at(shelf_env.server, str(root))
    with shelf_env.server.hub.transaction() as conn:
        conn.execute(f"UPDATE model_folder SET {column} = ? WHERE id = 1", (value,))
    r = shelf_env.owner.post(_RENAME, json={"name": "Loras"})
    assert r.status_code == 409, r.text
    assert root.is_dir() and not (tmp_path / "Loras").exists()


def test_a_root_rename_waits_for_a_scan_a_move_and_docker(
    shelf_env, tmp_path, monkeypatch
):
    root = tmp_path / "loras"
    root.mkdir()
    _seeded_folder_at(shelf_env.server, str(root))
    scan = model_folder_scan_task.claim_scan(shelf_env.server.hub, 1, str(root), "user")
    try:
        r = shelf_env.owner.post(_RENAME, json={"name": "Loras"})
        assert r.status_code == 409 and "scanned" in r.text, r.text
    finally:
        model_folder_scan_task.release_scan(scan)
    with SHELF_IO_LOCK:
        r = shelf_env.owner.post(_RENAME, json={"name": "Loras"})
        assert r.status_code == 409 and "move or an import" in r.text, r.text
    monkeypatch.setattr(shelf_env.server, "running_in_docker", lambda: True)
    assert shelf_env.owner.post(_RENAME, json={"name": "Loras"}).status_code == 403
    assert root.is_dir() and not (tmp_path / "Loras").exists()


def test_a_root_rename_waits_for_a_download_into_the_folder(
    shelf_env, tmp_path, monkeypatch
):
    root = tmp_path / "loras"
    root.mkdir()
    _seeded_folder_at(shelf_env.server, str(root))
    running = [{"status": "running", "folder_path": str(root)}]
    monkeypatch.setattr(model_downloads, "live_downloads", lambda: running)
    r = shelf_env.owner.post(_RENAME, json={"name": "Loras"})
    assert r.status_code == 409 and "downloading" in r.text, r.text
    assert root.is_dir() and not (tmp_path / "Loras").exists()
    # One into another folder, or one that has ended, is no reason to wait.
    running[0] = {"status": "running", "folder_path": str(tmp_path / "other")}
    assert shelf_env.owner.post(_RENAME, json={"name": "Loras"}).status_code == 200


def test_a_case_only_root_rename_is_not_refused_as_overlapping_itself(
    shelf_env, tmp_path, monkeypatch
):
    """Windows compares paths case-folded, so the folder's own row reads as the
    new path; that row must be left out of the overlap check."""

    def within_folded(path, base):
        path, base = path.casefold(), base.casefold()
        return path == base or path.startswith(base.rstrip(os.sep) + os.sep)

    monkeypatch.setattr(model_folders_routes, "path_is_within", within_folded)
    root, r = _rename_root(shelf_env, tmp_path, "LORAS")
    assert r.status_code == 200, r.text
    assert _folder_one(shelf_env)["path"] == str(tmp_path / "LORAS")


def test_a_root_rename_the_hub_refuses_is_renamed_back(
    shelf_env, tmp_path, monkeypatch
):
    root = tmp_path / "loras"
    root.mkdir()
    _seeded_folder_at(shelf_env.server, str(root))
    hub = shelf_env.server.hub

    def refuse():
        raise model_folders_routes.sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(hub, "transaction", refuse)
    r = shelf_env.owner.post(_RENAME, json={"name": "Loras"})
    monkeypatch.undo()
    assert r.status_code == 500, r.text
    assert root.is_dir() and not (tmp_path / "Loras").exists()
    assert _folder_one(shelf_env)["path"] == str(root)


def test_a_remote_owner_is_refused_the_root_rename(shelf_env, tmp_path):
    root = tmp_path / "loras"
    root.mkdir()
    _seeded_folder_at(shelf_env.server, str(root))
    assert_real_route(
        shelf_env.server.api,
        "POST",
        _RENAME,
        template=f"{API}/model-folders/{{folder_id}}/rename",
    )
    r = shelf_env.owner.post(_RENAME, json={"name": "Loras"}, headers=_xff("8.8.8.8"))
    assert r.status_code == 403 and "allow_remote_host_ops" in r.text, r.text
    assert root.is_dir()
    r = shelf_env.owner.post(_RENAME, json={"name": "Loras"}, headers=_xff(LAN_IPV4))
    assert r.status_code == 200, "the positive control: a LAN owner renames it"


# ---------------------------------------------------------------------------
# POST /model-folders/{id}/dirs/remove - removing a folder (#2207)
# ---------------------------------------------------------------------------

_REMOVE = f"{API}/model-folders/1/dirs/remove"


@pytest.fixture
def old_folder(shelf_env, tmp_path, request):
    """The seeded folder at a real directory holding ``old/``: one model, a
    note the shelf does not list, and a preview one level down. ``keep/`` is
    beside it, empty unless the test's copies put something there."""
    root = tmp_path / "loras"
    (root / "old" / "previews").mkdir(parents=True)
    (root / "keep").mkdir()
    (root / "old" / "lost.safetensors").write_bytes(b"m" * 300)
    (root / "old" / "notes.txt").write_bytes(b"n" * 20)
    (root / "old" / "previews" / "p.png").write_bytes(b"p" * 100)
    _seeded_folder_at(shelf_env.server, str(root))
    # Indirect parametrisation names other catalogued copies; each is written.
    copies = getattr(request, "param", None) or [
        (os.path.join("old", "lost.safetensors"), 300, "lost")
    ]
    for relpath, size, _key in copies:
        (root / relpath).write_bytes(b"m" * size)
    _set_copies(shelf_env, 1, copies)
    return root


def _model_of(shelf_env, relpath: str) -> int:
    return int(
        shelf_env.server.hub.fetchone(
            "SELECT model_id FROM model_file WHERE model_folder_id = 1 AND relpath = ?",
            (relpath,),
        )["model_id"]
    )


def _plan_removal(shelf_env, path: str = "old") -> dict:
    r = shelf_env.owner.post(_REMOVE, json={"path": path, "dry_run": True})
    assert r.status_code == 200, r.text
    return r.json()


def test_the_removal_dry_run_lists_every_file_largest_first_and_removes_nothing(
    shelf_env, old_folder
):
    lost = _model_of(shelf_env, os.path.join("old", "lost.safetensors"))
    plan = _plan_removal(shelf_env)
    assert [(f["relpath"], f["size"], f["model_id"]) for f in plan["files"]] == [
        ("lost.safetensors", 300, lost),
        ("previews/p.png", 100, None),
        ("notes.txt", 20, None),
    ]
    assert (plan["file_count"], plan["bytes"], plan["name"]) == (3, 420, "old")
    assert plan["models"] == [
        {"id": lost, "name": "lost.safetensors", "elsewhere": False}
    ]
    assert plan["breaks"] == {"people": [], "sets": [], "workflows": []}
    assert plan["pictures"] == 0
    assert plan["copies"] == [
        {
            "folder_id": 1,
            "relpath": os.path.join("old", "lost.safetensors"),
            "model_id": lost,
            "size": 300,
        }
    ]
    assert len(plan["fingerprint"]) == 64
    assert (old_folder / "old" / "notes.txt").exists(), "a dry run removed something"
    assert _plan_removal(shelf_env)["fingerprint"] == plan["fingerprint"], (
        "the fingerprint is not a function of the folder"
    )


@pytest.mark.parametrize(
    "old_folder",
    [
        [
            (os.path.join("old", "lost.safetensors"), 300, "lost"),
            (os.path.join("keep", "lost.safetensors"), 300, "lost"),
        ]
    ],
    indirect=True,
)
def test_a_model_with_a_copy_elsewhere_breaks_nothing(shelf_env, old_folder):
    _attach(shelf_env.server, _h("dirs-1-lost"), "character", shelf_env.character_id)
    plan = _plan_removal(shelf_env)
    assert plan["models"][0]["elsewhere"] is True
    assert plan["breaks"] == {"people": [], "sets": [], "workflows": []}


def test_a_model_only_inside_breaks_its_person_set_and_workflow(shelf_env, old_folder):
    server = shelf_env.server
    _attach(server, _h("dirs-1-lost"), "character", shelf_env.character_id)
    _attach(server, _h("dirs-1-lost"), "set", shelf_env.set_id)
    try:
        _seed_recipe(server, "sh-remove", [("lora_name", "lost.safetensors")])
        _seed_workflow_of(server, "manual:wf-remove", "sh-remove")
        _seed_picture(server, "sh-remove")
        _seed_picture(server, "sh-remove")
        plan = _plan_removal(shelf_env)
    finally:
        _unseed_workflows(server)
        _wipe_recipes(server)
    assert plan["breaks"]["people"] == [
        {
            "id": shelf_env.character_id,
            "name": "Shelf Character",
            "models": ["lost.safetensors"],
        }
    ]
    assert plan["breaks"]["sets"] == [
        {"id": shelf_env.set_id, "name": "Shelf Set", "models": ["lost.safetensors"]}
    ]
    assert [w["id"] for w in plan["breaks"]["workflows"]] == ["manual:wf-remove"]
    assert plan["pictures"] == 2


def test_the_removal_plan_and_lora_owner_reads_answer_while_the_writer_is_held(
    shelf_env, old_folder
):
    """The removal dialog and the "whose LoRA is this" reads skip the writer.

    They queued on the single writer thread, so during an import each one
    waited for the batch in flight before it answered (#3254).
    """
    server = shelf_env.server
    digest = _h("dirs-1-lost")
    _attach(server, digest, "character", shelf_env.character_id)
    release_writer = threading.Event()
    writer_started = threading.Event()

    def long_low_slice(_session):
        writer_started.set()
        assert release_writer.wait(timeout=20)

    writer = server.vault.db.submit_task(long_low_slice, priority=DBPriority.LOW)
    executor = ThreadPoolExecutor(max_workers=4)
    try:
        assert writer_started.wait(timeout=20)
        plan = executor.submit(_plan_removal, shelf_env)
        hashes = executor.submit(
            model_shelf_service.character_lora_hashes, server.vault
        )
        people = executor.submit(
            model_shelf_service.lora_people, server.vault, [digest]
        )
        owners = executor.submit(model_shelf_service.lora_owners, server.vault)
        assert [p["id"] for p in plan.result(timeout=5)["breaks"]["people"]] == [
            shelf_env.character_id
        ]
        assert digest in hashes.result(timeout=5)
        assert people.result(timeout=5) == {shelf_env.character_id}
        assert owners.result(timeout=5)[digest] == {shelf_env.character_id}
        assert writer.done() is False
    finally:
        release_writer.set()
        executor.shutdown(wait=True)
        writer.result(timeout=5)


def test_a_model_whose_only_row_inside_is_missing_still_breaks_its_person(
    shelf_env, old_folder
):
    """The removal drops every row under the folder, whatever its state, and
    purges the models left with none, so the dry run weighs those too."""
    with shelf_env.server.hub.transaction() as conn:
        conn.execute(
            "UPDATE model_file SET state = 'missing' WHERE model_folder_id = 1"
        )
    _attach(shelf_env.server, _h("dirs-1-lost"), "character", shelf_env.character_id)
    plan = _plan_removal(shelf_env)
    assert [p["id"] for p in plan["breaks"]["people"]] == [shelf_env.character_id]
    assert plan["copies"] == [], "a missing row was offered to the move"


def test_a_stale_fingerprint_is_a_409_and_removes_nothing(
    shelf_env, old_folder, fake_trash
):
    plan = _plan_removal(shelf_env)
    (old_folder / "old" / "late.txt").write_bytes(b"written after the dialog opened")
    r = shelf_env.owner.post(
        _REMOVE, json={"path": "old", "expect": plan["fingerprint"]}
    )
    assert r.status_code == 409, r.text
    assert (old_folder / "old" / "lost.safetensors").exists()
    assert list(fake_trash.iterdir()) == []

    # A row that changes with the bytes left alone (a scan marking a copy
    # missing, or registering a file) is a change too: the purge acts on rows.
    plan = _plan_removal(shelf_env)
    with shelf_env.server.hub.transaction() as conn:
        conn.execute(
            "UPDATE model_file SET state = 'missing' WHERE model_folder_id = 1"
        )
    r = shelf_env.owner.post(
        _REMOVE, json={"path": "old", "expect": plan["fingerprint"]}
    )
    assert r.status_code == 409, r.text
    assert (old_folder / "old" / "lost.safetensors").exists()

    missing = shelf_env.owner.post(_REMOVE, json={"path": "old"})
    assert missing.status_code == 400, missing.text
    assert (old_folder / "old").is_dir(), "a removal without a fingerprint went ahead"


@pytest.mark.parametrize(
    "old_folder",
    [
        [
            (os.path.join("old", "lost.safetensors"), 300, "lost"),
            (os.path.join("old", "twin.safetensors"), 50, "twin"),
            (os.path.join("keep", "twin.safetensors"), 50, "twin"),
        ]
    ],
    indirect=True,
)
@pytest.mark.parametrize("permanent", [False, True], ids=["trash", "permanent"])
def test_a_folder_goes_whole_and_takes_its_rows_and_its_last_copies(
    shelf_env, old_folder, fake_trash, permanent
):
    lost = _model_of(shelf_env, os.path.join("old", "lost.safetensors"))
    twin = _model_of(shelf_env, os.path.join("keep", "twin.safetensors"))
    plan = _plan_removal(shelf_env)

    r = shelf_env.owner.post(
        _REMOVE,
        json={"path": "old", "permanent": permanent, "expect": plan["fingerprint"]},
    )
    assert r.status_code == 200, r.text
    assert r.json()["removed_models"] == [lost]
    assert r.json()["files_removed"] == 4
    assert not (old_folder / "old").exists()
    if permanent:
        assert list(fake_trash.iterdir()) == []
    else:
        # One entry, whole, so it restores whole.
        assert sorted(p.name for p in fake_trash.iterdir()) == ["old"]
        assert (fake_trash / "old" / "previews" / "p.png").exists()
        assert (fake_trash / "old" / "notes.txt").exists()
    assert (old_folder / "keep" / "twin.safetensors").exists()

    hub = shelf_env.server.hub
    assert hub.fetchone("SELECT id FROM model WHERE id = ?", (lost,)) is None
    assert [
        row["relpath"]
        for row in hub.fetchall(
            "SELECT relpath FROM model_file WHERE model_id = ?", (twin,)
        )
    ] == [os.path.join("keep", "twin.safetensors")], "the twin lost its other copy"


@pytest.mark.parametrize("permanent", [False, True], ids=["trash", "permanent"])
def test_a_symlinked_directory_inside_is_removed_as_a_link(
    shelf_env, old_folder, fake_trash, tmp_path, permanent
):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "theirs.safetensors").write_bytes(b"o" * 999)
    try:
        os.symlink(outside, old_folder / "old" / "elsewhere")
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"cannot make a directory symlink here: {exc}")

    plan = _plan_removal(shelf_env)
    listed = {f["relpath"]: f for f in plan["files"]}
    assert "elsewhere" in listed and listed["elsewhere"]["link"] is True
    assert "elsewhere/theirs.safetensors" not in listed, (
        "the walk followed a link out of the folder"
    )

    r = shelf_env.owner.post(
        _REMOVE,
        json={"path": "old", "permanent": permanent, "expect": plan["fingerprint"]},
    )
    assert r.status_code == 200, r.text
    assert (outside / "theirs.safetensors").read_bytes() == b"o" * 999, (
        "the removal reached through the link"
    )


def test_a_junction_is_listed_as_a_link_and_never_walked(tmp_path, monkeypatch):
    """Without ``os.path.isjunction`` (Python 3.11), a junction is told by its
    reparse tag. Simulated here: a directory whose ``lstat`` carries the tag."""
    (tmp_path / "junction").mkdir()
    (tmp_path / "junction" / "theirs.txt").write_bytes(b"not ours")
    junction = str(tmp_path / "junction")
    real_lstat = os.lstat

    def lstat(path, *args, **kwargs):
        if os.fspath(path) == junction:
            return SimpleNamespace(
                st_mode=stat.S_IFDIR,
                st_size=0,
                st_mtime_ns=0,
                st_reparse_tag=JUNCTION_TAG,
            )
        return real_lstat(path, *args, **kwargs)

    monkeypatch.delattr(os.path, "isjunction", raising=False)
    monkeypatch.setattr(os, "lstat", lstat)
    listing = model_files_routes._folder_listing(str(tmp_path))
    assert [(relpath, link) for relpath, _size, _mtime, link in listing] == [
        ("junction", True)
    ]


def test_a_folder_removal_through_a_link_is_refused(shelf_env, old_folder, tmp_path):
    try:
        os.symlink(tmp_path, old_folder / "link")
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"cannot make a directory symlink here: {exc}")
    via_link = shelf_env.owner.post(_REMOVE, json={"path": "link", "dry_run": True})
    assert via_link.status_code == 400, via_link.text


def test_a_folder_removal_is_refused_where_a_folder_move_is(shelf_env, old_folder):
    root = shelf_env.owner.post(_REMOVE, json={"path": "", "dry_run": True})
    assert root.status_code == 400, root.text

    with shelf_env.server.hub.transaction() as conn:
        conn.execute(
            "INSERT INTO model_folder (path, kind, movable, created_at) "
            "VALUES (?, 'user', 'per_item', '2026-08-09T00:00:00Z')",
            (str(old_folder / "old" / "previews"),),
        )
    holds_one = shelf_env.owner.post(_REMOVE, json={"path": "old", "dry_run": True})
    assert holds_one.status_code == 409, holds_one.text

    with shelf_env.server.hub.transaction() as conn:
        conn.execute("UPDATE model_folder SET movable = 'root_only' WHERE id = 1")
    locked = shelf_env.owner.post(_REMOVE, json={"path": "keep", "dry_run": True})
    assert locked.status_code == 409, locked.text
    assert (old_folder / "old" / "lost.safetensors").exists()


def test_a_share_token_cannot_remove_a_folder(shelf_env, old_folder, fake_trash):
    plan = _plan_removal(shelf_env)
    body = {"path": "old", "expect": plan["fingerprint"]}
    assert_real_route(shelf_env.server.api, "POST", _REMOVE)
    for description, restriction in (
        ("remove scoped probe", {"resource_type": "character", "resource_id": 1}),
        ("remove unscoped probe", {}),
    ):
        token = mint_read_token(shelf_env.owner, description, **restriction)
        client = bearer_client(shelf_env.server, token)
        assert client.get(f"{API}/pictures").status_code == 200, (
            f"{description} is dead; the refusal below would prove nothing"
        )
        r = client.post(_REMOVE, json=body)
        assert r.status_code == 403, f"a share token removed a folder: {r.text}"
    assert (old_folder / "old").is_dir(), "a refused call still removed the folder"
    # Positive control: the owner is not blocked on the same call.
    assert shelf_env.owner.post(_REMOVE, json=body).status_code == 200


# ---------------------------------------------------------------------------
# GET /model-folders/comfyui-reads - where ComfyUI loads each kind from (#2205)
# ---------------------------------------------------------------------------

_READS = f"{API}/model-folders/comfyui-reads"


@pytest.fixture
def comfyui_at(shelf_env, monkeypatch):
    """Point the owner's ComfyUI at a stand-in on this computer.

    Returns a setter taking what ``/internal/folder_paths`` answers (a dict, or
    an exception to raise) and where ``locate`` places ComfyUI; the URLs asked
    are recorded on it. The save's own folder registration runs in a thread
    and reads ``/internal/folder_paths`` through ``comfyui_service``, not this
    module's name, at the address the stub ``locate`` pins; that read is
    refused, so it finds nothing to add and opens no socket.
    """
    asked: list[str] = []
    state = {"answer": {}, "where": "this_computer"}

    def locate(url):
        return state["where"], "http://127.0.0.1:18188/"

    def folder_paths(url):
        asked.append(url)
        if isinstance(state["answer"], Exception):
            raise state["answer"]
        return state["answer"]

    monkeypatch.setattr(
        model_folders_routes, "comfyui_link_service", SimpleNamespace(locate=locate)
    )
    monkeypatch.setattr(model_folders_routes, "comfyui_folder_paths", folder_paths)

    def refuse(url, **kwargs):
        raise comfyui_service.requests.ConnectionError("refused")

    monkeypatch.setattr(comfyui_service, "comfyui_folder_paths", refuse)
    r = shelf_env.owner.patch(
        f"{API}/users/me/config", json={"comfyui_url": "http://localhost:18193"}
    )
    assert r.status_code == 200, r.text

    def setter(answer, where="this_computer"):
        state["answer"], state["where"] = answer, where

    setter.asked = asked
    yield setter
    shelf_env.owner.patch(f"{API}/users/me/config", json={"comfyui_url": ""})


def test_comfyui_reads_match_each_category_to_a_registered_folder(
    shelf_env, tmp_path, comfyui_at
):
    """A category path inside the folder reads from that subdirectory, mixed case
    and nested kept as the disk spells them; one around the folder reads it whole.
    A category outside every folder, one the shelf has no Type for, and a path
    no disk can hold (a NUL byte) are left out."""
    install = tmp_path / "ComfyUI"
    models = install / "models"
    for sub in ("Lora", "StableDiffusion/SDXL", "custom_nodes"):
        (models / sub).mkdir(parents=True)
    _seeded_folder_at(shelf_env.server, str(models))
    comfyui_at(
        {
            "loras": [str(models / "Lora")],
            "checkpoints": [str(models / "StableDiffusion" / "SDXL")],
            "diffusion_models": [str(install)],
            "vae": [str(tmp_path / "elsewhere" / "vae")],
            "upscale_models": [str(models / "Lora") + "\x00"],
            "custom_nodes": [str(models / "custom_nodes")],
            "clip": "not a list",
        }
    )

    r = shelf_env.owner.get(_READS)
    assert r.status_code == 200, r.text
    assert r.json() == {
        "known": True,
        "reads": [
            # ComfyUI names a file here `models/<relpath>`: the prefix.
            {
                "folder_id": 1,
                "subpath": "",
                "prefix": "models",
                "category": "diffusion_models",
                "kind": "checkpoint",
            },
            {
                "folder_id": 1,
                "subpath": "Lora",
                "prefix": "",
                "category": "loras",
                "kind": "lora",
            },
            {
                "folder_id": 1,
                "subpath": "StableDiffusion/SDXL",
                "prefix": "",
                "category": "checkpoints",
                "kind": "checkpoint",
            },
        ],
    }
    assert comfyui_at.asked == ["http://127.0.0.1:18188"], (
        "asked somewhere other than the address locate vetted"
    )


def test_comfyui_reads_are_unknown_when_nothing_lands_in_a_registered_folder(
    shelf_env, tmp_path, comfyui_at
):
    """ComfyUI answered, but none of its folders is on the shelf. Saying `known`
    here would call every model on the shelf misplaced."""
    (tmp_path / "shelf").mkdir()
    _seeded_folder_at(shelf_env.server, str(tmp_path / "shelf"))
    comfyui_at({"loras": [str(tmp_path / "comfy" / "loras")]})

    r = shelf_env.owner.get(_READS)
    assert r.status_code == 200, r.text
    assert r.json() == {"known": False, "reads": []}
    assert comfyui_at.asked, "the stand-in was never asked; nothing was measured"


def test_comfyui_reads_are_unknown_when_comfyui_cannot_be_asked(
    shelf_env, tmp_path, comfyui_at
):
    """Unreachable, or on another machine (whose paths name another disk, so it
    is not even asked), or not set at all: no marks rather than guessed ones."""
    _seeded_folder_at(shelf_env.server, str(tmp_path))
    comfyui_at(comfyui_service.requests.ConnectionError("refused"))
    r = shelf_env.owner.get(_READS)
    assert r.status_code == 200, r.text
    assert r.json() == {"known": False, "reads": []}
    assert len(comfyui_at.asked) == 1

    comfyui_at({"loras": [str(tmp_path)]}, where="docker_host")
    assert shelf_env.owner.get(_READS).json() == {"known": False, "reads": []}
    assert len(comfyui_at.asked) == 1, "a ComfyUI on another machine was asked"

    shelf_env.owner.patch(f"{API}/users/me/config", json={"comfyui_url": ""})
    comfyui_at({"loras": [str(tmp_path)]})
    assert shelf_env.owner.get(_READS).json() == {"known": False, "reads": []}
    assert len(comfyui_at.asked) == 1, "asked with no ComfyUI set"


def test_comfyui_reads_are_local_owner_only_and_refuse_share_tokens(
    shelf_env, tmp_path, monkeypatch, comfyui_at
):
    _seeded_folder_at(shelf_env.server, str(tmp_path))
    comfyui_at({"loras": [str(tmp_path)]})
    assert_real_route(shelf_env.server.api, "GET", _READS)
    r = shelf_env.owner.get(_READS)
    assert r.status_code == 200 and r.json()["known"], (
        "the owner cannot read it either; the refusals below would prove nothing"
    )

    # Both READ belts are emptied, so every refusal below is the gate's own.
    monkeypatch.setattr(auth, "READ_BLOCKED_GET_PATHS", frozenset())
    monkeypatch.setattr(auth, "READ_BLOCKED_GET_PREFIXES", ())
    scoped = mint_read_token(
        shelf_env.owner,
        "comfyui reads probe",
        resource_type="character",
        resource_id=shelf_env.character_id,
    )
    unscoped = mint_read_token(shelf_env.owner, "comfyui reads global read")
    for name, token in (("resource-scoped", scoped), ("unscoped READ", unscoped)):
        client = bearer_client(shelf_env.server, token)
        assert client.get(f"{API}/pictures").status_code == 200, (
            f"the {name} token is dead; the refusal below would prove nothing"
        )
        r = client.get(_READS)
        assert r.status_code == 403, (
            f"a {name} share token read ComfyUI's folders: {r.status_code} {r.text}"
        )

    assert shelf_env.owner.get(_READS, headers=_xff(LAN_IPV4)).status_code == 200
    r = shelf_env.owner.get(_READS, headers=_xff("8.8.8.8"))
    assert r.status_code == 403, r.text
    assert "allow_remote_host_ops" in r.text, r.text


# ===========================================================================
# POST /models/base-model-lookup - empty base models from Civitai (#1517)
# ===========================================================================


@pytest.fixture
def no_civitai_pause(monkeypatch):
    monkeypatch.setattr(model_shelf_service, "CIVITAI_PAUSE_SECONDS", 0)


def _base_model_columns(shelf_env, model_id) -> tuple:
    row = shelf_env.server.hub.fetchone(
        "SELECT base_model, base_model_canonical, base_model_source FROM model "
        "WHERE id = ?",
        (model_id,),
    )
    return tuple(row)


def test_lookup_fills_only_an_empty_row_nobody_ruled_on(shelf_env, no_civitai_pause):
    ids = shelf_env.model_ids
    hub = shelf_env.server.hub
    noname, dana = ids["sd_xl_noname.safetensors"], ids["dana.safetensors"]
    # The owner's "none of these": base_model NULL, source `user`.
    model_shelf_service.update_models(hub, [dana], {"base_model": None})
    # A header that names the model only through `modelspec.architecture`.
    declared = _add_model(shelf_env, "checkpoint", "spec.safetensors", _h("spec"))
    with hub.transaction() as conn:
        conn.execute(
            "UPDATE model SET base_model_canonical = 'SDXL 1.0', "
            "base_model_source = 'declared' WHERE id = ?",
            (declared,),
        )
    engine = _add_model(shelf_env, "engine", "tagger.onnx", _h("engine"))
    asked = []

    def lookup(sha256):
        asked.append(sha256)
        return "SDXL 1.0"

    selection = [
        noname,
        dana,
        ids["alice.safetensors"],
        ids["mystery.safetensors"],
        ids["huge_unhashed.safetensors"],
        declared,
        engine,
        999999,
    ]
    result = model_shelf_service.fill_base_models_online(hub, selection, lookup)

    assert asked == [ADAPTER_NO_BASE], "a row that was not eligible was asked about"
    assert result["filled"] == [{"id": noname, "base_model": "SDXL 1.0"}]
    assert result["skipped"] == [
        {"id": dana, "reason": "owner_set"},
        {"id": ids["alice.safetensors"], "reason": "already_set"},
        {"id": ids["mystery.safetensors"], "reason": "not_a_model"},
        {"id": ids["huge_unhashed.safetensors"], "reason": "no_hash"},
        {"id": declared, "reason": "already_set"},
        {"id": engine, "reason": "not_a_model"},
        {"id": 999999, "reason": "unknown_id"},
    ]
    assert result["not_found"] == [] and result["not_asked"] == []
    assert _base_model_columns(shelf_env, noname) == ("SDXL 1.0", "SDXL 1.0", "civitai")
    assert _base_model_columns(shelf_env, dana) == (None, None, "user")
    assert _base_model_columns(shelf_env, declared) == (None, "SDXL 1.0", "declared")
    assert _base_model_columns(shelf_env, ids["alice.safetensors"])[0] == "SDXL 1.0"


@pytest.mark.parametrize("owner_value", [None, "Pony"])
def test_an_owner_ruling_landing_during_the_lookup_wins(
    shelf_env, no_civitai_pause, owner_value
):
    """The write repeats the eligibility: a clear (`None`) is the case only the
    `<> 'user'` guard catches, since the base model is still NULL after it."""
    hub = shelf_env.server.hub
    noname = shelf_env.model_ids["sd_xl_noname.safetensors"]

    def lookup(sha256):
        model_shelf_service.update_models(hub, [noname], {"base_model": owner_value})
        return "Flux.1 dev"

    result = model_shelf_service.fill_base_models_online(hub, [noname], lookup)

    assert result["filled"] == []
    assert result["skipped"] == [{"id": noname, "reason": "owner_set"}]
    assert _base_model_columns(shelf_env, noname) == (
        owner_value,
        model_shelf_service.fold(owner_value),
        "user",
    )


def test_a_header_identification_landing_during_the_lookup_wins(
    shelf_env, no_civitai_pause
):
    hub = shelf_env.server.hub
    noname = shelf_env.model_ids["sd_xl_noname.safetensors"]

    def lookup(sha256):
        with hub.transaction() as conn:
            conn.execute(
                "UPDATE model SET base_model_canonical = 'SDXL 1.0', "
                "base_model_source = 'declared' WHERE id = ?",
                (noname,),
            )
        return "Pony"

    result = model_shelf_service.fill_base_models_online(hub, [noname], lookup)

    assert result["skipped"] == [{"id": noname, "reason": "already_set"}], (
        "a header that won the race was reported as the owner's ruling"
    )
    assert _base_model_columns(shelf_env, noname) == (None, "SDXL 1.0", "declared")


def test_the_first_unreachable_answer_stops_the_batch(shelf_env, no_civitai_pause):
    ids = shelf_env.model_ids
    third = _add_model(shelf_env, "checkpoint", "third.safetensors", _h("third"))
    selection = [ids["sd_xl_noname.safetensors"], ids["dana.safetensors"], third]
    asked = []

    def lookup(sha256):
        asked.append(sha256)
        if len(asked) == 2:
            raise civitai_lookup.LookupUnavailable("HTTP 503")
        return None

    result = model_shelf_service.fill_base_models_online(
        shelf_env.server.hub, selection, lookup
    )

    assert asked == [ADAPTER_NO_BASE, ADAPTER_NO_BASE_2], "it kept asking"
    assert result["not_found"] == [selection[0]]
    assert result["not_asked"] == selection[1:]
    assert result["filled"] == [] and result["skipped"] == []


def test_a_spent_time_budget_stops_the_batch(shelf_env, monkeypatch):
    monkeypatch.setattr(model_shelf_service, "CIVITAI_BUDGET_SECONDS", -1)
    selection = [
        shelf_env.model_ids["sd_xl_noname.safetensors"],
        shelf_env.model_ids["dana.safetensors"],
    ]
    asked = []

    result = model_shelf_service.fill_base_models_online(
        shelf_env.server.hub, selection, asked.append
    )

    assert asked == [] and result["not_asked"] == selection


def test_a_civitai_answer_reaches_the_companion_ladder(shelf_env, no_civitai_pause):
    hub = shelf_env.server.hub
    noname = shelf_env.model_ids["sd_xl_noname.safetensors"]
    dana = shelf_env.model_ids["dana.safetensors"]
    labels = {ADAPTER_NO_BASE: "sdxl", ADAPTER_NO_BASE_2: "Brand New Base"}
    model_shelf_service.fill_base_models_online(hub, [noname, dana], labels.get)

    rows = {
        row["id"]: row
        for row in hub.fetchall(
            "SELECT id, base_model, base_model_canonical, base_model_source "
            "FROM model WHERE id IN (?, ?)",
            (noname, dana),
        )
    }
    assert model_shelf_service.known_base_model(rows[noname]) == "SDXL 1.0"
    # A label PixlStash does not know is stored verbatim and still answers.
    assert rows[dana]["base_model_canonical"] is None
    assert model_shelf_service.known_base_model(rows[dana]) == "Brand New Base"


def test_a_header_declaration_replaces_civitai_and_a_filename_does_not(
    shelf_env, no_civitai_pause
):
    hub = shelf_env.server.hub
    noname = shelf_env.model_ids["sd_xl_noname.safetensors"]
    model_shelf_service.fill_base_models_online(hub, [noname], lambda _: "SDXL 1.0")

    def scan_finds(canonical, source):
        record = SimpleNamespace(
            base_model_canonical=canonical, base_model_source=source
        )
        with hub.transaction() as conn:
            ModelFolderScanner._write_identification(conn, noname, record)
        return _base_model_columns(shelf_env, noname)[1:]

    assert scan_finds("Pony Diffusion V6 XL", "filename") == ("SDXL 1.0", "civitai")
    assert scan_finds("Illustrious", "declared") == ("Illustrious", "declared")


def _civitai_answers(monkeypatch, status=200, body=None):
    """Stand in for civitai.com; nothing in this module reaches the network."""
    sent = []

    def get(url, **kwargs):
        sent.append(url)
        return SimpleNamespace(status_code=status, json=lambda: body)

    monkeypatch.setattr(civitai_lookup.requests, "get", get)
    return sent


def test_the_lookup_route_fills_and_answers_with_the_receipt(
    shelf_env, monkeypatch, no_civitai_pause
):
    sent = _civitai_answers(monkeypatch, body={"baseModel": " Illustrious "})
    digest = hashlib.sha256(b"a lora nobody named").hexdigest()
    lora = _add_model(shelf_env, "adapter", "plain.safetensors", digest, kind="lora")
    alice = shelf_env.model_ids["alice.safetensors"]
    # The seed's readable stand-in hashes are not hex, as no real row's is.
    not_hex = shelf_env.model_ids["sd_xl_noname.safetensors"]

    r = shelf_env.owner.post(
        f"{API}/models/base-model-lookup", json={"ids": [lora, alice, not_hex]}
    )

    assert r.status_code == 200, r.text
    assert r.json() == {
        "filled": [{"id": lora, "base_model": "Illustrious"}],
        "not_found": [],
        "skipped": [
            {"id": alice, "reason": "already_set"},
            {"id": not_hex, "reason": "no_hash"},
        ],
        "not_asked": [],
    }
    assert sent == [civitai_lookup.CIVITAI_BY_HASH.format(sha256=digest)]
    assert _base_model_columns(shelf_env, lora)[0] == "Illustrious"


def test_the_lookup_route_refuses_what_it_must_not_ask_about(
    shelf_env, monkeypatch, no_civitai_pause
):
    sent = _civitai_answers(monkeypatch, body={"baseModel": "SDXL 1.0"})
    noname = shelf_env.model_ids["sd_xl_noname.safetensors"]
    engine = _add_model(shelf_env, "engine", "tagger.onnx", _h("engine"))
    path = f"{API}/models/base-model-lookup"

    r = shelf_env.owner.post(path, json={"ids": list(range(1, 102))})
    assert r.status_code == 422, r.text
    r = shelf_env.owner.post(path, json={"ids": [noname, engine]})
    assert r.status_code == 409, r.text
    monkeypatch.setenv("PIXLSTASH_DEMO_MODE", "1")
    r = shelf_env.owner.post(path, json={"ids": [noname]})
    assert r.status_code == 409, r.text
    assert sent == [], "a refused call still asked Civitai"
    assert _base_model_columns(shelf_env, noname)[0] is None
