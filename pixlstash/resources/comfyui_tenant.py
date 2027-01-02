"""ComfyUI as a tenant of the VRAM arbiter.

What the arbiter needs from ComfyUI, read over its HTTP API so it works on
every platform and inside Docker:

* **which card it is on**: a ComfyUI is on this machine when a card NVML sees
  has its name and size, *and* ComfyUI's free memory tracks that card's within
  ``SAME_HOST_FREE_TOLERANCE_MB`` on two reads a moment apart. The address
  alone cannot say: PixlStash in Docker reaches a host ComfyUI through
  ``host.docker.internal``, and a container NVML cannot see into has no card
  here. A ComfyUI with no card here has its runs granted at once;
* **what it holds**: ``/system_stats`` ``devices[].torch_vram_total``,
  ComfyUI's reserved allocator bytes, cache included, or, for a ComfyUI on
  this machine, its process's memory as NVML reports it when that is more.
  ComfyUI's dynamic VRAM (``comfy-aimdo``) keeps model weights outside
  torch's allocator, so ``torch_vram_total`` alone reads a fraction of a GB
  while ComfyUI holds most of the card. The process is the one NVML lists on
  ComfyUI's card that listens on ComfyUI's port;
* **whether it is ours to fill**: ``/queue`` holding nothing PixlStash did not
  submit (``busy``), or nothing at all (``idle``);
* **freeing**: ``POST /free``, only on hand-off to a tenant that is not
  ComfyUI (the arbiter's reclaim ladder) or when the owner asks;
* **quitting** (#2558): what ``/free`` cannot release, its CUDA context, goes
  only when the process exits. ``kept_mb`` is that floor, the least ComfyUI has
  been seen to hold, and ``quit`` ends the process on its card that listens on
  its port, only when idle and only once the owner has said yes.
"""

from __future__ import annotations

import math
import re
import threading
import time
from urllib.parse import urlparse

import psutil
import requests

from pixlstash.pixl_logging import get_logger
from pixlstash.resources.arbiter import Tenant, arbiter
from pixlstash.resources.ledger import UNMEASURED_DEVICE, ledger
from pixlstash.services import comfy_cloud

logger = get_logger(__name__)

#: How old a ``/system_stats`` or ``/queue`` read may be.
STATS_TTL_S = 1.0
#: How long a failed read stands: a hung ComfyUI costs one timeout per this,
#: not one per progress poll. An explicit fresh read (``max_age_s=0``) still asks.
FAILED_READ_TTL_S = 10.0
#: How long a same-host decision stands before it is checked again.
MAPPING_TTL_S = 60.0
#: How closely ComfyUI's free memory must track the NVML card's.
SAME_HOST_FREE_TOLERANCE_MB = 512
#: How closely ComfyUI's card size must match the NVML card's. ComfyUI reports
#: CUDA's total, which leaves out what the driver keeps back: 439 MB less than
#: NVML's on a 32 GB card. Cards of one name differ by whole GBs.
SAME_CARD_TOTAL_TOLERANCE_MB = 1024
#: How long ``free`` waits for ComfyUI's memory to settle: ``unload_all_models``
#: moves weights to RAM first, so the figure falls over seconds, not at once.
FREE_SETTLE_TIMEOUT_S = 30.0
#: Two reads this close together count as settled.
FREE_SETTLE_MB = 256
#: How often a run's peak is sampled.
PEAK_SAMPLE_S = 0.5
#: How long ``quit`` waits for ComfyUI to exit after asking it to.
QUIT_WAIT_S = 30.0

_MB = 1024 * 1024
# What ``_map_device`` answers when a read failed partway: unknown, not cardless.
_UNREAD = object()
_NO_PROXY = {"http": None, "https": None, "all": None}
_LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "::1")


class ComfyUIProbe:
    """One ComfyUI address, as the arbiter's ``TenantProbe``.

    Args:
        client_id: The client id PixlStash submits under; a queue entry with
            any other is somebody else's.
    """

    def __init__(self, client_id: str) -> None:
        self._client_id = client_id
        self._lock = threading.Lock()
        self._base_url: str | None = None
        self._stats: tuple[float, dict | None] = (0.0, None)
        self._queue: tuple[float, dict | None] = (0.0, None)
        self._mapping: tuple[float, str | None] = (0.0, None)
        self._pid: int | None = None
        # The card's pids last searched for ComfyUI's, so a search that found
        # nothing is not repeated on every poll until they change.
        self._searched: frozenset[int] = frozenset()
        # The least this ComfyUI has been seen to hold: what /free leaves.
        self._floor_mb: int | None = None
        # Moved on by ``watch`` to another address: a read begun before it is
        # the old ComfyUI's, handed to its caller but never kept.
        self._generation = 0

    @property
    def base_url(self) -> str | None:
        return self._base_url

    def watch(self, base_url: str | None) -> None:
        """Point the probe at the ComfyUI PixlStash is about to submit to; at
        none for one with no memory here to read."""
        with self._lock:
            if base_url != self._base_url:
                self._base_url = base_url
                self._stats = (0.0, None)
                self._queue = (0.0, None)
                self._mapping = (0.0, None)
                self._pid = None
                self._searched = frozenset()
                self._floor_mb = None
                self._generation += 1

    # ── reads ────────────────────────────────────────────────────────────

    def _get(self, path: str):
        response = requests.get(
            f"{self._base_url}{path}",
            timeout=5,
            allow_redirects=False,
            proxies=_NO_PROXY,
        )
        response.raise_for_status()
        return response.json()

    def stats(self, max_age_s: float = STATS_TTL_S) -> dict | None:
        """ComfyUI's ``/system_stats``, or None when it cannot be read."""
        if self._base_url is None:
            return None
        read_at, value = self._stats
        # A failed read is cached too: a hung ComfyUI must cost one timeout
        # per TTL, not one per caller.
        if read_at and time.monotonic() - read_at < _ttl(value, max_age_s):
            return value
        generation = self._generation
        try:
            value = self._get("/system_stats")
        except (requests.RequestException, ValueError) as exc:
            logger.debug(
                "ComfyUI's stats at %s cannot be read: %s", self._base_url, exc
            )
            value = None
        if not isinstance(value, dict):
            # JSON that is not an object is not ComfyUI's stats: no answer.
            value = None
        with self._lock:
            if generation == self._generation:
                self._stats = (time.monotonic(), value)
        return value

    def _queue_now(self) -> dict | None:
        if self._base_url is None:
            return None
        read_at, value = self._queue
        if read_at and time.monotonic() - read_at < _ttl(value, STATS_TTL_S):
            return value
        generation = self._generation
        try:
            value = self._get("/queue")
        except (requests.RequestException, ValueError) as exc:
            logger.debug(
                "ComfyUI's queue at %s cannot be read: %s", self._base_url, exc
            )
            value = None
        with self._lock:
            if generation == self._generation:
                self._queue = (time.monotonic(), value)
        return value

    def _entries(self) -> list | None:
        queue = self._queue_now()
        if not isinstance(queue, dict):
            return None
        return [
            item
            for key in ("queue_running", "queue_pending")
            for item in queue.get(key) or []
            if isinstance(item, (list, tuple))
        ]

    def _device_row(self, max_age_s: float = STATS_TTL_S) -> dict | None:
        stats = self.stats(max_age_s)
        devices = (stats or {}).get("devices")
        first = devices[0] if isinstance(devices, list) and devices else None
        return first if isinstance(first, dict) else None

    # ── TenantProbe ──────────────────────────────────────────────────────

    def device(self) -> str | None:
        """The UUID of the card this ComfyUI runs on, or None for one with no
        card here."""
        if self._base_url is None:
            return None
        checked_at, mapped = self._mapping
        if checked_at and time.monotonic() - checked_at < MAPPING_TTL_S:
            return mapped
        generation = self._generation
        if self.stats() is None:
            # Unreachable is not cardless: keep the last answer and ask again,
            # rather than admit this ComfyUI's runs unchecked for a minute.
            return self._unread_answer(checked_at, mapped)
        found = self._map_device()
        if found is _UNREAD:
            return self._unread_answer(checked_at, mapped)
        with self._lock:
            if generation == self._generation:
                self._mapping = (time.monotonic(), found)
        return found

    @staticmethod
    def _unread_answer(checked_at: float, mapped: str | None) -> str | None:
        """The card to assume when ComfyUI cannot be read: the last one found,
        or, never found yet, PixlStash's own. None would read as no card here, whose
        runs are granted unchecked; sharing PixlStash's card keeps them
        fit-checked until a read says otherwise."""
        return mapped if checked_at else ledger().pixlstash_device()

    def _map_device(self) -> str | None | object:
        # Fresh, as the NVML read below is: a cached row compared with a live
        # card misses by whatever a model load moved in between.
        first = self._device_row(max_age_s=0.0)
        if first is None:
            return _UNREAD
        cards = ledger().devices(max_age_s=0.0)
        loopback = (urlparse(self._base_url or "").hostname or "") in _LOOPBACK_HOSTS
        if cards and not cards[0].measurable:
            # No NVML to compare with (Metal, ROCm). A ComfyUI on a loopback
            # address shares this machine's one unmeasurable device.
            return UNMEASURED_DEVICE if loopback else None
        name, _ = comfyui_device([first])
        total = _mb(first.get("vram_total")) or 0
        # ComfyUI's name has its whitespace collapsed; NVML's, read from the
        # same driver, is collapsed the same way to compare.
        candidates = [
            card
            for card in cards
            if card.name
            and " ".join(card.name.split()) == name
            and abs(card.total_mb - total) <= SAME_CARD_TOTAL_TOLERANCE_MB
        ]
        if not candidates:
            return None
        if loopback:
            # Proof rather than likeness: the process on the card that listens
            # on ComfyUI's port. Free memory cannot tell while a model loads,
            # and a miss there reads as no card here, granted unchecked.
            # Loopback only: on the Docker host the port is the host's, and a
            # process in this container may share it.
            for card in candidates:
                if self._listening_pid(ledger().processes(card.uuid)) is not None:
                    logger.info(
                        "ComfyUI at %s runs on this machine's %s (%s): its "
                        "process is on that card",
                        self._base_url,
                        card.name,
                        card.uuid,
                    )
                    return card.uuid
        # Two reads a moment apart: an identical card on another machine has
        # the same name and size, but not the same free memory twice over.
        for attempt in range(2):
            row = first if attempt == 0 else self._device_row(max_age_s=0.0)
            if row is None:
                return _UNREAD
            free = _mb(row.get("vram_free")) or 0
            readings = {card.uuid: card for card in ledger().devices(max_age_s=0.0)}
            candidates = [
                card
                for card in candidates
                if card.uuid in readings
                and abs(readings[card.uuid].free_mb - free)
                <= SAME_HOST_FREE_TOLERANCE_MB
            ]
            if not candidates:
                return None
            if attempt == 0:
                time.sleep(0.3)
        logger.info(
            "ComfyUI at %s runs on this machine's %s (%s)",
            self._base_url,
            candidates[0].name,
            candidates[0].uuid,
        )
        return candidates[0].uuid

    def usage_mb(self) -> int | None:
        """What ComfyUI holds, MB; None when it cannot be read or measured."""
        generation = self._generation
        row = self._device_row()
        if row is None:
            return None
        held = self._process_mb()
        # On the CPU and Apple silicon this is the machine's RAM, not a holding.
        shared = row.get("type") in _SHARED_MEMORY_DEVICES
        allocated = None if shared else _mb(row.get("torch_vram_total"))
        usage = held if allocated is None else max(allocated, held or 0)
        with self._lock:
            if usage is not None and generation == self._generation:
                self._floor_mb = (
                    usage if self._floor_mb is None else min(usage, self._floor_mb)
                )
        return usage

    def kept_mb(self) -> int | None:
        """What ComfyUI keeps after ``/free``, MB: the least it has held.

        Its CUDA context (about 780 MB on an RTX 5090, more with dynamic VRAM)
        is released only when the process exits. Before any ``/free`` the
        least seen may still include models, which overstates it; the lease
        re-reads the card after the ladder, so that only ever errs towards
        asking. None until ComfyUI has been read.
        """
        return self._floor_mb

    def can_quit(self) -> bool:
        """Whether PixlStash knows ComfyUI's process here and could end it.

        False for a ComfyUI on the Docker host, one in Docker or one NVML cannot attribute
        (no pid listening on its port on its card).
        """
        return self._pid is not None

    def quit(self, wait_s: float = QUIT_WAIT_S) -> bool:
        """End an idle ComfyUI's process: terminate, then wait for it.

        PixlStash did not start ComfyUI and cannot start it again; the caller
        has the owner's yes. Returns True once the process has exited.
        """
        with self._lock:
            pid = self._pid
            generation = self._generation
        # Asked again now: a pid read a while ago may name another process,
        # and a queue read a second ago may have missed a job just submitted.
        if pid is not None and self._listening_pid([pid]) is None:
            pid = None
        self._queue = (0.0, None)
        if pid is None or not self.idle():
            logger.info(
                "Not quitting ComfyUI at %s: %s",
                self._base_url,
                "no process of its is known" if pid is None else "it is not idle",
            )
            return False
        with self._lock:
            switched = generation != self._generation
        if switched:
            # The queue just read is the new address's, not this process's.
            logger.info(
                "Not quitting ComfyUI's process %s: the connection moved to %s "
                "while it was checked",
                pid,
                self._base_url,
            )
            return False
        try:
            process = psutil.Process(pid)
            process.terminate()
            process.wait(timeout=wait_s)
        except psutil.NoSuchProcess:
            logger.info("ComfyUI's process %s had already exited", pid)
        except (psutil.Error, OSError) as exc:
            # TimeoutExpired is a psutil.Error too: not escalated to a kill.
            # (On Windows psutil's terminate is already TerminateProcess.)
            logger.warning(
                "Could not quit ComfyUI at %s (process %s): %s",
                self._base_url,
                pid,
                exc,
            )
            return False
        logger.warning(
            "Quit ComfyUI at %s (process %s) to make room for training, as "
            "the owner asked; it has to be started again by hand",
            self._base_url,
            pid,
        )
        with self._lock:
            self._pid = None
            self._searched = frozenset()
            self._stats = (0.0, None)
            self._queue = (0.0, None)
            # The next ComfyUI started here is a new process with its own floor.
            self._floor_mb = None
        return True

    def _process_mb(self) -> int | None:
        """ComfyUI's process memory on its card per NVML, or None unknown.

        Only for a ComfyUI already mapped to a card here. None where NVML
        cannot attribute memory (Windows WDDM, Docker) or the process is not
        found, and the allocator's figure stands alone.
        """
        with self._lock:
            generation = self._generation
            card = self._mapping[1]
        if not card or card == UNMEASURED_DEVICE:
            return None
        processes = ledger().processes(card)
        pid = self._pid
        searched = None
        if pid not in processes and frozenset(processes) != self._searched:
            searched = frozenset(processes)
            pid = self._listening_pid(processes)
        with self._lock:
            if generation != self._generation:
                # The old address's card and port: no process of the new one's.
                return None
            if searched is not None:
                if pid is not None and self._pid is not None and pid != self._pid:
                    # ComfyUI was restarted: its floor was another process's.
                    self._floor_mb = None
                self._searched = searched
                self._pid = pid
        if searched is not None and pid is None and processes:
            logger.warning(
                "No process on ComfyUI's card listens on %s, so its memory "
                "is read from its allocator alone and may show as other "
                "apps'",
                self._base_url,
            )
        return processes.get(pid)

    def _listening_pid(self, pids) -> int | None:
        """Which of *pids* listens on ComfyUI's port, or None."""
        url = urlparse(self._base_url or "")
        try:
            port = url.port or (443 if url.scheme == "https" else 80)
        except ValueError as exc:
            logger.debug("ComfyUI's address %s has no port: %s", self._base_url, exc)
            return None
        for pid in pids:
            try:
                connections = psutil.Process(pid).net_connections(kind="inet")
            except psutil.Error as exc:
                logger.debug("Could not read process %s's sockets: %s", pid, exc)
                continue
            if any(
                # An empty tuple for a socket with no local address yet.
                conn.status == psutil.CONN_LISTEN
                and conn.laddr
                and conn.laddr.port == port
                for conn in connections
            ):
                return pid
        return None

    def busy(self) -> bool:
        """Work PixlStash did not submit is queued or running on ComfyUI.

        An unreadable queue is not busy. This only picks a waiting lease's
        reason, "busy with work started outside PixlStash", which would be
        false for an unreachable ComfyUI. Memory is guarded elsewhere: every
        lease is admitted against the card's free memory, which counts what
        ComfyUI holds, and reclaim asks ``idle``, which is False here.
        """
        entries = self._entries()
        if entries is None:
            return False
        return any(
            not (
                len(item) > 3
                and isinstance(item[3], dict)
                and item[3].get("client_id") == self._client_id
            )
            for item in entries
        )

    def idle(self) -> bool:
        """Nothing at all is queued or running on ComfyUI."""
        entries = self._entries()
        return entries is not None and not entries

    def jobs(self) -> int:
        """How many prompts are queued or running on ComfyUI, anyone's."""
        return len(self._entries() or [])

    def reclaim(self) -> bool:
        return self.free() is not None

    def free(self) -> int | None:
        """Ask an idle ComfyUI to unload its models; MB freed, or None if refused.

        Waits until two reads of its memory agree, at most
        ``FREE_SETTLE_TIMEOUT_S``: ``/free`` is applied by ComfyUI's idle prompt
        worker, not by the request, and moves weights to RAM first.
        """
        if self._base_url is None or not self.idle():
            return None
        before = self.usage_mb() or 0
        try:
            response = requests.post(
                f"{self._base_url}/free",
                json={"unload_models": True, "free_memory": True},
                timeout=10,
                allow_redirects=False,
                proxies=_NO_PROXY,
            )
            # Not raise_for_status(), which lets a 3xx through: a redirect is
            # not followed, so it freed nothing.
            if response.status_code >= 300:
                raise requests.HTTPError(
                    f"{response.status_code} {response.reason}", response=response
                )
        except requests.RequestException as exc:
            logger.warning(
                "ComfyUI at %s could not be asked to free memory: %s",
                self._base_url,
                exc,
            )
            return None
        deadline = time.monotonic() + FREE_SETTLE_TIMEOUT_S
        last = before
        while time.monotonic() < deadline:
            time.sleep(1.0)
            now = self.stats(max_age_s=0.0)
            current = self.usage_mb()
            if now is None or current is None:
                break
            if abs(current - last) <= FREE_SETTLE_MB and current < before:
                last = current
                break
            last = current
        logger.info(
            "Asked ComfyUI at %s to free memory: %s MB -> %s MB",
            self._base_url,
            before,
            last,
        )
        return max(0, before - last)


def _mb(value) -> int | None:
    """A ``/system_stats`` byte figure in MB, or None when it is not a finite
    number: ComfyUI's JSON may carry NaN or Infinity, which ``int()`` refuses."""
    if isinstance(value, (int, float)) and math.isfinite(value):
        return int(value) // _MB
    return None


# ComfyUI names a device "cuda:0 NVIDIA GeForce RTX 4090 : cudaMallocAsync":
# the torch device first, the allocator last.
_SHARED_MEMORY_DEVICES = {"cpu": "CPU", "mps": "Apple silicon"}
_DEVICE_NAME_RE = re.compile(r"^(?:\w+:\d+\s+)?(.*?)(?:\s+:\s+\S+)?$")
_DEVICE_NAME_MAX = 200


def comfyui_device(devices) -> tuple[str | None, int | None]:
    """The card ComfyUI runs on, from ``/system_stats`` ``devices``.

    ``(name, vram_mb)`` of the first device, the name without the torch device
    and the allocator; no size for a ComfyUI on the CPU or Apple silicon, whose
    ``vram_total`` is the machine's RAM; ``(None, None)`` when not listed.
    """
    first = devices[0] if isinstance(devices, list) and devices else None
    if not isinstance(first, dict):
        return None, None
    # Both report the machine's RAM as vram_total.
    if first.get("type") in _SHARED_MEMORY_DEVICES:
        return _SHARED_MEMORY_DEVICES[first["type"]], None
    # Capped first: the regex is quadratic on a long run of spaces (CodeQL #137).
    # Whitespace is then collapsed, because the regex's ``.`` stops at a line
    # break and a name with one inside it would not match at all.
    raw_name = " ".join(str(first.get("name") or "")[:_DEVICE_NAME_MAX].split())
    name = _DEVICE_NAME_RE.match(raw_name).group(1)
    total = first.get("vram_total")
    # JSON allows NaN and Infinity, which int() refuses; a size at or below
    # zero is an error state, not a card.
    known = isinstance(total, (int, float)) and math.isfinite(total) and total > 0
    vram_mb = int(total) // (1024 * 1024) if known else None
    return name or None, vram_mb or None


def _ttl(value, max_age_s: float) -> float:
    """How long a read stands: longer for a failed one, unless asked fresh."""
    return (
        max(max_age_s, FAILED_READ_TTL_S) if value is None and max_age_s else max_age_s
    )


class PeakSampler:
    """Samples ComfyUI's allocation while one run executes; ``peak_mb`` is the max.

    Runs from the moment ComfyUI starts the run until ``stop``. A run's peak
    is ComfyUI's whole allocation, cache included, which is what its next run
    will grow to again. ``room_mb`` is the room the run had at that peak: what
    ComfyUI held plus what was still free on *device*, None when unread. A
    peak that left less free than the arbiter's safety margin filled it.
    """

    def __init__(
        self, probe: ComfyUIProbe, started: callable, device: str | None = None
    ) -> None:
        self._probe = probe
        self._started = started
        self._device = device
        self._stop = threading.Event()
        self.peak_mb: int | None = None
        self.room_mb: int | None = None
        self._thread = threading.Thread(
            target=self._run, name="comfyui-peak", daemon=True
        )
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(PEAK_SAMPLE_S):
            try:
                if self._started():
                    self._sample()
            except Exception:
                # One probe failure must not end the sampler: the peak it reports
                # feeds the arbiter's room figure for the rest of the run.
                logger.error(
                    "ComfyUI peak sampler failed; trying again in %ss",
                    PEAK_SAMPLE_S,
                    exc_info=True,
                )

    def _sample(self) -> None:
        self._probe.stats(max_age_s=PEAK_SAMPLE_S / 2)
        usage = self._probe.usage_mb()
        if usage is None or usage <= (self.peak_mb or 0):
            return
        self.peak_mb = usage
        # Fresh, read right after the usage: a cached card reading from
        # before it would misjudge the room while a model loads.
        card = ledger().device(self._device, max_age_s=0.0)
        self.room_mb = (
            usage + card.free_mb if card is not None and card.measurable else None
        )

    def stop(self) -> int | None:
        self._stop.set()
        self._thread.join(timeout=2)
        return self.peak_mb


_probe: ComfyUIProbe | None = None
_probe_lock = threading.Lock()


def probe(client_id: str, base_url: str | None = None) -> ComfyUIProbe:
    """The one ComfyUI probe, registered with the arbiter; pointed at *base_url*."""
    global _probe
    with _probe_lock:
        if _probe is None:
            _probe = ComfyUIProbe(client_id)
            arbiter().register_probe(Tenant.COMFYUI, _probe)
    if base_url:
        # Comfy Cloud runs on its own machines: nothing of it is on a card
        # here, and its address answers none of these reads.
        _probe.watch(None if comfy_cloud.is_cloud(base_url) else base_url)
    return _probe
