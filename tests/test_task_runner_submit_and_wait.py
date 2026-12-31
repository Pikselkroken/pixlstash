"""``TaskRunner.submit_and_wait``: a request that gives up leaves nothing behind.
A stop waits for its stuck workers once, not once each. A GPU task's clean-up
does not stop every thread for a full garbage collection.

No ``Server`` here: a bare runner with fake tasks reaches everything under test.
"""

import gc
import weakref
import logging
import subprocess
import sys
import threading
import time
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


def test_a_gpu_task_does_not_end_with_a_full_garbage_collection():
    """A full collection walks every long-lived object while it holds the
    GIL: about 0.25 s on a running server, with every route waiting. Its
    garbage after a task was a few SQLAlchemy cycles, never picture memory,
    so the runner leaves it to Python's own collector.

    Automatic collection is off for the test, so a collection seen on the
    runner's thread is one the runner asked for.
    """
    runner = TaskRunner(name="test-gc-runner")
    full_collections = []
    finished = threading.Event()

    def watch(phase, info):
        name = threading.current_thread().name
        if (
            phase == "start"
            and info["generation"] == 2
            and name.startswith("test-gc-runner")
        ):
            full_collections.append(name)

    runner.add_task_complete_callback(lambda task, error: finished.set())
    was_enabled = gc.isenabled()
    gc.disable()
    gc.callbacks.append(watch)
    try:
        runner.start()
        task = _GpuTask()
        runner.submit(task)
        # Fired after the runner's clean-up of the task, collection included.
        assert finished.wait(timeout=30), "the task never finished"
        assert task.ran.is_set()
    finally:
        # Stopped first, so a collection moved after the callbacks is seen too.
        runner.stop()
        gc.callbacks.remove(watch)
        if was_enabled:
            gc.enable()

    assert full_collections == [], (
        f"the runner ran a full collection after the task: {full_collections}"
    )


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
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


class _Batch:
    """Stands in for a batch's tensors or decoded pictures."""


class _FailingGpuTask(_GpuTask):
    """Raises with a batch in a local, as a model run that fails mid-batch does.

    Not an out-of-memory error, which the runner retries after a pause.
    """

    def _run_task(self):
        batch = _Batch()
        self.batch_ref = weakref.ref(batch)
        raise RuntimeError("the batch could not be decoded")


def test_a_failed_task_lets_go_of_its_batch_without_a_garbage_collection():
    """The error's traceback holds every frame down to the raise, with its
    locals. If the worker kept the error, that would be a cycle that only a
    collection frees, and a failed batch would keep its memory meanwhile.
    """
    runner = TaskRunner(name="test-gc-failed-runner")
    finished = threading.Event()
    runner.add_task_complete_callback(lambda task, error: finished.set())
    was_enabled = gc.isenabled()
    gc.disable()
    try:
        runner.start()
        task = _FailingGpuTask()
        runner.submit(task)
        assert finished.wait(timeout=30), "the task never finished"
        # The worker is done with the task once stop() returns.
        runner.stop()
        assert task.status == TaskStatus.FAILED
        assert task.batch_ref() is None, "the failed task's batch is still alive"
    finally:
        runner.stop()
        if was_enabled:
            gc.enable()
