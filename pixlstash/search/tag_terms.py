"""The words of tags and queries, and the vocabulary a library's tags make."""

import re
import unicodedata
from collections import defaultdict
from collections.abc import Iterable
from functools import cached_property, lru_cache
from typing import NamedTuple

from pixlstash.db_models.tag import (
    DEFAULT_TAG_MERGES,
    is_description_sentinel,
    is_tag_sentinel,
)
from pixlstash.search.guards import DIGIT, join_counts, normalize_token

# Words too common to say what a picture shows.
STOP_WORDS = frozenset("a an and at by for from in into of on or the to with".split())
SPELLINGS = {
    word: frozenset(group.split())
    for group in ("gray grey", "color colour", "colored coloured", "jewelry jewellery")
    for word in group.split()
}
_NEGATIONS = frozenset(("no", "without", "not", "lacks"))
_ACCENTS = re.compile("[\u0300-\u036f]")
_LEADING_COUNT = re.compile(r"^\d+\+?")
_WORD_CACHE = 65_536


@lru_cache(maxsize=_WORD_CACHE)
def words(text: str) -> tuple[str, ...]:
    """Return the words of ``text`` without case, accents and underscores.

    Only the accents of Latin, Greek and Cyrillic letters go. The voiced marks
    of Japanese stay, because they make another letter.
    """
    text = text.casefold().replace("(", " ").replace(")", " ").replace("_", " ")
    if not text.isascii():
        bare = _ACCENTS.sub("", unicodedata.normalize("NFD", text))
        text = unicodedata.normalize("NFC", bare)
    return tuple(text.split())


@lru_cache(maxsize=_WORD_CACHE)
def forms(word: str) -> frozenset[str]:
    """Return ``word`` and what is left without a plural, -ing or -ed ending."""
    found = {word}
    if len(word) > 3:
        if word.endswith("ies"):
            found.add(word[:-3] + "y")
        if word.endswith("es") and word[-3] in "sxzh":
            found.add(word[:-2])
        if word.endswith("s") and not word.endswith(("ss", "us", "is")):
            found.add(word[:-1])
    for ending in ("ing", "ed"):
        if word.endswith(ending) and len(word) - len(ending) >= 3:
            stem = word[: -len(ending)]
            found.update((stem, stem + "e"))
            if len(stem) > 3 and stem[-1] == stem[-2]:
                found.add(stem[:-1])
    return frozenset(found)


def is_label(tag: str | None) -> bool:
    """Whether a stored tag is a label, not empty and not a marker."""
    return bool(tag) and not is_tag_sentinel(tag) and not is_description_sentinel(tag)


def positive_words(tag: str) -> tuple[str, ...]:
    """Return the words of ``tag`` before its first negation.

    "no humans" says nothing about humans being in the picture, and "girl
    without hat" says only that a girl is.
    """
    found = words(tag)
    for index, word in enumerate(found):
        if word in _NEGATIONS or word.startswith("lacks:"):
            return found[:index]
    return found


class Label(NamedTuple):
    """One label of the vocabulary: the tags that say the same words.

    Attributes:
        words: The positive words of the label.
        tags: The stored spellings of it.
        implied: Tags of a more specific kind that count as this label.
    """

    words: tuple[str, ...]
    tags: list[str]
    implied: list[str]


class Vocabulary:
    """The words and labels of a set of stored tags. Never changes once built."""

    def __init__(self, tags: Iterable[str]) -> None:
        by_words: dict[tuple[str, ...], Label] = {}
        self.complete: dict[tuple[str, ...], list[str]] = defaultdict(list)

        def label(found: tuple[str, ...]) -> Label:
            return by_words.setdefault(found, Label(found, [], []))

        for tag in sorted({tag for tag in tags if is_label(tag)}):
            whole = words(tag)
            if not whole:
                continue
            self.complete[whole].append(tag)
            if positive := positive_words(tag):
                label(positive).tags.append(tag)
        for child, parent in DEFAULT_TAG_MERGES.items():
            if children := self.complete.get(words(child)):
                label(words(parent)).implied.extend(children)
        self.complete.default_factory = None
        self.labels = list(by_words.values())
        self.by_word: dict[str, list[int]] = defaultdict(list)
        for index, entry in enumerate(self.labels):
            for word in set(entry.words):
                self.by_word[word].append(index)
        self.by_word.default_factory = None

    @cached_property
    def sorted_words(self) -> list[str]:
        """Every word, in order."""
        return sorted(self.by_word)

    @cached_property
    def by_prefix(self) -> dict[str, list[str]]:
        """The words under their first two letters."""
        found = defaultdict(list)
        for word in self.sorted_words:
            found[word[:2]].append(word)
        return dict(found)

    @cached_property
    def by_bare_word(self) -> dict[str, list[str]]:
        """Words that start with a count ("2girls") under the rest ("girls")."""
        found = defaultdict(list)
        for word in self.sorted_words:
            if word[0].isdigit():
                found[_LEADING_COUNT.sub("", word)].append(word)
        return dict(found)

    @cached_property
    def by_number(self) -> dict[str, list[int]]:
        """Labels under each of their tokens that holds a digit."""
        found = defaultdict(list)
        for index, entry in enumerate(self.labels):
            if not any(DIGIT.search(word) for word in entry.words):
                continue
            tokens = tuple(normalize_token(word) for word in entry.words)
            for token in set(tokens) | set(join_counts(tokens)):
                if DIGIT.search(token):
                    found[token].append(index)
        return dict(found)

    def related_words(self, word: str) -> set[str]:
        """Words that are another form or spelling of ``word``.

        "girls" also finds the counted "2girls"; "2girls" does not find the
        bare one.
        """
        wanted = forms(word) | SPELLINGS.get(word, frozenset())
        found = {
            other
            for other in self.by_prefix.get(word[:2], ())
            if not wanted.isdisjoint(forms(other))
        }
        if not word[0].isdigit():
            for form in wanted:
                found.update(self.by_bare_word.get(form, ()))
        found.discard(word)
        return found


@lru_cache(maxsize=1)
def kept_vocabulary(tags: tuple[str, ...]) -> Vocabulary:
    """Return the vocabulary of ``tags``, the one of the last call if they are the
    same tags."""
    return Vocabulary(tags)
