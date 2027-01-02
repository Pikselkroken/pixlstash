"""Removing the picture renders cached under names no version reads any more.

The picture route caches a watermarked or turned render beside a picture in
the library's own folder as ``{stem}{suffix}{ext}``, and takes a new suffix
whenever what its renders hold changes (``image_utils.WATERMARK_CACHE_SUFFIX``).
The renders under the old suffixes are never served again, but stay on disk -
one full-size file per picture and old name, which backups copy too. Deleting a
picture removes only the current names, so this removes the old ones, once per
library.
"""

import os
from typing import Iterable, Optional

from sqlmodel import Session, select

from pixlstash.db_models import Picture
from pixlstash.pixl_logging import get_logger
from pixlstash.server_config_io import RETIRED_RENDER_SWEEP_KEY, persist_server_config
from pixlstash.utils.media_files import SUPPORTED_IMAGE_EXTS
from pixlstash.utils.path_utils import path_is_within

logger = get_logger(__name__)

#: Every suffix the picture route has cached a render under and no longer
#: reads, newest first. A suffix retired from ``image_utils`` belongs here.
RETIRED_RENDER_SUFFIXES = (
    "_watermarked-v6",
    "_watermarked-v5",
    "_watermarked-v4",
    "_watermarked-v3",
    "_oriented-v3",
    "_oriented-v2",
    "_watermarked-v2",
    "_watermarked",
    "_oriented",
)
#: What the route cached renders of: images, but never HEIC, which it
#: transcodes per request.
_RENDERED_EXTS = SUPPORTED_IMAGE_EXTS - {".heic", ".heif"}


def remove_retired_renders(image_root: str, file_paths: Iterable[Optional[str]]) -> int:
    """Delete the retired-name renders beside each picture; count removed.

    Only at the paths the route wrote, beside an image (not HEIC, which the
    route never cached) stored relative to *image_root*: a reference-folder
    picture's path is absolute and nothing was cached beside it, and a stored
    path that leaves *image_root* - lexically or through a symlinked folder -
    is not this library's. A file at a render's name that is itself a picture
    is kept: an older scan indexed renders as pictures, and those rows may
    carry tags and set memberships. Names are compared on resolved folders
    and case-folded, so a row spelled through another case or alias still
    keeps its file. Failures are logged, not raised; the file stays for the
    owner to remove.
    """
    real_root = os.path.realpath(image_root)
    real_dirs: dict[str, str] = {}

    def resolved(path: str) -> str:
        folder = os.path.dirname(path)
        if folder not in real_dirs:
            real_dirs[folder] = os.path.realpath(folder)
        return os.path.join(real_dirs[folder], os.path.basename(path))

    paths = [p for p in file_paths if p]
    pictures = {resolved(os.path.join(image_root, p)).casefold() for p in paths}
    removed = 0
    for file_path in paths:
        if os.path.isabs(file_path):
            continue
        picture = os.path.join(image_root, file_path)
        stem, ext = os.path.splitext(picture)
        if ext.lower() not in _RENDERED_EXTS:
            continue
        if not path_is_within(resolved(picture), real_root):
            continue
        for suffix in RETIRED_RENDER_SUFFIXES:
            render = f"{stem}{suffix}{ext}"
            if resolved(render).casefold() in pictures:
                continue
            if not os.path.isfile(render):
                continue
            try:
                os.remove(render)
                removed += 1
            except OSError as exc:
                logger.warning(
                    "Could not delete the retired cached render %s of %s: %s",
                    render,
                    file_path,
                    exc,
                )
    return removed


def sweep_retired_renders_once(
    db,
    image_root: Optional[str],
    library_uuid: Optional[str],
    server_config: dict,
    server_config_path: Optional[str],
) -> int:
    """Run :func:`remove_retired_renders` over a library the first time it opens.

    Recorded under :data:`RETIRED_RENDER_SWEEP_KEY` in ``server-config.json``
    after the sweep, so a failure retries on the next open. Runs before the
    library's workers start, so no scan indexes a render while it runs. The
    record names the newest retired suffix with the library, so a suffix
    retired later sweeps every library once more; the record it replaces,
    including the plain library id an older build writes, is dropped.

    Returns:
        How many renders were removed.
    """
    if library_uuid is None or not image_root:
        return 0
    mark = f"{library_uuid}:{RETIRED_RENDER_SUFFIXES[0]}"
    done = list(server_config.get(RETIRED_RENDER_SWEEP_KEY) or [])
    if mark in done:
        return 0

    def read(session: Session) -> list[Optional[str]]:
        return list(session.exec(select(Picture.file_path)).all())

    removed = remove_retired_renders(image_root, db.run_immediate_read_task(read))
    prefix = f"{library_uuid}:"
    kept = [d for d in done if d != library_uuid and not str(d).startswith(prefix)]
    server_config[RETIRED_RENDER_SWEEP_KEY] = [*kept, mark]
    if server_config_path:
        persist_server_config(server_config_path, server_config)
    logger.info(
        "Removed %d cached render(s) under retired names in library %s.",
        removed,
        library_uuid,
    )
    return removed
