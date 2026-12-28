"""Built-in extract-frame plugin."""

from __future__ import annotations

import logging
import math
from typing import Any

import cv2
from PIL import Image

from pixlstash.image_plugins.base import ImagePlugin
from pixlstash.utils.image_processing.video_utils import VideoUtils

logger = logging.getLogger(__name__)


class ExtractFramePlugin(ImagePlugin):
    """Take one frame of a video as a new picture.

    The lightbox's "Extract frame to picture" runs this with the time the
    video is showing (``{"time": 12.4}``, in seconds). It returns the frame as
    a still, which the plugin service saves as a JPEG dated like the video and
    places in the video's stack.
    """

    name = "extract_frame"
    display_name = "Extract frame"
    description = "Take the frame at a given time of a video as a new picture."
    author = "Gaute Lindkvist <https://github.com/pikselkroken/pixlstash>"
    license = "GPL-3.0-only"
    models = []
    supports_images = False
    supports_videos = True

    def parameter_schema(self) -> list[dict[str, Any]]:
        return [
            {
                "name": "time",
                "label": "Time (seconds)",
                "type": "number",
                "default": 0.0,
                "description": "How far into the video the frame is, in seconds.",
            }
        ]

    def run(
        self,
        images: list[Image.Image],
        parameters: dict[str, Any] | None = None,
        progress_callback=None,
        error_callback=None,
        captions: list[str] | None = None,
    ) -> list[Image.Image]:
        # A still has no frames to take; copying it would only import a
        # duplicate into its stack.
        raise ValueError("Extract frame works on videos only.")

    def run_video(
        self,
        source_path: str,
        parameters: dict[str, Any] | None = None,
        progress_callback=None,
        error_callback=None,
    ) -> Image.Image:
        raw = (parameters or {}).get("time", 0.0)
        try:
            seconds = float(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Time must be a number of seconds, not {raw!r}.") from exc
        # "nan" and "inf" parse, then fail in the frame arithmetic below.
        if not math.isfinite(seconds):
            raise ValueError(f"Time must be a number of seconds, not {raw!r}.")
        seconds = max(seconds, 0.0)
        cap = VideoUtils.open_capture(source_path)
        try:
            if not cap.isOpened():
                logger.warning("Extract frame: could not open video %s", source_path)
                raise ValueError("Could not open the video.")
            fps = cap.get(cv2.CAP_PROP_FPS)
            total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
            if fps > 0 and total > 0:
                # The frame on screen at t is the one that started at or before
                # it; the small nudge keeps t = n / fps, read back as a float a
                # hair under, on frame n rather than n - 1.
                index = min(int(seconds * fps + 1e-3), total - 1)
                sought = cap.set(cv2.CAP_PROP_POS_FRAMES, index)
            else:
                # WebM and MKV may report no frame count; seek by time instead.
                sought = cap.set(cv2.CAP_PROP_POS_MSEC, seconds * 1000.0)
            # A refused seek would read frame 0: the wrong still, said nowhere.
            ok, frame = cap.read() if sought else (False, None)
            moment = cap.get(cv2.CAP_PROP_POS_MSEC)
        finally:
            cap.release()
        if not ok or frame is None:
            logger.warning(
                "Extract frame: could not read the frame at %.3fs of %s",
                seconds,
                source_path,
            )
            raise ValueError(f"Could not read the frame at {seconds:.2f}s.")
        frame = VideoUtils.tone_mapped(source_path, {moment: frame})[moment]
        self.report_progress(
            progress_callback,
            current=1,
            total=1,
            message=f"Extracted the frame at {seconds:.2f}s",
        )
        return Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
