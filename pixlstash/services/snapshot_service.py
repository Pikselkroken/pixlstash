"""Service layer for vault snapshot creation, listing, and GFS-style retention.

The SnapshotService creates full SQLite snapshots via ``VACUUM INTO``, writes
a JSON manifest sidecar, records a ``Snapshot`` row in the live DB, and prunes
old snapshots according to the GFS retention constants.
"""

import glob
import json
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Optional

from fastapi import HTTPException
from sqlalchemy import bindparam as sa_bindparam, func, update as sa_update
from sqlmodel import Session, delete, select

from pixlstash.database import DBPriority, _compute_picture_metadata_hashes
from pixlstash.db_models import (
    Character,
    LibrarySettings,
    Picture,
    PictureSet,
    Project,
)
from pixlstash.db_models.snapshot import Snapshot
from pixlstash.pixl_logging import get_logger
from pixlstash.services.portable_identity import sanitize_vault_file
from pixlstash.services.skin_detail_service import MAP_REMOVAL_LOCK
from pixlstash.utils.path_utils import real_path, resolve_path_within
from pixlstash.utils.snapshot_compression import (
    COMPRESSED_SUFFIX,
    LEGACY_SUFFIX,
    SNAPSHOT_SCRATCH_MAX_AGE_SECONDS,
    SNAPSHOT_SCRATCH_PREFIX,
    compress_snapshot,
    snapshot_scratch_dir,
)

if TYPE_CHECKING:
    from pixlstash.vault import Vault

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# GFS retention constants (v1 - not user-configurable yet)
# ---------------------------------------------------------------------------
GFS_KEEP_DAILY: int = 7
GFS_KEEP_WEEKLY: int = 4  # most-recent Sunday of each of the last 4 weeks
GFS_KEEP_MONTHLY: int = 12  # first-of-month snapshot for the last 12 months
# OPPORTUNISTIC snapshots accumulate from safety-snapshot-before-restore and
# from snapshot_if_due() - without a cap they grow without bound. MANUAL
# snapshots are intentionally not capped: they are user-curated archives.
GFS_KEEP_OPPORTUNISTIC: int = 5

# Minimum hours between opportunistic snapshots.
OPPORTUNISTIC_MIN_HOURS: float = 1.0

# The vault folder holding the skin-detail freckle maps (see services/skin_detail_service.py).
SKIN_DETAIL_DIR = "skin_detail"

# Pictures per call when a snapshot hashes rows whose ``metadata_hash`` is NULL.
# The batched helper holds every picture it was asked for (embedding blobs
# included) until it returns, so the batch bounds that memory. It also bounds
# how long another write waits for one batch to be stored.
_NULL_HASH_BATCH = 500

# What create_snapshot names its files: one uuid, then one of these endings.
_SNAPSHOT_FILE = re.compile(
    r"([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})"
    r"(\.sqlite\.zst|\.sqlite|\.manifest\.json|\.hashes\.json|\.skin_detail)"
)


def _link_or_copy(src: str, dest: str) -> None:
    """Hard-link a map into a snapshot's copy. A map file is never rewritten, so every snapshot can share it at no
    cost in space. A filesystem that cannot link (some removable drives) gets a real copy, which is logged."""
    try:
        os.link(src, dest)
    except OSError as exc:
        logger.info(
            "SnapshotService: could not hard-link %s into the snapshot (%s); copying it",
            src,
            exc,
        )
        shutil.copy2(src, dest)


def _copy_skin_detail_maps(vault_root: str, dest_rel: str) -> None:
    """Copy the vault's skin-detail map folder to *dest_rel* beside a snapshot.

    A vault with no freckle maps copies nothing. A failed copy removes its partial folder and raises, so a snapshot
    is never recorded without the maps it was meant to carry.
    """
    src = resolve_path_within(vault_root, SKIN_DETAIL_DIR)
    if not os.path.isdir(src):
        return
    dest = resolve_path_within(vault_root, dest_rel)
    try:
        shutil.copytree(src, dest, copy_function=_link_or_copy)
    except OSError as exc:
        shutil.rmtree(dest, ignore_errors=True)
        logger.error(
            "SnapshotService: could not copy the skin-detail maps %s to %s: %s",
            src,
            dest,
            exc,
            exc_info=True,
        )
        raise


def _remove_snapshot_maps(vault_root: str, dest_rel: str) -> None:
    """Remove a snapshot's copy of the skin-detail maps. A missing folder is fine; any other failure is logged."""
    try:
        dest = resolve_path_within(vault_root, dest_rel)
    except ValueError as exc:
        logger.error(
            "SnapshotService: refused to remove skin-detail maps %r outside the vault: %s",
            dest_rel,
            exc,
        )
        return
    if not os.path.isdir(dest):
        return
    try:
        shutil.rmtree(dest)
    except OSError as exc:
        logger.warning(
            "SnapshotService: could not remove the skin-detail maps %s: %s",
            dest,
            exc,
        )


def restore_skin_detail_maps(vault_root: str, manifest_relative_path: str) -> int:
    """Copy back the freckle maps a snapshot carries that the live vault no longer has.

    Each map file is named for its layer and never rewritten, so a file missing from the live folder is one deleted
    after the snapshot, and the restored rows may name it again. Live files are never overwritten or removed: one
    the restored database no longer names is left as an orphan, as an image file added after a snapshot is.

    Returns:
        The number of files copied back.
    """
    src = resolve_path_within(
        vault_root, SnapshotService._skin_detail_relative_path(manifest_relative_path)
    )
    if not os.path.isdir(src):
        return 0
    live = resolve_path_within(vault_root, SKIN_DETAIL_DIR)
    copied = 0
    for folder, _dirs, files in os.walk(src):
        for name in files:
            source = os.path.join(folder, name)
            try:
                # Resolved, so a link left in the live folder cannot carry the copy outside it.
                target = resolve_path_within(live, os.path.relpath(source, src))
            except ValueError as exc:
                logger.error(
                    "SnapshotService: refused to restore the skin-detail map %s outside the vault: %s",
                    source,
                    exc,
                )
                continue
            # lexists: a dangling link is still something live, never written through.
            if os.path.lexists(target):
                continue
            try:
                os.makedirs(os.path.dirname(target), exist_ok=True)
                shutil.copy2(source, target)
                copied += 1
            except OSError as exc:
                logger.error(
                    "SnapshotService: could not restore the skin-detail map %s to %s; "
                    "the layer that uses it will fail to draw: %s",
                    source,
                    target,
                    exc,
                )
    return copied


class SnapshotService:
    """Creates and manages vault-wide SQLite snapshots (snapshots).

    Attributes:
        _vault: Back-reference to the owning Vault.
    """

    def __init__(self, vault: "Vault") -> None:
        """Initialise the service.

        Args:
            vault: The owning Vault instance.
        """
        self._vault = vault
        self._create_lock = threading.Lock()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def create_snapshot(
        self,
        kind: str,
        label: Optional[str] = None,
    ) -> Snapshot:
        """Create a full SQLite snapshot of the live vault database.

        The snapshot is written to
        ``<vault_root>/snapshots/YYYY/MM/DD/<uuid>.sqlite`` via
        ``VACUUM INTO``.  A JSON manifest sidecar is written alongside it
        with resource counts and id-lists.  The ``Snapshot`` row is then
        inserted in the live DB, GFS retention is applied, and a
        ``SNAPSHOT_CREATED`` event is emitted.

        Args:
            kind: One of ``'DAILY'``, ``'WEEKLY'``, ``'MONTHLY'``,
                ``'MANUAL'``, or ``'OPPORTUNISTIC'``.
            label: Optional user label (only meaningful for MANUAL
                snapshots).

        Returns:
            The newly created ``Snapshot`` row.

        Raises:
            RuntimeError: If the vault database engine is unavailable.
        """
        # Imported here: the restore package imports this module.
        from pixlstash.services.restore.schema_upgrade import snapshot_engine

        vault_root = self._vault.image_root
        db = self._vault.db

        snapshot_uuid = str(uuid.uuid4())
        now = datetime.now(timezone.utc)
        date_dir = now.strftime("%Y/%m/%d")
        rel_dir = os.path.join("snapshots", date_dir)
        abs_dir = os.path.join(vault_root, rel_dir)
        os.makedirs(abs_dir, exist_ok=True)

        rel_snapshot = os.path.join(rel_dir, f"{snapshot_uuid}{COMPRESSED_SUFFIX}")
        abs_snapshot = os.path.join(vault_root, rel_snapshot)
        rel_manifest = os.path.join(rel_dir, f"{snapshot_uuid}.manifest.json")
        abs_manifest = os.path.join(vault_root, rel_manifest)
        # The per-picture hash map lives in its own sidecar (not the manifest)
        # so the snapshot-list endpoint - which parses every manifest for its
        # small resource counts - never pays to read a multi-MB hash blob.
        rel_hashes = os.path.join(rel_dir, f"{snapshot_uuid}.hashes.json")
        abs_hashes = os.path.join(vault_root, rel_hashes)

        # --- Copy, manifest and archive here, then the row on the writer -----
        # ``VACUUM INTO`` reads the live database on a connection of its own,
        # so other writes carry on while it copies. The manifest is read from
        # that copy, so it describes the same point in time as the archive.
        # Stripping, scrubbing and compressing touch only the scratch copy, and
        # a writer task records the Snapshot row.
        logger.info(
            "SnapshotService: creating %s snapshot → %s",
            kind,
            rel_snapshot,
        )

        # VACUUM the live DB into a scratch .sqlite, drop the live
        # pipeline-state tables, then compress the archive to .sqlite.zst.
        # The expensive GPU-regenerated blobs (CLIP image/text embeddings,
        # InsightFace face features) are deliberately KEPT now - zstd makes
        # carrying them affordable (~3x smaller) so a restore no longer
        # triggers a full re-embedding / re-detection pass. Only the .zst
        # is retained; the scratch file is always removed.
        tmp_dir = tempfile.mkdtemp(
            prefix=SNAPSHOT_SCRATCH_PREFIX, dir=snapshot_scratch_dir(vault_root)
        )
        tmp_sqlite = os.path.join(tmp_dir, "snapshot.sqlite")

        def _copy(_session):
            # Run as a read task, whose read lock holds a full restore's
            # database swap off the live file until the copy is done; the
            # session is not used.
            with MAP_REMOVAL_LOCK:
                self._vacuum_into(tmp_sqlite)
                # The skin-detail freckle maps are files, not rows, so the
                # snapshot carries its own copy of them beside the archive.
                _copy_skin_detail_maps(
                    vault_root, self._skin_detail_relative_path(rel_manifest)
                )

        def _discard_files():
            # No Snapshot row was committed, so nothing would ever remove the
            # files this attempt wrote: a disk that filled up while the
            # archive was compressed would keep the partial archive for good.
            for orphan in (abs_snapshot, abs_manifest, abs_hashes):
                if not os.path.lexists(orphan):
                    continue
                try:
                    os.remove(orphan)
                except OSError as exc:
                    logger.warning(
                        "SnapshotService: could not remove %s of a failed snapshot: %s",
                        orphan,
                        exc,
                    )
            _remove_snapshot_maps(
                vault_root, self._skin_detail_relative_path(rel_manifest)
            )

        recorded = False

        def _insert(session):
            nonlocal recorded
            cp = Snapshot(
                kind=kind,
                created_at=now,
                relative_path=rel_snapshot,
                manifest_relative_path=rel_manifest,
                byte_size=byte_size,
                picture_count=manifest.get("picture_count", 0),
                schema_version=manifest.get("schema_version", ""),
                label=label,
                # Stamped because ``sanitize_vault_file`` has already scrubbed
                # the scratch database this archive was compressed from. Marking
                # it here is what makes NULL mean exactly one thing: a legacy
                # archive written before the hub, which the background scrub
                # (MissingSnapshotIdentityScrubFinder) still owes work to.
                identity_scrubbed_at=now,
            )
            session.add(cp)
            session.flush()
            # Another process that opened this library since the files were
            # written has listed them already: one archive has one row.
            session.exec(
                delete(Snapshot).where(
                    Snapshot.relative_path == rel_snapshot, Snapshot.id != cp.id
                )
            )
            session.commit()
            recorded = True
            session.refresh(cp)
            return cp

        # Held from the copy to the row: ``snapshots_containing`` looks through the
        # listed snapshots, so one still being archived must have its row by
        # then.
        with self._create_lock:
            try:
                try:
                    # Before the copy, so the archive carries the hashes too.
                    self._store_missing_hashes()
                    db.run_immediate_read_task(_copy)
                    copy_engine = snapshot_engine(tmp_sqlite)
                    try:
                        with Session(copy_engine) as session:
                            manifest, picture_hashes = self._build_manifest(session)
                    finally:
                        copy_engine.dispose()
                    self._prepare_snapshot_for_archive(tmp_sqlite)
                    sanitize_vault_file(tmp_sqlite)
                    byte_size = compress_snapshot(tmp_sqlite, abs_snapshot)
                    if os.name != "nt":
                        os.chmod(abs_snapshot, 0o600)
                finally:
                    shutil.rmtree(tmp_dir, ignore_errors=True)

                manifest["snapshot_uuid"] = snapshot_uuid
                manifest["kind"] = kind
                manifest["created_at"] = now.isoformat()

                # On disk before the row: settle_unlisted_files takes an archive
                # without a readable manifest for one that was never finished.
                with open(abs_manifest, "w", encoding="utf-8") as _fh:
                    json.dump(manifest, _fh, indent=2)
                    _fh.flush()
                    os.fsync(_fh.fileno())

                # Hash-map sidecar (separate so the list endpoint's manifest reads
                # stay lean). compact JSON - no indent - to keep it small.
                with open(abs_hashes, "w", encoding="utf-8") as _fh:
                    json.dump(picture_hashes, _fh, separators=(",", ":"))

                # Raises without running ``_insert`` once the database closes.
                snapshot = db.run_task(_insert, priority=DBPriority.IMMEDIATE)
            except Exception:
                if not recorded:
                    _discard_files()
                raise

        # --- GFS retention ------------------------------------------------
        self._apply_gfs_retention(now)

        # --- Emit event ---------------------------------------------------
        try:
            from pixlstash.event_types import EventType

            self._vault.emit_event(
                EventType.SNAPSHOT_CREATED, {"id": snapshot.id, "kind": kind}
            )
        except Exception as exc:
            logger.warning("SnapshotService: failed to emit SNAPSHOT_CREATED: %s", exc)

        logger.info(
            "SnapshotService: snapshot %d created (%d bytes, %d pictures)",
            snapshot.id,
            snapshot.byte_size,
            snapshot.picture_count,
        )
        return snapshot

    def settle_unlisted_files(self) -> None:
        """List again or remove the snapshot files that no row names.

        Called once as the vault opens, before a snapshot can start. The row
        is saved after the files and deleted before them, and a full restore
        swaps in an older database before it puts the newer rows back, so an
        app that stops in between leaves files that no row names.
        """
        snapshots_root = os.path.join(real_path(self._vault.image_root), "snapshots")

        def _read(session):
            paths = session.exec(
                select(Snapshot.relative_path, Snapshot.manifest_relative_path)
            ).all()
            library_uuid = session.exec(select(LibrarySettings.library_uuid)).first()
            return paths, library_uuid

        try:
            paths, library_uuid = self._vault.db.run_immediate_read_task(_read)
        except Exception as exc:
            logger.error(
                "SnapshotService: could not read which snapshots are listed; "
                "leaving every file in %s alone: %s",
                snapshots_root,
                exc,
                exc_info=True,
            )
            return
        listed = {
            match[1]
            for pair in paths
            for path in pair
            for match in _SNAPSHOT_FILE.finditer(path)
        }

        found: list[Snapshot] = []
        for date_dir in glob.glob(
            "[0-9][0-9][0-9][0-9]/[0-9][0-9]/[0-9][0-9]", root_dir=snapshots_root
        ):
            folder = os.path.join(snapshots_root, date_dir)
            # A linked folder may hold another library's snapshots.
            if real_path(folder) != folder:
                continue
            # Spelled as create_snapshot spells it.
            rel_dir = os.path.join("snapshots", date_dir.replace(os.sep, "/"))
            unlisted: dict[str, dict[str, os.DirEntry]] = {}
            try:
                with os.scandir(folder) as entries:
                    for entry in entries:
                        match = _SNAPSHOT_FILE.fullmatch(entry.name)
                        if match and match[1] not in listed:
                            unlisted.setdefault(match[1], {})[match[2]] = entry
            except OSError as exc:
                logger.warning(
                    "SnapshotService: could not list snapshot files in %s: %s",
                    folder,
                    exc,
                )
                continue
            for snapshot_uuid, files in unlisted.items():
                try:
                    row = self._settle_unlisted_set(rel_dir, files, library_uuid)
                except Exception as exc:
                    logger.warning(
                        "SnapshotService: left the unlisted files of snapshot %s "
                        "in %s: %s",
                        snapshot_uuid,
                        folder,
                        exc,
                        exc_info=True,
                    )
                    continue
                if row is not None:
                    found.append(row)
        if not found:
            return

        names = [row.relative_path for row in found]

        def _list_again(session):
            # Added first, so the write has begun: a row another process saved
            # for the same archive is visible now, and none can follow.
            session.add_all(found)
            session.flush()
            listed_twice = session.exec(
                select(Snapshot.relative_path)
                .where(Snapshot.relative_path.in_(names))
                .group_by(Snapshot.relative_path)
                .having(func.count() > 1)
            ).all()
            for row in found:
                if row.relative_path in listed_twice:
                    session.delete(row)
            session.commit()
            return [name for name in names if name not in listed_twice]

        try:
            names = self._vault.db.run_task(_list_again, priority=DBPriority.IMMEDIATE)
        except Exception as exc:
            logger.error(
                "SnapshotService: could not list %s again; the files stay: %s",
                names,
                exc,
                exc_info=True,
            )
            return
        if names:
            logger.warning("SnapshotService: listed %s again; no row named them", names)

    def _settle_unlisted_set(
        self,
        rel_dir: str,
        files: dict[str, os.DirEntry],
        library_uuid: Optional[str],
    ) -> Optional[Snapshot]:
        """Remove one unlisted snapshot that is incomplete, or return its row.

        Args:
            rel_dir: The folder of the files, relative to the vault root.
            files: What is on disk for one snapshot, by the ending of its name.
            library_uuid: The id of the library this vault holds.

        Returns:
            The row to list a whole snapshot of this library with. ``None``
            when the files were removed or left alone.
        """
        stats = {end: entry.stat(follow_symlinks=False) for end, entry in files.items()}
        for end, info in stats.items():
            plain = stat.S_ISDIR if end == ".skin_detail" else stat.S_ISREG
            if not plain(info.st_mode):
                logger.warning(
                    "SnapshotService: left %s and the files beside it alone: "
                    "a snapshot is not made with a link",
                    files[end].path,
                )
                return None

        archive = COMPRESSED_SUFFIX if COMPRESSED_SUFFIX in files else LEGACY_SUFFIX
        manifest = None
        if archive in files and ".manifest.json" in files:
            try:
                with open(files[".manifest.json"].path, encoding="utf-8") as fh:
                    manifest = json.load(fh)
            except ValueError as exc:
                logger.warning(
                    "SnapshotService: the manifest %s was not written to its end: %s",
                    files[".manifest.json"].path,
                    exc,
                )
        if not manifest:
            # Nothing stops a second process from working on the same library,
            # so a newer set may still be being written.
            newest = max(max(info.st_mtime, info.st_ctime) for info in stats.values())
            if time.time() - newest < SNAPSHOT_SCRATCH_MAX_AGE_SECONDS:
                return None
            for end, entry in files.items():
                if end == ".skin_detail":
                    shutil.rmtree(entry.path)
                else:
                    os.remove(entry.path)
                logger.info(
                    "SnapshotService: removed %s of an unfinished snapshot", entry.path
                )
            return None

        # A folder can hold the snapshots of an earlier library, and restoring
        # one would replace this library with it. Versions before this one did
        # not write the id.
        if library_uuid is None or manifest.get("library_uuid") != library_uuid:
            logger.warning(
                "SnapshotService: left the unlisted snapshot %s alone: its "
                "manifest does not name this library",
                files[archive].path,
            )
            return None
        created_at = datetime.fromisoformat(manifest["created_at"])
        return Snapshot(
            kind=manifest["kind"],
            created_at=created_at,
            relative_path=os.path.join(rel_dir, files[archive].name),
            manifest_relative_path=os.path.join(rel_dir, files[".manifest.json"].name),
            byte_size=stats[archive].st_size,
            picture_count=manifest["picture_count"],
            schema_version=manifest["schema_version"],
            # A manifest that names the library was written after the scrub.
            identity_scrubbed_at=created_at,
        )

    def list_snapshots(self) -> list[Snapshot]:
        """Return all snapshot rows ordered by creation time (newest first).

        Returns:
            List of Snapshot rows.
        """
        return self._vault.db.run_immediate_read_task(
            lambda session: session.exec(
                select(Snapshot).order_by(Snapshot.created_at.desc())
            ).all()
        )

    def get_snapshot(self, snapshot_id: int) -> Optional[Snapshot]:
        """Return the snapshot with the given ID, or None if not found.

        Args:
            snapshot_id: Primary key of the snapshot.

        Returns:
            The Snapshot row or None.
        """
        return self._vault.db.run_immediate_read_task(
            lambda session: session.get(Snapshot, snapshot_id)
        )

    def snapshots_containing(self, picture_ids) -> list[dict]:
        """Return snapshots whose manifest still references any of *picture_ids*.

        Used after a permanent purge to tell the user which snapshots continue
        to hold metadata (tags, description, captions, …) for the pictures they
        just deleted. The snapshot archives are not scrubbed, so deleting those
        snapshots is currently the way to erase that retained metadata.

        Discovery reads only the JSON manifests (which list each snapshot's
        ``picture_ids``) - no snapshot database is opened or decompressed.

        Args:
            picture_ids: Live picture IDs that were just purged.

        Returns:
            List of ``{"id", "kind", "label", "created_at", "matched_count"}``
            dicts, one per snapshot containing at least one of the IDs, ordered
            newest first.
        """
        wanted = {int(p) for p in picture_ids if p is not None}
        if not wanted:
            return []
        # A snapshot still being archived may hold the pictures and has no row
        # yet, so wait for it.
        with self._create_lock:
            snapshots = self.list_snapshots()
        result: list[dict] = []
        for cp in snapshots:
            manifest = self.load_manifest(cp.id)
            manifest_ids = manifest.get("picture_ids") or []
            matched = wanted.intersection(manifest_ids)
            if matched:
                result.append(
                    {
                        "id": cp.id,
                        "kind": cp.kind,
                        "label": cp.label,
                        "created_at": cp.created_at.isoformat(),
                        "matched_count": len(matched),
                    }
                )
        return result

    def delete_snapshot(self, snapshot_id: int) -> bool:
        """Delete a snapshot row and its snapshot file from disk.

        Args:
            snapshot_id: Primary key of the snapshot to delete.

        Returns:
            True if the snapshot was found and deleted, False otherwise.

        Raises:
            HTTPException: 409 if a full restore of this snapshot is running;
                it still needs the snapshot's files.
        """
        vault_root = self._vault.image_root

        def _delete(session):
            if snapshot_id == self._snapshot_id_being_restored():
                raise HTTPException(
                    status_code=409,
                    detail="This snapshot is being restored. Delete it when the "
                    "restore has ended.",
                )
            cp = session.get(Snapshot, snapshot_id)
            if cp is None:
                return False
            rel_paths = (
                cp.relative_path,
                cp.manifest_relative_path,
                self._hashes_relative_path(cp.manifest_relative_path),
            )
            rel_maps = self._skin_detail_relative_path(cp.manifest_relative_path)
            session.delete(cp)
            session.commit()
            for rel_path in rel_paths:
                try:
                    path = resolve_path_within(vault_root, rel_path)
                except ValueError as exc:
                    logger.warning(
                        "SnapshotService: refusing to remove snapshot file "
                        "outside the vault root (snapshot id=%d, rel_path=%s): %s",
                        snapshot_id,
                        rel_path,
                        exc,
                    )
                    continue
                try:
                    if os.path.exists(path):
                        os.remove(path)
                except Exception as exc:
                    logger.warning(
                        "SnapshotService: could not remove %s: %s", path, exc
                    )
            # After the archive: a delete that is cut short must not leave a
            # whole snapshot without its maps for the next start to list again.
            _remove_snapshot_maps(vault_root, rel_maps)
            return True

        deleted = self._vault.db.run_task(_delete, priority=DBPriority.IMMEDIATE)
        if deleted:
            try:
                from pixlstash.event_types import EventType

                self._vault.emit_event(EventType.SNAPSHOT_DELETED, {"id": snapshot_id})
            except Exception as exc:
                logger.warning(
                    "SnapshotService: failed to emit SNAPSHOT_DELETED: %s", exc
                )
        return deleted

    def rename_snapshot(
        self, snapshot_id: int, label: Optional[str]
    ) -> Optional[Snapshot]:
        """Update the label of an existing snapshot.

        Args:
            snapshot_id: Primary key of the snapshot.
            label: New label string, or None to clear it.

        Returns:
            The updated Snapshot row, or None if not found.
        """

        def _rename(session):
            cp = session.get(Snapshot, snapshot_id)
            if cp is None:
                return None
            cp.label = label
            session.add(cp)
            session.commit()
            session.refresh(cp)
            return cp

        return self._vault.db.run_task(_rename, priority=DBPriority.IMMEDIATE)

    def load_manifest(self, snapshot_id: int) -> dict:
        """Load the JSON manifest sidecar for a snapshot.

        Args:
            snapshot_id: Primary key of the snapshot.

        Returns:
            Parsed manifest dict, or empty dict if not found / unreadable.
        """
        cp = self.get_snapshot(snapshot_id)
        if cp is None:
            return {}
        abs_manifest = os.path.join(self._vault.image_root, cp.manifest_relative_path)
        try:
            with open(abs_manifest, encoding="utf-8") as fh:
                return json.load(fh)
        except Exception as exc:
            logger.warning(
                "SnapshotService: could not read manifest for snapshot %d: %s",
                snapshot_id,
                exc,
            )
            return {}

    @staticmethod
    def _hashes_relative_path(manifest_relative_path: str) -> str:
        """Derive the hash-sidecar path from a snapshot's manifest path.

        ``<uuid>.manifest.json`` → ``<uuid>.hashes.json`` in the same dir.

        Args:
            manifest_relative_path: The snapshot's ``manifest_relative_path``.

        Returns:
            The relative path of the per-picture hash sidecar.
        """
        if manifest_relative_path.endswith(".manifest.json"):
            return manifest_relative_path[: -len(".manifest.json")] + ".hashes.json"
        return manifest_relative_path + ".hashes.json"

    @staticmethod
    def _skin_detail_relative_path(manifest_relative_path: str) -> str:
        """Derive the skin-detail map folder of a snapshot from its manifest path.

        ``<uuid>.manifest.json`` → ``<uuid>.skin_detail`` in the same dir.

        Args:
            manifest_relative_path: The snapshot's ``manifest_relative_path``.

        Returns:
            The relative path of the folder holding the copied freckle maps.
        """
        if manifest_relative_path.endswith(".manifest.json"):
            return manifest_relative_path[: -len(".manifest.json")] + ".skin_detail"
        return manifest_relative_path + ".skin_detail"

    def load_picture_hashes(self, snapshot_id: int) -> dict:
        """Load the per-picture ``{str(id): metadata_hash}`` sidecar.

        Returns an empty dict for legacy snapshots that predate the sidecar
        (the caller then falls back to reading hashes from the snapshot file).

        Args:
            snapshot_id: Primary key of the snapshot.

        Returns:
            Parsed hash map, or empty dict if not found / unreadable.
        """
        cp = self.get_snapshot(snapshot_id)
        if cp is None:
            return {}
        abs_hashes = os.path.join(
            self._vault.image_root,
            self._hashes_relative_path(cp.manifest_relative_path),
        )
        if not os.path.exists(abs_hashes):
            return {}
        try:
            with open(abs_hashes, encoding="utf-8") as fh:
                return json.load(fh)
        except Exception as exc:
            logger.warning(
                "SnapshotService: could not read hash sidecar for snapshot %d: %s",
                snapshot_id,
                exc,
            )
            return {}

    def get_live_schema_version(self) -> str:
        """Return the current alembic head revision of the live database.

        Returns:
            Schema version string, or empty string on failure.
        """
        try:
            from sqlalchemy import text

            return self._vault.db.run_immediate_read_task(
                lambda session: (
                    session.exec(
                        text("SELECT version_num FROM alembic_version LIMIT 1")
                    ).scalar()
                    or ""
                )
            )
        except Exception as exc:
            logger.warning(
                "SnapshotService: could not read live schema version: %s", exc
            )
            return ""

    def snapshot_if_due(self, reason: str = "opportunistic") -> Optional[Snapshot]:
        """Take an opportunistic snapshot if more than OPPORTUNISTIC_MIN_HOURS have passed.

        Only automatic snapshots (DAILY, WEEKLY, MONTHLY, OPPORTUNISTIC) are
        considered when checking timing - MANUAL snapshots are user-curated
        archives and should not suppress the opportunistic schedule.

        Args:
            reason: Short label for logging.

        Returns:
            A new Snapshot if one was created, or None if skipped.
        """
        auto_kinds = {"DAILY", "WEEKLY", "MONTHLY", "OPPORTUNISTIC"}
        auto_snapshots = [s for s in self.list_snapshots() if s.kind in auto_kinds]
        if auto_snapshots:
            last = auto_snapshots[0]
            last_dt = last.created_at
            if last_dt.tzinfo is None:
                last_dt = last_dt.replace(tzinfo=timezone.utc)
            age_hours = (datetime.now(timezone.utc) - last_dt).total_seconds() / 3600
            if age_hours < OPPORTUNISTIC_MIN_HOURS:
                logger.debug(
                    "SnapshotService: opportunistic snapshot skipped "
                    "(last was %.1fh ago, minimum %.1fh)",
                    age_hours,
                    OPPORTUNISTIC_MIN_HOURS,
                )
                return None
        logger.info("SnapshotService: creating opportunistic snapshot (%s)", reason)
        return self.create_snapshot("OPPORTUNISTIC")

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _store_missing_hashes(self) -> None:
        """Compute and store the hash of every picture that has none.

        Bulk edits and upgrades leave ``metadata_hash`` NULL. Storing the
        hashes lets later snapshots and restore previews read them instead of
        hashing the same pictures again. One writer task per batch, so other
        writes run in between. A hash is computed and stored in the same task,
        so it always belongs to the row as it is then.
        """
        db = self._vault.db
        null_ids = db.run_immediate_read_task(
            lambda session: session.exec(
                select(Picture.id).where(Picture.metadata_hash.is_(None))
            ).all()
        )

        def _store_batch(session, picture_ids):
            computed = _compute_picture_metadata_hashes(session, picture_ids)
            if not computed:
                return
            table = Picture.__table__
            session.execute(
                sa_update(table)
                .where(table.c.id == sa_bindparam("_pid"))
                .values(metadata_hash=sa_bindparam("_hash")),
                [{"_pid": pid, "_hash": h} for pid, h in computed.items()],
            )
            session.commit()

        for start in range(0, len(null_ids), _NULL_HASH_BATCH):
            db.run_task(
                _store_batch,
                null_ids[start : start + _NULL_HASH_BATCH],
                priority=DBPriority.IMMEDIATE,
            )

    def _vacuum_into(self, abs_snapshot: str) -> None:
        """Write a clean copy of the live DB to *abs_snapshot* via ``VACUUM INTO``.

        Runs on a dedicated short-lived SQLite connection that is closed in a
        ``finally`` - NOT the writer session's pooled connection.  SQLite keeps
        an OS file handle on the VACUUM INTO *destination* alive on whichever
        connection issued the statement until that connection is closed.  The
        writer session's connection lives in the engine pool for the whole
        process lifetime, so issuing VACUUM INTO on it left the freshly-written
        snapshot file open indefinitely; Windows then refuses to delete it
        (``WinError 32``), which is why ``shutil.rmtree`` of the snapshots dir
        failed in CI.  POSIX allows unlinking an open file, so this only ever
        bit Windows.  A dedicated connection releases the handle immediately on
        ``close()``.

        WAL mode lets the copy read every row committed before it starts while
        other connections keep writing; rows committed later are not in it.

        Args:
            abs_snapshot: Absolute path of the snapshot file to create.
        """
        db_path = self._vault.db._db_path
        escaped = abs_snapshot.replace("'", "''")
        # isolation_level=None keeps the connection in autocommit so VACUUM INTO
        # is not wrapped in an implicit transaction (SQLite forbids VACUUM inside
        # an open transaction).
        conn = sqlite3.connect(db_path, isolation_level=None)
        try:
            conn.execute(f"VACUUM INTO '{escaped}'")
        finally:
            conn.close()

    # Picture columns NULLed before archiving a snapshot. Now EMPTY: the
    # CLIP image/text embeddings and the cheap derived scores used to be
    # stripped (and NULL-reset on restore) to save disk, but that forced a
    # full GPU re-embedding pass on every restore. They are now KEPT inside
    # the snapshot and the whole archive is zstd-compressed instead, so a
    # restore comes back fully populated. Left as a tuple so the stripping
    # loop below stays a no-op rather than special-casing the empty case.
    _STRIP_PICTURE_COLUMNS: tuple[str, ...] = ()

    # Tables whose entire contents are dropped from a snapshot. These are
    # all regenerable / pipeline-state tables - keeping the snapshot's
    # rows would either waste disk on values the workers will recompute
    # (``picturelikeness``) or stomp on the live pipeline's progress
    # tracking when the restore swaps the file in (``picturelikenessqueue``
    # / ``picturelikenessfrontier``).  The full-restore path captures the
    # live queue + frontier before the swap and reinserts a reconciled
    # set after.
    _STRIP_TABLES_DELETE_ALL: tuple[str, ...] = (
        "picturelikeness",
        "picturelikenessqueue",
        "picturelikenessfrontier",
    )

    @classmethod
    def _prepare_snapshot_for_archive(cls, abs_snapshot: str) -> None:
        """Drop live pipeline-state tables from *abs_snapshot* and re-VACUUM.

        Empties the ``picturelikeness`` / ``picturelikenessqueue`` /
        ``picturelikenessfrontier`` tables (live similarity progress that the
        restore path reconstructs from the live DB) and re-VACUUMs to reclaim
        the freed pages. The expensive per-picture blobs (embeddings, face
        features, scores) are intentionally retained - see
        ``_STRIP_PICTURE_COLUMNS``.

        Failure is logged and swallowed: an unprepared snapshot is still
        correct, just larger.  The file is opened with a dedicated connection
        so the writer thread's session isn't disturbed.

        Args:
            abs_snapshot: Absolute path to the freshly-VACUUMed scratch
                snapshot (before compression).
        """
        try:
            conn = sqlite3.connect(abs_snapshot)
        except Exception as exc:
            logger.warning(
                "SnapshotService: could not open snapshot %s for stripping: %s",
                abs_snapshot,
                exc,
            )
            return
        try:
            # Probe existing columns so we never UPDATE a column the
            # snapshot's schema doesn't have (older snapshots restored
            # via the alembic-upgrade path may pre-date some columns).
            cols_present = {
                row[1] for row in conn.execute("PRAGMA table_info(picture)").fetchall()
            }
            null_cols = [c for c in cls._STRIP_PICTURE_COLUMNS if c in cols_present]
            if null_cols:
                set_clause = ", ".join(f"{c} = NULL" for c in null_cols)
                conn.execute(f"UPDATE picture SET {set_clause}")

            # Drop regenerable / pipeline-state tables. Only those that
            # actually exist in this snapshot's schema - older snapshots
            # may pre-date some of them.
            existing_tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            for table_name in cls._STRIP_TABLES_DELETE_ALL:
                if table_name in existing_tables:
                    conn.execute(f"DELETE FROM {table_name}")

            conn.commit()
            # VACUUM reclaims the pages freed by the UPDATEs and DELETEs
            # above. SQLite requires VACUUM outside a transaction; the
            # explicit commit above plus isolation_level reset handle that.
            conn.isolation_level = None
            conn.execute("VACUUM")
        except Exception as exc:
            logger.warning(
                "SnapshotService: failed to strip regenerable blobs from %s: %s",
                abs_snapshot,
                exc,
                exc_info=True,
            )
        finally:
            try:
                conn.close()
            except Exception as exc:
                logger.debug(
                    "SnapshotService: failed to close snapshot connection %s: %s",
                    abs_snapshot,
                    exc,
                    exc_info=True,
                )

    def _build_manifest(self, session) -> tuple[dict, dict]:
        """Build the manifest dict and the per-picture hash map.

        Args:
            session: A session on the scratch copy the archive is made from, so
                the manifest describes the same point in time as the archive.

        Returns:
            ``(manifest, picture_hashes)``. The manifest holds resource counts
            and the id list (written to the ``.manifest.json``); the hash map
            is ``{str(picture_id): metadata_hash}`` (written to the separate
            ``.hashes.json`` sidecar so the list endpoint's manifest reads stay
            lean).
        """
        from sqlalchemy import text

        # Pull id + metadata_hash together. The hash map lets the interactive
        # restore preview and hash-compare read hashes from the sidecar and
        # never decompress the snapshot archive. A row whose hash is still NULL
        # in the copy (edited after ``_store_missing_hashes`` read it) is
        # hashed on the spot, in batches, so the map is complete.
        hash_rows = session.exec(select(Picture.id, Picture.metadata_hash)).all()
        picture_ids: list[int] = [row[0] for row in hash_rows]
        null_ids = [pid for pid, h in hash_rows if h is None]
        computed: dict[int, str] = {}
        for start in range(0, len(null_ids), _NULL_HASH_BATCH):
            computed.update(
                _compute_picture_metadata_hashes(
                    session, null_ids[start : start + _NULL_HASH_BATCH]
                )
            )
        picture_hashes: dict[str, str] = {}
        for pid, h in hash_rows:
            if h is None:
                h = computed.get(pid)
            if h is not None:
                picture_hashes[str(pid)] = h
        picture_set_count = session.exec(select(func.count(PictureSet.id))).one()
        project_count = session.exec(select(func.count(Project.id))).one()
        character_count = session.exec(select(func.count(Character.id))).one()

        # schema_version from alembic_version table
        try:
            result = session.exec(
                text("SELECT version_num FROM alembic_version LIMIT 1")
            )
            schema_version = result.scalar() or ""
        except Exception as exc:
            logger.warning(
                "SnapshotService: failed to read schema_version for manifest: %s",
                exc,
            )
            schema_version = ""

        manifest = {
            "library_uuid": session.exec(select(LibrarySettings.library_uuid)).first(),
            "picture_count": len(picture_ids),
            "picture_ids": picture_ids,
            "picture_set_count": picture_set_count,
            "project_count": project_count,
            "character_count": character_count,
            "schema_version": schema_version,
        }
        return manifest, picture_hashes

    def _snapshot_id_being_restored(self) -> Optional[int]:
        """The snapshot a running full restore reads from, or ``None``.

        The restore takes the skin-detail maps from it after the swap, so it
        must not be removed before that. Ask on the writer thread: a restore
        that starts just after the answer waits there for the removal, then
        finds the archive gone and refuses before it changes anything.

        The id holds for as long as it is needed: the snapshot rows get new ids
        in the clean-up after the swap, and by then the maps are copied.
        """
        job = self._vault.restore_service.get_active_job()
        return job["snapshot_id"] if job else None

    def _apply_gfs_retention(self, now: datetime) -> None:
        """Prune snapshots beyond GFS retention limits.

        Keeps:
        - ``GFS_KEEP_DAILY`` most-recent DAILY snapshots.
        - ``GFS_KEEP_WEEKLY`` most-recent WEEKLY snapshots.
        - ``GFS_KEEP_MONTHLY`` most-recent MONTHLY snapshots.
        - ``GFS_KEEP_OPPORTUNISTIC`` most-recent OPPORTUNISTIC snapshots.
        - All MANUAL snapshots (user-curated; user must delete them manually).
        - The snapshot being restored; a later run removes it as usual.

        Args:
            now: Current UTC datetime (used only for logging).
        """

        def _prune(session):
            in_use = self._snapshot_id_being_restored()
            for kind, keep in (
                ("DAILY", GFS_KEEP_DAILY),
                ("WEEKLY", GFS_KEEP_WEEKLY),
                ("MONTHLY", GFS_KEEP_MONTHLY),
                ("OPPORTUNISTIC", GFS_KEEP_OPPORTUNISTIC),
            ):
                rows = session.exec(
                    select(Snapshot)
                    .where(Snapshot.kind == kind)
                    .order_by(Snapshot.created_at.desc())
                ).all()
                to_delete = [cp for cp in rows[keep:] if cp.id != in_use]
                for cp in to_delete:
                    vault_root = self._vault.image_root
                    _remove_snapshot_maps(
                        vault_root,
                        self._skin_detail_relative_path(cp.manifest_relative_path),
                    )
                    for rel_path in (
                        cp.relative_path,
                        cp.manifest_relative_path,
                        self._hashes_relative_path(cp.manifest_relative_path),
                    ):
                        try:
                            abs_path = resolve_path_within(vault_root, rel_path)
                        except ValueError as exc:
                            logger.warning(
                                "SnapshotService: GFS prune refusing to remove "
                                "a file outside the vault root (snapshot id=%d, "
                                "rel_path=%s): %s",
                                cp.id,
                                rel_path,
                                exc,
                            )
                            continue
                        try:
                            if os.path.exists(abs_path):
                                os.remove(abs_path)
                        except Exception as exc:
                            logger.warning(
                                "SnapshotService: GFS prune could not remove %s: %s",
                                abs_path,
                                exc,
                            )
                    session.delete(cp)
                    logger.info(
                        "SnapshotService: GFS pruned %s snapshot id=%d",
                        kind,
                        cp.id,
                    )
            session.commit()

        self._vault.db.run_task(_prune, priority=DBPriority.IMMEDIATE)
