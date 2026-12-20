"""Taking a library back down to PixlStash 2.0.4.

Every build migrates the library forward on open, and 2.0.4 then refuses it
("last opened by a newer PixlStash"). This runs the newer migrations'
``downgrade()`` so 2.0.4 opens it again. The new features' data goes with them:
that is what a downgrade is.

The target is fixed at 2.0.4, the last release that refuses every library newer
than itself. Later releases are meant to open newer libraries as they are, so
they are never a target.

The server side, closing the library first and never reopening it, is
:meth:`LibrarySwitchService.downgrade_active_library`.
"""

import contextlib
import os
import re
import sqlite3
import time
from typing import Optional

from alembic import command

from pixlstash.pixl_logging import get_logger
from pixlstash.services.restore.schema_upgrade import (
    _ALEMBIC_UPGRADE_LOCK,
    _alembic_config,
)
from pixlstash.utils.sqlite_uri import sqlite_file_uri, sqlite_url

logger = get_logger(__name__)

# The release a library is taken down to, and the head of
# pixlstash/migrations/versions at its tag. Fixed: see the module docstring.
# tests/test_library_switch.py checks the revision is in this tree.
LAST_RELEASE = "2.0.4"
LAST_RELEASE_REVISION = "0147_add_picture_set_building"

# "2.1.0", "2.1.0.dev.4", "2.1.0-dev.4", "2.0.4rc1": the release part leads.
_RELEASE = re.compile(r"^(\d+)\.(\d+)\.(\d+)")


def downgrade_target(version: str) -> Optional[str]:
    """The release a library can be taken down to from *version*, or None.

    Any build of a version after 2.0.4 has one, final or not. 2.0.4 itself, an
    rc of it, and an unreadable version have nothing to undo.
    """
    match = _RELEASE.match(version or "")
    if not match:
        return None
    building = tuple(int(part) for part in match.groups())
    last = tuple(int(part) for part in LAST_RELEASE.split("."))
    return LAST_RELEASE if building > last else None


def downgrade_vault_file(vault_path: str) -> str:
    """Back up the closed vault at *vault_path*, then migrate it down.

    The caller must have closed every connection to it. The backup is a
    consistent copy beside the vault, taken with SQLite's backup API, so it
    holds what the WAL held too.

    Returns:
        The backup's path.
    """
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = f"{vault_path}.before-downgrade-to-{LAST_RELEASE}-{stamp}"
    # sqlite3.connect opens an existing file and backup() overwrites it: two
    # tries in one second would lose the first copy.
    if os.path.exists(backup):
        raise FileExistsError(f"A backup is already at {backup}; try again.")
    try:
        with (
            contextlib.closing(
                sqlite3.connect(sqlite_file_uri(vault_path, read_only=True), uri=True)
            ) as source,
            contextlib.closing(sqlite3.connect(backup)) as target,
        ):
            source.backup(target)
    except Exception:
        # A half-written copy must not sit there looking like the backup. The
        # check above means this call created it, so it is ours to remove.
        logger.exception("Could not back up %s to %s", vault_path, backup)
        try:
            if os.path.exists(backup):
                os.remove(backup)
        except OSError:
            logger.exception("Could not remove the partial backup %s", backup)
        raise
    logger.info("Backed up %s to %s before downgrading it", vault_path, backup)

    config = _alembic_config(sqlite_url(vault_path))
    with _ALEMBIC_UPGRADE_LOCK:
        command.downgrade(config, LAST_RELEASE_REVISION)
    logger.info(
        "Downgraded %s to %s for PixlStash %s",
        vault_path,
        LAST_RELEASE_REVISION,
        LAST_RELEASE,
    )
    return os.path.abspath(backup)
