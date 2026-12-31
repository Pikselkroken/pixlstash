"""Declarative, serialisable predicate over :class:`Picture` rows.

PixlStash selects ``Picture`` rows by the same vocabulary (score range, smart-score
bucket, resolution bucket, ComfyUI model/LoRA membership, tag include/exclude, hidden
tags, tag-confidence thresholds, format, deleted/imported flags, face presence, path
prefix, …) in several independent places.  Historically the WHERE-clause logic - down
to byte-for-byte copies of raw ``text()`` ``EXISTS`` / ``json_each`` snippets - was
duplicated across all of them.

``PredicateFilter`` is the single source of truth for that logic.  It has three
consumers:

* **compile** - :meth:`predicates` / :meth:`apply` turn the declarative fields into
  SQLAlchemy WHERE clauses (the raw ``text()`` snippets are moved here verbatim, bound
  params intact).
* **match** - :meth:`matches` narrows the same predicate set to a single picture id.
  This is exactly the set predicate restricted to one row; there is no separate
  Python-side re-implementation of the SQL semantics.  Staging auto-triage consumes
  this.
* **parse** - :meth:`from_query_params` builds the filter from request query params
  (one parser, replacing the per-route copies).

The name is ``PredicateFilter`` (not ``Filter``) because "filter" already means an
image-manipulation plugin in this codebase (see ``pixlstash/image_plugins/``).

Membership filters (``set``/``character``/``project``) are intentionally *out of
scope*: they resolve to candidate-id sets and stay in ``filter_helpers.py``.  Compose
with a pre-resolved set via the caller's own ``Picture.id.in_(...)`` clause.
"""

import json
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Sequence

from fastapi import HTTPException
from pydantic import BaseModel
from sqlalchemy import and_, case, exists, false, func, not_, or_, text
from sqlalchemy.sql.elements import ColumnElement
from sqlmodel import select

from pixlstash.db_models.dedup import DedupGroup, DedupGroupMember
from pixlstash.db_models.picture import Picture
from pixlstash.db_models.tag import TAG_SENTINEL_LIKE_PATTERN, TAG_SENTINEL_ESCAPE_CHAR
from pixlstash.pixl_logging import get_logger
from pixlstash.utils.image_processing.colour_shares import SWATCH_NAMES, swatch_index
from pixlstash.utils.query.folder_match import (
    directly_in_folder_clause,
    under_folder_clause,
)
from pixlstash.utils.workflow_ids import AUTO_PREFIX, MANUAL_PREFIX
from pixlstash.utils.service.person_tags import (
    FACE_REQUIRING_TAGS,
    OBJECT_META_TAGS,
    PERSON_TAGS,
)

logger = get_logger(__name__)

_WORKFLOW_ID_PREFIXES = (AUTO_PREFIX, MANUAL_PREFIX)
#: A ``file_path_prefix`` ending in this takes the whole folder, sub-folders
#: included, on every route. The sidebar's Folders tree sends it (#3830): its
#: rows count what is filed in a folder and below it, so the grid they open
#: has to show the same pictures.
SUBTREE_SUFFIX = "/**"

# The Inbox's periods (``?inbox=``): how far back "recently added" reaches.
# ``all`` is the Inbox with no cutoff, every picture with no person and no set.
INBOX_PERIODS: dict[str, Optional[timedelta]] = {
    "24h": timedelta(hours=24),
    "7d": timedelta(days=7),
    "14d": timedelta(days=14),
    "30d": timedelta(days=30),
    "90d": timedelta(days=90),
    "all": None,
}


def inbox_cutoff(period: Optional[str]) -> Optional[datetime]:
    """The earliest ``imported_at`` an Inbox ``period`` admits.

    Args:
        period: A key of :data:`INBOX_PERIODS`, or ``None`` for no Inbox.

    Returns:
        The cutoff in UTC, or ``None`` for no Inbox and for ``all``.

    Raises:
        HTTPException: 422 for a period that is not one of the keys, rather
            than an Inbox silently widened to every picture.
    """
    if period is None:
        return None
    if period not in INBOX_PERIODS:
        raise HTTPException(
            status_code=422,
            detail=f"Invalid inbox: must be one of {', '.join(INBOX_PERIODS)}",
        )
    span = INBOX_PERIODS[period]
    return None if span is None else datetime.now(timezone.utc) - span


def inbox_character_id(inbox: Optional[str], character_id):
    """The person filter a view reads: the Inbox reads the unassigned view.

    The Inbox is the unassigned view narrowed to its period, whatever person
    the request names. It is both halves of "unassigned", so a caller that
    also reads ``unassigned_by`` drops it for the Inbox.

    Args:
        inbox: The request's ``inbox`` period, or ``None`` for no Inbox.
        character_id: The person filter the request names.

    Returns:
        ``"UNASSIGNED"`` for the Inbox, else *character_id* unchanged.
    """
    return character_id if inbox is None else "UNASSIGNED"


def parse_instant(name: str, raw: Optional[str]) -> Optional[datetime]:
    """An ISO 8601 date or instant from a query param, as an aware UTC datetime.

    The date filter's bounds (``created_from`` / ``created_before``). The grid
    sends instants (the user's local midnight in UTC), so a day means the
    user's day; a bare date or a naive time is read as UTC.

    Raises:
        HTTPException: 422 for a value that is not ISO 8601, rather than a
            filter silently dropped.
    """
    if raw is None or raw == "":
        return None
    try:
        value = datetime.fromisoformat(raw)
    except (TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=422,
            detail=f"Invalid {name}: must be an ISO 8601 date or time",
        ) from exc
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


# In a workflow filter's key list, a workflow whose runs file on it and whose
# pictures are therefore NOT a plain variant's (``!manual:<uuid>``,
# ``!auto:<digest>``). See :func:`workflow_keys_predicate`.
NOT_MADE_BY = "!"
# The workflow a held variant (:data:`RUN_VARIANT`) must have been run by
# (``=manual:<uuid>``): one run-filed workflow's own runs, narrowed by a LoRA.
ONLY_MADE_BY = "="
# A variant counted only in a picture an :data:`ONLY_MADE_BY` workflow's run
# made (``@<structural hash>``), where a plain variant is counted in every
# picture no run-filed workflow made.
RUN_VARIANT = "@"


def _in_json(column, values: Sequence[str]) -> ColumnElement:
    """``column IN values`` as one bound JSON array, through ``json_each``.

    An ``IN`` list would bind one parameter per value and meet SQLite's cap,
    which several workflows' variants together can reach.
    """
    rows = func.json_each(json.dumps(sorted(values))).table_valued("value")
    return column.in_(select(rows.c.value))


def made_by_run_filed(live: Sequence[str]) -> ColumnElement:
    """``picture.run_workflow_id`` names one of the *live* run-filed workflows.

    *live* is ``workflow_card_reads.run_filed_workflow_ids``: the manual
    workflows the hub holds and the automatic ones the owner saved over. A
    picture naming a manual workflow that has since been deleted is in none.
    """
    return _in_json(Picture.run_workflow_id, live)


def filed_as(live: Sequence[str]) -> ColumnElement:
    """The key a kept picture is filed under: the workflow whose run made it, else its variant.

    A picture made by a run of a workflow whose runs file on it
    (``run_workflow_id`` in *live*: a manual workflow, or an automatic one
    the owner saved over) belongs to THAT workflow while it lives, not to the
    automatic one its variant is in. Every per-workflow read of pictures (the
    grid's counts and covers, a workflow's pictures, its recipes' credit and
    looks) groups or narrows by this, so such a workflow's id is one more key
    beside the variants (``workflow_card_reads.picture_keys``).
    """
    if not live:
        return Picture.workflow_structural_hash
    return case(
        (made_by_run_filed(live), Picture.run_workflow_id),
        else_=Picture.workflow_structural_hash,
    )


def workflow_keys_predicate(keys: Sequence[str]) -> ColumnElement:
    """The pictures a resolved workflow filter names.

    *keys* is what ``routes/pictures/_listing._resolve_workflow_filter``
    resolves ``?workflow=`` to, for one workflow or several (OR'd):

    * a workflow id (``manual:``, ``auto:``): the pictures its own runs made,
      by ``run_workflow_id``. A manual workflow's only key; a saved-over
      automatic one's beside its variants;
    * a variant: its pictures, less those a :data:`NOT_MADE_BY` workflow's
      run made. A run-filed workflow's picture is that workflow's and never
      the one its variant is in, while it lives;
    * a :data:`RUN_VARIANT`: that variant's pictures made by a run of an
      :data:`ONLY_MADE_BY` workflow (its runs, narrowed by a LoRA).

    Empty matches nothing.
    """
    own = [key for key in keys if key.startswith(_WORKFLOW_ID_PREFIXES)]
    excluded = [key[1:] for key in keys if key.startswith(NOT_MADE_BY)]
    only = [key[1:] for key in keys if key.startswith(ONLY_MADE_BY)]
    held = [key[1:] for key in keys if key.startswith(RUN_VARIANT)]
    variants = [
        key
        for key in keys
        if key not in own and key[:1] not in (NOT_MADE_BY, ONLY_MADE_BY, RUN_VARIANT)
    ]
    found = _in_json(Picture.workflow_structural_hash, variants)
    if excluded:
        found = and_(
            found,
            or_(Picture.run_workflow_id.is_(None), not_(made_by_run_filed(excluded))),
        )
    if held:
        found = or_(
            found,
            and_(
                _in_json(Picture.workflow_structural_hash, held),
                _in_json(Picture.run_workflow_id, only),
            ),
        )
    return or_(_in_json(Picture.run_workflow_id, own), found) if own else found


# Tag vocabularies for the live "Impossible tags" grid filters, lowercased once for
# case-insensitive SQL membership.
_FACE_REQUIRING_LOWER = sorted(FACE_REQUIRING_TAGS)
_PERSON_LOWER = sorted(PERSON_TAGS)
_OBJECT_META_LOWER = sorted(OBJECT_META_TAGS)

# "This picture holds a face the extractor actually found", i.e. not the
# ``face_index == -1`` sentinel it writes when it found none. One spelling,
# because the stack-leader collapse and the row filter must agree exactly.
_HAS_REAL_FACE_SQL = (
    "EXISTS (SELECT 1 FROM face WHERE face.picture_id = picture.id "
    "AND face.face_index != -1)"
)

# The shared no-real-face test (only sentinel faces, ``face_index == -1``).
_NO_REAL_FACE_SQL = (
    "NOT EXISTS (SELECT 1 FROM face WHERE face.picture_id = picture.id "
    "AND face.face_index != -1)"
)


def parse_colour_entry(entry: str) -> tuple[int, float]:
    """Read one ``colour=<swatch>:<min_percent>`` entry into (swatch index, bound).

    A malformed entry, an unknown swatch or a percent outside 0-100 is a client
    error: 422 with the reason, never a server fault.
    """
    name, sep, raw_percent = entry.partition(":")
    index = swatch_index(name.strip().lower()) if sep else None
    if index is None:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Invalid colour {entry!r}: expected <swatch>:<percent> with swatch one "
                f"of {', '.join(SWATCH_NAMES)}"
            ),
        )
    try:
        bound = float(raw_percent)
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail=f"Invalid colour {entry!r}: percent must be a number from 0 to 100",
        ) from exc
    if not 0.0 <= bound <= 100.0:
        raise HTTPException(
            status_code=422,
            detail=f"Invalid colour {entry!r}: percent must be a number from 0 to 100",
        )
    return index, bound


def parse_tag_confidence_entry(entry: str) -> tuple[str, float]:
    """Read one ``tag_confidence_above``/``_below`` entry, ``<tag>:<confidence>``.

    An entry with no ``:``, or a confidence that is not a number from 0 to 1,
    is a client error: 422 with the reason, never a server fault.
    """
    tag, sep, raw_confidence = entry.rpartition(":")
    try:
        confidence = float(raw_confidence)
    except ValueError:
        confidence = None
    # ``not 0 <= x <= 1`` also refuses nan, which fails every comparison.
    if not sep or confidence is None or not 0.0 <= confidence <= 1.0:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Invalid tag confidence {entry!r}: expected <tag>:<confidence> "
                "with a number from 0 to 1 for the confidence"
            ),
        )
    return tag, confidence


# SQLite's INTEGER is 64-bit, so no row id is larger than this.
_SQLITE_MAX_INT = 2**63 - 1


def numeric_id(text: str) -> Optional[int]:
    """The row id *text* names when it is a run of ASCII digits, else ``None``.

    ``str.isdigit()`` alone also passes "³" and other Unicode digits, which
    ``int()`` refuses, and a run longer than ``int()`` converts (4,300 digits
    on Python 3.11+). A number past 64 bits fits no row and overflows the
    SQLite bind. None of them names a row.
    """
    if not text.isascii() or not text.isdigit():
        return None
    # Leading zeros name the same id; past 19 significant digits no 64-bit id
    # fits.
    significant = text.lstrip("0") or "0"
    if len(significant) > len(str(_SQLITE_MAX_INT)):
        return None
    value = int(significant)
    return value if value <= _SQLITE_MAX_INT else None


def base_character_first(
    character_ids: list[int], base_character_id_value: str | None
) -> list[int]:
    """Put the person a difference starts from at the front of a selection.

    A difference takes the pictures of the other people away from those of the
    first one. The listing, the statistics and the search all order the people
    with this, so that all three start from the same person.

    Args:
        character_ids: The selected people, in id order.
        base_character_id_value: The raw ``base_character_id`` query value. It
            names no further person: it counts only when it is one of
            ``character_ids``. Without it, a difference starts from the lowest
            id.

    Returns:
        The same people, the base first.
    """
    if base_character_id_value is None:
        return character_ids
    base_id = numeric_id(base_character_id_value)
    if base_id is None:
        logger.warning(
            "Ignoring invalid base_character_id value %r", base_character_id_value
        )
    if base_id not in character_ids:
        return character_ids
    return [base_id] + [cid for cid in character_ids if cid != base_id]


def json_id(value: object) -> int:
    """The row id a JSON id-list entry names: an int, or a run of ASCII digits.

    ``int()`` reads ``1.5`` and ``true`` as row 1. Either form past 64 bits
    names no row and overflows the SQLite bind.

    Raises:
        ValueError: For any other value, ``bool`` included.
    """
    if (
        isinstance(value, int)
        and not isinstance(value, bool)
        and abs(value) <= _SQLITE_MAX_INT
    ):
        return value
    if isinstance(value, str):
        parsed = numeric_id(value)
        if parsed is not None:
            return parsed
    raise ValueError(f"not a row id: {value!r}")


def parse_face_cluster(
    character_id, cluster_raw, threshold_raw
) -> tuple[int, int, Optional[float]]:
    """Read ``face_cluster`` and ``face_cluster_threshold`` with their person.

    Returns (character id, cluster number, threshold), the threshold ``None``
    when the request gives none. A cluster is one person's, so a
    *character_id* that is not one person's id is a 422, as are a number
    below 1 and a threshold outside 0.05-0.95.
    """
    if isinstance(character_id, str):
        character_id = numeric_id(character_id)
    if not isinstance(character_id, int):
        raise HTTPException(
            status_code=422, detail="face_cluster needs one person's character_id"
        )
    try:
        number = int(cluster_raw)
        threshold = None if threshold_raw is None else float(threshold_raw)
    except (TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=422,
            detail=f"Invalid face_cluster {cluster_raw!r} or "
            f"face_cluster_threshold {threshold_raw!r}",
        ) from exc
    if number < 1 or (threshold is not None and not 0.05 <= threshold <= 0.95):
        raise HTTPException(
            status_code=422,
            detail="face_cluster counts from 1; face_cluster_threshold is 0.05-0.95",
        )
    return character_id, number, threshold


# The spellings a route's declared ``bool`` query parameter accepts, in any case.
_FLAG_SPELLINGS = {
    **dict.fromkeys(("1", "true", "t", "yes", "y", "on"), True),
    **dict.fromkeys(("0", "false", "f", "no", "n", "off"), False),
}


def is_truthy_flag(raw) -> bool:
    """Read a boolean query parameter as a route's declared ``bool`` would.

    ``unscored=1`` is the contract. An absent parameter is False, and a value
    that is none of ``_FLAG_SPELLINGS`` is a 422, so a hand-written URL reads
    the same here as on a route that declares the parameter.
    """
    if raw is None:
        return False
    if isinstance(raw, bool):
        return raw
    flag = _FLAG_SPELLINGS.get(str(raw).lower())
    if flag is None:
        raise HTTPException(status_code=422, detail=f"Invalid boolean {raw!r}")
    return flag


# Tag-group terms travel inside the ordinary ``tag`` / ``rejected_tag`` params:
# ``__group:<id>`` is "any tag filed in that group", ``__group:none`` is "any tag
# filed nowhere". Anything else stays a literal tag name, as it always was.
GROUP_TERM_PREFIX = "__group:"
GROUP_TERM_NONE = "__group:none"


def _within_sqlite_int(value: int) -> int:
    """``value`` held to SQLite's 64-bit INTEGER range, so binding it cannot
    overflow the driver. No stored score lies outside it, so a score bound past
    the range filters like the nearest one inside."""
    return max(-_SQLITE_MAX_INT - 1, min(value, _SQLITE_MAX_INT))


def _group_term_id(term: str) -> Optional[int]:
    """The group id a ``__group:<digits>`` term names, else ``None``."""
    if not term.startswith(GROUP_TERM_PREFIX):
        return None
    digits = term[len(GROUP_TERM_PREFIX) :]
    if not digits or not digits.isascii() or not digits.isdigit():
        return None
    # An id past 64 bits cannot name a group, so it binds to a value no group
    # can have (ids start at 1) rather than overflowing the driver.
    value = numeric_id(digits)
    return -1 if value is None else value


def _group_term_clause(
    term: str, index: int, negate: bool
) -> Optional[tuple[str, dict]]:
    """SQL for one group term in a has (``negate=False``) or lacks list.

    Returns ``None`` when *term* is a literal tag, so the caller keeps its own
    exact-name clause. ``has`` means "some tag of the picture matches"; ``lacks``
    is the negation of that same EXISTS, so a picture lacks a group only when it
    carries none of the group's tags.
    """
    # The has and lacks lists are numbered from 0 each, and their clauses land
    # in one statement, so the list is part of every bind name.
    side = "lacks" if negate else "has"
    group_id = _group_term_id(term)
    if group_id is not None:
        name = f"tg_group_{side}_{index}"
        body = (
            "EXISTS (SELECT 1 FROM tag JOIN tag_group_member m ON m.tag = tag.tag "
            f"WHERE tag.picture_id = picture.id AND m.group_id = :{name})"
        )
        params: dict = {name: group_id}
    elif term == GROUP_TERM_NONE:
        prefix = f"tg_unfiled_{side}_{index}"
        # A tag is unfiled when no tag_group_member row names it. Pending-retag
        # sentinels are machine bookkeeping, not user tags, so they never count.
        body = (
            "EXISTS (SELECT 1 FROM tag WHERE tag.picture_id = picture.id AND "
            f"tag.tag NOT LIKE :{prefix}_pattern ESCAPE '{TAG_SENTINEL_ESCAPE_CHAR}' "
            "AND NOT EXISTS (SELECT 1 FROM tag_group_member m WHERE m.tag = tag.tag)"
            ")"
        )
        params = {f"{prefix}_pattern": TAG_SENTINEL_LIKE_PATTERN}
    else:
        return None
    return (f"NOT {body}" if negate else body), params


def _tag_in_exists(prefix: str, tags_lower: list[str]) -> tuple[str, dict]:
    """Return an ``EXISTS (a tag in tags_lower)`` SQL fragment + its bind params.

    ``prefix`` namespaces the bound params so several fragments can coexist in one
    statement without collision.
    """
    placeholders = ", ".join(f":{prefix}_{i}" for i in range(len(tags_lower)))
    sql = (
        f"EXISTS (SELECT 1 FROM tag WHERE tag.picture_id = picture.id "
        f"AND LOWER(tag.tag) IN ({placeholders}))"
    )
    return sql, {f"{prefix}_{i}": t for i, t in enumerate(tags_lower)}


def comfyui_leaf_parts(
    models_filter: Optional[List[str]],
    loras_filter: Optional[List[str]],
) -> tuple[list[str], dict]:
    """Build the leaf ``json_each EXISTS`` SQL fragments for ComfyUI membership.

    Returns the fragments, each testing the ``picture`` row, plus their
    bind-param dict.  This is the single definition of the ComfyUI leaf
    snippet; callers decide how to combine the fragments (``AND`` of separate
    clauses vs. ``OR`` within one clause, with or without stack expansion).
    """
    self_parts: list[str] = []
    bind_params: dict = {}
    if models_filter:
        for i, m in enumerate(models_filter):
            self_parts.append(
                f"EXISTS (SELECT 1 FROM json_each(picture.comfyui_models) WHERE value = :cmf_{i})"
            )
            bind_params[f"cmf_{i}"] = m
    if loras_filter:
        for i, m in enumerate(loras_filter):
            self_parts.append(
                f"EXISTS (SELECT 1 FROM json_each(picture.comfyui_loras) WHERE value = :clf_{i})"
            )
            bind_params[f"clf_{i}"] = m
    return self_parts, bind_params


class PredicateFilter(BaseModel):
    """A declarative, serialisable predicate over ``Picture`` rows.

    All fields are optional / defaulted.  The defaults describe the predicate used by
    a "give me the matching live pictures" query: non-deleted, no other restrictions
    - which is exactly what single-picture :meth:`matches` wants for auto-triage.

    Each builder site sets the subset of fields it needs and toggles the
    flag fields (``include_deleted`` / ``only_deleted`` / ``apply_deleted_filter`` /
    ``include_unimported``) so that the centralised compiler reproduces that site's
    emitted predicate exactly.
    """

    # --- intrinsic attribute predicates ---
    format: Optional[List[str]] = None
    min_score: Optional[int] = None
    max_score: Optional[int] = None
    # "Never rated by the user". Both states are reachable in production: a
    # picture that was never touched keeps ``score IS NULL``, while clicking the
    # current star again writes a literal 0 (``POST /pictures/apply-scores``
    # accepts 0..5 and nothing normalises it back to NULL). To a user those are
    # the same thing, so the predicate covers both. Given with a score range it
    # widens the range to take the unrated in too.
    unscored: bool = False
    # "Favourites only": the owner's hearted pictures (``picture.favourite``).
    favourite_only: bool = False
    # "Pictures whose colour summary has at least N% of a swatch": repeatable
    # ``<swatch>:<min_percent>`` entries, ANDed. Read from ``picture.colour_shares``
    # (see :mod:`pixlstash.utils.image_processing.colour_shares`). NULL and "[]"
    # never match, because ``json_extract`` of them is NULL.
    colour_filter: Optional[List[str]] = None
    smart_score_bucket: Optional[str] = None
    resolution_bucket: Optional[str] = None
    comfyui_models_filter: Optional[List[str]] = None
    comfyui_loras_filter: Optional[List[str]] = None
    # "The pictures made by this workflow": its variants (or a manual one's
    # own id), resolved from the hub BEFORE the query is built, because the
    # workflows live in the hub and the pictures live in the vault - there is
    # no join to write (:func:`workflow_keys_predicate`). ``None`` is no
    # filter; an empty list is a workflow with no filed variant and must match
    # nothing, so every read of this field tests ``is not None`` rather than
    # truthiness.
    workflow_structural_hashes: Optional[List[str]] = None
    tags_filter: Optional[List[str]] = None
    tags_rejected_filter: Optional[List[str]] = None
    hidden_tags_filter: Optional[List[str]] = None
    tags_confidence_above_filter: Optional[List[str]] = None
    tags_confidence_below_filter: Optional[List[str]] = None
    face_filter: Optional[str] = None
    # The grid's "Stacks" segment: ``"stacked"`` / ``"unstacked"`` / ``"unresolved"``.
    # "All" is the absence of the filter, so it is spelled as ``None`` rather than as a
    # fourth value the compiler would have to recognise and then ignore.  The first two
    # read the picture's own stack membership; ``"unresolved"`` is dedup-queue state, so
    # it is the one value that leaves the ``picture`` table.  An unrecognised value
    # compiles to no predicate (same as ``face_filter``).
    stack_state: Optional[str] = None
    # "Impossible tags" grid filters - live, computed from the picture's own tags/faces
    # (no precomputed queue). Recognised kinds: ``"no_face"`` (no detected face yet a
    # face-requiring tag) and ``"no_humans"`` (no face, tagged "no humans"/"scenery", yet
    # a person-tag). Multiple kinds are OR'd. Only ever narrows a scope-enforced listing.
    impossible_sources: Optional[List[str]] = None
    file_path_prefix: Optional[str] = None
    # ``find()`` browses a folder and shows direct children only (separator-aware,
    # LIKE-escaped).  The stats sidebar instead aggregates the whole sub-tree under a
    # prefix.  ``True`` selects the children-only behaviour; ``False`` the sub-tree
    # behaviour (separator-aware and LIKE-escaped too).
    file_path_prefix_children_only: bool = True
    import_source_folder: Optional[str] = None
    # Added at or after this time (the Inbox's period, see ``inbox_cutoff``).
    imported_since: Optional[datetime] = None
    # The date filter: created at or after ``created_from`` and strictly before
    # ``created_before``, either alone for "newer than" / "older than". A picture
    # with no ``created_at`` matches neither.
    created_from: Optional[datetime] = None
    created_before: Optional[datetime] = None

    # --- scope / lifecycle flags ---
    include_deleted: bool = False
    only_deleted: bool = False
    # When ``False`` the caller applies the deleted predicate itself (e.g. woven into
    # a membership branch) and the compiler emits no ``deleted`` clause.
    apply_deleted_filter: bool = True
    include_unimported: bool = True

    def _smart_score_bucket_predicates(self) -> list[ColumnElement]:
        bucket = self.smart_score_bucket
        if bucket == "unscored":
            return [Picture.smart_score.is_(None)]
        if bucket == "1-2":
            return [Picture.smart_score.is_not(None), Picture.smart_score < 2.0]
        if bucket == "2-3":
            return [Picture.smart_score >= 2.0, Picture.smart_score < 3.0]
        if bucket == "3-4":
            return [Picture.smart_score >= 3.0, Picture.smart_score < 4.0]
        if bucket == "4-5":
            return [Picture.smart_score >= 4.0]
        return []

    def _resolution_bucket_predicates(self) -> list[ColumnElement]:
        bucket = self.resolution_bucket
        if bucket == "unknown":
            return [or_(Picture.width.is_(None), Picture.height.is_(None))]
        area = Picture.width * Picture.height
        not_null = [Picture.width.is_not(None), Picture.height.is_not(None)]
        if bucket == "lt1mp":
            return [*not_null, area < 1_000_000]
        if bucket == "1-4mp":
            return [*not_null, area >= 1_000_000, area < 4_000_000]
        if bucket == "4-8mp":
            return [*not_null, area >= 4_000_000, area < 8_000_000]
        if bucket == "8-16mp":
            return [*not_null, area >= 8_000_000, area < 16_000_000]
        if bucket == "16plus":
            return [*not_null, area >= 16_000_000]
        return []

    def file_path_prefix_predicates(self) -> list[ColumnElement]:
        """The "in this folder" clauses.

        Public because the stack-leader collapse compiles them too: with a
        folder scope the stack's global position-0 member can live in another
        folder, so the collapse has to know which members are in scope, and a
        second spelling of "in this folder" is how it gets that wrong.
        """
        target = Picture
        if self.file_path_prefix is None:
            return []
        if self.file_path_prefix.endswith(SUBTREE_SUFFIX):
            folder = self.file_path_prefix[: -len(SUBTREE_SUFFIX)]
            # Library rows are stored `/`-joined, but a row written by older
            # code may carry `\` between its levels, so both spellings match.
            # ponytail: a row stored absolute is counted by the tree and not
            # matched here; add the root-joined spelling if such rows show up.
            return [
                or_(
                    under_folder_clause(target.file_path, folder),
                    under_folder_clause(target.file_path, folder.replace("/", "\\")),
                )
            ]
        # Either separator after the folder, compared case-sensitively: the
        # same rule as the duplicate queue's folder scope (folder_match).
        if not self.file_path_prefix_children_only:
            # Sub-tree match used by the stats sidebar.
            return [under_folder_clause(target.file_path, self.file_path_prefix)]
        # Only the folder's own files, not those in its sub-folders.
        return [directly_in_folder_clause(target.file_path, self.file_path_prefix)]

    def face_predicates(self) -> list[ColumnElement]:
        """The "has a real face" / "has none" clauses.

        Public and separate from :meth:`predicates` because the stack-leader
        collapse needs the SAME clause: a face facet can hide a stack's global
        position-0 member (the cover is often the tidy shot and the face is on a
        sibling), so the collapse has to know which members are in scope, and a
        second spelling of "has a face" is how it gets that wrong.

        ``face_index == -1`` is the sentinel row the extractor writes for a
        picture it found NO face in, so both directions exclude it.
        """
        if self.face_filter == "with_face":
            return [text(_HAS_REAL_FACE_SQL)]
        if self.face_filter == "without_face":
            return [text(f"NOT {_HAS_REAL_FACE_SQL}")]
        return []

    def favourite_predicates(self) -> list[ColumnElement]:
        """The "Favourites only" clause.

        Public for the stack-leader collapse, like :meth:`face_predicates`: the
        heart is often on a stack member that is not its global cover.
        """
        return [Picture.favourite.is_(True)] if self.favourite_only else []

    def created_predicates(self) -> list[ColumnElement]:
        """The date filter's clauses on ``created_at``.

        Public for the stack-leader collapse, like :meth:`favourite_predicates`:
        a stack's members are often made on different days.
        """
        preds: list[ColumnElement] = []
        if self.created_from is not None:
            preds.append(Picture.created_at >= self.created_from)
        if self.created_before is not None:
            preds.append(Picture.created_at < self.created_before)
        return preds

    def colour_predicates(self) -> list[ColumnElement]:
        """One clause per ``colour`` entry, each a bound comparison on a JSON index."""
        preds: list[ColumnElement] = []
        for i, entry in enumerate(self.colour_filter or []):
            index, bound = parse_colour_entry(entry)
            preds.append(
                text(
                    f"json_extract(picture.colour_shares, '$[{index}]') >= :colour_min_{i}"
                ).bindparams(**{f"colour_min_{i}": bound})
            )
        return preds

    def predicates(
        self, stack_scope: ColumnElement | None = None
    ) -> list[ColumnElement]:
        """Compile this filter to a list of SQLAlchemy WHERE clauses.

        The clauses are intended to be ANDed together (``stmt.where(*predicates)``).
        ComfyUI membership is emitted as one clause per model/LoRA (AND semantics);
        ``Picture.find`` deliberately keeps its own OR + stack-expansion variant and
        therefore leaves ``comfyui_*_filter`` unset here.

        ``stack_scope`` is a share link's scope clause; ``stacked`` and
        ``unstacked`` then count only the stack members inside it (see
        ``in_a_live_stack``), and ``unresolved`` matches nothing. It is an
        argument, not a field, because a clause does not serialise.
        """
        preds: list[ColumnElement] = []

        if self.apply_deleted_filter:
            if self.only_deleted:
                preds.append(Picture.deleted.is_(True))
            elif not self.include_deleted:
                preds.append(Picture.deleted.is_(False))

        if not self.include_unimported:
            preds.append(Picture.imported_at.is_not(None))

        preds.extend(self.file_path_prefix_predicates())

        if self.import_source_folder:
            preds.append(Picture.import_source_folder == self.import_source_folder)

        if self.imported_since is not None:
            preds.append(Picture.imported_at >= self.imported_since)

        if self.format:
            preds.append(Picture.format.in_(self.format))

        score_range: list[ColumnElement] = []
        if self.min_score is not None:
            score_range.append(Picture.score >= _within_sqlite_int(self.min_score))
        if self.max_score is not None:
            score_range.append(Picture.score <= _within_sqlite_int(self.max_score))
        if self.unscored:
            # With a range, unscored is added to it ("3-4 plus the unrated"),
            # alone it is the unrated only.
            unrated = or_(Picture.score.is_(None), Picture.score == 0)
            preds.append(or_(and_(*score_range), unrated) if score_range else unrated)
        else:
            preds.extend(score_range)

        preds.extend(self.favourite_predicates())
        preds.extend(self.colour_predicates())
        preds.extend(self.created_predicates())

        preds.extend(self._smart_score_bucket_predicates())
        preds.extend(self._resolution_bucket_predicates())

        if self.tags_filter:
            for i, tag in enumerate(self.tags_filter):
                group = _group_term_clause(tag, i, negate=False)
                if group is not None:
                    preds.append(text(group[0]).bindparams(**group[1]))
                    continue
                preds.append(
                    text(
                        f"EXISTS (SELECT 1 FROM tag WHERE tag.picture_id = picture.id AND tag.tag = :tag_filter_{i})"
                    ).bindparams(**{f"tag_filter_{i}": tag})
                )

        if self.tags_rejected_filter:
            for i, tag in enumerate(self.tags_rejected_filter):
                group = _group_term_clause(tag, i, negate=True)
                if group is not None:
                    preds.append(text(group[0]).bindparams(**group[1]))
                    continue
                preds.append(
                    text(
                        f"NOT EXISTS (SELECT 1 FROM tag WHERE tag.picture_id = picture.id AND tag.tag = :rejected_tag_filter_{i})"
                    ).bindparams(**{f"rejected_tag_filter_{i}": tag})
                )

        if self.hidden_tags_filter:
            placeholders = ", ".join(
                f":ht_{i}" for i in range(len(self.hidden_tags_filter))
            )
            preds.append(
                text(
                    f"NOT EXISTS (SELECT 1 FROM tag WHERE tag.picture_id = picture.id"
                    f" AND LOWER(tag.tag) IN ({placeholders}))"
                ).bindparams(
                    **{f"ht_{i}": t for i, t in enumerate(self.hidden_tags_filter)}
                )
            )

        if self.tags_confidence_above_filter:
            for i, entry in enumerate(self.tags_confidence_above_filter):
                tag, threshold = parse_tag_confidence_entry(entry)
                if threshold <= 0.0:
                    # NOTE: the whole disjunction is wrapped in an extra outer pair of
                    # parentheses.  SQL ``AND`` binds tighter than ``OR``, so without
                    # the wrapper this clause leaks its ``OR`` when ANDed with the
                    # other predicates (e.g. the ``Picture.id == id`` narrowing in
                    # ``matches()``), letting the second branch escape every other
                    # filter.  The pre-refactor copies omitted this wrapper.
                    preds.append(
                        text(
                            f"(("
                            f"EXISTS (SELECT 1 FROM tag_prediction WHERE tag_prediction.picture_id = picture.id"
                            f" AND tag_prediction.tag = :ca_tag_{i} AND tag_prediction.confidence >= :ca_thresh_{i})"
                            f" AND NOT EXISTS (SELECT 1 FROM tag WHERE tag.picture_id = picture.id AND tag.tag = :ca_tag_{i})"
                            f") OR ("
                            f"EXISTS (SELECT 1 FROM tag WHERE tag.picture_id = picture.id AND tag.tag = :ca_tag_{i})"
                            f" AND NOT EXISTS (SELECT 1 FROM tag_prediction WHERE tag_prediction.picture_id = picture.id AND tag_prediction.tag = :ca_tag_{i})"
                            f"))"
                        ).bindparams(
                            **{f"ca_tag_{i}": tag, f"ca_thresh_{i}": threshold}
                        )
                    )
                else:
                    preds.append(
                        text(
                            f"EXISTS (SELECT 1 FROM tag_prediction WHERE tag_prediction.picture_id = picture.id"
                            f" AND tag_prediction.tag = :ca_tag_{i} AND tag_prediction.confidence >= :ca_thresh_{i})"
                            f" AND NOT EXISTS (SELECT 1 FROM tag WHERE tag.picture_id = picture.id AND tag.tag = :ca_tag_{i})"
                        ).bindparams(
                            **{f"ca_tag_{i}": tag, f"ca_thresh_{i}": threshold}
                        )
                    )

        if self.tags_confidence_below_filter:
            for i, entry in enumerate(self.tags_confidence_below_filter):
                tag, threshold = parse_tag_confidence_entry(entry)
                preds.append(
                    text(
                        f"EXISTS (SELECT 1 FROM tag_prediction WHERE tag_prediction.picture_id = picture.id"
                        f" AND tag_prediction.tag = :cb_tag_{i} AND tag_prediction.confidence < :cb_thresh_{i})"
                        f" AND EXISTS (SELECT 1 FROM tag WHERE tag.picture_id = picture.id AND tag.tag = :cb_tag_{i})"
                    ).bindparams(**{f"cb_tag_{i}": tag, f"cb_thresh_{i}": threshold})
                )

        # ComfyUI membership: AND of one EXISTS per model/LoRA (used by
        # semantic_search / listing-candidate / grouped-misc sites).  ``find()`` does
        # not set these fields - it applies its own OR + stack-expansion variant.
        if self.comfyui_models_filter:
            for i, m in enumerate(self.comfyui_models_filter):
                preds.append(
                    text(
                        f"EXISTS (SELECT 1 FROM json_each(picture.comfyui_models) WHERE value = :cmf_{i})"
                    ).bindparams(**{f"cmf_{i}": m})
                )
        if self.comfyui_loras_filter:
            for i, m in enumerate(self.comfyui_loras_filter):
                preds.append(
                    text(
                        f"EXISTS (SELECT 1 FROM json_each(picture.comfyui_loras) WHERE value = :clf_{i})"
                    ).bindparams(**{f"clf_{i}": m})
                )
        if self.workflow_structural_hashes is not None:
            # ponytail: one expanding IN, unchunked. SQLite's parameter ceiling
            # is 32,766 on the bundled builds, so a card would need that many
            # variants to reach it; a temp table and a join if one ever does.
            preds.append(workflow_keys_predicate(self.workflow_structural_hashes))

        preds.extend(self.face_predicates())

        if self.stack_state in ("stacked", "unstacked"):
            # Both halves ask "is this picture in a stack that is still a stack",
            # not "does this row carry a stack_id". A soft-deleted picture keeps
            # its stack_id so a Scrapheap restore can put it back, so a stack
            # whose other members are all scrapheaped leaves one live picture
            # still carrying one. Keying on the column alone served that survivor
            # under `stacked` while the grid drew it as a plain picture, because
            # `_enrich_stack_counts` counts live members and `StackBadge` hides
            # below two. It also fell out of `unstacked`, so it appeared under
            # neither. Collapsing a stack to its cover produces that state every
            # time, which is how a rare inconsistency became a guaranteed one.
            #
            # Imported lazily for the same reason `live_groups_filter` below is:
            # `db_models.picture` sits between this module and that one.
            from pixlstash.services.stack_membership import in_a_live_stack

            live_stack = in_a_live_stack(stack_scope)
            preds.append(live_stack if self.stack_state == "stacked" else ~live_stack)
        elif self.stack_state == "unresolved" and stack_scope is not None:
            # The duplicate queue is the owner's, and a group can hold pictures
            # outside a share link's grant, so under a link nothing is undecided.
            preds.append(false())
        elif self.stack_state == "unresolved":
            # A picture the duplicate detector grouped with others and nobody has
            # ruled on yet. Deliberately keyed on ``DedupGroup.resolved`` alone and
            # NOT on the caller's tier policy, so this matches what the sidebar
            # badge counts (see ``DedupGroup.resolved``); filtering by tier here
            # would show a count the grid could not account for.
            #
            # ``live_groups_filter`` is the OTHER half of what the badge counts,
            # and leaving it out is what let a scrapheaped partner keep marking
            # its survivor: the group had left the queue and the badge, but the
            # grid still called the remaining picture unresolved. It is imported
            # lazily for the same reason ``Picture.find`` imports this module
            # lazily: ``db_models.picture`` sits between the two.
            from pixlstash.services.dedup_tier_service import live_groups_filter

            preds.append(
                exists(
                    select(DedupGroupMember.picture_id)
                    .join(DedupGroup, DedupGroup.id == DedupGroupMember.group_id)
                    .where(
                        DedupGroupMember.picture_id == Picture.id,
                        DedupGroup.resolved.is_(False),
                        live_groups_filter(),
                    )
                )
            )

        if self.impossible_sources:
            # Each selected kind is a live "impossible combination" predicate over the
            # picture's own tags/faces (no precomputed queue). Multiple selected kinds
            # are OR'd, so the grid shows a picture matching ANY chosen filter.
            clauses: list[ColumnElement] = []
            if "no_face" in self.impossible_sources:
                # No detected face, yet carries a face-requiring tag.
                face_exists, fp = _tag_in_exists("imp_face", _FACE_REQUIRING_LOWER)
                clauses.append(
                    text(f"({_NO_REAL_FACE_SQL} AND {face_exists})").bindparams(**fp)
                )
            if "no_humans" in self.impossible_sources:
                # No detected face, tagged "no humans"/"scenery", yet carries a person-tag.
                meta_exists, mp = _tag_in_exists("imp_meta", _OBJECT_META_LOWER)
                person_exists, pp = _tag_in_exists("imp_person", _PERSON_LOWER)
                clauses.append(
                    text(
                        f"({_NO_REAL_FACE_SQL} AND {meta_exists} AND {person_exists})"
                    ).bindparams(**mp, **pp)
                )
            if clauses:
                preds.append(or_(*clauses))

        return preds

    def apply(self, stmt, stack_scope: ColumnElement | None = None):
        """Apply every compiled predicate to ``stmt`` and return the new statement."""
        for clause in self.predicates(stack_scope):
            stmt = stmt.where(clause)
        return stmt

    def matches(self, session, picture_id: int) -> bool:
        """Return ``True`` if the single picture ``picture_id`` satisfies this filter.

        This is the set predicate narrowed to one id - the hook consumed by staging
        auto-triage.  There is no separate Python-side evaluator; the SQL semantics
        are the same as the set queries.
        """
        stmt = self.apply(select(Picture.id)).where(Picture.id == picture_id)
        return session.exec(stmt).first() is not None

    @classmethod
    def from_query_params(
        cls, request, *, children_only: bool = True
    ) -> "PredicateFilter":
        """Build a filter from the intrinsic-attribute query params on ``request``.

        Covers the vocabulary shared by the picture-listing routes.  Membership
        params (``set``/``character``/``project``) and pagination/sort are *not*
        read here - they are resolved separately by the caller.  Unspecified params
        simply leave their field at the default, so a route that never sends a given
        param is unaffected.
        """
        qp = request.query_params

        def _int_or_none(name: str) -> Optional[int]:
            raw = qp.get(name)
            if raw is None:
                return None
            try:
                return int(raw)
            except (TypeError, ValueError) as exc:
                # A malformed numeric query param is a client error, not a
                # server fault. Raise 422 with a clear message instead of
                # letting a bare int() bubble up as an unhandled 500.
                raise HTTPException(
                    status_code=422,
                    detail=f"Invalid {name}: must be an integer",
                ) from exc

        colour_filter = qp.getlist("colour") or None
        for entry in colour_filter or []:
            # Validated here, at the request boundary, so a bad entry is a 422
            # and not a fault raised later inside a worker's query.
            parse_colour_entry(entry)
        # The clauses parse these too, but an export answers before its task
        # builds them.
        for name in ("tag_confidence_above", "tag_confidence_below"):
            for entry in qp.getlist(name):
                parse_tag_confidence_entry(entry)

        return cls(
            format=qp.getlist("format") or None,
            min_score=_int_or_none("min_score"),
            max_score=_int_or_none("max_score"),
            unscored=is_truthy_flag(qp.get("unscored")),
            favourite_only=is_truthy_flag(qp.get("favourite")),
            colour_filter=colour_filter,
            smart_score_bucket=qp.get("smart_score_bucket") or None,
            resolution_bucket=qp.get("resolution_bucket") or None,
            comfyui_models_filter=qp.getlist("comfyui_model") or None,
            comfyui_loras_filter=qp.getlist("comfyui_lora") or None,
            tags_filter=qp.getlist("tag") or None,
            tags_rejected_filter=qp.getlist("rejected_tag") or None,
            hidden_tags_filter=qp.getlist("hidden_tag") or None,
            tags_confidence_above_filter=qp.getlist("tag_confidence_above") or None,
            tags_confidence_below_filter=qp.getlist("tag_confidence_below") or None,
            face_filter=qp.get("face_filter") or None,
            stack_state=qp.get("stack_state") or None,
            impossible_sources=qp.getlist("impossible_tag_source") or None,
            file_path_prefix=qp.get("file_path_prefix") or None,
            file_path_prefix_children_only=children_only,
            import_source_folder=qp.get("import_source_folder") or None,
            imported_since=inbox_cutoff(qp.get("inbox")),
            created_from=parse_instant("created_from", qp.get("created_from")),
            created_before=parse_instant("created_before", qp.get("created_before")),
        )
