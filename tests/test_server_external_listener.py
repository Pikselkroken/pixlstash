"""Tests for the Electron desktop dual-listener / external-server support.

The desktop shell runs the backend as a private loopback service on an ephemeral
HTTP port, and can *optionally* expose a second, external listener (fixed port,
optional HTTPS) for remote devices. These tests cover the config defaulting and
the listener-config construction without binding any sockets, except those that
run a listener in a child process to see it stop with the shell, or to see what
it serves when the remote access port is held.
"""

import asyncio
import gc
import json
import logging
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest
import uvicorn

from pixlstash import mcp_server
from pixlstash.listeners import GRACEFUL_SHUTDOWN_TIMEOUT_S, ListenersMixin
from pixlstash.server import Server
from pixlstash.startup_checks import StartupCheckOutcome, StartupChecks

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def frozen(monkeypatch):
    """Record ``Server.run``'s freezes instead of freezing the test process."""
    calls = []
    monkeypatch.setattr(gc, "freeze", lambda: calls.append(True))
    return calls


def _write_config(tmp_path, **overrides):
    path = os.path.join(tmp_path, "server-config.json")
    base = {"image_root": os.path.join(tmp_path, "images")}
    base.update(overrides)
    with open(path, "w") as handle:
        json.dump(base, handle)
    return path


def test_init_server_config_adds_external_flag_to_fresh_config(tmp_path):
    """A brand-new config gets external_server_enabled defaulted to False."""
    path = os.path.join(tmp_path, "server-config.json")
    config = Server.init_server_config(path)
    assert config["external_server_enabled"] is False
    # And it is persisted, not just returned.
    with open(path) as handle:
        assert json.load(handle)["external_server_enabled"] is False


def test_init_server_config_backfills_external_flag(tmp_path):
    """An existing config without the key has it backfilled to False."""
    path = _write_config(tmp_path, host="localhost", port=9537)
    config = Server.init_server_config(path)
    assert config["external_server_enabled"] is False


def _fake_server(config, password_set=True):
    """A minimal stand-in exposing just what _build_electron_configs touches.

    By default the stand-in reports an owner password is set, so the external
    listener may bind. Pass ``password_set=False`` to simulate the auto-logged-in
    desktop owner who never set a password (the external listener must then
    refuse to bind - see test_external_listener_refused_without_owner_password).
    """
    password_hash = "bcrypt-hash" if password_set else None
    auth = SimpleNamespace(
        get_user=lambda: SimpleNamespace(password_hash=password_hash)
    )
    return SimpleNamespace(api=object(), _server_config=config, auth=auth)


def test_loopback_only_when_external_disabled():
    server = _fake_server({"external_server_enabled": False})
    configs, banner = Server._build_electron_configs(server, "127.0.0.1", 50101)

    assert len(configs) == 1
    loopback = configs[0]
    assert loopback.host == "127.0.0.1"
    assert loopback.port == 50101
    assert not loopback.is_ssl
    # The loopback server owns the app lifespan (uvicorn default, not "off").
    assert loopback.lifespan != "off"
    assert banner == [("Window", "http://127.0.0.1:50101")]


def test_external_http_listener_added_when_enabled():
    server = _fake_server({"external_server_enabled": True, "port": 9537})
    configs, banner = Server._build_electron_configs(server, "127.0.0.1", 50102)

    assert len(configs) == 2
    loopback, external = configs
    # Loopback stays private HTTP on the ephemeral port.
    assert loopback.host == "127.0.0.1"
    assert not loopback.is_ssl
    # External binds all interfaces on the configured port, no SSL here.
    assert external.host == "0.0.0.0"
    assert external.port == 9537
    assert not external.is_ssl
    # Only the loopback runs the lifespan; the external listener must not.
    assert external.lifespan == "off"
    assert ("Remote", "http://0.0.0.0:9537") in banner
    # Neither waits for open requests without limit when the server stops.
    timeouts = [config.timeout_graceful_shutdown for config in configs]
    assert timeouts == [GRACEFUL_SHUTDOWN_TIMEOUT_S] * 2


def test_external_https_listener_uses_ssl_paths(tmp_path):
    keyfile = os.path.join(tmp_path, "key.pem")
    certfile = os.path.join(tmp_path, "cert.pem")
    server = _fake_server(
        {
            "external_server_enabled": True,
            "port": 8443,
            "require_ssl": True,
            "ssl_keyfile": keyfile,
            "ssl_certfile": certfile,
        }
    )
    configs, banner = Server._build_electron_configs(server, "127.0.0.1", 50103)

    external = configs[1]
    assert external.is_ssl
    assert external.ssl_keyfile == keyfile
    assert external.ssl_certfile == certfile
    # The loopback never gets SSL even when require_ssl is on.
    assert not configs[0].is_ssl
    assert ("Remote", "https://0.0.0.0:8443") in banner


def test_external_listener_refused_without_owner_password():
    """Remote access must NOT bind 0.0.0.0 while the owner has no password set.

    The auto-logged-in desktop owner can have password_hash=None; exposing the
    external listener in that state lets any LAN device claim the empty owner
    account (BLOCKER 1). _build_electron_configs must fail closed and serve the
    loopback window only.
    """
    server = _fake_server(
        {"external_server_enabled": True, "port": 9537}, password_set=False
    )
    configs, banner = Server._build_electron_configs(server, "127.0.0.1", 50104)

    # Only the loopback listener - the external one was refused.
    assert len(configs) == 1
    assert configs[0].host == "127.0.0.1"
    assert banner == [("Window", "http://127.0.0.1:50104")]
    # No "Remote" row leaked into the banner.
    assert all(label != "Remote" for label, _ in banner)


def test_external_listener_refused_when_no_auth_service():
    """Fail closed: with no auth service to verify the password, refuse to bind."""
    server = SimpleNamespace(
        api=object(),
        _server_config={"external_server_enabled": True, "port": 9537},
    )
    configs, banner = Server._build_electron_configs(server, "127.0.0.1", 50105)
    assert len(configs) == 1
    assert configs[0].host == "127.0.0.1"


def _fake_lifespan_server(config, password_set=True):
    """A minimal stand-in carrying the few attributes Server.lifespan reads.

    Reuses _fake_server's auth stub (password presence) and adds the no-op vault
    and lifespan bookkeeping fields the startup path touches, so the lifespan can
    run far enough to emit its ready/remote-access log lines without a real vault.
    """
    base = _fake_server(config, password_set=password_set)
    return SimpleNamespace(
        api=base.api,
        _server_config=config,
        auth=base.auth,
        _ws_loop=None,
        _shutdown_on_lifespan=False,
        vault=SimpleNamespace(start=lambda: None, close=lambda: None),
        _external_listener_error=None,
        # lifespan pings telemetry right after vault.start() (cf4da2bf). These
        # tests only exercise the ready/remote-access logging, so the ping is a
        # no-op here - consent and payload are covered by the telemetry suite.
        _maybe_send_telemetry_ping=lambda: None,
        _sweep_video_copies=lambda: None,
    )


def _drive_lifespan(server):
    async def _run():
        async with Server.lifespan(server, app=object()):
            pass

    asyncio.run(_run())


def test_lifespan_reports_remote_access_active_with_password(monkeypatch, caplog):
    """With an owner password set, the ready log reports remote access active."""

    monkeypatch.setenv("PIXLSTASH_INSTALL_TYPE", "electron")
    server = _fake_lifespan_server(
        {
            "external_server_enabled": True,
            "port": 9537,
        },
        password_set=True,
    )
    with caplog.at_level(logging.INFO, logger="pixlstash.server"):
        _drive_lifespan(server)

    assert "Remote access enabled: http://0.0.0.0:9537/" in caplog.text
    assert "NOT active" not in caplog.text


def test_lifespan_warns_remote_access_inactive_without_password(monkeypatch, caplog):
    """Regression: without an owner password the external listener is refused, so
    the ready log must NOT claim remote access is enabled - it warns instead.

    This is the dishonest-log bug: the listener was refused for lack of a
    password (see test_external_listener_refused_without_owner_password) yet the
    startup log previously printed "Remote access enabled", which read as working
    while the host was unreachable from the LAN.
    """

    monkeypatch.setenv("PIXLSTASH_INSTALL_TYPE", "electron")
    server = _fake_lifespan_server(
        {
            "external_server_enabled": True,
            "port": 9537,
        },
        password_set=False,
    )
    with caplog.at_level(logging.INFO, logger="pixlstash.server"):
        _drive_lifespan(server)

    assert "Remote access enabled" not in caplog.text
    assert "Remote access is configured but NOT active" in caplog.text


def test_lifespan_warns_remote_access_inactive_when_its_port_was_held(
    monkeypatch, caplog
):
    """The ready log says why, and does not claim remote access is enabled."""

    monkeypatch.setenv("PIXLSTASH_INSTALL_TYPE", "electron")
    server = _fake_lifespan_server({"external_server_enabled": True, "port": 9537})
    server._external_listener_error = "Address already in use"
    with caplog.at_level(logging.INFO, logger="pixlstash.server"):
        _drive_lifespan(server)

    assert "Remote access enabled" not in caplog.text
    assert "Remote access is configured but NOT active: port 9537" in caplog.text
    assert "Address already in use" in caplog.text


def _run_startup_port_check(server_config, server_config_path, logger):
    checks = StartupChecks(
        server_config=server_config,
        server_config_path=server_config_path,
        logger=logger,
    )

    outcome = StartupCheckOutcome()
    checks._check_port_bindable(outcome)
    return outcome


@pytest.mark.parametrize(
    ("install_type", "remote_access", "refused"),
    [
        # The window uses a free loopback port of its own, so the desktop starts
        # whoever holds the configured one, with remote access on or off.
        ("electron", False, False),
        ("electron", True, False),
        # pip and Docker have no other port to serve.
        ("pip", False, True),
        ("docker", False, True),
    ],
)
def test_a_held_port_stops_every_install_but_the_desktop(
    tmp_path, monkeypatch, install_type, remote_access, refused
):
    """We hold the configured port first, then ask the startup check about it."""

    monkeypatch.setenv("PIXLSTASH_INSTALL_TYPE", install_type)
    # create_server leaves SO_REUSEADDR off on Windows, where two sockets that
    # both set it share one port and nothing is held.
    with socket.create_server(("127.0.0.1", 0)) as blocker:
        busy_port = blocker.getsockname()[1]
        config = {
            "host": "127.0.0.1",
            "port": busy_port,
            "external_server_enabled": remote_access,
        }
        outcome = _run_startup_port_check(
            config, os.path.join(tmp_path, "server-config.json"), logging.getLogger()
        )
    if refused:
        [failure] = outcome.hard_failures
        assert f"Server cannot bind to 127.0.0.1:{busy_port}" in failure
    else:
        assert not outcome.hard_failures


@pytest.mark.parametrize("host", ["127.0.0.1", "::"])
def test_port_check_looks_at_the_address_set_in_the_environment(
    tmp_path, monkeypatch, host
):
    """PIXLSTASH_HOST and PIXLSTASH_PORT decide what the server binds, so a busy
    port in the config does not stop the start and a busy one there does.

    "::" is bound as IPv6 alone, as asyncio does, so it needs its own socket
    family.
    """
    monkeypatch.delenv("PIXLSTASH_INSTALL_TYPE", raising=False)
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    if family == socket.AF_INET6 and not socket.has_ipv6:
        pytest.skip("no IPv6 on this machine")
    config_path = os.path.join(tmp_path, "server-config.json")
    with (
        socket.create_server(("127.0.0.1", 0)) as configured,
        socket.create_server((host, 0), family=family) as chosen,
    ):
        config = {"host": "127.0.0.1", "port": configured.getsockname()[1]}
        port = chosen.getsockname()[1]
        monkeypatch.setenv("PIXLSTASH_HOST", host)
        monkeypatch.setenv("PIXLSTASH_PORT", str(port))

        busy = _run_startup_port_check(config, config_path, logging.getLogger())
        chosen.close()
        free = _run_startup_port_check(config, config_path, logging.getLogger())

    assert len(busy.hard_failures) == 1
    assert f"{host}:{port}" in busy.hard_failures[0]
    assert free.hard_failures == []


def test_ready_message_names_the_address_set_in_the_environment(monkeypatch, caplog):
    """The link must open the server. A wildcard address is shown as loopback."""
    monkeypatch.delenv("PIXLSTASH_INSTALL_TYPE", raising=False)
    monkeypatch.setenv("PIXLSTASH_HOST", "0.0.0.0")
    monkeypatch.setenv("PIXLSTASH_PORT", "61234")
    server = _fake_lifespan_server({"host": "localhost", "port": 9537})

    with caplog.at_level(logging.INFO, logger="pixlstash.server"):
        _drive_lifespan(server)

    assert "Open in your browser: http://127.0.0.1:61234/" in caplog.text


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))


def test_ctrl_c_shuts_down_without_a_traceback(monkeypatch, tmp_path):
    """Ctrl-C is how a foreground server is stopped, not a crash.

    ``Server.run`` calls ``uvicorn.Server.run()`` directly rather than
    ``uvicorn.run()``, because it needs the concrete listener handle for the
    switch-failure path. That bypasses the ``except KeyboardInterrupt: pass``
    inside ``uvicorn.run()``, which is what let a plain Ctrl-C print an asyncio
    traceback all the way out of ``__main__``.

    The ``finally`` cleanup still has to run: an interrupted server closes its
    vault and hub like any other exit.
    """

    monkeypatch.delenv("PIXLSTASH_INSTALL_TYPE", raising=False)
    monkeypatch.delenv("PIXLSTASH_HOST", raising=False)
    monkeypatch.delenv("PIXLSTASH_PORT", raising=False)

    class _InterruptedListener:
        def __init__(self, *_args, **_kwargs):
            pass

        def run(self):
            raise KeyboardInterrupt

    monkeypatch.setattr(uvicorn, "Server", _InterruptedListener)
    monkeypatch.setattr(uvicorn, "Config", lambda *a, **k: None)

    closed = []
    server = SimpleNamespace(
        api=object(),
        _server_config={"host": "127.0.0.1", "port": 9537},
        _server_config_path=str(tmp_path / "server-config.json"),
        _shutdown_on_lifespan=False,
        _uvicorn_servers=[],
        vault=SimpleNamespace(),
        _get_version=lambda: "0.0.0-test",
        _print_banner=lambda *a, **k: None,
        _close_active_vault=lambda: closed.append("vault"),
        _close_hub=lambda: closed.append("hub"),
    )

    Server.run(server)  # must not raise

    assert closed == ["vault", "hub"], (
        "an interrupted server must still close the vault and the hub"
    )


def test_a_server_started_off_the_main_thread_runs_and_closes(monkeypatch, tmp_path):
    """Only the main thread may set signal handlers; uvicorn skips them elsewhere."""
    monkeypatch.delenv("PIXLSTASH_INSTALL_TYPE", raising=False)
    monkeypatch.delenv("PIXLSTASH_HOST", raising=False)
    monkeypatch.delenv("PIXLSTASH_PORT", raising=False)
    events = []

    class _Listener:
        def __init__(self, *_args, **_kwargs):
            pass

        def run(self):
            events.append("served")

    monkeypatch.setattr(uvicorn, "Server", _Listener)
    monkeypatch.setattr(uvicorn, "Config", lambda *a, **k: None)
    server = SimpleNamespace(
        api=object(),
        _server_config={"host": "127.0.0.1", "port": 9537},
        _server_config_path=str(tmp_path / "server-config.json"),
        vault=SimpleNamespace(),
        _get_version=lambda: "0.0.0-test",
        _print_banner=lambda *a, **k: None,
        _close_active_vault=lambda: events.append("vault"),
        _close_hub=lambda: events.append("hub"),
    )
    errors = []

    def _run():
        try:
            Server.run(server)
        except Exception as exc:
            errors.append(exc)

    worker = threading.Thread(target=_run)
    worker.start()
    worker.join(timeout=10)

    assert errors == []
    assert events == ["served", "vault", "hub"]


def test_run_bounds_how_long_shutdown_waits_for_open_requests(monkeypatch, tmp_path):
    """A stopping server cancels requests still open after a bound."""
    monkeypatch.delenv("PIXLSTASH_INSTALL_TYPE", raising=False)
    monkeypatch.delenv("PIXLSTASH_HOST", raising=False)
    monkeypatch.delenv("PIXLSTASH_PORT", raising=False)
    configs = []

    class _Listener:
        def __init__(self, *_args, **_kwargs):
            pass

        def run(self):
            pass

    monkeypatch.setattr(uvicorn, "Server", _Listener)
    monkeypatch.setattr(
        uvicorn, "Config", lambda _app, **kwargs: configs.append(kwargs)
    )
    server = SimpleNamespace(
        api=object(),
        _server_config={},
        _server_config_path=str(tmp_path / "server-config.json"),
        vault=None,
        _get_version=lambda: "0.0.0-test",
        _print_banner=lambda *a, **k: None,
        _close_hub=lambda: None,
    )

    Server.run(server)

    timeouts = [config.get("timeout_graceful_shutdown") for config in configs]
    assert timeouts == [GRACEFUL_SHUTDOWN_TIMEOUT_S]


def test_the_desktop_backend_records_its_window_for_pixlstash_mcp(
    monkeypatch, tmp_path
):
    """pixlstash-mcp finds the desktop window from the file written here.

    The desktop app binds the configured port only for remote access, so the
    window's loopback port is the one address an agent on this computer can
    always reach. The file is written before the listeners start, beside the
    server-config.json the desktop shim passes to pixlstash-mcp.
    """
    monkeypatch.setenv("PIXLSTASH_INSTALL_TYPE", "electron")
    monkeypatch.setenv("PIXLSTASH_HOST", "127.0.0.1")
    monkeypatch.setenv("PIXLSTASH_PORT", "62811")
    config_path = tmp_path / "server-config.json"
    served = []
    server = SimpleNamespace(
        _server_config={"port": 8000},
        _server_config_path=str(config_path),
        _get_version=lambda: "0.0.0-test",
        _run_electron_listeners=lambda version, host, port: served.append(
            mcp_server.recorded_server_url(str(config_path))
        ),
    )

    Server.run(server)

    assert served == ["http://127.0.0.1:62811"]


def test_a_standalone_server_records_its_address_for_pixlstash_mcp(
    monkeypatch, tmp_path
):
    """The config does not name an address that came from the environment, so
    pixlstash-mcp called the configured port and found nothing there."""
    monkeypatch.delenv("PIXLSTASH_INSTALL_TYPE", raising=False)
    monkeypatch.setenv("PIXLSTASH_HOST", "0.0.0.0")
    monkeypatch.setenv("PIXLSTASH_PORT", "61234")
    monkeypatch.setattr(
        uvicorn, "Server", lambda config: SimpleNamespace(run=lambda: None)
    )
    monkeypatch.setattr(uvicorn, "Config", lambda *a, **k: None)
    config_path = str(tmp_path / "server-config.json")
    server = SimpleNamespace(
        api=object(),
        _server_config={"port": 9537, "require_ssl": True},
        _server_config_path=config_path,
        vault=None,
        _get_version=lambda: "0.0.0-test",
        _print_banner=lambda *a, **k: None,
        _close_hub=lambda: None,
    )

    Server.run(server)

    assert mcp_server.recorded_server_url(config_path) == "https://127.0.0.1:61234"


_DESKTOP_LISTENER = """
import uvicorn
from types import SimpleNamespace
from pixlstash.listeners import ListenersMixin

async def app(scope, receive, send):
    pass

stand_in = SimpleNamespace(
    _build_electron_configs=lambda host, port: (
        [uvicorn.Config(app, host=host, port=port, lifespan="off")],
        [("Window", "test")],
    ),
    _print_banner=lambda *args: None,
)
ListenersMixin._run_electron_listeners(stand_in, "0.0.0-test", "127.0.0.1", 0)
"""


@pytest.mark.skipif(os.name == "nt", reason="the shell passes the pipe on POSIX only")
def test_the_desktop_backend_stops_when_the_shell_is_gone():
    """A shell killed outright runs no quit handler; its pipe closing is the signal."""
    read_end, write_end = os.pipe()
    backend = subprocess.Popen(
        # With -c the child puts its cwd first on sys.path, so it imports this
        # checkout's pixlstash rather than whichever one is installed.
        [sys.executable, "-c", _DESKTOP_LISTENER],
        cwd=REPO_ROOT,
        env={**os.environ, "PIXLSTASH_DESKTOP_SHELL_FD": str(read_end)},
        pass_fds=(read_end,),
        stderr=subprocess.PIPE,
        text=True,
    )
    os.close(read_end)
    os.close(write_end)
    try:
        # It stops in under a second here; the rest is margin for a slow runner.
        _, stderr = backend.communicate(timeout=15)
    finally:
        backend.kill()
        backend.wait()
    assert "Uvicorn running on" in stderr
    assert backend.returncode == 0, stderr


_STANDARD_SERVER = """
import logging
import sys
from types import SimpleNamespace
from pixlstash.server import Server

# Server.run leaves uvicorn's lines to the root logger; give it a handler so
# "Uvicorn running on" reaches stderr.
logging.basicConfig(level=logging.INFO)

async def app(scope, receive, send):
    pass

stand_in = SimpleNamespace(
    api=app,
    _server_config={"host": "127.0.0.1", "port": 0},
    _server_config_path=sys.argv[1],
    _get_version=lambda: "0.0.0-test",
    _print_banner=lambda *args: None,
    vault=SimpleNamespace(),
    _close_active_vault=lambda: print("vault closed", flush=True),
    _close_hub=lambda: print("hub closed", flush=True),
)
Server.run(stand_in)
"""


# Ctrl+Break on Windows, sent on a POSIX runner. uvicorn captures SIGBREAK only
# on win32, so the child names SIGUSR1 as SIGBREAK and adds it to uvicorn's list.
_AS_IF_CTRL_BREAK = """
import signal
import uvicorn.server

signal.SIGBREAK = signal.SIGUSR1
uvicorn.server.HANDLED_SIGNALS += (signal.SIGBREAK,)
"""


@pytest.mark.skipif(os.name == "nt", reason="the signals are sent the POSIX way")
@pytest.mark.parametrize(
    ("prelude", "stop_signal"),
    [
        pytest.param("", getattr(signal, "SIGTERM", None), id="SIGTERM"),
        pytest.param(
            _AS_IF_CTRL_BREAK, getattr(signal, "SIGUSR1", None), id="SIGBREAK"
        ),
    ],
)
def test_a_stop_signal_still_closes_the_vault_and_the_hub(
    prelude, stop_signal, tmp_path
):
    """A stop signal closes the library like Ctrl-C does.

    ``kill`` and ``systemctl stop`` send SIGTERM, and Ctrl+Break on Windows
    sends SIGBREAK. After its own shutdown uvicorn raises the signal again,
    which under the default action ends the process before the clean-up.
    """
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in ("PIXLSTASH_INSTALL_TYPE", "PIXLSTASH_HOST", "PIXLSTASH_PORT")
    }
    backend = subprocess.Popen(
        [
            sys.executable,
            "-c",
            prelude + _STANDARD_SERVER,
            str(tmp_path / "server-config.json"),
        ],
        cwd=REPO_ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    # Reading stderr blocks; the timer ends a backend that never starts.
    watchdog = threading.Timer(60, backend.kill)
    watchdog.start()
    try:
        for line in backend.stderr:
            if "Uvicorn running on" in line:
                break
        backend.send_signal(stop_signal)
        stdout, stderr = backend.communicate(timeout=15)
    finally:
        watchdog.cancel()
        backend.kill()
        backend.wait()
    assert "vault closed" in stdout, stderr
    assert "hub closed" in stdout, stderr
    assert backend.returncode == 0, stderr


def test_the_desktop_backend_stops_when_the_shell_process_exits():
    """On Windows the shell passes no pipe; the backend watches its process id."""
    shell = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    backend = subprocess.Popen(
        [sys.executable, "-c", _DESKTOP_LISTENER],
        cwd=REPO_ROOT,
        env={**os.environ, "PIXLSTASH_DESKTOP_SHELL_PID": str(shell.pid)},
        stderr=subprocess.PIPE,
        text=True,
    )
    output = []
    serving = threading.Event()

    def read_stderr():
        for line in backend.stderr:
            output.append(line)
            if "Uvicorn running on" in line:
                serving.set()

    reader = threading.Thread(target=read_stderr, daemon=True)
    reader.start()
    try:
        assert serving.wait(30), "".join(output)
        # A wait that returned at once would stop the backend of every desktop
        # start, and the stop below would still pass.
        time.sleep(2)
        assert backend.poll() is None, "".join(output)
        assert "The desktop shell has gone" not in "".join(output)
        shell.kill()
        shell.wait()
        backend.wait(timeout=15)
        reader.join(5)
    finally:
        shell.kill()
        shell.wait()
        backend.kill()
        backend.wait()
    assert backend.returncode == 0, "".join(output)


_DESKTOP_WITH_REMOTE_ACCESS = """
import sys
from types import SimpleNamespace
from pixlstash.listeners import ListenersMixin
from pixlstash.utils.std_streams import force_utf8_streams

async def app(scope, receive, send):
    if scope["type"] != "http":
        return
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"served"})

class Backend(ListenersMixin):
    api = staticmethod(app)
    auth = SimpleNamespace(
        get_user=lambda: SimpleNamespace(password_hash="test-hash")
    )
    _server_config = {"external_server_enabled": True, "port": int(sys.argv[2])}

force_utf8_streams()  # as the app does; a Windows pipe takes no banner otherwise
sys.stdout.reconfigure(line_buffering=True)  # the banner, before the kill
Backend()._run_electron_listeners("0.0.0-test", "127.0.0.1", int(sys.argv[1]))
"""


def _free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _answer(port, backend):
    """What *port* serves, once it does; ``None`` when *backend* ends first."""
    deadline = time.monotonic() + 30
    while backend.poll() is None and time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=10) as got:
                return got.read()
        except urllib.error.URLError:
            time.sleep(0.1)
    return None


@pytest.mark.parametrize("held", [False, True], ids=["free port", "held port"])
def test_the_window_is_served_whoever_holds_the_remote_access_port(held):
    """Another program on that port turns remote access off, not the app.

    The shell learns it from the record on stderr. With the port free both
    listeners serve and there is no record.
    """
    window_port = _free_port()
    remote_port = _free_port()
    holder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if held:
        holder.bind(("0.0.0.0", remote_port))
        holder.listen(1)
    backend = subprocess.Popen(
        [
            sys.executable,
            "-c",
            _DESKTOP_WITH_REMOTE_ACCESS,
            str(window_port),
            str(remote_port),
        ],
        cwd=REPO_ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
    )
    try:
        window = _answer(window_port, backend)
        remote = None if held else _answer(remote_port, backend)
    finally:
        backend.kill()
        stdout, stderr = backend.communicate()
        holder.close()
    assert window == b"served", stderr
    assert held or remote == b"served", stderr
    # Windows has two codes for a held port.
    record = re.findall(r"^PIXLSTASH_REMOTE_ACCESS_OFF=(.*)$", stderr, re.MULTILINE)
    assert record in ([["EADDRINUSE"], ["EACCES"]] if held else [[]]), stderr
    # The banner names only what is served.
    assert ("Remote" in stdout) is not held


class _ListenerUntilTheWatchEnds:
    """Stands in for ``uvicorn.Server``: serves until the shell-pipe watch ends."""

    def __init__(self, config):
        self.config = config
        self.should_exit = False

    async def serve(self):
        for thread in threading.enumerate():
            if thread.name == "desktop-shell-watch":
                await asyncio.to_thread(thread.join, 10)


def _run_desktop_listeners(monkeypatch):
    monkeypatch.setattr(uvicorn, "Server", _ListenerUntilTheWatchEnds)
    stand_in = SimpleNamespace(
        _build_electron_configs=lambda host, port: (
            [SimpleNamespace(host=host, port=port)],
            [("Window", "test")],
        ),
        _print_banner=lambda *args: None,
    )
    ListenersMixin._run_electron_listeners(stand_in, "0.0.0-test", "127.0.0.1", 0)


@pytest.mark.skipif(os.name == "nt", reason="the shell passes the pipe on POSIX only")
def test_a_shell_pipe_the_backend_cannot_read_is_logged(monkeypatch, tmp_path, caplog):
    """Without the watch the backend outlives the shell, so the log must say why."""
    not_a_pipe = os.open(tmp_path, os.O_RDONLY)  # read() on a folder fails
    monkeypatch.setenv("PIXLSTASH_DESKTOP_SHELL_FD", str(not_a_pipe))
    try:
        with caplog.at_level(logging.WARNING, logger="pixlstash.listeners"):
            _run_desktop_listeners(monkeypatch)
    finally:
        os.close(not_a_pipe)
    assert f"(fd {not_a_pipe})" in caplog.text


def test_a_shell_pipe_number_the_backend_cannot_parse_is_logged(monkeypatch, caplog):
    """A malformed value leaves the backend serving, and the log says what it was."""
    monkeypatch.setenv("PIXLSTASH_DESKTOP_SHELL_FD", "three")
    with caplog.at_level(logging.WARNING, logger="pixlstash.listeners"):
        _run_desktop_listeners(monkeypatch)
    assert "PIXLSTASH_DESKTOP_SHELL_FD='three'" in caplog.text


def test_run_freezes_the_startup_heap_before_serving(monkeypatch, tmp_path, frozen):
    """Full collections skip what start-up built: it is frozen before serving."""
    monkeypatch.delenv("PIXLSTASH_INSTALL_TYPE", raising=False)
    monkeypatch.delenv("PIXLSTASH_HOST", raising=False)
    monkeypatch.delenv("PIXLSTASH_PORT", raising=False)
    frozen_when_serving = []

    class _Listener:
        def __init__(self, *_args, **_kwargs):
            pass

        def run(self):
            frozen_when_serving.append(len(frozen))

    monkeypatch.setattr(uvicorn, "Server", _Listener)
    monkeypatch.setattr(uvicorn, "Config", lambda *a, **k: None)
    server = SimpleNamespace(
        api=object(),
        _server_config={},
        _server_config_path=str(tmp_path / "server-config.json"),
        vault=None,
        _get_version=lambda: "0.0.0-test",
        _print_banner=lambda *a, **k: None,
        _close_hub=lambda: None,
    )

    Server.run(server)

    assert frozen_when_serving == [1]


def test_a_process_started_after_the_backend_is_not_taken_for_the_shell(
    monkeypatch, caplog
):
    """Windows reuses process ids: a later process with the shell's id means it went."""
    later = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    monkeypatch.setenv("PIXLSTASH_DESKTOP_SHELL_PID", str(later.pid))
    try:
        with caplog.at_level(logging.INFO, logger="pixlstash.listeners"):
            _run_desktop_listeners(monkeypatch)
    finally:
        later.kill()
        later.wait()
    assert f"process id {later.pid} now belongs to a newer process" in caplog.text
    assert "The desktop shell has gone" in caplog.text


def test_a_shell_gone_before_the_backend_serves_stops_it(monkeypatch, caplog):
    """The shell crashed while the backend was still starting."""
    gone = subprocess.Popen([sys.executable, "-c", "pass"])
    gone.wait()
    monkeypatch.setenv("PIXLSTASH_DESKTOP_SHELL_PID", str(gone.pid))
    with caplog.at_level(logging.WARNING, logger="pixlstash.listeners"):
        _run_desktop_listeners(monkeypatch)
    assert "The desktop shell has gone" in caplog.text
