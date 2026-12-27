"""Built-in saturation match: tone down people more colourful than their room.

A composed picture often has its people rendered louder than the room they stand
in. For each person whose face is more colourful than the room around them, this
lowers that whole person's colour toward the room. It only ever lowers colour,
and every pixel beyond a person's softened outline (a pixel or two wide) is
returned byte for byte.

The rule comes from the composed-images research (ideas 256, 263, 269, 275,
284, 292, 298):

- **The room** is the median HSV saturation in a ring around the person: their
  outline grown by a quarter of their height, other people and fully
  transparent pixels left out (``_room_ring``, the one place to change what
  counts as room).
- **The face decides.** A face may sit up to ``ALLOWANCE`` above the room before
  anything is cut; a coat, however loud, never decides how far a person goes.
- **A cut** takes the face to ``room + ALLOWANCE``, keeps at most ``MAX_KEPT``
  of the person's colour, and never takes a face below ``FACE_FLOOR`` (the 10th
  percentile of faces in real photos).
- **Strength** is how much of that cut is made, 25 / 50 / 80 / 100 %.

The edit moves colour toward grey in linear light with the luminance held
(``c' = Y + k (c - Y)``), so hue and lightness stay.

People and faces come from a SegFormer human parser (the GPU when there is one).
"""

from __future__ import annotations

from typing import Any, Callable, NamedTuple

import cv2
import numpy as np
from PIL import Image

from pixlstash.image_plugins.base import ImagePlugin
from pixlstash.pixl_logging import get_logger
from pixlstash.utils.accelerator import resolve_device
from pixlstash.utils.model_utils import from_pretrained_local_first, locked_ml_import

logger = get_logger(__name__)

PARSER = "sayeed99/segformer_b3_clothes"
PARSER_REVISION = "6c12f0e4edd353fb65d4e3f9d90fdabaefea6d9e"
BACKGROUND, FACE = 0, 11  # the parser's ATR labels
PARSE_MEAN = np.array([0.485, 0.456, 0.406], np.float32)
PARSE_STD = np.array([0.229, 0.224, 0.225], np.float32)
FIND_SIDE = 1024  # long side the whole picture is parsed at to find people
CROP_SIDE = 768  # long side each person's crop is parsed at (idea 269)
CROP_PAD = 0.25  # of the found height, added round each person's crop
MIN_PERSON_SHARE = 0.002  # of the frame; smaller blobs are not cast members
MIN_FACE_PX = 400  # at full size; a smaller face is not measured
WORK_WIDTH = 2400  # the room is measured at this width (idea 256)

RING_GROW = 0.25  # of the person's height
RING_CLEAR = 0.02  # other people, grown by this share of the height, are left out
ALLOWANCE = 69.0  # HSV S (0-255) a face may sit above its room (idea 269)
MAX_KEPT = 0.85  # a cut keeps at most this share of the colour (idea 292)
FACE_FLOOR = 53.0  # no face is taken below this HSV S (idea 263)
STRENGTHS = [25, 50, 80, 100]
DEFAULT_STRENGTH = 80

REC709 = np.array([0.2126, 0.7152, 0.0722], np.float32)

# (rgb8, long side to parse at, (h, w) to answer at) -> int label map
Parse = Callable[[np.ndarray, int, tuple[int, int]], np.ndarray]


class Person(NamedTuple):
    """One person found in a picture.

    A named tuple, not a dataclass: the plugin registry loads this file
    without entering it in ``sys.modules``, which a dataclass needs.

    Attributes:
        box: ``(y0, y1, x0, x1)`` of ``mask`` in the full picture.
        mask: The person's pixels inside ``box``.
        face_s: Median HSV saturation of their face.
        face_lin: Their face's pixels in linear light, ``(N, 3)``.
    """

    box: tuple[int, int, int, int]
    mask: np.ndarray
    face_s: float
    face_lin: np.ndarray

    @property
    def height(self) -> int:
        ys = np.nonzero(self.mask.any(axis=1))[0]
        return int(ys[-1] - ys[0] + 1)


def to_linear(rgb8: np.ndarray) -> np.ndarray:
    s = rgb8.astype(np.float32) / 255
    return np.where(s <= 0.04045, s / 12.92, ((s + 0.055) / 1.055) ** 2.4)


def to_8bit(lin: np.ndarray) -> np.ndarray:
    lin = np.clip(lin, 0, 1)
    s = np.where(lin <= 0.0031308, lin * 12.92, 1.055 * lin ** (1 / 2.4) - 0.055)
    return (s * 255 + 0.5).astype(np.uint8)


def saturation(rgb8: np.ndarray) -> np.ndarray:
    return cv2.cvtColor(np.ascontiguousarray(rgb8), cv2.COLOR_RGB2HSV)[..., 1]


def _desaturated(lin: np.ndarray, k: float) -> np.ndarray:
    luma = (lin @ REC709)[..., None]
    return luma + k * (lin - luma)


def _median_s(lin_px: np.ndarray, k: float) -> float:
    return float(np.median(saturation(to_8bit(_desaturated(lin_px, k))[None])[0]))


def _match_k(lin_px: np.ndarray, target: float) -> float:
    """Colour kept so the pixels' median saturation is *target* (it rises with k)."""
    lo, hi = 0.0, 1.0
    for _ in range(20):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if _median_s(lin_px, mid) < target else (lo, mid)
    return (lo + hi) / 2


def find_people(rgb8: np.ndarray, parse: Parse) -> list[Person]:
    """Every person with a measurable face, at full size.

    The whole picture is parsed small to find the people, then each person's
    box is parsed again at ``CROP_SIDE`` for their outline and face.
    """
    H, W = rgb8.shape[:2]
    scale = FIND_SIDE / max(H, W)
    small_hw = (max(1, round(H * scale)), max(1, round(W * scale)))
    blobs = (parse(rgb8, FIND_SIDE, small_hw) != BACKGROUND).astype(np.uint8)
    count, labels, stats, _ = cv2.connectedComponentsWithStats(blobs)
    people = []
    claimed = np.zeros((H, W), bool)
    sy, sx = H / small_hw[0], W / small_hw[1]
    for i in range(1, count):
        if stats[i, cv2.CC_STAT_AREA] < MIN_PERSON_SHARE * blobs.size:
            continue
        # A generous box: the small parse loses dark legs against a dark
        # floor, and the crop's own parse finds them again.
        x, y, w, h = stats[i, :4]
        pad = int(CROP_PAD * h)
        y0, y1 = max(0, int((y - pad) * sy)), min(H, int((y + h + pad) * sy) + 1)
        x0, x1 = max(0, int((x - pad) * sx)), min(W, int((x + w + pad) * sx) + 1)
        blob = cv2.resize(
            (labels == i).astype(np.uint8), (W, H), interpolation=cv2.INTER_NEAREST
        )[y0:y1, x0:x1].astype(bool)
        if claimed[y0:y1, x0:x1][blob].mean() > 0.5:
            continue  # a piece of someone already found
        crop = rgb8[y0:y1, x0:x1]
        parsed = parse(crop, CROP_SIDE, crop.shape[:2])
        # The parts of the crop's people that touch this blob: a neighbour
        # standing apart in the crop is their own person.
        # ponytail: people who touch are one person to this; split them by
        # face if a crowd scene needs it.
        _, parts = cv2.connectedComponents((parsed != BACKGROUND).astype(np.uint8))
        touching = np.unique(parts[blob & (parts > 0)])
        mask = np.isin(parts, touching) & (parts > 0)
        claimed[y0:y1, x0:x1] |= mask
        if mask.sum() < MIN_PERSON_SHARE * H * W:
            continue
        face = (parsed == FACE) & mask
        if face.sum() < MIN_FACE_PX:
            logger.debug(
                "Saturation match: a person at %s has no measurable face "
                "(%d px); left alone.",
                (y0, y1, x0, x1),
                int(face.sum()),
            )
            continue
        face_rgb = crop[face]
        people.append(
            Person(
                box=(y0, y1, x0, x1),
                mask=mask,
                face_s=float(np.median(saturation(face_rgb[None])[0])),
                face_lin=to_linear(face_rgb),
            )
        )
    return people


def _room_ring(
    person: np.ndarray,
    everyone: np.ndarray,
    height: float,
    alpha: np.ndarray | None = None,
) -> np.ndarray:
    """The room around one person: within ``RING_GROW`` of their height, nobody in it.

    Both masks, and the *alpha* of a picture with transparency, are at the
    working size. Distance transforms rather than a dilation by a disk: the
    same set, at a cost that does not grow with the person.
    """
    outside = np.where(person, 0, 255).astype(np.uint8)
    near = (
        cv2.distanceTransform(outside, cv2.DIST_L2, cv2.DIST_MASK_PRECISE)
        <= RING_GROW * height
    )
    nobody = np.where(everyone, 0, 255).astype(np.uint8)
    clear = (
        cv2.distanceTransform(nobody, cv2.DIST_L2, cv2.DIST_MASK_PRECISE)
        > RING_CLEAR * height
    )
    ring = near & clear
    return ring if alpha is None else ring & (alpha > 0)


def room_saturations(
    rgb8: np.ndarray, people: list[Person], alpha: np.ndarray | None = None
) -> list[float | None]:
    """Each person's room level, ``None`` where nothing of the room shows."""
    H, W = rgb8.shape[:2]
    scale = min(1.0, WORK_WIDTH / W)
    wh, ww = max(1, round(H * scale)), max(1, round(W * scale))
    work = (
        rgb8
        if scale == 1.0
        else np.asarray(Image.fromarray(rgb8).resize((ww, wh), Image.LANCZOS))
    )
    work_s = saturation(work)
    if alpha is not None and scale != 1.0:
        alpha = cv2.resize(alpha, (ww, wh), interpolation=cv2.INTER_NEAREST)
    masks = []
    for p in people:
        full = np.zeros((H, W), np.uint8)
        y0, y1, x0, x1 = p.box
        full[y0:y1, x0:x1] = p.mask
        masks.append(
            cv2.resize(full, (ww, wh), interpolation=cv2.INTER_NEAREST).astype(bool)
        )
    everyone = np.any(masks, axis=0) if masks else np.zeros((wh, ww), bool)
    levels: list[float | None] = []
    for p, m in zip(people, masks):
        ring = _room_ring(m, everyone, p.height * scale, alpha)
        levels.append(float(np.median(work_s[ring])) if ring.any() else None)
    return levels


def colour_kept(person: Person, room_s: float, strength: float) -> float:
    """The share of the person's colour kept, 1.0 for no change.

    *strength* is 0-1: how much of the full cut is made.
    """
    if person.face_s - room_s <= ALLOWANCE:
        return 1.0
    k = min(_match_k(person.face_lin, room_s + ALLOWANCE), MAX_KEPT)
    k = max(k, _match_k(person.face_lin, FACE_FLOOR))
    return 1.0 - strength * (1.0 - k)


def saturation_match(
    rgb8: np.ndarray,
    parse: Parse,
    strength: float,
    alpha: np.ndarray | None = None,
) -> np.ndarray:
    """The whole step on one RGB picture. Returns *rgb8* itself when nobody is cut.

    *alpha* is the HxW uint8 alpha of a picture with transparency.
    """
    people = find_people(rgb8, parse)
    if not people or strength <= 0:
        return rgb8
    H, W = rgb8.shape[:2]
    kmap = np.ones((H, W), np.float32)
    for person, room_s in zip(people, room_saturations(rgb8, people, alpha)):
        if room_s is None:
            logger.debug(
                "Saturation match: no room shows around the person at %s; left alone.",
                person.box,
            )
            continue
        k = colour_kept(person, room_s, strength)
        if k >= 1.0:
            continue
        y0, y1, x0, x1 = person.box
        feather = cv2.GaussianBlur(
            person.mask.astype(np.float32), (0, 0), max(1.0, 0.002 * person.height)
        )
        new = 1 + feather * (k - 1)
        here = kmap[y0:y1, x0:x1]
        # Where two people overlap, the gentler change wins (idea 269).
        take = (new < 1) & ((here == 1) | (new > here))
        here[take] = new[take]
    changed = kmap < 1
    if not changed.any():
        return rgb8
    ys, xs = np.nonzero(changed)
    y0, y1, x0, x1 = ys.min(), ys.max() + 1, xs.min(), xs.max() + 1
    region = rgb8[y0:y1, x0:x1]
    k_region = kmap[y0:y1, x0:x1]
    lin = to_linear(region)
    luma = (lin @ REC709)[..., None]
    # Where k is 1 the trip through linear light hands back every 8-bit value
    # exactly, so the room inside this box comes back byte for byte too.
    edited = to_8bit(luma + k_region[..., None] * (lin - luma))
    out = rgb8.copy()
    out[y0:y1, x0:x1] = edited
    return out


class SaturationMatchPlugin(ImagePlugin):
    name = "saturation_match"
    display_name = "Saturation Match"
    description = (
        "Tone down people who are more colourful than the room around them. "
        "Only people change, and only ever toward less colour."
    )
    author = "Gaute Lindkvist <lindkvis@gmail.com>"
    license = "GPL-3.0-only"
    models = [{"name": "sayeed99/segformer_b3_clothes", "license": "MIT"}]
    supports_images = True
    supports_videos = False
    transparency = "rgba"

    def __init__(self) -> None:
        self._parser = None
        self._device = "cpu"

    def parameter_schema(self) -> list[dict[str, Any]]:
        return [
            {
                "name": "strength",
                "label": "Strength",
                "type": "integer",
                "default": DEFAULT_STRENGTH,
                "enum": STRENGTHS,
                "unit": "%",
                "description": (
                    "How far toward the room a too-colourful person is taken."
                ),
            }
        ]

    def run(
        self,
        images: list[Image.Image],
        parameters: dict[str, Any] | None = None,
        progress_callback=None,
        error_callback=None,
        captions: list[str] | None = None,
    ) -> list[Image.Image]:
        params = parameters or {}
        strength = self._coerce_number(params.get("strength"), DEFAULT_STRENGTH)
        strength = min(max(strength, 0.0), 100.0) / 100.0

        out: list[Image.Image] = []
        total = len(images)
        for idx, image in enumerate(images):
            try:
                rgb = np.asarray(image.convert("RGB"))
                alpha = image.getchannel("A") if image.mode == "RGBA" else None
                result = Image.fromarray(
                    saturation_match(
                        rgb,
                        self._parse,
                        strength,
                        None if alpha is None else np.asarray(alpha),
                    )
                )
                if alpha is not None:
                    result.putalpha(alpha)
                out.append(result)
                self.report_progress(
                    progress_callback,
                    current=idx + 1,
                    total=total,
                    message=f"Processed image {idx + 1}/{total}",
                )
            except Exception as exc:
                logger.warning(
                    "Saturation match failed on image %d of %d (%sx%s, strength "
                    "%s); returning it unchanged: %s",
                    idx + 1,
                    total,
                    image.width,
                    image.height,
                    strength,
                    exc,
                    exc_info=True,
                )
                self.report_error(
                    error_callback,
                    index=idx,
                    message="Failed to match saturation",
                    details={"error": str(exc)},
                )
                out.append(image.copy())
        return out

    def _parse(
        self, rgb8: np.ndarray, side: int, out_hw: tuple[int, int]
    ) -> np.ndarray:
        """The parser's label per pixel, read at *side* and answered at *out_hw*."""
        # Heavy, and only this plugin needs it: kept off the server's start-up.
        import torch

        if self._parser is None:
            with locked_ml_import():
                from transformers import SegformerForSemanticSegmentation

            self._device = resolve_device()
            self._parser = (
                from_pretrained_local_first(
                    SegformerForSemanticSegmentation, PARSER, revision=PARSER_REVISION
                )
                .to(self._device)
                .eval()
            )
        h, w = rgb8.shape[:2]
        scale = side / max(h, w)
        size = (max(1, round(w * scale)), max(1, round(h * scale)))
        pixels = np.asarray(
            Image.fromarray(rgb8).resize(size, Image.BILINEAR), np.float32
        )
        x = (pixels / 255 - PARSE_MEAN) / PARSE_STD
        with torch.no_grad():
            logits = self._parser(
                pixel_values=torch.from_numpy(x.transpose(2, 0, 1)[None])
                .float()
                .to(self._device)
            ).logits
            logits = torch.nn.functional.interpolate(
                logits, size=out_hw, mode="bilinear"
            )
        return logits.argmax(1)[0].cpu().numpy()
