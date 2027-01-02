"""The tools that compare searches (``scripts/search_eval``)."""

import asyncio
import json
import math
import os
import subprocess
import sys
import threading
from argparse import Namespace
from collections import Counter
from contextlib import contextmanager
from contextvars import copy_context
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import numpy as np
import pytest
import requests
from sqlmodel import Session, SQLModel, select

from pixlstash.database import create_configured_engine
from pixlstash.db_models import ImportFolder, Picture, Tag
from pixlstash.db_models.tag import TAG_PENDING_SENTINEL
from pixlstash.routes.pictures import _search
from pixlstash.search import engine as search_engine
from pixlstash.search.engine import SearchRequest
from pixlstash.search.query import parse_query
from pixlstash.search.settings import SearchSettings
from pixlstash.search.tag_scorer import TagEvidence
from pixlstash.utils.snapshot_compression import compress_snapshot

TOOLS = Path(__file__).resolve().parents[1] / "scripts" / "search_eval"
_kept = list(sys.path)
sys.path.insert(0, str(TOOLS))
try:
    import arms
    import coco
    import collect
    import comparators
    import library
    import metrics
    import pilot
    import report
    import safety
    import serve
finally:
    sys.path[:] = _kept


@pytest.fixture(autouse=True)
def folders_of_the_app(monkeypatch, tmp_path):
    """Give back the folders that ``safety.enter`` replaces."""
    for name in ("XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        monkeypatch.setenv(name, str(tmp_path / "of the person"))


def lines_of(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def write_lines(path, lines):
    path.write_text("".join(json.dumps(line) + "\n" for line in lines))
    return path


@contextmanager
def serving(handler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


# --- Staying away from the person's own library ------------------------------


def test_only_a_folder_of_ours_is_opened(tmp_path):
    before = dict(os.environ)
    with pytest.raises(SystemExit, match="left alone"):
        safety.enter(tmp_path)
    assert dict(os.environ) == before

    home = tmp_path / "home"
    library.new(home, 1, "cpu", None)
    settings = safety.enter(home)
    assert settings.is_relative_to(home)
    changed = json.loads(settings.read_text()) | {"image_root": str(tmp_path)}
    settings.write_text(json.dumps(changed))
    with pytest.raises(SystemExit, match="outside"):
        safety.enter(home)


def test_private_files_stay_out_of_a_git_checkout(tmp_path):
    (tmp_path / "checkout" / ".git").mkdir(parents=True)
    with pytest.raises(SystemExit, match="Git checkout"):
        safety.outside_git(tmp_path / "checkout" / "results" / "answers.jsonl")
    assert safety.outside_git(tmp_path / "answers.jsonl")


@pytest.mark.parametrize("in_use", ["vault.db", "copy.db-wal", "copy.db-journal"])
def test_a_library_in_use_is_not_copied(tmp_path, in_use):
    (tmp_path / "copy.db").touch()
    (tmp_path / in_use).touch()
    given = tmp_path / ("vault.db" if in_use == "vault.db" else "copy.db")
    with pytest.raises(SystemExit, match="in use"):
        library.new(tmp_path / "home", 1, "cpu", given)
    assert not (tmp_path / "home").exists()


def test_a_copy_names_no_folder_of_the_original(tmp_path):
    engine = create_configured_engine(str(tmp_path / "v.db"))
    SQLModel.metadata.create_all(engine)
    outside = "/srv/photos/a.png"
    with Session(engine) as session:
        session.add(ImportFolder(folder="/srv/watched"))
        session.add(ImportFolder(folder="C:\\Users\\me\\watched"))
        session.add(Picture(id=1, file_path="ab/inside.png", description=outside))
        session.add(Picture(id=2, file_path=outside))
        session.commit()
    engine.dispose()
    snapshot = tmp_path / "s.sqlite.zst"
    compress_snapshot(str(tmp_path / "v.db"), str(snapshot))

    home = tmp_path / "home"
    library.new(home, 1, "cpu", snapshot)

    copy = create_configured_engine(
        str(home / "config" / "pixlstash" / "images" / "vault.db")
    )
    with Session(copy) as session:
        folders = [row.folder for row in session.exec(select(ImportFolder))]
        pictures = {p.id: p for p in session.exec(select(Picture))}
        assert pictures[1].file_path == "ab/inside.png"
        assert pictures[1].description == outside
        assert pictures[2].file_path == str(home / "folders/srv/photos/a.png")
    copy.dispose()
    assert sorted(folders) == [
        str(home / "folders/C/Users/me/watched"),
        str(home / "folders/srv/watched"),
    ]
    assert (home / "login.json").stat().st_mode & 0o077 == 0
    assert home.stat().st_mode & 0o077 == 0


def test_a_library_grows_by_altered_copies(tmp_path):
    labels = tmp_path / "labels.csv"
    labels.write_text("rare,0,1\ncommon,0,99\nan_artist,1,999\n")
    engine = create_configured_engine(str(tmp_path / "v.db"))
    SQLModel.metadata.create_all(engine)
    vector = np.eye(1, 64, dtype=np.float32)[0]
    with Session(engine) as session:
        session.add(
            Picture(id=7, file_path="a.png", description="a cat", stack_position=0)
        )
        session.add(Picture(id=9, file_path="b.png", text_embedding=vector.tobytes()))
        session.add(Tag(picture_id=7, tag="cat"))
        session.commit()
        library._grow(session, 40, library._frequencies(labels), 1)
        session.expire_all()
        pictures = {p.id: p for p in session.exec(select(Picture))}
        tags = Counter(session.exec(select(Tag.tag)))
    engine.dispose()
    assert sorted(pictures) == [7, 9, *range(10, 48)]
    assert pictures[7].description == "a cat"
    copies = [pictures[number] for number in range(10, 48)]
    assert all(picture.stack_position is None for picture in copies)
    near = [
        float(np.frombuffer(picture.text_embedding, np.float32) @ vector)
        for picture in copies
        if picture.text_embedding
    ]
    assert near and all(0.8 < cosine < 0.98 for cosine in near)
    assert tags["common"] > 5 * tags["rare"]
    assert tags["an artist"] == 0


# --- Measuring ---------------------------------------------------------------


def test_the_measures_of_an_answer():
    # 9 was never judged; 2 is missing; 3 is a weak answer.
    measured = metrics.measure([4, 1, 9, 3], 40, {1: 3, 2: 2, 3: 1, 4: 0})
    best = 7 + 3 / math.log2(3) + 1 / 2
    assert measured == {
        "size": 40,
        "ndcg@10": pytest.approx((7 / math.log2(3) + 1 / math.log2(5)) / best),
        "success@1": 0,
        "success@10": 1,
        "precision@10": 0.1,
        "irrelevant@10": 2,
        "recall@10": 0.5,
        "recall@30": 0.5,
        "recall@50": 0.5,
        "unjudged@10": 0.25,
    }


def test_a_search_nothing_fits_wants_an_empty_answer():
    assert metrics.measure([], 0, {5: 1}) == {"size": 0, "false_hits": 0, "clean": 1}
    measured = metrics.measure([5], 1, {5: 1})
    assert (measured["false_hits"], measured["clean"]) == (1, 0)


def test_a_family_of_searches_is_one_finding():
    alike = [("car", 1.0)] * 50
    mean, low, high = metrics.interval([*alike, ("dog", -1.0)])
    assert mean == pytest.approx(49 / 51)
    # One of the two families can be drawn twice, the other not at all.
    assert (low, high) == (-1, 1)


def test_public_photos_grade_their_own_searches(tmp_path):
    def thing(photo, kind, crowd=0, area=5000):
        return {
            "image_id": photo,
            "category_id": kind,
            "area": area,
            "iscrowd": crowd,
        }

    def photo(number):
        return {"id": number, "file_name": f"{number}.jpg", "width": 100, "height": 100}

    photos = range(1, 21)
    lists = {
        "images": [photo(number) for number in photos],
        "categories": [
            {"id": number, "name": name}
            for number, name in enumerate(("cat", "dog", "car"))
        ],
        "annotations": [
            *(thing(number, 0) for number in (1, 1, 2, 2, 3, 3, 4, 5)),
            *(thing(number, 1) for number in (1, 2, 3, 4)),
            *(thing(number, 2) for number in range(6, 21)),
            # A photo with a crowd has no known count, and 5 shows a tiny dog.
            thing(4, 0, crowd=1),
            thing(4, 0),
            thing(5, 1, area=5),
        ],
    }
    captions = [
        {"image_id": number, "caption": "A red sports car." if number < 9 else "Car"}
        for number in photos
    ]
    (tmp_path / "instances.json").write_text(json.dumps(lists))
    (tmp_path / "captions.json").write_text(json.dumps({"annotations": captions}))
    # Pictures have other ids than photos, and photo 20 was not uploaded.
    ids = {f"{number}.jpg": 100 + number for number in photos if number < 20}
    known = coco.read(tmp_path / "captions.json", tmp_path / "instances.json", ids)
    made = {query["query"]: query for query in coco.queries(known, 100, 1)}

    assert made["cat dog"]["grades"] == {101: 2, 102: 2, 103: 2, 104: 2, 105: 1}
    assert made["two cats"]["grades"] == {101: 2, 102: 2, 103: 2}
    assert made["red car"]["grades"] == dict.fromkeys(range(101, 109), 2)
    assert not made["red car"]["complete"]
    assert 120 not in made["car"]["grades"]


# --- Choosing a search -------------------------------------------------------


def through_the_app(headers, app):
    """Send one search through ``ChooseSearch``; return what comes back."""
    sent = []

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "path": "/api/v1/pictures/search",
        "query_string": b"query=red%20car",
        "headers": headers,
    }
    layer = serve.ChooseSearch(app, arms.app_arms(), {}, SimpleNamespace(_engine=None))
    asyncio.run(layer(scope, None, send))
    return sent[0]


@pytest.fixture
def with_arms(monkeypatch):
    """Let requests choose their search until the test is over."""
    monkeypatch.setattr(_search, "search_settings", _search.search_settings)
    for name in ("rank", "_scan", "tag_rows", "TagScorer"):
        monkeypatch.setattr(search_engine, name, getattr(search_engine, name))
    arms.install()


@pytest.fixture(scope="module")
def pictures(tmp_path_factory):
    """Pictures that "red car" finds by one kind of evidence each, and a dog."""
    engine = create_configured_engine(str(tmp_path_factory.mktemp("arms") / "v.db"))
    SQLModel.metadata.create_all(engine)
    near = np.eye(1, 8, dtype=np.float32).tobytes()
    tags = [(1, "red car"), (1, "dog"), (5, "red car"), (5, TAG_PENDING_SENTINEL)]
    with Session(engine) as session:
        session.add_all(
            [
                Picture(id=1, file_path="1.png"),
                Picture(id=2, file_path="2.png", text_embedding=near),
                Picture(id=3, file_path="3.png", image_embedding=near),
                Picture(id=4, file_path="4.png", description="A red car."),
                Picture(id=5, file_path="5.png"),
            ]
        )
        session.flush()
        session.add_all(Tag(picture_id=i, tag=tag) for i, tag in tags)
        session.commit()
        yield session
    engine.dispose()


def answer_of(arm, session, query, **asked):
    """Return the scores by picture and what let each in."""
    vector = np.eye(1, 8, dtype=np.float32)[0]
    request = SearchRequest(query=parse_query(query), sbert=vector, clip=vector)

    def search():
        arms.CALL.set(call := arms.Call(arm, query))
        ids, scores = search_engine.rank(session, replace(request, **asked))
        return dict(zip(ids.tolist(), scores, strict=True)), call.why

    return copy_context().run(search)


@pytest.mark.parametrize(
    "arm, missing",
    [
        ("both", set()),
        ("without-tags", {1, 5}),
        ("without-sbert", {2}),
        ("without-clip", {3}),
        ("without-texts", {4}),
    ],
)
def test_an_arm_can_do_without_one_kind_of_evidence(pictures, with_arms, arm, missing):
    found, why = answer_of(arms.app_arms()[arm], pictures, "red car")
    kinds = {1: "t", 2: "s", 3: "c", 4: "x", 5: "t"}
    assert dict(zip(found, why, strict=True)) == {
        picture: kind for picture, kind in kinds.items() if picture not in missing
    }


@pytest.mark.parametrize(
    "query, allowed",
    [("red car", {1, 4, 5}), ("red car -dog", {4, 5}), ('"red car"', {1, 5})],
)
def test_quotes_and_exclusions_hold_for_every_tag_score(
    pictures, with_arms, query, allowed
):
    def generous(session, ids, text):
        return TagEvidence(np.ones(len(ids)), denied=ids == 2)

    arm = arms.Arm(SearchSettings(enabled=True), tags=generous)
    found, _ = answer_of(arm, pictures, query, sbert=None, clip=None)
    assert set(found) == allowed | ({3} if '"' not in query else set())


def test_a_scorer_of_the_trials_gets_only_tags_the_request_may_see(pictures):
    given = []

    def scorer(copy, query):
        tags = copy.tags.execute("SELECT picture_id, tag FROM tag").fetchall()
        given.append((query, copy.tags.execute("SELECT id FROM picture").fetchall()))
        given.append(tags)
        return SimpleNamespace(scores={2: 0.5}, denied={1})

    ids = np.array([4, 5])
    found = comparators.Copies().score(scorer, pictures, ids, "red car")
    assert given == [("red car", [(1,), (2,)]), [(2, "red car")]]
    assert found.score.tolist() == [0, 0.5]
    assert found.denied.tolist() == [True, False]


def test_a_request_gets_the_search_it_names(monkeypatch, with_arms):
    monkeypatch.setenv("PIXLSTASH_SEARCH_V2_CACHE", "words")
    used = []

    async def app(scope, receive, send):
        call = arms.CALL.get()
        used.append((_search.search_settings(), call and (call.query, call.unseen)))
        await send({"type": "http.response.start", "status": 200, "headers": []})

    named = [(serve.ARM, b"index"), (serve.UNSEEN, b"1")]
    answer = through_the_app(named, app)
    through_the_app([], app)
    refused = through_the_app([(serve.ARM, b"inxed")], app)

    (with_arm, call), (without, no_call) = used
    assert (with_arm.enabled, with_arm.cache, with_arm.index) == (
        True,
        "off",
        "indexed",
    )
    assert call == ("red car", True)
    assert (without.enabled, without.cache, no_call) == (False, "words", None)
    assert "total" in json.loads(dict(answer["headers"])[serve.TIMING])
    assert refused["status"] == 400


def test_the_veto_drops_a_picture_that_states_another_count(tmp_path, monkeypatch):
    engine = create_configured_engine(str(tmp_path / "v.db"))
    SQLModel.metadata.create_all(engine)
    tags = {1: "2girls", 2: "3girls", 3: "3boys", 4: "girl", 5: "two girls"}
    ranked = np.arange(1, 6), np.linspace(1, 0.5, 5)
    monkeypatch.setattr(comparators, "app_rank", lambda *_: ranked)
    with Session(engine) as session:
        session.add_all(Picture(id=i, file_path=f"{i}.png") for i in tags)
        session.flush()
        session.add_all(Tag(picture_id=i, tag=tag) for i, tag in tags.items())
        session.commit()

        def kept(query):
            request = SimpleNamespace(query=parse_query(query))
            return comparators.veto(session, request)[0].tolist()

        assert kept("2 girls") == [1, 3, 4, 5]
        assert kept("girls") == [1, 2, 3, 4, 5]
    engine.dispose()


def test_a_reranker_moves_only_what_it_read():
    scores = np.array([1.5, 0.9, 0.8, 0.7, 0.6])
    # It read the first, third and fourth picture and likes the last of them.
    order = comparators.reordered(
        scores, np.array([0, 2, 3]), np.array([-9.0, -9.0, 9.0])
    )
    assert order.tolist() == [3, 1, 0, 2, 4]


# --- Collecting --------------------------------------------------------------


def test_only_one_search_runs_beside_writes():
    queries = [{"id": "a"}, {"id": "b", "actor": "link"}]
    options = Namespace(
        arms=["one", "two"], actors=["owner"], phase="unseen", limit=0, seed=1
    )
    alone = Namespace(**vars(options), clients=1, writes=0, trials=2, first_trial=3)
    groups = list(collect.plan(alone, queries))
    assert sorted((g[0]["query"], g[0]["actor"], g[0]["trial"]) for g in groups) == [
        ("a", "owner", 3),
        ("a", "owner", 4),
        ("b", "link", 3),
        ("b", "link", 4),
    ]
    assert all(sorted(t["arm"] for t in group) == ["one", "two"] for group in groups)

    for busy in ({"clients": 4, "writes": 0}, {"clients": 1, "writes": 5}):
        busy = Namespace(**vars(options), **busy, trials=1, first_trial=0)
        groups = [{t["arm"] for t in group} for group in collect.plan(busy, queries)]
        assert sorted(groups, key=str) == [{"one"}, {"two"}]


@pytest.mark.parametrize("busy", [["--clients", "2"], ["--writes", "5"]])
def test_repeated_texts_are_not_timed_on_a_busy_server(
    busy, monkeypatch, tmp_path, capsys
):
    # The server forgets the first texts of a long list before they come again.
    command = ["collect.py", str(tmp_path), "queries", "out", "--phase", "repeat"]
    monkeypatch.setattr(sys, "argv", command + busy)
    with pytest.raises(SystemExit):
        collect.main()
    assert "one client and no writes" in capsys.readouterr().err


def test_a_stopped_collection_goes_on_where_it_was(tmp_path):
    asked = []

    class App(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlsplit(self.path)
            if url.path == "/search-eval":
                body = {"models": True}
            elif url.path == "/api/v1/pictures":
                body = [{"id": 1}, {"id": 2}]
            else:
                asked.append((self.headers, parse_qs(url.query)))
                body = [{"id": 2, "likeness_score": 0.5}]
            body = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            """Say nothing."""

    home, out = tmp_path / "home", tmp_path / "answers.jsonl"
    library.new(home, 1, "cpu", None)
    queries = [
        {"id": "a", "query": "red car", "params": {"only_deleted": "true"}},
        {"id": "b", "query": "dog"},
    ]
    write_lines(tmp_path / "queries.jsonl", queries)
    command = [sys.executable, str(TOOLS / "collect.py"), str(home)]
    command += [str(tmp_path / "queries.jsonl"), str(out)]
    command += ["--arms", "head,both", "--actors", "owner,link"]
    with serving(App) as url:
        actors = {name: {"token": f"test-{name}"} for name in ("owner", "link")}
        actors = {"url": f"{url}/api/v1", "actors": actors}
        (home / "actors.json").write_text(json.dumps(actors))
        subprocess.run(command, check=True, capture_output=True, timeout=60)
        answers = [line for line in lines_of(out) if "arm" in line]
        assert len(answers) == len(asked) == 8
        write_lines(out, [line for line in lines_of(out) if line not in answers[5:]])
        asked.clear()
        subprocess.run(command, check=True, capture_output=True, timeout=60)
        resumed = asked[:]
        asked.clear()
        repeat = [*command, "--phase", "repeat"]
        subprocess.run(repeat, check=True, capture_output=True, timeout=60)

    # Every arm has seen the text before its answer counts.
    searches = [
        (headers["X-Search-Arm"], headers["Authorization"], params["query"][0])
        for headers, params in asked
    ]
    assert len(searches) == 16 and set(Counter(searches).values()) == {2}
    asked = resumed
    assert len(asked) == 3
    again = [line for line in lines_of(out) if line.get("phase") == "unseen"]
    assert {collect.key(line) for line in again} == {
        collect.key(line) for line in answers
    }
    assert len(again) == 8
    for (headers, params), line in zip(asked, again[5:], strict=True):
        assert headers["Authorization"] == f"Bearer test-{line['actor']}"
        assert headers["X-Search-Arm"] == line["arm"]
        assert params == (
            {"query": ["red car"], "only_deleted": ["true"]}
            if line["query"] == "a"
            else {"query": ["dog"]}
        )
        assert (line["ids"], line["size"], line["status"]) == ([2], 1, 200)
    assert {"actor": "link", "visible": [1, 2]} in lines_of(out)


# --- Judging -----------------------------------------------------------------

PLAN = "one,binding,active,,red car,car,owner,yes"


def read_plan(path, *rows):
    path.write_text("\n".join([",".join(pilot.COLUMNS), *rows]) + "\n")
    return pilot.read_plan(path)


@pytest.mark.parametrize(
    ("row", "wrong"),
    [
        ("one,bindings,active,,red car,car,owner,yes", "no category"),
        ("one,binding,all,,red car,car,owner,yes", "no scope_type"),
        ("one,binding,restricted,,red car,car,owner,yes", "scope_alias"),
        ("one,binding,active,,red car,car,link,yes", "scope_alias"),
        ("one,binding,active,,red car,,owner,yes", "family_id"),
        ("one,absent,active,,red car,car,owner,yes", "expected_answerable"),
    ],
)
def test_a_mistake_in_the_plan_is_named(tmp_path, row, wrong):
    _, (said,) = read_plan(tmp_path / "plan.csv", row)
    assert said.startswith("one: ") and wrong in said


def test_a_free_place_in_the_plan_is_no_mistake(tmp_path):
    free = "two,ocr,active,Text in a picture,,,,"
    queries, wrong = read_plan(tmp_path / "plan.csv", PLAN, free)
    assert not wrong
    assert [(q["id"], q["query"], q["actor"]) for q in queries] == [
        ("one", "red car", "owner")
    ]


def test_searches_of_a_family_are_not_split():
    queries = [{"id": n, "family": n // 5} for n in range(100)]
    parts = pilot.split(queries, 0.3, 1)
    of = {name: {q["family"] for q in part} for name, part in parts.items()}
    assert not of["tuning"] & of["held-out"]
    assert (len(parts["tuning"]), len(parts["held-out"])) == (30, 70)


def pooled(answers, visible=range(100), known=(), **amounts):
    query = {"id": "one", "query": "red car", "actor": "owner", "params": {}}
    amounts = {"depth": 2, "dropped": 3, "outside": 4, "seed": 1} | amounts
    formats = dict.fromkeys(visible, "PNG")
    answers = [{"ids": ids, "size": size} for ids, size in answers]
    return pilot.pool(query, answers, formats, list(known), **amounts)


def test_what_a_person_judges():
    lines = pooled([(range(20), 20), (range(1, 11), 10)], known=[1, 50])
    why = {line["picture"]: line["why"] for line in lines}
    assert {p for p, reasons in why.items() if "first" in reasons} == {0, 1, 2}
    assert {p for p, reasons in why.items() if "known" in reasons} == {1, 50}
    dropped = {p for p, reasons in why.items() if reasons == ["dropped"]}
    assert len(dropped) == 3 and dropped < set(range(11, 20))
    outside = {p for p, reasons in why.items() if reasons == ["outside"]}
    assert len(outside) == 4 and min(outside) >= 20
    # An answer that was cut off has not dropped the rest.
    lines = pooled([(range(20), 20), (range(1, 11), 90)])
    assert not [line for line in lines if line["why"] == ["dropped"]]


def test_a_picture_shown_without_permission_stops_the_pool():
    with pytest.raises(SystemExit, match="may not see"):
        pooled([(range(20), 20)], visible=range(19))


def test_the_judge_does_not_learn_how_a_picture_was_found(tmp_path):
    lines = pooled([(range(40), 40), (range(39, 19, -1), 20)], depth=20)
    places = [line["picture"] for line in lines]
    assert places != sorted(places)
    judging = pilot.Judging(lines, tmp_path / "grades.jsonl")
    assert judging.next() == {
        "query": "red car",
        "pictures": list(range(len(lines))),
        "left": len(lines),
        "all": len(lines),
    }


def test_judging_can_stop_and_go_on(tmp_path):
    lines, file = pooled([(range(5), 5)]), tmp_path / "grades.jsonl"
    judging = pilot.Judging(lines, file)
    judging.grade(0, 3, False)
    judging.grade(1, 0, True)
    judging.grade(0, 1, False)
    with pytest.raises(ValueError, match="No such grade"):
        judging.grade(2, 3, True)

    again = pilot.Judging(lines, file)
    assert again.next()["pictures"] == list(range(2, len(lines)))
    (grades,) = pilot.read_grades(file).values()
    assert {p: (g["grade"], g["contradicts"]) for p, g in grades.items()} == {
        lines[0]["picture"]: (1, False),
        lines[1]["picture"]: (0, True),
    }


def test_the_judging_page_needs_the_word_in_its_address(tmp_path):
    judging = pilot.Judging(pooled([(range(5), 5)]), tmp_path / "grades.jsonl")
    server, address = pilot.page(judging, {}, 0)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        grade = {"number": 0, "grade": 2, "contradicts": False}
        guess = address.rsplit("/", 2)[0] + "/guess/"
        for name in ("", "next", "small/0"):
            assert requests.get(guess + name, timeout=10).status_code == 404
        assert requests.post(guess + "grade", json=grade, timeout=10).status_code == 404
        assert not any(judging.grades.values())
        assert requests.get(address + "next", timeout=10).json()["query"] == "red car"
        assert requests.post(address + "grade", json=grade, timeout=10).ok
        assert any(judging.grades.values())
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


# --- Reporting ---------------------------------------------------------------


def test_the_report(tmp_path, monkeypatch, capsys):
    queries = [
        {"id": f"q{n}", "query": f"private {n}", "family": f"q{n}"}
        | {"category": "thing", "grades": {"1": 2, "2": 2}, "complete": True}
        for n in range(4)
    ]
    shared = {"phase": "unseen", "clients": 1, "writes": 0, "limit": 0, "trial": 0}
    shared |= {"status": 200, "server": None, "bytes": 1000, "actor": "link"}
    answers = [{"run": {"seed": 1}, "server": None}, {"actor": "link", "visible": [1]}]
    for query in queries:
        for arm, ids, ms in (("head", [3, 1], 200.0), ("both", [1], 50.0)):
            line = {"arm": arm, "query": query["id"], "ids": ids, "ms": ms}
            if arm == "head" or query is not queries[0]:
                line["server"] = {"why": ["sc", "t"][-len(ids) :]}
            answers.append({**shared, **line, "size": len(ids)})
    files = [
        str(write_lines(tmp_path / "queries.jsonl", queries)),
        str(write_lines(tmp_path / "answers.jsonl", answers)),
    ]

    def said_with(*options):
        monkeypatch.setattr(sys, "argv", ["report.py", *files, *options])
        report.main()
        return capsys.readouterr().out

    said = said_with()

    # The link does not show picture 3, nor does it owe picture 2.
    assert "without permission: 4." in said
    lost = 1 - 1 / math.log2(3)
    assert f"{lost:+.4f} [{lost:+.4f}, {lost:+.4f}] | 4 / 0" in said
    assert "0.25 [0.25, 0.25]" in said
    assert "private" not in said

    said = said_with("--base", "both", "--why", "head")
    assert "Most lost by head: q0 -0.37" in said
    assert "private" not in said
    assert "| thing | link | tags | 4 | 0 | 4 | 0 |" in said
    assert "| thing | link | sbert | 0 | 4 | 0 | 0 |" in said
    assert "q0 “private 0” -0.37" in said_with("--base", "both", "--texts")
