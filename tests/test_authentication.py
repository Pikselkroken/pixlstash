import ipaddress
import logging
import sqlite3
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from http.cookiejar import DefaultCookiePolicy
from types import SimpleNamespace

import pytest
from fastapi import HTTPException, Request
from fastapi.testclient import TestClient
from sqlalchemy import event

from pixlstash import auth as auth_module
from pixlstash.auth import _MAX_LOGIN_SOURCES
from pixlstash.server import Server
from tests.network_vectors import LAN_IPV4, PRIVATE_172_IPV4
from tests.utils import (
    backdate_token_expiry,
    ensure_share_target,
    reset_owner_auth,
)

API_PREFIX = "/api/v1"


@pytest.fixture(scope="module")
def server():
    """Shared Server instance for all auth tests in this module.

    Building a Server (DB migrations, vault start-up, FastAPI route
    registration, etc.) takes a couple of seconds, so we pay that cost once
    per module and reset auth state between tests with the ``reset_auth``
    fixture instead of re-instantiating the Server.
    """
    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = f"{temp_dir}/server-config.json"
        with Server(server_config_path) as srv:
            yield srv


@pytest.fixture(autouse=True)
def reset_auth(server):
    """Clear stored user credentials and tokens before each test.

    Each test in this module starts from a clean auth state: no user row,
    no tokens and no cached/active sessions. This mirrors the behaviour of
    the original per-test ``with Server(...)`` blocks where every test got
    a fresh database.
    """

    reset_owner_auth(server)

    yield


def test_authentication_without_login(server):
    """Test accessing a protected endpoint without logging in."""
    client = TestClient(server.api)

    # Access without a session cookie
    response = client.get("/protected")
    assert response.status_code == 401
    assert response.json()["detail"] == "Not authenticated"


def test_authentication_with_password_setup(server):
    """Test setting up the password on first login."""
    client = TestClient(server.api)

    # First login to set the password
    response = client.post(
        f"{API_PREFIX}/login",
        json={"username": "testuser", "password": "testpassword"},
    )
    assert response.status_code == 200
    assert response.json()["message"] == "Username and password set successfully."


def test_authentication_with_valid_password(server):
    """Test logging in with the correct password after setup."""
    with TestClient(server.api) as client1:
        # First login to set the password
        response = client1.post(
            f"{API_PREFIX}/login",
            json={"username": "testuser", "password": "testpassword"},
        )
        assert response.status_code == 200
        assert response.json()["message"] == "Username and password set successfully."

    with TestClient(server.api) as client2:
        # Login with the correct password
        response = client2.post(
            f"{API_PREFIX}/login",
            json={"username": "testuser", "password": "testpassword"},
        )
        assert response.status_code == 200
        assert response.json()["message"] == "Login successful."

        # Access a protected endpoint
        response = client2.get(f"{API_PREFIX}/protected")
        assert response.status_code == 200
        assert response.json()["message"] == "You are authenticated!"


def test_authentication_with_invalid_password(server):
    """Test logging in with an incorrect password."""
    with TestClient(server.api) as client1:
        # First login to set the password
        response = client1.post(
            f"{API_PREFIX}/login",
            json={"username": "testuser", "password": "testpassword"},
        )
        assert response.status_code == 200
        assert response.json()["message"] == "Username and password set successfully."

    with TestClient(server.api) as client2:
        # Attempt login with an incorrect password
        response = client2.post(
            f"{API_PREFIX}/login",
            json={"username": "testuser", "password": "wrongpassword"},
        )
        assert response.status_code == 401
        assert response.json()["detail"] == "Invalid password"

        # Access a protected endpoint
        response = client2.get(f"{API_PREFIX}/protected")
        assert response.status_code == 401
        assert response.json()["detail"] == "Not authenticated"


def test_authentication_with_token_login(server):
    """Test creating a token and logging in with it."""
    with TestClient(server.api) as client1:
        # First login to set the password
        response = client1.post(
            f"{API_PREFIX}/login",
            json={"username": "testuser", "password": "testpassword"},
        )
        assert response.status_code == 200
        assert response.json()["message"] == "Username and password set successfully."

        # Create a token
        response = client1.post(
            f"{API_PREFIX}/users/me/token", json={"description": "Test token"}
        )
        assert response.status_code == 200
        token = response.json().get("token")
        assert token

    with TestClient(server.api) as client2:
        # Login with token
        response = client2.post(f"{API_PREFIX}/login", json={"token": token})
        assert response.status_code == 200
        assert response.json()["message"] == "Login successful."

        # Access a protected endpoint
        response = client2.get(f"{API_PREFIX}/protected")
        assert response.status_code == 200
        assert response.json()["message"] == "You are authenticated!"

    with TestClient(server.api) as client3:
        # Login with wrong token
        response = client3.post(f"{API_PREFIX}/login", json={"token": "bad-token"})
        assert response.status_code == 401
        assert response.json()["detail"] == "Invalid token"


# --- Which credentials may be exchanged for a session -----------------------
#
# Signing in requires a credential with full, unscoped owner authority: an
# unexpired ALL-scope token with no resource restriction. These tests pin both
# directions: narrower and expired credentials are refused, and a genuine owner
# token still works.


def _claim_owner(client) -> None:
    """Claim the empty owner account so token endpoints become reachable."""
    response = client.post(
        f"{API_PREFIX}/login",
        json={"username": "testuser", "password": "testpassword"},
    )
    assert response.status_code == 200


def _change_password(client, current: str, new: str) -> None:
    """Change the owner's password through the API."""
    response = client.post(
        f"{API_PREFIX}/users/me/auth",
        json={"current_password": current, "new_password": new},
    )
    assert response.status_code == 200, response.text


def _create_token(client, **payload) -> dict:
    """Create a token via the owner API and return the response body."""
    response = client.post(f"{API_PREFIX}/users/me/token", json=payload)
    assert response.status_code == 200, response.text
    return response.json()


def _assert_login_refused(server, token: str) -> None:
    """A /login with *token* is refused, and hands out no working session."""
    with TestClient(server.api) as client:
        response = client.post(f"{API_PREFIX}/login", json={"token": token})
        assert response.status_code == 401, response.text
        # Same body as an unrecognised token, so the response does not
        # distinguish "unknown token" from "not an owner token".
        assert response.json()["detail"] == "Invalid token"
        assert "set-cookie" not in response.headers
        assert client.get(f"{API_PREFIX}/protected").status_code == 401


def test_a_token_is_expired_at_exactly_its_expiry_moment():
    """The expiry comparison is inclusive, so the boundary itself is expired.

    The two checks this rule replaced disagreed here, one accepting and one
    rejecting an ``expires_at`` equal to the moment of the check. Pin the
    stricter reading so the boundary cannot drift back.
    """
    moment = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    at_expiry = SimpleNamespace(expires_at=moment)
    assert auth_module.is_token_expired(at_expiry, moment) is True
    assert (
        auth_module.is_token_expired(at_expiry, moment - timedelta(microseconds=1))
        is False
    )
    assert (
        auth_module.is_token_expired(SimpleNamespace(expires_at=None), moment) is False
    )


def test_login_refuses_a_read_scoped_token(server):
    """A READ token is narrower than a session and cannot be exchanged for one."""
    with TestClient(server.api) as owner:
        _claim_owner(owner)
        created = _create_token(owner, description="read", scope="READ")
    _assert_login_refused(server, created["token"])


def test_login_refuses_a_resource_scoped_token(server):
    """A token restricted to one resource cannot be exchanged for a session."""
    with TestClient(server.api) as owner:
        _claim_owner(owner)
        ensure_share_target(server, "picture_set", 1)
        created = _create_token(
            owner,
            description="one set",
            scope="READ",
            resource_type="picture_set",
            resource_id=1,
        )
    assert created["resource_type"] == "picture_set"
    _assert_login_refused(server, created["token"])


def test_login_refuses_an_expired_token(server):
    """A token past its expiry cannot be exchanged for a session."""
    with TestClient(server.api) as owner:
        _claim_owner(owner)
        created = _create_token(
            owner,
            description="expired",
            scope="ALL",
            expires_at=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        )
    backdate_token_expiry(
        server, created["token_id"], datetime(2020, 1, 1, 12, tzinfo=timezone.utc)
    )
    _assert_login_refused(server, created["token"])


def test_a_wrong_token_login_runs_no_bcrypt_check(server, monkeypatch):
    """An unknown token is ruled out by its prefix, not by hashing every row."""
    with TestClient(server.api) as owner:
        _claim_owner(owner)
        for n in range(3):
            _create_token(owner, description=f"owner {n}", scope="ALL")

    verifies = []
    real_verify = auth_module.bcrypt.verify

    def counting_verify(secret, hashed):
        verifies.append(hashed)
        return real_verify(secret, hashed)

    monkeypatch.setattr(auth_module.bcrypt, "verify", counting_verify)
    _assert_login_refused(server, "test-not-a-minted-token")
    assert verifies == []


# --- The expiry a new token may be given -------------------------------------


@pytest.mark.parametrize(
    "expires_at",
    [
        "2020-01-01T12:00:00",
        "2020-01-01",
        # A minute ago, in an offset the server converts.
        "minute_ago",
    ],
)
def test_creating_a_token_refuses_an_expiry_in_the_past(server, expires_at):
    """The API holds a client to what the dialogs offer: no expiry already past."""
    if expires_at == "minute_ago":
        expires_at = (
            (datetime.now(timezone.utc) - timedelta(minutes=1))
            .astimezone(timezone(timedelta(hours=5)))
            .isoformat()
        )
    with TestClient(server.api) as owner:
        _claim_owner(owner)
        response = owner.post(
            f"{API_PREFIX}/users/me/token",
            json={"description": "past", "scope": "ALL", "expires_at": expires_at},
        )
        assert response.status_code == 400, response.text
        assert response.json()["detail"] == "The expiry date must be in the future."
        assert owner.get(f"{API_PREFIX}/users/me/token").json() == []


@pytest.mark.parametrize("days", [369, 400, 365 * 100])
def test_creating_a_token_refuses_an_expiry_more_than_a_year_ahead(server, days):
    """Nor an expiry further ahead than the dialogs' one year."""
    expires_at = (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()
    with TestClient(server.api) as owner:
        _claim_owner(owner)
        for scope, restriction in (
            ("ALL", {}),
            ("READ", {"resource_type": "picture_set", "resource_id": 1}),
        ):
            if restriction:
                ensure_share_target(server, "picture_set", 1)
            response = owner.post(
                f"{API_PREFIX}/users/me/token",
                json={
                    "description": "too far",
                    "scope": scope,
                    "expires_at": expires_at,
                    **restriction,
                },
            )
            assert response.status_code == 400, response.text
            assert (
                response.json()["detail"]
                == "The expiry date cannot be more than a year from now."
            )
        assert owner.get(f"{API_PREFIX}/users/me/token").json() == []


def _furthest_dialog_date(now: datetime) -> str:
    """The last date the dialogs offer, for a browser at UTC+14 at *now*.

    The furthest ahead of UTC a browser can be, so its "same date next year"
    is the latest the server must take.
    """
    local = (now + timedelta(hours=14)).date()
    try:
        return local.replace(year=local.year + 1).isoformat()
    except ValueError:
        return local.replace(year=local.year + 1, month=3, day=1).isoformat()


@pytest.mark.parametrize(
    "expires_at",
    ["in_an_hour", "today", "furthest_dialog_date", "none"],
)
def test_creating_a_token_accepts_an_expiry_the_dialogs_offer(server, expires_at):
    """Every expiry the dialogs can send is still taken, and no expiry at all."""
    now = datetime.now(timezone.utc)
    value = {
        "in_an_hour": (now + timedelta(hours=1)).isoformat(),
        "today": now.date().isoformat(),
        "furthest_dialog_date": _furthest_dialog_date(now),
        "none": None,
    }[expires_at]
    with TestClient(server.api) as owner:
        _claim_owner(owner)
        created = _create_token(
            owner, description="fine", scope="ALL", expires_at=value
        )
    if value is None:
        assert created["expires_at"] is None
    else:
        assert created["expires_at"] is not None
    with TestClient(server.api) as client:
        response = client.post(f"{API_PREFIX}/login", json={"token": created["token"]})
        assert response.status_code == 200, response.text


def test_creating_a_token_takes_the_latest_expiry_and_refuses_one_second_more(
    server,
):
    """The upper limit is exact: its last second is taken, the next refused."""
    latest = auth_module.latest_token_expiry(datetime.now(timezone.utc))
    with TestClient(server.api) as owner:
        _claim_owner(owner)
        created = _create_token(
            owner, description="edge", scope="ALL", expires_at=latest.isoformat()
        )
        assert datetime.fromisoformat(created["expires_at"]) == latest
        response = owner.post(
            f"{API_PREFIX}/users/me/token",
            json={
                "description": "past the edge",
                "scope": "ALL",
                "expires_at": (latest + timedelta(seconds=1)).isoformat(),
            },
        )
        assert response.status_code == 400, response.text


@pytest.mark.parametrize(
    ("now", "latest"),
    [
        (
            datetime(2026, 12, 23, 10, tzinfo=timezone.utc),
            datetime(2027, 12, 24, 23, 59, 59, tzinfo=timezone.utc),
        ),
        # From 29 February the browser's same date next year is 1 March.
        (
            datetime(2028, 2, 29, 10, tzinfo=timezone.utc),
            datetime(2029, 3, 2, 23, 59, 59, tzinfo=timezone.utc),
        ),
        # A time in another offset is read on its UTC date.
        (
            datetime(2026, 12, 31, 23, tzinfo=timezone(timedelta(hours=-5))),
            datetime(2028, 1, 2, 23, 59, 59, tzinfo=timezone.utc),
        ),
    ],
)
def test_latest_token_expiry(now, latest):
    assert auth_module.latest_token_expiry(now) == latest


def test_login_accepts_an_unscoped_owner_token(server):
    """An unexpired, unrestricted owner token still logs in (no over-blocking)."""
    with TestClient(server.api) as owner:
        _claim_owner(owner)
        created = _create_token(owner, description="owner", scope="ALL")

    with TestClient(server.api) as client:
        response = client.post(f"{API_PREFIX}/login", json={"token": created["token"]})
        assert response.status_code == 200
        assert response.json()["message"] == "Login successful."
        assert client.get(f"{API_PREFIX}/protected").status_code == 200
        # The session really is owner-level: an owner-only endpoint answers.
        assert client.get(f"{API_PREFIX}/users/me/token").status_code == 200


# --- A session does not outlive the token that created it -------------------


def test_deleting_a_token_ends_the_session_it_created(server):
    """Removing a token also ends any session that was created from it."""
    with TestClient(server.api) as owner:
        _claim_owner(owner)
        created = _create_token(owner, description="owner", scope="ALL")

        with TestClient(server.api) as client:
            response = client.post(
                f"{API_PREFIX}/login", json={"token": created["token"]}
            )
            assert response.status_code == 200
            assert client.get(f"{API_PREFIX}/protected").status_code == 200

            # Remove the token from a separate, password-authenticated session.
            deleted = owner.delete(f"{API_PREFIX}/users/me/token/{created['token_id']}")
            assert deleted.status_code == 200

            # The next request on the already-issued session is refused.
            assert client.get(f"{API_PREFIX}/protected").status_code == 401


def test_deleting_a_token_leaves_unrelated_sessions_alone(server):
    """Only the removed token's own sessions end; other sessions keep working."""
    with TestClient(server.api) as owner:
        _claim_owner(owner)
        doomed = _create_token(owner, description="doomed", scope="ALL")
        kept = _create_token(owner, description="kept", scope="ALL")

        with (
            TestClient(server.api) as doomed_client,
            TestClient(server.api) as kept_client,
        ):
            assert (
                doomed_client.post(
                    f"{API_PREFIX}/login", json={"token": doomed["token"]}
                ).status_code
                == 200
            )
            assert (
                kept_client.post(
                    f"{API_PREFIX}/login", json={"token": kept["token"]}
                ).status_code
                == 200
            )

            deleted = owner.delete(f"{API_PREFIX}/users/me/token/{doomed['token_id']}")
            assert deleted.status_code == 200

            assert doomed_client.get(f"{API_PREFIX}/protected").status_code == 401
            # The other token's session and the password session are untouched.
            assert kept_client.get(f"{API_PREFIX}/protected").status_code == 200
            assert owner.get(f"{API_PREFIX}/protected").status_code == 200


def test_revoking_resource_tokens_leaves_unrelated_sessions_alone(server):
    """Revoking a resource's share tokens does not end other sessions."""
    with TestClient(server.api) as owner:
        _claim_owner(owner)
        ensure_share_target(server, "picture_set", 7)
        _create_token(
            owner,
            description="shared set",
            scope="READ",
            resource_type="picture_set",
            resource_id=7,
        )
        kept = _create_token(owner, description="kept", scope="ALL")

        with TestClient(server.api) as kept_client:
            assert (
                kept_client.post(
                    f"{API_PREFIX}/login", json={"token": kept["token"]}
                ).status_code
                == 200
            )

            revoked = owner.delete(
                f"{API_PREFIX}/users/me/tokens/by-resource",
                params={"resource_type": "picture_set", "resource_id": 7},
            )
            assert revoked.status_code == 200
            assert revoked.json()["deleted_count"] == 1

            assert kept_client.get(f"{API_PREFIX}/protected").status_code == 200
            assert owner.get(f"{API_PREFIX}/protected").status_code == 200


def test_a_token_removed_mid_login_leaves_no_usable_session(server, monkeypatch):
    """A removal that lands inside the sign-in window still ends the session.

    Matching a token costs a bcrypt call per candidate row plus a database
    round trip, so a removal can land between the read that matched the token
    and the moment the session is registered, which is before the removal's
    sweep has a session to find. This test pins that interleaving exactly: the
    removal is fired from inside the verification step, so it completes before
    the login registers anything.
    """
    with TestClient(server.api) as owner:
        _claim_owner(owner)
        created = _create_token(owner, description="removed mid-login", scope="ALL")
        token_id = created["token_id"]

        real_verify = auth_module.bcrypt.verify
        revoked_during_login = []

        def verify_then_remove(secret, hashed):
            matched = real_verify(secret, hashed)
            # Fire once, on the match, so the removal lands after the token
            # rows have been read and before the session is registered. The
            # owner client authenticates with a password session cookie, so
            # this call does not re-enter bcrypt verification.
            if matched and not revoked_during_login:
                revoked_during_login.append(token_id)
                deleted = owner.delete(f"{API_PREFIX}/users/me/token/{token_id}")
                assert deleted.status_code == 200
            return matched

        monkeypatch.setattr(auth_module.bcrypt, "verify", verify_then_remove)

        with TestClient(server.api) as racer:
            response = racer.post(
                f"{API_PREFIX}/login", json={"token": created["token"]}
            )
            assert revoked_during_login, (
                "the removal did not land inside the sign-in window, so this "
                "test is not exercising what it claims to"
            )
            assert response.status_code == 401, response.text
            assert response.json()["detail"] == "Invalid token"
            assert "set-cookie" not in response.headers
            assert racer.get(f"{API_PREFIX}/protected").status_code == 401

    # No session is left pointing at a token that no removal path could reach
    # again. (The owner's own password session is still live and is correctly
    # not linked to any token.)
    assert server.auth._sessions_by_token_public_id == {}
    assert server.auth._token_public_id_by_session == {}


@pytest.mark.parametrize("ending", ["changed", "removed"])
def test_a_password_replaced_mid_login_leaves_no_usable_session(
    server, monkeypatch, ending
):
    """A password changed or removed during the sign-in window ends the session.

    The password twin of the token test above. The change lands right before
    the login registers its session: too early to find that session and end
    it, and too late for any check made earlier in the sign-in to see it.
    """
    with TestClient(server.api) as owner:
        _claim_owner(owner)

        real_register = server.auth._register_session
        fired = []

        def replace_then_register(*args, **kwargs):
            fired.append(ending)
            if ending == "changed":
                _change_password(owner, "testpassword", "example-new-pw")
            else:
                server.auth.remove_password_hash()
            real_register(*args, **kwargs)

        monkeypatch.setattr(server.auth, "_register_session", replace_then_register)

        with TestClient(server.api) as racer:
            response = racer.post(
                f"{API_PREFIX}/login",
                json={"username": "testuser", "password": "testpassword"},
            )
            assert fired, (
                "the change did not land inside the sign-in window, so this "
                "test is not exercising what it claims to"
            )
            assert response.status_code == 401, response.text
            assert response.json()["detail"] == "Invalid password"
            assert "session_id" not in response.cookies
            assert racer.get(f"{API_PREFIX}/protected").status_code == 401

    assert server.auth.active_session_ids == {}


def test_the_new_password_signs_in_right_after_a_change(server):
    """The current password signs in before and after a change, the old one not."""
    with TestClient(server.api) as owner, TestClient(server.api) as client:
        _claim_owner(owner)

        def sign_in(password):
            answer = client.post(
                f"{API_PREFIX}/login",
                json={"username": "testuser", "password": password},
            )
            return answer.status_code

        assert sign_in("testpassword") == 200
        assert client.get(f"{API_PREFIX}/protected").status_code == 200

        _change_password(owner, "testpassword", "example-new-pw")
        assert client.get(f"{API_PREFIX}/protected").status_code == 401
        assert sign_in("testpassword") == 401
        assert sign_in("example-new-pw") == 200
        assert client.get(f"{API_PREFIX}/protected").status_code == 200


# --- A removed token stops authenticating straight away ---------------------
#
# Verified tokens are cached for five minutes so bcrypt does not run on every
# request. Removal empties that cache, but a lookup already in flight has
# already read the row and is about to write it back. These tests pin that a
# removal which lands mid-lookup still takes effect on the next request.


def _remove_token_during_verification(monkeypatch, owner, token_id):
    """Make the next successful bcrypt match fire a removal of *token_id*.

    Places the removal inside the lookup window: after the row has been read
    and matched, before the result is cached.
    """
    real_verify = auth_module.bcrypt.verify
    removed = []

    def verify_then_remove(secret, hashed):
        matched = real_verify(secret, hashed)
        # The owner client authenticates with a password session cookie, so
        # this call does not re-enter bcrypt verification.
        if matched and not removed:
            removed.append(token_id)
            deleted = owner.delete(f"{API_PREFIX}/users/me/token/{token_id}")
            assert deleted.status_code == 200
        return matched

    monkeypatch.setattr(auth_module.bcrypt, "verify", verify_then_remove)
    return removed


def test_a_token_removed_mid_lookup_stops_working_on_the_next_request(
    server, monkeypatch
):
    """A removal landing inside a lookup is not undone by that lookup's caching."""
    with TestClient(server.api) as owner:
        _claim_owner(owner)
        created = _create_token(owner, description="removed mid-lookup", scope="ALL")
        headers = {"Authorization": f"Bearer {created['token']}"}

        removed = _remove_token_during_verification(
            monkeypatch, owner, created["token_id"]
        )

        with TestClient(server.api) as client:
            # The request that races the removal may still be served; it had
            # already matched the token before the removal committed.
            client.get(f"{API_PREFIX}/protected", headers=headers)
            assert removed, (
                "the removal did not land inside the lookup window, so this "
                "test is not exercising what it claims to"
            )

            # The next request must not be served from a cache entry written
            # after the removal.
            assert (
                client.get(f"{API_PREFIX}/protected", headers=headers).status_code
                == 401
            )


def test_a_token_removed_mid_lookup_cannot_mint_a_replacement(server, monkeypatch):
    """A removed token cannot be used to create another one."""
    with TestClient(server.api) as owner:
        _claim_owner(owner)
        created = _create_token(owner, description="removed mid-lookup", scope="ALL")
        headers = {"Authorization": f"Bearer {created['token']}"}

        removed = _remove_token_during_verification(
            monkeypatch, owner, created["token_id"]
        )

        with TestClient(server.api) as client:
            client.get(f"{API_PREFIX}/protected", headers=headers)
            assert removed, "the removal did not land inside the lookup window"

            minted = client.post(
                f"{API_PREFIX}/users/me/token",
                json={"description": "replacement"},
                headers=headers,
            )
            assert minted.status_code == 401, minted.text
            # And nothing was created.
            assert len(owner.get(f"{API_PREFIX}/users/me/token").json()) == 0


# --- Seamless desktop (Electron) loopback session ---------------------------

DESKTOP_TOKEN = "desktop-session-token-0123456789abcdef"

# The shell writes the first name. The value counts under any login cookie name.
_DESKTOP_COOKIE_NAMES = pytest.mark.parametrize(
    "cookie_name", ["session_id", "pixlstash_session_9537"]
)


@_DESKTOP_COOKIE_NAMES
def test_seed_desktop_session_authenticates_loopback_owner(
    server, monkeypatch, cookie_name
):
    """A seeded desktop token logs the local window straight in - no /login."""
    monkeypatch.setenv(server.auth.DESKTOP_SESSION_ENV, DESKTOP_TOKEN)

    seeded = server.auth.seed_desktop_session()
    assert seeded == DESKTOP_TOKEN
    # The token maps to the owner user with no password/registration step.
    assert server.auth.active_session_ids.get(DESKTOP_TOKEN) is not None

    client = TestClient(server.api)
    # Presenting the token as the session cookie grants owner access, exactly
    # as the Electron shell does by injecting it into its BrowserWindow.
    client.cookies.set(cookie_name, DESKTOP_TOKEN)
    response = client.get(f"{API_PREFIX}/protected")
    assert response.status_code == 200
    assert response.json()["message"] == "You are authenticated!"


def test_seed_desktop_session_noop_without_env(server, monkeypatch):
    """With no env var set (every non-desktop install), nothing is seeded."""
    monkeypatch.delenv(server.auth.DESKTOP_SESSION_ENV, raising=False)
    assert server.auth.seed_desktop_session() is None
    assert server.auth.active_session_ids == {}


def test_seed_desktop_session_rejects_short_token(server, monkeypatch):
    """A weak (<32 char) token is refused so it can't grant owner access."""
    monkeypatch.setenv(server.auth.DESKTOP_SESSION_ENV, "short")
    assert server.auth.seed_desktop_session() is None
    assert "short" not in server.auth.active_session_ids


def test_seed_desktop_session_rejects_token_below_contract_floor(server, monkeypatch):
    """A 16-31 char token is now rejected: the floor matches the 32+ char contract.

    The shell ships a 32-byte token rendered as 64 hex chars, so the documented
    contract is 32+ chars. A token between the old floor (16) and the contract
    (32) must be refused so a regression in the shell's generator can't hand out
    a weaker owner credential.
    """
    below_floor = "a" * (server.auth.DESKTOP_SESSION_MIN_LEN - 1)
    assert len(below_floor) >= 16  # would have passed the old <16 floor
    monkeypatch.setenv(server.auth.DESKTOP_SESSION_ENV, below_floor)
    assert server.auth.seed_desktop_session() is None
    assert below_floor not in server.auth.active_session_ids


def test_seed_desktop_session_accepts_token_at_contract_floor(server, monkeypatch):
    """A token exactly at the 32-char contract floor is accepted (no over-block)."""
    at_floor = "b" * server.auth.DESKTOP_SESSION_MIN_LEN
    monkeypatch.setenv(server.auth.DESKTOP_SESSION_ENV, at_floor)
    assert server.auth.seed_desktop_session() == at_floor
    assert server.auth.active_session_ids.get(at_floor) is not None


def test_desktop_session_does_not_authenticate_other_clients(server, monkeypatch):
    """Remote clients without the token still hit the normal auth wall."""
    monkeypatch.setenv(server.auth.DESKTOP_SESSION_ENV, DESKTOP_TOKEN)
    server.auth.seed_desktop_session()

    client = TestClient(server.api)
    # No cookie / a different cookie value must not be authenticated.
    assert client.get(f"{API_PREFIX}/protected").status_code == 401
    client.cookies.set("session_id", "some-other-unseeded-value")
    assert client.get(f"{API_PREFIX}/protected").status_code == 401


@_DESKTOP_COOKIE_NAMES
def test_desktop_session_rejected_from_non_local_ip(server, monkeypatch, cookie_name):
    """The loopback owner session must not grant access on the external listener.

    The desktop app can expose an optional external listener; the seeded owner
    session is high-privilege and pinned to local connections, so a request
    presenting it from a non-local IP is fail-closed (falls through to the normal
    auth wall) even though the cookie is normally scoped to the loopback origin.
    """
    monkeypatch.setenv(server.auth.DESKTOP_SESSION_ENV, DESKTOP_TOKEN)
    server.auth.seed_desktop_session()

    # Simulate the request arriving from a public (non-local) client IP.
    monkeypatch.setattr(server.auth, "_get_real_client_ip", lambda request: "8.8.8.8")

    client = TestClient(server.api)
    client.cookies.set("pixlstash_session", "example-dead")
    client.cookies.set(cookie_name, DESKTOP_TOKEN)
    assert client.get(f"{API_PREFIX}/protected").status_code == 401

    # A private RFC 1918 LAN IP must ALSO be rejected: the external listener is
    # reached over the LAN, so the backstop is pinned to loopback, not is_local_ip.
    monkeypatch.setattr(server.auth, "_get_real_client_ip", lambda request: LAN_IPV4)
    assert client.get(f"{API_PREFIX}/protected").status_code == 401

    # Sanity: a loopback client with the same cookie is still authenticated.
    monkeypatch.setattr(server.auth, "_get_real_client_ip", lambda request: "127.0.0.1")
    assert client.get(f"{API_PREFIX}/protected").status_code == 200


# --- First-owner registration must be loopback-only -------------------------


def test_registration_blocked_from_lan_ip(server, monkeypatch):
    """A LAN/non-loopback client must NOT be able to claim the empty owner account.

    The desktop owner is auto-logged-in and never sets a password; if the
    external listener is exposed, a co-network device could POST /login to set
    the owner credentials and take over the library (BLOCKER 1). Registration is
    pinned to loopback.
    """
    # Public IP - registration must be refused.
    monkeypatch.setattr(server.auth, "_get_real_client_ip", lambda request: "8.8.8.8")
    client = TestClient(server.api)
    response = client.post(
        f"{API_PREFIX}/login",
        json={"username": "attacker", "password": "attackerpass"},
    )
    assert response.status_code == 403
    # The account must remain unclaimed.
    assert server.auth.get_user().password_hash is None

    # Private RFC 1918 LAN IP - also refused.
    monkeypatch.setattr(server.auth, "_get_real_client_ip", lambda request: LAN_IPV4)
    response = client.post(
        f"{API_PREFIX}/login",
        json={"username": "attacker", "password": "attackerpass"},
    )
    assert response.status_code == 403
    assert server.auth.get_user().password_hash is None


def test_registration_allowed_from_loopback(server, monkeypatch):
    """The legitimate owner can still claim the account from loopback (no over-block)."""
    monkeypatch.setattr(server.auth, "_get_real_client_ip", lambda request: "127.0.0.1")
    client = TestClient(server.api)
    response = client.post(
        f"{API_PREFIX}/login",
        json={"username": "owner", "password": "ownerpassword"},
    )
    assert response.status_code == 200
    assert response.json()["message"] == "Username and password set successfully."
    assert server.auth.get_user().password_hash is not None


def test_login_with_existing_credentials_allowed_from_lan(server, monkeypatch):
    """Once credentials exist, a normal password login from the LAN is NOT blocked here.

    The loopback gate only protects first-owner *registration* (claiming the empty
    account). After credentials are set, remote-access policy is governed by the
    separate require_local_for_write check, not the registration gate - so a valid
    password login over the LAN must still authenticate (it would otherwise be an
    over-block regression).
    """
    # Claim the account from loopback first.
    monkeypatch.setattr(server.auth, "_get_real_client_ip", lambda request: "127.0.0.1")
    with TestClient(server.api) as setup_client:
        assert (
            setup_client.post(
                f"{API_PREFIX}/login",
                json={"username": "owner", "password": "ownerpassword"},
            ).status_code
            == 200
        )

    # Remote write protection off so the registration gate is the only thing
    # under test here.
    monkeypatch.setitem(server.auth._server_config, "require_local_for_write", False)
    monkeypatch.setattr(server.auth, "_get_real_client_ip", lambda request: LAN_IPV4)
    with TestClient(server.api) as client:
        response = client.post(
            f"{API_PREFIX}/login",
            json={"username": "owner", "password": "ownerpassword"},
        )
        assert response.status_code == 200
        assert response.json()["message"] == "Login successful."


# --- change_password on an UNCLAIMED account must be loopback-only -----------


def _fake_request(client_host):
    """Minimal Starlette-Request stand-in for the IP-dependent auth guards."""
    return SimpleNamespace(
        client=SimpleNamespace(host=client_host),
        headers={},
        url=SimpleNamespace(scheme="http"),
    )


def test_change_password_on_unclaimed_account_blocked_from_lan(server, monkeypatch):
    """Setting the first password on the empty owner account must require loopback.

    The desktop owner is auto-logged-in with no password (``password_hash``
    None). ``change_password`` skips the current-password check for such an
    account, so without an explicit guard anyone holding a session for it could
    set its password. Claiming it that way must be pinned to loopback exactly
    like first-owner registration.
    """
    unclaimed = server.auth.get_user()
    assert unclaimed.password_hash is None
    monkeypatch.setattr(server.auth, "get_user_for_request", lambda request: unclaimed)

    payload = SimpleNamespace(current_password=None, new_password="newownerpass")

    # Public IP - refused.
    monkeypatch.setattr(server.auth, "_get_real_client_ip", lambda request: "8.8.8.8")
    with pytest.raises(Exception) as public_exc:
        server.auth.change_password(_fake_request("8.8.8.8"), payload)
    assert getattr(public_exc.value, "status_code", None) == 403

    # Private RFC 1918 LAN IP - also refused.
    monkeypatch.setattr(server.auth, "_get_real_client_ip", lambda request: LAN_IPV4)
    with pytest.raises(Exception) as lan_exc:
        server.auth.change_password(_fake_request(LAN_IPV4), payload)
    assert getattr(lan_exc.value, "status_code", None) == 403

    # The account must remain unclaimed.
    assert server.auth.get_user().password_hash is None


def test_change_password_on_unclaimed_account_allowed_from_loopback(
    server, monkeypatch
):
    """The local desktop window (loopback) can still set the first password."""
    unclaimed = server.auth.get_user()
    assert unclaimed.password_hash is None
    monkeypatch.setattr(server.auth, "get_user_for_request", lambda request: unclaimed)
    monkeypatch.setattr(server.auth, "_get_real_client_ip", lambda request: "127.0.0.1")

    payload = SimpleNamespace(current_password=None, new_password="newownerpass")
    result = server.auth.change_password(_fake_request("127.0.0.1"), payload)
    assert result["status"] == "success"
    assert server.auth.get_user().password_hash is not None


def test_change_password_on_claimed_account_allowed_from_lan(server, monkeypatch):
    """With a password already set, a valid current-password change is NOT loopback-gated.

    The loopback gate only protects the *claim* (first password). Once claimed,
    a normal authenticated password change from the LAN must still work (the
    current-password check governs it), or it would be an over-block regression.
    """
    # Claim from loopback first.
    monkeypatch.setattr(server.auth, "_get_real_client_ip", lambda request: "127.0.0.1")
    claimed = server.auth.get_user()
    monkeypatch.setattr(server.auth, "get_user_for_request", lambda request: claimed)
    server.auth.change_password(
        _fake_request("127.0.0.1"),
        SimpleNamespace(current_password=None, new_password="firstpass"),
    )
    claimed = server.auth.get_user()
    assert claimed.password_hash is not None
    monkeypatch.setattr(server.auth, "get_user_for_request", lambda request: claimed)

    # Now change it again from a LAN IP with the correct current password.
    monkeypatch.setattr(server.auth, "_get_real_client_ip", lambda request: LAN_IPV4)
    result = server.auth.change_password(
        _fake_request(LAN_IPV4),
        SimpleNamespace(current_password="firstpass", new_password="secondpass"),
    )
    assert result["status"] == "success"


# --- An owner account with only a password, or only a username, can be finished


def _login(server, monkeypatch, host, username, password):
    monkeypatch.setattr(server.auth, "_get_real_client_ip", lambda request: host)
    return TestClient(server.api).post(
        f"{API_PREFIX}/login", json={"username": username, "password": password}
    )


def _stored_credentials(server):
    user = server.auth.get_user()
    return user.username, user.password_hash


def _set_first_password(server, monkeypatch, password):
    """Set a password the way the desktop owner does, before any username."""
    with monkeypatch.context() as desktop:
        owner = server.auth.get_user()
        desktop.setattr(server.auth, "get_user_for_request", lambda request: owner)
        server.auth.change_password(
            _fake_request("127.0.0.1"),
            SimpleNamespace(current_password=None, new_password=password),
        )
    username, password_hash = _stored_credentials(server)
    assert username is None and password_hash
    return password_hash


def test_owner_who_set_only_a_password_signs_in_with_it(server, monkeypatch):
    """The password proves the owner, and the username given is stored with it."""
    password_hash = _set_first_password(server, monkeypatch, "test-first-password")

    response = _login(server, monkeypatch, "127.0.0.1", "owner", "test-first-password")
    assert response.status_code == 200, response.text
    assert _stored_credentials(server) == ("owner", password_hash)

    again = _login(server, monkeypatch, "127.0.0.1", "owner", "test-first-password")
    assert again.json()["message"] == "Login successful."


def test_a_password_without_a_username_is_not_claimable_without_it(server, monkeypatch):
    """A wrong password, or the right one from the LAN, changes nothing."""
    password_hash = _set_first_password(server, monkeypatch, "test-first-password")

    wrong = _login(server, monkeypatch, "127.0.0.1", "other", "test-other-password")
    assert wrong.status_code == 401
    assert wrong.json()["detail"] == "Invalid username or password"
    assert "session_id" not in wrong.cookies
    assert server.auth._login_failures["127.0.0.1"][0] == 1

    remote = _login(server, monkeypatch, LAN_IPV4, "other", "test-first-password")
    assert remote.status_code == 403

    assert _stored_credentials(server) == (None, password_hash)


def test_owner_with_only_a_username_sets_the_password_for_it(server, monkeypatch):
    """Setup stopped after the username: only that name can be given a password."""
    server.auth.set_username("owner")

    other = _login(server, monkeypatch, "127.0.0.1", "other", "test-first-password")
    assert other.status_code == 401
    remote = _login(server, monkeypatch, LAN_IPV4, "owner", "test-first-password")
    assert remote.status_code == 403
    assert _stored_credentials(server) == ("owner", None)

    response = _login(server, monkeypatch, "127.0.0.1", "owner", "test-first-password")
    assert response.status_code == 200, response.text
    assert _stored_credentials(server)[0] == "owner"
    assert _stored_credentials(server)[1]


@pytest.mark.parametrize(
    "password_first, new_name, new_hash",
    [
        pytest.param(False, "winner", "test-newer-hash", id="empty-account-claimed"),
        pytest.param(True, None, "test-newer-hash", id="password-replaced"),
        pytest.param(True, "winner", None, id="username-stored"),
    ],
)
def test_a_change_made_while_a_claim_is_checked_is_kept(
    server, monkeypatch, password_first, new_name, new_hash
):
    """The row is written only if it is still the one the claim was checked on.

    Another client claims the empty account meanwhile, replaces the password
    after the old one was verified, or stores its own username with the same
    password.
    """
    stored_hash = None
    if password_first:
        stored_hash = _set_first_password(server, monkeypatch, "test-first-password")
    real_bcrypt = auth_module.bcrypt

    def _change_the_row_then(work):
        def _run(*args):
            if new_name:
                server.auth.set_username(new_name)
            if new_hash:
                server.auth.set_password_hash(new_hash)
            return work(*args)

        return _run

    monkeypatch.setattr(
        auth_module,
        "bcrypt",
        SimpleNamespace(
            hash=_change_the_row_then(real_bcrypt.hash),
            verify=_change_the_row_then(real_bcrypt.verify),
        ),
    )

    response = _login(server, monkeypatch, "127.0.0.1", "loser", "test-first-password")
    assert response.status_code == 401
    assert "session_id" not in response.cookies
    assert _stored_credentials(server) == (new_name, new_hash or stored_hash)


def test_two_claims_at_once_have_one_winner(server, monkeypatch):
    """A claim cannot land between another claim's last read and its write.

    The hub runs every login in its own thread, so nothing but the database
    lock keeps the second claim out of that gap.
    """
    rival_won = []

    def _rival_claims(_conn, _cursor, statement, *_rest):
        if rival_won or not statement.startswith("UPDATE user "):
            return
        # No wait for the lock: the claim that holds it runs in this thread.
        with closing(sqlite3.connect(server.hub_engine.path, timeout=0)) as rival:
            try:
                with rival:
                    rival.execute(
                        "UPDATE user SET username = 'rival', "
                        "password_hash = 'test-rival-hash'"
                    )
                rival_won.append(True)
            except sqlite3.OperationalError as exc:
                assert "locked" in str(exc)
                rival_won.append(False)

    engine = server.hub_engine.engine
    event.listen(engine, "before_cursor_execute", _rival_claims)
    try:
        response = _login(server, monkeypatch, "127.0.0.1", "first", "test-password")
    finally:
        event.remove(engine, "before_cursor_execute", _rival_claims)

    first_won = response.status_code == 200
    assert rival_won == [not first_won]
    assert _stored_credentials(server)[0] == ("first" if first_won else "rival")


def test_a_refused_password_change_does_not_echo_the_passwords_sent(server):
    """A 422 names the field that failed, never the values the caller sent.

    Pydantic's error carries the submitted ``input``, and for a missing field
    that is the whole body, so a browser's network panel or a proxy log would
    keep both passwords.
    """
    with TestClient(server.api) as client:
        _claim_owner(client)
        missing = client.post(
            f"{API_PREFIX}/users/me/auth",
            json={"current_password": "testpassword", "password": "example-new-pw"},
        )
        too_short = client.post(
            f"{API_PREFIX}/users/me/auth",
            json={"current_password": "testpassword", "new_password": "fake-pw"},
        )
        accepted = client.post(
            f"{API_PREFIX}/users/me/auth",
            json={"current_password": "testpassword", "new_password": "example-new-pw"},
        )

    for response, sent, error_type in (
        (missing, "example-new-pw", "missing"),
        (too_short, "fake-pw", "string_too_short"),
    ):
        assert response.status_code == 422, response.text
        assert "testpassword" not in response.text
        assert sent not in response.text
        errors = response.json()["detail"]
        assert [(e["type"], e["loc"]) for e in errors] == [
            (error_type, ["body", "new_password"])
        ]
        assert [sorted(e) for e in errors] == [["loc", "msg", "type"]]
    assert accepted.status_code == 200, accepted.text


# --- WebSocket desktop-session backstop (must match the HTTP path) -----------


def _fake_websocket(cookies, client_host):
    """Build a minimal stand-in for a Starlette WebSocket handshake."""
    return SimpleNamespace(
        cookies=cookies,
        headers={},
        query_params={},
        client=SimpleNamespace(host=client_host),
    )


@_DESKTOP_COOKIE_NAMES
def test_ws_desktop_session_rejected_from_non_loopback(
    server, monkeypatch, cookie_name
):
    """A non-loopback WS handshake presenting the desktop session must NOT authenticate.

    The HTTP path drops the seeded desktop session for non-loopback clients; the
    WS path must agree (BLOCKER 2), or a LAN client could ride the desktop token
    to full owner access on /ws/updates.
    """
    monkeypatch.setenv(server.auth.DESKTOP_SESSION_ENV, DESKTOP_TOKEN)
    server.auth.seed_desktop_session()
    cookies = {"pixlstash_session": "example-dead", cookie_name: DESKTOP_TOKEN}

    # Public IP - rejected.
    public_ws = _fake_websocket(cookies, "8.8.8.8")
    assert server.auth.authenticate_websocket(public_ws) is None

    # Private RFC 1918 LAN IP - also rejected.
    lan_ws = _fake_websocket(cookies, LAN_IPV4)
    assert server.auth.authenticate_websocket(lan_ws) is None


@_DESKTOP_COOKIE_NAMES
def test_ws_desktop_session_allowed_from_loopback(server, monkeypatch, cookie_name):
    """The local desktop window (loopback) still authenticates over WS (no over-block)."""
    monkeypatch.setenv(server.auth.DESKTOP_SESSION_ENV, DESKTOP_TOKEN)
    server.auth.seed_desktop_session()

    loopback_ws = _fake_websocket({cookie_name: DESKTOP_TOKEN}, "127.0.0.1")
    auth = server.auth.authenticate_websocket(loopback_ws)
    assert auth is not None
    assert auth.is_owner is True


# --- Env-provisioned initial owner credentials (Docker first-run) ------------
#
# Inside a container the host's traffic arrives as the bridge-gateway IP, never
# loopback, so the loopback-only registration gate makes first-run setup
# impossible. The fix is NOT to relax the IP guard (under Docker's userland
# proxy an attacker and the operator are indistinguishable by IP) but to claim
# the account from PIXLSTASH_INITIAL_USERNAME/PIXLSTASH_INITIAL_PASSWORD at
# startup, before any client can race for it.

DOCKER_403_MARKER = "PIXLSTASH_INITIAL_USERNAME"
NON_DOCKER_403_DETAIL = (
    "Initial setup must be completed from the device running PixlStash."
)


def _set_initial_creds(monkeypatch, server, username, password):
    monkeypatch.setenv(server.auth.INITIAL_OWNER_LOGIN_ENV, username)
    monkeypatch.setenv(server.auth.INITIAL_OWNER_AUTH_ENV, password)


def test_env_claim_provisions_unclaimed_account(server, monkeypatch):
    """Unclaimed account + both env vars → claimed at startup, and the creds
    work for a normal login from a NON-loopback client (the whole point:
    Docker operators never reach the server over loopback)."""
    _set_initial_creds(monkeypatch, server, "dockerowner", "s3cretpass")

    assert server.auth.claim_owner_from_env() is True
    user = server.auth.get_user()
    assert user.username == "dockerowner"
    assert user.password_hash is not None

    # Registration-gate policy no longer applies (the account is claimed);
    # disable the separate remote-write gate so the login itself is under test.
    monkeypatch.setitem(server.auth._server_config, "require_local_for_write", False)
    monkeypatch.setattr(server.auth, "_get_real_client_ip", lambda request: LAN_IPV4)
    with TestClient(server.api) as client:
        response = client.post(
            f"{API_PREFIX}/login",
            json={"username": "dockerowner", "password": "s3cretpass"},
        )
        assert response.status_code == 200
        assert response.json()["message"] == "Login successful."


def test_env_claim_never_touches_claimed_account(server, monkeypatch, caplog):
    """Claimed account + env vars → NOT modified (a restart with stale env
    must not be a takeover vector), with an INFO notice that they are ignored."""
    # Claim the account the normal way first.
    monkeypatch.setattr(server.auth, "_get_real_client_ip", lambda request: "127.0.0.1")
    with TestClient(server.api) as client:
        assert (
            client.post(
                f"{API_PREFIX}/login",
                json={"username": "realowner", "password": "realownerpass"},
            ).status_code
            == 200
        )
    claimed = server.auth.get_user()
    original_hash = claimed.password_hash
    assert original_hash is not None

    _set_initial_creds(monkeypatch, server, "attacker", "attackerpass")
    with caplog.at_level(logging.INFO, logger="pixlstash.server"):
        assert server.auth.claim_owner_from_env() is False
    unchanged = server.auth.get_user()
    assert unchanged.username == "realowner"
    assert unchanged.password_hash == original_hash
    assert any("already claimed" in r.getMessage() for r in caplog.records)


def test_env_claim_finishes_an_account_only_with_its_password(server, monkeypatch):
    """A password without a username: the env password has to match it."""
    password_hash = _set_first_password(server, monkeypatch, "test-first-password")

    _set_initial_creds(monkeypatch, server, "attacker", "test-other-password")
    assert server.auth.claim_owner_from_env() is False
    assert _stored_credentials(server) == (None, password_hash)

    _set_initial_creds(monkeypatch, server, "dockerowner", "test-first-password")
    assert server.auth.claim_owner_from_env() is True
    assert _stored_credentials(server) == ("dockerowner", password_hash)


def test_env_claim_with_only_one_var_claims_nothing(server, monkeypatch, caplog):
    """Exactly one of the two vars set → loud warning, nothing claimed."""
    for present, absent in (
        (server.auth.INITIAL_OWNER_LOGIN_ENV, server.auth.INITIAL_OWNER_AUTH_ENV),
        (server.auth.INITIAL_OWNER_AUTH_ENV, server.auth.INITIAL_OWNER_LOGIN_ENV),
    ):
        caplog.clear()
        monkeypatch.setenv(present, "half-configured")
        monkeypatch.delenv(absent, raising=False)
        with caplog.at_level(logging.WARNING, logger="pixlstash.server"):
            assert server.auth.claim_owner_from_env() is False
        user = server.auth.get_user()
        assert user.username is None
        assert user.password_hash is None
        assert any(
            r.levelno == logging.WARNING and "nothing was claimed" in r.getMessage()
            for r in caplog.records
        )
        monkeypatch.delenv(present, raising=False)


def test_env_claim_rejects_password_over_72_bytes(server, monkeypatch, caplog):
    """An env password over bcrypt's 72-byte limit → existing validation fires,
    loud error, nothing claimed."""
    _set_initial_creds(monkeypatch, server, "dockerowner", "x" * 73)
    with caplog.at_level(logging.ERROR, logger="pixlstash.server"):
        assert server.auth.claim_owner_from_env() is False
    user = server.auth.get_user()
    assert user.username is None
    assert user.password_hash is None
    assert any(
        r.levelno == logging.ERROR and "72 bytes" in r.getMessage()
        for r in caplog.records
    )


def test_env_claim_rejects_password_below_login_floor(server, monkeypatch, caplog):
    """An env password under the login endpoint's 8-char floor would provision
    an account that can never log in (422 at /login) - refuse it loudly."""
    _set_initial_creds(monkeypatch, server, "dockerowner", "short7c")
    with caplog.at_level(logging.ERROR, logger="pixlstash.server"):
        assert server.auth.claim_owner_from_env() is False
    user = server.auth.get_user()
    assert user.username is None
    assert user.password_hash is None
    assert any(r.levelno == logging.ERROR for r in caplog.records)


def test_registration_guard_unchanged_in_docker_but_message_actionable(
    server, monkeypatch
):
    """Under PIXLSTASH_IN_DOCKER=1 the guard REJECTS exactly as before (a
    container bridge gateway is an RFC 1918 address and carries no
    operator-vs-attacker signal), but the 403 tells the operator about the
    env-var provisioning path."""
    monkeypatch.setenv("PIXLSTASH_IN_DOCKER", "1")
    # Host traffic appears in-container as the container bridge's gateway
    # (Docker's is in 172.17.x); the guard reads only that it is private and
    # not loopback, so any RFC 1918 stand-in exercises the same branch.
    monkeypatch.setattr(
        server.auth, "_get_real_client_ip", lambda request: PRIVATE_172_IPV4
    )
    client = TestClient(server.api)
    response = client.post(
        f"{API_PREFIX}/login",
        json={"username": "operator", "password": "operatorpass"},
    )
    assert response.status_code == 403
    assert DOCKER_403_MARKER in response.json()["detail"]
    assert server.auth.get_user().password_hash is None

    # Same guard, same message on the second claim path (first password on an
    # unclaimed account via change_password).
    unclaimed = server.auth.get_user()
    monkeypatch.setattr(server.auth, "get_user_for_request", lambda request: unclaimed)
    payload = SimpleNamespace(current_password=None, new_password="operatorpass")
    with pytest.raises(Exception) as exc:
        server.auth.change_password(_fake_request(PRIVATE_172_IPV4), payload)
    assert getattr(exc.value, "status_code", None) == 403
    assert DOCKER_403_MARKER in getattr(exc.value, "detail", "")
    assert server.auth.get_user().password_hash is None


def test_registration_message_unchanged_outside_docker(server, monkeypatch):
    """Without the Docker flag the 403 detail is byte-identical to before."""
    monkeypatch.delenv("PIXLSTASH_IN_DOCKER", raising=False)
    monkeypatch.setattr(server.auth, "_get_real_client_ip", lambda request: LAN_IPV4)
    client = TestClient(server.api)
    response = client.post(
        f"{API_PREFIX}/login",
        json={"username": "attacker", "password": "attackerpass"},
    )
    assert response.status_code == 403
    assert response.json()["detail"] == NON_DOCKER_403_DETAIL
    assert server.auth.get_user().password_hash is None


def test_registration_still_allowed_from_loopback_in_docker(server, monkeypatch):
    """The 'docker exec' loopback path keeps working under the Docker flag
    (the guard's allow side is untouched too)."""
    monkeypatch.setenv("PIXLSTASH_IN_DOCKER", "1")
    monkeypatch.setattr(server.auth, "_get_real_client_ip", lambda request: "127.0.0.1")
    client = TestClient(server.api)
    response = client.post(
        f"{API_PREFIX}/login",
        json={"username": "owner", "password": "ownerpassword"},
    )
    assert response.status_code == 200
    assert response.json()["message"] == "Username and password set successfully."
    assert server.auth.get_user().password_hash is not None


def test_uvicorn_forwarded_allow_ips_keeps_loopback_and_adds_configured_proxies():
    """AN-2. uvicorn trusts forwarded headers from both loopback peers, so a
    same-machine proxy on IPv6 does not turn every client into ``::1``, plus
    exactly the configured proxies, and from nothing else."""
    from pixlstash.auth import uvicorn_forwarded_allow_ips

    assert uvicorn_forwarded_allow_ips([]) == "127.0.0.1,::1"
    assert uvicorn_forwarded_allow_ips([LAN_IPV4]) == f"127.0.0.1,::1,{LAN_IPV4}"


def test_concurrent_login_failures_each_count_once(server, monkeypatch):
    """N1. Failures that run at the same time from one source each add one.

    The burst starts together, so every attempt is in flight before any failure
    is recorded. Whatever the threads interleave, the stored count must equal the
    number of 401s, and the next attempt must be refused with a 429.
    """

    verifications = []
    verify_lock = threading.Lock()

    def _slow_fail(request, http_request=None):
        with verify_lock:
            verifications.append(1)
        time.sleep(0.05)
        raise HTTPException(status_code=401, detail="Invalid username or password")

    monkeypatch.setattr(server.auth, "_do_login", _slow_fail)
    http_request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/login",
            "headers": [],
            "client": (LAN_IPV4, 5000),
        }
    )
    creds = SimpleNamespace(token=None)
    workers = 20
    barrier = threading.Barrier(workers)

    def _attempt(_):
        barrier.wait()
        try:
            server.auth.login(creds, http_request)
            return 200
        except HTTPException as exc:
            return exc.status_code

    server.auth.reset_login_failures()
    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            statuses = list(pool.map(_attempt, range(workers)))
        unauthorised = statuses.count(401)
        stored, _lockout = server.auth._login_failures[LAN_IPV4]
        assert unauthorised > 0
        assert stored == unauthorised, (stored, statuses)
        assert stored >= 5
        # The limit bounds password checks, not just the stored count: a burst
        # of any size runs no more checks than the lockout allows.
        assert len(verifications) <= auth_module._LOGIN_SOURCE_FAILURES, len(
            verifications
        )
        assert server.auth._login_inflight == {}
        with pytest.raises(HTTPException) as refused:
            server.auth.login(creds, http_request)
        assert refused.value.status_code == 429
    finally:
        server.auth.reset_login_failures()


def _always_401(request, http_request=None):
    raise HTTPException(status_code=401, detail="Invalid username or password")


def _login_from(server, source: str):
    """One password login attempt from *source*, through the real login path."""
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/login",
            "headers": [],
            "client": (source, 5000),
        }
    )
    return server.auth.login(SimpleNamespace(token=None), request)


def _lan_sources(count: int) -> list[str]:
    """Distinct private addresses, built at run time from the test vector."""
    base = ipaddress.ip_address(LAN_IPV4)
    return [str(base + i) for i in range(1, count + 1)]


def test_rotating_sources_trip_the_login_floor(server, monkeypatch):
    """N2. Failures spread over many sources, each well under its own lockout,
    pause password login for every source once the process-wide count is reached."""
    server.auth.reset_login_failures()
    monkeypatch.setattr(server.auth, "_do_login", _always_401)
    try:
        for source in _lan_sources(auth_module._LOGIN_FLOOR_FAILURES):
            with pytest.raises(HTTPException) as refused:
                _login_from(server, source)
            assert refused.value.status_code == 401
        assert server.auth._login_floor_until > time.monotonic()
        fresh = _lan_sources(auth_module._LOGIN_FLOOR_FAILURES + 1)[-1]
        with pytest.raises(HTTPException) as paused:
            _login_from(server, fresh)
        assert paused.value.status_code == 429
    finally:
        server.auth.reset_login_failures()


def test_one_source_alone_does_not_trip_the_login_floor(server, monkeypatch):
    """N2. A single source is held by its own lockout and never reaches the
    process-wide count, however many times it keeps trying."""
    server.auth.reset_login_failures()
    monkeypatch.setattr(server.auth, "_do_login", _always_401)
    source, other = _lan_sources(2)
    try:
        statuses = []
        for _ in range(40):
            try:
                _login_from(server, source)
            except HTTPException as exc:
                statuses.append(exc.status_code)
        assert statuses.count(401) == 5, statuses
        assert server.auth._login_floor_until == 0.0
        with pytest.raises(HTTPException) as other_attempt:
            _login_from(server, other)
        assert other_attempt.value.status_code == 401
    finally:
        server.auth.reset_login_failures()


def test_login_floor_expires_after_its_pause(server, monkeypatch):
    """N2. The process-wide pause ends by itself; password login is open again."""
    server.auth.reset_login_failures()
    monkeypatch.setattr(auth_module, "_LOGIN_FLOOR_PAUSE_SECONDS", 1.5)
    monkeypatch.setattr(server.auth, "_do_login", _always_401)
    sources = _lan_sources(auth_module._LOGIN_FLOOR_FAILURES + 1)
    try:
        for source in sources[:-1]:
            with pytest.raises(HTTPException):
                _login_from(server, source)
        with pytest.raises(HTTPException) as paused:
            _login_from(server, sources[-1])
        assert paused.value.status_code == 429
        time.sleep(1.7)
        with pytest.raises(HTTPException) as reopened:
            _login_from(server, sources[-1])
        assert reopened.value.status_code == 401
    finally:
        server.auth.reset_login_failures()


def test_login_failure_table_is_capped_oldest_first(server):
    """N8. Rotating source addresses cannot grow the login table without limit;
    the least recently failing source is the one forgotten."""
    server.auth.reset_login_failures()
    try:
        now = time.monotonic()
        total = _MAX_LOGIN_SOURCES + 50
        for i in range(total):
            server.auth._record_login_failure(f"100.64.{i // 256}.{i % 256}", now)
        assert len(server.auth._login_failures) == _MAX_LOGIN_SOURCES
        assert "100.64.0.0" not in server.auth._login_failures
        assert (
            f"100.64.{(total - 1) // 256}.{(total - 1) % 256}"
            in server.auth._login_failures
        )
    finally:
        server.auth.reset_login_failures()


def _assert_login_cookie(response, name, *flags):
    """The answer sets one cookie: *name*, for the session, with *flags*."""
    pair, *attributes = response.headers["set-cookie"].split("; ")
    assert pair.partition("=")[0] == name
    assert sorted(attributes) == sorted(["HttpOnly", "Path=/", "SameSite=Lax", *flags])


def test_login_cookie_is_secure_only_when_served_over_tls(server, monkeypatch):
    """AN-5. The session cookie carries Secure when the login is answered over
    TLS, whatever ``cookie_secure`` says, and stays unmarked over plain HTTP so
    the loopback window keeps working."""
    body = {"username": "owner", "password": "ownerpassword"}
    setup = TestClient(server.api).post(f"{API_PREFIX}/login", json=body)
    assert setup.status_code == 200, setup.text

    https = TestClient(server.api, base_url="https://testserver")
    r = https.post(f"{API_PREFIX}/login", json=body)
    assert r.status_code == 200, r.text
    _assert_login_cookie(r, "pixlstash_session_secure", "Secure")

    http = TestClient(server.api)
    r = http.post(f"{API_PREFIX}/login", json=body)
    assert r.status_code == 200, r.text
    _assert_login_cookie(r, "pixlstash_session")

    # Behind an HTTPS proxy the setting says it.
    monkeypatch.setitem(server.auth._server_config, "cookie_secure", True)
    r = http.post(f"{API_PREFIX}/login", json=body)
    assert r.status_code == 200, r.text
    _assert_login_cookie(r, "pixlstash_session_secure", "Secure")


# --- Logins of several servers on one address -------------------------------
#
# A browser keeps one set of cookies per host. It sends them to every port and,
# unless they are Secure, over both HTTP and HTTPS.

_LOGIN = {"username": "owner", "password": "ownerpassword"}


class _BrowserCookies(DefaultCookiePolicy):
    """A browser does not let plain HTTP replace a Secure cookie."""

    def __init__(self, jar):
        super().__init__()
        self._jar = jar

    def set_ok(self, cookie, request):
        held = {kept.name for kept in self._jar if kept.secure}
        if request.type == "http" and cookie.name in held:
            return False
        return super().set_ok(cookie, request)


def _browser(server):
    client = TestClient(server.api)
    client.cookies.jar.set_policy(_BrowserCookies(client.cookies.jar))
    return client


@contextmanager
def _as_another_server(auth, sessions):
    """Answer with the session table *sessions*, as a second server would."""
    own = {
        name: getattr(auth, name)
        for name in (
            "active_session_ids",
            "_sessions_by_token_public_id",
            "_token_public_id_by_session",
            "_library_uuid_by_session",
            "_expires_at_by_session",
        )
    }
    for name in own:
        setattr(auth, name, sessions.setdefault(name, {}))
    try:
        yield
    finally:
        for name, table in own.items():
            sessions[name] = getattr(auth, name)
            setattr(auth, name, table)


def test_two_servers_on_one_address_keep_their_logins(server):
    """Signing in or out at one port leaves the login at another port alone."""
    browser = _browser(server)
    first = f"http://testserver:9537{API_PREFIX}"
    second = f"http://testserver:9538{API_PREFIX}"
    second_sessions = {}
    assert browser.post(f"{first}/login", json=_LOGIN).status_code == 200
    with _as_another_server(server.auth, second_sessions):
        assert browser.post(f"{second}/login", json=_LOGIN).status_code == 200
        assert browser.get(f"{second}/protected").status_code == 200
    assert browser.get(f"{first}/protected").status_code == 200

    assert browser.post(f"{first}/logout").status_code == 200
    assert browser.get(f"{first}/protected").status_code == 401
    with _as_another_server(server.auth, second_sessions):
        assert browser.get(f"{second}/protected").status_code == 200


@pytest.mark.parametrize(
    "url, body, https_after",
    [
        (f"http://testserver{API_PREFIX}/logout", None, 200),
        (f"https://testserver{API_PREFIX}/logout", None, 401),
        (
            f"http://testserver{API_PREFIX}/users/me/auth",
            {
                "current_password": _LOGIN["password"],
                "new_password": "example-new-password",
            },
            401,
        ),
    ],
    ids=["http-sign-out", "https-sign-out", "password-change"],
)
def test_https_and_http_logins_work_side_by_side(server, url, body, https_after):
    """Each keeps its own cookie. A sign-out ends every login the browser sent
    with it, and a new password ends them all."""
    browser = _browser(server)
    http, https = (f"{s}://testserver{API_PREFIX}" for s in ("http", "https"))
    for origin in (https, http):
        assert browser.post(f"{origin}/login", json=_LOGIN).status_code == 200
        assert browser.get(f"{origin}/protected").status_code == 200
    assert browser.get(f"{https}/protected").status_code == 200

    ended = browser.post(url, json=body)
    assert ended.status_code == 200, ended.text
    assert browser.get(f"{http}/protected").status_code == 401
    assert browser.get(f"{https}/protected").status_code == https_after


@pytest.mark.parametrize(
    "name, counts",
    [
        ("session_id", True),
        ("pixlstash_session", True),
        ("pixlstash_session_9538", True),
        ("pixlstash_session_9538_secure", True),
        ("pixlstash_session_", False),
        ("pixlstash_session_x", False),
        ("pixlstash_session x", False),
        ("pixlstash_session_secure_9538", False),
        ("example_pixlstash_session", False),
        ("pixlstash_session_" + "9" * 3000, False),
    ],
)
def test_a_live_login_counts_under_each_login_cookie_name(server, name, counts):
    """The value decides: a login counts under the name of any port, beside
    dead values. No other name is a login cookie, and none breaks a sign-out."""
    server.auth._register_session("example-live", server.auth.get_user().id)
    cookies = {
        "session_id": "example-dead",
        "pixlstash_session": "example-dead",
        "pixlstash_session_1_secure": "example-dead",
        name: "example-live",
    }
    client = TestClient(
        server.api,
        headers={"Cookie": "; ".join(f"{k}={v}" for k, v in cookies.items())},
    )
    expected = 200 if counts else 401
    assert client.get(f"{API_PREFIX}/protected").status_code == expected
    assert client.get(f"{API_PREFIX}/check-session").status_code == expected

    signed_out = client.post(f"{API_PREFIX}/logout")
    assert signed_out.status_code == 200, signed_out.text
    assert ("example-live" in server.auth.active_session_ids) is not counts
    # Another server may know the values this one does not.
    deleted = {
        header.partition("=")[0] for header in signed_out.headers.get_list("set-cookie")
    }
    assert deleted == {"pixlstash_session", *([name] if counts else [])}


def test_the_login_of_this_address_counts_first(server):
    """The latest sign-in at an address counts, whatever else the browser still
    holds, and a login limited to another library is refused there."""
    user_id = server.auth.get_user().id
    server.auth._register_session("example-password", user_id)
    server.auth._register_session(
        "example-limited",
        user_id,
        token_public_id="example-token",
        token_library_uuid="example-other-library",
    )

    def _answer(**cookies):
        client = TestClient(server.api, cookies=cookies)
        return client.get(f"{API_PREFIX}/users/me/token").status_code

    password, limited = "example-password", "example-limited"
    assert _answer(pixlstash_session=password, pixlstash_session_secure=limited) == 200
    assert _answer(pixlstash_session=limited, pixlstash_session_secure=password) == 403
    # Without one of this address: a Secure one, then a plain one, then the old name.
    assert (
        _answer(pixlstash_session_1=limited, pixlstash_session_2_secure=password) == 200
    )
    assert _answer(pixlstash_session_1=password, session_id=limited) == 200
    assert _answer(session_id=limited) == 403


@pytest.mark.parametrize("ends", ["deleted", "expired"])
def test_a_password_login_stays_when_a_token_login_beside_it_ends(server, ends):
    """Only the login that came from the token ends with it."""
    user_id = server.auth.get_user().id
    server.auth._register_session("example-password", user_id)
    server.auth._register_session(
        "example-from-token",
        user_id,
        token_public_id="example-token",
        token_expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    from_token = {"pixlstash_session": "example-from-token"}
    both = {**from_token, "pixlstash_session_9538": "example-password"}

    def _answer(cookies):
        client = TestClient(server.api, cookies=cookies)
        return client.get(f"{API_PREFIX}/protected").status_code

    assert [_answer(from_token), _answer(both)] == [200, 200]
    if ends == "deleted":
        server.auth._drop_sessions_for_tokens(["example-token"])
    else:
        server.auth._expires_at_by_session["example-from-token"] = datetime(
            2020, 1, 1, tzinfo=timezone.utc
        )
    assert [_answer(from_token), _answer(both)] == [401, 200]


def test_a_read_token_keeps_its_own_limits_beside_a_dead_login(server):
    """A login that has ended neither stands in a token's way nor widens it."""
    with TestClient(server.api) as owner:
        _claim_owner(owner)
        created = _create_token(owner, description="read", scope="READ")

    guest = TestClient(
        server.api,
        headers={"Authorization": f"Bearer {created['token']}"},
        cookies={"pixlstash_session": "example-dead"},
    )
    context = guest.get(f"{API_PREFIX}/session/context")
    assert context.status_code == 200, context.text
    assert (context.json()["is_owner"], context.json()["scope"]) == (False, "READ")
    write = guest.post(f"{API_PREFIX}/picture_sets", json={"name": "example set"})
    assert write.status_code == 403, write.text


def test_a_remote_password_login_works_beside_the_desktop_session(server, monkeypatch):
    """Elsewhere on the network the desktop session is refused, and only it."""
    monkeypatch.setenv(server.auth.DESKTOP_SESSION_ENV, DESKTOP_TOKEN)
    server.auth.seed_desktop_session()
    server.auth._register_session("example-password", server.auth.get_user().id)
    monkeypatch.setattr(server.auth, "_get_real_client_ip", lambda request: LAN_IPV4)
    desktop = {"session_id": DESKTOP_TOKEN}

    def _answer(cookies):
        client = TestClient(server.api, cookies=cookies)
        return client.get(f"{API_PREFIX}/protected").status_code

    assert _answer(desktop) == 401
    for name in ("pixlstash_session", "pixlstash_session_9538"):
        assert _answer({**desktop, name: "example-password"}) == 200


@pytest.mark.parametrize(
    "host, name",
    [
        ("testserver", "pixlstash_session"),
        ("testserver:9537", "pixlstash_session_9537"),
        ("testserver:09537", "pixlstash_session_9537"),
        ("[::1]:9537", "pixlstash_session_9537"),
        ("[::1]", "pixlstash_session"),
        ("testserver:0", "pixlstash_session"),
        ("testserver:99999", "pixlstash_session"),
        ("testserver:abc", "pixlstash_session"),
    ],
)
def test_the_login_cookie_is_named_for_the_port_of_the_address(server, host, name):
    """A port is written as a number, and left out when it is not one."""
    signed_out = TestClient(server.api).post(
        f"{API_PREFIX}/logout", headers={"Host": host}
    )
    assert signed_out.status_code == 200, signed_out.text
    assert signed_out.headers["set-cookie"].startswith(f'{name}=""')


@pytest.mark.parametrize("scheme, suffix", [("http", ""), ("https", "_secure")])
def test_a_sign_out_deletes_the_cookie_the_sign_in_set(server, scheme, suffix):
    """A browser only drops a cookie that is named, and scoped, as it was set."""
    browser = TestClient(server.api, base_url=f"{scheme}://testserver:9537")
    signed_in = browser.post(f"{API_PREFIX}/login", json=_LOGIN)
    assert signed_in.status_code == 200, signed_in.text
    signed_out = browser.post(f"{API_PREFIX}/logout")
    assert signed_out.status_code == 200, signed_out.text

    def _set_cookie(response):
        [header] = response.headers.get_list("set-cookie")
        pair, *attributes = header.split("; ")
        name, _, value = pair.partition("=")
        return name, value, attributes

    name, value, attributes = _set_cookie(signed_out)
    assert name == _set_cookie(signed_in)[0] == f"pixlstash_session_9537{suffix}"
    assert value == '""'
    assert {"Path=/", "Max-Age=0"} <= set(attributes)
    assert not any(attribute.startswith("Domain=") for attribute in attributes)
    assert not browser.cookies


def test_secure_endpoint_works_on_loopback_with_require_ssl(server, monkeypatch):
    """require_ssl drives the external listener - it must NOT 403 the HTTP loopback.

    The desktop window always reaches the backend over plain-HTTP loopback while
    require_ssl may be enabled for the external listener. Secure-required
    endpoints (settings, taggers, share lookups, ...) must keep working for the
    local window; only genuinely remote plaintext requests are rejected.
    """
    monkeypatch.setenv(server.auth.DESKTOP_SESSION_ENV, DESKTOP_TOKEN)
    server.auth.seed_desktop_session()
    # Enable require_ssl as the external-listener setting would.
    monkeypatch.setitem(server.auth._server_config, "require_ssl", True)

    client = TestClient(server.api)
    client.cookies.set("session_id", DESKTOP_TOKEN)
    # TestClient requests look like local HTTP, so a secure-required endpoint
    # must still succeed (this is the settings-save / shared-ids regression).
    response = client.get(
        f"{API_PREFIX}/users/me/shared-resource-ids?resource_type=character"
    )
    assert response.status_code == 200


def test_secure_required_rejects_remote_plaintext(server, monkeypatch):
    """With require_ssl on, a remote (non-local) plaintext request is still 403."""
    from fastapi import HTTPException

    monkeypatch.setitem(server.auth._server_config, "require_ssl", True)
    monkeypatch.setattr(server.auth, "_get_real_client_ip", lambda request: "8.8.8.8")

    remote_http = SimpleNamespace(url=SimpleNamespace(scheme="http"))
    with pytest.raises(HTTPException) as exc:
        server.auth.ensure_secure_when_required(remote_http)
    assert exc.value.status_code == 403

    # https from the same remote client is allowed (it's over TLS).
    remote_https = SimpleNamespace(url=SimpleNamespace(scheme="https"))
    server.auth.ensure_secure_when_required(remote_https)  # no raise


def test_login_lockout_response_carries_retry_after(server):
    """The 429 backoff must tell the client how long to wait.

    Regression for #1097: a custom CORS exception handler rebuilt every
    HTTPException as a fresh JSONResponse and dropped exc.headers, so
    Retry-After never reached a client. Only the login 429 and the authz
    gate's 503 raise HTTPException(headers=...) - the other backoff paths
    (rate_limiter, restore, library admission) build their response directly
    and never pass through an exception handler at all.

    The Origin header matters: it is what makes CORSMiddleware stamp the
    response, and proving Retry-After survives *alongside* the CORS pair is
    the whole point of deleting the handler that used to overwrite it.
    """
    server.auth._login_failures["testclient"] = (5, time.monotonic() + 30)

    client = TestClient(server.api)
    response = client.post(
        f"{API_PREFIX}/login",
        json={"username": "testuser", "password": "testpassword"},
        headers={"Origin": "http://localhost:5173"},
    )
    assert response.status_code == 429
    # The real backoff, not just any number: the lockout was armed for 30s.
    assert 28 <= int(response.headers["Retry-After"]) <= 31
    # CORSMiddleware still answers an allowed origin, Vary included.
    assert response.headers["access-control-allow-origin"] == "http://localhost:5173"
    assert response.headers["access-control-allow-credentials"] == "true"
    assert "Origin" in response.headers["vary"]


def test_login_lockout_is_per_source_address(server):
    """AN-3. Five wrong passwords from one address lock that address only.

    A second address keeps getting an ordinary 401 for a wrong password, not a
    429, so one source cannot hold the owner's login closed for everyone.
    """
    setup = TestClient(server.api).post(
        f"{API_PREFIX}/login",
        json={"username": "owner", "password": "ownerpassword"},
    )
    assert setup.status_code == 200, setup.text
    bad = {"username": "owner", "password": "wrong-password-for-lockout"}
    server.auth.reset_login_failures()
    try:
        locked = TestClient(server.api)
        for _ in range(5):
            assert locked.post(f"{API_PREFIX}/login", json=bad).status_code == 401
        assert locked.post(f"{API_PREFIX}/login", json=bad).status_code == 429

        other = TestClient(server.api, client=(LAN_IPV4, 5000))
        assert other.post(f"{API_PREFIX}/login", json=bad).status_code == 401
    finally:
        server.auth.reset_login_failures()


def test_login_lockout_ends_after_its_minute(server, monkeypatch):
    """AN-3. Five failures lock a source for 60 s, not until restart.

    Past the lockout the source gets one check: a wrong password is a 401 that
    re-arms the lockout, and the right password is a 200 that clears the count.
    """
    setup = TestClient(server.api).post(
        f"{API_PREFIX}/login",
        json={"username": "owner", "password": "ownerpassword"},
    )
    assert setup.status_code == 200, setup.text
    clock = {"now": time.monotonic()}
    monkeypatch.setattr(
        auth_module,
        "time",
        SimpleNamespace(monotonic=lambda: clock["now"], time=time.time),
    )
    bad = {"username": "owner", "password": "wrong-password-for-lockout"}
    good = {"username": "owner", "password": "ownerpassword"}
    client = TestClient(server.api)
    server.auth.reset_login_failures()
    try:
        for _ in range(5):
            assert client.post(f"{API_PREFIX}/login", json=bad).status_code == 401
        assert client.post(f"{API_PREFIX}/login", json=good).status_code == 429

        clock["now"] += 61
        assert client.post(f"{API_PREFIX}/login", json=bad).status_code == 401
        assert client.post(f"{API_PREFIX}/login", json=good).status_code == 429

        clock["now"] += 61
        assert client.post(f"{API_PREFIX}/login", json=good).status_code == 200
        assert "testclient" not in server.auth._login_failures
        assert client.post(f"{API_PREFIX}/login", json=bad).status_code == 401
    finally:
        server.auth.reset_login_failures()


def test_login_lockout_denies_cors_to_a_disallowed_origin(server):
    """Forwarding exc.headers must not become a way to widen CORS.

    The deleted handler merged a dict of headers into the response; anything
    that re-adds one has to keep this false, or an error body becomes readable
    cross-origin with credentials attached.
    """
    server.auth._login_failures["testclient"] = (5, time.monotonic() + 30)

    client = TestClient(server.api)
    response = client.post(
        f"{API_PREFIX}/login",
        json={"username": "testuser", "password": "testpassword"},
        headers={"Origin": "https://evil.example"},
    )
    assert response.status_code == 429
    assert response.headers["Retry-After"]
    assert "access-control-allow-origin" not in response.headers
