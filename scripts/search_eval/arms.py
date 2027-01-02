"""The searches an evaluation compares. Each request names the one it wants.

An arm is a set of the app's own search switches. For a search that PixlStash
does not ship it also brings another tag score or another ranking (see
:mod:`comparators`), or leaves out one kind of evidence. Permissions, filters,
quotes, exclusions, paging and the response are always the app's own.
"""

from collections import defaultdict
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import partial
from typing import Optional

import numpy as np
from metrics import EVIDENCE
from sqlmodel import Session

from pixlstash.database import SEARCH_MATCH_FLOORS
from pixlstash.search import engine
from pixlstash.search.engine import SearchRequest
from pixlstash.search.engine import rank as app_rank
from pixlstash.search.settings import COUNT_SOURCES, GUARD_MODES, SearchSettings
from pixlstash.search.tag_scorer import TagEvidence

Ranked = tuple[np.ndarray, np.ndarray]
# Of so many results the evidence is noted.
NOTED = 50


@dataclass(frozen=True)
class Arm:
    """One search to compare.

    Attributes:
        settings: The switches of the app's own search.
        ranker: What ranks instead of ``engine.rank``, or None.
        tags: What says how well the tags of the pictures (sorted ids) answer a
            text, instead of the app's ``TagScorer``, or None.
        without: The evidence to leave out, see ``EVIDENCE``.
    """

    settings: SearchSettings
    ranker: Optional[Callable[[Session, SearchRequest], Ranked]] = None
    tags: Optional[Callable[[Session, np.ndarray, str], TagEvidence]] = None
    without: str = ""


@dataclass
class Call:
    """One request that is being answered.

    Attributes:
        arm: The search it asked for.
        query: Its text as typed.
        unseen: Whether to encode the text even when its vectors are kept.
        ms: Milliseconds spent in each stage, without the stages inside it.
        vectors: How many vectors of the text the search had.
        evidence: By letter, which pictures (by place in ``ids``) it speaks for.
        ids: The pictures that were looked at, sorted.
        why: The evidence that let in each of the first results.
    """

    arm: Arm
    query: str = ""
    unseen: bool = False
    ms: defaultdict[str, float] = field(default_factory=lambda: defaultdict(float))
    vectors: int = 0
    evidence: dict[str, np.ndarray] = field(default_factory=dict)
    ids: Optional[np.ndarray] = None
    why: Optional[list[str]] = None

    def note_why(self, shown: np.ndarray) -> None:
        """Note what let in the first of the pictures ``shown``."""
        if self.ids is not None:
            places = np.searchsorted(self.ids, shown[:NOTED])
            self.why = [
                "".join(k for k, found in self.evidence.items() if found[place])
                for place in places
            ]


CALL: ContextVar[Optional[Call]] = ContextVar("search_call", default=None)

# Everything on: it gives the same results as all of it off, only sooner.
FAST = {"enabled": True, "cache": "both", "index": "indexed"}


def app_arms() -> dict[str, Arm]:
    """Return the arms that are nothing but switches of the app."""
    switches = {
        "head": {},
        "neither": {"enabled": True},
        "cache": {**FAST, "index": "legacy"},
        "index": {**FAST, "cache": "off"},
        "both": FAST,
        **{mode: {**FAST, "guard": mode} for mode in GUARD_MODES if mode != "guarded"},
        **{
            f"counts-{source}": {**FAST, "counts": source}
            for source in COUNT_SOURCES
            if source != "off"
        },
    }
    arms = {name: Arm(SearchSettings(**chosen)) for name, chosen in switches.items()}
    for left_out in EVIDENCE.values():
        arms[f"without-{left_out}"] = Arm(SearchSettings(**FAST), without=left_out)
    return arms


class TagScorer:
    """The tag scorer of the arm. Quotes and exclusions are the app's in all."""

    _app = engine.TagScorer

    def __init__(self, rows: partial, guard: str) -> None:
        # Not read yet, so that an arm with its own scorer does not pay for it.
        self._rows, self._guard = rows, guard

    def evidence(self, query) -> TagEvidence:
        """Return what the tags say about ``query``."""
        call = CALL.get()
        own = call.arm.tags if call else None
        if not own or query.phrases or query.excludes:
            self._scorer = self._app(self._rows(), self._guard)
            found = self._scorer.evidence(query)
        if own:
            session, ids = self._rows.args[:2]
            said = own(session, ids, query.text)
            if query.phrases or query.excludes:
                said.required = found.required
                masks = [m for m in (said.denied, found.denied) if m is not None]
                said.denied = np.logical_or.reduce(masks) if masks else None
            found = said
        if call:
            if call.arm.without == "tags":
                found.score[:] = 0
            call.evidence["t"] = found.score
        return found

    def counting(self, thing: str) -> np.ndarray:
        """Return which pictures carry a label that counts ``thing``."""
        return self._scorer.counting(thing)


def install() -> None:
    """Let the app take its switches and its ranking from the arm of a request.

    A request without an arm is answered as the environment says.
    """
    from pixlstash.routes.pictures import _search

    app_settings, app_scan = _search.search_settings, engine._scan

    def settings() -> SearchSettings:
        call = CALL.get()
        return call.arm.settings if call else app_settings()

    def rank(session: Session, request: SearchRequest) -> Ranked:
        call = CALL.get()
        if not call:
            return app_rank(session, request)
        ids, scores = (call.arm.ranker or app_rank)(session, request)
        call.note_why(ids)
        return ids, scores

    def scan(session: Session, *args):
        found = app_scan(session, *args)
        if call := CALL.get():
            for place, name in enumerate(("sbert", "clip")):
                line = found.cosines[place]
                if call.arm.without == name:
                    line[:] = 0
                call.evidence[name[0]] = line >= SEARCH_MATCH_FLOORS[name]
            if call.arm.without == "texts":
                found.texts[:] = False
            call.ids, call.evidence["x"] = found.ids, found.texts
        return found

    _search.search_settings, engine.rank, engine._scan = settings, rank, scan
    engine.tag_rows = partial(partial, engine.tag_rows)
    engine.TagScorer = TagScorer
