"""What is on this machine's GPUs: one NVML handle, read per device.

The ledger is the arbiter's only source of device memory (see
``docs/backend_architecture.md`` §7, "VRAM arbitration"). It answers per
device, keyed by NVML UUID and never by index, because NVML's ordering and
CUDA's differ.

It does not rely on per-process memory: NVML reports it as NOT_AVAILABLE on
Windows WDDM and inside Docker, which is where it is needed most. Each tenant
measures itself instead (ComfyUI through ``/system_stats``, PixlStash through
NVML's per-process figure), and what nobody claims is "other apps". ``processes`` is
the per-process read where NVML has one: the OOM notice's best effort at naming
who else is on the card, and ComfyUI's figure when its weights live outside
torch's allocator.
"""

from __future__ import annotations

import os
import subprocess
import threading
import time
from dataclasses import dataclass
from types import SimpleNamespace

from pixlstash.pixl_logging import get_logger
from pixlstash.resources import cuda_checkpoint
from pixlstash.utils.accelerator import is_amd_gpu_host, is_apple_silicon

try:
    import psutil
except Exception:  # pragma: no cover - optional dependency
    psutil = None

try:
    import pynvml
except Exception:  # pragma: no cover - optional dependency
    pynvml = None

logger = get_logger(__name__)

#: The id a device gets when it can be used but not measured: Metal, ROCm
#: without NVML, a CUDA box whose driver has no NVML.
UNMEASURED_DEVICE = "local"

#: How old a device reading may be before it is read again.
READING_TTL_S = 1.0

_MB = 1024 * 1024


@dataclass(frozen=True)
class DeviceReading:
    """One GPU as NVML sees it, in MB."""

    uuid: str
    name: str
    total_mb: int
    used_mb: int
    free_mb: int
    measurable: bool = True
    compute_capability: tuple[int, int] | None = None


def _text(value) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


class SuspendedHandleError(RuntimeError):
    """An NVML handle taken before a suspend, used after it began."""


class _SmiHandle(int):
    """A device index handed out by :class:`SmiNvml` as its handle."""


class SmiNvml:
    """The NVML calls PixlStash makes, answered by ``nvidia-smi`` (#2557).

    While this process's CUDA context is suspended every NVML call made in it
    blocks until the restore; ``nvidia-smi`` is another process. Handles are
    indexes in NVML's order, which is ``nvidia-smi``'s. ``used`` is total less
    free, as NVML counts it (``nvidia-smi``'s own ``used`` leaves out what the
    driver reserves). Any other call raises, and its caller reads nothing.

    Args:
        not_available: The binding's ``NVML_VALUE_NOT_AVAILABLE``.
    """

    #: Readings are shared by the calls of one pass over the cards.
    TTL_S = 0.5

    def __init__(self, not_available: int = -1) -> None:
        self.NVML_VALUE_NOT_AVAILABLE = not_available
        self._lock = threading.Lock()
        self._read_at = 0.0
        self._generation = -1
        self._gpus: list[dict] = []
        self._apps: list[dict] = []

    @staticmethod
    def _query(*args: str) -> list[list[str]]:
        done = subprocess.run(
            ["nvidia-smi", *args, "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        return [
            [field.strip() for field in line.split(",")]
            for line in done.stdout.splitlines()
            if line.strip()
        ]

    def _read(self) -> None:
        with self._lock:
            generation = cuda_checkpoint.generation()
            if (
                generation == self._generation
                and time.monotonic() - self._read_at < self.TTL_S
            ):
                return
            gpus = [
                {
                    "uuid": uuid,
                    "name": name,
                    "total": int(total) * _MB,
                    "free": int(free) * _MB,
                }
                for uuid, name, total, free in self._query(
                    "--query-gpu=uuid,name,memory.total,memory.free"
                )
            ]
            apps = [
                {
                    "uuid": uuid,
                    "pid": int(pid),
                    "used": int(used) * _MB
                    if used.isdigit()
                    else self.NVML_VALUE_NOT_AVAILABLE,
                }
                for uuid, pid, used in self._query(
                    "--query-compute-apps=gpu_uuid,pid,used_memory"
                )
            ]
            self._gpus, self._apps = gpus, apps
            self._read_at = time.monotonic()
            self._generation = generation

    def _gpu(self, handle) -> dict:
        if not isinstance(handle, _SmiHandle):
            raise SuspendedHandleError(
                "an NVML handle cannot be read while CUDA is suspended"
            )
        self._read()
        return self._gpus[handle]

    def nvmlInit(self) -> None:
        pass

    def nvmlDeviceGetCount(self) -> int:
        self._read()
        return len(self._gpus)

    def nvmlDeviceGetHandleByIndex(self, index: int) -> _SmiHandle:
        self._read()
        if not 0 <= index < len(self._gpus):
            raise IndexError(f"no GPU {index}")
        return _SmiHandle(index)

    def nvmlDeviceGetMemoryInfo(self, handle) -> SimpleNamespace:
        gpu = self._gpu(handle)
        return SimpleNamespace(
            total=gpu["total"], free=gpu["free"], used=gpu["total"] - gpu["free"]
        )

    def nvmlDeviceGetUUID(self, handle) -> str:
        return self._gpu(handle)["uuid"]

    def nvmlDeviceGetName(self, handle) -> str:
        return self._gpu(handle)["name"]

    def nvmlDeviceGetComputeRunningProcesses(self, handle) -> list:
        uuid = self._gpu(handle)["uuid"]
        return [
            SimpleNamespace(pid=app["pid"], usedGpuMemory=app["used"])
            for app in self._apps
            if app["uuid"] == uuid
        ]

    def nvmlDeviceGetGraphicsRunningProcesses(self, handle) -> list:
        self._gpu(handle)
        return []


class _GatedNvml:
    """The NVML binding, kept off the driver while CUDA is suspended.

    Each call is counted in flight (``cuda_checkpoint.enter_device_call``), so a
    suspend never lands under one; once a suspend has begun the call goes to
    :class:`SmiNvml` instead, as does any call on a handle it handed out.
    """

    def __init__(self, binding) -> None:
        self._binding = binding
        self._smi = SmiNvml(getattr(binding, "NVML_VALUE_NOT_AVAILABLE", -1))

    def __getattr__(self, name: str):
        value = getattr(self._binding, name)
        if not callable(value) or isinstance(value, type):
            return value

        def call(*args, **kwargs):
            if (
                args and isinstance(args[0], _SmiHandle)
            ) or not cuda_checkpoint.enter_device_call():
                return getattr(self._smi, name)(*args, **kwargs)
            try:
                return value(*args, **kwargs)
            finally:
                cuda_checkpoint.leave_device_call()

        return call


class Ledger:
    """Device memory, read through one long-lived NVML handle.

    ``nvmlInit`` is called once and never shut down: ``HardwareMonitor`` used
    to initialise and shut NVML down on every poll, and two threads doing that
    at once can shut the library down under each other.

    Args:
        nvml: The NVML binding, injectable for tests. ``None`` means no NVML.
    """

    def __init__(self, nvml=pynvml) -> None:
        self._nvml_module = nvml
        self._nvml = None
        self._init_failed = False
        self._lock = threading.Lock()
        self._readings: list[DeviceReading] = []
        self._read_at = 0.0

    def nvml(self):
        """The initialised NVML binding, or None where there is none."""
        with self._lock:
            if self._nvml is not None or self._init_failed:
                return self._nvml
            if self._nvml_module is None:
                self._init_failed = True
                return None
            try:
                self._nvml_module.nvmlInit()
                self._nvml = _GatedNvml(self._nvml_module)
            except Exception as exc:
                # No NVIDIA driver is the normal case on Apple, AMD and CPU
                # hosts: the devices are then unmeasurable, said once.
                logger.info("NVML is not available, so GPUs are not measured: %s", exc)
                self._init_failed = True
            return self._nvml

    def devices(
        self, max_age_s: float = READING_TTL_S, strict: bool = False
    ) -> list[DeviceReading]:
        """Every GPU, read at most *max_age_s* ago.

        With no NVML, one unmeasurable device when this process has an
        accelerator in use, else none.

        Args:
            strict: Raise when the cards cannot be read, rather than hand back
                the last reading. For a decision a stale figure must not make,
                such as restoring a suspended CUDA context.
        """
        now = time.monotonic()
        with self._lock:
            if self._readings and now - self._read_at < max_age_s:
                return list(self._readings)
        nvml = self.nvml()
        readings: list[DeviceReading] = []
        if nvml is not None:
            try:
                for index in range(nvml.nvmlDeviceGetCount()):
                    handle = nvml.nvmlDeviceGetHandleByIndex(index)
                    memory = nvml.nvmlDeviceGetMemoryInfo(handle)
                    total = int(memory.total) // _MB
                    used = int(memory.used) // _MB
                    readings.append(
                        DeviceReading(
                            uuid=_text(nvml.nvmlDeviceGetUUID(handle)),
                            name=_text(nvml.nvmlDeviceGetName(handle)),
                            total_mb=total,
                            used_mb=used,
                            free_mb=max(0, total - used),
                            compute_capability=_compute_capability(nvml, handle),
                        )
                    )
            except Exception as exc:
                if strict:
                    raise
                # A pass that straddled the suspend: the next one reads.
                log = (
                    logger.debug
                    if isinstance(exc, SuspendedHandleError)
                    else logger.warning
                )
                log(
                    "Reading GPU memory through NVML failed; the last reading "
                    "stands until it can be read again: %s",
                    exc,
                )
                with self._lock:
                    return list(self._readings)
        elif _accelerator_in_use():
            readings.append(
                DeviceReading(
                    uuid=UNMEASURED_DEVICE,
                    name="GPU",
                    total_mb=0,
                    used_mb=0,
                    free_mb=0,
                    measurable=False,
                )
            )
        with self._lock:
            self._readings = readings
            self._read_at = time.monotonic()
        return list(readings)

    def device(
        self, uuid: str | None, max_age_s: float = READING_TTL_S
    ) -> DeviceReading | None:
        """The reading of one device, read at most *max_age_s* ago, or None."""
        return next((d for d in self.devices(max_age_s) if d.uuid == uuid), None)

    def pixlstash_device(self) -> str | None:
        """The UUID of the GPU this process's ``cuda:0`` is.

        ``gpu_select`` puts the chosen GPU's UUID in ``CUDA_VISIBLE_DEVICES``
        before CUDA starts, so that names it. An index there, or nothing, is
        taken as NVML's device at that index.

        ponytail: NVML orders by PCI bus and CUDA, by default, fastest first;
        an index on a mixed two-GPU box can name the other card. Set the
        variable to a UUID (or pick the GPU in Settings) when that matters.
        """
        devices = self.devices()
        if not devices:
            return None
        first = (os.environ.get("CUDA_VISIBLE_DEVICES") or "").split(",")[0].strip()
        if first.startswith("GPU-"):
            return next((d.uuid for d in devices if d.uuid == first), first)
        index = int(first) if first.isdigit() else 0
        return devices[index].uuid if index < len(devices) else devices[0].uuid

    def own_mb(self, uuid: str) -> int | None:
        """What this process holds on the card *uuid*, MB, as NVML lists it.

        None where NVML does not list it with a figure (no CUDA context there,
        Windows WDDM, Docker) or cannot be read.
        """
        nvml = self.nvml()
        if nvml is None:
            return None
        own = os.getpid()
        try:
            for index in range(nvml.nvmlDeviceGetCount()):
                handle = nvml.nvmlDeviceGetHandleByIndex(index)
                if _text(nvml.nvmlDeviceGetUUID(handle)) != uuid:
                    continue
                for entry in nvml.nvmlDeviceGetComputeRunningProcesses(handle):
                    used = getattr(entry, "usedGpuMemory", None)
                    if entry.pid == own and isinstance(used, int) and used > 0:
                        if used != getattr(nvml, "NVML_VALUE_NOT_AVAILABLE", -1):
                            return used // _MB
        except Exception as exc:
            logger.info("Could not read this process's GPU memory: %s", exc)
        return None

    def utilization(self, uuid: str) -> float | None:
        """How busy the card *uuid* has been lately, 0 to 100, or None.

        NVML's sample over its last period. None where NVML cannot be read,
        including while the CUDA context is suspended.
        """
        nvml = self.nvml()
        if nvml is None:
            return None
        for index in range(nvml.nvmlDeviceGetCount()):
            handle = nvml.nvmlDeviceGetHandleByIndex(index)
            if isinstance(handle, _SmiHandle):
                # A suspend has begun: nvidia-smi stands in, and it is not
                # asked for a sample that is only a statistic.
                return None
            if _text(nvml.nvmlDeviceGetUUID(handle)) == uuid:
                return float(nvml.nvmlDeviceGetUtilizationRates(handle).gpu)
        return None

    def processes(self, uuid: str | None = None) -> dict[int, int]:
        """Each process's memory on the cards, MB by pid; on *uuid* alone if given.

        Not this process. Empty where NVML cannot attribute memory (no NVML,
        Windows WDDM, Docker), which is the honest answer there.
        """
        nvml = self.nvml()
        if nvml is None:
            return {}
        own = os.getpid()
        found: dict[int, int] = {}
        try:
            for index in range(nvml.nvmlDeviceGetCount()):
                handle = nvml.nvmlDeviceGetHandleByIndex(index)
                if uuid is not None and _text(nvml.nvmlDeviceGetUUID(handle)) != uuid:
                    continue
                for entry in nvml.nvmlDeviceGetComputeRunningProcesses(handle):
                    used = getattr(entry, "usedGpuMemory", None)
                    if entry.pid == own or not isinstance(used, int) or used <= 0:
                        continue
                    if used == getattr(nvml, "NVML_VALUE_NOT_AVAILABLE", -1):
                        continue
                    found[entry.pid] = found.get(entry.pid, 0) + used // _MB
        except Exception as exc:
            logger.debug("Could not list the GPU's processes: %s", exc)
            return {}
        return found

    def other_processes(self, limit: int = 3) -> list[dict]:
        """The other processes on the cards, largest first: ``{name, used_mb}``.

        For the out-of-memory notice only.
        """
        rows = [
            {"name": _process_name(pid), "used_mb": used}
            for pid, used in self.processes().items()
        ]
        rows.sort(key=lambda row: -row["used_mb"])
        return rows[:limit]


def pixlstash_usage_mb() -> int | None:
    """What this process holds on its GPU, MB, as NVML lists it, or None.

    The models run on ONNX Runtime, whose arenas have no counter to read, so
    this is NVML's per-process figure: the arenas plus the CUDA context. None
    where NVML does not list it with a figure (Windows WDDM, Docker) or this
    process has no context on a card.
    """
    own = ledger()
    device = own.pixlstash_device()
    return own.own_mb(device) if device is not None else None


def ram() -> dict:
    """``{total_mb, available_mb}`` of this machine's RAM; zeros without psutil."""
    if psutil is None:
        return {"total_mb": 0, "available_mb": 0}
    memory = psutil.virtual_memory()
    return {
        "total_mb": int(memory.total) // _MB,
        "available_mb": int(memory.available) // _MB,
    }


# ponytail: flat margin for the OS and load-time peaks; scale it with the model
# if loads overshoot their steady size by more.
_RAM_HEADROOM_MB = 4096


def fits_in_ram(need_mb: int, what: str) -> bool:
    """Whether loading *need_mb* of model into RAM leaves the machine room.

    A model that does not fit does not raise a ``MemoryError``: the weight
    loader's native allocator aborts the whole process. So the check comes
    before the load.

    Args:
        need_mb: RAM the model takes on the CPU. ``0`` or less means unknown.
        what: Names the model in the log.

    Returns:
        ``True`` when it fits with headroom, when *need_mb* is unknown, or when
        psutil is missing (the load then goes ahead as it always did). A
        reading of 0 MB free is real memory pressure and refuses.
    """
    if need_mb <= 0:
        return True
    if psutil is None:
        logger.warning(
            "psutil is not installed; loading %s (~%d MB) on the CPU unchecked.",
            what,
            need_mb,
        )
        return True
    available_mb = ram()["available_mb"]
    fits = need_mb + _RAM_HEADROOM_MB <= available_mb
    if not fits:
        logger.debug(
            "%s needs ~%d MB of RAM on the CPU plus %d MB headroom; %d MB free.",
            what,
            need_mb,
            _RAM_HEADROOM_MB,
            available_mb,
        )
    return fits


def _accelerator_in_use() -> bool:
    """A GPU NVML cannot see: Metal, or an AMD card through ROCm."""
    return is_apple_silicon() or is_amd_gpu_host()


def _compute_capability(nvml, handle) -> tuple[int, int] | None:
    """The card's CUDA compute capability, or None where it cannot be read.

    ``nvidia-smi``, which answers while the context is suspended, has no such
    call, and the reading is only a hint, so its failure leaves the rest.
    """
    try:
        major, minor = nvml.nvmlDeviceGetCudaComputeCapability(handle)
        return int(major), int(minor)
    except Exception as exc:
        logger.debug("Could not read the card's compute capability: %s", exc)
        return None


def _process_name(pid: int) -> str:
    if psutil is not None:
        try:
            return psutil.Process(pid).name()
        except Exception as exc:
            logger.debug("Could not name process %s: %s", pid, exc)
    return f"pid {pid}"


_ledger: Ledger | None = None
_ledger_lock = threading.Lock()


def ledger() -> Ledger:
    """The process's one ledger."""
    global _ledger
    with _ledger_lock:
        if _ledger is None:
            _ledger = Ledger()
        return _ledger
