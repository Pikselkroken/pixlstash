import hashlib
import io
import json
import logging
import os
import pickle
import shutil
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from huggingface_hub.errors import LocalEntryNotFoundError
from PIL import Image as PILImage

from sqlmodel import Session, text

from pixlstash.db_models import Picture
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
from pixlstash.tasks import missing_image_embedding_finder as embedding_finder_module
from pixlstash.tasks.image_embedding_task import (
    AestheticHead,
    EmbeddingBackendError,
    ImageEmbeddingTask,
)
from pixlstash.tasks.missing_image_embedding_finder import MissingImageEmbeddingFinder
from pixlstash.utils.torch_checkpoint import CheckpointError, read_state_dict
from pixlstash.vault import Vault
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
        self.preprocessed = []

    def is_ready(self):
        return True

    def ensure_ready(self):
        return None

    def reduce_for_preprocess(self, images):
        return images

    def preprocess_images(self, images):
        tensors = [f"tensor-for-{id(img)}" for img in images]
        self.preprocessed.extend(tensors)
        return tensors

    def encode_images(self, images, tensors=None):
        self.calls.append({"n": len(images), "tensors": tensors})
        return np.ones((len(images), 4), dtype=np.float32)


def test_the_preload_pool_does_the_cpu_work_and_keeps_batch_order(tmp_path):
    """Decode, dhash and CLIP preprocessing happen off the GPU worker.

    On the worker they were 4 s of a 4.2 s batch of 128; the forward pass is
    a tenth of a second. The pool must also keep the batch's order, or a
    hash lands on the wrong picture.
    """
    from PIL import Image as PILImage

    from pixlstash.tasks.image_embedding_task import ImageEmbeddingTask
    from pixlstash.vault import Vault

    names = [f"p{i}.png" for i in range(9)]
    for i, name in enumerate(names):
        PILImage.new("RGB", (32, 24), (i * 20, 40, 60)).save(tmp_path / name)
    with Vault(image_root=str(tmp_path)) as vault:
        workflow = _RecordingWorkflow()
        task = ImageEmbeddingTask(
            database=vault.db,
            clip_workflow=workflow,
            batch=[(i + 1, name) for i, name in enumerate(names)],
        )
        task._preload_images_task()
        preloaded = task._preloaded_images

        assert [entry[0] for entry in preloaded] == list(range(1, 10)), "order kept"
        assert all(len(entry) == 5 for entry in preloaded)
        assert all(entry[3] is not None for entry in preloaded), "dhash preloaded"
        # The pool interleaves calls, so the workflow's own record is in call
        # order; what matters is that every picture's tensor is ITS tensor.
        assert [entry[4] for entry in preloaded] == [
            f"tensor-for-{id(entry[2])}" for entry in preloaded
        ], "each picture carries the tensor preprocessed from its own image"
        assert sorted(workflow.preprocessed) == sorted(e[4] for e in preloaded)


@pytest.mark.parametrize("clip_loaded", [False, True])
def test_the_embedding_preload_keeps_only_what_clip_reads(tmp_path, clip_loaded):
    """No decoded original survives the preload (#2748), and the array CLIP
    is given is bit-identical to the one the original produces, whether or
    not CLIP was loaded when the preload ran (the first batches after start-up).

    Holding the originals beside their arrays kept 6.6 GB for a batch of
    64 large photos, three batches preloading at once. An image CLIP would
    enlarge is held as it is, never upscaled.
    """
    from pixlstash.inference.workflows.clip_embedding import ClipEmbeddingWorkflow
    from pixlstash.tagger_plugins.clip_service import preprocess_image

    service = ClipService(device="cpu")
    if clip_loaded:
        service._visual = service._textual = service._tokenizer = object()
    workflow = ClipEmbeddingWorkflow(SimpleNamespace(clip_service=service))

    rng = np.random.default_rng(2748)
    # Landscape, portrait, one smaller than CLIP's input, two thin strips:
    # the last two would be enlarged by the resize, and are held as they are.
    sizes = [(2400, 1600), (333, 1001), (100, 50), (1201, 77), (2000, 20)]
    names = [f"p{i}.png" for i in range(len(sizes))]
    for (w, h), name in zip(sizes, names):
        array = rng.integers(0, 256, (h, w, 3), dtype=np.uint8)
        PILImage.fromarray(array).save(tmp_path / name)
    with Vault(image_root=str(tmp_path)) as vault:
        task = ImageEmbeddingTask(
            database=vault.db,
            clip_workflow=workflow,
            batch=[(i + 1, name) for i, name in enumerate(names)],
        )
        task._preload_images_task()
        preloaded = task._preloaded_images

    assert [entry[0] for entry in preloaded] == [1, 2, 3, 4, 5]
    for (_pid, name, held, dhash, tensor), size in zip(preloaded, sizes):
        original = PILImage.open(tmp_path / name).convert("RGB")
        expected = size if min(size) < 224 else None
        if expected is None:
            assert min(held.size) == 224, f"{name} {size} held at {held.size}"
        else:
            assert held.size == expected, f"{name} {size} upscaled to {held.size}"
        assert np.array_equal(preprocess_image(held), preprocess_image(original)), name
        assert dhash == ImageEmbeddingTask._compute_dhash(original), name
        if clip_loaded:
            assert np.array_equal(tensor, preprocess_image(original)), name
        else:
            assert tensor is None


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
    upright_hash = ImageEmbeddingTask._compute_dhash(upright)
    assert upright_hash != ImageEmbeddingTask._compute_dhash(
        upright.transpose(PILImage.Transpose.ROTATE_90)
    ), "the sideways frame must hash differently, or this test proves nothing"

    with Vault(image_root=str(tmp_path)) as vault:
        task = ImageEmbeddingTask(
            database=vault.db,
            clip_workflow=_RecordingWorkflow(),
            batch=[(1, "side.jpg")],
        )
        task._preload_images_task()
        ((_pid, _name, held, dhash, _tensor),) = task._preloaded_images

    assert held.size == (20, 40)
    assert dhash == upright_hash
    assert (
        LikenessParameterUtils.compute_phash_from_file_static(
            str(tmp_path / "side.jpg"), "side.jpg"
        )
        == upright_hash
    )


def test_the_worker_uses_the_preloaded_tensors_and_hashes(tmp_path, monkeypatch):
    from PIL import Image as PILImage

    from pixlstash.tasks.image_embedding_task import ImageEmbeddingTask
    from pixlstash.vault import Vault

    img = PILImage.new("RGB", (32, 24), "blue")
    with Vault(image_root=str(tmp_path)) as vault:
        workflow = _RecordingWorkflow()
        task = ImageEmbeddingTask(database=vault.db, clip_workflow=workflow, batch=[])
        monkeypatch.setattr(
            ImageEmbeddingTask,
            "_compute_dhash",
            staticmethod(
                lambda *_: pytest.fail("the worker re-hashed a preloaded image")
            ),
        )
        monkeypatch.setattr(task, "_save_results", staticmethod(lambda *_: []))
        monkeypatch.setattr(
            ImageEmbeddingTask,
            "_save_results",
            staticmethod(lambda session, updates: []),
        )

        task._process_preloaded(
            [(1, "a.png", img, "aa" * 8, "t1"), (2, "b.png", img, "bb" * 8, "t2")]
        )

        assert workflow.calls == [{"n": 2, "tensors": ["t1", "t2"]}]

        # A batch with any tensor missing is handed over whole, untensored:
        # one forward pass, preprocessed by the service in one go.
        workflow.calls.clear()
        task._process_preloaded(
            [(1, "a.png", img, "aa" * 8, "t1"), (2, "b.png", img, "bb" * 8, None)]
        )
        assert workflow.calls == [{"n": 2, "tensors": None}]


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


class _ClipThatCannotTakeRed(_RecordingWorkflow):
    """Fails any batch with a red picture in it: a forward pass fails whole."""

    def suggested_batch_size(self):
        return 8

    def encode_images(self, images, tensors=None):
        super().encode_images(images, tensors)
        if any(img.convert("RGB").getpixel((0, 0)) == (255, 0, 0) for img in images):
            return None
        return np.ones((len(images), 4), dtype=np.float32)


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

    def encode_images(self, images, tensors=None):
        super().encode_images(images, tensors)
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

        def encode_images(self, images, tensors=None):
            super().encode_images(images, tensors)
            return np.full((len(images), 4), np.nan, dtype=np.float32)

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
