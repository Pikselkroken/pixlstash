"""A fake GPU ledger and checkpoint, and an arbiter built on them, for tests
that need a ``ResourceArbiter`` without a driver or a card."""

from pixlstash.resources.arbiter import ResourceArbiter
from pixlstash.resources.ledger import DeviceReading

CARD = "GPU-00000000-0000-0000-0000-000000000001"
TOTAL = 24576  # 24 GB; margin is 5 % = 1228 MB


class FakeLedger:
    def __init__(self, used_mb=0, measurable=True):
        self.used_mb = used_mb
        self.measurable = measurable
        # What this process holds on the card; None: NVML does not say.
        self.own = None
        self.unreadable = False
        # Runs during a strict read: what another thread did meanwhile.
        self.while_reading = None

    def devices(self, max_age_s=1.0, strict=False):
        if strict and self.unreadable:
            raise RuntimeError("nvidia-smi timed out")
        if strict and self.while_reading is not None:
            self.while_reading()
        return [
            DeviceReading(
                uuid=CARD,
                name="Test GPU",
                total_mb=TOTAL if self.measurable else 0,
                used_mb=self.used_mb,
                free_mb=TOTAL - self.used_mb if self.measurable else 0,
                measurable=self.measurable,
            )
        ]

    def device(self, uuid):
        return next((d for d in self.devices() if d.uuid == uuid), None)

    def own_mb(self, uuid):
        return self.own if uuid == CARD else None

    def pixlstash_device(self):
        return CARD

    def other_processes(self, limit=3):
        return []


class FakeCheckpoint:
    """Stands in for ``cuda_checkpoint``: no driver, no GPU."""

    def __init__(self):
        self.is_suspended = False
        self.is_available = True
        self.resume_works = True
        self.on_suspend = None
        # What happens while the calls in flight end, and whether they do.
        self.on_drain = None
        self.drains = True
        # True, or None for "not now" (a call in flight), or False: failed.
        self.suspend_result = True
        self.suspends = 0
        self.resumes = 0

    def available(self):
        return self.is_available

    def suspended(self):
        return self.is_suspended

    def begin(self):
        self.is_suspended = True

    def drain(self):
        if self.on_drain is not None:
            self.on_drain()
        return self.drains

    def abandon(self):
        self.is_suspended = False

    def suspend(self):
        self.suspends += 1
        if self.suspend_result is not True:
            self.is_suspended = False
            return self.suspend_result
        if self.on_suspend is not None:
            self.on_suspend()
        return True

    def resume(self):
        self.resumes += 1
        if self.resume_works:
            self.is_suspended = False
        else:
            self.is_available = False
        return self.resume_works


def make(
    used_mb=0,
    pixl_usage=None,
    measurable=True,
    enforcing=True,
    thread=True,
    checkpoint=None,
):
    fake = FakeLedger(used_mb, measurable)
    usage = {"mb": pixl_usage}
    arb = ResourceArbiter(
        fake,
        usage=lambda: usage["mb"],
        ram_reader=lambda: {"total_mb": 65536, "available_mb": 32768},
        enforcing=enforcing,
        checkpoint=checkpoint or FakeCheckpoint(),
    )
    if not thread:
        # The test drives the reclaim ladder itself, one rung at a time.
        arb._ensure_thread = lambda: None
    return arb, fake, usage
