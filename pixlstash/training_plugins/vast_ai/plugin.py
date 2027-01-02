"""The trainer of a run started on Vast.ai (#4581).

A rented run keeps the layout of a local ai-toolkit run in its work dir: the
rendered config, the per-job ``Job`` table, ``log.txt``, ``loss_log.db``, the
checkpoints and the samples. What :meth:`submit` launches is the runner
(:mod:`pixlstash.training_plugins.vast_ai.runner`), started and tracked as the
ai-toolkit plugin starts and tracks ``run.py``. The runner rents the machine,
mirrors the remote run into those files, and destroys the machine at the end,
so progress, the live view and the shelf import read it like any other run.
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import asdict

from pixlstash.pixl_logging import get_logger
from pixlstash.services import vast_ai
from pixlstash.training.backend import TrainingHandle, TrainingProgress, TrainingSpec
from pixlstash.training_plugins.ai_toolkit import AiToolkitPlugin
from pixlstash.training_plugins.vast_ai import runner
from pixlstash.utils.atomic_write import write_json_atomic

logger = get_logger(__name__)

#: What the service writes before :meth:`VastAiToolkitPlugin.prepare`: the
#: offer to rent and the owner's terms for it.
RENTAL_FILENAME = "vast-rental.json"

_RUNNER_PATH = os.path.abspath(runner.__file__)


class VastAiToolkitPlugin(AiToolkitPlugin):
    """ai-toolkit on a rented Vast.ai GPU, driven by the local runner.

    It has no recipes of its own: a run started on Vast.ai trains an
    ai-toolkit recipe, and only its ``trainer`` column names this plugin.
    """

    name = "ai-toolkit-vastai"
    display_name = "AI Toolkit on Vast.ai"
    presets_dir = None
    supports_train_longer = False

    def __init__(self) -> None:
        # The runner in place of run.py: same argv shape, so the ai-toolkit
        # plugin's launch, pid file and "is this our process" check all hold.
        super().__init__(
            os.path.dirname(_RUNNER_PATH), sys.executable, run_script=_RUNNER_PATH
        )

    @staticmethod
    def fetching(info: str | None) -> dict | None:
        """The runner's progress while it brings files back (a catch-up)."""
        return runner.fetch_progress(info)

    @staticmethod
    def holding(info: str | None) -> str | None:
        """Why the runner keeps the finished LoRA on the stopped machine."""
        return runner.holding(info)

    @classmethod
    def from_owner_config(cls, cfg: dict) -> VastAiToolkitPlugin:
        """The plugin; it needs no local checkout."""
        return cls()

    @classmethod
    def version_stamp(cls, cfg: dict) -> str | None:
        """None: a rented card's run is never a measurement of this machine."""
        return None

    @classmethod
    def version(cls, cfg: dict) -> str | None:
        return None

    @classmethod
    def run_folders(cls, cfg, work_dir, job_uuid, ensure_source_folder):
        """The run lands in the shelf's ``source`` folder, as a local one does;
        with none, ``ai-toolkit-output`` beside the work dirs is registered."""
        training_folder = ensure_source_folder(
            os.path.join(
                os.path.dirname(os.path.abspath(work_dir)), "ai-toolkit-output"
            )
        )
        return training_folder, os.path.join(work_dir, "dataset")

    @classmethod
    def offer_refusal(cls, preset: dict, cfg: dict) -> str | None:
        """None: the quote refuses what a rented machine cannot train."""
        return None

    @staticmethod
    def probe_overrides(steps: int, values: dict) -> dict | None:
        return None

    @staticmethod
    def preview_pass_overrides(step: int, checkpoint_path: str) -> dict | None:
        # A deferred preview pass would rent a second machine; the run is
        # imported without them instead.
        return None

    @staticmethod
    def write_rental(work_dir: str, rental: dict) -> None:
        """Keep the offer and terms where :meth:`prepare` reads them."""
        os.makedirs(work_dir, exist_ok=True)
        write_json_atomic(os.path.join(work_dir, RENTAL_FILENAME), rental)

    def prepare(self, spec: TrainingSpec) -> TrainingHandle:
        """Lay the run out as ai-toolkit would, then write the runner's order.

        Raises:
            FileNotFoundError: no rental was written for this work dir.
        """
        with open(
            os.path.join(spec.work_dir, RENTAL_FILENAME), encoding="utf-8"
        ) as handle_file:
            rental = json.load(handle_file)
        handle = super().prepare(spec)
        key_path = vast_ai.key_path()
        write_json_atomic(
            os.path.join(spec.work_dir, runner.ORDER_FILENAME),
            {
                **rental,
                "handle": asdict(handle),
                "dataset_dir": os.path.abspath(spec.dataset_dir),
                "key_folder": os.path.dirname(key_path) if key_path else None,
            },
        )
        return handle

    def cancel(self, handle: TrainingHandle) -> None:
        """Ask the runner to stop, and return at once.

        Stopping the remote job, collecting what it saved and destroying the
        machine take minutes, and the Stop request must not wait for them.
        The runner reads the flag on its next poll; the service sees the run
        end when the runner exits.
        """
        logger.info("Cancelling rented job %s (cooperative stop)", handle.job_id)
        self._set_stop_flag(handle.sqlite_db_path, handle.job_id)

    def resume(self, handle: TrainingHandle) -> bool:
        """Start a new runner for a run whose runner died but whose machine
        trains on (a restart, a reboot); answer whether one was started.

        The run is resumable once its job is on the machine and the machine
        was never destroyed. *handle*'s pid is the new runner's.
        """
        state = runner.load_state(handle.work_dir)
        if not (
            state.get("instance_id")
            and state.get("remote_job_id")
            and not state.get("destroyed")
        ):
            return False
        logger.info(
            "Rented job %s: resuming on machine %s.",
            handle.job_id,
            state["instance_id"],
        )
        self.submit(
            handle,
            TrainingSpec(
                job_id=handle.job_id,
                job_name="",
                template_path="",
                dataset_dir="",
                trigger_word="",
                work_dir=handle.work_dir,
            ),
        )
        return True

    def reconcile(self, handle: TrainingHandle) -> TrainingProgress:
        """As ai-toolkit's, and a machine its dead runner left is destroyed."""
        progress = super().reconcile(handle)
        if not self.is_alive(handle):
            runner.destroy_leftover(handle.work_dir)
        return progress
