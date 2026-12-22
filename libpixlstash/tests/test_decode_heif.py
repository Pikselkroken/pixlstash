"""HEIC and HEIF through libheif, AVIF through libavif, against Pillow.

The backend opens HEIC and HEIF with pillow-heif's plugin and AVIF with
Pillow's own, then turns the picture upright with ``exif_transposed``. The
crate links the same libraries at the same versions, so the pixels and the
orientation must be exactly the same, for whole files and for damaged ones.

The files are written here with the encoders pillow-heif (x265) and Pillow
(aom) ship, so each case is known: every chroma layout, odd sizes, alpha,
premultiplied alpha, grey, 10 and 12 bits, grids, rotation boxes, and EXIF
and XMP orientations with and without them.
"""

import os
import random
import tempfile

import libpixlstash
import numpy as np
import pillow_heif
import pytest
from PIL import Image

from pixlstash.utils.image_processing.orientation import exif_transposed

pillow_heif.register_heif_opener()


def _picture(
    width: int, height: int, channels: int = 3, deep: bool = False
) -> np.ndarray:
    """A gradient with noise, so chroma and edges matter."""
    rng = np.random.default_rng(width * 1000 + height + channels)
    y, x = np.mgrid[0:height, 0:width]
    base = [
        x * 255 // max(width - 1, 1),
        y * 255 // max(height - 1, 1),
        (x + y) * 7 % 256,
    ]
    base += [(x * y) % 256] * (channels - 3)
    pixels = np.clip(
        np.stack(base, -1) + rng.integers(-40, 40, (height, width, channels)), 0, 255
    )
    pixels = pixels.astype(np.uint8)
    if deep:
        low = rng.integers(0, 256, pixels.shape, dtype=np.uint16)
        return (pixels.astype(np.uint16) << 8) | low
    return pixels


def _exif(orientation: int) -> bytes:
    exif = Image.Exif()
    exif[0x0112] = orientation
    return exif.tobytes()


def _patch_exif_orientation(data: bytes, value: int) -> bytes:
    """Set the EXIF orientation entry, which must hold 1, to `value`, in
    place: a file whose EXIF says one thing and whose boxes another."""
    little = b"\x12\x01\x03\x00\x01\x00\x00\x00\x01\x00"
    big = b"\x01\x12\x00\x03\x00\x00\x00\x01\x00\x01"
    assert data.count(little) + data.count(big) == 1
    if little in data:
        return data.replace(little, little[:8] + bytes([value, 0]))
    return data.replace(big, big[:8] + bytes([0, value]))


def _heif_cases(folder: str) -> list[str]:
    names = []

    def save(name, picture, **options):
        picture.save(os.path.join(folder, name), **options)
        names.append(name)

    for width, height in [(97, 61), (64, 64), (1, 1), (2, 3), (513, 257)]:
        for chroma in (420, 422, 444):
            save(
                f"rgb_{width}x{height}_{chroma}.heic",
                Image.fromarray(_picture(width, height)),
                quality=80,
                chroma=chroma,
            )
    save(
        "lossless_444.heic", Image.fromarray(_picture(160, 90)), quality=-1, chroma=444
    )
    save("rgba.heic", Image.fromarray(_picture(97, 61, 4), "RGBA"), quality=80)
    # Premultiplied alpha opens as RGBa, which Pillow un-premultiplies.
    premultiplied = pillow_heif.from_bytes(
        "RGBa", (97, 61), _picture(97, 61, 4).tobytes()
    )
    premultiplied.save(os.path.join(folder, "rgba_premultiplied.heic"), quality=80)
    names.append("rgba_premultiplied.heic")
    save("grey.heic", Image.fromarray(_picture(97, 61)[..., 0], "L"), quality=80)
    for orientation in range(1, 9):
        save(
            f"orientation_{orientation}.heic",
            Image.fromarray(_picture(97, 61)),
            quality=80,
            exif=_exif(orientation),
        )
    for tile in (64, 128):
        save(
            f"grid_{tile}.heic",
            Image.fromarray(_picture(513, 257)),
            quality=80,
            tile_size=tile,
        )
    save(
        "grid_turned.heic",
        Image.fromarray(_picture(513, 257)),
        quality=80,
        tile_size=128,
        exif=_exif(6),
    )
    for bits, twelve in ((10, False), (12, True)):
        pillow_heif.options.SAVE_HDR_TO_12_BIT = twelve
        try:
            for mode in ("RGB;16", "RGBA;16"):
                channels = 4 if mode.startswith("RGBA") else 3
                deep = pillow_heif.from_bytes(
                    mode, (97, 61), _picture(97, 61, channels, True).tobytes()
                )
                name = f"deep{bits}_{channels}.heic"
                deep.save(os.path.join(folder, name), quality=80)
                names.append(name)
            grey = pillow_heif.from_bytes(
                "I;16", (97, 61), _picture(97, 61, 3, True)[..., 0].copy().tobytes()
            )
            grey.save(os.path.join(folder, f"grey{bits}.heic"), quality=80)
            names.append(f"grey{bits}.heic")
        finally:
            pillow_heif.options.SAVE_HDR_TO_12_BIT = False
    # EXIF that says 6 in a file with no rotation box: pillow-heif resets it
    # to 1, so the picture stays as stored.
    plain = os.path.join(folder, "orientation_1.heic")
    with open(plain, "rb") as file:
        data = file.read()
    with open(os.path.join(folder, "exif_only_6.heic"), "wb") as file:
        file.write(_patch_exif_orientation(data, 6))
    names.append("exif_only_6.heic")
    # XMP orientations in both forms, which pillow-heif removes, and one in
    # a form it does not remove, which Pillow then reads.
    picture = Image.fromarray(_picture(97, 61))
    for name, xmp in {
        "xmp_attribute.heic": b'<x:xmpmeta><rdf:Description tiff:Orientation="6"/></x:xmpmeta>',
        "xmp_element.heic": b"<x:xmpmeta><tiff:Orientation>3</tiff:Orientation></x:xmpmeta>",
        "xmp_spaced.heic": b"<x:xmpmeta><tiff:Orientation>8 </tiff:Orientation></x:xmpmeta>",
        "xmp_latin1.heic": b'<x:xmpmeta caf\xe9="1"><rdf:Description tiff:Orientation="1"/></x:xmpmeta>',
        "xmp_tail.heic": b'<x:xmpmeta tiff:Orientation="5"/>\x00tiff:Orientation="7"',
    }.items():
        save(name, picture, quality=80, xmp=xmp)
    return names


def _avif_cases(folder: str) -> list[str]:
    names = []

    def save(name, picture, **options):
        picture.save(os.path.join(folder, name), **options)
        names.append(name)

    for width, height in [(97, 61), (64, 64), (1, 1), (2, 3), (513, 257)]:
        for sub in ("4:2:0", "4:2:2", "4:4:4", "4:0:0"):
            picture = Image.fromarray(_picture(width, height))
            save(
                f"rgb_{width}x{height}_{sub[::2]}.avif",
                picture,
                quality=75,
                subsampling=sub,
            )
    picture = Image.fromarray(_picture(97, 61))
    save("limited.avif", picture, quality=75, range="limited")
    save("lossless.avif", picture, quality=100, subsampling="4:4:4")
    save("rgba.avif", Image.fromarray(_picture(97, 61, 4), "RGBA"), quality=75)
    rgba = Image.fromarray(_picture(97, 61, 4), "RGBA")
    save("rgba_premultiplied.avif", rgba, quality=75, alpha_premultiplied=True)
    save("grey.avif", Image.fromarray(_picture(97, 61)[..., 0], "L"), quality=75)
    for orientation in range(1, 9):
        save(
            f"orientation_{orientation}.avif",
            picture,
            quality=75,
            exif=_exif(orientation),
        )
    # EXIF that says 6 with no rotation box: Pillow writes the boxes' 1 over
    # it. Pillow's writer moves an orientation out of the EXIF and into the
    # boxes, so a 4-byte Make entry is turned into an orientation entry.
    make = Image.Exif()
    make[0x010F] = "cam"
    save("make.avif", picture, quality=75, exif=make.tobytes())
    with open(os.path.join(folder, "make.avif"), "rb") as file:
        data = file.read()
    entry = b"\x01\x0f\x00\x02\x00\x00\x00\x04cam\x00"
    assert data.count(entry) == 1
    with open(os.path.join(folder, "exif_only_6.avif"), "wb") as file:
        file.write(
            data.replace(entry, b"\x01\x12\x00\x03\x00\x00\x00\x01\x00\x06\x00\x00")
        )
    names.append("exif_only_6.avif")
    # XMP with no EXIF and no boxes: Pillow reads it.
    save("xmp_3.avif", picture, quality=75, xmp=b'<x:xmpmeta tiff:Orientation="3"/>')
    return names


@pytest.fixture(scope="module")
def heif_files(tmp_path_factory) -> tuple[str, list[str]]:
    folder = str(tmp_path_factory.mktemp("heif"))
    return folder, _heif_cases(folder)


@pytest.fixture(scope="module")
def avif_files(tmp_path_factory) -> tuple[str, list[str]]:
    folder = str(tmp_path_factory.mktemp("avif"))
    return folder, _avif_cases(folder)


def _backend(path: str) -> np.ndarray | str:
    """What the backend gets: the upright RGB pixels, or the error."""
    try:
        with Image.open(path) as picture:
            return np.asarray(exif_transposed(picture).convert("RGB"))
    except Exception as error:  # noqa: BLE001 - any refusal counts as one
        return f"{type(error).__name__}: {error}"


def _ours(path: str) -> np.ndarray | str:
    try:
        return libpixlstash.read(path, upright=True)[0]
    except (ValueError, MemoryError) as error:
        return f"{type(error).__name__}: {error}"


def _compare(path: str) -> str:
    theirs, ours = _backend(path), _ours(path)
    if isinstance(theirs, str) or isinstance(ours, str):
        assert isinstance(theirs, str) and isinstance(ours, str), (
            f"{path}: Pillow {theirs!s:.200} | ours {ours!s:.200}"
        )
        return "both refuse"
    assert theirs.shape == ours.shape, path
    assert np.array_equal(theirs, ours), (
        f"{path}: {int(np.abs(theirs.astype(int) - ours).max())} levels apart"
    )
    return "same"


def test_every_heif_case_opens_as_in_pillow(heif_files):
    folder, names = heif_files
    assert len(names) == 42
    outcomes = {name: _compare(os.path.join(folder, name)) for name in names}
    assert set(outcomes.values()) == {"same"}


def test_an_exif_orientation_with_no_rotation_box_is_ignored_as_pillow_heif_does(
    heif_files,
):
    folder, _ = heif_files
    pixels, orientation = libpixlstash.read(os.path.join(folder, "exif_only_6.heic"))
    assert orientation == 1
    assert pixels.shape == (61, 97, 3)


def test_an_xmp_orientation_pillow_heif_leaves_is_applied(heif_files):
    folder, _ = heif_files
    _, orientation = libpixlstash.read(os.path.join(folder, "xmp_spaced.heic"))
    assert orientation == 8
    for name in ("xmp_attribute.heic", "xmp_element.heic", "xmp_tail.heic"):
        assert libpixlstash.read(os.path.join(folder, name))[1] == 1, name


def test_a_heif_holding_av1_is_refused_as_pillow_heif_refuses_it(tmp_path):
    """pillow-heif's libheif has no AV1 decoder. A file with the HEIF brand
    `mif1` goes to pillow-heif first, which opens it and then fails, so
    Pillow's AVIF plugin never sees it."""
    avif = tmp_path / "picture.avif"
    Image.fromarray(_picture(97, 61)).save(avif, quality=75)
    data = avif.read_bytes()
    assert data[8:12] == b"avif"
    heif = tmp_path / "picture.heif"
    heif.write_bytes(data[:8] + b"mif1" + data[12:])
    assert "both refuse" == _compare(str(heif))
    with pytest.raises(ValueError, match="does not decode this picture"):
        libpixlstash.read(str(heif))


def test_every_avif_case_opens_as_in_pillow(avif_files):
    folder, names = avif_files
    assert len(names) == 36
    outcomes = {name: _compare(os.path.join(folder, name)) for name in names}
    assert set(outcomes.values()) == {"same"}


def test_the_avif_orientation_is_the_one_pillow_writes(avif_files):
    folder, _ = avif_files
    read = lambda name: libpixlstash.read(os.path.join(folder, name))[1]  # noqa: E731
    assert [read(f"orientation_{o}.avif") for o in range(1, 9)] == list(range(1, 9))
    assert read("exif_only_6.avif") == 1
    assert read("xmp_3.avif") == 3


@pytest.mark.parametrize(
    "old, new",
    [
        # libavif accepts bytes before the TIFF header, where the offset in
        # front of the block points past them. Pillow strips only Exif\0\0.
        (b"Exif\x00\x00MM\x00*", b"Exiz\x00\x00MM\x00*"),
        # No TIFF header at all: libavif refuses the file itself.
        (b"MM\x00*", b"XX*\x00"),
    ],
    ids=["pillow refuses", "libavif refuses"],
)
def test_an_avif_whose_exif_pillow_cannot_load_is_refused(
    avif_files, tmp_path, old, new
):
    folder, _ = avif_files
    with open(os.path.join(folder, "make.avif"), "rb") as file:
        data = file.read()
    assert data.count(old) == 1
    broken = tmp_path / "broken_exif.avif"
    broken.write_bytes(data.replace(old, new))
    assert _compare(str(broken)) == "both refuse"


@pytest.mark.parametrize("seed", range(12))
@pytest.mark.parametrize("kind", ["heif", "avif"])
def test_a_damaged_file_opens_as_in_pillow_or_both_refuse_it(
    heif_files, avif_files, kind, seed
):
    """Cut files and flipped bytes, in the container and in the HEVC or AV1
    stream: the decoders conceal some damage, and must conceal it the same."""
    folder, names = heif_files if kind == "heif" else avif_files
    r = random.Random(seed)
    outcomes = []
    for name in r.sample(names, 6):
        with open(os.path.join(folder, name), "rb") as file:
            data = bytearray(file.read())
        if r.random() < 0.3:
            data = data[: r.randrange(12, len(data))]
        else:
            for _ in range(r.randint(1, 8)):
                at = r.randrange(12, len(data))
                data[at] = r.randrange(256)
        handle, path = tempfile.mkstemp(suffix=f".{kind}")
        try:
            with os.fdopen(handle, "wb") as file:
                file.write(data)
            outcomes.append(_compare(path))
        finally:
            os.unlink(path)
    assert outcomes
