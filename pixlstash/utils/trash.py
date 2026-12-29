"""Send a file or folder to the system trash, or leave it where it is.

Every delete PixlStash calls "Move to Trash" goes through :func:`send2trash`.
Off Windows that is the ``send2trash`` package as it is. On Windows the package
deletes for good whatever the Recycle Bin cannot take (a network drive, many USB
sticks, an item over the bin's size) and reports success, so there PixlStash
asks the shell itself, through ``IFileOperation``: the shell says for each item
whether it will be recycled, and an item it would delete is refused instead.

The other direction is ``pixlstash/utils/trash_restore.py``.
"""

import ctypes
import functools
import os
import shutil
import stat
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor

import send2trash as send2trash_package
from send2trash import TrashPermissionError

from pixlstash.pixl_logging import get_logger
from pixlstash.utils.path_utils import strip_windows_namespace
from pixlstash.utils.system_utils import TRASH_NAME
from pixlstash.utils.win32_api import win32

if sys.platform == "win32":
    import winreg

logger = get_logger(__name__)

# Why a `TrashPermissionError` was raised, for the answer the user reads.
TRASH_REFUSED = f"This drive has no {TRASH_NAME} PixlStash can use" + (
    ", or the item is too big for it" if sys.platform == "win32" else ""
)


def trash_refused_detail(outcome: str) -> dict:
    """The body of a 409 for a refused trash: ``TRASH_REFUSED``, then *outcome*.

    The app reads ``code`` and offers to delete the item for good instead.
    """
    return {"code": "trash_unavailable", "message": f"{TRASH_REFUSED}, {outcome}"}


_CLSID_FILE_OPERATION = uuid.UUID("3ad05575-8857-4850-9277-11b85bdb8e09").bytes_le
_IID_FILE_OPERATION = uuid.UUID("947aab5f-0a5c-4c13-b4d6-4bf7836fc9f8").bytes_le
_IID_SHELL_ITEM = uuid.UUID("43826d1e-e718-42ee-bc55-a1e261c37bfe").bytes_le
_IID_UNKNOWN = uuid.UUID("00000000-0000-0000-c000-000000000046").bytes_le
_IID_PROGRESS_SINK = uuid.UUID("04b0f1a7-9490-44bc-96e1-4296a31252e2").bytes_le

# Vtable slots.
_RELEASE = 2
_SET_OPERATION_FLAGS = 5
_DELETE_ITEM = 18
_PERFORM_OPERATIONS = 21
_GET_ANY_OPERATIONS_ABORTED = 22

_COINIT_APARTMENTTHREADED = 0x2
_CLSCTX_ALL = 0x17
# FOF_ALLOWUNDO | FOF_NO_UI | FOFX_RECYCLEONDELETE
_RECYCLE_WITHOUT_UI = 0x40 | 0x614 | 0x00080000
_TSF_DELETE_RECYCLE_IF_POSSIBLE = 0x80
_E_ABORT = 0x80004004
_E_NOINTERFACE = 0x80004002
_COPYENGINE_S_NOT_HANDLED = 0x00270003
# The copy engine's own codes, which Windows has no text for, by the system
# error that says the same: ERROR_ACCESS_DENIED and ERROR_SHARING_VIOLATION.
_COPYENGINE_AS_WIN32 = {0x80270021: 5, 0x80270022: 5, 0x80270027: 32, 0x80270028: 32}

_GIB = 1 << 30
_BIN_SETTINGS = r"Software\Microsoft\Windows\CurrentVersion\Explorer\BitBucket\Volume"

# WINFUNCTYPE exists on Windows alone; the tests run the same code elsewhere.
_FUNCTYPE = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)

# One thread for every recycle: `IFileOperation` needs a single-threaded
# apartment, which a request's thread may not be, and two recycles at once on a
# volume whose bin does not exist yet can fail each other.
_recycler = ThreadPoolExecutor(max_workers=1, thread_name_prefix="recycle-bin")

# The bin size first read for each volume. The shell reads it once per process.
_first_capacity: dict[str, int] = {}


class DeletedForGood(OSError):
    """Windows deleted the item instead of moving it to the Recycle Bin."""


def send2trash(path: str | os.PathLike) -> None:
    """Move *path* to the system trash; it is never deleted for good.

    Args:
        path: The file or folder.

    Raises:
        TrashPermissionError: There is no trash that can take the item, which
            is still where it was.
        DeletedForGood: Windows deleted the item anyway. It is gone, so the
            answer to the user must not say it was kept.
        OSError: The item could not be moved, a file in use for example.
    """
    if sys.platform == "win32":
        _recycler.submit(_recycle, os.fspath(path)).result()
    else:
        send2trash_package.send2trash(path)


class _DeletionSink:
    """What the shell did with the item of one operation, and our veto.

    An ``IFileOperationProgressSink`` in ctypes. The shell calls
    ``PreDeleteItem`` before each item with a flag for "this will be recycled",
    and ``PostDeleteItem`` after it with the item now in the bin, if there is
    one. There is one sink for the whole process, never freed, so its reference
    count does not matter.
    """

    def __init__(self):
        self.reset()
        void_p, u32, i32 = ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int32
        new_or_moved = (u32, void_p, void_p, void_p)
        after_new_or_moved = (*new_or_moved, i32, void_p)

        def ignore(*_args):
            return 0

        methods = (
            (self._query_interface, (void_p, void_p)),
            (lambda _this: 1, ()),  # AddRef
            (lambda _this: 1, ()),  # Release
            (ignore, ()),  # StartOperations
            (ignore, (i32,)),  # FinishOperations
            (ignore, (u32, void_p, void_p)),  # PreRenameItem
            (ignore, (u32, void_p, void_p, i32, void_p)),  # PostRenameItem
            (ignore, new_or_moved),  # PreMoveItem
            (ignore, after_new_or_moved),  # PostMoveItem
            (ignore, new_or_moved),  # PreCopyItem
            (ignore, after_new_or_moved),  # PostCopyItem
            (self._pre_delete, (u32, void_p)),
            (self._post_delete, (u32, void_p, i32, void_p)),
            (ignore, (u32, void_p, void_p)),  # PreNewItem
            (ignore, (u32, void_p, void_p, void_p, u32, i32, void_p)),  # PostNewItem
            (ignore, (u32, u32)),  # UpdateProgress
            (ignore, ()),  # ResetTimer
            (ignore, ()),  # PauseTimer
            (ignore, ()),  # ResumeTimer
        )
        self._thunks = [
            _FUNCTYPE(i32, void_p, *argtypes)(method) for method, argtypes in methods
        ]
        self._vtable = (void_p * len(methods))(
            *(ctypes.cast(thunk, void_p).value for thunk in self._thunks)
        )
        self._object = void_p(ctypes.addressof(self._vtable))

    @property
    def pointer(self) -> int:
        """The COM interface pointer."""
        return ctypes.addressof(self._object)

    def reset(self) -> None:
        """Forget the last operation."""
        self.refused = False
        self.recycled = False
        self.deleted = False
        self.error = 0

    def _query_interface(self, this, iid, out):
        known = ctypes.string_at(iid, 16) in (_IID_UNKNOWN, _IID_PROGRESS_SINK)
        ctypes.c_void_p.from_address(out).value = this if known else None
        return 0 if known else _E_NOINTERFACE

    def _pre_delete(self, _this, flags, _item):
        if flags & _TSF_DELETE_RECYCLE_IF_POSSIBLE:
            return 0
        self.refused = True
        return _E_ABORT

    def _post_delete(self, _this, _flags, _item, result, in_bin):
        if result < 0:
            self.error = result
        elif in_bin:
            self.recycled = True
        elif result != _COPYENGINE_S_NOT_HANDLED:
            self.deleted = True
        return 0


@functools.lru_cache(maxsize=1)
def _deletion_sink() -> _DeletionSink:
    return _DeletionSink()


def _recycle(path: str) -> None:
    """Put *path* in the Recycle Bin, or raise and leave it in place."""
    info = os.lstat(path)
    shell_path = strip_windows_namespace(os.path.abspath(path))
    # The shell flags a single file as recyclable whatever its size, and then
    # deletes it when the bin is smaller. A folder it judges by its contents.
    capacity = _bin_capacity(shell_path)
    if stat.S_ISREG(info.st_mode) and (capacity is None or info.st_size > capacity):
        logger.warning(
            "Kept %s: its %d bytes are not known to fit this volume's Recycle Bin "
            "(%s bytes). A bin made bigger counts after a restart.",
            path,
            info.st_size,
            "unknown" if capacity is None else capacity,
        )
        raise _refusal(path)

    sink = _deletion_sink()
    result, aborted = _delete_through_shell(shell_path, sink)
    if sink.deleted:
        logger.error(
            "Windows deleted %s for good instead of moving it to the Recycle Bin.",
            path,
        )
        raise DeletedForGood(None, "Windows deleted it for good instead", path)
    if sink.refused:
        logger.warning("Kept %s: Windows would have deleted it for good.", path)
        raise _refusal(path)
    if sink.error or result < 0 or aborted or not sink.recycled:
        raise _shell_error(path, sink.error or result)


def _refusal(path: str) -> TrashPermissionError:
    refusal = TrashPermissionError(path)
    refusal.strerror = TRASH_REFUSED
    return refusal


def _shell_error(path: str, result: int) -> OSError:
    """The error for a failed shell operation, as the system error it stands for."""
    code = result & 0xFFFFFFFF
    # An HRESULT of FACILITY_WIN32 holds the system error in its low half.
    system = (
        code & 0xFFFF if code >> 16 == 0x8007 else _COPYENGINE_AS_WIN32.get(code, 0)
    )
    if system:
        return OSError(None, ctypes.FormatError(system), path, system)
    return OSError(
        None, f"Windows could not move it to the Recycle Bin (0x{code:08X})", path
    )


def _delete_through_shell(path: str, sink: _DeletionSink) -> tuple[int, bool]:
    """Have the shell delete *path* under *sink*.

    Returns:
        ``PerformOperations``' result, and whether any part was aborted.
    """
    api = win32()
    sink.reset()
    operation, item = ctypes.c_void_p(), ctypes.c_void_p()
    api.CoInitializeEx(None, _COINIT_APARTMENTTHREADED)
    try:
        api.CoCreateInstance(
            _CLSID_FILE_OPERATION,
            None,
            _CLSCTX_ALL,
            _IID_FILE_OPERATION,
            ctypes.byref(operation),
        )
        api.SHCreateItemFromParsingName(path, None, _IID_SHELL_ITEM, ctypes.byref(item))
        for result in (
            _call(
                operation, _SET_OPERATION_FLAGS, ctypes.c_uint32(_RECYCLE_WITHOUT_UI)
            ),
            _call(operation, _DELETE_ITEM, item, ctypes.c_void_p(sink.pointer)),
        ):
            if result < 0:
                raise _shell_error(path, result)
        result = _call(operation, _PERFORM_OPERATIONS)
        aborted = ctypes.c_int(0)
        _call(
            operation,
            _GET_ANY_OPERATIONS_ABORTED,
            ctypes.c_void_p(ctypes.addressof(aborted)),
        )
        return result, bool(aborted.value)
    finally:
        for held in (item, operation):
            if held:
                _call(held, _RELEASE)
        api.CoUninitialize()


def _call(com_object: ctypes.c_void_p, slot: int, *args) -> int:
    """Call the method in *slot* of a COM object; the ``HRESULT`` it returned."""
    vtable = ctypes.cast(com_object, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))
    method = _FUNCTYPE(ctypes.c_int32, ctypes.c_void_p, *map(type, args))
    return method(vtable[0][slot])(com_object, *args)


def _bin_capacity(path: str) -> int | None:
    """The bytes the Recycle Bin of *path*'s volume holds; None when it has no name.

    Raises:
        OSError: Windows does not say which volume *path* is on.
    """
    api = win32()
    root = ctypes.create_unicode_buffer(len(path) + 2)
    if not api.GetVolumePathNameW(path, root, len(root)):
        raise OSError(None, "Windows cannot tell which drive it is on", path)
    # `\\?\Volume{GUID}\`: what a network drive does not have.
    volume = ctypes.create_unicode_buffer(64)
    if not api.GetVolumeNameForVolumeMountPointW(root.value, volume, len(volume)):
        return None
    guid = volume.value.removeprefix("\\\\?\\Volume").rstrip("\\")
    capacity = _configured_capacity(guid)
    if capacity is None:
        capacity = _default_capacity(shutil.disk_usage(root.value).total)
    return min(capacity, _first_capacity.setdefault(guid, capacity))


def _configured_capacity(guid: str) -> int | None:
    """The size set in the bin's properties, in bytes; None before the first use."""
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, rf"{_BIN_SETTINGS}\{guid}"
        ) as key:
            mebibytes, _kind = winreg.QueryValueEx(key, "MaxCapacity")
    except FileNotFoundError:
        return None
    return mebibytes << 20


def _default_capacity(total: int) -> int:
    """The size Windows gives the bin of a volume of *total* bytes.

    A tenth of the first 40 GiB and a twentieth of the rest, in whole MiB.
    """
    first = min(total, 40 * _GIB)
    return (first // 10 + (total - first) // 20) >> 20 << 20
