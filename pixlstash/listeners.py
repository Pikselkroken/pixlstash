"""Listener orchestration for the PixlStash server.

Extracted verbatim from ``pixlstash.server`` (Phase 2, §4.1 of the backend
refactor). Owns LAN-IP discovery, the startup banner, and the Electron desktop
dual-listener launch path (a private loopback HTTP listener plus an optional
external listener). ``Server`` inherits ``ListenersMixin`` so the original
``self.``-bound call sites in ``run()``/``lifespan``/``__init__`` are unchanged.
"""

import asyncio
import errno
import os
import signal
import socket
import sys
import threading

import psutil
import uvicorn

from pixlstash.auth import uvicorn_forwarded_allow_ips
from pixlstash.pixl_logging import get_logger, uvicorn_log_config

logger = get_logger(__name__)

# The file descriptor of a pipe the desktop shell holds the other end of, set by
# the shell on macOS and Linux.
DESKTOP_SHELL_FD_ENV = "PIXLSTASH_DESKTOP_SHELL_FD"

# The desktop shell's process id, set by the shell on Windows, which passes no
# pipe and does not end a child process when its parent ends.
DESKTOP_SHELL_PID_ENV = "PIXLSTASH_DESKTOP_SHELL_PID"

# How long a stopping server waits for open requests before it cancels them,
# so that the lifespan shutdown that closes the vault starts inside the ten
# seconds ``docker stop`` allows before it sends SIGKILL. It does not bound the
# close itself, which can take longer: a stop with a slow close is still killed.
GRACEFUL_SHUTDOWN_TIMEOUT_S = 5

# Starts the stderr line that tells the desktop shell remote access is off
# because its port could not be opened; the error code follows
# (``UpgradeMarkerReader`` in electron/src/backend/ServerProcess.ts).
REMOTE_ACCESS_OFF_PREFIX = "PIXLSTASH_REMOTE_ACCESS_OFF="

# What a wildcard bind address is reached by from this computer.
_LOOPBACK_FOR_WILDCARD = {"0.0.0.0": "127.0.0.1", "::": "::1"}


def listen_address(server_config: dict) -> tuple[str, int]:
    """The host and port this process serves on.

    ``PIXLSTASH_HOST`` and ``PIXLSTASH_PORT`` (set by ``docker run -e`` and the
    desktop shell) win over the config; a blank one leaves the config's value.
    Everything that names or checks the address asks here, so none of it can
    describe an address the server is not on. In the desktop app this is the
    window's loopback listener; remote access binds the config's own port.
    """
    host = os.environ.get("PIXLSTASH_HOST", "").strip() or str(
        server_config.get("host", "localhost")
    )
    port = os.environ.get("PIXLSTASH_PORT", "").strip()
    if port:
        try:
            return host, int(port)
        except ValueError:
            logger.warning("Ignoring invalid PIXLSTASH_PORT=%r (not an integer).", port)
    return host, int(server_config.get("port", 9537))


def local_url(scheme: str, host: str, port: int) -> str:
    """The URL that reaches a server listening on *host* from this computer."""
    host = _LOOPBACK_FOR_WILDCARD.get(host, host)
    return f"{scheme}://{f'[{host}]' if ':' in host else host}:{port}"


def _stop_when_the_shell_is_gone(fd, loop, stop):
    """Read *fd* until the shell's end closes, then run *stop* on *loop*.

    The kernel closes the shell's end however the shell ends, a crash or SIGKILL
    included, which skip its quit handlers. The shell never writes to it.
    """
    try:
        while os.read(fd, 4096):
            pass
    except OSError as exc:
        logger.warning(
            "Can't read the desktop shell's pipe (fd %d): %s. The backend will "
            "not stop by itself when the shell goes.",
            fd,
            exc,
        )
        return
    _stop_now_the_shell_is_gone(loop, stop)


def _stop_when_the_shell_process_exits(pid, loop, stop):
    """Wait for the shell process *pid* to end, then run *stop* on *loop*.

    A process created after this one holds a reused id, so the shell had already
    gone.
    """
    try:
        shell = psutil.Process(pid)
        if shell.create_time() <= psutil.Process().create_time():
            shell.wait()
        else:
            logger.info(
                "The desktop shell's process id %d now belongs to a newer "
                "process, so the shell had already gone.",
                pid,
            )
    except psutil.NoSuchProcess:
        logger.info("The desktop shell (pid %d) had already gone.", pid)
    except psutil.Error as exc:
        logger.warning(
            "Can't watch the desktop shell's process (pid %d): %s. The backend "
            "will not stop by itself when the shell goes.",
            pid,
            exc,
        )
        return
    _stop_now_the_shell_is_gone(loop, stop)


def _stop_now_the_shell_is_gone(loop, stop):
    logger.warning("The desktop shell has gone; stopping the backend.")
    try:
        loop.call_soon_threadsafe(stop)
    except RuntimeError:
        logger.info("The desktop shell went after the backend stopped serving.")


def _get_lan_ip() -> str | None:
    """Return the machine's primary LAN IP by probing an outbound UDP route.

    Does not send any data. Returns None if the IP cannot be determined.
    """
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError as exc:
        # No default route / unreachable interface: we cannot determine the LAN
        # IP. Log it so a misconfigured host that can't add the LAN IP to the
        # cert SAN leaves a diagnostic instead of failing silently.
        logger.warning("Could not determine LAN IP: %s", exc)
        return None


def _open_port(host: str, port: int) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if os.name == "posix":
            # As asyncio does for a listener of its own. On Windows the
            # option would share a port another program holds.
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
    except OSError:
        sock.close()
        raise
    return sock


class ListenersMixin:
    """Startup banner and Electron desktop listener orchestration for ``Server``."""

    # Why the external listener's port could not be opened, once it was tried.
    _external_listener_error: str | None = None

    @staticmethod
    def _print_banner(version, labelled_urls):
        """Print the startup box, one ``Label : url`` row per listener."""
        _w = 54
        _b = "═" * _w
        lines = [
            f"  ╔{_b}╗",
            f"  ║{'  PixlStash  v' + version:<{_w}}║",
            f"  ╠{_b}╣",
            f"  ║{'  GitHub : https://github.com/pikselkroken/pixlstash':<{_w}}║",
        ]
        for label, url in labelled_urls:
            lines.append(f"  ║{'  ' + f'{label:<6}' + ' : ' + url:<{_w}}║")
        lines.append(f"  ╚{_b}╝")
        print("\n" + "\n".join(lines) + "\n")

    def _external_listener_password_ready(self) -> bool:
        """Return True only if the owner account has a password set.

        The external (remote access) listener binds ``0.0.0.0`` and is reachable
        from the LAN. The desktop owner is auto-logged-in via the seeded loopback
        session and never goes through registration, so ``password_hash`` can be
        ``None``. Binding the external listener in that state lets any LAN device
        claim the empty owner account, so we refuse to expose it until a password
        exists. Fails closed: any error determining the state is treated as "not
        ready" and logged.
        """
        auth = getattr(self, "auth", None)
        if auth is None:
            # No auth service wired (e.g. a unit-test stand-in). Fail closed.
            logger.error(
                "Refusing external listener: no auth service available to verify "
                "an owner password is set."
            )
            return False
        try:
            user = auth.get_user()
        except Exception as exc:
            logger.error(
                "Refusing external listener: failed to load the owner user to "
                "verify a password is set: %s",
                exc,
            )
            return False
        if user is None or not user.password_hash:
            return False
        return True

    def _build_electron_configs(self, loop_host, loop_port):
        """Build the uvicorn configs (and banner rows) for the desktop listeners.

        Always yields the loopback listener - plain HTTP on the ephemeral
        ``loop_host``/``loop_port`` the shell forces (PIXLSTASH_HOST/PORT) - and,
        when the user has enabled remote access, a second *external* listener on
        the configured port (optionally HTTPS). Both serve the same FastAPI app;
        the external one runs with ``lifespan='off'`` so the loopback server is
        the sole owner of the app lifespan (the vault starts/stops exactly once).

        Returns ``(configs, banner)`` where ``banner`` is a list of
        ``(label, url)`` rows. Pure (no side effects beyond logging) so it can be
        unit-tested without binding sockets.
        """
        forwarded_allow_ips = uvicorn_forwarded_allow_ips(
            self._server_config.get("trusted_proxies") or []
        )
        configs = [
            uvicorn.Config(
                self.api,
                host=loop_host,
                port=loop_port,
                log_config=uvicorn_log_config,
                proxy_headers=True,
                forwarded_allow_ips=forwarded_allow_ips,
                timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_TIMEOUT_S,
            )
        ]
        banner = [("Window", f"http://{loop_host}:{loop_port}")]

        if self._server_config.get("external_server_enabled", False):
            if not ListenersMixin._external_listener_password_ready(self):
                logger.error(
                    "Refusing to bind the external (remote access) listener: the "
                    "owner account has no password set. Set an owner password "
                    "before enabling remote access so a LAN device cannot claim "
                    "the account. Serving the loopback window only."
                )
                return configs, banner
            ext_host = "0.0.0.0"
            ext_port = int(self._server_config.get("port", 9537))
            if not self._server_config.get("require_ssl", False):
                logger.warning(
                    "Remote access is enabled over plain HTTP on %s:%s: the owner "
                    "password and session cookie cross the network in cleartext. "
                    "Enable require_ssl to serve the remote listener over HTTPS.",
                    ext_host,
                    ext_port,
                )
            ext_kwargs = dict(
                host=ext_host,
                port=ext_port,
                log_config=uvicorn_log_config,
                lifespan="off",
                proxy_headers=True,
                forwarded_allow_ips=forwarded_allow_ips,
                timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_TIMEOUT_S,
            )
            scheme = "http"
            if self._server_config.get("require_ssl", False):
                ext_kwargs["ssl_keyfile"] = self._server_config.get("ssl_keyfile")
                ext_kwargs["ssl_certfile"] = self._server_config.get("ssl_certfile")
                scheme = "https"
                print(
                    "[SSL] External listener using SSL: "
                    f"keyfile={self._server_config.get('ssl_keyfile')}, "
                    f"certfile={self._server_config.get('ssl_certfile')}"
                )
            configs.append(uvicorn.Config(self.api, **ext_kwargs))
            banner.append(("Remote", f"{scheme}://{ext_host}:{ext_port}"))

        return configs, banner

    def _bind_external_listener(self, config) -> socket.socket | None:
        """Open the external listener's port, or say why remote access is off.

        uvicorn ends the whole process when it cannot bind, and the window's
        listener would go with it. So the port is opened here, before either
        listener serves. On failure the reason is logged, kept for the ready log
        and the ComfyUI link, and its code is sent to the desktop shell.

        macOS and Windows open 0.0.0.0 beside a program that holds 127.0.0.1 on
        the same port, and calls from this computer then reach that program. So
        127.0.0.1 is opened first and closed again: no system shares that one.

        Returns:
            The bound socket, or ``None`` when the port cannot be opened.
        """
        try:
            _open_port("127.0.0.1", config.port).close()
            return _open_port(config.host, config.port)
        except OSError as exc:
            self._external_listener_error = exc.strerror or str(exc)
            logger.error(
                "Cannot open the external (remote access) listener on %s:%s: %s. "
                "Serving the desktop window only. Close the program that uses "
                "the port, or choose another port (Settings → Server), then "
                "restart.",
                config.host,
                config.port,
                exc,
            )
            # The codes the shell's own port check gives: Node drops Windows'
            # "WSA" from the name.
            code = errno.errorcode.get(exc.errno, "EUNKNOWN").removeprefix("WSA")
            sys.stderr.write(f"{REMOTE_ACCESS_OFF_PREFIX}{code}\n")
            sys.stderr.flush()
            return None

    def _run_electron_listeners(self, version, loop_host, loop_port):
        """Serve the desktop backend's loopback and (optional) external listeners.

        See :meth:`_build_electron_configs` for the listener layout. The two
        servers run in one event loop; a single combined signal handler stops
        both on SIGTERM/SIGINT, and so does the shell going (see
        ``DESKTOP_SHELL_FD_ENV`` and ``DESKTOP_SHELL_PID_ENV``).
        """
        configs, banner = self._build_electron_configs(loop_host, loop_port)
        external_socket = None
        if len(configs) > 1:
            external_socket = self._bind_external_listener(configs[1])
            if external_socket is None:
                del configs[1:], banner[1:]
        self._print_banner(version, banner)

        servers = [uvicorn.Server(config) for config in configs]
        self._uvicorn_servers = servers

        # ``banner`` rows are produced in the same order as ``configs`` by
        # ``_build_electron_configs`` (loopback first, optional external second),
        # so the label for each server is its banner row. Fall back to the bound
        # socket if the banner is somehow shorter than the server list.
        labels = [f"{label} ({url})" for label, url in banner[: len(servers)]]
        while len(labels) < len(servers):
            cfg = servers[len(labels)].config
            labels.append(f"listener ({cfg.host}:{cfg.port})")

        async def _serve():
            running_loop = asyncio.get_running_loop()

            def _stop():
                for server in servers:
                    server.should_exit = True

            # Each uvicorn server also installs its own handler while it serves,
            # but the last one installed stops only its own server. This handler
            # still runs beside it, so one signal stops them all.
            for sig in (signal.SIGINT, signal.SIGTERM):
                try:
                    running_loop.add_signal_handler(sig, _stop)
                except NotImplementedError:
                    # Windows asyncio loops don't support add_signal_handler;
                    # the desktop shell force-kills the process tree there.
                    logger.debug(
                        "add_signal_handler unsupported on this event loop; "
                        "skipping handler for %s (Windows fallback: the desktop "
                        "shell force-kills the process tree).",
                        sig,
                    )
            for env, kind, watch in (
                (DESKTOP_SHELL_FD_ENV, "file descriptor", _stop_when_the_shell_is_gone),
                (
                    DESKTOP_SHELL_PID_ENV,
                    "process id",
                    _stop_when_the_shell_process_exits,
                ),
            ):
                value = os.environ.get(env)
                if not value:
                    continue
                try:
                    handle = int(value)
                except ValueError:
                    logger.warning(
                        "%s=%r is not a %s. The backend will not stop by itself "
                        "when the desktop shell goes.",
                        env,
                        value,
                        kind,
                    )
                    continue
                threading.Thread(
                    target=watch,
                    args=(handle, running_loop, _stop),
                    name="desktop-shell-watch",
                    daemon=True,
                ).start()

            async def _serve_one(server, label):
                # Wrap each listener so a failure is logged with *which* one it
                # was before it propagates (e.g. the loopback port taken between
                # the shell's pick and our bind). A bare ``asyncio.gather``
                # surfaces the first exception with no indication of which
                # listener raised it.
                try:
                    if external_socket is not None and server is servers[1]:
                        await server.serve(sockets=[external_socket])
                    else:
                        await server.serve()
                except Exception as exc:
                    logger.error("Desktop %s failed: %s", label, exc, exc_info=True)
                    # Stop the sibling listener so we don't leave a half-running
                    # backend, then re-raise so the process exits non-zero.
                    for other in servers:
                        other.should_exit = True
                    raise

            await asyncio.gather(
                *(_serve_one(server, label) for server, label in zip(servers, labels))
            )

        try:
            asyncio.run(_serve())
        finally:
            if getattr(self, "vault", None) is not None:
                self.vault.close()
