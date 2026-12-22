"""Colour arithmetic shared by every layer: exact sRGB <-> CIELAB, the darkening law, and how blurred a
face is."""

from __future__ import annotations

import cv2
import numpy as np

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


# ---- how blurred a face is -------------------------------------------------------------------------------------

# The re-blur gradient ratio at the face's strongest edges (Zhuo & Sim 2011): an edge blurred by sigma s has
# gradient peak ratio R = sqrt(s^2 + r^2) / s against a re-blur of r. Calibrated from disc edges.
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


def edge_sigma(img_bgr, region, rule=None):
    """Median edge blur sigma (px) inside region (bool mask), and the number of edge pixels used.

    Raises:
        NoEdgesError: when the region holds no usable edge.
    """
    r = FACE_BLUR if rule is None else rule
    g = luminance(img_bgr).astype(np.float32)
    g8 = np.clip(g, 0, 255).astype(np.uint8)
    lo, hi = r["canny"]
    edges = cv2.Canny(cv2.GaussianBlur(g8, (0, 0), r["pre_blur"]), lo, hi) > 0
    inner = (
        cv2.erode(region.astype(np.uint8), np.ones((r["erode"], r["erode"]), np.uint8))
        > 0
    )
    edges &= inner
    g1, g2 = _grad(g), _grad(cv2.GaussianBlur(g, (0, 0), r["reblur"]))
    m1, m2 = g1[edges], g2[edges]
    if not len(m1):
        raise NoEdgesError("no edges inside the face to measure its blur")
    keep = m1 >= np.quantile(m1, 1 - r["edge_top"])
    ratio = m1[keep] / np.maximum(m2[keep], 1e-6)
    ratio = ratio[ratio > r["min_ratio"]]
    if not len(ratio):
        raise NoEdgesError("no edge inside the face is sharper than its re-blur")
    s = float(np.median(np.clip(r["reblur"] / np.sqrt(ratio**2 - 1), 0, r["clip"])))
    return float(np.interp(s, r["cal_measured"], r["cal_true"])), int(len(ratio))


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
