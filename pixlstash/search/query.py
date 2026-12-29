"""Splits what a person typed into search words, quotes and exclusions."""

import re
import unicodedata
from dataclasses import dataclass

from pixlstash.search.tag_terms import words

_QUOTE_MARKS = str.maketrans({"\u201c": '"', "\u201d": '"', "\uff02": '"'})
# ASCII hyphen, the minus sign, and the full-width form Japanese keyboards type.
_MINUS = "-\u2212\uff0d"
# The characters people type between words, as in ``routes/pictures/_search``.
# A comma inside 1,000 and a slash inside 1/2 separate nothing.
_COMMA = "(?:[;\u060c\u061b\u3001\ufe50\ufe51\ufe54\uff0c\uff1b\uff64]|,(?!(?<=\\d,)\\d{3}(?!\\d)))"
_SLASH = "(?:\uff0f|/(?!(?<=\\d/)\\d))"
_SEPARATOR = re.compile(f"{_COMMA}|{_SLASH}")
_CLAUSE = re.compile(f"(?:(?!{_COMMA})\\S)+")
_EMPTY_CLAUSES = re.compile(r"(?:\s*,)+(?=\s*(?:,|$))|^(?:\s*,)+")


@dataclass(frozen=True)
class ParsedQuery:
    """A text query, taken apart.

    Attributes:
        text: What the picture should show, for the encoders and the texts read
            in pictures. The query as typed when it uses no operator.
        phrases: Words of each quoted label a picture must carry.
        excluded_words: Words no label of a picture may hold.
        excluded_labels: Words of each label a picture may not carry.
        impossible: The operators are incomplete, so nothing matches.
    """

    text: str
    phrases: tuple[tuple[str, ...], ...] = ()
    excluded_words: frozenset[str] = frozenset()
    excluded_labels: frozenset[tuple[str, ...]] = frozenset()
    impossible: bool = False

    @property
    def excludes(self) -> bool:
        """Whether the query excludes anything."""
        return bool(self.excluded_words or self.excluded_labels)

    @property
    def only_excludes(self) -> bool:
        """Whether the query says only what a picture may not carry."""
        return self.excludes and not self.text and not self.impossible


def _holds_text(clause: str) -> bool:
    return any(char.isalnum() or unicodedata.category(char) == "So" for char in clause)


def trim_punctuation(token: str) -> str:
    """Return ``token`` without the punctuation at its start and end.

    Punctuation inside a word and symbols such as emoji stay, and so does the
    point that starts a decimal (".5").
    """
    start, end = 0, len(token)
    while start < end and unicodedata.category(token[start]).startswith("P"):
        start += 1
    while end > start and unicodedata.category(token[end - 1]).startswith("P"):
        end -= 1
    if start < end and token[start].isdigit() and token[:start].endswith("."):
        start -= not token[:start].endswith("..")
    return token[start:end]


def parse_query(query: str) -> ParsedQuery:
    """Take the quotes and exclusions out of ``query``.

    ``"red car"`` asks for that complete label, ``-hat`` excludes a word and
    ``-"black hat"`` a complete label. A minus counts only at the start of a
    word and directly before it, so ``x-ray`` and ``a - b`` mean what they say.
    A quote without its partner or without words matches nothing: an incomplete
    filter must not turn into a wider search.
    """
    mapped = query.translate(_QUOTE_MARKS)
    pieces = mapped.split('"')
    if len(pieces) % 2 == 0:
        return ParsedQuery("", impossible=True)
    kept: list[str] = []
    phrases: list[tuple[str, ...]] = []
    excluded_words: set[str] = set()
    excluded_labels: set[tuple[str, ...]] = set()

    def exclude(match: re.Match) -> str:
        clause = match[0]
        if clause[0] not in _MINUS or not _holds_text(clause):
            return clause
        found = words(clause.lstrip(_MINUS))
        if len(found) == 1:
            excluded_words.add(trim_punctuation(found[0]))
        else:
            excluded_labels.add(found)
        return ""

    excludes_next = False
    for index, piece in enumerate(pieces):
        if index % 2:
            found = words(piece)
            if not found or not _holds_text(piece):
                return ParsedQuery("", impossible=True)
            if excludes_next:
                excluded_labels.add(found)
            else:
                phrases.append(found)
                kept.append(piece)
            continue
        excludes_next = index + 1 < len(pieces) and bool(
            re.search(f"(?:^|\\s|{_COMMA})[{_MINUS}]$", piece)
        )
        kept.append(_CLAUSE.sub(exclude, piece[:-1] if excludes_next else piece))

    if not (phrases or excluded_words or excluded_labels):
        return ParsedQuery(query)
    text = _EMPTY_CLAUSES.sub("", " ".join(" ".join(kept).split()))
    text = text.replace(" ,", ",").strip()
    if not _holds_text(text):
        text = ""
    return ParsedQuery(
        text,
        tuple(dict.fromkeys(phrases)),
        frozenset(excluded_words),
        frozenset(excluded_labels),
    )


def query_tokens(text: str) -> list[tuple[str, tuple[str, ...]]]:
    """Return the words of ``text`` with the parts each one splits into.

    A label may hold a separator itself ("fate/stay night"), so the caller uses
    the whole word when some label holds it, and the parts otherwise.
    """
    tokens = []
    for whole in words(text):
        parts = tuple(
            part
            for piece in _SEPARATOR.split(whole)
            if (part := trim_punctuation(piece))
        )
        tokens.append((whole, parts))
    return tokens
