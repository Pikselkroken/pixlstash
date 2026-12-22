"""Skin detail: the storage behind the routes, and the drawing the preview and the plugin share.

The routes (``routes/skin_detail.py``) and the built-in plugin (``image_plugins/built-in/skin_detail.py``) both
go through ``draw_people``. The plugin never opens the database: ``picture_context`` gathers what it needs (each
person's faces with their landmarks, and each person's sets with their layers and map files) before it runs.

The drawing rules, dial limits and strength ranges are the core's (``pixlstash/skin_detail``). This module only
checks which person, set and layer a request names.
"""

from __future__ import annotations

import asyncio
import copy
import functools
import hashlib
import json
import os
import shutil
import threading
import uuid
from contextlib import suppress
from datetime import datetime, timezone
from typing import Any, Optional

import cv2
import numpy as np
from sqlmodel import Session, select

from pixlstash.db_models import Character, Face, Picture
from pixlstash.db_models.skin_detail import (
    SkinDetailApplied,
    SkinDetailLayer,
    SkinDetailSet,
    SkinDetailSetLayer,
)
from pixlstash.db_models.skin_detail_render import SkinDetailRender
from pixlstash.pixl_logging import get_logger
from pixlstash.services import studio_db
from pixlstash.services.edit_selection import Selection, render_mask
from pixlstash.skin_detail import apply as A
from pixlstash.skin_detail import build as B
from pixlstash.skin_detail import geometry as G
from pixlstash.skin_detail import paint as P
from pixlstash.skin_detail import skin_map as SM
from pixlstash.utils.atomic_write import replace_file
from pixlstash.utils.path_utils import resolve_path_within
from pixlstash.skin_detail.layers import (
    BLEMISH_LIMITS,
    FRECKLE_LIMITS,
    FRECKLE_PRESETS,
    FRECKLE_RANGES,
    MAX_BLEMISHES,
    MAX_MOLES,
    STRENGTH_LIMITS,
    default_rule,
    hairline_row,
    freckle_dials,
    freckle_ranges,
    freckle_swatches,
    light_angle,
    pin_freckle_rule,
    set_light_angle,
)
from pixlstash.utils import insightface_landmarks as IL
from pixlstash.utils.image_processing.image_utils import ImageUtils

logger = get_logger(__name__)

# Under the vault: <image_root>/skin_detail/<character_id>/<uuid>.npz, one file per freckle layer.
MAP_DIR = "skin_detail"
# Not a core dial: how many blemishes a new blemish layer places when the request names no count.
BLEMISH_COUNT_DEFAULT = 3
# The size slider of one mole, mm: [min, max, default]. Moles judged natural were 1.7-4.0 mm across; the owner
# asked for larger ones, and 8 mm draws cleanly.
MOLE_D_MM = (1.7, 8.0, 2.5)
LAYER_NAMES = {"freckles": "Freckles", "moles": "Moles", "blemishes": "Blemishes"}


# Errors a face fit or a face measurement raises for a face it cannot use. The drawing skips such a face; a
# route turns it into a 422 with the same plain sentence.
FIT_ERRORS = (A.NoEdgesError, ValueError, np.linalg.LinAlgError)

_landmark_lock = threading.Lock()
_landmark_app = None

# Kept between requests, so that moving one slider of a preview redraws only what it changed: each layer's drawing
# per face (keyed by the pixels and the face it was drawn on), the picture as read from disk, the landmarks of each
# face and the freckle maps. Every key names the content or the file's size and time, so a changed picture or map
# is read again rather than answered from here.
DRAW_CACHE = A.ArrayCache(128 << 20)
_pictures = A.ArrayCache(160 << 20)
_landmarks = A.ArrayCache(1 << 20)
_maps = A.ArrayCache(96 << 20)


def landmark_app():
    """The CPU landmark model, built on first use and then reused by every request and every picture."""
    global _landmark_app
    with _landmark_lock:
        if _landmark_app is None:
            _landmark_app = IL.build_landmark_app()
        return _landmark_app


# ---- files -------------------------------------------------------------------------------------------------------


def new_map_relpath(character_id: int) -> str:
    return os.path.join(MAP_DIR, str(character_id), f"{uuid.uuid4().hex}.npz")


def remove_map_file(image_root: str, relpath: Optional[str]) -> None:
    """Delete one freckle map file. A file already gone is not an error; any other failure is logged."""
    if not relpath:
        return
    try:
        path = resolve_path_within(image_root, relpath)
    except ValueError as exc:
        logger.error(
            "Skin detail: refused to delete map %r outside the vault: %s", relpath, exc
        )
        return
    try:
        os.remove(path)
    except FileNotFoundError:
        logger.info("Skin detail: map %s was already gone", path)
    except OSError as exc:
        logger.error(
            "Skin detail: could not delete map %s: %s", path, exc, exc_info=True
        )


def remove_character_maps(image_root: str, character_id: int) -> None:
    """Delete a person's whole map folder. Called after the person's rows are gone; a failure is logged, not raised,
    because the person is already deleted and the remaining files are unreachable."""
    try:
        folder = resolve_path_within(image_root, MAP_DIR, str(character_id))
    except ValueError as exc:
        logger.error(
            "Skin detail: refused to delete the map folder of character %r: %s",
            character_id,
            exc,
        )
        return
    if not os.path.isdir(folder):
        return
    try:
        shutil.rmtree(folder)
    except OSError as exc:
        logger.error(
            "Skin detail: could not delete the map folder %s of character %s: %s",
            folder,
            character_id,
            exc,
            exc_info=True,
        )


def copy_map_file(image_root: str, source_rel: str, character_id: int) -> str:
    """Copy a freckle map to a new file of its own; returns the new vault-relative path."""
    dest_rel = new_map_relpath(character_id)
    dest = resolve_path_within(image_root, dest_rel)
    source = resolve_path_within(image_root, source_rel)
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    shutil.copyfile(source, dest)
    return dest_rel


# ---- views -------------------------------------------------------------------------------------------------------


def iso(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat()


def limits() -> dict[str, Any]:
    """The dial and strength ranges as [min, max, default], straight from the core. A two-ended freckle slider's
    default is its [low end, high end]."""
    return {
        "strength": {k: list(v) for k, v in STRENGTH_LIMITS.items()},
        "freckles": {
            **{k: list(v) for k, v in FRECKLE_LIMITS.items()},
            **{k: [lo, hi, list(d)] for k, (lo, hi, d) in FRECKLE_RANGES.items()},
        },
        "freckle_presets": copy.deepcopy(FRECKLE_PRESETS),
        "blemishes": {k: list(v) for k, v in BLEMISH_LIMITS.items()},
        "max_moles": MAX_MOLES,
        "max_blemishes": MAX_BLEMISHES,
        "blemish_count": [0, MAX_BLEMISHES, BLEMISH_COUNT_DEFAULT],
        "moles_d_mm": list(MOLE_D_MM),
    }


def _part(u: float, v: float) -> str:
    return SM.part_of(u, v)


def layer_view(row: SkinDetailLayer, layer: dict, set_ids: list[int]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": row.id,
        "character_id": row.character_id,
        "name": row.name,
        "kind": row.kind,
        "set_ids": sorted(set_ids),
        "created_at": iso(row.created_at),
        "updated_at": iso(row.updated_at),
    }
    if row.kind == "freckles":
        out.update(freckle_dials(layer))
        out.update(freckle_ranges(layer))
        # The colour slider's mark at each 0.01 step, from the layer's own stored rule.
        out["colour_swatches"] = freckle_swatches(
            layer["draw"], FRECKLE_RANGES["colours"][1]
        )
    elif row.kind == "moles":
        out["moles"] = [dict(m, part=_part(m["u"], m["v"])) for m in layer["moles"]]
    else:
        out["blemishes"] = [
            dict(b, part=_part(b["u"], b["v"])) for b in layer["blemishes"]
        ]
        out["seed"] = layer.get("seed")
        # None on a layer saved before the light rule: it takes the rule when its Light angle is next saved.
        out["light_angle"] = light_angle(layer)
        out["size_scale"] = layer.get("size_scale", BLEMISH_LIMITS["size_scale"][2])
    return out


def set_view(row: SkinDetailSet, members: list[SkinDetailSetLayer]) -> dict[str, Any]:
    return {
        "id": row.id,
        "character_id": row.character_id,
        "name": row.name,
        "colour": row.colour,
        "layers": [{"layer_id": m.layer_id, "strength": m.strength} for m in members],
        "created_at": iso(row.created_at),
        "updated_at": iso(row.updated_at),
    }


def load_layer_json(row: SkinDetailLayer) -> dict:
    return json.loads(row.layer_json)


def person_snapshot(session: Session, character_id: int) -> dict[str, Any]:
    """Every layer, set and membership of a person, as the GET route returns them."""
    layers = session.exec(
        select(SkinDetailLayer)
        .where(SkinDetailLayer.character_id == character_id)
        .order_by(SkinDetailLayer.id)
    ).all()
    sets = session.exec(
        select(SkinDetailSet)
        .where(SkinDetailSet.character_id == character_id)
        .order_by(SkinDetailSet.id)
    ).all()
    members = _members_by_set(session, [s.id for s in sets])
    set_ids_by_layer: dict[int, list[int]] = {}
    for set_id, rows in members.items():
        for m in rows:
            set_ids_by_layer.setdefault(m.layer_id, []).append(set_id)
    return {
        "layers": [
            layer_view(r, load_layer_json(r), set_ids_by_layer.get(r.id, []))
            for r in layers
        ],
        "sets": [set_view(s, members.get(s.id, [])) for s in sets],
    }


def _members_by_set(session: Session, set_ids: list[int]) -> dict[int, list]:
    if not set_ids:
        return {}
    rows = session.exec(
        select(SkinDetailSetLayer)
        .where(SkinDetailSetLayer.set_id.in_(set_ids))
        .order_by(SkinDetailSetLayer.set_id, SkinDetailSetLayer.position)
    ).all()
    out: dict[int, list] = {}
    for m in rows:
        out.setdefault(m.set_id, []).append(m)
    return out


def members_of(session: Session, set_id: int) -> list[SkinDetailSetLayer]:
    return _members_by_set(session, [set_id]).get(set_id, [])


def person_moles(session: Session, character_id: int) -> list[dict]:
    """Every mole of the person's mole layers: what a blemish placement keeps away from."""
    return [
        m
        for row in session.exec(
            select(SkinDetailLayer).where(
                SkinDetailLayer.character_id == character_id,
                SkinDetailLayer.kind == "moles",
            )
        ).all()
        for m in load_layer_json(row)["moles"]
    ]


def set_ids_of_layer(session: Session, layer_id: int) -> list[int]:
    return [
        m.set_id
        for m in session.exec(
            select(SkinDetailSetLayer).where(SkinDetailSetLayer.layer_id == layer_id)
        ).all()
    ]


# ---- the picture -------------------------------------------------------------------------------------------------


def picture_bgr(server, picture_id: int) -> tuple[Picture, np.ndarray]:
    """The picture row and its first frame as BGR. LookupError if there is no such picture or file; ValueError if
    the file cannot be read."""

    def fetch(session: Session):
        return session.get(Picture, picture_id)

    pic = studio_db.run_read(server.vault, fetch)
    if pic is None:
        raise LookupError("Picture not found")
    path = server.vault.library_picture_path(pic.file_path)
    if not path or not os.path.isfile(path):
        raise ValueError("The picture's file is missing on disk.")
    st = os.stat(path)
    key = (path, st.st_mtime_ns, st.st_size)
    return pic, _read_bgr(key)


def _read_bgr(key):
    path = key[0]
    hit = _pictures.get(key)
    if hit is not None:
        return hit[0]
    bgr = ImageUtils.load_image_or_video_bgr(path)
    if bgr is None:
        raise ValueError("The picture's file could not be read.")
    bgr.setflags(write=False)  # shared by the requests that read it from the cache
    _pictures.put(key, (bgr,))
    return bgr


def face_landmarks(bgr: np.ndarray, face_id: int, bbox) -> A.FaceLandmarks:
    """InsightFace's points for the face in *bbox*. ValueError, in plain words, when none can be measured."""
    if not bbox:
        raise ValueError("This face has no box on the picture.")
    digest = hashlib.blake2b(np.ascontiguousarray(bgr).data, digest_size=16)
    key = (digest.hexdigest(), bgr.shape, tuple(float(v) for v in bbox))
    hit = _landmarks.get(key)
    if hit is not None:
        lm68, lm106 = hit
        return A.FaceLandmarks(
            lm68=lm68, lm106=lm106, ref=face_id, bbox=[float(v) for v in bbox]
        )
    lm = IL.face_landmarks(landmark_app(), bgr, bbox, ref=face_id)
    if lm is None:
        raise ValueError("No face was found in its box on the picture.")
    _landmarks.put(key, (lm.lm68, lm.lm106))
    return lm


def _load_maps(path: str, sha256: str) -> dict:
    """A freckle layer's arrays (``apply.load_maps``), read once per file and kept while the file is unchanged."""
    st = os.stat(path)
    key = (path, st.st_mtime_ns, st.st_size, sha256)
    hit = _maps.get(key)
    if hit is not None:
        return {"lab": hit[0], "ext": hit[1]}
    maps = A.load_maps(path, sha256)
    for a in maps.values():
        a.setflags(
            write=False
        )  # shared by every drawing that reads them from the cache
    _maps.put(key, (maps["lab"], maps["ext"]))
    return maps


def fit(lm: A.FaceLandmarks) -> G.Face:
    try:
        return G.fit_face(lm.lm68, lm.lm106, None)
    except FIT_ERRORS as exc:
        logger.warning("Skin detail: face %s cannot be fitted: %s", lm.ref, exc)
        raise ValueError("This face cannot be fitted.") from exc


def person_face(session: Session, picture_id: int, character_id: int, face_id=None):
    """The person's face on the picture: the one named, or the first of theirs. Returns the Face row."""
    query = select(Face).where(
        Face.picture_id == picture_id, Face.character_id == character_id
    )
    if face_id is not None:
        query = query.where(Face.id == face_id)
    faces = session.exec(query.order_by(Face.id)).all()
    if not faces:
        raise ValueError("This person has no face on this picture.")
    return faces[0]


def open_face(server, picture_id: int, character_id: int, face_id=None):
    """(picture BGR, the person's Face row, its landmarks, its fitted face). Raises LookupError for a missing
    picture and ValueError, in plain words, for anything the person cannot be drawn on."""
    pic, bgr = picture_bgr(server, picture_id)

    def fetch(session: Session):
        face = person_face(session, picture_id, character_id, face_id)
        return face.id, face.bbox

    fid, bbox = studio_db.run_read(server.vault, fetch)
    lm = face_landmarks(bgr, fid, bbox)
    return bgr, fid, lm, fit(lm)


def picture_to_map(face: G.Face, x: float, y: float) -> Optional[tuple[float, float]]:
    """A picture point on the face's map, or None when it is off the face."""
    p = G.map_point(face, (x, y))
    return None if p is None else (float(p[0]), float(p[1]))


def map_to_picture(
    face: G.Face, shape, u: float, v: float
) -> tuple[float, float] | None:
    """A map point's place on the picture, or None when that point is not seen on this picture."""
    x, y, _J, _vis = G.project([(u, v)], face, shape)[0]
    if not (np.isfinite(x) and np.isfinite(y)):
        return None
    return float(x), float(y)


def new_id(prefix: str) -> str:
    return f"{prefix}{uuid.uuid4().hex[:8]}"


# ---- the person's stacks, and drawing them -----------------------------------------------------------------------


_hairline_lock = threading.Lock()


def _hairline_sources(session, cid):
    """A bounded, repeatable sample of originals, independent of the picture being drawn."""
    return session.exec(
        select(Face.id, Face.bbox_, Picture.file_path)
        .join(Picture, Picture.id == Face.picture_id)
        .outerjoin(SkinDetailRender, SkinDetailRender.picture_id == Picture.id)
        .where(
            Face.character_id == cid,
            Face.frame_index == 0,
            Face.bbox_.is_not(None),
            Picture.deleted.is_(False),
            SkinDetailRender.picture_id.is_(None),
        )
        .order_by(Face.id)
        .limit(8)
    ).all()


@functools.lru_cache(maxsize=256)
def _reference_hairline(path, mtime_ns, size, face_id, bbox):
    """Cache even a cropped forehead, but retry unreadable files and failed model loads."""
    img = _read_bgr((path, mtime_ns, size))
    face = fit(face_landmarks(img, face_id, json.loads(bbox)))
    rule = default_rule("freckles")["hairline"]
    mask = A.parse_hair(img, face, rule["classes"])
    return abs(face.yaw), hairline_row(mask, face, img.shape, rule)


def _saved_hairline(path):
    try:
        with open(path, encoding="utf-8") as saved:
            row = float(saved.read(64))
        if -G.PAD <= row < G.MAP:
            return row
    except FileNotFoundError:
        return None  # not measured yet: the caller measures it
    except (OSError, ValueError) as exc:
        logger.warning("Skin detail: cannot read hairline %s: %s", path, exc)
    return None


def _character_hairline(path, sources):
    """Keep one map row with the character's maps. Only visible hairlines contribute.

    Measured outside the lock, so one character's first measurement does not hold up every other
    preview. Two previews of the same character may both measure; they get the same row.
    """
    # Another preview may have finished measuring since this context was built.
    saved_row = _saved_hairline(path)
    if saved_row is not None:
        return saved_row
    samples = []
    seen = set()
    for face_id, bbox, source in sources:
        if not source or source in seen:
            continue
        try:
            st = os.stat(source)
            yaw, row = _reference_hairline(
                source, st.st_mtime_ns, st.st_size, face_id, bbox
            )
        except (OSError, ValueError, np.linalg.LinAlgError, cv2.error) as exc:
            logger.debug("Skin detail: skipping reference face %s: %s", face_id, exc)
            continue
        if row is not None:
            samples.append((yaw, row))
            seen.add(source)
    if not samples:
        return None
    # Prefer frontal views and resist a low fringe in one picture.
    samples.sort(key=lambda sample: sample[0])
    frontal = [row for yaw, row in samples if yaw <= 35]
    row = float(np.median(frontal[:5] or [samples[0][1]]))
    with _hairline_lock:
        # The first row saved wins, so every picture of the character uses the same one.
        saved_row = _saved_hairline(path)
        if saved_row is not None:
            return saved_row
        temp = f"{path}.{uuid.uuid4().hex}.tmp"
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(temp, "x", encoding="utf-8") as saved:
                saved.write(str(row))
            replace_file(temp, path)
        except OSError as exc:
            logger.warning("Skin detail: cannot save hairline %s: %s", path, exc)
            with suppress(OSError):
                os.remove(temp)
    return row


def picture_context(server, picture_id: int, bgr: np.ndarray) -> dict[str, Any]:
    """What the plugin needs for one picture, read from the database here and never by the plugin.

    ``people`` has one entry per person who has a face on the picture: their name, their faces with landmarks (the
    faces that cannot be measured are listed in ``unfitted`` instead), and every set in display order with each
    layer's dict, strength and map file. A person with no set gets no faces measured and ``sets: []``, so a request
    naming a set for them is refused rather than passed over. Map files are loaded only when a set is drawn.
    ``applied`` lists the person's layers already drawn on this picture, which a run leaves out unless asked again.
    ``looks`` holds the person's freckle layers that are in no set: body freckles may still take their look from one.
    """

    def fetch(session: Session):
        faces = session.exec(
            select(Face).where(
                Face.picture_id == picture_id, Face.character_id.is_not(None)
            )
        ).all()
        cids = sorted({f.character_id for f in faces})
        if not cids:
            return None
        sets = session.exec(
            select(SkinDetailSet)
            .where(SkinDetailSet.character_id.in_(cids))
            .order_by(SkinDetailSet.id)
        ).all()
        members = _members_by_set(session, [s.id for s in sets])
        layer_ids = {m.layer_id for rows in members.values() for m in rows}
        layers = (
            {
                r.id: r
                for r in session.exec(
                    select(SkinDetailLayer).where(SkinDetailLayer.id.in_(layer_ids))
                ).all()
            }
            if layer_ids
            else {}
        )
        looks = [
            row
            for row in session.exec(
                select(SkinDetailLayer)
                .where(
                    SkinDetailLayer.character_id.in_(cids),
                    SkinDetailLayer.kind == "freckles",
                )
                .order_by(SkinDetailLayer.id)
            ).all()
            if row.id not in layers
        ]
        names = {
            c.id: c.name
            for c in session.exec(select(Character).where(Character.id.in_(cids))).all()
        }
        applied = set(
            session.exec(
                select(SkinDetailApplied.layer_id).where(
                    SkinDetailApplied.picture_id == picture_id
                )
            ).all()
        )
        people: dict[str, Any] = {}
        for cid in cids:
            own_sets = [s for s in sets if s.character_id == cid]
            has_freckles = any(
                layer.character_id == cid and layer.kind == "freckles"
                for layer in layers.values()
            )
            hairline_path = None
            if has_freckles:
                try:
                    hairline_path = resolve_path_within(
                        server.vault.image_root, MAP_DIR, str(cid), "hairline.txt"
                    )
                except ValueError as exc:
                    logger.warning(
                        "Skin detail: inaccessible hairline for %s: %s", cid, exc
                    )
            saved_row = _saved_hairline(hairline_path) if hairline_path else None
            people[str(cid)] = {
                "hairline": saved_row,
                "hairline_path": hairline_path,
                "references": _hairline_sources(session, cid)
                if hairline_path and saved_row is None
                else [],
                "name": names.get(cid, f"person {cid}"),
                # Nothing to draw without a set, so no landmarks are worth measuring.
                "faces": [(f.id, f.bbox) for f in faces if f.character_id == cid]
                if own_sets
                else [],
                "applied": sorted(
                    m.layer_id
                    for rows in members.values()
                    for m in rows
                    if m.layer_id in applied and layers[m.layer_id].character_id == cid
                ),
                "sets": [
                    {
                        "set_id": s.id,
                        "name": s.name,
                        "colour": s.colour,
                        "layers": [
                            {
                                "layer_id": m.layer_id,
                                "kind": layers[m.layer_id].kind,
                                "strength": m.strength,
                                "layer": load_layer_json(layers[m.layer_id]),
                                "map_file": layers[m.layer_id].map_file,
                            }
                            for m in members.get(s.id, [])
                        ],
                    }
                    for s in own_sets
                ],
                "looks": [
                    {
                        "layer_id": row.id,
                        "kind": row.kind,
                        "strength": STRENGTH_LIMITS["freckles"][2],
                        "layer": load_layer_json(row),
                    }
                    for row in looks
                    if row.character_id == cid
                ],
            }
        return people

    raw = studio_db.run_read(server.vault, fetch)
    if not raw:
        return {"picture_id": picture_id, "people": {}}
    image_root = server.vault.image_root
    people: dict[str, Any] = {}
    for key, person in raw.items():
        faces, unfitted = [], []
        for face_id, bbox in person["faces"]:
            try:
                faces.append(face_landmarks(bgr, face_id, bbox))
            except ValueError as exc:
                logger.warning(
                    "Skin detail: face %s of %s on picture %s not measured: %s",
                    face_id,
                    person["name"],
                    picture_id,
                    exc,
                )
                unfitted.append(str(exc))
        sets = []
        for s in person["sets"]:
            layers = []
            for lay in s["layers"]:
                map_path = None
                if lay["map_file"]:
                    try:
                        map_path = resolve_path_within(image_root, lay["map_file"])
                    except ValueError as exc:
                        # Left without a path, the layer is refused in plain words when it is drawn.
                        logger.error(
                            "Skin detail: layer %s's map %r is outside the vault: %s",
                            lay["layer_id"],
                            lay["map_file"],
                            exc,
                        )
                layers.append(dict(lay, map_path=map_path))
            sets.append(dict(s, layers=layers))
        references = person["references"]
        people[key] = {
            "hairline": person["hairline"],
            "hairline_path": person["hairline_path"],
            "references": [
                (fid, box, server.vault.library_picture_path(path))
                for fid, box, path in references
            ],
            "name": person["name"],
            "faces": faces,
            "unfitted": unfitted,
            "sets": sets,
            "looks": person["looks"],
            "applied": person["applied"],
        }
    return {"picture_id": picture_id, "people": people}


def _drafted(layer: dict, draft: dict, avoid: list) -> dict:
    """A copy of a saved layer with the unsaved settings of a preview applied, checked as a saved layer is.

    ``draft`` may hold the freckle dials (FRECKLE_LIMITS: ``amount``, ``nose``, ``size``, ``uneven``, ``colour``, ``paler``, ``edges``), ``moles`` as face-map points (moles), or ``count``
    (blemishes, placed with the layer's own seed away from ``avoid`` as a save would) and ``size_scale``, ``light_angle``
    (blemishes, BLEMISH_LIMITS; a layer saved before the light rule takes today's rule). ValueError for a setting the
    layer's kind does not have, or one outside its limits."""
    kind = layer["kind"]
    allowed = {
        "freckles": set(FRECKLE_LIMITS) | set(FRECKLE_RANGES),
        "moles": {"moles"},
        "blemishes": {"count", *BLEMISH_LIMITS},
    }
    wrong = sorted(set(draft) - allowed[kind])
    if wrong:
        raise ValueError(f"A {kind} layer has no {', '.join(wrong)}.")
    out = copy.deepcopy(layer)
    for k in FRECKLE_LIMITS:
        if k in draft:
            out[k] = float(draft[k])
    for k in FRECKLE_RANGES:
        if k in draft:
            out[k] = [float(x) for x in draft[k]]
    if kind == "freckles" and draft:
        pin_freckle_rule(out)  # as the save will: the preview shows what saving draws
    if "moles" in draft:
        out["moles"] = [
            dict(
                id=f"m{i + 1}", u=float(m["u"]), v=float(m["v"]), d_mm=float(m["d_mm"])
            )
            for i, m in enumerate(draft["moles"])
        ]
    if "size_scale" in draft:
        out["size_scale"] = float(draft["size_scale"])
    if "light_angle" in draft:
        set_light_angle(out, draft["light_angle"])
    if "count" in draft and draft["count"] != len(layer["blemishes"]):
        out["blemishes"] = B.place_blemishes(
            int(layer["seed"]), int(draft["count"]), avoid
        )
    A.check_layer(out)
    return out


def _stack(person: dict, choice: Optional[dict]) -> list[tuple[int, A.StackEntry]]:
    """The stack a person's choice draws, as (layer id, entry): the named set (or the first set) at its saved
    strengths, with the named overrides and any layer's unsaved settings (``_drafted``), leaving out the layers
    named in ``hidden`` and the layers already drawn on the picture (``applied``) unless ``reapply`` is true.
    ValueError when the choice names a set or a layer the person does not have."""
    sets = person["sets"]
    if choice is None:
        if not sets:
            return []
        chosen, strengths = sets[0], {}
    else:
        wanted = choice.get("set_id")
        chosen = next((s for s in sets if s["set_id"] == wanted), None)
        if chosen is None:
            raise ValueError(f"Set {wanted!r} is not one of this person's sets.")
        strengths = choice.get("strengths") or {}
    drafts = {} if choice is None else (choice.get("layers") or {})
    hidden = [] if choice is None else (choice.get("hidden") or [])
    if not isinstance(hidden, list):
        raise ValueError("hidden must be a list of layer ids.")
    hidden = {str(h) for h in hidden}
    by_id = {str(lay["layer_id"]): lay for lay in chosen["layers"]}
    unknown = sorted((set(strengths) | set(drafts) | hidden) - set(by_id))
    if unknown:
        raise ValueError(
            f"Layers {', '.join(unknown)} are not in set {chosen['set_id']}."
        )
    # Drawn again only when the user asks: a second drawing doubles every mark.
    if not (choice or {}).get("reapply"):
        hidden |= {str(lid) for lid in person.get("applied") or ()}
    stack = []
    hairline = person.get("hairline")
    measured = hairline is not None
    for key, lay in by_id.items():
        if key in hidden:
            continue
        strength = strengths.get(key, lay["strength"])
        A.check_strength(lay["kind"], strength)
        maps = None
        if lay["kind"] == "freckles":
            if not lay["map_path"] or not lay["layer"].get("map"):
                raise ValueError(f"The freckle layer {key} has no map file.")
            try:
                maps = _load_maps(lay["map_path"], lay["layer"]["map"]["sha256"])
            except FileNotFoundError as exc:
                raise ValueError(
                    f"The freckle map of layer {key} is missing from the vault."
                ) from exc
            except ValueError as exc:
                # The error names the map's path on the server, so only the log gets it.
                logger.error("Skin detail: layer %s's map is refused: %s", key, exc)
                raise ValueError(
                    f"The freckle map of layer {key} is damaged or was changed on disk."
                ) from exc
        layer = lay["layer"]
        if key in drafts:
            layer = _drafted(layer, drafts[key], choice.get("avoid") or [])
        if layer["draw"].get("hairline") and person.get("hairline_path"):
            if not measured:
                hairline = _character_hairline(
                    person["hairline_path"], person["references"]
                )
                measured = True
            if hairline is not None:
                layer = dict(layer, character_hairline=hairline)
        stack.append(
            (
                int(lay["layer_id"]),
                A.StackEntry(layer=layer, strength=strength, maps=maps),
            )
        )
    return stack


def draw_people(
    img_bgr: np.ndarray, people: dict[str, Any], spec: Optional[dict] = None
) -> tuple[np.ndarray, int, list[str], list[int]]:
    """The picture with each person's stack drawn on their faces.

    Args:
        img_bgr: BGR uint8 picture.
        people: ``picture_context(...)["people"]``.
        spec: None draws each person's first set at its saved strengths. A dict maps a character id (a string)
            to ``{"set_id", "strengths": {layer_id: strength}, "layers": {layer_id: draft}, "hidden": [layer_id],
            "avoid": [moles], "reapply": bool}`` (``layers``, ``hidden``, ``avoid`` and ``reapply`` optional, see
            ``_drafted``; a hidden layer is not drawn, nor is a layer already on the picture unless ``reapply``),
            and draws only the people it names.

    Returns:
        (picture, faces drawn, plain-words messages for each face left as it was, the layer ids drawn on at
        least one face).

    Raises:
        ValueError: a set or layer that is not the person's, or a strength out of range.
    """
    out = img_bgr
    drawn = 0
    messages: list[str] = []
    layer_ids: set[int] = set()
    if spec is None:
        chosen = {k: None for k in people}
    else:
        chosen = {k: v for k, v in spec.items() if k in people}
    for key in sorted(chosen, key=int):
        person = people[key]
        stack = _stack(person, chosen[key])
        for reason in person["unfitted"]:
            messages.append(f"A face of {person['name']} was left as it was: {reason}")
        if not person["faces"]:
            continue
        if stack:
            out, report = A.apply(
                out,
                person["faces"],
                [entry for _, entry in stack],
                cache=DRAW_CACHE,
                original=img_bgr,
            )
            drawn += len(report.drawn)
            if report.drawn:
                layer_ids.update(lid for lid, _ in stack)
            for skipped in report.skipped:
                messages.append(
                    f"A face of {person['name']} was left as it was: {skipped['reason']}"
                )
        paint = (chosen[key] or {}).get("paint")
        if (
            paint
            # A null layer_id is an area whose freckle layer was deleted: kept, with no look to draw it in.
            and not (
                isinstance(paint, dict)
                and (paint.get("hidden") or paint.get("layer_id", "") is None)
            )
            and person["faces"]
        ):
            out, reason = _painted(out, img_bgr, person, chosen[key])
            if reason is not None:
                messages.append(
                    f"The body freckles of {person['name']} were left out: {reason}"
                )
    return out, drawn, messages, sorted(layer_ids)


def _painted(out, img_bgr, person, choice):
    """(out with the body freckles of one person (``choice["paint"]``: ``{"layer_id", "selection"}``, a Mark where
    selection) filled in, in the look of that freckle layer as the chosen set draws it (its strength and unsaved
    settings), at its strength in another of the person's sets, or at the default strength when it is in none; None, or
    the fixed reason the freckles were left out). A face that cannot be fitted or measured leaves out as it was, as
    ``A.apply`` leaves such a face. ValueError for a layer that is not one of the person's freckle layers, or a
    selection that does not parse."""
    paint = choice["paint"]
    if not isinstance(paint, dict):
        raise ValueError("paint must be an object with layer_id and selection.")
    key = str(paint.get("layer_id"))
    found = None
    for s in sorted(person["sets"], key=lambda s: s["set_id"] != choice.get("set_id")):
        found = next((lay for lay in s["layers"] if str(lay["layer_id"]) == key), None)
        if found is not None:
            break
    else:
        found = next(
            (lay for lay in person["looks"] if str(lay["layer_id"]) == key), None
        )
    if found is None or found["kind"] != "freckles":
        raise ValueError(f"Layer {key} is not one of this person's freckle layers.")
    selection = Selection.model_validate(paint.get("selection") or {})
    marked = render_mask(selection, img_bgr[..., ::-1]).astype(np.float32) / 255.0
    layer = found["layer"]
    drafts = choice.get("layers") or {}
    if key in drafts:
        layer = _drafted(layer, drafts[key], [])
    strength = float((choice.get("strengths") or {}).get(key, found["strength"]))
    A.check_strength("freckles", strength)
    lm = person["faces"][0]
    try:
        face = G.fit_face(lm.lm68, lm.lm106)
        s_face = A.face_blur(img_bgr, face, layer["draw"]["face_blur"])
        tone = A.freckle_tone(img_bgr, face, layer["draw"], DRAW_CACHE)
        grey = A.picture_grey(img_bgr, face, DRAW_CACHE)
    except (ValueError, np.linalg.LinAlgError, cv2.error) as exc:
        logger.warning(
            "Skin detail: body freckles of %s left out, face %s (bbox %s) cannot "
            "be fitted or measured: %s",
            person["name"],
            lm.ref,
            lm.bbox,
            exc,
        )
        return out, A.skip_reason(exc)
    out, _n = P.draw_filled(
        out, img_bgr, face, layer, marked, strength, s_face, tone, grey
    )
    return out, None


def add_layer_row(
    session: Session,
    character_id: int,
    name: str,
    layer: dict,
    map_file: Optional[str],
    set_id: Optional[int],
    strength: float,
) -> SkinDetailLayer:
    """Insert a layer and, when asked, add it to one of the person's sets. The caller checks the set first."""
    now = datetime.now(timezone.utc)
    row = SkinDetailLayer(
        character_id=character_id,
        name=name,
        kind=layer["kind"],
        layer_json=json.dumps(layer),
        map_file=map_file,
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    session.flush()
    if set_id is not None:
        position = len(members_of(session, set_id))
        session.add(
            SkinDetailSetLayer(
                set_id=set_id, layer_id=row.id, position=position, strength=strength
            )
        )
    return row


def new_freckle_map(image_root: str, character_id: int, seed: int):
    """Make a new freckle layer's map from the stored numbers and a seed, and save its file under the vault.

    CPU only, about a second: no picture and no image model. Returns (layer, map relpath). The caller writes the
    layer row, and removes the file with ``remove_map_file`` when that write fails.
    """
    lab, ext, fields = B.freckle_maps(seed)
    rel = new_map_relpath(character_id)
    path = resolve_path_within(image_root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        fields["map"]["sha256"] = A.save_maps(path, lab, ext)
        return A.new_layer("freckles", **fields), rel
    except BaseException:
        remove_map_file(image_root, rel)
        raise


# ---- results and their originals ---------------------------------------------------------------------------------

# The built-in plugin's name: a run of it draws on the original.
PLUGIN_NAME = "skin_detail"
# The longest people spec kept with a result (Mark where selections hold up to 20,000 points).
MAX_PEOPLE_TEXT = 1_000_000


def _live_originals(session: Session, picture_ids: list[int]) -> dict[int, int]:
    """picture id -> its original, for each of *picture_ids* that is a skin-detail result of a picture that is not
    in the Scrapheap. A result whose original is in the Scrapheap stands as its own original."""
    if not picture_ids:
        return {}
    rows = session.exec(
        select(SkinDetailRender.picture_id, SkinDetailRender.original_id)
        .join(Picture, Picture.id == SkinDetailRender.original_id)
        .where(SkinDetailRender.picture_id.in_(set(picture_ids)))
        .where(Picture.deleted == False)  # noqa: E712
    ).all()
    return {int(pid): int(oid) for pid, oid in rows}


def originals_of(server, picture_ids: list[int]) -> list[int]:
    """Each picture's original, in order: the picture a skin-detail result was drawn on, or the picture itself.

    A run draws on these, so a layer hidden or changed since the result was made is gone from, or changed on, the
    new result instead of being drawn over the old marks.
    """
    found = studio_db.run_read(
        server.vault, lambda session: _live_originals(session, list(picture_ids))
    )
    return [found.get(pid, pid) for pid in picture_ids]


def original_view(server, picture_id: int) -> dict[str, Any]:
    """``{original_id, format, people}`` of the picture a skin-detail result was drawn on, and the people spec it was
    drawn with (``_drawable_people``); all None for any other picture."""

    def fetch(session: Session):
        oid = _live_originals(session, [picture_id]).get(picture_id)
        if oid is None:
            return {"original_id": None, "format": None, "people": None}
        row = session.get(SkinDetailRender, picture_id)
        people = _kept_people(picture_id, row.people_json if row else None)
        if people:
            people = _drawable_people(session, people)
        return {
            "original_id": oid,
            "format": session.get(Picture, oid).format,
            "people": people,
        }

    return studio_db.run_read(server.vault, fetch)


def _kept_people(picture_id: int, people_json: Optional[str]) -> Optional[dict]:
    """The people spec kept with a result, or None when there is none or it cannot be read."""
    if not people_json:
        return None
    try:
        return json.loads(people_json)
    except (ValueError, RecursionError) as exc:
        logger.warning(
            "Skin detail: result %s has an unreadable people spec, shown as none: %s",
            picture_id,
            exc,
        )
        return None


def _drawable_people(session: Session, people: dict) -> dict:
    """*people* without what was deleted or taken out of a set since it was kept, which a run refuses: a person whose
    set is gone is left out, as is a layer no longer in the set. A body area whose freckle layer was deleted keeps
    its selection with a null ``layer_id``, as its saved row does."""
    out = {}
    for key, entry in people.items():
        if not isinstance(entry, dict):
            out[key] = entry
            continue
        row = session.get(SkinDetailSet, entry.get("set_id"))
        if row is None or str(row.character_id) != key:
            logger.info(
                "Skin detail: set %s of person %s is gone, so the kept spec is read without them",
                entry.get("set_id"),
                key,
            )
            continue
        members = {str(m.layer_id) for m in members_of(session, row.id)}
        entry = dict(entry)
        for field in ("strengths", "layers"):
            if entry.get(field):
                entry[field] = {k: v for k, v in entry[field].items() if k in members}
        if entry.get("hidden"):
            entry["hidden"] = [h for h in entry["hidden"] if str(h) in members]
        paint = entry.get("paint")
        if paint and paint.get("layer_id") is not None:
            layer = session.get(SkinDetailLayer, paint["layer_id"])
            if layer is None or str(layer.character_id) != key:
                entry["paint"] = dict(paint, layer_id=None)
        out[key] = entry
    return out


def people_text(value: Any) -> Optional[str]:
    """The plugin's ``people`` parameter as JSON text to keep with a result: an object keyed by person id, sent as
    text or as an object. None for an empty value (each person's first set) and for anything else, which is
    logged and not kept, so a result's ``original`` never serves what it cannot read back."""
    if value is None or value == "" or value == {}:
        return None
    try:
        people = json.loads(value) if isinstance(value, str) else value
        # Compact, as the client sends it: a spec the routes accepted at the limit must not outgrow it here.
        text = json.dumps(people, separators=(",", ":"))
    except (ValueError, TypeError, RecursionError) as exc:
        logger.warning(
            "Skin detail: a run's people parameter is not JSON and is not kept: %s", exc
        )
        return None
    if not isinstance(people, dict) or len(text) > MAX_PEOPLE_TEXT:
        logger.warning(
            "Skin detail: a run's people parameter is not an object of at most %d characters and is not kept",
            MAX_PEOPLE_TEXT,
        )
        return None
    return text


def record_renders(
    server,
    originals: list[int],
    outputs: list[int],
    created: list[int],
    people: Optional[str] = None,
) -> None:
    """Record each new result against its original. Earlier results of the same original are kept: only the person
    decides which versions go (the Lightbox's comparison lists them, see ``versions_view``).

    Args:
        originals: the pictures the run drew on, in order.
        outputs: the run's output picture per original (the original itself when nothing was drawn).
        created: the outputs that are new pictures.
        people: the run's people spec (JSON text), kept with each new result so the Edit tab shows it again.
    """
    created_ids = set(created)

    def write(session: Session) -> None:
        for original, output in zip(originals, outputs):
            if output == original:
                continue
            row = session.get(SkinDetailRender, output)
            if row is None:
                if output not in created_ids:
                    continue
                row = SkinDetailRender(picture_id=output, original_id=original)
            elif row.original_id != original:
                continue
            row.people_json = people
            session.add(row)
            # A picture named twice in one run gives the same output twice: the second finds the first's row.
            session.flush()
        session.commit()

    studio_db.run_write(server.vault, write)


def versions_view(server, picture_id: int) -> dict[str, Any]:
    """``{original_id, stack_id, versions}``: the pictures in *picture_id*'s stack made from the same original, the original
    first and then the results in the order they were made, each ``{picture_id}``. No versions for a picture outside a
    stack; a picture in the Scrapheap is not listed."""

    def fetch(session: Session):
        pic = session.get(Picture, picture_id)
        row = session.get(SkinDetailRender, picture_id)
        original_id = row.original_id if row else picture_id
        if pic is None or pic.stack_id is None:
            return {"original_id": None, "stack_id": None, "versions": []}
        rows = session.exec(
            select(Picture.id)
            .outerjoin(SkinDetailRender, SkinDetailRender.picture_id == Picture.id)
            .where(Picture.stack_id == pic.stack_id)
            .where(Picture.deleted == False)  # noqa: E712
            .where(
                (Picture.id == original_id)
                | (SkinDetailRender.original_id == original_id)
            )
            .order_by(Picture.id != original_id, Picture.id)
        ).all()
        return {
            "original_id": original_id,
            "stack_id": pic.stack_id,
            "versions": [{"picture_id": pid} for pid in rows],
        }

    return studio_db.run_read(server.vault, fetch)


def then_on_outputs(
    server, pinned_server, source_id: int, output_ids: list[int], spec: dict
) -> list[int]:
    """Detail face's "Then apply the skin detail again": draw *spec* on each new output of a run on *source_id*,
    as a skin-detail result over it, so the output stays the picture underneath and its result stays live.

    The outputs' own faces are not found yet when a run's pictures are imported, so each output of the source's
    size gets the source's face rows first (Detail face keeps the face where it was). An output of another size
    is left as it is, and logged. Returns the results made. Nothing here fails the run: a refusal is logged.
    """
    from pixlstash.image_plugins.service import (
        _copy_source_faces,
    )  # the plugin module imports this one
    from pixlstash.services import plugin_service

    try:
        size = picture_bgr(pinned_server, source_id)[1].shape[:2]
        same = [
            pid
            for pid in output_ids
            if picture_bgr(pinned_server, pid)[1].shape[:2] == size
        ]
    except (LookupError, ValueError) as exc:
        logger.warning(
            "Skin detail: could not read picture %s or its outputs %s to draw the skin detail again: %s",
            source_id,
            output_ids,
            exc,
        )
        return []
    other = sorted(set(output_ids) - set(same))
    if other:
        logger.warning(
            "Skin detail: outputs %s of picture %s are another size, so the skin detail is not drawn on them",
            other,
            source_id,
        )
    if not same:
        return []
    try:
        # The run may have taken minutes, and the spec is older still.
        spec = studio_db.run_read(
            pinned_server.vault, lambda session: _drawable_people(session, spec)
        )
        people = people_text(spec)
        if people is None:
            # The plugin reads no spec as each person's first set, which is not what the source was drawn with.
            logger.warning(
                "Skin detail: the people spec of picture %s is empty or cannot be kept, so outputs %s stay without it",
                source_id,
                same,
            )
            return []
        _copy_source_faces(pinned_server, [source_id] * len(same), same, same)
        result = asyncio.run(
            plugin_service.run_plugin_on_pictures(
                server, PLUGIN_NAME, same, {"people": people}
            )
        )
        record_renders(
            pinned_server,
            same,
            result.get("output_picture_ids") or [],
            result.get("created_picture_ids") or [],
            people=people,
        )
    except Exception as exc:  # the run's pictures are in; this step must not take the import down with it
        logger.error(
            "Skin detail: drawing the skin detail again on outputs %s of picture %s failed; they stay without it: %s",
            same,
            source_id,
            exc,
            exc_info=True,
        )
        return []
    made = list(result.get("created_picture_ids") or [])
    logger.info(
        "Skin detail: drew the skin detail again on outputs %s as results %s",
        same,
        made,
    )
    return made
