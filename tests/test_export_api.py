"""Tests for the picture export (async ZIP) and project export (streaming ZIP) APIs."""

import gc
import json
import os
import sys
import tempfile
import time
import unicodedata
import zipfile
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageSequence, PngImagePlugin
from PIL.PngImagePlugin import PngInfo

from pixlstash.db_models import Face, Picture
from pixlstash.server import Server
from pixlstash.services import share_service
from pixlstash.utils.image_processing.image_utils import (
    WATERMARK_CACHE_SUFFIX,
    ImageUtils,
)
from pixlstash.utils import watermark as watermark_utils
from pixlstash.utils.service import export_utils
from pixlstash.utils.service.export_utils import (
    ExportUtils,
    safe_archive_stem,
    _FolderSink,
    _names_taken_in,
    _unique_export_stem,
)
from tests.utils import (
    API_PREFIX,
    bearer_client,
    mint_read_token,
    quiesce_background_work,
    upload_pictures_and_wait,
)

PICTURES_DIR = os.path.join(os.path.dirname(__file__), "..", "pictures")


def _setup():
    temp_dir = tempfile.TemporaryDirectory()
    image_root = os.path.join(temp_dir.name, "images")
    os.makedirs(image_root, exist_ok=True)
    server_config_path = os.path.join(temp_dir.name, "server-config.json")
    with open(server_config_path, "w") as f:
        f.write(json.dumps({"port": 8000}))
    server = Server(server_config_path)
    client = TestClient(server.api)
    resp = client.post(
        "/login", json={"username": "testuser", "password": "testpassword"}
    )
    assert resp.status_code == 200
    return temp_dir, client, server


def _upload_picture(client, filename="Bad1.png"):
    img_path = os.path.join(PICTURES_DIR, filename)
    with open(img_path, "rb") as f:
        result = upload_pictures_and_wait(
            client, [("file", (filename, f, "image/png"))]
        )
    assert result["status"] == "completed"
    return result["results"][0]["picture_id"]


def _wait_for_export(client, task_id, timeout_s=30, poll_interval=0.2):
    """Poll export status until completed or failed."""
    from tests.utils import API_PREFIX

    start = time.time()
    while time.time() - start < timeout_s:
        resp = client.get(
            f"{API_PREFIX}/pictures/export/status", params={"task_id": task_id}
        )
        assert resp.status_code == 200, resp.text
        status = resp.json().get("status")
        if status == "completed":
            return resp.json()
        if status == "failed":
            raise AssertionError(f"Export task failed: {resp.json()}")
        time.sleep(poll_interval)
    raise AssertionError(f"Export task did not complete within {timeout_s}s")


def test_pictures_export_produces_valid_zip():
    temp_dir, client, server = _setup()
    try:
        _upload_picture(client)

        resp = client.get("/pictures/export")
        assert resp.status_code == 200
        task_id = resp.json().get("task_id")
        assert task_id

        status = _wait_for_export(client, task_id)
        assert status["status"] == "completed"

        from tests.utils import API_PREFIX

        resp = client.get(f"{API_PREFIX}/pictures/export/download/{task_id}")
        assert resp.status_code == 200
        assert resp.headers["x-content-type-options"] == "nosniff"

        buf = BytesIO(resp.content)
        assert zipfile.is_zipfile(buf)
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_an_export_nobody_downloads_is_dropped_with_its_zip_by_a_later_export():
    """A ZIP export that ended long ago and was never downloaded is forgotten,
    and its file removed, when the next export starts. One that has just ended
    can still be downloaded."""
    from tests.utils import API_PREFIX

    temp_dir, client, server = _setup()
    try:
        _upload_picture(client)
        task_ids = []
        for _ in range(2):
            resp = client.get("/pictures/export")
            assert resp.status_code == 200, resp.text
            task_ids.append(resp.json()["task_id"])
            _wait_for_export(client, task_ids[-1])
        abandoned, recent = task_ids
        abandoned_dir = server.export_tasks[abandoned]["private_dir"]
        assert os.path.isdir(abandoned_dir)
        server.export_tasks[abandoned]["ended_epoch_ms"] -= 2 * 3600 * 1000

        resp = client.get("/pictures/export")
        assert resp.status_code == 200, resp.text
        _wait_for_export(client, resp.json()["task_id"])

        resp = client.get(
            f"{API_PREFIX}/pictures/export/status", params={"task_id": abandoned}
        )
        assert resp.status_code == 404, resp.text
        assert not os.path.lexists(abandoned_dir)
        resp = client.get(f"{API_PREFIX}/pictures/export/download/{recent}")
        assert resp.status_code == 200, resp.text
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_project_export_produces_valid_zip():
    temp_dir, client, server = _setup()
    try:
        resp = client.post("/projects", json={"name": "ExportTestProject"})
        assert resp.status_code == 200
        project_id = resp.json()["id"]

        resp = client.get(f"/projects/{project_id}/export")
        assert resp.status_code == 200
        assert "zip" in resp.headers.get("content-type", "").lower()
        assert resp.headers["x-content-type-options"] == "nosniff"

        buf = BytesIO(resp.content)
        with zipfile.ZipFile(buf) as zf:
            names = zf.namelist()
        assert any("project.json" in n for n in names)
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def _exported_pictures(client, project_id):
    """The picture members of a ZIP export and of a project export, by export."""
    from tests.utils import API_PREFIX

    resp = client.get(
        f"{API_PREFIX}/pictures/export",
        params={"keep_generation_data": "true", "caption_mode": "none"},
    )
    assert resp.status_code == 200, resp.text
    task_id = resp.json()["task_id"]
    _wait_for_export(client, task_id)
    resp = client.get(f"{API_PREFIX}/pictures/export/download/{task_id}")
    assert resp.status_code == 200, resp.text
    with zipfile.ZipFile(BytesIO(resp.content)) as zf:
        (zip_member,) = [zf.read(n) for n in zf.namelist()]
    resp = client.get(f"{API_PREFIX}/projects/{project_id}/export")
    assert resp.status_code == 200, resp.text
    with zipfile.ZipFile(BytesIO(resp.content)) as zf:
        (project_member,) = [zf.read(n) for n in zf.namelist() if "/pictures/" in n]
    return {"zip": zip_member, "project": project_member}


def _project_holding(client, pid) -> int:
    """A project whose one set holds picture *pid*."""
    from tests.utils import API_PREFIX

    resp = client.post(f"{API_PREFIX}/picture_sets", json={"name": "S"})
    set_id = resp.json()["picture_set"]["id"]
    resp = client.post(f"{API_PREFIX}/picture_sets/{set_id}/members/{pid}")
    assert resp.status_code == 200, resp.text
    project_id = client.post(f"{API_PREFIX}/projects", json={"name": "P"}).json()["id"]
    resp = client.patch(
        f"{API_PREFIX}/picture_sets/{set_id}", json={"project_id": project_id}
    )
    assert resp.status_code == 200, resp.text
    return project_id


def test_a_picture_dated_before_1980_is_exported():
    """A ZIP cannot hold a date before 1980. A file with one, such as a copy that
    lost its date and reads 1970, is exported with the earliest date instead of
    failing the whole export."""
    temp_dir, client, server = _setup()
    try:
        pid = _upload_picture(client)
        project_id = _project_holding(client, pid)
        path = os.path.join(
            server.vault.image_root,
            server.vault.db.run_immediate_read_task(
                lambda session: session.get(Picture, pid).file_path
            ),
        )
        os.utime(path, (86400, 86400))
        stored = Path(path).read_bytes()

        exported = _exported_pictures(client, project_id)

        assert exported == {"zip": stored, "project": stored}
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def _pixels(data: bytes) -> bytes:
    with Image.open(BytesIO(data)) as img:
        return img.convert("RGBA").tobytes()


def _upload_cut_out(client) -> int:
    """A picture whose bottom-right corner, where the watermark goes, is transparent."""
    img = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
    img.paste((200, 40, 40, 255), (0, 0, 256, 256))
    buf = BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    result = upload_pictures_and_wait(
        client, [("file", ("cut-out.png", buf, "image/png"))]
    )
    assert result["status"] == "completed"
    return result["results"][0]["picture_id"]


@pytest.mark.parametrize("picture", ["photo", "cut-out"])
def test_a_watermark_token_exports_its_pictures_watermarked(picture):
    """A token marked "watermark" exports what the picture route serves it,
    and a transparent corner does not hide the watermark; without the mark,
    and for the owner, an export carries the original."""
    from tests.utils import API_PREFIX

    temp_dir, client, server = _setup()
    try:
        pid = _upload_picture(client) if picture == "photo" else _upload_cut_out(client)
        project_id = _project_holding(client, pid)
        original = client.get(f"{API_PREFIX}/pictures/{pid}.png").content
        marked = bearer_client(server, mint_read_token(client, "wm", watermark=True))
        plain = bearer_client(
            server,
            mint_read_token(client, "plain", watermark=False, strip_metadata=False),
        )

        served = _pixels(marked.get(f"{API_PREFIX}/pictures/{pid}.png").content)
        assert served != _pixels(original)
        exported = _exported_pictures(marked, project_id)
        assert {k: _pixels(v) == served for k, v in exported.items()} == {
            "zip": True,
            "project": True,
        }

        for who in (client, plain):
            exported = _exported_pictures(who, project_id)
            assert {k: v == original for k, v in exported.items()} == {
                "zip": True,
                "project": True,
            }
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_a_watermark_token_is_refused_both_exports_when_no_watermark_is_available(
    monkeypatch,
):
    """With no custom watermark and no bundled Watermark.png, a token marked
    "watermark" gets neither export rather than the originals; the owner still
    exports them."""
    from tests.utils import API_PREFIX

    monkeypatch.setattr(share_service, "get_default_watermark_bytes", lambda: None)
    temp_dir, client, server = _setup()
    try:
        pid = _upload_picture(client)
        project_id = _project_holding(client, pid)
        marked = bearer_client(server, mint_read_token(client, "wm", watermark=True))

        resp = marked.get(
            f"{API_PREFIX}/pictures/export",
            params={"keep_generation_data": "true", "caption_mode": "none"},
        )
        assert resp.status_code == 200, resp.text
        task_id = resp.json()["task_id"]
        deadline = time.time() + 30
        while (
            status := marked.get(
                f"{API_PREFIX}/pictures/export/status", params={"task_id": task_id}
            ).json()["status"]
        ) == "in_progress" and time.time() < deadline:
            time.sleep(0.2)
        refused = {
            "zip": status,
            "project": marked.get(
                f"{API_PREFIX}/projects/{project_id}/export"
            ).status_code,
        }
        assert refused == {"zip": "failed", "project": 503}

        original = client.get(f"{API_PREFIX}/pictures/{pid}.png").content
        exported = _exported_pictures(client, project_id)
        assert {k: v == original for k, v in exported.items()} == {
            "zip": True,
            "project": True,
        }
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_a_watermarked_picture_or_share_link_is_refused_when_no_watermark_is_available(
    monkeypatch,
):
    """The exports' siblings: with no watermark available at all, the picture
    route and the share link answer a watermark token or link with a 503
    rather than the original; without the watermark both serve the original."""
    from tests.utils import API_PREFIX

    monkeypatch.setattr(watermark_utils, "get_default_watermark_bytes", lambda: None)
    monkeypatch.setattr(share_service, "get_default_watermark_bytes", lambda: None)
    temp_dir, client, server = _setup()
    try:
        pid = _upload_picture(client)
        original = client.get(f"{API_PREFIX}/pictures/{pid}.png").content
        served = {}
        for wm in (True, False):
            token = mint_read_token(
                client, f"token {wm}", watermark=wm, strip_metadata=False
            )
            link = mint_read_token(
                client,
                f"link {wm}",
                resource_type="picture",
                resource_id=pid,
                watermark=wm,
                strip_metadata=False,
            )
            responses = {
                "picture": bearer_client(server, token).get(
                    f"{API_PREFIX}/pictures/{pid}.png"
                ),
                # Absolute, so the conftest leaves the path unprefixed.
                "share link": TestClient(server.api).get(
                    f"http://testserver/share/{link}.png"
                ),
            }
            served[wm] = {
                k: r.status_code if r.status_code != 200 else r.content == original
                for k, r in responses.items()
            }
        assert served == {
            True: {"picture": 503, "share link": 503},
            False: {"picture": True, "share link": True},
        }
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_a_share_link_sends_a_photo_stored_on_its_side_upright():
    """A rotate writes only the EXIF orientation, which a browser applies to a
    JPEG and to no other format, so a link to a rotated PNG is sent turned,
    with or without a watermark, and keeps its text chunks."""
    temp_dir, client, server = _setup()
    try:
        text = PngInfo()
        text.add_text("Description", "kept")
        buf = BytesIO()
        Image.new("RGB", (40, 20), (255, 0, 0)).save(buf, format="PNG", pnginfo=text)
        result = upload_pictures_and_wait(
            client, [("file", ("wide.png", buf.getvalue(), "image/png"))]
        )
        assert result["status"] == "completed"
        pid = result["results"][0]["picture_id"]
        r = client.post(
            f"{API_PREFIX}/pictures/rotate",
            json={"picture_ids": [pid], "direction": "cw"},
        )
        assert r.json()["rotated_picture_ids"] == [pid], r.text

        served = {}
        for wm in (False, True):
            link = mint_read_token(
                client,
                f"link {wm}",
                resource_type="picture",
                resource_id=pid,
                watermark=wm,
                strip_metadata=False,
            )
            r = TestClient(server.api).get(f"http://testserver/share/{link}.png")
            assert r.status_code == 200, r.text
            with Image.open(BytesIO(r.content)) as shown:
                served[wm] = (shown.size, shown.text.get("Description"))
        assert served == {False: ((20, 40), "kept"), True: ((20, 40), "kept")}
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_a_share_link_keeps_the_text_exif_chunk_of_a_png_it_turns():
    """Pillow hands a tEXt chunk keyed ``exif`` over as bytes, not text."""
    temp_dir, client, server = _setup()
    try:
        exif = Image.Exif()
        exif[0x0112] = 6
        exif[0x0110] = "PixlCam 9000"  # Model
        text = PngInfo()
        text.add_text("exif", exif.tobytes())
        buf = BytesIO()
        Image.new("RGB", (40, 20)).save(buf, format="PNG", pnginfo=text)
        result = upload_pictures_and_wait(
            client, [("file", ("exif-text.png", buf.getvalue(), "image/png"))]
        )
        assert result["status"] == "completed"
        pid = result["results"][0]["picture_id"]
        link = mint_read_token(
            client,
            "link",
            resource_type="picture",
            resource_id=pid,
            strip_metadata=False,
        )

        r = TestClient(server.api).get(f"http://testserver/share/{link}.png")
        assert r.status_code == 200, r.text
        with Image.open(BytesIO(r.content)) as shown:
            assert (shown.size, shown.getexif().get(0x0110)) == (
                (20, 40),
                "PixlCam 9000",
            )
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


@pytest.mark.parametrize("watermark", ["missing", "available"])
def test_an_unmarked_cached_render_is_never_served_to_a_watermark_token(
    monkeypatch, watermark
):
    """A server once missing its watermark wrote the original's pixels into the
    watermark cache. A watermark token is refused while the watermark is still
    missing, and gets a freshly marked render once it is back - never the
    unmarked file. The owner still gets the original."""
    from tests.utils import API_PREFIX

    if watermark == "missing":
        monkeypatch.setattr(
            watermark_utils, "get_default_watermark_bytes", lambda: None
        )
    temp_dir, client, server = _setup()
    try:
        pid = _upload_picture(client)
        original = client.get(f"{API_PREFIX}/pictures/{pid}.png").content
        pic = server.vault.db.run_immediate_read_task(
            lambda session: Picture.find(session, id=pid)
        )[0]
        stem, ext = os.path.splitext(
            ImageUtils.resolve_picture_path(server.vault.image_root, pic.file_path)
        )
        # The suffix used before the fix, and with no watermark even today's.
        suffixes = ["_watermarked"]
        if watermark == "missing":
            suffixes.append(WATERMARK_CACHE_SUFFIX)
        for suffix in suffixes:
            planted = f"{stem}{suffix}{ext}"
            with open(planted, "wb") as f:
                f.write(original)
            future = time.time() + 60
            os.utime(planted, (future, future))

        marked = bearer_client(server, mint_read_token(client, "wm", watermark=True))
        resp = marked.get(f"{API_PREFIX}/pictures/{pid}.png")
        if watermark == "missing":
            assert resp.status_code == 503
        else:
            assert resp.status_code == 200
            assert _pixels(resp.content) != _pixels(original)
        assert client.get(f"{API_PREFIX}/pictures/{pid}.png").content == original
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_a_face_export_cuts_a_photo_stored_on_its_side_as_shown(tmp_path):
    """Face boxes are on the picture as shown, so a photo stored on its side
    is turned upright before its faces are cut out of it."""
    # As shown: a red top-left quarter on blue. Stored a quarter turn back,
    # with EXIF 6 to turn it upright again.
    shown = Image.new("RGB", (80, 80), "blue")
    shown.paste("red", (0, 0, 40, 40))
    exif = Image.Exif()
    exif[0x0112] = 6
    shown.transpose(Image.Transpose.ROTATE_90).save(tmp_path / "side.png", exif=exif)
    members = {}

    class Sink:
        def writestr(self, arcname, data):
            members[arcname] = data

    params = {
        "export_type_d": Picture.ExportType.FACE,
        "caption_mode_d": "none",
        "include_character_name_enabled": False,
        "scale_factor": 1.0,
    }
    face = SimpleNamespace(id=1, face_index=0, frame_index=0, bbox=[0, 0, 40, 40])
    server = SimpleNamespace(
        vault=SimpleNamespace(
            library_picture_path=lambda stored: str(tmp_path / stored)
        )
    )
    ExportUtils._write_export_pictures(
        Sink(),
        server,
        "t",
        {"t": {"processed": 0}},
        [SimpleNamespace(id=7, file_path="side.png")],
        params,
        {7: [face]},
        {},
        {},
    )

    with Image.open(BytesIO(members["image_00001_face_001.png"])) as crop:
        assert crop.convert("RGB").getpixel((20, 20)) == (255, 0, 0)


def _export_at_half_size(folder, name):
    """Run one stored picture through the export at Half size; its zip bytes."""
    members = {}

    class Sink:
        def writestr(self, arcname, data):
            members[arcname] = data

        def write(self, path, arcname):
            members[arcname] = Path(path).read_bytes()

    params = {
        "export_type_d": Picture.ExportType.FULL,
        "caption_mode_d": "none",
        "include_character_name_enabled": False,
        "scale_factor": 0.5,
        "keep_generation_data": False,
    }
    server = SimpleNamespace(
        vault=SimpleNamespace(library_picture_path=lambda stored: str(folder / stored))
    )
    ExportUtils._write_export_pictures(
        Sink(),
        server,
        "t",
        {"t": {"processed": 0}},
        [SimpleNamespace(id=7, file_path=name)],
        params,
        {},
        {},
        {},
    )
    return members[f"image_00001{Path(name).suffix}"]


@pytest.mark.parametrize("ext", [".gif", ".webp", ".png"])
def test_a_half_size_export_keeps_every_frame_of_an_animated_picture(tmp_path, ext):
    """A reduced-size export re-encodes an animated GIF, WebP or PNG frame by
    frame, with each frame's duration and the loop count."""
    colours = [(255, 0, 0), (0, 255, 0), (0, 0, 255)]
    frames = [Image.new("RGB", (80, 40), colour) for colour in colours]
    frames[0].save(
        tmp_path / f"anim{ext}",
        save_all=True,
        append_images=frames[1:],
        duration=[100, 200, 300],
        loop=3,
    )

    with Image.open(BytesIO(_export_at_half_size(tmp_path, f"anim{ext}"))) as out:
        assert out.info.get("loop") == 3
        seen = []
        for frame in ImageSequence.Iterator(out):
            red, green, blue = frame.convert("RGB").getpixel((20, 10))
            seen.append(
                (frame.size, frame.info.get("duration"), (red > 200, green > 200))
            )
    assert seen == [
        ((40, 20), 100, (True, False)),
        ((40, 20), 200, (False, True)),
        ((40, 20), 300, (False, False)),
    ]


@pytest.mark.parametrize(("count", "reduced"), [(8, True), (9, False)])
def test_a_half_size_export_keeps_the_file_of_an_animation_over_the_pixel_limit(
    tmp_path, monkeypatch, count, reduced
):
    """The limit counts the pixels of every frame at the exported size: eight
    40x20 frames are at it, and one more puts the original in the zip."""
    frames = [Image.new("RGB", (80, 40), (index * 25, 0, 0)) for index in range(count)]
    source = tmp_path / "anim.gif"
    frames[0].save(source, save_all=True, append_images=frames[1:], duration=100)
    # The limit is twice this value; one 80x40 frame is under it on its own.
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 3200)

    data = _export_at_half_size(tmp_path, "anim.gif")

    assert (data == source.read_bytes()) is not reduced
    with Image.open(BytesIO(data)) as out:
        assert out.n_frames == count
        assert out.size == ((40, 20) if reduced else (80, 40))


def _apng_frames(data):
    """Each frame of an APNG as (duration, RGBA at a centre pixel)."""
    with Image.open(BytesIO(data)) as png:
        return [
            (frame.info.get("duration"), frame.convert("RGBA").getpixel((10, 5)))
            for frame in ImageSequence.Iterator(png)
        ]


def _translucent_over_blended_apng(path):
    red = Image.new("RGBA", (40, 20), (255, 0, 0, 128))
    blue = Image.new("RGBA", (40, 20), (0, 0, 255, 128))
    red.save(
        path,
        save_all=True,
        append_images=[blue],
        duration=[100, 200],
        blend=PngImagePlugin.Blend.OP_OVER,
    )


def _apng_with_a_poster(path):
    poster = Image.new("RGB", (40, 20), (128, 128, 128))
    red = Image.new("RGB", (40, 20), (255, 0, 0))
    green = Image.new("RGB", (40, 20), (0, 255, 0))
    poster.save(
        path,
        save_all=True,
        append_images=[red, green],
        duration=[100, 200],
        default_image=True,
    )


@pytest.mark.parametrize("make", [_translucent_over_blended_apng, _apng_with_a_poster])
def test_a_half_size_apng_plays_as_the_original_does(tmp_path, make):
    """Frames come out of the reader whole, so each one replaces the last
    rather than being blended over it again, and a poster still (shown only
    where animation is not played) stays out of the frame timings."""
    make(tmp_path / "anim.png")
    expected = _apng_frames((tmp_path / "anim.png").read_bytes())

    exported = _apng_frames(_export_at_half_size(tmp_path, "anim.png"))

    assert [duration for duration, _ in exported] == [d for d, _ in expected]
    for (_, got), (_, want) in zip(exported, expected, strict=True):
        assert all(abs(a - b) <= 2 for a, b in zip(got, want, strict=True))


def test_a_half_size_gif_keeps_transparency_that_starts_after_an_opaque_frame(
    tmp_path,
):
    """A GIF whose first frame is opaque still clears to transparent in a
    later frame: the export keeps a transparent palette index throughout."""
    palette = [255, 0, 0, 0, 255, 0] + [0, 0, 0] * 254
    red = Image.new("P", (40, 20), 0)
    red.putpalette(palette)
    half_green = Image.new("P", (40, 20), 255)
    half_green.putpalette(palette)
    half_green.paste(1, (0, 0, 20, 20))
    red.save(
        tmp_path / "anim.gif",
        save_all=True,
        append_images=[half_green],
        duration=[100, 200],
        disposal=2,
        transparency=255,
        optimize=False,
    )

    with Image.open(BytesIO(_export_at_half_size(tmp_path, "anim.gif"))) as out:
        seen = [
            (
                frame.convert("RGBA").getpixel((2, 5)),
                frame.convert("RGBA").getpixel((17, 5)),
            )
            for frame in ImageSequence.Iterator(out)
        ]
    assert [(left[3], right[3]) for left, right in seen] == [(255, 255), (255, 0)]
    assert seen[0][0][:3] == (255, 0, 0)
    assert seen[1][0][:3] == (0, 255, 0)


@pytest.mark.parametrize("export_type", ["FACE", "FULL"])
def test_an_export_counts_the_pictures_it_leaves_out(tmp_path, caplog, export_type):
    """A face export cannot use a video, a file it cannot read or a file that is
    gone, and a stripping export cannot use a file it cannot walk. Each one is
    counted and logged, leaves no caption behind, and is not in ``processed``."""
    Image.new("RGB", (80, 80), "blue").save(tmp_path / "good.png")
    (tmp_path / "broken.png").write_bytes(
        (tmp_path / "good.png").read_bytes()[:40] + b"not a png chunk"
    )
    (tmp_path / "clip.mp4").write_bytes(b"not a real video")
    face_export = export_type == "FACE"
    names = ["good.png", "broken.png", "gone.png"]
    if face_export:
        names.append("clip.mp4")
    members = {}

    class Sink:
        def write(self, full_path, arcname):
            members[arcname] = Path(full_path).read_bytes()

        def writestr(self, arcname, data):
            members[arcname] = data

    def _face(index, bbox):
        return SimpleNamespace(id=index, face_index=index, frame_index=0, bbox=bbox)

    export_tasks = {"t": {"processed": 0}}
    server = SimpleNamespace(
        vault=SimpleNamespace(
            library_picture_path=lambda stored: str(tmp_path / stored)
        )
    )
    with caplog.at_level("WARNING", logger=export_utils.logger.name):
        left_out = ExportUtils._write_export_pictures(
            Sink(),
            server,
            "t",
            export_tasks,
            [
                SimpleNamespace(id=pid, file_path=name, description="a caption")
                for pid, name in enumerate(names, start=1)
            ],
            {
                "export_type_d": Picture.ExportType[export_type],
                "caption_mode_d": "description",
                "include_character_name_enabled": False,
                "scale_factor": 1.0,
                "keep_generation_data": False,
            },
            # The second row is the marker for "no further face".
            {1: [_face(0, [0, 0, 40, 40]), _face(-1, None)]},
            {},
            {},
        )

    written = (
        ["image_00001_face_001.png"]
        if face_export
        else ["image_00001.png", "image_00001.txt"]
    )
    assert sorted(members) == written
    assert left_out == len(names) - 1
    assert export_tasks["t"]["processed"] == 1
    for name in names[1:]:
        assert name in caplog.text


def test_box_sidecars_measure_a_photo_stored_on_its_side_as_shown():
    """Detection boxes are on the picture as shown, so the sidecars give the
    shown size and normalise the boxes by it."""
    # Stored 2000x1000 with EXIF 6: shown 1000 wide and 2000 tall.
    pic = SimpleNamespace(width=2000, height=1000, orientation=6, format="JPEG")
    dets = [SimpleNamespace(bbox=[0, 0, 250, 1000], label="dog", score=None)]
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        ExportUtils._write_detection_sidecar(zf, "coco", "coco.jpg", pic, dets, 1.0)
        ExportUtils._write_ideogram_sidecar(zf, "ideogram", pic, dets, None)

    with zipfile.ZipFile(buf) as zf:
        coco = json.loads(zf.read("coco.json"))
        ideogram = json.loads(zf.read("ideogram.json"))
    elements = ideogram["compositional_deconstruction"]["elements"]
    assert (coco["width"], coco["height"]) == (1000, 2000)
    # [ymin, xmin, ymax, xmax] on a 0-1000 grid of the shown picture.
    assert elements[0]["bbox"] == [0, 0, 500, 250]


# ---------------------------------------------------------------------------
# Zip member names must not escape the extraction directory (zip slip, CWE-22)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "hostile",
    [
        "../../evil",
        "..\\..\\evil",
        "/etc/passwd",
        "C:\\Windows\\system32\\evil",
        "....//....//evil",
        "..",
        ".",
        "",
        "  ..  ",
        ".hidden",
        "na\x00me",
    ],
)
def test_safe_archive_stem_cannot_escape(hostile):
    """``original_file_name`` is attacker-influenced at upload time and is used
    as a zip member name when exporting with original names. A member name is a
    relative path to the extracting tool, so traversal in it writes outside the
    recipient's extraction directory."""
    out = safe_archive_stem(hostile, "fallback")
    assert "/" not in out and "\\" not in out
    assert not out.startswith(".")
    assert out not in ("", ".", "..")
    assert "\x00" not in out
    # And it must stay a single component when joined for extraction.
    assert os.path.basename(out) == out


def test_safe_archive_stem_preserves_legitimate_names():
    """Over-sanitising is its own regression: non-ASCII names must survive."""
    assert safe_archive_stem("holiday_photo", "fb") == "holiday_photo"
    assert safe_archive_stem("café shot", "fb") == "café shot"
    assert safe_archive_stem("日本語", "fb") == "日本語"
    assert safe_archive_stem("a-b_c.1", "fb") == "a-b_c.1"


def test_export_to_folder_writes_caption_files_with_lf_like_the_zip(
    tmp_path, monkeypatch
):
    """A caption file is byte-for-byte the same in a folder as in a ZIP.

    The ZIP stores the text as given, with ``\n``. Text mode on Windows turns
    every ``\n`` into ``\r\n`` unless the write asks for no translation, so
    the folder export and the training dataset wrote CRLF there. The patched
    ``open`` does what Windows does, so this fails on every platform.
    """
    real_open = open

    def windows_open(file, mode="r", *args, newline=None, **kwargs):
        if "b" in mode:
            return real_open(file, mode, *args, **kwargs)
        return real_open(
            file, mode, *args, newline="\r\n" if newline is None else newline, **kwargs
        )

    monkeypatch.setattr(export_utils, "open", windows_open, raising=False)
    caption = "a red bicycle\nleaning on a wall\n"
    with _FolderSink(str(tmp_path)) as sink:
        sink.writestr("bike.txt", caption)
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("bike.txt", caption)
    with zipfile.ZipFile(buffer) as archive:
        from_zip = archive.read("bike.txt")

    assert (tmp_path / "bike.txt").read_bytes() == from_zip == caption.encode()


def test_an_exclusive_folder_sink_never_replaces_a_file(tmp_path):
    """The folder export's last guard (#4574): a name already in the folder,
    taken after the export picked its names, is refused, not overwritten."""
    source = tmp_path / "source.png"
    source.write_bytes(b"new")
    out = tmp_path / "out"
    out.mkdir()
    (out / "image_00001.png").write_bytes(b"old")
    (out / "image_00001.txt").write_text("old")

    with _FolderSink(str(out), exclusive=True) as sink:
        with pytest.raises(FileExistsError):
            sink.write(str(source), arcname="image_00001.png")
        with pytest.raises(FileExistsError):
            sink.writestr("image_00001.txt", "new")
        with pytest.raises(FileExistsError):
            sink.writestr("image_00001.png", b"new")
        sink.write(str(source), arcname="image_00002.png")
        sink.writestr("image_00002.txt", "caption\n")

    assert (out / "image_00001.png").read_bytes() == b"old"
    assert (out / "image_00001.txt").read_text() == "old"
    assert (out / "image_00002.png").read_bytes() == b"new"
    assert (out / "image_00002.txt").read_bytes() == b"caption\n"


def test_an_exclusive_folder_sink_removes_a_member_it_failed_to_finish(
    tmp_path, monkeypatch
):
    """A write that fails part-way leaves no truncated file behind to pass
    for a finished picture, and a file already there is still left alone."""
    source = tmp_path / "source.png"
    source.write_bytes(b"new picture bytes")
    out = tmp_path / "out"
    out.mkdir()

    def copy_half_then_fail(src, dst):
        dst.write(src.read(3))
        raise OSError("test-induced disk full")

    monkeypatch.setattr(export_utils.shutil, "copyfileobj", copy_half_then_fail)
    with _FolderSink(str(out), exclusive=True) as sink:
        with pytest.raises(OSError, match="disk full"):
            sink.write(str(source), arcname="image_00001.png")

    real_open = open

    def open_that_fails_mid_write(file, mode="r", *args, **kwargs):
        handle = real_open(file, mode, *args, **kwargs)
        if "x" not in mode:
            return handle

        def write_half_then_fail(data):
            real_write(data[:3])
            raise OSError("test-induced write failure")

        real_write = handle.write
        handle.write = write_half_then_fail
        return handle

    monkeypatch.setattr(export_utils, "open", open_that_fails_mid_write, raising=False)
    with _FolderSink(str(out), exclusive=True) as sink:
        with pytest.raises(OSError, match="write failure"):
            sink.writestr("image_00001.txt", "caption")
        with pytest.raises(OSError, match="write failure"):
            sink.writestr("image_00001.json", b"{}")
    monkeypatch.undo()
    assert os.listdir(out) == []

    (out / "image_00002.png").write_bytes(b"old")
    with _FolderSink(str(out), exclusive=True) as sink:
        with pytest.raises(FileExistsError):
            sink.write(str(source), arcname="image_00002.png")
    assert (out / "image_00002.png").read_bytes() == b"old"


def test_names_taken_in_a_folder_number_on_from_an_earlier_export(tmp_path):
    """Every stem in the folder is claimed, and only an export's own names,
    in any case, move the numbering: a camera's long date number does not."""
    for name in (
        "image_00003.png",
        "image_00012_2.jpg",
        "image_00020_face_001.png",
        "image_20240101.jpg",
        "IMAGE_00019.png",
        "Café.txt",
    ):
        (tmp_path / name).write_bytes(b"")

    claimed, highest = _names_taken_in(str(tmp_path))

    assert highest == 20
    assert _unique_export_stem("image_00003", claimed) == "image_00003_2"
    assert _unique_export_stem("image_00019", claimed) == "image_00019_2"
    assert _unique_export_stem("CAFÉ", claimed) == "CAFÉ_2"


# The MS-DOS device names Win32 resolves ahead of the filesystem. Only the
# ASCII spellings are here: the superscript ones the rewrite also covers
# (``COM¹``) are defensive and are deliberately not claimed against the real OS.
WINDOWS_DEVICE_NAMES = (
    ["CON", "PRN", "AUX", "NUL"]
    + [f"COM{digit}" for digit in range(1, 10)]
    + [f"LPT{digit}" for digit in range(1, 10)]
)


@pytest.mark.parametrize("device", WINDOWS_DEVICE_NAMES)
def test_safe_archive_stem_rewrites_windows_device_names(device):
    """A picture called ``NUL`` must not export as a member Windows cannot hold.

    Pure string behaviour, so it is checked on every platform: the rewrite is
    what the Windows shards then prove is sufficient.
    """
    for spelling in (device, device.lower(), device.title()):
        assert safe_archive_stem(spelling, "fallback") == f"{spelling}_"
        # An extension does not rescue the name - Win32 compares up to the
        # first dot - so the rewrite has to land on that first segment.
        assert safe_archive_stem(f"{spelling}.tar", "fallback") == f"{spelling}_.tar"
        # Trailing dots and spaces are stripped before the comparison.
        assert safe_archive_stem(f"{spelling}. ", "fallback") == f"{spelling}_"
        assert safe_archive_stem(f"{spelling} .tar", "fallback") == f"{spelling}_.tar"
    # Not a device, and must not be mangled: the name only matches whole.
    assert safe_archive_stem(f"{device}sole", "fb") == f"{device}sole"
    assert safe_archive_stem(f"my {device}", "fb") == f"my {device}"
    # An extension is never the reserved part: `report.aux` is an ordinary file.
    assert safe_archive_stem(device, "fb", is_extension=True) == device


@pytest.mark.skipif(
    sys.platform != "win32", reason="Only Windows resolves these names as devices"
)
@pytest.mark.parametrize("device", WINDOWS_DEVICE_NAMES)
def test_windows_really_loses_a_device_named_member_and_keeps_the_rewrite(
    device, tmp_path
):
    """Ask the real OS rather than trusting the list above.

    The un-rewritten name is the bug: on Windows the write is answered by the
    device, so it succeeds (or raises) and no file appears in the folder - a
    picture that left the export and never arrived. The rewritten name has to
    be an ordinary file. The four Windows shards are what make this runnable.
    """
    try:
        (tmp_path / f"{device}.jpg").write_bytes(b"picture")
    except OSError:
        # Either outcome is the bug being asserted: the device may refuse the
        # write, or answer it and report success. What matters is the assert
        # below - no file of that name appears in the folder.
        pass
    assert f"{device}.jpg" not in os.listdir(tmp_path), (
        f"{device}.jpg became a real file on this Windows build, so it is not a "
        "reserved device name here and does not belong in WINDOWS_DEVICE_NAMES."
    )

    rewritten = safe_archive_stem(device, "fallback")
    (tmp_path / f"{rewritten}.jpg").write_bytes(b"picture")
    assert f"{rewritten}.jpg" in os.listdir(tmp_path)


def test_unique_export_stem_never_hands_out_a_name_twice():
    """One picture must never be written over another (#1177 item 1).

    The third case is the bug: a per-stem counter alone turns the second
    ``photo`` into ``photo_2``, which is the name of a picture that already
    exists in the library. In a folder export that is one file silently
    replacing another; in a ZIP it is a duplicate member. The case-folded pair
    covers the case-insensitive filesystems the desktop build ships to.
    """
    claimed: dict = {}
    stems = ["photo", "photo", "photo_2", "Photo", "holiday", "photo_2"]
    handed_out = [_unique_export_stem(s, claimed) for s in stems]

    folded = [name.casefold() for name in handed_out]
    assert len(set(folded)) == len(folded), handed_out
    # The first claim of a name is that name; only later ones are suffixed.
    assert handed_out[0] == "photo"
    assert handed_out[4] == "holiday"


def test_unique_export_stem_separates_nfc_and_nfd_spellings():
    """Case-folding alone is not what "same file" means on macOS.

    APFS and HFS+ compare normalisation-insensitively as well as
    case-insensitively, so ``café.jpg`` composed (NFC, typed anywhere) and
    decomposed (NFD, the spelling a file arriving from a Mac carries) are one
    path - and a library holding both is ordinary rather than exotic. A
    case-folded-only key hands them the same name and the second export copy
    silently replaces the first, which is the very bug this function exists
    for. The names handed out must therefore differ after normalisation, not
    merely as Python strings.
    """
    composed = "\u00e9clair"  # NFC
    decomposed = "e\u0301clair"  # NFD - the same file name on APFS/HFS+
    assert composed != decomposed
    claimed: dict = {}
    handed_out = [_unique_export_stem(stem, claimed) for stem in (composed, decomposed)]
    normalised = [unicodedata.normalize("NFC", name) for name in handed_out]
    assert len(set(normalised)) == 2, handed_out
    assert handed_out[0] == composed


def test_unique_export_stem_stays_linear_on_a_large_duplicate_run():
    """Claiming names must not degrade into a rescan per picture: a library of
    identically-named originals is the normal case this guard exists for, not
    an exotic one."""
    claimed: dict = {}
    handed_out = [_unique_export_stem("photo", claimed) for _ in range(2000)]
    assert len(set(handed_out)) == 2000
    # One key per name handed out, plus nothing else: no accumulating scan
    # state, which is what would make this quadratic.
    assert len(claimed) == 2000


@pytest.mark.parametrize("letter", ["n", "é", "\U0001f600"])
def test_unique_export_stem_keeps_a_suffixed_long_name_within_the_limit(letter):
    """Two pictures with the same long original name must both export.

    On Windows the export failed with "Invalid argument" at the second
    picture: its ``_2`` name was 256 characters, one more than a folder entry
    may hold. The cut counts UTF-8 bytes and must not split a character.
    """
    stem = "photo_" + letter * (250 - 6)
    stem = stem.encode()[:250].decode("utf-8", "ignore")
    claimed: dict = {}
    handed_out = [_unique_export_stem(stem, claimed, ext=".png") for _ in range(12)]

    assert handed_out[0] == stem
    assert len(set(handed_out)) == 12, handed_out
    for name in handed_out:
        assert len(f"{name}.png".encode()) <= 255, name
        assert name.startswith("photo_" + letter), name
    assert handed_out[1].endswith("_2") and handed_out[11].endswith("_12")


def test_unique_export_stem_stays_linear_when_long_names_share_a_cut(monkeypatch):
    """Long names that differ only at the end, such as a prompt cut short and
    a counter, are cut to the same head once they need a suffix. Wrong if
    each one rescans the suffixes the others already took: a large export of
    such names then slows down with the square of its size."""
    calls = 0

    def counting_normalize(form, value):
        nonlocal calls
        calls += 1
        return unicodedata.normalize(form, value)

    monkeypatch.setattr(
        "pixlstash.utils.service.export_utils.unicodedata",
        SimpleNamespace(normalize=counting_normalize),
    )
    stems = ["a" * 245 + f"{i:06d}" for i in range(300)]
    claimed: dict = {}
    handed_out = [
        _unique_export_stem(stem, claimed, ext=".png") for stem in stems + stems
    ]

    assert handed_out[:300] == stems
    assert len({name.casefold() for name in handed_out}) == 600
    assert all(len(f"{name}.png".encode()) <= 255 for name in handed_out)
    # A few name checks per picture, not one per suffix taken before it.
    assert calls <= 8 * len(handed_out), calls


def test_abort_stops_an_export_on_the_server(monkeypatch):
    """Abort in the app used to stop only the progress card. The server still
    built the whole ZIP, or wrote every picture into the folder and opened it.
    A cancel now stops the export before its next picture."""
    from unittest import mock

    temp_dir, client, server = _setup()
    try:
        _upload_picture(client)
        _upload_picture(client, "Bad2.png")
        prepare = ExportUtils._prepare_feature_maps_and_total
        answers = []

        def cancel_once_prepared(srv, pics, params):
            # The person presses Abort while the export is running.
            result = prepare(srv, pics, params)
            (task_id,) = [
                tid
                for tid, task in srv.export_tasks.items()
                if task["status"] == "in_progress"
            ]
            resp = client.post(f"{API_PREFIX}/pictures/export/cancel/{task_id}")
            answers.append((resp.status_code, resp.json()))
            return result

        monkeypatch.setattr(
            ExportUtils,
            "_prepare_feature_maps_and_total",
            staticmethod(cancel_once_prepared),
        )
        tmp_root = tempfile.gettempdir()
        before = set(os.listdir(tmp_root))

        resp = client.get("/pictures/export")
        assert resp.status_code == 200, resp.text
        zip_task = resp.json()["task_id"]
        status = client.get(
            f"{API_PREFIX}/pictures/export/status", params={"task_id": zip_task}
        ).json()
        assert status["status"] == "cancelled", status
        assert status["processed"] == 0, status
        resp = client.get(f"{API_PREFIX}/pictures/export/download/{zip_task}")
        assert resp.status_code == 404, resp.text
        left = [
            name
            for name in set(os.listdir(tmp_root)) - before
            if name.startswith(f"pixlstash_export_{zip_task}")
        ]
        assert left == [], left

        destination = os.path.join(temp_dir.name, "destination")
        os.makedirs(destination)
        with mock.patch(
            "pixlstash.utils.service.export_utils.open_in_file_manager",
            return_value=True,
        ) as opener:
            resp = client.post(
                "/pictures/export/folder", params={"destination": destination}
            )
            assert resp.status_code == 200, resp.text
            folder_task = resp.json()["task_id"]
            status = client.get(
                f"{API_PREFIX}/pictures/export/status",
                params={"task_id": folder_task},
            ).json()
            assert status["status"] == "cancelled", status
            opener.assert_not_called()
        assert os.listdir(destination) == []
        assert answers == [(200, {"status": "in_progress"})] * 2
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_a_cancel_during_the_last_picture_still_stops_the_export(monkeypatch):
    """The cancel check ran only before each picture. A cancel taken while the
    last picture was written (every one-picture export) was missed: the ZIP was
    still published and the folder still opened. A cancel taken while the
    folder was opened was accepted as in progress, then never seen: it must
    be told it came too late."""
    from unittest import mock

    temp_dir, client, server = _setup()
    try:
        _upload_picture(client)
        _upload_picture(client, "Bad2.png")
        write = ExportUtils._write_export_pictures
        answers = []

        def cancel_after_the_last_check(sink, srv, task_id, *args):
            write(sink, srv, task_id, *args)
            # Abort arrives after the loop checked for the last time.
            resp = client.post(f"{API_PREFIX}/pictures/export/cancel/{task_id}")
            answers.append((resp.status_code, resp.json()))

        monkeypatch.setattr(
            ExportUtils,
            "_write_export_pictures",
            staticmethod(cancel_after_the_last_check),
        )
        tmp_root = tempfile.gettempdir()
        before = set(os.listdir(tmp_root))

        resp = client.get("/pictures/export")
        assert resp.status_code == 200, resp.text
        zip_task = resp.json()["task_id"]
        status = client.get(
            f"{API_PREFIX}/pictures/export/status", params={"task_id": zip_task}
        ).json()
        assert status["status"] == "cancelled", status
        resp = client.get(f"{API_PREFIX}/pictures/export/download/{zip_task}")
        assert resp.status_code == 404, resp.text
        left = [
            name
            for name in set(os.listdir(tmp_root)) - before
            if name.startswith(f"pixlstash_export_{zip_task}")
        ]
        assert left == [], left

        destination = os.path.join(temp_dir.name, "destination")
        os.makedirs(destination)
        with mock.patch(
            "pixlstash.utils.service.export_utils.open_in_file_manager",
            return_value=True,
        ) as opener:
            resp = client.post(
                "/pictures/export/folder", params={"destination": destination}
            )
            assert resp.status_code == 200, resp.text
            folder_task = resp.json()["task_id"]
            status = client.get(
                f"{API_PREFIX}/pictures/export/status",
                params={"task_id": folder_task},
            ).json()
            assert status["status"] == "cancelled", status
            opener.assert_not_called()
        # Every picture was written before the cancel, and they stay.
        assert len(os.listdir(destination)) >= 2
        assert answers == [(200, {"status": "in_progress"})] * 2

        monkeypatch.setattr(ExportUtils, "_write_export_pictures", staticmethod(write))
        late = []

        def cancel_while_opening(path):
            task_id = next(
                tid
                for tid, task in server.export_tasks.items()
                if task.get("mode") == "folder" and task["status"] == "in_progress"
            )
            resp = client.post(f"{API_PREFIX}/pictures/export/cancel/{task_id}")
            late.append((resp.status_code, resp.json()))
            return True

        late_destination = os.path.join(temp_dir.name, "late-destination")
        os.makedirs(late_destination)
        with mock.patch(
            "pixlstash.utils.service.export_utils.open_in_file_manager",
            side_effect=cancel_while_opening,
        ) as opener:
            resp = client.post(
                "/pictures/export/folder", params={"destination": late_destination}
            )
            assert resp.status_code == 200, resp.text
            late_task = resp.json()["task_id"]
            status = client.get(
                f"{API_PREFIX}/pictures/export/status",
                params={"task_id": late_task},
            ).json()
            opener.assert_called_once()
        assert late == [(200, {"status": "completed"})]
        assert status["status"] == "completed", status
        assert status["opened"] is True, status
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_cancel_drops_a_finished_export_and_refuses_an_unknown_one():
    temp_dir, client, server = _setup()
    try:
        _upload_picture(client)
        resp = client.get("/pictures/export")
        assert resp.status_code == 200, resp.text
        task_id = resp.json()["task_id"]
        _wait_for_export(client, task_id)
        private_dir = server.export_tasks[task_id]["private_dir"]
        assert os.path.isdir(private_dir)

        resp = client.post(f"{API_PREFIX}/pictures/export/cancel/{task_id}")
        assert resp.status_code == 200, resp.text
        assert resp.json() == {"status": "completed"}
        assert not os.path.lexists(private_dir)
        resp = client.get(f"{API_PREFIX}/pictures/export/download/{task_id}")
        assert resp.status_code == 404, resp.text

        resp = client.post(f"{API_PREFIX}/pictures/export/cancel/nonexistent-task")
        assert resp.status_code == 404, resp.text
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_export_status_unknown_task_returns_404():
    temp_dir, client, server = _setup()
    try:
        from tests.utils import API_PREFIX

        resp = client.get(
            f"{API_PREFIX}/pictures/export/status",
            params={"task_id": "nonexistent-task-id"},
        )
        assert resp.status_code == 404
    finally:
        server.close()
        temp_dir.cleanup()


def _archive_names(client, params):
    """The export's file names, in the archive's order."""
    resp = client.get(
        "/pictures/export",
        params=params + [("caption_mode", "none"), ("use_original_file_names", "true")],
    )
    assert resp.status_code == 200, resp.text
    task_id = resp.json()["task_id"]
    _wait_for_export(client, task_id)
    resp = client.get(f"{API_PREFIX}/pictures/export/download/{task_id}")
    assert resp.status_code == 200
    with zipfile.ZipFile(BytesIO(resp.content)) as zf:
        return zf.namelist()


def _exported_stems(client, params):
    return sorted(os.path.splitext(n)[0] for n in _archive_names(client, params))


def test_a_search_view_exports_the_pictures_the_search_returns(monkeypatch):
    temp_dir, client, server = _setup()
    try:
        # No query embeddings: the tags alone decide what answers.
        monkeypatch.setattr(server.vault, "generate_text_embedding", lambda q: None)
        monkeypatch.setattr(
            server.vault, "generate_clip_text_embedding", lambda q: None
        )
        lighthouse = _upload_picture(client, "Bad1.png")
        whale = _upload_picture(client, "Bad2.png")
        stems = {lighthouse: "Bad1", whale: "Bad2"}
        tags = {
            lighthouse: ["lighthouse", "cliff", "fog", "outdoors", "no_humans"],
            # A weak tag match for "lighthouse", under the tag floor.
            whale: ["whale", "ocean", "water", "splash", "outdoors", "no_humans"],
        }
        for picture_id, picture_tags in tags.items():
            for tag in picture_tags:
                resp = client.post(f"/pictures/{picture_id}/tags", json={"tag": tag})
                assert resp.status_code == 200, resp.text

        resp = client.get("/pictures/search", params={"query": "lighthouse"})
        assert resp.status_code == 200, resp.text
        searched = [row["id"] for row in resp.json()]
        assert searched == [lighthouse]
        assert _exported_stems(client, [("query", "lighthouse")]) == sorted(
            stems[picture_id] for picture_id in searched
        )

        # An export by ``id=`` does not list, so the view's filter, sort and
        # flags it carries are not read and not refused. A search export reads
        # them through the search (#3048), so a malformed one is refused.
        unread = [
            ("favourite", "maybe"),
            ("set_mode", "maybe"),
            ("sort", "maybe"),
            ("descending", "maybe"),
            ("min_score", "abc"),
        ]
        assert _exported_stems(client, [("id", lighthouse)] + unread) == ["Bad1"]
        for malformed in unread:
            resp = client.get(
                "/pictures/export", params=[("query", "lighthouse"), malformed]
            )
            assert resp.status_code in (400, 422), (malformed, resp.text)
        # The search answers a likeness sort with no reference, unsorted, so a
        # search export takes it too rather than refusing what the grid shows.
        likeness = [("query", "lighthouse"), ("sort", "CHARACTER_LIKENESS")]
        resp = client.get("/pictures/search", params=likeness)
        assert [row["id"] for row in resp.json()] == [lighthouse], resp.text
        assert _exported_stems(client, likeness) == ["Bad1"]
        # A search ranks what the listing returns, so a key the listing
        # refuses is refused for a search and its export alike.
        refused = [("query", "lighthouse"), ("full_sha", "x")]
        for path in ("/pictures/search", "/pictures/export"):
            resp = client.get(path, params=refused)
            assert resp.status_code == 400, (path, resp.text)
            assert resp.json()["detail"] == "Cannot filter pictures by 'full_sha'"
        # Every export reads only_deleted, so a malformed one is still refused.
        for scope in ([("id", lighthouse)], [("query", "lighthouse")]):
            resp = client.get(
                "/pictures/export", params=scope + [("only_deleted", "maybe")]
            )
            assert (resp.status_code, resp.json().get("detail")) == (
                422,
                "Invalid boolean 'maybe'",
            ), scope
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_a_search_view_in_a_set_person_project_or_filter_exports_what_search_returns(
    monkeypatch,
):
    temp_dir, client, server = _setup()
    try:
        # No query embeddings: the tags alone decide what answers.
        monkeypatch.setattr(server.vault, "generate_text_embedding", lambda q: None)
        monkeypatch.setattr(
            server.vault, "generate_clip_text_embedding", lambda q: None
        )
        files = ["Bad1.png", "Bad2.png", "Reference1.png", "Reference2.png"]
        ids = [_upload_picture(client, name) for name in files]
        # The background smart scorer would fill in the smart scores the
        # "smart score" view relies on being unset.
        quiesce_background_work(server)
        stems = {pid: os.path.splitext(name)[0] for pid, name in zip(ids, files)}
        scored, in_person, in_library, unmatched = ids
        for pid in (scored, in_person, in_library):
            for tag in ["lighthouse", "cliff", "fog", "outdoors"]:
                resp = client.post(f"/pictures/{pid}/tags", json={"tag": tag})
                assert resp.status_code == 200, resp.text
        for tag in ["whale", "ocean", "water", "splash"]:
            resp = client.post(f"/pictures/{unmatched}/tags", json={"tag": tag})
            assert resp.status_code == 200, resp.text

        # A set of two matches and the picture that does not match.
        set_id = client.post("/picture_sets", json={"name": "Coast"}).json()[
            "picture_set"
        ]["id"]
        for pid in (scored, in_person, unmatched):
            resp = client.post(f"/picture_sets/{set_id}/members/{pid}")
            assert resp.status_code == 200, resp.text
        project_id = _project_holding(client, scored)
        resp = client.patch(f"/pictures/{scored}", json={"score": 5})
        assert resp.status_code == 200, resp.text
        resp = client.patch(f"/pictures/{in_person}", json={"score": 2})
        assert resp.status_code == 200, resp.text
        char_id = client.post("/characters", json={"name": "Keeper"}).json()[
            "character"
        ]["id"]

        def link_face(session):
            # face_index away from 0, clear of an asynchronously detected face.
            session.add(
                Face(
                    picture_id=in_person,
                    frame_index=0,
                    face_index=5,
                    character_id=char_id,
                    bbox=[0, 0, 64, 64],
                )
            )
            session.commit()

        server.vault.db.run_task(link_face)

        def score_smartly(session):
            session.get(Picture, in_library).smart_score = 4.5
            session.commit()

        server.vault.db.run_task(score_smartly)

        def import_from_a_folder(session):
            session.get(Picture, in_library).import_source_folder = "/imports/coast"
            session.commit()

        server.vault.db.run_task(import_from_a_folder)

        lookout = client.post("/characters", json={"name": "Lookout"}).json()[
            "character"
        ]["id"]

        def link_lookout(session):
            session.add(
                Face(
                    picture_id=scored,
                    frame_index=0,
                    face_index=5,
                    character_id=lookout,
                    bbox=[0, 0, 64, 64],
                )
            )
            session.commit()

        server.vault.db.run_task(link_lookout)

        # Each view, and what its search answers. Before #3048 the set view
        # exported the whole set and the rest exported all three matches.
        views = {
            "set": ([("set_id", set_id)], [scored, in_person]),
            "person": ([("character_id", char_id)], [in_person]),
            "person in a set": (
                [("set_id", set_id), ("character_id", char_id)],
                [in_person],
            ),
            "project": ([("project_id", project_id)], [scored]),
            "min score": ([("min_score", 3)], [scored]),
            "max score": ([("max_score", 4)], [in_person]),
            # With a range, unscored adds the unrated to it, also once sorted.
            "max score or unscored, sorted": (
                [("max_score", 4), ("unscored", 1), ("sort", "DATE")],
                [in_person, in_library],
            ),
            "smart score": ([("smart_score_bucket", "4-5")], [in_library]),
            # Bad2.png is 1792x2304, the only one of 4 megapixels or more.
            "resolution": ([("resolution_bucket", "4-8mp")], [in_person]),
            # A filter only the listing reads.
            "import folder": (
                [("import_source_folder", "/imports/coast")],
                [in_library],
            ),
            # The grid takes a difference of people from the lowest id,
            # whatever order the request names them in.
            "people, difference": (
                [
                    ("character_ids", lookout),
                    ("character_ids", char_id),
                    ("character_mode", "difference"),
                ],
                [in_person],
            ),
        }
        for name, (view, expected) in views.items():
            params = [("query", "lighthouse")] + view
            resp = client.get("/pictures/search", params=params)
            assert resp.status_code == 200, (name, resp.text)
            searched = sorted(row["id"] for row in resp.json())
            assert searched == sorted(expected), name
            assert _exported_stems(client, params) == sorted(
                stems[pid] for pid in searched
            ), name
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_a_search_in_a_large_set_stays_under_the_sqlite_variable_limit(monkeypatch):
    """The search tests its candidates twice, and binds none of them inline.

    SQLite builds differ in how many variables one statement may bind (32766
    on most, 999 on old ones); this test pins the limit to 999, so a set of
    600 bound twice would raise "too many SQL variables".
    """
    import sqlite3

    from sqlalchemy import event as sa_event
    from sqlalchemy import insert as sa_insert

    from pixlstash.db_models import PictureSetMember

    temp_dir, client, server = _setup()
    try:
        monkeypatch.setattr(server.vault, "generate_text_embedding", lambda q: None)
        monkeypatch.setattr(
            server.vault, "generate_clip_text_embedding", lambda q: None
        )
        lighthouse = _upload_picture(client, "Bad1.png")
        # No sweep may pick up the seeded rows, whose files do not exist.
        quiesce_background_work(server)
        for tag in ["lighthouse", "cliff", "fog", "outdoors"]:
            resp = client.post(f"/pictures/{lighthouse}/tags", json={"tag": tag})
            assert resp.status_code == 200, resp.text
        set_id = client.post("/picture_sets", json={"name": "Coast"}).json()[
            "picture_set"
        ]["id"]
        others = range(lighthouse + 1, lighthouse + 601)

        def seed(session):
            session.execute(
                sa_insert(Picture),
                [
                    {"id": i, "deleted": False, "file_path": f"/x/{i}.png"}
                    for i in others
                ],
            )
            session.execute(
                sa_insert(PictureSetMember),
                [{"set_id": set_id, "picture_id": i} for i in [lighthouse, *others]],
            )
            session.commit()

        server.vault.db.run_task(seed)

        engine = server.vault.db._engine

        def _set_limit(dbapi_conn, _record):
            dbapi_conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)

        sa_event.listen(engine, "connect", _set_limit)
        engine.dispose()
        try:
            resp = client.get(
                "/pictures/search", params={"query": "lighthouse", "set_id": set_id}
            )
        finally:
            sa_event.remove(engine, "connect", _set_limit)
            engine.dispose()
        assert resp.status_code == 200, resp.text
        assert [row["id"] for row in resp.json()] == [lighthouse]
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_pictures_export_takes_stack_covers_unless_asked_for_whole_stacks():
    temp_dir, client, server = _setup()
    try:
        cover = _upload_picture(client, "Bad1.png")
        member = _upload_picture(client, "Bad2.png")
        loose = _upload_picture(client, "Reference1.png")
        resp = client.post("/stacks", json={"picture_ids": [cover, member]})
        assert resp.status_code == 200, resp.text
        # A new stack sorts by the default cover order (#3318), which picks
        # either of these by size and date; Make cover pins the one this test
        # names, as a person choosing the cover would.
        stack_id = resp.json()["id"]
        resp = client.patch(f"/stacks/{stack_id}/members/{cover}", json={"position": 0})
        assert resp.status_code == 200, resp.text
        # The grid sends a collapsed stack as its cover's id alone.
        selection = [("id", cover)]
        whole = [("include_stack_members", "true")]

        assert _exported_stems(client, []) == ["Bad1", "Reference1"]
        # An export takes no paging: a stray `offset`/`limit` in its URL (the
        # grid's filter string) neither cuts the export nor fails its task.
        assert _exported_stems(client, [("offset", "1")]) == ["Bad1", "Reference1"]
        assert _exported_stems(client, [("offset", "abc")]) == ["Bad1", "Reference1"]
        assert _exported_stems(client, [("limit", "1")]) == ["Bad1", "Reference1"]
        assert _exported_stems(client, selection) == ["Bad1"]
        # Members picked from an expanded stack are named one by one, and
        # each of them is exported.
        picked = [("id", cover), ("id", member)]
        assert _exported_stems(client, picked) == ["Bad1", "Bad2"]
        assert _exported_stems(client, whole) == ["Bad1", "Bad2", "Reference1"]
        assert _exported_stems(client, selection + whole) == ["Bad1", "Bad2"]
        # The archive keeps the order the selection names, a cover in its
        # stack's place; ``Picture.find`` answers in database order.
        assert _archive_names(client, [("id", loose), ("id", cover)]) == [
            "Reference1.png",
            "Bad1.png",
        ]
        assert _archive_names(client, [("id", cover), ("id", loose)]) == [
            "Bad1.png",
            "Reference1.png",
        ]

        # A whole set view exports what the grid shows: its filters apply.
        resp = client.patch(f"/pictures/{cover}", json={"score": 4})
        assert resp.status_code == 200, resp.text
        resp = client.post("/picture_sets", json={"name": "Export"})
        assert resp.status_code == 200, resp.text
        set_id = resp.json()["picture_set"]["id"]
        resp = client.post(
            f"/picture_sets/{set_id}/members", json={"picture_ids": [cover, loose]}
        )
        assert resp.status_code == 200, resp.text
        in_set = [("set_id", set_id)]
        rated = [("min_score", "3")]

        assert _exported_stems(client, in_set) == ["Bad1", "Reference1"]
        assert _exported_stems(client, in_set + rated) == ["Bad1"]
        assert _exported_stems(client, in_set + rated + whole) == ["Bad1", "Bad2"]
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_a_selection_in_the_scrapheap_exports_the_selected_pictures():
    """A selection names its pictures with ``id=`` alone, without the
    Scrapheap view's ``character_id``; the named pictures are exported whether
    or not they are in the Scrapheap, and a token still gets only its grant."""
    temp_dir, client, server = _setup()
    try:
        live = _upload_picture(client, "Bad1.png")
        binned = _upload_picture(client, "Bad2.png")
        assert client.delete(f"/pictures/{binned}").status_code == 200
        selection = [("id", live), ("id", binned)]

        assert _exported_stems(client, selection) == ["Bad1", "Bad2"]

        resp = client.post("/picture_sets", json={"name": "Shared"})
        assert resp.status_code == 200, resp.text
        set_id = resp.json()["picture_set"]["id"]
        resp = client.post(
            f"/picture_sets/{set_id}/members", json={"picture_ids": [live]}
        )
        assert resp.status_code == 200, resp.text
        token = mint_read_token(
            client, "set link", resource_type="picture_set", resource_id=set_id
        )

        assert _exported_stems(bearer_client(server, token), selection) == ["Bad1"]
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_a_whole_stack_export_stays_on_its_pictures_side_of_the_scrapheap():
    """With ``include_stack_members`` a binned picture brings its binned stack
    members and a live one its live members, never the other side's."""
    temp_dir, client, server = _setup()
    try:
        live = _upload_picture(client, "Bad1.png")
        binned = _upload_picture(client, "Bad2.png")
        resp = client.post("/stacks", json={"picture_ids": [live, binned]})
        assert resp.status_code == 200, resp.text
        assert client.delete(f"/pictures/{binned}").status_code == 200
        whole = [("include_stack_members", "true")]

        assert _exported_stems(client, [("id", binned)] + whole) == ["Bad2"]
        assert _exported_stems(client, [("id", live)] + whole) == ["Bad1"]
        assert _exported_stems(client, [("only_deleted", "true")] + whole) == ["Bad2"]
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_the_whole_scrapheap_view_exports_its_pictures():
    """With nothing selected the grid exports its view, which the Scrapheap
    names with ``only_deleted=true``."""
    temp_dir, client, server = _setup()
    try:
        _upload_picture(client, "Bad1.png")
        binned = _upload_picture(client, "Bad2.png")
        assert client.delete(f"/pictures/{binned}").status_code == 200

        assert _exported_stems(client, [("only_deleted", "true")]) == ["Bad2"]
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_a_binned_stack_exports_each_binned_picture():
    """The Scrapheap lists every binned picture on its own, never a stack's
    cover alone, so an export without whole stacks takes each one."""
    temp_dir, client, server = _setup()
    try:
        first = _upload_picture(client, "Bad1.png")
        second = _upload_picture(client, "Bad2.png")
        resp = client.post("/stacks", json={"picture_ids": [first, second]})
        assert resp.status_code == 200, resp.text
        for picture_id in (first, second):
            assert client.delete(f"/pictures/{picture_id}").status_code == 200
        selection = [("id", first), ("id", second)]

        assert _exported_stems(client, selection) == ["Bad1", "Bad2"]
        assert _exported_stems(client, [("only_deleted", "true")]) == ["Bad1", "Bad2"]
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_a_selection_named_in_the_body_exports_only_its_pictures():
    """A selection's ids go in the body, so a large one makes no URL a proxy
    refuses (#3496); the options stay in the query string."""
    temp_dir, client, server = _setup()
    try:
        chosen = _upload_picture(client, "Bad1.png")
        _upload_picture(client, "Bad2.png")
        resp = client.post(
            "/pictures/export",
            params={"caption_mode": "none", "use_original_file_names": "true"},
            json={"picture_ids": [chosen]},
        )
        assert resp.status_code == 200, resp.text
        task_id = resp.json()["task_id"]
        _wait_for_export(client, task_id)
        resp = client.get(f"{API_PREFIX}/pictures/export/download/{task_id}")
        assert resp.status_code == 200
        with zipfile.ZipFile(BytesIO(resp.content)) as zf:
            assert [os.path.splitext(n)[0] for n in zf.namelist()] == ["Bad1"]

        # No ids would read as the whole library.
        resp = client.post("/pictures/export", json={"picture_ids": []})
        assert resp.status_code == 422, resp.text
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


# ---------------------------------------------------------------------------
# Export to folder (#291): writes straight onto the host disk instead of
# packaging a ZIP to download, then opens the destination in the host file
# manager.
# ---------------------------------------------------------------------------


def test_pictures_export_folder_writes_files_and_opens_it():
    from unittest import mock

    temp_dir, client, server = _setup()
    try:
        _upload_picture(client)
        destination = os.path.join(temp_dir.name, "destination")
        os.makedirs(destination, exist_ok=True)

        with mock.patch(
            "pixlstash.utils.service.export_utils.open_in_file_manager",
            return_value=True,
        ) as opener:
            resp = client.post(
                "/pictures/export/folder", params={"destination": destination}
            )
            assert resp.status_code == 200, resp.text
            task_id = resp.json().get("task_id")
            assert task_id

            status = _wait_for_export(client, task_id)
            assert status["status"] == "completed"
            assert status.get("download_url") is None
            assert status.get("opened") is True
            # GET /pictures/export/status is any_token - a share token polls
            # its own ZIP export through it - so the folder export's absolute
            # host destination must not come back in that payload (#1177 item
            # 12). The caller supplied it; it has nothing to learn from it.
            assert "destination" not in status, status
            # The route resolves the path; on macOS /var is /private/var.
            resolved = os.path.realpath(destination)
            assert destination not in json.dumps(status)
            assert resolved not in json.dumps(status)

            opener.assert_called_once_with(resolved)

        written = [
            f
            for f in os.listdir(destination)
            if os.path.isfile(os.path.join(destination, f))
        ]
        assert written, "expected at least one exported file in the destination"

        # A folder export's task is collected on the first "completed" status
        # read (there is no download step to trigger it) - a second status
        # poll must 404, not report the same task forever.
        from tests.utils import API_PREFIX

        resp = client.get(
            f"{API_PREFIX}/pictures/export/status", params={"task_id": task_id}
        )
        assert resp.status_code == 404
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_a_selection_named_in_the_body_exports_to_a_folder():
    from unittest import mock

    temp_dir, client, server = _setup()
    try:
        chosen = _upload_picture(client, "Bad1.png")
        _upload_picture(client, "Bad2.png")
        destination = os.path.join(temp_dir.name, "destination")
        os.makedirs(destination)
        params = {
            "destination": destination,
            "caption_mode": "none",
            "use_original_file_names": "true",
        }

        with mock.patch(
            "pixlstash.utils.service.export_utils.open_in_file_manager",
            return_value=True,
        ):
            resp = client.post(
                "/pictures/export/folder/selection",
                params=params,
                json={"picture_ids": [chosen]},
            )
            assert resp.status_code == 200, resp.text
            _wait_for_export(client, resp.json()["task_id"])

        assert [os.path.splitext(n)[0] for n in os.listdir(destination)] == ["Bad1"]
        (first,) = os.listdir(destination)
        first_bytes = (Path(destination) / first).read_bytes()
        # The same folder takes a second export (#4574), and the original
        # name already there is kept: the new copy takes the next free one.
        with mock.patch(
            "pixlstash.utils.service.export_utils.open_in_file_manager",
            return_value=True,
        ):
            resp = client.post(
                "/pictures/export/folder/selection",
                params=params,
                json={"picture_ids": [chosen]},
            )
            assert resp.status_code == 200, resp.text
            _wait_for_export(client, resp.json()["task_id"])
        assert sorted(os.path.splitext(n)[0] for n in os.listdir(destination)) == [
            "Bad1",
            "Bad1_2",
        ]
        assert (Path(destination) / first).read_bytes() == first_bytes
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_an_export_says_how_many_pictures_it_left_out():
    """The status answers how many pictures the export could not read or
    convert, and the ZIP is named after what it holds. A share link that
    watermarks also leaves out an animated picture, and says so."""
    from unittest import mock

    temp_dir, client, server = _setup()
    try:
        good = _upload_picture(client, "Bad1.png")
        gone = _upload_picture(client, "Bad2.png")
        frames = [Image.new("RGB", (64, 64), c) for c in ("red", "green", "blue")]
        gif = BytesIO()
        frames[0].save(gif, format="GIF", save_all=True, append_images=frames[1:])
        gif.seek(0)
        uploaded = upload_pictures_and_wait(
            client, [("file", ("moving.gif", gif, "image/gif"))]
        )
        moving = uploaded["results"][0]["picture_id"]
        quiesce_background_work(server)

        def describe(session):
            for pid in (good, gone, moving):
                session.get(Picture, pid).description = "a caption"
            session.commit()
            return session.get(Picture, gone).file_path

        os.remove(server.vault.library_picture_path(server.vault.db.run_task(describe)))

        def _zip(who, picture_ids, resolution="original"):
            resp = who.get(
                f"{API_PREFIX}/pictures/export",
                params=[("id", pid) for pid in picture_ids]
                + [("use_original_file_names", "true"), ("resolution", resolution)],
            )
            assert resp.status_code == 200, resp.text
            task_id = resp.json()["task_id"]
            status = _wait_for_export(who, task_id)
            resp = who.get(f"{API_PREFIX}/pictures/export/download/{task_id}")
            assert resp.status_code == 200, resp.text
            with zipfile.ZipFile(BytesIO(resp.content)) as zf:
                names = sorted(zf.namelist())
            filename = resp.headers["content-disposition"].split("filename=")[1]
            counts = (status["processed"], status["total"], status["skipped"])
            return counts, filename.strip('"'), names

        everything = [good, gone, moving]
        assert _zip(client, everything) == (
            (2, 3, 1),
            "pictures_2_images.zip",
            ["Bad1.png", "Bad1.txt", "moving.gif", "moving.txt"],
        )
        marked = bearer_client(server, mint_read_token(client, "wm", watermark=True))
        for resolution in ("original", "half"):
            assert _zip(marked, everything, resolution) == (
                (1, 3, 2),
                "pictures_1_images.zip",
                ["Bad1.png", "Bad1.txt"],
            ), resolution
        assert _zip(client, [good, moving])[:2] == (
            (2, 2, 0),
            "pictures_2_images.zip",
        )

        destination = os.path.join(temp_dir.name, "destination")
        os.makedirs(destination)
        with mock.patch(
            "pixlstash.utils.service.export_utils.open_in_file_manager",
            return_value=True,
        ):
            resp = client.post(
                "/pictures/export/folder", params={"destination": destination}
            )
            assert resp.status_code == 200, resp.text
            status = _wait_for_export(client, resp.json()["task_id"])
        assert (status["processed"], status["skipped"]) == (2, 1)
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_pictures_export_folder_reports_when_it_could_not_open():
    """A headless host's file manager spawn failing must not be silently
    swallowed: the export itself succeeded (files are on disk), but the task
    must say it could not be opened rather than reporting a plain success."""
    from unittest import mock

    temp_dir, client, server = _setup()
    try:
        _upload_picture(client)
        destination = os.path.join(temp_dir.name, "destination")
        os.makedirs(destination, exist_ok=True)

        with mock.patch(
            "pixlstash.utils.service.export_utils.open_in_file_manager",
            return_value=False,
        ):
            resp = client.post(
                "/pictures/export/folder", params={"destination": destination}
            )
            task_id = resp.json().get("task_id")

            status = _wait_for_export(client, task_id)
            assert status["status"] == "completed"
            assert status.get("opened") is False
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_pictures_export_folder_rejects_missing_destination():
    temp_dir, client, server = _setup()
    try:
        _upload_picture(client)
        missing = os.path.join(temp_dir.name, "does-not-exist")

        resp = client.post("/pictures/export/folder", params={"destination": missing})
        assert resp.status_code == 404
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_pictures_export_folder_reuses_a_folder_without_overwriting():
    """#4574: a folder holding an earlier export takes a second one.

    Nothing already there is replaced: the new picture is numbered after the
    highest image_NNNNN in the folder, and an unrelated file stays as it was.
    """
    from unittest import mock

    temp_dir, client, server = _setup()
    try:
        _upload_picture(client)
        destination = Path(temp_dir.name) / "destination"
        destination.mkdir()
        earlier = {
            "image_00001.png": b"earlier picture 1",
            "image_00001.txt": b"earlier caption 1",
            "image_00007.png": b"earlier picture 7",
            "notes.txt": b"not part of any export",
        }
        for name, data in earlier.items():
            (destination / name).write_bytes(data)

        with mock.patch(
            "pixlstash.utils.service.export_utils.open_in_file_manager",
            return_value=True,
        ):
            resp = client.post(
                "/pictures/export/folder",
                params={"destination": str(destination), "caption_mode": "tags"},
            )
            assert resp.status_code == 200, resp.text
            _wait_for_export(client, resp.json()["task_id"])

        for name, data in earlier.items():
            assert (destination / name).read_bytes() == data, name
        new = sorted(set(os.listdir(destination)) - set(earlier))
        assert new and all(n.startswith("image_00008.") for n in new), new

        # The export's own last guard: with the name scan blinded, the export
        # lands on image_00001 and must stop rather than replace it.
        with (
            mock.patch(
                "pixlstash.utils.service.export_utils._names_taken_in",
                return_value=({}, 0),
            ),
            mock.patch(
                "pixlstash.utils.service.export_utils.open_in_file_manager",
                return_value=True,
            ),
        ):
            resp = client.post(
                "/pictures/export/folder",
                params={"destination": str(destination), "caption_mode": "tags"},
            )
            assert resp.status_code == 200, resp.text
            with pytest.raises(AssertionError, match="failed"):
                _wait_for_export(client, resp.json()["task_id"])
        for name, data in earlier.items():
            assert (destination / name).read_bytes() == data, name
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_pictures_export_folder_rejects_a_destination_inside_the_library():
    """An empty new subfolder of the library passes every other check (#1177
    item 2): it exists, it is writable, it is not on the system blocklist and it
    is empty. It is also read back by the library that just wrote it, so the
    export returns as a fresh set of pictures. The refusal is the only thing
    standing between "Export to folder" and duplicating the library into
    itself."""
    from unittest import mock

    temp_dir, client, server = _setup()
    try:
        _upload_picture(client)
        inside = os.path.join(server.vault.image_root, "exported")
        os.makedirs(inside, exist_ok=True)

        resp = client.post("/pictures/export/folder", params={"destination": inside})
        assert resp.status_code == 400, resp.text
        assert "part of your library" in resp.json().get("detail", "")

        # The positive control, in the same environment: a folder that is not
        # inside the library is still accepted. Over-blocking every empty
        # folder would pass the assertion above and break the feature.
        outside = os.path.join(temp_dir.name, "outside-destination")
        os.makedirs(outside, exist_ok=True)
        with mock.patch(
            "pixlstash.utils.service.export_utils.open_in_file_manager",
            return_value=True,
        ):
            accepted = client.post(
                "/pictures/export/folder", params={"destination": outside}
            )
            assert accepted.status_code == 200, accepted.text
            _wait_for_export(client, accepted.json()["task_id"])
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_pictures_export_folder_rejects_a_destination_inside_another_library():
    """#1206 item 1: the blocklist knew only the library holding the lease.

    A library's folder *is* its image_root, so an export written into a second
    registered library comes back as a fresh set of pictures the moment that
    library is opened - and this route never opens it, so nothing downstream
    notices either.
    """
    from unittest import mock

    temp_dir, client, server = _setup()
    try:
        _upload_picture(client)
        other = server.library_registry.create(
            os.path.join(temp_dir.name, "second-library"), "Second"
        )
        inside_other = os.path.join(other.path, "exported")
        os.makedirs(inside_other, exist_ok=True)

        resp = client.post(
            "/pictures/export/folder", params={"destination": inside_other}
        )
        assert resp.status_code == 400, resp.text
        assert "part of your library" in resp.json().get("detail", "")

        # The positive control, in the same environment: a folder that is in no
        # registered library is still accepted. Refusing every empty folder
        # would satisfy the assertion above and break the feature.
        outside = os.path.join(temp_dir.name, "outside-every-library")
        os.makedirs(outside, exist_ok=True)
        with mock.patch(
            "pixlstash.utils.service.export_utils.open_in_file_manager",
            return_value=True,
        ):
            accepted = client.post(
                "/pictures/export/folder", params={"destination": outside}
            )
            assert accepted.status_code == 200, accepted.text
            _wait_for_export(client, accepted.json()["task_id"])
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_pictures_export_folder_refuses_when_the_reference_folders_are_unreadable():
    """#1177 item 59: an unknown blocklist must refuse, not permit.

    The roots the check above compares against were previously reported as an
    empty tuple when the folder table could not be read, which is exactly what
    "no reference folders are configured" looks like - so a read failure turned
    the destination check off silently, and an export into a reference folder
    was accepted.
    """
    from unittest import mock

    temp_dir, client, server = _setup()
    try:
        _upload_picture(client)
        destination = os.path.join(temp_dir.name, "unreadable-refs-destination")
        os.makedirs(destination, exist_ok=True)

        # Broken at the DB read, not at the vault method, so this exercises the
        # whole chain: replacing the raise with `return ()` again turns this
        # test green-to-red rather than leaving it passing on a stubbed vault.
        def _explode(_task, *args, **kwargs):
            raise RuntimeError("test-induced reference folder read failure")

        with mock.patch.object(server.vault.db, "run_immediate_read_task", _explode):
            resp = client.post(
                "/pictures/export/folder", params={"destination": destination}
            )
        assert resp.status_code == 503, resp.text
        assert "reference folders" in resp.json().get("detail", "")
        assert not os.listdir(destination), "nothing may be written on a refusal"

        # The positive control: the same destination is accepted once the
        # folder table reads normally again.
        with mock.patch(
            "pixlstash.utils.service.export_utils.open_in_file_manager",
            return_value=True,
        ):
            accepted = client.post(
                "/pictures/export/folder", params={"destination": destination}
            )
            assert accepted.status_code == 200, accepted.text
            _wait_for_export(client, accepted.json()["task_id"])
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_pictures_export_folder_refuses_when_the_watch_folders_are_unreadable():
    """The import-folder half of item 59, found in its adversarial review.

    `get_import_folder_paths` logged at DEBUG and returned `[]`, which is what
    "no watch folders are configured" looks like - so a read failure turned off
    the worst refusal in this route. A watch folder imports whatever appears in
    it, and one carrying `delete_after_import` then removes the file it has
    just imported, so an export into one destroys its own output.
    """
    from unittest import mock

    from pixlstash.utils.path_utils import LibraryRootsUnavailable

    temp_dir, client, server = _setup()
    try:
        _upload_picture(client)
        destination = os.path.join(temp_dir.name, "unreadable-watch-destination")
        os.makedirs(destination, exist_ok=True)

        # Only the import-folder read fails, so this cannot pass on the
        # reference-folder refusal that lands one line above it.
        def _explode(_vault):
            raise LibraryRootsUnavailable("test-induced import folder read failure")

        # Patched where the shared blocklist reads it (`utils.library_roots`),
        # not in this route: the route stopped building its own list when the
        # three partial copies were folded into one (#1206 item 1).
        with mock.patch(
            "pixlstash.utils.library_roots.get_import_folder_paths", _explode
        ):
            resp = client.post(
                "/pictures/export/folder", params={"destination": destination}
            )
        assert resp.status_code == 503, resp.text
        assert not os.listdir(destination), "nothing may be written on a refusal"

        with mock.patch(
            "pixlstash.utils.service.export_utils.open_in_file_manager",
            return_value=True,
        ):
            accepted = client.post(
                "/pictures/export/folder", params={"destination": destination}
            )
            assert accepted.status_code == 200, accepted.text
            _wait_for_export(client, accepted.json()["task_id"])
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_pictures_export_folder_rejects_a_destination_in_a_watched_folder():
    """An import folder is the same refusal as a reference folder, and worse.

    The reference-folder case duplicates the library. A watch folder *also*
    re-imports - a re-encoded export carries a new ``pixel_sha`` so the
    duplicate check does not catch it - and a folder carrying
    ``delete_after_import`` then removes the file it just imported
    (``pixlstash/tasks/watch_folder_import_task.py``), so the export destroys
    its own output. Found by the adversarial review of #1177 item 2, which had
    covered ``image_root`` and the reference folders but not this sibling.
    """
    temp_dir, client, server = _setup()
    try:
        watched = os.path.join(temp_dir.name, "watched")
        os.makedirs(watched, exist_ok=True)
        added = client.post(
            "/import-folders",
            json={
                "folder": watched,
                "label": "watched",
                "delete_after_import": True,
            },
        )
        assert added.status_code == 200, added.text

        destination = os.path.join(watched, "exported")
        os.makedirs(destination, exist_ok=True)
        resp = client.post(
            "/pictures/export/folder", params={"destination": destination}
        )
        assert resp.status_code == 400, resp.text
        assert "part of your library" in resp.json().get("detail", "")
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_pictures_export_folder_resolves_symlink_before_blocklist_check():
    """The blocklist must run on the RESOLVED path, not the string the caller
    sent: a symlink to a restricted directory must not pass just because its
    own name isn't on the list."""
    temp_dir, client, server = _setup()
    try:
        link_path = os.path.join(temp_dir.name, "sneaky-link")
        os.symlink("/etc", link_path)

        resp = client.post("/pictures/export/folder", params={"destination": link_path})
        assert resp.status_code == 400
        assert "restricted" in resp.json().get("detail", "").lower()
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()
