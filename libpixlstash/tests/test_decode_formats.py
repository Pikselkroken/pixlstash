"""libpixlstash decodes GIF, BMP and TIFF to the bytes Pillow gives.

The backend opens these with Pillow and calls ``convert("RGB")``. Pillow 13
turns a TIFF upright as it loads it, so a TIFF's bytes are already upright;
GIF and BMP carry no orientation.

The pictures are made here, at random but from fixed seeds: some saved by
Pillow, some written by hand with headers, tags and data Pillow's writer
never makes, some cut short or with a byte changed. Where Pillow refuses a
picture, libpixlstash must refuse it too.

There are two kinds of difference, both on purpose:

- libpixlstash refuses a few TIFF layouts Pillow opens: CCITT fax and other
  rare compressions, YCbCr without JPEG compression, planar colour, the
  floating-point predictor. Its message says it does not decode such a
  picture, so the caller can tell this from damage.
- libpixlstash opens some damaged compressed TIFFs that libtiff refuses as
  it reads their directory, such as a tag of the wrong type. libtiff is
  stricter than Pillow's own reader there; libpixlstash follows Pillow's.
"""

import functools
import io
import itertools
import json
import os
import random
import struct
import subprocess
import sys
import tempfile
import zlib

import libpixlstash
import numpy as np
import pytest
from PIL import Image

UNSUPPORTED = "does not decode this picture"


def _pillow_rgb(path: str) -> np.ndarray | str:
    """What the backend gets: the picture's RGB bytes, or Pillow's error.
    Pillow opens a file by name, as the backend does: it reads some TIFFs
    differently from a file than from bytes in memory."""
    try:
        with Image.open(path) as picture:
            return np.asarray(picture.convert("RGB"))
    except Exception as error:  # noqa: BLE001 - any refusal counts as one
        return f"{type(error).__name__}: {error}"


def _ours(path: str) -> np.ndarray | str:
    try:
        pixels, orientation = libpixlstash.read(path)
    except ValueError as error:
        return f"ValueError: {error}"
    assert orientation == 1
    return pixels


def _assert_same(data: bytes, name: str, *, damaged: bool = False) -> str:
    """Both open the picture to the same bytes, or both refuse it. Returns
    which it was. A damaged TIFF libtiff refuses may open here: that is
    "lenient"."""
    handle, path = tempfile.mkstemp()
    try:
        with os.fdopen(handle, "wb") as file:
            file.write(data)
        theirs, ours = _pillow_rgb(path), _ours(path)
    finally:
        os.unlink(path)
    if isinstance(theirs, str):
        if damaged and "decoder error" in theirs and not isinstance(ours, str):
            return "lenient"
        assert isinstance(ours, str), (
            f"{name}: Pillow refuses ({theirs}), libpixlstash opens it"
        )
        return "refused"
    assert not isinstance(ours, str), (
        f"{name}: Pillow opens it, libpixlstash says {ours}"
    )
    np.testing.assert_array_equal(ours, theirs, err_msg=name)
    return "same"


def _damage(r: random.Random, data: bytes) -> bytes:
    """Sometimes cut the file short or change one byte."""
    if r.random() < 0.1:
        data = data[: r.randint(10, len(data))]
    if r.random() < 0.05:
        changed = bytearray(data)
        changed[r.randrange(len(changed))] = r.randrange(256)
        data = bytes(changed)
    return data


def _noise(r: random.Random, width: int, height: int) -> Image.Image:
    rng = np.random.default_rng(r.randrange(1 << 30))
    if r.random() < 0.5:
        return Image.fromarray(rng.integers(0, 256, (height, width, 3), dtype=np.uint8))
    y, x = np.mgrid[0:height, 0:width]
    return Image.fromarray(
        np.stack([x * 7 % 256, y * 5 % 256, (x ^ y) % 256], -1).astype(np.uint8)
    )


# GIF ----------------------------------------------------------------------


def _gif_lzw(indices: list[int], min_bits: int, end_after: int | None = None) -> bytes:
    """GIF's LZW, LSB first, with a clear code when the table is full; with
    ``end_after``, an end code after that many indices, then a clear code and
    the rest in the same stream."""
    clear, end = 1 << min_bits, (1 << min_bits) + 1
    table = {(i,): i for i in range(clear)}
    codes, sizes = [clear], [min_bits + 1]
    following, size, word = clear + 2, min_bits + 1, ()
    for n, index in enumerate(indices):
        if n == end_after:
            codes += [table[word], end, clear]
            sizes += [size, size, size]
            table = {(i,): i for i in range(clear)}
            following, size, word = clear + 2, min_bits + 1, (index,)
            continue
        longer = (*word, index)
        if longer in table:
            word = longer
            continue
        codes.append(table[word])
        sizes.append(size)
        if following < 4096:
            table[longer] = following
            following += 1
            if following - 1 == 1 << size and size < 12:
                size += 1
        else:
            codes.append(clear)
            sizes.append(size)
            table = {(i,): i for i in range(clear)}
            following, size = clear + 2, min_bits + 1
        word = (index,)
    if word:
        codes.append(table[word])
        sizes.append(size)
    codes.append(end)
    sizes.append(size)
    held, count, out = 0, 0, bytearray()
    for code, bits in zip(codes, sizes, strict=True):
        held |= code << count
        count += bits
        while count >= 8:
            out.append(held & 255)
            held >>= 8
            count -= 8
    if count:
        out.append(held & 255)
    return bytes(out)


def _gif_blocks(data: bytes) -> bytes:
    out = bytearray()
    for start in range(0, len(data), 255):
        chunk = data[start : start + 255]
        out += bytes([len(chunk)]) + chunk
    return bytes(out) + b"\0"


def _handmade_gif(r: random.Random) -> bytes:
    """A GIF with the parts Pillow's writer leaves out: a frame larger than
    or away from the screen, local and grey palettes, transparency, short
    pixel data, comments, a loop block and a second frame."""
    width, height = r.randint(1, 20), r.randint(1, 20)
    out = bytearray(b"GIF89a" + struct.pack("<HH", width, height))
    global_bits = r.randint(0, 7)

    def palette(bits: int) -> bytes:
        size = 3 << (bits + 1)
        if r.random() < 0.2:
            return bytes(i // 3 for i in range(size))
        return bytes(r.randrange(256) for _ in range(size))

    if r.random() < 0.7:
        out += bytes([0x80 | global_bits, r.randrange(256), 0]) + palette(global_bits)
    else:
        out += bytes([global_bits, 0, 0])
    if r.random() < 0.5:
        out += bytes([0x21, 0xF9, 4, 1, 0, 0, r.randrange(1 << (global_bits + 1)), 0])
    if r.random() < 0.3:
        out += b"\x21\xfe" + _gif_blocks(b"a comment")
    if r.random() < 0.3:
        out += b"\x21\xff\x0bNETSCAPE2.0\x03\x01\x00\x00\x00"
    frame_width, frame_height = r.randint(1, 24), r.randint(1, 24)
    local_bits = r.randint(0, 7)
    local = r.random() < 0.3
    flags = (0x80 | local_bits if local else 0) | (0x40 if r.random() < 0.4 else 0)
    out += b"," + struct.pack(
        "<HHHH", r.randint(0, 6), r.randint(0, 6), frame_width, frame_height
    )
    out += bytes([flags]) + (palette(local_bits) if local else b"")
    min_bits = r.choice(
        [2, 3, 4, 8, max(2, (local_bits if local else global_bits) + 1)]
    )
    count = frame_width * frame_height
    if r.random() < 0.15:
        count = r.randint(0, count)
    indices = [r.randrange(min(1 << min_bits, 256)) for _ in range(count)]
    out += bytes([min_bits]) + _gif_blocks(_gif_lzw(indices, min_bits))
    if r.random() < 0.4:
        out += b"," + struct.pack("<HHHH", 0, 0, 2, 2) + b"\x00\x02"
        out += _gif_blocks(_gif_lzw([1, 2, 3, 0], 2))
    return _damage(r, bytes(out + b";"))


def _pillow_gif(r: random.Random) -> bytes:
    picture = _noise(r, r.randint(1, 64), r.randint(1, 64))
    mode = r.choice(["P", "L", "RGB", "1"])
    picture = (
        picture.quantize(r.randint(2, 256)) if mode == "P" else picture.convert(mode)
    )
    options = {"interlace": r.random() < 0.3}
    if r.random() < 0.3:
        options["transparency"] = r.randrange(2)
    if r.random() < 0.2:
        options.update(save_all=True, append_images=[picture.rotate(90)])
    out = io.BytesIO()
    picture.save(out, "GIF", **options)
    return out.getvalue()


@pytest.mark.parametrize("seed", range(6))
def test_random_gifs_decode_to_pillows_bytes(seed, tmp_path):
    r = random.Random(seed)
    for n in range(80):
        data = _handmade_gif(r) if n % 2 else _pillow_gif(r)
        if _assert_same(data, f"gif {seed}/{n}") != "same":
            continue
        # The backend asks Pillow whether a GIF is animated before it picks
        # the video path.
        path = tmp_path / "picture.gif"
        path.write_bytes(data)
        with Image.open(path) as picture:
            animated = bool(picture.is_animated)
        assert libpixlstash.gif_is_animated(str(path)) == animated, f"gif {seed}/{n}"


def test_an_end_code_early_in_a_frame_reads_on_as_pillow_does():
    """Pillow reads 64 KiB more of the file at an early end code and goes on
    decoding what follows; with nothing after it, the picture is cut off."""
    r = random.Random(7)
    width, height = 400, 400
    header = b"GIF89a" + struct.pack("<HH", width, height) + bytes([0xF7, 0, 0])
    header += bytes(r.randrange(256) for _ in range(768))
    header += b"," + struct.pack("<HHHH", 0, 0, width, height) + b"\0\x08"
    indices = [r.randrange(256) for _ in range(width * height)]
    whole = _gif_blocks(_gif_lzw(indices, 8, end_after=1000))
    cut = _gif_blocks(_gif_lzw(indices[:1000], 8))
    assert _assert_same(header + whole + b";", "more follows") == "same"
    assert _assert_same(header + cut + b";", "nothing follows") == "refused"


def test_gif_is_animated_refuses_what_is_not_a_gif(tmp_path):
    path = tmp_path / "picture.png"
    Image.new("RGB", (2, 2)).save(path)
    with pytest.raises(ValueError):
        libpixlstash.gif_is_animated(str(path))


# BMP ----------------------------------------------------------------------

_MASKS_32 = [
    (0xFF0000, 0xFF00, 0xFF, 0),
    (0xFF000000, 0xFF0000, 0xFF00, 0),
    (0xFF000000, 0xFF0000, 0xFF00, 0xFF),
    (0xFF, 0xFF00, 0xFF0000, 0xFF000000),
    (0xFF0000, 0xFF00, 0xFF, 0xFF000000),
    (0, 0, 0, 0),
]
_MASKS_16 = [
    (0xF800, 0x7E0, 0x1F, 0),
    (0x7C00, 0x3E0, 0x1F, 0),
    (0x1F, 0x3E0, 0x7C00, 0),
]


def _bmp_rle(r: random.Random, width: int, height: int, four_bit: bool) -> bytes:
    """Runs, literal runs, ends of line, moves, and sometimes an end of
    picture: RLE8 or RLE4 as Pillow's decoder reads it."""
    out = bytearray()
    for _ in range(r.randint(1, height * 3 + 2)):
        roll = r.random()
        if roll < 0.5:
            out += bytes([r.randint(1, 255), r.randrange(256)])
        elif roll < 0.65:
            out += b"\0\0"
        elif roll < 0.7:
            out += b"\0\2" + bytes([r.randrange(width + 2), r.randrange(3)])
        elif roll < 0.72:
            out += b"\0\1"
            break
        else:
            count = r.randint(3, 255)
            out += bytes([0, count]) + bytes(
                r.randrange(256) for _ in range((count + 1) // 2 if four_bit else count)
            )
            if len(out) % 2:
                out += b"\0"
    return bytes(out)


def _handmade_bmp(r: random.Random) -> bytes:
    """Every header size, depth and compression Pillow reads, with grey and
    short palettes, bit masks, top-down rows and odd pixel offsets."""
    header_size = r.choice([12, 40, 40, 40, 52, 56, 64, 108, 124])
    width, height = r.randint(1, 40), r.randint(1, 40)
    bits = r.choice([1, 4, 8, 8, 16, 24, 32, 2])
    compression = 0
    if header_size != 12:
        compression = r.choice([0, 0, 0, 1, 2, 3, 3])
        if compression == 1 and r.random() < 0.8:
            bits = 8
        elif compression == 2 and r.random() < 0.8:
            bits = 4
        elif compression == 3 and r.random() < 0.8:
            bits = r.choice([16, 24, 32])
    colours = 0
    if bits <= 8 and header_size != 12:
        colours = r.choice([0, 0, 2, 1, 3, 16, 256, 257, r.randint(1, 1 << bits)])
    entry = 3 if header_size == 12 else 4
    if header_size == 12:
        header = struct.pack("<IHHHH", 12, width, height, 1, bits)
    else:
        stored_height = 2**32 - height if r.random() < 0.3 else height
        header = struct.pack(
            "<IiIHHIIiiII",
            header_size,
            width,
            stored_height,
            1,
            bits,
            compression,
            0,
            2835,
            2835,
            colours,
            0,
        )
        masks = b""
        if compression == 3:
            chosen = (
                r.choice(_MASKS_32)
                if bits == 32
                else r.choice(_MASKS_16)
                if bits == 16
                else _MASKS_32[0]
            )
            masks = struct.pack("<IIII", *chosen)
        more = header_size - 40
        if more >= 12 and masks:
            header += masks[: min(more, 16)] + bytes(more - min(more, 16))
        else:
            header += bytes(max(more, 0)) + masks[:12]
    palette = b""
    entries = min(colours or (1 << bits if bits <= 8 else 0), 300)
    if entries:
        if r.random() < 0.25:
            values = [0, 255] if entries == 2 else range(entries)
            palette = b"".join(bytes([v & 255] * 3) + bytes(entry - 3) for v in values)
        else:
            palette = bytes(r.randrange(256) for _ in range(entries * entry))
    stride = ((width * bits + 31) >> 3) & ~3
    if compression in (1, 2):
        pixels = _bmp_rle(r, width, height, compression == 2)
    else:
        pixels = bytes(r.randrange(256) for _ in range(stride * height))
    start = 14 + len(header) + len(palette)
    offset = r.choice(
        [start, start, start, 0, 14 + header_size, start + r.randint(-4, 8)]
    )
    body = header + palette + bytes(max(0, offset - start) if offset else 0) + pixels
    data = b"BM" + struct.pack("<IHHI", 14 + len(body), 0, 0, offset) + body
    return _damage(r, data)


def _pillow_bmp(r: random.Random) -> bytes:
    picture = _noise(r, r.randint(1, 80), r.randint(1, 80))
    mode = r.choice(["1", "L", "P", "RGB", "RGBA"])
    picture = (
        picture.quantize(r.randint(2, 256)) if mode == "P" else picture.convert(mode)
    )
    out = io.BytesIO()
    picture.save(out, "BMP")
    return out.getvalue()


@pytest.mark.parametrize("seed", range(6))
def test_random_bmps_decode_to_pillows_bytes(seed):
    r = random.Random(seed)
    outcomes = set()
    for n in range(150):
        data = _handmade_bmp(r) if n % 3 else _pillow_bmp(r)
        outcomes.add(_assert_same(data, f"bmp {seed}/{n}"))
    assert outcomes == {"same", "refused"}


# TIFF ---------------------------------------------------------------------

_TIFF_TYPES = {1: "B", 3: "H", 4: "I", 6: "b", 16: "Q"}


def _packbits(data: bytes) -> bytes:
    out, at = bytearray(), 0
    while at < len(data):
        run = 1
        while at + run < len(data) and data[at + run] == data[at] and run < 128:
            run += 1
        if run > 1:
            out += bytes([257 - run, data[at]])
        else:
            run = min(len(data) - at, 128)
            out += bytes([run - 1]) + data[at : at + run]
        at += run
    return bytes(out)


def _tiff(
    chunks: list[bytes],
    tags: dict[int, tuple[int, list[int]]],
    *,
    big: bool = False,
    tiled: bool = False,
) -> bytes:
    """A TIFF of already compressed strips or tiles, with any tags; the
    offsets and byte counts are added here unless given."""
    order = ">" if big else "<"
    tags = dict(tags)
    offsets_tag, counts_tag = (324, 325) if tiled else (273, 279)
    tags.setdefault(counts_tag, (4, [len(c) for c in chunks]))
    given_offsets = tags.get(offsets_tag)

    def directory(offsets: list[int]) -> tuple[bytes, int]:
        tags[offsets_tag] = given_offsets or (4, offsets)
        entries = sorted(tags.items())
        extra_at = 8 + 2 + 12 * len(entries) + 4
        ifd, extra = bytearray(struct.pack(order + "H", len(entries))), bytearray()
        for tag, (kind, values) in entries:
            payload = (
                values
                if isinstance(values, bytes)
                else b"".join(struct.pack(order + _TIFF_TYPES[kind], v) for v in values)
            )
            if len(payload) <= 4:
                ifd += struct.pack(
                    order + "HHI", tag, kind, len(values)
                ) + payload.ljust(4, b"\0")
            else:
                ifd += struct.pack(
                    order + "HHII", tag, kind, len(values), extra_at + len(extra)
                )
                extra += payload + b"\0" * (len(payload) % 2)
        ifd += struct.pack(order + "I", 0)
        return bytes(ifd + extra), extra_at + len(extra)

    _, data_at = directory([0] * len(chunks))
    starts = itertools.accumulate((len(c) for c in chunks[:-1]), initial=0)
    offsets = [data_at + start for start in starts] if chunks else []
    ifd, _ = directory(offsets)
    head = (b"MM\0\x2a" if big else b"II\x2a\0") + struct.pack(order + "I", 8)
    return head + ifd + b"".join(chunks)


def _libtiff_strip(raw: bytes, width: int, height: int, compression: str) -> bytes:
    """The one strip libtiff's writer makes of an 8-bit RGB picture."""
    out = io.BytesIO()
    Image.frombytes("RGB", (width, height), raw).save(
        out, "TIFF", compression=compression, tiffinfo={278: height}
    )
    with Image.open(out) as picture:
        (offset,), (count,) = picture.tag_v2[273], picture.tag_v2[279]
    return out.getvalue()[offset : offset + count]


# photometric, bits per sample, extra samples, sample format, fill order
_LAYOUTS = [
    (0, [1], None, None, 1), (1, [1], None, None, 2), (0, [4], None, None, 2), (1, [2], None, None, 1),
    (0, [8], None, None, 1), (1, [8], None, None, 2), (1, [8], None, [2], 1), (1, [16], None, None, 1),
    (1, [16], None, None, 2), (0, [16], None, None, 1), (1, [8, 8], [0], None, 1), (1, [8, 8], [2], None, 1),
    (1, [8, 8], [1], None, 1), (2, [8] * 3, None, None, 1), (2, [8] * 3, None, None, 2), (2, [8] * 4, None, None, 1),
    (2, [8] * 4, [0], None, 1), (2, [8] * 4, [1], None, 1), (2, [8] * 4, [2], None, 1), (2, [8] * 5, [1, 0], None, 1),
    (2, [8] * 6, [2, 0, 0], None, 1), (2, [16] * 3, None, None, 1), (2, [16] * 4, [1], None, 1),
    (3, [1], None, None, 1), (3, [2], None, None, 2), (3, [4], None, None, 1), (3, [8], None, None, 1),
    (3, [8], None, None, 2), (3, [8, 8], [2], None, 1), (5, [8] * 4, None, None, 1), (5, [8] * 5, [0], None, 1),
    (5, [16] * 4, None, None, 1), (6, [8], None, None, 1), (1, [32], None, [3], 1),
]  # fmt: skip


def _handmade_tiff(r: random.Random) -> bytes:
    """Strips or tiles in every layout Pillow reads, in either byte order,
    raw, PackBits or Deflate, with or without the horizontal predictor and
    an orientation."""
    photometric, bits, extra, sample_format, fill = r.choice(_LAYOUTS)
    width, height = r.randint(1, 50), r.randint(1, 50)
    row_bytes = (width * sum(bits) + 7) // 8
    method = r.choice([1, 1, 8, 32773])
    tags = {256: (4, [width]), 257: (4, [height]), 258: (3, bits), 259: (3, [method])}
    tags |= {262: (3, [photometric]), 277: (3, [len(bits)])}
    for tag, value in ((338, extra), (339, sample_format)):
        if value is not None:
            tags[tag] = (3, value)
    if fill != 1:
        tags[266] = (3, [fill])
    if method != 1 and min(bits) >= 8 and r.random() < 0.3:
        tags[317] = (3, [2])
    if photometric == 3:
        tags[320] = (3, [r.randrange(65536) for _ in range(3 << bits[0])])
    if r.random() < 0.2:
        tags[274] = (3, [r.randint(1, 8)])
    rng = np.random.default_rng(r.randrange(1 << 30))
    tiled = r.random() < 0.25
    if tiled:
        tile_width, tile_height = r.choice([16, 32, 48]), r.choice([16, 32])
        tags |= {322: (4, [tile_width]), 323: (4, [tile_height])}
        size = (tile_width * sum(bits) + 7) // 8 * tile_height
        count = -(-width // tile_width) * -(-height // tile_height)
        chunks = [
            rng.integers(0, 256, size, dtype=np.uint8).tobytes() for _ in range(count)
        ]
    else:
        rows = r.choice([height, r.randint(1, height), 2**32 - 1])
        tags[278] = (4, [rows])
        rows = min(rows, height)
        chunks = [
            rng.integers(
                0, 256, row_bytes * min(rows, height - y), dtype=np.uint8
            ).tobytes()
            for y in range(0, height, rows)
        ]
    if method == 8:
        chunks = [zlib.compress(c) for c in chunks]
    elif method == 32773:
        chunks = [_packbits(c) for c in chunks]
    return _tiff(chunks, tags, big=r.random() < 0.4, tiled=tiled)


def _pillow_tiff(r: random.Random) -> bytes:
    """What Pillow's writer makes: libtiff's LZW, Deflate, PackBits and JPEG,
    and raw strips, in Pillow's own modes."""
    picture = _noise(r, r.randint(1, 90), r.randint(1, 90))
    mode = r.choice(["1", "L", "LA", "P", "RGB", "RGBA", "CMYK", "I;16", "RGBX"])
    if mode == "P":
        picture = picture.quantize(r.randint(2, 256))
    elif mode == "I;16":
        rng = np.random.default_rng(r.randrange(1 << 30))
        picture = Image.fromarray(
            rng.integers(0, 600, picture.size[::-1]).astype(np.uint16)
        )
    else:
        picture = picture.convert(mode)
    compressions = ["raw", "tiff_lzw", "tiff_adobe_deflate", "packbits"]
    if mode in ("RGB", "L"):
        compressions += ["jpeg"]
    options = {"compression": r.choice(compressions)}
    if r.random() < 0.3:
        exif = Image.Exif()
        exif[0x0112] = r.randint(1, 8)
        options["exif"] = exif
    if r.random() < 0.2 and options["compression"] != "jpeg":
        # libtiff writes JPEG strips only in multiples of 8 rows.
        options["tiffinfo"] = {278: r.randint(1, picture.height)}
    out = io.BytesIO()
    picture.save(out, "TIFF", **options)
    return out.getvalue()


@pytest.mark.parametrize("seed", range(8))
def test_random_tiffs_decode_to_pillows_bytes(seed):
    r = random.Random(seed)
    outcomes = set()
    lenient = 0
    for n in range(100):
        clean = _handmade_tiff(r) if n % 2 else _pillow_tiff(r)
        data = _damage(r, clean)
        outcome = _assert_same(data, f"tiff {seed}/{n}", damaged=data != clean)
        lenient += outcome == "lenient"
        outcomes.add(outcome)
    assert {"same", "refused"} <= outcomes
    assert lenient <= 2


def _rgb_strip_tiff(
    strip: bytes, width: int, height: int, method: int, **more: tuple[int, list[int]]
) -> bytes:
    tags = {
        256: (4, [width]),
        257: (4, [height]),
        258: (3, [8, 8, 8]),
        259: (3, [method]),
    }
    tags |= {262: (3, [2]), 277: (3, [3]), 278: (4, [height])}
    tags |= {int(tag): value for tag, value in more.items()}
    return _tiff([strip], tags)


@pytest.mark.parametrize("compression", ["tiff_lzw", "tiff_adobe_deflate", "packbits"])
@pytest.mark.parametrize("seed", range(3))
def test_damaged_compressed_strips_open_or_fail_as_libtiff_decides(compression, seed):
    """libtiff stops once a strip is full: bytes after that point, damaged
    or not, are never read. Before it, damage is an error. A Deflate strip
    whose checksum is damaged opens here although zlib sometimes reads the
    checksum and refuses it."""
    method = {"tiff_lzw": 5, "tiff_adobe_deflate": 8, "packbits": 32773}[compression]
    r = random.Random(seed)
    outcomes = []
    for n in range(120):
        width, height = r.randint(1, 60), r.randint(1, 60)
        rng = np.random.default_rng(r.randrange(1 << 30))
        raw = (rng.integers(0, 4, width * height * 3, dtype=np.uint8) * 60).tobytes()
        strip = bytearray(_libtiff_strip(raw, width, height, compression))
        damage = r.choice(["change", "cut", "append"])
        if damage == "change":
            strip[r.randrange(len(strip))] = r.randrange(256)
        elif damage == "cut":
            strip = strip[: r.randrange(1, len(strip))]
        else:
            strip += bytes(r.randrange(256) for _ in range(r.randint(1, 20)))
        outcomes.append(
            _assert_same(
                _rgb_strip_tiff(bytes(strip), width, height, method),
                f"{compression} {n}",
                damaged=compression == "tiff_adobe_deflate",
            )
        )
    assert {"same", "refused"} <= set(outcomes)
    assert outcomes.count("lenient") <= 2


def _old_style_lzw(data: bytes) -> bytes:
    """LZW as TIFF writers before 1992 wrote it: LSB first, widening a code
    later than the current form."""
    table = {bytes([i]): i for i in range(256)}
    following, bits, held, count, out = 258, 9, 0, 0, bytearray()

    def put(code: int) -> None:
        nonlocal held, count
        held |= code << count
        count += bits
        while count >= 8:
            out.append(held & 255)
            held >>= 8
            count -= 8

    put(256)
    word = b""
    for byte in data:
        longer = word + bytes([byte])
        if longer in table:
            word = longer
            continue
        put(table[word])
        table[longer] = following
        following += 1
        if following > 1 << bits and bits < 12:
            bits += 1
        if following >= 4094:
            put(256)
            table, following, bits = {bytes([i]): i for i in range(256)}, 258, 9
        word = bytes([byte])
    put(table[word])
    put(257)
    return bytes(out + (bytes([held & 255]) if count else b""))


@pytest.mark.parametrize("size", [(3, 2), (200, 150)], ids=["small", "fills-the-table"])
def test_old_style_lzw_decodes_as_libtiff_does(size):
    width, height = size
    raw = (
        np.random.default_rng(0)
        .integers(0, 256, width * height * 3, dtype=np.uint8)
        .tobytes()
    )
    assert (
        _assert_same(_rgb_strip_tiff(_old_style_lzw(raw), width, height, 5), "old LZW")
        == "same"
    )


def test_a_strip_without_a_byte_count_runs_to_the_end_of_the_file():
    """libtiff estimates a single strip's missing byte count."""
    raw = bytes(range(256)) * 3
    strip = _libtiff_strip(raw, 16, 16, "tiff_lzw")
    data = _rgb_strip_tiff(strip, 16, 16, 5)
    without = data.replace(
        struct.pack("<HHII", 279, 4, 1, len(strip)), struct.pack("<HHII", 279, 4, 1, 0)
    )
    assert without != data
    assert _assert_same(without, "byte count 0") == "same"


@pytest.mark.parametrize("orientation", range(1, 9))
def test_a_raw_tiff_pillow_maps_into_memory_turns_as_in_pillow(orientation):
    """For an uncompressed one-strip picture whose raw mode is its mode,
    Pillow maps the file at the picture's size after turning, so for
    orientations 5 to 8 the rows are read at the other side's length."""
    rng = np.random.default_rng(orientation)
    pixels = rng.integers(0, 256, (7, 12, 4), dtype=np.uint8)
    exif = Image.Exif()
    exif[0x0112] = orientation
    out = io.BytesIO()
    Image.fromarray(pixels, "CMYK").save(out, "TIFF", exif=exif)
    assert _assert_same(out.getvalue(), f"CMYK orientation {orientation}") == "same"


@pytest.mark.parametrize(
    ("photometric", "bits", "method", "outcome"),
    [
        (3, [4], 1, "refused"),
        (0, [8], 1, "refused"),
        (3, [4], 32773, "same"),
        (1, [16], 1, "same"),
    ],
    ids=["palette-raw", "white-is-zero-raw", "palette-packbits", "16-bit-grey-raw"],
)
def test_reversed_bit_order_opens_where_pillow_has_a_reader(
    photometric, bits, method, outcome
):
    """Pillow has no reader for a few raw layouts with fill order 2; libtiff
    reverses the bits of compressed ones itself."""
    width, height = 8, 4
    raw = bytes(range(width * height * bits[0] // 8))
    tags = {
        256: (4, [width]),
        257: (4, [height]),
        258: (3, bits),
        259: (3, [method]),
        262: (3, [photometric]),
    }
    tags |= {266: (3, [2]), 277: (3, [1]), 278: (4, [height])}
    if photometric == 3:
        tags[320] = (3, [n * 1000 for n in range(3 << bits[0])])
    strip = _packbits(raw) if method == 32773 else raw
    assert (
        _assert_same(_tiff([strip], tags), f"{photometric} {bits} {method}") == outcome
    )


@pytest.mark.parametrize("compression", ["group4", "tiff_ccitt"])
def test_fax_compression_is_refused_by_name(compression):
    out = io.BytesIO()
    Image.new("1", (16, 16), 1).save(out, "TIFF", compression=compression)
    with pytest.raises(ValueError, match=UNSUPPORTED):
        libpixlstash.decode(out.getvalue())


def test_a_single_valued_tag_with_several_values_counts_its_first():
    """Pillow keeps the first of several values of a tag it declares
    single-valued, such as RowsPerStrip; it does not refuse the picture."""
    width, height = 4, 6
    raw = bytes(range(width * height * 3))
    tags = {256: (4, [width]), 257: (4, [height]), 258: (3, [8, 8, 8]), 259: (3, [1])}
    tags |= {262: (3, [2]), 277: (3, [3]), 278: (4, [2, 99, 99])}
    strips = [raw[y * width * 3 : (y + 2) * width * 3] for y in range(0, height, 2)]
    assert _assert_same(_tiff(strips, tags), "RowsPerStrip 2, 99, 99") == "same"


@pytest.mark.parametrize("missing", [1, 2, 4])
def test_a_deflate_strip_cut_inside_its_checksum_opens_as_in_pillow(missing):
    """zlib stops where the input ends once the strip is full, so a checksum
    cut short is never compared."""
    raw = bytes(range(240)) * 3
    strip = _libtiff_strip(raw, 16, 15, "tiff_adobe_deflate")
    data = _rgb_strip_tiff(strip[:-missing], 16, 15, 8)
    assert _assert_same(data, f"{missing} checksum bytes missing") == "same"


def test_a_deflate_strip_with_a_wrong_checksum_is_refused_as_in_pillow():
    raw = bytes(range(240)) * 3
    strip = bytearray(_libtiff_strip(raw, 16, 15, "tiff_adobe_deflate"))
    strip[-1] ^= 1
    assert (
        _assert_same(_rgb_strip_tiff(bytes(strip), 16, 15, 8), "wrong checksum")
        == "refused"
    )


@pytest.mark.parametrize("keep", [0.3, 0.6, 0.9])
def test_a_deflate_strip_cut_in_its_data_is_refused_as_in_pillow(keep):
    """The rest of the strip is not made up: a stream that ends before the
    strip is full is an error, however the missing bits would decode."""
    raw = bytes(range(240)) * 90
    strip = _libtiff_strip(raw, 40, 180, "tiff_adobe_deflate")
    data = _rgb_strip_tiff(strip[: int(len(strip) * keep)], 40, 180, 8)
    assert _assert_same(data, f"{keep} of the strip") == "refused"


_MEASURED = """
import json, resource, sys, time
resource.setrlimit(resource.RLIMIT_AS, (1 << 30, 1 << 30))
import libpixlstash
start = time.monotonic()
try:
    libpixlstash.read(sys.argv[1])
    outcome = "opened"
except (MemoryError, ValueError) as e:
    outcome = f"{type(e).__name__}: {e}"
print(json.dumps({
    "outcome": outcome,
    "seconds": time.monotonic() - start,
    # VmHWM is this process's own peak; ru_maxrss keeps the parent's
    # across exec.
    "peak_mb": next(
        int(line.split()[1]) / 1024
        for line in open("/proc/self/status")
        if line.startswith("VmHWM:")
    ),
}))
"""


def _measured(data: bytes, suffix: str, tmp_path) -> dict:
    """Read ``data`` in a process limited to 1 GiB, and give what came of it,
    with the time it took and the process's peak memory. A failed
    allocation in Rust aborts the process, which no test here could
    survive."""
    path = tmp_path / f"hostile{suffix}"
    path.write_bytes(data)
    result = subprocess.run(
        [sys.executable, "-c", _MEASURED, str(path)],
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1"},
    )
    assert result.returncode == 0, (result.returncode, result.stderr[-2000:])
    return json.loads(result.stdout)


def _rgb_tags(width: int, height: int, compression: int) -> dict:
    return {
        256: (4, [width]),
        257: (4, [height]),
        258: (3, [8, 8, 8]),
        259: (3, [compression]),
        262: (3, [2]),
        277: (3, [3]),
    }


def _jpeg_claiming(width: int, height: int) -> bytes:
    """A 16x16 JPEG whose frame header says it is ``width`` by ``height``."""
    out = io.BytesIO()
    Image.new("RGB", (16, 16), (90, 120, 150)).save(out, "JPEG")
    data = bytearray(out.getvalue())
    at = data.index(b"\xff\xc0")
    data[at + 5 : at + 9] = struct.pack(">HH", height, width)
    return bytes(data)


def _hostile_files() -> dict[str, tuple[bytes, str]]:
    """Small files whose headers declare far more than they hold, each
    found by fuzzing. Each must be refused at once, in little memory."""
    files = {}
    # One tile of 2 GiB on a picture of one pixel.
    tags = _rgb_tags(1, 1, 5) | {322: (4, [46340]), 323: (4, [46340])}
    files["lzw-tile-of-2-gib"] = (
        _tiff([b"\x80\x00\x20\x30"], tags, tiled=True),
        ".tif",
    )
    tags = _rgb_tags(1, 1, 8) | {322: (4, [46340]), 323: (4, [46340])}
    files["deflate-tile-of-2-gib"] = (
        _tiff([zlib.compress(b"\0" * 64)], tags, tiled=True),
        ".tif",
    )
    # Tiles a column wide and 2**24 rows tall, all on one stream. Empty
    # chunks before a chunk share its offset.
    tags = _rgb_tags(256, 1, 8) | {322: (4, [16]), 323: (4, [1 << 24])}
    stream = zlib.compress(b"\0" * 4096)
    tags[325] = (4, [len(stream)] * 16)
    files["tiles-far-taller-than-the-picture"] = (
        _tiff([b""] * 15 + [stream], tags, tiled=True),
        ".tif",
    )
    # The same uncompressed strip, of all but one row, a thousand times.
    width, height = 1024, 512
    strip = bytes(width * (height - 1) * 3)
    tags = _rgb_tags(width, height, 1) | {278: (4, [height - 1])}
    tags[279] = (4, [len(strip)] * 1000)
    files["one-strip-a-thousand-times"] = (_tiff([b""] * 999 + [strip], tags), ".tif")
    # A tile width of 2**45, as an 8-byte value.
    tags = _rgb_tags(1, (1 << 19) + 1, 1) | {322: (16, [1 << 45]), 323: (4, [1])}
    files["an-8-byte-tile-width"] = (_tiff([b"\0" * 3], tags, tiled=True), ".tif")
    # Headers of 8192 x 8192 pictures with no pixels after them.
    files["a-raw-tiff-with-no-strip"] = (
        _tiff([b"\0"], _rgb_tags(8192, 8192, 1)),
        ".tif",
    )
    bmp_header = struct.pack("<IiiHHIIiiII", 40, 8192, 8192, 1, 24, 0, 0, 0, 0, 0, 0)
    files["a-bmp-with-no-rows"] = (
        b"BM" + struct.pack("<IHHI", 54, 0, 0, 54) + bmp_header,
        ".bmp",
    )
    # Four million one-byte strip offsets, all to the same two rows.
    tags = _rgb_tags(1, 3, 1) | {278: (4, [2]), 273: (6, bytes([8]) * (4 << 20))}
    tags[279] = (4, [6])
    files["four-million-one-byte-offsets"] = (_tiff([], tags), ".tif")
    # Just under two million: few enough for the data budget of 256 MiB at
    # 128 bytes an offset, not for the offsets' own limit of 64 MiB.
    many = (2 << 20) - 16
    tags = _rgb_tags(1, 3, 1) | {278: (4, [2]), 273: (6, bytes([8]) * many)}
    tags[279] = (4, [6])
    files["two-million-one-byte-offsets"] = (_tiff([], tags), ".tif")
    # The 2 GiB picture's header, with one compressed strip of three bytes.
    tags = _rgb_tags(16384, 10922, 5)
    files["a-large-picture-with-a-three-byte-strip"] = (
        _tiff([b"\x80\x00\x20"], tags),
        ".tif",
    )
    # Strips of one row that decode, then one that runs past the file's end.
    width, height = 16384, 5000
    stream = zlib.compress(bytes(width * 3))
    tags = _rgb_tags(width, height, 8) | {278: (4, [1])}
    tags[279] = (4, [len(stream)] * (height - 1) + [1 << 30])
    files["a-last-strip-past-the-end-of-the-file"] = (
        _tiff([b""] * (height - 1) + [stream], tags),
        ".tif",
    )
    # A last JPEG strip far taller than the picture's one row.
    tags = {
        256: (4, [16384]),
        257: (4, [1]),
        258: (3, [8, 8, 8]),
        259: (3, [7]),
        262: (3, [6]),
        277: (3, [3]),
    }
    files["a-last-jpeg-strip-far-taller-than-the-picture"] = (
        _tiff([_jpeg_claiming(16384, 10922)], tags),
        ".tif",
    )
    # A JPEG strip whose frame is larger than the 8192 x 8192 picture.
    tags = {
        256: (4, [8192]),
        257: (4, [8192]),
        258: (3, [8, 8, 8]),
        259: (3, [7]),
        262: (3, [6]),
        277: (3, [3]),
        278: (4, [8192]),
    }
    files["a-jpeg-strip-larger-than-its-picture"] = (
        _tiff([_jpeg_claiming(16384, 6000)], tags),
        ".tif",
    )
    return files


_HOSTILE = (
    "a-bmp-with-no-rows",
    "a-jpeg-strip-larger-than-its-picture",
    "a-large-picture-with-a-three-byte-strip",
    "a-last-jpeg-strip-far-taller-than-the-picture",
    "a-last-strip-past-the-end-of-the-file",
    "a-raw-tiff-with-no-strip",
    "an-8-byte-tile-width",
    "deflate-tile-of-2-gib",
    "four-million-one-byte-offsets",
    "lzw-tile-of-2-gib",
    "one-strip-a-thousand-times",
    "tiles-far-taller-than-the-picture",
    "two-million-one-byte-offsets",
)


@functools.cache
def _hostile() -> dict[str, tuple[bytes, str]]:
    files = _hostile_files()
    assert sorted(files) == list(_HOSTILE)
    return files


linux_only = pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason="RLIMIT_AS bounds a process's memory only on Linux",
)


@linux_only
@pytest.mark.parametrize("name", _HOSTILE)
def test_a_file_declaring_far_more_than_it_holds_is_refused_at_once(name, tmp_path):
    data, suffix = _hostile()[name]
    result = _measured(data, suffix, tmp_path)
    assert result["outcome"].startswith("ValueError"), result
    assert result["seconds"] < 5, result
    # The JPEG strip's picture is a size Pillow opens, so its 192 MiB of
    # pixels is allocated before the strip is read, as Pillow allocates it.
    limit = 260 if name == "a-jpeg-strip-larger-than-its-picture" else 120
    assert result["peak_mb"] < limit, result


@linux_only
@pytest.mark.parametrize("tag", [259, 258, 274])
def test_a_tag_with_millions_of_values_costs_no_memory(tag, tmp_path):
    """Pillow keeps the first value of a tag it declares single-valued, or
    reads the few it needs. Sixteen million one-byte values must not become
    sixteen million numbers first."""
    values = bytes([1 if tag != 258 else 8]) * (16 << 20)
    tags = _rgb_tags(1, 1, 1) | {tag: (6, values)}
    data = _tiff([b"\x10\x20\x30"], tags)
    result = _measured(data, ".tif", tmp_path)
    assert result["seconds"] < 5, result
    assert result["peak_mb"] < 80, result
    if tag == 258:
        # BitsPerSample is a list: past a million values it is refused.
        assert result["outcome"].startswith("ValueError"), result
    else:
        assert result["outcome"] == "opened", result


def test_one_row_strips_on_a_tall_narrow_picture_open_as_in_pillow():
    """The limit on strip offsets must leave a picture Pillow opens alone:
    300,000 one-row strips of a picture four pixels wide."""
    width, height = 4, 300_000
    row = bytes([10, 80, 160, 240])
    tags = {
        256: (4, [width]),
        257: (4, [height]),
        258: (3, [8]),
        259: (3, [1]),
        262: (3, [1]),
        278: (4, [1]),
        279: (4, [width] * height),
    }
    data = _tiff([b""] * (height - 1) + [row], tags)
    assert _assert_same(data, "one-row strips") == "same"
