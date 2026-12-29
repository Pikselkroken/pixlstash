"""Keeps the embeddings of the library in memory, so a search need not read them.

The cache holds what the two columns hold, bit for bit, for every picture of
the library. It decides nothing: the search says which pictures it may look at
and asks for those. What changed since the cache was filled is read from the
database, so a result never depends on how old the cache is.
"""

import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import NamedTuple, Optional

import numpy as np
from sqlalchemy import Engine, Select, select
from sqlmodel import Session

from pixlstash.db_models import Picture
from pixlstash.pixl_logging import get_logger
from pixlstash.search.changes import changed_since, hold_snapshot, latest_change
from pixlstash.search.dense import Vectors, line_cosines
from pixlstash.search.tag_rows import json_values

logger = get_logger(__name__)

# Rows read at a time, about 7 MB of vectors.
BLOCK_ROWS = 2048
# This many changed pictures are read again by every search until the cache
# takes them in. Reading them takes a few milliseconds.
REFRESH_AFTER = 512
EMBEDDINGS = (Picture.text_embedding, Picture.image_embedding)
_MB = 1_000_000
_NO_IDS = np.empty(0, dtype=np.int64)

# The length of the vectors wanted of each of EMBEDDINGS, None for a column that
# is not needed.
Dimensions = tuple[Optional[int], Optional[int]]


@dataclass(frozen=True)
class StoredColumn:
    """The usable vectors of one column. Never changes.

    Attributes:
        dimensions: Length of the vectors.
        ids: Sorted ids of the pictures that have one.
        slots: Where the vector of each is, counted through all blocks.
        blocks: The vectors and their lengths, in the order they were read.
    """

    dimensions: int
    ids: np.ndarray
    slots: np.ndarray
    blocks: tuple[Vectors, ...] = ()

    @classmethod
    def empty(cls, dimensions: int) -> "StoredColumn":
        """Return a column without vectors."""
        return cls(dimensions, _NO_IDS, np.empty(0, dtype=np.intp))

    @property
    def size(self) -> int:
        """Vectors held, with those no picture points at any more."""
        return sum(len(block.matrix) for block in self.blocks)

    def replaced(
        self, changed: np.ndarray, ids: np.ndarray, blocks: Sequence[Vectors]
    ) -> "StoredColumn":
        """Return the column after the pictures ``changed``, where ``ids`` have the
        vectors of ``blocks`` and the others none."""
        kept = np.isin(self.ids, changed, assume_unique=True, invert=True)
        all_ids = np.concatenate((self.ids[kept], ids))
        slots = np.concatenate((self.slots[kept], self.size + np.arange(len(ids))))
        order = np.argsort(all_ids)
        return StoredColumn(
            self.dimensions, all_ids[order], slots[order], (*self.blocks, *blocks)
        )

    def cosines(self, wanted: np.ndarray, query: np.ndarray) -> np.ndarray:
        """Return the cosine of ``query`` with the vector of each picture ``wanted``
        (sorted ids), 0 for one without."""
        found = np.zeros(len(wanted), dtype=np.float32)
        if not len(self.ids):
            return found
        at = np.searchsorted(self.ids, wanted)
        at[at == len(self.ids)] = 0
        rows = np.flatnonzero(self.ids[at] == wanted)
        slots = self.slots[at[rows]]
        order = np.argsort(slots)
        rows, slots = rows[order], slots[order]
        start = 0
        for block in self.blocks:
            end = start + len(block.matrix)
            here = slice(*np.searchsorted(slots, (start, end)))
            found[rows[here]] = _some_cosines(block, slots[here] - start, query)
            start = end
        return found


def _some_cosines(block: Vectors, lines: np.ndarray, query: np.ndarray) -> np.ndarray:
    """Return the cosines of ``lines`` of a block.

    To pick out many lines takes longer than to compare all.
    """
    if 4 * len(lines) > len(block.matrix):
        return line_cosines(block.matrix, block.norms, query)[lines]
    return line_cosines(block.matrix[lines], block.norms[lines], query)


class Entry(NamedTuple):
    """One state of the cache. Never changes.

    Attributes:
        engine: The database it was read from. A restore brings in another one.
        seq: The newest change it knows.
        columns: What it holds of each of EMBEDDINGS, None for nothing.
    """

    engine: Engine
    seq: int
    columns: tuple[Optional[StoredColumn], ...]

    @property
    def dimensions(self) -> Dimensions:
        """The lengths of the vectors held."""
        return tuple(column and column.dimensions for column in self.columns)


class VectorCache:
    """The embeddings of one library, filled and renewed by a thread of its own."""

    def __init__(self, run_read: Callable) -> None:
        """Make an empty cache.

        Args:
            run_read: ``VaultDatabase.run_immediate_read_task`` of the library.
        """
        self._run_read = run_read
        self._entry: Optional[Entry] = None
        self._lock = threading.Lock()
        self._worker: Optional[threading.Thread] = None
        self._closed = False
        # The database that does not fit, so that it is not tried again.
        self._too_large: Optional[Engine] = None

    def look_up(
        self, session: Session, dimensions: Dimensions, budget_mb: int
    ) -> Optional[tuple[Entry, np.ndarray]]:
        """Return the cache and the pictures to read from the database instead.

        Args:
            session: Holds the state the search reads.
            dimensions: Lengths of the vectors the search compares with.
            budget_mb: What the cache may take.

        Returns:
            None when the search must read every vector itself: nothing is
            cached yet, or it is not certain what changed since.
        """
        latest = latest_change(session)
        if latest is None:
            logger.warning(
                "The vault does not record which pictures change, so text search "
                "reads all embeddings from it. Its triggers are missing."
            )
            return None
        entry = self._entry
        if self._too_large is session.get_bind():
            return None
        if (
            entry is None
            or entry.engine is not session.get_bind()
            # Renewed after this search began.
            or entry.seq > latest
            or any(
                wanted not in (None, held)
                for wanted, held in zip(dimensions, entry.dimensions)
            )
        ):
            self._renew_soon(dimensions, budget_mb)
            return None
        changed = changed_since(session, entry.seq)
        if len(changed) >= REFRESH_AFTER:
            self._renew_soon(dimensions, budget_mb)
        return entry, changed

    def renew(self, dimensions: Dimensions, budget_mb: int) -> None:
        """Read what changed since the last time, or everything the first time."""
        self._entry = self._run_read(self._read, dimensions, budget_mb * _MB)

    def close(self) -> None:
        """Wait for the thread and let go of the vectors."""
        with self._lock:
            self._closed = True
            worker = self._worker
        if worker is not None:
            worker.join()
        self._entry = None

    def _renew_soon(self, dimensions: Dimensions, budget_mb: int) -> None:
        """Start the thread unless it runs already."""
        with self._lock:
            if self._closed or (self._worker and self._worker.is_alive()):
                return
            self._worker = threading.Thread(
                target=self._work,
                args=(dimensions, budget_mb),
                name="search-vectors",
                daemon=True,
            )
            self._worker.start()

    def _work(self, dimensions: Dimensions, budget_mb: int) -> None:
        try:
            self.renew(dimensions, budget_mb)
        except Exception:
            logger.exception(
                "Could not read the embeddings into memory; text search keeps "
                "reading them from the vault"
            )

    def _read(
        self, session: Session, dimensions: Dimensions, budget: int
    ) -> Optional[Entry]:
        """Return the cache for the present state of the library."""
        hold_snapshot(session)
        engine, seq = session.get_bind(), latest_change(session)
        if seq is None:
            return None
        statement = select(Picture.id, *EMBEDDINGS)
        if self._entry is not None and self._entry.engine is engine:
            held = self._entry.dimensions
            dimensions = tuple(new or old for new, old in zip(dimensions, held))
            if dimensions == held:
                changed = changed_since(session, self._entry.seq)
                columns = _with_changes(
                    session,
                    self._entry.columns,
                    changed,
                    statement.where(Picture.id.in_(json_values(changed.tolist()))),
                    budget,
                )
                if columns and all(
                    column is None or column.size <= 2 * len(column.ids) + BLOCK_ROWS
                    for column in columns
                ):
                    return Entry(engine, seq, columns)
        # Let go first. Two copies could take twice the budget.
        self._entry = None
        empty = tuple(size and StoredColumn.empty(size) for size in dimensions)
        columns = _with_changes(session, empty, _NO_IDS, statement, budget)
        if columns is None:
            self._too_large = engine
            logger.warning(
                "The embeddings of this library take more than the %d MB that "
                "text search may keep in memory, so it reads them from the "
                "vault. PIXLSTASH_SEARCH_V2_CACHE_MB sets the limit.",
                budget // _MB,
            )
            return None
        return Entry(engine, seq, columns)


def _with_changes(
    session: Session,
    columns: Sequence[Optional[StoredColumn]],
    changed: np.ndarray,
    statement: Select,
    budget: int,
) -> Optional[tuple[Optional[StoredColumn], ...]]:
    """Return ``columns`` with the rows of ``statement`` for the pictures
    ``changed``, or None if that takes more than ``budget`` bytes."""
    used = sum(4 * column.size * column.dimensions for column in columns if column)
    new_ids, new_blocks = ([], []), ([], [])
    for block in session.execute(statement).partitions(BLOCK_ROWS):
        ids, *blobs = zip(*block)
        for column, stored, some_ids, blocks in zip(
            columns, blobs, new_ids, new_blocks
        ):
            if column is not None:
                vectors = Vectors.from_blobs(stored, column.dimensions)
                some_ids.append(np.array(ids, dtype=np.int64)[vectors.rows])
                blocks.append(vectors)
                used += vectors.matrix.nbytes
        if used > budget:
            return None
    return tuple(
        column
        and column.replaced(changed, np.concatenate((_NO_IDS, *some_ids)), blocks)
        for column, some_ids, blocks in zip(columns, new_ids, new_blocks)
    )
