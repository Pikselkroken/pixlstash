"""The runs that ended, kept for the Tasks tab's Finished group (#2050).

How a run ended is otherwise in memory only (``comfyui_service``'s outcomes),
so after a restart the Tasks tab could offer to save what a run changed and say
nothing of the run. Here every run PixlStash queues is a row from the moment it
is queued (:func:`queued`) until it is pruned, settled where every ending is
recorded (:func:`ended`, told by ``comfyui_service.record_run_outcome``).

ComfyUI and Comfy Cloud go on drawing while PixlStash is closed. So from the
moment one of them has the run, its row also holds what it takes to follow it
(:func:`followed`), and the next start takes up every run that had not ended
(:func:`follow_again`).

A **batch** is what one ``POST /workflows/run`` made of one workflow: its runs
share a ``batch_id``, the first run's id, and are one Finished row once every
one of them has ended. The batch a workflow's run set names (``RAN_BY``) is the
one that offers to save it.

How long a batch stays: the newest :data:`KEPT_BATCHES` of the last
:data:`KEPT_FOR`, and a batch a run set names until that set goes (dismissed,
saved, or the workflow run again, or the group cleared).

Table in ``hub/schema.py``: ``workflow_run_log``.
"""

from __future__ import annotations

import inspect
import json
import threading
from datetime import datetime, timedelta, timezone
from typing import Callable

from pixlstash.hub import workflow_versions
from pixlstash.hub.workflow_group_writes import RAN, RAN_BY, clear_changes
from pixlstash.pixl_logging import get_logger
from pixlstash.services import comfyui_service

logger = get_logger(__name__)

#: How many finished batches the group shows.
KEPT_BATCHES = 10
#: How long a finished batch is shown: a sitting's runs, not yesterday's.
KEPT_FOR = timedelta(hours=2)

# A run neither queued nor taken up again since this process started is
# followed by nobody: ComfyUI never had it, so it was lost with the restart.
_STARTED = datetime.now(timezone.utc).isoformat()

LOST_MESSAGE = (
    "PixlStash restarted before this run ended, so what it made is not known."
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def queued(
    hub,
    run_id: str,
    batch_id: str,
    workflow_id: str | None,
    label: str,
    library_uuid: str | None,
) -> None:
    """Note one run as queued, in *batch_id*, and prune what has gone stale."""
    with hub.transaction() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO workflow_run_log (run_id, batch_id, "
            "workflow_id, label, library_uuid, status, queued_at) "
            "VALUES (?, ?, ?, ?, ?, 'queued', ?)",
            (run_id, batch_id, workflow_id, label, library_uuid, _now()),
        )
        _prune(conn)


def followed(hub, run_id: str, follow: dict) -> None:
    """Note what it takes to follow a run that ComfyUI now has: *follow*, plain
    JSON values, the arguments :func:`follow_again` has after a restart."""
    with hub.transaction() as conn:
        conn.execute(
            "UPDATE workflow_run_log SET follow = ? WHERE run_id = ? "
            "AND ended_at IS NULL",
            (json.dumps(follow), run_id),
        )


def follow_again(server) -> None:
    """Go on following the runs an earlier process was following when it stopped.

    Called once as the server starts. A run that ComfyUI or Comfy Cloud has
    finished is imported at once, one it no longer has ends as failed, and each
    has its row in the Tasks tab meanwhile. None of them holds the GPU's lease,
    and a local one shows no percent.
    """
    try:
        rows = _take_up(server.hub)
    except Exception:
        logger.exception(
            "The run log could not be read, so no run from before the restart "
            "is followed."
        )
        return
    for run_id, text in rows:
        try:
            follow = json.loads(text)
            # No library this process opened is the opening the run started in.
            call = inspect.signature(comfyui_service._process_comfyui_outputs).bind(
                server, **follow, origin_generation=-1
            )
            comfyui_service.follow_run(
                follow["prompt_id"],
                follow["base_url"],
                label=follow.get("label"),
                workflow_id=follow.get("workflow_id"),
                library_uuid=follow.get("origin_library_uuid"),
                run_id=run_id,
                faces=len(follow.get("face_nodes") or []),
            )
        except Exception:
            logger.exception(
                "Run %s from before the restart cannot be followed: %s", run_id, text
            )
            comfyui_service.record_run_outcome(
                run_id, "failed", message=LOST_MESSAGE, run_id=run_id
            )
            continue
        logger.info(
            "Following run %s from before the restart (prompt %s at %s)",
            run_id,
            follow["prompt_id"],
            follow["base_url"],
        )
        threading.Thread(
            target=comfyui_service._process_comfyui_outputs,
            args=call.args,
            kwargs=call.kwargs,
            name=f"follow-{run_id}",
            daemon=True,
        ).start()


def _take_up(hub) -> list[tuple[str, str]]:
    """``(run id, follow)`` of each run an earlier process was following, oldest
    first, *follow* the JSON text :func:`followed` wrote.

    Each counts as going from now on, like a run queued in this process, so a
    second call answers none of them again.
    """
    with hub.transaction() as conn:
        rows = conn.execute(
            "SELECT run_id, follow FROM workflow_run_log WHERE follow IS NOT NULL "
            "AND queued_at < ? ORDER BY queued_at, run_id",
            (_STARTED,),
        ).fetchall()
        now = _now()
        conn.executemany(
            "UPDATE workflow_run_log SET queued_at = ? WHERE run_id = ?",
            [(now, run_id) for run_id, _follow in rows],
        )
    return [(run_id, follow) for run_id, follow in rows]


def ended(hub, outcome: dict) -> None:
    """Settle a run's row from how it ended: ``record_run_outcome``'s record
    (``run_id``, ``status``, ``message``, ``picture_ids``). A run nothing
    queued here (``POST /comfyui/run``'s) has no row, and nothing changes.
    A completed run stays completed: a failure recorded after it (a step
    past the import that raised) would read as a run that made nothing."""
    run_id = outcome.get("run_id")
    if not run_id:
        return
    with hub.transaction() as conn:
        conn.execute(
            "UPDATE workflow_run_log SET status = ?, message = ?, "
            "picture_ids = ?, ended_at = ?, follow = NULL WHERE run_id = ? "
            "AND status <> 'completed'",
            (
                outcome.get("status") or "failed",
                outcome.get("message"),
                json.dumps([int(i) for i in outcome.get("picture_ids") or []]),
                _now(),
                run_id,
            ),
        )


def made(hub, library_uuid: str | None) -> set[int]:
    """The pictures that the runs which ended made in *library_uuid*."""
    rows = hub.fetchall(
        "SELECT run_id, picture_ids FROM workflow_run_log WHERE library_uuid IS ?",
        (library_uuid,),
    )
    return {i for row in rows for i in _ids(row)}


def offered(hub) -> dict[str, str]:
    """``{batch id: workflow id}`` for every batch a workflow's run set names
    and that set still applies to: made on the workflow's current version, as
    ``routes/workflows._stored_changes`` reads it. The workflow id is the
    set's, which follows a workflow whose id moved."""
    found: dict[str, str] = {}
    for workflow_id, batch_id, base in _run_sets(hub.fetchall(_RUN_SETS, (RAN,))):
        if base == workflow_versions.current_version(hub, workflow_id):
            found[batch_id] = workflow_id
    return found


def finished(
    hub,
    library_uuid: str | None,
    existing: Callable[[list[int]], set[int]],
) -> list[dict]:
    """The batches of *library_uuid* whose every run has ended, newest first.

    Each is ``{id, workflow_id, label, ended_at, status, message, made,
    picture_ids, offer}``: *made* is how many pictures it imported,
    *picture_ids* those of them *existing* still finds, *status*
    ``completed`` when any run completed, else ``failed`` with the first
    failure's *message*, and *offer* whether this is the batch its workflow's
    run set was made with.
    """
    offers = offered(hub)
    cutoff = (datetime.now(timezone.utc) - KEPT_FOR).isoformat()
    batches: dict[str, list] = {}
    for row in hub.fetchall(
        "SELECT * FROM workflow_run_log WHERE library_uuid IS NULL "
        "OR library_uuid = ? ORDER BY queued_at, run_id",
        (library_uuid,),
    ):
        batches.setdefault(row["batch_id"], []).append(row)
    found = []
    for batch_id, rows in batches.items():
        lost = [r for r in rows if r["ended_at"] is None]
        if any(r["queued_at"] >= _STARTED for r in lost):
            continue  # still going
        ended_at = max((r["ended_at"] or r["queued_at"]) for r in rows)
        if batch_id not in offers and ended_at < cutoff:
            continue
        made = [i for r in rows for i in _ids(r)]
        completed = any(r["status"] == "completed" for r in rows)
        failure = next(
            (
                r["message"] or (LOST_MESSAGE if r["ended_at"] is None else None)
                for r in rows
                if r["status"] != "completed"
            ),
            None,
        )
        alive = existing(made) if made else set()
        found.append(
            {
                "id": batch_id,
                "workflow_id": offers.get(batch_id, rows[0]["workflow_id"]),
                "label": rows[0]["label"],
                "ended_at": ended_at,
                "status": "completed" if completed else "failed",
                "message": None if completed else failure,
                "made": len(made),
                "picture_ids": [i for i in made if i in alive],
                "offer": batch_id in offers,
            }
        )
    found.sort(key=lambda batch: batch["ended_at"], reverse=True)
    kept, shown = [], 0
    for batch in found:
        if batch["offer"] or shown < KEPT_BATCHES:
            kept.append(batch)
            shown += not batch["offer"]
    return kept


def forget(hub, batch_id: str, library_uuid: str | None) -> tuple[int, str | None]:
    """Drop one batch of *library_uuid*, and the run set made with it in the
    same step.

    Answers how many runs went and the workflow whose run set went with
    them, else ``None``. A set made on an older version of its workflow,
    which nothing offers any more, goes too: it was this batch's. A batch
    of another library is left alone, and so is its set.
    """
    with hub.transaction() as conn:
        return _forget(conn, batch_id, library_uuid)


def _forget(conn, batch_id: str, library_uuid: str | None) -> tuple[int, str | None]:
    """:func:`forget` inside the caller's transaction *conn*."""
    gone = conn.execute(
        "DELETE FROM workflow_run_log WHERE batch_id = ? AND "
        "(library_uuid IS NULL OR library_uuid = ?)",
        (batch_id, library_uuid),
    ).rowcount
    if not gone:
        return 0, None
    workflow_id = next(
        (
            wf
            for wf, named, _base in _run_sets(
                conn.execute(_RUN_SETS, (RAN,)).fetchall()
            )
            if named == batch_id
        ),
        None,
    )
    if workflow_id is not None:
        clear_changes(conn, workflow_id, RAN)
    return gone, workflow_id


def forget_finished(hub, library_uuid: str | None) -> tuple[int, list[str]]:
    """Clear the Finished group of *library_uuid*: every batch it lists, each
    with the run set made with it, as :func:`forget` does one, in one
    transaction. One past what it lists is already on its way out
    (:func:`_prune`). Answers how many batches went and the workflows whose
    run sets went with them."""
    listed = [b["id"] for b in finished(hub, library_uuid, lambda _ids: set())]
    cleared, workflow_ids = 0, []
    with hub.transaction() as conn:
        for batch_id in listed:
            gone, workflow_id = _forget(conn, batch_id, library_uuid)
            cleared += bool(gone)
            if workflow_id is not None:
                workflow_ids.append(workflow_id)
    return cleared, workflow_ids


def _ids(row) -> list[int]:
    try:
        ids = json.loads(row["picture_ids"] or "[]")
    except ValueError as exc:
        logger.warning(
            "Run %s: its picture ids will not read, so it shows none: %s",
            row["run_id"],
            exc,
        )
        return []
    return [i for i in ids if isinstance(i, int)]


_RUN_SETS = (
    "SELECT workflow_id, changes, base_version FROM workflow_change WHERE kind = ?"
)


def _run_sets(rows) -> list[tuple[str, str, int | None]]:
    """``(workflow id, batch id, base version)`` of every run set naming a
    batch, out of the rows of :data:`_RUN_SETS`."""
    found = []
    for row in rows:
        try:
            batch_id = json.loads(row[1]).get(RAN_BY)
        except (ValueError, AttributeError) as exc:
            logger.warning(
                "Workflow %s: its run set will not read, so no run offers it: %s",
                row[0],
                exc,
            )
            continue
        if isinstance(batch_id, str) and batch_id:
            found.append((row[0], batch_id, row[2]))
    return found


def _prune(conn) -> None:
    """Drop the batches no longer shown: past the newest :data:`KEPT_BATCHES`,
    or older than :data:`KEPT_FOR`, unless a run set names it. A batch with a
    run still going in this process is never dropped, however long it has
    run: its ending would find no row. One whose run was lost with a restart
    never ends, so it ages out like any other."""
    keep = {
        batch_id
        for _wf, batch_id, _base in _run_sets(
            conn.execute(_RUN_SETS, (RAN,)).fetchall()
        )
    }
    cutoff = (datetime.now(timezone.utc) - KEPT_FOR).isoformat()
    rows = conn.execute(
        "SELECT batch_id, MAX(COALESCE(ended_at, queued_at)) AS at, "
        "SUM(ended_at IS NULL AND queued_at >= ?) AS going "
        "FROM workflow_run_log GROUP BY batch_id ORDER BY at DESC",
        (_STARTED,),
    ).fetchall()
    shown = 0
    gone = []
    for batch_id, at, going in rows:
        if batch_id in keep or going:
            continue
        if at >= cutoff and shown < KEPT_BATCHES:
            shown += 1
            continue
        gone.append((batch_id,))
    conn.executemany("DELETE FROM workflow_run_log WHERE batch_id = ?", gone)
