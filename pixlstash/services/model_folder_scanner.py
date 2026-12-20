"""Walk the registered model folders and record what is on disk.

The shelf's rows come from here. A registered ``model_folder`` is walked for
``.safetensors`` files, each file's header is read (never its tensors, see
:mod:`pixlstash.utils.adapter_header`), and what comes back becomes one ``model``
row saying what the file *is* plus one ``model_file`` row per copy saying where
it *lives*.

There is no per-kind branch, because there is no per-kind table. ``file_kind``
carries what the header proved - ``adapter``, ``checkpoint`` or ``unknown`` -
and only two things follow from it:

* an **adapter** and an **unknown** are hashed on sight, so ``sha256`` is their
  identity from the first scan;
* a **checkpoint** is registered instantly with ``sha256`` NULL, because it may
  be 24 GB and the shelf must not stall behind it. ``MissingCheckpointHashFinder``
  fills the hash in later, which is what ``hashed_at`` was always for. Until
  then the row is identified by the location it was found at, which is exactly
  what ``model_file`` is.

``unknown`` is stored as ``unknown`` and never promoted by a scan: a marker-free
file too small to be a base model is most likely an adapter format we have not
met yet, so it stays visible and correctable on the shelf. (The one-shot hub
data backfills in :mod:`pixlstash.hub.schema` re-file from the folder once.) A correction the owner makes
is never re-derived away - every column a person can edit is written with
``COALESCE`` on the *stored* value, and ``file_kind`` is not rewritten at all,
because the row is keyed by content and the parser would only ever repeat the
guess the owner just overruled.

**Detection proposes, it never applies.** A file that has vanished flips its
``model_file`` row to ``missing`` and nothing is deleted, so the ``model`` row
keeps the name, triggers and attachments the user gave it and re-linking is
automatic when the file comes back. Anything we could not *look* at is a
different fact and gets a different state: ``unreachable``, meaning "we do not
know". That applies to a whole folder we cannot open and, just as importantly,
to a subdirectory inside one we can - a NAS mounted under a registered folder
must not read as a deletion the moment it drops.

``kind = 'source'`` folders are skipped entirely. They are ai-toolkit output
roots, scanned for importable *runs* by :mod:`pixlstash.utils.training_run_folder` and
never catalogued in place - the same distinction the product already makes
between a reference folder and an import folder. ``kind = 'downloads'`` is
skipped for the same reason: its models are moved out by
:mod:`pixlstash.services.downloads_intake`, not listed where they landed.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, NamedTuple, Optional

from pixlstash.hub.db import HubDatabase
from pixlstash.pixl_logging import get_logger
from pixlstash.utils.adapter_header import (
    FILE_ADAPTER,
    FILE_CHECKPOINT,
    FILE_UNKNOWN,
    AdapterInfo,
    classify_model_file,
    describe_adapter,
)
from pixlstash.utils.known_base_models import SOURCE_RANK, identify, rank
from pixlstash.utils.model_utils import quant_from_filename
from pixlstash.utils.path_utils import (
    open_unchanged,
    path_is_within,
    require_regular_file,
)

logger = get_logger(__name__)

# The states a ``model_file`` row can be in. ``missing`` is a fact ("the folder
# was readable and the file was not in it"); ``unreachable`` is the absence of
# one ("we could not look").
STATE_PRESENT = "present"
STATE_MISSING = "missing"
STATE_UNREACHABLE = "unreachable"

# A copy the owner removed on purpose, to keep one of several (#1439). Not the
# scanner's to write, and deliberately not ``missing``: a removed copy is a
# different fact from one the scan could not find, and the row outlives its file
# precisely so the model's identity outlives the delete - a recipe naming that
# filename still reaches the model, and a loader resolves to a copy that is
# still there. Which is why **every sweep below skips it**: the scan will keep
# finding it absent, and letting that re-label the row ``missing`` would throw
# the fact away on the next walk of the folder.
STATE_REMOVED = "removed"

# A row in one of these has no file behind it, and no sweep deletes it. So it
# does not hold its name: a file that lands there takes the row over, whether a
# scan finds it or PixlStash puts it there.
STATES_WITHOUT_FILE = (STATE_MISSING, STATE_REMOVED)

# What the shelf catalogues. **A tuple, and every consumer asks this rather
# than spelling an extension**: "is this a model file" is one question with one
# answer, and the upload rule, the folder picker and the model-ghost judgement
# all have to move together when it changes.
#
# ``.gguf`` carries no readable header here - only its FILENAME is parsed, for
# the display name and the quant postfix - so a GGUF is registered with the
# same fields a `.safetensors` with an unreadable header would have, plus the
# one its name can answer. Parsing the GGUF header is a real subsystem and
# deliberately not built: the name is enough to shelve and badge the file.
#
# ``.pth`` is the same: almost every image upscaler ships as one, and its kind
# comes from the folder it sits in (``upscale_models/``). Its bytes are hashed,
# never unpickled.
SHELF_MODEL_SUFFIXES = (".safetensors", ".gguf", ".pth")

# The one suffix a safetensors header can be read from. Everything else on the
# shelf is described from its filename alone.
HEADER_SUFFIX = ".safetensors"

# How long a new ``.gguf`` or ``.pth`` must sit unchanged before a scan hashes
# it. Neither format says how long it should be, so its mtime is all a scan can
# go on; a ``.safetensors`` is checked against its own header instead.
ARRIVING_SETTLE_S = 10.0

# ai-toolkit output roots are taken FROM, never catalogued in place.
SOURCE_FOLDER_KIND = "source"

# The Downloads folder the shelf watches. Taken from as well: a model that lands
# there is moved into the default folder (`services/downloads_intake.py`), so
# cataloguing it in place would register a copy that is about to leave.
DOWNLOADS_FOLDER_KIND = "downloads"

# Every kind that is taken from: never scanned, never a destination.
TAKEN_FROM_KINDS = (SOURCE_FOLDER_KIND, DOWNLOADS_FOLDER_KIND)

# Anything the scanner finds on disk was put there by something other than a
# PixlStash-orchestrated training run; ``trained`` is reserved for the latter,
# which also carries a ``training_run_id``.
PROVENANCE_EXTERNAL = "external"

_HASH_CHUNK_BYTES = 1024 * 1024

# Where a file reached through a link is not read: system secrets, and files
# whose reads hang or never end. Not validate_reference_folder_path's list:
# models are often linked from /usr/local, /snap or C:\Program Files.
_LINK_BLOCKLIST = (
    "/proc",
    "/sys",
    "/dev",
    "/etc",
    "/boot",
    "/private/etc",
    "/System",
    "C:\\Windows",
)
# Runtime state and secrets, blocked for links apart from the user mounts in it:
# udisks drives under ``media``, and GVFS shares and Flatpak's document portal
# under ``user/<uid>``.
_RUN_DIR = "/run"
_USER_MOUNT_UNDER_RUN = re.compile(r"(media|user/\d+/(gvfs|doc))(/|$)")
# (link, target) pairs already warned about, so a rescan does not repeat it.
_LOGGED_LINK_SKIPS: set[tuple[str, str]] = set()

# Above this, a file is hashed later by MissingCheckpointHashFinder instead of
# during the scan.
#
# The question was always about SIZE - "it may be 24 GB and the shelf must not
# stall behind it" - and `file_kind == 'checkpoint'` was a usable proxy for it
# only while `checkpoint` was the one large kind. It stopped being one the
# moment text encoders got a kind of their own: a 23 GB T5 is precisely the read
# the finder exists to defer, and it would have gone back to being paid inline.
#
# 2 GiB is where the stall starts to be worth deferring, not a boundary between
# kinds - nothing here needs one, because this is only ever asked about the
# non-adapter kinds. An image VAE and a CLIP measure a few hundred MB and are
# hashed inline; a base model, a large text encoder and a multi-gigabyte video
# VAE all sit above it and are left to the finder, which is right for each of
# them for the same reason: they are a long read, whatever they are.
_DEFER_HASH_BYTES = 2 * 1024**3

# Files per write transaction. The hub's multi-process contract is "short
# transactions only", and this also means an interrupted scan keeps the rows it
# already wrote instead of discarding the whole folder.
_WRITE_BATCH = 200

# ...and however long a record may wait for that batch to fill. The count alone
# bounds the transaction; it does not bound *visibility*, and on a real folder
# those are wildly different numbers. A 91-file folder is one commit, at the very
# end, while the scan spends nearly all of its minutes hashing adapters inline -
# so ``MissingCheckpointHashFinder`` saw zero rows at any point during a measured
# 6.11 GB scan and could only start once the scan had finished. The two now
# overlap instead of running nose to tail.
#
# Time, not a smaller count, because the cost driver is per-file hashing time:
# ten 4 GB adapters are ten files and several minutes, so any count that bounded
# latency for them would be one. Commits are cheap enough to spend freely -
# measured on the hub (WAL, synchronous=NORMAL) at **0.06 ms marginal per extra
# commit** over 1,800 files, i.e. committing every single file costs 100 ms on a
# scan that reads tens of gigabytes. ``_WRITE_BATCH`` is therefore left alone: it
# bounds transaction size, which is a job it still does correctly.
_WRITE_INTERVAL_S = 2.0

# SQLite LIKE wildcards. Escaped before a relpath prefix is used in a LIKE, or a
# folder named ``sd_xl`` would match ``sdaxl``.
_LIKE_ESCAPE = str.maketrans({"\\": "\\\\", "%": "\\%", "_": "\\_"})


@dataclass
class FolderScanResult:
    """What one folder's scan did, for logs and for the B5 API to report."""

    folder_id: int
    path: str
    state: str
    adapters: int = 0
    checkpoints: int = 0
    unreadable: int = 0
    missing: int = 0
    unreachable: int = 0
    # Links skipped because their targets are in a system directory.
    skipped_links: int = 0
    skipped: bool = False
    # Files left for a later scan because they are still being written: an
    # in-flight sibling (``foo.safetensors.part``) or a safetensors shorter
    # than its own header says.
    arriving: int = 0
    # The ``model.id`` of every copy this scan found that the folder had no
    # ``present`` row for, so the shelf can be told what arrived.
    arrived_model_ids: list[int] = field(default_factory=list)


class _FileRecord(NamedTuple):
    """One file's scan result, ready to write.

    ``model_id`` is set only when the file was recognised from this folder's own
    row and neither its size nor its mtime moved, so nothing had to be parsed or
    hashed. Every other field is then irrelevant and the write is a single
    ``model_file`` touch.
    """

    relpath: str
    size: int
    mtime_ns: int
    model_id: Optional[int] = None
    digest: Optional[str] = None
    file_kind: str = FILE_UNKNOWN
    kind: Optional[str] = None
    display_name: Optional[str] = None
    filename: Optional[str] = None
    base_model: Optional[str] = None
    trigger_words: Optional[str] = None
    training_step: Optional[int] = None
    param_count: Optional[int] = None
    family: Optional[str] = None
    quant: Optional[str] = None
    weights_id: Optional[str] = None
    base_model_canonical: Optional[str] = None
    base_model_source: Optional[str] = None


class _KnownFile(NamedTuple):
    """A ``present`` location row as the unchanged-file fast path needs it.

    ``file_kind`` comes off the joined ``model`` row and is only used to count
    the file into the right bucket: taking the fast path means nothing was
    parsed, so what the file is has to be read back rather than re-derived.

    ``has_header_facts`` is false for a row registered before ``family``,
    ``quant`` and ``weights_id`` existed, and for one whose base model nothing
    has identified yet (``base_model_source`` NULL). Those need the header and
    never the bytes, so the fast path re-reads the header for it and still
    skips the hash. The second case is how a base model added to
    ``known_base_models`` in a later release reaches a file scanned before it.
    """

    model_id: int
    file_kind: str
    file_size: Optional[int]
    file_mtime: Optional[int]
    has_header_facts: bool = True


def sha256_file(path: str, size: int, mtime_ns: int) -> str:
    """Return the full-file SHA-256 of *path* as lowercase hex.

    Full file, unconditionally: ``model.sha256`` is an interop value (Civitai
    lookup, the public ``{sha256}/file`` path, the ComfyUI node), so a sampled
    digest in that column would break interop silently rather than loudly.

    Read through :func:`open_unchanged`, so the digest is of the file that has
    the *size* and *mtime_ns* recorded beside it; a changed file raises
    ``OSError``.
    """
    require_regular_file(path)
    digest = hashlib.sha256()
    with open_unchanged(path, size, mtime_ns) as handle:
        while chunk := handle.read(_HASH_CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()


def _reads_a_header(path: str) -> bool:
    """Whether this file's own bytes can be asked what it is.

    The shelf catalogues more than one suffix and only one of them carries a
    readable header, so this is the question both the fast path and the full
    describe ask - never "is it a GGUF", which would need editing again the
    next time a format is added.
    """
    return path.lower().endswith(HEADER_SUFFIX)


def _identify(
    abs_path: str, info: Optional[AdapterInfo] = None
) -> tuple[Optional[str], Optional[str]]:
    """The base model this file's evidence names, and which evidence said so.

    The header's declarations when there is a header, then the file's own name
    and the checkpoint name kohya recorded training against.
    """
    if info is None:
        return identify([], [os.path.basename(abs_path)])
    return identify(
        [info.base_model, info.architecture],
        [os.path.basename(abs_path), info.trained_on],
    )


def _still_arriving(path: str) -> bool:
    """Whether *path* looks like a file that is still being written.

    An in-flight sibling says so outright. A ``.gguf`` or ``.pth`` is arriving
    until it has gone ``ARRIVING_SETTLE_S`` unchanged. A safetensors is arriving
    when its header reads but its tensors run past the end of the file, which
    is a download with its header in and its bytes still coming. A header that does
    not read at all is left to ``_describe``, which refuses the file as
    unreadable and says so, because a broken file and one whose first bytes
    have not landed look the same and the warning is what the broken one needs.
    """
    # Local: downloads_intake imports this module.
    from pixlstash.services.downloads_intake import (
        IN_FLIGHT_SUFFIXES,
        safetensors_complete,
    )

    if any(os.path.exists(path + suffix) for suffix in IN_FLIGHT_SUFFIXES):
        return True
    if not path.lower().endswith(HEADER_SUFFIX):
        try:
            return time.time() - os.path.getmtime(path) < ARRIVING_SETTLE_S
        except OSError as exc:
            logger.info("Cannot stat %s, leaving it for the next scan: %s", path, exc)
            return True
    return not safetensors_complete(path) and describe_adapter(path) is not None


def _in_system_directory(target: str) -> bool:
    """Whether a link's resolved *target* is somewhere a linked model is not read."""
    if path_is_within(target, _RUN_DIR):
        return not _USER_MOUNT_UNDER_RUN.match(os.path.relpath(target, _RUN_DIR))
    return any(path_is_within(target, root) for root in _LINK_BLOCKLIST)


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


class ModelFolderScanner:
    """Reconcile the ``model`` and ``model_file`` tables with what is on disk.

    Holds no state between calls: every method takes the hub connection handed
    to the constructor, does its filesystem work outside any write transaction,
    and writes in short batches.
    """

    def __init__(self, hub: HubDatabase) -> None:
        """Bind the scanner to an open hub.

        Args:
            hub: The hub database. The scanner only ever touches the model-shelf
                tables in it.
        """
        self._hub = hub

    def scan_all(self) -> list[FolderScanResult]:
        """Scan every registered folder that is catalogued in place.

        Returns:
            One :class:`FolderScanResult` per folder, in id order. ``source``
            folders are included with ``skipped=True`` so a caller reporting
            progress does not silently lose them.
        """
        rows = self._hub.fetchall("SELECT id, path, kind FROM model_folder ORDER BY id")
        return [self.scan_folder(row["id"], row["path"], row["kind"]) for row in rows]

    def scan_folder(
        self,
        folder_id: int,
        path: str,
        kind: str,
        progress: Optional[Callable[[int, int], None]] = None,
    ) -> FolderScanResult:
        """Scan one registered folder and reconcile its rows with what is on disk.

        A scan of a folder of 1,800 adapters is minutes long, and
        ``DELETE /model-folders/{id}`` can land inside it. ``model_file
        .model_folder_id`` is ``NOT NULL REFERENCES`` and the hub runs with
        ``PRAGMA foreign_keys=ON``, so the next batch then fails against a
        parent that is gone. Nothing is lost (SQLite serialises writers, so the
        DELETE always wins outright) and the right answer is a message rather
        than a stack trace, so the deletion is confirmed and reported. An
        ``IntegrityError`` raised while the row is still there is a real defect
        and is re-raised untouched.

        Args:
            folder_id: ``model_folder.id``.
            path: The folder as registered. Owner-chosen and therefore trusted;
                this is a read path only, so nothing here writes into it.
            kind: ``model_folder.kind``. ``source`` folders are skipped.
            progress: Optional ``(processed, total)`` callback, invoked once the
                walk knows how many files there are and again after each one.
                Hashing dominates the runtime, so per-file is fine-grained
                enough and cheap enough to call unconditionally.

        Returns:
            A :class:`FolderScanResult` describing what was found, or one with
            ``skipped=True`` if the folder was forgotten mid-scan.

        Raises:
            sqlite3.IntegrityError: If a write failed for any reason other than
                the folder having been forgotten.
        """
        try:
            return self._scan_folder(folder_id, path, kind, progress)
        except sqlite3.IntegrityError as exc:
            if self._folder_exists(folder_id):
                raise
            logger.info(
                "Model folder %s (id=%s) was forgotten while it was being "
                "scanned; abandoning the scan. Its location rows went with the "
                "folder. (%s)",
                path,
                folder_id,
                exc,
            )
            return FolderScanResult(
                folder_id=folder_id, path=path, state=STATE_MISSING, skipped=True
            )

    def register_file(
        self,
        folder_id: int,
        abs_path: str,
        relpath: str,
        *,
        sha256: Optional[str] = None,
    ) -> Optional[int]:
        """Register one file that has just been put into a registered folder.

        The single-file half of :meth:`scan_folder`, for the file ``POST
        /model-files`` has itself copied in: the row is written by the same
        ``_describe`` → ``_write_batch`` path a walk uses, so an added file and a
        scanned one are one kind of row rather than two dialects of it - same
        header parse, same ``ON CONFLICT(sha256)`` join onto an existing model.

        **It sweeps nothing.** A walk marks every row it did not see ``missing``;
        this looks at one name and touches no other row, which is what makes it
        safe to call on a folder holding 1,800 files nobody just walked.

        Args:
            folder_id: The registered folder the file now sits in.
            abs_path: The file itself, already inside that folder.
            relpath: Its path relative to the folder root - the ``model_file``
                key, so the caller's containment decides it.
            sha256: The file's digest, when the caller already has it because it
                just wrote and verified these bytes. It is used rather than
                recomputed: a walk hashes because it found a file it knows
                nothing about, and re-reading a gigabyte the copy hashed twice a
                moment ago would only add to the wait before the row appears.
                A **checkpoint** therefore keeps this digest instead of the
                deferred NULL a scan leaves it (``MissingCheckpointHashFinder``
                exists so nobody reads 24 GB to hash it; here the bytes went
                through a hash on their way in, so the read is already paid for).

        Returns:
            The ``model.id`` the file landed on, or ``None`` when it could not be
            stat'ed, parsed or hashed. ``_describe`` has logged why; the file is
            left unregistered rather than recorded wrong.
        """
        result = FolderScanResult(
            folder_id=folder_id, path=abs_path, state=STATE_PRESENT
        )
        record = self._describe(abs_path, relpath, {}, result, known_digest=sha256)
        if record is None:
            return None
        self._write_batch(folder_id, [record], _utcnow())
        row = self._hub.fetchone(
            "SELECT model_id FROM model_file WHERE model_folder_id = ? AND relpath = ?",
            (folder_id, relpath),
        )
        return int(row["model_id"]) if row is not None else None

    def find_unregistered(
        self, folders: list[tuple[int, str]], names: set[str]
    ) -> list[tuple[int, str, str]]:
        """Files in *folders* named one of *names* that the shelf has no row for.

        The quick half of picking up a model that landed after the last scan
        (#1985): a walk and a lookup, nothing opened and nothing hashed, so a
        workflow naming a file the shelf does not know can ask for it on every
        look. :meth:`register_file` is the slow half, for what this finds.

        Args:
            folders: ``(model_folder.id, path)`` per folder to look in. The
                caller has already left out the folders that are not scanned.
            names: Filenames to look for, already lower-cased basenames.

        Returns:
            ``(folder_id, abs_path, relpath)`` per file found that has no
            ``present`` row, in folder order.
        """
        found: list[tuple[int, str, str]] = []
        for folder_id, path in folders:
            if not self._is_readable(path):
                continue
            known = self._known_files(folder_id)
            for abs_path, relpath in self._walk(path, set(), set()):
                if os.path.basename(relpath).lower() in names and relpath not in known:
                    found.append((folder_id, abs_path, relpath))
        return found

    def _folder_exists(self, folder_id: int) -> bool:
        return (
            self._hub.fetchone("SELECT 1 FROM model_folder WHERE id = ?", (folder_id,))
            is not None
        )

    def _scan_folder(
        self,
        folder_id: int,
        path: str,
        kind: str,
        progress: Optional[Callable[[int, int], None]] = None,
    ) -> FolderScanResult:
        if kind in TAKEN_FROM_KINDS:
            return FolderScanResult(
                folder_id=folder_id, path=path, state=STATE_PRESENT, skipped=True
            )

        if not self._is_readable(path):
            return self._mark_unreachable(folder_id, path)

        scanned_at = _utcnow()
        known = self._known_files(folder_id)
        result = FolderScanResult(folder_id=folder_id, path=path, state=STATE_PRESENT)
        blocked: set[str] = set()
        skipped_links: set[str] = set()

        # Materialised so the caller can be told how many files there are before
        # the first (potentially multi-GB) hash starts. Listing costs a stat per
        # entry; hashing costs the whole folder, so the walk is the cheap half
        # and a caller with no denominator has nothing to show for the expensive
        # one. Only ``.safetensors`` files are yielded, so the list is small even
        # for a folder of 1,800 adapters.
        files = list(self._walk(path, blocked, skipped_links))
        result.skipped_links = len(skipped_links)
        if not files and not blocked and self._is_empty_dir(path):
            # An unmounted drive often leaves its mount point behind, empty and
            # readable. Sweeping that would mark every model missing and hash
            # it all again when the drive returns, so a folder with nothing at
            # all in it is read as unreachable - unless the directory itself
            # changed after its files were last seen, which is somebody
            # emptying it. A folder whose models were deleted but that still
            # holds anything else is swept as usual.
            if self._lists_files(folder_id) and not self._emptied_since_seen(
                folder_id, path
            ):
                return self._mark_unreachable(folder_id, path, "is empty")
        total = len(files)
        if progress is not None:
            progress(0, total)

        batch: list[_FileRecord] = []
        written: dict[str, int] = {}
        last_write = time.monotonic()
        for processed, (abs_path, relpath) in enumerate(files, start=1):
            # Scans run on their own whenever a folder changes, which is exactly
            # while a download is landing in it, and an adapter hashed half
            # written is a model row under a digest nothing will ever match. A
            # file the folder already lists is left to the fast path, so a
            # file being rewritten in place is not swept to `missing`.
            if relpath not in known and _still_arriving(abs_path):
                result.arriving += 1
                record = None
            else:
                record = self._describe(abs_path, relpath, known, result)
            if record is not None:
                batch.append(record)
            if batch and (
                len(batch) >= _WRITE_BATCH
                or time.monotonic() - last_write >= _WRITE_INTERVAL_S
            ):
                written.update(self._write_batch(folder_id, batch, scanned_at))
                batch = []
                last_write = time.monotonic()
            if progress is not None:
                progress(processed, total)
        if batch:
            written.update(self._write_batch(folder_id, batch, scanned_at))
        result.arrived_model_ids = sorted(
            {model_id for relpath, model_id in written.items() if relpath not in known}
        )

        # Before the missing sweep, never after: a subtree we could not read is
        # not a subtree whose files were deleted.
        result.unreachable = self._mark_unreachable_subtrees(
            folder_id, blocked, scanned_at
        )
        result.missing = self._mark_missing(folder_id, scanned_at)
        self._touch_folder(folder_id, scanned_at)
        logger.info(
            "Model folder %s (id=%s): %d adapters, %d checkpoints, %d missing, "
            "%d unreachable, %d unreadable.",
            path,
            folder_id,
            result.adapters,
            result.checkpoints,
            result.missing,
            result.unreachable,
            result.unreadable,
        )
        return result

    # -- filesystem -------------------------------------------------------

    @staticmethod
    def _is_readable(path: str) -> bool:
        return bool(path) and os.path.isdir(path) and os.access(path, os.R_OK | os.X_OK)

    @staticmethod
    def _is_empty_dir(path: str) -> bool:
        try:
            with os.scandir(path) as entries:
                return next(entries, None) is None
        except OSError as exc:
            logger.info("Cannot list %s to see whether it is empty: %s", path, exc)
            return False

    @staticmethod
    def _walk(root: str, blocked: set[str], skipped_links: set[str]):
        """Yield ``(abs_path, relpath)`` for every model file under *root*.

        Symlinks are not followed (``os.walk`` default), so a folder that links
        back into itself or into another registered folder cannot make the scan
        loop or double-count. A file that is a link is listed, unless its
        target is in a system directory (``_in_system_directory``); that skip
        is logged once per link and target in a process.

        A directory that cannot be listed, and a link skipped for its target,
        is collected into *blocked* rather than discarded. ``os.walk`` swallows
        listing errors by default, which would make an unplugged mount under a
        registered folder indistinguishable from a deletion - the one thing
        this module promises never to do.

        A skipped link also goes into *skipped_links*, for the scan to count.
        """

        def on_error(exc: OSError) -> None:
            failed = exc.filename or root
            logger.warning(
                "Model scan could not list %s: %s. Its files stay unreachable "
                "rather than being reported missing.",
                failed,
                exc,
            )
            blocked.add(os.path.relpath(failed, root))

        for directory, _dirs, files in os.walk(root, onerror=on_error):
            for name in sorted(files):
                if not name.lower().endswith(SHELF_MODEL_SUFFIXES):
                    continue
                abs_path = os.path.join(directory, name)
                target = (
                    os.path.realpath(abs_path) if os.path.islink(abs_path) else None
                )
                if target and _in_system_directory(target):
                    if (abs_path, target) not in _LOGGED_LINK_SKIPS:
                        _LOGGED_LINK_SKIPS.add((abs_path, target))
                        logger.warning(
                            "Model scan of %s skips %s: its target %s is in a "
                            "restricted system directory. It stays unreachable "
                            "rather than being reported missing.",
                            root,
                            abs_path,
                            target,
                        )
                    blocked.add(os.path.relpath(abs_path, root))
                    skipped_links.add(os.path.relpath(abs_path, root))
                    continue
                yield abs_path, os.path.relpath(abs_path, root)

    def _describe(
        self,
        abs_path: str,
        relpath: str,
        known: dict[str, _KnownFile],
        result: FolderScanResult,
        known_digest: Optional[str] = None,
    ) -> Optional[_FileRecord]:
        """Return the row for one file, hashing it only when it has to be.

        ``known_digest`` is the second way of not hashing, beside the
        unchanged-file fast path below: :meth:`register_file`'s caller has just
        written and verified these bytes, so it holds the digest already. A walk
        never has one - it found a file it knows nothing about - and passes
        ``None``.

        A file already recorded at this relpath whose size *and* mtime both still
        match is taken as unchanged and is not re-hashed: re-reading every byte
        of 1,800 adapters on each sweep would make the scan cost the whole
        folder. Size alone is not enough - a same-size in-place edit would leave
        ``model.sha256`` naming bytes that are no longer on disk, in the column
        Civitai lookup and the public ``{sha256}/file`` route both resolve on.

        Only a row that was ``present`` last time is eligible, which is why
        ``_known_files`` filters on that state: a file that went ``missing`` and
        came back is a file we did not watch, so size and mtime prove nothing
        about it (``cp -p`` of different bytes onto the name preserves both).

        The comparison is against *this folder's* row. Trusting another folder's
        row for the same relpath would file one file under another's digest.
        """
        try:
            stat_result = os.stat(abs_path)
        except OSError as exc:
            logger.warning(
                "Model scan could not stat %s: %s. Skipping the file; it will be "
                "reconsidered on the next scan.",
                abs_path,
                exc,
            )
            result.unreadable += 1
            return None
        size = stat_result.st_size
        mtime_ns = stat_result.st_mtime_ns

        previous = known.get(relpath)
        if previous is not None and (previous.file_size, previous.file_mtime) == (
            size,
            mtime_ns,
        ):
            if previous.file_kind == FILE_CHECKPOINT:
                result.checkpoints += 1
            else:
                result.adapters += 1
            record = _FileRecord(
                relpath=relpath,
                size=size,
                mtime_ns=mtime_ns,
                model_id=previous.model_id,
            )
            if previous.has_header_facts:
                return record
            if not _reads_a_header(abs_path):
                # A `.gguf`: its `weights_id` is null by construction, so it is
                # here on every sweep, and only its name can be asked. No read.
                canonical, source = _identify(abs_path)
                return record._replace(
                    base_model_canonical=canonical, base_model_source=source
                )
            # A header read, never a hash: this is how a shelf registered before
            # the header facts existed gets them without re-reading its bytes.
            # An unreadable header keeps the plain touch, and is retried next
            # scan, which costs one small read.
            info = describe_adapter(abs_path)
            if info is None:
                return record
            canonical, source = _identify(abs_path, info)
            return record._replace(
                family=info.family,
                quant=info.quant or quant_from_filename(abs_path),
                weights_id=info.weights_id,
                base_model_canonical=canonical,
                base_model_source=source,
            )

        info = describe_adapter(abs_path) if _reads_a_header(abs_path) else None
        if info is None:
            if _reads_a_header(abs_path):
                logger.warning(
                    "Model scan could not read a safetensors header from %s; "
                    "leaving the file unregistered so it is retried rather than "
                    "recorded wrong.",
                    abs_path,
                )
                result.unreadable += 1
                return None
            return self._describe_from_name(
                abs_path, relpath, size, mtime_ns, result, known_digest
            )

        record = _FileRecord(
            relpath=relpath,
            size=size,
            mtime_ns=mtime_ns,
            file_kind=info.file_kind,
            # Which adapter algorithm, and only that. NULL for anything that is
            # not an adapter, so the column never carries a guess about a file
            # whose kind was never in question.
            kind=info.kind if info.file_kind == FILE_ADAPTER else None,
            display_name=info.display_name,
            filename=os.path.basename(abs_path),
            base_model=info.base_model,
            trigger_words=json.dumps(info.trigger_words)
            if info.trigger_words
            else None,
            training_step=info.training_step,
            param_count=info.param_count,
            family=info.family,
            # The header wins, and the filename fills the gap it leaves. A
            # header answers for nearly every `.safetensors`, so this fallback
            # is for the one whose tensors declare no usable dtype - and the
            # column is stored in whichever source's own spelling, because
            # `canonical_quant` folds the two on the way out and folding on the
            # way in would leave every row written before today unfolded.
            quant=info.quant or quant_from_filename(abs_path),
            weights_id=info.weights_id,
        )
        canonical, source = _identify(abs_path, info)
        record = record._replace(
            base_model_canonical=canonical, base_model_source=source
        )

        # Hash now, or leave it for MissingCheckpointHashFinder.
        #
        # An adapter is always hashed here whatever its size: `CHECK (file_kind
        # <> 'adapter' OR sha256 IS NOT NULL)` is an invariant, so a deferred one
        # could not be registered at all. A checkpoint is always deferred: it may
        # be 24 GB and the shelf must not stall behind it.
        #
        # Every other kind defers on SIZE, which is what the question was always
        # about. `file_kind == 'checkpoint'` was a usable proxy for "large" only
        # while `checkpoint` was the one large kind, and it stopped being one the
        # moment text encoders got a kind of their own. The finder queries on
        # `sha256 IS NULL` rather than on a kind, so it picks these up whatever
        # they are.
        #
        # A digest the caller already has is used either way: that only happens
        # when it just copied these bytes through a hash, so the read the finder
        # exists to defer has already been paid for, and deferring anyway would
        # schedule a second one for nothing.
        if known_digest is not None:
            digest = known_digest
        elif info.file_kind != FILE_ADAPTER and (
            info.file_kind == FILE_CHECKPOINT or size >= _DEFER_HASH_BYTES
        ):
            digest = None
        else:
            try:
                digest = sha256_file(abs_path, size, mtime_ns)
            except OSError as exc:
                logger.warning(
                    "Model scan could not hash %s (%d bytes): %s. Leaving it "
                    "unregistered; a partial hash would be a wrong identity.",
                    abs_path,
                    size,
                    exc,
                )
                result.unreadable += 1
                return None

        if info.file_kind == FILE_CHECKPOINT:
            result.checkpoints += 1
        else:
            result.adapters += 1
        return record if digest is None else record._replace(digest=digest)

    def _describe_from_name(
        self,
        abs_path: str,
        relpath: str,
        size: int,
        mtime_ns: int,
        result: FolderScanResult,
        known_digest: Optional[str] = None,
    ) -> Optional[_FileRecord]:
        """Return the row for a model file whose header this build cannot read.

        A ``.gguf`` or a ``.pth`` today, and any future suffix added to
        ``SHELF_MODEL_SUFFIXES`` without a reader. Everything the header would have answered is left
        NULL - which is the same thing a ``.safetensors`` carrying no metadata
        records, and reads on the shelf as "the file did not say" rather than
        as a value.

        Two things the filename still answers, and they are the two this file
        exists for: the **quant postfix** (``flux1-dev-Q4_K_M.gguf``), which is
        the only source a GGUF has, and the **folder's declared role**, which
        :func:`classify_model_file` already trusts above a parameter count
        precisely because a VAE and a text encoder carry no marker to find. A
        GGUF outside a role folder is ``unknown``, which the shelf shows and
        the owner can correct.

        **Hashing follows the same size rule as everything else** and is not
        relaxed for this branch: `_DEFER_HASH_BYTES` leaves any file of 2 GiB
        or more to ``MissingCheckpointHashFinder``, which is every GGUF
        checkpoint, so turning the suffix on does not put tens of gigabytes of
        reading into the scan itself.

        ``known_digest`` is honoured here for the same reason :meth:`_describe`
        honours it: ``register_file``'s caller has just written and verified
        these bytes, so the read the deferral exists to avoid has already been
        paid for. Dropping it would be worse than a second read - a row written
        with no digest misses ``_upsert_model``'s ``ON CONFLICT(sha256)`` join,
        so one file registered into two folders would be two shelf rows until
        the hash finder got round to merging them.
        """
        file_kind = classify_model_file((), 0, abs_path)
        record = _FileRecord(
            relpath=relpath,
            size=size,
            mtime_ns=mtime_ns,
            file_kind=file_kind,
            # NULL: `kind` is an adapter algorithm read from tensor names, and
            # there are no tensor names here to read it from.
            kind=None,
            filename=os.path.basename(abs_path),
            quant=quant_from_filename(abs_path),
        )
        canonical, source = _identify(abs_path)
        record = record._replace(
            base_model_canonical=canonical, base_model_source=source
        )
        if known_digest is not None:
            digest = known_digest
        elif file_kind == FILE_CHECKPOINT or size >= _DEFER_HASH_BYTES:
            digest = None
        else:
            try:
                digest = sha256_file(abs_path, size, mtime_ns)
            except OSError as exc:
                logger.warning(
                    "Model scan could not hash %s (%d bytes): %s. Leaving it "
                    "unregistered; a partial hash would be a wrong identity.",
                    abs_path,
                    size,
                    exc,
                )
                result.unreadable += 1
                return None
        if file_kind == FILE_CHECKPOINT:
            result.checkpoints += 1
        else:
            result.adapters += 1
        return record if digest is None else record._replace(digest=digest)

    # -- hub reads --------------------------------------------------------

    def _known_files(self, folder_id: int) -> dict[str, _KnownFile]:
        """Return ``{relpath: _KnownFile}`` for this folder.

        ``present`` rows only. These feed ``_describe``'s unchanged-file fast
        path, and a row that was ``missing`` or ``unreachable`` last time is a
        file whose bytes nobody watched, so its recorded size and mtime are not
        evidence that its digest still names what is on disk.
        """
        rows = self._hub.fetchall(
            "SELECT mf.relpath, mf.model_id, mf.file_mtime, m.file_kind, m.file_size, "
            "(m.weights_id IS NOT NULL AND m.base_model_source IS NOT NULL) "
            "AS has_header_facts "
            "FROM model_file mf JOIN model m ON m.id = mf.model_id "
            "WHERE mf.model_folder_id = ? AND mf.state = ?",
            (folder_id, STATE_PRESENT),
        )
        return {
            row["relpath"]: _KnownFile(
                model_id=row["model_id"],
                file_kind=row["file_kind"],
                file_size=row["file_size"],
                file_mtime=row["file_mtime"],
                has_header_facts=bool(row["has_header_facts"]),
            )
            for row in rows
        }

    # -- hub writes -------------------------------------------------------

    def _write_batch(
        self, folder_id: int, batch: list[_FileRecord], scanned_at: str
    ) -> dict[str, int]:
        """Write *batch* in one transaction; return ``{relpath: model.id}``."""
        written: dict[str, int] = {}
        with self._hub.transaction() as conn:
            for record in batch:
                model_id = record.model_id
                if model_id is None:
                    model_id = self._upsert_model(conn, folder_id, record, scanned_at)
                elif record.weights_id is not None:
                    # The fast path's header read. The bytes did not change, so
                    # these can only fill a blank.
                    conn.execute(
                        "UPDATE model SET family = COALESCE(family, ?), "
                        "quant = COALESCE(quant, ?), "
                        "weights_id = COALESCE(weights_id, ?) WHERE id = ?",
                        (record.family, record.quant, record.weights_id, model_id),
                    )
                self._write_identification(conn, model_id, record)
                self._upsert_model_file(conn, folder_id, model_id, record, scanned_at)
                written[record.relpath] = model_id
        return written

    @staticmethod
    def _write_identification(
        conn: sqlite3.Connection, model_id: int, record: _FileRecord
    ) -> None:
        """Store the identified base model, only over a source it outranks.

        Deliberately **not** the ``COALESCE`` the curatable columns use: that
        fills a blank and can never upgrade. One content row can be reached
        with better evidence than it was identified from - the same bytes
        found again under a name that says more, or registered through another
        folder - and that has to be able to replace a guess. An unchanged file
        that already has an answer is not re-read at all (``has_header_facts``),
        so its header's evidence is weighed once, when the row is first
        identified. It must never replace ``user``, which nothing here
        outranks. ``base_model`` itself is
        still written with ``COALESCE`` by the upserts; this is only the pair
        of identification columns. Nothing matched writes nothing, so the row
        stays NULL and is looked at again next scan.
        """
        source = record.base_model_source
        if source is None:
            return
        beaten = [s for s in SOURCE_RANK if rank(s) < rank(source)]
        conn.execute(
            "UPDATE model SET base_model_canonical = ?, base_model_source = ? "
            "WHERE id = ? AND (base_model_source IS NULL OR base_model_source "
            f"IN ({', '.join('?' * len(beaten)) or 'NULL'}))",
            (record.base_model_canonical, source, model_id, *beaten),
        )

    @staticmethod
    def _upsert_model(
        conn: sqlite3.Connection,
        folder_id: int,
        record: _FileRecord,
        scanned_at: str,
    ) -> int:
        """Insert the content row, or refresh it without overwriting curation.

        Every column the user can edit is written with ``COALESCE`` on the
        *stored* value, so a re-scan can fill a blank but can never replace a
        name, a base model or a corrected kind someone typed. ``file_kind`` and
        ``provenance`` are not in the update at all: the row is identified by its
        content, so the parser can only ever repeat the classification the owner
        just overruled. ``file_size`` is a fact about the file and is refreshed.

        Returns:
            ``model.id`` for this file.
        """
        if record.digest is None:
            return ModelFolderScanner._upsert_unhashed(
                conn, folder_id, record, scanned_at
            )
        conn.execute(
            "INSERT INTO model (file_kind, kind, sha256, display_name, filename, "
            "base_model, trigger_words, provenance, training_step, param_count, "
            "file_size, created_at, family, quant, weights_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(sha256) DO UPDATE SET "
            "kind = COALESCE(model.kind, excluded.kind), "
            "display_name = COALESCE(model.display_name, excluded.display_name), "
            "filename = COALESCE(model.filename, excluded.filename), "
            "base_model = COALESCE(model.base_model, excluded.base_model), "
            "trigger_words = COALESCE(model.trigger_words, excluded.trigger_words), "
            "training_step = COALESCE(model.training_step, excluded.training_step), "
            "param_count = COALESCE(model.param_count, excluded.param_count), "
            "family = COALESCE(excluded.family, model.family), "
            "quant = COALESCE(excluded.quant, model.quant), "
            "weights_id = COALESCE(excluded.weights_id, model.weights_id), "
            "file_size = excluded.file_size",
            (
                record.file_kind,
                record.kind,
                record.digest,
                record.display_name,
                record.filename,
                record.base_model,
                record.trigger_words,
                PROVENANCE_EXTERNAL,
                record.training_step,
                record.param_count,
                record.size,
                scanned_at,
                record.family,
                record.quant,
                record.weights_id,
            ),
        )
        return int(
            conn.execute(
                "SELECT id FROM model WHERE sha256 = ?", (record.digest,)
            ).fetchone()[0]
        )

    @staticmethod
    def _upsert_unhashed(
        conn: sqlite3.Connection,
        folder_id: int,
        record: _FileRecord,
        scanned_at: str,
    ) -> int:
        """Register a checkpoint in place, with no hash.

        Identified by the location it was found at, because that is all it has
        until something has read all 24 GB of it.

        Reaching here with a row already at this path means the size or the
        mtime moved, so the bytes changed. That is a fact about **this path**,
        and a ``model`` row is per *content*: one row legitimately holds many
        ``model_file`` rows, which is what the same file in two registered
        folders is, and what the duplicate an interrupted move leaves behind.
        Changed bytes are therefore a new identity and get their own row, unless
        the stored row is this path's alone *and* still describes the same kind
        of file. That case is the same shelf entry carrying a stale hash, so it
        is refreshed in place and the name and the triggers on it survive.

        Forking rather than mutating is what keeps the other locations honest.
        Clearing ``sha256`` by id strips the digest from copies nobody touched,
        in the column Civitai lookup and the public ``{sha256}/file`` route both
        resolve on. It is also the only thing the schema permits when the stored
        row is an ``adapter``: ``CHECK (file_kind <> 'adapter' OR sha256 IS NOT
        NULL)`` rejects the clear outright, which rolled back the entire write
        batch and aborted the scan before its sweeps ever ran.
        """
        existing = conn.execute(
            "SELECT mf.model_id AS model_id, m.file_kind AS file_kind, "
            "(SELECT COUNT(*) FROM model_file WHERE model_id = mf.model_id) "
            "AS locations "
            "FROM model_file mf JOIN model m ON m.id = mf.model_id "
            "WHERE mf.model_folder_id = ? AND mf.relpath = ?",
            (folder_id, record.relpath),
        ).fetchone()
        reusable = (
            existing is not None
            and int(existing["locations"]) == 1
            and existing["file_kind"] == record.file_kind
        )
        if not reusable:
            if existing is not None:
                logger.info(
                    "Model folder %s: the bytes at %s changed, and model %s "
                    "(file_kind=%s, %s location(s)) no longer describes them. "
                    "Registering a new %s row rather than editing a row the "
                    "other locations share.",
                    folder_id,
                    record.relpath,
                    existing["model_id"],
                    existing["file_kind"],
                    existing["locations"],
                    record.file_kind,
                )
            return int(
                conn.execute(
                    "INSERT INTO model (file_kind, kind, display_name, filename, "
                    "base_model, trigger_words, provenance, training_step, "
                    "param_count, file_size, created_at, family, quant, "
                    "weights_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        record.file_kind,
                        record.kind,
                        record.display_name,
                        record.filename,
                        record.base_model,
                        record.trigger_words,
                        PROVENANCE_EXTERNAL,
                        record.training_step,
                        record.param_count,
                        record.size,
                        scanned_at,
                        record.family,
                        record.quant,
                        record.weights_id,
                    ),
                ).lastrowid
            )

        model_id = int(existing["model_id"])
        conn.execute(
            "UPDATE model SET sha256 = NULL, hashed_at = NULL, file_size = ?, "
            "family = ?, quant = ?, weights_id = ?, "
            "filename = COALESCE(filename, ?), "
            "display_name = COALESCE(display_name, ?), "
            "base_model = COALESCE(base_model, ?), "
            "param_count = COALESCE(param_count, ?) WHERE id = ?",
            (
                record.size,
                record.family,
                record.quant,
                record.weights_id,
                record.filename,
                record.display_name,
                record.base_model,
                record.param_count,
                model_id,
            ),
        )
        return model_id

    @staticmethod
    def _upsert_model_file(
        conn: sqlite3.Connection,
        folder_id: int,
        model_id: int,
        record: _FileRecord,
        scanned_at: str,
    ) -> None:
        conn.execute(
            "INSERT INTO model_file (model_id, model_folder_id, relpath, state, "
            "seen_at, file_mtime) VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(model_folder_id, relpath) DO UPDATE SET "
            "model_id = excluded.model_id, state = excluded.state, "
            "seen_at = excluded.seen_at, file_mtime = excluded.file_mtime",
            (
                model_id,
                folder_id,
                record.relpath,
                STATE_PRESENT,
                scanned_at,
                record.mtime_ns,
            ),
        )

    def _mark_unreachable_subtrees(
        self, folder_id: int, blocked: set[str], scanned_at: str
    ) -> int:
        """Flip every row under a directory this scan could not list, or at a
        link it skipped.

        Stamped with this scan's ``seen_at`` as well, so the missing sweep that
        runs next skips them: they were accounted for, just not read.
        """
        if not blocked:
            return 0
        touched = 0
        with self._hub.transaction() as conn:
            for relative_dir in sorted(blocked):
                if relative_dir in (".", ""):
                    # The root itself became unlistable mid-scan. Nothing under
                    # it was seen, so the whole folder is what we could not read.
                    cursor = conn.execute(
                        "UPDATE model_file SET state = ?, seen_at = ? "
                        "WHERE model_folder_id = ? AND state != ?",
                        (STATE_UNREACHABLE, scanned_at, folder_id, STATE_REMOVED),
                    )
                else:
                    # Compared exactly, not with LIKE: LIKE folds ASCII case,
                    # so blocking ``Flux`` would mark a readable ``flux``
                    # beside it.
                    prefix = relative_dir + os.sep
                    cursor = conn.execute(
                        "UPDATE model_file SET state = ?, seen_at = ? "
                        "WHERE model_folder_id = ? AND (relpath = ? "
                        "OR substr(relpath, 1, ?) = ?) AND state != ?",
                        (
                            STATE_UNREACHABLE,
                            scanned_at,
                            folder_id,
                            relative_dir,
                            len(prefix),
                            prefix,
                            STATE_REMOVED,
                        ),
                    )
                touched += int(cursor.rowcount or 0)
        return touched

    def _mark_missing(self, folder_id: int, scanned_at: str) -> int:
        """Flip every row this scan did not touch to ``missing``.

        Compared on ``seen_at`` rather than by listing the relpaths that were
        found: a folder of 1,800 adapters would blow past SQLite's bound-variable
        limit, and every present row was just stamped with this scan's timestamp.

        Strictly **older than** this scan's stamp, not merely different from it.
        With ``!=`` two scans running at once each sweep away the rows the other
        just stamped, and a shelf whose files are all on disk reads as entirely
        missing - measured at 4 of 5 unsynchronised runs flipping every file.
        ``<`` makes a concurrent scan's newer stamp survive, which is correct in
        both directions and across processes: a row is only demoted by the scan
        that walked the folder and did not find it. The residual case, a file
        created after a scan walked past it, is a file that scan genuinely never
        saw, and the next scan restores it.
        """
        with self._hub.transaction() as conn:
            cursor = conn.execute(
                "UPDATE model_file SET state = ? WHERE model_folder_id = ? "
                "AND (seen_at IS NULL OR seen_at < ?) AND state NOT IN (?, ?)",
                (STATE_MISSING, folder_id, scanned_at, STATE_MISSING, STATE_REMOVED),
            )
            return int(cursor.rowcount or 0)

    def _lists_files(self, folder_id: int) -> bool:
        """Whether the folder has a row a missing sweep would demote."""
        return (
            self._hub.fetchone(
                "SELECT 1 FROM model_file WHERE model_folder_id = ? "
                "AND state NOT IN (?, ?) LIMIT 1",
                (folder_id, STATE_MISSING, STATE_REMOVED),
            )
            is not None
        )

    def _emptied_since_seen(self, folder_id: int, path: str) -> bool:
        """Whether an empty *path* was emptied after its files were last seen.

        Removing the last entry stamps the directory's mtime, and that happens
        after the last scan that saw a file there. A mount point left behind by
        an unmounted drive was made before the drive was ever mounted over it,
        so its mtime is older than every ``seen_at``.
        """
        # ponytail: a mount point re-created on every boot (tmpfs /media) reads
        # as emptied and is swept to missing; record st_dev per folder if that
        # ever bites.
        row = self._hub.fetchone(
            "SELECT MAX(seen_at) AS seen FROM model_file "
            "WHERE model_folder_id = ? AND state NOT IN (?, ?)",
            (folder_id, STATE_MISSING, STATE_REMOVED),
        )
        seen = row["seen"] if row is not None else None
        if not seen:
            return False
        try:
            changed = datetime.fromtimestamp(os.stat(path).st_mtime, timezone.utc)
            return changed > datetime.fromisoformat(seen)
        except (OSError, ValueError) as exc:
            logger.warning(
                "Cannot tell whether model folder %s (id=%s) was emptied "
                "(last seen %r): %s; reading it as unreachable.",
                path,
                folder_id,
                seen,
                exc,
            )
            return False

    def _mark_unreachable(
        self, folder_id: int, path: str, reason: str = "is not a readable directory"
    ) -> FolderScanResult:
        """Record that the folder could not be read, and change nothing else.

        Not ``missing``: an unplugged drive says nothing about whether its files
        still exist, and declaring them gone would make the shelf lie about
        content the user still has.
        """
        logger.warning(
            "Model folder %s (id=%s) %s; marking its files unreachable rather "
            "than missing.",
            path,
            folder_id,
            reason,
        )
        scanned_at = _utcnow()
        with self._hub.transaction() as conn:
            cursor = conn.execute(
                "UPDATE model_file SET state = ? WHERE model_folder_id = ? "
                "AND state NOT IN (?, ?)",
                (STATE_UNREACHABLE, folder_id, STATE_UNREACHABLE, STATE_REMOVED),
            )
        self._touch_folder(folder_id, scanned_at)
        return FolderScanResult(
            folder_id=folder_id,
            path=path,
            state=STATE_UNREACHABLE,
            unreachable=int(cursor.rowcount or 0),
        )

    def _touch_folder(self, folder_id: int, scanned_at: str) -> None:
        with self._hub.transaction() as conn:
            conn.execute(
                "UPDATE model_folder SET last_checked = ? WHERE id = ?",
                (scanned_at, folder_id),
            )
