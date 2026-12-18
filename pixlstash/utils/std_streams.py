"""UTF-8 standard streams for the console entry points."""

import logging
import sys

logger = logging.getLogger(__name__)


def force_utf8_streams() -> None:
    """Force UTF-8 on stdout/stderr so non-ASCII output never crashes a command.

    On Windows a stream that is redirected or piped defaults to the legacy ANSI
    codepage (typically ``cp1252``) rather than UTF-8. Any ``print`` of
    characters outside it - the box-drawing glyphs in the server's startup
    banner, or a library path such as ``ø 測試`` in ``pixlstash-cli libraries
    list > out.txt`` - then raises ``UnicodeEncodeError``. Reconfiguring the
    streams to UTF-8 (with ``backslashreplace`` as a never-crash safety net for
    any stream that still can't encode a glyph) removes that failure class.
    Python 3.15 makes UTF-8 the default for these streams (PEP 686).

    Best-effort: in frozen/packaged builds ``sys.stdout`` may be ``None`` or a
    stream without ``reconfigure``; any such case is logged and skipped rather
    than allowed to abort the command.
    """
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="backslashreplace")
        except Exception as exc:
            logger.warning(
                "Could not reconfigure sys.%s to UTF-8 (%s); non-ASCII output "
                "may be mangled on this platform.",
                name,
                exc,
            )
