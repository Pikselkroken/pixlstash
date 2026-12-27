"""Unit tests for the guest scoring feature.

Coverage
--------
1.  GET /pictures/guest-scores - empty response when no cookie present.
2.  POST without a READ token → 403.
3.  POST with bad session_id patterns → 400.
4.  POST with score out of range → 400.
5.  POST with non-integer score value → 400.
6.  POST with more than 500 score entries → 400.
7.  POST as new guest session → 200, score persisted, in-memory tracker updated.
8.  POST as returning session → score upserted, last_active_at refreshed.
9.  GET after accept → scores returned by session cookie.
10. Cookie set when set_cookie=True; NOT set when set_cookie=False.
11. Concurrent session limit: new session refused with 503 when active count at cap.
12. Returning sessions are never blocked by the concurrent limit.
13. FIFO eviction: oldest session deleted when stored cap reached.
14. SCORE sort uses guest scores via COALESCE when guest_session_id present.
15. SCORE sort falls back to picture.score for pictures without a guest score.
16. AuthService.record_guest_activity / count_active_guest_sessions.
"""

import asyncio
import io
import json
import tempfile
import threading
import time
from typing import Optional
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlmodel import select

from pixlstash.auth import AuthService
from pixlstash.db_models import (
    Character,
    Face,
    PictureProjectMember,
    PictureSet,
    PictureSetMember,
    Project,
)
from pixlstash.db_models.guest_score import GuestScore
from pixlstash.db_models.guest_session import GuestSession
from pixlstash.routes import guest_scores
from pixlstash.server import Server

API = "/api/v1"
_SID = "test-session-id-0001"

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_png_bytes(
    width: int = 16, height: int = 16, color: tuple[int, int, int] = (200, 100, 50)
) -> bytes:
    """Build a solid-colour PNG.

    A test that uploads more than one picture MUST vary ``color`` (or the
    dimensions) between them: import rejects byte-identical files as duplicates
    (``status: "duplicate"``), so uploading the same bytes twice yields a single
    Picture row, not two.
    """
    img = Image.new("RGB", (width, height), color=color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _setup(
    tmp: str,
    *,
    guest_max_stored_sessions: int = 1000,
    guest_max_concurrent_sessions: int = 100,
):
    """Create a Server, log in as owner, return (server, owner_client, read_token)."""
    config_path = f"{tmp}/server-config.json"
    with open(config_path, "w") as fh:
        json.dump(
            {
                "guest_max_stored_sessions": guest_max_stored_sessions,
                "guest_max_concurrent_sessions": guest_max_concurrent_sessions,
            },
            fh,
        )
    server = Server(config_path)
    client = TestClient(server.api, raise_server_exceptions=True)
    r = client.post(f"{API}/login", json={"username": "owner", "password": "pass1234"})
    assert r.status_code == 200, r.text

    r = client.post(
        f"{API}/users/me/token",
        json={"description": "guest token", "scope": "READ"},
    )
    assert r.status_code == 200, r.text
    read_token = r.json()["token"]
    return server, client, read_token


def _import_picture(owner_client, color: tuple[int, int, int] = (200, 100, 50)) -> int:
    """Upload a tiny PNG and return its picture id."""
    png = _make_png_bytes(color=color)
    resp = owner_client.post(
        f"{API}/pictures/import",
        files=[("file", ("test.png", png, "image/png"))],
    )
    assert resp.status_code == 200, resp.text
    # Poll until import task completes
    task_id = resp.json()["task_id"]
    for _ in range(50):
        s = owner_client.get(
            f"{API}/pictures/import/status", params={"task_id": task_id}
        )
        if s.json().get("status") in ("completed", "failed"):
            break
        time.sleep(0.1)
    pics = owner_client.get(f"{API}/pictures").json()
    assert pics, "No pictures after import"
    return max(p["id"] for p in pics)


def _read_client(server, read_token, *, cookies: Optional[dict] = None) -> TestClient:
    """Return a TestClient that sends the READ bearer token on every request."""
    c = TestClient(
        server.api,
        raise_server_exceptions=True,
        cookies=cookies or {},
        headers={"Authorization": f"Bearer {read_token}"},
    )
    return c


# ---------------------------------------------------------------------------
# 1. GET with no cookie → empty scores
# ---------------------------------------------------------------------------


def test_get_guest_scores_no_cookie():
    with tempfile.TemporaryDirectory() as tmp:
        server, owner_client, read_token = _setup(tmp)
        try:
            rc = _read_client(server, read_token)
            r = rc.get(f"{API}/pictures/guest-scores")
            assert r.status_code == 200, r.text
            assert r.json() == {"scores": {}}
        finally:
            server.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# 2. POST without a READ token → 403
# ---------------------------------------------------------------------------


def test_post_requires_read_token():
    with tempfile.TemporaryDirectory() as tmp:
        server, owner_client, _ = _setup(tmp)
        try:
            # Owner cookie session → not a READ token → should be 403
            r = owner_client.post(
                f"{API}/pictures/guest-scores",
                json={"session_id": _SID, "set_cookie": False, "scores": {}},
            )
            assert r.status_code == 403, r.text
        finally:
            server.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# 3. POST - bad session_id patterns → 400
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_sid",
    [
        "",  # empty
        "a" * 65,  # too long
        "has spaces here",  # spaces not allowed
        "has/slash",  # slash not allowed
        "has@at",  # @ not allowed
    ],
)
def test_post_bad_session_id(bad_sid):
    with tempfile.TemporaryDirectory() as tmp:
        server, _, read_token = _setup(tmp)
        try:
            rc = _read_client(server, read_token)
            r = rc.post(
                f"{API}/pictures/guest-scores",
                json={"session_id": bad_sid, "set_cookie": False, "scores": {}},
            )
            assert r.status_code == 400, (
                f"Expected 400 for {bad_sid!r}, got {r.status_code}: {r.text}"
            )
        finally:
            server.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# 4. POST - score out of range → 400
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_score", [-1, 6, 100])
def test_post_score_out_of_range(bad_score):
    with tempfile.TemporaryDirectory() as tmp:
        server, owner_client, read_token = _setup(tmp)
        try:
            pic_id = _import_picture(owner_client)
            rc = _read_client(server, read_token)
            r = rc.post(
                f"{API}/pictures/guest-scores",
                json={
                    "session_id": _SID,
                    "set_cookie": False,
                    "scores": {str(pic_id): bad_score},
                },
            )
            assert r.status_code == 400, (
                f"Expected 400 for score {bad_score}, got {r.status_code}: {r.text}"
            )
        finally:
            server.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# 5. POST - non-integer score value → 400
# ---------------------------------------------------------------------------


def test_post_non_integer_score():
    with tempfile.TemporaryDirectory() as tmp:
        server, owner_client, read_token = _setup(tmp)
        try:
            pic_id = _import_picture(owner_client)
            rc = _read_client(server, read_token)
            r = rc.post(
                f"{API}/pictures/guest-scores",
                json={
                    "session_id": _SID,
                    "set_cookie": False,
                    "scores": {str(pic_id): 3.5},
                },
            )
            assert r.status_code == 400, r.text
        finally:
            server.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# 6. POST - more than 500 entries → 400
# ---------------------------------------------------------------------------


def test_post_too_many_scores():
    with tempfile.TemporaryDirectory() as tmp:
        server, _, read_token = _setup(tmp)
        try:
            rc = _read_client(server, read_token)
            scores = {str(i): 3 for i in range(1, 502)}
            r = rc.post(
                f"{API}/pictures/guest-scores",
                json={"session_id": _SID, "set_cookie": False, "scores": scores},
            )
            assert r.status_code == 400, r.text
            assert "500" in r.json()["detail"]
        finally:
            server.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# 6b. POST - a body that is not a JSON object → 422
# ---------------------------------------------------------------------------


def test_post_body_that_is_not_an_object():
    with tempfile.TemporaryDirectory() as tmp:
        server, _, read_token = _setup(tmp)
        try:
            rc = _read_client(server, read_token)
            r = rc.post(f"{API}/pictures/guest-scores", json=[1])
            assert r.status_code == 422, r.text
        finally:
            server.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# 7. Successful POST - score persisted, in-memory tracker updated
# ---------------------------------------------------------------------------


def test_post_new_session_persists_score():
    with tempfile.TemporaryDirectory() as tmp:
        server, owner_client, read_token = _setup(tmp)
        try:
            pic_id = _import_picture(owner_client)
            rc = _read_client(server, read_token)
            r = rc.post(
                f"{API}/pictures/guest-scores",
                json={
                    "session_id": _SID,
                    "set_cookie": False,
                    "scores": {str(pic_id): 4},
                },
            )
            assert r.status_code == 200, r.text
            assert r.json() == {"ok": True}

            # Score persisted in DB
            def check(session):
                return session.exec(
                    select(GuestScore).where(GuestScore.session_id == _SID)
                ).all()

            rows = server.vault.db.run_immediate_read_task(check)
            assert len(rows) == 1
            assert rows[0].picture_id == pic_id
            assert rows[0].score == 4

            # In-memory tracker knows this session is active
            assert any(sid == _SID for _tid, sid in server.auth._guest_sessions)
        finally:
            server.__exit__(None, None, None)


def test_a_share_scores_its_own_pictures_and_reads_only_those_sent(monkeypatch):
    """A visitor of a set, person or project link scores the pictures it shares
    and no other. Of a large share, only the pictures sent are looked up."""
    with tempfile.TemporaryDirectory() as tmp:
        server, owner_client, _ = _setup(tmp)
        try:
            shared = _import_picture(owner_client, (10, 20, 30))
            not_scored = _import_picture(owner_client, (40, 50, 60))
            outside = _import_picture(owner_client, (70, 80, 90))

            def seed(session):
                picture_set = PictureSet(name="Shared set")
                person = Character(name="Shared person")
                project = Project(name="Shared project")
                session.add_all([picture_set, person, project])
                session.flush()
                for pid in (shared, not_scored):
                    session.add(PictureSetMember(set_id=picture_set.id, picture_id=pid))
                    session.add(
                        Face(picture_id=pid, face_index=5, character_id=person.id)
                    )
                    session.add(
                        PictureProjectMember(project_id=project.id, picture_id=pid)
                    )
                session.commit()
                return {
                    "picture_set": picture_set.id,
                    "character": person.id,
                    "project": project.id,
                }

            shares = server.vault.db.run_task(seed)
            real_scope = guest_scores.fetch_scope_allowed_picture_ids
            looked_up = []

            def spy_scope(*args, **kwargs):
                looked_up.append(real_scope(*args, **kwargs))
                return looked_up[-1]

            monkeypatch.setattr(
                guest_scores, "fetch_scope_allowed_picture_ids", spy_scope
            )

            for kind, shared_id in shares.items():
                r = owner_client.post(
                    f"{API}/users/me/token",
                    json={
                        "description": kind,
                        "scope": "READ",
                        "resource_type": kind,
                        "resource_id": shared_id,
                    },
                )
                assert r.status_code == 200, r.text
                looked_up.clear()
                r = _read_client(server, r.json()["token"]).post(
                    f"{API}/pictures/guest-scores",
                    json={
                        "session_id": f"share-{kind}",
                        "set_cookie": False,
                        # The last is larger than any id SQLite can hold.
                        "scores": {str(shared): 4, str(outside): 5, str(2**70): 5},
                    },
                )
                assert r.status_code == 200, (kind, r.text)
                assert looked_up == [{shared}], kind

                def scored(session, sid=f"share-{kind}"):
                    rows = session.exec(
                        select(GuestScore).where(GuestScore.session_id == sid)
                    ).all()
                    return {row.picture_id: row.score for row in rows}

                assert server.vault.db.run_immediate_read_task(scored) == {shared: 4}, (
                    kind
                )
        finally:
            server.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# 8. Returning session - score upserted, last_active_at refreshed
# ---------------------------------------------------------------------------


def test_post_returning_session_upserts():
    with tempfile.TemporaryDirectory() as tmp:
        server, owner_client, read_token = _setup(tmp)
        try:
            pic_id = _import_picture(owner_client)
            rc = _read_client(server, read_token)

            # First submission
            r = rc.post(
                f"{API}/pictures/guest-scores",
                json={
                    "session_id": _SID,
                    "set_cookie": False,
                    "scores": {str(pic_id): 2},
                },
            )
            assert r.status_code == 200, r.text

            def get_last_active(session):
                return session.get(GuestSession, _SID).last_active_at

            t1 = server.vault.db.run_immediate_read_task(get_last_active)

            # Small sleep to ensure a measurable time difference
            time.sleep(0.05)

            # Second submission - change score
            r = rc.post(
                f"{API}/pictures/guest-scores",
                json={
                    "session_id": _SID,
                    "set_cookie": False,
                    "scores": {str(pic_id): 5},
                },
            )
            assert r.status_code == 200, r.text

            t2 = server.vault.db.run_immediate_read_task(get_last_active)

            # Score updated
            def get_score(session):
                row = session.exec(
                    select(GuestScore).where(
                        GuestScore.session_id == _SID,
                        GuestScore.picture_id == pic_id,
                    )
                ).first()
                return row.score if row else None

            assert server.vault.db.run_immediate_read_task(get_score) == 5

            # last_active_at moved forward
            assert t2 >= t1, "last_active_at should be >= initial value after returning"

            # Only one GuestSession row (no duplicate)
            def count_sessions(session):
                return len(session.exec(select(GuestSession)).all())

            assert server.vault.db.run_immediate_read_task(count_sessions) == 1
        finally:
            server.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# 9. GET after POST (cookie path) - scores returned
# ---------------------------------------------------------------------------


def test_get_returns_scores_after_post():
    with tempfile.TemporaryDirectory() as tmp:
        server, owner_client, read_token = _setup(tmp)
        try:
            pic_id = _import_picture(owner_client)
            # POST with set_cookie=True so a server-generated cookie_token is
            # stored in the DB.  The middleware resolves cookie_token → session_id,
            # so sending the raw session_id as the cookie no longer works.
            rc_no_cookie = _read_client(server, read_token)
            r = rc_no_cookie.post(
                f"{API}/pictures/guest-scores",
                json={
                    "session_id": _SID,
                    "set_cookie": True,
                    "scores": {str(pic_id): 3},
                },
            )
            assert r.status_code == 200, r.text
            # Capture the opaque cookie_token the server placed in the response.
            cookie_token = r.cookies.get("guest_session")
            assert cookie_token is not None, (
                "Expected guest_session cookie in POST response"
            )

            # GET with the server-issued cookie token.
            rc_with_cookie = _read_client(
                server, read_token, cookies={"guest_session": cookie_token}
            )
            r = rc_with_cookie.get(f"{API}/pictures/guest-scores")
            assert r.status_code == 200, r.text
            scores = r.json()["scores"]
            assert str(pic_id) in scores
            assert scores[str(pic_id)] == 3
        finally:
            server.__exit__(None, None, None)


def test_a_returning_guest_scores_into_the_session_their_cookie_names():
    """A new page's session_id does not cut a guest off from earlier scores.

    Another share link's guest in the same browser still scores into its own
    session.
    """
    with tempfile.TemporaryDirectory() as tmp:
        server, owner_client, read_token = _setup(tmp)
        try:
            first = _import_picture(owner_client)
            second = _import_picture(owner_client, color=(10, 200, 30))

            def score(token, cookie, session_id, picture_id, value):
                cookies = {"guest_session": cookie} if cookie else None
                r = _read_client(server, token, cookies=cookies).post(
                    f"{API}/pictures/guest-scores",
                    json={
                        "session_id": session_id,
                        "set_cookie": True,
                        "scores": {str(picture_id): value},
                    },
                )
                assert r.status_code == 200, r.text
                return r.cookies["guest_session"]

            def scores_of(token, cookie):
                reader = _read_client(server, token, cookies={"guest_session": cookie})
                return reader.get(f"{API}/pictures/guest-scores").json()["scores"]

            cookie = score(read_token, None, "visit-one", first, 3)
            score(read_token, cookie, "visit-two", second, 4)
            # The next score leaves before that answer is in, so it still
            # carries the cookie the browser came with.
            cookie = score(read_token, cookie, "visit-two", second, 5)
            both = {str(first): 3, str(second): 5}
            assert scores_of(read_token, cookie) == both

            r = owner_client.post(
                f"{API}/users/me/token",
                json={"description": "second link", "scope": "READ"},
            )
            assert r.status_code == 200, r.text
            other_token = r.json()["token"]
            other_cookie = score(other_token, cookie, "other-link", first, 1)
            assert scores_of(other_token, other_cookie) == {str(first): 1}
            assert scores_of(read_token, cookie) == both
        finally:
            server.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# 10. Cookie behaviour - set_cookie=True sets cookies; False does not
# ---------------------------------------------------------------------------


def test_cookies_set_when_requested():
    with tempfile.TemporaryDirectory() as tmp:
        server, _, read_token = _setup(tmp)
        try:
            rc = _read_client(server, read_token)
            r = rc.post(
                f"{API}/pictures/guest-scores",
                json={"session_id": _SID, "set_cookie": True, "scores": {}},
            )
            assert r.status_code == 200, r.text
            assert "guest_session" in r.cookies, "HttpOnly session cookie should be set"
            assert "guest_session_active" in r.cookies, "Sentinel cookie should be set"
            # Cookie value is the server-generated opaque token, not the session_id.
            assert r.cookies["guest_session"] != _SID
            assert len(r.cookies["guest_session"]) > 0
            assert r.cookies["guest_session_active"] == "1"
        finally:
            server.__exit__(None, None, None)


def test_cookies_not_set_when_declined():
    with tempfile.TemporaryDirectory() as tmp:
        server, _, read_token = _setup(tmp)
        try:
            rc = _read_client(server, read_token)
            r = rc.post(
                f"{API}/pictures/guest-scores",
                json={"session_id": _SID, "set_cookie": False, "scores": {}},
            )
            assert r.status_code == 200, r.text
            assert "guest_session" not in r.cookies, (
                "No cookie should be set when declined"
            )
            assert "guest_session_active" not in r.cookies
        finally:
            server.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# 11. Concurrent session limit - new session refused at cap
# ---------------------------------------------------------------------------


def test_concurrent_limit_refuses_new_session():
    with tempfile.TemporaryDirectory() as tmp:
        server, _, read_token = _setup(tmp, guest_max_concurrent_sessions=2)
        try:
            rc = _read_client(server, read_token)

            # Fill up to the cap
            for i in range(2):
                r = rc.post(
                    f"{API}/pictures/guest-scores",
                    json={
                        "session_id": f"session-cap-{i:04d}",
                        "set_cookie": False,
                        "scores": {},
                    },
                )
                assert r.status_code == 200, f"session {i} should be accepted: {r.text}"

            # One more new session should be refused
            r = rc.post(
                f"{API}/pictures/guest-scores",
                json={
                    "session_id": "session-new-over-limit",
                    "set_cookie": False,
                    "scores": {},
                },
            )
            assert r.status_code == 503, f"Expected 503, got {r.status_code}: {r.text}"
        finally:
            server.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# 12. Returning sessions not blocked by concurrent limit
# ---------------------------------------------------------------------------


def test_returning_session_bypasses_concurrent_limit():
    with tempfile.TemporaryDirectory() as tmp:
        server, _, read_token = _setup(tmp, guest_max_concurrent_sessions=1)
        try:
            rc = _read_client(server, read_token)

            # Create the one allowed session
            r = rc.post(
                f"{API}/pictures/guest-scores",
                json={"session_id": _SID, "set_cookie": False, "scores": {}},
            )
            assert r.status_code == 200, r.text

            # Returning request from the same session must not be blocked
            r = rc.post(
                f"{API}/pictures/guest-scores",
                json={"session_id": _SID, "set_cookie": False, "scores": {}},
            )
            assert r.status_code == 200, (
                f"Returning session should not be blocked at concurrent limit: {r.text}"
            )
        finally:
            server.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# 13. FIFO eviction - oldest session deleted when stored cap reached
# ---------------------------------------------------------------------------


def test_fifo_eviction_removes_oldest():
    with tempfile.TemporaryDirectory() as tmp:
        server, _, read_token = _setup(tmp, guest_max_stored_sessions=3)
        try:
            rc = _read_client(server, read_token)

            # Create 3 sessions to fill the cap
            for i in range(3):
                r = rc.post(
                    f"{API}/pictures/guest-scores",
                    json={
                        "session_id": f"eviction-session-{i:04d}",
                        "set_cookie": False,
                        "scores": {},
                    },
                )
                assert r.status_code == 200, f"setup session {i}: {r.text}"
                time.sleep(0.02)  # ensure distinct created_at ordering

            # Adding a 4th session should evict the oldest
            r = rc.post(
                f"{API}/pictures/guest-scores",
                json={
                    "session_id": "eviction-session-new",
                    "set_cookie": False,
                    "scores": {},
                },
            )
            assert r.status_code == 200, r.text

            def get_session_ids(session):
                return {
                    gs.session_id for gs in session.exec(select(GuestSession)).all()
                }

            ids = server.vault.db.run_immediate_read_task(get_session_ids)
            assert len(ids) == 3, f"Expected 3 sessions after eviction, got {len(ids)}"
            assert "eviction-session-0000" not in ids, (
                "Oldest session should have been evicted"
            )
            assert "eviction-session-new" in ids, "New session should be present"
        finally:
            server.__exit__(None, None, None)


def _second_read_token(owner_client) -> str:
    r = owner_client.post(
        f"{API}/users/me/token",
        json={"description": "other share link", "scope": "READ"},
    )
    assert r.status_code == 200, r.text
    return r.json()["token"]


def _post_session(rc, session_id: str):
    return rc.post(
        f"{API}/pictures/guest-scores",
        json={"session_id": session_id, "set_cookie": False, "scores": {}},
    )


def test_concurrent_limit_is_per_token():
    """A full share link refuses its own new guests, not another link's."""
    with tempfile.TemporaryDirectory() as tmp:
        server, owner_client, read_token = _setup(tmp, guest_max_concurrent_sessions=1)
        try:
            other_token = _second_read_token(owner_client)
            assert (
                _post_session(
                    _read_client(server, read_token), "cap-a-0001"
                ).status_code
                == 200
            )
            assert (
                _post_session(
                    _read_client(server, read_token), "cap-a-0002"
                ).status_code
                == 503
            )
            r = _post_session(_read_client(server, other_token), "cap-b-0001")
            assert r.status_code == 200, f"other link must not be refused: {r.text}"
        finally:
            server.__exit__(None, None, None)


def test_scoring_waits_for_the_vault_off_the_event_loop(monkeypatch):
    """The guest's write waits its turn on the database writer, and the share
    token's scope may be read from the vault first. Neither wait may hold the
    event loop, which serves every other request meanwhile."""
    with tempfile.TemporaryDirectory() as tmp:
        server, _, read_token = _setup(tmp)
        try:
            on_loop = {}

            def spy(owner, name):
                real = getattr(owner, name)

                def _call(*args, **kwargs):
                    try:
                        asyncio.get_running_loop()
                        on_loop[name] = True
                    except RuntimeError:
                        on_loop.setdefault(name, False)
                    return real(*args, **kwargs)

                monkeypatch.setattr(owner, name, _call)

            spy(guest_scores, "fetch_scope_allowed_picture_ids")
            spy(server.vault.db, "run_task")
            r = _post_session(_read_client(server, read_token), "off-loop-0001")
            assert r.status_code == 200, r.text
            assert on_loop == {
                "fetch_scope_allowed_picture_ids": False,
                "run_task": False,
            }
        finally:
            server.__exit__(None, None, None)


def test_concurrent_new_guests_cannot_both_take_the_last_place(monkeypatch):
    """Two new guests arriving together on one event loop: the second must see
    the first counted against the cap, even when the first has finished its
    write but not yet returned. The scope check below holds the first guest
    until the second has arrived, so that their writes overlap. The recorder
    holds the first guest after its write until the second has been counted.
    Each waits a second at most, for code where the second cannot come."""
    with tempfile.TemporaryDirectory() as tmp:
        server, _, read_token = _setup(tmp, guest_max_concurrent_sessions=1)
        try:
            auth = server.auth
            real_count = auth.count_active_guest_sessions
            real_record = auth.record_guest_activity
            real_scope = guest_scores.fetch_scope_allowed_picture_ids
            arrived = []
            second_arrived = threading.Event()
            counted = []
            second_counted = threading.Event()

            def spy_scope(*args, **kwargs):
                arrived.append(args)
                if len(arrived) == 2:
                    second_arrived.set()
                second_arrived.wait(timeout=1.0)
                return real_scope(*args, **kwargs)

            def spy_count(token_public_id):
                counted.append(token_public_id)
                if len(counted) == 2:
                    second_counted.set()
                return real_count(token_public_id)

            def spy_record(session_id, token_public_id):
                second_counted.wait(timeout=1.0)
                real_record(session_id, token_public_id)

            monkeypatch.setattr(
                guest_scores, "fetch_scope_allowed_picture_ids", spy_scope
            )
            auth.count_active_guest_sessions = spy_count
            auth.record_guest_activity = spy_record

            async def both():
                transport = httpx.ASGITransport(app=server.api)
                async with httpx.AsyncClient(
                    transport=transport,
                    base_url="http://testserver",
                    headers={"Authorization": f"Bearer {read_token}"},
                ) as client:
                    return await asyncio.gather(
                        *(
                            client.post(
                                f"{API}/pictures/guest-scores",
                                json={"session_id": sid, "scores": {}},
                            )
                            for sid in ("race-0001", "race-0002")
                        )
                    )

            statuses = sorted(r.status_code for r in asyncio.run(both()))
            assert statuses == [200, 503], statuses
        finally:
            server.__exit__(None, None, None)


def test_fifo_eviction_is_per_token():
    """Filling one share link's stored cap never deletes another link's sessions."""
    with tempfile.TemporaryDirectory() as tmp:
        server, owner_client, read_token = _setup(tmp, guest_max_stored_sessions=2)
        try:
            other_token = _second_read_token(owner_client)
            rc_a = _read_client(server, read_token)
            rc_b = _read_client(server, other_token)
            assert _post_session(rc_b, "evict-b-0000").status_code == 200
            assert _post_session(rc_a, "evict-a-0000").status_code == 200
            time.sleep(0.02)
            assert _post_session(rc_a, "evict-a-0001").status_code == 200
            time.sleep(0.02)
            # Link A is at its cap of 2: its oldest session is the victim.
            assert _post_session(rc_a, "evict-a-0002").status_code == 200

            def get_session_ids(session):
                return {
                    gs.session_id for gs in session.exec(select(GuestSession)).all()
                }

            ids = server.vault.db.run_immediate_read_task(get_session_ids)
            assert "evict-b-0000" in ids, "other link's session was evicted"
            assert "evict-a-0000" not in ids, "own oldest session should be evicted"
            assert {"evict-a-0001", "evict-a-0002"} <= ids
        finally:
            server.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# 14 & 15. SCORE sort uses COALESCE(guest_score, picture.score)
# ---------------------------------------------------------------------------


def test_score_sort_uses_guest_scores():
    """Pictures should be ordered by guest score (with picture.score as fallback)."""
    with tempfile.TemporaryDirectory() as tmp:
        server, owner_client, read_token = _setup(tmp)
        try:
            # Upload two pictures. They must differ in content - identical bytes
            # are rejected by import as duplicates and would leave only one row.
            png_a = _make_png_bytes(color=(200, 100, 50))
            png_b = _make_png_bytes(color=(50, 100, 200))
            resp = owner_client.post(
                f"{API}/pictures/import",
                files=[
                    ("file", ("a.png", png_a, "image/png")),
                    ("file", ("b.png", png_b, "image/png")),
                ],
            )
            assert resp.status_code == 200, resp.text
            task_id = resp.json()["task_id"]
            for _ in range(50):
                s = owner_client.get(
                    f"{API}/pictures/import/status", params={"task_id": task_id}
                )
                if s.json().get("status") in ("completed", "failed"):
                    break
                time.sleep(0.1)

            pics = owner_client.get(f"{API}/pictures").json()
            assert len(pics) >= 2
            id_a, id_b = pics[0]["id"], pics[1]["id"]

            # Set owner scores: A=1, B=5
            owner_client.post(
                f"{API}/pictures/apply-scores",
                json={"scores": {str(id_a): 1, str(id_b): 5}, "only_unscored": False},
            )

            # Guest scores: A=5, B=1 (reversed from owner).
            # Use set_cookie=True so a cookie_token is stored in the DB;
            # the middleware resolves cookie_token → session_id for the GET.
            rc_post = _read_client(server, read_token)
            r = rc_post.post(
                f"{API}/pictures/guest-scores",
                json={
                    "session_id": _SID,
                    "set_cookie": True,
                    "scores": {str(id_a): 5, str(id_b): 1},
                },
            )
            assert r.status_code == 200, r.text
            cookie_token = r.cookies.get("guest_session")
            assert cookie_token is not None
            rc = _read_client(
                server, read_token, cookies={"guest_session": cookie_token}
            )

            # Fetch sorted by SCORE descending using the guest session cookie
            r = rc.get(
                f"{API}/pictures",
                params={"sort": "SCORE", "descending": "true"},
            )
            assert r.status_code == 200, r.text
            returned_ids = [p["id"] for p in r.json()]

            # A should come first (guest score 5 > guest score 1 for B)
            assert returned_ids.index(id_a) < returned_ids.index(id_b), (
                f"Expected A (guest score 5) before B (guest score 1); got order {returned_ids}"
            )
        finally:
            server.__exit__(None, None, None)


def test_score_sort_fallback_to_picture_score():
    """Pictures without a guest score should fall back to picture.score."""
    with tempfile.TemporaryDirectory() as tmp:
        server, owner_client, read_token = _setup(tmp)
        try:
            # Distinct content per file - see the note on _make_png_bytes.
            png_x = _make_png_bytes(color=(200, 100, 50))
            png_y = _make_png_bytes(color=(50, 100, 200))
            resp = owner_client.post(
                f"{API}/pictures/import",
                files=[
                    ("file", ("x.png", png_x, "image/png")),
                    ("file", ("y.png", png_y, "image/png")),
                ],
            )
            assert resp.status_code == 200, resp.text
            task_id = resp.json()["task_id"]
            for _ in range(50):
                s = owner_client.get(
                    f"{API}/pictures/import/status", params={"task_id": task_id}
                )
                if s.json().get("status") in ("completed", "failed"):
                    break
                time.sleep(0.1)

            pics = owner_client.get(f"{API}/pictures").json()
            assert len(pics) >= 2
            id_x, id_y = pics[0]["id"], pics[1]["id"]

            # Owner scores: X=1, Y=5 - no guest scores set
            owner_client.post(
                f"{API}/pictures/apply-scores",
                json={"scores": {str(id_x): 1, str(id_y): 5}, "only_unscored": False},
            )

            # Guest has no scores → fallback to picture.score.
            # Use set_cookie=True so the session is resolvable via cookie_token.
            rc_post = _read_client(server, read_token)
            r = rc_post.post(
                f"{API}/pictures/guest-scores",
                json={"session_id": _SID, "set_cookie": True, "scores": {}},
            )
            assert r.status_code == 200, r.text
            cookie_token = r.cookies.get("guest_session")
            assert cookie_token is not None
            rc = _read_client(
                server, read_token, cookies={"guest_session": cookie_token}
            )

            r = rc.get(
                f"{API}/pictures",
                params={"sort": "SCORE", "descending": "true"},
            )
            assert r.status_code == 200, r.text
            returned_ids = [p["id"] for p in r.json()]

            # Y (picture.score=5) should come before X (picture.score=1)
            assert returned_ids.index(id_y) < returned_ids.index(id_x), (
                f"Expected Y (score 5) before X (score 1) via fallback; got {returned_ids}"
            )
        finally:
            server.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# 16. AuthService in-memory guest session tracking
# ---------------------------------------------------------------------------


class TestAuthServiceGuestTracking:
    """Unit tests for the in-memory guest session tracker on AuthService."""

    def _make_auth(self):
        """Return a minimal AuthService instance (no real DB needed)."""
        db_mock = MagicMock()
        return AuthService(
            db=db_mock,
            server_config={},
            server_config_path="/dev/null",
            logger=MagicMock(),
        )

    def test_count_is_scoped_to_one_token(self):
        auth = self._make_auth()
        auth.record_guest_activity("sid-1", "tok-a")
        auth.record_guest_activity("sid-2", "tok-b")
        assert auth.count_active_guest_sessions("tok-a") == 1
        assert auth.count_active_guest_sessions("tok-b") == 1
        assert auth.count_active_guest_sessions("tok-c") == 0

    def test_initial_count_is_zero(self):
        auth = self._make_auth()
        assert auth.count_active_guest_sessions("tok-a") == 0

    def test_record_activity_increments_count(self):
        auth = self._make_auth()
        auth.record_guest_activity("sid-1", "tok-a")
        assert auth.count_active_guest_sessions("tok-a") == 1

    def test_multiple_sessions_counted(self):
        auth = self._make_auth()
        auth.record_guest_activity("sid-1", "tok-a")
        auth.record_guest_activity("sid-2", "tok-a")
        auth.record_guest_activity("sid-3", "tok-a")
        assert auth.count_active_guest_sessions("tok-a") == 3

    def test_same_session_recorded_twice_counts_once(self):
        auth = self._make_auth()
        auth.record_guest_activity("sid-1", "tok-a")
        auth.record_guest_activity("sid-1", "tok-a")
        assert auth.count_active_guest_sessions("tok-a") == 1

    def test_expired_session_not_counted(self):
        auth = self._make_auth()
        # Manually inject a stale timestamp
        stale_ts = time.time() - auth._GUEST_SESSION_ACTIVE_TTL - 1
        with auth._guest_sessions_lock:
            auth._guest_sessions[("tok-a", "stale-sid")] = stale_ts
        assert auth.count_active_guest_sessions("tok-a") == 0

    def test_mix_of_active_and_expired(self):
        auth = self._make_auth()
        stale_ts = time.time() - auth._GUEST_SESSION_ACTIVE_TTL - 1
        with auth._guest_sessions_lock:
            auth._guest_sessions[("tok-a", "stale")] = stale_ts
        auth.record_guest_activity("fresh", "tok-a")
        assert auth.count_active_guest_sessions("tok-a") == 1

    def test_a_suspend_counts_as_time_away(self, monkeypatch):
        """A machine suspended for two hours: the monotonic clock stood still
        but the guest has been away for two hours, so it is no longer active."""
        auth = self._make_auth()
        auth.record_guest_activity("sid-1", "tok-a")
        resumed_at = time.time() + 2 * 3600
        monkeypatch.setattr(time, "time", lambda: resumed_at)
        assert auth.count_active_guest_sessions("tok-a") == 0

    def test_a_guest_seen_59_minutes_ago_still_counts(self, monkeypatch):
        auth = self._make_auth()
        auth.record_guest_activity("sid-1", "tok-a")
        later = time.time() + 59 * 60
        monkeypatch.setattr(time, "time", lambda: later)
        assert auth.count_active_guest_sessions("tok-a") == 1

    def test_a_guest_seen_before_the_clock_steps_back_still_counts(self, monkeypatch):
        """A wall clock set back two hours leaves the guest's stamp ahead of
        now. The guest was just active, so it still counts."""
        auth = self._make_auth()
        auth.record_guest_activity("sid-1", "tok-a")
        stepped_back = time.time() - 2 * 3600
        monkeypatch.setattr(time, "time", lambda: stepped_back)
        assert auth.count_active_guest_sessions("tok-a") == 1
