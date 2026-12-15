"""Drawing one skin-detail layer on one face of a picture.

Three kinds of layer, each drawn alone on the untouched picture (the compositor in ``apply`` combines them):

  freckles   a stored freckle map (the CIELAB difference a freckle-prompt redraw made, on the standard face
             map, grown to the hairline) wrapped onto the face and matched to its blur, plus program freckles
             on the nose region (nose dial) and, above the map's own amount, over the rest of the face. The size,
             uneven and colour dials grow the program freckles, clump them and break their round outline, and
             warm the whole layer's colour; a layer saved before those dials existed draws them at 0.
  moles      user-placed moles (face-map centre and size in mm), drawn round on the posed 3D skin with an
             uneven outline and inside, a soft edge, a light-matched dome, the face's blur and a target
             colour more colourful than the skin.
  blemishes  small marks stored like moles (faded spot, tiny red mark, healed mark), each with its own seed. A raised
             mark is lit from the picture's side, lifted a few degrees (the Light angle dial), and only where its
             spot is lit; its bright side is faint and its dark side brown (the rule's ``light`` block; a layer
             saved without the block draws as it did before it).

Every drawing number a layer uses is read from the layer's ``draw`` entry, which is stored with it, so a
saved layer keeps drawing the same pixels after the defaults here change.
"""

from __future__ import annotations

import copy
import hashlib

import cv2
import numpy as np
from scipy.ndimage import map_coordinates

from . import geometry as G
from . import skin_map as SM
from .colour import (
    FACE_BLUR,
    add_lab,
    apply_drop,
    bgr_to_lab,
    lab_to_bgr255,
    luminance,
)

KINDS = ("freckles", "moles", "blemishes")

# ---- the drawing rules (stored in each layer's ``draw`` entry) -------------------------------------------------

FRECKLE_RULE = dict(
    reference_strength=0.93,  # mean |dL*| on map skin the strength dial scales to
    map_amount=0.24,  # the saved map alone, as a share of a real freckled face's visible freckles
    half_amount=0.67,  # the judged "half" face; twice its program share (amount 1.10) is the full face
    nose_default=0.3,
    map_thin=dict(mark_l=-2.5, blur=1.5, dilate=7, feather=2.0),
    wrap_blur=0.45,  # x map px per picture px, before wrapping, when the face is smaller than the map
    extra_blur_min=0.05,
    picture_skin=dict(sample_min=0.8, ridge=1.0, max_d2=11.3, open=3, feather=0.025),
    marks=dict(
        face_mm=135.0, chroma=0.19, hue_deg=45.0, psf_px=0.5, subsamples=8, exponent=2.2
    ),
    scatter=dict(
        d250=[1.1, 1.5], depth=[0.10, 0.15], min_gap_mm=2.5, elong_sd=0.2, elong_max=1.6
    ),
    nose_scatter=dict(
        cheek_per_cm2=0.63,
        recall=0.82,
        tries=20,
        part_share={
            "bridge": 0.5,
            "upper side": 1.0,
            "lower side": 1.0,
            "tip": 0.5,
            "wing": 1.0,
            "under eye": 1.0,
            "inner cheek": 1.0,
        },  # fmt: skip
    ),
    face_scatter=dict(
        tries=40,
        counts={
            "bridge": 7,
            "upper side": 8,
            "lower side": 11,
            "tip": 3,
            "wing": 14,
            "under eye": 9,
            "inner cheek": 19,
            "outer cheek": 100,
            "forehead": 34,
            "temple": 23,
            "side cheek": 10,
            "jaw": 6,
            "chin": 20,
        },  # fmt: skip
    ),
    face_blur=FACE_BLUR,
    dials=dict(
        # size: each program freckle's d250 times 1 + size x (grow + tail x t^power), t its place in d250's range
        size=dict(grow=0.3, tail=2.0, power=3.0),
        # uneven: clumping (a smooth density field, log-sd cluster, scale cluster_mm), the gap's share removed,
        # wider elongation, a ragged outline (harmonic share of the radius) and a spread of darkness (log-sd)
        uneven=dict(
            cluster=1.2,
            cluster_mm=6.0,
            gap=1.0,
            elong_sd=0.2,
            elong_max=0.4,
            outline=0.2,
            depth_sd=0.45,
            depth_max=0.4,
        ),
        # colour: at colour 1 the freckles' chroma per unit of darkening and their hue (colour 0 is marks')
        colour=dict(chroma=0.85, hue_deg=62.0),
    ),
)

MOLE_RULE = dict(
    reference_drop=0.58,  # real moles' median peak drop; the darkness dial scales it
    centre=1.15,  # centre darkness / rim darkness
    edge=1.2 / 4.39,  # logistic edge scale, x radius
    height=0.2,  # relief dome height / radius
    dome_sd=0.5,  # dome profile sd / radius
    psf_px=0.5,
    supersample=4,
    window=2.5,
    window_pad=4,
    max_drop=0.95,
    skin_min=0.5,
    light_blur_widths=40.0,
    colour=dict(gain=1.0, red=0.06),  # chroma and a* gained per unit of darkening
    exponent=2.2,
    shape=dict(
        k=[2, 3, 4, 5],
        real_harm=[0.0376, 0.0296, 0.0171],
        k2=0.0871,
        ragged=0.0709,
        patchy=0.1124,
        patch_sd=0.28,
        weights=[1.0, 0.6],
    ),  # fmt: skip
    texture=dict(grid=129, ext=1.6),
    face_blur=FACE_BLUR,
)

BLEMISH_KINDS = {
    "faded": dict(
        drop=0.22,
        colour=["target", 0.5],
        height=0.0,
        edge=1.3,
        level=dict(k2=0.20, ragged=0.09, patchy=0.15),
    ),  # fmt: skip
    "red": dict(
        drop=0.13,
        colour=["tint", [-2.2, -0.2]],
        height=0.3,
        edge=1.0,
        level=dict(k2=0.06, ragged=0.05, patchy=0.05),
    ),  # fmt: skip
    "healed": dict(
        drop=0.15,
        colour=["tint", [-1.4, -0.5]],
        height=0.0,
        edge=1.6,
        level=dict(k2=0.15, ragged=0.08, patchy=0.20),
    ),  # fmt: skip
}
# How blemishes take the picture's light. A blemish layer saved without this block draws as it did before it.
BLEMISH_LIGHT = dict(
    # The fitted light's "from above" part is not real light: only its side part is kept, turned this many degrees
    # upward (the Light angle dial). 0 is a level light.
    lift_deg=20.0,
    highlight=0.25,  # share of the bright side kept; the dark side stays whole
    # The dark side's gain per channel (B, G, R) on min(T, 0): brown, like the skin's own shadow, not grey.
    dark_k=[1.4868, 1.0822, 0.8166],
    # The relief is blurred by up to relief_blur_max x the mark's radius where the skin around it is smooth: grain
    # (std of L* minus its blur, in a ring round the mark, with the face scaled to grain_face_px wide) at or below
    # grain[0] blurs fully, at or above grain[1] not at all.
    grain=[0.7, 1.3],
    grain_face_px=520.0,
    grain_blur=2.0,
    grain_ring=[1.5, 4.0],
    relief_blur_max=0.5,
    # Each mark of these kinds varies, seeded by its seed + seed_add: its size (x lognormal d_sd, clipped to d_mm),
    # depth and tint (a* x a, b* + b) drawn evenly in their ranges, and its edge widened by edge.
    soft=dict(
        kinds=["red"],
        seed_add=20,
        d_sd=0.25,
        d_mm=[2.0, 4.5],
        drop=[0.45, 0.85],
        a=[0.7, 1.1],
        b=[-0.4, 0.3],
        edge=2.0,
    ),
)
BLEMISH_RULE = dict(MOLE_RULE, kinds=BLEMISH_KINDS, light=BLEMISH_LIGHT)
RULES = {"freckles": FRECKLE_RULE, "moles": MOLE_RULE, "blemishes": BLEMISH_RULE}

# Strength per kind when a set uses the layer: (lower, upper, default). A mole layer's strength is its
# darkness.
STRENGTH_LIMITS = {
    "freckles": (0.0, 1.5, 1.0),
    "moles": (0.40, 0.85, 0.50),
    "blemishes": (0.0, 1.0, 1.0),
}
# Amount 1.96 doubles the program freckles of the original full face (1.10).
FRECKLE_LIMITS = {
    "amount": (0.0, 1.96, 0.24),
    "nose": (0.0, 2.0, 0.3),
    "size": (-0.1, 1.0, 0.4),
    "uneven": (0.0, 1.0, 0.5),
    "colour": (0.0, 1.0, 0.6),
}
# A freckle layer saved before a dial existed draws as that dial at this value: exactly as it did then.
FRECKLE_LEGACY = {"size": 0.0, "uneven": 0.0, "colour": 0.0}
# Light angle is its light rule's lift_deg (none on a layer saved before the rule).
BLEMISH_LIMITS = {"light_angle": (0.0, 40.0, 20.0), "size_scale": (1.0, 1.75, 1.0)}
MAX_MOLES = 3
MAX_BLEMISHES = 40


def default_rule(kind):
    return copy.deepcopy(RULES[kind])


def freckle_dials(layer):
    """A freckle layer's dials, with FRECKLE_LEGACY's value for one it was saved without (None if missing)."""
    return {k: layer.get(k, FRECKLE_LEGACY.get(k)) for k in FRECKLE_LIMITS}


def light_angle(layer):
    """A blemish layer's Light angle, or None for a layer saved before the light rule."""
    rule = layer["draw"].get("light")
    return None if rule is None else rule["lift_deg"]


def set_light_angle(layer, angle):
    """Set a blemish layer's Light angle, giving a layer saved before the light rule today's rule first."""
    layer["draw"].setdefault("light", copy.deepcopy(BLEMISH_LIGHT))["lift_deg"] = float(
        angle
    )


def dial_rule(r):
    """The dials' drawing numbers: the layer's own, or today's for a layer saved before the dials existed."""
    return r.get("dials") or FRECKLE_RULE["dials"]


def freckle_tint(r, colour):
    """The freckles' (da*/dL*, db*/dL*) at a colour dial value (a number or an array): from the marks' chroma and
    hue at 0 towards the dial rule's at 1."""
    m, dr = r["marks"], dial_rule(r)["colour"]
    chroma = m["chroma"] + colour * (dr["chroma"] - m["chroma"])
    hue = np.radians(m["hue_deg"] + colour * (dr["hue_deg"] - m["hue_deg"]))
    return (-chroma * np.cos(hue), -chroma * np.sin(hue))


# What a colour swatch shows: a freckle's core darkened by SWATCH_DROP on a light skin (CIELAB). The darkening is
# deeper than most freckles' so the colour reads at swatch size.
SWATCH_SKIN_LAB = (72.0, 13.0, 17.0)
SWATCH_DROP = 0.3


def freckle_swatches(r, n=101):
    """'#rrggbb' of a freckle on SWATCH_SKIN_LAB at n even steps of the colour dial from 0 to 1, drawn with the
    rule r's own numbers, for the colour slider's mark."""
    skin = lab_to_bgr255(np.tile(np.asarray(SWATCH_SKIN_LAB, np.float64), (1, n, 1)))
    skin = np.clip(np.round(skin), 0, 255).astype(np.uint8)
    D = np.full((1, n), SWATCH_DROP)
    bgr = apply_drop(
        skin, D, freckle_tint(r, np.linspace(0.0, 1.0, n)), r["marks"]["exponent"]
    )[0]
    return [f"#{int(c[2]):02x}{int(c[1]):02x}{int(c[0]):02x}" for c in bgr]


# ---- freckles --------------------------------------------------------------------------------------------------


def map_scale(lab, strength, r):
    skin = SM.skin_mask() > 0.5
    return strength * r["reference_strength"] / float(np.abs(lab[..., 0][skin]).mean())


def thin_map(ext, amount, seed, r):
    """Drop the map's own marks at random to amount / map_amount of them (no change at or above it)."""
    if amount >= r["map_amount"]:
        return ext
    t = r["map_thin"]
    lb = cv2.GaussianBlur(ext[..., 0], (0, 0), t["blur"])
    n, lbl = cv2.connectedComponents(
        (lb < t["mark_l"]).astype(np.uint8), connectivity=8
    )
    rng = np.random.default_rng(seed)
    drop = np.flatnonzero(rng.random(n) >= amount / r["map_amount"])
    drop = drop[drop > 0]
    m = cv2.dilate(
        np.isin(lbl, drop).astype(np.uint8),
        np.ones((t["dilate"], t["dilate"]), np.uint8),
    )
    m = cv2.GaussianBlur(m.astype(np.float32), (0, 0), t["feather"])
    return (ext * (1 - np.clip(m, 0, 1))[..., None]).astype(np.float32)


def _scatter(rng, counts, masks, tries, r, vary=None):
    """Rows (u, v, d250_mm, aspect, angle, depth), counts[part] of them per part, spread by true skin area with
    a soft minimum gap.

    vary: None, or the size and uneven dials with their rule (``dr``), the clumping field (``cluster``, map px)
    and their own generator (``rng``). It never draws from ``rng``, so at size and uneven 0 the rows are the same
    as without it."""
    s = r["scatter"]
    area, mm = SM.area(), SM.mm_per_map_px()
    size = uneven = 0.0
    if vary is not None:
        size, uneven, dr = vary["size"], vary["uneven"], vary["dr"]
        sz, un = dr["size"], dr["uneven"]
        if uneven > 0:
            area = area * vary["cluster"]
    gap_mm = (
        s["min_gap_mm"] * (1.0 - un["gap"] * uneven) if uneven > 0 else s["min_gap_mm"]
    )
    elong_sd = s["elong_sd"] + un["elong_sd"] * uneven if uneven > 0 else s["elong_sd"]
    elong_max = (
        s["elong_max"] + un["elong_max"] * uneven if uneven > 0 else s["elong_max"]
    )
    lo, hi = s["d250"]
    taken = np.zeros((G.MAP, G.MAP), np.uint8)
    rows = []
    for name, n in counts:
        if n <= 0:
            continue
        w = np.where(masks[name], area, 0.0)
        p = (w / w.sum()).ravel()
        cand = rng.choice(p.size, tries * n, p=p)
        k = 0
        for _ in range(n):
            for _try in range(tries):
                y, x = divmod(int(cand[k]), G.MAP)
                k += 1
                if not taken[y, x]:
                    break
            gap = int(round(gap_mm / mm[y, x]))
            cv2.circle(taken, (x, y), max(gap, 1), 1, -1)
            row = [
                x + rng.uniform(-0.5, 0.5),
                y + rng.uniform(-0.5, 0.5),
                rng.uniform(lo, hi),
                float(
                    np.clip(
                        np.exp(elong_sd * abs(rng.standard_normal())),
                        1.0,
                        elong_max,
                    )
                ),
                rng.uniform(0, np.pi),
                rng.uniform(*s["depth"]),
            ]
            if size < 0:
                row[2] *= 1.0 + size
            elif size > 0:  # a few freckles grow much more than the rest
                t = (row[2] - lo) / (hi - lo)
                row[2] *= 1.0 + size * (sz["grow"] + sz["tail"] * t ** sz["power"])
            if uneven > 0:
                z = vary["rng"].standard_normal()
                row[5] = min(
                    row[5] * np.exp(un["depth_sd"] * uneven * z), un["depth_max"]
                )
            rows.append(tuple(row))
    return np.array(rows, np.float64).reshape(-1, 6)


def _vary(seed, dials, r):
    """The size and uneven dials for _scatter (None at both 0): their rule, the clumping field and a generator
    of their own, both from seed."""
    if not dials or (dials["size"] == 0 and dials["uneven"] <= 0):
        return None
    dr = dial_rule(r)
    rng = np.random.default_rng([seed, 1])
    cluster = None
    if dials["uneven"] > 0:
        un = dr["uneven"]
        mm = float(np.median(SM.mm_per_map_px()[SM.skin_mask() > 0.5]))
        n = cv2.GaussianBlur(
            rng.standard_normal((G.MAP, G.MAP)).astype(np.float32),
            (0, 0),
            un["cluster_mm"] / mm,
        )
        cluster = np.exp(un["cluster"] * dials["uneven"] * n / (n.std() + 1e-9))
    return dict(
        size=dials["size"], uneven=dials["uneven"], dr=dr, cluster=cluster, rng=rng
    )


def nose_marks(seed, nose, r, dials=None):
    """Program freckles on the nose region at nose x the cheek's density / the default (empty at nose 0).
    dials: the layer's freckle_dials (None: as at size and uneven 0)."""
    if nose <= 0:
        return np.zeros((0, 6))
    ns = r["nose_scatter"]
    per_cm2 = ns["cheek_per_cm2"] * nose / r["nose_default"]
    masks, area = SM.nose_part_masks(), SM.area()
    rng = np.random.default_rng(seed)
    counts = [(name, int(round(float(np.where(masks[name], area, 0.0).sum()) * per_cm2 * sh / ns["recall"])))
              for name, sh in ns["part_share"].items()]  # fmt: skip
    return _scatter(rng, counts, masks, ns["tries"], r, _vary(seed, dials, r))


def _labels(marks):
    return np.array([SM.part_of(u, v) for u, v, *_ in marks])


def face_marks(amount, seed, thin_seed, r, dials=None):
    """Program freckles outside the nose region for amounts above the map's own (empty at or below it).
    dials: the layer's freckle_dials (None: as at size and uneven 0)."""
    if amount <= r["map_amount"] + 1e-9:
        return np.zeros((0, 6))
    f = 0.5 * (amount - r["map_amount"]) / (r["half_amount"] - r["map_amount"])
    fs = r["face_scatter"]
    # Append a second pass above the original full face, keeping the first
    # pass and its exclusion mask intact so existing freckles stay put.
    counts = list(fs["counts"].items())
    if f > 1:
        counts += [
            (part, n)
            for part, n in fs["counts"].items()
            if part not in r["nose_scatter"]["part_share"]
        ]
    full = _scatter(
        np.random.default_rng(seed),
        counts,
        SM.part_masks(),
        fs["tries"],
        r,
        _vary(seed, dials, r),
    )
    lab = _labels(full)
    rng = np.random.default_rng(thin_seed)
    if f > 1:
        # Reveal a prefix of a fixed shuffle, so adjusting the amount never
        # moves the additional freckles or changes their drawing order.
        split = sum(fs["counts"].values())
        visible = ~np.isin(lab, list(r["nose_scatter"]["part_share"]))
        original = full[:split][visible[:split]]
        extra = rng.permutation(full[split:][visible[split:]])
        return np.vstack((original, extra[: round((f - 1) * len(extra))]))
    keep = np.zeros(len(full), bool)
    for p, n in fs["counts"].items():
        idx = np.flatnonzero(lab == p)
        keep[rng.choice(idx, min(int(round(f * n)), len(idx)), replace=False)] = True
    kept = full[keep]
    return kept[~np.isin(_labels(kept), list(r["nose_scatter"]["part_share"]))]


def _inv_sqrt(g):
    w, v = np.linalg.eigh(g)
    return v @ np.diag(1 / np.sqrt(w)) @ v.T


def _stamp(D, x, y, S, dep, m, outline=None):
    """A flat-topped disc (picture ellipse S, peak dep) by pixel coverage, then the sharpest blur, into D by max.
    outline: None for a smooth ellipse, or (k, amps, phases) of harmonics that make its radius uneven.
    Returns False, drawing nothing, when its window runs off the picture."""
    Si = np.linalg.inv(S)
    grow = 1.0 + (float(np.sum(outline[1])) if outline is not None else 0.0)
    h = int(np.ceil(grow * np.sqrt(S.diagonal().max()) + 3 * m["psf_px"] + 2))
    x0, y0 = int(round(x)) - h, int(round(y)) - h
    if x0 < 0 or y0 < 0 or x0 + 2 * h + 1 > D.shape[1] or y0 + 2 * h + 1 > D.shape[0]:
        return False  # the mark's window runs off the picture
    ss = m["subsamples"]
    o = (np.arange(ss) + 0.5) / ss - 0.5
    yy, xx = np.mgrid[y0 : y0 + 2 * h + 1, x0 : x0 + 2 * h + 1].astype(np.float64)
    dx = (xx[..., None, None] + o[None, None, None, :]) - x
    dy = (yy[..., None, None] + o[None, None, :, None]) - y
    q = Si[0, 0] * dx * dx + 2 * Si[0, 1] * dx * dy + Si[1, 1] * dy * dy
    lim = 1.0
    if outline is not None:
        th = np.arctan2(dy, dx)
        lim = (1.0 + sum(a * np.cos(k * th + p) for k, a, p in zip(*outline))) ** 2
    g = cv2.GaussianBlur((q <= lim).mean(axis=(2, 3)), (0, 0), m["psf_px"]) * dep
    win = D[y0 : y0 + 2 * h + 1, x0 : x0 + 2 * h + 1]
    np.maximum(win, g.astype(np.float32), out=win)
    return True


def marks_darkness(marks, face, shape, s_face, r, outline=None):
    """Picture-sized drop of program freckles: each a disc of its size in mm, round on the posed 3D skin, blurred
    to the face. outline: None, or (share, seed) to give each mark a ragged outline whose harmonics make up about
    share of its radius. Returns (D, number drawn)."""
    m = r["marks"]
    shapes = [None] * len(marks)
    if outline is not None and outline[0] > 0:
        orng = np.random.default_rng(outline[1])
        k = np.array([2, 3, 4])
        rel = np.array([0.5, 0.3, 0.2]) * outline[0]
        shapes = [
            (k, rel * orng.uniform(0.4, 1.0, 3), orng.uniform(0, 2 * np.pi, 3))
            for _ in marks
        ]
    extra = float(np.sqrt(max(s_face**2 - m["psf_px"] ** 2, 0.0)))
    px_per_mm = face.width / m["face_mm"]
    proj = G.project(marks[:, :2], face, shape)
    ids = G.tri_id()
    D = np.zeros(shape[:2], np.float32)
    n = 0
    for (u, v, d250, asp, ang, dep), (x, y, J, vis), ol in zip(marks, proj, shapes):
        if not vis:
            continue
        ia, ib, ic = G.TRIS[ids[int(round(v)), int(round(u))]]
        M = np.array([G.UV_PX[ib] - G.UV_PX[ia], G.UV_PX[ic] - G.UV_PX[ia]]).T
        A3 = np.array(
            [face.x3[ib] - face.x3[ia], face.x3[ic] - face.x3[ia]]
        ).T @ np.linalg.inv(M)
        Gi = _inv_sqrt(
            A3.T @ A3
        )  # map metric made isotropic in the skin's tangent plane
        rad = d250 * px_per_mm / 2
        Rm = np.array([[np.cos(ang), -np.sin(ang)], [np.sin(ang), np.cos(ang)]])
        C = rad * rad * Gi @ Rm @ np.diag([asp, 1 / asp]) @ Rm.T @ Gi
        n += _stamp(D, x, y, J @ C @ J.T, dep, m, ol)
    if extra > r["extra_blur_min"]:
        D = cv2.GaussianBlur(D, (0, 0), extra)
    return D, n


def picture_skin(img, face, ext_landed, mesh_landed, r):
    """Soft picture skin weight for the part of the grown layer outside the mesh (1 inside the mesh): the
    picture's own skin colour, connected to the face, feathered so nothing lands on hair or background."""
    p = r["picture_skin"]
    lab = cv2.cvtColor(img, cv2.COLOR_BGR2LAB).astype(np.float32)
    sk, _ = G.wrap_fixed("skin", SM.skin_mask(), face, img.shape)
    sample = lab[sk > p["sample_min"]]
    mu = sample.mean(0)
    cov = np.cov(sample.T) + np.eye(3) * p["ridge"]
    d = lab - mu
    d2 = np.einsum("...i,ij,...j->...", d, np.linalg.inv(cov), d)
    cand = ((d2 < p["max_d2"]) & (ext_landed > 0.5)) | (mesh_landed > 0.5)
    cand = cv2.morphologyEx(
        cand.astype(np.uint8), cv2.MORPH_OPEN, np.ones((p["open"], p["open"]), np.uint8)
    )
    _, lbl = cv2.connectedComponents(cand)
    keep = np.isin(lbl, np.unique(lbl[mesh_landed > 0.5])) & (lbl > 0)
    s = max(p["feather"] * face.width, 1.0)
    soft = cv2.GaussianBlur(keep.astype(np.float32), (0, 0), s)
    soft = np.clip(2 * soft - 1, 0, 1)
    return np.where(mesh_landed > 0.5, 1.0, soft).astype(np.float32)


def draw_freckles(img, face, layer, maps, strength, s_face):
    """The freckle layer alone on the picture. maps: {'lab': (1024, 1024, 3), 'ext': (1664, 1664, 3)}."""
    r = layer["draw"]
    seeds = layer["seeds"]
    dials = freckle_dials(layer)
    amount, nose, colour = dials["amount"], dials["nose"], dials["colour"]
    dr = dial_rule(r)
    m = r["marks"]
    tint = freckle_tint(r, colour)
    k = map_scale(maps["lab"], strength, r)
    e = thin_map(maps["ext"], amount, seeds["map_thin"], r) * k
    if (
        colour > 0
    ):  # the map's darkening was tinted at the marks' own colour: move it by the same step
        h0 = np.radians(m["hue_deg"])
        step = np.array(
            [tint[0] + m["chroma"] * np.cos(h0), tint[1] + m["chroma"] * np.sin(h0)],
            np.float32,
        )
        e[..., 1:] += step * np.minimum(e[..., :1], 0.0)
    kk = G.MAP_H / max(float(np.linalg.norm(face.pts[10, :2] - face.pts[152, :2])), 1.0)
    s_size = r["wrap_blur"] * kk if kk > 1.0 else 0.0
    tex = cv2.GaussianBlur(e, (0, 0), s_size) if s_size > 0 else e
    d, landed = G.wrap_ext(tex, G.ExtFace(face), img.shape)
    _, mesh_landed = G.wrap_fixed(
        "ones", np.ones((G.MAP, G.MAP), np.float32), face, img.shape
    )
    d = d * picture_skin(img, face, landed, mesh_landed, r)[..., None]
    s_layer = float(np.hypot(float(layer["map"]["master_blur_map_px"]), s_size) / kk)
    extra = float(np.sqrt(max(s_face**2 - s_layer**2, 0.0)))
    if extra > r["extra_blur_min"]:
        d = cv2.GaussianBlur(d, (0, 0), extra)
    out = add_lab(img, d)
    marks = np.vstack(
        [
            nose_marks(seeds["nose"], nose, r, dials),
            face_marks(amount, seeds["face"], seeds["face_thin"], r, dials),
        ]
    )
    rec = dict(
        map_scale=k,
        map_extra_blur_px=extra,
        program_marks=int(len(marks)),
        program_marks_drawn=0,
    )
    if len(marks):
        marks = marks.copy()
        marks[:, 5] *= strength
        outline = None
        if dials["uneven"] > 0:
            outline = (
                dr["uneven"]["outline"] * dials["uneven"],
                [seeds["nose"], seeds["face"], 2],
            )
        D, n = marks_darkness(marks, face, img.shape, s_face, r, outline)
        out = apply_drop(out, D, tint, m["exponent"])
        rec["program_marks_drawn"] = n
    return out, rec


# ---- moles and blemishes ---------------------------------------------------------------------------------------


def vertex_normals(X):
    """Outward unit normals of the 468 posed vertices (picture px coordinates)."""
    a, b, c = X[G.TRIS[:, 0]], X[G.TRIS[:, 1]], X[G.TRIS[:, 2]]
    tn = np.cross(b - a, c - a)
    n = np.zeros_like(X)
    for k in range(3):
        np.add.at(n, G.TRIS[:, k], tn)
    n /= np.maximum(np.linalg.norm(n, axis=1, keepdims=True), 1e-9)
    if np.mean(np.sum(n * (X - X.mean(0)), 1)) < 0:  # winding gave inward normals
        n = -n
    return n


def _skin_light(img, face, r):
    """The picture's blurred luminance, and the normals and luminance at the face's visible skin vertices."""
    n = vertex_normals(face.X)
    vis = np.zeros(468, bool)
    vis[np.unique(G.TRIS[G.front_facing(face)])] = True
    uv = np.round(G.UV_PX).astype(int)
    skin = SM.mole_skin()[uv[:, 1], uv[:, 0]] >= 0.5
    pts = face.pts[:468]
    H, W = img.shape[:2]
    ri = np.round(pts)  # the pixel each vertex is read at
    inside = (ri[:, 0] >= 0) & (ri[:, 0] < W) & (ri[:, 1] >= 0) & (ri[:, 1] < H)
    sel = vis & skin & inside
    if sel.sum() < 4:
        raise ValueError("too little visible skin in the picture to read its light")
    lum = cv2.GaussianBlur(
        luminance(img), (0, 0), max(face.width / r["light_blur_widths"], 1.0)
    )
    xy = ri[sel].astype(int)
    return lum, n[sel], lum[xy[:, 1], xy[:, 0]].astype(np.float64)


def _fit_light(n, v):
    A = np.column_stack([np.ones(len(v)), n])
    coef, *_ = np.linalg.lstsq(A, v, rcond=None)
    return coef[1:], float(v.mean())


def light(img, face, r):
    """The picture's light on the skin: luminance per unit of surface normal (b) and mean skin luminance."""
    _, n, v = _skin_light(img, face, r)
    return _fit_light(n, v)


def lifted(b, deg):
    """The fitted light b with its "from above" part replaced by its side part turned deg degrees upward (picture
    y points down, so up is negative); the side part's strength is kept."""
    b = np.asarray(b, np.float64).copy()
    t = np.radians(deg)
    bx = b[0]
    b[0], b[1] = bx * np.cos(t), -abs(bx) * np.sin(t)
    return b


def lit_share(lum, x, y, lo, hi):
    """How lit the skin at (x, y) is, 0..1, between the skin's 10th (lo) and 90th (hi) luminance percentiles; 0
    off the picture."""
    xi, yi = int(round(x)), int(round(y))
    if not (0 <= yi < lum.shape[0] and 0 <= xi < lum.shape[1]):
        return 0.0
    return float(np.clip((lum[yi, xi] - lo) / max(hi - lo, 1e-6), 0.0, 1.0))


def grain_at(img, x, y, rho, face_width, lt):
    """The skin's grain round a mark at (x, y) of radius rho px: the std of L* minus its blur in a ring of
    grain_ring radii, measured with the face scaled to grain_face_px wide. NaN when the ring is too small.

    Read on a window round the mark's own pixel, so a whole-px shift of the picture gives the same number."""
    s = lt["grain_face_px"] / max(face_width, 1e-6)
    r0, r1 = lt["grain_ring"]
    half = int(np.ceil((r1 * rho * s + 4 * lt["grain_blur"] + 2) / s))
    xi, yi = int(round(x)), int(round(y))
    H, W = img.shape[:2]
    x0, y0 = max(xi - half, 0), max(yi - half, 0)
    x1, y1 = min(xi + half + 1, W), min(yi + half + 1, H)
    if x1 <= x0 or y1 <= y0:
        return float("nan")
    patch = cv2.resize(
        img[y0:y1, x0:x1],
        None,
        fx=s,
        fy=s,
        interpolation=cv2.INTER_AREA if s < 1 else cv2.INTER_CUBIC,
    )
    lstar = bgr_to_lab(patch)[..., 0].astype(np.float64)
    hp = lstar - cv2.GaussianBlur(lstar, (0, 0), lt["grain_blur"])
    yy, xx = np.mgrid[: hp.shape[0], : hp.shape[1]]
    d = np.hypot(xx - ((x - x0 + 0.5) * s - 0.5), yy - ((y - y0 + 0.5) * s - 0.5))
    ring = (d >= r0 * rho * s) & (d <= r1 * rho * s)
    return float(np.std(hp[ring])) if ring.sum() > 8 else float("nan")


def soft_variation(rec, kind, lt):
    """(d_mm, drop factor, tint, edge factor) of one blemish of a kind the light rule varies, from its seed; None
    for a kind it leaves as it is."""
    p = lt["soft"]
    if rec["kind"] not in p["kinds"]:
        return None

    def lerp(u, lo_hi):
        return lo_hi[0] + u * (lo_hi[1] - lo_hi[0])

    rng = np.random.default_rng(int(rec["seed"]) + p["seed_add"])
    z, u1, u2, u3 = rng.standard_normal(), rng.random(), rng.random(), rng.random()
    d = float(np.clip(rec["d_mm"] * np.exp(p["d_sd"] * z), *p["d_mm"]))
    mode, t = kind["colour"]
    tint = (
        (t[0] * lerp(u2, p["a"]), t[1] + lerp(u3, p["b"])) if mode == "tint" else None
    )
    return d, lerp(u1, p["drop"]), tint, p["edge"]


def relief_gain(T, dark_k):
    """Per-pixel, per-channel multiplier for relief T: the bright side as it is, the dark side scaled per channel
    by dark_k (B, G, R), floored at 0."""
    k = np.asarray(dark_k, np.float32).reshape(1, 1, 3)
    return np.maximum(
        1.0 + np.maximum(T, 0.0)[..., None] + k * np.minimum(T, 0.0)[..., None], 0.0
    )


def mole_shape_record(mole_id, r):
    """A mole's uneven outline and inside, seeded by its id."""
    p = r["shape"]
    seed = int(hashlib.sha256(f"124:{mole_id}".encode()).hexdigest()[:8], 16)
    rng = np.random.default_rng(seed)
    hk = np.array(p["real_harm"])
    hk = (
        hk * p["ragged"] / np.sqrt(np.sum(hk**2) / 2)
    )  # a sum of cosines has std sqrt(sum A^2 / 2)
    phases = [float(x) for x in rng.uniform(0, 2 * np.pi, len(p["k"]))]
    rad = 0.5 * np.sqrt(rng.uniform(0, 1, 2))
    ang = rng.uniform(0, 2 * np.pi, 2)
    return dict(k=list(p["k"]), amps=[p["k2"]] + [float(a) for a in hk], phases=phases,
                centres=[[float(q * np.cos(a)), float(q * np.sin(a))] for q, a in zip(rad, ang)],
                weights=list(p["weights"]), patch_sd=p["patch_sd"], patchy=p["patchy"])  # fmt: skip


def blemish_shape_record(b, r):
    """A blemish's uneven outline and inside, from its own seed and its kind's unevenness."""
    p = r["kinds"][b["kind"]]["level"]
    s = r["shape"]
    rng = np.random.default_rng(int(b["seed"]))
    hk = np.array(s["real_harm"])
    hk = hk * p["ragged"] / np.sqrt(np.sum(hk**2) / 2)
    rad = 0.5 * np.sqrt(rng.uniform(0, 1, 2))
    ang = rng.uniform(0, 2 * np.pi, 2)
    phases = [float(x) for x in rng.uniform(0, 2 * np.pi, len(s["k"]))]
    return dict(k=list(s["k"]), amps=[p["k2"]] + [float(a) for a in hk], phases=phases,
                centres=[[float(q * np.cos(a)), float(q * np.sin(a))] for q, a in zip(rad, ang)],
                weights=list(s["weights"]), patch_sd=s["patch_sd"], patchy=p["patchy"])  # fmt: skip


def _texture(rec, r):
    """The pigment multiplier on the mark's tangent plane, grid [-ext, ext]^2 in radii (mean ~1 inside)."""
    t = r["texture"]
    g = np.linspace(-t["ext"], t["ext"], t["grid"])
    s, tt = np.meshgrid(g, g)
    U = sum(
        w * np.exp(-((s - c[0]) ** 2 + (tt - c[1]) ** 2) / (2 * rec["patch_sd"] ** 2))
        for c, w in zip(rec["centres"], rec["weights"])
    )
    rr = np.hypot(s, tt)
    b = np.minimum((rr / 1.0 * 10).astype(int), 10)
    prof = np.array([U[b == i].mean() for i in range(11)])
    res = U - prof[b]
    inner = rr <= 0.8
    return 1.0 + rec["patchy"] * res / max(res[inner].std(), 1e-9)


def _radius(rec, th):
    return 1.0 + sum(
        a * np.cos(k * th + p) for k, a, p in zip(rec["k"], rec["amps"], rec["phases"])
    )


def _tangent(face, u, v):
    """Tangent plane (e1, e2) of the mesh triangle under (u, v), seen in the picture: 2x2."""
    p = face.X[G.TRIS[G.tri_of(u, v)]]
    e1 = (p[1] - p[0]) / np.linalg.norm(p[1] - p[0])
    n = np.cross(p[1] - p[0], p[2] - p[0])
    n /= np.linalg.norm(n)
    e2 = np.cross(n, e1)
    return np.array([e1[:2], e2[:2]]).T


def mark_layers(marks, face, shape, b, mean, extra, r, proj, skin_px):
    """Pigment drop D (0..1) and relief gain T of round marks on the skin, both picture-sized and blurred by extra.

    marks: dicts with u, v, d_mm, rec (shape record), drop (peak), height (dome / radius), edge (x radius).
    Returns (D, T, per-mark visible flags).
    """
    D = np.zeros(shape[:2], np.float32)
    Tm = np.zeros(shape[:2], np.float32)
    seen = []
    t = r["texture"]
    for m, (x, y, _, vis) in zip(marks, proj):
        if not vis:
            seen.append(False)
            continue
        rec = m["rec"]
        P = _tangent(face, m["u"], m["v"])
        rho = 0.5 * m["d_mm"] * face.px_per_mm  # true radius on the skin, px
        S = rho * rho * P @ P.T
        w, V = np.linalg.eigh(S)
        a = np.sqrt(np.maximum(w, 0))
        grow = 1.0 + sum(rec["amps"])
        h = int(np.ceil(r["window"] * a.max() * grow + r["window_pad"] + 3 * extra))
        x0, y0 = int(round(x)) - h, int(round(y)) - h
        if x0 < 0 or y0 < 0 or x0 + 2 * h + 1 > shape[1] or y0 + 2 * h + 1 > shape[0]:
            seen.append(False)
            continue
        Pi = np.linalg.pinv(P) / max(rho, 1e-6)
        tex = _texture(rec, r)
        k = r["supersample"]
        off = (np.arange(k) + 0.5) / k - 0.5
        g = np.zeros((2 * h + 1, 2 * h + 1))
        dome = np.zeros_like(g)
        yy, xx = np.mgrid[y0 : y0 + 2 * h + 1, x0 : x0 + 2 * h + 1].astype(np.float64)
        for oy in off:
            for ox in off:
                q = np.stack([xx + ox - x, yy + oy - y], -1)
                qa = q @ V
                rr0 = np.sqrt(
                    (qa[..., 0] / max(a[0], 1e-6)) ** 2
                    + (qa[..., 1] / max(a[1], 1e-6)) ** 2
                )
                dome += np.exp(
                    -0.5 * (rr0 / r["dome_sd"]) ** 2
                )  # the relief stays a round dome
                st = q @ Pi.T  # tangent-plane coordinates, radii
                rr = np.hypot(st[..., 0], st[..., 1]) / _radius(
                    rec, np.arctan2(st[..., 1], st[..., 0])
                )
                ij = (
                    (np.clip(st, -t["ext"], t["ext"]) + t["ext"])
                    / (2 * t["ext"])
                    * (t["grid"] - 1)
                )
                mult = map_coordinates(
                    tex, [ij[..., 1].ravel(), ij[..., 0].ravel()], order=1
                ).reshape(rr.shape)
                g += (
                    mult
                    * (1 + (r["centre"] - 1) * np.clip(1 - rr * rr, 0, 1))
                    / (1 + np.exp((rr - 1) / m["edge"]))
                )
        g /= k * k
        dome *= m["height"] * rho / (k * k)
        gy, gx = np.gradient(dome)
        tt = -(b[0] * gx + b[1] * gy) / mean
        if r["psf_px"] > 0:
            g = cv2.GaussianBlur(g, (0, 0), r["psf_px"])
            tt = cv2.GaussianBlur(tt, (0, 0), r["psf_px"])
        sk = skin_px[y0 : y0 + 2 * h + 1, x0 : x0 + 2 * h + 1] >= r["skin_min"]
        g = (
            np.clip(m["drop"] * g / (1 + (r["centre"] - 1) * 0.75), 0, r["max_drop"])
            * sk
        )
        win = D[y0 : y0 + 2 * h + 1, x0 : x0 + 2 * h + 1]
        np.maximum(win, g.astype(np.float32), out=win)
        Tm[y0 : y0 + 2 * h + 1, x0 : x0 + 2 * h + 1] += (tt * sk).astype(np.float32)
        seen.append(True)
    if extra > 0.05:
        D = cv2.GaussianBlur(D, (0, 0), extra)
        Tm = cv2.GaussianBlur(Tm, (0, 0), extra)
    return D, Tm, seen


def target_tint(img, D, gain, red):
    """The tint (da*/dL*, db*/dL*) that puts a mark's core at a colour more colourful than the skin around it."""
    near = D > 0.01 * D.max()
    k = np.ones((3, 3), np.uint8)
    ring = cv2.dilate(near.astype(np.uint8), k, iterations=4).astype(
        bool
    ) & ~cv2.dilate(near.astype(np.uint8), k, iterations=2).astype(bool)
    skin = bgr_to_lab(img[ring]).astype(np.float64).mean(0)
    dL = (skin[0] + 16.0) * (
        (1.0 - float(D.max())) ** (2.2 / 3.0) - 1.0
    )  # core darkening, < 0
    C = float(np.hypot(skin[1], skin[2])) + gain * -dL
    a = skin[1] + red * -dL
    b = float(np.sqrt(max(C * C - a * a, 0.0)))
    return float((a - skin[1]) / dL), float((b - skin[2]) / dL)


def _cover(D, out, img):
    """Where the layer hides the freckles under it: its own drop, kept only where it changed the pixel (a faint
    mark that rounds away must not hide anything, or switching it off would change a pixel it never touched)."""
    c = (
        np.clip(D / max(0.5 * float(D.max()), 1e-6), 0, 1)
        if D.max() > 0
        else np.zeros(D.shape, np.float32)
    )
    return c * (out != img).any(-1)


def _skin_and_proj(marks, face, shape):
    proj = G.project([(m["u"], m["v"]) for m in marks], face, shape)
    skin_px, _ = G.wrap_fixed(
        "mole_skin", np.ascontiguousarray(SM.mole_skin()), face, shape
    )
    return proj, skin_px


def draw_moles(img, face, layer, darkness, s_face):
    """The mole layer alone on the picture, and its cover."""
    r = layer["draw"]
    moles = layer["moles"]
    if not moles:
        return img, np.zeros(img.shape[:2], np.float32), dict(moles_drawn=0)
    b, mean = light(img, face, r)
    extra = float(np.sqrt(max(s_face**2 - r["psf_px"] ** 2, 0.0)))
    marks = [dict(m, rec=mole_shape_record(m["id"], r), drop=darkness * r["reference_drop"], height=r["height"],
                  edge=r["edge"]) for m in moles]  # fmt: skip
    proj, skin_px = _skin_and_proj(marks, face, img.shape)
    D, T, seen = mark_layers(marks, face, img.shape, b, mean, extra, r, proj, skin_px)
    shaded = np.clip(
        np.round(img.astype(np.float32) * (1.0 + T[..., None])), 0, 255
    ).astype(np.uint8)
    out = shaded
    c = r["colour"]
    n, lab = cv2.connectedComponents((D > 0.01 * D.max()).astype(np.uint8))
    for i in range(1, n):  # one target colour per mole, measured on the shaded picture
        Di = np.where(lab == i, D, 0.0).astype(D.dtype)
        out = apply_drop(
            out, Di, target_tint(shaded, Di, c["gain"], c["red"]), r["exponent"]
        )
    return out, _cover(D, out, img), dict(moles_drawn=int(sum(seen)))


def draw_blemishes(img, face, layer, strength, s_face):
    """The blemish layer alone on the picture, and its cover.

    With the rule's ``light`` block, each mark's relief is lit by the fitted side light lifted by lift_deg and
    scaled by how lit its spot is, softened on smooth skin, its bright side cut to a share and its dark side brown,
    and strength fades the relief with the colour. A layer saved without the block draws as it did."""
    r = layer["draw"]
    lt = r.get("light")
    recs = layer["blemishes"]
    zero = np.zeros(img.shape[:2], np.float32)
    if strength <= 0 or not recs:
        return img, zero, dict(blemishes_drawn=0)
    lum, n, v = _skin_light(img, face, r)
    b, mean = _fit_light(n, v)
    var = [None] * len(recs)
    if lt is not None:
        b = lifted(b, lt["lift_deg"])
        lo, hi = np.percentile(v, [10, 90])
        var = [soft_variation(rec, r["kinds"][rec["kind"]], lt) for rec in recs]
        recs = [rec if vv is None else dict(rec, d_mm=vv[0]) for rec, vv in zip(recs, var)]  # fmt: skip
    # Scale after seeded variation so even a red mark at its diameter cap grows.
    scale = layer.get("size_scale", 1.0)
    if scale != 1.0:
        recs = [dict(rec, d_mm=rec["d_mm"] * scale) for rec in recs]
    extra = float(np.sqrt(max(s_face**2 - r["psf_px"] ** 2, 0.0)))
    proj, skin_px = _skin_and_proj(recs, face, img.shape)
    drawn = []
    for rec, pr, vv in zip(recs, proj, var):
        k = r["kinds"][rec["kind"]]
        f, tint, ef = (1.0, None, 1.0) if vv is None else vv[1:]
        bm = b if lt is None else b * lit_share(lum, pr[0], pr[1], lo, hi)
        m = dict(u=rec["u"], v=rec["v"], d_mm=rec["d_mm"], rec=blemish_shape_record(rec, r),
                 drop=k["drop"] * f * strength, height=k["height"], edge=r["edge"] * k["edge"] * ef)  # fmt: skip
        Di, Ti, seen = mark_layers(
            [m], face, img.shape, bm, mean, extra, r, [pr], skin_px
        )
        if not (seen[0] and Di.max() > 0):
            continue
        if lt is not None:
            rho = 0.5 * rec["d_mm"] * face.px_per_mm
            if k["height"] > 0:  # a flat mark has no relief to soften
                g = grain_at(img, pr[0], pr[1], rho, face.width, lt)
                g0, g1 = lt["grain"]
                rb = lt["relief_blur_max"] * float(np.clip((g1 - g) / (g1 - g0), 0, 1)) if np.isfinite(g) else 0.0  # fmt: skip
                if rb > 0:
                    Ti = cv2.GaussianBlur(Ti, (0, 0), rb * rho)
            Ti = np.minimum(Ti, 0.0) + lt["highlight"] * np.maximum(Ti, 0.0)
            Ti = (Ti * strength).astype(np.float32)
        drawn.append((rec, Di, Ti, tint))
    Tt = np.zeros(img.shape[:2], np.float32)
    cover = np.zeros(img.shape[:2], np.float32)
    for _, Di, Ti, _ in drawn:
        Tt += Ti
        np.maximum(
            cover, np.clip(Di / max(0.5 * float(Di.max()), 1e-6), 0, 1), out=cover
        )
    gain = 1.0 + Tt[..., None] if lt is None else relief_gain(Tt, lt["dark_k"])
    out = np.clip(np.round(img.astype(np.float32) * gain), 0, 255).astype(np.uint8)
    for rec, Di, _, tint in drawn:
        if tint is None:
            mode, val = r["kinds"][rec["kind"]]["colour"]
            tint = (
                target_tint(img, Di, val, r["colour"]["red"])
                if mode == "target"
                else tuple(val)
            )
        out = apply_drop(out, Di, tint, r["exponent"])
    return out, cover * (out != img).any(-1), dict(blemishes_drawn=len(drawn))
