"""The opt-in text search: tags, embeddings and texts of a picture, one score.

Everything about one search is read in one database snapshot, and only about
the pictures the person may see: scope, filters and hidden tags come first, so
no other picture changes a score.
"""

from collections.abc import Collection
from dataclasses import dataclass, field
from typing import Optional

import numpy as np
from sqlalchemy import ColumnElement, case, func, literal, select
from sqlalchemy.orm import load_only, selectinload
from sqlmodel import Session

from pixlstash.database import OCR_TEXT_MATCH_WEIGHT, SEARCH_MATCH_FLOORS
from pixlstash.db_models import Picture, SortMechanism
from pixlstash.pixl_logging import get_logger
from pixlstash.search.counts import counted_thing, description_counts, noun_of
from pixlstash.search.dense import Vectors, cosines
from pixlstash.search.query import ParsedQuery
from pixlstash.search.tag_rows import json_values, tag_rows
from pixlstash.search.tag_scorer import REPEAT_DAMPING, TagScorer
from pixlstash.utils.query.predicate_filter import PredicateFilter

logger = get_logger(__name__)

TAG_WEIGHT = 0.5
EMBEDDING_WEIGHT = 0.5
# The CLIP cosine of a true match is lower than the SBERT one.
CLIP_FACTOR = 1.25
# The tag score of a picture that holds the count a query asks for, however it
# is written: that of one label answering the whole query.
COUNT_SCORE = 0.5 + 0.5 / (1 + REPEAT_DAMPING)
# Rows read at a time, about 7 MB of vectors.
BLOCK_ROWS = 2048


@dataclass(frozen=True)
class SearchRequest:
    """One text search.

    Attributes:
        query: What to look for.
        sbert: Vector compared with ``Picture.text_embedding``, or None.
        clip: Vector compared with ``Picture.image_embedding``, or None.
        read_prompts: Whether the person may learn what a prompt says. A match
            tells which words it holds.
        filters: What else a picture must meet.
        stack_scope: See ``PredicateFilter.apply``.
        candidate_ids: The only pictures to look at, or None for all.
        threshold: The least score of a result.
        guard: Which tag checks run, see :mod:`pixlstash.search.settings`.
        counts: Where another spelling of a count is looked for, see there.
    """

    query: ParsedQuery
    sbert: Optional[np.ndarray] = None
    clip: Optional[np.ndarray] = None
    read_prompts: bool = False
    filters: PredicateFilter = field(default_factory=PredicateFilter)
    stack_scope: Optional[ColumnElement] = None
    candidate_ids: Optional[Collection[int]] = None
    threshold: float = 0.0
    guard: str = "guarded"
    counts: str = "off"


def search_page(
    session: Session,
    request: SearchRequest,
    *,
    sort_mech: Optional[SortMechanism] = None,
    offset: int = 0,
    limit: int,
    select_fields: Optional[Collection[str]] = None,
) -> list[tuple[Picture, float]]:
    """Return one page of the pictures that answer ``request``, with scores.

    The best come first, or the order of ``sort_mech`` holds over all of them.
    """
    ids, scores = rank(session, request)
    if not sort_mech:
        page = slice(offset, offset + limit)
        pictures = _load_pictures(session, ids[page].tolist(), select_fields)
        return list(zip(pictures, scores[page].tolist()))
    if not len(ids):
        return []
    score_of = dict(zip(ids.tolist(), scores.tolist()))
    pictures = Picture.find(
        session,
        sort_mech=sort_mech,
        offset=offset,
        limit=limit,
        select_fields=select_fields,
        only_deleted=request.filters.only_deleted,
        id=list(score_of),
    )
    return [(picture, score_of[picture.id]) for picture in pictures]


def rank(session: Session, request: SearchRequest) -> tuple[np.ndarray, np.ndarray]:
    """Return the ids of the pictures that answer ``request`` and their scores,
    best first and then by id."""
    query = request.query
    nothing = np.empty(0, dtype=np.int64), np.empty(0)
    if query.impossible or (
        request.candidate_ids is not None and not request.candidate_ids
    ):
        return nothing
    _hold_snapshot(session)
    thing = None if request.counts == "off" else counted_thing(query)
    described = thing if request.counts in ("descriptions", "both") else None
    ids, sbert, clip, texts, counted = _scan(session, request, described)
    if not len(ids):
        return nothing
    scorer = TagScorer(tag_rows(session, ids), request.guard)
    tags = scorer.evidence(query)
    if thing:
        if request.counts in ("tags", "both"):
            counted |= scorer.counting(thing)
        tags.score[counted] = np.maximum(tags.score[counted], COUNT_SCORE)
    if query.only_excludes:
        found = np.ones(len(ids), dtype=bool)
        score = np.zeros(len(ids))
    else:
        found = (
            (tags.score > 0)
            | (sbert >= SEARCH_MATCH_FLOORS["sbert"])
            | (clip >= SEARCH_MATCH_FLOORS["clip"])
            | texts
        )
        score = (
            TAG_WEIGHT * tags.score**1.5
            + EMBEDDING_WEIGHT * np.sqrt(np.maximum(0.0, sbert + CLIP_FACTOR * clip))
            + OCR_TEXT_MATCH_WEIGHT * texts
        )
    if tags.required is not None:
        found &= tags.required
    if tags.denied is not None:
        found &= ~tags.denied
    found &= score >= request.threshold
    hits = np.flatnonzero(found)
    hits = hits[np.argsort(-score[hits], kind="stable")]
    logger.debug(
        "Text search: %d of %d pictures answer (guard=%s, terms=%s)",
        len(hits),
        len(ids),
        request.guard,
        tags.terms,
    )
    return ids[hits], score[hits]


def _hold_snapshot(session: Session) -> None:
    """Let all statements of this session read the same state.

    The driver opens no transaction for a SELECT, so an import between two of
    them would otherwise show up in half a search. Closing the session ends it.
    """
    connection = session.connection()
    if not connection.connection.dbapi_connection.in_transaction:
        connection.exec_driver_sql("BEGIN")


def _scan(
    session: Session, request: SearchRequest, counted: Optional[str]
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Return the sorted ids of the pictures of the search and, for each, both
    cosines, whether its texts hold the query and whether its description
    counts ``counted``."""
    text = request.query.text
    queries = [
        None if vector is None else np.asarray(vector, dtype=np.float32).ravel()
        for vector in (request.sbert, request.clip)
    ]
    matches = [
        func.ocr_text_match(Picture.ocr_text, text),
        func.description_text_match(Picture.description, text),
    ]
    if request.read_prompts:
        matches.append(func.prompt_text_match(Picture.comfyui_positive_prompt, text))
    columns = [
        Picture.id,
        func.max(*matches) if text else literal(0),
        case((Picture.description.contains(noun_of(counted)), Picture.description))
        if counted
        else literal(None),
        *(
            literal(None) if vector is None else column
            for vector, column in zip(
                queries, (Picture.text_embedding, Picture.image_embedding)
            )
        ),
    ]
    statement = request.filters.apply(select(*columns), request.stack_scope)
    if request.candidate_ids is not None:
        statement = statement.where(
            Picture.id.in_(json_values(map(int, request.candidate_ids)))
        )
    ids, texts, counts, found = [], [], [], ([], [])
    for block in session.execute(statement).partitions(BLOCK_ROWS):
        block_ids, block_texts, described, *blobs = zip(*block)
        ids += block_ids
        texts += block_texts
        counts += (bool(d) and description_counts(d, counted) for d in described)
        for vector, column, parts in zip(queries, blobs, found):
            if vector is None or not vector.size:
                parts.append(np.zeros(len(block), dtype=np.float32))
            else:
                stored = Vectors.from_blobs(column, vector.size)
                parts.append(cosines(stored, vector, len(block)))
    ids = np.array(ids, dtype=np.int64)
    order = np.argsort(ids)
    sbert, clip = (
        np.concatenate(parts).astype(np.float64)[order] if parts else np.empty(0)
        for parts in found
    )
    texts, counts = (np.array(held, dtype=bool)[order] for held in (texts, counts))
    return ids[order], sbert, clip, texts, counts


def _load_pictures(
    session: Session, ids: list[int], select_fields: Optional[Collection[str]]
) -> list[Picture]:
    """Return the pictures ``ids`` in that order, with ``select_fields`` loaded."""
    if not ids:
        return []
    statement = select(Picture).where(Picture.id.in_(json_values(ids)))
    if select_fields:
        wanted = {*select_fields, "id"}
        scalars = Picture.scalar_fields() & wanted
        statement = statement.options(
            load_only(*(getattr(Picture, name) for name in scalars)),
            *(
                selectinload(getattr(Picture, name))
                for name in Picture.relationship_fields() & wanted
            ),
        )
    pictures = {picture.id: picture for picture in session.execute(statement).scalars()}
    return [pictures[picture_id] for picture_id in ids]
