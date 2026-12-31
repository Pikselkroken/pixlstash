import asyncio
import logging
import os
import struct
import subprocess
import sys
import tempfile
import threading
import time
import cv2
import numpy as np
import piexif
import pytest
from pathlib import Path
from types import SimpleNamespace

from datetime import datetime, timezone
from io import BytesIO

from fastapi.testclient import TestClient
from PIL import ExifTags, Image, PngImagePlugin
from sqlmodel import Session, select

from pixlstash.db_models import make_description_sentinel
from pixlstash.db_models.picture_set import PictureSet, PictureSetMember
from pixlstash.utils.image_processing import ffmpeg_utils
from pixlstash.utils.image_processing import image_utils as image_utils_module
from pixlstash.utils.image_processing.image_utils import ImageUtils
from pixlstash.utils.image_processing.video_utils import VideoUtils
from pixlstash.server import Server
from pixlstash.services import plugin_service
from pixlstash.services.library_generation_coordinator import (
    LibraryGenerationCoordinator,
)
from tests.utils import exif_that_does_not_write_back, quiesce_background_work
from tests.test_video_derivatives import (
    _VARIABLE_RATES,
    _Untimed,
    _shade,
    _write_variable_rate_clip,
)

API_PREFIX = "/api/v1"


def _make_png_bytes(color: tuple[int, int, int]) -> bytes:
    img = Image.new("RGB", (24, 24), color=color)
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_picture_plugins_list_and_run_colour_filter():
    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = os.path.join(temp_dir, "server_config.json")
        with Server(server_config_path=server_config_path) as server:
            client = TestClient(server.api)
            login_resp = client.post(
                f"{API_PREFIX}/login",
                json={"username": "testuser", "password": "testpassword"},
            )
            assert login_resp.status_code == 200

            img_a = _make_png_bytes((255, 40, 40))
            img_b = _make_png_bytes((40, 255, 40))

            def add_pictures(session: Session):
                first = ImageUtils.create_picture_from_bytes(
                    image_root_path=server.vault.image_root,
                    image_bytes=img_a,
                )
                second = ImageUtils.create_picture_from_bytes(
                    image_root_path=server.vault.image_root,
                    image_bytes=img_b,
                )
                now = datetime.now(timezone.utc)
                first.imported_at = now
                second.imported_at = now
                session.add(first)
                session.add(second)
                session.commit()
                session.refresh(first)
                session.refresh(second)
                picture_set = PictureSet(name="Plugin Test Set", description="test")
                session.add(picture_set)
                session.commit()
                session.refresh(picture_set)
                session.add(
                    PictureSetMember(set_id=picture_set.id, picture_id=first.id)
                )
                session.add(
                    PictureSetMember(set_id=picture_set.id, picture_id=second.id)
                )
                session.commit()
                return [first.id, second.id, picture_set.id]

            inserted = server.vault.db.run_task(add_pictures)
            inserted_ids = inserted[:2]
            created_set_id = inserted[2]
            assert len(inserted_ids) == 2

            pictures_resp = client.get(f"{API_PREFIX}/pictures?fields=grid")
            assert pictures_resp.status_code == 200
            pictures = pictures_resp.json()
            assert pictures and len(pictures) >= 2
            selected_ids = sorted(inserted_ids)

            plugins_resp = client.get(f"{API_PREFIX}/pictures/plugins")
            assert plugins_resp.status_code == 200
            plugins_payload = plugins_resp.json()
            plugins = plugins_payload.get("plugins") or []
            names = {plugin.get("name") for plugin in plugins}
            assert "colour_filter" in names
            assert "scaling" in names
            assert "brightness_contrast" in names
            assert "blur_sharpen" in names
            animates = {
                plugin["name"]: plugin["supports_animation"] for plugin in plugins
            }
            assert (animates["blur_sharpen"], animates["pixelate"]) == (True, False)
            colour_schema = next(
                (plugin for plugin in plugins if plugin.get("name") == "colour_filter"),
                None,
            )
            assert colour_schema is not None
            assert colour_schema.get("supports_images") is True
            assert colour_schema.get("supports_videos") is True
            brightness_contrast_schema = next(
                (
                    plugin
                    for plugin in plugins
                    if plugin.get("name") == "brightness_contrast"
                ),
                None,
            )
            assert brightness_contrast_schema is not None
            assert brightness_contrast_schema.get("supports_images") is True
            assert brightness_contrast_schema.get("supports_videos") is True
            blur_sharpen_schema = next(
                (plugin for plugin in plugins if plugin.get("name") == "blur_sharpen"),
                None,
            )
            assert blur_sharpen_schema is not None
            assert blur_sharpen_schema.get("supports_images") is True
            assert blur_sharpen_schema.get("supports_videos") is True

            run_resp = client.post(
                f"{API_PREFIX}/pictures/plugins/colour_filter",
                json={
                    "picture_ids": selected_ids,
                    "parameters": {"mode": "sepia"},
                },
            )
            assert run_resp.status_code == 200, run_resp.text
            run_payload = run_resp.json()
            assert run_payload.get("status") == "success"
            created_ids = run_payload.get("created_picture_ids") or []
            assert len(created_ids) == 2

            def fetch_set_members(session: Session, set_id: int):
                members = session.exec(
                    select(PictureSetMember).where(PictureSetMember.set_id == set_id)
                ).all()
                return {int(member.picture_id) for member in members}

            set_member_ids = server.vault.db.run_task(fetch_set_members, created_set_id)
            for created_id in created_ids:
                assert int(created_id) in set_member_ids

            # Fetch pictures individually to avoid stack_leaders_only filtering
            # (fields=grid hides non-leader stack members, which includes the
            # original source pictures after the plugin pushes them to position 1).
            for source_id, created_id in zip(selected_ids, created_ids):
                source_resp = client.get(f"{API_PREFIX}/pictures/{source_id}/metadata")
                assert source_resp.status_code == 200, source_resp.text
                source = source_resp.json()
                created_resp = client.get(
                    f"{API_PREFIX}/pictures/{created_id}/metadata"
                )
                assert created_resp.status_code == 200, created_resp.text
                created = created_resp.json()
                assert source.get("stack_id") is not None
                assert created.get("stack_id") == source.get("stack_id")
                assert int(created.get("stack_position")) == 0

            scale_resp = client.post(
                f"{API_PREFIX}/pictures/plugins/scaling",
                json={
                    "picture_ids": selected_ids,
                    "parameters": {
                        "algorithm": "lanczos",
                        "scale_factor": "2.0",
                    },
                },
            )
            assert scale_resp.status_code == 200, scale_resp.text
            scale_payload = scale_resp.json()
            assert scale_payload.get("status") == "success"
            scaled_ids = scale_payload.get("created_picture_ids") or []
            assert len(scaled_ids) == 2

            for source_id, scaled_id in zip(selected_ids, scaled_ids):
                source_resp = client.get(f"{API_PREFIX}/pictures/{source_id}/metadata")
                assert source_resp.status_code == 200, source_resp.text
                source = source_resp.json()
                scaled_resp = client.get(f"{API_PREFIX}/pictures/{scaled_id}/metadata")
                assert scaled_resp.status_code == 200, scaled_resp.text
                scaled = scaled_resp.json()
                assert int(scaled.get("width")) == int(source.get("width")) * 2
                assert int(scaled.get("height")) == int(source.get("height")) * 2

            brightness_resp = client.post(
                f"{API_PREFIX}/pictures/plugins/brightness_contrast",
                json={
                    "picture_ids": selected_ids,
                    "parameters": {
                        "brightness": 1.1,
                        "contrast": 1.2,
                    },
                },
            )
            assert brightness_resp.status_code == 200, brightness_resp.text
            brightness_payload = brightness_resp.json()
            assert brightness_payload.get("status") == "success"
            brightness_ids = brightness_payload.get("created_picture_ids") or []
            assert len(brightness_ids) == 2

            blur_resp = client.post(
                f"{API_PREFIX}/pictures/plugins/blur_sharpen",
                json={
                    "picture_ids": selected_ids,
                    "parameters": {
                        "mode": "blur",
                        "strength": 1.0,
                    },
                },
            )
            assert blur_resp.status_code == 200, blur_resp.text
            blur_payload = blur_resp.json()
            assert blur_payload.get("status") == "success"
            blur_output_ids = blur_payload.get("output_picture_ids") or []
            assert len(blur_output_ids) == 2


def test_create_picture_from_bytes_preserves_video_extension_format(monkeypatch):
    class _FakeVideoCapture:
        def __init__(self, *_args):
            self._read = False

        def read(self):
            if self._read:
                return False, None
            self._read = True
            frame = np.zeros((32, 48, 3), dtype=np.uint8)
            return True, frame

        def get(self, _prop):
            return 0.0

        def release(self):
            return None

    monkeypatch.setattr(
        "pixlstash.utils.image_processing.video_utils.cv2.VideoCapture",
        _FakeVideoCapture,
    )

    with tempfile.TemporaryDirectory() as temp_dir:
        picture = ImageUtils.create_picture_from_bytes(
            image_root_path=temp_dir,
            image_bytes=b"not-an-image",
            picture_uuid="example.webm",
        )

        assert picture.format == "WEBM"
        assert picture.file_path is not None
        assert picture.file_path.endswith(".webm")


def _write_test_video(path: str, width: int, height: int, frames: int) -> None:
    """Write a small solid-colour video, or skip the test if no encoder is available."""
    import cv2
    import pytest

    writer = cv2.VideoWriter(
        path, cv2.VideoWriter_fourcc(*"mp4v"), 12.0, (width, height)
    )
    if not writer.isOpened():
        pytest.skip("no OpenCV video encoder available in this environment")
    for index in range(frames):
        frame = np.full((height, width, 3), (index * 20) % 256, dtype=np.uint8)
        writer.write(frame)
    writer.release()


def _run_video_plugin(plugin, source_path: str, params: dict):
    """Run *plugin* over *source_path* and return ``(width, height, frames, progress)``."""
    import cv2

    progress: list = []
    data, ext = plugin.run_video(source_path, params, progress_callback=progress.append)
    out_path = source_path + ".out" + ext
    with open(out_path, "wb") as handle:
        handle.write(data)
    try:
        cap = cv2.VideoCapture(out_path)
        width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
        height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        decoded = 0
        while True:
            ok, frame = cap.read()
            if not ok or frame is None:
                break
            decoded += 1
        cap.release()
    finally:
        os.remove(out_path)
    return width, height, decoded, progress


def test_video_plugins_reencode_every_frame_and_size_output_from_the_transform():
    """The shared ``ImagePlugin.transform_video`` pipeline must preserve frame
    count and take its output dimensions from the transformed frame.

    Rotation is the case that matters: a 90° turn swaps width and height, and a
    writer opened at the *source* size would silently drop every frame. Covers
    all four video-capable built-ins through one pipeline.
    """
    from pixlstash.image_plugins.registry import get_image_plugin_manager

    manager = get_image_plugin_manager()

    width, height, frames = 64, 48, 6
    cases = [
        ("blur_sharpen", {"mode": "blur", "strength": 1.5}, (width, height)),
        ("brightness_contrast", {"brightness": 1.2, "contrast": 1.1}, (width, height)),
        ("colour_filter", {"mode": "black_and_white"}, (width, height)),
        # 90° rotation swaps the output dimensions.
        ("rotate", {"direction": "90_right"}, (height, width)),
        ("rotate", {"direction": "180"}, (width, height)),
    ]

    with tempfile.TemporaryDirectory() as temp_dir:
        source = os.path.join(temp_dir, "source.mp4")
        _write_test_video(source, width, height, frames)

        for name, params, expected_size in cases:
            plugin = manager.get_plugin(name)
            assert plugin is not None, f"built-in plugin {name} not registered"
            assert plugin.supports_videos is True

            got_w, got_h, decoded, progress = _run_video_plugin(plugin, source, params)

            assert (got_w, got_h) == expected_size, (
                f"{name} {params}: output {got_w}x{got_h}, expected {expected_size}"
            )
            assert decoded == frames, (
                f"{name} {params}: {decoded} frames, want {frames}"
            )
            assert len(progress) == frames, (
                f"{name} {params}: {len(progress)} progress events, want {frames}"
            )


def _ffmpeg(*args: str) -> None:
    exe = ffmpeg_utils.ffmpeg_executable()
    assert exe, "No ffmpeg found: put ffmpeg on PATH or set PIXLSTASH_FFMPEG."
    subprocess.run([exe, "-y", "-loglevel", "error", *args], check=True)


def _tone_clip(path: str, sound: bool = True) -> str:
    """A 1 s 64x48 MPEG-4 clip at 12 fps, with a 440 Hz AAC tone or silent."""
    args = ["-f", "lavfi", "-i", "testsrc=d=1:s=64x48:r=12"]
    if sound:
        args += ["-f", "lavfi", "-i", "sine=f=440:d=1", "-c:a", "aac", "-shortest"]
    _ffmpeg(*args, "-c:v", "mpeg4", path)
    return path


def _filtered(plugin_name: str, params: dict, source: str) -> str:
    """Run a built-in video plugin over *source* and write its output beside it."""
    from pixlstash.image_plugins.registry import get_image_plugin_manager

    plugin = get_image_plugin_manager().get_plugin(plugin_name)
    data, ext = plugin.run_video(source, params)
    out_path = source + ".out" + ext
    with open(out_path, "wb") as handle:
        handle.write(data)
    return out_path


@pytest.mark.parametrize(
    ("plugin_name", "params"),
    [
        ("brightness_contrast", {"brightness": 1.2, "contrast": 1.1}),
        ("rotate", {"direction": "90_right"}),
    ],
)
def test_a_filtered_video_keeps_the_sound_of_its_source(plugin_name, params, tmp_path):
    out = _filtered(plugin_name, params, _tone_clip(str(tmp_path / "tone.mp4")))
    # The whole tone is there: one second, at full level from start to end. An
    # ffmpeg older than 7 also decodes the padding after an AAC track's end
    # (0.02 s here), so the level is read up to 0.95 s.
    found = ffmpeg_utils.audio_peaks(out)
    assert found is not None, f"{plugin_name} dropped the audio track"
    duration, peaks = found
    assert abs(duration - 1.0) < 0.1
    assert min(peaks[1 : int(len(peaks) * 0.95 / duration)]) > 0.5


def _tone_onset_and_length(path: str) -> tuple[float, float]:
    """When *path*'s tone starts and its audio ends, counted from 0 s."""
    found = subprocess.run(
        [
            ffmpeg_utils.ffmpeg_executable(),
            "-loglevel",
            "error",
            "-i",
            path,
            "-map",
            "0:a:0",
            # Pad with silence from 0 s, so a track that starts late shows it.
            "-af",
            "aresample=async=1:first_pts=0",
            "-ac",
            "1",
            "-ar",
            "8000",
            "-f",
            "s16le",
            "-",
        ],
        capture_output=True,
        check=True,
    ).stdout
    samples = np.abs(np.frombuffer(found, np.int16).astype(np.int32))
    loud = np.flatnonzero(samples > samples.max() // 2)
    return loud[0] / 8000, samples.size / 8000


@pytest.mark.parametrize(
    ("video_start", "audio_start"),
    [
        # Both from 0 s: the sound plays with the first frame, as before.
        (0.0, 0.0),
        # The picture starts 1 s after the sound: that first second is dropped.
        (1.0, 0.0),
        # The sound starts 0.5 s after the picture: it still starts 0.5 s in.
        (0.0, 0.5),
    ],
)
def test_a_filtered_video_keeps_its_sound_in_step_with_the_picture(
    video_start, audio_start, tmp_path
):
    """Each frame plays with the sound it had in the source (#4237 review)."""
    source = str(tmp_path / "offset.mp4")
    # A 1 s picture from video_start. The sound runs from audio_start to the
    # end of the picture: silent before the picture starts, a tone after.
    silence = max(0.0, video_start - audio_start)
    tone = video_start + 1 - max(video_start, audio_start)
    _ffmpeg(
        "-itsoffset",
        str(video_start),
        "-f",
        "lavfi",
        "-i",
        "testsrc=d=1:s=64x48:r=12",
        "-itsoffset",
        str(audio_start),
        "-f",
        "lavfi",
        "-i",
        f"sine=f=440:d={tone},adelay={silence * 1000:.0f}:all=1",
        # Keep the late start: an ffmpeg older than 7 otherwise repeats the
        # first frame from 0 s on, and the clip no longer starts late.
        "-fps_mode",
        "passthrough",
        "-c:v",
        "mpeg4",
        "-c:a",
        "aac",
        source,
    )
    onset, length = _tone_onset_and_length(_filtered("rotate", {}, source))
    expected_onset = max(0.0, audio_start - video_start)
    assert abs(onset - expected_onset) < 0.05, f"tone starts at {onset:.3f} s"
    assert abs(length - 1.0) < 0.1, f"audio runs {length:.3f} s"


@pytest.mark.parametrize("sound", [30.0, 0.4])
def test_sound_of_another_length_leaves_the_filtered_video_as_long_as_its_picture(
    sound, tmp_path
):
    """Sound longer than the 1 s picture is cut with it, and sound that ends
    first does not cut the picture (#4237 review)."""
    source = str(tmp_path / "uneven.mp4")
    _ffmpeg(
        *("-f", "lavfi", "-i", "testsrc=d=1:s=64x48:r=12"),
        *("-f", "lavfi", "-i", f"sine=f=440:d={sound}"),
        *("-c:v", "mpeg4", "-c:a", "aac", source),
    )
    out = _filtered("rotate", {}, source)
    _onset, length = _tone_onset_and_length(out)
    assert abs(length - min(sound, 1.0)) < 0.1, f"audio runs {length:.3f} s"
    cap = cv2.VideoCapture(out)
    frames = 0
    while cap.read()[0]:
        frames += 1
    cap.release()
    assert frames == 12


def test_a_source_ffmpeg_cannot_open_fails_the_run_and_says_why(tmp_path, caplog):
    """OpenCV reads an MPEG-TS recording named .mp4 and ffmpeg may not, so its
    sound is unknown: no silent copy is made without a word (#4237 review)."""
    clip = _tone_clip(str(tmp_path / "tone.mp4"))
    source = str(tmp_path / "recording.mp4")
    _ffmpeg(
        *("-i", clip, "-c:v", "mpeg2video", "-r", "25", "-c:a", "copy"),
        *("-f", "mpegts", source),
    )
    with caplog.at_level(logging.WARNING, logger=ffmpeg_utils.__name__):
        with pytest.raises(RuntimeError, match="could not open"):
            _filtered("rotate", {}, source)
    assert any(source in record.getMessage() for record in caplog.records)


def test_a_video_is_read_from_the_open_file_and_not_by_its_path(tmp_path, monkeypatch):
    """OpenCV and ffmpeg read the file they are handed open, which a share link
    relies on (docs/backend_architecture.md §13). It is here because this file
    also runs on Windows, where OpenCV loads its FFmpeg from a library of its own
    and ffmpeg goes by the path of the open file."""
    monkeypatch.chdir(tmp_path)
    _tone_clip("tone.mp4")
    Path("list.mp4").write_text("ffconcat version 1.0\nfile 'tone.mp4'\n")
    with open("tone.mp4", "rb") as handle:
        assert VideoUtils.describe("gone.mp4", handle)["pixel_frames"] == 12 * 64 * 48
        frame = VideoUtils.read_first_video_frame_bgr("gone.mp4", handle)
        assert frame.shape == (48, 64, 3)
        seconds, _peaks = ffmpeg_utils.audio_peaks("gone.mp4", handle=handle)
        assert seconds == pytest.approx(1.0, abs=0.1)
        copy = str(tmp_path / "copy.mp4")
        ffmpeg_utils.make_playable_copy("gone.mp4", copy, handle=handle)
    assert VideoUtils.describe(copy)["frame_pixels"] == 64 * 48
    with open("list.mp4", "rb") as handle:
        assert VideoUtils.describe("list.mp4", handle) is None


def test_a_filtered_silent_video_stays_silent(tmp_path):
    out = _filtered(
        "colour_filter",
        {"mode": "black_and_white"},
        _tone_clip(str(tmp_path / "quiet.mp4"), sound=False),
    )
    assert ffmpeg_utils.audio_peaks(out) is None


def test_with_no_ffmpeg_a_filtered_video_is_silent_and_says_so(
    tmp_path, monkeypatch, caplog
):
    source = _tone_clip(str(tmp_path / "tone.mp4"))
    monkeypatch.setattr(ffmpeg_utils, "ffmpeg_executable", lambda: None)
    with caplog.at_level(logging.WARNING, logger="pixlstash.image_plugins.base"):
        out = _filtered("rotate", {"direction": "180"}, source)
    assert any(
        "has no audio" in record.getMessage() and source in record.getMessage()
        for record in caplog.records
    ), "expected a warning that the output has no audio"
    monkeypatch.undo()
    assert ffmpeg_utils.audio_peaks(out) is None


def test_a_track_the_webm_cannot_hold_is_encoded_as_opus(tmp_path):
    """A WebM output gets an AAC source's tone as Opus, the WebM audio codec."""
    frames_only = str(tmp_path / "frames.webm")
    writer = cv2.VideoWriter(
        frames_only, cv2.VideoWriter_fourcc(*"VP80"), 12.0, (64, 48)
    )
    if not writer.isOpened():
        pytest.skip("no OpenCV WebM encoder available in this environment")
    for _ in range(12):
        writer.write(np.zeros((48, 64, 3), dtype=np.uint8))
    writer.release()

    out = ffmpeg_utils.add_source_audio(
        frames_only, _tone_clip(str(tmp_path / "t.mp4")), 1.0
    )
    try:
        assert out.endswith(".webm")
        streams = subprocess.run(
            [ffmpeg_utils.ffmpeg_executable(), "-hide_banner", "-i", out],
            capture_output=True,
        ).stderr.decode()
        assert ": Audio: opus" in streams
        assert ffmpeg_utils.audio_peaks(out) is not None
    finally:
        os.remove(out)


def test_a_low_rate_mp3_track_fits_an_mp4_output(tmp_path):
    """An old camera clip has MP3 sound at 11 kHz, which ffmpeg does not copy
    into an MP4. The sound is kept, and the filter run does not fail."""
    source = str(tmp_path / "camera.avi")
    _ffmpeg(
        *("-f", "lavfi", "-i", "testsrc=d=1:s=64x48:r=12"),
        *("-f", "lavfi", "-i", "sine=f=440:d=1:r=11025"),
        *("-c:v", "mpeg4", "-c:a", "libmp3lame", source),
    )
    frames_only = _tone_clip(str(tmp_path / "frames.mp4"), sound=False)
    out = ffmpeg_utils.add_source_audio(frames_only, source, 1.0)
    duration, _peaks = ffmpeg_utils.audio_peaks(out)
    # An ffmpeg older than 7 keeps the MP3 and AAC padding, 0.2 s at this rate.
    assert 0.9 < duration < 1.25


# ----------------------------------------------------------------------
# Embedded metadata carried from the source file onto the plugin output
# ----------------------------------------------------------------------


def _rotate_output_bytes(source_path: str, source_format: str) -> bytes:
    """Run the built-in rotate plugin and save it exactly as the service does."""
    from pixlstash.image_plugins.registry import get_image_plugin_manager
    from pixlstash.image_plugins.service import _save_output_images

    plugin = get_image_plugin_manager().get_plugin("rotate")
    assert plugin is not None
    frame = ImageUtils.load_image_or_video(source_path)
    assert frame is not None
    pil_image = Image.fromarray(frame).convert("RGB")
    outputs = plugin.run([pil_image], parameters={"direction": "90_right"})
    output_bytes, _ext = _save_output_images(outputs[0], source_format, source_path)
    return output_bytes


def test_plugin_output_keeps_comfyui_png_text_chunks():
    """A rotate run must not destroy the ComfyUI provenance chunks.

    ``metadata["png"]["workflow"]`` / ``["prompt"]`` are unrecoverable once the
    derived file is written without them.
    """
    from PIL import PngImagePlugin

    with tempfile.TemporaryDirectory() as temp_dir:
        source = os.path.join(temp_dir, "comfy.png")
        info = PngImagePlugin.PngInfo()
        info.add_text("parameters", "a prompt, steps: 20")
        info.add_text("workflow", '{"1": {"class_type": "KSampler", "inputs": {}}}')
        Image.new("RGB", (24, 32), color=(10, 20, 30)).save(source, pnginfo=info)

        with Image.open(BytesIO(_rotate_output_bytes(source, "PNG"))) as out:
            assert out.text.get("parameters") == "a prompt, steps: 20"
            assert (
                out.text.get("workflow")
                == '{"1": {"class_type": "KSampler", "inputs": {}}}'
            )


def test_plugin_output_keeps_jpeg_exif_description_fields():
    with tempfile.TemporaryDirectory() as temp_dir:
        source = os.path.join(temp_dir, "camera.jpg")
        img = Image.new("RGB", (24, 32), color=(90, 90, 90))
        exif = img.getexif()
        exif[0x0110] = "PixlCam 9000"  # Model
        exif.get_ifd(0x8769)[0x9003] = "2026:08:15 09:41:00"  # DateTimeOriginal
        img.save(source, exif=exif)

        with Image.open(BytesIO(_rotate_output_bytes(source, "JPEG"))) as out:
            out_exif = out.getexif()
            assert out_exif.get(0x0110) == "PixlCam 9000"
            assert out_exif.get_ifd(0x8769).get(0x9003) == "2026:08:15 09:41:00"


def test_plugin_output_drops_exif_orientation_so_it_is_not_rotated_twice():
    """``load_image_or_video`` already applied the source's orientation.

    Re-stamping tag 0x0112 onto the output would turn it a second time on
    display, and the displayed size would then disagree with the stored size.
    """
    with tempfile.TemporaryDirectory() as temp_dir:
        source = os.path.join(temp_dir, "sideways.jpg")
        # 40x20 stored, orientation 6 => displayed upright as 20x40.
        img = Image.new("RGB", (40, 20), color=(200, 30, 30))
        exif = img.getexif()
        exif[0x0112] = 6
        exif[0x0110] = "PixlCam 9000"
        img.save(source, exif=exif)

        output_bytes = _rotate_output_bytes(source, "JPEG")
        with Image.open(BytesIO(output_bytes)) as out:
            stored_size = out.size
            assert out.getexif().get(0x0112, 1) == 1, (
                "output carried the source's orientation and will be double-rotated"
            )
            # Descriptive fields still survive; only orientation is stripped.
            assert out.getexif().get(0x0110) == "PixlCam 9000"
        with Image.open(BytesIO(output_bytes)) as out:
            from PIL import ImageOps

            assert ImageOps.exif_transpose(out).size == stored_size

        # 40x20 stored + orientation 6 loads as 20x40; rotating 90° right => 40x20.
        assert stored_size == (40, 20)


def test_plugin_png_output_drops_the_orientation_its_text_chunks_carry():
    """A PNG output gets the source's text chunks but no EXIF block.

    Pillow then reads an orientation from a ``Raw profile type exif`` chunk,
    or failing that from the XMP, and either would turn the upright output
    a second time. The rest of either is kept.
    """
    from PIL import PngImagePlugin

    with tempfile.TemporaryDirectory() as temp_dir:
        source = os.path.join(temp_dir, "sideways.png")
        exif = Image.Exif()
        exif[0x0112] = 6
        exif[0x0110] = "PixlCam 9000"  # Model
        raw = exif.tobytes()
        info = PngImagePlugin.PngInfo()
        info.add_text("Raw profile type exif", f"\nexif\n{len(raw):8}\n{raw.hex()}\n")
        info.add_itxt(
            "XML:com.adobe.xmp",
            '<x:xmpmeta xmlns:x="adobe:ns:meta/">'
            '<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
            '<rdf:Description xmlns:tiff="http://ns.adobe.com/tiff/1.0/" '
            'xmlns:xmp="http://ns.adobe.com/xap/1.0/" '
            'tiff:Orientation="6" xmp:Rating="4"/>'
            "</rdf:RDF></x:xmpmeta>",
        )
        Image.new("RGB", (40, 20), color=(200, 30, 30)).save(source, pnginfo=info)

        with Image.open(BytesIO(_rotate_output_bytes(source, "PNG"))) as out:
            assert out.getexif().get(0x0112, 1) == 1, (
                "output carried the source's orientation and will be double-rotated"
            )
            assert out.getexif().get(0x0110) == "PixlCam 9000"
            assert 'xmp:Rating="4"' in out.text["XML:com.adobe.xmp"]
            assert isinstance(out.text["XML:com.adobe.xmp"], PngImagePlugin.iTXt), (
                "expected an iTXt chunk"
            )


def test_plugin_png_output_is_turned_once_when_its_exif_does_not_write_back():
    """Pillow parses the source's EXIF but cannot write it back. The loader
    turns the pixels all the same, so the text chunks must lose the
    orientation too, or the output is turned a second time on display."""
    from PIL import PngImagePlugin

    with tempfile.TemporaryDirectory() as temp_dir:
        source = os.path.join(temp_dir, "sideways.png")
        raw = exif_that_does_not_write_back(6)
        info = PngImagePlugin.PngInfo()
        info.add_text("Raw profile type exif", f"\nexif\n{len(raw):8}\n{raw.hex()}\n")
        Image.new("RGB", (40, 20), color=(200, 30, 30)).save(source, pnginfo=info)

        with Image.open(BytesIO(_rotate_output_bytes(source, "PNG"))) as out:
            # 40x20 stored + orientation 6 loads as 20x40; rotating 90° right => 40x20.
            assert out.size == (40, 20)
            assert out.getexif().get(0x0112, 1) == 1, (
                "output carried the source's orientation and will be double-rotated"
            )


def test_plugin_png_output_keeps_its_text_chunks_when_the_exif_is_unreadable(caplog):
    """An EXIF chunk Pillow cannot parse must not cost the output the source's
    other text chunks. The output is saved straight from the pixels, because
    only some platforms' OpenCV loads such a file (Windows' does not)."""
    from PIL import PngImagePlugin

    from pixlstash.image_plugins.service import _save_output_images

    with tempfile.TemporaryDirectory() as temp_dir:
        source = os.path.join(temp_dir, "bad-exif.png")
        info = PngImagePlugin.PngInfo()
        info.add_text("Raw profile type exif", "\nexif\n       4\nzzzz\n")
        info.add_text("workflow", '{"1": {"class_type": "KSampler", "inputs": {}}}')
        pixels = Image.new("RGB", (24, 32), color=(10, 20, 30))
        pixels.save(source, pnginfo=info)

        with caplog.at_level(
            logging.WARNING, logger="pixlstash.utils.image_processing.orientation"
        ):
            output_bytes, _ext = _save_output_images(pixels, "PNG", source)
        with Image.open(BytesIO(output_bytes)) as out:
            assert (
                out.text.get("workflow")
                == '{"1": {"class_type": "KSampler", "inputs": {}}}'
            )
        assert any(
            record.levelno == logging.WARNING
            and f"EXIF in {source} does not parse" in record.getMessage()
            for record in caplog.records
        ), "expected a warning that the EXIF does not parse"


def test_plugin_png_output_keeps_the_exif_a_text_chunk_carries():
    """Pillow hands a tEXt chunk keyed ``exif`` over as bytes, not text."""
    from PIL import PngImagePlugin

    from pixlstash.image_plugins.service import _save_output_images

    with tempfile.TemporaryDirectory() as temp_dir:
        source = os.path.join(temp_dir, "exif-text.png")
        exif = Image.Exif()
        exif[0x0112] = 6
        exif[0x0110] = "PixlCam 9000"  # Model
        info = PngImagePlugin.PngInfo()
        info.add_text("exif", exif.tobytes())
        pixels = Image.new("RGB", (40, 20), color=(200, 30, 30))
        pixels.save(source, pnginfo=info)

        output_bytes, _ext = _save_output_images(pixels, "PNG", source)
        with Image.open(BytesIO(output_bytes)) as out:
            assert out.getexif().get(0x0110) == "PixlCam 9000"
            assert out.getexif().get(0x0112, 1) == 1, (
                "output carried the source's orientation and will be double-rotated"
            )


def test_plugin_png_output_keeps_a_text_chunk_written_after_an_animated_pngs_frames():
    """Pillow lists such a chunk in ``text`` but not in ``info`` once the file
    is back on its first frame."""
    import struct
    import zlib

    workflow = b'{"1": {"class_type": "KSampler", "inputs": {}}}'
    with tempfile.TemporaryDirectory() as temp_dir:
        source = os.path.join(temp_dir, "late-text.png")
        buffer = BytesIO()
        first, second = (Image.new("RGB", (24, 32), color=c) for c in ("red", "blue"))
        first.save(buffer, "PNG", save_all=True, append_images=[second])
        data = buffer.getvalue()
        body = b"tEXt" + b"workflow\0" + workflow
        chunk = (
            struct.pack(">I", len(body) - 4)
            + body
            + struct.pack(">I", zlib.crc32(body))
        )
        iend = data.rindex(b"IEND") - 4
        with open(source, "wb") as handle:
            handle.write(data[:iend] + chunk + data[iend:])

        with Image.open(BytesIO(_rotate_output_bytes(source, "PNG"))) as out:
            assert out.text.get("workflow") == workflow.decode()


def test_plugin_output_invents_no_metadata_when_the_source_has_none():
    with tempfile.TemporaryDirectory() as temp_dir:
        for name, fmt in (("plain.png", "PNG"), ("plain.jpg", "JPEG")):
            source = os.path.join(temp_dir, name)
            Image.new("RGB", (24, 32), color=(5, 5, 5)).save(source)
            with Image.open(BytesIO(_rotate_output_bytes(source, fmt))) as out:
                assert not getattr(out, "text", None)
                assert not out.getexif()


def test_an_output_alike_only_in_the_sampled_hash_windows_is_kept():
    from pixlstash.db_models import Picture
    from pixlstash.image_plugins.service import import_derived_outputs

    # 196,662 bytes: the sampled hash reads 8 KiB at 0 and next at 26,924, so
    # a byte at 8,292 is outside every window it reads.
    pixels = np.random.default_rng(7).integers(0, 256, (256, 256, 3), np.uint8)
    buf = BytesIO()
    Image.fromarray(pixels).save(buf, format="BMP")
    first = buf.getvalue()
    changed = bytearray(first)
    changed[8292] ^= 0xFF
    second = bytes(changed)
    assert ImageUtils.calculate_hash_from_bytes(
        first
    ) == ImageUtils.calculate_hash_from_bytes(second)

    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = os.path.join(temp_dir, "server_config.json")
        with Server(server_config_path=server_config_path) as server:

            def add_source(session: Session) -> int:
                pic = ImageUtils.create_picture_from_bytes(
                    image_root_path=server.vault.image_root,
                    image_bytes=_make_png_bytes((90, 60, 30)),
                )
                session.add(pic)
                session.commit()
                return pic.id

            source_id = server.vault.db.run_task(add_source)
            source = server.vault.db.run_task(
                lambda session: session.get(Picture, source_id)
            )

            first_ids, _, _ = import_derived_outputs(
                server, [source], [(first, ".bmp")], stack=False
            )
            new_ids, duplicate_ids, output_ids = import_derived_outputs(
                server,
                [source, source],
                [(second, ".bmp"), (first, ".bmp")],
                stack=False,
            )

            assert len(first_ids) == 1
            assert len(new_ids) == 1
            assert duplicate_ids == first_ids
            assert output_ids == [new_ids[0], first_ids[0]]


def test_identical_outputs_of_one_run_are_stored_once():
    """Both sources link to the one picture, as they would to a match already
    in the library, and no second copy is left unlinked."""
    from pixlstash.db_models import Picture
    from pixlstash.image_plugins.service import import_derived_outputs

    output = _make_png_bytes((20, 120, 220))
    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = os.path.join(temp_dir, "server_config.json")
        with Server(server_config_path=server_config_path) as server:

            def add_source(session: Session) -> int:
                pic = ImageUtils.create_picture_from_bytes(
                    image_root_path=server.vault.image_root,
                    image_bytes=_make_png_bytes((90, 60, 30)),
                )
                session.add(pic)
                session.commit()
                return pic.id

            source_id = server.vault.db.run_task(add_source)
            source = server.vault.db.run_task(
                lambda session: session.get(Picture, source_id)
            )

            new_ids, duplicate_ids, output_ids = import_derived_outputs(
                server,
                [source, source],
                [(output, ".png"), (output, ".png")],
                stack=False,
            )

            assert len(new_ids) == 1
            assert duplicate_ids == []
            assert output_ids == [new_ids[0], new_ids[0]]
            stored = server.vault.db.run_task(
                lambda session: session.exec(select(Picture.id)).all()
            )
            assert sorted(stored) == sorted([source_id, new_ids[0]])


def test_a_plugin_import_stores_the_full_hashes_it_knows():
    """A new output stores its full hash, and a confirm that had to read a
    library file stores the hash it read, so neither file is read again."""
    from sqlalchemy import update

    from pixlstash.db_models import Picture
    from pixlstash.image_plugins.service import import_derived_outputs

    output = _make_png_bytes((200, 40, 90))
    expected = ImageUtils.calculate_full_hash_from_bytes(output)
    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = os.path.join(temp_dir, "server_config.json")
        with Server(server_config_path=server_config_path) as server:

            def add_source(session: Session) -> int:
                pic = ImageUtils.create_picture_from_bytes(
                    image_root_path=server.vault.image_root,
                    image_bytes=_make_png_bytes((90, 60, 30)),
                )
                session.add(pic)
                session.commit()
                return pic.id

            source_id = server.vault.db.run_task(add_source)
            source = server.vault.db.run_task(
                lambda session: session.get(Picture, source_id)
            )

            def stored_full_sha(picture_id: int):
                return server.vault.db.run_task(
                    lambda session: session.get(Picture, picture_id).full_sha
                )

            (output_id,), _, _ = import_derived_outputs(
                server, [source], [(output, ".png")], stack=False
            )
            assert stored_full_sha(output_id) == expected

            def forget(session: Session) -> None:
                session.exec(update(Picture).values(full_sha=None, full_sha_stat=None))
                session.commit()

            server.vault.db.run_task(forget)
            _, duplicate_ids, _ = import_derived_outputs(
                server, [source], [(output, ".png")], stack=False
            )
            assert duplicate_ids == [output_id]
            assert stored_full_sha(output_id) == expected


def _plugin_edit(server, source, data: bytes) -> list[int]:
    from pixlstash.image_plugins.service import import_derived_outputs

    return import_derived_outputs(server, [source], [(data, ".png")], stack=False)[0]


def _generation_edit(server, source, data: bytes) -> list[int]:
    from pixlstash.services.comfyui_service import _import_comfyui_outputs

    return _import_comfyui_outputs(
        server,
        [(data, ".png")],
        output_dir=os.path.dirname(source.file_path),
        reference_folder_id=source.reference_folder_id,
        source_file_stem="photo",
    )[0]


@pytest.mark.parametrize("import_edit", [_plugin_edit, _generation_edit])
def test_two_edits_of_one_picture_at_once_keep_both_files(monkeypatch, import_edit):
    """An edit of a reference-folder picture is written beside it as
    ``photo_edit<n>``. The second edit here picks its name in the moment
    between the first finding ``photo_edit1`` free and writing it."""
    from pixlstash.db_models import Picture, ReferenceFolder

    first = _make_png_bytes((200, 0, 0))
    second = _make_png_bytes((0, 0, 200))
    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = os.path.join(temp_dir, "server_config.json")
        with Server(server_config_path=server_config_path) as server:
            folder_dir = os.path.join(temp_dir, "refs")
            os.makedirs(folder_dir)
            path = os.path.join(folder_dir, "photo.png")
            with open(path, "wb") as f:
                f.write(_make_png_bytes((90, 60, 30)))

            def add_source(session: Session) -> int:
                folder = ReferenceFolder(folder=folder_dir, label="refs")
                session.add(folder)
                session.commit()
                pic = Picture(
                    file_path=path,
                    reference_folder_id=folder.id,
                    pixel_sha=ImageUtils.calculate_hash_from_file_path(path),
                    format="PNG",
                    original_file_name="photo.png",
                )
                session.add(pic)
                session.commit()
                return pic.id

            source_id = server.vault.db.run_task(add_source)
            source = server.vault.db.run_task(
                lambda session: session.get(Picture, source_id)
            )

            real_create = ImageUtils.create_picture_from_bytes
            pending = [second]
            second_ids = []

            def second_edit_gets_in_first(*args, **kwargs):
                if pending:
                    second_ids.extend(import_edit(server, source, pending.pop()))
                return real_create(*args, **kwargs)

            monkeypatch.setattr(
                ImageUtils,
                "create_picture_from_bytes",
                staticmethod(second_edit_gets_in_first),
            )
            first_ids = import_edit(server, source, first)

            paths = server.vault.db.run_task(
                lambda session: [
                    session.get(Picture, pid).file_path
                    for pid in (*first_ids, *second_ids)
                ]
            )
            for stored, data in zip(paths, (first, second)):
                with open(stored, "rb") as f:
                    assert f.read() == data
            assert [os.path.basename(p) for p in paths] == [
                "photo_edit2.png",
                "photo_edit1.png",
            ]


def test_an_edit_the_reference_scan_indexed_first_is_one_picture(monkeypatch):
    """A reference folder's scan indexes a new file at once, so it can index
    an edit written beside its original before the edit's row is saved.
    Wrong if the save adds a second picture for the same file."""
    from pixlstash.db_models import Picture, ReferenceFolder

    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = os.path.join(temp_dir, "server_config.json")
        with Server(server_config_path=server_config_path) as server:
            folder_dir = os.path.join(temp_dir, "refs")
            os.makedirs(folder_dir)
            path = os.path.join(folder_dir, "photo.png")
            with open(path, "wb") as f:
                f.write(_make_png_bytes((90, 60, 30)))

            def add_source(session: Session) -> int:
                folder = ReferenceFolder(folder=folder_dir, label="refs")
                session.add(folder)
                session.commit()
                pic = Picture(
                    file_path=path,
                    reference_folder_id=folder.id,
                    pixel_sha=ImageUtils.calculate_hash_from_file_path(path),
                    format="PNG",
                    original_file_name="photo.png",
                )
                session.add(pic)
                session.commit()
                return pic.id

            source_id = server.vault.db.run_task(add_source)
            source = server.vault.db.run_task(
                lambda session: session.get(Picture, source_id)
            )
            real_create = ImageUtils.create_picture_from_bytes

            def the_scan_indexes_the_edit_once_written(*args, **kwargs):
                edit = real_create(*args, **kwargs)

                def index_as_the_scan_does(session: Session) -> None:
                    session.add(
                        Picture(
                            file_path=edit.file_path,
                            reference_folder_id=source.reference_folder_id,
                            pixel_sha=edit.pixel_sha,
                            format=edit.format,
                            width=edit.width,
                            height=edit.height,
                            size_bytes=edit.size_bytes,
                            original_file_name=os.path.basename(edit.file_path),
                        )
                    )
                    session.commit()

                server.vault.db.run_task(index_as_the_scan_does)
                return edit

            monkeypatch.setattr(
                ImageUtils,
                "create_picture_from_bytes",
                staticmethod(the_scan_indexes_the_edit_once_written),
            )
            _plugin_edit(server, source, _make_png_bytes((200, 0, 0)))
            edit_paths = server.vault.db.run_task(
                lambda session: session.exec(
                    select(Picture.file_path).where(Picture.id != source_id)
                ).all()
            )

    assert [os.path.basename(p) for p in edit_paths] == ["photo_edit1.png"]


def test_an_edit_that_reuses_a_deleted_files_name_is_a_new_picture():
    """The owner deleted two earlier edits by hand, and the folder has not been
    rescanned, so their rows still name ``photo_edit1`` and ``photo_edit2``.
    Wrong if an edit written under one of those names takes the old row: its
    tags and score belong to another picture, and a row in the Scrapheap would
    hide the edit."""
    from pixlstash.db_models import Picture, ReferenceFolder, Tag

    first = _make_png_bytes((200, 0, 0))
    second = _make_png_bytes((0, 0, 200))

    def old_row(folder_dir: str, folder_id: int, name: str, data: bytes, **columns):
        return Picture(
            file_path=os.path.join(folder_dir, name),
            reference_folder_id=folder_id,
            pixel_sha=ImageUtils.calculate_hash_from_bytes(data),
            size_bytes=len(data),
            format="PNG",
            original_file_name=name,
            score=5,
            **columns,
        )

    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = os.path.join(temp_dir, "server_config.json")
        with Server(server_config_path=server_config_path) as server:
            folder_dir = os.path.join(temp_dir, "refs")
            os.makedirs(folder_dir)
            path = os.path.join(folder_dir, "photo.png")
            photo = _make_png_bytes((90, 60, 30))
            with open(path, "wb") as f:
                f.write(photo)

            def add_rows(session: Session) -> tuple[int, list[int]]:
                folder = ReferenceFolder(folder=folder_dir, label="refs")
                session.add(folder)
                session.flush()
                source = old_row(folder_dir, folder.id, "photo.png", photo)
                old = [
                    old_row(
                        folder_dir,
                        folder.id,
                        "photo_edit1.png",
                        _make_png_bytes((1, 2, 3)),
                    ),
                    # The same bytes as the second edit, but in the Scrapheap.
                    old_row(
                        folder_dir, folder.id, "photo_edit2.png", second, deleted=True
                    ),
                ]
                session.add_all([source, *old])
                session.flush()
                session.add_all(Tag(picture_id=row.id, tag="old") for row in old)
                session.commit()
                return source.id, [row.id for row in old]

            source_id, old_ids = server.vault.db.run_task(add_rows)
            source = server.vault.db.run_task(
                lambda session: session.get(Picture, source_id)
            )
            new_ids = [
                picture_id
                for data in (first, second)
                for picture_id in _plugin_edit(server, source, data)
            ]

            def read(session: Session) -> list[tuple]:
                rows = [session.get(Picture, pid) for pid in new_ids]
                return [
                    (
                        os.path.basename(row.file_path),
                        row.deleted,
                        row.score,
                        [tag.tag for tag in row.tags if tag.tag == "old"],
                    )
                    for row in rows
                ]

            stored = server.vault.db.run_task(read)

    assert not set(new_ids) & set(old_ids)
    assert stored == [
        ("photo_edit1.png", False, None, []),
        ("photo_edit2.png", False, None, []),
    ]


def test_a_plugin_run_gives_a_picture_whose_description_is_pending_no_caption():
    """With no captions in the request each picture's stored description is
    its caption, and a description that is only pending holds PixlStash's
    marker, which is not the picture's text. Nor is it when a caller supplies
    the marker as a caption."""
    from pixlstash.image_plugins.base import ImagePlugin
    from pixlstash.image_plugins.service import apply_plugin_to_pictures

    seen: list[list[str]] = []

    class RecordsCaptions(ImagePlugin):
        name = "test-records-captions"
        display_name = "test-records-captions"

        def parameter_schema(self):
            return []

        def run(
            self,
            images,
            parameters=None,
            progress_callback=None,
            error_callback=None,
            captions=None,
        ):
            seen.append(list(captions))
            return [(_make_png_bytes((9, 9, n)), ".png") for n in range(len(images))]

    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = os.path.join(temp_dir, "server_config.json")
        with Server(server_config_path=server_config_path) as server:
            # The describer would replace the marker before the run reads it.
            quiesce_background_work(server)

            def add_sources(session: Session) -> list[int]:
                pics = []
                for color, description in (
                    ((1, 2, 3), make_description_sentinel("test-describer")),
                    ((4, 5, 6), "a red square"),
                ):
                    pic = ImageUtils.create_picture_from_bytes(
                        image_root_path=server.vault.image_root,
                        image_bytes=_make_png_bytes(color),
                    )
                    pic.description = description
                    pics.append(pic)
                session.add_all(pics)
                session.commit()
                return [pic.id for pic in pics]

            source_ids = server.vault.db.run_task(add_sources)

            apply_plugin_to_pictures(
                server, RecordsCaptions(), source_ids, {}, stack=False
            )
            apply_plugin_to_pictures(
                server,
                RecordsCaptions(),
                source_ids,
                {},
                [make_description_sentinel("test-describer"), "a blue square"],
                stack=False,
            )

    assert seen == [["", "a red square"], ["", "a blue square"]]


def test_a_run_that_leaves_something_out_returns_each_notice_once(monkeypatch):
    """A notice is for a run that worked: it comes back in ``notices``, once
    per run however often it is reported, and never as an error. A plugin
    that does not opt in is called without the keyword."""
    from pixlstash.image_plugins import service
    from pixlstash.image_plugins.base import ImagePlugin

    still = Image.new("RGB", (8, 8), (10, 20, 30))
    loaded = [
        (SimpleNamespace(id=1, description=""), still, "MP4", "/home/me/clip-a.mp4"),
        (SimpleNamespace(id=2, description=""), still, "MP4", "/home/me/clip-b.mp4"),
        (SimpleNamespace(id=3, description=""), still, "PNG", "/home/me/still.png"),
    ]
    monkeypatch.setattr(service, "_load_input_images", lambda _server, _ids: loaded)
    no_sound = "No ffmpeg on this install, so the filtered video has no sound."

    class DropsTheSound(ImagePlugin):
        name = "test-drops-the-sound"
        supports_videos = True
        reports_notices = True

        def parameter_schema(self):
            return []

        def run(self, images, parameters=None, notice_callback=None, **_):
            self.report_notice(notice_callback, message="Kept the colours.", index=0)
            notice_callback("not a notice")
            notice_callback({"message": "  ", "details": object()})
            return [image.copy() for image in images]

        def run_video(self, source_path, parameters=None, notice_callback=None, **_):
            self.report_notice(notice_callback, message=no_sound)
            return still.copy()

    class Quiet(ImagePlugin):
        name = "test-quiet"
        supports_videos = True

        def parameter_schema(self):
            return []

        def run(
            self,
            images,
            parameters=None,
            progress_callback=None,
            error_callback=None,
            captions=None,
        ):
            return [image.copy() for image in images]

        def run_video(
            self,
            source_path,
            parameters=None,
            progress_callback=None,
            error_callback=None,
        ):
            return still.copy()

    result = service.apply_plugin_to_pictures(None, DropsTheSound(), [1, 2, 3], {})
    assert result["notices"] == [
        {"plugin": "test-drops-the-sound", "message": no_sound, "index": 0},
        # The still is the third picture: its index counts the run, not run()'s batch.
        {"plugin": "test-drops-the-sound", "message": "Kept the colours.", "index": 2},
    ]
    assert result["errors"] == []
    assert result["output_picture_ids"] == [1, 2, 3]

    quiet = service.apply_plugin_to_pictures(None, Quiet(), [1, 2, 3], {})
    assert quiet["notices"] == []


def test_a_transparent_plugin_output_is_stored_as_a_png_with_its_alpha():
    """A background-removal plugin returns RGBA. On a JPEG source the cut-out
    is stored as a PNG with its alpha, and an opaque output stays a JPEG."""
    from pixlstash.db_models import Picture
    from pixlstash.image_plugins.base import ImagePlugin
    from pixlstash.image_plugins.service import apply_plugin_to_pictures

    class CutsOutTheFirst(ImagePlugin):
        name = "test-cuts-out-the-first"
        display_name = "test-cuts-out-the-first"

        def parameter_schema(self):
            return []

        def run(self, images, parameters=None, progress_callback=None, **_):
            cut_out = images[0].convert("RGBA")
            cut_out.putalpha(Image.new("L", cut_out.size, 40))
            return [cut_out, Image.new("RGB", images[1].size, (200, 10, 10))]

    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = os.path.join(temp_dir, "server_config.json")
        with Server(server_config_path=server_config_path) as server:

            def add_jpeg_sources(session: Session) -> list[int]:
                pics = []
                for color in ((30, 90, 150), (150, 90, 30)):
                    buf = BytesIO()
                    Image.new("RGB", (24, 24), color).save(buf, format="JPEG")
                    pics.append(
                        ImageUtils.create_picture_from_bytes(
                            image_root_path=server.vault.image_root,
                            image_bytes=buf.getvalue(),
                        )
                    )
                session.add_all(pics)
                session.commit()
                return [pic.id for pic in pics]

            result = apply_plugin_to_pictures(
                server,
                CutsOutTheFirst(),
                server.vault.db.run_task(add_jpeg_sources),
                {},
            )
            cut_out, opaque = server.vault.db.run_task(
                lambda session: [
                    session.get(Picture, pid) for pid in result["output_picture_ids"]
                ]
            )

            assert (cut_out.format, opaque.format) == ("PNG", "JPEG")
            with Image.open(server.vault.library_picture_path(cut_out.file_path)) as im:
                assert im.mode == "RGBA"
                assert im.getpixel((5, 5))[3] == 40


@pytest.mark.parametrize(
    ("plugin_name", "params", "alpha_at"),
    [
        # Filters that change colours keep the alpha where it was.
        ("brightness_contrast", {"brightness": 1.4}, {(2, 5): 0, (20, 5): 255}),
        ("blur_sharpen", {"mode": "blur"}, {(2, 5): 0, (20, 5): 255}),
        ("colour_filter", {"mode": "sepia"}, {(2, 5): 0, (20, 5): 255}),
        ("camera_filter", {}, {(2, 5): 0, (20, 5): 255}),
        ("pixelate", {}, {(2, 5): 0, (20, 5): 255}),
        # Plugins that move pixels move the alpha with them: the clear left
        # half is the top half once turned right.
        ("rotate", {"direction": "90_right"}, {(5, 2): 0, (5, 20): 255}),
        ("crop", {"left": 0.0, "right": 0.5}, {(2, 5): 0, (10, 5): 255}),
        ("scaling", {"scale_factor": "2.0"}, {(4, 10): 0, (40, 10): 255}),
    ],
)
def test_a_built_in_filter_keeps_a_transparent_pictures_transparency(
    monkeypatch, plugin_name, params, alpha_at
):
    """A picture with a clear left half, run through each built-in still
    filter, is stored as a PNG whose clear pixels are still clear."""
    from pixlstash.image_plugins import service
    from pixlstash.image_plugins.registry import get_image_plugin_manager

    captured = {}
    with tempfile.TemporaryDirectory() as temp_dir:
        source = os.path.join(temp_dir, "cut-out.png")
        image = Image.new("RGBA", (24, 24), (200, 120, 40, 255))
        image.paste((200, 120, 40, 0), (0, 0, 8, 24))
        # Detail for blur and pixelate to change.
        image.paste((20, 60, 220, 255), (14, 0, 16, 24))
        image.save(source, format="PNG")
        pic = SimpleNamespace(
            id=7, file_path=source, format="PNG", created_at=None, description=""
        )
        server = SimpleNamespace(
            vault=SimpleNamespace(
                db=SimpleNamespace(run_task=lambda _fn, _ids: [pic]),
                library_picture_path=lambda path: path,
            )
        )

        def fake_import(_server, _sources, entries, **_kwargs):
            captured["entries"] = entries
            return [8], [], [8]

        monkeypatch.setattr(service, "import_derived_outputs", fake_import)
        plugin = get_image_plugin_manager().get_plugin(plugin_name)
        service.apply_plugin_to_pictures(server, plugin, [7], params)

    [(data, ext)] = captured["entries"]
    assert ext == ".png"
    with Image.open(BytesIO(data)) as out:
        assert out.mode == "RGBA"
        assert {xy: out.getpixel(xy)[3] for xy in alpha_at} == alpha_at


@pytest.mark.parametrize(
    ("plugin_name", "params", "colour"),
    [
        # Handed the alpha with the picture.
        ("rotate", {"direction": "180"}, (200, 120, 40)),
        # Handed RGB, and the service puts the alpha back. Half as bright.
        ("brightness_contrast", {"brightness": 0.5}, (100, 60, 20)),
    ],
)
def test_a_built_in_filter_leaves_no_white_in_a_half_clear_pixel(
    monkeypatch, tmp_path, plugin_name, params, colour
):
    """The output keeps the alpha, so white mixed into the colour first would
    show as a pale edge on any other background."""
    from pixlstash.image_plugins.registry import get_image_plugin_manager

    source = str(tmp_path / "soft.png")
    image = Image.new("RGBA", (24, 24), (200, 120, 40, 128))
    # Something to turn: an output like its source is not stored.
    image.paste((20, 60, 220, 255), (20, 20, 24, 24))
    image.save(source)
    _result, [(data, _ext)] = _run_on_files(
        monkeypatch,
        get_image_plugin_manager().get_plugin(plugin_name),
        [source],
        params,
    )

    with Image.open(BytesIO(data)) as out:
        got = out.convert("RGBA").getpixel((12, 12))
    assert got[3] == 128
    assert max(abs(a - b) for a, b in zip(got[:3], colour)) <= 2, got


def test_a_plugin_that_does_not_keep_transparency_still_gets_rgb():
    """A third-party plugin that does not set ``transparency`` is handed RGB,
    laid over white, and a value it cannot mean is refused when it loads."""
    from pixlstash.image_plugins import service
    from pixlstash.image_plugins.base import ImagePlugin

    seen: list[tuple] = []

    class Records(ImagePlugin):
        name = "test-records-modes"
        display_name = "test-records-modes"

        def parameter_schema(self):
            return []

        def run(self, images, parameters=None, progress_callback=None, **_):
            seen.extend((image.mode, image.getpixel((0, 0))) for image in images)
            return [image.copy() for image in images]

    with tempfile.TemporaryDirectory() as temp_dir:
        source = os.path.join(temp_dir, "cut-out.png")
        Image.new("RGBA", (8, 8), (1, 2, 3, 0)).save(source, format="PNG")
        pic = SimpleNamespace(id=7, file_path=source, format="PNG", description="")
        server = SimpleNamespace(
            vault=SimpleNamespace(
                db=SimpleNamespace(run_task=lambda _fn, _ids: [pic]),
                library_picture_path=lambda path: path,
            )
        )
        result = service.apply_plugin_to_pictures(server, Records(), [7], {})

    assert seen == [("RGB", (255, 255, 255))]
    assert result["created_picture_ids"] == []

    class Misspelt(Records):
        transparency = "keep"

    with pytest.raises(TypeError, match="transparency"):
        Misspelt().plugin_schema()


def _write_animation(path: str, fmt: str) -> None:
    """Three 24x16 frames, each a colour of its own with a clear strip.

    The strip is away from the edges: the WebP writer crops a clear edge off a
    frame and its reader then reports no transparency at all.
    """
    frames = []
    for colour in ((200, 40, 40), (40, 200, 40), (40, 40, 200)):
        frame = Image.new("RGBA", (24, 16), (*colour, 255))
        frame.paste((0, 0, 0, 0), (9, 0, 15, 16))
        frames.append(frame)
    frames[0].save(
        path,
        format=fmt,
        save_all=True,
        append_images=frames[1:],
        duration=[100, 200, 300],
        loop=2,
        **({"disposal": 2} if fmt == "GIF" else {}),
    )


def _run_on_files(monkeypatch, plugin, sources: list[str], params: dict, **kwargs):
    """Run *plugin* on the files as pictures 7, 8, ... and return its answer and
    the encoded outputs. New pictures get the ids 101, 102, ..."""
    from pixlstash.image_plugins import service

    pictures = [
        SimpleNamespace(
            id=7 + place,
            file_path=source,
            format=os.path.splitext(source)[1][1:].upper(),
            created_at=None,
            description="",
        )
        for place, source in enumerate(sources)
    ]
    server = SimpleNamespace(
        vault=SimpleNamespace(
            db=SimpleNamespace(run_task=lambda _fn, _ids: pictures),
            library_picture_path=lambda path: path,
        )
    )
    imported = []

    def fake_import(_server, _sources, entries, **_kwargs):
        imported.extend(entries)
        new_ids = [101 + place for place in range(len(entries))]
        return new_ids, [], new_ids

    monkeypatch.setattr(service, "import_derived_outputs", fake_import)
    result = service.apply_plugin_to_pictures(
        server, plugin, [pic.id for pic in pictures], params, **kwargs
    )
    return result, imported


def _run_on_animation(monkeypatch, plugin, ext: str, fmt: str, params: dict):
    with tempfile.TemporaryDirectory() as temp_dir:
        source = os.path.join(temp_dir, f"moving{ext}")
        _write_animation(source, fmt)
        return _run_on_files(monkeypatch, plugin, [source], params)[1]


@pytest.mark.parametrize(
    ("ext", "fmt"), [(".gif", "GIF"), (".webp", "WEBP"), (".png", "PNG")]
)
def test_a_filter_keeps_every_frame_of_an_animated_picture(monkeypatch, ext, fmt):
    """Rotate on an animated picture gives an animation in the same format
    with every frame turned, each frame's duration, the loop count and the
    clear strip, not a still of the first frame."""
    from pixlstash.image_plugins.registry import get_image_plugin_manager

    plugin = get_image_plugin_manager().get_plugin("rotate")
    [(data, out_ext)] = _run_on_animation(
        monkeypatch, plugin, ext, fmt, {"direction": "90_right"}
    )

    assert out_ext == ext
    with Image.open(BytesIO(data)) as out:
        assert out.format == fmt
        assert out.n_frames == 3
        assert out.info.get("loop") == 2
        durations, colours, clear = [], [], []
        for index in range(3):
            out.seek(index)
            frame = out.convert("RGBA")
            durations.append(out.info.get("duration"))
            # Turned right, the clear strip runs across rows 9 to 14.
            assert frame.size == (16, 24)
            clear.append(frame.getpixel((8, 11))[3])
            colours.append(int(np.argmax(frame.getpixel((8, 20))[:3])))
    assert durations == [100, 200, 300]
    assert clear == [0, 0, 0]
    assert colours == [0, 1, 2]


def test_a_filter_that_cannot_animate_refuses_an_animated_picture(monkeypatch):
    """A plugin that does not set ``supports_animation`` is not run on an
    animated GIF, so it never stores a still in its place."""
    from pixlstash.image_plugins.base import ImagePlugin

    ran: list[int] = []

    class Stills(ImagePlugin):
        name = "test-stills-only"
        display_name = "Stills only"

        def parameter_schema(self):
            return []

        def run(self, images, parameters=None, progress_callback=None, **_):
            ran.append(len(images))
            return [image.rotate(90) for image in images]

    with pytest.raises(ValueError, match="Stills only cannot keep the frames"):
        _run_on_animation(monkeypatch, Stills(), ".gif", "GIF", {})
    assert ran == []


@pytest.mark.parametrize(
    ("ext", "fmt"), [(".gif", "GIF"), (".webp", "WEBP"), (".png", "PNG")]
)
def test_a_colour_filter_keeps_the_transparency_of_every_frame(monkeypatch, ext, fmt):
    """Brightness gets each frame without its alpha and the service puts that
    frame's own alpha back, so the clear strip stays clear in every frame."""
    from pixlstash.image_plugins.registry import get_image_plugin_manager

    plugin = get_image_plugin_manager().get_plugin("brightness_contrast")
    assert plugin.transparency == "restore"
    [(data, out_ext)] = _run_on_animation(
        monkeypatch, plugin, ext, fmt, {"brightness": 0.5, "contrast": 1.0}
    )

    assert out_ext == ext
    with Image.open(BytesIO(data)) as out:
        assert out.n_frames == 3
        for index in range(3):
            out.seek(index)
            frame = out.convert("RGBA")
            assert out.info.get("duration") == (index + 1) * 100
            assert (frame.getpixel((12, 8))[3], frame.getpixel((4, 8))[3]) == (0, 255)
            # 200 at half brightness.
            assert abs(frame.getpixel((4, 8))[index] - 100) < 12


def test_a_plugin_that_keeps_no_transparency_gets_each_frame_over_white(
    monkeypatch, tmp_path
):
    """The colour stored under a frame's clear pixels never shows in the opaque
    frames such a plugin makes."""
    from pixlstash.image_plugins.base import ImagePlugin

    source = str(tmp_path / "moving.png")
    frames = [Image.new("RGBA", (8, 8), (*c, 0)) for c in ((255, 0, 0), (0, 0, 255))]
    for frame in frames:
        frame.paste((10, 20, 30, 255), (0, 0, 4, 8))
    frames[0].save(source, save_all=True, append_images=frames[1:], duration=100)
    seen: list[tuple] = []

    class Records(ImagePlugin):
        name = "test-records-frames"
        display_name = "test-records-frames"
        supports_animation = True

        def parameter_schema(self):
            return []

        def run(self, images, parameters=None, progress_callback=None, **_):
            seen.extend((im.getpixel((1, 1)), im.getpixel((6, 1))) for im in images)
            return [image.copy() for image in images]

    _run_on_files(monkeypatch, Records(), [source], {})
    assert seen == [((10, 20, 30), (255, 255, 255))] * 2


@pytest.mark.parametrize("ext", [".gif", ".webp", ".png"])
def test_a_filter_that_changes_no_frame_adds_no_animation(monkeypatch, tmp_path, ext):
    """An animation a filter leaves as it was is its own output, as a still is."""
    from pixlstash.image_plugins.registry import get_image_plugin_manager

    source = str(tmp_path / f"moving{ext}")
    _write_animation(source, ext[1:].upper())
    result, entries = _run_on_files(
        monkeypatch,
        get_image_plugin_manager().get_plugin("brightness_contrast"),
        [source],
        {"brightness": 1.0, "contrast": 1.0},
    )

    assert entries == []
    assert result["output_picture_ids"] == [7]
    assert result["duplicate_picture_ids"] == [7]
    assert result["skipped"] == []


def test_a_filter_turns_an_animated_webp_by_its_orientation_once(monkeypatch, tmp_path):
    """Every frame of a WebP stored on its side is filtered upright, and the
    result does not carry the orientation that would turn it again."""
    from pixlstash.image_plugins.registry import get_image_plugin_manager
    from pixlstash.utils.image_processing.orientation import exif_transposed

    frames = []
    for colour in ((200, 40, 40), (40, 40, 200)):
        # As stored: 24x16 with a white left edge, which is the top once turned.
        frame = Image.new("RGB", (24, 16), colour)
        frame.paste((250, 250, 250), (0, 0, 8, 16))
        frames.append(frame)
    exif = Image.Exif()
    exif[0x0112] = 6
    source = str(tmp_path / "side.webp")
    frames[0].save(
        source,
        save_all=True,
        append_images=frames[1:],
        duration=[100, 200],
        lossless=True,
        exif=exif,
    )
    _result, [(data, ext)] = _run_on_files(
        monkeypatch,
        get_image_plugin_manager().get_plugin("brightness_contrast"),
        [source],
        {"brightness": 0.5, "contrast": 1.0},
    )

    assert ext == ".webp"
    with Image.open(BytesIO(data)) as out:
        assert out.n_frames == 2
        for index, channel in enumerate((0, 2)):
            out.seek(index)
            frame = exif_transposed(out).convert("RGB")
            assert frame.size == (16, 24)
            assert min(frame.getpixel((8, 3))) > 100
            assert int(np.argmax(frame.getpixel((8, 16)))) == channel


def _gif_with_a_wider_last_frame(path: str, left: int) -> None:
    """The animation of ``_write_animation`` with its last frame moved *left*
    pixels right. Pillow then makes the picture wider when it gets there, and
    the size and frame count it gives before that do not show it."""
    solid = [Image.new("RGB", (24, 16), colour) for colour in ("red", "lime", "blue")]
    solid[0].save(path, save_all=True, append_images=solid[1:], duration=100)
    with open(path, "rb") as handle:
        data = bytearray(handle.read())
    # The image descriptor after the last graphic control block (8 bytes).
    descriptor = data.rindex(b"\x21\xf9\x04") + 8
    assert data[descriptor] == 0x2C
    data[descriptor + 1 : descriptor + 3] = left.to_bytes(2, "little")
    with open(path, "wb") as handle:
        handle.write(data)


def test_an_animation_over_the_pixel_limit_is_refused_before_it_is_read(
    monkeypatch, tmp_path
):
    """The frame count and size are enough to refuse it: no frame is decoded."""
    from pixlstash.utils.image_processing import animation

    source = str(tmp_path / "moving.gif")
    _write_animation(source, "GIF")
    # Three 24x16 frames are 1152 pixels, and the limit is twice this value.
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 575)

    with Image.open(source) as img:
        monkeypatch.setattr(
            animation.ImageSequence, "Iterator", lambda _img: pytest.fail("decoded")
        )
        with pytest.raises(animation.AnimationTooLargeError):
            animation.animation_frames(img)
    monkeypatch.undo()

    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 576)
    with Image.open(source) as img:
        assert len(animation.animation_frames(img)[0]) == 3


# 18: the wider last frame takes the total over the limit. 76: that frame alone
# is over it, and Pillow refuses to open it.
@pytest.mark.parametrize("left", [18, 76])
def test_a_frame_that_makes_the_animation_too_large_stops_the_read(
    monkeypatch, tmp_path, left
):
    """The size known before the read is under the limit, so the total is
    counted again frame by frame."""
    from pixlstash.image_plugins import service

    source = str(tmp_path / "wider.gif")
    _gif_with_a_wider_last_frame(source, left)
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 700)

    with pytest.raises(ValueError, match="too many or too large"):
        service._read_animation(source, 7)


def _animation_filter(**attributes):
    """A filter on whole animations that inverts, or does what *attributes* say."""
    from pixlstash.image_plugins.base import ImagePlugin

    class Inverts(ImagePlugin):
        name = "test-inverts"
        display_name = "Invert"
        supports_animation = True

        def parameter_schema(self):
            return []

        def run(self, images, parameters=None, progress_callback=None, **kwargs):
            outputs = [image.point(lambda value: 255 - value) for image in images]
            if len(images) == 3:
                self.on_frames(outputs, kwargs.get("error_callback"))
            for place in range(len(images)):
                self.report_progress(
                    progress_callback,
                    current=place + 1,
                    total=len(images),
                    message=f"Inverted image {place + 1}/{len(images)}",
                )
            return outputs

        def on_frames(self, outputs, error_callback):
            """Three images are the frames of one animation in these tests."""

    return type("Filter", (Inverts,), attributes)()


def _fail_on_a_frame(self, outputs, error_callback):
    self.report_error(
        error_callback, index=1, message="Failed", details={"error": "bad pixels"}
    )


def _resize_a_frame(self, outputs, error_callback):
    outputs[1] = outputs[1].resize((8, 8))


@pytest.mark.parametrize(
    ("attributes", "break_file", "reason"),
    [
        pytest.param(
            {"supports_animation": False}, None, "cannot keep the frames", id="stills"
        ),
        pytest.param({}, "large", "too many or too large", id="too-large"),
        pytest.param({}, "cut", "could not be read", id="unreadable"),
        pytest.param(
            {"on_frames": _fail_on_a_frame}, None, "failed on a frame", id="error"
        ),
        pytest.param(
            {"on_frames": _resize_a_frame}, None, "different sizes", id="sizes"
        ),
    ],
)
def test_an_animated_picture_a_filter_cannot_keep_is_left_out_of_the_run(
    monkeypatch, tmp_path, attributes, break_file, reason
):
    """The stills in the selection are filtered. The animated picture is left
    as it was, and the answer says which one it is and why."""
    stills = [str(tmp_path / name) for name in ("first.png", "last.png")]
    for path in stills:
        Image.new("RGB", (8, 8), (10, 20, 30)).save(path)
    moving = str(tmp_path / "moving.gif")
    _write_animation(moving, "GIF")
    if break_file == "large":
        monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 575)
    elif break_file == "cut":
        with open(moving, "rb") as handle:
            data = handle.read()
        with open(moving, "wb") as handle:
            # Inside the pixels of the second frame.
            second = data.index(b"\x21\xf9\x04", data.index(b"\x21\xf9\x04") + 1)
            handle.write(data[: second + 60])

    plugin = _animation_filter(**attributes)
    result, entries = _run_on_files(
        monkeypatch, plugin, [stills[0], moving, stills[1]], {}
    )

    assert [ext for _data, ext in entries] == [".png", ".png"]
    assert result["created_picture_ids"] == [101, 102]
    assert result["output_picture_ids"] == [101, 8, 102]
    # Not "already in your library": nothing was made of it.
    assert result["duplicate_picture_ids"] == []
    [skipped] = result["skipped"]
    assert skipped["picture_id"] == 8
    assert reason in skipped["reason"]
    [error] = result["errors"]
    assert error["index"] == 1
    assert skipped["reason"] in error["message"]
    if break_file is None and "on_frames" in attributes and reason.startswith("failed"):
        assert error["details"]["error"] == "bad pixels"

    # Nothing is left to run when it is the only picture.
    with pytest.raises(ValueError, match=reason):
        _run_on_files(monkeypatch, plugin, [moving], {})


@pytest.mark.parametrize("cut", [4, 10])
def test_a_gif_cut_in_its_second_frame_header_is_a_still(monkeypatch, tmp_path, cut):
    """Pillow reads its first frame and fails only when it looks for a second,
    so it is filtered as the one-frame picture it shows."""
    source = str(tmp_path / "cut.gif")
    _write_animation(source, "GIF")
    with open(source, "rb") as handle:
        data = handle.read()
    second = data.index(b"\x21\xf9\x04", data.index(b"\x21\xf9\x04") + 1)
    with open(source, "wb") as handle:
        handle.write(data[: second + cut])

    result, [(out_data, _ext)] = _run_on_files(
        monkeypatch, _animation_filter(), [source], {}
    )

    assert result["skipped"] == []
    with Image.open(BytesIO(out_data)) as out:
        assert getattr(out, "n_frames", 1) == 1


def test_an_error_names_the_picture_by_its_place_in_the_selection(
    monkeypatch, tmp_path
):
    """A filter counts the images it was handed. Animations and videos run on
    their own, so its place 0 is not the first picture of the selection."""

    def run(self, images, parameters=None, error_callback=None, **_):
        if len(images) == 1:
            self.report_error(error_callback, index=0, message="still")
        return [image.point(lambda value: 255 - value) for image in images]

    def run_video(self, source_path, parameters=None, error_callback=None, **_):
        self.report_error(error_callback, index=0, message="video")
        return b"clip", ".mp4"

    moving, still, video = (
        str(tmp_path / name) for name in ("moving.gif", "still.png", "clip.mp4")
    )
    _write_animation(moving, "GIF")
    Image.new("RGB", (8, 8), (10, 20, 30)).save(still)
    _write_test_video(video, 32, 24, 3)
    plugin = _animation_filter(run=run, run_video=run_video, supports_videos=True)

    result, _entries = _run_on_files(monkeypatch, plugin, [moving, video, still], {})

    places = {error["message"]: error["index"] for error in result["errors"]}
    assert places == {"video": 1, "still": 2}


def test_progress_counts_an_animation_as_one_picture(monkeypatch, tmp_path):
    """Three pictures are three steps, however many frames one of them has."""
    paths = [str(tmp_path / name) for name in ("a.gif", "b.png", "c.gif", "d.png")]
    for path in paths:
        if path.endswith(".gif"):
            _write_animation(path, "GIF")
        else:
            Image.new("RGB", (8, 8), (10, 20, 30)).save(path)

    result, _entries = _run_on_files(monkeypatch, _animation_filter(), paths, {})

    steps = [(event["current"], event["total"]) for event in result["progress"]]
    assert steps == [(1, 4), (2, 4), (3, 4), (4, 4)]
    assert [event["progress"] for event in result["progress"]] == [25, 50, 75, 100]


def test_a_notice_about_an_animation_names_its_picture(monkeypatch, tmp_path):
    """The plugin counts frames; the notice counts the pictures of the run."""
    from pixlstash.image_plugins.base import ImagePlugin

    class DropsTheProfile(ImagePlugin):
        name = "test-drops-the-profile"
        supports_animation = True
        reports_notices = True

        def parameter_schema(self):
            return []

        def run(self, images, parameters=None, notice_callback=None, **_):
            self.report_notice(
                notice_callback, message=f"{len(images)} images.", index=0
            )
            return [image.convert("RGB").rotate(180) for image in images]

    still, moving = str(tmp_path / "a.png"), str(tmp_path / "b.gif")
    Image.new("RGB", (8, 8), (10, 20, 30)).save(still)
    _write_animation(moving, "GIF")

    result, _entries = _run_on_files(
        monkeypatch, DropsTheProfile(), [still, moving], {}
    )

    assert result["notices"] == [
        {"plugin": "test-drops-the-profile", "message": "3 images.", "index": 1},
        {"plugin": "test-drops-the-profile", "message": "1 images.", "index": 0},
    ]


def test_encoded_plugin_output_is_returned_untouched():
    """Video sources and pre-encoded bytes must not be re-muxed for metadata."""
    from pixlstash.image_plugins.service import _save_output_images

    with tempfile.TemporaryDirectory() as temp_dir:
        source = os.path.join(temp_dir, "clip.mp4")
        _write_test_video(source, 32, 24, 3)
        with open(source, "rb") as handle:
            encoded = handle.read()

        assert _save_output_images(encoded, "MP4", source) == (encoded, ".mp4")
        assert _save_output_images((encoded, "mp4"), "MP4", source) == (
            encoded,
            ".mp4",
        )
        assert _save_output_images(b"jpegbytes", "JPEG", source) == (
            b"jpegbytes",
            ".jpg",
        )


# ----------------------------------------------------------------------
# Extract frame: one frame of a video as a dated JPEG
# ----------------------------------------------------------------------


def _mean_grey(image: Image.Image) -> float:
    return float(np.asarray(image.convert("L")).mean())


def test_extract_frame_takes_the_frame_on_screen_at_the_time():
    """Frame i of the test clip is grey i * 20 at 12 fps: the frame shown at t
    is the one that started at or before t, and a time past the end is the
    last frame rather than an error."""
    from pixlstash.image_plugins.registry import get_image_plugin_manager

    plugin = get_image_plugin_manager().get_plugin("extract_frame")
    assert plugin is not None
    assert (plugin.supports_images, plugin.supports_videos) == (False, True)

    with tempfile.TemporaryDirectory() as temp_dir:
        source = os.path.join(temp_dir, "clip.mp4")
        _write_test_video(source, 32, 24, 6)
        for seconds, grey in ((0.0, 0), (3 / 12, 60), (0.24, 40), (99.0, 100)):
            frame = plugin.run_video(source, {"time": seconds})
            assert frame.size == (32, 24)
            assert abs(_mean_grey(frame) - grey) < 8, (seconds, _mean_grey(frame))

        # Refused, not guessed: a bad time and a still picture both fail.
        for bad in ("soon", "nan", "inf", float("-inf")):
            with pytest.raises(ValueError, match="number of seconds"):
                plugin.run_video(source, {"time": bad})
        with pytest.raises(ValueError, match="videos only"):
            plugin.run([Image.new("RGB", (8, 8))])


@pytest.mark.parametrize("kind", sorted(_VARIABLE_RATES))
def test_extract_frame_on_a_variable_rate_clip_takes_the_frame_on_screen(
    tmp_path, kind
):
    """A phone clip's frame rate varies. The frame at t is still the last one
    that started at or before t after the first frame, as the lightbox shows
    it, not the one OpenCV's frame-number seek lands on."""
    from pixlstash.image_plugins.registry import get_image_plugin_manager

    plugin = get_image_plugin_manager().get_plugin("extract_frame")
    clip = _write_variable_rate_clip(tmp_path, kind)
    at_ms = _VARIABLE_RATES[kind][1]
    for seconds in (0.0, 0.3, 0.76, 1.21, 1.4, 5.0):
        shown = max(n for n in range(30) if at_ms(n) <= seconds * 1000 + 0.5)
        frame = plugin.run_video(clip, {"time": seconds})
        assert abs(_mean_grey(frame) - _shade(shown)) < 4, (seconds, shown)


def test_extract_frame_refuses_a_video_whose_frames_carry_no_times(monkeypatch, caplog):
    """No time can be placed on such a clip, so the plugin says so rather
    than return some other frame."""
    from pixlstash.image_plugins.registry import get_image_plugin_manager
    from pixlstash.utils.image_processing.video_utils import VideoUtils

    class Untimed(_Untimed):
        def isOpened(self):
            return True

        def release(self):
            return None

    monkeypatch.setattr(VideoUtils, "open_capture", staticmethod(lambda _p: Untimed()))
    plugin = get_image_plugin_manager().get_plugin("extract_frame")
    with pytest.raises(ValueError, match="carry no times"):
        plugin.run_video("untimed.mp4", {"time": 0.5})
    assert "untimed.mp4: its frames carry no usable times" in caplog.text


def test_extracted_frame_is_saved_as_a_jpeg_dated_like_the_video(monkeypatch):
    """Through ``apply_plugin_to_pictures``: the still is a JPEG whose EXIF
    date, read back the way import reads it, is the video's ``created_at``
    (stored naive, meaning UTC)."""
    from types import SimpleNamespace

    from pixlstash.image_plugins import service
    from pixlstash.image_plugins.registry import get_image_plugin_manager

    video_date = datetime(2024, 5, 17, 18, 30, 5)
    captured = {}

    with tempfile.TemporaryDirectory() as temp_dir:
        source = os.path.join(temp_dir, "clip.mp4")
        _write_test_video(source, 32, 24, 6)
        video = SimpleNamespace(id=7, created_at=video_date, description="")
        first_frame = Image.new("RGB", (32, 24))
        monkeypatch.setattr(
            service,
            "_load_input_images",
            lambda _server, _ids: [(video, first_frame, "MP4", source)],
        )

        def fake_import(_server, sources, entries, *, stack=True, **_kwargs):
            captured["entries"] = entries
            captured["stack"] = stack
            return [8], [], [8]

        monkeypatch.setattr(service, "import_derived_outputs", fake_import)
        plugin = get_image_plugin_manager().get_plugin("extract_frame")
        result = service.apply_plugin_to_pictures(None, plugin, [7], {"time": 0.25})

    assert result["created_picture_ids"] == [8]
    assert captured["stack"] is True
    [(data, ext)] = captured["entries"]
    assert ext == ".jpg"
    with Image.open(BytesIO(data)) as out:
        assert out.format == "JPEG"
        assert abs(_mean_grey(out) - 60) < 8
    assert ImageUtils.extract_created_at_from_metadata(data) == video_date.replace(
        tzinfo=timezone.utc
    )


def test_video_still_without_a_date_invents_none():
    from pixlstash.image_plugins.service import _save_output_images

    data, ext = _save_output_images(Image.new("RGB", (8, 8)), "MP4", None)
    assert ext == ".jpg"
    with Image.open(BytesIO(data)) as out:
        assert out.format == "JPEG"
        assert not out.getexif()


def _jpeg_with_exif_dates(exif_ifd: dict, image_ifd: dict) -> bytes:
    buf = BytesIO()
    exif = {"0th": image_ifd, "Exif": exif_ifd, "GPS": {}, "1st": {}}
    Image.new("RGB", (8, 8)).save(buf, format="JPEG", exif=piexif.dump(exif))
    return buf.getvalue()


@pytest.mark.parametrize(
    ("exif_ifd", "image_ifd", "expected"),
    [
        # A scanner writes only the time it digitised the print.
        (
            {
                piexif.ExifIFD.DateTimeDigitized: b"2015:06:01 10:00:00",
                piexif.ExifIFD.OffsetTimeDigitized: b"+00:00",
            },
            {},
            datetime(2015, 6, 1, 10, 0, tzinfo=timezone.utc),
        ),
        # DateTime is when the file last changed: the scan date comes first.
        (
            {
                piexif.ExifIFD.DateTimeDigitized: b"2015:06:01 10:00:00",
                piexif.ExifIFD.OffsetTimeDigitized: b"+02:00",
                piexif.ExifIFD.OffsetTime: b"+05:00",
            },
            {piexif.ImageIFD.DateTime: b"2024:01:02 03:04:05"},
            datetime(2015, 6, 1, 8, 0, tzinfo=timezone.utc),
        ),
        # The time it was taken comes before both.
        (
            {
                piexif.ExifIFD.DateTimeOriginal: b"2010:02:03 04:05:06",
                piexif.ExifIFD.OffsetTimeOriginal: b"+00:00",
                piexif.ExifIFD.DateTimeDigitized: b"2015:06:01 10:00:00",
            },
            {piexif.ImageIFD.DateTime: b"2024:01:02 03:04:05"},
            datetime(2010, 2, 3, 4, 5, 6, tzinfo=timezone.utc),
        ),
        # Some cameras write a zone of blanks: the next zone counts.
        (
            {
                piexif.ExifIFD.DateTimeOriginal: b"2010:02:03 04:05:06",
                piexif.ExifIFD.OffsetTimeOriginal: b"   :  ",
                piexif.ExifIFD.OffsetTime: b"+01:00",
            },
            {},
            datetime(2010, 2, 3, 3, 5, 6, tzinfo=timezone.utc),
        ),
        # Spaces and tabs in a zone do not cost the zone.
        (
            {
                piexif.ExifIFD.DateTimeOriginal: b"2010:02:03 04:05:06",
                piexif.ExifIFD.OffsetTimeOriginal: b"+05: 30",
            },
            {},
            datetime(2010, 2, 2, 22, 35, 6, tzinfo=timezone.utc),
        ),
        (
            {
                piexif.ExifIFD.DateTimeOriginal: b"2010:02:03 04:05:06",
                piexif.ExifIFD.OffsetTimeOriginal: b"\t+05:30\t",
            },
            {},
            datetime(2010, 2, 2, 22, 35, 6, tzinfo=timezone.utc),
        ),
        # A clock that was never set writes zeros: the next date counts.
        (
            {
                piexif.ExifIFD.DateTimeOriginal: b"0000:00:00 00:00:00",
                piexif.ExifIFD.DateTimeDigitized: b"    :  :     :  :  ",
                piexif.ExifIFD.OffsetTime: b"+00:00",
            },
            {piexif.ImageIFD.DateTime: b"2024-01-02 03:04:05"},
            datetime(2024, 1, 2, 3, 4, 5, tzinfo=timezone.utc),
        ),
    ],
    ids=[
        "digitized-only",
        "digitized-before-datetime",
        "original-first",
        "blank-zone",
        "zone-with-a-space",
        "zone-between-tabs",
        "zero-dates-then-dashes",
    ],
)
def test_exif_capture_date_order(exif_ifd, image_ifd, expected):
    data = _jpeg_with_exif_dates(exif_ifd, image_ifd)
    assert ImageUtils.extract_created_at_from_metadata(data) == expected


def test_exif_date_is_read_beside_a_tag_of_an_unknown_type():
    # Action cameras write a tag without a type. It must not cost the date.
    comment = piexif.ExifIFD.UserComment
    data = _jpeg_with_exif_dates(
        {
            piexif.ExifIFD.DateTimeOriginal: b"2010:02:03 04:05:06",
            piexif.ExifIFD.OffsetTimeOriginal: b"+00:00",
            comment: b"comment",
        },
        {},
    )
    typed = struct.pack(">HH", comment, 7)
    assert data.count(typed) == 1
    data = data.replace(typed, struct.pack(">HH", comment, 0))
    assert ImageUtils.extract_created_at_from_metadata(data) == datetime(
        2010, 2, 3, 4, 5, 6, tzinfo=timezone.utc
    )


def test_a_tiff_is_dated_by_its_tags():
    exif = Image.Exif()
    exif[ExifTags.Base.DateTime] = "2010:02:03 04:05:06"
    buf = BytesIO()
    Image.new("RGB", (8, 8)).save(buf, format="TIFF", exif=exif)
    assert ImageUtils.extract_created_at_from_metadata(buf.getvalue()) == datetime(
        2010, 2, 3, 4, 5, 6
    ).astimezone(timezone.utc)


def test_a_png_is_dated_by_the_exif_it_stores_as_text():
    exif = Image.Exif()
    exif[ExifTags.Base.DateTime] = "2010:02:03 04:05:06"
    raw = exif.tobytes()
    info = PngImagePlugin.PngInfo()
    info.add_text("Raw profile type exif", f"\nexif\n{len(raw):8}\n{raw.hex()}\n")
    buf = BytesIO()
    Image.new("RGB", (8, 8)).save(buf, format="PNG", pnginfo=info)
    assert ImageUtils.extract_created_at_from_metadata(buf.getvalue()) == datetime(
        2010, 2, 3, 4, 5, 6
    ).astimezone(timezone.utc)


def _jpeg_with_exif_date(date_text: str) -> bytes:
    # The date it was taken, with no offset tag.
    date = {piexif.ExifIFD.DateTimeOriginal: date_text.encode()}
    return _jpeg_with_exif_dates(date, {})


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="needs time.tzset (POSIX)")
def test_exif_date_without_offset_uses_the_offset_in_force_on_that_date(
    monkeypatch,
):
    # A camera that writes no offset tag records local wall time. The offset to
    # apply is the one in force on the photo's date, not today's: a summer
    # photo read in winter (or the reverse) must not move by an hour.
    monkeypatch.setenv("TZ", "America/Chicago")
    time.tzset()
    try:
        summer = ImageUtils.extract_created_at_from_metadata(
            _jpeg_with_exif_date("2024:06:01 10:00:00")
        )
        winter = ImageUtils.extract_created_at_from_metadata(
            _jpeg_with_exif_date("2024:01:15 10:00:00")
        )
    finally:
        monkeypatch.undo()
        time.tzset()
    assert summer == datetime(2024, 6, 1, 15, 0, tzinfo=timezone.utc)
    assert winter == datetime(2024, 1, 15, 16, 0, tzinfo=timezone.utc)


class _WindowsDatetime(datetime):
    """A datetime that, like Windows, cannot convert local times before 1970."""

    def astimezone(self, tz=None):
        if self.tzinfo is None and self.year < 1970:
            raise OSError(22, "Invalid argument")
        return super().astimezone(tz)


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="needs time.tzset (POSIX)")
def test_exif_date_before_1970_keeps_its_date_where_the_system_cannot_convert_it(
    monkeypatch,
):
    # Scanned photos often carry dates before 1970. On Windows, converting such
    # a local time raises OSError, and the photo must still get its EXIF date.
    monkeypatch.setattr(image_utils_module, "datetime", _WindowsDatetime)
    monkeypatch.setenv("TZ", "America/Chicago")
    time.tzset()
    try:
        summer = ImageUtils.extract_created_at_from_metadata(
            _jpeg_with_exif_date("1965:07:01 12:00:00")
        )
        leap_day = ImageUtils.extract_created_at_from_metadata(
            _jpeg_with_exif_date("1964:02:29 12:00:00")
        )
    finally:
        monkeypatch.undo()
        time.tzset()
    assert summer == datetime(1965, 7, 1, 17, 0, tzinfo=timezone.utc)
    assert leap_day == datetime(1964, 2, 29, 18, 0, tzinfo=timezone.utc)


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="needs time.tzset (POSIX)")
def test_exif_date_before_1970_logs_the_substitute_offset_at_info(monkeypatch, caplog):
    # The year-2000 offset is a substitute, so it is logged where a person
    # reading the default log sees it: the date, the error and the offset.
    monkeypatch.setattr(image_utils_module, "datetime", _WindowsDatetime)
    monkeypatch.setenv("TZ", "America/Chicago")
    time.tzset()
    try:
        with caplog.at_level(logging.INFO, logger=image_utils_module.__name__):
            ImageUtils.extract_created_at_from_metadata(
                _jpeg_with_exif_date("1965:07:01 12:00:00")
            )
    finally:
        monkeypatch.undo()
        time.tzset()
    messages = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.INFO and record.name == image_utils_module.__name__
    ]
    assert any(
        "1965:07:01 12:00:00" in message
        and "Invalid argument" in message
        and "-1 day, 19:00:00" in message
        for message in messages
    ), f"expected an INFO record naming the date, error and offset: {messages}"


# ---------------------------------------------------------------------------
# Registry loading rules (issue #968). No Server, and no dependency on the
# shipped built-ins: both directories are temporary, so these cost a few
# milliseconds and cannot be broken by a change to a real built-in.
# ---------------------------------------------------------------------------

_CONCRETE_PLUGIN = """
from pixlstash.image_plugins.base import ImagePlugin


class {cls}(ImagePlugin):
    name = "{name}"
    display_name = "{name}"

    def parameter_schema(self):
        return []

    def run(self, images, parameters=None, progress_callback=None,
            error_callback=None, captions=None):
        return list(images)
"""


def _write(folder: str, filename: str, source: str) -> str:
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, filename)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(source)
    return path


def _manager(temp_dir: str):
    """A manager over two temporary directories, both possibly empty."""
    from pixlstash.image_plugins.registry import ImagePluginManager

    return ImagePluginManager(
        built_in_dir=os.path.join(temp_dir, "built-in"),
        user_dir=os.path.join(temp_dir, "user"),
    )


def test_registry_prefers_the_concrete_class_over_an_abstract_intermediate():
    with tempfile.TemporaryDirectory() as temp_dir:
        _write(
            os.path.join(temp_dir, "user"),
            "layered.py",
            '''
from pixlstash.image_plugins.base import ImagePlugin


class Intermediate(ImagePlugin):
    """Defined first, and abstract: `run` is left to subclasses."""

    name = "intermediate"

    def parameter_schema(self):
        return []


class Real(Intermediate):
    name = "layered"
    display_name = "Layered"

    def run(self, images, parameters=None, progress_callback=None,
            error_callback=None, captions=None):
        return list(images)
''',
        )
        manager = _manager(temp_dir)
        manager.reload()

        assert type(manager.get_plugin("layered")).__name__ == "Real"
        assert manager.get_plugin("intermediate") is None
        assert manager.list_errors() == []


def test_a_file_whose_only_plugin_class_is_abstract_names_the_missing_method():
    """The abstract skip must not cost the diagnostic for a forgotten method."""
    with tempfile.TemporaryDirectory() as temp_dir:
        path = _write(
            os.path.join(temp_dir, "user"),
            "forgetful.py",
            """
from pixlstash.image_plugins.base import ImagePlugin


class Forgetful(ImagePlugin):
    name = "forgetful"

    def parameter_schema(self):
        return []
""",
        )
        manager = _manager(temp_dir)
        manager.reload()

        assert manager.get_plugin("forgetful") is None
        errors = manager.list_errors()
        assert len(errors) == 1
        assert errors[0]["file"] == path
        assert "Forgetful" in errors[0]["message"]
        assert "run" in errors[0]["message"]


def test_a_malformed_models_header_is_refused_at_load_not_at_request_time():
    """`list_plugins()` runs unguarded, so one bad header must not reach it.

    Declaring the single dict the docs show as an *entry*, unwrapped, is the
    natural mistake. Before the registry probed the schema at load, this
    registered fine and then raised inside the comprehension in
    `list_plugins()`, taking `GET /pictures/plugins` down for every plugin.
    """
    with tempfile.TemporaryDirectory() as temp_dir:
        path = _write(
            os.path.join(temp_dir, "user"),
            "unwrapped.py",
            """
from pixlstash.image_plugins.base import ImagePlugin


class Unwrapped(ImagePlugin):
    name = "unwrapped"
    models = {"name": "example/model", "license": "MIT"}

    def parameter_schema(self):
        return []

    def run(self, images, parameters=None, **kwargs):
        return images
""",
        )
        _write(
            os.path.join(temp_dir, "user"),
            "wellformed.py",
            """
from pixlstash.image_plugins.base import ImagePlugin


class WellFormed(ImagePlugin):
    name = "wellformed"
    models = [{"name": "example/model", "license": "MIT"}]

    def parameter_schema(self):
        return []

    def run(self, images, parameters=None, **kwargs):
        return images
""",
        )
        manager = _manager(temp_dir)
        manager.reload()

        assert manager.get_plugin("unwrapped") is None
        errors = manager.list_errors()
        assert len(errors) == 1
        assert errors[0]["file"] == path
        # The message has to name the contract that was broken. The bare
        # `dict(...)` ValueError this used to raise said "dictionary update
        # sequence element #0 has length 1; 2 is required", which points at
        # nothing the plugin author wrote.
        assert "Unwrapped.models" in errors[0]["message"]
        assert "list" in errors[0]["message"]
        # The neighbour is still listed, which is the whole point: one bad
        # header costs its own plugin, not the endpoint.
        assert [schema["name"] for schema in manager.list_plugins()] == ["wellformed"]


def test_a_user_plugin_calling_sys_exit_is_a_load_error_not_a_server_exit():
    """A sys.exit() at import or in the schema costs only that one file."""
    with tempfile.TemporaryDirectory() as temp_dir:
        user_dir = os.path.join(temp_dir, "user")
        on_import = _write(user_dir, "exits_on_import.py", "import sys\nsys.exit(3)\n")
        in_schema = _write(
            user_dir,
            "exits_in_schema.py",
            """
import sys

from pixlstash.image_plugins.base import ImagePlugin


class Quitter(ImagePlugin):
    name = "quitter"

    def parameter_schema(self):
        sys.exit(3)

    def run(self, images, parameters=None, **kwargs):
        return images
""",
        )
        _write(
            os.path.join(temp_dir, "built-in"),
            "neighbour.py",
            _CONCRETE_PLUGIN.format(cls="Neighbour", name="neighbour"),
        )
        manager = _manager(temp_dir)
        manager.reload()

        errors = {error["file"]: error["message"] for error in manager.list_errors()}
        assert errors == {
            on_import: "Failed to import plugin module: SystemExit: 3",
            in_schema: "Failed to initialize plugin: SystemExit: 3",
        }
        assert [schema["name"] for schema in manager.list_plugins()] == ["neighbour"]


def test_a_plugin_whose_name_is_not_text_is_a_load_error_not_a_failed_reload():
    """A trailing comma makes ``name`` a tuple; that costs only its own file."""
    source = _CONCRETE_PLUGIN.format(cls="Trailing", name="trailing").replace(
        '    name = "trailing"\n', '    name = "trailing",\n'
    )
    assert 'name = "trailing",' in source, "the trailing comma did not take"
    with tempfile.TemporaryDirectory() as temp_dir:
        path = _write(os.path.join(temp_dir, "user"), "trailing.py", source)
        _write(
            os.path.join(temp_dir, "built-in"),
            "neighbour.py",
            _CONCRETE_PLUGIN.format(cls="Neighbour", name="neighbour"),
        )
        manager = _manager(temp_dir)
        manager.reload()

        assert manager.list_errors() == [
            {
                "file": path,
                "message": "Failed to initialize plugin: "
                "'tuple' object has no attribute 'strip'",
            }
        ]
        assert [schema["name"] for schema in manager.list_plugins()] == ["neighbour"]


def test_registry_ignores_a_plugin_class_the_file_only_imported():
    """A user file importing another plugin for reference must not ship it."""
    with tempfile.TemporaryDirectory() as temp_dir:
        helper_dir = os.path.join(temp_dir, "helpers")
        # Named `filmgrain` after the built-in below, so shipping the imported
        # class would replace that built-in - the compounding failure #968
        # describes, since a user plugin also wins a name collision.
        _write(
            helper_dir,
            "borrowed.py",
            _CONCRETE_PLUGIN.format(cls="Borrowed", name="filmgrain"),
        )
        _write(
            os.path.join(temp_dir, "built-in"),
            "filmgrain.py",
            _CONCRETE_PLUGIN.format(cls="FilmGrain", name="filmgrain"),
        )
        _write(
            os.path.join(temp_dir, "user"),
            "mine.py",
            "from borrowed import Borrowed  # noqa: F401\n"
            + _CONCRETE_PLUGIN.format(cls="Mine", name="mine"),
        )

        sys.path.insert(0, helper_dir)
        try:
            manager = _manager(temp_dir)
            manager.reload()
        finally:
            # The plugin module holds its own reference to the imported class,
            # so neither of these can un-import it out from under the manager.
            sys.path.remove(helper_dir)
            sys.modules.pop("borrowed", None)

        assert type(manager.get_plugin("mine")).__name__ == "Mine"
        assert type(manager.get_plugin("filmgrain")).__name__ == "FilmGrain"
        assert manager.list_errors() == []


def test_a_user_plugin_shadowing_a_built_in_is_reported_against_the_user_file():
    with tempfile.TemporaryDirectory() as temp_dir:
        _write(
            os.path.join(temp_dir, "built-in"),
            "filmgrain.py",
            _CONCRETE_PLUGIN.format(cls="FilmGrain", name="filmgrain"),
        )
        user_path = _write(
            os.path.join(temp_dir, "user"),
            "my_grain.py",
            _CONCRETE_PLUGIN.format(cls="MyGrain", name="filmgrain"),
        )
        manager = _manager(temp_dir)
        manager.reload()

        # User still wins, deliberately - but it is now visible, and it is the
        # user file that is named rather than the built-in it displaced.
        assert type(manager.get_plugin("filmgrain")).__name__ == "MyGrain"
        errors = manager.list_errors()
        assert len(errors) == 1
        assert errors[0]["file"] == user_path
        assert "filmgrain" in errors[0]["message"]
        assert "built-in" in errors[0]["message"]


def test_two_user_plugins_with_one_name_keep_the_first_and_are_not_errors():
    """Only a shadowed *built-in* is recorded; a user-vs-user clash still logs."""
    with tempfile.TemporaryDirectory() as temp_dir:
        user_dir = os.path.join(temp_dir, "user")
        _write(user_dir, "a_first.py", _CONCRETE_PLUGIN.format(cls="A", name="twin"))
        _write(user_dir, "b_second.py", _CONCRETE_PLUGIN.format(cls="B", name="twin"))
        manager = _manager(temp_dir)
        manager.reload()

        # Sorted order: a_first.py claims the name, b_second.py is the duplicate.
        assert type(manager.get_plugin("twin")).__name__ == "A"
        assert manager.list_errors() == []


def test_loading_image_plugins_does_not_wait_for_a_model_load():
    """A model load holds MODEL_CONSTRUCTION_LOCK for the whole download; the
    image plugins import no ML library, so loading them must not wait on it."""
    from pixlstash.utils.model_utils import MODEL_CONSTRUCTION_LOCK

    with tempfile.TemporaryDirectory() as temp_dir:
        _write(
            os.path.join(temp_dir, "user"),
            "grain.py",
            _CONCRETE_PLUGIN.format(cls="Grain", name="grain"),
        )
        manager = _manager(temp_dir)
        reloaded = threading.Event()

        def _reload():
            manager.reload()
            reloaded.set()

        reloader = threading.Thread(target=_reload, daemon=True)
        with MODEL_CONSTRUCTION_LOCK:
            reloader.start()
            finished = reloaded.wait(10)
        reloader.join()

        assert finished, "loading the plugins waited for the model lock"
        assert type(manager.get_plugin("grain")).__name__ == "Grain"


def test_pixelate_debug_output_goes_to_a_folder_only_its_owner_can_read(
    tmp_path, monkeypatch
):
    """The debug overlay is the picture itself, tinted: it must not land at a
    fixed name in the shared temp folder."""
    import cv2

    from pixlstash.image_plugins.registry import ImagePluginManager

    system_tmp = tmp_path / "systmp"
    system_tmp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(system_tmp))
    written = []
    real_imwrite = cv2.imwrite

    def recording_imwrite(path, image):
        written.append(path)
        return real_imwrite(path, image)

    monkeypatch.setattr(cv2, "imwrite", recording_imwrite)
    built_in = os.path.join(
        os.path.dirname(plugin_service.__file__), "..", "image_plugins", "built-in"
    )
    manager = ImagePluginManager(built_in, str(tmp_path / "user"))
    manager.reload()
    picture = Image.new("RGB", (16, 16), (200, 120, 40))

    manager.get_plugin("pixelate").run([picture], {"debug": True})

    assert len(written) == 2
    for path in written:
        folder = os.path.dirname(path)
        assert os.path.dirname(folder) == str(system_tmp)
        if os.name != "nt":
            # Windows synthesises st_mode (0o777 for any folder); its ACL is
            # not visible here.
            assert os.stat(folder).st_mode & 0o077 == 0


def test_a_plugin_run_loads_its_plugin_off_the_event_loop(monkeypatch):
    """A reload runs every plugin module and get_plugin waits for a reload in
    another thread; on the loop either stalls every request."""
    ran_on = {}

    class _Manager:
        def reload(self):
            ran_on["reload"] = threading.current_thread()

        def get_plugin(self, name):
            ran_on["get_plugin"] = threading.current_thread()
            return None

    def get_manager():
        ran_on["get_image_plugin_manager"] = threading.current_thread()
        return _Manager()

    monkeypatch.setattr(plugin_service, "get_image_plugin_manager", get_manager)
    loop_thread = threading.current_thread()

    with pytest.raises(ValueError, match="Plugin not found"):
        asyncio.run(
            plugin_service.run_plugin_on_pictures(None, "example-plugin", [1], {})
        )

    assert sorted(ran_on) == ["get_image_plugin_manager", "get_plugin", "reload"]
    assert [call for call, thread in ran_on.items() if thread is loop_thread] == []


class _FoundPluginManager:
    def reload(self):
        pass

    def get_plugin(self, name):
        return object()


def _library_runtime(name: str, notify):
    """A library and an open vault that records what it is told."""
    db = SimpleNamespace(is_open=True)
    vault = SimpleNamespace(is_open=True, db=db, image_root=f"/{name}", notify=notify)
    return SimpleNamespace(uuid=name, path=f"/{name}"), vault


def _leased_server(notify):
    """A server on one coherent library, with the real library coordinator."""
    library, vault = _library_runtime("library-a", notify)
    server = SimpleNamespace(
        vault=vault,
        auth=SimpleNamespace(vault_db=vault.db),
        library_registry=SimpleNamespace(active_library=lambda: library),
    )
    server.library_coordinator = LibraryGenerationCoordinator(server)
    return server


def _switch_library(server, library, vault, timeout: float) -> bool:
    """Switch the server to another library as the switch service does."""
    try:
        server.library_coordinator.begin_switch(timeout=timeout)
    except RuntimeError:
        return False
    server.vault = vault
    server.auth.vault_db = vault.db
    server.library_registry.active_library = lambda: library
    server.library_coordinator.publish_ready()
    return True


def test_a_cancelled_plugin_run_still_ends_its_progress(monkeypatch):
    """A cancel reaches the request awaiting a run but not the worker thread,
    which goes on to import the outputs: the run's progress must still end, and
    its pictures be announced, when the work does."""
    from pixlstash.event_types import EventType

    applying = threading.Event()
    release = threading.Event()

    def apply(*_args, **_kwargs):
        applying.set()
        release.wait(10)
        return {"created_picture_ids": [7], "output_picture_ids": [7]}

    monkeypatch.setattr(plugin_service, "get_image_plugin_manager", _FoundPluginManager)
    monkeypatch.setattr(plugin_service, "apply_plugin_to_pictures", apply)
    events = []
    server = _leased_server(lambda event, data: events.append((event, data)))

    async def scenario():
        run = asyncio.ensure_future(
            plugin_service.run_plugin_on_pictures(server, "example-plugin", [1], {})
        )
        assert await asyncio.to_thread(applying.wait, 5)
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run
        release.set()

    try:
        asyncio.run(scenario())  # returns once the worker thread has ended
    finally:
        release.set()

    statuses = [
        data["status"] for event, data in events if event == EventType.PLUGIN_PROGRESS
    ]
    assert statuses == ["started", "completed"]
    assert [
        data["ids"] for event, data in events if event == EventType.PICTURE_IMPORTED
    ] == [[7]]


def test_a_plugin_that_calls_sys_exit_fails_its_run_not_the_server(monkeypatch):
    """A SystemExit leaving the worker thread stops the event loop."""
    from pixlstash.event_types import EventType

    def apply(*_args, **_kwargs):
        sys.exit(3)

    monkeypatch.setattr(plugin_service, "get_image_plugin_manager", _FoundPluginManager)
    monkeypatch.setattr(plugin_service, "apply_plugin_to_pictures", apply)
    events = []
    server = _leased_server(lambda event, data: events.append((event, data)))

    with pytest.raises(RuntimeError, match="^SystemExit: 3$"):
        asyncio.run(
            plugin_service.run_plugin_on_pictures(server, "example-plugin", [1], {})
        )

    progress = [data for event, data in events if event == EventType.PLUGIN_PROGRESS]
    assert [data["status"] for data in progress] == ["started", "failed"]
    assert progress[-1]["message"] == "SystemExit: 3"


def test_a_cancelled_plugin_run_keeps_its_library_until_the_worker_ends(
    monkeypatch,
):
    """A cancel ends the request, and with it the request's library lease,
    while the worker goes on importing through ``server.vault``. A switch let
    through in that gap sends the outputs into the incoming library."""
    applying = threading.Event()
    release = threading.Event()
    written_to = []

    def apply(server, *_args, **_kwargs):
        applying.set()
        release.wait(10)
        written_to.append(server.vault)  # where the importer writes
        return {"created_picture_ids": [7], "output_picture_ids": [7]}

    monkeypatch.setattr(plugin_service, "get_image_plugin_manager", _FoundPluginManager)
    monkeypatch.setattr(plugin_service, "apply_plugin_to_pictures", apply)
    server = _leased_server(lambda event, data: None)
    first_vault = server.vault
    library_b, vault_b = _library_runtime("library-b", lambda event, data: None)
    switched = []

    async def scenario():
        request_lease = server.library_coordinator.acquire_read()
        run = asyncio.ensure_future(
            plugin_service.run_plugin_on_pictures(server, "example-plugin", [1], {})
        )
        try:
            assert await asyncio.to_thread(applying.wait, 5)
            run.cancel()
            with pytest.raises(asyncio.CancelledError):
                await run
        finally:
            server.library_coordinator.release_read(request_lease)
        switched.append(
            await asyncio.to_thread(_switch_library, server, library_b, vault_b, 0.2)
        )
        release.set()

    try:
        asyncio.run(scenario())  # returns once the worker thread has ended
    finally:
        release.set()

    assert written_to == [first_vault], "the outputs went to the incoming library"
    assert switched == [False]
    # The worker's lease ends with it: the switch goes through now.
    assert _switch_library(server, library_b, vault_b, 0.2)
    assert server.vault is vault_b


def test_a_plugin_run_cancelled_while_waiting_for_a_thread_never_starts(
    monkeypatch,
):
    """A cancel cannot stop a worker thread that runs, but one still queued
    behind busy threads has done nothing yet: it stops there, and its lease
    ends with it."""
    from concurrent.futures import ThreadPoolExecutor

    applied = []
    events = []
    monkeypatch.setattr(plugin_service, "get_image_plugin_manager", _FoundPluginManager)
    monkeypatch.setattr(
        plugin_service, "apply_plugin_to_pictures", lambda *a, **k: applied.append(a)
    )
    server = _leased_server(lambda event, data: events.append(data["status"]))
    library_b, vault_b = _library_runtime("library-b", lambda event, data: None)
    busy = threading.Event()
    switched = []

    async def scenario():
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        acquire_read = server.library_coordinator.acquire_read
        leased = asyncio.Event()

        def acquire_and_fill_the_pool():
            loop.run_in_executor(None, busy.wait, 10)
            leased.set()
            return acquire_read()

        server.library_coordinator.acquire_read = acquire_and_fill_the_pool
        run = asyncio.ensure_future(
            plugin_service.run_plugin_on_pictures(server, "example-plugin", [1], {})
        )
        await leased.wait()
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run
        busy.set()
        # Queued behind the worker: it runs once the worker has ended.
        switched.append(
            await loop.run_in_executor(
                None, _switch_library, server, library_b, vault_b, 5
            )
        )

    try:
        asyncio.run(scenario())
    finally:
        busy.set()

    assert applied == [], "the cancelled run went ahead"
    assert events == []
    assert switched == [True]


def test_a_plugin_run_is_refused_while_the_library_switches(monkeypatch):
    """No lease, no run: the run would otherwise read the outgoing library."""
    from fastapi import HTTPException

    applied = []
    monkeypatch.setattr(plugin_service, "get_image_plugin_manager", _FoundPluginManager)
    monkeypatch.setattr(
        plugin_service, "apply_plugin_to_pictures", lambda *a, **k: applied.append(a)
    )
    server = _leased_server(lambda event, data: None)
    server.library_coordinator.begin_switch(timeout=0.2)

    with pytest.raises(HTTPException) as refused:
        asyncio.run(
            plugin_service.run_plugin_on_pictures(server, "example-plugin", [1], {})
        )

    assert refused.value.status_code == 503
    assert applied == []
