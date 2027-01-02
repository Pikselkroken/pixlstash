"""Hub database schema and its sequential versioning.

The hub is the app-level database that owns identity (the user, password hash,
API/share tokens), per-user preferences, machine/deployment settings, and the
registry of known libraries. It lives outside any library, so a library folder
can be copied or moved without carrying credentials with it.

**Why this is not Alembic.** The vault has an Alembic lineage of its own, and a
second lineage in the same process is a standing source of "which head am I
on?" confusion - the two databases have unrelated lifetimes and are opened by
unrelated code paths (the server opens both; the CLI opens only this one). The
hub's schema is small and append-only, so a single ``schema_version`` row plus
an ordered list of migration steps is the whole mechanism. Each step is applied
exactly once, in order, inside one transaction per step.

**Why this is not SQLModel.** ``SQLModel.metadata`` is process-global, and the
vault's baseline migration calls ``metadata.create_all()``: declaring hub tables
as SQLModel tables would create them inside every vault. The hub therefore uses
stdlib :mod:`sqlite3` and explicit DDL. It also keeps the CLI light - importing
:mod:`pixlstash.database` pulls in numpy and the image stack, which a
``libraries list`` invocation has no use for.

See ``docs/backend_architecture.md`` §17 and the multi-library plan §4.
"""

from __future__ import annotations

import secrets
import sqlite3
from typing import Callable

from pixlstash.pixl_logging import get_logger
from pixlstash.upgrade_notice import UpgradeNotice
from pixlstash.utils.adapter_header import (
    FILE_CHECKPOINT,
    FILE_CONTROLNET,
    FILE_TEXT_ENCODER,
    FILE_UNKNOWN,
    FILE_UPSCALER,
    FILE_VAE,
    VIT_DECODER_VAE_LAYOUT,
    has_controlnet_markers,
    has_text_encoder_markers,
    has_vae_markers,
    read_safetensors_header,
    role_from_folder,
)
from pixlstash.utils.known_base_models import (
    SOURCE_CIVITAI,
    SOURCE_DECLARED,
    SOURCE_DECLARED_FUZZY,
    SOURCE_FILENAME,
    SOURCE_FILENAME_FUZZY,
    fold,
    identify,
    names_other_version,
)

logger = get_logger(__name__)


# The schema version this build expects. A hub file carrying a *higher* version
# was written by a newer PixlStash: refuse it rather than migrate it downward
# (see :func:`apply_migrations`).
CURRENT_SCHEMA_VERSION = 2

# How many one-shot DATA backfills have been applied, kept in SQLite's own
# ``PRAGMA user_version`` slot.
#
# This is deliberately a second counter and not a schema version. The two answer
# different questions and must not share one number:
#
# * ``schema_version`` is the SHAPE, and its steps are re-runnable by design -
#   ``_apply_v2`` is re-applied on every open so a developer hub picks up newly
#   added v2 tables. A step that rewrites a user-correctable *value* cannot live
#   there: re-running it would undo the correction, silently, on every restart.
# * this counter is applied strictly once per hub, which is what a backfill over
#   owner-editable data needs.
#
# It also cannot be a third schema version. A build shipped before this change
# has ``CURRENT_SCHEMA_VERSION = 2`` and would refuse a v3 hub outright with
# ``HubSchemaTooNewError``, locking that user out of a downgrade - the same
# reasoning the model-shelf tables were amended into v2 for. ``user_version`` is
# free (nothing in PixlStash has ever written it), costs no DDL, and an older
# build ignores it entirely.
CURRENT_DATA_VERSION = 28

# `model_file.state` for a copy the last scan actually looked at, spelled out
# rather than imported from `services.model_folder_scanner`. That module imports
# `hub.db`, which imports this one, so the import would be a cycle. Kept beside
# the version counters so the duplication is visible rather than buried at its
# one use in `_backfill_component_roles`.
_BACKFILL_LIVE_STATE = "present"


# Identity plus the per-user preference and machine/deployment columns that move
# out of the vault's ``user`` table (multi-library plan §5).
#
# **The table name and column set match the vault's ``User`` SQLModel exactly.**
# That is load-bearing, not cosmetic: :class:`pixlstash.hub.engine.HubEngine`
# hands :class:`~pixlstash.auth.AuthService` SQLModel sessions bound to this
# file, so identity moves to the hub by re-pointing one constructor argument
# rather than by rewriting 23 call sites against a second data access style.
# A column the model declares but this table lacks would fail every
# ``SELECT user.*``.
#
# The five columns at the end were the §5 "library-scoped" candidates. Decided
# individually 2026-08-02, after establishing what each one actually is:
#
# * ``similarity_character`` MOVED to the vault's ``library_settings``. It is a
#   row id in one vault's character table, so a per-user copy silently names a
#   different person after a switch. The column stays here, unused and NULL,
#   only because the shared ``User`` model declares it.
# * ``hidden_tags``, ``apply_tag_filter``, ``smart_score_penalised_tags`` stay
#   here by decision: they name library vocabulary but are the owner's own
#   working preferences, and the same person wants the same defects penalised
#   and the same clutter hidden wherever they are. They are also personal
#   information, which is a second reason to keep them out of a folder designed
#   to be copied and shared (see ``settings_salt`` below).
# * ``stack_strictness`` remains a hub-scoped owner preference. The frontend
#   consumes it as the similarity threshold for stack ordering; it does not
#   identify a vault row and therefore remains meaningful across libraries.
_V1_USER = """
CREATE TABLE IF NOT EXISTS user (
    id                          INTEGER PRIMARY KEY,
    username                    TEXT,
    password_hash               TEXT,
    is_admin                    INTEGER NOT NULL DEFAULT 0,
    description                 TEXT,

    -- per-user view preferences
    theme_mode                  TEXT,
    date_format                 TEXT,
    sort                        TEXT,
    descending                  INTEGER,
    columns                     INTEGER,
    thumbnail_mode              TEXT,
    thumbnail_size_level        INTEGER,
    sidebar_thumbnail_size      INTEGER,
    sidebar_width               INTEGER,
    sidebar_docked              INTEGER,
    sidebar_pinned              INTEGER,
    compact_mode                INTEGER,
    show_stars                  INTEGER,
    show_face_bboxes            INTEGER,
    show_hand_bboxes            INTEGER,
    show_format                 INTEGER,
    show_resolution             INTEGER,
    show_problem_icon           INTEGER,
    show_set_tabs               INTEGER,
    show_stacks                 INTEGER,
    show_keyboard_hint          INTEGER,
    grid_open_gesture           TEXT,
    viewer_wheel_action         TEXT,
    hide_purge_snapshot_warning INTEGER,

    -- machine / deployment settings (owner-level, not library-level)
    comfyui_url                 TEXT,
    comfyui_connections         TEXT,
    ai_toolkit_repo_path        TEXT,
    ai_toolkit_python           TEXT,
    ai_toolkit_commit           TEXT,
    training_presets_auto_check INTEGER,
    public_url                  TEXT,
    keep_models_in_memory       INTEGER,
    max_vram_gb                 REAL,
    tagger_settings             TEXT,
    check_for_updates           INTEGER,
    telemetry_send_install_id  INTEGER,
    telemetry_send_feature_usage INTEGER,
    telemetry_send_error_reports INTEGER,
    telemetry_send_hardware_profile INTEGER,
    telemetry_consent_prompted INTEGER,
    embed_watermark             INTEGER,
    watermark_image             BLOB,
    keep_workflow_on_export     INTEGER,
    last_seen_version           TEXT,
    whats_changed               TEXT,
    stack_cover_order           TEXT,
    guide_welcome_seen          TEXT,
    undesired_tags              TEXT,

    -- Library-scoped by §5; present only so the shared ``User`` model maps.
    -- Never read from the hub; the vault's library_settings row owns them.
    similarity_character        INTEGER,
    stack_strictness            REAL,
    smart_score_penalised_tags  TEXT,
    hidden_tags                 TEXT,
    apply_tag_filter            INTEGER
)
"""

_V1_USER_USERNAME_INDEX = (
    "CREATE INDEX IF NOT EXISTS ix_user_username ON user(username)"
)

# Mirrors the vault's ``UserToken`` plus ``library_uuid``.
#
# **Every token belongs to exactly one library** (decided 2026-08-01). An
# unpinned token would change what it grants the moment the owner switched
# library: a share link would start serving somebody else's pictures, and an
# automation holding an ALL token (the ComfyUI node, MCP, a script) would
# silently start writing into a different library. NOT NULL, so there is no
# "unpinned" state to interpret; routes that legitimately need no library are
# marked library-independent at the gate instead.
#
# The one exception is asked for, never inferred (#1787): ``all_libraries``,
# added by ``_apply_v2``, which a local owner sets on a token that names no
# resource so an agent's token survives a switch. The stamp stays NOT NULL
# beside it, so a missing stamp is still an error rather than a wider token.
#
# Referenced by uuid, not by ``library.id``, and deliberately without
# ON DELETE CASCADE: detaching a library must not destroy its share links (see
# the note on _V1_LIBRARY). A token whose library is detached is inert, because
# nothing unregistered can be the active library, and it works again if that
# library is re-attached.
#
# Named ``usertoken``, not ``user_token``: SQLModel derives the table name from
# the class, so this is what ``UserToken`` maps to (see the note on _V1_USER).
_V1_USER_TOKEN = """
CREATE TABLE IF NOT EXISTS usertoken (
    id                  INTEGER PRIMARY KEY,
    public_id           TEXT UNIQUE,
    user_id             INTEGER NOT NULL REFERENCES user(id) ON DELETE CASCADE,
    library_uuid        TEXT NOT NULL REFERENCES library(uuid),
    token_hash          TEXT NOT NULL,
    token_prefix        TEXT,
    description         TEXT,
    scope               TEXT NOT NULL DEFAULT 'ALL',
    resource_type       TEXT,
    resource_id         INTEGER,
    created_at          TEXT NOT NULL,
    last_used_at        TEXT,
    expires_at          TEXT,
    include_attachments INTEGER NOT NULL DEFAULT 0,
    watermark           INTEGER NOT NULL DEFAULT 1
)
"""

_V1_USER_TOKEN_INDEXES = (
    "CREATE INDEX IF NOT EXISTS ix_usertoken_user_id ON usertoken(user_id)",
    "CREATE INDEX IF NOT EXISTS ix_usertoken_library_uuid ON usertoken(library_uuid)",
    "CREATE INDEX IF NOT EXISTS ix_usertoken_token_hash ON usertoken(token_hash)",
    "CREATE INDEX IF NOT EXISTS ix_usertoken_token_prefix ON usertoken(token_prefix)",
)

# The library registry. ``path`` is the resolved (symlinks followed) absolute
# path of the library *folder*, not of its vault.db.
#
# ``uuid`` is the library's stable identity and the only value anything outside
# the hub may reference. The integer ``id`` must never be used for that: SQLite
# hands the lowest free ``INTEGER PRIMARY KEY`` to the next insert, so detaching
# a library and registering another gives the new one the old one's id, and any
# token, URL or open browser tab still holding it would then name a *different*
# library. That is the same hazard ``UserToken.public_id`` was introduced for
# (see ``pixlstash/db_models/user_token.py``), applied to a longer-lived object.
#
# Minted by the hub, never read from a vault: a library folder copied in from
# elsewhere must not be able to claim an identity that tokens on this machine
# are already stamped with.
#
# ``attached`` is what makes ``detach`` non-destructive. Detaching clears the
# flag instead of deleting the row, so the uuid and the tokens stamped with it
# survive and come back when the same folder is attached again.
# ``settings_salt`` keys the settings fingerprint the vault stores (see
# ``library_settings`` in the vault). The fingerprint answers "have the owner's
# score-affecting settings changed since this library was last opened?" without
# the library holding any of those settings. The salt is what makes that safe:
# penalised tags and hidden tags are personal information (they say what someone
# collects and what they hide), a tag vocabulary is small and guessable, so an
# unsalted hash of them sitting in a *portable* library folder would be
# recoverable by dictionary attack. Keyed by a per-library random value that
# never leaves the hub, the fingerprint is an opaque blob to anyone holding only
# the library.
#
# ``vault_uuid`` is the fingerprint observed inside the library itself (the
# vault's ``library_settings`` row). It is *not* an identity: it is never
# referenced by a token and never trusted for authorization, because a library
# folder can arrive from anyone. Its only job is to answer "is the folder now at
# this path the same library I registered here before?", which decides whether
# re-attaching revives the old row and its share links. NULL for a library that
# predates the fingerprint, which falls back to matching on path alone.
_V1_LIBRARY = """
CREATE TABLE IF NOT EXISTS library (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    uuid           TEXT NOT NULL UNIQUE,
    vault_uuid     TEXT,
    name        TEXT NOT NULL,
    path        TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    attached_at TEXT NOT NULL,
    detached_at TEXT,
    attached    INTEGER NOT NULL DEFAULT 1,
    is_active   INTEGER NOT NULL DEFAULT 0,
    notes       TEXT
)
"""

# Append-only ledger of every library uuid this hub has ever issued.
#
# **A library uuid is never reused** (decided 2026-08-01). Tokens are stamped
# with it, so a reissued uuid would silently hand a stale token access to a
# library it was never minted for - the recycled-identifier hazard the uuid
# exists to eliminate, reintroduced at a different layer. Uniqueness on
# ``library.uuid`` only constrains rows that currently exist; this ledger keeps
# the constraint after a row is gone, so no future verb (a ``forget``, a partial
# hub restore, a hand-edited registry) can re-issue one.
#
# The second guard is the foreign key: ``usertoken.library_uuid`` references
# ``library(uuid)`` with no ON DELETE action, so SQLite refuses to delete a
# library row while any token still points at it.
_V1_LIBRARY_UUID_LEDGER = """
CREATE TABLE IF NOT EXISTS library_uuid_issued (
    uuid       TEXT PRIMARY KEY,
    issued_at  TEXT NOT NULL,
    first_path TEXT
)
"""

# Three invariants enforced by the database rather than by application code, so
# a concurrent CLI and server cannot race their way past them:
#   * a path is registered at most once;
#   * a uuid is unique (declared inline above);
#   * at most one library is active (a partial index over the active rows only).
_V1_LIBRARY_INDEXES = (
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_library_path ON library(path)",
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_library_single_active "
    "ON library(is_active) WHERE is_active = 1",
)


# ---------------------------------------------------------------------------
# Model shelf (v1.10.0). These live in the HUB, not in a vault, because what
# they record is a fact about this machine rather than about a library: a folder
# of LoRAs is on this disk, and re-registering the same folder in every library
# would be absurd. The only vault-side table is ``adapter_attachment``, which
# says "this library's character uses that adapter" and is keyed by sha256
# because no foreign key can span the two databases.
#
# Two tables carry the shelf: ``model`` is what a file IS (identity, curation,
# provenance) and ``model_file`` is WHERE a copy of it sits. That split is what
# makes one file in two folders one row with two locations, and what makes
# removing a folder a tombstone rather than a deletion.
#
# Hand-written DDL against stdlib sqlite3, like everything else here. The hub is
# deliberately not SQLModel: a SQLModel table would be created inside every
# vault as well.
# ---------------------------------------------------------------------------

# AUTOINCREMENT, not a bare INTEGER PRIMARY KEY, for the same reason
# ``library.id`` uses it: SQLite hands a deleted row's id to the next insert, and
# a recycled folder id would silently re-point every ``model_file`` row at a
# different folder.
_V2_MODEL_FOLDER = """
CREATE TABLE IF NOT EXISTS model_folder (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    path                 TEXT NOT NULL UNIQUE,
    kind                 TEXT NOT NULL,
    owner                TEXT,
    movable              TEXT NOT NULL,
    host_path            TEXT,
    delete_after_import  INTEGER,
    last_checked         TEXT,
    created_at           TEXT,
    is_default           INTEGER NOT NULL DEFAULT 0,
    is_download_target   INTEGER NOT NULL DEFAULT 0
)
"""

# One content table for every ``.safetensors`` on the shelf, adapter or
# checkpoint (integration plan §3, "File location needs its own row", ruled
# 2026-08-08: *the same split applies to checkpoint*). Two content tables would
# mean two location tables, or a location table with a discriminator column, and
# every consumer branching on which one to read - for rows that differ in three
# columns.
#
# `base_model` is free text on purpose. It comes from whatever the trainer wrote
# and an enum would reject every model that ships after this release.
_V2_MODEL = """
CREATE TABLE IF NOT EXISTS model (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    -- What the file IS, from the header: 'adapter' | 'checkpoint' | 'unknown'
    -- (pixlstash.utils.adapter_header.FILE_*). Owner-correctable; 'unknown'
    -- is a first-class value here and is never promoted to checkpoint.
    file_kind             TEXT NOT NULL,
    -- Which adapter algorithm. Meaningful only when file_kind = 'adapter'.
    kind                  TEXT,
    -- Interop identity (Civitai, {sha256}/file, the ComfyUI node). NULL only
    -- while a checkpoint waits for MissingCheckpointHashFinder; the CHECK below
    -- keeps today's NOT NULL guarantee exactly where it was load-bearing.
    sha256                TEXT UNIQUE,
    display_name          TEXT,
    filename              TEXT,
    base_model            TEXT,
    trigger_words         TEXT,
    provenance            TEXT NOT NULL,
    training_run_id       INTEGER,
    lineage_id            INTEGER,
    training_step         INTEGER,
    safetensors_metadata  TEXT,
    param_count           INTEGER,
    file_size             INTEGER,
    hashed_at             TEXT,
    stack_id              INTEGER REFERENCES adapter_stack(id),
    stack_position        INTEGER,
    run_key               TEXT,
    -- The authored mark, content-addressed at <hub_dir>/icons/<sha256>.webp.
    -- A HASH, never a vault picture id: `model` is a hub table, no foreign key
    -- spans hub and vault, and SQLite recycles deleted ids - so an
    -- `icon_picture_id` would silently re-point at a different picture after a
    -- delete-plus-insert and break on every library switch. Picking a library
    -- picture therefore COPIES it into the icon store rather than referencing
    -- it. NULL means no icon, which the client draws as a generated mark rather
    -- than as a blank.
    icon_sha256           TEXT,
    created_at            TEXT,
    -- Three facts read off the safetensors header at scan
    -- (pixlstash.utils.adapter_header), none of them a group and none
    -- owner-editable. `family` is the architecture the tensors show for a
    -- support file (vae_16ch, clip_l, t5_xxl); a row's base_model, when it
    -- folds, is the family the shelf serves instead, computed on the way out
    -- so a corrected base model is never contradicted by a stale column.
    -- `quant` is the precision the file was stored at: the dtype holding
    -- most of the parameters (or 'mixed'), and for a file with no readable
    -- header the postfix in its own name. Stored in whichever source's own
    -- spelling; ModelResponse folds the two (`canonical_quant`) on the way
    -- out, so a row written before either source existed still reads right.
    -- `weights_id` hashes tensor names and shapes without dtypes: two clean
    -- casts of one model share it, a repack that adds scale tensors does not.
    -- NULL until a scan has read the header; the scanner re-reads it for rows
    -- registered before these columns existed.
    family                TEXT,
    quant                 TEXT,
    weights_id            TEXT,
    -- The known base model (pixlstash.utils.known_base_models) this row was
    -- identified as, and which evidence said so: 'user' | 'declared' |
    -- 'civitai' | 'filename' | 'declared_fuzzy' | 'filename_fuzzy'. 'civitai'
    -- is the owner's by-hash lookup, which also fills an empty base_model.
    -- Unlike `family` this
    -- IS stored, because the shelf sorts and filters on it in SQL, so the
    -- staleness is closed at the write sites instead: a curated base_model
    -- recomputes both columns in the same UPDATE (source 'user'), and the
    -- scanner only replaces a source it outranks. `base_model` stays the
    -- trainer's own string. NULL on both means nothing matched yet, which the
    -- scanner takes as a reason to look again.
    base_model_canonical  TEXT,
    base_model_source     TEXT,
    -- 1 once a person has decided what the file is: picked a kind, or said
    -- not to suggest one (#1962). A workflow loading the file as another
    -- kind is offered to the owner only while this is 0.
    file_kind_decided     INTEGER NOT NULL DEFAULT 0,
    -- When the file last arrived through the Downloads folder intake
    -- (services.downloads_intake). NULL for a file a scan found, however new:
    -- a first scan of an old folder registers everything at once, and that is
    -- not an arrival. The template picker's "new ready to make" reads it.
    arrived_at            TEXT,
    CHECK (file_kind <> 'adapter' OR sha256 IS NOT NULL),
    -- Same shape one column over: every producer already supplies an algorithm
    -- for an adapter ('unknown' is a first-class value, never NULL), so an
    -- adapter with no kind at all is a state the code cannot reach.
    CHECK (file_kind <> 'adapter' OR kind IS NOT NULL)
)
"""

# One model, many paths. That is what a duplicate after an interrupted move is,
# and what the same file copied into two registered folders is - for a 24 GB
# checkpoint exactly as much as for an adapter.
#
# This table is also the tombstone. Removing a folder drops its ``model_file``
# rows and KEEPS the ``model`` row with its name, triggers and attachments, so
# re-adding the folder re-links with the user's curation intact. That is what
# lets folder removal skip a confirmation prompt: nothing a user typed is
# destroyed by it.
_V2_MODEL_FILE = """
CREATE TABLE IF NOT EXISTS model_file (
    -- Integer, not sha256: this link does not cross a database. The precedent
    -- is model_folder_id on the next line, which is already an integer FK, and
    -- model.id is AUTOINCREMENT so a deleted id is never reissued. A sha256 key
    -- could not name a checkpoint at all until something had read 24 GB of it.
    model_id         INTEGER NOT NULL REFERENCES model(id),
    model_folder_id  INTEGER NOT NULL REFERENCES model_folder(id),
    relpath          TEXT NOT NULL,
    -- 'present' | 'missing' | 'unreachable' | 'not_downloaded' | 'removed'. The
    -- first three are the scanner's (see model_folder_scanner); 'not_downloaded'
    -- belongs to the roots PixlStash declares rather than scans, where an absent
    -- file is one we have not fetched yet and never one that wandered off; and
    -- 'removed' is a copy the owner deleted to keep one of several (#1439,
    -- POST /model-files/merge): there the ROW is the point of the delete rather
    -- than a leftover - it is what keeps a recipe's filename resolving to the
    -- model after the file is gone - so every sweep that writes this column
    -- skips it, or the next walk of the folder would re-label it 'missing' and
    -- throw the distinction away. This column has never carried a CHECK, so the
    -- value needed no migration; the list above is the whole vocabulary.
    state            TEXT NOT NULL,
    seen_at          TEXT,
    -- st_mtime_ns of this copy at the last scan. Paired with model.file_size it
    -- is what lets a sweep skip re-hashing 1,800 unchanged adapters, without
    -- the size-only blind spot where a same-size in-place edit leaves
    -- model.sha256 naming bytes that are no longer there. Per-location, not
    -- per-model: two copies of one file have two mtimes.
    file_mtime       INTEGER,
    PRIMARY KEY (model_folder_id, relpath)
)
"""

# One model, many capabilities - the same idiom as ``model_file`` one table up,
# and for the same reason. A model that serves several features genuinely cannot
# be filed under one heading: Florence-2 both captions and detects, and the CLIP
# the embedder loads is both the search encoder and the aesthetic scorer's
# backbone. The shelf lists such a model under *each* feature it serves, which
# needs somewhere to hold the set.
#
# ``model.kind`` is not that place and is left alone: it is the adapter
# algorithm, it carries a CHECK that says so, and it holds the *primary* label
# for a declared engine so the Kind column and every existing reader keep
# working. This table is additive - a row with no capabilities declared simply
# has none, which is what every scanned adapter and checkpoint is.
#
# No index on ``capability``: the shelf facets and filters client-side over the
# rows it already fetched, so nothing queries "which models can X" in SQL.
_V2_MODEL_CAPABILITY = """
CREATE TABLE IF NOT EXISTS model_capability (
    model_id    INTEGER NOT NULL REFERENCES model(id),
    capability  TEXT NOT NULL,
    PRIMARY KEY (model_id, capability)
)
"""

# One subject, many runs, many steps per run. Mirrors PictureStack exactly
# (id, name, created_at, updated_at) so the shelf can reuse the picture-stack
# presentation rather than invent a second stacking idiom.
_V2_ADAPTER_STACK = """
CREATE TABLE IF NOT EXISTS adapter_stack (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT,
    created_at  TEXT,
    updated_at  TEXT
)
"""

# A hand-made workflow set (#1520): shelf models the owner says work together.
# A menu, not a recipe - no order and no strengths, which is what separates it
# from `adapter_stack` above and from the recipe evidence in the workflow tables.
# In the hub for the shelf's own reason: which files go together is a fact about
# this machine's models, not about a library. AUTOINCREMENT so a deleted set's id
# is never reissued to a client still holding it for an undo. `cloned` marks a
# set the owner copied from a set from pictures on purpose, which is why it is
# kept while it still holds exactly that set's models. `replaces` is the key of
# the set from pictures it was made from by Edit set (`model:<id>` or
# `missing:<file>`), so the grid draws it in that card's place; NULL for a set
# made any other way. Said here rather than in the DDL: SQLite's DROP COLUMN
# cannot cut a comment that runs up to the last column.
_V2_MODEL_WORKFLOW_SET = """
CREATE TABLE IF NOT EXISTS model_workflow_set (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    cloned      INTEGER NOT NULL DEFAULT 0,
    -- The ComfyUI template (services.workflow_templates) the set was made
    -- from, by name; NULL for a set made any other way. Covers that template
    -- in the picker whatever members the set holds since.
    template    TEXT,
    replaces    TEXT
)
"""

# Members are keyed by sha256, NOT by `model.id`, and carry no foreign key to
# `model`: forgetting or deleting a file drops its model row, and the set must
# keep the member (drawn as not on the shelf) so it reconnects when a file with
# the same bytes comes back. `label` is the name at add time, the only name such
# a member still has. A checkpoint still hashing has no sha256, so it cannot
# be a member until it has one.
_V2_MODEL_WORKFLOW_SET_MEMBER = """
CREATE TABLE IF NOT EXISTS model_workflow_set_member (
    set_id    INTEGER NOT NULL REFERENCES model_workflow_set(id),
    sha256    TEXT NOT NULL,
    slot      TEXT NOT NULL
              CHECK (slot IN ('checkpoint', 'text_encoder', 'vae', 'lora', 'other')),
    label     TEXT,
    added_at  TEXT NOT NULL,
    PRIMARY KEY (set_id, sha256)
)
"""

# A model the owner REMOVED from a hand-made set. Kept since #1523 ("Keep
# separate" from the merge offer); since #1972 a set holds every model the
# pictures on its checkpoint ran with, and a row here keeps that model out of
# it for good. Keyed by sha256 like a member, so a removal outlives the file's
# shelf row. Clearing a row is Restore. CASCADE so a build that predates this
# table can still delete a set that has some.
_V2_MODEL_WORKFLOW_SET_DECLINE = """
CREATE TABLE IF NOT EXISTS model_workflow_set_decline (
    set_id       INTEGER NOT NULL
                 REFERENCES model_workflow_set(id) ON DELETE CASCADE,
    sha256       TEXT NOT NULL,
    declined_at  TEXT NOT NULL,
    PRIMARY KEY (set_id, sha256)
)
"""

# A model the pictures brought into a hand-made set that the owner has seen in
# its tray (#1972): one the base holds and no row here names is drawn as new.
# Keyed by sha256 like a member; CASCADE as above.
_V2_MODEL_WORKFLOW_SET_SEEN = """
CREATE TABLE IF NOT EXISTS model_workflow_set_seen (
    set_id   INTEGER NOT NULL
             REFERENCES model_workflow_set(id) ON DELETE CASCADE,
    sha256   TEXT NOT NULL,
    seen_at  TEXT NOT NULL,
    PRIMARY KEY (set_id, sha256)
)
"""

# The owner's verdict on a workflow set (docs/ideas/workflow-set-verdicts.md):
# "does this set produce sensible output", yes or no. Keyed by the EXACT
# combination, the sorted member `model.id`s comma-joined
# (`services.workflow_set_verdicts.combo_key`), so a set whose members change
# has no verdict and the old row is simply never read for it. No foreign key
# to `model`: `model.id` is AUTOINCREMENT, so an id in a key never names a
# different file, and a verdict is never cleared behind the owner's back.
_V2_MODEL_SET_VERDICT = """
CREATE TABLE IF NOT EXISTS model_set_verdict (
    combo_key    TEXT PRIMARY KEY,
    verdict      TEXT NOT NULL CHECK (verdict IN ('yes', 'no')),
    answered_at  TEXT NOT NULL
)
"""

# The owner's answer to "is this member a problem in this set". Same key and
# same reasoning as the set's verdict above; `model_id` is one of the key's ids.
# Also what the model's own shelf card marks itself with.
_V2_MODEL_SET_MEMBER_VERDICT = """
CREATE TABLE IF NOT EXISTS model_set_member_verdict (
    combo_key    TEXT NOT NULL,
    model_id     INTEGER NOT NULL,
    verdict      TEXT NOT NULL CHECK (verdict IN ('problem', 'not_problem')),
    answered_at  TEXT NOT NULL,
    PRIMARY KEY (combo_key, model_id)
)
"""

# The owner hides a set IN A LIBRARY (issue #1869). Keyed by the set's own key
# as the shelf computes it - `model:<head id>` for a set from pictures (or
# `missing:<filename>` when its head is off the shelf), `hand:<id>` for a
# hand-made set - because a set from pictures is computed, not stored, and
# has no row to hang a column on. A row means hidden in that library; no row
# means shown, which is why there is no ``hidden`` column to flip. Per library
# for the same reason ``workflow_group_hidden`` is: what a library cares about
# is a property of the library, not the machine.
_V2_WORKFLOW_SET_HIDDEN = """
CREATE TABLE IF NOT EXISTS workflow_set_hidden (
    library_uuid TEXT NOT NULL,
    set_key      TEXT NOT NULL,
    PRIMARY KEY (library_uuid, set_key)
)
"""

# The owner hides a MODEL in a library (the same choice ``workflow_set_hidden``
# records for a set): a row means that library leaves the model off its shelf
# and out of every list that offers a model. No row means shown. No foreign
# key, as the set table has none: ``model.id`` is AUTOINCREMENT and never
# reissued, so a row that outlives its model names nothing, and the purge
# removes it anyway.
_V2_MODEL_HIDDEN = """
CREATE TABLE IF NOT EXISTS model_hidden (
    library_uuid TEXT NOT NULL,
    model_id     INTEGER NOT NULL,
    PRIMARY KEY (library_uuid, model_id)
)
"""

# The owner's favourites (#1578): a model, a workflow card or a workflow set
# they want first wherever they choose from a list. Per HUB, not per library,
# because all three are hub-level facts and a favourite follows the machine. A
# row means favourite; no row means not. Keyed by stable identity rather than a
# row id, with no foreign key: `model` by sha256 so a forget and re-add keeps
# it, `workflow` by card key, `set` by the grid's set key (`hand:<id>`,
# `model:<head id>`). A key that names nothing today is kept, not purged, so a
# favourite comes back when its model does.
_V2_FAVOURITE = """
CREATE TABLE IF NOT EXISTS favourite (
    kind        TEXT NOT NULL CHECK (kind IN ('model', 'workflow', 'set')),
    key         TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    PRIMARY KEY (kind, key)
)
"""

# Which workflows each operation's menu lists (Character sheet, Inpaint, ...):
# see ``routes/workflow_operations.py``. Per hub, because workflow ids are. No
# row means the default: PixlStash's own workflows that fit, nothing else.
# ``listed`` and ``off`` are JSON arrays of workflow ids; ``listed`` is in the
# owner's menu order.
_V2_WORKFLOW_OPERATION_CHOICE = """
CREATE TABLE IF NOT EXISTS workflow_operation_choice (
    operation    TEXT PRIMARY KEY,
    listed       TEXT NOT NULL,
    off          TEXT NOT NULL,
    default_id   TEXT,
    changed_at   TEXT NOT NULL
)
"""

_V2_MODEL_SHELF_INDEXES = (
    # The scanner's hot path: "which files does this model have, and where".
    "CREATE INDEX IF NOT EXISTS ix_model_file_model ON model_file(model_id)",
    # Folder removal and rescan both work folder-at-a-time.
    "CREATE INDEX IF NOT EXISTS ix_model_file_folder ON model_file(model_folder_id)",
    # Expanding one stack in the shelf, in cover-first order.
    "CREATE INDEX IF NOT EXISTS ix_model_stack_member "
    "ON model(stack_id, stack_position)",
    # The hash finder's whole query, as a partial index. Mirrors 0095 in the
    # vault: the queue is a handful of rows in a table of thousands, so a full
    # index on sha256 would be almost entirely rows the finder never wants.
    "CREATE INDEX IF NOT EXISTS ix_model_hash_queue ON model(id) WHERE sha256 IS NULL",
    # "Which sets hold this file" - the clone dialog's grouped proposals.
    "CREATE INDEX IF NOT EXISTS ix_model_workflow_set_member_sha "
    "ON model_workflow_set_member(sha256)",
)

_V2_MODEL_SHELF_TABLES = (
    # adapter_stack first: `model.stack_id` references it.
    _V2_ADAPTER_STACK,
    _V2_MODEL_FOLDER,
    _V2_MODEL,
    _V2_MODEL_FILE,
    # After `model`: it references `model(id)`.
    _V2_MODEL_CAPABILITY,
    _V2_MODEL_WORKFLOW_SET,
    # After the set: it references `model_workflow_set(id)`.
    _V2_MODEL_WORKFLOW_SET_MEMBER,
    _V2_MODEL_WORKFLOW_SET_DECLINE,
    _V2_MODEL_WORKFLOW_SET_SEEN,
    _V2_WORKFLOW_SET_HIDDEN,
    _V2_MODEL_HIDDEN,
    _V2_FAVOURITE,
    _V2_MODEL_SET_VERDICT,
    _V2_MODEL_SET_MEMBER_VERDICT,
    *_V2_MODEL_SHELF_INDEXES,
)

# The pre-reshape shelf shape. ``CREATE TABLE IF NOT EXISTS`` silently skips a
# *reshape*, so a developer hub opened on an earlier develop would keep the old
# three tables and gain the new two, with the scanner writing to neither.
_V2_SUPERSEDED_SHELF_TABLES = ("adapter_file", "adapter", "checkpoint")

# One ai-toolkit LoRA training run: the record `model.training_run_id` points at.
#
# It lives in the hub, not the vault, because the shelf it feeds is hub-wide and
# a trained model is a hub row. Ids and set/character references are vault ids,
# so every row names the library that owns them (`library_uuid`, the immutable
# `library.uuid`, never the recycled integer id). No foreign key: `library` rows
# are never purged while a run may still point at them, and `model.id` /
# `training_run.id` are AUTOINCREMENT, so a stale reference names nothing rather
# than a different run.
#
# `status` is queued | running | stopping | stopped | completed | error. The
# progress columns are rewritten while the trainer runs; the terminal ones are
# written once. Timestamps are the ISO strings every other hub table stores.
#
# `preset` is the recipe as `id@version`, `resolved_profile` the resolver's JSON
# (choices, memory profile, every value and its source) and `advanced_pins` the
# owner's Advanced values as JSON; all three are written at enqueue, and the
# first two again when a probed run is re-resolved at launch (§25.20).
#
# The live view's three (#2118): `phase_log` is the JSON list of
# `{phase, at}` the worker appends whenever the run enters a phase,
# `cover_step` the step the owner chose as the stack cover (NULL: the final),
# and `finished_unwatched` is 1 when the run ended while PixlStash was closed.
#
# `dataset_snapshot_id` names the frozen record of what the run trained on
# (#2123), written once the dataset is built.
#
# `comfyui_quit` (#2558) is NULL, `allowed` once the owner said ComfyUI may be
# quit to make room for the run, and `quit` once it was.
_V2_TRAINING_RUN = """
CREATE TABLE IF NOT EXISTS training_run (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    uuid                   TEXT NOT NULL UNIQUE,
    library_uuid           TEXT NOT NULL,
    name                   TEXT NOT NULL,
    status                 TEXT NOT NULL DEFAULT 'queued',
    set_id                 INTEGER,
    character_id          INTEGER,
    base_model             TEXT,
    trigger_word           TEXT,
    preset                 TEXT,
    resolved_profile       TEXT,
    advanced_pins          TEXT,
    rendered_config        TEXT,
    dataset_snapshot_path  TEXT,
    dataset_picture_ids    TEXT,
    ai_toolkit_commit      TEXT,
    training_folder        TEXT,
    pid                    INTEGER,
    step                   INTEGER NOT NULL DEFAULT 0,
    total_steps            INTEGER,
    loss_curve             TEXT,
    sample_image_paths     TEXT,
    log_tail               TEXT,
    report                 TEXT,
    error                  TEXT,
    created_at             TEXT NOT NULL,
    started_at             TEXT,
    completed_at           TEXT,
    phase_log              TEXT,
    cover_step             INTEGER,
    finished_unwatched     INTEGER NOT NULL DEFAULT 0,
    dataset_snapshot_id    INTEGER,
    comfyui_quit           TEXT,
    continued_from_step    INTEGER,
    continued_at           TEXT,
    set_aside_take         TEXT,
    trainer                TEXT
)
"""

# The worker's claim and the startup reconcile both read a library's runs by
# status, so one index covers both.
_V2_TRAINING_RUN_INDEXES = (
    "CREATE INDEX IF NOT EXISTS ix_training_run_library_status "
    "ON training_run(library_uuid, status)",
)

# What this machine measured a training setup to need (#2120), one row per
# setup. `fingerprint` hashes everything that moves the peak or the speed
# (`training/measurements.py`); `phase_peaks` is JSON `{phase: {vram_mb,
# ram_mb}}`, the trainer's own highest figures per phase; the three timings are
# a warm update, loading plus caching once, and one preview image. `source` is
# `probe` or `run`, whichever wrote last. Machine-wide like the shelf, so no
# `library_uuid`.
_V2_TRAINING_PROFILE_MEASUREMENT = """
CREATE TABLE IF NOT EXISTS training_profile_measurement (
    fingerprint          TEXT PRIMARY KEY,
    preset               TEXT NOT NULL,
    profile              TEXT NOT NULL,
    device_name          TEXT,
    phase_peaks          TEXT NOT NULL,
    seconds_per_update   REAL,
    setup_seconds        REAL,
    seconds_per_preview  REAL,
    source               TEXT NOT NULL,
    measured_at          TEXT NOT NULL
)
"""

# What a run trained on, frozen at Train (#2123), so a LoRA's lineage is a
# record and not a claim. One item per picture the trainer was given: its file
# name in the dataset, the sha256 of those exact bytes and the caption file as
# written. Nothing here is re-read from the vault, so the record outlives later
# tag edits and deletes; `picture_id` is the vault id it came from and may name
# nothing by now. Library-scoped like `training_run`; items go with their
# snapshot (the hub runs with foreign keys on).
_V2_DATASET_SNAPSHOT = """
CREATE TABLE IF NOT EXISTS dataset_snapshot (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    library_uuid  TEXT NOT NULL,
    set_id        INTEGER,
    character_id  INTEGER,
    trigger_word  TEXT,
    caption_mode  TEXT,
    image_count   INTEGER NOT NULL,
    created_at    TEXT NOT NULL
)
"""

_V2_DATASET_SNAPSHOT_ITEM = """
CREATE TABLE IF NOT EXISTS dataset_snapshot_item (
    snapshot_id  INTEGER NOT NULL
                 REFERENCES dataset_snapshot(id) ON DELETE CASCADE,
    position     INTEGER NOT NULL,
    picture_id   INTEGER,
    file_name    TEXT NOT NULL,
    sha256       TEXT NOT NULL,
    caption      TEXT,
    PRIMARY KEY (snapshot_id, position)
)
"""


# ---------------------------------------------------------------------------
# The workflow library (v1.11, workflow library plan §4)
# ---------------------------------------------------------------------------
#
# **These live in the hub and not in a vault, and that is the irreversible
# decision in the release.** 70.2% of the owner's structural recipes appear in
# more than one of his libraries, so a per-vault store would hold the same
# workflow three times and could never answer "have I built this before" -
# which is the question the feature exists to answer. The backfill that fills
# these tables is a one-time pass over every picture in every library: writing
# the rows into a vault and moving them later means re-running it, and
# re-running it after pictures have been deleted cannot recover the rows for
# those pictures at all.
#
# **Identity is the content, so nothing crosses the database boundary.** A
# vault's generation refers to a recipe by its structural hash. That is not a
# foreign key, needs no coordinated migration, and still resolves after a
# library has been detached and reattached somewhere else.
#
# Two tiers, one row each, from ``services/workflow_hash.py``:
#
# * ``workflow_topology`` - the graph alone, node classes and named-input
#   edges. The only tier computable from *either* ComfyUI serialisation, which
#   is what lets a dropped ``workflow.json`` be filed with ComfyUI stopped.
# * ``workflow_recipe`` - that graph bound to specific models. Parameters and
#   seeds are nulled before hashing, so a recipe is **prompt-free by
#   construction** (library plan §5) and needs no purge to stay that way.
#
# ``workflow_recipe_graph`` holds the graph itself, in exactly that nulled form.
#
# ``workflow_recipe_instance`` is the third tier, and the first that holds what a
# person wrote. The vault half of a picture's recipe, its seed and its inputs, is
# ``generation`` / ``generation_input`` (``db_models/generation.py``).

_V2_WORKFLOW_TOPOLOGY = """
CREATE TABLE IF NOT EXISTS workflow_topology (
    -- Content address, so this is the primary key. No surrogate id: an integer
    -- would have to be resolved across the hub/vault boundary, which is the
    -- exact thing §4 chose content addressing to avoid.
    topology_hash  TEXT PRIMARY KEY,
    -- Which rule produced the hash. A later rule is a new value here rather
    -- than a silent reinterpretation of rows written under the old one.
    hash_version   TEXT NOT NULL,
    node_count     INTEGER NOT NULL,
    first_seen_at  TEXT NOT NULL
)
"""

_V2_WORKFLOW_RECIPE = """
CREATE TABLE IF NOT EXISTS workflow_recipe (
    structural_hash  TEXT PRIMARY KEY,
    -- Within one database, so an ordinary foreign key. Every recipe has
    -- exactly one topology: the coarser key is computed from the same graph.
    topology_hash    TEXT NOT NULL REFERENCES workflow_topology(topology_hash),
    hash_version     TEXT NOT NULL,
    node_count       INTEGER NOT NULL,
    first_seen_at    TEXT NOT NULL
)
"""

# The graph itself, split off the recipe row because it is the only large
# column here and the library view never lists it.
#
# **Named for what it holds.** This is the RECIPE's graph, not the file that
# was imported: parameter and volatile widget values are already nulled and any
# field named like a credential is dropped. That is what makes library plan §5's
# deletion boundary real - "forget the pictures" purges instances and ghosts and
# leaves the recipe standing, with no purge having to rewrite a stored graph -
# and it is also why this row cannot be handed back to ComfyUI as a runnable
# workflow. The verbatim import store (implementation plan §B5) is a different
# thing that belongs beside the workflow file, and the name `workflow_document`
# is deliberately left free for it.
#
# One row per recipe. The same workflow rebuilt from scratch has different node
# ids and so different document TEXT at the same identity, so a key on the
# document's own digest would let those accumulate; `document_sha256` is kept as
# a plain column because it is what a content-addressed export filename is made
# of (library plan §9.2).
_V2_WORKFLOW_RECIPE_GRAPH = """
CREATE TABLE IF NOT EXISTS workflow_recipe_graph (
    structural_hash  TEXT PRIMARY KEY REFERENCES workflow_recipe(structural_hash),
    document_sha256  TEXT NOT NULL,
    document         TEXT NOT NULL,
    created_at       TEXT NOT NULL
)
"""

# The readable half of a recipe's assets, split out of the document so it can
# be DESTROYED without touching the document.
#
# ``workflow_recipe_graph.document`` names every asset by an opaque
# ``asset_reference`` (``services/workflow_hash.py``), so this table is the only
# place a model filename is legible. That is what makes "forget this model's
# name" a row delete rather than a rewrite of every stored graph plus a
# ``document_sha256`` migration -- and a model filename is worth being able to
# destroy, because on a real shelf a character LoRA is named after its subject.
#
# A recipe can name the same widget twice with different files (two
# ``LoraLoader`` nodes, two ``lora_name`` values), so the key is the triple, not
# the pair. ``normalized_filename`` is exactly rule 5's form -- lowercase
# basename, extension kept -- which is also what the recipe hashed, so a lookup
# from a shelf entry needs no second normalisation.
#
# Deleting a row leaves the document intact and its reference unresolvable,
# which is the intended end state: the graph still says "a model went here",
# and no longer says which.
_V2_WORKFLOW_RECIPE_ASSET = """
CREATE TABLE IF NOT EXISTS workflow_recipe_asset (
    structural_hash     TEXT NOT NULL REFERENCES workflow_recipe(structural_hash),
    widget_name         TEXT NOT NULL,
    normalized_filename TEXT NOT NULL,
    PRIMARY KEY (structural_hash, widget_name, normalized_filename)
)
"""

# A recipe with one set of parameters: the prompt, the steps, the strengths,
# everything but the seed (``services/workflow_hash.py``, the instance tier).
#
# **Keyed by library, for the ghost table's reason, and unlike the recipe.** A
# recipe is prompt-free and safe to share; an instance is the prompt. What may be
# kept of it is the retention setting's call, made per library against that
# library's own pictures, so a row lives while a picture (Scrapheap included) or
# a ghost IN THAT LIBRARY carries its hash, and the covered-ghost cascade
# destroys it when neither does. A hub-global row could not be judged by any one vault.
#
# ``document`` is the instance as a graph: the recipe's document with each
# parameter's value where the recipe has a null. Model and image filenames are
# references, nested ones included, so no readable model name is kept here. ``structural_hash`` is a
# plain column, not a foreign key, so deleting a workflow is never blocked by
# the instances that ran it.
_V2_WORKFLOW_RECIPE_INSTANCE = """
CREATE TABLE IF NOT EXISTS workflow_recipe_instance (
    library_uuid     TEXT NOT NULL,
    instance_hash    TEXT NOT NULL,
    structural_hash  TEXT NOT NULL,
    hash_version     TEXT NOT NULL,
    document         TEXT NOT NULL,
    first_seen_at    TEXT NOT NULL,
    PRIMARY KEY (library_uuid, instance_hash)
)
"""

# A **picture ghost**: the thumbnail and the prompt of a picture that has been
# permanently destroyed, kept because something else finds it useful (library
# plan §5, implementation plan §B4).
#
# **A ghost is the thumbnail AND the prompt, never one without the other.** The
# two are equally sensitive, they are created together, retained together and
# destroyed together, and this table is shaped so no later optimisation can keep
# "just the prompt" on the grounds that it is only text.
#
# It lives in the hub because that is where a workflow outlives its pictures,
# and within a library it is keyed on ``pixel_sha``, the one identifier of a
# destroyed picture that survives the row: the vault id is reused by SQLite the
# moment the next import lands, and the path is not stable across libraries.
#
# **But the key is the PAIR, and that is not a detail.** Unlike every other
# table here a ghost is not content-addressed identity, it is retained content,
# and whether it may be retained is a fact about ONE library: the cover that
# justifies it is a picture in that library's vault, and only one vault is live
# at a time so no purge can see any other's. A hub-global key would let library
# A's purge cascade away a ghost library B still has cover for — silent loss in
# the other direction from the one this feature is careful about. So every ghost
# names its library and every query below is scoped to one.
#
# ``instance_hash`` is the column the **covered-ghost cascade** turns on. At the
# default retention setting a ghost is kept only while a SURVIVING picture
# carries the same value, so destroying the last such picture un-covers its
# dependants and the purge must destroy them in the same pass
# (``services/workflow_ghost_service.py``). Indexed with the library for exactly
# that lookup.
#
# ``structural_hash`` is a plain column and NOT a foreign key to
# ``workflow_recipe``: a ghost can outlive a recipe that was never filed (the
# hub was unwritable when its picture was ingested, or the graph was refused by
# the hash layer), and a reference that could abort the write would trade a
# privacy record for referential tidiness.
_V2_WORKFLOW_PICTURE_GHOST = """
CREATE TABLE IF NOT EXISTS workflow_picture_ghost (
    library_uuid     TEXT NOT NULL,
    pixel_sha        TEXT NOT NULL,
    instance_hash    TEXT NOT NULL,
    structural_hash  TEXT,
    -- Nullable ON PURPOSE, and it is the one asymmetry here worth explaining.
    -- The rule §5 states is that a ghost never keeps the PROMPT ALONE, because
    -- the prompt is the sensitive half and "it is only text" is the argument a
    -- later optimisation would use to keep it. It is not a rule that a prompt
    -- must exist: an upscale or img2img graph has no CLIPTextEncode at all, and
    -- it still hashes, still has a recipe and a seed, and is still worth being
    -- able to make again. NULL here means the picture never had a prompt, never
    -- that one was dropped -- nothing between the vault column and this row can
    -- lose it.
    positive_prompt  TEXT,
    -- TEXT, as `generation.seed` is: ComfyUI draws seeds up to 2**64 - 1 and
    -- SQLite's INTEGER stops at 2**63 - 1.
    seed             TEXT,
    -- NOT NULL, because this is the half the rule is actually about. A row with
    -- no thumbnail would be a retained prompt on its own, which is the exact
    -- artefact §5 forbids, and it would also destroy the argument that makes
    -- `covered` a safe default -- that a covered ghost's only marginal exposure
    -- is a thumbnail of a near-duplicate. The writer refuses to build one; this
    -- is the same refusal at the storage layer, so a future caller cannot.
    --
    -- Tightened in place rather than by a rebuild, because `CREATE TABLE IF NOT
    -- EXISTS` cannot add a constraint to a table that already exists and this
    -- one exists nowhere: it was introduced on this same unmerged branch, so
    -- every install creates it with the constraint on its first open. A
    -- developer who ran an earlier commit of the branch keeps the nullable
    -- shape until the hub is recreated, and the writer's own refusal covers
    -- them. Once this is released the rule from CLAUDE.md applies and any
    -- further tightening is a rebuild, as `_rebuild_model_with_kind_check` is.
    thumbnail        BLOB NOT NULL,
    created_at       TEXT NOT NULL,
    PRIMARY KEY (library_uuid, pixel_sha)
)
"""

# How each picture input of a runnable workflow file is filled (implementation
# plan §F3): by the grid's selection, by a picker at run time, or by one picture
# fixed here. Stored BESIDE the workflow and keyed by node id, never written
# into the file (§1 rule 1).
#
# Keyed by library as well as by file, for the ghost table's reason: a Fixed
# picture is a picture in ONE vault, and a vault id means nothing in another.
# It is named by ``pixel_sha`` rather than by id because SQLite reuses a vault
# id the moment the next import lands. The modes travel with the library too,
# which costs a second library its own setup and never hands it a picture it
# does not hold.
#
# No row for a workflow means "never configured" and the defaults apply. Rows
# for nodes the file no longer has are ignored rather than pruned, so replacing
# a file with a version that still has the node keeps its setting.
#
# A Fixed row always has a picture. Any other row MAY keep the one it had, so
# stepping an input off Fixed (one arrow key) and back does not lose it.
_V2_WORKFLOW_PICTURE_INPUT_CHECK = "CHECK (mode <> 'fixed' OR pixel_sha IS NOT NULL)"
_V2_WORKFLOW_PICTURE_INPUT = """
CREATE TABLE IF NOT EXISTS workflow_picture_input (
    library_uuid   TEXT NOT NULL,
    workflow_name  TEXT NOT NULL,
    node_id        TEXT NOT NULL,
    mode           TEXT NOT NULL CHECK (mode IN ('selection', 'picker', 'fixed')),
    pixel_sha      TEXT,
    CHECK (mode <> 'fixed' OR pixel_sha IS NOT NULL),
    PRIMARY KEY (library_uuid, workflow_name, node_id)
)
"""

# Which of a workflow file's parameters the Run form asks for each run
# (#1306), in order; the rest are fixed at the workflow's value. One row per FILE, not per library: a pin is a
# choice about the workflow, and it names node ids and input names, never a
# picture. No row means "never pinned" and the defaults apply; a row holding
# ``[]`` is somebody who unpinned everything, which is not the same thing.
_V2_WORKFLOW_PARAMETER_PINS = """
CREATE TABLE IF NOT EXISTS workflow_parameter_pins (
    workflow_name  TEXT PRIMARY KEY,
    pins           TEXT NOT NULL
)
"""

# --------------------------------------------------------------------------
# v1.12 Workflows & Recipes, step B2: the tables that key a WORKFLOW CARD.
#
# **Glossary, because "recipe" means two things.** The tables above call the
# graph-bound-to-models tier ``workflow_recipe`` / ``structural_hash``; new code
# calls that a **variant**. A **saved recipe** is the look a person keeps. The
# tables above are append-only and keep their names, so the mapping from a
# variant to the card it belongs to is a new table rather than a column added to
# one of them.
#
# **Eight of these tables are created before anything writes them**, and that is
# deliberate rather than speculative: they are the owner's own decisions about a
# card (name, notes, pins, overrides, cover, stacks), the steps that write them
# are the rest of this release, and a hub table is append-only - adding them
# with their writers means a second guarded amendment of v2 per step for rows
# whose shape is already decided here.
#
# A card is ``workflow_key`` (``services/workflow_identity.py``): the topology,
# the non-LoRA models, and the LoRA slots marked *structural*. Everything the
# owner can say about a workflow - its name, its pins, its overrides, which
# stack it sits in - is keyed by that, so a new character LoRA does not hand
# them a fresh, empty card.
# --------------------------------------------------------------------------

# Which card each stored variant belongs to. The backfill's output, and the one
# table that has to be rewritten when a mark is flipped or a key rule changes -
# hence ``key_version``, which is what makes a stale row findable rather than
# silently wrong.
#
# **No timestamp column on any card table.** Deriving the same hub twice has to
# write byte-identical rows, or "the backfill runs twice with identical rows" is
# a claim no test can make; a wall-clock column would churn every row on every
# re-derivation and hide a real difference in the noise. Nothing reads "when was
# this derived" - and a step that wants it can add the column then.
_V2_WORKFLOW_VARIANT = """
CREATE TABLE IF NOT EXISTS workflow_variant (
    structural_hash  TEXT PRIMARY KEY REFERENCES workflow_recipe(structural_hash),
    topology_hash    TEXT NOT NULL,
    workflow_key     TEXT NOT NULL,
    key_version      TEXT NOT NULL
)
"""

# Everything derivable from a topology alone, cached so the grid does not
# re-reduce a document per card: the automatic stack key, the workflow type, and
# the slot list every mark and override addresses.
#
# Per TOPOLOGY and not per variant, because a slot label is a Weisfeiler-Leman
# label over the graph: it means the same thing for every variant of one
# topology and nothing at all outside it. ``core_version`` stamps the rule that
# produced ``core_hash`` so a changed rule re-groups visibly instead of mixing
# two rules' stacks.
#
# ``slots`` is JSON: ``[{"label", "class_type", "widget", "is_lora"}, ...]``.
# **No filename and no asset reference.** A model's readable name lives in
# ``workflow_recipe_asset`` and nowhere else, so forgetting it stays one delete.
#
# ``specials`` is the post-processing this topology carries
# (``workflow_identity.SPECIAL_GROUPS``), comma-joined. **NULL and the empty
# string are different answers**: NULL is "the pass has not reached this
# topology", the empty string is "it has, and the graph has none". A card's
# generated name says "+ FaceDetailer" only on the second, so a topology the
# backfill has not reached is not quietly described as plain.
#
# ``traits`` is the same shape of answer for what the core does
# (``workflow_identity.graph_traits``: two-pass, refine, ...), with the same
# NULL rule. A generated name only uses it to tell apart workflows that would
# otherwise read the same (#1722).
_V2_WORKFLOW_TOPOLOGY_CORE = """
CREATE TABLE IF NOT EXISTS workflow_topology_core (
    topology_hash  TEXT PRIMARY KEY REFERENCES workflow_topology(topology_hash),
    core_hash      TEXT NOT NULL,
    core_version   TEXT NOT NULL,
    workflow_type  TEXT,
    slots          TEXT NOT NULL,
    specials       TEXT,
    traits         TEXT
)
"""

# Whether a LoRA slot is part of the workflow (``structural``) or part of the
# look (``recipe``).
#
# **Frozen the first time the slot is seen and never recomputed.**
# ``workflow_identity.guess_mark`` reads a filename, so a later re-guess over a
# differently-named LoRA in the same slot would silently re-key every card that
# slot is in - cards the owner has by then named, pinned and stacked. The guess
# is where a mark starts, not what it is.
#
# **Two consequences worth stating rather than discovering.** A card key is then
# a function of what arrived first, so two machines that imported the same
# pictures in a different order can put one variant on different cards; and a
# mark outlives ``forget_asset_names``, which deletes the readable filename but
# cannot delete a decision that keys the card. ``structural`` therefore still
# says the forgotten file looked like a speed LoRA. That is a classification of
# a name, not the name, and destroying it would silently re-key the card - but
# it is a residue, and the owner-facing way to correct a wrong mark is a flip
# (a later step), never a delete here.
_V2_WORKFLOW_SLOT_MARK = """
CREATE TABLE IF NOT EXISTS workflow_slot_mark (
    topology_hash  TEXT NOT NULL,
    slot_label     TEXT NOT NULL,
    mark           TEXT NOT NULL CHECK (mark IN ('structural', 'recipe')),
    PRIMARY KEY (topology_hash, slot_label)
)
"""

# A workflow FILE - imported, or dropped in the watched folder - on the card its
# pictures already made. ``structural_hash`` is NULL for a UI-format file: it
# names its widget values by position, so it has a topology and no models, and
# it becomes a card with no assets rather than no card at all.
_V2_WORKFLOW_FILE = """
CREATE TABLE IF NOT EXISTS workflow_file (
    workflow_name    TEXT PRIMARY KEY,
    topology_hash    TEXT NOT NULL,
    structural_hash  TEXT,
    workflow_key     TEXT NOT NULL
)
"""

# What the owner says about a card. No row is the default: no name of their
# own, no notes, not hidden.
_V2_WORKFLOW_ATTR = """
CREATE TABLE IF NOT EXISTS workflow_attr (
    workflow_key  TEXT PRIMARY KEY,
    name          TEXT,
    notes         TEXT,
    hidden        INTEGER NOT NULL DEFAULT 0
)
"""

# A parameter the card starts from, and the pins its form shows first.
#
# **Addressed by (slot label, input name), never by node id.** A node id is
# whatever the file that was serialised last happened to call it; the same
# workflow rebuilt from scratch renumbers every one of them, and an override
# keyed that way would follow the numbering rather than the slot.
_V2_WORKFLOW_DEFAULT_OVERRIDE = """
CREATE TABLE IF NOT EXISTS workflow_default_override (
    workflow_key  TEXT NOT NULL,
    slot_label    TEXT NOT NULL,
    input_name    TEXT NOT NULL,
    value         TEXT NOT NULL,
    PRIMARY KEY (workflow_key, slot_label, input_name)
)
"""

# Key-based pins, the card's answer to the file-keyed ``workflow_parameter_pins``
# above. A row holding ``[]`` is somebody who unpinned everything, which is not
# the same as never having pinned.
_V2_WORKFLOW_KEY_PINS = """
CREATE TABLE IF NOT EXISTS workflow_key_pins (
    workflow_key  TEXT PRIMARY KEY,
    pins          TEXT NOT NULL
)
"""

# How each picture input of a card is filled, and which picture covers it.
#
# Keyed by ``(library_uuid, workflow_key)`` for the reason the ghost table is
# keyed by library: a picture is a picture in ONE vault, and it is named by
# ``pixel_sha`` because SQLite reuses a vault id the moment the next import
# lands. A second library gets its own setup and is never handed a picture it
# does not hold.
_V2_WORKFLOW_KEY_PICTURE_INPUT = """
CREATE TABLE IF NOT EXISTS workflow_key_picture_input (
    library_uuid  TEXT NOT NULL,
    workflow_key  TEXT NOT NULL,
    slot_label    TEXT NOT NULL,
    input_name    TEXT NOT NULL,
    mode          TEXT NOT NULL CHECK (mode IN ('selection', 'picker', 'fixed')),
    pixel_sha     TEXT,
    CHECK (mode <> 'fixed' OR pixel_sha IS NOT NULL),
    PRIMARY KEY (library_uuid, workflow_key, slot_label, input_name)
)
"""

_V2_WORKFLOW_COVER = """
CREATE TABLE IF NOT EXISTS workflow_cover (
    library_uuid  TEXT NOT NULL,
    workflow_key  TEXT NOT NULL,
    pixel_sha     TEXT NOT NULL,
    PRIMARY KEY (library_uuid, workflow_key)
)
"""

# Stacks of cards. An ``auto`` stack is the automatic grouping by ``core_hash``
# (cards that differ only in plumbing, post-processing or a checkpoint); a
# ``manual`` one is the owner's own and names no core hash. ``position`` 0 is
# the cover.
#
# ``workflow_unstacked`` is the owner taking a card out of its automatic stack.
# A row here is a decision, so it survives a ``CORE_VERSION`` bump regrouping
# everything around it - which is also why stack membership is keyed on the card
# and not on the core hash.
_V2_WORKFLOW_STACK = """
CREATE TABLE IF NOT EXISTS workflow_stack (
    stack_id   TEXT PRIMARY KEY,
    kind       TEXT NOT NULL CHECK (kind IN ('manual', 'auto')),
    core_hash  TEXT,
    CHECK (kind <> 'auto' OR core_hash IS NOT NULL)
)
"""

_V2_WORKFLOW_STACK_MEMBER = """
CREATE TABLE IF NOT EXISTS workflow_stack_member (
    stack_id      TEXT NOT NULL REFERENCES workflow_stack(stack_id),
    workflow_key  TEXT NOT NULL,
    position      INTEGER NOT NULL,
    PRIMARY KEY (stack_id, workflow_key)
)
"""

_V2_WORKFLOW_UNSTACKED = """
CREATE TABLE IF NOT EXISTS workflow_unstacked (
    workflow_key  TEXT PRIMARY KEY
)
"""

# Where a stored workflow came from, one row per ``(origin, remote_path)``:
# the watched inbox (keyed by content hash), a user-folder file data step 7
# adopted and a built-in (both keyed by file name). Every way in that must not
# store a content twice deduplicates here (``hub/workflow_origin.py``).
# ``workflow_name`` is the manual workflow the document is stored as;
# ``content_hash`` is ``workflow_inbox.content_hash`` of it.
#
# Built for the pull of ComfyUI's saved workflows (#1440), which is gone
# (#1854): rows whose origin is a ComfyUI address, and the columns
# ``remote_modified``, ``dismissed`` and ``gone_at``, are what it left. Nothing
# writes them any more, bar one: deleting a workflow marks its leftover rows
# ``dismissed``, for an older build sharing the hub that still pulls. A
# leftover row that is not dismissed still says its content is stored.
_V2_WORKFLOW_ORIGIN = """
CREATE TABLE IF NOT EXISTS workflow_origin (
    origin           TEXT NOT NULL,
    remote_path      TEXT NOT NULL,
    workflow_name    TEXT,
    remote_modified  INTEGER,
    first_pulled_at  TEXT NOT NULL,
    last_seen_at     TEXT NOT NULL,
    dismissed        INTEGER NOT NULL DEFAULT 0,
    content_hash     TEXT,
    PRIMARY KEY (origin, remote_path)
)
"""

# The stored workflow files a pull WROTE (#1440), as opposed to ones the owner
# put there. Per FILE and not per path, so what a pull wrote stays pull-written
# when ComfyUI renames, edits or stops listing the path it came from. Legacy:
# only data step 7 reads it, to tell a pulled file's origin, and nothing
# writes it.
_V2_WORKFLOW_PULLED_FILE = """
CREATE TABLE IF NOT EXISTS workflow_pulled_file (
    workflow_name  TEXT PRIMARY KEY
)
"""

# Which shelf models ran together in one ComfyUI run, read off ComfyUI's own
# ``GET /history`` (#1518) by the pull of its saved workflows while there was
# one (#1854 removed it, and nothing reads the history now: the rows are what
# was recorded until then). Companion proposals count it
# beside ``workflow_recipe_asset``, so a checkpoint used in ComfyUI but never in
# a picture PixlStash filed still has evidence - kept here because ComfyUI
# forgets its history on restart and the shelf must not need it running.
#
# **Model ids, never names.** A run's asset names are resolved to shelf rows at
# pull time and only an unambiguous match is kept, so this table adds no place a
# model filename lives and "forget this model's name" has nothing new to reach.
# ``model_id`` is a plain column, not a foreign key: ``model.id`` is
# AUTOINCREMENT and never reused, a row whose model is gone is simply skipped,
# and a foreign key would make this a third child in the model-table rebuild.
_V2_COMFYUI_HISTORY_MODEL = """
CREATE TABLE IF NOT EXISTS comfyui_history_model (
    prompt_id  TEXT NOT NULL,
    model_id   INTEGER NOT NULL,
    PRIMARY KEY (prompt_id, model_id)
)
"""

# A model the owner replaced in a workflow because the original is gone (an
# FP8 checkpoint swapped for its BF16 build, say). **Keyed by topology and slot,
# not by card**: a picture made with the replacement in that slot is filed on
# the card the original made (``workflow_cards.fixed_slots``), so the card
# keeps its pictures, its name and its settings. The names are kept as the
# graph spelled them - ``was_name`` is what a run rewrites, and what the
# Workflow tab shows as the original - and the normalized forms are what the
# card key and the asset rows are matched on. ``slot_kind`` is the shelf
# ``file_kind`` the slot takes (``workflow_identity.model_fix_kind``): a
# checkpoint, a VAE or a text encoder.
_V2_WORKFLOW_MODEL_FIX = """
CREATE TABLE IF NOT EXISTS workflow_model_fix (
    topology_hash  TEXT NOT NULL,
    slot_label     TEXT NOT NULL,
    was_norm       TEXT NOT NULL,
    now_norm       TEXT NOT NULL,
    was_name       TEXT NOT NULL,
    now_name       TEXT NOT NULL,
    slot_kind      TEXT NOT NULL DEFAULT 'checkpoint',
    PRIMARY KEY (topology_hash, slot_label, was_norm)
)
"""

# One LoRA FILE promoted into the card key at one slot: the pictures
# that loaded ``asset`` at ``slot_label`` become a workflow of their own, and
# every other file at that slot stays with the recipes. The per-file
# counterpart of ``workflow_slot_mark``, which splits out every file a slot
# ever held.
#
# ``asset`` is the stored document's reference (``asset:<digest>``), never the
# filename, for the reason ``workflow_slot_mark`` gives: forgetting a name
# deletes ``workflow_recipe_asset`` rows, and a row here that named the file
# would be a second copy of it. What survives a forget is that a card was
# split on some file, which keys the card and cannot be taken back silently.
_V2_WORKFLOW_LORA_PROMOTION = """
CREATE TABLE IF NOT EXISTS workflow_lora_promotion (
    topology_hash  TEXT NOT NULL,
    slot_label     TEXT NOT NULL,
    asset          TEXT NOT NULL,
    PRIMARY KEY (topology_hash, slot_label, asset)
)
"""

# A PixlStash loader a model fix swapped in for the workflow's own, because the
# original loader cannot load the replacement (#1605). Swapping the node changes
# the topology, so this is what files the swapped graph's pictures on the
# original card: ``workflow_identity.unswapped`` puts the original loader back
# before the card key is computed. Keyed by the swapped topology and the node's
# label in it; ``fields`` is JSON, asset references only (never a filename), so
# forgetting a model's name has nothing to reach here.
_V2_WORKFLOW_LOADER_SWAP = """
CREATE TABLE IF NOT EXISTS workflow_loader_swap (
    swapped_topology_hash  TEXT NOT NULL,
    node_label             TEXT NOT NULL,
    fields                 TEXT NOT NULL,
    topology_hash          TEXT NOT NULL,
    class_type             TEXT NOT NULL,
    swap_class             TEXT NOT NULL,
    PRIMARY KEY (swapped_topology_hash, node_label, fields, topology_hash, class_type)
)
"""

# --------------------------------------------------------------------------
# Workflows as the owner sees them (#1620, #1622): a WORKFLOW is a group of
# topologies, and its defaults are its default recipe. Created beside the card
# tables, which stay the source of truth until the cut-over (#1623) converts
# them; nothing here is read by a card route.
#
# A workflow id is ``auto:<digest of core and families>`` for an automatic
# group (``workflow_cards.auto_workflow_id``), or a uuid hex for one the owner
# split or merged. **Merge and split move topologies, never cards**: what told
# two cards of one topology apart is a checkpoint or a LoRA, and those are
# recipe values now.
#
# **Addresses, not node ids and not slot labels.** A slot label is refined over
# the whole topology, so it means nothing in a workflow spanning several. An
# ``address`` here is ``core:<label>/<input>`` (the label on the stripped core
# graph, ``workflow_identity.core_node_labels``, shared by every topology of
# the group), ``<slot label>/<input>`` on the base topology for a node inside a
# stage group, or ``lora:<sha256>`` for a LoRA of the default recipe.
# --------------------------------------------------------------------------

# One row per workflow somebody has decided about. ``auto`` rows exist only
# once something is stored against the group, so an automatic workflow nobody
# has touched is not a row. On an ``auto`` row ``core_hash`` is the core the id
# is built on (the id hashes core and families; a file-only card's id, and so
# its ``core_hash``, is its topology hash). Rows written before #1692, or by an
# older build sharing the hub, hold the id's digest instead. Nothing reads it.
_V2_WORKFLOW_GROUP = """
CREATE TABLE IF NOT EXISTS workflow_group (
    workflow_id  TEXT PRIMARY KEY,
    kind         TEXT NOT NULL CHECK (kind IN ('manual', 'auto')),
    core_hash    TEXT,
    CHECK (kind <> 'auto' OR core_hash IS NOT NULL)
)
"""

# A topology the owner placed by hand. One workflow per topology, hence the
# primary key: a topology in two workflows would be two answers to what a
# picture belongs to.
_V2_WORKFLOW_GROUP_MEMBER = """
CREATE TABLE IF NOT EXISTS workflow_group_member (
    topology_hash  TEXT PRIMARY KEY,
    workflow_id    TEXT NOT NULL REFERENCES workflow_group(workflow_id)
)
"""

# What the owner says about a workflow, as ``workflow_attr`` says it of a card.
_V2_WORKFLOW_GROUP_ATTR = """
CREATE TABLE IF NOT EXISTS workflow_group_attr (
    workflow_id  TEXT PRIMARY KEY,
    name         TEXT,
    notes        TEXT,
    hidden       INTEGER NOT NULL DEFAULT 0
)
"""

# The owner hides a workflow IN A LIBRARY. ``workflow_group_attr.hidden`` is
# the machine-wide answer, kept as the fallback for a hub written before this
# table; a row here is that workflow's answer in one library and it wins. Which
# workflows a library cares about is a property of the library, not the machine.
# No foreign key, as ``workflow_group_attr`` carries none: a workflow id on the
# grid need not have a ``workflow_group`` row.
_V2_WORKFLOW_GROUP_HIDDEN = """
CREATE TABLE IF NOT EXISTS workflow_group_hidden (
    workflow_id  TEXT NOT NULL,
    library_uuid TEXT NOT NULL,
    hidden       INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (workflow_id, library_uuid)
)
"""

# The owner's edits to the default recipe: parameters, models (``value`` the
# filename as the graph spells it) and LoRAs (``lora:<sha256>``, ``value`` the
# strength). No row is the computed default.
_V2_WORKFLOW_GROUP_DEFAULT = """
CREATE TABLE IF NOT EXISTS workflow_group_default (
    workflow_id  TEXT NOT NULL,
    address      TEXT NOT NULL,
    value        TEXT NOT NULL,
    PRIMARY KEY (workflow_id, address)
)
"""

# What the owner named a parameter they exposed (``resize_type.multiplier``
# shown as "Scale"), by its ``workflow_group_default`` address. A name goes
# with its parameter's row: ``replace_parameter_defaults`` drops it then.
_V2_WORKFLOW_GROUP_PARAMETER_NAME = """
CREATE TABLE IF NOT EXISTS workflow_group_parameter_name (
    workflow_id  TEXT NOT NULL,
    address      TEXT NOT NULL,
    name         TEXT NOT NULL,
    PRIMARY KEY (workflow_id, address)
)
"""

# Pins, as ``workflow_key_pins``: ``[]`` is somebody who unpinned everything.
_V2_WORKFLOW_GROUP_PINS = """
CREATE TABLE IF NOT EXISTS workflow_group_pins (
    workflow_id  TEXT PRIMARY KEY,
    pins         TEXT NOT NULL
)
"""

# How each picture input is filled, keyed by library for the reason
# ``workflow_key_picture_input`` is: a picture is a ``pixel_sha`` in ONE vault.
_V2_WORKFLOW_GROUP_PICTURE_INPUT = """
CREATE TABLE IF NOT EXISTS workflow_group_picture_input (
    library_uuid  TEXT NOT NULL,
    workflow_id   TEXT NOT NULL,
    address       TEXT NOT NULL,
    mode          TEXT NOT NULL CHECK (mode IN ('selection', 'picker', 'fixed')),
    pixel_sha     TEXT,
    CHECK (mode <> 'fixed' OR pixel_sha IS NOT NULL),
    PRIMARY KEY (library_uuid, workflow_id, address)
)
"""

# Which workflow each card became, written once by the cut-over (#1623) and
# read by the vault's saved-recipe conversion, which holds card keys.
_V2_WORKFLOW_KEY_SUCCESSOR = """
CREATE TABLE IF NOT EXISTS workflow_key_successor (
    workflow_key  TEXT PRIMARY KEY,
    workflow_id   TEXT NOT NULL
)
"""

# A MANUAL workflow: its own document, not a topology and not a file. What the
# owner imported, duplicated or extracted, verbatim (placeholders
# migrated, `pixlstash_bindings` kept), editor or API format. `api_document` is
# the API graph ComfyUI converted an editor document into
# (`POST /comfyui/workflows/convert`). Name, notes, defaults, pins and picture
# inputs are the `workflow_group_*` rows keyed by the same id.
_V2_WORKFLOW_DOCUMENT = """
CREATE TABLE IF NOT EXISTS workflow_document (
    workflow_id       TEXT PRIMARY KEY,
    document          TEXT NOT NULL,
    api_document      TEXT,
    origin            TEXT NOT NULL CHECK (origin IN ('import', 'inbox', 'pull',
                          'builtin', 'duplicate', 'fixed', 'clone', 'chain',
                          'recipe')),
    from_workflow_id  TEXT,
    from_name         TEXT,
    created_at        TEXT NOT NULL
)
"""

# A workflow id that is gone, and the workflow that took its place: data step
# 7 retires `auto:<topology hash>` of a file-only card (#1466) for the manual
# workflow it made of that file. Read by the vault's saved-recipe conversion,
# which re-files a recipe still naming the retired id.
_V2_WORKFLOW_ID_SUCCESSOR = """
CREATE TABLE IF NOT EXISTS workflow_id_successor (
    workflow_id   TEXT PRIMARY KEY,
    successor_id  TEXT NOT NULL
)
"""

# What core rule v2 (data step 8) made of each topology's automatic workflow:
# `auto:<v1 core>` -> `auto:<v2 core>`, and `label_map`, JSON
# `{v1 core label: v2 core label or null}` (null: v2 took the node off the
# core). Read by the vault's saved-recipe conversion, which rewrites a
# recipe's `core:` addresses through it.
#
# One row per (topology, new workflow): workflows of different base-model
# families never combine, so one topology's v1 workflow can become several.
_V2_WORKFLOW_CORE_SUCCESSOR = """
CREATE TABLE IF NOT EXISTS workflow_core_successor (
    topology_hash    TEXT NOT NULL,
    old_workflow_id  TEXT NOT NULL,
    new_workflow_id  TEXT NOT NULL,
    label_map        TEXT NOT NULL,
    PRIMARY KEY (topology_hash, new_workflow_id)
)
"""

# The base-model families a variant loads (`workflow_cards.variant_families`),
# sorted and comma-joined, frozen on first derivation as a slot mark is: part
# of its automatic workflow's id, so a later shelf scan must not move it. A
# family nothing identifies is spelled by its asset reference, never a name;
# the one exception is that unknown spelling, which ``reidentify_families``
# rewrites once the shelf identifies it (its workflow's state carried along).
_V2_WORKFLOW_VARIANT_FAMILY = """
CREATE TABLE IF NOT EXISTS workflow_variant_family (
    structural_hash  TEXT PRIMARY KEY,
    families         TEXT NOT NULL
)
"""

# The family signature (`workflow_cards.shelf_family_signature`: the shelf, and
# the known families of cores holding an unresolved variant) the last
# successful family pass (`reidentify_families`) ran against: one row at most.
# A start with the same signature has nothing new to identify, so it runs no pass.
_V2_WORKFLOW_FAMILY_PASS = """
CREATE TABLE IF NOT EXISTS workflow_family_pass (
    signature  TEXT NOT NULL
)
"""

# A card a family pass (`reidentify_families`) moved out of a workflow that
# lives on, its other variants still unknown (#1689), and the workflow it moved
# to. Read by the vault's saved-recipe conversion, which re-files a recipe
# naming the card and the old workflow onto `new_workflow_id`; the retired-id
# table cannot say it, the old id being live.
_V2_WORKFLOW_CARD_MOVE = """
CREATE TABLE IF NOT EXISTS workflow_card_move (
    workflow_key     TEXT NOT NULL,
    old_workflow_id  TEXT NOT NULL,
    new_workflow_id  TEXT NOT NULL,
    PRIMARY KEY (workflow_key, old_workflow_id)
)
"""

# Every version of a MANUAL workflow's document, 1 first. A graph saved over a
# workflow is a new version of it, not a new card.
# **``workflow_document.document`` and ``api_document`` are a copy of the
# highest version**, written in the same transaction as it
# (``hub/workflow_versions.py``), so every reader of the current graph reads
# the one row it always did and an older build sharing this hub still reads the
# current graph. ``api_document`` belongs to a version: a conversion is of one
# document. ``content_hash`` is ``workflow_inbox.content_hash``;
# ``topology_hash`` is NULL where it was not computed (data step 12 leaves it);
# ``source`` is how the version arrived (the document's origin for version 1;
# ``chain`` for a LoRA chain edit saved over the workflow). ``source`` ``pull``
# and ``remote_modified`` (ComfyUI's clock in milliseconds) are on versions the
# removed pull of ComfyUI's saved workflows made (#1854); nothing writes them.
#
# **An automatic workflow has versions only once the owner saves over it.** It
# holds no ``workflow_document`` row: its graph is read off its best picture.
# The first overwrite stores that graph as version 1 (``source`` ``pictures``)
# and the edit as version 2; its current graph is then its highest version,
# read by ``routes/workflows._edited_graph_for`` ahead of every other tier,
# for the workflow's base card only. **A saved-over automatic workflow keeps
# its id** (#1849, ``workflow_kept_variant`` below), so these rows are never
# retired with it; ``workflow_group_convert._carry_group_state`` still deletes
# and logs the rows of a retired id, for the case that should be impossible.
# ``source`` is also what the version menu's words are made from
# (``workflow_versions.reason``).
#
# ``opening`` names the one opening in ComfyUI a ``comfyui`` version was saved
# from (#1852), NULL for every other version: the next save of that opening
# takes the version it supersedes away, where nothing was made on it, so an
# afternoon of Ctrl+S is one version. Added to an existing hub by ``_apply_v2``.
_V2_WORKFLOW_VERSION = """
CREATE TABLE IF NOT EXISTS workflow_version (
    workflow_id      TEXT NOT NULL,
    version          INTEGER NOT NULL,
    document         TEXT NOT NULL,
    api_document     TEXT,
    content_hash     TEXT,
    topology_hash    TEXT,
    remote_modified  INTEGER,
    source           TEXT NOT NULL,
    created_at       TEXT NOT NULL,
    opening          TEXT,
    PRIMARY KEY (workflow_id, version)
)
"""

# The changes waiting on a workflow, and the changes its last run was made
# with (#1849), as one JSON document each in ``routes/workflows``'s
# ``WorkflowChanges`` shape: model picks, LoRA strengths, LoRA loaders
# removed, stages on or off, parameter values. ``kind`` ``waiting`` is what the
# Workflow tab edits and Save writes; ``run`` is what a finished run changed,
# kept so it can still be saved, until the next run of the workflow or a
# save. ``base_version`` is the workflow's version when the changes were
# made (NULL for an automatic workflow never saved over): Save refuses a set
# made against another version.
_V2_WORKFLOW_CHANGE = """
CREATE TABLE IF NOT EXISTS workflow_change (
    workflow_id   TEXT NOT NULL,
    kind          TEXT NOT NULL CHECK (kind IN ('waiting', 'run')),
    changes       TEXT NOT NULL,
    base_version  INTEGER,
    updated_at    TEXT NOT NULL,
    PRIMARY KEY (workflow_id, kind)
)
"""

# A variant kept in the automatic workflow the owner saved over (#1849, rule
# 5 of #1846). An ``auto:`` id is a digest of a core and its base-model
# families, so a new core rule or a re-identified family would move the
# variant to another id; a row here says it stays in ``workflow_id``, and
# every variant-to-workflow read asks it first. Written only for a workflow
# with ``workflow_version`` rows, at the moment its variants would otherwise
# have moved; one never saved over regroups as it always did.
_V2_WORKFLOW_KEPT_VARIANT = """
CREATE TABLE IF NOT EXISTS workflow_kept_variant (
    structural_hash  TEXT PRIMARY KEY,
    workflow_id      TEXT NOT NULL
)
"""

# The editor document a workflow was last saved from ComfyUI with (#1852): the
# layout, which a runnable graph has none of. One per workflow, of either
# kind. ``structure`` is ``workflow_run_service.graph_structure`` of the graph
# it arrived with, as stored; the layout is handed back only while what opens
# is still wired that way (``workflow_versions.py``).
_V2_WORKFLOW_LAYOUT = """
CREATE TABLE IF NOT EXISTS workflow_layout (
    workflow_id  TEXT PRIMARY KEY,
    document     TEXT NOT NULL,
    structure    TEXT NOT NULL,
    saved_at     TEXT NOT NULL
)
"""

# The copy of a workflow the owner last opened on Comfy Cloud. ``seen`` is the
# hash of its document as last written or read, ``graph`` that of the graph
# here which says the same (NULL: not known), ``version`` the one it was made
# of, ``waiting`` the hash of the waiting changes in it, ``removed`` (JSON)
# what was not sent and goes back into it, and ``opening`` ties the saves of
# one opening together.
_V2_WORKFLOW_CLOUD_COPY = """
CREATE TABLE IF NOT EXISTS workflow_cloud_copy (
    workflow_id      TEXT PRIMARY KEY,
    folder           TEXT NOT NULL,
    name             TEXT NOT NULL,
    seen             TEXT NOT NULL,
    version          INTEGER,
    waiting          TEXT,
    graph            TEXT,
    removed          TEXT,
    opening          TEXT NOT NULL
)
"""

# A workflow's own picture (the custom thumbnail): the hash of an image in the
# hub's icon store (``services/model_icons.py``), so it survives a library
# switch as the workflow does. ``pinned`` 0 shows it only while the workflow
# has no pictures, which is how a ComfyUI template arrives; 1 is the owner
# choosing it over the pictures for good.
_V2_WORKFLOW_THUMBNAIL = """
CREATE TABLE IF NOT EXISTS workflow_thumbnail (
    workflow_id  TEXT PRIMARY KEY,
    icon_sha256  TEXT NOT NULL,
    pinned       INTEGER NOT NULL DEFAULT 0
)
"""

# This shelf's own id (#1912): what a graph names beside a shelf row id, so
# the id can be told from another PixlStash's when the graph is read back out
# of a picture. A row id alone cannot say: ids start at 1 on every shelf. One
# row, written the first time it is asked for (``model_shelf_service.
# shelf_uuid``) and never again, so it moves with the file and its ids do.
_V2_SHELF_IDENTITY = """
CREATE TABLE IF NOT EXISTS shelf_identity (
    id    INTEGER PRIMARY KEY CHECK (id = 1),
    uuid  TEXT NOT NULL
)
"""

# What a workflow's ComfyUI runs measured on the GPU (VRAM orchestration,
# ``services/vram_history.py``). ``peak_mb`` is ComfyUI's whole allocation at
# the run's peak (``/system_stats`` ``torch_vram_total``), so it is what
# ComfyUI grows *to*, cache included. ``model_set`` digests the base model,
# text encoder and VAE only, not LoRAs: every LoRA combination would otherwise
# be a workflow never measured. ``outcome`` is ``completed``, ``failed``,
# ``oom`` (``peak_mb`` is then the card's total) or ``aborted``, which the need
# ignores. ``measured_by`` is ``torch_reserved`` or ``device_delta``.
# ``pixels`` is the size of the image the run worked on (``run_pixels``), null
# where it could not be read from the graph. ``room_mb`` is the room the run
# had at its peak, what ComfyUI held plus what was still free on the card,
# null where it was not read. The 50 newest rows per workflow are kept.
_V2_WORKFLOW_VRAM_PEAK = """
CREATE TABLE IF NOT EXISTS workflow_vram_peak (
    id               INTEGER PRIMARY KEY,
    workflow_id      TEXT NOT NULL,
    model_set        TEXT NOT NULL,
    device_name      TEXT NOT NULL,
    device_total_mb  INTEGER NOT NULL,
    peak_mb          INTEGER NOT NULL,
    measured_by      TEXT NOT NULL,
    outcome          TEXT NOT NULL,
    at               TEXT NOT NULL,
    pixels           INTEGER,
    room_mb          INTEGER
)
"""

# A workflow that runs alone on the GPU: set by the owner on the workflow card
# (``source`` ``owner``), or after a run of it ran out of memory (``oom``),
# when the owner's ``user_vram_preference`` allows. No row: it shares the GPU.
_V2_WORKFLOW_VRAM_POLICY = """
CREATE TABLE IF NOT EXISTS workflow_vram_policy (
    workflow_id  TEXT PRIMARY KEY,
    exclusive    INTEGER NOT NULL,
    source       TEXT NOT NULL,
    at           TEXT NOT NULL
)
"""

# Per-user VRAM settings that are not columns on ``user`` (hub rule: new
# tables only). No row means the defaults.
_V2_USER_VRAM_PREFERENCE = """
CREATE TABLE IF NOT EXISTS user_vram_preference (
    user_id                   INTEGER PRIMARY KEY,
    auto_exclusive_after_oom  INTEGER NOT NULL DEFAULT 1
)
"""

# The tags the lightbox's Q and R keys switch (#3898); see
# ``services/tag_shortcuts.py``. ``tags`` is a JSON list, Q's and then R's:
# a string for a key with one tag or none, a list for several. No row means
# neither key has a tag.
_V2_USER_TAG_SHORTCUT = """
CREATE TABLE IF NOT EXISTS user_tag_shortcut (
    user_id  INTEGER PRIMARY KEY,
    tags     TEXT
)
"""

# The owner's font size; see ``services/display_preferences.py``. No row
# means the default size. It replaced ``user_tag_preference`` (the tag chip
# size of #2139), which a hub opened by v2.0 still holds. Nothing reads that
# table now; it is not worth a migration to drop.
_V2_USER_DISPLAY_PREFERENCE = """
CREATE TABLE IF NOT EXISTS user_display_preference (
    user_id    INTEGER PRIMARY KEY,
    font_size  TEXT
)
"""

# The Random sort's seed (#3822); see ``services/display_preferences.py``. A row
# means the grid is sorted by Random, in the order this seed gives.
_V2_USER_RANDOM_SORT = """
CREATE TABLE IF NOT EXISTS user_random_sort (
    user_id  INTEGER PRIMARY KEY,
    seed     INTEGER NOT NULL
)
"""

# Less motion in the app; see ``services/display_preferences.py``. A row means
# the owner turned it on in Settings.
_V2_USER_REDUCED_MOTION = """
CREATE TABLE IF NOT EXISTS user_reduced_motion (
    user_id  INTEGER PRIMARY KEY
)
"""

# The runs that ended, for the Tasks tab's Finished group (#2050): one row per
# run PixlStash queued (``run_id``, ``run-<hex>``), grouped into the batch one
# ``POST /workflows/run`` made of one workflow (``batch_id``, its first run's
# id). Written as the run is queued and settled where every ending is recorded
# (``comfyui_service.record_run_outcome``), so what a run made outlives a
# restart; the outcomes themselves are in memory only. ``status`` is
# ``queued``, ``completed`` or ``failed``; ``picture_ids`` a JSON list, ids in
# ``library_uuid``'s vault. The newest 10 batches of the last 24 hours are
# kept, and a batch a workflow's run set names (``workflow_change.changes``'
# ``run_id``) until that set goes (``services/run_log.py``).
_V2_WORKFLOW_RUN_LOG = """
CREATE TABLE IF NOT EXISTS workflow_run_log (
    run_id        TEXT PRIMARY KEY,
    batch_id      TEXT NOT NULL,
    workflow_id   TEXT,
    label         TEXT NOT NULL,
    library_uuid  TEXT,
    status        TEXT NOT NULL,
    message       TEXT,
    picture_ids   TEXT NOT NULL DEFAULT '[]',
    queued_at     TEXT NOT NULL,
    ended_at      TEXT
)
"""

_V2_WORKFLOW_INDEXES = (
    # "Which recipes are variants of this workflow" - the library view's expand
    # interaction, and the only query here that is not a primary-key lookup.
    "CREATE INDEX IF NOT EXISTS ix_workflow_recipe_topology "
    "ON workflow_recipe(topology_hash)",
    # "Which recipes use this model" - the model-companions plan's Workflow
    # sets, and the lookup a shelf row does to say what it is used by.
    "CREATE INDEX IF NOT EXISTS ix_workflow_recipe_asset_filename "
    "ON workflow_recipe_asset(normalized_filename)",
    # The covered-ghost cascade: "is any ghost still leaning on this instance
    # hash". Run once per purge per destroyed instance, on the one irreversible
    # path, so it is not a lookup that may degrade into a scan.
    "CREATE INDEX IF NOT EXISTS ix_workflow_picture_ghost_instance "
    "ON workflow_picture_ghost(library_uuid, instance_hash)",
    # "Which variants is this card made of" - every card read, since the
    # variants are where the pictures and the assets hang. The only index B2
    # adds: an index on a table nothing writes yet would be a write cost bought
    # for a query that does not exist, so the stack and file lookups get theirs
    # with the code that runs them.
    "CREATE INDEX IF NOT EXISTS ix_workflow_variant_key "
    "ON workflow_variant(workflow_key)",
    # "Which rows name this workflow" - what a delete removes. The primary
    # key is by path, so without this it is a scan.
    "CREATE INDEX IF NOT EXISTS ix_workflow_origin_name "
    "ON workflow_origin(workflow_name)",
    # "Which topologies did the owner put in this workflow" - every read of a
    # manual workflow.
    "CREATE INDEX IF NOT EXISTS ix_workflow_group_member_workflow "
    "ON workflow_group_member(workflow_id)",
    # "The newest peaks of this workflow" - every run's admission.
    "CREATE INDEX IF NOT EXISTS ix_workflow_vram_peak_by_wf "
    "ON workflow_vram_peak(workflow_id, at)",
    # "The runs of this batch" - every Finished row, and a dismiss.
    "CREATE INDEX IF NOT EXISTS ix_workflow_run_log_batch "
    "ON workflow_run_log(batch_id)",
)

_V2_WORKFLOW_TABLES = (
    # Ordered by reference: recipe points at topology, graph and asset at recipe.
    _V2_WORKFLOW_TOPOLOGY,
    _V2_WORKFLOW_RECIPE,
    _V2_WORKFLOW_RECIPE_GRAPH,
    _V2_WORKFLOW_RECIPE_ASSET,
    _V2_WORKFLOW_RECIPE_INSTANCE,
    _V2_WORKFLOW_PICTURE_GHOST,
    _V2_WORKFLOW_PICTURE_INPUT,
    _V2_WORKFLOW_PARAMETER_PINS,
    # B2's card tables, in the same v2 and for the same reason: a build shipped
    # before this change has CURRENT_SCHEMA_VERSION = 2 and would refuse a v3
    # hub with HubSchemaTooNewError, locking the owner out of a downgrade.
    _V2_WORKFLOW_VARIANT,
    _V2_WORKFLOW_TOPOLOGY_CORE,
    _V2_WORKFLOW_SLOT_MARK,
    _V2_WORKFLOW_FILE,
    _V2_WORKFLOW_ATTR,
    _V2_WORKFLOW_DEFAULT_OVERRIDE,
    _V2_WORKFLOW_KEY_PINS,
    _V2_WORKFLOW_KEY_PICTURE_INPUT,
    _V2_WORKFLOW_COVER,
    _V2_WORKFLOW_STACK,
    _V2_WORKFLOW_STACK_MEMBER,
    _V2_WORKFLOW_UNSTACKED,
    _V2_WORKFLOW_ORIGIN,
    _V2_WORKFLOW_PULLED_FILE,
    _V2_COMFYUI_HISTORY_MODEL,
    _V2_WORKFLOW_MODEL_FIX,
    _V2_WORKFLOW_LORA_PROMOTION,
    _V2_WORKFLOW_LOADER_SWAP,
    # The owner-facing workflow (#1622), in v2 for the same reason again.
    _V2_WORKFLOW_GROUP,
    _V2_WORKFLOW_GROUP_MEMBER,
    _V2_WORKFLOW_GROUP_ATTR,
    _V2_WORKFLOW_GROUP_HIDDEN,
    _V2_WORKFLOW_GROUP_DEFAULT,
    _V2_WORKFLOW_GROUP_PARAMETER_NAME,
    _V2_WORKFLOW_GROUP_PINS,
    _V2_WORKFLOW_GROUP_PICTURE_INPUT,
    _V2_WORKFLOW_KEY_SUCCESSOR,
    _V2_WORKFLOW_DOCUMENT,
    _V2_WORKFLOW_ID_SUCCESSOR,
    _V2_WORKFLOW_CORE_SUCCESSOR,
    _V2_WORKFLOW_VARIANT_FAMILY,
    _V2_WORKFLOW_FAMILY_PASS,
    _V2_WORKFLOW_CARD_MOVE,
    _V2_WORKFLOW_VERSION,
    _V2_WORKFLOW_CHANGE,
    _V2_WORKFLOW_KEPT_VARIANT,
    _V2_WORKFLOW_LAYOUT,
    _V2_WORKFLOW_CLOUD_COPY,
    _V2_WORKFLOW_THUMBNAIL,
    _V2_SHELF_IDENTITY,
    # Each operation's workflow menu.
    _V2_WORKFLOW_OPERATION_CHOICE,
    # VRAM orchestration, in v2 for the same reason as every table above.
    _V2_WORKFLOW_VRAM_PEAK,
    _V2_WORKFLOW_VRAM_POLICY,
    _V2_USER_VRAM_PREFERENCE,
    # The tags of the lightbox's Q and R keys.
    _V2_USER_TAG_SHORTCUT,
    _V2_WORKFLOW_RUN_LOG,
    # Font size.
    _V2_USER_DISPLAY_PREFERENCE,
    _V2_USER_RANDOM_SORT,
    _V2_USER_REDUCED_MOTION,
    *_V2_WORKFLOW_INDEXES,
)


# Ordered schema steps. Append only: a released version's statement list is
# never edited, exactly as for an applied Alembic migration. ``library`` is
# created before ``user_token`` because the latter references it.
SCHEMA_MIGRATIONS: tuple[tuple[int, tuple[str, ...]], ...] = (
    (
        1,
        (
            _V1_LIBRARY,
            _V1_LIBRARY_UUID_LEDGER,
            *_V1_LIBRARY_INDEXES,
            _V1_USER,
            _V1_USER_USERNAME_INDEX,
            _V1_USER_TOKEN,
            *_V1_USER_TOKEN_INDEXES,
        ),
    ),
    # Version 2 is applied by ``_apply_v2`` below. SQLite does not support
    # ``ADD COLUMN IF NOT EXISTS``; the explicit column inspection is what
    # makes this retryable for developers who opened an earlier lane commit
    # whose nominal v1 already contained ``settings_salt``.
    (2, ()),
)


def _rebuild_model_with_kind_check(conn: sqlite3.Connection) -> None:
    """Add the adapter-kind CHECK to an existing ``model`` table, rows and all.

    SQLite has no ``ALTER TABLE ADD CONSTRAINT``, so the constraint can only
    arrive by rebuilding: create the new shape, copy every row into it, drop the
    old table, rename. The copy is what makes this cheap: ``model.id`` and
    ``sha256`` come across unchanged, so every ``model_file`` row still points
    at its content row and nothing has to be re-derived. Dropping the shelf
    instead would re-hash every adapter and re-queue every checkpoint through
    ``MissingCheckpointHashFinder`` at up to 24 GB each, to recover digests the
    hub already had.

    ``model_file`` is carried out and back in Python rather than left in place
    because foreign keys are on for the whole migration
    (``HubDatabase._configure``): ``DROP TABLE model`` runs an implicit DELETE
    whose FK violations are checked immediately, so a child row referencing it
    aborts the drop. ``PRAGMA defer_foreign_keys`` does not help, because
    re-creating the parent by rename never decrements the counter that delete
    increments, and ``PRAGMA foreign_keys=OFF`` is a silent no-op inside a
    transaction.

    One SAVEPOINT around the lot, because this runs both inside the migration's
    transaction and (via the tail re-run) outside one. That is the difference
    between a crash mid-rebuild and a hub whose ``model_file`` rows are gone.

    ``model_capability`` is the *other* child of ``model`` and is deliberately
    not carried here, because it cannot exist yet when this runs: its
    ``CREATE TABLE`` is in the statement loop that follows the caller's rebuild
    guard, and that guard is false forever after the rebuild. **A third child
    table would have to join the dance above** - the drop aborts otherwise.

    Raises:
        sqlite3.IntegrityError: A stored adapter row has no ``kind`` and the new
            CHECK rejects it. No producer emits that row, so it is a genuine
            surprise and is left to surface rather than worked around.
    """
    # Columns are named from the *stored* tables, not assumed to line up
    # positionally with the DDL above: a column this build does not know about
    # fails the copy loudly instead of being silently dropped.
    model_columns = ", ".join(
        row[1] for row in conn.execute("PRAGMA table_info(model)").fetchall()
    )
    file_columns = [
        row[1] for row in conn.execute("PRAGMA table_info(model_file)").fetchall()
    ]
    file_names = ", ".join(file_columns)
    saved_files = conn.execute(f"SELECT {file_names} FROM model_file").fetchall()

    offenders = conn.execute(
        "SELECT COUNT(*) FROM model WHERE file_kind = 'adapter' AND kind IS NULL"
    ).fetchone()[0]
    if offenders:
        logger.error(
            "%d adapter row(s) in this hub have no kind, which the new CHECK "
            "rejects, so the model table cannot be rebuilt. Nothing writes that "
            "row, so this is unexpected: inspect them with SELECT id, filename "
            "FROM model WHERE file_kind = 'adapter' AND kind IS NULL.",
            offenders,
        )

    logger.info(
        "Rebuilding the model table to add the adapter-kind CHECK, carrying "
        "%d model row(s) and %d location row(s) across.",
        conn.execute("SELECT COUNT(*) FROM model").fetchone()[0],
        len(saved_files),
    )
    conn.execute("SAVEPOINT model_kind_check")
    try:
        conn.execute("DROP TABLE model_file")
        conn.execute(
            _V2_MODEL.replace("IF NOT EXISTS model", "IF NOT EXISTS model_new")
        )
        conn.execute(
            f"INSERT INTO model_new ({model_columns}) SELECT {model_columns} FROM model"
        )
        conn.execute("DROP TABLE model")
        conn.execute("ALTER TABLE model_new RENAME TO model")
        conn.execute(_V2_MODEL_FILE)
        conn.executemany(
            f"INSERT INTO model_file ({file_names}) "
            f"VALUES ({', '.join('?' * len(file_columns))})",
            saved_files,
        )
    except sqlite3.Error:
        conn.execute("ROLLBACK TO model_kind_check")
        conn.execute("RELEASE model_kind_check")
        raise
    conn.execute("RELEASE model_kind_check")


def _apply_v2(conn: sqlite3.Connection) -> None:
    """Add v2 library bootstrap state without rewriting an existing hub."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(library)").fetchall()}
    if "settings_salt" not in columns:
        conn.execute("ALTER TABLE library ADD COLUMN settings_salt TEXT")
    if "identity_migration_state" not in columns:
        conn.execute(
            "ALTER TABLE library ADD COLUMN identity_migration_state TEXT "
            "NOT NULL DEFAULT 'not_required'"
        )
    # When the first import into this folder started. While it is set, the
    # library's database is still under its temporary name and the folder holds
    # no vault.db: the row describes a library that does not exist yet, so the
    # listings hide it and the switch refuses it. Cleared by the promotion.
    # NULL for every library that already exists, which is the right answer for
    # every row an older hub carries.
    if "pending_import_at" not in columns:
        conn.execute("ALTER TABLE library ADD COLUMN pending_import_at TEXT")
    # JSON list of the folders PixlStash names (`snapshots`, `tmp`, the
    # thumbnail caches) that were already there when that first import began,
    # so abandoning it does not delete a previous library's. NULL means not
    # recorded, and keeps them all.
    if "pending_import_kept" not in columns:
        conn.execute("ALTER TABLE library ADD COLUMN pending_import_kept TEXT")

    # Telemetry consent landed on develop while the multi-library feature lane
    # already had v2 developer hubs. Identity now lives in the hub, so mirror
    # develop's nullable opt-in columns here as part of the same unreleased,
    # guarded schema version. NULL is intentionally equivalent to the model's
    # False default for an existing owner who has never been prompted.
    user_columns = {
        row[1] for row in conn.execute("PRAGMA table_info(user)").fetchall()
    }
    for column in (
        "telemetry_send_install_id",
        "telemetry_send_feature_usage",
        "telemetry_send_error_reports",
        "telemetry_send_hardware_profile",
        "telemetry_consent_prompted",
    ):
        if column not in user_columns:
            conn.execute(f"ALTER TABLE user ADD COLUMN {column} INTEGER")
    # ai-toolkit training paths and the pinned trainer commit are owner-level
    # machine settings, so they live on the hub's user row like comfyui_url.
    for column in ("ai_toolkit_repo_path", "ai_toolkit_python", "ai_toolkit_commit"):
        if column not in user_columns:
            conn.execute(f"ALTER TABLE user ADD COLUMN {column} TEXT")
    # Recipe updates from pixlstash.dev (#2122): NULL until the owner is asked.
    if "training_presets_auto_check" not in user_columns:
        conn.execute("ALTER TABLE user ADD COLUMN training_presets_auto_check INTEGER")
    # Several ComfyUI connections (#2167): NULL reads as the one comfyui_url,
    # so an existing owner needs no row rewritten.
    if "comfyui_connections" not in user_columns:
        conn.execute("ALTER TABLE user ADD COLUMN comfyui_connections TEXT")
    # Mouse preferences (#2138): NULL reads as the model default.
    for column in ("grid_open_gesture", "viewer_wheel_action"):
        if column not in user_columns:
            conn.execute(f"ALTER TABLE user ADD COLUMN {column} TEXT")
    # Set tabs on grid cards (#3320): NULL reads as the model default, on.
    if "show_set_tabs" not in user_columns:
        conn.execute("ALTER TABLE user ADD COLUMN show_set_tabs INTEGER")
    # An export keeps the workflow (#2417): NULL reads as strip.
    if "keep_workflow_on_export" not in user_columns:
        conn.execute("ALTER TABLE user ADD COLUMN keep_workflow_on_export INTEGER")
    # Copies on Comfy Cloud, for a hub that got the table while it was made:
    # NULL reads as not known, so the workflow opens there as a new copy.
    copy_columns = {
        row[1] for row in conn.execute("PRAGMA table_info(workflow_cloud_copy)")
    }
    for column in ("waiting", "graph", "removed"):
        if copy_columns and column not in copy_columns:
            conn.execute(f"ALTER TABLE workflow_cloud_copy ADD COLUMN {column} TEXT")
    # "What's changed" panel (#2145): NULL reads as never seen / nothing done.
    for column in ("last_seen_version", "whats_changed"):
        if column not in user_columns:
            conn.execute(f"ALTER TABLE user ADD COLUMN {column} TEXT")
    # The default stack cover order (#3318): NULL reads as the shipped default.
    if "stack_cover_order" not in user_columns:
        conn.execute("ALTER TABLE user ADD COLUMN stack_cover_order TEXT")
    # The Guide's welcome (#2825): NULL reads as never shown.
    if "guide_welcome_seen" not in user_columns:
        conn.execute("ALTER TABLE user ADD COLUMN guide_welcome_seen TEXT")
    # Tags auto-tagging never adds (#4269): NULL reads as none.
    if "undesired_tags" not in user_columns:
        conn.execute("ALTER TABLE user ADD COLUMN undesired_tags TEXT")
    # A hub an earlier build opened also has ``user.pull_comfyui_workflows``
    # (NOT NULL DEFAULT 1), the switch of the removed pull of ComfyUI's saved
    # workflows (#1854). Nothing reads or adds it; it is not worth a migration
    # to drop.
    conn.execute(
        "CREATE TABLE IF NOT EXISTS identity_migration_operation ("
        "library_uuid TEXT PRIMARY KEY REFERENCES library(uuid), "
        "source_path TEXT NOT NULL, payload_digest TEXT NOT NULL, "
        "state TEXT NOT NULL CHECK(state IN ('pending','copied','complete')))"
    )
    # Model shelf (v1.10.0). Amending v2 rather than adding a v3 is deliberate.
    # apply_migrations re-runs this function for any hub already at v2 (see the
    # tail of that function), so an existing developer or dev-build hub picks
    # these up on its next open. A v3 would be actively worse: a build shipped
    # before this change has CURRENT_SCHEMA_VERSION = 2, so it would refuse a v3
    # hub with HubSchemaTooNewError and lock that user out of a downgrade.
    # CREATE TABLE IF NOT EXISTS throughout, so re-running is a no-op.
    #
    # One-shot drop first, for the same reason: IF NOT EXISTS cannot reshape a
    # table, so a hub opened on an earlier unreleased develop would keep the
    # superseded `adapter`/`adapter_file`/`checkpoint` shape alongside the new
    # `model`/`model_file` one. Dropping rather than migrating is correct only
    # because nothing has ever written these tables - the scan that fills them
    # is unmerged, no route or UI reads them, and no released build shipped
    # them (v1.10.0-dev.1 was tagged 13 hours before they landed). `model_folder`
    # and `adapter_stack` are NOT dropped: a developer may have registered
    # folders, and neither table changes shape.
    existing = {
        row[0]: row[1]
        for row in conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type = 'table'"
        )
    }
    # `adapter` does not exist after the reshape, so this guard is false on a
    # fresh hub and false on every subsequent re-run.
    if "adapter" in existing:
        logger.info(
            "Replacing the superseded model-shelf tables %s with model/model_file.",
            ", ".join(_V2_SUPERSEDED_SHELF_TABLES),
        )
        # DROP TABLE takes each table's indexes with it, so the superseded
        # ix_adapter_* indexes need no separate statement.
        for table in _V2_SUPERSEDED_SHELF_TABLES:
            conn.execute(f"DROP TABLE IF EXISTS {table}")

    # The `kind` CHECK was added after the reshape, and unlike the tables above
    # `model` holds rows worth keeping by then, so it is rebuilt rather than
    # dropped. Keyed on the stored DDL, so it is false on a fresh hub (the
    # CREATE below already carries the CHECK) and false on every re-run after
    # the rebuild. The indexes the drops take with them are recreated by the
    # statement loop that follows.
    model_ddl = existing.get("model")
    if model_ddl is not None and "kind IS NOT NULL" not in model_ddl:
        _rebuild_model_with_kind_check(conn)

    for statement in _V2_MODEL_SHELF_TABLES:
        conn.execute(statement)
    # A hand-made set held one checkpoint at most until two-model workflows
    # (a Wan 2.2 high/low pair, #1690); a hub that ran an earlier build still
    # carries the index that enforced it.
    conn.execute("DROP INDEX IF EXISTS ux_model_workflow_set_checkpoint")

    # `workflow_card_move` first shipped on an unmerged branch without its
    # target column. Dropped rather than migrated: a row without its target
    # cannot be completed, and losing one leaves a recipe where it was, still
    # running. False on a fresh hub and on every re-run after.
    card_move_ddl = existing.get("workflow_card_move")
    if card_move_ddl is not None and "new_workflow_id" not in card_move_ddl:
        conn.execute("DROP TABLE workflow_card_move")

    # The workflow library (v1.11), amended into v2 for the same reason the
    # model shelf was: a build shipped before this change has
    # CURRENT_SCHEMA_VERSION = 2 and would refuse a v3 hub outright, locking
    # that user out of a downgrade. CREATE TABLE IF NOT EXISTS throughout, so
    # re-running is a no-op and an existing developer hub picks these up on its
    # next open.
    # An unreleased branch briefly created workflow_picture_input with a CHECK
    # forbidding a picture on a non-Fixed row. IF NOT EXISTS cannot loosen it,
    # so a developer hub holding that shape is rebuilt with its rows.
    input_ddl = existing.get("workflow_picture_input")
    if input_ddl is not None and _V2_WORKFLOW_PICTURE_INPUT_CHECK not in input_ddl:
        rows = conn.execute("SELECT * FROM workflow_picture_input").fetchall()
        conn.execute("DROP TABLE workflow_picture_input")
        conn.execute(_V2_WORKFLOW_PICTURE_INPUT)
        conn.executemany(
            "INSERT INTO workflow_picture_input "
            "(library_uuid, workflow_name, node_id, mode, pixel_sha) "
            "VALUES (?, ?, ?, ?, ?)",
            [tuple(row) for row in rows],
        )

    # The ghost's seed first shipped as INTEGER, which about half of all
    # ComfyUI seeds overflow, failing the purge that writes the ghost. Rebuilt
    # with its rows; False on a fresh hub and on every re-run after.
    ghost_seed_type = next(
        (
            row[2]
            for row in conn.execute(
                "PRAGMA table_info(workflow_picture_ghost)"
            ).fetchall()
            if row[1] == "seed"
        ),
        None,
    )
    if ghost_seed_type is not None and ghost_seed_type.upper() != "TEXT":
        conn.execute(
            "ALTER TABLE workflow_picture_ghost RENAME TO workflow_picture_ghost_old"
        )
        conn.execute(_V2_WORKFLOW_PICTURE_GHOST)
        conn.execute(
            "INSERT INTO workflow_picture_ghost (library_uuid, pixel_sha, "
            "instance_hash, structural_hash, positive_prompt, seed, thumbnail, "
            "created_at) SELECT library_uuid, pixel_sha, instance_hash, "
            "structural_hash, positive_prompt, CAST(seed AS TEXT), thumbnail, "
            "created_at FROM workflow_picture_ghost_old"
        )
        conn.execute("DROP TABLE workflow_picture_ghost_old")

    # The training run (the keystone of the training feature). Amended into v2
    # for the same reason as the shelf: CREATE IF NOT EXISTS, re-run on every
    # open, so an existing hub picks it up without a version bump.
    for statement in (
        _V2_TRAINING_RUN,
        *_V2_TRAINING_RUN_INDEXES,
        _V2_TRAINING_PROFILE_MEASUREMENT,
        _V2_DATASET_SNAPSHOT,
        _V2_DATASET_SNAPSHOT_ITEM,
    ):
        conn.execute(statement)
    # The recipe a run was resolved from (#2116), guarded the same way as the
    # amendments below: a no-op on a fresh hub and on re-run.
    run_columns = {
        row[1] for row in conn.execute("PRAGMA table_info(training_run)").fetchall()
    }
    for column in ("preset", "resolved_profile", "advanced_pins"):
        if column not in run_columns:
            conn.execute(f"ALTER TABLE training_run ADD COLUMN {column} TEXT")
    # The live view's columns (#2118), the same way.
    for column, ddl in (
        ("phase_log", "TEXT"),
        ("cover_step", "INTEGER"),
        ("finished_unwatched", "INTEGER NOT NULL DEFAULT 0"),
        # The run's dataset snapshot (#2123), the same way.
        ("dataset_snapshot_id", "INTEGER"),
        # Whether ComfyUI may be, or was, quit for the run (#2558).
        ("comfyui_quit", "TEXT"),
        # Where the run was last trained on from, when, and the take folder
        # its later checkpoints were set aside in (Train longer).
        ("continued_from_step", "INTEGER"),
        ("continued_at", "TEXT"),
        ("set_aside_take", "TEXT"),
        # The training plugin that trains the run (#2453); NULL is ai-toolkit.
        ("trainer", "TEXT"),
    ):
        if column not in run_columns:
            conn.execute(f"ALTER TABLE training_run ADD COLUMN {column} {ddl}")

    for statement in _V2_WORKFLOW_TABLES:
        conn.execute(statement)

    # The card's post-processing groups (#1454), guarded on PRAGMA table_info
    # like every other amendment into v2: a no-op on a fresh hub, because the
    # CREATE above already carries the column, and a no-op on re-run. Nullable
    # by design - an existing row means "derived before this column existed",
    # which is what `workflow_cards._VARIANT_PENDING` re-queues on.
    core_columns = {
        row[1]
        for row in conn.execute("PRAGMA table_info(workflow_topology_core)").fetchall()
    }
    if "specials" not in core_columns:
        conn.execute("ALTER TABLE workflow_topology_core ADD COLUMN specials TEXT")
    # The core's traits (#1722), the same way and for the same reason.
    if "traits" not in core_columns:
        conn.execute("ALTER TABLE workflow_topology_core ADD COLUMN traits TEXT")

    # Which opening in ComfyUI a version was saved from (#1852), the same way.
    version_columns = {
        row[1] for row in conn.execute("PRAGMA table_info(workflow_version)").fetchall()
    }
    if "opening" not in version_columns:
        conn.execute("ALTER TABLE workflow_version ADD COLUMN opening TEXT")

    # The content key (#1440), guarded the same way. No released hub has this
    # table; a development hub that ran an earlier commit of the pull does,
    # and ``workflow_origin.stored_as`` reads the column.
    origin_columns = {
        row[1] for row in conn.execute("PRAGMA table_info(workflow_origin)").fetchall()
    }
    if "content_hash" not in origin_columns:
        conn.execute("ALTER TABLE workflow_origin ADD COLUMN content_hash TEXT")
    # When the removed pull last found the path missing from ComfyUI's
    # listing. Nothing reads or writes it now; added so every hub has one shape.
    if "gone_at" not in origin_columns:
        conn.execute("ALTER TABLE workflow_origin ADD COLUMN gone_at TEXT")
    # "Is this content already stored, at any origin" - once per inbox
    # file. Here and not in `_V2_WORKFLOW_INDEXES`: those run before this
    # ALTER, and on a hub that needed it the column would not exist yet.
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_workflow_origin_content "
        "ON workflow_origin(content_hash)"
    )

    # The slot kind of a model fix (#1596), guarded the same way. A hub that
    # ran #1587 holds checkpoint fixes only, which is what the default says.
    fix_columns = {
        row[1]
        for row in conn.execute("PRAGMA table_info(workflow_model_fix)").fetchall()
    }
    if "slot_kind" not in fix_columns:
        conn.execute(
            "ALTER TABLE workflow_model_fix ADD COLUMN "
            "slot_kind TEXT NOT NULL DEFAULT 'checkpoint'"
        )

    # The image size a VRAM peak was measured at, the same way. An older row
    # has none, and a run of a known size does not take its need from it.
    peak_columns = {
        row[1]
        for row in conn.execute("PRAGMA table_info(workflow_vram_peak)").fetchall()
    }
    if "pixels" not in peak_columns:
        conn.execute("ALTER TABLE workflow_vram_peak ADD COLUMN pixels INTEGER")
    # And the room the run had, which an older row has none of either: its
    # need is judged against the card's total, as before.
    if "room_mb" not in peak_columns:
        conn.execute("ALTER TABLE workflow_vram_peak ADD COLUMN room_mb INTEGER")

    # The icon column (shelf plan, the sixth verb) lands the same way the rest
    # of v2 does: amended in place rather than as a v3, because a build shipped
    # before this change has CURRENT_SCHEMA_VERSION = 2 and would refuse a v3
    # hub with HubSchemaTooNewError. Guarded on PRAGMA table_info, so it is a
    # no-op on a fresh hub (the CREATE above already carries it) and on re-run.
    model_columns = {
        row[1] for row in conn.execute("PRAGMA table_info(model)").fetchall()
    }
    if "icon_sha256" not in model_columns:
        conn.execute("ALTER TABLE model ADD COLUMN icon_sha256 TEXT")
    # The header facts (#1314), the same way and for the same reason.
    for column in ("family", "quant", "weights_id"):
        if column not in model_columns:
            conn.execute(f"ALTER TABLE model ADD COLUMN {column} TEXT")
    # The identified base model, the same way and for the same reason. The
    # rows already on the shelf are filled by the one-shot data backfill
    # (`_backfill_base_model_canonical`), not here: this runs on every open.
    for column in ("base_model_canonical", "base_model_source"):
        if column not in model_columns:
            conn.execute(f"ALTER TABLE model ADD COLUMN {column} TEXT")
    # The owner's say on what a file is (#1962), the same way and for the
    # same reason. 0, every existing row, means nobody has decided.
    if "file_kind_decided" not in model_columns:
        conn.execute(
            "ALTER TABLE model ADD COLUMN file_kind_decided INTEGER NOT NULL DEFAULT 0"
        )
    # The Downloads arrival time (#2001), the same way and for the same reason.
    if "arrived_at" not in model_columns:
        conn.execute("ALTER TABLE model ADD COLUMN arrived_at TEXT")

    # The owner's chosen default destination for a new model, guarded the same
    # way. 0 everywhere means "the managed store", so an existing hub keeps the
    # destination it had. The partial unique index is created here rather than
    # in `_V2_MODEL_SHELF_INDEXES` because that tuple runs before this ALTER, and
    # on an existing hub the column would not exist yet.
    folder_columns = {
        row[1] for row in conn.execute("PRAGMA table_info(model_folder)").fetchall()
    }
    if "is_default" not in folder_columns:
        conn.execute(
            "ALTER TABLE model_folder ADD COLUMN is_default INTEGER NOT NULL DEFAULT 0"
        )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_model_folder_single_default "
        "ON model_folder(is_default) WHERE is_default = 1"
    )
    # Where a model PixlStash downloads goes, the same way again. 0 everywhere
    # means "the default folder", so a hub from before the column sends
    # downloads where Add file sends a file.
    if "is_download_target" not in folder_columns:
        conn.execute(
            "ALTER TABLE model_folder ADD COLUMN "
            "is_download_target INTEGER NOT NULL DEFAULT 0"
        )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_model_folder_single_download_target "
        "ON model_folder(is_download_target) WHERE is_download_target = 1"
    )
    # At most one Downloads folder, held by the database for the same reason:
    # two registrations racing past the route's own check must not both land.
    # Safe on an existing hub, because nothing wrote that kind before it.
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_model_folder_single_downloads "
        "ON model_folder(kind) WHERE kind = 'downloads'"
    )

    # A hand-made set's `cloned` mark, guarded the same way.
    set_columns = {
        row[1]
        for row in conn.execute("PRAGMA table_info(model_workflow_set)").fetchall()
    }
    if "cloned" not in set_columns:
        conn.execute(
            "ALTER TABLE model_workflow_set "
            "ADD COLUMN cloned INTEGER NOT NULL DEFAULT 0"
        )
    # The template a set was made from (#2001), guarded the same way.
    if "template" not in set_columns:
        conn.execute("ALTER TABLE model_workflow_set ADD COLUMN template TEXT")
    # The card a set was made from by Edit set, guarded the same way.
    if "replaces" not in set_columns:
        conn.execute("ALTER TABLE model_workflow_set ADD COLUMN replaces TEXT")

    # The ComfyUI link token's source binding (#1810), guarded the same way.
    # NULL, every existing token, means "from any address".
    token_columns = {
        row[1] for row in conn.execute("PRAGMA table_info(usertoken)").fetchall()
    }
    if "bound_address" not in token_columns:
        conn.execute("ALTER TABLE usertoken ADD COLUMN bound_address TEXT")
    # The owner's opt-out from the library pin (#1787), guarded the same way.
    # 0, every existing token, means "only the library it is stamped with".
    if "all_libraries" not in token_columns:
        conn.execute(
            "ALTER TABLE usertoken ADD COLUMN all_libraries INTEGER NOT NULL DEFAULT 0"
        )
    # Whether a share link sends a picture without its metadata (#3143),
    # guarded the same way. 0, every existing token, keeps sending what it
    # always sent: the owner changes a link, a recipient never sees it change
    # without that.
    if "strip_metadata" not in token_columns:
        conn.execute(
            "ALTER TABLE usertoken ADD COLUMN strip_metadata INTEGER NOT NULL DEFAULT 0"
        )
    # Only the ComfyUI link sets ``bound_address``, and before #1811 it minted
    # a full-access key. Narrow those to the ComfyUI scope (``auth.COMFYUI_SCOPE``)
    # so an existing link is held to the nodes' routes without linking again.
    # One statement that is a no-op once done, so it is here rather than in a
    # one-shot backfill: a build from before #1811 opening this hub can still
    # mint one. A link older than the binding has no ``bound_address`` and is
    # narrowed by ``comfyui_link_service.narrow_recorded_key`` instead.
    conn.execute(
        "UPDATE usertoken SET scope = 'COMFYUI' "
        "WHERE bound_address IS NOT NULL AND scope = 'ALL'"
    )

    # Rows from the earliest feature-lane v1 may predate the column entirely.
    # Backfill in Python so every library gets a distinct cryptographic value;
    # SQLite has no suitable random-hex default for ALTER TABLE.
    missing_salts = conn.execute(
        "SELECT id FROM library WHERE settings_salt IS NULL OR settings_salt = ''"
    ).fetchall()
    for (library_id,) in missing_salts:
        conn.execute(
            "UPDATE library SET settings_salt = ? WHERE id = ?",
            (secrets.token_hex(16), library_id),
        )


def _backfill_component_roles(
    conn: sqlite3.Connection,
    kinds: tuple[str, ...] = (FILE_UNKNOWN, FILE_CHECKPOINT),
    only_role: str | None = None,
) -> int:
    """Re-file models whose role folder was not yet read when they were shelved.

    Written for VAEs and text encoders (data version 1); data version 4 runs it
    again for the ``unet/`` and ``diffusion_models/`` folders, data version 16
    for ``controlnet/`` and data version 18 for ``upscale_models/``, each
    restricted with ``only_role`` so it cannot
    touch the folders an earlier pass already did.

    Every row on an existing shelf was classified by tensor markers and a
    parameter count alone, and those two cannot see a support file: a VAE and a
    CLIP fall below ``_CHECKPOINT_MIN_PARAMS`` and were stored as ``unknown``,
    while a T5-class encoder clears it and was stored as ``checkpoint``. The
    directory each file sits in says which it is, and the directory is already
    in the hub - so this needs no rescan and reads no bytes.

    Only ``unknown`` and ``checkpoint`` rows are considered (``kinds`` narrows
    that for a later pass). An ``adapter`` was
    asserted from markers the file cannot strip, and an ``engine`` was declared
    by us rather than derived, so neither is a guess this can improve on.

    **A model with several copies must agree with itself.** Two locations that
    name different roles - one under ``vae/``, one loose in a mixed folder -
    are not evidence, so the row is left alone rather than resolved by picking
    a side.

    **``present`` copies decide it when there are any.** ``model_file`` is also
    the tombstone: a copy deleted months ago leaves its row behind with
    ``state = 'missing'``, and a dead path in a differently-named folder would
    otherwise manufacture a disagreement and veto a re-filing that every live
    copy agrees on. A model with *no* present copy - every location on a drive
    that is not plugged in - still falls back to the paths it has, because this
    runs once and skipping it there would mislabel that drive permanently.

    Runs exactly once per hub (see :data:`CURRENT_DATA_VERSION`), because
    ``file_kind`` is owner-correctable and a backfill that re-ran would undo the
    correction on the next restart.

    Args:
        conn: An open hub connection, inside the caller's transaction.
        kinds: The stored ``file_kind`` values eligible for re-filing.
        only_role: When set, re-file only rows whose folder names this role.

    Returns:
        How many rows were re-filed.
    """
    # Indexed positionally rather than by name: this runs from
    # `apply_migrations`, which a test may hand a bare `sqlite3.connect` with no
    # `row_factory` set.
    rows = conn.execute(
        "SELECT m.id, f.path, mf.relpath, mf.state "
        "FROM model m "
        "JOIN model_file mf ON mf.model_id = m.id "
        "JOIN model_folder f ON f.id = mf.model_folder_id "
        f"WHERE m.file_kind IN ({', '.join('?' * len(kinds))})",
        kinds,
    ).fetchall()

    # Gathered per state so the present copies can be preferred whole. Taking
    # the union and then dropping tombstones would be the same thing written
    # so that a later reader cannot see the rule.
    live_roles: dict[int, set] = {}
    any_roles: dict[int, set] = {}
    for model_id, folder_path, relpath, state in rows:
        role = role_from_folder(f"{folder_path}/{relpath}")
        any_roles.setdefault(model_id, set()).add(role)
        if state == _BACKFILL_LIVE_STATE:
            live_roles.setdefault(model_id, set()).add(role)

    roles_by_model = {
        model_id: live_roles.get(model_id) or roles
        for model_id, roles in any_roles.items()
    }

    refiled = 0
    for model_id, roles in roles_by_model.items():
        if len(roles) != 1:
            continue
        (role,) = roles
        if role is None or (only_role is not None and role != only_role):
            continue
        # A checkpoint in `unet/` already says what its folder says.
        refiled += conn.execute(
            "UPDATE model SET file_kind = ? WHERE id = ? AND file_kind <> ?",
            (role, model_id, role),
        ).rowcount
    if refiled:
        logger.info(
            "Re-filed %d model rows from the role folder they sit in; they were "
            "registered before that folder named a kind.",
            refiled,
        )
    return refiled


def _refile_by_tensors(
    conn: sqlite3.Connection,
    file_kind: str,
    has_markers: Callable[[dict], bool],
    kinds: tuple[str, ...] = (FILE_CHECKPOINT, FILE_UNKNOWN),
) -> int:
    """Re-file as *file_kind* the ``checkpoint`` and ``unknown`` rows whose
    tensors *has_markers* recognises: a ControlNet's
    (:func:`has_controlnet_markers`), a VAE's (:func:`has_vae_markers`) or a
    text encoder's (:func:`has_text_encoder_markers`).

    Unlike :func:`_backfill_component_roles` this reads bytes: one
    ``.safetensors`` header per row, off its first present copy. A row with no
    present copy, or one whose header will not read, keeps its kind. A scan
    never rewrites ``file_kind``, so without this a ControlNet shelved under
    ``diffusion_models/`` stays a checkpoint wherever it is moved to, a VAE
    downloaded into a flat folder stays ``unknown``, and the ComfyUI-PixlStash
    loader for either is never swapped in for it.

    Runs exactly once per hub (see :data:`CURRENT_DATA_VERSION`).

    Args:
        conn: An open hub connection, inside the caller's transaction.

    Returns:
        How many rows were re-filed.
    """
    rows = conn.execute(
        "SELECT m.id, f.path, mf.relpath FROM model m "
        "JOIN model_file mf ON mf.model_id = m.id "
        "JOIN model_folder f ON f.id = mf.model_folder_id "
        f"WHERE m.file_kind IN ({', '.join('?' * len(kinds))}) AND mf.state = ? "
        "AND lower(mf.relpath) LIKE '%.safetensors' "
        "ORDER BY m.id, f.path, mf.relpath",
        (*kinds, _BACKFILL_LIVE_STATE),
    ).fetchall()
    first_copy: dict[int, str] = {}
    for model_id, folder_path, relpath in rows:
        first_copy.setdefault(model_id, f"{folder_path}/{relpath}")

    refiled = 0
    for model_id, path in first_copy.items():
        header = read_safetensors_header(path)
        if header is None or not has_markers(header):
            continue
        refiled += conn.execute(
            "UPDATE model SET file_kind = ? WHERE id = ?",
            (file_kind, model_id),
        ).rowcount
    if refiled:
        logger.info(
            "Re-filed %d model rows as %s from their tensors; they were "
            "registered before a %s was told by them.",
            refiled,
            file_kind,
            file_kind,
        )
    return refiled


class HubSchemaTooNewError(RuntimeError):
    """The hub file was written by a newer PixlStash than this build.

    Raised instead of migrating downward or opening it anyway: a newer hub may
    hold columns and rows this build would silently drop on write.
    """


def read_schema_version(conn: sqlite3.Connection) -> int:
    """Return the hub's schema version, or 0 for a hub that has no tables yet."""
    conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
    row = conn.execute("SELECT version FROM schema_version").fetchone()
    return int(row[0]) if row else 0


def _drop_blank_recipe_assets(conn: sqlite3.Connection) -> int:
    """Delete the asset rows that name no model at all (#1416).

    A shelf loader's widget is blank until its Browse button is clicked, and
    the PixlStash CLIP loader's second encoder is blank on every SD and SDXL
    graph. ``workflow_hash`` used to keep that blank as a topology asset, so
    each one filed a ``workflow_recipe_asset`` row with an empty
    ``normalized_filename``. It now keeps only a digest, but the rows already
    written are unreachable: ``_model_ghost_names`` routes a ``*_sha256``
    widget to the digest branch, where an empty value is not a digest and so is
    never a ghost, so "forget model names not on the shelf" cannot clear them.

    Deleting one loses nothing -- an empty name identifies nobody and resolves
    to no shelf row -- and no hash moves and no stored document is rewritten,
    exactly as forgetting a name does not. The ``asset:e3b0c442...`` reference
    in the document stays, which is the same shape a forgotten name leaves.

    Runs exactly once per hub (see :data:`CURRENT_DATA_VERSION`).

    Args:
        conn: An open hub connection, inside the caller's transaction.

    Returns:
        How many rows were deleted.
    """
    deleted = conn.execute(
        "DELETE FROM workflow_recipe_asset WHERE normalized_filename = ''"
    ).rowcount
    if deleted:
        logger.info(
            "Hub data v2: dropped %d recipe asset row(s) naming no model.", deleted
        )
    return deleted


def _backfill_base_model_canonical(conn: sqlite3.Connection) -> int:
    """Identify the rows already on the shelf whose stored base model folds.

    From the stored ``base_model`` alone, and **only an exact fold of it**
    (``declared``), so it reads no file and parses no header. Nothing weaker is
    written here, because a stored answer stops the scanner re-reading the
    header, and the header can carry better evidence than the columns do
    (``modelspec.architecture``, ``ss_sd_model_name``): a filename or fuzzy
    guess written now would never be checked against it. Every row this leaves
    NULL is identified from all of its evidence on its next scan, which re-reads
    the header - never the bytes - of each row whose source is still NULL.

    Only rows with no source are touched, so a hub that ran a scan first loses
    nothing to this. Runs exactly once per hub (see
    :data:`CURRENT_DATA_VERSION`).

    Args:
        conn: An open hub connection, inside the caller's transaction.

    Returns:
        How many rows were identified.
    """
    rows = conn.execute(
        "SELECT id, base_model FROM model "
        "WHERE base_model_source IS NULL AND base_model IS NOT NULL"
    ).fetchall()
    updates = []
    for model_id, base_model in rows:
        canonical, source = identify([base_model], [])
        if source == SOURCE_DECLARED:
            updates.append((canonical, source, model_id))
    conn.executemany(
        "UPDATE model SET base_model_canonical = ?, base_model_source = ? WHERE id = ?",
        updates,
    )
    if updates:
        logger.info(
            "Hub data v3: identified the base model of %d of %d shelf row(s).",
            len(updates),
            len(rows),
        )
    return len(updates)


def _reidentify_filename_guesses(conn: sqlite3.Connection) -> int:
    """Re-read a filename identification the token-run matcher answers differently.

    A filename now matches across tokens (#1959): ``qwen_image_edit_2511`` is
    Qwen-Image-Edit, not the ``qwen`` it starts with. A row identified from a
    filename keeps that answer for good, the scanner replacing only a source it
    outranks, so the new answer is written here. Only where the row's own
    filename now folds exactly (``filename``) to another label: the matcher
    only gained runs, so that answer is what a scan would give, and a row whose
    own name says nothing was answered from kohya's ``ss_sd_model_name`` and is
    left alone. Written, not cleared, so an offline file keeps an answer.
    ``user`` and ``declared`` rows are never touched.

    Runs once per hub at data step 22, and again at 26 and 28 for names that
    joined the table (see :data:`CURRENT_DATA_VERSION`).

    Args:
        conn: An open hub connection, inside the caller's transaction.

    Returns:
        How many rows were re-identified.
    """
    rows = conn.execute(
        "SELECT id, filename, base_model_canonical FROM model "
        "WHERE base_model_source IN (?, ?) AND filename IS NOT NULL",
        (SOURCE_FILENAME, SOURCE_FILENAME_FUZZY),
    ).fetchall()
    updates = []
    for model_id, filename, canonical in rows:
        label, source = identify([], [filename])
        if source == SOURCE_FILENAME and label != canonical:
            updates.append((label, source, model_id))
    conn.executemany(
        "UPDATE model SET base_model_canonical = ?, base_model_source = ? WHERE id = ?",
        updates,
    )
    if updates:
        logger.info(
            "Hub data: re-identified %d of %d filename-identified shelf row(s).",
            len(updates),
            len(rows),
        )
    return len(updates)


def _reidentify_declared_names(conn: sqlite3.Connection) -> int:
    """Re-read the stored base model names the matcher now answers differently.

    Three kinds of row keep an answer no scan replaces:

    * ``declared_fuzzy``: a near miss was once taken across version numbers,
      so Qwen-Image 2 stood as Qwen-Image. The stored ``base_model`` is asked
      again. Where it says nothing now, both columns go back to NULL and the
      next scan re-reads the header, which may name the base another way.
    * ``filename`` and ``filename_fuzzy`` beside a stored ``base_model`` that
      names another version: that name now overrules the filename, so both
      columns go back to NULL too.
    * ``civitai`` with no canonical name: the label was kept, and the table has
      since learned some of Civitai's names.

    Every other source is left alone, ``user`` above all.

    Runs once per hub at data step 28 (see :data:`CURRENT_DATA_VERSION`).

    Args:
        conn: An open hub connection, inside the caller's transaction.

    Returns:
        How many rows changed.
    """
    rows = conn.execute(
        "SELECT id, base_model, base_model_canonical, base_model_source FROM model "
        "WHERE base_model_source = ? "
        "OR (base_model_source IN (?, ?) AND base_model IS NOT NULL) "
        "OR (base_model_source = ? AND base_model_canonical IS NULL)",
        (
            SOURCE_DECLARED_FUZZY,
            SOURCE_FILENAME,
            SOURCE_FILENAME_FUZZY,
            SOURCE_CIVITAI,
        ),
    ).fetchall()
    updates = []
    for model_id, base_model, canonical, source in rows:
        if source == SOURCE_CIVITAI:
            answer = (fold(base_model), source)
        elif source == SOURCE_DECLARED_FUZZY:
            answer = identify([base_model], [])
        elif names_other_version(base_model):
            answer = (None, None)
        else:
            continue
        if answer != (canonical, source):
            updates.append((*answer, model_id))
    conn.executemany(
        "UPDATE model SET base_model_canonical = ?, base_model_source = ? WHERE id = ?",
        updates,
    )
    if updates:
        logger.info(
            "Hub data: re-read the declared base model of %d of %d shelf row(s).",
            len(updates),
            len(rows),
        )
    return len(updates)


def _has_old_cores(conn: sqlite3.Connection, rule: str = "v1") -> bool:
    """Whether a filed topology's core is cached under core rule *rule*.

    Data step 8's trigger beyond the version (step 10's with ``"v2"``, step
    13's with ``"v3"``, step 15's with ``"v4"``): an older build sharing this hub writes them. Spelled out rather than imported
    (`hub.workflow_cards` imports this module through `hub.db`).
    """
    return (
        conn.execute(
            "SELECT 1 FROM workflow_topology_core c WHERE c.core_version LIKE "
            "? AND EXISTS (SELECT 1 FROM workflow_variant v "
            "WHERE v.topology_hash = c.topology_hash) LIMIT 1",
            (f"{rule}-loras-%",),
        ).fetchone()
        is not None
    )


def apply_migrations(conn: sqlite3.Connection) -> int:
    """Bring *conn* up to :data:`CURRENT_SCHEMA_VERSION` and return that version.

    Each step runs in its own transaction together with the ``schema_version``
    write, so an interrupted upgrade leaves the hub on the last fully-applied
    version rather than half-way through one.

    Upgrading a hub that already existed is announced to the desktop shell
    (:class:`~pixlstash.upgrade_notice.UpgradeNotice`), so a long backfill is
    not stopped as a start that hangs. Creating a new hub is not announced.

    Raises:
        HubSchemaTooNewError: The file is newer than this build understands.
    """
    with UpgradeNotice("the hub database") as notice:
        return _apply_migrations(conn, notice)


def _apply_migrations(conn: sqlite3.Connection, notice: UpgradeNotice) -> int:
    version = read_schema_version(conn)
    existed = version > 0
    if version > CURRENT_SCHEMA_VERSION:
        raise HubSchemaTooNewError(
            f"Hub schema version {version} is newer than this PixlStash build "
            f"understands (version {CURRENT_SCHEMA_VERSION}). Upgrade PixlStash, "
            "or point it at a different hub file."
        )

    for target_version, statements in SCHEMA_MIGRATIONS:
        if target_version <= version:
            continue
        if existed:
            notice.start()
        logger.info("Upgrading hub schema to version %d", target_version)
        try:
            with conn:
                # Take the write lock before reading the schema. _apply_v2 asks
                # PRAGMA table_info what exists and then ALTERs what does not,
                # and under sqlite3's default DEFERRED transaction two processes
                # opening the same hub can both read "column absent" and both
                # try to add it. The loser fails with "duplicate column name"
                # and the hub stays on the old version.
                conn.execute("BEGIN IMMEDIATE")
                if target_version == 2:
                    _apply_v2(conn)
                for statement in statements:
                    conn.execute(statement)
                conn.execute("DELETE FROM schema_version")
                conn.execute(
                    "INSERT INTO schema_version (version) VALUES (?)",
                    (target_version,),
                )
        except sqlite3.Error as exc:
            logger.error(
                "Hub schema upgrade to version %d failed, hub stays on version %d: %s",
                target_version,
                version,
                exc,
            )
            raise
        version = target_version

    # Version 2 is still unreleased and existed in earlier feature-lane builds.
    # Re-run its guarded shape reconciliation so those developer hubs receive
    # newly added v2 tables without pretending a released v3 exists.
    #
    # BEGIN IMMEDIATE for the same reason the versioned path takes it: this is
    # the same read-then-ALTER logic, so a server and a `pixlstash libraries`
    # CLI opening a pre-model-shelf v2 hub at once can both read "column
    # absent" and both try to add it. Without the lock the loser raises
    # OperationalError out of HubDatabase.__init__, uncaught.
    if version >= 2:
        try:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                _apply_v2(conn)
        except sqlite3.Error as exc:
            logger.error(
                "Hub v2 shape reconciliation failed, hub stays on version %d: %s",
                version,
                exc,
            )
            raise

    # Data backfills, after the shape is settled and each applied exactly once.
    # BEGIN IMMEDIATE and the version write share the transaction for the same
    # reason the schema steps do: an interrupted backfill must leave the counter
    # where it was, so the next open retries it rather than skipping it.
    data_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if (
        data_version < CURRENT_DATA_VERSION
        or _has_old_cores(conn)
        or _has_old_cores(conn, "v2")
        or _has_old_cores(conn, "v3")
        or _has_old_cores(conn, "v4")
    ):
        if existed:
            notice.start()
        try:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                # Again, under the write lock: a second process may have run
                # the steps between the read above and here.
                data_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
                if data_version < 1:
                    _backfill_component_roles(conn)
                if data_version < 2:
                    _drop_blank_recipe_assets(conn)
                if data_version < 3:
                    _backfill_base_model_canonical(conn)
                if data_version < 4:
                    # `unet/` and `diffusion_models/` started naming
                    # `checkpoint` (#1607). Only `unknown` rows in those
                    # folders: an `unknown` left in `vae/` after pass 1 is an
                    # owner's correction, and so is any other kind.
                    _backfill_component_roles(
                        conn, (FILE_UNKNOWN,), only_role=FILE_CHECKPOINT
                    )
                if data_version < 5:
                    # The cut-over (#1623): the owner's card state onto
                    # workflows. Imported here, not at the top: the converter
                    # reads the card modules, which import `hub.db`, which
                    # imports this one, and it runs once per hub.
                    from pixlstash.hub.workflow_group_convert import (
                        convert_card_state,
                    )

                    convert_card_state(conn)
                if data_version < 6:
                    # Workflows are automatic: the groups merge, split and
                    # the cut-over's stacks made go back, their owner state
                    # carried to the automatic workflow holding most of each.
                    from pixlstash.hub.workflow_group_convert import (
                        dissolve_manual_groups,
                    )

                    dissolve_manual_groups(conn)
                if data_version < 7:
                    # Manual workflows: every stored workflow file becomes one,
                    # read once here, never again at runtime.
                    from pixlstash.hub.workflow_group_convert import (
                        adopt_workflow_files,
                    )
                    from pixlstash.services.workflow_inbox import workflow_user_dir

                    adopt_workflow_files(conn, workflow_user_dir())
                if data_version < 8 or _has_old_cores(conn):
                    # Core rule v2: every topology re-derived here, so no
                    # card is pending, and its workflow's state carried. Not
                    # only once: an older build opening this shared hub (a
                    # second checkout) writes v1 rows again, and state its
                    # owner edits there lands on their v1 ids.
                    from pixlstash.hub.workflow_group_convert import rederive_cores

                    rederive_cores(conn, include_uncached=data_version < 8)
                if data_version < 9:
                    # Built-ins made workflows before their origin row carried
                    # the content hash: without it an inbox drop stores the
                    # same content a second time.
                    from pixlstash.hub.workflow_group_convert import (
                        hash_builtin_origins,
                    )

                    hash_builtin_origins(conn)
                if data_version < 10 or _has_old_cores(conn, "v2"):
                    # Core rule v3 (#1719): v2 workflows split only by
                    # primitives, previews and model patches merge, their
                    # state carried. Re-run for v2 rows an older build writes.
                    from pixlstash.hub.workflow_group_convert import (
                        rederive_cores_from,
                    )

                    rederive_cores_from(conn, "v2")
                if data_version < 11:
                    # "+ N References" counts pictures, not ReferenceLatent
                    # nodes: a cached count is re-derived by the variant
                    # finder, which picks up a NULL `traits`.
                    conn.execute(
                        "UPDATE workflow_topology_core SET traits = NULL "
                        "WHERE traits LIKE '%references:%'"
                    )
                if data_version < 12:
                    # Workflow versions: every manual workflow's document is
                    # its version 1. After step 7, which makes manual
                    # workflows of the old files. Imported here: it imports
                    # hub.db, which imports this module.
                    from pixlstash.hub.workflow_versions import backfill_first_versions

                    backfill_first_versions(conn)
                if data_version < 13 or _has_old_cores(conn, "v3"):
                    # Core rule v4: v3 workflows split only by filing wires,
                    # seed nodes, model patches, a likeness gate, an
                    # intermediate save or the loader's spelling merge, their
                    # state carried. Re-run for v3 rows an older build writes.
                    from pixlstash.hub.workflow_group_convert import (
                        rederive_cores_from,
                    )

                    rederive_cores_from(conn, "v3")
                if data_version < 15 or _has_old_cores(conn, "v4"):
                    # Core rule v5: v4 workflows split only by a typed
                    # negative prompt against a zeroed one merge, their state
                    # carried. Every v4 row is rewritten, so its stages are
                    # read again too (an intermediate save became one while
                    # hubs were on v4, which was data version 14's whole job).
                    from pixlstash.hub.workflow_group_convert import (
                        rederive_cores_from,
                    )

                    rederive_cores_from(conn, "v4")
                if data_version < 16:
                    # `controlnet/` started naming `controlnet`, so the
                    # ComfyUI-PixlStash ControlNet Loader can fetch one by
                    # digest. Its files were `checkpoint` (an SDXL or SD3.5
                    # one clears the threshold) or `unknown`, as pass 1 found
                    # VAEs and text encoders.
                    _backfill_component_roles(conn, only_role=FILE_CONTROLNET)
                if data_version < 17:
                    # A ControlNet is told by its tensors too, wherever it
                    # sits: one under `diffusion_models/` was a `checkpoint`.
                    _refile_by_tensors(conn, FILE_CONTROLNET, has_controlnet_markers)
                if data_version < 18:
                    # `upscale_models/` started naming `upscaler`, so the
                    # ComfyUI-PixlStash Upscale Model Loader can fetch one by
                    # digest. Only its `.safetensors` were shelved, as
                    # `unknown`; the `.pth` ones arrive with the next scan.
                    _backfill_component_roles(conn, only_role=FILE_UPSCALER)
                if data_version < 19:
                    # A VAE is told by its tensors too: one downloaded into a
                    # flat folder was `unknown`, so no run loaded it. Only
                    # `unknown`: a VAE could be a `checkpoint` only by a folder
                    # or by the owner, and the owner's word stands.
                    _refile_by_tensors(conn, FILE_VAE, has_vae_markers, (FILE_UNKNOWN,))
                if data_version < 20:
                    # SeedVR2 is an upscaler (#1939): a graph running it has
                    # the upscale stage, and one sampling nothing else is an
                    # upscale workflow. The variant finder re-reads a NULL
                    # `specials`, and the type with it, as for step 11.
                    conn.execute(
                        "UPDATE workflow_topology_core SET specials = NULL "
                        "WHERE topology_hash IN ("
                        "SELECT r.topology_hash FROM workflow_recipe r "
                        "JOIN workflow_recipe_graph g "
                        "ON g.structural_hash = r.structural_hash "
                        "WHERE g.document LIKE '%SeedVR2%' "
                        "UNION SELECT v.topology_hash FROM workflow_variant v "
                        "JOIN workflow_recipe_graph g "
                        "ON g.structural_hash = v.structural_hash "
                        "WHERE g.document LIKE '%SeedVR2%')"
                    )
                if data_version < 21:
                    # A text encoder is told by its token table too: a T5 or a
                    # Qwen downloaded into a flat folder cleared the parameter
                    # count and was a `checkpoint`, so no graph could load it
                    # as an encoder. A CLIP there was `unknown`. Unlike
                    # step 19 this takes `checkpoint` rows too, since that is
                    # what the bug stored; an owner setting a T5 to
                    # `checkpoint` by hand is not a correction worth keeping.
                    _refile_by_tensors(
                        conn, FILE_TEXT_ENCODER, has_text_encoder_markers
                    )
                if data_version < 22:
                    # A filename matches across tokens (#1959), so a row it
                    # identified may now read as another base model.
                    _reidentify_filename_guesses(conn)
                if data_version < 23:
                    # A vision-language encoder saved whole (Qwen 3.5) nests
                    # its token table under `model.language_model.` (#2008),
                    # which step 21 did not know when it ran, so it is still
                    # a `checkpoint`. Step 21 again, with the wider rule and
                    # the same reasoning about an owner's `checkpoint`.
                    _refile_by_tensors(
                        conn, FILE_TEXT_ENCODER, has_text_encoder_markers
                    )
                if data_version < 24:
                    # Wan's VAE layout, which the Qwen Image VAEs share,
                    # names its first convolutions `conv1`, which step 19
                    # did not know, so one downloaded into a flat folder is
                    # still `unknown` and no run loads it off the shelf.
                    # Step 19 again, with the wider rule.
                    _refile_by_tensors(conn, FILE_VAE, has_vae_markers, (FILE_UNKNOWN,))
                if data_version < 25:
                    # MiniMax H3's video VAE decodes with a transformer, which
                    # no VAE layout knew, and at 2.6B parameters a flat-folder
                    # copy was a `checkpoint`, so no run loaded it off the
                    # shelf. Its layout only, so, as in step 21, `checkpoint`
                    # rows too: that is what the bug stored.
                    _refile_by_tensors(
                        conn,
                        FILE_VAE,
                        lambda header: VIT_DECODER_VAE_LAYOUT <= set(header),
                    )
                if data_version < 26:
                    # MiniMax H3 Image joined the base models, and its files
                    # (`minimax_h3_image_*`) were filename guesses of MiniMax
                    # H3, the video model, so a sheet offered it video LoRAs.
                    _reidentify_filename_guesses(conn)
                if data_version < 27:
                    # The upscale stage leaves out a resize of the input and
                    # one fitting the result to a picture, so a cached stage
                    # may be one of those. The stage only lost nodes, so only
                    # a row naming it can change. The variant finder re-reads
                    # a NULL `specials`, as for step 20.
                    conn.execute(
                        "UPDATE workflow_topology_core SET specials = NULL "
                        "WHERE specials LIKE '%upscale%'"
                    )
                if data_version < 28:
                    # A near miss was taken across version numbers, and the
                    # table did not know names such as `Wan Video 2.7`, whose
                    # files were filename guesses of Wan 2.2.
                    _reidentify_declared_names(conn)
                    _reidentify_filename_guesses(conn)
                if data_version < CURRENT_DATA_VERSION:
                    # No placeholder: PRAGMA takes no parameters, and the value
                    # is this module's own constant, nothing from outside.
                    conn.execute(f"PRAGMA user_version = {CURRENT_DATA_VERSION:d}")
        except sqlite3.Error as exc:
            logger.error(
                "Hub data backfill to version %d failed, hub stays on data "
                "version %d: %s",
                CURRENT_DATA_VERSION,
                data_version,
                exc,
            )
            raise

    return version
