"""The fuzzy tag score that free-text search runs once per picture (#3033).

It runs inside SQLite for every picture in the library, so its cost is
per-request cost times the library size: one distance per tag/word pair, and
no log line above DEBUG.
"""

import logging
import math

import numpy as np
import pytest

from pixlstash import database
from pixlstash.database import levenshtein_with_id
from pixlstash.utils.image_processing.image_utils import ImageUtils

# Scores recorded from the code before #3033; the rewrite must not move them.
GOLDEN = [
    (
        "woman beach sunset ocean blonde smiling",
        "blonde woman on the beach",
        0.029407438437717367,
    ),
    ("cat sofa indoor kitten window light", "Kitten sitting", 0.27501660697105046),
    (
        "portrait studio lighting woman face",
        "a portrait of the sea",
        0.41718252631679004,
    ),
    ("dog park grass running tree sky clouds", "dgo", 0.8251976853057585),
    ("Red CAR street night rain city", "of", 1.15),
    ("Café naïve résumé tag five", "cafe resume", 0.3510821731137636),
    ("", "cat", 1.15),
    ("cat dog bird fish frog", "", 1.15),
    # Odd input, recorded before one query's words were split once per search.
    (None, "cat", 1.0),
    ("  \t ", "cat", 1.15),
    ("cat dog bird fish frog", "   ", 1.15),
    ('Cat, "dog" it\'s-here bird fish', 'cat "dog", bird', 0.13533783338950878),
    ("İstanbul ΣΑΣ 漢字 naïve sky", "istanbul σας 漢字", 0.09793830027976767),
    ("x" * 3000 + " cat dog bird fish", "x" * 500 + " cat", 0.4365518887203094),
    ("Cat CAT cat dog bird", "cat cat dog", 0.017216184486287325),
    ("the cat of dog bird", "the a of", 0.22574996122923077),
]


@pytest.mark.parametrize("tags,query,expected", GOLDEN)
def test_score_is_unchanged(tags, query, expected):
    assert levenshtein_with_id(tags, query, 1) == expected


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
        (["woman", "beach", "sunset", "ocean"], ("blonde", "woman", "beach"))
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


def test_cosine_similarity_keeps_every_bit():
    """A search sorts by this value, so its last digits must not move."""
    rng = np.random.default_rng(3033)
    for size in (384, 512):
        for pair in rng.standard_normal((500, 2, size)).astype(np.float32):
            stored = [vector.tobytes() for vector in pair]
            a, b = (np.frombuffer(blob, dtype=np.float32) for blob in stored)
            expected = np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b))
            found = ImageUtils.cosine_similarity(*stored)
            assert found == float(expected)


def test_cosine_similarity_of_odd_vectors():
    one = np.ones(384, dtype=np.float32).tobytes()
    zero = np.zeros(384, dtype=np.float32).tobytes()
    longer = np.ones(512, dtype=np.float32).tobytes()
    not_a_number = np.full(384, np.nan, dtype=np.float32).tobytes()
    for other in (None, b"", b"abc", zero, longer):
        assert ImageUtils.cosine_similarity(one, other) == 0.0
        assert ImageUtils.cosine_similarity(other, one) == 0.0
    assert math.isnan(ImageUtils.cosine_similarity(one, not_a_number))
    assert ImageUtils.cosine_similarity(one, one) == pytest.approx(1.0)
