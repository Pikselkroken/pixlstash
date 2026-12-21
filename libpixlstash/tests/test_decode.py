"""libpixlstash decodes pictures to the bytes Pillow gives.

The backend opens a picture with Pillow, calls ``convert("RGB")``, and for
most tasks turns it upright with ``exif_transposed``. Every stored vector and
tag came from those bytes, so the comparison is exact.

The pictures are made here, at random but from fixed seeds, in every mode and
encoder setting Pillow writes: JPEG in RGB, grey and CMYK with each chroma
subsampling, progressive and with restart markers; PNG in every mode,
interlaced, with 16-bit samples and palette transparency; WebP lossy and
lossless, with and without alpha. The orientation cases put random, often
broken, EXIF blocks and XMP in each of the places Pillow reads them from.
"""

import io
import os
import random
import struct
import subprocess
import sys
import warnings
import zlib

import libpixlstash
import numpy as np
import pytest
from PIL import Image, PngImagePlugin

from pixlstash.utils.image_processing.orientation import exif_transposed


def _photo(rng: np.random.Generator, r: random.Random, width: int, height: int):
    """Gradients, noise of a random strength and one flat block: what JPEG's
    chroma subsampling and the PNG filters treat differently."""
    y, x = np.mgrid[0:height, 0:width].astype(np.float32)
    base = np.stack(
        [x * 255 / max(width, 1), y * 255 / max(height, 1), (x * y) % 256], -1
    )
    base += rng.normal(0, r.choice([0, 5, 30, 80]), base.shape)
    if width > 4 and height > 4:
        x0, y0 = r.randrange(width // 2), r.randrange(height // 2)
        base[y0 : y0 + height // 3, x0 : x0 + width // 3] = rng.integers(0, 256, 3)
    return Image.fromarray(np.clip(base, 0, 255).astype(np.uint8))


def _encode(rng: np.random.Generator, r: random.Random) -> tuple[str, bytes]:
    """One random picture, encoded as Pillow would write it."""
    picture = _photo(rng, r, r.randint(1, 400), r.randint(1, 400))
    out = io.BytesIO()
    kind = r.choice(["jpeg", "jpeg", "png", "png", "webp"])
    if kind == "jpeg":
        mode = r.choice(["RGB"] * 4 + ["L", "CMYK"])
        options = {
            "quality": r.randint(1, 100),
            "progressive": r.random() < 0.4,
        }
        if mode == "RGB":
            options["subsampling"] = r.choice([0, 1, 2])
        elif r.random() < 0.3:
            options["restart_marker_blocks"] = r.randint(1, 20)
        picture.convert(mode).save(out, "JPEG", **options)
        name = f"jpeg {mode} {options}"
    elif kind == "png":
        mode = r.choice(["RGB", "RGBA", "L", "LA", "P", "1", "P+tRNS", "I;16"])
        if mode == "P+tRNS":
            picture.convert("P").save(out, "PNG", transparency=3)
        elif mode == "I;16":
            grey = np.asarray(picture.convert("L")).astype(np.uint16)
            Image.fromarray(grey * r.choice([1, 257])).save(out, "PNG")
        else:
            picture.convert(mode).save(out, "PNG", interlace=r.random() < 0.3)
        name = f"png {mode}"
    else:
        mode = r.choice(["RGB", "RGBA"])
        picture = picture.convert(mode)
        if mode == "RGBA":
            pixels = np.asarray(picture).copy()
            pixels[..., 3] = rng.integers(0, 256, pixels.shape[:2])
            picture = Image.fromarray(pixels)
        lossless = r.random() < 0.3
        picture.save(out, "WEBP", lossless=lossless, quality=r.randint(1, 100))
        name = f"webp {mode} lossless={lossless}"
    return name, out.getvalue()


def _pillow_rgb(data: bytes) -> np.ndarray:
    with Image.open(io.BytesIO(data)) as picture:
        return np.asarray(picture.convert("RGB"))


@pytest.mark.parametrize("seed", range(8))
def test_random_pictures_decode_to_pillows_bytes(seed):
    rng = np.random.default_rng(seed)
    r = random.Random(seed)
    for _ in range(40):
        name, data = _encode(rng, r)
        pixels, orientation = libpixlstash.decode(data)
        np.testing.assert_array_equal(pixels, _pillow_rgb(data), err_msg=name)
        assert orientation == 1, name


def _tiff_block(r: random.Random) -> bytes:
    """An EXIF block with up to four entries of random tags, types and
    counts, sometimes cut short, with a bad header or a flipped byte."""
    big = r.random() < 0.5
    e = ">" if big else "<"
    formats = {1: "B", 2: "B", 3: "H", 4: "L", 5: "LL", 6: "b", 7: "B", 8: "h"}
    formats.update({9: "l", 10: "ll", 11: "f", 12: "d"})
    entries = []
    for _ in range(r.randint(0, 4)):
        tag = r.choice([0x0112, 0x0112, 0x010F])
        kind = r.choice([*formats, 3, 3, 3, 99])
        count = r.choice([1, 1, 1, 2, 0])
        value = r.choice([0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 65535])
        fmt = formats.get(kind, "H")
        packed = b""
        for _ in range(count):
            if fmt in ("LL", "ll"):
                packed += struct.pack(e + fmt, value * 2, r.choice([1, 2, 0]))
            elif fmt in ("f", "d"):
                packed += struct.pack(e + fmt, value + r.choice([0, 0, 0.5]))
            elif fmt in ("b", "B"):
                packed += struct.pack(e + fmt, value % 128)
            elif fmt == "h":
                packed += struct.pack(e + fmt, value % 30000)
            else:
                packed += struct.pack(e + fmt, value)
        entries.append((tag, kind, count, packed))
    header = (b"MM\x00\x2a" if big else b"II\x2a\x00") + struct.pack(e + "L", 8)
    ifd = struct.pack(e + "H", len(entries))
    extra = b""
    extra_at = 8 + 2 + 12 * len(entries) + 4
    for tag, kind, count, packed in entries:
        if len(packed) <= 4:
            ifd += struct.pack(e + "HHL", tag, kind, count) + packed.ljust(4, b"\0")
        else:
            ifd += struct.pack(e + "HHLL", tag, kind, count, extra_at + len(extra))
            extra += packed
    block = header + ifd + struct.pack(e + "L", 0) + extra
    damage = r.random()
    if damage < 0.1:
        block = block[: r.randint(0, len(block))]
    elif damage < 0.15:
        block = b"XX" + block[2:]
    elif damage < 0.25:
        flipped = bytearray(block)
        flipped[r.randrange(len(flipped))] = r.randrange(256)
        block = bytes(flipped)
    return (b"Exif\x00\x00" if r.random() < 0.7 else b"") + block


def _xmp(r: random.Random) -> bytes:
    digit = r.choice("0123456789")
    return r.choice(
        [
            f'<x:xmpmeta><rdf:Description tiff:Orientation="{digit}"/></x:xmpmeta>',
            f"<tiff:Orientation>{digit}</tiff:Orientation>",
            "<nothing/>",
            f'tiff:Orientation= "{digit}"',
        ]
    ).encode()


def _with_metadata(r: random.Random) -> tuple[str, bytes]:
    """A small picture with no symmetry, so each orientation gives other
    bytes, carrying random EXIF and XMP where its format keeps them."""
    y, x = np.mgrid[0:23, 0:37]
    pixels = np.stack([x * 7, y * 11, (x * 3 + y * 5) % 256], -1).astype(np.uint8)
    picture = Image.fromarray(pixels)
    exif = _tiff_block(r) if r.random() < 0.85 else None
    xmp = _xmp(r) if r.random() < 0.5 else None
    out = io.BytesIO()
    kind = r.choice(["jpeg", "png", "webp"])
    if kind == "jpeg":
        options = {}
        if exif is not None:
            options["exif"] = exif if exif.startswith(b"Exif") else b"Exif\0\0" + exif
        if xmp is not None:
            options["xmp"] = xmp
        picture.save(out, "JPEG", quality=95, **options)
    elif kind == "webp":
        options = {"exif": exif} if exif is not None else {}
        if xmp is not None:
            options["xmp"] = xmp
        picture.save(out, "WEBP", lossless=True, **options)
    else:
        info = PngImagePlugin.PngInfo()
        options = {}
        where = r.choice(["eXIf", "raw profile", "none"])
        if exif is not None and where == "eXIf":
            options["exif"] = exif
        if exif is not None and where == "raw profile":
            hexed = exif.hex()
            lines = "\n".join(hexed[i : i + 72] for i in range(0, len(hexed), 72))
            text = f"\nexif\n{len(exif):8d}\n{lines}\n"
            info.add_text("Raw profile type exif", text, zip=r.random() < 0.5)
        if xmp is not None:
            if r.random() < 0.5:
                info.add_itxt("XML:com.adobe.xmp", xmp.decode(), zip=r.random() < 0.5)
            else:
                info.add_text("XML:com.adobe.xmp", xmp.decode(), zip=r.random() < 0.5)
        picture.save(out, "PNG", pnginfo=info, **options)
    return f"{kind} exif={exif!r} xmp={xmp!r}", out.getvalue()


@pytest.mark.parametrize("seed", range(6))
def test_orientation_is_the_backends_for_random_and_broken_metadata(seed):
    r = random.Random(1000 + seed)
    turned = 0
    for _ in range(100):
        name, data = _with_metadata(r)
        with warnings.catch_warnings():
            # Pillow warns about the broken blocks this makes on purpose.
            warnings.simplefilter("ignore")
            with Image.open(io.BytesIO(data)) as picture:
                upright = np.asarray(exif_transposed(picture).convert("RGB"))
        pixels, orientation = libpixlstash.decode(data, upright=True)
        np.testing.assert_array_equal(pixels, upright, err_msg=name)
        turned += orientation != 1
    # The cases must turn pictures, or they test nothing.
    assert turned > 10


def test_read_takes_a_path_and_gives_what_decode_gives(tmp_path):
    name, data = _encode(np.random.default_rng(1), random.Random(1))
    path = tmp_path / "picture"
    path.write_bytes(data)
    pixels, orientation = libpixlstash.read(path)
    expected, expected_orientation = libpixlstash.decode(data)
    np.testing.assert_array_equal(pixels, expected, err_msg=name)
    assert orientation == expected_orientation


def test_a_missing_file_is_an_os_error(tmp_path):
    with pytest.raises(FileNotFoundError):
        libpixlstash.read(tmp_path / "missing.jpg")


def _jpeg_and_png() -> tuple[bytes, bytes]:
    picture = _photo(np.random.default_rng(5), random.Random(5), 160, 120)
    jpeg, png = io.BytesIO(), io.BytesIO()
    picture.save(jpeg, "JPEG", quality=90)
    picture.save(png, "PNG")
    return jpeg.getvalue(), png.getvalue()


@pytest.mark.parametrize("kind", ["jpeg", "png"])
@pytest.mark.parametrize("keep", [0.25, 0.5, 0.9])
def test_a_truncated_picture_is_refused_as_pillow_refuses_it(kind, keep):
    data = dict(zip(["jpeg", "png"], _jpeg_and_png()))[kind]
    cut = data[: int(len(data) * keep)]
    with pytest.raises(OSError):
        _pillow_rgb(cut)
    with pytest.raises(ValueError):
        libpixlstash.decode(cut)


@pytest.mark.parametrize("missing", [4, 12, 20])
def test_a_png_cut_after_its_last_row_opens_as_in_pillow(missing):
    """Pillow stops reading once every row is filled, so an interrupted
    download that lost only the checksums and the end chunk still opens."""
    cut = _jpeg_and_png()[1][:-missing]
    pixels, _ = libpixlstash.decode(cut)
    np.testing.assert_array_equal(pixels, _pillow_rgb(cut))


def test_damaged_pixel_data_in_a_png_is_refused():
    png = bytearray(_jpeg_and_png()[1])
    png[png.index(b"IDAT") + 200] ^= 0x10
    with pytest.raises(ValueError, match="CRC"):
        libpixlstash.decode(bytes(png))


def test_a_jpeg_with_damaged_scan_data_opens_as_in_pillow():
    """libjpeg-turbo carries on past damaged scan data, and Pillow ignores
    its warning. zune-jpeg's strict mode refuses such a file, so a complete
    file is decoded again leniently. The pixels near the damage may differ
    from libjpeg-turbo's; that is a known limit."""
    jpeg = bytearray(_jpeg_and_png()[0])
    scan = jpeg.index(b"\xff\xda")
    opened = 0
    for at in range(scan + 400, len(jpeg) - 2, 97):
        damaged = bytearray(jpeg)
        damaged[at] ^= 0x04
        try:
            _pillow_rgb(bytes(damaged))
        except OSError:
            continue
        pixels, _ = libpixlstash.decode(bytes(damaged))
        assert pixels.shape == (120, 160, 3)
        opened += 1
    assert opened > 5


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"GIF89a\x01\x00\x01\x00",
        b"\x89PNG\r\n\x1a\n",
        b"\xff\xd8\xff",
        b"RIFF\0\0\0\0WEBPVP8 ",
    ],
    ids=["empty", "gif", "png-signature-only", "jpeg-soi-only", "webp-header-only"],
)
def test_other_or_empty_files_are_value_errors(data):
    with pytest.raises(ValueError):
        libpixlstash.decode(data)


def test_a_picture_over_pillows_pixel_limit_is_refused_from_its_header():
    """Pillow refuses more than twice MAX_IMAGE_PIXELS as a decompression
    bomb. The header alone says so, before any pixel memory is taken."""
    header = io.BytesIO()
    Image.new("L", (1, 1)).save(header, "PNG")
    data = bytearray(header.getvalue())
    ihdr = data.index(b"IHDR")
    data[ihdr + 4 : ihdr + 12] = struct.pack(">II", 20_000, 20_000)
    data[ihdr + 17 : ihdr + 21] = struct.pack(">I", zlib.crc32(data[ihdr : ihdr + 17]))
    with pytest.raises(ValueError, match="cannot be made"):
        libpixlstash.decode(bytes(data))


def _chunk(kind: bytes, body: bytes) -> bytes:
    return (
        struct.pack(">I", len(body))
        + kind
        + body
        + struct.pack(">I", zlib.crc32(kind + body))
    )


def _png(width: int, height: int, depth: int, colour: int, extra: bytes, idat: bytes):
    """A PNG with ``extra`` chunks between its header and its pixel data."""
    header = struct.pack(">IIBBBBB", width, height, depth, colour, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", header)
        + extra
        + _chunk(b"IDAT", idat)
        + _chunk(b"IEND", b"")
    )


def _zeros_zlib(size: int) -> bytes:
    """A zlib stream of ``size`` zero bytes, made without compressing them
    all: a block flushed with Z_FULL_FLUSH does not refer back, so the same
    bytes can be repeated."""
    piece = 1 << 20
    assert size % piece == 0
    deflate = zlib.compressobj(9, zlib.DEFLATED, -15)
    zeros = bytes(piece)
    block = deflate.compress(zeros) + deflate.flush(zlib.Z_FULL_FLUSH)
    assert deflate.compress(zeros) + deflate.flush(zlib.Z_FULL_FLUSH) == block
    adler = 1
    for _ in range(size // piece):
        adler = zlib.adler32(zeros, adler)
    return (
        b"\x78\xda"
        + block * (size // piece)
        + deflate.flush()
        + struct.pack(">I", adler)
    )


_ONE_PIXEL = zlib.compress(b"\0\x10\x20\x30")

_UNDER_A_MEMORY_LIMIT = """
import resource, sys
resource.setrlimit(resource.RLIMIT_AS, (1 << 30, 1 << 30))
import libpixlstash
try:
    image, _ = libpixlstash.read(sys.argv[1])
    print("decoded", image.shape)
except (MemoryError, ValueError) as e:
    print(type(e).__name__, e)
"""


def _decode_under_a_memory_limit(path) -> str:
    """Decode ``path`` in a process limited to 1 GiB of address space. A
    failed allocation in Rust aborts the process, which no test in this one
    could survive."""
    result = subprocess.run(
        [sys.executable, "-c", _UNDER_A_MEMORY_LIMIT, str(path)],
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1"},
    )
    assert result.returncode == 0, (result.returncode, result.stderr[-2000:])
    return result.stdout.strip()


linux_only = pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason="RLIMIT_AS bounds a process's memory only on Linux",
)


@linux_only
def test_an_icc_profile_bomb_is_refused_without_unpacking_it(tmp_path):
    """Pillow refuses an ICC profile that inflates past 1 MiB, and stops
    there. One that inflates to 3 GiB from a 3 MB file must be refused the
    same way, not unpacked first."""
    profile = b"bomb\0\0" + _zeros_zlib(3 << 30)
    path = tmp_path / "iccp.png"
    path.write_bytes(_png(1, 1, 8, 2, _chunk(b"iCCP", profile), _ONE_PIXEL))
    with pytest.raises(ValueError):
        _pillow_rgb(path.read_bytes())
    assert _decode_under_a_memory_limit(path).startswith("ValueError")


@pytest.mark.parametrize(
    "profile",
    [
        b"icc\0\0" + zlib.compress(bytes(1 << 20)),
        b"icc\0\0not zlib",
        b"\0\0" + zlib.compress(b"no name"),
    ],
    ids=["one-mebibyte", "damaged", "no-name"],
)
def test_an_icc_profile_pillow_accepts_opens(profile):
    data = _png(1, 1, 8, 2, _chunk(b"iCCP", profile), _ONE_PIXEL)
    np.testing.assert_array_equal(libpixlstash.decode(data)[0], _pillow_rgb(data))


@pytest.mark.parametrize(
    "profile",
    [
        b"icc\0\0" + zlib.compress(bytes((1 << 20) + 1)),
        b"icc\0\1" + zlib.compress(b"x"),
        b"",
    ],
    ids=["over-a-mebibyte", "unknown-method", "empty"],
)
def test_an_icc_profile_pillow_refuses_is_refused(profile):
    data = _png(1, 1, 8, 2, _chunk(b"iCCP", profile), _ONE_PIXEL)
    # Pillow's SyntaxError reaches the caller as UnidentifiedImageError.
    with pytest.raises((ValueError, OSError)):
        _pillow_rgb(data)
    with pytest.raises(ValueError, match="ICC|iCCP"):
        libpixlstash.decode(data)


@linux_only
def test_a_picture_too_large_for_memory_is_a_memory_error(tmp_path):
    """A 16-bit RGBA PNG under Pillow's pixel limit takes 1.4 GB to unpack,
    from a 1.4 MB file. Out of memory, that is a MemoryError, not an abort."""
    width = height = 13_312
    rows = height * (1 + width * 8)
    rows -= rows % (1 << 20)  # the file ends early; the memory runs out first
    path = tmp_path / "wide.png"
    path.write_bytes(_png(width, height, 16, 6, b"", _zeros_zlib(rows)))
    assert _decode_under_a_memory_limit(path).startswith("MemoryError")


def _text_png(chunks: list[bytes]) -> bytes:
    return _png(1, 1, 8, 0, b"".join(chunks), zlib.compress(b"\0\x80"))


def test_text_over_pillows_total_is_refused_as_pillow_refuses_it():
    """Pillow refuses a PNG whose text chunks hold more than 64 MiB in all,
    counting each chunk after it is inflated."""
    inflated = zlib.compress(b"a" * ((1 << 20) - 1))
    under = _text_png([_chunk(b"zTXt", b"k%d\0\0" % i + inflated) for i in range(60)])
    over = _text_png([_chunk(b"zTXt", b"k%d\0\0" % i + inflated) for i in range(66)])
    np.testing.assert_array_equal(libpixlstash.decode(under)[0], _pillow_rgb(under))
    with pytest.raises(ValueError, match="Too much memory"):
        _pillow_rgb(over)
    with pytest.raises(ValueError, match="text chunks"):
        libpixlstash.decode(over)


def test_international_text_counts_characters_as_pillow_does():
    """Pillow counts an iTXt value's characters, not its UTF-8 bytes: 72 MiB
    of two-byte characters is 36 Mi characters, under the total."""
    value = "é".encode() * (12 << 20)
    data = _text_png([_chunk(b"iTXt", b"k%d\0\0\0\0\0" % i + value) for i in range(3)])
    np.testing.assert_array_equal(libpixlstash.decode(data)[0], _pillow_rgb(data))


def test_read_refuses_what_is_not_a_regular_file(tmp_path):
    with pytest.raises(OSError, match="not a regular file"):
        libpixlstash.read(tmp_path)
    if os.path.exists("/dev/zero"):
        with pytest.raises(OSError, match="not a regular file"):
            libpixlstash.read("/dev/zero")


def test_read_refuses_a_file_over_a_gibibyte(tmp_path):
    """A huge file is refused before it is read; this one is sparse, so it
    takes no disk."""
    path = tmp_path / "huge.jpg"
    with open(path, "wb") as f:
        f.write(b"\xff\xd8\xff")
        f.truncate((1 << 30) + 1)
    with pytest.raises(OSError, match="larger than"):
        libpixlstash.read(path)


def _too_large_ztxt(i: int, damaged: bool = False) -> bytes:
    """A zTXt chunk that unpacks past Pillow's 1 MiB, or with a damaged
    checksum after unpacking 1 MiB."""
    if damaged:
        packed = bytearray(zlib.compress(b"a" * (1 << 20)))
        packed[-1] ^= 0xFF
        return _chunk(b"zTXt", b"k%d\0\0" % i + bytes(packed))
    return _chunk(b"zTXt", b"k%d\0\0" % i + zlib.compress(b"a" * ((1 << 20) + 1)))


@pytest.mark.parametrize("damaged", [False, True], ids=["too-large", "bad-checksum"])
def test_unpacking_work_is_bounded_even_for_chunks_that_give_no_text(damaged):
    """Chunks skipped for size, or damaged, add no text but still cost their
    unpacking. A file can hold thousands; past 128 MiB of work it is
    refused."""
    some = _text_png([_too_large_ztxt(i, damaged) for i in range(100)])
    many = _text_png([_too_large_ztxt(i, damaged) for i in range(140)])
    libpixlstash.decode(some)
    with pytest.raises(ValueError, match="inflate"):
        libpixlstash.decode(many)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="named pipes are POSIX")
def test_read_refuses_a_named_pipe_without_waiting_on_it(tmp_path):
    """Opening a named pipe waits for a writer, so it is checked first. In a
    child process, so a regression fails here instead of hanging the run."""
    pipe = tmp_path / "pipe.jpg"
    os.mkfifo(pipe)
    script = (
        "import sys, libpixlstash\n"
        "try:\n    libpixlstash.read(sys.argv[1])\n"
        "except OSError as e:\n    print(e)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script, str(pipe)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert "not a regular file" in result.stdout, result.stderr


_DECODE_WITH_A_LIMIT = """
import resource, sys
import numpy  # loaded already in the server
limit = int(sys.argv[2]) << 20
resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
import libpixlstash
try:
    image, _ = libpixlstash.read(sys.argv[1], upright=sys.argv[3] == "upright")
    print("decoded", image.shape)
except (MemoryError, ValueError) as e:
    print(type(e).__name__, e)
"""


def _riff_chunk(kind: bytes, data: bytes) -> bytes:
    return kind + struct.pack("<I", len(data)) + data + b"\0" * (len(data) & 1)


def _webp_with_a_larger_vp8_frame(*, animated=False, past_the_end=False) -> bytes:
    """An extended WebP with a 1x1 canvas whose VP8 frame header says
    16383x16383, as a still picture or as an animation's frame. libwebp,
    and so Pillow, refuse it. With ``past_the_end`` the chunk that holds the
    frame says it runs far past the end of the file, which ``image-webp``
    reads all the same."""
    partition = bytes(64)
    tag = struct.pack("<I", (1 << 4) | (len(partition) << 5))[:3]
    vp8 = tag + b"\x9d\x01\x2a" + struct.pack("<HH", 16383, 16383) + partition * 2
    one_pixel = (0).to_bytes(3, "little") * 2
    huge = 0x7FFFFFF0
    if animated:
        frame = one_pixel * 2 + (100).to_bytes(3, "little") + bytes(1)
        last = _riff_chunk(b"ANMF", frame + _riff_chunk(b"VP8 ", vp8))
        flags = 0x02
        head = _riff_chunk(b"ANIM", bytes(6))
    else:
        last = _riff_chunk(b"VP8 ", vp8)
        flags = 0
        head = b""
    if past_the_end:
        last = last[:4] + struct.pack("<I", huge) + last[8:]
    vp8x = bytes([flags, 0, 0, 0]) + one_pixel
    body = b"WEBP" + _riff_chunk(b"VP8X", vp8x) + head + last
    size = huge if past_the_end else len(body)
    return b"RIFF" + struct.pack("<I", size) + body


def _multi_scan_jpeg(width: int, height: int) -> bytes:
    """A baseline JPEG whose three components come in three scans, as
    ``cjpeg -scans`` can write. Every block is flat grey."""

    def segment(marker: int, payload: bytes) -> bytes:
        return bytes([0xFF, marker]) + struct.pack(">H", len(payload) + 2) + payload

    components = bytes([3, 1, 0x11, 0, 2, 0x11, 0, 3, 0x11, 0])
    dc_counts = [0, 1, 5, 1, 1, 1, 1, 1, 1, 0, 0, 0, 0, 0, 0, 0]
    ac_counts = [0, 2, 1, 3, 3, 2, 4, 3, 5, 5, 4, 4, 0, 0, 1, 0x7D]
    ac_symbols = bytes.fromhex(
        "01020300041105122131410613516107227114328191a1082342b1c11552d1f024"
        "33627282090a161718191a25262728292a3435363738393a434445464748494a53"
        "5455565758595a636465666768696a737475767778797a838485868788898a9293"
        "9495969798999aa2a3a4a5a6a7a8a9aab2b3b4b5b6b7b8b9bac2c3c4c5c6c7c8c9"
        "cad2d3d4d5d6d7d8d9dae1e2e3e4e5e6e7e8e9eaf1f2f3f4f5f6f7f8f9fa"
    )
    out = bytearray(b"\xff\xd8")
    out += segment(0xDB, bytes(1) + bytes([1] * 64))
    out += segment(0xC0, bytes([8]) + struct.pack(">HH", height, width) + components)
    out += segment(0xC4, bytes([0x00] + dc_counts) + bytes(range(12)))
    out += segment(0xC4, bytes([0x10] + ac_counts) + ac_symbols)
    blocks = ((width + 7) // 8) * ((height + 7) // 8)
    # Four blocks of "DC unchanged, end of block" in three bytes.
    scan = b"\x28\xa2\x8a" * (blocks // 4)
    for component in (1, 2, 3):
        out += segment(0xDA, bytes([1, component, 0x00, 0, 63, 0])) + scan
    return bytes(out + b"\xff\xd9")


def _lossless_webp_with_huffman_groups(
    width: int, height: int, groups: int, group_of_block, *, colours: bool = False
) -> bytes:
    """A lossless WebP of 4x4 entropy blocks where block ``b`` (in rows)
    uses Huffman group ``group_of_block(b)``. All ``groups`` groups are in
    the file, used or not. With ``colours``, group ``g`` paints the colour
    :func:`_group_colour` gives and costs nothing to hold. Without, each group
    holds five codes of eleven symbols, which take 1024-entry tables, and
    every pixel is black."""
    bits = []

    def put(value: int, count: int) -> None:  # least significant bit first
        bits.append("".join("1" if value >> i & 1 else "0" for i in range(count)))

    def code(value: int, length: int) -> None:  # a Huffman code, first bit first
        put(int(f"{value:0{length}b}"[::-1], 2), length)

    def canonical(lengths: list[int]) -> dict[int, tuple[int, int]]:
        codes, next_code = {}, 0
        for length in range(1, 16):
            for symbol, symbol_length in enumerate(lengths):
                if symbol_length == length:
                    codes[symbol] = (next_code, length)
                    next_code += 1
            next_code <<= 1
        return codes

    order = [17, 18, 0, 1, 2, 3, 4, 5, 16, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15]
    code_length_lengths = [0] + [3] * 6 + [4] * 4 + [0] * 8
    code_length_codes = canonical(code_length_lengths)
    lengths = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 10]

    def simple(symbol: int) -> None:  # a code of one symbol, read in no bits
        put(1, 1)
        put(0, 1)
        if symbol < 2:
            put(0, 1)
            put(symbol, 1)
        else:
            put(1, 1)
            put(symbol, 8)

    def normal() -> None:  # the eleven-symbol code
        put(0, 1)
        put(14 - 4, 4)
        for i in range(14):
            put(code_length_lengths[order[i]], 3)
        put(1, 1)
        put(1, 3)
        put(len(lengths) - 2, 4)
        for length in lengths:
            code(*code_length_codes[length])

    def bytes_8(alphabet: int) -> None:  # symbols 0 to 255, eight bits each
        put(0, 1)
        put(13 - 4, 4)  # the code-length code holds only length 8
        for i in range(13):
            put(3 if order[i] == 8 else 0, 3)
        if alphabet > 256:
            put(1, 1)  # the lengths stop after symbol 255
            put(3, 3)
            put(256 - 2, 8)
        else:
            put(0, 1)

    columns, rows = (width + 3) // 4, (height + 3) // 4
    put(0x2F, 8)  # the VP8L signature
    put(width - 1, 14)
    put(height - 1, 14)
    put(0, 1)  # no alpha
    put(0, 3)  # version 0
    put(0, 1)  # no transforms
    put(0, 1)  # no colour cache
    put(1, 1)  # an entropy image
    put(0, 3)  # of 4x4 blocks
    put(0, 1)  # with no colour cache
    bytes_8(256 + 24)  # green: the group's low byte
    bytes_8(256)  # red: its high byte
    for _ in range(3):  # blue, alpha and distance
        simple(0)
    for block in range(columns * rows):
        group = group_of_block(block)
        code(group & 0xFF, 8)
        code(group >> 8, 8)
    head = "".join(bits)
    bits.clear()
    if colours:
        for group in range(groups):
            red, green, blue = _group_colour(group)
            for symbol in (green, red, blue, 255, 0):
                simple(symbol)
        body = "".join(bits)
    else:
        for _ in range(5):
            normal()
        body = "".join(bits) * groups
        bits.clear()
        black = canonical(lengths)[0]
        for _ in range(4):
            code(*black)
        body += "".join(bits) * (width * height)
    stream = head + body
    stream += "0" * (-len(stream) % 8)
    data = int(stream[::-1], 2).to_bytes(len(stream) // 8, "little")
    chunk = _riff_chunk(b"VP8L", data)
    return b"RIFF" + struct.pack("<I", 4 + len(chunk)) + b"WEBP" + chunk


def _group_colour(group: int) -> tuple[int, int, int]:
    return group >> 8, group & 0xFF, group * 37 & 0xFF


def test_a_multi_scan_jpeg_decodes_as_pillow_does():
    data = _multi_scan_jpeg(64, 48)
    np.testing.assert_array_equal(libpixlstash.decode(data)[0], _pillow_rgb(data))


@pytest.mark.parametrize("animated", [False, True], ids=["still", "animation"])
@pytest.mark.parametrize("past_the_end", [False, True], ids=["fits", "past-the-end"])
def test_a_vp8_frame_larger_than_its_picture_is_refused_as_pillow_refuses_it(
    animated, past_the_end
):
    data = _webp_with_a_larger_vp8_frame(animated=animated, past_the_end=past_the_end)
    with pytest.raises((ValueError, OSError)):
        _pillow_rgb(data)
    with pytest.raises(ValueError, match="VP8 frame of 16383x16383"):
        libpixlstash.decode(data)


def test_a_bug_in_the_crate_is_a_runtime_error_of_its_own_class():
    assert issubclass(libpixlstash.InternalError, RuntimeError)


@pytest.mark.parametrize("group", [1, 299])
def test_a_lossless_webp_with_unused_huffman_groups_decodes_as_pillow_does(group):
    data = _lossless_webp_with_huffman_groups(1, 1, group + 1, lambda _: group)
    np.testing.assert_array_equal(libpixlstash.decode(data)[0], _pillow_rgb(data))


def test_each_huffman_group_paints_its_own_blocks():
    """Blocks name groups far apart, with unused groups between them. A
    decoder that numbered the used groups wrongly would paint a block in
    another group's colour."""
    width, height, groups = 64, 48, 4096
    data = _lossless_webp_with_huffman_groups(
        width, height, groups, lambda block: block * 37 % groups, colours=True
    )
    expected = np.array(
        [
            [
                _group_colour((y // 4 * (width // 4) + x // 4) * 37 % groups)
                for x in range(width)
            ]
            for y in range(height)
        ],
        dtype=np.uint8,
    )
    np.testing.assert_array_equal(_pillow_rgb(data), expected)
    np.testing.assert_array_equal(libpixlstash.decode(data)[0], expected)


def test_a_lossless_webp_with_as_many_groups_as_libwebp_writes_decodes():
    """libwebp's encoder writes at most 2,600 Huffman groups. A picture that
    uses all of them still decodes."""
    data = _lossless_webp_with_huffman_groups(
        1024, 1024, 2600, lambda block: block % 2600
    )
    np.testing.assert_array_equal(libpixlstash.decode(data)[0], _pillow_rgb(data))


@linux_only
@pytest.mark.parametrize("lossless", [False, True], ids=["lossy", "lossless"])
def test_a_small_webp_decodes_with_little_memory_left(tmp_path, lossless):
    """The memory for a WebP's Huffman tables is a limit the decoder is held
    to, not memory checked before every picture. A small WebP must not need
    the whole allowance free."""
    path = tmp_path / "small.webp"
    Image.new("RGB", (10, 7), (120, 60, 200)).save(path, lossless=lossless)
    result = subprocess.run(
        [sys.executable, "-c", _DECODE_WITH_A_LIMIT, str(path), "120", "as-stored"],
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1"},
    )
    assert result.returncode == 0, (result.returncode, result.stderr[-2000:])
    assert result.stdout.startswith("decoded (7, 10, 3)"), result.stdout


@linux_only
@pytest.mark.parametrize(
    "width, height, groups, outcome",
    [
        (1, 1, 65536, "decoded (1, 1, 3)"),
        (1024, 1024, 65536, "ValueError libpixlstash does not decode this picture"),
    ],
    ids=["one-group-used", "every-group-used"],
)
def test_huffman_tables_stay_within_the_webp_memory_limit(
    tmp_path, width, height, groups, outcome
):
    """Each file is a few MB and names the last of 65,536 Huffman groups.
    Built in full, the tables take about 670 MB. The one-pixel picture uses
    one group, and libwebp builds only that one. The 1024x1024 picture uses
    them all. Pillow opens it, with about 370 MB, but no libwebp encoder
    writes it, so it is refused for the backend to send to Pillow. Under
    this limit, which leaves room for the module and little else, both end
    as said, without ending the process."""
    path = tmp_path / "groups.webp"
    path.write_bytes(
        _lossless_webp_with_huffman_groups(
            width, height, groups, lambda block: (groups - 1 - block) % groups
        )
    )
    result = subprocess.run(
        [sys.executable, "-c", _DECODE_WITH_A_LIMIT, str(path), "300", "as-stored"],
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1"},
    )
    assert result.returncode == 0, (result.returncode, result.stderr[-2000:])
    assert result.stdout.startswith(outcome), result.stdout


@pytest.fixture(scope="module")
def large_pictures(tmp_path_factory):
    """108-megapixel pictures, under Pillow's bomb limit: 324 MB of RGB
    each. One colour, so the files are small and quick to write."""
    folder = tmp_path_factory.mktemp("large")
    picture = Image.new("RGB", (12000, 9000), (120, 60, 200))
    turned = Image.Exif()
    turned[0x0112] = 6
    picture.save(folder / "baseline.jpg", quality=50)
    picture.save(folder / "turned.jpg", quality=50, exif=turned.tobytes())
    picture.save(folder / "progressive.jpg", quality=50, progressive=True)
    picture.save(folder / "lossy.webp", quality=10, method=0)
    picture.save(folder / "lossless.webp", lossless=True, quality=0, method=0)
    # Half transparent: a fully opaque alpha is left out of the file.
    see_through = Image.new("RGBA", picture.size, (120, 60, 200, 128))
    see_through.save(folder / "lossy-alpha.webp", quality=10, method=0)
    (folder / "vp8-frame.webp").write_bytes(_webp_with_a_larger_vp8_frame())
    (folder / "vp8-frame-past-the-end.webp").write_bytes(
        _webp_with_a_larger_vp8_frame(past_the_end=True)
    )
    (folder / "vp8-animation-frame-past-the-end.webp").write_bytes(
        _webp_with_a_larger_vp8_frame(animated=True, past_the_end=True)
    )
    (folder / "multi-scan.jpg").write_bytes(_multi_scan_jpeg(12000, 9000))
    return folder


@linux_only
@pytest.mark.parametrize(
    "name, mebibytes, upright, outcome",
    [
        ("baseline.jpg", 400, False, "MemoryError"),
        ("baseline.jpg", 600, False, "decoded"),
        ("turned.jpg", 600, True, "MemoryError"),
        ("turned.jpg", 1024, True, "decoded"),
        ("progressive.jpg", 768, False, "MemoryError out of memory: a progressive"),
        ("progressive.jpg", 1536, False, "decoded"),
        ("lossy.webp", 600, False, "MemoryError out of memory: the WebP"),
        ("lossy.webp", 1024, False, "decoded"),
        ("lossless.webp", 1024, False, "MemoryError out of memory: the WebP"),
        ("lossless.webp", 1536, False, "decoded"),
        ("lossy-alpha.webp", 1100, False, "MemoryError out of memory: the WebP"),
        ("lossy-alpha.webp", 1600, False, "decoded"),
        ("vp8-frame.webp", 400, False, "ValueError"),
        ("vp8-frame-past-the-end.webp", 400, False, "ValueError"),
        ("vp8-animation-frame-past-the-end.webp", 400, False, "ValueError"),
        ("multi-scan.jpg", 1100, False, "MemoryError out of memory: a multi-scan"),
        ("multi-scan.jpg", 1800, False, "decoded"),
    ],
    ids=[
        "jpeg-pixels",
        "jpeg-pixels-fit",
        "upright-turn",
        "upright-turn-fits",
        "progressive-coefficients",
        "progressive-fits",
        "lossy-webp",
        "lossy-webp-fits",
        "lossless-webp",
        "lossless-webp-fits",
        "lossy-webp-with-alpha",
        "lossy-webp-with-alpha-fits",
        "vp8-frame-larger-than-the-picture",
        "vp8-frame-past-the-end",
        "vp8-animation-frame-past-the-end",
        "multi-scan-coefficients",
        "multi-scan-fits",
    ],
)
def test_a_picture_too_large_for_the_memory_left_is_a_memory_error(
    large_pictures, name, mebibytes, upright, outcome
):
    """The task reads a picture again later after a MemoryError. Without the
    checks, the JPEG and WebP decoders and the upright turn allocate with no
    way to fail, and the process ends. Each limit leaves room for the pixels
    but not for the step named; the second of each pair shows the picture
    decodes when the memory is there."""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            _DECODE_WITH_A_LIMIT,
            str(large_pictures / name),
            str(mebibytes),
            "upright" if upright else "as-stored",
        ],
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1"},
    )
    assert result.returncode == 0, (result.returncode, result.stderr[-2000:])
    assert result.stdout.startswith(outcome), result.stdout


_FOUR_THREADS_WITH_A_LIMIT = """
import resource, sys
from concurrent.futures import ThreadPoolExecutor
import numpy  # loaded already in the server
limit = int(sys.argv[2]) << 20
resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
import libpixlstash

def one(_):
    try:
        libpixlstash.read(sys.argv[1])
        return "decoded"
    except MemoryError:
        return "MemoryError"

with ThreadPoolExecutor(4) as pool:
    print(" ".join(pool.map(one, range(4))))
"""


@linux_only
def test_large_pictures_decoded_at_once_are_checked_one_at_a_time(large_pictures):
    """Four threads read a progressive picture with room for one at a time.
    Each check must see the memory the others are about to take, so each
    picture either decodes or is a MemoryError. Run three times, since
    without the lock the abort depends on timing."""
    for _ in range(3):
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                _FOUR_THREADS_WITH_A_LIMIT,
                str(large_pictures / "progressive.jpg"),
                "1450",
            ],
            capture_output=True,
            text=True,
            timeout=300,
            env={**os.environ, "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1"},
        )
        assert result.returncode == 0, (result.returncode, result.stderr[-2000:])
        outcomes = result.stdout.split()
        assert len(outcomes) == 4 and set(outcomes) <= {"decoded", "MemoryError"}
        assert "decoded" in outcomes, outcomes
