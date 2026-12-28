"""Regression test for GitHub issue #585 - "Invalid Images break tasks".

A corrupt/undecodable image used to be retried forever: a ``Missing*Finder``
re-selects any picture whose target column is unset, the task cannot decode the
file, and nothing durably marks it done (``ImageEmbeddingTask`` writes an *empty*
embedding blob that ``fetch_work`` still treats as missing), so the same picture
is picked up on every sweep.

The fix is an in-memory, process-lifetime ``UnprocessableImageRegistry`` (owned by
the database, reachable from both task and finder threads via ``self._db``):

* a decode failure in an image-reading task calls ``mark_unprocessable`` (the
  shared choke point), pinning the picture to the file's current ``(mtime, size)``;
* ``BaseTaskFinder._filter_and_claim`` skips suppressed pictures for every finder,
  and ``count_remaining`` / ``fetch_work`` exclude them so progress can reach 0;
* suppression is keyed on the file signature, so rewriting the file (the "still
  being written" / repaired case) lifts it and the picture is retried.

These tests assert the FIXED behavior. They exercise the real decode-failure path
(``ImageEmbeddingTask._process_preloaded`` with a ``None`` image, which never
touches CLIP) and the real suppression path (``_filter_and_claim`` /
``count_remaining``). ML-free: no CLIP / insightface / tagger inference is run.
"""

import errno
import json
import logging
import os
import shutil
import sqlite3
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from PIL import Image
from PIL.PngImagePlugin import PngInfo
from sqlalchemy import event
from sqlmodel import Session, select

from pixlstash.db_models import Face, Picture, Quality, Tag
from pixlstash.db_models.tag import TAG_PENDING_SENTINEL
from pixlstash.event_types import EventType
from pixlstash.inference.anime_face_detector import AnimeFaceDetector
from pixlstash.services import scrapheap_service
from pixlstash.tasks import MissingOrientationFinder, OrientationTask, TaskType
from pixlstash.tasks.base_task import TaskStatus
from pixlstash.tasks.colour_shares_task import ColourSharesTask
from pixlstash.tasks.comfyui_extraction_task import ComfyUIExtractionTask
from pixlstash.tasks.description_task import DescriptionTask
from pixlstash.tasks.drawn_face_task import DrawnFaceTask
from pixlstash.tasks.face_extraction_task import FaceExtractionTask
from pixlstash.tasks.image_embedding_task import ImageEmbeddingTask
from pixlstash.tasks.missing_colour_shares_finder import MissingColourSharesFinder
from pixlstash.tasks.missing_comfyui_extraction_finder import (
    MissingComfyUIExtractionFinder,
)
from pixlstash.tasks.missing_description_finder import MissingDescriptionFinder
from pixlstash.tasks.missing_drawn_face_finder import MissingDrawnFaceFinder
from pixlstash.tasks.missing_face_extraction_finder import MissingFaceExtractionFinder
from pixlstash.tasks.missing_image_embedding_finder import MissingImageEmbeddingFinder
from pixlstash.tasks.missing_ocr_finder import MissingOcrFinder
from pixlstash.tasks.missing_pixel_sha_finder import MissingPixelShaFinder
from pixlstash.tasks.missing_tag_finder import MissingTagFinder
from pixlstash.tasks.missing_thumbnail_finder import MissingThumbnailFinder
from pixlstash.tasks.ocr_task import OcrTask
from pixlstash.tasks.pixel_sha_task import PixelShaTask
from pixlstash.tasks.quality_task import QualityTask
from pixlstash.tasks.text_score_task import TextScoreTask
from pixlstash.tasks.thumbnail_generation_task import ThumbnailGenerationTask
from pixlstash.utils.image_processing.image_utils import ImageUtils
from pixlstash.utils.image_processing.orientation import ORIENTATION_TAG
from pixlstash.utils.image_processing.video_utils import VideoUtils
from pixlstash.utils.unprocessable_image_registry import (
    UnprocessableImageRegistry,
    read_error_is_transient,
)
from pixlstash.vault import Vault
from tests.utils import named_pipe

# Bytes that exist on disk as a ``.jpg`` but are not a decodable image. cv2 and
# the PIL fallback in ``load_image_or_video_bgr`` both refuse them.
_CORRUPT_JPEG_BYTES = b"this is not a real JPEG, just some garbage bytes \xff\xd8\x00"


def _write_corrupt_jpeg(path, payload: bytes = _CORRUPT_JPEG_BYTES) -> str:
    with open(path, "wb") as handle:
        handle.write(payload)
    return str(path)


def _seed_picture(vault, file_path: str) -> int:
    """Insert one Picture row (embedding unset) and return its id."""
    now = datetime.now(timezone.utc)

    def seed(session: Session):
        picture = Picture(
            file_path=file_path,
            format="jpg",
            width=64,
            height=64,
            deleted=False,
            imported_at=now,
            image_embedding=None,
            aesthetic_score=3.0,
            created_at=now,
        )
        session.add(picture)
        session.commit()
        return picture.id

    return vault.db.run_task(seed)


def _fetch_work_ids(vault, suppressed_ids=None) -> set:
    work = vault.db.run_task(
        lambda session: ImageEmbeddingTask.fetch_work(
            session,
            aesthetic_disabled=True,
            suppressed_ids=suppressed_ids,
        )
    )
    return {row.id for row in work}


def _count_remaining(vault, suppressed_ids=None) -> int:
    return int(
        vault.db.run_task(
            lambda session: ImageEmbeddingTask.count_remaining(
                session,
                aesthetic_disabled=True,
                suppressed_ids=suppressed_ids,
            )
        )
        or 0
    )


def _run_failed_decode(vault, pic_id: int, file_path: str) -> None:
    """Drive the real decode-failure path of ImageEmbeddingTask for one picture.

    A ``None`` preloaded image is exactly what the preload thread produces for a
    corrupt file. This branch writes the empty-blob 'failed' marker and calls the
    shared ``mark_unprocessable`` choke point - without ever touching CLIP.
    """
    task = ImageEmbeddingTask(
        database=vault.db,
        clip_workflow=None,
        batch=[(pic_id, file_path)],
    )
    task._process_preloaded([(pic_id, file_path, None)])


def test_585_corrupt_image_is_suppressed_after_failed_decode(tmp_path):
    """#585 (fixed): a corrupt image is NOT re-selected after a failed decode."""
    corrupt_path = _write_corrupt_jpeg(tmp_path / "corrupt.jpg")

    with Vault(image_root=str(tmp_path)) as vault:
        pic_id = _seed_picture(vault, corrupt_path)

        # Root cause is real: the file genuinely fails to open.
        assert os.path.exists(corrupt_path)
        assert ImageUtils.load_image_or_video_bgr(corrupt_path) is None

        # Before the fix runs: the finder's raw query selects it (still missing).
        assert pic_id in _fetch_work_ids(vault)
        assert _count_remaining(vault) == 1

        # Drive one real, failed processing attempt (marks it unprocessable).
        _run_failed_decode(vault, pic_id, corrupt_path)

        registry = vault.db.unprocessable_images
        assert registry.is_suppressed(pic_id)
        suppressed = registry.active_suppressed_ids()
        assert suppressed == {pic_id}

        # The finder now excludes it at the shared claim choke point...
        finder = MissingImageEmbeddingFinder(
            database=vault.db, engine_getter=lambda: None
        )
        rows = vault.db.run_task(
            lambda session: ImageEmbeddingTask.fetch_work(
                session, aesthetic_disabled=True
            )
        )
        selected = finder._filter_and_claim(rows, batch_limit=10)
        assert pic_id not in {getattr(row, "id", None) for row in selected}, (
            "#585: suppressed corrupt image must not be claimed for a new task"
        )

        # ...and both the candidate query and progress count drop it to zero.
        assert _fetch_work_ids(vault, suppressed_ids=suppressed) == set()
        assert _count_remaining(vault, suppressed_ids=suppressed) == 0


def test_a_video_opencv_cannot_open_is_suppressed_after_one_pass(tmp_path):
    """OpenCV answers a video it cannot open with no frames rather than an
    error, and that is a failed decode too."""
    path = tmp_path / "broken.mp4"
    path.write_bytes(b"not a video")
    path = str(path)

    with Vault(image_root=str(tmp_path)) as vault:
        pic_id = _seed_picture(vault, path)
        assert VideoUtils.extract_representative_video_frames(path) == []

        task = ImageEmbeddingTask(
            database=vault.db, clip_workflow=None, batch=[(pic_id, path)]
        )
        task._preload_images_task()
        task._process_preloaded(task._preloaded_images)

        assert vault.db.unprocessable_images.is_suppressed(pic_id)


def test_a_video_the_machine_cannot_read_just_now_is_not_marked(tmp_path, monkeypatch):
    """OpenCV opens no frames out of file handles either, so a video with no
    frames whose bytes cannot be read is left for the next pass."""
    path = tmp_path / "clip.mp4"
    path.write_bytes(b"not a video")
    path = str(path)

    def _emfile(*_args, **_kwargs):
        raise OSError(errno.EMFILE, "Too many open files")

    monkeypatch.setattr(
        "pixlstash.utils.image_processing.image_utils.open", _emfile, raising=False
    )
    with Vault(image_root=str(tmp_path)) as vault:
        pic_id = _seed_picture(vault, path)

        task = ImageEmbeddingTask(
            database=vault.db, clip_workflow=None, batch=[(pic_id, path)]
        )
        task._preload_images_task()
        task._process_preloaded(task._preloaded_images)

        assert not vault.db.unprocessable_images.is_suppressed(pic_id)


def test_585_suppression_lifts_when_file_is_modified(tmp_path):
    """#585 "until modified": rewriting the file makes the picture selectable again."""
    corrupt_path = _write_corrupt_jpeg(tmp_path / "corrupt.jpg")

    with Vault(image_root=str(tmp_path)) as vault:
        pic_id = _seed_picture(vault, corrupt_path)
        _run_failed_decode(vault, pic_id, corrupt_path)

        registry = vault.db.unprocessable_images
        assert registry.active_suppressed_ids() == {pic_id}
        assert _count_remaining(vault, suppressed_ids={pic_id}) == 0

        # The file is modified (e.g. an interrupted write finally completes). A
        # different size guarantees the signature moves even on coarse-mtime
        # filesystems, so suppression must lift regardless of timer resolution.
        _write_corrupt_jpeg(
            corrupt_path, payload=_CORRUPT_JPEG_BYTES + b" now a different length"
        )

        assert not registry.is_suppressed(pic_id)
        suppressed = registry.active_suppressed_ids()
        assert suppressed == set()

        # It is selectable again: the finder claims it and it counts as remaining.
        finder = MissingImageEmbeddingFinder(
            database=vault.db, engine_getter=lambda: None
        )
        rows = vault.db.run_task(
            lambda session: ImageEmbeddingTask.fetch_work(
                session, aesthetic_disabled=True
            )
        )
        selected = finder._filter_and_claim(rows, batch_limit=10)
        assert pic_id in {getattr(row, "id", None) for row in selected}, (
            "#585: a modified file must be retried, not permanently suppressed"
        )
        assert pic_id in _fetch_work_ids(vault, suppressed_ids=suppressed)
        assert _count_remaining(vault, suppressed_ids=suppressed) == 1


def test_585_filter_and_claim_never_reads_file_path(tmp_path):
    """#585 regression: ``_filter_and_claim`` must not touch ``picture.file_path``.

    The CI failure was a ``DetachedInstanceError``: some finders' candidate
    queries return detached ``Picture`` objects whose ``file_path`` is deferred,
    and the suppression check used to read it while claiming, crashing the
    WorkPlanner thread. Suppression now looks the picture up by id against the
    registry's own stored path, so ``file_path`` is never accessed here.
    """

    class _FilePathExplodes:
        """Stands in for a detached Picture whose file_path would lazy-load."""

        def __init__(self, pid: int):
            self.id = pid

        @property
        def file_path(self):
            raise AssertionError(
                "_filter_and_claim must not access picture.file_path (#585)"
            )

    with Vault(image_root=str(tmp_path)) as vault:
        finder = MissingImageEmbeddingFinder(
            database=vault.db, engine_getter=lambda: None
        )
        candidates = [_FilePathExplodes(1), _FilePathExplodes(2)]
        selected = finder._filter_and_claim(candidates, batch_limit=10)
        assert [c.id for c in selected] == [1, 2]


def test_585_thumbnail_task_suppresses_corrupt_image(tmp_path):
    """#585 follow-up: ThumbnailGenerationTask must mark undecodable sources.

    Reported against v1.8.0: the original fix marked decode failures only in
    ImageEmbeddingTask, so a corrupt picture whose thumbnail columns were NULL
    (e.g. after the v1.8.0 thumbnail-regeneration reset) was re-selected by
    MissingThumbnailFinder on every sweep forever.
    """
    corrupt_path = _write_corrupt_jpeg(tmp_path / "corrupt.jpg")

    with Vault(image_root=str(tmp_path)) as vault:
        pic_id = _seed_picture(vault, corrupt_path)
        held = vault.db.unprocessable_images.active_suppressed_ids

        # The finder selects it (thumbnail_width is NULL) and builds a task,
        # and the "Upgrading thumbnails" progress count sees it as remaining.
        finder = MissingThumbnailFinder(vault.db, vault.library_picture_path)
        task = finder.find_task()
        assert task is not None
        assert task.params["picture_ids"] == [pic_id]
        assert vault.db.run_task(vault._count_missing_thumbnails, held()) == 1

        # The task fails to decode the source: no columns are written...
        result = task._run_task()
        assert result == {"changed_count": 0}

        # ...but the picture is now suppressed, so after the claim is released
        # the finder no longer re-selects it - the old endless-retry loop -
        # and the progress count reaches 0 so the bar can complete.
        assert vault.db.unprocessable_images.is_suppressed(pic_id)
        finder.on_task_complete(task, None)
        assert finder.find_task() is None
        assert vault.db.run_task(vault._count_missing_thumbnails, held()) == 0


def test_585_quality_metadata_backfill_marks_instead_of_raising(tmp_path):
    """#585 follow-up: an undecodable file must not abort quality backfill.

    ``_backfill_missing_picture_metadata`` used to raise on the first corrupt
    picture, killing the whole batch (good pictures included) and leaving every
    column unset, so the finder re-selected the same batch on every sweep.
    """
    from PIL import Image as PILImage

    corrupt_path = _write_corrupt_jpeg(tmp_path / "corrupt.jpg")
    valid_path = str(tmp_path / "valid.jpg")
    PILImage.new("RGB", (8, 8), "red").save(valid_path)

    class _MetadatalessPic:
        """Stands in for a Picture whose format/width/height are unset."""

        def __init__(self, pid: int, file_path: str):
            self.id = pid
            self.file_path = file_path
            self.format = None
            self.width = None
            self.height = None

    corrupt_pic = _MetadatalessPic(1, corrupt_path)
    valid_pic = _MetadatalessPic(2, valid_path)

    with Vault(image_root=str(tmp_path)) as vault:
        task = QualityTask(database=vault.db, pictures=[corrupt_pic, valid_pic])

        # Corrupt picture first: the loop must survive it and reach the valid one.
        task._backfill_missing_picture_metadata([corrupt_pic, valid_pic])

        assert vault.db.unprocessable_images.is_suppressed(corrupt_pic.id)
        assert not vault.db.unprocessable_images.is_suppressed(valid_pic.id)
        assert (valid_pic.width, valid_pic.height) == (8, 8)
        assert valid_pic.format == "JPG"


def test_585_quality_metadata_backfill_marks_a_file_cut_short_after_the_decode(
    tmp_path, monkeypatch
):
    """The size is read after the decode, and finds nothing if the file changed."""
    from types import SimpleNamespace

    from PIL import Image as PILImage

    cut, whole = tmp_path / "cut.png", tmp_path / "whole.png"
    for path in (cut, whole):
        PILImage.new("RGB", (8, 8), "red").save(path)
    decode = ImageUtils.load_image_or_video

    def decode_then_cut(file_path):
        array = decode(file_path)
        if str(file_path) == str(cut):
            cut.write_bytes(b"")  # a copier starting the file over
        return array

    monkeypatch.setattr(ImageUtils, "load_image_or_video", decode_then_cut)
    pictures = [
        SimpleNamespace(id=i, file_path=str(p), format=None, width=None, height=None)
        for i, p in ((1, cut), (2, whole))
    ]

    with Vault(image_root=str(tmp_path)) as vault:
        task = QualityTask(database=vault.db, pictures=pictures)
        task._backfill_missing_picture_metadata(pictures)

        assert vault.db.unprocessable_images.is_suppressed(1)
    assert (pictures[0].width, pictures[1].width) == (None, 8)


def test_the_suppressed_set_is_built_once_per_window_and_drops_on_a_mark(tmp_path):
    """#1206 item 9b: four finders rebuilt this set on every planner sweep.

    Each rebuild re-stats every entry, and an entry whose volume has gone away
    costs a mount timeout per stat - on the planner thread. The answer is
    therefore reused for ``ACTIVE_CACHE_TTL_S``, and any write to the map drops
    the cache so a newly marked picture is never served from a set built before
    it.
    """
    registry = UnprocessableImageRegistry()
    first = str(tmp_path / "one.jpg")
    second = str(tmp_path / "two.jpg")
    _write_corrupt_jpeg(tmp_path / "one.jpg")
    _write_corrupt_jpeg(tmp_path / "two.jpg")
    assert registry.mark_unprocessable(1, first, reason="test fixture")

    stats: list[str] = []
    original = registry._stat_signature

    def counting_stat(file_path: str):
        stats.append(file_path)
        return original(file_path)

    registry._stat_signature = staticmethod(counting_stat)

    assert registry.active_suppressed_ids() == {1}
    assert stats == [first]
    # Within the window, the second sweep re-stats nothing.
    assert registry.active_suppressed_ids() == {1}
    assert stats == [first]

    # A new mark must be visible at once, cache or no cache.
    assert registry.mark_unprocessable(2, second, reason="test fixture")
    assert registry.active_suppressed_ids() == {1, 2}

    # And closing the window re-validates.
    stats.clear()
    registry.ACTIVE_CACHE_TTL_S = 0.0
    assert registry.active_suppressed_ids() == {1, 2}
    assert sorted(stats) == sorted([first, second])


def test_an_image_on_an_unmounted_drive_is_held_out_after_a_failed_load(tmp_path):
    """A file whose folder is gone cannot be stat'd, so it is held as unreachable."""
    drive = tmp_path / "drive"
    drive.mkdir()
    path = _write_corrupt_jpeg(drive / "a.jpg")

    with Vault(image_root=str(tmp_path / "library")) as vault:
        pic_id = _seed_picture(vault, path)
        shutil.rmtree(drive)

        _run_failed_decode(vault, pic_id, path)

        assert vault.db.unprocessable_images.is_suppressed(pic_id)


def test_a_full_registry_still_says_skip_a_file_on_an_unmounted_drive(
    tmp_path, monkeypatch
):
    """Held or not, a picture whose drive is gone is skipped, and its folder is
    listed once per ask: a second listing is a second wait on a dead mount."""
    listed = []
    real = scrapheap_service.file_location_is_unreachable

    def counting(file_path, roots, mount_points=()):
        listed.append(file_path)
        return real(file_path, roots, mount_points)

    monkeypatch.setattr(scrapheap_service, "file_location_is_unreachable", counting)
    gone = str(tmp_path / "drive" / "a.jpg")
    there = str(_write_corrupt_jpeg(tmp_path / "b.jpg"))
    registry = UnprocessableImageRegistry(max_entries=1)

    assert registry.hold_if_unreachable(1, gone)
    assert registry.hold_if_unreachable(1, gone), "already held"
    assert registry.hold_if_unreachable(2, gone), "registry full"
    assert not registry.is_suppressed(2)
    assert not registry.hold_if_unreachable(3, there)
    assert registry.hold_if_unreachable(None, gone), "no id to hold, still skipped"
    assert listed == [gone, gone, gone, there, gone]


@pytest.fixture(scope="module")
def unmounted_vault(tmp_path_factory):
    """One vault whose pictures live in a folder that does not exist."""
    root = tmp_path_factory.mktemp("unmounted")
    with Vault(image_root=str(root / "library")) as vault:
        yield vault, root / "drive"


@pytest.mark.parametrize(
    "make_task",
    [
        lambda db, pic: ThumbnailGenerationTask(
            db,
            [pic],
            lambda stored: ImageUtils.resolve_picture_path(db.image_root, stored),
        ),
        lambda db, pic: ColourSharesTask(db, [pic]),
        lambda db, pic: DrawnFaceTask(db, None, [pic]),
    ],
    ids=["thumbnail", "colour-shares", "drawn-faces"],
)
def test_a_picture_on_an_unmounted_drive_is_held_by_each_stage_that_reads_it(
    unmounted_vault, monkeypatch, make_task, request
):
    monkeypatch.setattr(
        AnimeFaceDetector, "session", classmethod(lambda cls, engine, cpu=False: None)
    )
    vault, drive = unmounted_vault
    path = str(drive / f"{request.node.callspec.id}.jpg")
    pic_id = _seed_picture(vault, path)
    pic = SimpleNamespace(id=pic_id, file_path=path, faces=[])

    make_task(vault.db, pic)._run_task()

    assert vault.db.unprocessable_images.is_suppressed(pic_id)


class _NoCaptionWorkflow:
    """Returns no caption, in either shape a workflow answers with.

    Florence answers ``None`` for each file it cannot open. An empty answer
    takes the task's batch-wide branch instead.
    """

    tagger_settings = {"active_description_plugin": "florence2"}

    def __init__(self, per_picture: bool):
        self._per_picture = per_picture

    def generate_batch(self, pictures, engine_override=None, stop_event=None):
        return {pic.id: None for pic in pictures} if self._per_picture else {}


@pytest.mark.parametrize(
    "make_task, stored",
    [
        pytest.param(
            lambda db, pic: OrientationTask(db, [pic]),
            lambda session, pid: session.get(Picture, pid).orientation,
            id="orientation",
        ),
        pytest.param(
            lambda db, pic: QualityTask(db, [pic]),
            lambda session, pid: session.exec(
                select(Quality.sharpness).where(Quality.picture_id == pid)
            ).first(),
            id="quality",
        ),
        pytest.param(
            lambda db, pic: TextScoreTask(db, [pic]),
            lambda session, pid: session.get(Picture, pid).text_score,
            id="text-score",
        ),
        pytest.param(
            lambda db, pic: DescriptionTask(
                db, _NoCaptionWorkflow(per_picture=False), [pic]
            ),
            lambda session, pid: session.get(Picture, pid).description,
            id="description",
        ),
        pytest.param(
            lambda db, pic: DescriptionTask(
                db, _NoCaptionWorkflow(per_picture=True), [pic]
            ),
            lambda session, pid: session.get(Picture, pid).description,
            id="description-per-picture",
        ),
        pytest.param(
            lambda db, pic: ComfyUIExtractionTask(db, db.image_root, [pic]),
            lambda session, pid: session.get(Picture, pid).comfyui_models,
            id="comfyui",
        ),
    ],
)
@pytest.mark.parametrize(
    "held_by_another_stage", [False, True], ids=["first-to-fail", "already-held"]
)
def test_a_picture_on_an_unmounted_drive_is_held_and_not_scored(
    unmounted_vault, make_task, stored, held_by_another_stage, request
):
    """A score or a caption is stored once: its finder looks only for a missing
    one, so a value written while the drive was out would stay after it is back."""
    vault, drive = unmounted_vault
    path = str(drive / f"{request.node.callspec.id}.jpg")
    pic_id = _seed_picture(vault, path)
    pic = SimpleNamespace(
        id=pic_id,
        file_path=path,
        format="jpg",
        width=64,
        height=64,
        description=None,
    )
    if held_by_another_stage:
        # Every stage that has the picture in a batch fails on it at once.
        assert vault.db.unprocessable_images.mark_unreachable(pic_id, path)

    make_task(vault.db, pic)._run_task()

    assert vault.db.unprocessable_images.is_suppressed(pic_id)
    assert vault.db.run_task(lambda session: stored(session, pic_id)) is None


@pytest.mark.parametrize(
    "held_by_another_stage", [False, True], ids=["first-to-fail", "already-held"]
)
def test_a_picture_on_an_unmounted_drive_is_held_and_not_searched_for_faces(
    unmounted_vault, held_by_another_stage, request
):
    """The finder looks only for a picture with no Face row, so a "no face" row
    written while the drive was out would stay after it is back."""
    vault, drive = unmounted_vault
    path = str(drive / f"faces-{request.node.callspec.id}.jpg")
    pic_id = _seed_picture(vault, path)
    if held_by_another_stage:
        assert vault.db.unprocessable_images.mark_unreachable(pic_id, path)
    task = FaceExtractionTask(
        vault.db,
        SimpleNamespace(keep_models_in_memory=True),
        [SimpleNamespace(id=pic_id, file_path=path, description=None)],
    )
    # No model is loaded: a file that is not there never reaches detection.
    task._init_insightface_app = lambda: None

    task._run_task()
    for write in task.pending_writes:
        write.result()

    assert vault.db.unprocessable_images.is_suppressed(pic_id)
    assert (
        vault.db.run_task(
            lambda session: session.exec(
                select(Face.id).where(Face.picture_id == pic_id)
            ).first()
        )
        is None
    )


def test_a_drive_that_goes_during_the_comfyui_read_does_not_cost_the_details(
    unmounted_vault, tmp_path, monkeypatch
):
    """The file is there when the step starts and gone once it opens it. The
    empty answer is not kept, so the details are read when the drive is back."""
    vault, _ = unmounted_vault
    drive = tmp_path / "drive"
    drive.mkdir()
    path = str(drive / "made.png")
    loader = {
        "class_type": "CheckpointLoaderSimple",
        "inputs": {"ckpt_name": "made-with.safetensors"},
    }
    text = PngInfo()
    text.add_text("prompt", json.dumps({"1": loader}))
    Image.new("RGB", (8, 8)).save(path, pnginfo=text)
    pic_id = _seed_picture(vault, path)
    task = ComfyUIExtractionTask(
        vault.db, vault.db.image_root, [SimpleNamespace(id=pic_id, file_path=path)]
    )
    unplugged = tmp_path / "unplugged"
    open_image = Image.open

    def unplug_then_open(*args, **kwargs):
        drive.rename(unplugged)
        return open_image(*args, **kwargs)

    def stored():
        return vault.db.run_task(
            lambda session: session.get(Picture, pic_id).comfyui_models
        )

    with monkeypatch.context() as patched:
        patched.setattr(Image, "open", unplug_then_open)
        task._run_task()
    assert stored() is None

    unplugged.rename(drive)
    task._run_task()
    assert json.loads(stored()) == ["made-with.safetensors"]


@pytest.mark.parametrize("size_recorded", [True, False], ids=["size", "no-size"])
def test_a_picture_that_will_not_decode_in_a_reachable_folder_is_scored(
    tmp_path, size_recorded
):
    """Only an unplugged drive holds a picture back. A file that is there but
    will not decode gets -1.0 from both score passes, an empty caption,
    orientation 1 and the "no face" row, though a stage marked it first: the
    quality pass's size backfill, or another stage that read it."""
    path = _write_corrupt_jpeg(tmp_path / "corrupt.jpg")
    with Vault(image_root=str(tmp_path)) as vault:
        pic_id = _seed_picture(vault, path)
        side = 64 if size_recorded else None
        pic = SimpleNamespace(
            id=pic_id,
            file_path=path,
            format="jpg",
            width=side,
            height=side,
            description=None,
        )
        if size_recorded:
            assert vault.db.unprocessable_images.mark_unprocessable(pic_id, path)

        QualityTask(vault.db, [pic])._run_task()
        TextScoreTask(vault.db, [pic])._run_task()
        DescriptionTask(
            vault.db, _NoCaptionWorkflow(per_picture=True), [pic]
        )._run_task()
        OrientationTask(vault.db, [pic])._run_task()
        faces = FaceExtractionTask(
            vault.db,
            SimpleNamespace(keep_models_in_memory=True),
            [SimpleNamespace(id=pic_id, file_path=path, description=None)],
        )
        # No model is loaded: a file that will not decode never reaches
        # detection.
        faces._init_insightface_app = lambda: None
        faces._run_task()
        for write in faces.pending_writes:
            write.result()

        assert vault.db.run_task(
            lambda session: (
                session.exec(
                    select(Quality.sharpness).where(Quality.picture_id == pic_id)
                ).first(),
                session.get(Picture, pic_id).text_score,
                session.get(Picture, pic_id).description,
                session.get(Picture, pic_id).orientation,
                session.exec(
                    select(Face.face_index, Face.bbox_).where(Face.picture_id == pic_id)
                ).all(),
            )
        ) == (-1.0, -1.0, "", 1, [(-1, None)])


_score_steps = pytest.mark.parametrize(
    ("score", "read_score"),
    [
        (
            QualityTask,
            lambda session, pic_id: session.exec(
                select(Quality.sharpness).where(Quality.picture_id == pic_id)
            ).first(),
        ),
        (
            TextScoreTask,
            lambda session, pic_id: session.get(Picture, pic_id).text_score,
        ),
    ],
    ids=["quality", "text-score"],
)


class _CaptionIfItOpens:
    """Captions a picture whose file loads and answers "" for any other."""

    tagger_settings = {"active_description_plugin": "florence2"}

    def generate_batch(self, pictures, engine_override=None, stop_event=None):
        return {
            pic.id: ""
            if ImageUtils.load_image_or_video(pic.file_path) is None
            else "a picture"
            for pic in pictures
        }


class _TextOfFilesThatLoad:
    """Leaves out a file that does not load. The other entry stands for the rest
    of the batch: an answer with nothing in it is the reader failing."""

    def read_text(self, paths):
        return {
            "another.jpg": [],
            **{
                path: []
                for path in paths
                if ImageUtils.load_image_or_video(path) is not None
            },
        }


class _FaceStepWithoutAModel(FaceExtractionTask):
    """Reads its pictures as ever, and finds no face in one that loads."""

    def __init__(self, database, pictures):
        super().__init__(
            database, SimpleNamespace(keep_models_in_memory=True), pictures
        )

    def _init_insightface_app(self):
        return None

    def _run_task(self):
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(
                FaceExtractionTask,
                "detect_faces_in_images",
                staticmethod(lambda _app, images: [[] for _ in images]),
            )
            super()._run_task()
        for write in self.pending_writes:
            write.result()


_reading_steps = pytest.mark.parametrize(
    "make_task, stored",
    [
        pytest.param(
            lambda db, pic: QualityTask(db, [pic]),
            lambda session, pid: session.exec(
                select(Quality.sharpness).where(Quality.picture_id == pid)
            ).first(),
            id="quality",
        ),
        pytest.param(
            lambda db, pic: TextScoreTask(db, [pic]),
            lambda session, pid: session.get(Picture, pid).text_score,
            id="text-score",
        ),
        pytest.param(
            lambda db, pic: OrientationTask(db, [pic]),
            lambda session, pid: session.get(Picture, pid).orientation,
            id="orientation",
        ),
        pytest.param(
            lambda db, pic: DescriptionTask(db, _CaptionIfItOpens(), [pic]),
            lambda session, pid: session.get(Picture, pid).description,
            id="description",
        ),
        pytest.param(
            lambda db, pic: OcrTask(db, _TextOfFilesThatLoad(), [pic]),
            lambda session, pid: session.get(Picture, pid).ocr_text,
            id="ocr",
        ),
        pytest.param(
            lambda db, pic: ComfyUIExtractionTask(db, db.image_root, [pic]),
            lambda session, pid: session.get(Picture, pid).comfyui_models,
            id="comfyui",
        ),
        pytest.param(
            lambda db, pic: _FaceStepWithoutAModel(db, [pic]),
            lambda session, pid: session.exec(
                select(Face.face_index).where(Face.picture_id == pid)
            ).first(),
            id="faces",
        ),
    ],
)


@_reading_steps
@pytest.mark.usefixtures("no_retry_pauses")
def test_a_file_another_program_holds_is_left_for_a_later_sweep(
    tmp_path, monkeypatch, make_task, stored
):
    """A file another program holds just now gets no value, so the finder picks
    the picture again. Once the reads have failed the limit's number of times,
    it gets the "nothing here" value of any file that will not load."""
    path = _write_corrupt_jpeg(tmp_path / "corrupt.jpg")

    def _open(file, *args, **kwargs):
        if os.path.basename(str(file)) == "corrupt.jpg":
            raise _sharing_violation()
        return open(file, *args, **kwargs)

    monkeypatch.setattr(
        "pixlstash.utils.unprocessable_image_registry.open", _open, raising=False
    )
    with Vault(image_root=str(tmp_path)) as vault:
        pic_id = _seed_picture(vault, path)
        # Format and size known, so the quality pass's size backfill does
        # not read the file as well.
        pic = SimpleNamespace(
            id=pic_id,
            file_path=path,
            format="jpg",
            width=64,
            height=64,
            orientation=None,
            description=None,
        )
        limit = UnprocessableImageRegistry.TRANSIENT_MISS_LIMIT

        left_out = []
        for _ in range(limit):
            make_task(vault.db, pic)._run_task()
            left_out.append(
                vault.db.run_task(lambda session: stored(session, pic_id)) is None
            )

        assert left_out == [True] * (limit - 1) + [False]


@_reading_steps
@pytest.mark.usefixtures("no_retry_pauses")
def test_a_good_read_by_any_step_starts_the_count_again(tmp_path, make_task, stored):
    """The steps share one count of failed reads in a row, so each of them ends
    it when it reads the picture."""
    path = str(tmp_path / "picture.jpg")
    # Turned, as a phone stores it: the orientation step stores this answer
    # without asking whether the file could be read.
    exif = Image.Exif()
    exif[ORIENTATION_TAG] = 6
    Image.new("RGB", (64, 64)).save(path, format="JPEG", exif=exif)
    with Vault(image_root=str(tmp_path)) as vault:
        pic_id = _seed_picture(vault, path)
        pic = SimpleNamespace(
            id=pic_id,
            file_path=path,
            format="jpg",
            width=64,
            height=64,
            orientation=None,
            description=None,
        )
        registry = vault.db.unprocessable_images
        for _ in range(UnprocessableImageRegistry.TRANSIENT_MISS_LIMIT - 1):
            assert registry.retry_after_read_error(pic_id, path, _sharing_violation())

        make_task(vault.db, pic)._run_task()

        assert vault.db.run_task(lambda session: stored(session, pic_id)) is not None
        assert registry.retry_after_read_error(pic_id, path, _sharing_violation())


@_score_steps
@pytest.mark.usefixtures("no_retry_pauses")
def test_a_good_read_by_the_other_score_step_starts_the_count_again(
    tmp_path, monkeypatch, score, read_score
):
    """The stages share one count of failed reads in a row. A good read by
    the other score step between this step's failed reads starts it again, so
    this step's score stays unset."""
    other = TextScoreTask if score is QualityTask else QualityTask
    path = str(tmp_path / "held.jpg")

    def _open(file, *args, **kwargs):
        if os.path.basename(str(file)) == "held.jpg":
            raise _sharing_violation()
        return open(file, *args, **kwargs)

    monkeypatch.setattr(
        "pixlstash.utils.unprocessable_image_registry.open", _open, raising=False
    )
    with Vault(image_root=str(tmp_path)) as vault:
        pic_id = _seed_picture(vault, path)
        pic = SimpleNamespace(
            id=pic_id, file_path=path, format="jpg", width=64, height=64
        )
        limit = UnprocessableImageRegistry.TRANSIENT_MISS_LIMIT

        def _failed_read():
            _write_corrupt_jpeg(path)
            score(vault.db, [pic])._run_task()
            return vault.db.run_task(lambda session: read_score(session, pic_id))

        scores = [_failed_read() for _ in range(limit - 1)]
        Image.new("RGB", (64, 64)).save(path, format="JPEG")
        other(vault.db, [pic])._run_task()
        scores.append(_failed_read())

        assert scores == [None] * limit


@_score_steps
@pytest.mark.usefixtures("no_retry_pauses")
def test_a_score_final_at_minus_one_leaves_room_to_count_the_next_picture(
    tmp_path, monkeypatch, score, read_score
):
    """The failed-read counts are capped. A picture whose score is final at
    -1.0 gives its count up, so with the cap reached the next picture whose
    reads keep failing still gets -1.0 instead of being read forever."""

    def _open(file, *args, **kwargs):
        if os.path.basename(str(file)) in ("a.jpg", "b.jpg"):
            raise _sharing_violation()
        return open(file, *args, **kwargs)

    monkeypatch.setattr(
        "pixlstash.utils.unprocessable_image_registry.open", _open, raising=False
    )
    with Vault(image_root=str(tmp_path)) as vault:
        vault.db.unprocessable_images = UnprocessableImageRegistry(max_entries=1)
        limit = UnprocessableImageRegistry.TRANSIENT_MISS_LIMIT

        def _scores(name):
            path = _write_corrupt_jpeg(tmp_path / name)
            pic_id = _seed_picture(vault, path)
            pic = SimpleNamespace(
                id=pic_id, file_path=path, format="jpg", width=64, height=64
            )
            scores = []
            for _ in range(limit):
                score(vault.db, [pic])._run_task()
                scores.append(
                    vault.db.run_task(lambda session: read_score(session, pic_id))
                )
            return scores

        _scores("a.jpg")

        assert _scores("b.jpg") == [None] * (limit - 1) + [-1.0]


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no named pipes on Windows")
@_score_steps
def test_a_score_step_does_not_read_a_named_pipe(tmp_path, score, read_score):
    """The loaders refuse a named pipe unread; the check for a read that can
    clear by itself must too, or it waits for a writer."""
    path = str(tmp_path / "pipe.jpg")
    with Vault(image_root=str(tmp_path)) as vault, named_pipe(path) as freed:
        pic_id = _seed_picture(vault, path)
        pic = SimpleNamespace(
            id=pic_id, file_path=path, format="jpg", width=64, height=64
        )

        score(vault.db, [pic])._run_task()

        assert freed == [], "the score step opened the named pipe"


@_score_steps
def test_a_score_read_that_fails_once_the_picture_is_held_stores_minus_one(
    tmp_path, monkeypatch, score, read_score
):
    """Once a stage has held the picture (the quality pass's size backfill
    can, in the same pass), the finder skips it, so a failed read then
    stores -1.0 instead of starting the count again."""
    path = _write_corrupt_jpeg(tmp_path / "corrupt.jpg")

    def _open(file, *args, **kwargs):
        if os.path.basename(str(file)) == "corrupt.jpg":
            raise _sharing_violation()
        return open(file, *args, **kwargs)

    monkeypatch.setattr(
        "pixlstash.utils.unprocessable_image_registry.open", _open, raising=False
    )
    with Vault(image_root=str(tmp_path)) as vault:
        pic_id = _seed_picture(vault, path)
        pic = SimpleNamespace(
            id=pic_id, file_path=path, format="jpg", width=64, height=64
        )
        registry = vault.db.unprocessable_images
        assert registry.mark_unprocessable(
            pic_id, path, error=PermissionError(errno.EACCES, "Permission denied")
        )

        score(vault.db, [pic])._run_task()

        assert vault.db.run_task(lambda session: read_score(session, pic_id)) == -1.0


def test_a_picture_that_cannot_be_read_lets_the_hash_finder_run_dry(
    tmp_path, monkeypatch
):
    """A requested duplicate scan waits until the pixel-hash finder has no work.

    One picture is on a drive that is no longer mounted, and one path is not a
    regular file. Each is handed out once, and they do not keep the finder from
    the readable picture behind them in its window of two.
    """
    monkeypatch.setattr(PixelShaTask, "BATCH_SIZE", 1)
    drive = tmp_path / "drive"
    drive.mkdir()
    (drive / "a.jpg").write_bytes(b"a")
    (tmp_path / "folder.jpg").mkdir()
    (tmp_path / "b.jpg").write_bytes(b"b")

    with Vault(image_root=str(tmp_path / "library")) as vault:
        unmounted = _seed_picture(vault, str(drive / "a.jpg"))
        not_a_file = _seed_picture(vault, str(tmp_path / "folder.jpg"))
        readable = _seed_picture(vault, str(tmp_path / "b.jpg"))
        shutil.rmtree(drive)
        finder = MissingPixelShaFinder(vault.db)

        handed_out = []
        for _ in range(6):
            task = finder.find_task()
            if task is None:
                break
            handed_out.extend(task.params["picture_ids"])
            task.run()
            finder.on_task_complete(task, None)

        assert sorted(handed_out) == sorted([unmounted, not_a_file, readable])
        assert vault.db.run_task(
            lambda session: session.get(Picture, readable).pixel_sha
        )


def test_a_hash_read_that_fails_for_want_of_file_handles_is_retried(
    tmp_path, monkeypatch
):
    """EMFILE is the machine failing, not the file, so the picture is not held."""
    (tmp_path / "a.jpg").write_bytes(b"a")

    def _no_handles(_path):
        raise OSError(errno.EMFILE, "Too many open files")

    monkeypatch.setattr(ImageUtils, "calculate_hash_from_file_path", _no_handles)
    with Vault(image_root=str(tmp_path)) as vault:
        pic_id = _seed_picture(vault, str(tmp_path / "a.jpg"))

        MissingPixelShaFinder(vault.db).find_task().run()

        assert not vault.db.unprocessable_images.is_suppressed(pic_id)


def test_a_hash_read_refused_for_permission_holds_the_picture(tmp_path, monkeypatch):
    """A file the server may not read stays unreadable until someone changes it,
    so it is held like any other, and a duplicate scan does not wait for it."""
    (tmp_path / "a.jpg").write_bytes(b"a")

    def _refused(_path):
        raise PermissionError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(ImageUtils, "calculate_hash_from_file_path", _refused)
    with Vault(image_root=str(tmp_path)) as vault:
        pic_id = _seed_picture(vault, str(tmp_path / "a.jpg"))

        MissingPixelShaFinder(vault.db).find_task().run()

        assert vault.db.unprocessable_images.is_suppressed(pic_id)


def test_a_refused_hash_read_is_judged_by_its_own_error(tmp_path, monkeypatch):
    """The registry reads the reason from the hash read's error. Opening the
    file again could fail for another reason, here for want of file handles,
    and would leave a file the server may not read to be retried."""
    (tmp_path / "a.jpg").write_bytes(b"a")

    def _refused(_path):
        raise PermissionError(errno.EACCES, "Permission denied")

    def _no_handles(*_args, **_kwargs):
        raise OSError(errno.EMFILE, "Too many open files")

    monkeypatch.setattr(ImageUtils, "calculate_hash_from_file_path", _refused)
    monkeypatch.setattr(
        "pixlstash.utils.unprocessable_image_registry.open", _no_handles, raising=False
    )
    with Vault(image_root=str(tmp_path)) as vault:
        pic_id = _seed_picture(vault, str(tmp_path / "a.jpg"))

        MissingPixelShaFinder(vault.db).find_task().run()

        assert vault.db.unprocessable_images.is_suppressed(pic_id)


@pytest.mark.usefixtures("no_retry_pauses")
def test_a_hash_read_that_keeps_failing_holds_the_picture_at_the_limit(
    tmp_path, monkeypatch
):
    """A file another program keeps open fails the same way on every read. It
    is read again a few times, then held, and the hash finder runs dry."""
    (tmp_path / "a.jpg").write_bytes(b"a")

    def _busy(_path):
        raise OSError(errno.EBUSY, "Device or resource busy")

    monkeypatch.setattr(ImageUtils, "calculate_hash_from_file_path", _busy)
    with Vault(image_root=str(tmp_path)) as vault:
        pic_id = _seed_picture(vault, str(tmp_path / "a.jpg"))
        registry = vault.db.unprocessable_images
        finder = MissingPixelShaFinder(vault.db)

        for _ in range(UnprocessableImageRegistry.TRANSIENT_MISS_LIMIT):
            assert not registry.is_suppressed(pic_id)
            task = finder.find_task()
            task.run()
            finder.on_task_complete(task, None)

        assert registry.is_suppressed(pic_id)
        assert finder.find_task() is None


@pytest.fixture
def registry_clock(monkeypatch):
    """The clock the registry reads, set by hand: ``registry_clock.now``."""
    clock = SimpleNamespace(now=1000.0)
    clock.monotonic = lambda: clock.now
    monkeypatch.setattr("pixlstash.utils.unprocessable_image_registry.time", clock)
    return clock


@pytest.mark.parametrize(
    ("held_for_s", "hashed"),
    [(20, True), (float("inf"), False)],
    ids=["freed-after-20-s", "never-freed"],
)
def test_the_tries_of_a_held_file_are_spread_over_time(
    tmp_path, monkeypatch, registry_clock, held_for_s, hashed
):
    """The planner sweeps again as soon as a task ends. Three reads in a row
    would all fail while a virus scanner or a sync tool holds a new file for a
    few seconds. The other pictures do not wait for it."""
    monkeypatch.setattr(PixelShaTask, "BATCH_SIZE", 1)
    for name in ("held.jpg", "other.jpg"):
        (tmp_path / name).write_bytes(name.encode())
    start = registry_clock.now
    read = ImageUtils.calculate_hash_from_file_path
    reads = []

    def _read(path):
        reads.append(os.path.basename(str(path)))
        if reads[-1] == "held.jpg" and registry_clock.now - start < held_for_s:
            raise _sharing_violation()
        return read(path)

    monkeypatch.setattr(ImageUtils, "calculate_hash_from_file_path", _read)
    with Vault(image_root=str(tmp_path)) as vault:
        held = _seed_picture(vault, str(tmp_path / "held.jpg"))
        _seed_picture(vault, str(tmp_path / "other.jpg"))
        finder = MissingPixelShaFinder(vault.db)

        while registry_clock.now - start < 120:
            task = finder.find_task()
            if task is None:
                registry_clock.now += 1
                continue
            task.run()
            finder.on_task_complete(task, None)

        assert reads == ["held.jpg", "other.jpg", "held.jpg", "held.jpg"]
        sha = vault.db.run_task(lambda session: session.get(Picture, held).pixel_sha)
        assert (sha is not None) is hashed
        assert vault.db.unprocessable_images.is_suppressed(held) is not hashed


def test_steps_that_fail_on_a_held_file_together_use_up_one_try(
    tmp_path, monkeypatch, registry_clock
):
    """Several steps can have a new picture in a batch while a program holds
    its file. Each would keep a "nothing here" value for good if its failed
    read were the third."""
    path = _write_corrupt_jpeg(tmp_path / "corrupt.jpg")

    def _open(file, *args, **kwargs):
        if os.path.basename(str(file)) == "corrupt.jpg":
            raise _sharing_violation()
        return open(file, *args, **kwargs)

    monkeypatch.setattr(
        "pixlstash.utils.unprocessable_image_registry.open", _open, raising=False
    )
    with Vault(image_root=str(tmp_path)) as vault:
        pic_id = _seed_picture(vault, path)
        pic = SimpleNamespace(
            id=pic_id, file_path=path, format="jpg", width=64, height=64
        )

        for step in (OrientationTask, QualityTask, TextScoreTask):
            step(vault.db, [pic])._run_task()

        def _values(session):
            picture = session.get(Picture, pic_id)
            quality = select(Quality.sharpness).where(Quality.picture_id == pic_id)
            return (
                picture.orientation,
                session.exec(quality).first(),
                picture.text_score,
            )

        assert vault.db.run_task(_values) == (None, None, None)
        # Some finders ask about one picture, others leave out the whole set.
        registry = vault.db.unprocessable_images
        for waits in (True, False):
            assert registry.is_suppressed(pic_id) is waits
            assert (pic_id in registry.active_suppressed_ids()) is waits
            registry_clock.now += registry.TRANSIENT_RETRY_PAUSES_S[0]


@pytest.mark.parametrize(
    ("failure", "held"),
    [
        (OSError(errno.EMFILE, "Too many open files"), False),
        (PermissionError(errno.EACCES, "Permission denied"), True),
    ],
    ids=["out-of-file-handles", "permission-denied"],
)
def test_an_embedding_read_is_retried_only_when_the_machine_failed(
    tmp_path, monkeypatch, failure, held
):
    """A read that fails for want of file handles says nothing about the file.
    The picture is not held, so it stays similarity work and is read again. A
    file the server may not read is held, as the hash stage holds it."""
    path = tmp_path / "a.png"
    path.write_bytes(b"a")
    real_open = Image.open

    def _open(fp, *args, **kwargs):
        if str(fp) == str(path):
            raise failure
        return real_open(fp, *args, **kwargs)

    monkeypatch.setattr(Image, "open", _open)
    with Vault(image_root=str(tmp_path)) as vault:
        pic_id = _seed_picture(vault, str(path))
        task = ImageEmbeddingTask(
            database=vault.db, clip_workflow=None, batch=[(pic_id, str(path))]
        )

        task._preload_images_task()
        task._process_preloaded(task._wait_for_preload())

        registry = vault.db.unprocessable_images
        assert registry.is_suppressed(pic_id) is held
        work = _fetch_work_ids(vault, registry.active_suppressed_ids())
        assert (pic_id in work) is not held


@pytest.mark.usefixtures("no_retry_pauses")
def test_an_embedding_read_that_keeps_failing_holds_the_picture_at_the_limit(
    tmp_path, monkeypatch
):
    """The embedding finder has no cursor, so a picture left to retry is picked
    again at once. Once the reads have failed the limit's number of times the
    picture is held, and the finder runs dry so a duplicate scan can start."""
    path = tmp_path / "a.png"
    path.write_bytes(b"a")
    real_open = Image.open

    def _open(fp, *args, **kwargs):
        if str(fp) == str(path):
            raise OSError(errno.EBUSY, "Device or resource busy")
        return real_open(fp, *args, **kwargs)

    monkeypatch.setattr(Image, "open", _open)
    engine = SimpleNamespace(
        clip_embedding_workflow=SimpleNamespace(suggested_batch_size=lambda: 1)
    )
    with Vault(image_root=str(tmp_path)) as vault:
        pic_id = _seed_picture(vault, str(path))
        registry = vault.db.unprocessable_images
        finder = MissingImageEmbeddingFinder(vault.db, lambda: engine)

        for _ in range(UnprocessableImageRegistry.TRANSIENT_MISS_LIMIT):
            assert not registry.is_suppressed(pic_id)
            task = finder.find_task()
            task._preload_images_task()
            task._process_preloaded(task._wait_for_preload())
            finder.on_task_complete(task, None)

        assert registry.is_suppressed(pic_id)
        assert finder.find_task() is None


@pytest.mark.usefixtures("no_retry_pauses")
def test_a_good_read_between_failed_reads_starts_the_count_again(tmp_path, monkeypatch):
    """A network mount that fails now and then fails a few reads of the same
    picture over a long session. Only failures with no good read between them
    hold it."""
    path = tmp_path / "a.png"
    Image.new("RGB", (4, 4)).save(path)
    real_open = Image.open
    reads_fail = True

    def _open(fp, *args, **kwargs):
        if reads_fail and str(fp) == str(path):
            raise OSError(errno.EIO, "Input/output error")
        return real_open(fp, *args, **kwargs)

    monkeypatch.setattr(Image, "open", _open)
    with Vault(image_root=str(tmp_path)) as vault:
        pic_id = _seed_picture(vault, str(path))

        def _read(*, fail):
            nonlocal reads_fail
            reads_fail = fail
            task = ImageEmbeddingTask(
                database=vault.db, clip_workflow=None, batch=[(pic_id, str(path))]
            )
            task._preload_images_task()
            if fail:
                task._process_preloaded(task._wait_for_preload())

        _read(fail=True)
        _read(fail=False)
        for _ in range(UnprocessableImageRegistry.TRANSIENT_MISS_LIMIT - 1):
            _read(fail=True)

        assert not vault.db.unprocessable_images.is_suppressed(pic_id)


def _sharing_violation() -> PermissionError:
    """What Windows raises opening a file another program keeps open."""
    exc = PermissionError(errno.EACCES, "The file is being used by another process")
    exc.winerror = 32
    return exc


@pytest.mark.parametrize(
    ("error", "transient"),
    [
        (OSError(errno.EMFILE, "Too many open files"), True),
        (OSError(errno.ENFILE, "Too many open files in system"), True),
        (OSError(errno.ENOMEM, "Cannot allocate memory"), True),
        (OSError(errno.EAGAIN, "Resource temporarily unavailable"), True),
        (OSError(errno.EINTR, "Interrupted system call"), True),
        (_sharing_violation(), True),
        (OSError(errno.EIO, "Input/output error"), True),
        (OSError(errno.ESTALE, "Stale file handle"), True),
        (OSError(errno.ETIMEDOUT, "Connection timed out"), True),
        (OSError(errno.EBUSY, "Device or resource busy"), True),
        (MemoryError(), True),
        (OSError("image file is truncated"), False),
        (Image.UnidentifiedImageError("cannot identify image file"), False),
        (Image.DecompressionBombError("image size exceeds limit"), False),
        (OSError(errno.ENOENT, "No such file or directory"), False),
        (OSError(errno.EACCES, "Permission denied"), False),
    ],
    ids=[
        "EMFILE",
        "ENFILE",
        "ENOMEM",
        "EAGAIN",
        "EINTR",
        "sharing-violation",
        "EIO",
        "ESTALE",
        "ETIMEDOUT",
        "EBUSY",
        "MemoryError",
        "decode-error",
        "UnidentifiedImageError",
        "DecompressionBombError",
        "ENOENT",
        "EACCES",
    ],
)
def test_a_read_error_is_transient_only_when_the_machine_or_mount_failed(
    error, transient
):
    """A flaky network mount, a busy file or memory pressure can clear without
    the file changing, so the picture is read again, a few times at most. A
    decode error carries no errno, and a missing or refused file stays so."""
    assert read_error_is_transient(error) is transient


def test_the_failed_read_counts_keep_to_the_registry_cap():
    """With the cap full, a further picture is not counted, so its read is
    retried every time rather than reaching the limit."""
    registry = UnprocessableImageRegistry(max_entries=2)
    busy = OSError(errno.EBUSY, "Device or resource busy")
    for pid in range(2):
        registry.retry_after_read_error(pid, f"{pid}.png", busy)

    retried = [
        registry.retry_after_read_error(2, "2.png", busy)
        for _ in range(registry.TRANSIENT_MISS_LIMIT)
    ]

    assert retried == [True] * registry.TRANSIENT_MISS_LIMIT


def test_a_shortage_of_file_handles_is_warned_about_once(caplog):
    """During a handle leak every read of every picture fails this way, pass
    after pass: one warning for the shortage, and one more for the next."""
    registry = UnprocessableImageRegistry()
    out_of_handles = OSError(errno.EMFILE, "Too many open files")
    caplog.set_level(logging.WARNING, logger=UnprocessableImageRegistry.__module__)

    def warnings():
        return [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]

    retried = [
        registry.retry_after_read_error(pid, f"{pid}.png", out_of_handles)
        for pid in (1, 2, 1)
    ]
    assert retried == [True, True, True]
    assert len(warnings()) == 1 and "1.png" in warnings()[0]

    registry.read_succeeded(3)
    registry.retry_after_read_error(2, "2.png", out_of_handles)
    assert len(warnings()) == 2 and "2.png" in warnings()[1]


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no named pipes on Windows")
@pytest.mark.parametrize("name", ["a.png", "a.gif"])
def test_the_embedding_stage_holds_a_named_pipe_without_reading_it(tmp_path, name):
    """Opening a named pipe to read waits for a writer, and the GPU worker
    waits for the embedding preload. A .gif is first opened to check for
    animation."""
    path = str(tmp_path / name)
    with Vault(image_root=str(tmp_path)) as vault, named_pipe(path) as freed:
        pic_id = _seed_picture(vault, path)
        task = ImageEmbeddingTask(
            database=vault.db, clip_workflow=None, batch=[(pic_id, path)]
        )

        task._preload_images_task()
        task._process_preloaded(task._wait_for_preload())

        assert freed == [], "the embedding stage opened the named pipe"
        assert vault.db.unprocessable_images.is_suppressed(pic_id)


@pytest.mark.parametrize(
    ("failure", "held"),
    [
        (OSError(errno.EMFILE, "Too many open files"), False),
        (PermissionError(errno.EACCES, "Permission denied"), True),
    ],
    ids=["out-of-file-handles", "permission-denied"],
)
def test_a_failed_load_holds_the_picture_only_when_the_file_can_be_read(
    tmp_path, monkeypatch, failure, held
):
    """The thumbnail, quality, drawn-face and colour stages get only a None back
    from their loader, so they cannot tell why it failed. The registry reads the
    file before it holds the picture, and a file the machine cannot open just
    now is tried again instead of being held for the session."""
    corrupt_path = _write_corrupt_jpeg(tmp_path / "corrupt.jpg")

    def _open(file, *args, **kwargs):
        if os.path.basename(str(file)) == "corrupt.jpg":
            raise failure
        return open(file, *args, **kwargs)

    monkeypatch.setattr(
        "pixlstash.utils.unprocessable_image_registry.open", _open, raising=False
    )
    with Vault(image_root=str(tmp_path)) as vault:
        pic_id = _seed_picture(vault, corrupt_path)
        finder = MissingThumbnailFinder(vault.db, vault.library_picture_path)
        task = finder.find_task()

        assert task._run_task() == {"changed_count": 0}

        assert vault.db.unprocessable_images.is_suppressed(pic_id) is held
        finder.on_task_complete(task, None)
        assert (finder.find_task() is None) is held


def test_the_hash_finder_builds_the_suppressed_set_outside_the_read(
    tmp_path, monkeypatch
):
    """Building the set stats every held file, which on a dropped network share
    waits for the mount to time out, so it must not hold the engine read lock."""
    with Vault(image_root=str(tmp_path)) as vault:
        db = vault.db
        registry = db.unprocessable_images
        reading = []
        built_while_reading = []
        real_read = db.run_immediate_read_task
        real_build = registry.active_suppressed_ids

        def _read(*args, **kwargs):
            reading.append(True)
            try:
                return real_read(*args, **kwargs)
            finally:
                reading.pop()

        def _build():
            built_while_reading.append(bool(reading))
            return real_build()

        monkeypatch.setattr(db, "run_immediate_read_task", _read)
        monkeypatch.setattr(registry, "active_suppressed_ids", _build)

        MissingPixelShaFinder(db).find_task()

        assert built_while_reading == [False]


def test_the_progress_counts_build_the_suppressed_set_outside_the_read(
    tmp_path, monkeypatch
):
    """The Tasks rows leave out the same held set, read on every progress poll."""
    with Vault(image_root=str(tmp_path)) as vault:
        db = vault.db
        registry = db.unprocessable_images
        reading = []
        built_while_reading = []
        real_read = db.run_immediate_read_task
        real_build = registry.active_suppressed_ids

        def _read(*args, **kwargs):
            reading.append(True)
            try:
                return real_read(*args, **kwargs)
            finally:
                reading.pop()

        def _build():
            built_while_reading.append(bool(reading))
            return real_build()

        monkeypatch.setattr(db, "run_immediate_read_task", _read)
        monkeypatch.setattr(registry, "active_suppressed_ids", _build)

        vault._build_worker_progress_snapshot()

        assert built_while_reading
        assert True not in built_while_reading


def _give_a_thumbnail(session, picture_id):
    session.get(Picture, picture_id).thumbnail_width = 64


def _give_a_face(session, picture_id):
    # The row face extraction writes when it finds no face: still a face row.
    session.add(Face(picture_id=picture_id, face_index=-1))


def _await_tagging(session, picture_id):
    _give_a_face(session, picture_id)
    session.add(Tag(tag=TAG_PENDING_SENTINEL, picture_id=picture_id))


def _give_a_text_score(session, picture_id):
    session.get(Picture, picture_id).text_score = 0.5


# Each query that leaves out the held set, with what a picture needs to be its
# work. A finder's query returns the pictures it picks, a counter's a number.
_HELD_SET_QUERIES = [
    pytest.param(
        None,
        lambda vault, session, held: ImageEmbeddingTask.fetch_work(
            session, aesthetic_disabled=True, suppressed_ids=held
        ),
        id="embedding-work",
    ),
    pytest.param(
        None,
        lambda vault, session, held: ImageEmbeddingTask.count_remaining(
            session, aesthetic_disabled=True, suppressed_ids=held
        ),
        id="embedding-count",
    ),
    pytest.param(
        _give_a_thumbnail,
        lambda vault, session, held: MissingColourSharesFinder.fetch_missing(
            session, 10, held
        ),
        id="colour-shares",
    ),
    pytest.param(
        _give_a_thumbnail,
        lambda vault, session, held: vault._count_missing_colour_shares(session, held),
        id="colour-shares-count",
    ),
    pytest.param(
        _give_a_face,
        lambda vault, session, held: MissingDrawnFaceFinder.fetch_missing(
            session, 10, held
        ),
        id="drawn-faces",
    ),
    pytest.param(
        _give_a_face,
        lambda vault, session, held: vault._count_missing_drawn_faces(session, held),
        id="drawn-faces-count",
    ),
    pytest.param(
        None,
        lambda vault, session, held: vault._count_missing_feature_extractions(
            session, held
        ),
        id="face-extraction-count",
    ),
    pytest.param(
        None,
        lambda vault, session, held: MissingFaceExtractionFinder.fetch_missing_features(
            session, 10, held
        ),
        id="face-extraction",
    ),
    pytest.param(
        None,
        lambda vault, session, _: MissingOrientationFinder(vault.db)._fetch_candidates(
            session, 10
        ),
        id="orientation",
    ),
    pytest.param(
        None,
        lambda vault, session, held: vault._count_missing_orientations(session, held),
        id="orientation-count",
    ),
    pytest.param(
        _await_tagging,
        lambda vault, session, held: MissingTagFinder.fetch_missing_tags(
            session, 10, held
        ),
        id="tags",
    ),
    pytest.param(
        None,
        lambda vault, session, held: MissingThumbnailFinder.fetch_missing(
            session, 10, held
        ),
        id="thumbnails",
    ),
    pytest.param(
        None,
        lambda vault, session, held: vault._count_missing_thumbnails(session, held),
        id="thumbnails-count",
    ),
    pytest.param(
        None,
        lambda vault, session, held: PixelShaTask.find_pictures_missing_pixel_sha(
            session, 10, held
        ),
        id="pixel-sha",
    ),
    pytest.param(
        None,
        lambda vault, session, held: QualityTask._find_pictures_missing_quality(
            session, 10, held
        ),
        id="quality",
    ),
    pytest.param(
        None,
        lambda vault, session, held: vault._count_missing_quality(session, held),
        id="quality-count",
    ),
    pytest.param(
        None,
        lambda vault, session, held: TextScoreTask.find_pictures_missing_text_score(
            session, 10, held
        ),
        id="text-score",
    ),
    pytest.param(
        None,
        lambda vault, session, held: vault._count_missing_text_score(session, held),
        id="text-score-count",
    ),
    pytest.param(
        None,
        lambda vault, session, held: (
            MissingDescriptionFinder._fetch_missing_descriptions(session, 10, held)
        ),
        id="description",
    ),
    pytest.param(
        None,
        lambda vault, session, held: vault._count_missing_descriptions(session, held),
        id="description-count",
    ),
    pytest.param(
        None,
        lambda vault, session, _: MissingComfyUIExtractionFinder(
            vault.db, vault.image_root
        )._fetch_candidates(session, 10),
        id="comfyui",
    ),
    pytest.param(
        None,
        lambda vault, session, held: vault._count_missing_comfyui_extraction(
            session, held
        ),
        id="comfyui-count",
    ),
    pytest.param(
        _give_a_text_score,
        lambda vault, session, _: MissingOcrFinder(
            vault.db, engine_getter=object
        )._fetch_candidates(session, 10),
        id="ocr",
    ),
    pytest.param(
        _give_a_text_score,
        lambda vault, session, held: vault._count_ocr_progress(session, held)[1],
        id="ocr-count",
    ),
]


@pytest.mark.parametrize("make_work, query", _HELD_SET_QUERIES)
def test_a_held_set_past_the_variable_limit_is_still_left_out(
    tmp_path, caplog, make_work, query
):
    """The registry holds up to 100 000 pictures, more than SQLite allows as
    variables in one statement, so the held set is not bound one id each."""
    with Vault(image_root=str(tmp_path / "library")) as vault:
        held = _seed_picture(vault, str(tmp_path / "held.jpg"))
        free = _seed_picture(vault, str(tmp_path / "free.jpg"))
        if make_work is not None:

            def _make_work(session):
                make_work(session, held)
                make_work(session, free)
                session.commit()

            vault.db.run_task(_make_work)
        registry = vault.db.unprocessable_images
        # Each mark logs a warning: 1,000 lines a case.
        caplog.set_level(logging.ERROR, logger=UnprocessableImageRegistry.__module__)
        for picture_id in (held, *range(free + 1, free + 1000)):
            registry.mark_unreachable(
                picture_id, str(tmp_path / "unmounted" / f"{picture_id}.jpg")
            )
        suppressed = registry.active_suppressed_ids()
        # The cap warning is silenced above, so a cap that refused marks would
        # pass unseen with a held set under the limit.
        assert len(suppressed) == 1000

        def _lower_limit(dbapi_conn, _record):
            dbapi_conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)

        def _run(session):
            found = query(vault, session, suppressed)
            return found if isinstance(found, int) else {row.id for row in found}

        event.listen(vault.db._engine, "connect", _lower_limit)
        try:
            vault.db._engine.dispose()
            found = vault.db.run_task(_run)
        finally:
            event.remove(vault.db._engine, "connect", _lower_limit)

        assert found == (1 if isinstance(found, int) else {free})


def test_the_tag_and_text_embedding_rows_leave_out_a_held_picture(tmp_path):
    with Vault(image_root=str(tmp_path / "library")) as vault:
        held = _seed_picture(vault, str(tmp_path / "held.jpg"))
        free = _seed_picture(vault, str(tmp_path / "free.jpg"))

        def _make_work(session):
            for picture_id in (held, free):
                _await_tagging(session, picture_id)
                session.add(Tag(tag="dog", picture_id=picture_id))
                session.get(Picture, picture_id).description = "A dog."
            session.commit()

        vault.db.run_task(_make_work)
        vault.db.unprocessable_images.mark_unreachable(
            held, str(tmp_path / "unmounted" / "held.jpg")
        )

        progress = vault._build_worker_progress_snapshot()

        assert progress[TaskType.TAGGER.value]["remaining"] == 1
        assert progress[TaskType.TAG_PREDICTION_BACKFILL.value]["remaining"] == 1
        assert progress[TaskType.TEXT_EMBEDDING.value]["remaining"] == 1


def _await_a_prompt_match(session, picture_id):
    picture = session.get(Picture, picture_id)
    picture.comfyui_positive_prompt = "a dog"
    picture.image_embedding = b"\x00"


def _come_due_for_a_layout_check(session, picture_id):
    session.get(Picture, picture_id).layout_check_due_at = 1.0


def _await_a_source_face_match(session, picture_id):
    session.get(Picture, picture_id).source_picture_id = picture_id
    session.add(Face(picture_id=picture_id, face_index=0, features=b"\x00"))


def _carry_a_face_from_another_pack(session, picture_id):
    session.add(
        Face(picture_id=picture_id, face_index=0, features=b"\x00", model_pack="other")
    )


# Rows counted with their finder's own selection, with what a picture needs to
# be that finder's work (None: a seeded picture already is).
_FINDER_COUNTED_ROWS = [
    pytest.param(TaskType.PIXEL_SHA, None, id="pixel-sha"),
    pytest.param(TaskType.PROMPT_MATCH, _await_a_prompt_match, id="prompt-match"),
    pytest.param(TaskType.LAYOUT_MOVE, _come_due_for_a_layout_check, id="layout-move"),
    pytest.param(
        TaskType.SOURCE_FACE_LIKENESS,
        _await_a_source_face_match,
        id="source-face-likeness",
    ),
    pytest.param(
        TaskType.FACE_MODEL_REFRESH,
        _carry_a_face_from_another_pack,
        id="face-model-refresh",
    ),
]


@pytest.mark.parametrize("task_type, make_work", _FINDER_COUNTED_ROWS)
def test_a_row_counts_what_its_finder_has_left(tmp_path, task_type, make_work):
    """A row with nothing left reads finished, so while its finder still has
    the free picture of these two, one of two is left."""
    with Vault(image_root=str(tmp_path / "library")) as vault:
        held = _seed_picture(vault, str(tmp_path / "held.jpg"))
        free = _seed_picture(vault, str(tmp_path / "free.jpg"))
        if make_work is not None:

            def _make_work(session):
                make_work(session, held)
                make_work(session, free)
                session.commit()

            vault.db.run_task(_make_work)
        vault.db.unprocessable_images.mark_unreachable(
            held, str(tmp_path / "unmounted" / "held.jpg")
        )

        row = vault._build_worker_progress_snapshot()[task_type.value]

        assert (row["current"], row["total"], row["remaining"]) == (1, 2, 1)


def test_a_held_picture_does_not_keep_the_backfill_from_draining(tmp_path):
    """A held picture is never scored, so the drain gate must not wait for it."""
    with Vault(image_root=str(tmp_path / "library")) as vault:
        held = _seed_picture(vault, str(tmp_path / "held.jpg"))
        scored = _seed_picture(vault, str(tmp_path / "scored.jpg"))

        def _score_one(session):
            for picture_id in (held, scored):
                session.get(Picture, picture_id).image_embedding = b"\x00" * 4
            session.get(Picture, scored).smart_score = 0.6
            session.commit()

        vault.db.run_task(_score_one)
        vault.db.unprocessable_images.mark_unreachable(
            held, str(tmp_path / "unmounted" / "held.jpg")
        )
        events = []
        vault.add_event_listener(lambda *event: events.append(event))

        vault._on_task_completed(
            SimpleNamespace(
                type="SmartScoreTask",
                status=TaskStatus.COMPLETED,
                result={"changed_count": 1, "persisted_ids": [scored]},
                params={"picture_ids": [scored]},
            ),
            None,
        )

        assert events == [
            (
                EventType.CHANGED_PICTURES,
                {"picture_ids": [scored], "fields": ["smart_score"]},
            )
        ]


class _ReadsOnlyFilesThatAreThere:
    """Leaves out a file it cannot open, as Florence does, and records what it
    was asked to read."""

    def __init__(self):
        self.asked: list[str] = []

    def read_text(self, paths):
        self.asked.extend(paths)
        return {path: [] for path in paths if os.path.isfile(path)}


@pytest.mark.parametrize("alone", [False, True], ids=["with-readable", "alone"])
@pytest.mark.parametrize(
    "held_by_another_stage", [False, True], ids=["first-to-fail", "already-held"]
)
def test_a_picture_on_an_unmounted_drive_is_held_and_not_read(
    unmounted_vault, tmp_path, held_by_another_stage, alone, request
):
    """Read text is stored once: the finder looks only for an unread picture.
    The picture is held before the read, so a batch wholly on the unplugged
    drive is not taken for the reader failing, and is never read."""
    vault, drive = unmounted_vault
    held_path = str(drive / f"ocr-{request.node.callspec.id}.jpg")
    held = _seed_picture(vault, held_path)
    if held_by_another_stage:
        assert vault.db.unprocessable_images.mark_unreachable(held, held_path)
    pictures = [SimpleNamespace(id=held, file_path=held_path)]
    if not alone:
        readable_path = str(tmp_path / "readable.jpg")
        with open(readable_path, "wb") as handle:
            handle.write(b"a picture")
        readable = _seed_picture(vault, readable_path)
        pictures.append(SimpleNamespace(id=readable, file_path=readable_path))
    reader = _ReadsOnlyFilesThatAreThere()

    OcrTask(vault.db, reader, pictures)._run_task()

    assert vault.db.unprocessable_images.is_suppressed(held)
    assert held_path not in reader.asked
    assert (
        vault.db.run_task(lambda session: session.get(Picture, held).ocr_text) is None
    )


def test_a_picture_is_held_by_its_library_folder_as_the_purge_judges_it(tmp_path):
    """A file deleted from a library folder that is there is not held, even
    when it was the only file in its folder: the purge removes its row. A
    picture under a library folder that is gone is held until it is back."""
    library = tmp_path / "library"
    with Vault(image_root=str(library)) as vault:
        (library / "emptied").mkdir()
        assert not vault.db.unprocessable_images.mark_unreachable(
            1, str(library / "emptied" / "a.jpg")
        )

    drive = tmp_path / "drive"
    registry = UnprocessableImageRegistry()
    registry.use_library_locations(lambda: ((str(drive),), ()))
    assert registry.mark_unreachable(2, str(drive / "sub" / "b.jpg"))
    assert registry.is_suppressed(2)
    drive.mkdir()
    (drive / "c.jpg").write_bytes(b"c")
    assert not registry.is_suppressed(2)


def test_a_video_gone_from_disk_is_not_warned_about(tmp_path, caplog):
    """A missing file is routine; only a file that is not a regular one warns."""
    path = str(tmp_path / "gone.mp4")
    with caplog.at_level(logging.DEBUG):
        cap = VideoUtils.open_capture(path)
    assert not cap.isOpened()
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING], caplog.text
    assert any(path in r.getMessage() for r in caplog.records), caplog.text
