"""The library registry: create, attach, detach, list, and activate.

A *library* is what a vault already is: a folder holding ``vault.db`` and its
images. The registry records which of them this installation knows about and
which one is active. It never writes into a library it did not create, and it
never reads a library's identity tables: a folder copied in from elsewhere may
carry someone else's ``user``/``usertoken`` rows, and those must stay inert.

Every write here is a single short transaction (see
:class:`pixlstash.hub.db.HubDatabase`), and the two structural invariants -
one registration per path, at most one active library - are enforced by unique
indexes rather than by check-then-write logic, so a concurrent CLI and server
cannot interleave their way past them.
"""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import shutil
import sqlite3
import threading
import uuid as uuid_module
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from pixlstash.hub.db import HubDatabase
from pixlstash.startup_permissions import mkdir_private
from pixlstash.pixl_logging import get_logger
from pixlstash.utils.path_utils import plain_path
from pixlstash.utils.reference_folder_validator import validate_reference_folder_path
from pixlstash.trusted_sqlite import (
    TrustedSQLiteLocationError,
    checked_read_connection,
)

logger = get_logger(__name__)

VAULT_FILENAME = "vault.db"

#: What a library's database is called while its first import is still running.
#:
#: A folder holds ``vault.db`` only once the owner's answer took - a brand new
#: empty library, or a first import that finished - so an import the owner
#: aborts, or one a crash interrupts, leaves the folder exactly as PixlStash
#: found it. Hidden, because the import walk and the library-root scan prune
#: dot-entries, so the file can never be mistaken for content.
TEMP_VAULT_FILENAME = ".vault.db.importing"

#: Name of the library a discarded import lands on.
SCRATCH_LIBRARY_NAME = "PixlStash"

#: Everything PixlStash itself writes into a library's folder, beside the
#: database, that is not one of the owner's pictures.
#:
#: Two callers need it and neither can reach the other's module: the discard
#: (`library_switch_service`) and the start-up sweep (`hub.bootstrap`), which
#: import each other's neighbours. It lives here for the same reason
#: :data:`VAULT_FILENAME` does - these are the names PixlStash puts in a folder
#: it was pointed at, and "the folder is exactly as we found it" is a claim
#: about this list being complete.
#:
#: ``.pixlstash-thumbnails`` is spelled out rather than imported from
#: ``image_utils``: that module pulls in OpenCV and PIL, and this one is on the
#: CLI's and start-up's path. A test asserts the two agree.
LIBRARY_MADE_ENTRIES = (
    "snapshots",
    "tmp",
    ".pixlstash-thumbnails",
    ".ref_thumbs",
    ".staging",
)


def library_made_entries_present(folder: str) -> tuple[str, ...]:
    """The :data:`LIBRARY_MADE_ENTRIES` already in *folder*, before an import.

    A folder that was a library once (a restored backup, a vault the owner
    deleted by hand) still holds its old ``snapshots/`` and thumbnail caches.
    Those are not this import's to delete when it is abandoned, so the names
    present at the start are recorded and kept.
    """
    return tuple(
        name
        for name in LIBRARY_MADE_ENTRIES
        if os.path.lexists(os.path.join(folder, name))
    )


def owns_pending_import_folder(library: Library) -> bool:
    """Whether *library*'s folder is one its own first import is still building.

    The proof is the temporary database that import writes: a pending row whose
    folder holds that file, at a path that passes the reference-folder check.
    A row carried in by a restored archive can name any folder, but it cannot
    put a file there, so an unfinished-import row without its database is not
    evidence that the folder was ever a library PixlStash made.
    """
    if not library.pending_import_at:
        return False
    if validate_reference_folder_path(library.path) is not None:
        return False
    return os.path.isfile(library.vault_path)


def remove_library_made_entries(library: Library) -> None:
    """Delete what an abandoned first import wrote into its folder.

    Named entries only, never a sweep of whatever looks generated - this runs
    on a folder full of the owner's pictures, and a symlink one of these names
    points at is left alone. Entries that were there before the import began
    are kept, and so is everything when that was never recorded. Callers run
    this before they remove the temporary database, since that database is the
    proof :func:`owns_pending_import_folder` looks for.
    """
    if not owns_pending_import_folder(library):
        logger.warning(
            "Not removing PixlStash's folders from %s: no temporary database "
            "from this library's own first import is in it, so the folder is "
            "not one this import made.",
            library.path,
        )
        return
    if library.pending_import_kept is None:
        logger.warning(
            "Not removing PixlStash's folders from %s: which of them were there "
            "before its import began was not recorded, so none is assumed ours.",
            library.path,
        )
        return
    for name in LIBRARY_MADE_ENTRIES:
        if name in library.pending_import_kept:
            continue
        path = os.path.join(library.path, name)
        if not os.path.isdir(path) or os.path.islink(path):
            continue
        try:
            shutil.rmtree(path)
        except OSError as exc:
            logger.warning("Could not remove %s: %s", path, exc)


# Every registry read selects the same columns, in the order
# :meth:`LibraryRegistry._row_to_library` expects.
_LIBRARY_COLUMNS = (
    "id, uuid, vault_uuid, settings_salt, identity_migration_state, name, path, created_at, attached_at, "
    "detached_at, attached, is_active, notes, pending_import_at, pending_import_kept"
)

# Tables every PixlStash vault has. ``alembic_version`` proves it went through
# our migration lineage; ``picture`` proves it is a vault rather than some other
# PixlStash-managed SQLite file. Checked read-only, without importing the ORM.
_VAULT_MARKER_TABLES = ("alembic_version", "picture")

# A vault written before PixlStash adopted Alembic has no ``alembic_version``,
# so the lineage has to be recognised from the schema itself. This is the
# ``0001_baseline`` table set minus the tables a later migration added, and
# ``VaultDatabase`` already knows what to do with such a file: it stamps the
# baseline and upgrades it to head (see ``database.py``'s "Existing database
# without Alembic version table" branch). Refusing it here would make that
# branch unreachable for every library the hub owns, which is what turned an
# upgradable December-2025 vault into a backend that exited during first-run
# setup. The set is deliberately wide: one stray table named ``picture`` must
# still not be mistaken for a library.
_LEGACY_VAULT_MARKER_TABLES = (
    "picture",
    "character",
    "face",
    "tag",
    "quality",
    "metadata",
    "pictureset",
)


class LibraryError(RuntimeError):
    """Base class for registry errors that carry a user-facing message."""


class NotAVaultError(LibraryError):
    """The folder does not contain a usable ``vault.db``."""


class UntrustedVaultError(LibraryError, TrustedSQLiteLocationError):
    """The vault failed the location checks every vault open runs.

    Both a registry error, so attach and relocate report it like any other
    refusal, and a ``TrustedSQLiteLocationError``, so start-up reports it the
    way the guarded open itself would. Deliberately not a ``NotAVaultError``:
    that one can lead to the offer to start the library over, and a vault
    PixlStash will not trust is not a vault that is gone.
    """


class LibraryExistsError(LibraryError):
    """The path or name is already registered."""


class LibraryNotFoundError(LibraryError):
    """No registered library matches the given name or id."""


class ActiveLibraryError(LibraryError):
    """The operation is refused because the library is the active one."""


class ForeignLibraryError(LibraryError):
    """The folder holds a library, but not the one that was asked for."""


class LibraryOverlapError(LibraryError):
    """The folder overlaps a registered library's watch or reference folder."""


#: Held across the overlap check and the write for every registration a library
#: folder and a watch or reference folder can collide on (#1223): the library
#: verbs here and the watch and reference folder routes. Without it two
#: requests each pass the other's check and both write. In-process only: a CLI
#: process racing a running server is not serialised.
FOLDER_OVERLAP_LOCK = threading.RLock()


def new_library_uuid() -> str:
    """Return a fresh identity for a library.

    A random (version 4) UUID, minted here and never taken from a vault. See
    the note on the ``library`` table in :mod:`pixlstash.hub.schema` for why an
    integer id cannot serve this purpose.
    """
    return str(uuid_module.uuid4())


@dataclass(frozen=True)
class Library:
    """One row of the registry, plus reachability resolved at read time."""

    id: int
    uuid: str
    name: str
    path: str
    created_at: str
    attached_at: str
    is_active: bool
    vault_uuid: Optional[str] = None
    settings_salt: Optional[str] = None
    identity_migration_state: str = "not_required"
    attached: bool = True
    detached_at: Optional[str] = None
    notes: Optional[str] = None
    pending_import_at: Optional[str] = None
    #: The :data:`LIBRARY_MADE_ENTRIES` the folder already held when its first
    #: import began, which an abandoned import must not delete. None when that
    #: was not recorded (a row older than the record), which keeps them all.
    pending_import_kept: Optional[tuple[str, ...]] = None

    @property
    def vault_filename(self) -> str:
        """What this library's database file is called right now.

        The temporary name until its first import finishes; ``vault.db``
        thereafter, and for every library that was not made by an import.
        """
        return TEMP_VAULT_FILENAME if self.pending_import_at else VAULT_FILENAME

    @property
    def vault_path(self) -> str:
        """Path of this library's database file."""
        return os.path.join(self.path, self.vault_filename)

    @property
    def is_reachable(self) -> bool:
        """True when the folder and its vault file are present right now.

        Resolved on every read rather than stored: an external drive is
        unplugged and replugged without anything telling the registry.
        """
        return os.path.isfile(self.vault_path)


def resolve_path(folder: str) -> str:
    """Return the absolute, symlink-resolved path used as a library's identity.

    Symlinks are resolved so that two registrations pointing at the same folder
    through different links collide on the unique index instead of quietly
    becoming two libraries over one vault.
    """
    return os.path.realpath(os.path.abspath(os.path.expanduser(folder)))


def validate_vault_folder(folder: str, *, filename: str = VAULT_FILENAME) -> str:
    """Check that *folder* holds a usable vault and return its database path.

    Opened read-only and inspected through ``sqlite_master`` only: this must not
    migrate, write to, or otherwise touch a foreign vault, and it must not read
    its identity tables.

    "Usable" means a vault ``VaultDatabase`` can open, which includes a
    pre-Alembic one it will stamp and upgrade - see
    :data:`_LEGACY_VAULT_MARKER_TABLES`.

    Args:
        filename: The database file to check, for a library whose first import
            has not finished and whose database is therefore still under
            :data:`TEMP_VAULT_FILENAME`. Defaults to the permanent name.

    Raises:
        NotAVaultError: No folder, no database file, unreadable, or missing the
            marker tables.
    """
    if not os.path.isdir(folder):
        raise NotAVaultError(f"{folder} is not a folder.")

    vault_path = os.path.join(folder, filename)
    if not os.path.isfile(vault_path):
        raise NotAVaultError(
            f"No {filename} in {folder}. Pick the folder that contains "
            f"it, or use `create` to start an empty library."
        )

    try:
        with checked_read_connection(vault_path) as conn:
            try:
                rows = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            except sqlite3.Error as exc:
                logger.error(
                    "Could not read the schema of vault %s: %s", vault_path, exc
                )
                raise NotAVaultError(
                    f"{vault_path} is not a readable SQLite database: {exc}"
                ) from exc
    except TrustedSQLiteLocationError as exc:
        logger.error("Vault %s failed the location checks: %s", vault_path, exc)
        raise UntrustedVaultError(str(exc)) from exc
    except sqlite3.Error as exc:
        logger.error("Could not open vault %s read-only: %s", vault_path, exc)
        raise NotAVaultError(f"{vault_path} could not be opened: {exc}") from exc

    tables = {row[0] for row in rows}
    missing = [table for table in _VAULT_MARKER_TABLES if table not in tables]
    if missing:
        legacy_missing = [
            table for table in _LEGACY_VAULT_MARKER_TABLES if table not in tables
        ]
        if legacy_missing:
            # Both sets, not just the modern one. A database holding nothing
            # but a `picture` table is missing only `alembic_version` by the
            # modern reckoning, and saying so alone reads as "an old vault we
            # could upgrade" - the opposite of the truth. The reason is
            # surfaced verbatim by the recovery dialog, so it has to carry
            # which of the two it failed to be.
            raise NotAVaultError(
                f"{vault_path} does not look like a PixlStash vault (missing "
                f"{', '.join(missing)}), and not a pre-Alembic one either "
                f"(missing {', '.join(legacy_missing)})."
            )
        logger.info(
            "%s is a PixlStash vault from before Alembic (no alembic_version); "
            "it will be stamped at the baseline and upgraded when it is opened.",
            vault_path,
        )

    return vault_path


def read_vault_uuid(folder: str) -> Optional[str]:
    """Return the fingerprint a library carries, or None if it has none.

    Read from the vault's ``library_settings`` row, read-only, and treated as a
    fingerprint rather than an identity: it decides whether re-attaching a path
    revives the previous registration, and it is never referenced by a token and
    never trusted for authorization. A library folder can arrive from anyone, so
    a value found here must not be able to claim an identity that tokens on this
    machine are already stamped with.

    Returns None for a vault written before fingerprints existed, or one whose
    ``library_settings`` table is absent, which the caller treats as "cannot
    tell" rather than as a mismatch.
    """
    vault_path = os.path.join(folder, VAULT_FILENAME)
    if not os.path.isfile(vault_path):
        return None
    try:
        with checked_read_connection(vault_path) as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            if "library_settings" not in tables:
                return None
            row = conn.execute("SELECT library_uuid FROM library_settings").fetchone()
            return row[0] if row and row[0] else None
    except TrustedSQLiteLocationError as exc:
        logger.warning(
            "Not reading the fingerprint of %s, which failed the location checks: %s",
            vault_path,
            exc,
        )
        return None
    except sqlite3.Error as exc:
        logger.warning("Could not read the fingerprint of %s: %s", vault_path, exc)
        return None


def read_vault_folder_roots(folder: str) -> list[str]:
    """The watch (import) and reference folders the library at *folder* records.

    Read-only, straight from the vault file, so the answer covers every
    registered library rather than only the one the server has open.

    Returns:
        The folders as stored; empty when the folder holds no vault file (an
        unplugged drive) or one that is not a database, neither of which
        anything can be reading right now.

    Raises:
        LibraryError: The vault could not be read just now (locked, busy). This
            list is a blocklist, so "could not read" must refuse, not permit.
    """
    vault_path = next(
        (
            path
            for path in (
                os.path.join(folder, VAULT_FILENAME),
                os.path.join(folder, TEMP_VAULT_FILENAME),
            )
            if os.path.isfile(path)
        ),
        None,
    )
    if vault_path is None:
        return []
    try:
        with checked_read_connection(vault_path) as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            return [
                row[0]
                for table in ("import_folder", "reference_folder")
                if table in tables
                for row in conn.execute(f"SELECT folder FROM {table}")
                if row[0]
            ]
    except TrustedSQLiteLocationError as exc:
        # The same reasoning as a non-database below: a vault that fails the
        # checks every open runs cannot be opened, so nothing is watching or
        # scanning its folders, and one such folder must not block every add.
        logger.warning(
            "Ignoring the watch and reference folders of %s, which failed the "
            "location checks: %s",
            vault_path,
            exc,
        )
        return []
    except sqlite3.OperationalError as exc:
        # Locked, busy, unreadable right now: the vault may be perfectly good
        # and in use, so its folders are unknown rather than absent.
        logger.warning(
            "Could not read the watch and reference folders of %s: %s",
            vault_path,
            exc,
        )
        raise LibraryError(
            f"Could not read the watch and reference folders of the library at "
            f"{folder}, so this folder cannot be shown to be outside them. Try "
            "again in a moment."
        ) from exc
    except sqlite3.DatabaseError as exc:
        # Not a database at all: PixlStash cannot open this library either, so
        # nothing is watching or scanning its folders. Refusing here would let
        # one broken folder block every library add.
        logger.warning(
            "Ignoring the watch and reference folders of %s, which is not a "
            "readable database: %s",
            vault_path,
            exc,
        )
        return []


def _fingerprints_match(library: Library, observed: Optional[str]) -> bool:
    """True when a re-attached folder is provably the library we saw before.

    Without a recorded fingerprint, two folders still qualify. One carries none
    either (a library from before this existed), so path is the only evidence
    available and the previous behaviour stands. The other carries the library's
    own uuid: only this hub issues that value, and opening a vault stamps it
    before the hub records it, so an open that failed in between leaves exactly
    this. Any other absence or mismatch means the folder changed in a way we
    cannot vouch for, and is decisive.
    """
    if library.vault_uuid is None:
        return observed is None or observed == library.uuid
    return observed == library.vault_uuid


class LibraryRegistry:
    """Registry operations over an open :class:`HubDatabase`."""

    def __init__(self, hub: HubDatabase):
        """Bind the registry to *hub*; the caller owns the hub's lifetime."""
        self._hub = hub

    @property
    def hub_path(self) -> str:
        """Filesystem path of the hub this registry reads."""
        return self._hub.path

    def list_libraries(
        self,
        *,
        include_detached: bool = False,
        include_pending_import: bool = True,
    ) -> list[Library]:
        """Return the attached libraries, active first, then by name.

        Args:
            include_detached: Also return rows kept only so their uuid and
                tokens survive a detach. Off by default: a detached library is
                not part of this installation as far as the UI and the CLI are
                concerned.
            include_pending_import: Return libraries whose first import has not
                finished. **On by default, and deliberately**: most callers ask
                this question to decide whether a folder is spoken for -
                :meth:`overlapping`, the folder inspection behind
                ``POST /libraries``, the library-roots containment check - and
                a pending library's folder is as spoken for as any other. Only
                what the owner is *shown* passes False, because a library that
                does not exist yet is not one they can pick.
        """
        clauses = [] if include_detached else ["attached = 1"]
        if not include_pending_import:
            clauses.append("pending_import_at IS NULL")
        where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
        rows = self._hub.fetchall(
            f"SELECT {_LIBRARY_COLUMNS} FROM library {where}"
            "ORDER BY is_active DESC, name COLLATE NOCASE"
        )
        return [self._row_to_library(row) for row in rows]

    def active_library(self) -> Optional[Library]:
        """Return the active library, or None when the registry is empty."""
        row = self._hub.fetchone(
            f"SELECT {_LIBRARY_COLUMNS} FROM library WHERE is_active = 1"
        )
        return self._row_to_library(row) if row else None

    def by_uuid(self, library_uuid: str) -> Optional[Library]:
        """Return the library with this uuid, attached or not, else None.

        The lookup every caller outside the hub should use: a uuid names one
        library for the life of the installation, where an integer id does not.
        """
        row = self._hub.fetchone(
            f"SELECT {_LIBRARY_COLUMNS} FROM library WHERE uuid = ?",
            (library_uuid,),
        )
        return self._row_to_library(row) if row else None

    def get(self, name_or_id: str | int) -> Library:
        """Return the library matching an id or an exact (case-insensitive) name.

        Raises:
            LibraryNotFoundError: Nothing matches, or a name matches more than
                one library (which the unique-name rule should prevent, but a
                hub edited by hand can still present it).
        """
        row = None
        # isascii: "²" passes isdigit() but not int().
        if isinstance(name_or_id, int) or (
            str(name_or_id).isascii() and str(name_or_id).isdigit()
        ):
            row = self._hub.fetchone(
                f"SELECT {_LIBRARY_COLUMNS} FROM library WHERE id = ?",
                (int(name_or_id),),
            )

        if row is None:
            row = self._hub.fetchone(
                f"SELECT {_LIBRARY_COLUMNS} FROM library WHERE uuid = ?",
                (str(name_or_id),),
            )

        if row is None:
            rows = self._hub.fetchall(
                f"SELECT {_LIBRARY_COLUMNS} FROM library "
                "WHERE name = ? COLLATE NOCASE AND attached = 1",
                (str(name_or_id),),
            )
            if len(rows) > 1:
                raise LibraryNotFoundError(
                    f'"{name_or_id}" matches {len(rows)} libraries; use the id '
                    "from `list` instead."
                )
            row = rows[0] if rows else None

        if row is None:
            raise LibraryNotFoundError(f'No library named or numbered "{name_or_id}".')
        return self._row_to_library(row)

    def _refuse_duplicate_name(
        self,
        cleaned: str,
        *,
        except_id: int | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> None:
        """Refuse a name another attached library already answers to.

        ``library.uuid`` and ``library.path`` carry unique indexes; ``name`` does
        not, so the ``sqlite3.IntegrityError`` that :meth:`rename` and
        :meth:`_register` catch can never fire for a name and both documented
        their ``LibraryExistsError`` for one anyway. Two libraries sharing a name
        is not cosmetic: :meth:`get` refuses a name that matches more than one
        row, so every CLI verb that takes a name stops working for both of them
        the moment the second is registered.

        Checked here rather than at each caller so the GUI and the CLI refuse
        alike, and left as a check rather than a new unique index because a hub
        written before this could already hold a duplicate, and a migration that
        cannot build its index fails a startup instead of a rename.

        Args:
            cleaned: The stripped name about to be written.
            except_id: A row allowed to hold the name already - the one being
                renamed, or revived into it.
            conn: An open transaction to read through.
                :meth:`~pixlstash.hub.db.HubDatabase.transaction` opens
                ``BEGIN IMMEDIATE``, so a check issued on the same connection as
                the write that follows is atomic against another process, where
                the same check on its own connection is check-then-write and two
                concurrent adds of one name both pass. Every caller that is
                about to write passes it. The exception is :meth:`create`'s early
                call, which exists to fail *before* a vault is built and is
                deliberately advisory - the authoritative check runs later,
                inside :meth:`_register`'s own transaction.

        Raises:
            LibraryExistsError: Another attached library has that name.
        """
        sql = "SELECT id FROM library WHERE name = ? COLLATE NOCASE AND attached = 1"
        rows = (
            conn.execute(sql, (cleaned,)).fetchall()
            if conn is not None
            else self._hub.fetchall(sql, (cleaned,))
        )
        if any(int(row[0]) != except_id for row in rows):
            raise LibraryExistsError(f'Another library is already named "{cleaned}".')

    def overlapping(self, path: str) -> list[Library]:
        """Return registered libraries that contain, or sit inside, *path*.

        Not an error: nested libraries are legal and sometimes deliberate. The
        caller warns, because two libraries sharing files will eventually fight
        over sidecars and deletes.
        """
        resolved = resolve_path(path)
        overlaps = []
        for library in self.list_libraries():
            if resolved == library.path:
                continue
            if _is_within(resolved, library.path) or _is_within(library.path, resolved):
                overlaps.append(library)
        return overlaps

    def refuse_overlapping_watch_or_reference_folder(self, folder: str) -> None:
        """Refuse *folder* when it equals, sits inside or contains a watch or
        reference folder of any registered library, detached included (#1223).

        A watch folder imports everything below it and a reference folder scans
        it, so a library there would have its pictures imported, or deleted
        after import, by another subsystem.

        Raises:
            LibraryOverlapError: It overlaps one; the message names the library.
            LibraryError: A library's vault could not be read.
        """
        resolved = os.path.normcase(resolve_path(folder))
        for library in self.list_libraries(include_detached=True):
            for root in read_vault_folder_roots(library.path):
                other = os.path.normcase(resolve_path(root))
                if _is_within(resolved, other) or _is_within(other, resolved):
                    raise LibraryOverlapError(
                        "This folder overlaps a watch or reference folder of "
                        f'the library "{library.name}". A library cannot sit '
                        "inside one of those, or contain one. Choose another "
                        "folder, or remove that watch or reference folder first."
                    )

    @contextlib.contextmanager
    def _folder_overlap_guard(self, folder: str, enabled: bool):
        """Hold :data:`FOLDER_OVERLAP_LOCK` and refuse an overlap, when *enabled*.

        Off only for the verbs no person aims: start-up registering its own
        library, the scratch library a discard lands on, and a restore putting
        back what an archive held. A refusal there wedges boot or a discard.
        """
        if not enabled:
            yield
            return
        with FOLDER_OVERLAP_LOCK:
            self.refuse_overlapping_watch_or_reference_folder(folder)
            yield

    def attach(
        self,
        folder: str,
        name: str | None = None,
        *,
        unique_name: bool = True,
        check_folder_overlap: bool = True,
    ) -> Library:
        """Register an existing library folder.

        Validates that the folder holds a vault, then records it. Any
        ``user``/``user_token`` rows inside that vault are ignored, by never
        being read: a library copied in from elsewhere must not import
        somebody's credentials.

        Args:
            unique_name: Refuse a name another attached library holds. True for
                every verb a person types a name at. False only for start-up,
                which is `register_pending`'s rule and applies here for the same
                reason: `bootstrap._register_first_library` reaches this method
                with the hardcoded ``"Library 1"`` whenever the folder already
                holds a vault, and does not catch `LibraryExistsError`. A
                duplicate label is a nuisance; a server that will not boot
                because of one is not.

        Raises:
            NotAVaultError: The folder is not a vault.
            LibraryExistsError: The path is already registered, or the name is
                and *unique_name* is set.
            LibraryOverlapError: The folder overlaps a registered library's watch
                or reference folder (skipped when *check_folder_overlap* is off).
        """
        with self._folder_overlap_guard(folder, check_folder_overlap):
            resolved = resolve_path(folder)
            validate_vault_folder(resolved)
            return self._register(
                resolved, name or os.path.basename(resolved), unique_name=unique_name
            )

    def register_pending(
        self,
        folder: str,
        name: str | None = None,
        *,
        pending_import: bool = False,
    ) -> Library:
        """Register a folder whose vault does not exist yet.

        Startup-only. On a fresh install the server is about to create the vault
        moments later, so requiring one here would be a chicken-and-egg failure.
        Everything else goes through :meth:`attach` or :meth:`create`, both of
        which insist on a real vault.

        Args:
            pending_import: The folder already holds pictures the owner has not
                answered for, so the vault about to be created goes under
                :data:`TEMP_VAULT_FILENAME`. The desktop's first run reaches
                this path rather than ``POST /libraries``: it writes the chosen
                folder into ``server-config.json`` and lets start-up register
                it, so without this the whole temporary-vault rule would apply
                to Settings and not to first run.
        """
        resolved = resolve_path(folder)
        return self._register(
            resolved,
            name or os.path.basename(resolved),
            pending_import=pending_import,
            # Start-up registers before the vault exists, so nothing of ours
            # is in the folder yet.
            kept=library_made_entries_present(resolved),
            # Start-up must not die on a name. `bootstrap._register_first_library`
            # passes the hardcoded "Library 1" and does not catch
            # LibraryExistsError, so refusing here would turn a duplicate label -
            # a nuisance - into a server that will not boot.
            unique_name=False,
        )

    def create(
        self,
        folder: str,
        name: str | None = None,
        *,
        pending_import: bool = False,
        check_folder_overlap: bool = True,
    ) -> Library:
        """Create a folder, initialise a fresh vault in it, and register it.

        The vault is built by the same code the server runs at startup, so a
        created library is indistinguishable from one the server made.

        Args:
            pending_import: Build the vault under :data:`TEMP_VAULT_FILENAME`
                and mark the row pending, for a library that only exists if a
                first import finishes. The folder gets no ``vault.db`` until
                :meth:`finish_pending_import` renames it there, so an aborted
                import leaves nothing behind.

        Raises:
            LibraryExistsError: The path or name is already registered, or the
                folder already holds a vault (use ``attach``).
            LibraryOverlapError: The folder overlaps a registered library's watch
                or reference folder (skipped when *check_folder_overlap* is off).
        """
        with self._folder_overlap_guard(folder, check_folder_overlap):
            resolved = resolve_path(folder)
            filename = TEMP_VAULT_FILENAME if pending_import else VAULT_FILENAME
            vault_path = os.path.join(resolved, filename)
            if os.path.exists(os.path.join(resolved, VAULT_FILENAME)):
                raise LibraryExistsError(
                    f"{resolved} already contains a {VAULT_FILENAME}. Use `attach` "
                    "to register it."
                )
            # Either an import running right now - a second process, the CLI - or
            # one that died without its row, which the startup sweep clears. Refuse
            # rather than open it: this registry cannot tell the two apart, and the
            # live one is holding that file.
            if os.path.exists(vault_path):
                raise LibraryExistsError(
                    f"{resolved} is already being imported, or holds a {filename} "
                    "left by an import that did not finish."
                )

            # Before anything is written. `_register` would refuse the name at the
            # end anyway, but by then the vault exists, and a refused `create` that
            # leaves a vault behind turns the folder into an `attach` case the owner
            # never asked for.
            cleaned = (name or "").strip() or os.path.basename(resolved)
            self._refuse_duplicate_name(cleaned)
            # Before the vault opens: opening it creates `snapshots/` and `tmp/`.
            kept = library_made_entries_present(resolved)

            # Every MISSING component 0700, not only the leaf (W21: makedirs'
            # mode stops at the leaf, so a deep new path left 0775 intermediates
            # under umask 002 and the guarded open refused them). Existing
            # directories keep their modes: `POST /libraries` starts a library in a
            # folder of pictures the owner already had, and narrowing that folder to
            # 0700 behind their back takes read access away from every other account
            # and every other program that had it. Nothing needs it - the vault file
            # itself is created 0600, and `TrustedSQLiteLocation` refuses only a
            # group/world-*writable* directory, which the startup permission scan
            # offers to repair with the owner's consent (`startup_permissions.py`).
            # `mkdir(mode=0o700)` is not raised by a umask, so what this call
            # creates is 0700 without a chmod after it.
            mkdir_private(Path(resolved))

            # Local import: pulls in the ORM and the image stack (numpy, PIL), which
            # `list`, `attach` and `detach` have no use for. Importing it at module
            # scope would make every CLI invocation pay for the one verb that needs
            # it. Sanctioned by CLAUDE.md's startup-time exception.
            from pixlstash.database import VaultDatabase

            logger.info("Initialising a new vault at %s", vault_path)
            vault = VaultDatabase(vault_path)
            try:
                registered = self._register(
                    resolved, cleaned, pending_import=pending_import, kept=kept
                )
            finally:
                vault.close()
            return registered

    def finish_pending_import(self, name_or_id: str | int) -> Library:
        """Clear the pending mark: this library's first import finished.

        Called by the promotion, *after* the database file has been renamed onto
        :data:`VAULT_FILENAME`. In that order, because :attr:`Library.vault_path`
        reads the mark to decide which file it means: clearing it first would
        point every reader at a ``vault.db`` that does not exist yet.
        """
        library = self.get(name_or_id)
        with self._hub.transaction() as conn:
            conn.execute(
                "UPDATE library SET pending_import_at = NULL WHERE id = ?",
                (library.id,),
            )
        logger.info(
            "Library %s (id=%d) finished its first import", library.name, library.id
        )
        return self.get(library.id)

    def record_legacy_preparation(
        self, resolved_path: str, payload_digest: str, name: str = "Library 1"
    ) -> Library:
        """Atomically register a legacy vault and its explicit migration intent.

        This is the sole registry path that may create ``pending`` identity
        migration state. The owner recheck, optional registry insertion, and
        operation insertion are one serialization point across CLI and server
        processes, because :meth:`~pixlstash.hub.db.HubDatabase.transaction`
        opens with ``BEGIN IMMEDIATE``. This method used to issue that itself,
        which was correct and is now redundant: the guarantee moved into
        ``transaction()`` so that every caller gets it rather than the three
        that remembered to ask.
        """
        cleaned = name.strip() or os.path.basename(resolved_path)
        fingerprint = read_vault_uuid(resolved_path)
        now = datetime.now(timezone.utc).isoformat()
        try:
            with self._hub.transaction() as conn:
                row = conn.execute(
                    f"SELECT {_LIBRARY_COLUMNS} FROM library WHERE path = ?",
                    (resolved_path,),
                ).fetchone()
                library = self._row_to_library(row) if row is not None else None
                if library is not None:
                    operation = conn.execute(
                        "SELECT state FROM identity_migration_operation "
                        "WHERE library_uuid = ?",
                        (library.uuid,),
                    ).fetchone()
                    if operation is not None and operation[0] != "pending":
                        raise LibraryError(
                            f"Legacy migration is already {operation[0]}; "
                            "refusing to reauthorize it."
                        )

                if conn.execute("SELECT COUNT(*) FROM user").fetchone()[0]:
                    raise LibraryError(
                        "The hub already has an owner; refusing legacy import."
                    )

                if library is None:
                    library_uuid = new_library_uuid()
                    conn.execute(
                        "INSERT INTO library_uuid_issued "
                        "(uuid, issued_at, first_path) VALUES (?, ?, ?)",
                        (library_uuid, now, resolved_path),
                    )
                    first_library = (
                        conn.execute(
                            "SELECT COUNT(*) FROM library WHERE attached = 1"
                        ).fetchone()[0]
                        == 0
                    )
                    cursor = conn.execute(
                        "INSERT INTO library (uuid, vault_uuid, settings_salt, "
                        "identity_migration_state, name, path, created_at, "
                        "attached_at, is_active) VALUES (?, ?, ?, 'pending', ?, "
                        "?, ?, ?, ?)",
                        (
                            library_uuid,
                            fingerprint,
                            secrets.token_hex(16),
                            cleaned,
                            resolved_path,
                            now,
                            now,
                            1 if first_library else 0,
                        ),
                    )
                    library_id = int(cursor.lastrowid)
                else:
                    library_id = library.id
                    library_uuid = library.uuid
                    conn.execute(
                        "UPDATE library SET identity_migration_state='pending' "
                        "WHERE id=?",
                        (library_id,),
                    )

                conn.execute(
                    "INSERT INTO identity_migration_operation "
                    "(library_uuid, source_path, payload_digest, state) "
                    "VALUES (?, ?, ?, 'pending') "
                    "ON CONFLICT(library_uuid) DO UPDATE SET "
                    "source_path=excluded.source_path, "
                    "payload_digest=excluded.payload_digest",
                    (library_uuid, resolved_path, payload_digest),
                )
        except sqlite3.IntegrityError as exc:
            raise LibraryExistsError(
                f'Could not register {resolved_path} as "{cleaned}": the path '
                "or name is already in the registry."
            ) from exc
        return self.get(library_id)

    def detach(self, name_or_id: str | int, *, allow_active: bool = False) -> Library:
        """Deregister a library. Files and share links are never destroyed.

        Clears the ``attached`` flag rather than deleting the row, so the
        library's uuid and every token stamped with it survive. A detached
        library cannot be active, so those tokens are inert until the same
        folder is attached again, at which point they work once more. Deleting
        the row instead would silently revoke share links the owner had handed
        out, from a verb documented as "no files are removed".

        Args:
            allow_active: Detach it even though it is the active library, which
                leaves no library active. For start-up alone, taking back the
                registration of a first library that would not open.

        Raises:
            ActiveLibraryError: It is the active library and *allow_active* is
                False.
            LibraryNotFoundError: Nothing matches.
        """
        library = self.get(name_or_id)
        if library.is_active and not allow_active:
            raise ActiveLibraryError(
                f'Cannot detach "{library.name}": it is the active library.\n'
                "Switch to another library in Settings (or, with the server "
                "stopped, change the active library), then detach. No files "
                "have been changed."
            )
        with self._hub.transaction() as conn:
            conn.execute(
                "UPDATE library SET attached = 0, is_active = 0, detached_at = ? "
                "WHERE id = ?",
                (datetime.now(timezone.utc).isoformat(), library.id),
            )
        logger.info(
            "Detached library %s (uuid=%s); files at %s untouched, %d token(s) "
            "kept and inert",
            library.name,
            library.uuid,
            library.path,
            self._token_count(library.uuid),
        )
        return self.by_uuid(library.uuid)

    def scratch_folder(self) -> str:
        """Where a session goes when the folder it was using is given back.

        Beside **this** hub, because the scratch library is the app's and not
        the owner's: a discard has just handed their folder back, and landing
        them in another folder of theirs would be picking one for them. Derived
        from the hub in use rather than from the platform default, so a hub in
        a temporary directory - a test, a second install - gets its own scratch
        folder instead of reaching into the real one.

        It is also the server's default ``image_root``, so on most installs
        this is the library start-up already made and nothing new appears.
        """
        return os.path.join(os.path.dirname(self.hub_path), "images")

    def forget(
        self, name_or_id: str | int, *, allow_active: bool = False
    ) -> tuple[str, ...]:
        """Delete a registration outright, for a library that never existed.

        The counterpart to :meth:`detach`, which keeps the row precisely so an
        attached-again folder revives its uuid and share links. There is
        nothing here to revive: a discarded first import was never a library,
        and a revived row would come back still pending.

        It can hold tokens and the record of an identity import all the same:
        a token can be made while a first import runs, and a restore forgets
        the other libraries of the archived hub. They go too. The owner may
        have revoked an archived token since the backup was made. A token that
        covers every library stays, moved to one that is still registered.

        The uuid is not reused - ``library_uuid_issued`` keeps every one this
        hub ever minted - so a later library in the same folder gets a new
        identity, which is what it is.

        Args:
            allow_active: Forget it even though it is marked active. For the
                start-up sweep alone, which runs before any vault is opened -
                and where the active row is exactly what needs forgetting,
                because the desktop's first run makes the folder it asked about
                the active library before the owner has answered.

        Returns:
            The ``public_id`` of each token that went with it. A running server
            hands them to ``AuthService.end_tokens``.

        Raises:
            ActiveLibraryError: It is the active library and *allow_active* is
                False. Move off it first; deleting the row underneath an open
                vault would leave the server serving a library it cannot name.
        """
        library = self.get(name_or_id)
        if library.is_active and not allow_active:
            raise ActiveLibraryError(
                f'Cannot forget "{library.name}": it is the active library.'
            )
        with self._hub.transaction() as conn:
            # Its ghosts go with it: nothing could ever cover them again, and a
            # registration that no longer exists cannot be erased by name.
            conn.execute(
                "DELETE FROM workflow_picture_ghost WHERE library_uuid = ?",
                (library.uuid,),
            )
            # And its instances, the prompts and parameters, for the same reason.
            conn.execute(
                "DELETE FROM workflow_recipe_instance WHERE library_uuid = ?",
                (library.uuid,),
            )
            # And its workflow setups, whose Fixed inputs name its pictures by
            # content hash.
            conn.execute(
                "DELETE FROM workflow_picture_input WHERE library_uuid = ?",
                (library.uuid,),
            )
            # And its hidden overrides, workflows, sets and models alike: they name
            # nothing this library can reach once its registration is gone.
            conn.execute(
                "DELETE FROM workflow_group_hidden WHERE library_uuid = ?",
                (library.uuid,),
            )
            conn.execute(
                "DELETE FROM workflow_set_hidden WHERE library_uuid = ?",
                (library.uuid,),
            )
            conn.execute(
                "DELETE FROM model_hidden WHERE library_uuid = ?",
                (library.uuid,),
            )
            # And its tokens. One that covers every library still works in the
            # others, so it moves to the active one. The conditions are those of
            # `auth.token_follows_active_library`: a share link carrying the flag
            # must not be widened to a library its ids were not made for.
            heir = conn.execute(
                "SELECT uuid FROM library WHERE id != ? "
                "ORDER BY is_active DESC, id LIMIT 1",
                (library.id,),
            ).fetchone()
            if heir is not None:
                conn.execute(
                    "UPDATE usertoken SET library_uuid = ? "
                    "WHERE library_uuid = ? AND all_libraries = 1 "
                    "AND resource_type IS NULL "
                    "AND (bound_address IS NULL OR scope = 'COMFYUI')",
                    (heir["uuid"], library.uuid),
                )
            ended = tuple(
                row["public_id"]
                for row in conn.execute(
                    "SELECT public_id FROM usertoken "
                    "WHERE library_uuid = ? AND public_id IS NOT NULL",
                    (library.uuid,),
                )
            )
            conn.execute(
                "DELETE FROM usertoken WHERE library_uuid = ?", (library.uuid,)
            )
            conn.execute(
                "DELETE FROM identity_migration_operation WHERE library_uuid = ?",
                (library.uuid,),
            )
            conn.execute("DELETE FROM library WHERE id = ?", (library.id,))
        logger.info("Forgot the registration for %s at %s", library.name, library.path)
        return ended

    def set_active(self, name_or_id: str | int) -> Library:
        """Mark a library active and every other inactive, atomically.

        Both statements share one transaction because the partial unique index
        forbids a moment with two active rows; clearing first and setting second
        inside the same transaction is the only ordering that satisfies it.
        A detached library is attached again: the active one always is.
        """
        library = self.get(name_or_id)
        with self._hub.transaction() as conn:
            conn.execute("UPDATE library SET is_active = 0 WHERE is_active = 1")
            conn.execute(
                "UPDATE library SET is_active = 1, attached = 1, detached_at = NULL "
                "WHERE id = ?",
                (library.id,),
            )
        logger.info("Active library is now %s (id=%d)", library.name, library.id)
        return self.get(library.id)

    def relocate(
        self,
        name_or_id: str | int,
        new_folder: str,
        *,
        check_folder_overlap: bool = True,
        require_same_library: bool = False,
    ) -> Library:
        """Point an existing library at a folder that has moved.

        The registration keeps its uuid, so every token stamped with it keeps
        working. This is the supported way to move a library: detaching and
        attaching at the new path would mint a new identity and leave the old
        share links inert.

        Args:
            require_same_library: Refuse unless the vault at the new folder
                carries this library's fingerprint. For "I found it" - the
                desktop's recovery screen - where a different library picked by
                mistake must not take over this one's share links. Without it a
                mismatch is only logged, because an explicit move by somebody
                at a terminal may be deliberate.

        Raises:
            NotAVaultError: The new folder does not hold a vault.
            ForeignLibraryError: *require_same_library* and the vault there is
                a different library (or carries no fingerprint).
            LibraryExistsError: Another library is registered at that path.
            LibraryOverlapError: The folder overlaps a registered library's watch
                or reference folder (skipped when *check_folder_overlap* is off).
        """
        with self._folder_overlap_guard(new_folder, check_folder_overlap):
            library = self.get(name_or_id)
            resolved = resolve_path(new_folder)
            validate_vault_folder(resolved)

            clash = self._find_by_path(resolved)
            if clash is not None and clash.id != library.id:
                raise LibraryExistsError(
                    f'{resolved} is already registered as "{clash.name}".'
                )

            fingerprint = read_vault_uuid(resolved)
            matches = _fingerprints_match(library, fingerprint)
            if require_same_library and not matches:
                logger.warning(
                    "Refused to relocate %s to %s: the library there carries "
                    "fingerprint %s, expected %s.",
                    library.name,
                    resolved,
                    fingerprint,
                    library.vault_uuid,
                )
                raise ForeignLibraryError(
                    f'{resolved} holds a different library, not "{library.name}". '
                    "Nothing was changed."
                )
            if not matches:
                logger.warning(
                    "Relocating %s to %s, where the library carries a different "
                    "fingerprint (%s, expected %s). Proceeding because the move was "
                    "explicit, but the tokens stamped for this library will now "
                    "serve the content at the new path.",
                    library.name,
                    resolved,
                    fingerprint,
                    library.vault_uuid,
                )

            with self._hub.transaction() as conn:
                conn.execute(
                    "UPDATE library SET path = ?, vault_uuid = COALESCE(?, vault_uuid) "
                    "WHERE id = ?",
                    (resolved, fingerprint, library.id),
                )
            logger.info(
                "Library %s (uuid=%s) moved from %s to %s",
                library.name,
                library.uuid,
                library.path,
                resolved,
            )
            return self.get(library.id)

    def rename(self, name_or_id: str | int, new_name: str) -> Library:
        """Change a library's label.

        Raises:
            LibraryExistsError: Another library already has that name.
        """
        library = self.get(name_or_id)
        cleaned = new_name.strip()
        if not cleaned:
            raise LibraryError("A library name cannot be empty.")
        try:
            with self._hub.transaction() as conn:
                self._refuse_duplicate_name(cleaned, except_id=library.id, conn=conn)
                conn.execute(
                    "UPDATE library SET name = ? WHERE id = ?", (cleaned, library.id)
                )
        except sqlite3.IntegrityError as exc:
            raise LibraryExistsError(
                f'Another library is already named "{cleaned}".'
            ) from exc
        return self.get(library.id)

    def _register(
        self,
        resolved_path: str,
        name: str,
        *,
        identity_migration_state: str = "not_required",
        recovered_uuid: str | None = None,
        unique_name: bool = True,
        pending_import: bool = False,
        kept: tuple[str, ...] = (),
    ) -> Library:
        """Register a library, reviving a previously detached row when it fits.

        A row kept by :meth:`detach` is revived only when the folder now at that
        path is provably the *same* library: its vault fingerprint matches the
        one recorded, or neither has one (a library that predates fingerprints).
        Otherwise the old row is left detached and a new identity is minted, so
        share links can never come back pointing at content they were not issued
        for.

        Args:
            unique_name: Refuse a name another attached library holds. True for
                every verb a person types a name at. False only for
                :meth:`register_pending`, whose caller is start-up: a duplicate
                name is a nuisance there and a failed boot is not, so the
                start-up path records what it was given.
            kept: With *pending_import*, the entries an abandoned import must
                leave in the folder (:func:`library_made_entries_present`).
        """
        cleaned = name.strip() or os.path.basename(resolved_path)
        fingerprint = read_vault_uuid(resolved_path)
        existing = self._find_by_path(resolved_path)

        if existing is not None and existing.attached:
            raise LibraryExistsError(
                f'{resolved_path} is already registered as "{existing.name}".'
            )

        if existing is not None:
            if _fingerprints_match(existing, fingerprint):
                return self._revive(
                    existing,
                    cleaned,
                    fingerprint,
                    unique_name,
                    pending_import=pending_import,
                    kept=kept,
                )
            # Before the UPDATE below, not after. That UPDATE commits, and it
            # renames the detached row's path to something `_find_by_path` can
            # never match again - so a refusal after it would strand that row's
            # uuid and every share token stamped with it, which is exactly what
            # `detach` promises cannot happen.
            #
            # Gated on the flag like every other call, or `unique_name=False`
            # would be a promise this branch quietly breaks: start-up would
            # still die on a name here (#1096 review). Nothing is stranded by
            # skipping it - with no name check anywhere in the call there is no
            # refusal left to land after the commit.
            if unique_name:
                self._refuse_duplicate_name(cleaned)
            logger.warning(
                "A different library now sits at %s (fingerprint %s, expected "
                "%s). Registering it as new; the detached library keeps its "
                "identity and its tokens stay inert.",
                resolved_path,
                fingerprint,
                existing.vault_uuid,
            )
            # Free the path for the new row: the old one keeps its uuid (and so
            # its tokens), but a path is unique in the registry.
            with self._hub.transaction() as conn:
                conn.execute(
                    "UPDATE library SET path = ? WHERE id = ?",
                    (f"{existing.path}#detached-{existing.uuid}", existing.id),
                )

        if unique_name:
            self._refuse_duplicate_name(cleaned)

        now = datetime.now(timezone.utc).isoformat()
        first_library = not self.list_libraries()
        library_uuid = (
            self._record_recovered_uuid(recovered_uuid, resolved_path, now)
            if recovered_uuid
            else self._mint_uuid(resolved_path, now)
        )

        try:
            with self._hub.transaction() as conn:
                # The authoritative one: BEGIN IMMEDIATE is held from here to
                # the INSERT, so two processes adding the same name cannot both
                # pass. The call above is the cheap early refusal.
                if unique_name:
                    self._refuse_duplicate_name(cleaned, conn=conn)
                cursor = conn.execute(
                    "INSERT INTO library (uuid, vault_uuid, settings_salt, "
                    "identity_migration_state, name, path, created_at, "
                    "attached_at, is_active, pending_import_at, pending_import_kept) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        library_uuid,
                        fingerprint,
                        # Keys the settings fingerprint this library stores. Minted
                        # here and never written into the library, which is what
                        # keeps that fingerprint meaningless to anyone holding only
                        # the folder (see hub/schema.py).
                        secrets.token_hex(16),
                        identity_migration_state,
                        cleaned,
                        resolved_path,
                        now,
                        now,
                        1 if first_library else 0,
                        now if pending_import else None,
                        json.dumps(list(kept)) if pending_import else None,
                    ),
                )
                library_id = int(cursor.lastrowid)
        except sqlite3.IntegrityError as exc:
            # The unique indexes, not a check-then-write race: another process
            # may have registered this path or name between the check above and
            # here.
            logger.warning(
                "Registering %s as %s violated a hub uniqueness constraint: %s",
                resolved_path,
                cleaned,
                exc,
            )
            raise LibraryExistsError(
                f'Could not register {resolved_path} as "{cleaned}": the path '
                "or name is already in the registry."
            ) from exc

        logger.info(
            "Registered library %s (uuid=%s) at %s%s",
            cleaned,
            library_uuid,
            resolved_path,
            " and made it active (first library)" if first_library else "",
        )
        return self.get(library_id)

    def _record_recovered_uuid(
        self, recovered_uuid: str, resolved_path: str, now: str
    ) -> str:
        """Restore a stamped UUID only under the caller's explicit recovery proof."""
        try:
            parsed = str(uuid_module.UUID(recovered_uuid))
        except (ValueError, AttributeError) as exc:
            raise LibraryError(
                "The recovered library fingerprint is not a UUID."
            ) from exc
        with self._hub.transaction() as conn:
            conn.execute(
                "INSERT INTO library_uuid_issued (uuid, issued_at, first_path) "
                "VALUES (?, ?, ?)",
                (parsed, now, resolved_path),
            )
        return parsed

    def _mint_uuid(self, resolved_path: str, now: str) -> str:
        """Return a never-before-issued library uuid, recording it in the ledger.

        The ledger is the structural half of "a library uuid is never reused":
        uniqueness on ``library.uuid`` stops two *live* rows sharing one, and
        this stops a uuid being re-issued after its row is gone. uuid4 makes a
        natural collision vanishingly unlikely; this makes a deliberate or
        accidental re-issue impossible rather than improbable.
        """
        while True:
            candidate = new_library_uuid()
            try:
                with self._hub.transaction() as conn:
                    conn.execute(
                        "INSERT INTO library_uuid_issued (uuid, issued_at, "
                        "first_path) VALUES (?, ?, ?)",
                        (candidate, now, resolved_path),
                    )
                return candidate
            except sqlite3.IntegrityError:
                # Already issued at some point in this hub's history. Astronomically
                # unlikely from uuid4, so log it: in practice this means a restored
                # or hand-edited ledger, which is worth knowing about.
                logger.warning(
                    "Library uuid %s has been issued before; minting another.",
                    candidate,
                )

    def _revive(
        self,
        existing: Library,
        name: str,
        fingerprint: Optional[str],
        unique_name: bool = True,
        *,
        pending_import: bool = False,
        kept: tuple[str, ...] = (),
    ) -> Library:
        """Re-attach a detached row, keeping its uuid and its tokens.

        Args:
            unique_name: As :meth:`_register`'s. Reviving is the branch a
                start-up registration takes when the folder is provably the same
                library, so it is on that path too and must honour the flag for
                the same reason.
            pending_import, kept: As :meth:`_register`'s, and written over the
                row's own: a pending folder has no ``vault.db`` and so no
                fingerprint, which matches any detached row without one. The
                old row's pending state describes a previous attempt (or none),
                not the database this registration just built.
        """
        now = datetime.now(timezone.utc).isoformat()
        with self._hub.transaction() as conn:
            # The row is about to take this name, so it has to clear the same
            # check a fresh registration does: a folder re-attached under a name
            # another library now answers to would break `get` for both.
            if unique_name:
                self._refuse_duplicate_name(name, except_id=existing.id, conn=conn)
            conn.execute(
                "UPDATE library SET attached = 1, detached_at = NULL, "
                "attached_at = ?, name = ?, vault_uuid = COALESCE(?, vault_uuid), "
                "pending_import_at = ?, pending_import_kept = ? "
                "WHERE id = ?",
                (
                    now,
                    name,
                    fingerprint,
                    now if pending_import else None,
                    json.dumps(list(kept)) if pending_import else None,
                    existing.id,
                ),
            )
        logger.info(
            "Re-attached library %s (uuid=%s) at %s; %d token(s) are live again",
            name,
            existing.uuid,
            existing.path,
            self._token_count(existing.uuid),
        )
        return self.get(existing.id)

    def forget_vault_fingerprint(self, library: Library) -> Library:
        """Treat a registered library whose vault file is gone as never opened.

        Startup creates a fresh vault at the same path and stamps it with the
        library's own uuid, exactly as for a folder registered without one.
        The library keeps its uuid, so share links stay stamped for it; they
        find nothing until pictures are imported again.
        """
        with self._hub.transaction() as conn:
            conn.execute(
                "UPDATE library SET vault_uuid = NULL WHERE id = ?", (library.id,)
            )
        return self.by_uuid(library.uuid) or library

    def adopt_vault_fingerprint(self, library: Library) -> Library:
        """Record the fingerprint of a registered vault this hub never opened.

        A registration made while its vault carried no fingerprint records
        ``vault_uuid = NULL``; the value is written on the first successful
        open. If something else stamps that vault first - another PixlStash
        installation on this machine pointed at the same folder - every later
        startup dies on the conflict check with nothing in the UI to undo it.

        A NULL fingerprint means this hub has never served the library, so
        adopting what the folder carries claims nothing: the library keeps its
        own uuid, which is what tokens are stamped with. A row that somehow
        already has tokens is refused, so a share link can never come back
        pointing at content it was not issued for.
        """
        if library.vault_uuid is not None:
            return library
        fingerprint = read_vault_uuid(library.path)
        if fingerprint is None or fingerprint == library.uuid:
            return library
        tokens = self._token_count(library.uuid)
        if tokens:
            logger.warning(
                "%s carries fingerprint %s but library %s was registered "
                "without one and already has %d token(s); not adopting it.",
                library.path,
                fingerprint,
                library.uuid,
                tokens,
            )
            return library
        with self._hub.transaction() as conn:
            conn.execute(
                "UPDATE library SET vault_uuid = ? WHERE id = ? AND vault_uuid IS NULL",
                (fingerprint, library.id),
            )
        logger.info(
            "Adopted the existing fingerprint %s for library %s at %s; it was "
            "registered before anything stamped the vault.",
            fingerprint,
            library.uuid,
            library.path,
        )
        return self.by_uuid(library.uuid) or library

    def _token_count(self, library_uuid: str) -> int:
        """Return how many tokens are stamped with this library."""
        row = self._hub.fetchone(
            "SELECT COUNT(*) FROM usertoken WHERE library_uuid = ?",
            (library_uuid,),
        )
        return int(row[0]) if row else 0

    def _find_by_path(self, resolved_path: str) -> Optional[Library]:
        """Return the library registered at *resolved_path*, if any."""
        row = self._hub.fetchone(
            f"SELECT {_LIBRARY_COLUMNS} FROM library WHERE path = ?",
            (resolved_path,),
        )
        return self._row_to_library(row) if row else None

    @staticmethod
    def _row_to_library(row: sqlite3.Row) -> Library:
        """Map a registry row onto :class:`Library`."""
        return Library(
            id=int(row["id"]),
            uuid=row["uuid"],
            vault_uuid=row["vault_uuid"],
            settings_salt=row["settings_salt"],
            identity_migration_state=row["identity_migration_state"],
            name=row["name"],
            path=row["path"],
            created_at=row["created_at"],
            attached_at=row["attached_at"],
            detached_at=row["detached_at"],
            attached=bool(row["attached"]),
            is_active=bool(row["is_active"]),
            notes=row["notes"],
            pending_import_at=row["pending_import_at"],
            pending_import_kept=(
                tuple(json.loads(row["pending_import_kept"]))
                if row["pending_import_kept"] is not None
                else None
            ),
        )


def _is_within(inner: str, outer: str) -> bool:
    """True when *inner* is *outer* itself or a path below it.

    Both are compared in their plain spelling: Windows keeps a ``\\\\?\\``
    prefix the owner typed, and ``commonpath`` read it as another drive, so an
    overlap with a library or a watch folder went unrefused.
    """
    inner, outer = plain_path(inner), plain_path(outer)
    try:
        return os.path.commonpath([inner, outer]) == outer
    except ValueError:
        # Different drives on Windows: commonpath raises rather than returning
        # a sentinel, and unrelated drives cannot overlap.
        return False
