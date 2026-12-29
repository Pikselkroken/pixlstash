"""The light sentence: where the light comes from, how soft it is and how warm, from the frame alone.

Ported from the research notebook's idea 151 (``light151.py``), which uses
idea 136's ``reader136`` (the window rule and the fixed template) and idea
18's ``light18`` (the floor-shadow reader). No language model is involved.

- Window rule (idea 45, in 136): the bright pixels of the frame, Depth-Anything
  depth, and whether each bright pixel is behind, left, right or above the
  people's span. The class with the most pixels wins.
- Shadow softness (idea 18): the darkness of the floor on the side the shadows
  fall. A small ``contrast_log`` means soft light. If the floor cannot be read,
  the stated default is 'soft'. Floor the camera does not see (no sample
  reached it) is unknown, not dark, and a direction counts only where the
  floor was seen on both sides of the feet.
- Template: a fixed sentence built from those readings. There is no skin reading
  here, because the sentence comes before any render.

The floor geometry comes from the room (``Room``): the horizon, the focal
length and the camera height, scaled to the size the floor is read at.
"""

from __future__ import annotations

import numpy as np
from PIL import Image
from scipy.ndimage import gaussian_filter, map_coordinates

from pixlstash.pixl_logging import get_logger
from pixlstash.studio_figures.room import (
    ADE_FLOOR,
    ADE_MODEL,
    Room,
    depth_pipeline,
    parse,
)

logger = get_logger(__name__)

SOFT_MAX = 0.35  # idea 18's contrast_log below this: soft light
OUT = (2720, 1536)  # the floor is read at the Studio takes' size (idea 18's OUT)


def floor_size(width: int, height: int) -> tuple[int, int]:
    """The size the floor is read at: OUT's width, the frame's own shape.

    Floor's one focal length serves both axes, so the frame is never
    squeezed: a 16:9 frame reads at 2720 x 1530, within 0.4% of idea 18's
    2720 x 1536.
    """
    return OUT[0], round(OUT[0] * height / width)


LEG_M = 0.12  # the width of a thin standing thing, in metres (idea 18)
RADII = np.linspace(0.04, 0.30, 14)
ANG = np.deg2rad(np.arange(0, 360, 10))
WINDOW_W = 768  # idea 45 reads the window rule on a 768 px wide copy


class Floor:
    """A level camera: a row v below the horizon row vh sees the floor at depth Z = f * Hc / (v - vh).

    Attributes:
        W: Width of the floor picture in pixels.
        H: Height of the floor picture in pixels.
        vh: Horizon row in pixels.
        hc: Camera height in metres.
        f: Focal length in pixels.
        cx: Principal point column in pixels.
    """

    def __init__(self, room: Room, size: tuple[int, int] = OUT):
        """Scale the room's geometry from the frame to the floor picture's size.

        Args:
            room: The room read from the frame.
            size: The floor picture's (width, height).
        """
        self.W, self.H = size
        sx, sy = self.W / room.width, self.H / room.height
        self.vh = room.vp_y * sy
        self.hc = room.eye_m
        self.f = room.f_px * sx
        self.cx = self.W / 2

    def to_floor(self, u, v):
        """Image (u, v) to floor (X, Z) in metres; v must be below the horizon."""
        z = self.f * self.hc / (v - self.vh)
        return (u - self.cx) * z / self.f, z

    def to_image(self, x, z):
        """Floor (X, Z) in metres to image (u, v)."""
        return self.cx + self.f * x / z, self.vh + self.f * self.hc / z

    def ppm(self, v):
        """Pixels per metre (upright, at the floor depth seen at row v)."""
        return (v - self.vh) / self.hc


def lum(im: Image.Image) -> np.ndarray:
    """Linear luminance (Rec. 709) of an sRGB picture, 0-1."""
    a = np.asarray(im, np.float32) / 255
    a = np.where(a <= 0.04045, a / 12.92, ((a + 0.055) / 1.055) ** 2.4)
    return 0.2126 * a[..., 0] + 0.7152 * a[..., 1] + 0.0722 * a[..., 2]


def shading(logy: np.ndarray, floor: np.ndarray, geo: Floor) -> np.ndarray:
    """Local darkening on the floor: log Y minus the floor-only Gaussian level (sigma ~0.6 m at each row's depth).

    Approximated by three bands of rows, as in idea 18.
    """
    s = np.full(logy.shape, np.nan, np.float32)
    rows = np.arange(geo.H)
    for lo, hi in ((0.0, 0.45), (0.45, 0.7), (0.7, 1.0)):
        band = (rows >= geo.vh + lo * (geo.H - geo.vh)) & (
            rows < geo.vh + hi * (geo.H - geo.vh) + 1
        )
        if not band.any():
            continue
        vmid = geo.vh + (lo + hi) / 2 * (geo.H - geo.vh)
        sig = max(3.0, 0.6 * geo.ppm(vmid))
        w = gaussian_filter(floor.astype(np.float32), sig)
        lvl = gaussian_filter(
            np.where(floor, logy, 0).astype(np.float32), sig
        ) / np.maximum(w, 1e-6)
        s[band] = (logy - lvl)[band]
    s[~floor] = np.nan
    return s


def bases(floor: np.ndarray, geo: Floor) -> np.ndarray:
    """Feet of thin standing things: floor pixels with something not-floor just above and floor to both sides.

    Returns:
        An (n, 2) float array of (u, v) pixels.
    """
    H, W = floor.shape
    out = []
    for v in range(int(geo.vh) + 20, H - 2, 2):
        half = max(2, int(LEG_M * geo.ppm(v)))
        above = ~floor[v - 3]
        row = floor[v]
        for u in np.nonzero(row & above)[0][::2]:
            l0, r0 = max(0, u - half), min(W, u + half + 1)
            if (
                row[l0:u].any()
                and row[u + 1 : r0].any()
                and floor[v + 1 : v + 4, u].all()
            ):
                # the thing above must end here (a foot): its pixel run above is narrow
                run = ~floor[v - 3, l0:r0]
                if run.mean() < 0.8:
                    out.append((u, v))
    return np.array(out, float).reshape(-1, 2)


def profile(s: np.ndarray, pts: np.ndarray, geo: Floor):
    """Mean shading at floor-plane offsets (radius x direction) around every base: (len(RADII), len(ANG))."""
    acc = np.zeros((len(RADII), len(ANG)))
    cnt = np.zeros_like(acc)
    for u, v in pts:
        x0, z0 = geo.to_floor(u, v)
        for i, r in enumerate(RADII):
            xs, zs = x0 + r * np.cos(ANG), z0 + r * np.sin(ANG)
            ok = zs > 0.3
            uu, vv = geo.to_image(xs[ok], zs[ok])
            val = map_coordinates(s, [vv, uu], order=0, cval=np.nan)
            j = np.nonzero(ok)[0]
            good = ~np.isnan(val)
            acc[i, j[good]] += val[good]
            cnt[i, j[good]] += 1
    # A cell no sample reached is unknown (NaN), never 0: a 0 there reads as darkness.
    prof = np.full_like(acc, np.nan)
    np.divide(acc, cnt, out=prof, where=cnt > 0)
    return prof, cnt


def lobe(prof: np.ndarray) -> dict:
    """Direction, contrast, ambient level, angular width and length of the dark lobe of a profile.

    A NaN cell of *prof* is floor no sample reached. It is left out of every
    mean, and a direction counts only when the floor was seen both on its side
    and on the opposite side (``paired_bins``). With no such pair there is no
    contrast to read: ``contrast_log`` is 0 and the direction is None.
    """
    seen = ~np.isnan(prof[:4])  # radii 0.04-0.10 m
    n = seen.sum(0)
    near = np.where(n > 0, np.nansum(prof[:4], 0) / np.maximum(n, 1), np.nan)
    have = ~np.isnan(near)
    support = np.convolve(np.pad(have.astype(float), 2, "wrap"), np.ones(5), "valid")
    total = np.convolve(
        np.pad(np.where(have, near, 0.0), 2, "wrap"), np.ones(5), "valid"
    )
    sm = np.where(support > 0, total / np.maximum(support, 1), np.nan)
    half_turn = len(ANG) // 2
    paired = have & np.roll(have, -half_turn)
    if not paired.any():
        return {
            "azimuth_deg": None,
            "argmin_deg": None,
            "contrast_log": 0.0,
            "ambient_log": float(-np.nanmean(near)) if have.any() else None,
            "width_deg": 0,
            "length_m": None,
            "paired_bins": 0,
        }
    k = int(np.argmin(np.where(paired, sm, np.inf)))
    opp = (k + half_turn) % len(ANG)
    contrast = float(sm[opp] - sm[k])  # log units, >0 = darker on side k
    half = sm[opp] - contrast / 2
    width = 10 * (1 + sum(1 for d in range(1, 18) if sm[(k + d) % 36] < half) + sum(1 for d in range(1, 18) if sm[(k - d) % 36] < half))  # fmt: skip
    along = prof[:, k] - prof[:, opp]
    ln = float(RADII[-1])
    for r, a in zip(RADII, along):
        if a > along[0] / 2:
            ln = float(r)
    # a weighted circular mean of darkness on the near ring (refines the 10-degree argmin)
    wgt = np.nan_to_num(np.clip(np.nanmax(sm) - sm, 0, None))
    az = float(
        np.rad2deg(np.arctan2((wgt * np.sin(ANG)).sum(), (wgt * np.cos(ANG)).sum()))
        % 360
    )
    return dict(azimuth_deg=az, argmin_deg=float(np.rad2deg(ANG[k])), contrast_log=contrast,
                ambient_log=float(-np.nanmean(sm)), width_deg=width, length_m=ln,
                paired_bins=int(paired.sum()))  # fmt: skip


def gradient(logy: np.ndarray, floor: np.ndarray, geo: Floor) -> dict:
    """Direction (floor plane) in which the floor's large-scale brightness rises, by a plane fit of log Y."""
    vs, us = np.nonzero(floor)
    keep = vs > geo.vh + 10
    vs, us = vs[keep][::7], us[keep][::7]
    x, z = geo.to_floor(us.astype(float), vs.astype(float))
    ok = z < np.percentile(z, 95)
    A = np.c_[np.ones(ok.sum()), x[ok], z[ok]]
    coef, *_ = np.linalg.lstsq(A, logy[vs[ok], us[ok]], rcond=None)
    return dict(toward_light_deg=float(np.rad2deg(np.arctan2(coef[2], coef[1])) % 360),
                per_m=float(np.hypot(coef[1], coef[2])))  # fmt: skip


def shadow_reading(frame: Image.Image, room: Room) -> dict:
    """Idea 18's floor-shadow reading of the frame, with the room's geometry.

    Args:
        frame: The RGB frame the room was read from.
        room: The room read from that frame.

    Returns:
        The reading, with bases (the number of feet found), contrast_log and the lobe values.
    """
    size = floor_size(*frame.size)
    im = frame.convert("RGB").resize(size, Image.LANCZOS)
    geo = Floor(room, size)
    floor = np.isin(parse(im, ADE_MODEL), ADE_FLOOR)
    logy = np.log(lum(im) + 1e-3)
    s = shading(logy, floor, geo)
    pts = bases(floor, geo)
    prof, _ = profile(s, pts, geo)
    res = dict(focal_px=geo.f, horizon_px=geo.vh, camera_m=geo.hc, floor_share=float(floor.mean()),
               bases=len(pts), **lobe(prof), gradient=gradient(logy, floor, geo))  # fmt: skip
    # the shadow direction is AWAY from the light; the gradient reading points TOWARDS it
    res["gradient_shadow_deg"] = (res["gradient"]["toward_light_deg"] + 180) % 360
    res["agree_deg"] = float(
        abs((res["azimuth_deg"] - res["gradient_shadow_deg"] + 180) % 360 - 180)
    )
    return res


def window_rule(
    im: Image.Image, boxes: list[list[float]], size: tuple[int, int]
) -> dict:
    """Idea 45's rule, unchanged in its steps, on the whole picture.

    Bright pixels (top 3% and above 200), Depth-Anything depth, and each bright
    pixel is behind, left, right or above the people's span.

    Args:
        im: The RGB picture.
        boxes: Each person as (x0, y0, x1, y1) in pixels of a picture ``size`` wide.
        size: The (width, height) the boxes are in.

    Returns:
        The main class, the pixel counts per class and the warmth measure.
    """
    im = im.convert("RGB")
    im = im.resize((WINDOW_W, round(WINDOW_W * im.height / im.width)), Image.LANCZOS)
    rgb = np.asarray(im, np.float32)
    y = rgb @ np.array([0.2126, 0.7152, 0.0722], np.float32)
    d = np.asarray(
        depth_pipeline()(im)["depth"].resize(im.size, Image.BICUBIC), np.float32
    )
    d = (d - d.min()) / max(1e-6, d.max() - d.min())
    h, w = y.shape
    W, H = size
    x0 = min(b[0] for b in boxes) / W
    x1 = max(b[2] for b in boxes) / W
    feet = [((b[0] + b[2]) / 2 / W, b[3] / H) for b in boxes]

    def foot_depth(fx: float, fy: float) -> float:
        row = min(h - 1, max(0, int(fy * h)))
        col = min(w - 1, max(0, int(fx * w)))
        return float(d[max(0, row - 3) : min(h, row + 3), col].mean())

    fd = float(np.median([foot_depth(fx, fy) for fx, fy in feet]))
    bright = (y >= np.percentile(y, 97)) & (y > 200)
    share = float(bright.mean())
    yy, xx = np.nonzero(bright)
    xf, dd = xx / w, d[yy, xx]
    cls = np.where(
        xf < x0 - 0.1,
        "left",
        np.where(xf > x1 + 0.1, "right", np.where(dd < fd, "behind", "above")),
    )
    counts = {k: int((cls == k).sum()) for k in ("behind", "left", "right", "above")}
    main = "front" if share < 0.005 else max(counts, key=counts.get)
    warm = float((rgb[bright][:, 0] - rgb[bright][:, 2]).mean()) if share else 0.0
    return dict(main=main, counts=counts, bright_share=round(share, 4), red_minus_blue=round(warm, 1),
                people_x=[round(x0, 3), round(x1, 3)], feet_depth=round(fd, 3))  # fmt: skip


def combine(win: dict, sh: dict) -> dict:
    """Idea 136's fixed template, without a skin reading.

    Args:
        win: The window rule's reading (window_rule).
        sh: The shadow reading, with contrast_log.

    Returns:
        The sentence and the rules it was built from.
    """
    side = win["main"] if win["main"] in ("left", "right") else None
    side_from = "window" if side else "none"
    back = win["main"] == "behind"
    front = win["main"] == "front"
    soft = "soft" if sh["contrast_log"] < SOFT_MAX else "clear but soft-edged"
    rb = win["red_minus_blue"]
    warmth = (
        "warm"
        if rb > 25
        else "slightly warm"
        if rb > 5
        else "cool"
        if rb < -10
        else None
    )
    where = []
    if side:
        where.append(f"from the {side}")
    if back:
        where.append("from behind the people")
    if front:
        where.append("from in front of the people")
    if not where:
        where.append("from above")
    light = (
        "The light comes "
        + " and ".join(where)
        + ", "
        + ("soft" if soft == "soft" else "fairly direct")
    )
    light += f", {warmth}" if warmth else ""
    away = []
    if side:
        away.append("to the " + {"right": "left", "left": "right"}[side])
    if back:
        away.append("towards the camera")
    if front:
        away.append("away from the camera")
    shadow = f"each person casts a {soft} shadow on the floor" + (" that falls " + " and ".join(away) if away else " around their feet")  # fmt: skip
    return dict(sentence=f"{light}; {shadow}.", side=side, side_from=side_from, mean_skin_side_share=0.0,
                backlit=back, softness=soft, warmth=warmth, shadow_away=away)  # fmt: skip


def light_sentence(
    frame: Image.Image, boxes: list[list[float]], room: Room
) -> tuple[str, dict]:
    """The template sentence and the reading behind it (JSON-able), as light151 builds it.

    Args:
        frame: The RGB frame the room was read from.
        boxes: Each person's [x, y, w, h] as fractions of the frame (the figures' boxes).
        room: The room read from the frame.

    Returns:
        The sentence and a JSON-able reading: the window rule, the shadow
        reading (or the 'soft' default), and the combine rules.
    """
    frame = frame.convert("RGB")
    W, H = frame.size
    px = [[b[0] * W, b[1] * H, (b[0] + b[2]) * W, (b[1] + b[3]) * H] for b in boxes]
    win = window_rule(frame, px, (W, H))
    try:
        m = shadow_reading(frame, room)
    except Exception as e:  # the reader may not find the floor; then the stated default
        logger.warning(
            "Idea 18 floor reader failed on a %dx%d frame; using the default 'soft': %r",
            W,
            H,
            e,
        )
        sh = dict(contrast_log=0.0, source="default 'soft' (the idea 18 reader failed)")
    else:
        if m["bases"] > 0 and m["paired_bins"] == 0:
            logger.info(
                "Idea 18 floor reader found %d floor bases on a %dx%d frame but no floor "
                "on opposite sides of them; using the default 'soft'",
                m["bases"],
                W,
                H,
            )
            sh = {
                "contrast_log": 0.0,
                "bases": m["bases"],
                "source": "default 'soft' (idea 18 reader saw no floor on opposite sides)",
            }
        elif m["bases"] > 0:
            sh = dict(
                contrast_log=round(m["contrast_log"], 3),
                bases=m["bases"],
                source="idea 18 reader on the frame",
            )
        else:
            logger.info(
                "Idea 18 floor reader found no floor bases on a %dx%d frame; using the default 'soft'",
                W,
                H,
            )
            sh = dict(
                contrast_log=0.0,
                bases=0,
                source="default 'soft' (idea 18 reader found no floor bases)",
            )
    res = dict(window=win, shadow18=sh, **combine(win, sh))
    return res["sentence"], res
