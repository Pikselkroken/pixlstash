"""How long a run takes on a rented GPU, and what the whole run costs (#4581).

A rented card has never been measured here, so its speed is a measured run of
the same recipe profile on another card scaled by how fast the two cards
train (:data:`RELATIVE_SPEED`, an RTX 3090 being 1.0). With no measurement of
the profile anywhere the estimate is ``rough``: a time per update guessed from
the memory the profile needs. Either way the quote says which.

The whole run is what the owner pays for, not the GPU hour alone:

- the worker starting and the model downloading to the machine,
- loading and caching, the updates and the preview pictures,
- the dataset going up and the checkpoints coming back, with Vast's per-GB
  bandwidth charges,
- and, apart from the total, what keeping the results on the stopped machine
  costs a day until PixlStash collects them.

Every figure here is a starting point to check against real rentals.
"""

from __future__ import annotations

import math
import re
import shutil
import subprocess

from pixlstash.hub.db import HubDatabase
from pixlstash.pixl_logging import get_logger
from pixlstash.services import huggingface, vast_ai
from pixlstash.training import presets
from pixlstash.training.config_render import TunableOverrideError

logger = get_logger(__name__)

#: Training speed per card against an RTX 3090, for bf16 LoRA training of a
#: large diffusion model. Rough public benchmark ratios; a card not listed is
#: not quoted, since its time would be a guess.
RELATIVE_SPEED = {
    "RTX 3060": 0.40,
    "RTX 3070": 0.55,
    "RTX 3080": 0.75,
    "RTX 3080 Ti": 0.85,
    "RTX 3090": 1.0,
    "RTX 3090 Ti": 1.1,
    "RTX 4060 Ti": 0.55,
    "RTX 4070": 0.75,
    "RTX 4070 Ti": 0.9,
    "RTX 4070S Ti": 0.95,
    "RTX 4080": 1.3,
    "RTX 4080S": 1.35,
    # The long spellings of the SUPER cards, as a host may report them.
    "RTX 4080 SUPER": 1.35,
    "RTX 4070 Ti SUPER": 0.95,
    "RTX 4090": 1.9,
    "RTX 5070 Ti": 1.2,
    "RTX 5080": 1.5,
    "RTX 5090": 2.6,
    "RTX A4000": 0.55,
    "RTX A5000": 0.8,
    "RTX A6000": 1.05,
    "A40": 1.0,
    "L4": 0.6,
    "L40": 1.6,
    "L40S": 1.9,
    "RTX 6000Ada": 1.8,
    "RTX PRO 6000 WS": 2.8,
    "A100 PCIE": 2.0,
    "A100 SXM4": 2.2,
    "A100X": 2.0,
    "H100 PCIE": 3.0,
    "H100 NVL": 3.3,
    "H100 SXM": 3.6,
    "H200": 3.8,
}

#: Pulling the worker image and starting it.
WORKER_START_S = 600
#: What the trainer downloads: the base model, its text encoders and VAE.
MODEL_DOWNLOAD_GB = 40.0
#: Each dataset picture with its caption, sent up.
PICTURE_MB = 3.0
#: The checkpoints and previews PixlStash collects at the end.
RESULTS_GB = 1.5
#: Rented with the run: the trainer, the model and the checkpoints.
DISK_GB = 80
#: The results wait this long on the stopped machine for PixlStash.
RETRIEVAL_DAYS = 7
#: What CUDA's context and the allocator take on a rented card, beside the
#: nominal-to-real gap :func:`usable_vram_mb` takes off first.
RENTED_VRAM_RESERVE_MB = 1024
#: With no measurement, loading and caching once, and one preview picture,
#: on an RTX 3090.
ROUGH_SETUP_S = 300.0
ROUGH_PREVIEW_S = 15.0

_VENDOR_RE = re.compile(r"^(nvidia\s+)?(geforce\s+)?", re.IGNORECASE)


def card_name(name: str | None) -> str:
    """A card's name as :data:`RELATIVE_SPEED` keys it: no vendor, no brand,
    spaces for underscores. ``NVIDIA GeForce RTX 4090`` reads ``RTX 4090``."""
    text = " ".join(str(name or "").replace("_", " ").split())
    return _VENDOR_RE.sub("", text)


def speed_of(name: str | None) -> float | None:
    """The card's training speed against an RTX 3090, or None when unknown."""
    wanted = card_name(name).lower()
    for card, speed in RELATIVE_SPEED.items():
        if card.lower() == wanted:
            return speed
    return None


def reference(hub: HubDatabase | None, resolution: dict) -> dict:
    """The profile's speed on an RTX 3090: ``{seconds_per_update,
    setup_seconds, seconds_per_preview, basis, card}``.

    From the newest measurement of this recipe and profile on a card listed in
    :data:`RELATIVE_SPEED` (basis ``measured``), else guessed (``rough``).
    """
    rows = []
    if hub is not None:
        try:
            rows = hub.fetchall(
                "SELECT device_name, seconds_per_update, setup_seconds, "
                "seconds_per_preview FROM training_profile_measurement "
                "WHERE preset = ? AND profile = ? AND seconds_per_update IS NOT NULL "
                "ORDER BY measured_at DESC",
                (resolution["preset"], resolution["profile"]),
            )
        except Exception as exc:
            logger.warning(
                "The training measurements could not be read, so the rented "
                "quote for %s is rough: %s",
                resolution["preset"],
                exc,
            )
    for row in rows:
        speed = speed_of(row[0])
        if speed is None:
            continue
        # A faster card measured less time than a 3090 would take.
        return {
            "seconds_per_update": float(row[1]) * speed,
            "setup_seconds": float(row[2]) * speed if row[2] else ROUGH_SETUP_S,
            "seconds_per_preview": (
                float(row[3]) * speed if row[3] else ROUGH_PREVIEW_S
            ),
            "basis": "measured",
            "card": card_name(row[0]),
        }
    # A profile that needs more memory runs a larger model, or less of it on
    # the card, and either is slower.
    need_gb = float(resolution.get("vram_mb") or 16000) / 1000
    return {
        "seconds_per_update": 1.0 + need_gb / 8,
        "setup_seconds": ROUGH_SETUP_S,
        "seconds_per_preview": ROUGH_PREVIEW_S,
        "basis": "rough",
        "card": None,
    }


def estimate(
    offer: dict, resolution: dict, ref: dict, *, previews: int, picture_count: int
) -> dict | None:
    """The whole run on *offer*, or None when its card is not known here or
    the host would leave before the run ends and a day to collect it.

    Args:
        offer: As :func:`pixlstash.services.vast_ai.clean_offer` reads it.
        resolution: The recipe resolved for this offer's card.
        ref: :func:`reference` for that resolution.
        previews: How many preview pictures the run draws.
        picture_count: Pictures in the dataset.

    Returns:
        ``{offer_id, seconds, cost_usd, storage_usd_per_day, retrieval_days,
        reliability, gpu_name, country, place, vram_mb, basis, parts}``,
        ``parts`` the seconds of ``start``, ``download``, ``train`` and
        ``collect``.
    """
    speed = speed_of(offer["gpu_name"])
    if speed is None:
        return None
    steps = int(resolution["values"]["train.steps"]["value"])
    # Vast's speeds read as Mbit/s (see vast_ai.MIN_INET_DOWN): MB/s is 1/8.
    down_mb_s = max(float(offer["inet_down"]) / 8, 1.0)
    up_mb_s = max(float(offer.get("inet_up") or offer["inet_down"]) / 8, 1.0)
    dataset_gb = picture_count * PICTURE_MB / 1000
    parts = {
        "start": float(WORKER_START_S),
        "download": (MODEL_DOWNLOAD_GB + dataset_gb) * 1000 / down_mb_s,
        "train": (
            ref["setup_seconds"]
            + steps * ref["seconds_per_update"]
            + previews * ref["seconds_per_preview"]
        )
        / speed,
        "collect": RESULTS_GB * 1000 / up_mb_s,
    }
    seconds = sum(parts.values())
    bandwidth = (MODEL_DOWNLOAD_GB + dataset_gb) * offer["inet_down_cost"] + (
        RESULTS_GB * offer["inet_up_cost"]
    )
    cost = offer["dph_total"] * seconds / 3600 + bandwidth
    # Vast quotes storage by the GB and month, and keeps charging it while a
    # stopped machine holds the results.
    storage_day = offer["storage_cost"] * DISK_GB / 30
    window = RETRIEVAL_DAYS
    if offer.get("duration"):
        window = min(RETRIEVAL_DAYS, math.floor((offer["duration"] - seconds) / 86400))
        if window < 1:
            return None
    return {
        "offer_id": offer["id"],
        "seconds": round(seconds),
        "cost_usd": round(cost, 4),
        "storage_usd_per_day": round(storage_day, 4),
        "retrieval_days": window,
        "reliability": offer["reliability"],
        "gpu_name": card_name(offer["gpu_name"]),
        "country": offer["country"],
        "place": offer["place"],
        "vram_mb": int(offer["gpu_ram"]),
        "dph_total": offer["dph_total"],
        "basis": ref["basis"],
        "parts": {name: round(value) for name, value in parts.items()},
    }


def usable_vram_mb(advertised_mb) -> int:
    """The GPU memory a run can be given on a rented card of *advertised_mb*.

    Vast lists a card's nominal memory: an L4's 23034 MB is 22.06 GiB to CUDA,
    and CUDA's own context takes some of that before the model loads. A local
    run is sized to the memory measured free; a rented one to this, so a
    profile that needs the whole card is never picked for it.
    """
    return int(int(advertised_mb) * 0.97) - RENTED_VRAM_RESERVE_MB


def hard_stop_seconds(terms: dict, dph_total: float) -> int:
    """How long a rented machine may run before it stops itself.

    By time, the owner's hours. By cost, the GPU time the limit pays for at
    the machine's price an hour: storage and bandwidth are small beside it.
    """
    if terms.get("limit_kind") == "time":
        return int(terms["max_run_hours"]) * 3600
    return int(float(terms["limit_usd"]) / max(float(dph_total), 0.01) * 3600)


#: The recipe keys that name something the trainer downloads from HuggingFace,
#: as ``owner/repo`` or ``owner/repo/file``.
_DOWNLOADED_KEYS = (
    "model.name_or_path",
    "model.extras_name_or_path",
    "model.assistant_lora_path",
    "model.inference_lora_path",
)


def gated_models(preset: dict) -> list[str]:
    """The HuggingFace repos *preset* downloads that need a licence."""
    return [repo for repo in downloaded_repos(preset) if huggingface.gated(repo)]


def licences(preset: dict, token: str | None) -> list[dict]:
    """Each gated model *preset* downloads: ``{repo, access, url}``, ``access``
    as :func:`huggingface.access` answers it for the owner's *token*."""
    return [
        {
            "repo": repo,
            "access": huggingface.access(repo, token),
            "url": huggingface.model_url(repo),
        }
        for repo in gated_models(preset)
    ]


def downloaded_repos(preset: dict) -> list[str]:
    """The HuggingFace repos *preset* downloads, ``owner/name``."""
    repos = []
    for key in _DOWNLOADED_KEYS:
        value = (preset.get("locked") or {}).get(key)
        # A folder on disk (absolute, relative or Windows) is no repo to ask
        # HuggingFace about.
        if isinstance(value, str) and (
            value.startswith((".", "/", "~")) or "\\" in value or ":" in value
        ):
            continue
        if isinstance(value, str) and value.count("/") >= 1:
            repo = "/".join(value.split("/")[:2])
            if repo not in repos:
                repos.append(repo)
    return repos


def _ssh_problem() -> str | None:
    """Why this computer could not reach a rented machine, or None.

    Asked before renting: the run would only find out once the machine is up
    and billed. ``ssh -V`` is run and not only looked up, because in a container
    started with ``--user`` ssh is there and refuses a user id without an account.
    """
    ssh = shutil.which("ssh")
    if ssh is None:
        return (
            "PixlStash reaches a rented machine over ssh, and this computer has "
            "no ssh program. Install the OpenSSH client, then try again."
        )
    try:
        asked = subprocess.run(
            [ssh, "-V"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("%s -V did not run: %s", ssh, exc)
        said = str(exc)
    else:
        if asked.returncode == 0:
            return None
        said = asked.stderr.strip()
        logger.warning("%s -V ended with %s: %s", ssh, asked.returncode, said)
    return (
        "PixlStash reaches a rented machine over ssh, and the ssh program on "
        f"this computer does not work: {said}"
    )


def quote_run(
    hub: HubDatabase | None,
    key: str,
    terms: dict,
    preset: dict,
    *,
    subject: str,
    effort: str,
    picture_count: int,
    pins: dict,
    prompts: list | None = None,
    preservation=None,
) -> tuple[dict, dict | None]:
    """The one machine PixlStash would rent for a run on the owner's *terms*.

    Searches Vast.ai, resolves the recipe for each offered card size,
    estimates the whole run on each offer, and picks one by the preference
    within the limit.

    Returns:
        ``(answer, resolution)``: the quote route's answer, its
        ``recommendation`` null with a ``reason`` when nothing fits, and the
        recipe resolved for the picked card (None with no pick).

    Raises:
        vast_ai.VastRefused: Vast.ai refused or could not be asked.
    """
    out = {
        "recommendation": None,
        "reason": None,
        "preference": terms["preference"],
        "limit_usd": terms["limit_usd"],
        "limit_kind": terms.get("limit_kind", "cost"),
        "max_run_hours": terms.get("max_run_hours"),
        "countries": terms["countries"],
        "offers_found": 0,
        "cheapest_usd": None,
    }
    out["reason"] = _ssh_problem()
    if out["reason"]:
        return out, None
    if gated_models(preset):
        if not terms.get("send_hf_token"):
            out["reason"] = (
                f"{preset['label']} needs a HuggingFace licence, so the rented "
                "machine needs your HuggingFace token. Allow that in Vast.ai "
                "settings, or pick a recipe whose model anyone may download."
            )
            return out, None
        pending = [
            m["repo"]
            for m in licences(preset, huggingface.read_token())
            if m["access"] != "accepted"
        ]
        if pending:
            out["reason"] = (
                f"Accept the licence for {pending[0]} on HuggingFace first. "
                "Train a LoRA links to it under Model licences."
            )
            return out, None
    countries = terms["countries"]
    smallest = min(preset["hardware_profiles"].values(), key=lambda p: p["vram_mb"])
    query = vast_ai.offer_query(
        countries=countries,
        min_vram_mb=smallest["vram_mb"],
        min_ram_mb=smallest.get("ram_mb"),
        disk_gb=DISK_GB,
        # The run itself is checked per offer; this keeps out hosts that
        # leave before the results could be collected.
        min_duration_s=RETRIEVAL_DAYS * 86400,
    )
    offers = vast_ai.search_offers(key, query, countries)
    out["offers_found"] = len(offers)
    if not offers:
        out["reason"] = (
            "No machine in the allowed places meets PixlStash's terms right "
            "now (verified datacenter, one on-demand GPU, reliability 99% or "
            "more). Retry soon, or allow more places."
        )
        return out, None

    resolutions: dict = {}
    estimates = []
    for offer in offers:
        room = (usable_vram_mb(offer["gpu_ram"]), int(offer["cpu_ram"] or 0) or None)
        if room not in resolutions:
            try:
                resolutions[room] = presets.resolve(
                    preset,
                    subject=subject,
                    effort=effort,
                    fit="auto",
                    picture_count=picture_count,
                    vram_mb=room[0],
                    ram_mb=room[1],
                    pins=pins,
                    prompts=prompts,
                    preservation=preservation,
                )
            except presets.NoProfileFits as exc:
                logger.debug("Offer card %s MB does not fit: %s", room[0], exc)
                resolutions[room] = None
            except (TunableOverrideError, ValueError) as exc:
                # The pins were checked by the caller, so this is the offer's
                # figures.
                logger.warning(
                    "Offer card %s MB could not be resolved for %s: %s",
                    room[0],
                    preset["id"],
                    exc,
                )
                resolutions[room] = None
        resolution = resolutions[room]
        if resolution is None:
            continue
        ref = reference(hub, resolution)
        # The previews counted as the run would draw them on that card.
        previews = presets._preview_images(
            resolution["values"], resolution["previews_deferred"]
        )
        one = estimate(
            offer, resolution, ref, previews=previews, picture_count=picture_count
        )
        if one is not None:
            one["profile_label"] = resolution["profile_label"]
            estimates.append((one, resolution))

    if not estimates:
        out["reason"] = (
            "Machines were found, but none PixlStash can estimate a run on "
            "for this recipe. Retry soon, or allow more places."
        )
        return out, None
    out["cheapest_usd"] = round(min(e["cost_usd"] for e, _ in estimates), 2)
    by_time = terms.get("limit_kind") == "time"
    hours = terms.get("max_run_hours")
    picked = vast_ai.choose(
        [e for e, _ in estimates],
        terms["preference"],
        math.inf if by_time else terms["limit_usd"],
        max_seconds=hours * 3600 if by_time else None,
    )
    if picked is None:
        if by_time:
            quickest = min(e["seconds"] for e, _ in estimates)
            out["reason"] = (
                f"The quickest machine would take about {quickest / 3600:.1f} h, "
                f"over your {hours} h limit. Raise the limit or train less hard."
            )
        else:
            out["reason"] = (
                f"The cheapest machine would cost about ${out['cheapest_usd']:.2f}, "
                f"over your ${terms['limit_usd']:.2f} limit. Raise the limit or "
                "train less hard."
            )
        return out, None
    out["recommendation"] = picked
    return out, next(r for e, r in estimates if e is picked)
