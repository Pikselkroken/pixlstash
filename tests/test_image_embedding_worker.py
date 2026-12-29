import errno
import hashlib
import io
import json
import logging
import os
import pickle
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import cv2
import numpy as np
import PIL
import pillow_heif
import pytest
from huggingface_hub.errors import LocalEntryNotFoundError
from PIL import Image as PILImage

from sqlmodel import Session, text

from pixlstash import app
from pixlstash.database import _EngineRWLock
from pixlstash.db_models import Picture
from pixlstash.native import libpixlstash
from pixlstash.tagger_plugins.clip_service import (
    CLIP_MODEL_NAME,
    CLIP_ONNX_REPO,
    CLIP_ONNX_REVISION,
    CLIP_TEXTUAL_FILE,
    CLIP_TOKENIZER_FILE,
    CLIP_VISUAL_FILE,
    ClipService,
)
from pixlstash.task_runner import TaskCancelledError
from pixlstash.tasks.base_task import TaskStatus
from pixlstash.tasks import image_embedding_task as embedding_task_module
from pixlstash.tasks import missing_image_embedding_finder as embedding_finder_module
from pixlstash.tasks.image_embedding_task import (
    AestheticHead,
    EmbeddingBackendError,
    ImageEmbeddingTask,
)
from pixlstash.tasks.missing_image_embedding_finder import MissingImageEmbeddingFinder
from pixlstash.utils import crash_markers
from pixlstash.utils.crash_markers import CRASH_MARKER_DIR, CrashMarkers
from pixlstash.utils.image_processing import colour_check
from pixlstash.utils.image_processing.colour_check import needs_opaque_rgb
from pixlstash.utils.image_processing.transparency import opaque_rgb
from pixlstash.utils.image_processing.video_utils import VideoUtils
from pixlstash.utils.likeness.likeness_parameter_utils import LikenessParameterUtils
from pixlstash.utils.torch_checkpoint import CheckpointError, read_state_dict
from pixlstash.utils.unprocessable_image_registry import UnprocessableImageRegistry
from pixlstash.vault import Vault
from tests.cmyk_vectors import cmyk_profile
from tests.utils import serve_bytes

PICTURES_DIR = os.path.join(os.path.dirname(__file__), "..", "pictures")


def test_empty_embedding_blob_is_work_again_after_the_0112_reset(tmp_path):
    """A failed picture is stored as NULL and re-selected by ``fetch_work``.

    The empty-blob marker older releases wrote is no longer matched (the
    ``length()`` arm defeated the probe's partial index); migration 0112 resets
    those rows to NULL once, after which they are ordinary missing work.
    """
    # Copy real images so MissingFilePurgeTask doesn't delete these records
    shutil.copy(os.path.join(PICTURES_DIR, "Bad1.png"), tmp_path / "missing.jpg")
    shutil.copy(os.path.join(PICTURES_DIR, "Bad1.png"), tmp_path / "empty.jpg")
    shutil.copy(os.path.join(PICTURES_DIR, "Bad1.png"), tmp_path / "done.jpg")
    with Vault(image_root=str(tmp_path)) as vault:
        now = datetime.now(timezone.utc)

        def seed(session: Session):
            missing = Picture(
                file_path=str(tmp_path / "missing.jpg"),
                format="jpg",
                width=64,
                height=64,
                deleted=False,
                imported_at=now,
                image_embedding=None,
                aesthetic_score=3.0,
                created_at=now,
            )
            empty = Picture(
                file_path=str(tmp_path / "empty.jpg"),
                format="jpg",
                width=64,
                height=64,
                deleted=False,
                imported_at=now,
                image_embedding=np.array([], dtype=np.float32).tobytes(),
                aesthetic_score=3.0,
                created_at=now,
            )
            done = Picture(
                file_path=str(tmp_path / "done.jpg"),
                format="jpg",
                width=64,
                height=64,
                deleted=False,
                imported_at=now,
                image_embedding=np.ones(512, dtype=np.float32).tobytes(),
                aesthetic_score=3.0,
                created_at=now,
            )
            session.add(missing)
            session.add(empty)
            session.add(done)
            session.commit()
            return missing.id, empty.id

        missing_id, empty_id = vault.db.run_task(seed)

        def fetch(session: Session):
            work = ImageEmbeddingTask.fetch_work(session, aesthetic_disabled=True)
            remaining = ImageEmbeddingTask.count_remaining(
                session, aesthetic_disabled=True
            )
            return {row.id for row in work}, int(remaining or 0)

        assert vault.db.run_task(fetch) == ({missing_id}, 1)

        # The task itself now stores NULL for a failure, never an empty blob.
        task = ImageEmbeddingTask(database=vault.db, clip_workflow=None, batch=[])
        assert task._build_failure_updates({empty_id})[0][1] is None

        def reset(session: Session):  # the 0112 one-time NULL-reset
            session.execute(
                text(
                    "UPDATE picture SET image_embedding = NULL "
                    "WHERE image_embedding IS NOT NULL AND length(image_embedding) = 0"
                )
            )
            session.commit()

        vault.db.run_task(reset)
        assert vault.db.run_task(fetch) == ({missing_id, empty_id}, 2)


def test_fetch_work_includes_missing_aesthetic_when_embedding_exists(tmp_path):
    """Pictures with valid embeddings but missing aesthetic score should be selected."""
    # Create actual files so MissingFilePurgeTask doesn't delete these records
    shutil.copy(
        os.path.join(PICTURES_DIR, "Bad1.png"), tmp_path / "needs_aesthetic.jpg"
    )
    shutil.copy(os.path.join(PICTURES_DIR, "Bad1.png"), tmp_path / "complete.jpg")
    with Vault(image_root=str(tmp_path)) as vault:
        now = datetime.now(timezone.utc)

        def seed(session: Session):
            needs_aesthetic = Picture(
                file_path=str(tmp_path / "needs_aesthetic.jpg"),
                format="jpg",
                width=64,
                height=64,
                deleted=False,
                imported_at=now,
                image_embedding=np.ones(512, dtype=np.float32).tobytes(),
                aesthetic_score=None,
                created_at=now,
            )
            complete = Picture(
                file_path=str(tmp_path / "complete.jpg"),
                format="jpg",
                width=64,
                height=64,
                deleted=False,
                imported_at=now,
                image_embedding=np.ones(512, dtype=np.float32).tobytes(),
                aesthetic_score=2.5,
                created_at=now,
            )
            session.add(needs_aesthetic)
            session.add(complete)
            session.commit()

        vault.db.run_task(seed)

        work = vault.db.run_task(
            lambda session: ImageEmbeddingTask.fetch_work(
                session,
                aesthetic_disabled=False,
            )
        )
        remaining = int(
            vault.db.run_task(
                lambda session: ImageEmbeddingTask.count_remaining(
                    session,
                    aesthetic_disabled=False,
                )
            )
            or 0
        )

        assert len(work) == 1
        assert remaining == 1


class _RecordingWorkflow:
    """Records what the task hands the workflow; embeds nothing real."""

    def __init__(self):
        self.calls = []

    def is_ready(self):
        return True

    def ensure_ready(self):
        return None

    def encode_inputs(self, inputs):
        self.calls.append({"n": len(inputs), "inputs": np.array(inputs)})
        return np.ones((len(inputs), 4), dtype=np.float32)


def _python_dhash(image) -> str:
    """The perceptual hash the Python task stored, from the full frame."""
    small = image.convert("L").resize((9, 8), PILImage.Resampling.LANCZOS)
    pixels = np.asarray(small, dtype=np.int16)
    bits = (pixels[:, 1:] > pixels[:, :-1]).flatten()
    return f"{int(''.join('1' if bit else '0' for bit in bits), 2):016x}"


def test_the_preload_gives_each_picture_the_input_and_hash_python_gave(tmp_path):
    """Each picture carries its own CLIP input and perceptual hash, in batch
    order, equal to what the Python preprocessing made from it, and no
    decoded picture is held (#2748).

    Holding the originals beside their arrays kept 6.6 GB for a batch of 64
    large photos, three batches preloading at once. Wrong if a picture
    carries another's input or hash, or one Python would not have made.
    """
    from pixlstash.tagger_plugins.clip_service import preprocess_image

    rng = np.random.default_rng(2748)
    # Landscape, portrait, one smaller than CLIP's input, two thin strips,
    # and a run of small ones that the workers finish out of order.
    sizes = [(2400, 1600), (333, 1001), (100, 50), (1201, 77), (2000, 20)]
    sizes += [(32 + i, 24) for i in range(9)]
    names = [f"p{i}.png" for i in range(len(sizes))]
    for (w, h), name in zip(sizes, names):
        array = rng.integers(0, 256, (h, w, 3), dtype=np.uint8)
        PILImage.fromarray(array).save(tmp_path / name)
    with Vault(image_root=str(tmp_path)) as vault:
        task = ImageEmbeddingTask(
            database=vault.db,
            clip_workflow=_RecordingWorkflow(),
            batch=[(i + 1, name) for i, name in enumerate(names)],
        )
        task._preload_images_task()
        preloaded = task._preloaded_images

    assert [entry[0] for entry in preloaded] == list(range(1, len(names) + 1))
    for (_pid, name, clip_input, dhash), size in zip(preloaded, sizes):
        original = PILImage.open(tmp_path / name).convert("RGB")
        assert clip_input.shape == (3, 224, 224), f"{name} {size}"
        np.testing.assert_allclose(
            clip_input, preprocess_image(original), atol=1e-5, err_msg=name
        )
        assert dhash == _python_dhash(original), name


@pytest.mark.parametrize(
    "lookup_error",
    [
        None,
        LocalEntryNotFoundError("example: not cached"),
        # Any OSError is a miss, as for every other local-first load here.
        PermissionError("example: the cache is not readable"),
    ],
    ids=["cached", "not-cached", "unreadable"],
)
def test_clip_loads_the_pinned_export_from_the_cache_first(
    tmp_path, monkeypatch, lookup_error
):
    """CLIP reads its three files at the pinned revision, from the cache when
    they are there, and asks the hub only for a file that is not.

    A load by a branch name would change the vectors under a library that
    already stores them; ``test_clip_reproduces_the_vectors_libraries_already_store``
    holds the numbers, this holds the pin that keeps them.
    """
    import huggingface_hub

    asked = []

    def _download(repo_id, filename, *, revision=None, local_files_only=False):
        asked.append((repo_id, filename, revision, local_files_only))
        if local_files_only and lookup_error is not None:
            raise lookup_error
        # Never read: the tokenizer refuses it, which ends the load here.
        return str(tmp_path / "absent" / filename)

    monkeypatch.setattr(huggingface_hub, "hf_hub_download", _download)

    with pytest.raises(Exception):
        ClipService(device="cpu")._load()

    files = [CLIP_VISUAL_FILE, CLIP_TEXTUAL_FILE, CLIP_TOKENIZER_FILE]
    expected = []
    for name in files:
        expected.append((CLIP_ONNX_REPO, name, CLIP_ONNX_REVISION, True))
        if lookup_error is not None:
            expected.append((CLIP_ONNX_REPO, name, CLIP_ONNX_REVISION, False))
    assert asked == expected
    assert len(CLIP_ONNX_REVISION) == 40, "pinned to a commit, not a branch"


def test_an_animated_gif_preloads_three_frames_and_a_still_gif_one(tmp_path):
    """An animated GIF is averaged over the frames a video is (#1487)."""
    from PIL import Image as PILImage

    frames = [PILImage.new("RGB", (32, 24), c) for c in ("red", "green", "blue")]
    frames[0].save(
        tmp_path / "anim.gif", save_all=True, append_images=frames[1:], duration=100
    )
    frames[0].save(tmp_path / "still.gif")
    with Vault(image_root=str(tmp_path)) as vault:
        task = ImageEmbeddingTask(
            database=vault.db,
            clip_workflow=_RecordingWorkflow(),
            batch=[(1, "anim.gif"), (2, "still.gif")],
        )
        task._preload_images_task()

        assert [entry[0] for entry in task._preloaded_images] == [1, 1, 1, 2]


def test_a_photo_stored_on_its_side_is_embedded_and_hashed_upright(tmp_path):
    """Orientation 6 means "turn 90 degrees clockwise to show" (EXIF 2.3),
    which is Pillow's ROTATE_270. The oracle turns the decoded pixels by hand.
    """
    from pixlstash.tagger_plugins.clip_service import preprocess_image
    from pixlstash.utils.likeness.likeness_parameter_utils import (
        LikenessParameterUtils,
    )

    rng = np.random.default_rng(3589)
    stored = PILImage.fromarray(rng.integers(0, 256, (20, 40, 3), dtype=np.uint8))
    exif = PILImage.Exif()
    exif[0x0112] = 6
    stored.save(tmp_path / "side.jpg", exif=exif, quality=95)
    upright = (
        PILImage.open(tmp_path / "side.jpg")
        .convert("RGB")
        .transpose(PILImage.Transpose.ROTATE_270)
    )
    upright_hash = _python_dhash(upright)
    assert upright_hash != _python_dhash(
        upright.transpose(PILImage.Transpose.ROTATE_90)
    ), "the sideways frame must hash differently, or this test proves nothing"

    with Vault(image_root=str(tmp_path)) as vault:
        task = ImageEmbeddingTask(
            database=vault.db,
            clip_workflow=_RecordingWorkflow(),
            batch=[(1, "side.jpg")],
        )
        task._preload_images_task()
        ((_pid, _name, clip_input, dhash),) = task._preloaded_images

    np.testing.assert_allclose(clip_input, preprocess_image(upright), atol=1e-5)
    assert dhash == upright_hash
    assert (
        LikenessParameterUtils.compute_phash_from_file_static(
            str(tmp_path / "side.jpg"), "side.jpg"
        )
        == upright_hash
    )


def test_the_worker_encodes_the_preloaded_inputs_and_stores_their_hashes(
    tmp_path, monkeypatch
):
    """The GPU worker reads no file: it encodes the preloaded inputs as one
    batch, in order, and stores each picture's preloaded hash."""
    monkeypatch.setattr(ImageEmbeddingTask, "_aesthetic_disabled", True)
    first = np.full((3, 224, 224), 0.25, dtype=np.float32)
    second = np.full((3, 224, 224), -0.5, dtype=np.float32)
    with Vault(image_root=str(tmp_path)) as vault:
        a_id, b_id = _seed_unembedded(vault, ["a.png", "b.png"])
        workflow = _RecordingWorkflow()
        task = ImageEmbeddingTask(
            database=vault.db,
            clip_workflow=workflow,
            batch=[(a_id, "a.png"), (b_id, "b.png")],
        )

        task._process_preloaded(
            [
                (a_id, "a.png", first, "0123456789abcdef"),
                (b_id, "b.png", second, "00112233445566ff"),
            ]
        )
        hashes = vault.db.run_task(
            lambda session: [
                session.get(Picture, pid).perceptual_hash for pid in (a_id, b_id)
            ]
        )

    (call,) = workflow.calls
    assert np.array_equal(call["inputs"], np.stack([first, second]))
    assert hashes == ["0123456789abcdef", "00112233445566ff"]


class _ClipThatCannotLoad(_RecordingWorkflow):
    def is_ready(self):
        return False

    def ensure_ready(self):
        raise OSError("no CLIP checkpoint")

    def suggested_batch_size(self):
        return 8


def test_a_clip_that_cannot_load_pauses_embedding(monkeypatch, tmp_path):
    """Wrong if the failed load is reported as an empty batch: the finder then
    hands out the same pictures, and CLIP is loaded again, on every sweep."""
    PILImage.new("RGB", (32, 24), "blue").save(tmp_path / "a.png")
    monkeypatch.setattr(ImageEmbeddingTask, "_aesthetic_disabled", True)
    with Vault(image_root=str(tmp_path)) as vault:
        now = datetime.now(timezone.utc)

        def seed(session: Session):
            session.add(
                Picture(
                    file_path="a.png",
                    format="png",
                    width=32,
                    height=24,
                    imported_at=now,
                    created_at=now,
                )
            )
            session.commit()

        vault.db.run_task(seed)
        engine = SimpleNamespace(clip_embedding_workflow=_ClipThatCannotLoad())
        finder = MissingImageEmbeddingFinder(vault.db, engine_getter=lambda: engine)

        finder.on_task_complete(finder.find_task(), TaskCancelledError("preempted"))
        task = finder.find_task()
        assert task is not None, "a stop to make room on the GPU is no pause"
        with pytest.raises(RuntimeError) as failed:
            task.run()
        assert task.status == TaskStatus.FAILED
        finder.on_task_complete(task, failed.value)
        assert finder.find_task() is None

        # Wrong if the pause never ends: embedding would wait for a restart.
        later = time.monotonic() + embedding_finder_module.RETRY_AFTER_FAILURE_S + 1
        monkeypatch.setattr(
            embedding_finder_module, "time", SimpleNamespace(monotonic=lambda: later)
        )
        assert finder.find_task() is not None, "tried again once the pause ends"


def _seed_unembedded(vault, names) -> list[int]:
    now = datetime.now(timezone.utc)

    def seed(session: Session):
        pictures = [
            Picture(
                file_path=name,
                format="png",
                width=32,
                height=24,
                imported_at=now,
                created_at=now,
            )
            for name in names
        ]
        session.add_all(pictures)
        session.commit()
        return [picture.id for picture in pictures]

    return vault.db.run_task(seed)


def _run(task):
    """Run *task* as the runner does; the error it ended with, or None."""
    task._preload_images_task()
    try:
        task.run()
    except Exception as exc:
        return exc
    return None


def _is_red(clip_input) -> bool:
    """Whether a CLIP input's top-left pixel is pure red, after the normalising."""
    red, green, _blue = clip_input[:, 0, 0]
    return red > 1.9 and green < -1.7


class _ClipThatCannotTakeRed(_RecordingWorkflow):
    """Fails any batch with a red picture in it: a forward pass fails whole."""

    def suggested_batch_size(self):
        return 8

    def encode_inputs(self, inputs):
        super().encode_inputs(inputs)
        if any(_is_red(clip_input) for clip_input in inputs):
            return None
        return np.ones((len(inputs), 4), dtype=np.float32)


def test_one_picture_clip_cannot_embed_costs_only_that_picture(monkeypatch, tmp_path):
    """Wrong if one picture CLIP fails on pauses all embedding for ten
    minutes, after which the same batch, with it, comes back and fails again."""
    for name, colour in [("a.png", "blue"), ("b.png", "red"), ("c.png", "green")]:
        PILImage.new("RGB", (32, 24), colour).save(tmp_path / name)
    monkeypatch.setattr(ImageEmbeddingTask, "_aesthetic_disabled", True)
    with Vault(image_root=str(tmp_path)) as vault:
        a_id, b_id, c_id = _seed_unembedded(vault, ["a.png", "b.png", "c.png"])
        engine = SimpleNamespace(clip_embedding_workflow=_ClipThatCannotTakeRed())
        finder = MissingImageEmbeddingFinder(vault.db, engine_getter=lambda: engine)

        task = finder.find_task()
        error = _run(task)
        finder.on_task_complete(task, error)
        embeddings = vault.db.run_task(
            lambda session: {
                pid: session.get(Picture, pid).image_embedding
                for pid in (a_id, b_id, c_id)
            }
        )
        PILImage.new("RGB", (32, 24), "white").save(tmp_path / "d.png")
        (d_id,) = _seed_unembedded(vault, ["d.png"])
        again = finder.find_task()

    assert error is None, f"the batch failed: {error!r}"
    assert embeddings[a_id] is not None and embeddings[c_id] is not None
    assert embeddings[b_id] is None
    assert again is not None, "embedding paused for one picture"
    assert again.params["picture_ids"] == [d_id], "the failed picture came back"


@pytest.mark.parametrize("name, images", [("a.png", 1), ("a.gif", 3)])
def test_a_picture_clip_cannot_embed_alone_in_its_batch_is_set_aside(
    monkeypatch, tmp_path, name, images
):
    """Wrong if a picture alone in its batch, as an odd-sized one can be, is
    taken for a broken model: embedding pauses for ten minutes, and the same
    picture comes back and pauses it again every time the pause ends. The
    frames of one animation are one picture, not proof against the model."""
    frames = [PILImage.new("RGB", (32, 24), "red") for _ in range(images)]
    for index, frame in enumerate(frames):
        frame.putpixel((5, 5), (0, 0, index * 100))
    frames[0].save(tmp_path / name, save_all=True, append_images=frames[1:])
    monkeypatch.setattr(ImageEmbeddingTask, "_aesthetic_disabled", True)
    with Vault(image_root=str(tmp_path)) as vault:
        (a_id,) = _seed_unembedded(vault, [name])
        workflow = _ClipThatCannotTakeRed()
        engine = SimpleNamespace(clip_embedding_workflow=workflow)
        finder = MissingImageEmbeddingFinder(vault.db, engine_getter=lambda: engine)

        task = finder.find_task()
        assert task.params["picture_ids"] == [a_id]
        error = _run(task)
        finder.on_task_complete(task, error)
        embedding = vault.db.run_task(
            lambda session: session.get(Picture, a_id).image_embedding
        )
        PILImage.new("RGB", (32, 24), "blue").save(tmp_path / "b.png")
        (b_id,) = _seed_unembedded(vault, ["b.png"])
        again = finder.find_task()

    assert [call["n"] for call in workflow.calls][:1] == [images]
    assert error is None, f"the batch failed: {error!r}"
    assert embedding is None
    assert task.result["deferred"] == [a_id]
    assert again is not None, "embedding paused for one picture"
    assert again.params["picture_ids"] == [b_id], "the failed picture came back"


def test_a_batch_error_sets_the_batch_aside_and_a_full_gpu_does_neither(
    monkeypatch, tmp_path
):
    """Wrong if a short out-of-GPU-memory error, or an error that belongs to
    one batch, pauses all embedding: only CLIP embedding nothing does."""
    monkeypatch.setattr(ImageEmbeddingTask, "_aesthetic_disabled", True)
    for name, colour in (("a.png", "blue"), ("b.png", "green")):
        PILImage.new("RGB", (32, 24), colour).save(tmp_path / name)
    with Vault(image_root=str(tmp_path)) as vault:
        a_id, b_id = _seed_unembedded(vault, ["a.png", "b.png"])
        engine = SimpleNamespace(clip_embedding_workflow=_ClipThatCannotTakeRed())
        finder = MissingImageEmbeddingFinder(vault.db, engine_getter=lambda: engine)

        task = finder.find_task()
        assert task.params["picture_ids"] == [a_id, b_id]
        finder.on_task_complete(task, RuntimeError("CUDA out of memory"))
        task = finder.find_task()
        assert task is not None, "a GPU that was full for a moment is no pause"
        assert task.params["picture_ids"] == [a_id, b_id]

        finder.on_task_complete(task, ValueError("a bad batch"))
        assert finder.find_task() is None, "the failed batch is set aside"
        (c_id,) = _seed_unembedded(vault, ["c.png"])
        PILImage.new("RGB", (32, 24), "white").save(tmp_path / "c.png")
        task = finder.find_task()
        assert task is not None, "the error belonged to the batch, not to CLIP"
        assert task.params["picture_ids"] == [c_id]


def test_a_clip_that_fails_on_every_picture_alone_pauses_embedding(
    monkeypatch, tmp_path
):
    """Wrong if a model that loads but can embed nothing is taken for bad
    pictures: every picture would be tried, and set aside, one batch a sweep."""
    for name in ("a.png", "b.png"):
        PILImage.new("RGB", (32, 24), "red").save(tmp_path / name)
    monkeypatch.setattr(ImageEmbeddingTask, "_aesthetic_disabled", True)
    with Vault(image_root=str(tmp_path)) as vault:
        _seed_unembedded(vault, ["a.png", "b.png"])
        workflow = _ClipThatCannotTakeRed()
        engine = SimpleNamespace(clip_embedding_workflow=workflow)
        finder = MissingImageEmbeddingFinder(vault.db, engine_getter=lambda: engine)

        task = finder.find_task()
        error = _run(task)
        finder.on_task_complete(task, error)

        assert isinstance(error, EmbeddingBackendError), repr(error)
        assert [call["n"] for call in workflow.calls] == [2, 1, 1]
        assert finder.find_task() is None, "embedding did not pause"


class _OrtCudaOutOfMemory(RuntimeError):
    """What ONNX Runtime's CUDA provider raises when the card is full."""


class _ClipWithAFullGpu(_RecordingWorkflow):
    """Runs out of GPU memory on every batch, as a GPU another model fills."""

    def suggested_batch_size(self):
        return 8

    def encode_inputs(self, inputs):
        super().encode_inputs(inputs)
        raise _OrtCudaOutOfMemory(
            "[ONNXRuntimeError] : 1 : FAIL : CUDA failure 2: out of memory ; "
            "GPU=0 ; expr=cudaMalloc((void**)&p, size);"
        )


def test_a_full_gpu_neither_sets_pictures_aside_nor_pauses_embedding(
    monkeypatch, tmp_path
):
    """Wrong if a GPU that is full for a moment is taken for bad pictures or a
    broken model: the batch is tried one picture at a time, and then its
    pictures are set aside until a restart or all embedding pauses. The
    out-of-memory error must reach the task, which retries it, and the
    finder, which hands the same pictures out again."""
    for name in ("a.png", "b.png"):
        PILImage.new("RGB", (32, 24), "blue").save(tmp_path / name)
    monkeypatch.setattr(ImageEmbeddingTask, "_aesthetic_disabled", True)
    with Vault(image_root=str(tmp_path)) as vault:
        a_id, b_id = _seed_unembedded(vault, ["a.png", "b.png"])
        workflow = _ClipWithAFullGpu()
        engine = SimpleNamespace(clip_embedding_workflow=workflow)
        finder = MissingImageEmbeddingFinder(vault.db, engine_getter=lambda: engine)

        task = finder.find_task()
        error = _run(task)
        finder.on_task_complete(task, error)
        again = finder.find_task()

    assert isinstance(error, _OrtCudaOutOfMemory), repr(error)
    assert [call["n"] for call in workflow.calls] == [2] * task.VRAM_OOM_ATTEMPTS
    assert again is not None, "embedding paused for a full GPU"
    assert again.params["picture_ids"] == [a_id, b_id]


def test_a_scorer_download_past_its_cap_is_refused(monkeypatch, tmp_path):
    """Wrong if a body past the cap is saved for the next load to read."""
    path = tmp_path / "scorer.pth"
    monkeypatch.setattr(ImageEmbeddingTask, "AESTHETIC_MAX_BYTES", 1024)
    monkeypatch.setattr(ImageEmbeddingTask, "_aesthetic_model", None)
    monkeypatch.setattr(ImageEmbeddingTask, "_aesthetic_disabled", False)
    # The refused download starts the retry wait; undo it with the rest.
    monkeypatch.setattr(ImageEmbeddingTask, "_aesthetic_retry_at", 0.0)
    with serve_bytes(b"\0" * 4096, length=-1) as url:
        monkeypatch.setattr(
            ImageEmbeddingTask,
            "_aesthetic_config",
            classmethod(lambda cls: {"url": url, "path": str(path), "dim": 4}),
        )
        ImageEmbeddingTask(database=None, clip_workflow=None, batch=[])._ensure_model()
    assert not path.exists()


def test_a_scorer_download_that_cannot_be_saved_leaves_no_partial_file(
    monkeypatch, tmp_path
):
    """Wrong if a write that fails, as on a full disk, keeps the cut-off file."""
    path = tmp_path / "scorer.pth"
    monkeypatch.setattr(ImageEmbeddingTask, "_aesthetic_model", None)
    monkeypatch.setattr(ImageEmbeddingTask, "_aesthetic_disabled", False)
    monkeypatch.setattr(ImageEmbeddingTask, "_aesthetic_retry_at", 0.0)
    real_replace = os.replace

    def full_disk(src, dst, *args, **kwargs):
        if str(src).endswith(".partial"):
            raise OSError(28, "No space left on device")
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", full_disk)
    with serve_bytes(b"\0" * 64) as url:
        monkeypatch.setattr(
            ImageEmbeddingTask,
            "_aesthetic_config",
            classmethod(lambda cls: {"url": url, "path": str(path), "dim": 4}),
        )
        ImageEmbeddingTask(database=None, clip_workflow=None, batch=[])._ensure_model()
    assert ImageEmbeddingTask._aesthetic_model is None
    assert list(tmp_path.iterdir()) == []


def test_a_scorer_download_whose_file_cannot_be_created_warns_of_no_cleanup(
    monkeypatch, tmp_path, caplog
):
    """Wrong if a partial file that was never created is reported as one that
    could not be removed."""
    path = tmp_path / "scorer.pth"
    monkeypatch.setattr(ImageEmbeddingTask, "_aesthetic_model", None)
    monkeypatch.setattr(ImageEmbeddingTask, "_aesthetic_disabled", False)
    monkeypatch.setattr(ImageEmbeddingTask, "_aesthetic_retry_at", 0.0)

    def refuse_partial(file, *args, **kwargs):
        if str(file).endswith(".partial"):
            raise PermissionError(13, "Permission denied")
        return open(file, *args, **kwargs)

    monkeypatch.setattr(
        "pixlstash.tasks.image_embedding_task.open", refuse_partial, raising=False
    )
    caplog.set_level(logging.WARNING)
    with serve_bytes(b"\0" * 64) as url:
        monkeypatch.setattr(
            ImageEmbeddingTask,
            "_aesthetic_config",
            classmethod(lambda cls: {"url": url, "path": str(path), "dim": 4}),
        )
        ImageEmbeddingTask(database=None, clip_workflow=None, batch=[])._ensure_model()
    assert ImageEmbeddingTask._aesthetic_model is None
    assert [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.WARNING and ".partial" in r.getMessage()
    ] == []


_CHECKPOINTS_DIR = Path(__file__).parent / "regression" / "torch_checkpoints"


def _linear4_head() -> AestheticHead:
    """The ``linear4_pinned.pth`` fixture as a loaded head."""
    state = read_state_dict((_CHECKPOINTS_DIR / "linear4_pinned.pth").read_bytes())
    return AestheticHead.from_state_dict(state, 4)


def test_the_aesthetic_scorer_gives_the_scores_torch_gave():
    """Wrong if the scores stored in a library would change: the head read
    without torch must score as ``torch.nn.Linear`` did, on the very file
    PixlStash downloads."""
    reference = json.loads(
        (_CHECKPOINTS_DIR / "aesthetic_reference_scores.json").read_text()
    )
    weights = (_CHECKPOINTS_DIR / reference["file"]).read_bytes()
    pinned = ImageEmbeddingTask.AESTHETIC_MODELS[CLIP_MODEL_NAME]
    assert hashlib.sha256(weights).hexdigest() == pinned["sha256"]

    head = AestheticHead.from_state_dict(read_state_dict(weights), pinned["dim"])
    rng = np.random.default_rng(reference["embeddings_seed"])
    embeddings = rng.standard_normal((4, 512)).astype(np.float32)
    embeddings /= np.linalg.norm(embeddings, axis=1, keepdims=True)

    scores = head(embeddings)
    assert scores.shape == (4,)
    np.testing.assert_allclose(scores, reference["scores"], rtol=0, atol=1e-5)
    assert head(embeddings[:1]).shape == (1,), "one picture is one score"


def test_a_scorer_file_of_the_wrong_shape_is_refused():
    """Wrong if a head of another width loads and scores garbage."""
    state = read_state_dict((_CHECKPOINTS_DIR / "linear4_pinned.pth").read_bytes())
    with pytest.raises(CheckpointError, match="weight"):
        AestheticHead.from_state_dict(state, 512)
    with pytest.raises(CheckpointError):
        AestheticHead.from_state_dict({**state, "extra": state["bias"]}, 4)


def test_a_scorer_that_failed_to_download_is_loaded_again_after_a_wait(
    monkeypatch, tmp_path
):
    """Wrong if one failed download leaves pictures unscored until a restart."""
    path = tmp_path / "scorer.pth"
    weights = io.BytesIO((_CHECKPOINTS_DIR / "linear4_pinned.pth").read_bytes())
    monkeypatch.setattr(ImageEmbeddingTask, "_aesthetic_model", None)
    monkeypatch.setattr(ImageEmbeddingTask, "_aesthetic_disabled", False)
    monkeypatch.setattr(ImageEmbeddingTask, "_aesthetic_retry_at", 0.0)
    task = ImageEmbeddingTask(database=None, clip_workflow=None, batch=[])
    pin = hashlib.sha256(weights.getvalue()).hexdigest()

    def load_from(body, status=200):
        with serve_bytes(body, status=status) as url:
            config = {"url": url, "path": str(path), "dim": 4, "sha256": pin}
            monkeypatch.setattr(
                ImageEmbeddingTask, "_aesthetic_config", classmethod(lambda cls: config)
            )
            task._ensure_model()

    load_from(b"", status=503)
    assert ImageEmbeddingTask._is_aesthetic_disabled(), "unscored while it waits"
    load_from(weights.getvalue())
    assert ImageEmbeddingTask._aesthetic_model is None, "not tried inside the wait"

    ImageEmbeddingTask._aesthetic_retry_at -= (
        ImageEmbeddingTask.AESTHETIC_RETRY_AFTER_FAILURE_S + 1
    )
    assert not ImageEmbeddingTask._is_aesthetic_disabled(), "a score is work again"
    load_from(weights.getvalue())
    assert ImageEmbeddingTask._aesthetic_model is not None, "loaded after the wait"


_CALLS_FROM_SCORER_FILE = []


def _call_from_scorer_file():
    _CALLS_FROM_SCORER_FILE.append(True)
    return {"weight": np.zeros((1, 4), np.float32), "bias": np.zeros(1, np.float32)}


class _ScorerFileThatCalls:
    def __reduce__(self):
        return (_call_from_scorer_file, ())


def test_a_scorer_file_cannot_call_code_when_it_is_loaded(monkeypatch, tmp_path):
    """Wrong if loading the scorer file can call any function it names."""
    # The layout torch.save writes, with a pickle that names a function. Any
    # reader that unpickles it unrestricted calls it and loads a valid head.
    path = tmp_path / "scorer.pth"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("archive/data.pkl", pickle.dumps(_ScorerFileThatCalls()))
        archive.writestr("archive/version", "3\n")
    _CALLS_FROM_SCORER_FILE.clear()
    monkeypatch.setattr(ImageEmbeddingTask, "_aesthetic_model", None)
    monkeypatch.setattr(ImageEmbeddingTask, "_aesthetic_disabled", False)
    monkeypatch.setattr(ImageEmbeddingTask, "_aesthetic_retry_at", 0.0)
    # Pinned to the file's own hash, so the load is what refuses it.
    config = {
        "url": "http://unused",
        "path": str(path),
        "dim": 4,
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    }
    monkeypatch.setattr(
        ImageEmbeddingTask, "_aesthetic_config", classmethod(lambda cls: config)
    )

    ImageEmbeddingTask(database=None, clip_workflow=None, batch=[])._ensure_model()

    assert _CALLS_FROM_SCORER_FILE == []
    assert ImageEmbeddingTask._aesthetic_model is None


def test_a_scorer_file_with_the_wrong_hash_is_refused_and_replaced(
    monkeypatch, tmp_path, caplog
):
    """Wrong if a scorer file that does not match its pin is loaded or kept."""
    path = tmp_path / "scorer.pth"
    pinned = io.BytesIO((_CHECKPOINTS_DIR / "linear4_pinned.pth").read_bytes())
    wrong = io.BytesIO((_CHECKPOINTS_DIR / "linear4_other.pth").read_bytes())
    pin = hashlib.sha256(pinned.getvalue()).hexdigest()
    path.write_bytes(wrong.getvalue())
    monkeypatch.setattr(ImageEmbeddingTask, "_aesthetic_model", None)
    monkeypatch.setattr(ImageEmbeddingTask, "_aesthetic_disabled", False)
    monkeypatch.setattr(ImageEmbeddingTask, "_aesthetic_retry_at", 0.0)
    task = ImageEmbeddingTask(database=None, clip_workflow=None, batch=[])

    with serve_bytes(pinned.getvalue()) as url:
        config = {"url": url, "path": str(path), "dim": 4, "sha256": pin}
        monkeypatch.setattr(
            ImageEmbeddingTask, "_aesthetic_config", classmethod(lambda cls: config)
        )
        with caplog.at_level(logging.ERROR):
            task._ensure_model()
        assert ImageEmbeddingTask._aesthetic_model is None, "the wrong file is loaded"
        assert not path.exists(), "the wrong file is kept"
        assert pin in caplog.text
        assert hashlib.sha256(wrong.getvalue()).hexdigest() in caplog.text

        ImageEmbeddingTask._aesthetic_retry_at = 0.0
        task._ensure_model()
    assert ImageEmbeddingTask._aesthetic_model is not None, "the pinned file is not"
    assert path.read_bytes() == pinned.getvalue()


@pytest.mark.parametrize("scorer_loaded", [False, True], ids=["waiting", "loaded"])
def test_a_picture_with_an_embedding_is_embedded_again_only_to_be_scored(
    monkeypatch, tmp_path, scorer_loaded
):
    """Wrong if a scorer that keeps failing to load makes every retry embed
    the same pictures again, clearing their prompt match each time."""
    for name in ("a.png", "b.png"):
        PILImage.new("RGB", (32, 24), "blue").save(tmp_path / name)
    monkeypatch.setattr(ImageEmbeddingTask, "_aesthetic_disabled", False)
    monkeypatch.setattr(
        ImageEmbeddingTask,
        "_aesthetic_model",
        _linear4_head() if scorer_loaded else None,
    )
    monkeypatch.setattr(
        ImageEmbeddingTask,
        "_aesthetic_retry_at",
        0.0 if scorer_loaded else time.monotonic() + 300,
    )
    old_embedding = np.arange(4, dtype=np.float32).tobytes()
    with Vault(image_root=str(tmp_path)) as vault:
        now = datetime.now(timezone.utc)

        def seed(session: Session):
            scored_only = Picture(
                file_path="a.png",
                format="png",
                width=32,
                height=24,
                imported_at=now,
                created_at=now,
                image_embedding=old_embedding,
                prompt_match=0.25,
            )
            unembedded = Picture(
                file_path="b.png",
                format="png",
                width=32,
                height=24,
                imported_at=now,
                created_at=now,
            )
            session.add(scored_only)
            session.add(unembedded)
            session.commit()
            return scored_only.id, unembedded.id

        a_id, b_id = vault.db.run_task(seed)
        workflow = _RecordingWorkflow()
        task = ImageEmbeddingTask(
            database=vault.db,
            clip_workflow=workflow,
            batch=[(a_id, "a.png"), (b_id, "b.png")],
        )
        task._preload_images_task()
        task._run_task()

        def read(session: Session):
            a, b = session.get(Picture, a_id), session.get(Picture, b_id)
            return (
                a.image_embedding,
                a.prompt_match,
                a.aesthetic_score,
                b.image_embedding,
            )

        a_embedding, a_prompt_match, a_score, b_embedding = vault.db.run_task(read)

    assert b_embedding is not None, "the unembedded picture is embedded"
    if scorer_loaded:
        assert [call["n"] for call in workflow.calls] == [2]
        assert a_score is not None, "embedded again to be scored"
    else:
        assert (a_embedding, a_prompt_match) == (old_embedding, 0.25), "kept"
        assert [call["n"] for call in workflow.calls] == [1]


@pytest.mark.parametrize("ends_during_next_query", [False, True])
def test_a_non_finite_vector_is_not_stored_and_its_picture_is_not_retried(
    monkeypatch, tmp_path, ends_during_next_query
):
    """Wrong if CLIP's NaN vector is stored: the scorer turns it into a NaN
    score, SQLite stores NaN as NULL, and a NULL score is work again, so the
    picture would be embedded on every planner sweep. The picture decoded, so
    its perceptual hash is still stored. *ends_during_next_query*: the task's
    completion lands while the next sweep reads its candidates."""
    PILImage.new("RGB", (32, 24), "blue").save(tmp_path / "a.png")
    monkeypatch.setattr(ImageEmbeddingTask, "_aesthetic_disabled", False)
    monkeypatch.setattr(ImageEmbeddingTask, "_aesthetic_model", _linear4_head())
    monkeypatch.setattr(ImageEmbeddingTask, "_aesthetic_retry_at", 0.0)

    class _NanWorkflow(_RecordingWorkflow):
        def suggested_batch_size(self):
            return 8

        def encode_inputs(self, inputs):
            super().encode_inputs(inputs)
            return np.full((len(inputs), 4), np.nan, dtype=np.float32)

    with Vault(image_root=str(tmp_path)) as vault:
        now = datetime.now(timezone.utc)

        def seed(session: Session):
            picture = Picture(
                file_path="a.png",
                format="png",
                width=32,
                height=24,
                imported_at=now,
                created_at=now,
            )
            session.add(picture)
            session.commit()
            return picture.id

        pid = vault.db.run_task(seed)
        engine = SimpleNamespace(clip_embedding_workflow=_NanWorkflow())
        finder = MissingImageEmbeddingFinder(vault.db, lambda: engine)
        task = finder.find_task()
        task._preload_images_task()
        task.run()
        if ends_during_next_query:
            fetch_work = ImageEmbeddingTask.fetch_work

            def fetch_work_then_complete(**kwargs):
                rows = fetch_work(**kwargs)
                finder.on_task_complete(task, None)
                return rows

            monkeypatch.setattr(
                ImageEmbeddingTask, "fetch_work", fetch_work_then_complete
            )
        else:
            finder.on_task_complete(task, None)

        embedding, perceptual_hash = vault.db.run_task(
            lambda session: (
                session.get(Picture, pid).image_embedding,
                session.get(Picture, pid).perceptual_hash,
            )
        )
        again = finder.find_task()

    assert embedding is None, "a NaN vector was stored as the embedding"
    assert perceptual_hash is not None, "the hash of a picture that decoded was dropped"
    assert again is None, "the picture was handed out again on the next sweep"


def _crash_while_reading(image_root, *file_paths):
    """Leave what a process leaves that crashes while it reads *file_paths*."""
    folder = Path(image_root) / CRASH_MARKER_DIR
    folder.mkdir(parents=True, exist_ok=True)
    markers = CrashMarkers(str(image_root), _EngineRWLock())
    alone = len(file_paths) == 1 and markers.is_suspect(file_paths[0])
    log = Path(image_root) / "crash.log"
    log.write_text("Fatal Python error: Segmentation fault")
    suspects = {
        name: {"file": markers._signature(name), "held": alone} for name in file_paths
    }
    marker = {"log": str(log), "log_size": 0, "suspects": suspects}
    (folder / f"{uuid4().hex}.json").write_text(json.dumps(marker))


@pytest.fixture
def markers_kept(monkeypatch, tmp_path_factory):
    """Without a crash log, which only the server starts, no marker is kept."""
    with open(str(tmp_path_factory.mktemp("settings") / "crash.log"), "wb") as log:
        monkeypatch.setattr(crash_markers, "_crash_log", log)
        yield


def _being_read(image_root) -> list[dict[str, bool]]:
    """The files of each marker there is now, and whether a crash holds them."""
    return [
        {name: entry["held"] for name, entry in json.loads(text)["suspects"].items()}
        for text in (
            path.read_text()
            for path in (Path(image_root) / CRASH_MARKER_DIR).glob("*.json")
            if path.name != "suspects.json"
        )
    ]


def _record_reads(monkeypatch) -> list[list[str]]:
    """The names each ``clip_prepare_files`` call reads from now on."""
    calls = []
    real = libpixlstash.clip_prepare_files

    def prepare(paths, **kwargs):
        calls.append([os.path.basename(path) for path in paths])
        return real(paths, **kwargs)

    monkeypatch.setattr(libpixlstash, "clip_prepare_files", prepare)
    return calls


def _preload(vault, names) -> list:
    task = ImageEmbeddingTask(
        database=vault.db,
        clip_workflow=None,
        batch=[(i + 1, name) for i, name in enumerate(names)],
    )
    task._preload_images_task()
    return task._preloaded_images


def test_pictures_read_during_a_crash_are_read_one_at_a_time_once(
    monkeypatch, tmp_path, caplog
):
    """Wrong if a crash with a batch in flight sets good pictures aside, or if
    the batch goes to native code together again, so nothing is learnt."""
    names = ["a.png", "b.png", "c.png"]
    for name in names:
        PILImage.new("RGB", (32, 24), "blue").save(tmp_path / name)
    # Twice, so that a batch counted against its pictures would hold them.
    _crash_while_reading(tmp_path, "a.png", "b.png")
    _crash_while_reading(tmp_path, "a.png", "b.png")
    folder = tmp_path / CRASH_MARKER_DIR
    (folder / "cut-short.json").write_text("")
    calls = _record_reads(monkeypatch)
    with Vault(image_root=str(tmp_path)) as vault:
        with caplog.at_level(logging.WARNING):
            first = _preload(vault, names)
        second = _preload(vault, names)

    assert calls == [["c.png"], ["a.png"], ["b.png"], names]
    assert [entry[1] for entry in first] == names
    assert all(entry[2] is not None for entry in first + second)
    assert "a.png, b.png" in caplog.text
    assert [path.name for path in folder.iterdir()] == ["suspects.json"]
    assert json.loads((folder / "suspects.json").read_text()) == {}


@pytest.mark.parametrize("name", ["a.png", "a.gif"])
def test_a_picture_that_crashed_pixlstash_twice_alone_is_held_until_it_changes(
    monkeypatch, tmp_path, caplog, name
):
    """Wrong if the same file ends PixlStash at every start, if one crash is
    enough to hold a picture, or if a repaired file stays held."""
    path = tmp_path / name
    frames = [PILImage.new("RGB", (32, 24), c) for c in ("red", "green", "blue")]
    more = {"save_all": True, "append_images": frames[1:]} if name == "a.gif" else {}
    frames[0].save(path, **more)

    def markers():
        return CrashMarkers(str(tmp_path), _EngineRWLock())

    _crash_while_reading(tmp_path, name)
    assert markers().is_suspect(name) and not markers().is_held(name)
    _crash_while_reading(tmp_path, name)

    with Vault(image_root=str(tmp_path)) as vault:
        with caplog.at_level(logging.WARNING):
            held = _preload(vault, [name])
        suppressed = vault.db.unprocessable_images.is_suppressed(1)
        os.utime(path, (1, 1))
        released = _preload(vault, [name])

    assert held == [(1, name, None, None)]
    assert suppressed
    assert f"path={path} could not be decoded (PixlStash crashed twice" in caplog.text
    assert released[0][2] is not None

    # The changed file starts from nothing. Held as well, it is released by
    # another version of what reads it.
    _crash_while_reading(tmp_path, name)
    assert not markers().is_held(name)
    _crash_while_reading(tmp_path, name)
    assert markers().is_held(name)
    monkeypatch.setattr(crash_markers, "_READERS", "libpixlstash 99")
    assert not markers().is_held(name)


# Starts a server's crash log, reads the pictures it is given, and dies then.
_DIE_WHILE_READING = """
import os, signal, sys
from contextlib import nullcontext
from types import SimpleNamespace
from pixlstash.utils import crash_markers

if os.name == "posix":
    import resource

    # No core dump: WSL puts one of 150 MB in the Windows Temp folder. With a
    # limit of 0 the kernel still hands WSL the dump, with 1 it does not.
    _, most = resource.getrlimit(resource.RLIMIT_CORE)
    resource.setrlimit(resource.RLIMIT_CORE, (1 if most else 0, most))
settings, library, ending, *names = sys.argv[1:]
crash_markers.start_crash_log(settings)
if not names:
    os.abort()
lock = SimpleNamespace(read=nullcontext, write=nullcontext)
markers = crash_markers.CrashMarkers(library, lock)
assert not markers.is_held(names[0])
if ending == "killed after an error was handled":
    os.write(crash_markers._crash_log.fileno(), b"access violation")
with markers.reading(names, SimpleNamespace(is_set=lambda: False)):
    os.write(1, b"reading")
    if ending == "crash":
        os.abort()
    os.kill(os.getpid(), getattr(signal, "SIGKILL", signal.SIGTERM))
"""


def test_only_a_crash_makes_suspects_and_only_a_second_one_alone_holds(
    tmp_path, caplog
):
    """With real deaths. Wrong if a forced quit slows the next start or sets a
    picture aside, or if a crash is not seen."""
    settings, library = tmp_path / "settings", tmp_path / "library"
    settings.mkdir()
    library.mkdir()
    for name in ("a.png", "b.png"):
        (library / name).write_bytes(b"a")
    # CI turns faulthandler on for every Python, and then no marker is kept.
    env = {k: v for k, v in os.environ.items() if k != "PYTHONFAULTHANDLER"}

    def die(ending, *names):
        script = [_DIE_WHILE_READING, str(settings), str(library), ending, *names]
        result = subprocess.run(
            [sys.executable, "-c", *script],
            cwd=Path(__file__).parent.parent,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert result.returncode, "it did not die"
        assert result.stdout == ("reading" if names else ""), result.stderr

    def suspects() -> dict[str, bool]:
        """What the next start suspects, and whether each is held."""
        markers = CrashMarkers(str(library), _EngineRWLock())
        return {
            name: markers.is_held(name)
            for name in ("a.png", "b.png")
            if markers.is_suspect(name)
        }

    die("killed", "a.png", "b.png")
    assert suspects() == {}
    die("killed after an error was handled", "a.png", "b.png")
    assert suspects() == {}
    die("killed", "a.png", "b.png")
    die("crash of the next run, before it reads this library")
    assert suspects() == {}
    assert caplog.text == ""
    die("crash", "a.png", "b.png")
    assert suspects() == {"a.png": False, "b.png": False}
    assert "a.png, b.png" in caplog.text and "Fatal Python error" in caplog.text
    die("killed", "a.png")
    assert suspects() == {"a.png": False, "b.png": False}
    die("crash", "a.png")
    assert suspects() == {"a.png": True, "b.png": False}


@pytest.fixture
def faulthandler_off(monkeypatch):
    """As in the server. The files that faulthandler is then given."""
    given = []
    monkeypatch.setattr(crash_markers, "_crash_log", None)
    monkeypatch.setattr(crash_markers.faulthandler, "is_enabled", lambda: False)
    monkeypatch.setattr(crash_markers.faulthandler, "enable", given.append)
    yield given
    for log in given:
        log.close()


def test_the_crash_log_starts_again_once_it_is_large(faulthandler_off, tmp_path):
    log = tmp_path / "crash.log"
    log.write_bytes(b"a" * 1024 * 1024)
    crash_markers.start_crash_log(str(tmp_path))
    assert log.stat().st_size > 1024 * 1024
    crash_markers.start_crash_log(str(tmp_path))
    assert log.read_bytes().startswith(b"PixlStash started ")


@pytest.mark.parametrize("reason", ["faulthandler is on", "it cannot be opened"])
def test_without_a_crash_log_no_marker_is_kept(
    monkeypatch, faulthandler_off, tmp_path, caplog, reason
):
    """Wrong if CI's own trace of a crash goes to the log instead, or if a
    settings folder that cannot be written to stops the server."""
    if reason == "faulthandler is on":
        monkeypatch.setattr(crash_markers.faulthandler, "is_enabled", lambda: True)
    else:
        (tmp_path / "crash.log").mkdir()
    with caplog.at_level(logging.INFO):
        crash_markers.start_crash_log(str(tmp_path))
    markers = CrashMarkers(str(tmp_path), _EngineRWLock())
    with markers.reading(["a.png"], libpixlstash.Cancel()):
        assert _being_read(tmp_path) == []
    assert faulthandler_off == []
    assert [r.name for r in caplog.records] == [crash_markers.__name__]


@pytest.mark.skipif(not os.path.isdir("/proc/self/fd"), reason="needs Linux's /proc")
def test_the_server_logs_a_crash_beside_its_settings_and_not_in_a_library(
    monkeypatch, faulthandler_off, tmp_path
):
    """Wrong if a library's drive cannot be ejected after PixlStash has switched
    to another library, because a file on it is still open."""
    settings, library = tmp_path / "settings", tmp_path / "library"
    settings.mkdir()
    library.mkdir()
    PILImage.new("RGB", (32, 24), "blue").save(library / "a.png")
    marked = []
    real = libpixlstash.clip_prepare_files

    def prepare(paths, **kwargs):
        marked.append(_being_read(library))
        return real(paths, **kwargs)

    class LeavesTheLibrary(app.Server):
        def __init__(self, **_kwargs):
            with Vault(image_root=str(library)) as vault:
                _preload(vault, ["a.png"])
            raise app.StartupCheckError([])

    monkeypatch.setattr(libpixlstash, "clip_prepare_files", prepare)
    monkeypatch.setattr(app, "Server", LeavesTheLibrary)
    monkeypatch.setattr(app, "_configure_logging", lambda _config: None)
    config = str(settings / "server-config.json")
    monkeypatch.setattr(sys, "argv", ["pixlstash", "--server-config", config])
    app.main()

    links = [f"/proc/self/fd/{fd}" for fd in os.listdir("/proc/self/fd")]
    opened = [os.path.realpath(link) for link in links]
    assert marked == [[{"a.png": False}]]
    assert str(settings / "crash.log") in opened
    assert [path for path in opened if path.startswith(str(library))] == []


def test_a_video_and_a_gif_are_read_under_a_crash_marker(
    monkeypatch, tmp_path, markers_kept
):
    """Wrong if a crash in OpenCV, or in the check whether a GIF is animated,
    leaves no trace, or if that check clears a suspect before it is read."""
    names = ["a.gif", "b.mp4"]
    frames = [PILImage.new("RGB", (32, 24), c) for c in ("red", "green")]
    frames[0].save(tmp_path / "a.gif", save_all=True, append_images=frames[1:])
    (tmp_path / "b.mp4").write_bytes(b"read by the stand-in below")
    _crash_while_reading(tmp_path, "a.gif")
    seen = []
    is_animated = libpixlstash.gif_is_animated

    def check(path):
        seen.append(("check", os.path.basename(path), _being_read(tmp_path)))
        return is_animated(path)

    def read(path, count):
        seen.append(("read", os.path.basename(path), _being_read(tmp_path)))
        return [np.zeros((24, 32, 3), dtype=np.uint8)]

    monkeypatch.setattr(libpixlstash, "gif_is_animated", check)
    monkeypatch.setattr(VideoUtils, "extract_representative_video_frames", read)
    with Vault(image_root=str(tmp_path)) as vault:
        _preload(vault, names)

    assert sorted(seen, key=str) == [
        ("check", "a.gif", [{"a.gif": True}]),
        ("read", "a.gif", [{"a.gif": True}]),
        ("read", "b.mp4", [{"b.mp4": False}]),
    ]


def test_a_suspect_is_read_while_nothing_else_is(tmp_path):
    """Wrong if a crash in another task's read is counted against it."""
    for name in ("a.png", "b.png"):
        (tmp_path / name).write_bytes(b"a")
    _crash_while_reading(tmp_path, "a.png")
    markers = CrashMarkers(str(tmp_path), _EngineRWLock())
    alone = threading.Event()

    def read_suspect():
        with markers.reading(["a.png"], libpixlstash.Cancel()):
            alone.set()

    with markers.reading(["b.png"], libpixlstash.Cancel()):
        thread = threading.Thread(target=read_suspect)
        thread.start()
        assert not alone.wait(0.3)
    thread.join(10)
    assert alone.is_set()


def test_a_suspect_whose_read_was_cancelled_stays_one(tmp_path):
    """Wrong if closing PixlStash before the picture is read clears it."""
    (tmp_path / "a.png").write_bytes(b"a")
    _crash_while_reading(tmp_path, "a.png")
    markers = CrashMarkers(str(tmp_path), _EngineRWLock())
    cancel = libpixlstash.Cancel()
    with markers.reading(["a.png"], cancel):
        cancel.set()
    assert markers.is_suspect("a.png")


@pytest.mark.parametrize(
    "name, wrong",
    [
        ("suspects.json", []),
        ("suspects.json", None),
        ("suspects.json", "a.png"),
        ("suspects.json", {"a.png": {"held": True}}),
        ("marker.json", []),
        ("marker.json", None),
        ("marker.json", {"log_size": 0, "suspects": {}}),
        ("marker.json", {"log": __file__, "log_size": "0", "suspects": {}}),
        ("marker.json", {"log": __file__, "log_size": 0, "suspects": ["a.png"]}),
        ("marker.json", {"log": __file__, "log_size": 0, "suspects": {"a.png": {}}}),
    ],
)
def test_a_crash_marker_of_another_shape_is_ignored(tmp_path, name, wrong):
    """Wrong if a damaged file, or one of another version of PixlStash, ends
    every pass of the embeddings, or hides the marker of a real crash."""
    (tmp_path / "b.png").write_bytes(b"a")
    _crash_while_reading(tmp_path, "b.png")
    (tmp_path / CRASH_MARKER_DIR / name).write_text(json.dumps(wrong))
    markers = CrashMarkers(str(tmp_path), _EngineRWLock())
    assert not markers.is_suspect("a.png")
    assert markers.is_suspect("b.png")


def test_an_update_of_any_library_that_reads_a_picture_releases_it():
    """Wrong if a picture stays held after the update that repairs its crash."""
    for reader, version in (
        ("libpixlstash", libpixlstash.__version__),
        ("OpenCV", cv2.__version__),
        ("Pillow", PIL.__version__),
        ("pillow-heif", pillow_heif.__version__),
    ):
        assert f"{reader} {version}" in crash_markers._READERS


def test_a_library_that_cannot_be_written_to_still_prepares_its_pictures(
    tmp_path, caplog, markers_kept
):
    """Wrong if a read-only or full disk stops embedding, or logs every read."""
    names = ["a.png", "b.png"]
    for name in names:
        PILImage.new("RGB", (32, 24), "blue").save(tmp_path / name)
    with Vault(image_root=str(tmp_path)) as vault:
        # A file where the folder must go: refused on every system, and to root.
        (tmp_path / "tmp").write_text("")
        with caplog.at_level(logging.WARNING):
            preloaded = _preload(vault, names) + _preload(vault, names)

    assert all(entry[2] is not None for entry in preloaded)
    logged = [r.msg for r in caplog.records if r.name == crash_markers.__name__]
    assert [msg.split(":")[0] for msg in logged] == [
        "Could not keep track of which pictures are being read"
    ]


def _cut_out(size=(64, 48)) -> PILImage.Image:
    """Red on a clear background that hides black."""
    img = PILImage.new("RGBA", size, (0, 0, 0, 0))
    img.paste((255, 0, 0, 255), (0, 0, size[0], size[1] // 2))
    return img


def test_a_picture_is_embedded_in_the_colours_it_shows(tmp_path):
    """Wrong if 16-bit grey is embedded as almost white, a cut-out on its side
    or with the colour it hides, or CMYK without its profile; if the stage that
    fills in a missing hash gives another one; or if an ordinary picture gets
    another input or hash from the pixels Python made."""
    ramp = np.linspace(0, 65535, 64 * 48).reshape(48, 64).astype(np.uint16)
    PILImage.fromarray(ramp).save(tmp_path / "grey.png")
    exif = PILImage.Exif()
    exif[0x0112] = 6  # shown a quarter turn clockwise, so the red is on the right
    _cut_out().save(tmp_path / "cut-out.png", exif=exif)
    # Black is the darker half without the profile, and the lighter one with it.
    cmyk = PILImage.new("CMYK", (64, 48), (0, 0, 0, 255))
    cmyk.paste((255, 255, 0, 0), (32, 0, 64, 48))
    cmyk.save(tmp_path / "cmyk.jpg", icc_profile=cmyk_profile(), quality=95)
    noise = np.random.default_rng(16).integers(0, 256, (48, 64, 3), dtype=np.uint8)
    PILImage.fromarray(noise).save(tmp_path / "plain.png")
    names = ["grey.png", "cut-out.png", "plain.png", "cmyk.jpg"]
    paths = [str(tmp_path / name) for name in names]

    with Vault(image_root=str(tmp_path)) as vault:
        preloaded = _preload(vault, names)

    shown = [np.asarray(opaque_rgb(PILImage.open(path))) for path in paths]
    shown[1] = np.full((64, 48, 3), 255, dtype=np.uint8)
    shown[1][:, 24:] = (255, 0, 0)
    inputs, hashes, _ = libpixlstash.clip_prepare_frames(shown, threads=1)
    crate_inputs, _, _ = libpixlstash.clip_prepare_files(paths, workers=1)
    assert [entry[:2] for entry in preloaded] == list(enumerate(names, 1))
    for i, (_pid, name, clip_input, dhash) in enumerate(preloaded):
        assert np.array_equal(clip_input, inputs[i]), name
        assert dhash == hashes[i], name
        filled_in = LikenessParameterUtils.compute_phash_from_file_static(
            paths[i], name
        )
        assert filled_in == dhash, name
        same = np.array_equal(clip_input, crate_inputs[i])
        assert same == (name == "plain.png"), name


@pytest.mark.parametrize(
    "mode, name, more, expected",
    [
        ("I;16", "a.png", {}, True),
        ("I;16B", "a.tif", {}, True),
        ("CMYK", "a.jpg", {}, True),
        ("RGBA", "a.png", {}, True),
        ("LA", "a.png", {}, True),
        ("P", "a.png", {"transparency": 0}, True),
        ("RGB", "a.png", {"transparency": (0, 0, 0)}, True),
        ("L", "a.png", {}, False),
        ("P", "a.png", {}, False),
        ("RGB", "a.png", {}, False),
    ],
)
def test_the_header_says_which_pictures_need_opaque_rgb(
    tmp_path, mode, name, more, expected
):
    """The end of the file is cut off, so a check that decodes it fails too."""
    path = tmp_path / name
    noise = np.random.default_rng(16).integers(0, 256, (64, 64, 8), dtype=np.uint8)
    length = len(PILImage.new(mode, (64, 64)).tobytes())
    img = PILImage.frombytes(mode, (64, 64), noise.tobytes()[:length])
    if mode == "P":
        img.putpalette(bytes(range(256)) * 3)
    img.save(path, **more)
    path.write_bytes(path.read_bytes()[:-200])
    with PILImage.open(path) as img:
        assert img.mode == mode
    assert needs_opaque_rgb(str(path)) is expected


def test_a_header_that_is_damaged_goes_to_the_crate_and_an_unread_one_does_not(
    monkeypatch, tmp_path
):
    """Wrong if a read error that has cleared when the crate opens the file
    gives a cut-out the embedding of its hidden colour, without an error."""
    path = tmp_path / "a.png"
    path.write_bytes(b"not a picture")
    assert needs_opaque_rgb(str(path)) is False

    _cut_out().save(path)

    def refuse(*args, **kwargs):
        raise OSError(errno.EIO, "example: the network drive did not answer")

    monkeypatch.setattr(colour_check.Image, "open", refuse)
    assert needs_opaque_rgb(str(path)) is True


def test_opaque_rgb_scales_16_bit_grey_and_lays_transparency_on_white():
    """Values worked out by hand: v // 256, and shade * a + 255 * (255 - a)
    divided by 255 and rounded."""
    grey = np.array([[0, 256, 32768, 65535]], dtype=np.uint16)
    shown = np.asarray(opaque_rgb(PILImage.fromarray(grey)))
    assert shown[0].tolist() == [[v] * 3 for v in (0, 1, 128, 255)]

    pixels = np.array([[(0, 128), (100, 64), (0, 0)]], dtype=np.uint8)
    shown = np.asarray(opaque_rgb(PILImage.fromarray(pixels, "LA")))
    assert shown[0].tolist() == [[v] * 3 for v in (127, 216, 255)]


def test_a_picture_read_for_its_colours_is_under_a_crash_marker_and_can_be_cancelled(
    monkeypatch, tmp_path, markers_kept
):
    """Wrong if a crash in this read leaves no trace, if a suspect is read while
    others are, or if a cancelled batch reads on."""
    names = ["a.png", "b.png", "c.png"]
    for name in names:
        _cut_out().save(tmp_path / name)
    _crash_while_reading(tmp_path, "c.png")
    marked = []

    def record(img, **kwargs):
        marked.append(_being_read(tmp_path))
        if len(marked) == cancel_at:
            task._preload_cancel.set()
        return opaque_rgb(img, **kwargs)

    monkeypatch.setattr(embedding_task_module, "opaque_rgb", record)
    monkeypatch.setattr(ImageEmbeddingTask, "_PRELOAD_WORKERS", 1)
    with Vault(image_root=str(tmp_path)) as vault:
        for cancel_at in (1, 0):
            task = ImageEmbeddingTask(
                database=vault.db, batch=list(enumerate(names, 1)), clip_workflow=None
            )
            task._preload_images_task()

    batch = [{"a.png": False, "b.png": False}]
    assert marked == [batch, batch, batch, [{"c.png": True}]]
    assert [entry[1] for entry in task._preloaded_images] == names


def test_a_failed_read_for_the_colours_is_judged_by_its_error(monkeypatch, tmp_path):
    """Wrong if a cut-out the machine cannot read just now is held, if a good
    read does not start the count again, or if a damaged one is not held."""
    _cut_out().save(tmp_path / "a.png")
    busy = [OSError(errno.EBUSY, "Device or resource busy")]
    busy *= UnprocessableImageRegistry.TRANSIENT_MISS_LIMIT - 1

    def read(img, **kwargs):
        if failure is not None:
            raise failure
        return opaque_rgb(img, **kwargs)

    monkeypatch.setattr(embedding_task_module, "opaque_rgb", read)
    found = []
    with Vault(image_root=str(tmp_path)) as vault:
        for failure in [*busy, None, *busy, ValueError("example: damaged")]:
            entries = _preload(vault, ["a.png"])
            found.append([entry[2] is not None for entry in entries])
    retried = [[] for _ in busy]
    assert found == [*retried, [True], *retried, [False]]
