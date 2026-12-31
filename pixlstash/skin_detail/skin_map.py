"""Masks and areas on the standard face map: where the skin is, the nose region and its parts, and how much
real skin each map pixel stands for.

All of these depend on the canonical face alone, so each is computed once, on first use.
"""

from __future__ import annotations

import functools

import cv2
import numpy as np

from . import geometry as G
from .geometry import MAP, TRIS, UV_PX, V

FACE_MM = 135.0  # adult face width at the cheekbones (landmarks 234-454), mm
EDGE_ERODE = 40  # map px trimmed from the face outline for the freckle map (the mesh fits worst there)

# Closed landmark loops of the features that are not skin, and how far each is kept clear.
LOOPS = {
    "eye_l": [
        33,
        7,
        163,
        144,
        145,
        153,
        154,
        155,
        133,
        173,
        157,
        158,
        159,
        160,
        161,
        246,
    ],
    "eye_r": [
        263,
        249,
        390,
        373,
        374,
        380,
        381,
        382,
        362,
        398,
        384,
        385,
        386,
        387,
        388,
        466,
    ],
    "brow_l": [70, 63, 105, 66, 107, 55, 65, 52, 53, 46],
    "brow_r": [300, 293, 334, 296, 336, 285, 295, 282, 283, 276],
    "lips": [
        61,
        146,
        91,
        181,
        84,
        17,
        314,
        405,
        321,
        375,
        291,
        409,
        270,
        269,
        267,
        0,
        37,
        39,
        40,
        185,
    ],
    # The inner edge of the lips: the mouth opening, inside "lips".
    "mouth": [
        78,
        95,
        88,
        178,
        87,
        14,
        317,
        402,
        318,
        324,
        308,
        415,
        310,
        311,
        312,
        13,
        82,
        81,
        80,
        191,
    ],
}
FEATURE_PAD = {  # map px (about 0.18 mm each): a thin edge only; the face parser keeps marks off the features
    "eye_l": 4,
    "eye_r": 4,
    "brow_l": 4,
    "brow_r": 4,
    "lips": 4,
    "mouth": 4,
}


def pad_kernel(k):
    """The round kernel that keeps feature k clear by its FEATURE_PAD (a square one made boxy corners)."""
    r = FEATURE_PAD[k]
    return cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * r + 1, 2 * r + 1))


def _frozen(a):
    a.setflags(write=False)
    return a


# The features a freckle layer is cut away from on the map. Not the brows: the mesh's brow outline is wider than
# a real brow and sits off it, and freckles stopped in a bare band about 3 mm round the brows. The face parser
# keeps them off the brow hair itself (NOT_SKIN_CLASSES). Not the lips either, only the mouth opening: on
# freckled faces the spots run up to the lip line and some lie on the lips.
FRECKLE_CUT = ("eye_l", "eye_r", "mouth")


@functools.cache
def skin_mask(edge_erode=EDGE_ERODE, cut=tuple(LOOPS)):
    """1 on skin of the standard face map, 0 on the features in cut and outside the face; soft edges. edge_erode
    0 keeps the band along the outline (moles may sit right up to the jaw and hairline). Blemishes are placed on
    the default, trimmed mask; freckles use freckle_skin."""
    hull = cv2.convexHull(UV_PX.astype(np.float32)).astype(np.int32)
    m = np.zeros((MAP, MAP), np.uint8)
    cv2.fillConvexPoly(m, hull, 1)
    m = cv2.erode(m, np.ones((edge_erode * 2 + 1,) * 2, np.uint8))
    for k, loop in LOOPS.items():
        if k not in cut:
            continue
        f = np.zeros_like(m)
        cv2.fillPoly(f, [UV_PX[loop].astype(np.int32)], 1)
        f = cv2.dilate(f, pad_kernel(k))
        m[f > 0] = 0
    return _frozen(cv2.GaussianBlur(m.astype(np.float32), (0, 0), 6))


def freckle_skin():
    """Where a freckle layer draws on the map: skin_mask with only FRECKLE_CUT cut out."""
    return skin_mask(EDGE_ERODE, FRECKLE_CUT)


def mole_skin():
    """Where moles and blemishes may be drawn: the skin mask with the outline band kept."""
    return skin_mask(0)


@functools.cache
def area():
    """cm² of real skin per map pixel (canonical 3D face scaled to a 135 mm face width)."""
    scale = 13.5 / np.linalg.norm(V[234] - V[454])
    a3 = (
        np.linalg.norm(
            np.cross(V[TRIS[:, 1]] - V[TRIS[:, 0]], V[TRIS[:, 2]] - V[TRIS[:, 0]]),
            axis=1,
        )
        / 2
    )
    a3 *= scale**2
    p = UV_PX
    u, w = p[TRIS[:, 1]] - p[TRIS[:, 0]], p[TRIS[:, 2]] - p[TRIS[:, 0]]
    a2 = np.abs(u[:, 0] * w[:, 1] - u[:, 1] * w[:, 0]) / 2
    out = np.full((MAP, MAP), np.nan, np.float32)
    for t, r in zip(TRIS, a3 / np.maximum(a2, 1e-9)):
        cv2.fillConvexPoly(out, p[t].astype(np.int32), float(r))
    return _frozen(np.nan_to_num(out, nan=float(np.nanmedian(out))))


@functools.cache
def mm_per_map_px():
    """True mm per map px (isotropic approximation)."""
    return _frozen(np.sqrt(area() * 100.0))


# ---- coarse face regions (nearest anchor, mirrored) ------------------------------------------------------------

REGION_MID = 511.5  # the map's left-right mirror line
REGION_ANCHORS = {  # map px; right-side twins are mirrored
    "forehead": [(512, 170), (330, 210)],
    "temple": [(90, 380)],
    "nose": [(511, 410), (512, 539)],
    "cheekbone": [(268, 506)],
    "inner cheek": [(360, 640)],
    "outer cheek": [(140, 600)],
    "upper lip": [(511, 640)],
    "jaw": [(200, 830)],
    "chin": [(511, 900)],
}
REGIONS = list(REGION_ANCHORS)


@functools.cache
def region_map():
    """Map px -> index into REGIONS of the nearest anchor."""
    pts, lab = [], []
    for i, name in enumerate(REGIONS):
        for x, y in REGION_ANCHORS[name]:
            pts += [(x, y), (2 * REGION_MID - x, y)]
            lab += [i, i]
    pts, lab = np.array(pts, np.float32), np.array(lab)
    xx = np.arange(MAP, dtype=np.float32)
    out = np.empty((MAP, MAP), lab.dtype)
    for row in range(MAP):  # one row at a time: the full distance cube is ~300 MB
        y = np.float32(row)
        d = (xx[:, None] - pts[:, 0]) ** 2 + (y - pts[:, 1]) ** 2
        out[row] = lab[d.argmin(-1)]
    return _frozen(out)


# ---- the nose region -------------------------------------------------------------------------------------------

NOSE_LOOP = [
    168,
    417,
    465,
    412,
    343,
    437,
    420,
    429,
    358,
    327,
    326,
    2,
    97,
    98,
    129,
    209,
    198,
    217,
    114,
    188,
    245,
    193,
]
HOLES = [[79, 166, 59, 75, 60, 20, 238, 239], [309, 392, 289, 305, 290, 250, 458, 459]]
# The bottom of the nose, from the tip's lowest row to the upper lip and both wing bases: the "underside" part. The
# mesh's nostrils are not exact, so nothing is cut out for them here: what is dark on the picture is spared when a
# layer is drawn (layers.fade_in_nostrils).
NOSE_BOTTOM = [64, 98, 97, 2, 326, 327, 294, 278, 344, 440, 275, 4, 45, 220, 115, 48]
UNDERSIDE = [239, 238, 20, 242, 141, 94, 370, 462, 250, 458, 459, 457, 274, 1, 44, 237]


def _poly(loop, dilate=0):
    m = np.zeros((MAP, MAP), np.uint8)
    cv2.fillPoly(m, [UV_PX[loop].astype(np.int32)], 1)
    if dilate:
        m = cv2.dilate(m, np.ones((2 * dilate + 1,) * 2, np.uint8))
    return m > 0


@functools.cache
def nose():
    """The nose's skin: bridge, sides, tip and wings, minus the nostril openings and the underside."""
    return _frozen(
        _poly(NOSE_LOOP)
        & ~_poly(HOLES[0], 6)
        & ~_poly(HOLES[1], 6)
        & ~_poly(UNDERSIDE, 2)
    )


@functools.cache
def cheek():
    rm = region_map()
    return _frozen(
        np.isin(rm, [REGIONS.index("cheekbone"), REGIONS.index("inner cheek")])
        & (skin_mask() > 0.5)
        & ~nose()
    )


# ---- named parts (where program freckles go) -------------------------------------------------------------------

PART_MID = float(UV_PX[168, 0])
PART_LOOPS = {  # map-left half; True = midline part, drawn whole
    "bridge": ([168, 351, 419, 248, 281, 5, 51, 3, 196, 122], True),
    "upper side": ([193, 168, 122, 196, 3, 236, 217, 114, 188, 245], False),
    "lower side": ([217, 236, 3, 51, 45, 220, 131, 198], False),
    "tip": ([220, 45, 51, 5, 281, 275, 440, 457, 274, 1, 44, 237], True),
    "wing": ([198, 131, 220, 237, 218, 219, 64, 98, 129, 209], False),
    "under eye": ([245, 244, 233, 232, 231, 230, 119, 120, 121, 47, 114, 188], False),
    "inner cheek": ([114, 47, 121, 120, 100, 101, 36, 203, 129, 209, 198, 217], False),
}
NOSE_ONLY_PARTS = ("bridge", "upper side", "lower side", "tip", "wing")
NOSE_REGION_PARTS = list(PART_LOOPS) + ["underside", "outer cheek"]
EXTRA_PARTS = {"forehead": "forehead", "temple": "temple", "side cheek": "outer cheek", "upper lip": "upper lip",
               "jaw": "jaw", "chin": "chin"}  # fmt: skip
PARTS = NOSE_REGION_PARTS + list(EXTRA_PARTS) + ["cheek rest"]
FOREHEAD_MAX_Y = (
    300  # map px: below this, forehead-anchored skin is inside the eye openings
)


def _fill(loop):
    m = np.zeros((MAP, MAP), np.uint8)
    cv2.fillPoly(m, [np.round(UV_PX[loop]).astype(np.int32)], 1)
    return m > 0


def _mirror(m):
    yy, xx = np.mgrid[0:MAP, 0:MAP].astype(np.float32)
    return (
        cv2.remap(m.astype(np.float32), 2 * PART_MID - xx, yy, cv2.INTER_LINEAR) > 0.5
    )


@functools.cache
def _nose_region_parts():
    out, taken = {}, np.zeros((MAP, MAP), bool)
    for name, (loop, midline) in PART_LOOPS.items():
        m = _fill(loop)
        if not midline:
            m = m | _mirror(m)
        if name in NOSE_ONLY_PARTS:
            m &= nose()
        m &= ~taken  # first listed part wins on shared edges
        out[name] = m
        taken |= m
    under = _poly(NOSE_BOTTOM) & ~taken
    out["underside"] = under
    taken |= under
    out["outer cheek"] = cheek() & ~taken
    return out


@functools.cache
def nose_part_masks():
    """The nose region's parts (bridge ... inner cheek, outer cheek)."""
    return _nose_region_parts()


@functools.cache
def part_masks():
    """The whole face's parts: the nose region's, then the rest of the skin by coarse region."""
    near = _nose_region_parts()
    taken = np.zeros((MAP, MAP), bool)
    for m in near.values():
        taken |= m
    skin = skin_mask() > 0.5
    rm = region_map()
    out = dict(near)
    for name, reg in EXTRA_PARTS.items():
        out[name] = skin & ~taken & (rm == REGIONS.index(reg))
    out["forehead"] &= np.arange(MAP)[:, None] < FOREHEAD_MAX_Y
    out["cheek rest"] = (
        skin
        & ~taken
        & np.isin(rm, [REGIONS.index(r) for r in ("nose", "cheekbone", "inner cheek")])
    )
    return out


@functools.cache
def part_label():
    lab = np.full((MAP, MAP), -1, np.int16)
    for i, n in enumerate(PARTS):
        lab[part_masks()[n]] = i
    return _frozen(lab)


def part_of(x, y):
    """Part name of a map point ('' outside every part)."""
    i = int(
        part_label()[
            int(np.clip(round(y), 0, MAP - 1)), int(np.clip(round(x), 0, MAP - 1))
        ]
    )
    return PARTS[i] if i >= 0 else ""


EXT_KNOWN = 0.95  # inside the mesh where the skin mask is at least this, the extension weight is the skin mask
# Under the chin the reach fades from the jaw to nothing over CHIN_REACH x MAP_H, where the jaw's own shadow hides
# it: reaching a third of the way down the neck, the map, the haze and the outer freckles stopped in a line there,
# and faded over the whole neck their fine texture still showed. The change from the sides' fade to this one takes
# CHIN_BLEND x MAP_H of rows, ending at the chin.
CHIN_REACH = 0.06
CHIN_BLEND = 0.17


@functools.cache
def _oval_distance():
    """Padded map: (inside the mesh's outline, map px to the outline)."""
    N, P = G.EXT_N, G.PAD
    old = np.zeros((N, N), np.uint8)
    cv2.fillPoly(old, [(UV_PX[G.OVAL] + P).astype(np.int32)], 1)
    d = cv2.distanceTransform((1 - old).astype(np.uint8), cv2.DIST_L2, 5)
    return old > 0, d


@functools.cache
def map_weight(cut=tuple(LOOPS)):
    """How far a stored freckle map reaches, on the padded map (EXT_N square, map px + PAD), as it was made: the
    skin mask inside the mesh; past it a fade over the grown rings, whole to EXT_FADE_START of EXT_REACH and gone at
    EXT_REACH, with the features in cut cut out (idea 113). build.generate's weight, with every feature cut: the
    stored maps keep it, and chin_taper is laid over them when they are drawn."""
    N, P = G.EXT_N, G.PAD
    ext = np.zeros((N, N), np.uint8)
    cv2.fillPoly(
        ext, [G.EXT_UV[468 + (G.EXT_K - 1) * len(G.OVAL) :].astype(np.int32)], 1
    )
    _, d = _oval_distance()
    span = (1 - G.EXT_FADE_START) * G.EXT_REACH * G.MAP_H
    fade = np.clip((G.EXT_REACH * G.MAP_H - d) / span, 0, 1).astype(np.float32)
    feat = np.zeros((N, N), np.uint8)
    for k in cut:
        f = np.zeros_like(feat)
        cv2.fillPoly(f, [(UV_PX[LOOPS[k]] + P).astype(np.int32)], 1)
        feat |= cv2.dilate(f, pad_kernel(k))
    feat = feat > 0
    skin = np.zeros((N, N), np.float32)
    skin[P : P + MAP, P : P + MAP] = skin_mask(EDGE_ERODE, cut)
    soft_feat = cv2.GaussianBlur((~feat).astype(np.float32), (0, 0), 6)
    w = np.where(skin > EXT_KNOWN, skin, soft_feat * fade * ((ext > 0) & ~feat))
    return _frozen(w.astype(np.float32))


@functools.cache
def chin_taper():
    """The share of map_weight kept, on the padded map: 1 but under the chin, where the reach fades linearly from
    the mesh's outline to 0 at CHIN_REACH x MAP_H (blended in over CHIN_BLEND x MAP_H of rows above the chin)."""
    inside, d = _oval_distance()
    w = map_weight()
    reach = CHIN_REACH * G.MAP_H
    linear = np.clip((reach - d) / reach, 0, 1)
    kept = np.where(w > 1e-6, np.minimum(w, linear) / np.maximum(w, 1e-6), 1.0)
    blend = CHIN_BLEND * G.MAP_H
    chin = float(UV_PX[152, 1]) + G.PAD
    below = np.clip((np.arange(G.EXT_N)[:, None] - (chin - blend)) / blend, 0, 1)
    taper = np.where(inside, 1.0, 1.0 - below * (1.0 - kept))
    return _frozen(taper.astype(np.float32))


@functools.cache
def extension_weight():
    """How far a freckle layer reaches when drawn: map_weight with only FRECKLE_CUT cut out, and chin_taper. The
    haze and the outer freckles reach this far, above the mesh and below it alike; the stored map reaches as far
    as it was made (round the brows too) and is tapered under the chin as it is drawn."""
    return _frozen((map_weight(FRECKLE_CUT) * chin_taper()).astype(np.float32))
