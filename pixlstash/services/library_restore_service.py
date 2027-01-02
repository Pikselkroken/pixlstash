"""Restore a backup archive into a new library, and make it the one that opens.

The counterpart to :mod:`pixlstash.services.library_backup_service`. Reading a
backup back used to be documented as "unpack the tar yourself", which is fine
advice about the tar and wrong about everything else - unpacking is not the hard
part:

**The library files are archived under ``images/``, but a library wants them
beside ``vault.db``.** A hand-unpacked archive therefore produces a folder shape
that ``attach`` refuses, and the fix is not guessable from the error.

**The hub, not ``server-config.json``, decides which library opens** (see
``Server._create_vault``'s note: "From then on the registry's active row wins").
So restoring the pictures and pointing ``image_root`` at them does nothing at
all. The archived ``hub.db`` has to become the installation's hub - which is
also what brings the owner's password and that library's API tokens back, the
thing a restore is actually for.

**Nothing is overwritten and nothing is deleted.** The restored library goes to
a folder that must not already hold anything, and the current
``server-config.json`` and ``hub.db`` are *moved* into a timestamped
``pre-restore-*`` directory beside themselves rather than replaced. Because the
hub is resolved as ``dirname(server-config.json)/hub.db``, that directory is
directly launchable: ``pixlstash-server --server-config <it>/server-config.json``
reopens the previous installation exactly as it was. The old library folder is
never touched at all.

That is the whole safety story, and it is structural rather than procedural:
there is no destructive step to get wrong, only two renames that a printed
command undoes.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import tarfile
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

import zstandard
from tqdm import tqdm

from pixlstash.hub.registry import VAULT_FILENAME
from pixlstash.pixl_logging import get_logger
from pixlstash.server_config_io import RETIRED_RENDER_SWEEP_KEY, SHARE_LINK_RESET_KEY
from pixlstash.startup_permissions import makedirs_private
from pixlstash.trusted_sqlite import create_private_temp_file
from pixlstash.services.library_backup_service import (
    BackupError,
    _required_internal_files,
    human_bytes,
)
from pixlstash.utils.atomic_write import replace_file, write_json_atomic
from pixlstash.utils.system_utils import space_shortfall
from pixlstash.utils.sqlite_uri import sqlite_file_uri

logger = get_logger(__name__)


def progress_disabled() -> bool:
    """Whether to suppress progress bars, decided here rather than by tqdm.

    ``disable=None`` looks like it means "auto-detect a terminal", but tqdm
    wraps ``file`` in ``DisableOnWriteError`` *before* testing ``isatty``, so
    what it actually does depends on that wrapper forwarding the call. Deciding
    it from ``sys.stderr`` directly is one line, says what it means, and is
    testable - which matters because the failure mode is silent either way: a
    bar that never draws, or a cron log full of redrawn ones.
    """
    return not (hasattr(sys.stderr, "isatty") and sys.stderr.isatty())


# `pixlstash.app.SERVER_CONFIG_PATH`'s basename. Spelled out rather than
# imported: importing `pixlstash.app` from the CLI would pull the whole server
# in to learn one filename.
SERVER_CONFIG_FILENAME = "server-config.json"

# Every extracted file, not just the databases. Writing them at the process
# umask would be looser than what came out of the library: `hub.db` is 0600 by
# contract (``hub/db.py``) and snapshot archives are chmodded 0600 on the way in
# (``snapshot_service``), so an extract at 0644 would silently *undo* that
# hardening for the exact files that carry credentials. Applied to pictures too
# rather than classifying members - the restored folder is 0700 either way, so
# uniform owner-only costs nothing and leaves no member to get wrong.
RESTORED_FILE_MODE = 0o600

# zstd's frame magic, so a renamed archive is still read correctly. The CLI's
# `--no-compress` writes a plain tar and users rename backups.
_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"

# What to assume a zstd archive expands to when its header does not say.
# Measured against this repo's own backups, whose payload is dominated by
# already-compressed image data; the databases compress far better but are a
# small share of the bytes.
_UNKNOWN_RATIO = 1.6

# Exactly what a backup archive may contain. Anything else is refused rather
# than ignored: an archive holding a member this does not recognise is not one
# of ours, and quietly skipping it would restore a partial library.
_MANIFEST_NAME = "manifest.json"
_HUB_NAME = "hub.db"
_IMAGES_PREFIX = "images/"

# Moved aside together, because they are one unit: the hub is located relative
# to the config file, so separating them would leave neither directory
# launchable. The sidecars carry committed transactions and must travel with
# the database.
_CONFIG_PAIR = (
    SERVER_CONFIG_FILENAME,
    _HUB_NAME,
    f"{_HUB_NAME}-wal",
    f"{_HUB_NAME}-shm",
)


class RestoreError(RuntimeError):
    """The restore could not be completed, with a message for the terminal."""


@dataclass
class RestorePlan:
    """What a restore is about to do, so the CLI can describe it before asking."""

    archive: str
    library_name: str
    library_uuid: str
    picture_count: int
    created_at: str
    source_path: str
    metadata_only: bool
    reference_folders: list[str]
    library_folder: str
    config_dir: str
    preserved_dir: str
    other_libraries: int
    space_warning: Optional[str] = None
    #: How many files the manifest says the archive holds; None for a backup
    #: whose manifest does not record it.
    file_count: Optional[int] = None

    @property
    def preserved_config(self) -> str:
        """The launchable ``--server-config`` path for the previous install."""
        return os.path.join(self.preserved_dir, SERVER_CONFIG_FILENAME)


@dataclass
class RestoreResult:
    """What a completed restore wrote, for the CLI to report."""

    plan: RestorePlan
    file_count: int
    had_previous_config: bool


class _WholeArchiveTarInfo(tarfile.TarInfo):
    """A member header that only the end-of-archive marker may end the archive at.

    Past the first member, tarfile ends the member list quietly at a header
    that is damaged, cut short or missing, so a damaged or truncated archive
    would read as a shorter one and restore part of a library. It also takes
    any all-zero block for the marker, which is what a zeroed header or a
    zero-filled tail holds, so the marker counts only where the stream ends
    with it.
    """

    @classmethod
    def fromtarfile(cls, tar):
        try:
            return super().fromtarfile(tar)
        except tarfile.EOFHeaderError:
            # tarfile writes the marker as two zero blocks, then pads with
            # zeros to a whole record: at most one record after the block just
            # read.
            rest = tar.fileobj.read(tarfile.RECORDSIZE + 1)
            if len(rest) > tarfile.RECORDSIZE or any(rest):
                raise tarfile.ReadError(
                    "it is damaged (more follows its end-of-archive marker)"
                ) from None
            raise
        except tarfile.HeaderError as exc:
            raise tarfile.ReadError(f"it is damaged or cut short ({exc})") from exc


def _open_archive_stream(handle):
    """Return a tar stream over *handle*, transparently zstd-decompressing."""
    prefix = handle.read(len(_ZSTD_MAGIC))
    handle.seek(0)
    if prefix == _ZSTD_MAGIC:
        reader = zstandard.ZstdDecompressor().stream_reader(handle)
        return tarfile.open(fileobj=reader, mode="r|", tarinfo=_WholeArchiveTarInfo)
    return tarfile.open(fileobj=handle, mode="r|", tarinfo=_WholeArchiveTarInfo)


def _safe_member_target(member: tarfile.TarInfo, root: str) -> Optional[str]:
    """Return where *member* may be written, or None if it is not part of a backup.

    Every rejection here is a refusal rather than a skip. Directory members are
    the one exception: the extraction creates parents itself, so they carry no
    information and are simply not written.

    A hard link among the library files passes; what it links to is judged by
    :func:`_extract`, which knows what is already unpacked.

    Raises:
        RestoreError: The member is unsafe (absolute, traversing, or neither a
            regular file nor such a hard link) or is not something a backup
            archive contains.
    """
    # What steers a path here: on Windows a backslash separates folders, elsewhere
    # it is a character of the name. Normalise before any check, so traversal is
    # evaluated against the name that will be used.
    name = member.name.replace(os.sep, "/")
    while name.startswith("./"):
        name = name[2:]
    if not name or name != os.path.normpath(name).replace(os.sep, "/"):
        raise RestoreError(
            f"Refusing archive member with an unsafe name: {member.name}"
        )
    if name.startswith("/") or ".." in name.split("/"):
        raise RestoreError(
            f"Refusing archive member outside the archive: {member.name}"
        )
    # A component like `C:evil` makes `os.path.join` discard everything to its
    # left on Windows. Elsewhere it is an ordinary name (a folder called "9:16")
    # and `splitdrive` finds no drive. The suite runs this with Windows' own path
    # module, so the refusal is proved on Linux too.
    if any(os.path.splitdrive(part)[0] for part in name.split("/")):
        raise RestoreError(
            f"Refusing archive member with a drive-qualified name: {member.name}"
        )

    if member.isdir():
        return None
    if not member.isreg() and not (member.islnk() and name.startswith(_IMAGES_PREFIX)):
        # Symlinks, devices and fifos. A backup writes none of them
        # (library_backup_service refuses them on the way in), so one here means
        # the archive was built or edited by something else. The same goes for
        # a manifest or a database that is a hard link.
        raise RestoreError(f"Refusing non-regular archive member: {member.name}")

    if name in (_MANIFEST_NAME, VAULT_FILENAME, _HUB_NAME):
        return _contained(os.path.join(root, name), root, member)
    if name.startswith(_IMAGES_PREFIX):
        # The whole point: `images/a/b.jpg` in the archive is `a/b.jpg` in the
        # library, beside vault.db rather than under a subfolder.
        relative = name[len(_IMAGES_PREFIX) :]
        if not relative:
            return None
        target = os.path.join(root, "library", *relative.split("/"))
        return _contained(target, root, member)
    raise RestoreError(
        f"{member.name} is not part of a PixlStash backup. Refusing to restore "
        "an archive this did not write."
    )


def _contained(target: str, root: str, member: tarfile.TarInfo) -> str:
    """Prove *target* is inside *root*, whatever the name checks concluded.

    The name checks above reason about the string; this reasons about the path
    that was actually built, and the two can disagree. On Windows a component
    carrying a drive letter makes ``os.path.join`` discard everything to its
    left - ``join(r"\\scratch\\library", "C:evil")`` is ``"C:evil"`` - so a
    member named ``images/C:evil`` passes every check above and lands outside
    the staging directory. One containment test closes that and any sibling of
    it, and costs nothing per member.
    """
    resolved = os.path.normcase(os.path.abspath(target))
    root_resolved = os.path.normcase(os.path.abspath(root))
    try:
        contained = os.path.commonpath((root_resolved, resolved)) == root_resolved
    except ValueError:
        # Different drives on Windows: not merely uncontained, but proof the
        # member steered the path somewhere else entirely.
        contained = False
    if not contained:
        raise RestoreError(
            f"Refusing archive member that resolves outside the restore "
            f"directory: {member.name}"
        )
    return target


def _extract(archive: str, scratch: str) -> int:
    """Stream *archive* into *scratch*, validating every member. Returns file count."""
    staged = os.path.join(scratch, "library")
    os.makedirs(staged, exist_ok=True)
    count = 0
    # The library files unpacked so far, by member name: all a hard link may name.
    unpacked: dict[str, str] = {}
    try:
        archive_size = os.path.getsize(archive)
        with open(archive, "rb") as handle:
            # Measured against the *archive* rather than the extracted files:
            # the tar is read as a stream, so the member count is not known
            # until the end, but how far into the file we have read is known
            # exactly and maps to the wait. Suppressed off a terminal (see
            # `progress_disabled`), keeping scripted restores quiet; it draws
            # on stderr, so stdout stays the report.
            with (
                _open_archive_stream(handle) as tar,
                tqdm(
                    total=archive_size,
                    unit="B",
                    unit_scale=True,
                    unit_divisor=1024,
                    desc="Restoring",
                    disable=progress_disabled(),
                    leave=False,
                ) as bar,
            ):
                for member in tar:
                    target = _safe_member_target(member, scratch)
                    # Advance by however much of the archive that member cost,
                    # including the ones skipped above. `update` with a delta
                    # keeps tqdm's own redraw throttling, which `n = ...` plus
                    # `refresh()` would defeat on an archive of small files.
                    bar.update(max(0, min(handle.tell(), archive_size) - bar.n))
                    if target is None:
                        continue
                    os.makedirs(os.path.dirname(target), exist_ok=True)
                    if member.islnk():
                        # PixlStash 2.1.1 and older stored a file's second name
                        # this way. The linked name is only looked up, never
                        # used as a path, and the file is copied, not linked.
                        linked = unpacked.get(member.linkname)
                        if linked is None:
                            raise RestoreError(
                                f"Refusing hard link {member.name} to "
                                f"{member.linkname}, which is not a library file "
                                "already unpacked from this archive"
                            )
                        shutil.copyfile(linked, target)
                    else:
                        source = tar.extractfile(member)
                        if source is None:
                            raise RestoreError(
                                f"Could not read {member.name} from {archive}"
                            )
                        with source, open(target, "wb") as out:
                            shutil.copyfileobj(source, out)
                        if member.name.startswith(_IMAGES_PREFIX):
                            unpacked[member.name] = target
                    os.chmod(target, RESTORED_FILE_MODE)
                    count += 1
    except RestoreError:
        raise
    # ValueError: tarfile raises it, not a TarError, on a malformed pax sparse
    # header.
    except (OSError, tarfile.TarError, ValueError, zstandard.ZstdError) as exc:
        raise RestoreError(f"Could not read the archive {archive}: {exc}") from exc
    return count


def _read_manifest(scratch: str, archive: str) -> dict:
    """Load and sanity-check the archive's manifest."""
    path = os.path.join(scratch, _MANIFEST_NAME)
    if not os.path.isfile(path):
        raise RestoreError(
            f"{archive} has no {_MANIFEST_NAME}, so it is not a PixlStash backup."
        )
    try:
        with open(path, "r", encoding="utf-8") as handle:
            loaded = json.load(handle)
    # RecursionError, not ValueError, is what a deeply nested document raises.
    except (OSError, ValueError, RecursionError) as exc:
        raise RestoreError(
            f"{archive} has an unreadable {_MANIFEST_NAME}: {exc}"
        ) from exc
    if not isinstance(loaded, dict) or not loaded.get("library_uuid"):
        raise RestoreError(f"{archive} has a {_MANIFEST_NAME} without a library uuid.")
    # A new dict, so validating never edits what was loaded. The defaults are
    # what a manifest without these fields means, and built per call so no two
    # plans share one folder list.
    manifest = {
        "picture_count": 0,
        "reference_folders": [],
        "metadata_only": False,
        "file_count": None,
        **loaded,
    }
    picture_count = manifest["picture_count"]
    # bool is an int subclass, so ``true`` would pass the int check as 1.
    if (
        isinstance(picture_count, bool)
        or not isinstance(picture_count, int)
        or picture_count < 0
    ):
        raise RestoreError(
            f"{archive} has a malformed {_MANIFEST_NAME}: picture_count is not "
            "a whole number of zero or more."
        )
    folders = manifest["reference_folders"]
    if not isinstance(folders, list) or not all(
        isinstance(folder, str) for folder in folders
    ):
        raise RestoreError(
            f"{archive} has a malformed {_MANIFEST_NAME}: reference_folders is "
            "not a list of folder paths."
        )
    if not isinstance(manifest["metadata_only"], bool):
        raise RestoreError(
            f"{archive} has a malformed {_MANIFEST_NAME}: metadata_only is not "
            "true or false."
        )
    file_count = manifest["file_count"]
    if file_count is not None and (
        isinstance(file_count, bool)
        or not isinstance(file_count, int)
        or file_count < 0
    ):
        raise RestoreError(
            f"{archive} has a malformed {_MANIFEST_NAME}: file_count is not a "
            "whole number of zero or more."
        )
    return manifest


def _lacks_a_catalogued_file(scratch: str) -> bool:
    """Whether the unpacked ``vault.db`` names a library file that was not unpacked."""
    staged = os.path.join(scratch, "library")
    vault = os.path.join(scratch, VAULT_FILENAME)
    try:
        conn = sqlite3.connect(
            sqlite_file_uri(vault, read_only=True), uri=True, timeout=5
        )
        try:
            required = _required_internal_files(conn, staged)
        finally:
            conn.close()
    # UnicodeDecodeError: see `_count_other_libraries`.
    except (BackupError, sqlite3.Error, UnicodeDecodeError) as exc:
        raise RestoreError(f"The archived library is not readable: {exc}") from exc
    return not all(os.path.isfile(path) for path in required)


def _require_extracted_members(scratch: str, archive: str) -> None:
    """Check the databases a full extraction must have produced.

    Separate from :func:`_read_manifest` because the plan reads the manifest out
    of a *partial* extraction - the peek deliberately stops before ``vault.db``
    - and folding the two together made planning demand a file it had chosen not
    to unpack.
    """
    for required in (VAULT_FILENAME, _HUB_NAME):
        if not os.path.isfile(os.path.join(scratch, required)):
            raise RestoreError(
                f"{archive} is missing {required}; it cannot be restored."
            )


def _require_empty_destination(folder: str) -> None:
    """Refuse anything that would put the restored library on top of something."""
    if os.path.islink(folder):
        raise RestoreError(
            f"Refusing to restore through symlink {folder}. Name a new folder."
        )
    if not os.path.exists(folder):
        return
    if not os.path.isdir(folder):
        raise RestoreError(f"{folder} already exists and is not a folder.")
    if os.listdir(folder):
        raise RestoreError(
            f"{folder} already has contents. Restore names a NEW folder so that "
            "nothing can be overwritten; pick a path that does not exist yet."
        )


def _assert_server_not_running(hub_path: str) -> None:
    """Refuse while the hub is held open, which means PixlStash is running.

    The restore moves ``hub.db`` and its WAL sidecar. Doing that under a live
    server hands it a database that is no longer there, and loses whatever the
    WAL had not yet checkpointed. An exclusive lock is the test: every open
    connection to a WAL database keeps a shared lock on the file, so the lock
    is refused while the server has the hub open, even when it is idle and
    holds no write lock.
    """
    if not os.path.isfile(hub_path):
        return
    try:
        conn = sqlite3.connect(hub_path, timeout=0.5)
    except sqlite3.Error as exc:
        raise RestoreError(
            f"Could not check whether {hub_path} is in use: {exc}"
        ) from exc
    try:
        conn.execute("PRAGMA locking_mode=EXCLUSIVE")
        conn.execute("BEGIN EXCLUSIVE")
        conn.rollback()
    except sqlite3.OperationalError as exc:
        raise RestoreError(
            f"{hub_path} is locked, which means PixlStash is running. Stop the "
            "server (and close the desktop app) and run this again."
        ) from exc
    finally:
        conn.close()


def _estimated_extracted_bytes(archive: str) -> tuple[int, bool]:
    """Estimate what *archive* expands to, and whether the figure is exact.

    zstd records the uncompressed size in the frame header only when the writer
    knew it up front. Backups are written with ``stream_writer``, which does not,
    so this is usually a guess - and it says which it is rather than quietly
    presenting one as the other.

    The fallback multiplier is deliberately mild. A library is mostly JPEG and
    PNG, which barely compress; the databases compress well but are the small
    part. Guessing high would cry wolf on every restore, which trains people to
    answer "y" without reading.

    Returns:
        The estimated byte count and whether it came from the frame header.
    """
    compressed = os.path.getsize(archive)
    try:
        with open(archive, "rb") as handle:
            prefix = handle.read(len(_ZSTD_MAGIC))
            handle.seek(0)
            if prefix != _ZSTD_MAGIC:
                # A plain tar is its own uncompressed size.
                return compressed, True
            size = zstandard.frame_content_size(handle.read(24))
    except (OSError, zstandard.ZstdError):
        return int(compressed * _UNKNOWN_RATIO), False
    if size is not None and size > 0:
        return int(size), True
    return int(compressed * _UNKNOWN_RATIO), False


def _announce_start(plan: "RestorePlan") -> None:
    """Say what is about to happen, before the bar takes over the line."""
    print(
        f"Reading {plan.archive}\nRestoring into {plan.library_folder}",
        file=sys.stderr,
    )


def _peek(archive: str) -> tuple[dict, str, str]:
    """Read the manifest and hub out of *archive* without unpacking the library.

    This is what lets the confirmation come *before* the copy. A backup writes
    ``manifest.json``, ``vault.db`` and ``hub.db`` before any picture, so the
    few members needed to describe a restore - its name, its picture count, the
    other registrations its hub carries - are at the front of the stream and
    reading them costs nothing on a 60 GB archive. Extracting the whole thing
    first and asking afterwards, which is what this used to do, made the user
    wait through the entire restore to be asked whether they wanted it.

    Returns:
        The manifest, the path to the extracted hub copy, and the temporary
        directory holding it, which the caller must remove.

    Raises:
        RestoreError: The archive is unreadable or is not a PixlStash backup.
    """
    peek_dir = tempfile.mkdtemp(prefix="pixlstash-restore-peek-")
    wanted = {_MANIFEST_NAME, _HUB_NAME}
    found: set[str] = set()
    try:
        with open(archive, "rb") as handle:
            with _open_archive_stream(handle) as tar:
                for member in tar:
                    name = member.name.replace("\\", "/").lstrip("./")
                    if name not in wanted or not member.isreg():
                        continue
                    source = tar.extractfile(member)
                    if source is None:
                        continue
                    target = os.path.join(peek_dir, name)
                    with source, open(target, "wb") as out:
                        shutil.copyfileobj(source, out)
                    os.chmod(target, RESTORED_FILE_MODE)
                    found.add(name)
                    if found == wanted:
                        # Everything needed is at the front; stop rather than
                        # stream past every picture in the archive.
                        break
    except (OSError, tarfile.TarError, ValueError, zstandard.ZstdError) as exc:
        remove_scratch(peek_dir)
        raise RestoreError(f"Could not read the archive {archive}: {exc}") from exc
    except BaseException:
        remove_scratch(peek_dir)
        raise

    missing = wanted - found
    if missing:
        remove_scratch(peek_dir)
        raise RestoreError(
            f"{archive} is missing {', '.join(sorted(missing))}; it is not a "
            "PixlStash backup this can restore."
        )
    try:
        manifest = _read_manifest(peek_dir, archive)
    except BaseException:
        remove_scratch(peek_dir)
        raise
    return manifest, os.path.join(peek_dir, _HUB_NAME), peek_dir


def plan_restore(
    archive: str,
    folder: str,
    hub_path: str,
) -> RestorePlan:
    """Describe the restore without unpacking it, so the caller can ask first.

    Reads only the manifest and hub out of the archive (see :func:`_peek`), so
    nothing large is written and nothing outside a small temporary directory is
    touched. The library itself is unpacked by :func:`perform_restore`, after
    the caller has confirmed.

    Raises:
        RestoreError: The archive, the destination, or the installation state
            makes the restore impossible.
    """
    archive = os.path.abspath(os.path.expanduser(archive))
    if not os.path.isfile(archive):
        raise RestoreError(f"No archive at {archive}.")
    folder = os.path.abspath(os.path.expanduser(folder))
    _require_empty_destination(folder)

    config_dir = os.path.dirname(os.path.abspath(hub_path))
    _assert_server_not_running(hub_path)

    manifest, hub_copy, peek_dir = _peek(archive)
    try:
        other_libraries = _count_other_libraries(
            hub_copy, str(manifest["library_uuid"])
        )
    finally:
        remove_scratch(peek_dir)

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return RestorePlan(
        archive=archive,
        library_name=str(manifest.get("library_name") or "(unnamed)"),
        library_uuid=str(manifest["library_uuid"]),
        picture_count=manifest["picture_count"],
        created_at=str(manifest.get("created_at") or "unknown"),
        source_path=str(manifest.get("source_path") or "unknown"),
        metadata_only=manifest["metadata_only"],
        reference_folders=manifest["reference_folders"],
        library_folder=folder,
        config_dir=config_dir,
        preserved_dir=os.path.join(config_dir, f"pre-restore-{stamp}"),
        other_libraries=other_libraries,
        space_warning=_space_warning(archive, folder),
        file_count=manifest["file_count"],
    )


def _space_warning(archive: str, folder: str) -> Optional[str]:
    """Return a sentence about a likely shortfall, or None when it should fit.

    Returned rather than prompted: the CLI already asks one question about the
    whole restore, and a second prompt for this would be two questions about
    the same decision. Measured against the filesystem the library will land
    on, which is where the bytes actually go.
    """
    needed, exact = _estimated_extracted_bytes(archive)
    shortfall = space_shortfall(os.path.dirname(folder) or ".", needed)
    if shortfall is None:
        return None
    required, free = shortfall
    qualifier = "needs" if exact else "looks like it needs roughly"
    return (
        f"{os.path.dirname(folder) or '.'} may not have room: this restore "
        f"{qualifier} {human_bytes(required)} including 10% headroom, and only "
        f"{human_bytes(free)} is free."
    )


def _count_other_libraries(hub_copy: str, library_uuid: str) -> int:
    """How many *other* registrations the archived hub carries."""
    try:
        conn = sqlite3.connect(
            sqlite_file_uri(hub_copy, read_only=True), uri=True, timeout=5
        )
    except sqlite3.Error as exc:
        raise RestoreError(f"The archived hub could not be opened: {exc}") from exc
    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM library WHERE uuid != ?", (library_uuid,)
        ).fetchone()
        return int(row[0]) if row else 0
    # sqlite3 raises UnicodeDecodeError when its message quotes damaged schema
    # text that is not UTF-8.
    except (sqlite3.Error, UnicodeDecodeError) as exc:
        raise RestoreError(f"The archived hub is not readable: {exc}") from exc
    finally:
        conn.close()


#: The library columns carried over from the live hub, in registry order.
_CARRIED_LIBRARY_COLUMNS = (
    "uuid, vault_uuid, name, path, created_at, attached_at, detached_at, "
    "attached, notes, pending_import_at, pending_import_kept"
)


def _carry_live_registrations(hub, live_hub_path: str, restored_uuid: str) -> int:
    """Re-register the live hub's other libraries in the restored hub, unchanged.

    A restore replaces the hub's credentials and settings with the archive's, as
    it always has. It must not also unregister the owner's other libraries, so
    every live row except the restored library's is copied across as it stands:
    same uuid, name, path, attachment and notes, and never active. The live
    ``library_uuid_issued`` ledger is merged in too, so no uuid the live hub has
    issued can be issued again.

    Nothing from the archive's other rows is added: those were forgotten before
    this runs. A clash that would make the copy ambiguous is refused, and
    refused before anything is installed.

    Args:
        hub: The staged hub, already pointed at the restored library.
        live_hub_path: The installation's hub, still in place at this point.
        restored_uuid: The restored library's uuid, excluded from the copy.

    Returns:
        How many live registrations were carried.

    Raises:
        RestoreError: The live hub cannot be read, or a live row clashes with the
            restored one.
    """
    if not os.path.isfile(live_hub_path):
        return 0
    try:
        live = sqlite3.connect(
            sqlite_file_uri(live_hub_path, read_only=True), uri=True, timeout=5
        )
    except sqlite3.Error as exc:
        raise RestoreError(
            f"The current hub at {live_hub_path} could not be read, so its library "
            f"registrations cannot be kept: {exc}. Nothing was changed."
        ) from exc
    try:
        rows = live.execute(
            f"SELECT {_CARRIED_LIBRARY_COLUMNS} FROM library WHERE uuid != ?",
            (restored_uuid,),
        ).fetchall()
        issued = live.execute(
            "SELECT uuid, issued_at, first_path FROM library_uuid_issued"
        ).fetchall()
    except sqlite3.Error as exc:
        raise RestoreError(
            f"The current hub at {live_hub_path} could not be read, so its library "
            f"registrations cannot be kept: {exc}. Nothing was changed."
        ) from exc
    finally:
        live.close()

    with hub.transaction() as conn:
        restored_name = conn.execute(
            "SELECT name FROM library WHERE uuid = ?", (restored_uuid,)
        ).fetchone()[0]
        for row in rows:
            if row[2] == restored_name:
                raise RestoreError(
                    f'A library named "{row[2]}" is already registered on this '
                    "machine, so the restored library cannot take that name. Rename "
                    "one of them and restore again. Nothing was changed."
                )
        try:
            conn.executemany(
                f"INSERT INTO library ({_CARRIED_LIBRARY_COLUMNS}, is_active) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)",
                rows,
            )
        except sqlite3.IntegrityError as exc:
            raise RestoreError(
                f"A library already registered on this machine clashes with the "
                f"restored one ({exc}). Nothing was changed."
            ) from exc
        conn.executemany(
            "INSERT OR IGNORE INTO library_uuid_issued (uuid, issued_at, first_path) "
            "VALUES (?, ?, ?)",
            issued,
        )
    return len(rows)


def _point_hub_at(hub_copy: str, plan: RestorePlan) -> None:
    """Retarget and activate the restored library inside the staged hub.

    Done while the hub is still in scratch, so a failure here leaves the live
    installation untouched. The archived row records the path the library had on
    the machine that made the backup, which is rarely where it is being restored.

    Credentials and settings come from the archive, as a restore always brings
    them back. Library registrations do not: the live hub's other libraries are
    carried over unchanged (:func:`_carry_live_registrations`), and only the
    restored library's own row is taken from the archive.
    """
    # Imported here: the registry pulls the hub schema and its migrations in,
    # which the archive validation above has no use for.
    from pixlstash.hub.db import HubDatabase
    from pixlstash.hub.registry import LibraryError, LibraryRegistry

    try:
        hub = HubDatabase(hub_copy, repair_permissions=True)
    except Exception as exc:
        raise RestoreError(f"The archived hub could not be opened: {exc}") from exc
    try:
        registry = LibraryRegistry(hub)
        library = registry.by_uuid(plan.library_uuid)
        if library is None:
            raise RestoreError(
                f"The archived hub has no registration for {plan.library_uuid}, "
                "so the restored library could not be activated."
            )
        registry.relocate(library.id, plan.library_folder, check_folder_overlap=False)
        registry.set_active(library.id)
        # Only the restored library's own registration is taken from the archive.
        # Every other row names a folder this archive does not control, and the
        # start-up sweep and the library switch act on the folder a row names, so
        # a foreign row is not carried into the live hub at all.
        for other in registry.list_libraries(include_detached=True):
            if other.id == library.id:
                continue
            logger.warning(
                "Restore: not importing the archived registration of library %s "
                "(%s) at %s. Only the restored library's own registration is taken "
                "from an archive.",
                other.name,
                other.uuid,
                other.path,
            )
            registry.forget(other.id)
        _carry_live_registrations(
            hub, os.path.join(plan.config_dir, _HUB_NAME), plan.library_uuid
        )
    except LibraryError as exc:
        raise RestoreError(f"Could not activate the restored library: {exc}") from exc
    except sqlite3.Error as exc:
        # Raw database errors are a restore failure too. Left raw they escape
        # perform_restore's `except RestoreError`, which withdraws the folder it
        # published, and the archive's library folder is then left with no
        # registration at all.
        logger.error(
            "Restore: the staged hub could not be written for %s: %s",
            plan.library_uuid,
            exc,
            exc_info=True,
        )
        raise RestoreError(
            f"The restored hub could not be written: {exc}. Nothing was changed."
        ) from exc
    finally:
        hub.close()


def _preserve_current_config(plan: RestorePlan) -> bool:
    """Move the live config/hub pair into the plan's ``pre-restore-*`` directory.

    Returns:
        Whether anything was there to preserve. A first-ever run has no pair,
        and restoring onto one is legitimate.
    """
    present = [
        name
        for name in _CONFIG_PAIR
        if os.path.lexists(os.path.join(plan.config_dir, name))
    ]
    if not present:
        return False
    makedirs_private(plan.preserved_dir)
    for name in present:
        source = os.path.join(plan.config_dir, name)
        try:
            os.replace(source, os.path.join(plan.preserved_dir, name))
        except OSError as exc:
            raise RestoreError(
                f"Could not move {source} aside to {plan.preserved_dir}: {exc}. "
                "Nothing further was changed."
            ) from exc
    return True


def _write_server_config(plan: RestorePlan, preserved: bool) -> None:
    """Write a config for the restored library, keeping the machine's settings.

    Port, TLS and the rest describe *this machine* and are carried over; only
    ``image_root`` is retargeted. It is the seed a first run uses, and keeping it
    honest matters even though the hub is what actually selects the library.
    """
    config: dict = {}
    if preserved:
        source = plan.preserved_config
        try:
            with open(source, "r", encoding="utf-8") as handle:
                loaded = json.load(handle)
            if isinstance(loaded, dict):
                config = loaded
        except FileNotFoundError:
            config = {}
        except (OSError, ValueError) as exc:
            logger.warning(
                "Could not reuse the previous server config %s (%s); writing a "
                "fresh one for the restored library.",
                source,
                exc,
            )
    config["image_root"] = plan.library_folder
    # The reset marker vouches for the hub it was written beside, not for the
    # archived one replacing it, which can hold set and person links from
    # before the reset: every library in it runs the reset again. The render
    # sweep's marker likewise vouches for the folder the archive replaces.
    config.pop(SHARE_LINK_RESET_KEY, None)
    config.pop(RETIRED_RENDER_SWEEP_KEY, None)
    destination = os.path.join(plan.config_dir, SERVER_CONFIG_FILENAME)
    try:
        write_json_atomic(destination, config)
    except OSError as exc:
        raise RestoreError(
            f"Could not write {destination}: {exc}. The previous configuration "
            f"is in {plan.preserved_dir} and can be moved back."
        ) from exc


def perform_restore(plan: RestorePlan, scratch: str) -> RestoreResult:
    """Publish the staged restore: library folder first, then the config pair.

    Ordering is deliberate, and the library folder has to come first even though
    it is the bigger step: ``relocate`` validates that the folder it is pointed
    at holds a vault, so the hub cannot be retargeted at a path that is not
    there yet. Publishing it first is safe because that path was proved empty -
    creating it destroys nothing, and it is removed again if the hub step fails.

    The live installation is therefore untouched until the last two renames,
    both inside one directory, and both undone by moving the preserved pair
    back.

    Raises:
        RestoreError: A step failed. The message names what is where.
    """
    _announce_start(plan)
    file_count = _extract(plan.archive, scratch)
    _require_extracted_members(scratch, plan.archive)
    # A plain tar whose tail was overwritten with zeros, no more than the
    # end-of-archive padding, reads as a complete archive with fewer files. So
    # does a good backup PixlStash removed one of its own files from meanwhile.
    if plan.file_count is not None and file_count < plan.file_count:
        if _lacks_a_catalogued_file(scratch):
            raise RestoreError(
                f"Could not read the archive {plan.archive}: it is damaged or cut "
                f"short ({file_count} of the {plan.file_count} file(s) its manifest "
                "lists were read)."
            )
        logger.warning(
            "%s holds %d of the %d file(s) its manifest lists. Every picture and "
            "project attachment is there, so the restore goes on.",
            plan.archive,
            file_count,
            plan.file_count,
        )

    staged_library = os.path.join(scratch, "library")
    os.replace(
        os.path.join(scratch, VAULT_FILENAME),
        os.path.join(staged_library, VAULT_FILENAME),
    )

    # Checked again: PixlStash may have started while the prompt waited or the
    # archive unpacked.
    _assert_server_not_running(os.path.join(plan.config_dir, _HUB_NAME))
    _require_empty_destination(plan.library_folder)
    created_folder = not os.path.isdir(plan.library_folder)
    parent = os.path.dirname(plan.library_folder) or "."
    os.makedirs(parent, exist_ok=True)
    try:
        if created_folder:
            os.replace(staged_library, plan.library_folder)
        else:
            # An empty folder the user made themselves: fill it rather than
            # refusing, since _require_empty_destination has cleared it.
            for entry in os.listdir(staged_library):
                os.replace(
                    os.path.join(staged_library, entry),
                    os.path.join(plan.library_folder, entry),
                )
        os.chmod(plan.library_folder, 0o700)
    except OSError as exc:
        raise RestoreError(
            f"Could not put the restored library at {plan.library_folder}: {exc}. "
            "Your installation is unchanged."
        ) from exc

    try:
        _point_hub_at(os.path.join(scratch, _HUB_NAME), plan)
    except RestoreError:
        # The folder is ours: it was proved empty a moment ago and everything in
        # it came out of the archive. Taking it back leaves no trace of a
        # restore that never reached the live installation.
        _withdraw_library_folder(plan.library_folder, remove_folder=created_folder)
        raise

    # Copied into the config directory BEFORE the old pair moves aside, and
    # copied rather than renamed. The scratch sits beside the restored library
    # (so publishing it is a rename), which is routinely a different filesystem
    # from the config directory -- `~/Pictures` and `~/.config` on separate
    # mounts is the ordinary case, and `os.replace` across them raises EXDEV.
    # Doing the copy first also means the only step left after the destructive
    # move is a rename within one directory.
    staged_hub = _stage_hub_beside_config(scratch, plan)
    preserved = _preserve_current_config(plan)
    try:
        replace_file(staged_hub, os.path.join(plan.config_dir, _HUB_NAME))
    except OSError as exc:
        raise RestoreError(
            f"Could not install the restored hub: {exc}. The previous "
            f"configuration is intact in {plan.preserved_dir}; move its files "
            f"back into {plan.config_dir} to undo this."
        ) from exc
    _write_server_config(plan, preserved)

    logger.info(
        "Restored library %s (%s) from %s to %s; previous config preserved in %s",
        plan.library_name,
        plan.library_uuid,
        plan.archive,
        plan.library_folder,
        plan.preserved_dir if preserved else "(nothing to preserve)",
    )
    return RestoreResult(
        plan=plan, file_count=file_count, had_previous_config=preserved
    )


def _stage_hub_beside_config(scratch: str, plan: RestorePlan) -> str:
    """Copy the restored hub into the config directory, ready to be renamed in.

    Returns the temporary path, which is on the config directory's own
    filesystem so the final publication is an atomic same-directory rename.
    The hub is a few megabytes at most, so copying it is cheap - unlike the
    library, which is why that one is staged next to its destination instead.

    Raises:
        RestoreError: The copy failed, before anything live has moved.
    """
    source = os.path.join(scratch, _HUB_NAME)
    # The temp becomes the live hub: created 0600, and owner-only on Windows
    # where the mode means nothing. copyfile rewrites its content in place.
    try:
        handle, temp_path = create_private_temp_file(
            plan.config_dir, prefix=".pixlstash-hub-", suffix=".tmp", strict=True
        )
    except OSError as exc:
        raise RestoreError(
            f"Could not create a private file for the restored hub in "
            f"{plan.config_dir}: {exc}. Your installation is unchanged."
        ) from exc
    os.close(handle)
    try:
        shutil.copyfile(source, temp_path)
        os.chmod(temp_path, RESTORED_FILE_MODE)
    except OSError as exc:
        try:
            os.unlink(temp_path)
        except OSError as unlink_exc:
            logger.warning(
                "Could not remove hub staging temp %s after a failed copy: %s",
                temp_path,
                unlink_exc,
            )
        raise RestoreError(
            f"Could not stage the restored hub in {plan.config_dir}: {exc}. "
            "Your installation is unchanged."
        ) from exc
    return temp_path


def _withdraw_library_folder(folder: str, *, remove_folder: bool) -> None:
    """Undo a published library folder after a later step failed.

    Only ever called on a folder this restore proved empty and then filled, so
    everything removed came out of the archive. Failure is logged rather than
    raised: the caller is already reporting the real error, and the leftover is
    an orphan folder rather than damage.
    """
    try:
        if remove_folder:
            shutil.rmtree(folder)
        else:
            for entry in os.listdir(folder):
                target = os.path.join(folder, entry)
                if os.path.isdir(target) and not os.path.islink(target):
                    shutil.rmtree(target)
                else:
                    os.unlink(target)
    except OSError as exc:
        logger.warning(
            "Could not withdraw the partially restored library at %s: %s. It "
            "holds only archive content and can be deleted by hand.",
            folder,
            exc,
        )


def restore_scratch(folder: str) -> str:
    """Create a scratch directory on the destination's own filesystem.

    Publication is ``os.replace``, which cannot cross a filesystem, and a
    library is exactly the payload nobody wants copied twice.
    """
    parent = os.path.dirname(os.path.abspath(os.path.expanduser(folder))) or "."
    try:
        os.makedirs(parent, exist_ok=True)
        return tempfile.mkdtemp(prefix=".pixlstash-restore-", dir=parent)
    except OSError as exc:
        raise RestoreError(f"Could not stage a restore beside {parent}: {exc}") from exc


def remove_scratch(path: Optional[str]) -> None:
    """Delete a scratch directory, logging rather than raising on failure."""
    if not path or not os.path.isdir(path):
        return
    try:
        shutil.rmtree(path)
    except OSError as exc:
        logger.warning("Could not clean up the restore scratch %s: %s", path, exc)
