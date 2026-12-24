"""Freckles filled into a marked area of one picture: the neck, chest and arms, which no face map reaches.

The area is a Mark where selection (``services/edit_selection.py``'s document), kept with the picture. Inside it,
freckles land only on skin in the face's colour range (``body_skin``), at the density the person's face freckle
layer has on the face, drawn flat with that layer's sizes, darkness, colours and edges. They come from a fixed pool
per tile of the picture, as many as the Amount slider's top gives, of which the layer's Amount takes the front: so
marking more area, or raising the Amount, adds freckles and never moves the ones already there.
"""

import functools
import json

import cv2
import numpy as np
from scipy.special import ndtri

from . import skin_map as SM
from .colour import keep_colour
from .layers import (
    FRECKLE_LIMITS,
    _depth_at,
    _size_at,
    _stamp_many,
    blur_to_face,
    colour_fields,
    edge_look,
    face_ground,
    face_marks,
    face_skin_lab,
    fields_drop,
    freckle_dials,
    freckle_looks,
    paler_depth,
    ranged_rule,
)

# Body freckles per cm² against the layer's program freckles per cm² of the face.
PAINT_DENSITY = 1.0
# Body skin is the face's colour range: lightness inside the face's own (its 1st to 99th percentile), widened by
# BODY_SHADE_MARGIN of that span below for skin in more shade than the face and BODY_LIGHT_MARGIN above (backlit
# fabric and fuzz are lighter than any skin the face shows), and at each lightness the hue the face has there (a
# and b fitted on lightness), within BODY_HUE_D2 (a chi-square of 2 degrees of freedom).
BODY_SHADE_MARGIN = 0.25
BODY_LIGHT_MARGIN = 0.05
BODY_HUE_D2 = 9.21
# The side, in picture px, of the tiles the freckle pool is drawn per.
POOL_TILE = 256
# Mixed into the pool's seed, so the body's freckles are not the face's.
POOL_SEED = 4057


def body_skin(img, face, r):
    """0 to 1: where a body freckle may land. Pixels in the face skin's colour range (BODY_SHADE_MARGIN,
    BODY_LIGHT_MARGIN, BODY_HUE_D2), opened and feathered, anywhere on the picture: clothes, hair and background are other colours."""
    p = r["picture_skin"]
    lab = cv2.cvtColor(img, cv2.COLOR_BGR2LAB).astype(np.float32)
    face_lab = face_skin_lab(lab, face, p).astype(np.float64)
    lo, hi = np.percentile(face_lab[:, 0], [1, 99])
    lo, hi = lo - BODY_SHADE_MARGIN * (hi - lo), hi + BODY_LIGHT_MARGIN * (hi - lo)
    X = np.column_stack([np.ones(len(face_lab)), face_lab[:, 0]])
    coef, *_ = np.linalg.lstsq(X, face_lab[:, 1:], rcond=None)
    res = face_lab[:, 1:] - X @ coef
    inv = np.linalg.inv(np.cov(res.T) + np.eye(2) * p["ridge"])
    L = lab[..., 0]
    d = lab[..., 1:] - (coef[0] + L[..., None] * coef[1])
    d2 = np.einsum("...i,ij,...j->...", d, inv, d)
    cand = ((d2 < BODY_HUE_D2) & (L >= lo) & (L <= hi)).astype(np.uint8)
    cand = cv2.morphologyEx(
        cand, cv2.MORPH_OPEN, np.ones((p["open"], p["open"]), np.uint8)
    )
    s = max(p["feather"] * face.width, 1.0)
    soft = cv2.GaussianBlur(cand.astype(np.float32), (0, 0), s)
    return np.clip(2 * soft - 1, 0, 1).astype(np.float32)


@functools.lru_cache(maxsize=16)
def _face_density(amount, seed, thin_seed, rule_key):
    """The layer's program freckles per cm² of the face's skin."""
    r, dials = json.loads(rule_key)
    n = len(face_marks(amount, seed, thin_seed, r, dials))
    return n / float(SM.area()[face_ground()].sum())


def fill_marks(layer, face, area):
    """Picture-space freckles (x, y, d250_mm, aspect, angle, depth) for area (0 to 1 per pixel: the selection on
    the body's skin), from the per-tile pool."""
    r = ranged_rule(layer)
    dials = freckle_dials(layer)
    s = r["scatter"]
    seeds = layer["seeds"]
    key = json.dumps([r, dials], sort_keys=True)
    amount_top = FRECKLE_LIMITS["amount"][1]
    top = _face_density(amount_top, seeds["face"], seeds["face_thin"], key)
    here = _face_density(dials["amount"], seeds["face"], seeds["face_thin"], key)
    if top <= 0 or here <= 0:
        return np.zeros((0, 6))
    px_per_mm = face.width / r["marks"]["face_mm"]
    per_tile = PAINT_DENSITY * top * POOL_TILE**2 / (px_per_mm**2 * 100.0)
    share = min(here / top, 1.0)
    H, W = area.shape
    lo, hi = s["d250"]
    rows = []
    for ty in range(0, H, POOL_TILE):
        for tx in range(0, W, POOL_TILE):
            if not area[ty : ty + POOL_TILE, tx : tx + POOL_TILE].any():
                continue
            rng = np.random.default_rng(
                [POOL_SEED, seeds["face"], ty // POOL_TILE, tx // POOL_TILE]
            )
            pool = rng.poisson(per_tile)
            u = rng.random((pool, 7))[: int(round(pool * share))]
            px, py = tx + u[:, 0] * POOL_TILE, ty + u[:, 1] * POOL_TILE
            xi, yi = px.astype(int), py.astype(int)
            inside = (xi < W) & (yi < H)
            keep = np.zeros(len(u), bool)
            keep[inside] = u[inside, 6] < area[yi[inside], xi[inside]]
            if not keep.any():
                continue
            u, px, py = u[keep], px[keep], py[keep]
            asp = np.clip(
                np.exp(s["elong_sd"] * ndtri(0.5 + 0.5 * u[:, 3])), 1.0, s["elong_max"]
            )
            rows.append(
                np.column_stack(
                    [px, py, _size_at(u[:, 2], lo, hi, r), asp, np.pi * u[:, 4], _depth_at(u[:, 5], s["depth"], r)]
                )
            )  # fmt: skip
    marks = np.vstack(rows) if rows else np.zeros((0, 6))
    return paler_depth(marks, dials["paler"], r)


def draw_filled(out, img, face, layer, marked, strength, s_face, tone=1.0, grey=False):
    """out with freckles filled into the marked skin. img: the picture as it was (BGR), for the skin's colour.
    marked: (H, W) 0 to 1, the selection's mask. s_face: the face's blur, which the freckles are blurred to as the
    face's are. tone: draw_freckles', so the body's freckles take the face's colour. grey: the picture has no colour
    of its own (apply.picture_grey), so the freckles change its lightness only. Returns (picture, freckles drawn)."""
    if not marked.any():
        return out, 0
    r = ranged_rule(layer)
    m = r["marks"]
    dials = freckle_dials(layer)
    marks = fill_marks(layer, face, marked * body_skin(img, face, r))
    if not len(marks):
        return out, 0
    px_per_mm = face.width / m["face_mm"]
    rad = marks[:, 2] * px_per_mm / 2
    c, s = np.cos(marks[:, 4]), np.sin(marks[:, 4])
    R = np.stack([np.stack([c, -s], -1), np.stack([s, c], -1)], 1)
    Dg = np.zeros_like(R)
    Dg[:, 0, 0], Dg[:, 1, 1] = marks[:, 3], 1 / marks[:, 3]
    S = (rad**2)[:, None, None] * (R @ Dg @ np.swapaxes(R, 1, 2))
    colours = tuple(layer.get("colours") or (dials["colour"], dials["colour"]))
    F = colour_fields(img.shape, dials["colour"])
    looks = freckle_looks(
        np.random.default_rng([POOL_SEED, layer["seeds"]["face"]]),
        len(marks),
        0.0,
        colours,
    )
    D = np.zeros(img.shape[:2], np.float32)
    n = _stamp_many(
        D,
        marks[:, 0],
        marks[:, 1],
        S,
        marks[:, 5] * strength,
        m,
        looks,
        F,
        edge_look(dials["edges"]),
    )
    extra = float(np.sqrt(max(s_face**2 - m["psf_px"] ** 2, 0.0)))
    if extra > r["extra_blur_min"]:
        D = blur_to_face(D, F, extra)
    filled = fields_drop(out, D, r, m["exponent"], F, tone)
    return (keep_colour(out, filled) if grey else filled), n
