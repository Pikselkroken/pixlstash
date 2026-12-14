"""The location's own fine texture, copied as noise with the same spectrum (idea 67, arm S).

Ported from the research notebook's idea 67 (``grain67.py``, arm S only). On a
real location photo, the plain areas (walls, floors with no big edge) carry a
fine texture: camera grain and the paper or plaster texture. ``spectrum``
measures how strong that texture is at each size, as a radial power spectrum
per channel (Y, Cb, Cr), and ``add_grain`` adds noise with that spectrum to a
picture, at STRENGTH, with the face ovals left out (idea 186). The research
puts it on the people only, after the real room is put back around them; the
Studio does not put the room back yet, so the drawn room takes it too.
Nothing is written by a language model, and everything runs on the CPU.
"""

from __future__ import annotations

import numpy as np
from PIL import Image
from scipy.ndimage import gaussian_filter

from pixlstash.pixl_logging import get_logger

logger = get_logger(__name__)

T = 64  # plain 64 px tiles
STRENGTH = 0.87  # the grain on the people, as a share of the location's own (idea 186)
_WIN = np.outer(np.hanning(T), np.hanning(T))
_fy, _fx = np.meshgrid(np.fft.fftfreq(T), np.fft.fftfreq(T), indexing="ij")
_RAD = np.hypot(_fx, _fy) / 0.5  # 1 = Nyquist (2 px period); 0.5 = 4 px; 0.25 = 8 px
RBINS = np.linspace(0, 1.42, 30)

M = np.array(
    [[0.299, 0.587, 0.114], [-0.168736, -0.331264, 0.5], [0.5, -0.418688, -0.081312]]
)
MI = np.linalg.inv(M)


def _ycc(rgb: np.ndarray) -> np.ndarray:
    """BT.601 YCbCr, 0-255, chroma centred on 0 (not offset by 128)."""
    return rgb @ M.T


def _rgb_of(y: np.ndarray) -> np.ndarray:
    """Inverse of _ycc."""
    return y @ MI.T


def spectrum(frame: Image.Image) -> dict:
    """The frame's plain-area fine texture as a radial power spectrum, per channel (Y, Cb, Cr).

    Plain 64 px tiles (no big edge, not nearly flat), a Hann window, and per
    tile the power per frequency bin normalised so that its mean over bins is
    the tile's variance (8-bit levels squared). The median over tiles in each
    radial bin is kept. Only frequencies finer than 8 px count.

    Args:
        frame: The RGB picture to measure (the location photo, at its own size).

    Returns:
        A JSON-able dict: tiles (the number of plain tiles), rbins (the radial
        bin edges, in Nyquist units) and power (3 lists, one per channel, one
        value per bin).

    Raises:
        ValueError: When the picture has no plain 64 px tile to measure.
    """
    X = _ycc(np.asarray(frame.convert("RGB"), np.float64))
    Y = X[..., 0]
    g = np.hypot(*np.gradient(gaussian_filter(Y / 255, 4)))
    prof = []
    for y in range(0, Y.shape[0] - T + 1, T):
        for x in range(0, Y.shape[1] - T + 1, T):
            if (
                g[y : y + T, x : x + T].max() > 0.02
                or Y[y : y + T, x : x + T].std() < 0.005 * 255
            ):
                continue
            tp = []
            for c in range(3):
                t = X[y : y + T, x : x + T, c]
                pw = np.abs(np.fft.fft2((t - t.mean()) * _WIN)) ** 2 / (_WIN**2).sum()
                tp.append(
                    [
                        pw[(_RAD >= a) & (_RAD < b)].mean()
                        for a, b in zip(RBINS[:-1], RBINS[1:])
                    ]
                )
            prof.append(tp)
    if not prof:
        logger.error(
            "No plain %d px tile in a %dx%d picture: no fine texture to measure",
            T,
            *frame.size,
        )
        raise ValueError(
            f"no plain {T} px tile in a {frame.size[0]}x{frame.size[1]} picture"
        )
    med = np.median(np.array(prof), 0)  # (3, bins)
    return {"tiles": len(prof), "rbins": RBINS.tolist(), "power": med.tolist()}


def add_grain(
    picture: Image.Image,
    spec: dict,
    seed: int,
    k: float = 1.0,
    where: np.ndarray | None = None,
) -> Image.Image:
    """Add noise with the measured fine spectrum to a picture.

    Args:
        picture: The RGB picture to grain.
        spec: The dict from spectrum().
        seed: The seed of the noise, so the same seed gives the same grain.
        k: The amplitude: 1.0 is the location's own level.
        where: How much of the grain each pixel takes, 0 to 1, as a
            (height, width) array. None: all of it, everywhere.

    Returns:
        A new RGB picture.
    """
    rgb = np.asarray(picture.convert("RGB"), np.float64)
    rng = np.random.default_rng(seed)
    mids = (np.array(spec["rbins"][:-1]) + np.array(spec["rbins"][1:])) / 2
    h, w = rgb.shape[:2]
    fy, fx = np.meshgrid(np.fft.fftfreq(h), np.fft.fftfreq(w), indexing="ij")
    rad = np.hypot(fx, fy) / 0.5
    taper = np.clip(
        (rad - 0.2) / 0.05, 0, 1
    )  # nothing coarser than 10 px, full from 8 px
    X = _ycc(rgb)
    weight = k if where is None else k * np.asarray(where, np.float64)
    for c in range(3):
        amp = np.sqrt(np.interp(rad, mids, spec["power"][c])) * taper
        X[..., c] += weight * np.real(
            np.fft.ifft2(np.fft.fft2(rng.normal(0, 1, (h, w))) * amp)
        )
    return Image.fromarray(np.clip(np.round(_rgb_of(X)), 0, 255).astype(np.uint8))
