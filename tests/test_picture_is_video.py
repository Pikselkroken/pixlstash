"""Tests for Picture.is_video persistence and fetch_best_picture_id behavior.

Every test here drives the real production code path, because the flag is only
ever wrong in production code:

1. The import ctor (``ImageUtils.create_picture_from_bytes``) sets the flag from
   PIL decode success/failure -- asserted in *both* directions, since the Python
   field default is ``False`` and a still-image-only test passes with the
   classification deleted.
2. The reference-folder scan (``ReferenceFolderScanTask._build_picture``) sets it
   from the file extension -- the second writer of the column.
3. Migration 0096 backfills it from ``file_path``, run as a real Alembic upgrade
   over a seeded pre-0096 database. Pasting the migration's ``UPDATE`` into the
   test body would only assert that SQLite's ``LIKE`` works.
4. ``fetch_best_picture_id`` prefers still images over higher-scored videos,
   exercised through ``GET /characters/{id}/thumbnail``. That function is a
   closure inside the route handler and cannot be imported, so the route is the
   only way to run it; it decides the value written into the thumbnail cache's
   metadata sidecar, which is what the test reads back.
"""

import contextlib
import gc
import glob
import json
import logging
import os
import sqlite3
import tempfile
from io import BytesIO

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from PIL.PngImagePlugin import PngInfo
from sqlalchemy import text
from sqlmodel import Session, select

from pixlstash.db_models import Face, Picture
from pixlstash.image_loading_dataset_prepper import ImageLoadingDatasetPrepper
from pixlstash.server import Server
from pixlstash.services.folder_structure_commit_service import _build_managed_picture
from pixlstash.services.library_settings_service import CaptionReadPlan
from pixlstash.tasks.reference_folder_scan_task import ReferenceFolderScanTask
from pixlstash.utils.image_processing.face_utils import FaceUtils
from pixlstash.utils.image_processing.image_utils import ImageUtils
from pixlstash.utils.image_processing.orientation import read_orientation
from pixlstash.utils.image_processing.video_utils import VideoUtils
from pixlstash.utils.likeness.likeness_parameter_utils import LikenessParameterUtils
from pixlstash.utils.unprocessable_image_registry import UnprocessableImageRegistry
from pixlstash.vault import Vault
from tests.cmyk_vectors import assert_shows_through_profile, cmyk_picture, cmyk_profile
from tests.utils import (
    MIGRATIONS_DIR,
    insert_minimal_row,
    named_pipe,
    run_alembic,
    upload_pictures_and_wait,
)


class _FakeVideoCapture:
    """Stand-in for ``cv2.VideoCapture`` that yields a single black frame.

    Mirrors ``tests/test_picture_plugins.py``. The branch under test is selected
    by PIL *failing* to decode the bytes, so undecodable bytes are the genuine
    trigger and are passed unmodified; the fake only supplies the frame the
    thumbnail step then needs, which keeps a binary video fixture out of the
    repository.
    """

    def __init__(self, *_args):
        self._read = False

    def read(self):
        if self._read:
            return False, None
        self._read = True
        return True, np.zeros((32, 48, 3), dtype=np.uint8)

    def get(self, _prop):
        return 0.0

    def release(self):
        return None


@pytest.fixture
def png_pillow_refuses(monkeypatch) -> bytes:
    """A 64x64 PNG that ``Image.open`` refuses as a decompression bomb, with
    Pillow's pixel limit lowered to keep the file small. ``cv2.VideoCapture``
    is faked so that the video branch, if reached, hands back a frame."""
    buffer = BytesIO()
    Image.new("RGB", (64, 64)).save(buffer, "PNG")
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 1000)
    monkeypatch.setattr(
        "pixlstash.utils.image_processing.image_utils.cv2.VideoCapture",
        _FakeVideoCapture,
    )
    return buffer.getvalue()


class TestPictureIsVideoImport:
    """Test the import path sets is_video flag correctly."""

    def test_still_image_sets_is_video_false(self, tmp_path):
        """An imported still image (jpg) gets is_video=False."""
        # Create a minimal JPEG in memory
        from PIL import Image

        img = Image.new("RGB", (100, 100), color="red")
        img_bytes = BytesIO()
        img.save(img_bytes, format="JPEG")
        img_bytes.seek(0)

        # Import the picture
        pic = ImageUtils.create_picture_from_bytes(
            image_root_path=str(tmp_path),
            image_bytes=img_bytes.getvalue(),
            picture_uuid="test.jpg",
        )

        assert pic.is_video is False, "Still image should have is_video=False"

    def test_video_bytes_set_is_video_true(self, tmp_path, monkeypatch):
        """An imported video gets is_video=True.

        This is the direction the Python field default cannot fake: without the
        ``is_video=`` argument on the ``Picture(...)`` constructor the record
        comes back ``False`` here, which is exactly the classification bug the
        column exists to prevent.
        """
        monkeypatch.setattr(
            "pixlstash.utils.image_processing.image_utils.cv2.VideoCapture",
            _FakeVideoCapture,
        )

        pic = ImageUtils.create_picture_from_bytes(
            image_root_path=str(tmp_path),
            image_bytes=b"not-a-decodable-image",
            picture_uuid="clip.mp4",
        )

        assert pic.is_video is True, "Video should have is_video=True"
        assert pic.format == "MP4"

    def test_a_video_named_only_by_its_source_keeps_its_container(
        self, tmp_path, monkeypatch
    ):
        """The staged and watch-folder imports pass no ``picture_uuid``, so the
        source's name is all that says what the bytes are. A WebM stored as
        ``.mp4`` is exported as one."""
        monkeypatch.setattr(
            "pixlstash.utils.image_processing.image_utils.cv2.VideoCapture",
            _FakeVideoCapture,
        )

        pic = ImageUtils.create_picture_from_bytes(
            image_root_path=str(tmp_path),
            image_bytes=b"not-a-decodable-image",
            original_file_name="Clip.WebM",
        )

        assert (pic.format, os.path.splitext(pic.file_path)[1]) == ("WEBM", ".webm")

    @pytest.mark.parametrize("itxt", [False, True], ids=["zTXt", "iTXt"])
    def test_a_png_with_a_text_chunk_over_pillows_limit_is_imported_as_a_picture(
        self, tmp_path, caplog, itxt
    ):
        """A generation tool can write a workflow that decompresses past
        Pillow's 1 MiB text limit. Only that chunk is skipped."""
        info = PngInfo()
        if itxt:
            info.add_itxt("workflow", "w" * (2 << 20), zip=True)
        else:
            info.add_text("workflow", "w" * (2 << 20), zip=True)
        info.add_text("prompt", '{"1": {}}')
        buffer = BytesIO()
        Image.new("RGB", (48, 32)).save(buffer, "PNG", pnginfo=info)

        with caplog.at_level(logging.WARNING):
            pic = ImageUtils.create_picture_from_bytes(
                image_root_path=str(tmp_path),
                image_bytes=buffer.getvalue(),
                original_file_name="large-workflow.png",
            )

        stored = str(tmp_path / pic.file_path)
        assert (pic.is_video, pic.format, pic.width, pic.height) == (
            False,
            "PNG",
            48,
            32,
        )
        assert ImageUtils.extract_embedded_metadata(stored)["png"] == {
            "prompt": '{"1": {}}'
        }
        assert any(
            stored in r.getMessage() and "'workflow'" in r.getMessage()
            for r in caplog.records
            if r.levelno == logging.WARNING
        ), "expected a warning naming the file and the skipped chunk"

    def test_a_picture_pillow_refuses_as_too_large_is_not_imported_as_a_video(
        self, tmp_path, png_pillow_refuses
    ):
        """FFmpeg, behind the video branch, has no pixel limit of its own and
        would decode the whole picture."""
        with pytest.raises(ValueError, match="decompression bomb"):
            ImageUtils.create_picture_from_bytes(
                image_root_path=str(tmp_path),
                image_bytes=png_pillow_refuses,
                picture_uuid="picture.png",
            )


def test_the_bgr_loader_reads_a_picture_under_pillows_limit(tmp_path, monkeypatch):
    """Skin detailing reads its picture through this loader."""
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 1000)
    path = tmp_path / "picture.png"
    Image.new("RGB", (40, 20), (255, 0, 0)).save(path)

    bgr = ImageUtils.load_image_or_video_bgr(str(path))

    assert bgr.shape == (20, 40, 3)
    assert bgr[0, 0].tolist() == [0, 0, 255]


def test_the_bgr_loader_decodes_the_picture_pillow_checked(tmp_path, monkeypatch):
    """No file that two parsers read at different sizes has been built, so an
    OpenCV read answering a larger picture stands in for one."""
    path = tmp_path / "picture.png"
    Image.new("RGB", (40, 20), (255, 0, 0)).save(path)
    monkeypatch.setattr(
        cv2, "imread", lambda *_args: np.zeros((200, 400, 3), dtype=np.uint8)
    )

    bgr = ImageUtils.load_image_or_video_bgr(str(path))

    assert bgr.shape == (20, 40, 3)
    assert bgr[0, 0].tolist() == [0, 0, 255]


def test_the_bgr_loader_reads_a_grey_picture_as_colour(tmp_path):
    """Grey with alpha: OpenCV's colour conversion copies a lone grey channel
    to three, but refuses two channels."""
    path = tmp_path / "grey.png"
    Image.new("LA", (40, 20), (77, 255)).save(path)

    bgr = ImageUtils.load_image_or_video_bgr(str(path))

    assert bgr.shape == (20, 40, 3)
    assert bgr[0, 0].tolist() == [77, 77, 77]


def test_the_bgr_loader_scales_a_16_bit_picture_to_8_bits(tmp_path):
    """Pillow's convert to RGB clips a 16-bit grey picture at 255, so these
    values would read as [0, 255, 255, 255, 255, 255]. The loader keeps each
    value's high byte, as OpenCV's own read of the file does."""
    path = tmp_path / "grey16.png"
    values = np.array([[0, 255, 256, 4096, 32768, 65535]], dtype=np.uint16)
    assert cv2.imwrite(str(path), values)
    with Image.open(path) as img:
        assert img.mode == "I;16"

    bgr = ImageUtils.load_image_or_video_bgr(str(path))

    assert bgr.shape == (1, 6, 3)
    for channel in range(3):
        assert bgr[..., channel].tolist() == [[0, 0, 1, 16, 128, 255]]


@pytest.mark.parametrize(
    "load",
    [
        ImageUtils.load_image_or_video,
        lambda path: ImageUtils.load_image_or_video_bgr(path)[..., ::-1],
    ],
    ids=["load_image_or_video", "load_image_or_video_bgr"],
)
def test_a_loader_reads_a_cmyk_picture_through_its_colour_profile(tmp_path, load):
    """A remade thumbnail, a plugin edit and skin detailing read the picture
    through these loaders, so a CMYK picture must come out in the colours its
    embedded profile gives, as the lightbox shows it."""
    profile = cmyk_profile()
    data = cmyk_picture(profile)
    path = tmp_path / "print.jpg"
    path.write_bytes(data)

    assert_shows_through_profile(load(str(path)), data, profile)


def test_a_cmyk_picture_whose_profile_does_not_read_loads_plainly(tmp_path, caplog):
    """A profile lcms cannot read gives the plain conversion, and a warning
    that names the file."""
    path = tmp_path / "print.jpg"
    path.write_bytes(cmyk_picture(b"not an ICC profile"))
    with Image.open(path) as img:
        plain = np.array(img.convert("RGB"))

    with caplog.at_level(
        logging.WARNING, logger="pixlstash.utils.image_processing.colour_profile"
    ):
        loaded = ImageUtils.load_image_or_video(str(path))

    assert np.array_equal(loaded, plain)
    assert any(
        record.levelno == logging.WARNING and str(path) in record.getMessage()
        for record in caplog.records
    ), "expected a warning naming the picture"


@pytest.mark.parametrize(
    "load",
    [
        ImageUtils.load_image_or_video,
        ImageUtils.load_image_or_video_bgr,
        lambda path: ImageUtils.load_image_reduced(path, 256),
        ImageUtils.load_metadata,
        lambda path: FaceUtils.load_and_crop_square_image_with_face(path, [0, 0, 8, 8]),
    ],
    ids=[
        "load_image_or_video",
        "load_image_or_video_bgr",
        "load_image_reduced",
        "load_metadata",
        "face_crop",
    ],
)
def test_a_loader_reads_no_frame_from_a_picture_pillow_refuses_as_too_large(
    tmp_path, png_pillow_refuses, load
):
    """A reference-folder scan indexes such a picture without decoding it, so
    the loaders meet it too. Bytes Pillow cannot identify still go to the
    video branch."""
    refused = tmp_path / "picture.png"
    refused.write_bytes(png_pillow_refuses)
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"not-a-decodable-image")

    assert load(str(refused)) is None
    assert load(str(clip)) is not None


@pytest.mark.parametrize(
    "load",
    [
        ImageUtils.load_image_or_video_bgr,
        lambda path: ImageUtils.load_image_bgr_reduced(path, 256)[0],
    ],
    ids=["load_image_or_video_bgr", "load_image_bgr_reduced"],
)
def test_a_bgr_loader_warns_of_a_picture_pillow_refuses_as_too_large(
    tmp_path, png_pillow_refuses, caplog, load
):
    """The other loaders warn of it too; their callers skip the picture
    without saying why."""
    refused = tmp_path / "picture.png"
    refused.write_bytes(png_pillow_refuses)

    with caplog.at_level(
        logging.WARNING, logger="pixlstash.utils.image_processing.image_utils"
    ):
        assert load(str(refused)) is None

    assert any(
        record.levelno == logging.WARNING and str(refused) in record.getMessage()
        for record in caplog.records
    ), "expected a warning naming the refused picture"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no named pipes on Windows")
def test_a_reader_does_not_open_a_named_pipe_at_a_picture_path(tmp_path):
    """Opening a named pipe to read waits for a writer, so one at a picture's
    path would hold a picture route or a background task for good."""
    path = str(tmp_path / "picture.png")

    with named_pipe(path) as freed:
        read = [
            ImageUtils.load_image_or_video(path),
            ImageUtils.load_image_reduced(path, 256),
            ImageUtils.load_image_bgr_reduced(path, 256)[0],
            ImageUtils.extract_embedded_metadata(path),
            VideoUtils.extract_embedded_metadata(path),
            ImageUtils.frame_count(path),
            ImageUtils.load_metadata(path),
            read_orientation(path),
            VideoUtils.open_capture(path).isOpened(),
            VideoUtils.extract_representative_video_frames(path),
            UnprocessableImageRegistry().mark_unprocessable(1, path),
            LikenessParameterUtils.compute_phash_from_file_static(path, None),
            LikenessParameterUtils.compute_created_at_from_file_static(path, None),
        ]

    assert freed == [], "a reader opened the named pipe"
    assert read == [
        None,
        None,
        None,
        {},
        {},
        None,
        None,
        1,
        False,
        [],
        True,
        None,
        None,
    ]


def test_opening_a_missing_video_logs_no_warning(tmp_path, caplog):
    """A missing video, such as one on an unplugged drive, is a capture that
    does not open, which callers handle, not a warning on each read."""
    path = str(tmp_path / "gone.mp4")

    with caplog.at_level(logging.DEBUG):
        opened = VideoUtils.open_capture(path).isOpened()

    assert opened is False
    assert [r.levelname for r in caplog.records if path in r.getMessage()] == ["DEBUG"]


def _write_clip(path, side: int) -> str:
    writer = cv2.VideoWriter(
        str(path), cv2.VideoWriter_fourcc(*"MJPG"), 10, (side, side)
    )
    for i in range(4):
        writer.write(np.full((side, side, 3), i * 60, dtype=np.uint8))
    writer.release()
    return str(path)


@pytest.mark.parametrize(
    "reads_a_frame",
    [
        lambda path: VideoUtils.read_first_video_frame_bgr(path) is not None,
        lambda path: bool(VideoUtils.extract_video_frames(path)),
        lambda path: bool(VideoUtils.extract_storyboard_frames(path, 2)),
        lambda path: ImageUtils.load_metadata(path) is not None,
        lambda path: (
            FaceUtils.load_and_crop_square_image_with_face(path, [0, 0, 8, 8])
            is not None
        ),
        lambda path: ImageLoadingDatasetPrepper([path])[0] is not None,
    ],
    ids=[
        "first_frame",
        "video_frames",
        "storyboard",
        "load_metadata",
        "face_crop",
        "tagger_dataset",
    ],
)
def test_no_frame_is_read_from_a_video_larger_than_pillow_allows_a_picture(
    tmp_path, monkeypatch, reads_a_frame
):
    """FFmpeg decodes a frame of whatever size the file declares, and a
    reference-folder video never goes through Pillow."""
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 1000)
    within = _write_clip(tmp_path / "within.avi", 32)
    over = _write_clip(tmp_path / "over.avi", 64)

    assert reads_a_frame(within)
    assert not reads_a_frame(over)


class TestIsVideoColumnShape:
    """Pin the column as NOT NULL DEFAULT 0.

    This is a correctness constraint, not style. SQLite sorts NULL FIRST, so a
    nullable ``is_video`` lets a row of unknown type outrank a genuine still
    image in ``fetch_best_picture_id`` -- something the CASE this column
    replaced could never do, since it only ever yielded 0 or 1. A NULL would
    also slip past the ``is_video = 0`` guard in migration 0096 and never be
    classified. Both regressions are silent, so assert the schema directly.
    """

    def test_column_is_not_nullable_with_server_default(self):
        column = Picture.__table__.c["is_video"]
        assert column.nullable is False
        assert column.server_default is not None
        assert column.server_default.arg == "0"

    def test_a_row_inserted_without_the_flag_is_false_not_null(self, tmp_path):
        """The DB default, not just the Python default, classifies a bare row."""
        with Vault(image_root=str(tmp_path)) as vault:

            def insert_bare_row(session: Session):
                # Deliberately bypasses the ORM default so the server default is
                # what is under test.
                session.execute(
                    text(
                        "INSERT INTO picture (file_path, deleted) "
                        "VALUES ('/x/plain.jpg', 0)"
                    )
                )
                session.commit()
                return session.exec(
                    select(Picture.is_video).where(Picture.file_path == "/x/plain.jpg")
                ).one()

            assert vault.db.run_task(insert_bare_row) is False


class TestReferenceFolderScanIsVideo:
    """The reference-folder scan is the second writer of the column.

    Files indexed in place never go through ``create_picture_from_bytes``, so
    ``_build_picture`` classifies them itself from the extension. Without these
    tests that call site has no coverage at all and its ``is_video=`` argument
    can be deleted silently.
    """

    @staticmethod
    def _build(tmp_path, file_name, contents):
        folder_dir = tmp_path / "refs"
        folder_dir.mkdir()
        target = folder_dir / file_name
        target.write_bytes(contents)

        with Vault(image_root=str(tmp_path / "images")) as vault:
            task = ReferenceFolderScanTask(
                vault.db, 1, str(folder_dir), str(folder_dir)
            )
            # `_run_task` loads the folder's caption plan before any build;
            # this calls the builder alone, so it sets a reference folder's.
            task._caption_plan = CaptionReadPlan(None, None, False)
            return task._build_picture(str(target), "sha-for-test", 1)

    def test_scan_marks_a_video_file(self, tmp_path):
        """A .mp4 found on disk is indexed as a video, with its format: the
        lightbox and grid build no URL for a video without one."""
        pic = self._build(tmp_path, "clip.mp4", b"not-a-decodable-image")
        assert pic.is_video is True
        assert pic.format == "MP4"

    def test_scan_marks_a_still_image(self, tmp_path):
        """A .png found on disk is not."""
        from PIL import Image

        buf = BytesIO()
        Image.new("RGB", (64, 64), color="blue").save(buf, format="PNG")
        pic = self._build(tmp_path, "still.png", buf.getvalue())
        assert pic.is_video is False


def test_local_import_stores_a_video_with_its_format(tmp_path):
    """A folder import indexes files in place too, so it stores a video's
    format itself; the lightbox and grid build no URL for a video without one."""
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"not-a-decodable-image")
    pic = _build_managed_picture(str(clip), "clip.mp4", str(tmp_path))
    assert (pic.is_video, pic.format) == (True, "MP4")


# ---------------------------------------------------------------------------
# 0096 - picture.is_video backfill
# ---------------------------------------------------------------------------

_REVISION_BEFORE_IS_VIDEO = "0095_add_finder_partial_indexes"

# Rows seeded at 0095, all left at the column default, plus the value the
# backfill must produce for each.
_BACKFILL_CASES = {
    "2024/01/15/clip.mp4": 1,
    "2024/01/15/CLIP.MOV": 1,
    "2024/01/15/still.jpg": 0,
}

# Classified True at import despite an extension the backfill does not know.
# The ``is_video = 0`` guard has to leave it alone, or a replay would undo a
# correct runtime classification.
_RUNTIME_CLASSIFIED_PATH = "2024/01/15/odd_extension.bin"


@pytest.fixture(scope="module")
def backfilled_is_video():
    """Seed a pre-0096 database, run the real migration, return the results.

    Alembic is driven exactly as ``tests/test_migrations.py`` drives it for
    0051/0075/0087/0090: step to the revision before the one under test, seed,
    then upgrade to head. Module-scoped because the upgrade is a subprocess and
    every case can be read off one run.
    """
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "test_vault.db")
        db_url = f"sqlite:///{db_path}"

        stepped = run_alembic(
            ["upgrade", _REVISION_BEFORE_IS_VIDEO], db_url, MIGRATIONS_DIR
        )
        assert stepped.returncode == 0, (
            f"upgrade to {_REVISION_BEFORE_IS_VIDEO} failed:\n"
            f"stdout: {stepped.stdout}\nstderr: {stepped.stderr}"
        )

        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            conn.execute("PRAGMA foreign_keys = OFF")
            for row_id, file_path in enumerate(_BACKFILL_CASES, start=1):
                insert_minimal_row(conn, "picture", id=row_id, file_path=file_path)
            insert_minimal_row(
                conn,
                "picture",
                id=99,
                file_path=_RUNTIME_CLASSIFIED_PATH,
                is_video=1,
            )
            conn.commit()
            seeded = dict(conn.execute("SELECT file_path, is_video FROM picture"))

        # Nothing may be classified before the migration runs, or the assertions
        # below would pass without it.
        assert seeded == {
            **dict.fromkeys(_BACKFILL_CASES, 0),
            _RUNTIME_CLASSIFIED_PATH: 1,
        }, f"seed state is not pre-migration: {seeded}"

        result = run_alembic(["upgrade", "head"], db_url, MIGRATIONS_DIR)
        assert result.returncode == 0, (
            f"alembic upgrade head failed:\n"
            f"stdout: {result.stdout}\nstderr: {result.stderr}"
        )

        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            yield dict(conn.execute("SELECT file_path, is_video FROM picture"))


class TestMigrationBackfill:
    """Test migration 0096 backfills is_video from file_path extension."""

    def test_backfill_mp4_extension(self, backfilled_is_video):
        """Pictures with .mp4 extension get is_video=1 from the backfill."""
        assert backfilled_is_video["2024/01/15/clip.mp4"] == 1

    def test_backfill_uppercase_extension(self, backfilled_is_video):
        """UPPER-CASE extensions are also matched (the UPDATE lower()s the path)."""
        assert backfilled_is_video["2024/01/15/CLIP.MOV"] == 1

    def test_backfill_still_image_unchanged(self, backfilled_is_video):
        """Still-image extensions are not changed by the backfill."""
        assert backfilled_is_video["2024/01/15/still.jpg"] == 0

    def test_backfill_does_not_clobber_a_runtime_classification(
        self, backfilled_is_video
    ):
        """A row already True keeps its value -- the ``is_video = 0`` guard."""
        assert backfilled_is_video[_RUNTIME_CLASSIFIED_PATH] == 1


# ---------------------------------------------------------------------------
# fetch_best_picture_id, via GET /characters/{id}/thumbnail
# ---------------------------------------------------------------------------


def _setup():
    """Start a real Server with a logged-in client (mirrors the thumbnail tests)."""
    temp_dir = tempfile.TemporaryDirectory()
    image_root = os.path.join(temp_dir.name, "images")
    os.makedirs(image_root, exist_ok=True)
    server_config_path = os.path.join(temp_dir.name, "server-config.json")
    with open(server_config_path, "w") as handle:
        handle.write(json.dumps({"port": 8000}))
    server = Server(server_config_path)
    client = TestClient(server.api)
    resp = client.post(
        "/login", json={"username": "testuser", "password": "testpassword"}
    )
    assert resp.status_code == 200, resp.text
    return temp_dir, client, server


def _import_one_picture(client):
    """Import a real still image so the route has a file it can actually crop."""
    candidates = sorted(
        glob.glob(os.path.join(os.path.dirname(__file__), "..", "pictures", "*.png"))
    )
    assert candidates, "No test images found in pictures/ directory"
    path = candidates[0]
    with open(path, "rb") as image_file:
        import_resp = upload_pictures_and_wait(
            client, [("file", (os.path.basename(path), image_file, "image/png"))]
        )
    return import_resp["results"][0]["picture_id"]


def _add_rival_picture(server, *, file_path, is_video, score, pixel_sha):
    """Insert a competing Picture row and return its id."""

    def _add(session: Session):
        pic = Picture(
            file_path=file_path,
            format="MP4" if is_video else "PNG",
            width=64,
            height=64,
            size_bytes=1024,
            is_video=is_video,
            score=score,
            pixel_sha=pixel_sha,
        )
        session.add(pic)
        session.commit()
        return pic.id

    return server.vault.db.run_task(_add)


def _score_and_link(server, char_id, entries):
    """Set each picture's score and attach it to the character with a face.

    ``entries`` is an ordered list of ``(picture_id, score)``, linked in that
    order.
    """

    def _apply(session: Session):
        for face_index, (picture_id, score) in enumerate(entries):
            pic = session.get(Picture, picture_id)
            pic.score = score
            session.add(pic)
            session.add(
                Face(
                    picture_id=picture_id,
                    frame_index=0,
                    # Away from 0 so an asynchronously detected face cannot hit
                    # the (picture_id, frame_index, face_index) unique index.
                    face_index=5 + face_index,
                    character_id=char_id,
                    bbox=[0, 0, 64, 64],
                )
            )
        session.commit()

    server.vault.db.run_task(_apply)


def _cached_best_picture_id(server, char_id):
    """Read back the picture id ``fetch_best_picture_id`` chose.

    The route writes its result into the thumbnail cache's metadata sidecar, so
    this is the handler's own answer, not a re-derivation of it.
    """
    meta_path = os.path.join(
        server.vault.image_root,
        "tmp",
        "face_thumbnails",
        f"character_{char_id}.json",
    )
    assert os.path.isfile(meta_path), f"No thumbnail metadata written at {meta_path}"
    with open(meta_path, "r", encoding="utf-8") as handle:
        return json.load(handle)["picture_id"]


class TestFetchBestPictureId:
    """Test fetch_best_picture_id prefers still images over videos.

    ``fetch_best_picture_id`` is a closure inside ``get_character_field_by_id``
    (``pixlstash/routes/characters.py``) and cannot be imported, so these tests
    call it the only way it can be called: through the route.
    """

    def test_prefers_still_image_over_higher_scored_video(self):
        """A still image wins even when a video scores higher."""
        temp_dir, client, server = _setup()
        try:
            still_id = _import_one_picture(client)
            video_id = _add_rival_picture(
                server,
                file_path="2024/01/15/video.mp4",
                is_video=True,
                score=100,
                pixel_sha="video-sha",
            )
            char_id = client.post("/characters", json={"name": "Mixed"}).json()[
                "character"
            ]["id"]
            _score_and_link(server, char_id, [(still_id, 50), (video_id, 100)])

            resp = client.get(f"/characters/{char_id}/thumbnail")
            assert resp.status_code == 200, resp.text

            assert _cached_best_picture_id(server, char_id) == still_id, (
                "the ordering must put is_video ascending first, so the "
                "lower-scored still image outranks the higher-scored video"
            )
        finally:
            server.close()
            temp_dir.cleanup()
            gc.collect()

    def test_prefers_higher_scored_still_image(self):
        """Between two still images, the higher score wins."""
        temp_dir, client, server = _setup()
        try:
            low_id = _import_one_picture(client)

            def _path_of(session: Session):
                return session.get(Picture, low_id).file_path

            # Same file on disk, so whichever row the generation half picks can
            # always be cropped; only the ordering result is under test.
            high_id = _add_rival_picture(
                server,
                file_path=server.vault.db.run_task(_path_of),
                is_video=False,
                score=100,
                pixel_sha="still-sha",
            )
            char_id = client.post("/characters", json={"name": "Stills"}).json()[
                "character"
            ]["id"]
            _score_and_link(server, char_id, [(low_id, 50), (high_id, 100)])

            resp = client.get(f"/characters/{char_id}/thumbnail")
            assert resp.status_code == 200, resp.text

            assert _cached_best_picture_id(server, char_id) == high_id, (
                "with is_video equal, score must decide"
            )
        finally:
            server.close()
            temp_dir.cleanup()
            gc.collect()
