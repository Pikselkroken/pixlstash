"""File a scene's shoots as its takes when they end.

A shoot is a ComfyUI run, and the scene keeps its key (``Scene.runs``) while it
draws. What a run made is only known in memory
(``comfyui_service.run_outcome``), so its pictures are filed the moment it
ends: waiting for somebody to open the scene lost them to a restart.

``comfyui_service`` calls ``file_ended_run`` and hands it the outcome. This
module does not import it back.
"""

from datetime import datetime, timezone

from sqlmodel import Session, select

from pixlstash.db_models import Picture
from pixlstash.db_models.studio import Scene, SceneTake
from pixlstash.pixl_logging import get_logger
from pixlstash.services import studio_db

logger = get_logger(__name__)

# What a run that ended leaves the Studio to say; any other is still drawing.
ENDED = ("completed", "failed")


def file_run(session: Session, scene: Scene, run: dict, outcome: dict) -> dict:
    """File the pictures *run* made as *scene*'s takes; the caller commits.

    Returns how it ended, as ``{status, message, picture_count}``.
    """
    made = list(dict.fromkeys(outcome.get("picture_ids") or []))
    # A picture is one take, however many runs or reads reach it.
    filed = set(
        session.exec(
            select(SceneTake.picture_id).where(
                SceneTake.scene_id == scene.id, SceneTake.picture_id.in_(made)
            )
        ).all()
    )
    new = [
        pid
        for pid in made
        if pid not in filed and session.get(Picture, pid) is not None
    ]
    for pid in new:
        session.add(
            SceneTake(
                scene_id=scene.id,
                picture_id=pid,
                kind=run.get("kind") or "still",
                from_picture_id=run.get("from_picture_id"),
            )
        )
    return {
        "status": outcome["status"],
        "message": outcome.get("message"),
        "picture_count": len(new),
    }


def file_ended_run(vault, outcome: dict) -> None:
    """File a run that has just ended in the scene it was shot for, if any.

    The run stays in ``Scene.runs`` with its ending under ``ended``, for the
    next read of the scene to say. Most runs are no scene's: those cost one
    read and never wait for the database's writer.
    """
    keys = {outcome["run_id"], outcome["prompt_id"]} - {None}

    def ends_here(run: dict) -> bool:
        return run["key"] in keys and "ended" not in run

    def scenes_following(session: Session) -> list[int]:
        return [
            scene_id
            for scene_id, runs in session.exec(select(Scene.id, Scene.runs)).all()
            if any(ends_here(run) for run in runs or [])
        ]

    scene_ids = studio_db.run_read(vault, scenes_following)
    if not scene_ids:
        return

    def file(session: Session) -> None:
        for scene in session.exec(select(Scene).where(Scene.id.in_(scene_ids))).all():
            # A read of the scene may have filed the run since.
            scene.runs = [
                {**run, "ended": file_run(session, scene, run, outcome)}
                if ends_here(run)
                else run
                for run in scene.runs or []
            ]
            # New takes make it the scene shot last.
            scene.updated_at = datetime.now(timezone.utc)
            session.add(scene)
        session.commit()

    studio_db.run_write(vault, file)
    logger.info(
        "Filed run %s, which ended %s, in scenes %s",
        outcome["run_id"] or outcome["prompt_id"],
        outcome["status"],
        scene_ids,
    )
