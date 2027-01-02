"""A configured log file and the console both receive the log.

Every install's server-config carries ``log_file``, and the console must keep
the log as well: ``docker logs`` and the desktop app's server log read stdout.
"""

import logging
import os
import subprocess
import sys
import textwrap
import threading

import pytest
import uvicorn

from pixlstash import app
from pixlstash.pixl_logging import uvicorn_log_config


async def _no_app(scope, receive, send):
    """Stand-in ASGI app: building a uvicorn.Config never calls it."""


@pytest.fixture
def root_logging():
    """Restore the root logger, the loggers uvicorn's config replaces, and the
    process-wide thread hook ``setup_logging`` installs."""
    saved_thread_hook = threading.excepthook
    saved = [
        (logger, list(logger.handlers), logger.level, logger.propagate)
        for logger in [logging.getLogger()]
        + [logging.getLogger(name) for name in uvicorn_log_config["loggers"]]
    ]
    root = logging.getLogger()
    try:
        yield root
    finally:
        for logger, handlers, level, propagate in saved:
            for handler in logger.handlers:
                if handler not in handlers:
                    handler.close()
            logger.handlers = handlers
            logger.setLevel(level)
            logger.propagate = propagate
        threading.excepthook = saved_thread_hook


@pytest.mark.parametrize("level", ["info", "debug"])
def test_the_log_file_and_the_console_both_get_the_log(
    tmp_path, root_logging, capsys, level
):
    log_file = tmp_path / "logs" / "server.log"
    app._configure_logging({"log_level": level, "log_file": str(log_file)})
    logging.getLogger("pixlstash.example").warning("example-line-%s", level)
    for handler in root_logging.handlers:
        handler.flush()

    assert f"example-line-{level}" in log_file.read_text(encoding="utf-8")
    console = capsys.readouterr()
    assert f"example-line-{level}" in console.out + console.err, (
        "the console lost the log"
    )


@pytest.mark.parametrize("level", ["info", "debug"])
def test_the_log_file_and_level_hold_once_the_server_starts(
    tmp_path, root_logging, capsys, level
):
    """Building a listener applies ``uvicorn_log_config``, as ``Server.run``
    does, and the log file and the configured level must outlast it."""
    log_file = tmp_path / "server.log"
    app._configure_logging({"log_level": level, "log_file": str(log_file)})
    uvicorn.Config(_no_app, log_config=uvicorn_log_config)
    logging.getLogger("pixlstash.example").log(
        getattr(logging, level.upper()), "after-start-%s", level
    )

    assert f"after-start-{level}" in log_file.read_text(encoding="utf-8")
    console = capsys.readouterr()
    assert f"after-start-{level}" in console.out + console.err, (
        "the console lost the log"
    )


def test_the_log_file_rolls_over_and_keeps_a_bounded_number(
    tmp_path, root_logging, monkeypatch
):
    monkeypatch.setattr("pixlstash.pixl_logging.LOG_FILE_MAX_BYTES", 1024)
    monkeypatch.setattr("pixlstash.pixl_logging.LOG_FILE_BACKUP_COUNT", 2)
    log_file = tmp_path / "server.log"
    app._configure_logging({"log_level": "info", "log_file": str(log_file)})
    for n in range(100):
        logging.getLogger("pixlstash.example").info("rotation-line-%03d", n)

    assert sorted(path.name for path in tmp_path.iterdir()) == [
        "server.log",
        "server.log.1",
        "server.log.2",
    ]
    assert "rotation-line-099" in log_file.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "where, level",
    [("a-directory", "info"), ("under-a-file", "info"), ("a-directory", "error")],
)
def test_a_log_file_that_cannot_open_leaves_the_console_and_a_warning(
    tmp_path, root_logging, capsys, where, level
):
    """A log path naming a directory, or one whose folder cannot be made, must
    not stop start-up: the console keeps the log and says why the file did not."""
    if where == "a-directory":
        log_file = tmp_path / "server.log"
        log_file.mkdir()
    else:
        (tmp_path / "not-a-folder").write_text("")
        log_file = tmp_path / "not-a-folder" / "server.log"

    app._configure_logging({"log_level": level, "log_file": str(log_file)})
    logging.getLogger("pixlstash.example").error("console-only-line")

    console = capsys.readouterr()
    assert "console-only-line" in console.out + console.err
    assert f"Could not open the log file {log_file}" in console.out + console.err
    assert not any(
        isinstance(handler, logging.FileHandler) for handler in root_logging.handlers
    )


def test_an_exception_escaping_a_thread_reaches_the_log_file(tmp_path, root_logging):
    """A worker thread can die during boot, before ``Server.run``, so the hook
    that logs it is installed with the log file itself."""
    log_file = tmp_path / "server.log"
    app._configure_logging({"log_level": "info", "log_file": str(log_file)})

    def crash():
        raise RuntimeError("test-thread-failure")

    worker = threading.Thread(target=crash, name="test-crashing-worker")
    worker.start()
    worker.join()
    for handler in root_logging.handlers:
        handler.flush()

    logged = log_file.read_text(encoding="utf-8")
    assert "Unhandled exception in thread test-crashing-worker" in logged
    assert "RuntimeError: test-thread-failure" in logged


def test_faulthandler_is_armed_before_the_server_is_built(tmp_path):
    """A fault inside torch, ONNX Runtime or OpenCV ends the process without a
    Python exception, so only faulthandler can print where each thread was.
    It must be armed before the server is built, which starts the workers.

    Runs ``app.main`` in its own interpreter: arming faulthandler in this one
    would point pytest's fatal-signal handler at the capture file."""
    script = textwrap.dedent(
        """
        import faulthandler
        import sys

        from pixlstash import app

        class StopAtServer(app.Server):
            def __init__(self, *args, **kwargs):
                print(f"faulthandler-armed={faulthandler.is_enabled()}")
                raise SystemExit(0)

        app.Server = StopAtServer
        app._prepare_startup_permissions = lambda *args: None
        sys.argv = ["pixlstash", "--server-config", sys.argv[1]]
        app.main()
        """
    )
    # Either variable arms faulthandler at interpreter start-up on its own.
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in ("PYTHONFAULTHANDLER", "PYTHONDEVMODE")
    }
    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path / "server-config.json")],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "faulthandler-armed=True" in result.stdout


def test_uvicorns_errors_reach_the_log_file_and_its_access_log_does_not(
    tmp_path, root_logging, capsys
):
    """An "Exception in ASGI application" traceback is logged on uvicorn.error
    and must reach the log file, still redacted; the access log stays on the
    console, as a line per request would fill the size-bounded file."""
    log_file = tmp_path / "server.log"
    app._configure_logging({"log_level": "info", "log_file": str(log_file)})
    uvicorn.Config(_no_app, log_config=uvicorn_log_config)
    uvicorn_error = logging.getLogger("uvicorn.error")
    uvicorn_error.error("Exception in ASGI application")
    uvicorn_error.info(
        '%s - "WebSocket %s" [accepted]', "client", "/ws?token=test-secret-token"
    )
    logging.getLogger("uvicorn.access").info(
        '%s - "%s %s HTTP/%s" %d', "client", "GET", "/api/v1/pictures", "1.1", 200
    )
    for handler in root_logging.handlers:
        handler.flush()

    written = log_file.read_text(encoding="utf-8")
    assert "Exception in ASGI application" in written
    assert "token=<redacted>" in written
    assert "test-secret-token" not in written
    assert "/api/v1/pictures" not in written
    console = capsys.readouterr()
    shown = console.out + console.err
    assert shown.count("Exception in ASGI application") == 1
    assert "/api/v1/pictures" in shown


def test_a_token_in_a_logged_traceback_is_redacted(tmp_path, root_logging, capsys):
    """The traceback under "Exception in ASGI application" goes through the
    same token redaction as the message, in the file and on the console; the
    rest of the traceback is kept."""
    log_file = tmp_path / "server.log"
    app._configure_logging({"log_level": "info", "log_file": str(log_file)})
    uvicorn.Config(_no_app, log_config=uvicorn_log_config)
    try:
        raise RuntimeError("GET /x?share_token=ok&token=test-secret-token failed")
    except RuntimeError:
        logging.getLogger("uvicorn.error").exception("Exception in ASGI application")
    for handler in root_logging.handlers:
        handler.flush()

    console = capsys.readouterr()
    for text in (log_file.read_text(encoding="utf-8"), console.out + console.err):
        assert "test-secret-token" not in text
        assert "Traceback (most recent call last):" in text
        assert "RuntimeError: GET /x?share_token=ok&token=<redacted> failed" in text


def test_a_token_in_an_app_log_line_is_redacted(tmp_path, root_logging, capsys):
    """The app's own records and their tracebacks go through the same token
    redaction as uvicorn's, in the file and on the console; a line without a
    token is kept as it is."""
    log_file = tmp_path / "server.log"
    app._configure_logging({"log_level": "info", "log_file": str(log_file)})
    log = logging.getLogger("pixlstash.example")
    log.info("Fetched %s", "/api/v1/pictures?token=test-secret-token")
    try:
        raise RuntimeError("GET /x?token=test-secret-token failed")
    except RuntimeError:
        log.exception("Request failed")
    log.info("Fetched %s", "/api/v1/pictures?share_token=ok")
    for handler in root_logging.handlers:
        handler.flush()

    console = capsys.readouterr()
    for text in (log_file.read_text(encoding="utf-8"), console.out + console.err):
        assert "test-secret-token" not in text
        assert "Fetched /api/v1/pictures?token=<redacted>" in text
        assert "RuntimeError: GET /x?token=<redacted> failed" in text
        assert "Fetched /api/v1/pictures?share_token=ok" in text


def test_a_log_call_whose_arguments_do_not_fit_is_reported_not_raised(
    tmp_path, root_logging, capsys
):
    """The report on stderr quotes the record's message and arguments, so a
    token in either is blanked there too."""
    app._configure_logging(
        {"log_level": "info", "log_file": str(tmp_path / "server.log")}
    )
    log = logging.getLogger("pixlstash.example")
    # Not written into the logging calls: the report's call stack prints their
    # source lines.
    url = "/api/v1/pictures?token=test-secret-token"
    log.info("%s and %s", url)
    log.info("%(url)s and %(other)s", {"url": url})
    log.info(url + " %s and %s", "one")

    class Picture:
        """Prints without the URL; its repr, which the report writes, has it."""

        def __str__(self):
            return "picture"

        def __repr__(self):
            return f"<picture {url}>"

    log.info("%s and %s", Picture())

    err = capsys.readouterr().err
    assert "--- Logging error ---" in err
    assert "test-secret-token" not in err
    # Both handlers run the filter and write a report; each quotes the value
    # the first one blanked.
    assert err.count("Arguments: ('<picture /api/v1/pictures?token=<redacted>") == 2
