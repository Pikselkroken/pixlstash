"""Service layer for system configuration and hardware monitoring.

Extracted from pixlstash/routes/config.py to keep route handlers thin.
Provides hardware monitoring helpers and import folder utilities.
"""

import os
import subprocess
import time
from typing import TYPE_CHECKING

import psutil
from sqlmodel import select

from pixlstash.db_models import ImportFolder
from pixlstash.pixl_logging import get_logger
from pixlstash.resources.ledger import ledger
from pixlstash.utils.accelerator import (
    CUDA,
    MPS,
    accelerator_total_memory_mb,
    available_accelerator,
    device_memory,
    read_host,
)
from pixlstash.utils.path_utils import LibraryRootsUnavailable

if TYPE_CHECKING:
    from pixlstash.vault import Vault

try:
    import psutil
except Exception:  # pragma: no cover - optional dependency
    psutil = None

logger = get_logger(__name__)


# ---------------------------------------------------------------------------
# Import folder helpers
# ---------------------------------------------------------------------------


def get_import_folder_paths(vault: "Vault") -> list[str]:
    """Return the list of configured import folder paths from the database.

    Args:
        vault: Application vault, used for DB task dispatch.

    **A read failure raises; it is never an empty list.** The folder-export
    destination check reads this as a blocklist, and a watch folder is the
    worst member of it: the watcher imports whatever appears there, and a
    folder carrying ``delete_after_import`` then removes the file it has just
    imported, so an export into one destroys its own output. An empty list is
    indistinguishable from "no watch folders are configured", so returning it
    on error turned that check off silently. See
    :class:`~pixlstash.utils.path_utils.LibraryRootsUnavailable`.

    Returns:
        List of import folder path strings, in ID order; empty only when no
        import folder is configured.

    Raises:
        LibraryRootsUnavailable: The import folder list could not be read.
    """
    try:
        db_folders = vault.db.run_immediate_read_task(
            lambda session: session.exec(
                select(ImportFolder).order_by(ImportFolder.id)
            ).all()
        )
    except Exception as exc:
        logger.warning(
            "Could not read the import folders; refusing to answer rather "
            "than reporting none, because an empty answer reads as 'nothing "
            "to protect' to the export destination check: %s",
            exc,
        )
        raise LibraryRootsUnavailable(
            f"Could not read the configured import folders: {exc}"
        ) from exc
    return [
        folder.folder
        for folder in (db_folders or [])
        if getattr(folder, "folder", None)
    ]


# ---------------------------------------------------------------------------
# Hardware monitoring helpers
# ---------------------------------------------------------------------------


def _get_total_process_cpu_seconds(process) -> float:
    """Return total CPU seconds consumed by a process and its children.

    Args:
        process: A ``psutil.Process`` instance.

    Returns:
        Total CPU time in seconds (user + system, including children).
    """
    cpu_times = process.cpu_times()
    total_seconds = float(cpu_times.user + cpu_times.system)
    try:
        for child in process.children(recursive=True):
            child_times = child.cpu_times()
            total_seconds += float(child_times.user + child_times.system)
    except Exception as exc:
        logger.debug("Failed to collect child process CPU times: %s", exc)
    return total_seconds


def _set_vram_payload(payload: dict, used_bytes: int, total_bytes: int) -> bool:
    """Populate *payload* with VRAM usage keys from raw byte values.

    Args:
        payload: Dict to update in-place.
        used_bytes: VRAM currently in use, in bytes.
        total_bytes: Total VRAM capacity, in bytes.

    Returns:
        True if successfully populated, False on invalid input.
    """
    try:
        total = int(total_bytes or 0)
        if total <= 0:
            return False
        used = max(0, int(used_bytes or 0))
        payload["vram_total_gb"] = round(total / (1024**3), 2)
        payload["vram_used_gb"] = round(used / (1024**3), 2)
        payload["vram_percent"] = round((used / total) * 100.0, 1)
        return True
    except Exception as exc:
        logger.debug(
            "Failed to build VRAM payload from used=%r total=%r: %s",
            used_bytes,
            total_bytes,
            exc,
        )
        return False


def collect_vram_from_host(payload: dict) -> bool:
    """Populate *payload* with device memory where NVML cannot answer.

    The ladder around this (NVML, then this, then ``nvidia-smi``) is NVIDIA
    tooling at both ends, so on a machine with another accelerator every rung
    missed and the settings screen showed no device memory at all - while the
    budget slider it sits next to had a Metal-derived ceiling on it.

    * Apple Silicon: "total" is Metal's recommended working set and "used" is
      this process's resident memory. On unified memory the GPU's buffers are
      part of it, so this is an upper bound on PixlStash's share of what it
      may claim, not the machine's memory pressure.
    * AMD: the card's own figures from ``sysfs``, so "used" counts every
      process on the card. ROCm has no per-process reading there.
    * NVIDIA is left to the rungs either side.

    Args:
        payload: Dict to update in-place with VRAM keys.

    Returns:
        True if device-memory data was successfully collected, False otherwise.
    """
    try:
        host = read_host()
        accelerator = available_accelerator(host)
        if accelerator == MPS:
            total_bytes = accelerator_total_memory_mb(MPS, host) * 1024**2
            used_bytes = psutil.Process().memory_info().rss
            return _set_vram_payload(payload, int(used_bytes), total_bytes)
        if accelerator != CUDA or host.nvidia:
            return False
        gpu = device_memory(CUDA, host)
        if gpu is None or gpu.total_mb <= 0:
            return False
        used_bytes = (gpu.total_mb - gpu.free_mb) * 1024**2
        return _set_vram_payload(payload, used_bytes, gpu.total_mb * 1024**2)
    except Exception as exc:
        logger.warning("Could not read this host's device memory: %s", exc)
        return False


def parse_nvidia_smi_values(command: list[str]) -> list[int]:
    """Run an nvidia-smi command and parse the integer output values.

    Args:
        command: Full command list to pass to subprocess.

    Returns:
        List of parsed integer values from the output.
    """
    output = subprocess.check_output(command, stderr=subprocess.DEVNULL, text=True)
    values = []
    for line in output.splitlines():
        value = line.strip().split(",", 1)[0].strip()
        if not value or value.upper() == "N/A":
            continue
        try:
            values.append(int(float(value)))
        except Exception as exc:
            logger.debug("Skipping unparseable nvidia-smi value %r: %s", value, exc)
            continue
    return values


def collect_vram_from_nvidia_smi(payload: dict) -> bool:
    """Populate *payload* with VRAM usage via nvidia-smi subprocess.

    Args:
        payload: Dict to update in-place with VRAM keys.

    Returns:
        True if VRAM data was successfully collected, False otherwise.
    """
    try:
        totals_mib = parse_nvidia_smi_values(
            [
                "nvidia-smi",
                "--query-gpu=memory.total",
                "--format=csv,noheader,nounits",
            ]
        )
        if not totals_mib:
            return False
        total_bytes = sum(totals_mib) * 1024 * 1024

        pid = os.getpid()
        used_mib = 0
        try:
            process_lines = subprocess.check_output(
                [
                    "nvidia-smi",
                    "--query-compute-apps=pid,used_gpu_memory",
                    "--format=csv,noheader,nounits",
                ],
                stderr=subprocess.DEVNULL,
                text=True,
            )
            for line in process_lines.splitlines():
                parts = [part.strip() for part in line.split(",")]
                if len(parts) < 2:
                    continue
                try:
                    entry_pid = int(parts[0])
                except Exception as exc:
                    logger.debug(
                        "Skipping nvidia-smi row with unparseable pid %r: %s",
                        parts[0],
                        exc,
                    )
                    continue
                if entry_pid != pid:
                    continue
                value = parts[1]
                if not value or value.upper() == "N/A":
                    continue
                try:
                    used_mib += int(float(value))
                except Exception as exc:
                    logger.debug(
                        "Skipping unparseable nvidia-smi memory value %r: %s",
                        value,
                        exc,
                    )
                    continue
        except Exception:
            used_mib = 0

        used_bytes = used_mib * 1024 * 1024
        return _set_vram_payload(payload, used_bytes, total_bytes)
    except Exception as exc:
        logger.debug("Failed to collect VRAM via nvidia-smi: %s", exc)
        return False


class HardwareMonitor:
    """Stateful hardware monitor that samples CPU and caches VRAM readings.

    Maintains per-instance state for incremental CPU percentage calculation
    and VRAM cache expiry.

    Attributes:
        _VRAM_CACHE_TTL_S: Seconds to cache VRAM readings to avoid repeated
            nvidia-smi subprocess invocations.
    """

    _VRAM_CACHE_TTL_S: float = 5.0

    def __init__(self) -> None:
        """Initialise the hardware monitor and try to attach to the current process."""
        self._process_handle = None
        self._process_pid: int | None = None
        self._last_cpu_sample_at: float | None = None
        self._last_cpu_seconds: float | None = None
        self._vram_cache_ts: float = 0.0
        self._vram_cache_payload: dict = {}

        if psutil:
            try:
                self._process_handle = psutil.Process(os.getpid())
                self._process_pid = self._process_handle.pid
            except Exception as exc:
                logger.warning("Failed to initialise process usage handle: %s", exc)

    def get_usage(self) -> dict:
        """Sample current CPU, RAM, and VRAM usage for the server process.

        Returns:
            Dict with keys: cpu_percent, cpu_percent_all_cores,
            cpu_percent_one_core, ram_used_gb, ram_total_gb, ram_percent,
            vram_used_gb, vram_total_gb, vram_percent.
        """
        payload: dict = {
            "cpu_percent": None,
            "cpu_percent_all_cores": None,
            "cpu_percent_one_core": None,
            "ram_used_gb": None,
            "ram_total_gb": None,
            "ram_percent": None,
            "vram_used_gb": None,
            "vram_total_gb": None,
            "vram_percent": None,
        }

        if psutil:
            try:
                current_pid = os.getpid()
                process = self._process_handle
                if (
                    process is None
                    or self._process_pid != current_pid
                    or not process.is_running()
                ):
                    process = psutil.Process(current_pid)
                    self._process_handle = process
                    self._process_pid = process.pid
                    self._last_cpu_sample_at = None
                    self._last_cpu_seconds = None

                now = time.monotonic()
                cpu_seconds = _get_total_process_cpu_seconds(process)
                if (
                    self._last_cpu_sample_at is not None
                    and self._last_cpu_seconds is not None
                    and now > self._last_cpu_sample_at
                ):
                    elapsed = now - self._last_cpu_sample_at
                    used_cpu = max(0.0, cpu_seconds - self._last_cpu_seconds)
                    cpu_count = psutil.cpu_count() or 1
                    cpu_percent_one_core = max(0.0, (used_cpu / elapsed) * 100.0)
                    cpu_percent_all_cores = max(
                        0.0, min(100.0, cpu_percent_one_core / cpu_count)
                    )
                    payload["cpu_percent_one_core"] = cpu_percent_one_core
                    payload["cpu_percent_all_cores"] = cpu_percent_all_cores
                    payload["cpu_percent"] = cpu_percent_all_cores
                else:
                    payload["cpu_percent"] = 0.0
                    payload["cpu_percent_all_cores"] = 0.0
                    payload["cpu_percent_one_core"] = 0.0

                self._last_cpu_sample_at = now
                self._last_cpu_seconds = cpu_seconds

                memory = process.memory_info()
                payload["ram_used_gb"] = round(memory.rss / (1024**3), 2)
                payload["ram_percent"] = process.memory_percent()
            except Exception as exc:
                logger.warning("Failed to read CPU/RAM usage: %s", exc)

        vram_collected = False
        now_mono = time.monotonic()
        if (
            now_mono - self._vram_cache_ts < self._VRAM_CACHE_TTL_S
            and self._vram_cache_payload
        ):
            payload.update(self._vram_cache_payload)
            vram_collected = True

        # The ledger's one NVML handle: initialising and shutting NVML down on
        # every poll could shut it down under the arbiter's reads.
        nvml = ledger().nvml() if not vram_collected else None
        if nvml is not None:
            logger.debug("Collecting VRAM usage via NVML")
            try:
                pid = os.getpid()
                used_bytes = 0
                total_bytes = 0
                card_used_bytes = 0
                process_listed = False
                figure_seen = False
                device_count = nvml.nvmlDeviceGetCount()
                for index in range(device_count):
                    handle = nvml.nvmlDeviceGetHandleByIndex(index)
                    try:
                        mem_info = nvml.nvmlDeviceGetMemoryInfo(handle)
                        total_bytes += int(getattr(mem_info, "total", 0) or 0)
                        card_used_bytes += int(getattr(mem_info, "used", 0) or 0)
                    except Exception as exc:
                        logger.debug(
                            "Failed to read NVML memory info for device %d: %s",
                            index,
                            exc,
                        )
                    processes = []
                    try:
                        processes = nvml.nvmlDeviceGetComputeRunningProcesses(handle)
                    except Exception:
                        processes = []
                    try:
                        processes += nvml.nvmlDeviceGetGraphicsRunningProcesses(handle)
                    except Exception as exc:
                        logger.debug(
                            "Failed to read NVML graphics processes for device %d: %s",
                            index,
                            exc,
                        )
                    for entry in processes:
                        if entry.pid != pid:
                            continue
                        process_listed = True
                        used_gpu = getattr(entry, "usedGpuMemory", None)
                        if used_gpu is None:
                            continue
                        if used_gpu == getattr(nvml, "NVML_VALUE_NOT_AVAILABLE", -1):
                            continue
                        figure_seen = True
                        used_bytes += used_gpu
                # Windows (WDDM) lists the process but reports its memory as not
                # available, which read as "0 / 31.8 GB" during CUDA inference
                # (#1162). ONNX Runtime's arenas have no counter to read, so
                # the card's own use stands in: every process's, an upper
                # bound. A process NVML does not list at all holds nothing.
                if figure_seen or not process_listed:
                    vram_collected = _set_vram_payload(payload, used_bytes, total_bytes)
                else:
                    vram_collected = _set_vram_payload(
                        payload, card_used_bytes, total_bytes
                    )
            except Exception as exc:
                logger.debug("Failed to read VRAM usage: %s", exc)

        if not vram_collected:
            vram_collected = collect_vram_from_host(payload)

        if not vram_collected:
            collect_vram_from_nvidia_smi(payload)

        _vram_keys = ("vram_used_gb", "vram_total_gb", "vram_percent")
        self._vram_cache_payload = {k: payload[k] for k in _vram_keys if k in payload}
        self._vram_cache_ts = time.monotonic()

        return payload
