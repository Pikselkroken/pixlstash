"""Catch who holds the GIL when the measured process stops answering.

``measure_gil.py`` starts this script in its own interpreter, so it never waits
for the measured process's GIL. A thread there writes ``time.monotonic()`` into
a small shared file every 5 ms. When that heartbeat is more than 100 ms old,
this script runs ``py-spy dump`` once and saves which thread held the GIL, and
its stack. It writes one JSON line per stall to the output file.

Usage (``measure_gil.py`` does this)::

    python gil_watchdog.py HEARTBEAT_FILE PID PY_SPY OUTPUT_FILE

It stops when the heartbeat is set below zero, or when the process is gone.
Only the standard library is used, so it starts quickly.
"""

import json
import mmap
import os
import struct
import subprocess
import sys
import time

STALL_S = 0.1
POLL_S = 0.01
DUMP_TIMEOUT_S = 30.0
HEARTBEAT = struct.Struct("d")


def main() -> None:
    heartbeat_path, pid, py_spy, output_path = sys.argv[1:5]
    pid = int(pid)
    with (
        open(heartbeat_path, "r+b") as heartbeat_file,
        mmap.mmap(heartbeat_file.fileno(), HEARTBEAT.size) as heartbeat,
        open(output_path, "a", encoding="utf-8") as output,
    ):
        dumped_for = None
        while _alive(pid):
            time.sleep(POLL_S)
            (beat,) = HEARTBEAT.unpack_from(heartbeat)
            if beat < 0:
                return
            stale = time.monotonic() - beat
            if beat == 0 or stale <= STALL_S or beat == dumped_for:
                continue
            dumped_for = beat
            output.write(json.dumps(_dump(py_spy, pid, stale)) + "\n")
            output.flush()


def _dump(py_spy: str, pid: int, stale: float) -> dict:
    """One py-spy dump: the thread that held the GIL, and its stack."""
    record = {"time": time.time(), "stale_s": round(stale, 3)}
    command = [py_spy, "dump", "--nonblocking", "--full-filenames", "--json"]
    try:
        done = subprocess.run(
            command + ["--pid", str(pid)],
            capture_output=True,
            text=True,
            timeout=DUMP_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        record["error"] = f"py-spy dump took more than {DUMP_TIMEOUT_S:.0f} s"
        return record
    if done.returncode != 0:
        record["error"] = done.stderr.strip()[-500:] or f"exit {done.returncode}"
        return record
    try:
        threads = json.loads(done.stdout)
    except json.JSONDecodeError as error:
        record["error"] = f"py-spy dump printed no JSON: {error}"
        return record
    holder = next((t for t in threads if t.get("owns_gil")), None)
    if holder is None:
        record["holder"] = None
        return record
    record["holder"] = {
        "thread": holder.get("thread_name") or str(holder.get("thread_id")),
        # Whether py-spy saw the thread running rather than waiting in a
        # system call.
        "active": holder.get("active"),
        # py-spy lists the innermost frame first.
        "frames": [
            [frame.get("name", "?"), frame.get("filename", "?"), frame.get("line")]
            for frame in reversed(holder.get("frames", []))
        ],
    }
    return record


def _alive(pid: int) -> bool:
    """Whether the measured process still runs. On Windows ``os.kill`` would
    end the process, so there the parent stops this script itself."""
    if os.name == "nt":
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


if __name__ == "__main__":
    main()
