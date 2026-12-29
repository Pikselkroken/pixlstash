"""Which words of a query a picture's tags must hold before they count.

Two checks narrow the pictures the tag score admits. A short colour search
("red car") needs evidence for the thing the colour describes, and a number
needs that same number, not one that looks like it. A picture that fails loses
its tag score only: its embeddings and texts can still bring it in.
"""

import re
import unicodedata
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass

import numpy as np

COLOURS = frozenset(
    "red orange yellow green blue violet purple pink brown white black gray grey"
    " cyan magenta turquoise teal maroon burgundy lavender beige scarlet crimson"
    " navy amber indigo lilac silver gold golden bronze coral olive ivory tan".split()
)
SHADES = frozenset("light dark bright deep pale vivid pastel neon".split())
# Things one letter apart that are both common tags, so one is no typing
# mistake for the other.
CONFUSABLE = frozenset("short shorts shirt skirt shift car cart coat goat".split())
DIGIT = re.compile(r"\d")

_SMALL_COUNT = re.compile(r"[1-9][0-9]?$")
_IRREGULAR_PLURALS = frozenset("people men women children mice teeth feet".split())
_NO_NOUNS = frozenset("and the for with".split())
_EDGE_PUNCTUATION = ",;!?，；。、！？‘’“”"


def normalize_token(token: str) -> str:
    """Return ``token`` without edge punctuation, its digits as 0-9."""
    token = token.strip(_EDGE_PUNCTUATION).rstrip(".")
    if not token.isascii() and DIGIT.search(token):
        token = "".join(
            str(unicodedata.decimal(char)) if char.isdecimal() else char
            for char in token
        )
    return token


def is_counted_noun(count: str, noun: str) -> bool:
    """Whether ``count`` before ``noun`` counts it: 2 girls, but not 2 blue."""
    return (
        noun.isalpha()
        and len(noun) >= 3
        and noun not in COLOURS
        and noun not in SHADES
        and noun not in _NO_NOUNS
        and (count == "1" or noun in _IRREGULAR_PLURALS or noun.endswith("s"))
    )


def join_counts(tokens: Sequence[str]) -> Iterator[str]:
    """Yield ``tokens`` with a small count joined to its noun: 2 girls, 2girls.

    One colour may stand between them and is yielded after the pair. Years,
    leading zeros, decimals, names of models and ranges stay as they are. Call
    this with the words of one tag or of one query, never of several tags.
    """
    index = 0
    while index < len(tokens):
        token = tokens[index]
        noun = index + 1
        if _SMALL_COUNT.fullmatch(token) and noun < len(tokens):
            if tokens[noun] in COLOURS:
                noun += 1
            if noun < len(tokens) and is_counted_noun(token, tokens[noun]):
                yield token + tokens[noun]
                yield from tokens[index + 1 : noun]
                index = noun + 1
                continue
        yield token
        index += 1


@dataclass(frozen=True)
class Requirements:
    """Positions of the query terms a picture's tags must hold."""

    subjects: tuple[int, ...] = ()
    numbers: tuple[int, ...] = ()


def requirements(terms: Sequence[str], mode: str) -> Requirements:
    """Return what ``mode`` requires of the tags for ``terms``.

    A colour search has two to four terms, a colour among them, and exactly one
    term that is neither a colour, a shade nor a plain number. Colours alone,
    several things and whole captions require nothing.
    """
    numbers = ()
    subjects = ()
    if mode in ("numeric", "guarded"):
        numbers = tuple(i for i, term in enumerate(terms) if DIGIT.search(term))
    if (
        mode in ("subject", "guarded")
        and 2 <= len(terms) <= 4
        and any(term in COLOURS for term in terms)
    ):
        things = tuple(
            i
            for i, term in enumerate(terms)
            if term not in COLOURS and term not in SHADES and not term.isdecimal()
        )
        if len(things) == 1:
            subjects = things
    return Requirements(subjects, numbers)


def meets(
    required: Requirements,
    best: Sequence[np.ndarray],
    exact: Mapping[int, np.ndarray],
    size: int,
) -> np.ndarray:
    """Return a mask of the pictures whose tags hold what is required.

    Args:
        required: What :func:`requirements` returned.
        best: Per term, how well each picture's tags match it (0 is not at all).
        exact: Per term with a digit, which pictures hold exactly that term.
        size: Number of pictures.
    """
    keep = np.ones(size, dtype=bool)
    for index in required.subjects:
        keep &= best[index] > 0
    for index in required.numbers:
        keep &= exact[index]
    return keep
