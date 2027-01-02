"""Sending to the system trash (`utils/trash.py`).

The Windows half runs the helper's real COM calls against `_FakeShell`, an
`IFileOperation` in ctypes that behaves as the shell does: it tells the sink
whether it will recycle the item, and deletes for good what it will not recycle
when the sink lets it. The last test asks the real shell, on Windows only.
"""

import ctypes
import os
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from pixlstash.utils import trash
from pixlstash.utils.trash import (
    TRASH_REFUSED,
    DeletedForGood,
    TrashPermissionError,
    send2trash,
)

_MIB = 1 << 20
_WILL_RECYCLE = 0x80
_USER_CANCELLED = 0x80270000 - (1 << 32)
_SHARING_VIOLATION = 0x80270027 - (1 << 32)


class _FakeShell:
    """`win32()` for one operation on a volume, and the bin it recycles into."""

    def __init__(self, bin_dir):
        self.bin_dir = bin_dir
        self.has_bin = True  # what the volume says before the operation
        self.recycles = True  # the flag PreDeleteItem carries
        self.deletes_anyway = False  # whatever it said, or the sink answered
        self.failure = 0
        self.performed = 0
        self._item = ctypes.create_unicode_buffer(32768)
        self._keep = []
        self._operation = self._com_object(
            {
                2: ((), lambda _this: 0),
                5: ((ctypes.c_uint32,), lambda _this, _flags: 0),
                18: ((ctypes.c_void_p, ctypes.c_void_p), self._delete_item),
                21: ((), self._perform),
                22: ((ctypes.c_void_p,), lambda _this, _aborted: 0),
            }
        )
        self._shell_item = self._com_object({2: ((), lambda _this: 0)})

    def _com_object(self, methods):
        vtable = (ctypes.c_void_p * (max(methods) + 1))()
        for slot, (argtypes, method) in methods.items():
            thunk = trash._FUNCTYPE(ctypes.c_int32, ctypes.c_void_p, *argtypes)(method)
            vtable[slot] = ctypes.cast(thunk, ctypes.c_void_p).value
            self._keep.append(thunk)
        com_object = ctypes.c_void_p(ctypes.addressof(vtable))
        self._keep.append((vtable, com_object))
        return ctypes.addressof(com_object)

    def _delete_item(self, _this, _item, sink):
        self._sink = ctypes.c_void_p(sink)
        return 0

    def _perform(self, _this):
        self.performed += 1
        path = Path(self._item.value.replace("\\", "/"))
        flags = ctypes.c_uint32(_WILL_RECYCLE if self.recycles else 0)
        item = ctypes.c_void_p(self._shell_item)

        def post(result, in_bin):
            trash._call(
                self._sink,
                12,
                flags,
                item,
                ctypes.c_int32(result),
                ctypes.c_void_p(self._shell_item if in_bin else None),
            )

        vetoed = trash._call(self._sink, 11, flags, item) < 0
        if vetoed and not self.deletes_anyway:
            post(_USER_CANCELLED, False)
            return _USER_CANCELLED
        if self.failure:
            post(self.failure, False)
            return self.failure
        recycled = self.recycles and not self.deletes_anyway
        if recycled:
            shutil.move(path, self.bin_dir / path.name)
        elif path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()
        post(0, recycled)
        return 0

    def win32(self):
        def create(_class, _outer, _context, _iid, out):
            out._obj.value = self._operation

        def parse(path, _bind, _iid, out):
            self._item.value = path
            out._obj.value = self._shell_item

        def volume_root(_path, root, _size):
            root.value = "C:\\"
            return True

        def volume_name(_root, name, _size):
            name.value = "\\\\?\\Volume{0}\\"
            return self.has_bin

        return SimpleNamespace(
            CoInitializeEx=lambda _reserved, _model: 0,
            CoUninitialize=lambda: None,
            CoCreateInstance=create,
            SHCreateItemFromParsingName=parse,
            GetVolumePathNameW=volume_root,
            GetVolumeNameForVolumeMountPointW=volume_name,
        )


@pytest.fixture
def shell(monkeypatch, tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    shell = _FakeShell(bin_dir)
    monkeypatch.setattr(trash.sys, "platform", "win32")
    monkeypatch.setattr(trash, "win32", shell.win32)
    monkeypatch.setattr(trash, "_configured_capacity", lambda _guid: _MIB)
    monkeypatch.setattr(trash, "_first_capacity", {})
    return shell


@pytest.fixture(params=["file", "folder"])
def item(request, tmp_path):
    """A model file, or a folder holding one."""
    path = tmp_path / "Clementine"
    weights = path if request.param == "file" else path / "deep" / "model.safetensors"
    weights.parent.mkdir(exist_ok=True, parents=True)
    weights.write_bytes(b"weights")
    return path


def test_windows_recycles_what_the_bin_takes(shell, item):
    send2trash(str(item))
    assert not item.exists()
    assert (shell.bin_dir / item.name).exists()


def test_windows_never_deletes_what_the_bin_does_not_take(shell, item):
    """A network drive, a USB stick, a folder over the bin's size."""
    shell.has_bin = shell.recycles = False
    with pytest.raises(TrashPermissionError) as refused:
        send2trash(str(item))
    assert item.exists()
    assert refused.value.strerror == TRASH_REFUSED
    assert refused.value.filename == str(item)


def test_a_file_over_the_bins_size_is_never_given_to_windows(shell, tmp_path):
    """Windows says it will recycle such a file, then deletes it."""
    shell.deletes_anyway = True
    big = tmp_path / "big.safetensors"
    big.write_bytes(b"\0" * (_MIB + 1))
    with pytest.raises(TrashPermissionError):
        send2trash(str(big))
    assert big.exists() and not shell.performed

    # Exactly the bin's size is still recycled.
    shell.deletes_anyway = False
    os.truncate(big, _MIB)
    send2trash(str(big))
    assert (shell.bin_dir / big.name).exists()


def test_a_file_whose_bin_size_is_unknown_is_never_given_to_windows(shell, item):
    """A volume without a name can have a bin, but its size cannot be read."""
    shell.has_bin = False
    if item.is_file():
        with pytest.raises(TrashPermissionError):
            send2trash(str(item))
        assert item.exists() and not shell.performed
    else:
        # Windows compares a folder with the bin itself.
        send2trash(str(item))
        assert (shell.bin_dir / item.name).exists()


def test_a_bin_made_bigger_does_not_count_until_a_restart(shell, tmp_path, monkeypatch):
    """The shell keeps the size it read first, for as long as the process runs."""
    small, big = tmp_path / "small", tmp_path / "big"
    small.write_bytes(b"x")
    big.write_bytes(b"\0" * (_MIB + 1))
    send2trash(str(small))
    monkeypatch.setattr(trash, "_configured_capacity", lambda _guid: 8 * _MIB)
    with pytest.raises(TrashPermissionError):
        send2trash(str(big))
    assert big.exists() and shell.performed == 1


@pytest.mark.parametrize("recycles", [True, False], ids=["promised", "vetoed"])
def test_a_delete_windows_made_anyway_says_the_item_is_gone(shell, item, recycles):
    """Not the refusal, whose answer says the item is still there."""
    shell.deletes_anyway = True
    shell.recycles = recycles
    with pytest.raises(DeletedForGood):
        send2trash(str(item))
    assert not item.exists()


def test_a_file_in_use_is_an_error_that_says_so(shell, item, monkeypatch):
    monkeypatch.setattr(
        ctypes, "FormatError", {32: "in use by another process"}.get, raising=False
    )
    shell.failure = _SHARING_VIOLATION
    with pytest.raises(OSError, match="in use by another process") as failed:
        send2trash(str(item))
    assert item.exists()
    assert not isinstance(failed.value, TrashPermissionError)


@pytest.mark.parametrize(
    ("total", "mebibytes"), [(160939618304, 9722), (274284392448, 15126)]
)
def test_the_bins_default_size_is_the_one_windows_gives(total, mebibytes):
    """Both sizes were read from the registry of a Windows machine."""
    assert trash._default_capacity(total) == mebibytes * _MIB


def test_other_platforms_hand_the_path_to_the_package(monkeypatch, tmp_path):
    handed = []
    monkeypatch.setattr(trash.sys, "platform", "linux")
    monkeypatch.setattr(trash.send2trash_package, "send2trash", handed.append)
    send2trash(tmp_path)
    assert handed == [tmp_path]


@pytest.mark.skipif(sys.platform != "win32", reason="asks the Windows shell")
def test_the_real_shell_keeps_what_it_would_delete(item):
    """The same item over a network path, which has no bin, then as a local one."""
    drive, rest = os.path.splitdrive(str(item))
    remote = rf"\\localhost\{drive[0]}$" + rest
    if not os.path.lexists(remote):
        pytest.skip("this account cannot use the drive's administrative share")
    with pytest.raises(TrashPermissionError):
        send2trash(remote)
    assert item.exists()
    send2trash(str(item))
    assert not item.exists()
