"""Startup maintenance jobs for the PixlStash server.

Extracted verbatim from ``pixlstash.server`` (Phase 2, §4.1 of the backend
refactor). ``MaintenanceMixin`` provides the two startup housekeeping jobs the
lifespan runs in a worker thread: regenerating missing thumbnails and pruning
picture rows whose source files have disappeared. ``Server`` inherits the mixin,
so the methods keep their original ``self.``-bound call sites unchanged.
"""

import os

from PIL import Image
from sqlmodel import select

from pixlstash.db_models import Picture, VideoCopy
from pixlstash.pixl_logging import get_logger
from pixlstash.services.scrapheap_service import picture_file_is_gone
from pixlstash.services.set_lock_service import locked_picture_ids
from pixlstash.utils.image_processing.ffmpeg_utils import COPY_TMP_PREFIX
from pixlstash.utils.image_processing.image_utils import (
    VIDEO_COPY_DIR,
    VIDEO_COPY_NAME,
    ImageUtils,
)

logger = get_logger(__name__)


class MaintenanceMixin:
    """Startup thumbnail generation and missing-picture cleanup for ``Server``."""

    def _generate_missing_thumbnails(self):
        def fetch_pictures(session):
            return session.exec(select(Picture.id, Picture.file_path)).all()

        rows = self.vault.db.run_immediate_read_task(fetch_pictures)
        if not rows:
            logger.info("No pictures found for thumbnail generation.")
            return

        missing = []
        for row in rows:
            pic_id, file_path = row
            if not file_path:
                continue
            # find_thumbnail moves a pre-#1164 bitmap into .pixlstash-thumbnails
            # as a side effect, so this pass is also the library's migration:
            # nothing is re-rendered for having lived beside its picture.
            if ImageUtils.find_thumbnail(self.vault.image_root, file_path):
                continue
            missing.append((pic_id, file_path))

        total = len(missing)
        if total == 0:
            logger.debug("All thumbnails already exist.")
            return

        logger.info("Generating %s missing thumbnails at startup.", total)
        generated = 0
        skipped = 0
        missing_source_count = 0
        for index, (pic_id, file_path) in enumerate(missing, start=1):
            # Contained: the bitmap is served, so a row pointing outside the
            # library is treated as a missing source and gets none.
            resolved = self.vault.library_picture_path(file_path)
            if not resolved or not os.path.exists(resolved):
                missing_source_count += 1
                skipped += 1
                logger.warning(
                    "Missing source file for thumbnail generation: %s", resolved
                )
                if (
                    missing_source_count == 1
                    and not self.DEFAULT_CLEANUP_MISSING_PICTURES
                ):
                    logger.info(
                        "Startup cleanup tip: run with '--cleanup-missing-pictures' "
                        "to remove stale picture records that point to missing files."
                    )
                continue
            img = ImageUtils.load_image_or_video(resolved)
            if img is None:
                skipped += 1
                logger.warning(
                    "Failed to load image for thumbnail generation: %s", resolved
                )
                continue
            if not isinstance(img, Image.Image):
                img = Image.fromarray(img)
            thumbnail_bytes = ImageUtils.generate_thumbnail_bytes(img)
            if not thumbnail_bytes:
                skipped += 1
                logger.warning(
                    "Failed to generate thumbnail bytes for picture %s", pic_id
                )
                continue
            saved = ImageUtils.write_thumbnail_bytes(
                self.vault.image_root, file_path, thumbnail_bytes
            )
            if saved:
                generated += 1
            else:
                skipped += 1
                logger.warning("Failed to persist thumbnail for picture %s", pic_id)
            if index % 250 == 0:
                logger.info("Thumbnail generation progress: %s/%s", index, total)

        logger.info(
            "Thumbnail generation completed: %s generated, %s skipped (%s missing source files).",
            generated,
            skipped,
            missing_source_count,
        )

    def _cleanup_missing_pictures(self):
        def fetch_pictures(session):
            return session.exec(select(Picture.id, Picture.file_path)).all()

        rows = self.vault.db.run_immediate_read_task(fetch_pictures)
        if not rows:
            logger.info("No pictures found for startup missing-file cleanup.")
            return

        roots = (self.vault.image_root, *self.vault.reference_folder_roots())
        missing_ids = []
        for row in rows:
            pic_id, file_path = row
            resolved = None
            if file_path:
                resolved = ImageUtils.resolve_picture_path(
                    self.vault.image_root, file_path
                )
            if not resolved or picture_file_is_gone(resolved, roots):
                missing_ids.append(pic_id)

        if not missing_ids:
            logger.info("Startup missing-file cleanup found no stale picture records.")
            return

        def delete_rows(session, ids: list[int]):
            locked = locked_picture_ids(session, ids)
            if locked:
                logger.info(
                    "Startup missing-file cleanup: keeping %s picture record(s) a "
                    "locked set holds %s",
                    len(locked),
                    sorted(locked),
                )
            if len(locked) < len(ids):
                logger.warning(
                    "Startup missing-file cleanup removing %s stale picture records.",
                    len(ids) - len(locked),
                )
            deleted = []
            pictures = session.exec(select(Picture).where(Picture.id.in_(ids))).all()
            for pic in pictures:
                if pic.id in locked:
                    continue
                session.delete(pic)
                deleted.append((pic.id, pic.file_path))
            session.commit()
            return deleted

        deleted = self.vault.db.run_task(delete_rows, missing_ids)
        self.vault.revoke_share_links("picture", [pic_id for pic_id, _ in deleted])

        # Only the deleted rows' thumbnails: a kept row's file is gone, so its
        # thumbnail could not be rendered again.
        thumbnails_removed = 0
        for _pic_id, rel_path in deleted:
            if rel_path:
                thumbnails_removed += ImageUtils.remove_thumbnail(
                    self.vault.image_root, rel_path
                )

        logger.info(
            "Startup missing-file cleanup completed: %s records removed, %s orphan thumbnails removed.",
            len(deleted),
            thumbnails_removed,
        )

    def _sweep_video_copies(self):
        """Remove unfinished copies and copy files no ``video_copy`` row owns.

        A copy interrupted by a crash leaves its temp file, and a picture
        deleted by any path other than the purge (missing-file cleanup, a
        reference folder removed or rescanned, a full restore) loses its row by
        cascade but not its file. Only those two name shapes are touched. A
        failure is logged, never raised: start-up must not stop over a cache.
        """
        folder = os.path.join(self.vault.image_root, VIDEO_COPY_DIR)
        try:
            if not os.path.isdir(folder):
                return
            owned = {
                f"{picture_id}.mp4"
                for picture_id in self.vault.db.run_immediate_read_task(
                    lambda session: session.exec(select(VideoCopy.picture_id)).all()
                )
            }
            leftovers = [
                name
                for name in os.listdir(folder)
                if name.startswith(COPY_TMP_PREFIX)
                or (VIDEO_COPY_NAME.match(name) and name not in owned)
            ]
        except Exception as exc:
            logger.warning(
                "Could not sweep the video copies in %s; leftovers stay until the "
                "next start: %s",
                folder,
                exc,
                exc_info=True,
            )
            return
        for name in leftovers:
            path = os.path.join(folder, name)
            try:
                os.remove(path)
                logger.info("Removed a leftover video copy file %s", path)
            except OSError as exc:
                logger.warning("Could not remove leftover video copy %s: %s", path, exc)
