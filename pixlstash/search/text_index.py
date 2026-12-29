"""The words of the picture texts in an index, so that a search reads no text.

Each text has a full-text table of its own, so a search that may not read
prompts never opens the one with their words. A row holds the words that the
matchers in :mod:`pixlstash.database` compare, no more and no less: the index
gives the same answer as they do. It has no part in the order of the results.

``TextIndexTask`` keeps it up to date in the background. It can be thrown away
at any time. A search reads the pictures that changed since from the library
itself, see :mod:`pixlstash.search.changes`.
"""

from collections.abc import Collection, Iterable
from typing import NamedTuple, Optional

import numpy as np
from sqlalchemy import bindparam, select, text
from sqlalchemy.exc import DatabaseError
from sqlmodel import Session

from pixlstash.database import (
    description_words,
    ocr_edits,
    ocr_query_terms,
    ocr_term_matches_token,
    ocr_words,
    prompt_words,
    text_query_terms,
)
from pixlstash.db_models import Picture
from pixlstash.pixl_logging import get_logger
from pixlstash.search.changes import changed_since, latest_change
from pixlstash.search.tag_rows import json_values

logger = get_logger(__name__)

# Another number when a row would hold other words than before.
FORMAT = 1
BATCH = 500
# Beyond these a search reads the texts: a query of so many letters, so many
# changed pictures, so many read words to compare its words with, or so many
# spellings of one word.
LONGEST_QUERY = 1024
MOST_CHANGED = 4096
MOST_WORDS = 40_000
MOST_SPELLINGS = 512

_STATE = "search_index_state"
_OCR_WORDS = "search_index_ocr_words"
_TEXTS = {
    "search_index_ocr": (Picture.ocr_text, ocr_words),
    "search_index_description": (Picture.description, description_words),
    "search_index_prompt": (Picture.comfyui_positive_prompt, prompt_words),
}
# "ascii" keeps every other letter as it is and in its word. Only the picture
# is asked for, never the place in the text.
_CREATE = (
    *(
        f"CREATE VIRTUAL TABLE {table} USING fts5(words,"
        " tokenize=\"ascii tokenchars '_'\", detail=none, columnsize=0)"
        for table in _TEXTS
    ),
    f"CREATE VIRTUAL TABLE {_OCR_WORDS} USING fts5vocab(search_index_ocr, 'row')",
    f"CREATE TABLE {_STATE} (format INTEGER, schema INTEGER, seq INTEGER)",
    "INSERT OR IGNORE INTO picture_change (picture_id) SELECT id FROM picture",
)
_MADE = text(f"SELECT count(*) FROM sqlite_master WHERE name = '{_STATE}'")
_SCHEMA = "(SELECT schema_version FROM pragma_schema_version)"
_INDEXED_TO = text(
    f"SELECT seq FROM {_STATE} WHERE format = {FORMAT} AND schema = {_SCHEMA}"
)
_NEXT = text(
    "SELECT seq, picture_id FROM picture_change WHERE seq > :seq"
    " ORDER BY seq LIMIT :limit"
)
_SPELLINGS = text(
    f"SELECT term FROM {_OCR_WORDS} WHERE term >= :first AND term <= :last"
    " AND length(term) BETWEEN :shortest AND :longest LIMIT :most"
)


class Found(NamedTuple):
    """What the index knows about one search, as ids of pictures.

    Attributes:
        texts: One of their texts holds the query.
        described: Their description holds one of the ``described`` words.
        changed: The index may be wrong about them. Sorted.
    """

    texts: np.ndarray
    described: np.ndarray
    changed: np.ndarray


def look_up(
    session: Session, query: str, read_prompts: bool, described: Collection[str] = ()
) -> Optional[Found]:
    """Return which pictures answer ``query``, whoever may see them.

    None means that the texts must be read: there is no index, it is far behind
    or damaged, or the query would take longer here.
    """
    if len(query) > LONGEST_QUERY:
        return None
    try:
        if (seq := indexed_to(session)) is None:
            return None
        changed = changed_since(session, seq)
        read = _any_spelling(session, ocr_query_terms(query))
        if len(changed) > MOST_CHANGED or read is None:
            return None
        words = _all_of([term] for term in text_query_terms(query))
        texts = [
            _pictures(session, "search_index_ocr", read),
            _pictures(session, "search_index_description", words),
        ]
        if read_prompts:
            texts.append(_pictures(session, "search_index_prompt", words))
        return Found(
            np.concatenate(texts),
            _pictures(session, "search_index_description", _any_of(described)),
            changed,
        )
    except DatabaseError as exc:
        # Not the whole error: it quotes the query.
        logger.warning(
            "The text index gives no answer, the texts are read: %s", exc.orig
        )
        return None


def indexed_to(session: Session) -> Optional[int]:
    """Return the number of the change up to which the index is right.

    None without an index that can be used. Any change to the tables of the
    library ends it: a migration may have copied the pictures while nothing
    recorded what changed.
    """
    if not exists(session):
        return None
    return session.execute(_INDEXED_TO).scalar()


def exists(session: Session) -> bool:
    """Whether the library holds an index, usable or not."""
    return bool(session.execute(_MADE).scalar())


def possible(session: Session) -> bool:
    """Whether an index can be made and kept here.

    Not every build of SQLite has full-text tables, and without the journal
    nothing tells what changed.
    """
    modules = text("SELECT count(*) FROM pragma_module_list WHERE name = 'fts5'")
    return bool(session.execute(modules).scalar()) and (
        latest_change(session) is not None
    )


def up_to_date(session: Session) -> bool:
    """Whether the index is there and knows every change."""
    return indexed_to(session) == latest_change(session)


def update(session: Session, limit: int = BATCH) -> bool:
    """Index the next ``limit`` changed pictures. Return whether more are left.

    Makes the index first if there is none that can be used.
    """
    _begin_write(session)
    seq = indexed_to(session)
    if seq is None:
        _drop(session)
        for statement in _CREATE:
            session.execute(text(statement))
        session.execute(
            text(f"INSERT INTO {_STATE} VALUES ({FORMAT}, {_SCHEMA}, 0)"),
        )
        seq = 0
    changes = session.execute(_NEXT, {"seq": seq, "limit": limit}).all()
    if changes:
        _index(session, [picture_id for _, picture_id in changes])
        session.execute(
            text(f"UPDATE {_STATE} SET seq = :seq"), {"seq": changes[-1].seq}
        )
    session.commit()
    return len(changes) == limit


def is_sound(session: Session) -> bool:
    """Whether the full-text tables are whole. Needs the write lock."""
    _begin_write(session)
    try:
        for table in _TEXTS:
            session.execute(
                text(f"INSERT INTO {table} ({table}) VALUES ('integrity-check')")
            )
        return True
    except DatabaseError as exc:
        logger.warning("The text index is damaged: %s", exc.orig)
        return False
    finally:
        session.rollback()


def drop(session: Session) -> None:
    """Take the index out of the library."""
    _begin_write(session)
    _drop(session)
    session.commit()


def _begin_write(session: Session) -> None:
    """Take the write lock first, so that nothing changes after the first read."""
    connection = session.connection()
    if not connection.connection.dbapi_connection.in_transaction:
        connection.exec_driver_sql("BEGIN IMMEDIATE")


def _drop(session: Session) -> None:
    for table in (_STATE, _OCR_WORDS, *_TEXTS):
        session.execute(text(f"DROP TABLE IF EXISTS {table}"))


def _index(session: Session, picture_ids: list[int]) -> None:
    """Write the words of these pictures where they are not what they were."""
    ids = json_values(picture_ids)
    columns = [column for column, _ in _TEXTS.values()]
    pictures = session.execute(
        select(Picture.id, *columns).where(Picture.id.in_(ids))
    ).all()
    for place, (table, (_, words_of)) in enumerate(_TEXTS.items(), start=1):
        now = {
            picture[0]: " ".join(sorted(words))
            for picture in pictures
            if (words := words_of(picture[place]))
        }
        stored = text(f"SELECT rowid, words FROM {table} WHERE rowid IN :ids")
        before = dict(
            session.execute(
                stored.bindparams(bindparam("ids", picture_ids, expanding=True))
            ).all()
        )
        gone = [{"id": i} for i, words in before.items() if now.get(i) != words]
        new = [
            {"id": i, "words": words}
            for i, words in now.items()
            if before.get(i) != words
        ]
        if gone:
            session.execute(text(f"DELETE FROM {table} WHERE rowid = :id"), gone)
        if new:
            session.execute(
                text(f"INSERT INTO {table} (rowid, words) VALUES (:id, :words)"), new
            )


def _any_spelling(session: Session, terms: Iterable[str]) -> Optional[str]:
    """Return the query for texts that hold each term, misread or not.

    None if that is too much to ask of the index.
    """
    spellings = []
    left = MOST_WORDS
    for term in terms:
        if not (edits := ocr_edits(term)):
            spellings.append([term])
            continue
        near = {
            "first": term[0],
            "last": term[0] + "\U0010ffff",
            "shortest": len(term) - edits,
            "longest": len(term) + edits,
            "most": left + 1,
        }
        words = session.execute(_SPELLINGS, near).scalars().all()
        left -= len(words)
        matching = [word for word in words if ocr_term_matches_token(term, word)]
        if left < 0 or len(matching) > MOST_SPELLINGS:
            return None
        if not matching:
            return ""
        spellings.append(matching)
    return _all_of(spellings)


def _any_of(words: Iterable[str]) -> str:
    # A word holds letters, digits and "_" only, so nothing in it ends the
    # quotes, and a quoted word is no operator.
    return " OR ".join(f'"{word}"' for word in words)


def _all_of(alternatives: Iterable[Collection[str]]) -> str:
    """Return the query for one word of each group, "" if none can match."""
    groups = [_any_of(words) for words in alternatives]
    return " AND ".join(f"({group})" for group in groups) if all(groups) else ""


def _pictures(session: Session, table: str, query: str) -> np.ndarray:
    """Return the ids of the pictures in ``table`` that answer ``query``."""
    if not query:
        return np.empty(0, dtype=np.int64)
    # One string, because a row for each picture takes ten times as long.
    statement = text(
        f"SELECT group_concat(rowid) FROM {table} WHERE {table} MATCH :query"
    )
    listed = session.execute(statement, {"query": query}).scalar()
    return np.fromstring(listed or "", dtype=np.int64, sep=",")
