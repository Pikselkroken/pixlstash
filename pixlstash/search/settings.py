"""The switches of the opt-in text search, read from the environment."""

import os
from dataclasses import dataclass

from pixlstash.pixl_logging import get_logger

logger = get_logger(__name__)

GUARD_MODES = ("soft", "subject", "numeric", "guarded")
COUNT_SOURCES = ("off", "tags", "descriptions", "both")
CACHES = ("off", "vectors", "words", "both")
INDEX_MODES = ("legacy", "shadow", "indexed")

_ON = frozenset(("1", "true", "yes", "on"))


@dataclass(frozen=True)
class SearchSettings:
    """What one search request uses.

    Attributes:
        enabled: Answer with the new search instead of ``semantic_search``.
        guard: Which tag checks run: ``guarded`` is both, ``subject`` needs the
            thing a colour describes, ``numeric`` needs the exact number,
            ``soft`` runs neither.
        counts: Where "two dogs" also finds "2dogs": in the ``tags``, in the
            ``descriptions``, in ``both`` or nowhere (``off``).
        cache: What stays in memory between searches: the embeddings
            (``vectors``), the words of the tags (``words``), ``both`` or
            nothing (``off``). The results are the same.
        cache_mb: The most the embeddings may take, in megabytes. A larger
            library reads them from the vault.
        index: How the picture texts are searched: by reading them
            (``legacy``), in the text index (``indexed``), or by reading them
            with a line in the log that says how many pictures the index has
            wrong (``shadow``). The results are the same.
    """

    enabled: bool = False
    guard: str = "guarded"
    counts: str = "off"
    cache: str = "off"
    cache_mb: int = 256
    index: str = "legacy"

    @property
    def keeps_text_index(self) -> bool:
        """Whether the library is to hold a text index."""
        return self.enabled and self.index != "legacy"


def _flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in _ON


def _choice(name: str, choices: tuple[str, ...], default: str) -> str:
    value = os.environ.get(name, "").strip().lower()
    if not value or value in choices:
        return value or default
    logger.warning(
        "%s is %r, which is none of %s; using %r", name, value, choices, default
    )
    return default


def _megabytes(name: str, default: int) -> int:
    value = os.environ.get(name, "").strip()
    if not value or value.isdecimal():
        return int(value or default)
    logger.warning("%s is %r, which is no whole number; using %d", name, value, default)
    return default


def search_settings() -> SearchSettings:
    """Return the switches as the environment sets them now."""
    return SearchSettings(
        enabled=_flag("PIXLSTASH_SEARCH_V2"),
        guard=_choice("PIXLSTASH_SEARCH_V2_GUARD", GUARD_MODES, "guarded"),
        counts=_choice("PIXLSTASH_SEARCH_V2_COUNTS", COUNT_SOURCES, "off"),
        cache=_choice("PIXLSTASH_SEARCH_V2_CACHE", CACHES, "off"),
        cache_mb=_megabytes("PIXLSTASH_SEARCH_V2_CACHE_MB", 256),
        index=_choice("PIXLSTASH_SEARCH_V2_INDEX", INDEX_MODES, "legacy"),
    )
