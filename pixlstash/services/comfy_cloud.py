"""Comfy Cloud as one more ComfyUI to run on.

A Comfy Cloud connection is an ordinary ``user.comfyui_connections`` entry whose
address is :data:`ORIGIN`. It speaks another API than a ComfyUI of the owner's:
every call carries the account's API key, a picture is an *asset* with an id
rather than a file name, and a run is a *job* that is polled, with no socket.
``comfyui_service`` asks :func:`is_cloud` at each of its calls and hands a Cloud
address over to this module, which answers in ComfyUI's own shapes, so what
follows a run does not know the difference.

Jobs, assets and cancelling use the v2 API. Node definitions and the key check
use the older ``/api`` paths, which v2 has no equivalent of.

**The key.** Kept in one file beside the hub, for this account only, outside
the hub and every library so that no backup or library copy carries it. No
route answers with it. It is sent only to :data:`ORIGIN`, in a header, and never
along a redirect: a picture's bytes come from a signed address on a storage
host, which is asked without it.
"""

import json
import os
import re
import threading
import time
from typing import Callable, Optional
from urllib.parse import quote, urlsplit

import requests
import urllib3
from fastapi import HTTPException

from pixlstash.pixl_logging import get_logger, redact_queries
from pixlstash.trusted_sqlite import create_private_file

logger = get_logger(__name__)

ORIGIN = "https://cloud.comfy.org"
URL = f"{ORIGIN}/"
NAME = "Comfy Cloud"
KEY_FILENAME = "comfy-cloud.key"

TIMEOUT_S = 30
# Cloud reads the whole picture before it answers, and allows ten minutes.
UPLOAD_TIMEOUT_S = 300
# One write of a model to storage: to connect, then the longest silence.
MODEL_PUT_TIMEOUT_S = (15, 600)
# How long Cloud may leave a question about a model it is taking in unanswered.
TASK_SILENCE_S = 60.0
MODELS_PER_PAGE = 500
# Past either, the list is not one an account has: it is refused, not waited on.
MAX_MODEL_PAGES = 40
OWN_MODELS_S = 60.0
# How long Cloud may take to add an uploaded model before we stop asking.
TASK_LIMIT_S = 1800.0
# How often a job is asked about: Cloud limits how often a caller may ask.
POLL_S = 2.0
# How long to go on asking after a run, or for its pictures, while Cloud does not
# answer. The run is paid for, and it goes on there whether or not we hear of it.
UNANSWERED_LIMIT_S = 1800.0
# The longest pause between two such questions, also when Cloud names a longer
# one: an Abort is only seen in between.
MAX_PAUSE_S = 60.0
MAX_ERROR_CHARS = 300
# Comfy's own rate for showing dollars as credits.
CREDITS_PER_USD = 211
# Past this an amount is no balance; NaN and infinity are not below it either.
MAX_BALANCE_CENTS = 10**12
MAX_SEARCHED_CHARS = 4000
# A node's own error can be a long one, and its end is often what matters less.
MAX_JOB_ERROR_CHARS = 4000

# What an uploaded picture is called in a graph until the graph is sent, when
# it becomes the asset reference Cloud reads. A plain string, because that is
# what every place that writes a picture into a graph writes.
_ASSET_PREFIX = "comfy-cloud-asset:"
_ID_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z_-]{0,127}")
# Cloud does not say what an upload's id looks like, so a few signs more.
_UPLOAD_ID_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z_.:=~-]{0,511}")
# Bounded: a long run of letters is searched from each of them otherwise.
_ADDRESS_RE = re.compile(r"(?<![A-Za-z0-9+.-])[A-Za-z][A-Za-z0-9+.-]{0,20}://\S+")
_STORAGE_HEADER_RE = re.compile(
    r"(?i)content-(type|md5|disposition|encoding|language)|cache-control"
    r"|if-none-match|x-(goog|amz|ms)-[a-z0-9-]+"
)
# An API key as it is pasted: printable, no spaces, so it fits one header.
_KEY_RE = re.compile(r"[!-~]{8,512}")

_JOB_GOING = {"queued", "running", "canceling"}
_JOB_ENDED = {"succeeded", "failed", "canceled", "expired"}
# A state neither of them names may be an ending as well, so a run is not
# followed through one for ever.
UNKNOWN_STATE_LIMIT_S = 1800.0
LOST_RUN = (
    "Comfy Cloud no longer says how this run is going. It may still go on there "
    "and cost credits: look on the Comfy Cloud page."
)
MAY_HAVE_STARTED = (
    "The run may have started there all the same: look on the Comfy Cloud page "
    "before you run it again."
)
RUN_DONE_THERE = (
    "The run itself is finished: look for its pictures on the Comfy Cloud page."
)
# By job: the unknown state it was last seen in and since when, and the jobs
# the owner asked to stop. Dropped as the job ends in a state known here; one
# that never does leaves its id until a restart.
_unknown_states: dict[str, tuple[str, float]] = {}
_stop_asked: set[str] = set()

_key_path: Optional[str] = None
_key_lock = threading.Lock()
# Held over the key *and* its connection while either changes, so a connect
# during a remove cannot leave a key that no connection shows.
changing = threading.Lock()


class CloudRefused(Exception):
    """Comfy Cloud said no, or could not be asked; the text is for the owner.

    ``status`` is None when there was no answer to read one from.
    ``retry_after`` is how many seconds Cloud asked us to wait, if it did.
    ``final`` marks a failure that asking again cannot mend, whatever the status.
    """

    def __init__(
        self,
        message: str,
        status: Optional[int] = None,
        retry_after: Optional[float] = None,
        final: bool = False,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after
        self.final = final


class Patience:
    """How long Cloud is asked again about a run that is paid for.

    One per question. The pauses are added up rather than read off a clock, so
    a computer that slept through the outage has not used the time up.
    """

    def __init__(self) -> None:
        self._tries = 0
        self._waited = 0.0

    def pause(self, refusal: CloudRefused) -> Optional[float]:
        """Seconds to wait before Cloud is asked again, or None to give up: the
        refusal will not pass, or ``UNANSWERED_LIMIT_S`` is used up.

        No answer, 429 and a 5xx may pass. The pause grows from ``POLL_S`` and
        is never shorter than Cloud's own ``Retry-After``.
        """
        status = refusal.status
        if refusal.final or (status is not None and status != 429 and status < 500):
            return None
        if self._waited >= UNANSWERED_LIMIT_S:
            return None
        grown = POLL_S * 2 ** min(self._tries, 4)
        pause = min(max(grown, refusal.retry_after or 0.0), MAX_PAUSE_S)
        self._tries += 1
        self._waited += pause
        return pause


def is_cloud(url: Optional[str]) -> bool:
    """Whether *url* is Comfy Cloud itself: its scheme, host and port exactly."""
    try:
        given, cloud = urlsplit(str(url or "").strip()), urlsplit(ORIGIN)
        default = {"http": 80, "https": 443}
        return (
            given.scheme.lower() == cloud.scheme
            and (given.hostname or "").lower() == cloud.hostname
            and (given.port or default.get(given.scheme))
            == (cloud.port or default[cloud.scheme])
            and given.username is None
            and given.path.strip("/") == ""
        )
    except ValueError as exc:
        logger.debug("Not a web address, so not Comfy Cloud: %s", exc)
        return False


# ── The key ──────────────────────────────────────────────────────────────────


def keep_key_in(folder: str) -> None:
    """Name the folder the key file lives in: the hub's. Called at start-up."""
    global _key_path
    _key_path = os.path.join(folder, KEY_FILENAME)


def read_key() -> Optional[str]:
    """The stored key, or None when Comfy Cloud is not connected."""
    if _key_path is None:
        return None
    with _key_lock:
        try:
            with open(_key_path, encoding="ascii") as handle:
                key = handle.read().strip()
            if _KEY_RE.fullmatch(key):
                return key
            # Not sent: requests would put it in the error it raises.
            raise ValueError("not an API key")
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            logger.error(
                "The Comfy Cloud key file %s cannot be read, so nothing runs "
                "on Comfy Cloud until it is connected again: %s",
                _key_path,
                type(exc).__name__,
            )
            return None


def store_key(key: str) -> None:
    """Replace the stored key. Written beside the file and moved over it, so a
    failure leaves the old one whole.

    Raises:
        OSError: it could not be written for this account only.
    """
    if _key_path is None:
        raise OSError("PixlStash has no folder to keep the Comfy Cloud key in.")
    staged = f"{_key_path}.new"
    with _key_lock:
        try:
            os.unlink(staged)
        except FileNotFoundError:
            logger.debug("No earlier unfinished Comfy Cloud key file.")
        try:
            with os.fdopen(create_private_file(staged, strict=True), "w") as handle:
                handle.write(key)
            os.replace(staged, _key_path)
        except BaseException:
            _delete(staged)
            raise


def _delete(path: str) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        logger.debug("No Comfy Cloud key to delete at %s.", path)


def forget_key() -> None:
    """Delete the stored key, and what an unfinished store left of one. Fine
    when there is none.

    Raises:
        OSError: it is still there.
    """
    if _key_path is None:
        return
    with _key_lock:
        _delete(f"{_key_path}.new")
        _delete(_key_path)


# ── One request ──────────────────────────────────────────────────────────────


class _KeyHeader(requests.auth.AuthBase):
    """Puts the key on one request. An ``auth`` object rather than a header, so
    a ``.netrc`` entry cannot take its place."""

    def __init__(self, key: Optional[str], v2: bool) -> None:
        self._key, self._v2 = key, v2

    def __call__(self, request):
        if self._key is None:
            request.headers.pop("Authorization", None)
        elif self._v2:
            request.headers["Authorization"] = f"Bearer {self._key}"
        else:
            request.headers["X-API-Key"] = self._key
        return request


def _quoted(
    text: str, key: Optional[str], limit: int = MAX_ERROR_CHARS
) -> Optional[str]:
    """Words of Cloud's as the log and the owner's screen may have them: short,
    without an address or the values of a query (a signed one opens the file),
    and None when *key* is in them."""
    text = text.encode("utf-8", "replace").decode("utf-8")
    if key and key in text:
        return None
    # Cut before it is searched as well: Cloud decides how long it is.
    text = _ADDRESS_RE.sub("(address)", text[:MAX_SEARCHED_CHARS])
    return " ".join(redact_queries(text).split())[:limit]


def _message_of(response: requests.Response, key: str) -> str:
    """Cloud's own account of a refusal, short, or ``""``.

    It reaches the log and the owner's screen, the key neither, so words with
    the key in them are not quoted. Looked for once decoded: a JSON body can
    spell it with escapes.
    """
    try:
        body = response.json()
    except (ValueError, RecursionError):
        return ""
    if not isinstance(body, dict):
        return ""
    error = body.get("error")
    said = error.get("message") if isinstance(error, dict) else error
    said = said or body.get("message")
    return (_quoted(said, key) or "") if isinstance(said, str) else ""


def _code_of(response: requests.Response) -> Optional[str]:
    """The ``code`` of Cloud's error body, at its top or under ``error``."""
    try:
        body = response.json()
    except (ValueError, RecursionError):
        return None
    if not isinstance(body, dict):
        return None
    error = body.get("error")
    code = body.get("code") or (error.get("code") if isinstance(error, dict) else None)
    return code if isinstance(code, str) else None


def _retry_after(response: requests.Response) -> Optional[float]:
    """The seconds of a ``Retry-After`` header; None for none, or a date."""
    said = (response.headers.get("Retry-After") or "").strip()
    return float(said) if re.fullmatch(r"[0-9]{1,6}", said) else None


def _refusal(response: requests.Response, doing: str, key: str) -> CloudRefused:
    status = response.status_code
    if _code_of(response) == _PRIVATE_MODELS_DISABLED:
        # Cloud's word outranks what the plan was read as.
        _own_models_by_key[key] = (False, time.monotonic())
        return CloudRefused(NO_OWN_MODELS, status)
    said = _message_of(response, key)
    if status == 401:
        text = "Comfy Cloud did not accept the API key. Check it, or use a new one"
    elif status == 402:
        text = "The Comfy Cloud account has no credits left"
    elif status == 403:
        text = "Comfy Cloud does not allow this with the API key"
    elif status == 413:
        text = "That file is too large for Comfy Cloud"
    elif status == 429:
        text = "Comfy Cloud is not taking more work from this account right now"
    else:
        text = f"Comfy Cloud could not {doing} (HTTP {status})"
    return CloudRefused(
        f"{text}: {said}" if said else f"{text}.", status, _retry_after(response)
    )


def _call(
    method: str,
    path: str,
    doing: str,
    *,
    key: Optional[str] = None,
    timeout: float = TIMEOUT_S,
    ok: tuple[int, ...] = (200, 201),
    **kwargs,
) -> requests.Response:
    """One request to Comfy Cloud with the key, redirects never followed.

    Goes through the system's proxy where there is one, as any request to the
    internet does.

    Raises:
        CloudRefused: no key is stored, Cloud did not answer, or the answer is
            not one of *ok*.
    """
    key = key or read_key()
    if key is None:
        raise CloudRefused("Comfy Cloud is not connected: it has no API key.", 401)
    try:
        response = requests.request(
            method,
            f"{ORIGIN}{path}",
            auth=_KeyHeader(key, path.startswith("/api/v2/")),
            timeout=timeout,
            allow_redirects=False,
            **kwargs,
        )
    # ValueError too: requests reads a redirect's address even when it does not
    # follow it, and a malformed one raises that. It does not pass.
    except (requests.RequestException, ValueError) as exc:
        logger.warning("Comfy Cloud %s %s failed: %s", method, path, exc)
        raise CloudRefused(
            "Comfy Cloud did not answer.", final=isinstance(exc, ValueError)
        ) from exc
    if response.status_code not in ok:
        refusal = _refusal(response, doing, key)
        logger.warning(
            "Comfy Cloud %s %s returned %s: %s",
            method,
            path,
            response.status_code,
            refusal,
        )
        raise refusal
    return response


def _json(response: requests.Response, doing: str) -> dict:
    try:
        body = response.json()
    except (ValueError, RecursionError) as exc:
        raise CloudRefused(f"Comfy Cloud could not {doing}: no JSON.") from exc
    if not isinstance(body, dict):
        raise CloudRefused(f"Comfy Cloud could not {doing}: not a JSON object.")
    return body


def _as_http(refusal: CloudRefused) -> HTTPException:
    return HTTPException(status_code=502, detail=str(refusal))


# ── Connecting ───────────────────────────────────────────────────────────────


def check_key(key: str) -> None:
    """Ask Comfy Cloud whether it knows *key*; starts nothing, costs nothing.

    Raises:
        ValueError: *key* cannot be an API key.
        CloudRefused: Cloud did not accept it, or did not answer.
    """
    if not _KEY_RE.fullmatch(key):
        raise ValueError(
            "That does not look like an API key. Copy the whole key, "
            "without spaces or line breaks."
        )
    _call("GET", "/api/user", "check the key", key=key)


def probe() -> dict:
    """What ``probe_comfyui`` answers, for Comfy Cloud and the stored key."""
    result = {
        "reachable": True,
        "url": URL,
        "version": None,
        "detail": None,
        "listens_on_network": None,
        "gpu": None,
        "vram_mb": None,
    }
    try:
        _call("GET", "/api/user", "check the key", timeout=10)
    except CloudRefused as exc:
        result["reachable"], result["detail"] = False, str(exc)
    return result


def object_info_text(timeout: float) -> str:
    """The body of Cloud's ``GET /api/object_info``, unparsed.

    Raises:
        RuntimeError: as ``fetch_object_info`` raises.
    """
    try:
        return _call("GET", "/api/object_info", "list its nodes", timeout=timeout).text
    except CloudRefused as exc:
        raise RuntimeError(str(exc)) from exc


# ── Credits ──────────────────────────────────────────────────────────────────


def credits_left() -> Optional[int]:
    """The credits the account has left, rounded towards zero, or None when
    Cloud names no balance.

    Raises:
        CloudRefused: Cloud did not say.
    """
    usage = _json(
        _call(
            "GET",
            "/api/billing/usage/timeseries",
            "say how many credits are left",
            params={"months": 1, "group_by": "product"},
            timeout=10,
        ),
        "say how many credits are left",
    )
    summary = usage.get("summary")
    balance = summary.get("balance") if isinstance(summary, dict) else None
    if not isinstance(balance, dict):
        return None
    # The total, then its parts: a total of 0 beside a part that is not has
    # been seen, and is not an empty account. Cents, whatever the names say.
    amounts = [
        float(amount)
        for field in (
            "amount_micros",
            "prepaid_balance_micros",
            "cloud_credit_balance_micros",
        )
        if isinstance(amount := balance.get(field), (int, float))
        and not isinstance(amount, bool)
        and abs(amount) < MAX_BALANCE_CENTS
    ]
    if not amounts:
        return None
    cents = next((amount for amount in amounts if amount), 0)
    return int(cents * CREDITS_PER_USD / 100)


# ── The plan ─────────────────────────────────────────────────────────────────

# The plans whose pricing page says "Not included: Import your own models".
_PLANS_WITHOUT_OWN_MODELS = {"FREE", "STANDARD"}
_PLANS_WITH_OWN_MODELS = {"CREATOR", "PRO"}
# Asked on every pre-flight, so remembered; long enough to spare Cloud, short
# enough that an upgrade shows soon.
PLAN_KEEP_S = 300.0
PLAN_REFUSED_KEEP_S = 10.0
# What Cloud answers an upload when the plan has no private models.
_PRIVATE_MODELS_DISABLED = "PRIVATE_MODELS_DISABLED"
NO_OWN_MODELS = (
    "Your Comfy Cloud plan does not include your own models, so this LoRA "
    "cannot be used there. This is Comfy Cloud's rule, not PixlStash's: its "
    "Creator and Pro plans include them."
)
# By key: whether its plan takes the owner's own models, and when that was learnt.
_own_models_by_key: dict[str, tuple[Optional[bool], float]] = {}


def own_models_allowed() -> Optional[bool]:
    """Whether the account's plan lets it import its own models (LoRAs); None
    when not known, which never stops a run: Cloud's own refusal then says."""
    key = read_key()
    if key is None:
        return None
    known = _own_models_by_key.get(key)
    if known is not None:
        # Soon asked again when the answer was no: the owner may have signed up.
        keep = PLAN_REFUSED_KEEP_S if known[0] is False else PLAN_KEEP_S
        if time.monotonic() - known[1] < keep:
            return known[0]
    allowed = None
    try:
        tier = _json(
            _call(
                "GET",
                "/api/billing/status",
                "say which plan it has",
                key=key,
                timeout=10,
            ),
            "say which plan it has",
        ).get("subscription_tier")
        if not isinstance(tier, str):
            pass
        elif tier in _PLANS_WITHOUT_OWN_MODELS:
            allowed = False
        elif tier in _PLANS_WITH_OWN_MODELS:
            allowed = True
    except CloudRefused as exc:
        logger.warning(
            "Not known whether the Comfy Cloud plan takes the owner's own "
            "LoRAs, so a run is not stopped for it: %s",
            exc,
        )
    _own_models_by_key[key] = (allowed, time.monotonic())
    return allowed


# ── Saved workflows ──────────────────────────────────────────────────────────

MAX_WORKFLOW_BYTES = 16 * 1024 * 1024
READ_WORKFLOW_S = 60.0


def _workflow_path(folder: str, name: str) -> str:
    return f"/api/userdata/{quote(f'workflows/{folder}/{name}.json', safe='')}"


class WorkflowRefused(CloudRefused):
    """The workflow is on the account, and is not taken as it is."""


def save_workflow(folder: str, name: str, document: dict) -> None:
    """Save *document* among the account's workflows, over the one there.

    Raises:
        CloudRefused: Cloud did not take it.
    """
    body = json.dumps(document).encode("utf-8")
    if len(body) > MAX_WORKFLOW_BYTES:
        # It could not be read back.
        raise CloudRefused("This workflow is too large to open on Comfy Cloud.")
    _call(
        "POST",
        _workflow_path(folder, name),
        "save the workflow",
        params={"overwrite": "true"},
        data=body,
        headers={"Content-Type": "application/octet-stream"},
    )


def read_workflow(folder: str, name: str) -> Optional[dict]:
    """A workflow saved on the account, or ``None`` when it is not there.

    Raises:
        CloudRefused: Cloud did not answer, or not with a workflow.
    """
    doing = "read the workflow back"
    try:
        response = _call("GET", _workflow_path(folder, name), doing, stream=True)
    except CloudRefused as exc:
        if exc.status == 404:
            return None
        raise
    body = bytearray()
    give_up_at = time.monotonic() + READ_WORKFLOW_S
    try:
        with response:
            # What has come so far, not a whole piece of it: the clock is read.
            while chunk := response.raw.read1(64 * 1024, decode_content=True):
                body += chunk
                if len(body) > MAX_WORKFLOW_BYTES:
                    raise WorkflowRefused(
                        "The workflow on Comfy Cloud is too large to bring back."
                    )
                if time.monotonic() > give_up_at:
                    raise CloudRefused(f"Comfy Cloud could not {doing}: too slow.")
    except (requests.RequestException, urllib3.exceptions.HTTPError, OSError) as exc:
        logger.warning("Comfy Cloud stopped sending a workflow: %s", type(exc).__name__)
        raise CloudRefused("Comfy Cloud did not answer.") from exc
    response._content = bytes(body)
    try:
        document = _json(response, doing)
    except CloudRefused as exc:
        raise WorkflowRefused(str(exc)) from exc
    # Its words are shown and logged, and the key is in neither. Read first: a
    # body may spell it with escapes.
    try:
        said = json.dumps(document, ensure_ascii=False)
    except RecursionError as exc:
        raise WorkflowRefused(
            "The workflow on Comfy Cloud is nested too deeply."
        ) from exc
    if (key := read_key()) and key in said:
        raise WorkflowRefused(
            "The workflow on Comfy Cloud has your Comfy Cloud API key in it, so it "
            "is not brought back. Take the key out there and save it."
        )
    return document


# ── The owner's own models ───────────────────────────────────────────────────


def own_models() -> list[tuple[str, str]]:
    """``(folder, name)`` of every model in the account's own library.

    ``object_info`` lists the models Cloud ships and never these, though a run
    loads both by name. A refusal (an account with no library) is logged and
    reads as none; no answer is raised, since the owner's models would
    otherwise read as missing.

    Raises:
        RuntimeError: Cloud could not say.
    """
    found: list[tuple[str, str]] = []
    offset = 0
    began = time.monotonic()
    for _page in range(MAX_MODEL_PAGES):
        if time.monotonic() - began > OWN_MODELS_S:
            break
        try:
            page = _json(
                _call(
                    "GET",
                    "/api/assets",
                    "list your models",
                    params={
                        "include_tags": "models",
                        "workspace_library": "true",
                        "include_public": "false",
                        "limit": MODELS_PER_PAGE,
                        "offset": offset,
                    },
                ),
                "list your models",
            )
        except CloudRefused as exc:
            if exc.status in {400, 403, 404}:
                logger.warning(
                    "Comfy Cloud lists no models of this account's own, so only "
                    "the ones it ships are offered: %s",
                    exc,
                )
                return found
            raise RuntimeError(str(exc)) from exc
        rows = page.get("assets")
        rows = rows if isinstance(rows, list) else []
        for row in rows:
            if not isinstance(row, dict):
                continue
            # What a loader takes for it, where Cloud says so.
            name = row.get("loader_path") or row.get("name")
            tags = row.get("tags")
            # A name no text file could hold is no file's, and breaks an answer.
            if (
                isinstance(name, str)
                and name
                and name.encode("utf-8", "ignore").decode("utf-8") == name
                and isinstance(tags, list)
            ):
                found += [(t, name) for t in tags if isinstance(t, str)]
        offset += len(rows)
        if not rows or page.get("has_more") is not True:
            return found
    logger.warning("Comfy Cloud's list of models did not end after %d rows.", offset)
    raise RuntimeError("Comfy Cloud could not list your models: the list has no end.")


def _usable_id(value, key: str) -> bool:
    """Whether *value* can stand in a request's path, and so in the log."""
    return (
        isinstance(value, str)
        and _UPLOAD_ID_RE.fullmatch(value) is not None
        and key not in value
    )


def send_model(name: str, size: int, folder: str, body, key: str) -> str:
    """Put one model file on Cloud's storage; the id to take it in with.

    *body* is read to its end; *key* is the account it is for. The storage host gets it at a signed address,
    without the key, over https only, and may not send us on.

    Raises:
        CloudRefused: Cloud or its storage did not take it.
    """
    doing = "take the file"
    start = _json(
        _call(
            "POST",
            "/api/assets/uploads",
            doing,
            key=key,
            json={
                "filename": name,
                "size_bytes": size,
                "tags": ["models", folder],
                "resumable": False,
            },
        ),
        doing,
    )
    upload_id, signed = start.get("upload_id"), start.get("upload_url")
    headers = start.get("headers")
    if (
        not _usable_id(upload_id, key)
        or not isinstance(signed, str)
        or not signed.startswith(f"{urlsplit(ORIGIN).scheme}://")
        or not isinstance(headers, dict)
        or not all(isinstance(value, str) for value in headers.values())
    ):
        logger.warning("Comfy Cloud named no usable address for the file %s", name)
        raise CloudRefused("Comfy Cloud named no safe address for the file.")
    # What a signed address can ask for; the rest (Host, the framing, a login)
    # is not Cloud's to set.
    sent = {k: v for k, v in headers.items() if _STORAGE_HEADER_RE.fullmatch(k)}
    if len(sent) < len(headers):
        logger.info(
            "%d headers Comfy Cloud named for its storage were not sent.",
            len(headers) - len(sent),
        )
    try:
        # Streamed: only the status is read, so an endless answer holds nothing.
        with requests.put(
            signed,
            data=body,
            headers=sent,
            auth=_KeyHeader(None, False),
            timeout=MODEL_PUT_TIMEOUT_S,
            allow_redirects=False,
            stream=True,
        ) as stored:
            status = stored.status_code
    except (requests.RequestException, ValueError) as exc:
        # Not the exception: its text holds the signed address.
        logger.warning(
            "The file %s could not be sent to Comfy Cloud's storage: %s",
            name,
            type(exc).__name__,
        )
        raise CloudRefused("Comfy Cloud's storage did not take the file.") from None
    if not 200 <= status < 300:
        logger.warning(
            "Comfy Cloud's storage returned %s for the file %s",
            status,
            name,
        )
        raise CloudRefused(f"Comfy Cloud's storage answered HTTP {status}.")
    return upload_id


def take_in_model(
    upload_id: str, name: str, folder: str, key: str, stopped: Callable[[], bool]
) -> None:
    """Have Cloud add a file :func:`send_model` sent to the account's models,
    and wait until it has, or *stopped* says nobody waits any more.

    Raises:
        CloudRefused: it did not, or not in time.
    """
    doing = "add the file to your models"
    if stopped():
        raise CloudRefused("Nobody waits for the file any more.")
    task_id = _json(
        _call(
            "POST",
            f"/api/assets/uploads/{quote(upload_id, safe='')}/complete",
            doing,
            key=key,
            ok=(200, 201, 202),
            json={"filename": name, "tags": ["models", folder]},
        ),
        doing,
    ).get("task_id")
    if not _usable_id(task_id, key):
        raise CloudRefused(f"Comfy Cloud could not {doing}: it named no task.")
    began = answered = time.monotonic()
    while not stopped():
        if time.monotonic() - began > TASK_LIMIT_S:
            raise CloudRefused(
                "Comfy Cloud has the file but has not added it to your models "
                f"after {TASK_LIMIT_S / 60:.0f} minutes. It may still do so."
            )
        try:
            task = _json(
                _call("GET", f"/api/tasks/{quote(task_id, safe='')}", doing, key=key),
                doing,
            )
        except CloudRefused as exc:
            passing = exc.status is None or exc.status == 429 or exc.status >= 500
            if not passing or time.monotonic() - answered > TASK_SILENCE_S:
                raise
        else:
            answered = time.monotonic()
            status = task.get("status")
            result = task.get("result")
            result = result if isinstance(result, dict) else {}
            if status == "completed" and result.get("success") is not False:
                return
            if status in {"completed", "failed", "cancelled"}:
                why = task.get("error_message") or result.get("error") or status
                said = _quoted(str(why), key)
                if said is None:
                    said = "its reason is not shown: it has your API key in it"
                raise CloudRefused(f"Comfy Cloud could not {doing}: {said}")
        time.sleep(POLL_S)
    raise CloudRefused("Nobody waits for the file any more.")


# ── A run ────────────────────────────────────────────────────────────────────


def _is_id(value: str) -> bool:
    """Whether *value* can name a job or a file: it goes into a request's path,
    the log and the run's record, so never with the key in it."""
    key = read_key()
    return _ID_RE.fullmatch(value) is not None and not (key and key in value)


def upload(file_path: str, name: str, mime_type: str) -> str:
    """Upload one picture; the name to write into a graph for it."""
    try:
        with open(file_path, "rb") as handle:
            # `file` last: Cloud reads no field that comes after it.
            answer = _json(
                _call(
                    "POST",
                    "/api/v2/assets",
                    "take the picture",
                    timeout=UPLOAD_TIMEOUT_S,
                    files=[
                        ("content_type", (None, mime_type)),
                        ("file_path", (None, name)),
                        ("file", (name, handle, mime_type)),
                    ],
                ),
                "take the picture",
            )
    except CloudRefused as exc:
        raise _as_http(exc) from exc
    asset_id = str(answer.get("id") or "")
    if not _is_id(asset_id):
        logger.warning(
            "Comfy Cloud named an uploaded picture with an unusable id of %d "
            "characters",
            len(asset_id),
        )
        raise HTTPException(
            status_code=502, detail="Comfy Cloud took the picture but did not name it."
        )
    return f"{_ASSET_PREFIX}{asset_id}"


def _with_assets(graph: dict) -> dict:
    """*graph* with each uploaded picture's name as Cloud's asset reference."""

    def value_of(value):
        if isinstance(value, str) and value.startswith(_ASSET_PREFIX):
            return {
                "__type": "core/ASSET",
                "info": {"id": value.removeprefix(_ASSET_PREFIX)},
            }
        return value

    return {
        node_id: {
            **node,
            "inputs": {k: value_of(v) for k, v in (node.get("inputs") or {}).items()},
        }
        if isinstance(node, dict)
        else node
        for node_id, node in graph.items()
    }


def _may_have_started(refusal: CloudRefused) -> bool:
    """Whether Cloud may have taken a run it did not confirm: the answer is what
    was lost, not the request. A connection that was never made took nothing."""
    if refusal.status is not None:
        return refusal.status >= 500
    cause = refusal.__cause__
    return not (
        isinstance(cause, requests.ConnectionError)
        and cause.args
        and isinstance(cause.args[0], urllib3.exceptions.MaxRetryError)
    )


def submit(graph: dict) -> dict:
    """Start *graph* as a job: ``{"prompt_id"}``, as ``POST /prompt`` answers.

    Never sent twice: a job is billed, and Cloud may have taken one whose answer
    was lost. The refusal says so instead (``MAY_HAVE_STARTED``).
    """
    try:
        job = _json(
            _call(
                "POST",
                "/api/v2/jobs",
                "start the run",
                json={"workflow": _with_assets(graph)},
            ),
            "start the run",
        )
    except CloudRefused as exc:
        if _may_have_started(exc):
            raise HTTPException(
                status_code=502, detail=f"{exc} {MAY_HAVE_STARTED}"
            ) from exc
        raise _as_http(exc) from exc
    job_id = str(job.get("id") or "")
    if not _is_id(job_id):
        # Not quoted: these are Cloud's own words and could hold the key.
        logger.warning(
            "Comfy Cloud started a run under an unusable id of %d characters, "
            "so its pictures cannot be fetched",
            len(job_id),
        )
        raise HTTPException(
            status_code=502,
            detail=(
                "Comfy Cloud started the run but did not name it, so PixlStash "
                "cannot follow it. Look for it on the Comfy Cloud page."
            ),
        )
    return {"prompt_id": job_id}


def _job(job_id: str) -> dict:
    return _json(
        _call(
            "GET", f"/api/v2/jobs/{quote(str(job_id), safe='')}", "say how the run goes"
        ),
        "say how the run goes",
    )


def _failure(job: dict) -> tuple[str, list]:
    """A failed job's ``status_str`` and ``messages``, as ComfyUI's history."""
    if job["status"] == "canceled":
        return "interrupted", [["execution_interrupted", {}]]
    error = job.get("error") if isinstance(job.get("error"), dict) else {}
    message = error.get("message") or (
        "Comfy Cloud gave the run up: it waited or ran too long."
        if job["status"] == "expired"
        else "Comfy Cloud did not say why the run failed."
    )
    key = read_key()
    node_id, node_type = (
        None if error.get(k) is None else _quoted(str(error[k]), key)
        for k in ("node_id", "class_type")
    )
    message = _quoted(str(message), key, MAX_JOB_ERROR_CHARS)
    if message is None or (
        key and any(key in str(error.get(k)) for k in ("node_id", "class_type"))
    ):
        message = "Comfy Cloud's reason is not shown: it has your API key in it."
        node_id = node_type = None
    return "error", [
        [
            "execution_error",
            {
                "node_id": node_id,
                "node_type": node_type,
                "exception_message": message,
            },
        ]
    ]


def _state(job: dict) -> str:
    """The job's state; empty when Cloud names none, which is a state not known
    here like any other."""
    status = job.get("status")
    return status if isinstance(status, str) else ""


def _unknown_since(job_id: str, status: str) -> float:
    """When the job was first seen in a state not known here; logged once for
    each state, as a run is polled every few seconds."""
    said = _quoted(status, read_key()) or "(not shown)"
    seen, since = _unknown_states.get(job_id, (None, time.monotonic()))
    if seen != said:
        logger.warning("Comfy Cloud job %s is in an unknown state: %r", job_id, said)
        _unknown_states[job_id] = (said, since)
    return since


def stop_asked(job_id: Optional[str]) -> bool:
    """Whether the owner asked for this job to be stopped."""
    return job_id in _stop_asked


def history(job_id: str) -> tuple[dict, dict]:
    """``(history, job)``: the job as ``GET /history/{id}`` would tell it, empty
    while it goes on, and the job as Cloud has it.

    Its files are listed only once it has ended: Cloud adds them one by one
    while the run goes on, and a reader takes the first for all of them.
    """
    try:
        job = _job(job_id)
    except CloudRefused as exc:
        if exc.status == 404:
            # Gone, as `going` has it, and as ComfyUI answers for such an id.
            return {}, {}
        raise _as_http(exc) from exc
    status = _state(job)
    if status in _JOB_GOING:
        _unknown_states.pop(job_id, None)
        return {}, job
    if status == "succeeded":
        said, messages = "success", []
    elif status in {"failed", "canceled", "expired"}:
        said, messages = _failure(job)
    else:
        # A state from a newer Cloud: neither an ending nor a run to give up on.
        _unknown_since(job_id, status)
        return {}, job
    _unknown_states.pop(job_id, None)
    _stop_asked.discard(job_id)
    outputs: dict[str, dict] = {}
    for output in job.get("outputs") or []:
        if not isinstance(output, dict) or output.get("type") not in {"image", "video"}:
            continue
        node = outputs.setdefault(str(output.get("node_id") or ""), {"images": []})
        node["images"].append(
            {
                "filename": str(output.get("name") or "ComfyUI.png"),
                # Where ComfyUI names a folder, the asset `download` asks for.
                "subfolder": str(output.get("id") or ""),
                "type": "output",
            }
        )
    entry = {"outputs": outputs, "status": {"status_str": said, "messages": messages}}
    return {str(job_id): entry}, job


def going(job_id: str) -> bool:
    """Whether the job has still to end; True when Cloud cannot be asked.

    A state not known here counts as going, as `history` has it, but not
    once the owner has asked for a stop or past ``UNKNOWN_STATE_LIMIT_S``.
    """
    try:
        status = _state(_job(job_id))
        if status in _JOB_ENDED:
            return False
        if status in _JOB_GOING:
            return True
        waited = time.monotonic() - _unknown_since(job_id, status)
        return not stop_asked(job_id) and waited < UNKNOWN_STATE_LIMIT_S
    except CloudRefused as exc:
        if exc.status == 404:
            return False
        logger.warning(
            "Comfy Cloud job %s could not be read, so it is taken as still going: %s",
            job_id,
            exc,
        )
        return True


def progress(job: dict) -> tuple[bool, Optional[float]]:
    """Whether the job is running, and how far the whole of it is in percent."""
    running = job.get("status") == "running"
    seen = job.get("progress") if isinstance(job.get("progress"), dict) else {}
    value = seen.get("value")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return running, None
    return running, max(0.0, min(100.0, 100.0 * value))


def cancel(job_id: str) -> bool:
    """Ask Cloud to stop this one job; whether it took the request. Never
    ``/api/interrupt``, which stops everything the account runs."""
    _stop_asked.add(job_id)
    try:
        _call(
            "POST",
            f"/api/v2/jobs/{quote(str(job_id), safe='')}/cancel",
            "stop the run",
            timeout=10,
        )
    except CloudRefused as exc:
        logger.warning(
            "Comfy Cloud job %s could not be stopped, so it may still be running "
            "and costing credits: %s",
            job_id,
            exc,
        )
        return False
    return True


def download(
    asset_id: str, patient: bool = True, job_id: Optional[str] = None
) -> bytes:
    """The bytes of one file a job made.

    The run is paid for, so an answer that may pass is asked for again as
    :class:`Patience` says, or until the owner stops *job_id*. With *patient*
    off Cloud is asked once.
    """
    if not _is_id(asset_id):
        # A file the graph names by path, which only a ComfyUI of one's own has.
        raise HTTPException(
            status_code=404, detail="Comfy Cloud has no such file to fetch."
        )
    patience = Patience()
    while True:
        try:
            return _content(asset_id)
        except CloudRefused as exc:
            if not patient:
                raise _as_http(exc) from exc
            pause = None if stop_asked(job_id) else patience.pause(exc)
            if pause is None:
                raise HTTPException(
                    status_code=502, detail=f"{exc} {RUN_DONE_THERE}"
                ) from exc
        time.sleep(pause)


def _content(asset_id: str) -> bytes:
    """One try at a file's bytes.

    Cloud answers with a signed address on its storage host, a new one each
    time. That host is asked without the key, over https only, and may not send
    us on.
    """
    response = _call(
        "GET",
        f"/api/v2/assets/{asset_id}/content",
        "hand over a picture",
        ok=(200, 302, 303, 307),
    )
    if response.status_code == 200:
        return response.content
    signed = response.headers.get("Location") or ""
    if urlsplit(signed).scheme != urlsplit(ORIGIN).scheme:
        logger.warning("Comfy Cloud sent asset %s to an address not https", asset_id)
        raise HTTPException(
            status_code=502, detail="Comfy Cloud named no safe address for a picture."
        )
    try:
        stored = requests.get(
            signed,
            auth=_KeyHeader(None, False),
            timeout=TIMEOUT_S,
            allow_redirects=False,
        )
    except (requests.RequestException, ValueError) as exc:
        # Not the exception: its text holds the signed address, which is a key
        # to the file for as long as it lasts.
        logger.warning(
            "Asset %s could not be fetched from Comfy Cloud's storage: %s",
            asset_id,
            type(exc).__name__,
        )
        raise CloudRefused(
            "Comfy Cloud's storage did not answer.", final=isinstance(exc, ValueError)
        ) from None
    if stored.status_code != 200:
        logger.warning(
            "Comfy Cloud's storage returned %s for asset %s",
            stored.status_code,
            asset_id,
        )
        raise CloudRefused(
            f"Comfy Cloud's storage answered HTTP {stored.status_code}.",
            stored.status_code,
            _retry_after(stored),
        )
    return stored.content
