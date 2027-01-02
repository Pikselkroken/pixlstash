"""The Studio's canvas and collage, added to a scene run's graph.

A scene run fans its location out over the cast's pictures (`workflow_fan_out`)
and asks three things more of the graph, all here:

- **Canvas aspect**: picture 1 is centre-cropped to the aspect before anything
  reads it, so the canvas, the conditioning and the collage all see the crop.
  The crop is inserted after the fan-out, so the fanned pictures are not cut.
- **Collage**: the location's picture with each boxed person drawn as a grey
  figure the size of their box and each boxed prop's picture scaled into its
  box. MiniMax follows the boxes closely from it. It stands in for picture 1,
  and is saved nowhere.
- **Canvas megapixels**: the size of the nodes that scale a picture to a number
  of megapixels (``ImageScaleToTotalPixels``, and ``ResizeImageMaskNode`` set to
  "scale total pixels") and whose IMAGE a ``GetImageSize`` reads, which is how a
  workflow sizes its canvas.

Pure over the API-format graph: no server, no I/O. The sizes it needs are read
by the caller (``shown_size`` turns a stored size into the shape it is shown at).
"""

from __future__ import annotations

import copy
from typing import Literal

from pixlstash.services.workflow_fan_out import (
    IMAGE_OUTPUT,
    FanOutError,
    unused_id,
)
from pixlstash.utils.image_processing.orientation import opens_upright

CanvasAspect = Literal["1:1", "4:3", "3:2", "16:9", "21:9", "3:4", "2:3", "9:16"]
CanvasMegapixels = Literal[1, 2, 4, 8, 16]

ASPECTS: dict[str, tuple[int, int]] = {
    "1:1": (1, 1),
    "4:3": (4, 3),
    "3:2": (3, 2),
    "16:9": (16, 9),
    "21:9": (21, 9),
    "3:4": (3, 4),
    "2:3": (2, 3),
    "9:16": (9, 16),
}

# The input that holds the megapixels, by the class that scales to them.
# ResizeImageMaskNode has it only while it is set to "scale total pixels".
_MEGAPIXELS_KEYS = {
    "ImageScaleToTotalPixels": "megapixels",
    "ResizeImageMaskNode": "resize_type.megapixels",
}
_GET_SIZE = "GetImageSize"


def shown_size(
    width: int | None,
    height: int | None,
    orientation: int | None,
    image_format: str | None,
):
    """The ``(width, height)`` a picture is shown at, or ``None`` if unknown.

    The stored size is the file's raw bitmap, except a TIFF's, which is already
    as shown (``opens_upright``); an EXIF orientation of 5-8 turns the raw
    bitmap a quarter, and ComfyUI's loaders apply that before anything is
    cropped.
    """
    if not width or not height:
        return None
    if orientation in (5, 6, 7, 8) and not opens_upright(image_format):
        return height, width
    return width, height


def aspect_crop(size: tuple[int, int], aspect: str) -> tuple[int, int, int, int]:
    """``(width, height, x, y)`` of the largest centre crop of *size* at *aspect*.

    Only ever trims: a picture already at the aspect comes back whole.
    """
    ratio_w, ratio_h = ASPECTS[aspect]
    width, height = size
    if width * ratio_h > height * ratio_w:
        crop_w, crop_h = max(1, round(height * ratio_w / ratio_h)), height
    else:
        crop_w, crop_h = width, max(1, round(width * ratio_h / ratio_w))
    return crop_w, crop_h, (width - crop_w) // 2, (height - crop_h) // 2


def insert_crop(
    graph: dict, loader_id: str, box: tuple[int, int, int, int], crop_id: str
) -> None:
    """Read *loader_id*'s IMAGE through an ``ImageCrop`` named *crop_id*.

    Every node that reads that loader's IMAGE (output 0) reads the crop instead.
    Mask links and the crop's own input are left as they are.
    """
    width, height, x, y = box
    graph[crop_id] = {
        "inputs": {
            "image": [loader_id, IMAGE_OUTPUT],
            "width": width,
            "height": height,
            "x": x,
            "y": y,
        },
        "class_type": "ImageCrop",
        "_meta": {"title": "Canvas crop"},
    }
    read_instead(graph, loader_id, crop_id, skip={crop_id})


def read_instead(graph: dict, source_id: str, new_id: str, skip: set[str]) -> None:
    """Every node not in *skip* that reads *source_id*'s IMAGE (output 0) reads
    *new_id*'s instead; mask links are left as they are."""
    for node_id, node in graph.items():
        if node_id in skip or not isinstance(node, dict):
            continue
        for key, value in (node.get("inputs") or {}).items():
            if (
                isinstance(value, list)
                and len(value) == 2
                and str(value[0]) == str(source_id)
                and value[1] == IMAGE_OUTPUT
            ):
                node["inputs"][key] = [new_id, IMAGE_OUTPUT]


# The shortest side a collage cut-out is pasted at, as a share of the frame's
# width. A wine glass boxed at 127 x 112 px of a 2560 px frame drifted out of
# its box at 4.4%; MiniMax reads a cut-out that small as noise. 8% drew small
# props too big, so 6%, just above where it drifted. ponytail: one share
# for every item, read off one scene; a per-kind minimum if props need more.
MIN_CUT_OUT = 0.06


def cut_out_box(
    box: tuple[float, float, float, float] | list[float], size: tuple[int, int]
) -> tuple[int, int, int, int]:
    """``(x, y, w, h)`` in pixels of *box* (fractions of *size*) as pasted.

    A box whose shorter side is under :data:`MIN_CUT_OUT` of the frame's width
    grows around its centre, keeping its shape, until it is not, or until one
    side reaches the frame's edge; it stays in the frame. Only the collage
    grows: the prompt keeps the box as drawn.
    """
    width, height = size
    x, y, w, h = (float(v) for v in box)
    cw, ch = max(1.0, w * width), max(1.0, h * height)
    grow = max(1.0, MIN_CUT_OUT * width / min(cw, ch))
    # Capped by the frame along both sides at once, so the shape holds.
    grow = min(grow, width / cw, height / ch)
    cw, ch = cw * grow, ch * grow
    cx, cy = (x + w / 2) * width, (y + h / 2) * height
    left = min(max(0.0, cx - cw / 2), width - cw)
    top = min(max(0.0, cy - ch / 2), height - ch)
    return round(left), round(top), max(1, round(cw)), max(1, round(ch))


# A person in a collage: a plain grey figure filling their box, head at the top
# and feet at the bottom, as (x0, y0, x1, y1) shares of the box. A reference
# photo cut to the box put a portrait's head where the whole person should
# be, and the model drew them that much larger (#2833 follow-up). The head is
# about an eighth of a standing person's height.
FIGURE_GREY = 0x808080
_FIGURE = (
    (0.4, 0.0, 0.6, 0.13),  # head
    (0.12, 0.14, 0.88, 0.52),  # shoulders, arms and body
    (0.27, 0.5, 0.48, 1.0),  # legs
    (0.52, 0.5, 0.73, 1.0),
)


def figure_pieces(w: int, h: int) -> list[tuple[int, int, int, int]]:
    """The figure's pieces in a ``w`` x ``h`` box as ``(x, y, width, height)``
    pixels: standing in a box taller than wide, else lying, head to the left."""
    lying = w > h
    tall, wide = (w, h) if lying else (h, w)
    pieces = []
    for x0, y0, x1, y1 in _FIGURE:
        px, py = round(x0 * wide), round(y0 * tall)
        pw = max(1, round(x1 * wide) - px)
        ph = max(1, round(y1 * tall) - py)
        # Lying: the standing figure turned a quarter, its head to the left.
        pieces.append((py, px, ph, pw) if lying else (px, py, pw, ph))
    return pieces


def _paste_figure(graph: dict, taken: set, k: int, w: int, h: int) -> tuple[str, str]:
    """Wire a grey figure of ``w`` x ``h``: ``(image node, mask node)``."""

    def node(stem: str, class_type: str, inputs: dict) -> str:
        node_id = unused_id(f"{stem}_figure{k}", taken)
        taken.add(node_id)
        graph[node_id] = {"inputs": inputs, "class_type": class_type}
        return node_id

    mask = node("mask", "SolidMask", {"value": 0.0, "width": w, "height": h})
    for i, (px, py, pw, ph) in enumerate(figure_pieces(w, h)):
        piece = node(
            f"piece{i}", "SolidMask", {"value": 1.0, "width": pw, "height": ph}
        )
        mask = node(
            f"shape{i}",
            "MaskComposite",
            {
                "destination": [mask, 0],
                "source": [piece, 0],
                "x": px,
                "y": py,
                "operation": "add",
            },
        )
    grey = node(
        "grey",
        "EmptyImage",
        {"width": w, "height": h, "batch_size": 1, "color": FIGURE_GREY},
    )
    return grey, mask


def build_collage(
    graph: dict,
    *,
    base: tuple[str, int],
    loader_id: str,
    target: dict,
    pictures: list[tuple[int | None, list[float]]],
    size: tuple[int, int],
    collage_id: str,
) -> list[tuple[int, dict]]:
    """Paste each picture into its box over *base*; the last paste is *collage_id*.

    *pictures* is ``(picture_id, [x, y, w, h])`` in paste order, the boxes as
    fractions of *size* (the frame the collage is made at). Each picture is a
    clone of *loader_id* (its feed *target* retargeted to the clone), scaled to
    the box's pixel size with a centre crop, and pasted at the box's corner;
    a box too small to read is pasted larger (:func:`cut_out_box`). A
    ``picture_id`` of ``None`` is a person: a grey figure filling exactly
    their box (:func:`figure_pieces`), never grown, since its size is the
    person's.

    Returns ``(picture_id, feed target)`` for each clone: the caller feeds them
    as it feeds fan-out clones. *collage_id* must not be in *graph* yet.

    Raises:
        FanOutError: the target does not end in an input field of *loader_id*.
    """
    if collage_id in graph:
        raise ValueError(f"The collage id {collage_id} is already a node of the graph.")
    path = target.get("path") or []
    if len(path) < 3 or path[-3] != loader_id or path[-2] != "inputs":
        raise FanOutError(
            f"Node {loader_id} cannot be cloned: its picture target is not one "
            "of its own inputs."
        )
    width, height = size
    taken = set(graph) | {collage_id}
    previous = base
    fed: list[tuple[int, dict]] = []
    for k, (picture_id, box) in enumerate(pictures, start=1):
        if k == len(pictures):
            paste = collage_id
        else:
            paste = unused_id(f"paste_composition{k}", taken)
            taken.add(paste)
        if picture_id is None:
            bx, by, bw, bh = (float(v) for v in box)
            x, y = round(bx * width), round(by * height)
            w = max(1, min(width - x, round(bw * width)))
            h = max(1, min(height - y, round(bh * height)))
            grey, mask = _paste_figure(graph, taken, k, w, h)
            graph[paste] = {
                "inputs": {
                    "destination": [previous[0], previous[1]],
                    "source": [grey, IMAGE_OUTPUT],
                    "x": x,
                    "y": y,
                    "resize_source": False,
                    "mask": [mask, 0],
                },
                "class_type": "ImageCompositeMasked",
            }
            previous = (paste, IMAGE_OUTPUT)
            continue
        x, y, w, h = cut_out_box(box, size)
        clone = unused_id(f"{loader_id}_composition{k}", taken)
        taken.add(clone)
        graph[clone] = copy.deepcopy(graph[loader_id])
        fed.append(
            (
                picture_id,
                {**target, "path": [*path[:-3], clone, "inputs", path[-1]]},
            )
        )
        scaled = unused_id(f"scale_composition{k}", taken)
        taken.add(scaled)
        graph[scaled] = {
            "inputs": {
                "image": [clone, IMAGE_OUTPUT],
                "upscale_method": "lanczos",
                "width": w,
                "height": h,
                "crop": "center",
            },
            "class_type": "ImageScale",
        }
        graph[paste] = {
            "inputs": {
                "destination": [previous[0], previous[1]],
                "source": [scaled, IMAGE_OUTPUT],
                "x": x,
                "y": y,
                "resize_source": False,
            },
            "class_type": "ImageCompositeMasked",
        }
        previous = (paste, IMAGE_OUTPUT)
    return fed


def _canvas_scales(graph: dict) -> dict[str, str]:
    """The nodes that scale to megapixels and whose IMAGE (output 0) a
    GetImageSize reads, each with the name of its megapixels input."""
    found: dict[str, str] = {}
    for node in graph.values():
        if not isinstance(node, dict) or node.get("class_type") != _GET_SIZE:
            continue
        for value in (node.get("inputs") or {}).values():
            if not (isinstance(value, list) and len(value) == 2):
                continue
            source = str(value[0])
            source_node = graph.get(source)
            if value[1] != IMAGE_OUTPUT or not isinstance(source_node, dict):
                continue
            key = _MEGAPIXELS_KEYS.get(source_node.get("class_type"))
            if key is not None and key in (source_node.get("inputs") or {}):
                found[source] = key
    return found


def canvas_megapixels(graph: dict) -> float | None:
    """The workflow's own canvas size: the first canvas node's megapixels, or None."""
    for node_id, key in _canvas_scales(graph).items():
        value = graph[node_id]["inputs"][key]
        if isinstance(value, (int, float)):
            return float(value)
    return None


def set_canvas_megapixels(graph: dict, megapixels: float) -> None:
    """Set the megapixels of every canvas node in *graph*; a graph with none is unchanged."""
    for node_id, key in _canvas_scales(graph).items():
        graph[node_id]["inputs"][key] = float(megapixels)
