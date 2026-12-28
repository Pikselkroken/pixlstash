"""The model shelf's API: adapters, checkpoints, what uses them, and the five verbs.

Two route blocks, one table. ``/adapters`` and ``/checkpoints`` converge on the
same ``model`` query filtered by ``file_kind``; the blocks stay separate only
because their **addressing** differs. An adapter always carries a sha256 (the
hub's ``CHECK (file_kind <> 'adapter' OR sha256 IS NOT NULL)`` makes that an
invariant, not a hope), so it is addressable as ``/adapters/{sha256}``. A
checkpoint may be 24 GB and registers instantly with ``sha256`` NULL, so until
``MissingCheckpointHashFinder`` has read it there is no hash to address it by -
hence a list route and no by-hash detail route on that side. Every row carries
its hub ``model.id`` for that reason: it is AUTOINCREMENT, never recycled, and it
is the only identifier an unhashed checkpoint has.

**One route on this block serves bytes rather than rows.**
``GET /adapters/{sha256}/file`` streams the adapter itself, so a generator on
another machine can *use* what this one catalogues - the locations the detail
route returns are this host's paths and mean nothing over there. It is the only
shelf read off the ``OWNER_ONLY`` tier: raw bytes out of a registered model
folder is the ``.../runs/{run_name}/samples/{filename}`` authority class, so it
carries the §16.3 locality tier. It still takes no path of its own.

**``unknown`` is never rendered as a checkpoint.** ``file_kind='unknown'`` is a
first-class stored value (a marker-free file too small to be a base model is most
likely an adapter format we have not met yet), and it appears in neither list by
default. It surfaces on the *adapters* block under an explicit
``?file_kind=unknown``, because an unknown is hashed on sight by the scanner and
is therefore hash-addressable exactly as an adapter is. ``/checkpoints`` never
returns one.

**Nor is a support file.** ``vae`` and ``text_encoder`` are the two kinds a
generation graph loads *beside* a checkpoint, and they reach the same block the
same way (``?file_kind=vae``). Before they existed the classifier had only tensor
markers and a parameter count to go on, and neither can see a support file: a
VAE and a CLIP sit below the checkpoint threshold and were stored as ``unknown``,
a T5-class encoder sits above it and was stored as ``checkpoint``. So
``/checkpoints`` was answering "what base models do I have" with a list mostly
made of text encoders, and *"which of these can I delete"* had no answer at all.

**Folding happens on the way out, not in the database.** Every row carries
``base_model_folded`` beside its raw ``base_model``. That is where the fold
belongs: ``base_model`` is free text by rule, and the shelf sorts, filters,
groups and builds its facets **client-side** (one request per selected block,
concatenated - see ``useModelShelfStore``), so a canonical column or a SQLite
collation would fold the one path the shelf does not use and leave the other
four unfolded. One computed field serves all of them, costs a dict lookup per
row, and needs no migration.

**A null ``base_model`` is a bulk state, not an edge case.** Measured against 91
real adapters, 37 % carry no title, no base model and no trigger word at all. So
``base_model`` is serialised as ``null`` rather than coerced to a string, is never
a reason to drop a row from the list, and is selectable through the filter as the
explicit sentinel ``base_model=UNASSIGNED``.

The queries themselves live in
:mod:`pixlstash.services.model_shelf_service`, including the hub/vault seam the
``character_id`` / ``set_id`` filter has to cross. Locations and attachments each
arrive in a single whole-page query, and B7's sorting went into that same one
SELECT: ``member_count`` / ``total_size`` / ``newest_member_at`` for a stack and
the newest ``file_mtime`` across a model's present copies are joined in, never
looked up per row.

**The five verbs sit on two routes, not five.** Assign is
``PUT /adapters/{sha256}/attachments`` and writes the vault. Rename, Set base
model and Set kind write one curated hub column each and differ in nothing else,
so they share ``PATCH /models``, which writes only the fields the body actually
carries. Forget is ``POST /models/forget`` and is the one that destroys
curation, so it is the one with a confirmation in front of it - and it is gated
on the row's *state* (no ``present`` and no ``unreachable`` copy), never on how
many rows were selected. There is **no undo** and no operation-log half for any
of this: ruled 2026-08-09, reaffirmed 2026-08-10.

All four id-taking verbs address rows by hub ``model.id`` rather than by hash,
because a 24 GB checkpoint is listable long before it is hashed and would
otherwise be the one row on the shelf that cannot be corrected.

**One route on this block drives the host's desktop rather than its disk.**
``POST /models/{model_id}/open-location`` shows a model's folder in the file
manager of the machine PixlStash runs on, which is the same host-shell authority
as ``POST /pictures/{id}/open-location`` and carries the same red-line tier
(``LOOPBACK_OWNER_ONLY``, §16.3.1): loopback only, and ``allow_remote_host_ops``
cannot loosen it. It is a *sixth* verb next to the five below, not one of them -
it changes nothing at all, which is why it needs no confirmation.

Authorization is declared, never inline: every route here but the download and
the open is ``OWNER_ONLY`` in ``pixlstash/authz/registry.py`` (the download is
``LOCAL_OWNER_ONLY`` and the open is ``LOOPBACK_OWNER_ONLY``, both above), and
all of them take the **default** library pin (``library_independent`` is left at
``False``, so the pin runs before the policy branch). See
``docs/backend_architecture.md`` §16.1.
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from typing import Annotated, BinaryIO, Iterator, Literal, Optional

from fastapi import APIRouter, Body, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from pixlstash.db_models.adapter_attachment import ENTITY_CHARACTER, ENTITY_SET
from pixlstash.pixl_logging import get_logger
from pixlstash.routes._helpers import content_disposition, shelf_slot
from pixlstash.services.comfyui_service import probe_comfyui
from pixlstash.services.model_kind_suggestions import (
    REFILEABLE_KINDS,
    KindSuggestion,
    kind_suggestions,
)
from pixlstash.services.model_shelf_service import (
    CURATABLE_CAPABILITIES,
    CURATABLE_FIELDS,
    MAX_MODELS_PER_EDIT,
    DEFAULT_DIRECTION,
    DEFAULT_SORT,
    ENTITY_TYPES,
    FILE_KINDS,
    UnknownAttachmentEntityError,
    attached_hashes,
    effective_trigger_words,
    fetch_attachments,
    fetch_capabilities,
    fetch_character_names,
    fetch_companions,
    fetch_distinct_base_models,
    fetch_locations,
    fetch_model_by_hash,
    fetch_models,
    fetch_picture_counts,
    fetch_workflow_sets,
    fill_base_models_online,
    forget_models,
    base_model_family,
    hidden_model_ids,
    replace_attachments,
    served_family,
    set_models_hidden,
    shelf_uuid,
    update_models,
)
from pixlstash.services.model_workflow_sets import (
    MAX_SET_NAME_LENGTH,
    WorkflowSetNotFoundError,
    WorkflowSetRefusedError,
    add_members,
    attach_hand_made,
    create_set,
    delete_set,
    hidden_set_keys,
    mark_seen,
    merge_sets,
    remove_members,
    rename_set,
    set_declines,
    set_sets_hidden,
)
from pixlstash.services.workflow_templates import (
    attach_template_offers,
    template_rows,
)
from pixlstash.services.workflow_set_verdicts import (
    fetch_model_marks,
    fetch_set_checks,
    write_member_verdict,
    write_set_verdict,
)
from pixlstash.utils.adapter_header import (
    FILE_ADAPTER,
    FILE_CHECKPOINT,
    FILE_CONTROLNET,
    FILE_ENGINE,
    FILE_TEXT_ENCODER,
    FILE_UNKNOWN,
    FILE_UPSCALER,
    FILE_VAE,
)
from pixlstash.utils.host_open import show_in_file_manager
from pixlstash.utils.image_processing.image_utils import ImageUtils
from pixlstash.utils.known_base_models import (
    SOURCE_CIVITAI,
    SOURCE_DECLARED,
    SOURCE_FILENAME,
    SOURCE_USER,
    completions,
    family_label,
    family_named,
    fold,
    model_tile,
    tile_canonical,
)
from pixlstash.utils.model_utils import canonical_quant, derive_model_name
from pixlstash.utils.path_utils import open_unchanged, path_is_within

logger = get_logger(__name__)

# What ``GET /adapters`` will serve. ``checkpoint`` is deliberately absent: it has
# its own block because it is not addressable by hash, and folding it in here
# would be the "unknown renders as checkpoint" defect in the other direction.
#
# ``engine`` rides here rather than gaining a fourth route: PixlStash's own
# taggers and scorers are a *filter* over the same table, not a different shape,
# and this block already serves a kind that is not an adapter.
#
# ``vae`` and ``text_encoder`` ride here for the same reason plus one of their
# own: they are hashed by the scanner unless they are large, so they are
# hash-addressable exactly as an adapter and an ``unknown`` are, which is the
# property this block's routes are built on. They are emphatically NOT folded
# into ``/checkpoints`` - filing a text encoder as a base model is the defect
# this whole kind exists to end. ``controlnet`` likewise: a big one clears
# the checkpoint threshold, and its own kind is what makes it fetchable here.
# ``upscaler`` too, which the pack's Upscale Model Loader fetches by digest.
ADAPTER_BLOCK_FILE_KINDS = (
    FILE_ADAPTER,
    FILE_UNKNOWN,
    FILE_ENGINE,
    FILE_VAE,
    FILE_TEXT_ENCODER,
    FILE_CONTROLNET,
    FILE_UPSCALER,
)

# Constrained here rather than validated in the handler, so an unknown key is a
# 422 from FastAPI and never reaches the SQL builder. The values are the five
# ruled sort keys; keep them in step with ``model_shelf_service.SORT_KEYS``,
# which a test pins.
SortKey = Literal["added_at", "file_mtime", "name", "size", "base_model"]
SortDirection = Literal["asc", "desc"]


class ModelLocation(BaseModel):
    """Where one copy of a model sits, and whether it was there at the last scan."""

    model_config = ConfigDict(extra="allow")

    folder_id: int = Field(description="``model_folder.id`` this copy lives under.")
    folder_path: str = Field(description="The registered folder, as registered.")
    relpath: str = Field(description="Path of this copy relative to the folder.")
    state: str = Field(
        description=(
            "``present``, ``missing``, ``unreachable``, ``not_downloaded`` or "
            "``removed``. ``missing`` is a fact (the folder was readable and "
            "the file was not in it); ``unreachable`` is the absence of one (we "
            "could not look), and only ``missing`` is something a "
            "forget/cleanup action may act on. ``not_downloaded`` belongs to "
            "the folders PixlStash declares rather than scans: one of its own "
            "engines that nothing has needed yet, which is normal and not a "
            "fault. ``removed`` is a copy the owner deleted to keep one of "
            "several (``POST /model-files/merge``): the row outlives the file "
            "on purpose, so the record of which files were this model - and "
            "therefore what a recipe naming the removed one resolves to - "
            "survives the delete. No scan re-labels it."
        )
    )
    file_mtime: Optional[int] = Field(
        default=None,
        description="``st_mtime_ns`` of this copy at the last scan; null if never seen.",
    )


class ModelAttachment(BaseModel):
    """One character or set in **this library** that uses the model."""

    model_config = ConfigDict(extra="allow")

    entity_type: str = Field(description="``character`` or ``set``.")
    entity_id: int = Field(
        description="Row id in this library's vault. Meaningless in another library."
    )


class ModelAttachmentRequest(ModelAttachment):
    """One attachment as a *client* may send it.

    The response model above allows extra keys, so a future field does not
    break an old client reading it. A request is the other direction: an
    unrecognised key there is a typo or a client the server does not
    understand, and accepting it silently is how a misspelled ``entity_id``
    becomes a no-op the user reads as success.
    """

    model_config = ConfigDict(extra="forbid")


# Ceiling on one PUT's attachment list. Every element costs a ``session.get``
# inside a single ``DBPriority.IMMEDIATE`` vault transaction, which is the
# queue every other write is waiting behind, so an unbounded list is a stall
# any authenticated caller can trigger. 200 is far above the real shape of the
# data (one adapter used by a handful of characters or sets) and far below a
# list long enough to hold the write path.
MAX_ATTACHMENTS_PER_MODEL = 200


class ModelSetVerdictMark(BaseModel):
    """The owner's answer about one model in one workflow set, for its card."""

    combo_key: str = Field(description="The set: its sorted member ids.")
    names: list[str] = Field(
        description=(
            "The set's members in the shelf's names, base model first. A "
            "member no longer on the shelf is left out."
        )
    )
    verdict: Literal["problem", "not_problem"]


class ModelResponse(BaseModel):
    """One row of the shelf: what the file is, where its copies are, who uses it."""

    model_config = ConfigDict(extra="allow")

    id: int = Field(
        description=(
            "Hub ``model.id``. AUTOINCREMENT, so it is never reissued to a "
            "different file. This is the only identifier an unhashed checkpoint "
            "has, which is why it is on every row and not only on the ones a "
            "sha256 could address."
        )
    )
    sha256: Optional[str] = Field(
        default=None,
        description=(
            "Full-file SHA-256, the interop identity (Civitai lookup, the ComfyUI "
            "node). Null for a file MissingCheckpointHashFinder has not read "
            "yet, and for a row that never gets one: see `hash_pending`."
        ),
    )
    hash_pending: bool = Field(
        default=False,
        description=(
            "True while `sha256` is null and the hash worker still owes one. "
            "False beside a null `sha256` means the row never gets a hash: an "
            "engine, or an entry in a folder PixlStash declares rather than "
            "scans (a cached HuggingFace repo is a directory). Such a row "
            "cannot be kept by a workflow set, now or later."
        ),
    )
    file_kind: str = Field(
        description="``adapter``, ``checkpoint`` or ``unknown``. Owner-correctable."
    )
    kind: Optional[str] = Field(
        default=None,
        description=(
            "Adapter algorithm (``lora``, ``lokr``, …). Null for a checkpoint. "
            "For an engine it is the PRIMARY entry of `capabilities` - the one "
            "word to show where there is room for one."
        ),
    )
    capabilities: list[str] = Field(
        default_factory=list,
        description=(
            "Every PixlStash feature these weights serve, primary first: "
            "`captioner`, `tagger`, `detector`, `face`, `search`, `scorer`, "
            "`checkpoint`, `other`.\n\n"
            "A list because a model can genuinely serve several and filing it "
            "under one heading answers 'what breaks if I delete this' wrongly "
            " - Florence-2 both captions and detects, and the CLIP the embedder "
            "loads is both the search encoder and the aesthetic scorer's "
            "backbone. The shelf lists such a model under **each** feature.\n\n"
            "Empty for a scanned adapter or checkpoint: `kind` there is an "
            "adapter algorithm, which is not a capability. Only the engines "
            "PixlStash declares for itself carry these."
        ),
    )
    display_name: Optional[str] = None
    filename: Optional[str] = None
    base_model: Optional[str] = Field(
        default=None,
        description=(
            "What the trainer said this was trained against, verbatim. Null for "
            "the large minority of real adapters that record nothing - shown as "
            "'Not set', never dropped, and selectable with base_model=UNASSIGNED."
        ),
    )
    base_model_folded: Optional[str] = Field(
        default=None,
        description=(
            "The canonical label `base_model` folds to, or null when the string "
            "is one `known_base_models` does not recognise (which is not an "
            "error: it is stored and displayed verbatim either way).\n\n"
            "Computed per response rather than stored, because folding is a "
            "**display** concern and the column is free text by rule. Group, "
            "filter and facet on this so `sdxl_base_v1-0`, `SDXL`, `sdxl base` "
            "and `stable diffusion xl` land in one bucket rather than four; "
            "**show `base_model`**, because the raw spelling is what the file "
            "actually says."
        ),
    )
    base_model_canonical: Optional[str] = Field(
        default=None,
        description=(
            "The known base model this row was identified as, from what the "
            "file declares, from Civitai's by-hash answer or from its "
            "filename, or the fold of what a person typed. Stored, and what "
            "the shelf sorts and filters on. Null when nothing matched, when a "
            "person cleared the base model, or when Civitai named a base model "
            "PixlStash does not know."
        ),
    )
    base_model_source: Optional[str] = Field(
        default=None,
        description=(
            "Where `base_model_canonical` came from, strongest first: `user`, "
            "`declared` (the file's metadata names it exactly), `civitai` "
            "(Civitai's answer for this file's SHA-256, looked up when the "
            "owner asked, written into `base_model` too), `filename` (a "
            "filename token names it exactly), `declared_fuzzy` (a near-typo "
            "in the metadata), `filename_fuzzy` (an alias inside the "
            "filename). The last three are guesses and the shelf says so."
        ),
    )
    matched_name: Optional[str] = Field(
        default=None,
        description=(
            "For a checkpoint whose filename is simply the name of a known "
            "base model (`flux1-dev.safetensors`), that model's label, to show "
            "where the row has no name of its own. Never set for an adapter, "
            "whose base model is not its name, nor from a guessed base model."
        ),
    )
    mark: Optional[list[str]] = Field(
        default=None,
        description=(
            "The short name a workflow card's tile prints: for a release "
            '(`mark_band`) its name and version, `["Klein", "2"]`; for a '
            "fine-tune or LoRA the base's name over its own initials, "
            '`["SDXL", "JU9"]`. Null for a model of no known base model, which '
            "keeps the generated initials. Worked out by the server "
            "(`known_base_models.model_tile`) so every client draws the same."
        ),
    )
    mark_tab: Optional[str] = Field(
        default=None,
        description=(
            "The tile's tab: a role (`BASE`, `REFI`, `EDIT`, `RAW`, `HD`), or "
            "`⚡` for a few-step model followed by a speed LoRA's step count "
            "(`⚡4`). Null for no tab."
        ),
    )
    mark_colors: Optional[list[str]] = Field(
        default=None,
        description=(
            "The tile's colour, one `#rrggbb` stop or a gradient's two: the "
            "maker's, white text clearing 4:1 on each. Null keeps the hashed hue."
        ),
    )
    mark_icon: Optional[str] = Field(
        default=None,
        description=(
            "The glyph a release's tile wears: its maker's LobeHub icon "
            "(`flux`, `qwen`) or the owner's (`chroma`, `pony`, "
            "`illustrious`), or null. Never on a LoRA or fine-tune."
        ),
    )
    mark_letters: Optional[str] = Field(
        default=None,
        description=(
            "The letters a release with no glyph wears in its place (`Z`, "
            "`HI`, `Lu`), or null."
        ),
    )
    mark_band: bool = Field(
        default=False,
        description=(
            "Whether the tile is a release's: `mark` is then its name, printed "
            "across a band, and its version, printed beside the glyph."
        ),
    )
    family: Optional[str] = Field(
        default=None,
        description=(
            "The architecture family. From `base_model` when it folds to a "
            "known base (`sdxl`, `flux1`, ...), otherwise what the header's "
            "tensors show for a support file (`vae_4ch`, `vae_16ch`, `clip_l`, "
            "`clip_g`, `t5_xxl`, ...). Null when neither says. Never a group: "
            "one T5 serves several families."
        ),
    )
    base_model_family: Optional[str] = Field(
        default=None,
        description=(
            "The family of the base model this row was identified as "
            "(`base_model_canonical`, else `base_model`), **filename guesses "
            "included**, and never a support file's tensor family. For "
            "narrowing a list to what probably fits, such as the workflows a "
            "LoRA can run on; `family` is the one to state as fact. Null when "
            "no known base model is recorded."
        ),
    )
    base_model_family_label: Optional[str] = Field(
        default=None,
        description=(
            "What a person calls `base_model_family` (`Krea 2` for `krea2`), "
            "the value `GET /adapters?base_model_family=` narrows by."
        ),
    )
    quant: Optional[str] = Field(
        default=None,
        description=(
            "The precision the file was stored at, as one canonical id "
            "(`fp16`, `bf16`, `fp8_e4m3`, `int8`, `q4_k_m`, `mixed`), or null "
            "where nothing records it.\n\n"
            "**Two sources folded into one vocabulary.** The safetensors "
            "header - the dtype holding most of the parameters, weighted by "
            "parameter count - wherever there is one, because it is the only "
            "thing that knows what a file called `nvfp4_awq` is actually "
            "stored at; the filename postfix otherwise, which is the only "
            "source a `.gguf` has. The header spells a dtype (`f16`, "
            "`f8_e4m3`) and a filename spells a precision (`fp16`); this "
            "serves the folded id either way, so one screen cannot read `f16` "
            "where the next reads `FP16`.\n\n"
            "An id, not a label: `FP8 E4M3` is display copy and belongs in the "
            "client. A GGUF level is kept whole (`q4_k_m`), because the level "
            "is the name a person recognises."
        ),
    )
    weights_id: Optional[str] = Field(
        default=None,
        description=(
            "Hash of the tensor names and shapes without their dtypes: two "
            "rows sharing it are one model stored at different precisions. A "
            "repack that adds tensors gets a different one."
        ),
    )
    trigger_words: list[str] = Field(
        default_factory=list,
        description=(
            "What to type in a prompt to call this model up. The words the "
            "file's header or the owner recorded, most significant first; "
            "while nothing has been set, the name of the person it is "
            "attached to in the active library. `trigger_words_source` says "
            "which. Empty when there is neither, and when the owner said it "
            "needs none."
        ),
    )
    trigger_words_source: Optional[str] = Field(
        default=None,
        description=(
            "`recorded` when `trigger_words` came from the file or the owner, "
            "`character` when it is a person's name standing in for a word "
            "nobody recorded, null when the list is empty. A default is served "
            "rather than stored, so it follows a rename and a reassignment."
        ),
    )
    provenance: str = Field(
        description="``external`` for anything found on disk; ``trained`` for a run we ran."
    )
    training_run_id: Optional[int] = None
    training_step: Optional[int] = None
    param_count: Optional[int] = None
    file_size: Optional[int] = None
    hashed_at: Optional[str] = None
    stack_id: Optional[int] = None
    stack_position: Optional[int] = None
    run_key: Optional[str] = None
    added_at: Optional[str] = Field(
        default=None, description="``model.created_at`` - when the shelf first saw it."
    )
    newest_file_mtime: Optional[int] = Field(
        default=None,
        description=(
            "Newest ``st_mtime_ns`` across this model's **present** copies, which "
            "is what the `file_modified` sort orders on. Null when no copy is "
            "present, so the row sorts last in either direction."
        ),
    )
    member_count: Optional[int] = Field(
        default=None,
        description=(
            "How many models share this row's ``stack_id``. Null for a model "
            "that stands alone. Computed in the list query, not per row."
        ),
    )
    total_size: Optional[int] = Field(
        default=None,
        description=(
            "Sum of ``file_size`` over every member of this row's stack. This is "
            "what the shelf displays and what `size` sorts on for a stacked row, "
            "because the cover alone understates a six-step run by about six "
            "times, in the column the shelf exists to answer. Null when the row "
            "is not stacked; its own ``file_size`` is then both."
        ),
    )
    newest_member_at: Optional[str] = Field(
        default=None,
        description=(
            "Newest ``created_at`` across the stack's members: a stack's date is "
            "its newest member's, never its cover's. Null when not stacked."
        ),
    )
    icon_sha256: Optional[str] = Field(
        default=None,
        description=(
            "The model's authored mark, if it has one - fetch it from "
            "`GET /model-icons/{sha256}`. Null means no icon, which the client "
            "draws as a generated mark rather than as a blank cell. A hash "
            "rather than a URL so several rows sharing a logo are visibly the "
            "same object and the browser caches one response for all of them."
        ),
    )
    pictures_verified: int = Field(
        default=0,
        description=(
            "Pictures in the active library, Scrapheap excluded, whose workflow "
            "loaded this model by its sha256: that exact file."
        ),
    )
    pictures_by_filename: int = Field(
        default=0,
        description=(
            "Further pictures whose workflow names a file with this model's "
            "filename. Unverified: a file of that name, not necessarily this "
            "one. Never folded into `pictures_verified`, and a picture counted "
            "there is not counted here."
        ),
    )
    hidden: bool = Field(
        default=False,
        description=(
            "The ACTIVE library hides this model (`PUT /models/hidden`): its "
            "shelf leaves the row out unless asked for the hidden ones, and "
            "nothing that offers a model to pick offers this one. The answer "
            "is the library's, not the machine's, and it is still served so a "
            "recipe or a workflow that already uses the model can name it."
        ),
    )
    suggested_kind: Optional[str] = Field(
        default=None,
        description=(
            "The kind every recorded workflow that loads this model loads it "
            "as (`vae` or `text_encoder`), on a model the shelf files as a "
            "checkpoint or Unclassified. Null when no workflow loads it, when "
            "they disagree, or when they agree with the shelf. An offer only: "
            "nothing re-files the model until the owner does (#1962)."
        ),
    )
    suggested_by: int = Field(
        default=0,
        description="How many workflows load it as `suggested_kind`.",
    )
    suggested_fields: list[str] = Field(
        default_factory=list,
        description="The loader fields that name it (`clip_name`, `vae_name`).",
    )
    kind_decided: bool = Field(
        default=False,
        description=(
            "A person has decided what this file is: picked a kind, or said "
            "not to suggest one. While true, `suggested_kind` is not offered; "
            "it is still served so the shelf can offer to suggest again."
        ),
    )
    set_verdicts: list[ModelSetVerdictMark] = Field(
        default_factory=list,
        description=(
            'The owner\'s answers to "is this model a problem in this set", '
            "one per workflow set answered about (`PUT /models/workflow-sets/"
            "verdicts/{combo_key}/members/{model_id}`). The owner's word only, "
            "never PixlStash's check; empty when nobody has answered."
        ),
    )
    locations: list[ModelLocation] = Field(
        default_factory=list,
        description="Every registered copy. Empty means every copy was forgotten.",
    )
    attachments: list[ModelAttachment] = Field(
        default_factory=list,
        description=(
            "Characters and sets in the active library that use this model. "
            "Returned on the list as well as on the detail so the shelf never "
            "has to fetch them one row at a time."
        ),
    )


class AttachmentsResponse(BaseModel):
    """Body of ``PUT /adapters/{sha256}/attachments``."""

    model_config = ConfigDict(extra="allow")

    sha256: str
    attachments: list[ModelAttachment]


# Ceilings on one PATCH's trigger words. The dialog sends back what it was
# seeded with, and a file trained on tagged captions records its whole tag
# table - thousands of entries off a large dataset - so the bounds sit well
# above anything a person types. They exist to stop an unbounded body, not to
# say what a trigger word is.
MAX_TRIGGER_WORDS = 5000
MAX_TRIGGER_WORD_LENGTH = 500


class ModelEditRequest(BaseModel):
    """Body of ``PATCH /models``: the verbs that write a curated column.

    Every field is optional and **only the fields actually sent are written**,
    which is what lets one route carry Rename, Set base model, Set kind and Set
    trigger words without each of them blanking the others. A field sent
    explicitly as ``null`` IS written: clearing a wrong base model back to "not
    set" is a correction the owner is entitled to make.
    """

    model_config = ConfigDict(extra="forbid")

    ids: list[int] = Field(
        min_length=1,
        max_length=MAX_MODELS_PER_EDIT,
        description=(
            "The models to write, by hub `model.id`. Ids rather than hashes "
            "because a 24 GB checkpoint is listable before it has been hashed "
            "and would otherwise be the one row that cannot be corrected. At "
            f"most {MAX_MODELS_PER_EDIT} per call."
        ),
    )
    display_name: Optional[str] = Field(
        default=None,
        description=(
            "The name to show. **One id only**: a name is a fact about one "
            "file, and a bulk rename would give every selected row the same "
            "one. Null clears it, which puts the row back in the `Needs a "
            "name` queue and lets the shelf show a name derived from the "
            "filename instead."
        ),
    )
    base_model: Optional[str] = Field(
        default=None,
        description=(
            "Free text, and stored verbatim: an enum here would reject every "
            "base model released after this build. `known_base_models.fold` "
            "canonicalises a string for a caller that wants to group spellings "
            "of one base together, and `completions` seeds a picker, but "
            "**nothing folds what is stored** and the shelf's own sort and "
            "filters still read the raw column. Null clears it. Overwriting "
            "this in bulk is one of the shelf's two confirmations, because the "
            "values it replaces cannot be reconstructed."
        ),
    )
    kind: Optional[str] = Field(
        default=None,
        description=(
            "The adapter algorithm (`lora`, `lokr`, `loha`, `dora`, `oft`, …). "
            "Free text for the same reason `base_model` is: a trainer we have "
            "not met yet must be recordable rather than rejected."
        ),
    )
    file_kind: Optional[str] = Field(
        default=None,
        description=(
            "What the file IS: `adapter`, `checkpoint` or `unknown`. This is "
            "the correction `unknown` exists for. Never null, and never "
            "re-derived away by a later scan."
        ),
    )
    trigger_words: Optional[
        list[Annotated[str, Field(max_length=MAX_TRIGGER_WORD_LENGTH)]]
    ] = Field(
        default=None,
        max_length=MAX_TRIGGER_WORDS,
        description=(
            "What to type in a prompt to call the model up, most significant "
            "first. The complete list for every id sent. Blank entries and "
            "repeats are dropped.\n\n"
            "**`[]` and null are different answers.** `[]` says the model needs "
            "no trigger word, and it is stored: the row is served an empty "
            "list whoever it is attached to, and a later scan does not put the "
            "file's own tags back. Null puts the column back to *not set*, "
            "where a model attached to a person is served that person's name "
            "and the next scan may fill it from the file's header."
        ),
    )
    capabilities: Optional[list[str]] = Field(
        default=None,
        description=(
            "What these weights are FOR, from "
            f"{list(CURATABLE_CAPABILITIES)} - the shelf's `Feature` axis. The "
            "**complete** set for every id sent, so `[]` clears it; sets are "
            "small and closed, and a merge would leave no way to remove one.\n\n"
            "A different question from `file_kind`, which is what the file *is*: "
            "one repo can caption AND detect, which is why this is a list and "
            "why it lives in its own table. PixlStash classifies what it "
            "declares, and a guess it got wrong about a model it does not load "
            "is the owner's to correct - a repo they downloaded themselves is "
            "not something we get the last word on. `checkpoint` and `other` "
            "are not offered: the first is a `file_kind` and the second is the "
            "classifier's shrug, which an empty list already says."
        ),
    )
    suggest_kind: Optional[bool] = Field(
        default=None,
        description=(
            "Whether to offer the kind the model's workflows load it as "
            "(`suggested_kind` on the row). `false` is \"Don't suggest a "
            'kind", `true` takes that back. Any `file_kind` write already '
            "stops the offer, as a person deciding what the file is."
        ),
    )


class BaseModelCompletionsResponse(BaseModel):
    """Body of ``GET /models/base-models``."""

    model_config = ConfigDict(extra="allow")

    base_models: list[str] = Field(
        description=(
            "Completion targets for the free-text `base_model` field: the "
            "labels `known_base_models` ships, plus every distinct string this "
            "machine has already recorded that folds to none of them. One flat "
            "sorted list, filtered client-side as the user types."
        )
    )


class ModelEditResponse(BaseModel):
    """Body of ``PATCH /models``."""

    model_config = ConfigDict(extra="allow")

    updated: list[int] = Field(
        description="The ids that existed and were written, ascending."
    )
    fields: list[str] = Field(
        description="Which curated columns this call wrote, in request order."
    )


class ModelForgetRequest(BaseModel):
    """Body of ``POST /models/forget``."""

    model_config = ConfigDict(extra="forbid")

    ids: list[int] = Field(
        min_length=1,
        max_length=MAX_MODELS_PER_EDIT,
        description="The models to forget, by hub `model.id`.",
    )


class ModelsHiddenRequest(BaseModel):
    """Body of ``PUT /models/hidden``."""

    model_config = ConfigDict(extra="forbid")

    ids: list[int] = Field(
        min_length=1,
        max_length=MAX_MODELS_PER_EDIT,
        description="The models to hide or show, by hub `model.id`.",
    )
    hidden: bool = Field(
        description="True hides them in this library, false shows them again."
    )


class ModelsHiddenResponse(BaseModel):
    """Body of ``PUT /models/hidden``: what is hidden now."""

    hidden_models: list[int] = Field(
        description="Every model hidden in the active library, after the call."
    )


class ForgetRefusal(BaseModel):
    """One id the forget declined, and why."""

    model_config = ConfigDict(extra="allow")

    id: int
    reason: str = Field(
        description=(
            "`no_such_model` (the id names no row), `still_has_a_copy` (a "
            "location is `present` or `unreachable`), or `is_a_builtin_engine` "
            "(PixlStash downloaded it for itself and re-declares it on every "
            "start, so forgetting it would achieve nothing). An engine whose "
            "every copy is `missing` is forgettable: the declaration has "
            "stopped naming it, so nothing brings it back."
        )
    )


class ModelForgetResponse(BaseModel):
    """Body of ``POST /models/forget``: the receipt the shelf shows."""

    model_config = ConfigDict(extra="allow")

    forgotten: list[int] = Field(description="Ids whose rows are gone, ascending.")
    refused: list[ForgetRefusal] = Field(
        description=(
            "Ids that were left alone, each with a reason. Reported rather "
            "than raised: a selection is made against a list that may be "
            "seconds old, and failing the whole call because one file came "
            "back would be the wrong answer to good news."
        )
    )


# One call asks Civitai once per eligible row, sequentially, so the cap bounds
# how long the owner waits on one confirmation.
MAX_MODELS_PER_LOOKUP = 100


class BaseModelLookupRequest(BaseModel):
    """Body of ``POST /models/base-model-lookup``."""

    model_config = ConfigDict(extra="forbid")

    ids: list[int] = Field(
        min_length=1,
        max_length=MAX_MODELS_PER_LOOKUP,
        description=(
            "The models to look up, by hub `model.id`. At most "
            f"{MAX_MODELS_PER_LOOKUP} per call: each eligible one is one "
            "request to Civitai, made while the caller waits."
        ),
    )


class BaseModelLookupFill(BaseModel):
    """One row the lookup filled."""

    id: int
    base_model: str = Field(description="Civitai's `baseModel`, as written.")


class BaseModelLookupSkip(BaseModel):
    """One id the lookup did not ask about, and why."""

    id: int
    reason: str = Field(
        description=(
            "`already_set` (the row has a base model, or its header names "
            "one), `owner_set` (the owner "
            "cleared it, which is a ruling, or set one while the lookup ran), "
            "`not_a_model` (not an adapter or a checkpoint), `no_hash` (not "
            "hashed yet, so there is nothing to ask with) or `unknown_id`."
        )
    )


class BaseModelLookupResponse(BaseModel):
    """Body of ``POST /models/base-model-lookup``: the receipt the shelf shows."""

    filled: list[BaseModelLookupFill]
    not_found: list[int] = Field(
        description="Asked about, and Civitai named no base model for the file."
    )
    skipped: list[BaseModelLookupSkip]
    not_asked: list[int] = Field(
        description=(
            "Eligible, but never asked: Civitai stopped answering (timeout, "
            "refused connection, 429, 5xx) on the first of these, and the "
            "batch stopped there rather than wait out the same failure again."
        )
    )


class ModelCompanionsRequest(BaseModel):
    """Body of ``POST /models/companions``."""

    model_config = ConfigDict(extra="forbid")

    ids: list[int] = Field(
        min_length=1,
        max_length=MAX_MODELS_PER_EDIT,
        description="The models about to be deleted, by hub `model.id`.",
    )


class CompanionModel(BaseModel):
    """One model named in a companions answer."""

    model_config = ConfigDict(extra="allow")

    id: int
    name: str = Field(description="Display name, else filename.")


class CompanionFile(CompanionModel):
    """A support file a delete affects."""

    file_size: Optional[int] = None
    used_with: list[CompanionModel] = Field(
        default_factory=list,
        description="Base models staying on the shelf that ran with it.",
    )


class ModelCompanionsResponse(BaseModel):
    """Body of ``POST /models/companions``."""

    model_config = ConfigDict(extra="allow")

    orphaned: list[CompanionFile] = Field(
        description=(
            "Support files whose every user a recipe records is being deleted. "
            "Not proof nothing needs them: a kept base model no recipe names "
            "may (see `unrecorded`). The delete does not take them."
        )
    )
    shared: list[CompanionFile] = Field(
        description="Support files a model staying on the shelf still runs with."
    )
    unknown: list[CompanionFile] = Field(
        description=(
            "Support files a recipe named only by a filename two shelf rows "
            "share, or beside a model digest the shelf cannot yet match "
            "because a hash is pending. Never counted as orphaned."
        )
    )
    in_use: list[CompanionFile] = Field(
        description=(
            "Support files being deleted that a model staying on the shelf "
            "has run with."
        )
    )
    no_evidence: list[int] = Field(
        description=(
            "Ids being deleted that no recipe names, so nothing can be said "
            "about what they use."
        )
    )
    unrecorded: int = Field(
        description=(
            "Base models staying on the shelf that no recipe names, any of "
            "which could use an `orphaned` file."
        )
    )


class WorkflowSetMember(BaseModel):
    """One model inside a combination, as the set grid draws it."""

    model_config = ConfigDict(extra="allow")

    id: int = Field(description="Hub `model.id`.")
    name: str = Field(description="Display name, else filename.")
    filename: Optional[str] = Field(
        default=None, description="The file the shelf row was registered under."
    )
    kind: str = Field(description="The row's `file_kind`.")
    file_size: Optional[int] = None
    ambiguous: bool = Field(
        description=(
            "The recipe reached this model only through a basename two shelf "
            "rows share, or beside a digest the shelf cannot yet match because "
            "a hash is pending. Drawn as a filename-only match rather than "
            "hidden: it is still the best answer the evidence gives."
        )
    )


class WorkflowSetCover(BaseModel):
    """One picture on a combination's cover strip.

    **The two facts a thumbnail needs, not a URL.** Serving a path was the first
    shape of this and it was wrong twice over: an ``<img src>`` never reaches the
    Axios interceptor, so nothing prepends the API base and nothing appends a
    share token, and the browser asked the PAGE origin for a route it does not
    serve - every cover on the grid broken. The client builds the URL with
    ``pictureThumbnailUrl`` (``api/pictures.js``), which is the one place that
    path is spelled, rather than this route inventing a third copy of it beside
    ``routes/workflows.py``'s.
    """

    model_config = ConfigDict(extra="allow")

    picture_id: int = Field(description="The picture to load a thumbnail for.")
    version: str = Field(
        description=(
            "The cache key the picture grid's own tiles use, so a cover the "
            "browser already holds is not fetched twice and a regenerated "
            "bitmap is not served stale."
        )
    )


class WorkflowSetMissingBase(BaseModel):
    """A base model a combination's recipes load that the shelf does not hold."""

    name: str = Field(description="The file name the recipes give, lowercased.")
    workflow_ids: list[str] = Field(
        default_factory=list,
        description=(
            "The workflows whose recipes load it: where it is replaced "
            "(`PUT /workflows/{workflow_id}/model-fix`)."
        ),
    )


class WorkflowSetCombinationWorkflow(BaseModel):
    """One workflow a combination's kept pictures were made with."""

    id: str = Field(description="The workflow's id (`GET /workflows`).")
    name: str = Field(
        description=(
            "What the workflow is called: the owner's name, else its base card's "
            "name or file, else its id."
        )
    )
    picture_count: int = Field(
        description="Kept pictures of this combination made with this workflow."
    )


class WorkflowSetLatestPicture(BaseModel):
    """One of a combination's newest kept pictures."""

    picture_id: int = Field(description="The picture's id.")
    at: str = Field(
        description=(
            "ISO-8601 time the grid's date sort reads for the picture: its "
            "creation time, else its import time."
        )
    )


class WorkflowSetCombination(BaseModel):
    """One set of files a picture proves ran together."""

    model_config = ConfigDict(extra="allow")

    key: str = Field(
        description=(
            "The member ids, sorted and comma-joined, then `+` and the missing "
            "base names as a JSON list when there are any."
        )
    )
    models: list[WorkflowSetMember] = Field(
        description=(
            "Every member, the file the set is named after first: checkpoint, "
            "then unclassified, then VAE, text encoder, adapter, engine."
        )
    )
    missing: list[WorkflowSetMissingBase] = Field(
        default_factory=list,
        description=(
            "Base models (checkpoint or diffusion file) the recipes load that "
            "no shelf row answers to. A combination with no on-shelf base is "
            "named after these; one with neither is listed but is no set. A "
            "name the "
            "owner replaced with a model fix resolves to the replacement and "
            "is not listed."
        ),
    )
    recipes: int = Field(
        description=(
            "How many recipes resolve to exactly this set of shelf rows. Two "
            "graphs that differ in wiring but name the same files are two "
            "recipes and one combination; a recipe naming a file this shelf no "
            "longer holds is counted here for the members it does resolve."
        )
    )
    history_runs: int = Field(
        0,
        description=(
            "Finished ComfyUI runs whose models resolve to exactly this set, "
            "as recorded from `GET /history` (nothing reads the history "
            "since the pull of ComfyUI's saved workflows was removed, so the "
            "count no longer grows) and counted "
            "apart from recipes. Hub-wide, not library-scoped: ComfyUI's "
            "history belongs to the machine."
        ),
    )
    picture_count: int = Field(
        description="Kept pictures in the active library those recipes made."
    )
    covers: list[WorkflowSetCover] = Field(
        default_factory=list, description="Up to three cover thumbnails, best first."
    )
    covered_by: list[int] = Field(
        default_factory=list,
        description=(
            "Ids of the hand-made sets holding every model of this combination "
            "on the shelf. The combination is still listed: the grid hides a "
            "covered one, Works with reads them all."
        ),
    )
    workflows: list[WorkflowSetCombinationWorkflow] = Field(
        default_factory=list,
        description=(
            "The workflows this combination's kept pictures were made with, most "
            "pictures first, then name. A picture with no workflow counts toward "
            "none, so the sum is at most `picture_count`."
        ),
    )
    last_used_at: Optional[str] = Field(
        default=None,
        description=(
            "ISO-8601 time of the newest kept picture behind the combination, "
            "null when it has none."
        ),
    )
    latest: list[WorkflowSetLatestPicture] = Field(
        default_factory=list,
        description=(
            "Up to ten of the combination's kept pictures, newest first, by the "
            "same date `last_used_at` reads."
        ),
    )


# The slot vocabulary, spelled as the hub's CHECK spells it.
WorkflowSetSlot = Literal["checkpoint", "text_encoder", "vae", "lora", "other"]


class HandMadeSetMember(BaseModel):
    """One member of a hand-made workflow set."""

    model_config = ConfigDict(extra="allow")

    sha256: str = Field(description="What the member IS; a set holds bytes, not rows.")
    slot: WorkflowSetSlot
    label: Optional[str] = Field(
        default=None, description="The model's name when it was added."
    )
    on_shelf: bool = Field(
        description=(
            "A shelf row holds these bytes now. False after the file was "
            "forgotten or deleted; it reconnects when the same file returns."
        )
    )
    id: Optional[int] = Field(default=None, description="Hub `model.id`, if on shelf.")
    name: str = Field(description="Display name, else filename, else the label.")
    filename: Optional[str] = None
    kind: Optional[str] = Field(default=None, description="`file_kind`, if on shelf.")
    base_model: Optional[str] = None
    file_size: Optional[int] = None


class HandMadeSetEntry(HandMadeSetMember):
    """A member of what a set holds (#1972), or a model the owner removed."""

    recipes: int = Field(
        default=0,
        description="Recipes on the set's checkpoints, here, that used it.",
    )
    picture_count: int = Field(
        default=0,
        description="Kept pictures here, on the set's checkpoints, that used it.",
    )


class MergeOfferModel(BaseModel):
    """A model a template offer would add to a hand-made set (#1999)."""

    id: int = Field(description="Hub `model.id`; add it by this.")
    sha256: str = Field(description="What Keep separate records.")
    name: str
    kind: str = Field(description="`file_kind`.")
    slot: WorkflowSetSlot = Field(description="The slot it would land in.")
    picture_count: int = Field(
        description="Kept pictures in the active library that used it."
    )
    recipes: int = Field(description="Recipes, in any library, that used it.")


class TemplateRef(BaseModel):
    """A ComfyUI template by name, as `GET /models/workflow-templates` lists it."""

    name: str
    title: str


class TemplateDownload(BaseModel):
    """A template file the shelf lacks, offered with where to get it (#1999)."""

    name: str = Field(description="The file name the template loads.")
    url: str = Field(description="Its download page, as the template gives it.")
    directory: str = Field(description="The ComfyUI folder it goes in.")
    slot: WorkflowSetSlot = Field(description="The slot it would fill.")
    sha256: str = Field(
        description="What Keep separate records: the sha256 of its name, not bytes."
    )


class MergeOffer(BaseModel):
    """The rest of the ComfyUI template whose head a hand-made set holds (#1999).

    The pictures' offer (#1523) is gone since #1972: what the pictures ran with
    joins the set by itself. A template's files are not in any picture, so
    they are still offered, and Keep separate puts them on ``declined``.
    """

    source: Literal["template"] = Field(
        default="template",
        description="`template`: a ComfyUI template built around the checkpoint loads them.",
    )
    template: Optional[TemplateRef] = Field(
        default=None, description="With `template`: the template offered."
    )
    others: list[TemplateRef] = Field(
        default_factory=list,
        description="With `template`: the other templates sharing its head.",
    )
    downloads: list[TemplateDownload] = Field(
        default_factory=list,
        description="With `template`: its files the shelf lacks.",
    )
    head_id: int = Field(description="The template's head, the set's checkpoint.")
    head_name: str
    picture_count: int = Field(default=0, description="Zero: no picture is behind it.")
    recipes: int = Field(default=0, description="Zero: no recipe is behind it.")
    covers: list[WorkflowSetCover] = Field(default_factory=list)
    models: list[MergeOfferModel] = Field(
        description="What the merge adds, by slot, most pictures first."
    )


class HandMadeSetHeld(HandMadeSetEntry):
    """One model a set holds: its base or the owner's own addition."""

    origin: Optional[Literal["pictures", "added"]] = Field(
        default=None,
        description=(
            "`pictures` when the pictures on the set's checkpoints ran with it, "
            "`added` when only the owner put it in. Null on a delete's or a "
            "merge's snapshot, which reads no evidence."
        ),
    )
    stored: bool = Field(
        default=True,
        description="A member row holds it, rather than the pictures alone.",
    )
    new: bool = Field(
        default=False,
        description=(
            "The pictures brought it in and the owner has not seen it in this "
            "set's tray yet (`PUT .../seen`)."
        ),
    )


class HandMadeSet(BaseModel):
    """A workflow set the owner put together (#1520)."""

    model_config = ConfigDict(extra="allow")

    id: int
    name: Optional[str] = Field(default=None, description="Null when unnamed.")
    created_at: str
    updated_at: str
    cloned: bool = Field(
        default=False,
        description="Made from a set from pictures (see the create). Only stored.",
    )
    template: Optional[str] = Field(
        default=None,
        description="The ComfyUI template it was made from, by name (see the create).",
    )
    replaces: Optional[str] = Field(
        default=None,
        description="The set from pictures it was made from by Edit set (see the create).",
    )
    incomplete: bool = Field(description="The set has no checkpoint member.")
    checkpoint_ids: list[int] = Field(
        default_factory=list,
        description=(
            "The on-shelf `model.id`s of its checkpoints, in member order; "
            "two for a two-model workflow such as a Wan 2.2 high/low pair."
        ),
    )
    picture_count: int = Field(
        description=(
            "Kept pictures here of the combinations this set covers: every one "
            "headed by one of its checkpoints."
        )
    )
    recipes: int = Field(description="Recipes of the combinations this set covers.")
    history_runs: int = Field(
        default=0, description="Stored ComfyUI runs of those combinations."
    )
    covers: list[WorkflowSetCover] = Field(default_factory=list)
    members: list[HandMadeSetHeld] = Field(
        description=(
            "What the set holds (#1972): every model the pictures on its "
            "checkpoints ran with, plus the members the owner added, minus the "
            "ones they removed. Checkpoint, text encoders, VAEs, LoRAs, others; "
            "by name within, the set's own checkpoints first."
        )
    )
    declined: list[str] = Field(
        default_factory=list,
        description="Sha256s the owner removed; the pictures never bring them back.",
    )
    removed: list[HandMadeSetEntry] = Field(
        default_factory=list,
        description="The models the pictures would bring in that the owner removed.",
    )
    added: int = Field(default=0, description="How many members only the owner put in.")
    automatic: bool = Field(
        default=False,
        description=(
            "It has a checkpoint and the owner has added and removed nothing: "
            "it holds exactly what the pictures ran with."
        ),
    )
    offer: Optional[MergeOffer] = Field(
        default=None,
        description=(
            "The rest of the ComfyUI template whose head the set holds (#1999): "
            "its files the set lacks, the ones on the shelf to add and the rest "
            "to download. Derived per request; nothing joins until added."
        ),
    )


class WorkflowSetMemberRequest(BaseModel):
    """A member to add: a shelf model by id, or a file by sha256.

    The sha256 form is the undo path: it puts back a member whose file is no
    longer on the shelf, so it needs the slot and label the delete returned.
    """

    model_config = ConfigDict(extra="forbid")

    model_id: Optional[int] = Field(default=None, description="Hub `model.id`.")
    sha256: Optional[str] = Field(
        default=None, pattern=r"^[0-9a-fA-F]{64}$", description="A full digest."
    )
    slot: Optional[WorkflowSetSlot] = Field(
        default=None,
        description=(
            "Required with `sha256`. With `model_id` it defaults from the "
            "file's kind; `checkpoint` is accepted for a checkpoint or an "
            "unclassified file only."
        ),
    )
    label: Optional[str] = Field(
        default=None,
        max_length=500,
        description="With `sha256` only: the name to keep for it.",
    )

    @model_validator(mode="after")
    def _one_address(self):
        if (self.model_id is None) == (self.sha256 is None):
            raise ValueError("Name a member by exactly one of model_id or sha256.")
        if self.sha256 is not None and self.slot is None:
            raise ValueError("A member named by sha256 needs its slot.")
        if self.model_id is not None and self.label is not None:
            raise ValueError("A label goes with sha256; a model_id brings its own.")
        return self


# A member's digest as the remove route takes it: exactly 64 characters.
Digest = Annotated[str, StringConstraints(min_length=64, max_length=64)]


class WorkflowSetCreateRequest(BaseModel):
    """Body of ``POST /models/workflow-sets``."""

    model_config = ConfigDict(extra="forbid")

    name: Optional[str] = Field(
        default=None,
        max_length=MAX_SET_NAME_LENGTH,
        description="Trimmed; blank or null leaves the set unnamed.",
    )
    members: list[WorkflowSetMemberRequest] = Field(
        default_factory=list,
        max_length=MAX_MODELS_PER_EDIT,
        description="May be empty: an empty set is a set.",
    )
    cloned: bool = Field(
        default=False,
        description=(
            "The set was made from a set from pictures. Stored and served back "
            "on the set; nothing reads it since #1972."
        ),
    )
    template: Optional[str] = Field(
        default=None,
        max_length=MAX_SET_NAME_LENGTH,
        description=(
            "The ComfyUI template (`GET /models/workflow-templates`) the set is "
            "made from, by name. Stored as given and served back; the set then "
            "covers that template in the picker whatever it holds."
        ),
    )
    replaces: Optional[str] = Field(
        default=None,
        min_length=1,
        max_length=1000,
        description=(
            "The key of the set from pictures (`model:<id>` or "
            "`missing:<file>`) the set is made from by Edit set. Stored as "
            "given and served back; the grid draws the set in that card's place."
        ),
    )
    declined: list[Digest] = Field(
        default_factory=list,
        max_length=MAX_MODELS_PER_EDIT,
        description=(
            "Models removed from the set, by digest, written in the same "
            "transaction: how an undo or a duplicate brings a set back with "
            "what its owner had taken out of it (#1972)."
        ),
    )
    seen: bool = Field(
        default=False,
        description=(
            "Mark every model the pictures bring into the new set as seen, for "
            "a set made from the card the owner is looking at. Off for an undo, "
            "which keeps the models new."
        ),
    )


class WorkflowSetRenameRequest(BaseModel):
    """Body of ``PATCH /models/workflow-sets/{set_id}``."""

    model_config = ConfigDict(extra="forbid")

    name: Optional[str] = Field(
        max_length=MAX_SET_NAME_LENGTH,
        description="Trimmed; blank or null clears the name.",
    )


class WorkflowSetMembersRequest(BaseModel):
    """Body of ``POST /models/workflow-sets/{set_id}/members``."""

    model_config = ConfigDict(extra="forbid")

    members: list[WorkflowSetMemberRequest] = Field(
        min_length=1, max_length=MAX_MODELS_PER_EDIT
    )


class WorkflowSetRemoveRequest(BaseModel):
    """Body of ``POST /models/workflow-sets/{set_id}/members/remove``."""

    model_config = ConfigDict(extra="forbid")

    # Each item a full-length digest: a malformed one is a 422 rather than a
    # string that silently matches nothing. Length, not a hex pattern: the
    # members it names already exist, so this only has to reject what cannot
    # be one of them, and the add path's hex check guards what goes in.
    sha256: list[Digest] = Field(
        min_length=1,
        max_length=MAX_MODELS_PER_EDIT,
        description=(
            "Members to take out, by full digest. One not in the set is ignored."
        ),
    )


class WorkflowSetDeclinesRequest(BaseModel):
    """Body of ``PUT /models/workflow-sets/{set_id}/declines``."""

    model_config = ConfigDict(extra="forbid")

    sha256: list[Digest] = Field(
        max_length=MAX_MODELS_PER_EDIT,
        description="The whole list; empty restores every removed model.",
    )


class WorkflowSetDeclinesResponse(BaseModel):
    """Body of ``PUT /models/workflow-sets/{set_id}/declines``."""

    set: HandMadeSet
    previous: list[str] = Field(description="The list before; putting it undoes.")


# A workflow set's key as the grid draws it: a combination's sorted member
# model ids comma-joined, or `hand:<id>` for a hand-made set.
SetKey = Annotated[str, StringConstraints(min_length=1, max_length=1000)]


class WorkflowSetHiddenRequest(BaseModel):
    """Body of ``PUT /models/workflow-sets/hidden``."""

    model_config = ConfigDict(extra="forbid")

    keys: list[SetKey] = Field(
        max_length=5000,
        description="The sets to hide or show, each by the key the grid draws it under.",
    )
    hidden: bool = Field(
        description="True hides them in this library, false shows them again."
    )


class WorkflowSetHiddenResponse(BaseModel):
    """Body of ``PUT /models/workflow-sets/hidden``: what is hidden now."""

    hidden_sets: list[str] = Field(
        description="Every set hidden in the active library, after the call."
    )


class SetVerdictRequest(BaseModel):
    """Body of ``PUT /models/workflow-sets/verdicts/{combo_key}``."""

    model_config = ConfigDict(extra="forbid")

    verdict: Literal["yes", "no"]


class SetVerdictResponse(BaseModel):
    """Body of the set-verdict PUT and DELETE."""

    combo_key: str
    verdict: Optional[Literal["yes", "no"]] = Field(
        description="As stored now; null after a DELETE."
    )
    previous: Optional[Literal["yes", "no"]] = Field(
        description="The verdict before; writing it back (or deleting) undoes."
    )


class MemberVerdictRequest(BaseModel):
    """Body of ``PUT /models/workflow-sets/verdicts/{combo_key}/members/{model_id}``."""

    model_config = ConfigDict(extra="forbid")

    verdict: Literal["problem", "not_problem"]


class MemberVerdictResponse(BaseModel):
    """Body of the member-verdict PUT and DELETE."""

    combo_key: str
    model_id: int
    verdict: Optional[Literal["problem", "not_problem"]] = Field(
        description="As stored now; null after a DELETE."
    )
    previous: Optional[Literal["problem", "not_problem"]] = Field(
        description="The verdict before; writing it back (or deleting) undoes."
    )


class RemovedWorkflowSetMember(BaseModel):
    """What a remove took out, shaped for putting it back."""

    sha256: str
    slot: WorkflowSetSlot
    label: Optional[str] = None


class DeletedWorkflowSet(HandMadeSet):
    """A deleted set as it was, for an undo to re-post."""

    seen: list[str] = Field(
        description="Models the owner had seen in its tray (`PUT .../seen`)."
    )


class WorkflowSetDeleteResponse(BaseModel):
    """Body of ``DELETE /models/workflow-sets/{set_id}``."""

    deleted: DeletedWorkflowSet = Field(
        description="The set as it was, members included, for an undo to re-post."
    )


class WorkflowSetMembersResponse(BaseModel):
    """Body of ``POST /models/workflow-sets/{set_id}/members``."""

    set: HandMadeSet
    added: list[str] = Field(
        description="The sha256s actually inserted; members already there are not."
    )
    undeclined: list[str] = Field(
        default_factory=list,
        description=(
            "The sha256s the add took off the removed list; putting them back "
            "on it (with the declines PUT) is the rest of the undo."
        ),
    )


class WorkflowSetMergeRequest(BaseModel):
    """Body of ``POST /models/workflow-sets/{set_id}/merge``."""

    model_config = ConfigDict(extra="forbid")

    set_ids: list[int] = Field(
        min_length=1,
        max_length=MAX_MODELS_PER_EDIT,
        description="The sets merged into this one and then deleted.",
    )


class MergedWorkflowSet(DeletedWorkflowSet):
    """A set a merge deleted, as it was, for an undo to re-post."""

    hidden: bool = Field(description="It was hidden in the active library.")


class WorkflowSetMergeResponse(BaseModel):
    """Body of ``POST /models/workflow-sets/{set_id}/merge``."""

    set: HandMadeSet
    added: list[str] = Field(description="Members the merge inserted into this set.")
    previous_declined: list[str] = Field(
        description="This set's removed list before; putting it back undoes it."
    )
    was_hidden: bool = Field(
        description="This set was hidden here; the merge shows it unless all were."
    )
    merged: list[MergedWorkflowSet]


class WorkflowSetSeenRequest(BaseModel):
    """Body of ``PUT /models/workflow-sets/{set_id}/seen``."""

    model_config = ConfigDict(extra="forbid")

    sha256: list[Digest] = Field(
        min_length=1,
        max_length=MAX_MODELS_PER_EDIT,
        description="Models the owner has now seen in the set's tray.",
    )


class WorkflowSetSeenResponse(BaseModel):
    """Body of ``PUT /models/workflow-sets/{set_id}/seen``."""

    seen: list[str] = Field(description="The digests recorded, sorted.")


class WorkflowSetRemoveResponse(BaseModel):
    """Body of ``POST /models/workflow-sets/{set_id}/members/remove``."""

    set: HandMadeSet
    removed: list[RemovedWorkflowSetMember]


class WorkflowSetEvidence(BaseModel):
    """What PixlStash's check counted for one set."""

    together: int = Field(
        description=(
            "Kept pictures in the active library whose recipe used EVERY "
            "member together (the recipe may have used more)."
        )
    )
    checked: int = Field(
        description="Of those, the ones with a prompt-match score (not unscored, not -1)."
    )
    passing: int = Field(
        description="Of the checked, the ones that look like their prompt at all."
    )


class WorkflowSetSuspect(BaseModel):
    """A member whose pictures fail the check far more often than the set's without it."""

    model_id: int
    with_failed: int = Field(
        description="Checked pictures made with the whole set that fail the check."
    )
    with_total: int = Field(
        description="Checked pictures made with the whole set (= `evidence.checked`)."
    )
    without_failed: int = Field(
        description="Checked pictures with every other member but not this one that fail."
    )
    without_total: int = Field(
        description="Checked pictures with every other member but not this one."
    )
    verdict: Optional[Literal["problem", "not_problem"]] = Field(
        default=None, description="The owner's answer, null while unanswered."
    )


class WorkflowSetMemberVerdict(BaseModel):
    """The owner's answer about one member of a set, suspect or not."""

    model_id: int
    verdict: Literal["problem", "not_problem"]


class WorkflowSetCheck(BaseModel):
    """PixlStash's check and the owner's verdicts for one set of members."""

    combo_key: str = Field(
        description=(
            "The sorted member model ids, comma-joined. The join key: a client "
            "computes it from the members it draws and looks the set up here. "
            "A verdict belongs to this exact key."
        )
    )
    member_ids: list[int]
    evidence: WorkflowSetEvidence
    check: Literal["none", "pending", "too_few", "pass", "fail", "unavailable"] = Field(
        description=(
            "`none`: no picture used them all. `pending`: some are still to be "
            "scored. `unavailable`: none is scored and none will be (no "
            "scorer running, or no prompt). `too_few`: fewer than 3 checked. "
            "`pass` / `fail`: at least half of the checked look like their "
            "prompt, or fewer than half."
        )
    )
    verdict: Optional[Literal["yes", "no"]] = Field(
        default=None,
        description='The owner\'s answer to "does this set produce sensible output".',
    )
    suspects: list[WorkflowSetSuspect] = Field(
        default_factory=list, description="Strongest first."
    )
    member_verdicts: list[WorkflowSetMemberVerdict] = Field(
        default_factory=list,
        description=(
            "Every member answered about, suspect today or not: an answer is "
            "never dropped because the counts moved."
        ),
    )


class WorkflowSetsResponse(BaseModel):
    """Body of ``GET /models/workflow-sets``."""

    model_config = ConfigDict(extra="allow")

    combinations: list[WorkflowSetCombination] = Field(
        description=(
            "Every distinct set of shelf models a kept picture or a stored "
            "ComfyUI run proves ran together, most pictures first. A model appears in every set it "
            "has run in; membership is not exclusive and is stored nowhere."
        )
    )
    no_set: list[int] = Field(
        description=(
            "Ids that are in none of the combinations above, which is a "
            "narrower statement than it looks: it means **no kept picture in "
            "this library and no stored ComfyUI run used them with a base "
            "model** (a checkpoint or diffusion file, on the shelf or named "
            "by the recipe). A recipe on the hub may name "
            "one - from another library, or from pictures since deleted - and "
            "this says nothing about that. **Not a verdict** either way: it "
            "rules nothing out about what the file works with. Engines are "
            "excluded, because no generation graph can load one and their "
            "absence from a recipe means nothing at all. Returned so the grid "
            "can draw them rather than quietly omitting them. An on-shelf "
            "member of a hand-made set is not listed here either."
        )
    )
    hand_made: list[HandMadeSet] = Field(
        default_factory=list,
        description="The owner's own workflow sets, newest first.",
    )
    set_checks: list[WorkflowSetCheck] = Field(
        default_factory=list,
        description=(
            "PixlStash's check and the owner's verdicts for every set the grid "
            "draws: one per evidence card (the union of the members of the "
            "uncovered combinations sharing a head) and one per hand-made set "
            "(its on-shelf members), deduplicated by `combo_key`."
        ),
    )
    hidden_sets: list[str] = Field(
        default_factory=list,
        description=(
            "Set keys the active library hides, so the grid can leave them "
            "out. A key is the shelf's own - a combination's sorted member "
            "ids, or `hand:<id>` for a hand-made set - and the answer is the "
            "library's, not the machine's: the same set is shown in another "
            "library that has not hidden it."
        ),
    )
    hidden_models: list[int] = Field(
        default_factory=list,
        description=(
            "The models (hub `model.id`) the active library hides, so the grid "
            "can leave them out of the cards and trays this payload draws "
            "without reading the model lists first."
        ),
    )
    templates_new_ready: int = Field(
        default=0,
        description=(
            "How many template rows of `GET /models/workflow-templates` are "
            "ready to make and new: every file on the shelf, no set covering "
            "them, and the head arrived through the Downloads folder in the "
            "last 24 hours. The New workflow set tile's line."
        ),
    )


class WorkflowTemplateFile(BaseModel):
    """One file a ComfyUI template loads, against the shelf."""

    model_config = ConfigDict(extra="allow")

    name: str = Field(description="The file name the template's loader names.")
    url: str = Field(description="Where the template says to download it.")
    directory: str = Field(description="Its ComfyUI models folder.")
    slot: str = Field(description="The set slot it fills.")
    on_shelf: bool
    model_id: Optional[int] = Field(
        default=None, description="The shelf model answering to it, if any."
    )
    shelf_filename: Optional[str] = None
    other_quant: Optional[str] = Field(
        default=None,
        description=(
            "Set when only another quant of the file is on the shelf: that "
            "file's name. It still counts as on the shelf."
        ),
    )
    file_size: Optional[int] = None


class WorkflowTemplateVariant(BaseModel):
    """One ComfyUI template, against the shelf and the sets."""

    model_config = ConfigDict(extra="allow")

    name: str
    title: str
    kind: str = Field(description="`image`, `edit`, `video`, `audio`, `3d`, `llm`.")
    tags: list[str] = Field(default_factory=list)
    models: list[str] = Field(
        default_factory=list, description="The model names ComfyUI's list gives."
    )
    min_comfyui_version: Optional[str] = None
    needs_comfyui: Optional[str] = Field(
        default=None,
        description=(
            "The minimum version, set only when the configured ComfyUI "
            "answered with an older one. A set is files, so it is a flag only."
        ),
    )
    requires_custom_nodes: bool = Field(
        default=False,
        description="A node of it comes from a pack other than ComfyUI's own. A flag.",
    )
    size: int = 0
    usage: int = 0
    files: list[WorkflowTemplateFile]
    on_shelf: int = Field(description="How many of `files` are on the shelf.")
    complete: bool
    covered_by: Optional[dict] = Field(
        default=None,
        description=(
            "`{id, name}` of a hand-made set that covers it: made from it, or "
            "holding every file of it the shelf has."
        ),
    )
    head_arrived_at: Optional[str] = None
    new: bool


class WorkflowTemplateRow(BaseModel):
    """The templates sharing one head file; the default first."""

    model_config = ConfigDict(extra="allow")

    key: str
    variants: list[WorkflowTemplateVariant]


class WorkflowTemplatesResponse(BaseModel):
    """Body of ``GET /models/workflow-templates``."""

    model_config = ConfigDict(extra="allow")

    version: Optional[str] = Field(
        description="The ComfyUI templates release the list was built from."
    )
    comfyui_version: Optional[str] = Field(
        default=None,
        description="The configured ComfyUI's version, when it answered.",
    )
    rows: list[WorkflowTemplateRow]
    new_ready: int


class ModelOpenLocationResponse(BaseModel):
    """Body of ``POST /models/{model_id}/open-location``."""

    model_config = ConfigDict(extra="allow")

    status: Literal["ok"] = Field(
        description="The opener was launched on the server's own desktop."
    )


class AdapterListResponse(BaseModel):
    """Body of ``GET /adapters``."""

    model_config = ConfigDict(extra="allow")

    adapters: list[ModelResponse]


class CheckpointListResponse(BaseModel):
    """Body of ``GET /checkpoints``."""

    model_config = ConfigDict(extra="allow")

    checkpoints: list[ModelResponse]
    shelf: str = Field(
        description=(
            "This shelf's own id. A row `id` means nothing on another "
            "PixlStash, so whatever keeps one where it may be read back "
            "somewhere else (the ComfyUI-PixlStash checkpoint loader, in a "
            "picture's workflow) keeps this beside it."
        )
    )


def _read_chunks(handle: BinaryIO) -> Iterator[bytes]:
    """Yield *handle*'s bytes, closing it when done or abandoned."""
    with handle:
        while chunk := handle.read(1024 * 1024):
            yield chunk


def _present_copy(locations: list[dict]) -> Optional[str]:
    """The path of a readable copy, or ``None`` when there is none.

    ``present`` only. ``missing`` says the scan looked and the file was gone,
    ``unreachable`` says its drive is unplugged, and a forgotten folder leaves
    its rows tombstoned rather than deleted - serving from any of those three
    would hand out bytes from a location the shelf does not consider live.

    The join is contained even though **neither half is caller-supplied**:
    ``folder_path`` is a registered folder and ``relpath`` is the scanner's, so
    a ``..`` in the table can only come from a faulty scan, a restored hub or a
    bug. That is the same argument the mover makes for containing its writes
    (§16.3), and it matters more on a route that streams the result to the
    network. Containment is ``path_is_within``, which is lexical first: a model
    symlinked into a folder is ordinary practice, and realpath-only containment
    would refuse every one of them as an escape.
    """
    for location in locations:
        if location.get("state") != "present":
            continue
        folder = location.get("folder_path") or ""
        path = os.path.join(folder, location.get("relpath") or "")
        if not path_is_within(path, folder):
            logger.error(
                "Refusing to serve %r: it escapes the registered folder %r. "
                "That relpath should not be in model_file at all.",
                location.get("relpath"),
                folder,
            )
            continue
        if os.path.isfile(path):
            return path
        logger.warning(
            "The shelf records a present copy at %s but there is no file "
            "there; the folder's next scan corrects the row.",
            path,
        )
    return None


def _cover_strip(covers) -> list[WorkflowSetCover]:
    """A set card's cover strip: a picture and the cache key for its bitmap.

    No path. The cache key is the one the picture grid's own tiles use
    (``routes/pictures/_thumbnails.py``), and the client puts it through
    ``pictureThumbnailUrl`` - which is where that URL is spelled once, with the
    API base and the share token an ``<img src>`` cannot get for itself.
    """
    return [
        WorkflowSetCover(
            picture_id=cover.picture_id,
            version=ImageUtils.thumbnail_cache_version(
                cover.thumbnail_width,
                cover.thumbnail_height,
                cover.orientation,
                file_path=cover.file_path,
            ),
        )
        for cover in covers
    ]


def _comfyui_version(url: Optional[str]) -> Optional[str]:
    """The configured ComfyUI's version, or None: none set, down, or silent."""
    if not url:
        return None
    try:
        return probe_comfyui(url, timeout=1.0)["version"]
    except ValueError as exc:
        logger.info("Not asking ComfyUI for its version at %r: %s", url, exc)
        return None


def _version(text: str) -> tuple[int, ...]:
    """``"0.11.0"`` as ``(0, 11)``; a part that is not a number reads 0.

    Trailing zeros go, so ``"0.11"`` and ``"0.11.0"`` compare equal rather
    than the shorter tuple reading as older.
    """
    parts = [int(part) if part.isdigit() else 0 for part in text.split(".")]
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def _hand_made_set(entry: dict) -> HandMadeSet:
    """One ``attach_hand_made`` entry as the response model."""
    offer = entry.get("offer")
    return HandMadeSet(
        **{
            key: value for key, value in entry.items() if key not in ("covers", "offer")
        },
        covers=_cover_strip(entry["covers"]),
        offer=(
            MergeOffer(**{**offer, "covers": _cover_strip(offer["covers"])})
            if offer
            else None
        ),
    )


@contextmanager
def _workflow_set_errors():
    """The set service's refusals as HTTP answers."""
    try:
        yield
    # Logged at info, not warning: these are answers to the owner's request
    # (a set that is gone, a second checkpoint), not faults of the server, but
    # the log should still say what was refused and why.
    except WorkflowSetNotFoundError as exc:
        logger.info("Workflow set request answered 404: %s", exc)
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except WorkflowSetRefusedError as exc:
        logger.info("Workflow set request refused (409): %s", exc)
        raise HTTPException(status_code=409, detail=str(exc)) from exc


def _matched_name(row: dict) -> Optional[str]:
    """The known base model a checkpoint's filename simply IS, or ``None``.

    Only when the name the shelf would derive from the filename folds exactly
    to the row's own identified base model, and that identification is not a
    guess: a fine-tune called ``juggernaut_sdxl`` is not SDXL 1.0 by name, and a
    wrong fuzzy match must not show up in the name column as well.
    """
    canonical = row["base_model_canonical"]
    if (
        row["file_kind"] != FILE_CHECKPOINT
        or not canonical
        or row["base_model_source"]
        not in (SOURCE_USER, SOURCE_DECLARED, SOURCE_CIVITAI, SOURCE_FILENAME)
        or not row["filename"]
    ):
        return None
    return canonical if fold(derive_model_name(row["filename"])) == canonical else None


def _to_response(
    row: dict,
    locations: dict[int, list[dict]],
    attachments: dict[str, list[dict]],
    capabilities: dict[int, list[str]],
    picture_counts: dict[int, dict[str, int]],
    marks: dict[int, list[dict]],
    character_names: dict[int, str],
    hidden: set[int],
    suggestions: Optional[dict[int, KindSuggestion]] = None,
) -> ModelResponse:
    counts = picture_counts.get(int(row["id"]), {})
    suggestion = (suggestions or {}).get(int(row["id"]))
    attached = attachments.get(row["sha256"] or "", [])
    # A person's name stands in only on something a prompt calls up. A VAE can
    # be attached to a person too, and it has no trigger word to default.
    trigger_words, trigger_words_source = effective_trigger_words(
        row["trigger_words"],
        attached if row["file_kind"] in (FILE_ADAPTER, FILE_UNKNOWN) else [],
        character_names,
    )
    tile = model_tile(
        tile_canonical(row["base_model_canonical"], row["base_model"], row["filename"]),
        row["filename"],
        row["display_name"],
        checkpoint=row["file_kind"] == FILE_CHECKPOINT,
        adapter=row["file_kind"] == FILE_ADAPTER,
    )
    return ModelResponse(
        id=int(row["id"]),
        sha256=row["sha256"],
        hash_pending=bool(row["hash_pending"]),
        file_kind=row["file_kind"],
        kind=row["kind"],
        display_name=row["display_name"],
        filename=row["filename"],
        base_model=row["base_model"],
        base_model_folded=fold(row["base_model"]),
        base_model_canonical=row["base_model_canonical"],
        base_model_source=row["base_model_source"],
        matched_name=_matched_name(row),
        **(tile or {}),
        family=served_family(row),
        base_model_family=base_model_family(row),
        base_model_family_label=family_label(base_model_family(row)),
        quant=canonical_quant(row["quant"]),
        weights_id=row["weights_id"],
        trigger_words=trigger_words,
        trigger_words_source=trigger_words_source,
        provenance=row["provenance"],
        training_run_id=row["training_run_id"],
        training_step=row["training_step"],
        param_count=row["param_count"],
        file_size=row["file_size"],
        hashed_at=row["hashed_at"],
        stack_id=row["stack_id"],
        stack_position=row["stack_position"],
        run_key=row["run_key"],
        icon_sha256=row["icon_sha256"],
        added_at=row["created_at"],
        newest_file_mtime=row["newest_file_mtime"],
        member_count=row["member_count"],
        total_size=row["total_size"],
        newest_member_at=row["newest_member_at"],
        locations=[ModelLocation(**loc) for loc in locations.get(int(row["id"]), [])],
        attachments=[ModelAttachment(**att) for att in attached],
        capabilities=capabilities.get(int(row["id"]), []),
        pictures_verified=counts.get("verified", 0),
        pictures_by_filename=counts.get("by_filename", 0),
        hidden=int(row["id"]) in hidden,
        suggested_kind=suggestion.kind if suggestion else None,
        suggested_by=suggestion.workflows if suggestion else 0,
        suggested_fields=list(suggestion.fields) if suggestion else [],
        kind_decided=bool(row["file_kind_decided"]),
        set_verdicts=[
            ModelSetVerdictMark(**mark) for mark in marks.get(int(row["id"]), [])
        ],
    )


def create_router(server) -> APIRouter:
    """Create the adapter/checkpoint read router.

    Args:
        server: The Server instance, for ``hub`` (the model tables) and ``vault``
            (the attachments).

    Returns:
        The configured router.
    """
    router = APIRouter()

    def _build_list(
        file_kinds: tuple[str, ...],
        *,
        base_model: Optional[str],
        family: Optional[str] = None,
        kind: Optional[str],
        q: Optional[str],
        character_id: Optional[int],
        set_id: Optional[int],
        sort: str = DEFAULT_SORT,
        direction: str = DEFAULT_DIRECTION,
    ) -> list[ModelResponse]:
        """The shared body of both list routes: three queries, whatever the size."""
        if character_id is not None and set_id is not None:
            raise HTTPException(
                status_code=400, detail="Give character_id or set_id, not both."
            )

        rows = fetch_models(
            server.hub,
            file_kinds,
            base_model=base_model,
            kind=kind,
            q=q,
            sort=sort,
            direction=direction,
        )

        if family is not None:
            # In Python: the family is folded from the identified base model,
            # which SQL cannot do. A value naming no family matches nothing.
            wanted = family_named(family)
            rows = [row for row in rows if wanted and base_model_family(row) == wanted]

        if character_id is not None or set_id is not None:
            entity_type = ENTITY_CHARACTER if character_id is not None else ENTITY_SET
            entity_id = character_id if character_id is not None else set_id
            allowed = attached_hashes(server.vault, entity_type, int(entity_id))
            # Intersected in Python rather than pushed into the hub query as an
            # IN list: the two tables live in different SQLite files, and a list
            # of attachment hashes would also meet the bound-parameter limit on
            # a well-used character.
            rows = [row for row in rows if row["sha256"] in allowed]

        if not rows:
            return []
        # Hoisted deliberately: all three are whole-page lookups, so calling
        # them inside the comprehension would be the N+1 this route exists to
        # avoid.
        locations = fetch_locations(server.hub)
        attachments = fetch_attachments(server.vault)
        capabilities = fetch_capabilities(server.hub)
        picture_counts = fetch_picture_counts(server.hub, server.vault)
        marks = fetch_model_marks(server.hub)
        character_names = fetch_character_names(server.vault)
        hidden = set(hidden_model_ids(server.hub, server.vault.library_uuid))
        # Only the kinds a suggestion can re-file, so a list of adapters asks
        # the hub nothing more.
        suggestions = kind_suggestions(
            server.hub,
            [int(row["id"]) for row in rows if row["file_kind"] in REFILEABLE_KINDS],
        )
        return [
            _to_response(
                row,
                locations,
                attachments,
                capabilities,
                picture_counts,
                marks,
                character_names,
                hidden,
                suggestions,
            )
            for row in rows
        ]

    @router.get(
        "/adapters",
        summary="List adapters on the shelf",
        description=(
            "Every adapter registered on this machine, with each copy's location "
            "and the characters/sets in the active library that use it. "
            "`file_kind` swaps in the other hash-addressable kinds instead: "
            "`unknown` for the unclassified files, `vae`, `text_encoder`, "
            "`controlnet` and `upscaler` for the support files a generation "
            "graph loads beside a checkpoint, "
            "`engine` for the models PixlStash downloads for itself. None of "
            "them is ever folded into /checkpoints. `base_model=UNASSIGNED` "
            "selects the rows that record no base model."
        ),
        tags=["model_shelf"],
        response_model=AdapterListResponse,
    )
    def list_adapters(
        request: Request,
        file_kind: str = Query(
            FILE_ADAPTER,
            description=(
                "`adapter` (default), `unknown`, `vae`, `text_encoder`, "
                "`controlnet`, `upscaler` or `engine`. Checkpoints have their "
                "own route."
            ),
        ),
        base_model: Optional[str] = Query(
            None,
            description=(
                "Exact match on the recorded base model, or `UNASSIGNED` for the "
                "rows that record none. Omit for all."
            ),
        ),
        base_model_family: Optional[str] = Query(
            None,
            description=(
                "Only adapters whose base model is in this family, named by "
                "the family (`krea2`), its label (`Krea 2`) or any base model "
                "in it (`Krea 2 Turbo`). Filename guesses included, as "
                "`base_model_family` on the rows. Omit for all."
            ),
        ),
        kind: Optional[str] = Query(
            None, description="Adapter algorithm, e.g. `lora` or `lokr`."
        ),
        character_id: Optional[int] = Query(
            None, description="Only adapters attached to this character."
        ),
        set_id: Optional[int] = Query(
            None, description="Only adapters attached to this picture set."
        ),
        q: Optional[str] = Query(
            None,
            description="Substring of the display name, filename or trigger words.",
        ),
        sort: SortKey = Query(
            DEFAULT_SORT,
            description=(
                "`added_at` (default), `file_mtime`, `name`, `size` or "
                "`base_model`. A stacked row sorts by its stack's total size and "
                "its newest member's date, which is what it displays. Rows with "
                "no value for the key sort last in both directions."
            ),
        ),
        direction: SortDirection = Query(
            DEFAULT_DIRECTION,
            description="`desc` (default, newest/largest first) or `asc`.",
        ),
    ):
        server.auth.ensure_secure_when_required(request)
        if file_kind not in ADAPTER_BLOCK_FILE_KINDS:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"file_kind must be one of {list(ADAPTER_BLOCK_FILE_KINDS)}; "
                    "checkpoints are served by GET /checkpoints."
                ),
            )
        return AdapterListResponse(
            adapters=_build_list(
                (file_kind,),
                base_model=base_model,
                family=base_model_family,
                kind=kind,
                q=q,
                character_id=character_id,
                set_id=set_id,
                sort=sort,
                direction=direction,
            )
        )

    @router.get(
        "/adapters/{sha256}",
        summary="One adapter by hash",
        description=(
            "Resolves on the interop identity, so it answers for an unclassified "
            "file too. A checkpoint is deliberately not reachable here: it may "
            "have no hash yet, so its block addresses rows by id instead."
        ),
        tags=["model_shelf"],
        response_model=ModelResponse,
    )
    def get_adapter(sha256: str, request: Request):
        server.auth.ensure_secure_when_required(request)
        row = fetch_model_by_hash(server.hub, sha256)
        if row is None:
            raise HTTPException(status_code=404, detail="No such adapter.")
        if row["file_kind"] == FILE_CHECKPOINT:
            raise HTTPException(
                status_code=404,
                detail="That hash is a checkpoint; see GET /checkpoints.",
            )
        return _to_response(
            row,
            fetch_locations(server.hub, int(row["id"])),
            fetch_attachments(server.vault, sha256=sha256),
            fetch_capabilities(server.hub, int(row["id"])),
            fetch_picture_counts(server.hub, server.vault),
            fetch_model_marks(server.hub),
            fetch_character_names(server.vault),
            set(hidden_model_ids(server.hub, server.vault.library_uuid)),
            kind_suggestions(server.hub, [int(row["id"])]),
        )

    @router.get(
        "/adapters/{sha256}/file",
        summary="Download one adapter's bytes",
        description=(
            "Serves the file itself, so a generator on another machine can use "
            "an adapter this one catalogues instead of being told where it "
            "would be. The route beside it returns `locations[].folder_path` "
            "and `relpath`, which are **this** host's paths and mean nothing on "
            "the machine that asked.\n\n"
            "Addressed by content hash and by nothing else: the caller names no "
            "path, and the only files reachable here are the ones the scanner "
            "registered. The copy served is a `present` one - a hash the shelf "
            "knows but has no reachable copy of is a 409, not a 404, because "
            "the adapter exists and the file does not.\n\n"
            "**The digest is the caller's to verify.** The bytes are streamed "
            "from disk and are not re-hashed on the way out: that would read "
            "every byte twice on every request, and the caller already has the "
            "hash it asked by."
        ),
        tags=["model_shelf"],
        response_class=StreamingResponse,
        responses={200: {"content": {"application/octet-stream": {}}}},
    )
    def get_adapter_file(sha256: str, request: Request):
        server.auth.ensure_secure_when_required(request)
        row = fetch_model_by_hash(server.hub, sha256)
        if row is None:
            raise HTTPException(status_code=404, detail="No such adapter.")
        if row["file_kind"] == FILE_CHECKPOINT:
            # Same refusal as the detail route beside it, for the same reason:
            # a checkpoint is not addressable by hash on this block.
            raise HTTPException(
                status_code=404,
                detail="That hash is a checkpoint; see GET /checkpoints.",
            )

        model_id = int(row["id"])
        for location in fetch_locations(server.hub, model_id).get(model_id, []):
            path = _present_copy([location])
            if path is None:
                continue
            # Streamed from the descriptor the scan's size and mtime were checked
            # on, so a link repointed since the scan is not followed to another
            # file.
            try:
                handle = open_unchanged(path, row["file_size"], location["file_mtime"])
            except OSError as exc:
                logger.warning("Not serving %s: %s", path, exc)
                continue
            break
        else:
            raise HTTPException(
                status_code=409,
                detail=(
                    "This adapter is on the shelf but no copy of it is readable "
                    "on this machine right now."
                ),
            )
        # `attachment`, and not because a browser is expected here. A
        # disposition of `attachment` is what stops any of these bytes being
        # rendered as a document on our own origin.
        disposition = content_disposition(
            "attachment", row["filename"] or os.path.basename(path)
        )
        return StreamingResponse(
            _read_chunks(handle),
            media_type="application/octet-stream",
            headers={
                "Content-Disposition": disposition,
                "Content-Length": str(row["file_size"]),
                "X-Content-Type-Options": "nosniff",
            },
        )

    @router.get(
        "/checkpoints",
        summary="List checkpoints on the shelf",
        description=(
            "The same query as /adapters, filtered to `file_kind='checkpoint'`. "
            "`sha256` is null until MissingCheckpointHashFinder has read the "
            "file, so `id` is the identifier to hold on to. Unclassified files "
            "are never returned here."
        ),
        tags=["model_shelf"],
        response_model=CheckpointListResponse,
    )
    def list_checkpoints(
        request: Request,
        base_model: Optional[str] = Query(
            None, description="Exact match, or `UNASSIGNED` for the rows with none."
        ),
        q: Optional[str] = Query(
            None, description="Substring of the display name or filename."
        ),
        sort: SortKey = Query(DEFAULT_SORT, description="Same five keys as /adapters."),
        direction: SortDirection = Query(
            DEFAULT_DIRECTION, description="`desc` (default) or `asc`."
        ),
    ):
        server.auth.ensure_secure_when_required(request)
        return CheckpointListResponse(
            shelf=shelf_uuid(server.hub),
            checkpoints=_build_list(
                (FILE_CHECKPOINT,),
                base_model=base_model,
                kind=None,
                q=q,
                character_id=None,
                set_id=None,
                sort=sort,
                direction=direction,
            ),
        )

    @router.get(
        "/models/base-models",
        summary="Completion targets for the base-model field",
        description=(
            "`base_model` is free text and stays that way, so this constrains "
            "nothing - it is what the *Set base model* field completes against. "
            "The list is the canonical labels `known_base_models` ships (so the "
            "field is useful on a fresh install) plus every distinct string "
            "already recorded here that folds to none of them, deduplicated so "
            "a user who typed `sdxl` sees `SDXL 1.0` once.\n\n"
            "Whole list, no prefix parameter: it is a few dozen strings, the "
            "field filters it as the user types, and one fetch beats a request "
            "per keystroke."
        ),
        tags=["model_shelf"],
        response_model=BaseModelCompletionsResponse,
    )
    def list_base_model_completions(request: Request):
        server.auth.ensure_secure_when_required(request)
        return BaseModelCompletionsResponse(
            base_models=completions(extra=fetch_distinct_base_models(server.hub))
        )

    @router.put(
        "/adapters/{sha256}/attachments",
        summary="Set which characters and sets use an adapter",
        description=(
            "Replaces the adapter's whole attachment set with the one given, in "
            "one transaction. This is the assignment path an external import "
            "lands on: it addresses the adapter by its interop hash, so it works "
            "for a file that arrived from anywhere. Every entity id is checked "
            "against this library before anything is written."
        ),
        tags=["model_shelf"],
        response_model=AttachmentsResponse,
    )
    def put_adapter_attachments(
        sha256: str,
        request: Request,
        attachments: list[ModelAttachmentRequest] = Body(
            ...,
            max_length=MAX_ATTACHMENTS_PER_MODEL,
            description=(
                "The complete set of characters and sets that use this adapter. "
                "An empty list detaches it from everything. At most "
                f"{MAX_ATTACHMENTS_PER_MODEL} entries: each one is a lookup "
                "inside the immediate write transaction, so a longer list "
                "would stall every other write behind it."
            ),
        ),
    ):
        server.auth.ensure_secure_when_required(request)
        row = fetch_model_by_hash(server.hub, sha256)
        if row is None:
            raise HTTPException(status_code=404, detail="No such adapter.")
        if row["file_kind"] == FILE_ENGINE:
            # Unreachable today - nothing hashes an engine, so it has no
            # sha256 to be addressed by - but the rule should not rest on
            # that staying true.
            raise HTTPException(
                status_code=409,
                detail=(
                    "An engine PixlStash downloaded for itself is not "
                    "something a character uses."
                ),
            )
        if row["file_kind"] == FILE_CHECKPOINT:
            # Attachment means "this character uses this LoRA". A base model is
            # not something a character uses in that sense, and the table is
            # keyed by a hash a checkpoint may not even have yet.
            raise HTTPException(
                status_code=400, detail="A checkpoint cannot be attached to an entity."
            )

        unknown_types = {
            att.entity_type
            for att in attachments
            if att.entity_type not in ENTITY_TYPES
        }
        if unknown_types:
            raise HTTPException(
                status_code=400,
                detail=f"entity_type must be one of {list(ENTITY_TYPES)}.",
            )

        try:
            stored = replace_attachments(
                server.vault,
                sha256,
                [(att.entity_type, att.entity_id) for att in attachments],
            )
        except UnknownAttachmentEntityError as exc:
            # 404 rather than 400: the id names nothing in this library, which is
            # the same answer every other by-id route gives.
            raise HTTPException(status_code=404, detail=str(exc)) from exc

        logger.info(
            "Adapter %s attachments set to %d entity/entities.", sha256, len(stored)
        )
        return AttachmentsResponse(
            sha256=sha256,
            attachments=[ModelAttachment(**att) for att in stored],
        )

    @router.patch(
        "/models",
        summary="Correct what the shelf records about one or more models",
        description=(
            "Four of the shelf's verbs on one route, because all of them "
            "write a curated column and differ only in which one: **Rename** "
            "(`display_name`, one model or one stack), **Set base model** "
            "(`base_model`), "
            "**Set kind** (`kind`, `file_kind`, `capabilities`, "
            "`suggest_kind`) and **Set trigger words** (`trigger_words`). Only the "
            "fields present in the body are written, so setting a base model "
            "across a selection cannot blank the names in it.\n\n"
            "Every column here is upserted with `COALESCE` by the folder "
            "scanner, so a correction made through this route survives every "
            "later scan rather than being re-derived away."
        ),
        tags=["model_shelf"],
        response_model=ModelEditResponse,
    )
    def edit_models(
        request: Request,
        payload: ModelEditRequest = Body(...),
    ):
        server.auth.ensure_secure_when_required(request)
        # `capabilities` rides with the columns and is not one: it is the
        # complete set for a second table, and `update_models` splits it back
        # out. Named here rather than added to `CURATABLE_FIELDS`, which is what
        # the UPDATE's column list is built from. `suggest_kind` likewise: it
        # writes the owner's mark, not a curated column.
        writable = (*CURATABLE_FIELDS, "capabilities", "suggest_kind")
        sent = [field for field in writable if field in payload.model_fields_set]
        if not sent:
            raise HTTPException(
                status_code=400,
                detail=f"Name at least one of {list(writable)} to write.",
            )
        changes = {field: getattr(payload, field) for field in sent}

        if changes.get("capabilities") is not None:
            unknown = [
                capability
                for capability in changes["capabilities"]
                if capability not in CURATABLE_CAPABILITIES
            ]
            if unknown:
                # Closed and checked here, like `file_kind`: `model_capability`
                # carries no CHECK, and a typo stored silently would head a
                # feature group nothing else in the app has ever heard of.
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"{unknown} is not a feature; use "
                        f"{list(CURATABLE_CAPABILITIES)}."
                    ),
                )

        ids = payload.ids
        if "display_name" in changes:
            ids = _rename_targets(ids)
        if ids is None:
            # A name is a fact about one file, or about one stack: a run's
            # members share its name, and renaming its collapsed row names
            # the run. Applying one across any other selection would give
            # every row the same name, which is not a rename anyone asked for
            # and cannot be undone.
            raise HTTPException(
                status_code=400,
                detail=(
                    "display_name can only be set on one model, or on the "
                    "members of one stack, at a time."
                ),
            )
        if (
            changes.get("file_kind") is not None
            and changes["file_kind"] not in FILE_KINDS
        ):
            raise HTTPException(
                status_code=400, detail=f"file_kind must be one of {list(FILE_KINDS)}."
            )
        if "suggest_kind" in changes and changes["suggest_kind"] is None:
            raise HTTPException(
                status_code=400, detail="suggest_kind must be true or false."
            )
        if "file_kind" in changes and changes["file_kind"] is None:
            # Every file is *something*, and `unknown` is how the shelf says so.
            # A null here would leave a row that no list block matches.
            raise HTTPException(
                status_code=400,
                detail="file_kind cannot be cleared; use 'unknown'.",
            )

        _refuse_builtin_engines(ids)
        _refuse_impossible_adapters(ids, changes)

        updated = update_models(server.hub, ids, changes)
        logger.info(
            "Shelf edit wrote %s on %d model(s).", ", ".join(sent), len(updated)
        )
        return ModelEditResponse(updated=updated, fields=sent)

    def _rename_targets(ids: list[int]) -> list[int] | None:
        """The models a rename of ``ids`` writes, or None to refuse it.

        One id is that model. Several are accepted only when every one that
        exists is a member of the same stack, and then the name goes to the
        WHOLE stack: the shelf draws a run as one row and sends the members it
        shows, and a filter can hide some. Naming only those would leave the
        hidden ones under the old name, and the row would show it again once
        the filter is cleared. Ids that name no row add no stack of their own.
        """
        unique = list(dict.fromkeys(ids))
        if len(unique) <= 1:
            return unique
        placeholders = ", ".join("?" for _ in unique)
        stacks = server.hub.fetchall(
            f"SELECT DISTINCT stack_id FROM model WHERE id IN ({placeholders})",
            tuple(unique),
        )
        if len(stacks) != 1 or stacks[0]["stack_id"] is None:
            return None
        return [
            int(row["id"])
            for row in server.hub.fetchall(
                "SELECT id FROM model WHERE stack_id = ?", (stacks[0]["stack_id"],)
            )
        ]

    def _refuse_builtin_engines(ids: list[int]) -> None:
        """Refuse any verb aimed at a model PixlStash downloaded for itself.

        Engines are on the shelf for completeness - so the owner can see what is
        on their disk and what it costs - not to be curated. Renaming our own
        tagger would make the shelf lie about it, correcting its kind would
        overrule a fact we declared, assigning a tagger to a character means
        nothing, and forgetting one only makes the next start-up declare it
        again.

        409 rather than 403, the same reasoning the managed store's DELETE uses:
        the caller is authorized and the request is well formed, and what refuses
        it is what the target IS.
        """
        placeholders = ", ".join("?" for _ in ids)
        blocked = [
            dict(row)
            for row in server.hub.fetchall(
                f"SELECT id, display_name FROM model "
                f"WHERE id IN ({placeholders}) AND file_kind = ?",
                (*ids, FILE_ENGINE),
            )
        ]
        if not blocked:
            return
        first = blocked[0]["display_name"] or "an engine"
        raise HTTPException(
            status_code=409,
            detail=(
                f"{len(blocked)} of these are engines PixlStash downloaded for "
                f"itself ({first}). They are listed so you can see them, not "
                "curated."
            ),
        )

    def _refuse_impossible_adapters(ids: list[int], changes: dict) -> None:
        """Refuse a correction the hub's own CHECK constraints would reject.

        ``model`` carries ``CHECK (file_kind <> 'adapter' OR sha256 IS NOT
        NULL)`` and the same for ``kind``. Left to SQLite a violation surfaces
        as a 500 naming ``CHECK constraint failed``, which tells the owner
        nothing about the file they picked.

        Decided on the **post-write** state rather than on the body, because
        three different bodies reach the same violation and only one of them
        mentions ``file_kind`` at all:

        * ``{"file_kind": "adapter"}`` on an unhashed or algorithm-less row;
        * ``{"kind": null}`` on a row that is *already* an adapter, which names
          no ``file_kind`` and so never looked like this guard's business;
        * ``{"kind": null, "file_kind": "adapter"}``, which passed a guard that
          read the *stored* kind instead of the one about to be written.

        Taking the effective value of each column collapses all three into one
        condition.
        """
        if "file_kind" not in changes and "kind" not in changes:
            # Nothing else a caller may write can reach either constraint.
            return
        placeholders = ", ".join("?" for _ in ids)
        blocked = []
        for row in server.hub.fetchall(
            f"SELECT id, filename, sha256, kind, file_kind FROM model "
            f"WHERE id IN ({placeholders})",
            tuple(ids),
        ):
            file_kind = changes.get("file_kind", row["file_kind"])
            if file_kind != FILE_ADAPTER:
                continue
            if row["sha256"] is None:
                blocked.append((row["filename"], "has not been hashed yet"))
            elif changes.get("kind", row["kind"]) is None:
                blocked.append(
                    (
                        row["filename"],
                        "would be left with no algorithm recorded; name one "
                        "with `kind`",
                    )
                )
        if not blocked:
            return
        filename, reason = blocked[0]
        raise HTTPException(
            status_code=400,
            detail=(
                f"{len(blocked)} file(s) cannot be an adapter: {filename!r} {reason}."
            ),
        )

    @router.post(
        "/models/base-model-lookup",
        summary="Fill empty base models from Civitai, by file hash",
        description=(
            "The shelf's one outbound verb, run only when the owner asks. For "
            "each selected adapter or checkpoint with no base model and no "
            "ruling from the owner, sends the file's SHA-256 - and nothing "
            "else - to Civitai's by-hash lookup and writes the `baseModel` it "
            "answers into `base_model`, with `base_model_source` `civitai`. A "
            "base model the owner set or cleared is never touched, including "
            "one set while the lookup runs.\n\n"
            "Synchronous and sequential. The first network failure stops the "
            "batch and the rest come back under `not_asked`. Refused with 409 "
            "on the public demo (`PIXLSTASH_DEMO_MODE`), which must not make "
            "outbound calls on a visitor's click, and for a built-in engine."
        ),
        tags=["model_shelf"],
        response_model=BaseModelLookupResponse,
    )
    def lookup_base_models(
        request: Request,
        payload: BaseModelLookupRequest = Body(...),
    ):
        server.auth.ensure_secure_when_required(request)
        if os.environ.get("PIXLSTASH_DEMO_MODE", "").strip():
            raise HTTPException(
                status_code=409,
                detail="The demo does not look models up online.",
            )
        _refuse_builtin_engines(payload.ids)
        return fill_base_models_online(server.hub, payload.ids)

    @router.post(
        "/models/forget",
        summary="Forget models whose files are gone",
        description=(
            "The fifth verb, and the only shelf operation that destroys "
            "curation: the row goes and takes its name, base model, kind and "
            "trigger words with it. Forgetting a folder only tombstones, which "
            "is why that needs no prompt and this one does.\n\n"
            "**Gated on the row's state, never on how many were selected.** A "
            "model is forgettable only when no copy of it is `present` or "
            "`unreachable` - the second is the "
            "we-could-not-look state, and acting on it would let one call wipe "
            "the curation for a drive that is merely unplugged. Ids that fail "
            "the gate come back under `refused` with a reason rather than "
            "failing the call, because a selection is made against a list that "
            "may be seconds old.\n\n"
            "A 409 while a move, an import or a delete is running: the import may "
            "be filling the stack one of these models is in."
        ),
        tags=["model_shelf"],
        response_model=ModelForgetResponse,
    )
    def forget_shelf_models(
        request: Request,
        payload: ModelForgetRequest = Body(...),
    ):
        server.auth.ensure_secure_when_required(request)
        with shelf_slot():
            forgotten, refused = forget_models(server.hub, payload.ids)
        logger.info(
            "Shelf forgot %d model(s); %d refused.", len(forgotten), len(refused)
        )
        return ModelForgetResponse(
            forgotten=forgotten,
            refused=[ForgetRefusal(**item) for item in refused],
        )

    @router.put(
        "/models/hidden",
        summary="Hide or show models in this library",
        description=(
            "Which models the ACTIVE library leaves off its shelf and out of "
            "every list that offers a model to pick. Per library: a model "
            "hidden here is still shown in another library. Nothing else "
            "changes: no file, no row and no set member is touched, and a "
            "workflow or a recipe that already uses a hidden model still runs "
            "with it. An id that names no model is skipped. Returns every "
            "model the library now hides, so the client can draw from one "
            "answer."
        ),
        tags=["model_shelf"],
        response_model=ModelsHiddenResponse,
    )
    def put_models_hidden(request: Request, payload: ModelsHiddenRequest = Body(...)):
        server.auth.ensure_secure_when_required(request)
        return ModelsHiddenResponse(
            hidden_models=set_models_hidden(
                server.hub,
                server.vault.library_uuid,
                payload.ids,
                payload.hidden,
            )
        )

    @router.post(
        "/models/companions",
        summary="What deleting models would leave behind",
        description=(
            "Given the models about to be deleted, which VAEs and text "
            "encoders they ran with no recipe pairs with any kept model "
            "(`orphaned`), which are still used by a model staying on the "
            "shelf (`shared`), and which cannot be told apart from another "
            "file of the same name (`unknown`). Also which of the deleted "
            "support files a kept model still runs with (`in_use`).\n\n"
            "The evidence is the recipes the hub has read from pictures, in "
            "every library: models in one recipe ran together. **A model no "
            "recipe names is reported under `no_evidence`**, never as unused. "
            "Changes nothing."
        ),
        tags=["model_shelf"],
        response_model=ModelCompanionsResponse,
    )
    def shelf_model_companions(
        request: Request,
        payload: ModelCompanionsRequest = Body(...),
    ):
        server.auth.ensure_secure_when_required(request)
        return ModelCompanionsResponse(**fetch_companions(server.hub, payload.ids))

    @router.get(
        "/models/workflow-sets",
        summary="Which models have actually run together",
        description=(
            "One entry per **combination**: the exact set of shelf models one "
            "or more recipes bound together, plus `missing`, the base models "
            "they load that the shelf does not hold (so `models` may be empty), "
            "with the kept pictures they made. "
            "A model appears in every combination it has run in, so membership "
            "overlaps and is stored nowhere - the evidence is a self-join over "
            "`workflow_recipe_asset`, which is read here and nowhere written, "
            "plus the ComfyUI runs stored in "
            "`comfyui_history_model` (`history_runs`, counted apart).\n\n"
            "**Co-occurrence is evidence; its absence is not.** Two models in "
            "one recipe proves they ran together. Two models never seen "
            "together proves nothing, so nothing is withheld for lacking a "
            "pairing. A combination with no base model, on the shelf or "
            "missing, is still listed but is no set, so the ids in no "
            "combination WITH a base come back under `no_set` rather than "
            "being dropped - an id can be in both. A member the evidence could only reach "
            "by a basename two shelf rows share is flagged `ambiguous` and "
            "still listed.\n\n"
            "Pictures are scoped to the active library, unlike "
            "`POST /models/companions`, which counts every recipe the hub "
            "holds: that one keeps a file some other library needs, this one "
            "draws what the library in front of the reader has made - or has "
            "run in ComfyUI (the stored history rows; "
            "ComfyUI need not be running). Changes nothing."
        ),
        tags=["model_shelf"],
        response_model=WorkflowSetsResponse,
    )
    def list_workflow_sets(request: Request):
        server.auth.ensure_secure_when_required(request)
        found = _workflow_sets()
        checks = fetch_set_checks(server.hub, server.vault, found)
        return WorkflowSetsResponse(
            combinations=[
                WorkflowSetCombination(
                    key=combination["key"],
                    models=[
                        WorkflowSetMember(**member) for member in combination["models"]
                    ],
                    missing=[
                        WorkflowSetMissingBase(**entry)
                        for entry in combination["missing"]
                    ],
                    recipes=combination["recipes"],
                    history_runs=combination["history_runs"],
                    picture_count=combination["picture_count"],
                    covers=_cover_strip(combination["covers"]),
                    covered_by=combination["covered_by"],
                    workflows=[
                        WorkflowSetCombinationWorkflow(**entry)
                        for entry in combination.get("workflows", [])
                    ],
                    last_used_at=combination.get("last_used_at"),
                    latest=[
                        WorkflowSetLatestPicture(**entry)
                        for entry in combination.get("latest", [])
                    ],
                )
                for combination in found["combinations"]
            ],
            no_set=found["no_set"],
            hand_made=[_hand_made_set(entry) for entry in found["hand_made"]],
            set_checks=[WorkflowSetCheck(**check) for check in checks],
            hidden_sets=hidden_set_keys(server.hub, server.vault.library_uuid),
            hidden_models=hidden_model_ids(server.hub, server.vault.library_uuid),
            templates_new_ready=template_rows(server.hub, found["hand_made"])[
                "new_ready"
            ],
        )

    @router.get(
        "/models/workflow-templates",
        summary="ComfyUI's workflow templates against the shelf",
        description=(
            "Every ComfyUI workflow template that downloads files, from the "
            "list PixlStash ships (built from ComfyUI's templates package, "
            "never fetched at runtime), with each file matched to the shelf by "
            "name, another quant counting. One row per head file (the "
            "checkpoint or diffusion model a set is built around), its "
            "templates as variants with the default first. `covered_by` names "
            "a hand-made set that already covers a template, by the merge "
            "offer's rule or because it was made from it; `new` is a complete, "
            "uncovered template whose head arrived through the Downloads "
            "folder in the last 24 hours. Asks the configured ComfyUI for its "
            "version (one second at most) to flag templates that need a newer "
            "one. Changes nothing."
        ),
        tags=["model_shelf"],
        response_model=WorkflowTemplatesResponse,
    )
    def list_workflow_templates(request: Request):
        server.auth.ensure_secure_when_required(request)
        found = template_rows(server.hub, _set_contents())
        user = server.auth.get_user_for_request(request)
        comfyui_version = _comfyui_version(getattr(user, "comfyui_url", None))
        if comfyui_version:
            for row in found["rows"]:
                for variant in row["variants"]:
                    wanted = variant["min_comfyui_version"]
                    if wanted and _version(wanted) > _version(comfyui_version):
                        variant["needs_comfyui"] = wanted
        return WorkflowTemplatesResponse(**found, comfyui_version=comfyui_version)

    def _workflow_sets() -> dict:
        found = attach_hand_made(
            server.hub, fetch_workflow_sets(server.hub, server.vault)
        )
        attach_template_offers(server.hub, found["hand_made"])
        return found

    def _set_contents() -> list[dict]:
        """The hand-made sets and the models each holds, read without pictures:
        their picture counts and covers are empty."""
        found = attach_hand_made(server.hub, fetch_workflow_sets(server.hub, None))
        return found["hand_made"]

    def _one_set(set_id: int, seen: bool = False) -> HandMadeSet:
        # ponytail: the whole evidence read for one set's counts; a mutation is
        # one click, so this is paid per gesture, never per row.
        for entry in _workflow_sets()["hand_made"]:
            if entry["id"] == set_id:
                fresh = [m for m in entry["members"] if m["new"]]
                if seen and fresh:
                    # A set just made from a card has seen what it was made
                    # from: nothing in it is new to the owner.
                    mark_seen(server.hub, set_id, [m["sha256"] for m in fresh])
                    for member in fresh:
                        member["new"] = False
                return _hand_made_set(entry)
        raise HTTPException(status_code=404, detail=f"No workflow set {set_id}.")

    @router.put(
        "/models/workflow-sets/hidden",
        summary="Hide or show workflow sets in this library",
        description=(
            "Which sets the ACTIVE library leaves out of the grid. The key is "
            "the set's own - `model:<head id>` for a set from pictures (or "
            "`missing:<filename>` when its head is off the shelf), `hand:<id>` "
            "for a hand-made set - so a derived set and a hand-made one are "
            "hidden the same way. Per library: a set hidden "
            "here is still shown in another library, and hiding one thing "
            "never touches a member or a file. Returns every set the library "
            "now hides, so the client can draw the grid from one answer."
        ),
        tags=["model_shelf"],
        response_model=WorkflowSetHiddenResponse,
    )
    def put_workflow_sets_hidden(
        request: Request, payload: WorkflowSetHiddenRequest = Body(...)
    ):
        server.auth.ensure_secure_when_required(request)
        return WorkflowSetHiddenResponse(
            hidden_sets=set_sets_hidden(
                server.hub,
                server.vault.library_uuid,
                payload.keys,
                payload.hidden,
            )
        )

    @router.post(
        "/models/workflow-sets",
        status_code=201,
        summary="Make a workflow set by hand",
        description=(
            "A set of shelf models the owner says work together: any number "
            "of checkpoints (a Wan 2.2 high/low pair loads two), text "
            "encoders, VAEs, LoRAs and others, no order. May be empty or "
            "unnamed. A member named by `sha256` need not be on the shelf, "
            "which is how an undo of a delete puts a set back whole. An "
            "engine, a file still being hashed, and a checkpoint slot for a "
            "file of another kind are refused (409). `template` records the "
            "ComfyUI template it was made from. Touches no file."
        ),
        tags=["model_shelf"],
        response_model=HandMadeSet,
    )
    def create_workflow_set(
        request: Request, payload: WorkflowSetCreateRequest = Body(...)
    ):
        server.auth.ensure_secure_when_required(request)
        with _workflow_set_errors():
            set_id = create_set(
                server.hub,
                payload.name,
                [member.model_dump() for member in payload.members],
                cloned=payload.cloned,
                template=payload.template,
                declined=payload.declined,
                replaces=payload.replaces,
            )
        return _one_set(set_id, seen=payload.seen)

    @router.patch(
        "/models/workflow-sets/{set_id}",
        summary="Rename a workflow set",
        description="Null or blank clears the name.",
        tags=["model_shelf"],
        response_model=HandMadeSet,
    )
    def rename_workflow_set(
        set_id: int, request: Request, payload: WorkflowSetRenameRequest = Body(...)
    ):
        server.auth.ensure_secure_when_required(request)
        with _workflow_set_errors():
            rename_set(server.hub, set_id, payload.name)
        return _one_set(set_id)

    @router.delete(
        "/models/workflow-sets/{set_id}",
        summary="Delete a workflow set",
        description=(
            "Drops the set and nothing else: no file, no shelf row. Returns "
            "the set as it was, so posting it back undoes the delete."
        ),
        tags=["model_shelf"],
        response_model=WorkflowSetDeleteResponse,
    )
    def delete_workflow_set(set_id: int, request: Request):
        server.auth.ensure_secure_when_required(request)
        with _workflow_set_errors():
            snapshot = delete_set(server.hub, set_id)
        return WorkflowSetDeleteResponse(
            deleted=DeletedWorkflowSet(**_hand_made_set(snapshot).model_dump())
        )

    @router.post(
        "/models/workflow-sets/{set_id}/members",
        summary="Add models to a workflow set",
        description=(
            "A member already in the set is left as it is and not reported "
            "under `added`. All or nothing: one refused member (409) adds none."
        ),
        tags=["model_shelf"],
        response_model=WorkflowSetMembersResponse,
    )
    def add_workflow_set_members(
        set_id: int, request: Request, payload: WorkflowSetMembersRequest = Body(...)
    ):
        server.auth.ensure_secure_when_required(request)
        with _workflow_set_errors():
            added, undeclined = add_members(
                server.hub, set_id, [member.model_dump() for member in payload.members]
            )
        return WorkflowSetMembersResponse(
            set=_one_set(set_id), added=added, undeclined=undeclined
        )

    @router.post(
        "/models/workflow-sets/{set_id}/members/remove",
        summary="Take models out of a workflow set",
        description=(
            "By sha256. An emptied set is kept. A model the pictures on the "
            "set's checkpoint ran with is also put on its removed list, or it "
            "would come straight back. `removed` carries each slot and label "
            "of the rows taken out, so re-adding them by sha256 undoes the "
            "remove (the re-add takes them off the removed list)."
        ),
        tags=["model_shelf"],
        response_model=WorkflowSetRemoveResponse,
    )
    def remove_workflow_set_members(
        set_id: int, request: Request, payload: WorkflowSetRemoveRequest = Body(...)
    ):
        server.auth.ensure_secure_when_required(request)
        with _workflow_set_errors():
            removed = remove_members(server.hub, set_id, payload.sha256)
            # A model the pictures on the set's checkpoint ran with would come
            # straight back from the base: removing it is keeping it out
            # (#1972). An undo's re-add takes it off the list again.
            entry = next((e for e in _set_contents() if e["id"] == set_id), None)
            if entry is None:
                # Deleted between the member write and this read.
                raise HTTPException(
                    status_code=404, detail=f"No workflow set {set_id}."
                )
            wanted = {sha.lower() for sha in payload.sha256}
            still = {
                m["sha256"].lower()
                for m in entry["members"]
                if m["origin"] == "pictures" and m["sha256"].lower() in wanted
            }
            if still:
                set_declines(
                    server.hub,
                    set_id,
                    sorted({d.lower() for d in entry["declined"]} | still),
                )
        return WorkflowSetRemoveResponse(
            set=_one_set(set_id),
            removed=[RemovedWorkflowSetMember(**row) for row in removed],
        )

    @router.put(
        "/models/workflow-sets/{set_id}/declines",
        summary="Set the models removed from a workflow set",
        description=(
            "Replaces the list of models (by sha256) the owner removed from the "
            "set: a model on it stays out however often the pictures on the "
            "set's checkpoint use it. Remove adds to it, Restore takes one off, "
            "Reset to automatic empties it. Returns the list as it was, so "
            "putting that back undoes the call. Touches no member row and no "
            "file."
        ),
        tags=["model_shelf"],
        response_model=WorkflowSetDeclinesResponse,
    )
    def put_workflow_set_declines(
        set_id: int, request: Request, payload: WorkflowSetDeclinesRequest = Body(...)
    ):
        server.auth.ensure_secure_when_required(request)
        with _workflow_set_errors():
            previous = set_declines(server.hub, set_id, payload.sha256)
        return WorkflowSetDeclinesResponse(set=_one_set(set_id), previous=previous)

    @router.post(
        "/models/workflow-sets/{set_id}/merge",
        summary="Merge workflow sets on the same checkpoint",
        description=(
            "Merges `set_ids` into this set and deletes them (#1972). Refused "
            "(409) unless every set has the same checkpoint digests. This set "
            "keeps its name and gains every member the others hold; a model "
            "stays removed only if every set removed it; it stays hidden in "
            "this library only if every set was. Returns the deleted sets' "
            "snapshots and this set's previous state, which is the undo. No "
            "file is touched."
        ),
        tags=["model_shelf"],
        response_model=WorkflowSetMergeResponse,
    )
    def merge_workflow_sets(
        set_id: int, request: Request, payload: WorkflowSetMergeRequest = Body(...)
    ):
        server.auth.ensure_secure_when_required(request)
        with _workflow_set_errors():
            result = merge_sets(
                server.hub, server.vault.library_uuid, set_id, payload.set_ids
            )
        return WorkflowSetMergeResponse(
            set=_one_set(set_id),
            added=result["added"],
            previous_declined=result["previous_declined"],
            was_hidden=result["was_hidden"],
            merged=[
                MergedWorkflowSet(**_hand_made_set(entry).model_dump())
                for entry in result["merged"]
            ],
        )

    @router.put(
        "/models/workflow-sets/{set_id}/seen",
        summary="Mark models as seen in a workflow set",
        description=(
            "Records that the owner has seen these models in the set's tray, "
            "so a model the pictures brought in is no longer served `new`. "
            "Touches no member and no file."
        ),
        tags=["model_shelf"],
        response_model=WorkflowSetSeenResponse,
    )
    def put_workflow_set_seen(
        set_id: int, request: Request, payload: WorkflowSetSeenRequest = Body(...)
    ):
        server.auth.ensure_secure_when_required(request)
        with _workflow_set_errors():
            mark_seen(server.hub, set_id, payload.sha256)
        return WorkflowSetSeenResponse(
            seen=sorted({sha.lower() for sha in payload.sha256})
        )

    @contextmanager
    def _verdict_errors():
        try:
            yield
        except ValueError as exc:
            logger.info("Workflow set verdict refused (422): %s", exc)
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except WorkflowSetNotFoundError as exc:
            logger.info("Workflow set verdict answered 404: %s", exc)
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    _VERDICT_NOTE = (
        "**The owner's word, never PixlStash's check**, and a mark only: it "
        "changes nothing else. It belongs to the exact combination "
        "`combo_key` names (the sorted member model ids, comma-joined, as "
        "`GET /models/workflow-sets` serves it under `set_checks`); a set "
        "whose members change has a different key and so no verdict, and "
        "nothing clears one when the check later changes. Recording needs every "
        "id on the shelf (404); clearing does not, so an answer naming a model "
        "that left can still go. Returns the answer it replaced as `previous`, so "
        "writing that back undoes the call."
    )

    @router.put(
        "/models/workflow-sets/verdicts/{combo_key}",
        summary="Record the owner's verdict on a workflow set",
        description="Does this set produce sensible output: `yes` or `no`. "
        + _VERDICT_NOTE,
        tags=["model_shelf"],
        response_model=SetVerdictResponse,
    )
    def put_set_verdict(
        combo_key: str, request: Request, payload: SetVerdictRequest = Body(...)
    ):
        server.auth.ensure_secure_when_required(request)
        with _verdict_errors():
            previous = write_set_verdict(server.hub, combo_key, payload.verdict)
        return SetVerdictResponse(
            combo_key=combo_key, verdict=payload.verdict, previous=previous
        )

    @router.delete(
        "/models/workflow-sets/verdicts/{combo_key}",
        summary="Clear the owner's verdict on a workflow set",
        description="Back to unanswered. " + _VERDICT_NOTE,
        tags=["model_shelf"],
        response_model=SetVerdictResponse,
    )
    def delete_set_verdict(combo_key: str, request: Request):
        server.auth.ensure_secure_when_required(request)
        with _verdict_errors():
            previous = write_set_verdict(server.hub, combo_key, None)
        return SetVerdictResponse(combo_key=combo_key, verdict=None, previous=previous)

    @router.put(
        "/models/workflow-sets/verdicts/{combo_key}/members/{model_id}",
        summary="Record whether a member is a problem in a workflow set",
        description="`problem` or `not_problem`; `model_id` must be one of "
        "the key's ids (404). Also marks the model's own shelf row "
        "(`set_verdicts`). " + _VERDICT_NOTE,
        tags=["model_shelf"],
        response_model=MemberVerdictResponse,
    )
    def put_member_verdict(
        combo_key: str,
        model_id: int,
        request: Request,
        payload: MemberVerdictRequest = Body(...),
    ):
        server.auth.ensure_secure_when_required(request)
        with _verdict_errors():
            previous = write_member_verdict(
                server.hub, combo_key, model_id, payload.verdict
            )
        return MemberVerdictResponse(
            combo_key=combo_key,
            model_id=model_id,
            verdict=payload.verdict,
            previous=previous,
        )

    @router.delete(
        "/models/workflow-sets/verdicts/{combo_key}/members/{model_id}",
        summary="Clear whether a member is a problem in a workflow set",
        description="Back to unanswered. " + _VERDICT_NOTE,
        tags=["model_shelf"],
        response_model=MemberVerdictResponse,
    )
    def delete_member_verdict(combo_key: str, model_id: int, request: Request):
        server.auth.ensure_secure_when_required(request)
        with _verdict_errors():
            previous = write_member_verdict(server.hub, combo_key, model_id, None)
        return MemberVerdictResponse(
            combo_key=combo_key, model_id=model_id, verdict=None, previous=previous
        )

    @router.post(
        "/models/{model_id}/open-location",
        summary="Open a model's folder in the host file manager",
        description=(
            "Shows a `present` copy of the model, selected in its folder, in "
            "the file manager of the machine PixlStash runs on - the same gesture "
            "as `POST /pictures/{id}/open-location`, and the same red line: it "
            "drives the server's own shell, so it is `LOOPBACK_OWNER_ONLY` "
            "(§16.3.1) and no configuration flag loosens it.\n\n"
            "The copy is chosen exactly "
            "as `GET /adapters/{sha256}/file` chooses one - the first "
            "`present` copy that is really on disk, through the same "
            "`_present_copy` - so a model whose only copies are `missing` or "
            "on an unplugged drive is a 409: there is a shelf row, and nothing "
            "on this disk to show for it. Unlike that route this one takes an "
            "id rather than a hash, so it answers for a checkpoint and for an "
            "unhashed file too."
        ),
        tags=["model_shelf"],
        response_model=ModelOpenLocationResponse,
    )
    def open_model_location(model_id: int, request: Request):
        server.auth.ensure_secure_when_required(request)
        if (
            server.hub.fetchone("SELECT id FROM model WHERE id = ?", (model_id,))
            is None
        ):
            raise HTTPException(status_code=404, detail="No such model.")

        path = _present_copy(fetch_locations(server.hub, model_id).get(model_id, []))
        if path is None:
            raise HTTPException(
                status_code=409,
                detail=(
                    "This model is on the shelf but no copy of it is readable "
                    "on this machine right now."
                ),
            )
        if not show_in_file_manager(path):
            # Named rather than swallowed: the usual cause is a headless or
            # containerised server, which has no file manager at all, and the
            # caller's only other clue would be a click that did nothing.
            raise HTTPException(
                status_code=500,
                detail="Could not open that folder on the server's desktop.",
            )
        return ModelOpenLocationResponse(status="ok")

    return router
