"""Install a plugin from the published catalogue, for Settings > Plugins.

The GUI's half of ``pixlstash-cli plugins install <name> --with-deps``, built
on the same :mod:`pixlstash.plugin_install` steps rather than a second
installer: fetch the named plugin from the plugins repository at ``main``,
check it without importing it, ask pip what its requirements would change,
copy it into place, then install exactly that resolution.

Only a name reaches this module. There is no path, URL or ref, so nothing
outside the reviewed repository can be installed from the GUI; custom plugins
stay with the CLI.

**pip's answer is shown only when it matters.** A plugin that adds packages
installs in one go. One that would replace a package already installed (most
likely torch, which PixlStash pins), or take one from somewhere other than
PyPI, stops at ``needs_confirmation`` with nothing written, and goes ahead only
when the caller sends back the exact set it was shown. The CLI refuses those
without ``--force-deps``; here the owner is asked instead.

One install runs at a time, in a background thread, so pip never blocks the
event loop or the vault's writer. The caller polls :func:`status`.
"""

from __future__ import annotations

import importlib
import threading
from typing import Optional

from pixlstash import plugin_install
from pixlstash.pixl_logging import get_logger

logger = get_logger(__name__)

IDLE = "idle"
RUNNING = "running"
NEEDS_CONFIRMATION = "needs_confirmation"
DONE = "done"
FAILED = "failed"

_lock = threading.Lock()
_state: dict = {"status": IDLE}
#: Display names of plugins installed since this process started that load
#: only after a restart. Module state on purpose: a restart is what clears it.
_pending_restart: list[str] = []


class InstallBusy(Exception):
    """Another plugin install is running."""


def status() -> dict:
    """Return the current or last install, and what waits for a restart."""
    with _lock:
        return {**_state, "pending_restart": list(_pending_restart)}


def start(name: str, *, skip_packages: bool = False, accept: list[str]) -> dict:
    """Start installing the published plugin *name* in the background.

    Args:
        name: The plugin's name as the catalogue lists it.
        skip_packages: Install the plugin without its requirements.
        accept: The ``key`` of every flagged package change the owner agreed
            to, as the last ``needs_confirmation`` answer listed them. The
            install goes ahead past that point only when this is exactly the
            set the new resolution flags.

    Returns:
        The status at the moment the install started.

    Raises:
        InstallBusy: An install is already running.
    """
    with _lock:
        if _state["status"] == RUNNING:
            raise InstallBusy(
                f"{_state.get('display_name') or _state['name']} is being "
                "installed. Wait for it to finish."
            )
        _state.clear()
        _state.update(
            status=RUNNING,
            name=name,
            step="fetching",
            display_name=None,
            kind=None,
            message=None,
            changes=[],
            options=[],
            warnings=[],
            packages_skipped=skip_packages,
            plugin_installed=False,
            restart_required=False,
        )
    threading.Thread(
        target=_run,
        args=(name, skip_packages, frozenset(accept)),
        name=f"plugin-install-{name}",
        daemon=True,
    ).start()
    return status()


def _set(**fields) -> None:
    with _lock:
        _state.update(fields)


def _flagged(change: plugin_install.DependencyChange) -> bool:
    """Whether the owner must see *change* before it is installed."""
    return change.moves or change.url is not None


def _describe(change: plugin_install.DependencyChange) -> dict:
    return {
        "name": change.name,
        "version": change.version,
        "installed": change.installed,
        "moves": change.moves,
        "url": change.url,
        "flagged": _flagged(change),
        # The exact artefact, hash included, so agreeing to one resolution
        # cannot be replayed onto a different one.
        "key": change.pin,
    }


def _run(name: str, skip_packages: bool, accept: frozenset[str]) -> None:
    try:
        _install(name, skip_packages, accept)
    except plugin_install.PluginError as exc:
        logger.warning("Installing plugin %r from the catalogue refused: %s", name, exc)
        _set(status=FAILED, step=None, message=str(exc))
    except Exception as exc:
        logger.exception("Installing plugin %r from the catalogue failed", name)
        _set(status=FAILED, step=None, message=f"The install stopped: {exc}")


def _install(name: str, skip_packages: bool, accept: frozenset[str]) -> None:
    with plugin_install.fetch_published(name) as root:
        plan = plugin_install.plan_install(root)
        _set(kind=plan.kind, display_name=plan.display_name, warnings=plan.warnings)

        changes: list[plugin_install.DependencyChange] = []
        if plan.requirements and not skip_packages:
            _set(step="resolving")
            options = plugin_install.pip_options(plan.requirements)
            changes = plugin_install.resolve_requirements(plan.requirements)
            flagged = {change.pin for change in changes if _flagged(change)}
            if flagged and flagged != accept:
                logger.info(
                    "Plugin %r would change installed packages; asking first: %s",
                    name,
                    ", ".join(sorted(flagged)),
                )
                _set(
                    status=NEEDS_CONFIRMATION,
                    step=None,
                    changes=[_describe(change) for change in changes],
                    options=options,
                )
                return

        _set(step="installing_plugin")
        try:
            plugin_install.install(plan)
        except plugin_install.AlreadyInstalled as exc:
            # The message tells a terminal user to pass --force; this page has
            # no such option, and the list it showed was out of date.
            raise plugin_install.PluginError(
                f"{plan.display_name} is already installed. Check again to "
                "update the list."
            ) from exc
        _set(plugin_installed=True)
        logger.info("Installed plugin %s to %s", plan.name, plan.destination)
        message: Optional[str] = None
        if changes:
            _set(step="installing_packages")
            try:
                plugin_install.install_requirements(changes)
            except plugin_install.PluginError as exc:
                # The plugin is in place and stays: say so, do not undo it.
                logger.warning(
                    "Plugin %s installed without its packages: %s", name, exc
                )
                _set(status=FAILED, step=None, message=str(exc))
                return
            # New packages land in folders the import system has already
            # listed; without this an image filter that imports one could fail
            # until the next restart.
            importlib.invalidate_caches()
        elif plan.requirements and skip_packages:
            message = "Installed without its packages."

    # Image filters are rescanned each time the list is read, so a new one
    # loads straight away. Captioning plugins are found at start-up only, and
    # a replaced package keeps its old copy in memory until a restart.
    restart = plan.kind == plugin_install.CAPTIONING or any(
        change.moves for change in changes
    )
    with _lock:
        if restart and plan.display_name not in _pending_restart:
            _pending_restart.append(plan.display_name)
        _state.update(
            status=DONE,
            step=None,
            message=message,
            changes=[_describe(change) for change in changes],
            restart_required=restart,
        )
