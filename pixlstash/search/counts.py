"""Counted things, whichever way they are written: two dogs, 2 dogs, 2dogs.

The other spelling is only ever a reason to rank a picture higher. A picture
whose tags give another number keeps the score it has: tags are incomplete, and
a caption may count only some of the things in a picture.
"""

import re
from collections.abc import Iterable
from functools import lru_cache

from pixlstash.db_models.tag import description_caption_content
from pixlstash.search.guards import (
    COLOURS,
    is_counted_noun,
    join_counts,
    normalize_token,
)
from pixlstash.search.query import ParsedQuery
from pixlstash.search.tag_terms import words

NUMBER_WORDS = {
    word: str(number)
    for number, word in enumerate(
        "one two three four five six seven eight nine".split(), start=1
    )
}
_JOINED = re.compile(r"([1-9][0-9]?)(\D+)")
# Where one statement of a description ends. Not inside 2.5 or 1,000.
_CLAUSE_END = re.compile(r"[.,;:!?]+(?=\s|$)|\n")
_NEGATION = re.compile(
    r"\b(?:no|not|without|never|lacks|neither|nor|none|cannot|\w+n['\u2019]t)\b",
    re.IGNORECASE,
)


def _joined(tokens: Iterable[str]) -> tuple[str, ...]:
    """Return ``tokens`` with every counted thing as one token ("2dogs")."""
    normalized = map(normalize_token, tokens)
    return tuple(join_counts([NUMBER_WORDS.get(t, t) for t in normalized]))


def counted_thing(query: ParsedQuery) -> str | None:
    """Return the count a query asks for ("2dogs"), or None.

    Only a query that is nothing but a number and a thing asks for one. A
    quoted label is wanted as it is written.
    """
    if query.phrases or len(tokens := _joined(words(query.text))) != 1:
        return None
    match = _JOINED.fullmatch(tokens[0])
    return tokens[0] if match and is_counted_noun(*match.groups()) else None


def noun_of(thing: str) -> str:
    """Return the noun of what :func:`counted_thing` returned."""
    return _JOINED.fullmatch(thing)[2]


def label_counts(label: tuple[str, ...], thing: str) -> bool:
    """Whether the words of one label count ``thing``."""
    return thing in _joined(label)


@lru_cache(maxsize=128)
def _statement(thing: str) -> re.Pattern:
    """Return a pattern for ``thing`` in a sentence, with or without a colour."""
    count, noun = _JOINED.fullmatch(thing).groups()
    numbers = [count, *(word for word, n in NUMBER_WORDS.items() if n == count)]
    return re.compile(
        rf"(?<![\w.+/-])(?:{thing}|(?:{'|'.join(numbers)})\s+"
        rf"(?:(?:{'|'.join(sorted(COLOURS))})\s+)?{noun})(?![\w-])",
        re.IGNORECASE,
    )


def description_counts(description: str | None, thing: str) -> bool:
    """Whether a description says that ``thing`` is in the picture.

    The number and the noun must stand in one clause, one without a negation.
    """
    statement = _statement(thing)
    text = description_caption_content(description)
    return bool(statement.search(text)) and any(
        statement.search(clause) and not _NEGATION.search(clause)
        for clause in _CLAUSE_END.split(text)
    )
