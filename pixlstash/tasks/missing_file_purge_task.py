import os
from datetime import datetime, timedelta, timezone

from sqlmodel import Session, select

from pixlstash.db_models import Picture
from pixlstash.db_models.picture_move import RETENTION_S, PictureMove
from pixlstash.pixl_logging import get_logger
from pixlstash.services.layout_move_service import repoint_moved_pictures
from pixlstash.services.move_reconciliation_service import (
    record_pending_reviews_in_laid_out_roots,
)
from pixlstash.services.scrapheap_service import (
    file_location_is_unreachable,
    scrapheap_vanished_pictures_in_session,
)
from pixlstash.tasks.base_task import BaseTask, TaskPriority
from pixlstash.utils.image_processing.image_utils import ImageUtils
from pixlstash.utils.sql_chunking import chunked

logger = get_logger(__name__)


class MissingFilePurgeTask(BaseTask):
    """Low-priority task that moves pictures whose files no longer exist to the Scrapheap.

    A picture whose file is absent from a reachable folder, and that PixlStash
    did not move itself, is soft-deleted into the Scrapheap. Its row, tags,
    scores, faces and sets stay until the Scrapheap's retention empties it,
    which writes the ``deleted_file_log`` entry then. A file the owner moved
    out of the library in a file manager reads exactly like a deleted one, so
    nothing here may be permanent.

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
        path_mapper=None,
    ):
        """Initialise the task.

        Args:
            database: The application database instance.
            pictures: Sequence of picture rows returned by the finder (must
                expose ``id``, ``file_path``, and ``pixel_sha`` attributes).
            revoke_removed: ``Vault.revoke_share_links``, called the moment
                pictures are moved to the Scrapheap. A share link does not
                follow a picture into the Scrapheap, and the file is gone.
            reference_folder_roots: ``Vault.reference_folder_roots``, read when
                a file is missing to judge its location (see
                ``file_location_is_unreachable``). Without it only the image
                root counts as a library folder.
            reference_folder_mount_points: ``Vault.reference_folder_mount_points``,
                read with the roots, so a drive mounted below a reference
                folder and unplugged keeps its pictures. Without it no mount
                point is known.
            path_mapper: The ``PathMapper`` from the reference folders' stored
                paths to those of their pictures; see
                :meth:`_repair_moved_pictures`.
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
        self._path_mapper = path_mapper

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
            return {
                "purged": 0,
                "repaired": 0,
                "deferred": 0,
                "scrapheaped_picture_ids": [],
            }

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
        skipped_by_folder: dict[str, int] = {}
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
                folder = os.path.dirname(resolved)
                skipped_by_folder[folder] = skipped_by_folder.get(folder, 0) + 1
                logger.debug(
                    "MissingFilePurgeTask: skipping picture %s at %s - its "
                    "location is unreachable.",
                    pic.id,
                    resolved,
                )
                continue
            reachable.append(pic)
        missing = reachable
        for folder, count in skipped_by_folder.items():
            logger.warning(
                "MissingFilePurgeTask: SKIPPING %d picture(s) in %s - its "
                "location is unreachable (the library folder holding it, "
                "or a link target's folder, is missing or empty, or a "
                "folder on its path cannot be read; unplugged drive, "
                "network share or permissions?). Not purging, because the "
                "files may still exist.",
                count,
                folder,
            )

        if unreachable:
            logger.warning(
                "MissingFilePurgeTask: %s picture(s) in this batch live at "
                "unreachable locations and were left untouched.",
                unreachable,
            )

        repaired = 0
        if repairs:
            repaired = self._db.run_task(
                self._repair_moved_pictures, repairs, image_root, self._path_mapper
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
            # A share that came back between the two looks has the file.
            if not os.path.isfile(resolved):
                still_missing.append(pic)
        missing = still_missing
        if unplugged:
            logger.warning(
                "MissingFilePurgeTask: %s picture(s) in this batch became "
                "unreachable before the purge and were left untouched.",
                unplugged,
            )

        if not missing:
            return {
                "purged": 0,
                "repaired": repaired,
                "deferred": deferred,
                "scrapheaped_picture_ids": [],
            }

        logger.info(
            "MissingFilePurgeTask: found %s missing file(s) in batch of %s - purging.",
            len(missing),
            len(self._pictures),
        )

        purged_ids = self._db.run_task(self._purge_pictures, missing)
        if self._revoke_removed is not None and purged_ids:
            self._revoke_removed("picture", purged_ids)
        # A hold judged the file unreadable; the picture is binned now, and a
        # file that comes back is judged afresh.
        for picture_id in purged_ids:
            self._db.unprocessable_images.discard(picture_id)
        purged = len(purged_ids)
        logger.info(
            "MissingFilePurgeTask: moved %s picture(s) to the Scrapheap.", purged
        )
        return {
            "purged": purged,
            "repaired": repaired,
            "deferred": deferred,
            "scrapheaped_picture_ids": purged_ids,
        }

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
            return [], 0, candidates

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
        return repairs, deferred, still_missing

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
    def _repair_moved_pictures(
        session: Session, repairs: list, image_root, path_mapper
    ) -> int:
        """Repoint each row at the path its file actually reached.

        The journal and the disk were read before this write was queued, and
        the move may have been undone since. So a row is repointed only while
        its move is still recorded. The disk is not read again here, where a
        hung share would hold up every write: whoever puts a file back ends
        its move, and that takes back a repoint written in between.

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
        recorded = {
            (row.picture_id, frozenset((row.old_path, row.new_path)))
            for row in MissingFilePurgeTask._load_move_journal(
                session, [picture_id for picture_id, _, _ in repairs]
            )
        }
        landed: list = []
        came_back: list = []
        for picture_id, new_path, came_back_to_our_source in repairs:
            picture = session.get(Picture, picture_id)
            if picture is None:
                continue
            move = (picture_id, frozenset((picture.file_path, new_path)))
            if move not in recorded:
                logger.info(
                    "MissingFilePurgeTask: leaving picture %s at %s - its move "
                    "to %s ended or was undone in the meantime.",
                    picture_id,
                    picture.file_path,
                    new_path,
                )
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
            landed.append((picture, new_path))
        repoint_moved_pictures(session, landed, path_mapper)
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
        return len(landed)

    @staticmethod
    def _purge_pictures(session: Session, pictures: list) -> list[int]:
        """Move pictures whose files are gone into the Scrapheap.

        The row, its tags, scores, faces and sets stay until the Scrapheap's
        retention empties it, which writes the permanent-deletion ledger then.
        A file moved out of the library in a file manager looks exactly like a
        deleted one, and deleting the row here lost all of it for good. See
        ``scrapheap_vanished_pictures_in_session``.

        *pictures* are the rows as the batch read them, before this write was
        queued. A row another writer has since repointed, such as the
        move-pictures route, may name a live file and is left alone. The next
        pass judges it as it is.

        Returns:
            The ids moved into the Scrapheap.
        """
        return scrapheap_vanished_pictures_in_session(
            session,
            [(pic.id, pic.file_path) for pic in pictures],
            "MissingFilePurgeTask",
        )
