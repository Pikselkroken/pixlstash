"""Rankings that PixlStash does not ship, to compare the shipped one with.

They run inside the evaluation server only. Nothing in ``pixlstash`` imports
them.
"""

import hashlib
import importlib.util
import re
import sqlite3
import sys
import threading
from collections.abc import Callable
from dataclasses import replace
from functools import lru_cache, partial
from pathlib import Path
from types import ModuleType, SimpleNamespace

import numpy as np
from arms import FAST, Arm, Ranked, app_arms
from sqlalchemy import or_, select
from sqlalchemy.orm import load_only, selectinload
from sqlmodel import Session

from pixlstash.db_models import Picture
from pixlstash.db_models.tag import Tag, is_description_sentinel, is_tag_sentinel
from pixlstash.search.counts import (
    NUMBER_WORDS,
    counted_thing,
    label_counts,
    noun_of,
)
from pixlstash.search.engine import SearchRequest
from pixlstash.search.engine import rank as app_rank
from pixlstash.search.settings import SearchSettings
from pixlstash.search.tag_rows import json_values
from pixlstash.search.tag_scorer import TagEvidence
from pixlstash.search.tag_terms import words

COUNTS = range(1, 21)

RERANKED = 10
DOCUMENT_TOKENS = 64
DOCUMENT_TAGS = 12
MODEL_SHARE = 0.35
# The most a picture can score: all tags, both embeddings and a text.
FULL_SCORE = 1.60
# The int8 graphs, and the SHA-256 of the files they were compared with.
MODELS = {
    "minilm": {
        "runtimen/tokenizer.json": "d241a60d5e8f04cc1b2b3e9ef7a4921b27bf526d9f6050ab90f9267a1f9e5c66",
        "runtimen/vnni.onnx": "3573b6b9593cb2f75987a31815d409ca3dd8808629118fd20451bb1a5d90cec7",
    },
    "ettin": {
        "challenger/tokenizer.json": "28c5e078e4c52aa37cf0e6de1a212878f3dbd58dd1c70466298efe0b6b86db35",
        "challenger/onnx/model_qint8_avx512_vnni.onnx": "b485f6bf9da93544a6caee44c3170d12db4d5aa35350ea21d1dfd4a8281ed903",
    },
}


def comparators(trial_files: Path | None, models: Path | None) -> dict[str, Arm]:
    """Return the arms that can run here.

    Args:
        trial_files: Folder with the scorers of the trials, or None.
        models: Folder of the reranker models, or None.
    """
    settings = SearchSettings(**FAST)
    arms = {"veto": Arm(settings, veto)}
    if trial_files:
        arms |= trials(trial_files)
    if models:
        arms |= {
            f"rerank-{name}": Arm(settings, Reranker(models, name).rank)
            for name in MODELS
        }
    return arms


# --- Dropping pictures with another count ---------------------------------


@lru_cache(maxsize=65_536)
def _counts(tag: str, noun: str) -> frozenset[int]:
    return frozenset(n for n in COUNTS if label_counts(words(tag), f"{n}{noun}"))


def veto(session: Session, request: SearchRequest) -> Ranked:
    """Rank, then drop the pictures whose tags give only another number.

    "2 dogs" drops a picture tagged "3dogs". The app keeps it, because tags may
    count only some of the dogs.
    """
    ids, scores = app_rank(session, request)
    thing = counted_thing(request.query)
    if not thing or not len(ids):
        return ids, scores
    stated: dict[int, set[int]] = {}
    for picture_id, tag in session.execute(
        select(Tag.picture_id, Tag.tag).where(
            Tag.picture_id.in_(json_values(ids.tolist())),
            or_(Tag.tag.op("GLOB")("*[0-9]*"), *map(Tag.tag.contains, NUMBER_WORDS)),
        )
    ):
        stated.setdefault(picture_id, set()).update(_counts(tag, noun_of(thing)))
    wanted = int(re.match(r"\d+", thing)[0])
    keep = [not (said := stated.get(i)) or wanted in said for i in ids.tolist()]
    return ids[keep], scores[keep]


# --- Tag scorers of the trials ----------------------------------------------

# The files that run, and the SHA-256 of the ones the trials used.
TRIAL_FILES = {
    "oldkit/upload/tagmatch.py": "300e935f3eb1d4cb4ca09a1b2b8faf610bb0fc0d9463ee999d601c4694eee57c",
    "oldkit/revised/tagmatch.py": "9b8356dcd8479421043d9eb7f5f5ee4c32a472524791e313a11ad35d0215704c",
    "neon/thresholds.py": "970bd0b3740bf1954785fef23e356798ac1c2f446d161a550033bdceeb73ccce",
}
# What ``thresholds.py`` calls the first scorer with a bonus for whole labels and
# for neighbours, and that with other limits.
LIMITS = {"bonuses": "phrase", "wide": "wide", "stepped": "stepBinary"}


def trials(folder: Path) -> dict[str, Arm]:
    """Return an arm for each tag scorer this search came from, unmodified.

    Only the tag score is theirs.
    """
    for path, expected in TRIAL_FILES.items():
        if hashlib.sha256((folder / path).read_bytes()).hexdigest() != expected:
            raise RuntimeError(f"{path} is another file than the one compared")
    # The files find each other by name. Of ``bench`` they only need the path of
    # the first scorer; the rest of it reads public captions.
    first, later, limits = (folder / path for path in TRIAL_FILES)
    bench = sys.modules["bench"] = ModuleType("bench")
    bench.baseline = SimpleNamespace(CLAUDE_SOURCE=first)
    bench.natural = bench.relevance = bench.combined_accuracy = None
    sys.path.insert(0, str(later.parent))
    first, later, limits = (
        _load(*named)
        for named in (("first", first), ("tagmatch", later), ("limits", limits))
    )
    scorers = {
        "original": lambda copy, query: first.tag_scores(copy.tags, query),
        "original-35": lambda copy, query: first.tag_scores(copy.tags, query, 0.35),
        "strict": lambda copy, query: later.tag_evidence(copy.tags, query),
        "broad": lambda copy, query: later.tag_evidence(copy.tags, query, broad=True),
    }
    for arm, name in LIMITS.items():
        scorers[arm] = lambda copy, query, name=name: limits.variants(
            copy.tags, copy.once(limits.prepare), query
        )[0][name]
    fast, copies = SearchSettings(**FAST), Copies()
    arms = {
        name: Arm(fast, tags=partial(copies.score, scorer))
        for name, scorer in scorers.items()
    }
    # When it was tried first, it kept nothing in memory and had no index.
    for name in ("neither", "cache", "index"):
        settings = app_arms()[name].settings
        arms[f"original-{name}"] = replace(arms["original"], settings=settings)
    return arms


def _load(name: str, file: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, file)
    module = sys.modules[name] = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Copies:
    """Runs a scorer that knows nothing about permissions.

    It gets a copy that holds just the tags of the pictures a request may see,
    with these pictures as 1, 2, 3... A copy is made once per set of pictures:
    tags that change later are not in it.
    """

    KEPT = 8

    def __init__(self) -> None:
        self._copies: dict[bytes, _Copy] = {}
        self._lock = threading.Lock()

    def score(
        self, scorer: Callable, session: Session, ids: np.ndarray, query: str
    ) -> TagEvidence:
        """Return what ``scorer(copy, query)`` says, by place in ``ids``.

        It gives a score by picture, or an object with such ``scores`` and the
        pictures that are ``denied``.
        """
        with self._lock:
            found = scorer(self.of(session, ids), query)
        denied = np.zeros(len(ids), dtype=bool)
        if not isinstance(found, dict):
            denied[[picture - 1 for picture in found.denied]] = True
            found = found.scores
        score = np.zeros(len(ids))
        score[[picture - 1 for picture in found]] = list(found.values())
        return TagEvidence(score, denied=denied)

    def of(self, session: Session, ids: np.ndarray) -> "_Copy":
        """Return the copy with the tags of these pictures."""
        key = ids.tobytes()
        if key not in self._copies:
            if len(self._copies) >= self.KEPT:
                del self._copies[next(iter(self._copies))]
            self._copies[key] = _Copy(session, ids)
        return self._copies[key]


class _Copy:
    """The tags of some pictures in a database of their own."""

    def __init__(self, session: Session, ids: np.ndarray) -> None:
        self.tags = sqlite3.connect(":memory:", check_same_thread=False)
        self.tags.execute("CREATE TABLE picture (id INTEGER PRIMARY KEY)")
        self.tags.execute("CREATE TABLE tag (picture_id INTEGER, tag TEXT)")
        place = {picture_id: n for n, picture_id in enumerate(ids.tolist(), start=1)}
        self.tags.executemany(
            "INSERT INTO picture VALUES (?)", ((n,) for n in place.values())
        )
        self.tags.executemany(
            "INSERT INTO tag VALUES (?, ?)",
            (
                (place[picture_id], tag)
                for picture_id, tag in session.execute(select(Tag.picture_id, Tag.tag))
                if picture_id in place and not is_tag_sentinel(tag)
            ),
        )
        # The indexes of the app's own table.
        self.tags.execute("CREATE INDEX by_tag ON tag (tag, picture_id)")
        self.tags.execute("CREATE INDEX by_picture ON tag (picture_id)")
        self.tags.commit()
        self.once = lru_cache(lambda prepare: prepare(self.tags))


# --- A cross-encoder over the first results ---------------------------------


class Reranker:
    """Puts the first ten results in the order a small int8 model prefers.

    It reads the names, the description and the tags of a picture, never its
    prompt. A picture without any of these keeps its place, and all scores stay
    as they are.
    """

    def __init__(self, folder: Path, name: str) -> None:
        import onnxruntime
        from safetensors.numpy import load_file
        from tokenizers import Tokenizer

        for path, expected in MODELS[name].items():
            actual = hashlib.sha256((folder / path).read_bytes()).hexdigest()
            if actual != expected:
                raise RuntimeError(f"{path} is another file than the one compared")
        tokenizer, graph = (folder / path for path in MODELS[name])
        self._tokenizer = Tokenizer.from_file(str(tokenizer))
        self._tokenizer.enable_padding(
            pad_id=self._tokenizer.token_to_id("[PAD]"), pad_token="[PAD]"
        )
        options = onnxruntime.SessionOptions()
        options.intra_op_num_threads = 4
        options.inter_op_num_threads = 1
        options.add_session_config_entry("session.intra_op.allow_spinning", "0")
        self._session = onnxruntime.InferenceSession(
            str(graph), options, providers=["CPUExecutionProvider"]
        )
        self._inputs = [entry.name for entry in self._session.get_inputs()]
        # The Ettin graph ends before the layers that make a score.
        self._head = name == "ettin" and [
            load_file(tokenizer.parent / layer / "model.safetensors")
            for layer in ("2_Dense", "3_LayerNorm", "4_Dense")
        ]
        self._lock = threading.Lock()

    def rank(self, session: Session, request: SearchRequest) -> Ranked:
        """Rank as the app does and reorder the first results."""
        ids, scores = app_rank(session, request)
        text = request.query.text
        if len(text.split()) < 2 or len(ids) < 2:
            return ids, scores
        documents = self._documents(session, ids[:RERANKED].tolist())
        places = np.array([n for n, document in enumerate(documents) if document])
        if len(places) < 2:
            return ids, scores
        order = reordered(
            scores, places, self.logits(text, [documents[n] for n in places])
        )
        return ids[order], scores[order]

    def logits(self, query: str, documents: list[str]) -> np.ndarray:
        """Return how well each document answers the query."""
        with self._lock:
            self._tokenizer.no_truncation()
            length = len(self._tokenizer.encode(query, "").ids) + DOCUMENT_TOKENS
            self._tokenizer.enable_truncation(length, strategy="only_second")
            tokens = self._tokenizer.encode_batch([(query, d) for d in documents])
            fields = {"input_ids": "ids", "token_type_ids": "type_ids"}
            output = self._session.run(
                None,
                {
                    name: np.array(
                        [getattr(t, fields.get(name, name)) for t in tokens],
                        dtype=np.int64,
                    )
                    for name in self._inputs
                },
            )[0]
        logits = self._score(output[:, 0]) if self._head else output[:, 0]
        if logits.shape != (len(documents),) or not np.isfinite(logits).all():
            raise ValueError(f"The reranker gave no usable scores: {logits!r}")
        return logits

    def _score(self, states: np.ndarray) -> np.ndarray:
        from scipy.special import ndtr

        dense, norm, last = self._head
        states = states @ dense["linear.weight"].T
        states = states * ndtr(states)
        states = states - states.mean(axis=1, keepdims=True)
        states /= np.sqrt(states.var(axis=1, keepdims=True) + 1e-5)
        states = states * norm["norm.weight"] + norm["norm.bias"]
        return (states @ last["linear.weight"].T + last["linear.bias"])[:, 0]

    @staticmethod
    def _documents(session: Session, ids: list[int]) -> list[str]:
        """Return what each picture says about itself, without its prompt."""
        pictures = session.execute(
            select(Picture)
            .where(Picture.id.in_(ids))
            .options(
                load_only(Picture.id, Picture.description),
                selectinload(Picture.tags),
                selectinload(Picture.characters),
            )
        ).scalars()
        documents = {}
        for picture in pictures:
            tags = sorted(t.tag for t in picture.tags if not is_tag_sentinel(t.tag))
            description = picture.description
            parts = [
                *(character.name for character in picture.characters),
                None if is_description_sentinel(description) else description,
                *(tag.replace("_", " ") for tag in tags[:DOCUMENT_TAGS]),
                *(character.description for character in picture.characters),
            ]
            cleaned = (" ".join((part or "").lower().split()) for part in parts)
            documents[picture.id] = ". ".join(
                dict.fromkeys(filter(None, (part.strip(" .") for part in cleaned)))
            )
        return [documents.get(picture_id, "") for picture_id in ids]


def reordered(scores: np.ndarray, places: np.ndarray, logits: np.ndarray) -> np.ndarray:
    """Return the new order of all results, given the logits of some ``places``."""
    order = np.arange(len(scores))
    blended = (1 - MODEL_SHARE) * scores[places] / FULL_SCORE
    blended += MODEL_SHARE / (1 + np.exp(-logits.astype(float)))
    order[places] = places[np.argsort(-blended, kind="stable")]
    return order
