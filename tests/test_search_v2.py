"""The opt-in text search (``pixlstash/search``)."""

import json
import threading
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from sqlmodel import Session, SQLModel, delete

from pixlstash.database import (
    create_configured_engine,
    description_text_match,
    ocr_text_match,
    prompt_text_match,
)
from pixlstash.db_models import Picture, SortMechanism, Tag
from pixlstash.inference.workflows import text_embedding
from pixlstash.inference.workflows.text_embedding import TextEmbeddingWorkflow
from pixlstash.search import tag_rows
from pixlstash.search.counts import counted_thing, description_counts, label_counts
from pixlstash.search.dense import Vectors, cosines
from pixlstash.search.engine import SearchRequest, rank, search_page
from pixlstash.search.query import ParsedQuery, parse_query
from pixlstash.search.settings import COUNT_SOURCES, search_settings
from pixlstash.search.tag_scorer import TagScorer
from pixlstash.search.tag_terms import Vocabulary, positive_words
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


@pytest.fixture(scope="module")
def engine(tmp_path_factory):
    engine = create_configured_engine(str(tmp_path_factory.mktemp("v2") / "v.db"))
    SQLModel.metadata.create_all(engine)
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


@pytest.mark.parametrize("small_scope", [0, 1024])
def test_the_ranking_is_the_one_told_picture_by_picture(
    library, monkeypatch, small_scope
):
    monkeypatch.setattr(tag_rows, "SMALL_SCOPE", small_scope)
    pictures = snapshot(library)
    for query in QUERIES:
        request = request_for(query)
        expected = one_by_one(pictures, request)
        ids, scores = rank(library, request)
        assert ids.tolist() == [i for _, i in expected], query
        assert np.allclose(scores, [-s for s, _ in expected], atol=1e-6), query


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


def test_other_pictures_change_no_score(library):
    """A scoped link may not learn from a score what lies outside its scope."""
    inside = {p["id"] for p in snapshot(library)[::4]}
    before = [rank(library, request_for(q, candidate_ids=inside)) for q in QUERIES]
    library.exec(delete(Tag).where(Tag.picture_id.not_in(inside)))
    library.exec(delete(Picture).where(Picture.id.not_in(inside)))
    library.flush()
    assert sum(len(ids) > 0 for ids, _ in before) >= 8
    for query, (ids, scores) in zip(QUERIES, before):
        assert set(ids.tolist()) <= inside
        after = rank(library, request_for(query, candidate_ids=inside))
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

    def write_first(session, ids):
        with Session(engine) as other:
            other.add(Tag(picture_id=int(ids[0]), tag="zebra"))
            other.commit()
        return read(session, ids)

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


# The vectors of the search texts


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
    """A workflow over a pretend CLIP and SBERT service, one search at a time."""

    class Sentences(Encoder):
        pass

    clip, sbert, lock = Encoder(), Sentences(), threading.Lock()

    @contextmanager
    def query_services():
        with lock:
            yield clip, sbert

    engine = SimpleNamespace(query_services=query_services)
    return TextEmbeddingWorkflow(engine), clip, sbert


def test_a_repeated_search_runs_no_model(encoders):
    workflow, clip, sbert = encoders
    threads = [
        threading.Thread(target=workflow.query_vectors, args=("Red Car",))
        for _ in range(8)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert (clip.asked, sbert.asked) == (["Red Car"], ["red car"])
    for kept in workflow.query_vectors("Red Car"):
        with pytest.raises(ValueError):
            kept[0] = 5


def test_a_failed_vector_is_asked_for_again(encoders):
    workflow, clip, _ = encoders
    clip.answer = None
    assert workflow.query_vectors("cat")[1] is None
    clip.answer = np.zeros(3)
    assert workflow.query_vectors("cat")[1] is not None
    assert clip.asked == ["cat", "cat"]


def test_a_vector_belongs_to_its_device(encoders):
    workflow, clip, _ = encoders
    workflow.query_vectors("cat")
    clip.device = "cpu"
    workflow.query_vectors("cat")
    assert clip.asked == ["cat", "cat"]


def test_only_what_is_needed_is_made_and_kept(encoders, monkeypatch):
    monkeypatch.setattr(text_embedding, "QUERY_VECTORS_KEPT", 2)
    workflow, clip, sbert = encoders
    assert workflow.query_vectors("  ") == (None, None)
    for query in ("a", "b", "a", "c", "a", "b"):
        assert workflow.query_vectors(query, sentence=False)[0] is None
    assert sbert.asked == []
    assert clip.asked == ["a", "b", "c", "b"]


def test_the_search_is_off_unless_asked_for(monkeypatch):
    monkeypatch.delenv("PIXLSTASH_SEARCH_V2", raising=False)
    assert not search_settings().enabled
    monkeypatch.setenv("PIXLSTASH_SEARCH_V2", "1")
    monkeypatch.setenv("PIXLSTASH_SEARCH_V2_GUARD", "nonsense")
    assert (search_settings().enabled, search_settings().guard) == (True, "guarded")
