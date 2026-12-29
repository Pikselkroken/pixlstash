"""More angles of one location from one picture of it (#2819).

The sheets (#2817) draw a *new* place four ways. This answers "give me more
angles of exactly this place": one image-to-video run films four static
tripod shots of it joined by hard cuts, the first being the picture itself;
the sharpest frame of each new shot is taken; and an image model restores
each frame's detail from the frame (img2img), with the picture as its second
reference. The two runs are the built-in workflows *MiniMax H3 Location Shots*
and *MiniMax H3 Restore a Frame*; this module writes the shots prompt, finds
the frames and checks the restored views.

A static shot's frames are sharp, and a restore from the frame keeps its
framing. A restore from noise can flip back to the original, which
:func:`restore_check` catches.
"""

from __future__ import annotations

import io
import math
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

from pixlstash.image_plugins.service import (
    _import_output_images,
    import_derived_outputs,
)
from pixlstash.pixl_logging import get_logger
from pixlstash.services.character_sheet import (
    SheetNotFound,
    SheetUnreadable,
    pictures_in_session,
    unlink_from_sheet_in_session,
)
from pixlstash.services.edit_selection import upright_size
from pixlstash.studio_figures import shoot as figure_shoot
from pixlstash.utils.image_processing.colour_profile import convert_for_display
from pixlstash.utils.image_processing.orientation import exif_transposed
from pixlstash.utils.image_processing.pixel_depth import eight_bit
from pixlstash.utils.image_processing.video_utils import VideoUtils

logger = get_logger(__name__)

# What each new shot looks at, from where. `{words}` is the owner's, and says
# what the shot shows; a preset alone still names a camera move.
SHOT_PRESETS = {
    "closer": "cut to a static shot from closer in, looking at {words}",
    "opposite": "cut to a static shot facing the opposite side straight on: {words}",
    "reverse": (
        "cut to a static shot from the far end, looking back towards where "
        "the first shot's camera stands: {words}"
    ),
    "left": "cut to a static shot turned to the left: {words}",
    "right": "cut to a static shot turned to the right: {words}",
}
DEFAULT_WORDS = {
    "closer": "the place's main feature",
    "opposite": "what faces the first shot's camera",
    "reverse": "the first shot's left on the right, its right on the left",
    "left": "what is to the left of the first shot",
    "right": "what is to the right of the first shot",
}
SHOT_SECONDS = 2
# Frames right after a cut still carry the cut's blend and the settle.
SETTLE_FRAMES = 6
# Stability is judged over this many frames each side: one frame's difference
# is noisy (0.02 beside 0.24 in a still shot), and a pan has single-frame dips.
STEADY_RADIUS = 3
# Up to this much sharpness is traded for a frame nearer the shot's middle,
# away from the cuts and the clip's last frames; a still shot's sharpness
# wanders about this much from frame to frame.
CENTRE_WEIGHT = 0.1
# A cut is a frame difference far above the static shots' (~0.3 against 20+
# while a camera turns, on 0-255 grey).
CUT_FLOOR = 8.0
CUT_OVER_MEDIAN = 6.0
# A restored view must still be its frame: grey correlation at 128 px.
RESTORE_KEEPS = 0.98
# The things offered as what a view shows: at most this many, and none that
# fills most of the picture (that box is the place itself, not a thing in it).
THINGS_MAX = 8
THINGS_MAX_AREA = 0.6
# Florence-2's region captions run long ("wooden bar stools with green seats
# in dimly lit room"): the "in ..." tail is the room again, and a phrase still
# longer than this is a description, not a thing to point a camera at.
THINGS_MAX_WORDS = 5
# Qwen-Image 2.1's turned views (ideas 260, 280, 297): the photo's own camera
# turned this far left or right about the horizon's vertical axis. Both rooms
# tested held at 30 degrees; wider turns showed faults.
TURNS = {"left": -30.0, "right": 30.0}
# The photo fades into Qwen's picture over this many px, as ((F - d) / F)^2:
# the Outpaint built-in's own feathering.
TURN_FEATHER = 40


class ShotsNotFound(ValueError):
    """The video does not hold the cuts it was asked for."""


def location_shots_prompt(
    description: str,
    layout: str,
    shots: list[dict],
    light: str = "plain daylight",
    last_picture: bool = False,
) -> str:
    """The shots video's prompt: shot 1 is the picture, then one per row, and
    with *last_picture* a last shot that is a second picture of the place
    (``last_frame``), so the new views are filmed between two known ones.

    *layout* is where each unique feature is as seen from the picture, said
    once (the model keeps it; "exactly one" for each keeps it from repeating
    one). Each shot is ``{preset, words}``.
    """
    pictures = "<Picture 1> and <Picture 2>" if last_picture else "<Picture 1>"
    place = description.strip().rstrip(".") or f"the place in {pictures}"
    lines = [
        f"Gimbal footage inside {place}, {light.strip() or 'plain daylight'}, no people."
    ]
    if layout.strip():
        lines.append(layout.strip().rstrip(".") + ".")
    lines.append("The place and everything in it stay exactly the same throughout.")
    lines.append(
        f"A sequence of {len(shots) + 1 + last_picture} static shots of the same place, each held "
        "perfectly still on a tripod, joined by hard cuts."
    )
    lines.append("SHOT 1: exactly <Picture 1>, held still.")
    for number, shot in enumerate(shots, start=2):
        preset = shot.get("preset") if shot.get("preset") in SHOT_PRESETS else "closer"
        words = (shot.get("words") or "").strip() or DEFAULT_WORDS[preset]
        lines.append(f"SHOT {number}: {SHOT_PRESETS[preset].format(words=words)}.")
    if last_picture:
        lines.append(f"SHOT {len(shots) + 2}: exactly <Picture 2>, held still.")
    return " ".join(lines)


def shots_seconds(shot_count: int, last_picture: bool = False) -> int:
    """The video's length: two seconds a shot, the pictures' own included."""
    return SHOT_SECONDS * (shot_count + 1 + last_picture)


def find_cuts(diffs: list[float]) -> list[int]:
    """The frame index each hard cut in the video starts at.

    *diffs[i]* is the mean grey difference between frames *i* and *i+1*. A
    run of high differences is one cut. The video model does not always film
    the shots it is asked for (it merges two into one, or pans through
    them), so every cut it did make is kept. Raises :class:`ShotsNotFound`
    only when there is none: then the video holds no new view at all.
    """
    values = np.asarray(diffs, dtype=float)
    if values.size == 0:
        raise ShotsNotFound("The video has no frames to read.")
    threshold = max(CUT_FLOOR, CUT_OVER_MEDIAN * float(np.median(values)))
    found: list[int] = []
    previous = False
    for index, value in enumerate(values):
        high = value > threshold
        if high and not previous:
            found.append(index + 1)
        previous = high
    if not found:
        raise ShotsNotFound(
            "The video is one shot with no cut, so it holds no new view. Draw it again."
        )
    return found


def pick_frame(
    start: int, end: int, sharpness: list[float], motion: list[float]
) -> int:
    """The steadiest, sharpest frame of the shot spanning frames *start* to *end*.

    *motion[i]* is the grey difference into frame *i*. The settle after the
    cut is always left out (in a short shot, up to its last frame), and the
    frames before the next cut when there is room; each frame scores its sharpness over (1 + the mean motion around
    it), less up to :data:`CENTRE_WEIGHT` for its distance from the middle.
    """
    first = min(start + SETTLE_FRAMES, end - 1)
    last = max(end - SETTLE_FRAMES, first + 1)
    middle = (start + end - 1) / 2
    half = max((end - start) / 2, 1.0)

    def score(i: int) -> float:
        around = motion[
            max(i - STEADY_RADIUS, start + 1) : min(i + STEADY_RADIUS + 1, end)
        ]
        steadiness = 1.0 + (float(np.mean(around)) if around else 0.0)
        centred = 1.0 - CENTRE_WEIGHT * abs(i - middle) / half
        return sharpness[i] / steadiness * centred

    return max(range(first, last), key=score)


def shot_spans(
    starts: list[int], total: int, ends_on_picture: bool = False
) -> list[tuple[int, int]]:
    """Each new shot's ``(start, end)`` frames, from the cuts' *starts* in a
    video of *total* frames. One no longer than the settle after its cut is a
    flash, not a shot: it holds no steady frame, so it is left out (a cut on
    the last frames would otherwise give back its own blur). With
    *ends_on_picture* the last span is the second picture held still and is
    dropped first, before the flashes, so a short picture shot cannot take a
    real new shot with it. Raises :class:`ShotsNotFound` when no shot is left."""
    bounds = [*starts, total]
    spans = list(zip(bounds, bounds[1:]))
    if ends_on_picture:
        spans = new_spans_before_the_last_picture(spans)
    spans = [(start, end) for start, end in spans if end - start > SETTLE_FRAMES]
    if spans and not ends_on_picture and spans[-1][1] < total:
        # A flash cut at the end is the last shot's own tail: its frames go to
        # the shot it follows, so no frame of the video is in no shot.
        spans[-1] = (spans[-1][0], total)
    if not spans:
        raise ShotsNotFound(
            "The video's cuts leave no shot long enough to hold still. Draw it again."
        )
    return spans


def sharpest_frames(path: str, ends_on_picture: bool = False) -> list[int]:
    """The steadiest, sharpest frame index of each new shot (the picture's
    shot left out, and with *ends_on_picture* the last shot too, which is the
    second picture), one per shot the video holds: see :func:`pick_frame`."""
    capture = VideoUtils.open_capture(path)
    diffs: list[float] = []
    sharpness: list[float] = []
    previous = None
    try:
        while True:
            ok, frame = capture.read()
            if not ok or frame is None:
                break
            grey = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            small = cv2.resize(grey, (64, 36), interpolation=cv2.INTER_AREA).astype(
                np.float32
            )
            if previous is not None:
                diffs.append(float(np.mean(np.abs(small - previous))))
            previous = small
            sharpness.append(float(cv2.Laplacian(grey, cv2.CV_64F).var()))
    finally:
        capture.release()
    if len(sharpness) < 2:
        raise ShotsNotFound("The video could not be read frame by frame.")
    motion = [0.0, *diffs]
    spans = shot_spans(find_cuts(diffs), len(sharpness), ends_on_picture)
    return [pick_frame(start, end, sharpness, motion) for start, end in spans]


def new_spans_before_the_last_picture(
    spans: list[tuple[int, int]],
) -> list[tuple[int, int]]:
    """*spans* without the last, which is the second picture held still.
    Raises :class:`ShotsNotFound` when that leaves no new shot: the video
    cut straight from one picture to the other."""
    if len(spans) < 2:
        raise ShotsNotFound(
            "The video went straight from one picture to the other, so it holds no "
            "new view. Draw it again."
        )
    return spans[:-1]


def frames_of_video(
    server, video_id: int, shot_count: int, ends_on_picture: bool = False
) -> list[int]:
    """Import the sharpest frame of each new shot as a picture made from the
    video, in shot order: as many as the video holds, which may be more or
    fewer than the *shot_count* asked for. *ends_on_picture*: the last shot
    is a second picture, not a new view. Raises :class:`SheetNotFound`,
    :class:`SheetUnreadable` or :class:`ShotsNotFound`."""
    found = server.vault.db.run_immediate_read_task(pictures_in_session, [video_id])
    if found is None:
        raise SheetNotFound(f"No picture {video_id}.")
    video = found[0]
    path = server.vault.library_picture_path(video.file_path)
    if not path or not VideoUtils.is_video_file(path):
        raise SheetUnreadable(
            f"Picture {video_id} is not a video this server can read."
        )
    indices = sharpest_frames(path, ends_on_picture)
    if len(indices) != shot_count:
        logger.info(
            "Location shots video %s holds %d new shots where %d were asked for; "
            "keeping the %d it has",
            video_id,
            len(indices),
            shot_count,
            len(indices),
        )
    frames = VideoUtils.extract_video_frames(path, indices)
    if len(frames) != len(indices):
        raise SheetUnreadable(f"Couldn't read frames {indices} of video {video_id}.")
    entries = []
    for frame in frames:
        buffer = io.BytesIO()
        frame.save(buffer, format="PNG")
        entries.append((buffer.getvalue(), ".png"))
    _new, _duplicates, made = import_derived_outputs(
        server, [video] * len(entries), entries, stack=False
    )
    server.vault.db.run_task(unlink_from_sheet_in_session, made)
    logger.info(
        "Location shots video %s: frames %s became pictures %s", video_id, indices, made
    )
    return made


def _grey(image: Image.Image) -> np.ndarray:
    return np.asarray(image.convert("L").resize((128, 72)), dtype=np.float64).ravel()


def _correlation(a: np.ndarray, b: np.ndarray) -> float:
    if a.std() == 0 or b.std() == 0:
        return 0.0
    return float(np.corrcoef(a, b)[0, 1])


def restore_check(
    frame: Image.Image, restored: Image.Image, original: Image.Image
) -> dict:
    """Whether a restored view is still its frame and not the original again.

    ``{ok, reason, frame_match, original_match}``: a restore that drifted off
    its frame, or that matches the picture it was restored with better than
    its frame, has flipped back to that picture.
    """
    restored_grey = _grey(restored)
    frame_match = _correlation(restored_grey, _grey(frame))
    original_match = _correlation(restored_grey, _grey(original))
    if original_match > frame_match:
        reason = "It turned back into the original picture."
    elif frame_match < RESTORE_KEEPS:
        reason = "It drifted from the view it was restored from."
    else:
        reason = ""
    return {
        "ok": not reason,
        "reason": reason,
        "frame_match": round(frame_match, 4),
        "original_match": round(original_match, 4),
    }


def check_restored(
    server, original_id: int, pairs: list[tuple[int, int]]
) -> list[dict]:
    """:func:`restore_check` for each ``(frame_id, restored_id)``."""
    ids = [original_id, *[pid for pair in pairs for pid in pair]]
    pictures = server.vault.db.run_immediate_read_task(pictures_in_session, ids)
    if pictures is None:
        raise SheetNotFound(f"Not every picture among {ids} exists.")
    by_id = {p.id: p for p in pictures}

    def load(pid: int) -> Image.Image:
        path = server.vault.library_picture_path(by_id[pid].file_path)
        if not path:
            raise SheetUnreadable(f"Picture {pid} can't be read as an image.")
        try:
            with Image.open(path) as image:
                return eight_bit(exif_transposed(image)).convert("RGB")
        except (OSError, TypeError) as exc:
            logger.warning(
                "Couldn't read picture %s at %s to check it: %s", pid, path, exc
            )
            raise SheetUnreadable(f"Picture {pid} can't be read as an image.") from exc

    original = load(original_id)
    results = []
    for frame_id, restored_id in pairs:
        results.append(
            {
                "frame_id": frame_id,
                "restored_id": restored_id,
                **restore_check(load(frame_id), load(restored_id), original),
            }
        )
    return results


def thing_phrases(regions: list, width: int, height: int) -> list[str]:
    """What a view can show, from Florence-2's ``(label, [x1, y1, x2, y2], _)``
    regions: "the brick fireplace on the left", biggest first, each label
    once, the side from the box's centre, short phrases only."""
    picture_area = max(width * height, 1)
    seen, phrases = set(), []
    for label, (x1, y1, x2, y2), *_ in sorted(
        regions, key=lambda r: -(r[1][2] - r[1][0]) * (r[1][3] - r[1][1])
    ):
        name = " ".join(str(label).lower().split()).split(" in ")[0]
        area = (x2 - x1) * (y2 - y1) / picture_area
        too_long = len(name.split()) > THINGS_MAX_WORDS
        if not name or too_long or name in seen or area > THINGS_MAX_AREA:
            continue
        seen.add(name)
        centre = (x1 + x2) / 2 / max(width, 1)
        side = (
            "on the left"
            if centre < 1 / 3
            else "on the right"
            if centre > 2 / 3
            else "in the middle"
        )
        phrases.append(f"the {name} {side}")
        if len(phrases) == THINGS_MAX:
            break
    return phrases


def things_in_picture(server, picture_id: int) -> list[str]:
    """:func:`thing_phrases` for a picture, a Scrapheap one too. Raises
    :class:`SheetNotFound` or :class:`SheetUnreadable`.

    ponytail: runs Florence-2 in the request beside the background tasks that
    share the model; queue it as a task if the two ever contend.
    """
    found = server.vault.db.run_immediate_read_task(pictures_in_session, [picture_id])
    if found is None:
        raise SheetNotFound(f"No picture {picture_id}.")
    path = server.vault.library_picture_path(found[0].file_path)
    if not path:
        raise SheetUnreadable(f"Picture {picture_id} can't be read.")
    engine = getattr(server.vault, "_engine", None)
    if engine is None:
        raise SheetUnreadable("The picture describer is not running.")
    try:
        width, height = upright_size(path)
    except (OSError, TypeError) as exc:
        logger.warning(
            "Couldn't read picture %s at %s to describe it: %s", picture_id, path, exc
        )
        raise SheetUnreadable(f"Picture {picture_id} can't be read.") from exc
    try:
        regions = engine.describe_regions([path]).get(path, [])
    except Exception as exc:
        # A model that will not load is a 409 the dialog words, not a 500.
        logger.warning("Couldn't describe picture %s at %s: %s", picture_id, path, exc)
        raise SheetUnreadable(f"Picture {picture_id} can't be described.") from exc
    return thing_phrases(regions, width, height)


def turn_window(
    photo: np.ndarray, f_px: float, horizon_row: float, degrees: float
) -> np.ndarray:
    """The photo as its own camera sees it turned *degrees* to the right
    (negative: left), for Qwen-Image 2.1 to outpaint (ideas 260 and 297).

    The camera is level, its centre on the frame's middle column and the
    horizon row, so a pure turn is the homography K R K^-1: no depth needed,
    and the photo part stays exactly the photo. What the photo does not show
    is white. The alpha says how much of the photo the finished view keeps:
    0 on the new part, 255 on the photo, fading over :data:`TURN_FEATHER` px
    into it, which the *Qwen-Image 2.1 Location Turn* built-in composites
    with. Returns an RGBA array the photo's size.
    """
    h, w = photo.shape[:2]
    cx, cy = w / 2, float(horizon_row)
    k = np.array([[f_px, 0.0, cx], [0.0, f_px, cy], [0.0, 0.0, 1.0]])
    turn = math.radians(degrees)
    rot = np.array(
        [
            [math.cos(turn), 0.0, math.sin(turn)],
            [0.0, 1.0, 0.0],
            [-math.sin(turn), 0.0, math.cos(turn)],
        ]
    )
    # Turned-view pixel to photo pixel.
    view_to_photo = k @ rot @ np.linalg.inv(k)
    flags = cv2.WARP_INVERSE_MAP
    view = cv2.warpPerspective(
        photo,
        view_to_photo,
        (w, h),
        flags=cv2.INTER_LANCZOS4 | flags,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=(255, 255, 255),
    )
    cover = cv2.warpPerspective(
        np.full((h, w), 255, np.uint8),
        view_to_photo,
        (w, h),
        flags=cv2.INTER_LINEAR | flags,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=0,
    )
    # A ray behind the photo's camera lands on the photo through the
    # homography's sign flip: it is never part of the photo.
    ahead = (np.cos(turn) - np.sin(turn) * (np.arange(w) - cx) / f_px) > 0.01
    known = (cover >= 250) & ahead[None, :]
    view[~known] = 255
    # Distance of each photo pixel to the nearest new one.
    near = cv2.distanceTransform(known.astype(np.uint8), cv2.DIST_L2, 5)
    new = np.where(known, np.clip((TURN_FEATHER - near) / TURN_FEATHER, 0, 1) ** 2, 1)
    alpha = np.round(255 * (1 - new)).astype(np.uint8)
    return np.dstack([view, alpha])


def _room_camera(frame: Image.Image) -> tuple[float, float]:
    """The frame's focal length and horizon row, from the room reading cached
    per frame (read once: Depth Pro takes about a minute on the CPU; a
    3D-figure shoot of the same framing shares it). A focal length outside
    the believable field of view is replaced by the default one, and logged.
    Raises what the room reading or its cache raise."""
    # Here, not at the top: room imports torch, and the server must start
    # without it.
    from pixlstash.studio_figures import room as room_mod

    cached = figure_shoot.room_cache_path(frame)
    room = room_mod.load_room(cached) if cached.is_file() else None
    if room is None:
        room = room_mod.read_room(frame)
        room_mod.save_room(room, cached)
    low, high = room_mod.FOV_RANGE_DEG
    if low <= room_mod.fov_deg(frame.width, room.f_px) <= high:
        return room.f_px, room.vp_y
    focal = room_mod.FOCAL_PER_WIDTH * frame.width
    logger.warning(
        "The room's focal length %.0f px gives %.0f degrees across a %d px "
        "frame, outside %s; turning the view with the default %.0f px",
        room.f_px,
        room_mod.fov_deg(frame.width, room.f_px),
        frame.width,
        room_mod.FOV_RANGE_DEG,
        focal,
    )
    return focal, room.vp_y


def turn_windows(server, picture_id: int, sides: list[str]) -> list[int]:
    """Import :func:`turn_window` of the picture for each of *sides* (keys of
    :data:`TURNS`), in order, as pictures a run can take: the inputs of the
    *Qwen-Image 2.1 Location Turn* runs. Filed in no set, so a location does
    not show them; the dialog sends them to the Scrapheap when it is done.
    Raises :class:`SheetNotFound` or :class:`SheetUnreadable`."""
    found = server.vault.db.run_immediate_read_task(pictures_in_session, [picture_id])
    if found is None:
        raise SheetNotFound(f"No picture {picture_id}.")
    path = server.vault.library_picture_path(found[0].file_path)
    if not path or VideoUtils.is_video_file(path):
        raise SheetUnreadable(f"Picture {picture_id} is not a picture to turn.")
    try:
        frame = figure_shoot.frame_of(Path(path), None)
        with Image.open(path) as opened:
            full = convert_for_display(exif_transposed(opened), source=path)
    except (OSError, ValueError) as exc:
        logger.warning(
            "Couldn't read picture %s at %s to turn it: %s", picture_id, path, exc
        )
        raise SheetUnreadable(f"Picture {picture_id} can't be read.") from exc
    try:
        focal, horizon = _room_camera(frame)
    except (OSError, RuntimeError, ValueError) as exc:
        logger.warning(
            "Couldn't read the camera of picture %s at %s: %s", picture_id, path, exc
        )
        raise SheetUnreadable(
            f"The camera of picture {picture_id} can't be read."
        ) from exc
    # The camera is read at the room's size (long side 2560); the turn keeps
    # every pixel of the picture.
    scale = full.width / frame.width
    photo = np.asarray(full)
    entries = []
    for side in sides:
        window = turn_window(photo, focal * scale, horizon * scale, TURNS[side])
        buffer = io.BytesIO()
        Image.fromarray(window, "RGBA").save(buffer, format="PNG")
        entries.append((buffer.getvalue(), ".png"))
    _new, _duplicates, made = _import_output_images(server, entries)
    logger.info(
        "Picture %s turned %s (focal %.0f px, horizon row %.0f): windows %s",
        picture_id,
        sides,
        focal,
        horizon,
        made,
    )
    return made
