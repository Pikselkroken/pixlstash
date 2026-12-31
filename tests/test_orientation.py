"""In-place EXIF orientation writing: the rotate that never touches pixels.

The point of these tests is that a rotate must be *lossless and complete*: the
compressed pixel data comes through byte for byte, every sidecar the file
carried is still there afterwards, and rotating back restores the original
exactly. Each of those has a specific way of going wrong that a casual
implementation hits - a Pillow round-trip re-encodes the JPEG, drops the PNG
text chunks, and loses the camera EXIF - so each gets its own assertion rather
than being folded into "the file still opens".

Browser support was measured out-of-band on 2026-08-15 (Chromium 148, Firefox
150) and is recorded in :mod:`pixlstash.utils.image_processing.orientation`'s
docstring; it cannot be asserted here because it is a property of the renderer,
not of this code. That is exactly why WebP is excluded despite writing cleanly,
and :func:`test_webp_is_not_offered_in_place` pins the exclusion so it is not
casually undone.
"""

from __future__ import annotations

import io
import logging
import os
import struct
import zlib

import numpy as np
import piexif
import pytest
from PIL import ExifTags, Image, ImageOps, PngImagePlugin

from pixlstash.utils.image_processing.generation_data import strip_generation_data
from pixlstash.utils.image_processing.image_utils import ImageUtils
from pixlstash.utils.image_processing.orientation import (
    ORIENTATION_NORMAL,
    ROTATE_180,
    ROTATE_CCW,
    ROTATE_CW,
    exif_transposed,
    opens_upright,
    read_orientation,
    readable_exif,
    rotate_orientation,
    supports_in_place_rotation,
    write_orientation,
)
from pixlstash.utils.image_processing.pixel_depth import eight_bit
from tests.utils import exif_that_does_not_write_back, two_image_jpeg

# A 3x2 tile with six distinct pixels: asymmetric in both axes and in colour,
# so all eight dihedral transforms of it are distinguishable from one another.
# A symmetric fixture would let a wrong rotation table pass.
_TILE_SIZE = (3, 2)
_TILE_PIXELS = [
    (0, 0, 0),
    (255, 0, 0),
    (0, 255, 0),
    (0, 0, 255),
    (255, 255, 0),
    (255, 255, 255),
]

COMFY_PROMPT = "masterpiece, best quality, a cat"
COMFY_WORKFLOW = '{"nodes":[{"id":1,"type":"KSampler"}]}'


def _tile() -> Image.Image:
    image = Image.new("RGB", _TILE_SIZE)
    image.putdata(_TILE_PIXELS)
    return image


def _identity(image: Image.Image) -> tuple:
    """A hashable identity for an image's visible content."""
    return (image.size, image.convert("RGB").tobytes())


def _displayed(path) -> Image.Image:
    """What a viewer honouring the orientation tag shows for the file."""
    with Image.open(path) as handle:
        return ImageOps.exif_transpose(handle).convert("RGB")


def _png_chunks(data: bytes) -> list[tuple[bytes, bytes]]:
    chunks = []
    position = 8
    while position + 8 <= len(data):
        (length,) = struct.unpack(">I", data[position : position + 4])
        chunk_type = data[position + 4 : position + 8]
        chunks.append((chunk_type, data[position + 8 : position + 8 + length]))
        position += 12 + length
    return chunks


@pytest.fixture
def jpeg_with_camera_exif(tmp_path):
    """A JPEG carrying a capture date and a camera model, like a real photo."""
    path = tmp_path / "photo.jpg"
    exif = {
        "0th": {piexif.ImageIFD.Model: b"PixlCam 9000"},
        "Exif": {piexif.ExifIFD.DateTimeOriginal: b"2026:03:15 14:32:04"},
        "GPS": {},
        "1st": {},
        "thumbnail": None,
    }
    buffer = io.BytesIO()
    _tile().save(buffer, "JPEG", quality=95, exif=piexif.dump(exif))
    path.write_bytes(buffer.getvalue())
    return path


@pytest.fixture
def png_with_comfy_metadata(tmp_path):
    """A PNG carrying ComfyUI text chunks, like a generated image."""
    path = tmp_path / "generated.png"
    info = PngImagePlugin.PngInfo()
    info.add_text("parameters", COMFY_PROMPT)
    info.add_text("workflow", COMFY_WORKFLOW)
    _tile().save(path, "PNG", pnginfo=info)
    return path


# ---------------------------------------------------------------------------
# The rotation table
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("direction", [ROTATE_CW, ROTATE_CCW, ROTATE_180])
def test_rotation_table_matches_pillow(tmp_path, direction):
    """Rebuild the composition table from Pillow and compare, per orientation.

    The eight orientations are the dihedral group of the square, so a rotation
    permutes them in two 4-cycles: the unmirrored 1-6-3-8 and the mirrored
    2-7-4-5. The mirrored cycle is the one that is easy to write backwards from
    memory, and a backwards entry would flip mirrored photos the wrong way while
    every ordinary photo kept working - invisible in casual testing.

    So the expected value is *derived*: tag the tile with each orientation,
    render what a viewer would show, rotate that rendering with Pillow, then ask
    which orientation would have displayed the rotated result.
    """
    rendered_by_orientation = {}
    for orientation in range(1, 9):
        path = tmp_path / f"o{orientation}.png"
        _tile().save(path, "PNG")
        write_orientation(path, orientation)
        rendered_by_orientation[_identity(_displayed(path))] = orientation

    assert len(rendered_by_orientation) == 8, (
        "the fixture is too symmetric to tell the eight orientations apart"
    )

    transpose = {
        ROTATE_CW: Image.Transpose.ROTATE_270,  # PIL names rotations counter-clockwise
        ROTATE_CCW: Image.Transpose.ROTATE_90,
        ROTATE_180: Image.Transpose.ROTATE_180,
    }[direction]

    for orientation in range(1, 9):
        path = tmp_path / f"o{orientation}.png"
        turned = _displayed(path).transpose(transpose)
        expected = rendered_by_orientation[_identity(turned)]
        assert rotate_orientation(orientation, direction) == expected, (
            f"rotating orientation {orientation} {direction} should give {expected}"
        )


def test_four_quarter_turns_return_to_the_start():
    for orientation in range(1, 9):
        value = orientation
        for _ in range(4):
            value = rotate_orientation(value, ROTATE_CW)
        assert value == orientation


def test_counter_clockwise_undoes_clockwise():
    for orientation in range(1, 9):
        assert (
            rotate_orientation(rotate_orientation(orientation, ROTATE_CW), ROTATE_CCW)
            == orientation
        )


def test_half_turn_is_two_quarter_turns():
    for orientation in range(1, 9):
        assert rotate_orientation(orientation, ROTATE_180) == rotate_orientation(
            rotate_orientation(orientation, ROTATE_CW), ROTATE_CW
        )


@pytest.mark.parametrize("bogus", [0, 9, -1, 99])
def test_out_of_range_orientation_is_treated_as_normal(bogus):
    """Some cameras write 0. Every decoder reads that as 1, and so do we."""
    assert rotate_orientation(bogus, ROTATE_CW) == rotate_orientation(
        ORIENTATION_NORMAL, ROTATE_CW
    )


def test_unknown_direction_is_refused():
    with pytest.raises(ValueError, match="Unknown rotation direction"):
        rotate_orientation(1, "sideways")


# ---------------------------------------------------------------------------
# JPEG: pixels and camera metadata survive
# ---------------------------------------------------------------------------


def test_jpeg_rotate_does_not_re_encode_the_pixels(jpeg_with_camera_exif):
    """The scan data must come through untouched - a re-encode loses quality.

    Every rotate would otherwise cost one JPEG generation, and a user correcting
    a batch of sideways photos would silently degrade all of them.
    """
    before = jpeg_with_camera_exif.read_bytes()
    with Image.open(io.BytesIO(before)) as handle:
        pixels_before = handle.convert("RGB").tobytes()

    write_orientation(jpeg_with_camera_exif, 6)

    with Image.open(jpeg_with_camera_exif) as handle:
        assert handle.convert("RGB").tobytes() == pixels_before
        assert handle.size == _TILE_SIZE, "the stored bitmap must not be rotated"
    assert _displayed(jpeg_with_camera_exif).size == (2, 3), "the view must rotate"


def test_jpeg_rotate_keeps_camera_exif(jpeg_with_camera_exif):
    """Capture date and camera model must survive; the date dates the picture."""
    write_orientation(jpeg_with_camera_exif, 8)

    exif = piexif.load(str(jpeg_with_camera_exif))
    assert exif["0th"][piexif.ImageIFD.Model] == b"PixlCam 9000"
    assert exif["Exif"][piexif.ExifIFD.DateTimeOriginal] == b"2026:03:15 14:32:04"
    assert exif["0th"][piexif.ImageIFD.Orientation] == 8


def test_jpeg_without_any_exif_still_rotates(tmp_path):
    path = tmp_path / "bare.jpg"
    _tile().save(path, "JPEG", quality=95)
    assert read_orientation(path) == ORIENTATION_NORMAL

    write_orientation(path, 6)

    assert read_orientation(path) == 6


def test_jpeg_rotate_keeps_the_exif_pillow_reads_when_piexif_cannot(tmp_path):
    """The block's ImageDescription has type 129 and its Exif IFD pointer type
    13: Pillow reads it, piexif refuses it. Wrong if the rotate writes the
    orientation alone and the camera, date and GPS tags are lost."""
    exif = piexif.dump(
        {
            "0th": {
                piexif.ImageIFD.Model: b"PixlCam 9000",
                piexif.ImageIFD.ImageDescription: b"a cat",
            },
            "Exif": {piexif.ExifIFD.DateTimeOriginal: b"2026:03:15 14:32:04"},
            "GPS": {piexif.GPSIFD.GPSLatitudeRef: b"N"},
        }
    )
    for tag, stored, damaged in (
        (piexif.ImageIFD.ImageDescription, 2, 129),
        (piexif.ImageIFD.ExifTag, 4, 13),
    ):
        exif = exif.replace(
            struct.pack(">HH", tag, stored), struct.pack(">HH", tag, damaged)
        )
    path = tmp_path / "photo.jpg"
    _tile().save(path, "JPEG", quality=95, exif=exif)
    with pytest.raises(ValueError):
        piexif.load(str(path))

    write_orientation(path, 6)

    assert read_orientation(path) == 6
    with Image.open(path) as handle:
        kept = handle.getexif()
    assert kept[piexif.ImageIFD.Model] == "PixlCam 9000"
    exif_ifd = kept.get_ifd(piexif.ImageIFD.ExifTag)
    assert exif_ifd[piexif.ExifIFD.DateTimeOriginal] == "2026:03:15 14:32:04"
    assert kept.get_ifd(piexif.ImageIFD.GPSTag)[piexif.GPSIFD.GPSLatitudeRef] == "N"


def _exif_neither_parser_carries(damage: str) -> bytes:
    """A big-endian EXIF block piexif refuses and Pillow cannot carry through a
    rotate: it cannot read the first, cannot write the second back, and writes
    the third larger than an APP1 segment holds."""
    if damage == "header":
        return b"Exif\x00\x00XX*\x00\x08\x00\x00\x00"
    if damage == "pointer-out-of-range":
        # An Exif IFD pointer of type 16 (LONG8) holding 2**64 - 1.
        entries = [struct.pack(">HHII", piexif.ImageIFD.ExifTag, 16, 1, 26)]
        tail = struct.pack(">Q", 2**64 - 1)
    else:
        # A Model of type 129, then Exif and GPS pointers to one sub-IFD with a
        # 40000-byte UserComment, which Pillow writes out once per pointer.
        entries = [
            struct.pack(">HHI4s", piexif.ImageIFD.Model, 129, 1, b"\x00" * 4),
            struct.pack(">HHII", piexif.ImageIFD.ExifTag, 4, 1, 50),
            struct.pack(">HHII", piexif.ImageIFD.GPSTag, 4, 1, 50),
        ]
        tail = (
            struct.pack(">H", 1)
            + struct.pack(">HHII", piexif.ExifIFD.UserComment, 7, 40000, 68)
            + struct.pack(">I", 0)
            + b"A" * 40000
        )
    return (
        b"Exif\x00\x00MM\x00*\x00\x00\x00\x08"
        + struct.pack(">H", len(entries))
        + b"".join(entries)
        + struct.pack(">I", 0)
        + tail
    )


@pytest.mark.parametrize("damage", ["header", "pointer-out-of-range", "outgrows-app1"])
def test_jpeg_whose_exif_neither_parser_carries_rotates_with_a_warning(
    tmp_path, caplog, damage
):
    """Wrong if the rotate fails, or replaces the block's tags with the
    orientation alone without a warning."""
    path = tmp_path / "photo.jpg"
    _tile().save(path, "JPEG", quality=95, exif=_exif_neither_parser_carries(damage))

    with caplog.at_level(logging.WARNING, logger=write_orientation.__module__):
        write_orientation(path, 6)

    assert read_orientation(path) == 6
    assert "orientation alone" in caplog.text


def test_jpeg_embedded_thumbnail_is_dropped(tmp_path):
    """An EXIF thumbnail is a stale unrotated copy some viewers prefer."""
    path = tmp_path / "thumbed.jpg"
    thumb = io.BytesIO()
    _tile().save(thumb, "JPEG", quality=95)
    exif = {
        "0th": {},
        "Exif": {},
        "GPS": {},
        "1st": {piexif.ImageIFD.Orientation: 1},
        "thumbnail": thumb.getvalue(),
    }
    buffer = io.BytesIO()
    _tile().save(buffer, "JPEG", quality=95, exif=piexif.dump(exif))
    path.write_bytes(buffer.getvalue())

    write_orientation(path, 6)

    assert piexif.load(str(path))["thumbnail"] is None


# ---------------------------------------------------------------------------
# PNG: pixels and ComfyUI provenance survive
# ---------------------------------------------------------------------------


def test_png_rotate_copies_idat_through_byte_for_byte(png_with_comfy_metadata):
    before = png_with_comfy_metadata.read_bytes()

    write_orientation(png_with_comfy_metadata, 6)

    after = png_with_comfy_metadata.read_bytes()
    idat_before = [body for kind, body in _png_chunks(before) if kind == b"IDAT"]
    idat_after = [body for kind, body in _png_chunks(after) if kind == b"IDAT"]
    assert idat_before == idat_after
    assert _displayed(png_with_comfy_metadata).size == (2, 3)


def test_png_rotate_keeps_comfyui_prompt_and_workflow(png_with_comfy_metadata):
    """The regression this whole module's design is built around.

    ``Image.open(...).transpose(...).save(...)`` silently drops every text
    chunk, and those chunks are how the library recovers which workflow and
    prompt produced a generated image. Losing them is unrecoverable.
    """
    write_orientation(png_with_comfy_metadata, 6)

    with Image.open(png_with_comfy_metadata) as handle:
        assert handle.info.get("parameters") == COMFY_PROMPT
        assert handle.info.get("workflow") == COMFY_WORKFLOW


def test_png_rotate_keeps_its_other_exif_tags(tmp_path):
    """Camera model and capture date must survive, as in a JPEG; the date
    dates the picture."""
    path = tmp_path / "camera.png"
    exif = Image.Exif()
    exif[0x0110] = "PixlCam 9000"
    exif.get_ifd(ExifTags.IFD.Exif)[ExifTags.Base.DateTimeOriginal] = (
        "2026:03:15 14:32:04"
    )
    _tile().save(path, "PNG", exif=exif)
    dated = ImageUtils.extract_created_at_from_metadata(path.read_bytes())
    assert dated is not None

    write_orientation(path, 6)

    with Image.open(path) as handle:
        assert handle.getexif().get(0x0110) == "PixlCam 9000"
    assert ImageUtils.extract_created_at_from_metadata(path.read_bytes()) == dated
    assert read_orientation(path) == 6


def test_png_exif_chunk_precedes_the_pixel_data(png_with_comfy_metadata):
    """The PNG spec requires eXIf before IDAT; decoders may ignore it after."""
    write_orientation(png_with_comfy_metadata, 3)

    kinds = [kind for kind, _ in _png_chunks(png_with_comfy_metadata.read_bytes())]
    assert kinds.index(b"eXIf") < kinds.index(b"IDAT")


def test_png_rotated_twice_has_exactly_one_exif_chunk(png_with_comfy_metadata):
    """A second rotate must replace the chunk, not append another."""
    write_orientation(png_with_comfy_metadata, 6)
    write_orientation(png_with_comfy_metadata, 3)

    kinds = [kind for kind, _ in _png_chunks(png_with_comfy_metadata.read_bytes())]
    assert kinds.count(b"eXIf") == 1
    assert read_orientation(png_with_comfy_metadata) == 3


def _png_decodes(monkeypatch) -> list:
    """Collect every PNG pixel decode Pillow starts from here on."""
    decodes = []
    real = PngImagePlugin.PngImageFile.load_prepare

    def counting(self):
        decodes.append(self)
        return real(self)

    monkeypatch.setattr(PngImagePlugin.PngImageFile, "load_prepare", counting)
    return decodes


def test_reading_a_png_s_exif_does_not_decode_its_pixels(
    png_with_comfy_metadata, monkeypatch
):
    """Pillow's PNG ``getexif`` decodes to reach chunks after the pixels; here there are none."""
    decodes = _png_decodes(monkeypatch)

    metadata = ImageUtils.extract_embedded_metadata(str(png_with_comfy_metadata))
    orientation = read_orientation(png_with_comfy_metadata)
    strip_generation_data(png_with_comfy_metadata.read_bytes())

    assert metadata["png"]["workflow"] == COMFY_WORKFLOW
    assert orientation == ORIENTATION_NORMAL
    assert decodes == []


def test_a_png_s_exif_after_its_pixels_is_still_read(png_with_comfy_metadata):
    data = png_with_comfy_metadata.read_bytes()
    exif = Image.Exif()
    exif[0x0112] = 6
    body = exif.tobytes()[len(b"Exif\x00\x00") :]
    chunk = (
        struct.pack(">I", len(body))
        + b"eXIf"
        + body
        + struct.pack(">I", zlib.crc32(b"eXIf" + body))
    )
    iend = data.rindex(b"IEND") - 4
    png_with_comfy_metadata.write_bytes(data[:iend] + chunk + data[iend:])

    assert read_orientation(png_with_comfy_metadata) == 6


# ---------------------------------------------------------------------------
# Reversibility - this is what lets undo replace a backup copy
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "fixture", ["jpeg_with_camera_exif", "png_with_comfy_metadata"]
)
def test_rotating_back_restores_the_image_exactly(request, fixture):
    """Undo is the inverse write, so no backup copy of the original is needed.

    The issue proposed backing the source up until the user confirmed the
    result. This is why that mechanism is unnecessary: a rotate and its inverse
    restore the pixels and the displayed image exactly, so Ctrl+Z is exact
    rather than approximate.
    """
    path = request.getfixturevalue(fixture)
    with Image.open(path) as handle:
        pixels_before = handle.convert("RGB").tobytes()
    shown_before = _identity(_displayed(path))
    start = read_orientation(path)

    write_orientation(path, rotate_orientation(start, ROTATE_CW))
    assert _identity(_displayed(path)) != shown_before, "the rotate must do something"

    write_orientation(path, start)

    with Image.open(path) as handle:
        assert handle.convert("RGB").tobytes() == pixels_before
    assert _identity(_displayed(path)) == shown_before


@pytest.mark.parametrize(
    "fixture", ["jpeg_with_camera_exif", "png_with_comfy_metadata"]
)
def test_rotating_back_is_byte_identical_once_the_file_carries_an_orientation(
    request, fixture
):
    """From the second write on, a rotate and its undo cancel out exactly.

    The *first* write is necessarily not byte-identical: a file with no
    orientation block gains one, some tens of bytes. Writing 1 does not delete
    the block again - for a JPEG that block also holds the camera fields and
    the capture date, and for any file an explicit "orientation 1" is a legal
    thing to have meant. So byte-identity is the contract from the second write
    onward, which is every undo, since an undo always follows a rotate.
    """
    path = request.getfixturevalue(fixture)
    start = read_orientation(path)
    write_orientation(path, start)  # normalise: the block now exists
    settled = path.read_bytes()

    write_orientation(path, rotate_orientation(start, ROTATE_CW))
    assert path.read_bytes() != settled

    write_orientation(path, start)
    assert path.read_bytes() == settled


# ---------------------------------------------------------------------------
# Hostile inputs - from the pre-merge security review
# ---------------------------------------------------------------------------


def test_a_planted_symlink_temp_file_cannot_hijack_the_write(tmp_path):
    """The temp file must not be a predictable name opened through a symlink.

    With `<photo>.rotate.tmp` as the fixed name and a plain `open(..., "wb")`,
    anyone able to write to the pictures directory could pre-plant that name as
    a symlink: the write lands on the link's target, and `os.replace` then moves
    the *symlink* over the photo - clobbering an unrelated file and destroying
    the original in one go. Vaults commonly sit on synced or network folders, so
    "they can already write there" is not the same as "this is safe".
    """
    photo = tmp_path / "photo.jpg"
    _tile().save(photo, "JPEG", quality=95)
    victim = tmp_path / "victim.txt"
    victim.write_text("untouched")
    (tmp_path / "photo.jpg.rotate.tmp").symlink_to(victim)

    write_orientation(photo, 6)

    assert victim.read_text() == "untouched", "the write followed a planted symlink"
    assert not photo.is_symlink(), "the photo was replaced by a symlink"
    assert read_orientation(photo) == 6
    with Image.open(photo) as handle:
        assert handle.size == _TILE_SIZE


def test_the_file_permissions_survive_a_rotate(tmp_path):
    """mkstemp creates 0600 and os.replace keeps the replacement's mode.

    Without an explicit copy, every rotate would quietly tighten the photo's
    permissions - a rotate must not change who can read the picture.
    """
    photo = tmp_path / "photo.jpg"
    _tile().save(photo, "JPEG", quality=95)
    photo.chmod(0o644)

    write_orientation(photo, 6)

    assert photo.stat().st_mode & 0o777 == 0o644


def test_extended_attributes_survive_a_rotate(tmp_path):
    """Finder tags and other `user.*` labels are part of the user's file.

    The premise of an in-place rotate is that it preserves everything except one
    enumerated value; silently dropping xattrs on a NAS or a tagged library
    breaks that promise in a way nobody would look for.
    """
    photo = tmp_path / "photo.jpg"
    _tile().save(photo, "JPEG", quality=95)
    try:
        os.setxattr(photo, "user.finder_tag", b"holiday")
    except (AttributeError, OSError) as exc:
        pytest.skip(f"extended attributes unavailable here: {exc}")

    write_orientation(photo, 6)

    assert os.getxattr(photo, "user.finder_tag") == b"holiday"


def test_the_modification_time_is_bumped_not_preserved(tmp_path):
    """The one piece of file metadata a rotate must NOT carry over.

    `ImageUtils._extract_embedded_metadata_cached` is an lru_cache keyed on
    `(path, mtime)`. Restoring the old stamp would serve the pre-rotate EXIF out
    of that cache for as long as the entry lived - and the bytes really did
    change, so a fresh stamp is also just true.
    """
    photo = tmp_path / "photo.jpg"
    _tile().save(photo, "JPEG", quality=95)
    os.utime(photo, (1_000_000, 1_000_000))

    write_orientation(photo, 6)

    assert photo.stat().st_mtime > 1_000_000


def test_contents_that_do_not_match_the_extension_are_refused_cleanly(tmp_path):
    """The refusal must not carry the file's bytes into the exception.

    piexif reads a non-JPEG argument as a *filename*, so it raises
    ``OSError: File name too long: b'<the entire file>'`` - which a caller then
    logs, writing the file's contents into the application log. Sniff the magic
    bytes instead of trusting the name.
    """
    impostor = tmp_path / "not-really.jpg"
    secret = b"sk-SUPERSECRET-KEY-MATERIAL " * 300
    impostor.write_bytes(secret)

    with pytest.raises(ValueError, match="neither PNG nor JPEG") as caught:
        write_orientation(impostor, 6)

    assert b"SUPERSECRET" not in str(caught.value).encode(), (
        "the refusal must name the path, never quote the file's contents"
    )
    assert impostor.read_bytes() == secret, "a refused file must not be modified"
    assert list(tmp_path.glob("*.tmp")) == []


def test_a_file_over_the_size_cap_is_refused_before_it_is_read(tmp_path, monkeypatch):
    """The whole file is buffered twice on the single DB writer thread.

    Unbounded, one request stalls every other write in the product for as long
    as the read takes, and peaks at ~2x the file in RAM.
    """
    import pixlstash.utils.image_processing.orientation as orientation_module

    photo = tmp_path / "huge.jpg"
    _tile().save(photo, "JPEG", quality=95)
    monkeypatch.setattr(orientation_module, "MAX_IN_PLACE_BYTES", 10)

    assert supports_in_place_rotation(photo) is False
    with pytest.raises(ValueError, match="exceeds the"):
        write_orientation(photo, 6)


def test_a_failed_write_leaves_the_original_intact_and_no_temp_file(tmp_path):
    """An interrupted rotate must not truncate the user's photo."""
    path = tmp_path / "photo.jpg"
    _tile().save(path, "JPEG", quality=95)
    original = path.read_bytes()

    with pytest.raises(ValueError):
        write_orientation(path, 42)

    assert path.read_bytes() == original
    assert list(tmp_path.glob("*.tmp")) == []


# ---------------------------------------------------------------------------
# Format gate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name,expected",
    [
        ("a.jpg", True),
        ("a.jpeg", True),
        ("A.JPG", True),
        ("a.png", True),
        ("a.PNG", True),
        ("a.mpo", True),
        ("a.webp", False),
        ("a.tif", False),
        ("a.tiff", False),
        ("a.bmp", False),
        ("a.gif", False),
        ("a.mp4", False),
        ("", False),
    ],
)
def test_supports_in_place_rotation(name, expected):
    assert supports_in_place_rotation(name) is expected


def test_webp_is_not_offered_in_place(tmp_path):
    """WebP writes cleanly but no browser reads it back - verified 2026-08-15.

    piexif handles WebP and the backend's ``exif_transpose`` honours the result,
    so this looks like an oversight from inside Python. It is not: Chromium 148
    and Firefox 150 both ignore WebP EXIF orientation, so rotating one in place
    would give a rotated thumbnail beside an unrotated full-size view. Removing
    this gate needs the browsers re-checked, not just the writer.
    """
    path = tmp_path / "image.webp"
    _tile().save(path, "WEBP")

    assert supports_in_place_rotation(path) is False
    with pytest.raises(ValueError, match="No in-place orientation writer"):
        write_orientation(path, 6)


def test_reading_orientation_never_raises(tmp_path):
    missing = tmp_path / "gone.jpg"
    assert read_orientation(missing) == ORIENTATION_NORMAL

    corrupt = tmp_path / "corrupt.jpg"
    corrupt.write_bytes(b"not an image at all")
    assert read_orientation(corrupt) == ORIENTATION_NORMAL


@pytest.mark.parametrize("image_format", ["tiff", "Tif"])
def test_a_tiff_opens_upright_whatever_the_case_of_its_format(image_format):
    assert opens_upright(image_format)


# ---------------------------------------------------------------------------
# Import records the orientation, rather than leaving it to the backfill
# ---------------------------------------------------------------------------


def test_a_jpeg_with_a_second_image_imports_as_a_jpeg(tmp_path):
    """An iPhone portrait: Pillow names it MPO, which no other program reads."""
    picture = ImageUtils.create_picture_from_bytes(
        str(tmp_path), two_image_jpeg(), original_file_name="IMG_0001.JPG"
    )

    assert picture.format == "JPEG"
    assert picture.file_path.endswith(".jpeg")
    assert ImageUtils.frame_count(str(tmp_path / picture.file_path)) == 1


@pytest.mark.parametrize("stored,expected", [(None, 1), (1, 1), (6, 6), (8, 8)])
def test_import_records_the_orientation_up_front(tmp_path, stored, expected):
    """A newly imported picture must never sit at ``orientation IS NULL``.

    ``MissingOrientationFinder`` exists to fill rows that predate the column, not
    to finish importing a new one. Left to the finder, the value is a race for
    anything reading it just after import - and because orientation is an
    operation-log facet, a rotate landing in that window would snapshot ``None``
    as the prior state and its undo would have nothing to write back.

    Asserted against ``create_picture_from_bytes`` directly, NOT through an
    upload: with a server running, the backfill finder fills the column either
    way, so an end-to-end assertion passes whether or not the import does its
    job. That version of this test was written first and proved to be vacuous -
    removing the import-time write left it green.
    """
    from pixlstash.utils.image_processing.image_utils import ImageUtils

    buffer = io.BytesIO()
    image = _tile()
    if stored is None:
        image.save(buffer, "JPEG", quality=95)
    else:
        exif = image.getexif()
        exif[0x0112] = stored
        image.save(buffer, "JPEG", quality=95, exif=exif)

    picture = ImageUtils.create_picture_from_bytes(
        image_root_path=str(tmp_path),
        image_bytes=buffer.getvalue(),
        picture_uuid="imported.jpg",
    )

    assert picture.orientation == expected


def test_a_turned_picture_backfilled_without_a_size_records_its_stored_size(tmp_path):
    """The quality stage fills in a size an import left out, as an import reads it."""
    from types import SimpleNamespace

    from pixlstash.tasks.quality_task import QualityTask
    from pixlstash.vault import Vault

    path = tmp_path / "picture.jpg"
    exif = Image.Exif()
    exif[0x0112] = 6
    Image.new("RGB", (80, 60)).save(path, "JPEG", exif=exif.tobytes())
    picture = SimpleNamespace(
        id=1, file_path=str(path), format=None, width=None, height=None
    )

    with Vault(image_root=str(tmp_path)) as vault:
        task = QualityTask(database=vault.db, pictures=[picture])
        task._backfill_missing_picture_metadata([picture])

    assert (picture.width, picture.height) == (80, 60)


def test_a_video_backfilled_without_a_size_is_decoded_once(tmp_path, monkeypatch):
    """The quality stage takes a video's size from the frame it decoded."""
    from types import SimpleNamespace

    import cv2
    import numpy as np

    from pixlstash.tasks.quality_task import QualityTask
    from pixlstash.vault import Vault

    path = tmp_path / "clip.mp4"
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), 10.0, (32, 16))
    if not writer.isOpened():
        pytest.skip("no OpenCV video encoder available in this environment")
    for _ in range(3):
        writer.write(np.zeros((16, 32, 3), dtype=np.uint8))
    writer.release()
    picture = SimpleNamespace(
        id=1, file_path=str(path), format=None, width=None, height=None
    )
    real = cv2.VideoCapture
    opened = []

    def capture(*args):
        opened.append(os.path.basename(args[0]))
        return real(*args)

    with Vault(image_root=str(tmp_path)) as vault:
        monkeypatch.setattr(cv2, "VideoCapture", capture)
        task = QualityTask(database=vault.db, pictures=[picture])
        task._backfill_missing_picture_metadata([picture])

    assert (picture.width, picture.height) == (32, 16)
    assert opened == ["clip.mp4"]


def test_import_records_a_corrupt_orientation_as_normal(tmp_path):
    """An out-of-range tag must import as 1, not as itself or as NULL."""
    from pixlstash.utils.image_processing.image_utils import ImageUtils

    buffer = io.BytesIO()
    image = _tile()
    exif = image.getexif()
    exif[0x0112] = 99
    image.save(buffer, "JPEG", quality=95, exif=exif)

    picture = ImageUtils.create_picture_from_bytes(
        image_root_path=str(tmp_path),
        image_bytes=buffer.getvalue(),
        picture_uuid="corrupt.jpg",
    )

    assert picture.orientation == ORIENTATION_NORMAL


@pytest.mark.parametrize("fmt", ["JPEG", "TIFF"])
def test_face_boxes_on_a_turned_picture_scale_back_to_its_full_size(tmp_path, fmt):
    """Pillow opens a TIFF with orientation 5-8 already turned; a JPEG it does not."""
    path = tmp_path / f"picture.{fmt.lower()}"
    exif = Image.Exif()
    exif[0x0112] = 6
    Image.new("RGB", (80, 60)).save(path, fmt, exif=exif.tobytes())

    bgr, inv_scale = ImageUtils.load_image_bgr_reduced(str(path), 40)

    assert bgr.shape[:2] == (40, 30)
    assert inv_scale == 2.0


def _png_whose_exif_does_not_parse(damage: str) -> bytes:
    """An 80x60 PNG whose EXIF Pillow cannot read, one way per error it raises."""
    kwargs = {}
    if damage == "header":
        kwargs["exif"] = b"XX*\x00\x08\x00\x00\x00"  # SyntaxError
    elif damage == "cut-short":
        kwargs["exif"] = b"II+\x00\x08\x00\x00\x00"  # struct.error
    else:
        pnginfo = PngImagePlugin.PngInfo()
        pnginfo.add_text("Raw profile type exif", "\nexif\n   8\nnot hex\n")
        kwargs["pnginfo"] = pnginfo  # ValueError
    buffer = io.BytesIO()
    Image.new("RGB", (80, 60)).save(buffer, "PNG", **kwargs)
    return buffer.getvalue()


@pytest.mark.parametrize("damage", ["header", "cut-short", "raw-profile-not-hex"])
def test_a_picture_whose_exif_does_not_parse_imports_and_loads_as_stored(
    tmp_path, damage
):
    """Pillow's ``getexif()`` raises on such a block. Wrong if the import stores
    the picture as a video or fails it, or a loader gives nothing."""
    data = _png_whose_exif_does_not_parse(damage)
    path = tmp_path / "picture.png"
    path.write_bytes(data)

    picture = ImageUtils.create_picture_from_bytes(
        image_root_path=str(tmp_path / "library"),
        image_bytes=data,
        picture_uuid="picture.png",
    )

    assert (picture.width, picture.height, picture.orientation) == (80, 60, 1)
    assert picture.thumbnail_width is not None
    assert ImageUtils.load_image_or_video(str(path)).shape[:2] == (60, 80)
    assert ImageUtils.load_image_reduced(str(path), 40).shape[:2] == (30, 40)
    bgr, _ = ImageUtils.load_image_bgr_reduced(str(path), 40)
    assert bgr.shape[:2] == (30, 40)


@pytest.mark.parametrize("container", ["JPEG", "PNG"])
def test_exif_that_does_not_parse_is_dropped_whatever_read_it_first(caplog, container):
    """Pillow parses an image's EXIF once and answers every later
    ``getexif()`` from that parse, so only the first read raises. Its JPEG
    reader makes that read on open when the file gives no dpi; the PNG is read
    by a caller first. Wrong if the copy keeps the block, which raises again
    when the copy's EXIF is read."""
    if container == "JPEG":
        buffer = io.BytesIO()
        Image.new("RGB", (80, 60)).save(
            buffer, "JPEG", exif=b"Exif\x00\x00XX*\x00\x08\x00\x00\x00"
        )
        data = buffer.getvalue()
    else:
        data = _png_whose_exif_does_not_parse("raw-profile-not-hex")
    with Image.open(io.BytesIO(data)) as img:
        if container == "PNG":
            readable_exif(img)
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger=exif_transposed.__module__):
            out = exif_transposed(img)

    assert not {"exif", "Raw profile type exif"} & set(out.info)
    assert "does not parse" in caplog.text


@pytest.mark.parametrize(
    "damage", ["header", "does-not-write-back", "offset-too-large"]
)
def test_a_png_whose_exif_does_not_parse_or_write_back_still_rotates(tmp_path, damage):
    """The rotate edits the PNG's own block, which raises for such a one."""
    path = tmp_path / "picture.png"
    if damage == "header":
        path.write_bytes(_png_whose_exif_does_not_parse(damage))
    elif damage == "does-not-write-back":
        exif = exif_that_does_not_write_back(1)
        Image.new("RGB", (80, 60)).save(path, "PNG", exif=exif)
    else:
        # The Exif sub-IFD pointer, a LONG8, holds an offset too large to seek to.
        block = b"II*\x00\x08\x00\x00\x00\x01\x00"
        block += struct.pack("<HHIIIQ", 0x8769, 16, 1, 26, 0, 2**64 - 1)
        Image.new("RGB", (80, 60)).save(path, "PNG", exif=block)

    write_orientation(path, 6)

    assert read_orientation(path) == 6


@pytest.mark.parametrize(
    "container, orientation",
    [("JPEG", 6), ("JPEG", 6.0), ("PNG", 6)],
    ids=["jpeg", "jpeg-float-orientation", "png-raw-profile"],
)
def test_a_picture_whose_exif_does_not_write_back_loads_turned(
    tmp_path, container, orientation
):
    """Pillow parses such a block, but ``ImageOps.exif_transpose`` raises when
    it writes the turned block back. Wrong if a loader gives nothing or the
    picture as stored."""
    raw = exif_that_does_not_write_back(orientation)
    path = tmp_path / f"picture.{container.lower()}"
    if container == "PNG":
        pnginfo = PngImagePlugin.PngInfo()
        pnginfo.add_text(
            "Raw profile type exif", f"\nexif\n{len(raw):8}\n{raw.hex()}\n"
        )
        Image.new("RGB", (80, 60)).save(path, "PNG", pnginfo=pnginfo)
    else:
        Image.new("RGB", (80, 60)).save(path, "JPEG", exif=raw)

    assert ImageUtils.load_image_or_video(str(path)).shape[:2] == (80, 60)
    assert ImageUtils.load_image_reduced(str(path), 40).shape[:2] == (40, 30)
    bgr, _ = ImageUtils.load_image_bgr_reduced(str(path), 40)
    assert bgr is not None
    assert bgr.shape[:2] == (40, 30)


# ---------------------------------------------------------------------------
# 16-bit grey pictures load as value / 256, not clipped to white
# ---------------------------------------------------------------------------

# 40000 / 256 = 156.25, the value cv2 gives for the same file.
GREY16_VALUE = 40000
GREY16_EXPECTED = GREY16_VALUE // 256

_GREY16_FILES = {"png": "grey16.png", "tiff": "grey16.tiff", "tiff_be": "grey16be.tiff"}


@pytest.fixture(params=sorted(_GREY16_FILES))
def grey16_path(request, tmp_path):
    """A uniform 16-bit grey picture: PNG, TIFF or big-endian TIFF."""
    kind = request.param
    path = str(tmp_path / _GREY16_FILES[kind])
    size = (64, 48)
    if kind == "tiff_be":
        raw = GREY16_VALUE.to_bytes(2, "big") * (size[0] * size[1])
        Image.frombytes("I;16B", size, raw).save(path, "TIFF")
    else:
        Image.new("I;16", size, GREY16_VALUE).save(path)
    return path


def test_render_thumbnail_scales_16_bit_grey(grey16_path):
    with Image.open(grey16_path) as img:
        assert img.mode.startswith("I;16")
        thumbnail_bytes, _w, _h, _crop = ImageUtils.render_thumbnail(img)
    with Image.open(io.BytesIO(thumbnail_bytes)) as im:
        got = np.asarray(im.convert("L")).astype(float)
    assert abs(got.mean() - GREY16_EXPECTED) <= 1


@pytest.mark.parametrize(
    "load",
    [
        ImageUtils.load_image_or_video,
        lambda p: ImageUtils.load_image_reduced(p, 32),
        lambda p: ImageUtils.load_image_bgr_reduced(p, 32)[0],
    ],
    ids=["load_image_or_video", "load_image_reduced", "load_image_bgr_reduced"],
)
def test_shared_loaders_scale_16_bit_grey(grey16_path, load):
    arr = load(grey16_path)
    assert arr is not None and arr.dtype == np.uint8
    assert abs(float(arr.mean()) - GREY16_EXPECTED) <= 1


def test_8_bit_pictures_are_unchanged(tmp_path):
    grey_path = str(tmp_path / "grey8.png")
    Image.new("L", (64, 48), 156).save(grey_path)
    rgb_path = str(tmp_path / "rgb8.png")
    Image.new("RGB", (64, 48), (120, 60, 200)).save(rgb_path)

    with Image.open(grey_path) as img:
        thumbnail_bytes, _w, _h, _crop = ImageUtils.render_thumbnail(img)
    with Image.open(io.BytesIO(thumbnail_bytes)) as im:
        assert abs(float(np.asarray(im.convert("L")).mean()) - 156) <= 1
    assert abs(float(ImageUtils.load_image_or_video(grey_path).mean()) - 156) <= 1
    rgb = ImageUtils.load_image_or_video(rgb_path)
    assert tuple(rgb[0, 0]) == (120, 60, 200)


@pytest.mark.parametrize("mode", ["I;16", "I;16L", "I;16B"])
def test_eight_bit_scales_every_16_bit_grey_mode(mode):
    values = np.array([[0, 255, 256, GREY16_VALUE, 65535]], dtype=np.uint16)
    order = ">u2" if mode == "I;16B" else "<u2"
    img = Image.frombytes(mode, (5, 1), values.astype(order).tobytes())
    out = eight_bit(img)
    assert out.mode == "L"
    assert np.asarray(out).tolist() == [[0, 0, 1, GREY16_EXPECTED, 255]]


@pytest.mark.parametrize("mode", ["1", "L", "LA", "P", "RGB", "RGBA", "I", "F"])
def test_eight_bit_returns_other_modes_untouched(mode):
    img = Image.new(mode, (4, 4))
    assert eight_bit(img) is img
