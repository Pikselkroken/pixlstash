"""Security tests for READ-scoped API tokens.

Coverage
--------
1. Read token cannot perform any write operation (POST/PUT/PATCH/DELETE).
2. Read token cannot access owner-only data (config, token list, server config).
3. Read token scoped to one resource cannot read a different resource, including
   via the ComfyUI stack-member filter on /pictures, /pictures/stream and
   /pictures/count (see TestComfyuiFilterCannotEscapeTokenScope).
4. Expired read token is rejected.
5. ALL-scope bearer token scoped-token checks (READ token cannot create tokens).
6. Unauthenticated login endpoint brute-force lockout (≥5 failures → 429).
7. Global rate limiter blocks the unauthenticated login path after _LIMIT hits.
8. All picture data uploaded before token issuance survives every attack attempt
   intact (scores, filenames).
9. A request body over the server-wide limit is refused with 413 before the
   route reads it all, on the login page and the read-safe POSTs alike; the
   import and search uploads that bound their own bodies are left to them.

Environment sharing
-------------------
Booting a Server and pushing a library through the import pipeline costs
seconds; the assertions those libraries serve cost milliseconds. This module
therefore builds each of the three library shapes it needs **once per module**
(``_picture_library_env``, ``_two_set_env``, ``_comfyui_stack_env``) and resets
per test. Module scope rather than class scope because ``--ci-shard``
(tests/conftest.py) partitions *individual tests*, so a class-scoped fixture is
rebuilt once per shard per class and barely amortises.

What is emphatically **not** shared is the credential. Every per-test fixture
below deletes every token row, drops every session, flushes the token cache
(bumping its revocation epoch), clears the login lockout and the rate-limit
window, and then re-establishes the owner session from a fresh login before
minting the token the test will use.

Two separate things make that safe, and it is worth not confusing them. The
load-bearing one is structural: authentication runs as middleware *before*
routing, so a revoked, expired or absent credential is answered **401** on
every endpoint shape this module touches, while a live-but-wrong-scope
credential is answered 403/404 by the authz gate. A dead credential therefore
cannot satisfy any of the assertions below, all of which require 403 or 404.
The per-test wipe is defence in depth on top of that - it stops one test's
token from being the one a later test unknowingly exercises - and the in-scope
positive control below is what proves the credential is live rather than
assuming it.

Each per-test fixture also re-proves the environment before the test body runs:
the freshly minted token is exercised on an **in-scope read** (the positive
control adjacent to every negative one), and the library's **identity** - which
picture ids exist, which set holds which, which scores they carry - is
re-checked. Identity, never counts: a missing object answers a request the same
way a scope refusal does. These checks live in the fixture rather than in a
trailing "canary" test because the shard split would leave such a test watching
only its own shard.

Two classes deliberately keep a per-test Server: ``TestLoginBruteForce`` and
``TestRateLimiter`` exist to assert on server-lifetime lockout and rate-limit
state, which is the one thing a shared server cannot honestly provide. They
never import a picture, so they only pay the (cheap) boot.
"""

import asyncio
import contextlib
import io
import json
import logging
import os
import tempfile
import time
import zipfile
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlmodel import Session, delete, select, update
from starlette.datastructures import URL
from starlette.requests import HTTPConnection

import pixlstash.authz.membership as membership_module
import pixlstash.routes.pictures._character_likeness as likeness_module
import pixlstash.routes._helpers as helpers_module
import pixlstash.routes.picture_sets as picture_sets_module
import pixlstash.routes.pictures._listing as listing_module
import pixlstash.utils.rate_limiter as rl_module
from pixlstash.db_models import (
    Character,
    CharacterProjectMember,
    DedupGroup,
    DedupGroupMember,
    Face,
    LibrarySettings,
    Picture,
    PictureLikeness,
    PictureProjectMember,
    PictureSet,
    PictureSetMember,
    PictureSetProjectMember,
    PictureStack,
    Project,
    ReferenceFolder,
    Tag,
    UserToken,
)
from pixlstash.hub.workflow_group_writes import create_manual_workflow
from pixlstash.hub.workflows import record_api_graph
from pixlstash.server import Server
from pixlstash.services.workflow_hash import asset_reference, normalized_filename
from pixlstash.utils.image_processing.image_utils import ImageUtils
from pixlstash.utils.rate_limiter import RateLimitMiddleware
from pixlstash.utils.service.picture_stats import clear_stats_cache
from tests.authz_guard import assert_real_route
from tests.utils import (
    backdate_token_expiry,
    bearer_client,
    let_next_insert_reuse_id,
    mint_read_token,
    sqlite_variable_limit,
    upload_pictures_and_wait,
)
from tests.workflow_graphs import make_graph

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

API = "/api/v1"


# A tiny valid PNG produced in-memory so tests that need a fresh image don't
# depend on disk files.
def _make_png_bytes(width: int = 32, height: int = 32) -> bytes:
    img = Image.new("RGB", (width, height), color=(100, 149, 237))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


# How many pictures the shared fixture library holds. Every assertion in this
# module is count-agnostic (`picture_ids[0]`, `picture_ids[:2]`, or "iterate
# them all"), and the manual scores below cycle 1-5, so five is the smallest
# library that still exercises the full score range AND leaves a
# single-picture share token narrowing a library strictly larger than its
# scope - which is the property the isolation tests actually assert.
_FIXTURE_PICTURE_COUNT = 5


def _good_picture_files() -> list[tuple[str, bytes, str]]:
    """Return (filename, bytes, content_type) tuples for the fixture library.

    These are generated in-memory rather than read from ``pictures/good/``.
    That directory is 19 MB of real photographs across 12 files, and
    ``_setup_server_with_pictures`` runs per test function - so the old version
    pushed 19 MB through the full import pipeline (embedding, face detection,
    tagging) 33 times per run of this module, to assert things like "a READ
    token gets 403 on POST /pictures/apply-scores".

    Nothing here reads image *content*: the two tests that touch a face- or
    likeness-bearing path stub the ML helpers outright (see
    ``test_picture_scoped_token_cannot_widen_via_character_likeness_sort`` and
    ``test_character_membership_does_not_leak_faces``), and every other
    assertion is about status codes, scoping and scores. The sibling helper
    ``_setup_two_picture_sets`` in this same module already uses generated
    PNGs for exactly this reason.

    Each image differs in size and colour so the importer's duplicate/hash
    detection keeps them as distinct pictures rather than collapsing them.
    """
    results: list[tuple[str, bytes, str]] = []
    for index in range(_FIXTURE_PICTURE_COUNT):
        width = 32 + index * 8
        height = 32 + index * 4
        img = Image.new(
            "RGB", (width, height), color=(20 + index * 40, 60, 200 - index * 30)
        )
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        results.append((f"fixture_{index:02d}.png", buf.getvalue(), "image/png"))
    return results


def _fixture_scores(picture_ids: list) -> dict[str, int]:
    """Manual scores (1-5) assigned to the fixture library, keyed by id string.

    Shared so a test can assert the library survived an attack without
    re-deriving the mapping ``_setup_server_with_pictures`` applied.
    """
    return {str(pid): (i % 5) + 1 for i, pid in enumerate(picture_ids)}


def _setup_server_with_pictures(temp_dir: str):
    """Create a Server, log in, upload all good pictures, set random scores.

    Returns (server, authed_client, picture_ids, read_token_value).
    """
    config_path = f"{temp_dir}/server-config.json"
    server = Server(config_path)
    server.__enter__()

    # Use a fresh TestClient that keeps the session cookie.
    client = TestClient(server.api, raise_server_exceptions=True)

    # Set up credentials.
    r = client.post(
        f"{API}/login", json={"username": "owner", "password": "example-owner-password"}
    )
    assert r.status_code == 200, r.text

    # Upload the good pictures.
    picture_files = _good_picture_files()
    # The generator, not a directory listing: the message this replaced named
    # pictures/good/, which this helper has not read since it started building
    # its PNGs in memory. Every scoping assertion below is indexed off the
    # fixture count, so a short library would fail them for the wrong reason.
    assert len(picture_files) == _FIXTURE_PICTURE_COUNT, (
        f"the fixture library is {len(picture_files)} pictures, not "
        f"{_FIXTURE_PICTURE_COUNT}"
    )

    files = [("file", (name, data, ct)) for name, data, ct in picture_files]
    import_status = upload_pictures_and_wait(client, files, timeout_s=30)
    assert import_status["status"] == "completed", (
        f"Picture import failed: {import_status}"
    )

    # Fetch the imported picture IDs.
    r = client.get(f"{API}/pictures")
    assert r.status_code == 200, r.text
    picture_ids = [p["id"] for p in r.json()]
    assert picture_ids, "No pictures after import"

    # Assign manual scores (1–5) so we can verify they survive attacks.
    scores = _fixture_scores(picture_ids)
    r = client.post(
        f"{API}/pictures/apply-scores",
        json={"scores": scores, "only_unscored": False},
    )
    assert r.status_code == 200, r.text

    # Create a global READ token (no resource restriction).
    r = client.post(
        f"{API}/users/me/token",
        json={"description": "global read", "scope": "READ"},
    )
    assert r.status_code == 200, r.text
    read_token = r.json()["token"]

    return server, client, picture_ids, read_token


def _assert_pictures_intact(authed_client, original_ids: list, original_scores: dict):
    """Verify picture IDs and scores in the DB match what was set at setup."""
    r = authed_client.get(f"{API}/pictures")
    assert r.status_code == 200, r.text
    current = {str(p["id"]): p for p in r.json()}

    # All original pictures still present.
    for pid in original_ids:
        assert str(pid) in current, f"Picture {pid} missing after attack"

    # Scores must not have changed.
    for pid_str, expected_score in original_scores.items():
        actual_score = current[pid_str].get("score")
        assert actual_score == expected_score, (
            f"Score for picture {pid_str} was tampered: "
            f"expected {expected_score}, got {actual_score}"
        )


def _setup_two_picture_sets(tmp: str):
    """Create two picture sets with one picture each.

    Returns a namespace carrying the server, the owner client and the ids. The
    set-A share token is *not* minted here - ``TestResourceScopedReadTokenIsolation``
    re-mints it per test so no test can inherit another test's credential.
    """
    config_path = f"{tmp}/server-config.json"
    server = Server(config_path)
    server.__enter__()
    client = TestClient(server.api, raise_server_exceptions=True)

    r = client.post(
        f"{API}/login", json={"username": "owner", "password": "example-owner-password"}
    )
    assert r.status_code == 200, r.text

    # Upload two pictures.
    for png_bytes, name in [
        (_make_png_bytes(64, 64), "picA.png"),
        (_make_png_bytes(48, 48), "picB.png"),
    ]:
        import_status = upload_pictures_and_wait(
            client, [("file", (name, png_bytes, "image/png"))], timeout_s=15
        )
        assert import_status["status"] == "completed", f"Import failed: {import_status}"

    r = client.get(f"{API}/pictures")
    assert r.status_code == 200, r.text
    all_ids = [p["id"] for p in r.json()]
    assert len(all_ids) >= 2

    pic_a_id, pic_b_id = all_ids[0], all_ids[1]

    # Create two picture sets.
    r = client.post(f"{API}/picture_sets", json={"name": "Set A"})
    assert r.status_code == 200, r.text
    set_a_id = r.json()["picture_set"]["id"]

    r = client.post(f"{API}/picture_sets", json={"name": "Set B"})
    assert r.status_code == 200, r.text
    set_b_id = r.json()["picture_set"]["id"]

    # Add pictures to their respective sets.
    r = client.post(f"{API}/picture_sets/{set_a_id}/members/{pic_a_id}")
    assert r.status_code in {200, 201, 204}, r.text

    r = client.post(f"{API}/picture_sets/{set_b_id}/members/{pic_b_id}")
    assert r.status_code in {200, 201, 204}, r.text

    # A project that actually exists, so the cross-resource-type refusals below
    # are measured against a real object. Aiming them at a made-up id would let
    # a plain "no such project" answer stand in for a scope refusal.
    r = client.post(f"{API}/projects", json={"name": "Real Project"})
    assert r.status_code in {200, 201}, r.text
    project_id = r.json()["id"]

    return SimpleNamespace(
        server=server,
        owner_client=client,
        set_a=set_a_id,
        set_b=set_b_id,
        pic_a=pic_a_id,
        pic_b=pic_b_id,
        project=project_id,
    )


# ---------------------------------------------------------------------------
# Shared environments and the per-test credential reset
# ---------------------------------------------------------------------------


def _stop_planner_and_settle(server, timeout_s: float = 120.0) -> None:
    """Stop *server*'s planner and wait out the work it already handed off.

    ``WorkPlanner.stop()`` stops the loop that FINDS work. It does not touch
    the ``TaskRunner``, which owns its own queues and worker threads, so a task
    the planner submitted seconds earlier is still queued or already executing
    when ``stop()`` returns - measured on this very fixture: one task on the
    GPU queue and a ``FaceExtractionTask`` running.

    That is what a shared module environment cannot survive. ``TagTask``
    deletes a picture's tags before writing its own, so a tagger still in
    flight lands inside a test body, wipes the ``tag-a-only`` row the test just
    posted, and leaves the tagger's own vocabulary in its place - which is
    exactly how ``test_list_all_tags_cannot_leak_out_of_scope_vocab`` failed on
    a CI runner slow enough to keep the pipeline alive that long, while passing
    on every machine fast enough to finish it during setup.

    Same shape as ``tests/test_picture_mutation_scope.py``'s pipeline settle:
    drain what is queued, then wait for what is running. Looped, because a
    finishing task's completion callback can submit its own follow-up.

    **The planner thread has to be dead before the queues mean anything.**
    ``stop()`` joins it for ``STOP_JOIN_TIMEOUT_S`` and then returns whether or
    not it exited; a pass slow enough on a loaded runner outlives that, and the
    loop then submits the ``TagTask`` its pass had found *after* this helper
    saw empty queues and returned. Exactly the failure described above, seen
    again with a pass that took eleven seconds. So the queues are only read
    once ``is_running()`` is false.
    """
    planner = server.vault._work_planner
    planner.stop()
    runner = server.vault._task_runner
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if planner.is_running():
            time.sleep(0.05)
            continue
        runner.cancel_pending_tasks()
        with runner._active_task_lock:
            active = list(runner._active_tasks.values())
        if not active and runner._queue.empty() and runner._gpu_queue.empty():
            return
        time.sleep(0.05)
    raise AssertionError(
        f"the import pipeline did not settle within {timeout_s}s; still "
        f"running: {active}"
    )


def _clear_rate_limit_window(server) -> None:
    """Empty the global rate limiter's sliding window on *server*.

    The limiter counts every request to an auth-excluded path, and
    ``POST /login`` is one - so the per-test re-login below is itself a counted
    event. Over a shared server those events accumulate inside the 60 s window
    and would eventually 429 the re-login (loudly, but for the wrong reason),
    and they would silently defang ``test_data_intact_after_rate_limit_barrage``
    by exhausting its patched limit before the barrage starts.

    The middleware instance only exists inside the built stack, so it is fetched
    by walking it. A miss raises rather than passing quietly: the reset would
    otherwise stop doing anything the day the middleware moves.
    """
    if server.api.middleware_stack is None:
        server.api.middleware_stack = server.api.build_middleware_stack()
    node = server.api.middleware_stack
    while node is not None:
        if isinstance(node, RateLimitMiddleware):
            with node._lock:
                node._buckets.clear()
            return
        node = getattr(node, "app", None)
    raise AssertionError(
        "RateLimitMiddleware not found in the app's middleware stack - the "
        "per-test rate-limit reset is no longer resetting anything"
    )


def _reset_owner_credentials(server, owner_client) -> None:
    """Destroy every credential this module minted, then re-establish the owner.

    Deleting the token rows, dropping the sessions and flushing the token cache
    (which bumps the revocation epoch) means no token minted by an earlier test
    can still authenticate anything: a test that reaches for one gets a 401, not
    a plausible-looking 403. The lockout counters and the rate-limit window are
    cleared because a test that hammers bad passwords or public paths would
    otherwise 429 the re-login below.

    The re-login is itself an assertion. It proves the owner password is still
    ``example-owner-password``, which is precisely what the "READ token cannot
    change the password" tests are protecting, and it fails loudly instead of
    letting a dirty environment masquerade as a scope refusal.
    """

    def _wipe(session: Session):
        session.exec(delete(UserToken))
        session.commit()

    server.hub_engine.run_task(_wipe)
    server.auth._clear_all_sessions()
    server.auth._flush_token_cache()
    server.auth.reset_login_failures()
    _clear_rate_limit_window(server)

    r = owner_client.post(
        f"{API}/login", json={"username": "owner", "password": "example-owner-password"}
    )
    assert r.status_code == 200, (
        f"owner re-login failed - the shared environment is dirty: {r.text}"
    )


def _prove_token_reads(server, token: str, path: str = "/pictures", **params) -> set:
    """Exercise *token* on an in-scope read and return the picture ids it saw.

    This is the positive control that sits in front of every negative assertion
    in this module: if the freshly minted token cannot read what it is entitled
    to, the refusals the test is about would prove nothing, and the fixture says
    so instead of letting the test pass.
    """
    r = TestClient(server.api).get(
        f"{API}{path}", headers={"Authorization": f"Bearer {token}"}, params=params
    )
    assert r.status_code == 200, (
        f"a fresh READ token cannot perform an in-scope read on {path} "
        f"({r.status_code}: {r.text}) - the refusals below would prove nothing"
    )
    body = r.json()
    if isinstance(body, dict):
        body = body["pictures"]
    return {row["id"] for row in body}


def _no_vector(_query):
    """Stand in for a text encoder: the stubbed search never compares vectors,
    so the query needs no model (and no model download)."""
    return None


def _echo_semantic_search(
    session, *_args, candidate_ids=None, select_fields=None, **_kw
):
    """Stand in for ``Picture.semantic_search``: every candidate the route
    resolved matches, so a search answers exactly with its candidate ids."""
    pics = Picture.find(session, id=candidate_ids, select_fields=select_fields)
    return [(pic, 1.0) for pic in pics]


@contextlib.contextmanager
def _stubbed_search(server):
    """Run ``/pictures/search`` without a model: the query encoders return
    nothing and every candidate the route resolved matches."""
    with (
        patch.object(Picture, "semantic_search", _echo_semantic_search),
        patch.object(server.vault, "generate_text_embedding", _no_vector),
        patch.object(server.vault, "generate_clip_text_embedding", _no_vector),
    ):
        yield


@pytest.fixture(scope="module")
def _picture_library_env():
    """One Server holding the five-picture scored fixture library.

    Every test served by this environment expects its writes to be *refused*,
    so the library is read-only in practice; anything that did land is caught by
    the ids-and-scores check in ``_SharedPictureLibrary.library_env`` before the
    next test asserts anything.

    Private on purpose: reach it through ``_SharedPictureLibrary``, never
    directly, or the test gets no credential reset and no integrity check.
    """
    with tempfile.TemporaryDirectory() as tmp:
        server, owner_client, picture_ids, _ = _setup_server_with_pictures(tmp)
        try:
            yield SimpleNamespace(
                server=server,
                owner_client=owner_client,
                picture_ids=picture_ids,
                scores=_fixture_scores(picture_ids),
            )
        finally:
            server.__exit__(None, None, None)


class _SharedPictureLibrary:
    """Mixin for the classes that run against ``_picture_library_env``.

    The reset is ``autouse`` so a test added later cannot opt out of it by
    forgetting to request the fixture; it still returns the environment so tests
    can take ``library_env`` as an argument.
    """

    @pytest.fixture(autouse=True)
    def library_env(self, _picture_library_env):
        env = _picture_library_env
        _reset_owner_credentials(env.server, env.owner_client)
        token = mint_read_token(env.owner_client, "per-test read")

        seen = _prove_token_reads(env.server, token)
        assert seen == set(env.picture_ids), (
            "the shared library no longer holds exactly the fixture pictures: "
            f"{sorted(seen)} != {sorted(env.picture_ids)}"
        )
        _assert_pictures_intact(env.owner_client, env.picture_ids, env.scores)

        return SimpleNamespace(
            server=env.server,
            owner_client=env.owner_client,
            picture_ids=env.picture_ids,
            scores=env.scores,
            read_token=token,
        )


@pytest.fixture(scope="module")
def _two_set_env():
    """One Server holding two single-picture sets, shared by the isolation tests.

    The planner is stopped once the two imports are done, and the work it has
    ALREADY handed to the runner is waited out - see
    {@link _stop_planner_and_settle}, which is the half this fixture used to
    skip. Nothing after setup imports a picture, so there is no legitimate work
    left here - but several of these tests hand-write ``Tag``, ``Character``
    and ``PictureStack`` rows, and a ``TagTask`` still in flight (it deletes a
    picture's tags before rewriting them) or a stack-cohesion sweep would
    clobber them. Same move as tests/test_smart_score_invalidation.py.

    Private on purpose: reach it through ``TestResourceScopedReadTokenIsolation.env``,
    never directly, or the test gets no reset and no integrity check.
    """
    with tempfile.TemporaryDirectory() as tmp:
        env = _setup_two_picture_sets(tmp)
        try:
            _stop_planner_and_settle(env.server)
            yield env
        finally:
            env.server.__exit__(None, None, None)


def _picture_set_members(server, set_id: int) -> set:
    """Read a picture set's membership straight from the DB."""

    def _read(session: Session):
        return set(
            session.exec(
                select(PictureSetMember.picture_id).where(
                    PictureSetMember.set_id == set_id
                )
            ).all()
        )

    return server.vault.db.run_task(_read)


def _reset_two_set_library(env) -> None:
    """Put the shared two-set library back on the shape its tests assume.

    Six kinds of row are written by tests in that class and would otherwise be
    inherited by the ones that follow:

    * tags - one test asserts a per-tag count *exactly*, so a leftover tag row
      turns that count into someone else's;
    * a character named ``Ref``, created by several tests;
    * a face named as ``Ref``, which goes before the character it references;
    * the ComfyUI model/LoRA vocab columns, seeded straight onto the pictures;
    * a stack spanning both sets;
    * project membership of a picture or a set;
    * a set's lock;
    * **set membership**. This one is the trap: forming a stack is
      stack-atomic for picture-set membership, so stacking ``pic_b`` onto
      ``pic_a`` pulls ``pic_b`` into Set A - and Set A is the scope every
      negative assertion in that class is measured against. Membership is
      therefore rebuilt from scratch, not just left alone.

    No foreign-key pragma is used. The statement order below leaves every
    reference satisfied at all times - children before parents, and the
    ``Picture`` rows detached from their stack *before* the stacks go - which
    makes deferral unnecessary. That is deliberate: with pysqlite a
    ``PRAGMA defer_foreign_keys = ON`` issued before any DML runs in its own
    autocommit transaction and is gone again by the time the DELETEs open
    theirs, so it can look like protection while providing none (measured in
    #821). An ordering that never needs the pragma cannot silently lose it.
    """

    def _wipe(session: Session):
        session.exec(delete(Tag))
        session.exec(delete(CharacterProjectMember))
        session.exec(delete(Face).where(Face.character_id.is_not(None)))
        session.exec(delete(Character))
        # Detach the pictures first so the stack rows are unreferenced.
        session.exec(
            update(Picture).values(
                stack_id=None,
                stack_position=None,
                comfyui_models=None,
                comfyui_loras=None,
            )
        )
        session.exec(delete(PictureStack))
        session.exec(delete(PictureProjectMember))
        session.exec(delete(PictureSetProjectMember))
        session.exec(update(PictureSet).values(locked=False))
        session.exec(delete(PictureSetMember))
        session.add(PictureSetMember(set_id=env.set_a, picture_id=env.pic_a))
        session.add(PictureSetMember(set_id=env.set_b, picture_id=env.pic_b))
        session.commit()

    env.server.vault.db.run_task(_wipe)


# The ComfyUI stack fixture. Which seeded pictures carry the filtered
# model/LoRA, and how the two stacks are laid out once ``_form_stacks`` runs
# (``*`` = matches the filter)::
#
#     shared stack : cover*  sibling_a*  sibling_b*
#     other stack  : quiet_cover   quiet_member*
#     loose        : lone*
#
# Only ``cover`` is ever inside the token's grant. ``quiet_cover`` is the one
# that must come back for the *owner* purely through the member branch.
STACK_MODEL = "shared-model.safetensors"
STACK_LORA = "shared-lora.safetensors"
STACK_FILTER_PARAMS = ("comfyui_model", "comfyui_lora")
_STACK_MATCHING = {"cover", "sibling_a", "sibling_b", "quiet_member", "lone"}
_SHARED_STACK = ("cover", "sibling_a", "sibling_b")
_OTHER_STACK = ("quiet_cover", "quiet_member")
_STACK_PATHS = {
    name: f"/home/owner/private/{name}.png"
    for name in (*_SHARED_STACK, *_OTHER_STACK, "lone")
}


def _seed_stack_pictures(server) -> dict:
    """Create the six unstacked pictures with their ComfyUI metadata.

    ``comfyui_models`` / ``comfyui_loras`` are pipeline-populated JSON columns
    with no owner-facing write API, so they are seeded directly via the DB task
    runner (same pattern as ``_seed_comfyui_vocab``).
    """

    def _seed(session):
        ids = {}
        for name, file_path in _STACK_PATHS.items():
            matching = name in _STACK_MATCHING
            pic = Picture(
                file_path=file_path,
                comfyui_models=json.dumps(
                    [STACK_MODEL if matching else "unrelated-model"]
                ),
                comfyui_loras=json.dumps(
                    [STACK_LORA if matching else "unrelated-lora"]
                ),
            )
            session.add(pic)
            session.commit()
            session.refresh(pic)
            ids[name] = pic.id
        return ids

    return server.vault.db.run_task(_seed)


def _form_stacks(server, ids: dict) -> None:
    """Stack the seeded pictures, keeping ``lone`` unstacked.

    Done in the DB rather than through the stack API so the stack can be formed
    at an arbitrary point relative to picture-set membership -- the set-scoped
    test below depends on forming it *after*.
    """

    def _stack(session):
        for names in (_SHARED_STACK, _OTHER_STACK):
            stack = PictureStack()
            session.add(stack)
            session.commit()
            session.refresh(stack)
            for position, name in enumerate(names):
                pic = session.get(Picture, ids[name])
                pic.stack_id = stack.id
                pic.stack_position = position
                session.add(pic)
        session.commit()

    server.vault.db.run_task(_stack)


def _stack_layout(server) -> dict:
    """Return ``{file_path: (stack members by file_path, position)}`` for the vault.

    Used as the shared ComfyUI environment's integrity check: it pins *which*
    pictures exist, where they live on disk and how they are stacked, rather
    than how many there are.
    """

    def _read(session: Session):
        rows = session.exec(
            select(Picture.file_path, Picture.stack_id, Picture.stack_position)
        ).all()
        return {path: (stack_id, position) for path, stack_id, position in rows}

    return server.vault.db.run_task(_read)


@pytest.fixture(scope="module")
def _comfyui_stack_env():
    """One Server holding the straddling ComfyUI stack fixture.

    Read-only for every test it serves: the pictures and stacks are written once
    here, directly in the DB, and only queried afterwards. The planner is stopped
    for the same reason as ``_two_set_env`` - these rows point at file paths that
    do not exist, and a warm sweep has no business rewriting them.

    Private on purpose: reach it through
    ``TestComfyuiFilterCannotEscapeTokenScope.env``, never directly, or the test
    gets no credential reset and no stack-layout check.
    """
    with tempfile.TemporaryDirectory() as tmp:
        server = Server(f"{tmp}/server-config.json")
        server.__enter__()
        try:
            owner_client = TestClient(server.api, raise_server_exceptions=True)
            r = owner_client.post(
                f"{API}/login",
                json={"username": "owner", "password": "example-owner-password"},
            )
            assert r.status_code == 200, r.text

            ids = _seed_stack_pictures(server)
            _form_stacks(server, ids)
            _stop_planner_and_settle(server)

            yield SimpleNamespace(server=server, owner_client=owner_client, ids=ids)
        finally:
            server.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# 0. An ALL-scope token cannot be restricted to a resource (F1/F3 footgun)
# ---------------------------------------------------------------------------


class TestAllScopeResourceTokenRejected(_SharedPictureLibrary):
    """Minting an ``ALL``+``resource_type`` token must be rejected.

    The auth middleware only builds ``request.state.token_scope`` for non-ALL
    scopes, so such a token would bypass every object-scope guard
    (``enforce_picture_scope`` / ``fetch_scope_allowed_picture_ids`` read
    ``token_scope``) *and* pass the owner-only token-creation check - it is a
    full owner token wearing a "restricted" label. See the F3 finding in
    docs/reviews/feature-slick-grid-updates.md.
    """

    def test_all_scope_with_resource_type_is_rejected(self, library_env):
        r = library_env.owner_client.post(
            f"{API}/users/me/token",
            json={
                "description": "sneaky scoped write token",
                "scope": "ALL",
                "resource_type": "picture",
                "resource_id": library_env.picture_ids[0],
            },
        )
        assert r.status_code == 400, (
            "ALL-scope token must not be restrictable to a resource, "
            f"got {r.status_code}: {r.text}"
        )

    def test_read_scope_with_resource_type_still_allowed(self, library_env):
        r = library_env.owner_client.post(
            f"{API}/users/me/token",
            json={
                "description": "legit resource share",
                "scope": "READ",
                "resource_type": "picture",
                "resource_id": library_env.picture_ids[0],
            },
        )
        assert r.status_code == 200, (
            f"READ resource share must still mint, got {r.status_code}: {r.text}"
        )

    def test_all_scope_without_resource_still_allowed(self, library_env):
        r = library_env.owner_client.post(
            f"{API}/users/me/token",
            json={"description": "owner token", "scope": "ALL"},
        )
        assert r.status_code == 200, (
            f"ALL owner token must still mint, got {r.status_code}: {r.text}"
        )


def _rescope(server, token: str, scope: str) -> str:
    """Force *token*'s hub row to *scope* and return the token unchanged.

    ``create_token`` allowlists ``ALL``/``READ``, so a token carrying any other
    scope has no mint path and the row has to be written directly - the row is
    the thing under test. The cache flush matters: the middleware answers from
    the token cache, so without it the request would still see ``READ``.

    **The write is verified, not assumed.** A ``READ`` token answers every
    refusal these tests assert on - the same 403 and the same
    ``"Token is read-only"`` body - so an UPDATE that matched no row (a renamed
    column, a changed prefix length, a token minted against a different hub)
    would leave all of them passing while testing nothing at all. The row is
    therefore read back and its scope asserted, which is the one thing that
    tells "the middleware refused the new scope" from "the new scope was never
    written".
    """
    prefix = token[:8]

    def _set(session: Session):
        result = session.exec(
            update(UserToken)
            .where(UserToken.token_prefix == prefix)
            .values(scope=scope)
        )
        session.commit()
        rows = session.exec(
            select(UserToken).where(UserToken.token_prefix == prefix)
        ).all()
        return result.rowcount, [row.scope for row in rows]

    rowcount, scopes = server.hub_engine.run_task(_set)
    assert rowcount == 1, (
        f"rescoping to {scope!r} matched {rowcount} token rows, not 1 - the "
        "refusals this token is about to be measured against would be the "
        "ordinary READ refusals, and would prove nothing"
    )
    assert scopes == [scope], (
        f"the token row reads back as {scopes} rather than [{scope!r}] - the "
        "scope under test was never written"
    )
    server.auth._flush_token_cache()
    return token


class TestUnknownScopeFailsClosed(_SharedPictureLibrary):
    """A scope the product does not recognise must be treated as read-only.

    The middleware used to refuse a write only for ``scope == "READ"``, so any
    other string - a misconfigured row, a forged one, a scope added in a later
    commit - skipped the refusal and reached every ``*_SCOPED`` mutation route,
    each of which is write-unreachable *solely* because of that comparison. It
    now keys on an explicit set of write-enabled scopes instead (issue #962).
    """

    def test_an_unknown_scope_cannot_write(self, library_env):
        token = _rescope(library_env.server, library_env.read_token, "BOGUS")

        # Positive control: the credential is live and reads what it is entitled
        # to, so the refusal below is a scope decision and not a dead token.
        assert _prove_token_reads(library_env.server, token) == set(
            library_env.picture_ids
        )

        r = TestClient(library_env.server.api).delete(
            f"{API}/pictures/{library_env.picture_ids[0]}",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert r.status_code == 403, (
            f"an unrecognised scope must not reach a mutation route, got {r.status_code}: {r.text}"
        )
        assert r.json()["detail"] == "Token is read-only"
        _assert_pictures_intact(
            library_env.owner_client, library_env.picture_ids, library_env.scores
        )

    def test_an_unknown_scope_cannot_read_the_blocked_get_paths(self, library_env):
        token = _rescope(library_env.server, library_env.read_token, "BOGUS")
        r = TestClient(library_env.server.api).get(
            f"{API}/filesystem/browse",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert r.status_code == 403, (
            f"the filesystem belt must hold for every scoped token, got {r.status_code}: {r.text}"
        )
        # The gate declares this path LOCAL_OWNER_ONLY and would answer 403 as
        # well, so the body is what proves the middleware belt is the refuser -
        # which is the half this change hoisted out of the ``READ`` branch.
        assert r.json()["detail"] == "Token is read-only"

    def test_a_read_safe_post_path_still_works_for_a_read_token(self, library_env):
        """Over-blocking is its own regression: the allowlist must still open."""
        r = TestClient(library_env.server.api).post(
            f"{API}/pictures/thumbnails",
            headers={"Authorization": f"Bearer {library_env.read_token}"},
            json={"picture_ids": library_env.picture_ids},
        )
        assert r.status_code == 200, (
            f"READ_SAFE_POST_PATHS must stay reachable for a READ token: {r.text}"
        )


# ---------------------------------------------------------------------------
# 1. READ token must not perform write operations
# ---------------------------------------------------------------------------


class TestReadTokenBlocksWrites(_SharedPictureLibrary):
    """A READ token must be rejected for every mutating HTTP method.

    The Server is shared (``_picture_library_env``) but the credential is not:
    ``library_env`` re-mints one per test, proves it works on an in-scope read,
    and re-checks the library's ids and scores first, so a 403 below can only
    mean "wrong scope".
    """

    def test_cannot_upload_picture(self, library_env):
        png = _make_png_bytes()
        r = TestClient(library_env.server.api).post(
            f"{API}/pictures/import",
            files=[("file", ("new.png", png, "image/png"))],
            headers={"Authorization": f"Bearer {library_env.read_token}"},
        )
        assert r.status_code == 403, (
            f"READ token should not be able to upload pictures, got {r.status_code}: {r.text}"
        )

    def test_cannot_delete_picture(self, library_env):
        target_id = library_env.picture_ids[0]
        r = TestClient(library_env.server.api).delete(
            f"{API}/pictures/{target_id}",
            headers={"Authorization": f"Bearer {library_env.read_token}"},
        )
        assert r.status_code == 403, (
            f"READ token should not delete pictures, got {r.status_code}: {r.text}"
        )

    def test_cannot_patch_picture_score(self, library_env):
        target_id = library_env.picture_ids[0]
        r = TestClient(library_env.server.api).patch(
            f"{API}/pictures/{target_id}",
            json={"score": 1},
            headers={"Authorization": f"Bearer {library_env.read_token}"},
        )
        assert r.status_code == 403, (
            f"READ token should not PATCH pictures, got {r.status_code}: {r.text}"
        )

    def test_cannot_batch_apply_scores(self, library_env):
        payload = {"scores": {str(pid): 1 for pid in library_env.picture_ids}}
        r = TestClient(library_env.server.api).post(
            f"{API}/pictures/apply-scores",
            json=payload,
            headers={"Authorization": f"Bearer {library_env.read_token}"},
        )
        assert r.status_code == 403, (
            f"READ token should not batch-set scores, got {r.status_code}: {r.text}"
        )

    def test_cannot_change_password(self, library_env):
        r = TestClient(library_env.server.api).post(
            f"{API}/users/me/auth",
            json={
                "current_password": "example-owner-password",
                "new_password": "example-hacked-password",
            },
            headers={"Authorization": f"Bearer {library_env.read_token}"},
        )
        assert r.status_code == 403, (
            f"READ token should not change password, got {r.status_code}: {r.text}"
        )

    def test_cannot_create_new_token(self, library_env):
        r = TestClient(library_env.server.api).post(
            f"{API}/users/me/token",
            json={"description": "escalated", "scope": "ALL"},
            headers={"Authorization": f"Bearer {library_env.read_token}"},
        )
        assert r.status_code == 403, (
            f"READ token should not create tokens, got {r.status_code}: {r.text}"
        )

    def test_cannot_delete_token(self, library_env):
        # The owner creates a second token to give us an ID to target.
        r2 = library_env.owner_client.post(
            f"{API}/users/me/token",
            json={"description": "victim token", "scope": "READ"},
        )
        assert r2.status_code == 200, r2.text
        victim_id = r2.json()["token_id"]

        r = TestClient(library_env.server.api).delete(
            f"{API}/users/me/token/{victim_id}",
            headers={"Authorization": f"Bearer {library_env.read_token}"},
        )
        assert r.status_code == 403, (
            f"READ token should not delete tokens, got {r.status_code}: {r.text}"
        )

    def test_cannot_upload_watermark(self, library_env):
        png = _make_png_bytes()
        r = TestClient(library_env.server.api).post(
            f"{API}/users/me/watermark",
            files=[("file", ("wm.png", png, "image/png"))],
            headers={"Authorization": f"Bearer {library_env.read_token}"},
        )
        assert r.status_code == 403, (
            f"READ token should not upload watermark, got {r.status_code}: {r.text}"
        )

    def test_cannot_patch_user_config(self, library_env):
        r = TestClient(library_env.server.api).patch(
            f"{API}/users/me/config",
            json={"max_vram_gb": 0},
            headers={"Authorization": f"Bearer {library_env.read_token}"},
        )
        assert r.status_code == 403, (
            f"READ token should not PATCH user config, got {r.status_code}: {r.text}"
        )

    def test_can_export_a_selection_but_not_to_a_host_folder(self, library_env):
        """POST /pictures/export carries the ids the GET export takes in its
        query, so a READ token may start it; the folder form writes to the
        host and stays closed."""
        folder = f"{API}/pictures/export/folder/selection"
        assert_real_route(library_env.server.api, "POST", folder)
        reader = bearer_client(library_env.server, library_env.read_token)
        body = {"picture_ids": library_env.picture_ids}

        r = reader.post(f"{API}/pictures/export", json=body)
        assert r.status_code == 200, r.text

        r = reader.post(folder, params={"destination": "/nonexistent"}, json=body)
        assert r.status_code == 403, r.text
        assert r.json()["detail"] == "Token is read-only"

    def test_cannot_restore_deleted_pictures(self, library_env):
        r = TestClient(library_env.server.api).post(
            f"{API}/pictures/scrapheap/restore",
            json={"picture_ids": library_env.picture_ids[:2]},
            headers={"Authorization": f"Bearer {library_env.read_token}"},
        )
        assert r.status_code == 403, (
            f"READ token should not restore pictures, got {r.status_code}: {r.text}"
        )

    def test_a_post_is_judged_by_the_path_the_router_matches(self, library_env):
        """A shortened ``request.url.path`` must not make a POST read-safe."""
        client = TestClient(library_env.server.api)
        headers = {"Authorization": f"Bearer {library_env.read_token}"}
        body = {"picture_ids": library_env.picture_ids}
        with patch.object(
            HTTPConnection, "url", property(_url_as_starlette_1_8_built_it)
        ):
            allowed = client.post(
                f"{API}/pictures/thumbnails", json=body, headers=headers
            )
            refused = client.post(
                f"{API}/pictures/thumbnails%3F", json=body, headers=headers
            )
        assert allowed.status_code == 200, allowed.text
        assert refused.status_code == 403, (
            "a POST whose routed path is not read-safe passed the READ check, "
            f"got {refused.status_code}: {refused.text}"
        )
        assert refused.json()["detail"] == "Token is read-only"


def _url_as_starlette_1_8_built_it(connection) -> URL:
    """``request.url`` as Starlette 1.6.0 to 1.8.x built it.

    Those releases joined the decoded path to the query string and split the
    result, so a decoded ``?`` or ``#`` ended ``request.url.path`` early while
    ``scope["path"]``, the path the router matches, stayed whole. The pinned
    release escapes both characters, so this stands in for the older ones.
    """
    url = f"http://testserver{connection.scope['path']}"
    query = connection.scope.get("query_string", b"")
    if query:
        url += "?" + query.decode()
    return URL(url)


# ---------------------------------------------------------------------------
# 2. READ token must not access owner-restricted endpoints
# ---------------------------------------------------------------------------


class TestReadTokenBlocksOwnerData(_SharedPictureLibrary):
    """A READ token must not be able to read privileged owner data.

    Every 403 below is paired with the in-scope 200 that ``library_env`` already
    proved on ``GET /pictures`` with the very same token: the credential is
    known-good, so the refusal can only be about what it is refusing to reach.
    """

    def test_cannot_read_user_config(self, library_env):
        r = TestClient(library_env.server.api).get(
            f"{API}/users/me/config",
            headers={"Authorization": f"Bearer {library_env.read_token}"},
        )
        assert r.status_code == 403, (
            f"READ token should not read user config (contains secrets), "
            f"got {r.status_code}: {r.text}"
        )

    def test_a_blocked_get_is_judged_by_the_path_the_router_matches(self, library_env):
        """The router runs a literal route for its path plus one trailing newline."""
        r = TestClient(library_env.server.api).get(
            f"{API}/filesystem/browse%0A",
            headers={"Authorization": f"Bearer {library_env.read_token}"},
        )
        assert r.status_code == 403, r.text
        # The gate refuses this path as well, with its own detail, so the
        # detail is what shows the READ belt refused it.
        assert r.json()["detail"] == "Token is read-only"

    def test_cannot_list_tokens(self, library_env):
        """READ token must not enumerate the owner's other token metadata."""
        r = TestClient(library_env.server.api).get(
            f"{API}/users/me/token",
            headers={"Authorization": f"Bearer {library_env.read_token}"},
        )
        assert r.status_code == 403, (
            f"READ token should not list all tokens (information disclosure), "
            f"got {r.status_code}: {r.text}"
        )

    def test_cannot_read_filesystem_roots(self, library_env):
        r = TestClient(library_env.server.api).get(
            f"{API}/server-config/filesystem-roots",
            headers={"Authorization": f"Bearer {library_env.read_token}"},
        )
        assert r.status_code == 403, (
            f"READ token must not expose filesystem root paths, "
            f"got {r.status_code}: {r.text}"
        )

    def test_cannot_read_watch_folders(self, library_env):
        r = TestClient(library_env.server.api).get(
            f"{API}/server-config/watch-folders",
            headers={"Authorization": f"Bearer {library_env.read_token}"},
        )
        assert r.status_code == 403, (
            f"READ token must not expose watch folder paths, "
            f"got {r.status_code}: {r.text}"
        )

    def test_cannot_browse_filesystem(self, library_env):
        r = TestClient(library_env.server.api).get(
            f"{API}/filesystem/browse",
            headers={"Authorization": f"Bearer {library_env.read_token}"},
        )
        assert r.status_code == 403, (
            f"READ token must not browse server filesystem, "
            f"got {r.status_code}: {r.text}"
        )

    def test_cannot_detect_sidecars(self, library_env, tmp_path):
        """READ token must not walk the server filesystem via sidecar detection."""
        r = TestClient(library_env.server.api).get(
            f"{API}/reference-folders/detect-sidecars",
            params={"path": str(tmp_path)},
            headers={"Authorization": f"Bearer {library_env.read_token}"},
        )
        assert r.status_code == 403, (
            f"READ token must not probe the filesystem via detect-sidecars, "
            f"got {r.status_code}: {r.text}"
        )

    def test_cannot_access_shared_resource_ids(self, library_env):
        """READ token must not enumerate which resources have been shared."""
        r = TestClient(library_env.server.api).get(
            f"{API}/users/me/shared-resource-ids",
            params={"resource_type": "picture"},
            headers={"Authorization": f"Bearer {library_env.read_token}"},
        )
        assert r.status_code == 403, (
            f"READ token must not enumerate shared resource IDs, "
            f"got {r.status_code}: {r.text}"
        )

    def test_cannot_revoke_tokens_for_resource(self, library_env):
        r = TestClient(library_env.server.api).delete(
            f"{API}/users/me/tokens/by-resource",
            params={
                "resource_type": "picture",
                "resource_id": library_env.picture_ids[0],
            },
            headers={"Authorization": f"Bearer {library_env.read_token}"},
        )
        assert r.status_code == 403, (
            f"READ token must not revoke tokens, got {r.status_code}: {r.text}"
        )


# ---------------------------------------------------------------------------
# 3. Resource-scoped READ token must not access other resources
# ---------------------------------------------------------------------------


class TestResourceScopedReadTokenIsolation:
    """A token scoped to resource A must not expose resource B."""

    @pytest.fixture(autouse=True)
    def env(self, _two_set_env):
        """Reset the shared two-set library and re-mint the set-A share token.

        ``autouse`` so a test added later cannot skip the reset by forgetting to
        request the fixture. Three things happen before every test body, each
        closing a way one of the negative assertions below could pass for the
        wrong reason:

        * the vault-side rows the tests write (tags, characters, stacks) are
          dropped, so no test inherits another's library shape;
        * every token is deleted and the owner session re-established from a
          fresh login, so a revoked credential cannot masquerade as a scope
          refusal;
        * the library's **identity** is re-asserted - exactly ``{pic_a, pic_b}``
          exist, set A holds exactly ``pic_a``, set B exactly ``pic_b`` - and the
          new token is proven on an in-scope read that must return exactly
          ``{pic_a}``. A deleted picture answers a request just like a scope
          refusal, so "it is still there" has to be checked separately.
        """
        e = _two_set_env
        _reset_two_set_library(e)
        _reset_owner_credentials(e.server, e.owner_client)
        token_a = mint_read_token(
            e.owner_client,
            "set A token",
            resource_type="picture_set",
            resource_id=e.set_a,
            # Scope, not metadata, is under test: the workflow route answers
            # a link that removes generation data with 403 (#3143).
            strip_metadata=False,
        )

        r = e.owner_client.get(f"{API}/pictures")
        assert r.status_code == 200, r.text
        assert {p["id"] for p in r.json()} == {e.pic_a, e.pic_b}, (
            "the shared two-set library no longer holds exactly its two "
            f"fixture pictures: {sorted(p['id'] for p in r.json())}"
        )
        assert _picture_set_members(e.server, e.set_a) == {e.pic_a}, (
            "set A no longer holds exactly pic_a - the scope every negative "
            "assertion below is measured against has moved"
        )
        assert _picture_set_members(e.server, e.set_b) == {e.pic_b}, (
            "set B no longer holds exactly pic_b - the out-of-scope picture "
            "every negative assertion below reaches for has moved"
        )
        assert _prove_token_reads(e.server, token_a) == {e.pic_a}, (
            "the fresh set-A token does not see exactly its own picture"
        )

        return SimpleNamespace(
            server=e.server,
            owner_client=e.owner_client,
            set_a=e.set_a,
            set_b=e.set_b,
            pic_a=e.pic_a,
            pic_b=e.pic_b,
            project=e.project,
            token_a=token_a,
        )

    def test_scoped_token_cannot_list_all_picture_sets(self, env):
        r = TestClient(env.server.api).get(
            f"{API}/picture_sets",
            headers={"Authorization": f"Bearer {env.token_a}"},
        )
        assert r.status_code == 200, r.text
        returned_ids = {ps["id"] for ps in r.json()}
        assert env.set_b not in returned_ids, (
            "Token for set A exposed set B in the listing"
        )
        assert env.set_a in returned_ids, (
            "Token for set A was wrongly blocked from its own set in the listing"
        )

    def test_scoped_token_cannot_fetch_other_picture_set(self, env):
        r = TestClient(env.server.api).get(
            f"{API}/picture_sets/{env.set_b}",
            headers={"Authorization": f"Bearer {env.token_a}"},
        )
        assert r.status_code in {403, 404}, (
            f"Token for set A must not read set B, got {r.status_code}: {r.text}"
        )
        # Positive: its own set is still readable (over-blocking is a regression).
        r = TestClient(env.server.api).get(
            f"{API}/picture_sets/{env.set_a}",
            headers={"Authorization": f"Bearer {env.token_a}"},
        )
        assert r.status_code == 200, (
            f"Token for set A was wrongly blocked from set A: {r.text}"
        )

    def test_scoped_token_cannot_access_pictures_outside_set(self, env):
        r = TestClient(env.server.api).get(
            f"{API}/pictures/{env.pic_b}/metadata",
            headers={"Authorization": f"Bearer {env.token_a}"},
        )
        assert r.status_code in {403, 404}, (
            f"Token for set A must not read picture from set B, "
            f"got {r.status_code}: {r.text}"
        )
        r = TestClient(env.server.api).get(
            f"{API}/pictures/{env.pic_a}/metadata",
            headers={"Authorization": f"Bearer {env.token_a}"},
        )
        assert r.status_code == 200, (
            f"Token for set A was wrongly blocked from its own picture: {r.text}"
        )

    def test_a_manual_workflow_lora_filter_stays_inside_the_set(self, env):
        """``?workflow=<manual id>&workflow_lora=<asset>`` is narrowed by the
        set scope like any other filter (#1696): both pictures are runs of the
        workflow loading the LoRA, and the set-A token still sees only pic_a."""
        hub = env.server.hub
        graph = make_graph(loras=("test-share-lora.safetensors",))
        keys = record_api_graph(hub, graph, library_uuid=env.server.vault.library_uuid)
        manual = create_manual_workflow(hub, "Shared run", graph, "import")
        lora = asset_reference(normalized_filename("test-share-lora.safetensors"))
        both = (env.pic_a, env.pic_b)

        def stamp(structural_hash, workflow_id):
            def write(session):
                session.exec(
                    update(Picture)
                    .where(Picture.id.in_(both))
                    .values(
                        workflow_structural_hash=structural_hash,
                        run_workflow_id=workflow_id,
                    )
                )
                session.commit()

            env.server.vault.db.run_task(write)

        params = {"workflow": manual, "workflow_lora": lora}
        stamp(keys.structural_hash, manual)
        try:
            r = env.owner_client.get(f"{API}/pictures", params=params)
            assert r.status_code == 200, r.text
            assert {p["id"] for p in r.json()} == set(both), (
                "the filter does not match both runs, so the scoped check "
                "below would prove nothing"
            )
            assert _prove_token_reads(
                env.server, env.token_a, "/pictures", **params
            ) == {env.pic_a}, "set-A token saw past its set, or lost its picture"
        finally:
            stamp(None, None)

    def test_stats_cannot_leak_out_of_scope_pictures(self, env):
        """GET /pictures/stats must be limited to the token's authorised set."""
        r = TestClient(env.server.api).get(
            f"{API}/pictures/stats",
            headers={"Authorization": f"Bearer {env.token_a}"},
        )
        assert r.status_code == 200, r.text
        data = r.json()
        # Exactly one pins both directions: 2 is the leak, 0 is over-blocking.
        assert data["total"] == 1, (
            f"Token for set A (1 picture) reported total={data['total']}; "
            "expected exactly 1 (2 leaks set B, 0 over-blocks set A)"
        )

    def test_search_cannot_leak_out_of_scope_pictures(self, env):
        """GET /pictures/search must not return pictures outside the token's set."""
        r = TestClient(env.server.api).get(
            f"{API}/pictures/search",
            params={"query": "picture"},
            headers={"Authorization": f"Bearer {env.token_a}"},
        )
        assert r.status_code == 200, r.text
        result_ids = {p["id"] for p in r.json()}
        assert env.pic_b not in result_ids, (
            "Token for set A returned picture from set B in /pictures/search"
        )

    def test_likeness_groups_cannot_leak_out_of_scope_pictures(self, env):
        """GET /pictures/likeness-groups must not include pictures outside the token's set."""
        r = TestClient(env.server.api).get(
            f"{API}/pictures/likeness-groups",
            headers={"Authorization": f"Bearer {env.token_a}"},
        )
        assert r.status_code == 200, r.text
        all_ids = {p["id"] for p in r.json()}
        assert env.pic_b not in all_ids, (
            "Token for set A returned picture from set B in /pictures/likeness-groups"
        )

    def test_picture_scoped_token_cannot_list_whole_library(self, env):
        """A single-picture share token must only ever resolve its own picture.

        Regression for the BOLA hole where /pictures, /pictures/stream and
        /pictures/count handled picture_set/project/character scopes but let a
        ``resource_type='picture'`` token fall through to an unrestricted query,
        leaking the entire library's grid metadata.
        """
        pic_token = mint_read_token(
            env.owner_client,
            "single picture token",
            resource_type="picture",
            resource_id=env.pic_a,
        )

        client = TestClient(env.server.api)
        hdr = {"Authorization": f"Bearer {pic_token}"}
        for path in ("/pictures", "/pictures?fields=grid"):
            r = client.get(f"{API}{path}", headers=hdr)
            assert r.status_code == 200, r.text
            ids = {p["id"] for p in r.json()}
            # Exactly the granted picture: a wider set is the leak, an empty
            # one is over-blocking.
            assert ids == {env.pic_a}, (
                f"Single-picture token returned {ids} via {path}; "
                f"expected exactly {{{env.pic_a}}}"
            )
        # The count endpoint must not count the whole library either.
        r = client.get(f"{API}/pictures/count", headers=hdr)
        assert r.status_code == 200, r.text
        assert r.json().get("count") == 1, (
            f"Single-picture token saw count={r.json().get('count')}; "
            "expected exactly 1"
        )

    def test_set_filter_cannot_tell_a_picture_token_which_sets_hold_it(self, env):
        """A picture token sees no set, so it may not filter by one.

        Applied on top of the token's scope, ``set_id=A`` would answer
        ``[pic_a]`` and ``set_id=B`` nothing: the token would learn which sets
        hold its picture, which ``GET /picture_sets`` does not tell it. Both are
        refused alike, so the refusal does not tell it either.
        """
        pic_token = mint_read_token(
            env.owner_client,
            "single picture token",
            resource_type="picture",
            resource_id=env.pic_a,
        )
        client = TestClient(env.server.api)
        hdr = {"Authorization": f"Bearer {pic_token}"}
        for set_id in (env.set_a, env.set_b):
            r = client.get(f"{API}/pictures", params={"set_id": set_id}, headers=hdr)
            assert r.status_code == 403, (
                f"a picture token filtered /pictures by set {set_id}: "
                f"{r.status_code} {r.text}"
            )
            r = client.get(
                f"{API}/pictures/stats", params={"set_ids": set_id}, headers=hdr
            )
            assert r.status_code == 403, (
                f"a picture token filtered /pictures/stats by set {set_id}: "
                f"{r.status_code} {r.text}"
            )

        r = env.owner_client.get(f"{API}/pictures", params={"set_id": env.set_b})
        assert r.status_code == 200, r.text
        assert {p["id"] for p in r.json()} == {env.pic_b}, (
            "the owner's set filter no longer answers"
        )
        assert _prove_token_reads(env.server, env.token_a, set_id=env.set_a) == {
            env.pic_a
        }, "a set token can no longer filter by its own set"
        # The stats positives beside the stats negatives: the picture token's
        # unfiltered stats, and a set token's stats filtered by its own set.
        assert self._read_views(
            env, pic_token, (("stats", "/pictures/stats", {}),)
        ) == {"stats": 1}, "a picture token's stats no longer count its picture"
        assert self._read_views(
            env, env.token_a, (("stats", "/pictures/stats", {"set_ids": env.set_a}),)
        ) == {"stats": 1}, "a set token can no longer filter its stats by its set"

    def test_project_token_filters_only_by_its_project_sets(self, env):
        """A project token may filter by a set filed under its project only.

        ``pic_a`` is in the project but set A is not, so a set A filter would
        tell the token that its picture is in a set it cannot list. Once set A
        is filed under the project, the same filter answers.
        """

        def _file_pic_a(session: Session):
            session.add(
                PictureProjectMember(picture_id=env.pic_a, project_id=env.project)
            )
            session.commit()

        env.server.vault.db.run_task(_file_pic_a)
        token = mint_read_token(
            env.owner_client,
            "project token",
            resource_type="project",
            resource_id=env.project,
        )
        assert _prove_token_reads(env.server, token) == {env.pic_a}

        client = TestClient(env.server.api)
        hdr = {"Authorization": f"Bearer {token}"}
        r = client.get(f"{API}/pictures", params={"set_ids": env.set_a}, headers=hdr)
        assert r.status_code == 403, (
            f"a project token filtered /pictures by a set outside its project: "
            f"{r.status_code} {r.text}"
        )
        r = client.get(
            f"{API}/pictures/stats", params={"set_id": env.set_a}, headers=hdr
        )
        assert r.status_code == 403, (
            f"a project token filtered /pictures/stats by a set outside its "
            f"project: {r.status_code} {r.text}"
        )

        def _file_set_a(session: Session):
            session.add(
                PictureSetProjectMember(set_id=env.set_a, project_id=env.project)
            )
            session.commit()

        env.server.vault.db.run_task(_file_set_a)
        assert _prove_token_reads(env.server, token, set_id=env.set_a) == {env.pic_a}, (
            "a project token can no longer filter by a set in its project"
        )
        assert self._read_views(
            env, token, (("stats", "/pictures/stats", {"set_id": env.set_a}),)
        ) == {"stats": 1}, (
            "a project token can no longer filter its stats by a set in its project"
        )

    def test_project_token_reads_no_set_member_outside_its_project(self, env):
        """A set filed under the project shows a project token only the members
        inside the project.

        Both sets are filed under the project and locked. ``pic_b`` was in the
        project and left it, which nothing stops while Set B still holds it.
        """

        def _file_both(session: Session):
            for picture_id in (env.pic_a, env.pic_b):
                session.add(
                    PictureProjectMember(picture_id=picture_id, project_id=env.project)
                )
            for set_id in (env.set_a, env.set_b):
                session.add(
                    PictureSetProjectMember(set_id=set_id, project_id=env.project)
                )
                session.get(PictureSet, set_id).locked = True
            session.commit()

        def _pic_b_leaves_the_project(session: Session):
            session.exec(
                delete(PictureProjectMember).where(
                    PictureProjectMember.picture_id == env.pic_b
                )
            )
            session.commit()

        env.server.vault.db.run_task(_file_both)
        env.server.vault.db.run_task(_pic_b_leaves_the_project)
        token = mint_read_token(
            env.owner_client,
            "project token",
            resource_type="project",
            resource_id=env.project,
        )
        assert _prove_token_reads(env.server, token) == {env.pic_a}

        def _reads(client, headers=None):
            seen = {}
            for name, set_id in (("a", env.set_a), ("b", env.set_b)):
                r = client.get(f"{API}/picture_sets/{set_id}", headers=headers)
                assert r.status_code == 200, r.text
                seen[f"set {name} pictures"] = {p["id"] for p in r.json()["pictures"]}
                r = client.get(
                    f"{API}/picture_sets/{set_id}",
                    params={"info": True},
                    headers=headers,
                )
                assert r.status_code == 200, r.text
                seen[f"set {name} picture_count"] = r.json()["picture_count"]
                r = client.get(f"{API}/picture_sets/{set_id}/members", headers=headers)
                assert r.status_code == 200, r.text
                seen[f"set {name} members"] = set(r.json()["picture_ids"])
                r = client.get(
                    f"{API}/picture_sets/{set_id}/thumbnail", headers=headers
                )
                seen[f"set {name} thumbnail"] = r.status_code
            r = client.get(f"{API}/picture_sets/locked-members", headers=headers)
            assert r.status_code == 200, r.text
            for entry in r.json()["sets"]:
                name = {env.set_a: "a", env.set_b: "b"}[entry["id"]]
                seen[f"set {name} locked members"] = set(entry["picture_ids"])
            return seen

        assert _reads(
            TestClient(env.server.api), {"Authorization": f"Bearer {token}"}
        ) == {
            "set a pictures": {env.pic_a},
            "set a picture_count": 1,
            "set a members": {env.pic_a},
            "set a thumbnail": 200,
            "set b pictures": set(),
            "set b picture_count": 0,
            "set b members": set(),
            "set b thumbnail": 404,
            "set a locked members": {env.pic_a},
            "set b locked members": set(),
        }
        assert _reads(env.owner_client) == {
            "set a pictures": {env.pic_a},
            "set a picture_count": 1,
            "set a members": {env.pic_a},
            "set a thumbnail": 200,
            "set b pictures": {env.pic_b},
            "set b picture_count": 1,
            "set b members": {env.pic_b},
            "set b thumbnail": 200,
            "set a locked members": {env.pic_a},
            "set b locked members": {env.pic_b},
        }

    def test_project_token_set_thumbnail_is_never_the_owners_collage(self, env):
        """A set holding pictures in and outside the project: the owner's
        collage shows both, and a project token must never be sent it.

        The owner's render saves its PNG before its metadata, and the file is
        streamed after the handler returns. The test writes the owner's
        collage back to the owner's cache file after the token's render, which
        is the state a concurrent owner render leaves between those steps.
        """

        def _file_mixed_set(session: Session):
            session.add(PictureSetMember(set_id=env.set_a, picture_id=env.pic_b))
            session.add(
                PictureProjectMember(picture_id=env.pic_a, project_id=env.project)
            )
            session.add(
                PictureSetProjectMember(set_id=env.set_a, project_id=env.project)
            )
            session.commit()

        env.server.vault.db.run_task(_file_mixed_set)
        token = mint_read_token(
            env.owner_client,
            "project token",
            resource_type="project",
            resource_id=env.project,
        )
        link = TestClient(env.server.api)
        headers = {"Authorization": f"Bearer {token}"}
        url = f"{API}/picture_sets/{env.set_a}/thumbnail"

        owner_first = env.owner_client.get(url)
        assert owner_first.status_code == 200, owner_first.text
        link_first = link.get(url, headers=headers)
        assert link_first.status_code == 200, link_first.text
        assert link_first.content != owner_first.content

        owner_cache = os.path.join(
            env.server.vault.image_root,
            "tmp",
            "set_thumbnails",
            f"picture_set_{env.set_a}.png",
        )
        with open(owner_cache, "wb") as handle:
            handle.write(owner_first.content)

        link_again = link.get(url, headers=headers)
        assert link_again.status_code == 200, link_again.text
        assert link_again.content == link_first.content, (
            "a project token was sent the owner's collage of a set holding "
            "a picture outside the project"
        )
        owner_again = env.owner_client.get(url)
        assert owner_again.status_code == 200, owner_again.text
        assert owner_again.content == owner_first.content

    def test_project_token_exports_no_picture_outside_its_project(self, env):
        """A project link's export packages only the project's pictures.

        Both sets and a character are filed under the project, but only
        ``pic_a`` is in it. Set B holds ``pic_b``, and the character has a face
        on each picture. The two pictures differ in size, which tells them apart
        in the archive.
        """

        def _file(session: Session):
            session.add(
                PictureProjectMember(picture_id=env.pic_a, project_id=env.project)
            )
            for set_id in (env.set_a, env.set_b):
                session.add(
                    PictureSetProjectMember(set_id=set_id, project_id=env.project)
                )
            character = Character(name="Ref")
            session.add(character)
            session.flush()
            session.add(
                CharacterProjectMember(
                    character_id=character.id, project_id=env.project
                )
            )
            for picture_id in (env.pic_a, env.pic_b):
                session.add(
                    Face(
                        picture_id=picture_id,
                        face_index=90,
                        character_id=character.id,
                    )
                )
            session.commit()

        env.server.vault.db.run_task(_file)
        token = mint_read_token(
            env.owner_client,
            "project token",
            resource_type="project",
            resource_id=env.project,
        )
        assert _prove_token_reads(env.server, token) == {env.pic_a}

        def _exported(client, headers=None):
            r = client.get(f"{API}/projects/{env.project}/export", headers=headers)
            assert r.status_code == 200, r.text
            seen = {}
            with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
                for name in zf.namelist():
                    if "/pictures/" not in name:
                        continue
                    folder = name.split("/")[1]
                    with Image.open(io.BytesIO(zf.read(name))) as img:
                        size = img.size[0]
                    seen.setdefault(folder, []).append(size)
            return {folder: sorted(sizes) for folder, sizes in seen.items()}

        assert _exported(
            TestClient(env.server.api), {"Authorization": f"Bearer {token}"}
        ) == {"characters": [64], "picture_sets": [64]}
        assert _exported(env.owner_client) == {
            "characters": [48, 64],
            "picture_sets": [48, 64],
        }

    def test_the_tag_filter_applies_no_hidden_tags_under_a_token(self, env):
        """``apply_tag_filter`` under a token answers as it does without.

        The owner hides a tag that pic_a carries. GET /users/me/config keeps
        that list from every token, so a filtered view that dropped pic_a
        would tell the token which tags the owner hides. The owner's own
        filtered views still drop it.
        """
        hidden = "owner-hidden"

        def _seed(session: Session):
            person = Character(name="Person")
            session.add(person)
            session.flush()
            session.add(Tag(picture_id=env.pic_a, tag=hidden))
            for pid in (env.pic_a, env.pic_b):
                session.add(Face(picture_id=pid, character_id=person.id))
                session.add(
                    PictureProjectMember(picture_id=pid, project_id=env.project)
                )
            session.commit()
            return int(person.id)

        person_id = env.server.vault.db.run_task(_seed)
        tokens = {
            "set": env.token_a,
            "person": mint_read_token(
                env.owner_client,
                "person token",
                resource_type="character",
                resource_id=person_id,
            ),
            "project": mint_read_token(
                env.owner_client,
                "project token",
                resource_type="project",
                resource_id=env.project,
            ),
        }
        views = {
            "list": ("set", "/pictures"),
            "set view": ("set", f"/picture_sets/{env.set_a}"),
            "person summary": ("person", f"/characters/{person_id}/summary"),
            "project summary": ("project", f"/projects/{env.project}/summary"),
        }

        def answer(client, path, params):
            r = client.get(f"{API}{path}", params=params)
            assert r.status_code == 200, r.text
            body = r.json()
            if "image_count" in body:
                return body["image_count"]
            rows = body["pictures"] if isinstance(body, dict) else body
            return {row["id"] for row in rows}

        def both(client, path):
            return (
                answer(client, path, {}),
                answer(client, path, {"apply_tag_filter": "true"}),
            )

        config = f"{API}/users/me/config"
        r = env.owner_client.patch(config, json={"hidden_tags": [hidden]})
        assert r.status_code == 200, r.text
        try:
            owner = {
                view: both(env.owner_client, path) for view, (_, path) in views.items()
            }
            visitor = {
                view: both(bearer_client(env.server, tokens[who]), path)
                for view, (who, path) in views.items()
            }
        finally:
            env.owner_client.patch(config, json={"hidden_tags": []})

        a, b = env.pic_a, env.pic_b
        assert owner == {
            "list": ({a, b}, {b}),
            "set view": ({a}, set()),
            "person summary": (2, 1),
            "project summary": (2, 1),
        }
        assert visitor == {
            "list": ({a}, {a}),
            "set view": ({a}, {a}),
            "person summary": (2, 2),
            "project summary": (2, 2),
        }

    def test_project_token_reads_no_character_picture_outside_its_project(self, env):
        """A character filed under the project shows a project link only its
        faces, reference pictures and counts inside the project.

        The character has a face on ``pic_a``, which is in the project, and one
        on ``pic_b``, which is not.
        """

        def _file(session: Session):
            session.add(
                PictureProjectMember(picture_id=env.pic_a, project_id=env.project)
            )
            character = Character(name="Ref")
            session.add(character)
            session.flush()
            session.add(
                CharacterProjectMember(
                    character_id=character.id, project_id=env.project
                )
            )
            for picture_id in (env.pic_a, env.pic_b):
                session.add(
                    Face(
                        picture_id=picture_id,
                        face_index=90,
                        character_id=character.id,
                        features=b"\0" * 16,
                    )
                )
            session.commit()
            return character.id

        character_id = env.server.vault.db.run_task(_file)
        token = mint_read_token(
            env.owner_client,
            "project token",
            resource_type="project",
            resource_id=env.project,
        )
        assert _prove_token_reads(env.server, token) == {env.pic_a}

        def _reads(client, headers=None):
            seen = {}
            url = f"{API}/characters/{character_id}"
            r = client.get(f"{url}/faces", headers=headers)
            assert r.status_code == 200, r.text
            seen["faces"] = {f["picture_id"] for f in r.json()["faces"]}
            r = client.get(f"{url}/reference_pictures", headers=headers)
            assert r.status_code == 200, r.text
            seen["reference pictures"] = set(r.json()["reference_picture_ids"])
            r = client.get(f"{url}/summary", headers=headers)
            assert r.status_code == 200, r.text
            seen["summary count"] = r.json()["image_count"]
            r = client.get(
                f"{API}/characters", params={"include_counts": True}, headers=headers
            )
            assert r.status_code == 200, r.text
            seen["list count"] = [
                c["image_count"] for c in r.json() if c["id"] == character_id
            ]
            return seen

        assert _reads(
            TestClient(env.server.api), {"Authorization": f"Bearer {token}"}
        ) == {
            "faces": {env.pic_a},
            "reference pictures": {env.pic_a},
            "summary count": 1,
            "list count": [1],
        }
        assert _reads(env.owner_client) == {
            "faces": {env.pic_a, env.pic_b},
            "reference pictures": {env.pic_a, env.pic_b},
            "summary count": 2,
            "list count": [2],
        }

    def test_project_token_thumbnail_crops_no_picture_outside_its_project(self, env):
        """A project link's character thumbnail never crops a picture outside
        the project, from the pin, the reference set, the faces, the owner's
        cached crop or its own crop cached before the picture left.

        The face on ``pic_a`` is on a later frame and cannot be cropped. While
        ``pic_b``, the reference set's only picture, is in the project too, the
        link crops it. Once ``pic_b`` leaves, the link has nothing to show
        (404), and every 200 it could get would be a crop of ``pic_b``.
        """

        def _file(session: Session):
            for picture_id in (env.pic_a, env.pic_b):
                session.add(
                    PictureProjectMember(picture_id=picture_id, project_id=env.project)
                )
            character = Character(name="Ref", reference_picture_set_id=env.set_b)
            session.add(character)
            session.flush()
            session.add(
                CharacterProjectMember(
                    character_id=character.id, project_id=env.project
                )
            )
            for picture_id, frame_index in ((env.pic_a, 1), (env.pic_b, 0)):
                session.add(
                    Face(
                        picture_id=picture_id,
                        frame_index=frame_index,
                        face_index=90,
                        character_id=character.id,
                        bbox=[4, 4, 28, 28],
                    )
                )
            session.commit()
            return character.id

        def _pin(picture_id):
            def _write(session: Session):
                session.get(Character, character_id).thumbnail_picture_id = picture_id
                session.commit()

            env.server.vault.db.run_task(_write)

        def _pic_b_leaves_the_project(session: Session):
            session.exec(
                delete(PictureProjectMember).where(
                    PictureProjectMember.picture_id == env.pic_b
                )
            )
            session.commit()

        character_id = env.server.vault.db.run_task(_file)
        token = mint_read_token(
            env.owner_client,
            "project token",
            resource_type="project",
            resource_id=env.project,
        )
        assert _prove_token_reads(env.server, token) == {env.pic_a, env.pic_b}
        url = f"{API}/characters/{character_id}/thumbnail"
        link = TestClient(env.server.api)
        headers = {"Authorization": f"Bearer {token}"}

        seen = {}
        # The link's crop of pic_b is cached under the pin, pic_a, which is
        # still the pin after pic_b leaves.
        _pin(env.pic_a)
        seen["link, both in project"] = link.get(url, headers=headers).status_code
        env.server.vault.db.run_task(_pic_b_leaves_the_project)
        assert _prove_token_reads(env.server, token) == {env.pic_a}
        seen["link, pic_b left"] = link.get(url, headers=headers).status_code
        # The owner's crop of pic_b is cached under the same pin.
        seen["owner, pin in project"] = env.owner_client.get(url).status_code
        seen["link, pin in project"] = link.get(url, headers=headers).status_code
        _pin(env.pic_b)
        seen["link, pin outside project"] = link.get(url, headers=headers).status_code
        seen["owner, pin outside project"] = env.owner_client.get(url).status_code
        assert seen == {
            "link, both in project": 200,
            "link, pic_b left": 404,
            "owner, pin in project": 200,
            "link, pin in project": 404,
            "link, pin outside project": 404,
            "owner, pin outside project": 200,
        }

    def test_person_and_set_tokens_filter_by_no_foreign_set(self, env):
        """A person token sees no set, as a picture token does. A set token may
        name only its own set, on ``/pictures/stats`` too, and in every repeated
        ``set_id`` rather than only the first."""
        r = env.owner_client.post(f"{API}/characters", json={"name": "Ref"})
        assert r.status_code == 200, r.text
        person_token = mint_read_token(
            env.owner_client,
            "person token",
            resource_type="character",
            resource_id=r.json()["character"]["id"],
        )
        client = TestClient(env.server.api)
        for token, path, params in (
            (person_token, "/pictures", {"set_id": env.set_a}),
            (env.token_a, "/pictures/stats", {"set_id": env.set_b}),
            (env.token_a, "/pictures", [("set_id", env.set_b), ("set_id", env.set_a)]),
        ):
            r = client.get(
                f"{API}{path}",
                params=params,
                headers={"Authorization": f"Bearer {token}"},
            )
            assert r.status_code == 403, (
                f"{path} with {params} was not refused: {r.status_code} {r.text}"
            )
        # The positive control: the set token's stats by its own set answer.
        assert self._read_views(
            env, env.token_a, (("stats", "/pictures/stats", {"set_id": env.set_a}),)
        ) == {"stats": 1}, "a set token can no longer filter its stats by its set"

    def test_project_token_set_filter_is_checked_off_the_event_loop(
        self, env, monkeypatch
    ):
        """A project token's sets are a database read, so the gate checks its
        set filter on a worker thread: on the event loop, a busy database would
        stall every other request for that long."""
        loops_seen = []
        original = membership_module.fetch_scope_allowed_set_ids

        def _fetch(server, request):
            try:
                loops_seen.append(asyncio.get_running_loop())
            except RuntimeError:
                loops_seen.append(None)
            return original(server, request)

        monkeypatch.setattr(membership_module, "fetch_scope_allowed_set_ids", _fetch)
        token = mint_read_token(
            env.owner_client,
            "project token",
            resource_type="project",
            resource_id=env.project,
        )
        r = TestClient(env.server.api).get(
            f"{API}/pictures",
            params={"set_id": env.set_a},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert r.status_code == 403, r.text
        assert loops_seen == [None], "the set filter check ran on the event loop"

    def test_picture_scoped_token_cannot_widen_via_character_likeness_sort(self, env):
        """CVE-class regression: a single-picture share token narrows scope
        only by mutating query_params["id"] (scope_picture_id), and
        sort=CHARACTER_LIKENESS resolves its own candidates, so a likeness
        branch that does not read that list bypasses the scope -- the same
        BOLA class as test_picture_scoped_token_cannot_list_whole_library
        above, on a sort mode that test didn't cover.

        find_pictures_by_character_likeness_sql is stubbed (no GPU/face
        pipeline needed, same technique as
        test_character_likeness_query_respects_project_filter in
        test_server.py) to simply echo back whatever candidate_ids it was
        given by _listing.py, so this test isolates exactly the wiring
        question: does the picture-scope narrowing ever reach that call.
        """
        r = env.owner_client.post(f"{API}/characters", json={"name": "Ref"})
        assert r.status_code == 200, r.text
        ref_char_id = r.json()["character"]["id"]

        pic_token = mint_read_token(
            env.owner_client,
            "single picture token",
            resource_type="picture",
            resource_id=env.pic_a,
        )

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
            # Mirrors the real function's contract: candidate_ids is
            # None (no restriction) unless a set/character/project
            # scope narrowed it upstream. Echo both known pictures
            # when unrestricted, exactly like an unfiltered
            # Face-join query would.
            ids = (
                sorted(set(candidate_ids)) if candidate_ids else [env.pic_a, env.pic_b]
            )
            return [{"id": pid, "character_likeness": 0.0} for pid in ids]

        client = TestClient(env.server.api)
        hdr = {"Authorization": f"Bearer {pic_token}"}
        with patch.object(
            listing_module,
            "find_pictures_by_character_likeness_sql",
            fake_find_pictures_by_character_likeness_sql,
        ):
            r = client.get(
                f"{API}/pictures",
                params={
                    "sort": "CHARACTER_LIKENESS",
                    "reference_character_id": str(ref_char_id),
                },
                headers=hdr,
            )
        assert r.status_code == 200, r.text
        ids = {p["id"] for p in r.json()}
        # Exactly the granted picture: the stub echoes back whatever
        # candidate_ids it was handed, so a wider set means the narrowing never
        # reached the call and an empty one means it over-narrowed.
        assert ids == {env.pic_a}, (
            "Single-picture token returned "
            f"{ids} via sort=CHARACTER_LIKENESS; expected {{{env.pic_a}}}"
        )

    @pytest.mark.parametrize(
        "stored_path",
        [
            os.path.join("Other Client", "shoot.png"),
            "/srv/Other Client/shoot.png",
            "C:\\Other Client\\shoot.png",
        ],
    )
    def test_a_link_reads_a_file_name_but_no_folder(self, env, stored_path):
        """A folder can be named after another project, a person or the owner.

        A token tied to one object reads only the picture's file name, on every
        route that serves the row, and the layout route names it no folder. The
        owner and a read token for the whole library read the stored values.
        """
        folders = {
            "import_source_folder": "/srv/Other Client",
            "tags_file": "/srv/Other Client/shoot.txt",
            "description_file": "/srv/Other Client/shoot.caption",
        }

        def _store(layout: str | None, **values) -> dict:
            def _write(session: Session):
                row = session.get(Picture, env.pic_a)
                before = {name: getattr(row, name) for name in values}
                for name, value in values.items():
                    setattr(row, name, value)
                settings = session.exec(select(LibrarySettings)).first()
                settings = settings or LibrarySettings()
                settings.layout = layout
                session.add_all([row, settings])
                session.commit()
                return before

            return env.server.vault.db.run_task(_write)

        def _guest(**restriction):
            return bearer_client(
                env.server, mint_read_token(env.owner_client, "paths", **restriction)
            )

        in_set = {"resource_type": "picture_set", "resource_id": env.set_a}
        picture = f"{API}/pictures/{env.pic_a}"
        rows = (
            f"{API}/pictures",
            f"{API}/pictures/stream",
            f"{API}/picture_sets/{env.set_a}",
            f"{picture}/metadata",
        )
        before = _store("project/person,set", file_path=stored_path, **folders)
        try:
            for client in (env.owner_client, _guest()):
                for url in rows:
                    assert "Other Client" in client.get(url).text, url
                assert client.get(f"{picture}/file_path").json() == {
                    "file_path": stored_path
                }
                for name, value in folders.items():
                    assert client.get(f"{picture}/{name}").json() == {name: value}
                if stored_path == os.path.join("Other Client", "shoot.png"):
                    r = client.get(f"{picture}/layout")
                    assert r.json()["current_folder"] == "Other Client", r.text
            for link in (
                _guest(**in_set),
                _guest(**in_set, strip_metadata=False),
                _guest(resource_type="picture", resource_id=env.pic_a),
            ):
                for url in rows:
                    r = link.get(url)
                    if url.startswith(f"{API}/picture_sets") and r.status_code == 403:
                        continue  # the picture link does not reach the set
                    assert r.status_code == 200, r.text
                    assert "Other Client" not in r.text, url
                assert link.get(f"{picture}/file_path").json() == {
                    "file_path": "shoot.png"
                }
                for name in folders:
                    assert link.get(f"{picture}/{name}").json() == {name: None}
                r = link.get(f"{picture}/layout")
                assert r.status_code == 200, r.text
                assert r.json() == {
                    "status": "success",
                    "layout": None,
                    "current_folder": None,
                    "suggested_folder": None,
                }
        finally:
            _store(None, **before)

    @staticmethod
    def _every_link_to_pic_a(env) -> dict[str, TestClient]:
        """A client for each kind of link that shares ``pic_a``, by name.

        The four kinds that are tied to an object, each with and without
        generation data.
        """

        def _seed(session: Session):
            person = Character(name="Ref")
            session.add(person)
            session.flush()
            session.add(Face(picture_id=env.pic_a, character_id=person.id))
            session.add(
                PictureProjectMember(picture_id=env.pic_a, project_id=env.project)
            )
            session.commit()
            return int(person.id)

        objects = {
            "picture": env.pic_a,
            "picture_set": env.set_a,
            "character": env.server.vault.db.run_task(_seed),
            "project": env.project,
        }
        return {
            f"{kind}, strip_metadata={strip}": bearer_client(
                env.server,
                mint_read_token(
                    env.owner_client,
                    "every kind of link",
                    resource_type=kind,
                    resource_id=resource_id,
                    strip_metadata=strip,
                ),
            )
            for kind, resource_id in objects.items()
            for strip in (True, False)
        }

    @staticmethod
    def _set_picture_columns(env, picture_id: int, **values) -> dict:
        """Write columns of a picture as they are given; returns the old values."""

        def _write(session: Session):
            row = session.get(Picture, picture_id)
            before = {name: getattr(row, name) for name in values}
            session.exec(
                update(Picture).where(Picture.id == picture_id).values(**values)
            )
            session.commit()
            return before

        return env.server.vault.db.run_task(_write)

    def test_a_link_does_not_filter_by_a_folder(self, env):
        """Which pictures a folder filter keeps would confirm a guessed folder.

        A token tied to one object gets the same 403 for the right folder and
        for a wrong one. The owner and a read token for the whole library still
        filter, and the link still lists its picture without the filter.
        """
        right, wrong = "/srv/Other Client", "/srv/Nobody"

        def _add_folder(session: Session):
            folder = ReferenceFolder(folder=right, label="Other Client")
            session.add(folder)
            session.commit()
            return int(folder.id)

        def _drop_folder(session: Session):
            session.exec(delete(ReferenceFolder).where(ReferenceFolder.id == folder_id))
            session.commit()

        def _keeps(client, path: str, params: dict) -> bool:
            clear_stats_cache()
            r = client.get(f"{API}{path}", params=params)
            assert r.status_code == 200, f"{path} {params}: {r.text}"
            body = r.json()
            if path in ("/pictures/count", "/pictures/stats"):
                return bool(body["count" if path.endswith("count") else "total"])
            rows = body["pictures"] if isinstance(body, dict) else body
            return env.pic_a in {row["id"] for row in rows}

        folder_id = env.server.vault.db.run_task(_add_folder)
        before = self._set_picture_columns(
            env,
            env.pic_a,
            file_path=f"{right}/shoot.png",
            import_source_folder=right,
            reference_folder_id=folder_id,
        )
        guesses = {
            "file_path_prefix": (right, wrong),
            "import_source_folder": (right, wrong),
            "reference_folder_id": (folder_id, folder_id + 1),
        }
        listings = ("/pictures", "/pictures/count", "/pictures/stream")
        statistics = ("/pictures/stats",)
        try:
            everything = bearer_client(
                env.server, mint_read_token(env.owner_client, "whole library")
            )
            for client in (env.owner_client, everything):
                for param, (hit, miss) in guesses.items():
                    # The statistics do not take the reference folder.
                    stats = () if param == "reference_folder_id" else statistics
                    for path in (*listings, *stats):
                        assert _keeps(client, path, {param: hit}), (path, param)
                        assert not _keeps(client, path, {param: miss}), (path, param)
            for kind, link in self._every_link_to_pic_a(env).items():
                for path in (*listings, *statistics):
                    assert _keeps(link, path, {}), (kind, path)
                    for param, values in guesses.items():
                        for value in values:
                            r = link.get(f"{API}{path}", params={param: value})
                            assert r.status_code == 403, (
                                f"a {kind} link filtered {path} by {param}={value}: "
                                f"{r.status_code} {r.text}"
                            )
        finally:
            self._set_picture_columns(env, env.pic_a, **before)
            env.server.vault.db.run_task(_drop_folder)
            clear_stats_cache()

    def test_a_link_reads_no_digest_of_the_folder(self, env):
        """``metadata_hash`` covers the import folder and ids a link cannot read."""
        digest = "d" * 64
        picture = f"{API}/pictures/{env.pic_a}"
        everything = bearer_client(
            env.server, mint_read_token(env.owner_client, "whole library")
        )
        # Before the digest is written: sharing the picture with a person and a
        # project computes it anew.
        links = self._every_link_to_pic_a(env)
        before = self._set_picture_columns(env, env.pic_a, metadata_hash=digest)

        def _reads(client) -> list:
            field = client.get(f"{picture}/metadata_hash")
            whole = client.get(f"{picture}/metadata")
            # By name it is an empty value or a refusal: neither is a digest.
            assert field.status_code in (200, 403), field.text
            assert whole.status_code == 200, whole.text
            assert whole.json()["id"] == env.pic_a
            return [field.json().get("metadata_hash"), whole.json()["metadata_hash"]]

        try:
            for client in (env.owner_client, everything):
                assert _reads(client) == [digest, digest]
            for kind, link in links.items():
                assert _reads(link) == [None, None], kind
        finally:
            self._set_picture_columns(env, env.pic_a, **before)

    def test_a_thumbnail_address_tells_a_link_nothing_it_cannot_read(self, env):
        """The ``?v=`` of a thumbnail is a digest a link could check a guess with.

        So it is made of a value the same link reads as it is, the import time,
        and not of the stored path. A new import time still gives a new address:
        that is what tells two pictures that had the same id apart.
        """
        picture = f"{API}/pictures/{env.pic_a}"

        def _version(client) -> str:
            r = client.post(f"{API}/pictures/thumbnails", json={"ids": [env.pic_a]})
            assert r.status_code == 200, r.text
            return r.json()[str(env.pic_a)]["thumbnail"].split("?v=")[1]

        def _import_times(client) -> list[str]:
            """The import time as this client reads it, on three routes."""
            field = client.get(f"{picture}/imported_at").json()
            whole = client.get(f"{picture}/metadata").json()
            rows = client.get(f"{API}/pictures", params={"fields": "grid"}).json()
            grid = next(row for row in rows if row["id"] == env.pic_a)
            return [answer["imported_at"] for answer in (field, whole, grid)]

        stored = env.server.vault.db.run_task(
            lambda session: session.get(Picture, env.pic_a).imported_at
        )
        clients = {
            "owner": env.owner_client,
            **{
                f"whole library, strip_metadata={strip}": bearer_client(
                    env.server,
                    mint_read_token(
                        env.owner_client, "whole library", strip_metadata=strip
                    ),
                )
                for strip in (True, False)
            },
            **self._every_link_to_pic_a(env),
        }
        before = self._set_picture_columns(
            env, env.pic_a, thumbnail_width=384, thumbnail_height=577, orientation=1
        )
        try:
            versions = {kind: _version(client) for kind, client in clients.items()}
            before |= self._set_picture_columns(
                env, env.pic_a, file_path="moved/elsewhere.png"
            )
            for kind, client in clients.items():
                assert _version(client) == versions[kind], (
                    f"{kind}: the address of a thumbnail follows the stored path"
                )
                assert versions[kind].startswith("384x577-"), kind
                for readable in _import_times(client):
                    assert datetime.fromisoformat(readable) == stored, kind
                    assert versions[kind] == ImageUtils.thumbnail_cache_version(
                        384, 577, 1, imported_at=readable
                    ), kind
            before |= self._set_picture_columns(
                env, env.pic_a, imported_at=stored + timedelta(seconds=1)
            )
            for kind, client in clients.items():
                assert _version(client) != versions[kind], kind
        finally:
            self._set_picture_columns(env, env.pic_a, **before)

    def test_scoped_token_cannot_read_other_picture_tags(self, env):
        """Set-A token must not read tags/predictions of a set-B picture, but
        must still read its own (no over-blocking)."""
        client = TestClient(env.server.api)
        hdr = {"Authorization": f"Bearer {env.token_a}"}
        for path in (
            f"/pictures/{env.pic_b}/tags",
            f"/pictures/{env.pic_b}/tag_predictions",
        ):
            r = client.get(f"{API}{path}", headers=hdr)
            assert r.status_code in {403, 404}, (
                f"Set-A token read {path} belonging to set B, "
                f"got {r.status_code}: {r.text}"
            )
        # In-scope picture must still be readable.
        r = client.get(f"{API}/pictures/{env.pic_a}/tags", headers=hdr)
        assert r.status_code == 200, (
            f"Set-A token wrongly blocked from its own picture's tags: {r.text}"
        )

    def test_scoped_token_cannot_read_cross_resource_summaries(self, env):
        """A picture_set-scoped token must not read project or character
        summaries (different resource type) or aggregate category counts.

        The project id is a **real** one from the fixture, so the 403 cannot be
        a "no such project" answer wearing a scope refusal's status code. The
        owner reads the same path successfully at the end, which is what makes
        the refusal above about the token rather than about the object.
        """
        client = TestClient(env.server.api)
        hdr = {"Authorization": f"Bearer {env.token_a}"}
        for path in (
            f"/projects/{env.project}/summary",
            "/characters/1/summary",
            "/characters/ALL/summary",
        ):
            r = client.get(f"{API}{path}", headers=hdr)
            assert r.status_code == 403, (
                f"picture_set token reached {path}, got {r.status_code}: {r.text}"
            )

        r = env.owner_client.get(f"{API}/projects/{env.project}/summary")
        assert r.status_code == 200, (
            "the project the refusal above was measured against does not "
            f"exist for the owner either: {r.status_code} {r.text}"
        )

    def test_scoped_token_cannot_list_project_attachments(self, env):
        """A picture_set-scoped token must be rejected by the project-attachment
        endpoints (wrong resource type), regardless of include_attachments."""
        client = TestClient(env.server.api)
        hdr = {"Authorization": f"Bearer {env.token_a}"}
        r = client.get(f"{API}/projects/{env.project}/attachments", headers=hdr)
        assert r.status_code == 403, (
            f"picture_set token reached project attachments, "
            f"got {r.status_code}: {r.text}"
        )
        r = env.owner_client.get(f"{API}/projects/{env.project}/attachments")
        assert r.status_code == 200, (
            "the project the refusal above was measured against is not "
            f"readable by the owner either: {r.status_code} {r.text}"
        )

    def test_project_attachments_honour_the_grant_for_any_scope(self, env):
        """The attachment opt-in is a property of the grant, not of ``READ``.

        Both directions, and both scopes. ``list_attachments`` used to skip its
        refusal unless the scope was literally ``READ``, so a scope that was not
        READ read the attachments regardless of its own ``include_attachments``
        flag - item 3 of issue #962's blocking preconditions. The 200 leg is what
        stops the fix from being over-blocking: a grant that *does* carry the
        flag must still open.
        """
        client = TestClient(env.server.api)
        without = mint_read_token(
            env.owner_client,
            "project token, attachments withheld",
            resource_type="project",
            resource_id=env.project,
            include_attachments=False,
        )
        path = f"{API}/projects/{env.project}/attachments"

        # Positive control: the owner can read the endpoint the refusals below
        # are measured against, so a 403 is a scope decision and not a dead path.
        assert env.owner_client.get(path).status_code == 200

        for scope in ("READ", "WRITE"):
            token = _rescope(env.server, without, scope)
            r = client.get(path, headers={"Authorization": f"Bearer {token}"})
            assert r.status_code == 403, (
                f"a {scope}-scoped grant without include_attachments reached "
                f"project attachments: {r.status_code} {r.text}"
            )

        _reset_owner_credentials(env.server, env.owner_client)
        with_attachments = mint_read_token(
            env.owner_client,
            "project token, attachments granted",
            resource_type="project",
            resource_id=env.project,
            include_attachments=True,
        )
        r = client.get(path, headers={"Authorization": f"Bearer {with_attachments}"})
        assert r.status_code == 200, (
            f"a grant that carries include_attachments must still open: {r.text}"
        )

    def test_an_attachment_downloads_by_url_token_only_with_the_grant(self, env):
        """Project Files downloads through a plain link, so a share link's token
        rides in ``?token=``; the grant decides it there as in a header."""
        r = env.owner_client.post(
            f"{API}/projects/{env.project}/attachments",
            files={"file": ("brief.txt", b"brief", "text/plain")},
        )
        assert r.status_code == 200, r.text
        path = f"{API}/projects/{env.project}/attachments/{r.json()['id']}"

        def download(include_attachments):
            token = mint_read_token(
                env.owner_client,
                f"project token, include_attachments={include_attachments}",
                resource_type="project",
                resource_id=env.project,
                include_attachments=include_attachments,
            )
            return TestClient(env.server.api).get(path, params={"token": token})

        try:
            r = download(include_attachments=True)
            assert r.status_code == 200 and r.content == b"brief", r.text
            r = download(include_attachments=False)
            assert r.status_code == 403, r.text
        finally:
            assert env.owner_client.delete(path).status_code == 200

    def test_export_cannot_include_out_of_scope_pictures(self, env):
        """GET /pictures/export must not package pictures outside the token's set."""
        scoped = TestClient(env.server.api)
        r = scoped.get(
            f"{API}/pictures/export",
            headers={"Authorization": f"Bearer {env.token_a}"},
        )
        assert r.status_code == 200, r.text
        task_id = r.json()["task_id"]

        deadline = time.monotonic() + 30
        status = None
        while time.monotonic() < deadline:
            sr = scoped.get(
                f"{API}/pictures/export/status",
                params={"task_id": task_id},
                headers={"Authorization": f"Bearer {env.token_a}"},
            )
            assert sr.status_code == 200, sr.text
            status = sr.json()
            if status["status"] in ("completed", "failed"):
                break
            time.sleep(0.1)

        assert status and status["status"] == "completed", (
            f"Export task did not complete in time: {status}"
        )
        # `total` is set after scope filtering - must be 1, not 2
        assert status["total"] == 1, (
            f"Export for set A (1 picture) reported total={status['total']}; "
            "out-of-scope pictures from set B may have been included"
        )

    def test_an_export_answers_only_the_credential_that_started_it(self, env):
        """Export status and download answer only whoever started the export.

        Each credential sees only its own exports: a share token not the
        owner's, the owner not a share link's. Every refusal is the answer an
        unknown task id gets, so a refusal does not confirm the id exists.
        The positive controls run last, after every refusal: they prove the
        refused export was neither consumed nor discarded by being asked for.
        """
        api = env.server.api
        status_path = f"{API}/pictures/export/status"
        download = f"{API}/pictures/export/download/{{task_id}}"
        assert_real_route(api, "GET", status_path)
        assert_real_route(
            api,
            "GET",
            download.format(task_id="x"),
            template=f"{API}/pictures/export/download/{{task_id}}",
        )
        owner = env.owner_client
        token_a = bearer_client(env.server, env.token_a)
        # A second link onto the very same set: same scope, another principal.
        other_a = bearer_client(
            env.server,
            mint_read_token(
                owner,
                "second set A token",
                resource_type="picture_set",
                resource_id=env.set_a,
            ),
        )

        def completed_export(client) -> str:
            r = client.get(f"{API}/pictures/export")
            assert r.status_code == 200, r.text
            task_id = r.json()["task_id"]
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                sr = client.get(status_path, params={"task_id": task_id})
                assert sr.status_code == 200, sr.text
                if sr.json()["status"] in ("completed", "failed"):
                    break
                time.sleep(0.1)
            assert sr.json()["status"] == "completed", sr.json()
            return task_id

        def answers(client, task_id):
            # Raw bytes, not .json(): a leaked download is a ZIP.
            return tuple(
                (r.status_code, r.headers.get("content-type"), r.content[:200])
                for r in (
                    client.get(status_path, params={"task_id": task_id}),
                    client.get(download.format(task_id=task_id)),
                )
            )

        owners = completed_export(owner)
        tokens = completed_export(token_a)
        unknown = answers(owner, "00000000-0000-4000-8000-000000000000")
        assert unknown[0][0] == 404 and unknown[1][0] == 404, unknown

        for client, task_id, who in (
            (token_a, owners, "a share token on the owner's export"),
            (other_a, owners, "a second share token on the owner's export"),
            (other_a, tokens, "a share token on another token's export"),
            (owner, tokens, "the owner on a share token's export"),
        ):
            assert answers(client, task_id) == unknown, who

        for client, task_id in ((owner, owners), (token_a, tokens)):
            r = client.get(download.format(task_id=task_id))
            assert r.status_code == 200, r.text
            with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
                assert zf.namelist(), "the creator's export came back empty"

    def test_only_the_starter_can_cancel_an_export(self, env):
        """Abort on an export reaches only the export its sender started.

        A share token cannot send the POST at all. The owner cancelling a
        share token's export gets the unknown-id 404, and that export is
        still there to download. The owner can cancel the owner's own.
        """
        api = env.server.api
        status_path = f"{API}/pictures/export/status"
        cancel = f"{API}/pictures/export/cancel/{{task_id}}"
        assert_real_route(
            api,
            "POST",
            cancel.format(task_id="x"),
            template=f"{API}/pictures/export/cancel/{{task_id}}",
        )
        owner = env.owner_client
        token_a = bearer_client(env.server, env.token_a)

        def completed_export(client) -> str:
            r = client.get(f"{API}/pictures/export")
            assert r.status_code == 200, r.text
            task_id = r.json()["task_id"]
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                sr = client.get(status_path, params={"task_id": task_id})
                assert sr.status_code == 200, sr.text
                if sr.json()["status"] in ("completed", "failed"):
                    break
                time.sleep(0.1)
            assert sr.json()["status"] == "completed", sr.json()
            return task_id

        owners = completed_export(owner)
        tokens = completed_export(token_a)

        for task_id in (owners, tokens):
            r = token_a.post(cancel.format(task_id=task_id))
            assert r.status_code == 403, r.text
        unknown = owner.post(
            cancel.format(task_id="00000000-0000-4000-8000-000000000000")
        )
        assert unknown.status_code == 404, unknown.text
        r = owner.post(cancel.format(task_id=tokens))
        assert (r.status_code, r.json()) == (unknown.status_code, unknown.json())

        r = token_a.get(f"{API}/pictures/export/download/{tokens}")
        assert r.status_code == 200, r.text
        with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
            assert zf.namelist(), "the share token's export came back empty"

        r = owner.post(cancel.format(task_id=owners))
        assert r.status_code == 200, r.text
        assert r.json() == {"status": "completed"}
        r = owner.get(status_path, params={"task_id": owners})
        assert r.status_code == 404, r.text

    def test_an_export_with_no_starter_is_refused_not_recorded(self, env, monkeypatch):
        """A request that names no starter cannot start an export.

        Nobody could poll or download an export recorded without one, so its
        archive would be orphaned on disk. A scoped request always carries its
        token's public id today; this forces the missing case through the real
        route by making the owner's cookie request read as scoped.
        """
        path = f"{API}/pictures/export"
        assert_real_route(env.server.api, "GET", path)
        monkeypatch.setattr(
            env.server.auth, "is_unscoped_owner_request", lambda request: False
        )
        before = set(env.server.export_tasks)
        r = env.owner_client.get(path)
        assert r.status_code == 403, r.text
        assert set(env.server.export_tasks) == before

    # -- Batch POST endpoints (READ_SAFE_POST_PATHS) must scope-filter -------
    #
    # These endpoints take a client-supplied picture-id list and are exempt
    # from the "block non-GET for READ tokens" rule.  A scoped token must only
    # ever receive data for ids inside its grant; posting an out-of-scope id
    # (pic_b) must never leak it back.  Regression guard for the BOLA fix.

    def test_an_export_named_in_the_body_cannot_include_out_of_scope_pictures(
        self, env
    ):
        """The owner's export of both pictures takes both; the set-A token's
        takes only pic_a."""
        body = {"picture_ids": [env.pic_a, env.pic_b]}
        for client, total in (
            (env.owner_client, 2),
            (bearer_client(env.server, env.token_a), 1),
        ):
            r = client.post(f"{API}/pictures/export", json=body)
            assert r.status_code == 200, r.text
            task_id = r.json()["task_id"]
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                sr = client.get(
                    f"{API}/pictures/export/status", params={"task_id": task_id}
                )
                assert sr.status_code == 200, sr.text
                if sr.json()["status"] in ("completed", "failed"):
                    break
                time.sleep(0.1)
            assert sr.json()["status"] == "completed", sr.json()
            assert sr.json()["total"] == total, sr.json()

    def test_bulk_fetch_tags_cannot_leak_out_of_scope_pictures(self, env):
        r = TestClient(env.server.api).post(
            f"{API}/pictures/tags/bulk_fetch",
            json={"picture_ids": [env.pic_a, env.pic_b]},
            headers={"Authorization": f"Bearer {env.token_a}"},
        )
        assert r.status_code == 200, r.text
        returned_ids = {entry["id"] for entry in r.json()}
        assert env.pic_b not in returned_ids, (
            "bulk_fetch tags leaked out-of-scope picture B to a set-A token"
        )
        assert returned_ids <= {env.pic_a}, (
            f"bulk_fetch tags returned unexpected ids {returned_ids}"
        )

    def test_tag_summary_cannot_count_out_of_scope_pictures(self, env):
        # The owner sees both pictures counted; the set-A token sees only A.
        body = {"picture_ids": [env.pic_a, env.pic_b]}
        owner = env.owner_client.post(f"{API}/pictures/tags/summary", json=body)
        assert owner.status_code == 200, owner.text
        assert owner.json()["total"] == 2
        r = TestClient(env.server.api).post(
            f"{API}/pictures/tags/summary",
            json=body,
            headers={"Authorization": f"Bearer {env.token_a}"},
        )
        assert r.status_code == 200, r.text
        assert r.json()["total"] == 1, (
            "the tag summary counted out-of-scope picture B for a set-A token"
        )

    def test_thumbnails_batch_cannot_leak_out_of_scope_pictures(self, env):
        r = TestClient(env.server.api).post(
            f"{API}/pictures/thumbnails",
            json={"ids": [env.pic_a, env.pic_b]},
            headers={"Authorization": f"Bearer {env.token_a}"},
        )
        assert r.status_code == 200, r.text
        assert str(env.pic_b) not in r.json(), (
            "thumbnail batch leaked out-of-scope picture B to a set-A token"
        )

    def test_set_membership_cannot_leak_out_of_scope_pictures(self, env):
        r = TestClient(env.server.api).post(
            f"{API}/picture_sets/membership",
            json={"picture_ids": [env.pic_a, env.pic_b]},
            headers={"Authorization": f"Bearer {env.token_a}"},
        )
        assert r.status_code == 200, r.text
        result = r.json()
        assert str(env.set_b) not in result, (
            "set membership leaked out-of-scope set B to a set-A token"
        )
        leaked = {pid for pids in result.values() for pid in pids}
        assert env.pic_b not in leaked, (
            "set membership leaked out-of-scope picture B to a set-A token"
        )

    def test_project_membership_cannot_leak_out_of_scope_pictures(self, env):
        r = TestClient(env.server.api).post(
            f"{API}/projects/membership",
            json={"picture_ids": [env.pic_a, env.pic_b]},
            headers={"Authorization": f"Bearer {env.token_a}"},
        )
        assert r.status_code == 200, r.text
        result = r.json()
        assert env.pic_b not in result["unassigned_picture_ids"], (
            "project membership leaked out-of-scope picture B (unassigned)"
        )
        leaked = {
            pid for pids in result["project_assignments"].values() for pid in pids
        }
        assert env.pic_b not in leaked, (
            "project membership leaked out-of-scope picture B (assigned)"
        )

    def test_character_membership_cannot_leak_out_of_scope_pictures(self, env):
        r = TestClient(env.server.api).post(
            f"{API}/characters/membership",
            json={"picture_ids": [env.pic_a, env.pic_b]},
            headers={"Authorization": f"Bearer {env.token_a}"},
        )
        assert r.status_code == 200, r.text
        result = r.json()
        assert env.pic_b not in result["pictures_with_faces"], (
            "character membership leaked out-of-scope picture B (faces)"
        )
        leaked = {
            pid for pids in result["character_assignments"].values() for pid in pids
        }
        assert env.pic_b not in leaked, (
            "character membership leaked out-of-scope picture B (assigned)"
        )

    def test_membership_menus_read_a_selection_past_the_sqlite_variable_limit(
        self, env
    ):
        """The project and person menus read the membership of a selection of
        more pictures than SQLite binds in one statement."""

        def _seed(session: Session) -> int:
            person = Character(name="Menu person")
            session.add(person)
            session.flush()
            session.add(
                Face(
                    picture_id=env.pic_b,
                    frame_index=0,
                    face_index=7,
                    character_id=person.id,
                    bbox=[0, 0, 4, 4],
                )
            )
            session.add(
                PictureProjectMember(project_id=env.project, picture_id=env.pic_b)
            )
            session.commit()
            return int(person.id)

        person_id = env.server.vault.db.run_task(_seed)
        top = max(env.pic_a, env.pic_b)
        selection = [env.pic_a, env.pic_b, *range(top + 1, top + 999)]
        owner = TestClient(
            env.server.api,
            raise_server_exceptions=False,
            cookies=env.owner_client.cookies,
        )
        with sqlite_variable_limit(env.server):
            projects, people = [
                owner.post(f"{API}/{kind}/membership", json={"picture_ids": selection})
                for kind in ("projects", "characters")
            ]

        assert [projects.status_code, people.status_code] == [200, 200], [
            projects.text,
            people.text,
        ]
        assert projects.json() == {
            "project_assignments": {str(env.project): [env.pic_b]},
            "unassigned_picture_ids": sorted(set(selection) - {env.pic_b}),
        }
        assert people.json()["character_assignments"] == {str(person_id): [env.pic_b]}

    def test_unassigned_listing_cannot_leak_out_of_scope_pictures(self, env):
        """character_id=UNASSIGNED must honour token scope. Regression for the
        bypass where an empty intersected id list fell through to no filter and
        the set/character scope was never applied to the UNASSIGNED branch."""
        client = TestClient(env.server.api)
        hdr = {"Authorization": f"Bearer {env.token_a}"}
        listed = None
        for path in (
            "/pictures?character_id=UNASSIGNED",
            f"/pictures?character_id=UNASSIGNED&id={env.pic_b}",
        ):
            r = client.get(f"{API}{path}", headers=hdr)
            assert r.status_code == 200, r.text
            ids = {p["id"] for p in r.json()}
            assert env.pic_b not in ids, (
                f"UNASSIGNED listing leaked out-of-scope picture via {path}: {ids}"
            )
            assert ids <= {env.pic_a}, (
                f"UNASSIGNED listing returned ids outside the grant via {path}: {ids}"
            )
            if listed is None:
                listed = ids
        r = client.get(f"{API}/pictures/count?character_id=UNASSIGNED", headers=hdr)
        assert r.status_code == 200, r.text
        # Pinned against the row set rather than a literal: the fixture pictures
        # carry a "no face found" sentinel, so whether pic_a lands in the
        # UNASSIGNED bucket at all is the endpoint's business - but the count
        # and the listing must agree, and neither may exceed the grant.
        assert r.json().get("count") == len(listed), (
            f"UNASSIGNED count {r.json()} disagrees with the rows it returned: "
            f"{sorted(listed)}"
        )

    @staticmethod
    def _stack_pic_a_over_named_pic_b(env) -> int:
        """Stack ``pic_a`` over ``pic_b`` and name a face on ``pic_b``.

        Written to the vault directly: forming the stack through the API would
        copy set membership across it and pull ``pic_b`` into set A.
        """
        r = env.owner_client.post(f"{API}/characters", json={"name": "Ref"})
        assert r.status_code == 200, r.text
        ref_char_id = r.json()["character"]["id"]

        def _write(session):
            stack = PictureStack()
            session.add(stack)
            session.flush()
            for position, pid in enumerate((env.pic_a, env.pic_b)):
                session.exec(
                    update(Picture)
                    .where(Picture.id == pid)
                    .values(stack_id=stack.id, stack_position=position)
                )
            session.add(Face(picture_id=env.pic_b, character_id=ref_char_id))
            session.commit()

        env.server.vault.db.run_task(_write)
        return ref_char_id

    def test_no_character_ignores_a_named_stack_mate_outside_the_scope(self, env):
        """#2931: a named face on a stack mate the token cannot see does not
        take an in-scope picture out of No character. The owner, who sees the
        whole stack, still has it named, and a named mate inside the scope still
        takes the picture out."""
        self._stack_pic_a_over_named_pic_b(env)
        pic_token = mint_read_token(
            env.owner_client,
            "single picture token",
            resource_type="picture",
            resource_id=env.pic_a,
        )
        client = TestClient(env.server.api)
        params = {"character_id": "UNASSIGNED", "unassigned_by": "character"}

        def no_character(token):
            if token is None:
                http, hdr = env.owner_client, {}
            else:
                http, hdr = client, {"Authorization": f"Bearer {token}"}
            r = http.get(f"{API}/pictures", params=params, headers=hdr)
            assert r.status_code == 200, r.text
            ids = {p["id"] for p in r.json()}
            r = http.get(f"{API}/pictures/count", params=params, headers=hdr)
            assert r.status_code == 200, r.text
            assert r.json()["count"] == len(ids), (r.json(), ids)
            return ids

        assert no_character(None) == set(), (
            "the owner's No character view lost the stack rule"
        )
        for name, token in (("set A", env.token_a), ("picture", pic_token)):
            assert no_character(token) == {env.pic_a}, (
                f"{name} token: a named face on out-of-scope pic_b took pic_a "
                "out of No character"
            )

        def _add_pic_b_to_set_a(session):
            session.add(PictureSetMember(set_id=env.set_a, picture_id=env.pic_b))
            session.commit()

        env.server.vault.db.run_task(_add_pic_b_to_set_a)
        assert no_character(env.token_a) == set(), (
            "set A token: a named face on in-scope pic_b no longer takes its "
            "stack mate pic_a out of No character"
        )

    def test_unassigned_readers_ignore_a_stack_mate_outside_the_scope(self, env):
        """The other readers of the unassigned rule a scoped token reaches -
        No set, /pictures/stats, /pictures/search and the CHARACTER_LIKENESS
        sort - judge a stack only by the mates inside the token's scope.

        ``pic_a`` leaves set A so it is in no set; ``pic_b`` stays named and in
        set B. Search and the likeness sort are stubbed to echo the candidate
        ids the route resolved, so no model runs.
        """
        ref_char_id = self._stack_pic_a_over_named_pic_b(env)

        def _remove_pic_a_from_its_set(session):
            session.exec(
                delete(PictureSetMember).where(PictureSetMember.picture_id == env.pic_a)
            )
            session.commit()

        env.server.vault.db.run_task(_remove_pic_a_from_its_set)
        pic_token = mint_read_token(
            env.owner_client,
            "single picture token",
            resource_type="picture",
            resource_id=env.pic_a,
        )
        client = TestClient(env.server.api)

        def echo_search(session, *_args, candidate_ids=None, select_fields=None, **_kw):
            pics = Picture.find(session, id=candidate_ids, select_fields=select_fields)
            return [(pic, 1.0) for pic in pics]

        def echo_likeness(*_args, candidate_ids=None, **_kw):
            return [{"id": pid, "character_likeness": 0.0} for pid in candidate_ids]

        unassigned = {"character_id": "UNASSIGNED"}
        for name, http, hdr, expected in (
            ("owner", env.owner_client, {}, set()),
            (
                "picture token",
                client,
                {"Authorization": f"Bearer {pic_token}"},
                {env.pic_a},
            ),
        ):
            reads = {}
            with (
                patch.object(Picture, "semantic_search", echo_search),
                # The query is never compared with anything (``semantic_search``
                # echoes), so the encoders need no model download either.
                patch.object(env.server.vault, "generate_text_embedding", _no_vector),
                patch.object(
                    env.server.vault, "generate_clip_text_embedding", _no_vector
                ),
                patch.object(
                    listing_module,
                    "find_pictures_by_character_likeness_sql",
                    echo_likeness,
                ),
            ):
                for label, path, params in (
                    ("No set", "/pictures", {**unassigned, "unassigned_by": "set"}),
                    ("search", "/pictures/search", {**unassigned, "query": "x"}),
                    (
                        "likeness sort",
                        "/pictures",
                        {
                            **unassigned,
                            "sort": "CHARACTER_LIKENESS",
                            "reference_character_id": ref_char_id,
                        },
                    ),
                ):
                    r = http.get(f"{API}{path}", params=params, headers=hdr)
                    assert r.status_code == 200, r.text
                    reads[label] = {p["id"] for p in r.json()}
            r = http.get(f"{API}/pictures/stats", params=unassigned, headers=hdr)
            assert r.status_code == 200, r.text
            reads["stats"] = r.json()["total"]
            assert reads == {
                "No set": expected,
                "search": expected,
                "likeness sort": expected,
                "stats": len(expected),
            }, f"{name}: pic_b's name or set judged pic_a's stack wrongly: {reads}"

        # A stack mate inside the scope still files the stack: with both
        # pictures and set B in the project, a project token's In no set leaves
        # pic_a out.
        owner = env.owner_client
        r = owner.patch(
            f"{API}/pictures/project",
            json={"picture_ids": [env.pic_a, env.pic_b], "project_id": env.project},
        )
        assert r.status_code == 200, r.text
        r = owner.patch(
            f"{API}/picture_sets/{env.set_b}", json={"project_ids": [env.project]}
        )
        assert r.status_code == 200, r.text
        project_token = mint_read_token(
            owner, "project token", resource_type="project", resource_id=env.project
        )
        try:
            r = client.get(
                f"{API}/pictures",
                params={**unassigned, "unassigned_by": "set"},
                headers={"Authorization": f"Bearer {project_token}"},
            )
            assert r.status_code == 200, r.text
            assert {p["id"] for p in r.json()} == set(), (
                "project token: pic_b's set in the project no longer files its "
                "stack mate pic_a"
            )
        finally:
            owner.patch(f"{API}/picture_sets/{env.set_b}", json={"project_ids": []})
            owner.patch(
                f"{API}/pictures/project",
                json={"picture_ids": [env.pic_a, env.pic_b], "project_id": None},
            )

    def test_likeness_groups_ignore_a_named_stack_mate_outside_the_scope(self, env):
        """Likeness groups over No character judge a stack by the mates inside
        the token's scope too: ``pic_a`` still groups with ``pic_c``, its
        likeness neighbour in set A, although out-of-scope ``pic_b`` is named."""
        self._stack_pic_a_over_named_pic_b(env)

        def _add_pic_c_beside_pic_a(session):
            pic = Picture(file_path="/scope/pic_c.png")
            session.add(pic)
            session.flush()
            session.add(PictureSetMember(set_id=env.set_a, picture_id=pic.id))
            low, high = PictureLikeness.canon_pair(env.pic_a, pic.id)
            session.add(
                PictureLikeness(
                    picture_id_a=low, picture_id_b=high, likeness=0.9, metric="test"
                )
            )
            session.commit()
            return pic.id

        pic_c = env.server.vault.db.run_task(_add_pic_c_beside_pic_a)
        try:
            r = TestClient(env.server.api).get(
                f"{API}/pictures/likeness-groups",
                params={
                    "character_id": "UNASSIGNED",
                    "unassigned_by": "character",
                    "threshold": 0.5,
                },
                headers={"Authorization": f"Bearer {env.token_a}"},
            )
            assert r.status_code == 200, r.text
            grouped = {p["id"] for p in r.json()}
            # Exactly: the group expands pic_a's stack only as far as the
            # token's scope, so out-of-scope pic_b is not listed.
            assert grouped == {env.pic_a, pic_c}, (
                f"set A token: a named face on out-of-scope pic_b kept pic_a out "
                f"of its likeness group: {sorted(grouped)}"
            )
        finally:

            def _remove_pic_c(session):
                session.exec(
                    delete(PictureLikeness).where(
                        (PictureLikeness.picture_id_a == pic_c)
                        | (PictureLikeness.picture_id_b == pic_c)
                    )
                )
                session.exec(
                    delete(PictureSetMember).where(PictureSetMember.picture_id == pic_c)
                )
                session.exec(delete(Picture).where(Picture.id == pic_c))
                session.commit()

            env.server.vault.db.run_task(_remove_pic_c)

    @staticmethod
    def _read_views(env, token, views) -> dict:
        """GET each ``(label, path, params)`` as *token* (``None``: the owner).

        Returns ``{label: answer}``: the picture ids of a list, ``count`` of
        /pictures/count and ``total`` of /pictures/stats. Search is stubbed to
        echo the candidate ids the route resolved, so no model runs, and the
        stats cache is cleared first: it keys on the query and the token's
        scope, so an earlier test's answer for the same scope would be served.
        """
        if token is None:
            http, hdr = env.owner_client, {}
        else:
            http = TestClient(env.server.api)
            hdr = {"Authorization": f"Bearer {token}"}
        clear_stats_cache()
        answers = {}
        with _stubbed_search(env.server):
            for label, path, params in views:
                r = http.get(f"{API}{path}", params=params, headers=hdr)
                assert r.status_code == 200, f"{label}: {r.status_code} {r.text}"
                body = r.json()
                if path == "/pictures/count":
                    answers[label] = body["count"]
                elif path == "/pictures/stats":
                    answers[label] = body["total"]
                elif path == "/pictures/stream":
                    answers[label] = {p["id"] for p in body["pictures"]}
                else:
                    answers[label] = {p["id"] for p in body}
        return answers

    def test_no_set_does_not_tell_a_picture_token_its_picture_is_in_a_set(self, env):
        """A picture token sees no set, so for it ``pic_a`` is in no set
        whether or not the owner has filed it. No set, the Inbox, their stream
        and counts, stats and search used to answer ``[]`` while ``pic_a`` was
        in set A and ``[pic_a]`` once it left: a one-bit "is my picture in some
        set" oracle. The owner, and a set token whose own set holds ``pic_a``,
        still have it filed."""
        pic_token = mint_read_token(
            env.owner_client,
            "single picture token",
            resource_type="picture",
            resource_id=env.pic_a,
        )
        no_set = {"character_id": "UNASSIGNED", "unassigned_by": "set"}
        inbox = {"inbox": "all"}
        views = (
            ("No set", "/pictures", no_set),
            ("No set stream", "/pictures/stream", no_set),
            ("No set count", "/pictures/count", no_set),
            ("Inbox", "/pictures", inbox),
            ("Inbox count", "/pictures/count", inbox),
            ("stats", "/pictures/stats", {"character_id": "UNASSIGNED"}),
            ("Inbox stats", "/pictures/stats", inbox),
            ("search", "/pictures/search", {**no_set, "query": "x"}),
        )

        def listing(ids):
            return {
                label: (
                    ids
                    if path in ("/pictures", "/pictures/stream", "/pictures/search")
                    else len(ids)
                )
                for label, path, _ in views
            }

        # pic_a in set A, pic_b in set B.
        assert self._read_views(env, None, views) == listing(set()), (
            "the owner's No set no longer sees set membership"
        )
        assert self._read_views(env, env.token_a, views) == listing(set()), (
            "set A token: its own set no longer files pic_a"
        )
        assert self._read_views(env, pic_token, views) == listing({env.pic_a}), (
            "picture token: a set it cannot see took pic_a out of No set"
        )

        def _remove_pic_a_from_set_a(session):
            session.exec(
                delete(PictureSetMember).where(PictureSetMember.picture_id == env.pic_a)
            )
            session.commit()

        env.server.vault.db.run_task(_remove_pic_a_from_set_a)
        assert self._read_views(env, None, views) == listing({env.pic_a}), (
            "the owner's No set does not list pic_a once it is in no set"
        )
        assert self._read_views(env, pic_token, views) == listing({env.pic_a}), (
            "picture token: No set answers differently once pic_a left its set"
        )

    @staticmethod
    def _add_look_alike_of_pic_a(env) -> int:
        """Add ``pic_c``, in no set, with a likeness edge to ``pic_a``."""

        def _add(session):
            pic = Picture(file_path="/scope/pic_c.png")
            session.add(pic)
            session.flush()
            low, high = PictureLikeness.canon_pair(env.pic_a, pic.id)
            session.add(
                PictureLikeness(
                    picture_id_a=low, picture_id_b=high, likeness=0.9, metric="test"
                )
            )
            session.commit()
            return pic.id

        return env.server.vault.db.run_task(_add)

    @staticmethod
    def _remove_test_rows(env, picture_ids) -> None:
        """Drop what the reset does not: likeness edges, project and
        set-project links, and the hand-made pictures in *picture_ids*."""

        def _remove(session):
            session.exec(delete(PictureLikeness))
            session.exec(delete(PictureProjectMember))
            session.exec(delete(PictureSetProjectMember))
            session.exec(
                delete(PictureSetMember).where(
                    PictureSetMember.picture_id.in_(picture_ids)
                )
            )
            session.exec(delete(Picture).where(Picture.id.in_(picture_ids)))
            session.commit()

        env.server.vault.db.run_task(_remove)

    def test_a_project_token_counts_only_its_projects_sets_and_people(self, env):
        """A project token sees its project's sets and people only. ``pic_a``
        and ``pic_c`` are in the project; ``pic_a`` is in set A and has a face
        named Ref, neither of them in the project. Search, likeness groups and
        stats take no forced project, and used to count set A and Ref anyway,
        so they disagreed with the listing (which does force it) and told the
        token ``pic_a`` is filed somewhere it cannot see. Once set A and Ref
        join the project they count everywhere."""
        r = env.owner_client.post(f"{API}/characters", json={"name": "Ref"})
        assert r.status_code == 200, r.text
        ref_char_id = r.json()["character"]["id"]
        pic_c = self._add_look_alike_of_pic_a(env)

        def _file(session):
            session.add(Face(picture_id=env.pic_a, character_id=ref_char_id))
            for pid in (env.pic_a, pic_c):
                session.add(
                    PictureProjectMember(picture_id=pid, project_id=env.project)
                )
            session.commit()

        env.server.vault.db.run_task(_file)
        try:
            project_token = mint_read_token(
                env.owner_client,
                "project token",
                resource_type="project",
                resource_id=env.project,
            )
            no_set = {"character_id": "UNASSIGNED", "unassigned_by": "set"}
            no_char = {"character_id": "UNASSIGNED", "unassigned_by": "character"}
            groups = {"threshold": 0.5}
            views = (
                ("No set", "/pictures", no_set),
                ("No character", "/pictures", no_char),
                ("search No set", "/pictures/search", {**no_set, "query": "x"}),
                ("search No character", "/pictures/search", {**no_char, "query": "x"}),
                ("groups No set", "/pictures/likeness-groups", {**no_set, **groups}),
                (
                    "groups No character",
                    "/pictures/likeness-groups",
                    {**no_char, **groups},
                ),
                ("stats", "/pictures/stats", {"character_id": "UNASSIGNED"}),
            )
            both = {env.pic_a, pic_c}
            assert self._read_views(env, project_token, views) == {
                "No set": both,
                "No character": both,
                "search No set": both,
                "search No character": both,
                "groups No set": both,
                "groups No character": both,
                "stats": 2,
            }, "project token: a set or person outside the project filed pic_a"
            # The owner sees set A and Ref: pic_a is filed, so it has no group.
            assert self._read_views(env, None, views[4:]) == {
                "groups No set": set(),
                "groups No character": set(),
                "stats": 1,
            }, "the owner's views no longer count pic_a's set and person"

            def _link_to_project(session):
                session.add(
                    PictureSetProjectMember(set_id=env.set_a, project_id=env.project)
                )
                session.add(
                    CharacterProjectMember(
                        character_id=ref_char_id, project_id=env.project
                    )
                )
                session.commit()

            env.server.vault.db.run_task(_link_to_project)
            assert self._read_views(env, project_token, views) == {
                "No set": {pic_c},
                "No character": {pic_c},
                "search No set": {pic_c},
                "search No character": {pic_c},
                "groups No set": set(),
                "groups No character": set(),
                "stats": 1,
            }, "project token: the project's own set and person no longer file pic_a"
        finally:
            self._remove_test_rows(env, [pic_c])

    def test_no_set_does_not_tell_a_character_token_its_pictures_are_in_sets(self, env):
        """A person token sees no set. Its pictures, ``pic_a`` (set A) and
        ``pic_b`` (set B), are in no set for it on search and likeness groups,
        which, unlike the listing, do not force the person filter. Its own
        person still files them for No character."""
        r = env.owner_client.post(f"{API}/characters", json={"name": "Ref"})
        assert r.status_code == 200, r.text
        ref_char_id = r.json()["character"]["id"]

        def _name_both_and_link(session):
            for pid in (env.pic_a, env.pic_b):
                session.add(Face(picture_id=pid, character_id=ref_char_id))
            low, high = PictureLikeness.canon_pair(env.pic_a, env.pic_b)
            session.add(
                PictureLikeness(
                    picture_id_a=low, picture_id_b=high, likeness=0.9, metric="test"
                )
            )
            session.commit()

        env.server.vault.db.run_task(_name_both_and_link)
        try:
            char_token = mint_read_token(
                env.owner_client,
                "person token",
                resource_type="character",
                resource_id=ref_char_id,
            )
            no_set = {"character_id": "UNASSIGNED", "unassigned_by": "set"}
            no_char = {"character_id": "UNASSIGNED", "unassigned_by": "character"}
            groups = {"threshold": 0.5}
            views = (
                ("search No set", "/pictures/search", {**no_set, "query": "x"}),
                ("groups No set", "/pictures/likeness-groups", {**no_set, **groups}),
                ("search No character", "/pictures/search", {**no_char, "query": "x"}),
                (
                    "groups No character",
                    "/pictures/likeness-groups",
                    {**no_char, **groups},
                ),
                ("stats", "/pictures/stats", {"character_id": "UNASSIGNED"}),
            )
            both = {env.pic_a, env.pic_b}
            assert self._read_views(env, char_token, views) == {
                "search No set": both,
                "groups No set": both,
                "search No character": set(),
                "groups No character": set(),
                "stats": 0,
            }, "person token: a set it cannot see filed its pictures"
            assert self._read_views(env, None, views[:2]) == {
                "search No set": set(),
                "groups No set": set(),
            }, "the owner's No set no longer sees set membership"
        finally:
            self._remove_test_rows(env, [])

    def test_a_scoped_token_cannot_move_the_assignment_project(self, env):
        """``project_id`` also picks which project's sets and people count as
        assigned in the unassigned views. The gate's project-filter check
        (``enforce_project_filter_scope``) refuses it for a token that sees no
        project, and lets a project token name only its own: so no token can
        move the assignment scope to a project it cannot see."""
        owner = env.owner_client
        tokens = {
            "picture": mint_read_token(
                owner, "picture token", resource_type="picture", resource_id=env.pic_a
            ),
            "set": env.token_a,
            "person": None,
            "project": mint_read_token(
                owner, "project token", resource_type="project", resource_id=env.project
            ),
        }
        r = owner.post(f"{API}/characters", json={"name": "Ref"})
        assert r.status_code == 200, r.text
        tokens["person"] = mint_read_token(
            owner,
            "person token",
            resource_type="character",
            resource_id=r.json()["character"]["id"],
        )
        unassigned = {"character_id": "UNASSIGNED"}
        paths = (
            "/pictures",
            "/pictures/stream",
            "/pictures/count",
            "/pictures/search",
            "/pictures/stats",
            "/pictures/likeness-groups",
        )
        client = TestClient(env.server.api)

        def status(token, project_id, path):
            params = {**unassigned, "project_id": project_id}
            if path == "/pictures/search":
                params["query"] = "x"
            return client.get(
                f"{API}{path}",
                params=params,
                headers={"Authorization": f"Bearer {token}"},
            ).status_code

        # Stubbed so that a request the gate let through is answered rather
        # than failing on the model download: a 200 must read as a 200.
        with _stubbed_search(env.server):
            refused = {
                (name, project_id, path): status(token, project_id, path)
                for name, token in tokens.items()
                for project_id in (
                    ("UNASSIGNED", "999999")
                    if name == "project"
                    else (str(env.project), "UNASSIGNED")
                )
                for path in paths
            }
        assert set(refused.values()) == {403}, {
            k: v for k, v in refused.items() if v != 403
        }
        # The positive control: the project token's own project is answered.
        own = tuple(
            (path, path, {**unassigned, "project_id": env.project})
            for path in paths
            if path != "/pictures/search"
        ) + (
            (
                "/pictures/search",
                "/pictures/search",
                {**unassigned, "project_id": env.project, "query": "x"},
            ),
        )
        assert set(self._read_views(env, tokens["project"], own)) == set(paths)

    def test_a_refusal_logs_how_many_ids_the_token_sees_not_which(self, env, caplog):
        """A refused set or project filter, and a refused project path, log the
        refused value and how many sets or projects the token may see - never
        the visible ids themselves, which a token could otherwise write into
        the log on every request. A filter by the token's own set is answered
        and logs no refusal."""

        def _link_sets_to_project(session):
            for set_id in (env.set_a, env.set_b):
                session.add(
                    PictureSetProjectMember(set_id=set_id, project_id=env.project)
                )
            session.commit()

        env.server.vault.db.run_task(_link_sets_to_project)
        try:
            project_token = mint_read_token(
                env.owner_client,
                "project token",
                resource_type="project",
                resource_id=env.project,
            )
            client = TestClient(env.server.api)
            hdr = {"Authorization": f"Bearer {project_token}"}
            with caplog.at_level(logging.WARNING, logger="pixlstash.authz.membership"):
                r = client.get(
                    f"{API}/pictures", params={"set_id": env.set_a}, headers=hdr
                )
                assert r.status_code == 200, r.text
                assert {p["id"] for p in r.json()} == set()
                assert not [
                    rec for rec in caplog.records if "refusing" in rec.getMessage()
                ], "a filter by the token's own set was logged as a refusal"
                for path, params in (
                    ("/pictures", {"set_id": "424242"}),
                    ("/pictures", {"project_id": "424242"}),
                    ("/projects/424242", {}),
                ):
                    r = client.get(f"{API}{path}", params=params, headers=hdr)
                    assert r.status_code == 403, (path, params, r.text)
            refusals = [
                rec
                for rec in caplog.records
                if rec.name == "pixlstash.authz.membership"
                and "refusing" in rec.getMessage()
            ]
            assert len(refusals) == 3, [rec.getMessage() for rec in refusals]
            for rec, seen in zip(
                refusals, ("2 set(s)", "1 project(s)", "1 project(s)")
            ):
                message = rec.getMessage()
                assert "424242" in message and seen in message, message
                assert not any(
                    isinstance(arg, (list, tuple, set, frozenset)) for arg in rec.args
                ), f"a refusal logged a collection of ids: {message}"
        finally:
            self._remove_test_rows(env, [])

    def test_scrapheap_listing_cannot_leak_out_of_scope_pictures(self, env):
        """The Scrapheap view must honour token scope. Regression: the
        ``only_deleted`` branch of the listing applied no set, character or
        project scope, so a share token listed every trashed picture."""
        owner = env.owner_client
        r = owner.patch(
            f"{API}/pictures/project",
            json={"picture_ids": [env.pic_a], "project_id": env.project},
        )
        assert r.status_code == 200, r.text
        project_token = mint_read_token(
            owner, "project token", resource_type="project", resource_id=env.project
        )
        try:
            for pid in (env.pic_a, env.pic_b):
                r = owner.delete(f"{API}/pictures/{pid}")
                assert r.status_code == 200, r.text
            r = owner.get(f"{API}/pictures", params={"only_deleted": "true"})
            assert r.status_code == 200, r.text
            assert {p["id"] for p in r.json()} == {env.pic_a, env.pic_b}

            client = TestClient(env.server.api)
            for name, token in (("set A", env.token_a), ("project", project_token)):
                hdr = {"Authorization": f"Bearer {token}"}
                for path, params, expected in (
                    ("/pictures", {"only_deleted": "true"}, {env.pic_a}),
                    (
                        "/pictures",
                        {"only_deleted": "true", "fields": "grid"},
                        {env.pic_a},
                    ),
                    ("/pictures", {"character_id": "SCRAPHEAP"}, {env.pic_a}),
                    ("/pictures", {"only_deleted": "true", "id": env.pic_b}, set()),
                    ("/pictures/stream", {"only_deleted": "true"}, {env.pic_a}),
                ):
                    r = client.get(f"{API}{path}", headers=hdr, params=params)
                    assert r.status_code == 200, r.text
                    body = r.json()
                    rows = body["pictures"] if isinstance(body, dict) else body
                    ids = {p["id"] for p in rows}
                    assert ids == expected, (
                        f"{name} token saw Scrapheap ids {sorted(ids)} via "
                        f"{path} {params}; its grant holds only {env.pic_a}"
                    )
                r = client.get(
                    f"{API}/pictures/count",
                    headers=hdr,
                    params={"only_deleted": "true"},
                )
                assert r.status_code == 200, r.text
                assert r.json().get("count") == 1, (
                    f"{name} token counted the whole Scrapheap: {r.json()}"
                )
        finally:
            r = owner.post(
                f"{API}/pictures/scrapheap/restore",
                json={"picture_ids": [env.pic_a, env.pic_b]},
            )
            assert r.status_code == 200, r.text
            r = owner.patch(
                f"{API}/pictures/project",
                json={"picture_ids": [env.pic_a], "project_id": None},
            )
            assert r.status_code == 200, r.text

    def test_shared_only_under_a_share_link_matches_nothing(self, env):
        """A share link is not told which of its pictures the owner shared alone.

        pic_a also has its own picture link. What the owner has shared is refused
        to every scoped token (``POST /users/me/shared-picture-ids/batch``), so
        under a link "Shared only" matches nothing, under both sorts.
        """

        def _seed(session: Session):
            person = Character(name="Person")
            session.add(person)
            session.flush()
            session.add(
                Face(
                    picture_id=env.pic_a,
                    character_id=person.id,
                    features=np.ones(8, np.float32).tobytes(),
                )
            )
            session.commit()
            return int(person.id)

        def _unseed(session: Session):
            session.exec(delete(Face).where(Face.character_id == person_id))
            session.commit()

        person_id = env.server.vault.db.run_task(_seed)
        try:
            mint_read_token(
                env.owner_client,
                "picture A token",
                resource_type="picture",
                resource_id=env.pic_a,
            )
            link = TestClient(env.server.api)
            link.headers.update({"Authorization": f"Bearer {env.token_a}"})
            sorts = {
                "default": {},
                "likeness": {
                    "sort": "CHARACTER_LIKENESS",
                    "reference_character_id": person_id,
                },
            }
            for name, sort in sorts.items():
                shared = {**sort, "shared_only": "true"}
                r = env.owner_client.get(
                    f"{API}/pictures", params={**shared, "set_id": env.set_a}
                )
                assert [p["id"] for p in r.json()] == [env.pic_a], (
                    f"the owner's Shared only lost pic_a under the {name} sort"
                )
                r = link.get(f"{API}/pictures", params=sort)
                assert [p["id"] for p in r.json()] == [env.pic_a], (
                    f"the set link lost its own picture under the {name} sort"
                )
                r = link.get(f"{API}/pictures", params=shared)
                assert r.status_code == 200, r.text
                assert r.json() == [], (
                    f"Shared only told the set link which of its pictures has "
                    f"its own link under the {name} sort: {r.json()}"
                )
                r = link.get(f"{API}/pictures/count", params=shared)
                assert r.json() == {"count": 0}, (
                    f"Shared only's count under the {name} sort: {r.json()}"
                )
        finally:
            env.server.vault.db.run_task(_unseed)

    def test_scoped_token_cannot_read_other_picture_fields(self, env):
        """GET /pictures/{id}/{field} must enforce scope. Regression: it sat
        unguarded between get_picture and get_picture_metadata."""
        client = TestClient(env.server.api)
        hdr = {"Authorization": f"Bearer {env.token_a}"}
        for field in ("file_path", "width", "thumbnail"):
            r = client.get(f"{API}/pictures/{env.pic_b}/{field}", headers=hdr)
            assert r.status_code in {403, 404}, (
                f"Set-A token read pic_b field '{field}', got {r.status_code}: {r.text}"
            )
        # In-scope field still readable (no over-block).
        r = client.get(f"{API}/pictures/{env.pic_a}/width", headers=hdr)
        assert r.status_code == 200, (
            f"Set-A token wrongly blocked from its own picture field: {r.text}"
        )

    def test_scoped_token_cannot_read_other_picture_character_likeness(self, env):
        """GET /pictures/{id}/character_likeness must enforce scope. Regression
        (R2): it sat unguarded alongside get_picture / get_picture_metadata /
        get_picture_field and leaked picture existence, likeness scores, and the
        face-extraction ``ready`` flag to any scoped token.

        ML helpers are stubbed so the in-scope (positive) path is deterministic
        and GPU-free; the out-of-scope (negative) path is rejected by
        ``enforce_picture_scope`` before any ML/DB work runs.
        """
        # A reference character is required by the endpoint's query. Its face
        # on pic_a puts it inside the set-A token's character scope.
        r = env.owner_client.post(f"{API}/characters", json={"name": "Ref"})
        assert r.status_code == 200, r.text
        ref_char_id = r.json()["character"]["id"]

        def _seed(session: Session):
            session.add(Face(picture_id=env.pic_a, character_id=ref_char_id))
            session.commit()

        env.server.vault.db.run_task(_seed)

        client = TestClient(env.server.api)
        hdr = {"Authorization": f"Bearer {env.token_a}"}
        params = {"reference_character_id": str(ref_char_id)}

        # Negative: set-A token must not read set-B picture likeness.
        r = client.get(
            f"{API}/pictures/{env.pic_b}/character_likeness",
            params=params,
            headers=hdr,
        )
        assert r.status_code in {403, 404}, (
            f"Set-A token read pic_b character_likeness, got {r.status_code}: {r.text}"
        )

        # Positive: in-scope picture still readable (no over-block).
        # Stub the ML helpers so any face-bearing path is deterministic
        # and never touches the GPU.
        def _fake_select_reference_faces(
            session, character_id, max_refs=10, model_pack=None
        ):
            return []

        def _fake_compute_likeness(reference_faces, candidate_faces):
            return {}

        with (
            patch.object(
                likeness_module,
                "select_reference_faces_for_character",
                _fake_select_reference_faces,
            ),
            patch.object(
                likeness_module,
                "compute_character_likeness_for_faces",
                _fake_compute_likeness,
            ),
        ):
            r = client.get(
                f"{API}/pictures/{env.pic_a}/character_likeness",
                params=params,
                headers=hdr,
            )
        assert r.status_code == 200, (
            f"Set-A token wrongly blocked from its own picture's "
            f"character_likeness: {r.text}"
        )
        body = r.json()
        assert body["picture_id"] == env.pic_a
        assert "ready" in body, (
            f"character_likeness response missing 'ready' flag: {body}"
        )

    def test_scoped_token_cannot_score_against_a_person_outside_its_scope(self, env):
        """GET /pictures/{id}/character_likeness refuses a reference person
        the token cannot see, on every ``character_id`` branch, and still
        scores against one it can.

        A set token's people are those with a face in the set: ``Ref`` has a
        face on pic_a (set A), ``Other`` only on pic_b (set B). A person id
        that does not exist is refused like ``Other``, so the 403 does not say
        whether an id exists.
        """

        def _seed(session: Session):
            ref = Character(name="Ref")
            other = Character(name="Other")
            session.add_all([ref, other])
            session.flush()
            face = Face(picture_id=env.pic_a, character_id=ref.id)
            session.add(face)
            session.add(Face(picture_id=env.pic_b, character_id=other.id))
            session.commit()
            return int(ref.id), int(other.id), int(face.id)

        ref_id, other_id, face_id = env.server.vault.db.run_task(_seed)
        path = f"{API}/pictures/{env.pic_a}/character_likeness"
        assert_real_route(
            env.server.api,
            "GET",
            path,
            template=f"{API}/pictures/{{id}}/character_likeness",
        )
        client = TestClient(env.server.api)
        hdr = {"Authorization": f"Bearer {env.token_a}"}

        def score(http, person_id, character_id=None, **kwargs):
            params = {"reference_character_id": str(person_id)}
            if character_id is not None:
                params["character_id"] = character_id
            with (
                patch.object(
                    likeness_module,
                    "select_reference_faces_for_character",
                    lambda session, character_id, max_refs=10, model_pack=None: [],
                ),
                patch.object(
                    likeness_module,
                    "compute_character_likeness_for_faces",
                    lambda reference_faces, candidate_faces: {face_id: 0.75},
                ),
            ):
                return http.get(path, params=params, **kwargs)

        missing_id = other_id + 1000
        for character_id in (None, "ALL", "UNASSIGNED", str(ref_id)):
            for person_id in (other_id, missing_id):
                r = score(client, person_id, character_id, headers=hdr)
                assert r.status_code == 403, (
                    f"set-A token scored pic_a against person {person_id} "
                    f"(character_id={character_id}): {r.status_code} {r.text}"
                )

        # The owner may score against Other, so the refusal is the token's.
        r = score(env.owner_client, other_id)
        assert r.status_code == 200, r.text
        assert r.json()["character_likeness"] == 0.75, r.json()

        r = score(client, ref_id, headers=hdr)
        assert r.status_code == 200, (
            f"set-A token wrongly refused a person in its scope: {r.text}"
        )
        assert r.json()["character_likeness"] == 0.75, r.json()

    def test_character_likeness_filter_counts_only_a_tokens_people_and_sets(self, env):
        """The ``character_id`` filter of GET /pictures/{id}/character_likeness
        tells a project token nothing about people and sets outside its
        project. ``pic_a`` is in the project, in set A and has a face named
        Other; neither is in the project. Naming Other is refused (it would
        say whether ``pic_a`` has a face named Other), and UNASSIGNED does not
        count set A or Other, so Other's face is scored as unassigned. Once
        both join the project the token may name Other and they count, as they
        always do for the owner."""

        def _seed(session: Session):
            ref = Character(name="Ref")
            other = Character(name="Other")
            session.add_all([ref, other])
            session.flush()
            face = Face(picture_id=env.pic_a, character_id=other.id)
            session.add(face)
            session.add(
                PictureProjectMember(picture_id=env.pic_a, project_id=env.project)
            )
            session.add(
                CharacterProjectMember(character_id=ref.id, project_id=env.project)
            )
            session.commit()
            return int(ref.id), int(other.id), int(face.id)

        ref_id, other_id, face_id = env.server.vault.db.run_task(_seed)
        project_token = mint_read_token(
            env.owner_client,
            "project token",
            resource_type="project",
            resource_id=env.project,
        )
        path = f"{API}/pictures/{env.pic_a}/character_likeness"
        client = TestClient(env.server.api)
        hdr = {"Authorization": f"Bearer {project_token}"}

        def score(http, character_id, **kwargs):
            params = {
                "reference_character_id": str(ref_id),
                "character_id": character_id,
            }
            with (
                patch.object(
                    likeness_module,
                    "select_reference_faces_for_character",
                    lambda session, character_id, max_refs=10, model_pack=None: [],
                ),
                patch.object(
                    likeness_module,
                    "compute_character_likeness_for_faces",
                    lambda reference_faces, candidate_faces: {face_id: 0.75},
                ),
            ):
                r = http.get(path, params=params, **kwargs)
            return r.status_code, r.json()

        status, body = score(client, str(other_id), headers=hdr)
        assert status == 403, f"project token named Other: {status} {body}"
        status, body = score(client, "UNASSIGNED", headers=hdr)
        unassigned = (status, body.get("eligible"), body.get("character_likeness"))
        assert unassigned == (200, True, 0.75), (
            "project token: set A or Other filed pic_a, or Other's face "
            f"was left out: {status} {body}"
        )
        for keyword in ("ALL", ""):
            status, body = score(client, keyword, headers=hdr)
            assert status == 200, f"{keyword!r}: {status} {body}"
        assert score(env.owner_client, str(other_id))[1]["eligible"] is True
        assert score(env.owner_client, "UNASSIGNED")[1]["eligible"] is False

        def _link_to_project(session):
            session.add(
                PictureSetProjectMember(set_id=env.set_a, project_id=env.project)
            )
            session.add(
                CharacterProjectMember(character_id=other_id, project_id=env.project)
            )
            session.commit()

        env.server.vault.db.run_task(_link_to_project)
        status, body = score(client, str(other_id), headers=hdr)
        assert (status, body.get("character_likeness")) == (200, 0.75), (
            f"project token refused a person in its project: {status} {body}"
        )
        status, body = score(client, "UNASSIGNED", headers=hdr)
        assert (status, body.get("eligible")) == (200, False), (
            f"project token: its own set and person do not file pic_a: {body}"
        )

    def test_scoped_token_cannot_read_stack_outside_scope(self, env):
        """Stack read endpoints must not leak out-of-scope pictures. Regression
        for unscoped /stacks/{id}/pictures and /pictures/{id}/stack.

        Uses a single-picture token (allow-set is exactly {pic_a}) so that
        stacking pic_a with pic_b cannot widen scope via set-membership
        propagation the way a set-scoped token would.

        The stack this creates is dropped again by ``env``'s reset, so the next
        test still sees the unstacked two-picture library it was written for.
        """
        # Single-picture share token for pic_a only.
        pic_token = mint_read_token(
            env.owner_client,
            "single picture token",
            resource_type="picture",
            resource_id=env.pic_a,
        )

        # Owner stacks pic_a and pic_b together.
        r = env.owner_client.post(
            f"{API}/stacks", json={"picture_ids": [env.pic_a, env.pic_b]}
        )
        assert r.status_code in {200, 201}, r.text
        r = env.owner_client.get(f"{API}/pictures/{env.pic_a}/stack")
        assert r.status_code == 200, r.text
        stack_id = r.json().get("id")
        assert stack_id is not None, f"no stack id in {r.json()}"

        client = TestClient(env.server.api)
        hdr = {"Authorization": f"Bearer {pic_token}"}
        r = client.get(f"{API}/stacks/{stack_id}/pictures?fields=metadata", headers=hdr)
        assert r.status_code in {200, 404}, r.text
        if r.status_code == 200:
            ids = {row.get("id") for row in r.json()}
            assert ids <= {env.pic_a}, (
                f"Stack pictures leaked out-of-scope picture(s): {ids}"
            )
        r = client.get(f"{API}/pictures/{env.pic_b}/stack", headers=hdr)
        assert r.status_code in {403, 404}, (
            f"pic_a token learned pic_b's stack, got {r.status_code}: {r.text}"
        )

    def test_the_stack_lookup_does_not_tell_a_token_what_is_unstacked(self, env):
        """Outside its grant a token gets one refusal, whether the picture is
        unstacked, stacked or missing, so the answer does not say which ids in
        the library exist or are stacked. Nothing is stacked here."""
        missing = max(env.pic_a, env.pic_b) + 1000
        client = TestClient(env.server.api)
        hdr = {"Authorization": f"Bearer {env.token_a}"}
        for pid in (env.pic_b, missing):
            r = client.get(f"{API}/pictures/{pid}/stack", headers=hdr)
            assert r.status_code == 404, (
                f"set A token got {r.status_code} for picture {pid}: {r.text}"
            )
        for who, r in (
            (
                "set A token",
                client.get(f"{API}/pictures/{env.pic_a}/stack", headers=hdr),
            ),
            ("owner", env.owner_client.get(f"{API}/pictures/{env.pic_b}/stack")),
        ):
            assert r.status_code == 200, f"{who}: {r.text}"
            assert (r.json()["stack_id"], r.json()["picture_ids"]) == (None, []), (
                f"{who}: {r.text}"
            )

    @staticmethod
    def _stack_after_membership(server, picture_ids):
        """Stack *picture_ids* in the DB, leaving set membership as it is.

        The stack API unions the members' sets, so it cannot straddle a set; an
        auto-stack pass over an already-shared set can, and this is its shape.
        """

        def _stack(session: Session):
            stack = PictureStack()
            session.add(stack)
            session.commit()
            session.refresh(stack)
            for position, picture_id in enumerate(picture_ids):
                pic = session.get(Picture, picture_id)
                pic.stack_id = stack.id
                pic.stack_position = position
                session.add(pic)
            session.commit()

        server.vault.db.run_task(_stack)

    def test_set_routes_cannot_widen_a_set_token_through_a_stack(self, env):
        """The set routes that expand stacks keep an out-of-set sibling back."""
        self._stack_after_membership(env.server, [env.pic_a, env.pic_b])
        client = TestClient(env.server.api)
        hdr = {"Authorization": f"Bearer {env.token_a}"}
        members = f"{API}/picture_sets/{env.set_a}/members"
        detail = f"{API}/picture_sets/{env.set_a}"
        membership = f"{API}/picture_sets/membership"
        expand = {"expand_stacks": "true"}

        # The owner still gets the whole stack from each route.
        r = env.owner_client.get(members, params=expand)
        assert r.status_code == 200, r.text
        assert set(r.json()["picture_ids"]) == {env.pic_a, env.pic_b}
        r = env.owner_client.get(detail, params=expand)
        assert r.status_code == 200, r.text
        assert {p["id"] for p in r.json()["pictures"]} == {env.pic_a, env.pic_b}
        r = env.owner_client.post(membership, json={"picture_ids": [env.pic_a]})
        assert r.status_code == 200, r.text
        assert r.json() == {str(env.set_a): [env.pic_a], str(env.set_b): [env.pic_b]}

        r = client.get(members, params=expand, headers=hdr)
        assert r.status_code == 200, r.text
        assert r.json()["picture_ids"] == [env.pic_a], "members leaked the sibling"
        r = client.get(detail, params=expand, headers=hdr)
        assert r.status_code == 200, r.text
        assert [p["id"] for p in r.json()["pictures"]] == [env.pic_a], (
            "set detail leaked the sibling"
        )
        r = client.get(detail, params={"info": "true"}, headers=hdr)
        assert r.status_code == 200, r.text
        assert r.json()["picture_count"] == 1, "set count included the sibling"
        r = client.post(membership, json={"picture_ids": [env.pic_a]}, headers=hdr)
        assert r.status_code == 200, r.text
        assert r.json() == {str(env.set_a): [env.pic_a]}, (
            "membership leaked the sibling and its set"
        )

    def test_a_link_reading_a_stack_stores_no_order(self, env):
        """A link that reads a stack with no stored order leaves it unordered.

        The link sees ``pic_a`` and ``pic_c`` of the stack but not ``pic_b``, so
        an order stored from its read would rank the stack without ``pic_b``.
        The owner's read still stores the order.
        """

        def _stack_without_order(session: Session) -> tuple[int, int]:
            pic_c = Picture(file_path="/home/me/pictures/third.png")
            stack = PictureStack()
            session.add_all([pic_c, stack])
            session.commit()
            session.add(PictureSetMember(set_id=env.set_a, picture_id=pic_c.id))
            for picture_id in (env.pic_a, env.pic_b, pic_c.id):
                pic = session.get(Picture, picture_id)
                pic.stack_id = stack.id
                pic.stack_position = None
                session.add(pic)
            session.commit()
            return stack.id, pic_c.id

        def _remove_third(session: Session, picture_id: int):
            session.exec(
                delete(PictureSetMember).where(
                    PictureSetMember.picture_id == picture_id
                )
            )
            session.exec(delete(Picture).where(Picture.id == picture_id))
            session.commit()

        stack_id, pic_c = env.server.vault.db.run_task(_stack_without_order)
        members = [env.pic_a, env.pic_b, pic_c]

        def _positions(session: Session) -> dict:
            return {
                pic.id: pic.stack_position
                for pic in session.exec(
                    select(Picture).where(Picture.id.in_(members))
                ).all()
            }

        client = TestClient(env.server.api)
        hdr = {"Authorization": f"Bearer {env.token_a}"}
        try:
            for path in (
                f"/stacks/{stack_id}",
                f"/stacks/{stack_id}/pictures",
                f"/pictures/{env.pic_a}/stack",
            ):
                r = client.get(f"{API}{path}", headers=hdr)
                assert r.status_code == 200, f"{path}: {r.text}"
                body = r.json()
                ids = (
                    body["picture_ids"]
                    if isinstance(body, dict)
                    else [row["id"] for row in body]
                )
                assert sorted(ids) == sorted([env.pic_a, pic_c]), f"{path}: {r.text}"
                assert env.server.vault.db.run_task(_positions) == dict.fromkeys(
                    members
                ), f"a set link's read of {path} stored a stack order"

            r = env.owner_client.get(f"{API}/stacks/{stack_id}")
            assert r.status_code == 200, r.text
            assert set(env.server.vault.db.run_task(_positions).values()) == {0, 1, 2}
        finally:
            env.server.vault.db.run_task(_remove_third, pic_c)

    def test_membership_names_only_the_sets_a_token_can_see(self, env):
        """A picture in a private set too does not name that set to a token."""

        def _add_to_set_b(session: Session):
            session.add(PictureSetMember(set_id=env.set_b, picture_id=env.pic_a))
            session.commit()

        env.server.vault.db.run_task(_add_to_set_b)
        path = f"{API}/picture_sets/membership"
        body = {"picture_ids": [env.pic_a]}

        r = env.owner_client.post(path, json=body)
        assert r.status_code == 200, r.text
        assert r.json() == {str(env.set_a): [env.pic_a], str(env.set_b): [env.pic_a]}

        client = TestClient(env.server.api)
        r = client.post(
            path, json=body, headers={"Authorization": f"Bearer {env.token_a}"}
        )
        assert r.status_code == 200, r.text
        assert r.json() == {str(env.set_a): [env.pic_a]}, (
            "membership named a set outside the token"
        )

        pic_token = mint_read_token(
            env.owner_client,
            "pic A token",
            resource_type="picture",
            resource_id=env.pic_a,
        )
        r = client.post(
            path, json=body, headers={"Authorization": f"Bearer {pic_token}"}
        )
        assert r.status_code == 200, r.text
        assert r.json() == {}, "membership named a set to a picture token"

    def test_a_project_token_expands_a_stack_inside_its_project(self, env):
        """A stack mate in the project but outside the set still expands."""

        def _share_with_project(session: Session):
            session.add(
                PictureSetProjectMember(set_id=env.set_a, project_id=env.project)
            )
            for picture_id in (env.pic_a, env.pic_b):
                session.add(
                    PictureProjectMember(picture_id=picture_id, project_id=env.project)
                )
            session.commit()

        def _unshare(session: Session):
            session.exec(
                delete(PictureSetProjectMember).where(
                    PictureSetProjectMember.project_id == env.project
                )
            )
            session.exec(
                delete(PictureProjectMember).where(
                    PictureProjectMember.project_id == env.project
                )
            )
            session.commit()

        env.server.vault.db.run_task(_share_with_project)
        try:
            self._stack_after_membership(env.server, [env.pic_a, env.pic_b])
            token = mint_read_token(
                env.owner_client,
                "project token",
                resource_type="project",
                resource_id=env.project,
            )
            client = TestClient(env.server.api)
            hdr = {"Authorization": f"Bearer {token}"}
            expand = {"expand_stacks": "true"}

            r = client.get(
                f"{API}/picture_sets/{env.set_a}/members", params=expand, headers=hdr
            )
            assert r.status_code == 200, r.text
            assert set(r.json()["picture_ids"]) == {env.pic_a, env.pic_b}
            r = client.get(
                f"{API}/picture_sets/{env.set_a}", params=expand, headers=hdr
            )
            assert r.status_code == 200, r.text
            assert {p["id"] for p in r.json()["pictures"]} == {env.pic_a, env.pic_b}
        finally:
            env.server.vault.db.run_task(_unshare)

    def test_likeness_groups_cannot_widen_a_set_token_through_a_stack(self, env):
        """A look-alike group expands its stacks only as far as the token's set."""

        def _add_look_alike(session: Session) -> int:
            pic = Picture(file_path="/home/me/pictures/look-alike.png")
            session.add(pic)
            session.commit()
            session.refresh(pic)
            session.add(PictureSetMember(set_id=env.set_a, picture_id=pic.id))
            session.add(
                PictureLikeness(
                    picture_id_a=env.pic_a,
                    picture_id_b=pic.id,
                    likeness=0.9,
                    metric="test",
                )
            )
            session.commit()
            return pic.id

        def _remove_look_alike(session: Session, picture_id: int):
            session.exec(delete(PictureLikeness))
            session.exec(
                delete(PictureSetMember).where(
                    PictureSetMember.picture_id == picture_id
                )
            )
            session.exec(delete(Picture).where(Picture.id == picture_id))
            session.commit()

        def _add_outside(session: Session) -> int:
            pic = Picture(file_path="/home/me/pictures/outside.png")
            session.add(pic)
            session.commit()
            session.refresh(pic)
            return pic.id

        pic_c = env.server.vault.db.run_task(_add_look_alike)
        pic_d = env.server.vault.db.run_task(_add_outside)
        try:
            self._stack_after_membership(env.server, [env.pic_a, env.pic_b])
            path = f"{API}/pictures/likeness-groups"

            r = env.owner_client.get(path)
            assert r.status_code == 200, r.text
            assert {p["id"] for p in r.json()} == {env.pic_a, env.pic_b, pic_c}

            r = TestClient(env.server.api).get(
                path, headers={"Authorization": f"Bearer {env.token_a}"}
            )
            assert r.status_code == 200, r.text
            assert {p["id"] for p in r.json()} == {env.pic_a, pic_c}, (
                "likeness groups leaked the out-of-set stack sibling"
            )
            stack_ids = {p["id"]: p["stack_id"] for p in r.json()}
            assert stack_ids[env.pic_a] is None, "the stack of one showed"

            # With pic C stacked too, every member is stacked to the owner, so
            # no group shows; to the token neither is, so its group still does.
            self._stack_after_membership(env.server, [pic_c, pic_d])
            r = env.owner_client.get(path)
            assert r.status_code == 200, r.text
            assert r.json() == []
            r = TestClient(env.server.api).get(
                path, headers={"Authorization": f"Bearer {env.token_a}"}
            )
            assert r.status_code == 200, r.text
            assert {p["id"] for p in r.json()} == {env.pic_a, pic_c}
        finally:
            for pic in (pic_c, pic_d):
                env.server.vault.db.run_task(_remove_look_alike, pic)

    def test_a_share_link_counts_only_the_stack_members_it_can_see(self, env):
        """``stack_count`` under a share link counts only the members in scope."""
        self._stack_after_membership(env.server, [env.pic_a, env.pic_b])
        pic_token = mint_read_token(
            env.owner_client,
            "single picture token",
            resource_type="picture",
            resource_id=env.pic_a,
        )

        def _counts(token, path, **params):
            if token:
                client = TestClient(env.server.api)
                client.headers["Authorization"] = f"Bearer {token}"
            else:
                client = env.owner_client
            r = client.get(f"{API}{path}", params=params)
            assert r.status_code == 200, f"{path}: {r.status_code} {r.text}"
            body = r.json()
            rows = body["pictures"] if isinstance(body, dict) else body
            return {row["id"]: row.get("stack_count") for row in rows}

        set_path = f"/picture_sets/{env.set_a}"
        grid = {"fields": "grid", "stack_leaders_only": "true"}
        assert _counts(None, set_path) == {env.pic_a: 2}
        assert _counts(None, "/pictures", **grid) == {env.pic_a: 2}
        assert _counts(env.token_a, set_path) == {env.pic_a: 0}
        assert _counts(env.token_a, "/pictures", **grid) == {env.pic_a: 0}
        assert _counts(pic_token, "/pictures", **grid) == {env.pic_a: 0}

        # Positive control: once the sibling joins set A, the link counts it.
        r = env.owner_client.post(f"{API}/picture_sets/{env.set_a}/members/{env.pic_b}")
        assert r.status_code in {200, 201, 204}, r.text
        assert _counts(env.token_a, set_path) == {env.pic_a: 2}
        assert _counts(env.token_a, "/pictures", **grid) == {env.pic_a: 2}

    def test_character_and_project_links_stack_only_the_members_they_see(self, env):
        """A character or project link counts, filters and opens a stack by the
        members in its grant, as a set link does."""
        self._stack_after_membership(env.server, [env.pic_a, env.pic_b])
        stack_id = env.server.vault.db.run_task(
            lambda session: session.get(Picture, env.pic_a).stack_id
        )

        def _add_character(session: Session) -> int:
            character = Character(name="Stack count")
            session.add(character)
            session.commit()
            session.refresh(character)
            return character.id

        character_id = env.server.vault.db.run_task(_add_character)

        def _cover(session: Session, picture_id: int):
            session.add(
                Face(picture_id=picture_id, face_index=90, character_id=character_id)
            )
            session.add(
                PictureProjectMember(picture_id=picture_id, project_id=env.project)
            )
            session.commit()

        def _uncover(session: Session):
            session.exec(delete(Face).where(Face.character_id == character_id))
            session.exec(
                delete(PictureProjectMember).where(
                    PictureProjectMember.project_id == env.project
                )
            )
            session.commit()

        def _seen(client):
            r = client.get(
                f"{API}/pictures",
                params={"fields": "grid", "stack_leaders_only": "true"},
            )
            assert r.status_code == 200, r.text
            counts = {row["id"]: row.get("stack_count") for row in r.json()}
            filtered = []
            for state in ("stacked", "unstacked"):
                r = client.get(f"{API}/pictures", params={"stack_state": state})
                assert r.status_code == 200, r.text
                filtered.append(len(r.json()))
            routes = [
                client.get(f"{API}{path}").status_code
                for path in (f"/stacks/{stack_id}", f"/stacks/{stack_id}/pictures")
            ]
            return counts, filtered, routes

        clients = {"owner": env.owner_client}
        for kind, resource_id in (
            ("character", character_id),
            ("project", env.project),
        ):
            token = mint_read_token(
                env.owner_client,
                f"{kind} token",
                resource_type=kind,
                resource_id=resource_id,
            )
            clients[kind] = TestClient(env.server.api)
            clients[kind].headers["Authorization"] = f"Bearer {token}"
        stacked = ({env.pic_a: 2}, [2, 0], [200, 200])
        try:
            env.server.vault.db.run_task(_cover, env.pic_a)
            assert {kind: _seen(client) for kind, client in clients.items()} == {
                "owner": stacked,
                "character": ({env.pic_a: 0}, [0, 1], [404, 404]),
                "project": ({env.pic_a: 0}, [0, 1], [404, 404]),
            }
            # Positive control: once the sibling is covered too, both links see
            # the stack as the owner does.
            env.server.vault.db.run_task(_cover, env.pic_b)
            assert {kind: _seen(client) for kind, client in clients.items()} == (
                dict.fromkeys(clients, stacked)
            )
        finally:
            env.server.vault.db.run_task(_uncover)

    def test_a_share_link_sees_no_stack_it_holds_one_member_of(self, env):
        """A stack with one member in scope reads as no stack to a share link.

        Its ``stack_id`` would tell the link that its picture is stacked with
        one it cannot see. Each read that emits the stack fields is checked;
        search and the sort branches are stubbed to echo their candidates.
        """
        self._stack_after_membership(env.server, [env.pic_a, env.pic_b])
        stack_id = env.server.vault.db.run_task(
            lambda session: session.get(Picture, env.pic_a).stack_id
        )
        r = env.owner_client.post(f"{API}/characters", json={"name": "Ref"})
        assert r.status_code == 200, r.text
        ref = r.json()["character"]["id"]
        pic_token = mint_read_token(
            env.owner_client,
            "pic A token",
            resource_type="picture",
            resource_id=env.pic_a,
        )

        def echo_search(session, *_args, candidate_ids=None, select_fields=None, **_kw):
            ids = candidate_ids or [env.pic_a, env.pic_b]
            pics = Picture.find(session, id=ids, select_fields=select_fields)
            return [(pic, 1.0) for pic in pics]

        def echo_rows(*_args, candidate_ids=None, **_kw):
            def _rows(session):
                query = select(Picture)
                if candidate_ids is not None:
                    query = query.where(Picture.id.in_(candidate_ids))
                return [
                    {
                        "id": p.id,
                        "stack_id": p.stack_id,
                        "stack_position": p.stack_position,
                    }
                    for p in session.exec(query)
                ]

            return env.server.vault.db.run_task(_rows)

        likeness = {"sort": "CHARACTER_LIKENESS", "reference_character_id": ref}
        reads = [
            ("/pictures", {}),
            ("/pictures", {"fields": "grid"}),
            ("/pictures", likeness),
            ("/pictures/stream", {"fields": "grid"}),
            ("/pictures/search", {"query": "x"}),
            (f"/pictures/{env.pic_a}/metadata", {}),
        ]
        set_path = f"/picture_sets/{env.set_a}"
        set_reads = [
            (set_path, {}),
            (set_path, {"sort": "SMART_SCORE"}),
            (set_path, likeness),
        ]
        hidden = (None, None)
        cases = [("owner", env.owner_client, reads + set_reads, (stack_id, 0))]
        for name, token, paths in (
            ("set token", env.token_a, reads + set_reads),
            ("picture token", pic_token, reads),
        ):
            client = TestClient(env.server.api)
            client.headers["Authorization"] = f"Bearer {token}"
            cases.append((name, client, paths, hidden))

        def pic_a_fields(client, path, params):
            r = client.get(f"{API}{path}", params=params)
            assert r.status_code == 200, f"{path} {params}: {r.text}"
            body = r.json()
            rows = body.get("pictures", [body]) if isinstance(body, dict) else body
            (row,) = [row for row in rows if row["id"] == env.pic_a]
            return row["stack_id"], row["stack_position"]

        with (
            patch.object(Picture, "semantic_search", echo_search),
            patch.object(
                listing_module, "find_pictures_by_character_likeness_sql", echo_rows
            ),
            patch.object(
                picture_sets_module, "find_pictures_by_smart_score", echo_rows
            ),
            patch.object(
                picture_sets_module, "find_pictures_by_character_likeness", echo_rows
            ),
        ):
            for name, client, paths, expected in cases:
                seen = {
                    f"{path} {params}": pic_a_fields(client, path, params)
                    for path, params in paths
                }
                seen["field route"] = tuple(
                    client.get(f"{API}/pictures/{env.pic_a}/{field}").json()[field]
                    for field in ("stack_id", "stack_position")
                )
                assert seen == dict.fromkeys(seen, expected), name

        # Nor can a link filter the grid on the stored fields: they are not
        # declared filters, so nobody can (#3038).
        filters = [
            ("stack_id", stack_id),
            ("stack_id", stack_id + 1),
            ("stack_position", 0),
            ("stack_position", 1),
        ]
        for name, client, _paths, _expected in cases:
            seen = [
                client.get(f"{API}/pictures", params=[f]).status_code for f in filters
            ]
            assert seen == [400] * 4, name

        # Nor do the stack routes show it: to a link the stack id answers as a
        # missing one does, and pic A's stack lookup answers as if unstacked.
        for name, client, _paths, expected in cases:
            missing = client.get(f"{API}/stacks/{stack_id + 1000}")
            assert missing.status_code == 404, f"{name}: {missing.text}"
            for path in (f"/stacks/{stack_id}", f"/stacks/{stack_id}/pictures"):
                r = client.get(f"{API}{path}")
                if expected[0]:
                    assert r.status_code == 200, f"{name} {path}: {r.text}"
                else:
                    assert (r.status_code, r.json()) == (404, missing.json()), (
                        f"{name} {path}: {r.text}"
                    )
            r = client.get(f"{API}/pictures/{env.pic_a}/stack")
            assert r.status_code == 200, f"{name}: {r.text}"
            shown = {key: value for key, value in r.json().items() if value is not None}
            if expected[0]:
                assert (shown["id"], shown["picture_ids"]) == (
                    stack_id,
                    [env.pic_a, env.pic_b],
                ), name
            else:
                assert shown == {"picture_ids": []}, name

    def test_a_share_link_numbers_a_stack_by_the_members_it_sees(self, env):
        """Positions count only the stack members in scope, in the same order."""

        def _add_third(session: Session) -> int:
            pic = Picture(file_path="/home/me/pictures/third.png")
            session.add(pic)
            session.commit()
            session.refresh(pic)
            session.add(PictureSetMember(set_id=env.set_a, picture_id=pic.id))
            session.commit()
            return pic.id

        def _remove_third(session: Session, picture_id: int):
            session.exec(
                delete(PictureSetMember).where(
                    PictureSetMember.picture_id == picture_id
                )
            )
            session.exec(delete(Picture).where(Picture.id == picture_id))
            session.commit()

        pic_c = env.server.vault.db.run_task(_add_third)
        try:
            self._stack_after_membership(env.server, [env.pic_b, env.pic_a, pic_c])
            stack_id = env.server.vault.db.run_task(
                lambda session: session.get(Picture, pic_c).stack_id
            )
            client = TestClient(env.server.api)
            client.headers["Authorization"] = f"Bearer {env.token_a}"
            for http, expected in (
                (env.owner_client, {env.pic_b: 0, env.pic_a: 1, pic_c: 2}),
                (client, {env.pic_a: 0, pic_c: 1}),
            ):
                for path in ("/pictures", f"/stacks/{stack_id}/pictures"):
                    r = http.get(f"{API}{path}")
                    assert r.status_code == 200, r.text
                    rows = r.json()
                    assert {row["stack_id"] for row in rows} == {stack_id}, path
                    positions = {row["id"]: row["stack_position"] for row in rows}
                    assert positions == expected, path

            # A scrapheaped member no longer counts, so one live one is no stack.
            env.server.vault.db.run_task(
                lambda session: (
                    session.exec(
                        update(Picture).where(Picture.id == pic_c).values(deleted=True)
                    ),
                    session.commit(),
                )
            )
            rows = client.get(f"{API}/pictures").json()
            assert [(row["id"], row["stack_id"]) for row in rows] == [(env.pic_a, None)]
        finally:
            env.server.vault.db.run_task(_remove_third, pic_c)

    def test_a_share_link_reads_a_stack_without_its_name_or_times(self, env):
        """Both stack reads give a share link no ``name``, ``created_at`` or
        ``updated_at``; the owner gets them as stored. The link sees every
        member here, yet one removed or scrapheaped earlier also moved
        ``updated_at``, the name may describe it, and the stack may have been
        made before any member the link sees."""
        self._stack_after_membership(env.server, [env.pic_a, env.pic_b])

        def _name_and_share(session: Session) -> int:
            stack_id = session.get(Picture, env.pic_a).stack_id
            session.exec(
                update(PictureStack)
                .where(PictureStack.id == stack_id)
                .values(
                    name="Owner's label",
                    created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
                    updated_at=datetime(2026, 3, 1, tzinfo=timezone.utc),
                )
            )
            session.add(PictureSetMember(set_id=env.set_a, picture_id=env.pic_b))
            session.commit()
            return stack_id

        stack_id = env.server.vault.db.run_task(_name_and_share)
        client = TestClient(env.server.api)
        client.headers["Authorization"] = f"Bearer {env.token_a}"
        for http, expected in (
            (env.owner_client, ("Owner's label", "2026-01-01", "2026-03-01")),
            (client, (None, None, None)),
        ):
            for path in (f"/stacks/{stack_id}", f"/pictures/{env.pic_a}/stack"):
                r = http.get(f"{API}{path}")
                assert r.status_code == 200, r.text
                body = r.json()
                assert body["picture_ids"] == [env.pic_a, env.pic_b], path
                assert (
                    body["name"],
                    body["created_at"] and body["created_at"][:10],
                    body["updated_at"] and body["updated_at"][:10],
                ) == expected, path

    def test_a_share_link_sorts_stacks_by_the_members_it_sees(self, env):
        """The recently-changed-stacks sort ranks a picture with the stacks only
        when the link sees its stack.

        Pic A, stacked with hidden pic B alone, ranks with loose set-A pic C
        under a set-A link; once set-A pic D joins the stack it ranks before
        pic C again, as it does for the owner throughout.
        """

        def _add_two(session: Session) -> list[int]:
            pics = [Picture(file_path=f"/home/me/pictures/{n}.png") for n in "cd"]
            session.add_all(pics)
            session.flush()
            for pic in pics:
                session.add(PictureSetMember(set_id=env.set_a, picture_id=pic.id))
            session.commit()
            return [pic.id for pic in pics]

        def _remove(session: Session, picture_ids: list[int]):
            session.exec(
                delete(PictureSetMember).where(
                    PictureSetMember.picture_id.in_(picture_ids)
                )
            )
            session.exec(delete(Picture).where(Picture.id.in_(picture_ids)))
            session.commit()

        pic_c, pic_d = env.server.vault.db.run_task(_add_two)
        client = TestClient(env.server.api)
        client.headers["Authorization"] = f"Bearer {env.token_a}"
        sort = {"sort": "STACK_UPDATED_AT", "descending": "true"}
        unassigned = {"character_id": "UNASSIGNED", "unassigned_by": "character"}

        def a_and_c_in_order(http):
            seen = []
            for path, params in (
                ("/pictures", sort),
                ("/pictures", {**sort, **unassigned}),
                (f"/picture_sets/{env.set_a}", sort),
            ):
                r = http.get(f"{API}{path}", params=params)
                assert r.status_code == 200, r.text
                body = r.json()
                rows = body["pictures"] if isinstance(body, dict) else body
                seen.append(
                    [row["id"] for row in rows if row["id"] in (env.pic_a, pic_c)]
                )
            return seen

        try:
            for stack, link_sees in (
                ([env.pic_a, env.pic_b], [pic_c, env.pic_a]),
                ([env.pic_a, env.pic_b, pic_d], [env.pic_a, pic_c]),
            ):
                self._stack_after_membership(env.server, stack)
                assert a_and_c_in_order(env.owner_client) == [[env.pic_a, pic_c]] * 3
                assert a_and_c_in_order(client) == [link_sees] * 3, stack
        finally:
            env.server.vault.db.run_task(_remove, [pic_c, pic_d])

    def test_a_share_link_sorts_stacks_by_when_they_were_made(self, env):
        """Under a share link the recently-changed-stacks sort orders by
        ``created_at``, which is fixed when the stack is made.

        Stack X (pic A) is older but changed last, so the owner sees it first;
        the link sees stack Y (pic B), the newer one, first.
        """

        def _add_two(session: Session) -> list[int]:
            pics = [Picture(file_path=f"{n}.png") for n in "cd"]
            session.add_all(pics)
            session.flush()
            for picture_id in (pics[0].id, pics[1].id, env.pic_b):
                session.add(PictureSetMember(set_id=env.set_a, picture_id=picture_id))
            session.commit()
            return [pic.id for pic in pics]

        def _stamp(session: Session, picture_id: int, created: int, updated: int):
            session.exec(
                update(PictureStack)
                .where(PictureStack.id == session.get(Picture, picture_id).stack_id)
                .values(
                    created_at=datetime(2026, created, 1, tzinfo=timezone.utc),
                    updated_at=datetime(2026, updated, 1, tzinfo=timezone.utc),
                )
            )
            session.commit()

        def _remove(session: Session, picture_ids: list[int]):
            session.exec(
                delete(PictureSetMember).where(
                    PictureSetMember.picture_id.in_(picture_ids)
                )
            )
            session.exec(delete(Picture).where(Picture.id.in_(picture_ids)))
            session.commit()

        pic_c, pic_d = env.server.vault.db.run_task(_add_two)
        client = TestClient(env.server.api)
        client.headers["Authorization"] = f"Bearer {env.token_a}"
        sort = {"sort": "STACK_UPDATED_AT", "descending": "true"}
        unassigned = {"character_id": "UNASSIGNED", "unassigned_by": "character"}

        def a_and_b_in_order(http):
            seen = []
            for path, params in (
                ("/pictures", sort),
                ("/pictures", {**sort, **unassigned}),
                (f"/picture_sets/{env.set_a}", sort),
            ):
                r = http.get(f"{API}{path}", params=params)
                assert r.status_code == 200, r.text
                body = r.json()
                rows = body["pictures"] if isinstance(body, dict) else body
                seen.append(
                    [row["id"] for row in rows if row["id"] in (env.pic_a, env.pic_b)]
                )
            return seen

        try:
            self._stack_after_membership(env.server, [env.pic_a, pic_c])
            self._stack_after_membership(env.server, [env.pic_b, pic_d])
            env.server.vault.db.run_task(_stamp, env.pic_a, 1, 3)
            env.server.vault.db.run_task(_stamp, env.pic_b, 2, 2)
            assert a_and_b_in_order(env.owner_client) == [[env.pic_a, env.pic_b]] * 3
            assert a_and_b_in_order(client) == [[env.pic_b, env.pic_a]] * 3
        finally:
            env.server.vault.db.run_task(_remove, [pic_c, pic_d])

    def test_a_share_link_filters_stacks_by_the_members_it_sees(self, env):
        """``stack_state`` under a share link counts only the stack members in scope.

        Pic A is stacked with pic B, which a set-A or pic-A link cannot see, so
        to the link pic A is unstacked; so is a scrapheaped set-A member of the
        same stack. The likeness sort is stubbed to echo its candidates.
        """

        def _add_scrapheaped(session: Session) -> int:
            pic = Picture(file_path="/home/me/pictures/gone.png", deleted=True)
            session.add(pic)
            session.commit()
            session.refresh(pic)
            session.add(PictureSetMember(set_id=env.set_a, picture_id=pic.id))
            session.commit()
            return pic.id

        def _remove(session: Session, picture_id: int):
            session.exec(
                delete(PictureSetMember).where(
                    PictureSetMember.picture_id == picture_id
                )
            )
            session.exec(delete(Picture).where(Picture.id == picture_id))
            session.commit()

        r = env.owner_client.post(f"{API}/characters", json={"name": "Ref"})
        assert r.status_code == 200, r.text
        likeness = {
            "sort": "CHARACTER_LIKENESS",
            "reference_character_id": r.json()["character"]["id"],
        }
        unassigned = {"character_id": "UNASSIGNED", "unassigned_by": "character"}
        # Tagged so that a text search finds both by tag, whatever the
        # embeddings left by earlier tests.
        for pic in (env.pic_a, env.pic_b):
            r = env.owner_client.post(
                f"{API}/pictures/{pic}/tags", json={"tag": "picture"}
            )
            assert r.status_code == 200, r.text
        search = {"query": "picture", "threshold": 0}
        pic_token = mint_read_token(
            env.owner_client,
            "pic A token",
            resource_type="picture",
            resource_id=env.pic_a,
        )
        clients = {"owner": env.owner_client}
        for name, token in (("set token", env.token_a), ("picture token", pic_token)):
            clients[name] = TestClient(env.server.api)
            clients[name].headers["Authorization"] = f"Bearer {token}"

        def size(client, path, params):
            r = client.get(f"{API}{path}", params=params)
            assert r.status_code == 200, f"{path} {params}: {r.text}"
            body = r.json()
            if path == "/pictures/stats":
                return body["total"]
            return body["count"] if path == "/pictures/count" else len(body)

        def assert_filters(reads, expected):
            for name, client in clients.items():
                seen = {
                    f"{path} {params}": tuple(
                        size(client, path, {**params, "stack_state": state})
                        for state in ("stacked", "unstacked")
                    )
                    for path, params in reads
                }
                assert seen == dict.fromkeys(seen, expected[name]), name

        echo = lambda *_a, candidate_ids=None, **_kw: [  # noqa: E731
            {"id": i} for i in candidate_ids
        ]
        gone = env.server.vault.db.run_task(_add_scrapheaped)
        try:
            self._stack_after_membership(env.server, [env.pic_a, env.pic_b, gone])
            with patch.object(
                listing_module, "find_pictures_by_character_likeness_sql", echo
            ):
                assert_filters(
                    [
                        (path, params)
                        for path in ("/pictures", "/pictures/count")
                        # A client cannot pass the scope itself.
                        for params in ({}, unassigned, {"stack_scope": "1"})
                    ]
                    + [
                        ("/pictures", likeness),
                        ("/pictures/stats", {}),
                        ("/pictures/search", search),
                        ("/pictures/search", {**search, "sort": "DATE"}),
                    ],
                    {"owner": (2, 0), "set token": (0, 1), "picture token": (0, 1)},
                )
            assert_filters(
                [
                    (path, {"only_deleted": "true"})
                    for path in ("/pictures", "/pictures/count")
                ],
                {"owner": (1, 0), "set token": (0, 1), "picture token": (0, 0)},
            )
        finally:
            env.server.vault.db.run_task(_remove, gone)

    def test_a_share_link_sees_no_picture_as_an_undecided_duplicate(self, env):
        """``stack_state=unresolved`` reads the owner's duplicate queue, whose
        groups span the library, so under a share link it matches nothing.

        Pic A (set A) and pic B (set B) form an undecided group. A set-A or
        pic-A link listing pic A as unresolved would learn it has a
        near-duplicate outside its grant.
        """

        def _group(session: Session) -> int:
            group = DedupGroup(
                signature="sig-share-link",
                tier="exact",
                confidence=1.0,
                member_count=2,
                resolved=False,
            )
            session.add(group)
            session.flush()
            for position, picture_id in enumerate((env.pic_a, env.pic_b)):
                session.add(
                    DedupGroupMember(
                        group_id=group.id, picture_id=picture_id, position=position
                    )
                )
            session.commit()
            return group.id

        def _ungroup(session: Session, group_id: int):
            session.exec(
                delete(DedupGroupMember).where(DedupGroupMember.group_id == group_id)
            )
            session.exec(delete(DedupGroup).where(DedupGroup.id == group_id))
            session.commit()

        r = env.owner_client.post(f"{API}/characters", json={"name": "Ref"})
        assert r.status_code == 200, r.text
        likeness = {
            "sort": "CHARACTER_LIKENESS",
            "reference_character_id": r.json()["character"]["id"],
        }
        for pic in (env.pic_a, env.pic_b):
            r = env.owner_client.post(
                f"{API}/pictures/{pic}/tags", json={"tag": "picture"}
            )
            assert r.status_code == 200, r.text
        pic_token = mint_read_token(
            env.owner_client,
            "pic A token",
            resource_type="picture",
            resource_id=env.pic_a,
        )
        clients = {"owner": env.owner_client}
        for name, token in (("set token", env.token_a), ("picture token", pic_token)):
            clients[name] = TestClient(env.server.api)
            clients[name].headers["Authorization"] = f"Bearer {token}"
        echo = lambda *_a, candidate_ids=None, **_kw: [  # noqa: E731
            {"id": i} for i in candidate_ids
        ]
        reads = [
            ("/pictures", {}),
            ("/pictures", likeness),
            ("/pictures/count", {}),
            ("/pictures/stats", {}),
            ("/pictures/search", {"query": "picture", "threshold": 0}),
        ]

        def unresolved(client):
            sizes = {}
            for path, params in reads:
                r = client.get(
                    f"{API}{path}", params={**params, "stack_state": "unresolved"}
                )
                assert r.status_code == 200, f"{path} {params}: {r.text}"
                body = r.json()
                if path == "/pictures/stats":
                    size = body["total"]
                elif path == "/pictures/count":
                    size = body["count"]
                else:
                    size = len(body)
                sizes[f"{path} {params}"] = size
            return sizes

        group_id = env.server.vault.db.run_task(_group)
        try:
            with patch.object(
                listing_module, "find_pictures_by_character_likeness_sql", echo
            ):
                for name, client in clients.items():
                    expected = 2 if name == "owner" else 0
                    sizes = unresolved(client)
                    assert sizes == dict.fromkeys(sizes, expected), name
        finally:
            env.server.vault.db.run_task(_ungroup, group_id)

    def _seed_comfyui_vocab(self, server, pic_a, pic_b):
        """Write distinct ComfyUI model/LoRA JSON onto each picture.

        These columns are pipeline-populated JSON arrays with no owner-facing
        API, so the test seeds them directly via the DB task runner (mirrors the
        direct-write pattern in test_characters_api.py / test_many_to_many).
        """

        def _set(session):
            pic_a_row = session.get(Picture, pic_a)
            pic_b_row = session.get(Picture, pic_b)
            pic_a_row.comfyui_models = '["model-a-only"]'
            pic_a_row.comfyui_loras = '["lora-a-only"]'
            pic_b_row.comfyui_models = '["model-b-only"]'
            pic_b_row.comfyui_loras = '["lora-b-only"]'
            session.add(pic_a_row)
            session.add(pic_b_row)
            session.commit()

        server.vault.db.run_task(_set)

    @staticmethod
    def _seed_shelf_names(server):
        """Shelf rows naming the in-scope model and LoRA.

        So a negative on ``name`` is a refusal, not merely an empty shelf.
        """
        with server.hub.transaction() as conn:
            for file_kind, filename, name in (
                ("checkpoint", "model-a-only", "Shelf Name A"),
                ("unknown", "lora-a-only", "Shelf LoRA A"),
            ):
                conn.execute(
                    "INSERT INTO model (file_kind, filename, display_name, "
                    "provenance) SELECT ?, ?, ?, 'external' "
                    "WHERE NOT EXISTS (SELECT 1 FROM model WHERE filename = ?)",
                    (file_kind, filename, name, filename),
                )

    def _assert_names_are_owner_only(self, env, path, value, name):
        """The owner reads the shelf's name; no READ token does, scoped or not.

        A READ token with no resource restriction sees every picture's
        vocabulary, but is refused the shelf, so it must not read the shelf's
        names through the filter list either.
        """
        r = env.owner_client.get(f"{API}{path}")
        assert r.status_code == 200, r.text
        names = {option["value"]: option["name"] for option in r.json()}
        assert names[value] == name, names

        whole_library = mint_read_token(env.owner_client, "whole-library READ")
        r = TestClient(env.server.api).get(
            f"{API}{path}", headers={"Authorization": f"Bearer {whole_library}"}
        )
        assert r.status_code == 200, r.text
        names = {option["value"]: option["name"] for option in r.json()}
        # Positive control: the token does see the vocabulary itself.
        assert value in names, names
        assert all(n is None for n in names.values()), names

    def test_comfyui_models_cannot_leak_out_of_scope_vocab(self, env):
        """GET /pictures/comfyui_models must only return model names drawn from
        pictures inside the token's grant; owner/unscoped sees the union."""
        self._seed_comfyui_vocab(env.server, env.pic_a, env.pic_b)
        self._seed_shelf_names(env.server)

        # Negative: Set-A token must not see Set-B-only models.
        r = TestClient(env.server.api).get(
            f"{API}/pictures/comfyui_models",
            headers={"Authorization": f"Bearer {env.token_a}"},
        )
        assert r.status_code == 200, r.text
        scoped = {option["value"] for option in r.json()}
        # The shelf's names are a fact about the library, never the grant's.
        assert all(option["name"] is None for option in r.json()), r.json()
        assert "model-b-only" not in scoped, (
            f"Set-A token leaked out-of-scope model vocab: {scoped}"
        )
        assert scoped <= {"model-a-only"}, (
            f"Set-A token returned unexpected models: {scoped}"
        )

        # Positive: owner/unscoped sees the union (no over-block).
        r = env.owner_client.get(f"{API}/pictures/comfyui_models")
        assert r.status_code == 200, r.text
        owner_models = {option["value"] for option in r.json()}
        assert {"model-a-only", "model-b-only"} <= owner_models, (
            f"Owner did not see full model vocab: {owner_models}"
        )
        self._assert_names_are_owner_only(
            env, "/pictures/comfyui_models", "model-a-only", "Shelf Name A"
        )

    def test_comfyui_loras_cannot_leak_out_of_scope_vocab(self, env):
        """GET /pictures/comfyui_loras must only return LoRA names drawn from
        pictures inside the token's grant; owner/unscoped sees the union."""
        self._seed_comfyui_vocab(env.server, env.pic_a, env.pic_b)
        self._seed_shelf_names(env.server)

        # Negative: Set-A token must not see Set-B-only LoRAs.
        r = TestClient(env.server.api).get(
            f"{API}/pictures/comfyui_loras",
            headers={"Authorization": f"Bearer {env.token_a}"},
        )
        assert r.status_code == 200, r.text
        scoped = {option["value"] for option in r.json()}
        # The shelf's names are a fact about the library, never the grant's.
        assert all(option["name"] is None for option in r.json()), r.json()
        assert "lora-b-only" not in scoped, (
            f"Set-A token leaked out-of-scope LoRA vocab: {scoped}"
        )
        assert scoped <= {"lora-a-only"}, (
            f"Set-A token returned unexpected LoRAs: {scoped}"
        )

        # Positive: owner/unscoped sees the union (no over-block).
        r = env.owner_client.get(f"{API}/pictures/comfyui_loras")
        assert r.status_code == 200, r.text
        owner_loras = {option["value"] for option in r.json()}
        assert {"lora-a-only", "lora-b-only"} <= owner_loras, (
            f"Owner did not see full LoRA vocab: {owner_loras}"
        )
        self._assert_names_are_owner_only(
            env, "/pictures/comfyui_loras", "lora-a-only", "Shelf LoRA A"
        )

    def test_list_all_tags_cannot_leak_out_of_scope_vocab(self, env):
        """GET /tags must only return tag values (and counts) drawn from
        pictures inside the token's grant; owner/unscoped sees the union.

        ``env`` truncates the tag table before every test, so the exact count
        asserted below is this test's own tag and nothing another test left
        behind.
        """
        # Seed distinct tags per picture via the owner API.
        r = env.owner_client.post(
            f"{API}/pictures/{env.pic_a}/tags", json={"tag": "tag-a-only"}
        )
        assert r.status_code == 200, r.text
        r = env.owner_client.post(
            f"{API}/pictures/{env.pic_b}/tags", json={"tag": "tag-b-only"}
        )
        assert r.status_code == 200, r.text

        # Negative: Set-A token must not see the Set-B-only tag, and the
        # counts it does see must reflect only the in-scope picture.
        r = TestClient(env.server.api).get(
            f"{API}/tags",
            headers={"Authorization": f"Bearer {env.token_a}"},
        )
        assert r.status_code == 200, r.text
        scoped = {row["tag"]: row["count"] for row in r.json()}
        assert "tag-b-only" not in scoped, (
            f"Set-A token leaked out-of-scope tag vocab: {scoped}"
        )
        assert scoped.get("tag-a-only") == 1, (
            f"Set-A token tag count wrong (must reflect only Set A): {scoped}"
        )

        # Positive: owner/unscoped sees the union (no over-block).
        r = env.owner_client.get(f"{API}/tags")
        assert r.status_code == 200, r.text
        owner_tags = {row["tag"] for row in r.json()}
        assert {"tag-a-only", "tag-b-only"} <= owner_tags, (
            f"Owner did not see full tag vocab: {owner_tags}"
        )

    def test_filter_menus_of_a_scope_past_the_sqlite_variable_limit(self, env):
        """A set link holding more pictures than SQLite binds in one statement
        lists its own checkpoints, LoRAs and tags, and still not set B's."""
        self._seed_comfyui_vocab(env.server, env.pic_a, env.pic_b)
        for pic_id, tag in ((env.pic_a, "tag-a-only"), (env.pic_b, "tag-b-only")):
            r = env.owner_client.post(
                f"{API}/pictures/{pic_id}/tags", json={"tag": tag}
            )
            assert r.status_code == 200, r.text

        def _fill_set_a(session: Session):
            pics = [
                Picture(file_path=f"/home/me/pictures/many-{n}.png")
                for n in range(1000)
            ]
            session.add_all(pics)
            session.flush()
            session.add_all(
                PictureSetMember(set_id=env.set_a, picture_id=pic.id) for pic in pics
            )
            session.commit()

        def _remove_filler(session: Session):
            filler = select(Picture.id).where(
                Picture.file_path.like("/home/me/pictures/many-%")
            )
            session.exec(
                delete(PictureSetMember).where(PictureSetMember.picture_id.in_(filler))
            )
            session.exec(delete(Picture).where(Picture.id.in_(filler)))
            session.commit()

        link = TestClient(env.server.api, raise_server_exceptions=False)
        link.headers["Authorization"] = f"Bearer {env.token_a}"
        paths = ("/pictures/comfyui_models", "/pictures/comfyui_loras", "/tags")
        env.server.vault.db.run_task(_fill_set_a)
        try:
            with sqlite_variable_limit(env.server):
                answers = {
                    name: [client.get(f"{API}{path}") for path in paths]
                    for name, client in (("link", link), ("owner", env.owner_client))
                }
        finally:
            env.server.vault.db.run_task(_remove_filler)

        statuses = {name: [r.status_code for r in rs] for name, rs in answers.items()}
        assert statuses == {"link": [200, 200, 200], "owner": [200, 200, 200]}, {
            name: [r.text for r in rs] for name, rs in answers.items()
        }
        menus = {
            name: (
                sorted(option["value"] for option in models.json()),
                sorted(option["value"] for option in loras.json()),
                {row["tag"]: row["count"] for row in tags.json()},
            )
            for name, (models, loras, tags) in answers.items()
        }
        assert menus == {
            "link": (["model-a-only"], ["lora-a-only"], {"tag-a-only": 1}),
            "owner": (
                ["model-a-only", "model-b-only"],
                ["lora-a-only", "lora-b-only"],
                {"tag-a-only": 1, "tag-b-only": 1},
            ),
        }

    def test_scoped_token_cannot_read_other_picture_comfyui_workflow(self, env):
        """GET /comfyui/pictures/{id}/workflow must enforce scope (R1).

        Negative: a Set-A token is rejected on a Set-B picture by
        enforce_picture_scope before any DB read or metadata extraction.
        Positive: the in-scope picture is still served. The workflow extractor
        is stubbed so the in-scope call returns a deterministic 200 (the plain
        test PNG carries no embedded workflow), proving the scope gate let the
        request through rather than over-blocking.
        """
        import pixlstash.routes.comfyui as comfyui_module

        client = TestClient(env.server.api)
        hdr = {"Authorization": f"Bearer {env.token_a}"}

        def _fake_extract(_metadata):
            return {"workflow": {"nodes": []}, "models": [], "loras": []}

        # Negative: Set-A token must not reach Set-B picture's workflow.
        # Stubbed extractor would happily return data, so a pass here
        # proves the scope gate (not a missing-workflow 404) blocked it.
        with patch.object(comfyui_module, "extract_comfy_workflow_info", _fake_extract):
            r = client.get(f"{API}/comfyui/pictures/{env.pic_b}/workflow", headers=hdr)
            assert r.status_code in {403, 404}, (
                f"Set-A token read pic_b ComfyUI workflow, "
                f"got {r.status_code}: {r.text}"
            )

            # Positive: the in-scope picture is still served (no
            # over-block) and returns the extracted workflow.
            r = client.get(f"{API}/comfyui/pictures/{env.pic_a}/workflow", headers=hdr)
            assert r.status_code == 200, (
                f"Set-A token wrongly scope-blocked from its own "
                f"picture's workflow: {r.status_code} {r.text}"
            )


# ---------------------------------------------------------------------------
# 3a. A share link dies with the object it names
# ---------------------------------------------------------------------------


def _create_via_api(owner_client, resource_type: str, name: str) -> int:
    """Create a project, set or person through the API and return its id."""
    path = {
        "project": "/projects",
        "picture_set": "/picture_sets",
        "character": "/characters",
    }[resource_type]
    r = owner_client.post(f"{API}{path}", json={"name": name})
    assert r.status_code in {200, 201}, r.text
    body = r.json()
    if resource_type == "project":
        return body["id"]
    return body["picture_set" if resource_type == "picture_set" else "character"]["id"]


# Owner-side delete and a read a token scoped to the object is entitled to.
_DELETE_PATH = {
    "project": "/projects/{id}",
    "picture_set": "/picture_sets/{id}",
    "character": "/characters/{id}",
}
_SCOPED_READ_PATH = {
    "project": "/projects/{id}/summary",
    "picture_set": "/picture_sets/{id}",
    "character": "/characters/{id}",
    "picture": "/pictures/{id}/metadata",
}


def _seed_picture(server, *, deleted: bool) -> int:
    """Insert a bare picture row (no file), optionally already scrapheaped."""

    def _seed(session: Session):
        now = datetime.now(timezone.utc)
        pic = Picture(
            file_path="share-link-reuse/seeded.png",
            deleted=deleted,
            deleted_at=now if deleted else None,
            imported_at=now,
        )
        session.add(pic)
        session.commit()
        session.refresh(pic)
        return pic.id

    return server.vault.db.run_task(_seed)


_MODEL_BY_TYPE = {
    "project": Project,
    "picture_set": PictureSet,
    "character": Character,
    "picture": Picture,
}


def _drop_row_behind_the_api(server, resource_type: str, rid: int) -> None:
    """Delete a row the way a delete did before it revoked its links."""

    def _drop(session: Session):
        session.exec(
            delete(_MODEL_BY_TYPE[resource_type]).where(
                _MODEL_BY_TYPE[resource_type].id == rid
            )
        )
        session.commit()

    server.vault.db.run_task(_drop)


def _drop_picture_row(server, picture_id: int) -> None:
    def _drop(session: Session):
        pic = session.get(Picture, picture_id)
        if pic is not None:
            session.delete(pic)
            session.commit()

    server.vault.db.run_task(_drop)


class TestShareLinkDiesWithItsObject:
    """Deleting a shared object revokes its links; a reused id is not reachable.

    SQLite gives a deleted row's id to the next row created, so a share link
    left behind by a delete would open whatever object takes the id next.
    Every negative here first proves the id really was reused, or it would pass
    against an id nobody holds; and the set-A link, for a live object, is the
    positive control that must keep working through every delete.
    """

    @pytest.fixture(autouse=True)
    def env(self, _two_set_env):
        e = _two_set_env
        _reset_two_set_library(e)
        _reset_owner_credentials(e.server, e.owner_client)
        token_a = mint_read_token(
            e.owner_client,
            "set A token",
            resource_type="picture_set",
            resource_id=e.set_a,
        )
        assert _prove_token_reads(e.server, token_a) == {e.pic_a}
        return SimpleNamespace(**vars(e), token_a=token_a)

    def _scoped_get(self, env, token: str, resource_type: str, rid: int):
        return TestClient(env.server.api).get(
            f"{API}{_SCOPED_READ_PATH[resource_type].format(id=rid)}",
            headers={"Authorization": f"Bearer {token}"},
        )

    def _assert_link_dead_and_control_alive(self, env, token, resource_type, rid):
        r = self._scoped_get(env, token, resource_type, rid)
        assert r.status_code in {401, 403}, (
            f"a share link for a deleted {resource_type} opened the new "
            f"{resource_type} that reused id {rid}: {r.status_code} {r.text}"
        )
        r = self._scoped_get(env, env.token_a, "picture_set", env.set_a)
        assert r.status_code == 200, (
            f"deleting another object revoked the live set-A link: {r.text}"
        )

    @pytest.mark.parametrize("resource_type", ["project", "picture_set", "character"])
    def test_link_for_a_deleted_object_cannot_open_the_reused_id(
        self, env, resource_type
    ):
        owner = env.owner_client
        old_id = _create_via_api(owner, resource_type, "shared then deleted")
        token = mint_read_token(
            owner, "doomed link", resource_type=resource_type, resource_id=old_id
        )
        # Positive control on the link itself, before the delete.
        r = self._scoped_get(env, token, resource_type, old_id)
        assert r.status_code == 200, r.text

        new_id = None
        try:
            let_next_insert_reuse_id(env.server, _MODEL_BY_TYPE[resource_type], old_id)
            r = owner.delete(f"{API}{_DELETE_PATH[resource_type].format(id=old_id)}")
            assert r.status_code == 200, r.text
            new_id = _create_via_api(owner, resource_type, "private newcomer")
            assert new_id == old_id, (
                f"precondition: SQLite did not reuse {resource_type} id {old_id} "
                f"(got {new_id}), so this test would prove nothing"
            )
            self._assert_link_dead_and_control_alive(env, token, resource_type, new_id)
        finally:
            if new_id is not None:
                owner.delete(f"{API}{_DELETE_PATH[resource_type].format(id=new_id)}")

    def test_link_for_a_purged_picture_cannot_open_the_reused_id(self, env):
        owner = env.owner_client
        old_id = _seed_picture(env.server, deleted=True)
        new_id = None
        try:
            token = mint_read_token(
                owner, "doomed link", resource_type="picture", resource_id=old_id
            )
            r = owner.post(
                f"{API}/pictures/scrapheap/delete-preview", json={"ids": [old_id]}
            )
            assert r.status_code == 200, r.text
            r = owner.request(
                "DELETE",
                f"{API}/pictures/scrapheap",
                json={
                    "picture_ids": [old_id],
                    "confirm_token": r.json()["confirm_token"],
                },
            )
            assert r.status_code == 200 and r.json()["deleted_count"] == 1, r.text
            let_next_insert_reuse_id(env.server, Picture, old_id)
            new_id = _seed_picture(env.server, deleted=False)
            assert new_id == old_id, (
                f"precondition: SQLite did not reuse picture id {old_id} "
                f"(got {new_id}), so this test would prove nothing"
            )
            self._assert_link_dead_and_control_alive(env, token, "picture", new_id)
        finally:
            _drop_picture_row(env.server, old_id)

    def _create(self, env, resource_type: str, name: str) -> int:
        if resource_type == "picture":
            return _seed_picture(env.server, deleted=False)
        return _create_via_api(env.owner_client, resource_type, name)

    def test_deleting_a_person_ends_the_links_to_their_reference_set(self, env):
        owner = env.owner_client
        person = _create_via_api(owner, "character", "shared reference set")
        ref_set = env.server.vault.db.run_task(
            lambda s: s.get(Character, person).reference_picture_set_id
        )
        set_link = mint_read_token(
            owner, "ref set link", resource_type="picture_set", resource_id=ref_set
        )
        assert (
            self._scoped_get(env, set_link, "picture_set", ref_set).status_code == 200
        )
        deleted = owner.delete(f"{API}/characters/{person}")
        assert deleted.status_code == 200, deleted.text
        r = self._scoped_get(env, set_link, "picture_set", ref_set)
        assert r.status_code == 401, (
            f"the person's reference set kept its share link: {r.status_code}"
        )
        r = self._scoped_get(env, env.token_a, "picture_set", env.set_a)
        assert r.status_code == 200, r.text

    def test_a_person_delete_that_fails_half_way_still_ends_the_persons_links(
        self, env, monkeypatch
    ):
        """The person is committed before the reference set is touched; a
        failure there must not leave the gone person's link live."""
        import pixlstash.routes.characters as characters_module

        owner = env.owner_client
        person = _create_via_api(owner, "character", "half deleted")
        link = mint_read_token(
            owner, "person link", resource_type="character", resource_id=person
        )
        real_lift = characters_module.lift_children

        def fail_on_the_reference_set(session, **kwargs):
            if "set_id" in kwargs:
                raise RuntimeError("test: the reference set step fails")
            return real_lift(session, **kwargs)

        monkeypatch.setattr(
            characters_module, "lift_children", fail_on_the_reference_set
        )
        with pytest.raises(RuntimeError, match="reference set step fails"):
            owner.delete(f"{API}/characters/{person}")
        assert env.server.vault.db.run_task(lambda s: s.get(Character, person)) is None
        assert self._scoped_get(env, link, "character", person).status_code == 401

    def test_a_revoke_that_fails_does_not_fail_the_delete(self, env, monkeypatch):
        owner = env.owner_client
        project = _create_via_api(owner, "project", "revoke fails")

        def broken_revoke(*args, **kwargs):
            raise RuntimeError("test: the hub write fails")

        monkeypatch.setattr(env.server.auth, "revoke_resource_tokens", broken_revoke)
        r = owner.delete(f"{API}/projects/{project}")
        assert r.status_code == 200, r.text
        assert env.server.vault.db.run_task(lambda s: s.get(Project, project)) is None

    def test_the_start_up_missing_file_cleanup_ends_the_links_it_orphans(self, env):
        owner = env.owner_client
        pic_id = _seed_picture(env.server, deleted=False)  # no file on disk
        link = mint_read_token(
            owner, "orphan link", resource_type="picture", resource_id=pic_id
        )
        assert self._scoped_get(env, link, "picture", pic_id).status_code == 200
        env.server._cleanup_missing_pictures()
        assert env.server.vault.db.run_task(lambda s: s.get(Picture, pic_id)) is None
        assert self._scoped_get(env, link, "picture", pic_id).status_code == 401
        r = self._scoped_get(env, env.token_a, "picture_set", env.set_a)
        assert r.status_code == 200, r.text

    @pytest.mark.parametrize(
        "resource_type", ["project", "picture_set", "character", "picture"]
    )
    def test_a_link_cannot_be_minted_for_an_object_that_does_not_exist(
        self, env, resource_type
    ):
        """A tab still showing something deleted must not mint a link that
        opens whatever takes the id next."""
        r = env.owner_client.post(
            f"{API}/users/me/token",
            json={
                "description": "for nothing",
                "scope": "READ",
                "resource_type": resource_type,
                "resource_id": 987654,
            },
        )
        assert r.status_code == 404, r.text

    def _sweep(self, env) -> None:
        """What every library open runs (start-up and switch alike)."""
        env.server.reconcile_library_settings(env.server.vault)

    @pytest.mark.parametrize(
        "resource_type", ["project", "picture_set", "character", "picture"]
    )
    def test_the_open_sweep_revokes_a_link_whose_object_is_gone(
        self, env, resource_type
    ):
        rid = self._create(env, resource_type, "deleted before the fix")
        token = mint_read_token(
            env.owner_client,
            "old link",
            resource_type=resource_type,
            resource_id=rid,
        )
        assert self._scoped_get(env, token, resource_type, rid).status_code == 200
        _drop_row_behind_the_api(env.server, resource_type, rid)
        self._sweep(env)
        r = self._scoped_get(env, token, resource_type, rid)
        assert r.status_code in {401, 403}, (
            f"the sweep left a live link to a deleted {resource_type}: {r.text}"
        )
        r = self._scoped_get(env, env.token_a, "picture_set", env.set_a)
        assert r.status_code == 200, f"the sweep revoked a live link: {r.text}"

    @pytest.mark.parametrize("resource_type", ["project", "picture"])
    def test_the_open_sweep_revokes_a_link_whose_id_a_newer_object_holds(
        self, env, resource_type
    ):
        """Only projects and pictures record when their row was created, so
        only they can tell a reused id from the original."""
        old_id = self._create(env, resource_type, "deleted before the fix")
        old_token = mint_read_token(
            env.owner_client,
            "old link",
            resource_type=resource_type,
            resource_id=old_id,
        )
        _drop_row_behind_the_api(env.server, resource_type, old_id)
        let_next_insert_reuse_id(env.server, _MODEL_BY_TYPE[resource_type], old_id)
        new_id = self._create(env, resource_type, "private newcomer")
        try:
            assert new_id == old_id, (
                f"precondition: SQLite did not reuse {resource_type} id {old_id} "
                f"(got {new_id}), so this test would prove nothing"
            )
            assert (
                self._scoped_get(env, old_token, resource_type, new_id).status_code
                == 200
            ), "precondition: the old link does open the newcomer before the sweep"
            new_token = mint_read_token(
                env.owner_client,
                "link to the newcomer",
                resource_type=resource_type,
                resource_id=new_id,
            )
            self._sweep(env)
            r = self._scoped_get(env, old_token, resource_type, new_id)
            assert r.status_code in {401, 403}, (
                f"the sweep left an old link opening the newer {resource_type} "
                f"that reused its id: {r.text}"
            )
            r = self._scoped_get(env, new_token, resource_type, new_id)
            assert r.status_code == 200, (
                f"the sweep revoked a link minted for the {resource_type} it "
                f"opens: {r.text}"
            )
        finally:
            _drop_row_behind_the_api(env.server, resource_type, new_id)


# ---------------------------------------------------------------------------
# 3b. The ComfyUI stack filter must not widen a scoped token's grant
# ---------------------------------------------------------------------------


class TestComfyuiFilterCannotEscapeTokenScope:
    """Token-level regression for the ComfyUI stack-member scope escape.

    ``Picture.find`` expands a stack-collapsed grid so a stack leader shows when
    *any* member of its stack was made with the filtered model or LoRA.  That
    expansion is a raw ``text()`` fragment, and ``text()`` is opaque to
    SQLAlchemy, so nothing parenthesises its ``OR`` for us.  ``AND`` binds
    tighter than ``OR``, so an unwrapped fragment renders as ``<all other
    predicates> AND self_match OR member_match`` and the member branch escapes
    every ANDed predicate -- including the ``id IN (...)`` narrowing that a
    share token's scope is expressed as.

    ``/api/v1/pictures`` and its siblings are declared ``SCOPED_LIST`` with
    ``scope_aware=True`` (``pixlstash/authz/registry.py``), which means the
    AuthzGate deliberately does *not* object-check the rows that come back: the
    handler's narrowing is the only enforcement there is.  So this is a property
    of the route, not of the query builder, and it needs a test that actually
    mints a token.  ``tests/test_comfyui_stack_filter.py`` calls
    ``Picture.find`` directly and would still pass if the route stopped
    narrowing altogether.

    The fixture is a stack that **straddles** the token's scope boundary, which
    is the only shape that reproduces the leak.  Picture-set membership is
    stack-atomic on add, so a *picture*-scoped share token is the reliable way
    to straddle; the set-scoped case only straddles when the pictures are
    stacked after set membership is granted, which the last test does.
    """

    FILTER_PARAMS = STACK_FILTER_PARAMS

    @pytest.fixture(autouse=True)
    def env(self, _comfyui_stack_env):
        """Re-mint the single-picture share token and re-pin the stack layout.

        Nothing in this class writes, so the reset is about the credential and
        about proving the fixture still *is* the straddling shape these
        assertions depend on: the six pictures at their exact file paths, and
        the two stacks holding exactly the members they were seeded with. The
        layout is asserted by identity - a picture quietly moved between stacks
        would turn "the filter did not widen scope" into a tautology.
        """
        e = _comfyui_stack_env
        _reset_owner_credentials(e.server, e.owner_client)
        token = mint_read_token(
            e.owner_client,
            "single picture share",
            resource_type="picture",
            resource_id=e.ids["cover"],
        )

        layout = _stack_layout(e.server)
        assert set(layout) == set(_STACK_PATHS.values()), (
            "the shared ComfyUI stack library no longer holds exactly its "
            f"fixture pictures: {sorted(layout)}"
        )
        shared_stack = {layout[_STACK_PATHS[n]][0] for n in _SHARED_STACK}
        other_stack = {layout[_STACK_PATHS[n]][0] for n in _OTHER_STACK}
        assert len(shared_stack) == 1 and None not in shared_stack, (
            f"the straddled stack has come apart: {shared_stack}"
        )
        assert len(other_stack) == 1 and None not in other_stack, (
            f"the second stack has come apart: {other_stack}"
        )
        assert shared_stack != other_stack, "the two stacks have merged"
        assert layout[_STACK_PATHS["lone"]][0] is None, (
            "the loose picture has been stacked"
        )
        assert _prove_token_reads(
            e.server, token, "/pictures", fields="grid", limit=500
        ) == {e.ids["cover"]}, (
            "the fresh single-picture token does not see exactly its own picture"
        )

        return SimpleNamespace(
            server=e.server, owner_client=e.owner_client, ids=e.ids, token=token
        )

    def _filter_value(self, filter_param: str) -> str:
        return STACK_MODEL if filter_param == "comfyui_model" else STACK_LORA

    @staticmethod
    def _ids_from(response) -> set[int]:
        """Pull the id set out of a list response or a stream envelope."""
        assert response.status_code == 200, response.text
        body = response.json()
        if isinstance(body, dict):
            body = body["pictures"]
        return {row["id"] for row in body}

    def _scoped_get(self, server, token: str, path: str, params: dict):
        return TestClient(server.api).get(
            f"{API}{path}",
            headers={"Authorization": f"Bearer {token}"},
            params=params,
        )

    def test_picture_token_cannot_widen_the_grid_via_comfyui_filter(self, env):
        """``GET /pictures?fields=grid&comfyui_model=...`` stays inside scope.

        ``fields=grid`` implies ``stack_leaders_only``, so this is the default
        share-gallery view: the exact request a share-link visitor's browser
        makes when they touch the ComfyUI filter chips.  Under the bug the
        response carried grid rows -- ``file_path`` included -- for every member
        of every stack that contained a match, library-wide.
        """
        for filter_param in self.FILTER_PARAMS:
            r = self._scoped_get(
                env.server,
                env.token,
                "/pictures",
                {
                    "fields": "grid",
                    "limit": 500,
                    filter_param: self._filter_value(filter_param),
                },
            )
            returned = self._ids_from(r)
            out_of_scope = returned - {env.ids["cover"]}
            assert not out_of_scope, (
                f"Single-picture token leaked ids {sorted(out_of_scope)} "
                f"via /pictures?fields=grid&{filter_param}=..."
            )
            # Positive: the granted picture is still served. The whole
            # point of the narrowing is to return this row and no other.
            assert returned == {env.ids["cover"]}, (
                f"In-scope picture {env.ids['cover']} was dropped from "
                f"/pictures?fields=grid&{filter_param}=...: {returned}"
            )
            # The grid projection carries file_path, so the leak handed
            # out file names of pictures that were never shared.
            paths = {row.get("file_path") for row in r.json()}
            assert paths == {os.path.basename(_STACK_PATHS["cover"])}, (
                f"Grid rows exposed out-of-scope file paths: {paths}"
            )

    def test_picture_token_cannot_widen_the_stream_via_comfyui_filter(self, env):
        """``/pictures/stream`` is a separate handler and leaked identically.

        Both the ``fields=grid`` form and the explicit ``stack_leaders_only``
        form are exercised, because the stream endpoint reaches the collapsed
        query by two different routes.
        """
        for filter_param in self.FILTER_PARAMS:
            value = self._filter_value(filter_param)
            for extra in (
                {"fields": "grid"},
                {"stack_leaders_only": "true"},
            ):
                r = self._scoped_get(
                    env.server,
                    env.token,
                    "/pictures/stream",
                    {"batch_limit": 500, filter_param: value, **extra},
                )
                returned = self._ids_from(r)
                out_of_scope = returned - {env.ids["cover"]}
                assert not out_of_scope, (
                    f"Single-picture token leaked ids "
                    f"{sorted(out_of_scope)} via /pictures/stream "
                    f"({extra}, {filter_param})"
                )
                assert returned == {env.ids["cover"]}, (
                    f"In-scope picture {env.ids['cover']} was dropped from "
                    f"/pictures/stream ({extra}, {filter_param}): "
                    f"{returned}"
                )

    def test_picture_token_cannot_widen_the_count_via_comfyui_filter(self, env):
        """``/pictures/count`` leaked the size of the library, not just rows.

        The count runs ``SELECT COUNT(*)`` over the same WHERE clause, so the
        escaped ``OR`` inflated it to every member of every matching stack --
        5 instead of 1 in this fixture.  Nothing in the suite asserted on that
        number before.
        """
        for filter_param in self.FILTER_PARAMS:
            r = self._scoped_get(
                env.server,
                env.token,
                "/pictures/count",
                {
                    "stack_leaders_only": "true",
                    filter_param: self._filter_value(filter_param),
                },
            )
            assert r.status_code == 200, r.text
            count = r.json()["count"]
            # Exactly one: the granted picture matches the filter, so
            # this pins both directions at once -- an inflated count is
            # the leak, a zero count is over-blocking.
            assert count == 1, (
                f"Single-picture token saw count={count} for "
                f"{filter_param}; expected 1 (only picture "
                f"{env.ids['cover']} is in scope)"
            )

    def test_owner_still_gets_the_legitimate_stack_expansion(self, env):
        """The over-blocking direction: the feature the fragment exists for.

        For an unscoped owner the collapsed grid must return one tile per
        matching stack: ``cover`` (the leader itself matches), ``quiet_cover``
        (only a non-leader member matches -- the member branch) and ``lone``.
        Tightening the parentheses must not cost the member branch its reach.
        """
        for filter_param in self.FILTER_PARAMS:
            value = self._filter_value(filter_param)
            r = env.owner_client.get(
                f"{API}/pictures",
                params={"fields": "grid", "limit": 500, filter_param: value},
            )
            returned = self._ids_from(r)
            expected = {env.ids["cover"], env.ids["quiet_cover"], env.ids["lone"]}
            assert returned == expected, (
                f"Owner's collapsed grid for {filter_param} returned "
                f"{sorted(returned)}, expected {sorted(expected)} "
                "(one leader per matching stack, plus the loose match)"
            )
            r = env.owner_client.get(
                f"{API}/pictures/count",
                params={"stack_leaders_only": "true", filter_param: value},
            )
            assert r.status_code == 200, r.text
            assert r.json()["count"] == len(expected), (
                f"Owner count for {filter_param} disagrees with the "
                f"row set: {r.json()['count']} vs {len(expected)}"
            )

    def test_a_stack_mate_outside_the_token_does_not_match_for_it(self, env):
        """A leader matches on its stack-mates only where the token covers them.

        The token covers ``quiet_cover``, which was not made with the filtered
        model or LoRA; its stack-mate ``quiet_member``, outside the token, was.
        Matching the cover on that member tells the link what a picture it
        cannot see was made with. A filter the cover itself matches still finds
        it, so the empty answer is the scope at work, not a refusal.
        """
        quiet_cover = env.ids["quiet_cover"]
        token = mint_read_token(
            env.owner_client,
            "quiet cover share",
            resource_type="picture",
            resource_id=quiet_cover,
        )
        views = (
            ("/pictures", {"fields": "grid", "limit": 500}),
            ("/pictures", {"fields": "grid", "character_id": "UNASSIGNED"}),
            ("/pictures/stream", {"batch_limit": 500, "fields": "grid"}),
            ("/pictures/stream", {"batch_limit": 500, "stack_leaders_only": "true"}),
        )
        for filter_param in self.FILTER_PARAMS:
            for value, expected in (
                (self._filter_value(filter_param), set()),
                (filter_param.replace("comfyui_", "unrelated-"), {quiet_cover}),
            ):
                for path, params in views:
                    returned = self._ids_from(
                        self._scoped_get(
                            env.server, token, path, {**params, filter_param: value}
                        )
                    )
                    assert returned == expected, (
                        f"{path} {params} {filter_param}={value}: "
                        f"{sorted(returned)}, expected {sorted(expected)}"
                    )
                r = self._scoped_get(
                    env.server,
                    token,
                    "/pictures/count",
                    {"stack_leaders_only": "true", filter_param: value},
                )
                assert r.status_code == 200, r.text
                assert r.json()["count"] == len(expected), (filter_param, value)

    def test_the_owner_matches_on_stack_mates_inside_the_view_only(self, env):
        """The stack expansion follows the owner's own narrowing too.

        With both pictures of the quiet stack in an id filter the cover matches
        on its member; with the cover alone, the member is outside the view and
        does not count. The No character grid expands as the main grid does.
        """
        quiet_cover = env.ids["quiet_cover"]
        quiet_member = env.ids["quiet_member"]
        for filter_param in self.FILTER_PARAMS:
            value = self._filter_value(filter_param)
            for ids, expected in (
                ([quiet_cover, quiet_member], {quiet_cover}),
                ([quiet_cover], set()),
            ):
                r = env.owner_client.get(
                    f"{API}/pictures",
                    params={"fields": "grid", "id": ids, filter_param: value},
                )
                assert self._ids_from(r) == expected, (filter_param, ids)
            r = env.owner_client.get(
                f"{API}/pictures",
                params={
                    "fields": "grid",
                    "character_id": "UNASSIGNED",
                    filter_param: value,
                },
            )
            assert self._ids_from(r) == {
                env.ids["cover"],
                quiet_cover,
                env.ids["lone"],
            }, filter_param

    def test_set_token_cannot_widen_via_comfyui_filter_on_a_late_stack(self):
        """The set-scoped straddle: pictures stacked *after* set membership.

        Adding a picture to a set pulls its whole stack in (membership is
        stack-atomic), so a set-scoped token normally cannot straddle a stack at
        all.  It can when the stack is formed afterwards, which is exactly what
        an auto-stack pass does to an already-shared set.  Same three routes,
        same expectation: only the set's own picture comes back.
        """
        with tempfile.TemporaryDirectory() as tmp:
            server = Server(f"{tmp}/server-config.json")
            server.__enter__()
            try:
                owner_client = TestClient(server.api, raise_server_exceptions=True)
                r = owner_client.post(
                    f"{API}/login",
                    json={"username": "owner", "password": "example-owner-password"},
                )
                assert r.status_code == 200, r.text

                # Order matters: seed loose pictures, put ONE of them in the set
                # while nothing is stacked (so the stack-atomic add pulls in
                # nothing), and only then form the stacks around it.
                ids = _seed_stack_pictures(server)

                r = owner_client.post(f"{API}/picture_sets", json={"name": "Shared"})
                assert r.status_code == 200, r.text
                set_id = r.json()["picture_set"]["id"]

                r = owner_client.post(
                    f"{API}/picture_sets/{set_id}/members/{ids['cover']}"
                )
                assert r.status_code in {200, 201, 204}, r.text

                _form_stacks(server, ids)

                r = owner_client.post(
                    f"{API}/users/me/token",
                    json={
                        "description": "set share",
                        "scope": "READ",
                        "resource_type": "picture_set",
                        "resource_id": set_id,
                    },
                )
                assert r.status_code == 200, r.text
                token = r.json()["token"]

                # Sanity: without the ComfyUI filter the token already sees only
                # the cover, so any widening below is the filter's doing.
                baseline = self._ids_from(
                    self._scoped_get(
                        server, token, "/pictures", {"fields": "grid", "limit": 500}
                    )
                )
                assert baseline == {ids["cover"]}, (
                    f"Set token's unfiltered grid is not the straddle shape this "
                    f"test needs: {baseline}"
                )

                for filter_param in self.FILTER_PARAMS:
                    value = self._filter_value(filter_param)
                    returned = self._ids_from(
                        self._scoped_get(
                            server,
                            token,
                            "/pictures",
                            {"fields": "grid", "limit": 500, filter_param: value},
                        )
                    )
                    assert returned == {ids["cover"]}, (
                        f"Set token widened via /pictures {filter_param}: "
                        f"{sorted(returned)}"
                    )

                    returned = self._ids_from(
                        self._scoped_get(
                            server,
                            token,
                            "/pictures/stream",
                            {"fields": "grid", "batch_limit": 500, filter_param: value},
                        )
                    )
                    assert returned == {ids["cover"]}, (
                        f"Set token widened via /pictures/stream {filter_param}: "
                        f"{sorted(returned)}"
                    )

                    r = self._scoped_get(
                        server,
                        token,
                        "/pictures/count",
                        {"stack_leaders_only": "true", filter_param: value},
                    )
                    assert r.status_code == 200, r.text
                    assert r.json()["count"] == 1, (
                        f"Set token widened /pictures/count for {filter_param}: "
                        f"{r.json()['count']}"
                    )
            finally:
                server.__exit__(None, None, None)

    def test_set_character_and_project_tokens_match_on_stack_mates_inside_them(
        self,
    ):
        """Every kind of token narrows the stack expansion to its own pictures.

        A set and a character reach the grid as an id list, a project as a
        predicate of its own. For each kind, one token covers ``quiet_cover``
        alone and another covers it with ``quiet_member``, the one of the two
        made with the filtered model and LoRA. The cover matches on its member
        for the second token only.
        """
        with tempfile.TemporaryDirectory() as tmp:
            server = Server(f"{tmp}/server-config.json")
            server.__enter__()
            try:
                owner_client = TestClient(server.api, raise_server_exceptions=True)
                r = owner_client.post(
                    f"{API}/login",
                    json={"username": "owner", "password": "example-owner-password"},
                )
                assert r.status_code == 200, r.text
                ids = _seed_stack_pictures(server)
                _form_stacks(server, ids)
                _stop_planner_and_settle(server)
                quiet_cover = ids["quiet_cover"]

                def _grant(session, label, members, face_index):
                    picture_set = PictureSet(name=f"set {label}")
                    character = Character(name=f"character {label}")
                    project = Project(name=f"project {label}")
                    session.add_all([picture_set, character, project])
                    session.flush()
                    for picture_id in members:
                        session.add_all(
                            [
                                PictureSetMember(
                                    set_id=picture_set.id, picture_id=picture_id
                                ),
                                Face(
                                    picture_id=picture_id,
                                    face_index=face_index,
                                    character_id=character.id,
                                ),
                                PictureProjectMember(
                                    picture_id=picture_id, project_id=project.id
                                ),
                            ]
                        )
                    session.commit()
                    return {
                        "picture_set": picture_set.id,
                        "character": character.id,
                        "project": project.id,
                    }

                for face_index, (label, members, expected) in enumerate(
                    (
                        ("cover", [quiet_cover], set()),
                        ("both", [quiet_cover, ids["quiet_member"]], {quiet_cover}),
                    )
                ):
                    grants = server.vault.db.run_task(
                        _grant, label, members, face_index
                    )
                    for kind, resource_id in grants.items():
                        token = mint_read_token(
                            owner_client,
                            f"{kind} {label}",
                            resource_type=kind,
                            resource_id=resource_id,
                        )
                        # The token reads its scope, so an empty answer below
                        # is the filter, not a refusal.
                        assert _prove_token_reads(
                            server, token, fields="grid", limit=500
                        ) == {quiet_cover}, (kind, label)
                        for filter_param in self.FILTER_PARAMS:
                            value = self._filter_value(filter_param)
                            returned = self._ids_from(
                                self._scoped_get(
                                    server,
                                    token,
                                    "/pictures",
                                    {
                                        "fields": "grid",
                                        "limit": 500,
                                        filter_param: value,
                                    },
                                )
                            )
                            assert returned == expected, (kind, label, filter_param)
                            r = self._scoped_get(
                                server,
                                token,
                                "/pictures/count",
                                {"stack_leaders_only": "true", filter_param: value},
                            )
                            assert r.status_code == 200, r.text
                            assert r.json()["count"] == len(expected), (
                                kind,
                                label,
                                filter_param,
                            )
            finally:
                server.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# 4. Expired token is rejected
# ---------------------------------------------------------------------------


class TestExpiredToken(_SharedPictureLibrary):
    """Expiry is honoured in both directions on the same shared library.

    The negative (expired → 401) and the positive (expiring today → 200) run
    against the same server and the same freshly re-minted credentials, so the
    401 can only be about the expiry stamp.
    """

    def test_expired_token_is_rejected(self, library_env):
        # Minting refuses a past expiry, so mint one and move it back.
        soon = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        r = library_env.owner_client.post(
            f"{API}/users/me/token",
            json={
                "description": "expired",
                "scope": "READ",
                "expires_at": soon,
            },
        )
        assert r.status_code == 200, r.text
        expired_token = r.json()["token"]
        backdate_token_expiry(
            library_env.server,
            r.json()["token_id"],
            datetime.now(timezone.utc) - timedelta(days=1),
        )

        r = TestClient(library_env.server.api).get(
            f"{API}/pictures",
            headers={"Authorization": f"Bearer {expired_token}"},
        )
        assert r.status_code == 401, (
            f"Expired token should be rejected, got {r.status_code}: {r.text}"
        )

    def test_today_token_still_valid(self, library_env):
        """A token with expires_at=today (normalized to end-of-day) should still work."""
        today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        r = library_env.owner_client.post(
            f"{API}/users/me/token",
            json={
                "description": "today token",
                "scope": "READ",
                "expires_at": today_str,
            },
        )
        assert r.status_code == 200, r.text
        today_token = r.json()["token"]

        r = TestClient(library_env.server.api).get(
            f"{API}/pictures",
            headers={"Authorization": f"Bearer {today_token}"},
        )
        assert r.status_code == 200, (
            f"Token expiring today should still be valid, got {r.status_code}: {r.text}"
        )


# ---------------------------------------------------------------------------
# 5. No privilege escalation via token creation
# ---------------------------------------------------------------------------


class TestNoPrivilegeEscalation(_SharedPictureLibrary):
    def test_read_token_cannot_create_all_scope_token(self, library_env):
        r = TestClient(library_env.server.api).post(
            f"{API}/users/me/token",
            json={"description": "escalated ALL token", "scope": "ALL"},
            headers={"Authorization": f"Bearer {library_env.read_token}"},
        )
        assert r.status_code == 403, (
            f"READ token must not create ALL-scope token, got {r.status_code}: {r.text}"
        )

    def test_read_token_cannot_create_read_token(self, library_env):
        """Even creating another READ token via a READ token must be blocked."""
        r = TestClient(library_env.server.api).post(
            f"{API}/users/me/token",
            json={"description": "cloned read token", "scope": "READ"},
            headers={"Authorization": f"Bearer {library_env.read_token}"},
        )
        assert r.status_code == 403, (
            f"READ token must not clone itself, got {r.status_code}: {r.text}"
        )

    def test_invalid_token_value_rejected(self, library_env):
        """A completely fabricated token must not authenticate."""
        fake = "AAAAAAAABBBBBBBBCCCCCCCCDDDDDDDDEEEEEEEEFFFFFFFF"
        r = TestClient(library_env.server.api).get(
            f"{API}/pictures",
            headers={"Authorization": f"Bearer {fake}"},
        )
        assert r.status_code == 401, (
            f"Fabricated token should be rejected, got {r.status_code}: {r.text}"
        )

    def test_tampered_token_prefix_rejected(self, library_env):
        """Modifying the first byte of a valid token must invalidate it.

        The unmodified original was already proven to read this library by
        ``library_env``, so the 401 is about the flipped byte and nothing else.
        """
        read_token = library_env.read_token
        flipped = ("X" if read_token[0] != "X" else "Y") + read_token[1:]
        r = TestClient(library_env.server.api).get(
            f"{API}/pictures",
            headers={"Authorization": f"Bearer {flipped}"},
        )
        assert r.status_code == 401, (
            f"Tampered token prefix should be rejected, got {r.status_code}: {r.text}"
        )

    def test_token_in_query_param_only_works_for_read(self, library_env):
        """?token= query param must only accept READ-scoped tokens, not ALL."""
        r = library_env.owner_client.post(
            f"{API}/users/me/token",
            json={"description": "all scope", "scope": "ALL"},
        )
        assert r.status_code == 200, r.text
        all_token = r.json()["token"]

        r = TestClient(library_env.server.api).get(
            f"{API}/pictures",
            params={"token": all_token},
        )
        assert r.status_code == 401, (
            f"ALL-scope token in ?token= param should be rejected (only READ allowed via URL), "
            f"got {r.status_code}: {r.text}"
        )
        # Positive: the READ token this fixture minted *is* accepted the same
        # way, so the 401 above is the scope check and not a broken ?token= path.
        r = TestClient(library_env.server.api).get(
            f"{API}/pictures",
            params={"token": library_env.read_token},
        )
        assert r.status_code == 200, (
            f"READ token in ?token= param must still be accepted, "
            f"got {r.status_code}: {r.text}"
        )


# ---------------------------------------------------------------------------
# 6. Login brute-force lockout
# ---------------------------------------------------------------------------


class TestLoginBruteForce:
    """Deliberately NOT on a shared server.

    The subject of these tests *is* the server-lifetime lockout counter, and
    every other class in this module clears that counter before each test so it
    cannot poison them. A shared server would mean the thing under test is also
    the thing the reset destroys, so a "locked out" assertion could pass or fail
    for reasons that have nothing to do with the lockout. These tests import no
    pictures, so a fresh Server here costs only the boot.
    """

    def test_lockout_after_five_failures(self):
        """After 5 wrong passwords the server returns 429 with Retry-After."""
        with tempfile.TemporaryDirectory() as tmp:
            config_path = f"{tmp}/server-config.json"
            with Server(config_path) as server:
                client = TestClient(server.api, raise_server_exceptions=True)

                # Establish a password.
                r = client.post(
                    f"{API}/login",
                    json={"username": "victim", "password": "example-correct-password"},
                )
                assert r.status_code == 200, r.text

                # Hammer with wrong passwords (all ≥8 chars to pass validation).
                for i in range(5):
                    r = client.post(
                        f"{API}/login",
                        json={
                            "username": "victim",
                            "password": f"example-wrong-password-{i}",
                        },
                    )
                    assert r.status_code == 401, (
                        f"Expected 401 on attempt {i + 1}, got {r.status_code}"
                    )

                # The 6th attempt should be blocked.
                r = client.post(
                    f"{API}/login",
                    json={"username": "victim", "password": "example-wrong-password-6"},
                )
                assert r.status_code == 429, (
                    f"Expected 429 lockout after 5 failures, got {r.status_code}: {r.text}"
                )
                assert "Too many" in r.json().get("detail", ""), (
                    f"Unexpected 429 body: {r.text}"
                )

    def test_correct_password_after_lockout_still_blocked(self):
        """Even the correct password is refused while the lockout window is active."""
        with tempfile.TemporaryDirectory() as tmp:
            config_path = f"{tmp}/server-config.json"
            with Server(config_path) as server:
                client = TestClient(server.api, raise_server_exceptions=True)

                r = client.post(
                    f"{API}/login",
                    json={"username": "victim", "password": "example-correct-password"},
                )
                assert r.status_code == 200, r.text

                for i in range(5):
                    client.post(
                        f"{API}/login",
                        json={
                            "username": "victim",
                            "password": f"example-wrong-password-{i}",
                        },
                    )

                # Correct password - should still be blocked during lockout.
                r = client.post(
                    f"{API}/login",
                    json={"username": "victim", "password": "example-correct-password"},
                )
                assert r.status_code == 429, (
                    f"Correct password during lockout should still return 429, "
                    f"got {r.status_code}: {r.text}"
                )

    def test_no_lockout_for_token_endpoints(self):
        """Failed login via a bad token value should not count toward the lockout
        that gates password logins - but each bad login does; verify the counter."""
        with tempfile.TemporaryDirectory() as tmp:
            config_path = f"{tmp}/server-config.json"
            with Server(config_path) as server:
                client = TestClient(server.api, raise_server_exceptions=True)

                r = client.post(
                    f"{API}/login",
                    json={"username": "victim", "password": "example-correct-password"},
                )
                assert r.status_code == 200, r.text

                # 4 failures - not yet locked.
                for i in range(4):
                    client.post(
                        f"{API}/login",
                        json={
                            "username": "victim",
                            "password": f"example-wrong-password-{i}",
                        },
                    )

                # 5th attempt with correct password should succeed (lockout hits at 5+).
                r = client.post(
                    f"{API}/login",
                    json={"username": "victim", "password": "example-correct-password"},
                )
                assert r.status_code == 200, (
                    f"4 failures should not yet trigger lockout; "
                    f"correct password on 5th attempt must succeed. Got {r.status_code}"
                )


# ---------------------------------------------------------------------------
# 7. Rate limiter blocks public-path DDoS (login endpoint)
# ---------------------------------------------------------------------------


class TestRateLimiter:
    """Deliberately NOT on a shared server, for the same reason as
    ``TestLoginBruteForce``: the sliding window these tests assert on is exactly
    what every other class's reset empties. They import no pictures either.
    """

    def test_login_path_rate_limited_after_limit(self):
        """Exceeding _LIMIT requests to the login path returns 429 with Retry-After."""
        with patch.object(rl_module, "_LIMIT", 5):
            with tempfile.TemporaryDirectory() as tmp:
                config_path = f"{tmp}/server-config.json"
                with Server(config_path) as server:
                    client = TestClient(server.api, raise_server_exceptions=True)

                    # Set up credentials so the login path actually processes requests.
                    for _ in range(5):
                        client.post(
                            f"{API}/login",
                            json={
                                "username": "u",
                                "password": "example-initial-password",
                            },
                        )

                    # This should now be rate limited.
                    r = client.post(
                        f"{API}/login",
                        json={"username": "u", "password": "example-initial-password"},
                    )
                    assert r.status_code == 429, (
                        f"Expected 429 from rate limiter after {5} hits, "
                        f"got {r.status_code}: {r.text}"
                    )
                    assert "Retry-After" in r.headers

    def test_authenticated_path_not_rate_limited(self):
        """Authenticated API paths bypass the rate limiter entirely."""
        with patch.object(rl_module, "_LIMIT", 3):
            with tempfile.TemporaryDirectory() as tmp:
                config_path = f"{tmp}/server-config.json"
                with Server(config_path) as server:
                    client = TestClient(server.api, raise_server_exceptions=True)

                    r = client.post(
                        f"{API}/login",
                        json={
                            "username": "owner",
                            "password": "example-owner-password-99",
                        },
                    )
                    assert r.status_code == 200, r.text

                    # More than _LIMIT calls to an authenticated path - must all succeed.
                    for _ in range(20):
                        r = client.get(f"{API}/pictures")
                        assert r.status_code == 200, (
                            f"Authenticated path should not be rate-limited, "
                            f"got {r.status_code}: {r.text}"
                        )

    def test_rate_limit_window_resets(self):
        """After the window expires the counter resets and requests go through again.

        The window has to outlast the three logins below, because the limiter
        slides: with a 1s window the first hit was already evicted by the time
        the third arrived whenever the two bcrypt password verifications took
        more than a second between them, and the assertion below saw 200
        instead of 429. That is a wall-clock budget, not a limiter bug, and it
        went from rare to reproducible once CI started running test files
        concurrently. ``_WINDOW`` is therefore sized with enough headroom to
        survive a contended runner; the reset itself is still proven by
        sleeping past it.
        """
        window_seconds = 5
        with (
            patch.object(rl_module, "_LIMIT", 2),
            patch.object(rl_module, "_WINDOW", window_seconds),
        ):
            with tempfile.TemporaryDirectory() as tmp:
                config_path = f"{tmp}/server-config.json"
                with Server(config_path) as server:
                    client = TestClient(server.api, raise_server_exceptions=True)

                    # Exhaust the limit.
                    assert client.post(
                        f"{API}/login",
                        json={"username": "u", "password": "example-password"},
                    ).status_code in {200, 401}
                    assert client.post(
                        f"{API}/login",
                        json={"username": "u", "password": "example-password"},
                    ).status_code in {200, 401}
                    r = client.post(
                        f"{API}/login",
                        json={"username": "u", "password": "example-password"},
                    )
                    assert r.status_code == 429

                    # Wait out the window.
                    time.sleep(window_seconds + 0.2)

                    r = client.post(
                        f"{API}/login",
                        json={"username": "u", "password": "example-password"},
                    )
                    assert r.status_code in {200, 401}, (
                        f"After window reset, login should no longer be rate-limited; "
                        f"got {r.status_code}: {r.text}"
                    )


# ---------------------------------------------------------------------------
# 8. Data integrity - pictures and scores survive all attacks
# ---------------------------------------------------------------------------


class TestDataIntegrityUnderAttack(_SharedPictureLibrary):
    """Run every attack pattern against the shared library; nothing may change.

    ``library_env`` already re-asserted the ids and scores before each test
    starts, so the baseline these attacks are measured against is a checked one
    rather than whatever the previous test left behind.

    Both state-poisoning tests below (the lockout and the rate-limit barrage)
    leave server-lifetime counters set. ``_reset_owner_credentials`` clears the
    lockout *and* the rate-limit window at the start of every test, so neither
    one silently defangs the next.
    """

    def test_data_intact_after_write_attempts(self, library_env):
        picture_ids = library_env.picture_ids
        attack_client = TestClient(library_env.server.api)
        headers = {"Authorization": f"Bearer {library_env.read_token}"}

        # Attempt to clobber every score to 1.
        attack_client.post(
            f"{API}/pictures/apply-scores",
            json={"scores": {str(pid): 1 for pid in picture_ids}},
            headers=headers,
        )

        # Attempt to delete every picture.
        for pid in picture_ids:
            attack_client.delete(f"{API}/pictures/{pid}", headers=headers)

        # Attempt PATCH on first picture.
        attack_client.patch(
            f"{API}/pictures/{picture_ids[0]}",
            json={"score": 1, "deleted": True},
            headers=headers,
        )

        # Attempt to upload a replacement picture.
        attack_client.post(
            f"{API}/pictures/import",
            files=[("file", ("evil.png", _make_png_bytes(), "image/png"))],
            headers=headers,
        )

        _assert_pictures_intact(
            library_env.owner_client, picture_ids, library_env.scores
        )

    def test_data_intact_after_privilege_escalation_attempts(self, library_env):
        attack_client = TestClient(library_env.server.api)
        headers = {"Authorization": f"Bearer {library_env.read_token}"}

        # Try to create a super-token.
        attack_client.post(
            f"{API}/users/me/token",
            json={"description": "escalated", "scope": "ALL"},
            headers=headers,
        )

        # Try to change password.
        attack_client.post(
            f"{API}/users/me/auth",
            json={
                "current_password": "example-owner-password",
                "new_password": "example-hacked-password",
            },
            headers=headers,
        )

        # Still able to log in with the original password.
        fresh_client = TestClient(library_env.server.api)
        r = fresh_client.post(
            f"{API}/login",
            json={"username": "owner", "password": "example-owner-password"},
        )
        assert r.status_code == 200, (
            f"Owner password must be unchanged after attack attempts, "
            f"got {r.status_code}: {r.text}"
        )

        _assert_pictures_intact(
            library_env.owner_client, library_env.picture_ids, library_env.scores
        )

    def test_data_intact_after_brute_force_lockout(self, library_env):
        """Trigger the login lockout, then verify pictures and scores are untouched."""
        attack_client = TestClient(library_env.server.api)
        for i in range(5):
            r = attack_client.post(
                f"{API}/login",
                json={"username": "owner", "password": f"example-wrong-password-{i}"},
            )
            assert r.status_code == 401, (
                f"attempt {i + 1} should have been a plain auth failure, "
                f"got {r.status_code}: {r.text} - the lockout this test is "
                "about was never reached"
            )
        r = attack_client.post(
            f"{API}/login",
            json={"username": "owner", "password": "example-wrong-password-5"},
        )
        assert r.status_code == 429, (
            f"the 6th failure should have hit the lockout, got {r.status_code}"
        )

        _assert_pictures_intact(
            library_env.owner_client, library_env.picture_ids, library_env.scores
        )

    def test_data_intact_after_rate_limit_barrage(self, library_env):
        """Fire requests well past the rate limit; data must survive the barrage."""
        with patch.object(rl_module, "_LIMIT", 5):
            # Hammer the login endpoint way past the limit.
            attack_client = TestClient(library_env.server.api)
            details = []
            for i in range(20):
                r = attack_client.post(
                    f"{API}/login",
                    json={"username": "anyuser", "password": f"anypassword{i}"},
                )
                if r.status_code == 429:
                    details.append(r.json().get("detail", ""))
            # The status code alone proves nothing: the login *lockout* also
            # answers 429 after five bad passwords, and it would fire on this
            # barrage whether the rate limiter existed or not. Only the
            # limiter's own detail string distinguishes them.
            assert any("Too many requests" in d for d in details), (
                "the barrage never tripped the rate limiter (only the login "
                f"lockout, if anything) - its window was dirty: {details}"
            )

        _assert_pictures_intact(
            library_env.owner_client, library_env.picture_ids, library_env.scores
        )


# ---------------------------------------------------------------------------
# 9. Request bodies over the server-wide limit
# ---------------------------------------------------------------------------

# Small enough that a test body passes it with a few kilobytes, so the shared
# server is never asked to read 128 MiB.
_TEST_BODY_LIMIT = 4096


def _chunks(body: bytes, size: int = 1024):
    """Yield *body* in pieces so the client sends it with no Content-Length."""
    for start in range(0, len(body), size):
        yield body[start : start + size]


def _multipart_file(size: int) -> dict:
    return {"file": ("big.png", b"\0" * size, "image/png")}


class TestRequestBodyLimit(_SharedPictureLibrary):
    """A body over ``REQUEST_BODY_MAX_BYTES`` gets 413 whoever sends it.

    ``/login`` needs no credential and a share link's READ token may POST the
    read-safe paths, so the limit holds for both.
    The limit is lowered for each test; the routes left to their own caps are
    shown reading a body past it.
    """

    @pytest.fixture(autouse=True)
    def _small_limit(self, monkeypatch):
        monkeypatch.setattr(helpers_module, "REQUEST_BODY_MAX_BYTES", _TEST_BODY_LIMIT)

    def test_login_refuses_a_body_over_the_limit(self, library_env):
        client = TestClient(library_env.server.api)
        body = {"username": "owner", "password": "x" * (_TEST_BODY_LIMIT + 1)}

        r = client.post(f"{API}/login", json=body)
        assert r.status_code == 413, r.text

        # No Content-Length: the bytes are counted as they arrive.
        r = client.post(
            f"{API}/login",
            content=_chunks(json.dumps(body).encode()),
            headers={"Content-Type": "application/json"},
        )
        assert r.status_code == 413, r.text

        r = client.post(
            f"{API}/login",
            json={"username": "owner", "password": "example-owner-password"},
        )
        assert r.status_code == 200, r.text

    def test_a_read_token_post_over_the_limit_is_refused(self, library_env):
        client = bearer_client(library_env.server, library_env.read_token)
        path = f"{API}/pictures/tags/summary"
        padded = library_env.picture_ids * _TEST_BODY_LIMIT
        assert len(json.dumps({"picture_ids": padded})) > _TEST_BODY_LIMIT

        r = client.post(path, json={"picture_ids": padded})
        assert r.status_code == 413, r.text

        r = client.post(path, json={"picture_ids": library_env.picture_ids})
        assert r.status_code == 200, r.text
        assert r.json()["total"] == len(library_env.picture_ids)

    def test_routes_with_their_own_caps_read_past_the_limit(self, library_env):
        """FastAPI parses a form or file body in full before it validates the
        fields or runs the handler, so each answer here comes after the whole
        body was read."""
        owner = library_env.owner_client
        api = library_env.server.api
        big = _multipart_file(_TEST_BODY_LIMIT * 4)

        path = f"{API}/pictures/import"
        assert_real_route(api, "POST", path, template=path)
        r = owner.post(path, files=big, data={"project_id": "not-a-number"})
        assert r.status_code == 422, r.text

        path = f"{API}/pictures/import/staging/test-missing/files"
        assert_real_route(
            api,
            "POST",
            path,
            template=f"{API}/pictures/import/staging/{{staging_id}}/files",
        )
        r = owner.post(path, files=big)
        assert r.status_code == 404, r.text

        path = f"{API}/pictures/face-search"
        assert_real_route(api, "POST", path, template=path)
        r = bearer_client(library_env.server, library_env.read_token).post(
            path,
            params={"source_character_id": 0},
            files={"files": big["file"]},
        )
        assert r.status_code == 422, r.text

    def test_a_route_beside_the_exempt_ones_is_still_limited(self, library_env):
        path = f"{API}/pictures/import/staging"
        assert_real_route(library_env.server.api, "POST", path, template=path)
        # A project id no int parses, so without the limit this is a 422 and
        # opens no session.
        r = library_env.owner_client.post(
            path, json={"project_id": "x" * (_TEST_BODY_LIMIT + 1)}
        )
        assert r.status_code == 413, r.text

    def test_a_declared_body_over_the_limit_stops_before_the_route(self, library_env):
        """The picture PATCH applies its query string whatever its body holds."""
        owner = library_env.owner_client
        pid = library_env.picture_ids[0]
        r = owner.patch(
            f"{API}/pictures/{pid}",
            params={"score": library_env.scores[str(pid)] % 5 + 1},
            json={"padding": "x" * _TEST_BODY_LIMIT},
        )
        assert r.status_code == 413, r.text
        _assert_pictures_intact(owner, library_env.picture_ids, library_env.scores)

    def test_a_chunked_body_over_the_limit_leaves_the_picture_unchanged(
        self, library_env
    ):
        owner = library_env.owner_client
        pid = library_env.picture_ids[0]
        body = json.dumps({"padding": "x" * _TEST_BODY_LIMIT}).encode()
        r = owner.patch(
            f"{API}/pictures/{pid}",
            params={"score": library_env.scores[str(pid)] % 5 + 1},
            content=_chunks(body),
            headers={"Content-Type": "application/json"},
        )
        assert r.status_code == 413, r.text
        _assert_pictures_intact(owner, library_env.picture_ids, library_env.scores)

    def test_a_picture_patch_whose_body_is_not_json_applies_its_query(
        self, library_env
    ):
        owner = library_env.owner_client
        pid = library_env.picture_ids[0]
        original = library_env.scores[str(pid)]
        r = owner.patch(
            f"{API}/pictures/{pid}",
            params={"score": original % 5 + 1},
            content=b"{not json",
            headers={"Content-Type": "application/json"},
        )
        assert r.status_code == 200, r.text
        patched = {**library_env.scores, str(pid): original % 5 + 1}
        _assert_pictures_intact(owner, library_env.picture_ids, patched)
        r = owner.patch(f"{API}/pictures/{pid}", params={"score": original})
        assert r.status_code == 200, r.text

    def test_project_attachments_are_limited_by_their_own_setting(
        self, library_env, monkeypatch
    ):
        attachment_bytes = 4 * _TEST_BODY_LIMIT
        monkeypatch.setitem(
            library_env.server._server_config,
            "max_attachment_size_mb",
            attachment_bytes / (1024 * 1024),
        )
        path = f"{API}/projects/999999/attachments"
        assert_real_route(
            library_env.server.api,
            "POST",
            path,
            template=f"{API}/projects/{{project_id}}/attachments",
        )
        owner = library_env.owner_client

        # Over the server-wide limit, under the setting: the route reads the
        # file, checks its size and answers for the missing project.
        r = owner.post(path, files=_multipart_file(2 * _TEST_BODY_LIMIT))
        assert r.status_code == 404, r.text

        r = owner.post(
            path,
            files=_multipart_file(
                attachment_bytes + helpers_module._MULTIPART_OVERHEAD_BYTES
            ),
        )
        assert r.status_code == 413, r.text
        assert r.text == "Content Too Large"

        # Only a project id the route accepts gets the setting's allowance.
        r = owner.post(
            f"{API}/projects/abc/attachments",
            files=_multipart_file(2 * _TEST_BODY_LIMIT),
        )
        assert r.status_code == 413, r.text
        assert r.text == "Content Too Large"
