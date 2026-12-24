"""Skin detail: draw each recognised person's saved skin detail on their face.

The people and their sets come in with the picture context (``needs_picture_context``), which the service read
from the database. This plugin reads no database. The drawing is the same as the lightbox preview's.
"""

from __future__ import annotations

import json
from typing import Any

import cv2
import numpy as np
from PIL import Image

from pixlstash.image_plugins.base import ImagePlugin
from pixlstash.pixl_logging import get_logger

logger = get_logger(__name__)


def _parse_people(raw: Any) -> dict | None:
    """The ``people`` parameter as a dict, or None for an empty value (each person's first set)."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except json.JSONDecodeError as exc:
        raise ValueError(f"The people setting is not valid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("The people setting must be an object, keyed by person id.")
    return parsed


class SkinDetailPlugin(ImagePlugin):
    """Draws the saved skin detail of each person whose face is on the picture."""

    name = "skin_detail"
    display_name = "Skin detail"
    description = (
        "Draws each recognised person's saved freckles, moles and blemishes on "
        "their face, from the sets saved for them."
    )
    author = "Gaute Lindkvist <lindkvis@gmail.com>"
    license = "GPL-3.0-only"
    models = []
    needs_picture_context = True
    keeps_faces = True
    transparency = "restore"

    def parameter_schema(self) -> list[dict[str, Any]]:
        return [
            {
                "name": "people",
                "label": "People",
                "type": "string",
                "default": "",
                "description": (
                    "JSON from the preview, keyed by person id: which set to draw "
                    "and any strengths to change. Empty draws each person's first "
                    "set at its saved strengths. Layers already on the picture are "
                    'left out unless a person\'s entry has "reapply": true.'
                ),
            }
        ]

    def run(
        self,
        images,
        parameters=None,
        progress_callback=None,
        error_callback=None,
        captions=None,
        picture_context=None,
    ):
        # Lazy: the drawing core loads its mesh data, which only a skin-detail run needs.
        from pixlstash.services.skin_detail_service import draw_people

        if picture_context is None or len(picture_context) != len(images):
            raise ValueError(
                "Skin detail needs one picture context for each image, and got none."
            )
        spec = _parse_people((parameters or {}).get("people", ""))
        outputs = []
        for idx, (image, context) in enumerate(zip(images, picture_context)):
            self.report_progress(
                progress_callback,
                current=idx + 1,
                total=len(images),
                message=f"Skin detail on picture {idx + 1}",
            )
            if not any(person["sets"] for person in context["people"].values()):
                logger.info(
                    "Skin detail: picture %s has no person with a set, left as it was",
                    context.get("picture_id"),
                )
                outputs.append(image)
                continue
            bgr = cv2.cvtColor(np.asarray(image.convert("RGB")), cv2.COLOR_RGB2BGR)
            out_bgr, drawn, messages, layer_ids = draw_people(
                bgr, context["people"], spec
            )
            # Read back by the plugin service, which records them on the output so a later run leaves them out.
            context["drawn_layer_ids"] = layer_ids
            for message in messages:
                self.report_error(error_callback, index=idx, message=message)
            logger.info(
                "Skin detail: picture %s, %d face(s) drawn, %d left as they were",
                context.get("picture_id"),
                drawn,
                len(messages),
            )
            outputs.append(Image.fromarray(cv2.cvtColor(out_bgr, cv2.COLOR_BGR2RGB)))
        return outputs
