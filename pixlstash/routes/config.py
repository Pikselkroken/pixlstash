import threading
import time
from datetime import datetime, timezone
from typing import Annotated, Literal, Optional
from fastapi import APIRouter, HTTPException, Query, Request, UploadFile
from fastapi.responses import Response as FastAPIResponse
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field
from sqlmodel import Session, col, select

from PIL import Image

from pixlstash.auth import is_local_or_tailscale_ip
from pixlstash.database import DBPriority
from pixlstash.db_models import LibrarySettings, Picture, User
from pixlstash.hub.workflows import (
    forget_model_ghosts,
    model_ghost_names,
    picture_ghost_count,
)
from pixlstash.db_models.tag import (
    DEFAULT_SMART_SCORE_PENALIZED_TAGS,
    DEFAULT_SMART_SCORE_PENALIZED_TAG_WEIGHT,
)
from pixlstash.pixl_logging import get_logger
from pixlstash.routes._helpers import read_json_object, require_hub
from pixlstash.routes.model_folders import register_comfyui_model_folders
from pixlstash.utils.host_open import open_in_file_manager
from pixlstash.utils.image_processing.colour_profile import convert_for_display
from pixlstash.utils.path_utils import LibraryRootsUnavailable
from pixlstash.utils.sql_chunking import chunked
from pixlstash.services import (
    comfy_cloud,
    comfyui_connections,
    comfyui_link_service,
    config_service,
    library_settings_service,
    scrapheap_service,
    workflow_ghost_service,
)
from pixlstash.services import (
    display_preferences,
    run_log,
    tag_shortcuts as tag_shortcut_service,
    vram_history,
)
from pixlstash.services.comfyui_service import live_runs, require_this_computer
from pixlstash.services.comfy_cloud_uploads import live_uploads
from pixlstash.services.model_downloads import live_downloads
from pixlstash.resources.arbiter import arbiter
from pixlstash.telemetry import mark_install_established
from pixlstash.server_config_io import persist_server_config
from pixlstash.utils.quality.smart_score_utils import smart_score_penalised_tags
from pixlstash.utils.service.caption_utils import stored_undesired_tags
from pixlstash.utils.service.smart_score_invalidation import (
    changed_penalised_tags,
    invalidate_all_anomaly_scores,
    apply_pending_invalidations,
    record_pending_invalidation,
)
from pixlstash.utils.service.user_settings_utils import (
    AI_TOOLKIT_CONFIG_KEYS,
    apply_user_config_patch,
    serialize_user_config,
)
from pixlstash.utils.watermark import get_default_watermark_bytes

logger = get_logger(__name__)


def _resolved_penalised_tags(raw) -> dict:
    """Resolve a stored ``smart_score_penalised_tags`` value to ``{tag: weight}``.

    Uses the same parser the scorer does, so the config-change diff is taken over the
    weights that actually reach the penalty rather than over the raw JSON text.
    """
    return smart_score_penalised_tags(
        raw,
        DEFAULT_SMART_SCORE_PENALIZED_TAGS,
        default_weight=DEFAULT_SMART_SCORE_PENALIZED_TAG_WEIGHT,
    )


def create_router(server) -> APIRouter:
    router = APIRouter()
    hw_monitor = config_service.HardwareMonitor()

    def _config_payload(user, request: Request) -> dict:
        """Serialise the user's config, with the library-owned settings merged in.

        The client sees one flat config object exactly as before. Behind it,
        ``similarity_character`` comes from the *active library* rather than from
        the user row: it is a character id in that vault, so the same number in
        another library is a different person (see
        pixlstash/db_models/library_settings.py).

        The ai-toolkit checkout and its Python are host paths, which only the
        §16.3 tier that ``GET /training/ai-toolkit/status`` carries may read;
        everyone else gets ``ai_toolkit_configured`` and nulls (#2295).
        """
        payload = serialize_user_config(user)
        payload["ai_toolkit_configured"] = bool(
            payload.get("ai_toolkit_repo_path") and payload.get("ai_toolkit_python")
        )
        if not _host_local(request):
            payload["ai_toolkit_repo_path"] = None
            payload["ai_toolkit_python"] = None
        payload["similarity_character"] = (
            library_settings_service.get_similarity_character(server.vault.db)
        )
        # The tags of the lightbox's Q and R keys.
        payload["tag_shortcuts"] = tag_shortcut_service.read(
            server.hub, getattr(user, "id", None)
        )
        # A table of its own in the hub (no new columns on ``user``).
        payload["auto_exclusive_after_oom"] = vram_history.auto_exclusive_after_oom(
            server.hub, getattr(user, "id", None)
        )
        # A table of its own in the hub too.
        payload["font_size"] = display_preferences.read(
            server.hub, getattr(user, "id", None)
        )
        payload["random_sort_seed"] = display_preferences.read_random_sort_seed(
            server.hub, getattr(user, "id", None)
        )
        payload["reduced_motion"] = display_preferences.read_reduced_motion(
            server.hub, getattr(user, "id", None)
        )
        return payload

    def _host_local(request: Request) -> bool:
        """Whether *request* passes the ``LOCAL_OWNER_ONLY`` locality rule (§16.3)."""
        return (
            is_local_or_tailscale_ip(server.auth.real_client_ip(request))
            or server.auth.allow_remote_host_ops
        )

    def _ensure_secure_when_required(request: Request):
        server.auth.ensure_secure_when_required(request)

    class ChangePasswordRequest(BaseModel):
        current_password: Optional[str] = None
        new_password: str = Field(
            ..., min_length=8, description="Password must be at least 8 characters long"
        )

    class CreateTokenRequest(BaseModel):
        description: Optional[str] = None
        scope: str = "ALL"
        resource_type: Optional[str] = None
        resource_id: Optional[int] = None
        expires_at: Optional[datetime] = None
        include_attachments: bool = False
        watermark: bool = True
        # A new share link sends pictures without their metadata unless the
        # owner unticks it (#3143). Left out, it is on for a READ token tied
        # to a resource (a share link) and off for any other, such as an AI
        # agent's read-only key. Kept only on a READ token.
        strip_metadata: Optional[bool] = None

    # ── Response models ───────────────────────────────────────────────────────
    # All response models use extra="allow" so that no field is ever silently
    # dropped during serialization, while still documenting the known keys.

    class UserConfigResponse(BaseModel):
        model_config = ConfigDict(extra="allow")

        description: Optional[str] = None
        sort: Optional[str] = None
        sort_order: Optional[str] = None
        descending: Optional[bool] = None
        random_sort_seed: Optional[int] = Field(
            default=None,
            description=(
                "The Random sort's seed. Set while the grid is sorted by Random, "
                "null otherwise; `sort` then holds the last other sort."
            ),
        )
        columns: Optional[int] = None
        thumbnail_size_level: Optional[int] = Field(
            default=None,
            description=(
                "Unified grid thumbnail size index (0..6, larger index means "
                "fewer/larger thumbnails). Default 3 = Medium."
            ),
        )
        sidebar_thumbnail_size: Optional[int] = None
        sidebar_width: Optional[int] = None
        thumbnail_mode: Optional[str] = Field(
            default=None,
            description=(
                "Grid thumbnail shape preference: 'square' renders a square cell "
                "cropped to the stored face-weighted rectangle; 'justified' lays "
                "out the full aspect-ratio-preserving thumbnail. This is a "
                "DISPLAY-ONLY preference - the frontend applies it instantly from "
                "the single stored bitmap; the backend never regenerates "
                "thumbnails when it changes."
            ),
        )
        show_stars: Optional[bool] = None
        show_face_bboxes: Optional[bool] = None
        show_hand_bboxes: Optional[bool] = None
        show_format: Optional[bool] = None
        show_resolution: Optional[bool] = None
        show_problem_icon: Optional[bool] = None
        show_set_tabs: Optional[bool] = Field(
            default=None,
            description=(
                "When true, each grid card shows the picture's sets as "
                "coloured tabs on its right edge."
            ),
        )
        compact_mode: Optional[bool] = None
        sidebar_docked: Optional[bool] = None
        sidebar_pinned: Optional[bool] = Field(
            default=None,
            description=(
                "When true the sidebar stays pinned open and takes layout "
                "space; when false it auto-hides and slides in on hover."
            ),
        )
        hide_purge_snapshot_warning: Optional[bool] = Field(
            default=None,
            description=(
                "When true, the post-purge warning about deleted pictures still "
                "present in snapshots is suppressed for this user."
            ),
        )
        expand_all_stacks: Optional[bool] = None
        date_format: Optional[str] = None
        theme_mode: Optional[str] = None
        comfyui_url: Optional[str] = None
        ai_toolkit_repo_path: Optional[str] = None
        ai_toolkit_python: Optional[str] = None
        ai_toolkit_commit: Optional[str] = None
        ai_toolkit_configured: Optional[bool] = Field(
            default=None,
            description=(
                "Whether an ai-toolkit checkout and its Python are saved. The two "
                "paths themselves are null unless the request is local (§16.3)."
            ),
        )
        public_url: Optional[str] = None
        similarity_character: Optional[int] = None
        stack_strictness: Optional[float] = None
        apply_tag_filter: Optional[bool] = None
        keep_models_in_memory: Optional[bool] = None
        max_vram_gb: Optional[float] = Field(
            default=None,
            description=(
                "The most PixlStash's own GPU work (tagging, search, faces) may "
                "hold, in GB. ComfyUI runs are not limited by it."
            ),
        )
        auto_exclusive_after_oom: Optional[bool] = Field(
            default=None,
            description=(
                "When a ComfyUI run of a workflow runs out of GPU memory, make "
                "that workflow run alone from then on. On unless turned off."
            ),
        )
        check_for_updates: Optional[bool] = None
        training_presets_auto_check: Optional[bool] = Field(
            default=None,
            description=(
                "Check pixlstash.dev for newer training recipes once a day, "
                "when the Train dialog opens. Off until turned on."
            ),
        )
        telemetry_send_install_id: Optional[bool] = Field(
            default=None,
            description=(
                "When true, the anonymous install ID is sent with update "
                "checks, which is what makes day-7/day-30 cohort retention "
                "computable. Off by default on every install."
            ),
        )
        telemetry_send_feature_usage: Optional[bool] = Field(
            default=None,
            description=(
                "When true, which features were used and whether they "
                "succeeded is sent. Never includes search queries themselves, "
                "only their shape. Off by default on every install."
            ),
        )
        telemetry_send_error_reports: Optional[bool] = Field(
            default=None,
            description=(
                "When true, error and crash reports are sent. Off by default "
                "on every install."
            ),
        )
        telemetry_send_hardware_profile: Optional[bool] = Field(
            default=None,
            description=(
                "When true, a coarse environment profile is sent: OS, GPU "
                "vendor, RAM bucket, install type, library-size bucket. Never "
                "file paths or the library location. Off by default on every "
                "install."
            ),
        )
        telemetry_consent_prompted: Optional[bool] = Field(
            default=None,
            description=(
                "True once the telemetry question has been put to the user. "
                "Set by the consent dialog so the question is asked exactly "
                "once and never re-raised. Declining is a recorded decision, "
                "not an unanswered prompt."
            ),
        )
        show_keyboard_hint: Optional[bool] = None
        grid_open_gesture: Optional[str] = None
        viewer_wheel_action: Optional[str] = None
        last_seen_version: Optional[str] = Field(
            default=None,
            description=(
                "The app version whose What's changed panel the owner has seen. "
                "Blank or null resets it."
            ),
        )
        whats_changed: Optional[dict] = Field(
            default=None,
            description=(
                'What\'s changed progress: {"done": [step ids], "checklist": bool, '
                '"card": bool}. Null resets it.'
            ),
        )
        guide_welcome_seen: Optional[str] = Field(
            default=None,
            description=(
                "The newest New in 2.x headline the Guide's welcome was shown "
                "for. Blank or null resets it, so the welcome shows again."
            ),
        )
        stack_cover_order: Optional[list[str]] = Field(
            default=None,
            description=(
                "The order a new stack is sorted in, so its first picture is "
                "the cover: favourite, stars, smart_score, resolution and "
                "newest or oldest, once each. Null resets it to the default."
            ),
        )
        embed_watermark: Optional[bool] = None
        keep_workflow_on_export: Optional[bool] = Field(
            default=None,
            description=(
                "Exports keep generation data (ComfyUI workflow, prompt, "
                "A1111 parameters). Off by default; the Export panel's switch "
                "reads and writes it."
            ),
        )
        smart_score_penalised_tags: Optional[dict] = None
        hidden_tags: Optional[list] = None
        undesired_tags: Optional[list[str]] = Field(
            default=None,
            description=(
                "Tags auto-tagging never adds, whichever tagger runs. A re-tag "
                "removes the ones the tagger gave a picture and keeps the ones a "
                "person added. At most 500 tags of up to 100 characters. Null or "
                "an empty list clears it."
            ),
        )
        tagger_settings: Optional[dict] = None
        reduced_motion: Optional[bool] = Field(
            default=None, description="Less motion in the app. False when not set."
        )
        font_size: Optional[str] = Field(
            default=None, description="`small`, `medium` or `large`."
        )
        tag_shortcuts: Optional[list[str]] = Field(
            default=None,
            description=(
                "The tags the lightbox's Q and R keys switch: two strings, Q's "
                "then R's, blank for a key with no tag."
            ),
        )

    class PenalisedTagsResponse(BaseModel):
        model_config = ConfigDict(extra="allow")

        smart_score_penalised_tags: Optional[dict] = None

    class PatchUserConfigResponse(BaseModel):
        model_config = ConfigDict(extra="allow")

        status: str
        updated: bool
        config: UserConfigResponse

    class ChangePasswordResponse(BaseModel):
        model_config = ConfigDict(extra="allow")

        status: str

    class MeAuthResponse(BaseModel):
        model_config = ConfigDict(extra="allow")

        username: Optional[str] = None
        has_password: bool

    class CreateTokenResponse(BaseModel):
        model_config = ConfigDict(extra="allow")

        token: str
        token_id: int
        scope: str
        resource_type: Optional[str] = None
        resource_id: Optional[int] = None
        expires_at: Optional[datetime] = None
        include_attachments: bool
        watermark: bool
        strip_metadata: bool = False

    class TokenListItemResponse(BaseModel):
        model_config = ConfigDict(extra="allow")

        id: int
        description: Optional[str] = None
        scope: str
        resource_type: Optional[str] = None
        resource_id: Optional[int] = None
        resource_name: Optional[str] = None
        expires_at: Optional[datetime] = None
        created_at: Optional[datetime] = None
        last_used_at: Optional[datetime] = None
        include_attachments: bool
        watermark: bool
        strip_metadata: bool = False
        all_libraries: bool = False
        # Bound to one client address (the ComfyUI link key).
        source_bound: bool = False

    class DeleteTokenResponse(BaseModel):
        model_config = ConfigDict(extra="allow")

        status: str
        deleted_id: int

    class PatchTokenResponse(BaseModel):
        model_config = ConfigDict(extra="allow")

        status: str
        id: int
        watermark: bool
        strip_metadata: bool = False

    class WatermarkUploadResponse(BaseModel):
        model_config = ConfigDict(extra="allow")

        status: str

    class SharedResourceIdsResponse(BaseModel):
        model_config = ConfigDict(extra="allow")

        resource_type: str
        ids: list[int]

    class BatchSharedPictureIdsResponse(BaseModel):
        model_config = ConfigDict(extra="allow")

        shared_ids: list[int]

    class RevokeTokensResponse(BaseModel):
        model_config = ConfigDict(extra="allow")

        status: str
        deleted_count: int

    class SessionContextResponse(BaseModel):
        model_config = ConfigDict(extra="allow")

        is_owner: bool
        scope: str
        resource_type: Optional[str] = None
        resource_id: Optional[int] = None
        expires_at: Optional[datetime] = None
        include_attachments: Optional[bool] = None

    class WorkersProgressResponse(BaseModel):
        model_config = ConfigDict(extra="allow")

        status: str
        workers: dict
        runs: list[dict] = []
        finished: Optional[list[dict]] = Field(
            default_factory=list,
            description=(
                "The runs of this library that ended, newest first, one per "
                "workflow per `POST /workflows/run` (`services/run_log.py`). "
                "Empty for any token but the owner's; null when they could "
                "not be read, which is not the same as none."
            ),
        )
        downloads: list[dict] = []
        process: dict
        resources: Optional[dict] = Field(
            default=None,
            description=(
                "The VRAM arbiter's view of this machine's GPUs: each device's "
                "memory and budget, who holds it, every lease (granted or "
                "waiting, with why it waits and what can be done), and the "
                "PixlStash work paused to make room. Null for any token but "
                "the owner's."
            ),
        )

    class WatchFoldersResponse(BaseModel):
        model_config = ConfigDict(extra="allow")

        status: str
        watch_folders: list[str]

    class FilesystemRootsResponse(BaseModel):
        model_config = ConfigDict(extra="allow")

        status: str
        filesystem_roots: list[str]

    class SnapshotConfigResponse(BaseModel):
        model_config = ConfigDict(extra="allow")

        status: str
        daily_snapshots: bool

    class ScrapheapRetentionConfigResponse(BaseModel):
        """The scrapheap auto-purge retention window currently in effect."""

        model_config = ConfigDict(
            extra="allow",
            json_schema_extra={
                "example": {
                    "status": "success",
                    "scrapheap_retention_days": 30,
                    "scrapheap_retention_reduced_at": "2026-07-22T09:15:00+00:00",
                    "scrapheap_retention_choices": [30, 60, 90, 120],
                    "scrapheap_retention_grace_days": 1,
                }
            },
        )

        status: str
        scrapheap_retention_days: Optional[int] = Field(
            default=None,
            description=(
                "Days an UNPROTECTED (managed) picture stays in the scrapheap "
                "before it is permanently purged. `null` means Never - "
                "auto-purge is disabled entirely, and that is the **default**: "
                "a server on which nobody has saved a window reports `null` and "
                "never deletes anything on a timer. Protected reference-folder "
                "originals (allow_delete_file=false) are exempt from this "
                "timer at any value and are only ever destroyed by the manual, "
                "consent-gated delete-forever."
            ),
            examples=[30],
        )
        scrapheap_retention_reduced_at: Optional[str] = Field(
            default=None,
            description=(
                "ISO 8601 UTC instant at which the window was last LOWERED, or "
                "null if it never was. A picture soft-deleted before this "
                "instant gets `scrapheap_retention_grace_days` extra day(s), so "
                "shortening the window is never retroactively instantaneous. "
                "Turning auto-purge ON (Never -> a finite window) counts as a "
                "lowering and is stamped too. Untouched when the window is "
                "raised, switched to Never, or re-saved unchanged."
            ),
            examples=["2026-07-22T09:15:00+00:00"],
        )
        scrapheap_retention_choices: list[int] = Field(
            default=[],
            description=(
                "The day values this server accepts, in ascending order. Any "
                "other integer is rejected with 422; `null` (Never) is always "
                "accepted and is not listed here."
            ),
            examples=[[30, 60, 90, 120]],
        )
        scrapheap_retention_grace_days: int = Field(
            default=0,
            description=(
                "Extra days granted to pictures that were already in the "
                "scrapheap when the window was last lowered."
            ),
            examples=[1],
        )

    class ScrapheapRetentionImpactResponse(BaseModel):
        """What lowering the retention window to a candidate value would destroy."""

        model_config = ConfigDict(
            extra="allow",
            json_schema_extra={
                "example": {
                    "would_purge_count": 412,
                    "first_purge_at": "2026-07-23T09:15:00+00:00",
                }
            },
        )

        would_purge_count: int = Field(
            description=(
                "How many scrapheap pictures the auto-purge would permanently "
                "destroy under the candidate window, counted at the moment the "
                "change would first bite (see `first_purge_at`) so it can never "
                "understate the consequence. EXCLUDES protected reference-folder "
                "originals and locked-set members, which the sweep never "
                "destroys. `0` when the candidate window is not a REDUCTION "
                "(raising it, setting it for the first time, or re-saving the "
                "same value destroys nothing new) - show no confirmation then."
            ),
            examples=[412],
        )
        first_purge_at: Optional[str] = Field(
            default=None,
            description=(
                "ISO 8601 UTC instant at which those deletions would begin, i.e. "
                "when the reduction's grace floor elapses if the change were "
                "applied now. Nothing is destroyed before this. `null` when "
                "`would_purge_count` is 0."
            ),
            examples=["2026-07-23T09:15:00+00:00"],
        )

    class OpenServerConfigResponse(BaseModel):
        model_config = ConfigDict(extra="allow")

        status: str

    @router.get(
        "/users/me/config",
        summary="Get current user config",
        response_model=UserConfigResponse,
        description="Returns the authenticated user's UI and behavior configuration payload.",
    )
    def get_me_config(request: Request):
        _ensure_secure_when_required(request)
        user = server.auth.get_user_for_request(request)
        return _config_payload(user, request)

    @router.get(
        "/users/me/penalised-tags",
        summary="Get penalised tags",
        response_model=PenalisedTagsResponse,
        description="Returns the smart-score penalised tags for the authenticated user. Accessible to READ-scoped tokens.",
    )
    def get_me_penalised_tags(request: Request):
        _ensure_secure_when_required(request)
        user = server.auth.get_user_for_request(request)
        config = _config_payload(user, request)
        return {"smart_score_penalised_tags": config["smart_score_penalised_tags"]}

    def _host_ops_allowed(request: Request) -> bool:
        """Whether this request may register and scan model folders.

        The same locality rule the model-folder routes get from the gate
        (``LOCAL_OWNER_ONLY``, §16.3): saving a ComfyUI address must not be a
        way round it. A refused request still saves the address; it is logged.
        """
        if _host_local(request):
            return True
        client_ip = server.auth.real_client_ip(request)
        logger.info(
            "ComfyUI address saved from %s; its model folders are not registered "
            "because host operations are local-only (allow_remote_host_ops is off).",
            client_ip,
        )
        return False

    def _register_comfyui_model_folders(base_url: str) -> None:
        try:
            register_comfyui_model_folders(server, base_url)
        except Exception:
            logger.exception(
                "Adding ComfyUI's model folders at %s to the shelf failed; the "
                "ComfyUI URL is saved and the folders can be added by hand.",
                base_url,
            )

    @router.patch(
        "/users/me/config",
        summary="Update current user config",
        response_model=PatchUserConfigResponse,
        description="Applies a partial config patch for the authenticated user and returns updated settings.",
    )
    async def patch_me_config(request: Request):
        _ensure_secure_when_required(request)
        # The authz gate enforces OWNER_ONLY on this route before the handler runs;
        # require_user_id here only fetches the (owner) user id the update needs.
        user_id = server.auth.require_user_id(request)

        start_time = time.time()
        logger.debug(f"[TIMING] PATCH /users/me/config called at {start_time:.3f}")
        patch_data = await read_json_object(request)
        refused = [key for key in AI_TOOLKIT_CONFIG_KEYS if key in patch_data]
        if refused:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"{', '.join(refused)} cannot be set here. Save the ai-toolkit "
                    "checkout and its Python with PUT /api/v1/training/ai-toolkit/config."
                ),
            )
        auto_exclusive = patch_data.pop("auto_exclusive_after_oom", None)
        if auto_exclusive is not None and not isinstance(auto_exclusive, bool):
            raise HTTPException(
                status_code=400, detail="auto_exclusive_after_oom must be true or false"
            )
        tag_shortcuts = None
        if tag_shortcut_service.CONFIG_KEY in patch_data:
            # Its own hub table too: checked before any write, stored after the
            # user row, so a refused PATCH saves nothing.
            require_hub(server, "No hub is attached to keep the Q and R tags in.")
            try:
                tag_shortcuts = tag_shortcut_service.validate(
                    patch_data.pop(tag_shortcut_service.CONFIG_KEY)
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        font_size = None
        if display_preferences.CONFIG_KEY in patch_data:
            # Its own hub table, not the user row. Checked here, before any
            # write, and stored only once the user row has been saved, so a
            # PATCH refused for any value saves none of them.
            require_hub(server, "No hub is attached to keep the font size in.")
            try:
                font_size = display_preferences.validate(
                    patch_data.pop(display_preferences.CONFIG_KEY)
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        # The Random sort's seed, kept the same way. Null is a value here: it
        # says the sort is no longer Random.
        patches_random_seed = display_preferences.RANDOM_SORT_KEY in patch_data
        random_seed = None
        if patches_random_seed:
            require_hub(server, "No hub is attached to keep the Random sort in.")
            try:
                random_seed = display_preferences.validate_random_sort_seed(
                    patch_data.pop(display_preferences.RANDOM_SORT_KEY)
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        reduced_motion = None
        if display_preferences.REDUCED_MOTION_KEY in patch_data:
            require_hub(server, "No hub is attached to keep reduced motion in.")
            try:
                reduced_motion = display_preferences.validate_reduced_motion(
                    patch_data.pop(display_preferences.REDUCED_MOTION_KEY)
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        def _refuse_orphaning_a_link(user, value) -> None:
            """A linked current connection keeps its address (#2194).

            Clearing it would drop the connection with its key still live, and
            a new address would leave the key bound to the old one. Switching
            to another listed address leaves the key alone.
            """
            current = comfyui_connections.current_id(user)
            if value in ("", None, "null") and comfy_cloud.is_cloud(user.comfyui_url):
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "Workflows run on Comfy Cloud. Remove the connection in "
                        "Settings › ComfyUI, which deletes its API key too."
                    ),
                )
            if not comfyui_link_service.link_record(server, current):
                return
            if value not in ("", None, "null") and comfyui_connections.is_listed(
                user, str(value).strip()
            ):
                return
            raise HTTPException(
                status_code=409,
                detail=(
                    "The current ComfyUI is linked with its own key. Remove the "
                    "connection or edit its address in Settings › ComfyUI, which "
                    "revokes the key first."
                ),
            )

        def _refuse_another_computer(user, value) -> None:
            """Only a ComfyUI on this computer, or Comfy Cloud (#5396). The
            saved address sent back unchanged passes, so a settings save still
            works while an older build's address is current."""
            if value in ("", None, "null"):
                return
            new = str(value).strip()
            # Exact but for the trailing slash: any other change is checked.
            if new.rstrip("/") == (user.comfyui_url or "").rstrip("/"):
                return
            try:
                require_this_computer(new)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        def preview_patch(session: Session, user_id: int):
            """Validate the patch and work out which tag weights would change.

            Runs against a detached copy and commits nothing, so the diff is
            known *before* anything is written. That ordering is what lets the
            invalidation be recorded durably first; see the comment on the write
            below.
            """
            user = session.get(User, user_id)
            if user is None:
                raise HTTPException(status_code=404, detail="User not found")

            if "comfyui_url" in patch_data:
                _refuse_orphaning_a_link(user, patch_data["comfyui_url"])
                _refuse_another_computer(user, patch_data["comfyui_url"])
            old_penalised_tags = _resolved_penalised_tags(
                user.smart_score_penalised_tags
            )
            probe = User(**user.model_dump())
            try:
                would_update = apply_user_config_patch(probe, patch_data)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            if not would_update:
                return set(), old_penalised_tags, old_penalised_tags
            new_penalised_tags = _resolved_penalised_tags(
                probe.smart_score_penalised_tags
            )
            # Diff the *resolved* weight tables, not the raw JSON strings: a
            # reordered or reformatted payload with identical weights must not
            # trigger a re-score.
            return (
                changed_penalised_tags(old_penalised_tags, new_penalised_tags),
                old_penalised_tags,
                new_penalised_tags,
            )

        def update_user(session: Session, user_id: int):
            user = session.get(User, user_id)
            if user is None:
                raise HTTPException(status_code=404, detail="User not found")

            consent_was_prompted = bool(
                getattr(user, "telemetry_consent_prompted", False)
            )
            install_id_was_enabled = bool(
                getattr(user, "telemetry_send_install_id", False)
            )
            if "comfyui_url" in patch_data:
                # Again on the row being written: the connection may have been
                # made or linked since the preview.
                _refuse_orphaning_a_link(user, patch_data["comfyui_url"])
            try:
                updated = apply_user_config_patch(user, patch_data)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

            consent_is_prompted = bool(
                getattr(user, "telemetry_consent_prompted", False)
            )
            install_id_is_enabled = bool(
                getattr(user, "telemetry_send_install_id", False)
            )
            # A fresh identity is a valid new-install cohort member only when
            # telemetry is accepted as part of the first consent decision. If
            # that decision declines it, a later opt-in's first ping describes
            # an established install. The second condition retries the
            # demotion on that later opt-in if the original file write failed.
            exclude_from_new_cohort = (
                not consent_was_prompted
                and consent_is_prompted
                and not install_id_is_enabled
            ) or (
                consent_was_prompted
                and not install_id_was_enabled
                and install_id_is_enabled
            )
            if exclude_from_new_cohort:
                # Do this before commit. Once the opt-in is visible to the
                # periodic sender, the on-disk identity must already carry the
                # established classification.
                mark_install_established(server.server_config_path)
            if updated:
                session.add(user)
                session.commit()
                session.refresh(user)
            install_id_turned_on = (
                updated and not install_id_was_enabled and install_id_is_enabled
            )
            return user, updated, install_id_turned_on

        changed_tags, old_penalised_tags, new_penalised_tags = (
            server.hub_engine.run_immediate_read_task(preview_patch, user_id)
        )

        # ``similarity_character`` belongs to the active library, not to the
        # user: it is a row id in that vault's character table, so the same
        # number in another library is a different person (see
        # pixlstash/db_models/library_settings.py). Split it out before the hub
        # write so the hub never becomes a second, stale home for it. The config
        # API stays one flat object; only the storage is split.
        if "similarity_character" in patch_data:
            raw_character = patch_data.pop("similarity_character")
            if raw_character in ("", None, "null"):
                character_id = None
            elif isinstance(raw_character, str) and raw_character.isdigit():
                character_id = int(raw_character)
            else:
                character_id = raw_character
            library_settings_service.set_similarity_character(
                server.vault.db, character_id
            )

        # Record the invalidation in the vault BEFORE committing the setting to
        # the hub. The two live in different databases and SQLite has no
        # transaction spanning both, so one of them has to go first, and this
        # order is the one that fails safe. Crash after the record and before the
        # setting: the record is applied against unchanged weights and the scores
        # recompute to the values they already had, costing work and nothing
        # else. The other order would leave the setting saved with no record that
        # a recompute is owed, and a stale smart score is a plausible number, so
        # nothing would ever notice.
        if changed_tags:
            salt = server.library_registry.active_library().settings_salt
            old_fingerprint = library_settings_service.compute_settings_fingerprint(
                salt, old_penalised_tags
            )
            new_fingerprint = library_settings_service.compute_settings_fingerprint(
                salt, new_penalised_tags
            )

            def record(session: Session):
                record_pending_invalidation(session, changed_tags)
                # The record repairs this library, so its fingerprint moves with
                # it, or the next open reads the old one as a change made while
                # closed and clears every smart score. Only a fingerprint of the
                # old weights moves; any other is a repair that open still owes.
                # If the hub write below fails, that open clears every score:
                # work, and nothing else.
                settings = session.exec(select(LibrarySettings)).one()
                if settings.settings_fingerprint == old_fingerprint:
                    settings.settings_fingerprint = new_fingerprint
                    session.add(settings)
                session.commit()

            server.vault.db.run_task(record, priority=DBPriority.IMMEDIATE)

        # The hub owns the user row. The five library-scoped fields (§5) still
        # ride along here rather than in the vault's library_settings row; see
        # the note in pixlstash/hub/schema.py.
        user, updated, install_id_turned_on = server.hub_engine.run_task(
            update_user, user_id, priority=DBPriority.IMMEDIATE
        )
        if install_id_turned_on:
            # After the commit, so the ping goes out with consent persisted
            # and the cohort classification above already on disk.
            server.send_telemetry_ping_after_opt_in()
        tag_shortcuts_changed = tag_shortcuts is not None and tag_shortcuts != (
            tag_shortcut_service.read(server.hub, user_id)
        )
        if tag_shortcuts_changed:
            tag_shortcut_service.write(server.hub, user_id, tag_shortcuts)
            updated = True
        # Written only when it differs, so an unchanged size is not an update.
        font_size_changed = font_size is not None and font_size != (
            display_preferences.read(server.hub, user_id)
        )
        if font_size_changed:
            display_preferences.write(server.hub, user_id, font_size)
        random_seed_changed = patches_random_seed and random_seed != (
            display_preferences.read_random_sort_seed(server.hub, user_id)
        )
        if random_seed_changed:
            display_preferences.write_random_sort_seed(server.hub, user_id, random_seed)
        reduced_motion_changed = reduced_motion is not None and reduced_motion != (
            display_preferences.read_reduced_motion(server.hub, user_id)
        )
        if reduced_motion_changed:
            display_preferences.write_reduced_motion(
                server.hub, user_id, reduced_motion
            )
        # Keep the process-local owner cache coherent with its new hub home.
        # Background work (notably smart scoring) has no request from which to
        # reload these settings.
        server.auth.user = user
        server._user = user

        if changed_tags:
            # Apply the recorded invalidation now, so the user sees the effect
            # immediately. Consuming the record and NULLing the scores share one
            # vault transaction, so that half cannot tear.
            #
            # A failure here is not the end of the story: the record is already
            # durable, and PendingScoreInvalidationFinder drains it on its next
            # sweep. Logged rather than raised for exactly that reason, because
            # the setting is saved and the repair is already scheduled.
            try:
                server.vault.db.run_task(
                    apply_pending_invalidations, priority=DBPriority.IMMEDIATE
                )
            except Exception:
                logger.exception(
                    "Penalised tags changed (%s) and the invalidation is "
                    "recorded, but applying it now failed. Scores for pictures "
                    "carrying those tags stay stale until the pending-"
                    "invalidation finder drains the record.",
                    ", ".join(sorted(changed_tags)),
                )

        if changed_tags:
            # The NULL-reset already committed atomically above; just nudge the scheduler
            # so MissingSmartScoreFinder promptly re-scores the cleared rows. wake() is a
            # scheduler poke, not a DB write, so it need not be inside the transaction.
            server.vault.wake()
        if (
            updated
            and "comfyui_url" in patch_data
            and user.comfyui_url
            and _host_ops_allowed(request)
        ):
            # Off the request: ComfyUI may be slow or down, and the URL is saved
            # whether or not its model folders can be read.
            threading.Thread(
                target=_register_comfyui_model_folders,
                args=(user.comfyui_url.rstrip("/"),),
                name="comfyui-model-folders",
                daemon=True,
            ).start()
        if "keep_models_in_memory" in patch_data:
            server.vault.set_keep_models_in_memory(
                getattr(user, "keep_models_in_memory", True)
            )
        if "max_vram_gb" in patch_data:
            server.vault.set_max_vram_usage_gb(getattr(user, "max_vram_gb", None))
        if "undesired_tags" in patch_data:
            server.vault.set_undesired_tags(
                stored_undesired_tags(getattr(user, "undesired_tags", None))
            )
        if "tagger_settings" in patch_data:
            import json as _json

            raw = getattr(user, "tagger_settings", None)
            if raw:
                try:
                    settings = _json.loads(raw)
                    # The threshold offset moves both the anomaly apply gate and the
                    # penalty's u = (p - t)/(1 - t) normalisation, so every cached score
                    # with an anomaly component goes stale when it changes. Capture the
                    # resolved offset either side of the apply and invalidate only on a
                    # real move (an identical save must not re-score).
                    old_offset = server.vault.get_pixlstash_tagger_threshold_offset()
                    server.vault.set_tagger_settings(settings)
                    new_offset = server.vault.get_pixlstash_tagger_threshold_offset()
                    if new_offset != old_offset:

                        def _reset_anomaly_scores(session: Session) -> None:
                            invalidate_all_anomaly_scores(
                                session, context="tagger threshold offset config"
                            )
                            session.commit()

                        server.vault.db.run_task(
                            _reset_anomaly_scores, priority=DBPriority.LOW
                        )
                        server.vault.wake()
                except (ValueError, TypeError) as exc:
                    logger.warning(
                        "Could not apply tagger_settings from patch: %s", exc
                    )
        if auto_exclusive is not None:
            if auto_exclusive != vram_history.auto_exclusive_after_oom(
                server.hub, user_id
            ):
                vram_history.set_auto_exclusive_after_oom(
                    server.hub, user_id, auto_exclusive
                )
                updated = True
        updated = (
            updated
            or font_size_changed
            or random_seed_changed
            or reduced_motion_changed
        )
        elapsed = time.time() - start_time
        logger.debug(
            f"[TIMING] PATCH /users/me/config completed in {elapsed:.3f} seconds"
        )
        return {
            "status": "success",
            "updated": updated,
            "config": _config_payload(user, request),
        }

    @router.post(
        "/users/me/auth",
        summary="Change current user password",
        response_model=ChangePasswordResponse,
        description="Changes the authenticated user's password according to auth policy.",
    )
    def change_me_password(payload: ChangePasswordRequest, request: Request):
        result = server.auth.change_password(request, payload)
        server._user = server.auth.user
        return result

    @router.get(
        "/users/me/auth",
        summary="Get auth state",
        response_model=MeAuthResponse,
        description="Returns authentication and session-related information for the current request.",
    )
    def get_me_auth(request: Request):
        return server.auth.get_auth_info(request)

    @router.post(
        "/users/me/token",
        summary="Create API token",
        response_model=CreateTokenResponse,
        description="Creates a personal access token for the authenticated user.",
    )
    def create_me_token(payload: CreateTokenRequest, request: Request):
        return server.auth.create_token(
            request,
            payload.description,
            scope=payload.scope,
            resource_type=payload.resource_type,
            resource_id=payload.resource_id,
            expires_at=payload.expires_at,
            include_attachments=payload.include_attachments,
            watermark=payload.watermark,
            strip_metadata=payload.strip_metadata,
        )

    @router.get(
        "/users/me/token",
        summary="List API tokens",
        response_model=list[TokenListItemResponse],
        description="Lists personal access tokens owned by the authenticated user.",
    )
    def list_me_tokens(request: Request):
        return server.auth.list_tokens(request)

    @router.delete(
        "/users/me/token/{token_id}",
        summary="Delete API token",
        response_model=DeleteTokenResponse,
        description="Deletes one personal access token by id for the authenticated user.",
    )
    def delete_me_token(token_id: int, request: Request):
        return server.auth.delete_token(request, token_id)

    class UpdateTokenRequest(BaseModel):
        watermark: Optional[bool] = None
        strip_metadata: Optional[bool] = None

    @router.patch(
        "/users/me/token/{token_id}",
        summary="Update API token",
        response_model=PatchTokenResponse,
        description=(
            "Updates mutable fields on a personal access token: `watermark` and "
            "`strip_metadata`. A field left out keeps its value."
        ),
    )
    def patch_me_token(token_id: int, payload: UpdateTokenRequest, request: Request):
        return server.auth.update_token(
            request,
            token_id,
            watermark=payload.watermark,
            strip_metadata=payload.strip_metadata,
        )

    class TokenLibrariesRequest(BaseModel):
        all_libraries: bool

    class TokenLibrariesResponse(BaseModel):
        status: str
        id: int
        all_libraries: bool

    @router.put(
        "/users/me/token/{token_id}/libraries",
        summary="Set which libraries an API token covers",
        response_model=TokenLibrariesResponse,
        description=(
            "A token works only in the library it was created in. "
            "`all_libraries: true` lets it work in whichever library is open, "
            "so an agent's token keeps working when the library is switched; "
            "`false` pins it to the library that is open now. Share links "
            "and the ComfyUI link key cannot be widened. Only the owner's own "
            "session, on the local network, may call this; a token cannot."
        ),
    )
    def put_me_token_libraries(
        token_id: int, payload: TokenLibrariesRequest, request: Request
    ):
        return server.auth.set_token_libraries(
            request, token_id, all_libraries=payload.all_libraries
        )

    # ── Watermark image endpoints ─────────────────────────────────────────────

    @router.get(
        "/users/me/watermark",
        summary="Get watermark image",
        response_class=FastAPIResponse,
        responses={200: {"content": {"image/png": {}}}},
        description="Returns the user's watermark as a PNG. Returns the default if no custom watermark is set.",
    )
    def get_me_watermark(request: Request):
        _ensure_secure_when_required(request)
        user = server.auth.get_user_for_request(request)
        img_bytes = getattr(user, "watermark_image", None) if user else None
        if not img_bytes:
            img_bytes = get_default_watermark_bytes()
        if not img_bytes:
            raise HTTPException(status_code=404, detail="No watermark available")
        return FastAPIResponse(
            content=img_bytes,
            media_type="image/png",
            headers={"X-Content-Type-Options": "nosniff"},
        )

    @router.post(
        "/users/me/watermark",
        summary="Upload custom watermark",
        response_model=WatermarkUploadResponse,
        description="Uploads a PNG/JPEG/WebP image to use as the user's watermark.",
    )
    async def post_me_watermark(file: UploadFile, request: Request):
        _ensure_secure_when_required(request)
        user_id = server.auth.require_user_id(request)
        if file.content_type not in ("image/png", "image/jpeg", "image/webp"):
            raise HTTPException(
                status_code=400, detail="Only PNG, JPEG, or WebP images are accepted"
            )
        data = await file.read()
        if len(data) > 4 * 1024 * 1024:
            raise HTTPException(
                status_code=400, detail="Watermark image must be under 4 MB"
            )

        # Validate the image with Pillow and transcode to PNG.
        # This rejects spoofed content-type and ensures the GET endpoint
        # can always return a consistent media_type of image/png.
        try:
            from io import BytesIO

            img = Image.open(BytesIO(data))
            img.verify()  # raises on corrupt/invalid data
            # Re-open after verify() (verify() leaves the file in an unusable state)
            img = convert_for_display(Image.open(BytesIO(data)), "RGBA")
            png_buf = BytesIO()
            img.save(png_buf, format="PNG")
            png_data = png_buf.getvalue()
        except Exception as exc:
            raise HTTPException(
                status_code=400, detail=f"Invalid image data: {exc}"
            ) from exc

        def _save(session: Session, uid: int, img_data: bytes):
            user = session.get(User, uid)
            if user is None:
                raise HTTPException(status_code=404, detail="User not found")
            user.watermark_image = img_data
            session.add(user)
            session.commit()

        server.hub_engine.run_task(
            _save, user_id, png_data, priority=DBPriority.IMMEDIATE
        )
        return {"status": "ok"}

    @router.delete(
        "/users/me/watermark",
        summary="Remove custom watermark",
        response_model=WatermarkUploadResponse,
        description="Removes the user's custom watermark; the default will be used for new shares.",
    )
    def delete_me_watermark(request: Request):
        _ensure_secure_when_required(request)
        user_id = server.auth.require_user_id(request)

        def _clear(session: Session, uid: int):
            user = session.get(User, uid)
            if user is None:
                raise HTTPException(status_code=404, detail="User not found")
            user.watermark_image = None
            session.add(user)
            session.commit()

        server.hub_engine.run_task(_clear, user_id, priority=DBPriority.IMMEDIATE)
        return {"status": "ok"}

    @router.get(
        "/users/me/shared-resource-ids",
        summary="Get shared resource IDs",
        response_model=SharedResourceIdsResponse,
        description=(
            "Returns the IDs of resources of the given type that have at least one "
            "active READ share token. Accepts ?resource_type= (character, picture_set, project, picture)."
        ),
    )
    def get_shared_resource_ids(resource_type: str, request: Request):
        valid = {"character", "picture_set", "project", "picture"}
        if resource_type not in valid:
            raise HTTPException(
                status_code=400,
                detail=f"resource_type must be one of: {', '.join(sorted(valid))}",
            )
        return server.auth.get_shared_resource_ids(request, resource_type)

    class BatchSharedPictureIdsRequest(BaseModel):
        picture_ids: list[int] = Field(default_factory=list)

    @router.post(
        "/users/me/shared-picture-ids/batch",
        summary="Batch check shared picture IDs",
        response_model=BatchSharedPictureIdsResponse,
        description="Given a list of picture IDs, returns which ones have active READ share tokens.",
    )
    def batch_shared_picture_ids(
        payload: BatchSharedPictureIdsRequest, request: Request
    ):
        return server.auth.batch_get_shared_picture_ids(request, payload.picture_ids)

    @router.delete(
        "/users/me/tokens/by-resource",
        summary="Revoke all tokens for a resource",
        response_model=RevokeTokensResponse,
        description="Deletes all READ tokens scoped to a specific resource (by type and id).",
    )
    def revoke_tokens_for_resource(
        resource_type: str, resource_id: int, request: Request
    ):
        return server.auth.revoke_tokens_for_resource(
            request, resource_type, resource_id
        )

    @router.get(
        "/session/context",
        summary="Get session access context",
        response_model=SessionContextResponse,
        description=(
            "Returns the access scope for the current session or token. "
            "Accepts ?token= query parameter so unauthenticated share-link "
            "recipients can discover what the token grants before loading the UI."
        ),
    )
    def get_session_context(request: Request):
        return server.auth.get_session_context(request)

    def _finished_runs(library_uuid: str | None) -> list[dict] | None:
        """The poll's ``finished``; ``None``, logged, when it cannot be read:
        a poll that failed over it would take every other row with it, and
        an empty list would say nothing finished."""

        def existing(ids: list[int]) -> set[int]:
            def read(session):
                found = set()
                for batch in chunked(sorted(set(ids))):
                    found.update(
                        session.exec(
                            select(Picture.id).where(
                                col(Picture.id).in_(batch),
                                Picture.deleted.is_(False),
                            )
                        ).all()
                    )
                return found

            return server.vault.db.run_immediate_read_task(read)

        try:
            return run_log.finished(require_hub(server), library_uuid, existing)
        except Exception:
            logger.exception(
                "The finished runs could not be read, so the Tasks tab keeps "
                "the ones it last had."
            )
            return None

    @router.get(
        "/workers/progress",
        summary="Get worker progress",
        response_model=WorkersProgressResponse,
        description=(
            "Returns background worker progress plus process CPU, RAM, and VRAM "
            "usage metrics. runs lists the ComfyUI runs in flight in this "
            "library, oldest first, each with its run_id, prompt_id (null "
            "while held), label, workflow_id, status (waiting for the GPU, "
            "queued or running) and percent (the running node's own "
            "progress); empty for any token but the owner's. "
            "finished lists the runs that ended (the Tasks tab's Finished "
            "group), newest first, each with its id (what DELETE "
            "/workflows/runs/{run_id} takes), workflow_id, label, ended_at, "
            "status (completed or failed), message, made (how many pictures "
            "it imported), picture_ids (those still in the library) and "
            "offer (its changes from the workflow can still be saved); "
            "likewise for the owner only. "
            "downloads lists the model downloads running or just ended "
            "(`POST /model-downloads`), likewise for the owner only. "
            "resources is the VRAM arbiter's snapshot, null for any token but "
            "the owner's."
        ),
    )
    def get_workers_progress(request: Request):
        _ensure_secure_when_required(request)
        server.auth.require_user_id(request)
        return {
            "status": "success",
            "workers": server.vault.get_worker_progress(),
            # A run is the owner's, and its label names one of their workflows
            # or recipes: a narrower token is told of none.
            "runs": (
                live_runs(request.state.library_lease.library_uuid)
                if server.auth.is_unscoped_owner_request(request)
                else []
            ),
            # The owner's as the runs are, and their pictures are named
            # wherever in the library they were filed.
            "finished": (
                _finished_runs(request.state.library_lease.library_uuid)
                if server.auth.is_unscoped_owner_request(request)
                else []
            ),
            # Machine-wide, and they name the owner's folders and files.
            "downloads": (
                live_downloads()
                if server.auth.is_unscoped_owner_request(request)
                else []
            ),
            # The owner's LoRAs on their way to their Comfy Cloud account.
            "uploads": (
                live_uploads() if server.auth.is_unscoped_owner_request(request) else []
            ),
            "process": hw_monitor.get_usage(),
            # The machine's GPUs and who holds them: the owner's alone, like
            # the runs, since a lease label names a workflow.
            "resources": (
                arbiter().snapshot()
                if server.auth.is_unscoped_owner_request(request)
                else None
            ),
        }

    @router.get(
        "/server-config/watch-folders",
        summary="List watch folders",
        response_model=WatchFoldersResponse,
        description="Returns watch-folder paths from import-folder records in the database.",
    )
    def get_watch_folders(request: Request):
        _ensure_secure_when_required(request)
        if getattr(request.state, "token_scope", None) is not None:
            raise HTTPException(
                status_code=403,
                detail="Not available for token-authenticated requests.",
            )
        # A listing, not a safety check, so the refusal is about honesty rather
        # than containment: reporting `[]` when the read failed tells the owner
        # they have no watch folders, which is how someone adds a duplicate of
        # one they already have or concludes their folders were lost. Say so
        # instead, and say it as a refusal rather than as an unhandled 500.
        try:
            folders = config_service.get_import_folder_paths(server.vault)
        except LibraryRootsUnavailable as exc:
            logger.warning("Could not list the watch folders: %s", exc)
            raise HTTPException(
                status_code=503,
                detail=(
                    "PixlStash could not read your watched folders just now. "
                    "Try again in a moment."
                ),
            ) from exc
        return {
            "status": "success",
            "watch_folders": folders,
        }

    @router.get(
        "/server-config/filesystem-roots",
        summary="List filesystem browser roots",
        response_model=FilesystemRootsResponse,
        description=(
            "Returns the configured filesystem browser root paths. "
            "When non-empty, the filesystem browser is restricted to these directories. "
            "An empty list means the browser is unrestricted."
        ),
    )
    def get_filesystem_roots(request: Request):
        _ensure_secure_when_required(request)
        if getattr(request.state, "token_scope", None) is not None:
            raise HTTPException(
                status_code=403,
                detail="Not available for token-authenticated requests.",
            )
        roots = [
            r
            for r in (server._server_config.get("filesystem_roots") or [])
            if isinstance(r, str) and r
        ]
        return {"status": "success", "filesystem_roots": roots}

    @router.get(
        "/server-config/snapshots",
        summary="Get snapshot configuration",
        response_model=SnapshotConfigResponse,
        description="Returns server-level snapshot configuration.",
    )
    def get_snapshot_config(request: Request):
        _ensure_secure_when_required(request)
        return {
            "status": "success",
            "daily_snapshots": server._server_config.get("daily_snapshots", True),
        }

    class SnapshotConfigPatch(BaseModel):
        daily_snapshots: bool

    @router.patch(
        "/server-config/snapshots",
        summary="Update snapshot configuration",
        response_model=SnapshotConfigResponse,
        description="Updates snapshot configuration. Changes take effect immediately and are persisted to server-config.json.",
    )
    def patch_snapshot_config(request: Request, body: SnapshotConfigPatch):
        _ensure_secure_when_required(request)
        server._server_config["daily_snapshots"] = body.daily_snapshots
        server.vault.set_daily_snapshots_enabled(body.daily_snapshots)
        config_path = getattr(server, "_server_config_path", None)
        if config_path:
            persist_server_config(config_path, server._server_config)
        return {"status": "success", "daily_snapshots": body.daily_snapshots}

    def _scrapheap_retention_payload() -> dict:
        """Build the scrapheap-retention response from server-config."""
        reduced_at = scrapheap_service.read_retention_reduced_at(server._server_config)
        return {
            "status": "success",
            "scrapheap_retention_days": scrapheap_service.read_retention_days(
                server._server_config
            ),
            "scrapheap_retention_reduced_at": (
                reduced_at.isoformat() if reduced_at else None
            ),
            "scrapheap_retention_choices": list(
                scrapheap_service.RETENTION_DAY_CHOICES
            ),
            "scrapheap_retention_grace_days": scrapheap_service.REDUCTION_GRACE_DAYS,
        }

    @router.get(
        "/server-config/scrapheap-retention",
        summary="Get scrapheap retention configuration",
        response_model=ScrapheapRetentionConfigResponse,
        description=(
            "Returns the scrapheap auto-purge retention window. An UNPROTECTED "
            "(managed) picture left in the scrapheap longer than "
            "`scrapheap_retention_days` is permanently deleted by a background "
            "task; `null` means Never (auto-purge disabled), which is the "
            "default until someone saves a window. Protected reference-folder "
            "originals are exempt from the timer entirely."
        ),
    )
    def get_scrapheap_retention_config(request: Request):
        _ensure_secure_when_required(request)
        return _scrapheap_retention_payload()

    class ScrapheapRetentionConfigPatch(BaseModel):
        model_config = ConfigDict(
            json_schema_extra={"example": {"scrapheap_retention_days": 60}}
        )

        scrapheap_retention_days: Optional[int] = Field(
            default=None,
            description=(
                "New retention window in days - one of 30, 60, 90, 120 - or "
                "`null` for Never (disables auto-purge). Any other value is a "
                "422. Saving NEVER purges anything: the change takes effect on "
                "the next scheduled sweep."
            ),
            examples=[60],
        )

    @router.patch(
        "/server-config/scrapheap-retention",
        summary="Update scrapheap retention configuration",
        response_model=ScrapheapRetentionConfigResponse,
        description=(
            "Sets the scrapheap auto-purge window (one of 30/60/90/120 days, or "
            "null for Never) and persists it to server-config.json. **This is "
            "the only thing that ever enables the auto-purge**: until it is "
            "called with a finite window the server stays on the Never default "
            "and the timer deletes nothing. Saving does NOT purge anything "
            "synchronously - the background retention task is the only thing "
            "that ever deletes, and it never touches protected reference-folder "
            "originals. Lowering the window, INCLUDING turning it on "
            "(Never -> 30), stamps `scrapheap_retention_reduced_at`, which puts "
            "a floor of one grace day under EVERY picture's deadline - so even "
            "a 400-day-old scrapheap item survives at least a day after the "
            "change. Raising it, switching to Never, or saving the same value "
            "leaves that stamp untouched."
        ),
        responses={
            422: {
                "description": "scrapheap_retention_days is not 30/60/90/120 or null."
            }
        },
    )
    def patch_scrapheap_retention_config(
        request: Request, body: ScrapheapRetentionConfigPatch
    ):
        _ensure_secure_when_required(request)
        new_days = body.scrapheap_retention_days
        if (
            new_days is not None
            and int(new_days) not in scrapheap_service.RETENTION_DAY_CHOICES
        ):
            raise HTTPException(
                status_code=422,
                detail=(
                    "scrapheap_retention_days must be one of "
                    f"{list(scrapheap_service.RETENTION_DAY_CHOICES)} or null "
                    "(Never)."
                ),
            )
        # Config write only. No purge is triggered here, by design: an automatic
        # file-destruction path must never fire inside a settings save.
        effective_days, reduced_at = scrapheap_service.apply_retention_config(
            server._server_config, new_days
        )
        server.vault.set_scrapheap_retention(effective_days, reduced_at)
        config_path = getattr(server, "_server_config_path", None)
        if config_path:
            persist_server_config(config_path, server._server_config)
        return _scrapheap_retention_payload()

    class GhostRetentionConfigResponse(BaseModel):
        model_config = ConfigDict(extra="allow")

        status: str
        workflow_ghost_retention: str
        workflow_ghost_retention_choices: list[str]
        picture_ghosts: int | None = Field(
            None,
            description="Picture ghosts the active library holds. Null without a hub.",
        )
        model_ghosts: int | None = Field(
            None,
            description=(
                "Model names and digests recipes keep for models not on the shelf, "
                "hub-wide. "
                "Null without a hub."
            ),
        )

    def _ghost_retention_payload() -> dict:
        """Build the picture-ghost retention response from server-config."""
        hub = getattr(server, "hub", None)
        library_uuid = getattr(server.vault, "library_uuid", None)
        return {
            "picture_ghosts": (
                picture_ghost_count(hub, library_uuid) if hub and library_uuid else None
            ),
            "model_ghosts": len(model_ghost_names(hub)) if hub else None,
            "status": "success",
            "workflow_ghost_retention": workflow_ghost_service.read_ghost_retention(
                server._server_config
            ),
            "workflow_ghost_retention_choices": list(
                workflow_ghost_service.GHOST_RETENTION_CHOICES
            ),
        }

    @router.get(
        "/server-config/ghost-retention",
        summary="Get picture-ghost retention configuration",
        response_model=GhostRetentionConfigResponse,
        description=(
            "Returns which picture ghosts a purge is allowed to keep. A "
            "**ghost** is the thumbnail AND the prompt of a picture that has "
            "been permanently destroyed, held in the hub so a dehydrated stack "
            "member can be made again.\n\n"
            "`off` keeps none. `covered` (the default) keeps a ghost only where "
            "a SURVIVING picture already carries the same workflow instance "
            "hash, so the retained prompt is one the library already holds and "
            "the only marginal exposure is a thumbnail of a near-duplicate. "
            "`on` keeps every ghost."
        ),
    )
    def get_ghost_retention_config(request: Request):
        _ensure_secure_when_required(request)
        return _ghost_retention_payload()

    class GhostRetentionConfigPatch(BaseModel):
        model_config = ConfigDict(
            json_schema_extra={"example": {"workflow_ghost_retention": "covered"}}
        )

        workflow_ghost_retention: Annotated[
            Literal[workflow_ghost_service.GHOST_RETENTION_CHOICES],
            # Matched case- and space-blind, as the setting always has been.
            BeforeValidator(lambda value: str(value).strip().lower()),
        ] = Field(
            description=("One of `off`, `covered` or `on`. Any other value is a 422."),
            examples=["covered"],
        )

    @router.patch(
        "/server-config/ghost-retention",
        summary="Update picture-ghost retention configuration",
        response_model=GhostRetentionConfigResponse,
        description=(
            "Sets which picture ghosts a purge may keep and persists it to "
            "server-config.json.\n\n"
            "**Saving destroys nothing.** Lowering the position is a statement "
            "about what FUTURE purges may retain; clearing what is already held "
            "is `DELETE /server-config/ghost-retention/ghosts`. Raising it to "
            "`on` does not resurrect a ghost that was never written."
        ),
        responses={
            422: {"description": "workflow_ghost_retention is not off/covered/on."}
        },
    )
    def patch_ghost_retention_config(request: Request, body: GhostRetentionConfigPatch):
        _ensure_secure_when_required(request)
        workflow_ghost_service.apply_ghost_retention(
            server, body.workflow_ghost_retention
        )
        return _ghost_retention_payload()

    class GhostEraseResponse(BaseModel):
        status: str
        ghosts_erased: int

    @router.delete(
        "/server-config/ghost-retention/ghosts",
        summary="Erase the active library's picture ghosts",
        response_model=GhostEraseResponse,
        description=(
            "Permanently destroys every picture ghost the active library "
            "holds. Nothing that was destroyed can be made again afterwards. "
            "Other libraries' ghosts are untouched. The retention setting is "
            "unchanged, so later purges keep ghosts again unless it is `off`."
        ),
    )
    def erase_picture_ghosts(request: Request):
        _ensure_secure_when_required(request)
        hub = getattr(server, "hub", None)
        library_uuid = getattr(server.vault, "library_uuid", None)
        if hub is None or not library_uuid:
            raise HTTPException(
                status_code=503,
                detail="No hub-registered library is open, so there are no ghosts.",
            )
        return {
            "status": "success",
            "ghosts_erased": workflow_ghost_service.erase_library_ghosts(
                server.vault.db, hub, library_uuid
            ),
        }

    class ModelGhostForgetResponse(BaseModel):
        status: str
        names_forgotten: int

    @router.delete(
        "/server-config/ghost-retention/model-ghosts",
        summary="Forget the names of models no longer on the shelf",
        response_model=ModelGhostForgetResponse,
        description=(
            "Permanently forgets every `.safetensors` filename, and every "
            "loader `*_sha256` digest, a workflow recipe keeps for a model that "
            "is not on the shelf. The workflows stay and still "
            "group, because their hashes are computed from the names rather "
            "than containing them; they read as models whose names are "
            "forgotten. Hub-wide: a model name is not a fact about one library."
        ),
    )
    def forget_model_ghost_names(
        request: Request,
        expected: Optional[int] = Query(
            None,
            ge=0,
            description=(
                "The count the person confirmed. When the set has changed size "
                "since, nothing is forgotten and the answer is a 409."
            ),
        ),
    ):
        _ensure_secure_when_required(request)
        hub = require_hub(server, "No hub is attached, so there are no model ghosts.")
        forgotten = forget_model_ghosts(hub, expected)
        if forgotten is None:
            raise HTTPException(
                status_code=409,
                detail="The model ghosts changed since they were counted. Nothing was forgotten.",
            )
        return {"status": "success", "names_forgotten": forgotten}

    @router.get(
        "/server-config/scrapheap-retention/impact",
        summary="Preview the impact of a scrapheap retention change",
        response_model=ScrapheapRetentionImpactResponse,
        description=(
            "Reports what LOWERING the scrapheap retention window to `days` "
            "would permanently destroy, so the UI can confirm before applying a "
            "reduction instead of silently wiping a long-lived scrapheap on a "
            "dropdown change.\n\n"
            "**Pure read.** It applies nothing, stamps no "
            "`scrapheap_retention_reduced_at`, and schedules no purge; call "
            "`PATCH /server-config/scrapheap-retention` to actually apply the "
            "value.\n\n"
            "`would_purge_count` is computed with the same helpers the sweep "
            "itself uses, so it cannot drift from reality, and excludes the "
            "pictures the sweep never touches (protected reference-folder "
            "originals and locked-set members). It is evaluated at "
            "`first_purge_at` - the instant the reduction's grace floor "
            "elapses - rather than at now, so pictures that expire during the "
            "grace day are counted rather than omitted.\n\n"
            "Returns `{would_purge_count: 0, first_purge_at: null}` when `days` "
            "is not lower than the current window."
        ),
        responses={
            422: {"description": "days is not one of 30/60/90/120."},
        },
    )
    def get_scrapheap_retention_impact(
        request: Request,
        days: int = Query(
            ...,
            description=(
                "Candidate retention window in days - one of 30, 60, 90, 120. "
                "Any other value is a 422. ('Never' is never a reduction, so "
                "there is nothing to preview for it.)"
            ),
            examples=[30],
        ),
    ):
        _ensure_secure_when_required(request)
        if int(days) not in scrapheap_service.RETENTION_DAY_CHOICES:
            raise HTTPException(
                status_code=422,
                detail=(
                    "days must be one of "
                    f"{list(scrapheap_service.RETENTION_DAY_CHOICES)}."
                ),
            )
        return scrapheap_service.retention_impact(
            server.vault,
            datetime.now(timezone.utc),
            int(days),
            scrapheap_service.read_retention_days(server._server_config),
        )

    @router.post(
        "/server-config/open",
        summary="Open server config location",
        response_model=OpenServerConfigResponse,
        description="Opens the server config path in the operating system file browser.",
    )
    def open_server_config(request: Request):
        _ensure_secure_when_required(request)
        config_path = getattr(server, "_server_config_path", None)
        opened = open_in_file_manager(config_path)
        return {"status": "success" if opened else "failed"}

    return router
