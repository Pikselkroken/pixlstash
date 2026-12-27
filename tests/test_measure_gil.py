"""The GIL measurement (``scripts/measure_gil.py``) says how far its numbers go."""

import contextlib
import importlib.util
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "measure_gil.py"
spec = importlib.util.spec_from_file_location("measure_gil", SCRIPT)
measure_gil = importlib.util.module_from_spec(spec)
spec.loader.exec_module(measure_gil)


class _PySpy:
    """Stands in for ``py-spy record``, and prints what version 0.4.4 prints."""

    def __init__(self, command, stdout, **_):
        samples = command[command.index("--output") + 1]
        Path(samples).write_text("_run (/pixlstash/work_planner.py:1) 3\n")
        if stdout != subprocess.DEVNULL:
            stdout.write(f"Wrote raw flamegraph data to '{samples}'. ")
            stdout.write("Samples: 3 Errors: 2\n")

    def send_signal(self, _):
        pass

    def communicate(self, timeout):
        return None, ""


def _backlog(monkeypatch, tmp_path, app, idle_seconds=60.0) -> dict:
    """The backlog phase of a run on *app*, which is planner and runner in one."""
    vault = SimpleNamespace(_work_planner=app, _task_runner=app)
    server = SimpleNamespace(api=None, vault=vault)
    nothing = MagicMock()
    nothing.summary.return_value = {}
    monkeypatch.setattr(measure_gil, "Server", lambda _: contextlib.nullcontext(server))
    monkeypatch.setattr(measure_gil, "TestClient", MagicMock())
    monkeypatch.setattr(measure_gil, "TIMING_LOGGERS", ())
    monkeypatch.setattr(measure_gil, "_import", lambda *_: None)
    monkeypatch.setattr(measure_gil, "_Probe", lambda _: nothing)
    monkeypatch.setattr(measure_gil.subprocess, "Popen", _PySpy)
    args = SimpleNamespace(
        no_py_spy=False, idle_seconds=idle_seconds, backlog_seconds=1800.0
    )
    report = {"pictures": 0, "phases": {}}
    waiter = measure_gil._Waiter(tmp_path / "heartbeat")
    timings = measure_gil._TimingLines()
    measure_gil._run(
        args, "", [], report, tmp_path, "", waiter, timings, nothing, nothing
    )
    return report["phases"]["backlog"]


def test_samples_py_spy_could_not_read_are_reported(monkeypatch, tmp_path):
    backlog = _backlog(monkeypatch, tmp_path, MagicMock(), idle_seconds=0.0)

    assert backlog["unread"] > 0
