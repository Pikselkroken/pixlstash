"""Whole-file zstd compression for vault snapshot archives.

Snapshots are full SQLite copies of the vault DB. To keep the expensive,
GPU-regenerated blobs (CLIP image/text embeddings, InsightFace face
features) inside the snapshot *without* the on-disk cost, the ``.sqlite``
file is compressed with zstd at rest and decompressed to a temp file only
when it is actually read (restore / preview).

SQLite cannot query a compressed file in place - its pager needs random,
seekable page access - so a snapshot is treated as an archive: compress on
creation, decompress to a scratch ``.sqlite`` before any DB work. This module
is the single place that knows the on-disk format.

Streaming (chunked) compress/decompress is used so a multi-GB snapshot never
has to be held in memory.
"""

import os
import re
import shutil
import time

import zstandard

from pixlstash.pixl_logging import get_logger
from pixlstash.utils.path_utils import resolve_path_within

logger = get_logger(__name__)

# On-disk suffixes. New snapshots are written compressed; legacy snapshots
# created before compression remain plain ``.sqlite`` and are detected by the
# absence of the ``.zst`` suffix so they still restore.
COMPRESSED_SUFFIX = ".sqlite.zst"
LEGACY_SUFFIX = ".sqlite"

# Compression level. Level 3 is zstd's default: it gave a ~3x ratio on real
# embedding-heavy snapshots at ~0.03s for a 14 MB file (≈8x faster than gzip
# for an essentially identical ratio). Higher levels buy little here because
# float32 embeddings are close to incompressible - the win is structural.
_COMPRESSION_LEVEL = 3

# Chunk size for streaming copy_stream (1 MiB).
_CHUNK_SIZE = 1 << 20

# https://www.sqlite.org/fileformat.html#the_database_header
_SQLITE_MAGIC = b"SQLite format 3\x00"
_SQLITE_HEADER_SIZE = 100


# Scratch subdirectory (under the vault's snapshots dir) for the full,
# uncompressed DB written during snapshot creation and decompressed during
# restore/preview.
_SCRATCH_DIRNAME = ".tmp"

# What each writer names its directory under the scratch dir: a snapshot's
# capture, and the upgraded copy a restore or preview reads.
SNAPSHOT_SCRATCH_PREFIX = "pixlstash_snapshot_"
RESTORE_SCRATCH_PREFIX = "pixlstash_restore_"

# The names tempfile.mkdtemp gives with one of those prefixes and no suffix:
# the prefix, then eight characters from its alphabet. A folder that only
# shares a prefix is not one of them.
_SCRATCH_NAME = re.compile(
    f"(?:{re.escape(SNAPSHOT_SCRATCH_PREFIX)}|{re.escape(RESTORE_SCRATCH_PREFIX)})"
    "[a-z0-9_]{8}"
)

# Longer than any capture or restore can leave its directory unwritten. A
# restore reads its copy without writing the directory for as long as its work
# takes, and nothing bounds that: a batch restore takes any number of items.
SNAPSHOT_SCRATCH_MAX_AGE_SECONDS = 7 * 24 * 60 * 60


class SnapshotIncompleteError(RuntimeError):
    """A snapshot file that is damaged or ends before the snapshot does."""

    def __init__(self) -> None:
        super().__init__(
            "This snapshot cannot be used: its file is damaged or cut short."
        )


def snapshot_scratch_dir(vault_root: str) -> str:
    """Return (creating if needed) the on-vault scratch dir for snapshot work.

    The scratch ``.sqlite`` is the **full** vault DB - now that embeddings are
    retained it can be hundreds of MB to several GB. Keeping it on the vault
    filesystem rather than the system ``/tmp`` avoids ENOSPC / RAM blow-ups when
    ``/tmp`` is a small tmpfs or root partition, which is exactly the failure
    mode on the large, embedding-heavy vaults this feature targets. The
    snapshots dir is already excluded from the orphan-file scanner, so the
    scratch dir under it is ignored too.

    Args:
        vault_root: The vault image root.

    Returns:
        Absolute path to ``<vault_root>/snapshots/.tmp``.
    """
    path = os.path.join(vault_root, "snapshots", _SCRATCH_DIRNAME)
    os.makedirs(path, exist_ok=True)
    return path


def sweep_snapshot_scratch(vault_root: str) -> None:
    """Remove scratch directories that a capture or restore never removed.

    Only directories named by one of the writers and untouched for
    :data:`SNAPSHOT_SCRATCH_MAX_AGE_SECONDS` go: nothing stops a second process
    from working on the same library, so a newer one may still be in use. The
    scratch dir is not created here, since the library's drive may be absent,
    and one whose real path is outside the library is not swept.

    Args:
        vault_root: The vault image root.
    """
    root = os.path.join(vault_root, "snapshots", _SCRATCH_DIRNAME)
    try:
        resolve_path_within(vault_root, "snapshots", _SCRATCH_DIRNAME)
    except ValueError:
        logger.warning(
            "Not sweeping snapshot scratch %s: its real path is outside the library",
            root,
        )
        return
    try:
        entries = list(os.scandir(root))
    except FileNotFoundError:
        return
    except OSError as exc:
        logger.warning("Could not list snapshot scratch in %s: %s", root, exc)
        return
    cutoff = time.time() - SNAPSHOT_SCRATCH_MAX_AGE_SECONDS
    for entry in entries:
        if not _SCRATCH_NAME.fullmatch(entry.name):
            continue
        try:
            # is_dir stats the entry when the listing gave no type, and that
            # stat can fail like any other.
            if not entry.is_dir(follow_symlinks=False):
                continue
            if entry.stat().st_mtime >= cutoff:
                continue
            shutil.rmtree(entry.path)
        except OSError as exc:
            logger.warning("Could not remove snapshot scratch %s: %s", entry.path, exc)
            continue
        logger.info("Removed snapshot scratch %s left by an earlier run", entry.path)


def is_compressed(path: str) -> bool:
    """Return True if *path* names a zstd-compressed snapshot archive.

    Args:
        path: Snapshot file path (absolute or relative).

    Returns:
        True when the path ends with ``.sqlite.zst``.
    """
    return path.endswith(".zst")


def compress_snapshot(src_sqlite_path: str, dst_zst_path: str) -> int:
    """Compress a plain SQLite file to a zstd archive.

    Streams the source through zstd so the whole DB is never buffered in
    memory.

    Args:
        src_sqlite_path: Path to the source ``.sqlite`` file.
        dst_zst_path: Destination path for the ``.sqlite.zst`` archive.

    Returns:
        Size of the written archive in bytes.

    Raises:
        OSError: If the source cannot be read or the destination written.
        zstandard.ZstdError: If compression fails.
    """
    cctx = zstandard.ZstdCompressor(level=_COMPRESSION_LEVEL, write_checksum=True)
    with open(src_sqlite_path, "rb") as src, open(dst_zst_path, "wb") as dst:
        cctx.copy_stream(src, dst, read_size=_CHUNK_SIZE, write_size=_CHUNK_SIZE)
        dst.flush()
        os.fsync(dst.fileno())
    size = os.path.getsize(dst_zst_path)
    logger.info(
        "snapshot_compression: compressed %s (%d bytes) → %s (%d bytes)",
        src_sqlite_path,
        os.path.getsize(src_sqlite_path),
        dst_zst_path,
        size,
    )
    return size


def decompress_snapshot(src_zst_path: str, dst_sqlite_path: str) -> None:
    """Decompress a zstd snapshot archive to a plain SQLite file.

    Streams so a multi-GB snapshot is never fully buffered.

    Args:
        src_zst_path: Path to the ``.sqlite.zst`` archive.
        dst_sqlite_path: Destination path for the decompressed ``.sqlite``.

    Raises:
        OSError: If the source cannot be read or the destination written.
        zstandard.ZstdError: If the archive is corrupt.
    """
    dctx = zstandard.ZstdDecompressor()
    with open(src_zst_path, "rb") as src, open(dst_sqlite_path, "wb") as dst:
        dctx.copy_stream(src, dst, read_size=_CHUNK_SIZE, write_size=_CHUNK_SIZE)
    logger.debug(
        "snapshot_compression: decompressed %s → %s (%d bytes)",
        src_zst_path,
        dst_sqlite_path,
        os.path.getsize(dst_sqlite_path),
    )


def _check_is_whole(path: str) -> None:
    """Raise :class:`SnapshotIncompleteError` if the SQLite file at *path* is
    shorter than its own header says.

    Unpacking an archive that lost its end gives what is left of it, without an
    error, and SQLite opens an empty file as an empty database. A file that is
    not SQLite is left for it to refuse.
    """
    with open(path, "rb") as handle:
        header = handle.read(_SQLITE_HEADER_SIZE)
    if len(header) == _SQLITE_HEADER_SIZE:
        if not header.startswith(_SQLITE_MAGIC):
            return
        if header[24:28] != header[92:96]:
            # Written by a SQLite that does not keep the page count up to date.
            return
        page_size = int.from_bytes(header[16:18], "big")
        if page_size == 1:
            page_size = 65536
        pages = int.from_bytes(header[28:32], "big")
        if os.path.getsize(path) >= page_size * pages:
            return
    raise SnapshotIncompleteError()


def materialize_snapshot(src_path: str, dst_sqlite_path: str) -> None:
    """Produce a usable plain ``.sqlite`` at *dst_sqlite_path* from *src_path*.

    Decompresses when *src_path* is a zstd archive; otherwise copies the
    legacy plain ``.sqlite`` byte-for-byte. Either way the caller is left with
    an independent, writable SQLite file it can alembic-upgrade and read.

    Args:
        src_path: On-disk snapshot path (``.sqlite`` or ``.sqlite.zst``).
        dst_sqlite_path: Destination for the plain ``.sqlite`` copy.

    Raises:
        SnapshotIncompleteError: If the file is empty, damaged or cut short.
        OSError: On read/write failure.
    """
    if is_compressed(src_path):
        try:
            decompress_snapshot(src_path, dst_sqlite_path)
        except zstandard.ZstdError as exc:
            raise SnapshotIncompleteError() from exc
    else:
        shutil.copy2(src_path, dst_sqlite_path)
    _check_is_whole(dst_sqlite_path)
