"""Which pictures native code was reading when PixlStash crashed.

A crash inside native code ends the process before Python can note the picture
that caused it, so the same file would end PixlStash at every start. Each read
therefore keeps a small file, a marker, below the library folder while it runs,
and Python's ``faulthandler`` writes the crash log beside the server's settings.
The pictures in the markers a crash leaves are suspects, and each is read alone.
One that crashes PixlStash again is held: not read until its file changes or a
library that reads it is updated.

A forced quit writes nothing to the crash log, so it counts for nothing. Neither
do a Rust abort on Windows and, on Linux, a stack overflow outside the main
thread: a picture that causes one can still end PixlStash at every start.

A crash elsewhere in PixlStash is blamed on the pictures being read, so two of
them hold a healthy picture if it was read alone at the second. Two processes on
one library remove each other's markers, which misses a crash but holds nothing.
"""

import faulthandler
import json
import os
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from uuid import uuid4

import cv2
import PIL

from pixlstash.native import libpixlstash
from pixlstash.pixl_logging import get_logger
from pixlstash.utils.atomic_write import write_json_atomic

logger = get_logger(__name__)

# Below the library folder, in the one PixlStash already keeps for itself.
CRASH_MARKER_DIR = os.path.join("tmp", "crash_markers")

try:
    _heif_version = version("pillow-heif")
except PackageNotFoundError:
    # Only the server imports it. A command that opens a library works without.
    _heif_version = "not installed"

# Part of a file's signature: another version may read what this one cannot.
_READERS = (
    f"libpixlstash {libpixlstash.__version__}, OpenCV {cv2.__version__}, "
    f"Pillow {PIL.__version__}, pillow-heif {_heif_version}"
)

# Begins the part of the crash log that one run of the server writes.
_STARTED = "PixlStash started "

# faulthandler keeps only its descriptor, so it must stay open.
_crash_log = None


def start_crash_log(folder: str) -> None:
    """Have a crash of this process written to ``crash.log`` in *folder*.

    For the server to call once, when it starts. Without it there is no evidence
    of a crash, so no markers are kept.
    """
    global _crash_log
    if faulthandler.is_enabled():
        logger.info("Python's faulthandler is on already, so no crash log is kept.")
        return
    try:
        log = open(os.path.abspath(Path(folder, "crash.log")), "ab", buffering=0)
        if log.tell() > 1024 * 1024:
            log.truncate(0)
        now = datetime.now(timezone.utc)
        log.write(f"{_STARTED}{now:%Y-%m-%d %H:%M:%S} UTC\n".encode())
    except OSError as exc:
        logger.warning("No crash log is kept: %s", exc)
        return
    faulthandler.enable(log)
    _crash_log = log


class CrashMarkers:
    """The markers of one library, and the pictures they put under suspicion.

    Files are known by their path as the library stores it, not by picture id:
    restoring a snapshot can give the ids to other pictures.
    """

    def __init__(self, image_root: str, reads) -> None:
        """*reads* is a readers/writer lock. A suspect takes the write side, so
        no other read can be the one that crashes meanwhile."""
        self._image_root = image_root
        self._folder = Path(image_root, CRASH_MARKER_DIR)
        self._saved = self._folder / "suspects.json"
        self._reads = reads
        self._lock = threading.Lock()
        # file_path -> {"file": signature, "held": bool}. Read at first use, so
        # a command that opens the library but reads no picture changes nothing.
        self._suspects: dict[str, dict] | None = None
        self._failure_logged = False

    def is_held(self, file_path: str) -> bool:
        """Whether *file_path* is not to be read again until something changes."""
        return bool((self._entry(file_path) or {}).get("held"))

    def is_suspect(self, file_path: str) -> bool:
        """Whether *file_path* was being read when PixlStash crashed, so must be
        read alone."""
        return self._entry(file_path) is not None

    @contextmanager
    def reading(self, file_paths: list[str], cancel):
        """Keep a marker for *file_paths* while the body reads them.

        A suspect must be the only one. The body clears it by ending, unless
        *cancel*, the read's ``Cancel``, is set: it may not have been read.
        """
        alone = len(file_paths) == 1 and self.is_suspect(file_paths[0])
        with self._reads.write() if alone else self._reads.read():
            marker = self._write_marker(file_paths, alone)
            try:
                yield
            finally:
                if marker is not None:
                    with self._failure_is_logged():
                        marker.unlink(missing_ok=True)
                if alone and not cancel.is_set():
                    with self._lock, self._failure_is_logged():
                        self._suspects.pop(file_paths[0], None)
                        write_json_atomic(str(self._saved), self._suspects)

    def _entry(self, file_path: str) -> dict | None:
        with self._lock:
            if self._suspects is None:
                self._suspects = self._read_left_over()
            entry = self._suspects.get(file_path)
        if entry is None or entry["file"] != self._signature(file_path):
            return None
        return entry

    def _signature(self, file_path: str) -> list | None:
        try:
            found = os.stat(os.path.join(self._image_root, file_path))
        except OSError:  # The read itself reports it.
            return None
        return [found.st_size, found.st_mtime_ns, _READERS]

    @contextmanager
    def _failure_is_logged(self):
        """Log the first failure to write or remove a file, and carry on."""
        try:
            yield
        except OSError as exc:
            if not self._failure_logged:
                self._failure_logged = True
                logger.warning(
                    "Could not keep track of which pictures are being read: %s. "
                    "They are still read, but one that crashes PixlStash can do "
                    "so again at every start.",
                    exc,
                )

    def _write_marker(self, file_paths: list[str], alone: bool) -> Path | None:
        if _crash_log is None:
            return None
        path = self._folder / f"{uuid4().hex}.json"
        with self._failure_is_logged():
            self._folder.mkdir(parents=True, exist_ok=True)
            marker = {
                "log": _crash_log.name,
                # Only what this process writes after this tells of a crash. On
                # Windows an error that a library handles is logged too.
                "log_size": os.fstat(_crash_log.fileno()).st_size,
                # What the files are after a crash.
                "suspects": {
                    name: {"file": self._signature(name), "held": alone}
                    for name in file_paths
                },
            }
            path.write_text(json.dumps(marker), encoding="utf-8")
            return path
        return None

    def _read_left_over(self) -> dict[str, dict]:
        """The suspects so far and those of a crash, whose files are removed."""
        suspects: dict[str, dict] = {}
        crashed: dict[str, dict] = {}
        for path in self._folder.glob("*.json"):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                files = data if path == self._saved else data["suspects"]
                files = {
                    name: {"file": entry["file"], "held": entry["held"]}
                    for name, entry in files.items()
                }
                if path == self._saved:
                    suspects = files
                    continue
                # Path refuses a number, which open takes for a file already open.
                with open(Path(data["log"]), "rb") as handle:
                    handle.seek(data["log_size"])
                    crash = handle.read().decode(errors="replace").split(_STARTED)[0]
            except (OSError, ValueError, TypeError, LookupError, AttributeError) as exc:
                # A file cut short or of another shape, which another version may
                # have written, tells of no crash. Nor does one whose log is gone.
                logger.debug("Could not read %s, so it is ignored: %s", path, exc)
                continue
            if crash:
                logger.warning(
                    "PixlStash crashed while it was reading %s. Each is read alone "
                    "now, and one that was read alone already is left out. The "
                    "crash log %s:\n%s",
                    ", ".join(files),
                    data["log"],
                    crash,
                )
                crashed.update(files)
        if crashed:
            suspects.update(crashed)
            with self._failure_is_logged():
                write_json_atomic(str(self._saved), suspects)
        for path in list(self._folder.glob("*")):
            if path != self._saved:
                with self._failure_is_logged():
                    path.unlink(missing_ok=True)
        return suspects
