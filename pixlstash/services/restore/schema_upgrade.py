"""Snapshot schema-upgrade and Alembic helpers for the restore package.

Materialises a snapshot archive into a scratch SQLite file and runs
``alembic upgrade head`` on it, plus the revision-comparison helpers used to
decide whether a snapshot needs upgrading before it can be read.
"""

import json
import os
import shutil
import sqlite3
import tempfile
import threading
from functools import lru_cache
from itertools import product
from pathlib import Path
from typing import Optional

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import (
    delete as sa_delete,
    insert as sa_insert,
    select as sa_select,
    update as sa_update,
)
from sqlalchemy.engine import URL
from sqlmodel import Session

from pixlstash import schema_compat
from pixlstash.database import (
    _HASH_SKIP_COLS,
    CAPTION_FILE_COLUMNS,
    CAPTION_MARK_COLUMNS,
    create_configured_engine,
)
from pixlstash.db_models.picture import Picture
from pixlstash.db_models.reference_folder import ReferenceFolder, parse_mount_points
from pixlstash.db_models.snapshot import Snapshot
from pixlstash.pixl_logging import get_logger
from pixlstash.services.operation_log_service import turn_picture_row
from pixlstash.services.portable_identity import sanitize_vault_file
from pixlstash.services.scrapheap_service import (
    file_is_the_row_picture,
    picture_file_is_gone,
    unstorable_rename_check,
)
from pixlstash.utils.image_processing.image_utils import ImageUtils
from pixlstash.utils.path_utils import lexically_within, real_path
from pixlstash.utils.reference_folder_validator import canonical_path
from pixlstash.utils.sqlite_uri import sqlite_url
from pixlstash.utils.snapshot_compression import (
    RESTORE_SCRATCH_PREFIX,
    materialize_snapshot,
    snapshot_scratch_dir,
)

logger = get_logger(__name__)


# Alembic's EnvironmentContext is not thread-safe (uses module globals).
# Serialise all snapshot schema upgrades with this lock.
_ALEMBIC_UPGRADE_LOCK = threading.Lock()

# What tells a snapshot picture from a different live one that took its id:
# the first field both rows carry decides.
PICTURE_IDENTITY_FIELDS = ("imported_at", "pixel_sha")

# What moving a picture's file writes on its row.
_LOCATION_COLUMNS = (
    "file_path",
    "reference_folder_id",
    "original_file_name",
    *CAPTION_MARK_COLUMNS,
)

# What turning a picture writes on its row about the file.
_TURN_COLUMNS = ("orientation", "size_bytes")


def _read_locations(connection) -> tuple[dict[int, dict], dict[int, dict]]:
    """Every picture's identity and location, and every reference folder, by id."""
    picture = Picture.__table__
    columns = ("id", *PICTURE_IDENTITY_FIELDS, *_LOCATION_COLUMNS, *_TURN_COLUMNS)
    pictures, folders = (
        {row["id"]: dict(row) for row in connection.execute(query).mappings()}
        for query in (
            sa_select(*(picture.c[name] for name in columns)),
            sa_select(ReferenceFolder.__table__),
        )
    )
    return pictures, folders


def _is_same_picture(snap: dict, live: dict) -> bool:
    """Whether the two rows are known to be one picture; the id is no proof."""
    for field in PICTURE_IDENTITY_FIELDS:
        if snap[field] is not None and live[field] is not None:
            return snap[field] == live[field]
    return False


def _on_another_pictures_file(
    image_root: str,
    pictures: dict[int, dict],
    live_pictures: dict[int, dict],
    followed: set[int],
    placed: set[int],
) -> set[int]:
    """The pictures at a path that is another picture's file now.

    That is a followed picture, or a live one the snapshot may not know. A live
    row with the same content is the same file, imported again: it takes nothing.

    Args:
        image_root: The vault's image root.
        pictures: The copy's picture rows by id, as the follow step left them.
        live_pictures: The live library's picture rows by id.
        followed: Pictures it gave the place of the live library.
        placed: Pictures known to be where their row says.
    """

    def file_of(row: dict) -> str:
        path = ImageUtils.resolve_picture_path(image_root, row["file_path"])
        return os.path.normcase(os.path.normpath(path)) if path else ""

    unsure = {pid: file_of(row) for pid, row in pictures.items() if pid not in placed}
    if not any(unsure.values()):
        return set()
    files = {file_of(pictures[pid]) for pid in followed}
    live_shas = {file_of(row): row["pixel_sha"] for row in live_pictures.values()}

    def holds_other_content(pid: int, file: str) -> bool:
        shas = (live_shas.get(file), pictures[pid]["pixel_sha"])
        return None not in shas and shas[0] != shas[1]

    return {
        pid
        for pid, file in unsure.items()
        if file and (file in files or holds_other_content(pid, file))
    }


def _bring_folder(
    connection, live: dict, folders: dict[int, dict], kept_ids: set[int]
) -> bool:
    """Make the copy hold the live reference folder a moved file is in now.

    Args:
        connection: Open transaction on the scratch copy.
        live: The live folder's row.
        folders: The copy's folder rows by id, kept up to date here.
        kept_ids: Folders that still hold a picture they held in the snapshot.
            A folder id can be reused, so one with another path is the same,
            relocated folder only if it is among these.

    Returns:
        False when the copy has a different folder under this id.
    """
    table, snap = ReferenceFolder.__table__, folders.get(live["id"])
    if snap is None:
        connection.execute(sa_insert(table).values(live))
    elif snap["folder"] != live["folder"]:
        if live["id"] not in kept_ids:
            return False
        connection.execute(
            sa_update(table)
            .where(table.c.id == live["id"])
            .values(folder=live["folder"], host_path=live["host_path"])
        )
    folders[live["id"]] = live
    return True


def _caption_suffix(row: dict, caption: str) -> str:
    """What the caption file's name adds to the picture's ("" for no file).

    A move keeps it.
    """
    stem = os.path.splitext(os.path.basename(row["file_path"] or ""))[0]
    return os.path.basename(row[caption] or "").removeprefix(stem)


def _with_known_captions(snap: dict, live: dict) -> dict:
    """The live row, without the caption files the snapshot had not recorded.

    A recorded file is one the restored text may replace. The snapshot has no
    text for a file that was read in later, such as one written by hand. It
    counts as unread again: no restore writes over it, and the next scan reads
    it in.
    """
    known = dict(live)
    for caption in CAPTION_FILE_COLUMNS:
        if _caption_suffix(live, caption) != _caption_suffix(snap, caption):
            known[caption] = known[f"{caption}_mtime"] = None
    return known


def _turn_rows(connection, turned: dict[int, dict]) -> None:
    """Turn the copy's pictures the way their files are turned now.

    Args:
        connection: Open transaction on the scratch copy.
        turned: The live rows of the pictures turned since the snapshot, by id.
    """
    with Session(connection) as session:
        for pic_id, live in turned.items():
            picture = session.get(Picture, pic_id)
            turn_picture_row(session, picture, picture.orientation, live["orientation"])
            picture.pixel_sha = live["pixel_sha"]
            picture.size_bytes = live["size_bytes"]
            picture.metadata_hash = None
        session.commit()


def _take_live(connection, snap: dict, live: dict, columns: tuple[str, ...]) -> None:
    """Write the live row's ``columns`` over the copy's row, and into ``snap``."""
    changed = {name: live[name] for name in columns if live[name] != snap[name]}
    if not changed:
        return
    snap.update(changed)
    if changed.keys() - _HASH_SKIP_COLS:
        changed["metadata_hash"] = None
    picture = Picture.__table__
    connection.execute(
        sa_update(picture).where(picture.c.id == snap["id"]).values(changed)
    )


def snapshot_engine(db_path: str):
    """Return the engine every restore path uses for a snapshot ``.sqlite``.

    The single entry point for opening a snapshot file, so the busy timeout,
    the page cache and the custom SQL functions match the live vault engine
    (§13) instead of each call site silently inheriting SQLite's defaults
    (issue #709). It differs from the vault engine in exactly one deliberate
    way:

    **``wal=False``.** A snapshot must remain a *self-contained single file*.
    ``journal_mode`` is a persistent property of the database header, so an
    engine that set WAL would rewrite the snapshot's header and start writing
    a ``-wal`` sidecar next to it. Every path that handles a snapshot
    copies, replaces or compresses the **main file by name**
    (``shutil.copy2(upgraded, abs_snapshot)`` in ``_backfill_snapshot``,
    ``compress_snapshot``, ``materialize_snapshot``). Any of those would drop
    the sidecar and silently lose the pages it held. The two
    ``wal_checkpoint(TRUNCATE)`` + ``journal_mode=DELETE`` conversions in this
    package (``_upgrade_snapshot_schema`` below and
    ``preview._fill_snapshot_hashes_at``) exist precisely to force snapshots
    *out* of WAL, and could not reliably do so against a live pooled WAL
    connection, because SQLite refuses to leave WAL while another connection
    has the database open. ``synchronous`` therefore also stays at SQLite's ``FULL``
    default, since ``NORMAL`` is only crash-safe under WAL.

    Foreign-key enforcement is left **on** (the shared default). Most of these
    engines only read, where it has no effect at all. Of the two writers,
    ``_fill_snapshot_hashes_at`` only ever updates ``picture.metadata_hash``,
    which is neither a child key nor a parent key, and ``_follow_live_files``
    adds a reference folder before it points a picture at it. Pre-existing
    violations inside a snapshot are never scanned for, so a snapshot restored
    "as a unit" from an intermediate state still opens fine.

    Args:
        db_path: Absolute path to a snapshot ``.sqlite`` file (the archive
            materialised into scratch, or a legacy uncompressed snapshot).

    Returns:
        A configured SQLAlchemy ``Engine``. Callers own ``dispose()``.
    """
    return create_configured_engine(db_path, wal=False)


@lru_cache(maxsize=1)
def _alembic_paths() -> tuple[Path, Path]:
    """Locate the Alembic ini + migrations directory for snapshot upgrades.

    Returns:
        ``(alembic_ini, migrations_dir)`` as absolute paths.

    Raises:
        RuntimeError: If neither the repo-root nor the packaged layout has
            both an ``alembic.ini`` and a ``migrations`` directory.
    """
    module_dir = Path(__file__).resolve().parent.parent
    repo_root = module_dir.parent
    for candidate_ini, candidate_migrations in (
        (repo_root / "alembic.ini", repo_root / "migrations"),
        (module_dir / "alembic.ini", module_dir / "migrations"),
    ):
        if candidate_ini.exists() and candidate_migrations.exists():
            return candidate_ini, candidate_migrations
    raise RuntimeError("Alembic config not found for snapshot upgrade.")


def _alembic_config(sqlalchemy_url: Optional[URL] = None) -> Config:
    """Build an Alembic ``Config`` pointed at this package's migrations.

    Args:
        sqlalchemy_url: Database URL to operate on, from
            :func:`~pixlstash.utils.sqlite_uri.sqlite_url`. Only needed for
            commands that actually connect (e.g. ``upgrade``); revision-graph
            lookups can pass the default.

    Returns:
        A configured Alembic ``Config``.
    """
    alembic_ini, migrations_dir = _alembic_paths()
    config = Config(str(alembic_ini))
    # Alembic reads "%" in an option as the start of a placeholder.
    config.set_main_option("script_location", str(migrations_dir).replace("%", "%%"))
    if sqlalchemy_url is not None:
        config.attributes["sqlalchemy_url"] = sqlalchemy_url
    return config


@lru_cache(maxsize=1)
def _alembic_head_revisions() -> frozenset[str]:
    """Return the current head revision(s) of the migration graph.

    Cached: the migration scripts are read-only for the life of the process.

    Returns:
        Frozen set of head revision identifiers (normally exactly one).
    """
    return frozenset(ScriptDirectory.from_config(_alembic_config()).get_heads())


@lru_cache(maxsize=1)
def _alembic_known_revisions() -> frozenset[str]:
    """Return every revision of the migration graph. Cached like the heads."""
    script = ScriptDirectory.from_config(_alembic_config())
    return frozenset(rev.revision for rev in script.walk_revisions())


def _snapshot_is_newer_but_readable(db_path: str) -> bool:
    """Whether the snapshot at *db_path* was made by a newer build that this
    one can still read, because it knows the floor that build left behind.

    Such a file must not be upgraded: Alembic cannot start from a revision it
    has never seen, and this build has nothing to add to it.
    """
    try:
        conn = sqlite3.connect(db_path)
        try:
            known = _alembic_known_revisions()
            return bool(schema_compat.unknown_revisions(conn, known)) and not (
                schema_compat.blocking_revisions(conn, known)
            )
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.warning(
            "RestoreService: could not read the schema floor of snapshot %s: %s",
            db_path,
            exc,
        )
        return False


def _snapshot_schema_revision(db_path: str) -> Optional[str]:
    """Return the Alembic revision stamped in the SQLite file at *db_path*.

    Args:
        db_path: Absolute path to a snapshot ``.sqlite`` file.

    Returns:
        The ``alembic_version.version_num`` value, or None when the file has
        no ``alembic_version`` table (a very old snapshot), the table is
        empty, or it could not be read.
    """
    if not os.path.isfile(db_path):
        logger.warning(
            "RestoreService: cannot read schema revision, no such file: %s", db_path
        )
        return None
    try:
        conn = sqlite3.connect(db_path)
        try:
            row = conn.execute(
                "SELECT version_num FROM alembic_version LIMIT 1"
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        # Most commonly "no such table: alembic_version" on a pre-Alembic
        # snapshot; treated as "unknown revision" so the caller upgrades.
        logger.info(
            "RestoreService: no readable alembic_version in snapshot %s (%s); "
            "treating it as out of date.",
            db_path,
            exc,
        )
        return None
    return row[0] if row and row[0] else None


def _snapshot_schema_is_current(db_path: str) -> bool:
    """Return True only if the snapshot's schema is at the migration head.

    This replaces the old "does column X exist?" sniff. Probing a single
    column cannot tell a current snapshot from an intermediate one - a file
    can carry ``metadata_hash`` and still predate ``tags_file`` - and any ORM
    entity load against such a file selects columns that do not exist, which
    fails at query time. Comparing the stamped revision against the head is
    the only check that stays correct as new migrations land.

    Args:
        db_path: Absolute path to a snapshot ``.sqlite`` file.

    Returns:
        True when the stamped revision is one of the current heads. False for
        an unstamped, behind, or unrecognised revision - i.e. fail towards
        "needs upgrading", never towards reading a stale schema.
    """
    revision = _snapshot_schema_revision(db_path)
    if revision is None:
        return False
    try:
        heads = _alembic_head_revisions()
    except Exception as exc:
        logger.error(
            "RestoreService: could not resolve Alembic head revisions while "
            "checking snapshot %s: %s",
            db_path,
            exc,
            exc_info=True,
        )
        return False
    if revision in heads:
        return True
    if _snapshot_is_newer_but_readable(db_path):
        return True
    logger.info(
        "RestoreService: snapshot %s is at schema revision %s, head is %s; "
        "it will be upgraded before use.",
        db_path,
        revision,
        sorted(heads),
    )
    return False


class SchemaUpgradeMixin:
    """Snapshot materialisation + Alembic upgrade behaviour.

    Mixed into :class:`~pixlstash.services.restore.RestoreService`; relies on
    the facade's ``_vault`` and per-path file-lock attributes.
    """

    def _snapshot_file_lock(self, abs_snapshot: str) -> threading.RLock:
        """Return the per-path lock for *abs_snapshot*, creating it if needed.

        Acquire this around any direct read/write of the snapshot file on
        disk to keep compare/preview/restore from racing the in-place
        backfill that ``compare_hashes`` performs on old snapshots.
        Reentrant - safe to nest across helpers in one thread.
        """
        with self._snapshot_file_locks_meta:
            lock = self._snapshot_file_locks.get(abs_snapshot)
            if lock is None:
                lock = threading.RLock()
                self._snapshot_file_locks[abs_snapshot] = lock
            return lock

    def _get_snapshot_or_raise(self, snapshot_id: int) -> Snapshot:
        cp = self._vault.snapshot_service.get_snapshot(snapshot_id)
        if cp is None:
            raise ValueError(f"Snapshot id={snapshot_id} not found.")
        return cp

    def _follow_live_files(
        self, snapshot_path: str, *, installs_folders: bool = False
    ) -> set[int]:
        """Tell the scratch copy what the live library knows about the files.

        A file moved since the snapshot (a renamed project, another folder
        layout, a move in the file manager) has its new path on the live row
        only. By the old path it would count as deleted, and the restore would
        drop the picture. Only a row known to be the same picture is followed,
        and only to a file that was not deleted. One that may only have a name no
        scan lists now (:func:`unstorable_rename_check`) was not.

        A live place that cannot be looked at now, on an unplugged drive, may be
        out of date as well: a file moved back by hand is where the snapshot has
        it. There its content decides, since another file may have that name, and
        its folder must still be there: one row names one directory, so beside a
        folder that stays on the drive the picture would be in no folder.

        No picture protected in the live library may come out of this in a folder
        that allows deleting originals.

        A caption file written since the snapshot is no news either. With the
        older time stamp from the snapshot, the next scan would read it as an
        edit made outside, over the restored tags or description.

        A picture turned since the snapshot stays turned: the turn is in the
        file, which a restore does not write. The older row's boxes are turned
        to match it.

        Args:
            snapshot_path: The upgraded scratch copy.
            installs_folders: True for a full restore and its preview, where the
                copy's folder rows become the library's. Any other restore writes
                into the live library, so there the live rows count.

        Returns:
            The pictures that must count as missing although a file is at their
            path: it is another picture's file now.
        """
        live_pictures, live_folders = self._vault.db.run_immediate_read_task(
            _read_locations
        )
        image_root = self._vault.image_root
        roots = self._vault.library_picture_roots()
        mounts = self._vault.reference_folder_mount_points()
        may_be_renamed = unstorable_rename_check(roots, mounts)
        folder = ReferenceFolder.__table__
        followed: set[int] = set()
        engine = snapshot_engine(snapshot_path)
        try:
            with engine.begin() as connection:
                pictures, folders = _read_locations(connection)
                same = {
                    pid: _with_known_captions(pictures[pid], live)
                    for pid, live in live_pictures.items()
                    if pid in pictures and _is_same_picture(pictures[pid], live)
                }
                kept_folder_ids = {
                    live["reference_folder_id"]
                    for pid, live in same.items()
                    if live["reference_folder_id"]
                    == pictures[pid]["reference_folder_id"]
                }
                homes = {row["id"]: row["folder"] for row in folders.values()}
                folders_after = folders if installs_folders else live_folders
                moved: set[int] = set()
                moved_back: set[int] = set()
                for pid, live in same.items():
                    snap = pictures[pid]
                    if live["file_path"] is None:
                        continue
                    if live["file_path"] == snap["file_path"]:
                        _take_live(connection, snap, live, CAPTION_MARK_COLUMNS)
                        # The folder can differ alone, after a full restore that
                        # left one row of two.
                        if live["reference_folder_id"] == snap["reference_folder_id"]:
                            continue
                    path = os.path.normpath(
                        ImageUtils.resolve_picture_path(image_root, live["file_path"])
                    )
                    if not lexically_within(path, roots) or (
                        picture_file_is_gone(path, roots, mounts)
                        and not may_be_renamed(path)
                    ):
                        continue
                    old_path = ImageUtils.resolve_picture_path(
                        image_root, snap["file_path"]
                    )
                    is_back = (
                        not os.path.isfile(path)
                        and old_path
                        and os.path.isfile(old_path)
                        and file_is_the_row_picture(old_path, live["pixel_sha"])
                    )
                    (moved_back if is_back else moved).add(pid)
                while True:
                    for pid in moved:
                        snap, live = pictures[pid], same[pid]
                        live_folder = live_folders.get(live["reference_folder_id"])
                        if (
                            live_folder is not None
                            and not _bring_folder(
                                connection, live_folder, folders, kept_folder_ids
                            )
                            and installs_folders
                        ):
                            continue
                        _take_live(connection, snap, live, _LOCATION_COLUMNS)
                        followed.add(pid)
                    # A file moved back needs its folder at that place. Following
                    # another picture can take the folder away from it.
                    moved = {
                        pid
                        for pid in moved_back
                        if (home := pictures[pid]["reference_folder_id"]) is not None
                        and folders_after.get(home, {}).get("folder") != homes.get(home)
                    }
                    if not moved:
                        break
                    moved_back -= moved
                protected = {
                    pictures[pid]["reference_folder_id"]
                    for pid, live in same.items()
                    if not live_folders.get(live["reference_folder_id"], {}).get(
                        "allow_delete_file", True
                    )
                }
                connection.execute(
                    sa_update(folder)
                    .where(folder.c.id.in_(protected - {None}))
                    .values(allow_delete_file=False)
                )
                turned = {
                    pid: live
                    for pid, live in same.items()
                    if live["orientation"]
                    and pictures[pid]["orientation"]
                    and live["orientation"] != pictures[pid]["orientation"]
                }
                _turn_rows(connection, turned)
        finally:
            engine.dispose()
        if followed:
            logger.info(
                "RestoreService: %d picture(s) moved since the snapshot; "
                "their rows keep the current place.",
                len(followed),
            )
        if installs_folders:
            self._merge_readded_folders(snapshot_path)
        placed = moved_back | {
            pid
            for pid, live in same.items()
            if pictures[pid]["file_path"] == live["file_path"]
        }
        return _on_another_pictures_file(
            image_root, pictures, live_pictures, followed, placed
        )

    def _take_caption_times(self, snapshot_path: str) -> None:
        """Take the times of the caption files written since the copy was made.

        :meth:`_follow_live_files` did the rest. This is for the writer job of a
        full restore, where every other write waits, so it looks at no file: one
        on a slow drive would hold them all up.
        """
        live_pictures, _ = self._vault.db.run_immediate_read_task(_read_locations)
        engine = snapshot_engine(snapshot_path)
        try:
            with engine.begin() as connection:
                for pid, snap in _read_locations(connection)[0].items():
                    live = live_pictures.get(pid)
                    if (
                        live is None
                        or not _is_same_picture(snap, live)
                        or live["file_path"] != snap["file_path"]
                    ):
                        continue
                    times = tuple(
                        f"{caption}_mtime"
                        for caption in CAPTION_FILE_COLUMNS
                        if live[caption] == snap[caption]
                    )
                    _take_live(connection, snap, live, times)
        finally:
            engine.dispose()

    def _merge_readded_folders(self, snapshot_path: str) -> None:
        """Leave one reference folder per directory in a full restore's copy.

        A folder removed and added again since the snapshot has a new id, and
        :meth:`_follow_live_files` brings that row along with a picture moved
        into it. A scan knows only the pictures of its own folder row, so beside
        the snapshot's row for the directory, or for one inside or around it, a
        scan would import the other row's pictures again. The outer row keeps
        the pictures of both; for one directory that is the snapshot's row.
        Only a full restore installs folder rows, so only it and its preview do
        this: any other restore writes into the live library, where the new id
        is the right one.

        Each folder left also gets the mount points at or below it that any row
        of either library recorded. A scan that does not know one takes the
        pictures on an unplugged drive for deleted. And it keeps its originals
        protected if a row of either library protects its directory, or one
        inside or around it: a purge asks only the row a picture is filed under.
        """
        folder, picture = ReferenceFolder.__table__, Picture.__table__
        query = sa_select(
            folder.c.id,
            folder.c.folder,
            folder.c.mount_points,
            folder.c.allow_delete_file,
        )
        mounts = set(self._vault.reference_folder_mount_points())
        live_rows = self._vault.db.run_immediate_read_task(
            lambda session: session.execute(query).all()
        )
        live = {(row.id, row.folder) for row in live_rows}
        engine = snapshot_engine(snapshot_path)
        try:
            with engine.begin() as connection:
                copy_rows = connection.execute(query).all()
                rows = {(row.id, row.folder) for row in copy_rows}
                recorded = {
                    row.id: parse_mount_points(row.mount_points) for row in copy_rows
                }
                deletable = {row.id for row in copy_rows if row.allow_delete_file}
                protected = {
                    canonical_path(row.folder)
                    for row in (*live_rows, *copy_rows)
                    if not row.allow_delete_file
                }
                mounts.update(
                    os.path.join(path, mount)
                    for folder_id, path in rows
                    for mount in recorded[folder_id]
                )
                gone: set[int] = set()
                for (live_id, path), (snap_id, other) in product(
                    rows & live, rows - live
                ):
                    if live_id in gone or snap_id in gone:
                        continue
                    path, other = canonical_path(path), canonical_path(other)
                    if lexically_within(path, [other]):
                        kept_id, dropped_id = snap_id, live_id
                    elif lexically_within(other, [path]):
                        kept_id, dropped_id = live_id, snap_id
                    else:
                        continue
                    connection.execute(
                        sa_update(picture)
                        .where(picture.c.reference_folder_id == dropped_id)
                        .values(reference_folder_id=kept_id, metadata_hash=None)
                    )
                    connection.execute(
                        sa_delete(folder).where(folder.c.id == dropped_id)
                    )
                    gone.add(dropped_id)
                mounts = {real_path(mount) for mount in mounts}
                for folder_id, path in rows:
                    if folder_id in gone:
                        continue
                    known = recorded[folder_id] | {
                        os.path.relpath(mount, real_path(path))
                        for mount in mounts
                        if lexically_within(mount, [path])
                    }
                    changed = {}
                    if known != recorded[folder_id]:
                        changed["mount_points"] = json.dumps(sorted(known))
                    here = canonical_path(path)
                    if folder_id in deletable and any(
                        lexically_within(here, [other])
                        or lexically_within(other, [here])
                        for other in protected
                    ):
                        changed["allow_delete_file"] = False
                    if changed:
                        connection.execute(
                            sa_update(folder)
                            .where(folder.c.id == folder_id)
                            .values(changed)
                        )
        finally:
            engine.dispose()

    def _upgrade_snapshot_schema(self, abs_snapshot: str) -> Optional[str]:
        """Materialize the snapshot to a temp file and alembic-upgrade it.

        Decompresses the zstd archive (or copies a legacy plain ``.sqlite``)
        into a scratch ``.sqlite`` and runs ``alembic upgrade head`` on it.
        The read of the original file is held under the per-path file lock
        (reentrant) so it cannot race with a concurrent in-place backfill of a
        legacy snapshot.

        Args:
            abs_snapshot: Absolute path to the read-only snapshot archive
                (``.sqlite.zst`` for new snapshots, ``.sqlite`` for legacy).

        Returns:
            Path to the upgraded temp file, or None if the upgrade failed.
        """
        tmp_dir = tempfile.mkdtemp(
            prefix=RESTORE_SCRATCH_PREFIX,
            dir=snapshot_scratch_dir(self._vault.image_root),
        )
        tmp_snapshot = os.path.join(tmp_dir, "snapshot.sqlite")
        try:
            with self._snapshot_file_lock(abs_snapshot):
                materialize_snapshot(abs_snapshot, tmp_snapshot)
        except Exception as exc:
            logger.error(
                "RestoreService: failed to materialize snapshot to temp dir: %s",
                exc,
                exc_info=True,
            )
            shutil.rmtree(tmp_dir, ignore_errors=True)
            return None

        try:
            if _snapshot_is_newer_but_readable(tmp_snapshot):
                logger.info(
                    "RestoreService: snapshot at %s is newer than this build "
                    "but readable by it; used without upgrading.",
                    tmp_snapshot,
                )
            else:
                config = _alembic_config(sqlite_url(tmp_snapshot))
                # The scratch folder holds no pictures: a migration that reads
                # them (0177) looks in the library.
                config.attributes["image_root"] = self._vault.image_root
                with _ALEMBIC_UPGRADE_LOCK:
                    command.upgrade(config, "head")
            # The upgraded scratch is the only file eligible for a live swap.
            # Scrub portable identity, checkpoint/delete its journals, VACUUM,
            # and verify it before any restore/preview path can consume it.
            sanitize_vault_file(tmp_snapshot)
            logger.info(
                "RestoreService: snapshot schema upgraded to head at %s",
                tmp_snapshot,
            )
            return tmp_snapshot
        except Exception as exc:
            logger.error(
                "RestoreService: snapshot schema upgrade failed: %s",
                exc,
                exc_info=True,
            )
            shutil.rmtree(tmp_dir, ignore_errors=True)
            return None
