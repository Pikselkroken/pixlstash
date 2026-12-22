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
import functools
import hashlib
import json

import cv2
import numpy as np
from scipy.ndimage import map_coordinates
from scipy.special import ndtri

from . import geometry as G
from . import skin_map as SM
from .colour import (
    FACE_BLUR,
    NoSkinLightError,
    add_lab,
    apply_drop,
    bgr_to_lab,
    lab_to_bgr255,
    luminance,
)

KINDS = ("freckles", "moles", "blemishes")

# ---- the drawing rules (stored in each layer's ``draw`` entry) -------------------------------------------------

FRECKLE_RULE = dict(
    reference_strength=0.8987,  # mean |dL*| on map skin the strength dial scales to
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
    # A saved layer keeps the ranges it was made with; they were d250 [1.1, 1.5] mm and depth [0.10, 0.15], which
    # drew every freckle alike.
    scatter=dict(
        d250=[0.3, 2.5],
        depth=[0.03, 0.28],
        min_gap_mm=2.5,
        elong_sd=0.2,
        elong_max=1.6,
    ),
    nose_scatter=dict(
        cheek_per_cm2=0.63,
        recall=0.82,
        tries=20,
        part_share={  # measured on real faces, against the outer cheek (research: freckles measured on real faces)
            "bridge": 1.10,
            "upper side": 1.01,
            "lower side": 0.88,
            "tip": 0.80,
            "wing": 0.50,
            "under eye": 1.20,
            "inner cheek": 1.26,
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
    # Program freckles outside the nose dial gather toward the middle of the face (research idea 64). The weight w
    # is a Gaussian of the distance from the nose's middle (map vertex ``vertex``): sx_mm sideways, sy_mm up and
    # down. A pool of pool_f x face_scatter's full count is scattered over every face part by skin area x w, in a
    # weighted random order; an amount takes as many from its front as face_scatter's counts would. A layer saved
    # without this entry draws by face_scatter's fixed counts per part.
    centre=dict(vertex=197, sx_mm=40.0, sy_mm=90.0, pool_f=2.0),
    # Measured on real faces (research: 44,288 freckles on 100 photos of 87 people). density: where freckles sit,
    # relative to the face's mean, as circular harmonics around the nose tip (map vertex ``vertex``): the sum over
    # radii r_j and harmonics m of coef x exp(-(r - r_j)^2 / 2 sigma^2) x cos(m theta), r in mm on the face, theta
    # from straight up (cosines only: the face is folded left onto right). It replaces the centre rule's Gaussian
    # as the program freckles' weight; past hold_mm it keeps its value there. size_t: each program freckle's size sits at t of the way from the Size
    # range's low end to its high end in log mm, t a normal (mean, sd) cut to 0..1, so most are small and a few
    # large, as measured (a quarter over 1 mm). A layer saved without this entry draws as before it.
    measured=dict(
        density=dict(
            vertex=4,
            radii_mm=[0.0, 15.0, 30.0, 45.0, 60.0, 75.0, 90.0],
            sigma_mm=9.0,
            harmonics=5,
            hold_mm=75.0,
            coef=[
                -0.7435,
                2.7990,
                -2.4132,
                1.0219,
                -0.1533,
                0.7965,
                -0.2796,
                1.1139,
                0.0302,
                -0.2402,
                0.8588,
                0.1746,
                -0.7647,
                -0.4663,
                0.0768,
                0.6809,
                0.0199,
                0.0247,
                0.0334,
                0.2441,
                0.5360,
                -0.1767,
                -0.2198,
                0.1969,
                0.1358,
                0.7084,
                0.3926,
                0.1728,
                -0.0322,
                0.1973,
                0.3020,
                -0.7827,
                -0.3820,
                -0.2070,
                -0.5008,
            ],
        ),
        size_t=[0.3, 0.4],
    ),  # fmt: skip
    # The bottom of the nose, its own part (skin_map.nose_part_masks): the density there as a share of the face's mean
    # (_density_field) and the nose dial's share against the outer cheek (nose_marks), both measured with the density
    # above. A layer saved without this entry keeps NOSE_DENSITY and UNDERSIDE_SHARE, the first study's.
    underside=dict(density=0.59, share=0.52),
    # Freckles on the nose, so that the study's detector finds as many on our faces as on real ones. It misses many
    # there, on both: the nose catches the light and its sides turn away. density: the measured density times this, per
    # part (_density_field, nose_marks). size: a nose freckle's size against the face's other freckles. by_skin: the
    # share of the map's darkening that follows the skin's own lightness, as a program freckle's does; a fixed L* step
    # fades on the bright nose. A layer saved without this entry draws as before it.
    nose_fit=dict(
        density={
            "bridge": 1.05,
            "upper side": 1.25,
            "lower side": 1.25,
            "tip": 1.0,
            "wing": 1.0,
        },
        size={
            "bridge": 1.18,
            "upper side": 1.18,
            "lower side": 1.18,
            "tip": 1.0,
            "wing": 1.1,
        },
        by_skin=1.0,
    ),
    # The share of the darkness log-normal drawn: everything below this percentile, so none is darker than the Darkness
    # setting's top end. The few past it, up to three times as dark, stood out from the rest and were three times as
    # many as on real faces. A layer saved without this entry draws them as before it.
    depth_top=0.95,
    # How much of their colour freckles gain on a skin tone: the share of the dial's tint at five base tones (the
    # face's median L*, face_tone), linear between them and level past the ends. Measured on 93 people: from about
    # L* 55 up freckles gain the same colour per unit of darkening, and below it less and less, down to none at 40,
    # where they are only darker than the skin. Size, darkness and place do not change with the tone, so nothing
    # else is read from it. A layer saved without this entry draws the same tint on every skin.
    tone=dict(skin_l=[40.0, 45.0, 50.0, 55.0, 60.0], colour=[0.0, 0.2, 0.5, 0.9, 1.0]),
    # The haze between freckles on a heavily freckled face: a mottle of mottle_mm blobs and specks of speck_mm
    # (the speck_share of the face above a noise's cut), darkening L* by mottle_l and speck_l per noise sd on a
    # face at the top amount, less in proportion below it. It only darkens, lies where the measured density puts
    # freckles and carries the face's colour (at the colour dial's value colour): measured against the skin
    # next to them, real freckles shift colour about half as much per unit of darkening as against the face's
    # skin as a whole. Under it the skin gains texture, lighter and darker a little: a noise of texture_mm with an
    # L* sd of texture_l at the top amount (our pictures' skin is about half as textured as real skin's median).
    # A layer saved without this entry draws as before it.
    haze=dict(
        mottle_mm=1.5,
        mottle_l=3.0,
        speck_mm=0.4,
        speck_l=5.0,
        speck_share=0.15,
        colour=0.4,
        texture_mm=0.8,
        texture_l=0.8,
    ),
    # Freckles bunch as on real faces without moving the measured density: no minimum gap (min_gap_mm, in place
    # of scatter's) and the uneven dial's clumping field at cluster and cluster_mm (in place of its rule's),
    # divided by its own mean over spread_mm. A layer saved without this entry draws as before it.
    bunch=dict(min_gap_mm=0.0, cluster=3.0, cluster_mm=2.0, spread_mm=6.0),
    # Every freckle fades out just below the character's hairline (research idea 66), and none lands on hair. The
    # face parser's hair (classes) gives the hairline: per central map column (|u - 511.5| <= columns) the lowest
    # map row of hair above the brows' row - brow_gap, median over the columns (at least min_columns of min_px
    # pixels each). The keep share is 1 below HAIRLINE_FADE_START of the way from the brows to the hairline and
    # falls by a half cosine to 0 at it (the stored fade_start is no longer read). Outer freckles are added past
    # the mesh's skin (outer_marks). Hair is kept clear, feathered by feather x the face's width. A layer saved
    # without this entry draws as before it.
    hairline=dict(
        classes=[17, 18],
        brow_vertices=[66, 105, 107, 296, 334, 336],
        brow_gap=40.0,
        columns=150.0,
        min_columns=10,
        min_px=5,
        fade_start=0.9,
        top_row=150.0,
        tries=40,
        feather=0.01,
        seeds=[66, 661, 662],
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
        colour=dict(chroma=0.85, hue_deg=48.0),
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
# Amount 1.96 doubles the program freckles of the original full face (1.10); past it a second pool adds more, up to
# 40: densely freckled real faces hold about 12 dark freckles per cm2, which takes over 30 (_centre_marks). A layer
# saved before the measured entry sized that pool for 4.0 (LEGACY_AMOUNT_TOP).
FRECKLE_LIMITS = {
    "amount": (0.0, 80.0, 7.7),
    "nose": (0.0, 2.0, 0.3),
    "size": (-0.6, 1.0, 0.4),
    "uneven": (0.0, 1.0, 0.0),
    "colour": (0.0, 2.5, 0.6),
    "paler": (0.0, 1.0, 0.0),
    "edges": (0.0, 1.0, 0.4),
}
# The amount a layer saved before the measured entry sized its second pool for: its freckles stay where they were.
LEGACY_AMOUNT_TOP = 4.0
# The size dial grows a freckle by at most this factor. Past it, the largest few read as flat ovals. A code limit,
# not a stored number, so it holds for saved layers too.
MAX_GROWTH = 2.0
# The face parser's classes that are not skin (CelebAMask-HQ): background, eyes, glasses, earring, mouth (the
# inside: teeth and tongue), necklace, clothes, hair and hat. Freckles are kept off them; skin, nose, ears, neck,
# brows and lips keep them: real freckles carry on under the brows and show between the hairs (fade_on_brow_hair
# keeps the hairs themselves), and run up to the lip line and onto the lips.
NOT_SKIN_CLASSES = [0, 4, 5, 6, 9, 11, 15, 16, 17, 18]
SKIN_FEATHER = (
    0.01  # x the face's width: how far freckles fade in from where the skin ends
)


# Every program freckle's look (freckle_look). Its outline is uneven by EDGE_BASE of its radius before the uneven
# dial adds its share, spread over HARMONICS with weight 1 / k: the first makes it lopsided. Its edge is then
# frayed by EDGE_NOISE x a noise of OCTAVES (sigma as a share of its radius, weight) and softened over EDGE_SOFT of
# its radius; its depth is mottled by MOTTLE x another such noise. Its colour's strength is scaled log-uniformly
# within CHROMA and its hue turned within +-HUE_DEG.
EDGE_BASE = 0.12
HARMONICS = np.arange(1, 13)
OCTAVES = ((0.5, 1.0), (0.2, 0.6), (0.08, 0.35))
EDGE_NOISE = 0.3
EDGE_SOFT = 0.12
MOTTLE = 0.25
CHROMA = (0.6, 1.6)
HUE_DEG = 12.0
# A freckle's colour levels off as it darkens: real freckles (34 photos, against the skin next to them) gain
# colour at about 0.56 per unit of darkening while faint and 0.35 at their darkest, a chroma of 1.9 at 3.8 L*
# darker and 5.2 at 16.9 L*. Their colour follows knee x (1 - exp(-dL / knee)) at this knee.
COLOUR_KNEE_L = 7.5
LOOK_SEED = 125  # a look's generator when the layer gives none
# The edges dial's (EDGE_NOISE, EDGE_SOFT, MOTTLE) at 0 (smooth, soft-edged, even), 0.5 (the numbers above) and 1
# (frayed, crisp); linear between them.
EDGE_ENDS = ((0.15, 0.22, 0.15), (EDGE_NOISE, EDGE_SOFT, MOTTLE), (0.45, 0.06, 0.25))


def edge_look(edges):
    """(fray, softness, mottle) of the edges dial."""
    i, t = (0, edges / 0.5) if edges <= 0.5 else (1, (edges - 0.5) / 0.5)
    a, b = EDGE_ENDS[i], EDGE_ENDS[i + 1]
    return tuple(x + (y - x) * t for x, y in zip(a, b))


def paler_depth(marks, paler, r):
    """marks with each one's depth scaled by (its size / the middle of the layer's sizes) ** -paler: at 1 a freckle
    twice the middle size is half as dark, one half the size twice as dark; 0 leaves them as they are. None is made
    darker than the Darkness slider's top: a tiny one at the far end of the sizes would otherwise pass a full drop."""
    if paler <= 0 or not len(marks):
        return marks
    ref = float(np.sqrt(np.prod(r["scatter"]["d250"])))
    out = marks.copy()
    scaled = out[:, 5] * (np.maximum(out[:, 2], 1e-3) / ref) ** -paler
    out[:, 5] = np.minimum(scaled, np.maximum(out[:, 5], FRECKLE_RANGES["darkness"][1]))
    return out


def freckle_look(rng, share, colours=(0.0, 0.0)):
    """One program freckle's (harmonics, amplitudes, phases, noise seed, chroma, hue, colour)."""
    return freckle_looks(rng, 1, share, colours)[0]


def freckle_looks(rng, n, share, colours=(0.0, 0.0)):
    """n program freckles' looks, freckle_look's tuples, from one row of rng's draws each: the first k of n are
    the k a call for k gives. Each one's colour (the colour dial's scale) lies between colours' ends."""
    K = len(HARMONICS)
    u = rng.random((n, 2 * K + 4))
    w = (0.3 + 0.7 * u[:, :K]) / HARMONICS
    amps = (EDGE_BASE + share) * w / w.sum(1, keepdims=True)
    phases = 2 * np.pi * u[:, K : 2 * K]
    seeds = (u[:, 2 * K] * 2**31).astype(np.int64)
    lc = np.log(CHROMA)
    chroma = np.exp(lc[0] + (lc[1] - lc[0]) * u[:, 2 * K + 1])
    hue = HUE_DEG * (2 * u[:, 2 * K + 2] - 1)
    lo, hi = colours
    colour = lo + max(hi - lo, 0.0) * u[:, 2 * K + 3]
    return [
        (
            HARMONICS,
            amps[i],
            phases[i],
            int(seeds[i]),
            float(chroma[i]),
            float(hue[i]),
            float(colour[i]),
        )
        for i in range(n)
    ]


def colour_fields(shape, colour):
    """The (chroma, hue, colour) fields marks_darkness fills: neutral, at the layer's colour."""
    return (
        np.ones(shape[:2], np.float32),
        np.zeros(shape[:2], np.float32),
        np.full(shape[:2], colour, np.float32),
    )


def fields_drop(out, D, r, exponent, F, tone=1.0):
    """apply_drop of D with each freckle's own tint: the layer's at its colour, scaled and turned. tone: the share
    of that colour the skin's tone gives (tone_colour)."""
    return apply_drop(
        out, D, freckle_tint(r, F[2], tone), exponent, F[0], F[1], COLOUR_KNEE_L
    )


def fractal_noise(rng, shape, r_px):
    """A smooth noise of OCTAVES at radius r_px, sd 1."""
    n = np.zeros(shape, np.float32)
    for sigma, weight in OCTAVES:
        o = cv2.GaussianBlur(
            rng.standard_normal(shape).astype(np.float32),
            (0, 0),
            max(sigma * r_px, 0.6),
        )
        n += weight * o / max(float(o.std()), 1e-6)
    return n / max(float(n.std()), 1e-6)


def grown(d250, size, t, sz):
    """A program freckle's d250 at the size dial: shrunk by size below 0; above it grown by size x (grow + tail x
    t^power), t its place in d250's range, and by at most MAX_GROWTH."""
    if size < 0:
        return d250 * (1.0 + size)
    if size > 0:
        return d250 * np.minimum(
            1.0 + size * (sz["grow"] + sz["tail"] * np.asarray(t) ** sz["power"]),
            MAX_GROWTH,
        )
    return d250


# Every layer fades out in the nostrils' dark. At the bottom of the nose (skin_map.NOSE_BOTTOM, widened by pad x the
# face width) a pixel keeps its change by (L* / lit - dark) / (light - dark), clipped to 0..1 and blurred by blur
# px, where lit is the skin's L* around it (a grey closing over a disc of span x the face width, wider than a
# nostril): an opening's dark core keeps the picture as it was, skin keeps the layer whole, and broad shading,
# which is about as dark as the skin around it, is left alone. Only what is dark on the picture is spared, since the
# mesh's nostrils are not exact.
NOSTRIL_FADE = dict(pad=0.015, span=0.1, dark=0.25, light=0.4, blur=1.0)


def fade_in_nostrils(img, out, face):
    """out, blended back towards img where the bottom of the nose is dark on img (NOSTRIL_FADE)."""
    f = NOSTRIL_FADE
    poly = face.pts[SM.NOSE_BOTTOM]
    pad = max(int(round(f["pad"] * face.width)), 1)
    h, w = img.shape[:2]
    x0, y0 = np.maximum(np.floor(poly.min(0)).astype(int) - 2 * pad, 0)
    x1, y1 = np.minimum(np.ceil(poly.max(0)).astype(int) + 2 * pad + 1, [w, h])
    if x1 - x0 < 3 or y1 - y0 < 3:
        return out
    region = np.zeros((y1 - y0, x1 - x0), np.uint8)
    cv2.fillPoly(region, [np.round(poly - [x0, y0]).astype(np.int32)], 1)
    region = (
        cv2.dilate(
            region, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * pad + 1,) * 2)
        )
        > 0
    )
    if region.sum() < 20:
        return out
    crop = img[y0:y1, x0:x1]
    L = cv2.cvtColor(crop, cv2.COLOR_BGR2LAB)[..., 0].astype(np.float32)
    k = max(int(round(f["span"] * face.width)) | 1, 3)
    lit = cv2.morphologyEx(
        L, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k))
    )
    keep = np.clip(
        (L / np.maximum(lit, 1.0) - f["dark"]) / (f["light"] - f["dark"]), 0.0, 1.0
    )
    keep = np.where(region, keep, 1.0).astype(np.float32)
    keep = cv2.GaussianBlur(keep, (0, 0), f["blur"])[..., None]
    res = np.array(out, copy=True)
    blend = (
        crop.astype(np.float32) * (1.0 - keep)
        + out[y0:y1, x0:x1].astype(np.float32) * keep
    )
    res[y0:y1, x0:x1] = np.clip(np.round(blend), 0, 255).astype(np.uint8)
    return res


# Freckles carry on under the brows, between the hairs. Over each brow (its mesh outline widened by pad x the face's
# width) a pixel keeps its change by (L* / lit - dark) / (light - dark), clipped to 0..1 and blurred by blur px,
# where lit is the skin's L* around the brow (a grey closing over span x the face's width, wider than a brow): a
# hair, much darker than the skin, keeps the picture as it was (widened by a px, as hairs are 1-3 px wide), and the
# skin between the hairs takes the freckles.
BROW_FADE = dict(pad=0.03, span=0.15, dark=0.6, light=0.85, blur=0.5)


def fade_on_brow_hair(img, out, face):
    """out, blended back towards img on the brows' hairs (BROW_FADE), so freckles show only between them."""
    f = BROW_FADE
    pad = max(int(round(f["pad"] * face.width)), 1)
    k = max(int(round(f["span"] * face.width)) | 1, 3)
    h, w = img.shape[:2]
    res = None
    for name in ("brow_l", "brow_r"):
        poly = face.pts[SM.LOOPS[name], :2]
        x0, y0 = np.maximum(np.floor(poly.min(0)).astype(int) - pad - k, 0)
        x1, y1 = np.minimum(np.ceil(poly.max(0)).astype(int) + pad + k + 1, [w, h])
        if x1 - x0 < 3 or y1 - y0 < 3:
            continue
        region = np.zeros((y1 - y0, x1 - x0), np.uint8)
        cv2.fillPoly(region, [np.round(poly - [x0, y0]).astype(np.int32)], 1)
        region = (
            cv2.dilate(
                region, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * pad + 1,) * 2)
            )
            > 0
        )
        if region.sum() < 20:
            continue
        crop = img[y0:y1, x0:x1]
        L = cv2.cvtColor(crop, cv2.COLOR_BGR2LAB)[..., 0].astype(np.float32)
        lit = cv2.morphologyEx(
            L, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k))
        )
        keep = np.clip(
            (L / np.maximum(lit, 1.0) - f["dark"]) / (f["light"] - f["dark"]), 0.0, 1.0
        )
        keep = np.where(region, keep, 1.0).astype(np.float32)
        # A hair is 1-3 px wide: the skin beside it must not bleed the freckles back onto it through the blur.
        keep = cv2.erode(keep, np.ones((3, 3), np.uint8))
        keep = cv2.GaussianBlur(keep, (0, 0), f["blur"])[..., None]
        if res is None:
            res = np.array(out, copy=True)
        cur = res[y0:y1, x0:x1].astype(np.float32)
        res[y0:y1, x0:x1] = np.clip(
            np.round(crop.astype(np.float32) * (1.0 - keep) + cur * keep), 0, 255
        ).astype(np.uint8)
    return out if res is None else res


def keep_on_skin(img, out, not_skin, face):
    """out, with img put back where the face parser sees no skin, feathered by SKIN_FEATHER x the face's width."""
    c = hair_clear(not_skin, face, dict(feather=SKIN_FEATHER))[..., None]
    return np.clip(np.round(img * (1.0 - c) + out * c), 0, 255).astype(np.uint8)


# The freckle layer's two-ended sliders, [min, max, (low end, high end) by default]. Each program freckle takes its
# own size in mm (log-uniformly), darkness (its peak drop) and colour (the colour dial's scale) between the ends. A
# layer saved without them draws by its rule's d250 and depth ranges, the size dial and the colour dial.
FRECKLE_RANGES = {
    "sizes_mm": (0.2, 5.0, (0.31, 1.15)),
    "darkness": (0.0, 0.4, (0.0115, 0.127)),
    "colours": (0.0, 2.5, (0.47, 1.8)),
}


# Three looks drawn from a photo of intense freckles. Full was fitted to it at Amount 25 with a detector that sees
# a freckle's colour as well as its darkening (the study's saw darkening only, and missed the faint orange ones):
# sizes, strength and how much the strength varies, then by eye its largest freckles 60 % and then 120 % of the fit,
# its darkness 90 % then 110 %, its sizes 115 %. Medium is the same look at Amount 12, sizes 110 %; Subtle is halfway
# from the old Subtle to Medium (sizes and darkness on a log scale). None clumps: the clumping drew a repeating
# pattern of patches. Subtle is the defaults above. The editor shows them as buttons with Custom; they set the dials,
# nothing is stored.
FRECKLE_PRESETS = {
    "subtle": dict(
        amount=7.7,
        sizes_mm=[0.31, 1.15],
        darkness=[0.0115, 0.127],
        colours=[0.47, 1.8],
        edges=0.4,
    ),
    "medium": dict(
        amount=12.0,
        sizes_mm=[0.43, 2.68],
        darkness=[0.0145, 0.121],
        colours=[0.63, 2.5],
        edges=0.3,
    ),
    "full": dict(
        amount=25.0,
        sizes_mm=[0.45, 2.81],
        darkness=[0.0145, 0.121],
        colours=[0.63, 2.5],
        edges=0.3,
    ),
}
for _preset in FRECKLE_PRESETS.values():
    _preset.update(nose=0.3, uneven=0.0, paler=0.0)


def ranged_rule(layer):
    """The layer's drawing rule with its sizes_mm and darkness ends, where it has them, as the program freckles'
    d250 and depth ranges."""
    r = layer["draw"]
    sizes, dark = layer.get("sizes_mm"), layer.get("darkness")
    if sizes is None and dark is None:
        return r
    s = dict(r["scatter"])
    if sizes is not None:
        s["d250"] = [float(sizes[0]), float(sizes[1])]
    if dark is not None:
        s["depth"] = [float(dark[0]), float(dark[1])]
    return dict(r, scatter=s)


def freckle_ranges(layer):
    """A freckle layer's three slider ends; for one saved without them, the ends it draws between today."""
    r, dials = layer["draw"], freckle_dials(layer)
    lo, hi = r["scatter"]["d250"]
    sz, size = dial_rule(r)["size"], dials["size"]
    small = lo * (1 + size) if size < 0 else lo * min(1 + size * sz["grow"], MAX_GROWTH)
    large = grown(hi, size, 1.0, sz)
    today = {
        "sizes_mm": [small, large],
        "darkness": list(r["scatter"]["depth"]),
        "colours": [dials["colour"], dials["colour"]],
    }
    out = {}
    for k, (a, b, _) in FRECKLE_RANGES.items():
        v = layer.get(k, today[k])
        out[k] = [float(np.clip(v[0], a, b)), float(np.clip(v[1], a, b))]
    return out


# A freckle layer saved before a dial existed draws as that dial at this value: exactly as it did then.
FRECKLE_LEGACY = {"size": 0.0, "uneven": 0.0, "colour": 0.0, "paler": 0.0, "edges": 0.5}
# Light angle is its light rule's lift_deg (none on a layer saved before the rule).
BLEMISH_LIMITS = {"light_angle": (0.0, 40.0, 20.0), "size_scale": (1.0, 1.75, 1.0)}
MAX_MOLES = 3
MAX_BLEMISHES = 40


def default_rule(kind):
    return copy.deepcopy(RULES[kind])


def freckle_dials(layer):
    """A freckle layer's dials, with FRECKLE_LEGACY's value for one it was saved without (None if missing)."""
    out = {k: layer.get(k, FRECKLE_LEGACY.get(k)) for k in FRECKLE_LIMITS}
    if layer.get("sizes_mm") is not None:
        out["size"] = 0.0  # the ends are the sizes; the size dial no longer grows them
    if layer.get("colours") is not None:
        out["colour"] = float(np.mean(layer["colours"]))
    return out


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


def freckle_tint(r, colour, tone=1.0):
    """The freckles' (da*/dL*, db*/dL*) at a colour dial value (a number or an array): from the marks' chroma and
    hue at 0 towards the dial rule's at 1, times the skin tone's share of it (tone_colour)."""
    m, dr = r["marks"], dial_rule(r)["colour"]
    chroma = tone * (m["chroma"] + colour * (dr["chroma"] - m["chroma"]))
    hue = np.radians(m["hue_deg"] + colour * (dr["hue_deg"] - m["hue_deg"]))
    return (-chroma * np.cos(hue), -chroma * np.sin(hue))


def tone_colour(r, skin_l):
    """The share of their colour freckles gain on skin of this L* by the rule's tone entry (1 without one)."""
    if "tone" not in r or not np.isfinite(skin_l):
        return 1.0
    return float(np.interp(skin_l, r["tone"]["skin_l"], r["tone"]["colour"]))


# What a colour swatch shows: a freckle's core darkened by SWATCH_DROP on a light skin (CIELAB). The darkening is
# deeper than most freckles' so the colour reads at swatch size.
SWATCH_SKIN_LAB = (72.0, 13.0, 17.0)
SWATCH_DROP = 0.3


def freckle_swatches(r, top=1.0):
    """'#rrggbb' of a freckle on SWATCH_SKIN_LAB at every 0.01 step of the colour dial from 0 to top, drawn with
    the rule r's own numbers, for the colour slider's mark."""
    n = int(round(top * 100)) + 1
    skin = lab_to_bgr255(np.tile(np.asarray(SWATCH_SKIN_LAB, np.float64), (1, n, 1)))
    skin = np.clip(np.round(skin), 0, 255).astype(np.uint8)
    D = np.full((1, n), SWATCH_DROP)
    bgr = apply_drop(
        skin,
        D,
        freckle_tint(r, np.linspace(0.0, top, n)),
        r["marks"]["exponent"],
        knee=COLOUR_KNEE_L,
    )[0]
    return [f"#{int(c[2]):02x}{int(c[1]):02x}{int(c[0]):02x}" for c in bgr]


# ---- freckles --------------------------------------------------------------------------------------------------


def map_scale(lab, strength, r):
    skin = SM.skin_mask() > 0.5
    return strength * r["reference_strength"] / float(np.abs(lab[..., 0][skin]).mean())


def thin_map(ext, amount, seed, r):
    """Drop the map's own marks at random to amount / map_amount of them, and fade the fine specks between them by
    the same share (both kept whole at or above map_amount).

    The specks carry most of the map's small, faint freckles. Left at full strength below map_amount they drew as
    a crust that stayed at amount 0; removed outright, the freckles left were all one size and depth."""
    share = min(amount / r["map_amount"], 1.0)
    if share >= 1.0:
        return ext
    t = r["map_thin"]
    lb = cv2.GaussianBlur(ext[..., 0], (0, 0), t["blur"])
    n, lbl = cv2.connectedComponents(
        (lb < t["mark_l"]).astype(np.uint8), connectivity=8
    )
    kept = np.random.default_rng(seed).random(n) < share
    kept[0] = False

    def feathered(ids):
        m = cv2.dilate(
            np.isin(lbl, ids).astype(np.uint8),
            np.ones((t["dilate"], t["dilate"]), np.uint8),
        )
        return np.clip(
            cv2.GaussianBlur(m.astype(np.float32), (0, 0), t["feather"]), 0, 1
        )

    marks = feathered(np.arange(1, n))
    keep = np.maximum(feathered(np.flatnonzero(kept)), share * (1 - marks))
    return (ext * keep[..., None]).astype(np.float32)


def _scatter(rng, counts, masks, tries, r, vary=None, weight=None):
    """Rows (u, v, d250_mm, aspect, angle, depth), counts[part] of them per part, spread by true skin area with
    a soft minimum gap.

    vary: None, or the size and uneven dials with their rule (``dr``), the clumping field (``cluster``, map px)
    and their own generator (``rng``). It never draws from ``rng``, so at size and uneven 0 the rows are the same
    as without it. weight: None, or a field of the masks' size the area is multiplied by.

    The masks are either map-sized or padded (EXT_N square, map px + PAD); the rows are in map px either way. Past
    the map a pixel's skin area and size are the map's medians."""
    s = r["scatter"]
    N = next(iter(masks.values())).shape[0]
    off = (N - G.MAP) // 2
    area, mm = _padded(SM.area(), off), _padded(SM.mm_per_map_px(), off)
    if weight is not None:
        area = area * weight
    size = uneven = 0.0
    if vary is not None:
        size, uneven, dr = vary["size"], vary["uneven"], vary["dr"]
        sz, un = dr["size"], dr["uneven"]
        if uneven > 0:
            c = G.PAD - off  # the clumping field is padded
            area = area * vary["cluster"][c : c + N, c : c + N]
    gap_mm = min_gap_mm(r) * (1.0 - un["gap"] * uneven) if uneven > 0 else min_gap_mm(r)
    elong_sd = s["elong_sd"] + un["elong_sd"] * uneven if uneven > 0 else s["elong_sd"]
    elong_max = (
        s["elong_max"] + un["elong_max"] * uneven if uneven > 0 else s["elong_max"]
    )
    lo, hi = s["d250"]
    taken = np.zeros((N, N), np.uint8)
    rows = []
    for name, n in counts:
        if n <= 0:
            continue
        w = np.where(masks[name], area, 0.0)
        p = (w / w.sum()).ravel()
        cand = rng.choice(p.size, tries * n, p=p)
        at = np.empty(n, np.int64)
        k = 0
        for i in range(n):
            for _try in range(tries):
                y, x = divmod(int(cand[k]), N)
                k += 1
                if not taken[y, x]:
                    break
            cv2.circle(taken, (x, y), int(round(gap_mm / mm[y, x])), 1, -1)
            at[i] = y * N + x
        y, x = np.divmod(at, N)
        # One row of draws per freckle: a longer pool keeps a shorter one's freckles as they were.
        u = rng.random((n, 6))
        d250 = _size_at(u[:, 2], lo, hi, r)  # many small freckles and a few large
        asp = np.clip(np.exp(elong_sd * ndtri(0.5 + 0.5 * u[:, 3])), 1.0, elong_max)
        ang = np.pi * u[:, 4]
        dep = _depth_at(u[:, 5], s["depth"], r)
        if size != 0:  # a few freckles grow much more than the rest, up to MAX_GROWTH
            d250 = grown(d250, size, (d250 - lo) / (hi - lo) if hi > lo else 0.0, sz)
        if uneven > 0:
            z = vary["rng"].standard_normal(n)
            dep = np.minimum(dep * np.exp(un["depth_sd"] * uneven * z), un["depth_max"])
        rows.append(
            np.column_stack(
                [x - off + u[:, 0] - 0.5, y - off + u[:, 1] - 0.5, d250, asp, ang, dep]
            )
        )
    return np.vstack(rows) if rows else np.zeros((0, 6))


# A freckle's darkness (and its size, _size_at) by the measured rule is log-normal, as real freckles' are (a photo of intense freckles: KS
# 0.033 against a log-normal above the detector's cut; a normal does not fit at all): many faint ones, a few far
# stronger. The Darkness ends are its 5th and 95th percentiles, and the rule's depth_top cuts it there.
DEPTH_ENDS_Z = 1.6449
SIZE_TOP_SHARE = 0.95  # the share of the size log-normal drawn: everything below its 95th percentile, the top end


def _depth_at(u, ends, r):
    """Program freckles' darkness for uniform draws u: log-normal between ends (5th and 95th percentiles) by the
    measured rule, else uniform between them as a layer saved before it drew."""
    lo, hi = float(ends[0]), float(ends[1])
    if "measured" not in r or lo <= 0 or hi <= lo:
        return lo + (hi - lo) * u
    sigma = np.log(hi / lo) / (2 * DEPTH_ENDS_Z)
    z = ndtri(np.clip(u * r.get("depth_top", 1.0), 1e-9, 1 - 1e-9))
    return np.minimum(
        np.sqrt(lo * hi) * np.exp(sigma * z), FRECKLE_RANGES["darkness"][1]
    )


def _padded(a, off):
    """A map-sized field padded by off on each side with its median."""
    if off == 0:
        return a
    out = np.full((G.MAP + 2 * off,) * 2, float(np.median(a)), a.dtype)
    out[off : off + G.MAP, off : off + G.MAP] = a
    return out


def min_gap_mm(r):
    """The rule's minimum gap between program freckles: its bunch entry's, else scatter's."""
    return (r["bunch"] if "bunch" in r else r["scatter"])["min_gap_mm"]


def _vary(seed, dials, r):
    """The size and uneven dials for _scatter (None at both 0): their rule, the clumping field (over the padded
    map, so clumps carry on past the mesh) and a generator of their own, both from seed."""
    if not dials or (dials["size"] == 0 and dials["uneven"] <= 0):
        return None
    dr = dial_rule(r)
    rng = np.random.default_rng([seed, 1])
    cluster = None
    if dials["uneven"] > 0:
        un = r["bunch"] if "bunch" in r else dr["uneven"]
        cluster = _cluster(seed, float(dials["uneven"]), json.dumps(un, sort_keys=True))
    return dict(
        size=dials["size"], uneven=dials["uneven"], dr=dr, cluster=cluster, rng=rng
    )


@functools.lru_cache(maxsize=8)
def _cluster(seed, uneven, un):
    """The clumping field over the padded map: exp(cluster x uneven x a noise at cluster_mm), divided by its own
    blur over spread_mm when the rule has one, so clumps move freckles about without changing the density."""
    un = json.loads(un)
    mm = float(np.median(SM.mm_per_map_px()[SM.skin_mask() > 0.5]))
    rng = np.random.default_rng([seed, 4])
    n = cv2.GaussianBlur(
        rng.standard_normal((G.EXT_N, G.EXT_N)).astype(np.float32),
        (0, 0),
        un["cluster_mm"] / mm,
    )
    cluster = np.exp(un["cluster"] * uneven * n / (n.std() + 1e-9))
    if "spread_mm" in un:
        cluster = cluster / cv2.GaussianBlur(cluster, (0, 0), un["spread_mm"] / mm)
    cluster.flags.writeable = False
    return cluster


UNDERSIDE_SHARE = 0.32


def nose_marks(seed, nose, r, dials=None):
    """Program freckles on the nose region at nose x the cheek's density / the default (empty at nose 0).
    dials: the layer's freckle_dials (None: as at size and uneven 0)."""
    if nose <= 0:
        return np.zeros((0, 6))
    ns = r["nose_scatter"]
    per_cm2 = ns["cheek_per_cm2"] * nose / r["nose_default"]
    masks, area = SM.nose_part_masks(), SM.area()
    rng = np.random.default_rng(seed)
    # The underside, measured once only the nostril openings were masked (0.41 of a face's mean against the outer
    # cheek's 1.27): a layer saved without the underside entry predates it.
    shares = dict(
        ns["part_share"],
        underside=r["underside"]["share"] if "underside" in r else UNDERSIDE_SHARE,
    )
    if "nose_fit" in r:
        shares = {
            k: s * r["nose_fit"]["density"].get(k, 1.0) for k, s in shares.items()
        }
    counts = [(name, int(round(float(np.where(masks[name], area, 0.0).sum()) * per_cm2 * sh / ns["recall"])))
              for name, sh in shares.items()]  # fmt: skip
    marks = _scatter(rng, counts, masks, ns["tries"], r, _vary(seed, dials, r))
    return sized_by_place(marks, r)


def _labels(marks):
    return np.array([SM.part_of(u, v) for u, v, *_ in marks])


def centre_weight(u, v, c):
    """The centre rule c's weight at map points (u, v) (arrays; any map px, also off the 1024 map)."""
    mm = float(np.median(SM.mm_per_map_px()[SM.skin_mask() > 0.5]))
    cx, cy = G.UV_PX[c["vertex"]]
    dx, dy = (np.asarray(u) - cx) * mm, (np.asarray(v) - cy) * mm
    return np.exp(-0.5 * ((dx / c["sx_mm"]) ** 2 + (dy / c["sy_mm"]) ** 2))


def density_weight(u, v, d):
    """The measured density d's weight at map points (u, v) (arrays; any map px), floored at a tenth. Past
    hold_mm from the vertex it keeps its value there: the photos showed little skin beyond it (the upper forehead
    lies above the fitted face), and the fit falls to nothing where it had no data."""
    mm = float(np.median(SM.mm_per_map_px()[SM.skin_mask() > 0.5]))
    cx, cy = G.UV_PX[d["vertex"]]
    dx, dy = (
        (np.asarray(u, np.float64) - cx) * mm,
        (np.asarray(v, np.float64) - cy) * mm,
    )
    rr, th = np.minimum(np.hypot(dx, dy), d["hold_mm"]), np.arctan2(dx, -dy)
    out = np.zeros(np.shape(rr))
    c = iter(d["coef"])
    for rj in d["radii_mm"]:
        g = np.exp(-((rr - rj) ** 2) / (2 * d["sigma_mm"] ** 2))
        for m in range(d["harmonics"]):
            out += next(c) * g * np.cos(m * th)
    return np.clip(out, 0.1, None)


# Freckles per area on parts of the lower nose, as a share of the face's mean: the measured density's smooth fit
# runs low under the nose (0.35 against the 0.41 measured there once only the nostril openings were masked).
# A layer with an underside entry has its own number for it.
NOSE_DENSITY = {"underside": 0.41}
NOSE_DENSITY_BLEND = 8.0  # map px over which a part's density meets its neighbours'


def _density_key(r):
    """What _density_field needs of the rule, as JSON."""
    return json.dumps(
        dict(
            density=r["measured"]["density"],
            underside=r["underside"]["density"]
            if "underside" in r
            else NOSE_DENSITY["underside"],
            parts=r["nose_fit"]["density"] if "nose_fit" in r else {},
        ),
        sort_keys=True,
    )


@functools.lru_cache(maxsize=2)
def _density_field(key):
    """density_weight over every padded map pixel for a _density_key (row, column = v, u + PAD), times the rule's own
    factor on each part of the nose, and with its underside set to its share of the face's mean."""
    k = json.loads(key)
    yy, xx = np.mgrid[0 : G.EXT_N, 0 : G.EXT_N] - G.PAD
    field = density_weight(xx, yy, k["density"]).astype(np.float32)
    P, area, ground = G.PAD, SM.area(), face_ground()
    inner = field[P : P + G.MAP, P : P + G.MAP]
    mean = float((inner * area)[ground].sum() / area[ground].sum())
    parts = {**SM.part_masks(), **SM.nose_part_masks()}
    gain = np.zeros((G.MAP, G.MAP), np.float32)
    for name, factor in k["parts"].items():
        gain[parts[name]] = factor - 1.0
    m = parts["underside"]
    gain[m] = k["underside"] * mean / float((inner * area)[m].sum() / area[m].sum()) - 1
    gain = cv2.GaussianBlur(gain, (0, 0), NOSE_DENSITY_BLEND)
    field[P : P + G.MAP, P : P + G.MAP] = inner * (1.0 + gain)
    field.flags.writeable = False
    return field


def face_weight(u, v, r):
    """Where the rule's program freckles gather: the measured density, else the centre rule's Gaussian, else 1.
    u and v are whole map pixels (padding included)."""
    if "measured" in r:
        field = _density_field(_density_key(r))
        return field[np.asarray(v, int) + G.PAD, np.asarray(u, int) + G.PAD].astype(
            np.float64
        )
    if "centre" in r:
        return centre_weight(u, v, r["centre"])
    return np.ones(np.shape(u))


@functools.lru_cache(maxsize=4)
def _nose_sizes(key):
    """The size factor over the face map for a nose_fit size entry's JSON: each part's, blended into 1 around it."""
    out = np.ones((G.MAP, G.MAP), np.float32)
    parts = {**SM.part_masks(), **SM.nose_part_masks()}
    for name, factor in json.loads(key).items():
        out[parts[name]] = factor
    return cv2.GaussianBlur(out, (0, 0), NOSE_DENSITY_BLEND)


def sized_by_place(marks, r):
    """Program freckles with the ones on the nose as much larger as the rule's nose_fit says."""
    if "nose_fit" not in r or not len(marks):
        return marks
    field = _nose_sizes(json.dumps(r["nose_fit"]["size"], sort_keys=True))
    u, v = np.clip(np.round(marks[:, :2]).astype(int), 0, G.MAP - 1).T
    out = marks.copy()
    out[:, 2] *= field[v, u]
    return out


def map_step(r, colour, tone=1.0):
    """The (da*, db*) per unit of the map's darkening, tinted at the marks' own colour, at colour on a skin tone
    (tone_colour)."""
    h0 = np.radians(r["marks"]["hue_deg"])
    tint = freckle_tint(r, colour, tone)
    c = r["marks"]["chroma"]
    return np.array([tint[0] + c * np.cos(h0), tint[1] + c * np.sin(h0)], np.float32)


def haze_drop(seed, amount, r):
    """The rule's haze over every padded map pixel at amount: its L* drop (by the density, as far as the map
    reaches: SM.extension_weight) and the skin texture under it (L*, either sign, as far)."""
    drop, grain = _haze_fields(
        seed,
        json.dumps(r["haze"], sort_keys=True),
        _density_key(r),
    )
    a = min(amount, HAZE_FULL_AMOUNT) / HAZE_FULL_AMOUNT
    return HAZE_STRENGTH * a * drop, HAZE_TEXTURE * a * grain


# The Amount at which the haze is as strong as its rule: it grows in proportion to Amount up to here and no further,
# so Full's Amount 80 does not double it (a grey film over the face).
HAZE_FULL_AMOUNT = 40.0
# The share of the haze's skin texture drawn: none. Its lighter flecks read as a grey grain over the freckles; a
# code value, so saved layers change too.
HAZE_TEXTURE = 0.0
# The haze's share of its stored mottle_l and speck_l. At the measured strength it drowned the freckles; a code
# value, so saved layers change too.
HAZE_STRENGTH = 0.5


@functools.lru_cache(maxsize=4)
def _haze_fields(seed, haze, density):
    """haze_drop's drop and texture at the amount dial's top: the same for every amount, so made once."""
    h = json.loads(haze)
    reach = SM.extension_weight()
    skin = SM.skin_mask() > 0.5
    mm = float(np.median(SM.mm_per_map_px()[skin]))
    rng = np.random.default_rng([seed, 3])
    shape = (G.EXT_N, G.EXT_N)
    mottle = np.clip(
        0.5 + 0.5 * fractal_noise(rng, shape, h["mottle_mm"] / mm), 0.0, None
    )
    fine = fractal_noise(rng, shape, h["speck_mm"] / mm)
    specks = np.clip(fine - ndtri(1.0 - h["speck_share"]), 0.0, None)
    P = G.PAD
    field = _density_field(density)
    w = reach * field / float(field[P : P + G.MAP, P : P + G.MAP][skin].mean())
    grain = h["texture_l"] * reach * fractal_noise(rng, shape, h["texture_mm"] / mm)
    drop = w * (h["mottle_l"] * mottle + h["speck_l"] * specks)
    drop, grain = drop.astype(np.float32), grain.astype(np.float32)
    drop.flags.writeable = grain.flags.writeable = False
    return drop, grain


def size_draw(rng, lo, hi, r):
    """A program freckle's size in mm between lo and hi from one draw of rng: log-uniform, or by the measured
    rule's size_t skew."""
    return float(_size_at(rng.uniform(0.0, 1.0), lo, hi, r))


def _size_at(u, lo, hi, r):
    """size_draw's size for its uniform draw u (or an array of them). By the measured rule log-normal with lo and hi
    its 5th and 95th percentiles, as real freckles' sizes are (a photo of intense freckles: log-normal, median 0.8 mm,
    x/÷ 1.97; a normal does not fit), drawn from below hi only: the few past it read as splats. Before the measured
    entry, log-uniform between them. (The rule's stored size_t, a skew cut off at both ends, is no longer read.)"""
    if "measured" not in r or hi <= lo:
        return np.exp(np.log(lo) + u * (np.log(hi) - np.log(lo)))
    sigma = np.log(hi / lo) / (2 * DEPTH_ENDS_Z)
    z = ndtri(
        np.clip(u * SIZE_TOP_SHARE, 1e-9, 1 - 1e-9)
    )  # the log-normal's lower 95 %, up to hi
    return np.maximum(
        np.sqrt(lo * hi) * np.exp(sigma * z), FRECKLE_RANGES["sizes_mm"][0]
    )


@functools.cache
def face_ground():
    """Where the face's program freckles may land: every face part, and the rest of the skin (the upper eyelids
    between brow and eye belong to no part; there the freckles stopped at the parts' edges, a hard line round
    the eyes and a bare band under the brows). The measured density decides how many land where."""
    ground = SM.freckle_skin() > 0.5
    for m in SM.part_masks().values():
        ground |= m
    ground.flags.writeable = False
    return ground


def _reveal_order(pool, w, seed, r):
    """The order a pool's freckles appear in as the amount rises: plain random by the measured density; for a
    layer saved before it, random weighted by w at each freckle (Efraimidis-Spirakis: ascending -ln(U) / w)."""
    u = np.random.default_rng(seed).random(len(pool))
    if "measured" in r:
        return np.argsort(u, kind="stable")
    px = np.clip(np.round(pool[:, :2]).astype(int), 0, G.MAP - 1)
    return np.argsort(
        -np.log(u) / np.maximum(w[px[:, 1], px[:, 0]], 1e-9), kind="stable"
    )


def _centre_marks(f, seed, thin_seed, r, dials):
    """face_marks by the centre rule: as many freckles as face_scatter's counts give at f, taken from the front
    of a random order of one pool over the face's skin (face_ground), scattered by the measured density. A higher
    amount keeps every freckle of a lower one, unmoved.

    By the measured density the order is plain random: the pool already follows the density, and a weighted order
    (Efraimidis-Spirakis by the same weight) counted it twice, so below the pool's end sparse parts got about the
    density squared (the nose wings 0.13 of the face's mean at Medium against the measured 0.41). A layer saved
    before the measured entry keeps the weighted order its centre rule was tuned with (idea 64)."""
    c = r["centre"]
    nose_parts = r["nose_scatter"]["part_share"]
    full = sum(n for p, n in r["face_scatter"]["counts"].items() if p not in nose_parts)
    vary = {k: dials[k] for k in ("size", "uneven")} if dials else None
    key = json.dumps([seed, thin_seed, vary, r], sort_keys=True)
    first = _centre_pool(key, 1, int(round(c["pool_f"] * full)))
    out = first[: int(round(min(f, c["pool_f"]) * full))].copy()
    if f <= c["pool_f"]:
        return out
    # Past the pool, a second pool of a fixed size (enough for the amount dial's top) in its own random order:
    # every lower amount's freckles stay, unmoved, and each step up adds the next of the second pool's.
    amount_top = FRECKLE_LIMITS["amount"][1] if "measured" in r else LEGACY_AMOUNT_TOP
    top = 0.5 * (amount_top - r["map_amount"]) / (r["half_amount"] - r["map_amount"])
    more = _centre_pool(key, 2, int(round((top - c["pool_f"]) * full)))
    return np.vstack([out, more[: int(round((f - c["pool_f"]) * full))]])


@functools.lru_cache(maxsize=16)
def _centre_pool(key, which, n):
    """_centre_marks' first or second pool of n freckles, in the order they appear as the amount rises, for its (seed,
    thinning seed, size and uneven dials, rule). Scattered once: the amount, strength, colour and edges, and every
    other picture, take from the same pool."""
    seed, thin_seed, dials, r = json.loads(key)
    yy, xx = np.mgrid[0 : G.MAP, 0 : G.MAP]
    w = face_weight(xx, yy, r)
    at = seed if which == 1 else [seed, 2]
    pool = _scatter(np.random.default_rng(at), [("all", n)], {"all": face_ground()}, r["face_scatter"]["tries"], r,
                    _vary(seed, dials, r), weight=w)  # fmt: skip
    pool = sized_by_place(pool, r)
    pool = pool[_reveal_order(pool, w, thin_seed if which == 1 else [thin_seed, 2], r)]
    pool.flags.writeable = False
    return pool


def face_marks(amount, seed, thin_seed, r, dials=None):
    """Program freckles outside the nose region for amounts above the map's own (empty at or below it).
    dials: the layer's freckle_dials (None: as at size and uneven 0)."""
    if amount <= r["map_amount"] + 1e-9:
        return np.zeros((0, 6))
    f = 0.5 * (amount - r["map_amount"]) / (r["half_amount"] - r["map_amount"])
    if "centre" in r:
        return _centre_marks(f, seed, thin_seed, r, dials)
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


# A freckle's fray and mottle are cut from periodic noise tiles of OCTAVES, one per radius step of 2 ** (1 /
# NOISE_STEPS) and per use, each freckle at an offset of its own: making a noise for every freckle was most of a
# freckle layer's drawing time.
NOISE_SEED = 1093
NOISE_STEPS = 4
# The most window pixels one batch of same-sized marks works on at once (memory, not speed).
STAMP_BATCH = 250_000


@functools.cache
def _noise_tile(level, which):
    """Periodic noise of OCTAVES at radius 2 ** (level / NOISE_STEPS), sd 1: a freckle's fray (which 0) or its
    mottle (1). Its side is a power of two at least 16 radii, so a window repeats only past the largest freckle."""
    r = 2.0 ** (level / NOISE_STEPS)
    T = int(2 ** np.ceil(np.log2(max(256.0, 16.0 * r))))
    rng = np.random.default_rng([NOISE_SEED, level, which])
    f = np.fft.fftfreq(T)
    f2 = f[:, None] ** 2 + f[None, :] ** 2
    n = np.zeros((T, T))
    for sigma, weight in OCTAVES:
        s = max(sigma * r, 0.6)
        white = np.fft.fft2(rng.standard_normal((T, T)))
        o = np.fft.ifft2(white * np.exp(-2.0 * np.pi**2 * s * s * f2)).real
        n += weight * o / max(float(o.std()), 1e-6)
    n = (n / max(float(n.std()), 1e-6)).astype(np.float32)
    n.flags.writeable = False
    return n


def _noise_windows(levels, seeds, which, n):
    """(N, n, n): each mark's window of the noise tile at its level, at its seed's offset."""
    out = np.empty((len(levels), n, n), np.float32)
    j = np.arange(n)
    for lv in np.unique(levels):
        sel = np.flatnonzero(levels == lv)
        tile = _noise_tile(int(lv), which)
        T = tile.shape[0]
        oy, ox = np.divmod(seeds[sel] % (T * T), T)
        rows, cols = (oy[:, None] + j) % T, (ox[:, None] + j) % T
        out[sel] = tile[rows[:, :, None], cols[:, None, :]]
    return out


def _blur_matrices(sigmas, n):
    """(N, n, n): blurring an n x n window by its sigma is K @ window @ K (cv2's kernel: cut at 4 sigma). The
    windows run to zero at their edges, so no border rule is needed."""
    reach = np.ceil(4.0 * sigmas)[:, None]
    taps = np.arange(-n, n + 1)[None, :]
    norm = (np.exp(-0.5 * (taps / sigmas[:, None]) ** 2) * (np.abs(taps) <= reach)).sum(
        1
    )
    d = (np.arange(n)[:, None] - np.arange(n)[None, :])[None]
    k = np.exp(-0.5 * (d / sigmas[:, None, None]) ** 2) * (
        np.abs(d) <= reach[..., None]
    )
    return (k / norm[:, None, None]).astype(np.float32)


def _stamp_many(D, xs, ys, Ss, deps, m, looks, fields=None, edging=None):
    """Discs (picture ellipses Ss, peaks deps) by pixel coverage, each with its freckle_look: an uneven outline,
    frayed, softened and mottled; into D by max, in order, and their colours into fields (chroma, hue) where a
    mark is the deepest so far. edging: a look's (fray, softness, mottle), edge_look's; None for the edges dial's
    middle. A mark whose window runs off the picture is not drawn. Returns the number drawn.

    Every mark's window is worked out in batches of one size; only the writes into D go one mark at a time."""
    fray_by, soft_by, mottle_by = edging or (EDGE_NOISE, EDGE_SOFT, MOTTLE)
    N = len(looks)
    if N == 0:
        return 0
    xs, ys = np.asarray(xs, np.float64), np.asarray(ys, np.float64)
    deps = np.asarray(deps, np.float64)
    Ss = np.asarray(Ss, np.float64).reshape(N, 2, 2)
    Si = np.linalg.inv(Ss)
    r_px = np.maximum(np.sqrt(np.linalg.eigvalsh(Ss)[:, -1]), 1.0)
    soft = np.maximum(m["psf_px"], soft_by * r_px)
    ks = np.array([lk[0] for lk in looks], np.float32)
    amps = np.array([lk[1] for lk in looks], np.float32)
    phases = np.array([lk[2] for lk in looks], np.float32)
    seeds = np.array([lk[3] for lk in looks], np.int64)
    grow = 1.0 + amps.sum(1, dtype=np.float64) + 2 * fray_by
    diag = np.maximum(Ss[:, 0, 0], Ss[:, 1, 1])
    h = np.ceil(grow * np.sqrt(diag) + 3 * soft + 2).astype(int)
    x0 = np.round(xs).astype(int) - h
    y0 = np.round(ys).astype(int) - h
    H, W = D.shape[:2]
    inside = (x0 >= 0) & (y0 >= 0) & (x0 + 2 * h + 1 <= W) & (y0 + 2 * h + 1 <= H)
    levels = np.round(NOISE_STEPS * np.log2(r_px)).astype(int)
    ss = m["subsamples"]
    o = ((np.arange(ss) + 0.5) / ss - 0.5).astype(np.float32)
    drawn = [None] * N
    for hv in np.unique(h[inside]):
        n = 2 * int(hv) + 1
        idx = np.flatnonzero(inside & (h == hv))
        step = max(1, STAMP_BATCH // (n * n))
        j = np.arange(n)
        for c in range(0, len(idx), step):
            i = idx[c : c + step]
            px = (x0[i, None] + j - xs[i, None]).astype(
                np.float32
            )  # pixel centres from the mark's centre
            py = (y0[i, None] + j - ys[i, None]).astype(np.float32)
            s00, s01, s11 = (
                Si[i, r, c].astype(np.float32)[:, None, None]
                for r, c in ((0, 0), (0, 1), (1, 1))
            )
            # The outline per pixel, not per subsample: it turns smoothly within a pixel.
            th = np.arctan2(py[:, :, None], px[:, None, :])
            edge = 1.0 + np.einsum(
                "bk,bkyx->byx",
                amps[i],
                np.cos(
                    ks[i][:, :, None, None] * th[:, None] + phases[i][:, :, None, None]
                ),
            )
            fray = np.clip(
                1.0 + fray_by * _noise_windows(levels[i], seeds[i], 0, n),
                0.3,
                1.0 + 2 * fray_by,
            )
            lim = edge * fray  # the outline's radius per pixel, in the mark's own radii
            X, Y = px[:, None, :], py[:, :, None]
            qc = np.sqrt(np.maximum(s00 * X * X + 2 * s01 * X * Y + s11 * Y * Y, 0.0))
            # A pixel's subsamples lie within half its diagonal of its centre, so only the pixels that close to the
            # outline are part covered: the rest are whole or empty, and only those are subsampled.
            near = np.sqrt(np.linalg.eigvalsh(Si[i])[:, -1]) * 0.7072 + 1e-4
            near = near.astype(np.float32)[:, None, None]
            cov = (qc + near <= lim).astype(np.float32)
            b, yy, xx = np.nonzero(np.abs(qc - lim) < near)
            if len(b):
                dx = X[b, 0, xx][:, None, None] + o[None, None, :]
                dy = Y[b, yy, 0][:, None, None] + o[None, :, None]
                qs = s00[b] * dx * dx + 2 * s01[b] * dx * dy + s11[b] * dy * dy
                cov[b, yy, xx] = (qs <= (lim[b, yy, xx] ** 2)[:, None, None]).mean(
                    axis=(1, 2)
                )
            K = _blur_matrices(soft[i], n)
            g = K @ cov @ K
            g *= np.clip(
                1.0 + mottle_by * _noise_windows(levels[i], seeds[i], 1, n), 0.3, 1.7
            )
            g *= deps[i].astype(np.float32)[:, None, None]
            for t, gt in zip(i, g):
                drawn[t] = gt
    for t in np.flatnonzero(inside):
        g, n = drawn[t], 2 * int(h[t]) + 1
        rows, cols = slice(y0[t], y0[t] + n), slice(x0[t], x0[t] + n)
        win = D[rows, cols]
        if fields is not None:
            mine = g > win
            for f, v in zip(fields, looks[t][4:7]):
                f[rows, cols][mine] = v
        np.maximum(win, g, out=win)
    return int(inside.sum())


def _stamp(D, x, y, S, dep, m, look, fields=None, edging=None):
    """_stamp_many for one mark. Returns whether it was drawn."""
    return _stamp_many(D, [x], [y], [S], [dep], m, [look], fields, edging) == 1


def _picture_ellipses(marks, J, A3, px_per_mm):
    """Each mark's picture ellipse: its size in mm round on the skin (A3: the posed 3D skin per map px, (N, 3, 2)),
    stretched by its aspect and turned by its angle, taken to the picture by J (picture px per map px)."""
    w, v = np.linalg.eigh(np.swapaxes(A3, 1, 2) @ A3)
    Gi = (v / np.sqrt(w)[:, None, :]) @ np.swapaxes(
        v, 1, 2
    )  # map metric made isotropic on the skin
    rad = marks[:, 2] * px_per_mm / 2
    asp, ang = marks[:, 3], marks[:, 4]
    c, s = np.cos(ang), np.sin(ang)
    Rm = np.stack([np.stack([c, -s], -1), np.stack([s, c], -1)], 1)
    Dg = np.zeros_like(Rm)
    Dg[:, 0, 0], Dg[:, 1, 1] = asp, 1 / asp
    C = (rad**2)[:, None, None] * (Gi @ Rm @ Dg @ np.swapaxes(Rm, 1, 2) @ Gi)
    return J @ C @ np.swapaxes(J, 1, 2)


def marks_darkness(
    marks,
    face,
    shape,
    s_face,
    r,
    outline=None,
    fields=None,
    colours=(0.0, 0.0),
    edge=None,
):
    """Picture-sized drop of program freckles: each of its size in mm, round on the posed 3D skin, with its own
    freckle_look, blurred to the face. outline: None, or (share, seed): the uneven dial's share of the radius
    added to the outline's, and the looks' seed. fields: colour_fields to fill. edge: _stamp's. Returns (D, number
    drawn)."""
    m = r["marks"]
    share, seed = outline if outline is not None else (0.0, LOOK_SEED)
    orng = np.random.default_rng(seed)
    shapes = freckle_looks(orng, len(marks), max(share, 0.0), colours)
    extra = float(np.sqrt(max(s_face**2 - m["psf_px"] ** 2, 0.0)))
    px_per_mm = face.width / m["face_mm"]
    proj = G.project(marks[:, :2], face, shape)
    ids = G.tri_id()
    D = np.zeros(shape[:2], np.float32)
    seen = np.flatnonzero([vis for _, _, _, vis in proj])
    n = 0
    if len(seen):
        mk = marks[seen]
        tri = G.TRIS[
            ids[np.round(mk[:, 1]).astype(int), np.round(mk[:, 0]).astype(int)]
        ]
        uv, x3 = G.UV_PX[tri], np.asarray(face.x3)[tri]
        M = np.stack([uv[:, 1] - uv[:, 0], uv[:, 2] - uv[:, 0]], axis=2)
        A3 = np.stack(
            [x3[:, 1] - x3[:, 0], x3[:, 2] - x3[:, 0]], axis=2
        ) @ np.linalg.inv(M)
        J = np.array([proj[k][2] for k in seen])
        xy = np.array([proj[k][:2] for k in seen])
        S = _picture_ellipses(mk, J, A3, px_per_mm)
        n = _stamp_many(
            D,
            xy[:, 0],
            xy[:, 1],
            S,
            mk[:, 5],
            m,
            [shapes[k] for k in seen],
            fields,
            edge,
        )
    if extra > r["extra_blur_min"]:
        D = cv2.GaussianBlur(D, (0, 0), extra)
    return D, n


def skin_distance(img, face, p):
    """Each pixel's squared Mahalanobis distance in CIELAB from the face's skin (the mesh's skin mask on img).
    p: the rule's picture_skin entry."""
    lab = cv2.cvtColor(img, cv2.COLOR_BGR2LAB).astype(np.float32)
    sample = face_skin_lab(lab, face, p)
    mu = sample.mean(0)
    cov = np.cov(sample.T) + np.eye(3) * p["ridge"]
    d = lab - mu
    return np.einsum("...i,ij,...j->...", d, np.linalg.inv(cov), d)


def face_skin_lab(lab, face, p):
    """The CIELAB of the face's skin pixels (the mesh's skin mask on the picture)."""
    sk, _ = G.wrap_fixed("skin", SM.skin_mask(), face, lab.shape)
    return lab[sk > p["sample_min"]]


def face_tone(img, face, p):
    """The face's skin tone: the median L* (0..100) of its skin on the picture. NaN when no skin shows. p: the rule's
    picture_skin entry."""
    lab = cv2.cvtColor(img, cv2.COLOR_BGR2LAB).astype(np.float32)
    skin = face_skin_lab(lab, face, p)
    return float(np.median(skin[:, 0])) * 100.0 / 255.0 if len(skin) else float("nan")


def picture_skin(img, face, ext_landed, mesh_landed, r):
    """Soft picture skin weight for the part of the grown layer outside the mesh (1 inside the mesh): the
    picture's own skin colour, connected to the face, feathered so nothing lands on hair or background."""
    p = r["picture_skin"]
    d2 = skin_distance(img, face, p)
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


# ---- the hairline fade (the rule's ``hairline`` entry) ---------------------------------------------------------


@functools.cache
def _coord_tex():
    """The padded map's own (u, v) per pixel, to wrap onto a picture."""
    yy, xx = np.mgrid[0 : G.EXT_N, 0 : G.EXT_N].astype(np.float32)
    return np.stack([xx - G.PAD, yy - G.PAD], -1)


def brow_row(hl):
    return float(np.mean(G.UV_PX[hl["brow_vertices"], 1]))


def hairline_row(hair, face, shape, hl):
    """The map row of the picture's hairline over the forehead, or None where too few central columns show hair
    above the brows (no hair, a cut-off forehead). hair: (H, W) bool, the parser's hair on the picture."""
    uv, landed = G.wrap_ext(_coord_tex(), G.ExtFace(face), shape)
    u, v = uv[..., 0], uv[..., 1]
    sel = (landed > 0.5) & hair & (np.abs(u - SM.REGION_MID) <= hl["columns"])
    sel &= v < brow_row(hl) - hl["brow_gap"]
    cols, vs = np.round(u[sel] / 10).astype(int), v[sel]
    per = [vs[cols == c].max() for c in np.unique(cols) if (cols == c).sum() >= hl["min_px"]]  # fmt: skip
    return float(np.median(per)) if len(per) >= hl["min_columns"] else None


# Where the hairline fade starts, as a share of the way from the brows to the hairline. It started halfway, which
# thinned the whole upper forehead; a code value, not the stored one, so saved layers change too.
HAIRLINE_FADE_START = 0.9


def fade_share(v, v_hair, hl):
    """Keep share at map rows v: 1 below HAIRLINE_FADE_START of the way from the brows up to v_hair, a half cosine to
    0 at v_hair and above it (rows grow down)."""
    vb = brow_row(hl)
    v_full = vb - HAIRLINE_FADE_START * (vb - v_hair)
    s = np.clip((np.asarray(v, float) - v_hair) / max(v_full - v_hair, 1e-9), 0, 1)
    return 0.5 - 0.5 * np.cos(np.pi * s)


def hair_clear(hair, face, hl):
    """0 on the parser's hair, rising to 1 within about feather x the face's width of it."""
    soft = cv2.GaussianBlur(
        hair.astype(np.float32), (0, 0), max(hl["feather"] * face.width, 0.5)
    )
    return np.where(hair, 0.0, np.clip(1.0 - 2.0 * soft, 0.0, 1.0)).astype(np.float32)


@functools.cache
def _outer_part():
    """Padded-map mask of where the map reaches past the mesh's skin: the outer freckles' ground."""
    skin = np.zeros((G.EXT_N, G.EXT_N), np.float32)
    skin[G.PAD : G.PAD + G.MAP, G.PAD : G.PAD + G.MAP] = SM.freckle_skin()
    m = (SM.extension_weight() > 1e-3) & (skin <= 0.5)
    m.flags.writeable = False
    return m


def outer_marks(face_mk, seed, dials, r):
    """Program freckles (u, v, d250, aspect, angle, depth) past the mesh's skin, as far as the map reaches (above
    the forehead, at the temples, along the jaw and under the chin), drawn as the face's are (_scatter: the size
    and uneven dials, the gap and the clumping field) at the density the layer's own face marks have per unit of
    the measured weight, tapered by the map's reach (SM.extension_weight). They are the front of one pool as large
    as the amount dial's top gives, so a higher amount keeps every one of a lower one where and as it was.
    ponytail: a flat cm2 per map px past the mesh (the skin's median); add one if the sheets show it."""
    face = face_ground()
    yy, xx = np.mgrid[0 : G.MAP, 0 : G.MAP]
    face_w = float(np.sum(SM.area()[face] * face_weight(xx[face], yy[face], r)))
    m = _outer_part()
    N, P = G.EXT_N, G.PAD
    yy, xx = np.mgrid[0:N, 0:N] - P
    w = np.where(m, SM.extension_weight() * face_weight(xx, yy, r), 0.0)
    per_face = float(np.median(SM.area())) * float(w.sum()) / face_w
    n = int(round(per_face * len(face_mk)))
    if n <= 0:
        return np.zeros((0, 6))
    pool = max(n, int(round(per_face * _face_count_top(r))))
    vary = {k: dials[k] for k in ("size", "uneven")} if dials else None
    key = json.dumps([list(seed), pool, vary, r], sort_keys=True)
    return _outer_pool(key)[:n]


@functools.lru_cache(maxsize=8)
def _outer_pool(key):
    """outer_marks' pool for its (seed, pool size, size and uneven dials, rule): the same at every amount."""
    seed, pool, dials, r = json.loads(key)
    m = _outer_part()
    N, P = G.EXT_N, G.PAD
    yy, xx = np.mgrid[0:N, 0:N] - P
    w = np.where(m, SM.extension_weight() * face_weight(xx, yy, r), 0.0)
    marks = _scatter(np.random.default_rng(seed), [("outer", pool)], {"outer": m}, r["hairline"]["tries"], r,
                     _vary(seed[-1], dials, r), weight=w)  # fmt: skip
    marks.flags.writeable = False
    return marks


def _face_count_top(r):
    """How many face marks face_marks gives at the amount dial's top (0 for a rule without the centre rule)."""
    if "centre" not in r:
        return 0
    c, nose_parts = r["centre"], r["nose_scatter"]["part_share"]
    full = sum(n for p, n in r["face_scatter"]["counts"].items() if p not in nose_parts)
    amount_top = FRECKLE_LIMITS["amount"][1] if "measured" in r else LEGACY_AMOUNT_TOP
    f = 0.5 * (amount_top - r["map_amount"]) / (r["half_amount"] - r["map_amount"])
    out = int(round(min(f, c["pool_f"]) * full))
    if f > c["pool_f"]:
        out += int(round((f - c["pool_f"]) * full))
    return out


@functools.cache
def _ext_tri_id():
    """Padded map px -> index of the grown mesh's triangle under it (-1 off it), the mesh's own included: the
    skin mask stops short of the outline. The first triangle wins on shared edges."""
    out = np.full((G.EXT_N, G.EXT_N), -1, np.int32)
    for k in range(len(G.EXT_TRIS) - 1, -1, -1):
        cv2.fillConvexPoly(out, G.EXT_UV[G.EXT_TRIS[k]].astype(np.int32), int(k))
    out.flags.writeable = False
    return out


def outer_darkness(
    marks, face, shape, r, ragged, seed, fields=None, colours=(0.0, 0.0), edge=None
):
    """Picture-sized drop, unblurred, of the outer marks: as marks_darkness, but each mark's ellipse is taken
    through the grown mesh's triangle that holds it (2D: the bent rings; 3D: the rigid mesh grown by the same
    rings). ragged: marks_darkness's outline share. Returns (D, number drawn)."""
    m = r["marks"]
    orng = np.random.default_rng(seed)
    ef = G.ExtFace(face)
    ok = np.sign(G._signed(ef.pts, G.EXT_TRIS)) == np.sign(G._signed(G.EXT_UV, G.EXT_TRIS))  # fmt: skip
    X = np.asarray(face.x3[:468], np.float64)
    x3 = np.vstack([X] + G._rings(X, G._steps(X)))
    px_per_mm = face.width / m["face_mm"]
    looks = freckle_looks(orng, len(marks), max(ragged, 0.0), colours)
    D = np.zeros(shape[:2], np.float32)
    live = np.flatnonzero(marks[:, 5] > 0) if len(marks) else np.zeros(0, int)
    q = marks[live, :2] + G.PAD
    t = _ext_tri_id()[
        np.clip(np.round(q[:, 1]).astype(int), 0, G.EXT_N - 1),
        np.clip(np.round(q[:, 0]).astype(int), 0, G.EXT_N - 1),
    ]
    use = t >= 0
    use[use] = ok[t[use]]
    live, q, t = live[use], q[use], t[use]
    if not len(live):
        return D, 0
    tri = G.EXT_TRIS[t]
    a0 = G.EXT_UV[tri[:, 0]]
    Mi = np.linalg.inv(
        np.stack([G.EXT_UV[tri[:, 1]] - a0, G.EXT_UV[tri[:, 2]] - a0], axis=2)
    )
    lam = np.einsum("nij,nj->ni", Mi, q - a0)
    P2 = ef.pts[G.EXT_TRIS[t]]
    p = (
        (1 - lam.sum(1))[:, None] * P2[:, 0]
        + lam[:, :1] * P2[:, 1]
        + lam[:, 1:] * P2[:, 2]
    )
    J = np.stack([P2[:, 1] - P2[:, 0], P2[:, 2] - P2[:, 0]], axis=2) @ Mi
    X3 = x3[G.EXT_TRIS[t]]
    A3 = np.stack([X3[:, 1] - X3[:, 0], X3[:, 2] - X3[:, 0]], axis=2) @ Mi
    S = _picture_ellipses(marks[live], J, A3, px_per_mm)
    n = _stamp_many(
        D,
        p[:, 0],
        p[:, 1],
        S,
        marks[live, 5],
        m,
        [looks[i] for i in live],
        fields,
        edge,
    )
    return D, n


def thin_map_by(ext, share, seed, r):
    """Drop the stored map's dots (thin_map's own dot finder) at random, each kept with share(its map row)."""
    t = r["map_thin"]
    lb = cv2.GaussianBlur(ext[..., 0], (0, 0), t["blur"])
    n, lbl, _, cen = cv2.connectedComponentsWithStats(
        (lb < t["mark_l"]).astype(np.uint8), connectivity=8
    )
    keep = np.random.default_rng(seed).random(n) < share(cen[:, 1] - G.PAD)
    drop = np.flatnonzero(~keep)
    drop = drop[drop > 0]
    if not len(drop):
        return ext
    m = cv2.dilate(
        np.isin(lbl, drop).astype(np.uint8),
        np.ones((t["dilate"], t["dilate"]), np.uint8),
    )
    m = cv2.GaussianBlur(m.astype(np.float32), (0, 0), t["feather"])
    return (ext * (1 - np.clip(m, 0, 1))[..., None]).astype(np.float32)


def by_skin_light(img, mesh_landed, face, share):
    """(H, W, 1): how much stronger or weaker the map draws on each pixel's skin than on the face's median skin, so that
    it darkens in proportion to the skin under it (apply_drop's law: L* + 16 scales), by share of the way there."""
    sigma = 1.5 * float(face.px_per_mm)
    light = cv2.cvtColor(img, cv2.COLOR_BGR2LAB)[..., 0].astype(np.float32) / 2.55
    light = cv2.GaussianBlur(light, (0, 0), max(sigma, 1.0)) + 16.0
    skin = light[mesh_landed > 0.5]
    if not len(skin):
        return np.ones((*img.shape[:2], 1), np.float32)
    return (1.0 + share * (light / float(np.median(skin)) - 1.0))[..., None]


def pin_freckle_rule(layer):
    """Give a freckle layer saved before the dials, the centre rule or the hairline fade today's numbers for
    them: a saved layer takes them when it is changed, and keeps them from then on. The nose's own entries
    belong to today's density, so only a layer that takes that density takes them."""
    today = default_rule("freckles")
    if "measured" not in layer["draw"]:
        for key in ("underside", "nose_fit"):
            layer["draw"].setdefault(key, today[key])
    for key in (
        "dials",
        "centre",
        "hairline",
        "measured",
        "haze",
        "bunch",
        "depth_top",
        "tone",
    ):
        layer["draw"].setdefault(key, today[key])


def draw_freckles(img, face, layer, maps, strength, s_face, hair=None, tone=1.0):
    """The freckle layer alone on the picture. maps: {'lab': (1024, 1024, 3), 'ext': (1664, 1664, 3)}.
    hair: for a rule with a ``hairline`` entry, (the parser's hair on img, hairline_row of it); else unused.
    tone: the share of their colour freckles gain on this face's skin (tone_colour), measured once per picture."""
    r = ranged_rule(layer)
    seeds = layer["seeds"]
    dials = freckle_dials(layer)
    amount, nose, colour = dials["amount"], dials["nose"], dials["colour"]
    colours = tuple(layer.get("colours") or (colour, colour))
    dr = dial_rule(r)
    m = r["marks"]
    k = map_scale(maps["lab"], strength, r)
    hl = r.get("hairline")
    share = clear = v_hair = None
    if hl is not None:
        if hair is None:
            raise ValueError(
                "this freckle layer fades to the hairline and needs the picture's hair"
            )
        clear, v_hair = hair_clear(hair[0], face, hl), hair[1]
        if v_hair is not None:
            share = functools.partial(fade_share, v_hair=v_hair, hl=hl)
    ext = thin_map(maps["ext"], amount, seeds["map_thin"], r)
    if share is not None:
        ext = thin_map_by(ext, share, [hl["seeds"][1], seeds["map_thin"]], r)
    # Pigment only darkens. The map is high-passed, so about half of it lightens; drawn, that lighter half read
    # as a crust of pale flecks between the freckles. Under the chin it fades from the jaw (SM.chin_taper), as the
    # haze and the outer freckles do.
    ext = np.where(ext[..., :1] > 0, 0.0, ext) * SM.chin_taper()[..., None]
    ext = ext.astype(np.float32)
    e = ext * k
    # The map's darkening was tinted at the marks' own colour: move it by the same step.
    if colour > 0 or tone != 1.0:
        e[..., 1:] += map_step(r, colour, tone) * np.minimum(e[..., :1], 0.0)
    if "haze" in r and amount > 0:
        hz, grain = haze_drop(seeds["face"], amount, r)
        if share is not None:
            hz = hz * share(np.arange(G.EXT_N, dtype=np.float64) - G.PAD)[
                :, None
            ].astype(np.float32)
        e[..., 0] -= strength * hz
        e[..., 0] += strength * grain
        e[..., 1:] -= (
            map_step(r, r["haze"]["colour"], tone) * (strength * hz)[..., None]
        )
    kk = G.MAP_H / max(float(np.linalg.norm(face.pts[10, :2] - face.pts[152, :2])), 1.0)
    s_size = r["wrap_blur"] * kk if kk > 1.0 else 0.0
    tex = cv2.GaussianBlur(e, (0, 0), s_size) if s_size > 0 else e
    d, landed = G.wrap_ext(tex, G.ExtFace(face), img.shape)
    _, mesh_landed = G.wrap_fixed(
        "ones", np.ones((G.MAP, G.MAP), np.float32), face, img.shape
    )
    ps = picture_skin(img, face, landed, mesh_landed, r)
    d = d * ps[..., None]
    s_layer = float(np.hypot(float(layer["map"]["master_blur_map_px"]), s_size) / kk)
    extra = float(np.sqrt(max(s_face**2 - s_layer**2, 0.0)))
    if extra > r["extra_blur_min"]:
        d = cv2.GaussianBlur(d, (0, 0), extra)
    if clear is not None:
        d = d * clear[..., None]
    if "nose_fit" in r:
        d = d * by_skin_light(img, mesh_landed, face, r["nose_fit"]["by_skin"])
    out = add_lab(img, d)
    face_mk = face_marks(amount, seeds["face"], seeds["face_thin"], r, dials)
    marks = np.vstack([nose_marks(seeds["nose"], nose, r, dials), face_mk])
    rec = dict(
        map_scale=k,
        map_extra_blur_px=extra,
        program_marks=int(len(marks)),
        program_marks_drawn=0,
    )
    if hl is not None:
        return _hairline_marks(out, img, face, layer, marks, face_mk, strength, s_face, clear, v_hair, ps, rec, tone)  # fmt: skip
    if len(marks):
        marks = paler_depth(marks, dials["paler"], r).copy()
        marks[:, 5] *= strength
        outline = None
        if dials["uneven"] > 0:
            outline = (
                dr["uneven"]["outline"] * dials["uneven"],
                [seeds["nose"], seeds["face"], 2],
            )
        F = colour_fields(img.shape, colour)
        D, n = marks_darkness(marks, face, img.shape, s_face, r, outline, F, colours, edge_look(dials["edges"]))  # fmt: skip
        out = fields_drop(out, D, r, m["exponent"], F, tone)
        rec["program_marks_drawn"] = n
    return out, rec


def _hairline_marks(out, img, face, layer, marks, face_mk, strength, s_face, clear, v_hair, ps, rec, tone=1.0):  # fmt: skip
    """draw_freckles' program freckles for a rule with a hairline entry: the outer marks added, every one kept by
    the fade's share at its row (a dropped one keeps its place, so the others keep their outlines), and none on
    hair. v_hair None (no hairline found): no fade."""
    r, seeds = ranged_rule(layer), layer["seeds"]
    hl, m = r["hairline"], r["marks"]
    dials = freckle_dials(layer)
    up = outer_marks(face_mk, [hl["seeds"][0], seeds["face"]], dials, r)
    if v_hair is not None:
        allm = np.vstack([marks, up])
        rng = np.random.default_rng([hl["seeds"][2], seeds["face"]])
        keep = rng.random(len(allm)) < fade_share(allm[:, 1], v_hair, hl)
        allm = allm.copy()
        allm[:, 5] *= keep
        marks, up = allm[: len(marks)], allm[len(marks) :]
    rec.update(hairline_row=v_hair, outer_marks=int(np.sum(up[:, 5] > 0)))
    if not len(marks) and not len(up):
        return out, rec
    marks, up = (
        paler_depth(marks, dials["paler"], r).copy(),
        paler_depth(up, dials["paler"], r).copy(),
    )
    marks[:, 5] *= strength
    up[:, 5] *= strength
    ragged = dial_rule(r)["uneven"]["outline"] * dials["uneven"]
    outline = (
        (ragged, [seeds["nose"], seeds["face"], 2]) if dials["uneven"] > 0 else None
    )
    colours = tuple(layer.get("colours") or (dials["colour"], dials["colour"]))
    F = colour_fields(img.shape, dials["colour"])
    edge = edge_look(dials["edges"])
    D, n = marks_darkness(
        marks, face, img.shape, 0.0, r, outline, F, colours, edge
    )  # blurred once, below
    if len(up):
        Du, nu = outer_darkness(up, face, img.shape, r, ragged, [hl["seeds"][0], seeds["face"], 2], F, colours, edge)  # fmt: skip
        # Past the mesh the picture's own skin (ps, the map's) keeps them off the background, as it does the map.
        D = np.maximum(D, Du * ps)
        n += nu
    extra = float(np.sqrt(max(s_face**2 - m["psf_px"] ** 2, 0.0)))
    if extra > r["extra_blur_min"]:
        D = cv2.GaussianBlur(D, (0, 0), extra)
    D = D * clear
    rec["program_marks_drawn"] = n
    return fields_drop(out, D, r, m["exponent"], F, tone), rec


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
        raise NoSkinLightError(
            "too little visible skin in the picture to read its light"
        )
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
