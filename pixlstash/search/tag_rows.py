"""Reads which pictures of a search carry which tags.

Two ways lead to the same rows. For a small set of pictures it is quicker to
read every tag they carry. For a large one it is quicker to read the names of
all tags first and then only the rows of the few tags a query can use.
"""

import json
from collections.abc import Collection, Iterable

import numpy as np
from sqlalchemy import Select, func, select, text
from sqlmodel import Session

from pixlstash.db_models.tag import Tag
from pixlstash.search.tag_terms import Vocabulary, kept_vocabulary

# Up to this many pictures, all their tags are read.
SMALL_SCOPE = 1024
# The same when the words of all tags are at hand from the last search.
SMALL_SCOPE_WITH_WORDS = 512
_NO_ROWS = np.empty(0, dtype=np.intp)

# Steps from one name to the next in the index, where DISTINCT would read an
# entry for each picture of each tag.
_TAG_NAMES = text(
    "WITH RECURSIVE name(tag) AS ("
    " SELECT min(tag) FROM tag UNION ALL"
    " SELECT (SELECT min(tag) FROM tag WHERE tag > name.tag) FROM name"
    " WHERE name.tag IS NOT NULL"
    ") SELECT tag FROM name WHERE tag IS NOT NULL"
)


def json_values(values: Iterable) -> Select:
    """Return a SELECT of ``values`` for ``column.in_()``.

    It binds one parameter for any number of values and writes no temp table.
    """
    listed = func.json_each(json.dumps(list(values))).table_valued("value")
    return select(listed.c.value)


class _Rows:
    """Rows by tag, as positions in the sorted ids of the search."""

    vocabulary: Vocabulary

    def __init__(self, session: Session, ids: np.ndarray) -> None:
        self.size = len(ids)
        self._session = session
        self._ids = ids
        self._rows: dict[str, np.ndarray] = {}

    def rows(self, tag: str) -> np.ndarray:
        """Return the sorted positions of the pictures carrying ``tag``.

        A tag that was not loaded is read now: no rows would say that no
        picture carries it.
        """
        if tag not in self._rows:
            self.load((tag,))
        return self._rows.get(tag, _NO_ROWS)

    def load(self, tags: Collection[str]) -> None:
        """Make the rows of ``tags`` ready, in one go."""
        raise NotImplementedError

    def _read(self, condition) -> None:
        """Read the rows of the tags that meet ``condition``."""
        found = self._session.execute(
            select(Tag.tag, func.group_concat(Tag.picture_id))
            .where(condition)
            .group_by(Tag.tag)
        )
        for tag, listed in found:
            self._rows[tag] = self._positions(listed)

    def _positions(self, listed: str) -> np.ndarray:
        pictures = np.fromstring(listed, dtype=np.int64, sep=",")
        pictures.sort()
        positions = np.searchsorted(self._ids, pictures)
        positions[positions == self.size] = 0
        return positions[self._ids[positions] == pictures]


class AllTagsOfPictures(_Rows):
    """Reads every tag of the pictures at once."""

    def __init__(self, session: Session, ids: np.ndarray) -> None:
        super().__init__(session, ids)
        if self.size:
            self._read(Tag.picture_id.in_(json_values(ids.tolist())))
        self.vocabulary = Vocabulary(self._rows)

    def load(self, tags: Collection[str]) -> None:
        """Do nothing: every row is here."""


class PicturesOfTags(_Rows):
    """Reads the names of all tags, and the rows of a tag when asked."""

    def __init__(self, session: Session, ids: np.ndarray, keep_words: bool) -> None:
        super().__init__(session, ids)
        names = tuple(session.execute(_TAG_NAMES).scalars())
        self.vocabulary = kept_vocabulary(names) if keep_words else Vocabulary(names)

    def load(self, tags: Collection[str]) -> None:
        if missing := set(tags) - self._rows.keys():
            self._rows.update(dict.fromkeys(missing, _NO_ROWS))
            if self.size:
                self._read(Tag.tag.in_(json_values(missing)))


def tag_rows(session: Session, ids: np.ndarray, keep_words: bool = False) -> _Rows:
    """Return the tags of the pictures ``ids`` (sorted, without repeats).

    With ``keep_words`` the next search need not take the names apart again.
    """
    if len(ids) <= (SMALL_SCOPE_WITH_WORDS if keep_words else SMALL_SCOPE):
        return AllTagsOfPictures(session, ids)
    return PicturesOfTags(session, ids, keep_words)
