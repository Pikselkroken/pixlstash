"""Tests for the RateLimitMiddleware.

A minimal FastAPI app is used so tests run fast without a real Server instance.
``_LIMIT`` is patched to a small value to keep the tests short.
"""

from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import pixlstash.utils.rate_limiter as rl_module
from pixlstash.auth import AUTH_EXCLUDED_PATHS
from tests.network_vectors import LAN_IPV4, PRIVATE_10_IPV4


def _make_app() -> FastAPI:
    """Return a minimal app with only the rate-limit middleware registered."""
    app = FastAPI()
    app.add_middleware(rl_module.RateLimitMiddleware)

    # One public (unauthenticated) endpoint that is in AUTH_EXCLUDED_PATHS.
    @app.get("/api/v1/login")
    def fake_login():
        return {"ok": True}

    # A built SPA chunk, public like the login page.
    @app.get("/assets/{name}")
    def fake_asset(name: str):
        return {"ok": True}

    # A public, non-login endpoint: "/version" is in AUTH_EXCLUDED_PATHS.
    @app.get("/api/v1/version")
    def fake_version():
        return {"ok": True}

    # One authenticated endpoint that is NOT in AUTH_EXCLUDED_PATHS.
    @app.get("/api/v1/protected")
    def fake_protected():
        return {"ok": True}

    return app


@pytest.fixture()
def client():
    with patch.object(rl_module, "_LIMIT", 3):
        with TestClient(_make_app(), raise_server_exceptions=True) as c:
            yield c


def test_public_path_is_rate_limited(client):
    """Requests up to the limit succeed; the next one returns 429."""
    for _ in range(3):
        r = client.get("/login")
        assert r.status_code == 200

    r = client.get("/login")
    assert r.status_code == 429
    assert "Retry-After" in r.headers


def test_authenticated_path_is_not_rate_limited(client):
    """Authenticated paths bypass the limiter entirely."""
    assert "/protected" not in AUTH_EXCLUDED_PATHS

    for _ in range(20):
        r = client.get("/protected")
        assert r.status_code == 200


def test_spa_assets_are_not_counted(client):
    """A page load's many chunks neither get refused nor spend the bucket.

    One boot of the app fetches more chunks than the whole limit, so a reload
    after a library switch used to 429 its own JavaScript.
    """
    # Absolute, because conftest prefixes relative paths with /api/v1.
    for i in range(20):
        url = f"http://testserver/assets/chunk-{i}.js"
        assert client.get(url).status_code == 200

    for _ in range(3):
        assert client.get("/login").status_code == 200
    assert client.get("/login").status_code == 429


def test_window_expiry_resets_limit():
    """After the window elapses, the counter resets and requests go through again."""
    import time

    with patch.object(rl_module, "_LIMIT", 2), patch.object(rl_module, "_WINDOW", 1):
        app = _make_app()
        with TestClient(app) as c:
            # Exhaust the limit.
            assert c.get("/login").status_code == 200
            assert c.get("/login").status_code == 200
            assert c.get("/login").status_code == 429

            # Wait for the 1-second window to expire.
            time.sleep(1.1)

            # Counter should have reset - request succeeds again.
            assert c.get("/login").status_code == 200


PUBLIC_URL = "http://testserver/api/v1/version"
LOGIN_URL = "http://testserver/api/v1/login"


def test_public_bucket_is_per_source_address():
    """One address exhausting the public bucket does not refuse another address."""
    with patch.object(rl_module, "_LIMIT", 2):
        app = _make_app()
        with TestClient(app, client=(LAN_IPV4, 5000)) as spammer:
            for _ in range(2):
                assert spammer.get(PUBLIC_URL).status_code == 200
            assert spammer.get(PUBLIC_URL).status_code == 429
        with TestClient(app, client=(PRIVATE_10_IPV4, 5000)) as other:
            assert other.get(PUBLIC_URL).status_code == 200


def test_owner_login_has_its_own_bucket():
    """Public traffic from an address cannot spend that address's login allowance."""
    with patch.object(rl_module, "_LIMIT", 2):
        app = _make_app()
        with TestClient(app, client=(LAN_IPV4, 5000)) as client:
            for _ in range(2):
                assert client.get(PUBLIC_URL).status_code == 200
            assert client.get(PUBLIC_URL).status_code == 429
            assert client.get(LOGIN_URL).status_code == 200
            assert client.get(LOGIN_URL).status_code == 200
            assert client.get(LOGIN_URL).status_code == 429


def test_bucket_table_is_capped_least_recently_used():
    """N8. Rotating source addresses cannot grow the bucket table past its cap;
    the least recently used bucket is dropped first."""
    with patch.object(rl_module, "_MAX_TRACKED_BUCKETS", 3):
        app = _make_app()
        for i in range(1, 6):
            with TestClient(app, client=(f"100.64.0.{i}", 5000)) as client:
                assert client.get(PUBLIC_URL).status_code == 200
        node = app.middleware_stack
        while node is not None and not isinstance(node, rl_module.RateLimitMiddleware):
            node = getattr(node, "app", None)
        assert node is not None, "RateLimitMiddleware not in the stack"
        assert len(node._buckets) == 3
        assert ("public", "100.64.0.1") not in node._buckets
        assert ("public", "100.64.0.5") in node._buckets
