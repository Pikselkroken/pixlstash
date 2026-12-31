"""Vast.ai as a computer to train on (#4581).

PixlStash never shows Vast's marketplace. It asks Vast for the offers that
meet the owner's terms (the countries they allow, a verified datacenter, one
on-demand GPU, a reliability floor) and :func:`choose` picks one from the
whole-run estimates :mod:`pixlstash.training.rented_quote` makes of them.

**The key.** Kept in one file beside the hub, for this account only, outside
the hub and every library, so no backup or library copy carries it. No route
answers with it; the listing says only whether one is stored. It is sent only
to :data:`API_ORIGIN`, in a header.
"""

import json
import math
import os
import re
import threading
import time
from typing import Optional
from urllib.parse import quote_plus

import requests

from pixlstash.pixl_logging import get_logger
from pixlstash.trusted_sqlite import create_private_file

logger = get_logger(__name__)

API_ORIGIN = "https://console.vast.ai"
NAME = "Vast.ai"
KEY_FILENAME = "vast-ai.key"
# PixlStash's referral link, for someone without an account; the commission is
# disclosed beside it. The key page, for someone who has one.
REFERRAL_URL = "https://cloud.vast.ai/?ref_id=944178"
KEYS_URL = "https://cloud.vast.ai/manage-keys/"

TIMEOUT_S = 20
# The balance is asked for on every listing; a minute old is fresh enough.
BALANCE_TTL_S = 60.0
MAX_OFFERS = 200
# The issue's starting floors, to be checked against real offers.
MIN_RELIABILITY = 0.99
# Ostris's ai-toolkit image is built on CUDA 13, which needs driver 580.
MIN_CUDA = 13.0
# Read as Mbit/s, though Vast's API page says MB/s: the console shows Mbps,
# and the smaller unit makes every transfer estimate longer, never shorter.
# A slower host spends the run's first hour downloading the model.
MIN_INET_DOWN = 100
# Balanced takes the faster offer when it costs at most this much more than
# the cheapest and saves at least this share of its time.
BALANCED_COST_SLACK = 0.10
BALANCED_TIME_SAVING = 0.15

PREFERENCES = ("cheapest", "balanced", "fastest")

# The trainer a rented machine runs: Ostris's published ai-toolkit image, at a
# tag its UI's API was read against. Its UI listens on this port, reached only
# through an SSH tunnel.
IMAGE = "ostris/aitoolkit:0.14.8"
UI_PORT = 8675
# An account holds a few machines; this many pages of 25 is plenty.
_MAX_INSTANCE_PAGES = 20
# Vast's spelling, with its missing "t": SSH straight to the host, else
# through Vast's proxy.
SSH_RUNTYPE = "ssh_direc ssh_proxy"

# An API key as it is pasted: printable, no spaces, so it fits one header.
_KEY_RE = re.compile(r"[!-~]{8,512}")
_COUNTRY_RE = re.compile(r"[A-Z]{2}")

_key_path: Optional[str] = None
_key_lock = threading.Lock()
_balance_cache: dict = {"at": 0.0, "key": None, "usd": None, "error": None}


class VastRefused(Exception):
    """Vast.ai said no, or could not be asked; the text is for the owner."""

    def __init__(self, message: str, status: Optional[int] = None) -> None:
        super().__init__(message)
        self.status = status


# ── The key ──────────────────────────────────────────────────────────────────


def keep_key_in(folder: str) -> None:
    """Name the folder the key file lives in: the hub's. Called at start-up."""
    global _key_path
    _key_path = os.path.join(folder, KEY_FILENAME)


def key_path() -> Optional[str]:
    """Where the key file is kept, or None before start-up named it."""
    return _key_path


def is_key(text: str) -> bool:
    """Whether *text* has the shape of an API key."""
    return bool(_KEY_RE.fullmatch(text or ""))


def read_key() -> Optional[str]:
    """The stored key, or None when Vast.ai is not connected."""
    if _key_path is None:
        return None
    with _key_lock:
        try:
            with open(_key_path, encoding="ascii") as handle:
                key = handle.read().strip()
            if is_key(key):
                return key
            raise ValueError("not an API key")
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            logger.error(
                "The Vast.ai key file %s cannot be read, so nothing is rented "
                "until Vast.ai is connected again: %s",
                _key_path,
                type(exc).__name__,
            )
            return None


def store_key(key: str) -> None:
    """Replace the stored key. Written beside the file and moved over it, so a
    failure leaves the old one whole.

    Raises:
        ValueError: *key* is not a key's shape, so it is never kept.
        OSError: it could not be written for this account only.
    """
    if not is_key(key):
        raise ValueError("not a Vast.ai API key")
    if _key_path is None:
        raise OSError("PixlStash has no folder to keep the Vast.ai key in.")
    staged = f"{_key_path}.new"
    with _key_lock:
        _delete(staged)
        try:
            with os.fdopen(create_private_file(staged, strict=True), "w") as handle:
                handle.write(key)
            os.replace(staged, _key_path)
        except BaseException:
            try:
                _delete(staged)
            except OSError as cleanup_exc:
                # Logged, not raised: the write's own failure is the cause. The
                # file left behind was made for this account only.
                logger.error(
                    "The unfinished Vast.ai key file %s could not be removed: %s",
                    staged,
                    cleanup_exc,
                )
            raise
    _balance_cache.update(at=0.0, key=None, usd=None, error=None)


def forget_key() -> None:
    """Delete the stored key. Fine when there is none.

    Raises:
        OSError: it is still there.
    """
    if _key_path is None:
        return
    with _key_lock:
        _delete(f"{_key_path}.new")
        _delete(_key_path)
    _balance_cache.update(at=0.0, key=None, usd=None, error=None)


def _delete(path: str) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        logger.debug("No Vast.ai key file to delete at %s.", path)


# ── Asking Vast.ai ───────────────────────────────────────────────────────────


def _call(
    method: str,
    path: str,
    key: str,
    body: Optional[dict] = None,
    timeout: float = TIMEOUT_S,
) -> dict:
    """One request to the Vast.ai API, its JSON answer.

    Raises:
        VastRefused: the key was refused, Vast answered with an error, or it
            could not be reached. The message never quotes the key.
    """
    try:
        response = requests.request(
            method,
            f"{API_ORIGIN}{path}",
            headers={"Authorization": f"Bearer {key}", "Accept": "application/json"},
            json=body,
            timeout=timeout,
            allow_redirects=False,
        )
    except requests.RequestException as exc:
        logger.warning(
            "Vast.ai could not be reached for %s %s: %s",
            method,
            path,
            type(exc).__name__,
        )
        # Not chained: the request it carries holds the key in its headers.
        raise VastRefused("Vast.ai could not be reached. Try again soon.") from None
    if response.status_code in (401, 403):
        logger.info("Vast.ai refused the key on %s %s.", method, path)
        raise VastRefused(
            "Vast.ai did not accept this API key. Check it on the Keys page.",
            status=response.status_code,
        )
    if not response.ok:
        logger.warning(
            "Vast.ai answered %s to %s %s.", response.status_code, method, path
        )
        raise VastRefused(
            f"Vast.ai answered with an error ({response.status_code}). Try again soon.",
            status=response.status_code,
        )
    try:
        data = response.json()
    except ValueError as exc:
        logger.warning("Vast.ai's answer to %s %s was not JSON: %s", method, path, exc)
        raise VastRefused("Vast.ai gave an answer PixlStash could not read.") from exc
    if not isinstance(data, dict):
        logger.warning("Vast.ai's answer to %s %s was not an object.", method, path)
        raise VastRefused("Vast.ai gave an answer PixlStash could not read.")
    return data


def balance(key: str, *, fresh: bool = False) -> Optional[float]:
    """The account's credit in US dollars, or None when Vast did not say.

    An answer, or a refusal, is kept a minute, so a sidebar that lists the
    computers does not wait on Vast.ai each time while it is down.

    Raises:
        VastRefused: as :func:`_call`.
    """
    now = time.monotonic()
    cached = _balance_cache
    if not fresh and cached["key"] == key and now - cached["at"] < BALANCE_TTL_S:
        if cached["error"] is not None:
            # A new one each time: the cached words, no traceback carried on.
            raise VastRefused(*cached["error"])
        return cached["usd"]
    try:
        data = _call("GET", "/api/v0/users/current", key)
    except VastRefused as exc:
        _balance_cache.update(at=now, key=key, usd=None, error=(str(exc), exc.status))
        raise
    # The console's prepaid credit is ``credit``; the API page names only
    # ``balance``, so it is read when ``credit`` is missing.
    usd = _number(data.get("credit"))
    if usd is None:
        logger.debug("Vast.ai gave no credit figure; reading its balance instead.")
        usd = _number(data.get("balance"))
    _balance_cache.update(at=now, key=key, usd=usd, error=None)
    return usd


def offer_query(
    *,
    countries: list[str] | None,
    min_vram_mb: int,
    min_ram_mb: int | None,
    disk_gb: int,
    min_duration_s: int,
) -> dict:
    """The search for offers PixlStash may rent: the issue's trust terms.

    Args:
        countries: Two-letter codes the machine may be in; None for anywhere.
        min_vram_mb: The smallest card any of the recipe's profiles trains on.
        min_ram_mb: The host RAM that profile needs, if known.
        disk_gb: Room for the trainer, the model and the checkpoints.
        min_duration_s: How long the host must stay rentable: the run and the
            time to collect its results.
    """
    query = {
        "verified": {"eq": True},
        "rentable": {"eq": True},
        "rented": {"eq": False},
        "datacenter": {"eq": True},
        "num_gpus": {"eq": 1},
        "gpu_ram": {"gte": int(min_vram_mb)},
        "reliability": {"gte": MIN_RELIABILITY},
        "cuda_max_good": {"gte": MIN_CUDA},
        "disk_space": {"gte": int(disk_gb)},
        "inet_down": {"gte": MIN_INET_DOWN},
        "direct_port_count": {"gte": 1},
        "duration": {"gte": int(min_duration_s)},
        "type": "on-demand",
        "allocated_storage": int(disk_gb),
        "order": [["dph_total", "asc"]],
        "limit": MAX_OFFERS,
    }
    if min_ram_mb:
        query["cpu_ram"] = {"gte": int(min_ram_mb)}
    if countries is not None:
        query["geolocation"] = {"in": list(countries)}
    return query


def search_offers(key: str, query: dict, countries: list[str] | None) -> list[dict]:
    """The offers matching *query*, each as :func:`clean_offer` reads it.

    Some terms are checked again here, so an offer Vast lets through anyway
    is never chosen: interruptible, more than one GPU, no price, below the
    reliability floor, or outside the countries. The rest (verified,
    datacenter, CUDA, speed, ports, disk) are Vast's filter alone.

    Raises:
        VastRefused: as :func:`_call`.
    """
    data = _call("POST", "/api/v0/bundles/", key, query)
    raw = data.get("offers")
    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, list):
        logger.warning("Vast.ai's offer list had no offers array.")
        return []
    offers = []
    for item in raw:
        offer = clean_offer(item)
        if offer is None:
            continue
        if countries is not None and offer["country"] not in countries:
            logger.debug("Offer %s is outside the allowed countries.", offer["id"])
            continue
        offers.append(offer)
    return offers


def clean_offer(item) -> Optional[dict]:
    """One offer in the shape the estimate reads, or None when it lacks a
    number the estimate needs or breaks a trust term."""
    if not isinstance(item, dict):
        return None
    if item.get("is_bid") or (item.get("num_gpus") not in (1, None)):
        return None
    numbers = {
        name: _number(item.get(name))
        for name in (
            "dph_total",
            "gpu_ram",
            "cpu_ram",
            "reliability",
            "inet_down",
            "inet_up",
            "inet_down_cost",
            "inet_up_cost",
            "storage_cost",
            "duration",
        )
    }
    required = ("dph_total", "gpu_ram", "reliability", "inet_down")
    if any(numbers[name] is None for name in required) or numbers["dph_total"] <= 0:
        return None
    if numbers["reliability"] < MIN_RELIABILITY:
        return None
    offer_id = item.get("id")
    if not isinstance(offer_id, int) or isinstance(offer_id, bool):
        return None
    return {
        "id": offer_id,
        "gpu_name": str(item.get("gpu_name") or "").replace("_", " ").strip(),
        "country": country_of(item.get("geolocation")),
        "place": str(item.get("geolocation") or "").strip()[:80],
        **{name: value for name, value in numbers.items()},
        "inet_up": numbers["inet_up"] or numbers["inet_down"],
        "inet_down_cost": numbers["inet_down_cost"] or 0.0,
        "inet_up_cost": numbers["inet_up_cost"] or 0.0,
        "storage_cost": numbers["storage_cost"] or 0.0,
    }


def country_of(geolocation) -> Optional[str]:
    """The two-letter code at the end of Vast's ``"Place, CC"``, or None."""
    tail = str(geolocation or "").rsplit(",", 1)[-1].strip().upper()
    return tail if _COUNTRY_RE.fullmatch(tail) else None


def _number(value) -> Optional[float]:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    # NaN and infinity are no price or size.
    if not math.isfinite(number):
        return None
    return number


# ── Choosing ─────────────────────────────────────────────────────────────────


def choose(
    estimates: list[dict],
    preference: str,
    limit_usd: float,
    max_seconds: Optional[float] = None,
) -> Optional[dict]:
    """The estimate to rent, or None when none fits the limit.

    *max_seconds*, when given, is a time limit every pick must finish within,
    as *limit_usd* is a cost limit.

    Each estimate has ``cost_usd``, ``seconds`` and ``reliability``.

    - **Cheapest**: the lowest estimated total.
    - **Balanced**: the fastest within 10% of the cheapest total, if it saves
      at least 15% of the cheapest one's time; otherwise the cheapest.
    - **Fastest**: the shortest time within the limit.

    Totals equal to the cent and times equal to the minute are a tie, which
    the more reliable machine wins.
    """
    if preference not in PREFERENCES:
        raise ValueError(f"preference must be one of {', '.join(PREFERENCES)}.")
    within = [
        e
        for e in estimates
        if e["cost_usd"] <= limit_usd
        and (max_seconds is None or e["seconds"] <= max_seconds)
    ]
    if not within:
        return None

    def by_cost(e):
        return (round(e["cost_usd"], 2), round(e["seconds"] / 60), -e["reliability"])

    def by_time(e):
        return (round(e["seconds"] / 60), round(e["cost_usd"], 2), -e["reliability"])

    cheapest = min(within, key=by_cost)
    if preference == "cheapest":
        return cheapest
    if preference == "fastest":
        return min(within, key=by_time)
    near = [
        e
        for e in within
        if e["cost_usd"] <= cheapest["cost_usd"] * (1 + BALANCED_COST_SLACK)
    ]
    fastest_near = min(near, key=by_time)
    if fastest_near["seconds"] <= cheapest["seconds"] * (1 - BALANCED_TIME_SAVING):
        return fastest_near
    return cheapest


# ── Renting ──────────────────────────────────────────────────────────────────


def create_instance(
    key: str, offer_id: int, *, disk_gb: int, onstart: str, label: str
) -> int:
    """Rent *offer_id* with :data:`IMAGE`, and answer the new instance's id.

    In SSH mode Vast runs *onstart* in place of the image's own start command.

    Raises:
        VastRefused: as :func:`_call`, or Vast answered no id.
    """
    data = _call(
        "PUT",
        f"/api/v0/asks/{int(offer_id)}/",
        key,
        {
            "client_id": "me",
            "image": IMAGE,
            "disk": int(disk_gb),
            "label": label,
            "onstart": onstart,
            "runtype": SSH_RUNTYPE,
            "env": {},
        },
        # Renting can be slow to answer; a lost answer leaves a machine the
        # caller must then find by its label (instances_labelled).
        timeout=120,
    )
    instance_id = data.get("new_contract")
    # bool is an int: a "true" answer is no instance id.
    if (
        not data.get("success")
        or not isinstance(instance_id, int)
        or isinstance(instance_id, bool)
    ):
        logger.warning("Vast.ai did not rent offer %s: %s", offer_id, data.get("msg"))
        raise VastRefused(
            "Vast.ai did not rent that machine. It may have just been taken."
        )
    return instance_id


def instance(key: str, instance_id: int) -> Optional[dict]:
    """The instance as Vast reports it, or None when it is gone.

    Raises:
        VastRefused: as :func:`_call`.
    """
    data = _call("GET", f"/api/v0/instances/{int(instance_id)}/?owner=me", key)
    found = data.get("instances")
    return found if isinstance(found, dict) and found else None


def instances_labelled(key: str, label: str) -> list[int]:
    """The ids of the account's instances labelled *label*.

    Pages through ``/api/v1/instances/`` (the v0 list answers 410 Gone), each
    query value JSON-encoded as Vast's own client sends it, and matches the
    label here.

    Raises:
        VastRefused: as :func:`_call`.
    """
    ids: list[int] = []
    params = {
        "select_filters": {},
        "order_by": [{"col": "id", "dir": "asc"}],
        "limit": 25,
    }
    for _ in range(_MAX_INSTANCE_PAGES):
        query = "&".join(f"{k}={quote_plus(json.dumps(v))}" for k, v in params.items())
        data = _call("GET", f"/api/v1/instances/?{query}", key)
        for item in data.get("instances") or []:
            if (
                isinstance(item, dict)
                and item.get("label") == label
                and isinstance(item.get("id"), int)
            ):
                ids.append(int(item["id"]))
        token = data.get("next_token")
        if not token:
            break
        params["after_token"] = token
    return ids


def ssh_endpoint(found: dict) -> Optional[tuple[str, int]]:
    """``(host, port)`` to SSH to: the host itself when it maps port 22, else
    Vast's proxy; None until either is known."""
    mapped = (found.get("ports") or {}).get("22/tcp") or []
    if found.get("public_ipaddr") and mapped and mapped[0].get("HostPort"):
        return str(found["public_ipaddr"]).strip(), int(mapped[0]["HostPort"])
    if found.get("ssh_host") and found.get("ssh_port"):
        return str(found["ssh_host"]), int(found["ssh_port"])
    return None


def attach_ssh_key(key: str, instance_id: int, public_key: str) -> None:
    """Let *public_key* log in to this instance only.

    Raises:
        VastRefused: as :func:`_call`.
    """
    _call(
        "POST",
        f"/api/v0/instances/{int(instance_id)}/ssh/",
        key,
        {"ssh_key": public_key},
    )


def start_instance(key: str, instance_id: int) -> None:
    """Start a stopped instance again; its disk, and the run's results, kept.

    Raises:
        VastRefused: as :func:`_call`.
    """
    _call("PUT", f"/api/v0/instances/{int(instance_id)}/", key, {"state": "running"})


def stop_instance(key: str, instance_id: int) -> None:
    """Stop the instance and keep its disk. Vast bills only its storage then.

    Raises:
        VastRefused: as :func:`_call`.
    """
    _call("PUT", f"/api/v0/instances/{int(instance_id)}/", key, {"state": "stopped"})


def destroy_instance(key: str, instance_id: int) -> None:
    """Destroy the instance and everything on it. Fine when it is gone.

    A stopped instance still bills its storage, so a run always ends here.

    Raises:
        VastRefused: as :func:`_call`, other than for an instance already gone.
    """
    try:
        _call("DELETE", f"/api/v0/instances/{int(instance_id)}/", key, {})
    except VastRefused as exc:
        if exc.status == 404:
            logger.info("Vast.ai instance %s was already gone.", instance_id)
            return
        raise
