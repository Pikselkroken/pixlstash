"""The opt-in text search (``pixlstash/search``)."""

import importlib
import json
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import event, text
from sqlalchemy.exc import DatabaseError, OperationalError
from sqlmodel import Session, SQLModel, delete

from pixlstash.database import (
    create_configured_engine,
    description_text_match,
    ocr_text_match,
    prompt_text_match,
)
from pixlstash.db_models import Picture, SortMechanism, Tag
from pixlstash.inference.engine import InferenceEngine
from pixlstash.inference.workflows import text_embedding
from pixlstash.search import tag_rows, text_index, vector_cache
from pixlstash.search.changes import changed_since, hold_snapshot, latest_change
from pixlstash.search.counts import counted_thing, description_counts, label_counts
from pixlstash.search.dense import Vectors, cosines
from pixlstash.search.engine import SearchRequest, rank, search_page
from pixlstash.search.query import ParsedQuery, parse_query
from pixlstash.search.settings import COUNT_SOURCES, SearchSettings, search_settings
from pixlstash.search.tag_scorer import TagScorer
from pixlstash.search.tag_terms import Vocabulary, positive_words
from pixlstash.search.vector_cache import VectorCache
from pixlstash.tasks.text_index_finder import TextIndexFinder
from pixlstash.utils.image_processing.image_utils import ImageUtils
from pixlstash.utils.query.predicate_filter import PredicateFilter

CASES = json.loads((Path(__file__).parent / "search_tag_cases.json").read_text())
# Queries a list of labels cannot settle. When one is solved, take it out.
KNOWN_MISSES = {
    "subject_34",
    "subject_35",
    "subject_42",
    "num-word-count",
}


class Labels:
    """The tags of a few pictures, in memory."""

    def __init__(self, pictures):
        self.size = len(pictures)
        self.vocabulary = Vocabulary(tag for tags in pictures for tag in tags)
        self._pictures = pictures
        self._loaded = set()

    def load(self, tags):
        self._loaded.update(tags)

    def rows(self, tag):
        assert tag in self._loaded, f"{tag!r} was read before it was loaded"
        return np.flatnonzero([tag in tags for tags in self._pictures])


def evidence(pictures, query, guard="guarded"):
    return TagScorer(Labels(pictures), guard).evidence(parse_query(query))


def found(pictures, query, guard="guarded"):
    return set(np.flatnonzero(evidence(pictures, query, guard).score).tolist())


# The query


@pytest.mark.parametrize(
    "query, expected",
    [
        ("red car", ParsedQuery("red car")),
        ("t-shirt -hat", ParsedQuery("t-shirt", excluded_words=frozenset({"hat"}))),
        (
            '"red car" beach',
            ParsedQuery("red car beach", phrases=(("red", "car"),)),
        ),
        (
            'beach -"black hat"',
            ParsedQuery("beach", excluded_labels=frozenset({("black", "hat")})),
        ),
        ("-hat", ParsedQuery("", excluded_words=frozenset({"hat"}))),
    ],
)
def test_what_a_query_asks_for(query, expected):
    assert parse_query(query) == expected


@pytest.mark.parametrize("query", ['beach "red car', 'beach -"hat', 'beach ""'])
def test_an_unfinished_operator_matches_nothing(query):
    assert parse_query(query).impossible


# The tags


def misses(cases):
    wrong = set()
    for case in cases:
        hits = found(case["pictures"], case["query"])
        if not hits >= set(case["must"]) or hits & set(case["must_not"]):
            wrong.add(case["id"])
    return wrong


def test_the_core_cases():
    assert not misses(case for case in CASES if case["core"])


def test_the_hard_cases():
    assert misses(case for case in CASES if not case["core"]) == KNOWN_MISSES


def test_each_check_stops_its_own_mistake():
    bicycles = [["blue bicycle"], ["blue scarf"], ["green bicycle"], ["bicycle"]]
    parades = [["parade", "2018"], ["parade", "2019"], ["2018"], ["winter 2018"]]
    assert 1 not in found(bicycles, "blue bicycle", "subject")
    assert 1 in found(bicycles, "blue bicycle", "numeric")
    assert found(parades, "parade 2018", "numeric") == {0}
    assert 1 in found(parades, "parade 2018", "subject")


def test_excluded_and_quoted_labels():
    pictures = [["black hat", "beach"], ["hat", "beach"], ["beach"], ["red beach"]]
    denied = evidence(pictures, "beach -hat").denied
    assert denied.tolist() == [True, True, False, False]
    denied = evidence(pictures, 'beach -"black hat"').denied
    assert denied.tolist() == [True, False, False, False]
    required = evidence(pictures, '"beach"').required
    assert required.tolist() == [True, True, True, False]


# Counts


@pytest.mark.parametrize("query", ["two bicycles", "2 bicycles", "2bicycles"])
def test_a_count_is_the_same_in_every_spelling(query):
    thing = counted_thing(parse_query(query))
    assert thing == "2bicycles"
    pictures = [
        ["two bicycles"],
        ["2bicycles"],
        ["2 red bicycles"],
        ["three bicycles"],
        ["bicycles", "2 cars"],
        ["not two bicycles"],
    ]
    counting = TagScorer(Labels(pictures)).counting(thing)
    assert counting.tolist() == [True, True, True, False, False, False]


@pytest.mark.parametrize(
    "query",
    [
        "02 bicycles",
        "-2 bicycles",
        "2.0 bicycles",
        "2-3 bicycles",
        "two bicycles outdoors",
        "2 bicycle",
        "two red",
        "2024",
        '"two bicycles"',
        "",
    ],
)
def test_what_is_no_plain_count(query):
    assert counted_thing(parse_query(query)) is None


@pytest.mark.parametrize(
    "description, counts",
    [
        ("Two dogs run on a beach.", True),
        ("On a beach, 2 brown dogs play", True),
        ("There are no people, but two dogs sleep.", True),
        ("There are not two dogs here.", False),
        ("There aren't two dogs here.", False),
        ("Two cats look at dogs.", False),
        ("Three dogs, two cats", False),
        ("A photo from the 1.2 dogs show", False),
        ("two dogs-only signs", False),
        ("__description::two dogs", False),
        (None, False),
    ],
)
def test_what_a_description_counts(description, counts):
    assert description_counts(description, "2dogs") is counts


# The vectors


def test_cosines_are_those_of_a_single_comparison():
    rng = np.random.default_rng(1)
    stored = rng.normal(size=(300, 512)).astype(np.float32) * 3
    query = rng.normal(size=512).astype(np.float32)
    blobs = [vector.tobytes() for vector in stored]
    expected = [ImageUtils.cosine_similarity(query.tobytes(), blob) for blob in blobs]
    together = cosines(Vectors.from_blobs(blobs, 512), query, 300)
    alone = [cosines(Vectors.from_blobs([b], 512), query, 1)[0] for b in blobs]
    assert together.tolist() == alone
    assert np.abs(together - expected).max() < 1e-6


def test_an_unusable_vector_scores_nothing():
    good = np.ones(4, dtype=np.float32)
    blobs = [None, b"", good[:3].tobytes(), (good * 0).tobytes(), good.tobytes()]
    blobs += [(good * value).tobytes() for value in (np.nan, np.inf, 1e30)]
    values = cosines(Vectors.from_blobs(blobs, 4), good, len(blobs))
    assert values.tolist() == [0, 0, 0, 0, 1, 0, 0, 0]
    assert not cosines(Vectors.from_blobs(blobs, 4), good * 0, len(blobs)).any()


# The database

WORDS = (
    "red blue car cars cat hat dog beach 2girls 1girl girl 2023 long hair two girls"
).split()


def vector(rng, size=8):
    return rng.normal(size=size).astype(np.float32)


def new_library(path):
    engine = create_configured_engine(str(path))
    SQLModel.metadata.create_all(engine)
    new_journal(engine)
    return engine


def new_journal(engine):
    journal = importlib.import_module(
        "pixlstash.migrations.versions.0177_add_picture_change_journal"
    )
    with engine.begin() as connection:
        with Operations.context(MigrationContext.configure(connection)):
            journal.upgrade()


@pytest.fixture(scope="module")
def engine(tmp_path_factory):
    engine = new_library(tmp_path_factory.mktemp("v2") / "v.db")
    yield engine
    engine.dispose()


@pytest.fixture
def library(engine):
    """Three hundred made-up pictures; every tenth is in the scrapheap."""
    rng = np.random.default_rng(7)
    with Session(engine) as session:
        session.exec(delete(Tag))
        session.exec(delete(Picture))
        for i in rng.permutation(300).tolist():
            words = rng.choice(WORDS, size=(4, 2))
            session.add(
                Picture(
                    id=i * 3 + 1,
                    file_path=f"{i}.png",
                    format="png",
                    deleted=i % 10 == 0,
                    score=i % 6,
                    text_embedding=vector(rng).tobytes() if i % 7 else None,
                    image_embedding=vector(rng).tobytes() if i % 5 else None,
                    description=" ".join(words[0]) if i % 3 == 0 else None,
                    ocr_text=json.dumps([" ".join(words[1])]) if i % 4 == 0 else None,
                    comfyui_positive_prompt=" ".join(words[2]) if i % 9 == 0 else None,
                )
            )
        session.flush()
        for i in range(300):
            count = rng.integers(0, 5)
            tags = {
                " ".join(rng.choice(WORDS, size=rng.integers(1, 3)))
                for _ in range(count)
            }
            session.add_all(Tag(picture_id=i * 3 + 1, tag=tag) for tag in tags)
        session.commit()
        session.expunge_all()
        yield session


def request_for(query, **changes):
    rng = np.random.default_rng(len(query))
    parsed = parse_query(query)
    settings = {
        "sbert": vector(rng) if parsed.text else None,
        "clip": vector(rng) if parsed.text else None,
        "read_prompts": True,
        "filters": PredicateFilter(only_deleted=False),
    }
    return SearchRequest(query=parsed, **(settings | changes))


def one_by_one(pictures, request):
    """The same search, told picture by picture."""
    query = request.query
    thing = counted_thing(query)
    tags = TagScorer(Labels([p["tags"] for p in pictures]), request.guard)
    tags = tags.evidence(query)
    results = []
    for i, picture in enumerate(pictures):
        if tags.required is not None and not tags.required[i]:
            continue
        if tags.denied is not None and tags.denied[i]:
            continue
        sbert, clip = (
            ImageUtils.cosine_similarity(v.tobytes(), picture[name])
            if v is not None
            else 0.0
            for v, name in (
                (request.sbert, "text_embedding"),
                (request.clip, "image_embedding"),
            )
        )
        literal = query.text and (
            ocr_text_match(picture["ocr_text"], query.text)
            or description_text_match(picture["description"], query.text)
            or prompt_text_match(picture["comfyui_positive_prompt"], query.text)
        )
        tag = tags.score[i]
        if thing and (
            request.counts in ("tags", "both")
            and any(label_counts(positive_words(t), thing) for t in picture["tags"])
            or request.counts in ("descriptions", "both")
            and description_counts(picture["description"], thing)
        ):
            tag = max(tag, 0.5 + 0.5 / 2.2)
        if not (query.only_excludes or tag or sbert >= 0.45 or clip >= 0.25 or literal):
            continue
        score = 0.5 * tag**1.5 + 0.5 * max(0.0, sbert + 1.25 * clip) ** 0.5
        results.append((-(score + 0.35 * bool(literal)), picture["id"]))
    return sorted(results)


QUERIES = [
    "red car",
    "cat",
    "2girls long hair",
    "blue crs",
    "beach -hat",
    '"red car"',
    '-"long hair" girl',
    "-cat",
    "zebra",
    "blue car beach 2023 dog",
    "be ach, dog",
    "2 girls/dog",
    "girls",
]


def snapshot(session, only_deleted=False):
    names = "id text_embedding image_embedding description ocr_text "
    names += "comfyui_positive_prompt"
    return [
        {name: getattr(p, name) for name in names.split()}
        | {"tags": [tag.tag for tag in p.tags]}
        for p in session.query(Picture).order_by(Picture.id)
        if p.deleted == only_deleted
    ]


@pytest.mark.parametrize("keep_words", [False, True])
@pytest.mark.parametrize("small_scope", [0, 1024])
def test_the_ranking_is_the_one_told_picture_by_picture(
    library, monkeypatch, small_scope, keep_words
):
    monkeypatch.setattr(tag_rows, "SMALL_SCOPE", small_scope)
    monkeypatch.setattr(tag_rows, "SMALL_SCOPE_WITH_WORDS", small_scope)
    pictures = snapshot(library)
    for query in QUERIES:
        request = request_for(query, keep_words=keep_words)
        expected = one_by_one(pictures, request)
        ids, scores = rank(library, request)
        assert ids.tolist() == [i for _, i in expected], query
        assert np.allclose(scores, [-s for s, _ in expected], atol=1e-6), query


def test_a_tag_read_without_loading_it_has_its_pictures(library, monkeypatch):
    monkeypatch.setattr(tag_rows, "SMALL_SCOPE", 0)
    pictures = snapshot(library)
    ids = np.array([p["id"] for p in pictures])
    expected = [i for i, p in enumerate(pictures) if "cat" in p["tags"]]
    assert expected
    assert tag_rows.tag_rows(library, ids).rows("cat").tolist() == expected


@pytest.mark.parametrize("query", ["two girls", "2 cars", "1girl"])
def test_a_count_lifts_the_pictures_that_state_it(library, query):
    pictures = snapshot(library)
    rankings = {}
    for counts in COUNT_SOURCES:
        request = request_for(query, counts=counts)
        expected = one_by_one(pictures, request)
        ids, scores = rank(library, request)
        assert ids.tolist() == [i for _, i in expected], counts
        assert np.allclose(scores, [-s for s, _ in expected], atol=1e-6), counts
        rankings[counts] = dict(zip(ids.tolist(), scores.tolist()))
    before, after = rankings["off"], rankings["both"]
    assert after != before
    assert all(after[picture] >= score for picture, score in before.items())


@pytest.mark.parametrize("small_scope", [0, 1024])
def test_other_pictures_change_no_score(library, monkeypatch, small_scope):
    """A scoped link may not learn from a score what lies outside its scope."""
    monkeypatch.setattr(tag_rows, "SMALL_SCOPE", small_scope)
    listed = [p["id"] for p in snapshot(library)]
    inside = set(listed[::4])
    # The sum of these seven strengths depends on the order they are added in,
    # and the capitals outside sort first.
    held = "a girl girls,b girls,c girl,d girls,e girl girls,f girl,g girl".split(",")
    library.add_all(Tag(picture_id=i, tag=tag) for i in listed[:40:4] for tag in held)
    library.add(Tag(picture_id=listed[1], tag="F GIRL"))
    library.flush()
    scope = {"candidate_ids": inside, "counts": "both"}
    before = [rank(library, request_for(q, **scope)) for q in QUERIES]
    library.exec(delete(Tag).where(Tag.picture_id.not_in(inside)))
    library.exec(delete(Picture).where(Picture.id.not_in(inside)))
    library.flush()
    assert sum(len(ids) > 0 for ids, _ in before) >= 8
    for query, (ids, scores) in zip(QUERIES, before):
        assert set(ids.tolist()) <= inside
        after = rank(library, request_for(query, **scope))
        assert after[0].tolist() == ids.tolist(), query
        assert after[1].tolist() == scores.tolist(), query


def test_hidden_tags_leave_full_pages(library):
    hidden = PredicateFilter(only_deleted=False, hidden_tags_filter=["cat"])
    request = request_for("red car", filters=hidden)
    ids, _ = rank(library, request)
    with_cat = {p["id"] for p in snapshot(library) if "cat" in p["tags"]}
    assert with_cat & set(rank(library, request_for("red car"))[0].tolist())
    assert not with_cat & set(ids.tolist())
    pages = [search_page(library, request, offset=o, limit=7) for o in (0, 7)]
    assert [len(page) for page in pages] == [7, 7]
    assert [p.id for page in pages for p, _ in page] == ids[:14].tolist()


def test_a_sorted_page_holds_the_same_pictures(library):
    request = request_for("red car")
    ids, scores = rank(library, request)
    page = search_page(
        library,
        request,
        sort_mech=SortMechanism(SortMechanism.Keys.SCORE, descending=True),
        limit=1000,
        select_fields={"score", "tags"},
    )
    ratings = [picture.score for picture, _ in page]
    assert ratings == sorted(ratings, reverse=True)
    assert {p.id: s for p, s in page} == dict(zip(ids.tolist(), scores.tolist()))


def test_a_prompt_is_read_only_with_the_right_to(library):
    library.exec(delete(Tag))
    prompts = {
        p["id"]
        for p in snapshot(library)
        if prompt_text_match(p["comfyui_positive_prompt"], "beach")
    }
    others = {
        p["id"]
        for p in snapshot(library)
        if ocr_text_match(p["ocr_text"], "beach")
        or description_text_match(p["description"], "beach")
    }
    for allowed in (True, False):
        request = request_for("beach", sbert=None, clip=None, read_prompts=allowed)
        expected = others | prompts if allowed else others
        assert set(rank(library, request)[0].tolist()) == expected
    assert prompts - others


def test_a_search_reads_one_state(engine, library, monkeypatch):
    """A tag written while a search runs is not half in its result."""
    request = request_for("zebra", sbert=None, clip=None)
    read = tag_rows.tag_rows

    def write_first(session, ids, keep_words):
        with Session(engine) as other:
            other.add(Tag(picture_id=int(ids[0]), tag="zebra"))
            other.commit()
        return read(session, ids, keep_words)

    library.rollback()
    monkeypatch.setattr("pixlstash.search.engine.tag_rows", write_first)
    assert not len(rank(library, request)[0])
    library.rollback()
    monkeypatch.undo()
    assert len(rank(library, request)[0]) == 1


@pytest.mark.parametrize("query", ["red car", "-cat", '"red'])
def test_an_empty_library_and_an_unfinished_query(library, query):
    nothing = request_for(query, candidate_ids=set())
    assert search_page(library, nothing, limit=10) == []
    if parse_query(query).impossible:
        assert search_page(library, request_for(query), limit=10) == []


# What stays in memory between searches


def same_ranking(session, query, cache, **changes):
    """Check a search with everything kept against one that reads it all."""
    kept = request_for(query, vector_cache=cache, keep_words=True, **changes)
    read = request_for(query, **changes)
    ids, scores = rank(session, read)
    kept_ids, kept_scores = rank(session, kept)
    assert kept_ids.tolist() == ids.tolist(), query
    assert kept_scores.tobytes() == scores.tobytes(), query
    return ids


def cache_of(engine):
    def run_read(func, *args):
        with Session(engine) as session:
            return func(session, *args)

    return VectorCache(run_read)


@pytest.fixture
def cache(engine, library):
    cache = cache_of(engine)
    cache.renew((8, 8), 1)
    yield cache
    cache.close()


@contextmanager
def statements(engine):
    """Collect the SQL that runs."""
    seen = []

    def note(connection, cursor, statement, *rest):
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", note)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", note)


def test_the_vault_records_what_a_search_must_read_again(engine, library):
    def changed(*statements, commit=True):
        with Session(engine) as session:
            before = latest_change(session)
        with engine.connect() as connection:
            for statement in statements:
                connection.execute(text(statement))
            connection.commit() if commit else connection.rollback()
        with Session(engine) as session:
            return changed_since(session, before).tolist()

    for column in (
        "text_embedding",
        "image_embedding",
        "description",
        "ocr_text",
        "comfyui_positive_prompt",
    ):
        assert changed(f"UPDATE picture SET {column} = NULL WHERE id = 7") == [7]
    assert changed("UPDATE picture SET score = 5, deleted = 1 WHERE id = 7") == []
    assert changed("DELETE FROM picture WHERE id = 7", commit=False) == []
    row = (
        "INTO picture (id, file_path, format, deleted) VALUES (9001, 'x.png', 'png', 0)"
    )
    assert changed(f"INSERT {row}") == [9001]
    # The rule of the outer statement holds in the trigger too.
    write = "UPDATE OR IGNORE picture SET description = 'a' WHERE id IN (7, 9001)"
    assert changed(write, write) == [7, 9001]
    assert changed("UPDATE picture SET id = 9002 WHERE id = 9001") == [9001, 9002]
    assert changed("DELETE FROM picture WHERE id = 9002") == [9002]
    assert changed(f"INSERT OR IGNORE {row}") == [9001]


def test_kept_vectors_and_words_change_no_result(engine, library, monkeypatch):
    """Whatever is written, and whether the cache knows it yet or not."""
    monkeypatch.setattr(vector_cache, "BLOCK_ROWS", 64)
    monkeypatch.setattr(vector_cache, "REFRESH_AFTER", 10**9)
    monkeypatch.setattr(tag_rows, "SMALL_SCOPE_WITH_WORDS", 0)
    rng = np.random.default_rng(11)
    cache = cache_of(engine)
    cache.renew((8, 8), 1)
    some = [p["id"] for p in snapshot(library)[::3]]
    for step in range(60):
        blobs = [
            None if kind == 0 else vector(rng, 7 if kind == 1 else 8).tobytes()
            for kind in rng.integers(0, 6, size=2)
        ]
        picture_id = int(rng.integers(1, 900))
        with Session(engine) as session:
            picture = session.get(Picture, picture_id)
            if picture and step % 3 == 0:
                session.delete(picture)
            else:
                picture = picture or Picture(
                    id=picture_id, file_path=f"new{step}.png", format="png"
                )
                picture.text_embedding, picture.image_embedding = blobs
                session.add(picture)
                session.add(Tag(picture_id=picture_id, tag=f"red car {step}"))
            session.commit()
        if step % 7 == 6:
            cache.renew((8, 8), 1)
        library.rollback()
        for query in ("red car", QUERIES[step % len(QUERIES)]):
            same_ranking(library, query, cache)
            same_ranking(library, query, cache, candidate_ids=some)
    entry = cache._entry
    assert all(len(column.blocks) > 1 for column in entry.columns)
    assert any(column.size > len(column.ids) for column in entry.columns)


def test_only_changed_vectors_are_read_again(engine, library, cache):
    with statements(engine) as seen:
        same = rank(library, request_for("red car", vector_cache=cache))
    assert len(same[0])
    assert not any("embedding" in statement for statement in seen)

    library.get(Picture, 4).text_embedding = vector(np.random.default_rng(1)).tobytes()
    library.commit()
    with statements(engine) as seen:
        rank(library, request_for("red car", vector_cache=cache))
    assert sum("text_embedding" in statement for statement in seen) == 1
    with Session(engine) as session:
        _, changed = cache.look_up(session, (8, 8), 1)
    assert changed.tolist() == [4]


def test_many_changes_renew_the_cache_beside_the_search(
    engine, library, cache, monkeypatch
):
    monkeypatch.setattr(vector_cache, "REFRESH_AFTER", 3)
    for picture_id in (4, 7, 10):
        library.get(Picture, picture_id).text_embedding = None
    library.commit()
    old = cache._entry
    same_ranking(library, "red car", cache)
    cache._worker.join()
    assert cache._entry.seq > old.seq
    # A search that began before the renewal keeps to what it saw.
    assert not np.isin([4, 7, 10], cache._entry.columns[0].ids).any()
    assert np.isin([4, 7, 10], old.columns[0].ids).any()


def test_half_a_cache_of_old_vectors_is_read_anew(engine, library, monkeypatch):
    monkeypatch.setattr(vector_cache, "BLOCK_ROWS", 10)
    cache = cache_of(engine)
    cache.renew((8, 8), 1)
    sizes = []
    for step in range(4):
        library.execute(text("UPDATE picture SET image_embedding = image_embedding"))
        library.commit()
        cache.renew((8, 8), 1)
        sizes.append(cache._entry.columns[1].size / len(cache._entry.columns[1].ids))
        same_ranking(library, "red car", cache)
    assert max(sizes) <= 2.1 and 1 in sizes


def test_a_change_during_the_filling_is_not_missed(engine, library):
    """It comes after the state that was read, and before the cache is used."""

    def run_read(func, *args):
        with Session(engine) as session:
            entry = func(session, *args)
        with Session(engine) as session:
            session.get(Picture, 4).text_embedding = None
            session.delete(session.get(Picture, 7))
            session.commit()
        return entry

    cache = VectorCache(run_read)
    cache.renew((8, 8), 1)
    library.rollback()
    ids = same_ranking(library, "blue car", cache)
    assert 7 not in ids
    with Session(engine) as session:
        assert cache.look_up(session, (8, 8), 1)[1].tolist() == [4, 7]


def test_a_search_older_than_the_cache_reads_for_itself(engine, library, cache):
    before = rank(library, request_for("red car"))  # holds its state from here on
    with Session(engine) as session:
        session.execute(text("UPDATE picture SET text_embedding = NULL"))
        session.commit()
    cache.renew((8, 8), 1)
    assert not len(cache._entry.columns[0].ids)
    after = rank(library, request_for("red car", vector_cache=cache))
    assert after[1].tobytes() == before[1].tobytes()


def test_the_cache_is_filled_from_one_state(engine, library, monkeypatch):
    before = rank(library, request_for("red car"))
    cache = cache_of(engine)

    def write_after(session):
        latest = latest_change(session)
        with Session(engine) as other:
            other.execute(text("UPDATE picture SET text_embedding = NULL"))
            other.commit()
        return latest

    with monkeypatch.context() as patched:
        patched.setattr(vector_cache, "latest_change", write_after)
        cache.renew((8, 8), 1)
    # The number of the entry fits this search, so its vectors have to as well.
    assert cache.look_up(library, (8, 8), 1)
    after = rank(library, request_for("red car", vector_cache=cache))
    assert after[1].tobytes() == before[1].tobytes()


def test_another_database_is_never_answered_from_the_cache(
    library, cache, tmp_path, monkeypatch
):
    """A restore brings in another file, with the same ids for other pictures."""
    other = new_library(tmp_path / "other.db")
    rng = np.random.default_rng(5)
    with Session(other) as session:
        for picture in snapshot(library):
            session.add(
                Picture(
                    id=picture["id"],
                    file_path=f"{picture['id']}.png",
                    format="png",
                    text_embedding=vector(rng).tobytes(),
                    image_embedding=vector(rng).tobytes(),
                )
            )
        session.commit()
        # Its changes have higher numbers than the ones the cache knows.
        session.execute(text("UPDATE sqlite_sequence SET seq = 1000000000"))
        session.get(Picture, 4).description = "a red car"
        session.commit()
        assert cache.look_up(session, (8, 8), 1) is None
        same_ranking(session, "red car", cache)
    cache.close()
    other.dispose()


def test_a_library_over_the_limit_is_read_from_the_vault(
    engine, library, monkeypatch, caplog
):
    monkeypatch.setattr(vector_cache, "_MB", 1000)
    cache = cache_of(engine)
    for _ in range(3):
        same_ranking(library, "red car", cache, cache_mb=1)
        cache._worker.join()
    assert cache._entry is None
    assert len([r for r in caplog.records if "more than the 1 MB" in r.message]) == 1


def test_a_failed_filling_leaves_the_search_as_it_was(engine, library, caplog):
    def run_read(func, *args):
        raise RuntimeError("no connection")

    broken = VectorCache(run_read)
    same_ranking(library, "red car", broken)
    broken._worker.join()
    assert "Could not read the embeddings" in caplog.text
    same_ranking(library, "red car", broken)
    broken.close()


def test_without_its_triggers_the_vault_is_read(engine, library, cache):
    hold_snapshot(library)  # so that the rollback brings it back
    library.execute(text("DROP TRIGGER trg_picture_change_update"))
    library.get(Picture, 4).text_embedding = None
    library.flush()
    assert cache.look_up(library, (8, 8), 1) is None
    same_ranking(library, "red car", cache)
    library.rollback()
    assert cache.look_up(library, (8, 8), 1) is not None


def test_a_closed_cache_stays_empty(engine, library):
    reading, go_on = threading.Event(), threading.Event()

    def run_read(func, *args):
        reading.set()
        assert go_on.wait(10)
        with Session(engine) as session:
            return func(session, *args)

    cache = VectorCache(run_read)
    same_ranking(library, "red car", cache)
    assert reading.wait(10)
    closing = threading.Thread(target=cache.close)
    closing.start()
    closing.join(0.2)
    assert closing.is_alive(), "the vault must not close below a read"
    go_on.set()
    closing.join(10)
    assert not closing.is_alive() and cache._entry is None
    worker = cache._worker
    same_ranking(library, "red car", cache)
    assert cache._worker is worker and not worker.is_alive()


def test_a_column_joins_the_cache_when_a_search_needs_it(engine, library):
    cache = cache_of(engine)
    cache.renew((8, None), 1)
    with Session(engine) as session:
        assert cache.look_up(session, (8, None), 1)
        assert cache.look_up(session, (None, None), 1)
        assert cache.look_up(session, (None, 8), 1) is None
    cache._worker.join()
    assert cache._entry.dimensions == (8, 8)
    same_ranking(library, "red car", cache)
    same_ranking(library, "red car", cache, sbert=None)
    cache.close()


# The vectors of the search texts


@pytest.fixture
def index(engine, library, monkeypatch):
    """Keep a text index. Returns the function that brings it up to date."""
    monkeypatch.setattr("pixlstash.search.engine.FEW_PICTURES", 0)

    def update():
        library.rollback()
        with Session(engine) as session:
            while text_index.update(session, 128):
                pass
            assert text_index.up_to_date(session)

    update()
    yield update
    library.rollback()
    with Session(engine) as session:
        text_index.drop(session)


def same_by_index(session, query, **changes):
    """Check a search by the index against one that reads the texts."""
    session.rollback()
    read = request_for(query, **changes)
    found = text_index.look_up(session, read.query.text, read.read_prompts)
    assert found is not None, query
    ids, scores = rank(session, read)
    by_index_ids, by_index = rank(session, replace(read, index="indexed"))
    assert by_index_ids.tolist() == ids.tolist(), query
    assert by_index.tobytes() == scores.tobytes(), query
    return set(ids.tolist())


TEXTS = {
    # id: description, ocr_text, comfyui_positive_prompt
    5001: ("running", "glimring", None),
    5002: ("café", "C0FFEE", None),
    5003: ("Straße", "L00SE", None),
    5004: ("red", "hat", None),
    5005: ("__description::engine", "1", "<lora:coffee:0.8> embedding:coffee"),
    5006: ("the", "the glimmeringly", None),
    5007: ("blue sports car", None, None),
    5008: ("red fox", "foo_bar", "whisper"),
    5009: ("red fox", "GLIMM3R1NG", "Café porcelain"),
    5010: ("Two dogs. No 3 cats, 2girls", "it's x-ray 日本語テキスト", "2_dogs"),
    144444444: ("BLUE SHIRT", "19", "hat embroidery"),
}


@pytest.mark.parametrize(
    ("query", "with_prompts", "without"),
    [
        ("run", [], None),
        ("running", [5001], None),
        ("cafe", [], None),
        ("café", [5002, 5009], [5002]),
        ("cafe\u0301", [5002, 5009], [5002]),
        ("STRASSE", [5003], None),
        ("coffee", [5002], None),
        ("loose", [], None),
        ("lo0se", [5003], None),
        ("red hat", [], None),
        ("engine", [], None),
        ("the", [5006], None),
        ("blue car", [5007], None),
        ("1", [5005], None),
        ("19", [144444444], None),
        ("foo_bar", [5008], None),
        ("foo", [], None),
        ("blue_shirt", [144444444], None),
        ("glimmering", [5001, 5006, 5009], None),
        ("whisper", [5008], []),
        ("red fox", [5008, 5009], None),
        ("dogs", [5010], None),
        ("日本語テキスト", [5010], None),
        ('(fox AND "*blue)', [], None),
        ("fox OR red", [5008, 5009], None),
        ("NEAR(fox)", [], None),
        ("fox' OR 1=1 --", [5008, 5009], None),
        ("☃", [], None),
        ("hat embroidery", [144444444], []),
    ],
)
def test_the_index_holds_the_words_the_texts_are_matched_by(
    library, index, query, with_prompts, without
):
    texts = {"sbert": None, "clip": None}
    library.exec(delete(Tag))
    library.exec(delete(Picture))
    for picture_id, (description, ocr_text, prompt) in TEXTS.items():
        library.add(
            Picture(
                id=picture_id,
                file_path=f"{picture_id}.png",
                format="png",
                description=description,
                ocr_text=ocr_text,
                comfyui_positive_prompt=prompt,
            )
        )
    library.commit()
    index()
    everything = {
        True: with_prompts,
        False: with_prompts if without is None else without,
    }
    for read_prompts, expected in everything.items():
        texts["read_prompts"] = read_prompts
        assert same_by_index(library, query, **texts) == set(expected)
        for some in ([5007], [5001, 5009, 144444444]):
            found = same_by_index(library, query, candidate_ids=some, **texts)
            assert found == {*expected} & {*some}


def test_the_index_changes_no_result(engine, library, index, monkeypatch):
    """Whatever is written, and whether the index knows it yet or not."""
    monkeypatch.setattr(text_index, "BATCH", 16)
    rng = np.random.default_rng(12)
    cache = cache_of(engine)
    cache.renew((8, 8), 1)
    some = [p["id"] for p in snapshot(library)[::3]]
    texts = ["two girls", "2 cars by the beach", "no 2girls", "car", "C4R beach", None]
    counted = 0
    for step in range(60):
        picture_id = int(rng.integers(1, 900))
        with Session(engine) as session:
            picture = session.get(Picture, picture_id)
            if picture and step % 4 == 0:
                session.delete(picture)
            else:
                picture = picture or Picture(
                    id=picture_id, file_path=f"new{step}.png", format="png"
                )
                picture.description, picture.ocr_text = rng.choice(texts, size=2)
                picture.comfyui_positive_prompt = rng.choice(texts)
                session.add(picture)
            session.commit()
        if step % 7 == 6:
            index()
        for query in ("2girls", "beach", QUERIES[step % len(QUERIES)]):
            everything = {
                "counts": "descriptions",
                "read_prompts": step % 2 == 0,
                "vector_cache": cache if step % 3 else None,
            }
            same_by_index(library, query, **everything)
            same_by_index(library, query, candidate_ids=some, **everything)
        found = text_index.look_up(library, "girls", False, ("2girls", "girls"))
        counted += len(found.described)
    assert counted


def test_a_search_by_the_index_reads_only_the_texts_it_must(
    engine, library, index, monkeypatch
):
    def reads_texts(request):
        library.rollback()
        with statements(engine) as seen:
            rank(library, request)
        return any("_text_match" in statement for statement in seen)

    request = request_for("red car", index="indexed", counts="descriptions")
    rank(library, request)
    assert not reads_texts(request)
    three = replace(request, candidate_ids=[4, 7, 10])
    assert not reads_texts(three)
    monkeypatch.setattr("pixlstash.search.engine.FEW_PICTURES", 3)
    assert reads_texts(three)
    assert not reads_texts(request)
    with engine.begin() as connection:
        connection.execute(text("UPDATE picture SET ocr_text = NULL WHERE id = 7"))
    library.rollback()
    with statements(engine) as seen:
        rank(library, request)
    (again,) = (statement for statement in seen if "ocr_text_match" in statement)
    assert "json_each" in again


def test_the_words_of_prompts_are_opened_only_with_the_right_to(engine, library, index):
    def deny(action, table, column, *rest):
        private = column == "comfyui_positive_prompt" or "index_prompt" in str(table)
        return sqlite3.SQLITE_DENY if private else sqlite3.SQLITE_OK

    library.rollback()
    connection = library.connection().connection.dbapi_connection
    connection.set_authorizer(deny)
    try:
        request = request_for("beach", index="indexed", read_prompts=False)
        assert len(rank(library, request)[0])
        with pytest.raises(DatabaseError, match="prohibited"):
            rank(library, replace(request, read_prompts=True))
    finally:
        connection.set_authorizer(None)


def test_a_hidden_picture_does_not_stand_in_for_a_misread_word(library, index):
    library.get(Picture, 7).ocr_text = "C0FFEE"
    library.get(Picture, 10).ocr_text = "coffee"
    library.commit()
    index()
    texts = {"sbert": None, "clip": None}
    assert same_by_index(library, "coffee", candidate_ids=[7], **texts) == {7}
    assert same_by_index(library, "coffee", **texts) == {7, 10}


@pytest.mark.parametrize(
    ("limit", "most", "query"),
    [
        ("MOST_WORDS", 2, "coffee"),
        ("MOST_WORDS", 5, "coffee c0ffee"),
        ("MOST_SPELLINGS", 2, "coffee"),
        ("MOST_CHANGED", 2, "beach"),
        ("LONGEST_QUERY", 5, "coffee"),
    ],
)
def test_what_is_too_much_for_the_index_is_read(
    library, index, monkeypatch, limit, most, query
):
    library.get(Picture, 7).ocr_text = "coffee c0ffee coffe3"
    library.commit()
    if limit != "MOST_CHANGED":
        index()
        assert text_index.look_up(library, query, True)
    else:
        library.execute(text("UPDATE picture SET ocr_text = NULL WHERE id < 9"))
        library.commit()
    monkeypatch.setattr(text_index, limit, most)
    assert text_index.look_up(library, query, True) is None
    expected = [list(part) for part in rank(library, request_for(query))]
    by_index = rank(library, request_for(query, index="indexed"))
    assert [list(part) for part in by_index] == expected
    monkeypatch.setattr(text_index, limit, most + 1)
    assert text_index.look_up(library, query, True)


def test_an_index_that_does_not_fit_the_library_is_not_used(engine, library, index):
    def usable():
        with Session(engine) as session:
            return text_index.look_up(session, "beach", True) is not None

    assert usable()
    # As a migration would, or an older version that filled them otherwise.
    for change in (
        "CREATE TABLE another (id INTEGER)",
        "DROP TABLE another",
        "UPDATE search_index_state SET format = format + 1",
        "DROP TRIGGER trg_picture_change_update",
    ):
        with engine.begin() as connection:
            connection.execute(text(change))
        assert not usable()
        if "TRIGGER" not in change:
            index()
            assert usable()
    with Session(engine) as session:
        assert not text_index.possible(session)
    new_journal(engine)
    index()
    assert usable()


def test_pictures_from_before_the_journal_are_indexed(engine, library, index):
    library.rollback()
    with Session(engine) as session:
        text_index.drop(session)
        session.execute(text("DELETE FROM picture_change"))
        session.commit()
    index()
    assert len(text_index.look_up(library, "beach", True).texts)
    same_by_index(library, "beach")


def test_a_stopped_build_goes_on_where_it_was(engine, library, index):
    with Session(engine) as session:
        text_index.drop(session)
        assert not text_index.exists(session)
    with Session(engine) as session:
        assert text_index.update(session, 200)
        assert not text_index.up_to_date(session)
    same_by_index(library, "beach")
    before = library.execute(text("SELECT count(*) FROM search_index_ocr")).scalar()
    library.rollback()
    with Session(engine) as session, pytest.MonkeyPatch.context() as patched:
        patched.setattr(text_index, "_index", lambda *_: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            text_index.update(session)
    after = library.execute(text("SELECT count(*) FROM search_index_ocr")).scalar()
    assert 0 < before == after
    index()
    same_by_index(library, "beach")


def test_the_shadow_compares_and_changes_nothing(engine, library, index, caplog):
    caplog.set_level("INFO", logger="pixlstash.search.engine")
    request = request_for("beach", index="shadow")
    expected = [list(part) for part in rank(library, request_for("beach"))]
    assert [list(part) for part in rank(library, request)] == expected
    (record,) = caplog.records
    assert record.levelname == "INFO" and "wrong about 0 of 270 pictures" in caplog.text
    caplog.clear()
    library.rollback()
    with engine.begin() as connection:
        connection.execute(text("DELETE FROM search_index_ocr"))
    assert [list(part) for part in rank(library, request)] == expected
    (record,) = caplog.records
    assert record.levelname == "WARNING" and "wrong about 0" not in caplog.text
    assert "beach" not in caplog.text


@pytest.fixture
def finder(engine, library, monkeypatch):
    """The finder of the task that keeps the index, over the made-up library."""
    monkeypatch.setattr("pixlstash.tasks.text_index_finder._CHECK_INTERVAL_S", 0)
    monkeypatch.setenv("PIXLSTASH_SEARCH_V2", "on")
    monkeypatch.setenv("PIXLSTASH_SEARCH_V2_INDEX", "indexed")

    def run(step, *args, priority=None):
        with Session(engine) as session:
            return step(session, *args)

    library.rollback()
    vault = SimpleNamespace(
        db=SimpleNamespace(run_task=run, run_immediate_read_task=run)
    )
    yield TextIndexFinder(vault)
    library.rollback()
    with Session(engine) as session:
        text_index.drop(session)


def test_the_index_is_kept_while_it_is_asked_for(engine, library, finder, monkeypatch):
    def tables():
        names = "SELECT count(*) FROM sqlite_master WHERE name LIKE 'search_index%'"
        with engine.connect() as connection:
            return connection.execute(text(names)).scalar()

    finder.find_task().run()
    assert finder.find_task() is None
    same_by_index(library, "beach")
    library.get(Picture, 7).ocr_text = "beach"
    library.commit()
    finder.find_task().run()
    assert finder.find_task() is None
    for name, value in (("_INDEX", "legacy"), ("", "off")):
        monkeypatch.setenv("PIXLSTASH_SEARCH_V2" + name, value)
        assert tables()
        finder.find_task().run()
        assert not tables() and finder.find_task() is None
        monkeypatch.setenv("PIXLSTASH_SEARCH_V2", "on")
        monkeypatch.setenv("PIXLSTASH_SEARCH_V2_INDEX", "shadow")
        finder.find_task().run()


def test_a_damaged_index_is_not_used_and_made_anew(engine, library, finder, caplog):
    finder.find_task().run()
    with engine.begin() as connection:
        connection.execute(text("DELETE FROM search_index_ocr_data WHERE id > 10"))
    expected = [list(part) for part in rank(library, request_for("beach"))]
    library.rollback()
    by_index = rank(library, request_for("beach", index="indexed"))
    assert [list(part) for part in by_index] == expected
    assert "gives no answer" in caplog.text and "[SQL" not in caplog.text
    # Nothing has changed, so only the first look of the next start finds out.
    assert finder.find_task() is None
    finder = TextIndexFinder(finder._vault)
    finder.find_task().run()
    assert "is damaged" in caplog.text
    same_by_index(library, "beach")
    assert finder.find_task() is None


@pytest.mark.parametrize(
    ("error", "kept"),
    [(OperationalError, True), (DatabaseError, False)],
)
def test_an_index_that_cannot_be_written_is_dropped_only_if_damaged(
    engine, library, finder, monkeypatch, caplog, error, kept
):
    finder.find_task().run()
    library.get(Picture, 7).ocr_text = "secret"
    library.commit()

    def fail(session):
        raise error("INSERT", {"words": "secret"}, sqlite3.Error("no room"))

    with monkeypatch.context() as patched:
        patched.setattr(text_index, "update", fail)
        finder.find_task().run()
    assert "no room" in caplog.text and "secret" not in caplog.text
    with Session(engine) as session:
        assert text_index.exists(session) == kept
    finder.find_task().run()
    same_by_index(library, "secret")


def test_a_library_that_cannot_keep_an_index_says_so_once(
    engine, library, finder, caplog
):
    with engine.begin() as connection:
        connection.execute(text("DROP TRIGGER trg_picture_change_insert"))
    try:
        assert finder.find_task() is None and finder.find_task() is None
        assert caplog.text.count("cannot be kept") == 1
    finally:
        new_journal(engine)


class Encoder:
    def __init__(self):
        self.device = "cuda"
        self.asked = []
        self.answer = np.ones(3, dtype=np.float32)

    def encode(self, texts):
        return [self.encode_text(text) for text in texts]

    def encode_text(self, text):
        self.asked.append(text)
        return self.answer


@pytest.fixture
def encoders():
    """An engine over a pretend CLIP and SBERT service, asked as the vault does."""

    class Sentences(Encoder):
        pass

    clip, sbert, lock = Encoder(), Sentences(), threading.Lock()

    @contextmanager
    def query_services():
        with lock:
            yield clip, sbert

    engine = InferenceEngine.__new__(InferenceEngine)
    engine.query_services = query_services

    def query_vectors(query, **options):
        return engine.text_embedding_workflow.query_vectors(query, **options)

    return query_vectors, clip, sbert


def test_a_repeated_search_runs_no_model(encoders):
    query_vectors, clip, sbert = encoders
    threads = [
        threading.Thread(target=query_vectors, args=("Red Car",)) for _ in range(8)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert (clip.asked, sbert.asked) == (["Red Car"], ["red car"])
    for kept in query_vectors("Red Car"):
        with pytest.raises(ValueError):
            kept[0] = 5


def test_a_failed_vector_is_asked_for_again(encoders):
    query_vectors, clip, _ = encoders
    clip.answer = None
    assert query_vectors("cat")[1] is None
    clip.answer = np.zeros(3)
    assert query_vectors("cat")[1] is not None
    assert clip.asked == ["cat", "cat"]


def test_a_vector_belongs_to_its_device(encoders):
    query_vectors, clip, _ = encoders
    query_vectors("cat")
    clip.device = "cpu"
    query_vectors("cat")
    assert clip.asked == ["cat", "cat"]


def test_a_link_cannot_tell_what_others_searched_for(encoders):
    query_vectors, clip, sbert = encoders
    for link in (None, "one", "two", "one", None):
        query_vectors("cat", link=link)
    assert clip.asked == sbert.asked == ["cat"] * 3


def test_only_what_is_needed_is_made_and_kept(encoders, monkeypatch):
    monkeypatch.setattr(text_embedding, "QUERY_VECTORS_KEPT", 2)
    query_vectors, clip, sbert = encoders
    assert query_vectors("  ") == (None, None)
    for query in ("a", "b", "a", "c", "a", "b"):
        assert query_vectors(query, sentence=False)[0] is None
    assert sbert.asked == []
    assert clip.asked == ["a", "b", "c", "b"]


def test_the_search_is_off_unless_asked_for(monkeypatch):
    monkeypatch.delenv("PIXLSTASH_SEARCH_V2", raising=False)
    assert not search_settings().enabled
    monkeypatch.setenv("PIXLSTASH_SEARCH_V2", "1")
    monkeypatch.setenv("PIXLSTASH_SEARCH_V2_GUARD", "nonsense")
    monkeypatch.setenv("PIXLSTASH_SEARCH_V2_CACHE_MB", "-5")
    assert search_settings() == SearchSettings(enabled=True)
    monkeypatch.setenv("PIXLSTASH_SEARCH_V2_CACHE", "Both")
    monkeypatch.setenv("PIXLSTASH_SEARCH_V2_CACHE_MB", "100")
    assert (search_settings().cache, search_settings().cache_mb) == ("both", 100)
