"""The settings file ``docker-entrypoint.sh`` writes on a container's first run.

Runs the real script with a stand-in ``python`` on PATH that prints the settings
file the server would have been started with to stderr.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the image runs Linux")

ENTRYPOINT = Path(__file__).resolve().parent.parent / "docker-entrypoint.sh"

# Called as `python -m <module> ...`; the server gets `--server-config <path>`.
_PYTHON = """#!/bin/sh
[ "$2" = pixlstash.app ] || exit 0
exec cat "$4" >&2
"""


@pytest.fixture
def start(tmp_path):
    """Return a function that runs the entrypoint once, after a line of shell."""
    stubs = tmp_path / "bin"
    stubs.mkdir()
    (stubs / "python").write_text(_PYTHON, encoding="utf-8")
    (stubs / "python").chmod(0o755)
    env = {
        "HOME": str(tmp_path),
        "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}",
        "PIXLSTASH_CONFIG": str(tmp_path / "config" / "server-config.json"),
    }

    def _start(setup=":"):
        return subprocess.run(
            ["bash", "-c", f'{setup}; exec bash "$0"', str(ENTRYPOINT)],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    return _start


def _settings(started) -> dict:
    assert started.returncode == 0, started.stderr
    assert started.stderr, "the server was started with an empty settings file"
    return json.loads(started.stderr)


def test_a_first_start_that_cannot_write_its_settings_is_made_good_by_the_next(
    start, tmp_path
):
    """No file may grow in the first start, which is what a full disk does."""
    assert start("ulimit -f 0").returncode != 0
    assert not (tmp_path / "config" / "server-config.json").exists()

    assert _settings(start())["port"] == 9537


def test_an_empty_settings_file_is_written_again_and_an_edited_one_is_kept(
    start, tmp_path
):
    config = tmp_path / "config" / "server-config.json"
    config.parent.mkdir()
    config.touch()
    assert _settings(start())["port"] == 9537

    config.write_text('{"port": 1234}', encoding="utf-8")
    assert _settings(start()) == {"port": 1234}
