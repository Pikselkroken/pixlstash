"""The operation log: record metadata changes, then undo/redo them (DAM 1.2).

Design in one paragraph. Instead of teaching every mutating endpoint how to
invert itself, the log records the **metadata state of the affected pictures
before and after** the mutation, keeping only the facets that actually changed.
Undo then means "write the recorded ``before`` back"; redo means "write the
recorded ``after`` back". That makes the applier uniform, makes a new mutating
endpoint undoable by wrapping its DB task (no inverse logic to write, none to
get wrong), and produces exactly the ``{before, after}`` payload the DAM roadmap
specifies for the audit log.

Scope discipline (DAM 1.2, binding): only the **metadata** facets in
:data:`FACETS` are captured and reversible - tags, the tag-prediction rows and
their human-label ledger, caption/description, rating, picture-set / project /
character membership, stacking, and the scrapheap soft-delete state. A facet is
either whole or absent: a tag decision that also writes the ledger records both
sides, because restoring the tag and leaving the ledger's rejection standing
would look undone while the tagger still treated the tag as refused (§21.2).
Values *derived* from those facets - ``anomaly_tag_uncertainty`` and the cached
``smart_score`` - are deliberately NOT snapshotted; they are recomputed and
invalidated on restore through the same guards the forward path uses, because a
snapshot of a derived value is a second source of truth waiting to drift.

**An operation is ``undoable=True`` exactly when the log stores the whole prior
state.** That is the principle behind the file-mutating rule, and it is why
``FACET_ORIENTATION`` is an exception to the rule rather than a hole in it. A
crop or a re-encode destroys information that exists nowhere but the prior file,
so those stay ``undoable=False`` until copy-on-write versions land (Stage 2 /
v2.1); an in-place rotate replaces one enumerated value 1-8 and copies the
entropy-coded stream through byte for byte, so ``{"orientation": n}`` IS the
whole prior state. A **permanent** delete (scrapheap purge, Empty Scrapheap,
retention auto-purge) destroys the file and is deliberately *not* recorded here:
there is nothing an undo could put back.

Atomicity: :func:`run_recorded_metadata_task` runs capture → mutation → capture →
record inside **one** DB-queue task, so the ``Operation`` row and the change it
describes commit against the same serialised writer. A separate before-read on
the caller's thread would leave a window in which another write lands between
the snapshot and the mutation and gets silently attributed to this operation.

Origin discipline (§15, binding): ``source`` / ``origin_client_id`` are passed in
**explicitly** by the caller, which read them from the request at request time.
This module never reads ``origin_client_id_var`` - the contextvar is dead on the
DB worker thread and on the broadcaster's loop, and a read here would be the same
silent-attribution bug ``test_source_origin_read_from_data_only`` exists to
prevent. Events emitted after an undo carry the origin in the event ``data`` dict
for the same reason.
"""

from __future__ import annotations

import importlib
import json
import os
import uuid
from contextlib import nullcontext
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Callable, Iterable, Optional, Union

from fastapi import HTTPException
from sqlalchemy import case, func, or_
from sqlalchemy import event as sa_event
from sqlmodel import Session, select

from pixlstash.db_models import (
    Character,
    Detection,
    Face,
    Operation,
    Picture,
    PictureProjectMember,
    PictureSet,
    PictureSetMember,
    PictureStack,
    Project,
    Tag,
    TagPrediction,
    description_caption_content,
    is_description_sentinel,
    is_tag_sentinel,
)
from pixlstash.db_models.operation import (
    STATUS_APPLIED,
    STATUS_SUPERSEDED,
    STATUS_UNDONE,
    TARGET_PICTURE,
)
from pixlstash.event_types import EventType
from pixlstash.pixl_logging import get_logger
from pixlstash.services.layout_move_service import (
    restore_location,
    rollback_applied_moves,
)
from pixlstash.services.project_membership_service import (
    picture_fallback_project_id,
)
from pixlstash.services.set_lock_service import (
    enforce_pictures_not_locked,
    enforce_set_not_locked,
    locked_set_ids,
)
from pixlstash.services.smart_sets import record_hand_edit
from pixlstash.services.stack_membership import expand_picture_ids_to_stacks
from pixlstash.stacking import normalize_stack_positions
from pixlstash.utils.caption_file_utils import read_caption_text, recorded_sidecar
from pixlstash.utils.image_processing.image_utils import ImageUtils
from pixlstash.utils.image_processing.orientation import (
    ROTATE_CW,
    read_orientation,
    rotate_orientation,
    write_orientation,
)
from pixlstash.utils.path_utils import resolve_path_within
from pixlstash.utils.service.label_ledger import MANUAL_MODEL_VERSION, UNKNOWN
from pixlstash.utils.service.smart_score_invalidation import (
    InteractiveRescoreRegistry,
    invalidate_on_anchor_change,
    invalidate_on_anomaly_change,
)
from pixlstash.utils.service.picture_stats import clear_stats_cache
from pixlstash.utils.service.scope_table import scope_id_subquery
from pixlstash.utils.service.tag_prediction_utils import (
    recompute_anomaly_tag_uncertainty,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from pixlstash.vault import Vault

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# Facets - the metadata scope DAM 1.2 makes reversible
# ---------------------------------------------------------------------------

FACET_TAGS = "tags"
# Who added each tag (``Tag.source``), ``{tag: source}`` for the rows that have
# one. A row missing from the map has no source. Its own facet, beside the tag
# names, so a confirm that only turns a tagger's tag into the person's is undone
# too, and so a row written before it existed is read back with no source. A
# value of ``None`` means the picture did not exist on that side.
FACET_TAG_SOURCES = "tag_sources"
FACET_TAG_PREDICTIONS = "tag_predictions"
FACET_DESCRIPTION = "description"
FACET_SCORE = "score"
# The owner's heart (``Picture.favourite``), beside the score.
FACET_FAVOURITE = "favourite"
FACET_SETS = "sets"
# Who put a picture in each smart set: ``{"<set id>": mark}``, where the mark
# is SMART_RULE (a ``smart_auto`` row), SMART_OWNER (a row the owner wrote) or
# SMART_REMOVED (no row, and listed in ``smart["removed"]``). A smart set the
# picture is neither in nor taken out of has no key, which diff_states records
# as SMART_OUT. Kept beside FACET_SETS so an undo of a hand edit gives the
# picture back to the rule instead of making it the owner's. diff_states keeps
# only the sets whose mark changed, so a replay leaves a smart set the
# operation did not touch alone. An older build skips this facet.
FACET_SMART_SETS = "smart_sets"
SMART_RULE = "rule"
SMART_OWNER = "owner"
SMART_REMOVED = "removed"
SMART_OUT = "out"
FACET_PROJECTS = "projects"
FACET_PROJECT_ID = "project_id"
FACET_CHARACTERS = "characters"
FACET_PENDING_CHARACTER_ID = "pending_character_id"
FACET_STACK = "stack"
# Key of a stored stack value: the stacks whose renumbered members the row left
# out, which the restore rebuilds (:func:`_resequence_stacks`). A stack value
# without it is written back as stored, as every older row is; older builds
# read only ``id``, ``name`` and ``position`` and ignore it.
# A cleared duplicate group's operation also keeps a copy of its verdict here,
# under ``"dedup_verdict"`` in one picture's stack value
# (``dedup_verdict_service._with_verdict``). A reader of stack values must
# expect and skip keys it does not know.
STACK_RESEQUENCE = "resequence"
FACET_DELETED = "deleted"
# The EXIF orientation tag, 1-8 (§21.5). The only facet whose applier writes a
# FILE, and it is reversible for the reason the rest are: the recorded value is
# the whole prior state, not a delta.
FACET_ORIENTATION = "orientation"
# Where the picture's FILE is (``Picture.file_path``), so the v1.11 layout
# engine's batch of moves is one Ctrl+Z (§4 of the release plan). The second
# facet whose applier writes to the filesystem, and reversible for the reason
# the orientation is: the recorded value is the whole prior state - a path - and
# putting a file back at a path it just came from loses nothing. Captured for
# every operation, so a move made by any recorded route is undoable, not only
# the engine's own.
FACET_LOCATION = "location"

FACETS = (
    FACET_TAGS,
    FACET_TAG_SOURCES,
    FACET_TAG_PREDICTIONS,
    FACET_DESCRIPTION,
    FACET_SCORE,
    FACET_FAVOURITE,
    FACET_SETS,
    FACET_SMART_SETS,
    FACET_PROJECTS,
    FACET_PROJECT_ID,
    FACET_CHARACTERS,
    FACET_PENDING_CHARACTER_ID,
    FACET_STACK,
    FACET_DELETED,
    FACET_ORIENTATION,
    FACET_LOCATION,
)

# Operation types the scrapheap lifecycle records. Named constants because the
# frontend keys its undo affordances off them and they are part of the API
# contract (docs/backend_architecture.md §21).
OP_SCRAPHEAP_MOVE = "pictures.scrapheap.move"
OP_SCRAPHEAP_RESTORE = "pictures.scrapheap.restore"

# Keep cover only (docs/design/keep-cover-only.md): a stack keeps its cover and
# every other live member is soft-deleted. Named `keep_cover_only`, never
# `squash`: in git that word means "merge without losing content", so a
# git-literate reader grepping it would assume this action loses nothing.
OP_STACK_KEEP_COVER_ONLY = "stack.keep_cover_only"
# Keep recipes only (#1315): the same collapse, moving only the copies that could
# be made again from their recipe.
OP_STACK_KEEP_RECIPES_ONLY = "stack.keep_recipes_only"

# The tag-review decisions (§21.2). Named for the same reason the scrapheap pair
# is: the frontend keys its icon/receipt affordances off the string.
OP_TAGS_CONFIRM = "pictures.tags.confirm"
OP_TAGS_REJECT = "pictures.tags.reject"

# In-place rotate (§21.5). ONE op_type for all three directions: the direction
# lives in the request and in the summary, never in the recorded state. The state
# stores the resulting orientation absolutely, which is what makes undo
# idempotent and lets it converge on a file something else has since turned.
OP_PICTURES_ROTATE = "pictures.rotate"

# HTTP status for "an undo target was permanently purged and cannot come back".
# 410 Gone, not 404: the picture demonstrably existed and was destroyed, and the
# operation row that named it is still there.
PURGED_STATUS_CODE = 410

# How many operations the API will ever return in one page.
MAX_LIST_LIMIT = 500

# The op types that send pictures to the Scrapheap. Their rows can also name
# pictures that stayed (a renumbered stack sibling, a kept cover), so the
# pictures lost are read from the recorded change, not from ``target_ids``.
SCRAPHEAPING_OP_TYPES = (
    OP_SCRAPHEAP_MOVE,
    OP_STACK_KEEP_COVER_ONLY,
    OP_STACK_KEEP_RECIPES_ONLY,
)

# How many pictures the undo notice can show, and the score that counts as high.
NOTICE_PREVIEW_LIMIT = 7
HIGH_SCORE = 4

# Facet -> the event this facet's restoration should announce. CHANGED_PICTURES
# is the catch-all the grid listens to; the tag/character events additionally
# refresh the sidebar counts.
_FACET_EVENTS = {
    FACET_TAGS: (EventType.CHANGED_TAGS, EventType.CHANGED_PICTURES),
    FACET_TAG_SOURCES: (EventType.CHANGED_TAGS,),
    FACET_TAG_PREDICTIONS: (EventType.CHANGED_TAGS, EventType.CHANGED_PICTURES),
    FACET_DESCRIPTION: (EventType.CHANGED_DESCRIPTIONS, EventType.CHANGED_PICTURES),
    FACET_SCORE: (EventType.CHANGED_PICTURES,),
    FACET_FAVOURITE: (EventType.CHANGED_PICTURES,),
    FACET_SETS: (EventType.CHANGED_PICTURES,),
    FACET_SMART_SETS: (EventType.CHANGED_PICTURES,),
    FACET_PROJECTS: (EventType.CHANGED_PICTURES,),
    FACET_PROJECT_ID: (EventType.CHANGED_PICTURES,),
    FACET_CHARACTERS: (EventType.CHANGED_CHARACTERS, EventType.CHANGED_PICTURES),
    FACET_PENDING_CHARACTER_ID: (EventType.CHANGED_CHARACTERS,),
    FACET_STACK: (EventType.CHANGED_PICTURES,),
    FACET_DELETED: (EventType.CHANGED_PICTURES,),
    FACET_LOCATION: (EventType.CHANGED_PICTURES,),
}


class OperationLogError(Exception):
    """Raised when an undo/redo request cannot be honoured as asked."""

    @property
    def detail(self) -> Union[str, dict]:
        """The HTTP ``detail`` a route answers with: the message itself."""
        return str(self)


class UndoNotLatestError(OperationLogError):
    """Raised when a named undo is not the newest reversible step.

    Undo is last-in-first-out, so an older step cannot be taken back while a
    newer one stands. The refusal says how to get back to it anyway, because a
    bare "stale" reads as "your data is gone" to someone who deleted by mistake
    and kept working: :attr:`detail` is a dict naming how many changes came
    after, the newest of them, and the pictures the step moved to the Scrapheap
    that are still there and can be restored without undoing anything.

    Args:
        log_message: The internal message, ids included, for logs.
        detail: The structured ``409`` body (``code: "undo_not_latest"``).
    """

    def __init__(self, log_message: str, detail: dict):
        super().__init__(log_message)
        self._detail = detail

    @property
    def detail(self) -> dict:
        """The structured HTTP ``detail``."""
        return self._detail


# ---------------------------------------------------------------------------
# State capture
# ---------------------------------------------------------------------------


def _normalize_ids(picture_ids: Iterable[Any]) -> list[int]:
    """Sorted, de-duplicated, positive int ids; non-numeric entries dropped."""
    ids: set[int] = set()
    for raw in picture_ids or ():
        try:
            value = int(raw)
        except (TypeError, ValueError):
            logger.warning(
                "operation_log: ignoring non-numeric picture id %r in target list",
                raw,
            )
            continue
        if value > 0:
            ids.add(value)
    return sorted(ids)


def _naive_utc_iso(value: Optional[datetime]) -> Optional[str]:
    """Serialise a ``deleted_at`` stamp for the recorded state.

    Records written by older versions hold naive-UTC ISO strings, so every value
    is normalised to that form: the same instant then compares equal across
    versions and across a commit boundary, and a capture does not look like a
    change just because one side carries an offset.
    """
    if value is None:
        return None
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value.isoformat()


def _parse_utc(value) -> Optional[datetime]:
    """Inverse of :func:`_naive_utc_iso` as an aware UTC value.

    Tolerant of a malformed stored value. The result is aware because the
    columns it is written back to (``UTCDateTime``) refuse a naive datetime.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value))
        except (TypeError, ValueError):
            logger.error(
                "operation_log: could not parse recorded deleted_at %r; restoring "
                "the picture without a retention stamp (it will never auto-purge "
                "until it is re-deleted)",
                value,
            )
            return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def capture_state_in_session(session: Session, picture_ids) -> dict[str, dict]:
    """Snapshot every reversible metadata facet of *picture_ids*.

    Args:
        session: Pre-opened DB session.
        picture_ids: Picture ids to snapshot. Missing ids are simply absent from
            the result (a picture created by the operation has no before-state).

    Returns:
        ``{"<picture_id>": {facet: value}}`` with string keys, so the structure
        round-trips through JSON unchanged.
    """
    ids = _normalize_ids(picture_ids)
    if not ids:
        return {}

    picture_scope = scope_id_subquery(
        session, ids, name="_pixlstash_operation_picture_ids"
    )
    state: dict[str, dict] = {}
    pictures = session.exec(select(Picture).where(Picture.id.in_(picture_scope))).all()
    for picture in pictures:
        if picture.id is None:
            continue
        state[str(int(picture.id))] = {
            FACET_DESCRIPTION: picture.description,
            FACET_SCORE: picture.score,
            FACET_FAVOURITE: bool(picture.favourite),
            FACET_PROJECT_ID: picture.project_id,
            FACET_PENDING_CHARACTER_ID: picture.pending_character_id,
            # Read from the COLUMN, never from the file. This capture runs twice
            # for every recorded operation over every affected picture, so
            # opening the file here would make a 2,700-row tag edit do 5,400 file
            # opens on the single DB writer thread. The column is a mirror kept
            # by ``apply_orientation`` and backfilled by
            # ``MissingOrientationFinder``.
            FACET_ORIENTATION: picture.orientation,
            FACET_LOCATION: picture.file_path,
            FACET_TAGS: [],
            FACET_TAG_SOURCES: {},
            FACET_TAG_PREDICTIONS: {},
            FACET_SETS: [],
            FACET_SMART_SETS: {},
            FACET_PROJECTS: [],
            FACET_CHARACTERS: {},
            FACET_STACK: {
                "id": picture.stack_id,
                "name": None,
                "position": picture.stack_position,
            },
            # The scrapheap lifecycle: the soft-delete flag and the retention
            # stamp travel together, because restoring one without the other
            # either loses the purge deadline or leaves a live picture carrying
            # a stale one.
            FACET_DELETED: {
                "deleted": bool(picture.deleted),
                "deleted_at": _naive_utc_iso(picture.deleted_at),
            },
        }
    if not state:
        return {}

    for picture_id, tag, source in session.exec(
        select(Tag.picture_id, Tag.tag, Tag.source).where(
            Tag.picture_id.in_(picture_scope)
        )
    ).all():
        entry = state[str(int(picture_id))]
        entry[FACET_TAGS].append(tag)
        if source is not None:
            entry[FACET_TAG_SOURCES][tag] = source

    for (
        picture_id,
        tag,
        model_version,
        confidence,
        status,
        predicted_at,
        label_state,
        label_source,
        labeled_at,
        label_model_version,
        label_confidence,
    ) in session.exec(
        select(
            TagPrediction.picture_id,
            TagPrediction.tag,
            TagPrediction.model_version,
            TagPrediction.confidence,
            TagPrediction.status,
            TagPrediction.predicted_at,
            TagPrediction.label_state,
            TagPrediction.label_source,
            TagPrediction.labeled_at,
            TagPrediction.label_model_version,
            TagPrediction.label_confidence,
        ).where(TagPrediction.picture_id.in_(picture_scope))
    ).all():
        state[str(int(picture_id))][FACET_TAG_PREDICTIONS][tag] = {
            # The tagger's own live fields. Captured so a row the operation itself
            # invented can be rebuilt on redo - never written back onto a row that
            # still exists (see :func:`_apply_tag_predictions`).
            "model_version": model_version,
            "confidence": confidence,
            # The human-decision fields: the review status and the label ledger.
            "status": status,
            "predicted_at": _naive_utc_iso(predicted_at),
            "label_state": label_state,
            "label_source": label_source,
            "labeled_at": _naive_utc_iso(labeled_at),
            "label_model_version": label_model_version,
            "label_confidence": label_confidence,
        }

    # A plain set stores JSON ``null`` here, which ``IS NOT NULL`` also matches.
    smart_sets = {
        set_id: smart
        for set_id, smart in session.exec(
            select(PictureSet.id, PictureSet.smart).where(PictureSet.smart.is_not(None))
        ).all()
        if smart
    }
    for picture_id, set_id, smart_auto in session.exec(
        select(
            PictureSetMember.picture_id,
            PictureSetMember.set_id,
            PictureSetMember.smart_auto,
        ).where(PictureSetMember.picture_id.in_(picture_scope))
    ).all():
        entry = state[str(int(picture_id))]
        entry[FACET_SETS].append(int(set_id))
        if set_id in smart_sets:
            entry[FACET_SMART_SETS][str(int(set_id))] = (
                SMART_RULE if smart_auto else SMART_OWNER
            )
    for set_id, smart in smart_sets.items():
        for picture_id in (smart or {}).get("removed") or []:
            entry = state.get(str(int(picture_id)))
            if entry is not None:
                entry[FACET_SMART_SETS].setdefault(str(int(set_id)), SMART_REMOVED)

    for picture_id, project_id in session.exec(
        select(PictureProjectMember.picture_id, PictureProjectMember.project_id).where(
            PictureProjectMember.picture_id.in_(picture_scope)
        )
    ).all():
        state[str(int(picture_id))][FACET_PROJECTS].append(int(project_id))

    for face_id, picture_id, character_id in session.exec(
        select(Face.id, Face.picture_id, Face.character_id).where(
            Face.picture_id.in_(picture_scope)
        )
    ).all():
        state[str(int(picture_id))][FACET_CHARACTERS][str(int(face_id))] = (
            int(character_id) if character_id is not None else None
        )

    # Stack names, so a dissolved stack can be recreated on undo rather than
    # leaving the picture pointing at a row that no longer exists.
    stack_ids = {
        entry[FACET_STACK]["id"]
        for entry in state.values()
        if entry[FACET_STACK]["id"] is not None
    }
    if stack_ids:
        stack_scope = scope_id_subquery(
            session, stack_ids, name="_pixlstash_operation_stack_ids"
        )
        names = dict(
            session.exec(
                select(PictureStack.id, PictureStack.name).where(
                    PictureStack.id.in_(stack_scope)
                )
            ).all()
        )
        for entry in state.values():
            stack_id = entry[FACET_STACK]["id"]
            if stack_id is not None:
                entry[FACET_STACK]["name"] = names.get(stack_id)

    for entry in state.values():
        entry[FACET_TAGS].sort()
        entry[FACET_SETS].sort()
        entry[FACET_PROJECTS].sort()

    return state


def diff_states(
    before: dict[str, dict], after: dict[str, dict]
) -> tuple[dict[str, dict], dict[str, dict]]:
    """Reduce two full snapshots to only the facets that differ.

    A picture whose facets are all unchanged disappears from both sides, so an
    endpoint that ran but changed nothing records no operation at all.

    Args:
        before: Snapshot taken before the mutation.
        after: Snapshot taken after it.

    Returns:
        ``(before_delta, after_delta)`` - same keys on both sides, each mapping a
        picture id to only its changed facets. A facet missing on one side (the
        picture did not exist yet, or no longer does) is recorded as ``None`` so
        the applier can tell "unchanged" from "absent".
    """
    before_delta: dict[str, dict] = {}
    after_delta: dict[str, dict] = {}
    for picture_id in sorted(set(before) | set(after), key=int):
        old = before.get(picture_id)
        new = after.get(picture_id)
        if old is None and new is None:
            continue
        changed_old: dict[str, Any] = {}
        changed_new: dict[str, Any] = {}
        for facet in FACETS:
            old_value = None if old is None else old.get(facet)
            new_value = None if new is None else new.get(facet)
            if old_value == new_value:
                continue
            if (
                facet == FACET_SMART_SETS
                and old_value is not None
                and new_value is not None
            ):
                old_value, new_value = _changed_smart_marks(old_value, new_value)
            changed_old[facet] = old_value
            changed_new[facet] = new_value
        if changed_old or changed_new:
            before_delta[picture_id] = changed_old
            after_delta[picture_id] = changed_new
    return before_delta, after_delta


def _changed_smart_marks(old: dict, new: dict) -> tuple[dict, dict]:
    """Keep only the smart sets whose mark differs, a missing one as SMART_OUT."""
    keys = sorted(
        (key for key in set(old) | set(new) if old.get(key) != new.get(key)),
        key=int,
    )
    return (
        {key: old.get(key, SMART_OUT) for key in keys},
        {key: new.get(key, SMART_OUT) for key in keys},
    )


# ---------------------------------------------------------------------------
# Recording
# ---------------------------------------------------------------------------


# A summary is either a fixed sentence or a ``(before_delta, after_delta) -> str``
# builder evaluated once the diff is known. The callable form exists for handlers
# whose real target count is not knowable at call time - a bulk soft-delete that
# skips locked pictures, or a "restore everything" that never named an id.
SummarySpec = Union[str, Callable[[dict, dict], Optional[str]], None]


SERVER_BATCH_ID_PREFIX = "srv-"
"""Namespace for a batch id the *server* minted.

A batch id can also arrive from a client - the ``cli-`` shape, validated at
both request boundaries (the ``X-Operation-Batch-Id`` header in
``utils/request_origin.py``, the dedup verdict body field in
``routes/dedup.py``) - and the two must be distinguishable in the log: an
un-namespaced id makes a client-supplied grouping key indistinguishable from a
server-minted one, so a client could graft its rows into what reads as a
server batch. Every minting site in the backend goes through
:func:`new_batch_id`.
"""


def new_batch_id() -> str:
    """Return a fresh opaque batch id grouping one bulk action's operations."""
    return f"{SERVER_BATCH_ID_PREFIX}{uuid.uuid4().hex}"


def lifecycle_split(state: dict[str, dict]) -> tuple[list[int], list[int]]:
    """Split *state* into the pictures it scrapheaps and the ones it restores.

    Args:
        state: A recorded (already-diffed) state - the side about to be written.

    Returns:
        ``(scrapheaped_ids, restored_ids)``: pictures whose :data:`FACET_DELETED`
        target value is ``True`` and ``False`` respectively. Pictures the state
        does not move in or out of the scrapheap appear in neither list.
    """
    scrapheaped: list[int] = []
    restored: list[int] = []
    for picture_id, facets in (state or {}).items():
        lifecycle = (facets or {}).get(FACET_DELETED)
        if not isinstance(lifecycle, dict):
            continue
        (scrapheaped if lifecycle.get("deleted") else restored).append(int(picture_id))
    return sorted(scrapheaped), sorted(restored)


def _pictures(count: int) -> str:
    return f"{count} picture" if count == 1 else f"{count} pictures"


def scrapheap_move_summary(before: dict, after: dict) -> Optional[str]:
    """Build ``Moved 5 pictures to the Scrapheap`` from the recorded diff.

    Counting the diff rather than the request is what makes the sentence true:
    a bulk soft-delete silently skips pictures frozen by a locked set and
    already-scrapheaped ones, and neither shows up in the recorded change.
    """
    moved, _restored = lifecycle_split(after)
    if not moved:
        return None
    return f"Moved {_pictures(len(moved))} to the Scrapheap"


def scrapheap_restore_summary(before: dict, after: dict) -> Optional[str]:
    """Build ``Restored 5 pictures from the Scrapheap`` from the recorded diff."""
    _moved, restored = lifecycle_split(after)
    if not restored:
        return None
    return f"Restored {_pictures(len(restored))} from the Scrapheap"


def keep_cover_only_summary(stack_count: int, moved_count: int) -> str:
    """Build ``Kept the cover of 3 stacks · 7 pictures to the Scrapheap``.

    A plain string, built from the collapse **plan** rather than from the diff
    like :func:`scrapheap_move_summary` is. The plan is already the filtered
    truth here: skipped stacks (a locked-set member, a character link that
    lives only on a copy) are not in it, so both figures are counted directly
    and neither is derived by subtracting one query's answer from another's.

    The sentence names what you keep *and* what moves, mirroring the confirm
    dialog's title/button pairing, and it deliberately claims no space was
    freed, because a soft delete frees none.

    Args:
        stack_count: Stacks actually collapsed.
        moved_count: Pictures actually soft-deleted to the Scrapheap.
    """
    stacks = f"{stack_count} stack" if stack_count == 1 else f"{stack_count} stacks"
    return f"Kept the cover of {stacks} · {_pictures(moved_count)} to the Scrapheap"


def keep_recipes_only_summary(stack_count: int, moved_count: int) -> str:
    """Build ``Kept recipes only for 3 stacks · 7 pictures to the Scrapheap``.

    Same construction and the same rules as :func:`keep_cover_only_summary`.
    """
    stacks = f"{stack_count} stack" if stack_count == 1 else f"{stack_count} stacks"
    return f"Kept recipes only for {stacks} · {_pictures(moved_count)} to the Scrapheap"


def request_context(request, *, fallback_batch_id: Optional[str] = None) -> dict:
    """Actor + WS-envelope provenance + gesture batch, read from the request.

    Call this **in the handler**, on the request's own task. The values are then
    passed explicitly down to the recorder and, later, into the WS event ``data``
    dict - the §15 threading rule: the ``origin_client_id`` contextvar is dead on
    the DB worker thread and on the broadcaster's loop, so nothing downstream may
    read it.

    ``batch_id`` comes from the client's ``X-Operation-Batch-Id`` header, already
    validated by ``OriginClientMiddleware`` (``cli-`` namespace, bounded length,
    safe charset; a malformed header is ignored, never a 500). It is a *grouping
    hint*: one user gesture that fans out into several requests stamps them all
    with the same id, so the whole gesture becomes one undo unit (§21.2).
    Grouping never widens what an operation may touch and ``/operations*`` is
    OWNER_ONLY, so a caller can only regroup its own history.

    Args:
        request: The FastAPI request (duck-typed; only ``request.state`` is used).
        fallback_batch_id: Batch id to use when the caller sent no usable header -
            for a handler that is a bulk action in its own right and mints a
            server-side batch id (``srv-…``) regardless.

    Returns:
        ``{"actor", "source", "origin_client_id", "batch_id"}``, ready to splat
        into :func:`run_recorded_metadata_task`. ``source`` is ``"ui"`` when the
        caller identified itself with an ``X-Client-Id`` (an in-app action) and
        ``"external"`` otherwise, mirroring the envelope's own default.
    """
    state = getattr(request, "state", None)
    user_id = getattr(state, "auth_user_id", None)
    origin_client_id = getattr(state, "origin_client_id", None)
    return {
        "actor": str(user_id) if user_id is not None else None,
        "source": "ui" if origin_client_id else "external",
        "origin_client_id": origin_client_id,
        "batch_id": getattr(state, "operation_batch_id", None) or fallback_batch_id,
    }


def record_operation_in_session(
    session: Session,
    *,
    op_type: str,
    before: dict[str, dict],
    after: dict[str, dict],
    actor: Optional[str] = None,
    source: str = "external",
    origin_client_id: Optional[str] = None,
    batch_id: Optional[str] = None,
    summary: SummarySpec = None,
    undoable: bool = True,
    target_type: str = TARGET_PICTURE,
    empty_diff_target_ids: Optional[Iterable[Any]] = None,
    commit: bool = True,
) -> Optional[Operation]:
    """Append one operation row for the diff between two snapshots.

    Args:
        session: Pre-opened DB session.
        op_type: Dotted verb naming the change (``"pictures.tags"``).
        before: Full or already-diffed before snapshot.
        after: The matching after snapshot.
        actor: Who performed the change (user id as a string).
        source: WS-envelope source, passed in explicitly by the caller.
        origin_client_id: WS-envelope per-tab origin, likewise explicit.
        batch_id: Group id when this row is part of a bulk action.
        summary: Short human sentence for the undo toast / activity feed, or a
            ``(before_delta, after_delta) -> str | None`` builder evaluated here,
            once the real extent of the change is known (see :data:`SummarySpec`).
        undoable: ``False`` records the change for audit without offering undo
            (the DAM 1.2 rule for file-mutating operations).
        target_type: Kind of object the target ids refer to.
        empty_diff_target_ids: Normally an empty diff records nothing (a no-op
            endpoint must not consume a Ctrl+Z). Pass the affected ids here for
            an operation whose *entire* reversible state lives outside the
            picture facets - the dedup keep-separate verdict is the case in
            point - and the row is recorded anyway, with empty before/after
            payloads and these target ids, so undo/redo still find it and its
            registered post-restore hook performs the whole restore. Ignored
            when the diff is non-empty.
        commit: Commit the mutation and operation row before returning. Recorded
            wrappers pass ``False`` so serialization also remains inside their
            transaction; direct domain services retain the historical default.

    Returns:
        The persisted :class:`Operation`, or ``None`` when nothing changed and
        no ``empty_diff_target_ids`` were declared.
    """
    before_delta, after_delta = diff_states(before, after)
    forced_target_ids: Optional[list[int]] = None
    if not before_delta and not after_delta:
        if empty_diff_target_ids is None:
            return None
        forced_target_ids = _normalize_ids(empty_diff_target_ids)

    if callable(summary):
        try:
            summary = summary(before_delta, after_delta)
        except Exception:
            logger.exception(
                "operation_log: summary builder for %s failed over %d changed "
                "picture(s); recording the operation without a summary",
                op_type,
                len(after_delta),
            )
            summary = None

    target_ids = forced_target_ids
    if target_ids is None:
        target_ids = sorted(
            {int(pid) for pid in after_delta} | {int(pid) for pid in before_delta}
        )
        # After the summary and target ids, which keep naming every picture
        # whose position moved: only the stored state drops the renumbers.
        before_delta, after_delta = _slim_stack_renumbers(
            before, after, before_delta, after_delta
        )

    return _append_operation_row(
        session,
        op_type=op_type,
        target_type=target_type,
        target_ids=target_ids,
        before_payload=before_delta,
        after_payload=after_delta,
        actor=actor,
        source=source,
        origin_client_id=origin_client_id,
        batch_id=batch_id,
        summary=summary,
        undoable=undoable,
        commit=commit,
    )


def _members_by_stack(state: dict[str, dict]) -> dict[int, list[str]]:
    """Group the picture ids of *state* by the stack their stack facet names."""
    members: dict[int, list[str]] = {}
    for picture_id, facets in state.items():
        stack = (facets or {}).get(FACET_STACK)
        if isinstance(stack, dict) and stack.get("id") is not None:
            members.setdefault(int(stack["id"]), []).append(picture_id)
    return members


def _stack_position_key(state: dict[str, dict], picture_id: str) -> tuple:
    """Sort key of a member in the stack order (unset positions last, then id)."""
    position = state[picture_id][FACET_STACK].get("position")
    return (position is None, position or 0, int(picture_id))


def _restore_rebuilds_stack(
    dropped: set[str],
    from_state: dict[str, dict],
    to_state: dict[str, dict],
    stack_entries: set[str],
    from_members: list[str],
    to_members: list[str],
) -> bool:
    """Whether restoring without *dropped* puts the stack back exactly.

    Runs the order :func:`_resequence_stacks` builds on a restore over the
    snapshots: pinned members at their recorded positions, the others in their
    order on the *from* side, then the live-before-deleted rule of
    ``normalize_stack_positions``. The result must equal every member's
    position on the *to* side. The stack also needs a kept entry that joins or
    leaves it, because that entry carries the :data:`STACK_RESEQUENCE` marker
    the restore acts on. *stack_entries* holds the ids whose stored value on
    the *to* side is a stack value; only this stack's members are looked up in
    it, so a call costs the stack's size, not the operation's.
    """
    written = {
        picture_id
        for picture_id in (*from_members, *to_members)
        if picture_id in stack_entries and picture_id not in dropped
    }
    if written.isdisjoint(from_members) and written.isdisjoint(to_members):
        return False
    pinned = [
        (to_state[picture_id][FACET_STACK].get("position"), int(picture_id))
        for picture_id in to_members
        if picture_id in written
    ]
    free = sorted(
        (picture_id for picture_id in from_members if picture_id not in written),
        key=lambda picture_id: _stack_position_key(from_state, picture_id),
    )
    order = [str(pid) for pid in _stack_order([int(pid) for pid in free], pinned)]
    if any(FACET_DELETED not in to_state.get(pid, {}) for pid in order):
        return False
    order.sort(key=lambda pid: bool(to_state[pid][FACET_DELETED].get("deleted")))
    rebuilt = {pid: index for index, pid in enumerate(order)}
    expected = {pid: to_state[pid][FACET_STACK].get("position") for pid in to_members}
    return rebuilt == expected


def _slim_stack_renumbers(
    before: dict[str, dict],
    after: dict[str, dict],
    before_delta: dict[str, dict],
    after_delta: dict[str, dict],
) -> tuple[dict[str, dict], dict[str, dict]]:
    """Drop the entries of stack members an operation only renumbered.

    ``normalize_stack_positions`` shifts every member of a stack a write
    touched, so one picture moved out of a large stack used to store an entry
    for each sibling. :func:`_resequence_stacks` rebuilds those shifts on a
    restore. An entry is dropped only when its sole change is the position
    within the same stack and replaying the slimmed state, in both directions,
    reproduces every captured member's position exactly. Each kept stack value
    that joins or leaves a slimmed stack names it under
    :data:`STACK_RESEQUENCE`, so the restore rebuilds that stack and writes
    every other stack back as stored. A stack whose order the restore would
    rebuild differently keeps its full entries and gets no marker.

    Args:
        before: The before snapshot as passed to the recorder.
        after: The matching after snapshot.
        before_delta: The diffed before state.
        after_delta: The diffed after state.

    Returns:
        ``(before_delta, after_delta)`` without the rebuilt entries, with the
        marker on the kept stack values.
    """
    renumbered: dict[int, set[str]] = {}
    for picture_id, old in before_delta.items():
        new = after_delta.get(picture_id) or {}
        if set(old) != {FACET_STACK} or set(new) != {FACET_STACK}:
            continue
        old_stack, new_stack = old[FACET_STACK], new[FACET_STACK]
        if not isinstance(old_stack, dict) or not isinstance(new_stack, dict):
            continue
        stack_id = old_stack.get("id")
        if (
            stack_id is None
            or stack_id != new_stack.get("id")
            or old_stack.get("name") != new_stack.get("name")
        ):
            continue
        renumbered.setdefault(int(stack_id), set()).add(picture_id)
    if not renumbered:
        return before_delta, after_delta

    before_members = _members_by_stack(before)
    after_members = _members_by_stack(after)
    before_entries, after_entries = (
        {
            picture_id
            for picture_id, facets in delta.items()
            if isinstance(facets.get(FACET_STACK), dict)
        }
        for delta in (before_delta, after_delta)
    )
    dropped: set[str] = set()
    slimmed: set[int] = set()
    for stack_id, picture_ids in renumbered.items():
        members_after = after_members.get(stack_id, [])
        members_before = before_members.get(stack_id, [])
        if _restore_rebuilds_stack(
            picture_ids, after, before, before_entries, members_after, members_before
        ) and _restore_rebuilds_stack(
            picture_ids, before, after, after_entries, members_before, members_after
        ):
            dropped |= picture_ids
            slimmed.add(stack_id)
    if not dropped:
        return before_delta, after_delta
    return (
        _mark_resequenced(before_delta, after_delta, dropped, slimmed),
        _mark_resequenced(after_delta, before_delta, dropped, slimmed),
    )


def _mark_resequenced(
    to_delta: dict[str, dict],
    from_delta: dict[str, dict],
    dropped: set[str],
    slimmed: set[int],
) -> dict[str, dict]:
    """*to_delta* without *dropped*, each stack value naming the slimmed stacks it touches.

    A picture touches a stack it is written into (*to_delta*) or moved off
    (*from_delta*, the side the restore starts from). The values are copied, so
    the snapshots the caller still holds are not changed.
    """
    kept: dict[str, dict] = {}
    for picture_id, facets in to_delta.items():
        if picture_id in dropped:
            continue
        stack = facets.get(FACET_STACK)
        if isinstance(stack, dict):
            origin = (from_delta.get(picture_id) or {}).get(FACET_STACK)
            touched = {stack.get("id")}
            if isinstance(origin, dict):
                touched.add(origin.get("id"))
            marked = sorted(slimmed.intersection(touched))
            if marked:
                facets = {**facets, FACET_STACK: {**stack, STACK_RESEQUENCE: marked}}
        kept[picture_id] = facets
    return kept


def _latest_undoable(session: Session) -> Optional[Operation]:
    """The newest applied undoable operation, or ``None`` when there is none."""
    return session.exec(
        select(Operation)
        .where(Operation.status == STATUS_APPLIED)
        .where(Operation.undoable.is_(True))
        .order_by(Operation.id.desc())
        .limit(1)
    ).first()


def enforce_batch_is_latest(session: Session, batch_id: Optional[str]) -> None:
    """Refuse to add to a batch once another change is newer than it.

    Undo takes a batch only while it is whole at the top of the applied history
    (:func:`_enforce_latest_undo_unit`). A gesture sent as several requests
    shares one batch id, so a request arriving after another undoable change
    would split the batch around that change and leave neither undoable. A
    batch with no applied rows yet is new and always accepted.

    Args:
        session: Pre-opened DB session, inside the writer task about to record.
        batch_id: The batch the new row would join, or ``None``.

    Raises:
        HTTPException: ``409`` when the batch has applied rows but the newest
            applied undoable operation is not one of them.
    """
    if batch_id is None:
        return
    latest = _latest_undoable(session)
    if latest is None or latest.batch_id == batch_id:
        return
    joined = session.exec(
        select(Operation.id)
        .where(Operation.batch_id == batch_id)
        .where(Operation.status == STATUS_APPLIED)
        .where(Operation.undoable.is_(True))
        .limit(1)
    ).first()
    if joined is None:
        return
    logger.info(
        "operation_log: refused to add to batch %s; operation %s is newer",
        batch_id,
        latest.id,
    )
    raise HTTPException(
        status_code=409,
        detail=(
            "Another change was saved while this action was running, so it "
            "stopped here; what it already did can still be undone"
        ),
    )


def _append_operation_row(
    session: Session,
    *,
    op_type: str,
    target_type: str,
    target_ids: list[int],
    before_payload: dict,
    after_payload: dict,
    actor: Optional[str],
    source: str,
    origin_client_id: Optional[str],
    batch_id: Optional[str],
    summary: Optional[str],
    undoable: bool,
    commit: bool,
) -> Operation:
    """Insert one ``Operation`` row, superseding the redo stack first.

    Shared by the picture-diff recorder and :func:`record_payload_operation_in_session`,
    so a non-picture operation invalidates redo exactly as a picture one does.

    Raises:
        HTTPException: ``409`` from :func:`enforce_batch_is_latest`.
    """
    if undoable:
        enforce_batch_is_latest(session, batch_id)
    # A new operation invalidates the redo stack: anything previously undone can
    # no longer be replayed onto a history that has moved on. The rows stay -
    # this is an append-only audit log - only their status marker advances.
    superseded = session.exec(
        select(Operation).where(Operation.status == STATUS_UNDONE)
    ).all()
    for stale in superseded:
        stale.status = STATUS_SUPERSEDED
        session.add(stale)

    operation = Operation(
        batch_id=batch_id,
        created_at=datetime.now(timezone.utc),
        actor=actor,
        op_type=op_type,
        target_type=target_type,
        target_ids=json.dumps(target_ids),
        target_count=len(target_ids),
        before_state=json.dumps(before_payload),
        after_state=json.dumps(after_payload),
        source=source,
        origin_client_id=origin_client_id,
        undoable=bool(undoable),
        status=STATUS_APPLIED,
        summary=summary,
    )
    session.add(operation)
    session.flush()
    if commit:
        session.commit()
    session.refresh(operation)
    logger.info(
        "operation_log: recorded %s id=%s batch=%s targets=%d undoable=%s",
        op_type,
        operation.id,
        batch_id,
        len(target_ids),
        undoable,
    )
    return operation


def record_payload_operation_in_session(
    session: Session,
    *,
    op_type: str,
    target_type: str,
    before: dict,
    after: dict,
    summary: str,
    actor: Optional[str] = None,
    source: str = "external",
    origin_client_id: Optional[str] = None,
    batch_id: Optional[str] = None,
) -> Operation:
    """Append one operation whose before/after are NOT picture facets.

    For a domain whose reversible state is its own payload (the tag-group map).
    The caller has already computed the changed payload and must only call this
    when it is non-empty; a no-op records nothing. ``_restore`` never feeds such
    a row to :func:`apply_state_in_session`; its registered post-restore hook
    writes the payload back.

    Args:
        session: The caller's session; the row commits with the caller's change.
        op_type: Dotted verb, registered with :func:`register_post_restore_hook`.
        target_type: Kind of object (never :data:`TARGET_PICTURE` here).
        before: JSON-serialisable state before the change (undo writes it back).
        after: JSON-serialisable state after the change (redo writes it back).
        summary: Human sentence for the undo toast.
    """
    return _append_operation_row(
        session,
        op_type=op_type,
        target_type=target_type,
        target_ids=[],
        before_payload=before,
        after_payload=after,
        actor=actor,
        source=source,
        origin_client_id=origin_client_id,
        batch_id=batch_id,
        summary=summary,
        undoable=True,
        commit=False,
    )


def run_recorded_metadata_task(
    vault: "Vault",
    work: Callable[..., Any],
    *args,
    op_type: str,
    picture_ids,
    actor: Optional[str] = None,
    source: str = "external",
    origin_client_id: Optional[str] = None,
    batch_id: Optional[str] = None,
    summary: SummarySpec = None,
    undoable: bool = True,
    expand_stacks: bool = False,
    expand_stacks_include_deleted: bool = False,
    resolve_picture_ids: Optional[Callable[[Session], Iterable[Any]]] = None,
    **kwargs,
) -> tuple[Any, Optional[dict]]:
    """Run a metadata mutation on the DB queue and record it in one task.

    Drop-in replacement for ``vault.db.run_task(work, *args)`` at a metadata
    mutation site: the surrounding snapshot/diff/record work happens on the same
    session, in the same queue slot, so no concurrent write can slip between the
    snapshot and the mutation.

    Args:
        vault: The vault owning the DB work queue.
        work: The existing ``(session, *args) -> result`` mutation callable.
        *args: Positional arguments forwarded to *work* after the session.
        op_type: Dotted verb naming the change.
        picture_ids: The pictures the mutation may touch.
        actor: Who is performing the change.
        source: WS-envelope source, read from the request by the caller.
        origin_client_id: WS-envelope per-tab origin, likewise.
        batch_id: Group id when this call is one step of a bulk action.
        summary: Short human sentence for the undo toast, or a
            ``(before_delta, after_delta) -> str | None`` builder (:data:`SummarySpec`).
        undoable: ``False`` records for audit only.
        expand_stacks: Snapshot the whole stack of every target picture, for
            mutations that are stack-atomic (project/set membership).
        expand_stacks_include_deleted: With *expand_stacks*, also pull in
            soft-deleted stack members. The scrapheap operations need it because
            ``normalize_stack_positions`` renumbers deleted members too, and the
            recorder can only leave out a renumber it saw the restore rebuild.
        resolve_picture_ids: Optional ``(session) -> ids`` run **before** the
            mutation, on the mutation's own session, for handlers whose targets
            are not knowable from the request alone - a request addressed by face
            id, or a replace-all that evicts members it was never told about. Its
            result is unioned with *picture_ids*; without it those pictures fall
            outside the snapshot and the operation records a half-change that
            undo could not fully reverse.
        **kwargs: Keyword arguments forwarded to *work*.

    Returns:
        ``(work_result, operation_dict_or_None)``.
    """

    def _task(session: Session):
        commit_guard_installed = False

        def _forbid_callback_commit(_session) -> None:
            raise RuntimeError(
                "A recorded metadata callback attempted to commit independently"
            )

        try:
            # Before ``work``: a callback may change files (a rotate turns the
            # original), and the rollback after a refused append restores only
            # the database.
            if undoable:
                enforce_batch_is_latest(session, batch_id)
            ids = _normalize_ids(picture_ids)
            if resolve_picture_ids is not None:
                ids = _normalize_ids([*ids, *(resolve_picture_ids(session) or ())])
            if expand_stacks and ids:
                ids = _normalize_ids(
                    expand_picture_ids_to_stacks(
                        session, ids, include_deleted=expand_stacks_include_deleted
                    )
                )
            before = capture_state_in_session(session, ids)
            # Prevent a newly-added callback (or a helper it calls) from quietly
            # reintroducing the split transaction this wrapper exists to avoid.
            # Raising in before_commit leaves the transaction open, so the
            # rollback below can still erase every pending domain write.
            sa_event.listen(session, "before_commit", _forbid_callback_commit)
            commit_guard_installed = True
            result = work(session, *args, **kwargs)
            after = capture_state_in_session(session, ids)
            operation = record_operation_in_session(
                session,
                op_type=op_type,
                before=before,
                after=after,
                actor=actor,
                source=source,
                origin_client_id=origin_client_id,
                batch_id=batch_id,
                summary=summary,
                undoable=undoable,
                commit=False,
            )
            serialized = serialize(operation) if operation is not None else None
            sa_event.remove(session, "before_commit", _forbid_callback_commit)
            commit_guard_installed = False
            session.commit()
            return result, serialized
        except BaseException:
            # The wrapper owns the only transaction boundary. Capture, domain
            # mutation, diff/JSON construction, Operation insertion and receipt
            # serialization either all succeed or none of them survive.
            if commit_guard_installed:
                sa_event.remove(session, "before_commit", _forbid_callback_commit)
            session.rollback()
            raise

    return vault.db.run_task(_task)


# ---------------------------------------------------------------------------
# Applying a recorded state (undo / redo)
# ---------------------------------------------------------------------------


def _apply_tags(session: Session, picture_id: int, tags, sources=None) -> set[str]:
    """Make the picture's tag rows match the recorded tag names.

    Args:
        session: Active DB session.
        picture_id: The picture to restore.
        tags: The recorded tag names.
        sources: The recorded :data:`FACET_TAG_SOURCES` value of the same side, or
            ``None`` when the operation recorded none. A row put back takes its
            source from it; without it the row has no source, as every row written
            back by an operation recorded before the facet existed.

    Returns:
        The tags added or removed, sentinels excluded.
    """
    wanted = {str(tag) for tag in tags or []}
    existing = {
        row.tag: row
        for row in session.exec(select(Tag).where(Tag.picture_id == picture_id)).all()
    }
    for tag, row in existing.items():
        if tag not in wanted:
            session.delete(row)
    for tag in sorted(wanted - set(existing)):
        source = sources.get(tag) if isinstance(sources, dict) else None
        session.add(Tag(picture_id=picture_id, tag=tag, source=source))
    return {tag for tag in wanted ^ set(existing) if not is_tag_sentinel(tag)}


def _apply_tag_sources(session: Session, picture_id: int, sources) -> bool:
    """Write the recorded source back onto each tag row the picture has.

    The map holds every row that had a source, so a row missing from it gets
    none. A row the map names but the picture no longer has is left to
    :func:`_apply_tags`, which puts it back with the same map. Returns whether a
    row changed.
    """
    wrote = False
    for row in session.exec(select(Tag).where(Tag.picture_id == picture_id)).all():
        source = sources.get(row.tag)
        if row.source != source:
            row.source = source
            session.add(row)
            wrote = True
    return wrote


def _apply_tag_predictions(session: Session, picture_id: int, predictions) -> None:
    """Restore the picture's prediction rows and their human-label ledger.

    Two rules keep this from rolling back work the operation never did:

    1. **The tagger's live fields are not written back onto a surviving row.**
       ``model_version`` / ``confidence`` belong to the model, and no human
       decision moves them, so restoring them could only revert a *tagger* run
       that happened after the operation. They are used solely to rebuild a row
       the recorded state has and the DB no longer does (a redo re-creating the
       synthetic row its undo deleted).
    2. **Only a synthetic ``manual`` row is deleted when the state omits it.**
       A user decision is the one thing that can *create* a prediction row
       (``record_human_label`` invents a ``model_version='manual'`` row for a tag
       the tagger never predicted), so that is the only kind an undo may remove.
       A real tagger row written since the recording is left alone and logged -
       deleting it would silently discard model output nobody asked to revert.

    Args:
        session: Pre-opened DB session; the caller commits.
        picture_id: Picture whose prediction rows are being restored.
        predictions: The recorded ``{tag: {field: value}}`` map for this picture.
    """
    if not isinstance(predictions, dict):
        return
    existing = {
        row.tag: row
        for row in session.exec(
            select(TagPrediction).where(TagPrediction.picture_id == picture_id)
        ).all()
    }
    for tag, fields in predictions.items():
        if not isinstance(fields, dict):
            logger.warning(
                "operation_log: recorded prediction state for tag %r on picture %d "
                "is %s, not a mapping; it cannot be restored",
                tag,
                picture_id,
                type(fields).__name__,
            )
            continue
        row = existing.get(tag)
        if row is None:
            row = TagPrediction(
                picture_id=picture_id,
                tag=tag,
                confidence=float(fields.get("confidence") or 0.0),
                model_version=str(fields.get("model_version") or MANUAL_MODEL_VERSION),
                predicted_at=_parse_utc(fields.get("predicted_at")),
            )
        row.status = fields.get("status") or "PENDING"
        row.label_state = fields.get("label_state") or UNKNOWN
        row.label_source = fields.get("label_source")
        row.labeled_at = _parse_utc(fields.get("labeled_at"))
        row.label_model_version = fields.get("label_model_version")
        label_confidence = fields.get("label_confidence")
        row.label_confidence = (
            float(label_confidence) if label_confidence is not None else None
        )
        session.add(row)

    kept: list[str] = []
    for tag, row in existing.items():
        if tag in predictions:
            continue
        if row.model_version == MANUAL_MODEL_VERSION:
            session.delete(row)
        else:
            kept.append(tag)
    if kept:
        logger.info(
            "operation_log: picture %d has %d tagger prediction row(s) written "
            "since this operation was recorded (%s); they are left in place "
            "because only the synthetic 'manual' rows a human decision creates "
            "may be removed by an undo",
            picture_id,
            len(kept),
            ", ".join(sorted(kept)[:10]),
        )


def _alive_ids(session: Session, model, ids: set[int]) -> set[int]:
    """Return the ids in ``ids`` whose ``model`` row still exists.

    A set, project or person deleted after an operation was recorded is gone
    from its table, and its member rows went with it. Writing the recorded id
    back would fail the foreign key, so the undo or redo skips that part, the
    same way it skips a picture or a face that no longer exists.
    """
    if not ids:
        return set()
    return {
        int(row_id)
        for row_id in session.exec(select(model.id).where(model.id.in_(ids))).all()
    }


def _note_skip(
    skipped: Optional[dict], kind: str, item_id: int, target_id=None
) -> None:
    """Count one part of a restore that was not written back.

    ``skipped`` maps a kind to the items skipped (pictures or faces) and the
    deleted targets they named, for :func:`_skipped_summary`. ``picture``,
    ``face``, ``set``, ``project``, ``person`` and ``pending`` had nothing left
    to write to; a ``description`` was written since.
    """
    if skipped is None:
        return
    entry = skipped.setdefault(kind, {"items": set(), "targets": set()})
    entry["items"].add(int(item_id))
    if target_id is not None:
        entry["targets"].add(int(target_id))


def _skipped_summary(skipped: dict) -> list[dict]:
    """List what a restore skipped, one entry per kind, in a fixed order.

    Each entry gives the kind, how many items it skipped and the deleted
    targets they named. The client adds the entries of every step up and words
    them, so two steps that each skipped one picture read as two.
    """
    return [
        {
            "kind": kind,
            "count": len(skipped[kind]["items"]),
            "target_ids": sorted(skipped[kind]["targets"]),
        }
        for kind in (
            "picture",
            "face",
            "set",
            "project",
            "person",
            "pending",
            "description",
        )
        if kind in skipped
    ]


def _apply_sets(
    session: Session, picture_id: int, set_ids, skipped: Optional[dict] = None
) -> bool:
    """Put back a picture's sets. Returns whether any membership changed."""
    wanted = {int(sid) for sid in set_ids or []}
    existing = {
        int(row.set_id): row
        for row in session.exec(
            select(PictureSetMember).where(PictureSetMember.picture_id == picture_id)
        ).all()
    }
    wrote = False
    for set_id, row in existing.items():
        if set_id not in wanted:
            session.delete(row)
            wrote = True
    to_add = wanted - set(existing)
    alive = _alive_ids(session, PictureSet, to_add)
    for set_id in sorted(to_add):
        if set_id not in alive:
            logger.warning(
                "operation_log: set %d no longer exists; picture %d is not put "
                "back in it",
                set_id,
                picture_id,
            )
            _note_skip(skipped, "set", picture_id, set_id)
            continue
        session.add(PictureSetMember(set_id=set_id, picture_id=picture_id))
        wrote = True
    return wrote


def _smart_mark_in_session(session: Session, set_id: int, picture_id: int) -> str:
    """A picture's FACET_SMART_SETS mark in one smart set as it is now."""
    row = session.exec(
        select(PictureSetMember).where(
            PictureSetMember.set_id == set_id,
            PictureSetMember.picture_id == picture_id,
        )
    ).first()
    if row is not None:
        return SMART_RULE if row.smart_auto else SMART_OWNER
    picture_set = session.get(PictureSet, set_id)
    removed = ((picture_set.smart if picture_set else None) or {}).get("removed")
    return SMART_REMOVED if picture_id in (removed or []) else SMART_OUT


def _apply_smart_sets(
    session: Session, picture_id: int, marks, skipped: Optional[dict] = None
) -> bool:
    """Give a picture back who put it in each smart set the marks name.

    Returns whether any mark was written.

    Runs after :func:`_apply_sets` (FACETS order). It writes the row as well as
    its owner, so a redo of a claim still puts back a row the rule took out
    after the undo.
    """
    wrote = False
    for key, mark in (marks or {}).items():
        set_id = int(key)
        picture_set = session.get(PictureSet, set_id)
        if picture_set is None and mark in (SMART_RULE, SMART_OWNER):
            _note_skip(skipped, "set", picture_id, set_id)
        if picture_set is None or not picture_set.smart:
            logger.info(
                "operation_log: set %d is no longer a smart set; picture %d's "
                "recorded smart-set mark %r is not restored",
                set_id,
                picture_id,
                mark,
            )
            continue
        row = session.exec(
            select(PictureSetMember).where(
                PictureSetMember.set_id == set_id,
                PictureSetMember.picture_id == picture_id,
            )
        ).first()
        if mark in (SMART_RULE, SMART_OWNER):
            if row is None:
                row = PictureSetMember(set_id=set_id, picture_id=picture_id)
            row.smart_auto = mark == SMART_RULE
            session.add(row)
        elif row is not None:
            session.delete(row)
        if mark == SMART_REMOVED:
            record_hand_edit(picture_set, removed=[picture_id])
        else:
            record_hand_edit(picture_set, added=[picture_id])
        session.add(picture_set)
        wrote = True
    return wrote


def _apply_projects(
    session: Session, picture_id: int, project_ids, skipped: Optional[dict] = None
) -> bool:
    """Put back a picture's projects. Returns whether any membership changed."""
    wanted = {int(pid) for pid in project_ids or []}
    existing = {
        int(row.project_id): row
        for row in session.exec(
            select(PictureProjectMember).where(
                PictureProjectMember.picture_id == picture_id
            )
        ).all()
    }
    wrote = False
    for project_id, row in existing.items():
        if project_id not in wanted:
            session.delete(row)
            wrote = True
    to_add = wanted - set(existing)
    alive = _alive_ids(session, Project, to_add)
    for project_id in sorted(to_add):
        if project_id not in alive:
            logger.warning(
                "operation_log: project %d no longer exists; picture %d is not "
                "put back in it",
                project_id,
                picture_id,
            )
            _note_skip(skipped, "project", picture_id, project_id)
            continue
        session.add(PictureProjectMember(picture_id=picture_id, project_id=project_id))
        wrote = True
    return wrote


def _apply_characters(
    session: Session, picture_id: int, assignments, skipped: Optional[dict] = None
) -> bool:
    """Put back a picture's face assignments. Returns whether any face changed."""
    if not isinstance(assignments, dict):
        return False
    wrote = False
    faces = {
        int(face.id): face
        for face in session.exec(
            select(Face).where(Face.picture_id == picture_id)
        ).all()
    }
    alive = _alive_ids(
        session,
        Character,
        {int(cid) for cid in assignments.values() if cid is not None},
    )
    for face_id_raw, character_id in assignments.items():
        try:
            face_id = int(face_id_raw)
        except (TypeError, ValueError):
            logger.warning(
                "operation_log: skipping non-numeric face id %r while restoring "
                "character assignment on picture %s",
                face_id_raw,
                picture_id,
            )
            continue
        face = faces.get(face_id)
        if face is None:
            # The face row was re-extracted (or removed) after the operation was
            # recorded. Nothing to restore; log so the gap is visible rather than
            # silently dropped.
            logger.warning(
                "operation_log: face %d of picture %d no longer exists; its "
                "character assignment could not be restored",
                face_id,
                picture_id,
            )
            _note_skip(skipped, "face", face_id)
            continue
        if character_id is not None and int(character_id) not in alive:
            # Deleting the person left their faces on nobody, so that is what
            # the face gets, not whoever it is on now.
            logger.warning(
                "operation_log: person %s no longer exists; face %d of picture %d "
                "is left unassigned",
                character_id,
                face_id,
                picture_id,
            )
            _note_skip(skipped, "person", face_id, character_id)
            character_id = None
        character_id = int(character_id) if character_id is not None else None
        if face.character_id != character_id:
            face.character_id = character_id
            session.add(face)
            wrote = True
    return wrote


def _apply_stack(
    session: Session,
    picture: Picture,
    stack,
    vacated_stack_ids: Optional[set[int]] = None,
) -> None:
    """Restore one picture's stack pointer, recreating the stack row if needed.

    Args:
        session: Pre-opened DB session; the caller commits.
        picture: The picture whose pointer is being restored.
        stack: The recorded facet value, ``{"id", "name", "position"}``.
        vacated_stack_ids: Collector for the ids of stacks this restore moves
            pictures OFF of. Whether such a stack ends up empty cannot be
            decided here - this runs per picture, and a later picture of the
            same restore may still land on the stack - so the restore checks
            the collected ids once every state is applied
            (:func:`delete_emptied_stacks`).
    """
    if not isinstance(stack, dict):
        return
    stack_id = stack.get("id")
    if stack_id is not None:
        stack_id = int(stack_id)
        if session.get(PictureStack, stack_id) is None:
            # The stack was dissolved by the operation being undone; recreate the
            # row under its original id so the restored pointer stays valid.
            session.add(PictureStack(id=stack_id, name=stack.get("name")))
            session.flush()
    if (
        vacated_stack_ids is not None
        and picture.stack_id is not None
        and picture.stack_id != stack_id
    ):
        vacated_stack_ids.add(int(picture.stack_id))
    picture.stack_id = stack_id
    position = stack.get("position")
    picture.stack_position = int(position) if position is not None else None
    session.add(picture)


def _stack_order(free: list[int], pinned: list[tuple[Optional[int], int]]) -> list[int]:
    """Merge the members a state wrote into the order of a stack's other members.

    Args:
        free: Members the state did not write, in their current order.
        pinned: ``(position, picture_id)`` of the members the state wrote.

    Returns:
        Member ids in their new order. Pinned members are inserted in ascending
        ``(position, id)`` order, each at its recorded index clamped to the list
        (an unset position goes last). Ascending insertion is what makes a
        state that holds the whole recorded order come back exactly.
    """
    order = list(free)
    for position, picture_id in sorted(
        pinned, key=lambda item: (item[0] is None, item[0] or 0, item[1])
    ):
        if position is None:
            index = len(order)
        else:
            index = min(max(int(position), 0), len(order))
        order.insert(index, picture_id)
    return order


def _resequence_stacks(
    session: Session,
    stack_ids: set[int],
    pinned: dict[int, list[tuple[Optional[int], int]]],
) -> list[int]:
    """Rebuild the positions of the stacks whose renumbers a state left out.

    The recorder leaves out siblings an operation only renumbered and names
    their stack under :data:`STACK_RESEQUENCE` (:func:`_slim_stack_renumbers`).
    The members the state wrote go back to their recorded positions, every
    other member keeps its relative order around them, and
    ``normalize_stack_positions`` then applies the live-cover rule, as the
    forward write did. A stack no stored value names is never passed here: it
    is written back exactly as stored, gaps and unset positions included.

    Args:
        session: Pre-opened DB session; the caller commits.
        stack_ids: The stacks the state's stack values name for a rebuild.
        pinned: Per stack, ``(position, picture_id)`` of the members written.

    Returns:
        The ids of members the state did not write whose position changed.
    """
    if not stack_ids:
        return []
    session.flush()
    renumbered: list[int] = []
    for stack_id in sorted(stack_ids):
        members = {
            int(picture.id): picture
            for picture in session.exec(
                select(Picture)
                .where(Picture.stack_id == stack_id)
                .order_by(
                    case((Picture.stack_position.is_(None), 1), else_=0),
                    Picture.stack_position,
                    Picture.id,
                )
            ).all()
        }
        written = {
            picture_id: position
            for position, picture_id in pinned.get(stack_id, [])
            if picture_id in members
        }
        free = [picture_id for picture_id in members if picture_id not in written]
        previous = {pid: picture.stack_position for pid, picture in members.items()}
        order = _stack_order(free, [(pos, pid) for pid, pos in written.items()])
        for index, picture_id in enumerate(order):
            picture = members[picture_id]
            if picture.stack_position != index:
                picture.stack_position = index
                session.add(picture)
        session.flush()
        normalize_stack_positions(session, stack_id)
        renumbered.extend(
            picture_id
            for picture_id in free
            if members[picture_id].stack_position != previous[picture_id]
        )
    return renumbered


def _repair_stack_order(session: Session, stack_ids: set[int]) -> list[int]:
    """Renumber the stacks a restore left without a cover or a clear order.

    A recorded position is only right for the members the stack had then.
    Pictures that joined or moved since can leave no live member at position 0,
    which hides the whole stack from the grid, or two members on one position
    (#4015). A stack with neither fault keeps its positions exactly as recorded,
    gaps included.

    Returns:
        The live members of *stack_ids*.
    """
    scope = scope_id_subquery(session, stack_ids, name="_pixlstash_repair_stack_ids")
    live: list[int] = []
    positions: dict[int, list[int]] = {}
    covered: dict[int, bool] = {}
    for picture_id, stack_id, position, deleted in session.exec(
        select(
            Picture.id, Picture.stack_id, Picture.stack_position, Picture.deleted
        ).where(Picture.stack_id.in_(scope))
    ).all():
        if position is not None:
            positions.setdefault(stack_id, []).append(position)
        if not deleted:
            live.append(int(picture_id))
            covered[stack_id] = covered.get(stack_id, False) or position == 0
    for stack_id, has_cover in sorted(covered.items()):
        taken = positions.get(stack_id, [])
        if not has_cover or len(taken) != len(set(taken)):
            normalize_stack_positions(session, stack_id)
    return live


def delete_emptied_stacks(session: Session, stack_ids: set[int]) -> None:
    """Delete ``PictureStack`` rows a restore has just left with no members.

    The symmetric counterpart of the recreate branch in :func:`_apply_stack`:
    undoing a dissolve recreates the stack row, so undoing a stack *creation*
    (members restored to ``stack_id=None`` or to another stack) must delete the
    row it empties - otherwise every undone stacking leaves an orphaned empty
    ``PictureStack`` behind (issue #643, CSO finding C3 in the dedup sign-off).
    Public (no underscore) because the dedup clear-decision path applies a
    recorded stack state outside a restore and owes the same hygiene.

    Only stacks with **zero** remaining members are deleted. A picture outside
    the restored operations that still points at the stack keeps it alive:
    over-deletion would break a pointer the restore never touched, which is a
    worse bug than the row leak this cleanup exists to fix. Such a stack gets a
    new cover instead when the picture that left was its cover (#4015).

    Args:
        session: The restore's session; the caller commits.
        stack_ids: Ids of stacks some picture was moved off of by the restore.
    """
    if not stack_ids:
        return
    # Make the in-session stack_id writes visible to the membership query below.
    session.flush()
    surviving: set[int] = set()
    for stack_id in sorted(stack_ids):
        stack = session.get(PictureStack, stack_id)
        if stack is None:
            # Already gone - e.g. the restore replayed a dissolve, whose forward
            # path deleted the row itself. Nothing to clean up; logged so the
            # skip is visible rather than silent.
            logger.debug(
                "operation_log: stack %d was vacated by this restore but its "
                "row is already gone; nothing to delete",
                stack_id,
            )
            continue
        survivor = session.exec(
            select(Picture.id).where(Picture.stack_id == stack_id).limit(1)
        ).first()
        if survivor is not None:
            logger.debug(
                "operation_log: stack %d still has members (e.g. picture %d) "
                "after the restore; keeping its row",
                stack_id,
                survivor,
            )
            surviving.add(stack_id)
            continue
        logger.info(
            "operation_log: deleting stack %d (name=%r) - the restore moved its "
            "last member off it, and an empty stack row would otherwise be left "
            "orphaned",
            stack_id,
            stack.name,
        )
        session.delete(stack)
    if surviving:
        _repair_stack_order(session, surviving)


# The built-in rotate plugin owns the corner-rotation maths (all four corners
# rotated as points, then the axis-aligned box of the result). Its folder name
# carries a hyphen, so it is reachable only through ``importlib``; the call is
# cached in ``sys.modules`` and paid once per process. Reusing it is the point -
# a second copy of the formula is a second thing to get wrong, and this one is
# already exercised by the copy-producing rotate plugin.
_ROTATE_PLUGIN_MODULE = "pixlstash.image_plugins.built-in.rotate"

# Quarter turns clockwise → the rotate plugin's own direction vocabulary.
_ROTATE_STEP_DIRECTIONS = {1: "90_right", 2: "180", 3: "90_left"}

# The orientations that show the stored bitmap turned a quarter turn, so the
# DISPLAYED width and height are the stored ones swapped.
_TRANSPOSED_ORIENTATIONS = frozenset({5, 6, 7, 8})


def _clockwise_steps(current: int, target: int) -> Optional[int]:
    """Quarter turns clockwise taking *current* to *target*, or ``None``.

    ``None`` means the two orientations are not a rotation apart - they differ in
    mirroring, which nothing in this codebase writes. The caller turns the file
    anyway and leaves the boxes alone rather than moving them by a transform it
    cannot derive.
    """
    value = current
    for steps in (1, 2, 3):
        value = rotate_orientation(value, ROTATE_CW)
        if value == target:
            return steps
    return None


def _rotate_picture_boxes(
    session: Session, picture: Picture, steps: int, current: int
) -> None:
    """Turn every stored face/detection box with the picture's display.

    Both box tables are stored in **EXIF-corrected** space - the extraction tasks
    load through ``load_image_bgr_reduced``, which runs ``ImageOps.exif_transpose``
    - so a change of orientation moves them even though not one pixel moved.
    ``Picture.width`` / ``height`` are RAW and stay as they are; the display size
    the transform needs is those two swapped when the *current* orientation is a
    quarter turn.
    """
    if not picture.width or not picture.height:
        logger.warning(
            "operation_log: picture %s has no stored dimensions, so its face and "
            "detection boxes cannot be turned with the orientation; they are left "
            "as they are and will be wrong until the picture is re-processed",
            picture.id,
        )
        return
    display_w, display_h = int(picture.width), int(picture.height)
    if current in _TRANSPOSED_ORIENTATIONS:
        display_w, display_h = display_h, display_w

    plugin = importlib.import_module(_ROTATE_PLUGIN_MODULE).RotatePlugin()
    transform = plugin.get_bbox_transform(
        {"direction": _ROTATE_STEP_DIRECTIONS[steps]},
        (display_w, display_h),
        None,
    )
    for model in (Face, Detection):
        for row in session.exec(
            select(model).where(model.picture_id == picture.id)
        ).all():
            box = row.bbox
            if not box or len(box) != 4:
                continue
            row.bbox = transform([int(value) for value in box])
            # The detailer's box turns with it, so it is not detected again.
            if model is Face and row.detail_bbox and len(row.detail_bbox) == 4:
                row.detail_bbox = transform([int(v) for v in row.detail_bbox])
            session.add(row)


def apply_orientation(
    session: Session,
    picture_id: int,
    orientation,
    *,
    image_root: Optional[str] = None,
) -> bool:
    """Make *picture_id*'s file carry *orientation*, and re-derive what follows.

    The single applier behind BOTH the forward rotate and its undo/redo, which is
    what makes the two agree by construction. It is **absolute, not a delta**: it
    reads what the file carries now and turns it to *orientation*, so applying the
    same value twice is a no-op (the idempotence every restore promises) and a
    file something else has since rotated converges instead of drifting.

    Only the orientation is ever recorded. Everything below is DERIVED and
    re-derived here:

    * the ``Picture.orientation`` mirror the capture reads;
    * ``Face.bbox`` and ``Detection.bbox``, which live in EXIF-corrected space;
    * ``pixel_sha`` and ``size_bytes``, because the container's bytes changed
      even though the entropy-coded stream did not;
    * ``thumbnail_width`` / ``thumbnail_height``, NULLed so
      ``MissingThumbnailFinder`` regenerates the bitmap;
    * ``image_embedding`` / ``perceptual_hash``, NULLed so
      ``MissingImageEmbeddingFinder`` recomputes them - both describe the decoded
      image, which now decodes at a different rotation;
    * ``ocr_text`` / ``ocr_words``, NULLed so ``MissingOcrFinder`` reads the
      text again in the new orientation.

    ``Picture.width`` / ``height`` are deliberately untouched: they describe the
    stored bitmap, which is copied through byte for byte.

    Args:
        session: Pre-opened DB session; the caller commits.
        picture_id: The picture to turn.
        orientation: The EXIF orientation to store, 1-8. ``None`` (a recorded
            state from before the mirror was backfilled) is refused rather than
            guessed at.
        image_root: Vault image root, for resolving a relative ``file_path``.
            Passed explicitly for the same reason ``origin_client_id`` is (§15):
            this runs on the DB worker thread, which has no vault handle.

    Returns:
        Whether the file was actually turned.
    """
    if orientation is None:
        logger.warning(
            "operation_log: picture %s has no recorded orientation, so this "
            "restore cannot turn its file; the row predates the orientation "
            "mirror being backfilled",
            picture_id,
        )
        return False
    picture = session.get(Picture, picture_id)
    if picture is None:
        return False

    # Refused at the SINK, not only at the route, so undo/redo inherits it the
    # same way the locked-set guard does. A picture that was library-managed when
    # it was turned and is reference-managed by the time it is undone would
    # otherwise have its external file rewritten by the restore. These are the
    # user's own files, managed outside the library: we do not write to them.
    if picture.reference_folder_id is not None:
        logger.warning(
            "operation_log: refusing to set orientation %s on picture %s - it "
            "lives in a reference folder, whose files this library does not "
            "write to; rotate it as a copy instead",
            orientation,
            picture_id,
        )
        return False

    file_path = ImageUtils.resolve_picture_path(image_root, picture.file_path)
    if not file_path or not os.path.exists(file_path):
        logger.error(
            "operation_log: cannot set orientation %s on picture %s - %r does not "
            "resolve to a readable file, so the file and the stored mirror will "
            "disagree until the picture is rotated again",
            orientation,
            picture_id,
            file_path or picture.file_path,
        )
        return False

    # `Picture.file_path` is a database value, and `resolve_picture_path` hands an
    # absolute one straight back and joins a relative one without normalising, so
    # a `..` or a stray absolute path resolves wherever it says. Every other
    # destructive sink in the product checks containment before acting
    # (`scrapheap_service.delete_files_in_session`); this one writes the user's
    # ORIGINAL bytes, so it is the last place that should be taking the row's word
    # for it. Reference folders are already refused above, so the vault root is
    # the only legitimate location left.
    #
    # Containment here is STRICT - `resolve_path_within`, which realpaths both
    # sides - and not `path_is_within`, which answers True on a purely lexical
    # pass before any symlink is resolved (#1024). What that lenience costs is
    # not what the name suggests: a symlink planted inside the library cannot
    # carry the *write* out of it, because `write_orientation` renames a
    # `mkstemp` sibling over the path and `os.replace` replaces a symlink rather
    # than following it. `read_orientation` does follow it, though, so the
    # outside file's bytes - and, through `_carry_file_identity`, its mode and
    # owner - would be copied into the library under the link's name. That is a
    # read escape wearing a write sink's clothes, and this is the sink that can
    # close it.
    #
    # The price is deliberate and paid here rather than argued away: a symlinked
    # SUBFOLDER inside the library, photos kept on a second disk, is refused too,
    # because realpath cannot tell one from a planted link. Rotate declines those
    # pictures; nothing else about them changes. `path_is_within` itself is left
    # alone, so every read path and the model shelf keep the lenient form its
    # docstring promises.
    if not image_root:
        logger.error(
            "operation_log: refusing to set orientation %s on picture %s - no "
            "library root was supplied, so its stored path %r cannot be confirmed "
            "to be inside one; the file is not touched",
            orientation,
            picture_id,
            picture.file_path,
        )
        return False
    try:
        file_path = resolve_path_within(image_root, os.path.abspath(file_path))
    except ValueError as exc:
        logger.error(
            "operation_log: refusing to set orientation %s on picture %s - its "
            "stored path %r resolves through to %s, which is outside the library "
            "root %r (%s); the file is not touched",
            orientation,
            picture_id,
            picture.file_path,
            os.path.realpath(file_path),
            image_root,
            exc,
        )
        return False

    # The FILE is the source of truth, not the column: a mirror that drifted (an
    # external edit, a rolled-back transaction whose file write survived) would
    # otherwise make this compute the turn from a lie.
    current = read_orientation(file_path)
    if current == int(orientation):
        if picture.orientation != current:
            picture.orientation = current
            session.add(picture)
        return False

    steps = _clockwise_steps(current, int(orientation))
    write_orientation(file_path, int(orientation))
    picture.orientation = int(orientation)
    if steps is None:
        logger.warning(
            "operation_log: orientation %d -> %d on picture %s is not a rotation "
            "(the mirroring differs), so the face and detection boxes were left "
            "as they are",
            current,
            int(orientation),
            picture_id,
        )
    else:
        _rotate_picture_boxes(session, picture, steps, current)
    # Text is read from the picture as displayed, so a turn is read again rather
    # than having its word boxes transformed: sideways text reads badly anyway.
    picture.ocr_text = None
    picture.ocr_words = None

    # The container changed, so the tier-1 duplicate key and the on-disk size did
    # too. Re-derived here rather than snapshotted, like every other derived value
    # a restore touches.
    try:
        picture.pixel_sha = ImageUtils.calculate_hash_from_file_path(file_path)
        picture.size_bytes = os.path.getsize(file_path)
    except (OSError, ValueError) as exc:
        logger.warning(
            "operation_log: could not re-derive pixel_sha/size_bytes for picture "
            "%s after turning %s (%s); the picture stays out of tier-1 duplicate "
            "detection until MissingPixelShaFinder picks it up",
            picture_id,
            file_path,
            exc,
        )
        picture.pixel_sha = None
    # The stored bitmap is now upside-down relative to what the file shows.
    # NULLing the dimensions is what MissingThumbnailFinder selects on.
    picture.thumbnail_width = None
    picture.thumbnail_height = None
    # Both are computed from the DECODED image, which exif_transpose has just
    # started producing at a different rotation, so both are now describing a
    # picture that no longer exists. Left stale they are worse than absent: the
    # near-duplicate tiers compare a turned picture against its own pre-turn
    # neighbours and mis-group it. NULLing re-queues them the way every other
    # regeneration in this codebase is triggered - `ImageEmbeddingTask.fetch_work`
    # selects on `image_embedding IS NULL`, and that one task owns the perceptual
    # hash as well, so this is one finder and one pass rather than two.
    picture.image_embedding = None
    picture.perceptual_hash = None
    session.add(picture)
    return True


def _apply_deleted(session: Session, picture: Picture, lifecycle) -> None:
    """Restore a picture's scrapheap state (the soft-delete flag + its stamp)."""
    if not isinstance(lifecycle, dict):
        return
    picture.deleted = bool(lifecycle.get("deleted"))
    # Written back verbatim rather than re-stamped to "now": the recorded value
    # IS the retention deadline this state had, and re-stamping would silently
    # extend (or invent) a purge window on every undo.
    picture.deleted_at = _parse_utc(lifecycle.get("deleted_at"))
    session.add(picture)


def _enforce_scrapheap_targets_exist(
    session: Session, state: dict[str, dict], action: str
) -> None:
    """Raise ``410`` if a picture this state would move in/out of the scrapheap is gone.

    The one edge case a scrapheap undo has that a metadata undo does not: the
    picture may have been **permanently purged** since - by the 30-day retention
    sweep or by Empty Scrapheap - and a purge destroys the file, so no undo can
    bring it back. Fail closed and refuse the whole request, exactly as the
    locked-set guard above does: the operation stays ``applied``, nothing is
    committed, and the caller is told which pictures are gone rather than being
    handed a half-restored batch it would have to reconcile itself.

    Only pictures carrying the :data:`FACET_DELETED` facet are checked. A purged
    picture that merely appears in some *other* operation's recorded state (a tag
    edit, a stack renumber) keeps the long-standing skip-with-a-warning
    behaviour - there is no lifecycle promise to break there.

    Args:
        session: Pre-opened DB session.
        state: The recorded state about to be applied.
        action: Human verb phrase echoed in the error detail.

    Raises:
        HTTPException: :data:`PURGED_STATUS_CODE` naming the missing pictures.
    """
    wanted = sorted(
        int(picture_id)
        for picture_id, facets in (state or {}).items()
        if isinstance((facets or {}).get(FACET_DELETED), dict)
    )
    if not wanted:
        return
    alive = {
        int(picture_id)
        for picture_id in session.exec(
            select(Picture.id).where(
                Picture.id.in_(
                    scope_id_subquery(
                        session, wanted, name="_pixlstash_undo_target_ids"
                    )
                )
            )
        ).all()
        if picture_id is not None
    }
    missing = [picture_id for picture_id in wanted if picture_id not in alive]
    if not missing:
        return
    logger.warning(
        "operation_log: refusing to %s - %d of %d scrapheap target(s) %s were "
        "permanently purged and cannot be brought back; the operation stays "
        "applied and nothing was written",
        action,
        len(missing),
        len(wanted),
        missing,
    )
    raise HTTPException(
        status_code=PURGED_STATUS_CODE,
        detail={
            "code": "pictures_purged",
            "action": action,
            "picture_ids": missing,
            "message": (
                f"{len(missing)} of these pictures were permanently deleted from "
                "the Scrapheap and cannot be restored. Nothing was changed."
            ),
        },
    )


def _label_bearing_ids(state: dict[str, dict]) -> list[int]:
    """Picture ids in *state* whose restoration moves the anomaly-label inputs.

    Both the applied ``Tag`` rows and the prediction/ledger rows feed
    :func:`~pixlstash.scoring.smart_score.fetch_anomaly_confidences`, so a
    restore of either facet has to re-derive what the forward path derives.
    """
    return sorted(
        int(picture_id)
        for picture_id, facets in (state or {}).items()
        if FACET_TAGS in (facets or {}) or FACET_TAG_PREDICTIONS in (facets or {})
    )


def apply_state_in_session(
    session: Session,
    state: dict[str, dict],
    action: str = "restore metadata",
    *,
    registry: Optional[InteractiveRescoreRegistry] = None,
    origin_client_id: Optional[str] = None,
    vacated_stack_ids: Optional[set[int]] = None,
    image_root: Optional[str] = None,
    applied: Optional[list] = None,
    skipped: Optional[dict] = None,
    changed: Optional[set[int]] = None,
    caption_edits: Optional[dict[int, set[str]]] = None,
) -> list[int]:
    """Write a recorded metadata state back onto its pictures.

    A locked picture set is a hard freeze on its members' label data and on its
    membership; undo/redo must not become the one write path that walks around
    it. The guards run here, at the single sink every restore goes through, and
    cover every facet. The purged-target guard
    (:func:`_enforce_scrapheap_targets_exist`) sits beside them on the same
    fail-closed contract.

    **Derived data is re-derived, not restored.** ``Picture.anomaly_tag_uncertainty``
    is recomputed from the restored rows and the cached ``smart_score`` is dropped
    through the very same :func:`invalidate_on_anomaly_change` guard the forward
    tag/label writes use. Snapshotting either would invite drift: they are
    functions of the label state, so the only way an undo can leave the scorer
    honest is to recompute them from what it just wrote.

    Args:
        session: Pre-opened DB session; the caller commits.
        state: ``{"<picture_id>": {facet: value}}`` as recorded. A facet value of
            ``None`` for a collection facet means "the picture did not exist on
            this side of the change" and is skipped rather than emptied.
        action: Human verb phrase echoed in the 423 when a target is frozen.
        registry: The vault's interactive-rescore registry, so a score this
            restore invalidates refreshes the initiating tab's card immediately
            instead of waiting for the whole backfill to drain.
        origin_client_id: The tab that asked for the undo/redo, stamped onto that
            refresh. Passed in explicitly (§15) - never read from a contextvar.
        vacated_stack_ids: Optional collector, forwarded to :func:`_apply_stack`,
            of the stacks this state moves pictures off of. The caller decides
            after ALL states are applied whether those stacks ended up empty and
            deletes the emptied rows (:func:`delete_emptied_stacks`).
        image_root: Vault image root, needed only by the orientation facet, whose
            applier writes the picture's file. Passed explicitly for the same
            reason ``origin_client_id`` is (§15): this runs on the DB worker
            thread, which holds no vault handle. A state carrying an orientation
            with no ``image_root`` and a relative path is logged and skipped, not
            guessed at.
        applied: Optional collector of the file moves made, forwarded to
            ``restore_location`` so a failed restore can move them back.
        skipped: Optional collector of the parts with nothing left to write to:
            a picture deleted for good, a face found again, or a set, project or
            person deleted since (:func:`_note_skip`).
        changed: Optional collector of the pictures this restore changed. A
            value it writes back that the picture already holds, or a part it
            skips, does not count; a tag, prediction, stack, file or Scrapheap
            write always does. The caller reads it to tell an undo that changed
            nothing, without reading the pictures' state again.
        caption_edits: Optional collector of the pictures whose caption files
            are now out of date, each with the tags this restore added or
            removed (none when only the description changed).

    Returns:
        The picture ids actually written.

    Raises:
        HTTPException: ``423`` when a locked picture set freezes any target or
            the state would add a picture to, or take one out of, a locked set;
            ``410`` when a scrapheap target has since been permanently purged.
    """
    # A slimmed state leaves out the siblings its restore renumbers
    # (:func:`_resequence_stacks`), so the guard also covers every current
    # member of the stacks its values name for a rebuild.
    rebuilt_stack_ids = {
        int(stack_id)
        for facets in (state or {}).values()
        if isinstance((facets or {}).get(FACET_STACK), dict)
        for stack_id in facets[FACET_STACK].get(STACK_RESEQUENCE) or ()
    }
    guarded_ids = [int(pid) for pid in (state or {})]
    if rebuilt_stack_ids:
        guarded_ids += session.exec(
            select(Picture.id).where(
                Picture.stack_id.in_(
                    scope_id_subquery(
                        session,
                        rebuilt_stack_ids,
                        name="_pixlstash_undo_rebuilt_stack_ids",
                    )
                )
            )
        ).all()
    enforce_pictures_not_locked(session, guarded_ids, action)
    _enforce_scrapheap_targets_exist(session, state, action)
    label_ids = _label_bearing_ids(state)
    touched: list[int] = []
    resequence_stack_ids: set[int] = set()
    pinned_stack_members: dict[int, list[tuple[Optional[int], int]]] = {}
    # The picture guard sees only the sets a target is in now: a picture taken
    # out of a set before the set was locked is in none of them.
    changed_set_ids: set[int] = set()
    for picture_id_raw, facets in (state or {}).items():
        if session.get(Picture, int(picture_id_raw)) is None:
            continue
        set_ids = (facets or {}).get(FACET_SETS)
        if set_ids is not None:
            current = session.exec(
                select(PictureSetMember.set_id).where(
                    PictureSetMember.picture_id == int(picture_id_raw)
                )
            ).all()
            changed_set_ids |= {int(sid) for sid in set_ids} ^ {
                int(sid) for sid in current
            }
        # Who owns a row decides whether the rule may take it out later, so a
        # locked smart set keeps its marks as well as its members.
        for key, mark in ((facets or {}).get(FACET_SMART_SETS) or {}).items():
            if mark != _smart_mark_in_session(session, int(key), int(picture_id_raw)):
                changed_set_ids.add(int(key))
    for set_id in sorted(locked_set_ids(session, changed_set_ids)):
        enforce_set_not_locked(session, session.get(PictureSet, set_id), action)
    # The dispatch loop stays inside this function on purpose: the lock guard
    # above is what makes every sink below safe, and extracting the loop would
    # move those sinks into a helper the locked-set guardrail can no longer see
    # as guarded (tests/test_architecture_guardrails.py, guardrail 7).
    # A restored rating resets smart scores when it moves the scorer's anchor
    # lists, exactly as the forward rating write does (#2875).
    restores_a_rating = any(FACET_SCORE in (f or {}) for f in (state or {}).values())
    with (
        invalidate_on_anomaly_change(
            session,
            label_ids,
            context=action,
            registry=registry,
            origin_client_id=origin_client_id,
        ),
        invalidate_on_anchor_change(session, context=action)
        if restores_a_rating
        else nullcontext(),
    ):
        for picture_id_raw, facets in (state or {}).items():
            picture_id = int(picture_id_raw)
            picture = session.get(Picture, picture_id)
            if picture is None:
                logger.warning(
                    "operation_log: picture %d no longer exists; skipping its part "
                    "of the recorded state",
                    picture_id,
                )
                _note_skip(skipped, "picture", picture_id)
                continue
            # Set when the recorded main project was deleted since. The picture
            # then falls back as a project delete does, once this loop has
            # restored its memberships.
            main_project_gone = False
            wrote = False
            for facet, value in (facets or {}).items():
                if facet == FACET_DESCRIPTION:
                    wrote |= picture.description != value
                    if caption_edits is not None and description_caption_content(
                        picture.description
                    ) != description_caption_content(value):
                        caption_edits.setdefault(picture_id, set())
                    picture.description = value
                    session.add(picture)
                elif facet == FACET_SCORE:
                    score = int(value) if value is not None else None
                    wrote |= picture.score != score
                    picture.score = score
                    session.add(picture)
                elif facet == FACET_FAVOURITE:
                    wrote |= bool(picture.favourite) != bool(value)
                    picture.favourite = bool(value)
                    session.add(picture)
                elif facet == FACET_PROJECT_ID:
                    if value is not None and not _alive_ids(
                        session, Project, {int(value)}
                    ):
                        logger.warning(
                            "operation_log: project %s no longer exists; picture "
                            "%d falls back to a project it is still in, or none",
                            value,
                            picture_id,
                        )
                        _note_skip(skipped, "project", picture_id, value)
                        main_project_gone = True
                        continue
                    project_id = int(value) if value is not None else None
                    wrote |= picture.project_id != project_id
                    picture.project_id = project_id
                    session.add(picture)
                elif facet == FACET_PENDING_CHARACTER_ID:
                    # Deleting a person clears every picture waiting for them,
                    # because the next person created gets the same id.
                    if value is not None and not _alive_ids(
                        session, Character, {int(value)}
                    ):
                        logger.warning(
                            "operation_log: person %s no longer exists; picture "
                            "%d is not left waiting for them",
                            value,
                            picture_id,
                        )
                        _note_skip(skipped, "pending", picture_id, value)
                        value = None
                    pending_id = int(value) if value is not None else None
                    wrote |= picture.pending_character_id != pending_id
                    picture.pending_character_id = pending_id
                    session.add(picture)
                elif facet == FACET_TAGS:
                    if value is not None:
                        edited = _apply_tags(
                            session,
                            picture_id,
                            value,
                            (facets or {}).get(FACET_TAG_SOURCES),
                        )
                        if caption_edits is not None and edited:
                            caption_edits.setdefault(picture_id, set()).update(edited)
                        wrote = True
                elif facet == FACET_TAG_SOURCES:
                    if isinstance(value, dict):
                        wrote |= _apply_tag_sources(session, picture_id, value)
                elif facet == FACET_TAG_PREDICTIONS:
                    if value is not None:
                        _apply_tag_predictions(session, picture_id, value)
                        wrote = True
                elif facet == FACET_SETS:
                    if value is not None:
                        wrote |= _apply_sets(session, picture_id, value, skipped)
                elif facet == FACET_SMART_SETS:
                    if value is not None:
                        wrote |= _apply_smart_sets(session, picture_id, value, skipped)
                elif facet == FACET_PROJECTS:
                    if value is not None:
                        wrote |= _apply_projects(session, picture_id, value, skipped)
                elif facet == FACET_CHARACTERS:
                    if value is not None:
                        wrote |= _apply_characters(session, picture_id, value, skipped)
                elif facet == FACET_STACK:
                    if isinstance(value, dict):
                        wrote = True
                        resequence_stack_ids.update(
                            int(stack_id)
                            for stack_id in value.get(STACK_RESEQUENCE) or ()
                        )
                        _apply_stack(
                            session,
                            picture,
                            value,
                            vacated_stack_ids=vacated_stack_ids,
                        )
                        if picture.stack_id is not None:
                            pinned_stack_members.setdefault(
                                int(picture.stack_id), []
                            ).append((picture.stack_position, picture_id))
                elif facet == FACET_ORIENTATION:
                    wrote = True
                    # Deliberately NOT guarded on `value is not None` like its
                    # siblings. A recorded `None` means the row predates the
                    # orientation mirror being backfilled, so its undo genuinely
                    # cannot turn the file - and `apply_orientation` says so, at
                    # warning level, naming the picture. Skipping here instead
                    # would make an incomplete undo indistinguishable from a
                    # complete one, and silence the one message that explains it.
                    #
                    # This is also the only facet whose write leaves the
                    # database, so the only one that can fail for reasons the
                    # rest of the batch has nothing to do with - a read-only
                    # file, a full disk, a photo replaced by something that is no
                    # longer an image. The forward path degrades those to
                    # `skipped`; letting them out of this loop instead would fail
                    # the whole undo, including every unrelated facet and picture
                    # sharing the transaction.
                    #
                    # ImportError belongs with the IO errors: the box rotation
                    # resolves the rotate plugin through importlib (its package
                    # directory is hyphenated, so it cannot be a plain import),
                    # and that runs AFTER the file is written. A damaged install
                    # would otherwise leave the file turned and abort an undo
                    # that has nothing to do with rotation.
                    try:
                        apply_orientation(
                            session,
                            picture_id,
                            value,
                            image_root=image_root,
                        )
                    except (OSError, ValueError, ImportError) as exc:
                        logger.error(
                            "operation_log: could not restore orientation %s "
                            "on picture %d (%s); the rest of this restore "
                            "still applies, and the file keeps the rotation "
                            "it has until the picture is turned again",
                            value,
                            picture_id,
                            exc,
                        )
                elif facet == FACET_LOCATION:
                    wrote = True
                    # Not guarded on ``value is not None``: a recorded None
                    # means the picture had no path at all, and
                    # ``restore_location`` says so rather than silently doing
                    # nothing. Like the orientation above it, this applier
                    # leaves the database, so it fails for reasons the rest of
                    # the batch has nothing to do with - a destination taken
                    # since, a read-only folder, a file the owner has since
                    # moved themselves. Those degrade to a logged skip instead
                    # of failing an undo that also has tags and memberships in
                    # it.
                    try:
                        restore_location(
                            session,
                            picture_id,
                            value,
                            image_root=image_root,
                            applied=applied,
                        )
                    except (OSError, ValueError) as exc:
                        logger.error(
                            "operation_log: could not move picture %d back to "
                            "%r (%s); the rest of this restore still applies "
                            "and the file keeps the path it has.",
                            picture_id,
                            value,
                            exc,
                        )
                elif facet == FACET_DELETED:
                    if value is not None:
                        _apply_deleted(session, picture, value)
                        wrote = True
                else:
                    logger.warning(
                        "operation_log: unknown facet %r on picture %d was recorded "
                        "but has no applier; it cannot be restored",
                        facet,
                        picture_id,
                    )
            # An action that left the main project alone did not record it, and
            # it may have moved since to a project this state takes away.
            if (
                (facets or {}).get(FACET_PROJECTS) is not None
                and FACET_PROJECT_ID not in facets
                and picture.project_id is not None
            ):
                session.flush()
                main_project_gone = (
                    session.get(PictureProjectMember, (picture_id, picture.project_id))
                    is None
                )
            if main_project_gone:
                session.flush()
                fallback_id = picture_fallback_project_id(session, picture_id)
                wrote |= picture.project_id != fallback_id
                picture.project_id = fallback_id
                session.add(picture)
            if wrote and changed is not None:
                changed.add(picture_id)
            touched.append(picture_id)
        if label_ids:
            # Derived data, re-derived from what was just written (never restored
            # from a snapshot). Must run before the context manager exits, so the
            # score invalidation observes the final label state.
            session.flush()
            for picture_id in label_ids:
                recompute_anomaly_tag_uncertainty(session, picture_id)
    # Once per state, so each operation of a batch is rebuilt from the order the
    # one before it left behind.
    written = set(touched)
    touched.extend(
        picture_id
        for picture_id in _resequence_stacks(
            session, resequence_stack_ids, pinned_stack_members
        )
        if picture_id not in written
    )
    return touched


# ---------------------------------------------------------------------------
# Serialization
# ---------------------------------------------------------------------------


def _loads(payload: Optional[str], default):
    if not payload:
        return default
    try:
        return json.loads(payload)
    except (TypeError, ValueError) as exc:
        logger.error(
            "operation_log: could not parse stored JSON payload (%s); treating it "
            "as empty. Payload length: %d",
            exc,
            len(payload),
        )
        return default


def serialize(operation: Operation, include_state: bool = False) -> dict:
    """Return the API shape of one operation row.

    Args:
        operation: The row to serialize.
        include_state: Include the full ``before``/``after`` payloads. Off by
            default - the list endpoint would otherwise ship a whole library's
            metadata to the client.
    """
    data = {
        "id": operation.id,
        "batch_id": operation.batch_id,
        "created_at": (
            operation.created_at.isoformat() if operation.created_at else None
        ),
        "actor": operation.actor,
        "op_type": operation.op_type,
        "target_type": operation.target_type,
        "target_ids": _loads(operation.target_ids, []),
        "target_count": operation.target_count,
        "source": operation.source,
        "origin_client_id": operation.origin_client_id,
        "undoable": bool(operation.undoable),
        "status": operation.status,
        "undone_at": (operation.undone_at.isoformat() if operation.undone_at else None),
        "summary": operation.summary,
    }
    if include_state:
        data["before"] = _loads(operation.before_state, {})
        data["after"] = _loads(operation.after_state, {})
    return data


# ---------------------------------------------------------------------------
# Post-restore hooks - reopening the domain state an operation also decided
# ---------------------------------------------------------------------------

RESTORE_UNDO = "undo"
RESTORE_REDO = "redo"

# op_type -> callback(session, operations, direction). Registered by the feature
# that owns the op_type; this module never imports a feature module, so the core
# stays free of domain knowledge and an unregistered op_type simply has no hook.
#
# Why hooks exist at all: the recorded before/after state covers the reversible
# *picture* facets (:data:`FACETS`). An operation may additionally have decided
# something that is not a picture facet - the v1.9 duplicate verdict is the first
# - and restoring the pictures without reopening that decision leaves the two
# halves disagreeing. The hook runs inside the restore's own transaction, after
# every state has been applied, so the decision and the pictures commit together
# or not at all.
_POST_RESTORE_HOOKS: dict[str, Callable[[Session, list[Operation], str], None]] = {}


def register_post_restore_hook(
    op_type: str, hook: Callable[[Session, list[Operation], str], None]
) -> None:
    """Register *hook* to run after an ``op_type`` operation is undone or redone.

    Args:
        op_type: The ``Operation.op_type`` this hook owns.
        hook: ``(session, operations, direction) -> None``, called **once** per
            restore with every operation of this type in that restore (so a
            batch of 2 700 rows is one call, not 2 700). *direction* is
            :data:`RESTORE_UNDO` or :data:`RESTORE_REDO`. It runs on the
            restore's session, before the commit, and must not commit: raising
            aborts the whole undo, which is the intended fail-closed behaviour.
    """
    _POST_RESTORE_HOOKS[str(op_type)] = hook


def _run_post_restore_hooks(
    session: Session, operations: list[Operation], direction: str
) -> None:
    """Dispatch the registered hooks for *operations*, grouped by ``op_type``."""
    by_type: dict[str, list[Operation]] = {}
    for operation in operations:
        if operation.op_type in _POST_RESTORE_HOOKS:
            by_type.setdefault(operation.op_type, []).append(operation)
    for op_type, members in by_type.items():
        _POST_RESTORE_HOOKS[op_type](session, members, direction)


# ---------------------------------------------------------------------------
# Undo / redo
# ---------------------------------------------------------------------------


def _batch_members_in_session(
    session: Session, operation: Operation, status: str
) -> list[Operation]:
    """Every operation of *operation*'s batch in *status*, newest first.

    A bulk action is one undoable unit: undoing any member reverts the whole
    batch, in reverse order of application, so partially-reverted batches cannot
    exist.
    """
    if not operation.batch_id:
        return [operation]
    return list(
        session.exec(
            select(Operation)
            .where(Operation.batch_id == operation.batch_id)
            .where(Operation.status == status)
            .order_by(Operation.id.desc())
        ).all()
    )


def _settle_restored_stacks(
    session: Session, restacked: set[int], stack_ids: set[int]
) -> list[int]:
    """Give every stack a restore changed a visible cover and a clear order.

    Args:
        session: The restore's own session, after every state is written.
        restacked: Pictures whose stack or scrapheap state was restored.
        stack_ids: Stacks the restore moved pictures off of.

    Returns:
        *restacked* plus every live member of the stacks involved: the pictures
        whose stack, place or member count may now differ.
    """
    session.flush()
    scope = scope_id_subquery(session, restacked, name="_pixlstash_restacked_ids")
    stack_ids = stack_ids | {
        int(stack_id)
        for stack_id in session.exec(
            select(Picture.stack_id).where(
                Picture.id.in_(scope), Picture.stack_id.is_not(None)
            )
        ).all()
    }
    return sorted(restacked | set(_repair_stack_order(session, stack_ids)))


def _stack_siblings_in_session(session: Session, moved: set[int]) -> list[int]:
    """Live members of the stacks *moved* touched, excluding *moved* itself.

    A card renders its stack's LIVE member count as its badge, so a scrapheap
    move changes what every **surviving** member of that stack should draw. The
    survivors are exactly the pictures a restore does *not* touch, so they carry
    no facet diff and never reach ``touched``: undoing a "Keep cover only" whose
    metadata union happened to be a no-op restored four copies and announced
    nothing whatsoever about the cover they belong to, which went on rendering
    "stack of 1".

    Read AFTER the restore's writes, so ``deleted`` is already the new truth.

    Args:
        session: The restore's own session.
        moved: Pictures this restore scrapheaped or brought back.

    Returns:
        Sorted picture ids, empty when nothing moved or nothing was stacked.
    """
    if not moved:
        return []
    stack_ids = {
        int(stack_id)
        for stack_id in session.exec(
            select(Picture.stack_id).where(
                Picture.id.in_(
                    scope_id_subquery(session, moved, name="_pixlstash_undo_moved_ids")
                ),
                Picture.stack_id.is_not(None),
            )
        ).all()
        if stack_id is not None
    }
    if not stack_ids:
        return []
    live = {
        int(picture_id)
        for picture_id in session.exec(
            select(Picture.id).where(
                Picture.stack_id.in_(
                    scope_id_subquery(
                        session, stack_ids, name="_pixlstash_undo_moved_stack_ids"
                    )
                ),
                Picture.deleted.is_(False),
            )
        ).all()
    }
    return sorted(live - moved)


def _keep_later_memberships(
    session: Session,
    state: dict[str, dict],
    replaced: dict[str, dict],
    *,
    to_before: bool,
    skipped: dict,
    image_root: Optional[str] = None,
) -> dict[str, dict]:
    """Return *state* with what was added, removed or written since.

    Tags, sets and projects are recorded as whole lists, but a tagger run, a
    caption-file sync or a picture joining a stack changes them without an
    operation. Writing the recorded list back would drop what those added, so a
    restore reverses only the difference between the two recorded sides. A
    description or main project is one value, so it is written back or left out
    (:func:`_keep_later_values`).

    The pending-tagging sentinel is not put back once the picture has tags
    written since: it has been tagged, or waits under a newer sentinel.

    Args:
        session: Pre-opened DB session.
        state: The recorded side being restored.
        replaced: The same operations' other side, which the restore takes away.
        to_before: ``True`` for an undo, ``False`` for a redo.
        skipped: Collector of the descriptions left as they are.
        image_root: The library's folder, where a managed picture's files are.

    Returns:
        A copy of *state*. A facet recorded on one side only is left as it is.
    """
    kept = {picture_id: dict(facets or {}) for picture_id, facets in state.items()}
    for facet, owner, item in (
        (FACET_TAGS, Tag.picture_id, Tag.tag),
        (FACET_SETS, PictureSetMember.picture_id, PictureSetMember.set_id),
        (
            FACET_PROJECTS,
            PictureProjectMember.picture_id,
            PictureProjectMember.project_id,
        ),
    ):
        present: dict[str, set] = {
            picture_id: set()
            for picture_id, facets in kept.items()
            if facets.get(facet) is not None
            and (replaced.get(picture_id) or {}).get(facet) is not None
        }
        if not present:
            continue
        scope = scope_id_subquery(
            session,
            [int(picture_id) for picture_id in present],
            name="_pixlstash_restored_list_ids",
        )
        for picture_id, value in session.exec(
            select(owner, item).where(owner.in_(scope))
        ).all():
            present[str(int(picture_id))].add(value)
        for picture_id, current in present.items():
            facets = kept[picture_id]
            wanted, left = set(facets[facet]), set(replaced[picture_id][facet])
            added, later = wanted - left, current - left - wanted
            if facet == FACET_TAGS and later:
                added = {tag for tag in added if not is_tag_sentinel(tag)}
            result = (current - (left - wanted)) | added
            facets[facet] = sorted(result)
    _keep_later_tag_sources(session, kept, replaced)
    _keep_later_values(
        session,
        kept,
        replaced,
        to_before=to_before,
        skipped=skipped,
        image_root=image_root,
    )
    _settle_main_projects(session, state, kept)
    return kept


def _keep_later_tag_sources(
    session: Session, kept: dict[str, dict], replaced: dict[str, dict]
) -> None:
    """Keep in *kept* the source of every tag the operations did not change.

    Writing the recorded map back would take the source from a tag written
    since, and *Retag* would then remove the person's tag as the tagger's own.

    Args:
        session: Pre-opened DB session.
        kept: The state that will be written; changed in place.
        replaced: The same operations' other side, which the restore takes away.
    """
    present: dict[str, dict[str, str]] = {
        picture_id: {}
        for picture_id, facets in kept.items()
        if facets.get(FACET_TAG_SOURCES) is not None
        and (replaced.get(picture_id) or {}).get(FACET_TAG_SOURCES) is not None
    }
    if not present:
        return
    scope = scope_id_subquery(
        session,
        [int(picture_id) for picture_id in present],
        name="_pixlstash_restored_tag_source_ids",
    )
    for picture_id, tag, source in session.exec(
        select(Tag.picture_id, Tag.tag, Tag.source).where(
            Tag.picture_id.in_(scope), Tag.source.is_not(None)
        )
    ).all():
        present[str(int(picture_id))][tag] = source
    for picture_id, sources in present.items():
        wanted = kept[picture_id][FACET_TAG_SOURCES]
        left = replaced[picture_id][FACET_TAG_SOURCES]
        for tag in wanted.keys() | left.keys():
            if wanted.get(tag) == left.get(tag):
                continue
            if tag in wanted:
                sources[tag] = wanted[tag]
            else:
                sources.pop(tag, None)
        kept[picture_id][FACET_TAG_SOURCES] = sources


def _caption_file_holds(
    image_root: Optional[str],
    file_path: Optional[str],
    description_file: Optional[str],
    text: str,
) -> bool:
    """Whether the picture's recorded description file holds *text*.

    ``True`` as well for a file that cannot be read, because *text* may have
    come from it.
    """
    image_path = ImageUtils.resolve_picture_path(image_root, file_path)
    if image_path is None:
        return False
    if not os.path.isabs(file_path):
        # The form the root scan and the write-back record a sidecar under.
        image_path = os.path.normpath(image_path)
    recorded = recorded_sidecar(image_path, description_file)
    if recorded is None:
        return False
    raw = read_caption_text(recorded, os.path.dirname(recorded))
    return raw is None or raw.strip() == text


def _keep_later_values(
    session: Session,
    kept: dict[str, dict],
    replaced: dict[str, dict],
    *,
    to_before: bool,
    skipped: dict,
    image_root: Optional[str] = None,
) -> None:
    """Take out of *kept* each description and main project written since.

    A caption file, the captioner and an edit of a set's projects write these
    without an operation. Both are one value, so the later one is kept whole.

    Clearing a description to NULL, or marking it as pending, asks the captioner
    for a text. What it wrote is then the result of the operation, so an undo
    puts the old description back over it, unless the picture's caption file
    holds that text: it may be the owner's own, and the undo would replace it in
    the file too. The captioner leaves an empty description alone.

    A main project the picture got because it left the operation's own is only
    the fallback, so the recorded one is still written.

    Args:
        session: Pre-opened DB session.
        kept: The state that will be written; changed in place.
        replaced: The same operations' other side, which the restore takes away.
        to_before: ``True`` for an undo, ``False`` for a redo.
        skipped: Collector of the descriptions left as they are.
        image_root: The library's folder, where a managed picture's files are.
    """
    recorded_on_both = [
        int(picture_id)
        for picture_id, facets in kept.items()
        if {FACET_DESCRIPTION, FACET_PROJECT_ID}
        & facets.keys()
        & (replaced.get(picture_id) or {}).keys()
    ]
    if not recorded_on_both:
        return
    scope = scope_id_subquery(
        session, recorded_on_both, name="_pixlstash_restored_value_ids"
    )
    main_since: dict[int, int] = {}
    for picture_id, description, main, file_path, description_file in session.exec(
        select(
            Picture.id,
            Picture.description,
            Picture.project_id,
            Picture.file_path,
            Picture.description_file,
        ).where(Picture.id.in_(scope))
    ).all():
        facets, left = kept[str(picture_id)], replaced[str(picture_id)]
        if FACET_DESCRIPTION in facets and FACET_DESCRIPTION in left:
            text = description_caption_content(description)
            wanted = description_caption_content(facets[FACET_DESCRIPTION])
            old = left[FACET_DESCRIPTION]
            asked_the_captioner = to_before and (
                old is None or is_description_sentinel(old)
            )
            if (
                text
                and text not in (wanted, description_caption_content(old))
                and not (
                    wanted
                    and asked_the_captioner
                    and not _caption_file_holds(
                        image_root, file_path, description_file, text
                    )
                )
            ):
                logger.info(
                    "operation_log: the description of picture %d was written "
                    "since; it is kept",
                    picture_id,
                )
                del facets[FACET_DESCRIPTION]
                _note_skip(skipped, "description", picture_id)
        if FACET_PROJECT_ID in facets and FACET_PROJECT_ID in left:
            if main is not None and main not in (
                facets[FACET_PROJECT_ID],
                left[FACET_PROJECT_ID],
            ):
                main_since[picture_id] = main
    if not main_since:
        return
    projects: dict[int, set[int]] = {picture_id: set() for picture_id in main_since}
    scope = scope_id_subquery(
        session, main_since, name="_pixlstash_later_main_project_ids"
    )
    for picture_id, project_id in session.exec(
        select(PictureProjectMember.picture_id, PictureProjectMember.project_id).where(
            PictureProjectMember.picture_id.in_(scope)
        )
    ).all():
        projects[picture_id].add(project_id)
    for picture_id, main in main_since.items():
        facets = kept[str(picture_id)]
        remaining = facets.get(FACET_PROJECTS)
        if remaining is None:
            remaining = projects[picture_id]
        left_main = replaced[str(picture_id)][FACET_PROJECT_ID]
        if left_main in projects[picture_id] and main in remaining:
            del facets[FACET_PROJECT_ID]


def _settle_main_projects(
    session: Session, recorded: dict[str, dict], kept: dict[str, dict]
) -> None:
    """Point the main project in *kept* at one the picture ends up in.

    The recorded main project may be one the picture has left since. Where the
    projects come out as recorded, the recorded main project is kept as it is.

    Args:
        session: Pre-opened DB session.
        recorded: The recorded side being restored.
        kept: The state that will be written; changed in place.
    """
    projects: dict[str, set[int]] = {}
    main_only: list[int] = []
    for picture_id, facets in kept.items():
        if facets.get(FACET_PROJECTS) is not None:
            if set(facets[FACET_PROJECTS]) != set(recorded[picture_id][FACET_PROJECTS]):
                projects[picture_id] = set(facets[FACET_PROJECTS])
        elif FACET_PROJECTS not in facets and facets.get(FACET_PROJECT_ID) is not None:
            projects[picture_id] = set()
            main_only.append(int(picture_id))
    if main_only:
        scope = scope_id_subquery(
            session, main_only, name="_pixlstash_restored_main_project_ids"
        )
        for picture_id, project_id in session.exec(
            select(
                PictureProjectMember.picture_id, PictureProjectMember.project_id
            ).where(PictureProjectMember.picture_id.in_(scope))
        ).all():
            projects[str(int(picture_id))].add(int(project_id))
    for picture_id, members in projects.items():
        picture = session.get(Picture, int(picture_id))
        if picture is None:
            continue
        main = kept[picture_id].get(FACET_PROJECT_ID, picture.project_id)
        if main in members:
            continue
        # A deleted one stays: writing it reports the skip and falls back.
        if main is not None and not _alive_ids(session, Project, {int(main)}):
            continue
        kept[picture_id][FACET_PROJECT_ID] = min(members, default=None)


def _restore(
    session: Session,
    operations: list[Operation],
    *,
    to_before: bool,
    registry: Optional[InteractiveRescoreRegistry] = None,
    origin_client_id: Optional[str] = None,
    image_root: Optional[str] = None,
    applied: Optional[list] = None,
) -> tuple[list[int], set[str], dict[str, Any]]:
    """Apply the before- (undo) or after- (redo) state of *operations* in order.

    Once every state is written, the registered post-restore hooks run on this
    same session (see :func:`register_post_restore_hook`) so an operation that
    also decided something outside the picture facets can reopen that decision in
    the same transaction. A hook that raises aborts the restore.

    Stacks the restore empties are then deleted (:func:`delete_emptied_stacks`),
    the mirror of :func:`_apply_stack` recreating a dissolved stack's row. The
    decision is deliberately made HERE, after every operation's state (and every
    hook) has been applied: emptiness is a property of the whole restore, not of
    any single picture's pointer write. Every stack that is left is then
    checked for a cover (:func:`_settle_restored_stacks`).

    Returns:
        ``(touched_ids, facets, lifecycle)`` where *lifecycle* is
        ``{"scrapheaped": [...], "restored": [...]}`` - the pictures this
        restoration moves into and out of the scrapheap, so the caller can
        announce them as ``removed`` / ``restored`` instead of ``updated`` -
        plus the ``stack_siblings`` and ``restacked`` ids :func:`_emit`
        announces, plus ``skipped`` (one entry per kind of part that was not
        written back, from :func:`_skipped_summary`),
        ``nothing_applied`` (something was skipped and no picture changed) and
        ``caption_edits`` (``{picture_id: tags added or removed}`` for the
        pictures whose caption files are now out of date).

    ``nothing_applied`` comes from what the appliers report they changed
    (``changed`` on :func:`apply_state_in_session`), so it reads no picture
    state. It is only true when every operation is a picture operation with a
    recorded state and no post-restore hook: a hook changes state the appliers
    do not see.
    """
    action = "undo an operation" if to_before else "redo an operation"
    states = [
        _loads(operation.before_state if to_before else operation.after_state, {})
        if operation.target_type == TARGET_PICTURE
        else {}
        for operation in operations
    ]
    only_picture_states = all(states) and not any(
        operation.op_type in _POST_RESTORE_HOOKS for operation in operations
    )
    skipped: dict = {}
    changed: set[int] = set()
    caption_edits: dict[int, set[str]] = {}
    touched: set[int] = set()
    facets: set[str] = set()
    scrapheaped: set[int] = set()
    restored: set[int] = set()
    vacated_stack_ids: set[int] = set()
    restacked: set[int] = set()
    for operation, state in zip(operations, states):
        if operation.target_type != TARGET_PICTURE:
            # A non-picture operation (a tag-group move) carries its own payload,
            # which is not a ``{picture_id: facets}`` map: feeding it to
            # ``apply_state_in_session`` would read the payload's keys as picture
            # ids. Its registered post-restore hook restores it, below.
            continue
        if not state:
            # An operation recorded through the empty-diff path (its whole
            # reversible state lives outside the picture facets - the dedup
            # keep-separate verdict). Its restore is entirely its post-restore
            # hook's, but the pictures it named still change domain state, so
            # they are returned and announced like any other restore target.
            touched.update(int(pid) for pid in _loads(operation.target_ids, []))
            continue
        state = _keep_later_memberships(
            session,
            state,
            _loads(operation.after_state if to_before else operation.before_state, {}),
            to_before=to_before,
            skipped=skipped,
            image_root=image_root,
        )
        touched.update(
            apply_state_in_session(
                session,
                state,
                action,
                registry=registry,
                origin_client_id=origin_client_id,
                vacated_stack_ids=vacated_stack_ids,
                image_root=image_root,
                applied=applied,
                skipped=skipped,
                changed=changed,
                caption_edits=caption_edits,
            )
        )
        for picture_id, picture_facets in state.items():
            facets.update(picture_facets or {})
            if {FACET_STACK, FACET_DELETED} & set(picture_facets or {}):
                restacked.add(int(picture_id))
        moved_out, moved_in = lifecycle_split(state)
        scrapheaped.update(moved_out)
        restored.update(moved_in)
    _run_post_restore_hooks(
        session, operations, RESTORE_UNDO if to_before else RESTORE_REDO
    )
    delete_emptied_stacks(session, vacated_stack_ids)
    if restacked:
        restacked.update(_settle_restored_stacks(session, restacked, vacated_stack_ids))
    lifecycle = {
        "scrapheaped": sorted(scrapheaped),
        "restored": sorted(restored),
        # Computed here, not in `_emit`: it needs the session, and it needs to
        # run after `delete_emptied_stacks` so a stack the restore dissolved
        # contributes no phantom survivors.
        "stack_siblings": _stack_siblings_in_session(session, scrapheaped | restored),
        "restacked": sorted(restacked) if FACET_STACK in facets else [],
        "skipped": _skipped_summary(skipped),
        "nothing_applied": bool(skipped and only_picture_states and not changed),
        "caption_edits": caption_edits,
    }
    return sorted(touched), facets, lifecycle


def _emit(
    vault: "Vault",
    picture_ids: list[int],
    facets: set[str],
    origin_client_id,
    lifecycle: Optional[dict[str, list[int]]] = None,
) -> None:
    """Announce a restored state on the WS envelope.

    ``origin_client_id`` is carried in the event ``data`` dict, never read from a
    contextvar - this runs on the DB worker thread where the contextvar is dead
    (§15, ``test_source_origin_read_from_data_only``).

    ``change_kind`` follows the scrapheap lifecycle rather than being a blanket
    ``"updated"``: undoing a move-to-Scrapheap puts a card back (``restored``)
    and redoing it takes the card away (``removed``), which is what the delete
    and restore endpoints themselves broadcast. Telling the grid a vanished
    picture was merely "updated" leaves a 404-clickable thumbnail behind.

    ``restored`` is deliberately NOT ``added``. Both put a card back, but only
    ``added`` means "this picture is new to the vault": the SPA's sidebar reads
    ``added`` as a fresh import and raises its NEW marker on the affected
    counts, which is a lie for a picture that has been in the library all along.

    A lifecycle move also changes the **live member count of every stack it
    touched**, and the members that did not move render that count as their
    stack badge. Those survivors carry no facet diff, so they are not even in
    ``picture_ids``: undoing a "Keep cover only" put four copies back and left
    the cover still drawn as a stack of one. ``lifecycle["stack_siblings"]``
    names them (resolved in :func:`_stack_siblings_in_session`, which has the
    session), and they get an announcement of their own with
    ``fields=["stack_count"]``: the derived, listing-only value the SPA
    re-reads, since it is absent from ``GET /pictures/{id}/metadata``.

    A restored stack moves cards, which no per-card refresh can show: members
    fold away, come back, or hand the cover to another picture. Those pictures
    (``lifecycle["restacked"]``) are announced with the same fields the stacks
    routes use, but with **no** ``origin_client_id``: the tab that pressed Undo
    has not applied the change to its own grid, so for it too this is news and
    not the echo of its own write (#4015).
    """
    if not picture_ids:
        return
    scrapheaped = list((lifecycle or {}).get("scrapheaped") or [])
    restored = list((lifecycle or {}).get("restored") or [])
    stack_siblings = list((lifecycle or {}).get("stack_siblings") or [])
    restacked = list((lifecycle or {}).get("restacked") or [])
    moved = set(scrapheaped) | set(restored)
    updated = [picture_id for picture_id in picture_ids if picture_id not in moved]

    events: list[EventType] = []
    for facet in facets:
        for event in _FACET_EVENTS.get(facet, (EventType.CHANGED_PICTURES,)):
            if event not in events:
                events.append(event)
    if not events:
        events = [EventType.CHANGED_PICTURES]

    def _notify(
        event: EventType,
        ids: list[int],
        change_kind: str,
        fields: Optional[list[str]] = None,
        origin: Optional[str] = origin_client_id,
    ) -> None:
        if not ids:
            return
        data = {
            "picture_ids": ids,
            "origin_client_id": origin,
            "change_kind": change_kind,
            "source": "ui",
        }
        if fields:
            data["fields"] = list(fields)
        vault.notify(event, data)

    # Restoring an orientation rewrites the FILE, so the card's thumbnail URL
    # changes - and that URL comes from the batch-thumbnail endpoint, not from
    # `GET /pictures/{id}/metadata`. A bare `updated` therefore makes the client
    # re-read metadata it already has and go on painting the pre-rotate bitmap,
    # which is exactly what `stack_count` below exists to solve for a different
    # listing-only value. Naming the field is what lets the client know a
    # metadata refresh is not enough.
    #
    # `facets` is the union over the whole restore rather than per picture, so a
    # mixed batch re-reads a few thumbnails it did not need to. That costs one
    # request against a conditional-GET-friendly URL; guessing wrong the other
    # way leaves a visibly stale photo on screen.
    # A restored location moves the FILE, so the card's thumbnail URL changes
    # for exactly the reason a restored orientation does - the URL is derived
    # from the path, not from ``GET /pictures/{id}/metadata``.
    #
    # ``orientation`` rides alongside ``pixels`` when the restore was a TURN.
    # Three other producers of ``pixels`` rewrite bytes without turning anything
    # (the thumbnail regeneration task, the layout move route and its task), and
    # a client cannot tell them apart from the bare field - which left the open
    # lightbox inferring "was this a turn?" from a metadata read it could not
    # rely on (#1419). A restored LOCATION is not a turn and does not get it.
    updated_fields: Optional[list[str]] = None
    if facets & {FACET_ORIENTATION, FACET_LOCATION}:
        updated_fields = ["pixels"]
        if FACET_ORIENTATION in facets:
            updated_fields.insert(0, "orientation")
    for event in events:
        _notify(event, updated, "updated", updated_fields)
    # A card's set tabs read `set_ids`, which is listing-only like
    # `stack_count` below, so a set change is named in an event of its own.
    # A redo of a claim can put a row back with the smart-set mark alone.
    if facets & {FACET_SETS, FACET_SMART_SETS}:
        _notify(EventType.CHANGED_PICTURES, updated, "updated", ["set_ids"])
    _notify(EventType.CHANGED_PICTURES, scrapheaped, "removed")
    _notify(EventType.CHANGED_PICTURES, restored, "restored")
    _notify(EventType.CHANGED_PICTURES, stack_siblings, "updated", ["stack_count"])
    _notify(
        EventType.CHANGED_PICTURES,
        restacked,
        "updated",
        ["stack_count", "stack_id"],
        origin=None,
    )


def _select_undo_target(session: Session, operation_id: Optional[int]) -> Operation:
    if operation_id is not None:
        operation = session.get(Operation, operation_id)
        if operation is None:
            raise OperationLogError(f"Operation {operation_id} not found")
        if operation.status != STATUS_APPLIED:
            raise OperationLogError("That step is already undone.")
        if not operation.undoable:
            raise OperationLogError(
                f"Operation {operation_id} ({operation.op_type}) is recorded for "
                "audit but is not reversible"
            )
        _enforce_latest_undo_unit(session, operation)
        return operation
    operation = _latest_undoable(session)
    if operation is None:
        raise OperationLogError("Nothing to undo")
    _enforce_latest_undo_unit(session, operation)
    return operation


def _enforce_latest_undo_unit(session: Session, operation: Operation) -> None:
    """Reject a named undo that is no longer the top reversible history unit.

    A batch is one unit, but it must also be contiguous at the top of the
    applied history. Otherwise restoring an older member can overwrite a newer,
    unrelated mutation while leaving that newer operation marked applied.
    """
    latest = _latest_undoable(session)
    if latest is None:
        raise OperationLogError("Nothing to undo")

    if operation.batch_id is None:
        if operation.id != latest.id:
            raise _not_latest_error(session, [operation], latest)
        return

    members = list(
        session.exec(
            select(Operation)
            .where(Operation.batch_id == operation.batch_id)
            .where(Operation.status == STATUS_APPLIED)
            .where(Operation.undoable.is_(True))
            .order_by(Operation.id.desc())
        ).all()
    )
    if not members:
        raise OperationLogError(f"Batch {operation.batch_id} has nothing to undo")
    oldest_id = min(int(member.id) for member in members if member.id is not None)
    conflict = session.exec(
        select(Operation)
        .where(Operation.status == STATUS_APPLIED)
        .where(Operation.undoable.is_(True))
        .where(Operation.id >= oldest_id)
        .where(
            or_(
                Operation.batch_id.is_(None),
                Operation.batch_id != operation.batch_id,
            )
        )
        .order_by(Operation.id.desc())
        .limit(1)
    ).first()
    if latest.batch_id != operation.batch_id or conflict is not None:
        raise _not_latest_error(session, members, conflict or latest)


def _not_latest_error(
    session: Session, members: list[Operation], blocker: Operation
) -> UndoNotLatestError:
    """Build the refusal for undoing *members* while *blocker* stands above them.

    Reads only columns beyond the rows already in hand: the later steps are
    counted by ``(id, batch_id)`` and the Scrapheap check selects picture ids,
    so a refusal never hydrates the history it is counting.

    Args:
        session: Pre-opened DB session.
        members: The applied, undoable rows of the unit that was asked for.
        blocker: The newest later step outside the unit, which must be undone
            first.

    Returns:
        The error to raise, its ``detail`` ready for the route.
    """
    unit_ids = sorted((int(m.id) for m in members if m.id is not None), reverse=True)
    batch_id = members[0].batch_id if members else None
    later = session.exec(
        select(Operation.id, Operation.batch_id)
        .where(Operation.status == STATUS_APPLIED)
        .where(Operation.undoable.is_(True))
        .where(Operation.id > min(unit_ids))
    ).all()
    later_units = {
        row_batch if row_batch is not None else f"operation:{row_id}"
        for row_id, row_batch in later
        if batch_id is None or row_batch != batch_id
    }
    later_count = max(len(later_units), 1)

    moved_in: set[int] = set()
    for member in members:
        scrapheaped, _restored = lifecycle_split(_loads(member.after_state, {}))
        moved_in.update(scrapheaped)
    still_there = (
        sorted(
            int(picture_id)
            for picture_id in session.exec(
                select(Picture.id)
                .where(
                    Picture.id.in_(
                        scope_id_subquery(
                            session, moved_in, name="_pixlstash_undo_refused_ids"
                        )
                    )
                )
                .where(Picture.deleted.is_(True))
            ).all()
            if picture_id is not None
        )
        if moved_in
        else []
    )

    changes = "1 later change" if later_count == 1 else f"{later_count} later changes"
    message = (
        f"This can't be undone on its own: {changes} came after it. "
        "Undoing back to it from History takes "
        f"{'that' if later_count == 1 else 'those'} back too."
    )
    if still_there:
        count = len(still_there)
        message += (
            f" The {_pictures(count)} it moved to the Scrapheap "
            f"{'is' if count == 1 else 'are'} still there and can be restored "
            "from the Scrapheap without undoing anything."
        )
    unit = f"Batch {batch_id}" if batch_id else f"Operation {unit_ids[0]}"
    logger.info(
        "operation_log: refused to undo %s (operations %s); %d later unit(s), "
        "newest operation %s; %d of its scrapheaped picture(s) still there",
        unit,
        unit_ids,
        later_count,
        blocker.id,
        len(still_there),
    )
    return UndoNotLatestError(
        f"{unit} is not the newest undo step; operation {blocker.id} must be "
        "undone first",
        {
            "code": "undo_not_latest",
            "message": message,
            "operation_ids": unit_ids,
            "batch_id": batch_id,
            "later_change_count": later_count,
            "blocking_operation": serialize(blocker),
            "scrapheap_picture_ids": still_there,
        },
    )


def _mark_undone(session: Session, members: list[Operation]) -> None:
    now = datetime.now(timezone.utc)
    for member in members:
        member.status = STATUS_UNDONE
        member.undone_at = now
        session.add(member)


def undo_in_session(
    session: Session,
    operation_id: Optional[int] = None,
    registry: Optional[InteractiveRescoreRegistry] = None,
    origin_client_id: Optional[str] = None,
    image_root: Optional[str] = None,
) -> tuple[list[dict], list[int], list[str], dict[str, list[int]]]:
    """Undo one operation (and its whole batch), returning what it touched.

    Rows are serialized *inside* the session: the DB worker closes it when the
    task returns, and a detached SQLModel instance would raise on attribute
    access in the route.
    """
    operation = _select_undo_target(session, operation_id)
    members = _batch_members_in_session(session, operation, STATUS_APPLIED)
    members = [member for member in members if member.undoable]
    if not members:
        raise OperationLogError("Nothing to undo")
    applied: list = []
    try:
        touched, facets, lifecycle = _restore(
            session,
            members,
            to_before=True,
            registry=registry,
            origin_client_id=origin_client_id,
            image_root=image_root,
            applied=applied,
        )
        _mark_undone(session, members)
        session.commit()
    except BaseException:
        # An undo renames files before this transaction commits, and everything
        # between - the post-restore hooks, the emptied-stack sweep, the commit
        # itself - can raise. The writer then rolls the session back while the
        # files stay where the undo put them, and a row naming a path with no
        # file at it is what ``MissingFilePurgeTask`` deletes a picture over.
        rollback_applied_moves(applied, image_root)
        raise
    return [serialize(member) for member in members], touched, sorted(facets), lifecycle


def undo_batch_in_session(
    session: Session,
    batch_id: str,
    registry: Optional[InteractiveRescoreRegistry] = None,
    origin_client_id: Optional[str] = None,
    image_root: Optional[str] = None,
) -> tuple[list[dict], list[int], list[str], dict[str, list[int]]]:
    """Undo every still-applied operation of one batch (the sweep's Undo)."""
    members = list(
        session.exec(
            select(Operation)
            .where(Operation.batch_id == batch_id)
            .where(Operation.status == STATUS_APPLIED)
            .where(Operation.undoable.is_(True))
            .order_by(Operation.id.desc())
        ).all()
    )
    if not members:
        raise OperationLogError(f"Batch {batch_id} has nothing to undo")
    _enforce_latest_undo_unit(session, members[0])
    applied: list = []
    try:
        touched, facets, lifecycle = _restore(
            session,
            members,
            to_before=True,
            registry=registry,
            origin_client_id=origin_client_id,
            image_root=image_root,
            applied=applied,
        )
        _mark_undone(session, members)
        session.commit()
    except BaseException:
        rollback_applied_moves(applied, image_root)
        raise
    return [serialize(member) for member in members], touched, sorted(facets), lifecycle


def _next_redo_in_session(session: Session) -> Optional[Operation]:
    """The operation Redo replays next: the one undone most recently.

    Undo walks history newest-first and recording anything new supersedes every
    undone row (:func:`_append_operation_row`), so the undone rows are always one
    contiguous suffix of history and the most recently undone is the OLDEST of
    them. Replaying a newer one first would lay its after-state over a history
    that has not reached it, and the older redo after it would roll that back
    while both rows read applied.
    """
    return session.exec(
        select(Operation)
        .where(Operation.status == STATUS_UNDONE)
        .order_by(Operation.id.asc())
        .limit(1)
    ).first()


def redo_in_session(
    session: Session,
    registry: Optional[InteractiveRescoreRegistry] = None,
    origin_client_id: Optional[str] = None,
    image_root: Optional[str] = None,
    operation_id: Optional[int] = None,
) -> tuple[list[dict], list[int], list[str], dict[str, list[int]]]:
    """Re-apply the most recently undone operation (and its whole batch).

    A given *operation_id* is the step the caller expects. Another window can
    undo one more step in the meantime, so the redo is refused when the id is
    not part of the next step.
    """
    operation = _next_redo_in_session(session)
    if operation is None:
        raise OperationLogError("Nothing to redo")
    members = _batch_members_in_session(session, operation, STATUS_UNDONE)
    if operation_id is not None and operation_id not in {m.id for m in members}:
        raise OperationLogError("That step is not the next one to redo any more.")
    # Redo replays in application order, the mirror of undo's reverse order.
    members = sorted(members, key=lambda op: op.id or 0)
    applied: list = []
    try:
        touched, facets, lifecycle = _restore(
            session,
            members,
            to_before=False,
            registry=registry,
            origin_client_id=origin_client_id,
            image_root=image_root,
            applied=applied,
        )
        for member in members:
            member.status = STATUS_APPLIED
            member.undone_at = None
            session.add(member)
        session.commit()
    except BaseException:
        rollback_applied_moves(applied, image_root)
        raise
    return [serialize(member) for member in members], touched, sorted(facets), lifecycle


def list_operations_in_session(
    session: Session,
    *,
    limit: int = 50,
    status: Optional[str] = None,
    batch_id: Optional[str] = None,
    op_type: Optional[str] = None,
) -> list[dict]:
    """Return recorded operations, newest first (the activity feed's read)."""
    statement = select(Operation)
    if status:
        statement = statement.where(Operation.status == status)
    if batch_id:
        statement = statement.where(Operation.batch_id == batch_id)
    if op_type:
        statement = statement.where(Operation.op_type == op_type)
    statement = statement.order_by(Operation.id.desc()).limit(
        max(1, min(int(limit), MAX_LIST_LIMIT))
    )
    return [serialize(row) for row in session.exec(statement).all()]


def undo_state_in_session(session: Session) -> dict:
    """What the Ctrl+Z / Ctrl+Shift+Z affordances should show right now."""
    next_undo = _latest_undoable(session)
    next_redo = _next_redo_in_session(session)
    return {
        "can_undo": next_undo is not None,
        "can_redo": next_redo is not None,
        "next_undo": serialize(next_undo) if next_undo is not None else None,
        "next_redo": serialize(next_redo) if next_redo is not None else None,
    }


# ---------------------------------------------------------------------------
# Vault wrappers (the thin bridge from a route to the DB work queue)
# ---------------------------------------------------------------------------


def list_operations(vault: "Vault", **kwargs) -> list[dict]:
    """Vault wrapper for :func:`list_operations_in_session`."""
    return vault.db.run_immediate_read_task(
        lambda session: list_operations_in_session(session, **kwargs)
    )


def undo_state(vault: "Vault") -> dict:
    """Vault wrapper for :func:`undo_state_in_session`."""
    return vault.db.run_immediate_read_task(undo_state_in_session)


def get_operation(vault: "Vault", operation_id: int) -> Optional[dict]:
    """Return one operation including its recorded before/after payloads."""

    def _fetch(session: Session):
        operation = session.get(Operation, operation_id)
        return serialize(operation, include_state=True) if operation else None

    return vault.db.run_immediate_read_task(_fetch)


def operation_pictures_in_session(
    session: Session, operation_id: int
) -> Optional[dict]:
    """Count and rank the pictures one undo step touched, over its whole batch.

    One gesture can be several rows (a large delete is sent in requests of
    1,000), so reading one row would understate it. The pictures come back with
    the ones a person would miss most first: favourites, then the highest score.

    Args:
        session: Active read session.
        operation_id: Any row of the step.

    Returns:
        ``picture_count``, ``favourite_count``, ``high_score_count`` and the
        first :data:`NOTICE_PREVIEW_LIMIT` ``picture_ids``; ``None`` when there
        is no such operation.
    """
    operation = session.get(Operation, operation_id)
    if operation is None:
        return None
    rows = select(
        Operation.target_ids,
        # The state payload is only parsed where it decides the count.
        case(
            (Operation.op_type.in_(SCRAPHEAPING_OP_TYPES), Operation.after_state),
            else_=None,
        ),
    ).where(Operation.target_type == TARGET_PICTURE)
    if operation.batch_id:
        rows = rows.where(Operation.batch_id == operation.batch_id).where(
            Operation.status == operation.status
        )
    else:
        rows = rows.where(Operation.id == operation.id)

    ids: set[int] = set()
    for target_ids, after_state in session.exec(rows).all():
        if after_state is None:
            ids.update(int(pid) for pid in _loads(target_ids, []))
        else:
            ids.update(lifecycle_split(_loads(after_state, {}))[0])

    scope = Picture.id.in_(scope_id_subquery(session, ids))
    favourites, high_scores = session.exec(
        select(
            func.count().filter(Picture.favourite.is_(True)),
            func.count().filter(Picture.score >= HIGH_SCORE),
        ).where(scope)
    ).one()
    first = session.exec(
        select(Picture.id)
        .where(scope)
        .order_by(
            Picture.favourite.desc(),
            func.coalesce(Picture.score, 0).desc(),
            Picture.id.desc(),
        )
        .limit(NOTICE_PREVIEW_LIMIT)
    ).all()
    return {
        "picture_count": len(ids),
        "favourite_count": favourites,
        "high_score_count": high_scores,
        "picture_ids": list(first),
    }


def operation_pictures(vault: "Vault", operation_id: int) -> Optional[dict]:
    """Vault wrapper for :func:`operation_pictures_in_session`."""
    return vault.db.run_immediate_read_task(operation_pictures_in_session, operation_id)


def _finish(
    vault: "Vault", members, touched, facets, lifecycle, origin_client_id
) -> dict:
    _emit(vault, touched, set(facets), origin_client_id, lifecycle)
    # A restore of a non-picture operation (a tag-group move) announces no
    # picture, so no event clears the stats cache, yet a stats query narrowed
    # by a group term now counts different pictures. Runs after the commit.
    if any(member.get("target_type") != TARGET_PICTURE for member in members):
        clear_stats_cache()
    return {
        "operations": members,
        "picture_ids": touched,
        "picture_count": len(touched),
        # Which of those pictures left / re-entered the scrapheap, so the client
        # can drop or re-add cards without diffing the whole grid.
        "scrapheaped_picture_ids": list((lifecycle or {}).get("scrapheaped") or []),
        "restored_picture_ids": list((lifecycle or {}).get("restored") or []),
        # What the restore could not put back because its target is gone, and
        # whether that left nothing to change, for the undo receipt.
        "skipped": list((lifecycle or {}).get("skipped") or []),
        "nothing_applied": bool((lifecycle or {}).get("nothing_applied")),
        # For the route, which writes the caption files after the response and
        # takes this out of it.
        "caption_edits": (lifecycle or {}).get("caption_edits") or {},
    }


def undo(
    vault: "Vault",
    operation_id: Optional[int] = None,
    origin_client_id: Optional[str] = None,
) -> dict:
    """Undo the newest reversible operation, or a named one, plus its batch."""
    members, touched, facets, lifecycle = vault.db.run_task(
        undo_in_session,
        operation_id,
        vault.interactive_rescore_registry,
        origin_client_id,
        vault.image_root,
    )
    return _finish(vault, members, touched, facets, lifecycle, origin_client_id)


def undo_batch(
    vault: "Vault", batch_id: str, origin_client_id: Optional[str] = None
) -> dict:
    """Undo one whole bulk action by its batch id (the sweep's report Undo)."""
    members, touched, facets, lifecycle = vault.db.run_task(
        undo_batch_in_session,
        batch_id,
        vault.interactive_rescore_registry,
        origin_client_id,
        vault.image_root,
    )
    return _finish(vault, members, touched, facets, lifecycle, origin_client_id)


def redo(
    vault: "Vault",
    origin_client_id: Optional[str] = None,
    operation_id: Optional[int] = None,
) -> dict:
    """Re-apply the most recently undone operation (and its batch)."""
    members, touched, facets, lifecycle = vault.db.run_task(
        redo_in_session,
        vault.interactive_rescore_registry,
        origin_client_id,
        vault.image_root,
        operation_id,
    )
    return _finish(vault, members, touched, facets, lifecycle, origin_client_id)
