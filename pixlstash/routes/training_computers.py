"""The computer training runs on, and Vast.ai's connection (#4581).

The Models sidebar's top slot picks the default computer: this one or Vast.ai.
Vast.ai is one row, not a marketplace: the quote here searches its offers on
the owner's terms and returns the one machine PixlStash would rent.

The Vast.ai key and the owner's HuggingFace token are stored by a local owner
only, and no route reads either back. Starting a run on Vast.ai is the jobs
route's (``pixlstash/routes/training.py``); this router only quotes.
"""

import os
from typing import Literal, Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from pixlstash.pixl_logging import get_logger
from pixlstash.resources.ledger import ledger
from pixlstash.services import huggingface, training_computers, vast_ai
from pixlstash.training import presets, rented_quote
from pixlstash.training.config_render import TunableOverrideError

logger = get_logger(__name__)

MAX_PICTURE_COUNT = 1_000_000
CREDIT_KEY_REFUSED = "Vast.ai did not accept this API key. Check it on the Keys page."
CREDIT_UNREADABLE = "Vast.ai's credit could not be read. Try again soon."


class DefaultBody(BaseModel):
    """``PUT /training/computers/default``."""

    model_config = ConfigDict(extra="forbid")

    computer: Literal["this", "vastai"] = Field(
        description="`this` trains here; `vastai` rents a GPU on Vast.ai."
    )


class LicencesBody(BaseModel):
    """``POST /training/huggingface/licences``."""

    model_config = ConfigDict(extra="forbid")

    preset: str = Field(default=presets.DEFAULT_PRESET)


class ModelLicence(BaseModel):
    """One gated model a recipe downloads."""

    repo: str
    access: Literal["open", "accepted", "needs_licence", "no_token", "unknown"]
    url: str = Field(description="The model's page, where its licence is accepted.")


class LicencesAnswer(BaseModel):
    models: list[ModelLicence] = Field(
        description="The recipe's gated models; empty when none is gated."
    )


class TokenBody(BaseModel):
    """``POST /training/huggingface/token``."""

    model_config = ConfigDict(extra="forbid")

    token: SecretStr = Field(description="A HuggingFace access token. Never returned.")


class KeyBody(BaseModel):
    """``POST /training/computers/vastai/key``."""

    model_config = ConfigDict(extra="forbid")

    api_key: SecretStr = Field(description="A Vast.ai API key. Never returned.")


class VastTermsBody(BaseModel):
    """``PATCH /training/computers/vastai/settings``: any of the terms."""

    model_config = ConfigDict(extra="forbid")

    countries: Optional[list[str]] = Field(
        default=None,
        description=(
            "Two-letter codes the machine may be in, or null for anywhere. "
            "Leave the key out to keep the current choice."
        ),
    )
    preference: Optional[Literal["cheapest", "balanced", "fastest"]] = None
    limit_usd: Optional[float] = Field(
        default=None,
        description=(
            "The most a run's estimate may come to, in US dollars: GPU time and "
            "bandwidth. Storage while results wait is quoted apart."
        ),
    )
    limit_kind: Optional[Literal["cost", "time"]] = Field(
        default=None, description="Whether a run is limited by cost or by time."
    )
    send_hf_token: Optional[bool] = Field(
        default=None,
        description=(
            "Give a rented machine the owner's HuggingFace token, for a model "
            "whose licence they accepted."
        ),
    )
    max_run_hours: Optional[Literal[1, 2, 4, 8, 12, 24]] = Field(
        default=None, description="The longest a run may take, with a time limit."
    )
    idle_timeout_minutes: Optional[Literal[30, 120, 240, 480]] = Field(
        default=None,
        description=(
            "How long a rented machine waits without hearing from PixlStash "
            "before it destroys itself; null for never."
        ),
    )


class QuoteBody(BaseModel):
    """``POST /training/computers/vastai/quote``: the run to price."""

    model_config = ConfigDict(extra="forbid")

    preset: str = Field(default=presets.DEFAULT_PRESET)
    subject: Literal["person", "style", "thing"]
    effort: Literal["gentle", "standard", "strong"] = "standard"
    picture_count: int = Field(..., ge=0, le=MAX_PICTURE_COUNT)
    pins: Optional[dict] = None


class ThisComputer(BaseModel):
    """This machine's card, as the slot names it."""

    gpu_name: Optional[str] = Field(description="The card's name, no vendor.")
    vram_mb: Optional[int] = Field(description="Its memory; null when unread.")


class VastState(BaseModel):
    """Vast.ai's connection and terms. Never the key."""

    connected: bool = Field(description="A key is stored.")
    balance_usd: Optional[float] = Field(description="The account's credit.")
    balance_error: Optional[str] = Field(description="Why it could not be read.")
    countries: Optional[list[str]] = Field(
        description="Allowed two-letter codes; null is anywhere, [] none chosen."
    )
    preference: Literal["cheapest", "balanced", "fastest"]
    limit_usd: float = Field(
        description="The most a run's estimate may come to; storage apart."
    )
    idle_timeout_minutes: Optional[int] = Field(
        description=(
            "How long a machine whose run has ended waits for PixlStash before "
            "it stops, keeping the results; null never."
        )
    )
    limit_kind: Literal["cost", "time"] = Field(
        description="A run is limited by `limit_usd` or by `max_run_hours`."
    )
    max_run_hours: int = Field(description="The longest a run may take, by time.")
    send_hf_token: bool = Field(
        description="A rented machine is given the owner's HuggingFace token."
    )
    referral_url: str = Field(description="PixlStash's sign-up link.")
    keys_url: str = Field(description="Vast.ai's API key page.")


class HuggingFaceState(BaseModel):
    """The owner's HuggingFace token. Never the token."""

    connected: bool = Field(description="A token is stored.")
    new_token_url: str = Field(description="HuggingFace's form for a read token.")


class ComputersListing(BaseModel):
    """``GET /training/computers``, and every write's answer."""

    default: Literal["this", "vastai"]
    this: ThisComputer
    vast: VastState
    huggingface: HuggingFaceState


class QuoteParts(BaseModel):
    """Seconds of each part of a rented run."""

    start: int
    download: int
    train: int
    collect: int


class Recommendation(BaseModel):
    """The one machine PixlStash would rent, and the whole run on it."""

    offer_id: int
    gpu_name: str
    country: Optional[str]
    place: str
    vram_mb: int
    seconds: int = Field(description="The whole run, start to collected.")
    cost_usd: float = Field(description="GPU hours and bandwidth.")
    storage_usd_per_day: float = Field(
        description="While results wait on the stopped machine."
    )
    retrieval_days: int = Field(description="How long results can wait there.")
    reliability: float
    dph_total: float = Field(description="Vast.ai's price an hour.")
    basis: Literal["measured", "rough"]
    profile_label: str
    parts: QuoteParts


class QuoteAnswer(BaseModel):
    """``POST /training/computers/vastai/quote``."""

    recommendation: Optional[Recommendation] = Field(
        description="Null when nothing fits; `reason` says why."
    )
    reason: Optional[str]
    preference: Literal["cheapest", "balanced", "fastest"]
    limit_usd: float
    limit_kind: Literal["cost", "time"]
    max_run_hours: Optional[int]
    countries: Optional[list[str]]
    offers_found: int
    cheapest_usd: Optional[float]


def create_router(server) -> APIRouter:
    """Build the training-computer router bound to *server*."""
    router = APIRouter()
    # The key and the settings live beside the hub: the machine's, not a library's.
    folder = os.path.dirname(server.server_config_path)
    vast_ai.keep_key_in(folder)
    huggingface.keep_token_in(folder)
    training_computers.keep_in(folder)

    def _ensure_secure(request: Request) -> None:
        server.auth.ensure_secure_when_required(request)

    def _this_computer() -> dict:
        device = ledger().pixlstash_device()
        reading = ledger().device(device) if device else None
        if reading is None or not reading.measurable:
            return {"gpu_name": None, "vram_mb": None}
        return {
            "gpu_name": rented_quote.card_name(reading.name),
            "vram_mb": reading.total_mb,
        }

    def _vast(settings: dict) -> dict:
        key = vast_ai.read_key()
        out = {
            **settings["vast"],
            "connected": key is not None,
            "balance_usd": None,
            "balance_error": None,
            "referral_url": vast_ai.REFERRAL_URL,
            "keys_url": vast_ai.KEYS_URL,
        }
        if key is not None:
            try:
                out["balance_usd"] = vast_ai.balance(key)
            except vast_ai.VastRefused as exc:
                # Fixed text, not the exception's: nothing of the call reaches
                # the answer.
                out["balance_error"] = (
                    CREDIT_KEY_REFUSED
                    if exc.status in (401, 403)
                    else CREDIT_UNREADABLE
                )
        return out

    def _listing() -> dict:
        settings = training_computers.read()
        return {
            "default": settings["default"],
            "this": _this_computer(),
            "vast": _vast(settings),
            "huggingface": {
                "connected": huggingface.read_token() is not None,
                "new_token_url": huggingface.NEW_TOKEN_URL,
            },
        }

    def _save(change) -> None:
        """Apply *change* to the stored settings, read and written as one."""
        try:
            training_computers.update(change)
        except OSError as exc:
            logger.error("The training computer could not be saved: %s", exc)
            raise HTTPException(
                status_code=500, detail="The setting could not be saved."
            ) from exc

    @router.get(
        "/training/computers",
        response_model=ComputersListing,
        summary="Where training runs, and Vast.ai's connection",
        description=(
            "The default computer (`this` or `vastai`), this computer's GPU, and "
            "Vast.ai: whether a key is stored (never the key), its credit, the "
            "countries, preference and per-run limit. Owner-only."
        ),
    )
    def list_training_computers(request: Request):
        _ensure_secure(request)
        return _listing()

    @router.put(
        "/training/computers/default",
        response_model=ComputersListing,
        summary="Choose the computer training runs on",
    )
    def set_default_computer(payload: DefaultBody, request: Request):
        _ensure_secure(request)

        def change(settings):
            settings["default"] = payload.computer

        _save(change)
        logger.info("Training now runs on %s by default.", payload.computer)
        return _listing()

    @router.post(
        "/training/computers/vastai/key",
        response_model=ComputersListing,
        summary="Connect Vast.ai with an API key",
        description=(
            "Checks the key with Vast.ai and keeps it on this server, readable "
            "by this account only. Answers the listing, never the key. 400 when "
            "Vast.ai refuses the key, 502 when it does not answer; neither "
            "stores anything."
        ),
    )
    def connect_vast(payload: KeyBody, request: Request):
        _ensure_secure(request)
        key = payload.api_key.get_secret_value().strip()
        if not vast_ai.is_key(key):
            raise HTTPException(
                status_code=400, detail="That does not look like a Vast.ai API key."
            )
        try:
            vast_ai.balance(key, fresh=True)
        except vast_ai.VastRefused as exc:
            # 400, not 401: a 401 would sign the owner out of PixlStash.
            status = 400 if exc.status in (401, 403) else 502
            raise HTTPException(status_code=status, detail=str(exc)) from exc
        try:
            vast_ai.store_key(key)
        except OSError as exc:
            # The error names the file, never the key.
            logger.error("The Vast.ai key could not be stored: %s", exc)
            raise HTTPException(
                status_code=500,
                detail="The key could not be stored for this account only.",
            ) from exc
        logger.info("Vast.ai is connected.")
        return _listing()

    @router.delete(
        "/training/computers/vastai/key",
        response_model=ComputersListing,
        summary="Disconnect Vast.ai and delete its key",
    )
    def disconnect_vast(request: Request):
        _ensure_secure(request)

        # The default moves first: a failed delete then leaves a working key,
        # never a default that points at a missing one.
        def change(settings):
            if settings["default"] == "vastai":
                settings["default"] = "this"

        _save(change)
        try:
            vast_ai.forget_key()
        except OSError as exc:
            logger.error("The Vast.ai key could not be deleted: %s", exc)
            raise HTTPException(
                status_code=500, detail="The key could not be deleted."
            ) from exc
        logger.info("Vast.ai is disconnected; its key is deleted.")
        return _listing()

    @router.post(
        "/training/huggingface/token",
        response_model=ComputersListing,
        summary="Store the owner's HuggingFace token",
        description=(
            "Checks the token with HuggingFace and keeps it on this server, "
            "readable by this account only. Local training runs are given it; "
            "rented ones never are. Answers the listing, never the token. 400 "
            "when HuggingFace refuses it, 502 when it does not answer."
        ),
    )
    def store_huggingface_token(payload: TokenBody, request: Request):
        _ensure_secure(request)
        token = payload.token.get_secret_value().strip()
        if not huggingface.is_token(token):
            raise HTTPException(
                status_code=400,
                detail="That does not look like a HuggingFace token (hf_…).",
            )
        try:
            name = huggingface.whoami(token)
        except huggingface.HuggingFaceRefused as exc:
            # 400, not 401: a 401 would sign the owner out of PixlStash.
            status = 400 if exc.status in (401, 403) else 502
            raise HTTPException(status_code=status, detail=str(exc)) from exc
        try:
            huggingface.store_token(token)
        except OSError as exc:
            # The error names the file, never the token.
            logger.error("The HuggingFace token could not be stored: %s", exc)
            raise HTTPException(
                status_code=500,
                detail="The token could not be stored for this account only.",
            ) from exc
        logger.info("A HuggingFace token for %r is stored.", name)
        return _listing()

    @router.post(
        "/training/huggingface/licences",
        response_model=LicencesAnswer,
        summary="Which of a recipe's models need a licence, and whether it is accepted",
        description=(
            "Asks HuggingFace, with the owner's stored token, whether each gated "
            "model the recipe downloads may be downloaded. Never answers the "
            "token. Owner-only."
        ),
    )
    def huggingface_licences(payload: LicencesBody, request: Request):
        _ensure_secure(request)
        preset = presets.get_preset(payload.preset)
        if preset is None:
            raise HTTPException(
                status_code=404, detail=f"No training recipe '{payload.preset}'."
            )
        return {"models": rented_quote.licences(preset, huggingface.read_token())}

    @router.delete(
        "/training/huggingface/token",
        response_model=ComputersListing,
        summary="Delete the owner's HuggingFace token",
    )
    def forget_huggingface_token(request: Request):
        _ensure_secure(request)
        try:
            huggingface.forget_token()
        except OSError as exc:
            logger.error("The HuggingFace token could not be deleted: %s", exc)
            raise HTTPException(
                status_code=500, detail="The token could not be deleted."
            ) from exc
        logger.info("The HuggingFace token is deleted.")
        return _listing()

    @router.patch(
        "/training/computers/vastai/settings",
        response_model=ComputersListing,
        summary="Change where and how PixlStash rents on Vast.ai",
    )
    def update_vast_terms(payload: VastTermsBody, request: Request):
        _ensure_secure(request)
        patch = payload.model_dump(exclude_unset=True)
        if "preference" in patch and patch["preference"] is None:
            del patch["preference"]
        for name in ("limit_usd", "limit_kind", "max_run_hours", "send_hf_token"):
            if name in patch and patch[name] is None:
                del patch[name]
        try:
            checked = training_computers.check_vast(patch)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        def change(settings):
            settings["vast"].update(checked)

        _save(change)
        logger.info("The Vast.ai terms changed: %s", sorted(checked))
        return _listing()

    @router.post(
        "/training/computers/vastai/quote",
        response_model=QuoteAnswer,
        summary="The machine PixlStash would rent for a run, and its cost",
        description=(
            "Searches Vast.ai for offers on the owner's terms, estimates the "
            "whole run on each, and picks one by the preference within the "
            "limit. 200 with `recommendation` null and a `reason` when nothing "
            "fits. Rents nothing. Owner-only."
        ),
    )
    def quote_vast(payload: QuoteBody, request: Request):
        _ensure_secure(request)
        key = vast_ai.read_key()
        if key is None:
            raise HTTPException(status_code=409, detail="Vast.ai is not connected.")
        terms = training_computers.read()["vast"]
        countries = terms["countries"]
        if countries == []:
            raise HTTPException(
                status_code=409,
                detail="Choose where the machine may be in Vast.ai settings first.",
            )
        preset = presets.get_preset(payload.preset)
        if preset is None:
            raise HTTPException(
                status_code=404, detail=f"No training recipe '{payload.preset}'."
            )
        try:
            pins = presets.validate_pins(preset, payload.pins)
        except (TunableOverrideError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        try:
            answer, _ = rented_quote.quote_run(
                server.hub,
                key,
                terms,
                preset,
                subject=payload.subject,
                effort=payload.effort,
                picture_count=payload.picture_count,
                pins=pins,
            )
        except vast_ai.VastRefused as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return answer

    return router
