"""The VRAM arbiter's admission arithmetic, against a fake ledger.

Pure: no server, no GPU. The ledger is a stand-in that answers whatever the
test says the card holds, so every figure here is chosen, not measured.
"""

import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest
import requests

from pixlstash import gpu_select
from pixlstash.inference import engine as engine_module
from pixlstash.inference.engine import InferenceEngine
from pixlstash.resources import arbiter as arbiter_module
from pixlstash.resources import comfyui_tenant, cuda_checkpoint
from pixlstash.resources.arbiter import (
    CUDA_CONTEXT_ESTIMATE_MB,
    LeaseKind,
    LeaseState,
    ResourceArbiter,
    Tenant,
    safety_margin_mb,
)
from pixlstash.resources.comfyui_tenant import ComfyUIProbe
from pixlstash.resources.ledger import DeviceReading, Ledger, SmiNvml
from pixlstash.utils.accelerator import empty_accelerator_cache
from tests.arbiter_fakes import CARD, TOTAL, FakeCheckpoint, FakeLedger, make

MARGIN = safety_margin_mb(TOTAL)


class FakeComfy:
    def __init__(
        self, usage=0, busy=False, idle=True, device=CARD, kept=None, can_quit=False
    ):
        self.usage = usage
        self.is_busy = busy
        self.is_idle = idle
        self._device = device
        self.freed = 0
        # What /free leaves (its CUDA context); None: unknown, all it holds.
        self.kept = kept
        self.quittable = can_quit
        self.quits = 0
        self.quit_works = True
        self.queued = 0
        self.reclaim_works = True

    def device(self):
        return self._device

    def usage_mb(self):
        return self.usage

    def busy(self):
        return self.is_busy

    def idle(self):
        return self.is_idle

    def jobs(self):
        return self.queued

    def reclaim(self):
        self.freed += 1
        if not self.reclaim_works:
            return False
        self.usage = self.kept or 0
        return True

    def kept_mb(self):
        return self.kept

    def can_quit(self):
        return self.quittable

    def quit(self):
        self.quits += 1
        if not self.quit_works:
            return False
        self.usage = 0
        return True


def budget(free_mb):
    return free_mb - safety_margin_mb(TOTAL)


def test_margin_is_the_larger_of_one_gb_and_five_percent():
    assert safety_margin_mb(8192) == 1024
    assert safety_margin_mb(TOTAL) == int(TOTAL * 0.05)


def test_training_room_counts_what_tenants_give_back_but_not_other_apps():
    """PixlStash's own memory and an idle ComfyUI's cache are freed for an
    exclusive run, so they are room; what other apps hold is not."""
    arb, _fake, _ = make(used_mb=12000, pixl_usage=3000, thread=False)
    arb.register_probe(Tenant.COMFYUI, FakeComfy(usage=7000))
    room = arb.training_room(CARD)
    # 12000 used = 3000 PixlStash + 7000 ComfyUI + 2000 other apps.
    assert room["vram_mb"] == budget(TOTAL - 2000)
    assert room["ram_mb"] == 32768
    # Its kept memory unknown, all it holds may stay until it quits.
    assert room["comfyui"]["kept_mb"] == 7000
    assert arb.training_room("GPU-elsewhere")["vram_mb"] is None
    unmeasured, _f, _u = make(measurable=False, thread=False)
    assert unmeasured.training_room(CARD)["vram_mb"] is None


def test_heavy_that_fits_is_granted_at_once_and_snapshot_counts_it():
    arb, _fake, _ = make(used_mb=4000)
    lease = arb.request(
        Tenant.AITOOLKIT, "train", device=CARD, need_mb=budget(TOTAL - 4000)
    )
    assert lease.state is LeaseState.GRANTED
    device = arb.snapshot()["devices"][0]
    assert device["reserved_mb"] == lease.need_mb
    assert device["budget_mb"] == 0


def test_heavy_that_does_not_fit_waits_with_figures():
    arb, _fake, _ = make(used_mb=12000)
    lease = arb.request(Tenant.AITOOLKIT, "train", device=CARD, need_mb=20000)
    assert lease.state is LeaseState.WAITING
    reason = lease.waiting_reason
    assert reason["code"] == "vram"
    assert reason["free_mb"] == budget(TOTAL - 12000)
    assert reason["short_by_mb"] == 20000 - budget(TOTAL - 12000)
    assert "Other apps holds 11.7 GB" in reason["text"]
    lease.release()


def test_outstanding_shrinks_as_the_tenant_grows_into_it():
    """Reservation minus growth since grant, never the reservation twice."""
    arb, fake, _ = make()
    comfy = FakeComfy(usage=0)
    arb.register_probe(Tenant.AITOOLKIT, comfy)
    first = arb.request(Tenant.AITOOLKIT, "a", device=CARD, need_mb=8000)
    assert arb.snapshot()["devices"][0]["reserved_mb"] == 8000
    # The tenant now really holds 6000 of it, and the card says so.
    comfy.usage = 6000
    fake.used_mb = 6000
    device = arb.snapshot()["devices"][0]
    assert device["reserved_mb"] == 2000
    # The bar draws it as AI Toolkit's, not as spare.
    assert device["reserved_by"] == {"aitoolkit": 2000}
    first.release()
    assert arb.snapshot()["devices"][0]["reserved_by"] == {}


def test_a_tenant_unreadable_at_grant_counts_growth_from_its_first_reading():
    arb, fake, _ = make()
    tenant = FakeComfy(usage=None)
    arb.register_probe(Tenant.AITOOLKIT, tenant)
    first = arb.request(Tenant.AITOOLKIT, "a", device=CARD, need_mb=8000)
    assert arb.snapshot()["devices"][0]["reserved_mb"] == 8000
    # Readable now, with 2000 it already held; that is not growth into the lease.
    tenant.usage = fake.used_mb = 2000
    assert arb.snapshot()["devices"][0]["reserved_mb"] == 8000
    # 6000 more is, and is no longer counted twice.
    tenant.usage = fake.used_mb = 8000
    assert arb.snapshot()["devices"][0]["reserved_mb"] == 2000
    first.release()


def test_comfyui_cache_counts_as_room_for_its_own_next_run():
    """Back-to-back runs of one workflow must not wait behind their own cache."""
    arb, fake, _ = make(used_mb=20000)
    comfy = FakeComfy(usage=19000)
    arb.register_probe(Tenant.COMFYUI, comfy)
    lease = arb.request(Tenant.COMFYUI, "same workflow", need_mb=19500)
    assert lease.state is LeaseState.GRANTED
    # The same request from anyone else does not get ComfyUI's cache.
    other = arb.request(Tenant.AITOOLKIT, "train", device=CARD, need_mb=19500)
    assert other.state is LeaseState.WAITING
    other.release()
    lease.release()


def test_comfyui_runs_share_one_reservation():
    """ComfyUI runs prompts one at a time: four runs reserve one run's need."""
    arb, _fake, _ = make()
    arb.register_probe(Tenant.COMFYUI, FakeComfy(usage=0))
    leases = [arb.request(Tenant.COMFYUI, f"run {i}", need_mb=9000) for i in range(4)]
    assert all(lease.state is LeaseState.GRANTED for lease in leases)
    assert arb.snapshot()["devices"][0]["reserved_mb"] == 9000
    for lease in leases:
        lease.release()


def test_a_comfyui_that_cannot_be_read_waits_on_its_last_card():
    """A failed read is not a remote ComfyUI, which would be granted unchecked."""
    arb, _fake, _ = make()
    comfy = FakeComfy(usage=0)
    arb.register_probe(Tenant.COMFYUI, comfy)
    arb.snapshot()

    def unreadable():
        raise RuntimeError("ComfyUI did not answer")

    comfy.usage_mb = unreadable
    lease = arb.request(Tenant.COMFYUI, "run", need_mb=1000)
    assert lease.device == CARD
    assert lease.state is LeaseState.WAITING
    assert lease.waiting_reason["code"] == "comfyui_busy"
    lease.release()


def test_a_comfyui_unreadable_from_its_first_read_waits_on_pixlstashs_card():
    """Never read is not remote either: no last card, so PixlStash's own."""
    arb, _fake, _ = make(used_mb=TOTAL - 1000, thread=False)
    comfy = FakeComfy(usage=0)

    def unreadable():
        raise RuntimeError("ComfyUI did not answer")

    comfy.device = unreadable
    arb.register_probe(Tenant.COMFYUI, comfy)
    lease = arb.request(Tenant.COMFYUI, "run", need_mb=4000)
    assert lease.device == CARD
    assert lease.state is LeaseState.WAITING
    lease.release()


def test_heavy_is_strict_fifo_per_device():
    arb, fake, _ = make(used_mb=10000)
    big = arb.request(Tenant.AITOOLKIT, "big", device=CARD, need_mb=20000)
    small = arb.request(Tenant.AITOOLKIT, "small", device=CARD, need_mb=1000)
    assert big.state is LeaseState.WAITING
    assert small.state is LeaseState.WAITING
    assert small.waiting_reason["code"] == "fifo"
    assert small.waiting_reason["position"] == 2
    fake.used_mb = 0
    arb.kick()
    big.release()
    assert small.state is LeaseState.GRANTED
    small.release()


def test_a_comfyui_run_that_fits_passes_a_comfyui_run_that_does_not():
    """One run too big for the card now must not hold back the next one."""
    arb, _fake, _ = make(used_mb=20000)
    arb.register_probe(Tenant.COMFYUI, FakeComfy(usage=0))
    big = arb.request(Tenant.COMFYUI, "big", need_mb=10000)
    small = arb.request(Tenant.COMFYUI, "small", need_mb=2000)
    assert big.waiting_reason["code"] == "vram"
    assert small.state is LeaseState.GRANTED
    # Another tenant still keeps its place, in both directions.
    train = arb.request(Tenant.AITOOLKIT, "train", device=CARD, need_mb=100)
    assert train.waiting_reason["code"] == "fifo"
    assert train.waiting_reason["blocked_by"][0]["label"] == "big"
    after = arb.request(Tenant.COMFYUI, "after", need_mb=2000)
    assert after.waiting_reason["code"] == "fifo"
    assert after.waiting_reason["blocked_by"][0]["label"] == "train"
    for lease in (after, train, small, big):
        lease.release()


def test_a_comfyui_run_passes_a_comfyui_run_waiting_to_run_alone():
    """Running alone keeps other tenants off; ComfyUI's runs never blocked it."""
    arb, _fake, _ = make(used_mb=20000)
    arb.register_probe(Tenant.COMFYUI, FakeComfy(usage=0))
    alone = arb.request(
        Tenant.COMFYUI, "alone", need_mb=10000, kind=LeaseKind.EXCLUSIVE
    )
    small = arb.request(Tenant.COMFYUI, "small", need_mb=2000)
    assert alone.waiting_reason["code"] == "vram"
    assert small.state is LeaseState.GRANTED
    for lease in (small, alone):
        lease.release()


def test_exclusive_blocks_light_while_granted_or_waiting():
    arb, fake, _ = make(used_mb=23000)
    exclusive = arb.request(
        Tenant.AITOOLKIT, "train", device=CARD, need_mb=8000, kind=LeaseKind.EXCLUSIVE
    )
    assert exclusive.state is LeaseState.WAITING
    assert arb.try_light("Tagging", need_mb=0) is None
    fake.used_mb = 0
    arb.kick()
    exclusive.release()
    exclusive = arb.request(
        Tenant.AITOOLKIT, "train", device=CARD, need_mb=8000, kind=LeaseKind.EXCLUSIVE
    )
    assert exclusive.state is LeaseState.GRANTED
    assert arb.try_light("Tagging", need_mb=0) is None
    exclusive.release()
    light = arb.try_light("Tagging", need_mb=0)
    assert light is not None and light.state is LeaseState.GRANTED
    light.release()


def test_a_slow_read_never_overwrites_a_newer_one():
    """The arbiter thread's pass can read the card, stall, and store late.

    Stored over a newer reading, the stale one makes the next request wait on
    memory that was already freed (a CI flake of the test above).
    """
    arb, fake, _ = make(used_mb=23000, thread=False)
    read_taken, go = threading.Event(), threading.Event()
    devices = fake.devices

    def stalled_devices(max_age_s=1.0):
        reading = devices(max_age_s)
        if threading.current_thread().name == "slow-pass":
            read_taken.set()
            go.wait(5)
        return reading

    fake.devices = stalled_devices
    slow = threading.Thread(target=arb._refresh, name="slow-pass")
    slow.start()
    try:
        assert read_taken.wait(5)
        fake.used_mb = 0
        arb._refresh()
    finally:
        go.set()
        slow.join(5)
    assert arb._devices[0].used_mb == 0


def test_a_cached_read_never_outranks_a_fresh_one_started_before_it():
    """A cached read can return a sample older than a fresh read in flight."""
    arb, fake, _ = make(used_mb=23000, thread=False)
    started, go = threading.Event(), threading.Event()
    devices = fake.devices

    def fresh_read_in_flight(max_age_s=1.0):
        if threading.current_thread().name == "fresh-read":
            started.set()
            go.wait(5)  # the card is sampled after the cached read lands
        return devices(max_age_s)

    fake.devices = fresh_read_in_flight
    fresh = threading.Thread(target=arb._refresh, name="fresh-read")
    fresh.start()
    try:
        assert started.wait(5)
        arb._refresh(cached=True)  # the ledger's cache: still 23 GB
        assert arb._devices[0].used_mb == 23000
        fake.used_mb = 0
    finally:
        go.set()
        fresh.join(5)
    assert arb._devices[0].used_mb == 0


def test_a_stalled_ledger_read_still_stores_the_tenants_it_read_after():
    """Tenants are read after the card: a read stalled on the card reads them last."""
    arb, fake, _ = make(thread=False)
    comfy = FakeComfy(usage=5000)
    arb.register_probe(Tenant.COMFYUI, comfy)
    started, go = threading.Event(), threading.Event()
    devices = fake.devices

    def stalled_devices(max_age_s=1.0):
        if threading.current_thread().name == "stalled-read":
            started.set()
            go.wait(5)
        return devices(max_age_s)

    fake.devices = stalled_devices
    stalled = threading.Thread(target=arb._refresh, name="stalled-read")
    stalled.start()
    try:
        assert started.wait(5)
        arb._refresh(cached=True)
        assert arb._probe_state[Tenant.COMFYUI]["usage"] == 5000
        comfy.usage = 0
    finally:
        go.set()
        stalled.join(5)
    assert arb._probe_state[Tenant.COMFYUI]["usage"] == 0


def test_a_cached_read_that_stalls_never_stores_over_a_fresh_one():
    """The cached pass samples 23 GB, stalls, and the fresh 0 must survive it."""
    arb, fake, _ = make(used_mb=23000, thread=False)
    sampled, go = threading.Event(), threading.Event()
    ram = arb._ram

    def stalled_ram():
        if threading.current_thread().name == "cached-read":
            sampled.set()
            go.wait(5)
        return ram()

    arb._ram = stalled_ram
    cached = threading.Thread(
        target=arb._refresh, kwargs={"cached": True}, name="cached-read"
    )
    cached.start()
    try:
        assert sampled.wait(5)
        fake.used_mb = 0
        arb._refresh()
    finally:
        go.set()
        cached.join(5)
    assert arb._devices[0].used_mb == 0


def test_a_stalled_tenant_read_never_stores_over_a_newer_one():
    """The stalled pass reads ComfyUI at 5000 MB, then a newer pass reads 0."""
    arb, _fake, _ = make(thread=False)
    sampled, go = threading.Event(), threading.Event()

    class StallingComfy(FakeComfy):
        def idle(self):  # the last thing a pass asks a tenant
            if threading.current_thread().name == "stalled-read":
                sampled.set()
                go.wait(5)
            return super().idle()

    comfy = StallingComfy(usage=5000)
    arb.register_probe(Tenant.COMFYUI, comfy)
    stalled = threading.Thread(target=arb._refresh, name="stalled-read")
    stalled.start()
    try:
        assert sampled.wait(5)
        comfy.usage = 0
        arb._refresh()
    finally:
        go.set()
        stalled.join(5)
    assert arb._probe_state[Tenant.COMFYUI]["usage"] == 0


def test_urgent_light_is_fit_checked_only():
    arb, _fake, _ = make(used_mb=23000)
    exclusive = arb.request(
        Tenant.AITOOLKIT, "train", device=CARD, need_mb=8000, kind=LeaseKind.EXCLUSIVE
    )
    urgent = arb.try_light("Face detection", need_mb=0, urgent=True)
    assert urgent is not None
    urgent.release()
    exclusive.release()


def test_light_is_refused_while_heavy_waits_for_memory_but_not_for_a_busy_comfyui():
    arb, _fake, _ = make(used_mb=20000)
    comfy = FakeComfy(usage=0, busy=True)
    arb.register_probe(Tenant.COMFYUI, comfy)
    run = arb.request(Tenant.COMFYUI, "run", need_mb=1000)
    assert run.waiting_reason["code"] == "comfyui_busy"
    light = arb.try_light("Tagging", need_mb=100)
    assert light is not None, "a ComfyUI busy with outside work must not stall tagging"
    light.release()
    run.release()
    heavy = arb.request(Tenant.AITOOLKIT, "train", device=CARD, need_mb=10000)
    assert heavy.waiting_reason["code"] == "vram"
    assert arb.try_light("Tagging", need_mb=100) is None
    heavy.release()


def test_a_light_lease_with_no_card_is_on_the_cpu():
    arb, _fake, _ = make()
    arb.set_pixlstash_on_gpu(False)
    light = arb.try_light("Tagging", need_mb=500)
    assert light.on_cpu and light.device is None
    row = next(r for r in arb.snapshot()["leases"] if r["id"] == light.id)
    assert row["on_cpu"] and row["held_mb"] == 0
    light.release()


def test_a_failed_pass_does_not_end_the_thread_waiting_leases_need(monkeypatch):
    monkeypatch.setattr(arbiter_module, "POLL_S", 0.05)
    arb, fake, _ = make(used_mb=20000)
    lease = arb.request(Tenant.AITOOLKIT, "train", device=CARD, need_mb=8000)
    assert lease.state is LeaseState.WAITING
    real = fake.devices
    failed = []

    def once_then_free(max_age_s=1.0):
        if not failed:
            failed.append(True)
            raise RuntimeError("test-nvml-hiccup")
        fake.used_mb = 0
        return real(max_age_s)

    fake.devices = once_then_free
    arb.kick()
    deadline = time.monotonic() + 5
    while lease.state is LeaseState.WAITING and time.monotonic() < deadline:
        time.sleep(0.02)
    assert failed, "the pass never read the card"
    assert lease.state is LeaseState.GRANTED, "the thread died on one bad reading"
    lease.release()


def end_loop(arb):
    """Wake the loop after the last release, which leaves it to its poll, so
    its thread ends with the test."""
    loop = arb._thread
    arb.kick()
    if loop is not None:
        loop.join(5)
        assert not loop.is_alive()


def test_a_release_grants_the_next_waiter_without_waiting_out_the_poll():
    """The released holder's memory shows only in the next reading; the pass
    that takes it runs on the release, not a poll later."""
    arb, fake, _ = make(used_mb=4000)
    real = fake.devices
    read_by_pass = threading.Event()

    def devices(*args, **kwargs):
        reading = real(*args, **kwargs)
        if threading.current_thread().name == "vram-arbiter":
            read_by_pass.set()
        return reading

    fake.devices = devices
    holder = arb.request(Tenant.AITOOLKIT, "holder", device=CARD, need_mb=16000)
    assert holder.state is LeaseState.GRANTED
    fake.used_mb = 20000
    waiter = arb.request(Tenant.AITOOLKIT, "waiter", device=CARD, need_mb=16000)
    assert waiter.state is LeaseState.WAITING
    # The loop has read the loaded card, so it now sleeps out its poll.
    assert read_by_pass.wait(5)
    fake.used_mb = 4000
    holder.release()
    deadline = time.monotonic() + arbiter_module.POLL_S / 2
    while waiter.state is LeaseState.WAITING and time.monotonic() < deadline:
        time.sleep(0.02)
    assert waiter.state is LeaseState.GRANTED
    waiter.release()
    end_loop(arb)


def test_a_release_with_nothing_waiting_leaves_the_loop_to_its_poll():
    """A light lease ends once per batch; with no lease waiting, its release
    starts no pass that reads the card and the tenants."""
    arb, fake, _ = make(used_mb=4000)
    real = fake.devices
    passes = []

    def devices(*args, **kwargs):
        reading = real(*args, **kwargs)
        if threading.current_thread().name == "vram-arbiter":
            passes.append(reading)
        return reading

    fake.devices = devices
    holder = arb.request(Tenant.AITOOLKIT, "holder", device=CARD, need_mb=8000)
    assert holder.state is LeaseState.GRANTED
    # A granted heavy lease keeps the loop alive once it runs.
    arb.kick()
    deadline = time.monotonic() + 5
    while not passes and time.monotonic() < deadline:
        time.sleep(0.02)
    assert passes
    light = arb.try_light("Tagging", need_mb=0)
    assert light is not None and light.state is LeaseState.GRANTED
    read = len(passes)
    light.release()
    time.sleep(arbiter_module.POLL_S / 4)
    assert len(passes) == read
    holder.release()
    end_loop(arb)


def test_a_card_whose_use_keeps_moving_does_not_spin_the_poll(monkeypatch):
    """A model loading moves the reading every pass; the loop still pauses."""
    monkeypatch.setattr(arbiter_module, "POLL_S", 0.05)
    monkeypatch.setattr(arbiter_module, "MOVED_POLL_S", 0.05, raising=False)
    arb, fake, _ = make(used_mb=20000)
    reads = []
    real = fake.devices

    def moving(max_age_s=1.0):
        reads.append(1)
        fake.used_mb = 20000 + (len(reads) % 2) * 1000
        return real(max_age_s)

    fake.devices = moving
    lease = arb.request(Tenant.AITOOLKIT, "train", device=CARD, need_mb=8000)
    time.sleep(0.5)
    lease.release()
    # About ten at one pass per 0.05 s; a loop with no pause makes hundreds.
    assert len(reads) < 40, f"{len(reads)} passes in half a second"


def test_pixlstash_cap_limits_only_pixlstash():
    arb, _fake, _ = make()
    arb.set_pixlstash_cap_gb(2)
    first = arb.try_light("Tagging", need_mb=1500)
    assert first is not None
    assert arb.try_light("OCR", need_mb=1000) is None
    run = arb.request(Tenant.AITOOLKIT, "train", device=CARD, need_mb=8000)
    assert run.state is LeaseState.GRANTED
    run.release()
    first.release()


def test_ram_is_checked_for_leases_that_state_it():
    arb, _fake, _ = make()
    lease = arb.request(
        Tenant.AITOOLKIT, "train", device=CARD, need_mb=1000, ram_mb=40000
    )
    assert lease.waiting_reason["code"] == "ram"
    lease.release()


def test_unmeasurable_card_runs_heavy_one_at_a_time_and_light_freely():
    arb, _fake, _ = make(measurable=False)
    first = arb.request(Tenant.AITOOLKIT, "train", device=CARD, need_mb=99999)
    assert first.state is LeaseState.GRANTED
    arb.register_probe(Tenant.COMFYUI, FakeComfy(usage=None))
    second = arb.request(Tenant.COMFYUI, "run", need_mb=1)
    assert second.waiting_reason["code"] == "unmeasurable"
    assert arb.try_light("Tagging", need_mb=500) is not None
    first.release()
    assert second.state is LeaseState.GRANTED
    second.release()


def test_unmeasured_comfyui_run_keeps_other_tenants_off_but_not_comfyui():
    arb, _fake, _ = make()
    arb.register_probe(Tenant.COMFYUI, FakeComfy(usage=0))
    unmeasured = arb.request(Tenant.COMFYUI, "new workflow", need_mb=0, alone=True)
    assert unmeasured.state is LeaseState.GRANTED
    again = arb.request(Tenant.COMFYUI, "another run", need_mb=4000)
    assert again.state is LeaseState.GRANTED
    train = arb.request(Tenant.AITOOLKIT, "train", device=CARD, need_mb=1000)
    assert train.waiting_reason["code"] == "exclusive_held"
    for lease in (train, again, unmeasured):
        lease.release()


def test_cancel_withdraws_a_waiting_lease_and_leaves_a_granted_one_alone():
    arb, _fake, _ = make(used_mb=20000)
    granted = arb.request(Tenant.AITOOLKIT, "running", device=CARD, need_mb=100)
    waiting = arb.request(Tenant.AITOOLKIT, "waiting", device=CARD, need_mb=20000)
    # Granted a moment before the owner pressed Cancel: its work is running.
    assert arb.cancel(granted.id) is None
    assert granted.state is LeaseState.GRANTED
    assert arb.cancel(waiting.id) is waiting
    assert waiting.state is LeaseState.RELEASED
    granted.release()


def test_run_anyway_grants_one_and_keeps_the_others_in_order():
    arb, _fake, _ = make(used_mb=20000)
    first = arb.request(Tenant.AITOOLKIT, "first", device=CARD, need_mb=10000)
    second = arb.request(Tenant.AITOOLKIT, "second", device=CARD, need_mb=10000)
    third = arb.request(Tenant.AITOOLKIT, "third", device=CARD, need_mb=10000)
    arb.run_anyway(second.id)
    assert second.state is LeaseState.GRANTED
    assert first.state is LeaseState.WAITING
    assert third.waiting_reason["code"] == "fifo"
    assert third.waiting_reason["blocked_by"][0]["label"] == "first"
    for lease in (first, second, third):
        lease.release()


def test_reclaim_ladder_yields_pixlstash_then_frees_comfyui():
    arb, fake, usage = make(used_mb=20000, pixl_usage=6000, thread=False)
    comfy = FakeComfy(usage=8000)
    arb.register_probe(Tenant.COMFYUI, comfy)
    yielded = []

    def yielder(lease):
        yielded.append(lease.id)
        usage["mb"] = 0
        fake.used_mb = 14000
        return ["TagTask"]

    arb.add_yielder(yielder)
    lease = arb.request(Tenant.AITOOLKIT, "train", device=CARD, need_mb=15000)
    assert lease.state is LeaseState.WAITING
    assert arb._reclaim_step()
    assert yielded == [lease.id]
    assert arb.snapshot()["preempted"][0]["worker_type"] == "TagTask"
    arb._refresh()
    with arb._lock:
        arb._evaluate_locked()
    assert lease.state is LeaseState.WAITING, "still short after PixlStash yields"
    assert arb._reclaim_step()
    assert comfy.freed == 1
    fake.used_mb = 6000
    arb._refresh()
    with arb._lock:
        arb._evaluate_locked()
    assert lease.state is LeaseState.GRANTED
    assert arb.snapshot()["preempted"] == []
    lease.release()


def _quit_scene(need_mb, **comfy):
    """15000 MB of other apps and an idle ComfyUI holding 8000, which keeps
    1500 (its CUDA context) after /free: 348 MB of budget as it stands."""
    arb, fake, _ = make(used_mb=23000, thread=False)
    probe = FakeComfy(usage=8000, kept=1500, **comfy)
    arb.register_probe(Tenant.COMFYUI, probe)
    lease = arb.request(Tenant.AITOOLKIT, "train", device=CARD, need_mb=need_mb)

    def settle():
        fake.used_mb = 15000 + probe.usage
        arb._refresh()
        with arb._lock:
            arb._evaluate_locked()

    return arb, probe, lease, settle


def test_comfyui_is_quit_only_with_the_owners_yes_and_only_once_it_unloaded():
    """#2558: /free cannot release ComfyUI's CUDA context. A run short by
    less than ComfyUI holds, but more than an unload frees, waits for it to be
    closed, and is offered the quit; the ladder quits it only once allowed."""
    arb, probe, lease, settle = _quit_scene(8000, can_quit=True)
    assert arb.training_room(CARD)["comfyui"] == {
        "kept_mb": 1500,
        "held_mb": 8000,
        "can_quit": True,
        "busy": False,
        "jobs": 0,
    }
    reason = lease.waiting_reason
    assert reason["code"] == "vram"
    # 348 free + 6500 an unload frees: 1152 short of 8000.
    assert reason["comfyui_closing"]["short_mb"] == 8000 - (budget(1576) + 6500)
    assert "quit_comfyui" in reason["actions"]
    assert reason["text"].startswith("Needs ComfyUI closed")
    assert arb._reclaim_step() and probe.freed == 1, "it unloads first"
    settle()
    assert lease.state is LeaseState.WAITING
    assert not arb._reclaim_step(), "no yes, no quit"
    assert probe.quits == 0
    lease.allow_comfyui_quit()
    settle()
    assert "quit_comfyui" not in lease.waiting_reason["actions"]
    assert lease.waiting_reason["comfyui_closing"]["allowed"] is True
    assert arb._reclaim_step() and probe.quits == 1
    assert [w["code"] for w in lease.warnings] == ["comfyui_quit"]
    settle()
    assert lease.state is LeaseState.GRANTED
    lease.release()


def test_a_quit_that_fails_says_so_and_can_be_asked_again():
    arb, probe, lease, settle = _quit_scene(8000, can_quit=True)
    probe.quit_works = False
    lease.allow_comfyui_quit()
    while arb._reclaim_step():
        settle()
    assert probe.quits == 1
    assert [w["code"] for w in lease.warnings] == ["comfyui_quit_failed"]
    settle()
    assert lease.state is LeaseState.WAITING
    assert "quit_comfyui" in lease.waiting_reason["actions"], "offered again"
    probe.quit_works = True
    lease.allow_comfyui_quit()
    settle()
    assert arb._reclaim_step() and probe.quits == 2
    settle()
    assert lease.state is LeaseState.GRANTED
    lease.release()


def test_comfyui_is_never_quit_when_an_unload_is_enough_or_it_is_busy():
    # An unload frees 6500, enough for 6000: no offer, no quit, though allowed.
    arb, probe, lease, settle = _quit_scene(6000, can_quit=True)
    assert lease.waiting_reason["comfyui_closing"] is None
    lease.allow_comfyui_quit()
    while lease.state is LeaseState.WAITING and arb._reclaim_step():
        settle()
    assert lease.state is LeaseState.GRANTED and probe.quits == 0
    lease.release()

    # Busy with work PixlStash did not submit: never quit mid-job.
    arb, probe, lease, settle = _quit_scene(8000, can_quit=True, idle=False, busy=True)
    lease.allow_comfyui_quit()
    settle()
    assert not arb._reclaim_step()
    assert probe.quits == 0 and lease.state is LeaseState.WAITING
    lease.release()

    # One PixlStash cannot close (Docker, no pid): named, but never offered.
    arb, probe, lease, settle = _quit_scene(8000)
    assert lease.waiting_reason["comfyui_closing"]["can_quit"] is False
    assert "quit_comfyui" not in lease.waiting_reason["actions"]
    lease.release()

    # Short even with ComfyUI gone: nothing to ask of it.
    arb, probe, lease, settle = _quit_scene(9000, can_quit=True)
    assert lease.waiting_reason["comfyui_closing"] is None
    lease.release()


def test_a_lease_shows_comfyuis_jobs_then_its_clear_then_the_outcome():
    """The Tasks row's phase track: ComfyUI's jobs, the clear with what it
    freed, then still short (and offered the quit) or granted."""
    arb, probe, lease, settle = _quit_scene(8000, can_quit=True, idle=False)
    probe.queued = 2
    settle()

    def clear():
        return arb.snapshot()["leases"][0]["comfyui_clear"]

    assert clear() == {"phase": "jobs", "jobs": 2, "freed_mb": None, "failed": False}
    assert arb.snapshot()["comfyui"] == {
        "device": CARD,
        "held_mb": 8000,
        "idle": False,
        "jobs": 2,
    }
    assert not arb._reclaim_step(), "never cleared mid-job"
    probe.is_idle, probe.queued = True, 0
    settle()
    assert clear()["phase"] == "clearing"
    assert arb._reclaim_step() and probe.freed == 1
    settle()
    assert lease.state is LeaseState.WAITING
    assert clear() == {"phase": "cleared", "jobs": 0, "freed_mb": 6500, "failed": False}
    assert "quit_comfyui" in lease.waiting_reason["actions"]
    lease.release()

    arb, probe, lease, settle = _quit_scene(6000)
    assert clear()["phase"] == "clearing"
    assert arb._reclaim_step()
    settle()
    assert lease.state is LeaseState.GRANTED
    assert clear() == {"phase": "done", "jobs": 0, "freed_mb": 6500, "failed": False}
    lease.release()

    # An unload ComfyUI refused (a job arrived meanwhile) is said, not shown
    # as clearing for ever.
    arb, probe, lease, settle = _quit_scene(6000)
    probe.reclaim_works = False
    assert arb._reclaim_step()
    settle()
    assert clear() == {"phase": "cleared", "jobs": 0, "freed_mb": 0, "failed": True}
    lease.release()

    # A read that raises after the unload still ends the record.
    arb, probe, lease, settle = _quit_scene(6000)

    def unreadable():
        raise RuntimeError("stats unreadable")

    probe.usage_mb = lambda: probe.usage
    probe.reclaim = lambda: setattr(probe, "usage_mb", unreadable) or True
    assert arb._reclaim_step()
    assert lease.comfyui_clear["failed"] is True
    probe.usage_mb = lambda: 1500
    settle()
    assert clear()["phase"] == "cleared"
    lease.release()

    # Only the lease the ladder clears for has a track: one behind it waits
    # its turn (fifo), and is never told ComfyUI is clearing for it.
    arb, probe, lease, settle = _quit_scene(8000, idle=False)
    behind = arb.request(Tenant.AITOOLKIT, "train 2", device=CARD, need_mb=8000)
    settle()
    rows = {row["id"]: row for row in arb.snapshot()["leases"]}
    assert rows[lease.id]["comfyui_clear"]["phase"] == "jobs"
    assert rows[behind.id]["comfyui_clear"] is None
    behind.release()
    lease.release()

    # Nothing to give: no ComfyUI memory on the card, no track.
    arb, _fake, _ = make(used_mb=23000, thread=False)
    lease = arb.request(Tenant.AITOOLKIT, "train", device=CARD, need_mb=8000)
    assert arb.snapshot()["leases"][0]["comfyui_clear"] is None
    assert arb.snapshot()["comfyui"] is None
    lease.release()


def test_comfyui_is_never_asked_to_free_for_its_own_run():
    arb, _fake, usage = make(used_mb=23000, pixl_usage=None, thread=False)
    comfy = FakeComfy(usage=8000)
    arb.register_probe(Tenant.COMFYUI, comfy)
    lease = arb.request(Tenant.COMFYUI, "run", need_mb=20000)
    assert lease.state is LeaseState.WAITING
    while arb._reclaim_step():
        pass
    assert comfy.freed == 0
    lease.release()


def test_a_comfyui_run_short_of_only_comfyuis_own_memory_goes_once_pixlstash_yields():
    """ComfyUI holds the card: a run short by less than that is ComfyUI's to
    fit, so other apps moving by a few hundred MB never hold it."""
    # 23000 used: ComfyUI 19000, other apps 4000. ComfyUI's budget is 19348.
    arb, _fake, _ = make(used_mb=23000, thread=False)
    comfy = FakeComfy(usage=19000)
    arb.register_probe(Tenant.COMFYUI, comfy)
    yielded = []
    arb.add_yielder(lambda lease: yielded.append(lease.id) or [])
    lease = arb.request(Tenant.COMFYUI, "run", need_mb=19800)
    assert lease.waiting_reason["code"] == "vram", "PixlStash moves off first"
    assert arb._reclaim_step()
    with arb._lock:
        arb._evaluate_locked()
    assert yielded == [lease.id]
    assert lease.state is LeaseState.GRANTED
    assert comfy.freed == 0
    # Anyone else still waits, short by far less than ComfyUI holds: it is
    # not their memory to manage.
    train = arb.request(Tenant.AITOOLKIT, "train", device=CARD, need_mb=1000)
    assert arb._reclaim_step()
    with arb._lock:
        arb._evaluate_locked()
    assert train.state is LeaseState.WAITING
    for held in (train, lease):
        held.release()
    # Short by more than the margin, however much ComfyUI holds: it waits.
    comfy.usage = 19000
    over = arb.request(Tenant.COMFYUI, "over", need_mb=19348 + MARGIN + 1)
    while arb._reclaim_step():
        with arb._lock:
            arb._evaluate_locked()
    assert over.waiting_reason["code"] == "vram"
    over.release()
    # Short by more than ComfyUI holds, other apps fill the card: it waits.
    comfy.usage = 400
    big = arb.request(Tenant.COMFYUI, "big", need_mb=1500)
    while arb._reclaim_step():
        with arb._lock:
            arb._evaluate_locked()
    assert big.waiting_reason["code"] == "vram"
    big.release()


def test_exclusive_makes_pixlstash_yield_before_it_is_granted():
    arb, _fake, _ = make(thread=False)
    yielded = []
    arb.add_yielder(lambda lease: yielded.append(lease.id) or [])
    arb.register_probe(Tenant.COMFYUI, FakeComfy(usage=0))
    lease = arb.request(Tenant.COMFYUI, "alone", kind=LeaseKind.EXCLUSIVE)
    assert lease.state is LeaseState.WAITING
    arb._reclaim_step()
    with arb._lock:
        arb._evaluate_locked()
    assert yielded == [lease.id]
    assert lease.state is LeaseState.GRANTED
    lease.release()


def test_wait_returns_on_grant_from_another_thread():
    arb, fake, _ = make(used_mb=20000)
    lease = arb.request(Tenant.AITOOLKIT, "train", device=CARD, need_mb=10000)
    fake.used_mb = 0
    done = threading.Event()
    threading.Thread(target=lambda: (lease.wait(timeout=10), done.set())).start()
    arb.kick()
    assert done.wait(10)
    assert lease.state is LeaseState.GRANTED
    lease.release()


def test_events_announce_heavy_changes_only():
    arb, _fake, _ = make(used_mb=20000)
    events = []
    arb.add_listener(events.append)
    arb.try_light("Tagging", need_mb=0)
    lease = arb.request(Tenant.AITOOLKIT, "train", device=CARD, need_mb=10000)
    lease.release()
    assert [e["change"] for e in events] == ["waiting", "released"]


def test_remote_tenant_is_granted_at_once():
    arb, _fake, _ = make(used_mb=24000)
    arb.register_probe(Tenant.COMFYUI, FakeComfy(device=None))
    lease = arb.request(Tenant.COMFYUI, "remote", need_mb=99999)
    assert lease.state is LeaseState.GRANTED
    assert lease.device is None
    lease.release()


@pytest.mark.parametrize("constant", [True, False])
def test_rollback_constant_grants_everything(monkeypatch, constant):
    monkeypatch.setattr(arbiter_module, "VRAM_ORCHESTRATION_ENFORCING", constant)
    fake = FakeLedger(used_mb=24000)
    arb = ResourceArbiter(fake, usage=lambda: None, ram_reader=lambda: {})
    lease = arb.request(Tenant.AITOOLKIT, "train", device=CARD, need_mb=10000)
    assert (lease.state is LeaseState.GRANTED) is (not constant)
    assert (arb.try_light("Tagging", need_mb=10000) is not None) is (not constant)
    lease.release()


# ── choosing PixlStash's GPU (gpu_select) ───────────────────────────────────


def _gpu(uuid, total_mb, name="NVIDIA GeForce RTX 3060"):
    return {
        "uuid": uuid,
        "name": name,
        "vendor": "nvidia",
        "total_mb": total_mb,
        "free_mb": total_mb,
        "integrated": False,
        "backend": "cu128",
    }


BIG = _gpu("GPU-big", 24576, "NVIDIA GeForce RTX 4090")
SPARE = _gpu("GPU-spare", 12288)
TINY = _gpu("GPU-tiny", 2048, "NVIDIA GeForce GT 1030")


def test_auto_takes_a_spare_comfyui_is_not_on():
    chosen, reason = gpu_select.choose([BIG, SPARE], "auto", "GPU-big")
    assert chosen == "GPU-spare"
    assert "RTX 3060" in reason


def test_auto_assumes_comfyui_on_the_first_card_when_never_seen():
    assert gpu_select.choose([BIG, SPARE], "auto", None)[0] == "GPU-spare"


def test_auto_shares_the_biggest_card_when_no_spare_is_big_enough():
    chosen, reason = gpu_select.choose([BIG, TINY], "auto", "GPU-big")
    assert chosen == "GPU-big"
    assert "no other GPU has 4 GB" in reason


@pytest.mark.parametrize(
    ("first_mb", "ages", "expected"),
    [
        (8188, ((8, 9), (6, 1)), "GPU-0"),
        (8188, ((8, 9), None), "GPU-1"),
        (8188, ((6, 1), (6, 1)), "GPU-1"),
        # A T400: new enough, but nothing fits on it.
        (2048, ((7, 5), (6, 1)), "GPU-1"),
        (4040, ((8, 6), (6, 1)), "GPU-0"),
    ],
    ids=[
        "too-old",
        "age-unknown",
        "all-too-old",
        "newer-but-too-small",
        "4-gb-card-that-reports-less",
    ],
)
def test_auto_passes_over_a_bigger_card_too_old_for_the_models(
    first_mb, ages, expected
):
    """An RTX 4060 with ComfyUI on it, beside a GTX 1080 Ti: on the bigger card
    every model but JoyCaption would run on the CPU."""
    nvml = _two_card_nvml(
        nvmlDeviceGetMemoryInfo=lambda handle: SimpleNamespace(
            total=(first_mb, 11264)[handle] * 1024 * 1024, free=0
        ),
        nvmlDeviceGetCudaComputeCapability=lambda handle: ages[handle],
    )
    assert gpu_select.choose(gpu_select.inventory(nvml), "auto", None)[0] == expected


def test_a_chosen_gpu_wins_and_a_vanished_one_falls_back_to_auto():
    assert gpu_select.choose([BIG, SPARE], "GPU-big", "GPU-big")[0] == "GPU-big"
    assert gpu_select.choose([BIG, SPARE], "GPU-gone", "GPU-big")[0] == "GPU-spare"


def test_apply_sets_the_visible_device_and_an_own_setting_wins(monkeypatch, tmp_path):
    # apply() writes os.environ itself, which monkeypatch cannot undo.
    monkeypatch.setattr(os, "environ", os.environ.copy())
    config = tmp_path / "server-config.json"
    config.write_text('{"compute_gpu": "auto", "comfyui_gpu_uuid": "GPU-big"}')
    monkeypatch.setattr(gpu_select, "inventory", lambda nvml=None: [BIG, SPARE])
    monkeypatch.delenv("CUDA_VISIBLE_DEVICES", raising=False)
    monkeypatch.delenv("CUDA_DEVICE_ORDER", raising=False)
    monkeypatch.delenv(gpu_select.RESOLVED_ENV, raising=False)
    # A GPU test earlier in the process may have started CUDA; apply refuses
    # then, which is the guard being exercised second.
    monkeypatch.setattr(gpu_select, "cuda_driver_loaded", lambda: False)
    assert gpu_select.apply(str(config)) == "GPU-spare"
    assert os.environ["CUDA_VISIBLE_DEVICES"] == "GPU-spare"
    # Kept for app.main to log again once logging is set up.
    assert gpu_select.NOTE[0] == logging.INFO
    assert "GPU-spare" in gpu_select.NOTE[1]
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "1")
    assert gpu_select.apply(str(config)) is None
    assert os.environ["CUDA_VISIBLE_DEVICES"] == "1"
    # CUDA's card 1 is then the one NVML, which measures it, calls 1.
    assert os.environ["CUDA_DEVICE_ORDER"] == "PCI_BUS_ID"
    monkeypatch.setenv("CUDA_DEVICE_ORDER", "FASTEST_FIRST")
    assert gpu_select.apply(str(config)) is None
    assert os.environ["CUDA_DEVICE_ORDER"] == "FASTEST_FIRST", "the owner's own wins"
    monkeypatch.delenv("CUDA_VISIBLE_DEVICES")
    monkeypatch.setattr(gpu_select, "cuda_driver_loaded", lambda: True)
    assert gpu_select.apply(str(config)) is None, "too late once CUDA started"
    assert "CUDA_VISIBLE_DEVICES" not in os.environ
    assert gpu_select.NOTE[0] == logging.ERROR


@pytest.mark.parametrize(
    "mapped, expected",
    [
        ("/usr/lib/x86_64-linux-gnu/libcuda.so.570.86.10", True),
        ("/opt/libcuda.so-tools/libfoo.so", False),
        ("/usr/lib/libcudart.so.12", False),
        ("[heap]", False),
    ],
    ids=["driver", "directory-name", "runtime-not-driver", "anonymous"],
)
@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")
def test_cuda_has_started_once_its_driver_is_mapped(
    monkeypatch, tmp_path, mapped, expected
):
    maps = tmp_path / "maps"
    maps.write_text(
        "7f00-7f01 r-xp 00000000 08:01 1234 /usr/lib/libc.so.6\n"
        f"7f02-7f03 r-xp 00000000 08:01 5678 {mapped}\n"
    )
    monkeypatch.setattr(gpu_select, "_PROCESS_MAPS", str(maps))

    assert gpu_select.cuda_driver_loaded() is expected


def test_one_gpu_is_nothing_to_choose(monkeypatch, tmp_path):
    # apply() writes os.environ itself, which monkeypatch cannot undo.
    monkeypatch.setattr(os, "environ", os.environ.copy())
    monkeypatch.setattr(gpu_select, "inventory", lambda nvml=None: [BIG])
    monkeypatch.delenv("CUDA_VISIBLE_DEVICES", raising=False)
    assert gpu_select.apply(str(tmp_path / "missing.json")) is None
    assert "CUDA_VISIBLE_DEVICES" not in os.environ


def test_the_gpu_is_chosen_before_anything_starts_cuda():
    """CUDA started ahead of gpu_select makes the choice a silent no-op."""
    probe = (
        "import sys; import pixlstash.gpu_select as g; "
        "assert 'torch' not in sys.modules, 'gpu_select loads torch'; "
        "assert 'onnxruntime' not in sys.modules, 'gpu_select loads onnxruntime'; "
        "assert not g.cuda_driver_loaded(), 'gpu_select starts CUDA'"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe], capture_output=True, text=True, timeout=120
    )
    assert result.returncode == 0, result.stderr
    # And app.py applies it before its first import that reaches the server.
    source = (Path(gpu_select.__file__).parent / "app.py").read_text()
    applied = source.index("gpu_select.apply()")
    assert applied < source.index("from pixlstash.server import")
    assert applied < source.index("from pixlstash.pixl_logging import")


def test_an_unreachable_comfyui_is_not_taken_for_a_remote_one(monkeypatch):
    """Remote is granted unchecked; a ComfyUI never reached must not be."""
    import requests

    from pixlstash.resources import comfyui_tenant
    from pixlstash.resources.comfyui_tenant import ComfyUIProbe

    def unreachable(path):
        raise requests.ConnectionError("test-unreachable")

    monkeypatch.setattr(comfyui_tenant, "ledger", FakeLedger)
    probe = ComfyUIProbe("test-client")
    probe.watch("http://comfy.invalid")
    probe._get = unreachable
    # Taken as sharing PixlStash's card, so its runs are fit-checked.
    assert probe.device() == CARD
    assert probe._mapping[0] == 0.0, "an unreachable answer was cached"


def test_comfyuis_reading_counts_only_on_the_card_its_lease_holds():
    arb, _fake, _ = make()
    arb.register_probe(Tenant.COMFYUI, FakeComfy(usage=9000, device="GPU-other"))
    arb.kick()
    lease = arb.request(Tenant.COMFYUI, "run", device=CARD, need_mb=3000)
    assert lease.state is LeaseState.GRANTED
    with arb._lock:
        arb._probe_state[Tenant.COMFYUI] = {"device": "GPU-other", "usage": 9000}
        assert arb._held_mb_locked(lease) == 3000
        arb._probe_state[Tenant.COMFYUI] = {"device": CARD, "usage": 9000}
        assert arb._held_mb_locked(lease) == 9000
    lease.release()


def test_a_failed_comfyui_read_stands_longer_than_a_good_one(monkeypatch):
    """A hung ComfyUI must not cost a timeout on every progress poll."""
    import requests

    from pixlstash.resources import comfyui_tenant
    from pixlstash.resources.comfyui_tenant import ComfyUIProbe

    calls = []

    def hung(path):
        calls.append(path)
        raise requests.Timeout("test-hung")

    now = [1000.0]
    monkeypatch.setattr(comfyui_tenant.time, "monotonic", lambda: now[0])
    probe = ComfyUIProbe("test-client")
    probe.watch("http://comfy.invalid")
    probe._get = hung
    assert probe.stats() is None
    now[0] += comfyui_tenant.STATS_TTL_S * 3
    assert probe.stats() is None
    assert calls == ["/system_stats"], "a failed read was asked again a second later"
    assert probe.stats(max_age_s=0.0) is None
    assert len(calls) == 2, "an explicit fresh read must still ask"


def test_a_read_failing_partway_through_the_card_match_is_not_cached_as_remote(
    monkeypatch,
):
    import requests

    from pixlstash.resources import comfyui_tenant
    from pixlstash.resources.comfyui_tenant import ComfyUIProbe

    mb = 1024 * 1024
    reads = iter(
        [
            {
                "devices": [
                    {
                        "name": "cuda:0 Test GPU",
                        "vram_total": TOTAL * mb,
                        "vram_free": TOTAL * mb,
                    }
                ]
            }
        ]
    )

    def first_read_only(path):
        try:
            return next(reads)
        except StopIteration:
            raise requests.ConnectionError("test-timeout") from None

    monkeypatch.setattr(comfyui_tenant, "ledger", FakeLedger)
    monkeypatch.setattr(comfyui_tenant.time, "sleep", lambda s: None)
    probe = ComfyUIProbe("test-client")
    probe.watch("http://comfy.invalid")
    probe._get = first_read_only
    # Never mapped, so taken as sharing PixlStash's card, not as remote.
    assert probe.device() == CARD
    assert probe._mapping[0] == 0.0, "a failed second read was cached as remote"


def _comfy_stats(total_mb, free_mb, torch_mb=0):
    mb = 1024 * 1024
    return {
        "devices": [
            {
                "name": "cuda:0 Test GPU : cudaMallocAsync",
                "vram_total": total_mb * mb,
                "vram_free": free_mb * mb,
                "torch_vram_total": torch_mb * mb,
            }
        ]
    }


def test_a_comfyui_reporting_cudas_smaller_card_total_is_still_on_this_card(
    monkeypatch,
):
    """CUDA's total leaves out what the driver keeps back (439 MB on a 32 GB
    card): a ComfyUI on this machine taken for a remote one has its memory
    drawn as other apps', and its runs granted unchecked."""
    from pixlstash.resources import comfyui_tenant
    from pixlstash.resources.comfyui_tenant import ComfyUIProbe

    monkeypatch.setattr(comfyui_tenant, "ledger", FakeLedger)
    monkeypatch.setattr(comfyui_tenant.time, "sleep", lambda s: None)
    probe = ComfyUIProbe("test-client")
    probe.watch("http://comfy.invalid")
    probe._get = lambda path: _comfy_stats(TOTAL - 439, TOTAL)
    assert probe.device() == CARD


class _ProcessLedger(FakeLedger):
    def __init__(self, processes):
        super().__init__()
        self.by_card = processes

    def processes(self, uuid=None):
        # As the ledger: no card means every card.
        if uuid is None:
            return {
                pid: mb for card in self.by_card.values() for pid, mb in card.items()
            }
        return dict(self.by_card.get(uuid, {}))


def test_comfyuis_figure_is_its_process_when_its_weights_live_outside_torch(
    monkeypatch,
):
    """Dynamic VRAM (comfy-aimdo) keeps the weights outside torch's allocator:
    ``torch_vram_total`` reads 160 MB while the process holds 13 GB."""
    from pixlstash.resources import comfyui_tenant
    from pixlstash.resources.comfyui_tenant import ComfyUIProbe

    ports = {4242: 8188, 5151: 7801}

    class FakeProcess:
        def __init__(self, pid):
            self.pid = pid

        def net_connections(self, kind="inet"):
            return [
                SimpleNamespace(status=psutil.CONN_LISTEN, laddr=()),
                SimpleNamespace(
                    status=psutil.CONN_LISTEN,
                    laddr=SimpleNamespace(port=ports[self.pid]),
                ),
            ]

    # The listener is not the largest process: the port picks it, not size.
    fake = _ProcessLedger({CARD: {5151: 20000, 4242: 13254}})
    monkeypatch.setattr(comfyui_tenant, "ledger", lambda: fake)
    monkeypatch.setattr(comfyui_tenant.time, "sleep", lambda s: None)
    monkeypatch.setattr(comfyui_tenant.psutil, "Process", FakeProcess)
    probe = ComfyUIProbe("test-client")
    probe.watch("http://comfy.invalid:8188")
    probe._get = lambda path: _comfy_stats(TOTAL, TOTAL, torch_mb=160)

    assert probe.device() == CARD
    assert probe.usage_mb() == 13254, "the process listening on ComfyUI's port"

    # NVML cannot attribute memory here (WDDM, Docker): the allocator stands.
    fake.by_card = {}
    assert probe.usage_mb() == 160

    # Nothing on the card listens on ComfyUI's port (a forwarding launcher).
    fake.by_card = {CARD: {5151: 20000}}
    assert probe.usage_mb() == 160

    # No allocator figure at all: the process's stands, and with neither
    # ComfyUI's memory is unread, not zero.
    stats = _comfy_stats(TOTAL, TOTAL)
    del stats["devices"][0]["torch_vram_total"]
    probe._get = lambda path: stats
    probe._stats = (0.0, None)
    fake.by_card = {CARD: {4242: 13254}}
    assert probe.usage_mb() == 13254
    fake.by_card = {}
    assert probe.usage_mb() is None
    probe._get = lambda path: _comfy_stats(TOTAL, TOTAL, torch_mb=160)
    probe._stats = (0.0, None)

    # Never the card of a remote ComfyUI, whatever runs here on that port.
    fake.by_card = {CARD: {4242: 13254}}
    probe._mapping = (probe._mapping[0], None)
    assert probe.usage_mb() == 160


def test_comfyui_keeps_the_least_it_held_and_quits_only_its_own_idle_process(
    monkeypatch,
):
    """#2558: ``kept_mb`` is the floor /free cannot go under, and ``quit``
    terminates the process listening on ComfyUI's port, only when idle."""
    from pixlstash.resources import comfyui_tenant
    from pixlstash.resources.comfyui_tenant import ComfyUIProbe

    ended = []

    class FakeProcess:
        def __init__(self, pid):
            self.pid = pid

        def net_connections(self, kind="inet"):
            port = 8188 if self.pid == 4242 else 7801
            return [
                SimpleNamespace(
                    status=psutil.CONN_LISTEN, laddr=SimpleNamespace(port=port)
                )
            ]

        def terminate(self):
            ended.append(self.pid)

        def wait(self, timeout=None):
            return 0

    fake = _ProcessLedger({CARD: {4242: 13254, 5151: 900}})
    monkeypatch.setattr(comfyui_tenant, "ledger", lambda: fake)
    monkeypatch.setattr(comfyui_tenant.time, "sleep", lambda s: None)
    monkeypatch.setattr(comfyui_tenant.psutil, "Process", FakeProcess)
    queue = {"queue_running": [], "queue_pending": []}
    probe = ComfyUIProbe("test-client")
    probe.watch("http://comfy.invalid:8188")
    probe._get = lambda path: (
        queue if path == "/queue" else _comfy_stats(TOTAL, TOTAL, torch_mb=160)
    )
    assert probe.device() == CARD
    assert probe.kept_mb() is None and not probe.can_quit()
    assert probe.usage_mb() == 13254
    fake.by_card[CARD][4242] = 780
    probe._stats = (0.0, None)
    assert probe.usage_mb() == 780
    fake.by_card[CARD][4242] = 9000
    probe._stats = (0.0, None)
    assert probe.usage_mb() == 9000
    assert probe.kept_mb() == 780, "the least seen, not the latest"
    assert probe.can_quit()

    queue["queue_running"] = [[0, "p", {}, {"client_id": "someone-else"}]]
    probe._queue = (0.0, None)
    assert not probe.quit() and ended == [], "never mid-job"
    queue["queue_running"] = []
    probe._queue = (0.0, None)
    assert probe.quit() and ended == [4242], "the listener, not the other pid"
    assert not probe.can_quit()
    assert probe.kept_mb() is None, "the next ComfyUI has its own floor"


def test_the_ledger_lists_one_cards_processes_without_its_own():
    mb = 1024 * 1024
    # Counted from our own number: a fixed one is ours now and then.
    own = os.getpid()
    on_card = {
        0: [(own, 900), (own + 1, 13254)],
        1: [(own + 2, 800), (own + 3, None)],
    }
    nvml = SimpleNamespace(
        nvmlInit=lambda: None,
        nvmlDeviceGetCount=lambda: 2,
        nvmlDeviceGetHandleByIndex=lambda index: index,
        nvmlDeviceGetUUID=lambda handle: f"GPU-{handle}",
        nvmlDeviceGetComputeRunningProcesses=lambda handle: [
            SimpleNamespace(pid=pid, usedGpuMemory=used and used * mb)
            for pid, used in on_card[handle]
        ],
        NVML_VALUE_NOT_AVAILABLE=-1,
    )
    ledger = Ledger(nvml)
    assert ledger.processes("GPU-0") == {own + 1: 13254}
    assert ledger.processes("GPU-1") == {own + 2: 800}, "not available is no figure"
    assert ledger.processes() == {own + 1: 13254, own + 2: 800}
    assert ledger.own_mb("GPU-0") == 900, "its own figure, only for itself"
    assert ledger.own_mb("GPU-1") is None


def _two_card_nvml(**calls):
    mb = 1024 * 1024
    nvml = SimpleNamespace(
        nvmlInit=lambda: None,
        nvmlDeviceGetCount=lambda: 2,
        nvmlDeviceGetHandleByIndex=lambda index: index,
        nvmlDeviceGetUUID=lambda handle: f"GPU-{handle}",
        nvmlDeviceGetName=lambda handle: f"Card {handle}",
        nvmlDeviceGetMemoryInfo=lambda handle: SimpleNamespace(
            total=16_000 * mb, used=4_000 * mb
        ),
        nvmlDeviceGetComputeRunningProcesses=lambda handle: (
            [SimpleNamespace(pid=os.getpid(), usedGpuMemory=1_200 * mb)]
            if handle == 1
            else []
        ),
        NVML_VALUE_NOT_AVAILABLE=-1,
    )
    for name, call in calls.items():
        setattr(nvml, name, call)
    return nvml


def test_a_card_whose_capability_cannot_be_read_is_still_listed():
    """``nvidia-smi``, which answers during a suspend, has no such call; the
    capability is only a hint, so the card's memory reading stands."""

    def capability(handle):
        if handle == 1:
            raise RuntimeError("NVML_ERROR_NOT_SUPPORTED")
        return (8, 9)

    readings = Ledger(
        _two_card_nvml(nvmlDeviceGetCudaComputeCapability=capability)
    ).devices(max_age_s=0.0)

    assert [(r.uuid, r.free_mb, r.compute_capability) for r in readings] == [
        ("GPU-0", 12_000, (8, 9)),
        ("GPU-1", 12_000, None),
    ]


def test_the_ledger_reads_one_cards_utilisation():
    rates = {0: 10, 1: 73}
    ledger = Ledger(
        _two_card_nvml(
            nvmlDeviceGetUtilizationRates=lambda handle: SimpleNamespace(
                gpu=rates[handle]
            )
        )
    )

    assert ledger.utilization("GPU-1") == 73.0
    assert ledger.utilization("GPU-9") is None


def test_no_utilisation_is_read_from_nvidia_smi_during_a_suspend():
    """A suspend that begins mid-read hands out nvidia-smi's handles, and
    nvidia-smi has no utilisation call: the sample is skipped, not an error."""
    from pixlstash.resources.ledger import _SmiHandle

    ledger = Ledger(_two_card_nvml(nvmlDeviceGetHandleByIndex=_SmiHandle))

    assert ledger.utilization("GPU-1") is None


def test_pixlstashs_usage_is_its_own_figure_on_its_card(monkeypatch):
    """ONNX Runtime's arenas have no counter, so NVML's per-process figure on
    the card ``CUDA_VISIBLE_DEVICES`` names is PixlStash's usage."""
    from pixlstash.resources import ledger as ledger_module

    fake = Ledger(_two_card_nvml(nvmlDeviceGetCudaComputeCapability=lambda h: (8, 9)))
    monkeypatch.setattr(ledger_module, "ledger", lambda: fake)
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "GPU-1")
    assert ledger_module.pixlstash_usage_mb() == 1_200
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "GPU-0")
    assert ledger_module.pixlstash_usage_mb() is None, "nothing of ours on card 0"


def test_a_local_comfyui_loading_a_model_is_still_on_this_card(monkeypatch):
    """Mid-load, ComfyUI's free memory and NVML's disagree by GBs; read as
    remote, its runs would be granted unchecked for a minute."""
    from pixlstash.resources import comfyui_tenant
    from pixlstash.resources.comfyui_tenant import ComfyUIProbe

    class Listening:
        def __init__(self, pid):
            self.pid = pid

        def net_connections(self, kind="inet"):
            return [
                SimpleNamespace(
                    status=psutil.CONN_LISTEN, laddr=SimpleNamespace(port=8188)
                )
            ]

    fake = _ProcessLedger({CARD: {4242: 9000}})
    monkeypatch.setattr(comfyui_tenant, "ledger", lambda: fake)
    monkeypatch.setattr(comfyui_tenant.time, "sleep", lambda s: None)
    monkeypatch.setattr(comfyui_tenant.psutil, "Process", Listening)
    loading = _comfy_stats(TOTAL, TOTAL - 8000)
    probe = ComfyUIProbe("test-client")
    probe.watch("http://127.0.0.1:8188")
    probe._get = lambda path: loading
    assert probe.device() == CARD

    # Not on a loopback address: a remote ComfyUI may share its port with a
    # local one, so likeness still decides, and it misses.
    remote = ComfyUIProbe("test-client")
    remote.watch("http://comfy.invalid:8188")
    remote._get = lambda path: loading
    assert remote.device() is None


def test_a_comfyui_on_a_card_a_gb_off_in_size_is_not_on_this_card(monkeypatch):
    from pixlstash.resources import comfyui_tenant
    from pixlstash.resources.comfyui_tenant import ComfyUIProbe

    monkeypatch.setattr(comfyui_tenant, "ledger", FakeLedger)
    monkeypatch.setattr(comfyui_tenant.time, "sleep", lambda s: None)
    probe = ComfyUIProbe("test-client")
    probe.watch("http://comfy.invalid")
    probe._get = lambda path: _comfy_stats(TOTAL - 1100, TOTAL)
    assert probe.device() is None


def test_a_comfyui_on_a_card_whose_name_only_starts_alike_is_not_on_this_card(
    monkeypatch,
):
    stats = _comfy_stats(TOTAL, TOTAL)
    stats["devices"][0]["name"] = "cuda:0 Test GPU Ti : cudaMallocAsync"
    monkeypatch.setattr(comfyui_tenant, "ledger", FakeLedger)
    monkeypatch.setattr(comfyui_tenant.time, "sleep", lambda s: None)
    probe = ComfyUIProbe("test-client")
    probe.watch("http://comfy.invalid")
    probe._get = lambda path: stats
    assert probe.device() is None


def test_a_comfyui_on_a_card_whose_driver_name_has_extra_spaces_is_on_this_card(
    monkeypatch,
):
    """NVML and torch read the same driver name, and ComfyUI's is collapsed
    before the compare. A card missed here reads as remote, whose runs are
    granted unchecked."""

    class SpacedLedger(FakeLedger):
        def devices(self, max_age_s=1.0, strict=False):
            return [
                DeviceReading(
                    uuid=CARD,
                    name="Test  GPU ",
                    total_mb=TOTAL,
                    used_mb=0,
                    free_mb=TOTAL,
                )
            ]

    stats = _comfy_stats(TOTAL, TOTAL)
    stats["devices"][0]["name"] = "cuda:0 Test  GPU  : cudaMallocAsync"
    monkeypatch.setattr(comfyui_tenant, "ledger", SpacedLedger)
    monkeypatch.setattr(comfyui_tenant.time, "sleep", lambda s: None)
    probe = ComfyUIProbe("test-client")
    probe.watch("http://comfy.invalid")
    probe._get = lambda path: stats
    assert probe.device() == CARD


def test_an_identical_card_elsewhere_is_told_apart_by_a_fresh_second_read(
    monkeypatch,
):
    """Same name, size and free memory on the first read; only the second
    read, taken fresh, shows the other machine's card moving."""
    from pixlstash.resources import comfyui_tenant
    from pixlstash.resources.comfyui_tenant import ComfyUIProbe

    reads = iter([_comfy_stats(TOTAL, TOTAL), _comfy_stats(TOTAL, TOTAL)])
    monkeypatch.setattr(comfyui_tenant, "ledger", FakeLedger)
    monkeypatch.setattr(comfyui_tenant.time, "sleep", lambda s: None)
    probe = ComfyUIProbe("test-client")
    probe.watch("http://comfy.invalid")
    probe._get = lambda path: next(reads, _comfy_stats(TOTAL, TOTAL - 3000))
    assert probe.device() is None


@pytest.mark.parametrize("key", ["vram_total", "vram_free", "torch_vram_total"])
def test_a_comfyui_figure_that_is_no_number_reads_as_missing(monkeypatch, key):
    """ComfyUI's JSON may carry NaN, which ``int()`` refuses, and
    GET /compute/gpus asks this probe for ComfyUI's card."""
    fake = _ProcessLedger({CARD: {4242: 13254}})
    monkeypatch.setattr(comfyui_tenant, "ledger", lambda: fake)
    monkeypatch.setattr(comfyui_tenant.time, "sleep", lambda s: None)
    stats = _comfy_stats(TOTAL, TOTAL)
    stats["devices"][0][key] = float("nan")
    probe = ComfyUIProbe("test-client")
    probe.watch("http://comfy.invalid")
    probe._get = lambda path: stats
    if key == "torch_vram_total":
        probe._mapping, probe._pid = (time.monotonic(), CARD), 4242
        assert probe.usage_mb() == 13254, "the process's figure, as with none"
    else:
        assert probe.device() is None


@pytest.mark.parametrize("stats", [["x"], {"devices": {"0": {}}}])
def test_comfyui_stats_of_another_shape_read_as_unread(monkeypatch, stats):
    """ComfyUI's answer is outside input: JSON that is not an object, or
    ``devices`` that is not a list, is no reading, and GET /compute/gpus asks
    this probe for ComfyUI's card."""
    monkeypatch.setattr(comfyui_tenant, "ledger", FakeLedger)
    probe = ComfyUIProbe("test-client")
    probe.watch("http://comfy.invalid")
    probe._get = lambda path: stats
    # Unread, so taken as sharing PixlStash's card, as an unreachable one is.
    assert probe.device() == CARD
    assert probe.usage_mb() is None


_BUSY_QUEUE = {
    "queue_running": [[0, "p", {}, {"client_id": "someone-else"}]],
    "queue_pending": [],
}
_EMPTY_QUEUE = {"queue_running": [], "queue_pending": []}


def _join(threads):
    for thread in threads:
        thread.join(timeout=10)
    assert not any(thread.is_alive() for thread in threads), "a caller never returned"


@pytest.mark.parametrize("hung", [False, True], ids=["answered", "timed-out"])
def test_a_read_of_the_old_address_is_not_kept_after_watch(monkeypatch, hung):
    """A switched connection re-points the probe while reads of the old
    ComfyUI are in flight. Kept, their answers stood as the new ComfyUI's:
    its memory and queue, a failed read for ten seconds, and the least the
    old one held as the new one's floor."""
    old, new = "http://comfy-a.invalid", "http://comfy-b.invalid"
    new_stats = _comfy_stats(TOTAL, TOTAL, torch_mb=700)
    in_flight = threading.Barrier(3)  # a stats read, a queue read and the test
    release = threading.Event()

    def read(path):
        # As the real read: its address is taken as it starts.
        if probe.base_url != old:
            return new_stats if path == "/system_stats" else _EMPTY_QUEUE
        in_flight.wait(timeout=10)
        assert release.wait(timeout=10)
        if hung:
            raise requests.Timeout(f"{old}{path} timed out")
        if path == "/queue":
            return _BUSY_QUEUE
        return _comfy_stats(TOTAL, TOTAL, torch_mb=5000)

    # A queue read stands as long as the stats read asked for below.
    monkeypatch.setattr(comfyui_tenant, "STATS_TTL_S", 60.0)
    probe = ComfyUIProbe("test-client")
    probe.watch(old)
    probe._get = read
    readers = [
        threading.Thread(target=probe.usage_mb, daemon=True),
        threading.Thread(target=probe.busy, daemon=True),
    ]
    for reader in readers:
        reader.start()
    try:
        in_flight.wait(timeout=10)
        probe.watch(new)
    finally:
        release.set()
    _join(readers)
    # Whatever read is kept, however old it is, is the new ComfyUI's.
    assert probe.stats(max_age_s=60.0) == new_stats, (
        "the old ComfyUI's memory, as the new one's"
    )
    assert probe.idle(), "the old ComfyUI's queue, as the new one's"
    assert probe.kept_mb() is None, "the old ComfyUI's least held, as the new one's"


def test_a_card_match_begun_before_watch_is_not_kept_after_it(monkeypatch):
    """A switched connection re-points the probe while the old ComfyUI's card
    match is in flight. Kept, the old one's "remote" stood as the new local
    ComfyUI's for a minute, and its runs were granted unchecked."""
    old, new = "http://comfy-a.invalid", "http://comfy-b.invalid"
    remote = _comfy_stats(TOTAL, TOTAL)
    remote["devices"][0]["name"] = "cuda:0 Other GPU : cudaMallocAsync"
    matching = threading.Event()
    release = threading.Event()
    old_reads = []

    def read(path):
        # As the real read: its address is taken as it starts.
        if probe.base_url != old:
            return _comfy_stats(TOTAL, TOTAL)
        old_reads.append(path)
        if len(old_reads) == 2:  # the match's own fresh read
            matching.set()
            assert release.wait(timeout=10)
        return remote

    monkeypatch.setattr(comfyui_tenant, "ledger", FakeLedger)
    monkeypatch.setattr(comfyui_tenant.time, "sleep", lambda s: None)
    probe = ComfyUIProbe("test-client")
    probe.watch(old)
    probe._get = read
    mapped = []
    reader = threading.Thread(target=lambda: mapped.append(probe.device()), daemon=True)
    reader.start()
    try:
        assert matching.wait(timeout=10)
        probe.watch(new)
    finally:
        release.set()
    _join([reader])
    assert mapped == [None]  # its caller asked of the old, remote ComfyUI
    assert probe.device() == CARD, "the old ComfyUI's card match, as the new one's"


def test_a_process_search_begun_before_watch_names_no_process(monkeypatch):
    """A search for ComfyUI's process outlasting a switch named the old
    card's listener as the new ComfyUI's, the process ``quit`` would end."""
    searching = threading.Event()
    release = threading.Event()

    class SlowLedger(_ProcessLedger):
        def processes(self, uuid=None):
            if not searching.is_set():
                searching.set()
                assert release.wait(timeout=10)
            return super().processes(uuid)

    class Listening:
        def __init__(self, pid):
            self.pid = pid

        def net_connections(self, kind="inet"):
            return [
                SimpleNamespace(
                    status=psutil.CONN_LISTEN, laddr=SimpleNamespace(port=7801)
                )
            ]

    fake = SlowLedger({CARD: {4242: 9000}})
    monkeypatch.setattr(comfyui_tenant, "ledger", lambda: fake)
    monkeypatch.setattr(comfyui_tenant.time, "sleep", lambda s: None)
    monkeypatch.setattr(comfyui_tenant.psutil, "Process", Listening)
    probe = ComfyUIProbe("test-client")
    probe.watch("http://comfy-a.invalid:7801")
    probe._get = lambda path: _comfy_stats(TOTAL, TOTAL, torch_mb=160)
    assert probe.device() == CARD
    reader = threading.Thread(target=probe.usage_mb, daemon=True)
    reader.start()
    try:
        assert searching.wait(timeout=10)
        # Another machine's ComfyUI on the same port.
        probe.watch("http://comfy-b.invalid:7801")
    finally:
        release.set()
    _join([reader])
    assert not probe.can_quit(), "the old card's process, as the new ComfyUI's"


def test_quit_never_ends_a_process_after_the_address_changed_under_it(monkeypatch):
    """A connection switched while ``quit`` checked ComfyUI's process sent its
    queue read to the new address: the old ComfyUI, mid-job, was ended on the
    new one's empty queue. The port check cannot tell them apart when both
    use ComfyUI's default port."""
    old, new = "http://comfy-a.invalid:7801", "http://comfy-b.invalid:7802"
    ended = []

    class FakeProcess:
        def __init__(self, pid):
            self.pid = pid

        def terminate(self):
            ended.append(self.pid)

        def wait(self, timeout=None):
            return 0

    checking = threading.Event()
    release = threading.Event()

    def listening(pids):
        # The first process check is held open while the connection switches.
        if not checking.is_set():
            checking.set()
            assert release.wait(timeout=10)
        return 4242

    monkeypatch.setattr(comfyui_tenant.psutil, "Process", FakeProcess)
    probe = ComfyUIProbe("test-client")
    probe.watch(old)
    probe._pid = 4242
    # As the real read: its address is taken as it starts.
    probe._get = lambda path: _BUSY_QUEUE if probe.base_url == old else _EMPTY_QUEUE
    probe._listening_pid = listening
    quitting = []
    asking = threading.Thread(target=lambda: quitting.append(probe.quit()), daemon=True)
    asking.start()
    try:
        assert checking.wait(timeout=10)
        probe.watch(new)
    finally:
        release.set()
    _join([asking])
    assert quitting == [False] and ended == [], (
        "the old ComfyUI ended mid-job on the new one's queue"
    )

    # The new ComfyUI's own idle process, its address unchanged: ended.
    probe._pid = 4242
    assert probe.quit() and ended == [4242]


def test_a_granted_lease_carries_its_live_progress_in_the_snapshot():
    arb, _fake, _ = make(used_mb=4000)
    lease = arb.request(
        Tenant.AITOOLKIT,
        "LoRA training 'x'",
        device=CARD,
        need_mb=budget(TOTAL - 4000),
        kind=LeaseKind.EXCLUSIVE,
        job_id="job-1",
    )
    row = next(r for r in arb.snapshot()["leases"] if r["id"] == lease.id)
    assert row["progress"] is None

    lease.set_progress(step=2750, total=4000, loss=0.123)
    row = next(r for r in arb.snapshot()["leases"] if r["id"] == lease.id)
    assert row["progress"] == {"step": 2750, "total": 4000, "loss": 0.123}
    assert row["job_id"] == "job-1"

    lease.set_progress(step=2800, total=4000, loss=None)
    row = next(r for r in arb.snapshot()["leases"] if r["id"] == lease.id)
    assert row["progress"] == {"step": 2800, "total": 4000, "loss": None}

    lease.release()
    assert all(r["id"] != lease.id for r in arb.snapshot()["leases"])


def test_adopt_grants_a_live_trainer_at_once_and_counts_its_memory_once():
    """A trainer that outlived a restart already holds its memory: it is
    granted without waiting, and what it holds is its reservation, not a
    second helping on top of it."""
    arb, fake, _ = make(used_mb=20000, thread=False)
    trainer = FakeComfy(usage=18000)
    arb.register_probe(Tenant.AITOOLKIT, trainer)
    # Asked for the ordinary way, the same need waits: the card is full.
    asked = arb.request(
        Tenant.AITOOLKIT, "asked", device=CARD, need_mb=18000, kind=LeaseKind.EXCLUSIVE
    )
    assert asked.state is LeaseState.WAITING
    asked.release()

    adopted = arb.adopt(Tenant.AITOOLKIT, "train", 18000, CARD, quiet_s=60)
    assert adopted.state is LeaseState.GRANTED
    assert adopted.kind is LeaseKind.EXCLUSIVE
    assert arb.snapshot()["devices"][0]["reserved_mb"] == 0
    assert arb.try_light("Tagging", need_mb=0) is None

    # Quiet: PixlStash has not watched it peak since the restart.
    assert adopted.shrink(12000) is False
    assert (adopted.kind, adopted.need_mb) == (LeaseKind.EXCLUSIVE, 18000)

    adopted.quiet_until = time.monotonic() - 1
    assert adopted.shrink(12000) is True
    assert (adopted.kind, adopted.need_mb) == (LeaseKind.HEAVY, 12000)
    light = arb.try_light("Tagging", need_mb=0)
    assert light is not None and light.state is LeaseState.GRANTED
    light.release()
    adopted.release()


def test_a_probe_can_name_the_memory_it_reports():
    arb, _fake, _ = make(used_mb=3000, thread=False)
    leftover = FakeComfy(usage=2000)
    leftover.holder_label = lambda: "AI Toolkit · memory not released"
    arb.register_probe(Tenant.AITOOLKIT, leftover)
    labels = {row["label"] for row in arb.snapshot()["holders"]}
    assert "AI Toolkit · memory not released" in labels


def test_a_model_loaded_before_its_batch_is_shown_as_pixlstashs():
    """From the second batch on it was shown as 0 MB, and as another program's
    where NVML gives no figure for PixlStash (Docker, Windows, WSL)."""
    arb, _fake, _ = make(used_mb=600 + 6866, thread=False)
    assert arb.try_light("Tagging", need_mb=6866, loaded_mb=6866) is not None
    assert arb.try_light("Faces", need_mb=300) is not None

    shown = arb.snapshot()

    rows = {row["label"]: row for row in shown["leases"]}
    assert rows["Tagging"]["held_mb"] == rows["Tagging"]["reserved_mb"] == 6866
    assert rows["Tagging"]["need_mb"] == 0, "nothing more is asked of the card"
    held = {holder["tenant"]: holder["used_mb"] for holder in shown["holders"]}
    assert held == {"pixlstash": 6866 + 300, "unattributed": 300}
    # The card's reading has the loaded part, so admission counts it once.
    assert shown["devices"][0]["reserved_mb"] == 300


# ── suspending PixlStash's CUDA context (#2557) ─────────────────────────────

CONTEXT_MB = 700


def _suspend_scene(used_mb=4000, enforcing=True, measurable=True):
    ckpt = FakeCheckpoint()
    arb, fake, usage = make(
        used_mb=used_mb,
        pixl_usage=CONTEXT_MB,
        measurable=measurable,
        enforcing=enforcing,
        thread=False,
        checkpoint=ckpt,
    )

    fake.own = CONTEXT_MB

    def leave_the_card():
        fake.used_mb -= CONTEXT_MB

    ckpt.on_suspend = leave_the_card
    asked = []
    arb.set_suspender(lambda: asked.append(True))
    return arb, fake, ckpt, asked


def _train(arb):
    lease = arb.request(
        Tenant.AITOOLKIT, "train", device=CARD, need_mb=8000, kind=LeaseKind.EXCLUSIVE
    )
    assert lease.state is LeaseState.GRANTED
    return lease


def test_pixlstash_suspends_only_under_another_tenants_exclusive_lease():
    arb, _fake, ckpt, asked = _suspend_scene()
    arb._suspend_step()
    assert asked == [] and arb.suspend_pixlstash("SuspendCuda") is False
    heavy = arb.request(Tenant.AITOOLKIT, "heavy", device=CARD, need_mb=1000)
    arb._suspend_step()
    assert asked == [] and arb.suspend_pixlstash("SuspendCuda") is False
    heavy.release()

    lease = _train(arb)
    arb._suspend_step()
    assert asked == [True]
    assert arb.suspend_pixlstash("SuspendCuda") is True
    assert ckpt.suspends == 1 and ckpt.suspended()
    # Suspended, it is not asked again.
    arb._suspend_step()
    assert asked == [True]
    lease.release()


def test_suspend_waits_for_pixlstash_gpu_work_in_flight_but_not_its_own_task():
    arb, _fake, ckpt, _asked = _suspend_scene()
    lease = _train(arb)
    # Interactive work is never kept off by an exclusive lease, only by a
    # suspend: one already on the GPU holds it off.
    search = arb.try_light("Search", need_mb=0, urgent=True)
    assert search is not None
    assert arb.suspend_pixlstash("SuspendCuda") is False
    assert ckpt.suspends == 0 and not ckpt.suspended()
    search.release()
    own = arb.try_light("SuspendCuda", worker_type="SuspendCuda", urgent=True)
    assert own is not None
    assert arb.suspend_pixlstash("SuspendCuda") is True
    own.release()
    lease.release()


def test_suspended_refuses_every_gpu_lease_and_counts_nothing_on_the_card():
    arb, _fake, _ckpt, _asked = _suspend_scene()
    lease = _train(arb)
    assert arb.suspend_pixlstash("SuspendCuda") is True
    assert arb.try_light("Search", need_mb=0, urgent=True) is None
    assert arb.try_light("Tagging", need_mb=0) is None
    arb._refresh()
    holders = {row["tenant"] for row in arb.snapshot()["holders"]}
    assert "pixlstash" not in holders
    assert arb._suspended_mb == CONTEXT_MB
    lease.release()


def test_restore_waits_until_the_card_has_room_for_what_was_saved():
    arb, fake, ckpt, _asked = _suspend_scene()
    lease = _train(arb)
    assert arb.suspend_pixlstash("SuspendCuda") is True
    # Still held: no restore, whatever the room.
    arb._refresh()
    arb._suspend_step()
    assert ckpt.resumes == 0
    lease.release()
    # Released, but another app filled the card: a restore now would fail
    # for good, so it waits.
    fake.used_mb = TOTAL - MARGIN - (CONTEXT_MB - 1)
    arb._refresh()
    arb._suspend_step()
    assert ckpt.resumes == 0 and ckpt.suspended()
    assert arb.try_light("Tagging", need_mb=0) is None
    fake.used_mb = TOTAL - MARGIN - CONTEXT_MB
    arb._refresh()
    arb._suspend_step()
    assert ckpt.resumes == 1 and not ckpt.suspended()
    light = arb.try_light("Tagging", need_mb=0)
    assert light is not None
    light.release()


def test_a_shrunk_training_lease_gives_pixlstash_its_context_back():
    arb, _fake, ckpt, _asked = _suspend_scene()
    lease = _train(arb)
    assert arb.suspend_pixlstash("SuspendCuda") is True
    assert lease.shrink(6000) is True
    arb._refresh()
    arb._suspend_step()
    assert ckpt.resumes == 1 and not ckpt.suspended()
    lease.release()


def test_a_failed_restore_keeps_pixlstash_off_the_gpu_and_says_so():
    arb, _fake, ckpt, asked = _suspend_scene()
    events = []
    arb.add_listener(events.append)
    lease = _train(arb)
    assert arb.suspend_pixlstash("SuspendCuda") is True
    ckpt.resume_works = False
    lease.release()
    arb._refresh()
    arb._suspend_step()
    assert ckpt.resumes == 1
    assert [e["code"] for e in events if e["change"] == "warning"] == [
        "cuda_restore_failed"
    ]
    assert arb.try_light("Tagging", need_mb=0) is None
    # Never tried again, and the next run does not suspend it again.
    arb._suspend_step()
    _train(arb)
    arb._suspend_step()
    assert ckpt.resumes == 1 and asked == []


def test_a_failed_suspend_is_not_asked_again_for_the_same_lease():
    arb, _fake, ckpt, asked = _suspend_scene()
    ckpt.suspend_result = False
    lease = _train(arb)
    arb._suspend_step()
    assert arb.suspend_pixlstash("SuspendCuda") is False
    arb._suspend_step()
    assert asked == [True]
    assert arb.try_light("Search", need_mb=0, urgent=True) is not None
    lease.release()


@pytest.mark.parametrize(
    "scene", [{"enforcing": False}, {"measurable": False}], ids=["rollback", "nvml"]
)
def test_never_suspends_when_not_enforcing_or_the_card_cannot_be_measured(scene):
    arb, _fake, ckpt, asked = _suspend_scene(**scene)
    lease = arb.request(
        Tenant.AITOOLKIT, "train", device=CARD, need_mb=8000, kind=LeaseKind.EXCLUSIVE
    )
    arb._refresh()
    arb._suspend_step()
    assert asked == [] and arb.suspend_pixlstash("SuspendCuda") is False
    assert ckpt.suspends == 0
    lease.release()


def test_a_restore_needs_a_fresh_reading_of_the_card():
    arb, fake, ckpt, _asked = _suspend_scene()
    lease = _train(arb)
    assert arb.suspend_pixlstash("SuspendCuda") is True
    lease.release()
    fake.unreadable = True
    arb._refresh()
    arb._suspend_step()
    assert ckpt.resumes == 0, "the last reading may be from before a fill"
    fake.unreadable = False
    arb._suspend_step()
    assert ckpt.resumes == 1


def test_a_lease_granted_while_the_card_is_read_keeps_it_suspended():
    arb, fake, ckpt, _asked = _suspend_scene()
    lease = _train(arb)
    assert arb.suspend_pixlstash("SuspendCuda") is True
    lease.release()
    later = []
    fake.while_reading = lambda: later.append(_train(arb))
    arb._refresh()
    arb._suspend_step()
    assert later and ckpt.resumes == 0
    later[0].release()


def test_a_strict_ledger_read_raises_where_a_plain_one_keeps_the_last():
    failing = {"now": False}

    def count():
        if failing["now"]:
            raise RuntimeError("NVML went away")
        return 1

    nvml = SimpleNamespace(
        nvmlInit=lambda: None,
        nvmlDeviceGetCount=count,
        nvmlDeviceGetHandleByIndex=lambda index: index,
        nvmlDeviceGetMemoryInfo=lambda handle: SimpleNamespace(
            total=TOTAL * 1024 * 1024, used=0
        ),
        nvmlDeviceGetUUID=lambda handle: CARD,
        nvmlDeviceGetName=lambda handle: "Test GPU",
    )
    ledger = Ledger(nvml)
    assert ledger.devices(max_age_s=0.0)[0].uuid == CARD
    failing["now"] = True
    assert ledger.devices(max_age_s=0.0)[0].uuid == CARD, "the last one stands"
    with pytest.raises(RuntimeError):
        ledger.devices(max_age_s=0.0, strict=True)


def test_the_restore_is_sized_after_the_calls_in_flight_have_ended():
    arb, fake, ckpt, _asked = _suspend_scene()
    lease = _train(arb)
    # A search encoding on the GPU grew the context before the drain ended.
    ckpt.on_drain = lambda: setattr(fake, "own", CONTEXT_MB + 300)
    assert arb.suspend_pixlstash("SuspendCuda") is True
    assert arb._suspended_mb == CONTEXT_MB + 300
    lease.release()


def test_a_drain_that_does_not_end_leaves_the_context_and_asks_again():
    arb, _fake, ckpt, asked = _suspend_scene()
    ckpt.drains = False
    lease = _train(arb)
    arb._suspend_step()
    assert arb.suspend_pixlstash("SuspendCuda") is False
    assert ckpt.suspends == 0 and not ckpt.suspended()
    arb._suspend_step()
    assert asked == [True, True]
    lease.release()


def test_a_restore_that_cannot_be_sized_is_never_risked():
    arb, fake, ckpt, asked = _suspend_scene()
    # Neither NVML nor nvidia-smi says what it holds.
    fake.own = None
    fake.unreadable = True
    lease = _train(arb)
    arb._suspend_step()
    assert arb.suspend_pixlstash("SuspendCuda") is False
    assert ckpt.suspends == 0 and not ckpt.suspended()
    arb._suspend_step()
    assert asked == [True], "not asked again for the same lease"
    lease.release()


def test_in_a_container_the_card_is_read_either_side_of_the_suspend():
    """NVML lists host pids there, so none is ours (#2818)."""
    arb, fake, ckpt, _asked = _suspend_scene()
    fake.own = None

    def leave_the_card():
        fake.used_mb -= 1500

    ckpt.on_suspend = leave_the_card
    arb._usage = lambda: 0  # nothing is loaded after the unload
    lease = _train(arb)
    assert arb.suspend_pixlstash("SuspendCuda") is True
    assert arb._suspended_mb == 1500
    lease.release()
    # Restored only once the card has room for that figure.
    fake.used_mb = TOTAL - MARGIN - 1499
    arb._refresh()
    arb._suspend_step()
    assert ckpt.resumes == 0 and ckpt.suspended()
    fake.used_mb = TOTAL - MARGIN - 1500
    arb._refresh()
    arb._suspend_step()
    assert ckpt.resumes == 1 and not ckpt.suspended()


def test_a_training_run_allocating_during_the_suspend_leaves_the_floor():
    arb, fake, ckpt, _asked = _suspend_scene()
    fake.own = None

    def trainer_loads_while_we_leave():
        fake.used_mb += 3000 - CONTEXT_MB

    ckpt.on_suspend = trainer_loads_while_we_leave
    lease = _train(arb)
    assert arb.suspend_pixlstash("SuspendCuda") is True
    # What is still loaded (CONTEXT_MB here) plus the context estimate.
    assert arb._suspended_mb == CONTEXT_MB + CUDA_CONTEXT_ESTIMATE_MB
    lease.release()


def test_the_floor_is_read_after_the_calls_in_flight_have_ended():
    arb, fake, ckpt, _asked = _suspend_scene()
    fake.own = None
    # A search encoding on the GPU loaded more before the drain ended.
    ckpt.on_drain = lambda: setattr(arb, "_usage", lambda: CONTEXT_MB + 2000)
    lease = _train(arb)
    assert arb.suspend_pixlstash("SuspendCuda") is True
    assert arb._suspended_mb == CONTEXT_MB + 2000 + CUDA_CONTEXT_ESTIMATE_MB
    lease.release()


def test_a_card_unread_after_the_suspend_is_sized_at_the_floor():
    arb, fake, ckpt, _asked = _suspend_scene()
    fake.own = None

    def leave_and_lose_the_card():
        fake.used_mb -= 2000
        fake.unreadable = True

    ckpt.on_suspend = leave_and_lose_the_card
    lease = _train(arb)
    assert arb.suspend_pixlstash("SuspendCuda") is True
    assert arb._suspended_mb == CONTEXT_MB + CUDA_CONTEXT_ESTIMATE_MB
    lease.release()


def test_the_models_are_released_after_the_drain_and_before_the_floor():
    """A search may load its encoders onto the GPU after the first unload.
    Released again once no call is in flight, nothing of ours is left but the
    context, which is what the floor then counts."""
    arb, fake, ckpt, _asked = _suspend_scene()
    fake.own = None
    order = []
    ckpt.on_drain = lambda: order.append("drain")

    def release():
        order.append("release")
        arb._usage = lambda: None

    def leave_and_lose_the_card():
        fake.used_mb -= 2000
        fake.unreadable = True

    ckpt.on_suspend = leave_and_lose_the_card
    lease = _train(arb)
    assert arb.suspend_pixlstash("SuspendCuda", release=release) is True
    assert order == ["drain", "release"]
    # The floor alone, read after the release: what was loaded is gone.
    assert arb._suspended_mb == CUDA_CONTEXT_ESTIMATE_MB
    lease.release()


def test_a_release_that_fails_abandons_the_suspend():
    arb, _fake, ckpt, _asked = _suspend_scene()

    def release():
        raise RuntimeError("unload failed")

    lease = _train(arb)
    assert arb.suspend_pixlstash("SuspendCuda", release=release) is False
    assert ckpt.suspends == 0 and not ckpt.suspended()
    lease.release()


def test_a_suspend_not_possible_now_is_asked_again():
    arb, _fake, ckpt, asked = _suspend_scene()
    ckpt.suspend_result = None
    lease = _train(arb)
    arb._suspend_step()
    assert arb.suspend_pixlstash("SuspendCuda") is False
    assert not ckpt.suspended()
    arb._suspend_step()
    assert asked == [True, True]
    ckpt.suspend_result = True
    assert arb.suspend_pixlstash("SuspendCuda") is True
    lease.release()


def test_the_unload_before_a_suspend_waits_for_pixlstash_gpu_work():
    arb, _fake, _ckpt, _asked = _suspend_scene()
    lease = _train(arb)
    search = arb.try_light("Search", need_mb=0, urgent=True)
    own = arb.try_light("SuspendCuda", worker_type="SuspendCuda", urgent=True)
    assert not arb.wants_suspend("SuspendCuda")
    search.release()
    assert arb.wants_suspend("SuspendCuda")
    assert not arb.wants_suspend(), "its own lease counts for anyone else"
    own.release()
    lease.release()
    assert not arb.wants_suspend("SuspendCuda")


def test_pixlstashs_own_exclusive_work_never_suspends_it():
    arb, _fake, ckpt, asked = _suspend_scene()
    own = arb.request(
        Tenant.PIXLSTASH, "own", device=CARD, need_mb=1000, kind=LeaseKind.EXCLUSIVE
    )
    assert own.state is LeaseState.GRANTED
    arb._suspend_step()
    assert asked == [] and arb.suspend_pixlstash("SuspendCuda") is False
    assert ckpt.suspends == 0
    own.release()


def test_a_suspended_context_is_never_flushed(monkeypatch):
    flushes = []
    cuda = SimpleNamespace(
        is_available=lambda: True, empty_cache=lambda: flushes.append(1)
    )
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(cuda=cuda))
    monkeypatch.setattr(cuda_checkpoint, "_suspended", True)
    assert empty_accelerator_cache("cuda") is False
    assert flushes == []
    monkeypatch.setattr(cuda_checkpoint, "_suspended", False)
    assert empty_accelerator_cache("cuda") is True
    assert flushes == [1]


def test_a_search_encodes_on_cpu_copies_while_suspended(monkeypatch):
    built = []

    class Copies:
        def load(self):
            pass

        def services(self):
            return ("cpu-clip", "cpu-sbert")

    monkeypatch.setattr(
        engine_module, "cpu_query_encoders", lambda: built.append(1) or Copies()
    )
    engine = SimpleNamespace(
        _query_lock=threading.Lock(),
        query_encoders=None,
        _suspended_query_encoders=None,
        clip_service="cuda-clip",
        sbert_service="cuda-sbert",
    )
    monkeypatch.setattr(cuda_checkpoint, "_suspended", True)
    for _ in range(2):
        with InferenceEngine.query_services(engine) as services:
            assert services == ("cpu-clip", "cpu-sbert")
    assert built == [1]
    monkeypatch.setattr(cuda_checkpoint, "_suspended", False)
    monkeypatch.setattr(cuda_checkpoint, "_in_flight", 0)
    with InferenceEngine.query_services(engine) as services:
        assert services == ("cuda-clip", "cuda-sbert")
        assert cuda_checkpoint._in_flight == 1, "a suspend waits for this encode"
    assert cuda_checkpoint._in_flight == 0
    assert engine._suspended_query_encoders is None


def _fake_nvml(calls):
    mb = 1024 * 1024

    def record(name, value):
        def call(*args):
            calls.append(name)
            return value(*args) if callable(value) else value

        return call

    return SimpleNamespace(
        nvmlInit=lambda: None,
        nvmlDeviceGetCount=record("count", 1),
        nvmlDeviceGetHandleByIndex=record("handle", lambda index: object()),
        nvmlDeviceGetMemoryInfo=record(
            "memory",
            SimpleNamespace(total=TOTAL * mb, used=3000 * mb, free=(TOTAL - 3000) * mb),
        ),
        nvmlDeviceGetUUID=record("uuid", CARD),
        nvmlDeviceGetName=record("name", "Test GPU"),
        nvmlDeviceGetComputeRunningProcesses=record("procs", []),
        NVML_VALUE_NOT_AVAILABLE=-1,
    )


def _fake_smi(monkeypatch, runs):
    from pixlstash.resources import ledger as ledger_module

    own = os.getpid()

    def run(command, **_kwargs):
        runs.append(command[1])
        if command[1].startswith("--query-gpu"):
            out = f"{CARD}, Test GPU, {TOTAL}, {TOTAL - 2300}\n"
        else:
            out = f"{CARD}, {own + 1}, 1500\n{CARD}, {own}, 200\n{CARD}, {own + 2}, [N/A]\n"
        return SimpleNamespace(stdout=out)

    monkeypatch.setattr(ledger_module.subprocess, "run", run)


def test_the_ledger_reads_nvidia_smi_while_cuda_is_suspended(monkeypatch):
    """Every NVML call made in a suspended process blocks until the restore."""
    calls, runs = [], []
    _fake_smi(monkeypatch, runs)
    ledger = Ledger(_fake_nvml(calls))
    assert ledger.devices(max_age_s=0.0)[0].used_mb == 3000
    assert calls and not runs

    calls.clear()
    monkeypatch.setattr(cuda_checkpoint, "_suspended", True)
    reading = ledger.devices(max_age_s=0.0)[0]
    # Used as NVML counts it: total less free, driver reserve included.
    assert (reading.uuid, reading.used_mb, reading.free_mb) == (
        CARD,
        2300,
        TOTAL - 2300,
    )
    assert ledger.processes(CARD) == {os.getpid() + 1: 1500}, "not its own, nor N/A"
    assert calls == [], "NVML itself was never called while suspended"
    # The gpu picker reads through the ledger's binding.
    assert [g["free_mb"] for g in gpu_select.inventory(ledger.nvml())] == [TOTAL - 2300]

    # A handle handed out while suspended still goes to nvidia-smi after.
    handle = ledger.nvml().nvmlDeviceGetHandleByIndex(0)
    monkeypatch.setattr(cuda_checkpoint, "_suspended", False)
    assert ledger.nvml().nvmlDeviceGetUUID(handle) == CARD
    assert calls == []
    assert ledger.devices(max_age_s=0.0)[0].used_mb == 3000


def test_the_smi_reading_is_read_again_once_the_context_moves(monkeypatch):
    runs = []
    _fake_smi(monkeypatch, runs)
    smi = SmiNvml()
    smi.nvmlDeviceGetCount()
    smi.nvmlDeviceGetCount()
    assert len(runs) == 2, "one pass shares one reading"
    monkeypatch.setattr(cuda_checkpoint, "_generation", cuda_checkpoint._generation + 1)
    smi.nvmlDeviceGetCount()
    assert len(runs) == 4, "a reading from before the checkpoint is not reused"
    # One taken while the calls in flight ran would size the restore too small.
    monkeypatch.setattr(cuda_checkpoint, "_in_flight", 0)
    assert cuda_checkpoint.drain()
    smi.nvmlDeviceGetCount()
    assert len(runs) == 6, "a reading from before the drain ended is not reused"


def test_a_suspend_waits_for_the_device_calls_in_flight(monkeypatch):
    order = []

    def driver_call(name):
        return lambda *args: order.append(name) or 0

    lib = SimpleNamespace(
        cuCheckpointProcessLock=driver_call("lock"),
        cuCheckpointProcessCheckpoint=driver_call("checkpoint"),
        cuCheckpointProcessUnlock=driver_call("unlock"),
        cuCheckpointProcessRestore=driver_call("restore"),
    )
    monkeypatch.setattr(cuda_checkpoint, "_cuda", lambda: lib)
    monkeypatch.setattr(cuda_checkpoint, "_suspended", False)
    monkeypatch.setattr(cuda_checkpoint, "_in_flight", 0)
    assert cuda_checkpoint.enter_device_call()

    def finish():
        time.sleep(0.3)
        order.append("call done")
        cuda_checkpoint.leave_device_call()

    threading.Thread(target=finish).start()
    cuda_checkpoint.begin()
    assert not cuda_checkpoint.enter_device_call(), "none starts once it began"
    assert cuda_checkpoint.suspend()
    assert order == ["call done", "lock", "checkpoint"]
    assert cuda_checkpoint.resume()
    assert not cuda_checkpoint.suspended()
    assert order[-2:] == ["restore", "unlock"]


def test_a_driver_without_checkpoint_support_is_not_asked_again(monkeypatch):
    codes = []
    lib = SimpleNamespace(cuCheckpointProcessLock=lambda *args: codes.pop(0))
    monkeypatch.setattr(cuda_checkpoint, "cuda_driver_loaded", lambda: True)
    monkeypatch.setattr(cuda_checkpoint, "_has_context", lambda cuda: True)
    monkeypatch.setattr(cuda_checkpoint, "_cuda", lambda: lib)
    monkeypatch.setattr(cuda_checkpoint, "_suspended", False)
    monkeypatch.setattr(cuda_checkpoint, "_in_flight", 0)
    monkeypatch.setattr(cuda_checkpoint, "_failed", False)
    monkeypatch.setattr(cuda_checkpoint, "_unsupported", False)

    codes.append(909)  # CUDA_ERROR_TIMEOUT
    cuda_checkpoint.begin()
    assert cuda_checkpoint.suspend() is None, "a lock that timed out is tried again"
    assert cuda_checkpoint.available()

    codes.append(801)  # CUDA_ERROR_NOT_SUPPORTED, from WSL's libcuda
    cuda_checkpoint.begin()
    assert cuda_checkpoint.suspend() is False
    assert not cuda_checkpoint.available(), "a driver that cannot is not asked again"
    assert cuda_checkpoint.enter_device_call(), "the context stays usable"
    cuda_checkpoint.leave_device_call()


class _Driver:
    """A libcuda that answers the context questions from *active*, per device.

    The ``ctypes.byref`` arguments are written through ``_obj``, as the driver
    writes through the pointer.
    """

    def __init__(self, active, initialised=True):
        self._active = active
        self._initialised = initialised

    def cuDeviceGetCount(self, count):
        if not self._initialised:
            return 3  # CUDA_ERROR_NOT_INITIALIZED
        count._obj.value = len(self._active)
        return 0

    def cuDeviceGet(self, device, index):
        device._obj.value = index
        return 0

    def cuDevicePrimaryCtxGetState(self, device, flags, active):
        active._obj.value = int(self._active[device.value])
        return 0


@pytest.mark.parametrize(
    "driver, expected",
    [
        (_Driver([], initialised=False), False),
        (_Driver([False, False]), False),
        (_Driver([False, True]), True),
    ],
    ids=["not-started", "no-context", "second-card"],
)
def test_a_context_is_found_on_any_card_once_cuda_started(driver, expected):
    """ONNX Runtime works in each device's primary context, so that is what
    the suspend looks for; before anything started CUDA there is none."""
    assert cuda_checkpoint._has_context(driver) is expected


def test_a_process_that_never_started_cuda_is_not_asked_about_a_context(
    monkeypatch,
):
    """libcuda is only loaded, and asked, once something in the process used
    CUDA: on a CPU or Apple host the question has no answer worth loading it."""
    asked = []
    monkeypatch.setattr(cuda_checkpoint, "_cuda", lambda: object())
    monkeypatch.setattr(
        cuda_checkpoint, "_has_context", lambda cuda: asked.append(cuda) or True
    )
    monkeypatch.setattr(cuda_checkpoint, "_failed", False)
    monkeypatch.setattr(cuda_checkpoint, "_unsupported", False)
    monkeypatch.setattr(cuda_checkpoint, "_suspended", False)
    monkeypatch.setattr(cuda_checkpoint, "_in_flight", 0)

    monkeypatch.setattr(cuda_checkpoint, "cuda_driver_loaded", lambda: False)
    assert not cuda_checkpoint.available()
    assert asked == []
    monkeypatch.setattr(cuda_checkpoint, "cuda_driver_loaded", lambda: True)
    assert cuda_checkpoint.available()


def test_the_context_check_is_a_device_call_a_suspend_waits_for(monkeypatch):
    """The poll thread asks before a suspend; once the GPU worker has locked
    the process, that driver call would block until the restore, which runs
    on the poll thread itself."""
    in_flight = []

    def has_context(cuda):
        in_flight.append(cuda_checkpoint._in_flight)
        return True

    monkeypatch.setattr(cuda_checkpoint, "_cuda", lambda: object())
    monkeypatch.setattr(cuda_checkpoint, "_has_context", has_context)
    monkeypatch.setattr(cuda_checkpoint, "cuda_driver_loaded", lambda: True)
    monkeypatch.setattr(cuda_checkpoint, "_failed", False)
    monkeypatch.setattr(cuda_checkpoint, "_unsupported", False)
    monkeypatch.setattr(cuda_checkpoint, "_suspended", False)
    monkeypatch.setattr(cuda_checkpoint, "_in_flight", 0)

    assert cuda_checkpoint.available()
    assert in_flight == [1], "counted while the driver is asked"
    assert cuda_checkpoint._in_flight == 0

    cuda_checkpoint.begin()
    assert not cuda_checkpoint.available()
    assert in_flight == [1], "not asked once a suspend has begun"


def test_the_vault_queues_one_unload_and_suspend_on_the_gpu_worker():
    from pixlstash.vault import CUDA_SUSPEND_TASK, Vault

    submitted = []
    runner = SimpleNamespace(gpu_worker_alive=lambda: True, submit=submitted.append)
    steps = []
    vault = SimpleNamespace(
        _closed=False,
        _task_runner=runner,
        _cuda_suspend_task=None,
        _arbiter=SimpleNamespace(
            wants_suspend=lambda worker_type=None: worker_type == CUDA_SUSPEND_TASK,
            suspend_pixlstash=lambda worker_type, release: steps.append(
                ("suspend", worker_type, release)
            ),
        ),
        unload_models=lambda: steps.append(("unload", None)),
        _release_models=object(),
    )
    vault._unload_and_suspend = lambda: Vault._unload_and_suspend(vault)
    Vault._queue_cuda_suspend(vault)
    Vault._queue_cuda_suspend(vault)
    assert len(submitted) == 1, "one at a time"
    task = submitted[0]
    assert task.type == CUDA_SUSPEND_TASK
    task.run()
    assert steps == [
        ("unload", None),
        ("suspend", CUDA_SUSPEND_TASK, vault._release_models),
    ], "the suspend unloads again, past its own suspended check"
    Vault._queue_cuda_suspend(vault)
    assert len(submitted) == 2, "asked again once the last one ran"


_REAL_SUSPEND = """
import numpy as np
import onnxruntime as ort
from onnx import TensorProto, helper
from pixlstash.resources import cuda_checkpoint
assert not cuda_checkpoint.available(), "no context before a CUDA session"
x = helper.make_tensor_value_info("x", TensorProto.FLOAT, [256, 256])
y = helper.make_tensor_value_info("y", TensorProto.FLOAT, [256, 256])
graph = helper.make_graph([helper.make_node("MatMul", ["x", "x"], ["y"])], "g", [x], [y])
model = helper.make_model(graph, opset_imports=[helper.make_opsetid("", 17)])
model.ir_version = 8
session = ort.InferenceSession(
    model.SerializeToString(), providers=["CUDAExecutionProvider"]
)
assert session.get_providers()[0] == "CUDAExecutionProvider", session.get_providers()
value = np.random.default_rng(0).standard_normal((256, 256)).astype(np.float32)
before = session.run(None, {"x": value})[0]
assert cuda_checkpoint.available()
cuda_checkpoint.begin()
assert cuda_checkpoint.suspend(), "suspend"
assert cuda_checkpoint.suspended()
assert cuda_checkpoint.resume(), "resume"
assert not cuda_checkpoint.suspended()
assert np.array_equal(session.run(None, {"x": value})[0], before)
print("ok")
"""


@pytest.mark.skipif(
    not sys.platform.startswith("linux")
    or cuda_checkpoint._cuda() is None
    or "--force-cpu" in sys.argv,
    reason="needs an NVIDIA driver with the CUDA checkpoint API (570+) and "
    "ONNX Runtime's CUDA provider",
)
def test_the_driver_suspends_and_restores_a_real_context():
    done = subprocess.run(
        [sys.executable, "-c", _REAL_SUSPEND],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0 and done.stdout.strip() == "ok", done.stderr[-2000:]
