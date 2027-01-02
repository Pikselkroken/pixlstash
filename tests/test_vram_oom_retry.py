"""GPU out-of-memory handling: retry the batch, say so, change nothing.

The failure this pins is a user plugin whose model load OOMs because something
else (a ComfyUI run, a second model) is holding the card. That used to lose the
whole batch on the first try - and, for descriptions, clear the caption of every
picture in it. See ``BaseTask.run`` and ``DescriptionTask``.

No ``Server`` here on purpose: every piece under test is reachable with plain
fakes, and standing an environment up would cost ~1.35 s per test for nothing.
"""

import asyncio
import os
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest
from onnxruntime.capi.onnxruntime_pybind11_state import (
    RuntimeException as OrtRuntimeException,
)
from PIL import Image

from pixlstash.event_types import EventType
from pixlstash import task_runner as task_runner_module
from pixlstash.resources import ledger as ledger_module
from pixlstash.resources.ledger import Ledger
from pixlstash.task_runner import TaskRunner
from pixlstash.tasks.base_task import (
    BaseTask,
    QueueType,
    TaskCancelledError,
    TaskStatus,
)
from pixlstash.tagger_plugins.joycaption import JoyCaptionPlugin
from pixlstash.tagger_plugins.wd14 import WD14Service
from pixlstash.tasks import model_file_watch
from pixlstash.tasks.description_task import DescriptionTask
from pixlstash.tasks.missing_description_finder import MissingDescriptionFinder
from pixlstash.tasks.missing_drawn_face_finder import MissingDrawnFaceFinder
from pixlstash.tasks.missing_face_extraction_finder import MissingFaceExtractionFinder
from pixlstash.tasks.missing_face_model_refresh_finder import (
    MissingFaceModelRefreshFinder,
)
from pixlstash.tasks.missing_image_embedding_finder import MissingImageEmbeddingFinder
from pixlstash.tasks.missing_tag_finder import MissingTagFinder
from pixlstash.tasks.missing_tag_prediction_finder import MissingTagPredictionFinder
from pixlstash.utils.vram_utils import is_vram_oom
from pixlstash.ws.broadcaster import WsBroadcasterMixin


class _FakeOom(RuntimeError):
    """Stands in for ``torch.OutOfMemoryError``.

    Deliberately not a torch type: a plugin may run its model through a runtime
    that raises its own class, and the message is what identifies those.
    """

    def __init__(self):
        super().__init__("CUDA out of memory. Tried to allocate 24.00 MiB.")


class _OomTask(BaseTask):
    """Fails with an OOM for the first *fail_times* attempts."""

    def __init__(self, fail_times: int):
        super().__init__(task_type="OomTask")
        self._fail_times = fail_times
        self.attempts = 0

    @property
    def queue_type(self) -> QueueType:
        return QueueType.GPU

    def _run_task(self):
        self.attempts += 1
        if self.attempts <= self._fail_times:
            raise _FakeOom()
        return "done"


def test_is_vram_oom_reads_the_message_when_the_type_is_not_from_torch():
    assert is_vram_oom(_FakeOom())
    assert not is_vram_oom(RuntimeError("model file is corrupt"))
    assert not is_vram_oom(FileNotFoundError("no such file"))


def test_is_vram_oom_ignores_an_out_of_memory_that_is_not_the_gpus():
    # SQLITE_NOMEM says "out of memory" too, and its task must not be re-run.
    assert not is_vram_oom(RuntimeError("out of memory"))
    assert not is_vram_oom(MemoryError("Unable to allocate 4.00 GiB for an array"))


def test_is_vram_oom_recognises_onnx_runtimes_full_arena():
    """ORT says neither "out of memory" nor a device word; this is the message
    a full card produced on 2026-08-27 with an LLM holding the VRAM."""
    assert is_vram_oom(
        RuntimeError(
            "[ONNXRuntimeError] : 1 : FAIL : Non-zero status code returned while "
            "running Conv node. Name:'Conv_3' Status Message: bfc_arena.cc:359 "
            "void* onnxruntime::BFCArena::AllocateRawInternal(size_t, bool, "
            "onnxruntime::Stream*) Failed to allocate memory for requested "
            "buffer of size 90063104"
        )
    )


def test_is_vram_oom_recognises_onnx_runtimes_arena_limit():
    """The session's own ``gpu_mem_limit`` refusing a batch (#3272)."""
    assert is_vram_oom(
        RuntimeError(
            "[ONNXRuntimeError] : 6 : RUNTIME_EXCEPTION : Non-zero status code "
            "returned while running MatMul node. Status Message: bfc_arena.cc:359 "
            "void* onnxruntime::BFCArena::AllocateRawInternal(size_t, bool, "
            "onnxruntime::Stream*) Available memory of 2132754688 is smaller "
            "than requested bytes of 4303360000"
        )
    )


def test_is_vram_oom_looks_through_a_plugin_wrapper():
    # `raise RuntimeError(...) from oom` is how a plugin reports one.
    wrapper = RuntimeError("plugin 'example-plugin' failed to load its model")
    wrapper.__cause__ = _FakeOom()
    assert is_vram_oom(wrapper)


def test_a_cpu_queue_task_is_never_retried():
    class _CpuOomTask(_OomTask):
        @property
        def queue_type(self) -> QueueType:
            return QueueType.CPU

    task = _CpuOomTask(fail_times=99)
    with pytest.raises(_FakeOom):
        task.run(on_vram_oom=lambda *_: pytest.fail("CPU-queue work is not re-run"))
    # Import and purge tasks live on the CPU queue and move real files; a blind
    # second pass over one is not a retry, it is a second effect.
    assert task.attempts == 1


def test_a_transient_oom_is_retried_and_the_batch_survives():
    task = _OomTask(fail_times=2)
    reported = []

    assert task.run(on_vram_oom=lambda t, attempt, exc: reported.append(attempt)) == (
        "done"
    )

    assert task.attempts == 3
    assert task.status == TaskStatus.COMPLETED
    # Reported between attempts only - never after the one that succeeded.
    assert reported == [1, 2]


def test_a_permanent_oom_fails_after_three_attempts():
    task = _OomTask(fail_times=99)
    reported = []

    with pytest.raises(_FakeOom):
        task.run(on_vram_oom=lambda t, attempt, exc: reported.append(attempt))

    assert task.attempts == BaseTask.VRAM_OOM_ATTEMPTS == 3
    assert task.status == TaskStatus.FAILED
    assert task.vram_oom_attempts == 3
    # The last attempt does not announce a retry it is not going to make; the
    # runner announces the give-up instead (test below).
    assert reported == [1, 2]
    # Settled exactly once, at the end: a `submit_and_wait` caller must not be
    # woken by a failed attempt that is about to be retried.
    assert task._done_event.is_set()


def test_a_non_oom_failure_is_not_retried():
    class _BrokenTask(BaseTask):
        def __init__(self):
            super().__init__(task_type="BrokenTask")
            self.attempts = 0

        def _run_task(self):
            self.attempts += 1
            raise RuntimeError("model file is corrupt")

    task = _BrokenTask()
    with pytest.raises(RuntimeError):
        task.run(on_vram_oom=lambda *_: pytest.fail("must not retry a real failure"))
    assert task.attempts == 1
    assert task.vram_oom_attempts == 0


def _run_through_the_worker(task, monkeypatch):
    """Submit *task* to a real ``TaskRunner`` and return the events it emitted.

    Through the worker on purpose: everything the SPA ever sees is produced by
    ``TaskRunner._run``, so a test that calls ``task.run()`` by hand can pass
    with the whole reporting path deleted.
    """
    monkeypatch.setattr(TaskRunner, "VRAM_OOM_RETRY_PAUSE_S", 0.0)
    events = []
    runner = TaskRunner(
        name="test-runner",
        notifier=lambda event_type, data: events.append((event_type, data)),
    )
    finished = threading.Event()
    runner.add_task_complete_callback(lambda *_: finished.set())
    runner.start()
    try:
        runner.submit(task)
        assert finished.wait(timeout=30), "the worker never finished the task"
    finally:
        runner.stop()
    return events


def test_the_runner_reports_every_attempt_and_the_give_up(monkeypatch):
    task = _OomTask(fail_times=99)

    events = _run_through_the_worker(task, monkeypatch)

    assert task.attempts == 3
    assert [event_type for event_type, _ in events] == [EventType.VRAM_OOM] * 3
    # The toast counts the attempts used, so all three frames have to differ.
    assert [data["attempt"] for _, data in events] == [1, 2, 3]
    assert [data["gave_up"] for _, data in events] == [False, False, True]
    assert {data["max_attempts"] for _, data in events} == {3}


def test_the_runner_closes_the_notice_when_a_retry_succeeds(monkeypatch):
    task = _OomTask(fail_times=1)

    events = _run_through_the_worker(task, monkeypatch)

    assert task.status == TaskStatus.COMPLETED
    # Two frames: the retry, then the recovery. Without the second one the
    # user's last word on work that succeeded is "Retrying".
    assert [data["recovered"] for _, data in events] == [False, True]
    # Attempt 1 OOMed, attempt 2 did the work - so the closing frame names 2.
    # Repeating the last *failed* attempt here would have the card claim the
    # work finished on the attempt that did not finish it.
    assert [data["attempt"] for _, data in events] == [1, 2]


def test_a_non_oom_death_after_an_oom_still_closes_the_notice(monkeypatch):
    class _ThenBrokenTask(_OomTask):
        def _run_task(self):
            self.attempts += 1
            if self.attempts == 1:
                raise _FakeOom()
            raise RuntimeError("model file is corrupt")

    events = _run_through_the_worker(_ThenBrokenTask(fail_times=0), monkeypatch)

    # The card is open because of the first attempt, so something has to close
    # it even though the exception that ended the task is not an OOM. It closes
    # naming attempt 2 - the one that died - and short of the 3 the task was
    # entitled to, which is what tells the SPA not to promise a later retry.
    assert [data["gave_up"] for _, data in events] == [False, True]
    assert [data["attempt"] for _, data in events] == [1, 2]
    assert events[-1][1]["max_attempts"] == 3


def test_the_wire_payload_carries_the_attempt_count():
    class _FakeWs:
        def __init__(self):
            self.sent = []

        async def send_json(self, payload):
            self.sent.append(payload)

    class _Broadcaster(WsBroadcasterMixin):
        def __init__(self, ws):
            self._ws_clients = [{"ws": ws, "owner": True, "filters": {}}]
            self._ws_clients_lock = threading.Lock()

    ws = _FakeWs()
    asyncio.run(
        _Broadcaster(ws)._broadcast_ws_event(
            EventType.VRAM_OOM,
            {
                "task_type": "DescriptionTask",
                "attempt": 2,
                "max_attempts": 3,
                "gave_up": False,
                "recovered": False,
                "other_processes": [{"name": "lms", "used_mb": 18432}],
            },
        )
    )

    assert ws.sent == [
        {
            "type": "vram_oom",
            "event": "VRAM_OOM",
            "task_type": "DescriptionTask",
            "attempt": 2,
            "max_attempts": 3,
            "gave_up": False,
            "recovered": False,
            # Dropped by the broadcaster until now, so the toast never named
            # the process holding the card.
            "other_processes": [{"name": "lms", "used_mb": 18432}],
            "source": "external",
            "origin_client_id": None,
        }
    ]


@pytest.mark.parametrize(
    ("event_type", "data"),
    [
        (
            EventType.VRAM_OOM,
            {"task_type": "TagTask", "other_processes": [{"name": "lms"}]},
        ),
        (
            EventType.RESOURCE_LEASE,
            {"lease_id": "lease-1", "label": "Portrait", "workflow_id": "wf-a"},
        ),
    ],
)
def test_only_the_owners_socket_hears_who_holds_the_gpu(event_type, data):
    # Both name other programs or the owner's workflows, so a scoped or READ
    # token's socket, connected at the same time, must hear neither.
    class _FakeWs:
        def __init__(self):
            self.sent = []

        async def send_json(self, payload):
            self.sent.append(payload)

    owner, scoped = _FakeWs(), _FakeWs()

    class _Broadcaster(WsBroadcasterMixin):
        def __init__(self):
            self._ws_clients = [
                {"ws": scoped, "owner": False, "filters": {}},
                {"ws": owner, "owner": True, "filters": {}},
            ]
            self._ws_clients_lock = threading.Lock()

    asyncio.run(_Broadcaster()._broadcast_ws_event(event_type, data))

    assert [payload["event"] for payload in owner.sent] == [event_type.name]
    assert scoped.sent == []


def test_the_event_is_not_filtered_out_by_a_clients_grid_filters():
    # It describes the machine, so no grid filter may suppress it - and a
    # non-owner socket must not receive vault-wide activity at all.
    assert WsBroadcasterMixin._should_send_ws_update(
        None, EventType.VRAM_OOM, {"selected_character": 7}
    )


def test_a_shutdown_abandons_the_remaining_attempts():
    runner = TaskRunner(name="test-runner")
    runner._stop.set()  # as ``stop()`` does, while a task is mid-flight
    task = _OomTask(fail_times=99)

    with pytest.raises(_FakeOom):
        task.run(on_vram_oom=runner._pause_and_report_vram_oom)

    # One attempt, not three: nobody is waiting for the second inference pass.
    assert task.attempts == 1


class _OomWorkflow:
    def generate_batch(self, pictures, engine_override=None, stop_event=None):
        raise _FakeOom()


class _RefusingDb:
    """A database that fails the test if the task tries to write."""

    image_root = "/home/me/pictures"

    def run_immediate_read_task(self, func, *args, **kwargs):
        return set()  # nothing locked

    def run_task(self, *args, **kwargs):
        raise AssertionError("a VRAM OOM must not write anything to the database")


def test_an_oom_leaves_existing_descriptions_alone():
    pictures = [
        SimpleNamespace(id=1, description="a cat on a wall"),
        SimpleNamespace(id=2, description="a dog in a hat"),
    ]
    task = DescriptionTask(
        database=_RefusingDb(),
        workflow=_OomWorkflow(),
        pictures=pictures,
        engine_override="moondream2",
    )

    with pytest.raises(_FakeOom):
        task.run()

    # Not "" - the whole point. The captions are untouched and the picture is
    # left for the finder to pick up again once the GPU has room.
    assert [pic.description for pic in pictures] == [
        "a cat on a wall",
        "a dog in a hat",
    ]
    assert task.status == TaskStatus.FAILED


#: What ONNX Runtime raised for the WD14 batch in #3272.
_ARENA_LIMIT = (
    "Non-zero status code returned while running MatMul node. Status Message: "
    "Available memory of 2132754688 is smaller than requested bytes of 4303360000"
)


def test_a_wd14_picture_that_runs_out_of_gpu_memory_on_its_own_is_raised():
    """Raised, for the task runner to retry: as no tags it would complete the task."""

    def run(_outputs, _feed):
        raise OrtRuntimeException(_ARENA_LIMIT)

    service = WD14Service(
        device="cuda", model_dir="/nonexistent", batch_size_fn=lambda: 2
    )
    service._ort_sess = SimpleNamespace(run=run)
    service._input_name = "input"
    images = {name: Image.new("RGB", (8, 8)) for name in ("a.png", "b.png")}

    with pytest.raises(OrtRuntimeException) as raised:
        service.tag_images(list(images), preloaded_map=images)
    assert is_vram_oom(raised.value)


class _ChatProcessor:
    """Just enough of the LLaVA processor for JoyCaption to reach generate()."""

    tokenizer = SimpleNamespace(padding_side="right")

    def apply_chat_template(self, messages, **kwargs):
        return "prompt"

    def __call__(self, **kwargs):
        return {}


def _joycaption_on_a_full_card(tmp_path):
    """A JoyCaption whose generate() fails as a full card does, and a picture."""

    def generate(**kwargs):
        raise _FakeOom()

    picture = tmp_path / "picture.png"
    Image.new("RGB", (8, 8)).save(picture)
    plugin = JoyCaptionPlugin()
    plugin.setup(device="cpu")
    plugin.service._model = SimpleNamespace(generate=generate)
    plugin.service._processor = _ChatProcessor()
    return plugin, str(picture)


def test_a_joycaption_tag_batch_that_runs_out_of_gpu_memory_is_raised(tmp_path):
    """As no tags it would clear the pictures' retag sentinel; raised, they keep it."""
    plugin, picture = _joycaption_on_a_full_card(tmp_path)

    with pytest.raises(_FakeOom):
        plugin.tag_images([picture], {})


def test_a_joycaption_tag_batch_that_runs_out_of_gpu_memory_mid_pass_ends_it(
    tmp_path,
):
    """A full batch's failure ends the pass, not a bigger batch with more pictures."""
    plugin, picture = _joycaption_on_a_full_card(tmp_path)
    batch_sizes = []
    generate_captions_batch = plugin.service.generate_captions_batch

    def counted(images, prompt, parameters):
        batch_sizes.append(len(images))
        return generate_captions_batch(images, prompt, parameters)

    plugin.service.generate_captions_batch = counted

    with pytest.raises(_FakeOom):
        plugin.tag_images([picture] * 8, {"tag_batch_size": 4})
    assert batch_sizes == [4]


def test_a_joycaption_description_that_runs_out_of_gpu_memory_is_raised(tmp_path):
    """Raised, for the task runner to retry: as None it is saved as a blank."""
    plugin, picture = _joycaption_on_a_full_card(tmp_path)

    with pytest.raises(_FakeOom):
        plugin.generate_descriptions([picture], {})


def test_a_wd14_batch_too_large_for_gpu_memory_is_run_in_halves():
    """#3272: a model heavier than the one the batch size was measured on."""
    sizes = []

    def run(_outputs, feed):
        batch = len(feed["input"])
        sizes.append(batch)
        if batch > 2:
            raise OrtRuntimeException(_ARENA_LIMIT)
        return [np.full((batch, 5), 0.9, dtype=np.float32)]

    service = WD14Service(
        device="cuda", model_dir="/nonexistent", batch_size_fn=lambda: 4
    )
    service._ort_sess = SimpleNamespace(run=run)
    service._input_name = "input"
    service._general_tags = ["cat"]
    images = {f"{i}.png": Image.new("RGB", (8, 8)) for i in range(9)}

    tags = service.tag_images(list(images), preloaded_map=images)

    assert tags == {path: ["cat"] for path in images}
    # The second batch of 4 was gathered before the first one split.
    assert sizes == [4, 2, 2, 2, 2, 1]

    # The next call starts from the size that fit.
    sizes.clear()
    service.tag_images(list(images), preloaded_map=images)
    assert sizes == [2, 2, 2, 2, 1]


class _FakeNvml:
    """NVML with one card and the processes a test puts on it."""

    NVML_VALUE_NOT_AVAILABLE = -1

    def __init__(self, processes, fail=False):
        self._processes = processes
        self._fail = fail

    def nvmlInit(self):
        if self._fail:
            raise RuntimeError("NVML Shared Library Not Found")

    def nvmlDeviceGetCount(self):
        return 1

    def nvmlDeviceGetHandleByIndex(self, index):
        return index

    def nvmlDeviceGetComputeRunningProcesses(self, handle):
        return [
            SimpleNamespace(pid=pid, usedGpuMemory=mb * 1024 * 1024)
            for pid, mb in self._processes
        ]


def test_the_notice_names_the_other_process_on_the_card(monkeypatch):
    """ "Another program is probably holding the card" was a guess; name it."""
    own = os.getpid()
    names = {own + 1: "lms", own + 2: "Xorg"}
    fake = Ledger(_FakeNvml([(own, 4338), (own + 2, 210), (own + 1, 18432)]))
    monkeypatch.setattr(ledger_module, "_process_name", names.__getitem__)
    monkeypatch.setattr(task_runner_module, "ledger", lambda: fake)
    task = _OomTask(fail_times=1)

    events = _run_through_the_worker(task, monkeypatch)

    retry, recovery = (data for _, data in events)
    assert retry["other_processes"] == [
        {"name": "lms", "used_mb": 18432},
        {"name": "Xorg", "used_mb": 210},
    ], "largest first, ourselves excluded"
    assert recovery["other_processes"] == [], "the contention is over"


def test_the_notice_names_nobody_without_nvml(monkeypatch):
    fake = Ledger(_FakeNvml([(566190, 18432)], fail=True))
    monkeypatch.setattr(task_runner_module, "ledger", lambda: fake)
    task = _OomTask(fail_times=99)

    events = _run_through_the_worker(task, monkeypatch)

    assert all(data["other_processes"] == [] for _, data in events)


def _wait_left(finder, model="model-a") -> float:
    """Seconds until *finder* hands out work for *model* again."""
    if isinstance(finder, MissingDescriptionFinder):
        until = finder._waits_until.get(model, 0.0)
    elif isinstance(finder, MissingTagFinder):
        until = finder._paused_until.get(model, 0.0)
    else:
        until = finder._paused_until
    return max(0.0, until - time.monotonic())


def _finish(finder, error, model="model-a") -> None:
    """End one task of *model* with *error*."""
    finder.on_task_complete(
        SimpleNamespace(
            params={"picture_ids": [1]},
            captioner=model,
            tagger=model,
            pending_writes=[],
            result=None,
        ),
        error,
    )


@pytest.mark.parametrize(
    "finder_class",
    [
        MissingDescriptionFinder,
        MissingDrawnFaceFinder,
        MissingFaceExtractionFinder,
        MissingFaceModelRefreshFinder,
        MissingImageEmbeddingFinder,
        MissingTagFinder,
        MissingTagPredictionFinder,
    ],
)
def test_a_finder_waits_once_several_tasks_in_a_row_ran_out_of_gpu_memory(
    finder_class, monkeypatch
):
    """One full card is retried at once: another program may free it any moment.
    A model that never fits used to be loaded three times per task for ever."""
    monkeypatch.setattr(model_file_watch, "SETTLE_S", 0)
    finder = finder_class(None, lambda: None)

    for error in (_FakeOom(), _FakeOom(), None, _FakeOom(), _FakeOom()):
        _finish(finder, error)
        assert _wait_left(finder) == 0, "a full card was not tried again at once"

    _finish(finder, TaskCancelledError("the GPU was taken for ComfyUI"))
    assert _wait_left(finder) == 0, "a cancel counted as an out-of-memory task"

    for _ in range(4):
        _finish(finder, _FakeOom())
        # Under an hour: never the wait for a restart.
        assert 500 < _wait_left(finder) < 3600
    # The pictures are fine, so they are not put aside for this run.
    assert not getattr(finder, "_deferred", None)
    model_files = getattr(finder, "_model_files", None)
    assert model_files is None or not model_files.changed(), (
        "the wait ends early although the model's files are the same"
    )


@pytest.mark.parametrize(
    "finder_class, model",
    [
        (MissingDescriptionFinder, "model-a"),
        (MissingTagFinder, "model-a"),
        (MissingTagPredictionFinder, "pixlstash_tagger"),
    ],
)
def test_a_resume_starts_the_count_of_full_cards_again(finder_class, model):
    """Saved settings may make the model smaller, so what ran out of memory
    before the save says nothing about the first task after it."""
    finder = finder_class(None, lambda: None)

    for resumed in (model, None):
        for _ in range(3):
            _finish(finder, _FakeOom(), model)
        assert _wait_left(finder, model) > 500
        finder.resume(resumed)
        for _ in range(2):
            _finish(finder, _FakeOom(), model)
            assert _wait_left(finder, model) == 0, "counted from before the resume"

    finder.resume("another-model")
    _finish(finder, _FakeOom(), model)
    assert _wait_left(finder, model) > 500, "another model's resume ended the row"
