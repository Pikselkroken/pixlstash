"""Colour arithmetic shared by every layer: exact sRGB <-> CIELAB, the darkening law, and how blurred a
face is."""

from __future__ import annotations

import logging

import cv2
import numpy as np

logger = logging.getLogger(__name__)

_M = np.array(
    [
        [0.4124564, 0.3575761, 0.1804375],
        [0.2126729, 0.7151522, 0.0721750],
        [0.0193339, 0.1191920, 0.9503041],
    ]
)
_MI = np.linalg.inv(_M)
_WHITE = np.array([0.95047, 1.0, 1.08883])
_E = 6 / 29
EPS = 1e-4  # linear-light floor for the compositor's log ratio


def _to_linear(c):
    return np.where(
        c <= 0.04045, c / 12.92, ((np.maximum(c, 0.04045) + 0.055) / 1.055) ** 2.4
    ).astype(np.float32)


# to_linear of every 8-bit value, by the same formula: an 8-bit picture is looked up, not computed per pixel.
_LINEAR_8BIT = _to_linear(np.arange(256, dtype=np.float64) / 255.0)


def to_linear(bgr255):
    if isinstance(bgr255, np.ndarray) and bgr255.dtype == np.uint8:
        return _LINEAR_8BIT[bgr255]
    return _to_linear(np.asarray(bgr255, np.float64) / 255.0)


def to_srgb255(lin):
    c = np.clip(lin, 0, 1)
    s = np.where(
        c <= 0.0031308,
        12.92 * c,
        1.055 * np.power(np.maximum(c, 0.0031308), 1 / 2.4) - 0.055,
    )
    return s * 255.0


def bgr_to_lab(bgr255):
    """...x3 BGR 0..255 -> ...x3 CIELAB (sRGB, D65), exact float (OpenCV's float conversion is quantised)."""
    lin = to_linear(bgr255).astype(np.float64)[..., ::-1]
    t = (lin @ _M.T) / _WHITE
    f = np.where(t > _E**3, np.cbrt(t), t / (3 * _E**2) + 4 / 29)
    lab = np.stack(
        [
            116 * f[..., 1] - 16,
            500 * (f[..., 0] - f[..., 1]),
            200 * (f[..., 1] - f[..., 2]),
        ],
        -1,
    )
    return lab.astype(np.float32)


def lab_to_bgr255(lab):
    lab = np.asarray(lab, np.float64)
    fy = (lab[..., 0] + 16) / 116
    f = np.stack([fy + lab[..., 1] / 500, fy, fy - lab[..., 2] / 200], -1)
    t = np.where(f > _E, f**3, 3 * _E**2 * (f - 4 / 29)) * _WHITE
    lin = (t @ _MI.T)[..., ::-1]
    return to_srgb255(lin)


def add_lab(img_bgr, d):
    """Add a picture-sized CIELAB difference d to the picture. Only the pixels d changes are converted: where d is
    zero the CIELAB round trip gives back every 8-bit colour exactly, so the rest are copied as they are."""
    out = np.array(img_bgr, np.uint8, copy=True)
    sel = np.any(d != 0, axis=-1)
    if sel.any():
        px = lab_to_bgr255(bgr_to_lab(out[sel]) + d[sel])
        out[sel] = np.clip(np.round(px), 0, 255).astype(np.uint8)
    return out


def apply_drop(img_bgr, D, tint, exponent=2.2, chroma=None, hue=None, knee=None):
    """A picture-sized drop D (0..1) of the sRGB-encoded value as a CIELAB change: encoded x (1 - D) is about
    Y x (1 - D)^2.2, so L* + 16 scales by (1 - D)^(2.2 / 3); a* and b* move by tint per unit of dL*.
    chroma, hue: optional picture-sized fields that scale the tint and turn it by hue degrees, per pixel.
    knee: None, or the L* at which the colour levels off: a* and b* move by tint per unit of
    knee x (1 - exp(dL* / knee)) instead, as much as dL* for a small drop and never more than knee.

    Only the box where D is not zero is converted: where D is zero the CIELAB round trip gives back every
    8-bit colour exactly, so the pixels outside it are copied as they are."""
    out = np.array(img_bgr, np.uint8, copy=True)
    ys, xs = np.nonzero(D)
    if not len(ys):
        return out
    box = (slice(ys.min(), ys.max() + 1), slice(xs.min(), xs.max() + 1))
    d = D[box]
    lab = bgr_to_lab(img_bgr[box]).astype(np.float64)
    dL = (lab[..., 0] + 16.0) * (np.power(1.0 - d, exponent / 3.0) - 1.0)
    lab[..., 0] += dL
    ta, tb = (t[box] if np.ndim(t) == 2 else t for t in tint)
    if hue is not None:
        h = np.radians(hue[box])
        ta, tb = ta * np.cos(h) - tb * np.sin(h), ta * np.sin(h) + tb * np.cos(h)
    if chroma is not None:
        ta, tb = ta * chroma[box], tb * chroma[box]
    cdl = dL if knee is None else -knee * (1.0 - np.exp(dL / knee))
    lab[..., 1] += ta * cdl
    lab[..., 2] += tb * cdl
    out[box] = np.clip(np.round(lab_to_bgr255(lab)), 0, 255).astype(np.uint8)
    return out


def luminance(bgr):
    b = bgr.astype(np.float32)
    return 0.114 * b[..., 0] + 0.587 * b[..., 1] + 0.299 * b[..., 2]


# ---- a picture without colour of its own -----------------------------------------------------------------------

# A picture with no colour of its own gets none from a layer: on a black and white photo the freckles drew brown
# (the darkened pixels went from chroma 0.01 to 5.4 on average, 21 at most). tint_spread reads how far the pixels'
# (a*, b*) stray from their median (the GREY_SHARE quantile of that distance, CIELAB units, on at most GREY_SAMPLES
# pixels) and how colourful that median is. A picture is grey when both are small: under GREY_SPREAD and GREY_TINT.
# Measured on the crops the layers are drawn on: ten generated photos stray 12 to 41 for colour and 0 for black and
# white (also as a JPEG at quality 75). A colour photo with its chroma cut to a tenth strays 2.3, to a fifth 4.5. A
# black and white photo toned a little (a tint of chroma under GREY_TINT) counts as grey and keeps its tint; a sepia
# of chroma 12 strays 0.6 but is a colour, and so is the plain skin of a drawn test face (1.99, its tint 20).
GREY_SHARE = 0.95
GREY_SPREAD = 3.0
GREY_TINT = 6.0
GREY_SAMPLES = 250_000


def tint_spread(img_bgr):
    """(how far the picture's colours stray from its median tint, that tint's chroma), CIELAB units: (0, 0) for
    black and white."""
    step = max(
        1, int(np.ceil(np.sqrt(img_bgr.shape[0] * img_bgr.shape[1] / GREY_SAMPLES)))
    )
    ab = bgr_to_lab(img_bgr[::step, ::step]).reshape(-1, 3)[:, 1:].astype(np.float64)
    tint = np.median(ab, axis=0)
    d = np.hypot(*(ab - tint).T)
    return float(np.quantile(d, GREY_SHARE)), float(np.hypot(*tint))


def keep_colour(img_bgr, out):
    """out with every pixel it changed from img_bgr given back img_bgr's a* and b*: only the lightness changes. A
    grey pixel (equal channels) stays grey: its three channels round to one value."""
    res = np.array(out, np.uint8, copy=True)
    sel = np.any(out != img_bgr, axis=-1)
    if sel.any():
        was = img_bgr[sel]
        lab = bgr_to_lab(out[sel])
        lab[:, 1:] = bgr_to_lab(was)[:, 1:]
        px = lab_to_bgr255(lab)
        grey = (was[:, 0] == was[:, 1]) & (was[:, 1] == was[:, 2])
        px[grey] = px[grey].mean(axis=1, keepdims=True)
        res[sel] = np.clip(np.round(px), 0, 255).astype(np.uint8)
    return res


# ---- how blurred a face is -------------------------------------------------------------------------------------

# The re-blur gradient ratio at the face's strongest edges (Zhuo & Sim 2011): an edge blurred by sigma s has
# gradient peak ratio R = sqrt(s^2 + r^2) / s against a re-blur of r. Calibrated from disc edges. edge_sigma reads it
# per edge direction and pyramid level (EDGE_BINS, BLUR_LEVEL_LIMITS below); these numbers read each one.
FACE_BLUR = dict(
    reblur=1.0,
    edge_top=0.5,
    canny=(30, 80),
    pre_blur=1.0,
    erode=5,
    min_ratio=1.01,
    clip=8.0,
    cal_measured=[0.831, 0.900, 1.014, 1.234, 1.480, 1.748, 2.112, 2.567, 3.011, 3.778],
    cal_true=[0.3, 0.5, 0.7, 1.0, 1.3, 1.6, 2.0, 2.5, 3.0, 4.0],
)


# An edge shows only the blur across it, so a motion blur leaves the edges along the motion sharp. Read over all
# edges at once, those sharp edges were the strongest and set the median: a face smeared by several px read about
# 1.4 px, and freckles drawn to that looked painted on. So the edges are split by their gradient's direction into
# EDGE_BINS bins (0, 45, 90 and 135 degrees), and each bin with BLUR_MIN_EDGES usable edges is read on its own.
# The blur across direction t is t' C t for the blur's covariance C, so two perpendicular bins add up to its trace,
# and the face's blur is the round blur of the same mean variance: sqrt(trace / 2), the root mean square of the
# bins. A wide blur leaves its edges too faint for the edge finder and their ratio too close to 1 to read, and a
# generated smear keeps fine streaks that read sharp at full size. So a bin that reads more than
# BLUR_LEVEL_LIMITS[k] px at pyramid level k (cv2.pyrDown k times), or has too few edges there, is read again at
# the next level, and keeps the larger reading; the last level is read as it is. A reading r at level k >= 1 (its
# own px) is the full-size blur sqrt(4^k (r^2 - BLUR_LEVEL_FLOOR^2)): the floor is what a sharp face reads there,
# fitted on five sharp faces blurred by Gaussians of 0 to 8 px. On three of them blurred by Gaussian (1 to 6 px),
# motion (7 to 31 px at three angles) and disc kernels, the reading's log is within -0.28 and +0.44 of the true
# blur's (rms 0.18; read over all edges at once it was -1.68 to +0.36, rms 0.70); on five other faces -0.17 to
# +0.47 (rms 0.20; before, -1.34 to +0.39). Sharp faces read about as before (0.78 px became 0.81).
EDGE_BINS = 4
BLUR_MIN_EDGES = 30
BLUR_LEVEL_LIMITS = (1.5, 2.5)
BLUR_LEVEL_FLOOR = 0.83


class NoEdgesError(ValueError):
    """The face shows no edge to measure its blur on, so no layer can be matched to it."""


class NoSkinLightError(ValueError):
    """Too little of the face's skin is in the picture to read the light on it."""


class HairFinderError(ValueError):
    """The face parser could not be loaded or failed. Its text can name server files: log it, never return it."""


def _grad(g):
    gx = cv2.Sobel(g, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(g, cv2.CV_32F, 0, 1, ksize=3)
    return np.hypot(gx, gy)


def _edge_reads(g, region, r):
    """The rule's edges in region of the luminance g, read per gradient direction: EDGE_BINS (sigma px or None,
    edges used); the reading of all of them together (sigma px or None, edges used); and how many edges there are."""
    g8 = np.clip(g, 0, 255).astype(np.uint8)
    lo, hi = r["canny"]
    edges = cv2.Canny(cv2.GaussianBlur(g8, (0, 0), r["pre_blur"]), lo, hi) > 0
    inner = (
        cv2.erode(region.astype(np.uint8), np.ones((r["erode"], r["erode"]), np.uint8))
        > 0
    )
    edges &= inner
    gx = cv2.Sobel(g, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(g, cv2.CV_32F, 0, 1, ksize=3)
    g1, g2 = np.hypot(gx, gy), _grad(cv2.GaussianBlur(g, (0, 0), r["reblur"]))
    m1, m2 = g1[edges], g2[edges]
    turn = np.degrees(np.arctan2(gy[edges], gx[edges])) % 180.0
    bins = np.round(turn / (180.0 / EDGE_BINS)).astype(int) % EDGE_BINS

    def read(a1, a2, least):
        if len(a1) < least:
            return None, 0
        keep = a1 >= np.quantile(a1, 1 - r["edge_top"])
        ratio = a1[keep] / np.maximum(a2[keep], 1e-6)
        ratio = ratio[ratio > r["min_ratio"]]
        if len(ratio) < least:
            return None, int(len(ratio))
        s = float(np.median(np.clip(r["reblur"] / np.sqrt(ratio**2 - 1), 0, r["clip"])))
        return float(np.interp(s, r["cal_measured"], r["cal_true"])), int(len(ratio))

    per = [read(m1[bins == b], m2[bins == b], BLUR_MIN_EDGES) for b in range(EDGE_BINS)]
    return per, read(m1, m2, 1), int(len(m1))


def edge_sigma(img_bgr, region, rule=None):
    """The face's blur sigma (px) inside region (bool mask): the round blur with the mean variance of its blur over
    the edge directions (EDGE_BINS), each read down the pyramid until a level resolves it; and the number of edge
    readings used, each direction's counted once, at the level whose reading it keeps.

    Raises:
        NoEdgesError: when the region holds no usable edge.
    """
    r = FACE_BLUR if rule is None else rule
    g = luminance(img_bgr).astype(np.float32)
    var = [None] * EDGE_BINS
    count = [0] * EDGE_BINS
    done = [False] * EDGE_BINS
    pooled = found = None
    part = region
    for level in range(len(BLUR_LEVEL_LIMITS) + 1):
        per, whole, n_edges = _edge_reads(g, part, r)
        if level == 0:
            pooled, found = whole, n_edges
        for b, (s, n) in enumerate(per):
            if done[b] or s is None:
                continue
            f2 = 4.0**level
            v = s * s if level == 0 else f2 * max(s * s - BLUR_LEVEL_FLOOR**2, 0.0)
            if var[b] is None or v > var[b]:
                # A direction read again on a smaller copy keeps its larger reading and that reading's edges.
                var[b], count[b] = v, n
            done[b] = level < len(BLUR_LEVEL_LIMITS) and s <= BLUR_LEVEL_LIMITS[level]
        if all(done) or level == len(BLUR_LEVEL_LIMITS):
            break
        g = cv2.pyrDown(g)
        part = (
            cv2.resize(
                part.astype(np.uint8),
                (g.shape[1], g.shape[0]),
                interpolation=cv2.INTER_NEAREST,
            )
            > 0
        )
    used = sum(count)
    half = EDGE_BINS // 2
    pairs = [
        var[b] + var[b + half]
        for b in range(half)
        if var[b] is not None and var[b + half] is not None
    ]
    if pairs:
        # Each perpendicular pair adds up to the blur's trace; a bin left unread is a pair left out.
        return float(np.sqrt(np.mean(pairs) / 2)), used
    read = [v for v in var if v is not None]
    if read:
        # No perpendicular pair was read. A direction is left unread when a blur across it leaves no edges, so the
        # face is read as blurred as the most blurred direction that was read.
        logger.info(
            "Face blur: no two perpendicular edge directions read (read: %s); %.2f px, the most blurred one",
            [v is not None for v in var],
            float(np.sqrt(max(read))),
        )
        return float(np.sqrt(max(read))), used
    if not found:
        raise NoEdgesError("no edges inside the face to measure its blur")
    if pooled[0] is None:
        raise NoEdgesError("no edge inside the face is sharper than its re-blur")
    # No direction has BLUR_MIN_EDGES usable edges at any level (a small or plain face): it is read over all its
    # edges together, as it was before the directions were read apart.
    logger.info(
        "Face blur: no edge direction with %d usable edges; %.2f px over all %d edges",
        BLUR_MIN_EDGES,
        pooled[0],
        pooled[1],
    )
    return pooled[0], pooled[1]


# ---- the compositor's light arithmetic -------------------------------------------------------------------------


def lin64(bgr):
    c = np.asarray(bgr, np.float64) / 255.0
    return np.where(
        c <= 0.04045, c / 12.92, ((np.maximum(c, 0.04045) + 0.055) / 1.055) ** 2.4
    )


def srgb(lin):
    c = np.clip(lin, 0, 1)
    s = np.where(
        c <= 0.0031308,
        12.92 * c,
        1.055 * np.power(np.maximum(c, 0.0031308), 1 / 2.4) - 0.055,
    )
    return np.clip(np.round(s * 255.0), 0, 255).astype(np.uint8)


def log_ratio(img, out):
    return np.log(lin64(out) + EPS) - np.log(lin64(img) + EPS)
