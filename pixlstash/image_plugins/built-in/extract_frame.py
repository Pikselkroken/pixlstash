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
            # The time counts from the clip's first frame, as the lightbox's
            # does, and picks the frame on screen then. OpenCV's own seeks
            # land on the wrong frame when the frame rate varies, as on a
            # phone clip.
            found = None
            start = VideoUtils.first_frame_and_time(cap, source_path)
            if start is not None:
                _, first_ms = start
                if first_ms is None:
                    raise ValueError(
                        "This video's frames carry no times, so the frame at "
                        f"{seconds:.2f}s cannot be found."
                    )
                found = VideoUtils.frame_at(
                    cap, source_path, first_ms + seconds * 1000.0
                )
        finally:
            cap.release()
        if found is None:
            logger.warning(
                "Extract frame: could not read the frame at %.3fs of %s",
                seconds,
                source_path,
            )
            raise ValueError(f"Could not read the frame at {seconds:.2f}s.")
        frame, moment = found
        frame = VideoUtils.tone_mapped(source_path, {moment: frame})[moment]
        self.report_progress(
            progress_callback,
            current=1,
            total=1,
            message=f"Extracted the frame at {seconds:.2f}s",
        )
        return Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
