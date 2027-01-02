"""The opt-in text search: tags, embeddings and texts of a picture, one score.

Everything about one search is read in one database snapshot, and only about
the pictures the person may see: scope, filters and hidden tags come first, so
no other picture changes a score.
"""

import logging
import time
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field, replace
from typing import NamedTuple, Optional

import numpy as np
from sqlalchemy import ColumnElement, case, func, literal, select
from sqlalchemy.orm import load_only, selectinload
from sqlmodel import Session

from pixlstash.database import OCR_TEXT_MATCH_WEIGHT, SEARCH_MATCH_FLOORS
from pixlstash.db_models import Picture, SortMechanism
from pixlstash.pixl_logging import get_logger
from pixlstash.search import text_index
from pixlstash.search.changes import hold_snapshot
from pixlstash.search.counts import counted_thing, description_counts, noun_of
from pixlstash.search.dense import Vectors, cosines
from pixlstash.search.query import ParsedQuery
from pixlstash.search.tag_rows import json_values, tag_rows
from pixlstash.search.tag_scorer import REPEAT_DAMPING, TagScorer
from pixlstash.search.vector_cache import BLOCK_ROWS, EMBEDDINGS, VectorCache
from pixlstash.utils.query.predicate_filter import PredicateFilter

logger = get_logger(__name__)

TAG_WEIGHT = 0.5
EMBEDDING_WEIGHT = 0.5
# The CLIP cosine of a true match is lower than the SBERT one.
CLIP_FACTOR = 1.25
# The tag score of a picture that holds the count a query asks for, however it
# is written: that of one label answering the whole query.
COUNT_SCORE = 0.5 + 0.5 / (1 + REPEAT_DAMPING)
# So many texts are read before the index has answered.
FEW_PICTURES = 200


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
        vector_cache: The embeddings in memory, or None to read them.
        cache_mb: What the cache may take.
        keep_words: Keep the words of the tags for the next search.
        index: How the texts are searched, see :mod:`pixlstash.search.settings`.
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
    vector_cache: Optional[VectorCache] = None
    cache_mb: int = 256
    keep_words: bool = False
    index: str = "legacy"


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
    hold_snapshot(session)
    thing = None if request.counts == "off" else counted_thing(query)
    described = thing if request.counts in ("descriptions", "both") else None
    ids, (sbert, clip), texts, counted = _scan(session, request, described)
    if not len(ids):
        return nothing
    scorer = TagScorer(tag_rows(session, ids, request.keep_words), request.guard)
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


class _Scan(NamedTuple):
    """What the pictures of a search say about its query, in the order of ``ids``.

    Attributes:
        ids: Their ids, sorted.
        cosines: One line for ``Picture.text_embedding``, one for
            ``Picture.image_embedding``.
        texts: Whether one of the texts holds the query.
        counts: Whether the description counts what the query counts.
    """

    ids: np.ndarray
    cosines: np.ndarray
    texts: np.ndarray
    counts: np.ndarray


def _scan(session: Session, request: SearchRequest, counted: Optional[str]) -> _Scan:
    """Return what the texts and the embeddings say.

    The texts are read or looked up in the index, the embeddings are read or in
    memory. The answer is the same.
    """
    started = time.perf_counter()
    found = None
    if request.index != "legacy" and (
        request.candidate_ids is None or len(request.candidate_ids) > FEW_PICTURES
    ):
        found = text_index.look_up(
            session,
            request.query.text,
            request.read_prompts,
            (counted, noun_of(counted)) if counted else (),
        )
    if found is None:
        return _scan_embeddings(session, request, request.query.text, counted)
    took = time.perf_counter() - started
    if request.index == "indexed":
        scan = _scan_embeddings(session, request, "", None)
        return _with_texts(session, request, scan, found, counted)
    scan = _scan_embeddings(session, request, request.query.text, counted)
    started = time.perf_counter()
    other = _with_texts(session, request, scan, found, counted)
    took += time.perf_counter() - started
    differ = np.count_nonzero(
        (scan.texts != other.texts) | (scan.counts != other.counts)
    )
    logger.log(
        logging.WARNING if differ else logging.INFO,
        "Text index in shadow: wrong about %d of %d pictures, %d changed since,"
        " %.1f ms",
        differ,
        len(scan.ids),
        len(found.changed),
        1000 * took,
    )
    return scan


def _with_texts(
    session: Session,
    request: SearchRequest,
    scan: _Scan,
    found: text_index.Found,
    counted: Optional[str],
) -> _Scan:
    """Return ``scan`` with what the index says about the texts.

    The index only names descriptions that may count something, so these are
    read, and so are the texts of pictures it may be wrong about.
    """
    texts = np.isin(scan.ids, found.texts)
    counts = np.zeros(len(scan.ids), dtype=bool)
    no_vectors = [None, None]
    if counted:
        rows, some = _some_of(scan.ids, found.described, request)
        counts[rows] = _read(session, some, no_vectors, "", counted).counts
    rows, some = _some_of(scan.ids, found.changed, request)
    if len(rows):
        read = _read(session, some, no_vectors, request.query.text, counted)
        texts[rows], counts[rows] = read.texts, read.counts
    return scan._replace(texts=texts, counts=counts)


def _some_of(
    ids: np.ndarray, wanted: np.ndarray, request: SearchRequest
) -> tuple[np.ndarray, SearchRequest]:
    """Return where the ``wanted`` ids are, and the request for only these."""
    some = np.intersect1d(ids, wanted, assume_unique=True)
    return np.searchsorted(ids, some), replace(request, candidate_ids=some.tolist())


def _scan_embeddings(
    session: Session, request: SearchRequest, text: str, counted: Optional[str]
) -> _Scan:
    """Read the pictures, or all but their embeddings if these are in memory."""
    queries = [
        None if vector is None or not np.size(vector) else np.float32(vector).ravel()
        for vector in (request.sbert, request.clip)
    ]
    kept = request.vector_cache and request.vector_cache.look_up(
        session, tuple(None if q is None else q.size for q in queries), request.cache_mb
    )
    if not kept:
        return _read(session, request, queries, text, counted)
    scan = _read(session, request, [None, None], text, counted)
    entry, changed = kept
    for query, column, line in zip(queries, entry.columns, scan.cosines):
        if query is not None:
            line[:] = column.cosines(scan.ids, query)
    rows, some = _some_of(scan.ids, changed, request)
    if len(rows):
        scan.cosines[:, rows] = _read(session, some, queries, "", None).cosines
    return scan


def _read(
    session: Session,
    request: SearchRequest,
    queries: Sequence[Optional[np.ndarray]],
    text: str,
    counted: Optional[str],
) -> _Scan:
    """Read the pictures of the search in one go.

    What is not asked for is not read: the vectors of a query that is None, the
    texts for an empty ``text``, the descriptions if ``counted`` is None.
    """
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
            literal(None) if query is None else column
            for query, column in zip(queries, EMBEDDINGS)
        ),
    ]
    statement = request.filters.apply(select(*columns), request.stack_scope)
    if request.candidate_ids is not None:
        statement = statement.where(
            Picture.id.in_(json_values(map(int, request.candidate_ids)))
        )
    ids, texts, counts = [], [], []
    cosine_blocks = [np.empty((len(queries), 0))]
    for block in session.execute(statement).partitions(BLOCK_ROWS):
        block_ids, block_texts, described, *blobs = zip(*block)
        ids += block_ids
        texts += block_texts
        counts += (bool(d) and description_counts(d, counted) for d in described)
        found = np.zeros((len(queries), len(block)))
        for query, column, line in zip(queries, blobs, found):
            if query is not None:
                stored = Vectors.from_blobs(column, query.size)
                line[:] = cosines(stored, query, len(block))
        cosine_blocks.append(found)
    ids = np.array(ids, dtype=np.int64)
    order = np.argsort(ids)
    return _Scan(
        ids[order],
        np.concatenate(cosine_blocks, axis=1)[:, order],
        np.array(texts, dtype=bool)[order],
        np.array(counts, dtype=bool)[order],
    )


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
