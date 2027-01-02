"""Move a model's file from one registered folder to another, without losing it.

The whole module exists for one ordering, and the ordering is not negotiable:

    **copy → verify by SHA-256 → repoint the row and commit → then unlink.**

Any other order has a crash window that ends with a ``model_file`` row naming a
path where no file is. Unlink first and a crash between the two leaves the row
pointing at nothing and the bytes gone. Commit first and a crash leaves the row
pointing at a destination that was never written. Only this order has the
property that **every** interruption leaves the file readable at at least one of
the two paths, and every ``model_file`` row still naming a file that exists:

===============================  =========================  ==================
Interrupted…                     On disk                    The row names
===============================  =========================  ==================
after the copy, before commit    both paths                 the **source**
after commit, before the unlink  both paths                 the **destination**
===============================  =========================  ==================

Both residues are a *duplicate*, which the shelf already models - one ``model``
row with two ``model_file`` rows is what a file copied into two registered
folders is, and the next scan of either folder reconciles it. Neither
residue is a dangling row. That is the acceptance bar (shelf plan §6 item 3),
and ``tests/test_model_move.py`` interrupts both windows to prove it.

**"A rescan fixes it" means the next background scan.** ``ModelFolderScanFinder``
scans a folder when a model file in it changes, when its watch comes up (start-up
included) and every ten minutes, so the reconciliation claims below heal by
themselves within that. The residues are still chosen so that waiting costs
nothing - a duplicate is serviceable, a dangling row is not.

**Same-drive is a rename and skips all of it**, per the ruling. Nothing is
copied, nothing is verified and no space is needed, because no second copy is
made. Its residue is narrower but not identical: the publication claims the
destination name and then drops the source one (:func:`publish_no_clobber`), so
a crash between it and the commit leaves the file at the destination - and, if
the crash lands between those two syscalls, at the source as well - with the row
still naming the source. That is a ``missing`` row and an unregistered file, or
a plain duplicate, and the next scan of either folder repairs both by content,
because ``model`` is keyed by sha256 and the row keeps its curation. An *error*
in that gap is not a residue at all: the publication removes the name it claimed
and the move fails with both files where they were. A source name that another
program removed in that gap counts as dropped, and the file stays at the
destination. The window is the
microseconds between a few syscalls rather than the minutes a 24 GB copy takes,
which is the trade the ruling makes.

**Durability: the hub runs ``PRAGMA synchronous=NORMAL``** (``hub/db.py``), so
"the row is committed" means committed to the WAL without an fsync, and a power
loss - not a process kill, which WAL survives - can lose the last commit. The
consequence here is *milder* than the ordering it sits inside, not worse: the
unlink that follows a lost commit has already removed the source, so what
survives is the bytes at the **destination** with no row naming them. That is an
unregistered file a rescan re-links by content with its curation intact - the
same residue the same-drive rename window already accepts, and never a row
naming a file that is gone. Raising the pragma to ``FULL`` would fsync every
tiny hub write in the product to narrow that one window, which is not the trade.

**The unlink is authorised by exactly one committed row, and that is checked**
(#1017). "Commit first" above means the ``model_file`` row actually moved from
the source key to the destination key - but SQL reports an ``UPDATE`` that
matched nothing as success, so the commit could be a no-op and the unlink would
run anyway, leaving the destination bytes with no row naming them. That is the
dangling residue inverted: not a row without a file, a file without a row, and
after the source is gone. It happened because forgetting a folder deletes its
location rows and was not serialized against a running move. Both halves are
closed, and only the first of them is a guarantee: :meth:`ModelMover._repoint`
requires **exactly one** affected row and raises :class:`RepointLost` otherwise,
so the caller undoes its copy or its rename and fails the file before the
unlink; and ``DELETE /model-folders/{id}`` now takes the same
:data:`SHELF_IO_LOCK` slot, which stops the reported interleaving from starting
but is a slot rather than a general exclusion - a rescan writes the same rows
outside this lock by design, and a multi-run import is a sequence of separate
lock-taking requests. The rowcount check is what holds in every case.

**One move or import at a time, machine-wide** (:data:`SHELF_IO_LOCK`), and the
destination is re-checked at execution time rather than trusted from the plan.
Both are below, with the reasoning. Forgetting a model folder takes the same
slot, because it deletes the rows a move is in the middle of repointing.

**Space is checked before the first byte**, and for the whole batch at once:
:meth:`ModelMover.plan` refuses a job that would not fit rather than filling the
disk and failing on file 1,500 of 1,806.

**Cancel stops the queue and rolls nothing back.** It is checked between files,
never inside one: a half-copied file with a verified digest does not exist, and
abandoning a file mid-copy would leave exactly the partial that the ``.partial``
suffix and the verify step are there to prevent.

Containment (#776): this module both **writes** and **unlinks**, which is
precisely the class §13 "Stored path containment" says to contain. Every
destination is resolved with ``resolve_path_within`` against the *destination*
``model_folder.path`` and every source against its *own* ``model_folder.path``,
so a ``model_file.relpath`` that a faulty scan, a restored hub or a bug put in
the table cannot make this write outside a registered folder or unlink outside
one. Reads are not contained anywhere else in the product and are not contained
here either; what is contained is the ``open(…, "wb")`` and the ``os.unlink``.
"""

from __future__ import annotations

import errno
import hashlib
import os
import posixpath
import shutil
import sqlite3
import stat
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Optional

from pixlstash.hub.db import HubDatabase
from pixlstash.pixl_logging import get_logger
from pixlstash.services.model_folder_scanner import (
    STATE_MISSING,
    STATE_PRESENT,
    STATE_REMOVED,
    TAKEN_FROM_KINDS,
)
from pixlstash.services.portable_identity import _fsync_directory
from pixlstash.utils.path_utils import (
    is_junction,
    real_path,
    require_regular_file,
    resolve_path_within,
)

logger = get_logger(__name__)

_COPY_CHUNK_BYTES = 1024 * 1024

# Written next to the destination, in the destination directory, so the
# publication onto the final name stays within one filesystem and needs no
# second copy. A crash while this file is being written leaves a `.partial`
# that no ``model_file`` row names and that the scanner ignores (it is not a
# ``.safetensors``), rather than a truncated model at the real name.
PARTIAL_SUFFIX = ".pixlstash-partial"

# What a source is renamed to for the instant :func:`unlink_source` checks it.
# Inert for the same reason as ``PARTIAL_SUFFIX``: not a model extension, so a
# crash in that instant leaves a file the scanner ignores, not a model.
_REMOVING_SUFFIX = ".pixlstash-removing"

# The same 10 % headroom the picture import uses. A destination filled to the
# last byte is a destination that cannot be written to again.
_SPACE_HEADROOM = 1.1

# The states of a row that outlived its file: a scan read the folder without
# finding it, or *Keep one copy* deleted it. No scan deletes such a row, so it
# must not keep the file's name from the next file.
GONE_STATES = (STATE_MISSING, STATE_REMOVED)

STATUS_MOVED = "moved"
STATUS_COPIED = "copied"
# Copied and registered at the destination, but the source is still on disk:
# it changed during the move, or could not be removed (#2932). Unregistered,
# like any file left in a folder whose rows were forgotten.
STATUS_SOURCE_KEPT = "source_kept"
STATUS_SKIPPED = "skipped"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"

# **One shelf file operation at a time, machine-wide - a move and an import
# included.** They used to hold separate locks, which serialized each against
# itself and *nothing* against the other: a move planned at 12:00 and an import
# started at 12:01 could both decide the same destination filename was free,
# and whichever wrote second won silently. Both are I/O-bound on one disk and
# both space-check the destination up front, so there is nothing to gain from
# overlapping them anyway.
#
# **The loser fails cleanly with 409 and never retries.** Queueing would mean
# the plan the caller was shown - free space, collisions, what is on disk - had
# been validated against a filesystem the other operation was still changing,
# and silently re-planning under the caller is worse than telling them to press
# it again.
SHELF_IO_LOCK = threading.Lock()


class MoveRefused(ValueError):
    """The batch was refused before anything was written.

    Raised only by :meth:`ModelMover.plan`, which runs entirely before the first
    byte, so a refusal means the disk was not touched at all. The route maps it
    to a 4xx; ``status_code`` says which.
    """

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


class RepointLost(RuntimeError):
    """The location row this move was authorised by is no longer there.

    The unlink at the end of a move is authorised by exactly one thing: the
    ``model_file`` row moving from the source key to the destination key. If
    that row is gone by the time the commit runs - the source folder was
    forgotten mid-move, a delete removed the copy, a restored hub no longer has
    it - the ``UPDATE`` matches nothing and reports success in silence, and the
    mover would then unlink the source and leave the destination bytes with no
    row naming them. So :meth:`ModelMover._repoint` requires **exactly one**
    affected row and raises this otherwise; the caller undoes what it wrote and
    fails the file (#1017).

    Deliberately **not** a ``sqlite3`` error: nothing is wrong with the
    database, and the two undo paths need to tell this apart from the UNIQUE
    violation they already handle, whose diagnosis and log line are different.
    """


@dataclass(frozen=True)
class PlannedMove:
    """One file, resolved to absolute paths and checked for containment."""

    model_id: int
    source_folder_id: int
    source_relpath: str
    source_path: str
    destination_relpath: str
    destination_path: str
    sha256: Optional[str]
    """``model.sha256``, or None for a checkpoint nobody has hashed yet."""
    size: int
    same_device: bool
    """True when the move is a rename and no bytes are copied."""


@dataclass
class MovePlan:
    """A validated batch, ready to execute. Nothing here has touched the disk."""

    destination_folder_id: int
    destination_path: str
    """The directory the files land in: the folder's path, or the subdirectory
    of it that ``destination_subpath`` names."""
    moves: list[PlannedMove]
    bytes_to_copy: int
    """Total size of the cross-device moves only, samples directories included;
    a rename copies nothing."""
    destination_subpath: str = ""
    """POSIX, relative to the folder, ``""`` for its root."""
    flatten: bool = True
    """False for a relocation, which recreates its tree under the target."""
    skipped: list["MoveOutcome"] = field(default_factory=list)
    """Items already in the destination directory: nothing to do, but still
    *reported*. Dropping them silently left a caller unable to reconcile the
    items it asked for against the results it got back."""

    @property
    def total(self) -> int:
        """Every item the caller named, decided or not. What ``total`` means."""
        return len(self.moves) + len(self.skipped)


@dataclass
class MoveOutcome:
    """What happened to one file."""

    source_folder_id: int
    source_relpath: str
    status: str
    detail: Optional[str] = None


@dataclass
class MoveReport:
    """What happened to the batch."""

    outcomes: list[MoveOutcome] = field(default_factory=list)
    cancelled: bool = False

    def counts(self) -> dict[str, int]:
        tally: dict[str, int] = {}
        for outcome in self.outcomes:
            tally[outcome.status] = tally.get(outcome.status, 0) + 1
        return tally


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def subpath_segments(subpath: str) -> list[str]:
    """Split a destination subpath into its segments, refusing anything not plain.

    ``""`` is the folder's root. Anything else is a relative POSIX path with no
    empty, ``.`` or ``..`` segment and no backslash, the same rule the folder
    listing applies to its ``path``, so the tree can only offer what a move
    accepts. ``resolve_path_within`` still has the final word on the disk: it is
    what refuses a symlink that leads out of the folder.
    """
    if subpath == "":
        return []
    segments = subpath.split("/")
    if "\\" in subpath or any(segment in ("", ".", "..") for segment in segments):
        raise MoveRefused(
            f"{subpath!r} is not a folder inside the destination: name it "
            "relative to the folder, with '/' between the parts."
        )
    return segments


def resolve_subfolder(
    folder_path: str, subpath: str, where: str = "the folder"
) -> tuple[str, str]:
    """Resolve a POSIX subpath inside a registered folder, refusing what the tree hides.

    Shared by a move's destination, the folder verbs' source and destination,
    and creating a folder (#2206), so every route that names a directory inside
    a folder accepts exactly what ``GET /model-folders/{id}/dirs`` offers.

    The folder listing never offers a link, a junction or a dot-name, and the
    scanner does not walk through a link, so a file moved through one would be
    registered at a path no rescan finds. Whether the directory exists is the
    caller's question: a missing destination and a missing source answer with
    different statuses.

    Returns:
        ``(subpath, path)``: the normalised POSIX subpath (``""`` for the root)
        and the resolved absolute path.

    Raises:
        MoveRefused: 400 for a malformed subpath, a link or hidden folder on the
            way, or one that resolves outside the folder.
    """
    segments = subpath_segments(subpath)
    is_junction = getattr(os.path, "isjunction", lambda _path: False)
    for depth in range(1, len(segments) + 1):
        here = os.path.join(folder_path, *segments[:depth])
        if (
            segments[depth - 1].startswith(".")
            or os.path.islink(here)
            or is_junction(here)
        ):
            raise MoveRefused(
                f"{subpath!r} goes through a link or a hidden folder, which the "
                "shelf does not move into."
            )
    try:
        path = resolve_path_within(folder_path, *segments)
    except ValueError as exc:
        logger.error(
            "Refusing %r under %s: it resolves outside the folder (%s).",
            subpath,
            folder_path,
            exc,
        )
        raise MoveRefused(f"{subpath!r} is outside {where}.") from exc
    return "/".join(segments), path


def relpath_dir(relpath: str) -> str:
    """The POSIX directory of a stored ``relpath``, ``""`` at the folder root.

    The scanner stores relpaths with ``os.sep``, so on Windows they carry
    backslashes; a subpath arrives with ``/``. Both are compared in this form.
    """
    return posixpath.dirname(relpath.replace(os.sep, "/"))


def same_device(source_path: str, destination_dir: str) -> bool:
    """Whether *source_path* and *destination_dir* sit on one filesystem.

    ``st_dev``, not a path-prefix comparison: a bind mount, a symlinked folder
    and two subdirectories of one mount all look different by path and are the
    same device, and two paths under one root can be different devices when a
    mount sits between them. Getting this wrong in the "same" direction would
    make ``os.rename`` raise ``EXDEV``; getting it wrong in the "different"
    direction only costs a needless copy.

    Its own function so a test can force the copy path on a machine where
    ``tmp_path`` puts both directories on one filesystem, which is every machine
    this suite runs on.
    """
    return os.stat(source_path).st_dev == os.stat(destination_dir).st_dev


def copy_and_digest(
    source_path: str,
    destination_path: str,
    on_bytes: Optional[Callable[[int], None]] = None,
) -> str:
    """Copy the file and return the SHA-256 of the bytes that were *read*.

    One pass. Hashing the source in a separate read would double the cost of a
    24 GB checkpoint for no extra assurance: what has to be proved is that the
    bytes which arrived are the bytes that left, and the destination is read back
    separately for exactly that comparison.

    Mode and timestamps are copied too. The scanner's re-hash short circuit
    compares ``st_mtime_ns`` against the stored value, so a move that reset the
    mtime would make the next scan re-read every byte it just moved.

    *on_bytes*, when given, is called with each chunk's length as it is written,
    so a caller can show a single large file filling rather than sitting at
    ``0 / 1`` for the minute it takes.

    *source_path* is the resolved file, not a link to it. It is read only if
    the opened handle is the file ``os.lstat`` found at that name: a link put
    there after the caller's check would otherwise be read through, bringing a
    file from anywhere onto the shelf.

    The bytes are on disk before this returns. A caller that then removes a
    source on another drive also fsyncs the destination folder once the copy
    has its final name: no journal orders writes across two drives.
    """
    checked = os.lstat(source_path)
    digest = hashlib.sha256()
    with open(source_path, "rb") as source:
        opened = os.fstat(source.fileno())
        if not os.path.samestat(opened, checked):
            raise OSError(
                f"{source_path} changed after it was checked, so it was not copied."
            )
        with open(destination_path, "wb") as destination:
            while chunk := source.read(_COPY_CHUNK_BYTES):
                digest.update(chunk)
                destination.write(chunk)
                if on_bytes is not None:
                    on_bytes(len(chunk))
            destination.flush()
            os.fsync(destination.fileno())
    # From the handle that was read: by now the name may hold another file.
    os.utime(destination_path, ns=(opened.st_atime_ns, opened.st_mtime_ns))
    os.chmod(destination_path, stat.S_IMODE(opened.st_mode))
    return digest.hexdigest()


def file_digest(path: str, on_bytes: Optional[Callable[[int], None]] = None) -> str:
    """SHA-256 of *path*, calling *on_bytes* with each chunk's length as read."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(_COPY_CHUNK_BYTES):
            digest.update(chunk)
            if on_bytes is not None:
                on_bytes(len(chunk))
    return digest.hexdigest()


def file_signature(path: str) -> Optional[tuple[int, int, int, int]]:
    """Which file stands at *path*: device, inode, size and mtime, or None."""
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def _no_follow_link() -> dict:
    """The ``os.link`` arguments that keep it from following a link.

    Windows cannot take ``follow_symlinks`` at all: passing it raises
    ``NotImplementedError``. It does not follow a link there anyway. Checked at
    call time, so a test can stand in for Windows.
    """
    if os.link in os.supports_follow_symlinks:
        return {"follow_symlinks": False}
    return {}


def same_file(
    found: Optional[tuple[int, int, int, int]], copied: tuple[int, int, int, int]
) -> bool:
    """Whether a file that was renamed, *found*, is the one signed as *copied*.

    On Windows a FAT or exFAT volume numbers a file by its directory entry, so
    the rename itself changes ``st_ino``; there the device, size and mtime
    decide. Everywhere else the inode has to match too.
    """
    if found is None:
        return False
    if os.name == "nt":
        return (found[0], found[2], found[3]) == (copied[0], copied[2], copied[3])
    return found == copied


def unlink_source(
    source_path: str, copied: Optional[tuple[int, int, int, int]]
) -> bool:
    """The last step of a move or an import, and only ever the last step.

    Removes *source_path* only while it is still the file that was copied:
    *copied* is its :func:`file_signature` from before the copy, and None
    (the name could not be read then) proves nothing, so the file stays. A
    trainer, ComfyUI or the owner can write or rename another file to that
    name under no lock of ours, and those bytes are not on the shelf. Answers
    whether it removed the file, and never raises: the copy is already
    registered, so a source that could not be removed is a kept file, not a
    failed move.

    **The name is taken away before the identity is checked** (#2932). A check
    followed by ``os.unlink(source_path)`` removes whatever stands at the name by
    then, and a file written there in between is exactly the one that must not
    go. Renaming the source to a private name in the same directory is atomic,
    so what is checked and removed afterwards is what stood at the source name
    at that instant; anything written to the name after it is left alone. A
    file that does not match goes back under its own name if that is still
    free, and otherwise stays at the private name with an error naming it. The
    identity is checked by name first as well, so on Windows, where the check
    after the rename cannot use the inode (:func:`same_file`), a replacement
    made before the rename is still caught.
    What this cannot see is a writer that already holds the file open and
    writes after the check: the name is the only handle we have on it.

    Its own function so the crash-window test has a seam to interrupt exactly
    here - between a durable commit and the removal that commit authorises -
    without patching ``os.unlink`` for the whole process.
    """
    if copied is None or file_signature(source_path) != copied:
        return False
    # Not named after the source: a name near the length limit leaves no room.
    aside = os.path.join(
        os.path.dirname(source_path), f".pixlstash-{uuid.uuid4().hex}{_REMOVING_SUFFIX}"
    )
    try:
        os.rename(source_path, aside)
    except OSError:
        # Gone already, or held open where Windows refuses a rename. Either way
        # nothing was removed, and nothing of ours is in the way.
        logger.warning(
            "Could not take %s aside to remove it; it is kept.",
            source_path,
            exc_info=True,
        )
        return False
    if same_file(file_signature(aside), copied):
        try:
            os.unlink(aside)
            return True
        except OSError:
            logger.warning(
                "Could not remove %s after taking it aside; putting it back.",
                aside,
                exc_info=True,
            )
    try:
        # ``os.link`` never replaces a name, so a file written to the source
        # name since the rename keeps it.
        os.link(aside, source_path, **_no_follow_link())
    except OSError:
        logger.debug(
            "Could not link %s back to %s; renaming it back instead.",
            aside,
            source_path,
            exc_info=True,
        )
    else:
        try:
            os.unlink(aside)
        except OSError:
            # Back under its own name already; only the private name lingers,
            # and the scanner ignores it.
            logger.warning(
                "Put %s back by hard link, but could not remove %s.",
                source_path,
                aside,
                exc_info=True,
            )
        return False
    try:
        # No hard links here (FAT, exFAT, some network mounts). Windows' rename
        # refuses a taken name; POSIX's would replace one, so look first.
        # ponytail: on a POSIX mount without hard links, a file landing at the
        # name between the look and the rename is replaced. Rare; left.
        if os.path.lexists(source_path):
            raise FileExistsError(errno.EEXIST, "taken again", source_path)
        os.rename(aside, source_path)
    except OSError:
        logger.error(
            "Kept %s, but could not put it back under its own name, which may "
            "have been written again in the meantime; it is now at %s.",
            source_path,
            aside,
            exc_info=True,
        )
    return False


def still_listed_message(relpath: str) -> str:
    """Why a name no file holds is refused, and what helps."""
    return (
        f"{relpath} is still listed in the destination folder, but the file "
        "cannot be found there. If it is on a drive that is not connected, "
        "connect the drive. If you just deleted it, try again in a moment, when "
        "PixlStash has looked at the folder again."
    )


def is_still_listed(hub: HubDatabase, folder_id: int, relpath: str) -> bool:
    """Whether a row keeps a name that no file holds.

    A row in :data:`GONE_STATES` does not. Any other row is about a file nobody
    could look at yet: its drive is not connected, or it was deleted after the
    last scan, which the next one settles.
    """
    return (
        hub.fetchone(
            "SELECT 1 FROM model_file WHERE model_folder_id = ? AND relpath = ? "
            "AND state NOT IN (?, ?)",
            (folder_id, relpath, *GONE_STATES),
        )
        is not None
    )


def drop_gone_row(conn: sqlite3.Connection, folder_id: int, relpath: str) -> None:
    """Free the key of a file that is gone, in the transaction that takes it.

    The row can be another model's. That model keeps its own row, with its name,
    stack, trigger words and pictures, and loses only the note of where a file
    used to be; the scanner takes such a row over for a file it finds, too. A
    row in any other state stays, so the caller's write still fails on it.
    """
    conn.execute(
        "DELETE FROM model_file WHERE model_folder_id = ? AND relpath = ? "
        "AND state IN (?, ?)",
        (folder_id, relpath, *GONE_STATES),
    )


def discard_partial(partial: str) -> None:
    """Remove a copy that never verified. Never raises: the caller is already
    reporting a failure and a cleanup error must not replace it."""
    try:
        os.unlink(partial)
    except FileNotFoundError:
        # The copy never got as far as creating it. Nothing to clean up.
        logger.debug("No partial copy at %s to discard.", partial)
    except OSError as exc:
        logger.warning(
            "Could not remove the partial copy %s: %s. It is inert - no row "
            "names it and the scanner ignores it - but it is occupying disk.",
            partial,
            exc,
        )


def discard_publication(destination_path: str, published: os.stat_result) -> None:
    """Remove the copy this attempt published at *destination_path*, so a retry
    finds the name free. Never raises, for the reason :func:`discard_partial`
    gives.

    *published* is the ``os.lstat`` of the partial copy taken before
    :func:`publish_no_clobber` gave it the final name. A file at that name with
    another device or inode is left alone. The compare and the unlink are two
    steps, and a freed inode number can be reused, so a writer outside the shelf
    lock that replaces the name meanwhile is not detected.
    """
    try:
        found = os.lstat(destination_path)
        if (found.st_dev, found.st_ino) == (published.st_dev, published.st_ino):
            os.unlink(destination_path)
    except FileNotFoundError:
        logger.debug("No published copy at %s to discard.", destination_path)
    except OSError as exc:
        logger.warning(
            "Could not remove the copy published at %s: %s. No row names it, and "
            "the next attempt at that name is refused until it is removed.",
            destination_path,
            exc,
        )


def discard_partial_tree(partial: str) -> None:
    """Remove a directory copy that never completed. Never raises.

    The directory counterpart of :func:`discard_partial`, and quiet for the same
    reason: the caller is already reporting a failure and a cleanup error must
    not replace it. Whatever is left behind is inert - it carries the
    ``.pixlstash-partial`` suffix, so no row names it and nothing loads it - but
    it is occupying disk, which is why the failure is logged rather than passed.
    """

    try:
        shutil.rmtree(partial)
    except FileNotFoundError:
        # The copy never got as far as creating it. Nothing to clean up.
        logger.debug("No partial copy at %s to discard.", partial)
    except OSError as exc:
        logger.warning(
            "Could not remove the partial copy %s: %s. It is inert - no row "
            "names it and nothing loads it - but it is occupying disk.",
            partial,
            exc,
        )


def publish_no_clobber(temporary_path: str, destination_path: str) -> None:
    """Put *temporary_path* at *destination_path*, or fail if the name is taken.

    The last step of every move, and the only one that can destroy somebody
    else's file. ``os.replace`` - and ``os.rename`` on POSIX - overwrite in
    silence, which makes the execution-time free check only as good as the gap
    that follows it, and on the copy path that gap is a whole checkpoint's copy
    and digest. A trainer or ComfyUI writing the final name inside that gap had
    its file replaced and the move still reported ``moved`` (#1012).

    **Claiming the name is one syscall, and it is the whole point.**
    :func:`_claim_destination` either creates *destination_path* or raises
    ``FileExistsError``; there is no instant in which an existing file is gone
    and ours is not yet there. Dropping the temporary name afterwards leaves the
    same single file a rename would have left. The publication the backup writer
    already uses (``library_backup_service._publish_private_temp``).

    **A failure never replaces anything, and tries to leave the name free.** A
    claim that fails has written nothing at all. A claim that succeeded and could
    not then drop the temporary name - its folder refuses the deletion, as a
    read-only folder does - gives the claim back before re-raising, because
    leaving it would be an unregistered copy at the destination *and* a name
    that refuses every later move of that model. That rollback is what ``os.rename`` got for free by being
    a single syscall, and the reason the backup writer has one too. A temporary
    name that another program has already removed, or has saved another file
    at, is not such a failure: the destination holds the file, so it stays, the
    other file stays too, and the call returns as a publish.

    **Neither name is removed once it holds another file.** The ``os.lstat``
    taken before the claim gives the device and inode a hard link shares, and
    the drop and the rollback each compare the name with them first, so a file
    another program saved at either name meanwhile stays, with a warning.
    ``lstat`` reads the name itself, so a symlink is compared as the link, which
    is what the claim links. The name can still change in the microseconds
    between that check and the ``unlink``.

    **The rollback itself is best effort**, because it runs while an error is
    already on its way to the caller and must not replace it. A destination
    whose unlink *also* fails keeps the claimed name, and one that another file
    has taken stays as it is; a warning is the only trace: the move is reported
    failed either way, and the next attempt at the same destination is refused
    until somebody removes it.

    Raises:
        OSError: The name was taken (``FileExistsError``), or the file could not
            be published. Nothing at *destination_path* was replaced either way,
            and *temporary_path* is still the caller's unless the drop is what
            failed.
    """
    linked = os.lstat(temporary_path)
    if not _claim_destination(temporary_path, destination_path):
        return
    try:
        if os.path.samestat(os.lstat(temporary_path), linked):
            os.unlink(temporary_path)
        else:
            logger.warning(
                "Published %s, but another file is now at %s, so it stays; the "
                "moved file is at its new name.",
                destination_path,
                temporary_path,
            )
    except FileNotFoundError:
        logger.warning(
            "Published %s, but %s was already gone; the file stays at its new name.",
            destination_path,
            temporary_path,
        )
    except OSError:
        # The claim is not ours to keep if the move it belongs to cannot finish.
        logger.error(
            "Published %s but could not drop %s; trying to give the destination "
            "name back so the move can be retried. A warning follows if that "
            "removal fails too, and the name then stays taken.",
            destination_path,
            temporary_path,
            exc_info=True,
        )
        _give_claim_back(destination_path, linked)
        raise


def _give_claim_back(destination_path: str, claimed: os.stat_result) -> None:
    """Remove *destination_path* only while it is still the file *claimed*
    describes; another file at the name stays. Never raises, as
    :func:`discard_partial`, which it calls."""
    try:
        found = os.lstat(destination_path)
    except OSError as exc:
        logger.warning(
            "Could not read %s to give the name back, so it is left as it is: %s",
            destination_path,
            exc,
        )
        return
    if os.path.samestat(found, claimed):
        discard_partial(destination_path)
    else:
        logger.warning(
            "Left %s in place: another file took the name after PixlStash claimed it.",
            destination_path,
        )


def _destination_taken(destination_path: str) -> FileExistsError:
    """The refusal, worded for the owner rather than for a syscall.

    Built the three-argument way so ``errno`` and ``filename`` survive for any
    handler that has to tell EEXIST from the EPERM a filesystem without hard
    links raises; ``str(exc)`` - what the outcome detail and the HTTP body carry
    - then reads ``[Errno 17] <sentence>: '<path>'``, so the path is not
    repeated inside the sentence.
    """
    return FileExistsError(
        errno.EEXIST,
        "was created while PixlStash was writing into that folder, so it was "
        "left alone and nothing was moved onto it",
        destination_path,
    )


def _claim_destination(temporary_path: str, destination_path: str) -> bool:
    """Make *temporary_path*'s content answer to *destination_path*, or refuse.

    ``os.link`` is the no-clobber primitive: it never replaces an existing name,
    a symlink standing at that name included, and it leaves the content
    reachable under both names so the caller decides when the old one goes. A
    symlink at *temporary_path* is linked as the link, as a rename moves it:
    ``os.link`` follows it by default on some systems (Linux from Python 3.14).

    Hard links are not universal, and a move that used to work must not start
    failing because of the fix: a destination on exFAT/FAT or an SMB share has
    no links to give, and ``fs.protected_hardlinks`` (on by default) refuses a
    link to a file the caller neither owns nor can write - a model owned by
    another uid, which a Docker ComfyUI or a NAS mount produces, and which
    ``os.rename`` moved happily because it only ever needed the *directory*.
    So the second attempt reserves the name with ``O_CREAT|O_EXCL``, which is
    equally no-clobber and equally one syscall, and replaces its own
    reservation. The residue it accepts and the link does not is a crash in
    between, which leaves an empty file at the final name - narrow enough to
    trade for the alternative, which is refusing to move at all.

    Windows claims with ``os.rename`` instead, which there refuses a taken name
    and moves a symlink as the link. Windows will not unlink a read-only file,
    so the link branch could not drop the temporary name of one; a rename
    moves it.

    Returns:
        True when *temporary_path* is still a second name for the content and
        the caller has to drop it - the hard-link branch. False when the claim
        consumed it, which the Windows rename does, and the reservation branch
        does by replacing itself with it, so there is nothing left for the
        caller to unlink.
    """
    if os.name == "nt":
        try:
            os.rename(temporary_path, destination_path)
        except FileExistsError as exc:
            raise _destination_taken(destination_path) from exc
        return False
    try:
        os.link(temporary_path, destination_path, **_no_follow_link())
        return True
    except FileExistsError as exc:
        raise _destination_taken(destination_path) from exc
    except OSError as exc:
        logger.info(
            "Could not hard-link %s to %s (%s); reserving the name instead.",
            temporary_path,
            destination_path,
            exc,
        )
    try:
        handle = os.open(destination_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError as exc:
        raise _destination_taken(destination_path) from exc
    try:
        reserved = os.fstat(handle)
    finally:
        os.close(handle)
    try:
        os.replace(temporary_path, destination_path)
    except OSError:
        # O_EXCL made the name ours, but a program that saves without checking
        # can have renamed its own file over the empty reservation since.
        _give_claim_back(destination_path, reserved)
        raise
    return False


def require_as_planned(path: str) -> None:
    """Raise ``OSError`` when *path*, which a plan stored resolved, leads elsewhere.

    A plan resolves its paths once and the worker acts on them by name, possibly
    minutes later. A folder on the way swapped for a link meanwhile would hand
    the worker whatever is behind that link to move, read or remove.
    """
    if real_path(path) != path:
        raise OSError(f"{path} leads elsewhere than when the move was planned.")


def refuse_junctions(path: str) -> None:
    """Raise if the tree at *path* holds a Windows junction, naming the first.

    For a copy to another drive: ``copytree`` copies a junction as a folder
    holding what it points at, even with ``symlinks=True``. A rename keeps a
    junction as it is, so a same-drive move needs no check.

    Raises:
        OSError: Naming the junction. A folder the walk cannot list is passed
            over; the copy that follows fails on it.
    """
    for root, dirs, _names in os.walk(path):
        for here in [root, *(os.path.join(root, name) for name in dirs)]:
            if is_junction(here):
                raise OSError(
                    f"{here} is a Windows junction, which a copy to another "
                    "drive would turn into a folder holding what it points at. "
                    "Remove or replace it, then move again."
                )


def copy_flushed(source: str, destination: str) -> str:
    """``shutil.copy2``, with the bytes on disk before it returns.

    For a copy whose original is removed next: nothing orders writes across two
    drives, so a power cut could otherwise leave neither. Flushed through the
    handle that wrote it, which a read-only file's mode does not refuse. The
    name is the caller's to flush, with the folder it is in.
    """
    require_regular_file(source)  # opening a named pipe would wait for a writer
    with open(source, "rb") as reader, open(destination, "wb") as writer:
        shutil.copyfileobj(reader, writer, _COPY_CHUNK_BYTES)
        writer.flush()
        os.fsync(writer.fileno())
    shutil.copystat(source, destination)
    return destination


def make_folders(path: str, source: str) -> None:
    """``os.makedirs`` for a folder that *source* is about to be moved into.

    From another drive, the names of the folders made here are on disk before
    this returns. The move flushes the folder a file lands in before it removes
    the original, and that does not cover the folders above it.

    Raises:
        OSError: A folder could not be made, or its name could not be flushed.
    """
    made_in = []
    folder = path
    while not os.path.isdir(folder) and folder != os.path.dirname(folder):
        folder = os.path.dirname(folder)
        made_in.append(folder)
    os.makedirs(path, exist_ok=True)
    if made_in and os.path.exists(source) and not same_device(source, path):
        for folder in made_in:
            _fsync_directory(folder)


def publish_copied_tree(partial: str, destination_path: str) -> None:
    """Rename the finished copy at *partial* to *destination_path*, on disk.

    The step before the source of a folder move is removed. The copy function
    flushed what is in each file; the names of the files and folders are in the
    folders, so each of those is flushed here, and the one *destination_path* is
    in after the rename. *destination_path* is resolved, as a plan stores it.

    Raises:
        OSError: The rename or a flush failed. The copy is at *partial* again,
            for the caller to discard, and *destination_path* is free.
    """

    def unreadable(exc: OSError) -> None:
        raise exc

    for folder, _dirs, _names in os.walk(partial, onerror=unreadable):
        _fsync_directory(folder)
    os.rename(partial, destination_path)
    try:
        _fsync_directory(os.path.dirname(destination_path))
    except OSError:
        # By name: a folder on the way swapped for a link to the source since
        # the rename would hand the caller the source to discard.
        require_as_planned(destination_path)
        os.rename(destination_path, partial)
        raise


def move_directory(source_path: str, destination_path: str) -> None:
    """Move a whole directory so that a *complete* copy survives any interruption.

    The pack-shaped counterpart of this module's per-file ordering, for the one
    root whose registered rows are directories rather than files: an InsightFace
    pack is ``scrfd_10g_bnkps.onnx`` plus ``glintr100.onnx`` and the shelf
    catalogues the pack, not the files. The ordering is the same shape and has
    the same property - **copy → rename into place → then remove the source**,
    with the copy and every folder naming it flushed to disk before the last -
    so every interruption leaves the pack loadable at the source, at the
    destination, or (harmlessly) at both. The intermediate copy carries
    :data:`PARTIAL_SUFFIX`, so a crash mid-copy can never leave a
    half-populated directory under the name ``FaceAnalysis`` loads, which would
    be a face pipeline that starts and then fails on a missing model.

    **No SHA-256 verify, unlike a model file.** These rows have no ``sha256`` to
    compare against - the packs are declared from a directory listing, never
    hashed - so there is nothing to verify against, and ``copytree`` raises on
    the I/O errors a digest would be catching. Re-running the relocation is the
    repair, and the packs are re-downloadable besides.

    Args:
        source_path: The directory to move. Removed once the copy has landed.
        destination_path: Where it goes. Must not exist; its parent must.

    Raises:
        OSError: The copy or the removal failed, *source_path* led elsewhere
            once copied, or a copy would meet a junction in it
            (:func:`refuse_junctions`). Nothing is left under
            *destination_path* itself when it does.
    """
    if same_device(source_path, os.path.dirname(destination_path)):
        # A rename, exactly as the file path does it: atomic, nothing copied,
        # no space needed.
        os.rename(source_path, destination_path)
        return

    refuse_junctions(source_path)
    partial = destination_path + PARTIAL_SUFFIX
    resolved = real_path(source_path)
    try:
        shutil.copytree(source_path, partial, copy_function=copy_flushed)
        # The copy reads by name and can take minutes: a folder on the way
        # swapped for a link meanwhile fed it files from behind that link, and
        # the removal below would follow the same link.
        if real_path(source_path) != resolved:
            raise OSError(f"{source_path} leads elsewhere than when its copy began.")
        publish_copied_tree(partial, destination_path)
    except BaseException:
        discard_partial_tree(partial)
        raise
    shutil.rmtree(source_path)


# A trained checkpoint's previews sit beside it, in a directory named from its
# own stem: ``JimmyVehicle_0001500.safetensors`` -> ``JimmyVehicle_0001500_samples/``.
# On disk in the folder rather than in a hub store, so a person opening that
# folder sees what each file looked like, and so nothing has to be migrated when
# they move the file somewhere PixlStash is not looking.
SAMPLES_DIR_SUFFIX = "_samples"


def samples_relpath(model_relpath: str) -> str:
    """Where one model file's training previews sit, derived from its own name.

    Takes a relpath or a full path and answers in kind, keeping any directory
    part: a whole-folder relocation moves ``runA/model.safetensors``, and its
    previews are ``runA/model_samples/``, not a directory at the root.
    """
    return os.path.splitext(model_relpath)[0] + SAMPLES_DIR_SUFFIX


def samples_size(model_path: str) -> int:
    """Bytes of a model file's samples directory, or 0 when it has none.

    Counted into the space check because a run measured 1.9 GB of which
    ``samples/`` was 15 MB: small against the weights, and not nothing when the
    destination is nearly full.
    """
    directory = samples_relpath(model_path)
    if not os.path.isdir(directory):
        return 0
    total = 0
    for root, _dirs, files in os.walk(directory):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError as exc:
                logger.warning(
                    "Could not size %s while counting the samples of %s: %s. "
                    "The space check is short by that file.",
                    os.path.join(root, name),
                    model_path,
                    exc,
                )
    return total


def carry_samples(
    source_path: str, destination_path: str, *, delete_source: bool = True
) -> Optional[str]:
    """Take a model file's previews with it, or say why they did not go.

    **Non-fatal by construction, and that is the ruling**: losing a preview must
    not cost the weights. The caller has already committed the row that names
    the file at its new home, so a failure here is reported in the outcome's
    ``detail`` and the file stays moved.

    Ordered by the caller - after the row commits and before the source is
    unlinked - so ``delete_after_import`` can never outrun the copy.

    Args:
        source_path: The model file at its old location, resolved as the plan
            stored it. Its samples directory is derived from it and may not
            exist, which is the common case.
        destination_path: The model file at its new location, already contained
            against the destination folder. The samples directory is derived
            from it and must not exist.
        delete_source: True moves the directory, matching a move; False copies
            it, matching a copy-in, where the original file stays too.

    Returns:
        None when there was nothing to carry or the previews arrived, or a short
        message for the outcome's ``detail`` when they did not. **Arriving is
        what decides it, not the absence of an error**: the source removal is
        the last step of a move, so it can fail with the previews already at the
        destination, and that is a leftover duplicate for the log rather than a
        loss for the receipt.
    """
    source_dir = samples_relpath(source_path)
    if not os.path.isdir(source_dir):
        return None
    destination_dir = samples_relpath(destination_path)
    if os.path.lexists(destination_dir):
        # Refused rather than merged or replaced, for the reason the importer
        # refuses the same name: there is no undo for shelf operations. It is
        # also what makes the two platforms agree - ``os.rename`` over an
        # **empty** existing directory silently replaces it on POSIX and raises
        # on Windows, so without this check the owner's empty directory is
        # destroyed on four CI shards' worth of Linux and preserved on the other
        # four. Checking first makes it preserved everywhere.
        logger.warning(
            "Not carrying the samples of %s: %s is already there. The model "
            "moved; its previews stayed behind rather than being written over.",
            os.path.basename(source_path),
            destination_dir,
        )
        return (
            f"Samples were not carried: {os.path.basename(destination_dir)} "
            "already exists at the destination."
        )
    try:
        # The model's own copy, when it is one, can take minutes.
        require_as_planned(os.path.dirname(source_path))
        if delete_source:
            move_directory(source_dir, destination_dir)
        else:
            partial = destination_dir + PARTIAL_SUFFIX
            try:
                shutil.copytree(source_dir, partial)
                os.rename(partial, destination_dir)
            except BaseException:
                discard_partial_tree(partial)
                raise
    except OSError as exc:
        if os.path.isdir(destination_dir):
            # **They did arrive**, and only the move path can reach this: on the
            # copy path below, every failure runs ``discard_partial_tree`` on a
            # name carrying ``PARTIAL_SUFFIX``, so ``destination_dir`` cannot
            # exist here. ``move_directory`` copies, renames into place and
            # removes the source *last*, so an rmtree that fails - a locked file
            # on Windows, an EACCES on the source root, an NFS ``.nfs*`` handle -
            # raises after the previews are already at the destination.
            # Reporting that as "not carried" sends the owner hunting for
            # previews that are exactly where they should be, and their obvious
            # next move is a re-run that the destination-exists check above then
            # refuses. What is actually left is a duplicate at the source, which
            # is the same residue every other interruption in this module
            # leaves.
            logger.warning(
                "Carried the samples of %s to %s, but could not remove the "
                "originals at %s: %s. The previews are at the destination; the "
                "source copy is a duplicate and is safe to delete.",
                os.path.basename(source_path),
                destination_dir,
                source_dir,
                exc,
            )
            # Logged, not reported: ``detail`` means "the previews did not come
            # with it" - that is what the schema says and what the receipt
            # counts - and they did. Leftover bytes nobody names belong in the
            # log, exactly as ``discard_partial`` puts them there.
            return None
        logger.error(
            "Could not carry the samples of %s from %s to %s: %s. The model "
            "itself is registered at its new location; only the previews stayed "
            "behind.",
            os.path.basename(source_path),
            source_dir,
            destination_dir,
            exc,
            exc_info=True,
        )
        return f"Samples were not carried from {os.path.basename(source_dir)}: {exc}"
    return None


def require_space(destination_path: str, bytes_to_copy: int) -> None:
    """Check free space **before the first byte**, for the whole batch.

    Per file would fill the disk and fail on file 1,500 of 1,806, having
    already moved 1,499 - and there is no undo.
    """
    if bytes_to_copy <= 0:
        return
    try:
        free = shutil.disk_usage(destination_path).free
    except OSError as exc:
        logger.error(
            "Could not read free space on %s: %s. Refusing the move rather "
            "than starting a copy that may not fit.",
            destination_path,
            exc,
        )
        raise MoveRefused(
            f"Could not read free space on {destination_path}.",
            status_code=507,
        ) from exc
    required = int(bytes_to_copy * _SPACE_HEADROOM)
    if required > free:
        raise MoveRefused(
            f"Not enough space in {destination_path}: the move needs "
            f"{required / 1024**3:.2f} GB including 10 % headroom and "
            f"{free / 1024**3:.2f} GB is free. Nothing was moved.",
            status_code=507,
        )


class ModelMover:
    """Relocate ``model_file`` rows and the files they name, in that order.

    Two phases on purpose. :meth:`plan` resolves, contains and space-checks the
    whole batch and writes nothing, so a refusal is an immediate error to the
    caller rather than a background job that dies on file 1,500. :meth:`execute`
    is the part that takes minutes and belongs on a thread.
    """

    def __init__(self, hub: HubDatabase) -> None:
        """Bind the mover to an open hub.

        Args:
            hub: The hub database. Only the model-shelf tables are touched.
        """
        self._hub = hub

    # -- planning ---------------------------------------------------------

    def plan(
        self,
        items: list[tuple[int, str]],
        destination_folder_id: int,
        *,
        destination_subpath: str = "",
        flatten: bool = True,
        relocating: bool = False,
    ) -> MovePlan:
        """Resolve and check a batch without writing anything.

        Args:
            items: ``(model_folder.id, model_file.relpath)`` pairs - the
                ``model_file`` primary key, which is what the list response
                already gives the client for every copy of every row.
            destination_folder_id: Where they go. Must be registered, and must
                be a folder that is catalogued in place: a ``source`` folder is
                an ai-toolkit output root, taken *from*, never written into. It
                must also be unlocked (``movable='per_item'``): the managed
                store, the HuggingFace cache and the InsightFace packs relocate
                as a whole or not at all, so nothing is dropped into them either.
            destination_subpath: The directory inside that folder to land in,
                POSIX and relative, ``""`` for its root. It must already exist:
                a move never creates a directory the owner did not make, so a
                typo cannot scatter models into a new folder ComfyUI does not
                look in.
            flatten: True - the default, and what dropping files onto a folder
                means - lands every file at its basename. False keeps each
                file's ``relpath`` verbatim, subdirectories and all, which is
                what **relocating a whole folder** needs: a store holding
                ``runA/model.safetensors`` and ``runB/model.safetensors`` is not
                two files fighting over one name, it is a tree that has to
                arrive as a tree. Flattening it would refuse the relocation
                outright (a collision that no "move them separately" can
                resolve, because there is no such verb) or, with one such file,
                silently drop the subdirectory.
            relocating: True only for a whole-folder relocation, which is the
                one legitimate way files leave a ``root_only`` folder - the
                folder is going with them. It is a separate flag from
                ``flatten`` on purpose: ``flatten`` is about the shape of the
                destination path, this is about authority, and welding the two
                together would mean any future caller wanting a tree copy
                silently inherited the right to empty the HuggingFace cache.
                ``POST /model-folders/{id}/relocate`` is the only caller, and
                ``relocatable_identity`` has already refused every folder but
                the two that relocate - the managed store and PixlStash's own
                download folder - before it gets here.

        Returns:
            The validated :class:`MovePlan`.

        Raises:
            MoveRefused: The destination is unusable, an item names no row, a
                path would escape its registered folder, or the copy would not
                fit. Nothing has been written when this is raised.
        """
        destination = self._folder(destination_folder_id)
        if destination is None:
            raise MoveRefused("No such destination folder.", status_code=404)
        if destination["kind"] in TAKEN_FROM_KINDS:
            raise MoveRefused(
                "That folder is taken from, never written into: an ai-toolkit "
                "output root or the Downloads folder. Pick a folder the shelf "
                "catalogues.",
            )
        if destination["movable"] != "per_item" and not relocating:
            raise MoveRefused(
                "That folder is locked: PixlStash's own store, the HuggingFace "
                "cache and the InsightFace packs are not rearranged one file at "
                "a time, so nothing is moved into them either.",
                status_code=409,
            )
        if not os.path.isdir(destination["path"]):
            raise MoveRefused(
                f"Destination folder {destination['path']} is not a readable "
                "directory right now, so nothing was moved.",
                status_code=409,
            )
        if destination_subpath and relocating:
            # A relocation moves a whole folder to a new root; landing it inside
            # a subdirectory of the target would register paths the relocated
            # folder never had.
            subpath_segments(destination_subpath)
            raise MoveRefused("A relocation cannot target a subfolder.")
        subpath, destination_path = resolve_subfolder(
            destination["path"], destination_subpath, "the destination folder"
        )
        if not os.path.isdir(destination_path):
            raise MoveRefused(
                f"There is no folder {destination_subpath!r} in the destination. "
                "Create it first; a move does not make folders.",
                status_code=409,
            )

        moves: list[PlannedMove] = []
        skipped: list[MoveOutcome] = []
        claimed: set[str] = set()
        for folder_id, relpath in items:
            move = self._plan_one(
                folder_id,
                relpath,
                destination_folder_id,
                destination["path"],
                destination_path,
                subpath,
                flatten=flatten,
                relocating=relocating,
            )
            if move is None:
                skipped.append(
                    MoveOutcome(
                        folder_id,
                        relpath,
                        STATUS_SKIPPED,
                        "Already in that folder.",
                    )
                )
                continue
            if move.destination_relpath in claimed:
                raise MoveRefused(
                    f"Two files in this batch would both land on "
                    f"{move.destination_relpath!r}. Nothing was moved; move them "
                    "separately or rename one first."
                )
            claimed.add(move.destination_relpath)
            moves.append(move)

        # The samples directory travels with the file, so its bytes are part of
        # what has to fit. Excluded for a same-device move for the same reason
        # the file is: it is a rename. **Not** exact for a same-device *copy-in*
        # (``delete_source=False``), which does copy both and is counted as
        # zero - a pre-existing gap this inherits rather than closes, and one no
        # route reaches today because nothing passes ``delete_source=False``.
        bytes_to_copy = sum(
            move.size + samples_size(move.source_path)
            for move in moves
            if not move.same_device
        )
        require_space(destination_path, bytes_to_copy)
        logger.info(
            "Planned a move of %d file(s) into %s: %d byte(s) to copy, %d "
            "rename(s), %d already there.",
            len(moves),
            destination_path,
            bytes_to_copy,
            sum(1 for move in moves if move.same_device),
            len(skipped),
        )
        return MovePlan(
            destination_folder_id=destination_folder_id,
            destination_path=destination_path,
            destination_subpath=subpath,
            flatten=flatten,
            moves=moves,
            bytes_to_copy=bytes_to_copy,
            skipped=skipped,
        )

    def _plan_one(
        self,
        folder_id: int,
        relpath: str,
        destination_folder_id: int,
        destination_path: str,
        destination_dir: str,
        subpath: str,
        *,
        flatten: bool,
        relocating: bool = False,
    ) -> Optional[PlannedMove]:
        row = self._hub.fetchone(
            "SELECT mf.model_id, mf.state, m.sha256, m.file_size, f.path AS "
            "folder_path, f.movable AS folder_movable FROM model_file mf "
            "JOIN model m ON m.id = mf.model_id "
            "JOIN model_folder f ON f.id = mf.model_folder_id "
            "WHERE mf.model_folder_id = ? AND mf.relpath = ?",
            (folder_id, relpath),
        )
        if row is None:
            raise MoveRefused(
                f"No registered copy at {relpath!r} in folder {folder_id}.",
                status_code=404,
            )
        # **Two values, and the pair is the point.** `root_only` says the folder
        # relocates as a whole - PixlStash's own downloads and the InsightFace
        # packs. `fixed` says it cannot relocate at all, because another tool
        # owns where it lives - the HuggingFace cache. Neither permits a
        # per-item move out, so keying on one would leave the other open, which
        # is exactly how a rename of this vocabulary could silently drop the
        # protection. Refused here, at the single point every move funnels
        # through, rather than by each caller remembering to ask.
        #
        # The cache is why this is a containment site and not a tidiness rule.
        # It is not a folder of files: it is `blobs/` under content hashes with
        # `snapshots/` symlinking names onto them, it is shared with every other
        # HF tool on the machine, and a row's relpath there is a whole repo
        # DIRECTORY. Moving one does not relocate a model, it breaks
        # HuggingFace's bookkeeping for ComfyUI and everything else too. Its
        # real control is `HF_HOME`, read at import: a restart and a
        # re-download, not a move - which is the distinction `fixed` exists to
        # record.
        if row["folder_movable"] in ("root_only", "fixed") and not relocating:
            raise MoveRefused(
                f"{relpath!r} is inside a folder whose files are not moved one "
                "at a time, so nothing was moved. PixlStash's own model folders, "
                "the InsightFace packs and the HuggingFace cache are listed so "
                "you can see what they cost on disk, not to be rearranged: the "
                "cache in particular is a symlink store shared with your other "
                "tools, and moving a file out of it corrupts it for all of them "
                "rather than relocating anything.",
                status_code=409,
            )
        if folder_id == destination_folder_id and relpath_dir(relpath) == subpath:
            # Not an error: the shelf lets a user drop a mixed selection onto a
            # folder, and the files already in it are simply nothing to do. The
            # caller still hears about them - ``plan`` turns this ``None`` into
            # a ``skipped`` outcome - because an item that vanishes between the
            # request and the results is one the client cannot account for.
            #
            # **The directory, not just the folder.** Comparing folder ids alone
            # skipped a LoRA at the root of a StabilityMatrix ``Models`` folder
            # dropped onto ``Models/Lora``: same registered folder, so "already
            # there", and the move did nothing (#2204). A file is already there
            # only when it sits directly in the directory it is being moved to.
            return None

        try:
            source_path = resolve_path_within(row["folder_path"], relpath)
        except ValueError as exc:
            # The unlink is what makes this a containment site. A relpath that
            # escapes its folder is a broken row, not a request to delete
            # somebody's file outside the shelf.
            logger.error(
                "Refusing to move %r out of registered folder %s: it resolves "
                "outside it (%s). The row is wrong; nothing was touched.",
                relpath,
                row["folder_path"],
                exc,
            )
            raise MoveRefused(
                f"{relpath!r} resolves outside its registered folder."
            ) from exc

        # Flattened to the basename when a *selection* is dropped onto a folder:
        # that means "put it in that folder", not "recreate three levels of
        # somebody else's tree in it". A collision is refused below, never
        # silently overwritten. A whole-folder relocation passes
        # ``flatten=False`` and keeps the tree, because there the tree *is* the
        # thing being moved.
        #
        # The containment that follows is **reachable and load-bearing in both
        # modes**, not a sanitizer. ``basename`` neutralises ``..`` but not a
        # *symlink* standing at the destination filename: ``resolve_path_within``
        # calls ``realpath``, so a dangling ``dest/alice.safetensors ->
        # /elsewhere/alice.safetensors`` is refused here - and only here, since
        # ``os.path.exists`` is False for a dangling link and the collision check
        # below would wave it through. Before #1012 that led straight into an
        # ``os.replace`` writing outside the registered folder; publication now
        # refuses the taken name as well, but this is where the refusal is a 4xx
        # naming the file rather than a failed item on a worker thread. Asserted
        # at both ends in ``tests/test_model_move.py``.
        destination_relpath = (
            os.path.join(*subpath.split("/"), os.path.basename(relpath))
            if flatten
            else relpath
        )
        try:
            resolved_destination = resolve_path_within(
                destination_path, destination_relpath
            )
        except ValueError as exc:
            logger.error(
                "Refusing to write %r into %s: it resolves outside the "
                "destination folder (%s).",
                destination_relpath,
                destination_path,
                exc,
            )
            raise MoveRefused(
                f"{destination_relpath!r} would be written outside the "
                "destination folder."
            ) from exc

        if not os.path.exists(source_path):
            raise MoveRefused(
                f"{relpath!r} is registered but is not on disk (state "
                f"{row['state']!r}), so there is nothing to move.",
                status_code=409,
            )
        self._check_destination_free(
            resolved_destination, destination_folder_id, destination_relpath
        )

        return PlannedMove(
            model_id=int(row["model_id"]),
            source_folder_id=folder_id,
            source_relpath=relpath,
            source_path=source_path,
            destination_relpath=destination_relpath,
            destination_path=resolved_destination,
            sha256=row["sha256"],
            size=int(os.path.getsize(source_path)),
            # Against the directory the file lands in, not the folder root: a
            # drive mounted at a subfolder is another device under one folder.
            same_device=same_device(source_path, destination_dir),
        )

    def _check_destination_free(
        self,
        destination: str,
        destination_folder_id: int,
        destination_relpath: str,
    ) -> None:
        """Refuse rather than overwrite a file the caller did not name.

        A move that clobbers is a move that destroys data the shelf never
        offered to touch, and there is no undo for shelf operations.

        Run **twice**: once in :meth:`plan`, so a doomed batch is a 4xx to the
        caller rather than a background job, and again in :meth:`_move_one`
        immediately before the write, because the plan ran in the POST and the
        write runs minutes later on the worker thread. ``SHELF_IO_LOCK`` keeps
        the other shelf operation out of that gap; the owner, ComfyUI or a
        trainer is not under any lock of ours.

        Neither run is what makes a move safe - a check is a moment and the copy
        that follows it takes minutes. :func:`publish_no_clobber` is what makes
        it safe, by refusing at the instant of publication. These two exist to
        refuse *early*, with a message naming the file, and to catch the case the
        filesystem cannot see at all: a hub row about a file nobody could look
        at (:func:`is_still_listed`). The row of a file that is gone does not
        refuse; :meth:`_repoint` replaces it.
        """
        if os.path.exists(destination):
            raise MoveRefused(
                f"{destination_relpath} already exists in the destination "
                "folder. Nothing was moved."
            )
        if is_still_listed(self._hub, destination_folder_id, destination_relpath):
            raise MoveRefused(still_listed_message(destination_relpath))

    # -- execution --------------------------------------------------------

    def execute(
        self,
        plan: MovePlan,
        *,
        delete_source: bool = True,
        should_cancel: Optional[Callable[[], bool]] = None,
        on_progress: Optional[Callable[[MoveOutcome], None]] = None,
        on_bytes: Optional[Callable[[int], None]] = None,
    ) -> MoveReport:
        """Carry out a planned batch, one file at a time.

        Args:
            plan: The result of :meth:`plan`.
            delete_source: False leaves the original in place, which makes this
                a register-a-second-copy rather than a move. No route passes it
                today - the ai-toolkit import writes its own rows, because it
                creates the ``model`` as well as the ``model_file``.
            should_cancel: Consulted **between** files. Cancelling stops the
                queue and rolls nothing back: the files already moved are moved,
                which is the ruling, and is also the only answer that does not
                need a second crash-window argument for the rollback.
            on_progress: Called with each :class:`MoveOutcome` as it is decided.
            on_bytes: Called with a byte count as each chunk of a model file is
                copied and again as it is read back to verify. Renames report
                nothing, and nor does a ``<stem>_samples/`` carry, so the sum
                stays short of twice ``bytes_to_copy`` when previews travel.

        Returns:
            A :class:`MoveReport` with one outcome per planned file.
        """
        report = MoveReport()
        # The already-there items lead, because they were decided in ``plan``
        # and are the only outcomes a cancel can never touch. Reported rather
        # than dropped: a caller has to be able to match what it asked for
        # against what came back.
        for outcome in plan.skipped:
            report.outcomes.append(outcome)
            if on_progress is not None:
                on_progress(outcome)
        for index, move in enumerate(plan.moves):
            if should_cancel is not None and should_cancel():
                report.cancelled = True
                # Indexed off ``plan.moves``, not off ``len(report.outcomes)``,
                # which also counts the skipped items.
                for remaining in plan.moves[index:]:
                    report.outcomes.append(
                        MoveOutcome(
                            remaining.source_folder_id,
                            remaining.source_relpath,
                            STATUS_CANCELLED,
                        )
                    )
                break
            outcome = self._move_one(
                move, plan, delete_source=delete_source, on_bytes=on_bytes
            )
            report.outcomes.append(outcome)
            if on_progress is not None:
                on_progress(outcome)
        logger.info(
            "Move into %s finished: %s%s.",
            plan.destination_path,
            report.counts(),
            " (cancelled)" if report.cancelled else "",
        )
        return report

    def _move_one(
        self,
        move: PlannedMove,
        plan: MovePlan,
        *,
        delete_source: bool,
        on_bytes: Optional[Callable[[int], None]] = None,
    ) -> MoveOutcome:
        try:
            self._check_destination_free(
                move.destination_path,
                plan.destination_folder_id,
                move.destination_relpath,
            )
        except MoveRefused as exc:
            logger.warning(
                "Refusing to move %s -> %s: the destination stopped being free "
                "between planning and now (%s). The source is untouched.",
                move.source_path,
                move.destination_path,
                exc,
            )
            return MoveOutcome(
                move.source_folder_id, move.source_relpath, STATUS_FAILED, str(exc)
            )
        try:
            require_as_planned(move.source_path)
            # ``flatten=False`` moves a tree, so the destination subdirectory
            # may not exist yet. A flattened move never makes one: a subfolder
            # removed since the plan fails the file (the write finds no
            # directory) rather than being quietly recreated.
            if not plan.flatten:
                make_folders(os.path.dirname(move.destination_path), move.source_path)
            if move.same_device and delete_source:
                return self._rename(move, plan)
            return self._copy_verify_repoint_unlink(
                move, plan, delete_source=delete_source, on_bytes=on_bytes
            )
        except (OSError, sqlite3.IntegrityError, RepointLost) as exc:
            logger.error(
                "Moving %s -> %s failed: %s. The source is untouched.",
                move.source_path,
                move.destination_path,
                exc,
                exc_info=True,
            )
            return MoveOutcome(
                move.source_folder_id, move.source_relpath, STATUS_FAILED, str(exc)
            )

    def _rename(self, move: PlannedMove, plan: MovePlan) -> MoveOutcome:
        """Same filesystem: publish the destination name, then repoint.

        No copy, no verify and no space check, because no second copy is made -
        the ruling. The residue of a crash between the two steps is a file at the
        destination that no row names plus a row that will read ``missing``, and
        the next scan of either folder re-links it by content with its
        curation intact. That is narrower than the copy path's guarantee, and it
        is bought with a window measured in syscalls rather than in minutes of
        I/O.

        The publication is :func:`publish_no_clobber` rather than ``os.rename``
        because a rename would silently replace a file that appeared at the
        destination name since the check above (#1012).
        """
        publish_no_clobber(move.source_path, move.destination_path)
        try:
            self._repoint(move, plan)
        except RepointLost:
            # The row that authorised this move is gone - its folder was
            # forgotten, or the copy was deleted, while the rename ran. Same
            # undo as the key-taken case below: put the file back at the path
            # the (now absent) registration named, which is where re-adding that
            # folder will find it again. Leaving it renamed away would hide it
            # from both folders.
            logger.error(
                "The location row for (folder %s, %r) vanished between the plan "
                "and the commit; renaming %s back and failing this file.",
                move.source_folder_id,
                move.source_relpath,
                move.destination_path,
                exc_info=True,
            )
            os.rename(move.destination_path, move.source_path)
            raise
        except sqlite3.IntegrityError:
            # Somebody registered this destination key between the check above
            # and this commit - a rescan, which is deliberately not under
            # SHELF_IO_LOCK. Put the file back: the row still names the source,
            # and leaving it renamed away is the dangling row this whole module
            # exists to prevent. The racing row is left for the rescan that owns
            # it; correcting somebody else's bookkeeping from inside a failed
            # move is how a tombstone gets deleted by accident.
            logger.error(
                "The destination key (folder %s, %r) was registered between the "
                "check and the commit; renaming %s back and failing this file.",
                plan.destination_folder_id,
                move.destination_relpath,
                move.destination_path,
                exc_info=True,
            )
            # ``os.rename`` and not :func:`publish_no_clobber`: this is putting
            # our own file back at the name our own row still holds, and the row
            # naming content it does not describe is the state this module
            # exists to prevent. Refusing here because something appeared at the
            # source name in the meantime would leave exactly that.
            os.rename(move.destination_path, move.source_path)
            raise
        # After the row is committed, exactly as the copy path does it: a
        # failure here costs previews, never the file. Nothing is unlinked on
        # this path - the rename *was* the move - so this is simply last.
        detail = carry_samples(move.source_path, move.destination_path)
        return MoveOutcome(
            move.source_folder_id, move.source_relpath, STATUS_MOVED, detail
        )

    def _copy_verify_repoint_unlink(
        self,
        move: PlannedMove,
        plan: MovePlan,
        *,
        delete_source: bool,
        on_bytes: Optional[Callable[[int], None]] = None,
    ) -> MoveOutcome:
        """The invariant, in the only order that has no dangling-row window."""
        partial = move.destination_path + PARTIAL_SUFFIX
        copied = file_signature(move.source_path)
        try:
            written = copy_and_digest(move.source_path, partial, on_bytes=on_bytes)
            # Read the destination back. The source digest above proves what left;
            # only re-reading proves what arrived, which is the entire point of
            # verifying a copy rather than trusting the write.
            arrived = file_digest(partial, on_bytes=on_bytes)
            if arrived != written:
                raise OSError(
                    f"Copy of {move.source_path} verified as {arrived} but "
                    f"{written} was read from the source; the destination copy "
                    "was discarded and the original is untouched."
                )
            if move.sha256 is not None and written != move.sha256:
                # The row's hash no longer names the bytes on disk. Moving would
                # carry the wrong identity to the new path, where the Civitai
                # lookup and the public {sha256}/file route both resolve on it.
                raise OSError(
                    f"{move.source_relpath} hashes as {written} but is "
                    f"registered as {move.sha256}; try again once its folder's "
                    "next scan has re-read it."
                )
            published = os.lstat(partial)
            publish_no_clobber(partial, move.destination_path)
            try:
                _fsync_directory(os.path.dirname(move.destination_path))
            except OSError:
                discard_publication(move.destination_path, published)
                raise
        except OSError:
            discard_partial(partial)
            raise

        # Durable before the unlink, and *only* then the unlink.
        try:
            self._repoint(move, plan, delete_source=delete_source)
        except RepointLost:
            # Nothing has been unlinked yet - that is the whole point of the
            # ordering - so the undo is to drop the copy. The source file is
            # still where it was, unregistered, exactly as forgetting its folder
            # left every other file in it. The copy is dropped by name, so a
            # folder on the way to it swapped for a link to the source's folder
            # since the publication would drop the source.
            require_as_planned(os.path.dirname(move.destination_path))
            logger.error(
                "The location row for (folder %s, %r) vanished between the plan "
                "and the commit; discarding the copy at %s and failing this "
                "file. The source is untouched.",
                move.source_folder_id,
                move.source_relpath,
                move.destination_path,
                exc_info=True,
            )
            discard_partial(move.destination_path)
            raise
        except sqlite3.IntegrityError:
            # See ``_rename``. Here the undo is simply to drop the copy we just
            # made: the source has not been touched and its row still names it.
            require_as_planned(os.path.dirname(move.destination_path))
            logger.error(
                "The destination key (folder %s, %r) was registered between the "
                "check and the commit; discarding the copy at %s and failing "
                "this file.",
                plan.destination_folder_id,
                move.destination_relpath,
                move.destination_path,
                exc_info=True,
            )
            discard_partial(move.destination_path)
            raise
        # The samples sit inside the existing window rather than widening it:
        # after the durable commit, before the unlink the commit authorises. A
        # crash here still leaves the file at both paths with the row naming the
        # destination, which is what the table at the top of this module says.
        detail = carry_samples(
            move.source_path, move.destination_path, delete_source=delete_source
        )
        if not delete_source:
            return MoveOutcome(
                move.source_folder_id, move.source_relpath, STATUS_COPIED, detail
            )
        try:
            # The row names the copy by path: a folder on the way to it swapped
            # for a link to the source's folder since the publication has the
            # row naming the source itself.
            require_as_planned(os.path.dirname(move.destination_path))
        except OSError as exc:
            logger.error(
                "Moved %s to %s, but kept the original: %s",
                move.source_path,
                move.destination_path,
                exc,
            )
            return MoveOutcome(
                move.source_folder_id, move.source_relpath, STATUS_SOURCE_KEPT, detail
            )
        if not unlink_source(move.source_path, copied):
            logger.warning(
                "%s changed while it was being moved to %s, or could not be "
                "removed; it is kept, and the copy is the one registered.",
                move.source_path,
                move.destination_path,
            )
            return MoveOutcome(
                move.source_folder_id,
                move.source_relpath,
                STATUS_SOURCE_KEPT,
                detail,
            )
        return MoveOutcome(
            move.source_folder_id, move.source_relpath, STATUS_MOVED, detail
        )

    def _repoint(
        self, move: PlannedMove, plan: MovePlan, *, delete_source: bool = True
    ) -> None:
        """Point the location row at the destination, in one transaction.

        A move repoints the existing row; a copy-in (``delete_source=False``)
        inserts a second one, because both copies then exist and the shelf's
        whole model is that one content row can have several locations.

        **The repointing branch requires exactly one affected row** and rolls
        back and raises :class:`RepointLost` otherwise. ``UPDATE`` reports zero
        rows as success, so without the check a source folder forgotten mid-move
        - its location rows deleted - let the mover unlink the source and report
        ``moved`` with nothing registering the bytes it had just written
        (#1017).

        **The predicate is the source key and nothing else**, deliberately.
        ``model_file`` is ``PRIMARY KEY (model_folder_id, relpath)``, so the key
        already matches at most one row and adding ``model_id`` cannot narrow a
        real ambiguity - it can only *miss*. Duplicate checkpoints are folded by
        rewriting ``model_file.model_id`` to the survivor.
        :class:`~pixlstash.tasks.checkpoint_hash_task.CheckpointHashTask` waits
        for ``SHELF_IO_LOCK`` to do that, but this key does not rely on it. The
        row is still there and still names this file; only its model was
        consolidated. Failing on that would discard a finished copy and report a
        legitimate move failed.

        The insert branch needs no check either: an ``INSERT`` that does not
        raise inserted its row, and a destination folder or model that went away
        in the meantime is a foreign-key error, handled with the UNIQUE one
        below.
        """
        now = _utcnow()
        mtime = os.stat(move.destination_path).st_mtime_ns
        with self._hub.transaction() as conn:
            drop_gone_row(conn, plan.destination_folder_id, move.destination_relpath)
            if delete_source:
                cursor = conn.execute(
                    "UPDATE model_file SET model_folder_id = ?, relpath = ?, "
                    "state = ?, seen_at = ?, file_mtime = ? "
                    "WHERE model_folder_id = ? AND relpath = ?",
                    (
                        plan.destination_folder_id,
                        move.destination_relpath,
                        STATE_PRESENT,
                        now,
                        mtime,
                        move.source_folder_id,
                        move.source_relpath,
                    ),
                )
                affected = int(cursor.rowcount or 0)
                if affected != 1:
                    # Raised inside the ``with``, so the transaction rolls back
                    # and nothing is half-written. The key is the primary key,
                    # so this can only ever be zero - spelled ``!= 1`` because
                    # what the unlink is authorised by is *one* row moving, and
                    # a schema change that widened the key must fail here rather
                    # than quietly repoint several.
                    raise RepointLost(
                        f"Repointing (folder {move.source_folder_id}, "
                        f"{move.source_relpath!r}) to "
                        f"(folder {plan.destination_folder_id}, "
                        f"{move.destination_relpath!r}) affected {affected} "
                        "row(s), not exactly 1; the registration this move was "
                        "authorised by is gone."
                    )
            else:
                # No ``ON CONFLICT``: the destination key was checked free
                # twice, so a conflict here means a racing writer took it, and
                # ``DO UPDATE`` would repoint *their* row at this file. The
                # UNIQUE raises and ``_copy_verify_repoint_unlink`` discards the
                # copy it just made - the same fail-closed answer the repointing
                # branch above gets for free.
                conn.execute(
                    "INSERT INTO model_file (model_id, model_folder_id, relpath, "
                    "state, seen_at, file_mtime) VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        move.model_id,
                        plan.destination_folder_id,
                        move.destination_relpath,
                        STATE_PRESENT,
                        now,
                        mtime,
                    ),
                )

    def _folder(self, folder_id: int) -> Optional[dict]:
        row = self._hub.fetchone(
            "SELECT id, path, kind, movable FROM model_folder WHERE id = ?",
            (folder_id,),
        )
        return None if row is None else dict(row)
