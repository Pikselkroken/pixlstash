"""The GIL measurement (``scripts/measure_gil.py``) says how far its numbers go."""

import contextlib
import importlib.util
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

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


class _App:
    """Planner, runner and clock: one task runs until *ends*, *refused* wait."""

    VRAM_REQUEUE_MAX_S = 15.0

    def __init__(self, ends: float, refused: list[str]):
        self.now, self.ends = 0.0, ends
        self._lock = self._active_task_lock = threading.Lock()
        self._requeued = {name: (None, SimpleNamespace(type=name)) for name in refused}
        self._finder_by_task_id = dict.fromkeys(["long", *refused], "finder")

    def add_task_complete_callback(self, callback):
        self.finished = callback

    def hold(self, *_):
        pass

    release = hold

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        if self.now == self.ends:
            del self._finder_by_task_id["long"]
        elif self.now == self.ends + 1:
            self.finished(SimpleNamespace(type="LongTask"), None)


@pytest.mark.parametrize(
    "ends, refused, idle_seconds, cut_off, idle_s",
    [
        pytest.param(200, [], 60, False, 61, id="a task longer than the idle time"),
        pytest.param(1750, [], 60, False, 49, id="done just before the limit"),
        pytest.param(9999, ["OcrTask"], 60, True, 0, id="cut off"),
        pytest.param(200, ["OcrTask"], 5, False, 16, id="no room on the GPU"),
    ],
)
def test_the_backlog_says_how_it_ended(
    monkeypatch, tmp_path, ends, refused, idle_seconds, cut_off, idle_s
):
    app = _App(ends, refused)
    vault = SimpleNamespace(_work_planner=app, _task_runner=app)
    server = SimpleNamespace(api=None, vault=vault)
    clock = {**vars(time), "monotonic": app.monotonic, "sleep": app.sleep}
    nothing = MagicMock()
    nothing.summary.return_value = {}
    monkeypatch.setattr(measure_gil, "Server", lambda _: contextlib.nullcontext(server))
    monkeypatch.setattr(measure_gil, "TestClient", MagicMock())
    monkeypatch.setattr(measure_gil, "TIMING_LOGGERS", ())
    monkeypatch.setattr(measure_gil, "_import", lambda *_: None)
    monkeypatch.setattr(measure_gil, "_Probe", lambda _: nothing)
    monkeypatch.setattr(measure_gil.subprocess, "Popen", _PySpy)
    monkeypatch.setattr(measure_gil, "time", SimpleNamespace(**clock))
    args = SimpleNamespace(
        no_py_spy=False, idle_seconds=idle_seconds, backlog_seconds=1800
    )
    report = {"pictures": 0, "phases": {}}
    waiter = measure_gil._Waiter(tmp_path / "heartbeat")
    timings = measure_gil._TimingLines()

    measure_gil._run(
        args, "", [], report, tmp_path, "", waiter, timings, nothing, nothing
    )

    backlog = report["phases"]["backlog"]
    assert backlog["cut_off"] is cut_off
    assert backlog["waiting_for_gpu"] == refused
    assert backlog["idle_s"] == idle_s
    assert backlog["unread"] > 0
    report["rule_for_step_c"] = measure_gil._rule(backlog)
    assert f"The last {idle_s}.0 s were the wait" in measure_gil._markdown(report)


@pytest.mark.parametrize(
    "share, late_p95, changes, verdict",
    [
        (0.20, 0.005, {}, "step C is not needed"),
        (0.30, 0.005, {}, "step C goes ahead"),
        (0.20, 0.005, {"unread": 0.06}, "too close to call"),
        (0.20, 0.005, {"idle_s": 250.0}, "too close to call"),
        (0.09, 0.030, {}, "step C is not needed"),
        (0.09, 0.030, {"idle_s": 250.0}, "step C is not needed"),
        (0.09, 0.030, {"unread": 0.02}, "too close to call"),
        (0.11, 0.030, {}, "step C goes ahead"),
        (0.30, 0.005, {"cut_off": True}, "goes ahead; the backlog was cut off"),
        (0.30, 0.005, {"waiting_for_gpu": ["OcrTask"]}, "goes ahead; OcrTask did not"),
        (None, 0.005, {"cut_off": True}, "(--no-py-spy); the backlog was cut off"),
    ],
)
def test_the_verdict_says_when_the_numbers_cannot_settle_it(
    share, late_p95, changes, verdict
):
    backlog = {
        "wall_s": 1000.0,
        "idle_s": 0.0,
        "unread": 0.0,
        "cut_off": False,
        "waiting_for_gpu": [],
        "waiter_late_s": {"p95": late_p95},
        **changes,
    }
    if share is not None:
        backlog["gil"] = {"planner": share, "routes": 0.10}

    rule = measure_gil._rule(backlog)["verdict"]

    assert verdict in rule
    assert ("; " in rule) == ("; " in verdict)
