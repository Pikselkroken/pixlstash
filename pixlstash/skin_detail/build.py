"""Making a character's freckle map from stored numbers and a seed, and placing seeded blemishes.

``freckle_maps`` runs on the CPU and needs no picture and no image model (research idea 139). Every pixel of the
map comes from the numbers in ``data/skin_detail/freckle_program.json`` and the layer's seed:

1. Dots: Gaussian pigment spots, placed at random by a smooth density (a 12 x 12 placement grid over the face
   map times slow noise). Each dot's blur and darkening come from a joint log-normal, its elongation from a
   log-normal, its angle at random. Faint dots are kept: they are the fine speckle between the freckles.
2. Grain: noise in five octave bands, each with its own strength, varied slowly over the face and by the grid.
3. Colour: dots are brown (0.19 chroma per unit of darkening at 45 deg); grain gets its own colour slopes and a
   little independent colour noise.
4. The same high-pass and soft cap a model-made map had, so the map is zero-mean with the dots' faint light halo.
5. A weight: the skin mask inside the face mesh, and past it a fade to the hairline that skips the features.

Drawing scales the map to the layer's strength (layers.map_scale), as it does every freckle map.

``place_blemishes`` puts blemish records on map skin, away from the face outline, the eyes, lips, nostrils and the
mole circles.
"""

from __future__ import annotations

import json
import os
from functools import lru_cache

import cv2
import numpy as np

from . import geometry as G
from . import skin_map as SM
from .layers import BLEMISH_KINDS, FRECKLE_LIMITS, FRECKLE_RANGES, MAX_BLEMISHES

# ---- the map's constants (they set the stored map's pixels) ----------------------------------------------------

SIGMA = 8.0  # map px, the high-pass scale (idea 26)
LAB_CLIP = 25.0  # soft cap per L*, a* and b* unit
DOT_TINT = (
    -0.19 * np.cos(np.radians(45.0)),
    -0.19 * np.sin(np.radians(45.0)),
)  # (da*, db*) per dL* (idea 85)
EXT_KNOWN = 0.95  # inside the mesh where the skin mask is at least this, the weight is the skin mask
BANDS = (0.7, 1.4, 2.8, 5.6, 11.2)  # grain octaves, map px
PROGRAM_FILE = os.path.join(G.DATA_DIR, "freckle_program.json")

# Blemish placement: where a blemish may sit (zones, round-robin), its size and the clearances.
BLEMISH_ZONES = ("left", "right", "chin", "forehead")
BLEMISH_MM = (1.7, 3.4)  # d_mm range, idea 135's measured sizes
BLEMISH_SEPARATION_MM = 8.0  # between blemishes
FEATURE_CLEAR_MM = 8.0  # from eyes, lips, nostrils
MOLE_CLEAR_MM = 10.0  # from a mole's centre
# Map vertices of eyes, lips and nostrils (MediaPipe's, the same points idea 135 checked).
FEATURE_VERTICES = (33, 133, 263, 362, 159, 386, 61, 291, 13, 14, 98, 327)

_N = G.EXT_N
_PAD = G.PAD


@lru_cache(maxsize=1)
def program():
    """The generator's stored numbers."""
    with open(PROGRAM_FILE, encoding="utf-8") as fh:
        return json.load(fh)


# ---- the padded canvas -----------------------------------------------------------------------------------------


def _pad(x):
    out = np.zeros((_N, _N) + x.shape[2:], np.float32)
    out[_PAD : _PAD + G.MAP, _PAD : _PAD + G.MAP] = x
    return out


def _extension_masks():
    """(extended hull, features, fade) on the padded map (idea 113)."""
    old = np.zeros((_N, _N), np.uint8)
    cv2.fillPoly(old, [(G.UV_PX[G.OVAL] + _PAD).astype(np.int32)], 1)
    ext = np.zeros((_N, _N), np.uint8)
    cv2.fillPoly(
        ext, [G.EXT_UV[468 + (G.EXT_K - 1) * len(G.OVAL) :].astype(np.int32)], 1
    )
    d = cv2.distanceTransform((1 - old).astype(np.uint8), cv2.DIST_L2, 5)
    span = (1 - G.EXT_FADE_START) * G.EXT_REACH * G.MAP_H
    fade = np.clip((G.EXT_REACH * G.MAP_H - d) / span, 0, 1).astype(np.float32)
    feat = np.zeros((_N, _N), np.uint8)
    for k, loop in SM.LOOPS.items():
        f = np.zeros_like(feat)
        cv2.fillPoly(f, [(G.UV_PX[loop] + _PAD).astype(np.int32)], 1)
        feat |= cv2.dilate(f, SM.pad_kernel(k))
    return ext > 0, feat > 0, fade


@lru_cache(maxsize=1)
def _weight():
    """The skin mask inside the mesh; past it the fade to the hairline, with the features cut out."""
    ext, feat, fade = _extension_masks()
    skin = _pad(SM.skin_mask())
    soft_feat = cv2.GaussianBlur((~feat).astype(np.float32), (0, 0), 6)
    w = np.where(skin > EXT_KNOWN, skin, soft_feat * fade * (ext & ~feat))
    w = w.astype(np.float32)
    w.flags.writeable = False
    return w


def _hp(x, cover):
    """x minus its masked Gaussian low-pass."""
    w = cv2.GaussianBlur(cover, (0, 0), SIGMA)
    lp = (
        cv2.GaussianBlur(x * cover[..., None], (0, 0), SIGMA)
        / np.maximum(w, 1e-3)[..., None]
    )
    return x - lp


# ---- the generator (idea 139) ----------------------------------------------------------------------------------


def _smooth_noise(rng, sigma):
    n = cv2.GaussianBlur(
        rng.standard_normal((_N, _N)).astype(np.float32), (0, 0), sigma
    )
    return n / (n.std() + 1e-9)


def _band_noise(rng, s):
    """Unit-RMS noise in one octave: G(s/2) - G(s) of white noise (the finest band: white minus G(0.7))."""
    w = rng.standard_normal((_N, _N)).astype(np.float32)
    lo = cv2.GaussianBlur(w, (0, 0), s)
    hi = cv2.GaussianBlur(w, (0, 0), s / 2) if s > BANDS[0] else w
    b = hi - lo
    return b / (b.std() + 1e-9)


def _grid(P, key):
    """The k x k placement factors, smoothly upsampled to the face map and edge-extended over the padding."""
    g = np.asarray(P["grid"][key], np.float32)
    up = np.clip(cv2.resize(g, (G.MAP, G.MAP), interpolation=cv2.INTER_CUBIC), 0, None)
    return cv2.copyMakeBorder(up, _PAD, _PAD, _PAD, _PAD, cv2.BORDER_REPLICATE)


def _stamp(out, x, y, sig, asp, ang, dep):
    a, b = sig * np.sqrt(asp), sig / np.sqrt(asp)
    R = int(np.ceil(3.2 * a)) + 1
    x0, y0 = int(x) - R, int(y) - R
    if x0 < 0 or y0 < 0 or x0 + 2 * R + 1 > _N or y0 + 2 * R + 1 > _N:
        return
    yy, xx = np.mgrid[y0 : y0 + 2 * R + 1, x0 : x0 + 2 * R + 1].astype(np.float32)
    dx, dy = xx - x, yy - y
    u = dx * np.cos(ang) + dy * np.sin(ang)
    v = -dx * np.sin(ang) + dy * np.cos(ang)
    out[y0 : y0 + 2 * R + 1, x0 : x0 + 2 * R + 1] -= dep * np.exp(
        -0.5 * ((u / a) ** 2 + (v / b) ** 2)
    )


def _dots(rng, P, w):
    """The dots' dL* on the padded canvas."""
    f = _grid(P, "dots")
    # float64, as the research density was: the sampling below must see the same probabilities, bit for bit
    dens = np.exp(P["patch"] * _smooth_noise(rng, 60)).astype(np.float64) * f * w
    n = rng.poisson(P["dots_per_10k"] * (float((w * f).sum()) / 1e4))
    p = (dens / dens.sum()).ravel()
    ys, xs = np.divmod(rng.choice(p.size, n, p=p), _N)
    c = P["rho"] * P["sd_lsig"] * P["sd_ldep"]
    cov = np.array([[P["sd_lsig"] ** 2, c], [c, P["sd_ldep"] ** 2]])
    z = rng.multivariate_normal([P["mu_lsig"], P["mu_ldep"]], cov, n)
    sig = np.clip(np.exp(z[:, 0]), 0.5, 8.0)
    dep = np.clip(np.exp(z[:, 1]), 0.0, 30.0)
    asp = np.clip(np.exp(np.abs(rng.normal(0, P["sd_lasp"], n))), 1.0, 3.0)
    ang = rng.uniform(0, np.pi, n)
    out = np.zeros((_N, _N), np.float32)
    jx, jy = rng.uniform(-0.5, 0.5, n), rng.uniform(-0.5, 0.5, n)
    for x, y, s, a, t, d in zip(xs + jx, ys + jy, sig, asp, ang, dep):
        _stamp(out, x, y, s, a, t, d)
    return out


def _grain(rng, P):
    g = sum(r * _band_noise(rng, s) for s, r in zip(BANDS, P["band_rms"]))
    return (g * np.exp(P["mod"] * _smooth_noise(rng, 40)) * _grid(P, "grain")).astype(
        np.float32
    )


def generate(P, seed):
    """The extended map (EXT_N x EXT_N x 3 CIELAB difference, float32) for the numbers P and a seed."""
    w = _weight()
    rng = np.random.default_rng(seed)
    dl_dots = _dots(rng, P, w)
    dl_grain = _grain(rng, P)
    chroma = [P["chroma_rms"] * _band_noise(rng, BANDS[0]) for _ in range(2)]
    lab = np.stack(
        [
            dl_dots + dl_grain,
            DOT_TINT[0] * dl_dots + P["grain_tint"][0] * dl_grain + chroma[0],
            DOT_TINT[1] * dl_dots + P["grain_tint"][1] * dl_grain + chroma[1],
        ],
        -1,
    ).astype(np.float32)
    d = _hp(lab, (w > 1e-3).astype(np.float32))
    d = LAB_CLIP * np.tanh(d / LAB_CLIP)
    return (d * w[..., None]).astype(np.float32)


# ---- the public builder ----------------------------------------------------------------------------------------


def _half_precision(a):
    """The stored precision: float16, read back as float32."""
    return a.astype(np.float16).astype(np.float32)


def _seeds(seed):
    """Whole-number seeds for the nose freckles, the face freckles, the face's thinning and the map's thinning."""
    vals = np.random.default_rng(seed).integers(0, 2**31 - 1, 4)
    return {k: int(v) for k, v in zip(("nose", "face", "face_thin", "map_thin"), vals)}


def freckle_maps(seed):
    """Make a freckle layer's maps from the stored numbers and a seed. CPU only; no picture, no model.

    Args:
        seed: the layer's seed, a whole number 0 or more. The same seed gives the same map, byte for byte.

    Returns:
        (lab, ext, fields). lab is (1024, 1024, 3) and ext is (EXT_N, EXT_N, 3), float32 of float16 values.
        fields holds the layer's dials (``amount``, ``nose``, ``size``, ``uneven``, ``colour``), ``seeds`` and ``map`` (its sha256 is left for the caller,
        which fills it after apply.save_maps writes the file).

    Raises:
        ValueError: when the seed is not a whole number, 0 or more.
    """
    if not isinstance(seed, int) or isinstance(seed, bool) or seed < 0:
        raise ValueError("seed must be a whole number, 0 or more")
    P = program()
    ext = _half_precision(generate(P, seed))
    lab = ext[_PAD : _PAD + G.MAP, _PAD : _PAD + G.MAP].copy()
    fields = dict(
        {k: lim[2] for k, lim in FRECKLE_LIMITS.items()},
        **{k: list(lim[2]) for k, lim in FRECKLE_RANGES.items()},
        seeds=_seeds(seed),
        map=dict(master_blur_map_px=float(P["layer_blur_map_px"])),
    )
    return lab, ext, fields


# ---- blemish placement -----------------------------------------------------------------------------------------


def place_blemishes(seed, count, avoid):
    """Place `count` blemishes on map skin, deterministically for a seed.

    Blemishes sit away from the face outline (the band ``skin_map.skin_mask`` trims, about 8 mm), the eyes, lips
    and nostrils (8 mm) and the mole circles in ``avoid`` (10 mm),
    cycling through the left, right, chin and forehead so each side of the face gets some. Each record's kind is
    one of BLEMISH_KINDS and its size is 1.7 to 3.4 mm. The result passes apply.check_layer as a blemishes list.

    Args:
        seed: whole number, 0 or more; the same seed and avoid give the same records.
        count: 0 to MAX_BLEMISHES.
        avoid: the person's mole circles, as dicts with u, v and d_mm.

    Returns:
        A list of {id, kind, seed, u, v, d_mm} dicts, in placement order.

    Raises:
        ValueError: when count or seed is out of range, or a zone has no room left.
    """
    if (
        not isinstance(count, int)
        or isinstance(count, bool)
        or not 0 <= count <= MAX_BLEMISHES
    ):
        raise ValueError(f"blemish count {count!r} outside 0..{MAX_BLEMISHES}")
    if not isinstance(seed, int) or isinstance(seed, bool) or seed < 0:
        raise ValueError("seed must be a whole number, 0 or more")
    if count == 0:
        return []
    mm_px = float(
        np.median(SM.mm_per_map_px()[SM.skin_mask() > 0.5])
    )  # mm per map px on the skin
    yy, xx = np.mgrid[0 : G.MAP, 0 : G.MAP]
    clear = np.ones((G.MAP, G.MAP), bool)
    for i in FEATURE_VERTICES:
        u, v = G.UV_PX[i]
        clear &= np.hypot(xx - u, yy - v) * mm_px >= FEATURE_CLEAR_MM
    for m in avoid:
        clear &= (
            np.hypot(xx - float(m["u"]), yy - float(m["v"])) * mm_px >= MOLE_CLEAR_MM
        )
    # The skin without the outline band: the average face fits a real one worst there, so a blemish placed in
    # it can land on the hair, past the jaw or by the ear of another face. Moles keep the band: they are placed
    # by hand on a real face.
    skin = SM.skin_mask() > 0.5
    masks = SM.part_masks()
    side_left = xx > SM.REGION_MID
    zones = {
        "left": skin & side_left & ~masks["chin"] & ~masks["forehead"],
        "right": skin & ~side_left & ~masks["chin"] & ~masks["forehead"],
        "chin": skin & masks["chin"],
        "forehead": skin & masks["forehead"],
    }
    rng = np.random.default_rng(seed)
    kinds = tuple(BLEMISH_KINDS)
    out, placed = [], []
    for i in range(count):
        zone = zones[BLEMISH_ZONES[i % len(BLEMISH_ZONES)]] & clear
        idx = np.flatnonzero(zone)
        if not len(idx):
            raise ValueError(
                f"no skin left in the {BLEMISH_ZONES[i % len(BLEMISH_ZONES)]} for blemish {i + 1}"
            )
        for _ in range(50):
            p = int(rng.choice(idx))
            x, y = float(p % G.MAP), float(p // G.MAP)
            if all(
                np.hypot(x - px, y - py) * mm_px >= BLEMISH_SEPARATION_MM
                for px, py in placed
            ):
                break
        else:
            raise ValueError(f"no room for blemish {i + 1} at the required separation")
        placed.append((x, y))
        out.append(
            dict(
                id=f"b{i + 1}",
                kind=kinds[int(rng.integers(len(kinds)))],
                seed=int(rng.integers(0, 2**31 - 1)),
                u=round(x, 1),
                v=round(y, 1),
                d_mm=round(float(rng.uniform(*BLEMISH_MM)), 1),
            )
        )
    return out


__all__ = ["freckle_maps", "place_blemishes"]
