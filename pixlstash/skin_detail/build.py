"""Building a character's freckle map from one freckle-prompt redraw, and placing seeded blemishes.

``freckle_maps`` is idea 120's ``store88.build`` with idea 113's hairline extension and idea 112's scale:

1. Both pictures are unwrapped onto the standard face map through one fit, made from the original's landmarks.
2. The master minus the original, as high-passed CIELAB (idea 26), masked to skin, coverage and sharpness.
3. The skin the front view did not see is filled by patch synthesis (49), line-safe (53) and steered per side of
   the face to a freckle count (54, gain 0.70).
4. The per-freckle colour cap (55) is applied, and the map is scaled so its mean |dL*| on skin is 0.934 (112).
5. The map is grown past the mesh to the hairline and under the chin (113).

``place_blemishes`` puts blemish records on map skin, away from the eyes, lips, nostrils and the mole circles.

Every number that changes the stored pixels is a constant here: the fill is seeded with FILL_SEED, the
hairline with EXT_SEED. The seed given to ``freckle_maps`` only sets the nose and face freckle seeds.
"""

from __future__ import annotations

import cv2
import numpy as np
from scipy.ndimage import gaussian_filter

from . import geometry as G
from . import skin_map as SM
from .colour import bgr_to_lab, edge_sigma
from .layers import BLEMISH_KINDS, FRECKLE_LIMITS, MAX_BLEMISHES

# ---- the build's constants (they set the stored map's pixels) --------------------------------------------------

SIGMA = 8.0  # map px, the high-pass scale (idea 26)
LAB_CLIP = 25.0  # soft cap per L*, a* and b* unit of the difference
CHROMA_PER_L = (
    0.19  # the colour cap: at most this much chroma per unit of darkening (idea 55)
)
REFERENCE_DL = 0.934  # the map's mean |dL*| on skin after scaling (idea 112)
KNOWN = 0.9  # the seen area's mask threshold (idea 49)
PATCH = 40  # fill patch, map px (idea 49)
STEP = 24  # fill patch grid step
TOP_K = 40  # candidate sources per patch
GAIN = 0.70  # the steered fill's freckle target as a share of the seen part's rate (idea 54)
FILL_SEED = 49
FILL_STRETCH = 1.3  # sources must lie in skin this squarely seen (idea 49)
SHARP_STRETCH = 2.0  # the master's mask, the same limit detail.make_layer uses
EXT_SEED = 113
EXT_KNOWN = 0.95
MARK_L = -2.5  # a freckle is a spot darker than this after a 1.5 px blur (mapstats)
MARK_MIN_AREA = 6
MARK_BLUR = 1.5
PAD_CONTEXT = 6  # px of context counted around a patch (fill54)
LINE_SIGMA = 2.5  # ridge scale for line-like detail (lines.py)
# (ridge, min length, min elongation): the line-safe fill's faint lines, and the source refusal's strong lines
FAINT_LINE = dict(ridge=0.5, min_len=12, min_elong=2.5)
STRONG_LINE = dict(ridge=1.0, min_len=20, min_elong=3.0)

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


# ---- lines (idea 53): a dependency-free port of skimage's Hessian ----------------------------------------------


def _line_map(lum, sigma=LINE_SIGMA):
    """Scale-normalised ridge strength, as lines.line_map: Gaussian smoothing, then the Hessian by np.gradient."""
    g = gaussian_filter(
        lum.astype(np.float32), sigma=sigma, mode="constant", cval=0.0, truncate=4.0
    )
    gy, gx = np.gradient(g)
    hrr, hrc = np.gradient(gy, axis=0), np.gradient(gy, axis=1)
    hcc = np.gradient(gx, axis=1)
    m = np.empty(lum.shape + (2, 2), np.float32)
    m[..., 0, 0], m[..., 0, 1], m[..., 1, 0], m[..., 1, 1] = hrr, hrc, hrc, hcc
    eig = np.linalg.eigvalsh(m)[..., ::-1]
    l1, l2 = eig[..., 0], eig[..., 1]
    r = np.where(l1 > 0, l1 - np.abs(l2), 0)
    return (np.clip(r, 0, None) * sigma**2).astype(np.float32)


def _line_mask(
    lum,
    region,
    ridge=STRONG_LINE["ridge"],
    min_len=STRONG_LINE["min_len"],
    min_elong=STRONG_LINE["min_elong"],
):
    """Pixels of long, thin line components inside region (lines.components + line_mask)."""
    r = _line_map(lum)
    n, lbl, st, _ = cv2.connectedComponentsWithStats(
        ((r > ridge) & region).astype(np.uint8), connectivity=8
    )
    keep = np.zeros(lum.shape, bool)
    for i in range(1, n):
        if st[i, cv2.CC_STAT_AREA] < 8:
            continue
        ys, xs = np.where(lbl == i)
        ev = np.sort(np.linalg.eigvalsh(np.cov(np.vstack([xs, ys]))))
        length = 4 * np.sqrt(max(ev[1], 0))
        elong = np.sqrt(ev[1] / max(ev[0], 0.25))
        if length >= min_len and elong >= min_elong:
            keep[ys, xs] = True
    return keep


# ---- unwrapping a picture onto the face map --------------------------------------------------------------------


def _unwrap(img, face):
    """Picture (float32, HxW or HxWxC) -> the standard face map, and where a front-facing triangle filled it."""
    out = np.zeros((G.MAP, G.MAP) + img.shape[2:], np.float32)
    cover = np.zeros((G.MAP, G.MAP), np.float32)
    ok = G.front_facing(face)
    for t, vis in zip(G.TRIS, ok):
        if vis:
            G._warp_tri(img, out, cover, face.pts[t], G.UV_PX[t])
    return out, cover


def _sharp_mask(face, limit=SHARP_STRETCH):
    """1 where the picture saw the map sharply: map area per picture area at most limit x the median (detail.py)."""

    def area(p):
        a, b, c = p[G.TRIS[:, 0]], p[G.TRIS[:, 1]], p[G.TRIS[:, 2]]
        return np.abs(
            (b[:, 0] - a[:, 0]) * (c[:, 1] - a[:, 1])
            - (b[:, 1] - a[:, 1]) * (c[:, 0] - a[:, 0])
        )

    ratio = area(G.UV_PX) / np.maximum(area(face.pts[:468]), 1e-6)
    ok = ratio <= limit * np.median(ratio)
    m = np.zeros((G.MAP, G.MAP), np.uint8)
    for t, keep in zip(G.TRIS, ok):
        if keep:
            cv2.fillConvexPoly(m, G.UV_PX[t].astype(np.int32), 1)
    m = cv2.erode(m, np.ones((9, 9), np.uint8))
    return cv2.GaussianBlur(m.astype(np.float32), (0, 0), 4)


def _hp(x, cover):
    """x minus its masked Gaussian low-pass (layers3._hp)."""
    w = cv2.GaussianBlur(cover, (0, 0), SIGMA)
    lp = (
        cv2.GaussianBlur(x * cover[..., None], (0, 0), SIGMA)
        / np.maximum(w, 1e-3)[..., None]
    )
    return x - lp


def _cap_chroma(d, k=CHROMA_PER_L):
    """Shorten each pixel's (da*, db*) to at most k |dL*|, keeping its direction (layers3.cap_chroma)."""
    c = np.hypot(d[..., 1], d[..., 2])
    f = np.minimum(1.0, k * np.abs(d[..., 0]) / np.maximum(c, 1e-6))
    return np.concatenate([d[..., :1], d[..., 1:] * f[..., None]], -1).astype(
        np.float32
    )


def _lab_layer(master, orig, fit_m, fit_o):
    """The master's CIELAB difference on the map, soft-capped, and its mask (layers3.make 'lab')."""
    mm, cm = _unwrap(bgr_to_lab(master), fit_m)
    om, co = _unwrap(bgr_to_lab(orig), fit_o)
    cover = (cm > 0.99) & (co > 0.99)
    cover = cv2.erode(cover.astype(np.uint8), np.ones((5, 5), np.uint8)).astype(
        np.float32
    )
    mask = SM.skin_mask() * cover * _sharp_mask(fit_m)
    d = _hp(mm, cover) - _hp(om, cover)
    d = LAB_CLIP * np.tanh(d / LAB_CLIP)
    return (d * mask[..., None]).astype(np.float32), mask.astype(np.float32)


# ---- the fill (49, 53, 54) -------------------------------------------------------------------------------------


def _mark_count(lab, region):
    """Freckles in region: connected spots darker than MARK_L after a blur, at least MARK_MIN_AREA px (mapstats)."""
    lb = cv2.GaussianBlur(lab[..., 0], (0, 0), MARK_BLUR)
    n, _, st, _ = cv2.connectedComponentsWithStats(
        ((lb < MARK_L) & region).astype(np.uint8), connectivity=8
    )
    return sum(1 for i in range(1, n) if st[i, cv2.CC_STAT_AREA] >= MARK_MIN_AREA)


def _window_marks(out, raw, skin, todo, y, x, need, sy, sx):
    """Freckles the candidate source (sy, sx) would put whole into this patch (fill54.window_marks)."""
    y0, x0 = max(y - PAD_CONTEXT, 0), max(x - PAD_CONTEXT, 0)
    y1, x1 = min(y + PATCH + PAD_CONTEXT, G.MAP), min(x + PATCH + PAD_CONTEXT, G.MAP)
    L = out[y0:y1, x0:x1, 0].copy()
    nw = np.zeros(L.shape, bool)
    nw[y - y0 : y - y0 + PATCH, x - x0 : x - x0 + PATCH] = need
    L[nw] = raw[sy : sy + PATCH, sx : sx + PATCH, 0][need]
    sk = skin[y0:y1, x0:x1]
    lb = cv2.GaussianBlur(L * sk, (0, 0), MARK_BLUR)
    on = (lb < MARK_L) & (sk > 0.5) & todo[y0:y1, x0:x1]
    n, _, st, cen = cv2.connectedComponentsWithStats(
        on.astype(np.uint8), connectivity=8
    )
    c = 0
    for i in range(1, n):
        cy, cx = int(round(cen[i, 1])), int(round(cen[i, 0]))
        if st[i, cv2.CC_STAT_AREA] >= MARK_MIN_AREA and nw[cy, cx]:
            c += 1
    return c


def _source_corners(seen, face):
    """Top-left corners of PATCH windows lying wholly in skin the picture saw squarely (fill.eligible_sources)."""
    good = (seen & (_sharp_mask(face, limit=FILL_STRETCH) > 0.95)).astype(np.uint8)
    inside = cv2.erode(
        good,
        np.ones((PATCH, PATCH), np.uint8),
        anchor=(0, 0),
        borderType=cv2.BORDER_CONSTANT,
        borderValue=0,
    )
    return np.where(inside[: G.MAP - PATCH + 1, : G.MAP - PATCH + 1] > 0)


def _fill(raw, known, target, src_ys, src_xs, per_px, skin, match_w, match_src):
    """Fill raw where target & ~known from the best-matching source patches, steered to the freckle count per side
    of the face (store88.synthesize). Returns the filled raw map."""
    rng = np.random.default_rng(FILL_SEED)
    out = raw.copy()
    have = known.copy()
    todo = target & ~known
    srcimg = np.where(known[..., None], match_src, 0).astype(np.float32)
    dist = cv2.distanceTransform((~known).astype(np.uint8), cv2.DIST_L2, 5)
    cells = sorted(
        (float(dist[y + PATCH // 2, x + PATCH // 2]), y, x)
        for y in range(0, G.MAP - PATCH + 1, STEP)
        for x in range(0, G.MAP - PATCH + 1, STEP)
        if todo[y : y + PATCH, x : x + PATCH].any()
    )
    area, placed = {0: 0.0, 1: 0.0}, {0: 0.0, 1: 0.0}
    mid_x = float(G.UV_PX[1][0])  # the nose tip: map x left of it is her right
    for _, y, x in cells:
        sl = (slice(y, y + PATCH), slice(x, x + PATCH))
        need = todo[sl] & ~have[sl]
        if not need.any():
            continue
        side = int(x + PATCH / 2 >= mid_x)
        km = have[sl].astype(np.float32)
        if km.sum() >= 0.05 * PATCH * PATCH:
            kw = km * np.where(known[sl], match_w[sl], 1.0)
            if kw.sum() < 0.05 * PATCH * PATCH:
                kw = km
            tmpl = np.where(known[sl][..., None], match_src[sl], out[sl]).astype(
                np.float32
            )
            cost = cv2.matchTemplate(
                srcimg,
                tmpl,
                cv2.TM_SQDIFF,
                mask=np.repeat(kw[..., None], raw.shape[2], 2),
            )
            cand = np.argsort(cost[src_ys, src_xs])[:TOP_K]
        else:
            cand = rng.choice(len(src_ys), TOP_K, replace=False)
        counts = np.array(
            [
                _window_marks(out, raw, skin, todo, y, x, need, src_ys[k], src_xs[k])
                for k in cand
            ]
        )
        want = per_px * (area[side] + need.sum()) - placed[side]
        gap = np.abs(counts - want)
        pick = rng.choice(cand[gap == gap.min()])
        sy, sx = int(src_ys[pick]), int(src_xs[pick])
        out[sl][need] = raw[sy : sy + PATCH, sx : sx + PATCH][need]
        have[sl] |= need
        area[side] += need.sum()
        placed[side] += float(counts[list(cand).index(pick)])
    return out


# ---- growing the map to the hairline (113) ---------------------------------------------------------------------


def _pad(x):
    out = np.zeros((_N, _N) + x.shape[2:], np.float32)
    out[_PAD : _PAD + G.MAP, _PAD : _PAD + G.MAP] = x
    return out


def _extension_masks():
    """(old hull, extended hull, features, fade) on the padded map (extend113.masks)."""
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
        feat |= cv2.dilate(f, np.ones((SM.FEATURE_PAD[k] * 2 + 1,) * 2, np.uint8))
    return old > 0, ext > 0, feat > 0, fade


def _extension_fill(raw, known, target, src_ys, src_xs, seed):
    """Patch fill on the padded canvas from the best-matching source windows (extend113.synthesize)."""
    rng = np.random.default_rng(seed)
    out = raw.copy()
    have = known.copy()
    todo = target & ~known
    srcimg = np.where(known[..., None], raw, 0).astype(np.float32)
    dist = cv2.distanceTransform((~known).astype(np.uint8), cv2.DIST_L2, 5)
    cells = sorted(
        (float(dist[y + PATCH // 2, x + PATCH // 2]), y, x)
        for y in range(0, _N - PATCH + 1, STEP)
        for x in range(0, _N - PATCH + 1, STEP)
        if todo[y : y + PATCH, x : x + PATCH].any()
    )
    for _, y, x in cells:
        sl = (slice(y, y + PATCH), slice(x, x + PATCH))
        need = todo[sl] & ~have[sl]
        if not need.any():
            continue
        km = have[sl].astype(np.float32)
        if km.sum() >= 0.05 * PATCH * PATCH:
            cost = cv2.matchTemplate(
                srcimg,
                out[sl].astype(np.float32),
                cv2.TM_SQDIFF,
                mask=np.repeat(km[..., None], raw.shape[2], 2),
            )
            pick = rng.choice(np.argsort(cost[src_ys, src_xs])[:TOP_K])
        else:
            pick = rng.integers(len(src_ys))
        sy, sx = int(src_ys[pick]), int(src_xs[pick])
        out[sl][need] = raw[sy : sy + PATCH, sx : sx + PATCH][need]
        have[sl] |= need
    return out


def _grow(lab):
    """The map on the padded canvas, grown to the hairline and under the chin (extend113.build)."""
    _, ext, feat, fade = _extension_masks()
    skin_old = _pad(SM.skin_mask())
    known = skin_old > EXT_KNOWN
    raw = _pad(lab)
    raw = np.where(
        known[..., None], raw / np.maximum(skin_old, 1e-3)[..., None], 0
    ).astype(np.float32)
    strong = _line_mask(raw[..., 0], known)
    strong = cv2.dilate(strong.astype(np.uint8), np.ones((5, 5), np.uint8))
    hit = cv2.dilate(strong, np.ones((PATCH, PATCH), np.uint8), anchor=(0, 0))
    inside = cv2.erode(
        known.astype(np.uint8),
        np.ones((PATCH, PATCH), np.uint8),
        anchor=(0, 0),
        borderType=cv2.BORDER_CONSTANT,
        borderValue=0,
    )
    ys, xs = np.where(
        (inside[: _N - PATCH + 1, : _N - PATCH + 1] > 0)
        & (hit[: _N - PATCH + 1, : _N - PATCH + 1] == 0)
    )
    target = ext & ~feat
    filled = _extension_fill(raw, known, target, ys, xs, EXT_SEED)
    soft_feat = cv2.GaussianBlur((~feat).astype(np.float32), (0, 0), 6)
    w = np.where(known, skin_old, soft_feat * fade * target)
    return np.where(known[..., None], _pad(lab), filled * w[..., None]).astype(
        np.float32
    )


# ---- the public builder ----------------------------------------------------------------------------------------


def _half_precision(a):
    """The stored precision: float16, read back as float32 (the item keeps float16 and is read again)."""
    return a.astype(np.float16).astype(np.float32)


def _build(master, orig, fit_m, fit_o):
    """The map (1024², CIELAB, float32 of float16 values), its grown version and the master's blur in map px."""
    lab, mk = _lab_layer(master, orig, fit_m, fit_o)
    skin = SM.skin_mask()
    known = mk > KNOWN
    raw = np.where(known[..., None], lab / np.maximum(mk, 1e-3)[..., None], 0).astype(
        np.float32
    )
    target = skin > 0.02
    ys, xs = _source_corners(known, fit_m)
    faint = _line_mask(raw[..., 0], known, **FAINT_LINE)
    faint = cv2.dilate(faint.astype(np.uint8), np.ones((5, 5), np.uint8)) > 0
    strong = cv2.dilate(
        _line_mask(raw[..., 0], known & (skin > 0.5)).astype(np.uint8),
        np.ones((5, 5), np.uint8),
    )
    hit = cv2.dilate(strong, np.ones((PATCH, PATCH), np.uint8), anchor=(0, 0))
    keep = hit[ys, xs] == 0
    seen_skin = known & (skin > 0.5)
    per_px = _mark_count(lab, seen_skin) / seen_skin.sum() * GAIN
    filled = _fill(
        raw,
        known,
        target,
        ys[keep],
        xs[keep],
        per_px,
        skin,
        (~faint).astype(np.float32),
        np.where(faint[..., None], 0, raw).astype(np.float32),
    )
    lab_f = np.where(known[..., None], lab, filled * skin[..., None]).astype(np.float32)
    lab0 = _half_precision(_cap_chroma(lab_f))

    # idea 112: scale all three channels by one factor so the map's mean |dL*| on skin is REFERENCE_DL
    mean_dl = float(np.abs(lab0[..., 0][skin > 0.5]).mean())
    if not mean_dl > 0:
        raise ValueError(
            "the redraw changed no skin, so there is no freckle map to build"
        )
    k = REFERENCE_DL / mean_dl
    lab_s = _half_precision(lab0 * k)
    ext = _half_precision(_grow(lab_s))

    s_m, _ = edge_sigma(master, G.face_region(fit_m, master.shape))
    blur = float(s_m * G.MAP_H / float(np.linalg.norm(fit_m.pts[10] - fit_m.pts[152])))
    return lab_s, ext, round(blur, 3)


def _seeds(seed):
    """Whole-number seeds for the nose freckles, the face freckles, the face's thinning and the map's thinning."""
    vals = np.random.default_rng(seed).integers(0, 2**31 - 1, 4)
    return {k: int(v) for k, v in zip(("nose", "face", "face_thin", "map_thin"), vals)}


def freckle_maps(original_bgr, master_bgr, faces, seed):
    """Build a freckle layer's maps from a master redraw of the original picture.

    Args:
        original_bgr: BGR uint8 picture the person is in.
        master_bgr: the freckle-prompt redraw of that picture, the same size (see master.redraw_face).
        faces: FaceLandmarks of the face in the original. The face is fitted once, from its landmarks, and
            both pictures are unwrapped through that fit.
        seed: the layer's seed; the nose and face freckle seeds derive from it.

    Returns:
        (lab, ext, fields). lab is (1024, 1024, 3) and ext is (EXT_N, EXT_N, 3), float32 of float16 values.
        fields holds the layer's ``amount``, ``nose``, ``seeds`` and ``map`` (its sha256 is left for the caller,
        which fills it after apply.save_maps writes the file).

    Raises:
        ValueError: when the pictures differ in size, the landmarks are malformed or the face has no edge to
            measure its blur on.
    """
    if original_bgr.shape != master_bgr.shape:
        raise ValueError(
            f"the redraw is {master_bgr.shape[:2]} px but the picture is {original_bgr.shape[:2]} px"
        )
    if not isinstance(seed, int) or isinstance(seed, bool) or seed < 0:
        raise ValueError("seed must be a whole number, 0 or more")
    face = G.fit_face(faces.lm68, faces.lm106)
    lab, ext, blur = _build(master_bgr, original_bgr, face, face)
    fields = dict(
        amount=FRECKLE_LIMITS["amount"][2],
        nose=FRECKLE_LIMITS["nose"][2],
        seeds=_seeds(seed),
        map=dict(master_blur_map_px=blur),
    )
    return lab, ext, fields


# ---- blemish placement -----------------------------------------------------------------------------------------


def place_blemishes(seed, count, avoid):
    """Place `count` blemishes on map skin, deterministically for a seed.

    Blemishes sit away from the eyes, lips and nostrils (8 mm) and from the mole circles in ``avoid`` (10 mm),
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
    skin = SM.mole_skin() > 0.5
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
