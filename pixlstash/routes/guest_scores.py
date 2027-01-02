"""Guest scoring routes.

READ-token users may submit star scores (0-5) for pictures.  Scores are stored
in the guest_session / guest_score tables and never touch picture.score.

POST /pictures/guest-scores  - write exception for READ tokens
GET  /pictures/guest-scores  - retrieve this session's scores (READ tokens)
"""

import re
import secrets
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, text
from sqlmodel import Session, select
from starlette.concurrency import run_in_threadpool

from pixlstash.database import DBPriority
from pixlstash.db_models.guest_score import GuestScore
from pixlstash.db_models.guest_session import GuestSession
from pixlstash.pixl_logging import get_logger
from pixlstash.routes._helpers import read_json_object
from pixlstash.utils.service.filter_helpers import fetch_scope_allowed_picture_ids

logger = get_logger(__name__)

_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_\-]{1,64}$")

# 90-day cookie lifetime in seconds
_COOKIE_MAX_AGE = 7_776_000


class GuestScoresResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    scores: dict[str, int] = {}


class GuestSessionClearedResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    ok: bool


class GuestScoresSubmitResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    ok: bool


def create_router(server) -> APIRouter:
    router = APIRouter()

    # ------------------------------------------------------------------
    # GET /pictures/guest-scores
    # ------------------------------------------------------------------

    @router.get("/pictures/guest-scores", response_model=GuestScoresResponse)
    def get_guest_scores(request: Request):
        """Return all scores submitted by this guest session.

        Requires a READ-scoped token.  The guest_session cookie must be present
        and valid (resolved by auth_middleware into request.state.guest_session_id).

        Returns:
            A JSON object ``{"scores": {"<picture_id>": <score>, ...}}``.
        """
        token_scope = getattr(request.state, "token_scope", None)
        if token_scope is None or token_scope.scope != "READ":
            raise HTTPException(status_code=403, detail="Requires a READ-scoped token")

        session_id: str | None = getattr(request.state, "guest_session_id", None)
        token_public_id: str | None = getattr(request.state, "token_public_id", None)
        if not session_id or token_public_id is None:
            return {"scores": {}}

        def fetch(session: Session):
            rows = session.exec(
                select(GuestScore)
                .join(GuestSession, GuestSession.session_id == GuestScore.session_id)
                .where(GuestScore.session_id == session_id)
                .where(GuestSession.token_public_id == token_public_id)
            ).all()
            return {str(row.picture_id): row.score for row in rows}

        scores = server.vault.db.run_immediate_read_task(fetch)
        return {"scores": scores}

    # ------------------------------------------------------------------
    # POST /pictures/guest-scores
    # ------------------------------------------------------------------

    @router.delete(
        "/pictures/guest-scores/session",
        response_model=GuestSessionClearedResponse,
    )
    def clear_guest_session(request: Request):
        """Clear the guest session cookies for this browser.

        Removes the ``guest_session`` and ``guest_session_active`` cookies so
        the browser starts a fresh anonymous session on the next page load.
        The scores stored in the database are retained (they may still be used
        for aggregate statistics); we simply sever the link between this browser
        and those scores.

        Requires a READ-scoped token.

        Returns:
            ``{"ok": true}``
        """
        token_scope = getattr(request.state, "token_scope", None)
        if token_scope is None or token_scope.scope != "READ":
            raise HTTPException(status_code=403, detail="Requires a READ-scoped token")

        response = JSONResponse({"ok": True})
        is_https = request.url.scheme == "https"
        cookie_kwargs = {"samesite": "lax", **({"secure": True} if is_https else {})}
        response.delete_cookie("guest_session", httponly=True, **cookie_kwargs)
        response.delete_cookie("guest_session_active", httponly=False, **cookie_kwargs)
        return response

    @router.post(
        "/pictures/guest-scores",
        response_model=GuestScoresSubmitResponse,
    )
    async def submit_guest_scores(request: Request):
        """Submit or update star scores for one or more pictures.

        This is the sole write endpoint accessible to READ-scoped tokens.

        Request body (JSON):
            session_id (str): Client-generated UUID (max 64 chars, ``[A-Za-z0-9_-]``).
            set_cookie (bool): When True the server sets persistent cookies.
            scores (dict[str, int]): Mapping of picture_id → score (0-5).
                At most 500 entries per request.

        Returns:
            ``{"ok": true}`` on success.

        Raises:
            400: Validation error (bad session_id, bad score value, too many entries).
            422: The body is not a JSON object.
            503: Too many concurrent active guest sessions (new session refused).
        """
        token_scope = getattr(request.state, "token_scope", None)
        if token_scope is None or token_scope.scope != "READ":
            raise HTTPException(status_code=403, detail="Requires a READ-scoped token")

        token_public_id: str = getattr(request.state, "token_public_id", None)
        if token_public_id is None:
            raise HTTPException(
                status_code=403, detail="No token_public_id on request state"
            )

        body = await read_json_object(request)

        # Validate session_id - rebind from the match group so the value used
        # downstream is the regex-validated string, not raw user input.
        _raw_session_id = body.get("session_id", "")
        _session_id_match = (
            _SESSION_ID_RE.fullmatch(_raw_session_id)
            if isinstance(_raw_session_id, str)
            else None
        )
        if _session_id_match is None:
            raise HTTPException(
                status_code=400,
                detail="session_id must be 1-64 characters [A-Za-z0-9_-]",
            )
        session_id = _session_id_match.group()

        set_cookie: bool = bool(body.get("set_cookie", False))
        # Generate a server-side opaque token now so no user-supplied value
        # ever flows into set_cookie().  Stored in the DB and used as the
        # cookie value, unless the session already has one; the client-supplied
        # session_id remains the DB PK.
        cookie_token: str | None = secrets.token_urlsafe(32) if set_cookie else None
        raw_scores: Any = body.get("scores", {})

        if not isinstance(raw_scores, dict):
            raise HTTPException(status_code=400, detail="scores must be an object")

        if len(raw_scores) > 500:
            raise HTTPException(
                status_code=400,
                detail="At most 500 scores may be submitted per request",
            )

        # Validate and coerce score entries
        validated_scores: dict[int, int] = {}
        for key, val in raw_scores.items():
            try:
                pic_id = int(key)
            except (TypeError, ValueError):
                raise HTTPException(
                    status_code=400,
                    detail=f"Picture id must be an integer, got: {key!r}",
                )
            if not isinstance(val, int) or not (0 <= val <= 5):
                raise HTTPException(
                    status_code=400,
                    detail=f"Score must be an integer 0-5, got {val!r} for picture {pic_id}",
                )
            validated_scores[pic_id] = val

        # Scope guard (BOLA): a READ-scoped share token may only score pictures
        # within its granted resource.  None == owner / unscoped == no filter.
        # Only the pictures scored here are read: many guests of one large share
        # score at the same moment, and each would read the whole share.
        scope_allowed = await run_in_threadpool(
            fetch_scope_allowed_picture_ids,
            server,
            request,
            among=validated_scores.keys(),
        )
        if scope_allowed is not None:
            validated_scores = {
                pid: score
                for pid, score in validated_scores.items()
                if pid in scope_allowed
            }

        # Resolve config limits
        max_stored = int(server._server_config.get("guest_max_stored_sessions", 1000))
        max_concurrent = int(
            server._server_config.get("guest_max_concurrent_sessions", 100)
        )

        now = datetime.now(timezone.utc)

        # The page makes up a new session_id on each visit; a returning guest's
        # cookie names the session their earlier scores are in.
        cookie_session_id = getattr(request.state, "guest_session_id", None)

        def handle_session(session: Session) -> tuple[str, str | None]:
            """Write the scores; return their session and its cookie value."""
            sid = session_id
            if cookie_session_id is not None:
                returning = session.get(GuestSession, cookie_session_id)
                # The cookie resolves whatever the token, and another share
                # link's session is not this guest's to write into.
                if (
                    returning is not None
                    and returning.token_public_id == token_public_id
                ):
                    sid = cookie_session_id
            existing = session.get(GuestSession, sid)

            if existing is None:
                # Brand-new session - check active concurrent limit first
                active_count = server.auth.count_active_guest_sessions(token_public_id)
                if active_count >= max_concurrent:
                    raise HTTPException(
                        status_code=503,
                        detail=(
                            "The PixlStash demo is very popular right now! "
                            "Please try again in a little while."
                        ),
                    )

                # FIFO eviction: the stored cap and the victim are both scoped to
                # this token, so one share link cannot evict another's sessions.
                total_count = session.exec(
                    select(func.count())
                    .select_from(GuestSession)
                    .where(GuestSession.token_public_id == token_public_id)
                ).one()
                if total_count >= max_stored:
                    oldest = session.exec(
                        select(GuestSession)
                        .where(GuestSession.token_public_id == token_public_id)
                        .order_by(GuestSession.created_at)
                        .limit(1)
                    ).first()
                    if oldest is not None:
                        session.delete(oldest)
                        session.flush()

                # Insert new GuestSession
                existing = GuestSession(
                    session_id=sid,
                    token_public_id=token_public_id,
                    created_at=now,
                    last_active_at=now,
                    cookie_token=cookie_token,
                )
                session.add(existing)
                session.flush()
            else:
                # Returning session - check it belongs to the same token to
                # prevent cross-token score writes via a replayed session_id.
                if existing.token_public_id != token_public_id:
                    raise HTTPException(
                        status_code=403,
                        detail="session_id belongs to a different share token",
                    )
                existing.last_active_at = now
                # The user may accept cookies on a later visit. A value already
                # handed out stays: the page can send its next score before
                # this response arrives, still carrying the cookie it has.
                if existing.cookie_token is None:
                    existing.cookie_token = cookie_token

            # Upsert scores using SQLite INSERT OR REPLACE
            for pic_id, score_val in validated_scores.items():
                session.exec(  # type: ignore[call-overload]
                    text(
                        "INSERT OR REPLACE INTO guest_score"
                        " (session_id, token_public_id, picture_id, score, scored_at)"
                        " VALUES (:sid, :tid, :pid, :score, :scored_at)"
                    ).bindparams(
                        sid=sid,
                        tid=token_public_id,
                        pid=pic_id,
                        score=score_val,
                        scored_at=now.isoformat(),
                    )
                )
            return sid, existing.cookie_token

        def _run(session: Session) -> tuple[str, str | None]:
            written = handle_session(session)
            session.commit()
            # Counted before the writer takes another guest's write, so a new
            # session arriving meanwhile sees this one against the cap.
            server.auth.record_guest_activity(written[0], token_public_id)
            return written

        # From here on, the session the scores went into and its cookie.
        session_id, cookie_token = await run_in_threadpool(
            server.vault.db.run_task, _run, priority=DBPriority.IMMEDIATE
        )

        logger.info(
            "[guest-scores] POST session=%r set_cookie=%r scores=%r",
            session_id,
            set_cookie,
            validated_scores,
        )

        response = JSONResponse({"ok": True})

        if set_cookie:
            # Secure flag: set when HTTPS; omit for plain HTTP (local dev)
            is_https = request.url.scheme == "https"
            logger.info(
                "[guest-scores] Setting cookies for session=%r is_https=%r",
                session_id,
                is_https,
            )
            # HttpOnly cookie - server-generated token, not the user-supplied
            # session_id, so no user-controlled value reaches set_cookie().
            response.set_cookie(
                "guest_session",
                cookie_token,
                httponly=True,
                max_age=_COOKIE_MAX_AGE,
                samesite="lax",
                **({"secure": True} if is_https else {}),
            )
            # Non-HttpOnly sentinel - JS reads this to detect consent without
            # being able to read the session_id itself
            response.set_cookie(
                "guest_session_active",
                "1",
                httponly=False,
                max_age=_COOKIE_MAX_AGE,
                samesite="lax",
                **({"secure": True} if is_https else {}),
            )

        return response

    return router
