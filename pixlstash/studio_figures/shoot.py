"""One 3D-figure shoot of a Studio scene, run as a background job.

The chain (the research's write-up of ideas 117 to 282):

1. Read the room once per location frame (``room``), cached on disk: the
   Depth Pro pass takes minutes on the CPU. When Depth Pro's camera is not
   believable, the camera the layout boxes imply is used for this shoot.
2. Build each cast member's 3D figure on their box's feet spot (``figures``):
   the spot is kept, a spot with no floor under it is reported, and a figure
   that clips into furniture is nudged sideways.
3. Draw the depth guide in the render's own framing; measure the light.
4. Build the words by fixed code (``prompt``).
5. Render, and draw again on the next seed, at most REDRAWS times, while the
   location's room is lost (``room_check``); when none kept it, the best stays.
   This is the *Qwen-Image 2.1 3D Figures Scene* workflow, each person's
   head and outfit pictures and the props' pictures as its references.
6. Give each person their own face (*Qwen-Image 2.1 Face Edit*) and paste it
   back.
7. Add the location's own fine texture (``grain``), the faces left out.
8. Import the finished picture and file it as one of the scene's takes.

Not here yet from the write-up: putting the real room back around the people.

The graphs are submitted straight to the owner's ComfyUI and waited on, as
``prompt_llm`` does, so the in-between pictures (the raw render, the swap
crops) never reach the library: only the finished picture does. The shelf
loaders are swapped into both workflows by the route before the job starts.

One shoot runs at a time: the room and figure models are large and run on the
CPU. Jobs are kept in memory, so a restart forgets them (the picture of a
finished one stays a take).
"""

from __future__ import annotations

import hashlib
import io
import math
import secrets
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import partial
from pathlib import Path

import numpy as np
from PIL import Image
from platformdirs import user_cache_dir
from sqlmodel import select

from pixlstash.db_models import Face, Picture
from pixlstash.db_models.studio import Scene, SceneTake
from pixlstash.event_types import EventType
from pixlstash.image_plugins.service import _import_output_images
from pixlstash.pixl_logging import get_logger
from pixlstash.services import comfy_cloud, studio, studio_db
from pixlstash.services.comfyui_service import (
    _download_comfyui_image,
    _extract_history_entry,
    _extract_history_status_and_error,
    _fetch_comfyui_history,
    _submit_comfyui_prompt,
    _upload_image_to_comfyui,
)
from pixlstash.services.edit_selection import REFERENCE_MAX_PIXELS
from pixlstash.services.workflow_composition import aspect_crop
from pixlstash.studio_figures import extra, grain, graphs, prompt, room_check, swap
from pixlstash.utils.image_processing.orientation import exif_transposed
from pixlstash.utils.image_processing.transparency import opaque_rgb

logger = get_logger(__name__)

# The longest side the room is read at: the research's location frames were
# 2560 px wide.
ROOM_SIDE = 2560
# The render's long side, as the research's 1920 x 1088 canvas.
CANVAS_LONG = 1920
WAIT_SECONDS = 3600
POLL_SECONDS = 2.0
# How often Comfy Cloud is asked whether it still has the run.
CHECK_SECONDS = 30.0
# How often a render that lost the room is drawn again. Some inputs lose it on
# every seed, so there is an end to it.
REDRAWS = 2
# Finished jobs kept for the Studio to read back.
KEEP_JOBS = 20


@dataclass
class CastPlan:
    """One cast member as the shoot needs them."""

    name: str
    reference_paths: list[Path]  # their reference pictures, best face first
    box: list[float]  # [x, y, w, h], fractions of the frame
    outfit: str = ""
    looks: str = ""
    doing: str = ""
    # Their stored face boxes in each reference picture, [x0, y0, x1, y1] pixels
    # as shown; a picture with none (a thumbnail standing in) is left out.
    face_boxes: dict[Path, list[list[float]]] = field(default_factory=dict)
    outfit_path: Path | None = None  # the outfit's picture at the camera's angle


@dataclass
class PropPlan:
    """One of the scene's props as the shoot needs it."""

    what: str  # the prop set's own text
    path: Path | None  # its picture at the camera's angle
    state: str = ""
    holder: int | None = None  # who holds it, by cast order
    box: list[float] | None = None  # [x, y, w, h], fractions of the frame


@dataclass
class Plan:
    """What a shoot reads from the scene, gathered before it starts."""

    scene_id: int
    location_path: Path
    where: str
    aspect: str | None
    setting: dict
    cast: list[CastPlan]
    props: list[PropPlan] = field(default_factory=list)
    seed: int = field(default_factory=lambda: secrets.randbelow(2**31))


_jobs: dict[str, dict] = {}
_jobs_lock = threading.Lock()
_one_at_a_time = threading.Lock()


class Busy(RuntimeError):
    """Another 3D-figure shoot is running."""


def job(job_id: str) -> dict | None:
    """A copy of the job's state, or None for an id this server does not know."""
    with _jobs_lock:
        found = _jobs.get(job_id)
        if not found:
            return None
        return {**found, "notes": list(found["notes"])}


def running() -> bool:
    return _one_at_a_time.locked()


def start(
    server, plan: Plan, comfyui_url: str, render_base: dict, face_base: dict
) -> str:
    """Start the shoot in the background and return its job id.

    Raises:
        Busy: a shoot is running already.
    """
    if not _one_at_a_time.acquire(blocking=False):
        raise Busy("A 3D figure shoot is already running. Wait for it to finish.")
    job_id = secrets.token_hex(8)
    with _jobs_lock:
        _jobs[job_id] = {
            "job_id": job_id,
            "scene_id": plan.scene_id,
            "state": "running",
            "step": "Starting",
            "error": None,
            "picture_id": None,
            "notes": [],
            "started_at": datetime.now(timezone.utc).isoformat(),
        }
        for old in [k for k, v in _jobs.items() if v["state"] != "running"][
            :-KEEP_JOBS
        ]:
            _jobs.pop(old, None)

    def run() -> None:
        try:
            picture_id = _shoot(
                job_id, server, plan, comfyui_url, render_base, face_base
            )
            _update(job_id, state="done", step="Done", picture_id=picture_id)
        except Exception as exc:
            logger.exception("The 3D figure shoot of scene %s stopped", plan.scene_id)
            _update(
                job_id,
                state="failed",
                step="Failed",
                error=str(getattr(exc, "detail", None) or exc),
            )
        finally:
            _one_at_a_time.release()

    try:
        threading.Thread(
            target=run, name=f"studio-figures-{job_id}", daemon=True
        ).start()
    except Exception:
        _one_at_a_time.release()
        _update(
            job_id, state="failed", step="Failed", error="The shoot could not start."
        )
        raise
    return job_id


def _update(job_id: str, **changes) -> None:
    with _jobs_lock:
        if job_id in _jobs:
            _jobs[job_id].update(changes)


def _note(job_id: str, text: str) -> None:
    # The note names people; it reaches the owner through the job, not the log.
    logger.info("3D figure shoot %s added a note", job_id)
    with _jobs_lock:
        if job_id in _jobs:
            _jobs[job_id]["notes"] = [*_jobs[job_id]["notes"], text]


class NotReady(ValueError):
    """The scene cannot be shot this way yet; the message says what to do."""


def plan_scene(session, vault, scene: Scene) -> Plan:
    """What a shoot of *scene* reads, from the library.

    Raises:
        NotReady: no location picture, no cast, more people than the render
            takes, someone with no box on the stage, or someone with no
            reference picture.
    """
    camera = scene.camera or {}
    location = studio.item(session, scene.location_set_id)
    view = studio._view(scene, location)
    picture_id = studio._pick(location.picture_ids, view) if location else None
    if picture_id is None:
        raise NotReady("Pick a location with a picture first.")
    location_path = _file(session, vault, picture_id)
    if location_path is None:
        raise NotReady("The location picture's file is not on disk.")
    cast: list[CastPlan] = []
    # A prop's holder, by character, is the first of their places in the cast.
    holders: dict[int, int] = {}
    for member in scene.cast or []:
        who = studio.person(session, member.get("character_id"))
        if who is None:
            logger.warning(
                "Scene %s's cast member %s is no longer in the library; the 3D "
                "figure shoot leaves them out.",
                scene.id,
                member.get("character_id"),
            )
            continue
        box = studio.frame_box(member.get("box"))
        if box is None:
            raise NotReady(
                f"Place {who.name} on the stage first: every person needs a box."
            )
        files = {pid: _file(session, vault, pid) for pid in who.reference_ids}
        paths = [p for p in files.values() if p]
        if not paths:
            raise NotReady(f"{who.name} has no reference picture to take a face from.")
        face_boxes: dict[Path, list[list[float]]] = {}
        for face in session.exec(
            select(Face)
            .where(
                Face.character_id == member.get("character_id"),
                Face.picture_id.in_([pid for pid, p in files.items() if p]),
            )
            .order_by(Face.face_index)
        ).all():
            # `bbox` is rounded up to 64 px steps: a small face at the picture's
            # edge can be further from its centre than the neighbour's is.
            near = face.detail_bbox or face.bbox
            if near:
                face_boxes.setdefault(files[face.picture_id], []).append(near)
        outfit = studio.item(session, member.get("outfit_set_id"))
        holders.setdefault(member.get("character_id"), len(cast))
        cast.append(
            CastPlan(
                name=who.name,
                reference_paths=paths,
                box=box,
                outfit=(outfit.description or outfit.name) if outfit else "",
                looks=who.description,
                doing=(member.get("doing") or "").strip(),
                outfit_path=_angle_file(
                    session, vault, outfit, member.get("pose"), view
                ),
                face_boxes=face_boxes,
            )
        )
    if not cast:
        raise NotReady("Add someone to the cast first.")
    if len(cast) >= graphs.MAX_PICTURES:
        # Heads are never dropped, so the location and one head each must fit.
        raise NotReady(
            f"A 3D figure shoot takes at most {graphs.MAX_PICTURES - 1} people: "
            "the render reads the location and one face picture for each person."
        )
    props: list[PropPlan] = []
    for entry in scene.props or []:
        prop = studio.item(session, entry.get("set_id"))
        if prop is None:
            continue
        holder = holders.get(entry.get("held_by"))
        props.append(
            PropPlan(
                what=prop.description or prop.name,
                path=_angle_file(session, vault, prop, entry.get("state"), view),
                state=(entry.get("state") or "").strip(),
                holder=holder,
                box=studio.frame_box(entry.get("box")) if holder is None else None,
            )
        )
    return Plan(
        scene_id=scene.id,
        location_path=location_path,
        where=location.description or location.name,
        aspect=camera.get("aspect") or None,
        setting=dict(scene.setting or {}),
        cast=cast,
        props=props,
    )


def _angle_file(session, vault, found, pose, view: int) -> Path | None:
    """The file of the outfit's or prop's angle the camera sees, as the
    Studio's own shots pick it, or None when it has no picture on disk."""
    if found is None:
        return None
    picture_id = studio._pick(found.picture_ids, studio._angle(pose, view))
    return _file(session, vault, picture_id) if picture_id is not None else None


def _file(session, vault, picture_id: int) -> Path | None:
    """The picture's file on disk, or None (logged) when it is not there."""
    picture = session.get(Picture, picture_id)
    path = (
        vault.library_picture_path(picture.file_path)
        if picture and not picture.deleted
        else None
    )
    if not path or not Path(path).is_file():
        logger.warning(
            "Picture %s has no file on disk for a 3D figure shoot (%r)",
            picture_id,
            path,
        )
        return None
    return Path(path)


def frame_of(path: Path, aspect: str | None) -> Image.Image:
    """The location picture as the shot frames it: upright, cut to the
    camera's aspect, its long side at most ROOM_SIDE."""
    with Image.open(path) as opened:
        im = opaque_rgb(exif_transposed(opened), source=str(path))
    if aspect:
        w, h, x, y = aspect_crop(im.size, aspect)
        im = im.crop((x, y, x + w, y + h))
    scale = ROOM_SIDE / max(im.size)
    if scale < 1:
        im = im.resize(
            (round(im.width * scale), round(im.height * scale)), Image.LANCZOS
        )
    return im


def canvas_size(width: int, height: int) -> tuple[int, int]:
    """The render's canvas for a frame: its shape, the long side 1920, sides
    multiples of 16 (1920 x 1088 for a 16:9 frame, as the research)."""
    if width >= height:
        return CANVAS_LONG, max(16, round(CANVAS_LONG * height / width / 16) * 16)
    return max(16, round(CANVAS_LONG * width / height / 16) * 16), CANVAS_LONG


# Part of the room cache's key: raise it when the room reading changes, so
# rooms read the old way are read again.
ROOM_VERSION = 2  # 2: outdoor ground is floor, the camera centre is the frame's


def room_cache_path(frame: Image.Image) -> Path:
    key = frame.tobytes() + repr((frame.size, ROOM_VERSION)).encode()
    digest = hashlib.sha256(key).hexdigest()[:24]
    return Path(user_cache_dir("pixlstash"), "studio-figures", "rooms", f"{digest}.npz")


def _png(im: Image.Image) -> bytes:
    out = io.BytesIO()
    im.save(out, format="PNG")
    return out.getvalue()


def _run_graph(comfyui_url: str, graph: dict, what: str) -> Image.Image:
    """Submit *graph*, wait for it, and return its first picture."""
    prompt_id = _submit_comfyui_prompt(comfyui_url, graph).get("prompt_id")
    if not prompt_id:
        raise RuntimeError(f"ComfyUI did not take the {what}.")
    deadline = time.monotonic() + WAIT_SECONDS
    check = time.monotonic() + CHECK_SECONDS
    while time.monotonic() < deadline:
        lost = False
        if comfy_cloud.is_cloud(comfyui_url) and time.monotonic() >= check:
            # Before the history, so a run that ends in between is still read.
            lost = not comfy_cloud.going(prompt_id)
            check = time.monotonic() + CHECK_SECONDS
        history = _fetch_comfyui_history(comfyui_url, prompt_id)
        status, error = _extract_history_status_and_error(history, prompt_id)
        if error or status in {"error", "interrupted"}:
            raise RuntimeError(f"The {what} failed in ComfyUI: {error or status}")
        entry = _extract_history_entry(history, prompt_id)
        if status == "success" or entry.get("outputs"):
            for output in (entry.get("outputs") or {}).values():
                for image in (output or {}).get("images") or []:
                    data, _ext = _download_comfyui_image(comfyui_url, image)
                    return Image.open(io.BytesIO(data)).convert("RGB")
            raise RuntimeError(f"The {what} finished without a picture.")
        if lost:
            raise RuntimeError(comfy_cloud.LOST_RUN)
        time.sleep(POLL_SECONDS)
    raise RuntimeError(f"The {what} took longer than {WAIT_SECONDS // 60} minutes.")


def _render(
    job_id: str,
    comfyui_url: str,
    graph_of: Callable[..., dict],
    location: Image.Image,
    figures: list[np.ndarray],
    size: tuple[int, int],
    seed: int,
) -> tuple[Image.Image, int]:
    """Render the scene, again on the next seed while the room is lost.

    Args:
        graph_of: the render's graph for a ``seed=``.
        location: the location as the shot frames it.
        figures: each planned figure's silhouette.
        size: the canvas; a render of another size is brought to it.
        seed: the first seed.

    Returns:
        The render that kept the room, or the best of them when none did or a
        redraw failed (with a note to the owner), and its seed.

    Raises:
        Exception: the first render failed.
    """
    best: tuple[float, Image.Image, int] | None = None
    _update(job_id, step="Rendering with Qwen-Image 2.1")
    for i in range(REDRAWS + 1):
        if i:
            _update(
                job_id,
                step=f"The render lost the room. Drawing it again ({i} of {REDRAWS})",
            )
        try:
            render = _run_graph(comfyui_url, graph_of(seed=seed + i), "render")
        except Exception:
            if best is None:
                raise
            logger.exception(
                "3D figure shoot %s: drawing again on seed %d failed; the render "
                "on seed %d is kept, its room lost (%.3f)",
                job_id,
                seed + i,
                best[2],
                best[0],
            )
            _note(
                job_id,
                "The room may have changed: drawing it again failed in ComfyUI, "
                "so the picture closest to the location was kept.",
            )
            break
        if render.size != size:
            render = render.resize(size, Image.LANCZOS)
        kept = room_check.score(render, location, figures)
        logger.info(
            "3D figure shoot %s: the render on seed %d scored %.3f for its room "
            "(lost below %.2f)",
            job_id,
            seed + i,
            kept,
            room_check.LOST_BELOW,
        )
        if best is None or kept > best[0]:
            best = (kept, render, seed + i)
        if kept >= room_check.LOST_BELOW:
            break
    else:
        _note(
            job_id,
            "The room may have changed: it was drawn "
            f"{REDRAWS + 1} times, and the picture closest to the location was kept.",
        )
    return best[1], best[2]


def _shoot(
    job_id: str,
    server,
    plan: Plan,
    comfyui_url: str,
    render_base: dict,
    face_base: dict,
) -> int:
    # The body model's packages are imported by `figures` when it first
    # builds, so they need to be on the path by then.
    if not extra.activate():
        raise RuntimeError("The 3D figure packages are not installed.")
    # Here, not at the top: these import torch, and the server must start
    # without it (test_server_import_pulls_no_ml_libraries; the routes import
    # this module).
    from pixlstash.studio_figures import figures, light
    from pixlstash.studio_figures import room as room_mod

    # The faces first: a person with no usable face stops the shoot in
    # seconds, not after the room and the figures.
    _update(job_id, step="Finding each person's face")
    faces = [_face_reference(m) for m in plan.cast]

    _update(job_id, step="Reading the room")
    frame = frame_of(plan.location_path, plan.aspect)
    cached = room_cache_path(frame)
    room = room_mod.load_room(cached) if cached.is_file() else None
    if room is None:
        room = room_mod.read_room(frame)
        cached.parent.mkdir(parents=True, exist_ok=True)
        room_mod.save_room(room, cached)
    for step in room.steps:
        if step.get("status") in ("default", "failed"):
            _note(
                job_id,
                f"Room: {step.get('step')} used a default ({step.get('detail')}).",
            )
    if not (math.isfinite(room.floor_a) and math.isfinite(room.floor_b)):
        raise RuntimeError(
            "No floor was found in the location picture, so the figures have "
            "nothing to stand on. Pick a view that shows the floor."
        )

    fw, fh = frame.size
    check_feet(plan.cast, fh, room.vp_y)
    room, camera_note = room_mod.with_layout_camera(
        room, [(m.box[1] * fh, (m.box[1] + m.box[3]) * fh) for m in plan.cast]
    )
    if camera_note:
        _note(job_id, camera_note)

    _update(job_id, step="Building the 3D figures")
    cast = [
        figures.CastMember(
            name=m.name,
            reference_paths=m.reference_paths,
            face_boxes=m.face_boxes,
            cx_px=(m.box[0] + m.box[2] / 2) * fw,
            feet_px=(m.box[1] + m.box[3]) * fh,
        )
        for m in plan.cast
    ]
    built, steps = figures.build_figures(room, cast)
    for fig in built:
        if fig.meta.get("no_floor"):
            _note(
                job_id,
                f"{fig.name}'s box has no floor under it, so they may be left "
                "out. Move the bottom of their box onto the floor, or keep it "
                "there if they stand on something.",
            )
        moved = float(fig.meta.get("moved_m") or 0)
        if moved > 0:
            _note(
                job_id,
                f"{fig.name} was moved {moved:.1f} m sideways, out of the furniture or another person.",
            )
    for step in steps:
        if step.get("status") == "failed":
            _note(
                job_id,
                f"{step.get('item')}: {step.get('step')} failed ({step.get('detail')}).",
            )

    _update(job_id, step="Drawing the depth guide")
    size = canvas_size(fw, fh)
    guide = figures.depth_guide(room, built, size)
    sentence, _reading = light.light_sentence(frame, guide.boxes, room)
    outfit_paths, prop_paths = pictures_kept(plan)
    people = [
        prompt.Person(
            name=m.name,
            outfit=m.outfit,
            looks=m.looks,
            outfit_pictured=path is not None,
        )
        for m, path in zip(plan.cast, outfit_paths)
    ]
    things = [
        prompt.Thing(
            what=p.what, state=p.state, holder=p.holder, pictured=path is not None
        )
        for p, path in zip(plan.props, prop_paths)
    ]
    scene_words = prompt.scene_words(
        [m.name for m in plan.cast],
        plan.where,
        [m.doing for m in plan.cast],
        plan.setting,
    )
    words = prompt.texts(scene_words, people, sentence, things)
    canvas = frame.resize(size, Image.LANCZOS)

    with tempfile.TemporaryDirectory(prefix="pixlstash-figures-") as tmp:
        folder = Path(tmp)

        def upload(im: Image.Image, what: str) -> str:
            path = folder / f"pixlstash-figures-{job_id}-{what}.png"
            im.save(path)
            return _upload_image_to_comfyui(comfyui_url, str(path), path.name)

        def upload_file(path: Path | None, what: str) -> str | None:
            return upload(_reference_picture(path), what) if path else None

        heads = []
        for i, m in enumerate(plan.cast):
            near = m.face_boxes.get(faces[i])
            heads.append(upload(swap.head_picture(faces[i], near=near), f"head{i}"))
        graph_of = partial(
            graphs.render_graph,
            render_base,
            canvas=upload(canvas, "canvas"),
            guide=upload(guide.image, "guide"),
            heads=heads,
            words=words,
            boxes=guide.boxes,
            size=size,
            outfits=[
                upload_file(path, f"outfit{i}") for i, path in enumerate(outfit_paths)
            ],
            props=[
                graphs.Prop(upload_file(path, f"prop{j}"), p.holder, p.box)
                for j, (p, path) in enumerate(zip(plan.props, prop_paths))
            ],
        )
        # The kept seed is the plan's from here: the face step and the grain read it.
        render, plan.seed = _render(
            job_id,
            comfyui_url,
            graph_of,
            frame,
            guide.masks,
            size,
            plan.seed,
        )

        edits = []
        for i, (m, person) in enumerate(zip(plan.cast, people)):
            _update(job_id, step=f"Giving {m.name} their face")
            face = swap.face_in(render, swap.figure_det(guide.boxes[i]))
            if face is None:
                _note(
                    job_id,
                    f"No face was found for {m.name} in the render, so their face was not redrawn.",
                )
                continue
            crop = swap.crop_box(face, *size)
            ref = swap.head_picture(
                faces[i], swap.REF_SIDE, near=m.face_boxes.get(faces[i])
            )
            graph = graphs.face_graph(
                face_base,
                crop=upload(swap.close_crop(render, crop), f"crop{i}"),
                ref=upload(ref, f"ref{i}"),
                words=prompt.face_edit_words(person),
                seed=plan.seed,
            )
            edited = _run_graph(comfyui_url, graph, f"face edit of {m.name}")
            shape = swap.BROW if prompt.wears_headwear(person) else swap.BIG
            edits.append((face, crop, edited, shape))
    finished = swap.paste(render, edits)

    _update(job_id, step="Adding the location's grain")
    try:
        spec = grain.spectrum(frame)
    except ValueError as exc:
        logger.warning("No grain measured on %s: %s", plan.location_path, exc)
        _note(
            job_id,
            "The location has no plain area to measure its grain, so none was added.",
        )
    else:
        finished = grain.add_grain(
            finished,
            spec,
            seed=plan.seed,
            k=grain.STRENGTH,
            where=1 - swap.ovals(size, edits),
        )

    _update(job_id, step="Saving the picture")
    return _file_take(server, plan.scene_id, _png(finished))


def _reference_picture(path: Path) -> Image.Image:
    """An outfit's or prop's picture as the render takes it: upright, and no
    bigger than a plain shot's reference (the render reads it at 0.5 MP)."""
    with Image.open(path) as opened:
        im = exif_transposed(opened).convert("RGB")
    scale = (REFERENCE_MAX_PIXELS / (im.width * im.height)) ** 0.5
    if scale < 1:
        im = im.resize(
            (round(im.width * scale), round(im.height * scale)), Image.LANCZOS
        )
    return im


def pictures_kept(plan: Plan) -> tuple[list[Path | None], list[Path | None]]:
    """Each person's outfit picture and each prop's, in plan order, as far as
    the render's ``graphs.MAX_PICTURES`` reach after the canvas and the heads:
    props drop first, then outfits from the last person, and one dropped
    (None) is said in words only."""
    room = graphs.MAX_PICTURES - 1 - len(plan.cast)
    kept: list[Path | None] = []
    for path in [*(m.outfit_path for m in plan.cast), *(p.path for p in plan.props)]:
        kept.append(path if path is not None and room > 0 else None)
        room -= kept[-1] is not None
    return kept[: len(plan.cast)], kept[len(plan.cast) :]


def check_feet(cast: list[CastPlan], height: int, horizon_row: float) -> None:
    """Every person's feet must be below the room's horizon, on the floor.

    A box whose bottom is at or above the horizon puts the feet at an infinite
    or negative distance, and the figure cannot be built.

    Raises:
        RuntimeError: someone's feet are not below the horizon.
    """
    for m in cast:
        if (m.box[1] + m.box[3]) * height <= horizon_row + 1:
            raise RuntimeError(
                f"{m.name}'s feet are at or above the horizon in this view, so "
                "they cannot stand on the floor. Move the bottom of their box down."
            )


def _face_reference(member: CastPlan) -> Path:
    """The first of the person's reference pictures with a face in it.

    Raises:
        RuntimeError: none of them has one.
    """
    for path in member.reference_paths:
        try:
            swap.head_picture(path, near=member.face_boxes.get(path))
        except ValueError as exc:
            logger.info("Skipping reference picture %s: %s", path, exc)
            continue
        return path
    raise RuntimeError(
        f"No face was found in any of {member.name}'s reference pictures. "
        "Give them a reference picture with a clear face."
    )


def _file_take(server, scene_id: int, data: bytes) -> int:
    """Import the finished picture and make it one of the scene's takes.

    Raises:
        RuntimeError: the scene was deleted during the shoot (nothing is
            imported then).
    """
    if (
        studio_db.run_read(server.vault, lambda session: session.get(Scene, scene_id))
        is None
    ):
        raise RuntimeError(
            "The scene was deleted during the shoot, so the picture was not kept."
        )
    new_ids, _dupes, output_ids = _import_output_images(server, [(data, ".png")])
    if not output_ids:
        raise RuntimeError("The finished picture could not be imported.")
    picture_id = output_ids[0]

    def write(session) -> None:
        scene = session.get(Scene, scene_id)
        if scene is None:
            logger.warning(
                "Scene %s was deleted while it was shot; picture %s stays in the "
                "library without it.",
                scene_id,
                picture_id,
            )
            return
        session.add(SceneTake(scene_id=scene_id, picture_id=picture_id, kind="still"))
        scene.updated_at = datetime.now(timezone.utc)
        session.add(scene)
        session.commit()

    studio_db.run_write(server.vault, write)
    if new_ids:
        server.vault.notify(
            EventType.PICTURE_IMPORTED,
            {
                "ids": new_ids,
                "source": "ui",
                "origin_client_id": None,
                "change_kind": "added",
            },
        )
    return picture_id
