"""The fuzzy tag score that free-text search runs once per picture (#3033).

It runs inside SQLite for every picture in the library, so its cost is
per-request cost times the library size: one distance per tag/word pair, and
no log line above DEBUG.
"""

import logging

import pytest

from pixlstash import database
from pixlstash.database import levenshtein_with_id

# Recorded scores. A change that is not meant to move the ranking keeps them.
GOLDEN = [
    (
        "woman beach sunset ocean blonde smiling",
        "blonde woman on the beach",
        0.029407438437717367,
    ),
    ("cat sofa indoor kitten window light", "kitten sitting", 0.27501660697105046),
    (
        "portrait studio lighting woman face",
        "a portrait of the sea",
        0.41718252631679004,
    ),
    # Two swapped letters are one typing mistake.
    ("dog park grass running tree sky clouds", "dgo", 0.4893313037136219),
    # One word starts the other: still a match for the search.
    ("standing tree window light outdoors", "stand", 0.5227192787667395),
    ("stand tree window light outdoors", "standing", 0.5255352777553064),
    # Shared letters alone are no match.
    ("scarf hat street night rain city", "car", 1.0),
    ("Red CAR street night rain city", "of", 1.0),
    # Accents do not count.
    ("Café naïve résumé tag five", "cafe resume", 0.048636472205935415),
    ("", "cat", 1.0),
    ("cat dog bird fish frog", "", 1.0),
]


@pytest.mark.parametrize("tags,query,expected", GOLDEN)
def test_score_is_unchanged(tags, query, expected):
    assert levenshtein_with_id(tags, query, 1) == expected


@pytest.mark.parametrize(
    ("tag", "word", "found"),
    [
        # One mistake from four letters, two from eight.
        ("grey hair", "gray", True),
        ("necklace", "nekclase", True),
        ("bracelet", "brecelot", True),
        ("jacket", "jeckot", False),
        # In three letters another letter is another word; a swap is a mistake.
        ("cat", "car", False),
        ("cat", "cta", True),
        # A wrong first letter counts twice, unless it is swapped.
        ("goat", "coat", False),
        ("goat", "ogat", True),
        ("umbrella", "imbrella", True),
        # A number is no typing mistake, and "girls" is in "2girls".
        ("2024", "2023", False),
        ("3girls", "2girls", False),
        ("2girls", "girls", True),
        ("1girl", "girl", True),
        # Accents and brackets do not count.
        ("résumé", "resume", True),
        ("ete", "été", True),
        ("saber (fate)", "fate", True),
        ("saber(fate)", "saber(fate", True),
        ("ガラス", "カラス", False),
        # The small words of a tag do not start a search word.
        ("hand on hip", "oni", False),
    ],
)
def test_which_words_find_a_tag(tag, word, found):
    """A typing mistake still finds its tag; another word does not."""
    match = 1 - levenshtein_with_id(f"{tag} sky tree window light table", word, 1)
    assert (match >= database.SEARCH_MATCH_FLOORS["tags"]) is found


def test_repeated_query_word_still_counts_twice():
    """A repeated word is two query words to the score, as it always was."""
    tags = "cat sofa indoor kitten window light"
    assert levenshtein_with_id(tags, "kitten kitten", 1) != levenshtein_with_id(
        tags, "kitten", 1
    )


def test_distance_matrix_is_computed_once(monkeypatch):
    """Both minima read one matrix; develop built it twice, pair by pair."""
    calls = []
    real = database.process.cdist

    def counting(*args, **kwargs):
        calls.append(args)
        return real(*args, **kwargs)

    monkeypatch.setattr(database.process, "cdist", counting)
    levenshtein_with_id("woman beach sunset ocean", "blonde woman beach", 1)
    assert calls == [
        (["woman", "beach", "sunset", "ocean"], ["blonde", "woman", "beach"])
    ]


def test_nothing_logged_above_debug(caplog):
    caplog.set_level(logging.INFO, logger=database.logger.name)
    levenshtein_with_id("woman beach sunset ocean", "blonde woman beach", 7)
    assert [r for r in caplog.records if r.name == database.logger.name] == []


def test_debug_still_explains_the_score(caplog):
    caplog.set_level(logging.DEBUG, logger=database.logger.name)
    levenshtein_with_id("woman beach sunset ocean", "blonde woman beach", 7)
    messages = [
        r.getMessage() for r in caplog.records if r.name == database.logger.name
    ]
    assert len(messages) == 2
    assert all("picture_id=7" in m for m in messages)
