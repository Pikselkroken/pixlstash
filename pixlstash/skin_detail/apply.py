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

import functools
import hashlib
import json
import logging
import math
import threading
from collections import OrderedDict
from dataclasses import dataclass, field

import cv2
import numpy as np

from . import geometry as G
from .colour import (
    EPS,
    GREY_SPREAD,
    GREY_TINT,
    HairFinderError,
    NoEdgesError,
    NoSkinLightError,
    edge_sigma,
    keep_colour,
    lin64,
    srgb,
    tint_spread,
)
from .layers import (
    BLEMISH_KINDS,
    BLEMISH_LIMITS,
    FRECKLE_LIMITS,
    FRECKLE_RANGES,
    KINDS,
    MAX_BLEMISHES,
    MAX_MOLES,
    RULES,
    STRENGTH_LIMITS,
    draw_blemishes,
    draw_freckles,
    face_tone,
    default_rule,
    hairline_row,
    keep_on_skin,
    fade_in_nostrils,
    fade_on_brow_hair,
    NOT_SKIN_CLASSES,
    draw_moles,
    freckle_dials,
    light_angle,
    tone_colour,
)

logger = logging.getLogger(__name__)

LAYER_SCHEMA = 1

# A face is drawn on a crop of the picture: the grown mesh's box plus this share of the face's width, and CROP_PAD
# px, on every side. Everything a layer draws lands inside the grown mesh; the margin holds the widest blur the
# drawing reads around it (the light's, width / 40 at 4 sigma) and the window of a mark at the mesh's edge (a
# window that runs off the picture drops its mark, so it must not run off the crop where it would not have run
# off the picture; test_the_crop_margin_holds_the_largest_marks_window checks the largest one fits).
CROP_MARGIN = 0.25
CROP_PAD = 16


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
    if kind == "freckles" and isinstance(rule, dict):
        # Saved before the size, uneven and colour dials (they draw at FRECKLE_LEGACY with today's numbers), or
        # before the centre rule or the hairline fade (drawn as it was then).
        late = {"dials", "centre", "hairline", "measured", "haze", "bunch", "depth_top", "tone"} - set(rule)  # fmt: skip
        shape = {k: v for k, v in shape.items() if k not in late}
    if kind == "blemishes" and isinstance(rule, dict) and "light" not in rule:
        # Saved before the light rule: drawn as it was then.
        shape = {k: v for k, v in shape.items() if k != "light"}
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
        for k, (lo, hi, _) in FRECKLE_RANGES.items():
            v = layer.get(k)
            if v is None:
                continue
            if not (
                isinstance(v, (list, tuple))
                and len(v) == 2
                and all(_number(x) for x in v)
                and lo <= v[0] <= v[1] <= hi
            ):
                raise ValueError(
                    f"freckles.{k} = {v!r} must be two numbers, low end first, within {lo}..{hi}"
                )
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
        lo, hi, default = BLEMISH_LIMITS["size_scale"]
        scale = layer.get("size_scale", default)
        if not _number(scale) or not lo <= scale <= hi:
            raise ValueError(f"blemishes.size_scale = {scale!r} outside {lo}..{hi}")
        angle = light_angle(layer)
        lo, hi, _ = BLEMISH_LIMITS["light_angle"]
        if angle is not None and not lo <= angle <= hi:
            raise ValueError(f"blemishes.light_angle = {angle!r} outside {lo}..{hi}")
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


# lin64 of each 8-bit value, and its log: compose looks them up per pixel, the same numbers it would compute.
_LIN = lin64(np.arange(256))
_LOG_LIN = np.log(_LIN + EPS)


def compose(img, drawn):
    """The picture with drawn layers combined. drawn: list of (kind, out, cover or None).

    Only the box around the pixels some layer changed is combined: elsewhere every log ratio is 0 and the
    linear-light round trip gives back every 8-bit value exactly, so those pixels are copied as they are."""
    if not drawn:
        return img
    order = {k: i for i, k in enumerate(KINDS)}
    drawn = sorted(
        drawn, key=lambda d: order[d[0]]
    )  # stable: same-kind layers keep their order
    changed = np.zeros(img.shape[:2], bool)
    for _, out, _ in drawn:
        changed |= (out != img).any(-1)
    result = np.array(img, copy=True)
    ys, xs = np.nonzero(changed)
    if not len(ys):
        return result
    box = (slice(ys.min(), ys.max() + 1), slice(xs.min(), xs.max() + 1))
    im = img[box]
    c = np.zeros(im.shape[:2], np.float64)
    for kind, _, cover in drawn:
        if kind != "freckles":
            c = c + cover[box]
    c = np.minimum(c, 1.0)
    total = np.zeros(im.shape, np.float64)
    base = _LOG_LIN[im]  # log_ratio's second term, the same for every layer
    for kind, out, _ in drawn:
        lr = _LOG_LIN[out[box]] - base
        total = total + (lr * (1.0 - c)[..., None] if kind == "freckles" else lr)
    result[box] = srgb((_LIN[im] + EPS) * np.exp(total) - EPS)
    return result


class ArrayCache:
    """A thread-safe least-recently-used cache of tuples holding arrays, bounded by the arrays' bytes.

    draw_face keeps each layer's drawing in one, so that a preview redraws only the layers that changed. Its keys
    are made from the content drawn on (the picture and the fitted face) and the layer's full dict and
    strength, so an entry can never answer for a different picture, face or setting. A value larger than
    ``max_bytes`` is not kept.
    """

    def __init__(self, max_bytes):
        self.max_bytes = max_bytes
        self._entries = OrderedDict()
        self._bytes = 0
        self._lock = threading.Lock()

    def get(self, key):
        with self._lock:
            hit = self._entries.get(key)
            if hit is not None:
                self._entries.move_to_end(key)
            return None if hit is None else hit[0]

    def put(self, key, value):
        size = sum(a.nbytes for a in value if isinstance(a, np.ndarray))
        if size > self.max_bytes:
            return
        with self._lock:
            old = self._entries.pop(key, None)
            if old is not None:
                self._bytes -= old[1]
            self._entries[key] = (value, size)
            self._bytes += size
            while self._bytes > self.max_bytes:
                _, (_, freed) = self._entries.popitem(last=False)
                self._bytes -= freed

    def clear(self):
        with self._lock:
            self._entries.clear()
            self._bytes = 0


def _picture_key(img):
    """A digest of a picture's pixels."""
    h = hashlib.blake2b(digest_size=16)
    h.update(repr(img.shape).encode())
    h.update(np.ascontiguousarray(img).data)
    return h.hexdigest()


def _content_key(img, face, picture=None):
    """A digest of the pixels drawn on and of everything the drawing reads of the fitted face. picture: img's
    _picture_key, when the caller has it."""
    h = hashlib.blake2b(digest_size=16)
    h.update((picture or _picture_key(img)).encode())
    for a in (face.pts, face.z, face.X):
        h.update(np.ascontiguousarray(a, np.float64).data)
    h.update(repr((face.width, face.yaw, face.px_per_mm)).encode())
    return h.hexdigest()


def face_blur(img, face, rule):
    """The face's blur (edge_sigma) in its region of img, as a freckle layer is drawn with it."""
    return _measurer(img, face)(False, rule)


def freckle_tone(img, face, rule, cache=None, picture=None):
    """The share of their colour a freckle layer's freckles gain on this face (layers.tone_colour), from its skin on
    img: the picture as it was before anything was drawn on it. With a cache it is made once for a picture, face and
    rule, and every later draw of any layer, at any setting, reads it. picture: img's _picture_key, when the caller has
    it. 1 for a rule without a tone entry."""
    if "tone" not in rule:
        return 1.0
    key = None
    if cache is not None:
        key = ("tone", _content_key(img, face, picture), json.dumps([rule["tone"], rule["picture_skin"]], sort_keys=True))  # fmt: skip
        hit = cache.get(key)
        if hit is not None:
            return hit[0]
    box = _crop_box(face, img.shape)
    if box is None:
        return 1.0
    x0, y0, x1, y1 = box
    part = np.ascontiguousarray(img[y0:y1, x0:x1])
    tone = tone_colour(rule, face_tone(part, _moved(face, x0, y0), rule["picture_skin"]))  # fmt: skip
    if cache is not None:
        cache.put(key, (tone,))
    return tone


def picture_grey(img, face, cache=None, picture=None):
    """Whether the picture has no colour of its own round this face (colour.tint_spread of the crop its layers are
    drawn on is under GREY_SPREAD and GREY_TINT): then the layers change its lightness only. img: the picture as it was before
    anything was drawn on it. With a cache it is measured once for a picture and face. picture: img's _picture_key,
    when the caller has it. The crop, not the whole picture: a coloured logo or border on a black and white photo
    does not count, and a face left grey in a colour picture gets no colour either."""
    key = None
    if cache is not None:
        key = ("grey", _content_key(img, face, picture))
        hit = cache.get(key)
        if hit is not None:
            return hit[0]
    box = _crop_box(face, img.shape)
    if box is None:
        return False
    x0, y0, x1, y1 = box
    spread, tint = tint_spread(img[y0:y1, x0:x1])
    grey = spread < GREY_SPREAD and tint < GREY_TINT
    if grey:
        logger.info(
            "Skin detail: no colour round the face at box %s (colours stray %.2f from a tint of chroma %.2f, under "
            "%.1f and %.1f); its layers change lightness only",
            box,
            spread,
            tint,
            GREY_SPREAD,
            GREY_TINT,
        )
    else:
        logger.debug(
            "Skin detail: colour round the face at box %s (colours stray %.2f from a tint of chroma %.2f)",
            box,
            spread,
            tint,
        )
    if cache is not None:
        cache.put(key, (grey,))
    return grey


def _measurer(img, face):
    """The face's blur (edge_sigma) in its region of img, for a rounded or truncated region and a rule; each
    measured once."""
    blur = {}

    def face_blur(rounded, rule):
        key = (rounded, json.dumps(rule, sort_keys=True))
        if key not in blur:
            region = (G.face_region_rounded if rounded else G.face_region)(
                face, img.shape
            )
            blur[key] = edge_sigma(img, region, rule)[0]
        return blur[key]

    return face_blur


def parse_hair(img, face, classes):
    """(H, W) bool: where the face parser sees one of classes (face_parser.parse_hair)."""
    # Local: torch and the parser's weights load only for a layer that fades to the hairline.
    from . import face_parser

    return face_parser.parse_hair(img, face, classes)


def _hair_measurer(img, face):
    """The parser's hair on img and its hairline row (layers.hairline_row), for a hairline rule; each measured
    once."""
    found = {}

    def hair(rule):
        key = json.dumps(rule, sort_keys=True)
        if key not in found:
            mask = parse_hair(img, face, rule["classes"])
            row = (
                rule["character_row"]
                if "character_row" in rule
                else hairline_row(mask, face, img.shape, rule)
            )
            found[key] = (mask, row)
        return found[key]

    return hair


def draw_face(
    img, face, stack, cache=None, face_blur=None, base=None, hair=None, not_skin=None,
    tone=None, grey=None,
):  # fmt: skip
    """Every layer of the stack drawn alone on one face, then combined. Returns (picture, records).

    cache: an optional ArrayCache. A layer drawn before on the same pixels and face, with the same dict and
    strength, is taken from it instead of drawn again; the result is the same bytes either way.
    face_blur: how the face's blur is measured, (rounded, rule) -> sigma. None measures it on img.
    base: the cache key of everything the drawing reads besides the layer (None: img and face). A caller that
    measures the blur elsewhere names what it read there too.
    hair: how the hair is measured, rule -> (mask on img, hairline row). None measures it on img.
    not_skin: () -> where the face parser sees no skin on img, which freckles are kept off. None parses img,
    once, for the first freckle layer.
    tone: rule -> freckle_tone. None measures it on img.
    grey: () -> picture_grey: when true, the layers change the picture's lightness only. None measures it on img.
    """
    if cache is not None and base is None:
        base = _content_key(img, face)
    if face_blur is None:
        face_blur = _measurer(img, face)
    if hair is None:
        hair = _hair_measurer(img, face)
    if tone is None:
        tone = functools.partial(freckle_tone, img, face, cache=cache)
    if grey is None:
        grey = functools.partial(picture_grey, img, face, cache=cache)
    if not_skin is None:
        parsed = []

        def not_skin():
            if not parsed:
                parsed.append(parse_hair(img, face, NOT_SKIN_CLASSES))
            return parsed[0]

    drawn, records = [], []
    for entry in stack:
        layer, strength = entry.layer, entry.strength
        kind = layer["kind"]
        key = None
        # Read before the drawing is looked up: the colour is part of what was drawn.
        colour = tone(layer["draw"]) if kind == "freckles" else 1.0
        if cache is not None:
            key = (base, json.dumps(layer, sort_keys=True), float(strength), colour)
            hit = cache.get(key)
            if hit is not None:
                out, cover, rec = hit
                drawn.append((kind, out, cover))
                records.append(dict(kind=kind, **rec))
                continue
        if kind == "freckles":
            s_face = face_blur(False, layer["draw"]["face_blur"])
            hl = layer["draw"].get("hairline")
            if hl is not None and "character_hairline" in layer:
                hl = dict(hl, character_row=layer["character_hairline"])
            out, rec = draw_freckles(img, face, layer, entry.maps, strength, s_face,
                                     None if hl is None else hair(hl), colour)  # fmt: skip
            out = keep_on_skin(img, out, not_skin(), face)
            cover = None
        else:
            s_face = face_blur(True, layer["draw"]["face_blur"])
            draw = draw_moles if kind == "moles" else draw_blemishes
            out, cover, rec = draw(img, face, layer, strength, s_face)
        if cache is not None:
            cache.put(key, (out, cover, rec))
        drawn.append((kind, out, cover))
        records.append(dict(kind=kind, **rec))
    out = fade_on_brow_hair(img, compose(img, drawn), face)
    out = fade_in_nostrils(img, out, face)
    if grey():
        out = keep_colour(img, out)
    return out, records


def _crop_box(face, shape):
    """(x0, y0, x1, y1) of the part of the picture a face's layers are drawn on, or None when none of it is in
    the picture."""
    pts = G.ExtFace(face).pts
    m = CROP_MARGIN * face.width + CROP_PAD
    H, W = shape[:2]
    x0 = max(int(math.floor(pts[:, 0].min() - m)), 0)
    y0 = max(int(math.floor(pts[:, 1].min() - m)), 0)
    x1 = min(int(math.ceil(pts[:, 0].max() + m)) + 1, W)
    y1 = min(int(math.ceil(pts[:, 1].max() + m)) + 1, H)
    if x1 <= x0 or y1 <= y0:
        return None
    return x0, y0, x1, y1


def _moved(face, dx, dy):
    """The fitted face in the coordinates of a crop whose top left is (dx, dy). Whole-px shifts are exact."""
    X = face.X.copy()
    X[:, 0] -= dx
    X[:, 1] -= dy
    pts = face.pts[:468] - [dx, dy]
    return G.Face(pts, face.z, face.width, face.yaw, X, face.px_per_mm)


def draw_face_cropped(img, face, stack, cache=None, original=None, pictures=(None, None)):  # fmt: skip
    """draw_face on the part of the picture around the face, pasted back. The pixels outside it are unchanged,
    as draw_face leaves them, and a large picture costs no more than its face does.

    The face's blur is still measured on the whole picture: its edge finder follows a connected edge however far
    it runs, so an edge cut by the crop could change it. So is the hair: the parser reads a square much larger
    than the crop. With a cache, the blur, the hair and each layer's drawing are kept under a digest of the whole
    picture and the face, and the crop's box.

    original: the picture before anything was drawn on it, which the skin's tone is measured on (None: img). Faces
    drawn earlier change img with every setting; the original stays, so the tone is measured once. pictures: the
    _picture_key of img and of original, when the caller has them."""
    if original is None:
        original, pictures = img, (pictures[0], pictures[0])
    tone = functools.partial(freckle_tone, original, face, cache=cache, picture=pictures[1])  # fmt: skip
    grey = functools.partial(picture_grey, original, face, cache=cache, picture=pictures[1])  # fmt: skip
    box = _crop_box(face, img.shape)
    if box is None:
        return draw_face(img, face, stack, cache, tone=tone, grey=grey)
    x0, y0, x1, y1 = box
    measure = _measurer(img, face)
    # The whole picture and the face: a layer's drawing reads the crop and the blur measured on the whole.
    whole = _content_key(img, face, pictures[0]) if cache is not None else None

    def face_blur(rounded, rule):
        if cache is None:
            return measure(rounded, rule)
        key = ("blur", whole, rounded, json.dumps(rule, sort_keys=True))
        hit = cache.get(key)
        if hit is None:
            hit = (measure(rounded, rule),)
            cache.put(key, hit)
        return hit[0]

    measure_hair = _hair_measurer(img, face)

    def hair(rule):
        if cache is None:
            mask, row = measure_hair(rule)
        else:
            key = ("hair", whole, json.dumps(rule, sort_keys=True))
            hit = cache.get(key)
            if hit is None:
                hit = measure_hair(rule)
                cache.put(key, hit)
            mask, row = hit
        return mask[y0:y1, x0:x1], row

    parsed = []

    def not_skin():
        if not parsed:
            key = ("not skin", whole)
            hit = cache.get(key) if cache is not None else None
            if hit is None:
                hit = (parse_hair(img, face, NOT_SKIN_CLASSES),)
                if cache is not None:
                    cache.put(key, hit)
            parsed.append(hit[0][y0:y1, x0:x1])
        return parsed[0]

    part = np.ascontiguousarray(img[y0:y1, x0:x1])
    drawn, records = draw_face(
        part,
        _moved(face, x0, y0),
        stack,
        cache,
        face_blur,
        base=(whole, box),
        hair=hair,
        not_skin=not_skin,
        tone=tone,
        grey=grey,
    )
    out = img.copy()
    out[y0:y1, x0:x1] = drawn
    return out, records


def skip_reason(exc):
    """Why a face was left as it was, in fixed words. The reason is returned to the client, and the error's own text
    can name server files (the parser's path, OpenCV's source), so that text goes to the log only."""
    if isinstance(exc, NoEdgesError):
        return "it shows no edges to measure its blur on."
    if isinstance(exc, NoSkinLightError):
        return "too little of its skin is visible to read the light on it."
    if isinstance(exc, HairFinderError):
        return "the hair finder could not be used. The server log says why."
    return "it could not be measured. The server log says why."


def apply(img, faces, stack, face_shape=None, cache=None, original=None):
    """The picture with the stack drawn on each face.

    Args:
        img: BGR uint8 picture.
        faces: FaceLandmarks of the faces to draw on (the person's faces only).
        stack: StackEntry list; the order does not change the result.
        face_shape: optional own face shape for the fit (None: the average face).
        cache: optional ArrayCache, so a layer drawn before on the same face is not drawn again.
        original: the picture before anyone's layers were drawn on it, when img already has some (None: img). The
            skin's tone is measured on it, so it is measured once however often the layers change.

    Returns:
        (picture, ApplyReport). A face that cannot be fitted or measured is left as it was, logged, and
        listed in the report's ``skipped`` with a fixed reason (``skip_reason``).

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
    if original is None:
        original = img
    pic = _picture_key(original) if cache is not None else None
    for f in faces:
        try:
            face = G.fit_face(f.lm68, f.lm106, face_shape)
            out, records = draw_face_cropped(out, face, stack, cache, original,
                                             (pic if out is original else None, pic))  # fmt: skip
        except (ValueError, np.linalg.LinAlgError, cv2.error) as exc:
            logger.warning(
                "Skin detail: face %s (bbox %s) left as it was: %s", f.ref, f.bbox, exc
            )
            report.skipped.append(dict(ref=f.ref, bbox=f.bbox, reason=skip_reason(exc)))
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
    "ArrayCache",
    "FaceLandmarks",
    "StackEntry",
    "face_blur",
    "picture_grey",
    "apply",
    "check_layer",
    "check_strength",
    "compose",
    "default_strength",
    "draw_face",
    "draw_face_cropped",
    "load_maps",
    "new_layer",
    "save_maps",
    "skip_reason",
]
