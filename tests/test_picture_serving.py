"""Serving a picture's original and its cached renders.

The original is sent with the type its stored format maps to, or by its file's
extension while no format is stored, with a suggested name a header can carry.
A cached render is only served under the name this version writes.
"""

import json
import os
import tempfile
import time
from functools import partial
from io import BytesIO
from pathlib import Path

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from pixlstash.db_models import Picture
from pixlstash.db_models.reference_folder import ReferenceFolder, ReferenceFolderStatus
from pixlstash.routes.pictures._serving import derived_render
from pixlstash.server import Server
from pixlstash.utils.image_processing.image_utils import (
    ORIENTED_CACHE_SUFFIX,
    WATERMARK_CACHE_SUFFIX,
    ImageUtils,
)
from tests.cmyk_vectors import assert_shows_through_profile, cmyk_picture, cmyk_profile
from tests.utils import bearer_client, mint_read_token, wipe_tables


@pytest.fixture(scope="module")
def server():
    with tempfile.TemporaryDirectory() as tmp:
        config_path = os.path.join(tmp, "server-config.json")
        with open(config_path, "w") as fh:
            json.dump({"disable_background_workers": True}, fh)
        with Server(server_config_path=config_path) as srv:
            yield srv


@pytest.fixture(autouse=True)
def clean_db(server):
    server.vault.db.run_task(wipe_tables, [Picture, ReferenceFolder])
    yield
    server.vault.db.run_task(wipe_tables, [Picture, ReferenceFolder])


def _add_reference_folder(server, folder: str) -> int:
    def _do(session):
        rf = ReferenceFolder(
            folder=folder, label="ext", status=ReferenceFolderStatus.ACTIVE
        )
        session.add(rf)
        session.commit()
        return rf.id

    return server.vault.db.run_task(_do)


def _add_picture(server, file_path: str, reference_folder_id=None) -> int:
    def _do(session):
        pic = Picture(file_path=file_path, reference_folder_id=reference_folder_id)
        session.add(pic)
        session.commit()
        return pic.id

    return server.vault.db.run_task(_do)


def _write_png(path: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    Image.new("RGB", (8, 8), (200, 30, 30)).save(path, format="PNG")


def test_a_reference_video_stored_with_no_format_is_served_by_its_extension(
    server, tmp_path
):
    """A video row stored with no format is served by its file's extension,
    to its owner and through a share link, until the quality task fills one
    in (the review cards ask for it so), and is held to it: the same clip
    asked for as a PNG is not."""
    folder = tmp_path / "refs"
    folder.mkdir()
    clip = folder / "clip.mp4"
    writer = cv2.VideoWriter(str(clip), cv2.VideoWriter_fourcc(*"mp4v"), 5, (16, 16))
    if not writer.isOpened():
        pytest.skip("no OpenCV video encoder available in this environment")
    for _ in range(3):
        writer.write(np.zeros((16, 16, 3), np.uint8))
    writer.release()
    pic_id = _add_picture(server, str(clip), _add_reference_folder(server, str(folder)))
    owner = TestClient(server.api)
    try:
        login = owner.post(
            "/login", json={"username": "testuser", "password": "testpassword"}
        )
        assert login.status_code == 200, login.text

        served = owner.get(f"/pictures/{pic_id}.mp4")
        as_png = owner.get(f"/pictures/{pic_id}.png")
        link = mint_read_token(
            owner,
            "share",
            resource_type="picture",
            resource_id=pic_id,
            watermark=False,
        )
    finally:
        owner.close()
    visitor = TestClient(server.api)
    try:
        # Absolute, so the conftest leaves the path unprefixed.
        shared = visitor.get(f"http://testserver/share/{link}.mp4")
        shared_as_png = visitor.get(f"http://testserver/share/{link}.png")
    finally:
        visitor.close()

    assert (served.status_code, served.content) == (200, clip.read_bytes())
    assert as_png.status_code == 400
    assert (shared.status_code, shared.content) == (200, clip.read_bytes())
    assert shared_as_png.status_code == 404


def test_a_picture_is_served_with_its_mapped_type_and_never_sniffed(server, tmp_path):
    """The original is sent with the type its format maps to, and a format
    the map does not name is sent as ``application/octet-stream``, not a type
    guessed from the path; neither may be sniffed, and a share link serves the
    unnamed one unsniffed too."""
    folder = tmp_path / "refs"
    folder.mkdir()
    bmp = folder / "scan.bmp"
    Image.new("RGB", (8, 8), (10, 20, 30)).save(bmp, format="BMP")
    unknown = folder / "blob.xyz"
    unknown.write_bytes(b"<html><script>alert(1)</script></html>")
    rf_id = _add_reference_folder(server, str(folder))
    bmp_id = _add_picture(server, str(bmp), rf_id)
    unknown_id = _add_picture(server, str(unknown), rf_id)
    owner = TestClient(server.api)
    try:
        login = owner.post(
            "/login", json={"username": "testuser", "password": "testpassword"}
        )
        assert login.status_code == 200, login.text

        served_bmp = owner.get(f"/pictures/{bmp_id}.bmp")
        served_unknown = owner.get(f"/pictures/{unknown_id}.xyz")
        link = mint_read_token(
            owner,
            "share",
            resource_type="picture",
            resource_id=unknown_id,
            watermark=False,
        )
    finally:
        owner.close()
    visitor = TestClient(server.api)
    try:
        # Absolute, so the conftest leaves the path unprefixed.
        shared_unknown = visitor.get(f"http://testserver/share/{link}.xyz")
    finally:
        visitor.close()

    assert served_bmp.status_code == 200
    assert served_bmp.headers["content-type"] == "image/bmp"
    assert served_unknown.status_code == 200
    assert served_unknown.headers["content-type"] == "application/octet-stream"
    assert shared_unknown.status_code == 200
    assert shared_unknown.headers["content-type"] == "application/octet-stream"
    for served in (served_bmp, served_unknown, shared_unknown):
        assert served.headers["x-content-type-options"] == "nosniff"


def test_a_tiff_is_served_as_a_png_a_browser_can_draw(server, tmp_path):
    """Browsers cannot decode TIFF, so the lightbox showed nothing for one. A
    TIFF goes out as a PNG of the same pixels, to its owner and through a share
    link; a CMYK scan is converted, and transparency is kept."""
    folder = tmp_path / "refs"
    folder.mkdir()
    sources = {
        "rgb": Image.new("RGB", (8, 6), (10, 20, 30)),
        "rgba": Image.new("RGBA", (8, 6), (10, 20, 30, 128)),
        "cmyk": Image.new("CMYK", (8, 6), (0, 255, 255, 0)),
    }
    rf_id = _add_reference_folder(server, str(folder))
    ids = {}
    for name, img in sources.items():
        path = folder / f"{name}.tif"
        img.save(path, format="TIFF")
        ids[name] = _add_picture(server, str(path), rf_id)
    owner = TestClient(server.api)
    try:
        login = owner.post(
            "/login", json={"username": "testuser", "password": "testpassword"}
        )
        assert login.status_code == 200, login.text
        served = {name: owner.get(f"/pictures/{i}.tif") for name, i in ids.items()}
        link = mint_read_token(
            owner,
            "share",
            resource_type="picture",
            resource_id=ids["rgb"],
            watermark=False,
        )
    finally:
        owner.close()
    visitor = TestClient(server.api)
    try:
        # Absolute, so the conftest leaves the path unprefixed.
        served["shared"] = visitor.get(f"http://testserver/share/{link}.tif")
    finally:
        visitor.close()

    decoded = {}
    for name, response in served.items():
        assert response.status_code == 200, (name, response.text)
        assert response.headers["content-type"] == "image/png", name
        with Image.open(BytesIO(response.content)) as img:
            assert img.format == "PNG", name
            assert img.size == (8, 6), name
            decoded[name] = (img.mode, img.getpixel((0, 0)))
    assert decoded["rgb"] == ("RGB", (10, 20, 30))
    assert decoded["shared"] == ("RGB", (10, 20, 30))
    assert decoded["rgba"] == ("RGBA", (10, 20, 30, 128))
    assert decoded["cmyk"] == ("RGB", (255, 0, 0))


def test_a_download_of_a_tiff_gets_the_stored_tiff(server, tmp_path):
    """Save and Save As ask with ``original=1`` and must get the TIFF itself,
    not the PNG the lightbox draws: a CMYK scan keeps its CMYK pixels."""
    folder = tmp_path / "refs"
    folder.mkdir()
    stored = folder / "scan.tif"
    Image.new("CMYK", (8, 6), (0, 255, 255, 0)).save(stored, format="TIFF")
    pic_id = _add_picture(
        server, str(stored), _add_reference_folder(server, str(folder))
    )
    owner = TestClient(server.api)
    try:
        login = owner.post(
            "/login", json={"username": "testuser", "password": "testpassword"}
        )
        assert login.status_code == 200, login.text
        download = owner.get(f"/pictures/{pic_id}.tif?original=1")
    finally:
        owner.close()

    assert download.status_code == 200, download.text
    assert download.headers["content-type"] == "image/tiff"
    assert download.content == stored.read_bytes()


@pytest.mark.parametrize(
    ("who", "name", "pil_format", "served_type"),
    [
        ("stripping link", "photo.heic", "HEIF", "image/jpeg"),
        ("watermark link", "photo.heic", "HEIF", "image/jpeg"),
        ("watermark link", "scan.tif", "TIFF", "image/tiff"),
        ("turned", "scan.tif", "TIFF", "image/tiff"),
    ],
)
def test_an_original_that_needs_a_re_encode(
    server, tmp_path, who, name, pil_format, served_type
):
    """``original=1`` sends the stored bytes only when they can go out as
    stored. Pillow cannot strip a HEIC, so a stripping link and a watermark
    link get the JPEG render, without the metadata a stripping link must not
    receive. A TIFF is encoded again as a TIFF, so the saved file matches its
    ``.tiff`` name, and a turned one arrives upright. Before the row is turned
    or a link made, the owner gets the stored file."""
    folder = tmp_path / "refs"
    folder.mkdir()
    stored = folder / name
    exif = Image.Exif()
    exif[0x0110] = "PixlCam 9000"
    if who == "turned":
        # What an in-place rotate leaves: the tag in the file, and on the row.
        exif[0x0112] = 6
    Image.new("RGB", (16, 8), (30, 90, 150)).save(stored, format=pil_format, exif=exif)
    pic_id = _add_picture(
        server, str(stored), _add_reference_folder(server, str(folder))
    )
    url = f"/pictures/{pic_id}{stored.suffix}?original=1"
    owner = TestClient(server.api)
    try:
        login = owner.post(
            "/login", json={"username": "testuser", "password": "testpassword"}
        )
        assert login.status_code == 200, login.text
        as_stored = owner.get(url)
        if who == "turned":

            def _turn(session):
                pic = session.get(Picture, pic_id)
                pic.orientation = 6
                session.add(pic)
                session.commit()

            server.vault.db.run_task(_turn)
            served = owner.get(url)
        else:
            link = mint_read_token(
                owner,
                who,
                resource_type="picture",
                resource_id=pic_id,
                watermark=who == "watermark link",
                strip_metadata=who == "stripping link",
            )
    finally:
        owner.close()
    if who != "turned":
        visitor = bearer_client(server, link)
        try:
            served = visitor.get(url)
        finally:
            visitor.close()

    assert (as_stored.status_code, as_stored.content) == (200, stored.read_bytes())
    assert served.status_code == 200, served.text
    assert served.headers["content-type"] == served_type
    with Image.open(BytesIO(served.content)) as img:
        if who == "turned":
            assert img.size == (8, 16)
        if who == "stripping link":
            assert img.getexif().get(0x0110) is None


def test_a_turned_tiff_sent_as_png_never_uses_the_turned_picture_cache(server):
    """The turned-picture cache file keeps the original's ``.tif`` name, and a
    cache hit is sent with the type that name maps to. A TIFF sent as a PNG,
    to its owner or through a share link, does not use it: the cache is not
    filled with PNG bytes, and a TIFF already in it (as a download leaves) is
    not read."""
    rel = os.path.join("render-cache", "tiff", "scan.tif")
    path = os.path.join(server.vault.image_root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    # Left half red, right half blue: turned upright (orientation 6, a quarter
    # turn clockwise) the red half is on top.
    stored = Image.new("RGB", (16, 8), (200, 0, 0))
    stored.paste((0, 0, 200), (8, 0, 16, 8))
    exif = Image.Exif()
    exif[0x0112] = 6
    stored.save(path, format="TIFF", exif=exif)
    upright = list(stored.transpose(Image.Transpose.ROTATE_270).getdata())
    pic_id = _add_picture(server, rel)

    def _turn(session):
        pic = session.get(Picture, pic_id)
        pic.orientation = 6
        session.add(pic)
        session.commit()

    server.vault.db.run_task(_turn)
    cache = os.path.splitext(path)[0] + ORIENTED_CACHE_SUFFIX + ".tif"

    owner = TestClient(server.api)
    try:
        login = owner.post(
            "/login", json={"username": "testuser", "password": "testpassword"}
        )
        assert login.status_code == 200, login.text
        link = mint_read_token(
            owner,
            "share",
            resource_type="picture",
            resource_id=pic_id,
            watermark=False,
        )
        visitor = TestClient(server.api)
        try:

            def _both():
                return {
                    "owner": owner.get(f"/pictures/{pic_id}.tif"),
                    # Absolute, so the conftest leaves the path unprefixed.
                    "shared": visitor.get(f"http://testserver/share/{link}.tif"),
                }

            first = _both()
            assert not os.path.exists(cache)
            # A newer TIFF of other pixels in the cache, which a read of it
            # would send.
            decoy = BytesIO()
            Image.new("RGB", (8, 16), (0, 200, 0)).save(decoy, format="TIFF")
            with open(cache, "wb") as fh:
                fh.write(decoy.getvalue())
            future = time.time() + 60
            os.utime(cache, (future, future))
            second = _both()
        finally:
            visitor.close()
    finally:
        owner.close()

    with open(cache, "rb") as fh:
        assert fh.read() == decoy.getvalue()
    for name, response in [*first.items(), *second.items()]:
        assert response.status_code == 200, (name, response.text)
        assert response.headers["content-type"] == "image/png", name
        with Image.open(BytesIO(response.content)) as img:
            assert img.format == "PNG", name
            assert list(img.convert("RGB").getdata()) == upright, name


#: A format sent converted: the stored name, Pillow's format, the kind of the
#: saved copy and the type it is sent as.
CONVERTED = [
    ("scan.tif", "TIFF", "view_png", "image/png"),
    ("photo.heic", "HEIF", "view_jpeg", "image/jpeg"),
]
READERS = ("owner", "link", "link route", "strip link", "strip link route")
NON_READERS = (
    "watermark link",
    "watermark link route",
    "download",
    # A HEIC cannot be stripped as stored, so this one is converted.
    "strip link download",
)
RED, GREEN, BLUE = range(3)


@pytest.fixture
def opened(server):
    """``opened(pic_id, suffix)``: a call per way to open a picture, by name.

    A link is opened both ways: its own ``/share`` URL, and the picture route
    with the link's token (``... route``)."""
    clients = [TestClient(server.api)]

    def _ways(pic_id, suffix):
        owner = clients[0]
        login = owner.post(
            "/login", json={"username": "testuser", "password": "testpassword"}
        )
        assert login.status_code == 200, login.text
        url = f"/pictures/{pic_id}{suffix}"
        ways = {
            "owner": partial(owner.get, url),
            "download": partial(owner.get, f"{url}?original=1"),
        }
        for who in ("link", "strip link", "watermark link"):
            token = mint_read_token(
                owner,
                who,
                resource_type="picture",
                resource_id=pic_id,
                watermark=who == "watermark link",
                strip_metadata=who == "strip link",
            )
            clients.extend([TestClient(server.api), bearer_client(server, token)])
            # Absolute, so the conftest leaves the path unprefixed.
            share_url = f"http://testserver/share/{token}{suffix}"
            ways[who] = partial(clients[-2].get, share_url)
            ways[f"{who} route"] = partial(clients[-1].get, url)
        ways["strip link download"] = partial(
            ways["strip link route"].func, f"{url}?original=1"
        )
        return ways

    yield _ways
    for client in clients:
        client.close()


def _write_picture(path, colour, pil_format, camera="PixlCam 9000"):
    """A picture of one *colour* (``RED``...) that names its *camera*."""
    exif = Image.Exif()
    exif[0x0110] = camera
    pixel = tuple(200 if band == colour else 0 for band in range(3))
    Image.new("RGB", (64, 64), pixel).save(path, format=pil_format, exif=exif)


def _colour_and_camera(data):
    with Image.open(BytesIO(data)) as img:
        pixel = img.convert("RGB").getpixel((0, 0))
        return pixel.index(max(pixel)), img.getexif().get(0x0110)


@pytest.mark.parametrize(("name", "pil_format", "kind", "served_type"), CONVERTED)
def test_a_converted_picture_is_saved_for_the_next_open(
    server, tmp_path, opened, name, pil_format, kind, served_type
):
    """The PNG of a TIFF and the JPEG of a HEIC are saved by whoever opens the
    picture first, in a reference folder too. A watermark link and a download
    save nothing."""
    stored = tmp_path / "refs" / name
    stored.parent.mkdir()
    _write_picture(stored, RED, pil_format)
    pic_id = _add_picture(
        server, str(stored), _add_reference_folder(server, str(stored.parent))
    )
    ways = opened(pic_id, stored.suffix)
    saved = Path(
        ImageUtils.derived_media_path(server.vault.image_root, str(stored), kind)
    )

    for who in NON_READERS:
        assert ways[who]().status_code == 200, who
        assert not saved.exists(), who
    for who in READERS:
        response = ways[who]()
        assert response.status_code == 200, (who, response.text)
        assert response.headers["content-type"] == served_type, who
        assert _colour_and_camera(saved.read_bytes())[0] == RED, who
        saved.unlink()


@pytest.mark.parametrize(("name", "pil_format", "kind", "served_type"), CONVERTED)
def test_a_saved_conversion_is_sent_until_the_picture_changes(
    server, tmp_path, opened, name, pil_format, kind, served_type
):
    """The saved copy here has other pixels than the picture, so a response
    with them came from it. A link that strips metadata gets it stripped, a
    watermark link and a download never get it, and a picture changed since is
    converted again."""
    stored = tmp_path / "refs" / name
    stored.parent.mkdir()
    _write_picture(stored, RED, pil_format)
    pic_id = _add_picture(
        server, str(stored), _add_reference_folder(server, str(stored.parent))
    )
    ways = opened(pic_id, stored.suffix)
    saved = Path(
        ImageUtils.derived_media_path(server.vault.image_root, str(stored), kind)
    )
    saved.parent.mkdir(parents=True, exist_ok=True)
    _write_picture(saved, GREEN, served_type.split("/")[1])
    decoy = saved.read_bytes()

    for who in READERS:
        response = ways[who]()
        assert response.status_code == 200, (who, response.text)
        assert response.headers["content-type"] == served_type, who
        camera = None if who.startswith("strip") else "PixlCam 9000"
        assert _colour_and_camera(response.content) == (GREEN, camera), who
        etag = response.headers["etag"]
        assert ways[who](headers={"If-None-Match": etag}).status_code == 304, who
    for who in NON_READERS:
        response = ways[who]()
        assert response.status_code == 200, (who, response.text)
        assert _colour_and_camera(response.content)[0] == RED, who
    assert saved.read_bytes() == decoy

    past = time.time() - 60
    for who in READERS:
        saved.write_bytes(decoy)
        os.utime(saved, (past, past))
        _write_picture(stored, BLUE, pil_format)
        assert _colour_and_camera(ways[who]().content)[0] == BLUE, who
        assert _colour_and_camera(saved.read_bytes())[0] == BLUE, who


def test_a_saved_conversion_is_not_sent_for_a_picture_that_leads_outside(
    server, tmp_path, opened
):
    """A link's recipient is refused a picture that now links to a file outside
    the library's folders, whatever is saved for it."""
    stored = tmp_path / "refs" / "scan.tif"
    stored.parent.mkdir()
    outside = tmp_path / "private.tif"
    _write_picture(outside, RED, "TIFF")
    try:
        stored.symlink_to(outside)
    except OSError:
        pytest.skip("this system does not allow a symlink")
    pic_id = _add_picture(
        server, str(stored), _add_reference_folder(server, str(stored.parent))
    )
    ways = opened(pic_id, stored.suffix)
    saved = Path(
        ImageUtils.derived_media_path(server.vault.image_root, str(stored), "view_png")
    )
    saved.parent.mkdir(parents=True, exist_ok=True)
    _write_picture(saved, GREEN, "PNG")

    for who in ("link", "link route"):
        assert ways[who]().status_code == 404, who


def test_deleting_a_picture_for_good_removes_its_saved_conversion(server):
    rel = os.path.join("render-cache", "purged.tif")
    path = Path(server.vault.image_root) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_picture(path, RED, "TIFF")
    pic_id = _add_picture(server, rel)
    saved = Path(
        ImageUtils.derived_media_path(server.vault.image_root, rel, "view_png")
    )
    owner = TestClient(server.api)
    try:
        login = owner.post(
            "/login", json={"username": "testuser", "password": "testpassword"}
        )
        assert login.status_code == 200, login.text
        assert owner.get(f"/pictures/{pic_id}.tif").status_code == 200
        assert saved.is_file()

        assert owner.delete(f"/pictures/{pic_id}").status_code == 200
        preview = owner.post(
            "/pictures/scrapheap/delete-preview", json={"ids": [pic_id]}
        )
        confirm = preview.json()["confirm_token"]
        purged = owner.request(
            "DELETE",
            "/api/v1/pictures/scrapheap",
            json={"picture_ids": [pic_id], "confirm_token": confirm},
        )
        assert purged.status_code == 200, purged.text
    finally:
        owner.close()
    # The files go in a background job, after the row.
    deadline = time.monotonic() + 10
    while saved.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not path.exists()
    assert not saved.exists()


def test_an_original_named_outside_latin_1_is_served_with_its_name(server, tmp_path):
    """Header values are Latin-1, so the suggested name is sent percent-encoded
    as ``filename*`` instead of failing the response."""
    folder = tmp_path / "refs"
    picture = folder / "写真.png"
    _write_png(str(picture))
    pic_id = _add_picture(
        server, str(picture), _add_reference_folder(server, str(folder))
    )

    def _name(session):
        pic = session.get(Picture, pic_id)
        pic.original_file_name = picture.name
        session.add(pic)
        session.commit()

    server.vault.db.run_task(_name)
    owner = TestClient(server.api)
    try:
        login = owner.post(
            "/login", json={"username": "testuser", "password": "testpassword"}
        )
        assert login.status_code == 200, login.text
        served = owner.get(f"/pictures/{pic_id}.png")
    finally:
        owner.close()

    assert (served.status_code, served.content) == (200, picture.read_bytes())
    assert served.headers["content-disposition"] == (
        "inline; filename*=utf-8''%E5%86%99%E7%9C%9F.png"
    )


@pytest.mark.parametrize(
    "earlier",
    [
        "_oriented",
        "_watermarked-v2",
        "_watermarked-v3",
        "_watermarked-v4",
        "_watermarked-v5",
    ],
)
def test_a_render_cached_under_an_earlier_name_is_not_served(server, earlier):
    """A cached render is valid by mtime alone, so one cached under a name an
    earlier version wrote, with that version's metadata, is rendered again and
    cached under today's name."""
    rel = os.path.join("render-cache", earlier.lstrip("_"), "turned.png")
    path = os.path.join(server.vault.image_root, rel)
    _write_png(path)
    stale = os.path.splitext(path)[0] + earlier + ".png"
    with open(stale, "wb") as fh:
        fh.write(b"an earlier version's render")
    future = time.time() + 60
    os.utime(stale, (future, future))
    pic_id = _add_picture(server, rel)

    def _turn(session):
        pic = session.get(Picture, pic_id)
        pic.orientation = 6
        session.add(pic)
        session.commit()

    server.vault.db.run_task(_turn)
    owner = TestClient(server.api)
    try:
        login = owner.post(
            "/login", json={"username": "testuser", "password": "testpassword"}
        )
        assert login.status_code == 200, login.text
        client = owner
        if earlier.startswith("_watermarked"):
            client = bearer_client(server, mint_read_token(owner, "wm", watermark=True))
        served = client.get(f"/pictures/{pic_id}.png")
    finally:
        owner.close()

    assert served.status_code == 200, served.text
    assert served.content != b"an earlier version's render"
    if earlier.startswith("_watermarked"):
        current = WATERMARK_CACHE_SUFFIX
    else:
        current = ORIENTED_CACHE_SUFFIX
    assert os.path.isfile(os.path.splitext(path)[0] + current + ".png")


@pytest.mark.parametrize(
    "fmt,turn,watermarked",
    [("jpg", True, False), ("jpg", False, True), ("tif", False, False)],
)
def test_a_cmyk_render_shows_the_colours_its_profile_gives(
    tmp_path, fmt, turn, watermarked
):
    """A turned or watermarked CMYK JPEG, and a CMYK TIFF sent as a PNG, is an
    sRGB render in the colours its embedded profile gives, not tagged with the
    CMYK profile."""
    profile = cmyk_profile()
    data = cmyk_picture(profile, "TIFF" if fmt == "tif" else "JPEG")
    path = tmp_path / f"print.{fmt}"
    path.write_bytes(data)
    clear = BytesIO()
    Image.new("RGBA", (64, 16), (0, 0, 0, 0)).save(clear, format="PNG")

    encoded, media_type = derived_render(
        str(path),
        fmt,
        turn=turn,
        watermark=clear.getvalue() if watermarked else None,
        cache_path=None,
    )

    assert media_type == ("image/png" if fmt == "tif" else "image/jpeg")
    with Image.open(BytesIO(encoded)) as render:
        assert render.mode == "RGB"
        assert "icc_profile" not in render.info
        assert_shows_through_profile(render, data, profile)


def test_an_uploaded_cmyk_watermark_keeps_the_colours_its_profile_gives(server):
    """The upload is stored as PNG; a CMYK JPEG watermark goes through its
    own profile on the way, so it is drawn in the colours it shows."""
    profile = cmyk_profile()
    data = cmyk_picture(profile, size=(600, 400))
    owner = TestClient(server.api)
    try:
        login = owner.post(
            "/login", json={"username": "testuser", "password": "testpassword"}
        )
        assert login.status_code == 200, login.text
        uploaded = owner.post(
            "/users/me/watermark",
            files={"file": ("mark.jpg", data, "image/jpeg")},
        )
        stored = owner.get("/users/me/watermark")
        owner.delete("/users/me/watermark")
    finally:
        owner.close()

    assert uploaded.status_code == 200, uploaded.text
    with Image.open(BytesIO(stored.content)) as mark:
        assert "icc_profile" not in mark.info
        assert_shows_through_profile(mark, data, profile)
