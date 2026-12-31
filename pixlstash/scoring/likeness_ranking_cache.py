"""Per-vault cache of character-likeness rankings (#2870).

One grid load under ``sort=CHARACTER_LIKENESS`` sends a count, the first and
tail pages at once, then background pages. Without a cache each of those
re-ranked every candidate face. The cache keeps the full ordered
``[(picture_id, likeness), ...]`` list per ranking input, so every page of one
load slices the same list.

The key holds every request input (candidate ids carry the filters and the
token scope). Database state the ranking reads - faces, character
assignments, reference faces, ``Picture.deleted`` and stacks - is covered by
a generation counter that every vault event bumps unless it is on
:data:`_IGNORED_EVENTS`, plus an explicit :meth:`LikenessRankingCache.clear`
where faces are written without an event (face extraction).
"""

import threading
import time
from collections import OrderedDict

from pixlstash.event_types import EventType

# Events that cannot change a ranking input. A deny-list, so a new event type
# invalidates by default.
_IGNORED_EVENTS = frozenset(
    {
        EventType.VRAM_OOM,
        EventType.RESOURCE_LEASE,
        EventType.PLUGIN_PROGRESS,
        EventType.MODELS_ARRIVED,
        EventType.EXTERNAL_MOVES_PENDING,
        EventType.CHANGED_WORKFLOWS,
        EventType.CHANGED_COLLECTIONS,
        EventType.CHANGED_TAGS,
        EventType.CLEARED_TAGS,
        EventType.CHANGED_DESCRIPTIONS,
        EventType.QUALITY_UPDATED,
        EventType.SNAPSHOT_CREATED,
        EventType.SNAPSHOT_DELETED,
    }
)
# CHANGED_PICTURES touching only these fields leaves rankings alone. A rescore
# sends one every couple of seconds; without this it would empty the cache
# between a grid's first page and its tail.
_IGNORED_PICTURE_FIELDS = frozenset({"smart_score", "ocr_text"})


class LikenessRankingCache:
    """Small LRU of likeness rankings, invalidated by vault events.

    Attributes:
        MAX_ENTRIES: Rankings kept at once, least recently used evicted.
        TTL_SECONDS: Lifetime of one ranking. The cache serves one grid load,
            which takes seconds; the TTL is that intended lifetime.
    """

    MAX_ENTRIES = 8
    TTL_SECONDS = 60.0

    def __init__(self):
        self._lock = threading.Lock()
        self._entries: OrderedDict = OrderedDict()
        self._key_locks: dict = {}
        self.generation = 0

    def get_or_compute(self, key, compute):
        """Return the ranking for ``key``, computing it at most once at a time.

        Two concurrent misses on one key compute once: the second waits on the
        key's lock and then reads the stored list. A result computed while the
        generation moved is returned but not stored.

        Args:
            key: Hashable tuple of every ranking input.
            compute: Zero-argument callable returning the ranking list.

        Returns:
            The ranking list. Callers must not mutate it.
        """
        with self._lock:
            key_lock = self._key_locks.setdefault(key, threading.Lock())
        try:
            with key_lock:
                with self._lock:
                    hit = self._lookup(key)
                    generation = self.generation
                if hit is not None:
                    return hit
                ranking = compute()
                with self._lock:
                    if self.generation == generation:
                        self._entries[key] = (time.monotonic(), ranking)
                        self._entries.move_to_end(key)
                        while len(self._entries) > self.MAX_ENTRIES:
                            self._entries.popitem(last=False)
                return ranking
        finally:
            # Keys hold whole candidate sets, so no lock outlives its call. A
            # waiter keeps its own reference; a later caller finds the entry.
            with self._lock:
                if self._key_locks.get(key) is key_lock:
                    del self._key_locks[key]

    def on_event(self, event_type, data) -> None:
        """Invalidate every ranking unless the event cannot change one."""
        if event_type in _IGNORED_EVENTS:
            return
        if event_type == EventType.CHANGED_PICTURES and isinstance(data, dict):
            fields = data.get("fields")
            if fields and set(fields) <= _IGNORED_PICTURE_FIELDS:
                return
        self.clear()

    def clear(self) -> None:
        """Drop every ranking and refuse to store any computed before now."""
        with self._lock:
            self.generation += 1
            self._entries.clear()

    def _lookup(self, key):
        entry = self._entries.get(key)
        if entry is None:
            return None
        stored_at, ranking = entry
        if time.monotonic() - stored_at > self.TTL_SECONDS:
            del self._entries[key]
            return None
        self._entries.move_to_end(key)
        return ranking
