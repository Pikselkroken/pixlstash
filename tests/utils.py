import contextlib
import functools
import json
import os
import sqlite3
import stat
import struct
import subprocess
import sys
import threading
import time
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO

import cv2
import numpy as np
from fastapi.testclient import TestClient
from PIL import ExifTags, Image
from sqlalchemy import event, func, update
from sqlmodel import delete, select, text

from pixlstash.db_models import User, UserToken
from pixlstash.db_models.character import Character
from pixlstash.db_models.face import Face
from pixlstash.db_models.picture import Picture
from pixlstash.db_models.picture_likeness import PictureLikeness, PictureLikenessQueue
from pixlstash.db_models.picture_set import PictureSet
from pixlstash.db_models.project import Project
from pixlstash.skin_detail import geometry as G
from pixlstash.skin_detail import skin_map as SM
from pixlstash.skin_detail.apply import FaceLandmarks
from pixlstash.tasks import TaskType

API_PREFIX = "/api/v1"

# A folder name with the characters a SQLite URI or SQLAlchemy URL reserves,
# plus the space and ``%`` that percent-encoding and Alembic's ConfigParser
# then have to survive (#2210). Windows forbids ``?`` in a file name
# (WinError 123), so there it is left out and ``#`` and ``%`` still run.
URI_HOSTILE_FOLDER = "odd #1%" if sys.platform == "win32" else "odd #1?%"

_DEFAULT_TIMEOUT_S = 180


def wipe_tables(session, models):
    """Delete every row of ``models`` with FK enforcement off, then restore it.

    Pass this straight to ``db.run_task``, which supplies the session::

        server.vault.db.run_task(wipe_tables, [Snapshot, Tag, Picture])

    ``PRAGMA foreign_keys`` is a no-op while a transaction is pending, so the
    restoring ``ON`` must come *after* the commit. Issued before it (the shape
    every ``clean_db`` fixture used to have) it is silently ignored and the
    connection goes back to the pool with foreign keys off, for whichever test
    picks it up next - see issue #712. The restore runs in a ``finally`` so a
    delete that raises mid-wipe cannot leak enforcement off either, and it
    raises rather than asserts because the whole point of the check is that a
    no-opped pragma is silent (``python -O`` would drop an ``assert``).

    Args:
        session: SQLModel Session, as handed to ``db.run_task``.
        models: Table models to delete. FKs are off for the deletes, so the
            order is for readability only.

    Raises:
        RuntimeError: If foreign key enforcement is still off afterwards.
    """
    try:
        session.exec(text("PRAGMA foreign_keys = OFF"))
        for model in models:
            session.exec(delete(model))
        session.commit()
    finally:
        # The pragma needs no transaction pending: the commit above ends it on
        # the happy path, this rollback ends a half-done wipe on the unhappy
        # one (and is a no-op after a successful commit).
        session.rollback()
        session.exec(text("PRAGMA foreign_keys = ON"))
        if session.exec(text("PRAGMA foreign_keys")).one()[0] != 1:
            raise RuntimeError(
                "PRAGMA foreign_keys = ON no-opped; this connection would "
                "return to the pool with foreign key enforcement off"
            )


def delete_characters(session, character_ids=None):
    """Remove characters, nulling the faces that reference them first.

    ``face.character_id`` is a plain FK with no ``ON DELETE`` action, so
    deleting the character row on its own raises ``IntegrityError``; it only
    ever worked in tests while FK enforcement was leaking off (#712). The live
    route nulls those faces for the same reason
    (``routes/characters.py::clear_character_and_nullify_faces``).
    ``CharacterProjectMember`` rows cascade on their own.

    This is only the FK-relevant part of ``DELETE /characters/{id}`` - it does
    not delete the character's reference picture set, which the route also
    does. Callers that need the full route semantics should call the route.

    Args:
        session: SQLModel Session, as handed to ``db.run_task``.
        character_ids: Ids to delete, or ``None`` for every character.
    """
    faces = update(Face).values(character_id=None)
    characters = delete(Character)
    if character_ids is not None:
        faces = faces.where(Face.character_id.in_(character_ids))
        characters = characters.where(Character.id.in_(character_ids))
    session.exec(faces)
    session.exec(characters)
    session.commit()


def delete_projects(session, project_ids):
    """Remove projects, nulling the ``project_id`` pointers that reference them.

    Pictures, picture sets and characters carry a plain ``project_id`` FK, so
    it has to be nulled before the project row can go; only the membership
    tables cascade. See :func:`delete_characters` and #712.

    This is only the FK-relevant part of ``DELETE /projects/{id}``. The route
    additionally re-derives each entity's primary ``project_id`` from the
    memberships that survive, since an entity may belong to several projects
    (#125); this helper nulls unconditionally, which is the same thing only
    when every project the entity belongs to is being deleted. That holds for
    its callers here, which delete the entity's sole project.
    """
    for model in (Picture, PictureSet, Character):
        session.exec(
            update(model)
            .where(model.project_id.in_(project_ids))
            .values(project_id=None)
        )
    session.exec(delete(Project).where(Project.id.in_(project_ids)))
    session.commit()


def poll_until_zero(
    server, count_fn, label, timeout_s=_DEFAULT_TIMEOUT_S, interval=0.5
):
    """Poll a DB count function until it returns 0, then return.

    Args:
        server: Server instance (provides server.vault.db).
        count_fn: Callable accepting a SQLModel Session that returns an int.
        label: Human-readable description used in the timeout error message.
        timeout_s: Maximum seconds to wait before raising AssertionError.
        interval: Seconds between polls.

    Raises:
        AssertionError: If the count does not reach 0 within timeout_s.
    """
    start = time.time()
    remaining = None
    while time.time() - start < timeout_s:
        remaining = server.vault.db.run_immediate_read_task(count_fn)
        if remaining == 0:
            return
        time.sleep(interval)
    raise AssertionError(
        f"Timed out after {timeout_s}s waiting for {label}: {remaining} still pending"
    )


def wait_for_import_task(client, task_id, timeout_s=30, poll_interval=0.1):
    """Poll ``GET /pictures/import/status`` until the task settles.

    **30s, not 10s, and the number follows from what is actually being waited
    on.** The import runs on a detached executor thread, but the write inside it
    goes through ``vault.db.run_task``, which queues onto the *single* DB worker.
    So this bounds "the DB queue drained far enough to run my write", not "the
    import worked - and in a test that imports twenty-one pictures in a loop,
    each iteration queues behind the tagging and embedding writes of the ones
    before it. At 10s that was a wall-clock race the loaded Windows shards lost
    (`test_server.py::test_semantic_search`, run 31481874866): a timeout there
    said nothing about the import and everything about how busy the queue was.
    30s matches ``wait_for_faces``, which waits on the same kind of queued work.

    A genuinely hung import now takes 30s to report instead of 10s, which is why
    the message below carries the last status and the elapsed time: a hang and a
    slow queue must not read the same.
    """
    start = time.time()
    status = None
    payload = None
    while time.time() - start < timeout_s:
        status_resp = client.get(
            f"{API_PREFIX}/pictures/import/status", params={"task_id": task_id}
        )
        assert status_resp.status_code == 200, f"Error: {status_resp.text}"
        payload = status_resp.json()
        status = payload.get("status")
        if status in {"completed", "failed"}:
            return payload
        time.sleep(poll_interval)
    raise AssertionError(
        f"Import task did not complete in {timeout_s}s "
        f"(waited {time.time() - start:.1f}s, last status {status!r}, "
        f"processed {(payload or {}).get('processed')!r} of "
        f"{(payload or {}).get('total')!r})"
    )


def upload_pictures_and_wait(
    client,
    files,
    timeout_s=30,
    poll_interval=0.1,
    form_data=None,
):
    """Upload and wait for the import to settle.

    The default tracks :func:`wait_for_import_task`'s deliberately - this is the
    wrapper almost every caller actually uses (including the loop in
    `test_semantic_search` that flaked), so leaving it at 10 would have kept the
    old bound in place everywhere while looking fixed.
    """
    kwargs = {"files": files}
    if form_data:
        kwargs["data"] = form_data
    resp = client.post(f"{API_PREFIX}/pictures/import", **kwargs)
    assert resp.status_code == 200, f"Error: {resp.text}"
    task_id = resp.json().get("task_id")
    assert task_id, "Missing task_id in import response"
    return wait_for_import_task(client, task_id, timeout_s, poll_interval)


def wait_for_faces(client, picture_id, timeout_s=30, poll_interval=0.5):
    """Poll GET /pictures/{picture_id}/faces until at least one face appears or timeout.

    Returns the list of faces (may be empty if no faces were detected in time).
    Face extraction is now asynchronous so callers must poll rather than relying
    on the import task completion.
    """
    start = time.time()
    while time.time() - start < timeout_s:
        resp = client.get(f"{API_PREFIX}/pictures/{picture_id}/faces")
        assert resp.status_code == 200, (
            f"Error fetching faces for {picture_id}: {resp.text}"
        )
        faces = resp.json().get("faces", [])
        if faces:
            return faces
        time.sleep(poll_interval)
    # Return whatever is there (possibly empty) after timeout - callers decide whether to skip
    resp = client.get(f"{API_PREFIX}/pictures/{picture_id}/faces")
    assert resp.status_code == 200
    return resp.json().get("faces", [])


def wait_likeness_settled(server, timeout_s=_DEFAULT_TIMEOUT_S):
    """Block until the background likeness pipeline has fully processed every
    uploaded picture, so a manually-seeded ``PictureLikeness`` fixture will not
    be clobbered underneath the assertions that read it.

    ``timeout_s`` is generous (CPU embeddings + likeness recompute for the
    uploaded fixtures can take well over 30s on a loaded CI runner); the poll
    returns as soon as the pipeline is quiescent, so a large cap costs nothing
    on a fast machine and only avoids a spurious timeout under contention.

    Uploading real pictures runs two background stages that mutate the
    ``picturelikeness`` table: the likeness-parameter pass calls
    ``LikenessParameterUtils.reset_likeness_for_pictures`` (which DELETEs every
    pair touching a picture and re-queues it), then ``LikenessTask`` recomputes
    real pairs. Both race with a seeded fixture. Waiting on the parameter stage
    alone is not enough: ``count_pending_parameters`` reads 0 in the gaps
    between per-picture embedding batches, and ``MissingLikenessFinder`` then
    seeds the queue and writes real pairs for the pictures that *are* ready -
    which collides with the fixture's own INSERT on the
    ``(picture_id_a, picture_id_b)`` unique constraint.

    Once every picture is fully processed (embedding + likeness_parameters +
    perceptual_hash all set), the queue is drained, no ``LikenessTask`` is
    running, and the pair table is stable across two polls, the pipeline is
    quiescent: a subsequent atomic reseed (see ``seed_likeness_stable``) then
    stays put because the finder has no further work (queue empty + pairs
    present). The running check is needed because ``LikenessTask`` deletes its
    queue rows in one transaction and writes their pairs in a later one, which
    it awaits before it ends; between the two, the queue reads empty and the
    pair count holds still for as long as the compute takes.
    """

    def _snapshot(session):
        total = int(session.exec(select(func.count()).select_from(Picture)).one())
        ready = int(
            session.exec(
                select(func.count())
                .select_from(Picture)
                .where(
                    Picture.image_embedding.is_not(None),
                    Picture.likeness_parameters.is_not(None),
                    Picture.perceptual_hash.is_not(None),
                )
            ).one()
        )
        queued = int(
            session.exec(select(func.count()).select_from(PictureLikenessQueue)).one()
        )
        pairs = int(
            session.exec(select(func.count()).select_from(PictureLikeness)).one()
        )
        return total, ready, queued, pairs

    start = time.time()
    prev_pairs = None
    while time.time() - start < timeout_s:
        # Read before the snapshot: a task that ends after it has written pairs
        # the snapshot did not count.
        computing = server.vault._task_runner.get_active_tasks_of_type("LikenessTask")
        total, ready, queued, pairs = server.vault.db.run_immediate_read_task(_snapshot)
        if (
            total > 0
            and ready == total
            and queued == 0
            and not computing
            and pairs == prev_pairs
        ):
            return
        prev_pairs = pairs
        time.sleep(0.25)
    raise AssertionError("likeness pipeline did not settle in time")


def seed_likeness_stable(server, seed_fn):
    """Wait for the likeness pipeline to quiesce, then seed with a clean
    ``picturelikeness`` slate in one atomic transaction.

    Deletes any pipeline-computed pairs and drains the queue *inside* the seed
    transaction so no observer ever sees an empty-table/empty-queue state (which
    would re-trigger ``LikenessUtils.seed_queue``). Wiping first also means the
    fixture's own INSERTs cannot collide with a real pair the pipeline already
    computed for the same picture ids. After commit the queue is empty and the
    seeded pairs are present, so ``MissingLikenessFinder`` has no further work
    and the fixture stays authoritative. Returns whatever ``seed_fn`` returns.
    """
    wait_likeness_settled(server)

    def _wrapped(session):
        session.exec(delete(PictureLikeness))
        session.exec(delete(PictureLikenessQueue))
        return seed_fn(session)

    return server.vault.db.run_task(_wrapped)


def quiesce_background_work(server, timeout_s=60.0):
    """Take every work finder out of the planner and let the pipeline settle.

    A shared server is warm, so its sweeps land inside the tests and rewrite
    the rows the fixtures hand-place (``MissingComfyUIExtractionFinder``
    re-reads nonexistent files and blanks the ``comfyui_*`` / workflow hash
    columns, ``TagTask`` deletes ``Tag`` rows before writing its own,
    ``FaceExtractionTask`` adds ``Face`` rows, the dedup sweep stacks
    pictures). Every finder goes, not a curated subset: callers need no
    derived data.

    The planner thread and the task runner keep running, so a route that wakes
    the planner or submits work directly is unaffected. ``detach_finders``
    edits the planner's finder structures under its own lock. Work already
    queued is cancelled and work already running is waited out, since it would
    otherwise write into the first test's freshly seeded library. Waiting the
    pipeline out per test instead measured slower than per-test servers
    (PR #814), which is why it is switched off once per module.

    Args:
        server: The shared ``Server``.
        timeout_s: How long to wait for running tasks to finish.

    Returns:
        The names of the finders removed, so a per-test fixture can re-check
        that they are still gone.

    Raises:
        AssertionError: If running tasks do not finish within ``timeout_s``.
    """
    task_types = list(server.vault._planner_work_finders)
    for task_type in task_types:
        server.vault._planner_work_finders.pop(task_type)
    removed = server.vault._work_planner.detach_finders(task_types)

    runner = server.vault._task_runner
    runner.cancel_pending_tasks()
    deadline = time.monotonic() + timeout_s
    active = []
    while time.monotonic() < deadline:
        with runner._active_task_lock:
            active = list(runner._active_tasks.values())
        if not active:
            return removed
        time.sleep(0.05)
    raise AssertionError(
        f"background work did not settle within {timeout_s:.0f}s; "
        f"still running: {active}"
    )


def keep_hand_set_smart_scores(server):
    """Switch off the background writes that clear a smart score.

    A new picture gets its faces, quality metrics, text score and embedding from
    background tasks. The scorer reads them all, so each clears a stored smart
    score when it arrives. A score that a test sets by hand was made without them
    and would be cleared too, at a moment the test does not control. Call this
    before the first upload: a task that is already queued still runs.

    The face finder stays registered but finds no engine, because the import
    route refuses a picture without it.
    """
    server.vault._planner_work_finders[TaskType.FACE_EXTRACTION]._engine_getter = (
        lambda: None
    )
    server.vault._work_planner.detach_finders(
        [TaskType.QUALITY, TaskType.TEXT_SCORE, TaskType.IMAGE_EMBEDDING]
    )


def let_next_insert_reuse_id(server, model, row_id: int) -> None:
    """Make the next insert into *model*'s table take *row_id* once it is free.

    Vault tables are AUTOINCREMENT (#2909), so SQLite no longer hands a
    deleted row's id to the next insert; a library whose ``sqlite_sequence``
    was rebuilt or cleared still does. Rewinding the sequence puts a test in
    that state: the next id is ``max(seq, max(id)) + 1``.
    """

    def _rewind(session):
        session.execute(
            text("UPDATE sqlite_sequence SET seq = :seq WHERE name = :table"),
            {"seq": row_id - 1, "table": model.__tablename__},
        )
        session.commit()

    server.vault.db.run_task(_rewind)


@contextlib.contextmanager
def sqlite_variable_limit(server, limit: int = 999):
    """Pin every vault connection's bound-variable limit to *limit* (999 is
    SQLite's default before 3.32), so a thousand ids are past it."""
    engine = server.vault.db._engine

    def _set_limit(dbapi_conn, _record):
        dbapi_conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, limit)

    event.listen(engine, "connect", _set_limit)
    engine.dispose()
    try:
        yield
    finally:
        event.remove(engine, "connect", _set_limit)
        engine.dispose()


_SHARE_TARGET_MODELS = {
    "picture_set": PictureSet,
    "character": Character,
    "project": Project,
    "picture": Picture,
}


def ensure_share_target(server, resource_type: str, resource_id: int) -> None:
    """Give a share link the object it names, when the test has none.

    A link is only minted for an object the active library holds
    (``AuthService.create_token`` answers 404 otherwise). A test that needs a
    scoped token and nothing behind it gets a stand-in row at that id.
    """
    model = _SHARE_TARGET_MODELS[resource_type]

    def _ensure(session):
        if session.get(model, resource_id) is not None:
            return
        fields = (
            {"file_path": f"share-target-{resource_id}.png"}
            if model is Picture
            else {"name": f"share target {resource_type} {resource_id}"}
        )
        session.add(model(id=resource_id, **fields))
        session.commit()

    server.vault.db.run_task(_ensure)


def mint_read_token(owner_client, description: str, **restriction) -> str:
    """Mint a READ token as the owner and return its secret value.

    ``restriction`` is passed through to the token body, e.g.
    ``resource_type="character", resource_id=...`` for a scoped share token.
    """
    r = owner_client.post(
        f"{API_PREFIX}/users/me/token",
        json={"description": description, "scope": "READ", **restriction},
    )
    assert r.status_code == 200, r.text
    return r.json()["token"]


def bearer_client(server, token: str) -> TestClient:
    """A ``TestClient`` with no owner cookie that authenticates by ``token``."""
    client = TestClient(server.api)
    client.headers.update({"Authorization": f"Bearer {token}"})
    return client


def backdate_token_expiry(server, token_id: int, expires_at) -> None:
    """Move a token's ``expires_at`` to *expires_at*, past or not.

    ``POST /users/me/token`` refuses an expiry in the past, so a test that
    needs an expired token mints a valid one and moves its expiry here. The
    token cache is flushed, as the API's own token changes do.
    """

    def _set(session):
        result = session.exec(
            update(UserToken)
            .where(UserToken.id == token_id)
            .values(expires_at=expires_at)
        )
        session.commit()
        return result.rowcount

    rowcount = server.hub_engine.run_task(_set)
    assert rowcount == 1, f"no token row {token_id} to back-date"
    server.auth._flush_token_cache()


def reset_owner_auth(server):
    """Put auth back to first start-up: no password, no users, no tokens.

    For a module-scoped server shared by tests that each claim the owner
    afresh, so it stands in for the per-test ``with Server(...)`` that gave
    every test a fresh database.
    """

    def _wipe(session):
        session.exec(delete(UserToken))
        session.exec(delete(User))
        session.commit()

    server.hub_engine.run_task(_wipe)

    # Reset in-memory auth caches that mirror the on-disk state.
    server.auth.password_hash = None
    server.auth.username = None
    server.auth.user = None
    # _clear_all_sessions also drops the session->token maps, which a bare
    # active_session_ids = {} would leave behind.
    server.auth._clear_all_sessions()
    # Go through the flush helper so the revocation epoch is bumped too - a
    # bare _token_cache.clear() skips it (see AuthService._flush_token_cache).
    server.auth._flush_token_cache()
    # Login lockouts are per source address, so a test that exercises rejected
    # logins would otherwise lock out the tests that follow it.
    server.auth.reset_login_failures()

    # Re-create the User row so the rest of the server behaves as on first
    # startup (no password set yet).
    server.auth.ensure_user()


def fake_ort(providers):
    """A stand-in ``onnxruntime`` module offering ``providers``."""
    return types.SimpleNamespace(get_available_providers=lambda: list(providers))


def closure_vars(fn):
    """Map each free variable of the closure *fn* to its current value."""
    return dict(zip(fn.__code__.co_freevars, (c.cell_contents for c in fn.__closure__)))


@contextlib.contextmanager
def named_pipe(path):
    """A named pipe at *path* for the block; yields the reads it had to free.

    Opening a named pipe to read waits for a writer. A thread plays the writer
    for any reader that does, so code that reads the pipe ends instead of
    hanging the test, and the yielded list records that it read it.
    """
    os.mkfifo(path)
    freed = []
    done = threading.Event()

    def free_readers():
        while not done.wait(0.1):
            try:
                # ENXIO while nobody has the pipe open to read.
                fd = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
            except OSError:
                continue
            # A file the code under test put in the pipe's place opens at once
            # and is no read of the pipe.
            if stat.S_ISFIFO(os.fstat(fd).st_mode):
                freed.append(path)
            os.close(fd)

    thread = threading.Thread(target=free_readers, daemon=True)
    thread.start()
    try:
        yield freed
    finally:
        done.set()
        thread.join()
        # A server's background tasks walk the same folder and would wait on a
        # pipe left behind. Opening it both ways never waits and frees a reader
        # caught opening it; then the name goes. A file that replaced the pipe
        # is the code under test's result and stays.
        if stat.S_ISFIFO(os.lstat(path).st_mode):
            fd = os.open(path, os.O_RDWR)
            os.unlink(path)
            os.close(fd)


def exif_that_does_not_write_back(orientation: int | float) -> bytes:
    """An EXIF block Pillow parses but cannot write back: beside *orientation*
    its ResolutionUnit, a SHORT tag, holds the text ``"x"``. A float
    orientation is stored as a FLOAT, which Pillow reads back as one."""
    if isinstance(orientation, float):
        entry = struct.pack(">HHIf", 0x0112, 11, 1, orientation)
    else:
        entry = struct.pack(">HHIHH", 0x0112, 3, 1, orientation, 0)
    return (
        b"Exif\x00\x00MM\x00*\x00\x00\x00\x08"
        + struct.pack(">H", 2)
        + entry
        + struct.pack(">HHI4s", 0x0128, 2, 2, b"x")
        + struct.pack(">I", 0)
    )


def two_image_jpeg() -> bytes:
    """A phone portrait: a JPEG with GPS that holds a second image after the
    photo. Pillow names this layout "MPO"."""
    exif = Image.Exif()
    exif[ExifTags.Base.Orientation] = 6
    exif.get_ifd(ExifTags.IFD.GPSInfo).update(
        {
            ExifTags.GPS.GPSLatitudeRef: "N",
            ExifTags.GPS.GPSLatitude: (59.0, 54.0, 0.0),
            ExifTags.GPS.GPSLongitudeRef: "E",
            ExifTags.GPS.GPSLongitude: (10.0, 45.0, 0.0),
        }
    )
    buf = BytesIO()
    Image.new("RGB", (64, 48), (200, 80, 40)).save(
        buf,
        format="MPO",
        save_all=True,
        append_images=[Image.new("RGB", (32, 24), (90, 90, 90))],
        exif=exif.tobytes(),
    )
    return buf.getvalue()


@functools.cache
def random_png(index: int) -> bytes:
    """A 1024x1024 PNG of random pixels, the same bytes for *index* within a run.

    Built on first use, so a module that needs two pictures builds two.
    """
    pixels = np.random.randint(0, 256, (1024, 1024, 3), dtype=np.uint8)
    buf = BytesIO()
    Image.fromarray(pixels).save(buf, format="PNG")
    return buf.getvalue()


# The skin-detail tests' synthetic face: the canonical face posed at a known
# turn, so its landmarks are exact.
SYNTHETIC_FACE_SIZE = 420
SYNTHETIC_FACE_YAW_DEG = 20.0
_SYNTHETIC_FACE_SCALE = 22.0  # px per cm of the canonical face


def posed_face_points(points, yaw_deg=SYNTHETIC_FACE_YAW_DEG):
    a = np.radians(yaw_deg)
    ry = np.array([[np.cos(a), 0, np.sin(a)], [0, 1, 0], [-np.sin(a), 0, np.cos(a)]])
    flip = np.diag([1.0, -1.0, -1.0])  # canonical y up, z out -> picture y down, z away
    centre = [SYNTHETIC_FACE_SIZE / 2, SYNTHETIC_FACE_SIZE / 2 - 10, 0]
    return (_SYNTHETIC_FACE_SCALE * (flip @ ry @ points.T)).T + centre


def synthetic_face_landmarks(yaw_deg=SYNTHETIC_FACE_YAW_DEG):
    lm68 = posed_face_points(G.A68, yaw_deg)
    lm106 = np.zeros((106, 2))
    lm106[G.NOSE106] = posed_face_points(G.N106, yaw_deg)[:, :2]
    return FaceLandmarks(lm68=lm68, lm106=lm106, ref="synthetic")


def synthetic_face_picture(face):
    """Flat skin lit from the left, with dark eyes, brows and lips so the face has edges to measure."""
    rng = np.random.default_rng(7)
    img = np.empty((SYNTHETIC_FACE_SIZE, SYNTHETIC_FACE_SIZE, 3), np.float32)
    img[:] = (150, 172, 214)  # BGR skin
    img *= np.linspace(1.08, 0.92, SYNTHETIC_FACE_SIZE)[None, :, None]
    for loop in SM.LOOPS.values():
        cv2.fillPoly(img, [np.round(face.pts[loop]).astype(np.int32)], (60, 60, 90))
    img += rng.normal(0, 1.5, img.shape)
    return np.clip(cv2.GaussianBlur(img, (0, 0), 0.8), 0, 255).astype(np.uint8)


def seeded_freckle_maps():
    """A seeded freckle map: brown spots on the map's skin, grown to the padded canvas unchanged."""
    rng = np.random.default_rng(11)
    lab = np.zeros((G.MAP, G.MAP, 3), np.float32)
    ys, xs = np.where(SM.skin_mask() > 0.9)
    for i in rng.choice(len(xs), 400, replace=False):
        spot = np.zeros((G.MAP, G.MAP), np.float32)
        cv2.circle(spot, (int(xs[i]), int(ys[i])), int(rng.integers(3, 7)), 1.0, -1)
        spot = cv2.GaussianBlur(spot, (0, 0), 1.5)
        lab += spot[..., None] * np.array([-rng.uniform(3, 7), 1.0, 2.0], np.float32)
    ext = np.zeros((G.EXT_N, G.EXT_N, 3), np.float32)
    ext[G.PAD : G.PAD + G.MAP, G.PAD : G.PAD + G.MAP] = lab
    return lab, ext


@contextlib.contextmanager
def serve_bytes(
    body,
    content_type="application/octet-stream",
    gate=None,
    length=None,
    encoding=None,
    asked=None,
    status=200,
    headers=None,
):
    """Serve *body* at a loopback URL; *gate*, when set, holds the second half.

    *length* is the Content-Length claimed, the body's own unless given;
    ``-1`` sends none. *encoding* is a Content-Encoding to claim, and *asked*,
    a list, collects each request's headers. *status* and *headers* are the
    answer's status and any further headers.
    """

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if asked is not None:
                asked.append(dict(self.headers))
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            if encoding:
                self.send_header("Content-Encoding", encoding)
            if length != -1:
                self.send_header(
                    "Content-Length", str(len(body) if length is None else length)
                )
            self.end_headers()
            half = len(body) // 2
            self.wfile.write(body[:half])
            self.wfile.flush()
            if gate is not None:
                gate.wait(10)
            try:
                self.wfile.write(body[half:])
            except OSError as exc:
                # The client hung up on a cancel: expected here.
                print(f"serve_bytes: client went away ({exc})")

        def log_message(self, *args):
            return

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_port}/model.safetensors"
    finally:
        httpd.shutdown()
        httpd.server_close()


def tensor_entry(shape):
    """A safetensors header entry for an F16 tensor of *shape*, with no data."""
    return {"dtype": "F16", "shape": list(shape), "data_offsets": [0, 0]}


def write_safetensors(path, tensors, metadata=None, payload=b""):
    """Write a safetensors file whose tensor data is *payload*, none by default."""
    header = dict(tensors)
    if metadata is not None:
        header["__metadata__"] = metadata
    blob = json.dumps(header).encode("utf-8")
    path.write_bytes(struct.pack("<Q", len(blob)) + blob + payload)
    return str(path)


def write_adapter(path, *, name=None, base_model=None, triggers=None, pad=0):
    """A file with LoRA tensor markers, so it is *proven* to be an adapter."""
    tensors = {
        f"blocks.{i}.lora_A.weight": tensor_entry([8, 16]) for i in range(2 + pad)
    }
    tensors["blocks.0.lora_B.weight"] = tensor_entry([16, 8])
    metadata = {"format": "pt"}
    if name:
        metadata["ss_output_name"] = name
    if base_model:
        metadata["ss_base_model_version"] = base_model
    if triggers:
        metadata["ss_tag_frequency"] = json.dumps({"1_set": {t: 1 for t in triggers}})
    return write_safetensors(path, tensors, metadata)


def write_checkpoint(path):
    """Marker-free and far over the checkpoint parameter threshold."""
    return write_safetensors(path, {"model.weight": tensor_entry([40000, 40000])})


def write_complete_adapter(path):
    """A LoRA whose header states 16 bytes of tensor data, and has them."""
    tensors = {
        "blocks.0.lora_A.weight": {
            "dtype": "F16",
            "shape": [2, 2],
            "data_offsets": [0, 8],
        },
        "blocks.0.lora_B.weight": {
            "dtype": "F16",
            "shape": [2, 2],
            "data_offsets": [8, 16],
        },
    }
    return write_safetensors(path, tensors, payload=b"\x00" * 16)


def insert_model_folder(hub, path, kind, is_default=0):
    """Insert *path* into *hub* as a model folder of *kind*; returns its id."""
    with hub.transaction() as conn:
        cursor = conn.execute(
            "INSERT INTO model_folder (path, kind, movable, is_default, created_at) "
            "VALUES (?, ?, 'per_item', ?, '2026-10-14T00:00:00+00:00')",
            (str(path), kind, is_default),
        )
        return int(cursor.lastrowid)


def queued(hub, model_id, path):
    """The batch entry the checkpoint hash finder hands out for *model_id* at *path*."""
    row = hub.fetchone(
        "SELECT m.file_size, mf.file_mtime FROM model m "
        "JOIN model_file mf ON mf.model_id = m.id WHERE m.id = ?",
        (model_id,),
    )
    return (model_id, str(path), row["file_size"], row["file_mtime"])


@contextlib.contextmanager
def authz_enforcing(server):
    """Turn the authorization gate on for the block, and back as it was after."""
    prev = server.authz._enforcing
    server.authz._enforcing = True
    try:
        yield
    finally:
        server.authz._enforcing = prev


@contextlib.contextmanager
def remote_host_ops(server, enabled):
    """Toggle the live ``allow_remote_host_ops`` flag (the property reads the
    config dict live, so mutating it is enough)."""
    cfg = server.auth._server_config
    prev = cfg.get("allow_remote_host_ops")
    cfg["allow_remote_host_ops"] = enabled
    try:
        yield
    finally:
        if prev is None:
            cfg.pop("allow_remote_host_ops", None)
        else:
            cfg["allow_remote_host_ops"] = prev


_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
MIGRATIONS_DIR = os.path.join(os.path.dirname(__file__), "..", "pixlstash")


def run_alembic(args, db_url, cwd):
    """Run ``alembic`` with *args* against *db_url* from *cwd*; returns the result."""
    env = {**os.environ, "PIXLSTASH_DB_URL": db_url, "PYTHONPATH": _PROJECT_ROOT}
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "-c", "alembic.ini"] + args,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
    )
    return result


def insert_minimal_row(conn, table, **overrides):
    """Insert one row into *table*, filling every NOT NULL column it declares.

    Driven off ``PRAGMA table_info`` rather than a hand-written column list, so
    it does not go stale the next time a NOT NULL column is added.
    """
    columns, values = [], []
    for _cid, name, col_type, notnull, default, pk in conn.execute(
        f"PRAGMA table_info({table})"
    ):
        if name in overrides:
            columns.append(name)
            values.append(overrides[name])
        elif notnull and not pk and default is None:
            columns.append(name)
            values.append(0 if "INT" in col_type.upper() else "")
    placeholders = ", ".join("?" for _ in values)
    conn.execute(
        f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({placeholders})", values
    )


class ReadRecorder:
    """A ComfyUI probe that notes the threads reading it, the arbiter's own
    poll aside."""

    def __init__(self):
        self.readers = []

    def _read(self, answer):
        name = threading.current_thread().name
        if name != "vram-arbiter":
            self.readers.append(name)
        return answer

    def device(self):
        return self._read(None)

    def usage_mb(self):
        return self._read(None)

    def busy(self):
        return self._read(False)

    def idle(self):
        return self._read(True)
