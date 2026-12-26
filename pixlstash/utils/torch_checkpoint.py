"""Read a PyTorch ``state_dict`` file into numpy arrays, without PyTorch.

``torch.save`` writes a zip archive: a pickle (``data.pkl``) that names each
tensor's storage, and one file per storage holding its raw bytes. This module
reads that archive with an unpickler that accepts only the few names a plain
``state_dict`` of tensors uses. Anything else in the pickle, such as a function
the file asks to call, is refused before it runs. That is the same guarantee
``torch.load(..., weights_only=True)`` gives, for the subset of files PixlStash
reads.

Both formats are read: the zip archive of torch 1.6 and later, and the
older stream of pickles followed by each storage's raw bytes. Quantized,
sparse and complex tensors, and storage views, are refused.

The pickles are read by Python's own pure-Python unpickler, so its ``BUILD``
step, which sets attributes on an object the pickle made, can be refused.
The one ``BUILD`` a ``state_dict`` has, its ``_metadata``, is dropped. A
tensor is refused when it has more elements than its storage, so a small file
cannot ask for a large array.
"""

from __future__ import annotations

import io
import math
import pickle
import struct
import zipfile
from collections import OrderedDict

import numpy as np

#: The dtype of each storage class a ``state_dict`` can name.
_STORAGE_DTYPES = {
    "DoubleStorage": np.float64,
    "FloatStorage": np.float32,
    "HalfStorage": np.float16,
    "LongStorage": np.int64,
    "IntStorage": np.int32,
    "ShortStorage": np.int16,
    "CharStorage": np.int8,
    "ByteStorage": np.uint8,
    "BoolStorage": np.bool_,
}


class CheckpointError(ValueError):
    """A checkpoint file this module will not read."""


#: The first pickle of a pre-1.6 ``torch.save`` file, and the second.
_LEGACY_MAGIC = 0x1950A86A20F9469CFC6C
_LEGACY_PROTOCOL = 1001


class _Pending:
    """A storage whose bytes come later in a pre-1.6 file: see ``_read_legacy``."""


class _Budget:
    """How many bytes the tensors of one read may still copy out.

    Each storage read adds twice its own size (a state dict may tie two
    names to one storage, as tied embeddings do); each tensor built takes
    its size. So a small file cannot repeat one storage into a large dict.
    """

    __slots__ = ("left",)

    def __init__(self) -> None:
        self.left = _BUDGET_SLACK_BYTES


#: Bytes a read may copy out beyond twice its storages, for scalars and tiny
#: tensors whose storages round up to nothing.
_BUDGET_SLACK_BYTES = 1 << 16


class _Storage:
    """A storage's elements, as only ``persistent_load`` makes them.

    The rebuild functions accept nothing else, so a tensor an earlier step of
    the pickle built (a 2-D array, whose slices count rows) can never be
    passed as the storage of another, and a storage is never itself a value
    of the returned dict.
    """

    __slots__ = ("array", "budget")

    def __init__(self, array: np.ndarray, budget: _Budget) -> None:
        self.array = array
        self.budget = budget


class _StorageType:
    """What the pickle names in place of ``torch.FloatStorage`` and its kin.

    Shared by every read, so it cannot be changed once made.
    """

    __slots__ = ("dtype",)

    def __init__(self, dtype) -> None:
        object.__setattr__(self, "dtype", np.dtype(dtype))

    def __setattr__(self, name, value) -> None:
        raise AttributeError(f"{type(self).__name__} cannot be changed")


def _rebuild_tensor_v2(
    storage, storage_offset, size, stride, requires_grad=False, hooks=None, *_rest
):
    """``torch._utils._rebuild_tensor_v2``, building a numpy array instead."""
    if isinstance(storage, _Pending):
        return None
    if not isinstance(storage, _Storage):
        raise CheckpointError(
            f"a tensor is built on a {type(storage).__name__}, not on a storage"
        )
    budget, storage = storage.budget, storage.array
    size = tuple(int(n) for n in size)
    stride = tuple(int(n) for n in stride)
    storage_offset = int(storage_offset)
    if any(n < 0 for n in size):
        raise CheckpointError(f"tensor of size {size} has a negative side")
    if math.prod(size) > storage.size:
        # A stride of 0 repeats elements: a few stored bytes could otherwise
        # become an array of any size.
        raise CheckpointError(
            f"tensor of size {size} has more elements than its storage of "
            f"{storage.size}"
        )
    nbytes = math.prod(size) * storage.dtype.itemsize
    if nbytes > budget.left:
        raise CheckpointError(
            "the checkpoint builds more tensor bytes than twice its storages hold"
        )
    budget.left -= nbytes
    if not size:
        if not 0 <= storage_offset < storage.size:
            raise CheckpointError(
                f"scalar at offset {storage_offset} is outside its storage of "
                f"{storage.size} elements"
            )
        return np.array(storage[storage_offset])
    if any(n == 0 for n in size):
        return np.zeros(size, dtype=storage.dtype)
    last = storage_offset + sum((n - 1) * s for n, s in zip(size, stride))
    if storage_offset < 0 or last >= storage.size or min(stride) < 0:
        raise CheckpointError(
            f"tensor of size {size}, stride {stride} at offset {storage_offset} "
            f"does not fit its storage of {storage.size} elements"
        )
    itemsize = storage.dtype.itemsize
    view = np.lib.stride_tricks.as_strided(
        storage[storage_offset:],
        shape=size,
        strides=tuple(s * itemsize for s in stride),
        writeable=False,
    )
    return np.array(view)


def _rebuild_tensor(storage, storage_offset, size, stride):
    """``torch._utils._rebuild_tensor``, which older files name."""
    return _rebuild_tensor_v2(storage, storage_offset, size, stride)


def _rebuild_parameter(data, requires_grad=False, hooks=None, *_rest):
    """``torch._utils._rebuild_parameter``: a parameter is its tensor here."""
    return data


#: Every global the unpickler resolves. Anything else is refused.
_ALLOWED_GLOBALS = {
    ("collections", "OrderedDict"): OrderedDict,
    ("torch._utils", "_rebuild_tensor"): _rebuild_tensor,
    ("torch._utils", "_rebuild_tensor_v2"): _rebuild_tensor_v2,
    ("torch._utils", "_rebuild_parameter"): _rebuild_parameter,
    **{("torch", name): _StorageType(dtype) for name, dtype in _STORAGE_DTYPES.items()},
}


class _RestrictedUnpickler(pickle._Unpickler):
    """Python's pure-Python unpickler, with ``BUILD`` refused.

    ``BUILD`` sets attributes on an object the pickle made: on the returned
    dict, or on a shared storage type, it could change what later code reads.
    The C unpickler has no hook for it, so the Python one is used; the
    pickles are small, as the tensors' bytes are stored apart from them.
    """

    dispatch = dict(pickle._Unpickler.dispatch)

    def load_build(self):
        state = self.stack.pop()
        target = self.stack[-1]
        # torch.save stores a state_dict's version numbers as its
        # _metadata attribute. Nothing here reads it.
        if (
            type(target) is OrderedDict
            and type(state) is dict
            and set(state) <= {"_metadata"}
        ):
            return
        raise CheckpointError(
            f"the checkpoint sets attributes on a {type(target).__name__}; "
            "a plain state_dict of tensors does not"
        )

    dispatch[pickle.BUILD[0]] = load_build

    def load_ext(self):
        # EXT1/2/4 name a global by a number from copyreg's registry, and a
        # number already looked up is answered from a cache shared by the
        # whole process, without find_class. No state_dict uses them.
        raise CheckpointError("the checkpoint names a global by extension code")

    for _code in (pickle.EXT1, pickle.EXT2, pickle.EXT4):
        dispatch[_code[0]] = load_ext
    del _code

    def load_buffer(self):
        # BYTEARRAY8 makes its bytearray at the length the file names before
        # it reads a byte, so a few bytes could ask for gigabytes; the two
        # buffer opcodes need out-of-band buffers. No state_dict uses them.
        raise CheckpointError("the checkpoint uses a pickle buffer opcode")

    for _code in (pickle.BYTEARRAY8, pickle.NEXT_BUFFER, pickle.READONLY_BUFFER):
        dispatch[_code[0]] = load_buffer
    del _code


def _load(unpickler: pickle._Unpickler):
    """``unpickler.load()``, with every way a bad file fails as CheckpointError."""
    try:
        return unpickler.load()
    except CheckpointError:
        raise
    except (
        pickle.UnpicklingError,
        struct.error,
        EOFError,
        ValueError,
        TypeError,
        OverflowError,
        KeyError,
        IndexError,
        AttributeError,
    ) as exc:
        raise CheckpointError(
            f"not a PyTorch checkpoint ({type(exc).__name__}: {exc})"
        ) from exc


class _StateDictUnpickler(_RestrictedUnpickler):
    """Resolves only :data:`_ALLOWED_GLOBALS`, and storages from *load_storage*.

    Args:
        file: The pickle's stream.
        load_storage: ``(key, dtype, numel) -> array`` for each storage the
            pickle names, called once per key.
    """

    def __init__(self, file, load_storage) -> None:
        super().__init__(file)
        self._load_storage = load_storage
        self._storages: dict[str, object] = {}
        self._budget = _Budget()

    def find_class(self, module: str, name: str):
        try:
            return _ALLOWED_GLOBALS[(module, name)]
        except KeyError:
            raise CheckpointError(
                f"the checkpoint names {module}.{name}, which a plain "
                "state_dict of tensors does not use; it is not loaded"
            ) from None

    def persistent_load(self, pid):
        # Zip files name (tag, type, key, location, numel); older files add
        # a view, which no state_dict PixlStash reads uses.
        if not (isinstance(pid, tuple) and pid and pid[0] == "storage"):
            raise CheckpointError(f"unsupported persistent id {pid!r}")
        if len(pid) == 5:
            _tag, storage_type, key, _location, numel = pid
        elif len(pid) == 6 and pid[5] is None:
            _tag, storage_type, key, _location, numel, _view = pid
        else:
            raise CheckpointError(f"unsupported persistent id {pid!r}")
        if not isinstance(storage_type, _StorageType):
            raise CheckpointError(f"unsupported storage type {storage_type!r}")
        if type(key) not in (str, int) or type(numel) is not int or numel < 0:
            raise CheckpointError(f"unsupported persistent id {pid!r}")
        key = str(key)
        if key not in self._storages:
            loaded = self._load_storage(key, storage_type.dtype, numel)
            if isinstance(loaded, _Pending):
                self._storages[key] = loaded
            else:
                self._budget.left += 2 * loaded.nbytes
                self._storages[key] = _Storage(loaded, self._budget)
        return self._storages[key]


class _DataOnlyUnpickler(_RestrictedUnpickler):
    """For the small pickles around a pre-1.6 file's tensors: plain data only."""

    def find_class(self, module: str, name: str):
        raise CheckpointError(
            f"the checkpoint header names {module}.{name}; it is not loaded"
        )


def _from_bytes(raw: bytes, key: str, dtype: np.dtype, numel: int, order: str):
    """*numel* elements of *dtype* from *raw*, stored in byte order *order*."""
    stored = dtype.newbyteorder(order)
    if numel < 0 or len(raw) < numel * stored.itemsize:
        raise CheckpointError(
            f"storage {key} holds {len(raw)} bytes, fewer than its "
            f"{numel} elements of {dtype}"
        )
    array = np.frombuffer(raw, dtype=stored, count=numel)
    return array.astype(dtype, copy=False)


def _read_zip(archive: zipfile.ZipFile):
    """The unpickled state of a torch 1.6 and later file."""
    pickles = [n for n in archive.namelist() if n.endswith("/data.pkl")]
    if len(pickles) != 1:
        raise CheckpointError(f"expected one data.pkl, found {pickles}")
    # torch.save stores every entry uncompressed; a compressed one could
    # unpack to far more than the file's size. Checked before any entry is
    # read.
    for entry in archive.infolist():
        if entry.compress_type != zipfile.ZIP_STORED:
            raise CheckpointError(f"{entry.filename} is compressed")
    prefix = pickles[0][: -len("data.pkl")]
    order = "<"
    if f"{prefix}byteorder" in archive.namelist():
        if archive.read(f"{prefix}byteorder").strip() == b"big":
            order = ">"

    def load_storage(key: str, dtype: np.dtype, numel: int):
        try:
            raw = archive.read(f"{prefix}data/{key}")
        except KeyError:
            raise CheckpointError(
                f"storage {key} is missing from the archive"
            ) from None
        return _from_bytes(raw, key, dtype, numel, order)

    return _load(
        _StateDictUnpickler(io.BytesIO(archive.read(pickles[0])), load_storage)
    )


def _read_legacy(data: bytes):
    """The unpickled state of a file from torch older than 1.6.

    The file is five things in a row: a magic number, a protocol number, a
    dict of system facts, the state dict's pickle, and the list of storage
    keys; then each storage as an element count and its raw bytes. The
    state dict's pickle is read twice: once to learn which storages it names
    and where it ends, and again, once their bytes are read, to build the
    tensors.
    """
    stream = io.BytesIO(data)
    magic = _load(_DataOnlyUnpickler(stream))
    protocol = _load(_DataOnlyUnpickler(stream))
    sys_info = _load(_DataOnlyUnpickler(stream))
    if magic != _LEGACY_MAGIC or protocol != _LEGACY_PROTOCOL:
        raise CheckpointError("not a PyTorch checkpoint")
    if not isinstance(sys_info, dict):
        raise CheckpointError("the checkpoint's system information is not a dict")
    order = "<" if sys_info.get("little_endian", True) else ">"

    state_start = stream.tell()
    named: dict[str, tuple[np.dtype, int]] = {}

    def note_storage(key: str, dtype: np.dtype, numel: int):
        named[key] = (dtype, numel)
        return _Pending()

    _load(_StateDictUnpickler(stream, note_storage))
    keys = _load(_DataOnlyUnpickler(stream))
    if not isinstance(keys, list) or sorted(map(str, keys)) != sorted(named):
        raise CheckpointError(
            "the checkpoint's storage list does not match its tensors"
        )
    storages: dict[str, np.ndarray] = {}
    for key in map(str, keys):
        dtype, numel = named[key]
        count = stream.read(8)
        if len(count) != 8:
            raise CheckpointError(f"storage {key} is cut off")
        stored = int(np.frombuffer(count, dtype=np.dtype("i8").newbyteorder(order))[0])
        if stored != numel:
            raise CheckpointError(
                f"storage {key} holds {stored} elements; its tensors name {numel}"
            )
        if numel * dtype.itemsize > len(data) - stream.tell():
            raise CheckpointError(
                f"storage {key} names {numel} elements, more than the file holds"
            )
        storages[key] = _from_bytes(
            stream.read(numel * dtype.itemsize), key, dtype, numel, order
        )
    stream.seek(state_start)
    return _load(_StateDictUnpickler(stream, lambda key, _dtype, _numel: storages[key]))


def read_state_dict(data: bytes) -> dict[str, np.ndarray]:
    """The tensors of a ``torch.save``-d ``state_dict``, as numpy arrays.

    Args:
        data: The file's bytes.

    Returns:
        The state dict's keys, in order, each mapped to a numpy array.

    Raises:
        CheckpointError: The file is not a PyTorch checkpoint, names a global
            outside the allowed set, or is not a dict of tensors.
    """
    try:
        if zipfile.is_zipfile(io.BytesIO(data)):
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                state = _read_zip(archive)
        else:
            state = _read_legacy(data)
    except CheckpointError:
        raise
    except (
        zipfile.BadZipFile,
        zipfile.LargeZipFile,
        struct.error,
        MemoryError,
        RuntimeError,
        OverflowError,
        EOFError,
        KeyError,
        IndexError,
        TypeError,
        ValueError,
    ) as exc:
        # A damaged archive (a bad CRC, an unknown compression method, an
        # encrypted entry), a cut-off opcode, a pickle nested too deep
        # (RecursionError and NotImplementedError are RuntimeErrors), or one
        # that asks for more memory than there is: every way a bad file
        # fails is CheckpointError.
        raise CheckpointError(
            f"not a PyTorch checkpoint ({type(exc).__name__}: {exc})"
        ) from exc
    if type(state) not in (dict, OrderedDict) or not all(
        type(k) is str and type(v) is np.ndarray for k, v in dict.items(state)
    ):
        raise CheckpointError("the checkpoint is not a dict of named tensors")
    return dict(dict.items(state))
