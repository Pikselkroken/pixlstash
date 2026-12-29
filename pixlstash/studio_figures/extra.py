"""The optional packages the 3D-figure route needs, installed on demand.

The pose detector brings rtmlib. Most libraries never shoot a scene this way,
so it is not part of the install: the owner installs it from the Studio when
they first pick the route, as the desktop app adds GPU wheels when needed.
(The body model, Anny, once came this way too, with PyTorch's roma, trimesh
and warp-lang: about 500 MB. Its body is now baked into the app's data and
posed in numpy, ``body.py``.)

They go into their own folder under the user data folder, one per set of pins,
which is put on ``sys.path`` (last, so the app's own packages always win).
``pip install --target`` runs with ``--no-deps``: every dependency rtmlib has
(numpy, onnxruntime, OpenCV, tqdm) is already one of PixlStash's own, and
resolving them again would put second copies in the folder. rtmlib asks for opencv-contrib-python,
which would fight the app's OpenCV; the pose code needs only plain OpenCV.
Wheels only, each checked against its published SHA-256 (``--require-hashes``),
so nothing is built and nothing unexpected runs at install time.

There is deliberately no ``pixlstash[studio-figures]`` pip extra: pip would
resolve rtmlib's opencv-contrib-python next to opencv-python. Packages that
already import from the app's own environment count as installed.
"""

from __future__ import annotations

import hashlib
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from platformdirs import user_data_dir

from pixlstash.pixl_logging import get_logger
from pixlstash.utils.system_utils import child_process_env

logger = get_logger(__name__)

# (distribution, version, the module it installs, the SHA-256 of every wheel
# PyPI has for it).
PACKAGES: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
    (
        "rtmlib",
        "0.0.16",
        "rtmlib",
        ("ba932b25f7d264d7ec4837545c5e7c392001f48b53e22e514cb1497882389eaa",),
    ),
)
# What the install adds, as the Studio tells the owner before they agree.
INSTALL_SIZE_MB = 1
# Seconds: one small wheel, but pip itself can be slow to start on a slow line.
INSTALL_TIMEOUT_S = 1800
_COMPLETE = ".complete"
_STAGING = ".installing-"

_lock = threading.Lock()
_state: dict = {"installing": False, "error": None}


def requirements() -> str:
    """The pinned, hashed requirements file pip installs from."""
    lines = []
    for name, version, _module, digests in PACKAGES:
        hashes = " ".join(f"--hash=sha256:{d}" for d in digests)
        lines.append(f"{name}=={version} {hashes}")
    return "\n".join(lines) + "\n"


def target_dir() -> Path:
    """The folder these pins install into: a new pin set gets a new folder."""
    digest = hashlib.sha256(requirements().encode()).hexdigest()[:12]
    return Path(user_data_dir("pixlstash"), "studio-figures", digest)


def _in_app_env() -> bool:
    """Whether every package already imports from the app's own environment."""
    return all(
        importlib.util.find_spec(module) is not None
        for _name, _version, module, _digests in PACKAGES
    )


def installed() -> bool:
    """Whether the route's packages are there, here or in the app's own env."""
    return (target_dir() / _COMPLETE).is_file() or _in_app_env()


def activate() -> bool:
    """Put the installed folder on ``sys.path``; whether the packages are there."""
    folder = target_dir()
    if (folder / _COMPLETE).is_file() and str(folder) not in sys.path:
        sys.path.append(str(folder))
        importlib.invalidate_caches()
    return installed()


def status() -> dict:
    """``{installed, installing, error, size_mb}`` for the Studio."""
    with _lock:
        return {
            "installed": installed(),
            "installing": _state["installing"],
            "error": _state["error"],
            "size_mb": INSTALL_SIZE_MB,
        }


def start_install() -> bool:
    """Start the install in the background; False if one is running already
    or there is nothing to install."""
    with _lock:
        if _state["installing"] or installed():
            return False
        _state.update(installing=True, error=None)
    threading.Thread(
        target=_install, name="studio-figures-install", daemon=True
    ).start()
    return True


def _install() -> None:
    folder = target_dir()
    error = None
    try:
        error = _pip_install(folder)
    except Exception as exc:
        logger.exception(
            "Installing the Studio's 3D figure packages into %s failed", folder
        )
        error = f"The install stopped: {exc}"
    with _lock:
        _state.update(installing=False, error=error)
    if error is None:
        activate()
        logger.info("Installed the Studio's 3D figure packages into %s", folder)


def _pip_install(folder: Path) -> str | None:
    """Install into a fresh folder beside *folder*, then move it into place.
    Returns the error to show, or None."""
    folder.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=_STAGING, dir=folder.parent))
    try:
        req = staging / "requirements.txt"
        req.write_text(requirements(), encoding="utf-8")
        site = staging / "site"
        args = [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--no-deps",
            "--only-binary=:all:",
            "--require-hashes",
            "--no-input",
            "--disable-pip-version-check",
            "--target",
            str(site),
            "-r",
            str(req),
        ]
        env = child_process_env()
        env.pop("PYTHONPATH", None)
        try:
            done = subprocess.run(
                args,
                env=env,
                capture_output=True,
                text=True,
                timeout=INSTALL_TIMEOUT_S,
                check=False,
            )
        except subprocess.TimeoutExpired:
            logger.warning(
                "pip took over %s s installing into %s", INSTALL_TIMEOUT_S, site
            )
            return "The install took too long. Check the network and try again."
        if done.returncode != 0:
            tail = (done.stderr or done.stdout or "").strip()[-2000:]
            logger.warning(
                "pip failed (exit %s) installing into %s: %s",
                done.returncode,
                site,
                tail,
            )
            last = (
                tail.splitlines()[-1] if tail else f"pip exited with {done.returncode}"
            )
            return f"The install failed: {last}"
        (site / _COMPLETE).write_text(requirements(), encoding="utf-8")
        if folder.exists():
            shutil.rmtree(folder)
        os.replace(site, folder)
        _remove_older_pins(folder)
        return None
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _abandoned(staging: Path) -> bool:
    """Whether *staging* is older than any live install can be."""
    try:
        return time.time() - staging.stat().st_mtime > INSTALL_TIMEOUT_S
    except OSError as exc:
        logger.warning("Could not read the age of %s: %s", staging, exc)
        return False


def _remove_older_pins(folder: Path) -> None:
    """Delete the folders of earlier pin sets beside *folder*: each is about
    INSTALL_SIZE_MB, and only the current one is ever activated."""
    for other in folder.parent.iterdir():
        if other == folder or not other.is_dir():
            continue
        if other.name.startswith(_STAGING) and _abandoned(other):
            # An install killed before its own clean-up: no live one is older
            # than pip's timeout.
            shutil.rmtree(other, ignore_errors=True)
            logger.info("Removed an abandoned 3D figure install in %s", other)
            continue
        if other.name.startswith("."):
            continue
        if not (other / _COMPLETE).is_file():
            continue  # not a finished pin set: another process's, half made
        try:
            shutil.rmtree(other)
            logger.info("Removed the older 3D figure packages in %s", other)
        except OSError as exc:
            logger.warning(
                "Could not remove the older 3D figure packages in %s: %s", other, exc
            )
