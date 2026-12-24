import os
from datetime import datetime, timedelta, timezone

from sqlmodel import Session, select

from pixlstash.db_models import DeletedFileLog, Picture
from pixlstash.db_models.picture_move import RETENTION_S, PictureMove
from pixlstash.pixl_logging import get_logger
from pixlstash.services.move_reconciliation_service import (
    record_pending_reviews_in_laid_out_roots,
)
from pixlstash.services.scrapheap_service import file_location_is_unreachable
from pixlstash.services.set_lock_service import locked_picture_ids
from pixlstash.tasks.base_task import BaseTask, TaskPriority
from pixlstash.utils.image_processing.image_utils import ImageUtils
from pixlstash.utils.media_files import is_storable_name
from pixlstash.utils.service.source_links import clear_links_to_source_pictures
from pixlstash.utils.sql_chunking import chunked

logger = get_logger(__name__)


class MissingFilePurgeTask(BaseTask):
    """Low-priority task that removes picture records whose files no longer exist.

    For each picture in the batch whose file is absent from the filesystem the
    task:

    1. Inserts a row into ``deleted_file_log`` (if one does not already exist
       for that ``file_path``).
    2. Deletes the picture row from the ``picture`` table.

    The task operates at ``TaskPriority.LOW`` so it never starves active work.
    """

    BATCH_SIZE = 250

    def __init__(
        self,
        database,
        pictures: list,
        revoke_removed=None,
        reference_folder_roots=None,
        reference_folder_mount_points=None,
    ):
        """Initialise the task.

        Args:
            database: The application database instance.
            pictures: Sequence of picture rows returned by the finder (must
                expose ``id``, ``file_path``, and ``pixel_sha`` attributes).
            revoke_removed: ``Vault.revoke_share_links``, called the moment
                pictures are purged, before anything can take their ids.
            reference_folder_roots: ``Vault.reference_folder_roots``, read when
                a file is missing to judge its location (see
                ``file_location_is_unreachable``). Without it only the image
                root counts as a library folder.
            reference_folder_mount_points: ``Vault.reference_folder_mount_points``,
                read with the roots, so a drive mounted below a reference
                folder and unplugged keeps its pictures. Without it no mount
                point is known.
        """
        picture_ids = [p.id for p in (pictures or []) if getattr(p, "id", None)]
        super().__init__(
            task_type="MissingFilePurgeTask",
            params={"picture_ids": picture_ids, "batch_size": len(picture_ids)},
        )
        self._db = database
        self._pictures = pictures or []
        self._revoke_removed = revoke_removed
        self._reference_folder_roots = reference_folder_roots
        self._reference_folder_mount_points = reference_folder_mount_points

    @property
    def priority(self) -> TaskPriority:
        return TaskPriority.LOW

    def _run_task(self):
        image_root = self._db.image_root
        missing = []
        resolved_paths = {}
        for pic in self._pictures:
            if not pic.file_path:
                continue
            try:
                resolved = ImageUtils.resolve_picture_path(image_root, pic.file_path)
                if os.path.isfile(resolved):
                    continue
                resolved_paths[pic.id] = resolved
                missing.append(pic)
            except Exception as exc:
                logger.debug(
                    "MissingFilePurgeTask: could not resolve path for picture %s: %s",
                    pic.id,
                    exc,
                )

        if not missing:
            return {"purged": 0, "repaired": 0, "deferred": 0}

        # PixlStash's own recorded moves come before the location check:
        # moving a reference folder's last file out leaves it empty, which
        # reads as unreachable.
        repairs, deferred, missing = self._separate_our_own_moves(missing)

        roots = (image_root,)
        if self._reference_folder_roots is not None:
            roots += self._reference_folder_roots()
        mounts = ()
        if self._reference_folder_mount_points is not None:
            mounts = self._reference_folder_mount_points()
        unreachable = 0
        reachable = []
        for pic in missing:
            resolved = resolved_paths[pic.id]
            if file_location_is_unreachable(resolved, roots, mounts):
                # The file is absent because its LOCATION is absent - an
                # unmounted reference folder or a dropped network share -
                # not because it was deleted. Purging here would delete a
                # live picture's row AND write file_removed=True, so a later
                # restore would refuse to bring it back: permanent loss of a
                # file that never went anywhere. Skip until the volume is
                # back; the next pass will re-examine it.
                unreachable += 1
                logger.warning(
                    "MissingFilePurgeTask: SKIPPING picture %s - its "
                    "location is unreachable (the library folder holding %s, "
                    "or a link target's folder, is missing or empty, or a "
                    "folder on its path cannot be read; unplugged drive, "
                    "network share or permissions?). Not purging, because the "
                    "file may still exist.",
                    pic.id,
                    resolved,
                )
                continue
            reachable.append(pic)
        missing = reachable

        if unreachable:
            logger.warning(
                "MissingFilePurgeTask: %s picture(s) in this batch live at "
                "unreachable locations and were left untouched.",
                unreachable,
            )

        repaired = 0
        if repairs:
            repaired = self._db.run_task(
                self._repair_moved_pictures, repairs, image_root
            )
            logger.info(
                "MissingFilePurgeTask: repaired %s picture(s) the layout engine "
                "had moved but not finished recording; none were purged.",
                repaired,
            )

        # The purge rests on the file being absent and its location reachable,
        # and either can change after the looks above: a file put back at its
        # path leaves the row unchanged, and a folder unplugged since the
        # location check makes every file in it read as deleted. Both are
        # looked at again just before the write is queued. Here rather than
        # inside the write: a stat on a hung share would hold up every write.
        still_missing = []
        unplugged = 0
        for pic in missing:
            resolved = resolved_paths[pic.id]
            if os.path.isfile(resolved):
                logger.info(
                    "MissingFilePurgeTask: not purging picture %s - its file is "
                    "back at %s.",
                    pic.id,
                    pic.file_path,
                )
                continue
            if file_location_is_unreachable(resolved, roots, mounts):
                unplugged += 1
                continue
            still_missing.append(pic)
        missing = still_missing
        if unplugged:
            logger.warning(
                "MissingFilePurgeTask: %s picture(s) in this batch became "
                "unreachable before the purge and were left untouched.",
                unplugged,
            )

        if not missing:
            return {"purged": 0, "repaired": repaired, "deferred": deferred}

        logger.info(
            "MissingFilePurgeTask: found %s missing file(s) in batch of %s - purging.",
            len(missing),
            len(self._pictures),
        )

        purged_ids = self._db.run_task(self._purge_pictures, missing)
        if self._revoke_removed is not None:
            self._revoke_removed("picture", purged_ids)
        for picture_id in purged_ids:
            self._db.unprocessable_images.discard(picture_id)
        # Nothing else removes a thumbnail once no row names it. A file at the
        # old sibling thumbnail's name stays: it may be another tool's.
        deleted = set(purged_ids)
        for pic in missing:
            if pic.id in deleted:
                ImageUtils.remove_thumbnail(image_root, pic.file_path, sibling=False)
        purged = len(purged_ids)
        logger.info("MissingFilePurgeTask: purged %s picture record(s).", purged)
        return {"purged": purged, "repaired": repaired, "deferred": deferred}

    def _separate_our_own_moves(self, candidates: list):
        """Split off pictures PixlStash moved itself but never finished recording.

        The move engine commits a ``picture_move`` row naming both paths
        **before** it renames anything, precisely so this sweep can tell "the
        owner deleted it" from "we moved it and the process died before the row
        was repointed". Purging the latter is unrecoverable: the picture row
        goes and its tags, sets, faces and score go with it, and the
        ``DeletedFileLog`` written alongside carries ``file_removed=True``,
        which :mod:`full_restore` reads as *never resurrect* - so not even a
        snapshot brings it back.

        **The journal is read in both directions**, because a move has two ends
        and a crash can strand a file at either. A row is a record that this
        file belongs at one of two paths: if the row's *other* end holds a file,
        that is where it is, whether the interrupted operation was the move
        (``old_path`` is the row's, the file is at ``new_path``) or the undo of
        one (``new_path`` is the row's, the file is back at ``old_path``).

        Three outcomes per candidate:

        * a journal row whose other end **is** a file on disk - repaired here,
          the row repointed, nothing lost;
        * a journal row whose other end is not - left alone for a later pass,
          because an operation still in flight must not be read as a deletion.
          The journal expires after ``RETENTION_S``, so this defers rather than
          exempts;
        * no journal row at all - handed back, and purged unless its location
          is unreachable.

        Returns ``(repairs, deferred_count, still_missing)``, each repair a
        ``(picture_id, landed_path, came_back_to_our_source)`` triple - the flag
        says which end of the journal row the file turned up at, which is what
        :meth:`_repair_moved_pictures` needs to know whether Phase 5 is owed a
        review as well as a repoint.
        """
        by_id: dict = {pic.id: pic for pic in candidates if pic.file_path}
        if not by_id:
            return [], 0, candidates

        rows = self._db.run_immediate_read_task(self._load_move_journal, list(by_id))
        if not rows:
            return [], 0, self._without_unstorable_renames(candidates)

        # The far end of the newest move recorded for each picture. Matched on
        # the picture id *and* the path: rows outlive their move by
        # ``RETENTION_S``, and a later picture that reuses the path must not be
        # repointed at wherever the earlier one went.
        other_end: dict = {}
        came_back: set = set()
        stamped: dict = {}
        for row in rows:
            pic = by_id.get(row.picture_id)
            if pic is None:
                continue
            for here, there in (
                (row.old_path, row.new_path),
                (row.new_path, row.old_path),
            ):
                if here != pic.file_path:
                    continue
                if pic.id in stamped and stamped[pic.id] >= row.moved_at:
                    continue
                stamped[pic.id] = row.moved_at
                other_end[pic.id] = there
                # Which end the file is at decides who moved it. At new_path it
                # is our own move finishing; at old_path the file has come back
                # to where we took it from, which the scan would have read as
                # the owner's doing. See _repair_moved_pictures.
                came_back.discard(pic.id)
                if there == row.old_path:
                    came_back.add(pic.id)

        image_root = self._db.image_root
        repairs: list = []
        deferred = 0
        still_missing: list = []
        for pic in candidates:
            landed_path = other_end.get(pic.id)
            if landed_path is None:
                still_missing.append(pic)
                continue
            try:
                landed = ImageUtils.resolve_picture_path(image_root, landed_path)
            except Exception as exc:
                logger.warning(
                    "MissingFilePurgeTask: picture %s at %s has a move journal "
                    "row pointing at %s, which could not be resolved (%s). "
                    "Leaving it alone rather than purging.",
                    pic.id,
                    pic.file_path,
                    landed_path,
                    exc,
                )
                deferred += 1
                continue
            if os.path.isfile(landed):
                repairs.append((pic.id, landed_path, pic.id in came_back))
                continue
            deferred += 1
            logger.warning(
                "MissingFilePurgeTask: SKIPPING picture %s at %s - PixlStash "
                "recorded a move between that path and %s, and neither holds a "
                "file. Not purging: an operation still in flight must not be "
                "read as a deletion. The journal row expires on its own if it "
                "never completes.",
                pic.id,
                pic.file_path,
                landed_path,
            )
        return repairs, deferred, self._without_unstorable_renames(still_missing)

    def _without_unstorable_renames(self, missing: list) -> list:
        """Drop the pictures whose file may still be there under an unstorable name.

        No scan lists such a file (``walk_storable``), so nothing else can tell
        that it, or a folder above it, was renamed and not deleted. A row is kept
        for as long as the nearest folder left of its path holds such a name.
        """
        undecided: dict[str, bool] = {}
        gone: list = []
        for pic in missing:
            path = ImageUtils.resolve_picture_path(self._db.image_root, pic.file_path)
            folder = os.path.dirname(path)
            while not os.path.isdir(folder) and folder != os.path.dirname(folder):
                folder = os.path.dirname(folder)
            if folder not in undecided:
                try:
                    names = os.listdir(folder)
                    undecided[folder] = not all(map(is_storable_name, names))
                except OSError as exc:
                    logger.warning("Could not list %s: %s", folder, exc)
                    undecided[folder] = True
                if undecided[folder]:
                    logger.warning(
                        "Keeping the pictures missing from %s: one of them may be "
                        "a file or folder there with a name that cannot be stored.",
                        folder,
                    )
            if not undecided[folder]:
                gone.append(pic)
        return gone

    @staticmethod
    def _load_move_journal(session: Session, picture_ids: list) -> list:
        """Load unexpired journal rows for any of *picture_ids*."""
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=RETENTION_S)
        rows: list = []
        for chunk in chunked(picture_ids):
            rows.extend(
                session.exec(
                    select(PictureMove)
                    .where(PictureMove.picture_id.in_(list(chunk)))
                    .where(PictureMove.moved_at >= cutoff)
                ).all()
            )
        return rows

    @staticmethod
    def _repair_moved_pictures(session: Session, repairs: list, image_root=None) -> int:
        """Repoint each row at the path its file actually reached.

        **Repointing is only half of what the discovery is worth**, and which
        half depends on the direction. A file found at the journal row's
        ``new_path`` is our own move landing, and the reference-folder scan
        would have claimed that pair as ours and queued nothing - repointing is
        the whole of it.

        A file found back at the row's ``old_path`` is the other case, and the
        journal cannot tell its two causes apart: an undo whose rename landed
        and whose transaction did not, or the owner dragging the file back out
        of the folder PixlStash filed it in. The scan can: ``claim_own_moves``
        matches a pair in one direction only, so it would find the reversed pair
        unclaimed, read it as the owner's, and queue an ``ExternalMoveReview``
        (v1.11 Phase 5). Whichever of the two sweeps notices first used to
        decide whether that ever happened - and once this one has repointed the
        row, the file is where the row says it is, so the next scan sees no move
        to follow and the reconciliation is lost for good. So it is queued here
        too, from the same fact and through the same recorder. A crashed undo
        queues one as well, which is the safe direction: the row is a question
        for the owner, never an applied change, and finishing the undo is what
        it would have asked anyway.
        """
        repaired = 0
        came_back: list = []
        for picture_id, new_path, came_back_to_our_source in repairs:
            picture = session.get(Picture, picture_id)
            if picture is None:
                continue
            logger.info(
                "MissingFilePurgeTask: repointing picture %s from %s to %s - "
                "PixlStash moved this file and did not finish recording it.",
                picture_id,
                picture.file_path,
                new_path,
            )
            if came_back_to_our_source and picture.file_path:
                came_back.append((picture_id, picture.file_path, new_path))
            picture.file_path = new_path
            session.add(picture)
            repaired += 1
        if came_back:
            queued = record_pending_reviews_in_laid_out_roots(
                session, came_back, image_root
            )
            if queued:
                logger.info(
                    "MissingFilePurgeTask: queued %s move(s) for reconciliation - "
                    "the file is back at the path PixlStash moved it from, which "
                    "the folder scan would have read as the owner's own move.",
                    len(queued),
                )
        session.commit()
        return repaired

    @staticmethod
    def _purge_pictures(session: Session, pictures: list) -> list[int]:
        """Delete picture rows and log them to deleted_file_log.

        *pictures* are the rows as the batch read them, before this write was
        queued. A row another writer has since repointed, such as the
        move-pictures route, may name a live file now, so it is neither deleted
        nor logged: the ledger entry would bar its old path from being imported
        again. The next pass judges it as it is.

        Returns:
            The ids of the rows deleted.
        """
        doomed: list[Picture] = []
        now = datetime.now(timezone.utc)
        locked = locked_picture_ids(session, [pic.id for pic in pictures])
        if locked:
            logger.info(
                "MissingFilePurgeTask: keeping %d vanished picture(s) a locked "
                "set holds %s",
                len(locked),
                sorted(locked),
            )

        for pic in pictures:
            if pic.id in locked:
                continue
            db_pic = session.get(Picture, pic.id)
            if db_pic is not None and db_pic.file_path != pic.file_path:
                logger.info(
                    "MissingFilePurgeTask: not purging picture %s - it moved "
                    "from %s to %s after this pass read it.",
                    pic.id,
                    pic.file_path,
                    db_pic.file_path,
                )
                continue
            # Log the deletion only if not already recorded. The path is stored
            # as an opaque hash (path_sha), never in cleartext.
            if pic.file_path:
                path_sha = DeletedFileLog.hash_path(pic.file_path)
                already_logged = session.exec(
                    select(DeletedFileLog).where(DeletedFileLog.path_sha == path_sha)
                ).first()
                if not already_logged:
                    session.add(
                        DeletedFileLog(
                            path_sha=path_sha,
                            pixel_sha=pic.pixel_sha,
                            deleted_at=now,
                            # The file is genuinely gone from disk (that is why
                            # it is being purged), so this is a real permanent
                            # deletion restore must never resurrect.
                            file_removed=True,
                        )
                    )
                elif not already_logged.file_removed:
                    # The path was first logged as file_removed=False (removed
                    # from the library but the file was deliberately kept). The
                    # file has now genuinely vanished, so upgrade the stale flag
                    # to True instead of skipping - the ledger must be truthful,
                    # not merely rely on restore's separate missing-file net.
                    # Only ever raise False -> True; never downgrade.
                    already_logged.file_removed = True
                    session.add(already_logged)

            if db_pic is not None:
                doomed.append(db_pic)

        purged = [int(pic.id) for pic in doomed]
        clear_links_to_source_pictures(session, purged)
        for db_pic in doomed:
            session.delete(db_pic)
        session.commit()
        return purged
