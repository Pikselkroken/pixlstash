import json
from typing import List, Optional, TYPE_CHECKING

from sqlalchemy import Column, LargeBinary
from sqlmodel import Field, SQLModel, Relationship

from .picture import SortMechanism
from .tag import DEFAULT_SMART_SCORE_PENALIZED_TAGS

if TYPE_CHECKING:
    from .user_token import UserToken


class User(SQLModel, table=True):
    id: int = Field(default=None, primary_key=True)
    username: Optional[str] = Field(default=None, index=True)
    password_hash: Optional[str] = Field(default=None)

    # User settings (persisted in the database)
    description: Optional[str] = Field(default="PixlStash default configuration")
    sort: Optional[str] = Field(default=SortMechanism.Keys.DATE.name)
    descending: bool = Field(default=True)
    columns: Optional[int] = Field(default=4)
    sidebar_thumbnail_size: Optional[int] = Field(default=48)
    # Grid thumbnail shape: "square" (force-crop to a square cell) or
    # "justified" (aspect-ratio-preserving thumbnails for a justified grid).
    thumbnail_mode: Optional[str] = Field(default="square")
    # Unified grid thumbnail size index (0..6, larger index = fewer/larger
    # thumbnails). Default 3 = Medium.
    thumbnail_size_level: Optional[int] = Field(default=3)
    sidebar_width: Optional[int] = Field(default=240)
    show_stars: bool = Field(default=True)
    show_face_bboxes: Optional[bool] = Field(default=False)
    show_hand_bboxes: Optional[bool] = Field(default=False)
    show_format: Optional[bool] = Field(default=True)
    show_resolution: Optional[bool] = Field(default=True)
    show_problem_icon: Optional[bool] = Field(default=True)
    # A picture's sets as coloured tabs on its grid card (#3320).
    show_set_tabs: Optional[bool] = Field(default=True)
    show_stacks: Optional[bool] = Field(default=True)
    compact_mode: Optional[bool] = Field(default=True)
    # Sidebar width preference: False = full sidebar, True = narrow icon dock.
    sidebar_docked: Optional[bool] = Field(default=False)
    # Sidebar visibility preference: True = pinned open (takes layout space),
    # False = auto-hide (slides in as an overlay on hover). Set in Settings.
    sidebar_pinned: Optional[bool] = Field(default=True)
    # Dismissal of the "deleted pictures still in snapshots" warning shown after
    # a permanent purge. True = the user opted out of seeing it again.
    hide_purge_snapshot_warning: Optional[bool] = Field(default=False)
    date_format: Optional[str] = Field(default="locale")
    # Dark by default. Only a NEW row takes it: every existing user already
    # carries the theme they chose (or the light one they were given), and a
    # column default never rewrites a stored value.
    theme_mode: Optional[str] = Field(default="dark")
    comfyui_url: Optional[str] = Field(default=None)
    # Every ComfyUI the owner can run on, as JSON (#2167); the current one is
    # the entry at comfyui_url. NULL reads as the one saved address. See
    # services/comfyui_connections.py.
    comfyui_connections: Optional[str] = Field(default=None)
    # ai-toolkit training config (non-secret paths; HF_TOKEN is operator-env-provided).
    ai_toolkit_repo_path: Optional[str] = Field(default=None)
    ai_toolkit_python: Optional[str] = Field(default=None)
    ai_toolkit_commit: Optional[str] = Field(default=None)
    # Check pixlstash.dev for newer training recipes once a day (#2122). None
    # until the owner has been asked, which the Train dialog does once.
    training_presets_auto_check: Optional[bool] = Field(default=None)
    public_url: Optional[str] = Field(default=None)
    similarity_character: Optional[int] = Field(default=None)
    stack_strictness: Optional[float] = Field(default=0.92)
    smart_score_penalised_tags: Optional[str] = Field(
        default_factory=lambda: json.dumps(DEFAULT_SMART_SCORE_PENALIZED_TAGS)
    )
    hidden_tags: Optional[str] = Field(default_factory=lambda: json.dumps([]))
    apply_tag_filter: bool = Field(default=False)
    # Tags auto-tagging never adds, as a JSON list (#4269). NULL reads as none.
    undesired_tags: Optional[str] = Field(default=None)
    keep_models_in_memory: bool = Field(default=True)
    max_vram_gb: Optional[float] = Field(default=2.0)
    tagger_settings: Optional[str] = Field(default=None)
    check_for_updates: Optional[bool] = Field(default=None)
    # Opt-in telemetry consent. Every category is off by default, on every
    # install and every deployment type; nothing is transmitted until the user
    # ticks a box. ``telemetry_consent_prompted`` records that the question has
    # been put to the user, so it is asked exactly once and never re-raised.
    # Declining is a decision, not an unanswered prompt. Existing rows read NULL
    # for all five and fall back to these defaults, so an upgrade stays off.
    telemetry_send_install_id: bool = Field(default=False)
    telemetry_send_feature_usage: bool = Field(default=False)
    telemetry_send_error_reports: bool = Field(default=False)
    telemetry_send_hardware_profile: bool = Field(default=False)
    telemetry_consent_prompted: bool = Field(default=False)
    show_keyboard_hint: bool = Field(default=True)
    # Mouse preferences (#2138). NULL on an existing row reads as the default:
    # "double" opens a grid picture on double-click, "single" on one click;
    # "zoom" makes the plain wheel zoom the viewer, "browse" step pictures.
    grid_open_gesture: Optional[str] = Field(default="double")
    viewer_wheel_action: Optional[str] = Field(default="zoom")
    embed_watermark: bool = Field(default=True)
    # Whether an export (the Export panel, the Share panel) keeps the ComfyUI
    # workflow, prompt and A1111 parameters. Off (strip) by default (#2417);
    # NULL reads as off. Copy and drag-out always keep them.
    keep_workflow_on_export: bool = Field(default=False)
    # "What's changed" panel (#2145). last_seen_version is the app version whose
    # panel the owner has already been shown; NULL means never. whats_changed is
    # JSON: {"done": [step ids], "checklist": bool, "card": bool}; NULL means
    # nothing to show. The frontend writes it when it finds the upgrade.
    last_seen_version: Optional[str] = Field(default=None)
    whats_changed: Optional[str] = Field(default=None)
    # The default order a new stack is sorted in (#3318): a JSON list of the
    # signals in stacking.DEFAULT_STACK_COVER_ORDER. NULL reads as that default.
    stack_cover_order: Optional[str] = Field(default=None)
    # The Guide's welcome (#2825): the newest "New in 2.x" headline id the
    # owner was welcomed with; NULL means the welcome has never been shown.
    guide_welcome_seen: Optional[str] = Field(default=None)
    watermark_image: Optional[bytes] = Field(
        default=None,
        sa_column=Column(LargeBinary, nullable=True),
    )

    tokens: List["UserToken"] = Relationship(
        back_populates="user",
        sa_relationship_kwargs={
            "cascade": "all, delete-orphan",
            "passive_deletes": True,
        },
    )
