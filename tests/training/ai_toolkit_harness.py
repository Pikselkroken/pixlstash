"""The real ``AiToolkitPlugin`` pointed at the in-tree ``fake_run.py``, a spec
for a short run of it, and the waits the tests make on that run."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import time

from pixlstash.training.backend import TrainingSpec
from pixlstash.training_plugins.ai_toolkit.adapter import AiToolkitPlugin

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
# A trimmed, fast template (12 steps, save_every 4) used to drive the stub.
# We adjust steps/save_every per test by writing a derived template, rather
# than via config_overrides: deep_merge replaces a list (process[]) wholesale,
# so patching process[0] would drop the placeholders it carries, and that
# wholesale-replacement contract is covered in test_config_render.py instead.
_FAST_TEMPLATE_PATH = os.path.join(_THIS_DIR, "fast_template.json")


def make_backend() -> AiToolkitPlugin:
    """Construct a AiToolkitPlugin pointed at the in-tree fake run script."""
    return AiToolkitPlugin(
        ai_toolkit_repo_path=_THIS_DIR,
        ai_toolkit_python=sys.executable,
        run_script="fake_run.py",
    )


def _write_template(tmp_path, *, steps: int, save_every: int) -> str:
    """Write a per-test copy of the fast template with the given step config.

    Args:
        tmp_path: Pytest tmp dir to write the derived template into.
        steps: Value for ``train.steps``.
        save_every: Value for ``save.save_every``.

    Returns:
        Path to the written template JSON.
    """
    with open(_FAST_TEMPLATE_PATH, encoding="utf-8") as fh:
        template = json.load(fh)
    process = template["config"]["process"][0]
    process["train"]["steps"] = steps
    process["save"]["save_every"] = save_every
    path = os.path.join(str(tmp_path), "template.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(template, fh)
    return path


def make_spec(tmp_path, *, steps: int = 12, save_every: int = 4, **kwargs):
    """Build a TrainingSpec with sensible defaults for the fast stub run."""
    dataset_dir = os.path.join(str(tmp_path), "dataset")
    os.makedirs(dataset_dir, exist_ok=True)
    defaults = dict(
        job_id="job-uuid-1234",
        job_name="testjob",
        template_path=_write_template(tmp_path, steps=steps, save_every=save_every),
        dataset_dir=dataset_dir,
        trigger_word="ohwx_person",
        work_dir=os.path.join(str(tmp_path), "work"),
        gpu_ids="0",
        config_overrides=None,
    )
    defaults.update(kwargs)
    return TrainingSpec(**defaults)


def poll_until(predicate, *, timeout=15.0, interval=0.02):
    """Poll *predicate* until it returns truthy or *timeout* elapses.

    Args:
        predicate: Zero-arg callable; its truthy return ends the wait.
        timeout: Max seconds to wait.
        interval: Sleep between polls.

    Returns:
        The truthy value, or the final (falsy) value on timeout.
    """
    deadline = time.monotonic() + timeout
    value = predicate()
    while not value and time.monotonic() < deadline:
        time.sleep(interval)
        value = predicate()
    return value


def job_status(handle) -> str:
    """The Job row's status, read from the job's own database."""
    conn = sqlite3.connect(handle.sqlite_db_path)
    try:
        return conn.execute(
            "SELECT status FROM Job WHERE id=?", (handle.job_id,)
        ).fetchone()[0]
    finally:
        conn.close()
