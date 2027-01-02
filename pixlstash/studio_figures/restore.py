"""The real room put back around the drawn people (ideas 185 and 279).

The render draws the whole room again, softer than the photo and a little
changed. Here the location photo comes back everywhere except the people, what
they hold, the props drawn in a box, and the shadows on the floor:

1. The render must still show the room (idea 227's similarity outside the
   figures) and line up with the photo (idea 27's SIFT matches). It keeps the
   camera, so an offset of more than a little means something went wrong.
2. Each person is found by SAM, prompted with the box of their 3D figure, on
   the CPU. Parts of the render beside them that differ clearly from the photo
   and touch them are what they hold.
3. The floor shadow joined to their feet is carried over as darkening of the
   real floor, in linear light, not as copied pixels (idea 38).

Ruled out by the research: hiding part of a person by the figure builder's
furniture depth (279), rendering people on a plain background (184), and
putting the room back around people from a render that lost it (272).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

import cv2
import numpy as np
from PIL import Image
from scipy.ndimage import (
    binary_closing,
    binary_dilation,
    binary_erosion,
    binary_fill_holes,
    distance_transform_edt,
    gaussian_filter,
    label,
)

from pixlstash.pixl_logging import get_logger

logger = get_logger(__name__)

SAM_MODEL = "facebook/sam-vit-large"
# Idea 227: the room similarity (SSIM) outside the figures. Lost rooms scored
# at most 0.44 and kept ones at least 0.74.
ROOM_KEPT = 0.59
ROOM_WIDTH = 1024  # the width it is measured at
# Idea 27's least number of matched points that agree on one alignment.
MIN_MATCHES = 60
# The furthest a corner may be from its place, as a share of the width. The
# research's renders were under a pixel off.
MAX_OFFSET = 0.01
# Idea 179's margin around a figure that its person can be drawn in, and the
# colour difference that makes a part of the render something the person holds,
# as shares of the height and in CIE76 delta E.
WIDEN = 0.04
HELD_DE = 20.0
# The most of a person's figure, or of a prop's box, that may be drawn over the
# photo and still not be found as theirs. The photo would cover that part.
MAX_LOST = 0.1


class NotRestored(ValueError):
    """The room cannot be put back on this render; the message says why."""


@dataclass
class Subject:
    """A person, or a prop drawn in a box, whose drawn pixels stay."""

    name: str
    box: list[float]  # [x, y, w, h], fractions of the picture
    outline: np.ndarray | None = None  # their 3D figure's pixels, a boolean mask


def _lin(a: np.ndarray) -> np.ndarray:
    a = a / 255.0
    return np.where(a <= 0.04045, a / 12.92, ((a + 0.055) / 1.055) ** 2.4)


def _srgb(a: np.ndarray) -> np.ndarray:
    a = np.clip(a, 0, 1)
    return np.where(a <= 0.0031308, a * 12.92, 1.055 * a ** (1 / 2.4) - 0.055) * 255


def _lab(rgb: np.ndarray, sigma: float) -> np.ndarray:
    lab = cv2.cvtColor(rgb.astype(np.float32) / 255, cv2.COLOR_RGB2LAB)
    return gaussian_filter(lab, (sigma, sigma, 0))


def _rect(box: list[float], shape: tuple[int, int], grow: float = 0) -> np.ndarray:
    """*box* as a mask, *grow* times the height wider on every side."""
    h, w = shape
    x, y, bw, bh = box
    pad = grow * h
    out = np.zeros(shape, bool)
    out[
        max(0, round(y * h - pad)) : max(0, round((y + bh) * h + pad)),
        max(0, round(x * w - pad)) : max(0, round((x + bw) * w + pad)),
    ] = True
    return out


def room_likeness(render: Image.Image, photo: Image.Image, figures: np.ndarray):
    """How much of the room the render kept (idea 227): the mean SSIM of the
    two in grey outside *figures* grown by 2% of the height."""
    size = (ROOM_WIDTH, round(ROOM_WIDTH * photo.height / photo.width))
    a, b = (
        np.asarray(im.convert("RGB").resize(size, Image.LANCZOS), np.float64).mean(-1)
        / 255
        for im in (render, photo)
    )
    r = max(1, round(0.02 * figures.shape[0]))
    grown = cv2.dilate(figures.astype(np.uint8), np.ones((2 * r + 1,) * 2, np.uint8))
    out = cv2.resize(grown, size, interpolation=cv2.INTER_NEAREST) == 0
    if not out.any():
        return 0.0

    def mean(x):
        return cv2.blur(x, (7, 7))

    n = 49 / 48  # sample variance, as skimage's SSIM the threshold was set on
    ma, mb = mean(a), mean(b)
    va, vb = n * (mean(a * a) - ma * ma), n * (mean(b * b) - mb * mb)
    cov = n * (mean(a * b) - ma * mb)
    c1, c2 = 0.01**2, 0.03**2
    ssim = ((2 * ma * mb + c1) * (2 * cov + c2)) / (
        (ma**2 + mb**2 + c1) * (va + vb + c2)
    )
    return float(ssim[out].mean())


def line_up(
    render: Image.Image, photo: Image.Image, figures: np.ndarray
) -> Image.Image:
    """*render* moved onto *photo*, matched on the room outside *figures*. One
    that is less than a pixel off is returned as it is, so nothing is blurred.

    Raises:
        NotRestored: too few points agree, or the render is too far off.
    """
    a, b = (cv2.cvtColor(np.asarray(im), cv2.COLOR_RGB2GRAY) for im in (render, photo))
    room = (~figures).astype(np.uint8) * 255
    sift = cv2.SIFT_create(6000)
    (ka, da), (kb, db) = sift.detectAndCompute(a, room), sift.detectAndCompute(b, room)
    H, matched = None, 0
    if da is not None and db is not None and len(kb) > 1:
        good = [
            m
            for m, n in cv2.BFMatcher().knnMatch(da, db, k=2)
            if m.distance < 0.75 * n.distance
        ]
        if len(good) >= 12:
            H, inliers = cv2.findHomography(
                np.float32([ka[m.queryIdx].pt for m in good]),
                np.float32([kb[m.trainIdx].pt for m in good]),
                cv2.RANSAC,
                4.0,
            )
            matched = int(inliers.sum()) if H is not None else 0
    if matched < MIN_MATCHES:
        logger.info("Only %d points of the render match the room photo", matched)
        raise NotRestored("the render could not be lined up with the location photo")
    w, h = photo.size
    corners = np.float32([[0, 0], [w, 0], [w, h], [0, h]])
    moved = cv2.perspectiveTransform(corners[None], H)[0]
    offset = float(np.linalg.norm(moved - corners, axis=1).max())
    logger.info("The render is %.1f px off the photo (%d matches)", offset, matched)
    if offset > MAX_OFFSET * w:
        raise NotRestored("the render does not line up with the location photo")
    if offset < 1:
        return render
    return Image.fromarray(
        cv2.warpPerspective(
            np.asarray(render),
            H,
            (w, h),
            flags=cv2.INTER_CUBIC,
            borderMode=cv2.BORDER_REPLICATE,
        )
    )


def _sam():
    from pixlstash.studio_figures import room  # imports torch: only inside a job

    def build():
        with room.locked_ml_import():
            from transformers import SamModel, SamProcessor
        # Outside the import lock, so a first download does not hold it.
        return (
            room.from_pretrained_local_first(SamProcessor, SAM_MODEL),
            room.from_pretrained_local_first(SamModel, SAM_MODEL).eval(),
        )

    return room._cached(f"sam:{SAM_MODEL}", build)


def segment(im: Image.Image, box: list[float]) -> np.ndarray:
    """SAM's best mask of what *box* (``[x, y, w, h]`` fractions) holds, read on
    the part of *im* around it (idea 279), at *im*'s size.

    The box SAM is given reaches a little below *box*: a render can draw the
    shoes lower than the figure's, and SAM cut them off at the box.
    """
    import torch  # heavy: only inside a job

    proc, model = _sam()
    w, h = im.size
    pad = WIDEN * h
    x0, y0 = box[0] * w, box[1] * h
    x1, y1 = x0 + box[2] * w, min(h, y0 + box[3] * h + pad)
    left, top = max(0, round(x0 - 2 * pad)), max(0, round(y0 - pad))
    right, bottom = min(w, round(x1 + 2 * pad)), min(h, round(y1 + pad))
    prompt = [x0 - left, y0 - top, x1 - left, y1 - top]
    inputs = proc(
        im.crop((left, top, right, bottom)),
        input_boxes=[[prompt]],
        return_tensors="pt",
    )
    with torch.no_grad():
        found = model(**inputs, multimask_output=True)
    masks = proc.image_processor.post_process_masks(
        found.pred_masks, inputs["original_sizes"], inputs["reshaped_input_sizes"]
    )[0][0].numpy()
    out = np.zeros((h, w), bool)
    out[top:bottom, left:right] = masks[int(found.iou_scores[0, 0].argmax())]
    return out


def _shadow(
    ratio: np.ndarray, mask: np.ndarray, floor: np.ndarray, taken: np.ndarray
) -> np.ndarray:
    """How much the render darkened the real floor (0 to 1) in the shadow joined
    to the feet of *mask* (idea 38). The light around the shadow is the measure,
    so a render that is darker all over casts none."""
    h, w = mask.shape
    ys, xs = np.nonzero(mask)
    bottom, tall, wide = ys.max(), np.ptp(ys) + 1, np.ptp(xs) + 1
    free = floor & ~taken
    if bottom >= h - 3 or not free.any():
        return np.zeros((h, w))  # cut off by the frame's edge: no feet to cast one
    yy, xx = np.mgrid[0:h, 0:w]
    feet = np.nonzero(mask & (yy >= bottom - 0.04 * tall))[1].mean()
    e = ((xx - feet) / (1.5 * tall)) ** 2 + ((yy - bottom) / (0.5 * tall)) ** 2
    ring = (e > 1) & (e <= 1.5) & free
    norm = np.median(ratio[ring if ring.sum() > 500 else free])
    area = (e <= 1) & (yy >= bottom - 0.12 * tall) & free
    dark = np.clip(1 - ratio / norm, 0, 1) * area
    seed = binary_dilation(
        mask & (yy >= bottom - 0.06 * tall), iterations=max(1, round(0.02 * h))
    )
    under = (xx - feet) ** 2 / (0.6 * wide + 1) ** 2
    seed |= under + (yy - bottom) ** 2 / (0.05 * tall + 1) ** 2 <= 1
    parts, _ = label(dark > 0.03)
    joined = np.isin(parts, np.setdiff1d(parts[seed], [0]))
    # Faded in from 3% darkening, so the edge of the shadow does not show.
    return dark * joined * np.clip((dark - 0.03) / 0.07 * 3, 0, 1)


def put_room_back(
    render: Image.Image,
    photo: Image.Image,
    subjects: list[Subject],
    floor: np.ndarray,
    find: Callable[[Image.Image, list[float]], np.ndarray] = segment,
) -> tuple[Image.Image, np.ndarray]:
    """The location photo with the render's people in it.

    Args:
        render: The render, at the photo's size.
        photo: The location frame the render was made from.
        subjects: Everyone and everything drawn in whose pixels stay.
        floor: The photo's floor, a boolean mask of the picture.
        find: Finds what is in a box; SAM unless a test says otherwise.

    Returns:
        The new picture, and how much of each pixel is the render's (0 to 1).

    Raises:
        NotRestored: the render lost the room, does not line up with the
            photo, or a subject was not found in it, or only in part.
    """
    h, w = floor.shape
    drawn = np.zeros((h, w), bool)
    for s in subjects:
        drawn |= _rect(s.box, (h, w)) if s.outline is None else s.outline
    around = binary_dilation(drawn, iterations=max(1, round(0.02 * h)))
    # Lined up first: a few pixels off, a finely textured room scores as lost.
    off = None
    try:
        render = line_up(render, photo, around)
    except NotRestored as exc:
        off = exc
    likeness = room_likeness(render, photo, drawn)
    logger.info("The render kept the room at %.3f", likeness)
    if likeness < ROOM_KEPT:
        raise NotRestored("the render did not keep the room") from off
    if off is not None:
        raise off

    masks = []
    for s in subjects:
        if not _rect(s.box, (h, w)).any():
            raise NotRestored(f"{s.name} has no place in the picture")
        mask = find(render, s.box)
        near = _rect(s.box, (h, w), WIDEN)
        # Something else's mask, or a scrap of one, would erase the person.
        if (mask & near).sum() < max(1, 0.2 * _rect(s.box, (h, w)).sum()) or (
            mask & near
        ).sum() < 0.5 * mask.sum():
            raise NotRestored(f"{s.name} could not be found in the render")
        masks.append(mask)

    R, F = np.asarray(render, np.float64), np.asarray(photo, np.float64)
    grow = max(1, round(0.006 * h))
    apart = np.sqrt(((_lab(R, 2) - _lab(F, 2)) ** 2).sum(-1)) > HELD_DE
    different, _ = label(apart)
    # A shadow is the photo's own floor, only darker. What differs even from the
    # photo darkened to match is a thing: a bag at someone's feet.
    luma = [0.2126, 0.7152, 0.0722]
    dimmed = gaussian_filter(_lin(R) @ luma + 1e-3, 2) / gaussian_filter(
        _lin(F) @ luma + 1e-3, 2
    )
    shaded = _srgb(_lin(F) * np.minimum(dimmed, 1)[..., None])
    thing = np.sqrt(((_lab(R, 2) - _lab(shaded, 2)) ** 2).sum(-1)) > HELD_DE
    keep = np.zeros((h, w), bool)
    for s, mask in zip(subjects, masks):
        touching = np.setdiff1d(different[binary_dilation(mask, iterations=3)], [0])
        x, y, bw, bh = s.box
        beside = _rect([x - bw / 4, y, bw * 1.5, bh], (h, w))
        at_feet = _rect([x - bw / 4, y, bw * 1.5, bh + WIDEN], (h, w))
        # A shadow on the floor differs too, and is carried over below.
        held = np.isin(different, touching) & ((beside & ~floor) | (at_feet & thing))
        keep |= binary_fill_holes(
            binary_closing(binary_dilation(mask, iterations=grow) | held, iterations=3)
        )
    for s in subjects:
        if s.outline is not None:
            place, own = s.outline, apart
        else:  # a prop's box holds floor beside it too, where its shadow falls
            place, own = _rect(s.box, (h, w)), apart & (thing | ~floor)
        lost = (place & own & ~keep).sum() / max(1, place.sum())
        logger.info("%.3f of a figure or prop was drawn and not found", lost)
        if lost > MAX_LOST:
            raise NotRestored(f"{s.name} was only partly found in the render")
    everyone = np.any(masks, axis=0)
    # The person's own edge stays whole, softened by a pixel: a hard one showed
    # as a step under a shoe (idea 185).
    alpha = np.maximum(
        gaussian_filter(keep.astype(np.float64), 0.004 * h),
        gaussian_filter(binary_erosion(everyone, iterations=2).astype(np.float64), 1),
    )
    alpha[alpha < 1 / 512] = 0

    blur = 0.004 * h
    ratio = gaussian_filter(_lin(R) @ luma + 1e-3, blur) / gaussian_filter(
        _lin(F) @ luma + 1e-3, blur
    )
    taken = binary_dilation(everyone, iterations=grow) | keep
    dark = np.max([_shadow(ratio, m, floor, taken) for m in masks], axis=0)
    # Beside a person the blurred light is theirs, not the floor's, so the shadow
    # there is the nearest one outside. Without it their soft edge showed a
    # bright rim of sunlit floor.
    nearest = distance_transform_edt(taken, return_distances=False, return_indices=True)
    dark = dark[tuple(nearest)] * floor
    shade = gaussian_filter(dark, 0.003 * h)
    shade[shade < 1 / 512] = 0
    room = np.where(shade[..., None] > 0, _srgb(_lin(F) * (1 - shade[..., None])), F)
    out = room * (1 - alpha[..., None]) + R * alpha[..., None]
    return Image.fromarray(np.clip(out, 0, 255).round().astype(np.uint8)), alpha


def real_room(
    plan, render: Image.Image, photo: Image.Image, guide, floor: np.ndarray
) -> tuple[Image.Image, np.ndarray | None, str | None]:
    """*render* with the location *photo* back around what was drawn into it.

    Args:
        plan: The shoot's plan (``shoot.Plan``).
        render: The render, at the photo's size.
        photo: The location as the render was given it.
        guide: The depth guide (``figures.Guide``), for the figures' places.
        floor: The room's floor mask, at any size.

    Returns:
        The picture, how much of each pixel is the render's (0 to 1), and None;
        or the render as it was, None, and why the photo was not put back.
    """
    if any(
        (plan.setting.get(k) or "").strip() for k in ("weather", "time", "happening")
    ):
        # The photo shows neither the evening nor the rain the scene asks for.
        return render, None, "the scene sets its own weather, time or happenings"
    placed = [p for p in plan.props if p.holder is None]
    if any(p.box is None for p in placed):
        # Nothing says where the render drew it, so the photo could cover it.
        return render, None, "a prop has no holder and no place on the stage"
    subjects = [
        *(
            Subject(m.name, box, outline)
            for m, box, outline in zip(plan.cast, guide.boxes, guide.masks)
        ),
        *(Subject(p.what, p.box) for p in placed),
    ]
    on_floor = Image.fromarray(floor).resize(photo.size, Image.NEAREST)
    try:
        picture, drawn = put_room_back(render, photo, subjects, np.asarray(on_floor))
    except NotRestored as exc:
        return render, None, str(exc)
    except Exception:
        # A finishing step: the render took minutes and is worth keeping.
        logger.exception("Putting the room back failed for scene %s", plan.scene_id)
        return render, None, "the step failed, and the server's log says why"
    return picture, drawn, None
