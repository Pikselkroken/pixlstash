"""The switches of the opt-in text search, read from the environment."""

import os
from dataclasses import dataclass

from pixlstash.pixl_logging import get_logger

logger = get_logger(__name__)

GUARD_MODES = ("soft", "subject", "numeric", "guarded")

_ON = frozenset(("1", "true", "yes", "on"))


@dataclass(frozen=True)
class SearchSettings:
    """What one search request uses.

    Attributes:
        enabled: Answer with the new search instead of ``semantic_search``.
        guard: Which tag checks run: ``guarded`` is both, ``subject`` needs the
            thing a colour describes, ``numeric`` needs the exact number,
            ``soft`` runs neither.
    """

    enabled: bool = False
    guard: str = "guarded"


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


def search_settings() -> SearchSettings:
    """Return the switches as the environment sets them now."""
    return SearchSettings(
        enabled=_flag("PIXLSTASH_SEARCH_V2"),
        guard=_choice("PIXLSTASH_SEARCH_V2_GUARD", GUARD_MODES, "guarded"),
    )
