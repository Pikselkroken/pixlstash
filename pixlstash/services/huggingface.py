"""The owner's HuggingFace token, and which models need one (#4581).

**The token.** The owner makes their own read-only token on HuggingFace and
pastes it once. It is kept in one file beside the hub, for this account only,
like the Vast.ai key, and no route answers with it. A local training run is
given it as ``HF_TOKEN``; a rented run only when the owner allows it in
Vast.ai settings.

**Licences.** A gated model downloads only once its licence is accepted on
HuggingFace by the token's account; no API accepts it for them. PixlStash
links to the model's page and asks, with the token, whether one of its files
may be downloaded (:func:`access`).
"""

import os
import re
import threading
import time
from typing import Optional
from urllib.parse import quote

import requests

from pixlstash.pixl_logging import get_logger
from pixlstash.trusted_sqlite import create_private_file

logger = get_logger(__name__)

API_ORIGIN = "https://huggingface.co"
TOKEN_FILENAME = "huggingface.token"
# The form for a new token, with Read already picked.
NEW_TOKEN_URL = "https://huggingface.co/settings/tokens/new?tokenType=read"
TIMEOUT_S = 20
# Whether a model is gated changes rarely; asked once an hour at most.
GATED_TTL_S = 3600.0

_TOKEN_RE = re.compile(r"hf_[A-Za-z0-9]{20,200}")
_REPO_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*")

_token_path: Optional[str] = None
_token_lock = threading.Lock()
_gated_cache: dict[str, tuple[float, bool]] = {}


class HuggingFaceRefused(Exception):
    """HuggingFace said no, or could not be asked; the text is for the owner."""

    def __init__(self, message: str, status: Optional[int] = None) -> None:
        super().__init__(message)
        self.status = status


# ── The token ────────────────────────────────────────────────────────────────


def keep_token_in(folder: str) -> None:
    """Name the folder the token file lives in: the hub's. Called at start-up."""
    global _token_path
    _token_path = os.path.join(folder, TOKEN_FILENAME)


def is_token(text: str) -> bool:
    """Whether *text* has the shape of a HuggingFace access token."""
    return bool(_TOKEN_RE.fullmatch(text or ""))


def read_token() -> Optional[str]:
    """The stored token, or None when there is none."""
    if _token_path is None:
        return None
    with _token_lock:
        try:
            with open(_token_path, encoding="ascii") as handle:
                token = handle.read().strip()
            if is_token(token):
                return token
            raise ValueError("not a token")
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            logger.error(
                "The HuggingFace token file %s cannot be read, so runs go without "
                "it: %s",
                _token_path,
                type(exc).__name__,
            )
            return None


def store_token(token: str) -> None:
    """Replace the stored token, written beside the file and moved over it.

    Raises:
        ValueError: *token* is not a token's shape, so it is never kept.
        OSError: it could not be written for this account only.
    """
    if not is_token(token):
        raise ValueError("not a HuggingFace token")
    if _token_path is None:
        raise OSError("PixlStash has no folder to keep the HuggingFace token in.")
    staged = f"{_token_path}.new"
    with _token_lock:
        _delete(staged)
        try:
            with os.fdopen(create_private_file(staged, strict=True), "w") as handle:
                handle.write(token)
            os.replace(staged, _token_path)
        except BaseException:
            try:
                _delete(staged)
            except OSError as cleanup_exc:
                # Logged, not raised: the write's own failure is the cause.
                logger.error(
                    "The unfinished HuggingFace token file %s could not be removed: %s",
                    staged,
                    cleanup_exc,
                )
            raise


def forget_token() -> None:
    """Delete the stored token. Fine when there is none.

    Raises:
        OSError: it is still there.
    """
    if _token_path is None:
        return
    with _token_lock:
        _delete(f"{_token_path}.new")
        _delete(_token_path)


def _delete(path: str) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        logger.debug("No HuggingFace token file to delete at %s.", path)


# ── Asking HuggingFace ───────────────────────────────────────────────────────


def whoami(token: str) -> str:
    """The account name the token belongs to.

    Raises:
        HuggingFaceRefused: the token was refused, or HuggingFace could not
            be asked. The message never quotes the token.
    """
    data = _get("/api/whoami-v2", token)
    name = data.get("name")
    return name if isinstance(name, str) else ""


def gated(repo: str) -> bool:
    """Whether downloading *repo* needs an accepted licence and a token.

    A repo HuggingFace cannot be asked about counts as gated: a rented run
    must not start on a model it may not be able to download.
    """
    if not _REPO_RE.fullmatch(repo or ""):
        logger.warning("%r is not a HuggingFace repo id; treated as gated.", repo)
        return True
    now = time.monotonic()
    cached = _gated_cache.get(repo)
    if cached and now - cached[0] < GATED_TTL_S:
        return cached[1]
    try:
        data = _get(f"/api/models/{repo}", None)
    except HuggingFaceRefused as exc:
        logger.warning("Could not ask HuggingFace whether %s is gated: %s", repo, exc)
        return True
    answer = data.get("gated") not in (False, None)
    _gated_cache[repo] = (now, answer)
    return answer


def model_url(repo: str) -> str:
    """The model's page, where its licence is accepted."""
    return f"{API_ORIGIN}/{repo}"


def access(repo: str, token: Optional[str]) -> str:
    """Whether the token's account may download *repo*.

    Returns:
        ``"open"`` (not gated), ``"accepted"``, ``"needs_licence"`` (gated and
        not accepted, or the token was refused), ``"no_token"`` (gated, no
        token stored) or ``"unknown"`` (HuggingFace could not be asked).
    """
    if not _REPO_RE.fullmatch(repo or ""):
        # Never send the token on a path built from something not a repo id.
        logger.warning("%r is not a HuggingFace repo id; not asked about.", repo)
        return "unknown"
    if not gated(repo):
        return "open"
    if not token:
        return "no_token"
    try:
        info = _get(f"/api/models/{repo}", None)
    except HuggingFaceRefused as exc:
        logger.warning("Could not read %s from HuggingFace: %s", repo, exc)
        return "unknown"
    # A file the licence guards: anything but the card and the licence text.
    files = [
        s.get("rfilename")
        for s in info.get("siblings") or []
        if isinstance(s, dict) and isinstance(s.get("rfilename"), str)
    ]
    guarded = next(
        (
            f
            for f in files
            if f not in ("README.md", "LICENSE.md", "LICENSE", ".gitattributes")
        ),
        None,
    )
    if guarded is None:
        return "unknown"
    try:
        response = requests.head(
            f"{API_ORIGIN}/{repo}/resolve/main/{quote(guarded)}",
            headers={"Authorization": f"Bearer {token}"},
            timeout=TIMEOUT_S,
            allow_redirects=False,
        )
    except requests.RequestException as exc:
        logger.warning(
            "HuggingFace could not be reached for %s: %s", repo, type(exc).__name__
        )
        return "unknown"
    if response.status_code in (401, 403):
        return "needs_licence"
    if response.status_code < 400:
        return "accepted"
    logger.warning("HuggingFace answered %s for %s.", response.status_code, repo)
    return "unknown"


def _get(path: str, token: Optional[str]) -> dict:
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        response = requests.get(
            f"{API_ORIGIN}{path}",
            headers=headers,
            timeout=TIMEOUT_S,
            allow_redirects=False,
        )
    except requests.RequestException as exc:
        logger.warning(
            "HuggingFace could not be reached for %s: %s", path, type(exc).__name__
        )
        # Not chained: the request it carries holds the token in its headers.
        raise HuggingFaceRefused(
            "HuggingFace could not be reached. Try again soon."
        ) from None
    if response.status_code in (401, 403):
        raise HuggingFaceRefused(
            "HuggingFace did not accept this token. Check it on your tokens page.",
            status=response.status_code,
        )
    if not response.ok:
        logger.warning("HuggingFace answered %s to %s.", response.status_code, path)
        raise HuggingFaceRefused(
            f"HuggingFace answered with an error ({response.status_code}).",
            status=response.status_code,
        )
    try:
        data = response.json()
    except ValueError as exc:
        logger.warning("HuggingFace's answer to %s was not JSON: %s", path, exc)
        raise HuggingFaceRefused(
            "HuggingFace gave an answer PixlStash could not read."
        ) from exc
    if not isinstance(data, dict):
        raise HuggingFaceRefused("HuggingFace gave an answer PixlStash could not read.")
    return data
