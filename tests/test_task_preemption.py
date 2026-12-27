"""PixlStash's GPU work, stopped to make room for heavy work, loses nothing.

The way this loses data silently is the finders' deferral path: a finder that
sees a task end in any error other than ``TaskCancelledError`` defers its
pictures for the rest of the session (``MissingOcrFinder``,
``MissingPromptMatchFinder``). So every preempted task, running or queued,
must end as exactly ``TaskCancelledError``, whatever it raised on the way out.

A real ``TaskRunner`` with plain fake tasks: no ``Server``, nothing to load.
"""

import queue
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from pixlstash.db_models import Picture
from pixlstash.inference.engine import InferenceEngine
from pixlstash.inference.workflows.description import DescriptionWorkflow
from pixlstash.resources import ledger
from pixlstash.resources.arbiter import LeaseState, ResourceArbiter
from pixlstash.resources.ledger import DeviceReading
from pixlstash.tagger_plugins import registry
from pixlstash.task_runner import TaskCancelledError, TaskRunner
from pixlstash.tasks.base_task import BaseTask, QueueType, TaskPriority, TaskStatus
from pixlstash.tasks.description_task import DescriptionTask
from pixlstash.tasks.device_release_task import DeviceReleaseTask
from pixlstash.tasks.missing_ocr_finder import MissingOcrFinder
from pixlstash.tasks.tag_task import TagTask
from pixlstash.tasks.task_type import TaskType
from pixlstash.utils.unprocessable_image_registry import UnprocessableImageRegistry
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


def _started_vault(**fields):
    """The slice of a running ``Vault`` that ``stop`` reads."""
    return SimpleNamespace(
        **{
            "_changed_tags_notify_lock": threading.Lock(),
            "_changed_tags_flush_timer": None,
            "_changed_tags_pending_ids": set(),
            "_started": True,
            "_idle_release_stop": threading.Event(),
            "_idle_release_thread": SimpleNamespace(join=lambda timeout: None),
            "training_service": None,
            "_ref_folder_watcher": None,
            "_model_folder_watcher": None,
            "_work_planner": None,
            "_arbiter": ResourceArbiter(_NoCard(), usage=lambda: None),
            "_yield_gpu": None,
            "_on_resource_lease": None,
            "_task_runner": SimpleNamespace(
                stop=lambda: None, gpu_worker_alive=lambda: False
            ),
            "_engine_build_lock": threading.Lock(),
            "_disable_background_workers": False,
            "_engine": None,
            "db": None,
            **fields,
        }
    )


def test_stop_leaves_the_models_to_a_worker_that_outlived_the_wait(monkeypatch):
    """``TaskRunner.stop()`` gives up after 60 s; a flush beside it would crash."""
    released = []
    monkeypatch.setattr(
        "pixlstash.vault.FaceExtractionTask.release_detection_models",
        lambda: released.append("faces"),
    )
    for cls in (TagTask, DescriptionTask):
        copy = SimpleNamespace(close=lambda name=cls.__name__: released.append(name))
        monkeypatch.setattr(cls, "_cpu_spillover_engine", copy)
    for alive in (True, False):
        vault = _started_vault(
            _task_runner=SimpleNamespace(
                stop=lambda: None, gpu_worker_alive=lambda alive=alive: alive
            ),
            _engine=SimpleNamespace(close=lambda: released.append("engine")),
        )
        Vault.stop(vault)
        assert vault._engine is None
        if alive:
            assert released == [], "flushed beside a worker that is still running"
    assert released == ["faces", "TagTask", "DescriptionTask", "engine"], (
        "a stopped runner releases them all"
    )


# ── the CPU copy of a tagger or captioner the GPU had no room for ──────────
# It is loaded once for a run of spilled batches, and the vault frees it.


class _CpuEngine:
    """The CPU copy, and the workflow it runs: a batch takes a minute."""

    is_pixlstash_tagger_enabled = False
    tagger_settings = {"active_description_plugin": "example"}
    undesired_tags = ()

    def __init__(self, clock):
        self.tagging_workflow = self.description_workflow = self
        self.clock = clock
        self.in_batch = threading.Event()
        self.go_on = threading.Event()
        self.go_on.set()
        self.closed_on = []

    def _run_batch(self, *_args, **_kwargs):
        self.in_batch.set()
        self.go_on.wait(5)
        self.clock.now += 60
        return {}

    tag_images = generate_batch = _run_batch

    def close(self):
        _record_thread(self.closed_on)()

    def active_plugin_name(self, engine_override=None):
        return "example"

    def whole_face_crop(self):
        return False

    def full_pass_input(self, image, engine_override=None):
        return None

    def active_model_version(self, engine_override=None):
        return None

    def pixlstash_tagger_image_size_quality_crop(self):
        return 32

    def set_tagger_settings(self, settings):
        pass

    def set_undesired_tags(self, tags):
        pass

    def ensure_active_plugin_ready(self, engine_override=None):
        pass

    def estimated_incremental_vram_mb(self, count):
        return 0

    estimate_vram_mb = estimated_incremental_vram_mb


@pytest.fixture(params=[TagTask, DescriptionTask], ids=lambda cls: cls.__name__)
def spilling(request, monkeypatch):
    """A runner on a full GPU, so every batch of the task class spills."""

    class _FullCard(ResourceArbiter):
        def try_light(self, *args, **kwargs):
            return None

    task_cls = request.param
    clock = SimpleNamespace(now=1000.0)
    loaded = []

    def load(**_kwargs):
        loaded.append(_CpuEngine(clock))
        return loaded[-1]

    module = sys.modules[task_cls.__module__]
    monkeypatch.setattr(module, "time", SimpleNamespace(perf_counter=lambda: clock.now))
    monkeypatch.setattr(
        registry,
        "get_tagger_plugin_manager",
        # A plugin nobody knows may always spill.
        lambda: SimpleNamespace(get_plugin=lambda name: None),
    )
    monkeypatch.setattr(module, "locked_picture_ids", lambda *args: set())
    monkeypatch.setattr(InferenceEngine, "create", staticmethod(load))
    for cls in (TagTask, DescriptionTask):
        monkeypatch.setattr(cls, "_cpu_spillover_engine", None)
        monkeypatch.setattr(cls, "_cpu_spillover_last_used_at", 0.0)
    db = SimpleNamespace(
        image_root=None,
        run_task=lambda *args, **kwargs: [],
        run_immediate_read_task=lambda *args, **kwargs: {},
        unprocessable_images=UnprocessableImageRegistry(),
    )
    runner = TaskRunner(
        name="spill-test",
        resource_arbiter=_FullCard(_NoCard(), usage=lambda: None),
    )

    def submit():
        picture = Picture(id=1, file_path="/nonexistent/example.png")
        task = task_cls(db, _CpuEngine(clock), [picture])
        runner.submit(task)
        return task

    def run_batch():
        task = submit()
        assert task._done_event.wait(30)
        assert task.status is TaskStatus.COMPLETED, task.error

    def idle_timer_tick():
        """One turn of the vault's timer, with "keep models in memory" on."""
        turns = iter([False, True])
        vault = _vault_on(
            runner,
            None,
            _keep_models_in_memory=True,
            _idle_release_stop=SimpleNamespace(wait=lambda _s: next(turns)),
        )
        vault._queue_idle_cpu_spillover_release = lambda: (
            Vault._queue_idle_cpu_spillover_release(vault)
        )
        Vault._idle_release_loop(vault)

    def drain():
        """Wait for everything queued on the GPU worker so far."""
        last = DeviceReleaseTask("Drain", lambda: None, cpu_only=True)
        runner.submit(last)
        assert last.wait(30)

    runner.start()
    yield SimpleNamespace(
        clock=clock,
        loaded=loaded,
        runner=runner,
        submit=submit,
        run_batch=run_batch,
        idle_timer_tick=idle_timer_tick,
        drain=drain,
    )
    for engine in loaded:
        engine.go_on.set()
    runner.stop()


def test_long_spilled_batches_share_one_cpu_copy(spilling):
    """Each batch is longer than the time after which a copy counts as idle,
    and so is the wait between them."""
    spilling.run_batch()
    spilling.clock.now += 60
    spilling.run_batch()
    assert len(spilling.loaded) == 1, "the second batch loaded the model again"
    assert spilling.loaded[0].closed_on == []


@pytest.mark.parametrize(
    "total_mb, may_spill, closes, runs",
    [
        pytest.param(9_000, True, True, True, id="room for one"),
        pytest.param(7_000, True, True, False, id="room for none"),
        pytest.param(9_000, False, False, False, id="never spills"),
        pytest.param(20_000, True, False, True, id="room for all"),
    ],
)
def test_a_spill_with_no_free_ram_closes_the_kept_copies_first(
    spilling, monkeypatch, total_mb, may_spill, closes, runs
):
    """Each copy and the next load take 3000 MB. The tagger's copy goes for a
    captioner too, and nothing is closed for a plugin that never spills."""
    spilling.run_batch()
    kept = [spilling.loaded[0], _CpuEngine(spilling.clock)]
    for cls in (TagTask, DescriptionTask):
        if cls._cpu_spillover_engine is None:
            monkeypatch.setattr(cls, "_cpu_spillover_engine", kept[1])
    plugin = SimpleNamespace(
        cpu_spillover=may_spill,
        default_params=dict,
        estimated_cpu_ram_mb=lambda params: 3_000,
    )
    monkeypatch.setattr(
        registry,
        "get_tagger_plugin_manager",
        lambda: SimpleNamespace(get_plugin=lambda name: plugin),
    )
    monkeypatch.setattr(
        ledger,
        "ram",
        lambda: {
            "total_mb": total_mb,
            "available_mb": total_mb - 3_000 * sum(not e.closed_on for e in kept),
        },
    )

    batch = spilling.submit()
    assert _until(
        lambda: batch._done_event.is_set() or batch.id in spilling.runner._requeued
    )
    assert [bool(engine.closed_on) for engine in kept] == [closes, closes]
    assert batch._done_event.is_set() is runs


def test_the_idle_timer_frees_the_cpu_copy_once_no_batch_uses_it(spilling):
    """With "keep models in memory" on too, and while the GPU is refused."""
    spilling.run_batch()
    engine = spilling.loaded[0]
    spilling.idle_timer_tick()
    spilling.drain()
    assert engine.closed_on == [], "freed between two batches"

    spilling.clock.now += 60
    spilling.idle_timer_tick()
    spilling.drain()
    assert engine.closed_on == ["spill-test-gpu"]
    spilling.run_batch()
    assert len(spilling.loaded) == 2, "the next batch ran on the closed copy"


def test_the_idle_timer_leaves_a_cpu_copy_in_use(spilling):
    spilling.run_batch()
    engine = spilling.loaded[0]
    engine.in_batch.clear()
    engine.go_on.clear()
    batch = spilling.submit()
    assert engine.in_batch.wait(5)
    spilling.clock.now += 60

    spilling.idle_timer_tick()
    assert engine.closed_on == [], "closed under the batch that runs on it"
    engine.go_on.set()
    assert batch._done_event.wait(30)
    spilling.drain()
    assert engine.closed_on == [], "closed as its batch ended"


def test_unloading_the_models_frees_the_cpu_copy(spilling, monkeypatch):
    """Whatever its age: the owner, or another tenant, asked for the memory."""
    for release in (
        "unload_loaded_tagger_plugins",
        "FaceExtractionTask.release_detection_models",
        "ImageEmbeddingTask.release_models",
    ):
        monkeypatch.setattr(f"pixlstash.vault.{release}", lambda: None)
    spilling.run_batch()
    Vault.unload_models(
        SimpleNamespace(_engine=SimpleNamespace(aggressive_unload=lambda: None))
    )
    assert len(spilling.loaded[0].closed_on) == 1


def test_closing_a_vault_that_never_started_leaves_a_cpu_copy_in_use(
    spilling, tmp_path
):
    """A failed library switch closes the new vault, which no worker ever used,
    while the old library's worker may still run a batch on the copy."""
    spilling.run_batch()
    engine = spilling.loaded[0]
    engine.in_batch.clear()
    engine.go_on.clear()
    batch = spilling.submit()
    assert engine.in_batch.wait(5)

    Vault(image_root=str(tmp_path), disable_background_workers=False).close()
    assert engine.closed_on == [], "closed under the batch that runs on it"
    engine.go_on.set()
    assert batch._done_event.wait(30)


def test_a_captioner_kept_past_a_library_switch_reads_the_new_folder(
    monkeypatch, tmp_path
):
    """``Vault.stop`` leaves the copy open when the GPU worker outlived the wait
    or CUDA is suspended, and the next library's batch then runs on it."""
    loaded, folders = [], []

    def load(image_root, **_kwargs):
        loaded.append(InferenceEngine("cpu", *[None] * 7, image_root=image_root))
        return loaded[-1]

    def caption(workflow, *_args, **_kwargs):
        folders.append(workflow._image_root)
        return {}

    monkeypatch.setattr(InferenceEngine, "create", staticmethod(load))
    monkeypatch.setattr(DescriptionWorkflow, "generate_batch", caption)
    monkeypatch.setattr(DescriptionTask, "_cpu_spillover_engine", None)
    monkeypatch.setattr("pixlstash.vault.cuda_checkpoint.suspended", lambda: True)
    roots = [str(tmp_path / "old"), str(tmp_path / "new")]
    for root in roots:
        db = SimpleNamespace(
            image_root=root,
            run_task=lambda *args, **kwargs: [],
            run_immediate_read_task=lambda *args, **kwargs: set(),
            unprocessable_images=UnprocessableImageRegistry(),
        )
        picture = Picture(id=1, file_path="example.png")
        task = DescriptionTask(db, SimpleNamespace(tagger_settings={}), [picture])
        task.enable_cpu_spillover()
        task.run()
        assert task.status is TaskStatus.COMPLETED, task.error
        Vault.stop(_started_vault())
    assert len(loaded) == 1, "the switch did not keep the copy"
    assert folders == roots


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
