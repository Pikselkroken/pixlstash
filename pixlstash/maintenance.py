"""Startup maintenance jobs for the PixlStash server.

Extracted verbatim from ``pixlstash.server`` (Phase 2, §4.1 of the backend
refactor). ``MaintenanceMixin`` provides the startup housekeeping jobs the
lifespan runs in a worker thread: pruning picture rows whose source files have
disappeared and sweeping leftover video copies and import staging folders.
``Server`` inherits the mixin, so the methods keep their original
``self.``-bound call sites unchanged.
"""

import os
import re
import shutil
import time

from sqlmodel import select

from pixlstash.db_models import Picture, VideoCopy
from pixlstash.pixl_logging import get_logger
from pixlstash.services.layout_move_service import pictures_at_renders
from pixlstash.services.scrapheap_service import (
    picture_file_is_gone,
    unstorable_rename_check,
)
from pixlstash.services.set_lock_service import locked_picture_ids
from pixlstash.utils.image_processing.ffmpeg_utils import COPY_TMP_PREFIX
from pixlstash.utils.image_processing.image_utils import (
    VIDEO_COPY_DIR,
    VIDEO_COPY_NAME,
    ImageUtils,
)
from pixlstash.utils.service.scope_table import scope_id_subquery
from pixlstash.utils.service.source_links import clear_links_to_source_pictures

logger = get_logger(__name__)

# An upload session's folder under ``<image_root>/.staging`` is named by its id.
_STAGING_ID = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
)
# A committed import reads its files without writing the folder while it
# waits and runs, and nothing bounds how long that takes, so the cutoff is set
# far past any real import rather than derived from one.
_STAGING_LEFTOVER_MAX_AGE_SECONDS = 7 * 24 * 60 * 60


class MaintenanceMixin:
    """Startup missing-picture cleanup and leftover sweeps for ``Server``."""

    def _cleanup_missing_pictures(self):
        def fetch_pictures(session):
            return session.exec(select(Picture.id, Picture.file_path)).all()

        rows = self.vault.db.run_immediate_read_task(fetch_pictures)
        if not rows:
            logger.info("No pictures found for startup missing-file cleanup.")
            return

        roots = (self.vault.image_root, *self.vault.reference_folder_roots())
        mounts = self.vault.reference_folder_mount_points()
        missing = []
        for row in rows:
            pic_id, file_path = row
            resolved = None
            if file_path:
                resolved = ImageUtils.resolve_picture_path(
                    self.vault.image_root, file_path
                )
            if not resolved or picture_file_is_gone(resolved, roots, mounts):
                missing.append((pic_id, file_path, resolved))

        may_be_renamed = unstorable_rename_check(roots, mounts)
        missing = [m for m in missing if not (m[2] and may_be_renamed(m[2]))]
        missing_ids = [pic_id for pic_id, _, _ in missing]
        missing_paths = [file_path for _, file_path, _ in missing]
        if not missing_ids:
            logger.info("Startup missing-file cleanup found no stale picture records.")
            return

        # A file at a render's name may be a picture the owner renamed there,
        # and stays. Read before the rows go: one holding a dropped picture's
        # bytes is such a rename, made while the server was stopped.
        pictures = self.vault.db.run_immediate_read_task(
            pictures_at_renders, self.vault.image_root, missing_paths
        )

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
            clear_links_to_source_pictures(session, set(ids) - locked)
            deleted = []
            stale_ids = scope_id_subquery(session, ids, name="_pixlstash_cleanup_ids")
            pictures = session.exec(
                select(Picture).where(Picture.id.in_(stale_ids))
            ).all()
            for pic in pictures:
                if pic.id in locked:
                    continue
                session.delete(pic)
                deleted.append((pic.id, pic.file_path))
            session.commit()
            return deleted

        deleted = self.vault.db.run_task(delete_rows, missing_ids)
        self.vault.revoke_share_links("picture", [pic_id for pic_id, _ in deleted])
        for pic_id, _ in deleted:
            self.vault.db.unprocessable_images.discard(pic_id)

        # Only the deleted rows' thumbnails: a kept row's file is gone, so its
        # thumbnail could not be rendered again.
        thumbnails_removed = 0
        for _pic_id, rel_path in deleted:
            if rel_path:
                thumbnails_removed += ImageUtils.remove_thumbnail(
                    self.vault.image_root,
                    rel_path,
                    lambda stored: stored.casefold() in pictures,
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

    def _sweep_staging_leftovers(self):
        """Remove upload staging folders a stopped server left behind.

        A session's folder is removed through that server's record of it, which
        a restart loses. Nothing stops a second server from working on the same
        library, so only folders untouched for
        ``_STAGING_LEFTOVER_MAX_AGE_SECONDS`` go. A failure is logged, never
        raised.
        """
        root = os.path.join(self.vault.image_root, ".staging")
        # A sweep that deletes must not follow a link out of the library.
        if os.path.islink(root):
            logger.warning("Not sweeping import staging %s: it is a link", root)
            return
        try:
            entries = list(os.scandir(root))
        except FileNotFoundError:
            return
        except OSError as exc:
            logger.warning("Could not list import staging in %s: %s", root, exc)
            return
        cutoff = time.time() - _STAGING_LEFTOVER_MAX_AGE_SECONDS
        for entry in entries:
            if not _STAGING_ID.fullmatch(entry.name):
                continue
            try:
                if not entry.is_dir(follow_symlinks=False):
                    continue
                if entry.stat(follow_symlinks=False).st_mtime >= cutoff:
                    continue
                shutil.rmtree(entry.path)
            except OSError as exc:
                logger.warning(
                    "Could not remove import staging %s: %s", entry.path, exc
                )
                continue
            logger.info("Removed import staging %s left by an earlier run", entry.path)
