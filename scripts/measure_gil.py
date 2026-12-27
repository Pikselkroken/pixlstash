"""Measure who holds the GIL, and who waits for it, while the server works.

Step A0 of ``docs/libpixlstash-plan.md``: the numbers before any step A code,
and again after each step. Run from the repository root, with ``py-spy``
installed in the same environment::

    python scripts/measure_gil.py --pictures 2000 --out gil-report

The server runs in this process, on a new library in a temporary folder. The
owner's own library is never opened. Telemetry is off for the run. Models are
read from, or downloaded to, the machine's usual model folder, as the app does.

The run has two phases:

1. **import**: the pictures are uploaded while the planner is held, as the
   app holds it during an import. This is the import alone.
2. **backlog**: the planner is let go and works through the new pictures.
   A probe asks for a grid page, a search and a picture's details every two
   seconds, so the routes are timed during the backlog. The phase ends when
   no task can run and none has finished for ``--idle-seconds`` (at least 15),
   or after ``--backlog-seconds``.

For each phase the report gives:

- the share of wall time some thread held the GIL, split by what the thread
  was doing (``py-spy record --gil``);
- how late a thread that sleeps 5 ms wakes, at the 50th, 95th and 99th
  percentile and at most;
- what held the GIL each time the waiting thread was more than 100 ms late.
  A watchdog in its own interpreter (``gil_watchdog.py``) sees the waiter's
  heartbeat go stale and runs ``py-spy dump`` while the stall lasts;
- how long Python's garbage collector ran, by generation, from
  ``gc.callbacks``. It holds the GIL while it runs;
- how long each write waited on the writer thread's queue, and ran there,
  with the sources that ran longest;
- for the backlog, the routes' answer times (a manual snapshot is taken
  once a minute and timed with them), the planner's
  ``[PIPELINE_PASS]`` lines (pictures per second per finder), and the image
  embedding and tag tasks' timing lines, summed into prepare, model and
  write time.

At the end it applies the plan's rule for step C: step C goes ahead only if
its bucket (the planner, the finders and their writes) holds the GIL for
more than 25 % of the backlog's wall time, or the waiting thread is late by
more than 20 ms at the 95th percentile and that bucket is the largest
holder. That share can be too low: it leaves out the samples py-spy could not
read, and the wall time includes the wait at the end. The verdict is "too close
to call" if only the highest share it can be meets the rule.

It writes ``report.md`` and ``report.json`` to ``--out``, with py-spy's raw
samples and the server's log beside them. Pictures are made up (gradients,
shapes and noise) unless ``--pictures-from`` names a folder of real ones.
Made-up pictures have no faces, so face work is lighter than in a real
library.

py-spy reads this process's memory. On Linux the script allows that with
``prctl(PR_SET_PTRACER)`` for the length of the run, so no ``sudo`` is
needed. On macOS py-spy needs ``sudo``.
"""

import argparse
import ctypes
import gc
import json
import logging
import mmap
import os
import random
import re
import shutil
import signal
import statistics
import struct
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

import pixlstash
import pixlstash.telemetry.sender as telemetry_sender
from pixlstash.database import VaultDatabase, _task_source
from pixlstash.server import Server

API = "/api/v1"
PACKAGE = str(Path(pixlstash.__file__).resolve().parent)
HOLD_OWNER = "measure_gil"
UPLOAD_BATCH = 25
PROBE_INTERVAL_S = 2.0
SNAPSHOT_INTERVAL_S = 60.0
SAMPLE_RATE_HZ = 100
WAIT_SLEEP_S = 0.005
STALL_S = 0.1
EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp")
WATCHDOG = Path(__file__).resolve().with_name("gil_watchdog.py")
HEARTBEAT = struct.Struct("d")
# One frame of ``py-spy record --format raw``: ``function (file:line)``.
FRAME = re.compile(r"^(?P<function>.*) \((?P<file>.*):(?P<line>\d+)\)$")
# The samples ``py-spy record`` could not read, from the last line it prints.
UNREAD = re.compile(r"Samples: \d+ Errors: (\d+)")
# Linux prctl: let any process of this user read this one (Yama ptrace_scope).
PR_SET_PTRACER = 0x59616D61
PR_SET_PTRACER_ANY = ctypes.c_ulong(-1).value

# The plan's rule for step C, fixed before the first measurement.
RULE_SHARE = 0.25
RULE_LATE_P95_S = 0.020

# What a thread was doing, from the outermost frame that names it.
THREAD_ROOTS = (
    ("writer", "/pixlstash/database.py", "_task_worker_loop"),
    ("planner", "/pixlstash/work_planner.py", None),
    ("tasks", "/pixlstash/task_runner.py", None),
    ("tasks", "/pixlstash/tasks/", None),
    ("measurement", "measure_gil.py", None),
    ("routes", "/pixlstash/routes/", None),
    ("routes", "/starlette/", None),
    ("routes", "/fastapi/", None),
    ("routes", "/anyio/", None),
)
FINDER_FILES = re.compile(r"/pixlstash/(work_planner\.py|tasks/\w*_finder\.py)")
PLUGIN_FILES = ("/pixlstash/tagger_plugins/", "/pixlstash/image_plugins/")
STEP_C_BUCKETS = ("planner", "writer: planner and finders")
# Log lines kept for the report, and the loggers raised to DEBUG to get them.
TIMING_PREFIXES = {
    "pipeline_passes": "[PIPELINE_PASS] finder=",
    "embed_timing": "[EMBED_TIMING] ",
    "tag_preload": "[TAG_PRELOAD] task_id=",
}
TIMING_LOGGERS = ("pixlstash.tasks.image_embedding_task", "pixlstash.tasks.tag_task")
KEY_VALUE = re.compile(r"(\w+)=(-?\d+(?:\.\d+)?)\b")

logger = logging.getLogger("measure_gil")


def main() -> None:
    args = _arguments()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    py_spy = shutil.which("py-spy") or str(Path(sys.executable).with_name("py-spy"))
    if not args.no_py_spy and not Path(py_spy).exists():
        raise SystemExit("py-spy is not installed here: pip install py-spy")

    log_handler = logging.FileHandler(out / "server.log", encoding="utf-8")
    log_handler.setFormatter(
        logging.Formatter("%(asctime)s %(threadName)s %(name)s %(message)s")
    )
    timings = _TimingLines()
    root = logging.getLogger()
    root.addHandler(log_handler)
    root.addHandler(timings)
    root.setLevel(logging.INFO)

    # No ping leaves a measurement run, whatever the library says.
    telemetry_sender.suppressed_reason = lambda: "measure_gil"

    with tempfile.TemporaryDirectory(prefix="measure-gil-") as tmp:
        pictures = _pictures(Path(tmp) / "pictures", args)
        report = {"pictures": len(pictures), "phases": {}}
        waiter = _Waiter(Path(tmp) / "heartbeat")
        waiter.start()
        watchdog = None
        if not args.no_py_spy:
            _allow_py_spy()
            watchdog = _start_watchdog(waiter.heartbeat_path, py_spy, out)
        writes = _Writes()
        collections = _Collections()
        gc.callbacks.append(collections)
        try:
            _run(
                args,
                tmp,
                pictures,
                report,
                out,
                py_spy,
                waiter,
                timings,
                writes,
                collections,
            )
        finally:
            gc.callbacks.remove(collections)
            writes.restore()
            waiter.stop()
            if watchdog is not None:
                _stop_watchdog(watchdog)

    report["rule_for_step_c"] = _rule(report["phases"]["backlog"])
    (out / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    (out / "report.md").write_text(_markdown(report), encoding="utf-8")
    root.removeHandler(timings)
    root.removeHandler(log_handler)
    print((out / "report.md").read_text(encoding="utf-8"))


def _run(
    args, tmp, pictures, report, out, py_spy, waiter, timings, writes, collections
) -> None:
    """The two phases, on a server in the temporary folder."""
    with Server(os.path.join(tmp, "server-config.json")) as server:
        # After the server's start, in case it sets up logging itself.
        for name in TIMING_LOGGERS:
            logging.getLogger(name).setLevel(logging.DEBUG)
        client = TestClient(server.api, raise_server_exceptions=True)
        response = client.post(
            f"{API}/login",
            json={"username": "owner", "password": "example-measure-password"},
        )
        response.raise_for_status()
        planner = server.vault._work_planner
        runner = server.vault._task_runner
        finished = _Finished()
        runner.add_task_complete_callback(finished)

        planner.hold(HOLD_OWNER, None)
        writes.reset()
        collections.reset()
        with _Phase("import", out, py_spy, args, waiter) as phase:
            _import(client, pictures)
        phase.result["writes"] = writes.summary()
        phase.result["gc"] = collections.summary(phase.result["wall_s"])
        report["phases"]["import"] = phase.result

        timings.clear()
        writes.reset()
        collections.reset()
        finished.reset()
        probe = _Probe(client)
        planner.release(HOLD_OWNER)
        with _Phase("backlog", out, py_spy, args, waiter) as phase:
            probe.start()
            ending = _wait_for_backlog(
                planner, runner, finished, args.idle_seconds, args.backlog_seconds
            )
            probe.stop()
        phase.result.update(ending)
        phase.result["writes"] = writes.summary()
        phase.result["gc"] = collections.summary(phase.result["wall_s"])
        phase.result["routes"] = probe.summary()
        phase.result["pipeline_passes"] = timings.lines["pipeline_passes"]
        phase.result["embed_timing"] = _sum_timings(
            timings.lines["embed_timing"],
            ("preload_wait_s", "inference_s", "db_s", "total_s"),
        )
        phase.result["tag_preload"] = _sum_timings(
            timings.lines["tag_preload"],
            ("headstart_s", "wait_block_s", "remaining_at_start_s"),
        )
        phase.result["tasks_finished"] = dict(finished.by_type)
        report["phases"]["backlog"] = phase.result


def _arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--pictures", type=int, default=500, help="how many pictures")
    parser.add_argument("--pictures-from", help="a folder of real pictures to use")
    parser.add_argument("--out", default="gil-report", help="the folder for the report")
    parser.add_argument("--idle-seconds", type=float, default=60.0)
    parser.add_argument("--backlog-seconds", type=float, default=1800.0)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument(
        "--no-py-spy", action="store_true", help="time only, without the GIL samples"
    )
    return parser.parse_args()


def _pictures(folder: Path, args: argparse.Namespace) -> list[Path]:
    """The pictures to import: real ones copied in, or made-up ones."""
    folder.mkdir(parents=True)
    if args.pictures_from:
        found = sorted(
            p
            for p in Path(args.pictures_from).rglob("*")
            if p.suffix.lower() in EXTENSIONS
        )
        if not found:
            raise SystemExit(
                f"no JPEG, PNG or WebP pictures under {args.pictures_from}"
            )
        chosen = found[: args.pictures]
        copies = []
        for i, path in enumerate(chosen):
            copy = folder / f"{i:06d}{path.suffix.lower()}"
            shutil.copyfile(path, copy)
            copies.append(copy)
        return copies
    rng = np.random.default_rng(args.seed)
    r = random.Random(args.seed)
    made = []
    for i in range(args.pictures):
        width, height = r.choice(
            [(1024, 768), (1920, 1080), (3000, 2000), (2048, 2048)]
        )
        picture = _made_up_picture(rng, r, width, height)
        kind = r.choices(["jpg", "png", "webp"], weights=[70, 15, 15])[0]
        path = folder / f"{i:06d}.{kind}"
        if kind == "jpg":
            picture.save(path, quality=90)
        elif kind == "png":
            picture.save(path, compress_level=1)
        else:
            picture.save(path, quality=85)
        made.append(path)
    return made


def _made_up_picture(rng, r, width: int, height: int) -> Image.Image:
    """A gradient with a few shapes and some noise: enough detail that the
    encoders and decoders do real work."""
    x = np.linspace(0, 1, width, dtype=np.float32)
    y = np.linspace(0, 1, height, dtype=np.float32)[:, None]
    base = rng.uniform(0, 255, 3).astype(np.float32)
    tilt = rng.uniform(-120, 120, 3).astype(np.float32)
    pixels = base + tilt * (x[None, :, None] * 0.6 + y[:, :, None] * 0.4)
    pixels += rng.normal(0, 6, (height, width, 3)).astype(np.float32)
    picture = Image.fromarray(np.clip(pixels, 0, 255).astype(np.uint8))
    draw = ImageDraw.Draw(picture)
    for _ in range(r.randint(3, 9)):
        x0, y0 = r.randrange(width), r.randrange(height)
        x1, y1 = x0 + r.randrange(width // 2), y0 + r.randrange(height // 2)
        colour = tuple(r.randrange(256) for _ in range(3))
        draw.ellipse((x0, y0, x1, y1), fill=colour)
    return picture


def _import(client: TestClient, pictures: list[Path]) -> None:
    for start in range(0, len(pictures), UPLOAD_BATCH):
        batch = pictures[start : start + UPLOAD_BATCH]
        files = [("file", (path.name, path.read_bytes())) for path in batch]
        response = client.post(f"{API}/pictures/import", files=files)
        response.raise_for_status()
        task_id = response.json()["task_id"]
        deadline = time.monotonic() + 600
        while time.monotonic() < deadline:
            status = client.get(
                f"{API}/pictures/import/status", params={"task_id": task_id}
            )
            status.raise_for_status()
            state = status.json().get("status")
            if state == "completed":
                break
            if state == "failed":
                raise SystemExit(f"the import failed: {status.json()}")
            time.sleep(0.2)
        else:
            raise SystemExit(
                f"the import of batch {start // UPLOAD_BATCH} did not finish"
            )
        logger.info("imported %d of %d pictures", start + len(batch), len(pictures))


def _wait_for_backlog(
    planner, runner, finished, idle_seconds: float, backlog_seconds: float
) -> dict:
    # A task the GPU had no room for is tried again within this time.
    idle_seconds = max(idle_seconds, runner.VRAM_REQUEUE_MAX_S)
    started = time.monotonic()
    running = False
    while True:
        with runner._active_task_lock:
            refused = {i: str(task.type) for i, (_, task) in runner._requeued.items()}
        with planner._lock:
            planned = set(planner._finder_by_task_id)
        # The planner lets go of a task just before ``finished`` hears of it.
        ran, running = running, bool(planned - refused.keys())
        now = time.monotonic()
        idle_s = 0.0 if running or ran else now - finished.last
        if idle_s > idle_seconds or now - started >= backlog_seconds:
            return {
                "cut_off": running,
                "waiting_for_gpu": sorted(
                    {refused[i] for i in planned & refused.keys()}
                ),
                "idle_s": round(idle_s, 1),
            }
        time.sleep(1.0)


class _Finished:
    """Counts finished tasks, and when the last one finished."""

    def __init__(self):
        self.lock = threading.Lock()
        self.reset()

    def __call__(self, task, error) -> None:
        with self.lock:
            self.by_type[str(task.type)] += 1
            self.last = time.monotonic()

    def reset(self) -> None:
        with self.lock:
            self.by_type = Counter()
            self.last = time.monotonic()


class _TimingLines(logging.Handler):
    """Keeps the log lines named in ``TIMING_PREFIXES``."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = defaultdict(list)

    def emit(self, record: logging.LogRecord) -> None:
        message = record.getMessage()
        for key, prefix in TIMING_PREFIXES.items():
            if message.startswith(prefix):
                self.lines[key].append(message)

    def clear(self) -> None:
        self.lines = defaultdict(list)


class _Writes:
    """Records how long each write waited for, and ran on, the writer thread.

    The writer calls ``_log_if_slow`` after every task, with the time it
    started; it logs only the slow ones. This wraps it for the run."""

    def __init__(self):
        self.lock = threading.Lock()
        self.reset()
        self._original = VaultDatabase._log_if_slow
        original = self._original
        writes = self

        def recording(database, task, started):
            writes.record(task, started)
            return original(database, task, started)

        VaultDatabase._log_if_slow = recording

    def record(self, task, started: float) -> None:
        ran = time.monotonic() - started
        waited = started - task.submitted_at
        source = _task_source(task.func)
        with self.lock:
            self.waited.append(waited)
            self.ran.append(ran)
            self.ran_by_source[source] += ran
            self.count_by_source[source] += 1

    def reset(self) -> None:
        with self.lock:
            self.waited = []
            self.ran = []
            self.ran_by_source = Counter()
            self.count_by_source = Counter()

    def summary(self) -> dict:
        with self.lock:
            return {
                "waited_s": _percentiles(self.waited),
                "ran_s": _percentiles(self.ran),
                "longest_running_sources": [
                    {
                        "source": source,
                        "writes": self.count_by_source[source],
                        "ran_s": round(total, 2),
                    }
                    for source, total in self.ran_by_source.most_common(8)
                ],
            }

    def restore(self) -> None:
        VaultDatabase._log_if_slow = self._original


class _Collections:
    """Times each run of the garbage collector, from ``gc.callbacks``.

    A collection runs on the thread that started it, so start and stop are
    paired per thread."""

    def __init__(self):
        self.lock = threading.Lock()
        self._started = {}
        self.reset()

    def __call__(self, phase: str, info: dict) -> None:
        thread = threading.get_ident()
        if phase == "start":
            self._started[thread] = time.perf_counter()
            return
        started = self._started.pop(thread, None)
        if started is None:
            return
        took = time.perf_counter() - started
        with self.lock:
            self.by_generation[info["generation"]].append(took)
            if took > STALL_S:
                self.long.append(
                    {
                        "generation": info["generation"],
                        "s": round(took, 3),
                        "thread": threading.current_thread().name,
                        "collected": info.get("collected"),
                    }
                )

    def reset(self) -> None:
        with self.lock:
            self.by_generation = defaultdict(list)
            self.long = []

    def summary(self, wall_s: float) -> dict:
        with self.lock:
            generations = {
                str(generation): {
                    "runs": len(times),
                    "total_s": round(sum(times), 3),
                    "share_of_wall": round(sum(times) / wall_s, 4),
                    "max_s": round(max(times), 3),
                }
                for generation, times in sorted(self.by_generation.items())
            }
            return {"generations": generations, "over_100_ms": self.long[:50]}


def _sum_timings(lines: list[str], keys: tuple[str, ...]) -> dict:
    """Sums the ``key=number`` fields of the timing lines that have them,
    and counts those lines.

    ``n`` is summed too when the lines have it (pictures per batch)."""
    totals = Counter()
    counted = 0
    for line in lines:
        fields = dict(KEY_VALUE.findall(line))
        if not any(key in fields for key in keys):
            continue
        counted += 1
        for key in keys + ("n",):
            if key in fields:
                totals[key] += float(fields[key])
    summary = {"lines": counted}
    summary.update({key: round(value, 3) for key, value in totals.items()})
    if totals.get("total_s") and totals.get("n"):
        summary["pictures_per_s"] = round(totals["n"] / totals["total_s"], 2)
    return summary


class _Waiter:
    """A thread that sleeps 5 ms at a time and notes how late it wakes.

    Each time it wakes it writes ``time.monotonic()`` to a shared file, the
    heartbeat the watchdog reads. Writing it needs the GIL, as waking does."""

    def __init__(self, heartbeat_path: Path):
        self.phase = None
        self.late = defaultdict(list)
        self.stalls = defaultdict(list)
        self.heartbeat_path = heartbeat_path
        heartbeat_path.write_bytes(HEARTBEAT.pack(0.0))
        self._file = open(heartbeat_path, "r+b")
        self._heartbeat = mmap.mmap(self._file.fileno(), HEARTBEAT.size)
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="measure-waiter", daemon=True
        )

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        """Stops the thread, and tells the watchdog to stop."""
        self._stop.set()
        self._thread.join()
        HEARTBEAT.pack_into(self._heartbeat, 0, -1.0)
        self._heartbeat.flush()
        self._heartbeat.close()
        self._file.close()

    def _run(self) -> None:
        while not self._stop.is_set():
            asleep = time.perf_counter()
            time.sleep(WAIT_SLEEP_S)
            late = time.perf_counter() - asleep - WAIT_SLEEP_S
            HEARTBEAT.pack_into(self._heartbeat, 0, time.monotonic())
            phase = self.phase
            if phase is not None:
                self.late[phase].append(late)
                if late > STALL_S:
                    self.stalls[phase].append((time.time(), late))


def _allow_py_spy() -> None:
    """Lets py-spy read this process on Linux without sudo.

    Under Yama's ``ptrace_scope`` 1, the Ubuntu default, a process may only
    read its own descendants, and py-spy runs as a child of this one."""
    if not sys.platform.startswith("linux"):
        return
    libc = ctypes.CDLL(None, use_errno=True)
    libc.prctl.argtypes = [ctypes.c_int, ctypes.c_ulong] + [ctypes.c_ulong] * 3
    if libc.prctl(PR_SET_PTRACER, PR_SET_PTRACER_ANY, 0, 0, 0) != 0:
        # EINVAL means Yama is not in the kernel, so nothing needs allowing.
        error = ctypes.get_errno()
        logger.info(
            "prctl(PR_SET_PTRACER) failed with %s (%s); py-spy may need sudo",
            error,
            os.strerror(error),
        )


def _start_watchdog(heartbeat_path: Path, py_spy: str, out: Path):
    stalls_path = out / "stall-dumps.jsonl"
    stalls_path.unlink(missing_ok=True)
    return subprocess.Popen(
        [
            sys.executable,
            "-I",
            str(WATCHDOG),
            str(heartbeat_path),
            str(os.getpid()),
            py_spy,
            str(stalls_path),
        ]
    )


def _stop_watchdog(watchdog: subprocess.Popen) -> None:
    """The waiter has set the heartbeat below zero, which stops the watchdog
    at its next poll. A dump in progress can take a few seconds more."""
    try:
        watchdog.wait(timeout=60)
    except subprocess.TimeoutExpired:
        logger.warning("the GIL watchdog did not stop within 60 s; killing it")
        watchdog.kill()
        watchdog.wait()


class _Probe:
    """Asks for a grid page, a search and a picture's details, in turn, and
    takes a snapshot once a minute."""

    def __init__(self, client: TestClient):
        self.client = client
        self.times = defaultdict(list)
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="measure-probe", daemon=True
        )

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join()

    def summary(self) -> dict:
        return {route: _percentiles(times) for route, times in self.times.items()}

    def _run(self) -> None:
        picture_id = None
        last_snapshot = time.monotonic()
        while not self._stop.wait(PROBE_INTERVAL_S):
            if time.monotonic() - last_snapshot >= SNAPSHOT_INTERVAL_S:
                self._timed(
                    "snapshot", f"{API}/snapshots", {}, method="post", status=201
                )
                last_snapshot = time.monotonic()
            grid = self._timed(
                "grid page", f"{API}/pictures", {"offset": 0, "limit": 100}
            )
            if picture_id is None and grid is not None:
                picture_id = _first_id(grid)
            self._timed(
                "search",
                f"{API}/pictures/search",
                {"query": "a red circle", "limit": 100},
            )
            if picture_id is not None:
                self._timed(
                    "picture details", f"{API}/pictures/{picture_id}/metadata", {}
                )

    def _timed(self, name: str, url: str, params: dict, method="get", status=200):
        started = time.perf_counter()
        try:
            if method == "post":
                response = self.client.post(url, json={"label": "measure_gil"})
            else:
                response = self.client.get(url, params=params)
        except Exception as error:
            logger.warning("the probe's %s request failed: %s", name, error)
            return None
        self.times[name].append(time.perf_counter() - started)
        if response.status_code != status:
            logger.warning("the probe's %s answered %s", name, response.status_code)
            return None
        return response.json()


def _first_id(grid):
    items = (
        grid
        if isinstance(grid, list)
        else grid.get("pictures") or grid.get("items") or []
    )
    for item in items:
        if isinstance(item, dict) and "id" in item:
            return item["id"]
    return None


class _Phase:
    """Samples the GIL with py-spy and times the waiter for one phase."""

    def __init__(self, name: str, out: Path, py_spy: str, args, waiter: _Waiter):
        self.name = name
        self.samples = out / f"py-spy-{name}.txt"
        self.stall_dumps = out / "stall-dumps.jsonl"
        self.py_spy = py_spy
        self.sampled = not args.no_py_spy
        self.waiter = waiter
        self.result = {}

    def __enter__(self):
        self.process = None
        if self.sampled:
            # Not a pipe: nobody reads one until the end, and a full one stops py-spy.
            self.messages = open(self.samples.with_suffix(".log"), "w+")
            self.process = subprocess.Popen(
                [
                    self.py_spy,
                    "record",
                    "--gil",
                    "--nonblocking",
                    "--full-filenames",
                    "--rate",
                    str(SAMPLE_RATE_HZ),
                    "--format",
                    "raw",
                    "--output",
                    str(self.samples),
                    "--pid",
                    str(os.getpid()),
                ],
                stdout=self.messages,
                stderr=subprocess.PIPE,
                text=True,
            )
        self.waiter.phase = self.name
        self.started = time.perf_counter()
        self.started_at = time.time()
        logger.info("phase %s started", self.name)
        return self

    def __exit__(self, kind, value, trace):
        wall = time.perf_counter() - self.started
        self.waiter.phase = None
        self.result = {"wall_s": round(wall, 1)}
        self.result["waiter_late_s"] = _percentiles(self.waiter.late[self.name])
        stalls = self.waiter.stalls[self.name]
        self.result["stalls"] = [
            {
                "woke": time.strftime("%H:%M:%S", time.localtime(woke)),
                "late_s": round(late, 3),
            }
            for woke, late in stalls
        ]
        if self.process is not None:
            self.process.send_signal(signal.SIGINT)
            try:
                _, errors = self.process.communicate(timeout=120)
            except subprocess.TimeoutExpired:
                self.process.kill()
                _, errors = self.process.communicate()
            if not self.samples.exists():
                raise SystemExit(f"py-spy wrote no samples: {errors[-2000:]}")
            self.result["gil"] = _gil_shares(self.samples, wall)
            with self.messages:
                self.messages.seek(0)
                unread = UNREAD.search(self.messages.read())
            if unread is None:
                raise SystemExit(f"py-spy printed no sample count: {errors[-2000:]}")
            self.result["unread"] = round(int(unread[1]) / (wall * SAMPLE_RATE_HZ), 4)
            dumps = _stall_dumps(self.stall_dumps, self.started_at, time.time())
            for stall, (woke, late) in zip(self.result["stalls"], stalls):
                stall["held_by"] = _held_by(dumps, woke - late - WAIT_SLEEP_S, woke)
            self.result["stall_causes"] = _stall_causes(self.result["stalls"])
        logger.info("phase %s ended after %.1f s", self.name, wall)
        return False


def _gil_shares(samples: Path, wall_s: float) -> dict:
    """Each bucket's share of the phase's wall time.

    With ``--gil`` py-spy samples only the thread that holds the GIL, so each
    sample is 1/rate seconds of holding it. A raw line is the stack, outermost
    frame first and joined by ``;``, then a space and how often it was seen."""
    held = Counter()
    for line in samples.read_text(encoding="utf-8", errors="replace").splitlines():
        stack, _, count = line.rpartition(" ")
        if not stack or not count.isdigit():
            continue
        frames = []
        for frame in stack.split(";"):
            found = FRAME.match(frame)
            if found:
                frames.append((found["function"], found["file"]))
        held[_bucket(frames)] += int(count)
    ticks = wall_s * SAMPLE_RATE_HZ
    shares = {bucket: round(n / ticks, 4) for bucket, n in held.most_common()}
    shares["any holder"] = round(sum(held.values()) / ticks, 4)
    return shares


def _stall_dumps(path: Path, start: float, end: float) -> list[dict]:
    """The watchdog's dumps taken between ``start`` and ``end``."""
    if not path.exists():
        return []
    dumps = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            dump = json.loads(line)
        except json.JSONDecodeError as error:
            logger.warning("skipping a stall dump that is not JSON: %s", error)
            continue
        if start <= dump.get("time", 0.0) <= end:
            dumps.append(dump)
    return dumps


def _held_by(dumps: list[dict], start: float, end: float) -> dict:
    """What held the GIL in the first dump taken during one stall."""
    dump = next((d for d in dumps if start <= d["time"] <= end), None)
    if dump is None:
        return {"cause": "no dump (the stall ended before the watchdog looked)"}
    if "error" in dump:
        return {"cause": f"py-spy dump failed: {dump['error']}"}
    holder = dump.get("holder")
    if holder is None:
        return {"cause": "no Python thread held the GIL at the dump"}
    frames = [(name, file, line) for name, file, line in holder["frames"]]
    if not frames:
        return {"thread": holder["thread"], "cause": "no frames"}
    bucket = _bucket([(name, file) for name, file, _ in frames])
    return {
        "thread": holder["thread"],
        "active": holder.get("active"),
        "cause": f"{bucket}: {_where(frames)}",
    }


def _where(stack: list[tuple[str, str, int]]) -> str:
    """The innermost PixlStash frame, then the innermost frame of all when
    that is another one. Outermost frame first, each (function, file, line)."""
    index = next(
        (
            i
            for i in range(len(stack) - 1, -1, -1)
            if stack[i][1].startswith(PACKAGE + os.sep)
        ),
        None,
    )
    name, file, line = stack[-1]
    inner = f"{name} ({Path(file).name}:{line})"
    if index is None:
        return inner
    name, file, line = stack[index]
    ours = f"{name} ({os.path.relpath(file, PACKAGE)}:{line})"
    return ours if index == len(stack) - 1 else f"{ours} > {inner}"


def _stall_causes(stalls: list[dict]) -> list[dict]:
    """Stall time summed by what held the GIL when the watchdog looked."""
    total = Counter()
    count = Counter()
    for stall in stalls:
        key = stall["held_by"]["cause"]
        total[key] += stall["late_s"]
        count[key] += 1
    return [
        {"cause": key, "stalls": count[key], "total_s": round(t, 2)}
        for key, t in total.most_common(10)
    ]


def _bucket(frames: list[tuple[str, str]]) -> str:
    """The bucket for one stack, outermost frame first."""
    kind = "other"
    for function, file in frames:
        found = next(
            (
                name
                for name, part, root_function in THREAD_ROOTS
                if part in file
                and (root_function is None or function.endswith(root_function))
            ),
            None,
        )
        if found:
            kind = found
            break
    files = [file for _, file in frames]
    if kind == "writer":
        if any(FINDER_FILES.search(file) for file in files):
            return "writer: planner and finders"
        if any("/pixlstash/tasks/" in file for file in files):
            return "writer: tasks"
        if any("/pixlstash/routes/" in file for file in files):
            return "writer: routes"
        return "writer: other"
    if kind == "tasks" and any(part in file for file in files for part in PLUGIN_FILES):
        return "plugins"
    if any(
        function.endswith("notify") and file.endswith("/pixlstash/vault.py")
        for function, file in frames
    ):
        return "events"
    return kind


def _percentiles(values: list[float]) -> dict:
    if not values:
        return {"n": 0}
    ordered = sorted(values)

    def at(fraction: float) -> float:
        return round(ordered[min(len(ordered) - 1, int(fraction * len(ordered)))], 4)

    return {
        "n": len(ordered),
        "p50": at(0.50),
        "p95": at(0.95),
        "p99": at(0.99),
        "max": round(ordered[-1], 4),
        "mean": round(statistics.fmean(ordered), 4),
    }


def _rule(backlog: dict) -> dict:
    notes = ""
    if backlog["cut_off"]:
        notes += "; the backlog was cut off with work left"
    if backlog["waiting_for_gpu"]:
        notes += (
            f"; {', '.join(backlog['waiting_for_gpu'])} did not run for lack of GPU "
            "memory, nor did the work that depends on it"
        )
    gil = backlog.get("gil")
    if gil is None:
        return {"verdict": f"not judged: no GIL samples (--no-py-spy){notes}"}
    step_c = sum(gil.get(bucket, 0.0) for bucket in STEP_C_BUCKETS)
    holders = {k: v for k, v in gil.items() if k != "any holder"}
    others = max(
        (v for k, v in holders.items() if k not in STEP_C_BUCKETS), default=0.0
    )
    late_p95 = backlog["waiter_late_s"].get("p95", 0.0)
    share_rule = step_c > RULE_SHARE
    wait_rule = late_p95 > RULE_LATE_P95_S and step_c >= others
    # Every unread sample may be step C's, and nothing held the GIL while idle.
    highest = step_c + backlog["unread"]
    working_s = max(backlog["wall_s"] - backlog["idle_s"], 0.1)
    at_most = highest * backlog["wall_s"] / working_s
    if share_rule or wait_rule:
        verdict = "step C goes ahead"
    elif at_most > RULE_SHARE or (late_p95 > RULE_LATE_P95_S and highest >= others):
        verdict = "too close to call"
    else:
        verdict = "step C is not needed"
    return {
        "step_c_share": round(step_c, 4),
        "step_c_share_at_most": round(at_most, 4),
        "waiter_late_p95_s": late_p95,
        "largest_other_bucket_share": round(others, 4),
        "share_over_25_percent": share_rule,
        "late_over_20_ms_and_step_c_largest": wait_rule,
        "verdict": verdict + notes,
    }


def _markdown(report: dict) -> str:
    lines = [
        "# GIL measurement",
        "",
        f"{report['pictures']} pictures. Shares are of each phase's wall time.",
        "",
    ]
    for name, phase in report["phases"].items():
        lines += [f"## {name}", "", f"Wall time: {phase['wall_s']} s", ""]
        if "idle_s" in phase:
            lines += [f"The last {phase['idle_s']} s were the wait for more work.", ""]
        late = phase["waiter_late_s"]
        if late.get("n"):
            lines += [
                "The 5 ms waiter woke late by "
                f"{late['p50'] * 1000:.1f} ms (p50), {late['p95'] * 1000:.1f} ms (p95), "
                f"{late['p99'] * 1000:.1f} ms (p99), {late['max'] * 1000:.1f} ms at most.",
                "",
            ]
        if phase.get("stall_causes"):
            lines += [
                f"What held the GIL while the waiter was over {STALL_S * 1000:.0f} ms "
                "late (one py-spy dump per stall, taken while it lasted):",
                "",
                "| Held by | stalls | total s |",
                "|---|---|---|",
            ]
            lines += [
                f"| {c['cause']} | {c['stalls']} | {c['total_s']} |"
                for c in phase["stall_causes"]
            ]
            lines.append("")
        if "gil" in phase:
            lines += ["| GIL held by | share of wall time |", "|---|---|"]
            lines += [
                f"| {bucket} | {share:.1%} |" for bucket, share in phase["gil"].items()
            ]
            lines += [
                f"| not known: py-spy could not read it | {phase['unread']:.1%} |",
                "",
            ]
        collected = phase.get("gc", {}).get("generations", {})
        if collected:
            lines += [
                "| GC generation | runs | total s | share of wall time | longest s |",
                "|---|---|---|---|---|",
            ]
            lines += [
                f"| {g} | {c['runs']} | {c['total_s']} | {c['share_of_wall']:.1%} "
                f"| {c['max_s']} |"
                for g, c in collected.items()
            ]
            long = phase["gc"]["over_100_ms"]
            if long:
                threads = Counter(c["thread"] for c in long)
                lines += [""]
                lines.append(
                    f"{len(long)} collections took over {STALL_S * 1000:.0f} ms, on "
                    + ", ".join(f"{t} ({n})" for t, n in threads.most_common())
                    + "."
                )
            lines.append("")
        writes = phase.get("writes", {})
        if writes.get("waited_s", {}).get("n"):
            waited, ran = writes["waited_s"], writes["ran_s"]
            lines += [
                f"{waited['n']} writes. On the writer's queue they waited "
                f"{waited['p50']} s (p50), {waited['p95']} s (p95), "
                f"{waited['max']} s at most, and ran {ran['p50']} s (p50), "
                f"{ran['p95']} s (p95), {ran['max']} s at most.",
                "",
                "| Write source | writes | ran s in all |",
                "|---|---|---|",
            ]
            lines += [
                f"| {w['source']} | {w['writes']} | {w['ran_s']} |"
                for w in writes["longest_running_sources"]
            ]
            lines.append("")
        for key, title in (
            ("embed_timing", "Image embedding batches ([EMBED_TIMING])"),
            ("tag_preload", "Tag batches ([TAG_PRELOAD])"),
        ):
            if phase.get(key, {}).get("lines"):
                lines += [f"{title}, summed:", ""]
                lines += [f"- {k}: {v}" for k, v in phase[key].items()]
                lines.append("")
        if phase.get("routes"):
            lines += ["| Route | n | p50 s | p95 s | max s |", "|---|---|---|---|---|"]
            for route, times in phase["routes"].items():
                if times.get("n"):
                    lines.append(
                        f"| {route} | {times['n']} | {times['p50']} | {times['p95']} | {times['max']} |"
                    )
            lines.append("")
        if phase.get("tasks_finished"):
            lines += ["| Task type | finished |", "|---|---|"]
            lines += [
                f"| {k} | {v} |" for k, v in sorted(phase["tasks_finished"].items())
            ]
            lines.append("")
        if phase.get("pipeline_passes"):
            lines += (
                ["Planner passes:", "", "```"] + phase["pipeline_passes"] + ["```", ""]
            )
    rule = report["rule_for_step_c"]
    lines += ["## The rule for step C", ""]
    lines += [f"- {key}: {value}" for key, value in rule.items()]
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    main()
