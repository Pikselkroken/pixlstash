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

from pixlstash.hub.db import HubDatabase
from pixlstash.pixl_logging import get_logger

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
