"""Scores how well the tags of each picture answer a query.

The score of a picture is half how much of the query its tags cover and half
how often they repeat it, each term weighted by how rare it is among the
pictures of the search. Nothing outside those pictures has any influence.
"""

import math
import re
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass
from operator import itemgetter
from typing import Protocol

import numpy as np
from rapidfuzz import process
from rapidfuzz.distance import OSA

from pixlstash.search.counts import label_counts, noun_of
from pixlstash.search.guards import (
    COLOURS,
    CONFUSABLE,
    DIGIT,
    join_counts,
    meets,
    normalize_token,
    requirements,
)
from pixlstash.search.query import ParsedQuery, query_tokens
from pixlstash.search.tag_terms import (
    STOP_WORDS,
    Vocabulary,
    positive_words,
    words,
)

COVERAGE_FLOOR = 0.50
# A long query may miss more of its terms, for a lower score.
LONG_QUERY_TERMS = 5
LONG_QUERY_FLOOR = 0.35
LONG_QUERY_FACTOR = 0.75
WHOLE_LABEL_BONUS = 0.025
ADJACENT_PAIR_BONUS = 0.010
RELATED_STRENGTH = 0.95
ONE_TYPO_STRENGTH = 0.8
TWO_TYPO_STRENGTH = 0.6
REPEAT_DAMPING = 1.2
# A word counts as a typing mistake only when it is this much rarer than all
# pictures, and than the word it would stand for.
TYPO_RARITY = 20

_DIGITS = re.compile(r"\d+")
_NO_ROWS = np.empty(0, dtype=np.intp)


class TagRows(Protocol):
    """Which pictures of the search carry a tag."""

    size: int
    vocabulary: Vocabulary

    def load(self, tags: Collection[str]) -> None:
        """Fetch the rows of ``tags``, in one go."""

    def rows(self, tag: str) -> np.ndarray:
        """Return the sorted positions of the pictures carrying ``tag``."""


@dataclass
class TagEvidence:
    """What the tags say about each picture, by position.

    Attributes:
        score: Tag score, 0 where the tags give no reason to show the picture.
        required: Pictures carrying every quoted label, or None without quotes.
        denied: Pictures carrying something excluded, or None.
        terms: The terms the score is about.
    """

    score: np.ndarray
    required: np.ndarray | None = None
    denied: np.ndarray | None = None
    terms: tuple[str, ...] = ()


class TagScorer:
    """Scores queries over one set of pictures.

    Args:
        rows: The tags of those pictures.
        mode: Which checks run, see :func:`guards.requirements`.
    """

    def __init__(self, rows: TagRows, mode: str = "guarded") -> None:
        self._rows = rows
        self._vocabulary = rows.vocabulary
        self._mode = mode
        self._label_rows: dict[int, np.ndarray] = {}

    def evidence(self, query: ParsedQuery) -> TagEvidence:
        """Return what the tags say about ``query``."""
        size = self._rows.size
        tokens = query_tokens(query.text)
        self._load_first(query, tokens)
        required = denied = None
        if query.phrases:
            required = np.ones(size, dtype=bool)
            for phrase in query.phrases:
                required &= self._mask(self._complete(phrase))
        if query.excludes:
            denied = np.zeros(size, dtype=bool)
            for word in query.excluded_words:
                for other in (word, *self._vocabulary.by_bare_word.get(word, ())):
                    denied |= self._mask(
                        tag
                        for label in self._vocabulary.by_word.get(other, ())
                        for tag in self._vocabulary.labels[label].tags
                    )
            for label in query.excluded_labels:
                denied |= self._mask(self._complete(label))
        score, terms = self._score(query, tokens, required)
        return TagEvidence(score, required, denied, terms)

    def counting(self, thing: str) -> np.ndarray:
        """Return which pictures carry a label that counts ``thing`` ("2dogs")."""
        vocabulary = self._vocabulary
        named = vocabulary.by_word.get(noun_of(thing), ())
        labels = {
            *vocabulary.by_number.get(thing, ()),
            *(i for i in named if label_counts(vocabulary.labels[i].words, thing)),
        }
        self._load_labels(labels)
        mask = np.zeros(self._rows.size, dtype=bool)
        for label in labels:
            mask[self._label(label)] = True
        return mask

    # Rows and words

    def _load_first(self, query: ParsedQuery, tokens: list) -> None:
        """Load the rows of every label an exact or related word can use."""
        vocabulary = self._vocabulary
        tags: set[str] = set()
        for found in (words(query.text), *query.phrases, *query.excluded_labels):
            tags.update(self._complete(found))
        flat = [part for _, parts in tokens for part in parts]
        normalized = [normalize_token(token) for token in flat]
        candidates = {*flat, *normalized, *join_counts(normalized)}
        candidates.update(whole for whole, _ in tokens)
        candidates.update(first + second for first, second in zip(flat, flat[1:]))
        labels: set[int] = set()
        for word in filter(None, candidates):
            labels.update(vocabulary.by_number.get(word, ()))
            for other in (word, *vocabulary.related_words(word)):
                labels.update(vocabulary.by_word.get(other, ()))
        for word in query.excluded_words:
            for other in (word, *vocabulary.by_bare_word.get(word, ())):
                labels.update(vocabulary.by_word.get(other, ()))
        self._load_labels(labels, tags)

    def _load_labels(self, labels: Iterable[int], tags: Iterable[str] = ()) -> None:
        wanted = set(tags)
        for label in labels:
            entry = self._vocabulary.labels[label]
            wanted.update(entry.tags)
            wanted.update(entry.implied)
        self._rows.load(wanted)

    def _complete(self, found: tuple[str, ...]) -> list[str]:
        return self._vocabulary.complete.get(found, [])

    def _union(self, tags: Iterable[str]) -> np.ndarray:
        found = [rows for tag in tags if len(rows := self._rows.rows(tag))]
        if not found:
            return _NO_ROWS
        return found[0] if len(found) == 1 else np.unique(np.concatenate(found))

    def _mask(self, tags: Iterable[str]) -> np.ndarray:
        mask = np.zeros(self._rows.size, dtype=bool)
        for tag in tags:
            mask[self._rows.rows(tag)] = True
        return mask

    def _label(self, label: int) -> np.ndarray:
        """Return the pictures of a label. One picture counts once."""
        if label not in self._label_rows:
            entry = self._vocabulary.labels[label]
            self._label_rows[label] = self._union((*entry.tags, *entry.implied))
        return self._label_rows[label]

    def _is_known(self, word: str) -> bool:
        """Whether a picture of the search carries a label holding ``word``."""
        return any(
            len(self._label(label)) for label in self._vocabulary.by_word.get(word, ())
        )

    def _count(self, labels: Collection[int]) -> int:
        found = [rows for label in labels if len(rows := self._label(label))]
        if len(found) < 2:
            return len(found[0]) if found else 0
        return int(np.count_nonzero(np.bincount(np.concatenate(found))))

    # Terms

    def _terms(
        self, tokens: list, mode: str, is_known: Callable[[str], bool]
    ) -> tuple[tuple[str, ...], list[str]]:
        """Return the distinct terms that count, and all terms in order."""
        typed = []
        for whole, parts in tokens:
            typed += (whole,) if is_known(whole) else parts
        numeric = mode in ("numeric", "guarded") and any(map(DIGIT.search, typed))
        coloured = mode in ("subject", "guarded") and any(
            normalize_token(token) in COLOURS for token in typed
        )
        if numeric or coloured:
            typed = [token for token in map(normalize_token, typed) if token]
        if numeric:
            typed = list(join_counts(typed))
        ordered = []
        index = 0
        while index < len(typed):
            token = typed[index]
            pair = token + typed[index + 1] if index + 1 < len(typed) else None
            if (
                pair
                and (token.isdigit() or not is_known(token))
                and not (numeric and DIGIT.search(pair))
                and is_known(pair)
            ):
                ordered.append(pair)
                index += 1
            else:
                ordered.append(token)
            index += 1
        distinct = tuple(dict.fromkeys(ordered))
        telling = tuple(
            term
            for term in distinct
            if term not in STOP_WORDS
            and (
                len(term) > 2
                or term.isdigit()
                or coloured
                or (numeric and DIGIT.search(term))
                or is_known(term)
            )
        )
        return telling or distinct, ordered

    def _matching_words(self, term: str) -> dict[str, float]:
        """Return the known words that stand for ``term``, and how well."""
        vocabulary = self._vocabulary
        found = {
            word: RELATED_STRENGTH
            for word in vocabulary.related_words(term)
            if self._is_known(word)
        }
        if self._is_known(term):
            found[term] = 1.0
        if len(term) < 3 or term.isdigit() or not vocabulary.sorted_words:
            return found
        seen = self._count({i for word in found for i in vocabulary.by_word[word]})
        if seen * TYPO_RARITY >= self._rows.size:
            return found
        mistakes = self._typing_mistakes(term, found)
        self._load_labels(i for word in mistakes for i in vocabulary.by_word[word])
        for word, strength in mistakes.items():
            pictures = self._count(vocabulary.by_word[word])
            if pictures and pictures >= TYPO_RARITY * seen:
                found[word] = strength
        return found

    def _typing_mistakes(self, term: str, found: dict[str, float]) -> dict[str, float]:
        """Return words one or two letters from ``term``, and how well they fit."""
        known = self._vocabulary.sorted_words
        distances = process.cdist(
            [term], known, scorer=OSA.distance, score_cutoff=2, dtype=np.uint8
        )[0]
        mistakes = {}
        for index in np.flatnonzero(distances <= 2):
            word = known[index]
            if word in found or word == term:
                continue
            if _DIGITS.findall(term) != _DIGITS.findall(word):
                continue
            distance = int(distances[index])
            swapped = distance == 1 and sorted(term) == sorted(word)
            distance += not swapped and term[0] != word[0]
            allowed = 2 if len(term) >= 8 else 1 if len(term) >= 4 or swapped else 0
            if distance <= allowed:
                mistakes[word] = (
                    ONE_TYPO_STRENGTH if distance == 1 else TWO_TYPO_STRENGTH
                )
        return mistakes

    # Score

    def _score(
        self, query: ParsedQuery, tokens: list, required: np.ndarray | None
    ) -> tuple[np.ndarray, tuple[str, ...]]:
        size = self._rows.size
        nothing = np.zeros(size)
        if not size or not tokens:
            return nothing, ()
        # A negated label ("no humans") answers a query that is that label.
        negated = {}
        for found in {words(query.text), *query.phrases}:
            tags = [t for t in self._complete(found) if positive_words(t) != found]
            if len(rows := self._union(tags)):
                negated.update((word, rows) for word in found)

        def is_known(word: str) -> bool:
            return word in negated or self._is_known(word)

        mode = self._mode
        terms, ordered = self._terms(tokens, mode, is_known)
        needed = requirements(terms, mode)
        if mode in ("subject", "guarded") and not (needed.subjects or needed.numbers):
            # Leave the words of a query no check applies to as typed.
            terms, ordered = self._terms(tokens, "soft", is_known)
            needed = requirements(terms, mode)

        best, repeated, rarity, exact = [], [], [], {}
        for index, term in enumerate(terms):
            strengths = self._label_strengths(index, term, needed)
            term_best, term_repeated = self._term_evidence(
                strengths, negated.get(term, _NO_ROWS)
            )
            if DIGIT.search(term):
                exact[index] = term_best == 1.0
            best.append(term_best)
            repeated.append(term_repeated)
            pictures = np.count_nonzero(term_best)
            rarity.append(math.log(1 + size / pictures) if pictures else None)
        known = sorted(value for value in rarity if value is not None)
        if not known:
            return nothing, terms
        weights = [known[len(known) // 2] if v is None else v for v in rarity]
        total = sum(weights)
        coverage = sum(w * b for w, b in zip(weights, best)) / total
        score = 0.5 * coverage + 0.5 * (
            sum(w * r for w, r in zip(weights, repeated)) / total
        )
        if len(whole := words(query.text)) >= 2:
            score[self._union(self._complete(whole))] += WHOLE_LABEL_BONUS
        score[self._holding_a_pair(ordered)] += ADJACENT_PAIR_BONUS
        admitted = coverage >= COVERAGE_FLOOR
        if len(terms) >= LONG_QUERY_TERMS:
            score[~admitted] *= LONG_QUERY_FACTOR
            admitted = coverage >= LONG_QUERY_FLOOR
        if required is not None:
            admitted |= required
        admitted &= meets(needed, best, exact, size)
        return np.where(admitted, np.minimum(score, 1.0), 0.0), terms

    def _label_strengths(self, index: int, term: str, needed) -> dict[int, float]:
        """Return the labels that answer a term, and how well each does."""
        vocabulary = self._vocabulary
        if index in needed.numbers:
            return dict.fromkeys(vocabulary.by_number.get(term, ()), 1.0)
        strengths: dict[int, float] = {}
        for word, strength in self._matching_words(term).items():
            if index in needed.subjects and (
                word in COLOURS
                or (
                    strength < RELATED_STRENGTH
                    and term in CONFUSABLE
                    and word in CONFUSABLE
                )
            ):
                continue
            for label in vocabulary.by_word[word]:
                strengths[label] = max(strength, strengths.get(label, 0.0))
        return strengths

    def _term_evidence(
        self, strengths: dict[int, float], negated: np.ndarray
    ) -> tuple[np.ndarray, np.ndarray]:
        """Return how well each picture's best label answers a term, and the
        same with several answering labels counting for more."""
        size = self._rows.size
        best = np.zeros(size)
        found = [(rows, s) for i, s in strengths.items() if len(rows := self._label(i))]
        if len(negated):
            found.append((negated, 1.0))
        if not found:
            return best, best
        # Labels come in the order of all tag names, also of those outside the
        # search. A float sum shows its order, so add up by strength instead.
        found.sort(key=itemgetter(1))
        positions = np.concatenate([rows for rows, _ in found])
        values = np.repeat([s for _, s in found], [len(rows) for rows, _ in found])
        np.maximum.at(best, positions, values)
        total = np.bincount(positions, weights=values, minlength=size)
        return best, best * total / (total + REPEAT_DAMPING)

    def _holding_a_pair(self, ordered: list[str]) -> np.ndarray:
        """Return the pictures with a label holding two neighbouring terms."""
        vocabulary = self._vocabulary
        tags = []
        for pair in set(zip(ordered, ordered[1:])):
            first, second = (set(vocabulary.by_word.get(w, ())) for w in pair)
            for label in first & second:
                entry = vocabulary.labels[label]
                if pair in zip(entry.words, entry.words[1:]):
                    tags += entry.tags
        return self._union(tags)
