"""Files derived from a video and cached beside its thumbnail (#2147, #2807).

The storyboard: eleven evenly spaced frames in one WebP, made on demand by
``GET /pictures/storyboards/{id}.webp``. It is keyed on the picture's stored
path like the thumbnail, so deleting a picture removes it and every move
carries it - including the two reference-folder routes that carried nothing,
not even the thumbnail, before this. The waveform is a second such kind.

The playable copy is not: one per picture, named by its id, with a
``video_copy`` row saying whether it is still fresh (#2807).
"""

import asyncio
import builtins
import gc
import io
import json
import logging
import os
import struct
import subprocess
import tempfile
import threading
import time
import tracemalloc
import weakref
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from PIL.PngImagePlugin import PngInfo
from sqlmodel import Session, select

from pixlstash.db_models import (
    Character,
    Face,
    Picture,
    PictureStack,
    ReferenceFolder,
    VideoCopy,
)
from pixlstash.image_loading_dataset_prepper import ImageLoadingDatasetPrepper
from pixlstash.routes.pictures import _thumbnails
from pixlstash import auth, maintenance
from pixlstash.server import Server
from pixlstash.services import layout_move_service, library_backup_service
from pixlstash.services.folder_structure_commit_service import _build_managed_picture
from pixlstash.services.library_settings_service import CaptionReadPlan
from pixlstash.tasks.face_extraction_task import (
    CROP_EXPAND_SCALE,
    FaceExtractionTask,
)
from pixlstash.tasks.face_model_refresh_task import FaceModelRefreshTask
from pixlstash.tasks.reference_folder_scan_task import ReferenceFolderScanTask
from pixlstash.tasks.thumbnail_generation_task import ThumbnailGenerationTask
from pixlstash.utils.image_processing import ffmpeg_utils, video_utils
from pixlstash.utils.image_processing.image_utils import (
    STORYBOARD_FRAMES,
    STORYBOARD_TILE_HEIGHT,
    THUMBNAIL_DIR_NAME,
    VIDEO_COPY_DIR,
    ImageUtils,
)
from pixlstash.utils.image_processing.video_utils import VIDEO_EXTENSIONS, VideoUtils
from pixlstash.utils.watermark import VIDEO_WATERMARK_REFUSAL
from pixlstash.vault import Vault
from tests.authz_guard import assert_real_route, no_spa_fallback  # noqa: F401
from tests.utils import closure_vars, named_pipe, reset_owner_auth

API = "/api/v1"
STORYBOARD = API + "/pictures/storyboards/{id}.webp"
WAVEFORM = API + "/pictures/waveforms/{id}.json"
COPY = API + "/pictures/video-copies/{id}"
COPY_STATUS = COPY + "/status"
COPY_FILE = COPY + ".mp4"
COPIES = API + "/library/video-copies"

pytestmark = pytest.mark.usefixtures("no_spa_fallback")


def _write_clip(path, frames, size=(32, 16)) -> str:
    """An mp4v clip whose frame ``n`` is flat grey ``shade(n)``."""
    writer = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*"mp4v"), 10.0, size)
    if not writer.isOpened():
        pytest.skip("no OpenCV video encoder available in this environment")
    for n in range(frames):
        writer.write(np.full((size[1], size[0], 3), _shade(n), dtype=np.uint8))
    writer.release()
    return path


def _shade(n: int) -> int:
    return 8 * n


def _rotate_90(path: str) -> str:
    """Write a 90-degree display matrix into the clip's track header."""
    data = bytearray(Path(path).read_bytes())
    at = data.find(b"tkhd")
    version = data[at + 4]
    header = (8 + 8 + 4 + 4 + 8) if version == 1 else (4 + 4 + 4 + 4 + 4)
    matrix_at = at + 4 + 4 + header + 8 + 2 + 2 + 2 + 2
    matrix = [0, 0x10000, 0, -0x10000 & 0xFFFFFFFF, 0, 0, 0, 0, 0x40000000]
    data[matrix_at : matrix_at + 36] = struct.pack(">9I", *matrix)
    Path(path).write_bytes(data)
    return path


def _mean(img: Image.Image) -> float:
    return float(np.asarray(img.convert("L")).mean())


# ---------------------------------------------------------------------------
# Frame extraction
# ---------------------------------------------------------------------------


def _expected_tiles(at_ms, frames, length_ms):
    """Tile ``i`` is the last frame at or before ``i / 10`` of *length_ms*."""
    moments = [
        length_ms * i / (STORYBOARD_FRAMES - 1) for i in range(STORYBOARD_FRAMES)
    ]
    return [max(n for n in range(frames) if at_ms(n) <= m + 0.5) for m in moments]


def _reported_length_ms(clip) -> float:
    cap = cv2.VideoCapture(clip)
    try:
        return cap.get(cv2.CAP_PROP_FRAME_COUNT) * 1000 / cap.get(cv2.CAP_PROP_FPS)
    finally:
        cap.release()


def test_tile_i_is_the_frame_on_screen_at_i_tenths_of_the_clip(tmp_path):
    clip = _write_clip(str(tmp_path / "thirty.mp4"), 30)
    frames = VideoUtils.extract_storyboard_frames(clip, STORYBOARD_FRAMES)
    assert len(frames) == STORYBOARD_FRAMES
    # 30 frames at 10 fps last 3 s, so tile i is at 0.3 s * i: frame 3i, and
    # the last tile, at the very end, is the last frame.
    for i, frame in enumerate(frames):
        expected = min(3 * i, 29)
        assert abs(_mean(frame) - _shade(expected)) < 4, (i, _mean(frame))


# Two clips of 30 frames whose frames are not evenly spaced in time, as ms
# per frame number: one fast then slow, one slow then fast. OpenCV seeks both
# to the wrong frame, the second one past its target.
_VARIABLE_RATES = {
    "fast-then-slow": (
        "if(lt(N,20),N*25,500+(N-20)*100)",
        lambda n: n * 25 if n < 20 else 500 + (n - 20) * 100,
    ),
    "slow-then-fast": (
        "if(lt(N,10),N*100,1000+(N-10)*25)",
        lambda n: n * 100 if n < 10 else 1000 + (n - 10) * 25,
    ),
}


def _write_variable_rate_clip(tmp_path, kind) -> str:
    exe = ffmpeg_utils.ffmpeg_executable()
    assert exe, "No ffmpeg found: put ffmpeg on PATH or set PIXLSTASH_FFMPEG."
    even = _write_clip(str(tmp_path / "even.mp4"), 30)
    clip = str(tmp_path / f"{kind}.mp4")
    retime = f"settb=1/1000,setpts='{_VARIABLE_RATES[kind][0]}'"
    cmd = [exe, "-y", "-loglevel", "error", "-i", even, "-vf", retime]
    cmd += ["-fps_mode", "passthrough", "-enc_time_base", "1:1000"]
    subprocess.run([*cmd, "-c:v", "mpeg4", "-q:v", "2", "-g", "6", clip], check=True)
    return clip


@pytest.mark.parametrize("kind", sorted(_VARIABLE_RATES))
@pytest.mark.parametrize("read_through", [True, False], ids=["short", "long"])
def test_a_variable_rate_tile_is_the_frame_at_its_moment(
    tmp_path, monkeypatch, kind, read_through
):
    """The lightbox seeks tile ``i`` to ``i / 10`` of the clip's length, so on
    a clip whose frames are not evenly spaced in time the tile is picked by
    time, not by frame number, whether the clip is read through or, as a long
    one is, sought tile by tile."""
    clip = _write_variable_rate_clip(tmp_path, kind)
    if not read_through:
        monkeypatch.setattr(video_utils, "STORYBOARD_READ_THROUGH_MAX_FRAMES", 0)
    frames = VideoUtils.extract_storyboard_frames(clip, STORYBOARD_FRAMES)
    assert len(frames) == STORYBOARD_FRAMES
    at_ms = _VARIABLE_RATES[kind][1]
    expected = _expected_tiles(at_ms, 30, _reported_length_ms(clip))
    for i, frame in enumerate(frames):
        assert abs(_mean(frame) - _shade(expected[i])) < 4, (i, expected, _mean(frame))


def _write_b_frame_avi(tmp_path) -> str:
    """A 30-frame AVI with B-frames, whose last frame has no time."""
    exe = ffmpeg_utils.ffmpeg_executable()
    assert exe, "No ffmpeg found: put ffmpeg on PATH or set PIXLSTASH_FFMPEG."
    even = _write_clip(str(tmp_path / "even.mp4"), 30)
    clip = str(tmp_path / "b-frames.avi")
    cmd = [exe, "-y", "-loglevel", "error", "-i", even]
    subprocess.run([*cmd, "-c:v", "mpeg4", "-q:v", "2", "-bf", "2", clip], check=True)
    cap = cv2.VideoCapture(clip)
    try:
        times = []
        while cap.grab():
            times.append(cap.get(cv2.CAP_PROP_POS_MSEC))
    finally:
        cap.release()
    assert len(times) == 30 and times[-1] == 0.0 < times[0], times
    return clip


@pytest.mark.parametrize("read_through", [True, False], ids=["short", "long"])
def test_a_last_frame_without_a_time_stays_last(tmp_path, monkeypatch, read_through):
    """An AVI with B-frames gives its last frame no time, which reads back as
    0 ms. It is still the last tile, not the first."""
    clip = _write_b_frame_avi(tmp_path)
    if not read_through:
        monkeypatch.setattr(video_utils, "STORYBOARD_READ_THROUGH_MAX_FRAMES", 0)
    frames = VideoUtils.extract_storyboard_frames(clip, STORYBOARD_FRAMES)
    assert len(frames) == STORYBOARD_FRAMES
    for i, frame in enumerate(frames):
        assert abs(_mean(frame) - _shade(min(3 * i, 29))) < 4, (i, _mean(frame))


@pytest.mark.parametrize("kind", sorted(_VARIABLE_RATES))
@pytest.mark.parametrize("margin_ms", [1000.0, 10.0])
def test_frame_at_is_the_frame_on_screen_at_its_time(
    tmp_path, monkeypatch, kind, margin_ms
):
    """The last frame at or before the time, as a paused player shows it. A
    small first margin makes a seek land past its target, which is then
    sought again from further back."""
    clip = _write_variable_rate_clip(tmp_path, kind)
    monkeypatch.setattr(video_utils, "_FRAME_AT_MARGIN_MS", margin_ms)
    at_ms = _VARIABLE_RATES[kind][1]
    cap = cv2.VideoCapture(clip)
    try:
        for target in [0, 60, 499, 500, 760, 1000, 1210, 1340, 1400, 2900, 9000]:
            expected = max(n for n in range(30) if at_ms(n) <= target)
            found = VideoUtils.frame_at(cap, clip, float(target))
            assert found is not None, target
            frame, landed = found
            assert landed == pytest.approx(at_ms(expected), abs=0.5), target
            assert abs(float(frame.mean()) - _shade(expected)) < 4, target
    finally:
        cap.release()


class _CountedSeeks:
    """A capture that counts its seeks."""

    def __init__(self, cap):
        self._cap = cap
        self.seeks = 0

    def __getattr__(self, name):
        return getattr(self._cap, name)

    def set(self, prop, value):
        self.seeks += 1
        return self._cap.set(prop, value)


def test_a_late_seek_is_corrected_in_at_most_three_seeks(tmp_path):
    """30 s at 60 fps, then 90 s at 5 fps, with a keyframe every 250 frames.
    In the slow part OpenCV counts frames at the average rate from a keyframe
    far back, and lands up to a minute past the target. Doubling the margin
    took up to 6 seeks for these frames; a step measured from the landing
    takes at most 3. Later targets land past the end, which still doubles."""
    exe = ffmpeg_utils.ffmpeg_executable()
    assert exe, "No ffmpeg found: put ffmpeg on PATH or set PIXLSTASH_FFMPEG."
    fast, slow = 30 * 60, 90 * 5
    clip = str(tmp_path / "sparse-keyframes.mp4")
    retime = f"settb=1/1000,setpts='if(lt(N,{fast}),N*1000/60,30000+(N-{fast})*200)'"
    cmd = [exe, "-y", "-loglevel", "error", "-f", "lavfi"]
    cmd += ["-i", "color=c=gray:size=32x16:rate=60", "-frames:v", str(fast + slow)]
    cmd += ["-vf", retime, "-fps_mode", "passthrough", "-enc_time_base", "1:1000"]
    subprocess.run([*cmd, "-c:v", "mpeg4", "-q:v", "5", "-g", "250", clip], check=True)
    cap = cv2.VideoCapture(clip)
    try:
        for target in (35_130, 40_130, 45_130, 50_130):  # between two frames
            counted = _CountedSeeks(cap)
            found = VideoUtils.frame_at(counted, clip, float(target))
            assert found is not None, target
            # The last 5 fps frame at or before the target.
            assert found[1] == pytest.approx(target - 130, abs=0.5), target
            assert counted.seeks <= 3, (target, counted.seeks)
    finally:
        cap.release()


class _RetrieveFailsAt:
    """A capture that decodes the frame at *failing_ms* but cannot hand it
    over, as a damaged frame in a long clip does."""

    def __init__(self, cap, failing_ms):
        self._cap = cap
        self._failing_ms = failing_ms

    def __getattr__(self, name):
        return getattr(self._cap, name)

    def retrieve(self):
        if abs(self._cap.get(cv2.CAP_PROP_POS_MSEC) - self._failing_ms) < 0.5:
            return False, None
        return self._cap.retrieve()


def test_frame_at_gives_nothing_when_a_frame_before_its_time_fails(tmp_path):
    """A frame on the way to the target that cannot be read leaves the frame
    on screen unknown, so the call fails rather than give an earlier frame."""
    clip = _write_clip(str(tmp_path / "thirty.mp4"), 30)
    cap = cv2.VideoCapture(clip)
    try:
        assert VideoUtils.frame_at(_RetrieveFailsAt(cap, 200.0), clip, 400.0) is None
    finally:
        cap.release()


class _SeekRefused:
    """A capture whose decoder refuses every seek: ``set`` returns False and
    the capture stays where it was."""

    def __init__(self, cap):
        self._cap = cap

    def __getattr__(self, name):
        return getattr(self._cap, name)

    def set(self, prop, value):
        return False


def test_frame_at_gives_nothing_when_the_capture_refuses_the_seek(tmp_path):
    """After ``first_frame_and_time`` has read two frames, a refused seek
    leaves the capture on the third, which is not the frame at 2 s."""
    clip = _write_clip(str(tmp_path / "thirty.mp4"), 30)
    cap = cv2.VideoCapture(clip)
    try:
        assert VideoUtils.first_frame_and_time(cap, clip) is not None
        assert VideoUtils.frame_at(_SeekRefused(cap), clip, 2000.0) is None
    finally:
        cap.release()


def _write_unindexed_mkv(tmp_path) -> str:
    """A 30-frame MKV written to a pipe, as a browser records a WebM: no index
    and no duration, so OpenCV reports a seek done but cannot move there."""
    exe = ffmpeg_utils.ffmpeg_executable()
    assert exe, "No ffmpeg found: put ffmpeg on PATH or set PIXLSTASH_FFMPEG."
    even = _write_clip(str(tmp_path / "even.mp4"), 30)
    clip = tmp_path / "recorded.mkv"
    cmd = [exe, "-y", "-loglevel", "error", "-i", even, "-c:v", "mpeg4"]
    cmd += ["-q:v", "2", "-f", "matroska", "pipe:1"]
    with clip.open("wb") as out:
        subprocess.run(cmd, stdout=out, check=True)
    return str(clip)


def test_frame_at_finds_its_frame_after_reads_on_an_unindexed_recording(tmp_path):
    """After ``first_frame_and_time`` has read two frames, frame_at goes back
    to the start and reads forward, at 0 s and later alike, out of order."""
    clip = _write_unindexed_mkv(tmp_path)
    cap = VideoUtils.open_capture(clip)
    try:
        _, first_ms = VideoUtils.first_frame_and_time(cap, clip)
        for target in (0, 900, 2500, 400, 0):
            found = VideoUtils.frame_at(cap, clip, first_ms + target)
            assert found is not None, target
            assert abs(float(found[0].mean()) - _shade(target // 100)) < 4, target
    finally:
        cap.release()


def test_extract_video_frames_leaves_out_a_frame_whose_seek_is_refused(
    tmp_path, monkeypatch
):
    """A refused seek would read frame 0 as frame 10, so no frame is given."""
    clip = _write_clip(str(tmp_path / "thirty.mp4"), 30)
    open_capture = VideoUtils.open_capture
    monkeypatch.setattr(
        VideoUtils,
        "open_capture",
        staticmethod(lambda path, *args: _SeekRefused(open_capture(path, *args))),
    )
    assert VideoUtils.extract_video_frames(clip, [10]) == []


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no named pipes on Windows")
def test_frame_at_does_not_reopen_a_clip_that_became_a_pipe(tmp_path):
    """frame_at opens the file again to go back to its start. By then another
    file can have the name, and opening a named pipe waits for a writer."""
    clip = _write_clip(str(tmp_path / "thirty.mp4"), 30)
    cap = VideoUtils.open_capture(clip)
    try:
        assert VideoUtils.frame_at(cap, clip, 400.0) is not None
        os.remove(clip)
        with named_pipe(clip) as freed:
            assert VideoUtils.frame_at(cap, clip, 400.0) is None
        assert freed == [], "the pipe was opened"
    finally:
        cap.release()


@pytest.mark.skipif(
    os.name == "nt", reason="Windows does not replace a file that is open"
)
def test_frame_at_does_not_reopen_a_clip_over_the_pixel_limit(
    tmp_path, monkeypatch, caplog
):
    """The file that took the clip's name can also have frames larger than
    Pillow decodes a still, which open_capture refuses."""
    clip = _write_clip(str(tmp_path / "thirty.mp4"), 30)
    large = _write_clip(str(tmp_path / "large.mp4"), 30, size=(64, 48))
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 500)
    cap = VideoUtils.open_capture(clip)
    try:
        assert VideoUtils.frame_at(cap, clip, 400.0) is not None
        os.replace(large, clip)
        assert VideoUtils.frame_at(cap, clip, 400.0) is None
        assert not cap.isOpened()
    finally:
        cap.release()
    assert "64x48 frames are over the 1000-pixel limit" in caplog.text


@pytest.mark.parametrize("read_through", [True, False], ids=["short", "long"])
def test_a_clip_damaged_in_the_middle_makes_no_strip(
    tmp_path, monkeypatch, read_through
):
    """Reading stops at the damage as it does at the end of a clip, but there
    are frames after it, so no earlier frame stands in for the unread ones."""
    clip = Path(_write_clip(str(tmp_path / "damaged.mp4"), 30))
    data = bytearray(clip.read_bytes())
    start = data.find(b"mdat") + 4
    size = int.from_bytes(data[start - 8 : start - 4], "big") - 8
    low, high = start + int(size * 0.3), start + int(size * 0.4)
    data[low:high] = bytes(high - low)
    clip.write_bytes(data)
    cap = cv2.VideoCapture(str(clip))
    try:
        decoded = 0
        while cap.grab():
            decoded += 1
    finally:
        cap.release()
    assert 0 < decoded < 18, decoded
    if not read_through:
        monkeypatch.setattr(video_utils, "STORYBOARD_READ_THROUGH_MAX_FRAMES", 0)
    assert VideoUtils.extract_storyboard_frames(str(clip), STORYBOARD_FRAMES) == []


def test_tiles_follow_frame_times_put_back_in_order():
    """A time that repeats is one moment, and one that goes back is put where
    it belongs, as a browser shows such frames."""
    assert VideoUtils.storyboard_frame_indices(
        [0.0, 100.0, 200.0, 200.4, 300.0], [0.0, 150.0, 300.0]
    ) == [0, 1, 4]
    assert VideoUtils.storyboard_frame_indices(
        [0.0, 200.0, 100.0, 300.0], [0.0, 150.0, 250.0, 300.0]
    ) == [0, 2, 1, 3]


def test_tiles_are_measured_from_the_first_frame_time():
    assert VideoUtils.storyboard_frame_indices(
        [5000.0, 5100.0, 5200.0], [0.0, 100.0, 200.0]
    ) == [0, 1, 2]


def test_frame_times_that_never_move_make_no_strip(caplog):
    assert VideoUtils.storyboard_frame_indices([40.0, 40.0, 40.2], [0.0, 20.0]) == []
    assert "1 distinct frame time(s) in 3 frames" in caplog.text


def test_a_clip_shorter_than_the_strip_repeats_frames(tmp_path):
    clip = _write_clip(str(tmp_path / "five.mp4"), 5)
    frames = VideoUtils.extract_storyboard_frames(clip, STORYBOARD_FRAMES)
    assert len(frames) == STORYBOARD_FRAMES
    assert abs(_mean(frames[0]) - _shade(0)) < 3
    assert abs(_mean(frames[-1]) - _shade(4)) < 3


def test_a_long_clips_strip_is_read_from_the_open_file(tmp_path, monkeypatch):
    """A tile near the start opens the clip again. That must be the file the
    caller checked and holds open, not whatever is at the path by then."""
    monkeypatch.setattr(video_utils, "STORYBOARD_READ_THROUGH_MAX_FRAMES", 0)
    checked = _write_clip(str(tmp_path / "checked.mp4"), 30)
    now_at_the_path = _write_clip(str(tmp_path / "clip.mp4"), 2)
    with open(checked, "rb") as handle:
        frames = VideoUtils.extract_storyboard_frames(now_at_the_path, 4, handle)
    # The path's own clip is over after its second frame, at shade 8.
    assert [round(_mean(frame) / 8) for frame in frames] == [0, 10, 20, 29]


def test_one_unreadable_frame_refuses_the_whole_strip(tmp_path, monkeypatch, caplog):
    clip = _write_clip(str(tmp_path / "broken.mp4"), 30)
    real = cv2.VideoCapture
    # The sought path, as a clip too long to read through takes.
    monkeypatch.setattr(video_utils, "STORYBOARD_READ_THROUGH_MAX_FRAMES", 0)

    class OneBadFrame:
        """Decodes nothing once a seek has gone past the start."""

        def __init__(self, *args):
            self._cap = real(*args)
            self._at = 0

        def set(self, prop, value):
            self._at = value
            return self._cap.set(prop, value)

        def retrieve(self):
            if self._at > 0:
                return False, None
            return self._cap.retrieve()

        def __getattr__(self, name):
            return getattr(self._cap, name)

    monkeypatch.setattr(video_utils.cv2, "VideoCapture", OneBadFrame)
    assert VideoUtils.extract_storyboard_frames(clip, STORYBOARD_FRAMES) == []
    # Tiles up to 1 s in are sought from the start; the one at 1.2 s is not.
    assert "could not read the frame at 1200 ms" in caplog.text


class _LikeAGeneratedClip:
    """A capture over a real clip that behaves as some short generated mp4s
    do: it reports more frames than there are, and a seek to one of the last
    frames that do exist reads nothing."""

    real = cv2.VideoCapture
    overstated_by = 7
    unreachable_tail = 3

    def __init__(self, *args):
        self._cap = self.real(*args)
        self._frames = int(self._cap.get(cv2.CAP_PROP_FRAME_COUNT))
        self._seek = None

    def get(self, prop):
        if prop == cv2.CAP_PROP_FRAME_COUNT:
            return self._frames + self.overstated_by
        return self._cap.get(prop)

    def set(self, prop, value):
        self._seek = value
        return self._cap.set(prop, value)

    def read(self):
        if self._seek is not None and self._seek >= (
            self._frames - self.unreachable_tail
        ):
            return False, None
        return self._cap.read()

    def __getattr__(self, name):
        return getattr(self._cap, name)


def test_a_short_clip_is_read_through_to_its_true_last_frame(tmp_path, monkeypatch):
    clip = _write_clip(str(tmp_path / "generated.mp4"), 30)
    monkeypatch.setattr(video_utils.cv2, "VideoCapture", _LikeAGeneratedClip)
    frames = VideoUtils.extract_storyboard_frames(clip, STORYBOARD_FRAMES)
    assert len(frames) == STORYBOARD_FRAMES
    # Spaced over the 3.7 s the 37 reported frames would last, as the lightbox
    # seeks, so the tiles past the 30 there are show the last one, which no
    # seek reaches.
    expected = _expected_tiles(lambda n: n * 100, 30, 3700)
    assert expected[-3:] == [29, 29, 29]
    for i, frame in enumerate(frames):
        assert abs(_mean(frame) - _shade(expected[i])) < 4, (i, _mean(frame))


def test_a_frame_unreadable_on_the_read_through_refuses_the_strip(
    tmp_path, monkeypatch, caplog
):
    clip = _write_clip(str(tmp_path / "broken.mp4"), 30)

    class NoPictures(_LikeAGeneratedClip):
        def retrieve(self):
            return False, None

    monkeypatch.setattr(video_utils.cv2, "VideoCapture", NoPictures)
    assert VideoUtils.extract_storyboard_frames(clip, STORYBOARD_FRAMES) == []
    assert "could not read frame 0 of 30" in caplog.text


def test_a_rotated_clip_tiles_like_its_thumbnail(tmp_path):
    clip = _rotate_90(_write_clip(str(tmp_path / "rotated.mp4"), 6))
    first = VideoUtils.read_first_video_frame_bgr(clip)
    # Proves the clip really is rotated, so the comparison below is not vacuous.
    assert first.shape[:2] == (32, 16)
    frames = VideoUtils.extract_storyboard_frames(clip, STORYBOARD_FRAMES)
    assert {f.size for f in frames} == {(16, 32)}


def _stretched_clip(path: str, sar: str) -> str:
    """A 64x32 mpeg4 clip whose pixels are stored stretched by *sar*
    (``"2/1"`` plays twice as wide as it is stored)."""
    exe = ffmpeg_utils.ffmpeg_executable()
    assert exe, "No ffmpeg found: put ffmpeg on PATH or set PIXLSTASH_FFMPEG."
    cmd = [exe, "-y", "-loglevel", "error", "-f", "lavfi"]
    cmd += ["-i", "testsrc=d=1:s=64x32:r=10", "-vf", f"setsar={sar}"]
    subprocess.run([*cmd, "-c:v", "mpeg4", path], check=True)
    return path


@pytest.mark.parametrize(
    "sar, turned, shown",
    [
        ("1/1", False, (64, 32)),
        ("2/1", False, (128, 32)),
        ("1/2", False, (64, 64)),
        # Stored 64x32, played 128x32, then turned a quarter.
        ("2/1", True, (32, 128)),
    ],
)
def test_display_size_is_the_size_a_clip_plays_at(tmp_path, sar, turned, shown):
    clip = _stretched_clip(str(tmp_path / "clip.mp4"), sar)
    if turned:
        _rotate_90(clip)
    frame = VideoUtils.read_first_video_frame_bgr(clip)
    # The frames keep the stored pixels, upright.
    assert frame.shape[:2] == ((64, 32) if turned else (32, 64))
    assert VideoUtils.display_size(clip) == shown
    # With an open file, that file is measured and not what the path names.
    with open(clip, "rb") as opened:
        gone = str(tmp_path / "gone.mp4")
        assert VideoUtils.display_size(gone, opened) == shown


def test_an_imported_stretched_clip_keeps_its_pixels_and_shows_its_play_shape(
    tmp_path,
):
    """``width``/``height`` stay the decoded frame's, the space face boxes are
    in; the display size and the thumbnail take the shape it plays at."""
    data = Path(_stretched_clip(str(tmp_path / "src.mp4"), "2/1")).read_bytes()
    root = str(tmp_path / "library")
    picture = ImageUtils.create_picture_from_bytes(root, data, picture_uuid="w.mp4")
    assert (picture.width, picture.height) == (64, 32)
    assert (picture.display_width, picture.display_height) == (128, 32)
    assert (picture.thumbnail_width, picture.thumbnail_height) == (128, 32)
    thumb = Image.open(ImageUtils.get_thumbnail_path(root, picture.file_path))
    assert thumb.size == (128, 32)


def test_a_stretched_clips_face_crop_sits_on_the_face_in_its_play_shape(tmp_path):
    """Face extraction's crop update and the thumbnail agree: a face on the
    right quarter of the stored frame is on the right quarter of the bitmap."""
    clip = _stretched_clip(str(tmp_path / "clip.mp4"), "2/1")
    frame = VideoUtils.read_first_video_frame_bgr(clip)
    face = [48.0, 0.0, 64.0, 32.0]
    display = VideoUtils.display_size(clip)
    crop = FaceExtractionTask.square_crop_update(64, 32, 1.0, [face], display)
    _, bmp_w, bmp_h, rendered = ImageUtils.render_thumbnail(
        frame, face_bboxes=[face], display_size=display
    )
    assert crop == {"width": bmp_w, "height": bmp_h, **rendered}
    assert (bmp_w, bmp_h) == (128, 32)
    assert rendered == {"x": 96, "y": 0, "side": 32}


@pytest.mark.parametrize(
    "name, movflags",
    [("front.mp4", "+faststart"), ("tail.mp4", None), ("clip.mov", None)],
)
def test_an_imported_video_reads_its_first_frame_from_the_library_copy(
    tmp_path, monkeypatch, name, movflags
):
    """Same thumbnail, size and date as a default-threaded read, read from the
    library copy rather than a second temporary one (#2844).

    ``tail.mp4`` and ``clip.mov`` carry their moov atom after the media data,
    which makes the demuxer seek to the end before it can read a frame.
    """
    exe = ffmpeg_utils.ffmpeg_executable()
    assert exe, "No ffmpeg found: put ffmpeg on PATH or set PIXLSTASH_FFMPEG."
    source = str(tmp_path / name)
    cmd = [exe, "-y", "-loglevel", "error", "-f", "lavfi"]
    cmd += ["-i", "testsrc=d=1:s=64x32:r=10", "-c:v", "mpeg4"]
    cmd += ["-metadata", "creation_time=2021-02-03T04:05:06Z"]
    if movflags:
        cmd += ["-movflags", movflags]
    subprocess.run([*cmd, source], check=True)
    data = Path(source).read_bytes()
    assert (data.find(b"moov") < data.find(b"mdat")) == bool(movflags)

    cap = cv2.VideoCapture(source)
    ok, expected_frame = cap.read()
    cap.release()
    assert ok
    expected_thumb = ImageUtils.render_thumbnail(expected_frame)[0]

    read_from = []
    real_read = VideoUtils.read_first_video_frame_bgr

    def spy(path, handle=None):
        read_from.append(path)
        return real_read(path, handle)

    monkeypatch.setattr(VideoUtils, "read_first_video_frame_bgr", staticmethod(spy))
    root = tmp_path / "library"
    picture = ImageUtils.create_picture_from_bytes(str(root), data, picture_uuid=name)
    assert read_from == [os.path.join(str(root), name)]

    assert picture.is_video
    assert (picture.width, picture.height) == (64, 32)
    assert picture.created_at.isoformat() == "2021-02-03T04:05:06+00:00"
    thumb = ImageUtils.get_thumbnail_path(str(root), picture.file_path)
    assert Path(thumb).read_bytes() == expected_thumb


def _box(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(payload), kind) + payload


_WHEN = datetime(2021, 2, 3, 4, 5, 6, tzinfo=timezone.utc)
_FTYP = _box(b"ftyp", b"isom" + bytes(4))


def _since(epoch_year: int, when: datetime = _WHEN) -> int:
    return int((when - datetime(epoch_year, 1, 1, tzinfo=timezone.utc)).total_seconds())


def _moov(seconds: int, version: int = 0) -> bytes:
    """A ``moov`` box whose movie header records *seconds* as its creation time.

    Version 0: version and flags, then 32-bit creation and modification times,
    then 88 more bytes. Version 1 widens both times to 64 bits.
    """
    times = struct.pack(">QQ" if version else ">II", seconds, seconds)
    header = bytes([version, 0, 0, 0]) + times + bytes(88)
    return _box(b"moov", _box(b"mvhd", header))


def test_only_the_movie_header_in_moov_dates_a_file():
    """The letters ``mvhd`` met outside the ``moov`` box, in a video's media
    data or in a picture without an EXIF date, are not a movie header."""
    date = ImageUtils.extract_created_at_from_metadata
    stray = b"mvhd" + bytes(4) + struct.pack(">I", 1_000_000_000)

    mdat = _box(b"mdat", stray)
    assert date(_FTYP + mdat + _moov(_since(1904))) == _WHEN
    assert date(_FTYP + _moov(0) + mdat) is None

    info = PngInfo()
    info.add_text("note", stray)
    still = io.BytesIO()
    Image.new("RGB", (8, 8)).save(still, format="PNG", pnginfo=info)
    assert date(still.getvalue()) is None


def test_a_64_bit_movie_header_dates_a_file():
    date = ImageUtils.extract_created_at_from_metadata
    assert date(_FTYP + _moov(_since(1904), version=1)) == _WHEN


def test_the_first_moov_box_dates_a_file():
    """A file holds one ``moov``; with two, ffmpeg skips the second, and so do
    the date and the tags."""
    date = ImageUtils.extract_created_at_from_metadata
    other = _since(1904, datetime(2020, 2, 4, 4, 5, 6, tzinfo=timezone.utc))
    assert date(_FTYP + _moov(_since(1904)) + _moov(other)) == _WHEN


def test_a_damaged_movie_header_dates_nothing_and_says_so(caplog):
    date = ImageUtils.extract_created_at_from_metadata
    cut = _box(b"moov", _box(b"mvhd", bytes(4) + b"\x00\x01"))
    empty = _box(b"moov", _box(b"mvhd", b""))
    unknown = _box(b"moov", _box(b"mvhd", bytes([2]) + bytes(99)))
    for movie in (cut, empty, unknown):
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            assert date(_FTYP + movie) is None
        assert "Not dating a movie from its damaged header" in caplog.text


def test_a_movie_date_counted_from_1970_or_in_the_future(caplog):
    """An encoder that counts from 1970 is read as ffmpeg and ExifTool read
    it; a date more than a day ahead is refused and logged."""
    date = ImageUtils.extract_created_at_from_metadata
    assert date(_FTYP + _moov(_since(1970))) == _WHEN
    assert date(_FTYP + _moov(_since(1970), version=1)) == _WHEN

    soon = datetime.now(timezone.utc) + timedelta(hours=12)
    assert date(_FTYP + _moov(_since(1904, soon))) is not None
    later = datetime.now(timezone.utc) + timedelta(days=2)
    for movie in (_moov(_since(1904, later)), _moov(2**64 - 1, version=1)):
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            assert date(_FTYP + movie) is None
        assert "in the future" in caplog.text


@pytest.mark.parametrize("build", ["reference_scan", "folder_import"])
def test_an_indexed_video_is_dated_without_reading_its_media(
    tmp_path, monkeypatch, build
):
    """A video indexed in place is dated off its movie header; its media
    data, which can be larger than memory, is not read."""
    when = datetime(2021, 2, 3, 4, 5, 6, tzinfo=timezone.utc)
    recorded = int((when - datetime(1904, 1, 1, tzinfo=timezone.utc)).total_seconds())
    header = bytes(4) + struct.pack(">I", recorded) + bytes(92)
    media = 8 * 1024 * 1024
    clip = tmp_path / "clip.mp4"
    with open(clip, "wb") as fh:
        fh.write(_box(b"ftyp", b"isom" + bytes(4)))
        fh.write(struct.pack(">I4s", 8 + media, b"mdat"))
        fh.seek(media, os.SEEK_CUR)
        fh.write(_box(b"moov", _box(b"mvhd", header)))

    reads = []
    real_open = builtins.open

    class _CountedReads:
        def __init__(self, handle):
            self._handle = handle

        def read(self, size=-1):
            data = self._handle.read(size)
            reads.append(len(data))
            return data

        def __getattr__(self, name):
            return getattr(self._handle, name)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._handle.close()

    def counting_open(file, *args, **kwargs):
        handle = real_open(file, *args, **kwargs)
        return _CountedReads(handle) if str(file) == str(clip) else handle

    monkeypatch.setattr(builtins, "open", counting_open)
    if build == "reference_scan":
        task = ReferenceFolderScanTask(
            None,
            1,
            str(tmp_path),
            str(tmp_path),
            open_picture=lambda path: open(path, "rb"),
        )
        # `_run_task` loads the caption plan before any build; this calls the
        # builder alone, so it sets one that reads no captions.
        task._caption_plan = CaptionReadPlan(None, None, False)
        picture = task._build_picture(str(clip), "sha-for-test", 1)
    else:
        picture = _build_managed_picture(str(clip), "clip.mp4", str(tmp_path))

    assert picture.created_at == when
    assert reads and max(reads) < media


@pytest.mark.parametrize(
    "header",
    [bytes([1]) + bytes(3) + struct.pack(">Q", 2**63) + bytes(100), b""],
    ids=["time_out_of_range", "empty"],
)
def test_a_video_with_an_unreadable_movie_header_is_dated_by_its_file(tmp_path, header):
    """A version 1 movie header can record a time past what a datetime holds,
    and a header can be empty; such a video is dated by its file's modified
    time and still imported."""
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(
        _box(b"ftyp", b"isom" + bytes(4)) + _box(b"moov", _box(b"mvhd", header))
    )
    os.utime(clip, (1_600_000_000, 1_600_000_000))

    picture = _build_managed_picture(str(clip), "clip.mp4", str(tmp_path))

    assert picture.created_at == datetime.fromtimestamp(1_600_000_000, tz=timezone.utc)


def test_a_video_with_a_large_moov_box_is_dated_from_its_header(tmp_path):
    """Long recordings carry sample tables that can make ``moov`` larger than
    the tag reader takes in; the movie header inside it still dates them."""
    when = datetime(2021, 2, 3, 4, 5, 6, tzinfo=timezone.utc)
    recorded = int((when - datetime(1904, 1, 1, tzinfo=timezone.utc)).total_seconds())
    mvhd = _box(b"mvhd", bytes(4) + struct.pack(">I", recorded) + bytes(92))
    tables = video_utils._MAX_TAG_BYTES
    clip = tmp_path / "clip.mp4"
    with open(clip, "wb") as fh:
        fh.write(_box(b"ftyp", b"isom" + bytes(4)))
        fh.write(struct.pack(">I4s", 8 + len(mvhd) + 8 + tables, b"moov") + mvhd)
        fh.write(struct.pack(">I4s", 8 + tables, b"free"))
        fh.truncate(fh.tell() + tables)

    assert VideoUtils.extract_created_at_from_file(str(clip)) == when


def test_a_large_video_is_imported_from_its_file_in_pieces(tmp_path):
    """A staged upload can be larger than memory, so importing it from its
    file reads and copies it a piece at a time."""
    padding = 64 * 1024 * 1024
    clip = _write_clip(str(tmp_path / "clip.mp4"), 3)
    with open(clip, "r+b") as fh:
        fh.seek(0, os.SEEK_END)
        fh.write(struct.pack(">I4s", 8 + padding, b"free"))
        fh.truncate(fh.tell() + padding)

    tracemalloc.start()
    try:
        ImageUtils.create_picture_from_file(str(tmp_path / "library"), clip)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert peak < padding // 4


def test_a_large_video_is_written_to_the_library_in_large_pieces(tmp_path, monkeypatch):
    """The library folder is watched, and every write is one more event for the
    watcher, so a copy in small pieces makes a large import slower."""
    size = 16 * 1024 * 1024
    clip = Path(_write_clip(str(tmp_path / "clip.mp4"), 3)).read_bytes()
    clip += struct.pack(">I4s", 8 + size, b"free") + bytes(size)
    library = tmp_path / "library"

    writes = []
    real_open = builtins.open

    class _CountedWrites:
        def __init__(self, handle):
            self._handle = handle

        def write(self, data):
            writes.append(len(data))
            return self._handle.write(data)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._handle.close()

    def counting_open(file, mode="r", *args, **kwargs):
        handle = real_open(file, mode, *args, **kwargs)
        return _CountedWrites(handle) if mode == "xb" else handle

    monkeypatch.setattr(builtins, "open", counting_open)
    picture = ImageUtils.create_picture_from_bytes(str(library), clip)

    assert (library / picture.file_path).read_bytes() == clip
    assert sum(writes) == len(clip)
    assert len(writes) <= size // (1024 * 1024) + 1


def test_an_unreadable_video_leaves_nothing_in_the_library(tmp_path):
    root = tmp_path / "library"
    with pytest.raises(ValueError, match="first frame"):
        ImageUtils.create_picture_from_bytes(
            str(root), b"neither an image nor a video", picture_uuid="bad.mp4"
        )
    assert not (root / "bad.mp4").exists()


def _write_mkv_without_duration(path) -> str:
    """A Matroska clip with no Duration element, as a browser's recorder
    writes one. The Duration (element 0x4489, an 8-byte float) is overwritten
    with a Void element of the same length, so no other offset moves."""
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"MJPG"), 10, (64, 48))
    for i in range(20):
        writer.write(np.full((48, 64, 3), i * 10, dtype=np.uint8))
    writer.release()
    data = bytearray(path.read_bytes())
    at = data.index(b"\x44\x89\x88")
    data[at : at + 11] = b"\xec\x89" + bytes(9)
    path.write_bytes(bytes(data))
    return str(path)


def test_a_clip_that_does_not_say_how_long_it_is_samples_its_first_frame(tmp_path):
    """OpenCV gives a clip with no duration no frame count, so there is
    nothing to space the samples over; the first frame stands for the clip."""
    path = _write_mkv_without_duration(tmp_path / "recorded.mkv")
    capture = cv2.VideoCapture(path)
    assert int(capture.get(cv2.CAP_PROP_FRAME_COUNT)) <= 0, "the case under test"
    capture.release()

    frames = VideoUtils.extract_representative_video_frames(path, count=3)
    assert [frame.size for frame in frames] == [(64, 48)]


def test_a_clip_that_does_not_say_how_long_it_is_is_searched_for_faces(tmp_path):
    """Face extraction and the face model refresh read its first frame."""
    path = _write_mkv_without_duration(tmp_path / "recorded.mkv")

    frames, _ = FaceExtractionTask._read_video_frames(path)
    assert [(index, ms) for index, ms, _ in frames] == [(0, 0.0)]
    units = _refresh_of(path)
    assert [(index, ms) for index, ms, _, _ in units] == [(0, 0.0)]


def _refresh_of(clip, face_frames=None) -> list:
    """The frames the face model refresh reads of *clip*, which has detected
    faces on *face_frames* (``{frame_index: frame_ms}``)."""
    refresh = FaceModelRefreshTask(
        database=SimpleNamespace(image_root=os.path.dirname(clip)),
        engine=None,
        pictures=[],
    )
    refresh._face_frames = {1: face_frames or {}}
    picture = SimpleNamespace(id=1, file_path=os.path.basename(clip))
    return refresh._load_detection_units(picture)


def _shown_at(kind, target_ms) -> int:
    """The frame of a ``_VARIABLE_RATES`` clip on screen at *target_ms*."""
    at_ms = _VARIABLE_RATES[kind][1]
    return max(n for n in range(30) if at_ms(n) <= target_ms + 0.5)


def _sampled_as(kind, count, n) -> int:
    """The frame of a ``_VARIABLE_RATES`` clip of *count* frames that frame
    ``n`` is: the one on screen ``n / (count - 1)`` of its timeline."""
    last_ms = _VARIABLE_RATES[kind][1](count - 1)
    return _shown_at(kind, last_ms * n / (count - 1))


def _reported_rate(clip) -> tuple:
    cap = cv2.VideoCapture(clip)
    try:
        return int(cap.get(cv2.CAP_PROP_FRAME_COUNT)), cap.get(cv2.CAP_PROP_FPS)
    finally:
        cap.release()


def _read_by_number(clip, number) -> tuple:
    """The frame a seek to frame *number* reads, and its time: how releases up
    to 2.1.1 read the frame a face's ``frame_index`` stands for."""
    cap = cv2.VideoCapture(clip)
    try:
        cap.set(cv2.CAP_PROP_POS_FRAMES, number)
        _, frame = cap.read()
        return frame, cap.get(cv2.CAP_PROP_POS_MSEC)
    finally:
        cap.release()


def _write_kind(tmp_path, kind) -> str:
    if kind in _VARIABLE_RATES:
        return _write_variable_rate_clip(tmp_path, kind)
    if kind == "b-frames":
        return _write_b_frame_avi(tmp_path)
    return _write_clip(str(tmp_path / "even.mp4"), 30)


@pytest.mark.parametrize("kind", ["even", "b-frames", *sorted(_VARIABLE_RATES)])
def test_a_face_frame_is_the_one_release_2_1_1_reads_by_its_number(tmp_path, kind):
    """Release 2.1.1 can open a library this build wrote faces to, and reads
    a face's frame by its number, whatever the clip's frame rate does."""
    clip = _write_kind(tmp_path, kind)
    frames, _ = FaceExtractionTask._read_video_frames(clip)
    assert len(frames) == 3
    start_ms = _read_by_number(clip, 0)[1]
    for number, ms, frame in frames:
        old, old_ms = _read_by_number(clip, number)
        assert np.array_equal(frame, old), number
        assert ms == pytest.approx(old_ms - start_ms, abs=0.5), number

    units = _refresh_of(clip)
    assert [unit[:2] for unit in units] == [frame[:2] for frame in frames]
    for (_, _, seen, _), (_, _, frame) in zip(units, frames):
        assert np.array_equal(seen, frame)


@pytest.mark.parametrize("kind", ["even", "b-frames", *sorted(_VARIABLE_RATES)])
def test_faces_are_searched_for_a_third_and_two_thirds_of_the_way_in(tmp_path, kind):
    """Each frame is within one frame of its moment in the clip, or nearer to
    it than any other that a frame number reaches. Where the frame rate does
    not vary, that is the number release 2.1.1 samples."""
    clip = _write_kind(tmp_path, kind)
    count, fps = _reported_rate(clip)
    assert count == 30
    frames, _ = FaceExtractionTask._read_video_frames(clip)
    if kind not in _VARIABLE_RATES:
        assert [(n, round(ms)) for n, ms, _ in frames] == [
            (0, 0),
            (10, 1000),
            (20, 2000),
        ]
        return
    last_ms = _VARIABLE_RATES[kind][1](count - 1)
    reached = [_read_by_number(clip, n)[1] for n in range(1, count)]
    for (_, ms, frame), wanted in zip(frames[1:], [10, 20], strict=True):
        moment = last_ms * wanted / (count - 1)
        nearest = min(abs(at - moment) for at in reached)
        assert abs(ms - moment) <= max(1000 / fps, nearest) + 0.5, (ms, moment)
        assert abs(float(frame.mean()) - _shade(_shown_at(kind, ms))) < 4, ms
    assert frames[1][0] != 10, "a frame number is not a moment on this clip"


def test_an_uneven_gif_is_searched_for_faces_near_its_moments(tmp_path):
    """Its frames come eight times as slowly in the second half, so stepping by
    the distance between two frames goes far past the moment, from both sides."""
    path = str(tmp_path / "uneven.gif")
    frames = [Image.new("RGB", (32, 16), (_shade(n),) * 3) for n in range(30)]
    frames[0].save(
        path,
        save_all=True,
        append_images=frames[1:],
        duration=[50] * 20 + [400] * 10,
    )
    sampled, _ = FaceExtractionTask._read_video_frames(path)
    # A third of the way is 1586 ms, and 1400 and 1800 have the frames there.
    assert [(n, round(ms)) for n, ms, _ in sampled] == [(0, 0), (21, 1400), (25, 3000)]


def test_a_last_frame_without_a_time_is_searched_for_faces(tmp_path):
    """It reads back as 0 ms, which is the first frame's time or before it."""
    clip = _write_b_frame_avi(tmp_path)
    cap = VideoUtils.open_capture(clip)
    try:
        frames = VideoUtils.frames_near_numbers(cap, clip, [9, 28, 29], lambda f: f)
    finally:
        cap.release()
    assert [(n, round(ms)) for n, ms, _ in frames] == [
        (0, 0),
        (9, 900),
        (28, 2800),
        (29, 2900),
    ]
    for n, _, frame in frames:
        assert abs(float(frame.mean()) - _shade(n)) < 4, n


@pytest.mark.parametrize("kind", ["even", *sorted(_VARIABLE_RATES)])
def test_a_refresh_also_reads_the_other_frames_with_a_face(tmp_path, kind):
    """A face is found again on its own frame. Release 2.1.1 stored faces on
    frames 10 and 20 with no time, so those are read by number. A face with a
    time is read at it, also when the number now reads another frame."""
    clip = _write_kind(tmp_path, kind)
    at_ms = _VARIABLE_RATES[kind][1] if kind in _VARIABLE_RATES else lambda n: n * 100
    sampled = [n for n, _, _, _ in _refresh_of(clip)]
    assert 0 in sampled and 3 not in sampled
    start_ms = _read_by_number(clip, 0)[1]

    units = _refresh_of(clip, {10: None, 20: None, 3: float(at_ms(8))})

    read = {n: (ms, frame) for n, ms, frame, _ in units}
    assert sorted(read) == sorted({*sampled, 3, 10, 20})
    assert len(units) == len(read), "no frame twice"
    for number in (10, 20):
        old, old_ms = _read_by_number(clip, number)
        ms, frame = read[number]
        assert np.array_equal(frame, old), number
        assert ms == pytest.approx(old_ms - start_ms, abs=0.5), number
    ms, frame = read[3]
    assert ms == pytest.approx(at_ms(8), abs=0.5)
    assert abs(float(frame.mean()) - _shade(8)) < 4


def test_a_refresh_leaves_out_a_face_frame_whose_seek_is_refused(
    tmp_path, monkeypatch, caplog
):
    """The capture then gives the frame it was on, which is not the face's."""
    clip = _write_clip(str(tmp_path / "even.mp4"), 30)
    monkeypatch.setattr(
        FaceExtractionTask,
        "_sampled_video_frames",
        staticmethod(lambda path, transform: [(0, 0.0, _read_by_number(path, 0)[0])]),
    )
    open_capture = VideoUtils.open_capture
    monkeypatch.setattr(
        VideoUtils,
        "open_capture",
        staticmethod(lambda path, *args: _SeekRefused(open_capture(path, *args))),
    )
    units = _refresh_of(clip, {10: None, 20: 2000.0})
    assert [n for n, _, _, _ in units] == [0]
    for number in (10, 20):
        assert f"could not read frame {number} (at" in caplog.text


def test_a_refresh_keeps_the_person_on_a_face_release_2_1_1_stored(
    tmp_path, monkeypatch
):
    """Two faces on a phone clip, one stored by release 2.1.1 and one by this
    build. A new model pack finds both again on their own frames, and the
    first gets its frame's time."""
    kind = "fast-then-slow"
    clip = _write_variable_rate_clip(tmp_path, kind)
    (_, _, _), (number, ms, _), _ = FaceExtractionTask._read_video_frames(clip)[0]
    assert number != 10
    old_frame, old_ms = _read_by_number(clip, 10)
    box = [4, 4, 12, 12]
    height, width = old_frame.shape[:2]
    stored_box = Face.expand_face_bbox(box, width, height, CROP_EXPAND_SCALE - 1)

    def found_everywhere(app, images, det_thresh=None):
        # Which frame a face was found on is in its embedding.
        return [
            [
                SimpleNamespace(
                    bbox=np.array(box, dtype="float32"),
                    embedding=np.full(512, image.mean(), dtype="float32"),
                )
            ]
            for image in images
        ]

    monkeypatch.setattr(
        FaceExtractionTask, "detect_faces_in_images", staticmethod(found_everywhere)
    )
    with Vault(image_root=str(tmp_path / "library")) as vault:

        def seed(session):
            people = [Character(name=name) for name in ("Ada", "Grace")]
            picture = Picture(file_path=clip)
            session.add_all([*people, picture])
            session.flush()
            for person, frame_index, frame_ms in zip(people, (10, number), (None, ms)):
                session.add(
                    Face(
                        picture_id=picture.id,
                        frame_index=frame_index,
                        frame_ms=frame_ms,
                        face_index=0,
                        bbox=stored_box,
                        features=np.ones(512, dtype="float32").tobytes(),
                        model_pack="buffalo_l",
                        character_id=person.id,
                    )
                )
            session.commit()
            return picture.id, [person.id for person in people]

        picture_id, (ada, grace) = vault.db.run_task(seed)
        task = FaceModelRefreshTask(
            vault.db,
            SimpleNamespace(insightface_model_pack="auraface"),
            [SimpleNamespace(id=picture_id, file_path=clip)],
        )
        monkeypatch.setattr(task, "_init_insightface_app", lambda: None)
        task._run_task()
        faces = vault.db.run_immediate_read_task(
            lambda session: session.exec(
                select(Face).where(Face.picture_id == picture_id)
            ).all()
        )

    named = {face.character_id: face for face in faces if face.character_id}
    assert set(named) == {ada, grace}
    assert named[ada].frame_index == 10
    assert named[ada].frame_ms == pytest.approx(old_ms, abs=0.5)
    assert (named[grace].frame_index, named[grace].frame_ms) == (number, ms)
    for person, frame in ((ada, old_frame), (grace, _read_by_number(clip, number)[0])):
        features = np.frombuffer(named[person].features, dtype="float32")
        assert features[0] == pytest.approx(float(frame.mean()), abs=0.01)
        assert named[person].model_pack == "auraface"


class _Tracked(np.ndarray):
    """A frame as read from the clip, which a weak reference can follow."""


def test_face_extraction_shrinks_each_sampled_frame_before_reading_the_next(
    tmp_path, monkeypatch
):
    """An 8K clip's full-size frames are about 100 MB each, so extraction
    must not collect them all and shrink them afterwards: when a frame is
    read, no full-size frame read before it is still held."""
    clip = _write_clip(str(tmp_path / "wide.mp4"), 30, size=(1024, 64))
    full_size: list = []
    held_at_read: list = []

    class RetrievesTracked:
        def __init__(self, cap):
            self._cap = cap

        def __getattr__(self, name):
            return getattr(self._cap, name)

        def retrieve(self):
            ok, frame = self._cap.retrieve()
            frame = frame.view(_Tracked)
            full_size.append(weakref.ref(frame))
            return ok, frame

    def counting(read):
        def wrapper(*args, **kwargs):
            held_at_read.append(sum(ref() is not None for ref in full_size))
            return read(*args, **kwargs)

        return staticmethod(wrapper)

    open_capture = VideoUtils.open_capture
    monkeypatch.setattr(
        VideoUtils,
        "open_capture",
        staticmethod(lambda path, *args: RetrievesTracked(open_capture(path, *args))),
    )
    for name in ("first_frame_and_time", "frame_at", "_seek_near"):
        monkeypatch.setattr(VideoUtils, name, counting(getattr(VideoUtils, name)))

    frames, inv_scale = FaceExtractionTask._read_video_frames(clip)

    assert [n for n, _, _ in frames] == [0, 10, 20]
    assert [frame.shape[:2] for _, _, frame in frames] == [(32, 512)] * 3
    assert inv_scale == 2.0
    assert len(full_size) >= 4, "the last frame and every sample are read"
    assert held_at_read == [0] * 4


@pytest.mark.parametrize("kind", sorted(_VARIABLE_RATES))
def test_a_variable_rate_clip_is_tagged_from_its_start_middle_and_end(tmp_path, kind):
    """The taggers' three frames are spaced in time, so the last is the
    clip's final frame rather than one a frame-number seek cannot reach."""
    clip = _write_variable_rate_clip(tmp_path, kind)
    count, _ = _reported_rate(clip)
    frames = VideoUtils.extract_representative_video_frames(clip, count=3)
    numbers = [0, (count - 1) // 2, count - 1]
    expected = [_sampled_as(kind, count, n) for n in numbers]
    assert expected[-1] == 29
    assert len(frames) == 3
    for frame, shown in zip(frames, expected):
        assert abs(_mean(frame) - _shade(shown)) < 4, (shown, _mean(frame))


def test_a_gif_whose_frames_last_different_times_is_tagged_from_all_three(
    tmp_path,
):
    """Frames lasting 100, 1000 and 100 ms report 2.5 fps, so ``2 / fps`` is
    800 ms, while the last frame starts at 1100 ms. The frames are spaced on
    the GIF's own timeline, so its last frame is still one of the three."""
    path = str(tmp_path / "uneven.gif")
    shades = [0, 100, 200]
    frames = [Image.new("RGB", (32, 16), (s, s, s)) for s in shades]
    frames[0].save(
        path, save_all=True, append_images=frames[1:], duration=[100, 1000, 100]
    )
    picked = VideoUtils.extract_representative_video_frames(path, count=3)
    assert [round(_mean(frame)) for frame in picked] == shades


def test_a_gif_whose_frames_declare_no_time_is_tagged_from_all_three(tmp_path):
    """A frame that declares no time is shown for 100 ms, so the last of the
    three starts at 200 ms, while the frame count over the reported rate says
    the GIF is over after 180 ms."""
    path = str(tmp_path / "undeclared.gif")
    shades = [0, 100, 200]
    frames = [Image.new("RGB", (32, 16), (s, s, s)) for s in shades]
    frames[0].save(path, save_all=True, append_images=frames[1:], duration=0)
    picked = VideoUtils.extract_representative_video_frames(path, count=3)
    assert [round(_mean(frame)) for frame in picked] == shades


class _Untimed:
    """A capture whose three frames all read back as 0 ms, as a stream
    without timestamps does."""

    def __init__(self):
        self._grabbed = 0

    def grab(self):
        self._grabbed += 1
        return self._grabbed <= 3

    def retrieve(self):
        return True, np.full((4, 4, 3), self._grabbed, dtype=np.uint8)

    def get(self, prop):
        return 10.0 if prop == cv2.CAP_PROP_FPS else 0.0

    def set(self, prop, value):
        return True


def test_frames_without_times_give_only_the_first_frame(caplog):
    """Without times no moment can be placed: frame 0 is still the first
    frame, and the later samples are refused with a warning, not guessed."""
    frames = VideoUtils.frames_by_number(_Untimed(), "untimed.mp4", [0, 1, 2])
    assert [n for n, _ in frames] == [0]
    assert int(frames[0][1].mean()) == 1
    assert "untimed.mp4: its frames carry no usable times" in caplog.text


def test_a_last_frame_without_a_time_keeps_the_frames_before_it(tmp_path):
    """The numbers are spread up to the last frame's time. One that reads back
    as 0 ms left only the first and the last frame, or only the first."""
    cap = cv2.VideoCapture(_write_b_frame_avi(tmp_path))
    try:
        frames = VideoUtils.frames_by_number(cap, "b-frames.avi", [0, 9, 18, 29])
    finally:
        cap.release()
    assert [n for n, _ in frames] == [0, 9, 18, 29]
    for n, frame in frames:
        assert abs(frame.mean() - _shade(n)) < 4, (n, frame.mean())


class _UntimedLong:
    """A capture of 1000 frames at 10 fps that seeks by time but whose
    frames all read back as 0 ms, as a long stream without timestamps does."""

    def __init__(self):
        self._next = 0
        self._current = -1

    def isOpened(self):
        return True

    def release(self):
        return None

    def grab(self):
        if self._next >= 1000:
            return False
        self._current, self._next = self._next, self._next + 1
        return True

    def retrieve(self):
        return True, np.full((4, 4, 3), self._current % 256, dtype=np.uint8)

    def get(self, prop):
        return {cv2.CAP_PROP_FPS: 10.0, cv2.CAP_PROP_FRAME_COUNT: 1000.0}.get(prop, 0.0)

    def set(self, prop, value):
        self._next = min(1000, int(value / 100))
        return True


def test_a_long_clip_without_frame_times_gets_no_storyboard(monkeypatch, caplog):
    """A clip too long to read through is sought tile by tile, which needs
    the frames' times. Without them every seek reads to the end, so the strip
    would be eleven copies of the last frame. It is refused instead, as a
    short clip's is."""
    assert video_utils.STORYBOARD_READ_THROUGH_MAX_FRAMES < 1000, "the case under test"
    monkeypatch.setattr(
        VideoUtils, "open_capture", staticmethod(lambda *_args: _UntimedLong())
    )
    assert VideoUtils.extract_storyboard_frames("untimed.mp4", STORYBOARD_FRAMES) == []
    assert "untimed.mp4: its frames carry no usable times" in caplog.text


def test_a_clip_that_does_not_say_how_long_it_is_is_prepared_for_tagging(tmp_path):
    """The taggers' dataset prepper reads its first frame."""
    path = _write_mkv_without_duration(tmp_path / "recorded.mkv")
    capture = cv2.VideoCapture(path)
    assert int(capture.get(cv2.CAP_PROP_FRAME_COUNT)) <= 0, "the case under test"
    capture.release()

    prepared = ImageLoadingDatasetPrepper([path])[0]
    assert prepared is not None and [name for _, name in prepared] == [f"{path}#frame0"]


def test_render_storyboard_lays_equal_tiles_left_to_right(tmp_path):
    frames = VideoUtils.extract_storyboard_frames(
        _write_clip(str(tmp_path / "c.mp4"), 30), STORYBOARD_FRAMES
    )
    sheet = Image.open(io.BytesIO(ImageUtils.render_storyboard(frames)))
    assert sheet.format == "WEBP"
    assert sheet.size == (STORYBOARD_FRAMES * 2 * STORYBOARD_TILE_HEIGHT, 160)


@pytest.mark.parametrize("size", [(4000, 10), (20000, 2)])
def test_a_very_wide_clip_still_fits_one_webp(size):
    frames = [Image.new("RGB", size)] * STORYBOARD_FRAMES
    sheet = Image.open(io.BytesIO(ImageUtils.render_storyboard(frames)))
    assert sheet.width <= 16383


# ---------------------------------------------------------------------------
# Where derived files live, and how they follow a picture
# ---------------------------------------------------------------------------


def test_derived_path_is_keyed_like_the_thumbnail(tmp_path):
    root = str(tmp_path)
    for stored in ("2026/clip.mp4", "/home/me/refs/clip.mp4"):
        thumb = ImageUtils.get_thumbnail_path(root, stored)
        board = ImageUtils.derived_media_path(root, stored, "storyboard")
        # "-v2": a strip made before tiles were picked by time is not served.
        assert board == thumb.replace("_thumb.webp", "_storyboard-v2.webp")
        assert os.path.dirname(board) == os.path.join(root, THUMBNAIL_DIR_NAME)
    assert ImageUtils.derived_media_path(None, "clip.mp4", "storyboard") is None


def _place_cached(root, stored):
    thumb = ImageUtils.write_thumbnail_bytes(root, stored, b"thumb")
    board = ImageUtils.write_derived_media_bytes(root, stored, "storyboard", b"sb")
    assert thumb and board
    return thumb, board


def test_remove_thumbnail_removes_the_storyboard_too(tmp_path):
    root = str(tmp_path)
    thumb, board = _place_cached(root, "clip.mp4")
    assert ImageUtils.remove_thumbnail(root, "clip.mp4") == 2
    assert not os.path.exists(thumb) and not os.path.exists(board)


def _place_retired_storyboard(root, stored) -> str:
    thumb = ImageUtils.get_thumbnail_path(root, stored)
    old = thumb.replace("_thumb.webp", "_storyboard.webp")
    os.makedirs(os.path.dirname(old), exist_ok=True)
    Path(old).write_bytes(b"old strip")
    return old


def test_a_storyboard_under_its_old_name_goes_with_its_picture(tmp_path):
    root = str(tmp_path)
    deleted = _place_retired_storyboard(root, "gone.mp4")
    moved = _place_retired_storyboard(root, "a/clip.mp4")
    ImageUtils.remove_thumbnail(root, "gone.mp4")
    ImageUtils.carry_derived_media(root, "a/clip.mp4", "b/clip.mp4")
    assert not os.path.exists(deleted)
    assert not os.path.exists(moved)


@pytest.mark.parametrize("site", ["layout_move", "reference_scan"])
def test_each_move_site_carries_the_storyboard(tmp_path, site):
    root = str(tmp_path)
    _place_cached(root, "a/clip.mp4")
    if site == "layout_move":
        carried = layout_move_service._carry_thumbnail(root, "a/clip.mp4", "b/clip.mp4")
    else:
        task = SimpleNamespace(_db=SimpleNamespace(image_root=root))
        carried = ReferenceFolderScanTask._carry_thumbnail(
            task, "a/clip.mp4", "b/clip.mp4"
        )
    assert carried is True
    assert os.path.isfile(
        ImageUtils.derived_media_path(root, "b/clip.mp4", "storyboard")
    )
    assert not os.path.exists(
        ImageUtils.derived_media_path(root, "a/clip.mp4", "storyboard")
    )


def test_a_storyboard_is_carried_even_without_a_thumbnail(tmp_path):
    root = str(tmp_path)
    ImageUtils.write_derived_media_bytes(root, "a.mp4", "storyboard", b"sb")
    assert ImageUtils.carry_thumbnail(root, "a.mp4", "b.mp4") is False
    assert os.path.isfile(ImageUtils.derived_media_path(root, "b.mp4", "storyboard"))


# ---------------------------------------------------------------------------
# The route, on one shared server
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def server():
    with tempfile.TemporaryDirectory() as temp_dir:
        config_path = os.path.join(temp_dir, "server-config.json")
        with open(config_path, "w") as handle:
            json.dump({"disable_background_workers": True}, handle)
        with Server(config_path) as srv:
            yield srv


@pytest.fixture
def owner(server):
    reset_owner_auth(server)
    client = TestClient(server.api)
    r = client.post(
        f"{API}/login",
        json={"username": "owner", "password": "example-owner-password"},
    )
    assert r.status_code == 200, r.text
    return client


def _insert(server, picture: Picture) -> int:
    def write(session: Session):
        session.add(picture)
        session.commit()
        session.refresh(picture)
        return picture.id

    return server.vault.db.run_task(write)


def _library_clip(server, tmp_path, frames=30) -> int:
    path = _write_clip(str(tmp_path / "src.mp4"), frames)
    data = Path(path).read_bytes()
    picture = ImageUtils.create_picture_from_bytes(server.vault.image_root, data)
    assert picture.is_video
    return _insert(server, picture)


def _still(server) -> int:
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), (200, 10, 10)).save(buffer, format="PNG")
    picture = ImageUtils.create_picture_from_bytes(
        server.vault.image_root, buffer.getvalue()
    )
    return _insert(server, picture)


def _file_path(server, picture_id) -> str:
    return server.vault.db.run_immediate_read_task(
        lambda s: s.get(Picture, picture_id).file_path
    )


def test_storyboard_route_serves_and_caches_a_webp(
    server, owner, tmp_path, monkeypatch
):
    pic = _library_clip(server, tmp_path)
    path = STORYBOARD.format(id=pic)
    assert_real_route(server.api, "GET", path, template=STORYBOARD)
    r = owner.get(path)
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "image/webp"
    assert "must-revalidate" in r.headers["cache-control"]
    sheet = Image.open(io.BytesIO(r.content))
    assert sheet.size == (STORYBOARD_FRAMES * 2 * STORYBOARD_TILE_HEIGHT, 160)
    cached = ImageUtils.derived_media_path(
        server.vault.image_root, _file_path(server, pic), "storyboard"
    )
    assert os.path.isfile(cached)

    def no_more_decoding(*args):
        raise AssertionError("the cached storyboard was not used")

    monkeypatch.setattr(VideoUtils, "extract_storyboard_frames", no_more_decoding)
    # As the lightbox asks for it: the thumbnail's version and the layout.
    again = owner.get(path + "?v=a1&layout=2")
    assert again.status_code == 200 and again.content == r.content


def test_a_stretched_clips_storyboard_tiles_take_its_play_shape(
    server, owner, tmp_path
):
    data = Path(_stretched_clip(str(tmp_path / "src.mp4"), "2/1")).read_bytes()
    picture = ImageUtils.create_picture_from_bytes(server.vault.image_root, data)
    r = owner.get(STORYBOARD.format(id=_insert(server, picture)))
    assert r.status_code == 200, r.text
    # 128x32 as it plays, so each tile is four times as wide as it is high.
    sheet = Image.open(io.BytesIO(r.content))
    assert sheet.size == (STORYBOARD_FRAMES * 4 * STORYBOARD_TILE_HEIGHT, 160)


def test_the_thumbnail_sweep_fills_the_display_size_and_drops_a_squeezed_storyboard(
    server, tmp_path
):
    """After the upgrade clears a video's thumbnail, the sweep renders it in
    the shape it plays at, stores that size, and removes the storyboard cut
    in the stored shape so the route makes it again."""
    data = Path(_stretched_clip(str(tmp_path / "src.mp4"), "2/1")).read_bytes()
    root = server.vault.image_root
    picture = ImageUtils.create_picture_from_bytes(root, data)
    picture.display_width = picture.display_height = None
    picture.thumbnail_width = picture.thumbnail_height = None
    pic_id = _insert(server, picture)
    stored = _file_path(server, pic_id)
    board = ImageUtils.write_derived_media_bytes(root, stored, "storyboard", b"sb")
    assert board and os.path.isfile(board)

    task = ThumbnailGenerationTask(
        server.vault.db,
        [SimpleNamespace(id=pic_id, file_path=stored, faces=[])],
        server.vault.library_picture_path,
    )
    task._run_task()

    row = server.vault.db.run_immediate_read_task(lambda s: s.get(Picture, pic_id))
    assert (row.display_width, row.display_height) == (128, 32)
    assert (row.thumbnail_width, row.thumbnail_height) == (128, 32)
    assert not os.path.exists(board)


def test_a_face_found_on_a_stretched_clip_leaves_its_thumbnail_in_its_play_shape(
    server, tmp_path, monkeypatch
):
    """Face extraction stores the thumbnail's size again with the square cut
    round the face, so it has to look up the size the clip plays at."""
    data = Path(_stretched_clip(str(tmp_path / "src.mp4"), "2/1")).read_bytes()
    picture = ImageUtils.create_picture_from_bytes(server.vault.image_root, data)
    pic_id = _insert(server, picture)
    found = SimpleNamespace(bbox=[48.0, 0.0, 64.0, 32.0], embedding=None)
    monkeypatch.setattr(
        FaceExtractionTask,
        "detect_faces_in_images",
        staticmethod(lambda _app, images, **_kwargs: [[found] for _ in images]),
    )
    task = FaceExtractionTask(
        server.vault.db,
        SimpleNamespace(keep_models_in_memory=True),
        [SimpleNamespace(id=pic_id, file_path=_file_path(server, pic_id))],
    )
    task._init_insightface_app = lambda: None
    task._run_task()
    for write in task.pending_writes:
        write.result()

    row = server.vault.db.run_immediate_read_task(lambda s: s.get(Picture, pic_id))
    assert (row.thumbnail_width, row.thumbnail_height) == (128, 32)
    assert row.square_crop_x > 64, "the square is not round the face"


def test_a_stretched_clips_thumbnail_made_on_request_takes_its_play_shape(
    server, owner, tmp_path
):
    data = Path(_stretched_clip(str(tmp_path / "src.mp4"), "2/1")).read_bytes()
    root = server.vault.image_root
    picture = ImageUtils.create_picture_from_bytes(root, data)
    pic_id = _insert(server, picture)
    os.remove(ImageUtils.get_thumbnail_path(root, picture.file_path))
    r = owner.get(f"{API}/pictures/thumbnails/{pic_id}.webp")
    assert r.status_code == 200, r.text
    assert Image.open(io.BytesIO(r.content)).size == (128, 32)


def test_a_stretched_clips_face_box_lands_where_its_thumbnail_shows_it(
    server, owner, tmp_path
):
    """A 64x32 clip at 1:2 plays square, which is nearer the stored size
    turned than as stored; the face on its right quarter must not be mapped
    as if the clip were turned."""
    data = Path(_stretched_clip(str(tmp_path / "src.mp4"), "1/2")).read_bytes()
    picture = ImageUtils.create_picture_from_bytes(server.vault.image_root, data)
    assert (picture.thumbnail_width, picture.thumbnail_height) == (64, 64)
    pic_id = _insert(server, picture)

    def add_face(session: Session):
        session.add(
            Face(picture_id=pic_id, frame_index=0, face_index=0, bbox=[48, 0, 64, 32])
        )
        session.commit()

    server.vault.db.run_task(add_face)
    r = owner.post(f"{API}/pictures/thumbnails", json={"ids": [pic_id]})
    assert r.status_code == 200, r.text
    faces = r.json()[str(pic_id)]["faces"]
    assert [face["bbox"] for face in faces] == [[48, 0, 64, 64]]


def test_every_grid_response_carries_a_stretched_clips_play_size(
    server, owner, tmp_path
):
    """The grid, the filmstrip and an opened stack read a card's size from
    these four responses; one that drops the play size shows the stored one."""
    data = Path(_stretched_clip(str(tmp_path / "src.mp4"), "2/1")).read_bytes()
    root = server.vault.image_root
    clip = ImageUtils.create_picture_from_bytes(root, data)
    other = ImageUtils.create_picture_from_bytes(root, data, picture_uuid="b.mp4")

    def stack_them(session: Session):
        stack = PictureStack()
        session.add(stack)
        session.flush()
        for position, picture in enumerate((clip, other)):
            picture.stack_id = stack.id
            picture.stack_position = position
            session.add(picture)
        session.commit()
        return stack.id, clip.id

    stack_id, pic_id = server.vault.db.run_task(stack_them)
    play = {"display_width": 128, "display_height": 32}

    def size_of(row):
        return {key: row.get(key) for key in play}

    listed = owner.get(f"{API}/pictures", params={"id": pic_id, "fields": "grid"})
    assert listed.status_code == 200, listed.text
    assert [size_of(row) for row in listed.json()] == [play]

    streamed = owner.get(
        f"{API}/pictures/stream",
        params={"id": pic_id, "fields": "grid", "grid_lite": "true"},
    )
    assert streamed.status_code == 200, streamed.text
    assert [size_of(row) for row in streamed.json()["pictures"]] == [play]

    members = owner.get(f"{API}/stacks/{stack_id}/pictures", params={"fields": "grid"})
    assert members.status_code == 200, members.text
    rows = {row["id"]: row for row in members.json()}
    assert size_of(rows[pic_id]) == play

    batch = owner.post(f"{API}/pictures/thumbnails", json={"ids": [pic_id]})
    assert batch.status_code == 200, batch.text
    assert size_of(batch.json()[str(pic_id)]) == play


def test_a_video_detail_says_how_long_the_storyboard_spans(server, owner, tmp_path):
    """The lightbox seeks tile ``i`` to ``i / 10`` of this length, the one
    the tiles were taken over: 30 frames at 10 fps."""
    pic = _library_clip(server, tmp_path)
    detail = owner.get(f"{API}/pictures/{pic}/metadata")
    assert detail.status_code == 200, detail.text
    assert detail.json()["duration_seconds"] == pytest.approx(3.0)
    still = owner.get(f"{API}/pictures/{_still(server)}/metadata")
    assert still.json()["duration_seconds"] is None


def test_storyboard_route_refuses_a_still(server, owner):
    r = owner.get(STORYBOARD.format(id=_still(server)))
    assert r.status_code == 404
    assert r.json()["detail"] == "Picture is not a video"


def test_library_switch_clears_the_storyboard_locks(server):
    clear = server._clear_thumbnail_runtime_cache
    locks = closure_vars(clear)["storyboard_generation_locks"]
    # The map keeps a lock only while a request holds it, as a build in flight
    # during the switch would.
    held = asyncio.Lock()
    locks[1] = held
    clear()
    assert not locks


def test_a_finished_storyboard_build_keeps_no_lock(server, owner, tmp_path):
    pic = _library_clip(server, tmp_path, frames=8)
    assert owner.get(STORYBOARD.format(id=pic)).status_code == 200
    clear = server._clear_thumbnail_runtime_cache
    locks = closure_vars(clear)["storyboard_generation_locks"]
    gc.collect()
    assert pic not in locks


def _mint(owner, **body) -> str:
    r = owner.post(f"{API}/users/me/token", json={"description": "t", **body})
    assert r.status_code == 200, r.text
    return r.json()["token"]


def test_storyboard_is_picture_scoped_both_ways(server, owner, tmp_path):
    pic = _library_clip(server, tmp_path)
    other = _still(server)
    path = STORYBOARD.format(id=pic)
    assert_real_route(server.api, "GET", path, template=STORYBOARD)
    anon = TestClient(server.api)

    def get(token):
        return anon.get(path, headers={"Authorization": f"Bearer {token}"})

    in_scope = _mint(owner, scope="READ", resource_type="picture", resource_id=pic)
    assert get(in_scope).status_code == 200
    out_of_scope = _mint(
        owner, scope="READ", resource_type="picture", resource_id=other
    )
    assert get(out_of_scope).status_code == 403
    assert get(_mint(owner, scope="COMFYUI")).status_code == 403


# ---------------------------------------------------------------------------
# The reference-folder routes carry the cached files with the rows
# ---------------------------------------------------------------------------


def _reference_clip(server, folder_dir, name="clip.mp4"):
    os.makedirs(folder_dir, exist_ok=True)

    def make_folder(session: Session):
        folder = ReferenceFolder(folder=folder_dir, label="refs", status="active")
        session.add(folder)
        session.commit()
        session.refresh(folder)
        return folder.id

    folder_id = server.vault.db.run_task(make_folder)
    path = _write_clip(os.path.join(folder_dir, name), 12)
    pic = _insert(
        server,
        Picture(
            file_path=path,
            reference_folder_id=folder_id,
            pixel_sha=ImageUtils.calculate_hash_from_file_path(path),
            format="MP4",
            original_file_name=name,
        ),
    )
    _place_cached(server.vault.image_root, path)
    return folder_id, pic, path


def _assert_carried(server, old, new):
    root = server.vault.image_root
    assert os.path.isfile(ImageUtils.get_thumbnail_path(root, new))
    assert os.path.isfile(ImageUtils.derived_media_path(root, new, "storyboard"))
    assert not os.path.exists(ImageUtils.get_thumbnail_path(root, old))
    assert not os.path.exists(ImageUtils.derived_media_path(root, old, "storyboard"))


def test_relocating_a_reference_folder_carries_its_cached_files(
    server, owner, tmp_path, monkeypatch
):
    monkeypatch.setattr(server, "running_in_docker", lambda: False)
    old_root = os.path.realpath(str(tmp_path / "old"))
    folder_id, pic, old = _reference_clip(server, old_root)
    new_root = os.path.realpath(str(tmp_path / "new"))
    r = owner.post(
        f"{API}/reference-folders/{folder_id}/relocate",
        json={"destination_folder": new_root},
    )
    assert r.status_code == 200, r.text
    new = _file_path(server, pic)
    assert new == os.path.join(new_root, "clip.mp4")
    _assert_carried(server, old, new)


def test_moving_reference_pictures_carries_their_cached_files(server, owner, tmp_path):
    _, pic, old = _reference_clip(server, os.path.realpath(str(tmp_path / "from")))
    dest_dir = os.path.realpath(str(tmp_path / "to"))
    os.makedirs(dest_dir)

    def make_dest(session: Session):
        folder = ReferenceFolder(folder=dest_dir, label="to", status="active")
        session.add(folder)
        session.commit()
        session.refresh(folder)
        return folder.id

    dest_id = server.vault.db.run_task(make_dest)
    r = owner.post(
        f"{API}/reference-folders/{dest_id}/move-pictures",
        json={"picture_ids": [pic]},
    )
    assert r.status_code == 200, r.text
    new = _file_path(server, pic)
    assert new == os.path.join(dest_dir, "clip.mp4")
    _assert_carried(server, old, new)


def test_repointing_a_moved_reference_folder_carries_its_cached_files(
    server, owner, tmp_path
):
    old_root = os.path.realpath(str(tmp_path / "before"))
    folder_id, pic, old = _reference_clip(server, old_root)
    new_root = os.path.realpath(str(tmp_path / "after"))
    os.rename(old_root, new_root)  # The owner moved it outside PixlStash.
    r = owner.patch(f"{API}/reference-folders/{folder_id}", json={"folder": new_root})
    assert r.status_code == 200, r.text
    new = _file_path(server, pic)
    assert new == os.path.join(new_root, "clip.mp4")
    _assert_carried(server, old, new)


def test_repointing_onto_a_missing_file_drops_the_old_cached_files(
    server, owner, tmp_path
):
    folder_id, pic, old = _reference_clip(server, os.path.realpath(str(tmp_path / "x")))
    elsewhere = os.path.realpath(str(tmp_path / "empty"))
    os.makedirs(elsewhere)
    r = owner.patch(f"{API}/reference-folders/{folder_id}", json={"folder": elsewhere})
    assert r.status_code == 200, r.text
    root = server.vault.image_root
    assert not os.path.exists(ImageUtils.get_thumbnail_path(root, old))
    assert not os.path.exists(ImageUtils.derived_media_path(root, old, "storyboard"))


def test_repointing_a_picture_with_no_hash_drops_its_cached_files(
    server, owner, tmp_path
):
    old_root = os.path.realpath(str(tmp_path / "unhashed"))
    folder_id, pic, old = _reference_clip(server, old_root)

    def forget_hash(session: Session):
        session.get(Picture, pic).pixel_sha = None
        session.commit()

    server.vault.db.run_task(forget_hash)
    new_root = os.path.realpath(str(tmp_path / "unhashed-moved"))
    os.rename(old_root, new_root)
    r = owner.patch(f"{API}/reference-folders/{folder_id}", json={"folder": new_root})
    assert r.status_code == 200, r.text
    root = server.vault.image_root
    new = _file_path(server, pic)
    for path in (old, new):
        assert not os.path.exists(ImageUtils.get_thumbnail_path(root, path))
        assert not os.path.exists(
            ImageUtils.derived_media_path(root, path, "storyboard")
        )


# ---------------------------------------------------------------------------
# ffmpeg: playable copies and the waveform (#2807)
# ---------------------------------------------------------------------------


def _ffmpeg_clip(path, sound=True) -> str:
    """A 1 s 64x32 MPEG-4 clip made by the bundled ffmpeg, with a tone or not."""
    exe = ffmpeg_utils.ffmpeg_executable()
    assert exe, (
        "No ffmpeg found: these tests need one with an H.264 encoder. Put ffmpeg "
        "on PATH or set PIXLSTASH_FFMPEG to its absolute path."
    )
    assert ffmpeg_utils.h264_encoder(), (
        f"{exe} has none of {', '.join(ffmpeg_utils.H264_ENCODERS)}; these "
        "tests need an ffmpeg with an H.264 encoder."
    )
    cmd = [exe, "-y", "-loglevel", "error", "-f", "lavfi"]
    cmd += ["-i", "testsrc=d=1:s=64x32:r=10"]
    if sound:
        cmd += ["-f", "lavfi", "-i", "sine=d=1", "-c:a", "aac", "-shortest"]
    subprocess.run([*cmd, "-c:v", "mpeg4", path], check=True)
    return path


def _fourcc(path) -> str:
    code = int(cv2.VideoCapture(path).get(cv2.CAP_PROP_FOURCC))
    return "".join(chr((code >> 8 * i) & 0xFF) for i in range(4))


def test_a_copy_is_h264_and_leaves_no_temp_file(tmp_path):
    source = _ffmpeg_clip(str(tmp_path / "in.mp4"))
    dest = str(tmp_path / "copies" / "7.mp4")
    ffmpeg_utils.make_playable_copy(source, dest)
    assert _fourcc(dest) in ("h264", "avc1")
    assert os.listdir(tmp_path / "copies") == ["7.mp4"]


def test_a_failed_copy_raises_and_leaves_no_temp_file(tmp_path):
    source = tmp_path / "broken.mov"
    source.write_bytes(b"not a video at all")
    with pytest.raises(RuntimeError):
        ffmpeg_utils.make_playable_copy(str(source), str(tmp_path / "c" / "1.mp4"))
    assert os.listdir(tmp_path / "c") == []


def test_a_copy_of_frames_over_the_limit_fails_and_leaves_no_temp_file(
    tmp_path, monkeypatch
):
    source = _ffmpeg_clip(str(tmp_path / "in.mp4"))
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 100)
    with pytest.raises(RuntimeError):
        ffmpeg_utils.make_playable_copy(source, str(tmp_path / "c" / "1.mp4"))
    assert os.listdir(tmp_path / "c") == []


@pytest.mark.parametrize(
    ("picture_limit", "max_pixels"), [(100, "200"), (None, "2147483647")]
)
def test_ffmpeg_is_given_the_frame_limit_before_the_input(
    picture_limit, max_pixels, tmp_path, monkeypatch
):
    monkeypatch.setattr(ffmpeg_utils, "ffmpeg_executable", lambda: "ffmpeg")
    monkeypatch.setattr(ffmpeg_utils, "h264_encoder", lambda: "libx264")
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", picture_limit)
    commands = []

    def popen(cmd, **kwargs):
        commands.append(cmd)
        raise OSError("not started")

    monkeypatch.setattr(ffmpeg_utils.subprocess, "Popen", popen)
    with pytest.raises(OSError):
        ffmpeg_utils.make_playable_copy("in.mp4", str(tmp_path / "c" / "1.mp4"))
    (cmd,) = commands
    assert cmd[cmd.index("-max_pixels") + 1] == max_pixels
    assert cmd.index("-max_pixels") < cmd.index("-i")


def test_audio_peaks_reads_the_tone_and_answers_none_for_silence(tmp_path):
    duration, peaks = ffmpeg_utils.audio_peaks(_ffmpeg_clip(str(tmp_path / "s.mp4")))
    assert abs(duration - 1.0) < 0.1
    assert len(peaks) == ffmpeg_utils.WAVEFORM_BUCKETS
    assert min(peaks) >= 0 and max(peaks) == 1.0
    silent = _ffmpeg_clip(str(tmp_path / "q.mp4"), sound=False)
    assert ffmpeg_utils.audio_peaks(silent) is None


def test_describe_names_the_codec_or_the_container(tmp_path):
    info = VideoUtils.describe(_ffmpeg_clip(str(tmp_path / "a.mp4"), sound=False))
    assert info == {
        "pixel_frames": 10 * 64 * 32,
        "frame_pixels": 64 * 32,
        "duration": 1.0,
        "format": "MPEG-4",
    }
    exe = ffmpeg_utils.ffmpeg_executable()
    mkv = str(tmp_path / "b.mkv")
    subprocess.run(
        [exe, "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=d=1"]
        + ["-c:v", ffmpeg_utils.h264_encoder(), mkv],
        check=True,
    )
    assert VideoUtils.describe(mkv)["format"] == "MKV"


def test_backups_leave_the_video_copies_out(tmp_path):
    assert library_backup_service._VIDEO_COPY_DIR == VIDEO_COPY_DIR
    root = str(tmp_path)
    copy = ImageUtils.video_copy_path(root, 3)
    os.makedirs(os.path.dirname(copy))
    Path(copy).write_bytes(b"copy")
    thumb = ImageUtils.write_thumbnail_bytes(root, "clip.mp4", b"thumb")
    payload = [path for path, _ in library_backup_service._library_files(root)]
    assert thumb in payload
    assert copy not in payload


def _sound_clip(server, tmp_path, name="s.mp4", sound=True) -> int:
    data = Path(_ffmpeg_clip(str(tmp_path / name), sound=sound)).read_bytes()
    picture = ImageUtils.create_picture_from_bytes(server.vault.image_root, data)
    assert picture.is_video
    return _insert(server, picture)


def _status(client, pic) -> dict:
    r = client.get(COPY_STATUS.format(id=pic))
    assert r.status_code == 200, r.text
    return r.json()


def _until_settled(client, pic) -> dict:
    deadline = time.monotonic() + 60
    status = _status(client, pic)
    while status["state"] == "preparing" and time.monotonic() < deadline:
        time.sleep(0.1)
        status = _status(client, pic)
    return status


def _make_copy(client, pic) -> str:
    r = client.post(COPY.format(id=pic), json={"confirm": True})
    assert r.status_code == 200, r.text
    assert _until_settled(client, pic)["state"] == "ready"
    return ImageUtils.video_copy_path(client.server.vault.image_root, pic)


@pytest.fixture
def copier(server, owner):
    """The owner's client, with its server, and no copy left running after."""
    owner.server = server
    yield owner
    _thumbnails._copy_executor.submit(lambda: None).result(timeout=60)


def _row(server, pic):
    return server.vault.db.run_immediate_read_task(lambda s: s.get(VideoCopy, pic))


def test_a_copy_goes_none_preparing_ready_and_serves_ranges(copier, server, tmp_path):
    pic = _sound_clip(server, tmp_path)
    for method, path, template in (
        ("GET", COPY_STATUS.format(id=pic), COPY_STATUS),
        ("POST", COPY.format(id=pic), COPY),
        ("GET", COPY_FILE.format(id=pic), COPY_FILE),
    ):
        assert_real_route(server.api, method, path, template=template)
    before = _status(copier, pic)
    assert before["state"] == "none"
    assert before["format"] == "MPEG-4"
    assert before["duration_seconds"] == 1.0
    assert 0 <= before["estimate_seconds"] <= _thumbnails.COPY_OFFER_SECONDS
    assert copier.get(COPY_FILE.format(id=pic)).status_code == 404

    started = copier.post(COPY.format(id=pic), json={"confirm": False}).json()
    assert started["state"] == "preparing"
    assert started["remaining_seconds"] is not None
    assert _until_settled(copier, pic)["state"] == "ready"

    r = copier.get(COPY_FILE.format(id=pic), headers={"Range": "bytes=0-99"})
    assert r.status_code == 206
    assert r.headers["accept-ranges"] == "bytes"
    assert r.headers["content-type"] == "video/mp4"
    assert len(r.content) == 100
    row = _row(server, pic)
    path = ImageUtils.video_copy_path(server.vault.image_root, pic)
    assert row.bytes == os.path.getsize(path) and row.pixel_frames == 10 * 64 * 32
    # Already made: answered, not made again.
    again = copier.post(COPY.format(id=pic), json={"confirm": False}).json()
    assert again["state"] == "ready"


def test_a_long_copy_is_offered_until_confirmed(copier, server, tmp_path, monkeypatch):
    pic = _sound_clip(server, tmp_path)
    # With no copy made yet, the estimate divides by this.
    assert copier.delete(COPIES).status_code == 200
    monkeypatch.setattr(_thumbnails, "DEFAULT_COPY_RATE", 1000)
    offer = copier.post(COPY.format(id=pic), json={"confirm": False}).json()
    assert offer["state"] == "offered"
    assert offer["estimate_seconds"] == round(10 * 64 * 32 / 1000, 1)
    assert _status(copier, pic)["state"] == "none"  # Nothing started.
    started = copier.post(COPY.format(id=pic), json={"confirm": True}).json()
    assert started["state"] == "preparing"
    assert _until_settled(copier, pic)["state"] == "ready"


def test_an_unmeasured_copy_does_not_set_the_rate(copier, server, tmp_path):
    pic = _sound_clip(server, tmp_path)
    _make_copy(copier, pic)

    def unmeasure(session):
        session.get(VideoCopy, pic).pixel_frames = 0
        session.commit()

    server.vault.db.run_task(unmeasure)
    other = _sound_clip(server, tmp_path, name="other.mp4")
    assert _status(copier, other)["estimate_seconds"] is not None


def test_a_changed_original_makes_the_copy_count_as_none(copier, server, tmp_path):
    pic = _sound_clip(server, tmp_path)
    path = _make_copy(copier, pic)
    source = ImageUtils.resolve_picture_path(
        server.vault.image_root, _file_path(server, pic)
    )
    stat = os.stat(source)
    os.utime(source, (stat.st_atime, stat.st_mtime + 5))
    assert _status(copier, pic)["state"] == "none"
    assert _row(server, pic) is None
    assert not os.path.exists(path)


def test_a_missing_copy_file_counts_as_none(copier, server, tmp_path):
    pic = _sound_clip(server, tmp_path)
    os.remove(_make_copy(copier, pic))
    assert copier.get(COPY_FILE.format(id=pic)).status_code == 404
    assert _row(server, pic) is None


def test_a_failed_copy_is_reported_once(copier, server, tmp_path, monkeypatch):
    pic = _sound_clip(server, tmp_path)

    def fail(source, dest, on_start=None, handle=None):
        raise RuntimeError("forced")

    monkeypatch.setattr(ffmpeg_utils, "make_playable_copy", fail)
    assert copier.post(COPY.format(id=pic), json={}).json()["state"] == "preparing"
    failed = _until_settled(copier, pic)
    assert failed["state"] == "failed" and failed["detail"]
    assert _status(copier, pic)["state"] == "none"


def test_a_library_switch_forgets_the_old_job(copier, server, tmp_path, monkeypatch):
    pic = _sound_clip(server, tmp_path)
    release = threading.Event()

    def hang(source, dest, on_start=None, handle=None):
        release.wait(30)
        raise RuntimeError("stopped")

    monkeypatch.setattr(ffmpeg_utils, "make_playable_copy", hang)
    try:
        assert copier.post(COPY.format(id=pic), json={}).json()["state"] == "preparing"
        assert _status(copier, pic)["state"] == "preparing"
        server._clear_thumbnail_runtime_cache()
        # The same id in the next library is not this library's job.
        assert _status(copier, pic)["state"] == "none"
    finally:
        release.set()
    _thumbnails._copy_executor.submit(lambda: None).result(timeout=30)
    assert _status(copier, pic)["state"] == "none"  # Its failure is never reported.


def test_the_scrapheap_keeps_a_copy_and_a_purge_removes_it(copier, server, tmp_path):
    pic = _sound_clip(server, tmp_path)
    path = _make_copy(copier, pic)
    assert copier.delete(f"{API}/pictures/{pic}").status_code == 200
    assert os.path.isfile(path) and _row(server, pic) is not None
    assert _status(copier, pic)["state"] == "ready"
    preview = copier.post(
        f"{API}/pictures/scrapheap/delete-preview", json={"ids": [pic]}
    )
    token = preview.json()["confirm_token"]
    r = copier.request(
        "DELETE",
        f"{API}/pictures/scrapheap",
        json={"picture_ids": [pic], "include_protected": True, "confirm_token": token},
    )
    assert r.status_code == 200, r.text
    deadline = time.monotonic() + 10
    while os.path.exists(path) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not os.path.exists(path)
    assert _row(server, pic) is None  # By the cascade.


def test_settings_count_and_delete_the_copies(copier, server, tmp_path):
    assert copier.delete(COPIES).status_code == 200
    assert copier.get(COPIES).json() == {"count": 0, "bytes": 0}
    pic = _sound_clip(server, tmp_path)
    size = os.path.getsize(_make_copy(copier, pic))
    stranger = os.path.join(server.vault.image_root, VIDEO_COPY_DIR, "abc.mp4")
    Path(stranger).write_bytes(b"not ours")
    try:
        assert copier.get(COPIES).json() == {"count": 1, "bytes": size}
        assert copier.delete(COPIES).json() == {"deleted": 1, "bytes": size}
        assert os.path.isfile(stranger)
    finally:
        os.remove(stranger)
    assert _row(server, pic) is None
    assert _status(copier, pic)["state"] == "none"


def test_startup_sweeps_temp_and_orphaned_copy_files(copier, server, tmp_path):
    pic = _sound_clip(server, tmp_path)
    kept = _make_copy(copier, pic)
    folder = os.path.dirname(kept)
    leftovers = [
        os.path.join(folder, ffmpeg_utils.COPY_TMP_PREFIX + "abc.mp4"),
        os.path.join(folder, "987654.mp4"),
    ]
    strangers = [os.path.join(folder, name) for name in ("notes.txt", "mine.mp4")]
    for path in leftovers + strangers:
        Path(path).write_bytes(b"x")
    server._sweep_video_copies()
    assert os.path.isfile(kept)
    assert not any(os.path.exists(path) for path in leftovers)
    # Only a copy's or a temp file's name shape is ever removed.
    assert all(os.path.isfile(path) for path in strangers)
    for path in strangers:
        os.remove(path)


def test_an_unreadable_copies_folder_does_not_stop_startup(
    copier, server, tmp_path, monkeypatch, caplog
):
    _make_copy(copier, _sound_clip(server, tmp_path))

    def unreadable(path):
        raise PermissionError(13, "Permission denied", path)

    monkeypatch.setattr(maintenance.os, "listdir", unreadable)
    with caplog.at_level(logging.WARNING):
        server._sweep_video_copies()
    assert "Could not sweep the video copies" in caplog.text


def test_no_ffmpeg_means_unavailable_and_503(copier, server, tmp_path, monkeypatch):
    pic = _sound_clip(server, tmp_path)
    monkeypatch.setattr(_thumbnails, "ffmpeg_executable", lambda: None)
    assert _status(copier, pic)["state"] == "unavailable"
    assert copier.get(WAVEFORM.format(id=pic)).status_code == 503


def test_a_still_has_no_copy_and_no_waveform(copier, server):
    still = _still(server)
    assert _status(copier, still)["state"] == "unavailable"
    assert copier.get(WAVEFORM.format(id=still)).status_code == 404


def test_waveform_route_reads_and_caches_the_peaks(copier, server, tmp_path):
    pic = _sound_clip(server, tmp_path)
    assert_real_route(server.api, "GET", WAVEFORM.format(id=pic), template=WAVEFORM)
    body = copier.get(WAVEFORM.format(id=pic)).json()
    assert len(body["peaks"]) == 512
    assert all(0 <= p <= 1 for p in body["peaks"]) and max(body["peaks"]) == 1
    assert abs(body["duration"] - 1.0) < 0.1
    assert os.path.isfile(
        ImageUtils.derived_media_path(
            server.vault.image_root, _file_path(server, pic), "waveform"
        )
    )


def test_a_finished_waveform_build_keeps_no_lock(copier, server, tmp_path):
    pic = _sound_clip(server, tmp_path)
    assert copier.get(WAVEFORM.format(id=pic)).status_code == 200
    locks = closure_vars(server._clear_thumbnail_runtime_cache)[
        "waveform_generation_locks"
    ]
    gc.collect()
    assert pic not in locks


def test_a_silent_clip_answers_null_cached_without_a_warning(
    copier, server, tmp_path, monkeypatch, caplog
):
    pic = _sound_clip(server, tmp_path, name="q.mp4", sound=False)
    with caplog.at_level(logging.WARNING):
        body = copier.get(WAVEFORM.format(id=pic)).json()
    assert body == {"duration": None, "peaks": None}
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]

    def probe_again(*args, **kwargs):
        raise AssertionError("the silent answer was not cached")

    monkeypatch.setattr(ffmpeg_utils, "audio_peaks", probe_again)
    assert copier.get(WAVEFORM.format(id=pic)).json() == body


def test_copy_and_waveform_routes_are_picture_scoped_both_ways(
    copier, server, tmp_path
):
    pic = _sound_clip(server, tmp_path)
    _make_copy(copier, pic)
    other = _still(server)
    anon = TestClient(server.api)
    # Unmarked on purpose: a watermark token is refused the copy outright, which
    # is its own test below and would read here as a scope refusal.
    in_scope = _mint(
        copier, scope="READ", resource_type="picture", resource_id=pic, watermark=False
    )
    out_of_scope = _mint(
        copier, scope="READ", resource_type="picture", resource_id=other
    )
    comfyui = _mint(copier, scope="COMFYUI")

    def call(method, path, token):
        return anon.request(
            method,
            path,
            headers={"Authorization": f"Bearer {token}"},
            json={} if method == "POST" else None,
        )

    for path, template in (
        (COPY_STATUS.format(id=pic), COPY_STATUS),
        (COPY_FILE.format(id=pic), COPY_FILE),
        (WAVEFORM.format(id=pic), WAVEFORM),
    ):
        assert_real_route(server.api, "GET", path, template=template)
        assert call("GET", path, in_scope).status_code == 200, path
        assert call("GET", path, out_of_scope).status_code == 403, path
        assert call("GET", path, comfyui).status_code == 403, path
    post = COPY.format(id=pic)
    assert_real_route(server.api, "POST", post, template=COPY)
    assert copier.post(post, json={}).status_code == 200
    # A share token is read-only: it may watch a copy, not start one.
    for token in (in_scope, out_of_scope, comfyui):
        assert call("POST", post, token).status_code == 403


def test_a_watermark_token_gets_no_unmarked_video(copier, server, tmp_path):
    """A token that must see the watermark never gets a video's frames.

    A video cannot carry the watermark, so both the playable copy and the
    original are refused to such a token, and the copy's status says why
    rather than "ready". The unmarked token and the owner are the positive
    controls on the same picture and the same finished copy.
    """
    pic = _sound_clip(server, tmp_path)
    _make_copy(copier, pic)
    original = f"{API}/pictures/{pic}.mp4"
    assert_real_route(server.api, "GET", COPY_FILE.format(id=pic), template=COPY_FILE)
    assert_real_route(
        server.api, "GET", original, template=API + "/pictures/{id}.{ext}"
    )
    anon = TestClient(server.api)
    marked = _mint(
        copier, scope="READ", resource_type="picture", resource_id=pic, watermark=True
    )
    unmarked = _mint(
        copier, scope="READ", resource_type="picture", resource_id=pic, watermark=False
    )

    def get(path, token):
        return anon.get(path, headers={"Authorization": f"Bearer {token}"})

    r = get(COPY_FILE.format(id=pic), marked)
    assert r.status_code == 403, (r.status_code, r.headers.get("content-type"))
    r = get(original, marked)
    assert r.status_code == 403, (r.status_code, r.headers.get("content-type"))
    status = get(COPY_STATUS.format(id=pic), marked)
    assert status.status_code == 200, status.text
    assert status.json()["state"] == "unavailable"
    assert "watermark" in status.json()["detail"]

    for client_get in (lambda p: get(p, unmarked), copier.get):
        r = client_get(COPY_FILE.format(id=pic))
        assert r.status_code == 200 and r.headers["content-type"] == "video/mp4"
        r = client_get(original)
        assert r.status_code == 200 and r.headers["content-type"] == "video/mp4"
        assert client_get(COPY_STATUS.format(id=pic)).json()["state"] == "ready"


def test_a_watermarked_share_link_refuses_a_video_as_the_picture_route_does(
    owner, server, tmp_path
):
    """A share link that must show the watermark answers a video with the
    picture route's 403 and reason. An unmarked link to the same video and a
    marked link to a still are the positive controls on the same route.
    """
    clip = _library_clip(server, tmp_path)
    still = _still(server)
    assert_real_route(server.api, "GET", "/share/x.mp4", template="/share/{token_slug}")
    anon = TestClient(server.api)

    def share(pic, ext, watermark):
        token = _mint(
            owner,
            scope="READ",
            resource_type="picture",
            resource_id=pic,
            watermark=watermark,
        )
        # Absolute, so the conftest leaves the path without the API prefix.
        return anon.get(f"http://testserver/share/{token}.{ext}")

    r = share(clip, "mp4", watermark=True)
    assert (r.status_code, r.text) == (403, VIDEO_WATERMARK_REFUSAL)
    r = share(clip, "mp4", watermark=False)
    assert (r.status_code, r.headers["content-type"]) == (200, "video/mp4")
    r = share(still, "png", watermark=True)
    assert (r.status_code, r.headers["content-type"]) == (200, "image/png")


def test_the_copies_settings_are_owner_only(copier, server, tmp_path):
    pic = _sound_clip(server, tmp_path)
    assert_real_route(server.api, "GET", COPIES)
    assert_real_route(server.api, "DELETE", COPIES)
    assert copier.get(COPIES).status_code == 200
    anon = TestClient(server.api)
    scoped = _mint(copier, scope="READ", resource_type="picture", resource_id=pic)
    for token in (scoped, _mint(copier, scope="READ"), _mint(copier, scope="COMFYUI")):
        headers = {"Authorization": f"Bearer {token}"}
        assert anon.get(COPIES, headers=headers).status_code == 403
        assert anon.delete(COPIES, headers=headers).status_code == 403


def test_a_finished_copy_serves_before_its_status_is_read(copier, server, tmp_path):
    pic = _sound_clip(server, tmp_path)
    assert copier.post(COPY.format(id=pic), json={"confirm": True}).status_code == 200
    _thumbnails._copy_executor.submit(lambda: None).result(timeout=60)
    r = copier.get(COPY_FILE.format(id=pic))
    assert r.status_code == 200 and r.headers["content-type"] == "video/mp4"


def test_a_queued_copy_never_starts_after_a_clear(
    copier, server, tmp_path, monkeypatch
):
    first = _sound_clip(server, tmp_path, name="a.mp4")
    second = _sound_clip(server, tmp_path, name="b.mp4")
    release = threading.Event()
    started = []

    def hang(source, dest, on_start=None, handle=None):
        started.append(dest)
        release.wait(30)
        raise RuntimeError("stopped")

    monkeypatch.setattr(ffmpeg_utils, "make_playable_copy", hang)
    try:
        for pic in (first, second):
            assert copier.post(COPY.format(id=pic), json={}).json()["state"] == (
                "preparing"
            )
        deadline = time.monotonic() + 10
        while not started and time.monotonic() < deadline:
            time.sleep(0.01)
        server._clear_thumbnail_runtime_cache()
    finally:
        release.set()
    _thumbnails._copy_executor.submit(lambda: None).result(timeout=30)
    root = server.vault.image_root
    assert started == [ImageUtils.video_copy_path(root, first)]


def test_shutdown_cancels_queued_copies_too(server, monkeypatch):
    called = []
    monkeypatch.setattr(
        server, "_clear_thumbnail_runtime_cache", lambda: called.append(True)
    )
    # Leave the shared server as it was: no close, no generation clean-up.
    monkeypatch.setattr(server.vault, "close", lambda: None)
    monkeypatch.setattr(server, "library_switch", None)
    server._close_active_vault()
    assert called == [True]


def test_the_status_reads_disk_and_db_outside_the_jobs_lock(
    copier, server, tmp_path, monkeypatch
):
    pic = _sound_clip(server, tmp_path)
    lock = closure_vars(server._clear_thumbnail_runtime_cache)["copy_jobs_lock"]
    held = []
    real = VideoUtils.describe

    def describe(path, handle=None):
        held.append(lock.locked())
        return real(path, handle)

    monkeypatch.setattr(VideoUtils, "describe", describe)
    _status(copier, pic)
    copier.post(COPY.format(id=pic), json={"confirm": False})
    _until_settled(copier, pic)
    assert held and not any(held)


def _clip_for(ext, path):
    exe = ffmpeg_utils.ffmpeg_executable()
    codecs = ["-c:v", "libvpx-vp9", "-c:a", "libopus"] if ext == ".webm" else []
    subprocess.run(
        [exe, "-y", "-loglevel", "error", "-f", "lavfi", "-i"]
        + ["testsrc=d=1:s=64x32:r=10", "-f", "lavfi", "-i", "sine=d=1"]
        + (codecs or ["-c:v", "mpeg4", "-c:a", "aac"])
        + ["-shortest", path],
        check=True,
    )
    return path


@pytest.mark.parametrize("ext", VIDEO_EXTENSIONS)
def test_every_accepted_container_passes_the_input_whitelist(tmp_path, ext):
    source = _clip_for(ext, str(tmp_path / f"clip{ext}"))
    dest = str(tmp_path / "copy.mp4")
    ffmpeg_utils.make_playable_copy(source, dest)
    assert _fourcc(dest) in ("h264", "avc1")
    duration, peaks = ffmpeg_utils.audio_peaks(source)
    assert len(peaks) == 512 and duration > 0.9


def test_ffmpeg_follows_no_playlist_and_no_url(tmp_path):
    _ffmpeg_clip(str(tmp_path / "real.mp4"))
    # A concat playlist named like a clip would make ffmpeg read another file.
    playlist = tmp_path / "playlist.mp4"
    playlist.write_text("ffconcat version 1.0\nfile 'real.mp4'\n")
    assert ffmpeg_utils.audio_peaks(str(playlist)) is None
    with pytest.raises(RuntimeError):
        ffmpeg_utils.make_playable_copy(str(playlist), str(tmp_path / "c.mp4"))
    probe = subprocess.run(
        [ffmpeg_utils.ffmpeg_executable(), "-nostdin"]
        + ffmpeg_utils._input("tcp://127.0.0.1:9"),
        capture_output=True,
        text=True,
    )
    assert "not on whitelist" in probe.stderr


@pytest.mark.parametrize(
    "text",
    [
        "ffconcat version 1.0\nfile 'real.mp4'\n",
        "v=0\r\nc=IN IP4 127.0.0.1\r\nt=0 0\r\nm=video 45678 RTP/AVP 96\r\n"
        "a=rtpmap:96 H264/90000\r\n",
    ],
    ids=["a list of files", "a stream description"],
)
def test_opencv_follows_no_list_and_no_stream_description(tmp_path, monkeypatch, text):
    """§13. Named like a clip, one would make OpenCV's FFmpeg open the files it
    names, or a port. By path and from an open file it is no video."""
    monkeypatch.chdir(tmp_path)
    _ffmpeg_clip("real.mp4")
    Path("text.mp4").write_text(text)
    for name, frames in (("real.mp4", 3), ("text.mp4", 0)):
        with open(name, "rb") as opened:
            for handle in (None, opened):
                strip = VideoUtils.extract_storyboard_frames(name, 3, handle)
                assert len(strip) == frames
                assert (VideoUtils.describe(name, handle) is None) == (frames == 0)


# FFmpeg would number the .png files. It refuses a damaged .gif, and OpenCV's own
# picture reader, asked next, would number those.
@pytest.mark.parametrize("ext", ["png", "gif"])
@pytest.mark.parametrize("whole", [True, False], ids=["whole", "damaged"])
def test_opencv_takes_no_file_name_for_a_numbered_series(tmp_path, whole, ext):
    """A picture named ``shot%02d.png`` is that file, not ``shot00.png`` and on."""
    other, named = tmp_path / f"shot00.{ext}", tmp_path / f"shot%02d.{ext}"
    Image.new("RGB", (16, 16), (200, 200, 200)).save(other)
    Image.new("RGB", (64, 32)).save(named)
    if not whole:
        named.write_bytes(b"not a picture")
    frame = VideoUtils.read_first_video_frame_bgr(str(named))
    assert (frame is not None) == whole
    assert frame is None or frame.shape == (32, 64, 3)


def test_opencv_reads_every_accepted_format_from_an_open_file(tmp_path):
    """Positive control for the formats OpenCV is held to: each video extension,
    and a cut-off JPEG, which Pillow refuses and OpenCV reads in part."""
    for ext in VIDEO_EXTENSIONS:
        # FFmpeg writes no MPEG-4 into a WebM; both are read as Matroska.
        clip = _ffmpeg_clip(str(tmp_path / f"clip{ext.replace('webm', 'mkv')}"))
        with open(clip, "rb") as handle:
            frame = VideoUtils.read_first_video_frame_bgr(f"clip{ext}", handle)
            assert frame is not None and frame.shape == (32, 64, 3), ext
    noise = np.random.default_rng(0).integers(0, 255, (400, 400, 3), np.uint8)
    whole = io.BytesIO()
    Image.fromarray(noise).save(whole, "JPEG")
    cut = tmp_path / "cut.jpg"
    cut.write_bytes(whole.getvalue()[: len(whole.getvalue()) // 2])
    with open(cut, "rb") as handle:
        assert ImageUtils.load_image_or_video(str(cut), handle).shape == noise.shape


def test_a_failed_waveform_is_cached_until_the_original_changes(
    copier, server, tmp_path, monkeypatch
):
    pic = _sound_clip(server, tmp_path)
    calls = []

    def broken(source, handle=None):
        calls.append(source)
        raise RuntimeError("forced")

    monkeypatch.setattr(ffmpeg_utils, "audio_peaks", broken)
    for _ in range(2):
        r = copier.get(WAVEFORM.format(id=pic))
        assert r.status_code == 200
        assert r.json() == {"duration": None, "peaks": None}
    assert len(calls) == 1
    source = ImageUtils.resolve_picture_path(
        server.vault.image_root, _file_path(server, pic)
    )
    os.utime(source, (time.time() + 60, time.time() + 60))
    copier.get(WAVEFORM.format(id=pic))
    assert len(calls) == 2


def test_a_corrupt_waveform_cache_is_read_again(copier, server, tmp_path):
    pic = _sound_clip(server, tmp_path)
    cached = ImageUtils.derived_media_path(
        server.vault.image_root, _file_path(server, pic), "waveform"
    )
    os.makedirs(os.path.dirname(cached), exist_ok=True)
    Path(cached).write_text('{"duration": 1.0, "pea')
    r = copier.get(WAVEFORM.format(id=pic))
    assert r.status_code == 200 and len(r.json()["peaks"]) == 512


def test_the_owner_only_copies_routes_hold_at_the_gate(
    copier, server, tmp_path, monkeypatch
):
    """Same negatives with the READ-token belts emptied: the gate alone refuses."""
    monkeypatch.setattr(auth, "READ_BLOCKED_GET_PATHS", frozenset())
    monkeypatch.setattr(auth, "READ_BLOCKED_GET_PREFIXES", ())
    pic = _sound_clip(server, tmp_path)
    anon = TestClient(server.api)
    scoped = _mint(copier, scope="READ", resource_type="picture", resource_id=pic)
    for token in (scoped, _mint(copier, scope="READ"), _mint(copier, scope="COMFYUI")):
        r = anon.get(COPIES, headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 403, r.text
    # The positive control on the same emptied belts.
    assert copier.get(COPIES).status_code == 200


def test_the_waveform_decodes_at_most_the_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(ffmpeg_utils, "_PEAK_MAX_SECONDS", 0.5)
    duration, _ = ffmpeg_utils.audio_peaks(_ffmpeg_clip(str(tmp_path / "s.mp4")))
    assert abs(duration - 0.5) < 0.05


# ---------------------------------------------------------------------------
# Which ffmpeg, and which H.264 encoder (no GPL ffmpeg is shipped)
# ---------------------------------------------------------------------------


@pytest.fixture
def fresh_resolver():
    """Forget the cached ffmpeg and encoder, before and after."""
    for fn in (ffmpeg_utils.ffmpeg_executable, ffmpeg_utils.h264_encoder):
        fn.cache_clear()
    yield
    for fn in (ffmpeg_utils.ffmpeg_executable, ffmpeg_utils.h264_encoder):
        fn.cache_clear()


def test_the_env_var_wins_over_path(fresh_resolver, tmp_path, monkeypatch):
    own = tmp_path / "ffmpeg"
    own.write_bytes(b"")
    monkeypatch.setenv(ffmpeg_utils.FFMPEG_ENV, str(own))
    monkeypatch.setattr(ffmpeg_utils.shutil, "which", lambda name: "/usr/bin/ffmpeg")
    assert ffmpeg_utils.ffmpeg_executable() == str(own)


def test_a_missing_env_path_warns_and_falls_back_to_path(
    fresh_resolver, tmp_path, monkeypatch, caplog
):
    gone = str(tmp_path / "nowhere" / "ffmpeg")
    monkeypatch.setenv(ffmpeg_utils.FFMPEG_ENV, gone)
    monkeypatch.setenv("PATH", os.pathsep.join(["/usr/local/bin", "/usr/bin"]))
    monkeypatch.setattr(ffmpeg_utils.shutil, "which", lambda name: "/usr/bin/ffmpeg")
    with caplog.at_level(logging.WARNING):
        assert ffmpeg_utils.ffmpeg_executable() == "/usr/bin/ffmpeg"
    assert gone in caplog.text


def test_an_ffmpeg_found_only_in_the_working_directory_is_refused(
    fresh_resolver, tmp_path, monkeypatch
):
    # Windows' which() looks in the working directory before PATH.
    monkeypatch.delenv(ffmpeg_utils.FFMPEG_ENV, raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", "/usr/bin")
    stray = str(tmp_path / "ffmpeg.exe")
    monkeypatch.setattr(ffmpeg_utils.shutil, "which", lambda name: stray)
    assert ffmpeg_utils.ffmpeg_executable() is None
    monkeypatch.setenv("PATH", os.pathsep.join(["/usr/bin", str(tmp_path)]))
    ffmpeg_utils.ffmpeg_executable.cache_clear()
    assert ffmpeg_utils.ffmpeg_executable() == stray


def test_no_env_and_nothing_on_path_is_none(fresh_resolver, monkeypatch):
    monkeypatch.delenv(ffmpeg_utils.FFMPEG_ENV, raising=False)
    monkeypatch.setattr(ffmpeg_utils.shutil, "which", lambda name: None)
    assert ffmpeg_utils.ffmpeg_executable() is None
    assert ffmpeg_utils.h264_encoder() is None


def _encoders(*names) -> str:
    rows = "".join(f" V....D {name:<20} some encoder\n" for name in names)
    return "Encoders:\n V..... = Video\n ------\n" + rows + " A....D aac  AAC\n"


@pytest.mark.parametrize(
    "names, chosen",
    [
        (("libx264", "libopenh264"), "libopenh264"),
        (("h264_videotoolbox", "libx264", "libopenh264"), "libopenh264"),
        (("libx264", "h264_videotoolbox"), "h264_videotoolbox"),
        (("h264_videotoolbox",), "h264_videotoolbox"),
        (("libx264",), "libx264"),
        (("mpeg4", "libvpx-vp9"), None),
    ],
)
def test_the_h264_encoder_preference(names, chosen):
    assert ffmpeg_utils.pick_h264_encoder(_encoders(*names)) == chosen


def test_no_h264_encoder_means_no_copy_but_a_waveform(
    copier, server, tmp_path, monkeypatch
):
    pic = _sound_clip(server, tmp_path)
    monkeypatch.setattr(ffmpeg_utils, "h264_encoder", lambda: None)
    status = _status(copier, pic)
    assert status["state"] == "unavailable" and "H.264" in status["detail"]
    assert (
        copier.post(COPY.format(id=pic), json={"confirm": True}).json()["state"]
        == "unavailable"
    )
    assert len(copier.get(WAVEFORM.format(id=pic)).json()["peaks"]) == 512


def test_a_video_with_frames_larger_than_a_picture_gets_no_copy(
    copier, server, tmp_path, monkeypatch
):
    pic = _library_clip(server, tmp_path, frames=3)
    monkeypatch.setattr(_thumbnails, "ffmpeg_executable", lambda: "ffmpeg")
    monkeypatch.setattr(ffmpeg_utils, "h264_encoder", lambda: "libx264")
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 100)
    status = _status(copier, pic)
    assert status["state"] == "unavailable" and "larger" in status["detail"]
    answer = copier.post(COPY.format(id=pic), json={"confirm": True}).json()
    assert answer["state"] == "unavailable"


def test_no_picture_limit_puts_no_limit_on_video_frames(
    copier, server, tmp_path, monkeypatch
):
    pic = _library_clip(server, tmp_path, frames=3)
    monkeypatch.setattr(_thumbnails, "ffmpeg_executable", lambda: "ffmpeg")
    monkeypatch.setattr(ffmpeg_utils, "h264_encoder", lambda: "libx264")
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", None)
    assert _status(copier, pic)["state"] == "none"


def test_ffmpeg_never_inherits_pixlstash_variables(
    fresh_resolver, tmp_path, monkeypatch
):
    monkeypatch.setenv("PIXLSTASH_DESKTOP_SESSION", "example-session-token")
    envs = []
    real_popen = subprocess.Popen

    def popen(*args, **kwargs):
        envs.append(kwargs.get("env"))
        return real_popen(*args, **kwargs)

    source = _ffmpeg_clip(str(tmp_path / "s.mp4"))
    # subprocess.run starts its process through Popen too.
    monkeypatch.setattr(ffmpeg_utils.subprocess, "Popen", popen)
    ffmpeg_utils.h264_encoder.cache_clear()
    ffmpeg_utils.make_playable_copy(source, str(tmp_path / "c" / "1.mp4"))
    ffmpeg_utils.audio_peaks(source)
    # -encoders, the copy, the probe and the decode.
    assert len(envs) == 4
    for env in envs:
        assert env is not None and "PATH" in env
        assert not [key for key in env if key.startswith("PIXLSTASH_")]
