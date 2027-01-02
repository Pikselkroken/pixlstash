"""The skin-detail routes: a person's layers and sets, and the picture previews.

Owner only for every write, like the character routes they sit beside. The reads of a person's skin detail are
character-scoped, so a share token for that person can read them. The preview and the face map read a picture and
are picture-scoped. Each route has its entry in ``authz/registry.py``. Layer and set ids are always looked up under
the person named in the path: another person's layer or set is a 404 (or a 422 when it is named in a body).

Drawing is in ``pixlstash/skin_detail`` and the storage helpers in ``services/skin_detail_service.py``. See
``docs/backend_architecture.md`` §8.3 for the contract.
"""

from __future__ import annotations

import json
import secrets
from datetime import datetime, timezone
from io import BytesIO
from typing import Annotated, Any, Literal, Optional

import cv2
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from PIL import Image
from pydantic import AfterValidator, BaseModel, ConfigDict, Field
from sqlmodel import Session, select

from pixlstash.db_models import Character
from pixlstash.db_models import Picture
from pixlstash.db_models.skin_detail import (
    SkinDetailLayer,
    SkinDetailPaint,
    SkinDetailSet,
    SkinDetailSetLayer,
)
from pixlstash.event_types import EventType
from pixlstash.image_plugins.service import _source_icc_profile
from pixlstash.pixl_logging import get_logger
from pixlstash.services import skin_detail_service as S
from pixlstash.services import studio_db
from pixlstash.services.edit_selection import Selection
from pixlstash.services.set_lock_service import enforce_pictures_not_locked
from pixlstash.skin_detail import apply as A
from pixlstash.skin_detail import build as B
from pixlstash.skin_detail import skin_map as SM
from pixlstash.utils.service.filter_helpers import (
    is_resource_scoped_request,
    narrow_cross_object_ids,
)
from pixlstash.skin_detail.layers import (
    FRECKLE_LIMITS,
    FRECKLE_RANGES,
    MAX_BLEMISHES,
    MAX_MOLES,
    pin_freckle_rule,
    set_light_angle,
)

logger = get_logger(__name__)

KINDS = Literal["freckles", "moles", "blemishes"]
# The most people one preview names: far past any picture's faces, a cap on the work a request asks for.
MAX_PEOPLE = 32
# A set's colour is an index into the frontend's palette, which cycles like projects'. The cap only keeps the
# number inside what the database stores.
COLOUR_MIN = 0
COLOUR_MAX = 10_000


def _stripped_name(value: str) -> str:
    """A set or layer name without its outer spaces; a name of spaces only is refused."""
    value = value.strip()
    if not value:
        raise ValueError("The name cannot be empty.")
    return value


# Every set and layer name: 1-200 characters once its outer spaces are gone.
Name = Annotated[
    str, Field(min_length=1, max_length=200), AfterValidator(_stripped_name)
]


class SetCreate(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: Name
    colour: Optional[int] = Field(default=None, ge=COLOUR_MIN, le=COLOUR_MAX)
    copy_of: Optional[int] = None


class LayerRef(BaseModel):
    model_config = ConfigDict(extra="ignore")

    layer_id: int
    strength: float


class SetPatch(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: Optional[Name] = None
    colour: Optional[int] = Field(default=None, ge=COLOUR_MIN, le=COLOUR_MAX)
    layers: Optional[list[LayerRef]] = None


class LayerCreate(BaseModel):
    """A new layer. Moles take either picture points (``x``, ``y``, ``d_px`` with ``picture_id``) or face-map
    points (``u``, ``v``, ``d_mm``); freckles and blemishes take an optional ``seed``, blemishes also ``count``."""

    model_config = ConfigDict(extra="ignore")

    kind: KINDS
    name: Optional[Name] = None
    set_id: Optional[int] = None
    picture_id: Optional[int] = None
    face_id: Optional[int] = None
    moles: Optional[list[dict[str, Any]]] = Field(default=None, max_length=MAX_MOLES)
    count: Optional[int] = Field(default=None, ge=0, le=MAX_BLEMISHES)
    seed: Optional[int] = Field(default=None, ge=0)


class LayerPatch(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: Optional[Name] = None
    amount: Optional[float] = None
    nose: Optional[float] = None
    size: Optional[float] = None
    uneven: Optional[float] = None
    colour: Optional[float] = None
    paler: Optional[float] = None
    edges: Optional[float] = None
    sizes_mm: Optional[list[float]] = Field(default=None, min_length=2, max_length=2)
    darkness: Optional[list[float]] = Field(default=None, min_length=2, max_length=2)
    colours: Optional[list[float]] = Field(default=None, min_length=2, max_length=2)
    moles: Optional[list[dict[str, Any]]] = Field(default=None, max_length=MAX_MOLES)
    picture_id: Optional[int] = None
    face_id: Optional[int] = None
    count: Optional[int] = Field(default=None, ge=0, le=MAX_BLEMISHES)
    reshuffle: bool = False
    light_angle: Optional[float] = None
    size_scale: Optional[float] = None


class LayerCopy(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: Optional[Name] = None
    replace_in_set: Optional[int] = None


class MapPoint(BaseModel):
    """A point on a person's face map, with a size in mm."""

    model_config = ConfigDict(extra="ignore")

    u: float
    v: float
    d_mm: float = Field(gt=0, le=20)


class LayerDraft(BaseModel):
    """Unsaved settings of one layer, for a preview while the layer is edited. Each field is checked against the
    layer's kind and limits as a saved one would be."""

    model_config = ConfigDict(extra="ignore")

    amount: Optional[float] = None
    nose: Optional[float] = None
    size: Optional[float] = None
    uneven: Optional[float] = None
    colour: Optional[float] = None
    paler: Optional[float] = None
    edges: Optional[float] = None
    sizes_mm: Optional[list[float]] = Field(default=None, min_length=2, max_length=2)
    darkness: Optional[list[float]] = Field(default=None, min_length=2, max_length=2)
    colours: Optional[list[float]] = Field(default=None, min_length=2, max_length=2)
    moles: Optional[list[MapPoint]] = Field(default=None, max_length=MAX_MOLES)
    count: Optional[int] = Field(default=None, ge=0, le=MAX_BLEMISHES)
    light_angle: Optional[float] = None
    size_scale: Optional[float] = None


class PersonChoice(BaseModel):
    model_config = ConfigDict(extra="ignore")

    set_id: int
    strengths: dict[str, float] = Field(default_factory=dict)
    layers: dict[str, LayerDraft] = Field(default_factory=dict)
    # Layers switched off for this preview (the eye in the layer row): not drawn, whatever their strength.
    hidden: list[str] = Field(default_factory=list)
    # Draw the layers already on the picture again. Without it they are left out, as Apply leaves them out.
    reapply: bool = False
    # Body freckles on this picture, drawn after the set (leave them out when they are hidden).
    paint: Optional["PaintDraw"] = None


class PaintDraw(BaseModel):
    """Body freckles: a Mark where selection filled in the look of one of the person's freckle layers."""

    model_config = ConfigDict(extra="ignore")

    layer_id: int
    selection: Selection = Field(default_factory=Selection)
    # Kept in the spec but not drawn (the Body row's eye), so a result keeps its area while it is hidden.
    hidden: bool = False


class PaintBody(PaintDraw):
    pass


class PaintOut(BaseModel):
    character_id: int
    layer_id: Optional[int]
    selection: dict[str, Any]
    hidden: bool


class PaintListOut(BaseModel):
    paint: list[PaintOut]


class VersionOut(BaseModel):
    picture_id: int


class VersionsOut(BaseModel):
    original_id: Optional[int]
    stack_id: Optional[int]
    versions: list[VersionOut]


class PreviewBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    people: dict[str, PersonChoice] = Field(default_factory=dict, max_length=MAX_PEOPLE)


class PicturePoint(BaseModel):
    """A point on a picture, with a size in picture px."""

    model_config = ConfigDict(extra="ignore")

    x: float
    y: float
    d_px: float = Field(gt=0)


class FaceMapBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    character_id: int
    face_id: Optional[int] = None
    to_picture: Optional[list[MapPoint]] = None
    to_map: Optional[list[PicturePoint]] = None


# ---- what the routes answer --------------------------------------------------------------------------------------
# For the API reference only (passed as ``responses=``): the handlers return plain dicts, so nothing here filters or
# reshapes an answer. The shapes are those of integration_architecture.md §2.13.


class _Answer(BaseModel):
    model_config = ConfigDict(extra="allow")


class LayerOut(_Answer):
    """A saved layer. ``amount``/``nose``/``size``/``uneven``/``colour`` on freckles, ``moles`` on moles, ``blemishes``,
    ``seed``, ``size_scale`` and ``light_angle`` on blemishes."""

    id: int
    character_id: int
    name: str
    kind: str
    set_ids: list[int]
    created_at: str
    updated_at: str


class SetMemberOut(_Answer):
    layer_id: int
    strength: float


class SetOut(_Answer):
    id: int
    character_id: int
    name: str
    colour: int
    layers: list[SetMemberOut]
    created_at: str
    updated_at: str


class SkinDetailOut(_Answer):
    """The limits of every dial ([min, max, default]) and the person's layers and sets."""

    limits: dict[str, Any]
    layers: list[LayerOut]
    sets: list[SetOut]


class DeleteSetOut(_Answer):
    deleted_set: int
    deleted_layers: list[int]


class FaceMapOut(_Answer):
    face_id: Optional[int] = None
    bbox: Optional[list[float]] = None
    to_picture: list[dict[str, Any]]
    to_map: list[dict[str, Any]]


class OriginalOut(_Answer):
    original_id: Optional[int] = None
    format: Optional[str] = None
    # The people spec the result was drawn with (the plugin's people parameter), null for an older result.
    people: Optional[dict[str, Any]] = None


def _answers(model, code=200) -> dict:
    return {code: {"model": model}}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _random_seed() -> int:
    return secrets.randbelow(2**31)


def _not_found(detail: str) -> HTTPException:
    return HTTPException(status_code=404, detail=detail)


def _unprocessable(exc: Exception) -> HTTPException:
    return HTTPException(status_code=422, detail=str(exc))


def _require_character(session: Session, character_id: int) -> None:
    if session.get(Character, character_id) is None:
        raise _not_found("Person not found")


def _own_set(session: Session, character_id: int, set_id: int) -> SkinDetailSet:
    row = session.get(SkinDetailSet, set_id)
    if row is None or row.character_id != character_id:
        raise _not_found("Set not found")
    return row


def _own_layer(session: Session, character_id: int, layer_id: int) -> SkinDetailLayer:
    row = session.get(SkinDetailLayer, layer_id)
    if row is None or row.character_id != character_id:
        raise _not_found("Layer not found")
    return row


def _mole_records(
    server,
    character_id: int,
    picture_id: Optional[int],
    face_id: Optional[int],
    moles: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Mole records in map coordinates. Picture points (``x``, ``y``, ``d_px``) are fitted to the person's face on
    the picture; map records (``u``, ``v``, ``d_mm``) pass through with their ids kept or made."""
    out: list[dict[str, Any]] = []
    try:
        if all({"u", "v", "d_mm"} <= set(m) for m in moles):
            for m in moles:
                out.append(
                    dict(
                        id=m.get("id") or S.new_id("m"),
                        u=float(m["u"]),
                        v=float(m["v"]),
                        d_mm=float(m["d_mm"]),
                    )
                )
            return out
        if not all({"x", "y", "d_px"} <= set(m) for m in moles):
            raise ValueError("Each mole needs u, v and d_mm, or x, y and d_px.")
    except (TypeError, ValueError) as exc:
        raise _unprocessable(
            ValueError(f"A mole's numbers are not usable: {exc}")
        ) from exc
    if picture_id is None:
        raise HTTPException(
            status_code=422, detail="Moles on a picture need its picture_id."
        )
    try:
        _bgr, _fid, _lm, face = S.open_face(server, picture_id, character_id, face_id)
    except LookupError as exc:
        raise _not_found(str(exc)) from exc
    except ValueError as exc:
        raise _unprocessable(exc) from exc
    for m in moles:
        try:
            x, y, d_px = float(m["x"]), float(m["y"]), float(m["d_px"])
        except (TypeError, ValueError) as exc:
            raise _unprocessable(
                ValueError(f"A mole's numbers are not usable: {exc}")
            ) from exc
        uv = S.picture_to_map(face, x, y)
        if uv is None:
            raise HTTPException(
                status_code=422,
                detail="A mole was placed off the face, so it cannot be drawn on it.",
            )
        out.append(
            dict(
                id=S.new_id("m"),
                u=uv[0],
                v=uv[1],
                d_mm=d_px / face.px_per_mm,
            )
        )
    return out


def create_router(server) -> APIRouter:
    router = APIRouter()

    def _changed(request: Request) -> None:
        server.vault.notify(
            EventType.CHANGED_CHARACTERS,
            {"origin_client_id": getattr(request.state, "origin_client_id", None)},
        )

    @router.get(
        "/characters/{character_id}/skin-detail",
        summary="A person's skin-detail layers and sets",
        responses=_answers(SkinDetailOut),
    )
    def get_skin_detail(character_id: int):
        def read(session: Session):
            _require_character(session, character_id)
            return S.person_snapshot(session, character_id)

        snapshot = studio_db.run_read(server.vault, read)
        return {"limits": S.limits(), **snapshot}

    @router.post(
        "/characters/{character_id}/skin-detail/sets",
        status_code=201,
        summary="Make a set",
        responses=_answers(SetOut, 201),
    )
    def create_set(character_id: int, body: SetCreate, request: Request):
        def write(session: Session):
            _require_character(session, character_id)
            members: list[SkinDetailSetLayer] = []
            if body.copy_of is not None:
                src = _own_set(session, character_id, body.copy_of)
                members = S.members_of(session, src.id)
            count = len(
                session.exec(
                    select(SkinDetailSet).where(
                        SkinDetailSet.character_id == character_id
                    )
                ).all()
            )
            now = _now()
            row = SkinDetailSet(
                character_id=character_id,
                name=body.name,
                colour=body.colour if body.colour is not None else count,
                created_at=now,
                updated_at=now,
            )
            session.add(row)
            session.flush()
            for pos, m in enumerate(members):
                session.add(
                    SkinDetailSetLayer(
                        set_id=row.id,
                        layer_id=m.layer_id,
                        position=pos,
                        strength=m.strength,
                    )
                )
            session.flush()
            view = S.set_view(row, S.members_of(session, row.id))
            session.commit()
            return view

        view = studio_db.run_write(server.vault, write)
        _changed(request)
        return JSONResponse(status_code=201, content=view)

    @router.patch(
        "/characters/{character_id}/skin-detail/sets/{set_id}",
        summary="Change a set",
        responses=_answers(SetOut),
    )
    def patch_set(character_id: int, set_id: int, body: SetPatch, request: Request):
        def write(session: Session):
            _require_character(session, character_id)
            row = _own_set(session, character_id, set_id)
            if body.name is not None:
                row.name = body.name.strip()
            if body.colour is not None:
                row.colour = body.colour
            if body.layers is not None:
                kinds = {}
                wanted = [ref.layer_id for ref in body.layers]
                if len(set(wanted)) != len(wanted):
                    raise _unprocessable(ValueError("A layer is in the set twice."))
                for ref in body.layers:
                    layer_row = session.get(SkinDetailLayer, ref.layer_id)
                    if layer_row is None or layer_row.character_id != character_id:
                        raise _unprocessable(
                            ValueError(
                                f"Layer {ref.layer_id} is not one of this person's layers."
                            )
                        )
                    kinds[ref.layer_id] = layer_row.kind
                    try:
                        A.check_strength(layer_row.kind, ref.strength)
                    except ValueError as exc:
                        raise _unprocessable(exc) from exc
                for old in S.members_of(session, row.id):
                    session.delete(old)
                session.flush()
                for pos, ref in enumerate(body.layers):
                    session.add(
                        SkinDetailSetLayer(
                            set_id=row.id,
                            layer_id=ref.layer_id,
                            position=pos,
                            strength=ref.strength,
                        )
                    )
            row.updated_at = _now()
            session.add(row)
            session.flush()
            view = S.set_view(row, S.members_of(session, row.id))
            session.commit()
            return view

        view = studio_db.run_write(server.vault, write)
        _changed(request)
        return view

    @router.delete(
        "/characters/{character_id}/skin-detail/sets/{set_id}",
        summary="Delete a set",
        responses=_answers(DeleteSetOut),
    )
    def delete_set(
        character_id: int,
        set_id: int,
        request: Request,
        delete_layers: bool = False,
    ):
        image_root = server.vault.image_root

        def write(session: Session):
            _require_character(session, character_id)
            row = _own_set(session, character_id, set_id)
            members = S.members_of(session, row.id)
            only_here = []
            if delete_layers:
                for m in members:
                    if len(S.set_ids_of_layer(session, m.layer_id)) == 1:
                        only_here.append(m.layer_id)
            files = []
            for m in members:
                session.delete(m)
            # Flushed first: the set's foreign key cascades in the database, and a membership left to the ORM
            # would then match no row.
            session.flush()
            session.delete(row)
            for lid in only_here:
                layer_row = session.get(SkinDetailLayer, lid)
                if layer_row is not None:
                    files.append(layer_row.map_file)
                    session.delete(layer_row)
            session.commit()
            return only_here, files

        deleted_layers, files = studio_db.run_write(server.vault, write)
        for rel in files:
            S.remove_map_file(image_root, rel)
        _changed(request)
        return {"deleted_set": set_id, "deleted_layers": deleted_layers}

    @router.post(
        "/characters/{character_id}/skin-detail/layers",
        status_code=201,
        summary="Make a layer",
        responses=_answers(LayerOut, 201),
    )
    def create_layer(character_id: int, body: LayerCreate, request: Request):
        name = body.name or S.LAYER_NAMES[body.kind]
        rel = None
        try:
            if body.kind == "freckles":
                seed = body.seed if body.seed is not None else _random_seed()
                layer, rel = S.new_freckle_map(
                    server.vault.image_root, character_id, seed
                )
            elif body.kind == "moles":
                records = _mole_records(
                    server,
                    character_id,
                    body.picture_id,
                    body.face_id,
                    body.moles or [],
                )
                layer = A.new_layer("moles", moles=records)
            else:
                seed = body.seed if body.seed is not None else _random_seed()
                count = (
                    body.count if body.count is not None else S.BLEMISH_COUNT_DEFAULT
                )
                # Blemishes keep away from the person's moles, as a reshuffle does.
                avoid = studio_db.run_read(
                    server.vault,
                    lambda session: S.person_moles(session, character_id),
                )
                layer = A.new_layer(
                    "blemishes",
                    blemishes=B.place_blemishes(seed, count, avoid),
                    seed=seed,
                )
        except ValueError as exc:
            raise _unprocessable(exc) from exc

        def write(session: Session):
            _require_character(session, character_id)
            if body.set_id is not None:
                _own_set(session, character_id, body.set_id)
            row = S.add_layer_row(
                session,
                character_id,
                name,
                layer,
                rel,
                body.set_id,
                A.default_strength(body.kind),
            )
            view = S.layer_view(
                row, layer, [body.set_id] if body.set_id is not None else []
            )
            session.commit()
            return view

        try:
            view = studio_db.run_write(server.vault, write)
        except BaseException:
            S.remove_map_file(server.vault.image_root, rel)
            raise
        _changed(request)
        return JSONResponse(status_code=201, content=view)

    @router.patch(
        "/characters/{character_id}/skin-detail/layers/{layer_id}",
        summary="Change a layer",
        responses=_answers(LayerOut),
    )
    def patch_layer(
        character_id: int, layer_id: int, body: LayerPatch, request: Request
    ):
        def read(session: Session):
            _require_character(session, character_id)
            row = _own_layer(session, character_id, layer_id)
            kind = row.kind
            avoid = []
            if kind == "blemishes" and (body.count is not None or body.reshuffle):
                # Blemishes keep away from the person's moles.
                avoid = S.person_moles(session, character_id)
            return kind, avoid

        kind, avoid = studio_db.run_read(server.vault, read)

        try:
            if body.moles is not None and kind != "moles":
                raise ValueError("Only a mole layer has moles.")
            dials = {
                k: getattr(body, k)
                for k in (*FRECKLE_LIMITS, *FRECKLE_RANGES)
                if getattr(body, k) is not None
            }
            if dials and kind != "freckles":
                raise ValueError(
                    "Only a freckle layer has amount, nose, size, uneven, colour, paler, edges and the size, darkness and colour ends."
                )
            if (
                body.count is not None
                or body.reshuffle
                or body.light_angle is not None
                or body.size_scale is not None
            ) and kind != "blemishes":
                raise ValueError(
                    "Only a blemish layer has a count, a size scale, a light angle and reshuffles."
                )
            moles = None
            if body.moles is not None:
                moles = _mole_records(
                    server,
                    character_id,
                    body.picture_id,
                    body.face_id,
                    body.moles,
                )
        except ValueError as exc:
            raise _unprocessable(exc) from exc

        def write(session: Session):
            row = _own_layer(session, character_id, layer_id)
            layer = S.load_layer_json(row)
            try:
                if row.kind == "freckles" and dials:
                    layer.update(dials)
                    # A layer saved before the dials, the centre rule or the hairline fade takes today's numbers
                    # for them and keeps them from now on.
                    pin_freckle_rule(layer)
                elif row.kind == "moles" and moles is not None:
                    layer["moles"] = moles
                if row.kind == "blemishes" and body.size_scale is not None:
                    layer["size_scale"] = body.size_scale
                if row.kind == "blemishes" and body.light_angle is not None:
                    # A layer saved before the light rule takes today's rule from now on.
                    set_light_angle(layer, body.light_angle)
                if row.kind == "blemishes" and (
                    body.reshuffle
                    or (
                        body.count is not None and body.count != len(layer["blemishes"])
                    )
                ):
                    seed = _random_seed() if body.reshuffle else layer.get("seed")
                    count = (
                        body.count
                        if body.count is not None
                        else len(layer["blemishes"])
                    )
                    layer["blemishes"] = B.place_blemishes(seed, count, avoid)
                    layer["seed"] = seed
                A.check_layer(layer)
            except ValueError as exc:
                raise _unprocessable(exc) from exc
            if body.name is not None:
                row.name = body.name.strip()
            row.layer_json = json.dumps(layer)
            row.updated_at = _now()
            session.add(row)
            session.flush()
            view = S.layer_view(row, layer, S.set_ids_of_layer(session, row.id))
            session.commit()
            return view

        view = studio_db.run_write(server.vault, write)
        _changed(request)
        return view

    @router.post(
        "/characters/{character_id}/skin-detail/layers/{layer_id}/copy",
        status_code=201,
        summary="Copy a layer",
        responses=_answers(LayerOut, 201),
    )
    def copy_layer(character_id: int, layer_id: int, body: LayerCopy, request: Request):
        image_root = server.vault.image_root

        def write(session: Session):
            _require_character(session, character_id)
            src = _own_layer(session, character_id, layer_id)
            replaced = None
            if body.replace_in_set is not None:
                _own_set(session, character_id, body.replace_in_set)
                replaced = next(
                    (
                        m
                        for m in S.members_of(session, body.replace_in_set)
                        if m.layer_id == layer_id
                    ),
                    None,
                )
                if replaced is None:
                    raise _unprocessable(
                        ValueError("That layer is not in the set to copy into.")
                    )
            new_file = None
            if src.map_file:
                try:
                    new_file = S.copy_map_file(image_root, src.map_file, character_id)
                except (FileNotFoundError, ValueError) as exc:
                    logger.warning(
                        "Skin detail: layer %s's map %s is missing; not copied: %s",
                        layer_id,
                        src.map_file,
                        exc,
                    )
                    raise _unprocessable(
                        ValueError(
                            "This freckle layer's map is missing from the vault, so it cannot be copied."
                        )
                    ) from exc
            try:
                now = _now()
                row = SkinDetailLayer(
                    character_id=character_id,
                    name=body.name or src.name,
                    kind=src.kind,
                    layer_json=src.layer_json,
                    map_file=new_file,
                    created_at=now,
                    updated_at=now,
                )
                session.add(row)
                session.flush()
                if replaced is not None:
                    session.delete(replaced)
                    session.flush()
                    session.add(
                        SkinDetailSetLayer(
                            set_id=body.replace_in_set,
                            layer_id=row.id,
                            position=replaced.position,
                            strength=replaced.strength,
                        )
                    )
                view = S.layer_view(
                    row,
                    S.load_layer_json(row),
                    [body.replace_in_set] if replaced is not None else [],
                )
                session.commit()
            except BaseException:
                session.rollback()
                S.remove_map_file(image_root, new_file)
                raise
            return view

        view = studio_db.run_write(server.vault, write)
        _changed(request)
        return JSONResponse(status_code=201, content=view)

    @router.delete(
        "/characters/{character_id}/skin-detail/layers/{layer_id}",
        status_code=204,
        summary="Delete a layer",
    )
    def delete_layer(character_id: int, layer_id: int, request: Request):
        image_root = server.vault.image_root

        def write(session: Session):
            _require_character(session, character_id)
            row = _own_layer(session, character_id, layer_id)
            rel = row.map_file
            for m in session.exec(
                select(SkinDetailSetLayer).where(
                    SkinDetailSetLayer.layer_id == layer_id
                )
            ).all():
                session.delete(m)
            session.flush()
            session.delete(row)
            session.commit()
            return rel

        rel = studio_db.run_write(server.vault, write)
        if rel:
            S.remove_map_file(image_root, rel)
        _changed(request)
        return Response(status_code=204)

    def _spec_of(body: PreviewBody) -> dict:
        """draw_people's spec for a preview. A blemish count is placed as a save would place it: away
        from the person's moles."""
        spec = {}
        for key, choice in body.people.items():
            spec[key] = {
                "set_id": choice.set_id,
                "strengths": choice.strengths,
                "layers": {
                    lid: draft.model_dump(exclude_none=True)
                    for lid, draft in choice.layers.items()
                },
                "hidden": choice.hidden,
                "reapply": choice.reapply,
            }
            if choice.paint is not None:
                spec[key]["paint"] = choice.paint.model_dump(mode="json")
            if key.isdecimal() and any(
                d.count is not None for d in choice.layers.values()
            ):
                spec[key]["avoid"] = studio_db.run_read(
                    server.vault,
                    lambda session, cid=int(key): S.person_moles(session, cid),
                )
        return spec

    @router.post(
        "/pictures/{picture_id}/skin-detail/preview",
        summary="Draw a picture with sets applied, without saving it",
        response_class=Response,
        responses={200: {"content": {"image/jpeg": {}}}},
    )
    def preview(picture_id: int, body: PreviewBody):
        try:
            pic, bgr = S.picture_bgr(server, picture_id)
        except LookupError as exc:
            raise _not_found(str(exc)) from exc
        except ValueError as exc:
            raise _unprocessable(exc) from exc
        people = S.picture_context(server, picture_id, bgr)["people"]
        spec = _spec_of(body)
        try:
            out, drawn, messages, _layer_ids = S.draw_people(bgr, people, spec)
        except ValueError as exc:
            raise _unprocessable(exc) from exc
        # Drawn on the photo's own pixel values, so it needs the photo's colour
        # profile to show the same colours.
        jpeg = BytesIO()
        Image.fromarray(cv2.cvtColor(out, cv2.COLOR_BGR2RGB)).save(
            jpeg,
            format="JPEG",
            quality=92,
            icc_profile=_source_icc_profile(
                server.vault.library_picture_path(pic.file_path)
            ),
        )
        return Response(
            content=jpeg.getvalue(),
            media_type="image/jpeg",
            headers={
                "X-Content-Type-Options": "nosniff",
                "X-Skin-Detail-Drawn": str(drawn),
                "X-Skin-Detail-Skipped": str(len(messages)),
                # The named people's layers already on the picture, drawn only with reapply.
                "X-Skin-Detail-Applied": ",".join(
                    str(lid)
                    for key in spec
                    if key in people
                    for lid in people[key]["applied"]
                ),
            },
        )

    @router.post(
        "/pictures/{picture_id}/skin-detail/face-map",
        summary="Map points between a picture and a person's face map",
        responses=_answers(FaceMapOut),
    )
    def face_map(picture_id: int, body: FaceMapBody):
        try:
            bgr, fid, lm, face = S.open_face(
                server, picture_id, body.character_id, body.face_id
            )
        except LookupError as exc:
            raise _not_found(str(exc)) from exc
        except ValueError as exc:
            raise _unprocessable(exc) from exc
        shape = bgr.shape
        to_picture = []
        for m in body.to_picture or []:
            xy = S.map_to_picture(face, shape, m.u, m.v)
            if xy is None:
                raise HTTPException(
                    status_code=422,
                    detail="That point of the face map is not seen on this picture.",
                )
            to_picture.append({"x": xy[0], "y": xy[1], "d_px": m.d_mm * face.px_per_mm})
        to_map = []
        for p in body.to_map or []:
            uv = S.picture_to_map(face, p.x, p.y)
            if uv is None:
                raise HTTPException(
                    status_code=422,
                    detail="That point is not on the face, so it has no place on the face map.",
                )
            to_map.append(
                {
                    "u": uv[0],
                    "v": uv[1],
                    "d_mm": p.d_px / face.px_per_mm,
                    "part": SM.part_of(uv[0], uv[1]),
                }
            )
        return {
            "face_id": fid,
            "bbox": lm.bbox,
            "to_picture": to_picture,
            "to_map": to_map,
        }

    @router.get(
        "/pictures/{picture_id}/skin-detail/original",
        summary="The picture a skin-detail result was drawn on",
        responses=_answers(OriginalOut),
    )
    def original(request: Request, picture_id: int):
        answer = S.original_view(server, picture_id)
        # A scoped token sees the original only when that picture is in its scope too.
        narrow_cross_object_ids(server, request, [answer], {"original_id": "picture"})
        if answer["original_id"] is None or is_resource_scoped_request(request):
            # The spec names people, their sets and layers and their marked areas: a token scoped to pictures
            # gets none of it, whoever is on them. The owner's tab is what draws a result.
            answer["people"] = None
        if answer["original_id"] is None:
            answer["format"] = None
        return answer

    @router.get(
        "/pictures/{picture_id}/skin-detail/versions",
        summary="The pictures in a stack made from the same original",
        responses=_answers(VersionsOut),
    )
    def versions(request: Request, picture_id: int):
        if is_resource_scoped_request(request):
            # The stack's other pictures may be outside the token's scope, and choosing between versions is the
            # owner's work.
            return {"original_id": None, "stack_id": None, "versions": []}
        return S.versions_view(server, picture_id)

    # ---- body freckles: a marked area of one picture -----------------------------------------------------

    def _paint_view(row: SkinDetailPaint) -> dict:
        return {
            "character_id": row.character_id,
            "layer_id": row.layer_id,
            "selection": json.loads(row.selection_json),
            "hidden": row.hidden,
        }

    @router.get(
        "/pictures/{picture_id}/skin-detail/paint",
        summary="The body freckles on a picture, per person",
        responses=_answers(PaintListOut),
    )
    def get_paint(picture_id: int, request: Request):
        def read(session: Session):
            rows = session.exec(
                select(SkinDetailPaint)
                .where(SkinDetailPaint.picture_id == picture_id)
                .order_by(SkinDetailPaint.character_id)
            ).all()
            return {"paint": [_paint_view(r) for r in rows]}

        if is_resource_scoped_request(request):
            # People, their layers and their marked areas, as for the spec in ``original``: owner's work only.
            return {"paint": []}
        return studio_db.run_read(server.vault, read)

    @router.put(
        "/pictures/{picture_id}/skin-detail/paint/{character_id}",
        summary="Save a person's body freckles on a picture",
        responses=_answers(PaintOut),
    )
    def put_paint(
        picture_id: int, character_id: int, body: PaintBody, request: Request
    ):
        def write(session: Session):
            if session.get(Picture, picture_id) is None:
                raise _not_found("Picture not found")
            enforce_pictures_not_locked(session, [picture_id], "save body freckles")
            _require_character(session, character_id)
            layer = _own_layer(session, character_id, body.layer_id)
            if layer.kind != "freckles":
                raise HTTPException(
                    status_code=422,
                    detail="Painted freckles take the look of a freckle layer.",
                )
            row = session.get(SkinDetailPaint, (picture_id, character_id))
            if row is None:
                row = SkinDetailPaint(
                    picture_id=picture_id, character_id=character_id, hidden=False
                )
            row.layer_id = body.layer_id
            row.selection_json = json.dumps(body.selection.model_dump(mode="json"))
            row.hidden = body.hidden
            row.updated_at = _now()
            session.add(row)
            session.commit()
            session.refresh(row)
            return _paint_view(row)

        view = studio_db.run_write(server.vault, write)
        _changed(request)
        return view

    @router.delete(
        "/pictures/{picture_id}/skin-detail/paint/{character_id}",
        status_code=204,
        summary="Delete a person's body freckles on a picture",
    )
    def delete_paint(picture_id: int, character_id: int, request: Request):
        def write(session: Session):
            row = session.get(SkinDetailPaint, (picture_id, character_id))
            if row is None:
                raise _not_found("This person has no body freckles on this picture")
            enforce_pictures_not_locked(session, [picture_id], "delete body freckles")
            session.delete(row)
            session.commit()

        studio_db.run_write(server.vault, write)
        _changed(request)
        return Response(status_code=204)

    return router
