"""Crash-safe startup for the hub/vault identity split.

Bootstrap deliberately has two phases.  Before the vault is opened it may copy
legacy identity into the hub, but it never writes the vault.  After
``VaultDatabase`` has run Alembic, :func:`finalize_opened_library` stamps and
validates the library fingerprint and only then blanks the legacy credentials.
The hub records every phase so a crash resumes work instead of guessing from
the contents of either database.
"""

from __future__ import annotations

import os
import sqlite3
import sys
import hashlib
import json
import re
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version as package_version
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from pixlstash.hub.db import HubDatabase, default_hub_path
from pixlstash.hub.engine import HubEngine
from pixlstash.utils.media_files import has_media_files
from pixlstash.utils.path_utils import plain_path
from pixlstash.hub.registry import (
    Library,
    LibraryError,
    LibraryRegistry,
    NotAVaultError,
    UntrustedVaultError,
    VAULT_FILENAME,
    owns_pending_import_folder,
    remove_library_made_entries,
    resolve_path,
    validate_vault_folder,
)
from pixlstash import schema_compat
from pixlstash.pixl_logging import get_logger
from pixlstash.startup_permissions import makedirs_private
from pixlstash.trusted_sqlite import (
    TrustedSQLiteLocation,
    TrustedSQLiteLocationError,
    checked_read_connection,
)
from pixlstash.services.portable_identity import sanitize_vault_connection

logger = get_logger(__name__)


class HubBootstrapError(RuntimeError):
    """Startup cannot safely establish a consistent hub/vault pair."""


# Set to "1" by the caller that has already asked a human whether the
# unopenable vault may be moved aside. An explicit value, checked here and
# nowhere else, so an inherited shell variable cannot authorise it by accident.
VAULT_RECREATE_ENV = "PIXLSTASH_RECREATE_VAULT"

# SQLite keeps these beside the database. A vault moved aside without them
# would leave a stale journal for the replacement to be opened against.
_VAULT_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")


class UnusableVaultError(HubBootstrapError):
    """The configured folder holds a ``vault.db`` this build cannot open.

    Carries the folder, the file and the reason so a caller can offer the one
    recovery that exists - start over with an empty database, keeping the old
    file - instead of printing a traceback at somebody who has just installed
    the app. See :func:`set_aside_unusable_vault`.
    """

    def __init__(self, folder: str, vault_path: str, reason: str):
        super().__init__(
            f"{vault_path} cannot be opened as a PixlStash library ({reason})"
        )
        self.folder = folder
        self.vault_path = vault_path
        self.reason = reason


# Set to the uuid of the active library that will not open, by a caller that
# has asked a human to start a new library instead (the desktop's recovery
# screen). The configured ``image_root`` is registered the way a first run
# registers it, made active, and the broken registration is detached - never
# deleted, and nothing in its folder is touched. A uuid rather than "1" so a
# value left in a shell cannot act on a library it was not meant for.
LIBRARY_REPLACE_ENV = "PIXLSTASH_REPLACE_LIBRARY"


class LibraryFingerprintConflictError(HubBootstrapError):
    """The registered folder holds a readable vault that is another library."""


class LibraryUnavailableError(HubBootstrapError):
    """The active library cannot be opened, and nothing was done about it.

    Raised before any vault is opened, so the folder is exactly as it was
    found: no empty ``vault.db`` was created where the library used to be,
    which is what the fingerprint check exists to prevent. Carries what a
    recovery screen needs to offer a way out - which library, why, and the
    attached libraries that do still open - because the Settings pane that
    could otherwise fix this needs the server this failure is stopping.

    ``kind`` is one of :attr:`FOLDER_MISSING` (no folder at the path),
    :attr:`VAULT_MISSING` (the folder is there, its ``vault.db`` is not),
    :attr:`UNREADABLE` (the file is there and could not be read) and
    :attr:`FOREIGN` (the file is a different library).
    """

    FOLDER_MISSING = "folder_missing"
    VAULT_MISSING = "vault_missing"
    UNREADABLE = "unreadable"
    FOREIGN = "foreign"

    def __init__(
        self,
        library: Library,
        kind: str,
        reason: str,
        alternatives: list[Library],
        hub_path: Optional[str] = None,
    ):
        super().__init__(f"{reason}{_alternatives_note(alternatives)}")
        self.library = library
        self.kind = kind
        self.reason = reason
        self.alternatives = list(alternatives)
        self.hub_path = hub_path


# Failures that are about the machine rather than the database. Offering to
# start a library over because the disk filled up would be a catastrophe
# dressed as a recovery, so these keep their own traceback and are never turned
# into the question.
_ENVIRONMENTAL_SQLITE_FAILURES = (
    "database is locked",  # SQLITE_BUSY
    "disk i/o error",  # SQLITE_IOERR
    "unable to open database file",  # SQLITE_CANTOPEN
    "database or disk is full",  # SQLITE_FULL - SQLite's own wording
    "no space left",  # ...and the OS's, for a write that never reached SQLite
    "readonly database",  # SQLITE_READONLY
    "permission denied",  # SQLITE_PERM
    "database disk image is malformed",  # SQLITE_CORRUPT
    "out of memory",  # SQLITE_NOMEM
)
# Deliberately absent: SQLITE_NOTADB ("file is not a database"). That one is a
# statement about the file, which is exactly what the offer is for.


def _is_environmental_failure(reason: object) -> bool:
    """True when a failure is about the machine rather than the file's content.

    One classifier for every start-up path that can end at "start over with an
    empty library database". The three of them - the first-run ``attach``, the
    recovery in :func:`_offer_a_usable_library`, and
    :func:`unusable_vault_from_open_failure` - reach the same offer from three
    different exception types, so the question they all have to ask lives here
    rather than in the one that happened to be written first. Takes an exception
    or a message, because the recovery path keeps only the reason string.
    """
    lowered = str(reason).lower()
    return any(marker in lowered for marker in _ENVIRONMENTAL_SQLITE_FAILURES)


def unusable_vault_from_open_failure(
    library: Library, exc: BaseException
) -> "UnusableVaultError | None":
    """Classify a failure to open or migrate a registered vault.

    Validation only reads ``sqlite_master``, so a vault can pass it and still
    be one no migration path reaches: the December-2025 schema is stamped at
    the baseline it predates, and the chain dies on a table it never had. That
    is the same dead end as a file that will not open at all, and it deserves
    the same question rather than a traceback on the splash screen.

    Nothing is masked: the caller logs the original exception in full, the
    reason quotes it, and the recovery renames rather than deletes. Returns
    None for a failure that is about the machine - those must keep failing.
    """
    if _is_environmental_failure(exc):
        return None
    # SQLAlchemy's own message is often a bare identifier - `NoSuchTableError:
    # user` reads as "user" on its own - so the reason says what the failure
    # means before it quotes what raised it.
    reason = (
        "The library database could not be upgraded to this version of "
        f"PixlStash ({type(exc).__name__}: {exc})"
    )
    return UnusableVaultError(library.path, library.vault_path, reason)


def set_aside_unusable_vault(vault_path: str) -> str:
    """Rename an unopenable vault and its sidecars out of the way.

    Renamed, never deleted, and never by this function's own decision: the
    caller has to have been told "yes" by a human first. A vault we cannot read
    is not a vault that holds nothing, and the file is the only copy of
    whatever catalogue it does hold - somebody who deletes it to get the app
    started has thrown away work they could still have recovered.

    Returns:
        The path the vault was renamed to.
    """
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    target = f"{vault_path}.unusable-{stamp}"
    attempt = 0
    while os.path.exists(target):
        attempt += 1
        target = f"{vault_path}.unusable-{stamp}-{attempt}"

    os.rename(vault_path, target)
    logger.warning(
        "Moved the unopenable vault %s to %s and will start with a new, empty "
        "library database. The old file is kept; nothing was deleted.",
        vault_path,
        target,
    )
    for suffix in _VAULT_SIDECAR_SUFFIXES:
        sidecar = f"{vault_path}{suffix}"
        if not os.path.exists(sidecar):
            continue
        try:
            os.rename(sidecar, f"{target}{suffix}")
        except OSError as exc:
            # Not fatal: SQLite recreates its own sidecars. Worth recording,
            # because a leftover -wal beside a new vault is confusing enough on
            # its own that the next reader should know where it came from.
            logger.warning(
                "Could not move the sidecar %s beside the vault it belongs to "
                "(%s); it is stale and can be removed.",
                sidecar,
                exc,
            )
    return target


class RegisteredVaultPath(str):
    """A path carrying the hub registration that authorises a vault open."""

    def __new__(
        cls,
        path: str,
        hub: HubDatabase,
        library: Library,
        bootstrap: "HubBootstrap | None" = None,
    ):
        value = str.__new__(cls, path)
        value.hub = hub
        value.library = library
        value.bootstrap = bootstrap
        return value


def registered_vault_path(
    hub: HubDatabase,
    library: Library,
    bootstrap: "HubBootstrap | None" = None,
) -> RegisteredVaultPath:
    return RegisteredVaultPath(library.path, hub, library, bootstrap)


_USER_COLUMNS_TO_COPY = (
    "username",
    "password_hash",
    "description",
    "theme_mode",
    "date_format",
    "sort",
    "descending",
    "columns",
    "thumbnail_mode",
    "thumbnail_size_level",
    "sidebar_thumbnail_size",
    "sidebar_width",
    "sidebar_docked",
    "sidebar_pinned",
    "compact_mode",
    "show_stars",
    "show_face_bboxes",
    "show_hand_bboxes",
    "show_format",
    "show_resolution",
    "show_problem_icon",
    "show_set_tabs",
    "show_stacks",
    "show_keyboard_hint",
    "grid_open_gesture",
    "viewer_wheel_action",
    "hide_purge_snapshot_warning",
    "comfyui_url",
    "ai_toolkit_repo_path",
    "ai_toolkit_python",
    "ai_toolkit_commit",
    "training_presets_auto_check",
    "public_url",
    "keep_models_in_memory",
    "max_vram_gb",
    "tagger_settings",
    "stack_strictness",
    "smart_score_penalised_tags",
    "hidden_tags",
    "apply_tag_filter",
    "undesired_tags",
    "check_for_updates",
    "embed_watermark",
    "watermark_image",
    "keep_workflow_on_export",
    "last_seen_version",
    "whats_changed",
    "guide_welcome_seen",
    "stack_cover_order",
)

_TOKEN_COLUMNS_TO_COPY = (
    "public_id",
    "token_hash",
    "token_prefix",
    "description",
    "scope",
    "resource_type",
    "resource_id",
    "created_at",
    "last_used_at",
    "expires_at",
    "include_attachments",
    "watermark",
)


@dataclass
class HubBootstrap:
    hub: HubDatabase
    engine: HubEngine
    library: Library
    migrated: bool = False
    # This start registered ``library`` (or attached it again), and
    # ``previous`` was the active one before. Both are for
    # :func:`roll_back_registration`, if the library then does not open.
    registered_now: bool = False
    previous: Optional[Library] = None

    @property
    def image_root(self) -> str:
        return self.library.path


def bootstrap_hub(
    configured_image_root: str,
    hub_path: Optional[str] = None,
    legacy_identity_prompt: Optional[Callable[[Library], bool]] = None,
    library_switch_prompt: Optional[
        Callable[[Library, str, list[Library]], Optional[Library]]
    ] = None,
) -> HubBootstrap:
    """Open the hub and perform only the pre-vault-open part of migration.

    The safe default is ``NEW_INSTALL``: an arbitrary vault found at
    ``image_root`` is registered but its identity rows remain inert.  The
    startup never turns config shape into import authority. A legacy copy runs
    only when :func:`prepare_legacy_identity` already recorded explicit intent.

    ``legacy_identity_prompt``, when given, is asked to authorize that intent
    itself the moment a legacy owner is first found: if it returns true,
    :func:`prepare_legacy_identity` runs for this library so the copy below
    proceeds in this same call, exactly as if ``pixlstash-cli libraries
    prepare-legacy-identity`` had already been run. Declining leaves the
    library exactly as inert as if the prompt had never been offered.

    The callback may block on a human for an arbitrary time (it is how the
    interactive startup prompt is implemented), so another process - for
    instance the CLI command it stands in for, run concurrently - can finish
    the same preparation, or the whole migration, while it waits. The state is
    therefore re-read once the callback returns, before deciding whether to
    call :func:`prepare_legacy_identity` at all, and that call is still
    tolerated if it loses the race anyway: a startup that was just told the
    thing it wanted has already happened must not abort over it.

    ``library_switch_prompt``, when given, is offered the attached libraries
    that still open whenever the active one does not - see
    :func:`_offer_a_usable_library`.
    """
    hub = HubDatabase(hub_path or default_hub_path())
    registry = LibraryRegistry(hub)
    _sweep_unfinished_imports(registry)
    already_attached = {known.uuid for known in registry.list_libraries()}
    previous = library = registry.active_library()
    if library is None:
        library = _register_first_library(registry, configured_image_root)
        if not library.is_active:
            # A folder that was registered before is attached again as it was.
            library = registry.set_active(library.id)
    # Before anything reads the vault: a registration made while the folder
    # carried no fingerprint would otherwise conflict forever with whatever
    # stamped it first.
    library = registry.adopt_vault_fingerprint(library)
    library = _offer_a_usable_library(
        registry, library, library_switch_prompt, configured_image_root
    )

    if (
        legacy_identity_prompt is not None
        and library.identity_migration_state == "not_required"
        and _legacy_owner_present(library.vault_path)
        and legacy_identity_prompt(library)
    ):
        library = registry.by_uuid(library.uuid) or library
        if library.identity_migration_state == "not_required":
            try:
                prepare_legacy_identity(hub, library.path)
            except HubBootstrapError as exc:
                logger.warning(
                    "Could not record legacy identity preparation for %s "
                    "after it was approved, likely because another process "
                    "already did (%s); continuing with its current state.",
                    library.path,
                    exc,
                )
            library = registry.by_uuid(library.uuid) or library

    engine = HubEngine(hub.path)
    migrated = _copy_legacy_identity_if_needed(hub, library)
    library = registry.by_uuid(library.uuid) or library
    return HubBootstrap(
        hub=hub,
        engine=engine,
        library=library,
        migrated=migrated,
        registered_now=library.uuid not in already_attached,
        previous=previous,
    )


def _legacy_owner_present(vault_path: str) -> bool:
    """Peek for a real pre-hub owner row without recording any intent yet."""
    if not os.path.isfile(vault_path):
        return False
    try:
        with checked_read_connection(vault_path) as vault:
            return _read_user(vault) is not None
    except (sqlite3.Error, TrustedSQLiteLocationError) as exc:
        logger.warning(
            "Could not open %s to check for a legacy owner (%s); not offering "
            "to migrate it.",
            vault_path,
            exc,
        )
        return False
    except HubBootstrapError as exc:
        logger.warning(
            "Could not read a legacy owner from %s (%s); not offering to migrate it.",
            vault_path,
            exc,
        )
        return False


def _sweep_unfinished_imports(registry: LibraryRegistry) -> None:
    """Clear away first imports that no longer have a process running them.

    A library whose row still says pending has one of two histories, and the
    folder tells them apart:

    * **No ``vault.db``** - the import never finished. Nothing resumes it: the
      owner is asked about the folder again, which is simpler than resuming a
      half-answered question and is what makes a crash behave like the abort it
      effectively was. The temporary database and the thumbnails that import
      made go with it; no picture file is touched.
    * **A ``vault.db``** - the rename happened and the process died before it
      could clear the mark. The library is real; clear the mark and carry on.

    Runs before the active library is read, so a swept row cannot be opened as
    the library this start-up serves.
    """
    for library in registry.list_libraries():
        if not library.pending_import_at:
            continue
        folder = library.path
        if os.path.isfile(os.path.join(folder, VAULT_FILENAME)):
            logger.info(
                "%s was renamed before the last shutdown; marking its import finished",
                folder,
            )
            registry.finish_pending_import(library.id)
            continue
        if owns_pending_import_folder(library):
            logger.info(
                "Clearing away an unfinished import into %s: its database never "
                "became a library, so the folder is given back",
                folder,
            )
            # Before the database goes: it is what makes the folder ours.
            remove_library_made_entries(library)
            for name in (
                library.vault_filename,
                f"{library.vault_filename}-wal",
                f"{library.vault_filename}-shm",
            ):
                path = os.path.join(folder, name)
                try:
                    if os.path.exists(path):
                        os.remove(path)
                except OSError as exc:
                    logger.warning("Could not remove %s: %s", path, exc)
        else:
            logger.warning(
                "Not clearing %s: it holds no temporary database from this "
                "library's own first import, so its files are not ours to "
                "remove. The registration is dropped and the folder left as it is.",
                folder,
            )
        try:
            # `forget`, not `detach`: a detached row revives when the folder
            # is added again, and it would come back still pending.
            #
            # `allow_active` because the row usually IS the active one: the
            # desktop's first run writes the chosen folder into
            # `server-config.json` and start-up registers it as the library,
            # before the owner has answered anything. Nothing is open yet -
            # this runs before the active library is read.
            registry.forget(library.id, allow_active=True)
        except LibraryError as exc:
            logger.warning(
                "Could not forget the unfinished import into %s: %s", folder, exc
            )


def _holds_no_table(vault_path: str) -> bool:
    """Whether *vault_path* is a readable database without a single table."""
    try:
        with checked_read_connection(vault_path) as conn:
            return conn.execute("SELECT 1 FROM sqlite_master").fetchone() is None
    except (sqlite3.Error, TrustedSQLiteLocationError) as exc:
        logger.warning("Could not read the schema of %s: %s", vault_path, exc)
        return False


def _register_first_library(
    registry: LibraryRegistry,
    image_root: str,
    name: str = "Library 1",
) -> Library:
    # No library is active, but the hub need not be empty: the sweep above drops
    # the row of an unfinished import, which was the active one if the app closed
    # while it was open. This folder's own library is then still registered.
    # Before the folder is created: a missing one has to reach the recovery
    # report as missing.
    folder = resolve_path(image_root)
    for library in registry.list_libraries():
        if library.path == folder:
            logger.info(
                'No library was active; opening "%s" at %s, which is registered '
                "already",
                library.name,
                library.path,
            )
            return library

    # Creation only, and it must still raise on a path that is not one: an
    # empty string or an existing *file* has to end start-up here rather than
    # be registered as a library, which is why this is `makedirs_private` (the
    # `os.makedirs` semantics) and not `mkdir_private` (that one no-ops on
    # both). What it creates is 0700, and on Windows restricted to this
    # account; what
    # was already there keeps the mode the owner gave it, because `image_root`
    # is routinely a picture folder they have had for years and start-up is not
    # the moment to take read access to it away from the rest of their machine.
    # The guarded open needs it not to be group/world-*writable*, not to be
    # 0700, and `startup_permissions` offers that repair with their consent.
    makedirs_private(image_root)
    vault_path = os.path.join(image_root, VAULT_FILENAME)
    # A start that failed while it created this database leaves the file without
    # a table. It holds nothing, so it is built again and not attached.
    exists = os.path.isfile(vault_path) and not _holds_no_table(vault_path)

    if exists:
        logger.info(
            "Registering an existing vault at %s without importing identity; "
            "only an explicit durable preparation operation can authorize import",
            image_root,
        )
        try:
            # `unique_name=False`: the name is this function's own hardcoded
            # label, not something a person typed, and a hub already holding a
            # "Library 1" must not be a hub that cannot boot.
            return registry.attach(
                image_root, name, unique_name=False, check_folder_overlap=False
            )
        except NotAVaultError as exc:
            if _is_environmental_failure(exc):
                # Locked, unreadable, full: the file may be perfectly good and
                # this machine simply cannot read it right now. Offering to
                # start over here would rename a working catalogue away over a
                # transient condition, so say what is wrong and stop.
                logger.error(
                    "Could not read the library database at %s: %s", vault_path, exc
                )
                raise HubBootstrapError(
                    f"{vault_path} could not be read: {exc}. That looks like a "
                    "permissions, locking or disk problem rather than a damaged "
                    "library, so nothing was changed. Fix it and start "
                    "PixlStash again."
                ) from exc
            # The file is there and is not something we can open. That is a
            # decision for a human - the only way forward loses whatever the
            # file holds - so raise a typed error the caller can put a question
            # behind, rather than letting an exception out of a constructor and
            # ending first-run setup on a traceback.
            if os.environ.get(VAULT_RECREATE_ENV) != "1":
                raise UnusableVaultError(image_root, vault_path, str(exc)) from exc
            logger.warning(
                "Recreating the library database at %s was authorised: %s",
                image_root,
                exc,
            )
            set_aside_unusable_vault(vault_path)
            return registry.register_pending(image_root, name)

    # A folder the owner pointed at that already holds pictures is a folder
    # they have not answered the import question for yet, exactly as it would
    # be through `POST /libraries` - and this is the path the desktop's first
    # run takes, so the rule has to live here too or it covers Settings only.
    pending_import = has_media_files(image_root)
    if pending_import and os.path.isfile(vault_path):
        # The import ends by giving its own database this name.
        set_aside_unusable_vault(vault_path)
    return registry.register_pending(image_root, name, pending_import=pending_import)


def _identity_payload(
    vault: sqlite3.Connection,
) -> tuple[sqlite3.Row | None, list[sqlite3.Row], str]:
    vault.row_factory = sqlite3.Row
    user = _read_user(vault)
    tokens = _read_tokens(vault, user["id"]) if user is not None else []
    user_keys = set(user.keys()) if user is not None else set()
    serializable = {
        # Hash exactly the values the copy operation is authorised to move.
        # Ignore schema-only columns (notably 0091's token library_uuid), so
        # Alembic running between copy and finalization cannot invalidate the
        # approved payload without any identity value having changed.
        "user": (
            {name: user[name] for name in _USER_COLUMNS_TO_COPY if name in user_keys}
            if user is not None
            else None
        ),
        "tokens": [
            {
                name: row[name]
                for name in _TOKEN_COLUMNS_TO_COPY
                if name in set(row.keys())
            }
            for row in tokens
        ],
    }
    encoded = json.dumps(
        serializable, sort_keys=True, separators=(",", ":"), default=str
    )
    return user, tokens, hashlib.sha256(encoded.encode()).hexdigest()


def prepare_legacy_identity(hub: HubDatabase, folder: str) -> Library:
    """Record explicit, path- and payload-bound one-shot migration intent."""
    resolved = os.path.realpath(os.path.abspath(os.path.expanduser(folder)))
    try:
        vault_path = validate_vault_folder(resolved)
    except UntrustedVaultError as exc:
        raise HubBootstrapError(
            f"Could not open legacy vault in {resolved}: {exc}"
        ) from exc
    registry = LibraryRegistry(hub)
    existing = hub.fetchone("SELECT uuid FROM library WHERE path = ?", (resolved,))
    if existing is not None:
        operation = hub.fetchone(
            "SELECT state FROM identity_migration_operation WHERE library_uuid = ?",
            (existing[0],),
        )
        if operation is not None and operation[0] != "pending":
            raise HubBootstrapError(
                f"Legacy migration is already {operation[0]}; refusing to "
                "reauthorize it."
            )
    try:
        with checked_read_connection(vault_path, require_trusted_owner=True) as vault:
            user, _tokens, digest = _identity_payload(vault)
    except (sqlite3.Error, TrustedSQLiteLocationError) as exc:
        raise HubBootstrapError(
            f"Could not open legacy vault {vault_path}: {exc}"
        ) from exc
    if user is None:
        raise HubBootstrapError("The selected vault has no legacy owner to migrate.")
    try:
        return registry.record_legacy_preparation(resolved, digest)
    except LibraryError as exc:
        raise HubBootstrapError(str(exc)) from exc


def _copy_legacy_identity_if_needed(hub: HubDatabase, library: Library) -> bool:
    state = library.identity_migration_state
    if state != "pending":
        return False
    operation = hub.fetchone(
        "SELECT source_path, payload_digest, state FROM identity_migration_operation "
        "WHERE library_uuid = ?",
        (library.uuid,),
    )
    if operation is None or operation[2] != "pending" or operation[0] != library.path:
        raise HubBootstrapError(
            "Legacy migration is pending without matching explicit intent."
        )
    vault_path = library.vault_path
    if not os.path.isfile(vault_path):
        raise HubBootstrapError(
            f"Approved legacy vault {vault_path} is missing; migration remains pending."
        )

    try:
        with checked_read_connection(vault_path, require_trusted_owner=True) as vault:
            vault.row_factory = sqlite3.Row
            user_row, token_rows, digest = _identity_payload(vault)
    except (sqlite3.Error, TrustedSQLiteLocationError) as exc:
        raise HubBootstrapError(
            f"Could not open legacy identity database {vault_path}: {exc}"
        ) from exc
    if digest != operation[1]:
        raise HubBootstrapError(
            "Legacy identity payload changed after approval; nothing was copied."
        )
    if user_row is None:
        raise HubBootstrapError("Approved legacy owner disappeared before copy.")

    _write_identity_and_mark_copied(hub, library, user_row, token_rows)
    logger.info(
        "Copied the owner and %d token(s) from %s into the hub; vault cleanup "
        "will run only after Alembic and fingerprint validation",
        len(token_rows),
        vault_path,
    )
    return True


def _read_user(vault: sqlite3.Connection) -> Optional[sqlite3.Row]:
    try:
        return vault.execute("SELECT * FROM user LIMIT 1").fetchone()
    except sqlite3.Error as exc:
        raise HubBootstrapError(f"Could not read the legacy user row: {exc}") from exc


def _read_tokens(vault: sqlite3.Connection, user_id: int) -> list[sqlite3.Row]:
    try:
        return vault.execute(
            "SELECT * FROM usertoken WHERE user_id = ? ORDER BY id", (user_id,)
        ).fetchall()
    except sqlite3.Error as exc:
        raise HubBootstrapError(f"Could not read legacy tokens: {exc}") from exc


def prevalidate_library_fingerprint(library: Library) -> None:
    """Fail before Alembic when a hub-stamped library no longer matches.

    A recorded ``vault_uuid`` means this installation has already opened and
    stamped the library. From then on absence, unreadability, malformed schema,
    and a different value are all decisive failures: treating a read error as
    an unstamped legacy vault would let startup migrate a replacement database
    before discovering it is foreign.
    """
    expected = library.vault_uuid
    if expected is None:
        return
    try:
        with checked_read_connection(library.vault_path) as conn:
            row = conn.execute(
                "SELECT library_uuid FROM library_settings LIMIT 1"
            ).fetchone()
    except (sqlite3.Error, TrustedSQLiteLocationError) as exc:
        raise HubBootstrapError(
            f"Could not verify the registered library fingerprint at "
            f"{library.vault_path} before migration: {exc}"
        ) from exc
    observed = row[0] if row and row[0] else None
    if observed != expected:
        raise LibraryFingerprintConflictError(
            f"Library fingerprint conflict at {library.vault_path}: the vault "
            f"contains {observed or 'no fingerprint'}, but the hub expects "
            f"{expected}. The vault was not opened or migrated."
        )


def _vault_is_loadable(library: Library) -> bool:
    """False only when the file at ``vault_path`` is decisively not a vault.

    **True does not promise the database opens** - it promises the caller has
    no grounds to offer starting over, which is the only decision this answers.
    A vault this machine merely could not read reports True for that reason;
    see below.

    Read-only, and about the file rather than the registration: a vault that
    passes here but still fails to open is a different problem with a different
    answer, and must not be offered the recreate-it recovery.

    ``validate_vault_folder`` reports one ``NotAVaultError`` for two very
    different findings: "this file is not a vault", and "this machine could not
    read it" - a mode of 0000, a lock another process holds, a full or failing
    disk. Only the first is an answer about the file. The second reports
    loadable, because the caller's sole use for a False is to offer starting
    over, and renaming somebody's only catalogue on the strength of a
    permissions glitch is the recovery being a catastrophe.
    """
    try:
        validate_vault_folder(library.path)
    except UntrustedVaultError as exc:
        # Not a statement that the file is no vault: the open refuses it with
        # this same reason, and starting over must never be offered for it.
        logger.warning(
            "Library %s at %s failed the location checks (%s); not offering "
            "to start it over.",
            library.name,
            library.path,
            exc,
        )
        return True
    except NotAVaultError as exc:
        return _is_environmental_failure(exc)
    return True


def _library_opens(library: Library) -> bool:
    """True when this library's vault is present and still the one recorded."""
    if not library.is_reachable:
        return False
    try:
        prevalidate_library_fingerprint(library)
    except HubBootstrapError as exc:
        logger.warning(
            "Library %s at %s would not open (%s); not offering it.",
            library.name,
            library.path,
            exc,
        )
        return False
    return True


def _vault_gone_from_a_populated_folder(library: Library) -> bool:
    """The folder is here with files in it, only the vault database is not.

    That is a restored or hand-copied picture folder, and the useful thing to
    do with it is start a fresh library there and offer the pictures for
    import. An *empty* folder is left alone: an unmounted external drive looks
    exactly like that, and a fresh vault created inside the mount point would
    lock the real library out once the drive came back.
    """
    if library.is_reachable or not os.path.isdir(library.path):
        return False
    try:
        with os.scandir(library.path) as entries:
            return any(True for _ in entries)
    except OSError as exc:
        # Nothing shows the vault is gone, so never start a fresh one here.
        logger.warning("Could not list library folder %s: %s", library.path, exc)
        return False


def _alternatives_note(alternatives: list[Library]) -> str:
    if not alternatives:
        return ""
    listed = "\n".join(f"    {lib.name} ({lib.path})" for lib in alternatives)
    return (
        "\n  These attached libraries do open. Start PixlStash in an "
        f"interactive terminal to be offered them:\n{listed}"
    )


def _unavailable_kind(library: Library, failure: HubBootstrapError) -> str:
    """Say which of the four ways a registered library fails to open this is.

    Read from the filesystem as it is now, not from the error text, because
    the recovery screen words its explanation by it: "the folder is gone" and
    "the folder is there but empty" send somebody looking in different places.
    """
    if isinstance(failure, LibraryFingerprintConflictError):
        return LibraryUnavailableError.FOREIGN
    if not os.path.isdir(library.path):
        return LibraryUnavailableError.FOLDER_MISSING
    if not os.path.isfile(library.vault_path):
        return LibraryUnavailableError.VAULT_MISSING
    return LibraryUnavailableError.UNREADABLE


def _same_folder_key(path: str) -> str:
    """*path* as the filesystem compares it: case-folded where names fold.

    ``realpath`` does not settle case for a folder that no longer exists, so a
    missing ``Photos/Lib`` and a typed ``photos/lib`` must still read as one
    folder on Windows and macOS.
    """
    # Plain first: \\?\C:\Lib and C:\Lib are one folder on Windows.
    path = os.path.normcase(os.path.normpath(plain_path(path)))
    return path.casefold() if sys.platform == "darwin" else path


def _folders_overlap(first: str, second: str) -> bool:
    """True when either folder is the other or contains it."""
    a, b = _same_folder_key(first), _same_folder_key(second)
    try:
        common = os.path.commonpath([a, b])
    except ValueError:
        # Different drives on Windows: never the same folder.
        return False
    return common in (a, b)


def roll_back_registration(
    registry: LibraryRegistry, previous: Optional[Library], registered: Library
) -> None:
    """Take back a library this start registered and could not open.

    Left registered, a first library stays the active one, so every later start
    opens it again whatever folder is chosen next; and a replacement makes every
    retry of its folder an overlap with a library this recovery made itself.
    *previous*, the active library before this start, goes back to being active
    first. Then *registered* is detached - not forgotten: a row this start
    revived rather than created is a library somebody detached before, with
    share links that must survive, and a detached row at the same path is
    revived by the retry. Nothing in either folder is touched.

    A failure here is logged and not raised: the caller is already reporting
    why the library did not open.
    """
    try:
        active = registry.active_library()
        if previous is not None and (active is None or active.uuid != previous.uuid):
            registry.set_active(previous.id)
        current = registry.by_uuid(registered.uuid)
        if current is None or not current.attached:
            return
        if current.pending_import_at:
            # The next start's sweep clears an unfinished first import, its
            # temporary database included, and looks only at attached rows.
            return
        if previous is None:
            registry.detach(current.id, allow_active=True)
        else:
            registry.detach(current.id)
    except (LibraryError, sqlite3.Error) as exc:
        logger.error(
            "Could not take back the registration of %s at %s after it failed "
            "to open; it may need `libraries detach`, and %s "
            "`libraries activate`: %s",
            registered.name,
            registered.path,
            previous.path if previous is not None else "the library to use instead",
            exc,
        )


def _replace_unavailable_library(
    registry: LibraryRegistry,
    library: Library,
    configured_image_root: str,
    unavailable: LibraryUnavailableError,
) -> Library:
    """Start a new library at the configured folder, as a first run would.

    Asked for by :data:`LIBRARY_REPLACE_ENV`, i.e. by a person on the recovery
    screen. The old registration is detached rather than forgotten: its uuid,
    share links and tokens are kept, and attaching or relocating it later
    brings them back. Nothing in either folder is deleted.

    Every refusal below is checked before anything is written, and each one is
    raised as :class:`LibraryUnavailableError` so the recovery screen comes
    back with the reason rather than the app ending on a start-up error. The
    new library is checked, then made active, and only then is the old one
    detached. A failure after the new one was registered is rolled back by
    :func:`roll_back_registration`: the missing library is active and attached
    again, the replacement is detached, and trying the same folder again works.
    The new folder may by then exist, empty.

    Refused folders:

    * one that is, contains, or sits inside the missing library's folder. A new
      vault there is the one outcome the fingerprint check exists to prevent -
      when the drive comes back, the real library would be shadowed or nested.
    * one overlapping any other registered library, or a watch or reference
      folder. First run reaches ``_register_first_library`` on an empty hub,
      where none of these can exist; here the hub is populated.
    """

    def refuse(reason: str) -> LibraryUnavailableError:
        logger.error(
            "Not starting a new library in place of %s (%s): %s",
            library.name,
            library.path,
            reason,
        )
        return LibraryUnavailableError(
            library,
            unavailable.kind,
            reason,
            unavailable.alternatives,
            registry.hub_path,
        )

    resolved = resolve_path(configured_image_root) if configured_image_root else ""
    if not resolved or _folders_overlap(resolved, library.path):
        raise refuse(
            f"Not starting a new library in {resolved or 'an unnamed folder'}: "
            f'it is, contains or is inside where "{library.name}" belongs, and a '
            "new library there would hide it if the folder comes back. Choose a "
            "different folder."
        )
    others = [
        other
        for other in registry.list_libraries()
        if other.id != library.id and _folders_overlap(resolved, other.path)
    ]
    if others:
        raise refuse(
            f"Not starting a new library in {resolved}: it overlaps the library "
            f'"{others[0].name}" at {others[0].path}. Choose a folder of its own, '
            "or open that library instead."
        )
    replacement: Optional[Library] = None
    try:
        registry.refuse_overlapping_watch_or_reference_folder(resolved)
        replacement = _register_first_library(
            registry, resolved, name=os.path.basename(resolved) or "Library 1"
        )
        # Checked before anything changes which library opens, so a failure
        # here leaves the missing library active and attached, and the screen
        # that comes back still describes the registry as it is.
        replacement = registry.adopt_vault_fingerprint(replacement)
        prevalidate_library_fingerprint(replacement)
        replacement = registry.set_active(replacement.id)
        registry.detach(library.id)
    except (LibraryError, HubBootstrapError, OSError) as exc:
        if replacement is not None:
            roll_back_registration(registry, library, replacement)
        raise refuse(f"Could not start a new library in {resolved}: {exc}") from exc
    logger.warning(
        "Started a new library at %s in place of %s, which could not be opened "
        "at %s (%s). The old registration is detached, not deleted; nothing in "
        "either folder was removed.",
        resolved,
        library.name,
        library.path,
        unavailable.reason,
    )
    return replacement


def _offer_a_usable_library(
    registry: LibraryRegistry,
    library: Library,
    prompt: Optional[Callable[[Library, str, list[Library]], Optional[Library]]],
    configured_image_root: str = "",
) -> Library:
    """Recover, before the vault is opened, from an active library that is gone.

    Two failures are folded into one recovery here because start-up itself is
    what makes the first one permanent. Opening a vault *creates* the file, so a
    vault deleted outside PixlStash - a desktop install and a source install
    keep separate hubs but share one folder on disk - is a missing database on
    the next start-up and an *unrecognisable* one on every start-up after that.
    Validating read-only first leaves the folder untouched.

    That still leaves nowhere to go: the Settings pane that changes the active
    library needs the server this failure is preventing, and the CLI has no verb
    for it. So the attached libraries that do open are offered instead, and the
    error names them when nobody can be asked. Never chosen automatically - an
    import landing in a library the owner did not pick is worse than a refusal.
    """
    try:
        prevalidate_library_fingerprint(library)
        return library
    except HubBootstrapError as exc:
        failure = exc
        reason = str(exc)

    if _vault_gone_from_a_populated_folder(library):
        logger.warning(
            "The library database %s is missing but the folder still has "
            "content; starting a fresh library there and treating what is on "
            "disk as pictures to import. The previous library's tags, scores "
            "and history are not in this folder.",
            library.vault_path,
        )
        return registry.forget_vault_fingerprint(library)

    alternatives = [
        other
        for other in registry.list_libraries(include_pending_import=False)
        if other.uuid != library.uuid and _library_opens(other)
    ]
    chosen = prompt(library, reason, alternatives) if prompt and alternatives else None
    if chosen is None:
        # A file that is there and will not open is the one failure with a
        # recovery: start over with an empty database and keep the old file.
        # Offered here as well as on the first run, because a library that
        # opened yesterday is exactly where an unreadable vault shows up.
        # A fingerprint conflict is not this case - that vault loads fine, and
        # the answer is to put the right one back, not to start over.
        if os.path.isfile(library.vault_path) and not _vault_is_loadable(library):
            if os.environ.get(VAULT_RECREATE_ENV) == "1":
                set_aside_unusable_vault(library.vault_path)
                return registry.forget_vault_fingerprint(library)
            raise UnusableVaultError(library.path, library.vault_path, reason)
        unavailable = LibraryUnavailableError(
            library,
            _unavailable_kind(library, failure),
            reason,
            alternatives,
            registry.hub_path,
        )
        if os.environ.get(LIBRARY_REPLACE_ENV, "").strip() == library.uuid:
            return _replace_unavailable_library(
                registry, library, configured_image_root, unavailable
            )
        raise unavailable
    logger.warning(
        "%s could not be opened (%s); the active library is now %s at %s, as "
        "chosen at start-up.",
        library.path,
        reason,
        chosen.name,
        chosen.path,
    )
    return registry.set_active(chosen.id)


def _opened_execute(connection, sql: str, params: tuple = ()):
    if hasattr(connection, "exec_driver_sql"):
        return connection.exec_driver_sql(sql, params)
    return connection.execute(sql, params)


def _opened_first(connection, sql: str, params: tuple = ()):
    result = _opened_execute(connection, sql, params)
    if hasattr(result, "mappings"):
        row = result.mappings().first()
        return dict(row) if row is not None else None
    row = result.fetchone()
    return dict(row) if isinstance(row, sqlite3.Row) else row


RELEASES_URL = "https://github.com/pikselkroken/pixlstash/releases/latest"
_MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations" / "versions"


def known_vault_revisions() -> set[str]:
    """Return every Alembic revision id this build understands."""
    pattern = re.compile(r'^revision(?:\s*:\s*[^=]+)?\s*=\s*["\']([^"\']+)', re.M)
    revisions: set[str] = set()
    for path in _MIGRATIONS_DIR.glob("*.py"):
        if path.stem.startswith("__"):
            continue
        match = pattern.search(path.read_text(encoding="utf-8"))
        if match:
            revisions.add(match.group(1))
    return revisions


def newer_library_message(unknown: list[str], *, library: str) -> str:
    """Explain a vault written by a later build than this one, in three lines.

    *library* names the vault as the reader knows it. The revision ids stay
    in, last, because a bug report needs them.
    """
    try:
        this = f"This version ({package_version('pixlstash')})"
    except PackageNotFoundError:
        this = "This version"

    def number(rev: str) -> str:
        return rev.split("_", 1)[0]  # "0113_reset_..." -> "0113"

    latest = number(max(known_vault_revisions(), default="none"))
    return (
        f"{library} was last opened by a newer PixlStash. {this} cannot "
        "read it; nothing has been changed.\n"
        f"  Update PixlStash and try again: {RELEASES_URL}\n"
        f"  (Library revision {', '.join(map(number, unknown))}; this version "
        f"knows up to {latest}.)"
    )


def _opened_revision_rows(connection) -> list[str]:
    try:
        exists = _opened_first(
            connection,
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name='alembic_version'",
        )
    except Exception as exc:
        raise HubBootstrapError(
            f"Could not inspect the vault schema lineage: {exc}"
        ) from exc
    if exists is None:
        # A genuinely new or pre-Alembic vault has no lineage to reject.
        return []
    try:
        result = _opened_execute(connection, "SELECT version_num FROM alembic_version")
        return [row[0] for row in result.fetchall() if row[0]]
    except Exception as exc:
        raise HubBootstrapError(
            f"Could not read the existing Alembic revision: {exc}"
        ) from exc


def prevalidate_opened_library(connection, library: Library) -> None:
    """Validate fingerprint and schema on the exact connection Alembic will use."""
    try:
        fingerprint_table = _opened_first(
            connection,
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name='library_settings'",
        )
    except Exception as exc:
        raise HubBootstrapError(
            f"Could not inspect the registered library fingerprint schema at "
            f"{library.vault_path} before migration: {exc}"
        ) from exc
    if fingerprint_table is None:
        if library.vault_uuid is not None:
            raise HubBootstrapError(
                f"Could not verify the registered library fingerprint at "
                f"{library.vault_path} before migration: library_settings is missing."
            )
        row = None
    else:
        try:
            row = _opened_first(
                connection,
                "SELECT library_uuid FROM library_settings LIMIT 1",
            )
        except Exception as exc:
            raise HubBootstrapError(
                f"Could not verify the registered library fingerprint at "
                f"{library.vault_path} before migration: {exc}"
            ) from exc
    observed = None
    if isinstance(row, dict):
        observed = row.get("library_uuid")
    elif row:
        observed = row[0]
    expected = library.vault_uuid
    if expected is not None and observed != expected:
        raise HubBootstrapError(
            f"Library fingerprint conflict at {library.vault_path}: the vault "
            f"contains {observed or 'no fingerprint'}, but the hub expects "
            f"{expected}. The vault was not opened or migrated."
        )
    if expected is None and observed not in (None, library.uuid):
        raise HubBootstrapError(
            f"Library fingerprint conflict at {library.vault_path}: the vault "
            f"contains {observed}, but this registration expects {library.uuid}."
        )

    known = known_vault_revisions()
    unknown = [rev for rev in _opened_revision_rows(connection) if rev not in known]
    if unknown:
        # A newer build's vault is still usable here when that build knew all
        # of this one's revisions and left a floor this one knows (schema_compat).
        try:
            blocking = schema_compat.blocking_revisions(connection, known)
        except Exception as exc:
            raise HubBootstrapError(
                f"Could not read the library's schema floor: {exc}"
            ) from exc
        if not blocking:
            return
        raise HubBootstrapError(
            newer_library_message(
                unknown, library=f'The library "{library.name}" ({library.path})'
            )
        )


def _write_identity_and_mark_copied(
    hub: HubDatabase,
    library: Library,
    user_row: sqlite3.Row,
    token_rows: list[sqlite3.Row],
) -> None:
    """Commit the complete copy and its durable state marker atomically."""
    available = set(user_row.keys())
    columns = [name for name in _USER_COLUMNS_TO_COPY if name in available]
    token_columns = (
        [name for name in _TOKEN_COLUMNS_TO_COPY if name in set(token_rows[0].keys())]
        if token_rows
        else []
    )
    with hub.transaction() as conn:
        existing = conn.execute("SELECT COUNT(*) FROM user").fetchone()[0]
        if existing:
            raise HubBootstrapError(
                "Legacy identity migration is pending but the hub already has an owner. "
                "Refusing to guess which identity should win."
            )
        placeholders = ", ".join("?" for _ in columns)
        cursor = conn.execute(
            f"INSERT INTO user ({', '.join(columns)}, is_admin) "
            f"VALUES ({placeholders}, 1)",
            [user_row[name] for name in columns],
        )
        user_id = int(cursor.lastrowid)
        for token in token_rows:
            token_placeholders = ", ".join("?" for _ in token_columns)
            conn.execute(
                f"INSERT INTO usertoken (user_id, library_uuid, "
                f"{', '.join(token_columns)}) VALUES (?, ?, {token_placeholders})",
                [user_id, library.uuid] + [token[name] for name in token_columns],
            )
        conn.execute(
            "UPDATE library SET identity_migration_state = 'copied' WHERE id = ?",
            (library.id,),
        )
        conn.execute(
            "UPDATE identity_migration_operation SET state='copied' WHERE library_uuid=?",
            (library.uuid,),
        )


def finalize_opened_library(result: HubBootstrap, vault_db=None) -> None:
    """Stamp/validate an opened vault, then finish legacy credential cleanup.

    Compatibility wrapper for CLI/tests. Server startup and switching use
    :func:`finalize_library_connection` on VaultDatabase's bound connection.
    """
    # This compatibility path owns an independent sqlite3 connection. Ensure a
    # supplied test/CLI VaultDatabase is not retaining pooled WAL connections
    # while the sanitizer switches the file to DELETE mode. Production uses
    # finalize_library_connection directly as VaultDatabase's migration hook.
    if vault_db is not None:
        vault_db.close()
    guard = TrustedSQLiteLocation.open(result.library.vault_path)
    try:
        conn = sqlite3.connect(guard.path, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            guard.verify_after_open()
            prevalidate_opened_library(conn, result.library)
            finalize_library_connection(result.hub, result.library, conn)
        finally:
            conn.close()
    finally:
        guard.close()
    result.library = (
        LibraryRegistry(result.hub).by_uuid(result.library.uuid) or result.library
    )


def _opened_identity_payload(connection) -> tuple[dict | None, list[dict], str]:
    if isinstance(connection, sqlite3.Connection):
        connection.row_factory = sqlite3.Row
    user = _opened_first(connection, "SELECT * FROM user LIMIT 1")
    if user is None:
        tokens = []
    else:
        user_id = user.get("id") if isinstance(user, dict) else user[0]
        result = _opened_execute(
            connection,
            "SELECT * FROM usertoken WHERE user_id = ? ORDER BY id",
            (user_id,),
        )
        if hasattr(result, "mappings"):
            tokens = [dict(row) for row in result.mappings().all()]
        else:
            tokens = [dict(row) for row in result.fetchall()]
    user_map = user if isinstance(user, dict) else (dict(user) if user else None)
    serializable = {
        "user": (
            {name: user_map[name] for name in _USER_COLUMNS_TO_COPY if name in user_map}
            if user_map is not None
            else None
        ),
        "tokens": [
            {name: row[name] for name in _TOKEN_COLUMNS_TO_COPY if name in row}
            for row in tokens
        ],
    }
    encoded = json.dumps(
        serializable, sort_keys=True, separators=(",", ":"), default=str
    )
    return user_map, tokens, hashlib.sha256(encoded.encode()).hexdigest()


def _stamp_opened_connection(connection, expected: str) -> str:
    row = _opened_first(
        connection, "SELECT id, library_uuid FROM library_settings LIMIT 1"
    )
    if row is None:
        _opened_execute(
            connection,
            "INSERT INTO library_settings (id, library_uuid) VALUES (1, ?)",
            (expected,),
        )
        return expected
    row_id = row.get("id") if isinstance(row, dict) else row[0]
    observed = row.get("library_uuid") if isinstance(row, dict) else row[1]
    if observed is None:
        _opened_execute(
            connection,
            "UPDATE library_settings SET library_uuid = ? WHERE id = ? "
            "AND library_uuid IS NULL",
            (expected, row_id),
        )
        return expected
    return observed


def finalize_library_connection(hub: HubDatabase, library: Library, connection) -> None:
    """Revalidate, stamp, and blank on the exact Alembic connection."""
    current = LibraryRegistry(hub).by_uuid(library.uuid)
    if current is None:
        raise HubBootstrapError("The opened library disappeared from the hub.")

    copied = current.identity_migration_state == "copied"
    if current.identity_migration_state == "pending":
        raise HubBootstrapError(
            "Legacy identity migration is still pending and must be copied before "
            "the vault can be opened."
        )
    needs_scrub = current.identity_migration_state != "complete"
    operation = None
    if copied:
        operation = hub.fetchone(
            "SELECT source_path, payload_digest, state "
            "FROM identity_migration_operation WHERE library_uuid=?",
            (current.uuid,),
        )
        if (
            operation is None
            or operation[2] != "copied"
            or operation[0] != current.path
        ):
            raise HubBootstrapError(
                "Copied legacy migration has no matching explicit source operation."
            )

    in_transaction = getattr(connection, "in_transaction", False)
    if callable(in_transaction) and in_transaction():
        connection.commit()

    def vault_changes() -> str:
        if copied:
            user, tokens, digest = _opened_identity_payload(connection)
            expected = current.vault_uuid or current.uuid
            fingerprint_row = _opened_first(
                connection,
                "SELECT library_uuid FROM library_settings LIMIT 1",
            )
            existing_fingerprint = (
                fingerprint_row.get("library_uuid")
                if isinstance(fingerprint_row, dict)
                else (fingerprint_row[0] if fingerprint_row else None)
            )
            already_blanked = (
                (
                    user is None
                    or (
                        user.get("username") is None
                        and user.get("password_hash") is None
                    )
                )
                and not tokens
                and existing_fingerprint == expected
            )
            if digest != operation[1] and not already_blanked:
                raise HubBootstrapError(
                    "Approved legacy identity changed after it was copied; the "
                    "vault was not stamped or blanked."
                )
        expected = current.vault_uuid or current.uuid
        observed = _stamp_opened_connection(connection, expected)
        if observed != expected:
            raise HubBootstrapError(
                f"Library fingerprint conflict at {current.vault_path}: the vault "
                f"contains {observed}, but the hub expects {expected}. Neither "
                "value was overwritten."
            )
        return observed

    if hasattr(connection, "begin") and not isinstance(connection, sqlite3.Connection):
        with connection.begin():
            observed = vault_changes()
    else:
        with connection:
            observed = vault_changes()

    # Alembic has completed and the fingerprint is durable. Every existing or
    # attached legacy library has its LIVE vault scrubbed exactly once here,
    # whether or not its owner identity was the explicitly approved one copied
    # into this hub. This part stays synchronous: it is the database about to be
    # served, it is one file, and it is fast.
    #
    # Historical snapshot archives are deliberately NOT scrubbed here. Rewriting
    # them is minutes of blocking work ahead of the listening socket (22
    # archives / 5.7 GB measured at 5 min 47 s), and serving does not depend on
    # it: every restore and preview path scrubs the scratch database it
    # materializes before anything opens it. MissingSnapshotIdentityScrubFinder
    # drains them in the background, one archive at a time, and create_backup
    # finishes any outstanding ones before it can package them.
    if needs_scrub:
        logger.info(
            "Library %s needs the one-time portable-identity migration. The "
            "vault is scrubbed now; its historical snapshot archives are "
            "scrubbed in the background afterwards and do not hold up startup.",
            current.name,
        )
        sanitize_vault_connection(connection, current.vault_path, restore_wal=True)

    with hub.transaction() as hub_conn:
        row = hub_conn.execute(
            "SELECT vault_uuid FROM library WHERE id = ?", (current.id,)
        ).fetchone()
        recorded = row[0] if row else None
        if recorded not in (None, observed):
            raise HubBootstrapError(
                f"Hub fingerprint conflict for library {current.uuid}: recorded "
                f"{recorded}, observed {observed}."
            )
        hub_conn.execute(
            "UPDATE library SET vault_uuid = ? WHERE id = ?",
            (observed, current.id),
        )
        if needs_scrub:
            hub_conn.execute(
                "UPDATE library SET identity_migration_state='complete' WHERE id=?",
                (current.id,),
            )
        if copied:
            hub_conn.execute(
                "UPDATE identity_migration_operation SET state='complete' "
                "WHERE library_uuid=?",
                (current.uuid,),
            )
