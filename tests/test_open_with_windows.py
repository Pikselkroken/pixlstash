"""Open with on Windows, against the real shell (#3316).

A user reported that every app listed under *Open with* does nothing on
Windows; only *Other app…* (the shell's own dialog) works. The listing and the
launch go through a PowerShell helper over ``SHAssocEnumHandlers`` /
``IAssocHandler.Invoke`` (``pixlstash/utils/open_with.py``), so nothing short of
a Windows shell can say whether it works. These tests register a handler of
their own for an extension nobody else owns, under ``HKCU`` so no elevation is
needed, and check that choosing it from the list really starts it on the file.
The handler is this Python running a script that writes down the path it was
given.
"""

import ctypes
import os
import subprocess
import sys
import time

import pytest

from pixlstash.utils import open_with

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("win"), reason="drives the Windows shell"
)

if sys.platform.startswith("win"):
    import winreg

EXT = ".pixlowtest"
PROG_ID = "PixlStash.OpenWithTest"
_CLASSES = r"Software\Classes"
_LAUNCH_WAIT_S = 30
# The app gives the PowerShell helper 20 s (``open_with._LIST_TIMEOUT_S``). It
# normally answers in about a second, but its first ``Add-Type`` compile on a
# busy CI runner has taken longer, and the listing then came back empty. These
# tests check that the shell starts the handler, not how fast it compiles.
_HELPER_TIMEOUT_S = 120

_HANDLER_SCRIPT = """import sys
with open(sys.argv[1], "w", encoding="utf-8") as fh:
    fh.write(sys.argv[2])
"""


def _set(path: str, value: str, name: str = "") -> None:
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, path) as key:
        winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)


def _delete_tree(path: str) -> None:
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, path, 0, winreg.KEY_ALL_ACCESS
        ) as key:
            while True:
                try:
                    child = winreg.EnumKey(key, 0)
                except OSError:
                    break
                _delete_tree(rf"{path}\{child}")
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, path)
    except FileNotFoundError:
        return


def _assoc_changed() -> None:
    # SHCNE_ASSOCCHANGED, SHCNF_IDLIST: drop the shell's association cache.
    ctypes.windll.shell32.SHChangeNotify(0x08000000, 0, None, None)


@pytest.fixture
def registered_handler(tmp_path, monkeypatch):
    """A handler for EXT that records the file it is opened on in ``marker``."""
    monkeypatch.setattr(open_with, "_LIST_TIMEOUT_S", _HELPER_TIMEOUT_S)
    script = tmp_path / "handler.py"
    script.write_text(_HANDLER_SCRIPT, encoding="utf-8")
    marker = tmp_path / "opened.txt"
    command = f'"{sys.executable}" "{script}" "{marker}" "%1"'
    _set(rf"{_CLASSES}\{EXT}", PROG_ID)
    _set(rf"{_CLASSES}\{EXT}\OpenWithProgids", "", PROG_ID)
    _set(rf"{_CLASSES}\{PROG_ID}", "PixlStash Open with test")
    _set(rf"{_CLASSES}\{PROG_ID}\shell\open\command", command)
    _assoc_changed()
    open_with._cache.clear()
    try:
        yield marker
    finally:
        _delete_tree(rf"{_CLASSES}\{EXT}")
        _delete_tree(rf"{_CLASSES}\{PROG_ID}")
        _assoc_changed()
        open_with._cache.clear()


def _picture(tmp_path) -> str:
    folder = tmp_path / "edit copies, with a space"
    folder.mkdir()
    picture = folder / f"sunset{EXT}"
    picture.write_bytes(b"not really a picture")
    return str(picture)


def _wait_for(marker) -> str | None:
    deadline = time.monotonic() + _LAUNCH_WAIT_S
    while time.monotonic() < deadline:
        if marker.exists() and marker.stat().st_size:
            return marker.read_text(encoding="utf-8")
        time.sleep(0.25)
    return None


def _our_app(picture: str):
    apps = open_with.list_apps(picture)
    assert apps, f"the helper listed nothing for {EXT}"
    # The only handler for an extension this test invented.
    assert len(apps) == 1, f"expected only the test handler, got {apps}"
    return apps[0]


def test_the_helper_opens_a_listed_handler_when_waited_for(
    registered_handler, tmp_path
):
    """The COM half on its own: the helper's ``open`` mode, run to completion.

    Its exit status is the HRESULT of ``IAssocHandler.Invoke``. ``launch``
    never reads it, which is why a failure here was invisible in the app.
    """
    picture = _picture(tmp_path)
    app = _our_app(picture)
    completed = subprocess.run(
        open_with._powershell_argv(),
        capture_output=True,
        text=True,
        timeout=_HELPER_TIMEOUT_S,
        env={
            **os.environ,
            "PIXL_HELPER_SOURCE": open_with._WINDOWS_HELPER_SOURCE,
            "PIXL_MODE": "open",
            "PIXL_FILE": picture,
            "PIXL_HANDLER": app.id,
        },
        check=False,
    )
    assert completed.returncode == 0, (
        f"open mode exited {completed.returncode:#x} for handler {app.id!r}: "
        f"{completed.stderr.strip()[:2000]}"
    )
    assert _wait_for(registered_handler) == picture


def test_launch_starts_the_listed_handler_on_the_file(registered_handler, tmp_path):
    """What the app does on a click: ``launch``, detached, fire and forget."""
    picture = _picture(tmp_path)
    app = _our_app(picture)
    open_with.launch(app, picture)
    assert _wait_for(registered_handler) == picture, (
        f"{app.name} ({app.id!r}) was never started on {picture}"
    )
