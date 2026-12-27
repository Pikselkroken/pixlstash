"""Prompt match: the method, the finder, the task, and where the verdict is served."""

import tempfile
from types import SimpleNamespace
import zlib

import numpy as np
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlmodel import Session, delete, select, text, update

from pixlstash.database import _compute_picture_metadata_hash
from pixlstash.db_models import Picture, PictureLikenessQueue
from pixlstash.scoring.prompt_match import (
    DISTRACTOR_PROMPTS,
    PROMPT_MATCH_FAILED,
    PROMPT_MATCH_THRESHOLD,
    clean_prompt,
    looks_like_prompt,
    prompt_match_score,
)
from pixlstash.server import Server
from pixlstash.tasks.image_embedding_task import ImageEmbeddingTask
from pixlstash.tasks.missing_prompt_match_finder import MissingPromptMatchFinder
from pixlstash.tasks.prompt_match_task import PromptMatchTask
from pixlstash.tasks.task_type import TaskType

DIM = 16
FOX = np.eye(DIM, dtype=np.float32)[0]


# ── the method ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "prompt, expected",
    [
        ("(a red fox:1.2), snow", "a red fox, snow"),
        ("((red hair)), [blue eyes:0.8], (x:.5)", "red hair, blue eyes, x"),
        ("a castle <lora:detail_tweaker:0.6>, night", "a castle, night"),
        ("embedding:easynegative, embedding:foo:1.2 sunset", "sunset"),
        ("a cat BREAK sitting AND a dog", "a cat, sitting, a dog"),
        # Lower-case "and" is a word, a trigger word is a word.
        ("cats and dogs, zxc_style", "cats and dogs, zxc_style"),
        ("artist \\(style\\)", "artist style"),
        ("<lora:only:1>", ""),
        ("", ""),
        (None, ""),
    ],
)
def test_clean_prompt_keeps_the_words_and_drops_the_steering(prompt, expected):
    assert clean_prompt(prompt) == expected


def _unit(vector):
    return vector / np.linalg.norm(vector)


def test_score_is_the_share_of_distractors_the_prompt_beats():
    bank = np.eye(4, DIM, k=1, dtype=np.float32)  # four texts, none along FOX
    assert prompt_match_score(FOX, FOX, bank) == 1.0
    # Image along the first distractor: the prompt beats the other three.
    image = _unit(FOX * 0.1 + bank[0])
    assert prompt_match_score(image, FOX, bank) == 0.75
    # Unrelated image: every distractor is as close as the prompt (0), ties half.
    assert prompt_match_score(np.eye(DIM)[10], FOX, bank) == 0.5
    # Unnormalised inputs, as stored, give the same answer: a long prompt
    # vector must not beat distractors on length alone.
    assert prompt_match_score(image * 3, FOX * 5, bank * 0.2) == 0.75
    assert prompt_match_score(image, FOX * 0.2, bank * 5) == 0.75


@pytest.mark.parametrize(
    "image, prompt",
    [
        (np.zeros(DIM, dtype=np.float32), FOX),
        (FOX, np.zeros(DIM, dtype=np.float32)),
        (np.full(DIM, np.nan, dtype=np.float32), FOX),
        (FOX, np.full(DIM, np.inf, dtype=np.float32)),
    ],
)
def test_a_broken_embedding_fails_rather_than_scoring_low(image, prompt):
    bank = np.eye(4, DIM, k=1, dtype=np.float32)
    assert prompt_match_score(image, prompt, bank) == PROMPT_MATCH_FAILED


def test_verdict_has_three_states():
    assert looks_like_prompt(None) is None
    assert looks_like_prompt(PROMPT_MATCH_FAILED) is None
    assert looks_like_prompt(PROMPT_MATCH_THRESHOLD) is True
    assert looks_like_prompt(PROMPT_MATCH_THRESHOLD - 0.01) is False
    assert looks_like_prompt(1.0) is True
    assert looks_like_prompt(0.0) is False


# ── the server: finder, task, metadata ───────────────────────────────────────


class FakeClip:
    """CLIP text side: the fox prompts map to FOX, anything else to noise."""

    def __init__(self):
        self.calls: list[list[str]] = []

    def encode_texts(self, texts):
        self.calls.append(list(texts))
        rows = []
        for text_ in texts:
            if text_ in ("masterpiece, a red fox in snow", "a red fox in snow"):
                rows.append(FOX)
            else:
                rng = np.random.default_rng(zlib.crc32(text_.encode()))
                rows.append(_unit(rng.normal(size=DIM)).astype(np.float32))
        return np.stack(rows)


@pytest.fixture(scope="module")
def server():
    with tempfile.TemporaryDirectory() as temp_dir:
        with Server(f"{temp_dir}/server-config.json") as srv:
            # The real sweeps would score (or re-embed) these file-less rows
            # under the test.
            srv.vault._work_planner.detach_finders(
                [TaskType.PROMPT_MATCH, TaskType.IMAGE_EMBEDDING]
            )
            yield srv


@pytest.fixture(scope="module")
def client(server):
    client = TestClient(server.api)
    response = client.post(
        "/login", json={"username": "testuser", "password": "testpassword"}
    )
    assert response.status_code == 200, response.text
    return client


@pytest.fixture
def pictures(server, monkeypatch):
    monkeypatch.setattr(PromptMatchTask, "_bank", None)
    monkeypatch.setattr(PromptMatchTask, "_text_cache", {})
    fox = FOX.tobytes()
    rows = {
        "fox": dict(
            comfyui_positive_prompt=(
                "masterpiece, (a red fox in snow:1.2), <lora:fox_v2:0.8>"
            ),
            image_embedding=fox,
        ),
        "off": dict(
            comfyui_positive_prompt="a red fox in snow",
            image_embedding=(-FOX).tobytes(),
        ),
        "syntax_only": dict(
            comfyui_positive_prompt="<lora:only:1>", image_embedding=fox
        ),
        "no_prompt": dict(image_embedding=fox),
        "no_embedding": dict(comfyui_positive_prompt="a red fox in snow"),
        "deleted": dict(
            comfyui_positive_prompt="a red fox in snow",
            image_embedding=fox,
            deleted=True,
        ),
        "scored": dict(
            comfyui_positive_prompt="a red fox in snow",
            image_embedding=fox,
            prompt_match=0.5,
        ),
    }

    def create(session: Session):
        made = {name: Picture(**values) for name, values in rows.items()}
        session.add_all(made.values())
        session.commit()
        return {name: pic.id for name, pic in made.items()}

    ids = server.vault.db.run_task(create)
    yield ids

    def remove(session: Session):
        session.exec(delete(Picture).where(Picture.id.in_(ids.values())))
        session.commit()

    server.vault.db.run_task(remove)


def _candidates(server, ids):
    finder = MissingPromptMatchFinder(server.vault.db, engine_getter=lambda: None)
    found = server.vault.db.run_immediate_read_task(finder._fetch_candidates, 1000)
    return {pic.id for pic in found} & set(ids.values())


def _scores(server, ids):
    def fetch(session: Session):
        return {
            pic.id: pic.prompt_match
            for pic in session.exec(
                select(Picture).where(Picture.id.in_(ids.values()))
            ).all()
        }

    stored = server.vault.db.run_immediate_read_task(fetch)
    return {name: stored[pid] for name, pid in ids.items()}


def test_finder_picks_unscored_pictures_with_a_prompt_and_an_embedding(
    server, pictures
):
    assert _candidates(server, pictures) == {
        pictures["fox"],
        pictures["off"],
        pictures["syntax_only"],
    }


def test_the_finder_probe_reads_the_partial_index(server):
    def plan(session: Session):
        compiled = MissingPromptMatchFinder.candidate_query(10).compile(
            session.get_bind(), compile_kwargs={"literal_binds": True}
        )
        return session.exec(text(f"EXPLAIN QUERY PLAN {compiled}")).all()

    details = " ".join(
        str(row[-1]) for row in server.vault.db.run_immediate_read_task(plan)
    )
    assert "ix_picture_prompt_match_missing" in details, details
    assert "TEMP B-TREE" not in details, details


def test_task_scores_the_batch_and_the_metadata_serves_the_verdict(
    server, client, pictures
):
    clip = FakeClip()
    due = [Picture(id=pictures[name]) for name in ("fox", "off", "syntax_only")]
    result = PromptMatchTask(server.vault.db, clip, due)._run_task()

    assert result["changed_count"] == 3
    scores = _scores(server, pictures)
    assert scores["fox"] == 1.0
    assert scores["off"] == 0.0
    assert scores["syntax_only"] == PROMPT_MATCH_FAILED
    assert scores["no_prompt"] is None
    assert scores["scored"] == 0.5
    assert _candidates(server, pictures) == set()
    # The bank once, then the distinct cleaned prompts once.
    assert clip.calls == [
        list(DISTRACTOR_PROMPTS),
        ["a red fox in snow", "masterpiece, a red fox in snow"],
    ]

    def verdict(name):
        response = client.get(f"/pictures/{pictures[name]}/metadata")
        assert response.status_code == 200, response.text
        body = response.json()
        return body["prompt_match"], body["looks_like_prompt"]

    assert verdict("fox") == (1.0, True)
    assert verdict("off") == (0.0, False)
    assert verdict("syntax_only") == (PROMPT_MATCH_FAILED, None)
    assert verdict("no_prompt") == (None, None)


def test_an_encoder_failure_stores_nothing_and_defers_the_batch(server, pictures):
    """CLIP failing may pass (out of memory): no -1, and no batch every cycle."""

    class BrokenClip(FakeClip):
        def encode_texts(self, texts):
            return None

    due = [Picture(id=pictures[name]) for name in ("fox", "off")]
    task = PromptMatchTask(server.vault.db, BrokenClip(), due)
    with pytest.raises(RuntimeError, match="distractor bank"):
        task._run_task()
    assert _scores(server, pictures)["fox"] is None

    finder = MissingPromptMatchFinder(server.vault.db, engine_getter=lambda: None)
    finder.on_task_complete(task, RuntimeError("CLIP could not encode"))
    found = server.vault.db.run_immediate_read_task(finder._fetch_candidates, 1000)
    assert {pic.id for pic in found} & set(pictures.values()) == {
        pictures["syntax_only"]
    }


def test_a_failed_batch_is_deferred_before_its_claims_are_released(server, pictures):
    # The planner can run find_task the instant a claim is let go, on another
    # thread, so an id released before its deferral is handed straight back.
    finder = MissingPromptMatchFinder(server.vault.db, engine_getter=lambda: None)
    task = SimpleNamespace(params={"picture_ids": [pictures["fox"]]})
    eligible_at_release = []

    class Claims(set):
        def discard(self, picture_id):
            super().discard(picture_id)
            found = server.vault.db.run_immediate_read_task(
                finder._fetch_candidates, 1000
            )
            eligible_at_release.append(picture_id in {pic.id for pic in found})

    assert pictures["fox"] in _candidates(server, pictures)
    finder._claimed_picture_ids = Claims({pictures["fox"]})
    finder.on_task_complete(task, RuntimeError("CLIP could not encode"))

    assert eligible_at_release == [False]


def test_cached_prompts_are_not_encoded_again(server, pictures):
    clip = FakeClip()
    PromptMatchTask(server.vault.db, clip, [Picture(id=pictures["fox"])])._run_task()
    PromptMatchTask(server.vault.db, clip, [Picture(id=pictures["fox"])])._run_task()
    assert clip.calls == [list(DISTRACTOR_PROMPTS), ["masterpiece, a red fox in snow"]]


def test_a_new_image_embedding_queues_the_picture_again(server, pictures):
    server.vault.db.run_task(
        ImageEmbeddingTask._save_results,
        [(pictures["scored"], FOX.tobytes(), None, None)],
    )
    assert _scores(server, pictures)["scored"] is None
    assert pictures["scored"] in _candidates(server, pictures)


def test_embeddings_are_written_as_one_batch(server, pictures):
    """Wrong if a picture deleted while it was embedded is reported as embedded,
    if a batch without a score wipes the scores, or if an embedding can be
    stored without the picture being queued for likeness."""
    scored, fox = pictures["scored"], pictures["fox"]
    gone = max(pictures.values()) + 1000
    new = (-FOX).tobytes()

    def save(session: Session):
        session.execute(
            update(Picture)
            .where(Picture.id.in_([scored, fox]))
            .values(aesthetic_score=5, perceptual_hash="old")
        )
        session.commit()
        commits = []
        event.listen(session, "after_commit", lambda _session: commits.append(1))
        updated = ImageEmbeddingTask._save_results(
            session,
            [
                (scored, new, None, "aa"),
                (gone, new, 1.0, "bb"),
                (fox, None, -1.0, None),
            ],
        )
        # Read here, on the writer thread, before a likeness pass takes the rows.
        queued = session.exec(select(PictureLikenessQueue.picture_id)).all()
        rows = {
            pic.id: (
                pic.image_embedding,
                pic.prompt_match,
                pic.aesthetic_score,
                pic.perceptual_hash,
                pic.metadata_hash == _compute_picture_metadata_hash(session, pic.id),
            )
            for pic in session.exec(
                select(Picture).where(Picture.id.in_([scored, fox, gone]))
            )
        }
        return updated, len(commits), {scored, fox, gone} & set(queued), rows

    updated, commits, queued, rows = server.vault.db.run_task(save)

    assert updated == [scored, fox]
    assert rows == {
        scored: (new, None, 5.0, "aa", True),
        fox: (None, None, -1.0, None, True),
    }
    assert queued == {scored, fox}
    assert commits == 1


def test_a_score_for_replaced_inputs_is_not_stored(server, pictures):
    """Inputs replaced while being scored: the reset must survive the old score."""

    def new_prompt(session: Session):
        # What ComfyuiExtractionTask writes for a changed prompt.
        pic = session.get(Picture, pictures["off"])
        pic.comfyui_positive_prompt = "a blue whale"
        pic.prompt_match = None
        session.commit()

    class RacingClip(FakeClip):
        def encode_texts(self, texts):
            if texts != list(DISTRACTOR_PROMPTS):
                server.vault.db.run_task(
                    ImageEmbeddingTask._save_results,
                    [(pictures["fox"], (-FOX).tobytes(), None, None)],
                )
                server.vault.db.run_task(new_prompt)
            return super().encode_texts(texts)

    due = [Picture(id=pictures[name]) for name in ("fox", "off", "syntax_only")]
    result = PromptMatchTask(server.vault.db, RacingClip(), due)._run_task()

    scores = _scores(server, pictures)
    assert scores["fox"] is None
    assert scores["off"] is None
    assert scores["syntax_only"] == PROMPT_MATCH_FAILED
    assert result["changed_count"] == 1
    assert {pictures["fox"], pictures["off"]} <= _candidates(server, pictures)
