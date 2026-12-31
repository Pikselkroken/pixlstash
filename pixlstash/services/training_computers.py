"""Which computer training runs on, and the terms PixlStash rents on (#4581).

One small JSON file beside the hub, ``training-computers.json``: the machine's
choice, not a library's, as the hub's training measurements are. It holds no
secret (the Vast.ai key has its own file, :mod:`pixlstash.services.vast_ai`)::

    {"default": "this" | "vastai",
     "vast": {"countries": ["DE", "NL"] | null, "preference": "balanced",
              "limit_usd": 5.0, "idle_timeout_minutes": 120 | null,
              "limit_kind": "cost" | "time", "max_run_hours": 8,
              "send_hf_token": false}}

``countries`` null means anywhere, chosen on purpose; an empty list is the
starting state, where nothing is rented until the owner picks.
``idle_timeout_minutes`` is how long a rented machine whose run has ended
waits for PixlStash before it stops itself, keeping the results on its disk;
null never. Each run is limited by cost or by time (``limit_kind``): by
``limit_usd`` the machine picked costs at most that and stops itself once it
has used the GPU time the limit pays for; by ``max_run_hours`` it finishes
in that time and stops itself then. Mid-training or not, either way.
"""

import json
import os
import re
import threading
from typing import Callable, Optional

from pixlstash.pixl_logging import get_logger
from pixlstash.services.vast_ai import PREFERENCES

logger = get_logger(__name__)

FILENAME = "training-computers.json"
COMPUTERS = ("this", "vastai")
DEFAULT_LIMIT_USD = 5.0
MAX_LIMIT_USD = 1000.0
MAX_COUNTRIES = 250
IDLE_TIMEOUTS = (30, 120, 240, 480, None)
DEFAULT_IDLE_TIMEOUT = 120
LIMIT_KINDS = ("cost", "time")
MAX_RUN_HOURS = (1, 2, 4, 8, 12, 24)
DEFAULT_MAX_RUN_HOURS = 8

_COUNTRY_RE = re.compile(r"[A-Z]{2}")

_path: Optional[str] = None
# Reentrant: update() holds it over its own read() and write().
_lock = threading.RLock()


def keep_in(folder: str) -> None:
    """Name the folder the file lives in: the hub's. Called at start-up."""
    global _path
    _path = os.path.join(folder, FILENAME)


def defaults() -> dict:
    return {
        "default": "this",
        "vast": {
            "countries": [],
            "preference": "balanced",
            "limit_usd": DEFAULT_LIMIT_USD,
            "idle_timeout_minutes": DEFAULT_IDLE_TIMEOUT,
            "limit_kind": "cost",
            "max_run_hours": DEFAULT_MAX_RUN_HOURS,
            "send_hf_token": False,
        },
    }


def read() -> dict:
    """The stored settings, each value checked; defaults for what is missing
    or unreadable."""
    out = defaults()
    if _path is None:
        return out
    with _lock:
        try:
            with open(_path, encoding="utf-8") as handle:
                stored = json.load(handle)
        except FileNotFoundError:
            return out
        except (OSError, ValueError) as exc:
            logger.warning(
                "%s cannot be read, so training runs on this computer until "
                "the setting is saved again: %s",
                _path,
                exc,
            )
            return out
    if not isinstance(stored, dict):
        logger.warning("%s holds no object; using the defaults.", _path)
        return out
    if stored.get("default") in COMPUTERS:
        out["default"] = stored["default"]
    vast = stored.get("vast") if isinstance(stored.get("vast"), dict) else {}
    # Key by key: one bad value drops only itself, not the countries beside it.
    for key, value in vast.items():
        try:
            out["vast"].update(check_vast({key: value}))
        except ValueError as exc:
            logger.warning(
                "The Vast.ai term %s in %s is not valid (%s); using the default.",
                key,
                _path,
                exc,
            )
    return out


def check_vast(patch: dict) -> dict:
    """The keys of *patch* that are Vast.ai terms, each checked.

    Raises:
        ValueError: a value is not one PixlStash rents on.
    """
    out = {}
    if "countries" in patch:
        countries = patch["countries"]
        if countries is not None:
            if not isinstance(countries, list) or len(countries) > MAX_COUNTRIES:
                raise ValueError("countries must be a list of country codes or null.")
            codes = [str(c).upper() for c in countries]
            if not all(_COUNTRY_RE.fullmatch(c) for c in codes):
                raise ValueError("Each country must be a two-letter code.")
            countries = sorted(set(codes))
        out["countries"] = countries
    if "preference" in patch:
        if patch["preference"] not in PREFERENCES:
            raise ValueError(f"preference must be one of {', '.join(PREFERENCES)}.")
        out["preference"] = patch["preference"]
    if "limit_usd" in patch:
        limit = patch["limit_usd"]
        if (
            isinstance(limit, bool)
            or not isinstance(limit, (int, float))
            # Checked as stored, so $0.004 is not kept as a $0.00 limit.
            or not 0 < round(float(limit), 2) <= MAX_LIMIT_USD
        ):
            raise ValueError(
                f"The limit must be more than $0 and at most ${MAX_LIMIT_USD:.0f}."
            )
        out["limit_usd"] = round(float(limit), 2)
    if "idle_timeout_minutes" in patch:
        timeout = patch["idle_timeout_minutes"]
        if isinstance(timeout, bool) or timeout not in IDLE_TIMEOUTS:
            raise ValueError(
                "The timeout must be 30, 120, 240 or 480 minutes, or null for none."
            )
        out["idle_timeout_minutes"] = timeout
    if "send_hf_token" in patch:
        if not isinstance(patch["send_hf_token"], bool):
            raise ValueError("send_hf_token is true or false.")
        out["send_hf_token"] = patch["send_hf_token"]
    if "limit_kind" in patch:
        if patch["limit_kind"] not in LIMIT_KINDS:
            raise ValueError("A run is limited by cost or by time.")
        out["limit_kind"] = patch["limit_kind"]
    if "max_run_hours" in patch:
        hours = patch["max_run_hours"]
        if isinstance(hours, bool) or hours not in MAX_RUN_HOURS:
            raise ValueError("The time limit must be 1, 2, 4, 8, 12 or 24 hours.")
        out["max_run_hours"] = hours
    return out


def write(settings: dict) -> None:
    """Store *settings*, written beside the file and moved over it.

    Raises:
        OSError: it could not be written.
    """
    if _path is None:
        raise OSError("PixlStash has no folder to keep the training computer in.")
    staged = f"{_path}.new"
    with _lock:
        try:
            with open(staged, "w", encoding="utf-8") as handle:
                json.dump(settings, handle, indent=2, sort_keys=True)
            os.replace(staged, _path)
        except BaseException:
            try:
                os.unlink(staged)
            except FileNotFoundError:
                logger.debug("No unfinished %s to remove.", staged)
            except OSError as cleanup_exc:
                # Logged, not raised: the write's own failure is the cause.
                logger.warning(
                    "The unfinished %s could not be removed: %s", staged, cleanup_exc
                )
            raise


def update(change: Callable[[dict], None]) -> dict:
    """Read the settings, let *change* edit them, and store them, as one step,
    so two writers at once do not lose either's change.

    Raises:
        OSError: they could not be written.
    """
    with _lock:
        settings = read()
        change(settings)
        write(settings)
        return settings
