"""``TaskRunner.submit_and_wait``: a request that gives up leaves nothing behind.
A stop waits for its stuck workers once, not once each. A failed task lets go of
the pictures it had loaded.

No ``Server`` here: a bare runner with fake tasks reaches everything under test.
"""

import gc
import logging
import subprocess
import sys
import threading
import time
import weakref
from pathlib import Path

import pytest

from pixlstash.task_runner import TaskRunner
from pixlstash.tasks.base_task import BaseTask, QueueType, TaskStatus


class _GpuTask(BaseTask):
    """Blocks on *gate* if given, and records whether it ran."""

    def __init__(self, gate=None):
        super().__init__(task_type="GpuTask")
        self._gate = gate
        self.ran = threading.Event()

    @property
    def queue_type(self) -> QueueType:
        return QueueType.GPU

    def _run_task(self):
        self.ran.set()
        if self._gate is not None:
            assert self._gate.wait(timeout=30), "the test never opened the gate"
        return "done"


def test_a_timed_out_task_is_skipped_when_the_worker_reaches_it():
    runner = TaskRunner(name="test-runner")
    runner.start()
    gate = threading.Event()
    blocker = _GpuTask(gate)
    try:
        runner.submit(blocker)
        assert blocker.ran.wait(timeout=30), "the blocker never started"
        late = _GpuTask()
        with pytest.raises(TimeoutError):
            runner.submit_and_wait(late, timeout_s=0.05)

        gate.set()
        assert late._done_event.wait(timeout=30), "the worker never reached it"
        assert not late.ran.is_set(), "a task nobody waits for still ran"
        assert late.status == TaskStatus.CANCELLED
    finally:
        gate.set()
        runner.stop()


class _CpuTask(_GpuTask):
    @property
    def queue_type(self) -> QueueType:
        return QueueType.CPU


def test_a_stop_waits_for_its_stuck_workers_once_not_once_each(monkeypatch, caplog):
    """Two workers stuck in tasks that ignore the cancel: the stop gives up
    after one budget, not one per worker, and says what it waits for."""
    monkeypatch.setattr("pixlstash.task_runner._STOP_TIMEOUT_S", 1.0)
    runner = TaskRunner(name="test-runner")
    runner.start()
    gate = threading.Event()
    stuck = [_CpuTask(gate), _GpuTask(gate)]
    try:
        for task in stuck:
            runner.submit(task)
        for task in stuck:
            assert task.ran.wait(timeout=30), f"the {task.queue_type} task never ran"
        started = time.monotonic()
        with caplog.at_level(logging.INFO, logger="pixlstash.task_runner"):
            runner.stop()
        elapsed = time.monotonic() - started
    finally:
        gate.set()
        runner.stop()

    # A wait per stuck worker takes 2 s or more; under 1.9 leaves a loaded
    # runner 0.9 s over the budget.
    assert elapsed < 1.9, f"stop() took {elapsed:.2f} s on a 1 s budget"
    assert "waiting up to 1 s for running work to finish (GpuTask)" in caplog.text


@pytest.mark.parametrize("module", ["pixlstash.task_runner", "pixlstash.work_planner"])
def test_the_runner_imports_before_anything_else(module):
    """The runner and the planner import before the tasks package has.

    A subprocess, since this session has imported both already.
    """
    proc = subprocess.run(
        [sys.executable, "-c", f"import {module}"],
        capture_output=True,
        text=True,
        cwd=str(Path(__file__).resolve().parents[1]),
        timeout=300,
    )
    assert proc.returncode == 0, proc.stderr


def test_a_failed_tasks_pictures_are_freed_without_a_garbage_collection(
    caplog, monkeypatch
):
    """The error and the runner's frame point at each other, so reference
    counting alone never freed what the failed task had loaded."""

    class _Pictures:
        """Stands in for the images a batch loads."""

    class _FailingTask(_GpuTask):
        def _run_task(self):
            pictures = _Pictures()
            self.pictures = weakref.ref(pictures)
            raise RuntimeError("the model failed")

    # The test run keeps every log record, and the warning about a failed task
    # carries the error.
    caplog.set_level(logging.CRITICAL, logger="pixlstash.task_runner")
    monkeypatch.setattr(gc, "collect", lambda *args: 0)
    runner = TaskRunner(name="test-runner")
    settled = []
    runner.add_task_complete_callback(lambda task, error: settled.append(str(error)))
    task = _FailingTask()
    gc.disable()
    try:
        runner.start()
        runner.submit(task)
        assert task._done_event.wait(timeout=30), "the task never settled"
        runner.stop()
        still_held = task.pictures() is not None
    finally:
        gc.enable()
        runner.stop()

    assert settled == ["the model failed"]
    assert not still_held, "the failed batch's pictures stayed in memory"
