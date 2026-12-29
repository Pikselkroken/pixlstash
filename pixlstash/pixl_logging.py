import logging as logging_
import os
import re
import sys
import threading
from collections.abc import Mapping
from contextlib import contextmanager
from logging.handlers import RotatingFileHandler
from urllib.parse import unquote_plus

from uvicorn.logging import ColourizedFormatter as ColourisedFormatter

LOG_FORMAT = "%(asctime)s %(levelprefix)s %(name)s: %(message)s"
LOG_LEVEL = logging_.INFO
# The log file rolls over at this size, keeping this many older files beside it
# (server.log.1 the newest), so it takes at most (1 + count) times the size.
LOG_FILE_MAX_BYTES = 10 * 1024 * 1024
LOG_FILE_BACKUP_COUNT = 3

_UVICORN_NOISE_PREFIXES = (
    "Started server process",
    "Waiting for application startup",
    "Application startup complete",
    "connection open",
    "connection closed",
)


class _SuppressFilter(logging_.Filter):
    """Drop log records whose message starts with any suppressed prefix."""

    def filter(self, record: logging_.LogRecord) -> bool:
        msg = record.getMessage()
        return not any(msg.startswith(p) for p in _UVICORN_NOISE_PREFIXES)


# /share/<token>.<ext> carries the raw token as the file name. Tokens are
# secrets.token_urlsafe(32), 43 URL-safe characters; matching only that shape
# keeps a folder named share in a file path, such as ~/.local/share.
_SHARE_PATH = re.compile(r"(/share/)[A-Za-z0-9_-]{43}")
_QUERY_PAIR = re.compile(r"([?&])([^=&#\s\"]+)=([^&#\s\"]*)")


def _redact_query_token(match: re.Match) -> str:
    # Starlette decodes the key, so ?%74oken= authenticates exactly like ?token=.
    if unquote_plus(match[2]).lower() != "token":
        return match[0]
    return f"{match[1]}{match[2]}=<redacted>"


def redact_queries(text: str) -> str:
    """*text* without the value of any query parameter."""
    return _QUERY_PAIR.sub(r"\1\2=<redacted>", text)


def _redact(text: str) -> str:
    return _QUERY_PAIR.sub(_redact_query_token, _SHARE_PATH.sub(r"\1<redacted>", text))


def _redact_value(value):
    """*value*, or its text with tokens blanked if its str or repr carries one.

    The handler's report writes the arguments' repr, which can differ from
    their str. A str is checked as it is, because each handler runs the
    filter and its repr's closing quote would be taken into a token already
    blanked, changing the value again.
    """
    if isinstance(value, str):
        forms = (value,)
    else:
        try:
            forms = (str(value), repr(value))
        except Exception:
            # A value that cannot be printed may be why its record did not
            # format; the handler meets that error again and reports it.
            forms = ()
    for text in forms:
        redacted = _redact(text)
        if redacted != text:
            return redacted
    return value


class RedactTokenFilter(logging_.Filter):
    """Blank share tokens in log lines and tracebacks.

    Share tokens travel in the URL (``?token=``, because image URLs and
    WebSockets cannot set a header, and ``/share/<token>.<ext>`` links), and
    uvicorn's access and WebSocket lines print the full path with its query
    string, so without this every share token lands in the log. Any other
    line, and a logged exception's text, can quote a URL too, so the root
    handlers carry this filter as well, and tracebacks are redacted.
    """

    def filter(self, record: logging_.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:
            # Arguments that do not fit the format: the handler's emit meets
            # the same error and reports it, as it does without this filter.
            # Raising here would hand it to the code that logged instead. The
            # report quotes record.msg and record.args, so their tokens are
            # blanked; values without one are kept, so the error stays the same.
            record.msg = _redact_value(record.msg)
            if isinstance(record.args, Mapping):
                record.args = {
                    key: _redact_value(value) for key, value in record.args.items()
                }
            else:
                record.args = tuple(_redact_value(arg) for arg in record.args)
        else:
            redacted = _redact(msg)
            if record.name.startswith("urllib3"):
                # It quotes the address it was given, and one a storage host
                # signed opens the file under any parameter's name.
                redacted = redact_queries(redacted)
            if redacted != msg:
                record.msg = redacted
                record.args = ()
        if record.exc_info:
            # Formatter.format writes a non-empty exc_text as it is instead of
            # formatting exc_info, so every handler writes this redacted copy.
            record.exc_text = _redact(
                logging_.Formatter().formatException(record.exc_info)
            )
        return True


class PixlStashColourisedHandler(logging_.StreamHandler):
    def __init__(self, stream=None):
        super().__init__(stream)
        formatter = ColourisedFormatter(fmt=LOG_FORMAT, use_colors=True)
        self.setFormatter(formatter)


def _log_thread_exception(args: threading.ExceptHookArgs) -> None:
    """Log an exception that escaped a thread, naming the thread.

    The default hook prints to stderr only, which never reaches ``server.log``.
    The root logger's console handler still writes this record to the console,
    so the default hook is not called as well.
    """
    if issubclass(args.exc_type, SystemExit):
        return  # the default hook ignores it too
    thread_name = args.thread.name if args.thread is not None else "<unknown>"
    logging_.getLogger(__name__).error(
        "Unhandled exception in thread %s",
        thread_name,
        exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
    )


def setup_logging(log_file=None, log_level=LOG_LEVEL):
    """Configure root logging handlers and level.

    Logs always go to the console with Uvicorn's colourised formatter: Docker's
    ``docker logs`` and the desktop app's server log (and its crash tail) read
    the process's stdout. If *log_file* is provided, the same records are also
    written there with a plain formatter.
    *log_level* accepts either an int or name understood by logging_._checkLevel.
    """
    root = logging_.getLogger()
    handlers = [PixlStashColourisedHandler(sys.stdout)]
    file_error = None
    if log_file:
        try:
            log_dir = os.path.dirname(log_file)
            if log_dir:
                os.makedirs(log_dir, exist_ok=True)
            # Force UTF-8: on Windows FileHandler would otherwise open with the
            # legacy ANSI codepage (cp1252) and raise UnicodeEncodeError on the
            # non-ASCII glyphs we log (arrows, box drawing, etc.).
            file_handler = RotatingFileHandler(
                log_file,
                maxBytes=LOG_FILE_MAX_BYTES,
                backupCount=LOG_FILE_BACKUP_COUNT,
                encoding="utf-8",
            )
        except OSError as exc:
            # An unwritable path, or one naming a directory, must not stop the
            # server: the console still has the log (#2932).
            file_error = exc
        else:
            file_handler.setFormatter(
                logging_.Formatter(
                    fmt="%(asctime)s %(levelname)s %(name)s: %(message)s"
                )
            )
            handlers.append(file_handler)
    # On the handlers rather than the root logger: a logger's filter does not
    # see the records its children propagate to it.
    redact = RedactTokenFilter()
    for handler in handlers:
        handler.addFilter(redact)
    root.handlers = handlers  # Replaces any default handlers
    root.setLevel(log_level)
    # Here rather than in Server.run: the vault's worker threads start in
    # Server.__init__, and a thread that dies during boot must reach the file.
    threading.excepthook = _log_thread_exception
    # Suppress noisy alembic plugin/migration INFO messages
    logging_.getLogger("alembic.runtime.plugins").setLevel(logging_.WARNING)
    logging_.getLogger("alembic.runtime.migration").setLevel(logging_.WARNING)
    # Suppress repetitive uvicorn lifecycle/connection messages
    logging_.getLogger("uvicorn.error").addFilter(_SuppressFilter())
    if file_error is not None:
        # ``handle`` rather than ``warning``: a configured level above WARNING
        # must not drop the one line saying why there is no log file.
        root.handle(
            root.makeRecord(
                root.name,
                logging_.WARNING,
                __file__,
                0,
                "Could not open the log file %s (%s); logging to the console "
                "only. Set log_file in the server config to a writable file to "
                "keep a log on disk.",
                (log_file, file_error),
                None,
            )
        )


class _HoldingHandler(logging_.Handler):
    """Collect records instead of emitting them, so a prompt owns the screen."""

    def __init__(self):
        super().__init__()
        self._records = []
        self._records_lock = threading.Lock()

    def emit(self, record: logging_.LogRecord) -> None:
        with self._records_lock:
            self._records.append(record)

    def take(self) -> list:
        with self._records_lock:
            held, self._records = self._records, []
        return held


@contextmanager
def hold_log_output():
    """Buffer log output while an interactive question is on screen.

    Start-up asks its questions after the server has been built and its
    background workers are already running, so the answer to "did anyone see
    the question?" used to be no: a first-run credentials prompt was written
    between two INFO lines, and a snapshot task logged its progress onto the
    same line as the prompt while it waited for an answer. Nothing is dropped -
    every held record is emitted, in order, once the question has been
    answered.

    Only the logging path is held. A bare ``print`` from another thread still
    reaches the terminal, so this narrows the window rather than sealing it.
    """
    root = logging_.getLogger()
    held = _HoldingHandler()
    previous = list(root.handlers)
    # Assigning a new list rather than mutating: a logging call on another
    # thread sees either the old handlers or the holder, never a half-empty
    # list it would silently drop a record into.
    root.handlers = [held]
    try:
        yield
    finally:
        root.handlers = previous
        for record in held.take():
            for handler in previous:
                if record.levelno >= handler.level:
                    handler.handle(record)


def setting_for_log(value) -> str:
    """A stored setting as a log line may hold it: a number, else its length.

    A workflow's parameter and a recipe's override can each be a prompt, so
    text stays out of the log. A number is written as it is, also one stored
    as text: it is what the line is read for, and it says nothing private.
    """
    if value is not None:
        try:
            float(value)
        except (TypeError, ValueError, OverflowError):
            return f"text of {len(str(value))} characters"
    return repr(value)


def get_logger(name=None):
    return logging_.getLogger(name)


# For Uvicorn log_config usage:
uvicorn_log_config = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {"redact_token": {"()": RedactTokenFilter}},
    "formatters": {
        "default": {
            "()": ColourisedFormatter,
            "fmt": LOG_FORMAT,
            "use_colors": True,
        },
    },
    "handlers": {
        "default": {
            "class": "logging.StreamHandler",
            "formatter": "default",
            "stream": "ext://sys.stdout",
        },
    },
    "loggers": {
        # No handler of its own: uvicorn.error's server messages and "Exception
        # in ASGI application" tracebacks reach the root handlers, the log
        # file's included. The access log keeps its console-only handler: a
        # line per request would fill the size-bounded log file.
        "uvicorn": {"level": "INFO", "propagate": True},
        # uvicorn.error carries the "WebSocket <path>" lines, query string included.
        "uvicorn.error": {
            "level": "INFO",
            "propagate": True,
            "filters": ["redact_token"],
        },
        "uvicorn.access": {
            "handlers": ["default"],
            "level": "INFO",
            "propagate": False,
            "filters": ["redact_token"],
        },
        "alembic.runtime.plugins": {"level": "WARNING", "propagate": True},
        "alembic.runtime.migration": {"level": "WARNING", "propagate": True},
    },
    # No "root" entry: dictConfig would replace the root handlers and level
    # that setup_logging installed, and the log file with them. It still
    # closes every existing handler; the console's stream stays open, and the
    # file, opened for append, reopens on its next record.
}
