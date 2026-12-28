"""PixlStash's GPU work, stopped to make room for heavy work, loses nothing.

The way this loses data silently is the finders' deferral path: a finder that
sees a task end in any error other than ``TaskCancelledError`` defers its
pictures for the rest of the session (``MissingOcrFinder``,
``MissingPromptMatchFinder``). So every preempted task, running or queued,
must end as exactly ``TaskCancelledError``, whatever it raised on the way out.

A real ``TaskRunner`` with plain fake tasks: no ``Server``, nothing to load.
"""

import math
import queue
import threading
import time
from collections import Counter
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from pixlstash.inference.engine import InferenceEngine
from pixlstash.resources.arbiter import (
    LeaseKind,
    LeaseState,
    ResourceArbiter,
    Tenant,
)
from pixlstash.resources.ledger import DeviceReading
from pixlstash.task_runner import TaskCancelledError, TaskRunner
from pixlstash.tasks.base_task import BaseTask, QueueType, TaskPriority
from pixlstash.tasks.description_task import DescriptionTask
from pixlstash.tasks.missing_ocr_finder import MissingOcrFinder
from pixlstash.tasks.tag_task import TagTask
from pixlstash.tasks.task_type import TaskType
from pixlstash.vault import Vault


class _NoCard:
    def devices(self, max_age_s=1.0):
        return []

    def device(self, uuid):
        return None

    def pixlstash_device(self):
        return None

    def other_processes(self, limit=3):
        return []


class _OneCard(_NoCard):
    CARD = "GPU-00000000-0000-0000-0000-000000000001"

    def devices(self, max_age_s=1.0):
        return [
            DeviceReading(
                uuid=self.CARD,
                name="Test GPU",
                total_mb=24576,
                used_mb=0,
                free_mb=24576,
                measurable=True,
            )
        ]

    def device(self, uuid):
        return next((d for d in self.devices() if d.uuid == uuid), None)

    def pixlstash_device(self):
        return self.CARD


class _GpuTask(BaseTask):
    """Runs until cancelled, then raises: the worst case for the deferral path."""

    def __init__(self, name, priority=TaskPriority.MEDIUM):
        super().__init__(task_type=name, params={"picture_ids": [1, 2, 3]})
        self._priority = priority
        self.started = threading.Event()

    @property
    def priority(self):
        return self._priority

    @property
    def queue_type(self):
        return QueueType.GPU

    def _run_task(self):
        self.started.set()
        deadline = time.monotonic() + 5
        while not self._cancel_event.is_set() and time.monotonic() < deadline:
            time.sleep(0.01)
        if self._cancel_event.is_set():
            raise RuntimeError("model unloaded under the batch")
        return "done"


class _QuickGpuTask(BaseTask):
    def __init__(self):
        super().__init__(task_type="TagTask")

    @property
    def queue_type(self):
        return QueueType.GPU

    def _run_task(self):
        return "done"


@pytest.fixture
def runner():
    runner = TaskRunner(
        name="preempt-test",
        resource_arbiter=ResourceArbiter(_NoCard(), usage=lambda: None),
    )
    endings = {}
    runner.add_task_complete_callback(
        lambda task, error: endings.__setitem__(task.type, error)
    )
    runner.start()
    yield SimpleNamespace(runner=runner, endings=endings)
    runner.stop()


def _until(condition, seconds=30.0):
    # Generous: the runner runs a full gc.collect() after every GPU-queue task,
    # and late in a CI shard's process that takes over a second per task.
    deadline = time.monotonic() + seconds
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.01)
    return condition()


def test_preempted_running_and_queued_tasks_end_as_cancelled(runner):
    running = _GpuTask("OcrTask")
    queued = _GpuTask("TagTask")
    runner.runner.submit(running)
    assert running.started.wait(5)
    runner.runner.submit(queued)

    stopped = runner.runner.preempt_gpu("preempted by ComfyUI 'Portrait'")

    assert sorted(stopped) == ["OcrTask", "TagTask"]
    assert _until(lambda: {"OcrTask", "TagTask"} <= set(runner.endings))
    for name in ("OcrTask", "TagTask"):
        error = runner.endings[name]
        assert type(error) is TaskCancelledError, (name, error)
    assert "preempted by ComfyUI 'Portrait'" in str(runner.endings["OcrTask"])
    assert runner.runner.wait_for_gpu_idle(5)


def test_a_preempted_batch_is_found_again_rather_than_deferred(runner):
    """What the finder makes of the ending: its pictures stay eligible."""
    finder = MissingOcrFinder(database=None, engine_getter=lambda: None)
    running = _GpuTask("OcrTask")
    runner.runner.add_task_complete_callback(
        lambda task, error: finder.on_task_complete(task, error)
    )
    runner.runner.submit(running)
    assert running.started.wait(5)
    runner.runner.preempt_gpu("preempted by Training")
    assert _until(lambda: "OcrTask" in runner.endings)
    assert finder._deferred == set(), "a preempted batch was deferred for the session"


def test_interactive_work_is_never_preempted(runner):
    urgent = _GpuTask("FaceDetectionTask", priority=TaskPriority.URGENT)
    runner.runner.submit(urgent)
    assert urgent.started.wait(5)
    assert runner.runner.preempt_gpu("preempted by Training") == []
    assert not urgent._cancel_event.is_set()
    # Never stopped, but waited for: models are not unloaded under it.
    assert runner.runner.wait_for_gpu_idle(0.2) is False
    urgent.on_cancel()
    assert _until(lambda: "FaceDetectionTask" in runner.endings)


def test_a_task_whose_cancel_hook_fails_is_not_reported_stopped(runner):
    """Nothing stopped, so the snapshot must not say it was paused."""

    class _Stubborn(_GpuTask):
        def on_cancel(self):
            raise RuntimeError("cannot stop")

    task = _Stubborn("OcrTask")
    runner.runner.submit(task)
    assert task.started.wait(5)
    assert runner.runner.preempt_gpu("preempted by Training") == []
    assert task.id not in runner.runner._preempted, "its ending would read as preempted"
    task._cancel_event.set()
    assert _until(lambda: "OcrTask" in runner.endings)


def test_a_cpu_queue_task_granted_gpu_memory_counts_as_gpu_work():
    """``_admit`` leases a CPU-queue task that says it needs VRAM; it then runs
    on the card, so it is stopped to make room and models wait for it."""
    runner = SimpleNamespace(
        runner=TaskRunner(
            name="leased-test",
            resource_arbiter=ResourceArbiter(_OneCard(), usage=lambda: None),
        ),
        endings={},
    )
    runner.runner.add_task_complete_callback(
        lambda task, error: runner.endings.__setitem__(task.type, error)
    )
    runner.runner.start()

    class _CpuTaskOnTheCard(_GpuTask):
        @property
        def queue_type(self):
            return QueueType.CPU

        def estimated_vram_mb(self):
            return 512

    try:
        task = _CpuTaskOnTheCard("PluginTask")
        runner.runner.submit(task)
        assert task.started.wait(5)
        assert runner.runner.has_active_gpu_tasks()
        assert runner.runner.wait_for_gpu_idle(0.2) is False
        assert runner.runner.preempt_gpu("preempted by Training") == ["PluginTask"]
        assert _until(lambda: "PluginTask" in runner.endings)
        assert type(runner.endings["PluginTask"]) is TaskCancelledError
        assert runner.runner.wait_for_gpu_idle(1)
    finally:
        runner.runner.stop()


def test_a_task_refused_gpu_memory_waits_off_the_queue_and_runs_later():
    """Refused and unable to spill, the task is put back after a backoff; the
    worker is free meanwhile."""

    class _Refusing(ResourceArbiter):
        refusals = 1

        def try_light(self, *args, **kwargs):
            if self.refusals:
                self.refusals -= 1
                return None
            return super().try_light(*args, **kwargs)

    runner = TaskRunner(
        name="refused-test", resource_arbiter=_Refusing(_NoCard(), usage=lambda: None)
    )
    runner.VRAM_REQUEUE_BASE_S = 0.05
    done = threading.Event()
    runner.add_task_complete_callback(lambda task, error: done.set())
    runner.start()
    try:
        task = _QuickGpuTask()
        runner.submit(task)
        assert done.wait(5), "the refused task never ran"
        assert task.status.value == "completed"
    finally:
        runner.stop()


@pytest.mark.parametrize(
    ("need_mb", "said"),
    [
        # On a smaller card Settings stops below 10 GB; the text holds there too.
        (
            10048,
            [
                "needs a VRAM limit of at least 10 GB. The limit is 4 GB. Raise it in "
                "Settings, under GPU & compute. If Settings does not offer that "
                "much, choose a smaller model."
            ],
        ),
        # No limit helps here, so none is suggested.
        (
            30000,
            [
                "needs 29.3 GB of GPU memory. PixlStash can use at most 22.8 GB of "
                "this GPU, whatever the VRAM limit is. Choose a smaller model."
            ],
        ),
        # Waits for its turn: another task holds the room for now.
        (3000, []),
    ],
)
@pytest.mark.parametrize("raised_gb", [12, 24])
def test_a_task_that_no_wait_can_start_says_so_while_it_waits(
    caplog, need_mb, said, raised_gb
):
    """An event told only the windows open at the first refusal, and after a
    restart there are none."""
    arbiter = ResourceArbiter(_OneCard(), usage=lambda: None)
    arbiter.set_pixlstash_cap_gb(4)
    arbiter.try_light("other", need_mb=3000)
    runner = TaskRunner(name="never-fits", resource_arbiter=arbiter)
    runner.VRAM_REQUEUE_BASE_S = runner.VRAM_REQUEUE_MAX_S = 0.01
    task = _QuickGpuTask()
    task.estimated_vram_mb = lambda: need_mb
    runner.start()
    try:
        runner.submit(task)
        assert _until(lambda: runner._requeue_counts.get(task.id, 0) >= 3)
        seen_late = arbiter.snapshot()["never_fits"]
        # 12 GB: it could run now, and waits for the other task. 24 GB: it runs.
        arbiter.set_pixlstash_cap_gb(raised_gb)
        assert _until(lambda: need_mb > 24000 or not arbiter.snapshot()["never_fits"])
    finally:
        runner.stop()

    assert seen_late == [
        {"worker_type": "TagTask", "text": f"A background task {text}"} for text in said
    ]
    assert arbiter.snapshot()["never_fits"] == [], "it no longer waits"
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == len(said)
    for warning, text in zip(warnings, said):
        # Only the GPU is ruled out: short of RAM now, it may still move to the CPU.
        assert f"{task.id} (TagTask) cannot start on the GPU" in warning
        assert f"({need_mb} MB)" in warning
        assert text in warning


def test_only_the_batch_refused_gpu_memory_runs_on_the_cpu():
    """CPU fallback is per batch: one refusal, say during an image generation,
    must not keep the rest of a long tagging run on the CPU."""

    class _RefusingOnce(ResourceArbiter):
        refusals = 1

        def try_light(self, *args, **kwargs):
            if self.refusals:
                self.refusals -= 1
                return None
            return super().try_light(*args, **kwargs)

    class _SpillingTask(_QuickGpuTask):
        def __init__(self):
            super().__init__()
            self.on_cpu = False

        def allow_cpu_spillover(self):
            return True

        def enable_cpu_spillover(self):
            self.on_cpu = True

    runner = TaskRunner(
        name="spill-test",
        resource_arbiter=_RefusingOnce(_OneCard(), usage=lambda: None),
    )
    finished = []
    runner.add_task_complete_callback(lambda task, error: finished.append(task))
    runner.start()
    try:
        batches = [_SpillingTask() for _ in range(3)]
        for batch in batches:
            runner.submit(batch)
        assert _until(lambda: len(finished) == 3)
        assert [batch.on_cpu for batch in batches] == [True, False, False]
    finally:
        runner.stop()


def test_an_admission_that_raises_does_not_end_the_worker():
    class _RaisesOnce(ResourceArbiter):
        raised = False

        def try_light(self, *args, **kwargs):
            if not self.raised:
                self.raised = True
                raise RuntimeError("test-ledger-failure")
            return super().try_light(*args, **kwargs)

    runner = TaskRunner(
        name="admit-raises", resource_arbiter=_RaisesOnce(_NoCard(), usage=lambda: None)
    )
    runner.VRAM_REQUEUE_BASE_S = 0.05
    done = threading.Event()
    runner.add_task_complete_callback(lambda task, error: done.set())
    runner.start()
    try:
        task = _QuickGpuTask()
        runner.submit(task)
        assert done.wait(5), "the worker died on the admission error"
        assert task.status.value == "completed"
    finally:
        runner.stop()


def test_a_requeued_task_cancelled_by_stop_leaves_no_attempt_count():
    class _Refusing(ResourceArbiter):
        def try_light(self, *args, **kwargs):
            return None

    runner = TaskRunner(
        name="refused-stop", resource_arbiter=_Refusing(_NoCard(), usage=lambda: None)
    )
    runner.VRAM_REQUEUE_BASE_S = 30
    runner.start()
    task = _QuickGpuTask()
    try:
        runner.submit(task)
        assert _until(lambda: task.id in runner._requeued)
        assert task.id in runner._requeue_counts
    finally:
        runner.stop()
    assert task.id not in runner._requeue_counts


def test_a_queued_task_cancelled_after_a_requeue_leaves_no_attempt_count():
    """Back on the queue, then cancelled there (preempted, drained)."""
    runner = TaskRunner(
        name="requeued-cancel", resource_arbiter=ResourceArbiter(_NoCard())
    )
    task = _QuickGpuTask()
    runner._requeue_counts[task.id] = 3
    runner._cancel_queued_task(task, "preempted by test")
    assert task.id not in runner._requeue_counts


@pytest.mark.parametrize(
    ("meanwhile", "stopped"),
    [
        (LeaseState.WAITING, ["preempted by Portrait", "unload"]),
        # Granted or withdrawn while the hold was taken: nothing needs the room.
        (LeaseState.GRANTED, []),
        (LeaseState.RELEASED, []),
    ],
)
def test_pixlstash_yields_only_for_a_lease_that_still_waits(meanwhile, stopped):
    done = []
    lease = SimpleNamespace(id="lease-1", label="Portrait", state=LeaseState.WAITING)

    class _Planner:
        def hold(self, owner, seconds):
            lease.state = meanwhile

        def release(self, owner):
            done.append(f"release {owner}")

    vault = _vault_on(
        SimpleNamespace(
            preempt_gpu=lambda reason: done.append(reason) or [],
            gpu_worker_alive=lambda: False,
        ),
        lambda: done.append("unload"),
        _work_planner=_Planner(),
    )
    vault._release_yield_hold = lambda lease_id: Vault._release_yield_hold(
        vault, lease_id
    )
    Vault._yield_gpu(vault, lease)
    assert [step for step in done if not step.startswith("release")] == stopped
    # The hold ends with the yield it was for, or stays for the lease's grant.
    assert (vault._yield_holds == set()) is (meanwhile is not LeaseState.WAITING)


def test_a_grant_landing_before_the_hold_does_not_leave_the_planner_held():
    """The listener ends the hold between ``_yield_holds.add`` and ``hold``."""
    lease = SimpleNamespace(id="lease-1", label="Portrait", state=LeaseState.WAITING)
    holds = set()

    class _Planner:
        def hold(self, owner, seconds):
            lease.state = LeaseState.GRANTED
            Vault._on_resource_lease(vault, {"change": "granted", "lease_id": owner})
            holds.add(owner)

        def release(self, owner):
            holds.discard(owner)

    vault = SimpleNamespace(
        _task_runner=SimpleNamespace(preempt_gpu=lambda reason: []),
        _closed=False,
        _work_planner=_Planner(),
        _yield_holds=set(),
        notify=lambda *args: None,
    )
    vault._release_yield_hold = lambda lease_id: Vault._release_yield_hold(
        vault, lease_id
    )
    assert Vault._yield_gpu(vault, lease) == []
    assert holds == set(), "the planner stays held for the rest of the session"


class _HeldGpuTask(BaseTask):
    """A batch that ignores cancellation and ends only when released."""

    def __init__(self):
        super().__init__(task_type="CaptionTask")
        self.started = threading.Event()
        self.release = threading.Event()

    @property
    def queue_type(self):
        return QueueType.GPU

    def _run_task(self):
        self.started.set()
        self.release.wait(5)
        return "done"


def _vault_on(task_runner, unload_models, **fields):
    """The slice of a ``Vault`` that unloading and making room read."""
    vault = SimpleNamespace(
        **{
            "_task_runner": task_runner,
            "_closed": False,
            "_work_planner": None,
            "_yield_holds": set(),
            "_keep_models_in_memory": False,
            "_engine": object(),
            "_last_aggressive_unload_at": 0.0,
            "AGGRESSIVE_UNLOAD_INTERVAL": Vault.AGGRESSIVE_UNLOAD_INTERVAL,
            "_aggressive_unload_lock": threading.Lock(),
            "unload_models": unload_models,
            **fields,
        }
    )
    vault._unload_models_on_worker = lambda when=None: Vault._unload_models_on_worker(
        vault, when
    )
    return vault


def _record_thread(into):
    return lambda: into.append(threading.current_thread().name)


# ── device-cache flushes run on the GPU worker (#1775) ─────────────────────
# Unloading ends in ``torch.mps.empty_cache()`` on Metal, which kills the
# process when another thread runs a model at that moment. So every unload is
# a task on the GPU worker, behind the batch in flight, never beside it.


def test_making_room_unloads_on_the_gpu_worker_once_the_batch_ends(runner, monkeypatch):
    """The arbiter waits briefly; the unload lands after the batch, not under it."""
    monkeypatch.setattr("pixlstash.vault.YIELD_WAIT_S", 0.2)
    unloaded = []
    batch = _HeldGpuTask()
    runner.runner.submit(batch)
    assert batch.started.wait(5)
    lease = SimpleNamespace(id="lease-1", label="Portrait", state=LeaseState.WAITING)
    vault = _vault_on(runner.runner, _record_thread(unloaded))

    began = time.monotonic()
    Vault._yield_gpu(vault, lease)
    assert time.monotonic() - began < 2, "the arbiter's thread waited out the batch"
    assert unloaded == [], "the models were unloaded under the running batch"

    batch.release.set()
    assert _until(lambda: unloaded), "the models were never unloaded"
    assert unloaded == ["preempt-test-gpu"]


def test_a_lease_granted_during_the_wait_unloads_nothing(runner, monkeypatch):
    """The room is there; unloading now would only cost the next batch a reload."""
    monkeypatch.setattr("pixlstash.vault.YIELD_WAIT_S", 0.1)
    unloaded = []
    batch = _HeldGpuTask()
    runner.runner.submit(batch)
    assert batch.started.wait(5)
    lease = SimpleNamespace(id="lease-1", label="Portrait", state=LeaseState.WAITING)
    vault = _vault_on(runner.runner, _record_thread(unloaded))

    Vault._yield_gpu(vault, lease)
    lease.state = LeaseState.GRANTED
    batch.release.set()
    assert _until(lambda: "UnloadModels" in runner.endings)
    assert unloaded == []


def test_the_idle_sweep_unloads_on_the_gpu_worker_once(runner):
    """Reached from a request thread and the event loop: it queues, never flushes.

    Two progress polls at once used to sweep twice; the second one here enters
    while the first is still reading the snapshot.
    """
    unloaded = []
    vault = _vault_on(runner.runner, _record_thread(unloaded))
    reading = threading.Event()

    class _SlowSnapshot(dict):
        def values(self):
            reading.set()
            time.sleep(0.3)
            return super().values()

    first = threading.Thread(
        target=Vault._maybe_aggressive_unload, args=(vault, _SlowSnapshot())
    )
    first.start()
    assert reading.wait(5)
    Vault._maybe_aggressive_unload(vault, {})
    first.join(5)

    assert _until(lambda: unloaded)
    time.sleep(0.2)
    assert unloaded == ["preempt-test-gpu"]


def test_an_unload_queued_before_the_setting_is_switched_back_on_is_skipped(runner):
    """The sweep queues and returns; the owner's later "keep" wins on the worker."""
    unloaded = []
    vault = _vault_on(runner.runner, _record_thread(unloaded))
    vault._task_runner = SimpleNamespace(
        has_active_gpu_tasks=lambda: False,
        gpu_worker_alive=runner.runner.gpu_worker_alive,
        submit=runner.runner.submit,
    )
    batch = _HeldGpuTask()
    runner.runner.submit(batch)
    assert batch.started.wait(5)

    Vault._maybe_aggressive_unload(vault, {})
    vault._keep_models_in_memory = True
    batch.release.set()
    assert _until(lambda: "UnloadModels" in runner.endings)
    assert unloaded == []


def test_the_idle_sweep_runs_with_nothing_polling(monkeypatch, tmp_path):
    """A server nobody has open releases its models too: from start() to
    stop() the vault runs the sweep on its own timer, with the workers'
    progress, and no browser polls it."""
    monkeypatch.setattr(Vault, "AGGRESSIVE_UNLOAD_INTERVAL", 0.05)
    swept = []
    with Vault(image_root=str(tmp_path), disable_background_workers=False) as vault:
        assert vault._task_runner._unload_models == vault._unload_for_waiting_task
        vault.set_keep_models_in_memory(False)
        vault._maybe_aggressive_unload = swept.append
        before = set(threading.enumerate())
        vault.start()
        assert _until(lambda: swept), "nothing ran the idle sweep"
        assert TaskType.TAGGER.value in swept[0], "it swept without progress"
    left = set(threading.enumerate()) - before
    assert "idle-model-release" not in {t.name for t in left}, (
        "the idle timer outlived the vault"
    )


def test_stop_leaves_the_models_to_a_worker_that_outlived_the_wait(monkeypatch):
    """``TaskRunner.stop()`` gives up after 60 s; a flush beside it would crash."""
    released = []
    monkeypatch.setattr(
        "pixlstash.vault.FaceExtractionTask.release_detection_models",
        lambda: released.append("faces"),
    )
    # The CPU copies, which would keep the old library's folder and their RAM.
    for task_class, name in ((TagTask, "tag copy"), (DescriptionTask, "text copy")):
        cpu_copy = SimpleNamespace(close=lambda name=name: released.append(name))
        monkeypatch.setattr(task_class, "_cpu_spillover_engine", cpu_copy)
        monkeypatch.setattr(
            task_class, "_cpu_spillover_last_used_at", time.perf_counter()
        )
    # Never started, the library was opened beside the live one, to move pictures
    # into it or to switch to it: the models belong to the live library's tasks.
    for alive, started in ((True, True), (False, False), (False, True)):
        released.clear()
        vault = MagicMock(
            _changed_tags_flush_timer=None,
            _started=started,
            _task_runner=MagicMock(gpu_worker_alive=lambda alive=alive: alive),
            _engine_build_lock=threading.Lock(),
            _engine=SimpleNamespace(close=lambda: released.append("engine")),
            db=None,
        )
        Vault.stop(vault)
        assert vault._engine is None
        if alive:
            assert released == [], "flushed beside a worker that is still running"
        elif not started:
            assert released == ["engine"], "took the live library's models"
    assert released == ["faces", "tag copy", "text copy", "engine"]


def test_a_task_requeued_as_the_runner_stops_is_cancelled_not_stranded():
    """stop() can drain the queue between _requeue's check and its put."""
    runner = TaskRunner(
        name="requeue-stop",
        resource_arbiter=ResourceArbiter(_NoCard(), usage=lambda: None),
    )
    endings = []
    runner.add_task_complete_callback(lambda task, error: endings.append(error))

    class _StopsOnPut(queue.PriorityQueue):
        def put(self, item, *args, **kwargs):
            runner._stop.set()
            super().put(item, *args, **kwargs)

    work_queue = _StopsOnPut()
    task = _QuickGpuTask()
    runner._requeued[task.id] = (threading.Timer(60, lambda: None), task)
    runner._requeue(task.id, work_queue)
    assert work_queue.empty()
    assert task.status.value == "cancelled"
    assert len(endings) == 1


def test_a_task_nobody_waits_for_any_more_leaves_the_gpu_backoff():
    class _Refusing(ResourceArbiter):
        def try_light(self, *args, **kwargs):
            return None

    runner = TaskRunner(
        name="refused-timeout",
        resource_arbiter=_Refusing(_NoCard(), usage=lambda: None),
    )
    runner.VRAM_REQUEUE_BASE_S = 30
    runner.start()
    task = _QuickGpuTask()
    try:
        with pytest.raises(TimeoutError):
            runner.submit_and_wait(task, timeout_s=0.5)
        assert task.id not in runner._requeued
        assert task.status.value == "cancelled"
    finally:
        runner.stop()


def test_a_requeue_count_past_the_float_limit_gets_the_capped_delay():
    """A task waiting out a long GPU run must not overflow the backoff."""

    class _Refusing(ResourceArbiter):
        def try_light(self, *args, **kwargs):
            return None

    runner = TaskRunner(
        name="requeue-cap", resource_arbiter=_Refusing(_NoCard(), usage=lambda: None)
    )
    task = _QuickGpuTask()
    runner._requeue_counts[task.id] = 1100
    try:
        run_now, lease = runner._admit(task, queue.PriorityQueue())
        assert (run_now, lease) == (False, None)
        timer, _ = runner._requeued[task.id]
        assert timer.interval == runner.VRAM_REQUEUE_MAX_S
    finally:
        runner._take_requeued(task.id)


def test_an_error_while_handling_a_task_does_not_end_the_worker():
    """The GPU worker survives a task whose admission raises, and runs the next."""

    class _RefuseFirst(ResourceArbiter):
        refused = False

        def try_light(self, *args, **kwargs):
            if not self.refused:
                self.refused = True
                return None
            return super().try_light(*args, **kwargs)

    class _BrokenHook(_QuickGpuTask):
        def allow_cpu_spillover(self):
            raise RuntimeError("test-broken-hook")

    runner = TaskRunner(
        name="hook-raises", resource_arbiter=_RefuseFirst(_NoCard(), usage=lambda: None)
    )
    endings = {}
    runner.add_task_complete_callback(
        lambda task, error: endings.__setitem__(task.id, error)
    )
    runner.start()
    try:
        broken = _BrokenHook()
        survivor = _QuickGpuTask()
        runner.submit(broken)
        runner.submit(survivor)
        assert _until(lambda: survivor.id in endings), "the worker died on the error"
        assert runner.gpu_worker_alive()
        assert broken.status.value == "failed"
        assert isinstance(endings[broken.id], RuntimeError)
        assert survivor.status.value == "completed"
    finally:
        runner.stop()


def test_a_lease_that_will_not_release_still_settles_the_task():
    """The completion callbacks release the finder's claims, so they must fire."""

    def _boom():
        raise RuntimeError("test-lease-release-failure")

    class _Granting(ResourceArbiter):
        def try_light(self, *args, **kwargs):
            return SimpleNamespace(on_cpu=False, release=_boom)

    runner = TaskRunner(
        name="release-raises", resource_arbiter=_Granting(_NoCard(), usage=lambda: None)
    )
    done = threading.Event()
    runner.add_task_complete_callback(lambda task, error: done.set())
    runner.start()
    try:
        task = _QuickGpuTask()
        runner.submit(task)
        assert done.wait(5), "the callbacks never fired after the release failed"
        assert task.status.value == "completed"
        assert runner.gpu_worker_alive()
    finally:
        runner.stop()


class _ExitingTask(_QuickGpuTask):
    """Calls ``sys.exit()`` while it works or while it is admitted.

    A user tagger plugin runs in both places: its ``tag_images`` inside the
    task, its ``estimated_vram_mb`` when the runner asks the task how much GPU
    memory it needs.
    """

    def __init__(self, where, exit_args):
        super().__init__()
        self._where = where
        self._exit_args = exit_args

    def estimated_vram_mb(self):
        if self._where == "admission":
            raise SystemExit(*self._exit_args)
        return 0

    def _run_task(self):
        if self._where == "work":
            raise SystemExit(*self._exit_args)
        return "done"


@pytest.mark.parametrize(
    "exit_args, error", [((), "SystemExit"), ((3,), "SystemExit: 3")]
)
@pytest.mark.parametrize("where", ["work", "admission"])
def test_a_task_that_calls_sys_exit_fails_and_its_worker_goes_on(
    where, exit_args, error
):
    runner = TaskRunner(
        name="system-exit",
        resource_arbiter=ResourceArbiter(_NoCard(), usage=lambda: None),
    )
    endings = {}
    runner.add_task_complete_callback(
        lambda task, error: endings.setdefault(task.id, []).append(error)
    )
    runner.start()
    try:
        exiting, after = _ExitingTask(where, exit_args), _QuickGpuTask()
        runner.submit(exiting)
        runner.submit(after)
        assert _until(lambda: after.id in endings), "the GPU worker died with the task"
        assert exiting.status.value == "failed"
        assert len(endings[exiting.id]) == 1
        assert isinstance(endings[exiting.id][0], SystemExit)
        assert exiting.error == error
        assert after.status.value == "completed"
    finally:
        runner.stop()


class _HeldAdmission(ResourceArbiter):
    """Holds the first admission until let through: its task is off the queue
    but not yet registered as running."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.admitting = threading.Event()
        self.let_through = threading.Event()

    def try_light(self, *args, **kwargs):
        if not self.admitting.is_set():
            self.admitting.set()
            assert self.let_through.wait(10)
        return super().try_light(*args, **kwargs)


@pytest.mark.parametrize("cancel", ["cancel_pending_tasks", "preempt_gpu", "stop"])
def test_a_task_cancelled_between_its_queue_and_its_start_never_runs(cancel):
    arbiter = _HeldAdmission(_NoCard(), usage=lambda: None)
    runner = TaskRunner(name="cancel-before-start", resource_arbiter=arbiter)
    endings = []
    runner.add_task_complete_callback(lambda task, error: endings.append(error))
    runner.start()
    task = _QuickGpuTask()
    stopper = threading.Thread(target=runner.stop)
    try:
        runner.submit(task)
        assert arbiter.admitting.wait(5)
        if cancel == "stop":
            stopper.start()
            assert _until(runner._stop.is_set, 5)
        elif cancel == "preempt_gpu":
            runner.preempt_gpu("preempted by ComfyUI 'Portrait'")
        else:
            runner.cancel_pending_tasks()
        arbiter.let_through.set()
        assert _until(lambda: endings)
        assert task.started_at is None, "the cancelled task ran"
        assert task.status.value == "cancelled"
        assert len(endings) == 1 and type(endings[0]) is TaskCancelledError
        if cancel != "stop":
            later = _QuickGpuTask()
            runner.submit(later)
            assert _until(lambda: len(endings) == 2)
            assert later.status.value == "completed", "the next task was refused"
    finally:
        arbiter.let_through.set()
        if stopper.is_alive():
            stopper.join(10)
        runner.stop()


def test_a_refused_task_ends_cancelled_when_its_lease_will_not_release():
    """The finders defer pictures over any other ending, so it must be this one."""

    def _boom():
        raise RuntimeError("test-lease-release-failure")

    class _HeldThenBroken(_HeldAdmission):
        def try_light(self, *args, **kwargs):
            self.admitting.set()
            assert self.let_through.wait(10)
            return SimpleNamespace(on_cpu=False, release=_boom)

    arbiter = _HeldThenBroken(_NoCard(), usage=lambda: None)
    runner = TaskRunner(name="refused-release-raises", resource_arbiter=arbiter)
    endings = []
    runner.add_task_complete_callback(lambda task, error: endings.append(error))
    runner.start()
    try:
        runner.submit(_QuickGpuTask())
        assert arbiter.admitting.wait(5)
        runner.cancel_pending_tasks()
        arbiter.let_through.set()
        assert _until(lambda: endings)
        assert type(endings[0]) is TaskCancelledError, endings
    finally:
        arbiter.let_through.set()
        runner.stop()


class _QuickCpuTaskOnTheCard(_QuickGpuTask):
    """A CPU-queue task that asks for GPU memory, so it runs on the card."""

    @property
    def queue_type(self):
        return QueueType.CPU

    def estimated_vram_mb(self):
        return 512


def test_a_cpu_task_leased_before_a_preempt_is_refused_naming_that_preempt():
    """Granted GPU memory, a CPU-queue task is on the card as soon as it starts:
    a preempt it missed while it was being admitted refuses it, and the refusal
    names that preempt rather than a later one. A task admitted after the
    preempt still runs."""
    arbiter = _HeldAdmission(_OneCard(), usage=lambda: None)
    runner = TaskRunner(name="leased-before-preempt", resource_arbiter=arbiter)
    endings = []
    runner.add_task_complete_callback(lambda task, error: endings.append(error))
    runner.start()
    try:
        task = _QuickCpuTaskOnTheCard()
        runner.submit(task)
        assert arbiter.admitting.wait(5)
        runner.preempt_gpu("preempted by ComfyUI 'First'")
        runner.preempt_gpu("preempted by ComfyUI 'Second'")
        arbiter.let_through.set()
        assert _until(lambda: endings)
        assert task.started_at is None, "the task started on the card"
        assert type(endings[0]) is TaskCancelledError
        assert "'First'" in str(endings[0]), endings[0]

        later = _QuickCpuTaskOnTheCard()
        runner.submit(later)
        assert _until(lambda: len(endings) == 2)
        assert later.status.value == "completed", "a task after the preempt was refused"
    finally:
        arbiter.let_through.set()
        runner.stop()


def test_a_task_preempted_while_refused_is_cancelled_without_its_backoff():
    """A task whose preempt lands while the arbiter refuses it is cancelled at
    once, not after waiting out a backoff it can never run after."""

    class _HeldThenRefused(_HeldAdmission):
        def try_light(self, *args, **kwargs):
            self.admitting.set()
            assert self.let_through.wait(10)
            return None

    arbiter = _HeldThenRefused(_NoCard(), usage=lambda: None)
    runner = TaskRunner(name="refused-then-preempted", resource_arbiter=arbiter)
    runner.VRAM_REQUEUE_BASE_S = 60.0
    endings = []
    runner.add_task_complete_callback(lambda task, error: endings.append(error))
    runner.start()
    try:
        task = _QuickGpuTask()
        runner.submit(task)
        assert arbiter.admitting.wait(5)
        runner.preempt_gpu("preempted by ComfyUI 'Portrait'")
        arbiter.let_through.set()
        assert _until(lambda: endings, 5), "the task waited out its backoff"
        assert type(endings[0]) is TaskCancelledError
        assert task.status.value == "cancelled"
        assert not runner._requeued
        assert task.id not in runner._requeue_counts
    finally:
        arbiter.let_through.set()
        runner.stop()


# ── a task that waits for memory PixlStash's own idle models hold ───────────


class _FullCard(_OneCard):
    """A 4 GB card that PixlStash's idle models fill until they are unloaded."""

    def __init__(self, free_after=3500):
        self.free_mb, self._free_after = 600, free_after
        self._last_read = None
        self.unloads = 0
        self.can_unload = True

    def devices(self, max_age_s=1.0, strict=False):
        if self._last_read is None or max_age_s == 0:
            self._last_read = self.free_mb
        free = self._last_read
        return [DeviceReading(self.CARD, "Test GPU", 4096, 4096 - free, free, True)]

    def unload(self):
        self.unloads += self.can_unload
        if self.can_unload:
            self.free_mb = self._free_after
        return self.can_unload


class _NeedsMemory(_QuickGpuTask):
    """Needs its model's memory, and has no way to run on the CPU."""

    def __init__(self, need_mb=1150, name="TagTask", priority=TaskPriority.MEDIUM):
        super().__init__()
        self._need_mb = need_mb
        self.type = name
        self._priority = priority
        self.on_cpu = False

    @property
    def priority(self):
        return self._priority

    def estimated_vram_mb(self):
        return self._need_mb


class _NeedsMemoryOnTheCpuQueue(_NeedsMemory):
    @property
    def queue_type(self):
        return QueueType.CPU


class _NeedsMemoryOrTheCpu(_NeedsMemory):
    def allow_cpu_spillover(self):
        return True

    def enable_cpu_spillover(self):
        self.on_cpu = True


@pytest.fixture
def full_card():
    """A started runner on that card, and what its tasks ended with."""
    card = _FullCard()
    arbiter = ResourceArbiter(card, usage=lambda: None)
    runner = TaskRunner(
        name="full-card", resource_arbiter=arbiter, unload_models=card.unload
    )
    runner.VRAM_REQUEUE_BASE_S = runner.VRAM_REQUEUE_MAX_S = 0.01
    done, leases = [], []
    runner.add_task_complete_callback(lambda task, error: done.append(task))
    runner.start()

    def attempts(task, count=12):
        return _until(lambda: runner._requeue_counts.get(task.id, 0) >= count)

    yield SimpleNamespace(
        card=card,
        arbiter=arbiter,
        runner=runner,
        done=done,
        attempts=attempts,
        leases=leases,
    )
    runner.stop()
    for lease in leases:
        lease.release()
    assert _until(lambda: arbiter._thread is None), "the arbiter's thread lives on"


def _lines_about_room(caplog):
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelname == "INFO"
        and ("waits for GPU memory" in record.getMessage() or "make room" in record.msg)
    ]


def test_a_task_waiting_for_memory_our_idle_models_hold_has_them_unloaded(
    full_card, caplog
):
    """Nothing else unloads them while other tasks run, so it waited for ever:
    on a 4 GB card the search texts were only computed after a restart."""
    caplog.set_level("INFO", logger="pixlstash.task_runner")
    task = _NeedsMemory()
    full_card.runner.submit(task)
    assert _until(lambda: full_card.done, 10), "the task never got the memory"

    assert task.status.value == "completed"
    assert full_card.card.unloads == 1
    assert _lines_about_room(caplog) == [
        f"Task {task.id} (TagTask) waits for GPU memory (1150 MB): "
        "needs 1150 MB, 0 MB free",
        "Unloaded PixlStash's models to make room for task "
        f"{task.id} (TagTask): it starts now",
    ]


def test_a_task_is_charged_its_load_again_after_the_unload(full_card):
    """The unload took the task's own model too, so it needs more than before."""
    task = _NeedsMemory()
    task.estimated_vram_mb = lambda: 3000 if full_card.card.unloads else 64
    full_card.runner.submit(task)
    assert full_card.attempts(task)
    assert not full_card.done, "it was let in for less than it now takes"


def test_a_task_that_could_run_on_the_cpu_stays_on_the_gpu_after_an_unload(
    full_card, caplog
):
    """On the CPU a batch takes up to a minute, and the models reload in seconds."""
    caplog.set_level("INFO", logger="pixlstash.task_runner")
    first, second = _NeedsMemoryOrTheCpu(), _NeedsMemoryOrTheCpu()
    full_card.runner.submit(first)
    assert _until(lambda: full_card.done, 10)
    # Room is made again at once when the next model needs it.
    full_card.card.free_mb = 600
    full_card.card.devices(max_age_s=0)
    full_card.runner.submit(second)
    assert _until(lambda: len(full_card.done) == 2, 10)

    assert full_card.card.unloads == 2
    assert not (first.on_cpu or second.on_cpu)
    assert not any("waits" in line for line in _lines_about_room(caplog))


def test_unloads_that_do_not_help_stop_for_a_long_time(full_card, caplog):
    """Another program holds the memory after two in a row. After one, it can be
    a model that a new task loaded again. A task that needs less still gets its
    memory from our own models, and says nothing about one that needs more."""
    caplog.set_level("INFO", logger="pixlstash.task_runner")
    card, runner = full_card.card, full_card.runner
    card._free_after = 1700

    def run(task):
        card.free_mb = 600
        card.devices(max_age_s=0)
        runner.submit(task)
        assert _until(lambda: task in full_card.done, 10)

    moved = _NeedsMemoryOrTheCpu()
    run(moved)
    assert moved.on_cpu
    run(_NeedsMemory(500))
    assert card.unloads == 2

    card.free_mb = 600
    card.devices(max_age_s=0)
    waits = _NeedsMemory()
    began = time.monotonic()
    runner.submit(waits)
    assert full_card.attempts(waits)
    assert card.unloads == 3, "the second unload in vain did not start the pause"
    assert runner._no_unload[0] - began >= 600
    said = [line for line in _lines_about_room(caplog) if waits.id in line]
    assert ["waits" in line for line in said] == [True, False], said

    run(_NeedsMemory(500))
    assert card.unloads == 4


def test_the_pause_after_unloads_that_did_not_help_ends(full_card):
    """The other program can close, and then an unload makes the room."""
    card, runner = full_card.card, full_card.runner
    runner.VRAM_UNLOAD_PAUSE_S = 0.2
    card._free_after = 1700
    task = _NeedsMemory()
    runner.submit(task)
    assert _until(lambda: runner._no_unload[0], 10), "the pause never began"
    card._free_after = 3500
    assert _until(lambda: full_card.done, 10), "the pause never ended"
    assert runner._no_unload == (0.0, math.inf), "the next one in vain is a first"


@pytest.mark.parametrize(
    ("need_mb", "priority", "order"),
    [
        # It uses the loaded models: they are not idle.
        (0, TaskPriority.MEDIUM, ["Loaded", "Caption"]),
        # Less urgent, or as short of memory: it does not hold up the caption.
        (0, TaskPriority.LOW, ["Caption", "Loaded"]),
        (1150, TaskPriority.MEDIUM, ["Caption", "Loaded"]),
        # It never runs.
        (9000, TaskPriority.MEDIUM, ["Caption"]),
        # A plugin that cannot say what it needs is not the caption's fault.
        (None, TaskPriority.MEDIUM, ["Loaded", "Caption"]),
    ],
)
def test_models_that_queued_work_uses_are_not_unloaded_before_it_ran(
    full_card, need_mb, priority, order
):
    """Unloaded for each batch in turn, two models would load all the time."""
    # A backoff would leave the GPU idle once the other work ran.
    full_card.runner.VRAM_REQUEUE_BASE_S = full_card.runner.VRAM_REQUEUE_MAX_S = 60
    full_card.runner.VRAM_OTHERS_FIRST = 10**9
    held = _HeldGpuTask()
    full_card.runner.submit(held)
    assert held.started.wait(5)
    caption = _NeedsMemoryOrTheCpu(1150, "Caption")
    full_card.runner.submit(caption)
    full_card.runner.submit(_NeedsMemory(need_mb, "Loaded", priority))
    held.release.set()
    assert _until(lambda: len(full_card.done) > len(order), 10)
    assert [task.type for task in full_card.done[1:]] == order
    assert full_card.card.unloads == 1
    assert not caption.on_cpu


@pytest.mark.parametrize("kinds", [("Tag", "Embedding"), ("Tag", "Embedding", "Face")])
def test_kinds_of_task_that_never_run_out_take_turns(full_card, kinds):
    """Tagging a whole library would hold up every search text for hours, and
    two models unloaded for each other's batches would load all the time."""
    runner, card, loaded = full_card.runner, full_card.card, []

    class _NeedsItsModel(_NeedsMemory):
        def estimated_vram_mb(self):
            return 0 if card.free_mb == 600 and loaded == [self.type] else 1150

        def _run_task(self):
            loaded[:] = [self.type]
            card.free_mb = 600
            card.devices(max_age_s=0)

    def another(task, _error):
        if len(full_card.done) < 300:
            runner.submit(_NeedsItsModel(name=task.type))

    runner.add_task_complete_callback(another)
    card.free_mb = 3500
    for kind in kinds:
        runner.submit(_NeedsItsModel(name=kind))
    assert _until(lambda: len(full_card.done) >= 300, 20)
    ran = Counter(task.type for task in full_card.done[:300])
    assert min(ran[kind] for kind in kinds) >= 50
    assert card.unloads <= 40


def _limit_taken(full_card):
    full_card.card.free_mb = 4000
    full_card.arbiter.set_pixlstash_cap_gb(2)
    full_card.leases.append(
        full_card.arbiter.try_light("Search", need_mb=1500, urgent=True)
    )
    assert full_card.leases[0]


def _another_tenant_holds_the_card(full_card):
    full_card.card.free_mb = 4000
    lease = full_card.arbiter.request(
        Tenant.AITOOLKIT, "train", device=_OneCard.CARD, kind=LeaseKind.EXCLUSIVE
    )
    full_card.leases.append(lease)
    assert lease.state is LeaseState.GRANTED
    full_card.card.free_mb = 600


def _another_tenant_waits(full_card):
    lease = full_card.arbiter.request(
        Tenant.AITOOLKIT, "train", device=_OneCard.CARD, need_mb=2500
    )
    full_card.leases.append(lease)
    assert lease.state is LeaseState.WAITING


def _cuda_is_suspended(full_card):
    full_card.arbiter._checkpoint = SimpleNamespace(suspended=lambda: True)


def _a_cpu_queue_task_is_on_the_card(full_card):
    full_card.runner._leased_on_gpu.add("ocr-1")


def _a_search_is_encoding(full_card):
    full_card.card.can_unload = False


@pytest.mark.parametrize(
    "scene",
    [
        _limit_taken,
        _another_tenant_holds_the_card,
        _another_tenant_waits,
        _cuda_is_suspended,
        _a_cpu_queue_task_is_on_the_card,
        _a_search_is_encoding,
    ],
)
def test_models_stay_loaded_when_unloading_cannot_help_or_is_not_safe(full_card, scene):
    scene(full_card)
    task = _NeedsMemory()
    full_card.runner.submit(task)
    assert full_card.attempts(task)
    assert full_card.card.unloads == 0
    assert full_card.runner._no_unload == (0.0, math.inf), "it counted as in vain"


@pytest.mark.parametrize(
    "task",
    # The CPU worker may not touch the models: the GPU worker can be using them.
    [_NeedsMemory(3500), _NeedsMemoryOnTheCpuQueue()],
)
def test_models_stay_loaded_for_a_task_the_unload_is_not_for(full_card, task, caplog):
    caplog.set_level("INFO", logger="pixlstash.task_runner")
    full_card.runner.submit(task)
    assert full_card.attempts(task)
    assert full_card.card.unloads == 0


@pytest.mark.parametrize("encoding", [False, True])
def test_the_vault_unloads_for_a_waiting_task_unless_a_search_encodes(encoding):
    """``keep_models_in_memory`` does not stop it: the task would wait for ever."""
    unloaded = []
    engine = InferenceEngine.__new__(InferenceEngine)
    engine._query_lock = threading.Lock()
    vault = _vault_on(
        None, lambda: unloaded.append(1), _engine=engine, _keep_models_in_memory=True
    )
    release, held = threading.Event(), threading.Event()

    def encode():
        with engine._query_lock:
            held.set()
            release.wait(5)

    search = threading.Thread(target=encode)
    if encoding:
        search.start()
        assert held.wait(5)
    try:
        assert Vault._unload_for_waiting_task(vault) is not encoding
        assert unloaded == ([] if encoding else [1])
        assert engine._query_lock.locked() is encoding, "the next search would wait"
    finally:
        release.set()
        if encoding:
            search.join()

    vault._closed = True
    assert Vault._unload_for_waiting_task(vault) is False
