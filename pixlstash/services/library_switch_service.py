"""Switching the active library on a running server.

The riskiest code in the multi-library lane, because it replaces a live vault
underneath a process that was built assuming one vault per lifetime.

**Construct, then swap.** The new vault is opened *before* the old one is
closed. Opening is where the failures live: a missing folder, a corrupt
database, an Alembic migration that will not apply. If any of them happen, the
old vault is still open and serving, so the session stays exactly where it was.
Closing first would mean a failed open leaves the server with no vault at all,
which is the "blank grid" outcome the plan explicitly rules out (§3.3 step 4).

Two vaults are briefly open at once. That is safe (separate files, separate
engines, separate writer threads) and cheap, because a vault loads no models
until it is started, and the new one is started only after the swap.

**Requests during the swap are refused, not served.** The window is short but
real, and a request served against a half-swapped server would read from one
library and write to another. ``SWITCHING`` is a typed state and the gate turns
it into 503, so a client sees "come back in a second" rather than a 500 or, far
worse, a plausible answer from the wrong library.
"""

from __future__ import annotations

import dataclasses
import os
import shutil
import threading
import time
from contextlib import contextmanager
from enum import Enum
from typing import TYPE_CHECKING, Optional

from pixlstash.hub import training_runs
from pixlstash.hub.registry import (
    SCRATCH_LIBRARY_NAME as _SCRATCH_LIBRARY_NAME,
    VAULT_FILENAME,
    Library,
    LibraryError,
    LibraryNotFoundError,
    owns_pending_import_folder,
    remove_library_made_entries,
    resolve_path,
    validate_vault_folder,
)
from pixlstash import schema_compat
from pixlstash.pixl_logging import get_logger
from pixlstash.hub.bootstrap import (
    known_vault_revisions,
    newer_library_message,
    registered_vault_path,
)
from pixlstash.services.library_downgrade import (
    LAST_RELEASE,
    downgrade_vault_file,
)
from pixlstash.services.portable_identity import _fsync_directory
from pixlstash.routes.pictures import clear_stats_cache
from pixlstash.routes.pictures._anomaly import clear_anomaly_region_cache
from pixlstash.routes.pictures._import import _STAGING_SESSION_TTL_S
from pixlstash.tasks.base_task import TaskStatus
from pixlstash.utils.atomic_write import replace_file
from pixlstash.utils.image_processing.image_utils import ImageUtils
from pixlstash.utils.snapshot_compression import sweep_snapshot_scratch
from pixlstash.utils.sqlite_uri import sqlite_file_uri

if TYPE_CHECKING:
    from pixlstash.server import Server

logger = get_logger(__name__)

_BUSY_MESSAGE = (
    "Another library switch, or a move of pictures between libraries, is "
    "already in progress. Try again in a moment."
)


class SwitchState(str, Enum):
    """What the server is currently able to serve."""

    READY = "ready"
    """A vault is open and requests are served normally."""

    SWITCHING = "switching"
    """Mid-swap. Data requests are refused with 503 until this clears."""

    UNAVAILABLE = "unavailable"
    """No verified coherent open vault exists; restart is required."""


class LibrarySwitchError(LibraryError):
    """A switch was refused or failed, with the session left on its old library."""


def _busy_error(busy: str) -> LibrarySwitchError:
    """The refusal for a switch that *busy* work holds the library against."""
    return LibrarySwitchError(
        f"This library is busy: {busy}. Switching now would leave that work "
        "writing into the other library, so it waits. Let it finish, or stop "
        "it, then switch."
    )


def _bring_up(vault, label: str) -> None:
    """Build the inference engine, then start the vault's background workers.

    ``Vault.start()`` alone gets the WorkPlanner running, but every
    engine-gated finder - tags, descriptions, face extraction, embeddings,
    likeness - returns ``None`` for as long as ``Vault._engine`` is ``None``,
    so a switched-to library would sit there with the planner sweeping and no
    AI work ever queued, until the next restart. ``app.main`` does this for the
    boot vault; a switch has to do it for its own.

    A failed engine build costs the AI workers, not the switch: the library is
    perfectly usable without them, and raising here would roll the user back to
    the library they just left.
    """
    try:
        vault.ensure_ready()
    except Exception:
        logger.exception(
            "Could not build the inference engine for the %s library; it will "
            "serve without tagging, descriptions, face extraction or embeddings "
            "until the next restart",
            label,
        )
    vault.start()


def assert_vault_not_newer(vault_path: str) -> None:
    """Refuse a vault whose schema this build has never heard of.

    Opening a newer vault would run *this* build's migrations against a database
    written by a later one, and Alembic's usual answer to an unknown head is not
    a clean refusal. Checking first turns a potential corruption into a message.

    A vault with no ``alembic_version`` row is accepted: that is a brand-new
    database about to be initialised, not a future one. So is a newer vault
    whose floor this build knows: it opens as it is (:mod:`pixlstash.schema_compat`).

    Raises:
        LibrarySwitchError: The vault names a revision this build does not have
            and a floor it does not know, or it could not be read.
    """
    import sqlite3

    try:
        conn = sqlite3.connect(
            sqlite_file_uri(vault_path, read_only=True), uri=True, timeout=5
        )
    except sqlite3.Error as exc:
        raise LibrarySwitchError(f"{vault_path} could not be opened: {exc}") from exc

    try:
        unknown = schema_compat.blocking_revisions(conn, known_vault_revisions())
    except sqlite3.Error as exc:
        raise LibrarySwitchError(f"{vault_path} could not be read: {exc}") from exc
    finally:
        conn.close()

    if unknown:
        raise LibrarySwitchError(
            newer_library_message(unknown, library=f"The library at {vault_path}")
        )


class LibrarySwitchService:
    """Owns the active-library swap and the state it passes through."""

    def __init__(self, server: "Server"):
        """Bind the service to *server*, whose vault it will replace."""
        self._server = server
        # Serialises switches against each other. Two concurrent switches would
        # race to close the same vault.
        self._lock = threading.Lock()

    @property
    def state(self) -> SwitchState:
        """What the server can currently serve."""
        return self._server.library_coordinator.state

    @property
    def is_switching(self) -> bool:
        """True while a swap is in flight."""
        return self.state is SwitchState.SWITCHING

    @property
    def generation(self) -> int:
        return self._server.library_coordinator.generation

    def _clear_generation_retained_state(self, previous_root: str) -> None:
        """Discard paths, IDs, artifacts and availability state from the old vault."""
        for task in list(self._server.export_tasks.values()):
            private_dir = task.get("private_dir")
            if private_dir:
                if not os.path.basename(private_dir).startswith("pixlstash_export_"):
                    logger.warning(
                        "Refusing to clean unexpected export path %s", private_dir
                    )
                    continue
                try:
                    if os.path.islink(private_dir):
                        os.unlink(private_dir)
                    elif os.path.isdir(private_dir):
                        shutil.rmtree(private_dir)
                except OSError as exc:
                    logger.warning(
                        "Could not remove stale export %s: %s", private_dir, exc
                    )
        self._server.export_tasks.clear()
        self._server.import_tasks.clear()

        previous_real = os.path.realpath(previous_root)
        staging_root = os.path.abspath(os.path.join(previous_root, ".staging"))
        staging_root_real = os.path.realpath(staging_root)
        try:
            safe_staging_root = os.path.commonpath(
                (previous_real, staging_root_real)
            ) == previous_real and not os.path.islink(staging_root)
        except ValueError:
            safe_staging_root = False
        for session in list(self._server.staging_sessions.values()):
            staging_dir = session.get("staging_dir")
            if not staging_dir:
                continue
            candidate = os.path.abspath(staging_dir)
            candidate_real = os.path.realpath(candidate)
            try:
                is_old_staging = (
                    safe_staging_root
                    and os.path.commonpath((staging_root_real, candidate_real))
                    == staging_root_real
                )
            except ValueError:
                is_old_staging = False
            if not is_old_staging:
                logger.warning(
                    "Refusing to clean unexpected staging path %s", candidate
                )
                continue
            try:
                if os.path.islink(candidate):
                    os.unlink(candidate)
                elif os.path.isdir(candidate):
                    shutil.rmtree(candidate)
            except OSError as exc:
                logger.warning(
                    "Could not remove stale staging session %s: %s", candidate, exc
                )
        self._server.staging_sessions.clear()
        self._server.auth.clear_guest_session_tracking()
        ImageUtils._extract_embedded_metadata_cached.cache_clear()

    def switch_to(self, library_uuid: str) -> Library:
        """Make the library with *library_uuid* the active one.

        Args:
            library_uuid: The library's stable identity. Deliberately not its
                row id: a client that has been open across a detach and attach
                would otherwise switch to whatever now holds that number.

        Returns:
            The now-active library.

        Raises:
            LibraryNotFoundError: No such library, or it is detached.
            LibrarySwitchError: The library is unreachable, is not a vault, is
                newer than this build, or failed to open. The session is left on
                the library it was already using.
        """
        if not self._lock.acquire(blocking=False):
            raise LibrarySwitchError(_BUSY_MESSAGE)
        try:
            registry = self._server.library_registry
            target = registry.by_uuid(library_uuid)
            if target is None or not target.attached:
                raise LibraryNotFoundError(
                    f"No attached library with uuid {library_uuid}."
                )
            if target.is_active:
                logger.info("Library %s is already active; nothing to do", target.name)
                return target
            # Asked before the drain: `begin_switch` turns every request away
            # until the readers are gone, and the work named here holds its
            # lease for minutes, so the wait could only end in this refusal.
            busy = self._what_is_holding_the_library()
            if busy:
                raise _busy_error(busy)
            try:
                self._server.library_coordinator.begin_switch()
            except RuntimeError as exc:
                # A refused switch is now a reachable, expected state rather
                # than a rare one: a folder-mapping commit holds a read lease
                # for as long as it runs, precisely so it cannot be retargeted
                # at another library half way through. "Timed out waiting for
                # active-library readers" is the right mechanism and the wrong
                # sentence to hand the owner, so name the work instead.
                busy = self._what_is_holding_the_library()
                if busy:
                    raise _busy_error(busy) from exc
                raise LibrarySwitchError(str(exc)) from exc
            try:
                # Asked again now that admission is closed: a request the drain
                # waited for may have queued a LoRA run or staged an upload's
                # first files, and the swap would close the library under the
                # run or delete those files.
                busy = self._what_is_holding_the_library()
                if busy:
                    raise _busy_error(busy)
                return self._swap(target)
            except Exception:
                if self._server.library_coordinator.state is SwitchState.SWITCHING:
                    self._server.library_coordinator.restore_ready()
                raise
        finally:
            self._lock.release()

    @contextmanager
    def open_other_library(self, library_uuid: str):
        """Open a library that is not the active one, to write pictures into it.

        Yields ``(library, vault)``. The vault is built exactly as a switch
        builds its candidate (revalidated folder, guarded connection, pending
        migrations applied) but with no background workers, and it is closed on
        the way out. It is never published: the active library stays active.

        Holds the switch lock for as long as the vault is open, so a switch
        cannot open the same database a second time, and neither can a second
        caller of this.

        Raises:
            LibraryNotFoundError: No such attached library.
            LibrarySwitchError: It is the active library, is still on its first
                import, cannot be opened, or a switch or another move is
                running.
        """
        if not self._lock.acquire(blocking=False):
            raise LibrarySwitchError(_BUSY_MESSAGE)
        try:
            target = self._server.library_registry.by_uuid(library_uuid)
            if target is None or not target.attached:
                raise LibraryNotFoundError(
                    f"No attached library with uuid {library_uuid}."
                )
            if target.is_active:
                raise LibrarySwitchError(
                    f'"{target.name}" is the library that is already open.'
                )
            if target.pending_import_at:
                raise LibrarySwitchError(
                    f'"{target.name}" is still on its first import. Finish that '
                    "before moving pictures into it."
                )
            resolved = self._revalidate(target)
            try:
                vault = self._server.build_vault(resolved, workers=False)
            except Exception as exc:
                logger.exception("Could not open library %s to move into", target.name)
                raise LibrarySwitchError(
                    f'Could not open "{target.name}": {exc}. Nothing was moved.'
                ) from exc
            try:
                yield target, vault
            finally:
                vault.close()
        finally:
            self._lock.release()

    def _what_is_holding_the_library(self) -> Optional[str]:
        """Name the long-running work a switch is waiting on, when it can be.

        The coordinator counts readers; it does not know what they are. A
        folder-mapping commit, a one-shot import and a committed upload import
        are the holders that keep a lease for minutes rather than milliseconds,
        so they are what an owner is actually waiting on when a switch refuses.
        An upload with staged files holds no lease before its commit, but the
        switch would delete those files with the old library's ``.staging``
        folder, so it counts too until it is committed, cancelled or idle past
        the reaper's limit. Returns ``None`` when nothing recognisable is
        running, and the caller falls back to the coordinator's own words.
        """
        with self._server.folder_structure_commit_lock:
            commit = self._server.folder_structure_commit
            if commit and commit.get("status") in ("queued", "running"):
                return "a folder mapping is still being organised"
        # A LoRA run holds no read lease, and closing the library only stops
        # watching it: its trainer trains on, its GPU lease is given up to the
        # other library's work, and its LoRA is not imported until this
        # library opens again. A queued run counts too: the worker claims it
        # while it is still "queued" and launches it after the close. One read
        # takes every status, so a run the worker starts meanwhile is seen as
        # either queued or running.
        vault = self._server.vault
        if vault is not None:
            runs = [
                run
                for run in training_runs.busy_runs(vault.hub)
                if run["library_uuid"] == vault.library_uuid
            ]
            if runs:
                return f'LoRA training "{runs[0]["name"]}" has not finished'
        for task in list(getattr(self._server, "import_tasks", {}).values()):
            # `library_uuid` is set once the import holds its read lease. A
            # task marked in progress before that holds nothing yet, and the
            # coordinator turns it away once the switch has begun.
            if (
                isinstance(task, dict)
                and task.get("status") == "in_progress"
                and task.get("library_uuid")
            ):
                return "an import is still running"
        # An upload idle past the staging reaper's limit does not hold the
        # library, and it is not evicted here: its next request may still be
        # arriving, holding a lease, and the drain may refuse the switch.
        now_ms = int(time.time() * 1000)
        for session in list(self._server.staging_sessions.values()):
            task = session.get("task")
            if task is not None and task.status in (
                TaskStatus.PENDING,
                TaskStatus.RUNNING,
            ):
                return "an import is still running"
            if (
                session.get("stage") == "staging"
                and session.get("staged_files")
                and now_ms - session["last_update_epoch_ms"]
                <= _STAGING_SESSION_TTL_S * 1000
            ):
                return "pictures are still being uploaded"
        return None

    def _swap(self, target: Library) -> Library:
        """Open the target, then retire the current vault. Never the reverse."""
        # PREPARE: validate the registered target and run its migrations while
        # the current library remains fully available.
        resolved = self._revalidate(target)
        previous = self._server.vault
        previous_library = self._server.library_registry.active_library()
        pre_switch_clients = []
        logger.info(
            "Switching library: %s -> %s (%s)",
            previous.image_root,
            target.name,
            resolved,
        )
        # Before it opens, so no capture or restore here can be using its scratch.
        sweep_snapshot_scratch(resolved)

        try:
            incoming = self._server.build_vault(resolved)
        except Exception as exc:
            # Nothing has been closed yet, so the session simply carries on.
            logger.exception("Could not open library %s; staying put", target.name)
            raise LibrarySwitchError(
                f'Could not open "{target.name}": {exc}. PixlStash is still using '
                f"the library it was already on, and nothing has been changed."
            ) from exc

        old_retirement_started = False
        try:
            # VALIDATE/CONFIGURE: all fallible candidate work happens before
            # the old vault is retired.
            incoming.add_event_listener(self._server.handle_vault_event)
            incoming.auth_service = self._server.auth
            self._server.apply_user_settings_to_vault(incoming)
            self._server.reconcile_library_settings(incoming, target)

            # INVALIDATE/DRAIN OLD: no library-derived cache may survive
            # publication. Vault.close cancels queued work, signals active
            # tasks and joins workers before closing the database.
            clear_stats_cache()
            clear_anomaly_region_cache()
            clear_thumbnails = getattr(
                self._server, "_clear_thumbnail_runtime_cache", None
            )
            if clear_thumbnails is not None:
                clear_thumbnails()
            # Recovery responsibility starts before close: Vault.close() may
            # release workers/DB resources and only then surface an exception.
            # Treat any exception from this point as a retired old handle.
            old_retirement_started = True
            previous.close()
            _bring_up(incoming, "incoming")

            # The candidate is now fully started and admission is still closed.
            # Remove every old-generation capability/artifact before publishing
            # the new runtime, so its first request cannot observe stale IDs.
            self._clear_generation_retained_state(previous.image_root)

            # PUBLISH: requests remain refused while the registry and the two
            # runtime handles cross the same short publication boundary.
            self._server.library_registry.set_active(target.id)
            self._server.vault = incoming
            self._server.auth.vault_db = incoming.db

            # Atomically claim the complete old-generation socket set while
            # admission is still closed. publish_ready() then opens admission;
            # any socket registered after it belongs to the new generation and
            # must not be swept into the old clients' 1012 close.
            pre_switch_clients = self._server.claim_websockets_for_switch()
            self._server.library_coordinator.publish_ready()

            # RETIRE CLIENT VIEWS only after READY. A tab reloads synchronously
            # on this 1012 and must be admitted directly to the target tuple,
            # never observe a transient SWITCHING 503.
            try:
                self._server.close_websocket_snapshot_for_switch(pre_switch_clients)
            except Exception:
                # Publication is already committed and coherent. A socket that
                # fails to close is stale client state, not grounds to roll the
                # server back underneath newly admitted target requests.
                logger.exception("Could not close every pre-switch WebSocket")
        except Exception as exc:
            logger.exception("Library switch to %s failed", target.name)
            if pre_switch_clients:
                try:
                    self._server.close_websocket_snapshot_for_switch(pre_switch_clients)
                except Exception:
                    logger.exception(
                        "Could not close claimed WebSockets after publication failure"
                    )
            try:
                incoming.close()
            except Exception:
                logger.exception("Could not close failed incoming vault")
            if old_retirement_started and previous_library is not None:
                # RECOVER: rebuild the old vault rather than ever publishing a
                # closed handle or leaving auth.vault_db mixed with another DB.
                try:
                    # Idempotent for a normal Vault; ensures a partially failed
                    # close gets one final cleanup attempt before replacement.
                    try:
                        previous.close()
                    except Exception:
                        logger.exception(
                            "Previous vault cleanup raised again during recovery"
                        )
                    recovered = self._server.build_vault(
                        registered_vault_path(self._server.hub, previous_library)
                    )
                    recovered.add_event_listener(self._server.handle_vault_event)
                    recovered.auth_service = self._server.auth
                    self._server.apply_user_settings_to_vault(recovered)
                    self._server.reconcile_library_settings(recovered, previous_library)
                    _bring_up(recovered, "recovered previous")
                    self._server.library_registry.set_active(previous_library.id)
                    self._server.vault = recovered
                    self._server.auth.vault_db = recovered.db
                except Exception as recovery_exc:
                    logger.critical(
                        "Could not recover the previous library after a failed swap",
                        exc_info=True,
                    )
                    self._server.vault = None
                    self._server.auth.vault_db = None
                    self._server.library_coordinator.mark_unavailable()
                    try:
                        self._server.close_all_websockets_for_switch()
                    except Exception:
                        logger.exception("Could not close sockets in fatal state")
                    self._server.request_fatal_shutdown()
                    raise LibrarySwitchError(
                        "The switch failed after the old library closed, and "
                        "PixlStash could not reopen it. Restart the server."
                    ) from recovery_exc
            elif old_retirement_started:
                self._server.vault = None
                self._server.auth.vault_db = None
                self._server.library_coordinator.mark_unavailable()
                self._server.request_fatal_shutdown()
                raise LibrarySwitchError(
                    "The switch retired the old library without a recoverable "
                    "registry entry. Restart the server."
                ) from exc
            raise LibrarySwitchError(
                f'Could not switch to "{target.name}": {exc}. PixlStash is still '
                "using the previous library."
            ) from exc
        active = self._server.library_registry.by_uuid(target.uuid)
        logger.info("Active library is now %s (%s)", active.name, active.path)
        return active

    def promote_pending_vault(self, library: Library) -> Library:
        """Rename a finished first import's database onto ``vault.db``.

        The library keeps its identity, its folder and every row it indexed;
        only the file's name changes, and with it the fact that this folder now
        holds a library at all. Called when a first import's commit finishes
        (``routes/folder_structure.py``), and from nowhere else.

        **This inverts the ordering the rest of this module is built on.** A
        switch opens the incoming vault before retiring the outgoing one, so a
        failed open costs nothing. A rename cannot work that way: the file must
        be closed before it moves, on Windows it cannot even be renamed while a
        handle is open, and there is no second vault to fall back to. So the
        window between close and reopen is real, and the recovery is to reopen
        whichever name the database now has - the rename either happened or it
        did not, and both are openable states.

        Raises:
            LibrarySwitchError: The library is not pending, the rename failed,
                or the database could not be reopened afterwards. The first two
                leave the import unpromoted and the session serving it under
                the temporary name, which is exactly where it already was.
        """
        if not library.pending_import_at:
            raise LibrarySwitchError(
                f'"{library.name}" is already a library; nothing to promote.'
            )
        if not self._lock.acquire(blocking=False):
            raise LibrarySwitchError(_BUSY_MESSAGE)
        try:
            registry = self._server.library_registry
            folder = resolve_path(library.path)
            temporary = os.path.join(folder, library.vault_filename)
            permanent = os.path.join(folder, VAULT_FILENAME)
            if os.path.exists(permanent):
                # Nothing can be promoted onto an existing library. Either the
                # rename already happened and only the mark is stale - which
                # the startup sweep settles - or this folder gained a vault
                # from somewhere else while the import ran.
                raise LibrarySwitchError(
                    f"{permanent} already exists, so the import cannot be "
                    "promoted onto it."
                )

            self._server.library_coordinator.begin_switch()
            outgoing = self._server.vault
            renamed = False
            try:
                clear_stats_cache()
                clear_anomaly_region_cache()
                clear_thumbnails = getattr(
                    self._server, "_clear_thumbnail_runtime_cache", None
                )
                if clear_thumbnails is not None:
                    clear_thumbnails()
                # Closing joins the workers and drops the last connection, which
                # is what lets SQLite clear -wal and -shm. Renaming the main
                # file out from under a live WAL would lose every transaction
                # still in it, so the sidecars are checked, not assumed.
                outgoing.close()
                leftovers = [
                    name
                    for name in (
                        f"{library.vault_filename}-wal",
                        f"{library.vault_filename}-shm",
                    )
                    if os.path.exists(os.path.join(folder, name))
                ]
                if leftovers:
                    raise LibrarySwitchError(
                        "The import's database still has "
                        f"{', '.join(leftovers)} beside it after closing, so "
                        "renaming it would lose what they hold."
                    )
                replace_file(temporary, permanent)
                renamed = True
                # The hub can be on another drive, so nothing else orders the
                # rename before the cleared mark reaches the disk.
                _fsync_directory(folder)
                # After the rename, never before: `Library.vault_path` reads
                # this mark to decide which file it means, so clearing it first
                # would point every reader at a vault.db that is not there yet.
                promoted = registry.finish_pending_import(library.id)
            except Exception as exc:
                # Reopen whichever name the database has now. The rename is the
                # only step between the two, so this is a two-case recovery.
                current = registry.by_uuid(library.uuid)
                if renamed:
                    # The mark names the temporary file until it is cleared,
                    # and clearing it is the step that failed.
                    current = dataclasses.replace(current, pending_import_at=None)
                self._reopen_after_promotion(current, renamed=renamed)
                if isinstance(exc, LibrarySwitchError):
                    raise
                # A second finish is refused once vault.db exists. The startup
                # sweep clears the mark instead.
                next_step = (
                    "Restart PixlStash to finish it."
                    if renamed
                    else "The import can be finished again."
                )
                raise LibrarySwitchError(
                    f'Could not finish the import into "{library.name}": {exc}. '
                    "Nothing was indexed twice and no picture was touched. "
                    f"{next_step}"
                ) from exc

            self._reopen_after_promotion(promoted, renamed=True)
            logger.info(
                "Promoted %s: its first import finished and %s is now %s",
                promoted.name,
                library.vault_filename,
                VAULT_FILENAME,
            )
            return promoted
        finally:
            self._lock.release()

    def discard_pending_library(self, library: Library) -> Library:
        """Undo a first import: the folder goes back to being the owner's folder.

        The answer to the import question was "no" - an abort, the wizard
        closed, or a crash the startup sweep is clearing up - and a folder the
        owner backed out of must be exactly as PixlStash found it. So this
        deletes the temporary database, the thumbnails this import made, and
        the registration, and leaves every picture file untouched.

        The session lands on the scratch library, and the owner is asked about
        a folder again. Switching first is not a nicety: the database cannot be
        deleted while it is the one being served, and the switch is what drains
        the workers off it.

        Returns:
            The library the session is now on.

        Raises:
            LibrarySwitchError: The library is not pending, or the session
                could not be moved off it. Nothing is deleted in either case.
        """
        if not library.pending_import_at:
            raise LibrarySwitchError(
                f'"{library.name}" is a library, not an unfinished import; '
                "discarding it would delete something the owner kept."
            )
        landed = self.switch_to_scratch_library(leaving=library)
        self._remove_unfinished_import(library)
        return landed

    def give_back_unopened_imports(self, path: str) -> None:
        """Undo the unfinished imports that keep *path* from being added.

        Only those that are not the open library: nobody can finish or discard
        them any more (``LibraryRegistry.unopened_imports``). Without this, the
        folder could not be added again until the next start cleared them up.

        Raises:
            LibrarySwitchError: A switch is running, and it may be the one that
                opens this import. Nothing is deleted.
        """
        registry = self._server.library_registry
        if not registry.unopened_imports(path):
            return
        if not self._lock.acquire(blocking=False):
            raise LibrarySwitchError(_BUSY_MESSAGE)
        try:
            # Read again: a switch may have opened one before the lock was ours.
            for library in registry.unopened_imports(path):
                self._remove_unfinished_import(library)
        finally:
            self._lock.release()

    def _remove_unfinished_import(self, library: Library) -> None:
        """Delete what an import that is not open made, and its registration."""
        folder = resolve_path(library.path)
        temporary = os.path.join(folder, library.vault_filename)
        owned = owns_pending_import_folder(library)
        # Only now: the vault is closed and nothing is serving out of it.
        if owned:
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
                    logger.warning(
                        "Could not remove %s after the import was discarded: %s. "
                        "It is a database of an import nobody kept and can be "
                        "deleted by hand.",
                        path,
                        exc,
                    )
        else:
            logger.warning(
                "Not removing files from %s: it holds no temporary database from "
                "this library's own import, so they are not ours to delete. The "
                "registration is dropped and the folder is left as it is.",
                folder,
            )
        self._server.library_registry.forget(library.id)
        logger.info(
            "Discarded the unfinished import into %s; %s is gone and the "
            "folder is as it was",
            folder,
            os.path.basename(temporary),
        )

    def switch_to_scratch_library(
        self, *, leaving: Optional[Library] = None
    ) -> Library:
        """Move the session onto a library that is not the owner's folder.

        Where a discard lands. The scratch library lives beside the hub in the
        app's own directory, is created the first time it is needed and reused
        after that, and is never deleted by a discard: it holds nothing worth
        deleting. An empty library is also the screen that offers to point
        PixlStash at a folder, which is the whole point of landing here.
        """
        registry = self._server.library_registry
        folder = registry.scratch_folder()
        resolved = resolve_path(folder)
        existing = next(
            (lib for lib in registry.list_libraries() if lib.path == resolved),
            None,
        )
        if existing is None:
            os.makedirs(folder, exist_ok=True)
            # A vault already there and unregistered is a previous scratch
            # library this hub has lost track of - a hub reset, a restore.
            # Attaching keeps whatever is in it; creating would refuse.
            if os.path.isfile(os.path.join(resolved, VAULT_FILENAME)):
                existing = registry.attach(
                    folder,
                    _SCRATCH_LIBRARY_NAME,
                    unique_name=False,
                    check_folder_overlap=False,
                )
            else:
                existing = registry.create(
                    folder, _SCRATCH_LIBRARY_NAME, check_folder_overlap=False
                )
        if leaving is not None and existing.uuid == leaving.uuid:
            raise LibrarySwitchError(
                "The scratch library cannot be discarded; it is where a discard lands."
            )
        if existing.is_active:
            return existing
        return self.switch_to(existing.uuid)

    def downgrade_active_library(self) -> tuple[Library, str]:
        """Take the open library down to the last release, and keep it closed.

        Drains and closes the vault as a switch does, backs it up and runs the
        newer migrations' downgrades. Then the server stays in ``UNAVAILABLE``:
        reopening would run this build's migrations and undo the downgrade, so
        the next thing to open the library must be the release.

        Returns:
            The library, and the path of the backup taken before the downgrade.

        Raises:
            LibrarySwitchError: No library is open, the library is busy, or
                the downgrade failed. The library is reopened when it can be,
                as it was before.
        """
        if not self._lock.acquire(blocking=False):
            raise LibrarySwitchError(_BUSY_MESSAGE)
        try:
            library = self._server.library_registry.active_library()
            if library is None or self._server.vault is None:
                raise LibrarySwitchError("No library is open.")
            vault_path = library.vault_path
            try:
                self._server.library_coordinator.begin_switch()
            except RuntimeError as exc:
                busy = self._what_is_holding_the_library()
                if busy:
                    raise LibrarySwitchError(
                        f"This library is busy: {busy}. Let it finish, or stop "
                        "it, then downgrade."
                    ) from exc
                raise LibrarySwitchError(str(exc)) from exc
            # No cache is cleared: nothing is served again on success, and a
            # failure reopens this same library, whose ids the caches hold.
            try:
                self._server.vault.close()
                backup = downgrade_vault_file(vault_path)
            except Exception as exc:
                logger.exception("Could not downgrade %s", vault_path)
                # Reopening upgrades whatever the downgrade left back to head.
                self._reopen(
                    library,
                    "not downgraded",
                    f'Downgrading "{library.name}" failed, and PixlStash could '
                    "not reopen it afterwards. Restart PixlStash.",
                )
                raise LibrarySwitchError(
                    f'Could not downgrade "{library.name}": {exc}. It is open '
                    "again, as it was."
                ) from exc
            self._server.vault = None
            self._server.auth.vault_db = None
            self._server.library_coordinator.mark_unavailable()
            # They read server.vault on their own timers; with none left they
            # would fail on every pass until the process exits.
            watcher = getattr(self._server, "_edit_copy_watcher", None)
            if watcher is not None:
                self._server._edit_copy_watcher = None
                watcher.stop()
            refresher = getattr(self._server, "smart_set_refresher", None)
            if refresher is not None:
                refresher.close()
            logger.info(
                "Library %s is downgraded for PixlStash %s and stays closed "
                "until this server stops",
                library.name,
                LAST_RELEASE,
            )
            return library, backup
        finally:
            self._lock.release()

    def _reopen_after_promotion(self, library: Library, *, renamed: bool) -> None:
        """Open *library* again and publish it, or take the server down trying.

        There is no second vault to fall back on here - see
        :meth:`promote_pending_vault` - so a failure to reopen is fatal in the
        same way the switch's own unrecoverable branch is: the alternative is
        serving requests against a closed handle.
        """
        self._reopen(
            library,
            "promoted" if renamed else "unpromoted",
            f'The import into "{library.name}" finished, but PixlStash '
            "could not reopen the library afterwards. Restart the server; "
            "nothing was lost.",
        )

    def _reopen(self, library: Library, label: str, fatal_message: str) -> None:
        """Open *library* again and publish it, or take the server down trying."""
        try:
            incoming = self._server.build_vault(
                registered_vault_path(self._server.hub, library)
            )
            incoming.add_event_listener(self._server.handle_vault_event)
            incoming.auth_service = self._server.auth
            self._server.apply_user_settings_to_vault(incoming)
            self._server.reconcile_library_settings(incoming, library)
            _bring_up(incoming, label)
            self._server.vault = incoming
            self._server.auth.vault_db = incoming.db
            pre_switch_clients = self._server.claim_websockets_for_switch()
            self._server.library_coordinator.publish_ready()
            try:
                self._server.close_websocket_snapshot_for_switch(pre_switch_clients)
            except Exception:
                logger.exception("Could not close every pre-promotion WebSocket")
        except Exception as exc:
            logger.critical(
                "Could not reopen %s (%s)", library.name, label, exc_info=True
            )
            self._server.vault = None
            self._server.auth.vault_db = None
            self._server.library_coordinator.mark_unavailable()
            try:
                self._server.close_all_websockets_for_switch()
            except Exception:
                logger.exception("Could not close sockets in fatal state")
            self._server.request_fatal_shutdown()
            raise LibrarySwitchError(fatal_message) from exc

    def _revalidate(self, target: Library) -> str:
        """Re-check the registered path immediately before opening it.

        ``attach`` validated this folder once, possibly weeks ago. Between then
        and now a drive can have been unplugged, a network share remounted, or a
        symlink repointed, and this is the moment a SQLite file gets opened with
        write authority and migrated. Cheap check, one real failure mode.
        """
        resolved = resolve_path(target.path)
        if not os.path.isdir(resolved):
            raise LibrarySwitchError(
                f'"{target.name}" is not where PixlStash left it ({resolved}). '
                "Reconnect the drive, or point the library at its new location, "
                "then try again."
            )
        # A library still on its first import is validated under the temporary
        # name, because that is where its database is. It must stay openable:
        # it is the library the owner just pointed at, and the import they are
        # about to answer for runs against this very vault. What it must not be
        # is *listed* as somewhere to switch to, which `list_libraries` handles.
        try:
            vault_path = validate_vault_folder(resolved, filename=target.vault_filename)
        except LibraryError as exc:
            raise LibrarySwitchError(
                f'"{target.name}" no longer looks like a library: {exc}'
            ) from exc

        # Folder validation is diagnostic only. Fingerprint and revision are
        # decisive on VaultDatabase's securely guarded initial connection,
        # which is also the connection handed to Alembic.
        del vault_path
        return registered_vault_path(self._server.hub, target)


def switching_state_of(server: Optional["Server"]) -> SwitchState:
    """Return a server's switch state, defaulting to READY when it has none."""
    service = getattr(server, "library_switch", None)
    return service.state if service is not None else SwitchState.READY
