"""Applying a person's skin-detail layers to a picture.

A *layer* holds what is drawn (a freckle map with its amount and nose dials, a list of moles, a list of
blemishes) and the drawing rule it was saved with. A *stack* is the layers to draw, each with the strength a
set gives it. Every layer is drawn alone on the untouched picture and the results are combined in linear
light: per layer l_k = log(lin(out_k)) - log(lin(img)), then

    l = (1 - c) * sum(l_freckles) + sum(l_moles) + sum(l_blemishes),   c = min(1, sum of mole/blemish covers)

so a mole or blemish replaces the freckles under it, and the sum does not depend on the order of the
layers. A layer left out of the stack changes no pixel it never drew on.

Applying is deterministic: the same layers, strengths, picture and landmarks give the same bytes.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
from dataclasses import dataclass, field

import cv2
import numpy as np

from . import geometry as G
from .colour import EPS, NoEdgesError, edge_sigma, lin64, log_ratio, srgb
from .layers import (
    BLEMISH_KINDS,
    FRECKLE_LIMITS,
    KINDS,
    MAX_BLEMISHES,
    MAX_MOLES,
    RULES,
    STRENGTH_LIMITS,
    draw_blemishes,
    draw_freckles,
    default_rule,
    draw_moles,
    freckle_dials,
)

logger = logging.getLogger(__name__)

LAYER_SCHEMA = 1


@dataclass
class StackEntry:
    """One layer to draw and the strength to draw it at. maps: the freckle layer's arrays (see load_maps)."""

    layer: dict
    strength: float
    maps: dict | None = None


@dataclass
class FaceLandmarks:
    """InsightFace's points for one face, in picture px. ref: the caller's id for it (a face row id)."""

    lm68: np.ndarray
    lm106: np.ndarray
    ref: object = None
    bbox: list | None = None


@dataclass
class ApplyReport:
    drawn: list = field(default_factory=list)  # per face drawn: {ref, records}
    skipped: list = field(
        default_factory=list
    )  # per face left as it was: {ref, bbox, reason}


# ---- checking a layer and a strength ---------------------------------------------------------------------------


def _number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def check_strength(kind, strength):
    """Raise ValueError unless strength is inside the kind's approved range."""
    lo, hi, _ = STRENGTH_LIMITS[kind]
    if not _number(strength) or not lo <= strength <= hi:
        raise ValueError(f"{kind} strength {strength!r} outside {lo}..{hi}")


def default_strength(kind):
    return STRENGTH_LIMITS[kind][2]


def _seed(v):
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def _shaped_like(value, default):
    """True when value has default's structure: the same keys and list lengths, and a number (or a
    string) wherever default has one."""
    if isinstance(default, dict):
        return (
            isinstance(value, dict)
            and set(value) == set(default)
            and all(_shaped_like(value[k], default[k]) for k in default)
        )
    if isinstance(default, (list, tuple)):
        return (
            isinstance(value, (list, tuple))
            and len(value) == len(default)
            and all(_shaped_like(v, d) for v, d in zip(value, default))
        )
    if isinstance(default, str):
        return isinstance(value, str)
    return _number(value)


def _check_place(rec, what):
    for k in ("u", "v", "d_mm"):
        if not _number(rec.get(k)):
            raise ValueError(f"{what}: {k} must be a number")
    if not (0 <= rec["u"] < G.MAP and 0 <= rec["v"] < G.MAP):
        raise ValueError(f"{what}: ({rec['u']}, {rec['v']}) is off the face map")
    if not 0 < rec["d_mm"] <= 20:
        raise ValueError(f"{what}: d_mm {rec['d_mm']} outside (0, 20]")


def check_layer(layer):
    """Raise ValueError unless the layer is complete and every dial is inside its approved range."""
    kind = layer.get("kind")
    if kind not in KINDS:
        raise ValueError(f"unknown layer kind {kind!r}")
    if layer.get("schema") != LAYER_SCHEMA:
        raise ValueError(f"layer schema {layer.get('schema')!r} is not {LAYER_SCHEMA}")
    rule = layer.get("draw")
    shape = RULES[kind]
    if kind == "freckles" and isinstance(rule, dict) and "dials" not in rule:
        # Saved before the size, uneven and colour dials: those draw at FRECKLE_LEGACY with today's numbers.
        shape = {k: v for k, v in shape.items() if k != "dials"}
    if not _shaped_like(rule, shape):
        raise ValueError(
            f"{kind} layer's drawing rule is not shaped like the one this version draws with"
        )
    if kind == "freckles":
        dials = freckle_dials(layer)
        for k, (lo, hi, _) in FRECKLE_LIMITS.items():
            v = dials[k]
            if not _number(v) or not lo <= v <= hi:
                raise ValueError(f"freckles.{k} = {v!r} outside {lo}..{hi}")
        seeds = layer.get("seeds") or {}
        for k in ("nose", "face", "face_thin", "map_thin"):
            if not _seed(seeds.get(k)):
                raise ValueError(
                    f"freckles.seeds.{k} must be a whole number, 0 or more"
                )
        m = layer.get("map") or {}
        if not isinstance(m.get("sha256"), str) or not _number(
            m.get("master_blur_map_px")
        ):
            raise ValueError("freckles.map needs its sha256 and master_blur_map_px")
    elif kind == "moles":
        moles = layer.get("moles")
        if not isinstance(moles, list) or len(moles) > MAX_MOLES:
            raise ValueError(f"a mole layer holds a list of at most {MAX_MOLES} moles")
        if not all(isinstance(m, dict) for m in moles):
            raise ValueError("each mole is a record")
        ids = [m.get("id") for m in moles]
        if len(set(ids)) != len(ids) or not all(isinstance(i, str) and i for i in ids):
            raise ValueError("each mole needs its own non-empty id")
        for m in moles:
            _check_place(m, f"mole {m.get('id')}")
    else:
        recs = layer.get("blemishes")
        if not isinstance(recs, list) or len(recs) > MAX_BLEMISHES:
            raise ValueError(
                f"a blemish layer holds a list of at most {MAX_BLEMISHES} blemishes"
            )
        if not all(isinstance(b, dict) for b in recs):
            raise ValueError("each blemish is a record")
        ids = [b.get("id") for b in recs]
        if len(set(ids)) != len(ids) or not all(isinstance(i, str) and i for i in ids):
            raise ValueError("each blemish needs its own non-empty id")
        for b in recs:
            if b.get("kind") not in rule["kinds"]:
                raise ValueError(
                    f"blemish kind {b.get('kind')!r} is not one this layer draws"
                )
            if not _seed(b.get("seed")):
                raise ValueError("each blemish needs a whole-number seed, 0 or more")
            _check_place(b, f"blemish {b.get('id')}")


# ---- the freckle map file --------------------------------------------------------------------------------------


def file_sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def save_maps(path, lab, ext):
    """Write a freckle layer's map file (float16 CIELAB difference, 1024² and grown 1664²) and its sha256."""
    with open(path, "wb") as fh:
        np.savez_compressed(
            fh, lab=np.asarray(lab, np.float16), ext=np.asarray(ext, np.float16)
        )
    return file_sha256(path)


def load_maps(path, sha256):
    """A freckle layer's arrays, refusing a file that is not the one the layer was saved with."""
    got = file_sha256(path)
    if got != sha256:
        raise ValueError(
            f"freckle map {path} changed on disk (sha256 {got}, layer has {sha256})"
        )
    with np.load(path) as z:
        lab, ext = z["lab"].astype(np.float32), z["ext"].astype(np.float32)
    if lab.shape != (G.MAP, G.MAP, 3) or ext.shape != (G.EXT_N, G.EXT_N, 3):
        raise ValueError(f"freckle map {path} has shapes {lab.shape} / {ext.shape}")
    return {"lab": lab, "ext": ext}


# ---- drawing and combining -------------------------------------------------------------------------------------


def compose(img, drawn):
    """The picture with drawn layers combined. drawn: list of (kind, out, cover or None)."""
    if not drawn:
        return img
    order = {k: i for i, k in enumerate(KINDS)}
    drawn = sorted(
        drawn, key=lambda d: order[d[0]]
    )  # stable: same-kind layers keep their order
    c = np.zeros(img.shape[:2], np.float64)
    for kind, _, cover in drawn:
        if kind != "freckles":
            c = c + cover
    c = np.minimum(c, 1.0)
    total = np.zeros(img.shape, np.float64)
    for kind, out, _ in drawn:
        lr = log_ratio(img, out)
        total = total + (lr * (1.0 - c)[..., None] if kind == "freckles" else lr)
    return srgb((lin64(img) + EPS) * np.exp(total) - EPS)


def draw_face(img, face, stack):
    """Every layer of the stack drawn alone on one face, then combined. Returns (picture, records)."""
    blur = {}  # (rounded region, rule) -> the face's measured blur

    def face_blur(rounded, rule):
        key = (rounded, json.dumps(rule, sort_keys=True))
        if key not in blur:
            region = (G.face_region_rounded if rounded else G.face_region)(
                face, img.shape
            )
            blur[key] = edge_sigma(img, region, rule)[0]
        return blur[key]

    drawn, records = [], []
    for entry in stack:
        layer, strength = entry.layer, entry.strength
        kind = layer["kind"]
        if kind == "freckles":
            s_face = face_blur(False, layer["draw"]["face_blur"])
            out, rec = draw_freckles(img, face, layer, entry.maps, strength, s_face)
            cover = None
        else:
            s_face = face_blur(True, layer["draw"]["face_blur"])
            draw = draw_moles if kind == "moles" else draw_blemishes
            out, cover, rec = draw(img, face, layer, strength, s_face)
        drawn.append((kind, out, cover))
        records.append(dict(kind=kind, **rec))
    return compose(img, drawn), records


def apply(img, faces, stack, face_shape=None):
    """The picture with the stack drawn on each face.

    Args:
        img: BGR uint8 picture.
        faces: FaceLandmarks of the faces to draw on (the person's faces only).
        stack: StackEntry list; the order does not change the result.
        face_shape: optional own face shape for the fit (None: the average face).

    Returns:
        (picture, ApplyReport). A face that cannot be fitted or measured is left as it was, logged, and
        listed in the report's ``skipped``.

    Raises:
        ValueError: a layer or strength outside what was approved, or a freckle layer without its maps.
    """
    for entry in stack:
        check_layer(entry.layer)
        check_strength(entry.layer["kind"], entry.strength)
        if entry.layer["kind"] == "freckles" and entry.maps is None:
            raise ValueError("a freckle layer needs its maps (load_maps)")
    report = ApplyReport()
    out = img
    if not stack:
        return out, report
    for f in faces:
        try:
            face = G.fit_face(f.lm68, f.lm106, face_shape)
            out, records = draw_face(out, face, stack)
        except (NoEdgesError, ValueError, np.linalg.LinAlgError, cv2.error) as exc:
            logger.warning(
                "Skin detail: face %s (bbox %s) left as it was: %s", f.ref, f.bbox, exc
            )
            report.skipped.append(dict(ref=f.ref, bbox=f.bbox, reason=str(exc)))
            continue
        report.drawn.append(dict(ref=f.ref, records=records))
    return out, report


def new_layer(kind, **fields):
    """A layer dict of the current schema with today's drawing rule."""
    layer = dict(kind=kind, schema=LAYER_SCHEMA, draw=default_rule(kind), **fields)
    check_layer(layer)
    return layer


__all__ = [
    "ApplyReport",
    "BLEMISH_KINDS",
    "FaceLandmarks",
    "StackEntry",
    "apply",
    "check_layer",
    "check_strength",
    "compose",
    "default_strength",
    "draw_face",
    "load_maps",
    "new_layer",
    "save_maps",
]
