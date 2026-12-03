"""The Studio's routes (#2819): scenes, takes, items, favourites and the Workbench.

Owner only, every one: the Studio is where the owner makes pictures, and like
the workflow library it is no part of a shared view. See
``db_models/studio.py`` for what is stored and ``services/studio.py`` for how
a shot is written.
"""

from datetime import datetime, timezone
from typing import Literal, Optional, Union

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func
from sqlmodel import Session, select

from pixlstash.db_models import (
    Character,
    CharacterProjectMember,
    Picture,
    PictureSet,
    PictureSetMember,
    PictureSetProjectMember,
    Project,
    character_in_no_project,
    character_in_project,
    picture_set_in_no_project,
    picture_set_in_project,
)
from pixlstash.db_models.studio import (
    FAVOURITE_KINDS,
    ITEM_KINDS,
    Scene,
    SceneTake,
    StudioFavourite,
    StudioItem,
    WORKBENCH_KIND,
)
from pixlstash.pixl_logging import get_logger
from pixlstash.services import studio, studio_db
from pixlstash.services.comfyui_service import run_outcome
from pixlstash.services.project_membership_service import set_picture_set_projects
from pixlstash.services.set_lock_service import enforce_set_not_locked
from pixlstash.services.workflow_composition import CanvasAspect, CanvasMegapixels

logger = get_logger(__name__)

# What a run that ended leaves the Studio to say; a running one stays.
_ENDED = ("completed", "failed")


class CastMember(BaseModel):
    model_config = ConfigDict(extra="ignore")

    character_id: int
    outfit_set_id: Optional[int] = None
    doing: str = ""
    pose: str = ""
    brings: Literal["text", "lora", "refs"] = "refs"
    box: Optional[list[float]] = Field(default=None, min_length=4, max_length=4)


class PropPlacement(BaseModel):
    model_config = ConfigDict(extra="ignore")

    set_id: int
    state: str = ""
    held_by: Optional[int] = None
    box: Optional[list[float]] = Field(default=None, min_length=4, max_length=4)


class Camera(BaseModel):
    model_config = ConfigDict(extra="ignore")

    shot: Literal["wide", "medium", "close"] = "medium"
    # Any of the location's pictures, by its place in the set.
    view: int = Field(default=0, ge=0, le=999)
    # How far the camera may move from that picture's viewpoint.
    hold: Literal["exact", "near", "loose"] = "exact"
    # The canvas a run draws on: None is the location picture's own shape, and
    # the workflow's own size, for each.
    aspect: Optional[CanvasAspect] = None
    megapixels: Optional[CanvasMegapixels] = None


class Setting(BaseModel):
    model_config = ConfigDict(extra="ignore")

    weather: str = ""
    time: str = ""
    happening: str = ""
    light: str = ""


def _named(value: Optional[str]) -> Optional[str]:
    """A name with its spaces taken off; one of spaces alone is no name."""
    if value is None:
        return None
    if not value.strip():
        raise ValueError("The scene needs a name.")
    return value.strip()


class SceneCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)

    _name = field_validator("name")(_named)
    project_id: Optional[int] = None
    location_set_id: Optional[int] = None


class SceneUpdate(BaseModel):
    """Only the fields sent change; a list is replaced whole."""

    name: Optional[str] = Field(default=None, min_length=1, max_length=200)
    project_id: Optional[int] = None
    location_set_id: Optional[int] = None
    camera: Optional[Camera] = None

    _name = field_validator("name")(_named)
    setting: Optional[Setting] = None
    cast: Optional[list[CastMember]] = Field(default=None, max_length=32)
    props: Optional[list[PropPlacement]] = Field(default=None, max_length=32)


class ShotRequest(BaseModel):
    kind: Literal["still", "clip"] = "still"
    from_picture_id: Optional[int] = None
    # A workflow input that fans out takes up to 100 (MiniMax H3 Image's).
    max_references: int = Field(default=8, ge=0, le=100)
    # How the workflow's model names a reference: the pre-flight's `picture_tag`.
    picture_tag: Literal["picture {n}", "<Picture {n}>"] = "picture {n}"
    # Whether a laid-out still also gets its collage (see `Shot.composition`).
    composition: bool = False
    # Whether the workflow's model reads box lines (the pre-flight's
    # `box_lines`): a still with boxes is then written in that form.
    grounded: bool = False


class ShotComposition(BaseModel):
    """One boxed item of a collage and its box in the frame: a thing's picture,
    or a person as ``figure: "person"`` (a grey figure of their size)."""

    picture_id: Optional[int] = None
    figure: Optional[Literal["person"]] = None
    box: list[float] = Field(min_length=4, max_length=4)


class Shot(BaseModel):
    prompt: str
    negative: str
    references: list[int]
    loras: list[str]
    # The collage's pictures, left to right, one per boxed and cited item; empty
    # unless the request asked for `composition` and the shot is laid out.
    composition: list[ShotComposition] = Field(default_factory=list)


class RunStarted(BaseModel):
    key: str = Field(min_length=1, max_length=200)
    kind: Literal["still", "clip"] = "still"
    from_picture_id: Optional[int] = None


class RunsStarted(BaseModel):
    runs: list[RunStarted] = Field(min_length=1, max_length=64)


class FinishedTake(BaseModel):
    picture_id: int
    # The take it was finished from: one of the scene's takes.
    from_picture_id: int


class FinishedTakes(BaseModel):
    takes: list[FinishedTake] = Field(min_length=1, max_length=256)


class ItemKind(BaseModel):
    kind: Literal["outfit", "location", "prop"]


class FavouriteToggle(BaseModel):
    kind: Literal["scene", "cast", "outfit", "location", "prop"]
    item_id: int
    favourite: bool


class WorkbenchPictures(BaseModel):
    picture_ids: list[int] = Field(max_length=10000)


class WorkbenchSet(BaseModel):
    # None until something is first put on it.
    set_id: Optional[int] = None
    picture_ids: list[int]


class SceneDeleted(BaseModel):
    status: str
    id: int


class ItemKindSet(BaseModel):
    set_id: int
    kind: str


class ItemRemoved(BaseModel):
    set_id: int
    removed: bool


class FavouriteSet(BaseModel):
    kind: str
    item_id: int
    favourite: bool


class SceneResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: int
    name: str
    project_id: Optional[int] = None
    location_set_id: Optional[int] = None
    camera: dict
    setting: dict
    cast: list
    props: list
    runs: list
    takes: list
    ended: list = []
    favourite: bool = False


class Overview(BaseModel):
    model_config = ConfigDict(extra="allow")

    scenes: list
    cast: list
    outfits: list
    locations: list
    props: list


def _parse_scope(project: Optional[str]) -> Union[None, str, int]:
    """``any`` (or nothing) → None, ``none`` → "none", a number → that id."""
    if project in (None, "", "any"):
        return None
    if project == "none":
        return "none"
    try:
        return int(project)
    except ValueError as exc:
        raise HTTPException(
            status_code=422, detail="project_id is none or a project id"
        ) from exc


def create_router(server) -> APIRouter:
    router = APIRouter()

    def _favourites(session: Session) -> set[tuple[str, int]]:
        return {
            (row.kind, row.item_id) for row in session.exec(select(StudioFavourite))
        }

    def _scene(session: Session, scene_id: int) -> Scene:
        scene = session.get(Scene, scene_id)
        if scene is None:
            raise HTTPException(status_code=404, detail="No scene with that id.")
        return scene

    def _check_refs(session: Session, payload, holders=None) -> None:
        """Every id the request names is there: a 404 names the one that is not.

        Only what is sent is checked, so a scene whose person or set was
        deleted since can still be renamed. A prop's holder must be in
        *holders*, the cast the scene will have (the sent one by default).
        """
        if getattr(payload, "project_id", None) is not None:
            if session.get(Project, payload.project_id) is None:
                raise HTTPException(status_code=404, detail="No project with that id.")
        set_ids = {payload.location_set_id} if payload.location_set_id else set()
        character_ids: set[int] = set()
        for member in getattr(payload, "cast", None) or []:
            character_ids.add(member.character_id)
            if member.outfit_set_id is not None:
                set_ids.add(member.outfit_set_id)
        if holders is None:
            holders = character_ids
        for prop in getattr(payload, "props", None) or []:
            set_ids.add(prop.set_id)
            if prop.held_by is not None and prop.held_by not in holders:
                raise HTTPException(
                    status_code=422,
                    detail="A prop can only be held by someone in the scene's cast.",
                )
        for set_id in set_ids:
            if session.get(PictureSet, set_id) is None:
                raise HTTPException(
                    status_code=404, detail=f"No picture set with id {set_id}."
                )
        for character_id in character_ids:
            if session.get(Character, character_id) is None:
                raise HTTPException(
                    status_code=404, detail=f"No person with id {character_id}."
                )

    def _scene_body(session: Session, scene: Scene, ended=()) -> dict:
        # A take whose picture went to the Scrapheap is no take to show.
        takes = session.exec(
            select(SceneTake)
            .join(Picture, Picture.id == SceneTake.picture_id)
            .where(SceneTake.scene_id == scene.id, Picture.deleted.is_(False))
            .order_by(SceneTake.created_at.desc(), SceneTake.id.desc())
        ).all()
        formats = (
            dict(
                session.exec(
                    select(Picture.id, Picture.format).where(
                        Picture.id.in_([take.picture_id for take in takes])
                    )
                ).all()
            )
            if takes
            else {}
        )
        return {
            "id": scene.id,
            "name": scene.name,
            "project_id": scene.project_id,
            "location_set_id": scene.location_set_id,
            "camera": scene.camera or {},
            "setting": scene.setting or {},
            "cast": scene.cast or [],
            "props": scene.props or [],
            "runs": scene.runs or [],
            "takes": [
                {
                    "picture_id": take.picture_id,
                    "kind": take.kind,
                    "from_picture_id": take.from_picture_id,
                    "format": formats.get(take.picture_id),
                    "created_at": take.created_at,
                }
                for take in takes
            ],
            "ended": list(ended),
            "favourite": ("scene", scene.id) in _favourites(session),
        }

    def _file_ended_runs(session: Session, scene: Scene, library_uuid) -> list[dict]:
        """File each of the scene's runs that has ended as its takes.

        A run PixlStash no longer knows (it restarted) ends as ``lost``: its
        pictures, if it made any, are in the library but not in the scene.
        """
        still: list[dict] = []
        ended: list[dict] = []
        arrived: list[int] = []
        # A picture is one take, however many runs or reads reach it.
        filed = set(
            session.exec(
                select(SceneTake.picture_id).where(SceneTake.scene_id == scene.id)
            ).all()
        )
        for run in scene.runs or []:
            outcome = run_outcome(run["key"])
            started_in = (outcome or {}).get("library_uuid")
            if outcome is not None and started_in and started_in != library_uuid:
                outcome = None
            if outcome is None:
                logger.warning(
                    "Scene %s's run %s is no longer followed; its takes, if any, "
                    "were not filed in the scene.",
                    scene.id,
                    run["key"],
                )
                ended.append({"key": run["key"], "status": "lost", "message": None})
                continue
            if outcome["status"] not in _ENDED:
                still.append(run)
                continue
            ids = [
                pid
                for pid in dict.fromkeys(outcome.get("picture_ids") or [])
                if pid not in filed and session.get(Picture, pid) is not None
            ]
            arrived.extend(ids)
            for pid in ids:
                filed.add(pid)
                session.add(
                    SceneTake(
                        scene_id=scene.id,
                        picture_id=pid,
                        kind=run.get("kind") or "still",
                        from_picture_id=run.get("from_picture_id"),
                    )
                )
            ended.append(
                {
                    "key": run["key"],
                    "status": outcome["status"],
                    "message": outcome.get("message"),
                    "picture_count": len(ids),
                }
            )
        if arrived:
            # A take lands on the Workbench of the scene's project too, for
            # whatever is done to it next. Never in the way of the filing: a
            # locked Workbench is passed over.
            bench = _bench_set(
                session,
                scene.project_id if scene.project_id is not None else "none",
                create=True,
            )
            if bench.locked:
                logger.warning(
                    "Scene %s's takes %s were not put on Workbench set %s: it "
                    "is locked.",
                    scene.id,
                    arrived,
                    bench.id,
                )
            else:
                _put_on_bench(session, bench, arrived)
        if ended:
            scene.runs = still
            # New takes make it the scene shot last.
            scene.updated_at = datetime.now(timezone.utc)
            session.add(scene)
            session.commit()
            session.refresh(scene)
        return ended

    @router.get(
        "/studio/overview",
        summary="Everything the Studio lists",
        description=(
            "The scenes, cast, outfits, locations and props in one scope, for "
            "the Studio's sidebar and grids. `project_id` is a project's id, "
            "`none` (in no project) or absent (any project). Outfits follow the person "
            "who wears them; a person's `outfit_ids` are theirs. Each item's "
            "`picture_ids` are its angles in order. A person's `headshot_ids` "
            "(up to four) and `body_ids` (up to two) fill their card as a "
            "character sheet does, and `picture_count` is how many pictures "
            "they are in."
        ),
        response_model=Overview,
    )
    def overview(request: Request, project_id: Optional[str] = None):
        scope = _parse_scope(project_id)

        def fetch(session: Session):
            favourites = _favourites(session)
            scene_query = select(Scene)
            if scope == "none":
                scene_query = scene_query.where(Scene.project_id.is_(None))
            elif scope is not None:
                scene_query = scene_query.where(Scene.project_id == scope)
            scenes = session.exec(scene_query.order_by(Scene.updated_at.desc())).all()
            # Only pictures still in the library count: one sent to the
            # Scrapheap from a lightbox or a grid leaves the Studio with it.
            take_counts = dict(
                session.exec(
                    select(SceneTake.scene_id, func.count(SceneTake.id))
                    .join(Picture, Picture.id == SceneTake.picture_id)
                    .where(Picture.deleted.is_(False))
                    .group_by(SceneTake.scene_id)
                ).all()
            )
            covers = dict(
                session.exec(
                    select(SceneTake.scene_id, func.max(SceneTake.picture_id))
                    .join(Picture, Picture.id == SceneTake.picture_id)
                    .where(Picture.deleted.is_(False))
                    .group_by(SceneTake.scene_id)
                ).all()
            )
            all_scenes = session.exec(select(Scene)).all()
            used: dict[tuple[str, int], int] = {}
            for scene in all_scenes:
                if scene.location_set_id:
                    key = ("location", scene.location_set_id)
                    used[key] = used.get(key, 0) + 1
                for member in scene.cast or []:
                    for key in (
                        ("cast", member.get("character_id")),
                        ("outfit", member.get("outfit_set_id")),
                    ):
                        used[key] = used.get(key, 0) + 1
                for entry in scene.props or []:
                    key = ("prop", entry.get("set_id"))
                    used[key] = used.get(key, 0) + 1

            char_query = select(Character)
            set_scope = None
            if scope == "none":
                char_query = char_query.where(character_in_no_project())
                set_scope = picture_set_in_no_project()
            elif scope is not None:
                char_query = char_query.where(character_in_project(scope))
                set_scope = picture_set_in_project(scope)
            people = [
                c
                for c in session.exec(char_query.order_by(Character.name)).all()
                if (c.name or "").strip()
            ]
            people_ids = {c.id for c in people}
            tiles = studio.sheet_tiles(session, people)

            item_rows = session.exec(
                select(StudioItem, PictureSet)
                .join(PictureSet, PictureSet.id == StudioItem.set_id)
                .where(StudioItem.kind.in_(ITEM_KINDS))
                .order_by(PictureSet.name)
            ).all()
            in_scope: Optional[set[int]] = None
            if set_scope is not None:
                in_scope = set(
                    session.exec(select(PictureSet.id).where(set_scope)).all()
                )
            set_ids = [row[1].id for row in item_rows]
            members: dict[int, list[int]] = {sid: [] for sid in set_ids}
            if set_ids:
                for set_id, picture_id in session.exec(
                    select(PictureSetMember.set_id, PictureSetMember.picture_id)
                    .join(Picture, Picture.id == PictureSetMember.picture_id)
                    .where(
                        PictureSetMember.set_id.in_(set_ids),
                        Picture.deleted.is_(False),
                    )
                    # Stills first, in angle order, then videos: a view number
                    # names the same picture here as in the shot's `angles`.
                    .order_by(Picture.is_video, PictureSetMember.picture_id)
                ).all():
                    members[set_id].append(picture_id)

            # Every project each person and set is in: a card's Project menu
            # ticks them. A scene is in one project or none.
            set_projects: dict[int, list[int]] = {}
            for set_id, pid in session.exec(
                select(
                    PictureSetProjectMember.set_id, PictureSetProjectMember.project_id
                )
                .where(PictureSetProjectMember.set_id.in_(set_ids))
                .order_by(PictureSetProjectMember.project_id)
            ).all():
                set_projects.setdefault(set_id, []).append(pid)
            people_projects: dict[int, list[int]] = {}
            for char_id, pid in session.exec(
                select(
                    CharacterProjectMember.character_id,
                    CharacterProjectMember.project_id,
                )
                .where(CharacterProjectMember.character_id.in_(people_ids))
                .order_by(CharacterProjectMember.project_id)
            ).all():
                people_projects.setdefault(char_id, []).append(pid)

            # Each card takes the shape of its pictures: width over height of
            # a set's first picture and a scene's cover, None when unknown.
            shown = [ids[0] for ids in members.values() if ids] + [
                pid for pid in covers.values() if pid
            ]
            aspects = {
                pid: round(width / height, 4)
                for pid, width, height in (
                    session.exec(
                        select(Picture.id, Picture.width, Picture.height).where(
                            Picture.id.in_(shown)
                        )
                    ).all()
                    if shown
                    else []
                )
                if width and height
            }

            lists: dict[str, list] = {kind: [] for kind in ITEM_KINDS}
            for row, pset in item_rows:
                if row.kind == "outfit":
                    # An outfit is in scope with its wearer.
                    if pset.parent_character_id is None:
                        if in_scope is not None and pset.id not in in_scope:
                            continue
                    elif pset.parent_character_id not in people_ids:
                        continue
                elif in_scope is not None and pset.id not in in_scope:
                    continue
                lists[row.kind].append(
                    {
                        "id": pset.id,
                        "kind": row.kind,
                        "name": pset.name,
                        "description": pset.description or "",
                        "character_id": pset.parent_character_id,
                        "picture_ids": members.get(pset.id, []),
                        "aspect": aspects.get((members.get(pset.id) or [None])[0]),
                        "project_ids": set_projects.get(pset.id, []),
                        "scene_count": used.get((row.kind, pset.id), 0),
                        "favourite": (row.kind, pset.id) in favourites,
                    }
                )
            outfit_ids: dict[int, list[int]] = {}
            for outfit in lists["outfit"]:
                if outfit["character_id"] is not None:
                    outfit_ids.setdefault(outfit["character_id"], []).append(
                        outfit["id"]
                    )
            return {
                "scenes": [
                    {
                        "id": s.id,
                        "kind": "scene",
                        "name": s.name,
                        "project_id": s.project_id,
                        "project_ids": [s.project_id] if s.project_id else [],
                        "location_set_id": s.location_set_id,
                        "cast_ids": [m.get("character_id") for m in (s.cast or [])],
                        "outfit_ids": [
                            m["outfit_set_id"]
                            for m in (s.cast or [])
                            if m.get("outfit_set_id") is not None
                        ],
                        "prop_ids": [p.get("set_id") for p in (s.props or [])],
                        "take_count": take_counts.get(s.id, 0),
                        "running": len(s.runs or []),
                        "cover_picture_id": covers.get(s.id),
                        "cover_aspect": aspects.get(covers.get(s.id)),
                        "updated_at": s.updated_at,
                        "favourite": ("scene", s.id) in favourites,
                    }
                    for s in scenes
                ],
                "cast": [
                    {
                        "id": c.id,
                        "kind": "cast",
                        "name": c.name,
                        "description": c.description or "",
                        "thumbnail_picture_id": c.thumbnail_picture_id,
                        "headshot_ids": tiles[c.id][0],
                        "body_ids": tiles[c.id][1],
                        "picture_count": tiles[c.id][2],
                        "outfit_ids": outfit_ids.get(c.id, []),
                        "project_ids": people_projects.get(c.id, []),
                        "scene_count": used.get(("cast", c.id), 0),
                        "favourite": ("cast", c.id) in favourites,
                    }
                    for c in people
                ],
                "outfits": lists["outfit"],
                "locations": lists["location"],
                "props": lists["prop"],
            }

        return studio_db.run_read(server.vault, fetch)

    @router.post(
        "/studio/scenes",
        summary="Make a scene",
        description="A new scene, empty but for its name, project and location.",
        response_model=SceneResponse,
        status_code=201,
    )
    def create_scene(payload: SceneCreate):
        def insert(session: Session):
            _check_refs(session, payload)
            scene = Scene(
                name=payload.name.strip(),
                project_id=payload.project_id,
                location_set_id=payload.location_set_id,
                camera={"shot": "medium", "view": 0},
            )
            session.add(scene)
            session.commit()
            session.refresh(scene)
            return _scene_body(session, scene)

        return studio_db.run_write(server.vault, insert)

    @router.get(
        "/studio/scenes/{scene_id}",
        summary="One scene and its takes",
        description=(
            "The scene, newest take first. Each of its shoots that has ended "
            "since the last read is filed first: a finished run's pictures "
            "become takes, and `ended` says how each run ended (`completed`, "
            "`failed`, or `lost` when PixlStash restarted and no longer knows "
            "it). `runs` are the shoots still drawing."
        ),
        response_model=SceneResponse,
    )
    def get_scene(request: Request, scene_id: int):
        library_uuid = request.state.library_lease.library_uuid

        def read(session: Session):
            scene = _scene(session, scene_id)
            ended = _file_ended_runs(session, scene, library_uuid)
            return _scene_body(session, scene, ended)

        return studio_db.run_write(server.vault, read)

    @router.patch(
        "/studio/scenes/{scene_id}",
        summary="Change a scene",
        description=(
            "Only the fields sent change; `cast` and `props` are replaced "
            "whole. A prop's `held_by` must be in the cast. 404 for an id "
            "that names nothing."
        ),
        response_model=SceneResponse,
    )
    def update_scene(scene_id: int, payload: SceneUpdate):
        sent = payload.model_fields_set

        def update(session: Session):
            scene = _scene(session, scene_id)
            # A prop's holder is checked against the cast the scene will have.
            holders = (
                {m.character_id for m in payload.cast}
                if "cast" in sent and payload.cast is not None
                else {m.get("character_id") for m in scene.cast or []}
            )
            _check_refs(session, payload, holders)
            if payload.name is not None:
                scene.name = payload.name.strip()
            if "project_id" in sent:
                scene.project_id = payload.project_id
            if "location_set_id" in sent:
                scene.location_set_id = payload.location_set_id
            # Only the fields a nested object sends change: its defaults would
            # otherwise reset the ones left out (a camera patch of its aspect
            # alone reset the shot and view).
            if payload.camera is not None:
                scene.camera = {
                    **(scene.camera or {}),
                    **payload.camera.model_dump(exclude_unset=True),
                }
            if payload.setting is not None:
                scene.setting = {
                    **(scene.setting or {}),
                    **payload.setting.model_dump(exclude_unset=True),
                }
            if payload.cast is not None:
                scene.cast = [m.model_dump() for m in payload.cast]
            if payload.props is not None:
                scene.props = [p.model_dump() for p in payload.props]
            if payload.cast is not None and payload.props is None:
                # Someone left the cast: what they held is put down.
                cast_ids = {m.character_id for m in payload.cast}
                scene.props = [
                    {
                        **p,
                        "held_by": p.get("held_by")
                        if p.get("held_by") in cast_ids
                        else None,
                    }
                    for p in scene.props or []
                ]
            scene.updated_at = datetime.now(timezone.utc)
            session.add(scene)
            session.commit()
            session.refresh(scene)
            return _scene_body(session, scene)

        return studio_db.run_write(server.vault, update)

    @router.delete(
        "/studio/scenes/{scene_id}",
        summary="Delete a scene",
        description=(
            "The scene and its list of takes go; the take pictures stay in the library."
        ),
        response_model=SceneDeleted,
    )
    def delete_scene(scene_id: int):
        def remove(session: Session):
            scene = _scene(session, scene_id)
            for take in session.exec(
                select(SceneTake).where(SceneTake.scene_id == scene_id)
            ).all():
                session.delete(take)
            favourite = session.get(StudioFavourite, ("scene", scene_id))
            if favourite is not None:
                session.delete(favourite)
            session.delete(scene)
            session.commit()
            return {"status": "deleted", "id": scene_id}

        return studio_db.run_write(server.vault, remove)

    @router.post(
        "/studio/scenes/{scene_id}/shot",
        summary="Write one shot of a scene",
        description=(
            "The prompt, negative, reference pictures and LoRAs one shoot of "
            "the scene sends to `POST /workflows/run`: the location's view the "
            "camera takes, each cast member in their outfit doing what the "
            "scene says, the props, and what the location is doing. Each "
            "reference is named in the prompt by its number, so only "
            "`max_references` (the workflow's picture inputs) are named, "
            "written as `picture_tag` says the workflow's model reads them. A "
            "clip `from_picture_id` (a still take) has that still as its one "
            "reference. With `composition`, a laid-out still also gets its "
            "collage: the picture after the last reference, named in the prompt, "
            "and listed in `composition` with each boxed item's picture and box, "
            "for `POST /workflows/run`'s input `composition`. With `grounded` "
            "(a model trained on box lines, the pre-flight's `box_lines`), a "
            "still with boxes is written as that model's box lines instead, "
            "with no collage. Stores nothing."
        ),
        response_model=Shot,
    )
    def shot(scene_id: int, payload: ShotRequest):
        def read(session: Session):
            scene = _scene(session, scene_id)
            if payload.from_picture_id is not None:
                take = session.exec(
                    select(SceneTake).where(
                        SceneTake.scene_id == scene_id,
                        SceneTake.picture_id == payload.from_picture_id,
                    )
                ).first()
                if take is None:
                    raise HTTPException(
                        status_code=404,
                        detail="That picture is not one of this scene's takes.",
                    )
            return studio.shot_for(
                session,
                scene,
                kind=payload.kind,
                from_picture_id=payload.from_picture_id,
                max_references=payload.max_references,
                picture_tag=payload.picture_tag,
                composition=payload.composition,
                grounded=payload.grounded,
            )

        return studio_db.run_read(server.vault, read)

    @router.post(
        "/studio/scenes/{scene_id}/runs",
        summary="Follow a scene's shoots",
        description=(
            "The runs `POST /workflows/run` started for this scene, by the "
            "`run_id` (or `prompt_id`) it answered with. Reading the scene "
            "then files each run's pictures as takes once it ends."
        ),
        response_model=SceneResponse,
    )
    def follow_runs(scene_id: int, payload: RunsStarted):
        def update(session: Session):
            scene = _scene(session, scene_id)
            known = {run["key"] for run in scene.runs or []}
            # A key sent twice in one request is still one run.
            added = {
                run.key: run.model_dump()
                for run in payload.runs
                if run.key not in known
            }
            scene.runs = [*(scene.runs or []), *added.values()]
            scene.updated_at = datetime.now(timezone.utc)
            session.add(scene)
            session.commit()
            session.refresh(scene)
            return _scene_body(session, scene)

        return studio_db.run_write(server.vault, update)

    @router.post(
        "/studio/scenes/{scene_id}/takes",
        summary="File finished pictures as a scene's takes",
        description=(
            "Pictures a finishing step made from the scene's takes (a picture "
            "plugin's outputs), each filed beside the take it came from, as "
            "the same kind. A picture already a take stays as it is. 404 for "
            "a picture that is not there, or a `from_picture_id` that is not "
            "one of this scene's takes."
        ),
        response_model=SceneResponse,
    )
    def add_finished_takes(scene_id: int, payload: FinishedTakes):
        def update(session: Session):
            scene = _scene(session, scene_id)
            takes = {
                take.picture_id: take
                for take in session.exec(
                    select(SceneTake).where(SceneTake.scene_id == scene_id)
                ).all()
            }
            for finished in payload.takes:
                source = takes.get(finished.from_picture_id)
                if source is None:
                    raise HTTPException(
                        status_code=404,
                        detail="That picture is not one of this scene's takes.",
                    )
                picture = session.get(Picture, finished.picture_id)
                if picture is None or picture.deleted:
                    raise HTTPException(
                        status_code=404, detail="No picture with that id."
                    )
                if finished.picture_id in takes:
                    continue
                takes[finished.picture_id] = SceneTake(
                    scene_id=scene_id,
                    picture_id=finished.picture_id,
                    kind=source.kind,
                    from_picture_id=finished.from_picture_id,
                )
                session.add(takes[finished.picture_id])
            scene.updated_at = datetime.now(timezone.utc)
            session.add(scene)
            session.commit()
            session.refresh(scene)
            return _scene_body(session, scene)

        return studio_db.run_write(server.vault, update)

    @router.delete(
        "/studio/scenes/{scene_id}/takes/{picture_id}",
        summary="Take a picture out of a scene's takes",
        description="The picture stays in the library.",
        response_model=SceneResponse,
    )
    def remove_take(scene_id: int, picture_id: int):
        def update(session: Session):
            scene = _scene(session, scene_id)
            for take in session.exec(
                select(SceneTake).where(
                    SceneTake.scene_id == scene_id,
                    SceneTake.picture_id == picture_id,
                )
            ).all():
                session.delete(take)
            scene.updated_at = datetime.now(timezone.utc)
            session.add(scene)
            session.commit()
            return _scene_body(session, scene)

        return studio_db.run_write(server.vault, update)

    @router.put(
        "/studio/items/{set_id}",
        summary="Use a picture set in the Studio",
        description=(
            "Makes the set an outfit, a location or a prop: the sheet "
            "dialog's sets, or any set of pictures of one. An outfit is worn "
            "by its set's parent person. 404 for a set that is not there, 409 "
            "for a Workbench."
        ),
        response_model=ItemKindSet,
    )
    def put_item(set_id: int, payload: ItemKind):
        def update(session: Session):
            if session.get(PictureSet, set_id) is None:
                raise HTTPException(
                    status_code=404, detail="No picture set with that id."
                )
            row = session.get(StudioItem, set_id) or StudioItem(
                set_id=set_id, kind=payload.kind
            )
            if row.kind == WORKBENCH_KIND:
                # It would stop being the Workbench, and the next W would
                # quietly start another.
                raise HTTPException(status_code=409, detail="That set is a Workbench.")
            row.kind = payload.kind
            session.add(row)
            session.commit()
            return {"set_id": set_id, "kind": payload.kind}

        return studio_db.run_write(server.vault, update)

    @router.delete(
        "/studio/items/{set_id}",
        summary="Stop using a picture set in the Studio",
        description="The set and its pictures stay; scenes using it keep the id.",
        response_model=ItemRemoved,
    )
    def delete_item(set_id: int):
        def update(session: Session):
            row = session.get(StudioItem, set_id)
            if row is not None:
                session.delete(row)
                session.commit()
            return {"set_id": set_id, "removed": row is not None}

        return studio_db.run_write(server.vault, update)

    @router.put(
        "/studio/favourites",
        summary="Star or unstar a Studio item",
        description=f"`kind` is one of {', '.join(FAVOURITE_KINDS)}.",
        response_model=FavouriteSet,
    )
    def put_favourite(payload: FavouriteToggle):
        def update(session: Session):
            if payload.favourite:
                model = {"scene": Scene, "cast": Character}.get(
                    payload.kind, PictureSet
                )
                if session.get(model, payload.item_id) is None:
                    raise HTTPException(
                        status_code=404,
                        detail=f"No {payload.kind} {payload.item_id} to star.",
                    )
            row = session.get(StudioFavourite, (payload.kind, payload.item_id))
            if payload.favourite and row is None:
                session.add(StudioFavourite(kind=payload.kind, item_id=payload.item_id))
            elif not payload.favourite and row is not None:
                session.delete(row)
            session.commit()
            return {
                "kind": payload.kind,
                "item_id": payload.item_id,
                "favourite": payload.favourite,
            }

        return studio_db.run_write(server.vault, update)

    # ── The Workbench ───────────────────────────────────────────────────────
    # A picture set per project, and one of no project, marked as the
    # Workbench by a `studio_item` row of kind `workbench`: Media shows it as
    # a set, so the grid, the lightbox and every set action work on it.
    # `project_id` reads as the overview's does; any project (absent) is the
    # Workbench of no project, as an import with any project lands in none.

    def _bench_set(session: Session, scope, create: bool = False):
        project = scope if isinstance(scope, int) else None
        if project is not None and session.get(Project, project) is None:
            raise HTTPException(status_code=404, detail="No project with that id.")
        found = session.exec(
            select(PictureSet)
            .join(StudioItem, StudioItem.set_id == PictureSet.id)
            .where(
                StudioItem.kind == WORKBENCH_KIND,
                picture_set_in_project(project)
                if project is not None
                else picture_set_in_no_project(),
            )
            .order_by(PictureSet.id)
        ).first()
        if found is not None or not create:
            return found
        bench = PictureSet(
            name="Workbench",
            description="Pictures put aside to change (W).",
            set_icon="mdi-wrench-outline",
        )
        session.add(bench)
        session.flush()
        if project is not None:
            set_picture_set_projects(session, bench, [project])
        session.add(StudioItem(set_id=bench.id, kind=WORKBENCH_KIND))
        session.flush()
        return bench

    def _bench_picture_ids(session: Session, set_id: int) -> list[int]:
        return list(
            session.exec(
                select(PictureSetMember.picture_id)
                .join(Picture, Picture.id == PictureSetMember.picture_id)
                .where(
                    PictureSetMember.set_id == set_id,
                    Picture.deleted.is_(False),
                )
                .order_by(PictureSetMember.picture_id)
            ).all()
        )

    def _put_on_bench(session: Session, bench: PictureSet, picture_ids) -> list[int]:
        """Add the pictures not on the bench yet; answers those, in order."""
        there = set(_bench_picture_ids(session, bench.id))
        added = [pid for pid in dict.fromkeys(picture_ids) if pid not in there]
        for pid in added:
            session.add(PictureSetMember(set_id=bench.id, picture_id=pid))
        return added

    @router.get(
        "/studio/workbench",
        summary="A project's Workbench",
        description=(
            "Its set and the pictures on it. `project_id` is a project's id, "
            "or `none` or absent for the Workbench of no project. `set_id` is "
            "null until something is first put on it. A picture in the "
            "Scrapheap is left out."
        ),
        response_model=WorkbenchSet,
    )
    def get_workbench(project_id: Optional[str] = None):
        scope = _parse_scope(project_id)

        def fetch(session: Session):
            bench = _bench_set(session, scope)
            if bench is None:
                return {"set_id": None, "picture_ids": []}
            return {
                "set_id": bench.id,
                "picture_ids": _bench_picture_ids(session, bench.id),
            }

        return studio_db.run_read(server.vault, fetch)

    @router.post(
        "/studio/workbench",
        summary="Put pictures on a Workbench",
        description=(
            "Onto the project's Workbench set, made on first use. With no "
            "`picture_ids` it only makes the set. A picture already there "
            "stays as it is; `picture_ids` answers the ones added. 404 for a "
            "project or a picture that is not there, or is in the Scrapheap."
        ),
        response_model=WorkbenchSet,
    )
    def add_to_workbench(payload: WorkbenchPictures, project_id: Optional[str] = None):
        scope = _parse_scope(project_id)
        wanted = list(dict.fromkeys(payload.picture_ids))

        def update(session: Session):
            # A picture in the Scrapheap is as good as gone: the set never
            # lists it, so adding it would only bring it back on a restore.
            found = (
                set(
                    session.exec(
                        select(Picture.id).where(
                            Picture.id.in_(wanted), Picture.deleted.is_(False)
                        )
                    ).all()
                )
                if wanted
                else set()
            )
            missing = [pid for pid in wanted if pid not in found]
            if missing:
                raise HTTPException(
                    status_code=404, detail=f"No picture {missing[0]} to add."
                )
            bench = _bench_set(session, scope, create=True)
            enforce_set_not_locked(session, bench, "put pictures on a locked Workbench")
            added = _put_on_bench(session, bench, wanted)
            session.commit()
            return {"set_id": bench.id, "picture_ids": added}

        return studio_db.run_write(server.vault, update)

    @router.post(
        "/studio/workbench/remove",
        summary="Take pictures off a Workbench",
        description=(
            "Off the project's Workbench set. The pictures and what was made "
            "from them stay in the library; `picture_ids` answers the ones "
            "taken off."
        ),
        response_model=WorkbenchSet,
    )
    def remove_from_workbench(
        payload: WorkbenchPictures, project_id: Optional[str] = None
    ):
        scope = _parse_scope(project_id)

        def update(session: Session):
            bench = _bench_set(session, scope)
            if bench is None or not payload.picture_ids:
                return {"set_id": bench.id if bench else None, "picture_ids": []}
            enforce_set_not_locked(
                session, bench, "take pictures off a locked Workbench"
            )
            rows = session.exec(
                select(PictureSetMember).where(
                    PictureSetMember.set_id == bench.id,
                    PictureSetMember.picture_id.in_(payload.picture_ids),
                )
            ).all()
            for row in rows:
                session.delete(row)
            session.commit()
            return {
                "set_id": bench.id,
                "picture_ids": sorted(row.picture_id for row in rows),
            }

        return studio_db.run_write(server.vault, update)

    return router
