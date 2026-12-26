"""Share tokens must not reach the server log through uvicorn's request lines."""

import logging
import logging.config
import secrets

import pytest

from pixlstash.pixl_logging import RedactTokenFilter, uvicorn_log_config


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


@pytest.fixture
def uvicorn_loggers():
    """Apply the real uvicorn log config and capture both request loggers."""
    logging.config.dictConfig(uvicorn_log_config)
    capture = _Capture()
    names = ("uvicorn.access", "uvicorn.error")
    for name in names:
        logging.getLogger(name).addHandler(capture)
    try:
        yield capture
    finally:
        for name in names:
            logging.getLogger(name).removeHandler(capture)


def test_access_line_token_is_redacted(uvicorn_loggers):
    # uvicorn.access logs: client, method, path-with-query, http version, status.
    logging.getLogger("uvicorn.access").info(
        '%s - "%s %s HTTP/%s" %d',
        "127.0.0.1:5000",
        "GET",
        "/api/v1/pictures/7/thumbnail?token=test-secret-token&size=256",
        "1.1",
        200,
    )
    (line,) = uvicorn_loggers.lines
    assert "test-secret-token" not in line
    assert "?token=<redacted>&size=256" in line


def test_websocket_line_token_is_redacted(uvicorn_loggers):
    # The WebSocket accept line goes to uvicorn.error, not uvicorn.access.
    logging.getLogger("uvicorn.error").info(
        '%s - "WebSocket %s" [accepted]',
        "127.0.0.1:5000",
        "/ws/updates?client=a&token=test-secret-token",
    )
    (line,) = uvicorn_loggers.lines
    assert "test-secret-token" not in line
    assert "&token=<redacted>" in line


def test_share_link_and_encoded_key_are_redacted(uvicorn_loggers):
    access = logging.getLogger("uvicorn.access")
    # /share/<token>.<ext>: the file name is the token, minted as auth mints it.
    share_token = secrets.token_urlsafe(32)
    access.info('%s - "GET %s HTTP/1.1" 200', "c", f"/share/{share_token}.jpg")
    # Starlette decodes the key, so %74oken authenticates like token.
    access.info(
        '%s - "GET %s HTTP/1.1" 200', "c", "/pictures?%74oken=test-secret-token"
    )
    share_line, encoded_line = uvicorn_loggers.lines
    assert share_token not in share_line
    assert "test-secret-token" not in encoded_line
    assert "/share/<redacted>.jpg" in share_line
    assert "?%74oken=<redacted>" in encoded_line


def test_lines_without_a_token_are_untouched():
    record = logging.LogRecord(
        "uvicorn.access", logging.INFO, __file__, 1, "%s", ("/x?share_token=ok",), None
    )
    assert RedactTokenFilter().filter(record)
    assert record.getMessage() == "/x?share_token=ok"


def test_a_folder_named_share_in_a_file_path_is_kept():
    path = "/home/me/.local/share/pixlstash/venv/lib/site-packages/x.py"
    record = logging.LogRecord(
        "pixlstash.example", logging.ERROR, __file__, 1, 'File "%s"', (path,), None
    )
    assert RedactTokenFilter().filter(record)
    assert record.getMessage() == f'File "{path}"'


def test_a_signed_address_urllib3_quotes_loses_its_query():
    """Under any parameter's name; another logger's line keeps its other ones."""
    for name, kept in (("urllib3.connection", False), ("pixlstash.x", True)):
        record = logging.LogRecord(
            name,
            logging.WARNING,
            __file__,
            1,
            "Failed to parse headers (url=%s): %s",
            ("https://example.com/put?X-Any=test-signed&b=1", "x"),
            None,
        )
        assert RedactTokenFilter().filter(record)
        assert ("test-signed" in record.getMessage()) is kept
        assert "https://example.com/put?X-Any=" in record.getMessage()
