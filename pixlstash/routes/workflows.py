"""The Workflows view: the grid of workflows, one opened, and what the owner writes.

**One entry per workflow** (#1623). A workflow is a group of topologies:
``auto:<core and families digest>`` for the automatic group, or a uuid hex for one the owner
merged or split (``hub/workflow_card_reads.workflow_index``). Its variants are
every recipe filed under those topologies, and checkpoint, LoRAs and values are
its *recipe* - a default recipe read off its best pictures, which the owner can
edit, and whatever a run or a saved recipe puts over it. The card key
(``workflow_key``) is internal storage: no path, body or answer here names it.
Everything that acts on ONE graph (the graph, export, the LoRA chain, model
swap and fix, duplicate, clone, delete) acts on the workflow's **base card**,
the busiest card of its base topology.

**Two databases, no join.** The rows live in the hub and are content-addressed;
the counts live in whichever vault is attached. Nothing here crosses that
boundary — the hub answers "which workflows exist", the vault answers "how many
of my pictures came from each", and a hash the hub has never heard of is simply
a workflow this machine does not have.

**Every route here is ``OWNER_ONLY``, and that is not the default speaking.**
The counts are read across every kept picture in the vault, so handing one to
a picture-, set- or project-scoped token would disclose the size of the whole
library one workflow at a time. The same goes for the picture ids the rail's
tiles are made of. Declared in ``pixlstash/authz/registry.py``, never inline.
They also refuse remote plaintext under ``require_ssl``, like the model-shelf
reads that name the same model files.

**The writes are the owner editing their own library**: a workflow's name,
notes and hidden flag, its default-recipe parameters, pins and picture inputs
(``hub/workflow_group_writes``). Each says "look again" on the way out
(``EventType.CHANGED_WORKFLOWS``, naming workflow ids).
"""

from __future__ import annotations

import functools
import hashlib
import json
import math
import mimetypes
import sqlite3
import os
import re
import secrets
import tempfile
import threading
import time
from collections.abc import Callable
from copy import deepcopy
from dataclasses import asdict, dataclass, field as dataclass_field
from datetime import datetime
from difflib import SequenceMatcher
from typing import Annotated, Any, Literal, get_args

from sqlalchemy.exc import SQLAlchemyError

from fastapi import (
    APIRouter,
    Body,
    File,
    HTTPException,
    Path,
    Query,
    Request,
    Response,
    UploadFile,
)
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    ValidationError,
    field_validator,
    model_validator,
)

from pixlstash.auth import COMFYUI_SCOPE
from pixlstash.hub import workflow_thumbnails, workflow_versions
from pixlstash.hub.workflow_card_reads import (
    Workflow,
    asset_names,
    card_index,
    find_card,
    find_workflow,
    group_picture_inputs,
    group_pins,
    instance_documents,
    is_draft,
    manual_document_and_version,
    model_fix_labels,
    model_fixes,
    picture_keys,
    run_filed_workflow_ids,
    workflow_group_defaults,
    workflow_id_successors,
    workflow_of_variant,
)
from pixlstash.hub.workflow_card_writes import (
    record_loader_swaps,
    set_model_fix,
)
from pixlstash.hub.workflow_cards import STRIP_LORAS_FOR_STACKS, run_family
from pixlstash.hub.workflow_group_writes import (
    LORA_ADDRESS_PREFIX,
    RAN,
    RAN_BY,
    STAGE_ADDRESS_PREFIX,
    WAITED,
    STAGE_OFF,
    STAGE_ON,
    WAITING,
    carry_to_copy,
    clear_changes,
    delete_manual_workflow,
    restore_manual_workflow,
    snapshot_manual_workflow,
    is_parameter_address,
    move_addresses,
    read_changes,
    waiting_counts,
    write_changes,
    write_saved_defaults,
    write_waiting,
    replace_group_picture_inputs,
    replace_group_pins,
    replace_parameter_defaults,
    set_default_lora,
    set_group_attributes,
)
from pixlstash.hub.workflows import (
    assets_for_topology_recipes,
    forgotten_asset_counts,
    recipes_for_topology,
    unvouched_model_values,
)
from pixlstash.pixl_logging import get_logger, setting_for_log
from pixlstash.routes._helpers import require_hub
from pixlstash.services.a1111_recipe import reduce_a1111
from pixlstash.services.comfyui_recipe_service import (
    CLIP_TYPE_BY_FAMILY,
    FILE_SAVE_NODE_CLASSES,
    LORA_DIGEST_FIELD_RE,
    LORA_DIGEST_FIELDS,
    LORA_FILENAME_FIELD_RE,
    MAX_SEED_64,
    PIXLSTASH_ADAPTER_LOADER,
    PIXLSTASH_MULTI_ADAPTER_LOADER,
    apply_adapter,
    apply_filename_swap,
    apply_loader_rewrites,
    apply_lora_chain,
    apply_model_swap,
    apply_seeds,
    detect_lora_targets,
    detect_model_targets,
    find_input_spec,
    format_prompt_rejection,
    AdapterNotThere,
    insert_adapter,
    listed_as,
    listed_options,
    live_lora_targets,
    live_node_ids,
    lora_display_name,
    lora_strength_input,
    model_filename_fields,
    plan_loader_rewrites,
    plan_lora_chain,
    plan_lora_insertion,
    read_lora_chain,
    read_lora_chain_untyped,
    retype_text_encoders,
    PICTURE_LOADER_LIBRARY,
    CHECKPOINT_LOADER_CAST,
    CHECKPOINT_LOADER_SHELF,
    PIXLSTASH_CHECKPOINT_LOADER,
    PIXLSTASH_CONTROLNET_LOADER,
    PIXLSTASH_UPSCALE_MODEL_LOADER,
    SWAPPED_CLASSES,
    swap_in_pack_nodes,
    swap_target,
    swap_to_adapter_loader,
)
from pixlstash.services.comfyui_service import (
    PIXLSTASH_PICTURE_LOADER,
    _extract_output_node_ids,
    RUN_CLIENT_ID,
    RUN_LABEL_FALLBACK,
    _emit_comfyui_failure_progress,
    _process_comfyui_outputs,
    _submit_comfyui_prompt,
    _download_comfyui_image,
    _upload_image_to_comfyui,
    cancel_runs,
    library_ids_named,
    own_picture_ids,
    claim_held_run,
    follow_run,
    hold_run,
    new_run_id,
    on_run_ended,
    record_run_outcome,
    run_outcome,
    swap_pixlstash_savers,
    unfed_picture_loaders,
)
from pixlstash.services import (
    comfy_cloud,
    comfy_cloud_uploads,
    comfyui_pack_service,
    face_passes,
    run_log,
    vram_history,
    workflow_bindings,
    workflow_inbox,
)
from pixlstash.resources import comfyui_tenant
from pixlstash.resources.arbiter import LeaseKind, LeaseState, Tenant, arbiter
from pixlstash.services.model_icons import MAX_ICON_BYTES, IconRefused, store_icon
from pixlstash.services.character_sheet import (
    SheetConversionRefused,
    convert_to_sheet,
)
from pixlstash.services.face_detailer_conversion import (
    convert_to_face_detailer,
    is_detailer,
)
from pixlstash.services.inpaint_conversion import (
    InpaintConversionRefused,
    convert_to_inpaint,
)
from pixlstash.services.outpaint_conversion import convert_to_outpaint
from pixlstash.services.model_downloads import live_sources
from pixlstash.services.edit_selection import (
    UNREADABLE_PICTURE,
    Extension,
    Selection,
    upright_size,
    write_masked_picture,
    write_reference_picture,
)
from pixlstash.services import prompt_assist, prompt_llm, studio_db
from pixlstash.db_models.studio import Scene
from pixlstash.services.edit_copies import PinnedVaultServer
from pixlstash.studio_figures import extra as figure_extra
from pixlstash.studio_figures import graphs as figure_graphs
from pixlstash.studio_figures import shoot as figure_shoot
from pixlstash.services import workflow_run_service as run_service
from pixlstash.services.workflow_addresses import (
    follow_addresses,
    follow_into_copy,
    followed,
    values_held,
)
from pixlstash.services.workflow_card_service import (
    BASE_MODEL_KINDS,
    BEST_SCORE,
    Default,
    EDITED,
    LORA_OFF,
    SHELF_MODEL_GONE,
    SHELF_MODEL_UNNAMED,
    DefaultRecipe,
    addresses_at,
    addresses_between,
    converted_manual_document,
    read_grid,
    slot_kind,
    lora_modal_strength,
    shelf_filenames,
    with_stock_loaders,
    workflow_defaults,
    workflow_lora_summary,
)
from pixlstash.services import saved_recipe_service
from pixlstash.services.trash_undo import KIND_WORKFLOW, remember, take
from pixlstash.utils.trash_restore import NotInTrash
from pixlstash.services.model_kind_suggestions import (
    OFFERED_KINDS,
    REFILEABLE_KINDS,
    loader_offers,
    may_refile_by_name,
)
from pixlstash.services.model_shelf_service import (
    adapter_digest_index,
    character_lora_hashes,
    families_clash,
    hidden_model_ids,
    known_base_model,
    lora_owners,
    lora_people,
    people_who_fit,
    model_name_aliases,
    model_workflow_types,
    propose_companions,
    recipe_asset_index,
    shelf_uuid,
    VIA_BASE_MODEL,
    VIA_CHECKPOINT,
    VIA_DECLARED,
    VIA_FAMILY,
    VIA_GROUPED,
)
from pixlstash.services.comfyui_link_service import locate
from pixlstash.services.workflow_declared_parameters import seed_declared_parameters
from pixlstash.services.workflow_events import announce_changed_workflows
from pixlstash.routes.workflow_operations import Operation
from pixlstash.routes.comfyui import (
    MAX_RUNS_PER_REQUEST,
    _comfyui_url,
    _load_embedded_api_prompt,
    _load_workflow_json,
    _picture_workflow_key,
    _read_embedded_metadata,
    _read_object_info,
    _resolve_workflow_path,
    _shelf_adapter,
    people_loras_in,
    without_peoples_picks,
    slot_digests as _slot_digests,
    WorkflowChanged,
    WorkflowFileTooLarge,
    _within_the_cap,
    runnable_document,
    store_manual_workflow,
    store_over_workflow,
    trash_user_workflow,
    put_back_trashed_workflow,
    trash_again,
    user_workflow_exists,
)
from pixlstash.services.workflow_export import (
    LORA_SLOTS,
    download_stem,
    scrub_for_export,
)
from pixlstash.services.workflow_identity import (
    CHECKPOINT_WIDGETS,
    CORE_ADDRESS_PREFIX,
    DECLARED_TYPE_KEY,
    DETAILER,
    LIKENESS_GATE,
    UPSCALE_LATENT,
    UPSCALE_MODEL,
    UPSCALE_RESIZE,
    UPSCALE_ULTIMATE_SD,
    MODEL_PER_PASS,
    REFERENCES_PREFIX,
    REFINE,
    TWO_PASS,
    loader_swaps,
    core_node_labels,
    node_addresses,
    match_type,
    model_fix_kind,
    special_groups,
)
from pixlstash.services.workflow_hash import (
    MODEL_EXTENSIONS,
    SECRET_FIELD_RE,
    SHELF_ID_FIELD,
    WorkflowGraphError,
    normalized_filename,
    structural_document,
)
from pixlstash.services.workflow_identity import topology_node_labels
from pixlstash.services.workflow_inputs import (
    CardInput,
    card_input_modes,
    resolve_fills,
)
from pixlstash.services.comfyui_editor_graph import (
    cloud_document,
    put_back,
    with_own_ids,
)
from pixlstash.services.comfyui_ui_graph import convert_ui_graph_to_api, is_ui_graph
from pixlstash.services.workflow_io import (
    api_graph,
    with_converted_graph,
)
from pixlstash.services.workflow_parameters import (
    linked_size,
    set_latent_size,
    size_inputs,
)
from pixlstash.services.workflow_library_service import (
    read_best_picture_ids,
    read_card_picture_ids,
    read_instance_hashes,
    read_kept_picture_files,
    read_library_ids,
    read_picture_pixels,
    read_picture_shapes,
    read_picture_sizes,
    read_oldest_kept_by_pixel_sha,
    read_recipe_activity,
    read_variant_picture_counts,
    stack_for_picture,
)
from pixlstash.services.workflow_composition import (
    CanvasAspect,
    CanvasMegapixels,
    aspect_crop,
    build_collage,
    canvas_megapixels,
    insert_crop,
    read_instead,
    set_canvas_megapixels,
)
from pixlstash.services.workflow_fan_out import (
    FanOutError,
    fan_out_capacity,
    fan_out_picture_input,
    picture_tag,
    reads_box_lines,
    unused_id,
)
from pixlstash.utils.comfyui_utilities import (
    find_comfy_workflow,
    iter_model_fields_api,
    loaded_model_widgets,
    prompt_assist_tail,
)
from pixlstash.stacking import (
    build_stack_filename_prefix,
    build_workflow_filename_prefix,
    strip_workflow_tags,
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
from pixlstash.utils.image_processing.image_utils import ImageUtils
from pixlstash.utils.known_base_models import (
    SOURCE_FILENAME,
    family_label,
    family_of,
    identify,
    modality_of,
)
from pixlstash.utils.model_utils import quant_from_filename
from pixlstash.utils.comfyui_utilities import NotAWorkflowError, check_comfy_workflow
from pixlstash.hub.workflow_origin import FILE_ORIGIN, INBOX_ORIGIN
from pixlstash.utils.sql_chunking import chunked
from pixlstash.utils.workflow_ids import MANUAL_PREFIX, WORKFLOW_ID_PATTERN
from send2trash import TrashPermissionError

logger = get_logger(__name__)

# How many tiles the inspector's "Made with it" grid can ask for. The rail draws
# six; the ceiling is here so a hand-made request cannot turn a tile strip into
# a full library dump.
MAX_SAMPLE_PICTURES = 60


class WorkflowAsset(BaseModel):
    """One readable model or image filename a recipe names.

    ``widget`` is the input it was given to (``ckpt_name``, ``lora_name``,
    ``image``…), because that is what says whether a filename is the checkpoint,
    an adapter or a picture the graph loads — and the caller classifies it
    rather than this module inventing a taxonomy the hasher does not have.

    A recipe whose names were forgotten returns none of these. That is the state
    itself, not a missing row: the graph still says a model went here and no
    longer says which.
    """

    widget: str
    name: str
    shelf_filename: str | None = Field(
        None,
        description=(
            "On a shelf loader (`checkpoint_id`), whose `name` is a shelf row "
            "id, the file that id names, or `(model no longer on the shelf)`. "
            "Null otherwise."
        ),
    )


class WorkflowVariant(BaseModel):
    """One recipe: the topology bound to a particular set of models."""

    structural_hash: str
    node_count: int
    first_seen_at: str
    pictures: int = 0
    last_used: str | None = None
    assets: list[WorkflowAsset] = Field(default_factory=list)
    forgotten_models: int = Field(
        0, description="Models this recipe loads whose names were forgotten."
    )


class WorkflowSlotModel(BaseModel):
    """One model a workflow's base card names, in the slot it sits in.

    ``kind`` is the slot rather than the file (``checkpoint``, ``unet``,
    ``vae``, ``clip``, ``lora``…), because that is what a card row shows: it
    names the checkpoint only, and ⓘ lists the rest.

    ``name`` is ``None`` for a LoRA slot, which is a slot rather than a file —
    which LoRA went in it is the recipe's business (``recipe_values``,
    ``default_recipe``) — and for a model whose name was forgotten.

    On a **manual** workflow (``variant_count: 0``) these are not read off a
    stored slot list at all: they are recovered from its own document, which
    is best effort and comes back empty on a document the recovery cannot
    read. An empty ``models`` on such a card therefore means
    *nobody has read this workflow's models*, never *it has none*.
    """

    name: str | None = Field(
        None,
        description=(
            "The model's file as a card names it: no folder, no extension, "
            "and no quant postfix (`t5xxl`, not "
            "`t5xxl_fp8_e4m3fn.safetensors`). Null for a slot whose name the "
            "recipe never recorded — never an empty string, which reads as a "
            "model called nothing. A name that is *nothing but* its quant "
            "falls back to the file's own string, the way a model shelf row "
            "does."
        ),
    )
    title: str | None = Field(
        None,
        description=(
            "What the model shelf calls this file — the trainer's own name, "
            "or the one the owner typed — or null where the shelf does not "
            "know it. **A client showing the model shows this in preference "
            "to `name`**, because the card's generated `name` was built from "
            "it: a chip reading `realvisxl.safetensors` under a name row "
            "reading `Krea 2` is one model described twice, which is the "
            "drift #1416 already cost this pair once."
        ),
    )
    icon: str | None = Field(
        None,
        description=(
            "The `sha256` of the picture the owner chose for this model on "
            "the shelf, for `GET /model-icons/{sha256}`, or null - which is "
            "the ordinary case, since PixlStash generates no sample for a "
            "model it registers in place. A client drawing the model falls "
            "back the way the shelf's own rows do: this picture, else "
            "initials off the name."
        ),
    )
    base_model: str | None = Field(
        None,
        description=(
            "The shelf's raw `base_model` for this file, or null where the "
            "shelf does not hold the model."
        ),
    )
    base_model_folded: str | None = Field(
        None,
        description=(
            "The same value folded to its canonical label, or null where "
            "`known_base_models` does not recognise it — **the two spellings "
            "the model shelf serves, under the same names**. A client hashes "
            "a generated mark's colour out of `base_model_folded or "
            "base_model`, so serving one of them would give the same model "
            "two colours in two places."
        ),
    )
    sha256: str | None = Field(
        None,
        description=(
            "The shelf file this slot loads, or null where the shelf does not "
            "hold it or the name could be more than one file. A LoRA slot "
            "carries one only where it carries a `name`: on a manual workflow, "
            "read off its own document."
        ),
    )
    base_model_family: str | None = Field(
        None,
        description=(
            "The family of the base model the shelf identified this file as "
            "(`sdxl`, `flux1`, `krea2`, …), filename guesses included: the "
            "same value as `base_model_family` on its `GET /adapters` or "
            "`GET /checkpoints` row. A base model the shelf does not hold, "
            "cannot pin down to one file or has no family for takes the "
            "family its filename names; null where that names none. What "
            "a client compares a LoRA's `base_model_family` against to narrow "
            "the workflows it fits."
        ),
    )
    base_model_canonical: str | None = Field(
        None,
        description=(
            "The known base model this file was identified as, as the model "
            "shelf's Base model column names it (`Qwen-Image`, `SDXL 1.0`), "
            "filename guesses included; null where nothing names one. Fine-"
            "tunes and variants of one base model share it, so it is what "
            "the Workflows sidebar's Base model list groups by."
        ),
    )
    mark: list[str] | None = Field(
        None,
        description=(
            "The short name the card's tile prints: the same as `mark` on its "
            "`GET /checkpoints` or `GET /adapters` row. Null keeps the "
            "generated initials."
        ),
    )
    mark_tab: str | None = Field(
        None, description="The tile's tab, as `mark_tab` on the shelf row."
    )
    mark_colors: list[str] | None = Field(
        None, description="The tile's colour stops, as `mark_colors` on the shelf row."
    )
    mark_icon: str | None = Field(
        None, description="The tile's glyph, as `mark_icon` on the shelf row."
    )
    mark_letters: str | None = Field(
        None, description="The letters in place of a glyph, as on the shelf row."
    )
    mark_band: bool = Field(
        False, description="A release's band tile, as `mark_band` on the shelf row."
    )
    kind: str
    quant: str | None = Field(
        None,
        description=(
            "The precision the file was stored at, as one canonical id "
            "(`bf16`, `fp8_e4m3`, `q4_k_m`, `int8`, `mixed`), or null where "
            "nothing records it — which is the ordinary case. **`name` has "
            "had this stripped off it**, so two quant variants of one model "
            "read as one name and this is what keeps them apart; a client "
            "showing the name shows this beside it.\n\n"
            "One vocabulary from two sources: the model shelf's own column, "
            "read from the safetensors header, where this machine has scanned "
            "the file, and the filename postfix otherwise — which is the only "
            "source a `.gguf` has. The id is served rather than a label, "
            "because `FP8 E4M3` is display copy and belongs in the client."
        ),
    )
    slot_label: str | None = Field(
        None,
        description=(
            "The slot's label on the base topology. "
            "Null for a slot the cached list gave no label — which is every "
            "slot of a manual workflow, whose models are read off its "
            "document rather than a stored topology."
        ),
    )
    filename: str | None = Field(
        None,
        description=(
            "The value the recipe recorded for the slot, spelled as "
            "`default_recipe.models[].filename` spells it (a shelf loader's "
            "row id included), so a client matches a recipe model to its slot "
            "by identity. Null on a recipe's LoRA slot and where the recipe "
            "recorded no value. **Not** null where only `name` is: a shelf "
            "loader whose id the shelf no longer holds serves `name: null` "
            "and keeps the recorded id here."
        ),
    )


class WorkflowDefault(BaseModel):
    """One parameter a card starts from.

    ``label`` is what a reader sees and is unique within a card.
    ``slot_label`` and ``input_name`` are the address
    ``workflow_default_override`` is keyed on — never a node id, which every
    re-serialisation renumbers and which a card's variants disagree about.

    ``provenance`` is ``best`` (the mode over the card's pictures rated 4 stars
    and up), ``all`` (the same over every picture of the card, when none is
    rated that highly) or ``edited`` (the owner's own value, which replaces
    both); a client renders ``best`` as "from your best pictures".

    ``exposed`` is a parameter the owner added (``GET …/form-inputs`` lists
    what can be): its pictures do not vote on it, so a ``PUT …/defaults``
    without it removes the row rather than putting a computed value back.

    ``name`` is what the owner called the parameter when they added it, or
    null; a client shows it in place of ``label``.
    """

    label: str
    slot_label: str
    input_name: str
    value: bool | int | float | str
    provenance: str
    exposed: bool = False
    name: str | None = None


class WorkflowCover(BaseModel):
    """One picture of a card's cover strip: where to load it, and how to crop it.

    ``url`` is API-relative (``/pictures/thumbnails/{id}.webp?v=…``), so a
    consumer prefixes the API base and appends the share token itself.

    The rest is the stored face-weighted SQUARE rectangle within that bitmap,
    under the same names ``GET /pictures/thumbnails/batch`` serves it by, so
    ``utils/squareCrop.js`` reads a cover with no mapping layer. A cover cell
    is not square (6:5, 4:5, 3:5 on a card), so the client fits the cell's
    ratio around this rectangle's centre rather than using it verbatim.

    **Every crop field is nullable**, because a picture keeps them NULL until
    it has been processed. A cover with no rectangle is cropped the way it is
    today, ``object-fit: cover`` anchored top centre — the fallback is a
    requirement, not a nicety (#1465).

    They are five independent columns rather than one optional block, so a
    client decides on ``square_crop_x``/``_y``: ``render_thumbnail`` writes the
    three crop values together, but nothing here enforces that, and a row
    carrying an origin without a ``side`` is answered by deriving
    ``min(width, height)`` — which is what the square-mode grid already does
    (``squareCropParams``).
    """

    url: str
    picture_id: int = Field(
        description=(
            "The picture this cover draws, so a client can OPEN it (#1455). "
            "The id is inside `url` and parsing it back out is a path shape "
            "rather than an interface. It sits on the cover rather than in a "
            "`cover_ids` list beside `covers` - which is what it was before "
            "this model existed - because two lists paired by position are "
            "two lists that can come apart, and nothing but their "
            "construction would keep them in step."
        )
    )
    thumbnail_width: int | None = None
    thumbnail_height: int | None = None
    square_crop_x: int | None = None
    square_crop_y: int | None = None
    square_crop_side: int | None = None
    superseded: bool = Field(
        False,
        description=(
            "Made with a model the owner has since replaced in this workflow "
            "(`PUT /workflows/{workflow_id}/model-fix`). Such a picture covers only "
            "where no picture made with the workflow as it now stands can."
        ),
    )


class WorkflowThumbnail(BaseModel):
    """A workflow's own picture, which its card can show in place of covers."""

    url: str = Field(
        description=(
            "API-relative (`/model-icons/{sha256}`), prefixed by the client as a "
            "cover's `url` is."
        )
    )
    pinned: bool = Field(
        description=(
            "Shown over the workflow's pictures. Unpinned, it is shown only "
            "while the workflow has none, which is how a ComfyUI template "
            "arrives."
        )
    )


class RecipeValue(BaseModel):
    """One value a workflow's kept pictures used, and on how many of them."""

    name: str = Field(
        description=(
            "The value as the picture grid's `comfyui_model` / `comfyui_lora` "
            "filters take it, so it filters to the pictures it counts."
        )
    )
    pictures: int


class RecipeValues(BaseModel):
    """The checkpoints and LoRAs a workflow's kept pictures used, most first."""

    checkpoints: list[RecipeValue] = Field(default_factory=list)
    loras: list[RecipeValue] = Field(default_factory=list)


class DefaultRecipeModel(BaseModel):
    """One model the default recipe loads, at its loader's address."""

    address: str
    kind: str = Field(description="The shelf file kind the loader takes.")
    filename: str | None = Field(
        None, description="The file, or null where its name was forgotten."
    )
    provenance: str
    shelf_filename: str | None = Field(
        None,
        description=(
            "On a shelf loader, whose `filename` is a shelf row id, the file "
            "that id names, or `(model no longer on the shelf)`. Null "
            "otherwise."
        ),
    )


class DefaultRecipeLora(BaseModel):
    """One LoRA of the default recipe."""

    asset: str = Field(
        "",
        description=(
            "The file's reference in the stored graphs (`asset:<sha256>` of "
            "its name), as `lora-summary` names it; empty where neither the "
            "pictures nor the shelf can name the file."
        ),
    )
    filename: str | None = None
    sha256: str | None = Field(
        None, description="The shelf's digest, or null where it cannot name it."
    )
    strength: float | None = None
    provenance: str


class DefaultRecipePayload(BaseModel):
    """What a workflow runs with when nobody says otherwise (#1622).

    Read off the newest instances of its 4★+ pictures (else of every picture),
    with the owner's edits (`provenance: edited`) over it. `stages` names each
    optional stage the base graph has and whether the recipe runs it, and
    `stage_details` says, for a stage that can be more than one thing, which
    this graph's is (`upscale`: "Upscale model (4x-ultrasharp)").
    """

    sampled: int = 0
    models: list[DefaultRecipeModel] = Field(default_factory=list)
    loras: list[DefaultRecipeLora] = Field(default_factory=list)
    values: list[WorkflowDefault] = Field(default_factory=list)
    stages: dict[str, bool] = Field(default_factory=dict)
    stage_details: dict[str, str] = Field(default_factory=dict)


class WorkflowCard(BaseModel):
    """One workflow on the Workflows grid (#1623).

    A **workflow** is a group of topologies; its variants are every recipe
    filed under them, and the checkpoint and LoRAs a picture used are its
    recipe, not its identity (`recipe_values` lists them). `models` and
    `loras` are its base card's slots, the graph a run starts from.

    **This shape is read by** `frontend/src/utils/workflowCard.js`, so the
    field names are snake_case and need no mapping layer.
    """

    id: str = Field(
        description="The workflow: `auto:<core and families digest>`, or `manual:<uuid hex>`."
    )
    name: str | None = Field(
        None,
        description=(
            "What the workflow is called: the owner's name, else its file's, "
            "else one generated from its base model and type."
        ),
    )
    type: str | None = None
    reference_inputs: int = Field(
        0,
        description=(
            "How many pictures the graph reads as a reference while its "
            "sampler starts from an empty latent, so a run can draw at a size "
            "of its own from them. Read from a stored workflow's own graph; 0 "
            "for a workflow grouped from pictures."
        ),
    )
    sheet_layout: bool = Field(
        False,
        description=(
            "Whether the graph encodes its prompt with ComfyUI-PixlStash's "
            "Layout Text Encode, so it draws a character sheet's layout prompt "
            "as regions on any model: what `sheet-copy` makes of a "
            "text-to-image workflow. A stored workflow's own graph only."
        ),
    )
    type_label: str | None = Field(
        None,
        description=(
            "`type` spelled the way ComfyUI spells it on its own templates "
            "(`txt2img` -> `Text to Image`). The card's name row and its type "
            "chip both read this, so the two cannot say the same fact in two "
            "vocabularies. Null exactly when `type` is."
        ),
    )
    imported: bool = Field(
        False,
        description=(
            "A workflow document the owner holds runs this workflow: a manual "
            "one, or an automatic one with a legacy workflow file."
        ),
    )
    manual: bool = Field(
        False,
        description=(
            "A manual workflow: its own stored document, imported, "
            "duplicated or extracted, never grouped with another. Deletable."
        ),
    )
    from_name: str | None = Field(
        None,
        description=(
            "The name of the workflow or recipe a manual workflow was made "
            "from (duplicate, fixed copy, clone, LoRA edit, extract), as it "
            "was called then; null for an imported one."
        ),
    )
    draft: bool = Field(
        False,
        description=(
            "A manual workflow made from a ComfyUI template that has no API "
            "graph yet (#2000): PixlStash could not convert its editor "
            "document, and ComfyUI has not saved it. Run, its pre-flight and "
            "export refuse it; *Open in ComfyUI* opens the template for the "
            "ComfyUI-PixlStash node to save back, which ends it."
        ),
    )
    origin_category: Literal["comfyui", "pictures", "own"] = Field(
        "pictures",
        description=(
            "Where the workflow came from, for the Workflows view's filter: "
            "`comfyui` for one an earlier build pulled from ComfyUI's saved "
            "workflows (nothing is pulled any more, so no new workflow gets "
            "it; it is how the ones already here are listed together), "
            "`pictures` for an automatic one (`auto:`, known from pictures), "
            "`own` for every other manual one (imported, dropped in the "
            "inbox, a built-in, a duplicate, a fixed copy, a clone, a chain "
            "edit, an extract)."
        ),
    )
    built_in: bool = Field(
        False,
        description="A workflow PixlStash ships, stored from its built-in file.",
    )
    versions: int = Field(
        1,
        description=(
            "How many versions of the workflow's document are kept: a ComfyUI "
            "file that changed, or a LoRA chain edit saved over the workflow, "
            "is a new version of it, and at most "
            "50 are kept (version 1 and the newest 49). 1 for an automatic "
            "workflow never saved over; one saved over keeps the graph its "
            "pictures held as version 1."
        ),
    )
    version: int = Field(
        1,
        description=(
            "The current version's number. Versions are numbered for good, "
            "so past the 50 kept it is more than `versions`. 1 for an "
            "automatic workflow never saved over."
        ),
    )
    version_at: str | None = Field(
        None,
        description=(
            "When the current version was stored (ISO 8601). Null for an "
            "automatic workflow never saved over."
        ),
    )
    hidden: bool = Field(
        False,
        description=(
            "The owner has hidden this workflow. **On the GRID** it is true "
            "only for one `include_hidden` let in. **On the detail route it is "
            "always the workflow's own state**: `GET /workflows/{workflow_id}` "
            "opens a hidden workflow by design, which is how it can be "
            "unhidden."
        ),
    )
    models: list[WorkflowSlotModel] = Field(default_factory=list)
    loras: list[WorkflowSlotModel] = Field(default_factory=list)
    picture_count: int = 0
    rating: float | None = Field(
        None,
        description="Mean of the stars this workflow has; null when it has none.",
    )
    rating_counts: list[int] = Field(
        default_factory=lambda: [0] * 5,
        description="How many of its pictures carry each star, 1 star first.",
    )
    covers: list[WorkflowCover] = Field(
        default_factory=list,
        description="Up to three cover pictures, the cover first.",
    )
    saved_recipe_count: int = 0
    defaults: list[WorkflowDefault] = Field(
        default_factory=list,
        description=(
            "The featured values it starts from: empty on the grid, the "
            "default recipe's `values` on the detail route."
        ),
    )
    base_topology: str | None = Field(
        None,
        description=(
            "The topology a run starts from and an export writes: the one "
            "with the most stages, then LoRA loaders, then kept pictures."
        ),
    )
    topologies: list[str] = Field(
        default_factory=list,
        description="Every topology of the workflow, sorted.",
    )
    specials: list[str] | None = Field(
        None,
        description=(
            "The post-processing the base graph carries, from `upscale`, "
            "`face_detailer`, `seed_variance` and `intermediate_save`. **Null and `[]` are different answers**: null "
            "means the graph has not been read for it yet, `[]` means it was "
            "read and has none."
        ),
    )
    variant_count: int = 0
    last_used: str | None = Field(
        None,
        description=(
            "When a kept picture was last made by any variant of this "
            "workflow. Null when it has no kept pictures."
        ),
    )
    created_at: str | None = Field(
        None,
        description=(
            "When this machine first had the workflow (ISO 8601): a manual "
            "one's storing, an automatic one's first recipe."
        ),
    )
    changed_at: str | None = Field(
        None,
        description=(
            "When the workflow last changed (ISO 8601): a manual one's newest "
            "version, an automatic one's newest recipe. The owner's own edits "
            "to name or defaults do not count."
        ),
    )
    rank: float = Field(
        0.0,
        description=(
            "The Bayesian cover rank the grid is ordered by. Not `rating`: "
            "it is smoothed towards the library's mean so workflows can be "
            "ordered against each other, and is meaningless on its own."
        ),
    )
    ghosts: int = Field(
        0,
        description=(
            "Picture ghosts this workflow's variants keep for the active "
            "library: the thumbnail and prompt of a picture the library no "
            "longer has."
        ),
    )
    model_ghosts: int = Field(
        0,
        description=(
            "How many VALUES this workflow's variants name that the shelf does "
            "not hold - a model filename, or a `*_sha256` digest. Read it as "
            "'something here is gone', not as a count of models."
        ),
    )
    recipe_values: RecipeValues = Field(
        default_factory=RecipeValues,
        description=(
            "The checkpoints and LoRAs its kept pictures used, with how many "
            "pictures each, most used first: the input to the picture filter."
        ),
    )
    default_recipe: DefaultRecipePayload | None = Field(
        None,
        description=(
            "Null on the grid (it samples stored runs per workflow); filled "
            "on the detail route and on every write's answer."
        ),
    )
    unsaved_changes: int = Field(
        0,
        description=(
            "How many changes wait on this workflow, unsaved "
            "(`GET /workflows/{workflow_id}/changes`): what a card's *Unsaved* "
            "badge is drawn from. 0 when nothing waits."
        ),
    )
    vram: "WorkflowVram | None" = Field(
        None,
        description=(
            "What a ComfyUI run of this workflow needs on the GPU, learned "
            "from its measured runs, and whether it runs alone."
        ),
    )
    thumbnail: WorkflowThumbnail | None = Field(
        None, description="Its custom thumbnail, or null when it has none."
    )


class WorkflowVramPeak(BaseModel):
    """One measured run of a workflow, newest first."""

    peak_mb: int
    pixels: int | None = Field(
        None, description="The size of the image the run worked on, when known."
    )
    outcome: Literal["completed", "failed", "oom", "aborted"]
    at: str
    used: bool = Field(
        description="One of the (up to) five runs the need is taken from."
    )


class WorkflowVram(BaseModel):
    """A workflow's GPU memory, as the VRAM arbiter admits its runs."""

    need_mb: int | None = Field(
        None,
        description=(
            "What a run like the newest needs: the largest of the newest five "
            "peaks measured at about its image size, with 10 % headroom; null "
            "when never measured there (its runs then keep other heavy work "
            "off the GPU)."
        ),
    )
    measured_runs: int = 0
    exclusive: bool = Field(
        False, description="Runs alone on the GPU: PixlStash moves its own work off it."
    )
    exclusive_source: Literal["owner", "oom"] | None = Field(
        None,
        description="owner when set on the card, oom when set after it ran out of memory.",
    )
    exclusive_at: str | None = None
    trend: Literal["rising", "falling", "flat"] | None = Field(
        None,
        description=(
            "The mean of the newest five peaks against the five before, "
            "beyond 10 %; null below ten measured runs."
        ),
    )
    peaks: list[WorkflowVramPeak] = Field(
        default_factory=list,
        description="The kept peaks, newest first; on the detail route only.",
    )


WorkflowCard.model_rebuild()


class WorkflowCards(BaseModel):
    """``GET /workflows``: the grid, one entry per workflow, and what it left out.

    ``one_offs`` and ``hidden`` are counts rather than rows on purpose: both
    sets are excluded from ``cards``, and the view offers them as a way back in
    rather than as clutter. Both still open on the detail route.
    """

    cards: list[WorkflowCard]
    one_offs: int = 0
    hidden: int = 0
    successors: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Each retired workflow id and the workflow that took its place. "
            "A tab that missed the `renamed` map of a `workflows_changed` "
            "event while its socket was down follows its selection with it."
        ),
    )


class ModelFixRow(BaseModel):
    """One model replaced in a workflow, as the Workflow tab shows it."""

    slot_label: str
    was: str = Field(description="The file the workflow originally loaded.")
    now: str = Field(description="The file it loads instead.")
    slot_kind: Literal["checkpoint", "vae", "text_encoder"] = Field(
        description=(
            "The kind of model the slot takes, which is also the shelf kind "
            "of `now`: the Workflow tab row the fix belongs to."
        )
    )


class KindOffer(BaseModel):
    """A loader's model the shelf files as another kind than the loader takes."""

    address: str = Field(description="The default-recipe loader it is offered on.")
    model_id: int = Field(description="The shelf model, for `PATCH /models`.")
    file_kind: str = Field(description="What the shelf files it as now.")
    suggested_kind: str = Field(description="What every workflow loads it as.")
    suggested_by: int = Field(description="How many workflows load it so.")
    suggested_fields: list[str] = Field(default_factory=list)


class WorkflowCardDetail(BaseModel):
    """``GET /workflows/{workflow_id}``: one workflow opened."""

    card: WorkflowCard
    notes: str | None = None
    hidden: bool = False
    variants: list[WorkflowVariant] = Field(default_factory=list)
    pins: list[ParameterAddress] | None = Field(
        None,
        description=(
            "The parameters the owner pinned, addressed as `PUT "
            "/workflows/{workflow_id}/pins` takes them. `null` is a workflow nobody has "
            "pinned on, so the client's own default pins apply; `[]` is "
            "somebody who unpinned everything. Without this the pins were "
            "write-only and the Workflow tab could not draw the pin it sets."
        ),
    )
    graph_base_models: list[str] | None = Field(
        None,
        description=(
            "The base-model files the graph a run would submit names, as the "
            "graph spells them (folders included), for a card whose own "
            "`models` name no base model: its name was never recorded or was "
            "forgotten, but the workflow file or a picture's embedded graph "
            "still says which file it loads. A PixlStash shelf loader's id is "
            "served as the file that shelf row names, `(model no longer on the "
            "shelf)` or `(unnamed shelf model)`. `[]` is a graph that was read and "
            "loads no base model (an upscaler); `null` is one that was not "
            "read - the card names its base model, or has no graph to read."
        ),
    )
    model_fixes: list[ModelFixRow] = Field(
        default_factory=list,
        description=(
            "The models the owner replaced in this workflow's base graph "
            "because the original is gone (`PUT /workflows/{workflow_id}/"
            "model-fix`). A run loads `now` wherever the graph names `was`."
        ),
    )
    kind_offers: list[KindOffer] = Field(
        default_factory=list,
        description=(
            "Default-recipe loaders whose model the shelf files as a "
            "checkpoint or Unclassified while every workflow loads it as the "
            "kind this loader takes (#1962): the shelf's `suggested_kind`, "
            "offered here too. Empty once the owner has decided the kind."
        ),
    )


# ── The writes (v1.12 B4) ───────────────────────────────────────────────────
# Every ceiling below is here so a hand-made request cannot turn one of these
# whole-set writes into a place to park a document. The forms the frontend
# offers are nowhere near any of them.
MAX_NAME_LENGTH = 200
MAX_NOTES_LENGTH = 4000
MAX_LABEL_LENGTH = 200
MAX_VALUE_LENGTH = 2000
# A pin list and a parameter form are small.
MAX_DEFAULTS = 200
MAX_PINS = 200
MAX_INPUTS = 200
# Extra pictures one picture input takes: the widest autogrow input ComfyUI
# ships, so a longer list could never be wired (`workflow_fan_out.MAX_PICTURES`).
MAX_MORE_PICTURES = 100

# A run request's own ceilings. The picture list is capped at the same place
# the shipped run route caps a selection, because it is the same gesture.
MAX_RUN_PICTURES = MAX_RUNS_PER_REQUEST
MAX_RUN_LORAS = 32
# SQLite's INTEGER ceiling. An id past it is not a picture that is missing, it
# is a request no row could answer, and the driver says so with a 500.
MAX_PICTURE_ID = 2**63 - 1
MAX_PROMPT_LENGTH = 20000
# A skin-detail people spec carries Mark where selections, which hold up to 20,000 points.
MAX_SKIN_DETAIL_SPEC = 1_000_000
# A typed expression is a phrase, not a prompt.
MAX_EXPRESSION_LENGTH = 500
# Faces one run redraws: each is a whole pass over the picture.
MAX_RUN_FACES = 20

# How deep the runnable-source resolver looks for a picture or an instance to
# run. The tiers want the card's BEST, and one candidate is not enough: the
# best-rated picture may be a JPEG carrying no graph at all.
#
# Kept small because tier 2 OPENS each candidate to read its embedded metadata,
# and the pre-flight is a route a selection panel calls on every change: the
# cost is (groups x this), and `picture_ids` admits 200 pictures, so a large
# number here is thousands of synchronous file reads per keystroke-ish gesture.
# `fetch_object_info` is not cached either, so a panel calling the pre-flight
# per keystroke also hits ComfyUI once per call; both costs want the same fix.
# ponytail: a constant; a per-request cache of "this picture carries no graph"
# and of `object_info` would let it grow if a card is ever found whose best
# five are all JPEGs.
BEST_PICTURE_DEPTH = 5

# How a saved recipe spells a parameter address in its free-form overrides map
# (``saved_recipe.overrides``, B6). A slot label never contains a slash and
# neither does a widget name, so the last one separates the two.
OVERRIDE_ADDRESS_SEPARATOR = "/"

# A workflow is named either by ``auto:`` and the core hash that IS the
# automatic group, or by ``manual:`` and the uuid hex of a manual one. Checked
# rather than trusted, so a malformed id is a 422 naming the parameter instead
# of a write against a workflow nothing will ever read. Checked with
# `fullmatch`: `$` also matches before a trailing newline, so `.match` let
# `<id>\n` through.
_WORKFLOW_ID_RE = re.compile(WORKFLOW_ID_PATTERN)

# The extension a picture keeps when it is uploaded into ComfyUI's input folder.
# Anything else is dropped rather than carried into a name another program
# resolves as a path.
_UPLOAD_EXTENSION_RE = re.compile(r"^\.[a-z0-9]{1,8}$")
_PIXEL_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
# How alike (`SequenceMatcher`, extensions off) a shelf file's name must read
# to a missing file's to be offered as that file renamed: 0.80 for a flan T5
# shelved as `flan-t5-xxl_…` where a graph asks for `t5xxl_flan_latest_…`,
# 0.61 for the nearest other T5.
LIKELY_SAME_FILE_RATIO = 0.75
# Words a model file's name uses for its kind, which a missing file and its
# misfiled copy must share (`_misfiled_copy`).
_KIND_NAME_MARKERS = {
    FILE_VAE: ("vae",),
    FILE_TEXT_ENCODER: ("t5", "clip", "encoder", "llama", "qwen", "gemma", "bert"),
}
# The stock loaders Open in ComfyUI puts the pack's digest loaders in for,
# whether or not ComfyUI lists their files. A run swaps more, and only for a
# file ComfyUI lacks (`_digest_swap_kind`).
_PACK_MODEL_LOADERS = {"VAELoader": FILE_VAE, "CLIPLoader": FILE_TEXT_ENCODER}
# The name `_upload_files` gives a hashed picture, read back for its content:
# a loader still holding one says what its run loaded (`_made_from`). A run
# with a selection names its upload for the selection too (`-mask-<digest>`),
# and that loader still read the picture.
_UPLOAD_NAME_RE = re.compile(
    r"pixlstash-[0-9a-zA-Z]+-\d+-([0-9a-f]{64})(?:-mask-[0-9a-f]{16})?"
    r"(?:\.[a-z0-9]{1,8})?"
)
# Any upload carrying a selection's mask, whichever content stands in its name
# (a digest, or a not-yet-hashed file's mtime and size).
_MASKED_UPLOAD_RE = re.compile(
    r"pixlstash-[0-9a-zA-Z]+-\d+-[0-9a-f-]+-mask-[0-9a-f]{16}(?:\.[a-z0-9]{1,8})?"
)


def _masked_loaders(graph: dict) -> frozenset[str]:
    """The ``LoadImage`` nodes of *graph* holding a masked upload: the pack's
    loader, fetching the picture by id, would lose the mask."""
    return frozenset(
        str(node_id)
        for node_id, node in graph.items()
        if isinstance(node, dict)
        and node.get("class_type") == "LoadImage"
        and isinstance((node.get("inputs") or {}).get("image"), str)
        and _MASKED_UPLOAD_RE.fullmatch(node["inputs"]["image"])
    )


class WorkflowCardEdit(BaseModel):
    """``PATCH /workflows/{workflow_id}``: the fields the request carries, and no more.

    ``null`` for ``name`` or ``notes`` clears it, which is the workflow's own
    default and not the same as leaving the field out - so the handler reads
    ``exclude_unset`` rather than testing for ``None``.
    """

    name: str | None = Field(None, max_length=MAX_NAME_LENGTH)
    notes: str | None = Field(None, max_length=MAX_NOTES_LENGTH)
    hidden: bool | None = None
    exclusive: bool | None = Field(
        None,
        description=(
            "Run alone on the GPU. true sets it as the owner's choice; false "
            "or null clears it, including one set after an out-of-memory run."
        ),
    )
    forget_vram_peaks: bool | None = Field(
        None,
        description=(
            "true forgets every GPU peak measured for it, so its next run is "
            "measured again. Leaves running alone as it is."
        ),
    )
    thumbnail_pinned: bool | None = Field(
        None,
        description=(
            "Show its custom thumbnail over its pictures (true), or only "
            "until it has pictures (false). 409 when it has no thumbnail."
        ),
    )


def _one_row_per_address(entries) -> None:
    """Refuse a whole-set write that names one parameter twice.

    Both tables these feed are keyed on the address ``slot_label/input_name``, so a
    repeated address is a UNIQUE violation out of the database - a 500 for
    what is a bad request, and the same class as the ``fixed``-without-a-
    picture CHECK the model beside this one pre-validates. Refused here for
    the same reason, rather than left for whichever of the two constraints the
    caller happens to trip first.
    """
    seen = set()
    for entry in entries:
        address = (entry.slot_label, entry.input_name)
        if address in seen:
            raise ValueError(
                f"{entry.input_name!r} is named twice for one slot; each "
                "parameter may appear once."
            )
        seen.add(address)


class ParameterAddress(BaseModel):
    """One parameter of a workflow, by address: ``<slot_label>/<input_name>``.

    ``slot_label`` is a ``core:<label>`` shared by every topology of the
    workflow, or a label on its base topology; never a node id, which every
    re-serialisation renumbers.
    """

    slot_label: str = Field(min_length=1, max_length=MAX_LABEL_LENGTH)
    input_name: str = Field(min_length=1, max_length=MAX_LABEL_LENGTH)


class CardDefault(ParameterAddress):
    """One parameter the owner has set this workflow to start from.

    ``name`` names it on screen; left out, a name it has stands, and ``""``
    clears it.
    """

    value: bool | int | float | str
    name: str | None = Field(None, max_length=MAX_LABEL_LENGTH)


class CardDefaults(BaseModel):
    """``PUT /workflows/{workflow_id}/defaults``: the whole parameter edit set.

    Whole rather than per parameter, because the form shows every featured
    parameter at once - so an empty list is somebody clearing them all, which
    is a state and not a no-op. Parameters only: an address naming a model
    loader's file or a ``lora:`` is refused, because those rows are the
    default recipe's models and LoRAs, which this form does not show.
    """

    defaults: list[CardDefault] = Field(default_factory=list, max_length=MAX_DEFAULTS)

    @field_validator("defaults")
    @classmethod
    def _bounded_values(cls, value: list[CardDefault]) -> list[CardDefault]:
        for default in value:
            if len(str(default.value)) > MAX_VALUE_LENGTH:
                raise ValueError(
                    f"A parameter value is longer than {MAX_VALUE_LENGTH} characters."
                )
            address = (
                f"{default.slot_label}{OVERRIDE_ADDRESS_SEPARATOR}{default.input_name}"
            )
            if not is_parameter_address(address):
                raise ValueError(
                    f"{address!r} names a model or a LoRA, not a parameter."
                )
        _one_row_per_address(value)
        return value


class DefaultLoraEdit(BaseModel):
    """``PUT /workflows/{workflow_id}/default-lora``: one LoRA in or out.

    ``asset`` names one of the workflow's own LoRAs as ``lora-summary`` does.
    ``include`` true puts it in the default recipe (at ``strength``, else the
    strength its pictures used most, else 1), false keeps it out, and null
    drops the edit so its pictures decide again.
    """

    asset: str | None = Field(None, pattern=r"^asset:[0-9a-f]{64}$")
    include: bool | None
    strength: float | None = Field(None, ge=-100, le=100)
    # Clearing only: the edit's own digest, as `default_recipe.loras[].sha256`
    # has it, which names an edit whose file has since left the shelf.
    sha256: str | None = Field(None, pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def _names_one_lora(self) -> "DefaultLoraEdit":
        if self.include is not None and self.asset is None:
            raise ValueError("Adding or excluding a LoRA names it by `asset`.")
        if self.include is None and self.asset is None and self.sha256 is None:
            raise ValueError("Clearing an edit names it by `asset` or `sha256`.")
        return self


# A model fix's slot kinds as its refusals say them.
_FIX_KIND_NAMES = {
    FILE_CHECKPOINT: "checkpoint",
    FILE_VAE: "VAE",
    FILE_TEXT_ENCODER: "text encoder",
}


class ModelFix(BaseModel):
    """``PUT /workflows/{workflow_id}/model-fix``: replace a model, or undo that.

    ``was`` is the file the workflow names, as the graph spells it; ``now`` a
    file on the model shelf, or ``null`` to load the original again.
    ``slot_kind`` names the kind of slot being fixed; the shelf kind of
    ``now`` decides it when left out, and an undo without it undoes every
    kind.
    """

    was: str = Field(min_length=1, max_length=MAX_VALUE_LENGTH)
    now: str | None = Field(None, min_length=1, max_length=MAX_VALUE_LENGTH)
    slot_kind: Literal["checkpoint", "vae", "text_encoder"] | None = None


class CardPins(BaseModel):
    """``PUT /workflows/{workflow_id}/pins``: which parameters the form shows first.

    ``null`` forgets the workflow's pins, so the defaults apply again; ``[]`` is
    somebody who unpinned everything, which the hub keeps as a row.
    """

    pins: list[ParameterAddress] | None = Field(None, max_length=MAX_PINS)


class FormInput(BaseModel):
    """One input of a workflow's graph a parameter row can set."""

    slot_label: str
    input_name: str
    value: bool | int | float | str = Field(
        description="What the workflow's graph holds, which a run uses unasked."
    )
    kind: Literal["number", "text", "boolean", "choice"] | None = Field(
        None,
        description=(
            "What ComfyUI's `object_info` declares it as. Null where ComfyUI "
            "did not answer, does not know the node, or declares a list it "
            "names no choices of; the type of `value` is then the only clue."
        ),
    )
    options: list[str] | None = Field(
        None, description="What a `choice` may be set to, as ComfyUI lists it."
    )
    exposed: bool = Field(
        description="Whether it is one of the workflow's parameters already."
    )


class FormNode(BaseModel):
    """One node of a workflow's graph, with the inputs a row can set."""

    node_id: str = Field(
        description=(
            "The node's id in the graph read, for telling two nodes of one "
            "class apart on screen. Not an address: every re-serialisation "
            "renumbers it."
        )
    )
    title: str
    class_type: str
    inputs: list[FormInput]


class WorkflowFormInputs(BaseModel):
    """``GET /workflows/{workflow_id}/form-inputs``."""

    nodes: list[FormNode] = Field(default_factory=list)


class CardPictureInput(ParameterAddress):
    """How one picture input of a workflow is filled.

    ``fixed`` names a picture by content (``pixel_sha``) rather than by id,
    because SQLite reuses a vault id the moment the next import lands. A
    client may pin by ``picture_id`` instead and the server stores that
    picture's content (#1457): the grid projection a picker hands back carries
    no ``pixel_sha``, and fetching one per pin is a round trip to learn a value
    the client never needs to hold.
    """

    mode: Literal["selection", "picker", "fixed"]
    pixel_sha: str | None = Field(None, max_length=64)
    picture_id: int | None = Field(None, ge=1, le=MAX_PICTURE_ID)


class CardPictureInputs(BaseModel):
    """``PUT /workflows/{workflow_id}/inputs``: its whole picture-input setup."""

    inputs: list[CardPictureInput] = Field(default_factory=list, max_length=MAX_INPUTS)

    @field_validator("inputs")
    @classmethod
    def _fixed_names_a_picture(
        cls, value: list[CardPictureInput]
    ) -> list[CardPictureInput]:
        for entry in value:
            if entry.mode == "fixed" and not (
                entry.pixel_sha or entry.picture_id is not None
            ):
                raise ValueError("A fixed input must name a picture.")
        _one_row_per_address(value)
        return value


class WorkflowLoraUse(BaseModel):
    """One LoRA file across a workflow, as the inspector's pile lists it."""

    asset: str = Field(
        description=(
            "The file's reference in the stored graphs (`asset:<sha256>`): "
            "what the picture listing's `workflow_lora` takes. Empty on the "
            "row for pictures that loaded none of the LoRAs that change."
        )
    )
    filename: str | None = Field(
        None, description="The file, or null where its name was forgotten."
    )
    name: str | None = Field(
        None,
        description=(
            "What to call it: the model shelf's title where exactly one shelf "
            "model answers to the file, else the filename without folders, "
            "extension or quant. Null where the name was forgotten."
        ),
    )
    on_shelf: bool = False
    sha256: str | None = Field(
        None,
        description=(
            "The one shelf LoRA file this is, by content digest (not the "
            "`asset` hash, which is of its name), or null when the shelf "
            "cannot say. `PUT …/default-lora` accepts exactly these."
        ),
    )
    pictures: int = 0
    picture_ids: list[int] = Field(
        default_factory=list,
        description="Its best kept pictures, best first, for a strip. At most 3.",
    )


class WorkflowLoraSummary(BaseModel):
    """``GET /workflows/{workflow_id}/lora-summary``: its LoRAs in two parts.

    ``shared`` is the LoRAs every kept picture of the workflow loaded;
    ``varying`` is the rest, most pictures first; ``without`` is the pictures
    that loaded none of ``varying``. ``pictures`` is what both are counted
    against, and leaves out pictures whose graph could not be read.
    """

    workflow_id: str
    pictures: int = 0
    shared: list[WorkflowLoraUse] = Field(default_factory=list)
    varying: list[WorkflowLoraUse] = Field(default_factory=list)
    without: WorkflowLoraUse | None = None
    cover_asset: str | None = Field(
        None,
        description=(
            "Which of `varying` the `cover` picture loaded, for the top of "
            "the pile. Null without `cover`, or when it loaded none of them."
        ),
    )


# The optional stages a graph can have (`workflow_identity.SPECIAL_GROUPS`).
Stage = Literal["upscale", "face_detailer", "seed_variance", "intermediate_save"]


class RunUpscale(BaseModel):
    """An upscale a run adds before each save (#1868), on a graph with none.

    PixlStash's own: *model* (an upscaler on the shelf, by digest), then a
    Lanczos resize to *factor*; with no model, the resize alone. For this run
    only, never saved into the workflow.
    """

    factor: float = 2.0
    model_sha256: str | None = Field(None, min_length=64, max_length=64)

    @field_validator("factor")
    @classmethod
    def _offered_factor(cls, value: float) -> float:
        if value not in run_service.UPSCALE_FACTORS:
            raise ValueError(
                "factor is one of "
                + ", ".join(f"{f:g}" for f in run_service.UPSCALE_FACTORS)
                + "."
            )
        return value


class RunLora(BaseModel):
    """One LoRA slot a run fills, addressed the way #1377 addresses a slot.

    A slot is a **node and a field**, never just a node: a stacker holds
    ``lora_name_1`` and ``lora_name_2`` on one node and they are two slots. The
    strengths are this run's, applied over whatever the graph carried. With no
    ``strength_clip``, the CLIP strength follows ``strength_model`` where the
    graph had the two as one number, and stays as it was where they were set
    apart.
    """

    node_id: str = Field(min_length=1, max_length=MAX_LABEL_LENGTH)
    field: str = Field("lora_name", min_length=1, max_length=MAX_LABEL_LENGTH)
    sha256: str = Field(min_length=1, max_length=64)
    strength_model: float | None = Field(None, ge=-10.0, le=10.0)
    strength_clip: float | None = Field(None, ge=-10.0, le=10.0)


class RunAddedLora(BaseModel):
    """One shelf LoRA a run ADDS, in a loader of its own, over whatever the graph loads.

    No slot is named: a new loader is spliced in right after the model source
    on the run's own copy (``plan_lora_insertion`` / ``insert_adapter``), so the
    workflow keeps every LoRA it already loads and a graph with no loader at
    all can still take one. A LoRA the graph already loads is not added a
    second time; its strengths are set on the loader that has it. With no
    ``strength_clip``, a new loader takes ``strength_model`` for both.
    """

    sha256: str = Field(min_length=1, max_length=64)
    strength_model: float | None = Field(None, ge=-10.0, le=10.0)
    strength_clip: float | None = Field(None, ge=-10.0, le=10.0)


class RunLoraSlot(BaseModel):
    """One LoRA slot a run skips (#1478), addressed as :class:`RunLora` addresses it.

    A skip is for THIS run: the loader is bypassed on the run's own copy of the
    graph and the stored workflow keeps it. Editing the workflow for good is
    ``PUT /workflows/{workflow_id}/lora-chain``.
    """

    node_id: str = Field(min_length=1, max_length=MAX_LABEL_LENGTH)
    field: str = Field("lora_name", min_length=1, max_length=MAX_LABEL_LENGTH)


class RunChoice(BaseModel):
    """A sampler or scheduler this run uses in place of the graph's.

    The answer to ``missing_choices``, addressed by node as that reason names
    it. For THIS run only; the workflow keeps its own value.
    """

    node_id: str = Field(min_length=1, max_length=MAX_LABEL_LENGTH)
    field: Literal["sampler_name", "scheduler"]
    value: str = Field(min_length=1, max_length=MAX_LABEL_LENGTH)


class RunModel(BaseModel):
    """One model a run loads at one loader, over the default recipe (#1622).

    ``address`` is ``core:<label>/<widget>`` (or a base topology's
    ``<slot label>/<widget>``), the address a workflow's default recipe names
    its models by. Exactly one of ``filename`` (as ComfyUI or the shelf spells
    it) and ``sha256`` (a shelf model).
    """

    address: str = Field(min_length=3, max_length=MAX_LABEL_LENGTH)
    filename: str | None = Field(None, min_length=1, max_length=MAX_VALUE_LENGTH)
    sha256: str | None = Field(None, min_length=64, max_length=64)

    @model_validator(mode="after")
    def _one_way_to_name_it(self) -> "RunModel":
        if (self.filename is None) == (self.sha256 is None):
            raise ValueError("Name the model by filename or by sha256, not both.")
        if OVERRIDE_ADDRESS_SEPARATOR not in self.address:
            raise ValueError("A model address is <slot>/<widget>.")
        return self


class RunValue(ParameterAddress):
    """One parameter this run sets, over the workflow's default recipe."""

    value: bool | int | float | str


class RunComposition(BaseModel):
    """One boxed item of a collage: a picture pasted into its box over the input,
    or with ``figure: "person"`` a grey figure filling it (a person's size and
    place, whose looks come from their reference pictures).

    ``box`` is ``[x, y, w, h]`` as fractions of the input's frame (the picture 1
    the run draws on, after any canvas crop). ``w`` and ``h`` are above zero.
    """

    picture_id: int | None = Field(None, ge=1, le=MAX_PICTURE_ID)
    figure: Literal["person"] | None = None
    box: list[float] = Field(min_length=4, max_length=4)

    @model_validator(mode="after")
    def _a_picture_or_a_figure(self) -> "RunComposition":
        if (self.picture_id is None) == (self.figure is None):
            raise ValueError(
                "A composition item is a picture (picture_id) or a person's "
                'figure (figure: "person"), one of the two.'
            )
        return self

    @field_validator("box")
    @classmethod
    def _inside_the_frame(cls, box: list[float]) -> list[float]:
        x, y, w, h = box
        if not (0 <= x <= 1 and 0 <= y <= 1 and 0 < w <= 1 and 0 < h <= 1) or (
            x + w > 1 + 1e-9 or y + h > 1 + 1e-9
        ):
            raise ValueError(
                "A composition box is [x, y, w, h] as fractions of the frame, "
                "wholly inside it: x and y from 0 to 1, w and h above 0, and "
                "x + w and y + h at most 1."
            )
        return box


class RunInput(ParameterAddress):
    """One picture input this run fills, by the address the pre-flight gave.

    ``picture_id`` is the picture it gets on every submission of this run;
    ``null`` says "my selection goes here", which is how a caller picks the
    input a selection feeds when more than one is open.

    ``more_picture_ids`` are further pictures for the same input, each wired
    into the next free image slot of what the input feeds
    (`services/workflow_fan_out.py`). They need a ``picture_id`` to fan out
    from: a selection has no single picture to clone.

    ``composition`` is a collage of these boxed items (pictures, and people's
    grey figures) drawn over the input's picture 1, which it then stands in for
    as picture 1
    (`services/workflow_composition.py`). It takes no slot of the input's
    capacity and is never saved to the library. It needs a ``picture_id`` too.
    """

    picture_id: int | None = Field(None, ge=1, le=MAX_PICTURE_ID)
    more_picture_ids: list[Annotated[int, Field(ge=1, le=MAX_PICTURE_ID)]] = Field(
        default_factory=list, max_length=MAX_MORE_PICTURES
    )
    composition: list[RunComposition] | None = Field(default=None, max_length=16)

    @model_validator(mode="after")
    def _more_needs_a_picture(self):
        if self.more_picture_ids and self.picture_id is None:
            raise ValueError(
                "more_picture_ids needs a picture_id: extra pictures fan out from "
                "one picture, not from a selection."
            )
        if self.composition and self.picture_id is None:
            raise ValueError(
                "composition needs a picture_id: the collage is built on one "
                "picture, not on a selection."
            )
        if len(set(self.more_picture_ids)) != len(self.more_picture_ids) or (
            self.picture_id in self.more_picture_ids
        ):
            raise ValueError(
                "more_picture_ids names each picture once, and not picture_id: a "
                "repeat would be cloned into a second slot and use up capacity."
            )
        return self


class RunCanvas(BaseModel):
    """The canvas a scene run draws on; null in each is the workflow's own.

    ``aspect`` centre-crops the input's picture 1 before anything reads it.
    ``megapixels`` sets every canvas node's size (an ``ImageScaleToTotalPixels``
    that a ``GetImageSize`` reads).
    """

    aspect: CanvasAspect | None = None
    megapixels: CanvasMegapixels | None = None


class RunDestination(BaseModel):
    """Where a run with no source picture files its output."""

    set_id: int | None = None
    project_id: int | None = None
    character_id: int | None = None


class WorkflowChanges(BaseModel):
    """A set of changes to a workflow (#1849), in the words a run already uses.

    What the Workflow tab holds unsaved, what a run changed, and what Save and
    Save as new take in their request are all this one shape, so there is one
    way a change is applied: the run planner's. ``models`` picks a file per
    loader address, ``loras`` sets a loader's LoRA and its default strengths,
    ``skip_loras`` removes a loader, ``stages`` switches an optional stage on
    or off, and ``values`` are parameters.

    **Nothing here is who a picture is of.** A LoRA attached to a person is
    never part of a workflow: an entry of ``loras`` naming one is not counted
    and no save writes it. Prompt, seed, count and the pictures put in belong
    to a run or a recipe and have no field here.
    """

    models: list[RunModel] = Field(default_factory=list, max_length=MAX_DEFAULTS)
    loras: list[RunLora] = Field(default_factory=list, max_length=MAX_RUN_LORAS)
    skip_loras: list[RunLoraSlot] = Field(
        default_factory=list, max_length=MAX_RUN_LORAS
    )
    stages: dict[Stage, bool] = Field(default_factory=dict)
    values: list[RunValue] = Field(default_factory=list, max_length=MAX_DEFAULTS)

    @model_validator(mode="after")
    def _one_answer_per_thing(self) -> "WorkflowChanges":
        """One pick per loader, one value per parameter, a slot set or removed."""
        addresses = [model.address for model in self.models]
        if len(set(addresses)) != len(addresses):
            raise ValueError("One model per loader address.")
        _one_row_per_address(self.values)
        for value in self.values:
            # Stored, and read back on every grid: bounded like a default.
            if len(str(value.value)) > MAX_VALUE_LENGTH:
                raise ValueError(
                    f"A parameter value is longer than {MAX_VALUE_LENGTH} characters."
                )
            if isinstance(value.value, float) and not math.isfinite(value.value):
                raise ValueError("A parameter value must be a finite number.")
        slots = [(item.node_id, item.field) for item in self.loras]
        if len(set(slots)) != len(slots):
            raise ValueError("One entry per LoRA slot.")
        both = set(slots) & {(item.node_id, item.field) for item in self.skip_loras}
        if both:
            raise ValueError(
                "LoRA slot "
                + ", ".join(f"{field} on node {node}" for node, field in sorted(both))
                + " is both set and removed."
            )
        return self

    def over(self, other: "WorkflowChanges") -> "WorkflowChanges":
        """These changes with *other*'s on top: *other* wins thing by thing.

        A slot *other* removes is no longer set, and one it sets is no longer
        removed, whichever of the two this set said. Never fails: two sets
        that each fit the limits can be more than one together, which is for
        the caller to refuse (:meth:`too_many`) and no reason to fail a read.
        """
        models = {m.address: m for m in [*self.models, *other.models]}
        values = {
            (v.slot_label, v.input_name): v for v in [*self.values, *other.values]
        }
        set_here = {(i.node_id, i.field): i for i in self.loras}
        gone_here = {(i.node_id, i.field): i for i in self.skip_loras}
        for item in other.loras:
            gone_here.pop((item.node_id, item.field), None)
            set_here[(item.node_id, item.field)] = item
        for item in other.skip_loras:
            set_here.pop((item.node_id, item.field), None)
            gone_here[(item.node_id, item.field)] = item
        # Built from validated entries, one per key: only the lengths could
        # fail validation here.
        return WorkflowChanges.model_construct(
            models=list(models.values()),
            loras=list(set_here.values()),
            skip_loras=list(gone_here.values()),
            stages={**self.stages, **other.stages},
            values=list(values.values()),
        )

    def less(self, other: "WorkflowChanges") -> "WorkflowChanges":
        """These changes without each one *other* holds exactly.

        Thing by thing: a model address, a LoRA slot (set or removed), a
        stage, a parameter. One that *other* answers differently stays.
        """
        models = {m.address: m for m in other.models}
        values = {(v.slot_label, v.input_name): v for v in other.values}
        # A slot *other* removes is held as None, one it sets as the entry.
        slots = {
            **{(i.node_id, i.field): i for i in other.loras},
            **{(i.node_id, i.field): None for i in other.skip_loras},
        }
        return WorkflowChanges.model_construct(
            models=[m for m in self.models if models.get(m.address) != m],
            loras=[i for i in self.loras if slots.get((i.node_id, i.field)) != i],
            skip_loras=[
                i
                for i in self.skip_loras
                if slots.get((i.node_id, i.field), i) is not None
            ],
            stages={
                s: on for s, on in self.stages.items() if other.stages.get(s) != on
            },
            values=[
                v for v in self.values if values.get((v.slot_label, v.input_name)) != v
            ],
        )

    def too_many(self) -> bool:
        """Whether this is more than one save takes: the limits of each list,
        which two sets laid over each other can pass together."""
        return (
            max(len(self.models), len(self.values)) > MAX_DEFAULTS
            or max(len(self.loras), len(self.skip_loras)) > MAX_RUN_LORAS
        )

    def changes_the_graph(self) -> bool:
        """Whether a save of these makes a new version: a model or a LoRA
        loader changed. Stages and parameters are defaults, stored beside the
        graph, and change no graph."""
        return bool(self.models or self.loras or self.skip_loras)

    def count(self) -> int:
        return (
            len(self.models)
            + len(self.loras)
            + len(self.skip_loras)
            + len(self.stages)
            + len(self.values)
        )


_ASSIST_ID = Annotated[str, Field(pattern=r"^[a-z0-9_]+$", max_length=64)]


class PromptAssistPick(BaseModel):
    """A shipped preset, by its option id."""

    model_config = ConfigDict(extra="forbid")

    id: _ASSIST_ID


class PromptAssistText(BaseModel):
    """Text the owner typed into a category, used as given (trimmed and closed
    as a sentence). Render vocabulary in it is flagged, never refused."""

    model_config = ConfigDict(extra="forbid")

    text: str = Field(..., max_length=prompt_assist.MAX_TEXT_LENGTH)


class PromptAssistRequest(BaseModel):
    """The prompt assist's choices for one run (backend §25).

    The run carries choices, never stored state: a category left out takes
    the shipped default, so ``{}`` is the defaults. ``on: false`` names the
    context whose catalogue the pre-flight reports and adds nothing, so a
    surface whose group is off can still draw it.
    """

    model_config = ConfigDict(extra="forbid")

    context: Literal["photo", "sheet"] = "photo"
    on: bool = True
    choices: dict[_ASSIST_ID, Literal["none"] | PromptAssistPick | PromptAssistText] = (
        Field(default_factory=dict, max_length=16)
    )


class RunFace(BaseModel):
    """One face of a run that redraws several (Detail faces).

    What differs for this face, over the request it is in: ``values`` win over
    the request's at the same address, ``add_loras`` come before the request's,
    and ``prompt`` and ``expression`` stand in for the request's when given.
    """

    selection: Selection
    add_loras: list[RunAddedLora] = Field(
        default_factory=list, max_length=MAX_RUN_LORAS
    )
    values: list[RunValue] = Field(default_factory=list, max_length=MAX_DEFAULTS)
    prompt: str | None = Field(None, max_length=MAX_PROMPT_LENGTH)
    expression: str | None = Field(None, max_length=MAX_EXPRESSION_LENGTH)


class RunRequest(BaseModel):
    """``POST /workflows/run`` and its dry run, which take the same body.

    **Exactly one source**, and the three are different questions: pictures
    ask "run what made these", a saved recipe asks "run this look", and a
    ``workflow_id`` asks "run this workflow". ``target`` names the workflow
    that actually runs instead, over the pictures selected.

    **The default recipe and the request's values are applied here**, never
    written back into a graph: the stored document is content-addressed and
    rewriting it would change the identity of what is being run.
    """

    picture_ids: list[Annotated[int, Field(le=MAX_PICTURE_ID)]] = Field(
        default_factory=list, max_length=MAX_RUN_PICTURES
    )
    saved_recipe_id: int | None = None
    # A workflow (#1622): `auto:<core and families digest>` or an owner's group. It runs its
    # base topology's graph with its DEFAULT RECIPE applied by the server, and
    # this body's values, models, LoRAs and skipped stages over that. Only this
    # source goes without a LoRA attached to a person: who a picture is of is
    # a recipe's business, and `add_loras` is how such a run names somebody
    # by their LoRA (`character_id`, below, names one without).
    workflow_id: str | None = Field(None, max_length=MAX_LABEL_LENGTH)

    # A workflow to run instead of the source's, over its pictures; with its
    # default recipe applied, as a `workflow_id` source is.
    target: str | None = Field(None, max_length=MAX_LABEL_LENGTH)

    prompt: str | None = Field(None, max_length=MAX_PROMPT_LENGTH)
    negative: str | None = Field(None, max_length=MAX_PROMPT_LENGTH)
    # Whether a prompt enhancer rewrites this run's prompt (a group's
    # `prompt.enhancer` says the graph has one). False sends the prompt to the
    # encoder as written and cuts the enhancer out of the run's copy, so its
    # model is never loaded; null and true run the graph as it is.
    enhance_prompt: bool | None = None
    # Whether a blank picture (an `EmptyImage` a conditioning encoder reads,
    # as MiniMax H3 Image's text workflows feed one) stays in the run. False
    # takes it off the encoder's image input, so the run draws without it; null
    # and true run the graph as it is. Only a graph with one is changed.
    blank_picture: bool | None = None
    # The sampler a MiniMax H3 Image graph with a picture input samples with
    # (a group's `prompt.sampler_choice` says where the choice is offered).
    # "lcm" and null run the graph as saved; "euler" samples the run's copy
    # with Euler in place of LCM, and is a no-op on a graph without the choice.
    sampler: Literal["lcm", "euler"] | None = None
    # Whether a speed LoRA switched in by a boolean (a group's
    # `prompt.lightning` says the graph has one, as ComfyUI's "Enable Lightning
    # LoRA" templates do) is on for this run; null runs each as saved.
    lightning: bool | None = None
    # The canvas a scene run draws on (`RunCanvas`): an aspect that centre-crops
    # each picture-input's picture 1, and the megapixels of the canvas nodes.
    # Absent, or null in each, runs the workflow as saved.
    canvas: RunCanvas | None = None
    # Curated text for the model family added after the prompt (backend §25).
    # Absent is off, and that is load-bearing: a JSON layout prompt or a
    # `prompt: null` replay stays byte for byte what it was. With it applied,
    # `enhance_prompt: null` runs without the enhancer; `true` keeps it.
    prompt_assist: PromptAssistRequest | None = None
    loras: list[RunLora] = Field(default_factory=list, max_length=MAX_RUN_LORAS)
    # LoRAs this run adds in new loaders of their own, after `loras` and the
    # recipe's LoRAs are placed: nothing the graph loads is replaced, so a
    # workflow's own LoRAs keep running (Create with LoRA…). Needs ComfyUI's
    # node types, so an unreachable ComfyUI is a 400 rather than a run that
    # quietly leaves the LoRA out.
    add_loras: list[RunAddedLora] = Field(
        default_factory=list, max_length=MAX_RUN_LORAS
    )
    # LoRA slots this run goes without (#1478): each loader is bypassed on the
    # run's copy, its consumers reading its inputs. Applied to every group of
    # the run whose graph has that slot; a slot no graph has is a 400.
    skip_loras: list[RunLoraSlot] = Field(
        default_factory=list, max_length=MAX_RUN_LORAS
    )
    # Optional stages this run goes without (#1621): each is bypassed on the
    # run's copy, what the stage alone read is pruned, and a card whose stage
    # cannot be taken out is refused with `stage_not_skippable`, never run whole.
    skip_stages: list[Stage] = Field(default_factory=list, max_length=4)
    # Optional stages this run keeps although the workflow's default recipe
    # runs without them (#1849): the other half of `skip_stages`, so a stage
    # the default has switched off can be switched on for one run.
    keep_stages: list[Stage] = Field(default_factory=list, max_length=4)
    # An upscale this run adds before each save (#1868). Only on a graph with
    # no upscale stage of its own, which keeps its own row and is left alone.
    upscale: RunUpscale | None = None
    values: list[RunValue] = Field(default_factory=list, max_length=MAX_DEFAULTS)
    # Samplers and schedulers this run swaps in for ones this ComfyUI does not
    # list (`missing_choices`), applied last so they win over `values`.
    choices: list[RunChoice] = Field(default_factory=list, max_length=MAX_DEFAULTS)
    # The models this run loads, by loader address (#1622). A model from
    # another family than the one it replaces is flagged on the group
    # (`family_mismatch`) and still runs.
    models: list[RunModel] = Field(default_factory=list, max_length=MAX_DEFAULTS)

    count: int = Field(1, ge=1, le=MAX_RUNS_PER_REQUEST)
    seed_mode: Literal["new", "keep", "fixed"] = "new"
    seed: int | None = Field(None, ge=0, le=MAX_SEED_64)
    destination: RunDestination | None = None
    # Who the run's pictures are of, where its LoRAs do not say: a graph
    # loading people's LoRAs names them itself (`_lora_people`) and this is
    # not read for it. Bounded as every id here is: `MAX_PICTURE_ID` is
    # SQLite's INTEGER ceiling, not a count of pictures.
    character_id: int | None = Field(None, ge=1, le=MAX_PICTURE_ID)
    # Everyone the run's pictures are of, the Run popup's "Pictures are of".
    # Sent, it is the whole answer, LoRAs or not (`[]` is nobody): the owner
    # may take off a person whose LoRA runs for a look, or add one with no
    # LoRA. Left out, the LoRAs and `character_id` decide as above.
    character_ids: list[Annotated[int, Field(ge=1, le=MAX_PICTURE_ID)]] | None = Field(
        None, max_length=MAX_DEFAULTS
    )
    # Import the pictures held: soft-deleted at once, announced to nobody, for
    # the caller to keep or discard. "Create a training set…"'s character
    # sheets, which are not the library's until one is chosen.
    hold: bool = False
    # Detail face's "Then apply the skin detail again": the skin-detail plugin's
    # people spec (JSON text) to draw on each output, as a skin-detail result over
    # it. The run's source is the picture underneath, with no skin detail drawn.
    skin_detail: str | None = Field(None, max_length=MAX_SKIN_DETAIL_SPEC)
    # What fills each picture input of the workflow (#1457), first answer wins:
    # an entry here, a `fixed` pin whose picture is still kept, a stored
    # `selection` fed from `picture_ids`, and - once those have been applied
    # to every input - the one input still open when exactly one is, which the
    # selection fills with nothing here saying so. That last rule is why this
    # field is optional: it is needed only where two or more inputs are open,
    # and for a picture picked for one run. See `workflow_inputs.resolve_fills`.
    inputs: list[RunInput] = Field(default_factory=list, max_length=MAX_INPUTS)
    # "Run recipe" on ONE picture this workflow made: the picture is the run's
    # output, not what it should read, so a picture input takes what that
    # picture's own run loaded (`fill: "original"`) ahead of the selection. An
    # input whose original cannot be named, or is no longer kept, is filled as
    # on any other run. Without it the pictures are what the workflow runs
    # OVER, which is what an edit of an edit has to stay. The caller's word:
    # that this workflow made the picture is not checked here. Ignored unless
    # the request names exactly one picture.
    replay: bool = False
    # What waited on the workflow as the caller read it when it laid its form
    # (#1850): the `waiting` of the `GET …/changes` the Run popup read when it
    # opened, the whole set. The caller's statement of what the run saw and
    # not a write: nothing that waits is changed by it. Kept beside what the
    # run changed, so a save of the run can tell a change made since (in
    # another window, before Run was pressed) from one the run saw. Left
    # out, what waits when the run arrives is taken as seen; `{}` says
    # nothing waited. Only a run of a workflow by itself (`workflow_id`)
    # keeps anything, so it is ignored with pictures or a saved recipe, as
    # `replay` is where it does not apply, and by the pre-flight.
    waited: WorkflowChanges | None = None
    # Where on the picture the run changes (the Edit tab's Paint tools): the
    # selection as steps, rendered server-side into the picture's alpha
    # channel, which is the MASK its loader hands on. One picture only: a hand
    # selection belongs to the picture it was drawn on. A workflow whose
    # loader's MASK nothing reads is refused with `mask_not_read`.
    selection: Selection | None = None
    # What a face detailer draws the face with ("wide grin, eyes half closed"),
    # in place of the description it writes from the face itself. Flagged
    # `expression_not_applied` on a workflow that takes none.
    expression: str | None = Field(None, max_length=MAX_EXPRESSION_LENGTH)
    # Several faces of the one picture, redrawn in turn by this workflow in one
    # prompt: each starts from the picture the one before it made, and one
    # picture is saved (`services/face_passes.py`). Each carries its own
    # selection, so the request has none.
    faces: list[RunFace] = Field(default_factory=list, max_length=MAX_RUN_FACES)
    # How far the Extend tool extends the one picture: written into the
    # `ImagePadForOutpaint` its loader feeds. A workflow with none is refused
    # with `extend_not_read`. Never with a selection: a run inpaints or
    # outpaints.
    extend: Extension | None = None

    @field_validator("inputs")
    @classmethod
    def _one_fill_per_input(cls, value: list[RunInput]) -> list[RunInput]:
        """One entry per address, and the selection sent to one input at most.

        A selection is the run's repeat axis, so two inputs both taking it
        would have to agree on which picture each submission reads - which is
        two selections, and the request has one.
        """
        _one_row_per_address(value)
        if sum(entry.picture_id is None for entry in value) > 1:
            raise ValueError("At most one input can take the selection.")
        return value

    # A new run is a new picture, NOT a variant of the one it was made from
    # (v1.12 B7). The shipped run routes stack by default and this one does
    # not: those replay one picture's own recipe, where the output genuinely
    # is another take of that picture, while this runs a card and the pictures
    # that named it are its source rather than its subject.
    @field_validator("picture_ids")
    @classmethod
    def _one_run_per_picture(cls, value: list[int]) -> list[int]:
        """Drop repeats, keeping first-seen order.

        The retired `run_i2i` de-duplicated its `picture_ids` (`_int_list`) and
        this route grouped whatever it was handed, so `[5, 5]` put picture 5 in
        a group twice. It never multiplied the submissions - `count` governs
        those - but the group REPORTED covering a picture twice, which is a
        wrong answer to "what would this run", and the pre-flight and the run
        share this body.
        """
        return list(dict.fromkeys(value))

    @model_validator(mode="after")
    def _a_slot_is_filled_or_skipped(self) -> "RunRequest":
        """A slot named both in ``loras`` and in ``skip_loras`` is refused (422).

        Filling a slot and skipping it are opposite answers to one question,
        and picking either would be answering a request nobody made.
        """
        filled = {(item.node_id, item.field) for item in self.loras}
        both = [
            f"{item.field} on node {item.node_id}"
            for item in self.skip_loras
            if (item.node_id, item.field) in filled
        ]
        if both:
            raise ValueError(
                f"LoRA slot {', '.join(both)} is both set and skipped; name it in "
                "loras or in skip_loras, not both."
            )
        twice = sorted(set(self.skip_stages) & set(self.keep_stages))
        if twice:
            raise ValueError(
                f"Stage {', '.join(twice)} is both skipped and kept; name it in "
                "skip_stages or in keep_stages, not both."
            )
        if self.selection is not None and len(self.picture_ids) != 1:
            raise ValueError("A selection runs on exactly one picture.")
        if self.faces and len(self.picture_ids) != 1:
            raise ValueError("Faces are redrawn on exactly one picture.")
        if self.faces and (self.selection is not None or self.extend is not None):
            raise ValueError(
                "Each face carries its own selection: send no selection or "
                "extension beside faces."
            )
        if self.extend is not None and len(self.picture_ids) != 1:
            raise ValueError("An extension runs on exactly one picture.")
        if self.extend is not None and self.selection is not None:
            raise ValueError(
                "A run either extends the picture or changes a selection of it, "
                "not both: clear one."
            )
        return self

    stack: bool = False
    # `StrictBool`, not `bool`: consent to running a graph nobody could inspect
    # is the CWE-829 control (review finding R3b), and a lax cast reads `"yes"`,
    # `"on"`, `"y"` and `1` as an acknowledgement the owner never gave - `"false"`
    # included, since every non-empty string is truthy. The route #1410 retired
    # required the literal JSON `true` (`payload.get(...) is True`); this is the
    # same rule, declared instead of hand-written.
    allow_unchecked: StrictBool = False
    # What the Tasks tab calls these runs while they are in flight. A caller
    # that changed nothing has no need to say: left out, a run that keeps the
    # seed of the picture its graph was read from is "Clone picture", and any
    # other is named after its workflow.
    label: str | None = Field(None, max_length=MAX_LABEL_LENGTH)


class LlmLoader(BaseModel):
    """A workflow's text-encoder loader node, whose encoder is a chat LLM."""

    class_type: str = Field(max_length=100)
    # As the node holds them: only its own text inputs reach the graph
    # (prompt_llm.generate_graph), so a number or a flag here is dropped there.
    inputs: dict[str, Any] = Field(default_factory=dict)


class EmbellishRequest(BaseModel):
    loader: LlmLoader
    prompt: str = Field(min_length=1, max_length=4000)
    # Names the rewrite, so POST .../embellish/{ask_id}/stop can stop it.
    ask_id: str | None = Field(None, pattern=r"^[A-Za-z0-9_-]{1,64}$")


class EmbellishStopped(BaseModel):
    stopped: bool


class Embellished(BaseModel):
    prompt: str


class FiguresStatus(BaseModel):
    """Whether the Studio's 3D-figure route can shoot (``studio_figures``)."""

    installed: bool
    installing: bool
    error: str | None = None
    size_mb: int
    running: bool


class FigureShootStarted(BaseModel):
    job_id: str


class FigureShootJob(BaseModel):
    """One 3D-figure shoot: what it is doing, and the take it made."""

    job_id: str
    scene_id: int
    state: Literal["running", "done", "failed"]
    step: str
    error: str | None = None
    picture_id: int | None = None
    notes: list[str] = Field(default_factory=list)
    started_at: str


class UpscaleRequest(BaseModel):
    """``POST /workflows/upscale`` and its pre-flight (#1868)."""

    picture_ids: list[Annotated[int, Field(le=MAX_PICTURE_ID)]] = Field(
        min_length=1, max_length=MAX_RUN_PICTURES
    )
    upscale: RunUpscale = Field(default_factory=RunUpscale)

    @field_validator("picture_ids")
    @classmethod
    def _once_each(cls, value: list[int]) -> list[int]:
        return list(dict.fromkeys(value))


class UpscalePicture(BaseModel):
    """One picture an upscale would read."""

    picture_id: int
    width: int | None = None
    height: int | None = None
    upscaled: bool = Field(
        False,
        description="Whether the run that made the picture upscaled it already.",
    )


class UpscalePreflight(BaseModel):
    """``POST /workflows/upscale/preflight``: what the upscale would start from."""

    pictures: list[UpscalePicture]


class SaveVerb(BaseModel):
    """Whether one of the two verbs is offered, and the sentence saying why not."""

    open: bool
    reason: str | None = Field(
        None,
        description=(
            "Why the verb is not offered, as every surface prints it. Null when it is."
        ),
    )


class RunsCleared(BaseModel):
    """``DELETE /workflows/runs`` and ``DELETE /workflows/runs/{run_id}``."""

    cleared: int = Field(
        description=(
            "How many finished runs were forgotten, counted as the Finished "
            "group lists them: one per workflow per `POST /workflows/run`, "
            "however many pictures it was asked for."
        )
    )
    workflow_id: str | None = Field(
        None,
        description=(
            "The workflow whose kept changes went with the run, null when none did."
        ),
    )


class RunStopped(BaseModel):
    """``POST /workflows/runs/{run_id}/stop``."""

    stopped: int = Field(
        description=(
            "1 when the run was still going and was stopped, 0 when it had "
            "already ended."
        )
    )


class WorkflowChangesState(BaseModel):
    """``GET /workflows/{workflow_id}/changes``, and what every write of them answers."""

    workflow_id: str
    version: int | None = Field(
        None,
        description=(
            "The workflow's current version. Null for an automatic workflow "
            "nobody has saved over."
        ),
    )
    waiting: WorkflowChanges | None = Field(
        None, description="The changes waiting, unsaved. Null when there are none."
    )
    count: int = Field(0, description="How many changes wait.")
    stale: bool = Field(
        False,
        description=(
            "What waits was made against a version of the workflow that is "
            "no longer its current one: Save is closed for it, and "
            "`GET …/graph?waiting=true` opens the workflow without it. False "
            "when nothing waits."
        ),
    )
    ran: WorkflowChanges | None = Field(
        None,
        description=(
            "What the last run of this workflow changed, kept so it can still "
            "be saved: until the next run of the workflow, or a save. Null "
            "when the last run changed nothing."
        ),
    )
    save: SaveVerb = Field(description="Save, for what is waiting.")
    save_as_new: SaveVerb = Field(description="Save as new, for what is waiting.")
    ran_save: SaveVerb | None = Field(
        None,
        description=(
            "Save, for `ran` by itself, which is what a save with `from_run` "
            "writes: what the Tasks tab offers after a run. Null when `ran` is."
        ),
    )


class SaveRequest(BaseModel):
    """``POST /workflows/{workflow_id}/save`` and ``…/save-as-new``."""

    changes: WorkflowChanges | None = Field(
        None,
        description=(
            "Changes to save on top of what is waiting, thing by thing: what "
            "the Run popup changed. With `from_run`, the whole set: `ran` "
            "after a run."
        ),
    )
    version: int | None = Field(
        None,
        description=(
            "The workflow's version `changes` was made against, as "
            "`GET …/changes` gave it (null included). Sent, it is checked: "
            "Save is refused when the workflow has another version by now."
        ),
    )
    from_run: bool = Field(
        False,
        description=(
            "`changes` are what a run was made with, and are saved by "
            "themselves: a run never uses what is waiting, so none of it is "
            "laid under them. Of what waits, the save clears what already "
            "waited when the run was made, and an edit made after the run "
            "stays waiting (`still_waiting`). The version says it was saved "
            "from a run."
        ),
    )
    name: str | None = Field(
        None,
        min_length=1,
        max_length=MAX_LABEL_LENGTH,
        description="Save as new: what the new workflow is called.",
    )
    dry_run: StrictBool = Field(
        False,
        description=(
            "Answer which verbs are open for the set the save would write "
            "(what is waiting with `changes` on top, or `changes` alone with "
            "`from_run`), and write nothing."
        ),
    )


class WorkflowSaved(BaseModel):
    """What Save and Save as new answer."""

    workflow_id: str = Field(
        description="The workflow written: this one, or the new one."
    )
    name: str | None = Field(None, description="The new workflow's name.")
    new_workflow: bool = False
    version: int | None = Field(
        None,
        description=(
            "The version the save made. Unchanged when only stages or "
            "parameters were saved: those are defaults, and the graph is as "
            "it was."
        ),
    )
    dry_run: bool = False
    save: SaveVerb | None = None
    save_as_new: SaveVerb | None = None
    still_waiting: int = Field(
        0,
        description=(
            "How many changes still wait on the workflow saved from: with "
            "`from_run` the changes made after that run, which it did not "
            "use, and with any save one made while it was being written. "
            "They are carried onto the version the save made."
        ),
    )
    not_kept: WorkflowChanges | None = Field(
        None,
        description=(
            "Changes made after the run that could not stay waiting, because "
            "the graph this save wrote has no place for them: the node or "
            "the stage is gone. "
            "They are gone and were not saved. Null when there are none."
        ),
    )
    left_out: list[dict] = Field(
        default_factory=list,
        description=(
            "LoRA loaders left out because they hold a LoRA attached to a "
            "person: `{node_id, class_type, field, file, character_ids}`."
        ),
    )


class WorkflowVersionRow(BaseModel):
    """One version of a workflow, as the version menu lists it."""

    version: int
    created_at: str
    source: str | None = Field(
        None,
        description=(
            "How the version arrived, which `reason` puts in words: `comfyui` "
            "for one saved from ComfyUI's canvas (and only that; `pull` is a "
            "file the removed pull read), `mcp`, `models`, `loras`, `run`, "
            "`revert:<n>`, or the workflow's origin for version 1."
        ),
    )
    reason: str | None = Field(
        None,
        description=(
            "A few words on what the save changed: `LoRAs edited`, `models "
            "changed`, `saved from a run`, `from ComfyUI`, `went back to "
            "version 2`, and `as PixlStash first read it` for version 1 of "
            "an automatic workflow. Null for a version that is how the "
            "workflow arrived."
        ),
    )
    current: bool = False


class WorkflowVersions(BaseModel):
    """``GET /workflows/{workflow_id}/versions``, newest first.

    Empty for an automatic workflow nobody has saved over: its graph is read
    off its pictures and there is nothing to go back to.
    """

    workflow_id: str
    version: int | None = None
    versions: list[WorkflowVersionRow] = Field(default_factory=list)


class WorkflowGraphSave(BaseModel):
    """``PUT /workflows/{workflow_id}/graph``: a whole graph saved over a workflow."""

    workflow: dict = Field(description="The complete ComfyUI API-format graph.")
    editor: dict | None = Field(
        None,
        description=(
            "The editor document `workflow` was converted from, as ComfyUI's "
            "`graphToPrompt` hands the two over. Kept as the workflow's "
            "layout and opened again by `GET …/graph`. It is never a "
            "version: the same graph with another layout stores nothing "
            "but the layout."
        ),
    )
    opening: str | None = Field(
        None,
        pattern=r"^[0-9a-f-]{8,64}$",
        description=(
            "Which opening in ComfyUI the save comes from: any id the caller "
            "made when it opened the workflow and sends with every save of "
            "that opening. The version a save supersedes is taken away when "
            "it was saved from the same opening and nothing was made on it "
            "(no picture ran it, no recipe was saved while it was current), "
            "so an afternoon of Ctrl+S is one version and the one before the "
            "opening is one step back. Without it every changed save is a "
            "version."
        ),
    )
    read_version: int | None = Field(
        None,
        description=(
            "The version the graph was read at (`GET …/graph`'s `version`). "
            "A workflow that has another by now is saved anyway, and the "
            "answer says a newer version was replaced."
        ),
    )
    waiting_applied: bool = Field(
        False,
        description=(
            "The graph was read with the waiting changes applied "
            "(`GET …/graph?waiting=true`), so the ones it was opened with "
            "are cleared. A change made since then stays waiting."
        ),
    )
    source: Literal["comfyui", "mcp"] = Field(
        "comfyui",
        description=(
            "Who saved it, for the version menu. A key bound to ComfyUI's "
            "address always saves as `comfyui`, whatever it sends."
        ),
    )
    name: str | None = Field(
        None,
        min_length=1,
        max_length=MAX_LABEL_LENGTH,
        description=(
            "What to call the new workflow when the graph replaces an "
            "installed base model and so cannot be a version of this one, or "
            "is saved `as_new`."
        ),
    )
    as_new: bool = Field(
        False,
        description=(
            "Store the graph as a new workflow and leave this one as it is. "
            "A graph opened from the Run popup (`POST /workflows/run/opening`) "
            "is saved this way: it is this workflow with one run's changes in "
            "it, which the owner did not ask to keep."
        ),
    )


class WorkflowGraphSaved(BaseModel):
    """What a whole graph saved over a workflow answers."""

    workflow_id: str = Field(description="The workflow the graph was stored on.")
    name: str | None = None
    version: int | None = None
    new_workflow: bool = Field(
        False,
        description=(
            "The graph replaces a base model this machine has, or was sent "
            "`as_new`, so it was stored as a new workflow and the one named "
            "is as it was."
        ),
    )
    reason: str | None = Field(None, description="Why it is a new workflow.")
    unchanged: bool = Field(
        False,
        description="The graph is the workflow's current one; nothing was stored.",
    )
    replaced_newer: bool = Field(
        False,
        description=(
            "The workflow had a newer version than the one the graph was "
            "read at. That version is one step back."
        ),
    )
    left_out: list[dict] = Field(
        default_factory=list,
        description=(
            "LoRAs left out because they are attached to a person: "
            "`{node_id, class_type, field, file, sha256, character_ids, "
            "lora, people}`, the last two being names to show."
        ),
    )
    parameters: list[dict] = Field(
        default_factory=list,
        description=(
            "The workflow's parameters the graph changed, each "
            "`{label, slot_label, input_name, was, now}`. The graph's value "
            "is the workflow's from here on, also where the owner had typed "
            "another."
        ),
    )
    not_saved: list[str] = Field(
        default_factory=list,
        description=(
            "`prompt` and `seed` where the graph held another than the "
            "workflow's: they belong to a run, and the workflow keeps its own."
        ),
    )


class CloudCopyBack(BaseModel):
    """``POST /workflows/{workflow_id}/cloud-copy/bring-back``."""

    state: Literal["none", "gone", "unchanged", "saved"] = Field(
        description=(
            "`none`: no copy was opened. `gone`: it was, and is no longer on the "
            "account under its name. `unchanged`: nothing was saved in "
            "it that is stored here. `saved`: what was is stored here now."
        )
    )
    workflow_id: str = Field(description="The workflow it was stored on.")
    new_workflow: bool = Field(
        False,
        description=(
            "It replaces a base model, or is `kept_apart`, so it is a workflow of "
            "its own."
        ),
    )
    kept_apart: bool = Field(
        False,
        description=(
            "Text that was not sent to Comfy Cloud has no field it surely belongs "
            "to in what came back. The workflow the copy was made of is as it was, "
            "with that text."
        ),
    )
    replaced_newer: bool = Field(
        False, description="A version made here meanwhile is one step back."
    )
    left_out: int = Field(
        0, description="How many LoRAs attached to a person were left out."
    )
    not_saved: list[str] = Field(
        default_factory=list,
        description="`prompt` and `seed` where the copy holds another: a run's.",
    )


class CloudCopyOpened(BaseModel):
    """``POST /workflows/{workflow_id}/cloud-copy``: the copy to open."""

    folder: str = Field(
        description=(
            "The folder of the account's saved workflows the copy is alone in. "
            "Comfy Cloud opens it at `?workflows=<folder>`."
        )
    )
    unread: str | None = Field(
        None,
        description=(
            "Why the changes already saved in the copy cannot come back yet. "
            "The copy is then opened as it is."
        ),
    )
    new_copy: bool = Field(
        False,
        description=(
            "The workflow changed here since the copy opened before, or that copy "
            "is not on this account, so this is another, and what is saved in "
            "that one no longer comes back."
        ),
    )
    back: CloudCopyBack | None = Field(
        None, description="What was brought back from the copy opened before."
    )


class FitLora(BaseModel):
    """One LoRA of a person that is for the workflow's base model."""

    sha256: str
    filename: str | None = None
    name: str | None = None
    trigger_words: list[str] = Field(default_factory=list)


class FitPerson(BaseModel):
    id: int
    name: str | None = None
    loras: list[FitLora]


class WorkflowPeople(BaseModel):
    """``GET /workflows/{workflow_id}/people``: who a run of it can be of.

    A person is offered when a LoRA attached to them is for the base model of
    the workflow's checkpoint. ``unknown`` counts the people nothing vouches
    for (their LoRA's base model, or the workflow's, was never identified) and
    ``clash`` the people whose every LoRA is for another base model.
    """

    workflow_id: str
    family: str | None = Field(
        None, description="The base-model family of the workflow's checkpoint."
    )
    family_label: str | None = Field(
        None,
        description=(
            "What a person calls `family` (`Krea 2` for `krea2`): what the "
            "adapter loaders in ComfyUI fill their `base_model` in with. Null "
            "where `family` is."
        ),
    )
    people: list[FitPerson] = Field(default_factory=list)
    clash: int = 0
    unknown: int = 0
    note: str | None = Field(
        None,
        description=(
            "Why nobody is offered, in the Run popup's words. Null when somebody is."
        ),
    )


class RunPictureInput(ParameterAddress):
    """One picture input of the graph a group runs, and what fills it.

    ``fill`` is the server's answer and the client's to show, never to
    re-derive: ``request`` (this body's entry), ``fixed`` (the workflow's pin),
    ``original`` (a replay: the picture this input loaded when the selected
    one was made), ``selection`` (the group's pictures, one per submission),
    ``graph`` (open, and the file the graph already names is on this ComfyUI)
    or ``null`` (open and unfilled, which ``picture_input_unfilled`` names).

    ``picture_id`` is the one picture a ``request``, ``fixed`` or ``original``
    fill feeds; a pin whose content no kept picture holds any more has it
    ``null`` and ``picture_missing`` true, which is an empty slot to choose
    again.
    """

    title: str
    mode: Literal["selection", "picker", "fixed"]
    pixel_sha: str | None = None
    picture_id: int | None = None
    picture_missing: bool = False
    fill: Literal["request", "fixed", "original", "selection", "graph"] | None = None
    # How many extra pictures (`RunInput.more_picture_ids`) this input can take
    # before its slots run out; 0 when it cannot fan out or ComfyUI's
    # object_info is unavailable.
    more_pictures: int = 0
    # How a prompt names the n-th picture for what this input feeds: a template
    # with `{n}`, `<Picture {n}>` for a MiniMax image conditioner, else
    # `picture {n}`.
    picture_tag: str = "picture {n}"
    # Whether the workflow's model was trained on box lines (Krea 2 BBOX), so
    # a prompt places things by writing their boxes.
    box_lines: bool = False


class RunPromptAssist(BaseModel):
    """What the prompt assist offers and does for one group (backend §25)."""

    # The graph's one base-model family; null for none, an unknown model or
    # two families, which get the generic presets.
    family: str | None = None
    # The presets file used: the family's own, else `_default`.
    presets: str
    context: Literal["photo", "sheet"]
    preset_version: int
    # Whether a surface starts with it on: the presets file says so (only a
    # family whose model needs it), the prompt is settable, and a `photo`
    # graph takes no picture.
    default_on: bool
    # Its parts were written into this request's graph.
    applied: bool = False
    # `[{id, label, default, options: [{id, label, text, finish}]}]`, in the
    # order their text follows the prompt; `default` is an option id or
    # "none"; an option's `text` or `finish` is null where it has none.
    categories: list[dict] = Field(default_factory=list)
    # What this request adds, in order: `[{category, kind, id, text}]`, kind
    # "choice" per category, then "finish" for a chosen option's closing
    # sentence; `id` null for typed text. Empty where nothing is applied.
    parts: list[dict] = Field(default_factory=list)
    # The stamp on the source graph's prompt (a replay): `{context,
    # preset_version, parts}`. Null where it carries none or it does not
    # match the prompt's end.
    recorded: dict | None = None


class RunPrompt(BaseModel):
    """Where one group's graph takes a run's prompts, and what it holds (#1832)."""

    # False where a prompt sent with the run has nowhere to go: no prompt node
    # was found, or it keeps its text in a field PixlStash does not write.
    positive_settable: bool = False
    negative_settable: bool = False
    # True where the graph takes a typed expression (`RunRequest.expression`).
    expression_settable: bool = False
    # The graph's own positive prompt, before this request's was written. Null
    # where it is not a literal or the graph's prompt nodes disagree.
    positive_text: str | None = None
    # True where a prompt enhancer (a `TextGenerate` language model) rewrites
    # a prompt before its encoder reads it, whether or not this request's
    # `enhance_prompt: false` cut it out: the Run popup's switch for it.
    enhancer: bool = False
    # True where a conditioning encoder reads a blank picture, whether or not
    # this request's `blank_picture: false` took it off: the Run popup's switch.
    blank_picture: bool = False
    # True where the sampler choice applies: the graph samples with LCM and
    # takes a picture input. Null `sampler` is LCM; the Run popup's control.
    sampler_choice: bool = False
    # What the run's copy samples with, where the choice applies; else null.
    sampler: Literal["lcm", "euler"] | None = None
    # True where a boolean switches a speed LoRA in (the Lightning toggle);
    # `lightning_on` is whether this request's run has it on.
    lightning: bool = False
    lightning_on: bool = False
    # Whether the enhancer rewrites this request's prompt: `enhancer` unless
    # `enhance_prompt: false`, or `null` with the prompt assist applied, cut it.
    enhancer_on: bool = False
    # The prompt assist for this graph (`RunPromptAssist`): the family's own
    # presets, else the generic ones. Null only for a context no file has.
    assist: RunPromptAssist | None = None


class RunGroup(BaseModel):
    """One graph a request resolved to, and whether it would run.

    ``reasons`` empty is the only thing that means "this would run". Each
    reason is a code and its payload, so a panel can act on it rather than
    print it. ``substitutions``, ``bypassed_loras`` and ``unplaced_loras`` are
    not reasons: they say what this run will do differently from what the graph
    or the recipe says, which is a fact to report rather than a refusal to act
    on.
    """

    # The workflow this group runs: the one named, or for a picture-sourced
    # run the workflow of the picture's variant. Null for a picture in none.
    workflow_id: str | None = None
    # The version of a manual workflow's document this group runs, after Run
    # and Open's check against ComfyUI; what its pictures record
    # (`picture.run_workflow_version`). For an automatic workflow the owner
    # saved over, the version of its graph (recorded on no picture); null
    # for one never saved over.
    workflow_version: int | None = None
    source: str | None = None
    source_picture_id: int | None = None
    picture_ids: list[int] = Field(default_factory=list)
    runs: int = 0
    reasons: list[dict] = Field(default_factory=list)
    # A model loaded from a different file than the graph names, because the copy
    # it names is gone and another copy of the same bytes is not (#1439). Never
    # silent: a run that quietly loaded a different file makes its own lineage a
    # lie, so it is reported here on the pre-flight and on the run alike, and
    # logged. The stored recipe keeps the name it recorded.
    substitutions: list[dict] = Field(default_factory=list)
    # A LoRA loader taken out of the graph because this ComfyUI does not have
    # its file (#1463). A LoRA is optional - the graph runs without it - so it
    # is bypassed rather than refused the way a missing checkpoint is. Reported
    # for the same reason a substitution is: a picture made without the
    # character LoRA the owner expected, with nothing said, is worse than a
    # refusal, and the pre-flight is where they are told BEFORE the run.
    # A slot the owner asked this run to skip (`skip_loras`, #1478) is reported
    # here too, marked `"requested": true`; the automatic ones are `false`.
    bypassed_loras: list[dict] = Field(default_factory=list)
    # A saved recipe's LoRA this run does not apply (#1478): the workflow has no
    # slot left for it, or the shelf cannot identify its file. Matched to slots
    # by digest, then basename, then any free slot, and only a LoRA with nowhere
    # to go lands here - reported rather than dropped, because the credit
    # matcher that said "matches your saved recipe" counted it. Not a reason:
    # the run goes ahead. Unlike `bypassed_loras` it is NOT cleared on a group
    # that is refused, because it is a fact about the recipe and the graph and
    # holds whatever ComfyUI says: `[{filename, sha256, node_id, reason}]`.
    unplaced_loras: list[dict] = Field(default_factory=list)
    # The canvas size this workflow draws at on its own: the first canvas node's
    # megapixels (`workflow_composition.canvas_megapixels`), so a panel can say
    # "Workflow's own (16 MP)". Null when the graph has no canvas node.
    canvas: dict | None = None
    # Every picture input of the graph, enumerated from the graph this run
    # resolved with the workflow's stored setup laid over it (#1457). It is
    # the WHOLE set, which is what makes the whole-set
    # `PUT /workflows/{workflow_id}/inputs` safe to call after reading it: a
    # client never writes back a set it has not seen.
    picture_inputs: list[RunPictureInput] = Field(default_factory=list)
    # A custom node this ComfyUI lacks, replaced by what PixlStash already does
    # (#1463): a seed node, whose link becomes a literal the run's
    # own seed pass then writes, or a text node, whose string is inlined.
    # Reported on the same terms as a bypass: the
    # graph that runs is not the one the card names, and the owner is told so
    # before the run rather than after.
    replaced_nodes: list[dict] = Field(default_factory=list)
    # A core LoRA loader whose file this ComfyUI does not have, loading the
    # shelf LoRA through the ComfyUI-PixlStash loader instead, by its hash:
    # `[{node_id, class_type, file, sha256, requested}]`. A repair like
    # `replaced_nodes`: the graph that runs is not the one the card names.
    # `requested: false` is a swap of the workflow's own LoRA, which "Save
    # fixed workflow" (`POST /workflows/{workflow_id}/fixed-copy`) keeps;
    # `true` is one for a LoRA this request named, which it does not.
    swapped_loaders: list[dict] = Field(default_factory=list)
    # What this run does that the owner may not expect, and runs anyway
    # (#1620 Q3): `family_mismatch` for a model loaded in place of one made for
    # another family or modality, `model_not_applied` for one this ComfyUI
    # cannot load where it was asked for, `prompt_not_applied` (with its
    # `side`) for a prompt this request sent that the graph has no place for
    # (#1832), `prompt_assist_not_applied` (with its `why`) and
    # `prompt_assist_render_words` (with `category` and `words`) for the
    # prompt assist (backend §25). Not reasons: nothing here refuses.
    flags: list[dict] = Field(default_factory=list)
    # Null for a group refused before its graph was resolved.
    prompt: RunPrompt | None = None


class RunPreflight(BaseModel):
    """``POST /workflows/run/preflight``: what a run would do, doing none of it."""

    ok: bool = False
    runs: int = 0
    groups: list[RunGroup] = Field(default_factory=list)


def _mark_live_downloads(
    groups: list[RunGroup], comfyui_url: str, object_info: dict | None
) -> None:
    """Mark ``downloadable`` what only the owner's ComfyUI's templates link.

    The run service marks a missing model or a left-out LoRA downloadable
    from the committed template list alone; one ComfyUI shipped since is
    found in the templates it serves (``live_sources``), read once and only
    when something is still unmarked and ComfyUI answered. A model a loader
    names by digest is left alone: a live template records no digest to
    match.
    """
    if object_info is None:
        return
    entries = [
        model
        for group in groups
        for reason in group.reasons
        if reason.get("code") == run_service.MISSING_MODELS
        for model in reason.get("models") or []
    ] + [lora for group in groups for lora in group.bypassed_loras]
    unmarked = [
        entry
        for entry in entries
        if isinstance(entry, dict)
        and entry.get("file")
        and not entry.get("downloadable")
        and "sha256" not in entry
        and not entry.get("requested")
    ]
    sources = live_sources(comfyui_url, object_info) if unmarked else {}
    for entry in unmarked:
        name = os.path.basename(str(entry["file"]).replace("\\", "/")).casefold()
        if name in sources:
            entry["downloadable"] = True


def _say_what_the_plan_takes(model: dict) -> None:
    """``upload_needs_plan`` where only the Comfy Cloud plan is in the way, and
    ``upload_unsure`` where Cloud did not say which plan it is."""
    if model.get("upload_refused") == comfy_cloud.NO_OWN_MODELS:
        model["upload_needs_plan"] = True
    elif model.get("upload_sha256") and comfy_cloud.own_models_allowed() is None:
        model["upload_unsure"] = True


def _mark_not_on_cloud(groups: list[RunGroup], hub) -> None:
    """Mark ``on_cloud: false`` each model Comfy Cloud does not have.

    Present only on Comfy Cloud: there the notice names it, and no folder of
    the owner's to put the file in. A LoRA the shelf has one file of also gets
    ``upload_sha256``, what ``POST /comfyui/connections/cloud/loras`` takes to
    send it there. One the owner picked was looked up by its digest already
    (``_lora_missing``), and says ``upload_refused`` when it cannot be sent.
    """
    missing = [
        model
        for group in groups
        for reason in group.reasons
        if reason.get("code") == run_service.MISSING_MODELS
        for model in reason.get("models") or []
    ]
    left_out = [
        lora
        for group in groups
        for lora in group.bypassed_loras
        if not lora.get("requested")
    ]
    for model in [*missing, *left_out]:
        if not isinstance(model, dict) or not model.get("file"):
            continue
        model["on_cloud"] = False
        if model.get("upload_sha256") or model.get("upload_refused"):
            _say_what_the_plan_takes(model)
            continue
        if model.get("folder") != comfy_cloud_uploads.LORA_FOLDER:
            continue
        name = normalized_filename(str(model["file"]))
        rows = hub.fetchall(
            "SELECT m.sha256, MAX(f.state = 'present') AS present "
            "FROM model m JOIN model_file f "
            "ON f.model_id = m.id AND f.state != 'removed' "
            "WHERE lower(m.filename) = ? AND m.file_kind = ? "
            "AND m.sha256 IS NOT NULL GROUP BY m.sha256",
            (name, FILE_ADAPTER),
        )
        # An older one the last scan did not find leaves no doubt which is meant.
        # With none found, any may be back: `why_not` looks in every place.
        rows = [row for row in rows if row["present"]] or rows
        # Two files of one name: which was meant is not known, so neither.
        if len(rows) == 1 and name.endswith(comfy_cloud_uploads.SUFFIX):
            refusal = comfy_cloud_uploads.why_not(hub, rows[0]["sha256"])
            if refusal is None:
                model["upload_sha256"] = rows[0]["sha256"]
            else:
                model["upload_refused"] = refusal
            _say_what_the_plan_takes(model)


# ComfyUI's model folder, as `missing_models` names it -> the shelf's kind of
# file a copy for it is filed as. A file the shelf has not classified yet
# counts too: it is still on the shelf.
_SHELF_KIND_OF_FOLDER = {
    "checkpoints": FILE_CHECKPOINT,
    "diffusion_models": FILE_CHECKPOINT,
    "vae": FILE_VAE,
    "text_encoders": FILE_TEXT_ENCODER,
    "loras": FILE_ADAPTER,
    "controlnet": FILE_CONTROLNET,
    "upscale_models": FILE_UPSCALER,
}


def _mark_shelf_copies(groups: list[RunGroup], hub) -> None:
    """Mark ``on_shelf`` each missing model PixlStash's shelf has a copy of.

    Present only when true, like ``downloadable``: the shelf has it, but this
    run cannot load it from there (ComfyUI in Docker on this computer, two shelf
    files of that name). Without it the file is in neither PixlStash nor
    ComfyUI, and the Run popup says so. A model a loader names by digest is
    looked up by its digest; any other by name among shelf files of its
    folder's kind, so a LoRA of the same name is no checkpoint. A folder of
    no known kind is never marked.
    """
    holds_digest = _shelf_holds_digest(hub)
    for group in groups:
        for reason in group.reasons:
            if reason.get("code") != run_service.MISSING_MODELS:
                continue
            for model in reason.get("models") or []:
                if not isinstance(model, dict) or not model.get("file"):
                    continue
                digest = model.get("sha256")
                kind = _SHELF_KIND_OF_FOLDER.get(model.get("folder"))
                held = (
                    holds_digest(str(digest).lower())
                    if digest
                    else kind is not None
                    and hub.fetchone(
                        "SELECT 1 FROM model m JOIN model_file f "
                        "ON f.model_id = m.id AND f.state = 'present' "
                        "WHERE lower(m.filename) = ? AND m.file_kind IN (?, ?) "
                        "LIMIT 1",
                        (normalized_filename(str(model["file"])), kind, FILE_UNKNOWN),
                    )
                    is not None
                )
                if held:
                    model["on_shelf"] = True


class RunResult(BaseModel):
    """What was submitted. ``prompts`` is one entry per submission."""

    status: str = "success"
    runs: int = 0
    groups: list[RunGroup] = Field(default_factory=list)
    prompts: list[dict] = Field(
        default_factory=list,
        description=(
            "One entry per submission: workflow_id, run_id, prompt_id and "
            "status. status is queued (sent to ComfyUI), waiting (held by "
            "PixlStash until the GPU has room; prompt_id is then null, and "
            "the run is followed by its run_id) or failed (ComfyUI took it "
            "but named no prompt)."
        ),
    )
    error: str | None = Field(
        default=None,
        description=(
            "With status partial: why the submission after the last of "
            "prompts was not queued."
        ),
    )


class RunOutcome(BaseModel):
    """``GET /workflows/runs/{run_id}``: how one submitted run stands."""

    run_id: str | None = Field(
        default=None,
        description="PixlStash's id for the run, which it has from the start.",
    )
    prompt_id: str | None = Field(
        default=None,
        description=(
            "ComfyUI's id for the run; null while PixlStash holds it for the GPU."
        ),
    )
    status: str = Field(
        description=(
            "waiting (held by PixlStash until the GPU has room, not yet sent "
            "to ComfyUI), running, completed or failed."
        )
    )
    code: str | None = Field(
        default=None,
        description="vram_oom for a run that ran out of GPU memory, else null.",
    )
    message: str | None = Field(
        default=None,
        description=(
            "For a failed run, the node that failed and why, as the app shows it."
        ),
    )
    stopped: bool = Field(
        default=False,
        description=(
            "A failed run that was interrupted or taken off ComfyUI's queue, "
            "rather than one a node failed in."
        ),
    )
    picture_ids: list[int] = Field(
        default_factory=list,
        description="The pictures a completed run added to the library.",
    )


class WorkflowExport(BaseModel):
    """``GET /workflows/{workflow_id}/export``: a ComfyUI file, minus every run of it.

    ``removed`` names the CATEGORIES that were taken out and never the values:
    the point of the route is that those values do not travel, and an answer
    listing the prompt it withheld would be the leak the scrub exists to stop.
    """

    filename: str = Field(description="What to call the file when it is saved.")
    workflow: dict = Field(description="The ComfyUI API-format graph.")
    removed: list[str] = Field(
        default_factory=list,
        description="What the export left out, as categories, never values.",
    )
    source: str = Field(
        description="Where the graph was resolved from: edit, file, picture or instance."
    )


# How deep an editor document kept as a layout may nest. ComfyUI's own are a
# handful of levels; the layout is handed back in a response, which a document
# nested in the hundreds cannot be serialised into.
MAX_LAYOUT_DEPTH = 64

# A run the Run popup holds for ComfyUI to open: how long, and how many at
# once. ComfyUI asks for it as its page loads, seconds after it was held.
RUN_OPENING_SECONDS = 600
RUN_OPENINGS_HELD = 8

# How many workflow versions PixlStash remembers what ComfyUI opened them with.
OPENINGS_REMEMBERED = 256


class PeopleLoaderPlace(BaseModel):
    """Where ComfyUI-PixlStash puts its multi-adapter loader on an opened canvas.

    The place a run from PixlStash splices a person's LoRA
    (``plan_lora_insertion``): straight after the model source, every reader
    of that MODEL (and CLIP) output reading the loader's instead. So what is
    tried on somebody in ComfyUI is what a run of them would do. A graph that
    loads the same model several times has one place per copy (``places``).
    """

    model: dict | None = Field(
        None,
        description=(
            "`{node_id, output}`: the MODEL output it reads. With `clip` and "
            "`rewires`, the one place of `places`, as a node from before "
            "`places` reads it; null where there are several."
        ),
    )
    clip: dict | None = Field(
        None, description="`{node_id, output}` of the CLIP it reads, if any."
    )
    rewires: list[dict] = Field(
        default_factory=list,
        description="`{node_id, field, type}`: each input that reads it instead.",
    )
    places: list[dict] = Field(
        default_factory=list,
        description=(
            "`{model, clip, rewires}` of each loader to place: one, or one "
            "after every copy where the graph loads the same model several "
            "times. Empty where none can be placed."
        ),
    )
    reason: str | None = Field(
        None,
        description=(
            "Why no loader can be placed (two different model sources, a text "
            "encoder that reads the model), in the Run popup's words. `model` "
            "is then null. Beside several `places` it is what a node from "
            "before `places` says, which would otherwise place the first alone."
        ),
    )


class WorkflowRunnableGraph(BaseModel):
    """``GET /workflows/{workflow_id}/graph``: the graph as it runs, for this owner's ComfyUI.

    The unscrubbed sibling of :class:`WorkflowExport`, built by Run's own plan
    so it is the graph Run would submit. This hands it to the ComfyUI-PixlStash
    node, which
    opens it in the ComfyUI editor when the Workflow tab's *Open in ComfyUI*
    sends ComfyUI there with ``?pixlstash_workflow=<workflow_id>``.
    """

    name: str = Field(description="What to call the workflow in ComfyUI.")
    workflow: dict | None = Field(
        description=(
            "The ComfyUI API-format graph. Null only for a `draft`, which has "
            "none: open `editor`."
        )
    )
    draft: bool = Field(
        False,
        description=(
            "A workflow made from a ComfyUI template that has no API graph yet "
            "(#2000), answered only to a caller that asked with `drafts`. "
            "`editor` is the template as stored, to open as it is; a save of "
            "it from ComfyUI (`PUT …/graph`) gives the workflow its graph."
        ),
    )
    source: str | None = Field(
        description="Where the graph was resolved from: edit, file, picture or instance."
    )
    seedless: bool = Field(
        False,
        description=(
            "Always false: a stored recipe's nulled seeds are filled before "
            "the graph is sent. Kept for ComfyUI-PixlStash nodes that read it."
        ),
    )
    forgotten: int = Field(
        0,
        description="How many model names the library could no longer name.",
    )
    shelf_only: list[str] = Field(
        default_factory=list,
        description=(
            "The model files the graph names that this ComfyUI does not list "
            "and an open with `pixlstash_nodes` would load off the shelf. "
            "Empty with `pixlstash_nodes`, and where ComfyUI could not be asked."
        ),
    )
    version: int | None = Field(
        None,
        description=(
            "The workflow's version the graph was read at, to send back as "
            "`read_version` when the graph is saved over it. Null for an "
            "automatic workflow nobody has saved over."
        ),
    )
    waiting_applied: bool = Field(
        False,
        description="The graph has the workflow's waiting changes applied.",
    )
    editor: dict | None = Field(
        None,
        description=(
            "The editor document the workflow was last saved from ComfyUI "
            "with: its layout (positions, groups, notes). Sent only while "
            "`workflow` is still wired as it was then, so it differs from "
            "`workflow` in widget values at most; `workflow` holds the values "
            "to open with. With none kept, a manual workflow whose stored "
            "document is still the editor file it was imported as sends that "
            "file. Null otherwise, or once `workflow` is rewired: that one "
            "opens from `workflow`, auto-arranged."
        ),
    )
    people_loader: PeopleLoaderPlace | None = Field(
        None,
        description=(
            "Where the loader for picking people goes on the canvas. Null "
            "when no person has a LoRA the Run popup would count for this "
            "workflow, or for an open without `pixlstash_nodes` (the "
            "workflow's own nodes), so no loader is put on."
        ),
    )


class RunOpening(BaseModel):
    """``POST /workflows/run/opening``: a run held for ComfyUI to open."""

    opening: str = Field(
        description=(
            "What `GET /workflows/{workflow_id}/graph?run=` answers the graph "
            "for: 32 hex characters, good for a few minutes."
        )
    )
    workflow_id: str = Field(description="The workflow the run is of.")


class WorkflowFile(BaseModel):
    """One workflow file this machine now holds, and the workflow it is in."""

    name: str = Field(description="What the file is called in the user folder.")
    workflow_id: str | None = Field(
        None,
        description=(
            "The workflow it was filed in, or null when it could not be filed "
            "or its graph is in no workflow yet."
        ),
    )


class FixedWorkflowCopy(WorkflowFile):
    """The file written by ``POST /workflows/{workflow_id}/fixed-copy``."""

    changes: list[str] = Field(
        default_factory=list,
        description="What the copy does differently from the original, one line each.",
    )


class LoraChainSource(BaseModel):
    """The top rail: the output the first LoRA loader reads."""

    node_id: str
    class_type: str | None = None
    outputs: list[str] = Field(
        default_factory=list,
        description="What this node hands the chain: MODEL, and CLIP when it is "
        "the CLIP source too.",
    )


class LoraChainClipSource(BaseModel):
    """Where the chain's CLIP comes from, when that is not the model source."""

    node_id: str
    class_type: str | None = None


class LoraChainConsumer(BaseModel):
    """One input reading the end of the chain."""

    node_id: str
    class_type: str | None = None
    field: str
    type: str


class LoraChainSink(BaseModel):
    """The bottom rail: what reads the chain's result."""

    summary: str | None = Field(
        None, description="`KSampler #7 reads model · 2 text encoders read clip`."
    )
    consumers: list[LoraChainConsumer] = Field(default_factory=list)


class LoraChainLoader(BaseModel):
    """One LoRA slot of the chain, in the order a run applies it."""

    node_id: str
    class_type: str | None = None
    field: str = Field(
        description="The slot's widget; a stacker read untyped lists one row per "
        "slot on the same node."
    )
    filename: str = Field(description="The raw widget value, or a digest.")
    name: str = Field(description="The basename without its extension.")
    strength: float | None = None
    strength_clip: float | None = None
    sha256: str | None = Field(
        None, description="The shelf LoRA this slot loads, when exactly one matches."
    )
    on_shelf: bool = False


class LoraChainPass(BaseModel):
    """The node a lane's model ends in: its sampler, as the owner names it."""

    node_id: str
    class_type: str | None = None
    title: str | None = Field(
        None, description="The node's ComfyUI title, when it is not just its class."
    )


class LoraChainLane(BaseModel):
    """One pass past the fork: the loaders only it reads, and what reads them."""

    source: LoraChainSource | None = Field(
        None,
        description="The lane's own model, when the workflow loads one per pass; "
        "null for a lane off the shared trunk.",
    )
    sampler: LoraChainPass
    sink: LoraChainSink = Field(default_factory=LoraChainSink)
    loaders: list[LoraChainLoader] = Field(default_factory=list)
    added_loader_class: str | None = Field(
        None, description="The loader class Add would insert in this lane."
    )


class LoraChain(BaseModel):
    """``GET /workflows/{workflow_id}/lora-chain``: the LoRA chain as the editor shows it.

    A straight chain is ``loaders`` between ``source`` and ``sink``. Where the
    model forks, ``loaders`` is the trunk every pass reads and ``lanes`` holds
    one entry per pass; a workflow loading a model per pass has no ``source``
    and every lane names its own.
    """

    workflow_id: str
    editable: bool = False
    refusal: str | None = Field(
        None, description="Why the chain can only be looked at, when it can."
    )
    source: LoraChainSource | None = None
    clip_source: LoraChainClipSource | None = None
    sink: LoraChainSink = Field(default_factory=LoraChainSink)
    loaders: list[LoraChainLoader] = Field(default_factory=list)
    added_loader_class: str | None = Field(
        None, description="The loader class Add a LoRA would insert."
    )
    lanes: list[LoraChainLane] = Field(
        default_factory=list,
        description="One per pass where the model forks, in run order; empty "
        "for a straight chain.",
    )
    branch_note: str | None = Field(
        None,
        description=(
            "Why the chain stops before some of the workflow's loaders: a node "
            "that is not a loader, or a further branch, so those loaders are "
            "left as they are."
        ),
    )


class LoraChainEntry(BaseModel):
    """One loader of the chain as the owner left it.

    An existing loader by ``node_id``, or a new one by the shelf ``sha256`` of
    the LoRA it loads. An existing loader cannot be re-pointed at another LoRA:
    a ``sha256`` beside a ``node_id`` must be the one it already loads.
    """

    node_id: str | None = Field(None, min_length=1, max_length=MAX_LABEL_LENGTH)
    sha256: str | None = Field(None, min_length=1, max_length=64)
    strength: float | None = Field(None, ge=-10.0, le=10.0)

    @model_validator(mode="after")
    def _names_a_loader(self) -> "LoraChainEntry":
        if self.node_id is None and self.sha256 is None:
            raise ValueError("an entry names an existing node_id or a shelf sha256")
        return self


class LoraChainEdit(BaseModel):
    """``PUT /workflows/{workflow_id}/lora-chain``: the whole chain, in apply order.

    ``entries`` is the trunk (the whole chain when it is straight); ``lanes``
    one list per lane of the chain as read, in its order. A loader may land in
    any of them, which is how it crosses the fork. ``lanes`` left out keeps
    every pass as it is.
    """

    entries: list[LoraChainEntry] = Field(
        default_factory=list, max_length=MAX_RUN_LORAS
    )
    lanes: list[list[LoraChainEntry]] | None = Field(None, max_length=MAX_RUN_LORAS)

    @model_validator(mode="after")
    def _within_the_cap(self) -> "LoraChainEdit":
        # The cap is on the whole tree, not per list: every entry may cost a
        # shelf lookup before the plan is checked.
        total = len(self.entries) + sum(len(lane) for lane in self.lanes or [])
        if total > MAX_RUN_LORAS:
            raise ValueError(f"at most {MAX_RUN_LORAS} loaders in one chain")
        return self

    name: str | None = Field(None, max_length=MAX_NAME_LENGTH)
    dry_run: StrictBool = False
    # Save over this workflow instead of as a copy: `name` is then not read.
    overwrite: StrictBool = False


class LoraChainChange(BaseModel):
    """One line of what a chain edit changes, in the owner's words."""

    kind: Literal["deleted", "added", "moved", "strength", "rewired"]
    node_id: str
    text: str


class LoraChainSaved(BaseModel):
    """What a chain edit changed, and the workflow the edited graph is in."""

    dry_run: bool = False
    name: str | None = Field(
        None,
        description=(
            "What the new workflow is called; null on a dry run and on an "
            "overwrite, which names nothing."
        ),
    )
    workflow_id: str | None = Field(
        None,
        description=(
            "The workflow the edited graph is in: the new one, or this one "
            "on an overwrite; null on a dry run."
        ),
    )
    overwritten: bool = Field(
        False, description="Whether the edit was saved over this workflow."
    )
    changes: list[LoraChainChange] = Field(default_factory=list)


class SwapModel(BaseModel):
    """One shelf row the clone dialog can offer or has resolved a file to."""

    id: int
    filename: str
    display_name: str | None = None
    base_model: str | None = Field(
        None,
        description=(
            "The known base model the clone reasons about: the shelf's identified "
            "label unless it is a fuzzy guess, else the stored one."
        ),
    )
    file_kind: str
    family: str | None = Field(
        None,
        description="The file's own layout or architecture (clip_l, t5_xxl, flux1).",
    )


class SwapSlot(BaseModel):
    """One model file the workflow's graph names, and the shelf row it is, if any."""

    filename: str = Field(description="The name exactly as the graph holds it.")
    kind: str = Field(
        description="checkpoint, unet, vae, clip, lora, controlnet, or the widget."
    )
    model: SwapModel | None = Field(
        None, description="The one shelf row of that name, or null."
    )


class SwapProposal(BaseModel):
    """A support file recipes on this machine have run beside the new checkpoint."""

    id: int
    filename: str
    display_name: str | None = None
    family: str | None = None
    via: str = Field(
        description=(
            "Which step answered: grouped (a hand-made workflow set pairs it "
            "with this checkpoint; listed first), checkpoint (ran with this "
            "checkpoint), base_model (with another of the same base model), "
            "family (with another of the same architecture) or declared "
            "(nothing has run with it: its file layout is one the "
            "architecture declares, which is not evidence it suits)."
        )
    )
    recipes: int = Field(
        description="How many recipes name the two together; 0 for grouped."
    )
    history_runs: int = Field(
        default=0,
        description=(
            "How many runs read off ComfyUI's own history loaded the two "
            "together; 0 for grouped."
        ),
    )
    set_name: str | None = Field(
        None,
        description=(
            "grouped only: the name of the newest workflow set grouping it, "
            "null when that set has no name."
        ),
    )
    prepick: bool = Field(
        True,
        description=(
            "Whether the dialog may select it for the owner. False for a "
            "grouped file when the matching sets group several of that kind."
        ),
    )


class SwapFlag(BaseModel):
    """A LoRA or ControlNet trained on another family than the new checkpoint."""

    filename: str
    kind: str
    base_model: str
    family: str
    modality: str | None = None


class ModelFixCandidate(BaseModel):
    """A model that can replace a missing one (``?replacing=``)."""

    id: int | None = Field(
        None, description="The shelf model; null for a file only Comfy Cloud has."
    )
    on_cloud_only: bool = Field(
        False,
        description=(
            "A checkpoint Comfy Cloud lists and the shelf does not have, its "
            "base model read off its name. A run can load it there; `PUT "
            "…/model-fix` takes shelf models alone."
        ),
    )
    filename: str
    display_name: str | None = None
    via: str | None = Field(
        None,
        description=(
            "For a VAE or text encoder, the evidence it goes with the "
            "workflow's checkpoint (`SwapProposal.via`; `declared` is "
            "untested). Null for a checkpoint."
        ),
    )
    loader: str | None = Field(
        None,
        description=(
            "Set when the workflow's own loader cannot load this file and a "
            "run loads it through this ComfyUI-PixlStash node instead "
            "(`PixlStashVAELoader`, `PixlStashCLIPLoader`), swapped in for "
            "the original. Null when the original loader loads it."
        ),
    )
    likely: bool = Field(
        False,
        description=(
            "Whether this is the shelf's one file whose name reads as the "
            "missing one's, renamed (`_likely_same_file`): the Workflow tab "
            "picks it for the owner to save."
        ),
    )
    base_model: str | None = Field(
        None,
        description="A checkpoint's known base model (`SwapModel.base_model`).",
    )
    verdict: Literal["likely", "maybe", "unknown", "unlikely"] | None = Field(
        None,
        description=(
            "How likely it is to run the workflow in the missing one's place. "
            "A checkpoint against `replacing_base_model`: the same base model, "
            "the same family, a base model never read, another base model; "
            "null when nothing says what the missing one was. A VAE or text "
            "encoder by its `via`: grouped, checkpoint or base_model is "
            "likely, family maybe, declared unknown."
        ),
    )


class MisfiledCopy(BaseModel):
    """A shelf model whose name reads as a missing file, filed as another kind."""

    id: int
    filename: str
    display_name: str | None = None
    file_kind: str = Field(description="What the shelf files it as now.")


class ModelSwapOptions(BaseModel):
    """``GET /workflows/{workflow_id}/model-swap``: what the clone dialog draws."""

    slots: list[SwapSlot]
    checkpoints: list[SwapModel]
    vaes: list[SwapModel]
    text_encoders: list[SwapModel]
    checkpoint_family: str | None = None
    checkpoint_modality: str | None = None
    proposals: dict[str, list[SwapProposal]] = Field(
        default_factory=dict,
        description="Per support kind (vae, text_encoder); empty without a checkpoint.",
    )
    flags: list[SwapFlag] = Field(default_factory=list)
    replacements: list[ModelFixCandidate] | None = Field(
        None,
        description=(
            "Only with `?replacing=`: the shelf models, and on Comfy Cloud the "
            "checkpoints it lists itself (`on_cloud_only`), the Workflow tab may "
            "offer in place of that file (`PUT …/model-fix`). A VAE or text "
            "encoder must go with the workflow's checkpoint (a workflow set "
            "grouping them, or recipes and ComfyUI runs that loaded them "
            "together), a checkpoint must have the missing one's base model "
            "(the shelf's, else the one the graph's LoRAs and ControlNets "
            "agree on) unless no loadable one does, and every kind must be "
            "one the loader naming the file can load: listed by it when "
            "ComfyUI answers, of the same file type when it does not."
        ),
    )
    replacements_narrowed: bool | None = Field(
        None,
        description=(
            "Only with `?replacing=` a checkpoint: true when `replacements` "
            "were held to the missing one's base model, false when nothing "
            "said which it was, or no loadable checkpoint has it, and every "
            "loadable checkpoint is offered. With `grouped`, nothing is held "
            "back, and it says whether it would have been."
        ),
    )
    replacing_base_model: str | None = Field(
        None,
        description=(
            "Only with `?replacing=` a checkpoint: the base model a "
            "replacement should share (the shelf's for the missing file, else "
            "the one its LoRAs and ControlNets agree on), which each "
            "candidate's `verdict` is read against. Null when nothing says."
        ),
    )
    refile: MisfiledCopy | None = Field(
        None,
        description=(
            "Only with `?replacing=` and a `slot_kind` of `vae` or "
            "`text_encoder` (#1962): the one shelf model whose name reads as "
            "the missing file's, renamed, where the shelf files it as a "
            "checkpoint or Unclassified, so `replacements` cannot offer it. "
            "Filed as `slot_kind`, it is offered there as `likely`. Only while "
            "nobody has decided its kind and no recorded workflow loads it as "
            "anything else; never re-filed by this read."
        ),
    )
    replacements_reason: (
        Literal[
            "no_checkpoint",
            "none_go_with_it",
            "none_loadable",
            "needs_pixlstash_nodes",
        ]
        | None
    ) = Field(
        None,
        description=(
            "Why `replacements` is empty: the checkpoint is not on the shelf, "
            "so nothing says what goes with it; nothing does; "
            "nothing that does can be loaded by this loader; or something "
            "could, through a PixlStash loader, and ComfyUI-PixlStash is not "
            "installed."
        ),
    )


# A companion's `via` as the verdict a "Replace with…" picker files it under:
# the owner's set or a run with it is evidence, a family is a likeness, and a
# fitting file layout says nothing.
_VIA_VERDICTS = {
    VIA_GROUPED: "likely",
    VIA_CHECKPOINT: "likely",
    VIA_BASE_MODEL: "likely",
    VIA_FAMILY: "maybe",
    VIA_DECLARED: "unknown",
}

# How much of what Comfy Cloud lists is read for a stand-in: it ships a few
# hundred checkpoints, and no file system takes a longer name.
MAX_CLOUD_CHECKPOINTS = 1000
MAX_CLOUD_NAME_CHARS = 255

# Ceiling on one clone's swap map. A graph names a handful of model files; the
# bound is here so a hand-made request cannot post an unbounded map.
MAX_SWAPS = 64
# Workflow sets one clone-plan read may ask about, and models per set: a
# shelf's worth, since one refusal blanks the whole dialog.
MAX_SET_PLANS = 2000
MAX_SET_MODELS = 1000


class CloneLoras(BaseModel):
    """The LoRA chain a clone is written with, in ``PUT …/lora-chain``'s shape.

    Read against the ORIGINAL workflow's chain: a kept loader by ``node_id``,
    a new one by shelf ``sha256``, and every loader left out deleted, so
    ``entries: []`` clears them.
    """

    entries: list[LoraChainEntry] = Field(
        default_factory=list, max_length=MAX_RUN_LORAS
    )
    lanes: list[list[LoraChainEntry]] | None = Field(None, max_length=MAX_RUN_LORAS)

    @model_validator(mode="after")
    def _within_the_cap(self) -> "CloneLoras":
        total = len(self.entries) + sum(len(lane) for lane in self.lanes or [])
        if total > MAX_RUN_LORAS:
            raise ValueError(f"at most {MAX_RUN_LORAS} loaders in one chain")
        return self


class NamedCopy(BaseModel):
    """What a copy of a workflow is called."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(
        None,
        max_length=MAX_NAME_LENGTH,
        description="The copy's name; null or blank for one made from the workflow's.",
    )


class WorkflowDuplicate(NamedCopy):
    """``POST /workflows/{workflow_id}/duplicate``."""

    operation: Operation | None = Field(
        None,
        description=(
            "The operation the copy is to be changed into a workflow for. Only "
            "`face_detailer` changes what is stored: the copy says it is one, "
            "which its nodes alone cannot, and counts as one once it inpaints."
        ),
    )


class CloneWithModels(BaseModel):
    """``POST /workflows/{workflow_id}/clone-with-models``."""

    name: str = Field(min_length=1, max_length=MAX_NAME_LENGTH)
    swaps: dict[str, str] = Field(
        description="The graph's filename -> the filename to load instead."
    )
    loras: CloneLoras | None = Field(
        None,
        description=(
            "The LoRA chain to write the clone with; null keeps the workflow's own."
        ),
    )

    @field_validator("swaps")
    @classmethod
    def _model_files_only(cls, swaps: dict[str, str]) -> dict[str, str]:
        # A replacement without a model extension would be nulled out of the
        # structural hash, so the clone would fold onto the original's variant.
        if not swaps or len(swaps) > MAX_SWAPS:
            raise ValueError(f"swaps must name 1 to {MAX_SWAPS} files")
        for was, now in swaps.items():
            if not was.strip() or not now.strip() or len(now) > 1024:
                raise ValueError("swaps must map a filename to a filename")
            if not now.lower().endswith(MODEL_EXTENSIONS):
                raise ValueError(f"{now!r} is not a model file")
        return swaps


class SetCloneAsk(BaseModel):
    """One workflow set to plan a clone onto: a key of the caller's, its models."""

    key: str = Field(min_length=1, max_length=MAX_LABEL_LENGTH)
    checkpoint_ids: list[int] = Field(
        default_factory=list,
        max_length=MAX_SET_MODELS,
        description=(
            "The set's checkpoints (or diffusion files): one per base loader "
            "of a two-model graph, empty when none."
        ),
    )
    model_ids: list[int] = Field(
        max_length=MAX_SET_MODELS,
        description="Its other models: VAEs and text encoders are used.",
    )
    picks: dict[str, int] = Field(
        default_factory=dict,
        max_length=MAX_SET_MODELS,
        description=(
            "The owner's own pairing, a VAE or text-encoder file of the graph "
            "-> the model of `model_ids` its loaders take: applied before "
            "anything is paired for them. One for a file the graph has no "
            "loader of that kind for is ignored."
        ),
    )

    @model_validator(mode="after")
    def _picks_are_members(self) -> "SetCloneAsk":
        # One set file is never written over two loaders.
        ids = list(self.picks.values())
        if len(ids) != len(set(ids)) or not set(ids) <= set(self.model_ids):
            raise ValueError("each pick must name a different model of model_ids")
        return self


class SetClonePlansRequest(BaseModel):
    """``POST /workflows/{workflow_id}/set-clone-plans``."""

    sets: list[SetCloneAsk] = Field(max_length=MAX_SET_PLANS)

    @model_validator(mode="after")
    def _keys_unique(self) -> "SetClonePlansRequest":
        # The plans come back by key: two sets sharing one would lose one.
        keys = [ask.key for ask in self.sets]
        if len(keys) != len(set(keys)):
            raise ValueError("each set needs a key of its own")
        return self


class LoaderDiff(BaseModel):
    """One model loader of the graph, before and after the clone."""

    node_id: str
    kind: str = Field(description="checkpoint, unet, vae or clip.")
    was_class: str
    now_class: str
    was: list[str] = Field(description="The files it loads now, in field order.")
    now: list[str] = Field(description="The files the clone loads there.")
    pack: str | None = Field(
        None, description="The node pack now_class comes from, when it changed."
    )
    installed: bool | None = Field(
        None, description="Whether ComfyUI has now_class; null when not asked."
    )
    was_type: str | None = Field(
        None, description="A CLIP loader's `type` before the clone, else null."
    )
    now_type: str | None = Field(
        None, description="Its `type` in the clone: the new model's, when known."
    )


class SetClonePlan(BaseModel):
    """What cloning the workflow onto one set would write."""

    key: str
    fit: Literal["same_base_model", "same_family", "other", "wont_load"]
    reason: str | None = Field(None, description="Why it will not load.")
    warning: str | None = Field(
        None,
        description=(
            "Why it may not suit this workflow though it loads: its "
            "checkpoints have only run in another kind of workflow (Text to "
            "Image, Image to Video, ...) than this one."
        ),
    )
    base_model: str | None = Field(None, description="The set checkpoint's.")
    keeps_loras: bool = Field(
        description=(
            "True when the set's checkpoint has the workflow's base model, so "
            "its LoRAs come along; an unknown base model on either side is "
            "not the same."
        )
    )
    swaps: dict[str, str] = Field(
        description="The graph's filename -> the set's file, as the clone takes it."
    )
    unpaired_bases: list[str] = Field(
        default_factory=list,
        description=(
            "Base-model files of the graph no set checkpoint was paired with "
            "(the set holds fewer than the graph loads): they keep their file."
        ),
    )
    takes: dict[str, int] = Field(
        default_factory=dict,
        description=(
            "Each VAE or text-encoder file of the graph that takes one of the "
            "set's models -> that model, changed or not: what `picks` "
            "re-pairs. A file the set has nothing for is absent."
        ),
    )
    choices: dict[str, list[int]] = Field(
        default_factory=dict,
        description="The set's models by the loader kind taking them (vae, clip).",
    )
    maps_cleanly: bool = Field(
        False,
        description=(
            "True when the set's checkpoints, VAEs and text encoders fill the "
            "graph's loaders of those kinds one for one, whatever the base "
            "model: no file of the original is left and none of the set's is "
            "unused. Onto another family, every CLIP loader must also take "
            "the type the new model loads as. Never true for a set that will "
            "not load."
        ),
    )
    loaders: list[LoaderDiff]


class SetClonePlans(BaseModel):
    """The workflow's own base model, and one plan per set asked."""

    base_filename: str | None = None
    base_model: str | None = None
    plans: list[SetClonePlan]


class ClonedWorkflow(WorkflowFile):
    """The file ``POST /workflows/{workflow_id}/clone-with-models`` wrote."""

    swapped: list[dict] = Field(description="One entry per loader field rewritten.")
    loaders: list[dict] = Field(
        default_factory=list,
        description=(
            "One {node_id, was, now, pack, installed} per loader whose node "
            "class changed for a file of another type (GGUF)."
        ),
    )
    unswapped: list[dict] = Field(
        description="Swaps that did not land: not_in_graph or not_on_comfyui."
    )
    verified: bool = Field(
        description=(
            "Whether ComfyUI listed every name written; false means at least "
            "one went in unchecked."
        )
    )


class ExtractedWorkflow(BaseModel):
    """``POST /recipes/{recipe_id}/extract-workflow``: the manual workflow made."""

    workflow_id: str = Field(description="The new manual workflow's id.")
    name: str = Field(description="What it is called: the recipe's name.")


class WorkflowDeleted(BaseModel):
    """Which manual workflow was deleted, by name and id."""

    deleted: str = Field(description="The deleted workflow's name.")
    workflow_id: str
    undo_token: str | None = Field(
        default=None,
        description=(
            "Hand to `POST /workflows/{workflow_id}/restore` to undo the delete. "
            "Kept in memory only: a restart forgets it."
        ),
    )


class RestoreWorkflowRequest(BaseModel):
    """Body of ``POST /workflows/{workflow_id}/restore``."""

    token: str = Field(
        max_length=64, description="The `undo_token` the delete answered with."
    )


@dataclass
class Feed:
    """Where one filled picture input goes in a graph, and what feeds it.

    ``picture_id`` ``None`` is the group's selection: one of its pictures per
    submission, which is what makes the group repeat per picture.

    ``by_id`` is a ComfyUI-PixlStash picture loader, which is handed the
    picture's id rather than an uploaded file: it fetches the picture itself.
    """

    targets: list[dict]
    picture_id: int | None
    by_id: bool = False


def _masked(body: "RunRequest") -> tuple[int, str] | None:
    """``(picture_id, digest)`` of the picture a run's selection is drawn on.

    The digest names the upload, so two selections of one picture queued
    back to back never load each other's mask.
    """
    if body.selection is None:
        return None
    digest = hashlib.sha256(body.selection.model_dump_json().encode()).hexdigest()
    return body.picture_ids[0], digest[:16]


def _loaders_fed(graph: dict, feeds: list[Feed], picture_id: int) -> set[str]:
    """The nodes of *graph* fed *picture_id*: by the selection, or pinned to it."""
    return {
        str(workflow_bindings.target_node(graph, target.get("path")))
        for feed in feeds
        if feed.picture_id in (None, picture_id)
        for target in feed.targets
    }


def _chained(plan: "Plan", graphs: list[dict]) -> tuple[dict, list[str]]:
    """``face_passes.chain`` over *graphs*, one per face of *plan* in order."""
    picture_id = plan.body.picture_ids[0]
    return face_passes.chain(
        [
            (graph, _loaders_fed(graph, face.submittable[0][2], picture_id))
            for graph, face in zip(graphs, [plan, *plan.more_faces])
        ]
    )


def _extend_pads(graph: dict, feeds: list[Feed], picture_id: int) -> list[str]:
    """Every ``ImagePadForOutpaint`` reading output 0 of a loader fed
    *picture_id* directly. A pad behind a resize gets pixels at another scale,
    so it does not count."""
    loaders = _loaders_fed(graph, feeds, picture_id)
    return [
        node_id
        for node_id, node in graph.items()
        if isinstance(node, dict)
        and node.get("class_type") == "ImagePadForOutpaint"
        and isinstance(image := (node.get("inputs") or {}).get("image"), list)
        and len(image) == 2
        and str(image[0]) in loaders
        and image[1] == 0
    ]


def _reads_mask(graph: dict, feeds: list[Feed], picture_id: int) -> bool:
    """Whether anything in *graph* reads the MASK of a loader fed *picture_id*,
    the picture the selection is drawn on: by the selection, or pinned to it.

    ``LoadImage`` and the ComfyUI-PixlStash picture loader both hand on
    ``IMAGE`` then ``MASK``, so a link to output 1 of either is a mask read.
    ``LoadImageMask`` hands on only ``MASK``, at output 0, and it is the
    selection only from the ``alpha`` channel: any other is a colour of the
    picture.
    """
    mask_output: dict[str, int] = {}
    for feed in feeds:
        if feed.picture_id not in (None, picture_id):
            continue
        for target in feed.targets:
            node_id = str(workflow_bindings.target_node(graph, target.get("path")))
            node = graph.get(node_id)
            if isinstance(node, dict) and node.get("class_type") == "LoadImageMask":
                if (node.get("inputs") or {}).get("channel") == "alpha":
                    mask_output[node_id] = 0
            else:
                mask_output[node_id] = 1
    return any(
        isinstance(value, list)
        and len(value) == 2
        and mask_output.get(str(value[0])) == value[1]
        for node in graph.values()
        if isinstance(node, dict)
        for value in (node.get("inputs") or {}).values()
    )


@dataclass
class Plan:
    """One run request, resolved: what it would do and what it asked ComfyUI.

    Not a response model - it carries the graphs and the ``object_info`` map,
    which are megabytes and are nobody's business outside the two handlers.

    ``files`` is every picture a submission uploads, ``{picture_id: (path,
    upload name)}``, resolved here so a picture that cannot be handed over is
    a refusal before the first byte leaves - never half way through a batch.
    """

    body: RunRequest
    groups: list[RunGroup]
    submittable: list[tuple[dict, RunGroup, list[Feed]]]
    comfyui_url: str
    object_info: dict | None
    object_info_error: str | None
    files: dict[int, tuple[str, str]] = dataclass_field(default_factory=dict)
    # ``(card, graph, swapped)`` per submittable graph a model fix swapped a
    # PixlStash loader into (#1605), recorded when the graph is submitted.
    loader_swaps: list[tuple] = dataclass_field(default_factory=list)
    # ``(graph, source, card, swapped)`` per graph built, refused or not: what
    # Open in ComfyUI opens, since a refusal is often the thing to fix there.
    built: list[tuple] = dataclass_field(default_factory=list)
    # The plans of the second face on, for a run of several (`_plan_faces`):
    # this plan is the first one's, and its `groups` speak for them all.
    more_faces: list["Plan"] = dataclass_field(default_factory=list)


def _shelf_digest(hub, kind: str):
    """A filename -> its shelf SHA-256 among models of *kind*, or ``None``.

    Only a model with a copy present: a PixlStash loader fetches the bytes,
    and one whose copies are gone would move the failure to ComfyUI's queue.
    ``None`` too for a name the shelf holds under two digests: which one the
    graph meant is a guess.
    """

    def digest_of(filename: str) -> str | None:
        rows = hub.fetchall(
            "SELECT DISTINCT m.sha256 FROM model m "
            "JOIN model_file f ON f.model_id = m.id AND f.state = 'present' "
            "WHERE lower(m.filename) = ? AND m.file_kind = ? "
            "AND m.sha256 IS NOT NULL",
            (normalized_filename(filename), kind),
        )
        return rows[0][0] if len(rows) == 1 else None

    return digest_of


def _shelf_upscaler(hub, sha256: str | None) -> str | None:
    """The filename of the upscaler on the shelf with *sha256*, or ``None``.

    Raises:
        HTTPException: 400 when the shelf has no copy of it.
    """
    if sha256 is None:
        return None
    row = hub.fetchone(
        "SELECT m.filename FROM model m "
        "JOIN model_file f ON f.model_id = m.id AND f.state = 'present' "
        "WHERE m.sha256 = ? AND m.file_kind = ? LIMIT 1",
        (sha256.strip().lower(), FILE_UPSCALER),
    )
    if row is None:
        raise HTTPException(
            status_code=400,
            detail="That upscale model is not on the shelf. Pick another one.",
        )
    return row[0]


def _shelf_holds_digest(hub):
    """A SHA-256 -> whether the shelf has a copy of it present.

    :func:`_shelf_digest`'s rule from the other side, for a loader that names
    its file by digest alone: without a present copy it has nothing to fetch.
    """

    def present(digest: str) -> bool:
        return (
            hub.fetchone(
                "SELECT 1 FROM model m JOIN model_file f ON f.model_id = m.id "
                "AND f.state = 'present' WHERE m.sha256 = ? LIMIT 1",
                (digest,),
            )
            is not None
        )

    return present


def _shelf_checkpoint(hub):
    """A ``ckpt_name`` -> the shelf row of that checkpoint, or ``None``.

    :func:`_shelf_digest`'s rule, by row id: a checkpoint has one from the
    moment it is scanned and a digest only once it is hashed. Only a row with
    a copy present, and ``None`` for a name two rows share.
    """

    def row_of(filename: str) -> str | None:
        rows = hub.fetchall(
            "SELECT DISTINCT m.id FROM model m "
            "JOIN model_file f ON f.model_id = m.id AND f.state = 'present' "
            "WHERE lower(m.filename) = ? AND m.file_kind = ?",
            (normalized_filename(filename), FILE_CHECKPOINT),
        )
        return str(rows[0][0]) if len(rows) == 1 else None

    return row_of


def _checkpoint_off_the_shelf(
    graph: dict, node_id: str, widget: str, filename: str, object_info, row_of
) -> str | None:
    """The pack's loader a run loads checkpoint *filename* through in
    *node_id*'s place, by :func:`swap_in_pack_nodes` tried on a copy, or None.

    The caller says ComfyUI is on this computer: that loader reads the file,
    it cannot fetch one.
    """
    node = deepcopy(graph[node_id])
    node["inputs"][widget] = filename
    swapped = swap_in_pack_nodes(
        {node_id: node},
        object_info,
        lambda _name: None,
        checkpoint_id=row_of,
        shelf_uuid="trial",
    )
    return node["class_type"] if swapped else None


def _likely_same_file(wanted: str, shelf) -> SwapModel | None:
    """The one shelf model whose file name reads as *wanted*'s, renamed, or None.

    ``flan-t5-xxl_float8_…`` for a graph's ``t5xxl_flan_latest_float8_…``:
    a file that is not on this machine has nothing but its name to compare.
    None where two read that close, where it is *wanted* itself, and where
    both names say a precision and they differ.
    """
    # ponytail: name similarity, the only thing known about a missing file;
    # it is only ever a pre-selection the owner saves, never a silent load.
    quant = quant_from_filename(wanted)
    stem = os.path.splitext(wanted)[0]
    close = []
    for model in shelf:
        name = normalized_filename(model.filename)
        theirs = quant_from_filename(name)
        if name == wanted or (quant and theirs and quant != theirs):
            continue
        ratio = SequenceMatcher(None, stem, os.path.splitext(name)[0]).ratio()
        if ratio >= LIKELY_SAME_FILE_RATIO:
            close.append(model)
    return close[0] if len(close) == 1 else None


def _misfiled_copy(
    hub, models: dict, replacing: str, kind: str, hidden
) -> MisfiledCopy | None:
    """The shelf's copy of missing *replacing*, filed as the wrong kind (#1962).

    :func:`_likely_same_file` over the shelf models of *kind* and the ones
    filed as a checkpoint or Unclassified together, so a close name of the
    right kind leaves nothing to re-file. A name match is weaker evidence than
    a workflow naming the file itself, so it is only ever offered
    (:func:`may_refile_by_name`).
    """
    wanted = normalized_filename(replacing)
    copy = _likely_same_file(
        wanted,
        [
            m
            for m in models.values()
            if m.file_kind in (kind, *REFILEABLE_KINDS) and m.id not in hidden
        ],
    )
    if copy is None or copy.file_kind == kind:
        return None
    # ponytail: a word for the kind in both names, so a close name of another
    # kind is not taken for it (`flux_vae` reads 0.75 like `flux_dev`). A copy
    # named without one is not offered; the asset-row evidence still is.
    markers = _KIND_NAME_MARKERS[kind]
    name = normalized_filename(copy.filename)
    if not any(m in wanted and m in name for m in markers):
        return None
    if not may_refile_by_name(hub, copy.id, kind):
        return None
    return MisfiledCopy(
        id=copy.id,
        filename=copy.filename,
        display_name=copy.display_name,
        file_kind=copy.file_kind,
    )


def _digest_swap_kind(class_type: str) -> str | None:
    """The slot kind a PixlStash digest loader may stand in for *class_type*
    by (``run_service.PIXLSTASH_SWAP_LOADERS``), or None.

    Read off its model fields, not its name, so ``DualCLIPLoader`` answers as
    ``CLIPLoader`` does: ``run_service.plan_pixlstash_swap`` refuses whatever
    the swap would lose, as it does for the offer.
    """
    kinds = {
        model_fix_kind(class_type, field) for field in model_filename_fields(class_type)
    }
    kind = kinds.pop() if len(kinds) == 1 else None
    return kind if kind in run_service.PIXLSTASH_SWAP_LOADERS else None


def _holds_class(graph: dict, class_type: str) -> bool:
    return any(
        isinstance(node, dict) and node.get("class_type") == class_type
        for node in graph.values()
    )


def _as_a_canvas_writes(value):
    """*value* with every whole float as the integer a browser writes it as.

    A graph that went out to ComfyUI's page and came back has been through
    JavaScript, which has one kind of number: the ``1.0`` PixlStash sent
    returns as ``1``. Two graphs are compared after this, or a value
    PixlStash wrote itself (a node's default out of ``object_info``, a
    parameter typed in the Workflow tab) would read as changed by the owner.
    """
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, dict):
        return {key: _as_a_canvas_writes(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_as_a_canvas_writes(item) for item in value]
    return value


def _stored_value(value: bool | int | float | str) -> str:
    """An override as the hub keeps it. ``workflow_default_override.value`` is
    TEXT and the read side hands it back verbatim, so a bool is written the way
    a graph writes one rather than as Python's ``True``.

    The read side takes ``30`` for the number (``workflow_card_service.
    _stored_value``), so text that would read back as something else - a
    drop-down's ``"1024"``, the word ``"true"`` - is kept as a JSON string,
    which reads back as the text it was."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        try:
            json.loads(value)
        except ValueError:
            return value
        return json.dumps(value)
    return str(value)


def _carried_into_copy(
    hub,
    workflow_id: str,
    source: run_service.Source,
    graph: dict,
    *,
    values_in_graph: bool,
    pictures: bool,
) -> Callable[[sqlite3.Connection, str], None] | None:
    """What writes *workflow_id*'s own defaults, names and pins on a copy.

    The copy holds *graph*, made from *source*. A default stands where the
    copy's graph holds what the source's did. Where making the copy wrote
    another value, model or LoRA strength there, the graph speaks for it, and
    a parameter's row takes the graph's value: the form shows one the owner
    added for its row alone. With *values_in_graph* (a save, which wrote every
    default into the graph) it speaks for all of them. ``None`` when a graph
    has no addresses.
    """
    before, after = (with_stock_loaders(hub, g) for g in (source.graph, graph))
    try:
        held, holds = values_held(before), values_held(after)
        into_copy = follow_into_copy(before, after)
        into_picture = follow_into_copy(before, after, pictures=True)
    except WorkflowGraphError as exc:
        logger.warning(
            "[workflows] The defaults, names and pins of workflow %s are not "
            "carried into a copy of it, whose parameters cannot be read: %s",
            workflow_id,
            exc,
        )
        return None
    shelf_index = adapter_digest_index(hub)

    def strengths(of: dict) -> dict[str | None, list[dict]]:
        slots = detect_lora_targets(of)
        digests = _slot_digests(slots, shelf_index)
        found: dict[str | None, list[dict]] = {}
        for slot in slots:
            digest = digests[(slot["node_id"], slot["field"])]
            found.setdefault(digest, []).append(slot["strengths"])
        return found

    loras, loras_after = strengths(before), strengths(after)

    def settled(address: str, value: str) -> str | None:
        to = None
        if address.startswith(STAGE_ADDRESS_PREFIX):
            same = True
        elif address.startswith(LORA_ADDRESS_PREFIX):
            digest = address[len(LORA_ADDRESS_PREFIX) :].lower()
            same = loras.get(digest) == loras_after.get(digest)
        else:
            to = into_copy(address)
            same = held.get(address) == holds.get(to)
        if same and not values_in_graph:
            return value
        if to is not None and is_parameter_address(address):
            return _stored_value(holds[to][0])
        return None

    at_version = addresses_at(hub, workflow_id, source.workflow_version)

    def carry(conn: sqlite3.Connection, copy_id: str) -> None:
        carry_to_copy(
            conn,
            workflow_id,
            copy_id,
            at_version,
            (into_copy, into_picture),
            settled,
            pictures=pictures,
        )

    return carry


def _iso(value) -> str | None:
    """Render a vault timestamp, which is a ``datetime``, as the API's string."""
    return value.isoformat() if value is not None else None


def _assets(rows, shelf_files: dict[str, str | None]) -> list[WorkflowAsset]:
    return [
        WorkflowAsset(
            widget=row["widget_name"],
            name=row["normalized_filename"],
            shelf_filename=(
                shelf_files.get(row["normalized_filename"])
                if row["widget_name"] == SHELF_ID_FIELD
                else None
            ),
        )
        for row in rows
    ]


def _covers(covers) -> list[WorkflowCover]:
    """A card's cover strip: a cache-busted URL plus its stored crop rectangle.

    The same URL and the same cache key the grid's own tiles use
    (``routes/pictures/_thumbnails.py``), so a cover the browser already holds
    is not fetched twice and a regenerated bitmap is not served stale.

    The crop rectangle rides along rather than being fetched per cover: the
    ranked query already reads this row, so the three columns cost nothing
    beyond the bytes (#1465).
    """
    strip = []
    for cover in covers:
        version = ImageUtils.thumbnail_cache_version(
            cover.thumbnail_width,
            cover.thumbnail_height,
            cover.orientation,
            file_path=cover.file_path,
        )
        strip.append(
            WorkflowCover(
                url=f"/pictures/thumbnails/{cover.picture_id}.webp?v={version}",
                picture_id=cover.picture_id,
                thumbnail_width=cover.thumbnail_width,
                thumbnail_height=cover.thumbnail_height,
                square_crop_x=cover.square_crop_x,
                square_crop_y=cover.square_crop_y,
                square_crop_side=cover.square_crop_side,
                superseded=cover.superseded,
            )
        )
    return strip


def _add_thumbnails(hub, cards: list[WorkflowCard]) -> None:
    """Put each card's custom thumbnail on it, from one read of the table."""
    stored = workflow_thumbnails.thumbnails(hub)
    for card in cards:
        thumbnail = stored.get(card.id)
        if thumbnail is not None:
            card.thumbnail = WorkflowThumbnail(
                url=f"/model-icons/{thumbnail.icon_sha256}", pinned=thumbnail.pinned
            )


# The last resort, when a card has no base model to be named after and no type
# to say what it does. Never shown bare where two cards reach it: the grid
# numbers every generated name it would otherwise print twice
# (:func:`_display_names`), so the name row, the card's only identifying text,
# always tells cards apart. It used to be "Untitled workflow", printed forty
# times on a grid of forty such cards.
UNNAMED_CARD = "Workflow"


def _model_stem(name: str) -> str:
    """A model filename as a person says it: no folders, no extension.

    Against ``MODEL_EXTENSIONS`` rather than "whatever follows the last dot":
    a version in the name (``juggernaut_v9.1``) is not an extension, and a
    guess by length gets ``.safetensors`` -- eleven characters, and the one
    that matters -- exactly wrong.
    """
    stem = name.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    lowered = stem.lower()
    for ext in MODEL_EXTENSIONS:
        if lowered.endswith(ext):
            return stem[: -len(ext)]
    return stem


# ComfyUI's own template names read "Krea 2: Text to Image", and a workflow
# library is read beside ComfyUI rather than instead of it, so the type is
# spelled the way the person already sees it spelled.
#
# **One map, and it is served rather than mirrored.** The card shows its type
# twice - in a generated name and in its own chip - and a second copy of these
# labels on the client is the drift this file has already been bitten by once
# (`CHECKPOINT_WIDGETS`). `WorkflowCard.type_label` carries the answer, so the
# chip and the name are the same string by construction.
_TYPE_LABELS = {
    "txt2img": "Text to Image",
    "img2img": "Image to Image",
    "inpaint": "Inpaint",
    "outpaint": "Outpaint",
    "upscale": "Upscale",
    "video": "Video",
    # Declared by the file, never read off the nodes (`declared_workflow_type`).
    "detailer": "Face Detailer",
}

# What a set is matched to a workflow by (`match_type`), in the same words: a
# video workflow by what it starts from, every other type as the card says it.
_MATCH_TYPE_LABELS = {
    **_TYPE_LABELS,
    "txt2vid": "Text to Video",
    "img2vid": "Image to Video",
}


# What a post-processing group is called in a generated name. ComfyUI's own
# node name for the detailer, because that is what the person sees in the graph;
# `upscale` has no single node to be named after and reads as the plain word.
#
# A group this build does not know - a value written by a newer PixlStash and
# read back here - is left out rather than printed raw: a name is the card's
# only identifying text, and an unexplained token in it is worse than a shorter
# name.
_SPECIAL_LABELS = {
    "upscale": "Upscale",
    "face_detailer": "FaceDetailer",
}


# What a core trait is called where a generated name needs it to tell two
# workflows apart (:func:`_display_names`). A trait this build does not know is
# left out, as an unknown special is.
_TRAIT_LABELS = {
    TWO_PASS: "Two-Pass",
    REFINE: "Refine",
    MODEL_PER_PASS: "Model per Pass",
    LIKENESS_GATE: "Likeness Gate",
}


# How an upscale stage upscales, as its row says it. One checkbox covers a
# resize, a model pass and a tiled re-diffusion, which cost seconds to minutes
# apart, so the row names which this graph's is. Served, as `_TYPE_LABELS` is.
_UPSCALE_LABELS = {
    UPSCALE_ULTIMATE_SD: "Ultimate SD Upscale",
    UPSCALE_MODEL: "Upscale model",
    UPSCALE_LATENT: "Latent upscale and second pass",
    UPSCALE_RESIZE: "Resize",
}


def _stage_details(recipe) -> dict[str, str]:
    """What each stage of the default recipe is, where a stage can be several.

    Only ``upscale`` for now: its kinds joined, the upscale model's name after
    the kinds that load one. A kind this build does not know is left out, as
    an unknown special is.
    """
    model = _model_stem(recipe.upscale_model) if recipe.upscale_model else ""
    parts = []
    for kind in recipe.upscale:
        label = _UPSCALE_LABELS.get(kind)
        if not label:
            continue
        uses_model = kind in (UPSCALE_ULTIMATE_SD, UPSCALE_MODEL)
        parts.append(f"{label} ({model})" if model and uses_model else label)
    return {"upscale": " + ".join(parts)} if parts else {}


def _trait_label(trait: str) -> str | None:
    if trait.startswith(REFERENCES_PREFIX):
        count = trait[len(REFERENCES_PREFIX) :]
        if not count.isdigit():
            return None
        return f"{count} Reference" + ("" if count == "1" else "s")
    return _TRAIT_LABELS.get(trait)


def _base_model_slots(models) -> list:
    """The slots a card is named after: every named one of its first base kind.

    A Wan 2.2 graph loads two UNETs (high and low noise) and is both of them,
    so every one is named, never the first, each by the file wired into its
    loader where the stored graph says (``_wired_names``, #1691). Empty if the
    graph loads no base model.
    """
    for kind in BASE_MODEL_KINDS:
        found = [slot for slot in models if slot.kind == kind and slot.name]
        if found:
            return found
    return []


def _specials_suffix(card) -> str:
    """`` + FaceDetailer`` and friends, or the empty string.

    Empty for a card whose document has not been read for its groups
    (``specials`` is ``None``) as well as for one that genuinely has none. The
    two are not the same fact and the payload keeps them apart, but a name has
    nowhere to say "not known yet" and claiming the shorter name is the honest
    thing to do with an unknown.

    A group that IS the workflow's type is left off: an upscale workflow is
    already called ``Upscale`` by ``_TYPE_LABELS``, and "Upscale + Upscale" says
    one fact twice.
    """
    return "".join(
        f" + {_SPECIAL_LABELS[group]}"
        for group in card.specials or ()
        if group in _SPECIAL_LABELS and group != card.workflow_type
    )


def _display_name(card, models=()) -> str:
    """What a workflow is called: the owner's name, else its file, else its models.

    That order is how much the name is *theirs*: one they typed, then the file
    they dropped, then a description built here.

    The built one is **the model, then what the workflow does, then what it
    does extra** - ``Krea 2: Text to Image + FaceDetailer`` - because the model
    is what a person calls the workflow, the verb only tells two of them apart
    once the model already has, and the post-processing is what separates two
    cards that agree on both. A graph loading two base models names both,
    ``Wan 2.2 High + Wan 2.2 Low: Video`` (:func:`_base_model_slots`). The card contract, this fallback chain included,
    is ``docs/integration_architecture.md`` §2.

    **The model is named as the shelf names it, not as the file is spelled.**
    ``realvisxl`` is a filename stem; ``Krea 2`` is what the trainer wrote in
    the header or what the owner typed, and it is in the same database as the
    card. A model this machine has never scanned still falls back to its stem.

    The suffix is on the generated name only. A workflow named after its
    FILE keeps the owner's spelling untouched: appending to a name somebody
    chose is inventing, not describing.
    """
    if card.name:
        return card.name
    if card.file_name:
        stem = card.file_name.rsplit("/", 1)[-1]
        return stem[: -len(".json")] if stem.lower().endswith(".json") else stem
    # The shelf's name first. Stripped, because `display_name` is free text off
    # a safetensors header or a text field, and a name of three spaces renders
    # the row blank exactly as the empty stem below would. Two loaders of one
    # file read once (`dict.fromkeys` keeps the order and drops repeats).
    stems = dict.fromkeys(
        (slot.title or "").strip() or _model_stem(slot.name)
        for slot in _base_model_slots(models)
    )
    stem = " + ".join(filter(None, stems))
    label = _TYPE_LABELS.get(card.workflow_type)
    if not stem:
        # No base model: every name forgotten, a graph that loads none, or a
        # stem that came back empty (these are third-party widget values, so
        # the whole name can be an extension or end in a separator). Named for
        # what it does rather than after its VAE; the grid numbers the
        # duplicates this makes.
        return (label or UNNAMED_CARD) + _specials_suffix(card)
    named = f"{stem}: {label}" if label else stem
    return named + _specials_suffix(card)


def _distinguishing_traits(cards) -> list[str]:
    """Each card's trait suffix, saying only what not all of *cards* share.

    *cards* share one generated name. A trait every one of them has tells none
    of them apart, so it is left off: a negative prompt is not news on a grid
    of SDXL workflows that all have one. A card whose traits are not known yet
    (``None``) gets no suffix and does not count towards what is shared.
    """
    known = [set(card.traits) for card in cards if card.traits is not None]
    shared = set.intersection(*known) if known else set()
    suffixes = []
    for card in cards:
        labels = (
            _trait_label(trait) for trait in card.traits or () if trait not in shared
        )
        suffixes.append("".join(f" + {label}" for label in labels if label))
    return suffixes


def _display_names(figures) -> dict[str, str]:
    """Every workflow's name, by id, with no generated name printed twice.

    A name the owner typed or a workflow file's is left alone however many
    workflows share it: renaming what somebody chose is inventing. Generated
    names that collide first say what the core does differently
    (``... + Two-Pass``, :func:`_distinguishing_traits`). **Two names that
    differ only by their stages collide**: a stage is switched on or off per
    run, so ``Text to Image`` and ``Text to Image + Upscale`` read as one
    workflow run two ways, and a second sampling pass between them is what
    actually tells them apart. Whatever still collides is numbered ``Text to Image (2)``, ``(3)``: the workflows the
    grid draws by default before the hidden ones and the one-offs, so the one
    on screen is not "(2)" of a sibling nobody sees, then in id order so a
    workflow keeps its number from one read to the next.
    """
    # ponytail: id order is stable across reads but a new workflow can shift
    # the numbers after it; store a sequence if that ever matters.
    names = {}
    generated = {}
    for figure in sorted(
        figures, key=lambda f: (f.card.hidden, f.one_off, f.workflow_id)
    ):
        card = figure.card
        name = _display_name(card, figure.models)
        names[figure.workflow_id] = name
        if not card.name and not card.file_name:
            # Grouped by the name without its stages, which end it.
            stem = name.removesuffix(_specials_suffix(card))
            generated.setdefault(stem, []).append(figure)
    renamed = {}
    for members in generated.values():
        # A lone name shares every trait it has with itself, so it gets none.
        suffixes = _distinguishing_traits([member.card for member in members])
        for member, suffix in zip(members, suffixes):
            name = names[member.workflow_id] + suffix
            names[member.workflow_id] = name
            renamed.setdefault(name, []).append(member.workflow_id)
    for name, keys in renamed.items():
        for number, key in enumerate(keys[1:], start=2):
            names[key] = f"{name} ({number})"
    return names


def _manual_model_widgets(hub, workflow_id: str) -> tuple:
    """``((widget, filename), ...)`` read off one manual workflow's document.

    Cached per version, so the grid parses each document once rather than
    once per request, a document that will not read is logged once, and the
    document itself is read only when its version is not cached.
    """
    row = hub.fetchone(
        "SELECT v.version, COALESCE(v.created_at, d.created_at) AS version_at, "
        "d.api_document IS NOT NULL AS converted "
        "FROM workflow_document d LEFT JOIN workflow_version v "
        "ON v.workflow_id = d.workflow_id AND v.version = (SELECT MAX(version) "
        "FROM workflow_version WHERE workflow_id = d.workflow_id) "
        "WHERE d.workflow_id = ?",
        (workflow_id,),
    )
    if row is None:
        return ()
    return _model_widgets_at(
        hub, workflow_id, row["version"], row["version_at"], bool(row["converted"])
    )


# Bounded, so a deleted workflow's entry ages out. Keyed on when the version
# was stored as well as its number: a workflow made from a file reuses its id
# (`hub/workflow_group_convert.py`), so a deleted one's version 1 and its
# successor's must not share an entry. And on whether a conversion is stored,
# which lands on a version after it was first read.
@functools.lru_cache(maxsize=512)
def _model_widgets_at(
    hub,
    workflow_id: str,
    version: int | None,
    version_at: str | None,
    converted: bool,
) -> tuple:
    """:func:`_manual_model_widgets` of the version *version* stored at *version_at*.

    Off the stored API conversion where there is one: it names every widget,
    where an editor file's bare ``widgets_values`` name only the loaders whose
    model is the first (#1939). It is also exactly the graph a run submits.
    """
    document = hub.fetchone(
        "SELECT document, api_document FROM workflow_document WHERE workflow_id = ?",
        (workflow_id,),
    )
    if document is None:
        return ()
    return _model_widgets_of(
        workflow_id, document["api_document"] or document["document"]
    )


def _model_widgets_of(workflow_id: str, document: str) -> tuple:
    """The models one stored *document* loads, as :func:`_manual_model_widgets`.

    In the automatic path's order (``asset_names``: widget, then lowercased
    filename), and a model two loaders spell in two cases read once, so a
    pair reads the same on a manual card as on an automatic one. LoRAs keep
    every loader: two holding one file are two slots here.
    """
    try:
        loaded = loaded_model_widgets(json.loads(document))
    except Exception as exc:
        # The reader indexes into whatever the document holds, so a malformed
        # one raises something other than a ValueError. A workflow described
        # without its models must not take the grid down.
        logger.warning(
            "Could not read the models out of manual workflow %s, which failed "
            "with %s; it is described with none: %s",
            workflow_id,
            type(exc).__name__,
            exc,
        )
        return ()
    found: dict[tuple, tuple[str, str]] = {}
    for index, (widget, filename) in enumerate(
        sorted(loaded, key=lambda pair: (pair[0], str(pair[1]).lower()))
    ):
        repeat = index if widget == "lora_name" else None
        found.setdefault((widget, str(filename).lower(), repeat), (widget, filename))
    return tuple(found.values())


def _slot_models(slots) -> list[WorkflowSlotModel]:
    return [
        WorkflowSlotModel(
            name=slot.name,
            title=slot.title,
            quant=slot.quant,
            icon=slot.icon,
            base_model=slot.base_model,
            base_model_folded=slot.base_model_folded,
            sha256=slot.sha256,
            base_model_family=slot.base_model_family,
            base_model_canonical=slot.base_model_canonical,
            mark=slot.mark,
            mark_tab=slot.mark_tab,
            mark_colors=slot.mark_colors,
            mark_icon=slot.mark_icon,
            mark_letters=slot.mark_letters,
            mark_band=slot.mark_band,
            kind=slot.kind,
            slot_label=slot.label,
            filename=slot.filename,
        )
        for slot in slots
    ]


def _entry(figure, recipe=None, names=None) -> WorkflowCard:
    """Render one workflow's figures in the shape ``workflowCard.js`` reads.

    *recipe* is its :class:`DefaultRecipe`, read on the detail route and the
    write answers only; *names* is :func:`_display_names` over the same grid,
    which keeps two generated names apart.
    """
    workflow = figure.workflow
    return WorkflowCard(
        id=workflow.workflow_id,
        name=(names or {}).get(workflow.workflow_id)
        or _display_name(figure.card, figure.models),
        type=figure.card.workflow_type,
        type_label=_TYPE_LABELS.get(figure.card.workflow_type),
        reference_inputs=figure.card.reference_inputs,
        sheet_layout=figure.card.sheet_layout,
        imported=figure.card.imported,
        manual=figure.card.manual,
        from_name=figure.card.from_name,
        draft=figure.card.draft,
        origin_category=_origin_category(figure.card),
        built_in=figure.card.built_in,
        versions=figure.card.versions,
        version=figure.card.version,
        version_at=figure.card.version_at,
        hidden=figure.card.hidden,
        models=_slot_models(figure.models),
        loras=_slot_models(figure.loras),
        specials=None if figure.card.specials is None else list(figure.card.specials),
        picture_count=figure.pictures,
        rating=figure.rating,
        rating_counts=list(figure.stars),
        covers=_covers(figure.covers),
        saved_recipe_count=figure.saved_recipes,
        defaults=_defaults_payload(recipe.values) if recipe else [],
        base_topology=workflow.base_topology,
        topologies=list(workflow.topologies),
        variant_count=len(workflow.variants),
        rank=figure.rank,
        last_used=_iso(figure.last_used),
        created_at=figure.created_at,
        changed_at=figure.changed_at,
        ghosts=figure.ghosts,
        model_ghosts=figure.model_ghosts,
        recipe_values=RecipeValues(
            **{
                kind: [
                    RecipeValue(name=name, pictures=pictures)
                    for name, pictures in values
                ]
                for kind, values in figure.recipe_values.items()
            }
        ),
        default_recipe=_recipe_payload(recipe) if recipe else None,
    )


def _origin_category(card) -> str:
    """``WorkflowCard.origin_category``: ``comfyui``, ``pictures`` or ``own``."""
    if not card.manual:
        return "pictures"
    return "comfyui" if card.origin == "pull" else "own"


def _defaults_payload(values) -> list[WorkflowDefault]:
    return [
        WorkflowDefault(
            label=default.label,
            slot_label=default.slot_label,
            input_name=default.input_name,
            value=default.value,
            provenance=default.provenance,
            exposed=default.exposed,
            name=default.name,
        )
        for default in values
    ]


def _recipe_payload(recipe: DefaultRecipe) -> DefaultRecipePayload:
    return DefaultRecipePayload(
        sampled=recipe.sampled,
        models=[
            DefaultRecipeModel(
                address=model.address,
                kind=model.kind,
                filename=model.filename,
                provenance=model.provenance,
                shelf_filename=model.shelf_filename,
            )
            for model in recipe.models
        ],
        loras=[
            DefaultRecipeLora(
                asset=lora.asset,
                filename=lora.filename,
                sha256=lora.sha256,
                strength=lora.strength,
                provenance=lora.provenance,
            )
            for lora in recipe.loras
        ],
        values=_defaults_payload(recipe.values),
        stages=dict(recipe.stages),
        stage_details=_stage_details(recipe),
    )


def _workflow_variants(hub, vault, workflow: Workflow) -> list[WorkflowVariant]:
    """The stored graphs a workflow is made of, with what each one made.

    Its variants are a subset of its topologies' recipes, so the
    topology-wide hub reads are filtered rather than re-queried per variant.
    """
    wanted = set(workflow.variants)
    # A variant a model fix swapped a PixlStash loader into is filed under the
    # swapped topology and carded under the original one (#1605). Two
    # originals can swap to one graph, so each topology is read once.
    topologies = list(workflow.topologies)
    for topology_hash in workflow.topologies:
        topologies += [
            row[0]
            for row in hub.fetchall(
                "SELECT DISTINCT swapped_topology_hash FROM workflow_loader_swap "
                "WHERE topology_hash = ?",
                (topology_hash,),
            )
            if row[0] not in topologies
        ]
    recipes, assets, forgotten = [], {}, {}
    for topology in topologies:
        recipes += [
            row
            for row in recipes_for_topology(hub, topology)
            if row["structural_hash"] in wanted
        ]
        assets.update(assets_for_topology_recipes(hub, topology))
        forgotten.update(forgotten_asset_counts(hub, topology).get(topology, {}))
    recipes.sort(key=lambda row: row["first_seen_at"] or "")
    activity = read_recipe_activity(vault, [row["structural_hash"] for row in recipes])
    shelf_files = shelf_filenames(
        hub,
        sorted(
            {
                row["normalized_filename"]
                for rows in assets.values()
                for row in rows
                if row["widget_name"] == SHELF_ID_FIELD
            }
        ),
    )
    variants = []
    for row in recipes:
        seen = activity.get(row["structural_hash"])
        variants.append(
            WorkflowVariant(
                structural_hash=row["structural_hash"],
                node_count=row["node_count"],
                first_seen_at=row["first_seen_at"],
                pictures=seen.pictures if seen else 0,
                last_used=_iso(seen.last_used) if seen else None,
                assets=_assets(assets.get(row["structural_hash"], []), shelf_files),
                forgotten_models=forgotten.get(row["structural_hash"], 0),
            )
        )
    return variants


def _require_object_info(read: tuple[dict | None, str | None], why: str) -> dict:
    """The map from :func:`_read_object_info`, or a 503 saying *why* it is needed."""
    object_info, error = read
    if object_info is None:
        raise HTTPException(
            status_code=503, detail=f"PixlStash could not ask ComfyUI {why}: {error}"
        )
    return object_info


def _changes_of(
    raw: dict | None, workflow_id: str, kind: str
) -> WorkflowChanges | None:
    """A stored set of changes, or ``None`` for none, or one that no longer
    reads (logged, naming the row): a row an older or newer build wrote must
    not stop the workflow it is on from being read."""
    if not raw:
        return None
    try:
        return WorkflowChanges.model_validate(raw)
    except ValidationError as exc:
        logger.warning(
            "Workflow %s: its stored %s changes will not read, so they are "
            "left out: %s",
            workflow_id,
            kind,
            exc,
        )
        return None


def _count_changes(raw: dict | None, workflow_id: str) -> int:
    changes = _changes_of(raw, workflow_id, WAITING)
    return changes.count() if changes is not None else 0


# Past any version a workflow could reach; keeps a path number SQLite can hold.
MAX_VERSION_NUMBER = 2**31 - 1

# Why Save is closed, as every surface prints it (rule 2 of #1846, and a
# workflow changed since the changes were made).
_NOTHING_TO_SAVE = "There is nothing to save."
_CHECKPOINT_CHANGED = (
    "This changes the checkpoint, so it can only be saved as a new workflow."
)
_CHANGED_SINCE = (
    "This workflow has changed since these changes were made, so they cannot "
    "be saved over it. Save as new keeps them."
)


def _assemble_prompt_assist(
    family: str | None, body: RunRequest, layout: bool = False
) -> dict | None:
    """The prompt assist stamp for *body*, or a 422 naming the field at fault.

    The choices are checked whatever the prompt is, so a bad choice is refused
    the same way on every graph. With *layout* (a JSON layout prompt, which
    the assist never writes into) there is no stamp and no length to check.
    """
    choices = {
        name: choice if isinstance(choice, str) else choice.model_dump()
        for name, choice in body.prompt_assist.choices.items()
    }
    try:
        stamp = prompt_assist.assemble(
            family, body.prompt_assist.context, choices, body.prompt or ""
        )
    except prompt_assist.PromptAssistError as exc:
        raise HTTPException(
            status_code=422,
            detail=[
                {
                    "loc": ["body", *exc.field.split(".")],
                    "msg": str(exc),
                    "type": "value_error",
                }
            ],
        ) from exc
    if layout:
        return None
    added = len(prompt_assist_tail(stamp) or "")
    # The tail is written only after words (`apply_prompts`), so a blank
    # prompt gains nothing to count.
    if (
        body.prompt
        and body.prompt.strip()
        and len(body.prompt) + added > MAX_PROMPT_LENGTH
    ):
        raise HTTPException(
            status_code=422,
            detail=[
                {
                    "loc": ["body", "prompt_assist"],
                    "msg": f"The prompt with its {added} added characters is over "
                    f"{MAX_PROMPT_LENGTH}.",
                    "type": "value_error",
                }
            ],
        )
    return stamp


def _prompt_assist_flags(
    asked: PromptAssistRequest | None,
    offered: dict | None,
    stamp: dict | None,
    placed: dict,
    body: RunRequest,
) -> list[dict]:
    """What a group says about the prompt assist it was asked for: facts, never
    refusals. ``prompt_assist_not_applied`` with ``why`` (``no_presets``: no
    presets file has the context; ``layout_prompt``: the prompt is a JSON
    layout, which prose would break; ``no_prompt``: the request writes no
    words to add to; ``not_settable``: the graph's prompt cannot be
    written), and
    ``prompt_assist_render_words`` per typed text holding render vocabulary.
    """
    if not asked or not asked.on:
        return []
    if placed["assist_applied"]:
        return [
            {
                "code": "prompt_assist_render_words",
                "category": part["category"],
                "words": prompt_assist.render_words(part["text"]),
            }
            for part in stamp["parts"]
            if part["id"] is None and prompt_assist.render_words(part["text"])
        ]
    if stamp is not None and not stamp["parts"]:
        return []
    if offered is None:
        why = "no_presets"
    elif prompt_assist.is_layout_prompt(body.prompt):
        why = "layout_prompt"
    elif not (body.prompt or "").strip():
        why = "no_prompt"
    else:
        why = "not_settable"
    logger.info("Prompt assist asked for and not applied: %s.", why)
    return [{"code": "prompt_assist_not_applied", "why": why}]


def create_router(server) -> APIRouter:
    """Create the workflow-library router.

    Args:
        server: The Server instance, for ``hub`` (the workflow rows) and
            ``vault`` (the pictures made with them).

    Returns:
        The configured router.
    """
    router = APIRouter(tags=["workflows"])

    _hub = functools.partial(require_hub, server)

    # Every run's ending, into this server's run log (`services/run_log.py`).
    on_run_ended(lambda outcome: run_log.ended(_hub(), outcome))

    # ── The workflows (#1623) ───────────────────────────────────────────────
    # The grid is `/workflows` itself, one entry per workflow. The payload is
    # `frontend/src/utils/workflowCard.js`'s documented card; see
    # `WorkflowCard`.

    def _counts() -> dict[str, int] | None:
        """``{structural_hash: kept pictures}``, or ``None`` with no library.

        What a workflow's base card is chosen on (its last tie-break), read
        the same way the default recipe reads it so the two agree.
        """
        if _library_uuid() is None:
            return None
        return read_variant_picture_counts(server.vault)

    def _manual_models(workflow_id: str) -> tuple:
        return _manual_model_widgets(_hub(), workflow_id)

    def _owner_object_info() -> dict | None:
        """The owner's ComfyUI ``object_info`` (cached), or ``None`` (logged).

        What a read of a workflow's defaults converts a stored editor document
        with the first time it needs its graph
        (``workflow_card_service.converted_manual_document``), which stores the
        conversion so no later read asks again.
        """
        return _read_object_info(_comfyui_url(server.auth.user), cached=True)[0]

    def _defaults(
        hub, workflow_id: str, version: int | None = None
    ) -> DefaultRecipe | None:
        """``workflow_defaults``, converting a manual editor document on first read.

        *version* reads the default recipe the workflow had at an earlier
        version of its graph: what a saved recipe made then runs under.
        """
        if version is None:
            return workflow_defaults(hub, server.vault, workflow_id, _owner_object_info)
        return workflow_defaults(
            hub, server.vault, workflow_id, _owner_object_info, version=version
        )

    def _workflow_id(workflow_id: str) -> str:
        if not _WORKFLOW_ID_RE.fullmatch(workflow_id):
            raise HTTPException(
                status_code=422,
                detail=(
                    "Invalid workflow_id: expected auto:<64 hex> or manual:<uuid hex>."
                ),
            )
        return workflow_id

    def _require_workflow(hub, workflow_id: str) -> Workflow:
        """One workflow by id, or a 404 - never a row written on a dead id."""
        workflow = find_workflow(hub, _workflow_id(workflow_id), _counts())
        if workflow is None:
            raise HTTPException(status_code=404, detail="Unknown workflow.")
        return workflow

    def _require_base(hub, workflow_id: str):
        """``(workflow, base card)``: what a one-graph gesture acts on, or a 404."""
        cards = card_index(hub)
        workflow = find_workflow(hub, _workflow_id(workflow_id), _counts(), cards)
        if workflow is None:
            raise HTTPException(status_code=404, detail="Unknown workflow.")
        card = next((c for c in cards if c.workflow_key == workflow.base_card), None)
        if card is None:
            raise HTTPException(
                status_code=404,
                detail="This workflow has no graph filed to act on.",
            )
        return workflow, card

    @router.get(
        "/workflows",
        summary="The Workflows grid",
        description=(
            "Every workflow this machine holds, one entry each, in cover-rank "
            "order. Hidden workflows and one-offs are counted rather than "
            "listed, unless the two flags ask for them."
        ),
        response_model=WorkflowCards,
    )
    def list_cards(
        request: Request,
        include_hidden: bool = Query(
            False,
            description=(
                "List hidden workflows too - the Filters panel's *Show hidden "
                "workflows*. `hidden` still counts them either way."
            ),
        ),
        include_one_offs: bool = Query(
            False,
            description=(
                "List one-offs too - *Hide one-offs* unticked. `one_offs` "
                "still counts them either way."
            ),
        ),
    ):
        server.auth.ensure_secure_when_required(request)
        grid = read_grid(
            _hub(),
            server.vault,
            include_hidden=include_hidden,
            include_one_offs=include_one_offs,
            manual_models=_manual_models,
        )
        names = _display_names(grid.figures)
        cards = [_entry(figure, names=names) for figure in grid.cards]
        _add_thumbnails(_hub(), cards)
        waiting = waiting_counts(_hub())
        vram = vram_history.card_vram(_hub(), [card.id for card in cards])
        for card in cards:
            card.vram = WorkflowVram(**vram[card.id])
            if card.id in waiting:
                card.unsaved_changes = _count_changes(waiting[card.id], card.id)
        return WorkflowCards(
            cards=cards,
            one_offs=grid.one_offs,
            hidden=grid.hidden,
            successors=workflow_id_successors(_hub()),
        )

    @router.get(
        "/workflows/{workflow_id}",
        summary="One workflow",
        description=(
            "A workflow opened: its variants, its default recipe, and the "
            "value each featured parameter starts from with where that value "
            "came from."
        ),
        response_model=WorkflowCardDetail,
        responses={404: {"description": "This machine has no such workflow."}},
    )
    def get_card(request: Request, workflow_id: str):
        server.auth.ensure_secure_when_required(request)
        return _read_detail(_hub(), _workflow_id(workflow_id))

    def _read_detail(hub, workflow_id: str) -> WorkflowCardDetail:
        """One workflow opened, for the detail route and for what a write answers.

        The whole grid for one workflow, because its rank is Bayesian: the
        prior is the library's own mean rating, which cannot be read off one
        workflow. A write answers with this so the caller sees the workflow it
        just changed rather than an echo of its own request.
        """
        grid = read_grid(hub, server.vault, manual_models=_manual_models)
        figure = grid.figure(workflow_id)
        if figure is None:
            raise HTTPException(status_code=404, detail="Unknown workflow.")
        workflow = figure.workflow
        recipe = _defaults(hub, workflow_id)
        pins = group_pins(hub, workflow_id)
        graph_models = (
            None
            if _base_model_slots(figure.models) or figure.base is None
            else _graph_base_models(hub, figure.base)
        )
        card = _entry(figure, recipe, _display_names(grid.figures))
        card.vram = WorkflowVram(
            **vram_history.card_vram(hub, [workflow_id], with_peaks=True)[workflow_id]
        )
        _add_thumbnails(hub, [card])
        card.unsaved_changes = _count_changes(
            read_changes(hub, workflow_id).get(WAITING, ({}, None))[0], workflow_id
        )
        return WorkflowCardDetail(
            card=card,
            notes=workflow.notes,
            hidden=workflow.hidden,
            variants=_workflow_variants(hub, server.vault, workflow),
            pins=None
            if pins is None
            else [
                ParameterAddress(slot_label=slot_label, input_name=input_name)
                for slot_label, input_name in pins
            ],
            graph_base_models=graph_models,
            model_fixes=[
                ModelFixRow(slot_label=label, was=was, now=now, slot_kind=kind)
                for label, was, now, kind in (
                    model_fixes(hub, workflow.base_topology)
                    if workflow.base_topology
                    else []
                )
            ],
            kind_offers=_kind_offers(hub, recipe),
        )

    def _kind_offers(hub, recipe) -> list[KindOffer]:
        """The shelf's kind suggestions (#1962) on the default recipe's loaders."""
        offers = loader_offers(
            hub,
            [
                (model.address, model.kind, model.filename)
                for model in (recipe.models if recipe else [])
            ],
        )
        return [
            KindOffer(
                address=address,
                model_id=model_id,
                file_kind=suggestion.file_kind,
                suggested_kind=suggestion.kind,
                suggested_by=suggestion.workflows,
                suggested_fields=list(suggestion.fields),
            )
            for address, (model_id, suggestion) in offers.items()
        ]

    def _apply_model_fixes(
        card,
        graph: dict,
        object_info: dict | None,
        swapped: dict[str, tuple[dict, dict]] | None = None,
        unloaded: list[dict] | None = None,
        request: Request | None = None,
    ) -> list[dict]:
        """Load each model the owner replaced on this card's graph, in place.

        Matched on the file, not the folder the graph filed it under: a fix is
        keyed the way the card key is (``normalized_filename``), and the three
        source tiers do not agree on folders. Where the loader cannot load the
        replacement, a PixlStash loader is swapped in (#1605) and the node
        added to *swapped*, which the caller records with
        :func:`_record_loader_swaps` once the graph is final. A checkpoint is
        written unlisted where, given *request* with ComfyUI on this computer,
        the pack's checkpoint loader would load it off the shelf
        (:func:`_checkpoint_off_the_shelf`), for the run to swap that loader
        in (:func:`_swap_in_shelf_loaders`). Returns the
        substitutions made. A replacement that could not be loaded leaves its
        loader naming the original and is added to *unloaded*, as
        ``{was, now, reason}``.
        """
        fixes = {
            (kind, normalized_filename(was)): now
            for _label, was, now, kind in model_fixes(_hub(), card.topology_hash)
        }
        if not fixes:
            return []
        # Fields of the kind each fix was recorded for (`model_fix_labels`):
        # a VAE holding a file of the same name as a replaced checkpoint
        # keeps it.
        done, missed = [], []
        # {node_id: (graph before, {digest widget: (widget, file)})}
        swapped = {} if swapped is None else swapped
        for kind in sorted({kind for kind, _was in fixes}):
            swaps = {
                value: fixes[(kind, normalized_filename(value))]
                for _node, cls, widget, value in iter_model_fields_api(graph)
                if model_fix_kind(cls, widget) == kind
                and (kind, normalized_filename(value)) in fixes
            }
            if not swaps:
                continue
            kind_done, kind_missed = apply_filename_swap(
                graph,
                swaps,
                object_info,
                fields=lambda cls, widget, kind=kind: (
                    model_fix_kind(cls, widget) == kind
                ),
            )
            unlisted = {
                miss["was"]: miss["now"]
                for miss in kind_missed
                if miss["reason"] == "not_on_comfyui"
            }
            if kind == FILE_CHECKPOINT and unlisted:
                # Per loader: a twin naming the same file that the pack's
                # loader cannot stand in for (an fp8 cast on a pack whose
                # loader has none) keeps it.
                held = [
                    (node_id, widget, value)
                    for node_id, _cls, widget, value in iter_model_fields_api(graph)
                    if value in unlisted
                    and _loads_off_the_shelf(
                        request, graph, node_id, widget, unlisted[value], object_info
                    )
                ]
                for node_id, widget, value in held:
                    kind_done += apply_filename_swap(
                        {node_id: graph[node_id]},
                        {value: unlisted[value]},
                        None,
                        fields=lambda _cls, field, widget=widget: field == widget,
                    )[0]
                # Still missed while any loader of this kind names the file.
                still_named = {
                    value
                    for _node, cls, widget, value in iter_model_fields_api(graph)
                    if model_fix_kind(cls, widget) == FILE_CHECKPOINT
                }
                written = {value for _node, _widget, value in held}
                kind_missed = [
                    m
                    for m in kind_missed
                    if m["was"] not in written or m["was"] in still_named
                ]
            done += kind_done
            missed += _swap_in_pixlstash_loaders(
                card, graph, kind, swaps, kind_missed, object_info, swapped
            )
        if swapped:
            # A rename on a node swapped afterwards (a Dual loader's other
            # file) names a node and field the graph no longer has: it is
            # reported as the swapped node's, from the name it renamed.
            renamed = {
                (swap["node_id"], swap["field"]): swap["was"]
                for swap in done
                if swap["node_id"] in swapped
            }
            done = [swap for swap in done if swap["node_id"] not in swapped]
            for node_id, (before, files) in swapped.items():
                for digest_widget, (widget, file) in files.items():
                    was = renamed.get(
                        (node_id, widget), before[node_id]["inputs"][widget]
                    )
                    if normalized_filename(file) != normalized_filename(was):
                        done.append(
                            {
                                "node_id": node_id,
                                "class_type": graph[node_id]["class_type"],
                                "field": digest_widget,
                                "was": was,
                                "now": file,
                                "verified": True,
                            }
                        )
        for swap in done:
            logger.info(
                "[workflows] Card %s loads %s in place of %s on node %s: the "
                "owner replaced that model.",
                card.workflow_key,
                swap["now"],
                swap["was"],
                swap["node_id"],
            )
        for miss in missed:
            logger.warning(
                "[workflows] Card %s: the owner's replacement %s for %s was not "
                "loaded (%s).",
                card.workflow_key,
                miss["now"],
                miss["was"],
                miss["reason"],
            )
        if unloaded is not None:
            unloaded.extend(missed)
        return done

    def _swap_in_pixlstash_loaders(
        card,
        graph: dict,
        kind: str,
        swaps: dict[str, str],
        missed: list[dict],
        object_info: dict | None,
        swapped: dict[str, tuple[dict, dict]],
    ) -> list[dict]:
        """Load what the rename could not through a PixlStash loader (#1605).

        A fix whose replacement ComfyUI does not list for the workflow's own
        loader (not in its model folders, or a file type that loader cannot
        read) swaps the loader node for ComfyUI-PixlStash's, which fetches the
        file by digest. Each swapped node is added to *swapped*; returns the
        misses that are still missed.
        """
        if kind not in run_service.PIXLSTASH_SWAP_LOADERS:
            # A checkpoint is loaded off the shelf later, by row
            # (`_swap_in_shelf_loaders`): nothing to try here.
            return missed
        unlisted = {m["was"] for m in missed if m["reason"] == "not_on_comfyui"}
        nodes = {
            node_id
            for node_id, cls, widget, value in iter_model_fields_api(graph)
            if model_fix_kind(cls, widget) == kind and value in unlisted
        }
        for node_id in sorted(nodes):
            plan, refusal = run_service.plan_pixlstash_swap(
                graph, node_id, kind, swaps, object_info, _shelf_digest(_hub(), kind)
            )
            if plan is None:
                logger.warning(
                    "[workflows] Card %s: node %s (%s) cannot load the owner's "
                    "replacement, and a PixlStash loader cannot stand in for it "
                    "(%s).",
                    card.workflow_key,
                    node_id,
                    graph[node_id].get("class_type"),
                    refusal,
                )
                continue
            before = deepcopy(graph)
            run_service.apply_pixlstash_swap(graph, node_id, plan)
            swapped[node_id] = (
                before,
                {
                    digest_widget: (widget, file)
                    for digest_widget, widget, file, _d in plan["fields"]
                },
            )
        # Still missed while any loader of this kind names the file: two
        # nodes may load it and only one be swapped.
        still_named = {
            value
            for _node, cls, widget, value in iter_model_fields_api(graph)
            if model_fix_kind(cls, widget) == kind
        }
        return [m for m in missed if m["was"] in still_named]

    def _record_loader_swaps(card, graph: dict, swapped: dict) -> None:
        """Card the swapped graph's pictures as the original's (#1605).

        Called with the graph as it is submitted, after every other change to
        it (a PixlStash saver run as ``SaveImage``, a repair), since the
        recorded topology has to be the one its pictures come back with.
        """
        # Every node is swapped back at once: the topology to card as is the
        # graph with none of them swapped.
        original = deepcopy(graph)
        for node_id, (before, _files) in swapped.items():
            original[node_id] = before[node_id]
        try:
            swapped_topology, swaps = loader_swaps(
                original,
                graph,
                {node_id: files for node_id, (_before, files) in swapped.items()},
            )
        except WorkflowGraphError as exc:
            logger.warning(
                "[workflows] Card %s runs with a PixlStash loader swapped in, "
                "but its graph will not reduce, so its pictures will not card "
                "as this workflow's: %s",
                card.workflow_key,
                exc,
            )
            return
        try:
            record_loader_swaps(_hub(), swapped_topology, swaps)
        except sqlite3.Error as exc:
            # The run goes ahead: only where its pictures card is at stake.
            logger.warning(
                "[workflows] Card %s: could not record its swapped PixlStash "
                "loader, so this run's pictures will card apart: %s",
                card.workflow_key,
                exc,
            )

    def _graph_base_models(hub, card) -> list[str] | None:
        """The base-model files the card's runnable graph names, in order.

        Read off the same source a run would submit (:func:`_source_graph_for`:
        the owner's edit of the graph, else the workflow file, then the best
        picture's embedded graph, then a stored instance), because that is the graph whose missing file matters. Only
        asked when the card has no name for its base model, so the grid never
        pays for it and an opened card pays once. A name the hub forgot reads
        back as :data:`~run_service.FORGOTTEN_MODEL` and is left out: it names
        nothing a person could look for. ``None`` when there is no graph to
        read, which is not the same answer as a graph that loads none.

        A PixlStash shelf loader's ``checkpoint_id`` is a shelf row id, not a
        file, so it is read as the file that row names. Where the shelf no
        longer holds that row, or holds it without a file, a picture's editor
        graph may still name the file (:func:`_editor_names_for`); failing both, the shelf's own "gone"
        / "unnamed" words stand in. A bare ``77`` reads as a model called 77.
        """
        try:
            source, _reason = _source_graph_for(card)
        except (RecursionError, WorkflowGraphError, OSError, ValueError) as exc:
            logger.warning(
                "Card %s: could not read its runnable graph for the base model "
                "it names; the Workflow tab shows none: %s",
                card.workflow_key,
                exc,
            )
            return None
        if source is None:
            return None
        loaded = [
            (widget, value)
            for widget, value in loaded_model_widgets(source.graph)
            if widget in CHECKPOINT_WIDGETS and value != run_service.FORGOTTEN_MODEL
        ]
        shelf_files = shelf_filenames(
            hub, [value for widget, value in loaded if widget == SHELF_ID_FIELD]
        )
        # Gone, or still on the shelf but naming no file: either way the
        # picture's editor graph may be the only thing left that names it.
        lost = [
            value
            for value, file in shelf_files.items()
            if not file or file == SHELF_MODEL_GONE
        ]
        if lost and source.picture_id is not None:
            shelf_files.update(_editor_names_for(source, lost))
        # Once per recorded value, before resolving: two gone ids are two
        # loaders, though both read "no longer on the shelf".
        first_widget: dict[str, str] = {}
        for widget, value in loaded:
            first_widget.setdefault(value, widget)
        return [
            shelf_files.get(value, SHELF_MODEL_GONE) or SHELF_MODEL_UNNAMED
            if widget == SHELF_ID_FIELD
            else value
            for value, widget in first_widget.items()
        ]

    def _editor_names_for(source, shelf_ids: list[str]) -> dict[str, str]:
        """``{shelf id: file}`` from the source picture's editor graph.

        A ComfyUI picture carries two graphs: the API ``prompt`` that ran,
        which the source is, and the editor ``workflow``. Where a shelf loader
        stands in the first, the same node in the second can be an ordinary
        loader that names the file, and that name outlives the shelf row.
        Paired by node id, which both graphs share; an id no editor node
        names a file for is left out.
        """
        wanted = set(shelf_ids)
        nodes = {
            node_id: value
            for node_id, _cls, widget, value in iter_model_fields_api(
                source.graph, shelf_ids_as_text=True
            )
            if widget == SHELF_ID_FIELD and value in wanted
        }
        try:
            editor = find_comfy_workflow(
                _read_embedded_metadata(server, source.picture_id)
            )
        except (HTTPException, OSError, ValueError) as exc:
            # `_read_embedded_metadata` raises only HTTPException today; the
            # other two keep this a "gone" rather than a 500 if that changes.
            logger.info(
                "Picture %s: could not read its editor graph for the file a "
                "gone shelf loader named, so it reads as gone: %s",
                source.picture_id,
                getattr(exc, "detail", exc),
            )
            return {}
        found = {}
        for node in (editor or {}).get("nodes") or []:
            if not isinstance(node, dict) or str(node.get("id")) not in nodes:
                continue
            try:
                names = [
                    value
                    for widget, value in loaded_model_widgets(
                        {"nodes": [node], "links": []}
                    )
                    if widget in CHECKPOINT_WIDGETS and widget != SHELF_ID_FIELD
                ]
            except Exception as exc:
                # The reader indexes into whatever the file holds, so a
                # malformed node raises something other than a ValueError
                # (`_manual_model_widgets` guards the same reader the same
                # way). Only this node's name is lost.
                logger.warning(
                    "Picture %s: editor node %s will not read for the file a "
                    "gone shelf loader named, so it reads as gone: %s",
                    source.picture_id,
                    node.get("id"),
                    exc,
                )
                continue
            if names:
                found[nodes[str(node["id"])]] = names[0]
        return found

    @router.get(
        "/workflows/{workflow_id}/pictures",
        summary="Pictures made with a workflow",
        description=(
            "The newest kept pictures made by any variant of one workflow, "
            "newest first. Ids only: the caller already has the thumbnail route."
        ),
        response_model=list[int],
        responses={404: {"description": "This machine has no such workflow."}},
    )
    def list_card_pictures(
        request: Request,
        workflow_id: str,
        limit: int = Query(
            6,
            ge=1,
            le=MAX_SAMPLE_PICTURES,
            description="How many ids to return, newest first.",
        ),
    ):
        server.auth.ensure_secure_when_required(request)
        hub = _hub()
        workflow = _require_workflow(hub, workflow_id)
        # A manual workflow's pictures are filed under its own id, and so are
        # the runs of an automatic one the owner saved over, beside its variants.
        live = run_filed_workflow_ids(hub)
        return read_card_picture_ids(
            server.vault, picture_keys(workflow, live), limit, live
        )

    # ── The writes (#1623) ──────────────────────────────────────────────────
    # Every one of these emits `CHANGED_WORKFLOWS` naming workflow ids, which
    # is a "look again" signal and not a workflow: the counts and covers are
    # computed per request over the whole vault, so the client re-reads
    # `GET /workflows` rather than trusting what a write carried back.

    def _announce(request: Request, ids, reason: str) -> None:
        """Tell every other tab which workflows to look at again, and why."""
        announce_changed_workflows(
            server,
            ids,
            reason,
            origin_client_id=getattr(request.state, "origin_client_id", None),
        )

    @router.patch(
        "/workflows/{workflow_id}",
        summary="Edit a workflow",
        description=(
            "Write the fields the request carries; the rest stand. A null name "
            "or notes clears it. Hiding a workflow takes it off the grid — it "
            "still opens by its own URL, and nothing about it is deleted."
        ),
        response_model=WorkflowCardDetail,
        responses={404: {"description": "This machine has no such workflow."}},
    )
    def edit_card(request: Request, workflow_id: str, payload: WorkflowCardEdit):
        server.auth.ensure_secure_when_required(request)
        hub = _hub()
        _require_workflow(hub, workflow_id)
        changes = payload.model_dump(exclude_unset=True)
        pinned = changes.pop("thumbnail_pinned", None)
        # Refused before anything is written, so a 409 leaves the whole PATCH
        # unapplied; the pin itself is written last, after the attributes.
        if pinned is not None and workflow_id not in workflow_thumbnails.thumbnails(
            hub
        ):
            raise HTTPException(
                status_code=409, detail="This workflow has no custom thumbnail."
            )
        if "exclusive" in changes:
            # A hub table of its own, not a group attribute: the VRAM
            # arbiter reads it on every run of the workflow.
            vram_history.set_exclusive(
                hub, workflow_id, bool(changes.pop("exclusive")), "owner"
            )
        if changes.pop("forget_vram_peaks", None):
            vram_history.forget_peaks(hub, workflow_id)
        if "hidden" in changes and changes["hidden"] is None:
            # The column is NOT NULL and has no "unset" state: a null there is
            # a caller meaning "not hidden", which the hub is told plainly
            # rather than left to coerce.
            changes["hidden"] = False
        set_group_attributes(
            hub,
            workflow_id,
            library_uuid=_library_uuid(),
            **changes,
        )
        if pinned is not None:
            workflow_thumbnails.set_pinned(hub, workflow_id, pinned)
        _announce(request, [workflow_id], "changed")
        return _read_detail(hub, workflow_id)

    @router.post(
        "/workflows/{workflow_id}/thumbnail",
        summary="Give a workflow a custom thumbnail",
        description=(
            "Stores the uploaded PNG, JPEG or WebP in the hub's icon store and "
            "makes it the workflow's thumbnail, pinned: its card shows it over "
            "its pictures until `PATCH` unpins it. Answers with the workflow."
        ),
        response_model=WorkflowCardDetail,
        responses={
            400: {"description": "Empty, too large, or not an image."},
            404: {"description": "This machine has no such workflow."},
        },
    )
    async def upload_thumbnail(
        request: Request, workflow_id: str, file: UploadFile = File(...)
    ):
        server.auth.ensure_secure_when_required(request)
        hub = _hub()
        workflow_id = _require_workflow(hub, workflow_id).workflow_id
        try:
            # One byte past the cap is enough for store_icon to refuse it.
            digest = store_icon(hub.path, await file.read(MAX_ICON_BYTES + 1))
        except IconRefused as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        workflow_thumbnails.set_thumbnail(hub, workflow_id, digest, pinned=True)
        logger.info("Workflow %s has custom thumbnail %s.", workflow_id, digest[:12])
        _announce(request, [workflow_id], "changed")
        return _read_detail(hub, workflow_id)

    @router.get(
        "/workflows/{workflow_id}/lora-summary",
        summary="The LoRAs of a workflow",
        description=(
            "Which LoRAs every kept picture of this workflow loaded, and which "
            "change between them: for each, how many pictures and its best "
            "pictures. `cover` names the picture on top of the workflow's "
            "cover, to say which changing LoRA it loaded."
        ),
        response_model=WorkflowLoraSummary,
        responses={404: {"description": "This machine has no such workflow."}},
    )
    def lora_summary(
        request: Request,
        workflow_id: str,
        cover: int | None = Query(
            None, ge=1, description="The picture on top of the workflow's cover."
        ),
    ):
        server.auth.ensure_secure_when_required(request)
        hub = _hub()
        workflow = _require_workflow(hub, workflow_id)
        if _library_uuid() is None:
            # No pictures to count, so nothing is shared and nothing changes.
            return WorkflowLoraSummary(workflow_id=workflow_id)
        summary = workflow_lora_summary(hub, server.vault, workflow.variants, cover)
        return WorkflowLoraSummary(workflow_id=workflow_id, **asdict(summary))

    @router.put(
        "/workflows/{workflow_id}/model-fix",
        summary="Replace a missing model in a workflow",
        description=(
            "Load another model wherever this workflow names `was` in a slot "
            "of `now`'s kind (a checkpoint, a VAE or a text encoder) - the fix "
            "for a workflow whose model is gone - or, with `now: null`, the "
            "original again, in the workflow's base graph. The workflow keeps "
            "its pictures and its settings, and a picture made with the "
            "replacement is filed in it. Answers with the workflow."
        ),
        response_model=WorkflowCardDetail,
        responses={
            404: {"description": "No such workflow, or `now` is not on the shelf."},
            409: {"description": "The workflow does not load `was` there."},
            422: {
                "description": (
                    "`now` names the same file as `was`, or is not of `slot_kind`."
                )
            },
            503: {"description": "No library is open."},
        },
    )
    def fix_model(request: Request, workflow_id: str, payload: ModelFix = Body(...)):
        server.auth.ensure_secure_when_required(request)
        hub = _hub()
        _workflow, card = _require_base(hub, workflow_id)
        if card.manual:
            # A fix re-keys the cards of a topology; a manual workflow is on
            # none. Its own graph changes by making a new one.
            raise HTTPException(
                status_code=409,
                detail=(
                    "A manual workflow's models are changed by cloning it "
                    "with other models, not replaced in place."
                ),
            )
        was, now, kind = payload.was, payload.now, payload.slot_kind
        if now is not None:
            # A shelf model of a kind a slot can take, and nothing else,
            # written as the shelf spells it: the name goes into every graph
            # this workflow submits. Its kind is the kind of slot it fixes.
            rows = hub.fetchall(
                "SELECT filename, file_kind FROM model WHERE lower(filename) = ? "
                "AND file_kind IN (?, ?, ?) ORDER BY file_kind",
                (
                    normalized_filename(now),
                    FILE_CHECKPOINT,
                    FILE_VAE,
                    FILE_TEXT_ENCODER,
                ),
            )
            if not rows:
                raise HTTPException(
                    status_code=404,
                    detail="That model is not on the model shelf.",
                )
            if kind is None and len(rows) > 1:
                # One filename on the shelf under several kinds, and the caller
                # did not say which: the kind the workflow loads `was` as. Two
                # such kinds are a guess that would fix one slot and leave the
                # other missing behind a 200, so ask, as `?replacing=` does.
                matching = [
                    r
                    for r in rows
                    if model_fix_labels(hub, card.topology_hash, was, r["file_kind"])
                ]
                if not matching:
                    # `was` may be a replacement that has gone missing too: the
                    # stored graphs name the original, so the kind the
                    # workflow loads `was` as is the one its fix recorded.
                    chained_kinds = {
                        fix_kind
                        for _label, _was, fix_now, fix_kind in model_fixes(
                            hub, card.topology_hash
                        )
                        if normalized_filename(fix_now) == normalized_filename(was)
                    }
                    matching = [r for r in rows if r["file_kind"] in chained_kinds]
                if len(matching) > 1:
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            "This workflow loads that model as a "
                            + " and a ".join(
                                _FIX_KIND_NAMES[r["file_kind"]] for r in matching
                            )
                            + "; say which kind to replace."
                        ),
                    )
                if not matching:
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            "This workflow does not load that model as a "
                            + " or a ".join(
                                _FIX_KIND_NAMES[r["file_kind"]] for r in rows
                            )
                            + "."
                        ),
                    )
                row = matching[0]
            else:
                row = next((r for r in rows if kind in (None, r["file_kind"])), None)
            if row is None:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        "That is a "
                        + " or a ".join(
                            _FIX_KIND_NAMES[k]
                            for k in sorted({r["file_kind"] for r in rows})
                        )
                        + f", not a {_FIX_KIND_NAMES[kind]}."
                    ),
                )
            now, kind = row["filename"], row["file_kind"]
        fixes = [
            fix
            for fix in model_fixes(hub, card.topology_hash)
            if kind in (None, fix[3])
        ]
        # A replacement that has gone missing too is fixed from the ORIGINAL:
        # fixes are one step on both the key side and the run side, so a
        # chain would leave the card keyed and run on the middle link.
        chained = [
            fix_was
            for _label, fix_was, fix_now, _kind in fixes
            if normalized_filename(fix_now) == normalized_filename(was)
        ]
        if now is not None and len(set(map(normalized_filename, chained))) > 1:
            # Two originals replaced by this one file in two slots: which of
            # them the owner means is a guess, and fixing one would leave the
            # other loading a missing file behind a 200. Undoing is not
            # ambiguous: every slot goes back to its own original, below.
            raise HTTPException(
                status_code=409,
                detail=(
                    "Several models were replaced by that one; replace each "
                    f"original instead ({', '.join(sorted(set(chained)))})."
                ),
            )
        if chained and now is not None:
            was = chained[0]
        was_norm = normalized_filename(was)
        # (original, the slots it is replaced in), one per fix this request
        # writes or undoes.
        targets: list[tuple[str, list[str]]] = []
        if now is not None:
            if normalized_filename(now) == was_norm:
                raise HTTPException(
                    status_code=422, detail="That is the model it already loads."
                )
            labels = model_fix_labels(hub, card.topology_hash, was, kind)
            # A slot another original is already replaced by `now` in loads
            # `now` already: nothing to do there. Writing a second fix would
            # fold two originals onto one replacement in one slot and file the
            # replacement's pictures on whichever row SQLite read last.
            loaded = {
                label: fix_was
                for label, fix_was, fix_now, _kind in fixes
                if label in labels
                and normalized_filename(fix_now) == normalized_filename(now)
                and normalized_filename(fix_was) != was_norm
            }
            if labels and set(labels) <= loaded.keys():
                logger.info(
                    "Workflow %s already loads %s where it loaded %s (replacing "
                    "%s); nothing to change.",
                    workflow_id,
                    now,
                    was,
                    ", ".join(sorted(set(loaded.values()))),
                )
                return _read_detail(hub, workflow_id)
            labels = [label for label in labels if label not in loaded]
            targets = [(was, labels)] if labels else []
        else:
            for original in sorted(set(chained)) or [was]:
                labels = [
                    label
                    for label, fix_was, _now, _kind in fixes
                    if normalized_filename(fix_was) == normalized_filename(original)
                ]
                if labels:
                    targets.append((original, labels))
        if not targets:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"This workflow does not load that model as a "
                    f"{_FIX_KIND_NAMES[kind]}."
                    if now is not None
                    else "That model was not replaced."
                ),
            )
        if _library_uuid() is None:
            # The re-key below picks its merge winner on the vault's picture
            # counts and moves the vault's saved recipes, as a mark flip does.
            raise HTTPException(
                status_code=503,
                detail="No library is open, so a workflow cannot be re-keyed.",
            )
        # The base card's own key, unless a re-key moved it: then where its
        # pictures went. Internal: the workflow keeps its id either way.
        key = card.workflow_key
        for original, labels in targets:
            moved = set_model_fix(
                hub,
                card.topology_hash,
                labels,
                original,
                now,
                read_variant_picture_counts(server.vault),
                keep_key=key,
                kind=kind or FILE_CHECKPOINT,
            )
            try:
                saved_recipe_service.rekey_recipes(server.vault, moved)
            except Exception:
                # The mark flip's reason: the cards have moved and this map is
                # the only record of where each recipe set belongs.
                logger.exception(
                    "A model fix on topology %s re-keyed its cards but could "
                    "not move the saved recipes with them; the cards moved as %r.",
                    card.topology_hash,
                    moved,
                )
                raise
            key = (moved.get(key) or [key])[0]
        _announce(request, [workflow_id], "changed")
        return _read_detail(hub, workflow_id)

    @router.put(
        "/workflows/{workflow_id}/default-lora",
        summary="Put one LoRA in or out of a workflow's default recipe",
        description=(
            "Add one of this workflow's LoRAs (`asset`, as `lora-summary` names "
            "it) to its default recipe, keep it out, or drop that edit. Every "
            "other default stands. Only a LoRA `lora-summary` gives a `sha256` "
            "can go in: that digest is how the default recipe names it. Added "
            "without a `strength`, it takes the one its pictures used most, "
            "else 1."
        ),
        response_model=WorkflowCardDetail,
        responses={
            404: {"description": "No such workflow, or no such LoRA in it."},
            409: {"description": "The model shelf cannot name that LoRA."},
            503: {"description": "No library is open."},
        },
    )
    def set_default_lora_route(
        request: Request, workflow_id: str, payload: DefaultLoraEdit = Body(...)
    ):
        server.auth.ensure_secure_when_required(request)
        hub = _hub()
        workflow = _require_workflow(hub, workflow_id)
        if _library_uuid() is None:
            raise HTTPException(status_code=503, detail="No library is open.")
        summary = workflow_lora_summary(hub, server.vault, workflow.variants)
        use = next(
            (
                use
                for use in (*summary.shared, *summary.varying)
                if use.asset == payload.asset
            ),
            None,
        )
        if payload.include is None:
            # Dropping an edit needs no shelf: the edit names its own digest,
            # so one stays removable after its file leaves the shelf.
            recipe = _defaults(hub, workflow_id)
            sha256 = next(
                (
                    lora.sha256
                    for lora in (recipe.loras if recipe else [])
                    if lora.provenance == EDITED
                    and lora.sha256
                    and (
                        lora.sha256.lower() == payload.sha256
                        if payload.sha256
                        else lora.asset == payload.asset
                    )
                ),
                None if payload.sha256 else (use.sha256 if use else None),
            )
            if sha256 is None:
                raise HTTPException(
                    status_code=404,
                    detail="This workflow's default recipe has no edit for that LoRA.",
                )
            set_default_lora(hub, workflow_id, sha256, None)
            _announce(request, [workflow_id], "changed")
            return _read_detail(hub, workflow_id)
        if use is None:
            raise HTTPException(
                status_code=404, detail="This workflow's pictures load no such LoRA."
            )
        # The summary's own resolution, the one the pile offers the button
        # by, so the two can never disagree about which LoRAs can go in.
        if use.sha256 is None:
            raise HTTPException(
                status_code=409,
                detail=(
                    "That LoRA is not on your model shelf."
                    if not use.on_shelf
                    else "Your model shelf cannot tell which LoRA file that is."
                ),
            )
        if not payload.include:
            value = LORA_OFF
        else:
            strength = payload.strength
            if strength is None:
                strength = lora_modal_strength(
                    hub, server.vault, workflow_id, payload.asset
                )
            value = _stored_value(float(1.0 if strength is None else strength))
        set_default_lora(hub, workflow_id, use.sha256, value)
        _announce(request, [workflow_id], "changed")
        return _read_detail(hub, workflow_id)

    @router.put(
        "/workflows/{workflow_id}/defaults",
        summary="Set a workflow's parameter defaults",
        description=(
            "Replace this workflow's whole set of parameter edits, each "
            "addressed `<slot_label>/<input_name>`. An empty list clears them, "
            "and its defaults then come from the pictures it has made again. "
            "The default recipe's models and LoRAs are not touched."
        ),
        response_model=WorkflowCardDetail,
        responses={404: {"description": "This machine has no such workflow."}},
    )
    def set_defaults(
        request: Request, workflow_id: str, payload: CardDefaults = Body(...)
    ):
        server.auth.ensure_secure_when_required(request)
        hub = _hub()
        _require_workflow(hub, workflow_id)
        rows = [
            (
                f"{default.slot_label}{OVERRIDE_ADDRESS_SEPARATOR}{default.input_name}",
                default,
            )
            for default in payload.defaults
        ]
        replace_parameter_defaults(
            hub,
            workflow_id,
            [(address, _stored_value(default.value)) for address, default in rows],
            {
                address: default.name.strip()
                for address, default in rows
                if default.name is not None
            },
        )
        _announce(request, [workflow_id], "changed")
        return _read_detail(hub, workflow_id)

    @router.put(
        "/workflows/{workflow_id}/pins",
        summary="Set a workflow's pinned parameters",
        description=(
            "Which parameters the Run form asks for each run; every other "
            "parameter is fixed at the workflow's value (a saved recipe or an "
            "API override still sets it). An empty list fixes everything; "
            "null forgets the choice, so the default pins apply again."
        ),
        response_model=CardPins,
        responses={404: {"description": "This machine has no such workflow."}},
    )
    def set_pins(request: Request, workflow_id: str, payload: CardPins = Body(...)):
        server.auth.ensure_secure_when_required(request)
        hub = _hub()
        _require_workflow(hub, workflow_id)
        replace_group_pins(
            hub,
            workflow_id,
            None
            if payload.pins is None
            else [
                f"{pin.slot_label}{OVERRIDE_ADDRESS_SEPARATOR}{pin.input_name}"
                for pin in payload.pins
            ],
        )
        _announce(request, [workflow_id], "changed")
        return payload

    @router.get(
        "/workflows/{workflow_id}/form-inputs",
        summary="The inputs of a workflow a parameter can be made of",
        description=(
            "Every literal input of this workflow's graph that a run can set "
            "by address, grouped by node, each with its value, what ComfyUI's "
            "object_info declares it as and, for a drop-down, its options. "
            "Left out: a wired input, text of several lines, and what "
            "PixlStash already has a control for or decides itself (the "
            "prompts, the seeds, a picture batch, a picture loader, a model or "
            "LoRA loader's file and strengths, the save node, a credential). "
            "`exposed` marks the ones that are "
            "parameters already; any other becomes one by naming its address "
            "in `PUT /workflows/{workflow_id}/defaults`, and is asked for by "
            "the Run form once `PUT /workflows/{workflow_id}/pins` names it."
        ),
        response_model=WorkflowFormInputs,
        responses={
            400: {"description": "The workflow's graph will not reduce."},
            404: {"description": "This machine has no such workflow."},
            409: {"description": "There is no graph for this workflow."},
        },
    )
    def get_form_inputs(request: Request, workflow_id: str):
        server.auth.ensure_secure_when_required(request)
        hub = _hub()
        workflow, card = _require_base(hub, workflow_id)
        # Cached, for the LoRA chain's reason: the inspector asks on every
        # workflow it selects.
        object_info, _error = _read_object_info(
            _comfyui_url(_user(request)), cached=True
        )
        graph = _card_source(
            card, workflow_id=workflow.workflow_id, object_info=object_info
        ).graph
        labels, core = _graph_labels(graph, "parameters")
        recipe = _defaults(hub, workflow.workflow_id)
        return WorkflowFormInputs(
            nodes=run_service.form_inputs(
                graph,
                labels,
                # A manual workflow's parameters are addressed by slot label
                # alone (`_manual_sample`), so its new ones are too.
                {} if workflow.workflow_id.startswith(MANUAL_PREFIX) else core,
                object_info,
                {(d.slot_label, d.input_name) for d in recipe.values}
                if recipe
                else set(),
                MAX_VALUE_LENGTH,
            )
        )

    @router.put(
        "/workflows/{workflow_id}/inputs",
        summary="Set a workflow's picture inputs",
        description=(
            "How each picture input of this workflow is filled: from the "
            "selection, from a picker, or from one fixed picture. Kept per "
            "library, because a picture is a picture in one library. A fixed "
            "input names its picture by pixel_sha or by picture_id, and one "
            "given by id is stored as that picture's content. Replaces the "
            "whole set, so read it first: every run pre-flight returns it as "
            "picture_inputs."
        ),
        response_model=CardPictureInputs,
        responses={
            400: {"description": "A pinned picture_id is not a kept picture."},
            404: {"description": "This machine has no such workflow."},
            503: {"description": "No library is open, so there is nothing to set up."},
        },
    )
    def set_picture_inputs(
        request: Request, workflow_id: str, payload: CardPictureInputs = Body(...)
    ):
        server.auth.ensure_secure_when_required(request)
        hub = _hub()
        _require_workflow(hub, workflow_id)
        library_uuid = _library_uuid()
        if not library_uuid:
            raise HTTPException(
                status_code=503,
                detail="No library is open, so a picture input cannot be set up.",
            )
        # A pin by id is stored as that picture's CONTENT, so it survives the
        # id being reused. Refused rather than stored empty when the picture is
        # not a kept one: a pin that silently names nothing is a run that later
        # asks for a picture the owner thinks they already chose.
        by_id = [entry.picture_id for entry in payload.inputs if entry.picture_id]
        kept = read_kept_picture_files(server.vault, by_id) if by_id else {}
        entries = []
        for entry in payload.inputs:
            pixel_sha = entry.pixel_sha
            if entry.mode == "fixed" and entry.picture_id is not None:
                pixel_sha = (kept.get(entry.picture_id) or (None, None))[1]
                if not pixel_sha:
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            f"Picture {entry.picture_id} is not a kept picture "
                            "of this library, so it cannot be pinned."
                        ),
                    )
            entries.append(
                entry.model_copy(update={"pixel_sha": pixel_sha, "picture_id": None})
            )
        replace_group_picture_inputs(
            hub,
            library_uuid,
            workflow_id,
            [
                (
                    f"{entry.slot_label}{OVERRIDE_ADDRESS_SEPARATOR}{entry.input_name}",
                    entry.mode,
                    entry.pixel_sha,
                )
                for entry in entries
            ],
        )
        _announce(request, [workflow_id], "changed")
        return CardPictureInputs(inputs=entries)

    # ── Running a card (v1.12 B7) ─────────────────────────────────────────
    #
    # One route, three sources and a dry run that shares its body. The refusals
    # are `services/workflow_run_service`'s codes rather than sentences: the
    # same batch mixes sources, and a panel grouping "these four are missing
    # the same model" cannot do that from prose.

    def _user(request: Request):
        return server.auth.get_user_for_request(request)

    def _library_uuid() -> str | None:
        return getattr(server.vault, "library_uuid", None)

    def _embedded_graph(
        picture_id: int, object_info: dict | None = None
    ) -> dict | None:
        """This picture's runnable graph, or ``None`` if it has none.

        A picture whose file has been moved off the disk is not a source and
        must not be an error: the resolver is walking candidates, and the best
        picture of a card being unreadable is exactly when the next tier is
        wanted. ``_load_embedded_api_prompt`` raises a 404 for a missing file
        and a 500 for an unreadable one, both of which are caught here and
        logged - the run says ``no_runnable_source`` if nothing else answers.

        ``object_info`` lets it rebuild a picture that carries only ComfyUI's
        editor graph. **A refusal returns ``None`` and does not raise**: this
        walks candidates, so "this one cannot be rebuilt" means take the next,
        exactly as "this one has no graph" does. The reasons are logged rather
        than raised for the same reason - they are about a candidate, not about
        the run.
        """
        # The `try` covers the READ and nothing else. Wrapping the refusal
        # branch in it too would make "this candidate will not rebuild" and
        # "somebody raised here by mistake" the same event, and the guarantee
        # below would hold by accident rather than by construction.
        try:
            graph, problems = _load_embedded_api_prompt(server, picture_id, object_info)
        except HTTPException as exc:
            logger.info(
                "Picture %s cannot be read for a runnable graph (%s), so the "
                "resolver moves on: %s",
                picture_id,
                exc.status_code,
                exc.detail,
            )
            return None
        if graph is None and problems:
            logger.info(
                "Picture %s carries an editor graph that will not rebuild, so "
                "the resolver moves on: %s",
                picture_id,
                "; ".join(problems),
            )
        return graph

    def _converted_document(
        card, document: dict | None, object_info: dict | None, comfyui_url
    ) -> tuple[dict | None, list[str]]:
        """*document*, with an editor graph converted to the API graph it runs as.

        For a workflow FILE, whose conversion is not stored. A manual
        workflow's document goes through ``converted_manual_document``
        instead, which stores the conversion on its version.

        A document ComfyUI's *Convert for PixlStash* already converted reads as
        that conversion and is returned as is. One that was never sent through
        it is converted here, the way a picture's editor graph is: with
        ComfyUI's ``object_info``, read (cached) from *comfyui_url* only when
        the caller had none and there is an editor graph to read. A refusal
        leaves the document as it was, so the resolver still reports
        ``ui_format``.

        Returns ``(document, problems)``: *problems* are the converter's
        sentences when it refused, so the reason can say why.
        """
        if not document or api_graph(document) is not None:
            return document, []
        if object_info is None and comfyui_url:
            object_info, _error = _read_object_info(comfyui_url, cached=True)
        if object_info is None:
            # Nothing to convert against; the failed read logged why.
            return document, []
        graph, problems = convert_ui_graph_to_api(document, object_info)
        if graph is None:
            logger.info(
                "Card %s holds an editor workflow that will not convert: %s",
                card.workflow_key,
                "; ".join(problems),
            )
            return document, problems
        return with_converted_graph(document, graph), []

    def _edited_graph_for(
        card, workflow_id: str | None = None, version: int | None = None
    ) -> tuple[dict | None, int | None]:
        """``(graph, version)`` the owner saved over the automatic workflow
        *card* is the base of.

        The workflow's highest version (``workflow_versions.edited_document``),
        or *version* of it when a saved recipe asks for the graph it was
        saved from. *workflow_id* is the workflow being run; without it, the
        one the card's first variant is in.
        ``(None, None)`` for a workflow never saved over, which is nearly
        every one, and for a card that is in such a workflow without being its
        base: a saved recipe runs on the card it was saved from, and that
        card's own graph is not the one that was edited.
        """
        hub = _hub()
        if not workflow_id or workflow_id.startswith(MANUAL_PREFIX):
            workflow_id = (
                workflow_of_variant(hub, card.variants[0]) if card.variants else None
            )
        if not workflow_id:
            return None, None
        edited, found = workflow_versions.edited_document(hub, workflow_id, version)
        if found is None:
            return None, None
        workflow = find_workflow(hub, workflow_id, _counts())
        if workflow is None or workflow.base_card != card.workflow_key:
            return None, None
        if api_graph(edited) is None:
            # Only a row written from outside this route can be one: every
            # overwrite stores a checked API graph. The version still stands,
            # so the next overwrite is made on it and replaces it.
            logger.warning(
                "Workflow %s: version %d of its graph is not an API graph, so "
                "the graph its pictures hold is used instead.",
                workflow_id,
                found,
            )
            return None, found
        return edited, found

    def _source_graph_for(
        card,
        object_info: dict | None = None,
        comfyui_url: str | None = None,
        *,
        workflow_id: str | None = None,
        version: int | None = None,
    ) -> tuple[run_service.Source | None, run_service.Reason | None]:
        """Resolve one card's runnable source, doing the reads the tiers need.

        The reads are done here and the decision in the service, so the order
        the tiers are tried in is testable without a vault: this function only
        stops early because reading the next tier costs a file or a query.

        An editor-format file or manual document is converted with
        ``object_info`` (or the map read from *comfyui_url*) before it is
        judged, so it runs without a trip through ComfyUI first.

        *workflow_id* is the workflow being run, and *version* an earlier
        version of its graph to read instead of the current one: a saved
        recipe runs on the graph it was saved from (rule 8 of #1846), however
        often the workflow has been saved over since.
        """
        if card.manual:
            # Its own row and nothing else: no file, no picture, no instance.
            # Converted, and the conversion stored, if it is an editor document
            # nothing has converted yet; ComfyUI is asked only then.
            def read_object_info() -> dict | None:
                if object_info is not None or not comfyui_url:
                    return object_info
                return _read_object_info(comfyui_url, cached=True)[0]

            earlier = (
                workflow_versions.document_of(_hub(), card.workflow_key, version)
                if version is not None
                else None
            )
            if earlier is not None:
                # An earlier version: read as stored, converted per read where
                # no conversion was kept with it, and never written back.
                converted, problems = _converted_document(
                    card, earlier, read_object_info(), None
                )
            else:
                converted, version, problems = converted_manual_document(
                    _hub(), card.workflow_key, read_object_info
                )
            # A save from ComfyUI leaves the pack's loaders in it: read as
            # the stock ones, as the default recipe's rows read it.
            source, reason = run_service.resolve_source(
                card,
                file_document=with_stock_loaders(_hub(), converted),
                file_problems=problems,
            )
            if source is not None:
                # The version read with the document, so the number the run
                # records is the graph it built.
                source.workflow_version = version
            return source, reason
        edited, edited_version = _edited_graph_for(card, workflow_id, version)
        if edited is not None:
            # What the owner saved over this workflow's graph: no file,
            # picture or instance is read, since none of them is its graph now.
            source, reason = run_service.resolve_source(
                card, edited_document=with_stock_loaders(_hub(), edited)
            )
            if source is not None:
                source.workflow_version = edited_version
            return source, reason
        file_document = None
        file_problems: list[str] = []
        if card.file_name:
            path, _source = _resolve_workflow_path(card.file_name)
            if path:
                try:
                    file_document, file_problems = _converted_document(
                        card,
                        runnable_document(path, _load_workflow_json(path)),
                        object_info,
                        comfyui_url,
                    )
                except (OSError, ValueError) as exc:
                    logger.warning(
                        "Card %s names workflow file %s, which will not load, so "
                        "the run falls back to a picture or a stored recipe: %s",
                        card.workflow_key,
                        card.file_name,
                        exc,
                    )
        picture_graph = None
        picture_id = None
        if not (file_document and api_graph(file_document)):
            for candidate in read_best_picture_ids(
                server.vault, card.variants, BEST_PICTURE_DEPTH
            ):
                graph = _embedded_graph(candidate, object_info)
                if graph:
                    picture_graph, picture_id = graph, candidate
                    break
        hub = _hub()
        instances: list[tuple[str, dict]] = []
        names: dict[str, list[tuple[str, str]]] = {}
        library_uuid = _library_uuid()
        if not file_document and not picture_graph and library_uuid:
            hashes = read_instance_hashes(
                server.vault, card.variants, BEST_SCORE, BEST_PICTURE_DEPTH
            ) or read_instance_hashes(
                server.vault, card.variants, None, BEST_PICTURE_DEPTH
            )
            instances = instance_documents(hub, library_uuid, hashes)
            names = asset_names(hub, [h for h, _ in instances])
        source, reason = run_service.resolve_source(
            card,
            file_document=file_document,
            picture_graph=picture_graph,
            picture_id=picture_id,
            instance_documents=instances,
            asset_names=names,
            file_problems=file_problems,
        )
        if source is not None:
            # A stored version that would not read: the pictures' graph runs,
            # and an overwrite made on it is still made on that version. Not
            # when an earlier *version* was asked for: the pictures' graph is
            # not that version, and a gesture on it (#1792) must not take it
            # for one (`_require_version_read`).
            source.workflow_version = edited_version if version is None else None
        return source, reason

    def _apply_addressed(graph: dict, values: list[RunValue]) -> None:
        """Write each ``(slot label, input name)`` value into the graph.

        Addressed by label because that is how a card's defaults are addressed:
        node ids are renumbered by every re-serialisation and a card's variants
        do not agree about them. A wired input is left alone - overwriting one
        drops the link - except the run's size (``size_inputs``), which
        ``set_latent_size`` cuts only when the value differs from what the wire
        carries. An input the graph does not have is not invented.
        """
        if not values:
            return
        labels, core = _graph_labels(graph, "parameters")
        wanted = {(item.slot_label, item.input_name): item.value for item in values}
        # One input can be named two ways (slot label, core address); the entry
        # later in *values* wins, as a later one of the same address does.
        order = {
            (item.slot_label, item.input_name): index
            for index, item in enumerate(values)
        }
        found = set()
        sized = size_inputs(graph)
        # A node is addressed only by a label no other node on the graph shares.
        addresses = node_addresses(labels, core)
        for node_id, node in graph.items():
            inputs = node.get("inputs") if isinstance(node, dict) else None
            if not isinstance(inputs, dict):
                continue
            addressed_as = addresses.get(str(node_id), [])
            for name in list(inputs):
                # A wired input is left alone - overwriting drops the link -
                # so it counts as not applied and is logged below. Except the
                # run's size: the one wire a run cuts on purpose.
                latent_size = (str(node_id), name) in sized
                if isinstance(inputs[name], list) and not latent_size:
                    continue
                matches = [
                    (label, name) for label in addressed_as if (label, name) in wanted
                ]
                if matches:
                    found.update(matches)
                    value = wanted[max(matches, key=order.__getitem__)]
                    if latent_size:
                        set_latent_size(graph, node, name, value)
                    else:
                        inputs[name] = value
        for slot_label, input_name in sorted(set(wanted) - found):
            # Not an error: a card's defaults are read off every variant, and a
            # stage-node address goes stale when the base topology changes
            # (#1622). Logged, because it used to vanish without a word. Also
            # what an address shared by two nodes comes to: applied to neither.
            logger.info(
                "[workflows] Parameter %s/%s matches no settable input on the "
                "run graph, or names more than one node, so it is not applied.",
                slot_label,
                input_name,
            )

    def _graph_labels(graph: dict, what: str) -> tuple[dict, dict]:
        """``(slot labels, core labels)`` of *graph*, or the 400 saying why not.

        A graph whose core strip leaves nothing (every node plumbing, a stage
        or a LoRA loader) has no core addresses, and says so in the log rather
        than refusing a run addressed by slot label, which always worked.
        """
        try:
            document = structural_document(graph)
            labels = topology_node_labels(document)
        except WorkflowGraphError as exc:
            raise HTTPException(
                status_code=400,
                detail=f"This workflow will not reduce, so its {what} cannot be addressed: {exc}",
            ) from exc
        try:
            core = core_node_labels(document, strip_loras=STRIP_LORAS_FOR_STACKS)
        except WorkflowGraphError as exc:
            logger.info(
                "[workflows] This graph has no core, so no core: address "
                "matches it: %s",
                exc,
            )
            core = {}
        return labels, core

    def _apply_models(
        hub,
        graph: dict,
        models: list[RunModel],
        object_info: dict | None,
        request: Request | None = None,
    ) -> list[dict]:
        """Load each asked-for model at its loader address; return the flags.

        Through ``apply_filename_swap``, so the file is written in ComfyUI's
        spelling. A model made for another family or modality than the one it
        replaces is flagged ``family_mismatch`` and still loaded (#1620 Q3): a
        family table not knowing a base model is no reason to refuse a run. One
        ComfyUI cannot load is flagged ``model_not_applied`` and the loader
        keeps its file, which ``judge`` then checks like any other, unless the
        run loads it off the shelf (:func:`_loads_off_the_shelf`; a checkpoint
        only given *request*): that one is written unlisted.
        """
        if not models:
            return []
        labels, core = _graph_labels(graph, "models")
        addresses = node_addresses(labels, core)
        shelf = _swap_models(hub)
        by_digest = {
            str(row["sha256"]).lower(): row["filename"]
            for row in hub.fetchall(
                "SELECT sha256, filename FROM model "
                "WHERE sha256 IS NOT NULL AND filename IS NOT NULL"
            )
        }
        base_models: dict[str, str | None] = {}
        for model in shelf.values():
            name = normalized_filename(model.filename)
            # A name two shelf models share is no answer about either.
            base_models[name] = None if name in base_models else model.base_model
        flags = []
        # A base loader given another file -> the family of that file.
        families: dict[str, str] = {}
        for model in models:
            slot_label, _, widget = model.address.rpartition(OVERRIDE_ADDRESS_SEPARATOR)
            now = model.filename or by_digest.get(str(model.sha256).lower())
            if now is None:
                # A saved recipe can outlive the model it pinned: the loader
                # keeps its file and the run goes ahead, as for any other miss.
                logger.warning(
                    "[workflows] No shelf model has sha256 %s, so %s keeps its file.",
                    model.sha256,
                    model.address,
                )
                flags.append(
                    {
                        "code": "model_not_applied",
                        "address": model.address,
                        "was": None,
                        "now": model.sha256,
                        "reason": "not_on_shelf",
                    }
                )
                continue
            # A loader two nodes share a label for is no loader to name: the file
            # would go into both, so it is flagged below and left as it is.
            node_ids = [
                node_id
                for node_id in graph
                if slot_label in addresses.get(str(node_id), ())
            ]
            loaders = [
                node_id
                for node_id in node_ids
                if isinstance(graph[node_id], dict)
                and isinstance(graph[node_id].get("inputs"), dict)
                and isinstance(graph[node_id]["inputs"].get(widget), str)
            ]
            if not loaders:
                logger.info(
                    "[workflows] Model address %s matches no loader on the run "
                    "graph, so %s is not loaded.",
                    model.address,
                    now,
                )
                flags.append(
                    {
                        "code": "model_not_applied",
                        "address": model.address,
                        "was": None,
                        "now": now,
                        "reason": "no_loader",
                    }
                )
            for node_id in loaders:
                was = graph[node_id]["inputs"][widget]
                if normalized_filename(was) == normalized_filename(now):
                    continue

                # Only this loader: another naming the same file (a refiner, a
                # stage's) is another address.
                def swap(info, widget=widget):
                    return apply_filename_swap(
                        {node_id: graph[node_id]},
                        {was: now},
                        info,
                        fields=lambda _cls, field: field == widget,
                    )

                done, missed = swap(object_info)
                unlisted = [m["reason"] for m in missed] == ["not_on_comfyui"]
                if unlisted and _loads_off_the_shelf(
                    request, graph, node_id, widget, now, object_info
                ):
                    # Written unlisted: the run loads it off the shelf.
                    done, missed = swap(None)
                for entry in missed:
                    logger.warning(
                        "[workflows] %s cannot be loaded at %s (%s), so the "
                        "loader keeps %s.",
                        now,
                        model.address,
                        entry["reason"],
                        was,
                    )
                    flags.append(
                        {
                            "code": "model_not_applied",
                            "address": model.address,
                            "was": was,
                            "now": now,
                            "reason": entry["reason"],
                        }
                    )
                for entry in done:
                    was_base = base_models.get(normalized_filename(entry["was"]))
                    now_base = base_models.get(normalized_filename(entry["now"]))
                    if families_clash(was_base, now_base):
                        logger.info(
                            "[workflows] %s (%s) is loaded in place of %s (%s): "
                            "another family, flagged and run.",
                            entry["now"],
                            now_base,
                            entry["was"],
                            was_base,
                        )
                        flags.append(
                            {
                                "code": "family_mismatch",
                                "address": model.address,
                                "was": entry["was"],
                                "now": entry["now"],
                                "was_base_model": was_base,
                                "now_base_model": now_base,
                            }
                        )
                    if slot_kind(widget) not in BASE_MODEL_KINDS:
                        continue
                    family = family_of(now_base)
                    if family:
                        families[str(node_id)] = family
                    else:
                        logger.info(
                            "[workflows] %s has no known base model family "
                            "(%r), so a text encoder feeding node %s keeps "
                            "its type.",
                            entry["now"],
                            now_base,
                            node_id,
                        )
        # As a clone does: a base model of another family loads nothing its
        # text encoder encoded for the old one (the sampler refuses it).
        for row in retype_text_encoders(graph, families, object_info):
            logger.info(
                "[workflows] The text encoder on node %s loads as %r, not %r, "
                "for the model now picked at its sampler.",
                row["node_id"],
                row["now"],
                row["was"],
            )
        return flags

    def _swapped_to_digest_loader(
        graph: dict,
        item: RunLora,
        adapter: dict,
        object_info: dict | None,
        swaps: list[dict] | None = None,
    ) -> bool:
        """Load *item*'s LoRA through the ComfyUI-PixlStash loader, if one can.

        The fallback for a filename slot this ComfyUI cannot fill with the
        shelf LoRA (its file is not there): the node becomes
        ``PixlStashAdapterLoader``, keyed by the adapter's digest, and keeps its
        wiring. False, with the graph untouched, where the pack is not
        installed or the node is not a core single-slot loader.
        """
        if not object_info or PIXLSTASH_ADAPTER_LOADER not in object_info:
            return False
        node = graph.get(item.node_id) or {}
        was = {
            "node_id": item.node_id,
            "class_type": node.get("class_type"),
            "file": str((node.get("inputs") or {}).get(item.field) or ""),
            "sha256": adapter["sha256"],
        }
        try:
            swap_to_adapter_loader(graph, item.node_id, adapter["sha256"], object_info)
        except LookupError as exc:
            logger.info(
                "LoRA loader %s cannot take %s through %s: %s",
                item.node_id,
                adapter["sha256"],
                PIXLSTASH_ADAPTER_LOADER,
                exc,
            )
            return False
        logger.info(
            "LoRA %s is not on this ComfyUI, so loader %s now loads it by its "
            "hash through %s.",
            adapter["sha256"],
            item.node_id,
            PIXLSTASH_ADAPTER_LOADER,
        )
        if swaps is not None:
            swaps.append(was)
        return True

    def _lora_missing(adapter: dict) -> run_service.Reason:
        """The shelf LoRA *adapter* as a model the ComfyUI asked lacks, or one
        still being sent to it."""
        file = (adapter.get("filenames") or [""])[-1]
        # The shelf's own LoRA, by digest.
        model = {"file": file, "folder": "loras", "on_shelf": True}
        if comfy_cloud.is_cloud(_comfyui_url(server.auth.get_user())):
            live = comfy_cloud_uploads.running_upload(file)
            if live is not None:
                return run_service.Reason(
                    run_service.MODELS_DOWNLOADING,
                    {
                        "models": [
                            {**model, "percent": live["percent"], "uploading": True}
                        ]
                    },
                )
            # The very file picked, whatever else the shelf has of its name.
            refusal = comfy_cloud_uploads.why_not(_hub(), adapter["sha256"])
            if refusal is None:
                model["upload_sha256"] = adapter["sha256"]
            else:
                model["upload_refused"] = refusal
        return run_service.Reason(run_service.MISSING_MODELS, {"models": [model]})

    def _apply_loras(
        graph: dict,
        loras: list[RunLora],
        object_info: dict | None,
        swaps: list[dict] | None = None,
        *,
        by_name: bool = False,
    ) -> list[run_service.Reason]:
        """Fill each named slot with its shelf adapter, then its strengths.

        Each entry is applied to its own slot alone rather than to every slot
        the graph has, which is the whole difference between this and the
        shipped ``adapter_sha256``: a stacker's three slots are three LoRAs.

        Returns the reasons that stop this card, empty when every slot was
        written. **Naming a slot the graph does not have is still a 400**, and
        that split is the module's rule: a request that cannot be interpreted
        against this card is a request error, while a card that will not run is
        a reason code.

        *by_name* is an extract's: the graph is stored, not run, so with no
        ``object_info`` a filename slot takes the shelf's name for the file
        (``apply_adapter``) rather than being refused.
        """
        hub = getattr(server, "hub", None)
        targets = {
            (str(t.get("node_id")), str(t.get("field"))): t
            for t in detect_lora_targets(graph)
        }
        for item in loras:
            target = targets.get((item.node_id, item.field))
            if target is None:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"This workflow has no LoRA slot {item.field} on node "
                        f"{item.node_id}."
                    ),
                )
            adapter = _shelf_adapter(hub, item.sha256)
            unlisted = object_info is None and target.get("by") != "digest"
            if unlisted and by_name and not adapter["filenames"]:
                # An extract asks no ComfyUI, so starting one would not help:
                # the shelf has no name to write for the file.
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "The model shelf has no file name for this LoRA, so "
                        f"PixlStash cannot write it into LoRA slot {item.field} "
                        f"on node {item.node_id}. Choose another LoRA in the "
                        "recipe, or remove it."
                    ),
                )
            if unlisted and not by_name:
                # A filename slot is resolved against what THIS ComfyUI lists,
                # and with no `object_info` there is no list. Refused rather
                # than skipped: the caller asked for LoRA X and consented to
                # running uninspected, not to running with whatever LoRA the
                # stored graph happened to name. A digest slot needs no list -
                # that node resolves the file itself - so it falls through.
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "PixlStash could not reach ComfyUI, so it cannot tell "
                        f"which file to write into LoRA slot {item.field} on "
                        f"node {item.node_id}. Start ComfyUI, or run without "
                        "the LoRA."
                    ),
                )
            try:
                apply_adapter(graph, [target], adapter, object_info)
            except LookupError as exc:
                # The adapter is on the shelf and not on this ComfyUI. Where
                # ComfyUI-PixlStash is installed, the loader is swapped to its
                # digest loader, which resolves the LoRA by hash and fetches it,
                # so the LoRA asked for is loaded rather than refused.
                if not _swapped_to_digest_loader(
                    graph, item, adapter, object_info, swaps
                ):
                    # The same fact as any other model the graph names and it
                    # must not be a different kind of answer: a dry run that
                    # 400s instead of reporting `missing_models` is not a dry
                    # run.
                    logger.info(
                        "LoRA %s cannot be placed in slot %s %s: %s",
                        item.sha256,
                        item.node_id,
                        item.field,
                        exc,
                    )
                    return [_lora_missing(adapter)]
            inputs = (graph.get(item.node_id) or {}).get("inputs")
            if not isinstance(inputs, dict):
                continue
            # ``strength`` is the model-only loaders' single widget, so a model
            # strength fills it when the two-widget spelling is absent rather
            # than being silently dropped. A numbered slot (a stacker's
            # `lora_name_2`, the multi-adapter loader's `adapter_sha256_2`)
            # has its own widgets, numbered the same.
            row = re.search(r"_\d+$", item.field)
            suffix = row.group(0) if row else ""
            clip = f"strength_clip{suffix}"
            clip_strength = item.strength_clip
            if clip_strength is None and inputs.get(clip) == inputs.get(
                f"strength_model{suffix}"
            ):
                # One number for both stays one; two set apart were meant so.
                clip_strength = item.strength_model
            if item.strength_model is not None:
                for name in (f"strength_model{suffix}", f"strength{suffix}"):
                    if name in inputs and not isinstance(inputs[name], list):
                        inputs[name] = item.strength_model
                        break
            if clip_strength is not None and not isinstance(inputs.get(clip), list):
                if clip in inputs:
                    inputs[clip] = clip_strength
        return []

    def _add_loras(
        graph: dict,
        loras: list[RunAddedLora],
        object_info: dict | None,
        allow_unchecked: bool,
        swaps: list[dict] | None = None,
        *,
        on_cloud: bool = False,
    ) -> list[run_service.Reason]:
        """Splice a loader per LoRA into *graph*, after the model source.

        A LoRA the graph already loads gets its strengths set on that loader
        instead of a second copy. Each new loader goes in after the previous
        one, so they stack in the order given. Returns the reasons that stop
        this card: ``lora_not_insertable`` with the splice's own sentence,
        which says why (no model source to splice after, or the LoRA is not on
        this ComfyUI and ComfyUI-PixlStash is not there to fetch it).
        """
        if object_info is None:
            # The splice is typed by ComfyUI (#1376): without its node list an
            # input reading the model could be missed, and that branch would
            # run without the LoRA. `judge` already refuses an uninspected
            # graph as `comfyui_unreachable`; a caller that consented to run
            # unchecked asked for the LoRA, not for a run without it.
            if not allow_unchecked:
                return []
            raise HTTPException(
                status_code=400,
                detail=(
                    "PixlStash could not reach ComfyUI, so it cannot tell where "
                    "to add the LoRA. Start ComfyUI, or run without it."
                ),
            )
        hub = getattr(server, "hub", None)
        shelf_index = adapter_digest_index(hub)
        # Every LoRA answers for itself: one that cannot be added does not
        # hide the next, so the owner sees them all rather than one per retry.
        refused: list[run_service.Reason] = []
        for item in loras:
            sha256 = item.sha256.strip().lower()
            adapter = _shelf_adapter(hub, sha256)
            slots = detect_lora_targets(graph)
            digests = _slot_digests(slots, shelf_index) if slots else {}
            present = [
                slot
                for slot in slots
                if digests.get((str(slot["node_id"]), str(slot["field"]))) == sha256
            ]
            if present:
                found = _apply_loras(
                    graph,
                    [
                        RunLora(
                            node_id=str(slot["node_id"]),
                            field=str(slot["field"]),
                            sha256=sha256,
                            strength_model=item.strength_model,
                            strength_clip=item.strength_clip,
                        )
                        for slot in present
                    ],
                    object_info,
                    swaps,
                )
                refused += found
                continue
            try:
                plan = plan_lora_insertion(graph, object_info)
                loader = insert_adapter(graph, plan, adapter, object_info)
            except AdapterNotThere as exc:
                if not on_cloud:
                    logger.info(
                        "LoRA %s cannot be added to this workflow: %s", sha256, exc
                    )
                    refused.append(
                        run_service.Reason(
                            run_service.LORA_NOT_INSERTABLE, {"detail": str(exc)}
                        )
                    )
                    continue
                # Not "install the nodes", which Comfy Cloud does not take: a
                # missing model, which can be sent there.
                logger.info("LoRA %s is not on Comfy Cloud: %s", sha256, exc)
                refused.append(_lora_missing(adapter))
                continue
            except LookupError as exc:
                logger.info("LoRA %s cannot be added to this workflow: %s", sha256, exc)
                refused.append(
                    run_service.Reason(
                        run_service.LORA_NOT_INSERTABLE, {"detail": str(exc)}
                    )
                )
                continue
            # One loader after every copy of the model, each at the strengths.
            for added in (loader, *loader["also"]):
                inputs = (graph.get(added["node_id"]) or {}).get("inputs") or {}
                if item.strength_model is not None:
                    for name in ("strength_model", "strength"):
                        if name in inputs:
                            inputs[name] = item.strength_model
                            break
                clip_strength = item.strength_clip
                if clip_strength is None:
                    clip_strength = item.strength_model
                if clip_strength is not None and "strength_clip" in inputs:
                    inputs["strength_clip"] = clip_strength
        return refused

    def _leave_out_character_loras(
        graph: dict,
        recipe: DefaultRecipe,
        body: RunRequest,
        object_info: dict | None,
        shelf_index,
    ) -> None:
        """Bypass the loaders of *graph* still holding a person's LoRA.

        A workflow run by itself is nobody's portrait: which person a picture
        is of belongs to a recipe, or to the LoRA this run adds
        (``add_loras``). A slot the request names itself (``loras``,
        ``skip_loras``) is the owner's and is left to them, and so is the
        loader of a LoRA this run adds: ``_add_loras`` sets its strengths where
        it is, rather than a splice the graph may refuse. Best effort, like
        the default recipe's other bypasses: a loader that cannot be taken out
        keeps its LoRA and the run goes ahead.
        """
        added = {item.sha256.strip().lower() for item in body.add_loras}
        left_out = recipe.character_loras - added
        if not left_out:
            return
        asked = {item.node_id for item in [*body.loras, *body.skip_loras]}
        digests = _slot_digests(
            live_lora_targets(graph, object_info),
            shelf_index or adapter_digest_index(_hub()),
        )
        slots = [
            slot
            for slot, digest in digests.items()
            if digest in left_out and slot[0] not in asked
        ]
        skipped, left_in, _found = run_service.skip_requested_loras(
            graph, slots, object_info
        )
        for entry in skipped:
            logger.info(
                "[workflows] Workflow %s runs without the character LoRA in "
                "node %s: who a picture is of is a recipe's, not the workflow's.",
                recipe.workflow_id,
                entry.get("node_id"),
            )
        # A digest row beside another LoRA (the multi-adapter loader) is not
        # the whole node: the row is emptied, as a save empties it.
        rows = [
            (node_id, slot_field)
            for node_id, slot_field in slots
            if LORA_DIGEST_FIELD_RE.match(slot_field)
            and isinstance(
                ((graph.get(node_id) or {}).get("inputs") or {}).get(slot_field), str
            )
            and graph[node_id]["inputs"][slot_field]
        ]
        emptied = (
            run_service.take_out_person_loras(graph, rows, object_info)[0]
            if rows
            else []
        )
        done = {(entry["node_id"], entry["field"]) for entry in emptied}
        for entry in emptied:
            logger.info(
                "[workflows] Workflow %s runs without the character LoRA in "
                "row %s of node %s.",
                recipe.workflow_id,
                entry["field"],
                entry["node_id"],
            )
        for reason in left_in:
            held = reason.as_dict()
            if (str(held.get("node_id")), str(held.get("field"))) in done:
                continue
            logger.info(
                "[workflows] Workflow %s keeps a character LoRA that cannot be "
                "bypassed: %s",
                recipe.workflow_id,
                held,
            )

    def _lora_people(graph: dict, object_info: dict | None) -> list[int]:
        """The people the LoRAs *graph* loads are attached to, in id order.

        Read off the graph as it is submitted, so it answers the same for a
        LoRA a recipe placed, one the Run popup added and one the workflow
        kept. A loader at model strength zero loads nobody, and neither does
        one no output reads, where ComfyUI said which those are.
        """
        slots = [
            slot
            for slot in live_lora_targets(graph, object_info)
            if (slot.get("strengths") or {}).get("model") != 0
        ]
        if not slots:
            return []
        digests = _slot_digests(slots, adapter_digest_index(_hub())).values()
        return sorted(lora_people(server.vault, digests))

    def _card_inputs(
        hub,
        workflow_id: str | None,
        graph: dict,
        addressed: bool,
        bindings: list | None = None,
        object_info: dict | None = None,
        version: int | None = None,
    ) -> list[CardInput]:
        """The picture inputs in *graph*, with the workflow's stored setup over them.

        *version* is the earlier version *graph* is of, ``None`` for the
        current one: the setup is addressed on that one.

        A graph that will not reduce has nothing addressable in it. That is a
        400 only when the request ADDRESSED an input (``_apply_addressed``'s
        rule and wording); otherwise the graph runs exactly as it did before
        picture inputs were filled, rather than a runnable one starting to
        refuse over a question nobody asked.
        """
        library_uuid = _library_uuid()
        stored = (
            group_picture_inputs(hub, library_uuid, workflow_id)
            if library_uuid and workflow_id
            else []
        )
        if stored and version is not None:
            by_address = {f"{r['slot_label']}/{r['input_name']}": r for r in stored}
            stored = [
                {**row, "slot_label": label, "input_name": name}
                for (label, _, name), row in (
                    (address.rpartition("/"), row)
                    for address, row in followed(
                        by_address, addresses_at(hub, workflow_id, version)[1]
                    ).items()
                )
            ]
        try:
            inputs = card_input_modes(
                graph,
                _on_graph_labels(graph, stored),
                live_node_ids(graph, object_info) if object_info else None,
            )
        except WorkflowGraphError as exc:
            if addressed:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "This workflow will not reduce, so its picture inputs "
                        f"cannot be addressed: {exc}"
                    ),
                ) from exc
            logger.info(
                "Workflow %s's graph will not reduce, so its picture inputs are "
                "left as the graph has them: %s",
                workflow_id,
                exc,
            )
            return []
        if bindings is None:
            return inputs
        # A file the old import dialog stored says which inputs a run fills,
        # and `[]` is one that took no picture at all: detection must not opt
        # an input back in that the owner opted out of (`workflow_bindings`).
        # An input left out here is not addressable and runs as authored.
        bound = {
            workflow_bindings.target_node(graph, binding.get("path"))
            for binding in bindings
            if isinstance(binding, dict)
            and binding.get("role") == workflow_bindings.IMAGE
        }
        return [item for item in inputs if bound.intersection(item.node_ids)]

    def _on_graph_labels(graph: dict, stored: list[dict]) -> list[dict]:
        """*stored* with each ``core:`` address put as the graph's own slot label.

        A workflow's setup may address an input by its core address, which
        every topology of the workflow shares (the conversion writes those);
        :func:`card_input_modes` reads slot labels. A graph with no core, or
        a core address it has no node for, leaves the row as it is, which
        then reads as an input the graph has lost.
        """
        if not any(row["slot_label"].startswith(CORE_ADDRESS_PREFIX) for row in stored):
            return stored
        try:
            labels, core = _graph_labels(graph, "picture inputs")
        except HTTPException as exc:
            logger.info(
                "Picture-input addresses left as stored, the graph will not reduce: %s",
                exc.detail,
            )
            return stored
        by_core = {
            CORE_ADDRESS_PREFIX + label: labels[node_id]
            for node_id, label in core.items()
            if node_id in labels
        }
        return [
            {**row, "slot_label": by_core.get(row["slot_label"], row["slot_label"])}
            for row in stored
        ]

    def _picture_feeds(
        graph: dict,
        item: CardInput,
        targets: list[dict],
        picture_id: int,
        more: list[int],
        composed: list[RunComposition],
        aspect: CanvasAspect | None,
        object_info: dict | None,
    ) -> list[Feed]:
        """The feeds a requested picture's input takes beyond its own picture.

        The fanned pictures come first, on the graph as the input has it, so the
        canvas crop and the collage are inserted after and the clones do not copy
        them. Then *aspect* centre-crops every loader's picture (picture 1), and
        *composed* builds the collage on that crop, its pictures fed as clones are.
        The collage is picture 1 from then on: what read the picture reads it.
        Drawn into the place's own picture, the model follows its boxes' sizes;
        as a separate reference, people came out 1.4-1.8x their boxes.

        Refused as a 400 when the input cannot take them all, or when the
        picture's size is not known to crop or lay it out.
        """
        by_id = item.class_type == PIXLSTASH_PICTURE_LOADER
        # Read before the clones are wired, so a refusal for the size leaves the
        # graph as it was.
        size = None
        if aspect is not None or composed:
            size = read_picture_shapes(server.vault, [picture_id]).get(picture_id)
            if size is None:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"{item.title}: the picture's size is not known yet, so it "
                        "cannot be cropped to the canvas or laid out as a collage."
                    ),
                )
        try:
            fanned = fan_out_picture_input(
                graph,
                list(zip(item.node_ids, targets)),
                more,
                object_info,
            )
        except FanOutError as exc:
            raise HTTPException(status_code=400, detail=f"{item.title}: {exc}") from exc
        feeds = [
            Feed(picture.targets, picture.picture_id, by_id=by_id) for picture in fanned
        ]
        base = item.node_ids[0]
        crops: dict[str, str] = {}
        if aspect is not None:
            box = aspect_crop(size, aspect)
            for node_id in item.node_ids:
                crops[node_id] = unused_id(
                    f"{node_id}_canvas", set(graph) | set(crops.values())
                )
                insert_crop(graph, node_id, box, crops[node_id])
            base = crops[item.node_ids[0]]
            size = box[:2]
        if composed:
            before = set(graph)
            collage_id = unused_id("composition", before)
            try:
                fed = build_collage(
                    graph,
                    base=(base, 0),
                    loader_id=item.node_ids[0],
                    target=targets[0],
                    pictures=[(c.picture_id, c.box) for c in composed],
                    size=size,
                    collage_id=collage_id,
                )
            except FanOutError as exc:
                raise HTTPException(
                    status_code=400, detail=f"{item.title}: {exc}"
                ) from exc
            made = set(graph) - before
            for node_id in item.node_ids:
                read_instead(graph, crops.get(node_id, node_id), collage_id, made)
            feeds.extend(
                Feed([target], composed_id, by_id=by_id) for composed_id, target in fed
            )
        return feeds

    def _fill_inputs(
        graph: dict,
        card_inputs: list[CardInput],
        requested: dict[tuple[str, str], int | None],
        selection: list[int],
        preflight: dict,
        made_from: dict[tuple[str, str], int] | None = None,
        more_requested: dict[tuple[str, str], list[int]] | None = None,
        object_info: dict | None = None,
        composition_requested: dict[tuple[str, str], list[RunComposition]]
        | None = None,
        aspect: CanvasAspect | None = None,
    ) -> tuple[list[RunPictureInput], list[Feed], list[run_service.Reason]]:
        """Answer every picture input, and refuse the ones nothing answers.

        Run AFTER ``judge``, on the graph ``judge`` saw, because an open input
        is only a refusal when the file the graph already names is not on this
        ComfyUI - and that is the pre-flight's ``missing_input_images``, which
        ``judge`` itself never reads. A loader naming a mask or a reference
        the owner keeps in ComfyUI's input folder runs as it always did.

        A request's ``more_picture_ids`` for an input are cloned into *graph*
        here, after its own feed, so they are fed and checked like it. Its
        ``composition`` is built here too, and *aspect* crops its picture 1 (a
        picture request only: a selection or a graph's own file has no one
        picture to crop).

        Returns:
            ``(described, feeds, reasons)``: every input as the response shows
            it, where each filled one goes, and ``picture_input_unfilled``
            naming the open ones, if any.
        """
        more_requested = more_requested or {}
        composition_requested = composition_requested or {}
        # Each input's capacity and prompt tag are read off the card as it
        # stands, before any input's clones, crop or collage is wired into it: a
        # crop between a loader and its MiniMax conditioner would hide the link
        # the tag is read from.
        capacity = {
            (item.slot_label, item.input_name): fan_out_capacity(
                graph, list(item.node_ids), object_info
            )
            for item in card_inputs
        }
        tags = {
            (item.slot_label, item.input_name): picture_tag(graph, list(item.node_ids))
            for item in card_inputs
        }
        box_lines = reads_box_lines(graph)
        pinned = read_oldest_kept_by_pixel_sha(
            server.vault,
            sorted(
                {i.pixel_sha for i in card_inputs if i.mode == "fixed" and i.pixel_sha}
            ),
        )
        fills = resolve_fills(
            card_inputs, requested, pinned, bool(selection), made_from
        )
        missing = {
            str(item.get("node_id"))
            for item in preflight.get("missing_input_images") or []
            if item
        }
        described: list[RunPictureInput] = []
        feeds: list[Feed] = []
        unfilled: list[dict] = []
        for fill in fills:
            item = fill.input
            how = fill.how
            if how is not None:
                targets = [
                    workflow_bindings.picture_target(graph, node_id, item.class_type)
                    for node_id in item.node_ids
                ]
                if all(targets):
                    by_id = item.class_type == PIXLSTASH_PICTURE_LOADER
                    feeds.append(Feed(targets, fill.picture_id, by_id=by_id))
                    key = (item.slot_label, item.input_name)
                    more = more_requested.get(key) or []
                    composed = composition_requested.get(key) or []
                    # Fans out from the requested picture only; a selection or a
                    # graph's own file has no one picture to clone or crop.
                    if how == "request" and (more or composed or aspect):
                        feeds.extend(
                            _picture_feeds(
                                graph,
                                item,
                                targets,
                                fill.picture_id,
                                more,
                                composed,
                                aspect,
                                object_info,
                            )
                        )
                    elif more or composed or aspect:
                        raise HTTPException(
                            status_code=400,
                            detail=(
                                f"{item.title} is not filled by a picture "
                                "request, so more pictures, a composition and a "
                                "canvas aspect cannot be built from it."
                            ),
                        )
                else:
                    # A loader PixlStash cannot hand an uploaded file to. Named
                    # rather than filled somewhere else, which would be a run
                    # that never read the picture it was given.
                    how = None
            elif not (item.mode == "fixed" and item.pixel_sha) and (
                # A PixlStash picture loader's ids are frozen from wherever
                # the graph was made, and empty it picks pictures by its own
                # sort (#1521): run as is only on ids that are this library's.
                _holds_own_pictures(graph, item.node_ids)
                if item.class_type == PIXLSTASH_PICTURE_LOADER
                else all(
                    _graph_names_a_live_file(graph, node_id, item.input_name, missing)
                    for node_id in item.node_ids
                )
            ):
                # Never for a pin whose picture has gone: the owner chose a
                # picture for this input, and quietly running the file the
                # graph was authored with instead is a run that read neither.
                # It is an empty slot, and says so (decision 7).
                how = "graph"
            if how is None:
                # `title` beside the address: a slot label is a topology hash,
                # and a refusal a person reads has to name the input they see.
                unfilled.append(
                    {
                        "slot_label": item.slot_label,
                        "input_name": item.input_name,
                        "title": item.title,
                    }
                )
            pin_gone = bool(
                item.mode == "fixed" and item.pixel_sha and item.pixel_sha not in pinned
            )
            described.append(
                RunPictureInput(
                    slot_label=item.slot_label,
                    input_name=item.input_name,
                    title=item.title,
                    mode=item.mode,
                    pixel_sha=item.pixel_sha,
                    picture_id=(
                        fill.picture_id
                        if fill.picture_id is not None
                        else pinned.get(item.pixel_sha)
                        if item.mode == "fixed"
                        else None
                    ),
                    picture_missing=pin_gone,
                    fill=how,
                    more_pictures=capacity[(item.slot_label, item.input_name)],
                    picture_tag=tags[(item.slot_label, item.input_name)],
                    box_lines=box_lines,
                )
            )
        reasons = (
            [
                run_service.Reason(
                    run_service.PICTURE_INPUT_UNFILLED, {"inputs": unfilled}
                )
            ]
            if unfilled
            else []
        )
        return described, feeds, reasons

    def _made_from(
        picture_id: int, object_info: dict | None
    ) -> dict[tuple[str, str], int]:
        """The kept picture each input loaded when *picture_id* was made.

        Read off the picture's OWN graph, by the addresses a card uses, so an
        entry no input of the running card has is simply never asked for. A
        run names every picture it uploads by its content (`_upload_files`),
        so a loader still holding such a name says what it read, and the
        oldest kept picture with that content is the one a pin would resolve
        to. A PixlStash picture loader holding one id that says it is this
        library's read that picture (`own_picture_ids`, #1912). Nothing
        else is certain - a file the owner put in ComfyUI's input folder, an
        upload made before the picture was hashed, the ids of a picture
        loader that names no library or another one, a wired input, a picture
        since binned or whose file has gone - and those inputs are absent, to
        be filled as on any other run.

        Matched by address and nothing else. A loader's label comes from
        what feeds it, which is nothing, so a lone input keeps its address on
        every topology of the workflow; loaders told apart by what they feed
        (`picture_input_labels`) can lose theirs on another topology, and are
        then not guessed between.
        """
        graph = _embedded_graph(picture_id, object_info)
        if not graph:
            return {}
        try:
            own = card_input_modes(graph, [])
        except WorkflowGraphError as exc:
            logger.info(
                "Picture %s's own graph will not reduce, so a replay of it "
                "cannot say what it was made from: %s",
                picture_id,
                exc,
            )
            return {}
        loaded: dict[tuple[str, str], str] = {}
        by_id: dict[tuple[str, str], int] = {}
        library = _library_uuid()
        for item in own:
            # One name across the loaders sharing the address, or none: a
            # link is a list, and two different names are not one answer.
            values = [
                ((graph.get(node_id) or {}).get("inputs") or {}).get(item.input_name)
                for node_id in item.node_ids
            ]
            named = (
                _UPLOAD_NAME_RE.fullmatch(values[0])
                if isinstance(values[0], str) and values.count(values[0]) == len(values)
                else None
            )
            if named:
                loaded[item.address] = named.group(1)
            elif item.class_type == PIXLSTASH_PICTURE_LOADER:
                # One picture, the same in every loader sharing the address:
                # an input takes one, and a batch is not one answer.
                held = {
                    tuple(own_picture_ids(graph.get(node_id) or {}, library))
                    for node_id in item.node_ids
                }
                if len(held) == 1 and len(next(iter(held))) == 1:
                    by_id[item.address] = next(iter(held))[0]
        kept = read_oldest_kept_by_pixel_sha(server.vault, sorted(set(loaded.values())))
        originals = {
            **{
                address: kept[pixel_sha]
                for address, pixel_sha in loaded.items()
                if pixel_sha in kept
            },
            **by_id,
        }
        # Only a picture a run could hand over. `_upload_files` refuses one
        # whose file is gone, and here that would refuse a run over a picture
        # the owner never chose.
        files = read_kept_picture_files(server.vault, sorted(set(originals.values())))
        on_disk = {
            found_id
            for found_id, (file_path, _sha) in files.items()
            if os.path.isfile(server.vault.library_picture_path(file_path) or "")
        }
        return {
            address: found_id
            for address, found_id in originals.items()
            if found_id in on_disk
        }

    def _holds_own_pictures(graph: dict, node_ids: tuple[str, ...]) -> bool:
        """Whether picture loaders nobody filled can run on the ids they hold.

        Only where every one of them names this library beside its ids
        (`own_picture_ids`) and the library still keeps every picture named.
        """
        library = _library_uuid()
        held = [
            own_picture_ids(graph.get(node_id) or {}, library) for node_id in node_ids
        ]
        if not held or not all(held):
            return False
        wanted = sorted({picture_id for ids in held for picture_id in ids})
        return set(wanted) <= read_kept_picture_files(server.vault, wanted).keys()

    def _graph_names_a_live_file(
        graph: dict, node_id: str, input_name: str, missing: set[str]
    ) -> bool:
        """Whether an input nobody filled can run on what the graph says.

        A link is computed at run time and not ours to judge. A literal is live
        unless the pre-flight found it missing; an empty one is nothing at all.
        """
        inputs = (graph.get(node_id) or {}).get("inputs") or {}
        value = inputs.get(input_name)
        if isinstance(value, list):
            return True
        return isinstance(value, str) and bool(value) and node_id not in missing

    def _upload_files(
        submittable, masked: tuple[int, str] | None = None
    ) -> dict[int, tuple[str, str]]:
        """``{picture_id: (path, upload name)}`` for every picture a run feeds.

        Resolved in ``_plan`` and not at upload time, so a picture that has
        been binned or has lost its file refuses the request before anything
        is uploaded - the rule that keeps a bad request out of the owner's
        ComfyUI input folder.

        The name carries the id and the content, never the picture's own file
        name: ComfyUI's upload overwrites by name, so two pictures both called
        ``image.png`` in one batch would each load whichever landed last by
        the time the queue reached them.

        A picture only a PixlStash picture loader reads (``Feed.by_id``) is
        checked the same way and not uploaded: that loader fetches it itself.
        The picture a selection is drawn on (*masked*, ``(picture_id,
        digest)``, :func:`_masked`) is uploaded whoever reads it, as a PNG
        with the selection in its alpha channel and named for the selection
        too: that loader would fetch the picture without it, and two
        selections of one picture must not overwrite each other's upload.
        """
        fed = [
            (picture_id, feed.by_id)
            for _graph, group, feeds in submittable
            for feed in feeds
            for picture_id in (
                [feed.picture_id] if feed.picture_id is not None else group.picture_ids
            )
        ]
        wanted = sorted({picture_id for picture_id, _by_id in fed})
        uploads = {picture_id for picture_id, by_id in fed if not by_id}
        if masked and masked[0] in wanted:
            uploads.add(masked[0])
        return _picture_files(wanted, uploads, masked)

    def _picture_files(
        wanted: list[int], uploads: set[int], masked: tuple[int, str] | None = None
    ) -> dict[int, tuple[str, str]]:
        """:func:`_upload_files` for pictures already named: every one of
        *wanted* checked, ``(path, upload name)`` for each of *uploads*."""
        if not wanted:
            return {}
        kept = read_kept_picture_files(server.vault, wanted)
        library = re.sub(r"[^0-9a-zA-Z]", "", _library_uuid() or "")[:8] or "library"
        files: dict[int, tuple[str, str]] = {}
        for picture_id in wanted:
            if picture_id not in kept:
                raise HTTPException(
                    status_code=404,
                    detail=(
                        f"Picture {picture_id} is not a kept picture of this "
                        "library, so it cannot fill a picture input."
                    ),
                )
            file_path, pixel_sha = kept[picture_id]
            path = server.vault.library_picture_path(file_path)
            if not path or not os.path.isfile(path):
                logger.warning(
                    "Picture %s cannot fill a picture input: its file %r "
                    "(resolved %r) is not on disk.",
                    picture_id,
                    file_path,
                    path,
                )
                raise HTTPException(
                    status_code=404,
                    detail=(
                        f"Picture {picture_id}'s file is not on disk, so it "
                        "cannot fill a picture input."
                    ),
                )
            extension = os.path.splitext(path)[1].lower()
            if not _UPLOAD_EXTENSION_RE.match(extension):
                extension = ""
            # The content, so a name never outlives the bytes it named: a vault
            # id is reused after a delete and one ComfyUI may serve two
            # libraries. A picture the hashing task has not reached yet has no
            # `pixel_sha`, and its file's size and mtime stand in for one.
            if pixel_sha and _PIXEL_SHA_RE.match(pixel_sha):
                content = pixel_sha
            else:
                stat = os.stat(path)
                content = f"{stat.st_mtime_ns:x}-{stat.st_size:x}"
            if masked and picture_id == masked[0]:
                files[picture_id] = (
                    path,
                    f"pixlstash-{library}-{picture_id}-{content}-mask-{masked[1]}.png",
                )
            elif picture_id in uploads:
                files[picture_id] = (
                    path,
                    f"pixlstash-{library}-{picture_id}-{content}{extension}",
                )
        return files

    def _apply_extension(graph: dict, feeds: list[Feed], body: RunRequest) -> list:
        """Write *body*'s extension into the pads the open picture feeds.

        Refusals instead when nothing would read it, when it is past
        ``Extension.past_cap``, or when the picture has no file to measure.
        """
        extend, picture_id = body.extend, body.picture_ids[0]
        pads = _extend_pads(graph, feeds, picture_id)
        if not pads:
            return [
                run_service.Reason(
                    run_service.EXTEND_NOT_READ,
                    {
                        "message": (
                            "This workflow does not extend pictures. Choose an "
                            "outpaint workflow, or clear the extension."
                        )
                    },
                )
            ]
        kept = read_kept_picture_files(server.vault, [picture_id])
        path = (
            server.vault.library_picture_path(kept[picture_id][0])
            if picture_id in kept
            else None
        )
        if not path or not os.path.isfile(path):
            # Fail closed: a picture the caps cannot measure is never padded
            # unchecked, whichever loader would fetch it.
            logger.warning(
                "Picture %s cannot be extended: its file (resolved %r) is not on disk.",
                picture_id,
                path,
            )
            raise HTTPException(
                status_code=404,
                detail=(
                    f"Picture {picture_id}'s file is not on disk, so it cannot "
                    "be extended."
                ),
            )
        try:
            past = extend.past_cap(*upright_size(path))
        except UNREADABLE_PICTURE as exc:
            logger.warning(
                "Picture %s (%s) cannot be measured for an extension: %s",
                picture_id,
                path,
                exc,
            )
            raise HTTPException(
                status_code=422,
                detail=f"Picture {picture_id} cannot be read, so it cannot be extended.",
            ) from exc
        if past:
            raise HTTPException(status_code=422, detail=past)
        for node_id in pads:
            graph[node_id]["inputs"].update(
                left=extend.left,
                top=extend.top,
                right=extend.right,
                bottom=extend.bottom,
                feathering=extend.feather,
            )
        return []

    def _require_one_source(body: RunRequest) -> None:
        """Exactly one of the three sources, checked before anything is read.

        First, and not inside the grouping: a body naming two sources must be
        told that, and looking the saved recipe up first would answer 404 about
        a recipe id the caller never meant to use on its own.
        """
        chosen = [
            name
            for name, given in (
                ("picture_ids", bool(body.picture_ids)),
                ("saved_recipe_id", body.saved_recipe_id is not None),
                ("workflow_id", bool(body.workflow_id)),
            )
            if given
        ]
        if len(chosen) != 1:
            raise HTTPException(
                status_code=400,
                detail=(
                    "Name exactly one source: picture_ids, saved_recipe_id or "
                    "workflow_id."
                ),
            )

    def _saved_recipe(body: RunRequest):
        """The saved recipe this run starts from, or a 404."""
        recipe = saved_recipe_service.read_recipe(server.vault, body.saved_recipe_id)
        if recipe is None:
            raise HTTPException(status_code=404, detail="Unknown saved recipe.")
        return recipe

    def _revalidated(body: RunRequest, changes: dict) -> RunRequest:
        """``body`` with *changes* applied, through the field constraints again.

        NOT ``model_copy(update=…)``, which assigns without validating: the
        values here come out of a stored row, so a saved seed above
        ``MAX_SEED_64`` or an overrides map longer than ``MAX_DEFAULTS`` would
        walk straight past the ceilings the request body declares.

        Raises:
            HTTPException: 422 when the merged body breaks one, naming the
                recipe - the request was fine and the row is what is wrong.
        """
        try:
            return RunRequest.model_validate({**body.model_dump(), **changes})
        except ValidationError as exc:
            logger.warning(
                "Saved recipe %s merges into a body that will not validate: %s",
                body.saved_recipe_id,
                exc,
            )
            raise HTTPException(
                status_code=422,
                detail=(
                    "This saved recipe holds a value this run cannot take: "
                    f"{exc.errors()[0].get('msg', 'invalid value')}."
                ),
            ) from exc

    def _float_or_none(value) -> float | None:
        """A saved LoRA's strength as a number, or ``None`` when it is not one."""
        try:
            return float(value) if value is not None else None
        except (TypeError, ValueError):
            logger.warning(
                "Saved LoRA strength %r is not a number; slot left as is", value
            )
            return None

    def _with_recipe(
        body: RunRequest,
    ) -> tuple[RunRequest, str | None, list[dict], str | None]:
        """The body with a saved recipe's own look filled in underneath it.

        The row is what somebody pressed Save on, so it supplies the prompt,
        the LoRAs, the overrides and the seed - and the request still wins over
        every one of them, because the panel that sends both is showing the
        recipe with the owner's edits on top.
        """
        if body.saved_recipe_id is None:
            return body, None, [], None
        stored = run_service.saved_recipe_body(_saved_recipe(body))
        addressed = []
        for address, value in (stored["overrides"] or {}).items():
            slot_label, _, input_name = str(address).rpartition(
                OVERRIDE_ADDRESS_SEPARATOR
            )
            if not slot_label or not input_name:
                logger.warning(
                    "Saved recipe %s holds override address %r, which names no "
                    "slot and input, so it is not applied.",
                    body.saved_recipe_id,
                    address,
                )
                continue
            addressed.append(
                RunValue(slot_label=slot_label, input_name=input_name, value=value)
            )
        given = {(v.slot_label, v.input_name) for v in body.values}
        merged = _revalidated(
            body,
            {
                "prompt": body.prompt if body.prompt is not None else stored["prompt"],
                "negative": (
                    body.negative if body.negative is not None else stored["negative"]
                ),
                "values": [
                    v.model_dump()
                    for v in addressed
                    if (v.slot_label, v.input_name) not in given
                ]
                + [v.model_dump() for v in body.values],
                # A recipe's own models (#1622), unless the request names some.
                # Pins over the workflow's default recipe, address by address,
                # which is applied under this body later: NULL and [] pin nothing.
                # under this body later.
                "models": [m.model_dump() for m in body.models]
                or stored["models"]
                or [],
            },
        )
        # The seed, and ONLY when the caller left the choice open or asked to
        # keep it. A request that says "new" or "fixed" meant it: the recipe
        # filling in a mode nobody asked for is the row winning over the
        # gesture, which is the wrong way round and what this function's own
        # contract says it does not do.
        # `seed` is compared against None, never truthiness: a kept seed of 0 is
        # a seed somebody kept.
        asked = "seed_mode" in (body.model_fields_set or set())
        open_or_keep = not asked or body.seed_mode == "keep"
        if body.seed is None and open_or_keep and stored["keep_seed"]:
            try:
                merged = _revalidated(
                    merged, {"seed": int(stored["seed"]), "seed_mode": "fixed"}
                )
            except (TypeError, ValueError):
                logger.warning(
                    "Saved recipe %s keeps seed %r, which is not an integer, so "
                    "the run draws a new one.",
                    body.saved_recipe_id,
                    stored["seed"],
                )
        # The LoRAs go back with the body rather than into it: a saved one names
        # a file and a strength but no slot, and a slot only exists once the
        # graph has been resolved.
        return (
            merged,
            stored["workflow_key"],
            stored["loras"] if not body.loras else [],
            stored["workflow_id"],
        )

    def _workflow_recipe(workflow_id: str, version: int | None = None) -> DefaultRecipe:
        """A workflow's default recipe, or the 404 / 422 saying why not."""
        recipe = _defaults(_hub(), _workflow_id(workflow_id), version)
        if recipe is None or recipe.base_card is None:
            raise HTTPException(status_code=404, detail="Unknown workflow.")
        return recipe

    def _under_defaults(body: RunRequest, recipe: DefaultRecipe) -> RunRequest:
        """*body* with the default recipe filled in underneath it (#1622).

        Models only: the request wins address by address. Values are written
        in a pass of their own BEFORE the request's (``_recipe_values``),
        because one input can be addressed two ways - by slot label and by
        core address - and merging the two lists could let the recipe's win.
        The LoRAs and stages are applied after the graph resolves.
        """
        asked = {m.address for m in body.models}
        for model in recipe.models:
            if not model.filename and model.address not in asked:
                # A forgotten name: the loader keeps the base graph's own file.
                logger.info(
                    "[workflows] Workflow %s's default model at %s has no "
                    "readable name, so the loader keeps its file.",
                    recipe.workflow_id,
                    model.address,
                )
        return body.model_copy(
            update={
                "models": [
                    RunModel(address=m.address, filename=m.filename)
                    for m in recipe.models
                    if m.filename
                    and m.address not in asked
                    # A workflow read off its own graph already loads what
                    # its rows name, and a slot label can name two loaders
                    # (twin branches): written back, one file would take both.
                    and (not recipe.own_graph or m.provenance == EDITED)
                ]
                + list(body.models),
            }
        )

    def _recipe_values(recipe: DefaultRecipe, typed: bool = True) -> list[RunValue]:
        """The default recipe's parameters as a run applies them.

        Without *typed*, less the ones the owner typed (``EDITED``): a graph
        saved over a workflow carries the values read for it, and a typed
        parameter stays a row of its own that keeps applying over the graph.
        """
        return [
            RunValue(slot_label=d.slot_label, input_name=d.input_name, value=d.value)
            for d in recipe.values
            if typed or d.provenance != EDITED
        ]

    def _is_a1111(picture_id: int) -> bool:
        """Whether this picture's recipe is A1111 infotext rather than a graph.

        Asked only of a picture that resolved to no card, to tell the two
        honest "nothing to run" states apart. Unreadable for any reason is
        answered ``False``: this distinguishes one refusal from another and
        must not become a second way for the request to fail.
        """
        try:
            return reduce_a1111(_read_embedded_metadata(server, picture_id)) is not None
        except HTTPException as exc:
            logger.info(
                "Picture %s cannot be read, so its refusal stays "
                "no_runnable_source rather than a1111: %s",
                picture_id,
                exc.detail,
            )
            return False

    def _groups_for(
        body: RunRequest, recipe_key: str | None, base_card: str | None = None
    ) -> list[tuple[str | None, list[int], list[run_service.Reason]]]:
        """``(card key, picture_ids, reasons)`` per graph this request runs.

        The card key is internal: the base card of a workflow, or the card a
        picture's variant is on. With several pictures and no target the
        server groups them by each picture's recipe, which is the whole reason
        this is not one key: a selection spanning three cards is three
        different graphs, and running the first one over all of them would be
        silently wrong.
        """
        if base_card is not None:
            return [(base_card, [], [])]
        if body.saved_recipe_id is not None:
            return [(recipe_key, [], [])]

        grouped: dict[str, list[int]] = {}
        orphans: list[tuple[str | None, list[int], list[run_service.Reason]]] = []
        for picture_id in body.picture_ids:
            key = _picture_workflow_key(server, picture_id)
            if key:
                grouped.setdefault(key, []).append(picture_id)
                continue
            # No card: either the picture's recipe is A1111 infotext, which no
            # ComfyUI graph can be made of, or there is nothing to run at all.
            reason = (
                run_service.A1111
                if _is_a1111(picture_id)
                else run_service.NO_RUNNABLE_SOURCE
            )
            orphans.append(
                (
                    None,
                    [picture_id],
                    [run_service.Reason(reason, {"picture_id": picture_id})],
                )
            )
        return [(key, ids, []) for key, ids in sorted(grouped.items())] + orphans

    def _plan_faces(request: Request, body: RunRequest, cached: bool) -> Plan:
        """:func:`_plan` for a run of several faces: one plan per face, each the
        run that face alone would be, answered as one.

        It runs only if every face does and the workflow can be chained
        (``face_passes``). The one group speaks for all: every face's reasons
        and reports, each said once.
        """
        if body.count * len(body.faces) > MAX_RUNS_PER_REQUEST:
            # Each face is a whole pass, which is what the cap on runs bounds.
            raise HTTPException(
                status_code=400,
                detail=(
                    f"{body.count} pictures of {len(body.faces)} faces is more than "
                    f"one request starts; at most {MAX_RUNS_PER_REQUEST} faces in all."
                ),
            )
        faces: list[Plan] = []
        for face in body.faces:
            own = {(value.slot_label, value.input_name) for value in face.values}
            last = face is body.faces[-1]
            update = {
                "faces": [],
                "selection": face.selection,
                "add_loras": [*face.add_loras, *body.add_loras],
                "values": [
                    value
                    for value in body.values
                    if (value.slot_label, value.input_name) not in own
                ]
                + face.values,
                # Once, on the finished picture: the next face's mask is drawn
                # at the original's size.
                "upscale": body.upscale if last else None,
            }
            if face.prompt is not None:
                update["prompt"] = face.prompt
            if face.expression is not None:
                update["expression"] = face.expression
            faces.append(
                _plan(
                    request,
                    body.model_copy(update=update),
                    cached=cached,
                    object_info_read=(faces[0].object_info, faces[0].object_info_error)
                    if faces
                    else None,
                )
            )
        plan, plan.more_faces = faces[0], faces[1:]
        group = plan.groups[0]
        for report in (
            "reasons",
            "flags",
            "substitutions",
            "bypassed_loras",
            "unplaced_loras",
            "replaced_nodes",
            "swapped_loaders",
        ):
            said: list[dict] = []
            for face in faces:
                for entry in getattr(face.groups[0], report):
                    if entry not in said:
                        said.append(entry)
            setattr(group, report, said)
        runs = all(face.submittable for face in faces)
        if runs:
            try:
                _chained(plan, [face.submittable[0][0] for face in faces])
            except face_passes.NotChainable as exc:
                group.reasons.append(
                    run_service.Reason(
                        run_service.FACES_NOT_CHAINED, {"message": str(exc)}
                    ).as_dict()
                )
                runs = False
        if not runs:
            # As a blocked batch in `_plan`: nothing runs, so nothing it would
            # have done differently is true.
            group.runs = 0
            for entry in run_service.REPAIRS:
                setattr(group, entry.report, [])
            group.swapped_loaders = []
            plan.submittable = []
            plan.loader_swaps = []
        return plan

    def _plan(
        request: Request,
        body: RunRequest,
        opening: bool = False,
        *,
        extract: bool = False,
        saving: Literal["over", "new"] | None = None,
        cached: bool = False,
        version: int | None = None,
        object_info_read: tuple[dict | None, str | None] | None = None,
    ) -> Plan:
        """Resolve, judge and prepare every run this body asks for.

        *object_info_read* is ComfyUI's answer where the caller has it: a run
        of several faces plans each on the same one (``_plan_faces``).

        ``opening`` is Open in ComfyUI's plan: the owner's and the recipe's
        choices, none of Run's workarounds. The savers stay PixlStash ones,
        since a run queued by hand in ComfyUI has no import but theirs; the
        batch size is not pinned, since there is no count to stand in for
        it; and the repair registry does not run: a LoRA loader it bypassed
        would be gone from the graph ComfyUI saves, where the owner came to
        fix it.

        ComfyUI is asked for its ``object_info`` **once** and the answer is
        carried in the plan: the pre-flight, the LoRA resolution, the seed
        detection and the run all need it, and re-fetching it would also let
        the run submit against a different answer than the one it was judged
        against.

        *extract* is ``POST /recipes/{id}/extract-workflow``: the graph is to
        be stored, not submitted, so ComfyUI is not asked and every resolved
        graph is kept whatever would stop a run.

        *saving* is Save (``over``) and Save as new (``new``): Open's plan,
        because what is saved is the graph a run with these changes would
        submit, with two differences. **Every stage stays in the graph**,
        switched off or not: a stage is a default stored beside the graph, so
        it can be switched on again. And a save **over** the workflow leaves
        the parameters the owner typed, and the request's own, out of the
        graph: they are rows of the default recipe and keep applying over it.
        A new workflow has no such rows, so it takes them all in its graph.

        *cached* is a pre-flight asked only to draw its answer: ComfyUI's
        ``object_info`` may be the last minute's. Never a run's.

        *version* builds the workflow's graph at that version, under the
        default recipe it had then, as a saved recipe's is built on its own
        (an opening of an earlier version, #1792).
        """
        if body.faces:
            if opening:
                raise HTTPException(
                    status_code=400,
                    detail="Open one face at a time: this run redraws several.",
                )
            return _plan_faces(request, body, cached)
        hub = _hub()
        opening = opening or saving is not None
        _require_one_source(body)
        body, recipe_key, recipe_loras, recipe_workflow = _with_recipe(body)
        # A workflow run (#1622): the server applies the default recipe, and
        # the request - or the saved recipe it names - over it. A target is
        # the workflow that runs instead, over the source's pictures.
        workflow_id = body.target or body.workflow_id or recipe_workflow
        if (
            workflow_id == recipe_workflow
            and workflow_id
            and (
                not _WORKFLOW_ID_RE.fullmatch(workflow_id)
                or find_workflow(hub, workflow_id) is None
            )
        ):
            # The recipe's workflow is gone (deleted, or refiled by a rule
            # change): it runs on the card it was saved from, with no default
            # recipe under it, or not at all.
            logger.warning(
                "[workflows] Saved recipe %s names workflow %s, which this hub "
                "no longer holds; it runs on its own card.",
                body.saved_recipe_id,
                workflow_id,
            )
            workflow_id = None
        user = _user(request)
        # A saved recipe runs on the graph it was saved from, under the
        # default recipe the workflow had then (rule 8 of #1846): the version
        # that was current when the recipe was saved, where the workflow has
        # been saved over since. A target runs that workflow as it is now.
        as_of = None
        if (
            workflow_id
            and body.saved_recipe_id is not None
            # The Run popup names the recipe's own workflow as `target`.
            and workflow_id == recipe_workflow
        ):
            saved_at = _saved_recipe(body).created_at
            if saved_at is not None:
                as_of = workflow_versions.version_at(hub, workflow_id, saved_at)
        if version is not None:
            as_of = version
        recipe = _workflow_recipe(workflow_id, as_of) if workflow_id else None
        # A workflow run by itself is nobody's portrait: a person's LoRA is a
        # recipe's business, so only a run made from pictures places one the
        # default recipe set aside, and only this one bypasses the graph's own.
        alone = body.workflow_id is not None
        # The person this run names (`add_loras`) keeps the loader they already
        # have: bypassed and spliced back, a graph the splice refuses would
        # stop a run that only wanted another strength.
        added = {item.sha256.strip().lower() for item in body.add_loras}
        default_loras = (
            recipe.recipe_loras(people=added if alone else None)
            if recipe is not None
            else []
        )
        # A save stores the workflow as its default recipe has it, with the
        # changes on top: the recipe's LoRAs are placed even where the request
        # names some of its own, or a LoRA the owner never touched would be
        # saved at the graph's strength instead of the default's.
        recipe_too = not body.loras or saving is not None
        if recipe is not None:
            body = _under_defaults(body, recipe)
            if recipe_too and not recipe_loras:
                recipe_loras = default_loras
        configured = bool(getattr(user, "comfyui_url", None))
        comfyui_url = _comfyui_url(user)
        downloads_help = not comfy_cloud.is_cloud(comfyui_url)
        if extract:
            object_info, object_info_error = (
                None,
                "not asked: the workflow is extracted, not run",
            )
        elif object_info_read is not None:
            object_info, object_info_error = object_info_read
        elif cached:
            object_info, object_info_error = _read_object_info(comfyui_url, cached=True)
        else:
            object_info, object_info_error = _read_object_info(comfyui_url)

        if body.seed_mode == "fixed" and body.seed is None:
            raise HTTPException(
                status_code=400, detail="seed_mode 'fixed' needs a seed."
            )
        if not body.picture_ids and any(e.picture_id is None for e in body.inputs):
            # "My selection goes here", on a run with no selection: honouring
            # it is impossible and ignoring it would run a graph that never
            # read the pictures the caller thinks it sent.
            raise HTTPException(
                status_code=400,
                detail=(
                    "An input was sent the selection, and this run has no "
                    "selection: name a picture_id for it."
                ),
            )
        # A saved recipe runs on the card it was saved from, not on its
        # workflow's base card: its overrides and stages are that graph's, and a
        # stage-node override means nothing on another topology. Only a card
        # the hub no longer holds falls back to the base card.
        own_card = (
            body.saved_recipe_id is not None
            and not body.target
            and recipe_key is not None
            and find_card(hub, recipe_key) is not None
        )
        if (
            body.saved_recipe_id is not None
            and recipe_key
            and not body.target
            and not own_card
        ):
            # A target run leaves the card on purpose; only a missing card warns.
            logger.warning(
                "[workflows] Saved recipe %s names card %s, which this hub no "
                "longer holds; it runs on its workflow's base card.",
                body.saved_recipe_id,
                recipe_key,
            )
        if body.target:
            # One target replaces every group's graph, keeping the pictures
            # that chose it: "run this workflow over what I selected". Not
            # grouped by their own workflows first: that read each picture's
            # recipe (its file, for one with none) for an answer unused here.
            # A saved recipe's run takes no pictures, as `_groups_for` has it.
            pictures = [] if body.saved_recipe_id is not None else body.picture_ids
            groups = [(recipe.base_card, list(pictures), [])]
        else:
            groups = _groups_for(
                body,
                recipe_key,
                recipe.base_card if recipe is not None and not own_card else None,
            )
        if (body.skip_loras or body.choices) and len(
            {key for key, _, _ in groups if key}
        ) > 1:
            # A skip names a loader by its node id, which only means one thing
            # in one graph: across cards it could skip an unrelated LoRA and
            # report it as the owner's choice.
            raise HTTPException(
                status_code=400,
                detail=(
                    "skip_loras and choices name nodes by id, which only "
                    "identifies a node on one workflow; this run spans several. Run one "
                    "workflow at a time, or name it as target."
                ),
            )

        # Read once for the whole request, and only when there is a ComfyUI to
        # verify a swap against: two shelf scans per group would be two scans of
        # `model` and `model_file` for an answer that cannot change mid-request.
        aliases = model_name_aliases(hub) if object_info is not None else {}
        # Which shelf LoRA each graph slot already loads, read once and only when
        # a saved recipe's LoRAs have to be matched to slots.
        shelf_index = (
            adapter_digest_index(hub)
            if (recipe_loras or recipe is not None) and recipe_too
            else None
        )
        # The slots the request fills itself: the recipe leaves those alone.
        asked_slots = {(item.node_id, item.field) for item in body.loras}

        requested = {
            (entry.slot_label, entry.input_name): entry.picture_id
            for entry in body.inputs
        }
        more_requested = {
            (entry.slot_label, entry.input_name): entry.more_picture_ids
            for entry in body.inputs
            if entry.more_picture_ids
        }
        composition_requested = {
            (entry.slot_label, entry.input_name): entry.composition
            for entry in body.inputs
            if entry.composition
        }
        # Addresses some resolved card actually has; see the check after the loop.
        addressed: set[tuple[str, str]] = set()
        reached_inputs = False

        planned: list[RunGroup] = []
        submittable: list[tuple[dict, RunGroup, list[Feed]]] = []
        loader_swaps: list[tuple] = []
        built: list[tuple] = []
        # Which requested skips some graph of this run holds, and whether any
        # graph was resolved to look in: a skip no graph has is refused below.
        skips_found: set[tuple[str, str]] = set()
        skips_checked = False
        for card_key, picture_ids, reasons in groups:
            group = RunGroup(
                workflow_id=workflow_id,
                picture_ids=picture_ids,
                reasons=[r.as_dict() for r in reasons],
            )
            if not card_key:
                # Every keyless group converges here, so the invariant lives
                # here and not at each producer: `reasons` empty is the only
                # thing that means a group would run, and one with no card
                # cannot. Today every producer already attaches a reason (a
                # picture on no card gets `a1111` or `no_runnable_source`, and
                # `POST /recipes` refuses a recipe with no workflow), so
                # the fallback is the guard on the next one.
                group.reasons = (
                    reasons
                    and [r.as_dict() for r in reasons]
                    or [run_service.Reason(run_service.NO_RUNNABLE_SOURCE).as_dict()]
                )
                planned.append(group)
                continue
            if reasons:
                planned.append(group)
                continue
            card = find_card(hub, card_key)
            if card is None:
                group.reasons = [
                    run_service.Reason(
                        run_service.NO_RUNNABLE_SOURCE,
                        {"workflow_id": group.workflow_id},
                    ).as_dict()
                ]
                planned.append(group)
                continue
            if group.workflow_id is None:
                # A picture-sourced group runs the workflow its variant is in.
                group.workflow_id = (
                    workflow_of_variant(hub, card.variants[0])
                    if card.variants
                    else None
                )
            source, failure = _source_graph_for(
                card, object_info, workflow_id=group.workflow_id, version=as_of
            )
            if source is None:
                group.reasons = [
                    {**failure.as_dict(), "workflow_id": group.workflow_id}
                ]
                planned.append(group)
                continue
            group.source = source.origin
            group.source_picture_id = source.picture_id
            group.workflow_version = source.workflow_version

            graph = source.graph
            # Enumerated from the graph as it was resolved, BEFORE anything
            # below rewires it: a slot label is derived from the topology, and
            # #1463's bypass takes a LoRA loader out and changes the topology.
            # The labels a card's setup was written against are these. The two
            # steps commute otherwise - a LoRA loader has no picture input, a
            # picture loader is never a model or clip consumer, and a bypass
            # keeps every other node's id - so the fill below still finds its
            # nodes in the graph the bypass left.
            card_inputs = _card_inputs(
                hub,
                group.workflow_id,
                graph,
                bool(requested),
                source.bindings,
                object_info,
                as_of,
            )
            reached_inputs = True
            addressed.update(item.address for item in card_inputs)
            if recipe is not None:
                # The default recipe first, so every request value lands on top
                # of it however either addresses the input.
                _apply_addressed(graph, _recipe_values(recipe, typed=saving != "over"))
            if saving != "over":
                _apply_addressed(graph, body.values)
            # After every value: `count` is the number of pictures, one per
            # submission, and a batch saved in the graph (or a recipe) would
            # multiply it.
            pinned = [] if opening else run_service.pin_batch_size(graph, object_info)
            if pinned:
                logger.info(
                    "[workflows] Run of %s: batch_size pinned to 1 on nodes %s so "
                    "count (%s) decides how many pictures come out.",
                    card_key,
                    pinned,
                    body.count,
                )
            group.flags = _apply_models(hub, graph, body.models, object_info, request)
            # The family is read off the graph the models were laid over.
            asked = body.prompt_assist
            context = asked.context if asked else "photo"
            family = run_family(hub, graph)
            offered = prompt_assist.catalogue(family, context)
            stamp = (
                _assemble_prompt_assist(
                    family, body, layout=prompt_assist.is_layout_prompt(body.prompt)
                )
                if asked and asked.on and offered
                else None
            )
            # Only while the words are placed: everything after reads nodes.
            graph.update(source.hints)
            placed = run_service.apply_prompts(
                graph,
                body.prompt,
                body.negative,
                body.enhance_prompt,
                stamp,
                blank_picture=body.blank_picture,
                sampler=body.sampler,
                lightning=body.lightning,
            )
            group.prompt = RunPrompt(
                positive_settable=placed["positive_settable"],
                negative_settable=placed["negative_settable"],
                expression_settable=face_passes.expression_input(graph) is not None,
                positive_text=placed["positive_text"],
                enhancer=placed["enhancer"],
                blank_picture=placed["blank_picture"],
                sampler_choice=placed["sampler_choice"],
                sampler=placed["sampler"],
                enhancer_on=placed["enhancer_on"],
                lightning=placed["lightning"],
                lightning_on=placed["lightning_on"],
                assist=offered
                and RunPromptAssist(
                    **{
                        **offered,
                        "default_on": offered["default_on"]
                        and placed["positive_settable"]
                        and (context != "photo" or not card_inputs),
                    },
                    family=family,
                    context=context,
                    applied=placed["assist_applied"],
                    parts=stamp["parts"] if placed["assist_applied"] else [],
                    recorded=placed["recorded"]
                    and {
                        key: placed["recorded"].get(key)
                        for key in ("context", "preset_version", "parts")
                    },
                ),
            )
            group.flags += [
                {"code": "prompt_not_applied", "side": side}
                for side in placed["unplaced"]
            ]
            if (body.expression or "").strip() and not run_service.set_expression(
                graph, body.expression
            ):
                group.flags.append({"code": "expression_not_applied"})
            for hint in source.hints:
                graph.pop(hint, None)
            group.flags += _prompt_assist_flags(asked, offered, stamp, placed, body)
            if alone and recipe is not None:
                # First, so every step below reads the graph without them.
                _leave_out_character_loras(
                    graph, recipe, body, object_info, shelf_index
                )
            # A saved recipe's LoRAs are matched against the graph as it stood
            # BEFORE the skip: matched after it, the LoRA a skipped loader held
            # moved on to the next free slot and replaced a LoRA the owner had
            # not named, while the notice still said it was skipped.
            # Live loaders only: a recipe LoRA put in a loader no output reads
            # would be reported placed and never run.
            slots_before_skip = live_lora_targets(graph, object_info)
            # The slots the owner asked this run to go without, next: before
            # the saved recipe's LoRAs are applied, before the missing-LoRA
            # bypass and before `judge`, so the graph judged is the graph
            # submitted.
            skipped, skip_reasons, skip_seen = run_service.skip_requested_loras(
                graph,
                [(item.node_id, item.field) for item in body.skip_loras],
                object_info,
            )
            skips_found |= skip_seen
            skips_checked = True
            if (
                recipe is not None
                and recipe_too
                and recipe.loras_decided
                # A LoRA with a digest is placed; one with only a filename
                # keeps the loader of that name. One with neither cannot be
                # told from the rest, so nothing is bypassed.
                and all(
                    saved.get("sha256") or saved.get("filename")
                    for saved in recipe_loras
                )
            ):
                # The recipe decides a workflow's LoRAs, so a loader it leaves
                # empty is bypassed (#1622). Best effort, unlike an owner's
                # skip: a loader that cannot be taken out keeps its LoRA and
                # the run goes ahead, rather than being refused for a choice
                # nobody made by hand.
                digests_before_skip = (
                    _slot_digests(slots_before_skip, shelf_index)
                    if slots_before_skip
                    else {}
                )
                placed, kept = run_service.place_recipe_loras(
                    slots_before_skip, recipe_loras, digests_before_skip
                )
                # Every loader of a LoRA the recipe names, not only the one
                # each was placed in: a graph loading one LoRA in eight
                # loaders keeps all eight.
                taken = (
                    set(
                        run_service.slots_recipe_names(
                            slots_before_skip, recipe_loras, digests_before_skip
                        )
                    )
                    | {
                        (str(target["node_id"]), str(target["field"]))
                        for target, _ in placed
                    }
                    | {
                        (str(target["node_id"]), str(target["field"]))
                        for target in slots_before_skip
                        if any(
                            entry["node_id"] == str(target["node_id"]) for entry in kept
                        )
                    }
                )
                unfilled = [
                    (str(target["node_id"]), str(target["field"]))
                    for target in slots_before_skip
                    if (str(target["node_id"]), str(target["field"])) not in taken
                    and (str(target["node_id"]), str(target["field"])) not in skip_seen
                    and (str(target["node_id"]), str(target["field"]))
                    not in asked_slots
                ]
                recipe_skipped, left_in, _ = run_service.skip_requested_loras(
                    graph, unfilled, object_info
                )
                for reason in left_in:
                    logger.info(
                        "[workflows] Workflow %s keeps a LoRA its recipe leaves "
                        "out: %s",
                        workflow_id,
                        reason.as_dict(),
                    )
                # `recipe` says why: the file is not missing, and a client
                # must not print it as one this ComfyUI lacks.
                skipped += [
                    {**entry, "requested": False, "recipe": True}
                    for entry in recipe_skipped
                ]
            slots_in_graph = detect_lora_targets(graph)
            # Applied only when it CAN be, and after the two questions that
            # would otherwise be answered as the wrong failure: a graph with no
            # LoRA slot at all is `no_lora_loader` rather than a 400 about one
            # slot, and an unreachable ComfyUI cannot resolve a filename slot,
            # which `apply_adapter` would report as a missing node class.
            found: list[run_service.Reason] = list(skip_reasons)
            # LoRA loaders swapped to the ComfyUI-PixlStash loader on the way
            # (`swapped_loaders`); reported like the repairs, below. Apart by
            # cause: a swap for a LoRA this request named (`loras`,
            # `add_loras`) is the form's, and "Save fixed workflow" writes no
            # form, so only the recipe's own count towards it.
            lora_swaps: list[dict] = []
            recipe_swaps: list[dict] = []
            # What the repair registry changed in this graph, by `RunGroup`
            # field; put on the group only if it ends up being submitted. See
            # the assignment below.
            repaired: dict[str, list[dict]] = {}
            if recipe_too and recipe_loras:
                # "Run this saved look" has to place the look's own LoRAs. A
                # saved one names a file and a digest but no slot, so each is
                # MATCHED to one - digest, then basename, then a free slot in
                # order (#1478) - and one with nowhere to go is reported in
                # `unplaced_loras` rather than dropped. A positional zip put a
                # recipe stored in the other order onto the wrong loaders.
                recipe_digests = (
                    _slot_digests(slots_before_skip, shelf_index)
                    if slots_before_skip
                    else {}
                )
                placements, group.unplaced_loras = run_service.place_recipe_loras(
                    slots_before_skip, recipe_loras, recipe_digests
                )
                # A LoRA the graph loads in several loaders is the recipe's in
                # each of them: the others take its strength too, where a
                # placement is one slot per LoRA.
                placed_slots = {
                    (str(target["node_id"]), str(target["field"]))
                    for target, _ in placements
                }
                also = run_service.slots_recipe_names(
                    slots_before_skip, recipe_loras, recipe_digests
                )
                placements += [
                    (target, also[slot])
                    for target in slots_before_skip
                    for slot in [(str(target["node_id"]), str(target["field"]))]
                    if slot in also
                    and slot not in placed_slots
                    and also[slot].get("sha256")
                ]
                # A recipe LoRA matched to a skipped slot is not applied: the
                # owner skipped that loader for this run, and the skip is
                # already reported in `bypassed_loras`.
                skipped_slots = {(item["node_id"], item["field"]) for item in skipped}
                placements = [
                    (target, saved)
                    for target, saved in placements
                    if (str(target["node_id"]), str(target["field"]))
                    not in skipped_slots | asked_slots
                ]
                if recipe is not None and recipe_loras == default_loras:
                    # A default LoRA the shelf cannot name, which the loader
                    # still loads, is the graph as it was: nothing to report.
                    group.unplaced_loras = [
                        u for u in group.unplaced_loras if u["node_id"] is None
                    ]
                for unplaced in group.unplaced_loras:
                    logger.info(
                        "[workflows] Card %s runs without saved LoRA %s: %s",
                        card_key,
                        unplaced["filename"] or unplaced["sha256"],
                        unplaced["reason"],
                    )
                if placements:
                    found += _apply_loras(
                        graph,
                        [
                            RunLora(
                                node_id=str(target["node_id"]),
                                field=str(target["field"]),
                                sha256=str(saved["sha256"]).strip().lower(),
                                strength_model=_float_or_none(saved.get("strength")),
                            )
                            for target, saved in placements
                        ],
                        object_info,
                        recipe_swaps,
                        by_name=extract,
                    )
            if body.loras and slots_in_graph:
                # NOT gated on `object_info`: skipping the application when
                # ComfyUI could not be asked is how a consented run silently
                # kept the stored graph's LoRA instead of the one that was
                # asked for. `_apply_loras` answers for that state itself.
                found += _apply_loras(
                    graph, body.loras, object_info, lora_swaps, by_name=extract
                )
            # Not gated on `found`: an added LoRA is applied, or its own reason
            # reported, whatever else refused. Skipped behind an earlier
            # refusal, a consented run would go ahead without it unsaid.
            if body.add_loras:
                found += _add_loras(
                    graph,
                    body.add_loras,
                    object_info,
                    body.allow_unchecked,
                    lora_swaps,
                    on_cloud=not downloads_help,
                )
            # The stages the owner switched off, after the LoRAs are placed:
            # the prune can take out a loader only the stage read, and a LoRA
            # addressed to it before then would be a 400 for a slot the graph
            # had when the request was made. Still before `judge`.
            # A graph being saved keeps every stage: which of them run is a
            # default stored beside it, not a node taken out of it.
            # Asked before the stages are taken out: a graph whose own upscale
            # is switched off for this run still has one, and keeps its row.
            own_upscale = body.upscale is not None and run_service.has_upscale(graph)
            if not saving:
                found += run_service.skip_requested_stages(
                    graph, body.skip_stages, object_info
                )
            # The upscale this run adds (#1868): per run, so never into a save.
            if body.upscale is not None and not saving and not own_upscale:
                if not run_service.add_upscale(
                    graph,
                    body.upscale.factor,
                    _shelf_upscaler(hub, body.upscale.model_sha256),
                ):
                    # Asked for and impossible: never a run that quietly comes
                    # out at 1x.
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            "This workflow saves no picture PixlStash can "
                            "upscale (a video, or a saver it does not know), "
                            "so it cannot add an upscale. Run it without one."
                        ),
                    )
            # Not on a saved recipe's own card: that graph already has exactly
            # the stages the recipe ran with. Nor a stage this run keeps.
            off = [
                stage
                for stage, on in sorted(
                    recipe.stages.items()
                    if recipe and not own_card and not saving
                    else ()
                )
                if not on
                and stage not in body.skip_stages
                and stage not in body.keep_stages
            ]
            if off:
                # The recipe's own off-stages, best effort like its LoRAs: one
                # that cannot be taken out runs whole rather than refusing a
                # run over a choice nobody made by hand.
                for reason in run_service.skip_requested_stages(
                    graph, off, object_info
                ):
                    logger.info(
                        "[workflows] Workflow %s keeps a stage its recipe runs "
                        "without: %s",
                        workflow_id,
                        reason.as_dict(),
                    )
            if body.seed_mode == "keep" and source.seedless:
                # There is nothing to keep: a stored instance document nulls its
                # seeds by design, so every one of `count` runs would submit
                # zero and produce the identical image. Refused rather than
                # quietly re-read as "new", which would be answering a different
                # question than the one asked.
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "This card is being run from its stored recipe, which "
                        "keeps no seed, so there is none to keep. Use "
                        "seed_mode 'new' or 'fixed'."
                    ),
                )

            # Before `judge`, because the whole point is that the graph it
            # judges is the graph that will be submitted: a swap applied after it
            # would be a substitution nothing verified, and one reported as a
            # missing model the owner then cannot find (#1439). Applied to the
            # copy being submitted and never written back to the stored recipe,
            # whose filenames are the picture's provenance.
            # The owner's replacements for models that are gone, first: they
            # name what this workflow loads now, and the same-bytes swap below
            # only rescues a name still missing after them.
            swapped: dict[str, tuple[dict, dict]] = {}
            unloaded: list[dict] = []
            stale_pack: set[str] = set()
            group.substitutions = _apply_model_fixes(
                card, graph, object_info, swapped, unloaded, request
            )
            if object_info is not None:
                same_model = apply_model_swap(
                    graph,
                    detect_model_targets(graph, object_info),
                    aliases,
                    object_info,
                )
                group.substitutions += same_model
                for swap in same_model:
                    logger.info(
                        "[workflows] Card %s loads %s in place of %s on node %s "
                        "(%s.%s): the same model, from the copy this shelf still "
                        "has.",
                        card_key,
                        swap["now"],
                        swap["was"],
                        swap["node_id"],
                        swap["class_type"],
                        swap["field"],
                    )
                if not opening:
                    # Open puts the shelf's loader in on every checkpoint,
                    # ControlNet and upscaler it can (`_with_pack_nodes`); a
                    # save keeps the graph's own.
                    _swap_in_shelf_loaders(request, card_key, graph, object_info)
                    # Less a fix's original: a restart would load that one, not
                    # the replacement the row shows.
                    stale_pack = _shelf_checkpoints_an_old_pack_skips(
                        request, graph, object_info
                    ) - {miss["was"] for miss in unloaded}

            # After every value, so the replacement for a sampler or scheduler
            # this ComfyUI lacks wins over the default the form also sent.
            run_service.apply_choices(
                graph, [(c.node_id, c.field, c.value) for c in body.choices]
            )

            # The ComfyUI-PixlStash policy (#1521): a saver runs as SaveImage,
            # so the import below is the only one, and a loader's frozen
            # project, set or character id is looked up in this library.
            if not opening:
                swap_pixlstash_savers(graph)
            node_policy = {
                "library_ids": read_library_ids(server.vault, library_ids_named(graph)),
                "picture_loader": True,
                "from_file": source.origin == run_service.FROM_FILE,
                # Only where a loader names a shelf: the id is made the
                # first time it is asked for, and a read should not make it.
                "shelf_uuid": shelf_uuid(hub)
                if _holds_class(graph, PIXLSTASH_CHECKPOINT_LOADER)
                else None,
                # Comfy Cloud cannot load what lands on this computer.
                "downloads_help": downloads_help,
            }
            judged, preflight = run_service.judge(
                graph,
                object_info,
                object_info_error,
                wants_lora=bool(body.loras),
                lora_slots=slots_in_graph,
                digest_present=_shelf_holds_digest(hub),
                **node_policy,
            )
            if object_info is not None and not found and not opening:
                # Judge, repair what the registry knows how to, judge AGAIN
                # (#1463): a repair can leave its refusal standing, and only
                # the second verdict says whether this graph now runs. After
                # the swap, so a LoRA the shelf still holds under another name
                # is loaded rather than dropped; skipped when `_apply_loras`
                # has already refused, because that run is not happening and a
                # LoRA the request asked for is never the graph's to drop.
                #
                # Held in a local and NOT put on the group here. What it says
                # is "the run goes ahead with this changed", which is a lie on
                # a group about to be refused for some other reason.
                repaired = run_service.repair(
                    graph, object_info, judged, downloads_help=downloads_help
                )
                if any(repaired.values()):
                    # Both halves: `_fill_inputs` reads this preflight, and it
                    # must describe the graph that will be submitted.
                    judged, preflight = run_service.judge(
                        graph,
                        object_info,
                        object_info_error,
                        wants_lora=bool(body.loras),
                        lora_slots=slots_in_graph,
                        digest_present=_shelf_holds_digest(hub),
                        **node_policy,
                    )
            if stale_pack:
                # Only ever a ComfyUI on this computer: the one the bundled
                # pack can be installed into.
                judged = run_service.with_pack_outdated(
                    judged,
                    stale_pack,
                    can_update=comfyui_pack_service.bundled_pack() is not None,
                )
            found = run_service.with_models_named_once([*found, *judged])
            if object_info is None and not configured:
                # The URL is the guessed default and nothing answered on it:
                # "set your ComfyUI address" is the actionable half of that.
                found = [
                    run_service.Reason(run_service.COMFYUI_NOT_CONFIGURED)
                    if r.code == run_service.COMFYUI_UNREACHABLE
                    else r
                    for r in found
                ]
            # The workflow's own canvas is read before a request's size is
            # written over it, so the pre-flight can say what it would replace.
            own_canvas = canvas_megapixels(graph)
            group.canvas = (
                {"megapixels": own_canvas} if own_canvas is not None else None
            )
            if body.canvas is not None and body.canvas.megapixels is not None:
                set_canvas_megapixels(graph, body.canvas.megapixels)
            # After `judge` and after the bypass, on the graph that will be
            # submitted, and before anything is uploaded: every refusal is
            # decided in this function, so a request that refuses leaves
            # nothing in ComfyUI's input folder. It blocks this card and not
            # the batch - "Make more like these" runs the rest.
            described, feeds, unfilled = _fill_inputs(
                graph,
                card_inputs,
                requested,
                picture_ids,
                preflight,
                # One picture in the whole request: several each have an
                # original of their own, and a group feeds an input one
                # picture or its selection.
                _made_from(picture_ids[0], object_info)
                if body.replay and len(body.picture_ids) == 1 and picture_ids
                else None,
                more_requested=more_requested,
                object_info=object_info,
                composition_requested=composition_requested,
                aspect=body.canvas.aspect if body.canvas is not None else None,
            )
            group.picture_inputs = described
            found += unfilled
            # `judge` allowed the PixlStash picture loader because a run feeds
            # it; one that is not fed and is not an input the owner can fill
            # (that one is `picture_input_unfilled` already) is refused here.
            unfed = unfed_picture_loaders(
                graph,
                {
                    workflow_bindings.target_node(graph, target.get("path"))
                    for feed in feeds
                    for target in feed.targets
                }
                | {node_id for item in card_inputs for node_id in item.node_ids},
            )
            if unfed:
                found = run_service.with_pixlstash_refusals(found, unfed)
            if body.selection is not None and not _reads_mask(
                graph, feeds, body.picture_ids[0]
            ):
                found.append(
                    run_service.Reason(
                        run_service.MASK_NOT_READ,
                        {
                            "message": (
                                "This workflow does not use a mask, so it "
                                "would change the whole picture. Choose an "
                                "inpaint workflow, or clear the selection."
                            )
                        },
                    )
                )
            if body.extend is not None:
                found += _apply_extension(graph, feeds, body)
            group.reasons = [r.as_dict() for r in found]
            # A replacement this ComfyUI does not have left its loader naming
            # the original, which is missing too. The file to name is the one
            # this workflow loads there: the replacement, which is what the
            # Workflow tab and the Run popup show on that row.
            stands_in = {miss["was"]: miss["now"] for miss in unloaded}
            for reason in group.reasons if stands_in else ():
                if reason["code"] == run_service.MISSING_MODELS:
                    named = [
                        {**model, "file": stands_in.get(model["file"], model["file"])}
                        for model in reason["models"]
                    ]
                    reason["models"] = list(
                        {
                            (model["file"], model["folder"]): model for model in named
                        }.values()
                    )
            built.append((graph, source, card, swapped))
            if extract:
                # Stored, never submitted: nothing here stops it.
                planned.append(group)
                submittable.append((graph, group, feeds))
                continue
            if run_service.blocks_group(found, allow_unchecked=body.allow_unchecked):
                planned.append(group)
                continue
            if found:
                # The only reasons that survive here are ones the owner has
                # consented to, so say in the log what is being run blind.
                logger.warning(
                    "[workflows] Running card %s UNINSPECTED on the owner's "
                    "explicit acknowledgement: %s",
                    card_key,
                    ", ".join(r.code for r in found),
                )
            # A selection feeding an input repeats the run per picture, and
            # `count` multiplies that: 40 pictures at count 5 is 200 runs, and
            # the cap below has to see 200, not 5.
            per_picture = any(feed.picture_id is None for feed in feeds)
            group.runs = body.count * (len(picture_ids) if per_picture else 1)
            # Reported only now, when this group really is being submitted:
            # every refusal is in, and what the notice claims is true.
            for report, entries in repaired.items():
                setattr(group, report, entries)
            group.swapped_loaders = [
                {**entry, "requested": False} for entry in recipe_swaps
            ] + [{**entry, "requested": True} for entry in lora_swaps]
            # The owner's own skips ride in the same field, marked requested.
            group.bypassed_loras = skipped + group.bypassed_loras
            planned.append(group)
            submittable.append((graph, group, feeds))
            if swapped:
                loader_swaps.append((card, graph, swapped))

        unknown = sorted(set(requested) - addressed)
        if unknown and reached_inputs:
            # The rule `_apply_loras` states: a request that cannot be read
            # against the card is a request error, not a reason. A picture sent
            # to an input no card here has would otherwise be a run that never
            # read it.
            raise HTTPException(
                status_code=400,
                detail=(
                    "This workflow has no picture input "
                    + ", ".join(f"{label}/{name}" for label, name in unknown)
                    + "."
                ),
            )

        unknown_skips = [
            f"{item.field} on node {item.node_id}"
            for item in body.skip_loras
            if (item.node_id, item.field) not in skips_found
        ]
        if skips_checked and unknown_skips:
            raise HTTPException(
                status_code=400,
                detail=(
                    "This workflow has no LoRA slot "
                    f"{', '.join(unknown_skips)} to skip."
                ),
            )
        blocking = any(
            run_service.blocks_batch(
                [run_service.Reason(r["code"]) for r in group.reasons],
                allow_unchecked=body.allow_unchecked,
            )
            for group in planned
        )
        if blocking:
            # A missing model blocks the WHOLE batch, mixed or not: installing
            # it is a trip away from the keyboard, and queueing the rest would
            # leave the owner repeating the gesture to catch what was skipped.
            for group in planned:
                group.runs = 0
                # Including the groups that WOULD have run: nothing is
                # submitted now, so "the run goes ahead without this LoRA" is
                # no longer true of any of them.
                for entry in run_service.REPAIRS:
                    setattr(group, entry.report, [])
                group.swapped_loaders = []
            submittable = []
            loader_swaps = []
        total = sum(group.runs for group in planned)
        if total > MAX_RUNS_PER_REQUEST:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"{total} runs is more than one request starts; at most "
                    f"{MAX_RUNS_PER_REQUEST}."
                ),
            )
        if downloads_help:
            _mark_live_downloads(planned, comfyui_url, object_info)
        else:
            _mark_not_on_cloud(planned, _hub())
        # Every group, not only a blocked batch: the notice's wording without
        # the mark is "in neither PixlStash nor ComfyUI".
        _mark_shelf_copies(planned, _hub())
        return Plan(
            body=body,
            groups=planned,
            submittable=submittable,
            comfyui_url=comfyui_url,
            object_info=object_info,
            object_info_error=object_info_error,
            files=_upload_files(submittable, _masked(body)),
            loader_swaps=loader_swaps,
            built=built,
        )

    @router.post(
        "/workflows/run/preflight",
        summary="Check what a run would do",
        description=(
            "The same body as POST /workflows/run, submitting nothing. Every "
            "card the request resolves to comes back with the reasons it would "
            "not run: comfyui_not_configured, comfyui_unreachable, ui_format, "
            "missing_nodes, missing_models, a1111, picture_input_unfilled, "
            "no_lora_loader, pixlstash_nodes, no_save_node, no_runnable_source, "
            "lora_not_skippable, stage_not_skippable, missing_choices, "
            "unwired_inputs (a required input with nothing connected to it), "
            "pack_outdated, models_downloading (a model the graph names "
            "that PixlStash is still downloading, with its percent). "
            "A group runs when its reasons are empty - or when the only ones "
            "left are an uninspectable ComfyUI the body said allow_unchecked "
            "to. A LoRA this ComfyUI does not have is NOT among them: its "
            "loader is taken out of the graph and named in bypassed_loras, "
            "which is a fact about the run rather than a reason against it; "
            "so is unplaced_loras, a saved recipe's LoRA the workflow has no "
            "slot for or the shelf cannot identify. skip_loras names slots "
            "this run goes without: each loader is bypassed on the run's copy "
            "and reported in bypassed_loras with requested true, and one that "
            "cannot be skipped without dropping another LoRA is "
            "lora_not_skippable. skip_stages names optional stages (upscale, "
            "face_detailer, seed_variance, intermediate_save) this run goes without; a card whose stage cannot "
            "be taken out is stage_not_skippable. missing_choices names each "
            "sampler_name or scheduler this ComfyUI does not list, with its "
            "options and a replacement (euler, simple) to send back in choices. "
            "Likewise a custom seed node this ComfyUI "
            "lacks (rgthree's Seed and its kin) is replaced by the run's own "
            "seed and named in replaced_nodes, where every input it fed is one "
            "the seed pass writes; so is a plain text node (Text Multiline, "
            "CR Text, Textbox, PrimitiveStringMultiline), its string inlined. A "
            "body that cannot be interpreted against the card answers "
            "400/404/422 here exactly as it does on the run, so the two never "
            "disagree."
        ),
        response_model=RunPreflight,
    )
    def preflight_run(
        request: Request,
        body: RunRequest = Body(...),
        cached: bool = Query(
            False,
            description=(
                "Answer from ComfyUI's object_info as last read, up to a "
                "minute ago, instead of reading it again. For a screen that "
                "only shows the answer; a check made before a run leaves it "
                "off."
            ),
        ),
    ):
        server.auth.ensure_secure_when_required(request)
        plan = _plan(request, body, cached=cached)
        return RunPreflight(
            # `ok` is "the run would submit everything this resolved to", which
            # is not "no group has a reason": a group the owner consented to
            # running unchecked carries its reason AND runs.
            ok=bool(plan.submittable) and len(plan.submittable) == len(plan.groups),
            runs=sum(g.runs for g in plan.groups),
            groups=plan.groups,
        )

    @router.post(
        "/workflows/run",
        summary="Run a workflow",
        description=(
            "Runs what picture_ids, saved_recipe_id or workflow_id names; a "
            "workflow_id (or a target, which runs that workflow instead over "
            "the pictures selected) runs its base graph with its default "
            "recipe applied under the request. With several pictures and no "
            "target the server groups them by each picture's recipe. count "
            "submits that many runs of each, seed_mode is new, keep or fixed, "
            "and prompt/negative/loras/values are overrides applied to the "
            "graph at run time and never written back into it. inputs fills "
            "the graph's picture inputs; with exactly one left open by the "
            "workflow's pins and stored setup, the selection fills it unasked and "
            "the run repeats once per selected picture. replay: true says the "
            "one picture named is the workflow's own output, so a picture input "
            "takes what that picture was made from where the library still "
            "holds it. Pictures are uploaded "
            "into ComfyUI's input folder only after every refusal is decided. "
            "New runs are NOT stacked with their source unless stack: true, "
            "and a run over a selection stacks each output with the picture it "
            "read. A missing model "
            "blocks the whole batch. See /workflows/run/preflight for the "
            "reason codes. allow_unchecked consents to running a graph the "
            "server could not inspect and must be the literal JSON true: any "
            "other spelling is a 422, and the camelCase allowUnchecked the "
            "retired run_recipe also took is not a field here, so sending it "
            "consents to nothing."
        ),
        response_model=RunResult,
    )
    def run_workflow(request: Request, body: RunRequest = Body(...)):
        server.auth.ensure_secure_when_required(request)
        # As the caller sent it: the plan fills the default recipe in under it.
        asked = body
        plan = _plan(request, body)
        body, groups = plan.body, plan.groups
        if not plan.submittable:
            return RunResult(status="refused", runs=0, groups=groups, prompts=[])

        # The consent rule is enforced in `_plan` and nowhere else, so the dry
        # run and the run answer identically: without `allow_unchecked` an
        # uninspectable ComfyUI blocks the batch and nothing reaches here.
        comfyui_url = plan.comfyui_url
        object_info = plan.object_info

        destination = (
            body.destination.model_dump(exclude_none=True) if body.destination else None
        ) or None
        prompts: list[dict] = []
        try:
            _submit_every(
                request, plan, body, comfyui_url, object_info, destination, prompts
            )
        except Exception as exc:
            if not prompts:
                raise
            # Earlier runs are already queued in ComfyUI and importing, so they
            # are returned for the client to follow rather than lost behind a
            # 500. The same choice the shipped run route makes, and for the
            # same reason: a prompt id nobody was told about is a generation
            # the owner cannot find, cancel or attribute.
            #
            # `Exception` and not `HTTPException`: what the queued work costs
            # does not depend on which layer failed, and a prompt lost to an
            # unexpected error is lost just as thoroughly. Logged with the
            # traceback, because swallowing the type is exactly how a real bug
            # would hide here.
            logger.exception(
                "[workflows] Run stopped after %d of its submissions: %s",
                len(prompts),
                exc,
            )
            return RunResult(
                status="partial",
                runs=len(prompts),
                groups=groups,
                prompts=prompts,
                error=str(getattr(exc, "detail", None) or exc),
            )
        _keep_run_changes(asked, groups, prompts)
        return RunResult(
            status="success", runs=len(prompts), groups=groups, prompts=prompts
        )

    def _upscale_graph(upload_name: str, upscale: RunUpscale, model: str | None):
        """The graph that upscales one uploaded picture: load, upscale, save.

        The run stage's own nodes (:func:`run_service.add_upscale`) behind a
        picture loader, so both ways in upscale alike.
        """
        graph = {
            "1": {"class_type": "LoadImage", "inputs": {"image": upload_name}},
            "2": {
                "class_type": "SaveImage",
                "inputs": {"filename_prefix": "PixlStash-upscale", "images": ["1", 0]},
            },
        }
        run_service.add_upscale(graph, upscale.factor, model)
        return graph

    @router.post(
        "/workflows/upscale/preflight",
        summary="What an upscale of pictures would start from",
        description=(
            "Each picture's size and whether the run that made it upscaled it "
            "already, so a second upscale is a choice rather than an accident. "
            "Submits nothing."
        ),
        response_model=UpscalePreflight,
    )
    def preflight_upscale(request: Request, body: UpscaleRequest = Body(...)):
        server.auth.ensure_secure_when_required(request)
        sizes = read_picture_sizes(server.vault, body.picture_ids)
        pictures = []
        for picture_id in body.picture_ids:
            width, height = sizes.get(picture_id, (None, None))
            own = _embedded_graph(picture_id)
            pictures.append(
                UpscalePicture(
                    picture_id=picture_id,
                    width=width,
                    height=height,
                    upscaled=bool(own) and run_service.has_upscale(own),
                )
            )
        return UpscalePreflight(pictures=pictures)

    @router.post(
        "/item-sheets/prompt/embellish",
        summary="Rewrite a prompt richer with a workflow's own LLM",
        description=(
            "Runs the text encoder *loader* loads (a workflow's CLIPLoader whose "
            "encoder is a chat LLM, such as Krea 2's Qwen3-VL) through "
            "ComfyUI's Generate Text node, asked to rewrite *prompt* richer "
            "while keeping every fact it gives, and answers with the rewrite. "
            "A file this ComfyUI does not list is loaded off the shelf, as a "
            "run loads it. 409 when the loader cannot run as an LLM or ComfyUI "
            "wrote nothing; 502 when ComfyUI refused or stopped answering."
        ),
        response_model=Embellished,
    )
    def embellish_prompt(request: Request, payload: EmbellishRequest):
        server.auth.ensure_secure_when_required(request)
        comfyui_url = _comfyui_url(_user(request))
        object_info = _require_object_info(
            _read_object_info(comfyui_url), "to embellish the prompt"
        )
        try:
            text = prompt_llm.embellish(
                comfyui_url,
                payload.loader.model_dump(),
                payload.prompt,
                prepare=lambda graph: _swap_in_shelf_loaders(
                    request, "embellish", graph, object_info
                ),
                ask_id=payload.ask_id,
                scope=request.state.library_lease.library_uuid,
            )
        except prompt_llm.PromptLlmUnavailable as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return Embellished(prompt=text)

    @router.post(
        "/item-sheets/prompt/embellish/{ask_id}/stop",
        summary="Stop a prompt rewrite",
        description=(
            "Stops the rewrite POST /item-sheets/prompt/embellish was asked "
            "for with this ask_id in this library: taken off ComfyUI's queue, "
            "or interrupted while it writes. That request then answers 409. "
            "stopped is false when no such rewrite is being asked for: it "
            "ended already, or another library asked for it."
        ),
        response_model=EmbellishStopped,
    )
    def stop_embellish(request: Request, ask_id: str):
        server.auth.ensure_secure_when_required(request)
        return EmbellishStopped(
            stopped=prompt_llm.stop(
                ask_id, scope=request.state.library_lease.library_uuid
            )
        )

    def _figures_status() -> FiguresStatus:
        return FiguresStatus(**figure_extra.status(), running=figure_shoot.running())

    @router.get(
        "/studio/figures",
        summary="Whether the Studio's 3D-figure route can shoot",
        description=(
            "Whether the packages the Qwen-Image 2.1 3D-figure route needs (the "
            "Anny body model and the RTMW pose detector) are installed or being "
            "installed, the last install's error, about how much they add, and "
            "whether a shoot is running."
        ),
        response_model=FiguresStatus,
    )
    def figures_status(request: Request):
        server.auth.ensure_secure_when_required(request)
        return _figures_status()

    @router.post(
        "/studio/figures/install",
        summary="Install the Studio's 3D-figure packages",
        description=(
            "Starts installing the pinned packages the 3D-figure route needs "
            "into PixlStash's own data folder, in the background: wheels only, "
            "each checked against its published hash, none of their "
            "dependencies (PixlStash has them). Answers the status at once; "
            "poll GET /studio/figures. Runs pip on this computer, so the local "
            "owner only."
        ),
        response_model=FiguresStatus,
    )
    def install_figures(request: Request):
        server.auth.ensure_secure_when_required(request)
        figure_extra.start_install()
        return _figures_status()

    @router.post(
        "/studio/scenes/{scene_id}/figure-shoot",
        summary="Shoot a scene with the 3D-figure route",
        description=(
            "Starts one still of the scene with the Qwen-Image 2.1 3D-figure "
            "route, in the background: the room read (once per location), a 3D "
            "figure per cast member on their box's feet, the depth guide, the "
            "words by fixed code, the render, a face edit per person and the "
            "location's grain. The finished picture becomes one of the scene's "
            "takes; nothing in between reaches the library. Poll GET "
            "/studio/figure-shoots/{job_id}. 409 when the packages are not "
            "installed, a shoot is running or ComfyUI cannot be read; 422 when "
            "the scene is not ready (no location picture, no cast, more than "
            "nine people, someone with no box or no reference picture)."
        ),
        response_model=FigureShootStarted,
    )
    def start_figure_shoot(request: Request, scene_id: int):
        server.auth.ensure_secure_when_required(request)
        if not figure_extra.activate():
            raise HTTPException(
                status_code=409,
                detail="Install the 3D figure packages first.",
            )
        vault = server.vault

        def read(session):
            scene = session.get(Scene, scene_id)
            if scene is None:
                raise HTTPException(status_code=404, detail="No scene with that id.")
            return figure_shoot.plan_scene(session, vault, scene)

        try:
            plan = studio_db.run_read(vault, read)
        except figure_shoot.NotReady as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        comfyui_url = _comfyui_url(_user(request))
        object_info = _require_object_info(
            _read_object_info(comfyui_url), "to shoot with the 3D figures"
        )
        render = figure_graphs.template(figure_graphs.RENDER)
        face = figure_graphs.template(figure_graphs.FACE_EDIT)
        _swap_in_shelf_loaders(request, "studio-figures", render, object_info)
        _swap_in_shelf_loaders(request, "studio-figures", face, object_info)
        try:
            job_id = figure_shoot.start(
                PinnedVaultServer(server, vault), plan, comfyui_url, render, face
            )
        except figure_shoot.Busy as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return FigureShootStarted(job_id=job_id)

    @router.get(
        "/studio/figure-shoots/{job_id}",
        summary="How a 3D-figure shoot is going",
        description=(
            "The step a 3D-figure shoot is on, or how it ended: done with the "
            "take's picture_id, or failed with the reason. notes say what the "
            "route decided on its own or what the owner should look at, such as "
            "a person nudged off furniture or a box with no floor under it. "
            "Kept in memory, so a restart answers 404."
        ),
        response_model=FigureShootJob,
    )
    def figure_shoot_job(request: Request, job_id: str):
        server.auth.ensure_secure_when_required(request)
        found = figure_shoot.job(job_id)
        if found is None:
            raise HTTPException(
                status_code=404, detail="No 3D figure shoot with that id."
            )
        return found

    @router.post(
        "/workflows/upscale",
        summary="Upscale pictures",
        description=(
            "Upscales each picture in ComfyUI by upscale.factor, through the "
            "shelf's upscale model upscale.model_sha256 and a Lanczos resize, "
            "or the resize alone without one. Each result goes first in its "
            "picture's stack, as its new cover. One run per picture, followed "
            "as any run is (GET /workflows/runs/{prompt_id})."
        ),
        response_model=RunResult,
    )
    def upscale_pictures(request: Request, body: UpscaleRequest = Body(...)):
        server.auth.ensure_secure_when_required(request)
        comfyui_url = _comfyui_url(_user(request))
        object_info = _require_object_info(
            _read_object_info(comfyui_url), "to upscale these pictures"
        )
        model = _shelf_upscaler(_hub(), body.upscale.model_sha256)
        # Every picture checked before anything is uploaded or queued.
        files = _picture_files(body.picture_ids, set(body.picture_ids))
        pixels_of = read_picture_pixels(server.vault, body.picture_ids)
        library = request.state.library_lease
        label = f"Upscale {body.upscale.factor:g}x"
        batches: dict[str | None, str] = {}
        prompts: list[dict] = []
        try:
            for picture_id in body.picture_ids:
                path, upload_name = files[picture_id]
                uploaded = _upload_image_to_comfyui(comfyui_url, path, upload_name)
                graph = _upscale_graph(uploaded, body.upscale, model)
                _swap_in_shelf_loaders(request, "upscale", graph, object_info)
                stack_id = stack_for_picture(server.vault, picture_id)
                if stack_id:
                    _tag_for_stack(graph, stack_id, picture_id)
                poll_kwargs = {
                    "view_context": None,
                    "origin_generation": library.generation,
                    "origin_library_uuid": library.library_uuid,
                    "run_workflow_id": None,
                    "run_workflow_version": None,
                    "workflow_id": None,
                    "lora_character_ids": [],
                    "label": label,
                    "vram_pixels": vram_history.run_pixels(
                        graph, [pixels_of.get(picture_id)]
                    ),
                }
                prompts.append(
                    _queue_run(
                        comfyui_url,
                        graph,
                        _extract_output_node_ids(graph, {}),
                        stack_id,
                        picture_id,
                        poll_kwargs,
                        batches,
                    )
                )
        except Exception as exc:
            if not prompts:
                raise
            # As `run_workflow`: the ones already queued are answered, not lost.
            logger.exception(
                "[workflows] Upscale stopped after %d of %d pictures: %s",
                len(prompts),
                len(body.picture_ids),
                exc,
            )
            return RunResult(
                status="partial",
                runs=len(prompts),
                prompts=prompts,
                error=str(getattr(exc, "detail", None) or exc),
            )
        return RunResult(status="success", runs=len(prompts), prompts=prompts)

    @router.get(
        "/workflows/runs/{prompt_id}",
        summary="How a run ended",
        description=(
            "One run POST /workflows/run submitted, by the run_id or the "
            "prompt_id it answered with: waiting (held by PixlStash until the "
            "GPU has room), running, completed (with the pictures it added) "
            "or failed, with the message the app shows - the node that failed "
            "and why. stopped marks a failed run that was interrupted or "
            "taken off ComfyUI's queue. Kept in memory for the most recent "
            "runs only, so a restart, or enough later runs, answers 404; so "
            "does a run started in another library."
        ),
        response_model=RunOutcome,
    )
    def run_outcome_of(request: Request, prompt_id: str):
        server.auth.ensure_secure_when_required(request)
        outcome = run_outcome(prompt_id)
        # A run of another library: its picture ids name other pictures here.
        started_in = (outcome or {}).get("library_uuid")
        if started_in and started_in != request.state.library_lease.library_uuid:
            outcome = None
        if outcome is None:
            raise HTTPException(
                status_code=404,
                detail="No run with that prompt id is being followed.",
            )
        return outcome

    @router.delete(
        "/workflows/runs",
        summary="Clear the finished runs",
        description=(
            "Forget the runs of this library that have ended, as the Tasks "
            "tab's Finished group lists them (`GET /workers/progress`, "
            "`finished`), each with the changes its workflow kept from it, as "
            "`DELETE /workflows/runs/{run_id}` does one."
        ),
        response_model=RunsCleared,
    )
    def clear_finished_runs(request: Request):
        server.auth.ensure_secure_when_required(request)
        cleared, workflow_ids = run_log.forget_finished(
            _hub(), request.state.library_lease.library_uuid
        )
        if workflow_ids:
            _announce(request, workflow_ids, "changed")
        return RunsCleared(cleared=cleared)

    @router.delete(
        "/workflows/runs/{run_id}",
        summary="Dismiss a finished run",
        description=(
            "Forget one finished run, by the `id` the Finished group lists it "
            "under, and with it the changes its workflow kept from it, which "
            "can then no longer be saved (each picture's recipe still holds "
            "them). `workflow_id` names that workflow, null when the run kept "
            "none. A run already forgotten clears nothing."
        ),
        response_model=RunsCleared,
    )
    def dismiss_run(request: Request, run_id: str):
        server.auth.ensure_secure_when_required(request)
        gone, workflow_id = run_log.forget(
            _hub(), run_id, request.state.library_lease.library_uuid
        )
        if workflow_id is not None:
            _announce(request, [workflow_id], "changed")
        return RunsCleared(cleared=1 if gone else 0, workflow_id=workflow_id)

    @router.post(
        "/workflows/runs/{run_id}/stop",
        summary="Stop one run",
        description=(
            "Stop the one run named, by its run_id or prompt_id, and no other: "
            "held by PixlStash it is cancelled, queued in ComfyUI it is taken "
            "off the queue, drawing it is interrupted. It then ends as a "
            "failed run with `stopped` set. A run that already ended stops "
            "nothing; one PixlStash does not know, or another library's, "
            "answers 404."
        ),
        response_model=RunStopped,
    )
    def stop_run(request: Request, run_id: str):
        server.auth.ensure_secure_when_required(request)
        outcome = run_outcome(run_id)
        started_in = (outcome or {}).get("library_uuid")
        if outcome is None or (
            started_in and started_in != request.state.library_lease.library_uuid
        ):
            raise HTTPException(
                status_code=404, detail="No run with that id is being followed."
            )
        return RunStopped(stopped=cancel_runs([run_id]))

    def _full_size(plan: Plan) -> set[int]:
        """The pictures a run takes as they are: each graph's selection and the
        picture of its first input, which is what it edits, crops and sizes its
        canvas by. Every other picture is a reference."""
        return {
            picture_id
            for _graph, group, feeds in plan.submittable
            for picture_id in [*group.picture_ids, *(f.picture_id for f in feeds[:1])]
            if picture_id is not None
        }

    def _upload_reference(plan: Plan, path: str, upload_name: str) -> str:
        """Upload a reference picture no larger than ``REFERENCE_MAX_PIXELS``.

        One PIL cannot read goes up as it is, as every picture did before the
        cap: ComfyUI may read what PIL here cannot, and a refusal now would
        come after other pictures are already up.
        """
        if (mimetypes.guess_type(path)[0] or "").startswith("image/"):
            with tempfile.TemporaryDirectory() as scratch:
                shrunk = os.path.join(scratch, upload_name)
                try:
                    if write_reference_picture(path, shrunk):
                        return _upload_image_to_comfyui(
                            plan.comfyui_url, shrunk, upload_name
                        )
                except UNREADABLE_PICTURE as exc:
                    logger.warning(
                        "Reference %s cannot be read to shrink it, so it goes "
                        "to ComfyUI at full size: %s",
                        path,
                        exc,
                    )
        return _upload_image_to_comfyui(plan.comfyui_url, path, upload_name)

    def _upload_planned(plan: Plan, picture_id: int) -> str:
        """Upload one of ``plan.files`` to ComfyUI, answering the name it loads by.

        The picture a selection is drawn on goes up with the selection's mask
        in its alpha channel (``write_masked_picture``), never as its file.
        """
        path, upload_name = plan.files[picture_id]
        masked = _masked(plan.body)
        if not masked or picture_id != masked[0]:
            if picture_id in _full_size(plan):
                return _upload_image_to_comfyui(plan.comfyui_url, path, upload_name)
            return _upload_reference(plan, path, upload_name)
        with tempfile.TemporaryDirectory() as scratch:
            with_mask = os.path.join(scratch, upload_name)
            try:
                write_masked_picture(plan.body.selection, path, with_mask)
            except UNREADABLE_PICTURE as exc:
                logger.warning(
                    "Picture %s (%s) cannot carry a selection's mask: %s",
                    picture_id,
                    path,
                    exc,
                )
                raise HTTPException(
                    status_code=415,
                    detail=(
                        f"Picture {picture_id} cannot be read as an image, so "
                        "a selection cannot be drawn on it."
                    ),
                ) from exc
            return _upload_image_to_comfyui(plan.comfyui_url, with_mask, upload_name)

    def _upload_every(plans: list[Plan]) -> list[dict[int, str]]:
        """Upload what each of *plans* feeds: ``{picture_id: name}`` per plan.

        Each distinct upload once, so a reference every face of a run reads
        goes up once and only the masked pictures differ.
        """
        names: dict[str, str] = {}
        uploads: list[dict[int, str]] = []
        for plan in plans:
            masked = _masked(plan.body)
            # The masked picture first: it is the one upload that can be refused
            # (a file that is not a picture), and nothing should be up before it.
            masked_picture_id = masked[0] if masked else None
            uploaded: dict[int, str] = {}
            for picture_id in sorted(
                plan.files, key=lambda picture_id: picture_id != masked_picture_id
            ):
                name = plan.files[picture_id][1]
                if name not in names:
                    names[name] = _upload_planned(plan, picture_id)
                uploaded[picture_id] = names[name]
            uploads.append(uploaded)
        return uploads

    def _fill_feeds(
        plan: Plan,
        graph: dict,
        feeds: list[Feed],
        uploaded: dict[int, str],
        selected: int | None,
    ) -> None:
        """Write each feed's picture into *graph*'s loaders, in place.

        *selected* is this submission's picture of the group's selection.
        """
        masked = _masked(plan.body)
        for feed in feeds:
            picture_id = feed.picture_id if feed.picture_id is not None else selected
            # The picture a selection is drawn on loads as an upload
            # even where a PixlStash loader would fetch it by id.
            by_id = feed.by_id and not (masked and picture_id == masked[0])
            if feed.by_id and not by_id:
                for target in feed.targets:
                    loader = workflow_bindings.target_node(graph, target.get("path"))
                    if loader in graph:
                        # Same outputs in the same order: IMAGE, MASK.
                        graph[loader] = {
                            **graph[loader],
                            "class_type": "LoadImage",
                            "inputs": {"image": uploaded[picture_id]},
                        }
                continue
            value = str(picture_id) if by_id else uploaded[picture_id]
            for target in feed.targets:
                workflow_bindings.fill(
                    graph,
                    {workflow_bindings.IMAGE: [target]},
                    {workflow_bindings.IMAGE: value},
                )
                loader = workflow_bindings.target_node(graph, target.get("path"))
                if by_id and loader in graph:
                    # With the id and never apart from it: whose it
                    # is, for whoever reads this graph back out of
                    # the picture (`own_picture_ids`).
                    graph[loader]["inputs"][PICTURE_LOADER_LIBRARY] = (
                        _library_uuid() or ""
                    )

    def _submit_every(
        request: Request,
        plan: Plan,
        body: RunRequest,
        comfyui_url: str,
        object_info: dict | None,
        destination: dict | None,
        prompts: list[dict],
    ) -> None:
        """Queue every planned run, appending each prompt id AS it is accepted.

        ``prompts`` is the caller's list and is written to in place on purpose:
        a failure half way through has already put work into ComfyUI's queue,
        and the caller needs to know which.

        **Uploads happen here and nowhere else**, after every refusal in
        ``_plan`` is in, and all of them before the first submission: each
        distinct picture once per request however many runs read it, so an
        upload that fails has queued nothing.
        """
        skin_detail_spec = None
        if body.skin_detail:
            try:
                skin_detail_spec = json.loads(body.skin_detail)
            except (ValueError, RecursionError) as exc:
                raise HTTPException(
                    status_code=422,
                    detail="skin_detail must be the skin-detail people spec, as JSON.",
                ) from exc
            if not isinstance(skin_detail_spec, dict):
                raise HTTPException(
                    status_code=422,
                    detail="skin_detail must be a JSON object keyed by person id.",
                )
        faces = [plan, *plan.more_faces]
        uploads = _upload_every(faces)
        # How large each picture put in is: what a run's VRAM need is sized by.
        pixels_of = read_picture_pixels(
            server.vault,
            sorted(
                {
                    picture_id
                    for _graph, group, feeds in plan.submittable
                    for picture_id in [
                        *group.picture_ids,
                        *(feed.picture_id for feed in feeds),
                    ]
                    if picture_id is not None
                }
            ),
        )
        # Here, not in `_plan`: a preflight submits nothing, and the graphs
        # are final.
        for card, graph, swapped in plan.loader_swaps:
            _record_loader_swaps(card, graph, swapped)
        saved_over = workflow_versions.saved_over_ids(_hub())
        # The batch each workflow's runs are, for the Tasks tab's Finished
        # row: the first run's id, by workflow (`run_log`).
        batches: dict[str | None, str] = {}
        # What a run nobody named is called: its workflow, as the grid shows it
        # (a generated name needs the models, `Krea 2: Text to Image`).
        names = (
            {}
            if body.label
            else _display_names(
                read_grid(_hub(), server.vault, manual_models=_manual_models).figures
            )
        )
        for graph, group, feeds in plan.submittable:
            output_node_ids = _extract_output_node_ids(graph, {})
            # The same finder `replace_missing_seed_nodes` checked its literals
            # against: a replaced seed node is only safe because this writes
            # every input it inlined.
            seed_targets = run_service.run_seed_targets(graph, object_info)
            # A manual workflow's run is filed on it, and so is the run of an
            # automatic workflow the owner has saved over (rule 5 of #1846):
            # its graph is its own now, and a picture made with it may reduce
            # to another core or family than the one its id was read from.
            run_workflow_id = (
                group.workflow_id
                if (group.workflow_id or "").startswith(MANUAL_PREFIX)
                or group.workflow_id in saved_over
                # A graph once per face reduces to a workflow nobody has.
                or plan.more_faces
                else None
            )
            run_workflow_version = group.workflow_version if run_workflow_id else None
            if body.character_ids is not None:
                lora_character_ids = body.character_ids
            else:
                lora_character_ids = list(
                    dict.fromkeys(
                        person
                        for face in faces
                        for person in _lora_people(
                            face.submittable[0][0] if plan.more_faces else graph,
                            object_info,
                        )
                    )
                ) or ([body.character_id] if body.character_id is not None else [])
            # A selection feeding an input is the run's repeat axis: one pass
            # per picture, each its own source and, with `stack`, its own
            # stack. Otherwise one pass, and the group's first picture is the
            # source, as a run of a card has always stacked.
            per_picture = any(feed.picture_id is None for feed in feeds)
            passes = group.picture_ids if per_picture else group.picture_ids[:1]
            label = body.label or (
                # One graph, read from one of the pictures it is run for and
                # not fed them, with that picture's seed: the picture again.
                "Clone picture"
                if body.seed_mode == "keep"
                and not per_picture
                and group.source_picture_id in group.picture_ids
                else names.get(group.workflow_id)
            )
            if (
                body.seed_mode == "keep"
                and not per_picture
                and len(group.picture_ids) == 1
            ):
                # One picture's recipe: the seed to keep is that picture's. The
                # graph that runs is the workflow's, whose own seed is a saved
                # document's (none) or its best picture's.
                for kept in [graph, *(f.submittable[0][0] for f in plan.more_faces)]:
                    _keep_seeds_of(
                        kept,
                        run_service.run_seed_targets(kept, object_info),
                        group.picture_ids[0],
                        object_info,
                    )
            for selected in passes or [None]:
                # Hoisted out of the loop below: it is a WRITE task, idempotent,
                # and `count` runs of one pass all land in the one stack.
                source_id = selected if body.stack else None
                stack_id = (
                    stack_for_picture(server.vault, source_id)
                    if source_id is not None
                    else None
                )
                filled = deepcopy(graph)
                _fill_feeds(plan, filled, feeds, uploads[0], selected)
                face_nodes = None
                if plan.more_faces:
                    graphs = [filled]
                    for face, names_of in zip(plan.more_faces, uploads[1:]):
                        own_graph, _group, own_feeds = face.submittable[0]
                        own_graph = deepcopy(own_graph)
                        _fill_feeds(face, own_graph, own_feeds, names_of, selected)
                        graphs.append(own_graph)
                    filled, face_nodes = _chained(plan, graphs)
                    output_node_ids = face_nodes[-1:]
                    seed_targets = run_service.run_seed_targets(filled, object_info)
                if stack_id:
                    _tag_for_stack(filled, stack_id, source_id)
                _tag_for_workflow(filled, run_workflow_id)
                fed_pixels = [
                    pixels_of.get(
                        feed.picture_id if feed.picture_id is not None else selected
                    )
                    for feed in feeds
                ]
                for _ in range(body.count):
                    instance = deepcopy(filled)
                    if body.seed_mode == "fixed":
                        apply_seeds(instance, seed_targets, body.seed)
                    elif body.seed_mode == "new":
                        apply_seeds(instance, seed_targets, None)
                    pixels = vram_history.run_pixels(instance, fed_pixels)
                    library = request.state.library_lease
                    poll_kwargs = {
                        "skin_detail": skin_detail_spec,
                        "hold": body.hold,
                        "view_context": destination,
                        "origin_generation": library.generation,
                        "origin_library_uuid": library.library_uuid,
                        "run_workflow_id": run_workflow_id,
                        "run_workflow_version": run_workflow_version,
                        "workflow_id": group.workflow_id,
                        "lora_character_ids": lora_character_ids,
                        "label": label,
                        "vram_pixels": pixels,
                        "face_nodes": face_nodes,
                    }
                    prompts.append(
                        _queue_run(
                            comfyui_url,
                            instance,
                            output_node_ids,
                            stack_id,
                            source_id,
                            poll_kwargs,
                            batches,
                        )
                    )

    def _queue_run(
        comfyui_url: str,
        instance: dict,
        output_node_ids,
        stack_id,
        source_id,
        poll_kwargs: dict,
        batches: dict,
    ) -> dict:
        """Queue one run: submitted now where the GPU has room, else held.

        Answers its ``{workflow_id, run_id, prompt_id, status}``. *batches* is
        the request's first run id by workflow, for the Tasks tab's Finished
        row (``run_log``).
        """
        workflow_id = poll_kwargs["workflow_id"]
        label = poll_kwargs["label"]
        pixels = poll_kwargs["vram_pixels"]
        library_uuid = poll_kwargs["origin_library_uuid"]
        run_id = new_run_id()
        vram_lease, model_set = _vram_lease(
            comfyui_url, instance, workflow_id, label, run_id, pixels
        )
        # Before it can end: an ending settles the row it finds.
        _log_queued(
            run_id,
            batches.setdefault(workflow_id, run_id),
            workflow_id,
            label,
            library_uuid,
        )
        if vram_lease.state is LeaseState.GRANTED:
            # The common case: room now, so submitted inline
            # exactly as before, and ComfyUI's validation answer
            # still reaches this response.
            try:
                prompt_id = _dispatch_run(
                    comfyui_url,
                    instance,
                    output_node_ids,
                    stack_id,
                    source_id,
                    run_id,
                    vram_lease,
                    model_set,
                    poll_kwargs,
                )
            except BaseException as exc:
                vram_lease.release()
                # ComfyUI refused it (a 502 with its validation
                # answer) or it never got there: an ending, so
                # its Finished row is not left going forever.
                record_run_outcome(
                    run_id,
                    "failed",
                    message=str(getattr(exc, "detail", None) or exc),
                    run_id=run_id,
                )
                raise
            # None: ComfyUI took it but named no prompt, which
            # `_dispatch_run` has recorded as the run's failure.
            status = "queued" if prompt_id else "failed"
        else:
            # No room: held here, not in ComfyUI's queue, and sent
            # once the arbiter grants it (`_dispatch_held_run`).
            prompt_id = None
            status = "waiting"
            try:
                cancel = hold_run(
                    run_id,
                    comfyui_url,
                    label=label,
                    workflow_id=workflow_id,
                    library_uuid=library_uuid,
                )
                threading.Thread(
                    target=_dispatch_held_run,
                    args=(
                        comfyui_url,
                        instance,
                        output_node_ids,
                        stack_id,
                        source_id,
                        run_id,
                        vram_lease,
                        model_set,
                        poll_kwargs,
                        cancel,
                    ),
                    name=f"held-run-{run_id}",
                    daemon=True,
                ).start()
            except BaseException as exc:
                # As above: a waiting lease left behind keeps the card
                # from every other tenant, and its row going forever.
                vram_lease.release()
                logger.exception(
                    "[workflows] Held run %s of %s could not be parked.",
                    run_id,
                    workflow_id,
                )
                record_run_outcome(run_id, "failed", message=str(exc), run_id=run_id)
                raise
        return {
            "workflow_id": workflow_id,
            "run_id": run_id,
            "prompt_id": prompt_id,
            "status": status,
        }

    def _log_queued(run_id, batch_id, workflow_id, label, library_uuid) -> None:
        """Note a run in the run log as it is queued. Never fails the run: the
        whole cost is its Finished row, which is logged."""
        try:
            run_log.queued(
                _hub(),
                run_id,
                batch_id,
                workflow_id,
                label or RUN_LABEL_FALLBACK,
                library_uuid,
            )
        except Exception:
            logger.exception(
                "[workflows] Run %s of %s could not be noted in the run log, so "
                "the Tasks tab will not list it under Finished.",
                run_id,
                workflow_id,
            )

    def _vram_lease(
        comfyui_url: str,
        graph: dict,
        workflow_id: str | None,
        label,
        run_id: str,
        pixels: int | None,
    ):
        """Ask the VRAM arbiter for one run's memory; ``(lease, model_set)``.

        A workflow that runs alone asks for the card to itself. One measured
        before at about this run's image size (*pixels*) asks for the largest
        of those newest peaks with headroom; one never measured there keeps
        the other heavy tenants off the card without asking anyone to free
        memory (D2), and is measured by this run.
        """
        hub = _hub()
        model_set = vram_history.model_set_of(graph)
        runs_alone = vram_history.policy(hub, workflow_id) is not None
        need = vram_history.need_mb(hub, workflow_id, model_set, pixels)
        comfyui_tenant.probe(RUN_CLIENT_ID, comfyui_url)
        name = f"ComfyUI '{label}'" if label else "ComfyUI run"
        lease = arbiter().request(
            Tenant.COMFYUI,
            name,
            need_mb=need or 0,
            kind=LeaseKind.EXCLUSIVE if runs_alone else LeaseKind.HEAVY,
            alone=need is None and not runs_alone,
            run_id=run_id,
            workflow_id=workflow_id,
        )
        if lease.state is LeaseState.WAITING:
            logger.info(
                "[workflows] Run %s of %s waits for the GPU: %s",
                run_id,
                workflow_id,
                (lease.waiting_reason or {}).get("text"),
            )
        return lease, model_set

    def _dispatch_run(
        comfyui_url: str,
        instance: dict,
        output_node_ids,
        stack_id,
        source_id,
        run_id: str,
        vram_lease,
        model_set: str,
        poll_kwargs: dict,
    ) -> str | None:
        """Submit one run to ComfyUI and follow it; its prompt id.

        Raises what ``_submit_comfyui_prompt`` raises: a 502 carrying
        ComfyUI's validation answer.
        """
        # Under the backend's own client, so ComfyUI tells the one listener
        # how far the run is (`follow_run`).
        submitted = _submit_comfyui_prompt(comfyui_url, instance, RUN_CLIENT_ID)
        prompt_id = submitted.get("prompt_id") or submitted.get("id")
        # ComfyUI accepts a prompt when ANY output validates and drops the
        # rest, naming them in `node_errors`.
        rejected = format_prompt_rejection(
            {"node_errors": submitted.get("node_errors")}
        )
        if rejected:
            logger.warning(
                "[workflows] ComfyUI dropped outputs of prompt %s: %s",
                prompt_id,
                rejected,
            )
        if not prompt_id:
            vram_lease.release()
            logger.warning(
                "[workflows] ComfyUI accepted run %s but named no prompt: %s",
                run_id,
                submitted,
            )
            # Keyed by the run id: there is no prompt id to key it by.
            record_run_outcome(
                prompt_id=run_id,
                status="failed",
                message="ComfyUI accepted the run but did not say which it was.",
                run_id=run_id,
            )
            return None
        # Before the thread, so a read straight after this answer never finds
        # the run unknown.
        follow_run(
            str(prompt_id),
            comfyui_url,
            label=poll_kwargs["label"],
            workflow_id=poll_kwargs["workflow_id"],
            library_uuid=poll_kwargs["origin_library_uuid"],
            run_id=run_id,
            faces=len(poll_kwargs.get("face_nodes") or []),
        )
        threading.Thread(
            target=_process_comfyui_outputs,
            args=(
                server,
                comfyui_url,
                str(prompt_id),
                output_node_ids,
                stack_id,
                source_id,
            ),
            kwargs={
                **poll_kwargs,
                "rejected": rejected,
                "vram_lease": vram_lease,
                "vram_model_set": model_set,
            },
            daemon=True,
        ).start()
        return str(prompt_id)

    def _dispatch_held_run(
        comfyui_url: str,
        instance: dict,
        output_node_ids,
        stack_id,
        source_id,
        run_id: str,
        vram_lease,
        model_set: str,
        poll_kwargs: dict,
        cancel: threading.Event,
    ) -> None:
        """Wait for a held run's lease, then submit it as ``_dispatch_run`` does.

        A run cancelled meanwhile (an abort, the lease's cancel) is never sent.
        ComfyUI refusing the graph now becomes the run's failure, with
        ComfyUI's own words, since the request that asked for it has long been
        answered.
        """
        try:
            granted = vram_lease.wait(cancel)
            if not granted or not claim_held_run(run_id):
                logger.info(
                    "[workflows] Held run %s was cancelled before it started", run_id
                )
                vram_lease.release()
                return
            _dispatch_run(
                comfyui_url,
                instance,
                output_node_ids,
                stack_id,
                source_id,
                run_id,
                vram_lease,
                model_set,
                poll_kwargs,
            )
        except Exception as exc:
            vram_lease.release()
            message = str(getattr(exc, "detail", None) or exc)
            logger.warning(
                "[workflows] Held run %s could not be submitted once it had room: %s",
                run_id,
                message,
                exc_info=not isinstance(exc, HTTPException),
            )
            record_run_outcome(run_id, "failed", message=message, run_id=run_id)
            announce = getattr(server, "vault", None)
            if announce is not None:
                _emit_comfyui_failure_progress(
                    server, run_id, message, workflow_id=poll_kwargs["workflow_id"]
                )

    def _keep_seeds_of(
        graph: dict, targets: list[dict], picture_id: int, object_info: dict | None
    ) -> None:
        """Write the seeds *picture_id* was made with into *graph*'s seed inputs.

        By node id and input, so a graph with several samplers gets each its
        own seed back: a "new" run draws one per input. An input the picture's
        graph numbers otherwise takes the picture's first seed, the one its
        recipe shows. A picture with no seed to read leaves the graph's own,
        logged.
        """
        own = _embedded_graph(picture_id, object_info)
        made_with = run_service.run_seed_targets(own, object_info) if own else []
        if not made_with:
            logger.warning(
                "[workflows] Picture %s has no seed to read, so its run keeps "
                "the seed of the workflow's graph.",
                picture_id,
            )
            return
        seeds = {(t["node_id"], t["field"]): t["value"] for t in made_with}
        for target in targets:
            address = (target["node_id"], target["field"])
            apply_seeds(graph, [target], seeds.get(address, made_with[0]["value"]))

    def _tag_for_stack(graph: dict, stack_id: int, source_id: int) -> None:
        """Tag the save node so its outputs join the source's stack however they
        arrive.

        ``_process_comfyui_outputs`` stacks what IT imports; a ComfyUI output
        folder the owner also watches can import the file first, and then
        only the tag in its name says where it belongs. The retired run route
        did both for the same reason.

        Each save node keeps its OWN prefix under the tag, so a graph saving
        `out` and `preview` still saves two sets of files. A prefix that is
        wired from another node is left alone: overwriting it drops the link.
        """
        if not _tag_save_nodes(
            graph, lambda own: build_stack_filename_prefix(own, stack_id, source_id)
        ):
            logger.warning(
                "[workflows] No save node to tag for stack %s (source %s); "
                "its outputs join the stack only if this run imports them.",
                stack_id,
                source_id,
            )

    def _tag_for_workflow(graph: dict, workflow_id: str | None) -> None:
        """Tag the save node so its outputs are filed on the manual workflow
        that ran however they arrive (#1688), as ``_tag_for_stack`` places them.

        Every run first drops a tag the graph inherited (one replayed from an
        earlier run's output carries it), so an automatic run's outputs, with
        *workflow_id* ``None``, are never filed on someone else's workflow.

        Not ``extra_pnginfo``: a run that sets it without a ``workflow`` key
        breaks custom nodes that read ``extra_pnginfo["workflow"]`` whenever it
        is present, and that key must stay empty (#628).
        """
        if workflow_id is None:
            for node in graph.values():
                if (
                    isinstance(node, dict)
                    and node.get("class_type") in FILE_SAVE_NODE_CLASSES
                ):
                    own = (node.get("inputs") or {}).get("filename_prefix")
                    if isinstance(own, str):
                        node["inputs"]["filename_prefix"] = strip_workflow_tags(own)
            return
        if not _tag_save_nodes(
            graph, lambda own: build_workflow_filename_prefix(own, workflow_id)
        ):
            logger.warning(
                "[workflows] No save node to tag for workflow %s; its "
                "outputs are filed on it only if this run imports them.",
                workflow_id,
            )

    def _tag_save_nodes(graph: dict, tagged_prefix) -> bool:
        """Rewrite each file saver's ``filename_prefix`` to ``tagged_prefix(own)``.

        The picture and the video savers (``FILE_SAVE_NODE_CLASSES``).

        Each save node keeps its OWN prefix under the tag; one wired from
        another node is left alone, since overwriting it drops the link.
        Whether any node was tagged.
        """
        tagged = False
        for node in graph.values():
            if (
                not isinstance(node, dict)
                or node.get("class_type") not in FILE_SAVE_NODE_CLASSES
            ):
                continue
            inputs = node.setdefault("inputs", {})
            own = inputs.get("filename_prefix")
            if isinstance(own, list):
                continue
            inputs["filename_prefix"] = tagged_prefix(str(own or ""))
            tagged = True
        return tagged

    # ── The file gestures (v1.12 B8) ──────────────────────────────────────
    #
    # Export, Duplicate, Clone with new models, Insert loader and Delete: the
    # five gestures that write or read a FILE, against a workflow that may
    # never have had one. Each acts on the workflow's base card and starts from
    # `_source_graph_for`, so a workflow the library only knows from its
    # pictures exports and duplicates like any other.
    #
    # Only the export applies the default recipe: it is the workflow as it is
    # meant to be run. A copy written for the owner (duplicate, clone, a chain
    # edit) is the graph as it is.

    def _no_graph_sentence(reason: dict | None) -> str:
        """The 409 sentence for a card with no graph: the code, and why if known."""
        code = (reason or {}).get("code") or run_service.NO_RUNNABLE_SOURCE
        why = (reason or {}).get("detail")
        return f"PixlStash has no graph for this workflow ({code})." + (
            f" {why}" if why else ""
        )

    def _card_source(
        card,
        *,
        object_info: dict | None = None,
        comfyui_url: str | None = None,
        workflow_id: str | None = None,
        version: int | None = None,
    ):
        """One card's runnable graph, or the 409 that says why there is none.

        An editor-format document converts against *object_info*; a gesture
        that reads the map anyway passes it, so the map is fetched once and the
        conversion cannot disagree with the gesture about whether ComfyUI
        answered. One that does not need it passes *comfyui_url* instead, read
        (cached) only when there is an editor graph to convert. *workflow_id*
        is the workflow the card is the base of, so the graph saved over that
        workflow is the one read; *version* reads that version of it instead
        of the current one, and is the 404 of a version it does not keep.

        ``RecursionError`` is caught here rather than at each gesture because
        all three resolve through this one function and share the exposure: an
        embedded graph comes out of a picture that arrived from somewhere else,
        so its nesting depth is not ours to trust, and ``sanitize_prompt_graph``
        deep-copies it before anything of ours has looked at it.
        ``store_manual_workflow`` and ``_trash_stored_workflow`` already name
        this class for the same reason.
        """
        try:
            source, reason = _source_graph_for(
                card, object_info, comfyui_url, workflow_id=workflow_id, version=version
            )
        except RecursionError as exc:
            logger.warning(
                "Card %s has a source graph too deeply nested to read: %s",
                card.workflow_key,
                exc,
            )
            raise HTTPException(
                status_code=409,
                detail=(
                    "PixlStash cannot read this workflow: its graph is nested "
                    "too deeply to walk."
                ),
            ) from exc
        if source is None:
            raise HTTPException(
                status_code=409,
                detail=_no_graph_sentence(reason.as_dict() if reason else None),
            )
        _require_version_read(source, version)
        return source

    def _require_version_read(source, version: int | None) -> None:
        """The 404 of a *version* the graph was not read at.

        A version the workflow no longer keeps (pruned), or one whose document
        will not read, is answered by its current graph
        (:func:`_source_graph_for`), which a gesture on that version must not
        act on in its place.
        """
        if version is not None and source.workflow_version != version:
            raise HTTPException(
                status_code=404, detail="This workflow keeps no such version."
            )

    def _file_stem(card, name: str | None = None) -> str:
        """What a file written for this workflow should be called, without .json.

        *name* is the workflow's own name, which wins over the base card's
        file and the generated one.

        Sanitised, because a card's name is the owner's own text and it goes
        both into a path under the user folder and into a download name the
        CLIENT writes with — so the cleaning has to hold on the client's
        platform too, which ``os.path.basename`` on Linux does not do for a
        Windows separator. ``resolve_path_within`` is still the backstop on
        this side (``routes/comfyui.py``); this is the half that leaves.
        """
        stem = name or (os.path.splitext(card.file_name)[0] if card.file_name else "")
        return download_stem(stem or _display_name(card)) or "workflow"

    def _copy_name(payload: NamedCopy | None) -> str:
        """The name the owner typed for a copy, or ``""`` when they typed none."""
        return download_stem(payload.name if payload else None)

    # Which of the two cleanings is the authority: for a file written on THIS
    # machine it is `_normalize_workflow_name` + `resolve_path_within` in
    # `routes/comfyui.py`, and `download_stem` above is advisory. For the
    # export's `filename` there is no server-side backstop at all, because the
    # client writes that file — so there `download_stem` is the authority.

    def _export_default_recipe(
        recipe: DefaultRecipe, graph: dict, object_info: dict | None
    ) -> tuple[set[tuple[str, str]], bool]:
        """Apply the default recipe to an export's graph.

        Returns the LoRA slots it keeps, and whether it took a loader out.

        Its values and models; its LoRAs where the graph already loads them,
        every other LoRA loader bypassed and each off stage switched off -
        both best effort, as a run does it: a loader that cannot be taken out
        is left for :func:`scrub_for_export` to empty, and a stage that
        cannot stays. With no majority among the LoRAs (``loras_decided``
        false) none is kept, so nothing that is the look leaves the machine.
        """
        _apply_addressed(graph, _recipe_values(recipe))
        _apply_models(
            _hub(),
            graph,
            [
                RunModel(address=m.address, filename=m.filename)
                for m in recipe.models
                if m.filename
            ],
            object_info,
        )
        targets = detect_lora_targets(graph)
        keep: set[tuple[str, str]] = set()
        if recipe.loras_decided and targets:
            keep = set(
                run_service.slots_recipe_names(
                    targets,
                    recipe.recipe_loras(),
                    _slot_digests(targets, adapter_digest_index(_hub())),
                )
            )
        skip = [
            (str(target["node_id"]), str(target["field"]))
            for target in targets
            if (str(target["node_id"]), str(target["field"])) not in keep
        ]
        skipped, left_in, _found = run_service.skip_requested_loras(
            graph, skip, object_info
        )
        for reason in left_in:
            logger.info(
                "[workflows] Workflow %s exports with a LoRA loader its default "
                "recipe leaves out still in place (emptied): %s",
                recipe.workflow_id,
                reason.as_dict(),
            )
        off = [stage for stage, on in sorted(recipe.stages.items()) if not on]
        for reason in run_service.skip_requested_stages(graph, off, object_info):
            logger.info(
                "[workflows] Workflow %s exports with a stage its default "
                "recipe runs without: %s",
                recipe.workflow_id,
                reason.as_dict(),
            )
        return keep, bool(skipped)

    @router.get(
        "/workflows/{workflow_id}/export",
        summary="Export a workflow",
        description=(
            "This workflow as a ComfyUI file somebody else can open: its base "
            "graph with its default recipe applied (values and models set, "
            "LoRA loaders outside the recipe and stages it runs without "
            "bypassed where ComfyUI says how), then prompts and caption "
            "targets blank, seeds nulled, every LoRA slot not in the default "
            "recipe emptied, node titles stripped, picture file names blanked, "
            "and any model name this machine does not hold left out. Export a "
            "recipe instead to share what was actually run."
        ),
        response_model=WorkflowExport,
        responses={
            404: {"description": "This machine has no such workflow."},
            409: {"description": "There is no graph to export, or it will not read."},
        },
    )
    def export_workflow(request: Request, workflow_id: str):
        server.auth.ensure_secure_when_required(request)
        hub = _hub()
        workflow, card = _require_base(hub, workflow_id)
        # Only a bypass and an editor-format document ask it: without ComfyUI
        # nothing is bypassed and the scrub empties every LoRA slot outside the
        # recipe instead.
        object_info, _error = _read_object_info(_comfyui_url(_user(request)))
        source = _card_source(
            card, workflow_id=workflow.workflow_id, object_info=object_info
        )
        recipe = _defaults(hub, workflow.workflow_id)
        graph = deepcopy(source.graph)
        try:
            keep, bypassed = (
                _export_default_recipe(recipe, graph, object_info)
                if recipe is not None
                else (set(), False)
            )
            document, removed = scrub_for_export(
                graph,
                kept_lora_slots=keep,
                unvouched=unvouched_model_values(hub),
            )
            if bypassed and LORA_SLOTS not in removed:
                # A loader taken out is the same fact as one emptied.
                removed = sorted([*removed, LORA_SLOTS])
        except HTTPException as exc:
            if exc.status_code != 400:
                raise
            # The recipe addresses a graph that will not reduce, which is
            # the scrub's own refusal below, and answered the same way.
            raise HTTPException(status_code=409, detail=exc.detail) from exc
        except (WorkflowGraphError, RecursionError) as exc:
            # Refused rather than exported unscrubbed. A graph PixlStash cannot
            # read is one it can promise nothing about, and the promise is the
            # route. `RecursionError` is the same answer and the same class of
            # input: an embedded graph comes out of a picture that arrived from
            # somewhere else.
            raise HTTPException(
                status_code=409,
                detail=(
                    "PixlStash cannot read this workflow well enough to make it "
                    f"safe to share: {exc}"
                ),
            ) from exc
        # Named as the grid shows it. A generated name needs the models
        # (`Krea 2: Text to Image`), which `_file_stem`'s fallback has not got.
        shown = _display_names(
            read_grid(hub, server.vault, manual_models=_manual_models).figures
        ).get(workflow.workflow_id)
        return WorkflowExport(
            filename=f"{_file_stem(card, workflow.name or shown)}.json",
            workflow=document,
            removed=removed,
            source=source.origin,
        )

    def _opening_graph(
        request: Request,
        workflow,
        *,
        waiting: bool,
        all_stages: bool,
        version: int | None = None,
    ):
        """The graph *Open in ComfyUI* answers for *workflow*, and what it was
        built from: ``(graph, source, card, waiting changes in it, object_info)``.

        ``GET …/graph``'s whole reading, apart from the route so a save from
        ComfyUI can ask what the workflow will open as next
        (:func:`_keep_layout`). *version* builds it on that version of the
        workflow's graph, under the default recipe it had then. Raises the
        route's own 409s.
        """
        hub = _hub()
        unsaved = WorkflowChanges()
        if waiting:
            held, stale, _ran, _waited = _stored_changes(hub, workflow.workflow_id)
            if held is not None and not stale:
                unsaved = held
            elif held is not None:
                # Save's own rule (`_CHANGED_SINCE`): applied here they would
                # come back in a graph saved over the workflow, and be cleared.
                logger.info(
                    "[workflows] Workflow %s has changed since its waiting "
                    "changes were made, so its graph opens without them.",
                    workflow.workflow_id,
                )
        asked = _run_with(workflow.workflow_id, unsaved)
        if all_stages:
            asked = asked.model_copy(
                update={"skip_stages": [], "keep_stages": list(get_args(Stage))}
            )
        plan, graph, source, card = _graph_to_open(request, asked, version)
        # The seed is a parameter like any other, and the default recipe's is
        # already applied. A stored recipe keeps none by design, and
        # `resolve_references` stands a 0 in for each null it had: those get a
        # fresh seed, or every queue of the graph would make the same picture.
        # ponytail: a default recipe seed of exactly 0 is re-rolled with them.
        if source.seedless:
            placeholders = [
                target
                for target in run_service.run_seed_targets(graph, plan.object_info)
                if ((graph.get(target["node_id"]) or {}).get("inputs") or {}).get(
                    target["field"]
                )
                == 0
            ]
            apply_seeds(graph, placeholders, None)
        return graph, source, card, unsaved, plan.object_info

    def _graph_to_open(request: Request, asked: RunRequest, version: int | None = None):
        """``(plan, graph, source, card)``: the one graph *asked* opens in ComfyUI.

        Run's own plan with none of Run's workarounds (``_plan``'s
        ``opening``), credentials blanked. Raises the 409s of a workflow with
        no graph to open.
        """
        named = asked.target or asked.workflow_id
        # Run's own plan, so what opens is what Run would submit (#1623 left a
        # workflow several graphs; this is the one Run picks).
        # `RecursionError` for `_card_source`'s reason: the source graph came
        # out of a picture from somewhere else, so its depth is not ours to trust.
        try:
            plan = _plan(request, asked, opening=True, version=version)
        except RecursionError as exc:
            logger.warning(
                "Workflow %s has a source graph too deeply nested to read: %s",
                named,
                exc,
            )
            raise HTTPException(
                status_code=409,
                detail=(
                    "PixlStash cannot read this workflow: its graph is nested "
                    "too deeply to walk."
                ),
            ) from exc
        if not plan.built:
            reasons = [r for group in plan.groups for r in group.reasons]
            logger.info(
                "[workflows] Nothing to open for %s: no graph was built (%s).",
                named,
                [r["code"] for r in reasons],
            )
            first = reasons[0] if reasons else None
            raise HTTPException(status_code=409, detail=_no_graph_sentence(first))
        # One entry for a body naming a `workflow_id` or a `target`: it
        # resolves to exactly one group (`_groups_for`), the workflow's base
        # card, so there is no second graph for Run to have preferred.
        graph, source, card, swapped = plan.built[0]
        if swapped:
            # What ComfyUI opens is what it runs: its pictures card here too.
            _record_loader_swaps(card, graph, swapped)
        # Otherwise unscrubbed, for Duplicate's reason: it stays with the owner
        # and is meant to RUN. But it travels over the network into ComfyUI's
        # page, whose own save and share would keep a key, so credentials go.
        # ponytail: top-level widgets only; export's nested walk if one hides.
        for node in graph.values():
            inputs = node.get("inputs") if isinstance(node, dict) else None
            if not isinstance(inputs, dict):
                continue
            for name, value in inputs.items():
                if isinstance(value, str) and SECRET_FIELD_RE.search(name):
                    inputs[name] = ""
        return plan, graph, source, card

    def _layout_for(
        hub, workflow_id: str, graph: dict, own_nodes: dict | None = None
    ) -> dict | None:
        """The layout *workflow_id* opens with over *graph*, or ``None``.

        A layout only over the wiring it was saved with: its values are the
        graph's to give, its connections are not. A node Open in ComfyUI may
        put in a stock one's place counts as that stock node
        (``SWAPPED_CLASSES``): which of the two the graph holds follows what
        the shelf and the library hold that day, and the node that opens the
        layout replaces one with the other on the canvas
        (``open_workflow.js``). *own_nodes* is the graph before that swap,
        which is what layouts were matched on before they were kept this way.
        Without a kept layout, a workflow imported from an editor file opens
        with that file (:func:`_imported_layout`). **Never an error**, as when
        it is kept: this read answered before there were layouts, so a graph
        or a row that will not compare opens auto-arranged, and says so in the
        log.
        """
        try:
            structures = {
                run_service.graph_structure(graph, SWAPPED_CLASSES),
                run_service.graph_structure(graph),
                run_service.graph_structure(own_nodes or graph),
            }
            kept = workflow_versions.layout_for(hub, workflow_id, structures)
            if kept is not None or not workflow_id.startswith(MANUAL_PREFIX):
                return kept
            return _imported_layout(hub, workflow_id, structures)
        except (
            AttributeError,
            HTTPException,
            RecursionError,
            LookupError,
            TypeError,
            ValueError,
            sqlite3.Error,
            SQLAlchemyError,
        ) as exc:
            logger.warning(
                "[workflows] Workflow %s opens without its ComfyUI layout: it "
                "could not be matched to the graph (%s: %s).",
                workflow_id,
                type(exc).__name__,
                exc,
            )
            return None

    def _imported_layout(hub, workflow_id: str, structures: set[str]) -> dict | None:
        """The editor file manual workflow *workflow_id* holds, as its layout.

        A layout is kept only by a save from ComfyUI, so a workflow imported
        from an editor file had none, and opened through ComfyUI's API loader,
        which flattens every subgraph; a save from that canvas then kept the
        flattened one. The file is the layout until a save from ComfyUI
        replaces it, by the rules a saved one is kept by
        (:func:`_layout_to_keep`, with the people's LoRAs the graph loads), and
        only over the wiring of the conversion stored beside it.

        **A save from PixlStash does not end it.** Save, or the MCP server's
        import, stores the API graph over the file, so the file is read from
        the newest version that holds one, as long as no save from ComfyUI
        came after it: a model or value changed in PixlStash leaves the
        wiring, and with it the file's subgraphs, as they were. ``None`` where
        no version holds a converted editor file, or a save from ComfyUI came
        after the newest that does: that save's layout is the one, kept or not.
        """
        # Only the version numbers walked: a document is read once it is one.
        current = hub.fetchone(
            "SELECT document, api_document FROM workflow_document "
            "WHERE workflow_id = ?",
            (workflow_id,),
        )
        candidates = [current] if current is not None else []
        candidates += hub.fetchall(
            "SELECT version, source FROM workflow_version "
            "WHERE workflow_id = ? AND (api_document IS NOT NULL OR source = ?) "
            "ORDER BY version DESC",
            (workflow_id, workflow_versions.FROM_COMFYUI),
        )
        for row in candidates:
            if "source" in row.keys():
                if row["source"] == workflow_versions.FROM_COMFYUI:
                    return None
                row = hub.fetchone(
                    "SELECT document, api_document FROM workflow_version "
                    "WHERE workflow_id = ? AND version = ?",
                    (workflow_id, row["version"]),
                )
            if row is None or not row["api_document"]:
                continue
            editor = json.loads(row["document"])
            graph = api_graph(json.loads(row["api_document"]))
            if is_ui_graph(editor) and graph is not None:
                break
        else:
            return None
        # What a save of this graph would leave out, as `PUT …/graph` reads it.
        people = people_loras_in(hub, server.vault, graph)
        kept = _layout_to_keep(workflow_id, editor, graph, people)
        return kept[0] if kept is not None and kept[1] in structures else None

    def _who_fits(hub, workflow_id: str) -> dict | None:
        """``people_who_fit`` for *workflow_id*'s checkpoint; ``None`` for no
        such workflow. The one read behind the people route and the loader."""
        figure = read_grid(hub, server.vault, manual_models=_manual_models).figure(
            workflow_id
        )
        if figure is None:
            return None
        checkpoint = next(iter(_base_model_slots(figure.models)), None)
        family = checkpoint.base_model_family if checkpoint is not None else None
        base_model = (
            checkpoint.base_model_folded or checkpoint.base_model
            if checkpoint is not None
            else None
        )
        return {
            **people_who_fit(hub, server.vault, family, base_model),
            "family_label": family_label(family),
        }

    def _people_loader_place(
        workflow_id: str, graph: dict, object_info: dict | None
    ) -> PeopleLoaderPlace | None:
        """Where the people loader goes in *graph*, or ``None`` for no loader.

        ``None`` where the Run popup shows no *Person* field: nobody has a
        LoRA it would count for this workflow, fitting or not. Otherwise the
        splice a run makes for a person (``plan_lora_insertion``), or the
        reason it gives when the graph cannot be spliced.
        """
        fits = _who_fits(_hub(), workflow_id)
        if not fits or not (fits["people"] or fits["clash"] or fits["unknown"]):
            return None
        if object_info is None:
            return PeopleLoaderPlace(
                reason=(
                    "PixlStash could not reach ComfyUI, so it cannot tell where "
                    "the loader for people goes."
                )
            )
        try:
            place = plan_lora_insertion(graph, object_info)
        except (LookupError, TypeError, ValueError, RecursionError) as exc:
            logger.info(
                "[workflows] Workflow %s opens without a loader for people: %s",
                workflow_id,
                exc,
            )
            return PeopleLoaderPlace(reason=str(exc))

        def at(source: dict | None) -> dict | None:
            return (
                {"node_id": source["node_id"], "output": source["output"]}
                if source
                else None
            )

        def splice(planned: dict) -> dict:
            return {
                "model": at(planned["model"]),
                "clip": at(planned["clip"]),
                "rewires": [
                    {key: rewire[key] for key in ("node_id", "field", "type")}
                    for rewire in planned["rewires"]
                ],
            }

        places = [splice(place), *(splice(more) for more in place["also"])]
        if len(places) == 1:
            return PeopleLoaderPlace(**places[0], places=places)
        # No `model`: a node that reads only that would put a loader after the
        # first copy and leave the rest to run without the person, unsaid.
        return PeopleLoaderPlace(
            places=places,
            reason=(
                f"it loads the same model {len(places)} times, which takes a "
                "loader after each. Update the ComfyUI-PixlStash nodes."
            ),
        )

    def _known_pictures(
        workflow_id: str,
        graph: dict,
        bindings: list | None,
        object_info: dict,
        comfyui_url: str,
        version: int | None = None,
    ) -> dict[str, int]:
        """``{node_id: picture id}`` for each ``LoadImage`` of *graph* whose
        picture this library is known to hold.

        Three ways it is known. The owner pinned one to the input (Fixed),
        which is the picture a run loads there whatever the graph names.
        Otherwise the graph names a file a run of PixlStash uploaded, which
        carries the picture's content (`_upload_files`), or a file in
        ComfyUI's input, output or temp folder whose content the library
        holds. Each way the oldest kept picture with that content, as a pin
        resolves.
        """
        wanted: dict[str, str] = {}
        for node_id, node in graph.items():
            inputs = node.get("inputs") if isinstance(node, dict) else None
            if not isinstance(inputs, dict) or node.get("class_type") != "LoadImage":
                continue
            named = (
                _UPLOAD_NAME_RE.fullmatch(inputs["image"])
                if isinstance(inputs.get("image"), str)
                else None
            )
            if named:
                wanted[str(node_id)] = named.group(1)
            elif isinstance(inputs.get("image"), str):
                content = _input_file_sha(comfyui_url, inputs["image"])
                if content:
                    wanted[str(node_id)] = content
        for item in _card_inputs(
            _hub(), workflow_id, graph, False, bindings, object_info, version
        ):
            if item.mode == "fixed" and item.pixel_sha:
                wanted.update(dict.fromkeys(item.node_ids, item.pixel_sha))
        kept = (
            read_oldest_kept_by_pixel_sha(server.vault, sorted(set(wanted.values())))
            if wanted
            else {}
        )
        return {
            node_id: kept[pixel_sha]
            for node_id, pixel_sha in wanted.items()
            if pixel_sha in kept
        }

    def _input_file_sha(comfyui_url: str, name: str) -> str | None:
        """The content hash of the file a Load Image names *name*, as a
        picture's ``pixel_sha`` is taken, or ``None`` where it cannot be read.
        From ComfyUI's input folder, or the folder the name is annotated with
        (``x.png [output]``), as ComfyUI reads it.
        """
        # ponytail: fetched on every open and save; cache by name if it shows.
        folder = "input"
        for kind in ("input", "output", "temp"):
            if name.endswith(f" [{kind}]"):
                # One annotation, as ComfyUI's `annotated_filepath` reads it.
                name, folder = name.removesuffix(f" [{kind}]"), kind
                break
        subfolder, _, filename = name.rpartition("/")
        try:
            data, _ext = _download_comfyui_image(
                comfyui_url,
                {"filename": filename, "subfolder": subfolder, "type": folder},
            )
        except HTTPException as exc:
            logger.info(
                "[workflows] Load Image's %s (%s) is not matched to a library "
                "picture by its content: ComfyUI did not hand over the file "
                "(%s).",
                name,
                folder,
                exc.detail,
            )
            return None
        return ImageUtils.calculate_hash_from_bytes(data) if data else None

    def _loads_off_the_shelf(
        request: Request | None,
        graph: dict,
        node_id: str,
        widget: str,
        filename: str,
        object_info: dict | None,
    ) -> bool:
        """Whether a run loads *filename* at *node_id* off the shelf.

        For a file ComfyUI does not list: written in all the same, the run
        swaps the pack's loader in for it (:func:`_swap_in_shelf_loaders`),
        the rule ``?replacing=`` offers such a file by. A VAE or a text
        encoder by digest, which that loader fetches when it has to; a
        checkpoint by shelf row, only with ComfyUI on this computer, since
        that loader reads the file and cannot fetch one.
        """
        node = graph.get(node_id)
        if object_info is None or not isinstance(node, dict):
            return False
        kind = model_fix_kind(str(node.get("class_type") or ""), widget)
        if kind in run_service.PIXLSTASH_SWAP_LOADERS:
            plan, _refusal = run_service.plan_pixlstash_swap(
                graph,
                node_id,
                kind,
                {node["inputs"][widget]: filename},
                object_info,
                _shelf_digest(_hub(), kind),
            )
            return plan is not None
        return (
            request is not None
            and kind == FILE_CHECKPOINT
            and _comfyui_is_here(request)
            and _checkpoint_off_the_shelf(
                graph,
                node_id,
                widget,
                filename,
                object_info,
                _shelf_checkpoint(_hub()),
            )
            is not None
        )

    def _comfyui_is_here(request: Request) -> bool:
        """Whether the owner's ComfyUI runs on this computer, where it reads
        the shelf's files by the shelf's own paths."""
        try:
            return locate(_comfyui_url(_user(request)))[0] == "this_computer"
        except ValueError as exc:
            logger.info(
                "[workflows] ComfyUI's address does not read, so it is not "
                "taken to be on this computer: %s",
                exc,
            )
            return False

    def _with_pack_nodes(
        request: Request,
        workflow_id: str,
        graph: dict,
        bindings: list | None,
        object_info: dict | None,
        filled: dict[str, int] | None = None,
        trial: bool = False,
        version: int | None = None,
    ) -> list[dict]:
        """Swap ComfyUI-PixlStash nodes into *graph* for opening in ComfyUI.

        :func:`swap_in_pack_nodes`, each swap only where what it needs is
        here: a LoRA, a VAE, a CLIP, a ControlNet or an upscaler by digest
        where the shelf holds a copy of the file for the pack's loader to
        fetch; a picture by id where the library is known to hold it
        (:func:`_known_pictures`), else none, for the owner to browse for; a
        checkpoint or a diffusion model by shelf row where the shelf holds one
        copy of it and ComfyUI is on this computer, since that loader cannot
        fetch its file. Nothing is swapped when ComfyUI did not say which
        nodes it has.

        Asked of the same graph, it answers the same until the shelf, the
        library, a pin or a file a Load Image names in ComfyUI changes:
        ``PUT …/graph`` runs it again to know a graph saved untouched.

        *filled* is ``{node_id: picture id}`` for the picture inputs a run
        held for ComfyUI filled itself (``POST /workflows/run/opening``):
        that picture is the one loaded there, over a pin the run's own pick
        took the place of.

        *trial* swaps only to see which nodes would be (:func:`_shelf_only`),
        so a stand-in names the shelf: a read must not make its id.

        *version* is the earlier version *graph* is of, ``None`` for the
        current one.
        """
        if not object_info:
            return []
        hub = _hub()
        # Asked for only where a swap would use it: the shelf's id is made
        # the first time it is read.
        by_row = (
            (
                _holds_class(graph, "CheckpointLoaderSimple")
                or _holds_class(graph, "UNETLoader")
            )
            and PIXLSTASH_CHECKPOINT_LOADER in object_info
            and _comfyui_is_here(request)
        )
        swapped = swap_in_pack_nodes(
            graph,
            object_info,
            _shelf_digest(hub, FILE_ADAPTER),
            pictures={
                **_known_pictures(
                    workflow_id,
                    graph,
                    bindings,
                    object_info,
                    _comfyui_url(_user(request)),
                    version,
                ),
                **(filled or {}),
            }
            if PIXLSTASH_PICTURE_LOADER in object_info
            and _holds_class(graph, "LoadImage")
            else None,
            library_uuid=_library_uuid(),
            keep_loaders=_masked_loaders(graph),
            checkpoint_id=_shelf_checkpoint(hub) if by_row else None,
            shelf_uuid=("trial" if trial else shelf_uuid(hub)) if by_row else None,
            controlnet_digest=_shelf_digest(hub, FILE_CONTROLNET),
            upscaler_digest=_shelf_digest(hub, FILE_UPSCALER),
        )
        # The VAE and CLIP loaders by digest, as a model fix puts them in: on
        # the same terms (one file the shelf holds, no setting the pack's
        # loader would lose, no GGUF).
        for node_id, node in list(graph.items()):
            was = node.get("class_type") if isinstance(node, dict) else None
            kind = _PACK_MODEL_LOADERS.get(was)
            if kind is None:
                continue
            plan, _refusal = run_service.plan_pixlstash_swap(
                graph, node_id, kind, {}, object_info, _shelf_digest(hub, kind)
            )
            if plan is not None:
                run_service.apply_pixlstash_swap(graph, node_id, plan)
                swapped.append(
                    {"node_id": str(node_id), "was": was, "now": plan["class_type"]}
                )
        return swapped

    def _shelf_only(
        request: Request,
        workflow_id: str,
        graph: dict,
        bindings: list | None,
        object_info: dict | None,
    ) -> list[str]:
        """The files *graph* names that this ComfyUI does not list and
        :func:`_with_pack_nodes` would load off the shelf, for an *Open
        original* to say why ComfyUI cannot find them. Tried on a copy, with
        no Load Image, whose picture is no model and would be fetched."""
        if not object_info:
            return []
        missing: dict[str, set[str]] = {}
        for item in detect_model_targets(graph, object_info):
            if item and isinstance(item.get("value"), str):
                missing.setdefault(str(item.get("node_id")), set()).add(item["value"])
        if not missing:
            return []
        trial = {
            node_id: deepcopy(node)
            for node_id, node in graph.items()
            if not (isinstance(node, dict) and node.get("class_type") == "LoadImage")
        }
        swapped = _with_pack_nodes(
            request, workflow_id, trial, bindings, object_info, trial=True
        )
        return sorted(
            {name for swap in swapped for name in missing.get(swap["node_id"], ())}
        )

    def _swap_in_shelf_loaders(
        request: Request, card_key: str, graph: dict, object_info: dict
    ) -> list[dict]:
        """Load each model file this ComfyUI lacks off the shelf.

        For a run: a ``CheckpointLoaderSimple``, ``UNETLoader``,
        ``ControlNetLoader``, ``UpscaleModelLoader``, VAE or text-encoder
        loader (``CLIPLoader``, ``DualCLIPLoader``) naming a file ComfyUI does
        not list becomes the pack's loader on the shelf's copy of that file,
        the swap *Open in ComfyUI* makes (:func:`_with_pack_nodes`; there only
        on a ``VAELoader`` or ``CLIPLoader``), on the same terms. A checkpoint
        or diffusion model by the shelf's row, only where the shelf holds one copy
        and ComfyUI is on this computer to read it, since that loader cannot
        fetch its file; a ControlNet, an upscaler, a VAE or a CLIP by digest,
        which its loader fetches when it has to. Anywhere else the loader is
        left as it is, and the pre-flight reports the file missing as before.
        """
        targets = [item for item in detect_model_targets(graph, object_info) if item]
        missing = {
            str(item.get("node_id")): item.get("class_type")
            for item in targets
            if item.get("class_type")
            in (
                "CheckpointLoaderSimple",
                "UNETLoader",
                "ControlNetLoader",
                "UpscaleModelLoader",
            )
        }
        swapped = []
        # A VAE or a CLIP by digest, on the rule a pick of one is written by
        # (`_loads_off_the_shelf`): any loader of that kind, a dual CLIP too.
        # `targets` holds only the files ComfyUI does not list.
        for item in targets:
            was = item.get("class_type")
            kind = _digest_swap_kind(str(was or ""))
            if kind is None:
                continue
            node_id = str(item.get("node_id"))
            plan, _refusal = run_service.plan_pixlstash_swap(
                graph, node_id, kind, {}, object_info, _shelf_digest(_hub(), kind)
            )
            if plan is not None:
                run_service.apply_pixlstash_swap(graph, node_id, plan)
                swapped.append(
                    {"node_id": node_id, "was": was, "now": plan["class_type"]}
                )
        by_row = (
            not {"CheckpointLoaderSimple", "UNETLoader"}.isdisjoint(missing.values())
            and PIXLSTASH_CHECKPOINT_LOADER in object_info
            and _comfyui_is_here(request)
        )
        controlnet = (
            "ControlNetLoader" in missing.values()
            and PIXLSTASH_CONTROLNET_LOADER in object_info
        )
        upscaler = (
            "UpscaleModelLoader" in missing.values()
            and PIXLSTASH_UPSCALE_MODEL_LOADER in object_info
        )
        if by_row or controlnet or upscaler:
            hub = _hub()
            # Only the loaders whose file ComfyUI lacks: the swap changes each
            # node in place, so a view of those is the graph it changes.
            swapped += swap_in_pack_nodes(
                {
                    node_id: node
                    for node_id, node in graph.items()
                    if node_id in missing
                },
                object_info,
                lambda _name: None,
                checkpoint_id=_shelf_checkpoint(hub) if by_row else None,
                shelf_uuid=shelf_uuid(hub) if by_row else None,
                controlnet_digest=_shelf_digest(hub, FILE_CONTROLNET)
                if controlnet
                else None,
                upscaler_digest=_shelf_digest(hub, FILE_UPSCALER) if upscaler else None,
            )
        for swap in swapped:
            logger.info(
                "[workflows] Card %s loads node %s's %s off the shelf through "
                "%s: this ComfyUI does not have the file.",
                card_key,
                swap["node_id"],
                swap["was"],
                swap["now"],
            )
        return swapped

    def _shelf_checkpoints_an_old_pack_skips(
        request: Request, graph: dict, object_info: dict
    ) -> set[str]:
        """The checkpoints and diffusion models :func:`_swap_in_shelf_loaders`
        left missing only because the running ComfyUI has a pack from before
        a widget the loader needs: ``shelf`` for any of them (#1923), or
        ``weight_dtype`` for a diffusion model's loader that casts. One restart
        on a current pack would load them off the shelf.

        Empty where the pack has no loader at all, or has every widget: the
        missing file is then reported as it always was.
        """
        spec = object_info.get(PIXLSTASH_CHECKPOINT_LOADER)
        if not isinstance(spec, dict):
            return set()
        has_shelf = find_input_spec(spec, CHECKPOINT_LOADER_SHELF) is not None
        has_cast = find_input_spec(spec, CHECKPOINT_LOADER_CAST) is not None
        if has_shelf and has_cast:
            return set()

        def cast_of(item: dict) -> object:
            node = graph.get(str(item.get("node_id"))) or {}
            return (node.get("inputs") or {}).get(CHECKPOINT_LOADER_CAST, "default")

        # A cast wired in from another node is one no pack's loader takes.
        names = {
            str(item.get("value"))
            for item in detect_model_targets(graph, object_info)
            if item
            and item.get("class_type") in ("CheckpointLoaderSimple", "UNETLoader")
            and isinstance(cast_of(item), str)
            and (not has_shelf or (not has_cast and cast_of(item) != "default"))
        }
        if not names or not _comfyui_is_here(request):
            return set()
        row_of = _shelf_checkpoint(_hub())
        return {name for name in names if row_of(name)}

    # Graphs the Run popup built for ComfyUI to open, by the id that goes into
    # the link: `{opening: (held until, workflow_id, graph)}`. A link cannot
    # carry a run's body, so it is held here for ComfyUI to ask for.
    # ponytail: in memory, so a restart forgets them and the link answers 404;
    # a hub table if an opening ever has to outlive one.
    run_openings: dict[str, tuple[float, str, WorkflowRunnableGraph]] = {}
    run_openings_lock = threading.Lock()

    # The waiting changes in the graph ComfyUI was handed, by the workflow and
    # the version it was built on: what a save of that graph may clear.
    # In memory only: after a restart what a graph does not show it holds stays
    # waiting, until it is saved or discarded.
    opened_with: dict[tuple[str, int | None], WorkflowChanges] = {}

    def _remember_opening(
        workflow_id: str, version: int | None, held: WorkflowChanges
    ) -> None:
        """Remember that the graph just handed to ComfyUI has *held* in it.

        A save does not say which of two openings it comes from, so only what
        both were opened with is remembered: an edit is kept, never dropped.
        """
        key = (workflow_id, version)
        with run_openings_lock:
            before = opened_with.pop(key, held)
            while len(opened_with) >= OPENINGS_REMEMBERED:
                del opened_with[next(iter(opened_with))]
            opened_with[key] = held.less(held.less(before))

    def _hold_run_opening(workflow_id: str, graph: WorkflowRunnableGraph) -> str:
        """Hold *graph* for ComfyUI to ask for, and return the id it asks by."""
        opening = secrets.token_hex(16)
        now = time.monotonic()
        with run_openings_lock:
            for key in [k for k, held in run_openings.items() if held[0] <= now]:
                del run_openings[key]
            # Oldest first out: a graph is megabytes, and nobody opens that
            # many runs inside the minutes one is held.
            while len(run_openings) >= RUN_OPENINGS_HELD:
                del run_openings[next(iter(run_openings))]
            run_openings[opening] = (now + RUN_OPENING_SECONDS, workflow_id, graph)
        return opening

    def _held_run_opening(
        opening: str, workflow_id: str
    ) -> WorkflowRunnableGraph | None:
        """The graph held as *opening* for *workflow_id*, or ``None``.

        Not taken on the read: ComfyUI asks through a proxy that may ask twice,
        and the id is 128 random bits nobody else was told.
        """
        with run_openings_lock:
            held = run_openings.get(opening)
        if held is None or held[0] <= time.monotonic() or held[1] != workflow_id:
            return None
        return held[2]

    @router.post(
        "/workflows/run/opening",
        summary="Hold a run for ComfyUI to open",
        description=(
            "The same body as POST /workflows/run, submitting nothing: builds "
            "the graph that run would submit, as `GET "
            "/workflows/{workflow_id}/graph` builds the workflow's own (none "
            "of Run's repairs, ComfyUI-PixlStash nodes in place of the stock "
            "ones), and holds it for a few minutes. `opening` "
            "is what that route answers it for (`?run=`), which is what the "
            "Run popup's *Open in ComfyUI* sends ComfyUI to. The run's prompt, "
            "values, models, LoRAs and stages are in the graph, and so is its "
            "seed: the one typed, a fresh one, or the graph's own. The "
            "pictures it puts in are uploaded into ComfyUI's input folder as a "
            "run uploads them, where the run would not be refused; `count`, "
            "`stack`, `destination` and `label` do not apply. The body must "
            "come to one workflow. Nothing is stored: what ComfyUI saves from "
            "the graph is sent back `as_new` (`PUT …/graph`)."
        ),
        response_model=RunOpening,
        responses={
            400: {"description": "The body does not come to one workflow."},
            409: {"description": "There is no graph for this workflow."},
        },
    )
    def hold_run_opening(request: Request, body: RunRequest = Body(...)):
        server.auth.ensure_secure_when_required(request)
        hub = _hub()
        plan, graph, source, card = _graph_to_open(request, body)
        if len(plan.groups) != 1 or not plan.groups[0].workflow_id:
            raise HTTPException(
                status_code=400,
                detail=(
                    "This run is of several workflows. Open one workflow at "
                    "a time: name it as target."
                ),
            )
        group = plan.groups[0]
        workflow, _ = _require_base(hub, group.workflow_id)
        body = plan.body
        feeds = next((f for g, _, f in plan.submittable if g is graph), [])
        # A selection feeding an input opens with its first picture in it.
        first = group.picture_ids[0] if group.picture_ids else None
        per_picture = any(feed.picture_id is None for feed in feeds)
        targets = run_service.run_seed_targets(graph, plan.object_info)
        if body.seed_mode == "fixed":
            apply_seeds(graph, targets, body.seed)
        elif body.seed_mode == "new":
            apply_seeds(graph, targets, None)
        elif not per_picture and len(group.picture_ids) == 1:
            # As a run keeps it: one picture's recipe keeps that picture's seed.
            _keep_seeds_of(graph, targets, first, plan.object_info)
        # Otherwise `keep` is the graph's own seed, as a run submits it: the
        # form asked for that one. Never a placeholder: `_plan` has refused
        # `keep` over a source that holds no seed.
        # The pictures put in, as a run fills them. Only where the run would
        # go ahead: a refused one has no feeds, and opens with the graph's own.
        uploaded: dict[int, str] = {}
        # Which picture each input was filled with, for the swap below.
        filled: dict[str, int] = {}
        for feed in feeds:
            picture_id = feed.picture_id if feed.picture_id is not None else first
            if picture_id is None:
                continue
            # The picture a selection is drawn on is never fetched by id: the
            # mask rides in the upload (`_upload_files`), as on a run.
            masked = _masked(plan.body)
            by_id = feed.by_id and not (masked and picture_id == masked[0])
            if not by_id and picture_id not in uploaded:
                uploaded[picture_id] = _upload_planned(plan, picture_id)
            if feed.by_id and not by_id:
                for target in feed.targets:
                    node_id = workflow_bindings.target_node(graph, target.get("path"))
                    if node_id in graph:
                        graph[node_id] = {
                            **graph[node_id],
                            "class_type": "LoadImage",
                            "inputs": {"image": uploaded[picture_id]},
                        }
                continue
            value = str(picture_id) if by_id else uploaded[picture_id]
            for target in feed.targets:
                workflow_bindings.fill(
                    graph,
                    {workflow_bindings.IMAGE: [target]},
                    {workflow_bindings.IMAGE: value},
                )
                node_id = workflow_bindings.target_node(graph, target.get("path"))
                if node_id is not None:
                    filled[str(node_id)] = picture_id
        # ComfyUI-PixlStash nodes in place of the stock ones, as the Workflow
        # tab's Open puts them: a picture queued by hand comes back, and a
        # picture input opens on the picture this run put there. The layout
        # is matched on the graph as it was before them too.
        own_nodes = deepcopy(graph)
        _with_pack_nodes(
            request,
            workflow.workflow_id,
            graph,
            source.bindings,
            plan.object_info,
            filled,
        )
        opening = _hold_run_opening(
            workflow.workflow_id,
            WorkflowRunnableGraph(
                name=_file_stem(card, workflow.name),
                workflow=graph,
                source=source.origin,
                seedless=False,
                forgotten=source.forgotten,
                version=source.workflow_version,
                editor=_layout_for(hub, workflow.workflow_id, graph, own_nodes),
                people_loader=_people_loader_place(
                    workflow.workflow_id, graph, plan.object_info
                ),
            ),
        )
        logger.info(
            "[workflows] A run of %s is held for ComfyUI to open.",
            workflow.workflow_id,
        )
        return RunOpening(opening=opening, workflow_id=workflow.workflow_id)

    @router.get(
        "/workflows/{workflow_id}/graph",
        summary="A workflow's runnable graph",
        description=(
            "This workflow as Run would submit it with nothing changed in the "
            "Run popup, for opening in the owner's own ComfyUI: the same graph "
            "Run picks, with the default recipe (values, LoRAs, stages, "
            "models), the owner's model fixes and the model-name swaps applied. "
            "The seed is a parameter like the rest: the default recipe's, else "
            "the graph's own; only a stored recipe's nulled seeds get a fresh "
            "one, so `seedless` is always false. Five "
            "differences from Run: a ComfyUI-PixlStash saver stays one, so a "
            "picture queued by hand still comes back; the batch size is not "
            "pinned to 1, since there is no count here; the picture inputs "
            "keep the graph's own values, since filling them uploads pictures "
            "into ComfyUI and a read must not; Run's repairs (a "
            "missing LoRA's loader bypassed, a missing seed node replaced) are "
            "not made, so ComfyUI shows what is missing; and a graph Run would "
            "refuse is answered anyway (its 409 names the reason only when no "
            "graph could be built at all), since ComfyUI is where a missing "
            "node or model is fixed. Credential widgets are blanked. A graph "
            "from a stored recipe may name models the library forgot "
            "(`forgotten`). With `pixlstash_nodes`, ComfyUI-PixlStash nodes "
            "stand in for the stock ones where this ComfyUI has them: Save "
            "Image and Save Video become the PixlStash savers, so what is "
            "queued by hand comes back; a single LoRA loader whose file the "
            "shelf holds loads it by its hash; a Load Image whose picture the "
            "library is known to hold (one pinned to the input, or one a run "
            "uploaded) becomes the PixlStash Picture Loader on that picture; "
            "and, where ComfyUI is on this computer, a Load Checkpoint whose "
            "file the shelf holds one copy of becomes the PixlStash "
            "Checkpoint Loader. Without it, `shelf_only` names the files "
            "this ComfyUI does not list that such an open would load off the "
            "shelf, so *Open original* can say why ComfyUI misses them. "
            "The ComfyUI-PixlStash node "
            "reads it when ComfyUI is opened with "
            "`?pixlstash_workflow=<workflow_id>`. Export instead to give it "
            "away."
        ),
        response_model=WorkflowRunnableGraph,
        responses={
            404: {
                "description": (
                    "This machine has no such workflow, or holds no such run "
                    "of it to open."
                )
            },
            409: {"description": "There is no graph for this workflow."},
        },
    )
    def get_runnable_graph(
        request: Request,
        workflow_id: str,
        waiting: bool = Query(
            False,
            description=(
                "Apply the workflow's waiting changes "
                "(`GET /workflows/{workflow_id}/changes`), so what opens is "
                "the unsaved graph. `waiting_applied` says whether any were: "
                "changes made before the workflow got another version are "
                "not, as Save refuses them."
            ),
        ),
        all_stages: bool = Query(
            False,
            description=(
                "Leave in every stage the workflow has, also one its default "
                "recipe runs without. For a graph that will be saved back "
                "over the workflow (`PUT …/graph`): a stage cut out of it "
                "could not be switched on again."
            ),
        ),
        pixlstash_nodes: bool = Query(
            False,
            description=(
                "Put ComfyUI-PixlStash nodes in place of the stock savers, "
                "single LoRA loaders, Load Image and Load Checkpoint, where "
                "this ComfyUI has them and PixlStash holds what each needs. "
                "Without it the graph holds the workflow's own nodes."
            ),
        ),
        run: str | None = Query(
            None,
            pattern=r"^[0-9a-f]{32}$",
            description=(
                "Answer the graph the Run popup held for this workflow "
                "(`POST /workflows/run/opening`'s `opening`) instead: the "
                "workflow with that run's changes in it. The other "
                "parameters do not apply to it. 404 once it is no longer held."
            ),
        ),
        drafts: bool = Query(
            False,
            description=(
                "The caller can open a draft (#2000): a workflow made from a "
                "ComfyUI template with no API graph yet is answered as "
                "`draft` with its editor document, where it is otherwise a "
                "409 saying what it is."
            ),
        ),
    ):
        server.auth.ensure_secure_when_required(request)
        hub = _hub()
        workflow, _ = _require_base(hub, workflow_id)
        if run is not None:
            held = _held_run_opening(run, workflow.workflow_id)
            if held is None:
                raise HTTPException(
                    status_code=404,
                    detail=(
                        "That run is no longer waiting to be opened. Open it "
                        "from the Run popup again."
                    ),
                )
            return held
        try:
            graph, source, card, unsaved, object_info = _opening_graph(
                request, workflow, waiting=waiting, all_stages=all_stages
            )
        except HTTPException as exc:
            # Asked after the read, not before: a draft PixlStash can convert
            # now (a pack installed since) stores the conversion on that read
            # and opens as any workflow does.
            if exc.status_code != 409 or not is_draft(hub, workflow.workflow_id):
                raise
            return _draft_opening(hub, workflow, drafts, exc)
        # A layout kept from before workflows opened with ComfyUI-PixlStash
        # nodes was matched on the workflow's own classes: still that layout,
        # so the graph is read for it as it was before the swap too.
        own_nodes = deepcopy(graph) if pixlstash_nodes else None
        if pixlstash_nodes:
            swapped = _with_pack_nodes(
                request, workflow.workflow_id, graph, source.bindings, object_info
            )
            if swapped:
                logger.info(
                    "[workflows] Workflow %s opens with ComfyUI-PixlStash "
                    "nodes in place of its own: %s",
                    workflow.workflow_id,
                    [(s["node_id"], s["now"]) for s in swapped],
                )
            shelf_only = []
        else:
            shelf_only = _shelf_only(
                request, workflow.workflow_id, graph, source.bindings, object_info
            )
        if unsaved.count():
            _remember_opening(workflow.workflow_id, source.workflow_version, unsaved)
        return WorkflowRunnableGraph(
            name=_file_stem(card, workflow.name),
            workflow=graph,
            source=source.origin,
            seedless=False,
            forgotten=source.forgotten,
            shelf_only=shelf_only,
            version=source.workflow_version,
            waiting_applied=unsaved.count() > 0,
            editor=_layout_for(hub, workflow.workflow_id, graph, own_nodes),
            # The loader is a ComfyUI-PixlStash node: the original has none.
            people_loader=(
                _people_loader_place(workflow.workflow_id, graph, object_info)
                if pixlstash_nodes
                else None
            ),
        )

    def _draft_opening(hub, workflow, drafts: bool, refusal: HTTPException):
        """``GET …/graph``'s answer for a draft: its editor document, or a 409.

        Only a caller that says it can open one (``drafts``, the
        ComfyUI-PixlStash node from #2000 on) gets the document: an older
        node, the MCP server and every other reader of an API graph get a 409
        that says what the workflow is and what finishes it.
        """
        if not drafts:
            raise HTTPException(
                status_code=409,
                detail=(
                    "This workflow is a draft made from a ComfyUI template, "
                    "and has no graph PixlStash can run yet. Open it in "
                    "ComfyUI from PixlStash and save it there (this needs "
                    "an up-to-date ComfyUI-PixlStash node). "
                    f"{refusal.detail}"
                ),
            ) from refusal
        document, version = manual_document_and_version(hub, workflow.workflow_id)
        if document is None or api_graph(document) is not None:
            raise refusal
        logger.info(
            "[workflows] Draft %s opens in ComfyUI as its template.",
            workflow.workflow_id,
        )
        return WorkflowRunnableGraph(
            name=download_stem(workflow.name or "") or "PixlStash workflow",
            workflow=None,
            draft=True,
            source=None,
            version=version,
            editor=document,
        )

    @router.post(
        "/workflows/{workflow_id}/duplicate",
        summary="Duplicate a workflow",
        description=(
            "Write this workflow into the user's workflow folder under a free "
            "name, so it can be opened and changed in ComfyUI without touching "
            "the original. A workflow the library only knows from its pictures "
            "gets a file this way for the first time. With `version`, that "
            "version of its graph is copied instead of the current one, and "
            "the workflow stays on the version it has."
        ),
        response_model=WorkflowFile,
        status_code=201,
        responses={
            404: {"description": "This machine has no such card, or version."},
            409: {"description": "There is no graph to duplicate."},
            413: {
                "description": "The graph is past the size a stored workflow may be."
            },
            500: {"description": "The copy could not be written."},
        },
    )
    def duplicate_workflow(
        request: Request,
        workflow_id: str,
        version: int | None = Query(
            None,
            ge=1,
            le=MAX_VERSION_NUMBER,
            description=(
                "Copy this version of the workflow's graph "
                "(`GET …/versions`), not the current one (#1792)."
            ),
        ),
        payload: WorkflowDuplicate | None = Body(None),
    ):
        server.auth.ensure_secure_when_required(request)
        hub = _hub()
        workflow, card = _require_base(hub, workflow_id)
        source = _card_source(
            card,
            workflow_id=workflow.workflow_id,
            comfyui_url=_comfyui_url(_user(request)),
            version=version,
        )
        # Unscrubbed on purpose: this file stays on the owner's machine and is
        # meant to RUN, and a copy with its models blanked would not.
        operation = payload.operation if payload else None
        keys = source.document_keys(retyped=operation is not None)
        if operation == "face_detailer":
            keys[DECLARED_TYPE_KEY] = DETAILER
        name, landed = _store_copy(
            hub,
            _copy_name(payload)
            or f"{_file_stem(card, workflow.name)} "
            + (f"(version {version})" if version is not None else "(copy)"),
            source.graph,
            keys,
            "duplicate",
            workflow,
            card,
            source,
            pictures=operation is None,
        )
        _announce(request, [landed], "imported")
        return WorkflowFile(name=name, workflow_id=landed)

    @router.post(
        "/workflows/{workflow_id}/inpaint-copy",
        summary="Convert a workflow to inpainting",
        description=(
            "Store a new manual workflow made from this img2img or image-edit "
            "workflow that inpaints with Crop & Stitch: it redraws only the "
            "selection at the workflow's working resolution and stitches the "
            "result back into the original picture. The original is not changed."
        ),
        response_model=WorkflowFile,
        status_code=201,
        responses={
            404: {"description": "This machine has no such card."},
            409: {"description": "There is no graph to convert."},
            413: {
                "description": "The graph is past the size a stored workflow may be."
            },
            422: {
                "description": "This graph cannot be converted; the detail says why."
            },
            500: {"description": "The copy could not be written."},
        },
    )
    def inpaint_copy_workflow(
        request: Request, workflow_id: str, payload: NamedCopy | None = Body(None)
    ):
        server.auth.ensure_secure_when_required(request)
        hub = _hub()
        workflow, card = _require_base(hub, workflow_id)
        source = _card_source(
            card,
            workflow_id=workflow.workflow_id,
            comfyui_url=_comfyui_url(_user(request)),
        )
        try:
            graph = convert_to_inpaint(source.graph)
        except InpaintConversionRefused as exc:
            logger.info(
                "[workflows] Workflow %s was not converted to inpainting: %s",
                workflow.workflow_id,
                exc.reason,
            )
            raise HTTPException(status_code=422, detail=exc.reason) from exc
        # Stored as a duplicate: `workflow_document.origin` is a CHECK list a
        # new value would have to rebuild the table for, and nothing reads it
        # but `pull`. Where the copy came from is `from_workflow_id`.
        name, landed = _store_copy(
            hub,
            _copy_name(payload) or f"{_file_stem(card, workflow.name)} (inpaint)",
            graph,
            source.document_keys(retyped=True),
            "duplicate",
            workflow,
            card,
            source,
            pictures=False,
        )
        _announce(request, [landed], "imported")
        return WorkflowFile(name=name, workflow_id=landed)

    @router.post(
        "/workflows/{workflow_id}/outpaint-copy",
        summary="Convert a workflow to outpainting",
        description=(
            "Store a new manual workflow that extends the picture: it pads the "
            "picture by the extension a run sends, draws the new area and "
            "keeps the original's pixels. A Qwen Image 2.1 or FLUX.2 workflow's "
            "copy runs Qwen Image 2.1 or FLUX.2 Klein 9B; any other's runs "
            "FLUX.1 Fill with this workflow's prompt. The original is not "
            "changed."
        ),
        response_model=WorkflowFile,
        status_code=201,
        responses={
            404: {"description": "This machine has no such card."},
            409: {"description": "There is no graph to convert."},
            413: {
                "description": "The graph is past the size a stored workflow may be."
            },
            422: {
                "description": "This graph cannot be converted; the detail says why."
            },
            500: {"description": "The copy could not be written."},
        },
    )
    def outpaint_copy_workflow(
        request: Request, workflow_id: str, payload: NamedCopy | None = Body(None)
    ):
        server.auth.ensure_secure_when_required(request)
        hub = _hub()
        workflow, card = _require_base(hub, workflow_id)
        source = _card_source(
            card,
            workflow_id=workflow.workflow_id,
            comfyui_url=_comfyui_url(_user(request)),
        )
        try:
            graph = convert_to_outpaint(source.graph)
        except InpaintConversionRefused as exc:
            logger.info(
                "[workflows] Workflow %s was not converted to outpainting: %s",
                workflow.workflow_id,
                exc.reason,
            )
            raise HTTPException(status_code=422, detail=exc.reason) from exc
        name, landed = _store_copy(
            hub,
            _copy_name(payload) or f"{_file_stem(card, workflow.name)} (outpaint)",
            graph,
            # A new graph: the source's keys name its nodes, not these.
            {},
            "duplicate",
            workflow,
            card,
        )
        _announce(request, [landed], "imported")
        return WorkflowFile(name=name, workflow_id=landed)

    @router.post(
        "/workflows/{workflow_id}/face-detailer-copy",
        summary="Convert a workflow to a face detailer",
        description=(
            "Store a new manual workflow that Detail face can run. A workflow "
            "that finds faces itself (the Impact Pack's FaceDetailer and "
            "Detailer nodes) keeps its model, prompts and sampler settings, "
            "and redraws the face Detail face sends instead. Any other is "
            "converted to inpainting and marked as a face detailer. The "
            "original is not changed."
        ),
        response_model=WorkflowFile,
        status_code=201,
        responses={
            404: {"description": "This machine has no such card."},
            409: {"description": "There is no graph to convert."},
            413: {
                "description": "The graph is past the size a stored workflow may be."
            },
            422: {
                "description": "This graph cannot be converted; the detail says why."
            },
            500: {"description": "The copy could not be written."},
        },
    )
    def face_detailer_copy_workflow(
        request: Request, workflow_id: str, payload: NamedCopy | None = Body(None)
    ):
        server.auth.ensure_secure_when_required(request)
        hub = _hub()
        workflow, card = _require_base(hub, workflow_id)
        source = _card_source(
            card,
            workflow_id=workflow.workflow_id,
            comfyui_url=_comfyui_url(_user(request)),
        )
        try:
            graph = convert_to_face_detailer(source.graph)
        except InpaintConversionRefused as exc:
            logger.info(
                "[workflows] Workflow %s was not converted to a face detailer: %s",
                workflow.workflow_id,
                exc.reason,
            )
            raise HTTPException(status_code=422, detail=exc.reason) from exc
        rebuilt = any(
            is_detailer(str(node.get("class_type")))
            for node in source.graph.values()
            if isinstance(node, dict)
        )
        name, landed = _store_copy(
            hub,
            _copy_name(payload) or f"{_file_stem(card, workflow.name)} (face detailer)",
            graph,
            # Around a detailer node the graph is a new one: the source's
            # keys name its nodes, not these.
            {} if rebuilt else source.document_keys(),
            "duplicate",
            workflow,
            card,
            None if rebuilt else source,
            pictures=False,
        )
        if rebuilt:
            # How strongly it redraws, as a row in the Run popup.
            seed_declared_parameters(hub, landed, graph)
        _announce(request, [landed], "imported")
        return WorkflowFile(name=name, workflow_id=landed)

    @router.post(
        "/workflows/{workflow_id}/sheet-copy",
        summary="Convert a workflow to draw character sheets",
        description=(
            "Store a new manual workflow made from this image-edit workflow "
            "that draws on a canvas of its own size instead of its picture's, "
            "so the picture is a reference only: what a character sheet drawn "
            "from a reference picture runs. Made from a text-to-image "
            "workflow, the copy encodes its prompt with ComfyUI-PixlStash's "
            "Layout Text Encode, which draws a sheet's layout prompt as "
            "regions on any model. The original is not changed."
        ),
        response_model=WorkflowFile,
        status_code=201,
        responses={
            404: {"description": "This machine has no such card."},
            409: {"description": "There is no graph to convert."},
            413: {
                "description": "The graph is past the size a stored workflow may be."
            },
            422: {
                "description": "This graph cannot be converted; the detail says why."
            },
            500: {"description": "The copy could not be written."},
        },
    )
    def sheet_copy_workflow(
        request: Request, workflow_id: str, payload: NamedCopy | None = Body(None)
    ):
        server.auth.ensure_secure_when_required(request)
        hub = _hub()
        workflow, card = _require_base(hub, workflow_id)
        source = _card_source(
            card,
            workflow_id=workflow.workflow_id,
            comfyui_url=_comfyui_url(_user(request)),
        )
        try:
            graph = convert_to_sheet(source.graph)
        except SheetConversionRefused as exc:
            logger.info(
                "[workflows] Workflow %s was not converted to a sheet workflow: %s",
                workflow.workflow_id,
                exc.reason,
            )
            raise HTTPException(status_code=422, detail=exc.reason) from exc
        # Stored as a duplicate, as the inpaint copy is.
        name, landed = _store_copy(
            hub,
            _copy_name(payload) or f"{_file_stem(card, workflow.name)} (sheet)",
            graph,
            source.document_keys(retyped=True),
            "duplicate",
            workflow,
            card,
            source,
            pictures=False,
        )
        _announce(request, [landed], "imported")
        return WorkflowFile(name=name, workflow_id=landed)

    def _swap_missing_loras(graph: dict, object_info: dict) -> list[dict]:
        """Load each LoRA this ComfyUI lacks through the ComfyUI-PixlStash loader.

        Every core single-slot loader naming a file this ComfyUI does not list,
        whose digest the shelf can name, becomes ``PixlStashAdapterLoader``
        keyed by it (:func:`swap_to_adapter_loader`). Loaders the shelf cannot
        name, and every loader where the pack is not installed, are left as
        they are. Returns ``[{node_id, class_type, file, sha256}]``.
        """
        if PIXLSTASH_ADAPTER_LOADER not in object_info:
            return []
        missing = {
            str(item.get("node_id"))
            for item in detect_model_targets(graph, object_info)
            if item
            and run_service.model_folder(item.get("class_type"), item.get("field"))
            == "loras"
        }
        slots = [
            slot
            for slot in detect_lora_targets(graph)
            if str(slot["node_id"]) in missing and slot.get("by") != "digest"
        ]
        if not slots:
            return []
        digests = _slot_digests(slots, adapter_digest_index(_hub()))
        swapped = []
        for slot in slots:
            node_id, field = str(slot["node_id"]), str(slot["field"])
            sha256 = digests.get((node_id, field))
            if not sha256:
                continue
            node = graph[node_id]
            entry = {
                "node_id": node_id,
                "class_type": node.get("class_type"),
                "file": str((node.get("inputs") or {}).get(field) or ""),
                "sha256": sha256,
            }
            try:
                swap_to_adapter_loader(graph, node_id, sha256, object_info)
            except LookupError as exc:
                logger.info(
                    "LoRA loader %s keeps its file, which this ComfyUI lacks: %s",
                    node_id,
                    exc,
                )
                continue
            swapped.append(entry)
        return swapped

    @router.post(
        "/workflows/{workflow_id}/fixed-copy",
        summary="Save a workflow with this ComfyUI's repairs applied",
        description=(
            "Write a copy of this workflow with the repairs a run on this "
            "ComfyUI makes on the fly: the owner's model replacements, a model "
            "loaded under the name this ComfyUI has for the same file, a LoRA "
            "this ComfyUI lacks loaded through the ComfyUI-PixlStash loader by "
            "its hash, and a missing seed or text node replaced. A LoRA that "
            "cannot be loaded is kept, not removed, and nothing a run's own "
            "form sets (prompt, parameters, added LoRAs) is written. The "
            "original file is not changed; the copy is a workflow of its own."
        ),
        response_model=FixedWorkflowCopy,
        status_code=201,
        responses={
            404: {"description": "This machine has no such card."},
            409: {"description": "No graph, or nothing this ComfyUI needs fixed."},
            413: {
                "description": "The graph is past the size a stored workflow may be."
            },
            503: {"description": "ComfyUI could not be reached."},
        },
    )
    def save_fixed_workflow(request: Request, workflow_id: str):
        server.auth.ensure_secure_when_required(request)
        hub = _hub()
        workflow, card = _require_base(hub, workflow_id)
        # What needs fixing is what THIS ComfyUI lacks, so without its node
        # list there is nothing to decide it from.
        object_info = _require_object_info(
            _read_object_info(_comfyui_url(_user(request))),
            "what it has, so it cannot tell what this workflow needs fixed",
        )
        source = _card_source(
            card, workflow_id=workflow.workflow_id, object_info=object_info
        )
        graph = deepcopy(source.graph)
        changes: list[str] = []
        for entry in _apply_model_fixes(card, graph, object_info, {}, request=request):
            changes.append(f"Loads {entry.get('now')} in place of {entry.get('was')}.")
        for entry in apply_model_swap(
            graph,
            detect_model_targets(graph, object_info),
            model_name_aliases(hub),
            object_info,
        ):
            changes.append(f"Loads {entry['now']} in place of {entry['was']}.")
        for entry in _swap_missing_loras(graph, object_info):
            changes.append(
                f"Loads {entry['file'] or 'its LoRA'} through the ComfyUI-PixlStash "
                "LoRA loader, which fetches it by its hash."
            )
        # The node repairs a run makes (#1463), and not the LoRA bypass: a copy
        # saved without a LoRA would lose it for good on every later run.
        for entry in run_service.replace_missing_text_nodes(
            graph, object_info
        ) + run_service.replace_missing_seed_nodes(graph, object_info):
            changes.append(
                f"Replaces {entry['class_type']} (node {entry['node_id']}), which "
                "this ComfyUI does not have."
            )
        if not changes:
            raise HTTPException(
                status_code=409,
                detail="Nothing in this workflow needs fixing for this ComfyUI.",
            )
        name, landed = _store_copy(
            hub,
            f"{_file_stem(card, workflow.name)} (fixed)",
            graph,
            source.document_keys(),
            "fixed",
            workflow,
            card,
            source,
        )
        _announce(request, [landed], "imported")
        logger.info(
            "Workflow %s saved as %s with this ComfyUI's repairs: %s",
            workflow_id,
            name,
            " ".join(changes),
        )
        return FixedWorkflowCopy(name=name, workflow_id=landed, changes=changes)

    # ── The LoRA chain (#1478) ──────────────────────────────────────────────
    # Read and written whole: the editor lists the loaders in the order a run
    # applies them, and one save is one new card however many gestures made
    # it.

    def _shelf_chain(hub, chain: dict) -> None:
        """Mark each loader of *chain* with the shelf LoRA it loads, in place.

        ``sha256`` is set when exactly one shelf LoRA matches - by digest for a
        digest slot, by case-folded basename otherwise - and a digest slot's
        ``name`` becomes the shelf's filename, since a hash names nothing to a
        reader.
        """
        every = _chain_loaders(chain)
        by_name, digests = adapter_digest_index(hub)
        found = _slot_digests(every, (by_name, digests))
        for loader in every:
            digest = found.get((str(loader["node_id"]), str(loader["field"])))
            loader["sha256"] = digest
            if loader.get("by") != "digest":
                continue
            if digest is None:
                loader["name"] = str(loader["value"])[:12]
                continue
            try:
                filenames = _shelf_adapter(hub, digest)["filenames"]
            except HTTPException as exc:
                logger.info(
                    "Digest loader #%s names shelf LoRA %s, whose name cannot be "
                    "read, so it is shown by its digest: %s",
                    loader["node_id"],
                    digest,
                    exc.detail,
                )
                loader["name"] = digest[:12]
                continue
            loader["name"] = lora_display_name(filenames[-1]) if filenames else digest

    def _chain_loaders(chain: dict) -> list[dict]:
        """Every loader of *chain*: the trunk's, then each lane's."""
        return chain["loaders"] + [
            loader for lane in chain.get("lanes") or [] for loader in lane["loaders"]
        ]

    def _loader_payload(loader: dict) -> LoraChainLoader:
        return LoraChainLoader(
            node_id=str(loader["node_id"]),
            class_type=loader.get("class_type"),
            field=str(loader["field"]),
            filename=str(loader["value"]),
            name=loader["name"],
            strength=loader["strengths"].get("model"),
            # A model-only loader has no CLIP strength to show, and a loader
            # read untyped says nothing about its wiring either.
            strength_clip=loader["strengths"].get("clip"),
            sha256=loader.get("sha256"),
            on_shelf=loader.get("sha256") is not None,
        )

    def _sink_payload(sinks: list[dict], summary: str | None) -> LoraChainSink:
        return LoraChainSink(
            summary=summary,
            consumers=[LoraChainConsumer(**sink) for sink in sinks],
        )

    def _chain_payload(
        workflow_id: str, chain: dict, refusal: str | None, object_info
    ) -> LoraChain:
        model = chain.get("model_source")
        clip = chain.get("clip_source")
        same_node = bool(model and clip and clip["node_id"] == model["node_id"])

        def added_class(with_clip: bool) -> str | None:
            # The class plan_lora_chain puts in, named before the owner picks.
            if refusal is not None:
                return None
            added = "LoraLoader" if with_clip else "LoraLoaderModelOnly"
            return added if added in (object_info or {}) else None

        lanes = []
        for lane in chain.get("lanes") or []:
            source = lane["source"]
            lanes.append(
                LoraChainLane(
                    source=None
                    if source is None
                    else LoraChainSource(
                        node_id=str(source["node_id"]),
                        class_type=source.get("class_type"),
                        outputs=["MODEL"],
                    ),
                    sampler=LoraChainPass(**lane["pass"]),
                    sink=_sink_payload(lane["sinks"], lane.get("sink_summary")),
                    loaders=[_loader_payload(loader) for loader in lane["loaders"]],
                    added_loader_class=added_class(
                        any(sink["type"] == "CLIP" for sink in lane["sinks"])
                    ),
                )
            )
        return LoraChain(
            workflow_id=workflow_id,
            editable=refusal is None,
            refusal=refusal,
            source=None
            if model is None
            else LoraChainSource(
                node_id=str(model["node_id"]),
                class_type=model.get("class_type"),
                outputs=["MODEL", "CLIP"] if same_node else ["MODEL"],
            ),
            clip_source=None
            if clip is None or same_node
            else LoraChainClipSource(
                node_id=str(clip["node_id"]), class_type=clip.get("class_type")
            ),
            sink=_sink_payload(chain["sinks"], chain.get("sink_summary")),
            loaders=[_loader_payload(loader) for loader in chain["loaders"]],
            # No trunk to add to when every pass loads its own model.
            added_loader_class=added_class(clip is not None) if model else None,
            lanes=lanes,
            branch_note=chain.get("branch_note"),
        )

    @router.get(
        "/workflows/{workflow_id}/lora-chain",
        summary="A workflow's LoRA chain",
        description=(
            "The LoRA loaders between this workflow's model source and what "
            "reads the model, in the order a run applies them, each with its "
            "strength and the shelf LoRA it loads. Typed from ComfyUI's "
            "object_info. Where the model forks, loaders is the trunk every "
            "pass reads and lanes holds one entry per pass. When ComfyUI "
            "cannot be reached, or the chain is one PixlStash cannot edit "
            "honestly (loaders that start from different places, CLIP passed "
            "in another order than the model), editable is false, refusal says "
            "why, and the loaders are still listed as read from the graph."
        ),
        response_model=LoraChain,
        responses={
            404: {"description": "This machine has no such card."},
            409: {"description": "There is no graph for this card."},
        },
    )
    def get_lora_chain(request: Request, workflow_id: str):
        server.auth.ensure_secure_when_required(request)
        hub = _hub()
        _workflow, card = _require_base(hub, workflow_id)
        # Cached: the inspector asks on every card it selects, the map is
        # megabytes, and an unreachable ComfyUI would otherwise cost a full
        # timeout per click. This read only DRAWS the chain; the PUT that
        # rewires it reads a fresh map.
        object_info, error = _read_object_info(
            _comfyui_url(_user(request)), cached=True
        )
        graph = _card_source(
            card, workflow_id=_workflow.workflow_id, object_info=object_info
        ).graph
        chain = None
        if object_info is None:
            refusal = (
                "PixlStash could not reach ComfyUI, so it cannot tell how this "
                f"workflow's LoRAs are wired; they can only be looked at: {error}"
            )
        else:
            try:
                chain = read_lora_chain(graph, object_info)
                refusal = None
            except LookupError as exc:
                logger.info(
                    "Workflow %s's LoRA chain is shown read-only: %s", workflow_id, exc
                )
                refusal = str(exc)
        if chain is None:
            chain = read_lora_chain_untyped(graph, object_info)
        _shelf_chain(hub, chain)
        return _chain_payload(workflow_id, chain, refusal, object_info)

    def _chain_plan(
        hub,
        graph: dict,
        object_info: dict,
        asked_entries: list[LoraChainEntry],
        asked_lanes: list[list[LoraChainEntry]] | None,
    ) -> dict:
        """``plan_lora_chain`` for a chain asked in ``LoraChainEdit``'s shape.

        Shared by Edit LoRAs and the clone that carries a chain. Raises the
        409 an unknown loader, a LoRA not on the shelf or a chain PixlStash
        cannot edit honestly answers.
        """
        try:
            chain = read_lora_chain(graph, object_info)
        except LookupError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        _shelf_chain(hub, chain)
        loaded = {
            loader["node_id"]: loader.get("sha256") for loader in _chain_loaders(chain)
        }

        def planned(asked: list[LoraChainEntry]) -> list[dict]:
            entries: list[dict] = []
            for entry in asked:
                if entry.node_id is not None:
                    wanted = entry.sha256.strip().lower() if entry.sha256 else None
                    if (
                        wanted
                        and entry.node_id in loaded
                        and loaded[entry.node_id] != wanted
                    ):
                        raise HTTPException(
                            status_code=409,
                            detail=(
                                f"Loader #{entry.node_id} loads another LoRA, and a "
                                "loader cannot be pointed at a different one here. "
                                "Delete it and add the new one."
                            ),
                        )
                    entries.append(
                        {"node_id": entry.node_id, "strength": entry.strength}
                    )
                    continue
                try:
                    adapter = _shelf_adapter(hub, entry.sha256)
                except HTTPException as exc:
                    if exc.status_code == 503:
                        raise
                    # Not on the shelf, or not a LoRA: the chain the owner asked for
                    # cannot be built, which is this route's conflict and not a
                    # malformed request.
                    raise HTTPException(status_code=409, detail=exc.detail) from exc
                entries.append(
                    {
                        "node_id": None,
                        "adapter": adapter,
                        "strength": entry.strength,
                        "name": lora_display_name(
                            (adapter["filenames"] or [adapter["sha256"]])[-1]
                        ),
                    }
                )
            return entries

        entries = planned(asked_entries)
        lanes = None if asked_lanes is None else [planned(lane) for lane in asked_lanes]
        try:
            return plan_lora_chain(graph, chain, entries, object_info, lanes)
        except LookupError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.put(
        "/workflows/{workflow_id}/lora-chain",
        summary="Edit a workflow's LoRA chain",
        description=(
            "Write a copy of this workflow with its LoRA chain as the owner "
            "left it: entries in apply order (and, for a forked chain, lanes: "
            "one list per pass), an existing loader by node_id "
            "(moved and re-weighted, its id kept), a new one by the shelf "
            "sha256 of its LoRA, and every loader left out deleted. One call "
            "is one new workflow and this one is not changed, unless "
            "overwrite asks for the edit to be saved over this one. That is "
            "its next version: the versions before are kept and its graph is "
            "the newest (an automatic workflow's first overwrite keeps the "
            "graph read off its pictures as version 1). Its name, pictures "
            "and recipes stay. dry_run answers the list of changes and writes "
            "nothing."
        ),
        response_model=LoraChainSaved,
        status_code=201,
        responses={
            200: {
                "model": LoraChainSaved,
                "description": (
                    "A dry run (the changes, nothing written), or an "
                    "overwrite (this workflow, changed)."
                ),
            },
            404: {"description": "This machine has no such card."},
            409: {
                "description": (
                    "No graph, nothing changed, an unknown or repeated loader, a "
                    "LoRA not on the shelf or not in this ComfyUI, a chain "
                    "PixlStash cannot edit honestly, or an overwrite of a "
                    "workflow that got another version meanwhile."
                )
            },
            413: {
                "description": "The graph is past the size a stored workflow may be."
            },
            503: {"description": "ComfyUI could not be reached."},
        },
    )
    def edit_lora_chain(
        request: Request,
        response: Response,
        workflow_id: str,
        payload: LoraChainEdit = Body(...),
    ):
        server.auth.ensure_secure_when_required(request)
        hub = _hub()
        workflow, card = _require_base(hub, workflow_id)
        # Read before the source so an editor document converts against the
        # same map; required after it, so a card with no graph is still a 409.
        read = _read_object_info(_comfyui_url(_user(request)))
        source = _card_source(
            card, workflow_id=workflow.workflow_id, object_info=read[0]
        )
        object_info = _require_object_info(
            read,
            "what its nodes hand on, so it cannot rewire this workflow's LoRAs",
        )
        graph = deepcopy(source.graph)
        plan = _chain_plan(hub, graph, object_info, payload.entries, payload.lanes)
        try:
            if not plan["changes"]:
                raise HTTPException(
                    status_code=409,
                    detail="Nothing changed: this is the chain the workflow has.",
                )
            if payload.dry_run:
                response.status_code = 200
                return LoraChainSaved(dry_run=True, changes=plan["changes"])
            apply_lora_chain(graph, plan, object_info)
        except LookupError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if payload.overwrite:
            if not card.manual and (
                not card.variants
                or workflow_of_variant(hub, card.variants[0]) != workflow.workflow_id
            ):
                # `_edited_graph_for` finds a workflow's versions through the
                # card's first variant: a card without one would answer 200
                # here and never be read back. Its other condition, that the
                # card is the workflow's base card, is what `_require_base`
                # handed us.
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "PixlStash cannot save over this workflow: its graph is "
                        "not read off its pictures. Save it as a new workflow."
                    ),
                )
            _store_over(
                hub,
                workflow,
                graph,
                source.document_keys(),
                "chain",
                source.workflow_version,
                original=source.graph,
            )
            response.status_code = 200
            _announce(request, [workflow.workflow_id], "changed")
            return LoraChainSaved(
                dry_run=False,
                workflow_id=workflow.workflow_id,
                overwritten=True,
                changes=plan["changes"],
            )
        asked = re.sub(r"\.json$", "", (payload.name or "").strip(), flags=re.I)
        stem = download_stem(asked) if asked else ""
        name, landed = _store_copy(
            hub,
            stem or f"{_file_stem(card, workflow.name)} (edited)",
            graph,
            source.document_keys(),
            "chain",
            workflow,
            card,
            source,
        )
        _announce(request, [landed], "imported")
        return LoraChainSaved(
            dry_run=False, name=name, workflow_id=landed, changes=plan["changes"]
        )

    def _hidden_models() -> set[int]:
        """The models the active library hides: never offered as a choice."""
        return set(hidden_model_ids(_hub(), _library_uuid()))

    def _swap_models(hub) -> dict[int, SwapModel]:
        """Every shelf row a clone could load, by id. Engines are PixlStash's own."""
        return {
            int(row["id"]): SwapModel(
                id=row["id"],
                filename=row["filename"],
                display_name=row["display_name"],
                base_model=known_base_model(row),
                file_kind=row["file_kind"],
                family=row["family"],
            )
            for row in hub.fetchall(
                "SELECT id, filename, display_name, base_model, "
                "base_model_canonical, base_model_source, file_kind, family "
                "FROM model WHERE filename IS NOT NULL AND file_kind <> ?",
                (FILE_ENGINE,),
            )
        }

    def _swap_slots(
        graph: dict, models: dict[int, SwapModel], index: tuple
    ) -> list[tuple[str, str, SwapSlot]]:
        """``(class_type, widget, slot)`` per model file *graph* names, once each.

        Read through ``iter_model_fields_api``, the walk ``apply_filename_swap``
        rewrites through, so a file the dialog offers is one the swap reaches.
        Only values ending in a model extension: anything else (PixlStash's own
        node naming a shelf row by id) is not a filename a clone can swap.
        """
        by_name, _by_digest, _filenames, _names = index
        slots: dict[str, tuple[str, str, SwapSlot]] = {}
        for _node_id, class_type, widget, value in iter_model_fields_api(graph):
            if value in slots or not value.lower().endswith(MODEL_EXTENSIONS):
                continue
            if LORA_FILENAME_FIELD_RE.match(widget):
                kind = "lora"
            elif "CLIPVision" in class_type:
                # `clip_name` on a vision loader is an image encoder, not a
                # text encoder: a row offering text encoders would write T5
                # into an IPAdapter's vision slot.
                kind = "clip_vision"
            else:
                kind = slot_kind(widget)
            ids = by_name.get(normalized_filename(value), set())
            slots[value] = (
                class_type,
                widget,
                SwapSlot(
                    filename=value,
                    kind=kind,
                    model=models.get(next(iter(ids))) if len(ids) == 1 else None,
                ),
            )
        return list(slots.values())

    def _base_candidates(
        request: Request, found: list[tuple[str, str, SwapSlot]], checkpoints: list
    ) -> list[SwapModel]:
        """The checkpoints the workflow's first base loader could load.

        The shelf keeps a diffusion-only UNET and an all-in-one checkpoint under
        one kind, so without this a UNETLoader graph is offered SDXL
        checkpoints. Narrowed by the loader's own file type (a GGUF loader is
        offered GGUF files) and, when ComfyUI answers, by what that loader
        lists. ComfyUI down keeps every file of the right type: the clone's own
        check refuses the rest.
        """
        base = next(
            (entry for entry in found if entry[2].kind in BASE_MODEL_KINDS), None
        )
        if base is None:
            return checkpoints
        class_type, widget, slot = base
        extension = os.path.splitext(slot.filename)[1].lower()
        kept = [
            m
            for m in checkpoints
            if os.path.splitext(m.filename)[1].lower() == extension
        ]
        object_info, error = _read_object_info(_comfyui_url(_user(request)))
        options = listed_options(object_info, class_type, widget)
        if not options:
            logger.info(
                "Offering every %s checkpoint for %s unchecked, ComfyUI could "
                "not say what it lists: %s",
                extension,
                class_type,
                error or "the field is not enumerated",
            )
            return kept
        listed = {normalized_filename(option) for option in options}
        return [m for m in kept if normalized_filename(m.filename) in listed]

    def _base_key(base_model: str | None) -> str | None:
        """*base_model* as two spellings of one base model compare, or None."""
        return (base_model or "").strip().casefold() or None

    def _checkpoint_verdict(base_model: str | None, wanted: str | None) -> str | None:
        """How a checkpoint of *base_model* fits in place of one of *wanted*."""
        if wanted is None:
            return None
        if _base_key(base_model) is None:
            return "unknown"
        if _base_key(base_model) == _base_key(wanted):
            return "likely"
        family = family_of(base_model)
        return "maybe" if family and family == family_of(wanted) else "unlikely"

    def _cloud_checkpoints(
        loaders: list[tuple],
        object_info: dict | None,
        wanted: str,
        base_model: str | None,
        shelved: set[str],
    ) -> list[ModelFixCandidate]:
        """The checkpoints every one of *loaders* lists that are neither *wanted*
        nor *shelved*, the ones named most like *wanted* first."""
        listed = [
            options
            for cls, widget, _value, _kind, _node in loaders
            if (options := listed_options(object_info, cls, widget)) is not None
        ]
        if not listed:
            return []

        def squeezed(name: str) -> str:
            return re.sub(r"[^a-z0-9]", "", os.path.splitext(name)[0])

        found = []
        for name in listed[0][:MAX_CLOUD_CHECKPOINTS]:
            # Cloud's own words: one no file could have breaks the answer, and
            # reading the family off an endless one takes seconds.
            if (
                len(name) > MAX_CLOUD_NAME_CHARS
                or name.encode("utf-8", "ignore").decode("utf-8") != name
            ):
                continue
            plain = normalized_filename(name)
            if plain == wanted or plain in shelved:
                continue
            if not all(name in options for options in listed[1:]):
                continue
            label, source = identify([], [name])
            label = label if source == SOURCE_FILENAME else None
            alike = SequenceMatcher(None, squeezed(wanted), squeezed(plain)).ratio()
            found.append(
                (
                    -alike,
                    ModelFixCandidate(
                        filename=name,
                        base_model=label,
                        verdict=_checkpoint_verdict(label, base_model),
                        on_cloud_only=True,
                    ),
                )
            )
        return [c for _alike, c in sorted(found, key=lambda entry: entry[0])]

    def _replaced_base_model(
        graph: dict, models: dict[int, SwapModel], index: tuple, wanted: str
    ) -> str | None:
        """The base model a checkpoint replacing *wanted* should share, as labelled.

        Compared through ``_base_key``. The shelf's own for the file, where the shelf still holds it; else the
        one base model the graph's LoRAs and ControlNets agree on, since they
        are what a replacement of another base model would not match, when the
        graph loads only this one base model. None when neither says, or they
        disagree: the offer is then not narrowed. A shelf checkpoint of no
        known base model is not offered while one that matches is: nothing
        says it does.
        """
        slots = [slot for _cls, _widget, slot in _swap_slots(graph, models, index)]
        own = next(
            (
                slot.model.base_model
                for slot in slots
                if slot.model is not None
                and normalized_filename(slot.filename) == wanted
            ),
            None,
        )
        if _base_key(own):
            return own.strip()
        if sum(slot.kind in BASE_MODEL_KINDS for slot in slots) > 1:
            # ponytail: which LoRAs feed which base model is the lane walk's
            # (`lora-chain`); a graph with two says nothing here instead.
            return None
        # One spelling per base model, keyed as two spellings compare.
        adapters = {
            _base_key(slot.model.base_model): slot.model.base_model.strip()
            for slot in slots
            if slot.kind in ("lora", "controlnet")
            and slot.model is not None
            and _base_key(slot.model.base_model)
        }
        if len(adapters) == 1:
            return next(iter(adapters.values()))
        if adapters:
            logger.info(
                "Offering every checkpoint in place of %s: its LoRAs and "
                "ControlNets name several base models (%s)",
                wanted,
                ", ".join(sorted(adapters)),
            )
        return None

    def _fix_replacements(
        request: Request,
        card,
        graph: dict,
        models: dict[int, SwapModel],
        index: tuple,
        replacing: str,
        kind: str | None,
        cached: bool = False,
        grouped: bool = False,
    ) -> tuple[list[ModelFixCandidate], str | None, bool | None, str | None]:
        """What the Workflow tab may offer in place of *replacing*.

        Read off the graph a run submits, with the owner's fixes applied, so a
        replacement that has gone missing too is answered for the loader it
        sits in. Every filter below is required, a checkpoint's base model
        only while a loadable one has it:

        * **It goes with the checkpoint** (VAEs and text encoders):
          :func:`propose_companions` for the graph's base model, which is the
          owner's workflow sets first, then the recipes and ComfyUI runs that
          loaded the two together. ``declared`` entries are the cold case and
          are marked by their ``via``.
        * **It has the missing one's base model** (checkpoints):
          :func:`_replaced_base_model`, so it matches the LoRAs around it.
          Where that says nothing, the base model the missing file's own name
          reads as by whole tokens (``identify``'s ``filename`` source, never
          a fuzzy match), and then any checkpoint of its family.
          When no loadable checkpoint has it, every loadable one is offered
          instead, as when nothing says which it was, and the answer says it
          is not narrowed. A missing checkpoint with nothing to pick is a
          dead end, and the base model of a file that is gone is often a
          guess off its LoRAs that the owner cannot correct. With *grouped*
          every loadable one is offered regardless, each with its
          ``verdict``, for a picker that files them under headings.
        * **The loader can load it**: listed by every loader naming the file,
          by the rule the rewrite writes it with (:func:`listed_as`), when
          ComfyUI answers; of the same file type when it cannot be asked. A
          GGUF loader lists safetensors too; a core one never lists GGUF.
          When ComfyUI answers, a file the loader does not list passes too
          where a run would swap a PixlStash loader in for it
          (``run_service.plan_pixlstash_swap``, #1605; a checkpoint by shelf
          row, :func:`swap_in_pack_nodes`, only with ComfyUI on this
          computer), marked ``loader``.

        One shelf file of the kind whose name reads as *replacing*'s, renamed
        (:func:`_likely_same_file`), is offered first and marked ``likely``
        without the first two filters: it is the file the graph asks for, as
        far as anything here can tell. Nothing loads it until the owner saves
        the pick the Workflow tab makes of it.

        Returns:
            ``(candidates, reason, narrowed, base_model)``, *reason* set only
            when there are none, *narrowed* whether a checkpoint's were held
            to a base model (None for any other kind), *base_model* the label
            a checkpoint's verdicts were read against.

        Raises:
            HTTPException: 409 when the graph loads *replacing* in no slot a
                fix can fill (of *kind*, when given).
        """
        _apply_model_fixes(card, graph, None)
        wanted = normalized_filename(replacing)
        every_loader = [
            (cls, widget, value, fix_kind, node_id)
            for node_id, cls, widget, value in iter_model_fields_api(graph)
            if normalized_filename(value) == wanted
            and (fix_kind := model_fix_kind(cls, widget)) is not None
        ]
        loaders = [entry for entry in every_loader if kind in (None, entry[3])]
        if not loaders and every_loader:
            raise HTTPException(
                status_code=409,
                detail=(
                    "This workflow loads that model as a "
                    + " and a ".join(
                        _FIX_KIND_NAMES[k] for k in sorted({e[3] for e in every_loader})
                    )
                    + f", not a {_FIX_KIND_NAMES[kind]}."
                ),
            )
        if not loaders:
            raise HTTPException(
                status_code=409, detail="This workflow does not load that model."
            )
        kinds = {entry[3] for entry in loaders}
        if len(kinds) > 1:
            # One file in slots of two kinds: which the owner means is a
            # guess, and serving one would hide the other's answer.
            raise HTTPException(
                status_code=409,
                detail=(
                    "This workflow loads that model as a "
                    + " and a ".join(_FIX_KIND_NAMES[k] for k in sorted(kinds))
                    + "; say which kind to replace."
                ),
            )
        kind = kinds.pop()
        base_model = None
        # A replacement is offered, so a model this library hides is not one.
        hidden = _hidden_models()
        # `wider`: the checkpoints of another base model, offered only when
        # none in `candidates` can be loaded.
        candidates, wider = [], []
        likely = _likely_same_file(
            wanted,
            [m for m in models.values() if m.file_kind == kind and m.id not in hidden],
        )
        # Whether *base_model* is only what the missing file's name reads as.
        by_name = False

        def held(verdict: str | None) -> bool:
            """Whether a checkpoint of *verdict* is offered as a match."""
            return verdict in (None, "likely") or (by_name and verdict == "maybe")

        if kind == FILE_CHECKPOINT:
            base_model = _replaced_base_model(graph, models, index, wanted)
            if base_model is None:
                # Neither the shelf nor the graph's LoRAs say: the file's own
                # name, read as the shelf reads a scanned file's
                # (`krea2_turbo_int8_convrot` is Krea 2 Turbo). A name says
                # the family more surely than the release, so the offer is
                # held to the family: any Krea 2 on the shelf, not only Turbo.
                # Only a whole-token match: a fuzzy one (`hunyuan` inside a
                # longer word) is a guess the owner cannot correct here.
                guess, source = identify([], [replacing])
                if source == SOURCE_FILENAME:
                    base_model, by_name = guess, True
            shelf = sorted(
                (
                    m
                    for m in models.values()
                    if m.file_kind == FILE_CHECKPOINT
                    and normalized_filename(m.filename) != wanted
                    and m.id not in hidden
                ),
                key=lambda m: (m.display_name or m.filename).lower(),
            )
            for m in shelf:
                verdict = _checkpoint_verdict(m.base_model, base_model)
                same = grouped or held(verdict)
                (candidates if same else wider).append(
                    ModelFixCandidate(
                        id=m.id,
                        filename=m.filename,
                        display_name=m.display_name,
                        base_model=m.base_model,
                        verdict=verdict,
                    )
                )
        else:
            base = next(
                (
                    slot.model
                    for _cls, _widget, slot in _swap_slots(graph, models, index)
                    if slot.kind in BASE_MODEL_KINDS and slot.model is not None
                ),
                None,
            ) or next(
                (
                    models.get(int(value))
                    for _node, _cls, widget, value in iter_model_fields_api(graph)
                    if widget == SHELF_ID_FIELD and value.isdigit()
                ),
                None,
            )
            if base is not None and base.file_kind == FILE_CHECKPOINT:
                candidates = [
                    ModelFixCandidate(
                        id=entry["id"],
                        filename=entry["filename"],
                        display_name=entry["display_name"],
                        via=entry["via"],
                        verdict=_VIA_VERDICTS.get(entry["via"]),
                    )
                    for entry in propose_companions(_hub(), base.id, index)[kind]
                    if entry["id"] not in hidden
                ]
            elif likely is None:
                return [], "no_checkpoint", None, None
        if likely is not None:
            # First, whatever else says it goes with the workflow: the file
            # the graph asks for, renamed, is the likeliest of all.
            same = next((c for c in candidates if c.id == likely.id), None)
            candidates = [
                (
                    same
                    or ModelFixCandidate(
                        id=likely.id,
                        filename=likely.filename,
                        display_name=likely.display_name,
                        base_model=likely.base_model
                        if kind == FILE_CHECKPOINT
                        else None,
                        # Named like the missing file: a companion's likeliest.
                        verdict=(
                            _checkpoint_verdict(likely.base_model, base_model)
                            if kind == FILE_CHECKPOINT
                            else "likely"
                        ),
                    )
                ).model_copy(update={"likely": True}),
                *(c for c in candidates if c.id != likely.id),
            ]
            wider = [c for c in wider if c.id != likely.id]
        candidates = [
            c for c in candidates if normalized_filename(c.filename) != wanted
        ]
        narrowed = base_model is not None if kind == FILE_CHECKPOINT else None
        comfyui_url = _comfyui_url(_user(request))
        # Comfy Cloud ships checkpoints the shelf knows nothing of.
        ships = kind == FILE_CHECKPOINT and comfy_cloud.is_cloud(comfyui_url)
        if not candidates and not wider and not ships:
            return [], "none_go_with_it", narrowed, base_model
        if cached:
            # The inspector's ask, once per model row of every workflow it
            # selects: what each loader lists comes from the map already
            # held. A pick made from it is checked by the run that loads it.
            object_info, error = _read_object_info(comfyui_url, cached=True)
        else:
            object_info, error = _read_object_info(comfyui_url)
        if ships:
            shelved = {normalized_filename(c.filename) for c in [*candidates, *wider]}
            # Hidden in this library, so not offered as Comfy Cloud's either.
            shelved |= {
                normalized_filename(m.filename)
                for m in models.values()
                if m.id in hidden
            }
            for shipped in _cloud_checkpoints(
                loaders, object_info, wanted, base_model, shelved
            ):
                # A name says the family more surely than the release.
                same = grouped or held(shipped.verdict) or shipped.verdict == "maybe"
                (candidates if same else wider).append(shipped)

        # A checkpoint loads off the shelf by row only where ComfyUI is on this
        # computer: the pack's checkpoint loader reads the file, it cannot
        # fetch one.
        row_of = (
            _shelf_checkpoint(_hub())
            if kind == FILE_CHECKPOINT and _comfyui_is_here(request)
            else None
        )

        def through_pack(node_id, widget, value, filename, info, fix_kind):
            """The PixlStash loader a run would load *filename* through in
            *node_id*'s place, by the run's own rule, or None."""
            if fix_kind == FILE_CHECKPOINT and row_of is not None:
                return _checkpoint_off_the_shelf(
                    graph, node_id, widget, filename, info, row_of
                )
            plan, _refusal = run_service.plan_pixlstash_swap(
                graph,
                node_id,
                fix_kind,
                {value: filename},
                info,
                _shelf_digest(_hub(), fix_kind),
            )
            return plan["class_type"] if plan is not None else None

        def loadable(candidates, info, log=True):
            """The candidates every loader naming the file can load, given *info*."""
            for cls, widget, value, fix_kind, node_id in loaders:
                options = listed_options(info, cls, widget)
                if options is not None:
                    # Listed by this loader, or loadable through a PixlStash
                    # one swapped in for it (#1605), by the run's own rule.
                    kept = []
                    for c in candidates:
                        if listed_as(c.filename, options):
                            kept.append(c)
                            continue
                        loader = through_pack(
                            node_id, widget, value, c.filename, info, fix_kind
                        )
                        if loader is not None:
                            kept.append(c.model_copy(update={"loader": loader}))
                    candidates = kept
                else:
                    if log:
                        logger.info(
                            "Offering %s replacements for %s by file type, "
                            "ComfyUI could not say what it lists: %s",
                            cls,
                            value,
                            error or "the field is not enumerated",
                        )
                    extension = os.path.splitext(value)[1].lower()
                    candidates = [
                        c
                        for c in candidates
                        if os.path.splitext(c.filename)[1].lower() == extension
                    ]
            return candidates

        found = loadable(candidates, object_info)
        if grouped and narrowed:
            # Nothing was held back, so narrowed says whether it would be.
            # The likely name match is offered ungrouped whatever its base
            # model, so it counts here too.
            narrowed = any(held(c.verdict) or c.likely for c in found)
        if found:
            return found, None, narrowed, base_model
        if wider:
            logger.info(
                "No loadable checkpoint of base model %s to replace %s with: "
                "trying every checkpoint instead",
                base_model,
                wanted,
            )
            candidates, narrowed = wider, False
            found = loadable(candidates, object_info, log=False)
            if found:
                return found, None, narrowed, base_model
        pack = [cls for cls, _widgets in run_service.PIXLSTASH_SWAP_LOADERS.values()]
        if object_info is not None and any(cls not in object_info for cls in pack):
            # Would installing ComfyUI-PixlStash make one loadable in EVERY
            # loader naming the file? Asked by the same filter, pack declared.
            with_pack = {**{cls: {} for cls in pack}, **object_info}
            if loadable(candidates, with_pack, log=False):
                return [], "needs_pixlstash_nodes", narrowed, base_model
        return [], "none_loadable", narrowed, base_model

    @router.get(
        "/workflows/{workflow_id}/model-swap",
        summary="What a workflow could be cloned onto",
        description=(
            "The model files this workflow loads, the shelf's checkpoints, VAEs "
            "and text encoders to choose from, and - once a checkpoint is "
            "chosen - the VAEs and text encoders recipes on this machine, or "
            "runs read off ComfyUI's history, have run "
            "beside it, and the LoRAs and ControlNets trained on another "
            "family. When no recipe or run answers, support files whose layout "
            "the checkpoint's architecture declares are proposed as "
            "`declared`, never as evidence."
        ),
        response_model=ModelSwapOptions,
        responses={
            404: {"description": "No such workflow, or no such checkpoint."},
            409: {"description": "There is no graph to clone."},
        },
    )
    def read_model_swap(
        request: Request,
        workflow_id: str,
        checkpoint_id: int | None = None,
        replacing: str | None = Query(None, min_length=1, max_length=MAX_VALUE_LENGTH),
        slot_kind: Literal["checkpoint", "vae", "text_encoder"] | None = None,
        cached: bool = Query(
            False,
            description=(
                "With replacing: read what each loader lists from ComfyUI's "
                "object_info as last read, up to a minute ago, instead of "
                "reading it again. For a screen that asks on every selection."
            ),
        ),
        grouped: bool = Query(
            False,
            description=(
                "With replacing a checkpoint: offer every checkpoint the "
                "loader can load, each with its `verdict`, rather than only "
                "those of the missing one's base model. For a picker that "
                "files them under headings."
            ),
        ),
    ):
        server.auth.ensure_secure_when_required(request)
        hub = _hub()
        _workflow, card = _require_base(hub, workflow_id)
        # The graph is read on the proposal call too: the LoRA flags are about
        # the files it names.
        source = _card_source(
            card,
            workflow_id=_workflow.workflow_id,
            comfyui_url=_comfyui_url(_user(request)),
        )
        models = _swap_models(hub)
        index = recipe_asset_index(hub)
        found = _swap_slots(source.graph, models, index)

        # `models` stays whole: it also names what the graph already loads.
        hidden = _hidden_models()

        def of_kind(kind: str) -> list[SwapModel]:
            return sorted(
                (
                    m
                    for m in models.values()
                    if m.file_kind == kind and m.id not in hidden
                ),
                key=lambda m: (m.display_name or m.filename).lower(),
            )

        options = ModelSwapOptions(
            slots=[slot for _cls, _widget, slot in found],
            checkpoints=[],
            vaes=of_kind(FILE_VAE),
            text_encoders=of_kind(FILE_TEXT_ENCODER),
        )
        if replacing is not None:
            # The Workflow tab's "Replace with…", not the clone dialog.
            (
                options.replacements,
                options.replacements_reason,
                options.replacements_narrowed,
                options.replacing_base_model,
            ) = _fix_replacements(
                request,
                card,
                deepcopy(source.graph),
                models,
                index,
                replacing,
                slot_kind,
                cached=cached,
                grouped=grouped,
            )
            if slot_kind in OFFERED_KINDS and not any(
                c.likely for c in options.replacements or []
            ):
                options.refile = _misfiled_copy(
                    hub, models, replacing, slot_kind, hidden
                )
            return options
        if checkpoint_id is None:
            # Asked once, on open: the choice lists are what the dialog draws
            # then, and it does not re-read them per checkpoint.
            options.checkpoints = _base_candidates(
                request, found, of_kind(FILE_CHECKPOINT)
            )
            return options
        chosen = models.get(checkpoint_id)
        if chosen is None or chosen.file_kind != FILE_CHECKPOINT:
            raise HTTPException(status_code=404, detail="Unknown checkpoint.")
        options.checkpoint_family = family_of(chosen.base_model)
        options.checkpoint_modality = modality_of(chosen.base_model)
        options.proposals = {
            kind: [
                SwapProposal(**entry) for entry in entries if entry["id"] not in hidden
            ]
            for kind, entries in propose_companions(hub, checkpoint_id, index).items()
        }
        # Only where both sides fold to a known family and differ in family
        # or modality: an unknown family is never a flag, and a VAE or text
        # encoder carries no base model to compare (evidence answers for
        # those, not a table).
        for slot in options.slots:
            if slot.kind not in ("lora", "controlnet") or slot.model is None:
                continue
            if families_clash(slot.model.base_model, chosen.base_model):
                options.flags.append(
                    SwapFlag(
                        filename=slot.filename,
                        kind=slot.kind,
                        base_model=slot.model.base_model,
                        family=family_of(slot.model.base_model),
                        modality=modality_of(slot.model.base_model),
                    )
                )
        return options

    def _closest_pairs(
        slots: list[SwapSlot],
        models: list[SwapModel],
        fits: Callable[[SwapSlot, SwapModel], bool] | None = None,
    ) -> list[tuple[SwapSlot, SwapModel]]:
        """*slots* paired with *models* by filename, the closest pair first.

        Each slot and each model is paired at most once, and only where
        *fits* (``(slot, model) -> bool``, when given) allows.
        """
        # ponytail: name similarity, the only thing telling two files of one
        # kind apart (two experts of a base model, a video and an audio VAE);
        # a shelf role per file would replace it.
        ranked = sorted(
            (
                -SequenceMatcher(
                    None,
                    normalized_filename(slot.filename),
                    normalized_filename(model.filename),
                ).ratio(),
                i,
                j,
            )
            for i, slot in enumerate(slots)
            for j, model in enumerate(models)
            if fits is None or fits(slot, model)
        )
        paired: dict[int, int] = {}
        for _ratio, i, j in ranked:
            if i not in paired and j not in paired.values():
                paired[i] = j
        return [(slots[i], models[paired[i]]) for i in sorted(paired)]

    def _pair_bases(
        found: list[tuple[str, str, SwapSlot]],
        checkpoints: list[SwapModel],
        live_files: set[str] | None = None,
    ) -> list[tuple[SwapSlot, SwapModel]]:
        """Each base slot of *found* with the set checkpoint it takes, in graph order.

        Paired by filename, closest pair first, so a high-noise file is
        replaced by the high-noise one of a Wan 2.2 pair, a set holding only
        the low-noise expert replaces the low-noise file, and a graph loading
        one expert takes the set's matching one. A slot left over keeps its
        file.

        The slots some output reads (*live_files*, the files a live loader
        names; ``None`` when nothing says) are paired first: a leftover
        loader wired into nothing never runs, so a set's one checkpoint whose
        name reads closer to it would change nothing the run makes.
        """
        bases = [slot for _c, _w, slot in found if slot.kind in BASE_MODEL_KINDS]
        live = [s for s in bases if live_files is None or s.filename in live_files]
        pairs = _closest_pairs(live, checkpoints)
        taken = {model.id for _slot, model in pairs}
        pairs += _closest_pairs(
            [s for s in bases if s not in live],
            [m for m in checkpoints if m.id not in taken],
        )
        return sorted(pairs, key=lambda pair: bases.index(pair[0]))

    def _clip_type(node: dict) -> str | None:
        """A CLIP loader node's ``type``, or None for any other node."""
        class_type = node.get("class_type", "")
        value = (node.get("inputs") or {}).get("type")
        if (
            isinstance(value, str)
            and "CLIPVision" not in class_type
            and any(
                f.startswith("clip_name") for f in model_filename_fields(class_type)
            )
        ):
            return value
        return None

    def _loads(slot: SwapSlot, model: SwapModel) -> bool:
        """Whether *slot* already loads *model*'s file.

        Only when its name is that shelf row (``SwapSlot.model``); a name the
        shelf cannot pin to one row is compared whole, so a generic
        ``diffusion_pytorch_model.safetensors`` in another folder is swapped
        rather than read as the same file.
        """
        if slot.model is not None:
            return slot.model.id == model.id
        return (
            slot.filename.replace("\\", "/").casefold()
            == model.filename.replace("\\", "/").casefold()
        )

    def _same_layout(slot: SwapSlot, model: SwapModel) -> bool:
        """Whether *model* has the layout of the file *slot* loads, when known."""
        family = slot.model.family if slot.model else None
        return bool(family) and model.family == family

    def _set_swaps(
        found: list[tuple[str, str, SwapSlot]],
        bases: list[tuple[SwapSlot, SwapModel]],
        members: list[SwapModel],
        picks: dict[str, int] | None = None,
    ) -> tuple[dict[str, str], dict[str, SwapModel]]:
        """The set's checkpoints, and which graph file each of its files replaces.

        Each base slot takes the checkpoint :func:`_pair_bases` paired it with
        (*bases*). The VAE and the text-encoder slots are each paired with the
        set's files of that kind in four passes, a file taken once:

        1. the owner's own pairing (*picks*, slot filename -> model id);
        2. a slot that already loads one of the set's files keeps it
           (:func:`_loads`), so a set holding the very files the workflow
           loads changes none of them;
        3. a slot takes the set's file of its own layout (``family``);
        4. when the set holds at least as many files of the kind as the graph
           has slots, every slot left takes one: the set's files go with the
           set's checkpoint, so a Krea 2 text encoder replaces a Z-Image one
           whatever their layouts. A set holding two builds of its encoder
           fills a single loader with one of them, never with neither: the
           old model's encoder is the one file known not to go with it.

        Where a pass leaves a choice (two files of one layout, or the fill of
        pass 4) it pairs by filename, closest pair first
        (:func:`_closest_pairs`), never in order: a ``video_vae`` slot takes
        the set's ``video_vae`` wherever the set lists it. A slot the set has
        nothing for keeps its file, and so does one no pass fills; a pick
        naming a file the graph has no slot of that kind for is ignored. Two slots of a kind are two different
        files (the slot list merges loaders naming one file), so one set file
        is never written over both.

        Returns:
            ``(swaps, filled)``: the graph's filename -> the set's, for the
            files that change, and every slot's filename -> the set's model
            it now loads, changed or not.
        """
        picks = picks or {}
        paired = {slot.filename: new for slot, new in bases}
        chosen: dict[str, SwapModel] = {
            slot.filename: paired[slot.filename]
            for _c, _w, slot in found
            if slot.kind in BASE_MODEL_KINDS and slot.filename in paired
        }
        for kind, file_kind in (("vae", FILE_VAE), ("clip", FILE_TEXT_ENCODER)):
            files = [m for m in members if m.file_kind == file_kind]
            slots = [slot for _c, _w, slot in found if slot.kind == kind]
            taken: set[int] = set()

            def pair(fits: Callable[[SwapSlot, SwapModel], bool] | None) -> None:
                pairs = _closest_pairs(
                    [slot for slot in slots if slot.filename not in chosen],
                    [m for m in files if m.id not in taken],
                    fits,
                )
                for slot, model in pairs:
                    taken.add(model.id)
                    chosen[slot.filename] = model

            pair(lambda slot, model: picks.get(slot.filename) == model.id)
            pair(_loads)
            pair(_same_layout)
            if len(files) >= len(slots):
                pair(None)
        ignored = {
            filename: model_id
            for filename, model_id in picks.items()
            if filename not in chosen or chosen[filename].id != model_id
        }
        if ignored:
            # A pick for a file the graph has no VAE or text-encoder slot for,
            # or of a model of another kind: the plan answers without it.
            logger.warning(
                "Ignored set-clone picks that fit no loader of their kind: %s",
                ignored,
            )
        swaps = {
            slot.filename: chosen[slot.filename].filename
            for _c, _w, slot in found
            if slot.filename in chosen and not _loads(slot, chosen[slot.filename])
        }
        return swaps, chosen

    def _other_type(kinds: set[str], wants: str) -> str:
        """The warning on a set that has only run in other kinds of workflow."""
        ran = " and ".join(sorted(_MATCH_TYPE_LABELS.get(k, k) for k in kinds))
        return f"Used for {ran}, not {_MATCH_TYPE_LABELS.get(wants, wants)}"

    def _wont_load(base, unswapped: list[dict], object_info: dict | None) -> str | None:
        """Why a set's clone would be refused, in words, or None.

        The refusal of *base*, the plan's base slot, names the loader that
        would read the file, as far as ComfyUI says one does.
        """
        if not unswapped:
            return None
        first = unswapped[0]
        if base is not None and first["was"] == base.filename and object_info:
            for cls, widget in (
                ("CheckpointLoaderSimple", "ckpt_name"),
                ("UNETLoader", "unet_name"),
                ("UnetLoaderGGUF", "unet_name"),
            ):
                options = listed_options(object_info, cls, widget)
                if options and listed_as(first["now"], options):
                    return f"Needs a {cls}"
        name = os.path.basename(first["now"].replace("\\", "/"))
        if first["reason"] == "several_on_comfyui":
            return f"ComfyUI has two files named {name}"
        return f"ComfyUI does not list {name}"

    @router.post(
        "/workflows/{workflow_id}/set-clone-plans",
        summary="What cloning a workflow onto each workflow set would write",
        description=(
            "For each set asked (its shelf model ids), the files the clone "
            "would take from it, each model loader before and after (its node "
            "class too, when a file of another type needs another loader, and "
            "the node pack that loader comes from), whether the set's "
            "checkpoint has the workflow's base model so its LoRAs are kept, "
            "and, when the clone would be refused, why. A set is warned about "
            "(`warning`), never refused, when the recipes naming its "
            "checkpoints are all of another kind of workflow than this one "
            "(its type, a video workflow told apart by whether it starts from "
            "a picture); a checkpoint no recipe names is warned about "
            "nothing. Read off the graph a "
            "run submits: where the owner replaced a model this machine lacks "
            "(`model-fix`), every file named for the graph (`swaps` and "
            "`takes` keys, `loaders[].was`, `base_filename`, "
            "`unpaired_bases`) is the replacement, and a set holding the "
            "original it stands in for changes nothing there. Nothing is "
            "written."
        ),
        response_model=SetClonePlans,
        responses={
            404: {"description": "This machine has no such workflow."},
            409: {"description": "There is no graph to clone."},
        },
    )
    def plan_set_clones(request: Request, workflow_id: str, body: SetClonePlansRequest):
        server.auth.ensure_secure_when_required(request)
        hub = _hub()
        _workflow, card = _require_base(hub, workflow_id)
        # Once per request, for every set: the dialog asks on open.
        object_info, error = _read_object_info(_comfyui_url(_user(request)))
        graph = deepcopy(
            _card_source(
                card, workflow_id=_workflow.workflow_id, object_info=object_info
            ).graph
        )
        # The graph a run submits, with the owner's replacements for models
        # this machine lacks in it, as `_fix_replacements` reads it: every
        # file the plan names is the one its loader loads, so a row that
        # holds a replacement is found by the file it shows. Written as the
        # fix names them (no `object_info`), never as a swapped-in loader.
        stands_for = {
            normalized_filename(fix["now"]): normalized_filename(fix["was"])
            for fix in _apply_model_fixes(card, graph, None)
        }
        models = _swap_models(hub)
        index = recipe_asset_index(hub)
        found = _swap_slots(graph, models, index)
        # The files a loader some output reads names, or None when ComfyUI
        # did not say which nodes are outputs: a leftover base loader wired
        # into nothing is neither the workflow's base model nor the slot a
        # set's checkpoint goes to.
        live = live_node_ids(graph, object_info) if object_info else None
        live_files = (
            None
            if live is None
            else {
                value
                for node_id, _c, _w, value in iter_model_fields_api(graph)
                if str(node_id) in live
            }
        )
        bases_found = [slot for _c, _w, slot in found if slot.kind in BASE_MODEL_KINDS]
        base = next(
            (s for s in bases_found if live_files is None or s.filename in live_files),
            bases_found[0] if bases_found else None,
        )
        old_base = (
            _base_key(
                _replaced_base_model(
                    graph, models, index, normalized_filename(base.filename)
                )
            )
            if base is not None
            else None
        )
        # A set is for the kind of workflow its checkpoints have run in: a
        # text-to-video model needs other nodes than a text-to-image graph
        # has. Another kind is warned about, not refused, and a checkpoint
        # no recipe names is not known to be for anything else.
        wants = match_type(
            card.workflow_type,
            [
                node.get("class_type") or ""
                for node in graph.values()
                if isinstance(node, dict)
            ],
        )
        ran_as = (
            model_workflow_types(
                hub, {i for ask in body.sets for i in ask.checkpoint_ids}, index
            )
            if wants
            else {}
        )
        if object_info is None:
            logger.info(
                "Planning clones of workflow %s onto workflow sets without "
                "ComfyUI (names unchecked, node packs unknown): %s",
                workflow_id,
                error,
            )
        loader_nodes = [
            (node_id, class_type)
            for node_id, class_type in dict.fromkeys(
                (node_id, class_type)
                for node_id, class_type, widget, _value in iter_model_fields_api(graph)
                if slot_kind(widget) in (*BASE_MODEL_KINDS, "vae", "clip")
                and "CLIPVision" not in class_type
            )
        ]
        plans = []
        for ask in body.sets:
            # A model the dialog read that has since left the shelf: planning
            # the rest would present a partial set as this one, so the set is
            # refused on its own, never the whole read.
            gone = [i for i in (*ask.model_ids, *ask.checkpoint_ids) if i not in models]
            # Each once: a repeated id would be one file for two loaders.
            members = [models[i] for i in dict.fromkeys(ask.model_ids) if i in models]
            # Named by the caller, never guessed from the members: a set's
            # checkpoint slot takes a checkpoint or an unclassified diffusion
            # file, and an upscaler beside no checkpoint is no base model.
            set_checkpoints = [
                models[i]
                for i in ask.checkpoint_ids
                if i in models
                and models[i].file_kind in (FILE_CHECKPOINT, FILE_UNKNOWN)
            ]
            bases = _pair_bases(found, set_checkpoints, live_files)
            # The one the graph's first base slot takes, which `old_base` is
            # read from; else whichever slot was paired.
            checkpoint = next(
                (new for slot, new in bases if slot is base),
                bases[0][1] if bases else None,
            )
            swaps, filled = _set_swaps(found, bases, members, ask.picks)
            # The original a replacement stands in for is no change: wherever
            # this workflow names it, the replacement is what loads.
            swaps = {
                was: now
                for was, now in swaps.items()
                if stands_for.get(normalized_filename(was)) != normalized_filename(now)
            }
            new_base = _base_key(checkpoint.base_model) if checkpoint else None
            keeps = old_base is not None and new_base == old_base
            pending = deepcopy(graph)
            loaders, _swapped, unswapped = _swap_files(
                request, pending, swaps, object_info
            )
            # The clone's own retype, so the diff shows the type it writes.
            retype_text_encoders(
                pending, _swapped_in_families(models, index, graph, swaps), object_info
            )
            rewritten = {str(row["node_id"]): row for row in loaders}
            kinds = set().union(*(ran_as.get(m.id, ()) for m in set_checkpoints))
            # The workflow's own reason first: it applies to every set.
            reason = (
                "This workflow loads no checkpoint"
                if base is None
                else "A model of this set is no longer on the shelf"
                if gone
                else "Has no checkpoint"
                if checkpoint is None
                else _wont_load(base, unswapped, object_info)
            )
            # Another kind of workflow is a warning, never a refusal: the
            # owner may know the model does this kind too.
            warning = (
                _other_type(kinds, wants)
                if not reason and kinds and wants not in kinds
                else None
            )
            if reason:
                fit = "wont_load"
            elif keeps:
                fit = "same_base_model"
            # The same source as `keeps`: the graph's base model as the shelf
            # or its LoRAs know it (`family_of` reads either spelling).
            elif family_of(checkpoint.base_model) and family_of(
                checkpoint.base_model
            ) == family_of(old_base):
                fit = "same_family"
            else:
                fit = "other"
            diffs = []
            for node_id, class_type in loader_nodes:
                fields = model_filename_fields(class_type)
                was_inputs = graph[node_id].get("inputs", {})
                now_node = pending[node_id]
                now_inputs = now_node.get("inputs", {})
                row = rewritten.get(str(node_id))
                diffs.append(
                    LoaderDiff(
                        node_id=str(node_id),
                        kind=next(
                            (
                                slot_kind(f)
                                for f in fields
                                if isinstance(was_inputs.get(f), str)
                            ),
                            "model",
                        ),
                        was_class=class_type,
                        now_class=now_node.get("class_type", class_type),
                        was=[
                            was_inputs[f]
                            for f in fields
                            if isinstance(was_inputs.get(f), str) and was_inputs[f]
                        ],
                        now=[
                            now_inputs[f]
                            for f in model_filename_fields(
                                now_node.get("class_type", class_type)
                            )
                            if isinstance(now_inputs.get(f), str) and now_inputs[f]
                        ],
                        pack=row["pack"] if row else None,
                        installed=row["installed"] if row else None,
                        was_type=_clip_type(graph[node_id]),
                        now_type=_clip_type(now_node),
                    )
                )
            # A loader wired into nothing is no loader the set has to fill.
            essentials = [
                slot
                for _c, _w, slot in found
                if slot.kind in (*BASE_MODEL_KINDS, "vae", "clip")
                and (live_files is None or slot.filename in live_files)
            ]
            set_ids = {
                m.id
                for m in (
                    *set_checkpoints,
                    *(
                        m
                        for m in members
                        if m.file_kind in (FILE_VAE, FILE_TEXT_ENCODER)
                    ),
                )
            }
            took = [filled.get(slot.filename) for slot in essentials]
            # Onto another family the encoders must load as the new model:
            # a type the retype could not name would encode for the old one.
            wanted_type = CLIP_TYPE_BY_FAMILY.get(
                family_of(checkpoint.base_model) if checkpoint else ""
            )
            typed = fit != "other" or all(
                diff.now_type == wanted_type
                for diff in diffs
                if diff.now_type is not None and (live is None or diff.node_id in live)
            )
            maps_cleanly = (
                fit != "wont_load"
                and typed
                and len(essentials) == len(set_ids)
                and all(took)
                and {m.id for m in took} == set_ids
            )
            plans.append(
                SetClonePlan(
                    key=ask.key,
                    fit=fit,
                    maps_cleanly=maps_cleanly,
                    takes={
                        slot.filename: filled[slot.filename].id
                        for _c, _w, slot in found
                        if slot.kind in ("vae", "clip") and slot.filename in filled
                    },
                    choices={
                        "vae": [m.id for m in members if m.file_kind == FILE_VAE],
                        "clip": [
                            m.id for m in members if m.file_kind == FILE_TEXT_ENCODER
                        ],
                    },
                    reason=reason,
                    warning=warning,
                    base_model=checkpoint.base_model if checkpoint else None,
                    keeps_loras=keeps,
                    swaps=swaps,
                    unpaired_bases=[
                        slot.filename
                        for _c, _w, slot in found
                        if slot.kind in BASE_MODEL_KINDS
                        and all(slot is not paired for paired, _new in bases)
                    ],
                    loaders=diffs,
                )
            )
        return SetClonePlans(
            base_filename=base.filename if base else None,
            base_model=base.model.base_model if base and base.model else None,
            plans=plans,
        )

    @router.post(
        "/workflows/{workflow_id}/clone-with-models",
        summary="Clone a workflow onto other models",
        description=(
            "Write a copy of this workflow with some of its model files "
            "replaced, named as asked, beside the original. Every loader "
            "naming a replaced file is rewritten. When ComfyUI answers, each "
            "new name is written as ComfyUI lists it and a name it does not "
            "list is left out, unless a run loads it off the shelf through "
            "the PixlStash loader; when it does not, the names are written "
            "unchecked. The original is not changed. The clone is a workflow "
            "of its own, with the values, names and pins set on the original."
        ),
        response_model=ClonedWorkflow,
        status_code=201,
        responses={
            404: {"description": "This machine has no such workflow."},
            409: {"description": "No graph to clone, or a swap could not be made."},
            413: {
                "description": "The graph is past the size a stored workflow may be."
            },
            500: {"description": "The copy could not be written."},
        },
    )
    def clone_with_models(request: Request, workflow_id: str, body: CloneWithModels):
        server.auth.ensure_secure_when_required(request)
        hub = _hub()
        workflow, card = _require_base(hub, workflow_id)
        # No 503 here: nothing depends on ComfyUI's link
        # types, so an unreachable ComfyUI means "write the names unchecked".
        # A chain to rewire is the exception, below.
        object_info, error = _read_object_info(_comfyui_url(_user(request)))
        source = _card_source(
            card, workflow_id=workflow.workflow_id, object_info=object_info
        )
        graph = deepcopy(source.graph)
        if object_info is None:
            logger.info(
                "Cloning workflow %s with its model names unchecked, ComfyUI did "
                "not answer: %s",
                workflow_id,
                error,
            )
        chain_changed = False
        if body.loras is not None:
            _require_object_info(
                (object_info, error),
                "what its nodes hand on, so it cannot rewire this clone's LoRAs",
            )
            # Before the loader rewrite: the chain is read against the
            # original's classes, which ComfyUI can type even when the new
            # loader's pack is not installed. A rewrite keeps every node id.
            plan = _chain_plan(
                hub, graph, object_info, body.loras.entries, body.loras.lanes
            )
            chain_changed = bool(plan["changes"])
            if chain_changed:
                try:
                    apply_lora_chain(graph, plan, object_info)
                except LookupError as exc:
                    raise HTTPException(status_code=409, detail=str(exc)) from exc
        # Read before the swap: the base slot is found by the file it names now.
        families = _swapped_in_families(
            _swap_models(hub), recipe_asset_index(hub), graph, body.swaps
        )
        loaders, swapped, unswapped = _swap_files(
            request, graph, body.swaps, object_info
        )
        if not swapped and not unswapped and not chain_changed:
            raise HTTPException(
                status_code=409,
                detail=(
                    "The clone was not written: every model asked for is the "
                    "file this workflow already loads, so it would be a copy."
                ),
            )
        if unswapped:
            # All or nothing. A clone whose checkpoint swap failed while its
            # VAE swap landed is the old model with the new model's VAE - a
            # broken workflow saved as a success.
            raise HTTPException(
                status_code=409,
                detail=(
                    "The clone was not written, because not every new model "
                    "could go in: "
                    + "; ".join(f"{u['now']} ({u['reason']})" for u in unswapped)
                ),
            )
        for row in retype_text_encoders(graph, families, object_info):
            logger.info(
                "Clone of workflow %s loads its text encoder on node %s as %r, "
                "not %r, for the checkpoint it now feeds",
                workflow_id,
                row["node_id"],
                row["now"],
                row["was"],
            )
        # A manual workflow of its own, whatever changed: it never joins the
        # original's automatic workflow, even where only filenames moved.
        name, landed = _store_copy(
            hub,
            download_stem(body.name) or "workflow",
            graph,
            source.document_keys(),
            "clone",
            workflow,
            card,
            source,
        )
        _announce(request, [landed], "imported")
        return ClonedWorkflow(
            name=name,
            workflow_id=landed,
            swapped=swapped,
            unswapped=unswapped,
            loaders=loaders,
            verified=all(entry["verified"] for entry in swapped),
        )

    def _swapped_in_families(
        models: dict[int, SwapModel], index: tuple, graph: dict, swaps: dict[str, str]
    ) -> dict[str, str]:
        """Each base loader *swaps* replaces a file of -> the new file's family.

        Matched as the rewrite matches (``swap_target``). A loader is left out
        when the shelf holds no single row of the new file's name, or that row
        has no known base model.
        """
        by_name = index[0]
        families: dict[str, str] = {}
        for node_id, class_type, widget, value in iter_model_fields_api(graph):
            if slot_kind(widget) not in BASE_MODEL_KINDS:
                continue
            new = swap_target(value, swaps)
            ids = by_name.get(normalized_filename(new), set()) if new else set()
            model = models.get(next(iter(ids))) if len(ids) == 1 else None
            family = family_of(model.base_model) if model else None
            if family:
                families[str(node_id)] = family
        return families

    def _swap_files(
        request: Request, graph: dict, swaps: dict[str, str], object_info: dict | None
    ) -> tuple[list[dict], list[dict], list[dict]]:
        """The clone's rewrite of *graph*, in place: loader classes, then files.

        The class goes first so each file is checked against the loader that
        will read it. A loader whose pack ComfyUI lacks lists nothing, so its
        file goes in unchecked: a missing pack warns and does not refuse. A
        file ComfyUI does not list is written unchecked too where a run loads
        it off the shelf (:func:`_loads_off_the_shelf`), as a model fix's is
        (#2009).

        Returns:
            ``(loaders, swapped, unswapped)``: :func:`plan_loader_rewrites`'s
            rows and :func:`apply_filename_swap`'s two lists.
        """
        loaders = plan_loader_rewrites(graph, swaps, object_info)
        apply_loader_rewrites(graph, loaders)
        swapped, unswapped = apply_filename_swap(graph, swaps, object_info)
        unlisted = {
            miss["was"]: miss["now"]
            for miss in unswapped
            if miss["reason"] == "not_on_comfyui"
        }
        if not unlisted:
            return loaders, swapped, unswapped
        # Per loader: a twin naming the same file that the pack's loader
        # cannot stand in for (an fp8 cast on a pack whose loader has none)
        # keeps it, and refuses the clone.
        held = [
            (node_id, widget, value)
            for node_id, _cls, widget, value in iter_model_fields_api(graph)
            if value in unlisted
        ]
        missed, written = set(), set()
        for node_id, widget, value in held:
            if not _loads_off_the_shelf(
                request, graph, node_id, widget, unlisted[value], object_info
            ):
                missed.add(value)
                continue
            rows = apply_filename_swap(
                {node_id: graph[node_id]},
                {value: unlisted[value]},
                None,
                fields=lambda _cls, field, widget=widget: field == widget,
            )[0]
            swapped += rows
            written.update(row["was"] for row in rows)
        # A miss is dropped only where its file was written on every loader
        # naming it; anything else is still reported, and refuses the clone.
        unswapped = [
            miss
            for miss in unswapped
            if miss["reason"] != "not_on_comfyui"
            or miss["was"] in missed
            or miss["was"] not in written
        ]
        return loaders, swapped, unswapped

    def _store_copy(
        hub,
        stem: str,
        graph: dict,
        keys: dict,
        origin: str,
        workflow,
        card,
        source: run_service.Source | None = None,
        *,
        values_in_graph: bool = False,
        pictures: bool = True,
    ) -> tuple[str, str]:
        """Store one graph as a new manual workflow made from *workflow*.

        Returns ``(its name, its id)``, or raises the 500 that says why not.
        *keys* are the source document's own ``pixlstash_*`` keys, which the
        resolved graph has lost (``Source.document_keys``). They go back in, or
        a copy of a workflow that opted out of a picture input would opt back
        in on its first run, and a copy of a face detailer would be an inpaint
        workflow. The copy remembers where it came from, by id and by the
        name the source had then, and with *source* it takes what the
        owner had set on it (``_carried_into_copy``). *pictures* is False for
        a copy made into another kind of workflow, which asks for its pictures
        itself.
        """
        carry = source and _carried_into_copy(
            hub,
            workflow.workflow_id,
            source,
            graph,
            values_in_graph=values_in_graph,
            pictures=pictures,
        )
        graph = {**graph, **keys}
        name = stem or "workflow"
        # The source's name as the grid shows it now, generated or typed.
        shown = _display_names(
            read_grid(hub, server.vault, manual_models=_manual_models).figures
        ).get(workflow.workflow_id)
        try:
            return name, store_manual_workflow(
                hub,
                name,
                graph,
                origin,
                from_workflow_id=workflow.workflow_id,
                from_name=shown or workflow.name or _display_name(card),
                also=carry,
            )
        except WorkflowFileTooLarge as exc:
            raise HTTPException(status_code=413, detail=str(exc)) from exc
        except (NotAWorkflowError, RecursionError, sqlite3.Error) as exc:
            logger.error("A workflow copy named %r could not be stored: %s", stem, exc)
            raise HTTPException(
                status_code=500,
                detail="PixlStash could not store the workflow copy.",
            ) from exc

    def _store_over(
        hub,
        workflow,
        graph: dict,
        keys: dict,
        source: str,
        version: int | None,
        *,
        original: dict,
        also: Callable | None = None,
        changed: str = (
            "This workflow got a newer version while it was being "
            "edited. Open Edit LoRAs again to edit that one."
        ),
    ) -> int:
        """Store one graph over *workflow*'s own, or raise the 500 that says why not.

        Returns the number of the version written. *also* is run with the
        connection inside the write's transaction, for what has to land with
        the version or not at all; *changed* is the 409 sentence for a
        workflow that got another version meanwhile.

        :func:`_store_copy`'s twin for a gesture the owner asked to land on
        the workflow itself: its next version. *keys* go back in for the
        same reason, on *original* too, which is the graph the edit was made
        on and becomes version 1 of an automatic workflow saved over for the
        first time. *version* is the version that graph was read at (``None``
        for an automatic workflow never saved over); another one since is a
        409, not an overwrite.
        """
        graph = {**graph, **keys}
        original = {**original, **keys}
        try:
            return store_over_workflow(
                hub,
                workflow.workflow_id,
                graph,
                source,
                expected_version=version,
                original=original,
                also=also,
            )
        except WorkflowChanged as exc:
            logger.info("An overwrite was refused: %s.", exc)
            raise HTTPException(status_code=409, detail=changed) from exc
        except WorkflowFileTooLarge as exc:
            raise HTTPException(status_code=413, detail=str(exc)) from exc
        except (NotAWorkflowError, RecursionError, LookupError, sqlite3.Error) as exc:
            logger.error(
                "An edited graph could not be stored over workflow %s: %s",
                workflow.workflow_id,
                exc,
            )
            raise HTTPException(
                status_code=500,
                detail="PixlStash could not store the edited workflow.",
            ) from exc

    # ── Saving over a workflow (#1849) ──────────────────────────────────────
    # A workflow's graph is changed and saved with Save or Save as new. A
    # change is said in the run's own words (`WorkflowChanges`) and applied
    # by the run's own planner, so what is saved is the graph a run with those
    # changes would submit. The rules are #1846's, cited by number.

    def _without_people(changes: WorkflowChanges) -> WorkflowChanges:
        """*changes* less every LoRA attached to a person (rule 4).

        Who a picture is of belongs to a recipe, or to the run that adds the
        LoRA. So such an entry is not a change to the workflow: it is not
        counted, not kept waiting and not saved.
        """
        if not changes.loras:
            return changes
        people = character_lora_hashes(server.vault)
        kept = [
            item for item in changes.loras if item.sha256.strip().lower() not in people
        ]
        if len(kept) == len(changes.loras):
            return changes
        logger.info(
            "[workflows] %d LoRA change(s) name a LoRA attached to a person; "
            "that is never part of a workflow, so they are left out.",
            len(changes.loras) - len(kept),
        )
        return changes.model_copy(update={"loras": kept})

    def _stored_changes(
        hub, workflow_id: str
    ) -> tuple[
        WorkflowChanges | None, bool, WorkflowChanges | None, WorkflowChanges | None
    ]:
        """``(waiting, stale, ran, waited)`` of a workflow.

        *stale*: what waits was made against a version of the workflow that
        is no longer its current one. Decided here and nowhere else, so the
        state's ``stale``, the closed Save (``_CHANGED_SINCE``) and the graph
        that opens without what waits are one answer. False when nothing
        waits. *ran* is ``None`` once the workflow has another version than
        the one that run was made on: what it changed no longer applies to
        this graph. *waited* is what waited, on that version, when the run
        was made (``_keep_run_changes``), and goes with *ran*: ``None`` when
        nothing did, or nothing was remembered.
        """
        stored = read_changes(hub, workflow_id)
        current = workflow_versions.current_version(hub, workflow_id)
        raw, base = stored.get(WAITING, (None, None))
        waiting = _changes_of(raw, workflow_id, WAITING)
        ran, ran_base = stored.get(RAN, (None, None))
        if ran_base != current:
            ran = None
        return (
            waiting,
            waiting is not None and base != current,
            _changes_of(ran, workflow_id, RAN),
            _changes_of((ran or {}).get(WAITED), workflow_id, RAN),
        )

    def _run_with(workflow_id: str, changes: WorkflowChanges) -> RunRequest:
        """A run of the workflow with *changes*: how a set of changes becomes
        a graph, for running it, opening it and saving it alike."""
        return RunRequest(
            workflow_id=workflow_id,
            models=changes.models,
            loras=changes.loras,
            skip_loras=changes.skip_loras,
            skip_stages=[s for s, on in sorted(changes.stages.items()) if not on],
            keep_stages=[s for s, on in sorted(changes.stages.items()) if on],
            values=changes.values,
        )

    def _keep_run_changes(
        asked: RunRequest, groups: list[RunGroup], prompts: list[dict]
    ) -> None:
        """Keep what a run of a workflow changed, so it can still be saved.

        Until the next run of that workflow, or a save: a run that changed
        nothing clears what the one before it kept. Only what differs from the
        workflow is kept: the Run popup sends every parameter it shows, and a
        value that is the default is not a change. Prompt, seed, count, the
        pictures put in and the people picked (``add_loras``) are the run's
        and are never kept. Never fails the run, which is queued by now.

        What waits on the workflow is not part of the set: a run is the
        workflow with its request on top, so the set kept here is all of what
        the run was made with, and a save of it stands alone
        (``_set_to_save``). It is remembered beside the set (``WAITED``) so
        that save can tell what the run had seen from an edit made after it
        (``_save``): as the caller read it when it laid its form, where the
        request says (``RunRequest.waited``; the Run popup reads it when it
        opens, and a change made in another window before Run is pressed is
        not in the run), else as it waits at this moment. Where what waits
        is stale by now nothing is remembered: no run of this version was
        made with it, whoever read it.

        A run from pictures or a saved recipe is a recipe laid over the
        workflow, not a set of changes to it: it keeps none, and it is still
        the next run of each workflow in *groups*, so what an earlier run
        kept for one goes.

        The set names the batch of runs it was made with (``RAN_BY``, the
        first of *prompts* of the workflow), so the Tasks tab's Finished row
        of that batch is the one that offers it (#2050).
        """
        hub = _hub()
        if asked.workflow_id is None:
            for workflow_id in sorted({g.workflow_id for g in groups if g.workflow_id}):
                try:
                    write_changes(hub, workflow_id, RAN, None)
                except Exception:
                    logger.exception(
                        "[workflows] What an earlier run of %s changed could "
                        "not be cleared, so the Tasks tab may still offer it.",
                        workflow_id,
                    )
            return
        try:
            recipe = _defaults(hub, asked.workflow_id)
            values = {
                (d.slot_label, d.input_name): d.value
                for d in (recipe.values if recipe else [])
            }
            models = {
                m.address: normalized_filename(m.shelf_filename or m.filename or "")
                for m in (recipe.models if recipe else [])
            }
            stages = dict(recipe.stages) if recipe else {}
            # A model named by digest is the shelf file of that digest: the
            # same test as one named by file, or the workflow's own model
            # sent with its digest would read as a change on every run. One
            # the shelf does not hold was not loaded, so it changed nothing.
            by_digest = _shelf_files_of(hub, asked.models)
            # A model the owner replaced (`model-fix`) is its replacement
            # wherever this workflow names it, so the two are one file here:
            # the Run popup sends the replacement on every run. Read only
            # for a run that names a model.
            topology = (
                _require_workflow(hub, asked.workflow_id).base_topology
                if asked.models
                else None
            )
            replaced = {
                (kind, normalized_filename(was)): normalized_filename(now)
                for _label, was, now, kind in (
                    model_fixes(hub, topology) if topology else []
                )
            }

            # The graph is read only where the answer needs it: for an
            # address the recipe does not spell that way, where the same
            # loader answers to either spelling, and for the class of a
            # loader a text encoder's replacement might not be for.
            graph_files_at = None

            def files_at(address: str, classes: bool = False) -> list[str]:
                nonlocal graph_files_at
                if graph_files_at is None:
                    graph_files_at = _graph_files_at(
                        hub, asked.workflow_id, _owner_object_info()
                    )
                return graph_files_at(address, classes)

            def loaded(address: str, filename: str) -> str:
                """The file a loader at *address* naming *filename* loads."""
                name = normalized_filename(filename)
                widget = address.rpartition(OVERRIDE_ADDRESS_SEPARATOR)[2]
                kind = model_fix_kind("", widget)
                # A `clip_name` on a vision loader is an image encoder, which
                # a text encoder's replacement leaves alone.
                if kind == FILE_TEXT_ENCODER and (kind, name) in replaced:
                    cls = next(iter(files_at(address, classes=True)), "")
                    kind = model_fix_kind(cls, widget)
                return replaced.get((kind, name), name)

            def loads_another(model: RunModel) -> bool:
                filename = model.filename or by_digest.get(
                    str(model.sha256).strip().lower()
                )
                if not filename:
                    return False
                # A name the hub forgot is no answer: the graph has one.
                now = loaded(model.address, filename)
                if models.get(model.address):
                    return now != loaded(model.address, models[model.address])
                own = {loaded(model.address, f) for f in files_at(model.address)}
                # A loader the graph has not got loaded nothing.
                return bool(own) and now not in own

            changes = _without_people(
                WorkflowChanges(
                    models=[m for m in asked.models if loads_another(m)],
                    loras=asked.loras,
                    skip_loras=asked.skip_loras,
                    stages={
                        stage: on
                        for stage, on in (
                            *((s, False) for s in asked.skip_stages),
                            *((s, True) for s in asked.keep_stages),
                        )
                        if stages.get(stage, True) != on
                    },
                    values=[
                        v
                        for v in asked.values
                        if (v.slot_label, v.input_name) not in values
                        or values[(v.slot_label, v.input_name)] != v.value
                    ],
                )
            )
            waiting, stale, _ran, _waited = _stored_changes(hub, asked.workflow_id)
            seen = waiting if asked.waited is None else _without_people(asked.waited)
            write_changes(
                hub,
                asked.workflow_id,
                RAN,
                {
                    **changes.model_dump(),
                    WAITED: seen.model_dump()
                    if seen is not None and not stale
                    else None,
                    RAN_BY: next(
                        (
                            p["run_id"]
                            for p in prompts
                            if p["workflow_id"] == asked.workflow_id
                        ),
                        None,
                    ),
                }
                if changes.count()
                else None,
                workflow_versions.current_version(hub, asked.workflow_id),
            )
        except Exception:
            # The run is queued: losing the offer to save it afterwards is the
            # whole cost, and failing the run over it would be the wrong one.
            logger.exception(
                "[workflows] What the run of %s changed could not be kept, so "
                "the Tasks tab cannot offer to save it.",
                asked.workflow_id,
            )

    def _installed(hub, filename: str, widget: str, object_info: dict | None) -> bool:
        """Whether this machine has the base model *filename*.

        ComfyUI's own word where it answers: some loader lists the file under
        *widget*. Otherwise the shelf's: it holds a model of that name.
        """
        answered = False
        for class_type in object_info or {}:
            options = listed_options(object_info, class_type, widget)
            if options is None:
                continue
            answered = True
            if listed_as(filename, options) is not None:
                return True
        if answered:
            return False
        # Any shelf model of that name, whatever kind it was filed as and
        # hashed or not: unsure reads as installed, which keeps rule 2 closed.
        return (
            hub.fetchone(
                "SELECT 1 FROM model WHERE lower(filename) = ?",
                (normalized_filename(filename),),
            )
            is not None
        )

    def _shelf_files_of(hub, models: list[RunModel]) -> dict[str, str]:
        """``{sha256: shelf filename}`` for the models named by digest.

        Only the digests asked for: this is read on every run that names a
        model by digest, and the shelf can hold thousands of rows.
        """
        digests = sorted({str(m.sha256).strip().lower() for m in models if m.sha256})
        found: dict[str, str] = {}
        for batch in chunked(digests):
            placeholders = ",".join("?" * len(batch))
            for row in hub.fetchall(
                "SELECT sha256, filename FROM model WHERE filename IS NOT NULL "
                f"AND lower(sha256) IN ({placeholders})",
                tuple(batch),
            ):
                found[str(row["sha256"]).lower()] = row["filename"]
        return found

    def _graph_files_at(hub, workflow_id: str, object_info: dict | None):
        """A read of the files the workflow's graph loads at a model address
        (:func:`_files_at`). A workflow with no graph answers nothing for
        every address, said in the log.
        """
        try:
            _workflow, card = _require_base(hub, workflow_id)
            return _files_at(
                _card_source(
                    card, workflow_id=workflow_id, object_info=object_info
                ).graph
            )
        except HTTPException as exc:
            logger.info(
                "[workflows] Workflow %s has no graph to read a model address "
                "against (%s); its default recipe answers alone.",
                workflow_id,
                exc.detail,
            )
            return lambda _address, _classes=False: []

    def _files_at(graph: dict):
        """A read of the files *graph* loads at a model address.

        By either spelling of the address: a loader is named by its slot
        label or by its `core:` label, a run loads a model at both
        (``_apply_models``), and the default recipe knows it by one of them
        only. With *classes*, the class types of those loaders instead.
        """
        labels, core = _graph_labels(graph, "models")

        def files_at(address: str, classes: bool = False) -> list[str]:
            slot_label, _, widget = address.rpartition(OVERRIDE_ADDRESS_SEPARATOR)
            return [
                str(node.get("class_type") or "") if classes else node["inputs"][widget]
                for node_id, node in graph.items()
                if isinstance(node, dict)
                and isinstance(node.get("inputs"), dict)
                and isinstance(node["inputs"].get(widget), str)
                and (
                    labels.get(node_id) == slot_label
                    or (
                        node_id in core
                        and CORE_ADDRESS_PREFIX + core[node_id] == slot_label
                    )
                )
            ]

        return files_at

    def _changes_the_checkpoint(
        hub, workflow_id: str, changes: WorkflowChanges
    ) -> bool:
        """Whether *changes* replace a base model this machine has (rule 2).

        A checkpoint or a diffusion-model loader's file. Replacing one that is
        not installed is a repair and keeps it the same workflow; a VAE, a
        text encoder and LoRAs are not asked about.
        """
        picks = [
            model
            for model in changes.models
            if slot_kind(model.address.rpartition(OVERRIDE_ADDRESS_SEPARATOR)[2])
            in BASE_MODEL_KINDS
        ]
        if not picks:
            return False
        recipe = _defaults(hub, workflow_id)
        current = {
            m.address: m.shelf_filename or m.filename
            for m in (recipe.models if recipe else [])
        }
        by_digest = _shelf_files_of(hub, picks)
        object_info = _owner_object_info()
        files_at = _graph_files_at(hub, workflow_id, object_info)
        for pick in picks:
            now = pick.filename or by_digest.get(str(pick.sha256).strip().lower())
            widget = pick.address.rpartition(OVERRIDE_ADDRESS_SEPARATOR)[2]
            for was in [current.get(pick.address), *files_at(pick.address)]:
                if not was or was in (SHELF_MODEL_GONE, SHELF_MODEL_UNNAMED):
                    # Nothing it could load there: what goes in is a repair.
                    continue
                if now and normalized_filename(now) == normalized_filename(was):
                    continue
                if _installed(hub, was, widget, object_info):
                    return True
        return False

    def _verbs(
        hub, workflow_id: str, changes: WorkflowChanges, stale: bool
    ) -> tuple[SaveVerb, SaveVerb]:
        """``(Save, Save as new)`` for one set of changes: open, or why not.

        Decided here and nowhere else, so the Workflow tab, the Run popup and
        the Tasks tab print the same reason, and the save itself refuses for
        the same one.
        """
        as_new = SaveVerb(open=True)
        if not changes.count():
            return SaveVerb(open=False, reason=_NOTHING_TO_SAVE), as_new
        if stale:
            return SaveVerb(open=False, reason=_CHANGED_SINCE), as_new
        if _changes_the_checkpoint(hub, workflow_id, changes):
            return SaveVerb(open=False, reason=_CHECKPOINT_CHANGED), as_new
        return SaveVerb(open=True), as_new

    def _set_to_save(
        waiting: WorkflowChanges | None,
        stale: bool,
        asked: WorkflowChanges,
        from_run: bool,
    ) -> tuple[WorkflowChanges, bool]:
        """``(the set a save writes, whether it was made on an older version)``.

        What waits with *asked* on top, thing by thing. **A run's set stands
        alone** (*from_run*): a run is the workflow with its request on top
        and never reads what waits, so whatever waited and was in the run is
        in its set already (the Run popup sends it), and what waited and is
        not in it the run did not use. Kind by kind, for what waits:

        * ``models``: a loader the run did not name loaded the workflow's own
          file, and one it named with that file is no change;
        * ``loras``, ``skip_loras``: a loader the run did not name ran as the
          graph has it, so a strength or a removal put back is not saved;
        * ``stages``: one the run did not name ran as the default has it;
        * ``values``: a parameter the run did not name, or named at the
          workflow's own value, is the workflow's.

        Laid under it, a waiting change the owner put back for the run
        would be saved as if the run had used it. What waits is not stale
        for a set that leaves it out. One function, so a dry run and the
        save judge the set that is written; the verb the state offers
        (``ran_save``) is judged on the run's set as it stands, which is the
        same set. What such a save then does to what waits is ``_save``'s.
        """
        if from_run:
            return asked, False
        return (waiting or WorkflowChanges()).over(asked), stale

    def _changes_state(hub, workflow_id: str) -> WorkflowChangesState:
        waiting, stale, ran, _waited = _stored_changes(hub, workflow_id)
        held = waiting or WorkflowChanges()
        save, save_as_new = _verbs(hub, workflow_id, held, stale)
        return WorkflowChangesState(
            workflow_id=workflow_id,
            version=workflow_versions.current_version(hub, workflow_id),
            waiting=waiting,
            count=held.count(),
            stale=stale,
            ran=ran,
            save=save,
            save_as_new=save_as_new,
            # A run's set stands alone, never stale (`_set_to_save`).
            ran_save=_verbs(hub, workflow_id, ran, False)[0]
            if ran is not None
            else None,
        )

    @router.get(
        "/workflows/{workflow_id}/changes",
        summary="A workflow's unsaved changes",
        description=(
            "The changes waiting on this workflow, unsaved, and what its last "
            "run changed. They stay with the workflow across a restart. "
            "`save` and `save_as_new` say which of the two verbs is offered "
            "for what is waiting, and the sentence why one is not: a change "
            "of a checkpoint this machine has is Save as new only, and so are "
            "changes made before the workflow got another version, which "
            "`stale` says by itself: those are also left out of the graph "
            "`GET …/graph?waiting=true` opens."
        ),
        response_model=WorkflowChangesState,
        responses={404: {"description": "This machine has no such workflow."}},
    )
    def get_changes(request: Request, workflow_id: str):
        server.auth.ensure_secure_when_required(request)
        hub = _hub()
        return _changes_state(hub, _require_workflow(hub, workflow_id).workflow_id)

    @router.put(
        "/workflows/{workflow_id}/changes",
        summary="Replace a workflow's unsaved changes",
        description=(
            "Hold these changes on the workflow, unsaved, in place of what "
            "waited: model picks by loader address, a loader's LoRA and "
            "strengths, loaders removed, stages on or off. Nothing is written "
            "to the workflow's graph until it is saved. A LoRA attached to a "
            "person is never part of a workflow and is left out. An empty "
            "body discards what waited."
        ),
        response_model=WorkflowChangesState,
        responses={404: {"description": "This machine has no such workflow."}},
    )
    def put_changes(
        request: Request, workflow_id: str, payload: WorkflowChanges = Body(...)
    ):
        server.auth.ensure_secure_when_required(request)
        hub = _hub()
        workflow_id = _require_workflow(hub, workflow_id).workflow_id
        changes = _without_people(payload)
        write_changes(
            hub,
            workflow_id,
            WAITING,
            changes.model_dump() if changes.count() else None,
            workflow_versions.current_version(hub, workflow_id),
        )
        _announce(request, [workflow_id], "changed")
        return _changes_state(hub, workflow_id)

    @router.delete(
        "/workflows/{workflow_id}/changes",
        summary="Discard a workflow's unsaved changes",
        description=(
            "Drop what waits on this workflow. Its graph is as it was; what "
            "its last run changed is kept."
        ),
        response_model=WorkflowChangesState,
        responses={404: {"description": "This machine has no such workflow."}},
    )
    def discard_changes(request: Request, workflow_id: str):
        server.auth.ensure_secure_when_required(request)
        hub = _hub()
        workflow_id = _require_workflow(hub, workflow_id).workflow_id
        write_changes(hub, workflow_id, WAITING, None)
        _announce(request, [workflow_id], "changed")
        return _changes_state(hub, workflow_id)

    def _left_out_people(hub, graph: dict, object_info: dict | None) -> list[dict]:
        """Take every LoRA attached to a person out of a graph being stored.

        Rule 4, held at the write: per loader row
        (``run_service.take_out_person_loras``). One that cannot be taken out
        refuses the write with the reason, never stores it. Returns what was
        left out, each with whose it is.
        """
        held = {
            (entry["node_id"], entry["field"]): entry
            for entry in people_loras_in(hub, server.vault, graph)
        }
        if not held:
            return []
        taken, refused = run_service.take_out_person_loras(
            graph, sorted(held), object_info
        )
        if refused:
            raise HTTPException(
                status_code=409,
                detail=(
                    "A LoRA attached to a person is never saved in a workflow, "
                    "and this one could not be taken out of the graph: "
                    + refused[0]["message"]
                ),
            )
        return [
            {**entry, **held[(entry["node_id"], entry["field"])]} for entry in taken
        ]

    def _refuse_unapplied(
        hub, changes: WorkflowChanges, graph: dict, plan: Plan
    ) -> None:
        """Refuse a save whose graph does not hold a change it was asked for.

        The planner is a run's: it reports a model it could not load or a
        loader it could not take out and carries on, which is right for a run
        and wrong for a save, where the owner would be told a change was kept
        that is not in the graph.
        """
        if plan.object_info is None and (changes.loras or changes.skip_loras):
            raise HTTPException(
                status_code=503,
                detail=(
                    "PixlStash could not reach ComfyUI, which it asks how a "
                    "LoRA loader is wired. Start ComfyUI and save again."
                ),
            )
        group = plan.groups[0]
        asked = {model.address for model in changes.models}
        for flag in group.flags:
            if flag.get("code") == "model_not_applied" and flag.get("address") in asked:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"{flag.get('now')} could not be loaded at "
                        f"{flag.get('address')} ({flag.get('reason')}), so "
                        "nothing was saved."
                    ),
                )
        for item in changes.skip_loras:
            inputs = (graph.get(item.node_id) or {}).get("inputs") or {}
            if item.field in inputs:
                why = next(
                    (
                        reason.get("message")
                        for reason in group.reasons
                        if reason.get("code") == run_service.LORA_NOT_SKIPPABLE
                        and reason.get("node_id") == item.node_id
                    ),
                    None,
                )
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"The LoRA loader {item.node_id} could not be removed"
                        + (f": {why}" if why else ".")
                    ),
                )
        if changes.loras:
            targets = detect_lora_targets(graph)
            digests = _slot_digests(targets, adapter_digest_index(hub))
            for item in changes.loras:
                wanted = item.sha256.strip().lower()
                if not any(
                    node_id == item.node_id and digest == wanted
                    for (node_id, _field), digest in digests.items()
                ):
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            f"The LoRA could not be put in loader {item.node_id} "
                            "in this ComfyUI, so nothing was saved."
                        ),
                    )

    def _graph_to_save(
        request: Request,
        hub,
        workflow_id: str,
        changes: WorkflowChanges,
        saving: Literal["over", "new"],
    ):
        """``(graph, source, plan, left out)``: the graph a save stores.

        The run planner's graph for the workflow with *changes*, checked to
        hold every one of them, with no person's LoRA in it.
        """
        try:
            plan = _plan(request, _run_with(workflow_id, changes), saving=saving)
        except RecursionError as exc:
            logger.warning(
                "Workflow %s has a source graph too deeply nested to read: %s",
                workflow_id,
                exc,
            )
            raise HTTPException(
                status_code=409,
                detail=(
                    "PixlStash cannot read this workflow: its graph is nested "
                    "too deeply to walk."
                ),
            ) from exc
        if not plan.built:
            reasons = [r for group in plan.groups for r in group.reasons]
            raise HTTPException(
                status_code=409,
                detail=_no_graph_sentence(reasons[0] if reasons else None),
            )
        graph, source, card, swapped = plan.built[0]
        if swapped:
            _record_loader_swaps(card, graph, swapped)
        _refuse_unapplied(hub, changes, graph, plan)
        return graph, source, plan, _left_out_people(hub, graph, plan.object_info)

    def _default_rows(
        changes: WorkflowChanges, stages: dict[str, bool], every: bool
    ) -> list[tuple[str, str]]:
        """The default rows a save writes: each stage's ``on`` or ``off`` and
        each parameter the changes carry.

        *stages* is what the workflow runs today. With *every*, all of them
        are written with the changes' over them: a save that makes a version
        fixes the answer, which until then may be a vote of its pictures.
        """
        unknown = sorted(set(changes.stages) - set(stages))
        if unknown:
            raise HTTPException(
                status_code=409,
                detail=f"This workflow has no {', '.join(unknown)} stage.",
            )
        rows = [
            (f"{STAGE_ADDRESS_PREFIX}{stage}", STAGE_ON if on else STAGE_OFF)
            for stage, on in sorted(
                {**(stages if every else {}), **changes.stages}.items()
            )
        ]
        for value in changes.values:
            address = (
                f"{value.slot_label}{OVERRIDE_ADDRESS_SEPARATOR}{value.input_name}"
            )
            if not is_parameter_address(address):
                raise HTTPException(
                    status_code=422,
                    detail=(
                        f"{address} names a model or a LoRA, not a parameter: "
                        "change it under models or loras."
                    ),
                )
            rows.append((address, _stored_value(value.value)))
        return rows

    def _superseded_defaults(hub, workflow_id: str, graph: dict) -> list[str]:
        """The default rows a graph saved over a workflow speaks for itself.

        A saved graph is what the workflow loads, so an older edit of the
        default must not speak over it: every model row goes, and the row of
        every LoRA the graph loads or the default had switched off. A LoRA the
        owner added to the default that the graph has no loader for keeps its
        row, and a run still reports it unplaced. Stage and parameter rows
        stand: they are stored beside the graph, not in it.
        """
        loaded = set(
            filter(
                None,
                _slot_digests(
                    detect_lora_targets(graph), adapter_digest_index(hub)
                ).values(),
            )
        )
        gone = []
        for address, value in workflow_group_defaults(hub, workflow_id).items():
            if address.startswith(LORA_ADDRESS_PREFIX):
                digest = address[len(LORA_ADDRESS_PREFIX) :].lower()
                if value == LORA_OFF or digest in loaded:
                    gone.append(address)
            elif not address.startswith(
                STAGE_ADDRESS_PREFIX
            ) and not is_parameter_address(address):
                gone.append(address)
        return gone

    def _after_graph(
        changes: WorkflowChanges, was: dict, now: dict, shown: bool = False
    ) -> tuple[WorkflowChanges, WorkflowChanges, WorkflowChanges]:
        """``(kept, done, lost)``: *changes*, made for the graph *was*, once a
        save wrote the graph *now*.

        Each is followed by the id of its node: the address of a model or of a
        parameter changes with what is around the node, a LoRA loader removed
        or a pass added too.

        *Kept*, as *now* names it, can still be made and would change
        something. *Done* is in *now* already: a loader removed that it no
        longer has, a model or a LoRA it loads, and, with *shown* (a graph
        saved from ComfyUI, which speaks for its parameters), a value it
        holds. No graph shows a stage, so that is never done. *Lost* has no
        place in *now*: the node, its input or the stage is gone, or the input
        is wired since. *Done* and *lost* are as *changes* has them.

        Runs inside a save's write, so each graph is labelled once.
        """
        kept, done, lost = WorkflowChanges(), WorkflowChanges(), WorkflowChanges()
        if not changes.count():
            return kept, done, lost
        hub = _hub()
        # As the tab and a run read it from here on.
        now = with_stock_loaders(hub, now)
        inputs_at = {
            node_id: node["inputs"]
            for node_id, node in now.items()
            if isinstance(node, dict) and isinstance(node.get("inputs"), dict)
        }
        at = node_addresses(*_graph_labels(was, "changes"))
        node_of = {name: node_id for node_id, names in at.items() for name in names}
        named = node_addresses(*_graph_labels(now, "changes"))
        sized = size_inputs(now)

        def wired_since(node_id: str, name: str) -> bool:
            """Whether *now* wired that input, and a run leaves the wire alone.

            It cuts one only for the size (``_apply_addressed``).
            """
            value = inputs_at.get(node_id, {}).get(name)
            before = was.get(node_id, {}).get("inputs", {}).get(name)
            return (
                isinstance(value, list)
                and value != before
                and (node_id, name) not in sized
            )

        def follow(label: str, name: str) -> tuple[str, object]:
            """The label of that node in *now*, and what its input *name* holds."""
            node_id = node_of.get(label)
            if (
                node_id not in named
                or now[node_id]["class_type"] != was[node_id]["class_type"]
                or wired_since(node_id, name)
            ):
                return label, None
            if label not in named[node_id]:
                core = label.startswith(CORE_ADDRESS_PREFIX)
                label = named[node_id][0 if core else -1]
            return label, inputs_at.get(node_id, {}).get(name)

        files = _shelf_files_of(hub, changes.models)
        for item in changes.models:
            label, _, widget = item.address.rpartition(OVERRIDE_ADDRESS_SEPARATOR)
            label, value = follow(label, widget)
            file = item.filename or files.get(str(item.sha256).strip().lower())
            if not isinstance(value, str):
                lost.models.append(item)
            elif file and normalized_filename(file) == normalized_filename(value):
                done.models.append(item)
            else:
                address = f"{label}{OVERRIDE_ADDRESS_SEPARATOR}{widget}"
                kept.models.append(item.model_copy(update={"address": address}))

        for item in changes.values:
            label, value = follow(item.slot_label, item.input_name)
            if value is None:
                lost.values.append(item)
                continue
            if isinstance(value, list):
                # The number a wired size carries: a run asking it cuts nothing.
                value = linked_size(now, value)
            if shown and value == item.value:
                done.values.append(item)
            else:
                moved = item.model_copy(update={"slot_label": label})
                kept.values.append(moved)

        slots = {
            (slot["node_id"], slot["field"]): slot for slot in detect_lora_targets(now)
        }
        digests = _slot_digests(list(slots.values()), adapter_digest_index(hub))
        # Open in ComfyUI puts ComfyUI-PixlStash's loader in a stock one's
        # place (`SWAPPED_CLASSES`): the same slot, by another field.
        spellings = ("lora_name", *LORA_DIGEST_FIELDS)
        for item in [*changes.loras, *changes.skip_loras]:
            inputs, field = inputs_at.get(item.node_id, {}), item.field
            if field in spellings and field not in inputs:
                field = next((f for f in spellings if f in inputs), field)
            moved = item.model_copy(update={"field": field})
            if isinstance(item, RunLoraSlot):
                here = kept if field in inputs else done
                here.skip_loras.append(moved if field in inputs else item)
            elif (item.node_id, field) not in slots:
                # Its field is gone, or wired: no slot a run can fill.
                lost.loras.append(item)
            else:
                asks = {
                    lora_strength_input(inputs, field, "model"): item.strength_model,
                    lora_strength_input(inputs, field, "clip"): item.strength_clip,
                }
                others = [
                    name
                    for name, asked in asks.items()
                    if name and asked is not None and inputs[name] != asked
                ]
                loaded = digests.get((item.node_id, field))
                same = loaded == item.sha256.strip().lower()
                if same and not others:
                    done.loras.append(item)
                elif same and all(wired_since(item.node_id, name) for name in others):
                    lost.loras.append(item)
                else:
                    kept.loras.append(moved)

        has = special_groups(structural_document(now))
        for stage, on in changes.stages.items():
            (kept if stage in has else lost).stages[stage] = on
        return kept, done, lost

    def _leave_waiting(
        conn,
        workflow_id: str,
        *held: WorkflowChanges,
        before: run_service.Source | None = None,
        graph: dict | None = None,
        made: int | None = None,
        shown: bool = False,
    ) -> int:
        """Clear from what waits only what a save has in it; how many still wait.

        What waits is read here, inside the save's own write, and *held* is
        what the save is known to have in it. A change made after the graph
        was opened in ComfyUI, or after the save read the row, stays waiting,
        unless the *graph* the save wrote where *before* was has it already
        (``_after_graph``, which *shown* is for). A save that made version
        *made* of the workflow carries what waits onto it. What waits has one
        version, so a change that graph has no place for goes then, said in
        the log, and only where it is all that waits does it stay, whole and
        stale: shown, and never put on another node. A set stale before is
        left on its own version.
        """
        raw, base = read_changes(_hub(), workflow_id).get(WAITING, (None, None))
        later = _changes_of(raw, workflow_id, WAITING) or WorkflowChanges()
        for changes in held:
            later = later.less(changes)
        if graph is not None and base == before.workflow_version:
            try:
                kept, done, lost = _after_graph(later, before.graph, graph, shown)
            except HTTPException as exc:
                logger.warning(
                    "[workflows] The graph saved from workflow %s will not "
                    "read for what waits on it, so that stays on version %s: %s",
                    workflow_id,
                    base,
                    exc.detail,
                )
            else:
                if made is None or not kept.count():
                    later = later.less(done)
                else:
                    later, base = kept, made
                    if lost.count():
                        logger.warning(
                            "[workflows] Workflow %s: version %s has no place "
                            "for %d change(s) that waited, so they are not "
                            "kept: %s",
                            workflow_id,
                            made,
                            lost.count(),
                            lost.model_dump(exclude_defaults=True),
                        )
        clear_changes(conn, workflow_id, WAITING)
        if later.count():
            write_waiting(conn, workflow_id, later.model_dump(), base)
        return later.count()

    def _save(
        request: Request, workflow_id: str, payload: SaveRequest, as_new: bool
    ) -> WorkflowSaved:
        """Save and Save as new: one path, two places the graph lands.

        **What a save does to what waits.** Every save clears what it has
        written, and leaves a change another window made meanwhile
        (``_leave_waiting``). One of what a run changed (``from_run``)
        writes none of it (``_set_to_save``). That one clears only what the
        run had seen: a change that waits now exactly as it waited when the
        run was made (``waited``) was either carried by the run, and is
        saved, or put back for it, and is not. A change that did not wait
        then, or waits with another answer, was made after the run: it stays
        waiting, on the version the save made, less what that graph can no
        longer take (``_after_graph``) and what the save has just written.
        Nothing remembered reads as nothing having waited, so everything is
        kept. A set that is stale already is left as it is: carried onto a
        new version it would read as made on it.
        """
        hub = _hub()
        workflow, card = _require_base(hub, workflow_id)
        workflow_id = workflow.workflow_id
        waiting, waiting_stale, _ran, waited = _stored_changes(hub, workflow_id)
        changes, stale = _set_to_save(
            waiting,
            waiting_stale,
            _without_people(payload.changes or WorkflowChanges()),
            payload.from_run,
        )
        untouched = payload.from_run and waiting_stale
        newer = (
            waiting.less(waited or WorkflowChanges())
            if payload.from_run and waiting is not None and not waiting_stale
            else WorkflowChanges()
        )

        # What waited as this save read it, less what it is to leave there.
        seen = (waiting or WorkflowChanges()).less(newer)
        still = waiting.count() if untouched else 0

        def settle(conn, *written: WorkflowChanges, **over) -> None:
            """Drop what a run changed, and of what waits what is *written*."""
            nonlocal still
            clear_changes(conn, workflow_id, RAN)
            if not untouched:
                still = _leave_waiting(conn, workflow_id, seen, *written, **over)

        def saved(**answer) -> WorkflowSaved:
            return WorkflowSaved(still_waiting=still, **answer)

        if changes.too_many():
            raise HTTPException(
                status_code=422,
                detail=(
                    "What waits on this workflow and what this request adds "
                    "are together more changes than one save takes. Save or "
                    "discard what waits first."
                ),
            )
        current = workflow_versions.current_version(hub, workflow_id)
        stale = stale or (
            "version" in payload.model_fields_set and payload.version != current
        )
        save, save_as_new = _verbs(hub, workflow_id, changes, stale)
        if payload.dry_run:
            return WorkflowSaved(
                workflow_id=workflow_id,
                version=current,
                dry_run=True,
                save=save,
                save_as_new=save_as_new,
            )
        verb = save_as_new if as_new else save
        if not verb.open:
            raise HTTPException(status_code=409, detail=verb.reason)
        # Read before the save: an automatic workflow's stages are a vote of
        # its pictures until then, and the save has to keep the answer.
        recipe = _defaults(hub, workflow_id)
        stages = dict(recipe.stages) if recipe else {}
        if as_new:
            asked = re.sub(r"\.json$", "", (payload.name or "").strip(), flags=re.I)
            name = download_stem(asked) if asked else ""
            if not name:
                raise HTTPException(status_code=422, detail="Save as new needs a name.")
            # The new workflow's graph holds every parameter; its stages are
            # defaults of its own. Worked out before anything is stored, so a
            # refusal leaves no workflow behind.
            rows = _default_rows(
                WorkflowChanges(stages=changes.stages), stages, every=True
            )
            # Read apart from the plan, which edits the graph it reads.
            before = _card_source(
                card,
                workflow_id=workflow_id,
                comfyui_url=_comfyui_url(_user(request)),
            )
            graph, source, _plan_made, left_out = _graph_to_save(
                request, hub, workflow_id, changes, "new"
            )
            name, landed = _store_copy(
                hub,
                name,
                graph,
                source.document_keys(),
                "duplicate",
                workflow,
                card,
                before,
                values_in_graph=True,
            )
            with hub.transaction() as conn:
                write_saved_defaults(conn, landed, [], rows)
                # This workflow has the version it had: what was made after
                # the run, and the new one has not, waits on as it did.
                settle(conn, changes, before=before, graph=graph, shown=True)
            _announce(request, [landed], "imported")
            _announce(request, [workflow_id], "changed")
            logger.info(
                "[workflows] Workflow %s saved as new workflow %s (%s) with %d "
                "change(s).",
                workflow_id,
                landed,
                name,
                changes.count(),
            )
            return saved(
                workflow_id=landed,
                name=name,
                new_workflow=True,
                version=1,
                left_out=left_out,
            )
        if not changes.changes_the_graph():
            # Stages and parameters are defaults stored beside the graph: the
            # graph is as it was, so there is no version to make.
            rows = _default_rows(changes, stages, every=False)
            with hub.transaction() as conn:
                write_saved_defaults(conn, workflow_id, [], rows)
                settle(conn, changes)
            _announce(request, [workflow_id], "changed")
            return saved(workflow_id=workflow_id, version=current)
        # The graph before the save: version 1 of an automatic workflow saved
        # over for the first time, and where each changed loader's LoRA is read.
        before = _card_source(
            card,
            workflow_id=workflow_id,
            comfyui_url=_comfyui_url(_user(request)),
        )
        graph, source, _plan_made, left_out = _graph_to_save(
            request, hub, workflow_id, changes, "over"
        )
        # The LoRA each changed or removed loader held: its row of the
        # default goes with the rest the saved graph now speaks for.
        was = _slot_digests(
            detect_lora_targets(before.graph), adapter_digest_index(hub)
        )
        superseded = sorted(
            {
                *_superseded_defaults(hub, workflow_id, graph),
                *(
                    f"{LORA_ADDRESS_PREFIX}{digest}"
                    for digest in (
                        was.get((item.node_id, item.field))
                        for item in [*changes.loras, *changes.skip_loras]
                    )
                    if digest
                ),
            }
        )
        rows = _default_rows(changes, stages, every=True)
        kinds = (["models"] if changes.models else []) + (
            ["loras"] if changes.loras or changes.skip_loras else []
        )

        # A change made after the run that the save has just written is done.
        lost = _after_graph(newer.less(changes), before.graph, graph)[2]
        if lost.count():
            logger.warning(
                "[workflows] Workflow %s: %d change(s) made after the run name "
                "a loader the saved graph no longer has, so they are not kept "
                "waiting: %s",
                workflow_id,
                lost.count(),
                lost.model_dump(exclude_defaults=True),
            )

        def also(conn, made: int) -> None:
            write_saved_defaults(conn, workflow_id, superseded, rows)
            settle(conn, changes, lost, before=before, graph=graph, made=made)

        version = _store_over(
            hub,
            workflow,
            graph,
            source.document_keys(),
            "run" if payload.from_run else ",".join(kinds),
            source.workflow_version,
            original=before.graph,
            also=also,
            changed="This workflow got a newer version while it was being saved.",
        )
        _announce(request, [workflow_id], "changed")
        return saved(
            workflow_id=workflow_id,
            version=version,
            left_out=left_out,
            not_kept=lost if lost.count() else None,
        )

    _SAVE_RESPONSES = {
        404: {"description": "This machine has no such workflow."},
        409: {
            "description": (
                "The verb is not open for these changes (the reason is the "
                "detail), there is no graph, or a change could not be made "
                "in the graph."
            )
        },
        413: {"description": "The graph is past the size a stored workflow may be."},
        503: {"description": "ComfyUI could not be reached to rewire a LoRA loader."},
    }

    @router.post(
        "/workflows/{workflow_id}/save",
        summary="Save a workflow's changes over it",
        description=(
            "Apply what is waiting on this workflow, with `changes` on top, "
            "and write the result over it: the workflow keeps its id, name, "
            "pictures, recipes and settings, the graph it replaces becomes "
            "the version before, and what waited is cleared. Models, LoRA "
            "loaders and their strengths are written into the graph, which "
            "is the graph a run with those changes would submit; stages and "
            "parameters are stored as its defaults, and a save of only those "
            "makes no version. Manual and automatic workflows take the same "
            "changes. Refused, with the reason, for a change of a checkpoint "
            "this machine has (replacing one that is not installed is a "
            "repair and is saved), and for changes made before the workflow "
            "got another version: Save as new takes both. A LoRA attached to "
            "a person is never written. A saved recipe still runs on the "
            "graph it was saved from. With `from_run`, `changes` are what a "
            "run was made with and are saved by themselves, with nothing that "
            "waited under them: the workflow as that run used it. Of what "
            "waits, that save clears only what waited when the run was made; "
            "a change made after the run stays waiting, on the version the "
            "save made (`still_waiting`), unless the saved graph can no "
            "longer take it (`not_kept`). `dry_run` answers which verbs are "
            "open and writes nothing."
        ),
        response_model=WorkflowSaved,
        responses=_SAVE_RESPONSES,
    )
    def save_workflow(
        request: Request, workflow_id: str, payload: SaveRequest = Body(...)
    ):
        server.auth.ensure_secure_when_required(request)
        return _save(request, workflow_id, payload, as_new=False)

    @router.post(
        "/workflows/{workflow_id}/save-as-new",
        summary="Save a workflow's changes as a new workflow",
        description=(
            "Apply what is waiting on this workflow, with `changes` on top, "
            "and store the result as a new manual workflow called `name`. "
            "This workflow is left as it was and what waited on it is "
            "cleared. Open for every set of changes, a checkpoint change "
            "included. A LoRA attached to a person is never written. With "
            "`from_run`, `changes` are saved by themselves, as for Save, and "
            "a change made on this workflow after the run, and not in the new "
            "one, stays waiting on it (`still_waiting`)."
        ),
        response_model=WorkflowSaved,
        status_code=201,
        responses={
            **_SAVE_RESPONSES,
            200: {"model": WorkflowSaved, "description": "A dry run."},
            422: {"description": "No name was given."},
        },
    )
    def save_workflow_as_new(
        request: Request,
        response: Response,
        workflow_id: str,
        payload: SaveRequest = Body(...),
    ):
        server.auth.ensure_secure_when_required(request)
        saved = _save(request, workflow_id, payload, as_new=True)
        if saved.dry_run:
            response.status_code = 200
        return saved

    # ── Versions ────────────────────────────────────────────────────────────

    @router.get(
        "/workflows/{workflow_id}/versions",
        summary="A workflow's versions",
        description=(
            "Every version kept of this workflow's graph, newest first, each "
            "with a few words on what the save changed. A workflow keeps "
            "version 1 and its newest 49. Empty for an automatic workflow "
            "nobody has saved over."
        ),
        response_model=WorkflowVersions,
        responses={404: {"description": "This machine has no such workflow."}},
    )
    def list_workflow_versions(request: Request, workflow_id: str):
        server.auth.ensure_secure_when_required(request)
        hub = _hub()
        workflow_id = _require_workflow(hub, workflow_id).workflow_id
        return _versions_of(hub, workflow_id)

    def _versions_of(hub, workflow_id: str) -> WorkflowVersions:
        current = workflow_versions.current_version(hub, workflow_id)
        return WorkflowVersions(
            workflow_id=workflow_id,
            version=current,
            versions=[
                WorkflowVersionRow(
                    version=row["version"],
                    created_at=row["created_at"],
                    source=row["source"],
                    reason=row["reason"],
                    current=row["version"] == current,
                )
                for row in workflow_versions.list_versions(hub, workflow_id)
            ],
        )

    @router.post(
        "/workflows/{workflow_id}/versions/{version}/restore",
        summary="Go back to an earlier version of a workflow",
        description=(
            "Make an earlier version of this workflow's graph its newest. The "
            "earlier graph is stored again as a version of its own, so the "
            "version left is kept and going back can itself be undone. It is "
            "not a checkpoint change: every version was already saved on "
            "this workflow. Changes waiting on it were made against the "
            "version it had, so Save is then closed for them."
        ),
        response_model=WorkflowVersions,
        responses={
            404: {"description": "No such workflow, or it keeps no such version."},
            409: {"description": "That is the version it has."},
        },
    )
    def restore_workflow_version(
        request: Request,
        workflow_id: str,
        version: int = Path(ge=1, le=MAX_VERSION_NUMBER),
    ):
        server.auth.ensure_secure_when_required(request)
        hub = _hub()
        workflow_id = _require_workflow(hub, workflow_id).workflow_id
        try:
            with hub.transaction() as conn:
                now = workflow_versions.restore_version(conn, workflow_id, version)
                move_addresses(
                    conn,
                    workflow_id,
                    *addresses_between(hub, workflow_id, now - 1, now),
                )
        except workflow_versions.UnreadableVersion as exc:
            # Kept, but not a document: said as that, not as "no such version".
            raise HTTPException(
                status_code=409,
                detail="That version cannot be read, so it cannot be gone back to.",
            ) from exc
        except LookupError as exc:
            raise HTTPException(
                status_code=404, detail="This workflow keeps no such version."
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=409, detail="That is the version this workflow has."
            ) from exc
        _announce(request, [workflow_id], "changed")
        return _versions_of(hub, workflow_id)

    @router.post(
        "/workflows/{workflow_id}/versions/{version}/opening",
        summary="Hold an earlier version of a workflow for ComfyUI to open",
        description=(
            "*Open in ComfyUI* on one version of this workflow, without going "
            "back to it (#1792): that version's graph, built as `GET "
            "…/graph?pixlstash_nodes=true` builds the current one, under the "
            "default recipe the workflow had then and without the changes "
            "waiting on it, held for a few minutes as `POST "
            "/workflows/run/opening` holds a run's. `opening` is what `GET "
            "…/graph?run=` answers it for. Nothing is stored. The "
            "ComfyUI-PixlStash node sends what ComfyUI saves from a held "
            "graph back as a new workflow (`PUT …/graph` with `as_new`), as "
            "for a run's, so the workflow stays on the version it has."
        ),
        response_model=RunOpening,
        responses={
            404: {"description": "No such workflow, or it keeps no such version."},
            409: {"description": "There is no graph for that version."},
        },
    )
    def hold_version_opening(
        request: Request,
        workflow_id: str,
        version: int = Path(ge=1, le=MAX_VERSION_NUMBER),
    ):
        server.auth.ensure_secure_when_required(request)
        hub = _hub()
        workflow, _ = _require_base(hub, workflow_id)
        graph, source, card, _waiting, object_info = _opening_graph(
            request, workflow, waiting=False, all_stages=False, version=version
        )
        _require_version_read(source, version)
        own_nodes = deepcopy(graph)
        _with_pack_nodes(
            request,
            workflow.workflow_id,
            graph,
            source.bindings,
            object_info,
            version=version,
        )
        opening = _hold_run_opening(
            workflow.workflow_id,
            WorkflowRunnableGraph(
                name=f"{_file_stem(card, workflow.name)} (version {version})",
                workflow=graph,
                source=source.origin,
                seedless=False,
                forgotten=source.forgotten,
                version=source.workflow_version,
                editor=_layout_for(hub, workflow.workflow_id, graph, own_nodes),
                people_loader=_people_loader_place(
                    workflow.workflow_id, graph, object_info
                ),
            ),
        )
        logger.info(
            "[workflows] Version %d of %s is held for ComfyUI to open.",
            version,
            workflow.workflow_id,
        )
        return RunOpening(opening=opening, workflow_id=workflow.workflow_id)

    # ── A whole graph saved over a workflow ─────────────────────────────────

    def _keep_stored_secrets(graph: dict, stored: dict) -> None:
        """Put back each credential the graph arrives without, in place.

        `GET …/graph` blanks every credential widget before the graph leaves
        (it travels into ComfyUI's page), so a graph that comes back holds
        empty ones. Stored as sent, a save would wipe the key the workflow
        runs with. A blank is filled from the same widget of the same node;
        one the caller typed a value into is the caller's.
        """
        for node_id, node in graph.items():
            inputs = node.get("inputs") if isinstance(node, dict) else None
            kept = (stored.get(node_id) or {}).get("inputs") if stored else None
            if not isinstance(inputs, dict) or not isinstance(kept, dict):
                continue
            if node.get("class_type") != (stored.get(node_id) or {}).get("class_type"):
                continue
            for name, value in inputs.items():
                if (
                    value == ""
                    and SECRET_FIELD_RE.search(name)
                    and isinstance(kept.get(name), str)
                ):
                    inputs[name] = kept[name]

    def _parameters_a_graph_changes(
        recipe: DefaultRecipe | None,
        before: dict,
        graph: dict,
        run_only: set[tuple[str, str]],
    ) -> list[tuple[Default, object]]:
        """``[(parameter, the value graph holds)]`` where that is another.

        Against the default recipe, which is what the graph was opened with:
        the value typed for a parameter, else the one read for it. That one is
        addressed on *before*, the graph this one replaces, so it is followed
        to the same input here (``follow_addresses``). *run_only* (prompt,
        seed) is no parameter of a workflow.
        """
        if recipe is None or not recipe.values:
            return []
        before, graph = (with_stock_loaders(_hub(), g) for g in (before, graph))
        try:
            holds = values_held(graph, run_only)
        except WorkflowGraphError as exc:
            logger.warning(
                "[workflows] The parameters a graph saved over workflow %s "
                "changes cannot be read, so the ones typed for it stand: %s",
                recipe.workflow_id,
                exc,
            )
            return []
        changed = []
        follow = follow_addresses(before, graph)
        for default in recipe.values:
            address = follow(f"{default.slot_label}/{default.input_name}")
            if address is None:
                continue
            other = [
                value for value in holds.get(address, []) if value != default.value
            ]
            if other:
                changed.append((default, other[0]))
        return changed

    def _base_model_a_graph_drops(
        hub, before: dict, after: dict, object_info
    ) -> str | None:
        """The installed base model *after* no longer loads, or ``None`` (rule 2).

        By file, not by node: a whole graph may renumber its nodes. A base
        model *before* names that this machine does not have is not counted,
        since replacing that is a repair.
        """

        def base_files(graph: dict) -> dict[str, tuple[str, str]]:
            # Of the loaders an output reads, where ComfyUI says which those
            # are: one left wired into nothing loads no model.
            live = live_node_ids(graph, object_info) if object_info else None
            loaded = [
                (widget, value)
                for node_id, _cls, widget, value in iter_model_fields_api(
                    graph, shelf_ids_as_text=True
                )
                if slot_kind(widget) in BASE_MODEL_KINDS
                and (live is None or str(node_id) in live)
            ]
            # A shelf loader holds a row id: compared as the file it names,
            # so the same model by id and by name is one model. An id the
            # shelf cannot name loads nothing this machine has.
            shelf = shelf_filenames(
                hub, [value for widget, value in loaded if widget == SHELF_ID_FIELD]
            )
            found = {}
            for widget, value in loaded:
                if widget == SHELF_ID_FIELD:
                    value = shelf.get(value)
                    if not value or value == SHELF_MODEL_GONE:
                        continue
                found[normalized_filename(value)] = (value, widget)
            return found

        kept = base_files(after)
        for name, (value, widget) in sorted(base_files(before).items()):
            if name not in kept and _installed(hub, value, widget, object_info):
                return value
        return None

    def _layout_nodes(editor: dict):
        """Every node of an editor document, those inside its subgraphs too.

        ComfyUI writes every subgraph's definition into the root's
        ``definitions.subgraphs``, a nested one included, but what is scrubbed
        here must not depend on where a serialiser puts them: a definition
        holding definitions of its own is walked as well.
        """
        holders = [editor]
        while holders:
            holder = holders.pop()
            if not isinstance(holder, dict):
                continue
            nodes = holder.get("nodes")
            for node in nodes if isinstance(nodes, list) else []:
                if isinstance(node, dict):
                    yield node
            definitions = holder.get("definitions")
            subgraphs = (
                definitions.get("subgraphs") if isinstance(definitions, dict) else None
            )
            if isinstance(subgraphs, list):
                holders.extend(subgraphs)

    def _widget_strings(node: dict):
        """The strings among an editor node's widget values, list or object."""
        values = node.get("widgets_values")
        if isinstance(values, dict):
            values = list(values.values())
        return (
            [v for v in values if isinstance(v, str)]
            if isinstance(values, list)
            else []
        )

    def _layout_to_keep(
        workflow_id: str,
        editor: dict,
        graph: dict,
        left_out: list[dict],
    ) -> tuple[dict, str] | None:
        """``(document, structure)`` to keep as *workflow_id*'s layout, or
        ``None`` (logged) when *editor* may not be kept.

        **Nothing a workflow may not hold stays in it** (rule 4 of #1846), by
        value, since an editor document names its widgets by position only:

        * a person's LoRA by digest is blanked wherever the document holds
          it, and the names the PixlStash loaders record beside a pick
          (``properties.pixlstash_models``) go with it. Every person's, not
          only those the graph loads: a bypassed node is in the document and
          not in the graph;
        * a person's LoRA by file name has no empty value, so a document
          naming one in any node's widgets is not kept at all, and neither
          is one whose graph loaded one in an ordinary loader;
        * a credential the graph holds is blanked on the node that holds it
          and, inside a subgraph, on every instance on the way to it, which
          holds the value as a promoted widget.

        ponytail: a credential on a node the graph does not run (bypassed) is
        not in the graph to be found, and stays, as it does in a stored graph;
        name the editor's widgets from ``object_info`` if that has to close.
        """
        hub = _hub()
        ordinary = [
            entry
            for entry in left_out
            if entry.get("class_type") != PIXLSTASH_MULTI_ADAPTER_LOADER
        ]
        if ordinary:
            logger.info(
                "[workflows] Workflow %s keeps no ComfyUI layout: node %s on "
                "the canvas holds a person's LoRA.",
                workflow_id,
                ordinary[0].get("node_id"),
            )
            return None
        people = set(lora_owners(server.vault))
        by_name = adapter_digest_index(hub)[0] if people else {}
        # A node inside a subgraph runs as "<instance>:<id>", nested ones as
        # "<outer>:<inner>:<id>": each id on that path may hold the value.
        secrets: dict[str, set[str]] = {}
        for node_id, node in graph.items():
            inputs = node.get("inputs") if isinstance(node, dict) else None
            for name, value in (inputs if isinstance(inputs, dict) else {}).items():
                if isinstance(value, str) and value and SECRET_FIELD_RE.search(name):
                    for part in str(node_id).split(":"):
                        secrets.setdefault(part, set()).add(value)

        editor = deepcopy(editor)
        for node in _layout_nodes(editor):
            named = [
                value
                for value in _widget_strings(node)
                if by_name.get(normalized_filename(value.strip()), set()) & people
            ]
            if named:
                logger.info(
                    "[workflows] Workflow %s keeps no ComfyUI layout: node %s "
                    "on the canvas names a person's LoRA.",
                    workflow_id,
                    node.get("id"),
                )
                return None
            held = secrets.get(str(node.get("id")))
            values = node.get("widgets_values")
            if held and isinstance(values, list):
                node["widgets_values"] = [
                    "" if isinstance(value, str) and value in held else value
                    for value in values
                ]
            elif held and isinstance(values, dict):
                node["widgets_values"] = {
                    key: "" if isinstance(value, str) and value in held else value
                    for key, value in values.items()
                }
        return without_peoples_picks(editor, people), run_service.graph_structure(
            graph, SWAPPED_CLASSES
        )

    def _keep_layout(
        workflow_id: str,
        editor: dict | None,
        graph: dict,
        left_out: list[dict],
    ) -> None:
        """Keep *editor* as the layout *workflow_id* opens with in ComfyUI.

        Called once *graph*, which *editor* arrived with, is the workflow's.
        The layout is kept beside the wiring of that graph, as it is stored,
        and ``GET …/graph`` hands it out only while what it answers is wired
        the same: not once the workflow is rewired, and not while changes
        that rewire it wait unsaved. **That is the cheap half.** The two
        documents arrive side by side on the caller's word, so nothing here
        proves the layout is of the graph; the node that opens it converts it
        on the canvas and uses it only when it comes out as the graph
        PixlStash sent (``open_workflow.js``).

        **Never an error**: the graph is saved by now, so a layout that cannot
        be kept, for any reason, is dropped and logged, and the workflow opens
        auto-arranged.
        """
        if editor is None:
            # No layout came (the MCP server sends none): the one kept still
            # opens while the wiring is the same.
            return
        try:
            kept = _layout_to_keep(workflow_id, editor, graph, left_out)
        except (
            HTTPException,
            RecursionError,
            LookupError,
            TypeError,
            ValueError,
            sqlite3.Error,
            SQLAlchemyError,
        ) as exc:
            logger.warning(
                "[workflows] Workflow %s keeps no ComfyUI layout: it could "
                "not be read to keep (%s: %s).",
                workflow_id,
                type(exc).__name__,
                getattr(exc, "detail", None) or exc,
            )
            kept = None
        try:
            with _hub().transaction() as conn:
                if kept is None:
                    workflow_versions.drop_layout(conn, workflow_id)
                else:
                    workflow_versions.write_layout(conn, workflow_id, *kept)
        except sqlite3.Error as exc:
            logger.error(
                "[workflows] The ComfyUI layout of workflow %s could not be "
                "written, so it opens as it did before this save: %s",
                workflow_id,
                exc,
            )

    def _superseded_by_the_same_opening(
        hub, workflow_id: str, version: int | None, opening: str | None, source: str
    ) -> tuple[int, datetime] | None:
        """*version* when the save about to be stored may take it away, else ``None``.

        It may when *version*, the workflow's current one, was saved from
        ComfyUI in the same *opening* as this save and nothing was made on it
        (``saved_recipe_service.made_on_version``). The vault is read before
        the hub write to skip an already-used version; the result is checked
        again in the hub transaction immediately before deletion. If either
        read fails, keep the version: losing one a recipe runs on changes
        what that recipe makes (rule 8 of #1846).
        """
        if not opening or version is None or source != workflow_versions.FROM_COMFYUI:
            return None
        row = hub.fetchone(
            "SELECT opening, created_at FROM workflow_version "
            "WHERE workflow_id = ? AND version = ?",
            (workflow_id, version),
        )
        # Only a version saved from ComfyUI carries an opening at all.
        if row is None or row["opening"] != opening:
            return None
        try:
            created_at = datetime.fromisoformat(row["created_at"])
            made = saved_recipe_service.made_on_version(
                server.vault,
                workflow_id,
                version,
                created_at,
            )
        except (ValueError, TypeError, SQLAlchemyError) as exc:
            logger.warning(
                "[workflows] Could not tell whether anything was made on "
                "version %s of %s, so it is kept beside the save that "
                "supersedes it: %s",
                version,
                workflow_id,
                exc,
            )
            return None
        return None if made else (version, created_at)

    def _nests_deeper_than(value, limit: int) -> bool:
        """Whether a JSON *value* nests objects and lists past *limit* levels."""
        pending = [(value, 1)]
        while pending:
            item, depth = pending.pop()
            if not isinstance(item, (dict, list)):
                continue
            if depth > limit:
                return True
            children = item.values() if isinstance(item, dict) else item
            pending.extend((child, depth + 1) for child in children)
        return False

    @router.put(
        "/workflows/{workflow_id}/graph",
        summary="Save a whole graph over a workflow",
        description=(
            "Store a complete ComfyUI API-format graph as this workflow's "
            "next version. For a graph edited outside PixlStash: one opened "
            "in ComfyUI from PixlStash and saved there, or one an assistant "
            "edited through the MCP server. It differs from Save, which "
            "carries changes, in three ways. A graph that replaces a base "
            "model this machine has is stored as a NEW workflow, and the "
            "answer says so (`new_workflow`), since the caller is at no "
            "screen that could offer Save as new. A workflow that got a "
            "version since the graph was read is saved anyway, as the newest "
            "(`replaced_newer`): a whole graph cannot be mis-applied, and the "
            "version before is one step back. And `waiting_applied` clears the "
            "waiting changes the graph was opened with, and any the graph "
            "itself shows; one made after it was opened stays waiting. "
            "A LoRA attached to a person is left out and named in `left_out`; "
            "a row of the multi-adapter loader holding one is emptied, and a "
            "loader left with no adapter is taken out. A graph that is then "
            "the workflow's current one stores nothing (`unchanged`). The "
            "graph's prompt and seed are not stored, since they belong to a "
            "run (`not_saved`); a parameter it changes is, also over a value "
            "typed in PixlStash, and is listed in `parameters`. `editor`, the "
            "document ComfyUI converted the graph from, is kept as the "
            "workflow's layout and never makes a version. Versions saved from "
            "ComfyUI are counted apart from the owner's own, so they prune "
            "only each other."
        ),
        response_model=WorkflowGraphSaved,
        responses={
            404: {"description": "This machine has no such workflow."},
            409: {
                "description": (
                    "The workflow has no graph to compare with, or a person's "
                    "LoRA could not be taken out of the graph."
                )
            },
            413: {
                "description": "The graph is past the size a stored workflow may be."
            },
            422: {"description": "The body is not a ComfyUI API-format graph."},
        },
    )
    def save_graph_over(
        request: Request, workflow_id: str, payload: WorkflowGraphSave = Body(...)
    ):
        server.auth.ensure_secure_when_required(request)
        hub = _hub()
        workflow, card = _require_base(hub, workflow_id)
        workflow_id = workflow.workflow_id
        if api_graph(payload.workflow) is None:
            raise HTTPException(
                status_code=422,
                detail=(
                    "That is not a ComfyUI API-format graph. Send the graph "
                    "ComfyUI submits, not its editor document."
                ),
            )
        # Refused before anything walks them: this write is reachable from
        # ComfyUI's port with the key ComfyUI holds.
        try:
            _within_the_cap(payload.workflow)
        except RecursionError as exc:
            raise HTTPException(
                status_code=409,
                detail="PixlStash cannot read that graph: it is nested too deeply.",
            ) from exc
        except WorkflowFileTooLarge as exc:
            raise HTTPException(status_code=413, detail=str(exc)) from exc
        if payload.editor is not None:
            try:
                if _nests_deeper_than(payload.editor, MAX_LAYOUT_DEPTH):
                    raise NotAWorkflowError("it nests too deeply")
                if api_graph(payload.editor) is not None:
                    raise NotAWorkflowError("it is an API-format graph")
                check_comfy_workflow(payload.editor)
                _within_the_cap(payload.editor)
            except NotAWorkflowError as exc:
                raise HTTPException(
                    status_code=422,
                    detail=f"`editor` is not a ComfyUI editor document: {exc}",
                ) from exc
            except WorkflowFileTooLarge as exc:
                raise HTTPException(status_code=413, detail=str(exc)) from exc
        # Who saved it is not the caller's to say where the key says it: the
        # key ComfyUI holds is bound to ComfyUI's address (#1810), and what it
        # saves is counted, and shown, as saved from ComfyUI. A manually minted
        # COMFYUI key has the same retention limit even without a binding.
        token = getattr(request.state, "matched_token", None)
        from_comfyui = (
            getattr(token, "bound_address", None) is not None
            or getattr(token, "scope", None) == COMFYUI_SCOPE
        )
        source = "comfyui" if from_comfyui else payload.source
        # Cached: only a bypass and the installed check ask it, and a save
        # from ComfyUI's own page arrives often.
        object_info = _owner_object_info()
        if is_draft(hub, workflow_id):
            return _finish_draft(request, workflow, card, payload, source, object_info)
        before = _card_source(card, workflow_id=workflow_id, object_info=object_info)
        recipe = _defaults(hub, workflow_id)
        # What waits, and the part of it the graph was opened with: its stages
        # are no part of a graph, so they are written beside it as Save does.
        waits = opened_waiting = WorkflowChanges()
        if payload.waiting_applied:
            waits = _stored_changes(hub, workflow_id)[0] or waits
            read_at = (
                payload.read_version
                if "read_version" in payload.model_fields_set
                else before.workflow_version
            )
            with run_openings_lock:
                opened_waiting = opened_with.get((workflow_id, read_at), opened_waiting)
        held = waits.less(waits.less(opened_waiting))
        stages = dict(recipe.stages) if recipe else {}
        unknown = sorted(set(held.stages) - set(stages))
        if unknown:
            logger.info(
                "[workflows] Workflow %s has no %s stage, so what waited for "
                "it is dropped with the rest.",
                workflow_id,
                ", ".join(unknown),
            )
        waited = WorkflowChanges(
            stages={s: on for s, on in held.stages.items() if s in stages}
        )
        not_saved: list[str] = []
        changed: list[tuple[Default, object]] = []
        unchanged = False
        try:
            # The graph alone: an envelope around it is not part of a workflow.
            graph = deepcopy(api_graph(payload.workflow))
            _keep_stored_secrets(graph, before.graph)
            left_out = _left_out_people(hub, graph, object_info)
            # The loader for picking people, with nobody picked or its people
            # just emptied: off again, so it never comes back in a workflow.
            run_service.take_out_empty_adapter_loaders(graph)
            replaced = _base_model_a_graph_drops(hub, before.graph, graph, object_info)
            if replaced is None and not payload.as_new:
                # A graph stored as a new workflow is taken as sent; one saved
                # over this workflow leaves it the prompt and seed it had.
                not_saved, run_only = run_service.keep_run_inputs(
                    graph, before.graph, object_info
                )
                # As it was opened: the parameters the owner typed are rows
                # beside the stored graph, and Open writes them into it.
                opened = deepcopy(before.graph)
                _apply_addressed(
                    opened,
                    [
                        RunValue(
                            slot_label=d.slot_label,
                            input_name=d.input_name,
                            value=d.value,
                        )
                        for d in (recipe.values if recipe else [])
                        if d.provenance == EDITED
                    ],
                )
                # What a save that changes nothing sends, with the prompt and
                # seed put back as in *graph*. Not the stored graph as well: a
                # parameter set back to its value there is a change of the one
                # the owner typed. And as it opens with ComfyUI-PixlStash
                # nodes in it (`pixlstash_nodes`): untouched, that is it too.
                untouched = deepcopy(opened)
                run_service.keep_run_inputs(untouched, before.graph, object_info)
                with_pack_nodes = deepcopy(untouched)
                _with_pack_nodes(
                    request, workflow_id, with_pack_nodes, before.bindings, object_info
                )

                # As the canvas writes numbers: what was opened has been
                # through ComfyUI's page, and a default the swap wrote as
                # `1.0` comes back `1` (seen on a real canvas, #1912).
                def content(document: dict) -> str:
                    return workflow_inbox.content_hash(_as_a_canvas_writes(document))

                unchanged = content(graph) in {
                    content(untouched),
                    content(with_pack_nodes),
                }
                if not unchanged:
                    changed = _parameters_a_graph_changes(
                        recipe, before.graph, graph, run_only
                    )
        except RecursionError as exc:
            logger.warning(
                "A graph sent to save over workflow %s nests too deeply to read: %s",
                workflow_id,
                exc,
            )
            raise HTTPException(
                status_code=409,
                detail="PixlStash cannot read that graph: it is nested too deeply.",
            ) from exc
        if unchanged:
            if payload.waiting_applied:
                with hub.transaction() as conn:
                    write_saved_defaults(
                        conn, workflow_id, [], _default_rows(waited, stages, False)
                    )
                    # By what the workflow is, which speaks for both graphs.
                    _leave_waiting(
                        conn,
                        workflow_id,
                        held,
                        before=before,
                        graph=opened,
                        shown=True,
                    )
                _announce(request, [workflow_id], "changed")
            # The same graph laid out another way: the layout, and no version.
            _keep_layout(workflow_id, payload.editor, graph, left_out)
            return WorkflowGraphSaved(
                workflow_id=workflow_id,
                version=before.workflow_version,
                unchanged=True,
                left_out=left_out,
                not_saved=not_saved,
            )
        if replaced is not None or payload.as_new:
            shown = _display_names(
                read_grid(hub, server.vault, manual_models=_manual_models).figures
            ).get(workflow_id)
            name, landed = _store_copy(
                hub,
                download_stem(payload.name or "")
                or f"{_file_stem(card, workflow.name or shown)} "
                + ("(new checkpoint)" if replaced is not None else "(from a run)"),
                graph,
                before.document_keys(),
                "duplicate",
                workflow,
                card,
                before,
                values_in_graph=True,
            )
            # Its stages are defaults of its own, as after Save as new, and
            # what waited went into it: only what was changed after the graph
            # was opened is left waiting on this one.
            with hub.transaction() as conn:
                write_saved_defaults(
                    conn, landed, [], _default_rows(waited, stages, True)
                )
                if payload.waiting_applied:
                    _leave_waiting(
                        conn,
                        workflow_id,
                        held,
                        before=before,
                        graph=graph,
                        shown=True,
                    )
            _announce(request, [landed], "imported")
            if payload.waiting_applied:
                _announce(request, [workflow_id], "changed")
            # The canvas is the new workflow's from here on, and so its layout.
            _keep_layout(landed, payload.editor, graph, left_out)
            return WorkflowGraphSaved(
                workflow_id=landed,
                name=name,
                version=1,
                new_workflow=True,
                reason=(
                    f"The graph no longer loads {os.path.basename(replaced)}, "
                    "which this machine has. A checkpoint change is a new "
                    "workflow."
                    if replaced is not None
                    else "It was sent to be saved as a new workflow."
                ),
                left_out=left_out,
            )

        # The graph is the workflow from here on: a parameter the owner had
        # typed that it now holds another value for no longer speaks over it.
        superseded = sorted(
            {
                *_superseded_defaults(hub, workflow_id, graph),
                *(
                    f"{d.slot_label}{OVERRIDE_ADDRESS_SEPARATOR}{d.input_name}"
                    for d, _now in changed
                    if d.provenance == EDITED
                ),
            }
        )
        # Every stage's answer is fixed, as a Save that makes a version fixes
        # it: until then it may be a vote of the pictures.
        rows = _default_rows(waited, stages, True)
        for d, now in changed:
            logger.info(
                "[workflows] Workflow %s: the graph saved over it changes %s "
                "from %s to %s%s.",
                workflow_id,
                d.label,
                setting_for_log(d.value),
                setting_for_log(now),
                ", over the value typed for it" if d.provenance == EDITED else "",
            )

        # Saves of one opening in ComfyUI are one version: the version this
        # one supersedes goes, where it was saved from the same opening and
        # nothing was made on it. Never rewritten in place: a version's number
        # is what every "changed since" check here compares.
        superseded_version = _superseded_by_the_same_opening(
            hub, workflow_id, before.workflow_version, payload.opening, source
        )

        def also(conn, new_version: int) -> None:
            if payload.opening and source == workflow_versions.FROM_COMFYUI:
                conn.execute(
                    "UPDATE workflow_version SET opening = ? WHERE workflow_id = ? "
                    "AND version = (SELECT MAX(version) FROM workflow_version "
                    "WHERE workflow_id = ?)",
                    (payload.opening, workflow_id, workflow_id),
                )
            if superseded_version is not None:
                version_to_delete, created_at = superseded_version
                try:
                    made = saved_recipe_service.made_on_version(
                        server.vault,
                        workflow_id,
                        version_to_delete,
                        created_at,
                    )
                except (ValueError, TypeError, SQLAlchemyError) as exc:
                    # If the final check fails, keep the version: losing one
                    # a recipe runs on changes what that recipe makes.
                    logger.warning(
                        "[workflows] Could not recheck whether anything was "
                        "made on version %s of %s inside the write, so it is "
                        "kept beside the save that supersedes it: %s",
                        version_to_delete,
                        workflow_id,
                        exc,
                    )
                    made = True
                if not made:
                    conn.execute(
                        "DELETE FROM workflow_version WHERE workflow_id = ? "
                        "AND version = ? AND version > 1",
                        (workflow_id, version_to_delete),
                    )
            write_saved_defaults(conn, workflow_id, superseded, rows)
            # What a run changed was changed in the graph this replaces.
            # What waits is kept unless the graph holds it already, for the
            # owner to discard or save as new.
            # A later save of one opening (`opening`) says nothing of what waits:
            # what it was opened with went into the first.
            clear_changes(conn, workflow_id, RAN)
            if payload.waiting_applied or payload.opening:
                _leave_waiting(
                    conn,
                    workflow_id,
                    held,
                    before=before,
                    graph=graph,
                    made=new_version,
                    shown=True,
                )

        version = _store_over(
            hub,
            workflow,
            graph,
            before.document_keys(),
            source,
            before.workflow_version,
            original=before.graph,
            also=also,
            changed="This workflow got a newer version while the graph was being stored.",
        )
        _announce(request, [workflow_id], "changed")
        _keep_layout(workflow_id, payload.editor, graph, left_out)
        return WorkflowGraphSaved(
            workflow_id=workflow_id,
            version=version,
            replaced_newer=(
                "read_version" in payload.model_fields_set
                and payload.read_version != before.workflow_version
            ),
            left_out=left_out,
            parameters=[
                {
                    "label": d.label,
                    "slot_label": d.slot_label,
                    "input_name": d.input_name,
                    "was": d.value,
                    "now": now,
                }
                for d, now in changed
            ],
            not_saved=not_saved,
        )

    def _finish_draft(
        request: Request, workflow, card, payload, source: str, object_info
    ) -> WorkflowGraphSaved:
        """Store ComfyUI's graph of a draft as its next version (#2000).

        A draft has no graph of its own, so nothing here compares with one:
        no base model can be dropped (rule 2 is about a workflow that ran),
        and no prompt, seed or parameter is held back. What a save always
        does still holds: a person's LoRA is left out and the empty loader
        for people comes off, and `editor` is kept as the layout. The version
        this makes holds an API graph, which ends the draft. Sent `as_new`, it
        is a workflow of its own and the draft stays one.
        """
        hub = _hub()
        workflow_id = workflow.workflow_id
        graph = deepcopy(api_graph(payload.workflow))
        left_out = _left_out_people(hub, graph, object_info)
        run_service.take_out_empty_adapter_loaders(graph)
        if payload.as_new:
            name, landed = _store_copy(
                hub,
                download_stem(payload.name or "")
                or _file_stem(card, workflow.name or ""),
                graph,
                {},
                "duplicate",
                workflow,
                card,
            )
            _announce(request, [landed], "imported")
            _keep_layout(landed, payload.editor, graph, left_out)
            return WorkflowGraphSaved(
                workflow_id=landed,
                name=name,
                version=1,
                new_workflow=True,
                reason="It was sent to be saved as a new workflow.",
                left_out=left_out,
            )
        _document, current = manual_document_and_version(hub, workflow_id)

        def also(conn, _made: int) -> None:
            if payload.opening and source == workflow_versions.FROM_COMFYUI:
                conn.execute(
                    "UPDATE workflow_version SET opening = ? WHERE workflow_id = ? "
                    "AND version = (SELECT MAX(version) FROM workflow_version "
                    "WHERE workflow_id = ?)",
                    (payload.opening, workflow_id, workflow_id),
                )

        version = _store_over(
            hub,
            workflow,
            graph,
            {},
            source,
            current,
            original=graph,
            also=also,
            changed="This workflow got a newer version while the graph was being stored.",
        )
        logger.info(
            "[workflows] Draft %s was saved from ComfyUI as version %s; it runs now.",
            workflow_id,
            version,
        )
        _announce(request, [workflow_id], "changed")
        _keep_layout(workflow_id, payload.editor, graph, left_out)
        return WorkflowGraphSaved(
            workflow_id=workflow_id, version=version, left_out=left_out
        )

    # ── A copy on Comfy Cloud ───────────────────────────────────────────────

    # Two at once would each bring the same change back.
    cloud_copy_lock = threading.Lock()

    def _require_cloud(request: Request) -> None:
        if not comfy_cloud.is_cloud(_comfyui_url(_user(request))):
            raise HTTPException(
                status_code=409,
                detail="Comfy Cloud is not the ComfyUI workflows run on now.",
            )

    def _cloud_document_hash(document: dict) -> str:
        return workflow_inbox.content_hash(_as_a_canvas_writes(document))

    def _keep_cloud_copy(hub, workflow_id: str, copy: dict) -> None:
        with hub.transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO workflow_cloud_copy (workflow_id, folder, "
                "name, seen, version, waiting, graph, removed, opening) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    workflow_id,
                    copy["folder"],
                    copy["name"],
                    copy["seen"],
                    copy["version"],
                    copy["waiting"],
                    copy["graph"],
                    copy["removed"],
                    copy["opening"],
                ),
            )

    def _waiting_hash(hub, workflow_id: str) -> str | None:
        waiting = _stored_changes(hub, workflow_id)[0]
        if waiting is None:
            return None
        return workflow_inbox.content_hash(waiting.model_dump(mode="json"))

    def _hash_without_seeds(graph: dict, object_info: dict | None) -> str:
        """A graph's hash for telling whether it changed: opening a workflow
        may roll its seed, which is no change."""
        graph = deepcopy(graph)
        for target in run_service.run_seed_targets(graph, object_info):
            graph[target["node_id"]]["inputs"][target["field"]] = 0
        return _cloud_document_hash(graph)

    def _hash_as_it_opens(request: Request, hub, workflow_id: str) -> str | None:
        """What *workflow_id* now opens as without what waits, or ``None``."""
        workflow, _card = _require_base(hub, workflow_id)
        try:
            graph, _source, _card, _waiting, info = _opening_graph(
                request, workflow, waiting=False, all_stages=True
            )
        except HTTPException as exc:
            logger.info(
                "Workflow %s has no graph to compare its Comfy Cloud copy with, so "
                "it opens there as a new copy: %s",
                workflow_id,
                exc.detail,
            )
            return None
        return _hash_without_seeds(graph, info)

    def _bring_back(request: Request, hub, workflow_id: str) -> CloudCopyBack:
        """Store what was saved in *workflow_id*'s copy, if anything was."""
        row = hub.fetchone(
            "SELECT * FROM workflow_cloud_copy WHERE workflow_id = ?", (workflow_id,)
        )
        if row is None:
            return CloudCopyBack(state="none", workflow_id=workflow_id)
        copy = dict(row)
        try:
            document = comfy_cloud.read_workflow(copy["folder"], copy["name"])
        except comfy_cloud.WorkflowRefused as exc:
            # It is there, and still opens: the owner can put it right.
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except comfy_cloud.CloudRefused as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        if document is None:
            # The row stays: it may be another account's.
            return CloudCopyBack(state="gone", workflow_id=workflow_id)
        unreadable = "The workflow saved on Comfy Cloud cannot come back yet: "
        try:
            seen = _cloud_document_hash(document)
            if seen == copy["seen"]:
                return CloudCopyBack(state="unchanged", workflow_id=workflow_id)
            removed = json.loads(copy["removed"] or "{}")
            object_info = _owner_object_info()
            if not object_info:
                raise HTTPException(
                    status_code=409,
                    detail="Comfy Cloud did not list its nodes. Try again.",
                )
            document, apart = put_back(document, removed, object_info)
            graph, problems = convert_ui_graph_to_api(document, object_info)
        except RecursionError as exc:
            logger.warning(
                "The Comfy Cloud copy of workflow %s nests too deeply: %s",
                workflow_id,
                exc,
            )
            raise HTTPException(
                status_code=409, detail=f"{unreadable}it is nested too deeply."
            ) from exc
        if graph is None:
            raise HTTPException(
                status_code=409,
                detail=f"{unreadable}{'; '.join(problems)[:500]}.",
            )
        saved = save_graph_over(
            request,
            workflow_id,
            WorkflowGraphSave(
                workflow=with_own_ids(graph, document),
                # One laid out anew lacks what the layout kept here has.
                editor=None if removed.get("rebuilt") and apart is None else document,
                as_new=apart is not None,
                name=None
                if apart is None
                else f"{copy['name'][: MAX_LABEL_LENGTH - 20]} (Comfy Cloud)",
                opening=copy["opening"],
                read_version=copy["version"],
                # Only what was in the copy is cleared: what the owner changed
                # here since keeps waiting.
                waiting_applied=apart is None
                and copy["waiting"] is not None
                and copy["waiting"] == _waiting_hash(hub, workflow_id),
            ),
        )
        # The copy goes with the workflow it was stored on, a new one included.
        with hub.transaction() as conn:
            conn.execute(
                "DELETE FROM workflow_cloud_copy WHERE workflow_id = ?", (workflow_id,)
            )
        _keep_cloud_copy(
            hub,
            saved.workflow_id,
            copy
            | {
                "seen": seen,
                "version": saved.version,
                "waiting": None,
                "graph": _hash_as_it_opens(request, hub, saved.workflow_id),
                "removed": copy["removed"] if apart is None else json.dumps(apart),
            },
        )
        return CloudCopyBack(
            state="unchanged" if saved.unchanged else "saved",
            workflow_id=saved.workflow_id,
            new_workflow=saved.new_workflow,
            kept_apart=apart is not None,
            replaced_newer=saved.replaced_newer,
            left_out=len(saved.left_out),
            not_saved=saved.not_saved,
        )

    @router.post(
        "/workflows/{workflow_id}/cloud-copy",
        summary="Save a copy of a workflow on Comfy Cloud, to open there",
        description=(
            "Saves the workflow, with its waiting changes and its own nodes, "
            "among the saved workflows of the connected Comfy Cloud account, "
            "alone in a folder Comfy Cloud opens at `?workflows=<folder>`. "
            "What was saved in an earlier copy is brought back first. **No copy "
            "is ever written over**: one that still says what the workflow says, "
            "or cannot be brought back yet, is opened as it is, and any other "
            "workflow gets a folder of its own."
        ),
        response_model=CloudCopyOpened,
        responses={
            404: {"description": "This machine has no such workflow."},
            409: {
                "description": (
                    "Comfy Cloud is not the current connection, did not list "
                    "its nodes, or the workflow cannot be laid out."
                )
            },
            502: {"description": "Comfy Cloud did not take the copy."},
        },
    )
    def open_cloud_copy(request: Request, workflow_id: str):
        server.auth.ensure_secure_when_required(request)
        hub = _hub()
        workflow, _card = _require_base(hub, workflow_id)
        workflow_id = workflow.workflow_id
        _require_cloud(request)
        with cloud_copy_lock:
            before = hub.fetchone(
                "SELECT folder FROM workflow_cloud_copy WHERE workflow_id = ?",
                (workflow_id,),
            )
            try:
                back = _bring_back(request, hub, workflow_id)
            except HTTPException as exc:
                if exc.status_code != 409:
                    raise
                return CloudCopyOpened(folder=before["folder"], unread=str(exc.detail))
            if back.state == "saved":
                workflow, _card = _require_base(hub, workflow_id)
            object_info = _owner_object_info()
            if not object_info:
                raise HTTPException(
                    status_code=409,
                    detail="Comfy Cloud did not list its nodes. Try again.",
                )
            waiting = None
            try:
                graph, source, card, applied, _info = _opening_graph(
                    request, workflow, waiting=True, all_stages=True
                )
            except HTTPException as exc:
                if exc.status_code != 409 or not is_draft(hub, workflow_id):
                    raise
                draft = _draft_opening(hub, workflow, True, exc)
                document, name, version = draft.editor, draft.name, draft.version
                graph_hash = _cloud_document_hash(document)
            else:
                document, name = None, _file_stem(card, workflow.name)
                version = source.workflow_version
                graph_hash = _hash_without_seeds(graph, object_info)
                if applied:
                    waiting = _waiting_hash(hub, workflow_id)
            # Its copy may have gone with a new workflow just now.
            kept = hub.fetchone(
                "SELECT folder, graph FROM workflow_cloud_copy WHERE workflow_id = ?",
                (workflow_id,),
            )
            if (
                kept is not None
                and back.state != "gone"
                and kept["graph"] == graph_hash
            ):
                return CloudCopyOpened(folder=kept["folder"], back=back)
            if document is None:
                layout = _layout_for(hub, workflow_id, graph)
            else:
                graph, layout = None, document
            document, why, removed = cloud_document(
                graph, object_info, layout, SECRET_FIELD_RE.search
            )
            if document is None:
                raise HTTPException(
                    status_code=409,
                    detail=f"PixlStash cannot lay this workflow out: {why}.",
                )
            copy = {
                # Its own folder: Comfy Cloud opens every workflow in one.
                # shortcut: only the last copy is read back (`new_copy` says
                # so), keep every folder if that is missed.
                "folder": f"PixlStash-{secrets.token_hex(4)}",
                "name": re.sub(r"[^\w .()+-]", "_", name).strip(" .")[:80]
                or "Workflow",
                "seen": _cloud_document_hash(document),
                "version": version,
                "waiting": waiting,
                "graph": graph_hash,
                "removed": json.dumps(removed),
                "opening": secrets.token_hex(16),
            }
            try:
                comfy_cloud.save_workflow(copy["folder"], copy["name"], document)
            except comfy_cloud.CloudRefused as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc
            _keep_cloud_copy(hub, workflow_id, copy)
        return CloudCopyOpened(
            folder=copy["folder"], new_copy=kept is not None, back=back
        )

    @router.post(
        "/workflows/{workflow_id}/cloud-copy/bring-back",
        summary="Store what was saved in a workflow's copy on Comfy Cloud",
        description=(
            "Reads the copy `POST …/cloud-copy` saved and, where it was changed "
            "and saved there, stores it as `PUT …/graph` stores a save from "
            "ComfyUI: this workflow's next version, or a new workflow when it "
            "replaces a base model."
        ),
        response_model=CloudCopyBack,
        responses={
            404: {"description": "This machine has no such workflow."},
            409: {
                "description": (
                    "Comfy Cloud is not the current connection, or the copy "
                    "cannot be read as a graph yet: the sentence says why."
                )
            },
            502: {"description": "Comfy Cloud did not answer."},
        },
    )
    def bring_cloud_copy_back(request: Request, workflow_id: str):
        server.auth.ensure_secure_when_required(request)
        hub = _hub()
        workflow, _card = _require_base(hub, workflow_id)
        _require_cloud(request)
        with cloud_copy_lock:
            return _bring_back(request, hub, workflow.workflow_id)

    # ── Who fits a workflow ─────────────────────────────────────────────────

    @router.get(
        "/workflows/{workflow_id}/people",
        summary="The people a workflow can make pictures of",
        description=(
            "Each person with a LoRA attached that is for the base model of "
            "this workflow's checkpoint, with those LoRAs: who the Run "
            "popup's Person field offers, and who the people loader in "
            "ComfyUI offers, by one rule. `unknown` counts the people whose "
            "LoRA, or the workflow's checkpoint, has no identified base "
            "model, and `clash` the people whose LoRAs are all for another."
        ),
        response_model=WorkflowPeople,
        responses={404: {"description": "This machine has no such workflow."}},
    )
    def workflow_people(request: Request, workflow_id: str):
        server.auth.ensure_secure_when_required(request)
        workflow_id = _workflow_id(workflow_id)
        fits = _who_fits(_hub(), workflow_id)
        if fits is None:
            raise HTTPException(status_code=404, detail="Unknown workflow.")
        return WorkflowPeople(workflow_id=workflow_id, **fits)

    @router.post(
        "/recipes/{recipe_id}/extract-workflow",
        summary="Make a saved recipe a manual workflow of its own",
        description=(
            "Store the graph this saved recipe runs - its workflow's graph "
            "with the recipe applied, exactly as Run would build it, seeds "
            "and picture inputs left for a run to fill - as a new manual "
            "workflow named after the recipe, remembering the recipe and "
            "workflow it came from. ComfyUI is not asked. A recipe whose "
            "workflow is gone is built on the graph it was saved from."
        ),
        response_model=ExtractedWorkflow,
        status_code=201,
        responses={
            404: {"description": "No such saved recipe."},
            409: {"description": "The recipe has no graph left to build on."},
            413: {
                "description": "The graph is past the size a stored workflow may be."
            },
        },
    )
    def extract_workflow(request: Request, recipe_id: int):
        server.auth.ensure_secure_when_required(request)
        hub = _hub()
        saved = saved_recipe_service.read_recipe(server.vault, recipe_id)
        if saved is None:
            raise HTTPException(status_code=404, detail="Unknown saved recipe.")
        # The run's own planner, so there is one way a recipe becomes a
        # graph. `allow_unchecked`: no ComfyUI is asked, and that is consent
        # to nothing here, since nothing is submitted.
        plan = _plan(
            request,
            RunRequest(saved_recipe_id=recipe_id, count=1, allow_unchecked=True),
            extract=True,
        )
        if not plan.submittable:
            raise HTTPException(
                status_code=409,
                detail=(
                    "This recipe has no graph left to build a workflow on: "
                    + ", ".join(
                        reason["code"]
                        for group in plan.groups
                        for reason in group.reasons
                    )
                ),
            )
        graph, source = plan.built[0][:2]
        graph = {**graph, **source.document_keys()}
        name = (saved.name or "").strip() or "Extracted workflow"
        try:
            workflow_id = store_manual_workflow(
                hub,
                name,
                graph,
                "recipe",
                from_workflow_id=saved.workflow_id,
                from_name=saved.name or None,
            )
        except WorkflowFileTooLarge as exc:
            raise HTTPException(status_code=413, detail=str(exc)) from exc
        except (NotAWorkflowError, RecursionError, sqlite3.Error) as exc:
            logger.error("Saved recipe %s could not be extracted: %s", recipe_id, exc)
            raise HTTPException(
                status_code=500, detail="PixlStash could not store the workflow."
            ) from exc
        _announce(request, [workflow_id], "imported")
        return ExtractedWorkflow(workflow_id=workflow_id, name=name)

    @router.delete(
        "/workflows/{workflow_id}",
        summary="Delete a manual workflow",
        description=(
            "Delete one manual workflow: its document is written back to the "
            "watched workflows folder and sent to the system trash from there, "
            "so restoring it from the trash imports it again. Its pictures "
            "stay, on the "
            "automatic workflow their graph is in, and its saved recipes stay, "
            "unfiled. An automatic workflow is not a record and cannot be "
            "deleted: hide it instead."
        ),
        response_model=WorkflowDeleted,
        responses={
            404: {"description": "This machine has no such workflow."},
            409: {"description": "An automatic workflow, which is hidden instead."},
            500: {"description": "The document could not be moved to the trash."},
        },
    )
    def delete_workflow(request: Request, workflow_id: str):
        server.auth.ensure_secure_when_required(request)
        hub = _hub()
        workflow = _require_workflow(hub, workflow_id)
        if not workflow.workflow_id.startswith(MANUAL_PREFIX):
            raise HTTPException(
                status_code=409,
                detail=(
                    "This workflow is automatic — the library knows it from its "
                    "pictures. Hide it instead."
                ),
            )
        row = hub.fetchone(
            "SELECT document FROM workflow_document WHERE workflow_id = ?",
            (workflow_id,),
        )
        if row is None:
            # Deleted by another request since it was found.
            raise HTTPException(status_code=404, detail="Unknown workflow.")
        name = workflow.name or "workflow"
        owned = {
            origin: remote_path
            for origin, remote_path in hub.fetchall(
                "SELECT origin, remote_path FROM workflow_origin "
                "WHERE workflow_name = ? AND origin IN (?, ?) AND dismissed = 0",
                (workflow_id, INBOX_ORIGIN, FILE_ORIGIN),
            )
        }
        # Only what THIS workflow owns is swept from the inbox: an inbox file
        # of identical content can be another live workflow's.
        sweep = INBOX_ORIGIN in owned
        adopted = owned.get(FILE_ORIGIN)
        rows = snapshot_manual_workflow(hub, workflow_id)
        undo: dict = {}
        try:
            if adopted is not None and user_workflow_exists(adopted):
                # A user-folder file data step 7 made this workflow of: the
                # file itself goes to the trash (through the inbox, as a
                # delete always did), or it would still list and re-adopt.
                trash_user_workflow(hub, adopted, sweep=sweep, undo=undo)
                with workflow_inbox.INBOX_LOCK:
                    delete_manual_workflow(hub, workflow_id)
            else:
                with workflow_inbox.INBOX_LOCK:
                    # The trash copy first, the rows once it is there: a
                    # failed trash never loses the workflow. Under the lock
                    # the inbox stores under, so it cannot land between.
                    undo["trashed"] = workflow_inbox.trash_workflow(
                        workflow_inbox.workflow_inbox_dir(),
                        f"{download_stem(name) or 'workflow'}.json",
                        json.loads(row["document"]),
                        sweep=sweep,
                    )
                    delete_manual_workflow(hub, workflow_id)
        except (
            OSError,
            ValueError,
            RecursionError,
            TrashPermissionError,
            sqlite3.Error,
        ) as exc:
            # sqlite3.Error: the trash copy may be made and the rows kept.
            logger.warning("Failed to delete workflow %s: %s", workflow_id, exc)
            raise HTTPException(
                status_code=500, detail="Failed to delete the workflow."
            ) from exc
        _announce(request, [workflow_id], "changed")
        token = remember(
            KIND_WORKFLOW,
            {
                "workflow_id": workflow_id,
                "name": name,
                "rows": rows,
                "file": undo.get("file"),
                "file_rows": undo.get("rows", {}),
                "trashed": undo["trashed"],
            },
        )
        return WorkflowDeleted(deleted=name, workflow_id=workflow_id, undo_token=token)

    @router.post(
        "/workflows/{workflow_id}/restore",
        summary="Undo deleting a manual workflow",
        description=(
            "Puts back a workflow `DELETE /workflows/{workflow_id}` deleted, "
            "under the same id, with its versions, defaults, pins and layout, "
            "so deleting it again is the redo. A workflow that was a file in "
            "the user folder needs that file back out of the system trash, and "
            "is refused when the trash no longer holds it."
        ),
        response_model=WorkflowDeleted,
        responses={
            404: {
                "description": "The token is unknown, spent or for another workflow."
            },
            409: {
                "description": "Its file is no longer in the trash, or its place is taken."
            },
        },
    )
    def restore_workflow(
        request: Request, workflow_id: str, payload: RestoreWorkflowRequest = Body(...)
    ):
        server.auth.ensure_secure_when_required(request)
        hub = _hub()
        with workflow_inbox.INBOX_LOCK:
            undo = take(
                KIND_WORKFLOW,
                payload.token,
                lambda entry: entry["workflow_id"] == workflow_id,
            )
            if undo is None:
                raise HTTPException(
                    status_code=404,
                    detail="There is nothing to undo: it was already undone, or PixlStash has restarted since.",
                )
            try:
                back = put_back_trashed_workflow(undo["file"], undo["trashed"])
            except (NotInTrash, OSError) as exc:
                logger.warning("Could not restore workflow %s: %s", workflow_id, exc)
                raise HTTPException(
                    status_code=409,
                    detail="Its file is no longer in the trash, so it cannot be put back.",
                ) from exc
            try:
                restore_manual_workflow(
                    hub, workflow_id, undo["rows"], undo["file_rows"]
                )
            except sqlite3.Error as exc:
                logger.error(
                    "Could not write workflow %s back (%s); sending the files "
                    "it put back to the trash again.",
                    workflow_id,
                    exc,
                    exc_info=True,
                )
                # Under the inbox lock still, so nothing imported them meanwhile.
                trash_again(back)
                raise HTTPException(
                    status_code=409,
                    detail="This workflow could not be put back: something has taken its place since it was deleted.",
                ) from exc
        _announce(request, [workflow_id], "changed")
        return WorkflowDeleted(deleted=undo["name"], workflow_id=workflow_id)

    return router
