"""The torch-free reader of ``torch.save`` files, against files torch wrote."""

import copyreg
import pickle
import struct
import zipfile
from pathlib import Path

import numpy as np
import pytest

from pixlstash.utils.torch_checkpoint import CheckpointError, read_state_dict

FIXTURES = Path(__file__).parent / "regression" / "torch_checkpoints"


@pytest.mark.parametrize(
    "fixture", ["tensor_kinds.pth", "tensor_kinds_legacy.pth"], ids=["zip", "legacy"]
)
def test_every_tensor_kind_reads_as_torch_converts_it(fixture):
    """Wrong if a view, a dtype, a scalar or an empty tensor reads differently
    from ``tensor.numpy()``. The strided views share one storage at offsets,
    so an offset or stride bug shows here and not on a plain linear layer.
    The legacy file is the same tensors in torch's format from before 1.6."""
    state = read_state_dict((FIXTURES / fixture).read_bytes())
    with np.load(FIXTURES / "tensor_kinds_expected.npz") as expected:
        assert sorted(state) == sorted(expected.files)
        for name in expected.files:
            want = expected[name]
            got = state[name]
            assert isinstance(got, np.ndarray), name
            assert got.dtype == want.dtype, name
            assert got.shape == want.shape, name
            assert np.array_equal(got, want), name


def test_the_arrays_do_not_share_the_file_buffer():
    """Wrong if writing to one array changes another that shared its storage."""
    state = read_state_dict((FIXTURES / "tensor_kinds.pth").read_bytes())
    before = state["strided"].copy()
    state["transposed"][...] = 0
    assert np.array_equal(state["strided"], before)


class _CallsPrint:
    def __reduce__(self):
        return (print, ("a checkpoint ran code",))


def _archive(tmp_path, payload) -> bytes:
    path = tmp_path / "file.pth"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("archive/data.pkl", pickle.dumps(payload, protocol=2))
        archive.writestr("archive/version", "3\n")
    return path.read_bytes()


def _legacy(*pickles) -> bytes:
    """A pre-1.6 ``torch.save`` stream: magic, protocol, system facts, then *pickles*."""
    header = (0x1950A86A20F9469CFC6C, 1001, {"little_endian": True})
    return b"".join(pickle.dumps(part, protocol=2) for part in (*header, *pickles))


def test_a_checkpoint_that_names_a_function_is_refused(tmp_path, capsys):
    with pytest.raises(CheckpointError, match="print"):
        read_state_dict(_archive(tmp_path, {"weight": _CallsPrint()}))
    assert "ran code" not in capsys.readouterr().out


@pytest.mark.parametrize("where", ["header", "state"])
def test_a_legacy_checkpoint_that_names_a_function_is_refused(where, capsys):
    """Wrong if any of the old format's pickles can call code: the three
    header pickles go through their own reader, and so does the state."""
    if where == "header":
        data = b"".join(
            pickle.dumps(part, protocol=2)
            for part in (0x1950A86A20F9469CFC6C, 1001, _CallsPrint())
        )
    else:
        data = _legacy({"weight": _CallsPrint()}, [])
    with pytest.raises(CheckpointError, match="print"):
        read_state_dict(data)
    assert "ran code" not in capsys.readouterr().out


@pytest.mark.parametrize(
    "data",
    [b"not a zip", b""],
    ids=["text", "empty"],
)
def test_a_file_that_is_not_a_checkpoint_is_refused(data):
    with pytest.raises(CheckpointError, match="not a PyTorch checkpoint"):
        read_state_dict(data)


def test_a_checkpoint_that_is_not_a_dict_of_tensors_is_refused(tmp_path):
    with pytest.raises(CheckpointError, match="dict of named tensors"):
        read_state_dict(_archive(tmp_path, [1, 2, 3]))


def test_a_tensor_larger_than_its_storage_is_refused(tmp_path):
    """Wrong if a crafted size reads past the storage into other memory."""
    with zipfile.ZipFile(FIXTURES / "linear4_pinned.pth") as archive:
        files = {n: archive.read(n) for n in archive.namelist()}
    name = next(n for n in files if n.endswith("/data.pkl"))
    # The weight is (1, 4) over a storage of 4 elements; claim (1, 400).
    size_1_4, size_1_400 = b"K\x01K\x04\x86", b"K\x01M\x90\x01\x86"
    assert files[name].count(size_1_4) == 1, "the fixture's size tuple moved"
    files[name] = files[name].replace(size_1_4, size_1_400)
    crafted = tmp_path / "crafted.pth"
    with zipfile.ZipFile(crafted, "w") as archive:
        for member, body in files.items():
            archive.writestr(member, body)

    with pytest.raises(CheckpointError, match="more elements than its storage"):
        read_state_dict(crafted.read_bytes())


# Hand-written pickles, opcode by opcode, for files no torch.save writes.
_ORDERED_DICT = b"ccollections\nOrderedDict\n"


def _text(value: str) -> bytes:
    raw = value.encode()
    return b"X" + struct.pack("<I", len(raw)) + raw


def _ints(values) -> bytes:
    return b"(" + b"".join(b"J" + struct.pack("<i", v) for v in values) + b"t"


def _tensor(key, numel, size, stride, offset=0) -> bytes:
    """``_rebuild_tensor(storage, offset, size, stride)`` over a float storage."""
    storage = (
        b"("
        + _text("storage")
        + b"ctorch\nFloatStorage\n"
        + _text(key)
        + _text("cpu")
        + b"J"
        + struct.pack("<i", numel)
        + b"NtQ"
    )
    return (
        b"ctorch._utils\n_rebuild_tensor\n("
        + storage
        + b"J"
        + struct.pack("<i", offset)
        + _ints(size)
        + _ints(stride)
        + b"tR"
    )


def _crafted(state: bytes, keys, storages: bytes = b"") -> bytes:
    """A pre-1.6 file whose state pickle is *state*, an OrderedDict body."""
    header = b"".join(
        pickle.dumps(part, protocol=2)
        for part in (0x1950A86A20F9469CFC6C, 1001, {"little_endian": True})
    )
    body = b"\x80\x02" + _ORDERED_DICT + b")R" + state + b"."
    return header + body + pickle.dumps(keys, protocol=2) + storages


def _floats(count: int) -> bytes:
    return struct.pack("<q", count) + struct.pack(f"<{count}f", *range(count))


def test_a_hand_written_legacy_file_reads():
    """The control for the files below: the builders make a readable file."""
    data = _crafted(
        _text("w") + _tensor("0", 4, [2, 2], [2, 1]) + b"s", ["0"], _floats(4)
    )

    state = read_state_dict(data)

    assert np.array_equal(state["w"], [[0.0, 1.0], [2.0, 3.0]])


def test_a_repeated_element_cannot_make_a_large_array():
    """Wrong if it can: a 230-byte file with stride 0 asks for 12000 x 12000
    copies of one stored float, 549 MB, and a larger side kills the server."""
    data = _crafted(
        _text("w") + _tensor("0", 1, [12000, 12000], [0, 0]) + b"s", ["0"], _floats(1)
    )
    assert len(data) < 300

    with pytest.raises(CheckpointError, match="more elements than its storage"):
        read_state_dict(data)


def test_a_tensor_past_the_end_of_its_storage_is_refused():
    data = _crafted(
        _text("w") + _tensor("0", 4, [2, 2], [2, 1], offset=1) + b"s", ["0"], _floats(4)
    )

    with pytest.raises(CheckpointError, match="does not fit"):
        read_state_dict(data)


@pytest.mark.parametrize(
    "state, keys, storages, match",
    [
        (
            _text("w") + _tensor("0", -1, [3], [1]) + b"s",
            ["0"],
            _floats(3),
            "persistent id",
        ),
        (
            _text("w") + _tensor("0", 4, [-1, 3], [1, 1]) + b"s",
            ["0"],
            _floats(4),
            "has a negative side",
        ),
        (
            _text("w") + _tensor("0", 4, [4], [1]) + b"s",
            ["1"],
            _floats(4),
            "storage list",
        ),
    ],
    ids=["negative-count", "negative-size", "wrong-storage-list"],
)
def test_a_malformed_legacy_file_is_refused(state, keys, storages, match):
    with pytest.raises(CheckpointError, match=match):
        read_state_dict(_crafted(state, keys, storages))


def test_a_file_that_replaces_the_dicts_methods_is_refused():
    """Wrong if a file can set ``items`` on the dict it returns: the check
    that every value is a tensor would then read what the file chose."""
    state = (
        _text("w")
        + _text("not an array")
        + b"s}"
        + _text("items")
        + _ORDERED_DICT
        + b"sb"
    )

    with pytest.raises(CheckpointError, match="sets attributes on a OrderedDict"):
        read_state_dict(_crafted(state, []))


def test_a_file_cannot_change_how_later_files_are_read():
    """Wrong if it can: the storage types are shared, and a file that set
    ``FloatStorage.dtype`` broke every later read in the process."""
    poison = (
        b"\x80\x02ctorch\nFloatStorage\n}"
        + _text("dtype")
        + _text("poisoned")
        + b"sb0"
        + _ORDERED_DICT
        + b")R."
    )
    header = b"".join(
        pickle.dumps(part, protocol=2)
        for part in (0x1950A86A20F9469CFC6C, 1001, {"little_endian": True})
    )

    with pytest.raises(CheckpointError, match="sets attributes on a _StorageType"):
        read_state_dict(header + poison + pickle.dumps([], protocol=2))

    good = _crafted(_text("w") + _tensor("0", 4, [4], [1]) + b"s", ["0"], _floats(4))
    assert read_state_dict(good)["w"].dtype == np.float32


def test_a_storage_key_made_from_a_tensor_is_refused():
    """A key the two passes over a legacy file would read differently."""
    inner = _tensor("0", 4, [2, 2], [2, 1])
    key_from_tensor = (
        b"ctorch._utils\n_rebuild_tensor\n(("
        + _text("storage")
        + b"ctorch\nFloatStorage\n"
        + inner
        + _text("cpu")
        + b"J\x04\x00\x00\x00NtQJ\x00\x00\x00\x00"
        + _ints([4])
        + _ints([1])
        + b"tR"
    )
    state = _text("a") + inner + b"s" + _text("b") + key_from_tensor + b"s"

    with pytest.raises(CheckpointError):
        read_state_dict(_crafted(state, ["0", "None"], _floats(4) + _floats(4)))


def test_a_compressed_archive_entry_is_refused(tmp_path):
    """torch.save never compresses; a compressed entry could unpack to far
    more than the file's size."""
    path = tmp_path / "file.pth"
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("archive/data.pkl", pickle.dumps({}, protocol=2))

    with pytest.raises(CheckpointError, match="compressed"):
        read_state_dict(path.read_bytes())


# Found in an independent review of this reader: each attack below was
# reproduced against it before it was fixed.


def test_a_tensor_cannot_be_the_storage_of_another():
    """Wrong if a 2-D tensor the pickle built is taken as a storage: its slices
    count rows, the bounds check counts elements, and the copy read memory
    past the end of the array."""
    tensor_as_storage = (
        b"ctorch._utils\n_rebuild_tensor\n(h\x01J"
        + struct.pack("<i", 3)
        + _ints([13])
        + _ints([1])
        + b"tR"
    )
    state = (
        _text("t")
        + _tensor("0", 16, [4, 4], [4, 1])
        + b"q\x01s"
        + _text("past_the_end")
        + tensor_as_storage
        + b"s"
    )

    with pytest.raises(CheckpointError, match="not on a storage"):
        read_state_dict(_crafted(state, ["0"], _floats(16)))


def test_one_storage_cannot_be_copied_into_a_large_dict():
    """Every tensor is copied out, so a file that names one storage many times
    asked for many copies: 4 MB of file became 4 GB. Two names may share a
    storage (tied weights read, below); four whole copies may not."""
    n = 1 << 16
    whole = _tensor("0", n, [n], [1])
    tied = _text("a") + whole + b"s" + _text("b") + whole + b"s"
    state = read_state_dict(_crafted(tied, ["0"], _floats(n)))
    assert np.array_equal(state["a"], state["b"])

    copies = b"".join(_text(f"t{i}") + whole + b"s" for i in range(4))
    with pytest.raises(CheckpointError, match="more tensor bytes"):
        read_state_dict(_crafted(copies, ["0"], _floats(n)))


def test_a_compressed_entry_is_refused_before_any_entry_is_read(tmp_path, monkeypatch):
    """Wrong if the byte-order entry is read first: a deflated one unpacked a
    1 MB file to 1 GB before the compression check refused it."""
    path = tmp_path / "file.pth"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("archive/data.pkl", pickle.dumps({}, protocol=2))
        archive.writestr(
            "archive/byteorder", b"little", compress_type=zipfile.ZIP_DEFLATED
        )
    data = path.read_bytes()
    monkeypatch.setattr(
        zipfile.ZipFile, "read", lambda *args: pytest.fail("an entry was read")
    )

    with pytest.raises(CheckpointError, match="byteorder is compressed"):
        read_state_dict(data)


def _long_storage(key: str, numel: int) -> bytes:
    """A double storage whose element count needs more than 32 bits."""
    return (
        b"("
        + _text("storage")
        + b"ctorch\nDoubleStorage\n"
        + _text(key)
        + _text("cpu")
        + b"\x8a\x08"
        + numel.to_bytes(8, "little")
        + b"NtQ"
    )


def test_every_damaged_file_is_a_checkpoint_error(tmp_path):
    """Wrong if any of these escapes as another error: callers catch
    CheckpointError (a ValueError), and the face parser let a BadZipFile and
    an OverflowError through, so it never marked the load as failed."""
    good = _archive(tmp_path, {})
    at = good.index(pickle.dumps({}, protocol=2))
    bad_crc = good[:at] + b"\x00" + good[at + 1 :]

    huge = 1 << 62
    huge_storage = _crafted(
        _text("w")
        + b"ctorch._utils\n_rebuild_tensor\n("
        + _long_storage("0", huge)
        + b"J\x00\x00\x00\x00"
        + _ints([1])
        + _ints([1])
        + b"tRs",
        ["0"],
        struct.pack("<q", huge),
    )

    depth = 200_000
    deep_keys = (
        _legacy() + b"\x80\x02}." + b"\x80\x02]" + b"]" * depth + b"a" * depth + b"."
    )

    for data in (bad_crc, huge_storage, deep_keys):
        with pytest.raises(CheckpointError):
            read_state_dict(data)


def test_a_global_named_by_extension_code_is_refused(capsys):
    """copyreg's extension cache is shared by the whole process, and a code
    found there is answered without find_class. Wrong if a code some library
    registered and used can make the reader call what it names."""
    code = 0xF1
    copyreg.add_extension("builtins", "print", code)
    copyreg._extension_cache[code] = print
    try:
        state = (
            _text("w")
            + b"\x82"
            + bytes([code])
            + b"("
            + _text("a checkpoint ran code")
            + b"tRs"
        )
        with pytest.raises(CheckpointError, match="extension code"):
            read_state_dict(_crafted(state, []))
    finally:
        copyreg.remove_extension("builtins", "print", code)
    assert "ran code" not in capsys.readouterr().out


# Found in the second round of the review, by mutating the fixtures at random.


def test_a_pickle_buffer_opcode_is_refused_before_it_allocates():
    """Wrong if BYTEARRAY8 runs: it makes its bytearray at the length the file
    names before reading a byte, so 142 bytes of file took 4 GB, and a larger
    length escaped as MemoryError."""
    for opcode in (
        pickle.BYTEARRAY8 + struct.pack("<Q", 1 << 50),
        pickle.NEXT_BUFFER,
        pickle.READONLY_BUFFER,
    ):
        state = _text("w") + opcode + b"s"
        with pytest.raises(CheckpointError, match="buffer opcode"):
            read_state_dict(_crafted(state, []))


def test_a_cut_off_opcode_is_a_checkpoint_error():
    """Wrong if struct.error escapes: callers catch CheckpointError only."""
    with pytest.raises(CheckpointError):
        read_state_dict(b"\x80\x02M\x01")
