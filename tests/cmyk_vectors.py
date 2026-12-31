"""CMYK test pictures with an embedded colour profile, built in code.

A print-ready or scanned CMYK JPEG shows in a browser through its embedded
profile. Pillow's plain ``convert("RGB")`` ignores the profile, so these
helpers make a profile whose inks are far from that plain conversion, and say
what the picture looks like through it.
"""

import struct
from io import BytesIO

import numpy as np
from PIL import Image, ImageCms

#: The size of :func:`cmyk_jpeg`, cyan on the left half, magenta on the right.
CMYK_SIZE = (1200, 800)
#: How far a colour may be from the profiled one: JPEG and resize noise.
TOLERANCE = 6


def cmyk_profile() -> bytes:
    """A minimal ICC v2 CMYK printer profile: an 8-bit, 2-point A2B0 lut to Lab.

    Its inks are deliberately weak (full cyan prints a light teal), so a
    conversion that ignores the profile is far from one that applies it.
    """
    to_lab = ImageCms.buildTransform(
        ImageCms.createProfile("sRGB"), ImageCms.createProfile("LAB"), "RGB", "LAB"
    )
    corners = b""
    for c in (0, 1):
        for m in (0, 1):
            for y in (0, 1):
                for k in (0, 1):
                    ink = np.clip(np.array([c, m, y]) * 0.6 + k * 0.3, 0, 1)
                    rgb = tuple(int(round(v)) for v in 235 * (1 - ink))
                    pixel = Image.new("RGB", (1, 1), rgb)
                    lab = ImageCms.applyTransform(pixel, to_lab).getpixel((0, 0))
                    corners += bytes(lab)
    ramp = bytes(range(256))
    identity = struct.pack(">9i", 65536, 0, 0, 0, 65536, 0, 0, 0, 65536)
    a2b0 = b"mft1" + bytes(4) + bytes([4, 3, 2, 0]) + identity
    a2b0 += ramp * 4 + corners + ramp * 3
    d50 = struct.pack(">3i", 63190, 65536, 54061)
    text = b"test CMYK\0"
    desc = b"desc" + bytes(4) + struct.pack(">I", len(text)) + text + bytes(79)
    tags = [(b"desc", desc), (b"wtpt", b"XYZ " + bytes(4) + d50), (b"A2B0", a2b0)]
    offset = 128 + 4 + 12 * len(tags)
    table, data = struct.pack(">I", len(tags)), b""
    for signature, body in tags:
        body += bytes(-len(body) % 4)
        table += signature + struct.pack(">II", offset + len(data), len(body))
        data += body
    header = struct.pack(">I4s4s", offset + len(data), b"lcms", b"\x02\x40\x00\x00")
    header += b"prtrCMYKLab " + bytes(12) + b"acsp" + bytes(24)
    header += struct.pack(">I", 0) + d50 + bytes(48)
    return header + table + data


def cmyk_picture(profile: bytes, fmt: str = "JPEG", size=CMYK_SIZE) -> bytes:
    """A CMYK picture: full cyan on the left half, full magenta on the right."""
    img = Image.new("CMYK", size, (255, 0, 0, 0))
    img.paste((0, 255, 0, 0), (size[0] // 2, 0, size[0], size[1]))
    buf = BytesIO()
    extra = {"quality": 95} if fmt == "JPEG" else {}
    img.save(buf, fmt, icc_profile=profile, **extra)
    return buf.getvalue()


def through_profile(data: bytes, profile: bytes) -> Image.Image:
    """The picture's colours as a browser shows them: through its own profile."""
    with Image.open(BytesIO(data)) as img:
        return ImageCms.profileToProfile(
            img,
            ImageCms.ImageCmsProfile(BytesIO(profile)),
            ImageCms.createProfile("sRGB"),
            outputMode="RGB",
        )


def left_and_right(rgb) -> tuple[np.ndarray, np.ndarray]:
    """The mean colour well inside the left and the right half of *rgb*.

    *rgb* is a Pillow image or an ``H x W x 3`` RGB array.
    """
    if isinstance(rgb, Image.Image):
        rgb = rgb.convert("RGB")
    arr = np.asarray(rgb).astype(int)
    h, w = arr.shape[:2]
    rows = slice(h // 4, 3 * h // 4)
    left = arr[rows, w // 8 : 3 * w // 8].reshape(-1, 3).mean(axis=0)
    right = arr[rows, 5 * w // 8 : 7 * w // 8].reshape(-1, 3).mean(axis=0)
    return left, right


def assert_shows_through_profile(got, data: bytes, profile: bytes) -> None:
    """*got* (an image or RGB array) has the colours *data* shows in a browser.

    Also checks the profile matters for this picture, so a plain conversion
    cannot pass by accident.
    """
    want_left, want_right = left_and_right(through_profile(data, profile))
    with Image.open(BytesIO(data)) as naive:
        naive_left, _ = left_and_right(naive.convert("RGB"))
    assert np.abs(want_left - naive_left).max() > 50
    got_left, got_right = left_and_right(got)
    assert np.abs(got_left - want_left).max() < TOLERANCE, (got_left, want_left)
    assert np.abs(got_right - want_right).max() < TOLERANCE, (got_right, want_right)
