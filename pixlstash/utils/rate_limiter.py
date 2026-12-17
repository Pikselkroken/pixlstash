"""Simple global rate limiter for unauthenticated routes.

Applied only to paths that don't require a session - the same set defined in
``pixlstash.auth.is_auth_excluded_path``.
Uses a sliding window per source address. Password login has its own bucket,
so share-link traffic cannot spend the owner's login allowance.

The limit/window are configurable via server-config, and the whole limiter can
be disabled (``disable_rate_limit``) for trusted environments such as the
Playwright e2e backend, where a fast test suite would otherwise trip the
global cap on public-asset requests.
"""

import threading
import time
from collections import OrderedDict, deque
from typing import Callable

from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.types import ASGIApp

from pixlstash.auth import is_auth_excluded_path

_LIMIT = 120  # max requests
_WINDOW = 60  # per this many seconds

# The built SPA bundle. One page load fetches well over ``_LIMIT`` of these, so
# counting them let a library switch's reload exhaust the global bucket and
# 429 the app's own JavaScript: a black window until the backend restarted.
# They are static files that guard nothing, so they are never counted.
_UNCOUNTED_PREFIXES: tuple[str, ...] = ("/assets/", "/scalar-assets/")

# Most (kind, source) buckets kept at once. Past this the least recently used
# bucket is dropped, so rotating source addresses cannot grow the table.
_MAX_TRACKED_BUCKETS = 4096


class RateLimitMiddleware(BaseHTTPMiddleware):
    """Global sliding-window rate limiter for unauthenticated routes.

    Authenticated routes are left unrestricted - the session requirement
    already gates them. Only public (auth-excluded) paths are counted.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        enabled: bool = True,
        limit: int | None = None,
        window: int | None = None,
    ) -> None:
        super().__init__(app)
        self._enabled = enabled
        # None → fall back to the module defaults at dispatch time, so tests
        # that patch ``_LIMIT`` / ``_WINDOW`` keep working. server.py passes
        # explicit values only when set in server-config; otherwise it passes
        # None so these module defaults (and the test hook) apply.
        self._limit = limit
        self._window_seconds = window
        self._buckets: OrderedDict[tuple[str, str], deque[float]] = OrderedDict()
        self._lock = threading.Lock()

    async def dispatch(self, request: Request, call_next: Callable):
        if not self._enabled:
            return await call_next(request)

        path = request.url.path

        is_public = is_auth_excluded_path(path)
        if not is_public or path.startswith(_UNCOUNTED_PREFIXES):
            return await call_next(request)

        limit = _LIMIT if self._limit is None else self._limit
        window = _WINDOW if self._window_seconds is None else self._window_seconds

        kind = "login" if path.rstrip("/").endswith("/login") else "public"
        source = request.client.host if request.client else "unknown"

        now = time.monotonic()
        with self._lock:
            cutoff = now - window
            key = (kind, source)
            events = self._buckets.get(key)
            if events is None:
                events = deque()
                self._buckets[key] = events
                if len(self._buckets) > _MAX_TRACKED_BUCKETS:
                    self._buckets.popitem(last=False)
            else:
                self._buckets.move_to_end(key)
            while events and events[0] < cutoff:
                events.popleft()
            if len(events) >= limit:
                return JSONResponse(
                    status_code=429,
                    content={"detail": "Too many requests. Please slow down."},
                    headers={"Retry-After": str(window)},
                )
            events.append(now)

        return await call_next(request)
