"""Built-in image scaling plugin."""

from __future__ import annotations

from typing import Any

from PIL import Image

from pixlstash.image_plugins.base import ImagePlugin
from pixlstash.utils.image_processing.animation import check_pixels


if hasattr(Image, "Resampling"):
    _RESAMPLING = Image.Resampling
else:
    _RESAMPLING = Image


class ScalingPlugin(ImagePlugin):
    name = "scaling"
    display_name = "Scaling"
    description = "Scale images up or down using common interpolation algorithms."
    author = "Gaute Lindkvist <lindkvis@gmail.com>"
    license = "GPL-3.0-only"
    models = []
    supports_images = True
    supports_videos = False
    supports_animation = True
    transparency = "rgba"

    SCALE_FACTORS = ["0.25", "0.5", "1.25", "1.5", "2.0", "4.0"]
    RESAMPLERS = {
        "nearest_neighbour": _RESAMPLING.NEAREST,
        "bilinear": _RESAMPLING.BILINEAR,
        "bicubic": _RESAMPLING.BICUBIC,
        "lanczos": _RESAMPLING.LANCZOS,
        "box": _RESAMPLING.BOX,
        "hamming": _RESAMPLING.HAMMING,
    }

    def parameter_schema(self) -> list[dict[str, Any]]:
        return [
            {
                "name": "algorithm",
                "label": "Algorithm",
                "type": "string",
                "default": "lanczos",
                "enum": sorted(self.RESAMPLERS.keys()),
                "description": "Interpolation algorithm used during scaling.",
            },
            {
                "name": "scale_factor",
                "label": "Scale Factor",
                "type": "string",
                "default": "2.0",
                "enum": self.SCALE_FACTORS,
                "description": "Target scale multiplier.",
            },
        ]

    def get_bbox_transform(self, parameters, source_size, output_size):
        """Scale bounding boxes proportionally to the output image dimensions."""
        src_w, src_h = source_size
        out_w, out_h = output_size
        if src_w <= 0 or src_h <= 0 or out_w <= 0 or out_h <= 0:
            return None
        scale_x = out_w / src_w
        scale_y = out_h / src_h

        def transform(bbox: list[int]) -> list[int]:
            x1, y1, x2, y2 = bbox
            return [
                int(round(x1 * scale_x)),
                int(round(y1 * scale_y)),
                int(round(x2 * scale_x)),
                int(round(y2 * scale_y)),
            ]

        return transform

    def run(
        self,
        images: list[Image.Image],
        parameters: dict[str, Any] | None = None,
        progress_callback=None,
        error_callback=None,
        captions: list[str] | None = None,
    ) -> list[Image.Image]:
        params = parameters or {}
        algorithm = str(params.get("algorithm") or "lanczos").strip().lower()

        if algorithm not in self.RESAMPLERS:
            algorithm = "lanczos"

        resampler = self.RESAMPLERS[algorithm]
        scale_factor = self._scale_factor(params)

        out: list[Image.Image] = []
        total = len(images)
        for idx, image in enumerate(images):
            try:
                width = max(1, int(round(image.width * scale_factor)))
                height = max(1, int(round(image.height * scale_factor)))
                out.append(image.resize((width, height), resample=resampler))
                self.report_progress(
                    progress_callback,
                    current=idx + 1,
                    total=total,
                    message=f"Scaled image {idx + 1}/{total}",
                )
            except Exception as exc:
                self.report_error(
                    error_callback,
                    index=idx,
                    message="Failed to scale image",
                    details={"error": str(exc)},
                )
                out.append(image.copy())
        return out

    def run_animation(
        self, images: list[Image.Image], parameters=None, **kwargs
    ) -> list[Image.Image]:
        """``run``, unless the frames and the larger outputs, held together, are
        over the pixel limit for one picture (``AnimationTooLargeError``)."""
        pixels = sum(image.width * image.height for image in images)
        check_pixels(int(pixels * (1 + self._scale_factor(parameters or {}) ** 2)))
        return self.run(images, parameters=parameters, **kwargs)

    def _scale_factor(self, params: dict[str, Any]) -> float:
        raw = str(params.get("scale_factor") or "2.0").strip()
        return float(raw if raw in self.SCALE_FACTORS else "2.0")
