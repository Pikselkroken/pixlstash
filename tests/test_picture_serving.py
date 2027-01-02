"""Serving a picture's original and its cached renders.

The original is sent with the type its stored format maps to, or by its file's
extension while no format is stored, with a suggested name a header can carry.
A cached render is only served under the name this version writes.
"""

import json
import os
import tempfile
import time
from io import BytesIO

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from pixlstash.db_models import Picture
from pixlstash.db_models.reference_folder import ReferenceFolder, ReferenceFolderStatus
from pixlstash.routes.pictures import _serving
from pixlstash.routes.pictures._serving import derived_render
from pixlstash.server import Server
from pixlstash.utils.image_processing.image_utils import (
    ORIENTED_CACHE_SUFFIX,
    WATERMARK_CACHE_SUFFIX,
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


def _log_in(server) -> TestClient:
    owner = TestClient(server.api)
    login = owner.post(
        "/login", json={"username": "testuser", "password": "testpassword"}
    )
    assert login.status_code == 200, login.text
    return owner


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
    to its owner or through a share link, is rendered from the stored file
    every time: the cache is not filled with PNG bytes, and a TIFF already in
    it (as a download leaves) is not read."""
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


def test_an_unchanged_original_is_answered_304_for_the_owner_and_a_share_link(
    server, tmp_path
):
    """Both routes ask the browser to revalidate on every open, so a matching
    If-None-Match gets an empty 304 carrying the validator and policy again;
    any other validator still gets the file, and a revoked link gets nothing,
    validator or not."""
    folder = tmp_path / "refs"
    picture = folder / "plain.png"
    _write_png(str(picture))
    pic_id = _add_picture(
        server, str(picture), _add_reference_folder(server, str(folder))
    )

    def _set_format(session):
        session.get(Picture, pic_id).format = "PNG"
        session.commit()

    server.vault.db.run_task(_set_format)
    owner = _log_in(server)
    anonymous = TestClient(server.api)
    try:
        # Unwatermarked, so the link sends the stored file rather than a
        # re-encoded copy.
        share = mint_read_token(
            owner,
            "share",
            resource_type="picture",
            resource_id=pic_id,
            watermark=False,
        )
        # Absolute, so the conftest leaves the path unprefixed.
        shared = f"http://testserver/share/{share}.png"
        for client, url in ((owner, f"/pictures/{pic_id}.png"), (anonymous, shared)):
            first = client.get(url)
            assert (first.status_code, first.content) == (200, picture.read_bytes())
            etag, policy = first.headers["etag"], first.headers["cache-control"]

            again = client.get(url, headers={"If-None-Match": etag})
            assert (again.status_code, again.content) == (304, b""), url
            assert (again.headers["etag"], again.headers["cache-control"]) == (
                etag,
                policy,
            )

            stale = client.get(url, headers={"If-None-Match": 'W/"0-0"'})
            assert (stale.status_code, stale.content) == (200, picture.read_bytes())

            # Rewritten at the same size within the same second.
            second = (picture.stat().st_mtime_ns // 10**9 + 1) * 10**9
            os.utime(picture, ns=(second, second))
            before = client.get(url).headers["etag"]
            os.utime(picture, ns=(second + 5 * 10**8, second + 5 * 10**8))
            rewritten = client.get(url, headers={"If-None-Match": before})
            assert rewritten.status_code == 200, url
            etag = rewritten.headers["etag"]

        revoked = owner.delete(
            "/users/me/tokens/by-resource",
            params={"resource_type": "picture", "resource_id": pic_id},
        )
        assert revoked.status_code == 200, revoked.text
        refused = anonymous.get(shared, headers={"If-None-Match": etag})
    finally:
        owner.close()
        anonymous.close()

    assert refused.status_code == 404


def test_a_converted_original_is_answered_304_until_its_rendering_changes(
    server, tmp_path, monkeypatch
):
    """A HEIC is converted to JPEG on every request, so a matching
    If-None-Match is answered 304; any other validator still gets the
    converted file. A recorded turn changes what is sent without changing
    the file, so it changes the validator too, and so does a new version of
    the app that renders in another way."""
    folder = tmp_path / "refs"
    folder.mkdir()
    folder_id = _add_reference_folder(server, str(folder))
    heic = folder / "phone.heif"
    Image.new("RGB", (16, 8), (200, 30, 30)).save(heic, format="HEIF")
    heic_id = _add_picture(server, str(heic), folder_id)
    # Stored on its side, with no turn recorded yet, so it is sent as stored.
    png = folder / "sideways.png"
    exif = Image.Exif()
    exif[0x0112] = 6
    Image.new("RGB", (16, 8), (200, 30, 30)).save(png, format="PNG", exif=exif)
    png_id = _add_picture(server, str(png), folder_id)

    def _set(pic_id, **fields):
        def _do(session):
            pic = session.get(Picture, pic_id)
            for name, value in fields.items():
                setattr(pic, name, value)
            session.commit()

        server.vault.db.run_task(_do)

    _set(heic_id, format="HEIF")
    owner = _log_in(server)
    try:
        url = f"/pictures/{heic_id}.heif"
        first = owner.get(url)
        assert (first.status_code, first.headers["content-type"]) == (
            200,
            "image/jpeg",
        )
        etag, policy = first.headers["etag"], first.headers["cache-control"]

        again = owner.get(url, headers={"If-None-Match": etag})
        assert (again.status_code, again.content) == (304, b"")
        assert (again.headers["etag"], again.headers["cache-control"]) == (
            etag,
            policy,
        )

        stale = owner.get(url, headers={"If-None-Match": 'W/"0-0"'})
        assert (stale.status_code, stale.content) == (200, first.content)

        unturned = owner.get(f"/pictures/{png_id}.png")
        assert unturned.status_code == 200, unturned.text
        _set(png_id, orientation=6)
        turned = owner.get(
            f"/pictures/{png_id}.png",
            headers={"If-None-Match": unturned.headers["etag"]},
        )
        assert turned.status_code == 200
        assert turned.headers["etag"] != unturned.headers["etag"]
        assert Image.open(BytesIO(turned.content)).size == (8, 16)
        unchanged = owner.get(
            f"/pictures/{png_id}.png", headers={"If-None-Match": turned.headers["etag"]}
        )

        # Rewritten by another program within one second, at the same size.
        second = (png.stat().st_mtime_ns // 10**9 + 1) * 10**9
        os.utime(png, ns=(second, second))
        before = owner.get(f"/pictures/{png_id}.png")
        Image.new("RGB", (16, 8), (30, 30, 200)).save(png, format="PNG", exif=exif)
        os.utime(png, ns=(second + 5 * 10**8, second + 5 * 10**8))
        rewritten = owner.get(
            f"/pictures/{png_id}.png", headers={"If-None-Match": before.headers["etag"]}
        )

        monkeypatch.setattr(_serving, "ORIENTED_CACHE_SUFFIX", "_oriented-next")
        updated_app = owner.get(url, headers={"If-None-Match": etag})
    finally:
        owner.close()

    assert unchanged.status_code == 304
    assert rewritten.status_code == 200
    assert updated_app.status_code == 200


def test_a_watermarked_render_is_answered_304_until_the_watermark_changes(
    server, tmp_path
):
    """A reference-folder picture is watermarked on every request, so a
    matching If-None-Match is answered 304, and a new watermark gets a new
    picture although the file is the same."""
    folder = tmp_path / "refs"
    folder.mkdir()
    picture = folder / "plain.png"
    Image.new("RGB", (64, 64), (200, 30, 30)).save(picture, format="PNG")
    pic_id = _add_picture(
        server, str(picture), _add_reference_folder(server, str(folder))
    )
    mark = BytesIO()
    Image.new("RGBA", (32, 32), (0, 0, 255, 255)).save(mark, format="PNG")
    url = f"/pictures/{pic_id}.png"
    owner = _log_in(server)
    try:
        guest = bearer_client(server, mint_read_token(owner, "wm", watermark=True))
        first = guest.get(url)
        assert first.status_code == 200, first.text
        known = {"If-None-Match": first.headers.get("etag", "none")}
        again = guest.get(url, headers=known)

        uploaded = owner.post(
            "/users/me/watermark",
            files={"file": ("mark.png", mark.getvalue(), "image/png")},
        )
        assert uploaded.status_code == 200, uploaded.text
        remarked = guest.get(url, headers=known)
    finally:
        assert owner.delete("/users/me/watermark").status_code == 200
        owner.close()

    assert (again.status_code, again.content) == (304, b"")
    assert remarked.status_code == 200
    assert remarked.content != first.content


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
