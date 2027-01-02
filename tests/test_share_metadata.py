"""A share link sends a picture with or without its metadata, as its owner chose.

#3143: a READ token carries ``strip_metadata``. On, every path that serves a
picture to it (the picture route as stored, its turned or watermarked render,
the ``/share/`` link, the picture and project ZIP exports) sends no EXIF, GPS
or generation text, and keeps the orientation. Off, the stored file goes out
unchanged, and a watermarked PNG keeps its EXIF, a real ``eXIf`` chunk
included.
"""

import json
import os
import tempfile
import time
import zipfile
from io import BytesIO
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from PIL.PngImagePlugin import PngInfo
from PIL.TiffImagePlugin import IFDRational, ImageFileDirectory_v2

from pixlstash.db_models import Picture
from pixlstash.server import Server
from pixlstash.utils.image_processing.image_utils import (
    ORIENTED_CACHE_SUFFIX,
    WATERMARK_CACHE_SUFFIX,
    ImageUtils,
)
from tests.utils import (
    API_PREFIX,
    bearer_client,
    mint_read_token,
    upload_pictures_and_wait,
)

ORIENTATION = 0x0112
MODEL = 0x0110
GPS_IFD = 0x8825
GPS_LATITUDE_REF = 1
TURNED_COLOUR = (90, 120, 150)


def _exif(orientation: int = 1) -> Image.Exif:
    exif = Image.Exif()
    exif[MODEL] = "PixlCam 9000"
    if orientation != 1:
        exif[ORIENTATION] = orientation
    exif.get_ifd(GPS_IFD)[GPS_LATITUDE_REF] = "N"
    return exif


def _text_exif_png() -> bytes:
    """The #3117 case: EXIF in a ``tEXt`` chunk keyed ``exif``, plus a prompt."""
    text = PngInfo()
    text.add_text("prompt", '{"1": "example-prompt"}')
    text.add_text("exif", _exif().tobytes())
    buf = BytesIO()
    Image.new("RGB", (40, 20), (10, 200, 30)).save(buf, format="PNG", pnginfo=text)
    return buf.getvalue()


def _real_exif_png() -> bytes:
    """EXIF in a real ``eXIf`` chunk, which has no ``text`` entry in Pillow."""
    text = PngInfo()
    text.add_text("workflow", '{"nodes": []}')
    buf = BytesIO()
    Image.new("RGB", (40, 20), (200, 10, 30)).save(
        buf, format="PNG", pnginfo=text, exif=_exif()
    )
    return buf.getvalue()


def _turned_png() -> bytes:
    """A PNG stored on its side, which no browser turns: ``eXIf`` orientation 6."""
    text = PngInfo()
    text.add_text("workflow", '{"nodes": []}')
    buf = BytesIO()
    Image.new("RGB", (200, 100), TURNED_COLOUR).save(
        buf, format="PNG", pnginfo=text, exif=_exif(orientation=6)
    )
    return buf.getvalue()


def _sideways_jpeg() -> bytes:
    """A camera photo taken on its side, with a GPS position."""
    buf = BytesIO()
    Image.new("RGB", (40, 20), (30, 10, 200)).save(
        buf, format="JPEG", exif=_exif(orientation=6)
    )
    return buf.getvalue()


EXIF_IFD = 0x8769
#: What ``_camera_jpeg`` records, as ``GET /pictures/{id}/metadata`` reads it.
CAMERA_DETAILS = {
    "make": "PixlCam",
    "model": "PixlCam Z5",
    "lens": "Example 50mm F1.8",
    "exposure_time": 0.004,
    "f_number": 2.8,
    "iso": 200,
    "focal_length": 50.0,
    "latitude": 12.5,
    "longitude": -45.25,
}


def _camera_jpeg() -> bytes:
    """A camera photo with its maker, lens, exposure and GPS position (#4125)."""
    exif = Image.Exif()
    exif[0x010F] = "PixlCam"
    exif[MODEL] = "PixlCam Z5"
    shot = exif.get_ifd(EXIF_IFD)
    shot[0x829A] = IFDRational(1, 250)  # ExposureTime
    shot[0x829D] = IFDRational(28, 10)  # FNumber
    shot[0x8827] = 200  # ISOSpeedRatings
    shot[0x920A] = IFDRational(50, 1)  # FocalLength
    shot[0xA434] = "Example 50mm F1.8"  # LensModel
    gps = exif.get_ifd(GPS_IFD)
    gps[1], gps[2] = "N", (12.0, 30.0, 0.0)
    gps[3], gps[4] = "W", (45.0, 15.0, 0.0)
    buf = BytesIO()
    Image.new("RGB", (40, 20), (60, 90, 30)).save(buf, format="JPEG", exif=exif)
    return buf.getvalue()


def _bad_exif_jpeg() -> bytes:
    """EXIF whose shot and position values make no sense: 1/0 s, f/0, ISO 0,
    a latitude reference that is not N or S, a longitude off the globe."""
    exif = Image.Exif()
    shot = exif.get_ifd(EXIF_IFD)
    shot[0x829A] = IFDRational(1, 0)
    shot[0x829D] = IFDRational(0, 0)
    shot[0x8827] = 0
    gps = exif.get_ifd(GPS_IFD)
    gps[1], gps[2] = "X", (12.0, 30.0, 0.0)
    gps[3], gps[4] = "E", (400.0, 0.0, 0.0)
    buf = BytesIO()
    Image.new("RGB", (40, 20), (90, 30, 60)).save(buf, format="JPEG", exif=exif)
    return buf.getvalue()


def _upload(client, name: str, data: bytes, mime: str) -> int:
    result = upload_pictures_and_wait(client, [("file", (name, data, mime))])
    assert result["status"] == "completed", result
    return result["results"][0]["picture_id"]


def _metadata(data: bytes) -> dict:
    """What a recipient can read out of *data*."""
    with Image.open(BytesIO(data)) as img:
        exif = img.getexif()
        return {
            "size": img.size,
            "model": exif.get(MODEL),
            "gps": dict(exif.get_ifd(GPS_IFD)) or None,
            "orientation": exif.get(ORIENTATION),
            "text": sorted(getattr(img, "text", {}) or {}),
        }


@pytest.fixture(scope="module")
def env():
    """One server for the module: every test mints its own tokens."""
    with tempfile.TemporaryDirectory() as temp_dir:
        os.makedirs(os.path.join(temp_dir, "images"), exist_ok=True)
        config_path = os.path.join(temp_dir, "server-config.json")
        with open(config_path, "w") as f:
            f.write(json.dumps({"port": 8000}))
        with Server(config_path) as server:
            client = TestClient(server.api)
            r = client.post(
                "/login", json={"username": "testuser", "password": "testpassword"}
            )
            assert r.status_code == 200, r.text
            files = {
                "text_exif_png": _text_exif_png(),
                "real_exif_png": _real_exif_png(),
                "jpeg": _sideways_jpeg(),
                "turned_png": _turned_png(),
                "camera_jpeg": _camera_jpeg(),
                "bad_exif_jpeg": _bad_exif_jpeg(),
            }
            ids = {
                "text_exif_png": _upload(
                    client, "text-exif.png", files["text_exif_png"], "image/png"
                ),
                "real_exif_png": _upload(
                    client, "real-exif.png", files["real_exif_png"], "image/png"
                ),
                "jpeg": _upload(client, "side.jpg", files["jpeg"], "image/jpeg"),
                "turned_png": _upload(
                    client, "turned.png", files["turned_png"], "image/png"
                ),
                "camera_jpeg": _upload(
                    client, "camera.jpg", files["camera_jpeg"], "image/jpeg"
                ),
                "bad_exif_jpeg": _upload(
                    client, "bad-exif.jpg", files["bad_exif_jpeg"], "image/jpeg"
                ),
            }

            # What the import reads out of a real ComfyUI graph, set directly:
            # the JSON routes serve this column, not the file.
            def _set_prompt(session):
                pic = session.get(Picture, ids["text_exif_png"])
                pic.comfyui_positive_prompt = "example-prompt"
                pic.comfyui_models = '["example-model.safetensors"]'
                session.add(pic)
                session.commit()

            server.vault.db.run_task(_set_prompt)
            yield SimpleNamespace(client=client, server=server, ids=ids, files=files)


def _ext(key: str) -> str:
    return "jpeg" if key.endswith("jpeg") else "png"


def _via_picture_route(env, key: str, **token) -> bytes:
    pid = env.ids[key]
    tok = mint_read_token(
        env.client, "picture route", resource_type="picture", resource_id=pid, **token
    )
    r = bearer_client(env.server, tok).get(f"{API_PREFIX}/pictures/{pid}.{_ext(key)}")
    assert r.status_code == 200, r.text
    return r.content


def _via_share_link(env, key: str, **token) -> bytes:
    pid = env.ids[key]
    tok = mint_read_token(
        env.client, "share link", resource_type="picture", resource_id=pid, **token
    )
    r = TestClient(env.server.api).get(f"http://testserver/share/{tok}.{_ext(key)}")
    assert r.status_code == 200, r.text
    return r.content


ROUTES = {"picture": _via_picture_route, "share": _via_share_link}


@pytest.mark.parametrize("route", sorted(ROUTES))
@pytest.mark.parametrize("watermark", [False, True])
@pytest.mark.parametrize("key", ["text_exif_png", "real_exif_png", "jpeg"])
def test_a_stripping_link_sends_no_location_and_no_generation_data(
    env, route, watermark, key
):
    served = _metadata(ROUTES[route](env, key, watermark=watermark))
    assert (served["model"], served["gps"], served["text"]) == (None, None, [])
    if key == "jpeg" and not watermark:
        # As stored, the browser turns a JPEG; the orientation has to survive.
        assert (served["size"], served["orientation"]) == ((40, 20), 6)
    elif key == "jpeg":
        # Turned before the watermark is drawn, so no tag is needed.
        assert served["size"] == (20, 40)


@pytest.mark.parametrize("route", sorted(ROUTES))
@pytest.mark.parametrize("key", ["text_exif_png", "real_exif_png", "jpeg"])
def test_a_link_that_keeps_metadata_sends_the_file_as_stored(env, route, key):
    served = ROUTES[route](env, key, strip_metadata=False, watermark=False)
    assert served == env.files[key]


@pytest.mark.parametrize("route", sorted(ROUTES))
@pytest.mark.parametrize("key", ["text_exif_png", "real_exif_png"])
def test_a_watermarked_png_that_keeps_metadata_keeps_its_exif(env, route, key):
    served = _metadata(ROUTES[route](env, key, strip_metadata=False, watermark=True))
    assert (served["model"], bool(served["gps"])) == ("PixlCam 9000", True)


def test_a_share_link_sends_a_turned_png_upright_with_its_metadata(env):
    served = _via_share_link(env, "turned_png", strip_metadata=False, watermark=False)
    assert _metadata(served) == {
        "size": (100, 200),
        "model": "PixlCam 9000",
        "gps": {GPS_LATITUDE_REF: "N"},
        "orientation": None,
        "text": ["workflow"],
    }


def test_a_search_matches_the_prompt_only_for_those_who_may_read_it(env, monkeypatch):
    """A match tells the searcher which words the prompt holds."""
    monkeypatch.setattr(env.server.vault, "generate_text_embedding", lambda q: None)
    monkeypatch.setattr(
        env.server.vault, "generate_clip_text_embedding", lambda q: None
    )
    pid = env.ids["text_exif_png"]

    def _found(client) -> list[int]:
        r = client.get(f"{API_PREFIX}/pictures/search", params={"query": "example"})
        assert r.status_code == 200, r.text
        return [row["id"] for row in r.json()]

    def _guest(strip_metadata: bool):
        token = mint_read_token(
            env.client,
            "search",
            resource_type="picture",
            resource_id=pid,
            strip_metadata=strip_metadata,
        )
        return bearer_client(env.server, token)

    assert _found(env.client) == [pid]
    assert _found(_guest(strip_metadata=False)) == [pid]
    assert _found(_guest(strip_metadata=True)) == []


def test_a_share_link_to_a_row_with_no_file_answers_404(env):
    """A row stored with no path and no format has nothing to serve."""

    def _add(session):
        pic = Picture()
        session.add(pic)
        session.commit()
        return pic.id

    pid = env.server.vault.db.run_task(_add)
    tok = mint_read_token(
        env.client, "no file", resource_type="picture", resource_id=pid
    )
    r = TestClient(env.server.api).get(f"http://testserver/share/{tok}.png")
    assert r.status_code == 404


def test_a_re_encoded_picture_is_sent_with_nosniff(env):
    """A turned PNG is re-encoded on both routes, rendered or from the cache."""
    pid = env.ids["turned_png"]

    def _token(**fields):
        return mint_read_token(
            env.client, "nosniff", resource_type="picture", resource_id=pid, **fields
        )

    keeping = _token(strip_metadata=False, watermark=False)
    stripping = bearer_client(env.server, _token(watermark=False))
    picture = bearer_client(env.server, keeping)
    url = f"{API_PREFIX}/pictures/{pid}.png"
    answers = {
        "share link": TestClient(env.server.api).get(
            f"http://testserver/share/{keeping}.png"
        ),
        "rendered": picture.get(url),
        "cached": picture.get(url),
        "cached, stripped": stripping.get(url),
    }
    assert {
        name: (r.status_code, r.headers.get("x-content-type-options"))
        for name, r in answers.items()
    } == dict.fromkeys(answers, (200, "nosniff"))


@pytest.fixture
def turned_png_files(env):
    """The turned PNG's stored file and where the picture route caches its
    plain and watermarked renders, neither of which is there before or after
    the test."""
    stored = env.server.vault.db.run_immediate_read_task(
        lambda session: session.get(Picture, env.ids["turned_png"]).file_path
    )
    root = env.server.vault.image_root
    files = SimpleNamespace(
        source=env.server.vault.library_picture_path(stored),
        oriented=ImageUtils.render_cache_path(root, stored, ORIENTED_CACHE_SUFFIX),
        watermarked=ImageUtils.render_cache_path(root, stored, WATERMARK_CACHE_SUFFIX),
    )
    renders = (files.oriented, files.watermarked)
    for path in renders:
        if os.path.exists(path):
            os.remove(path)
    yield files
    for path in renders:
        if os.path.exists(path):
            os.remove(path)


def _plain(data: bytes) -> bool:
    """Whether *data* is the turned PNG with nothing drawn on it."""
    with Image.open(BytesIO(data)) as img:
        return img.getcolors() == [(100 * 200, TURNED_COLOUR)]


def test_a_plain_share_link_sends_a_turned_png_from_the_render_cache(
    env, turned_png_files
):
    oriented = turned_png_files.oriented
    sent = _via_share_link(env, "turned_png", strip_metadata=False, watermark=False)
    assert os.path.isfile(oriented)
    with open(oriented, "rb") as f:
        assert f.read() == sent

    # Other bytes in the cache's place are what every plain link now gets, so
    # nothing is decoded; a stripping link gets them stripped.
    with open(oriented, "wb") as f:
        f.write(env.files["real_exif_png"])
    assert (
        _via_share_link(env, "turned_png", strip_metadata=False, watermark=False)
        == env.files["real_exif_png"]
    )
    stripped = _via_share_link(env, "turned_png", strip_metadata=True, watermark=False)
    assert _metadata(stripped) == {
        "size": (40, 20),
        "model": None,
        "gps": None,
        "orientation": None,
        "text": [],
    }

    # Older than the picture, as after a rotate: rendered again.
    stale = os.path.getmtime(turned_png_files.source) - 60
    os.utime(oriented, (stale, stale))
    assert (
        _via_share_link(env, "turned_png", strip_metadata=False, watermark=False)
        == sent
    )


def test_a_watermarked_share_link_never_uses_the_turned_render_cache(
    env, turned_png_files
):
    first = _via_share_link(env, "turned_png", strip_metadata=False, watermark=True)
    assert not _plain(first)
    assert not os.path.exists(turned_png_files.oriented)
    assert not os.path.exists(turned_png_files.watermarked)

    plain = _via_share_link(env, "turned_png", strip_metadata=False, watermark=False)
    assert _plain(plain)
    assert os.path.isfile(turned_png_files.oriented)
    # Other bytes in the cache's place: a watermarked link that read them
    # would draw its mark on them.
    with open(turned_png_files.oriented, "wb") as f:
        f.write(env.files["real_exif_png"])
    assert (
        _via_share_link(env, "turned_png", strip_metadata=False, watermark=True)
        == first
    )


def test_a_plain_share_link_never_sends_the_watermarked_render_cache(
    env, turned_png_files
):
    marked = _via_picture_route(env, "turned_png", strip_metadata=False, watermark=True)
    assert not _plain(marked)
    assert os.path.isfile(turned_png_files.watermarked)
    assert _plain(
        _via_share_link(env, "turned_png", strip_metadata=False, watermark=False)
    )


def test_a_render_cache_is_replaced_not_written_into(env, turned_png_files):
    """A request that finds the cache sends the file it opened, so one that
    renders again must not write into that file: the first would send the
    new render cut short, or an empty file if it opened it mid-write."""
    oriented = turned_png_files.oriented
    with open(oriented, "wb") as f:
        f.write(env.files["real_exif_png"])
    stale = os.path.getmtime(turned_png_files.source) - 60
    os.utime(oriented, (stale, stale))
    with open(oriented, "rb") as sending:
        assert _plain(
            _via_share_link(env, "turned_png", strip_metadata=False, watermark=False)
        )
        assert sending.read() == env.files["real_exif_png"]


def test_new_share_links_strip_and_the_owner_can_change_one(env):
    r = env.client.post(
        f"{API_PREFIX}/users/me/token",
        json={
            "description": "default",
            "scope": "READ",
            "resource_type": "picture",
            "resource_id": env.ids["jpeg"],
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["strip_metadata"] is True
    token_id = r.json()["token_id"]

    # A read-only key that is not a share link, such as an AI agent's.
    r = env.client.post(
        f"{API_PREFIX}/users/me/token",
        json={"description": "agent", "scope": "READ"},
    )
    assert r.json()["strip_metadata"] is False

    r = env.client.post(
        f"{API_PREFIX}/users/me/token", json={"description": "full", "scope": "ALL"}
    )
    assert r.json()["strip_metadata"] is False

    # Asked for outright, it is refused on create as on update, not dropped.
    r = env.client.post(
        f"{API_PREFIX}/users/me/token",
        json={"description": "full strip", "scope": "ALL", "strip_metadata": True},
    )
    assert r.status_code == 400, r.text

    r = env.client.patch(
        f"{API_PREFIX}/users/me/token/{token_id}", json={"strip_metadata": False}
    )
    assert r.status_code == 200, r.text
    assert (r.json()["strip_metadata"], r.json()["watermark"]) == (False, True)

    # A full-access token is never served as a share, so it cannot claim to strip.
    full_id = env.client.get(f"{API_PREFIX}/users/me/token").json()
    full_id = next(t["id"] for t in full_id if t["description"] == "full")
    r = env.client.patch(
        f"{API_PREFIX}/users/me/token/{full_id}", json={"strip_metadata": True}
    )
    assert r.status_code == 400, r.text
    listed = {
        t["id"]: t["strip_metadata"]
        for t in env.client.get(f"{API_PREFIX}/users/me/token").json()
    }
    assert listed[token_id] is False


def test_turning_stripping_on_takes_effect_on_the_next_request(env):
    """The ETag differs, so a browser holding the full file is not told 304."""
    pid = env.ids["text_exif_png"]
    r = env.client.post(
        f"{API_PREFIX}/users/me/token",
        json={
            "description": "flip",
            "scope": "READ",
            "resource_type": "picture",
            "resource_id": pid,
            "strip_metadata": False,
            "watermark": False,
        },
    )
    tok, token_id = r.json()["token"], r.json()["token_id"]
    guest = bearer_client(env.server, tok)
    first = guest.get(f"{API_PREFIX}/pictures/{pid}.png")
    assert _metadata(first.content)["model"] == "PixlCam 9000"
    r = env.client.patch(
        f"{API_PREFIX}/users/me/token/{token_id}", json={"strip_metadata": True}
    )
    assert r.status_code == 200, r.text
    second = guest.get(
        f"{API_PREFIX}/pictures/{pid}.png",
        headers={"If-None-Match": first.headers["ETag"]},
    )
    assert second.status_code == 200
    assert _metadata(second.content)["model"] is None

    # The stripped copy revalidates, and the 304 keeps its validator.
    for client, url in (
        (guest, f"{API_PREFIX}/pictures/{pid}.png"),
        (TestClient(env.server.api), f"http://testserver/share/{tok}.png"),
    ):
        etag = client.get(url).headers["ETag"]
        third = client.get(url, headers={"If-None-Match": etag})
        assert third.status_code == 304
        assert third.headers["ETag"] == etag


def _set_with(env, key: str, **fields) -> int:
    r = env.client.post(
        f"{API_PREFIX}/picture_sets", json={"name": f"set {key}", **fields}
    )
    assert r.status_code == 200, r.text
    set_id = r.json()["picture_set"]["id"]
    r = env.client.post(f"{API_PREFIX}/picture_sets/{set_id}/members/{env.ids[key]}")
    assert r.status_code == 200, r.text
    return set_id


def test_a_stripping_link_cannot_ask_its_export_to_keep_metadata(env):
    set_id = _set_with(env, "text_exif_png")
    tok = mint_read_token(
        env.client, "set link", resource_type="picture_set", resource_id=set_id
    )
    guest = bearer_client(env.server, tok)
    r = guest.get(
        f"{API_PREFIX}/pictures/export",
        params={"set_id": set_id, "keep_generation_data": "true"},
    )
    assert r.status_code == 200, r.text
    task_id = r.json()["task_id"]
    deadline = time.time() + 30
    while time.time() < deadline:
        status = guest.get(
            f"{API_PREFIX}/pictures/export/status", params={"task_id": task_id}
        ).json()["status"]
        if status != "in_progress":
            break
        time.sleep(0.2)
    assert status == "completed"
    r = guest.get(f"{API_PREFIX}/pictures/export/download/{task_id}")
    assert r.status_code == 200, r.text
    with zipfile.ZipFile(BytesIO(r.content)) as zf:
        pngs = [n for n in zf.namelist() if n.endswith(".png")]
        assert pngs
        for name in pngs:
            served = _metadata(zf.read(name))
            assert (served["model"], served["text"]) == (None, [])


@pytest.mark.parametrize("strip", [True, False])
def test_a_project_link_export_follows_the_links_choice(env, strip):
    r = env.client.post(f"{API_PREFIX}/projects", json={"name": f"project {strip}"})
    assert r.status_code == 200, r.text
    project_id = r.json()["id"]
    set_id = _set_with(env, "real_exif_png", project_id=project_id)
    r = env.client.get(f"{API_PREFIX}/picture_sets/{set_id}")
    assert r.json()["set"]["project_id"] == project_id, r.text
    tok = mint_read_token(
        env.client,
        "project link",
        resource_type="project",
        resource_id=project_id,
        strip_metadata=strip,
        watermark=False,
    )
    r = bearer_client(env.server, tok).get(f"{API_PREFIX}/projects/{project_id}/export")
    assert r.status_code == 200, r.text
    with zipfile.ZipFile(BytesIO(r.content)) as zf:
        pngs = [n for n in zf.namelist() if n.endswith(".png")]
        assert pngs
        models = {_metadata(zf.read(name))["model"] for name in pngs}
    assert models == ({None} if strip else {"PixlCam 9000"})


def test_links_made_before_the_option_keep_sending_full_metadata(env):
    """The hub column every existing token gets on upgrade defaults to keep."""
    rows = env.server.hub_engine.run_immediate_read_task(
        lambda session: (
            session.connection()
            .exec_driver_sql("PRAGMA table_info(usertoken)")
            .fetchall()
        )
    )
    column = next(row for row in rows if row[1] == "strip_metadata")
    assert (column[3], str(column[4])) == (1, "0")  # NOT NULL DEFAULT 0


@pytest.mark.parametrize("strip", [True, False])
def test_a_stripping_link_gets_no_generation_data_as_json(env, strip):
    """The prompt and graph are refused through the JSON routes as well."""
    pid = env.ids["text_exif_png"]
    set_id = _set_with(env, "text_exif_png")
    tok = mint_read_token(
        env.client,
        "json",
        resource_type="picture_set",
        resource_id=set_id,
        strip_metadata=strip,
    )
    guest = bearer_client(env.server, tok)

    meta = guest.get(f"{API_PREFIX}/pictures/{pid}/metadata").json()
    assert meta.get("comfyui_positive_prompt") == (None if strip else "example-prompt")
    assert bool(meta.get("metadata")) is not strip

    field = guest.get(f"{API_PREFIX}/pictures/{pid}/comfyui_positive_prompt")
    assert field.status_code == (403 if strip else 200), field.text

    listing = guest.get(f"{API_PREFIX}/pictures", params={"set_id": set_id}).json()
    rows = listing if isinstance(listing, list) else listing.get("pictures", [])
    row = next(r for r in rows if r.get("id") == pid)
    assert row["comfyui_models"] == (None if strip else '["example-model.safetensors"]')

    for route in ("workflow", "recipe"):
        r = guest.get(
            f"{API_PREFIX}/comfyui/pictures/{pid}/{route}",
            params={"preflight": "false"},
        )
        assert (r.status_code == 403) is strip, (route, r.status_code, r.text)


def test_the_owner_reads_a_photos_camera_exposure_and_location(env):
    """Read from the file at request time, so no import step stores them."""
    pid = env.ids["camera_jpeg"]
    meta = env.client.get(f"{API_PREFIX}/pictures/{pid}/metadata").json()
    assert meta["camera_details"] == pytest.approx(CAMERA_DETAILS)
    # The sub-IFD pointers are byte offsets, not data, and are not listed.
    exif = meta["metadata"]["exif"]
    assert "ExifOffset" not in exif and "GPSInfo" not in exif, exif
    assert exif["Model"] == "PixlCam Z5"


@pytest.mark.parametrize("strip", [True, False])
def test_a_stripping_link_gets_no_camera_details(env, strip):
    """A link that removes metadata is not told the camera or the place; one
    that sends the file as stored reads what the file already carries."""
    pid = env.ids["camera_jpeg"]
    tok = mint_read_token(
        env.client,
        "camera",
        resource_type="picture",
        resource_id=pid,
        strip_metadata=strip,
    )
    r = bearer_client(env.server, tok).get(f"{API_PREFIX}/pictures/{pid}/metadata")
    assert r.status_code == 200, r.text
    if strip:
        assert r.json().get("camera_details") is None
    else:
        assert r.json()["camera_details"] == pytest.approx(CAMERA_DETAILS)


@pytest.mark.parametrize("key", ["bad_exif_jpeg", "real_exif_png"])
def test_a_photo_with_no_usable_camera_exif_has_no_camera_details(env, key):
    """Nonsense values and a file with only a model name show nothing made up:
    no exposure, no place, and no error."""
    pid = env.ids[key]
    r = env.client.get(f"{API_PREFIX}/pictures/{pid}/metadata")
    assert r.status_code == 200, r.text
    details = r.json().get("camera_details") or {}
    assert not set(details) - {"model"}, details


def test_a_tiff_with_its_shot_tags_in_ifd0_has_camera_details(tmp_path):
    """A TIFF may keep the exposure and lens in its first IFD rather than an
    Exif sub-IFD. Those are read as well; the sub-IFD wins where both hold one."""
    tags = ImageFileDirectory_v2()
    tags[0x010F] = "PixlCam"  # Make
    tags[MODEL] = "PixlCam T1"
    tags[0x829A] = IFDRational(1, 60)  # ExposureTime
    tags[0x829D] = IFDRational(56, 10)  # FNumber
    tags[0x8827] = 400  # ISOSpeedRatings
    tags[0x920A] = IFDRational(35, 1)  # FocalLength
    tags[0xA434] = "Example 35mm"  # LensModel
    tiff = tmp_path / "shot.tif"
    Image.new("RGB", (8, 8)).save(tiff, format="TIFF", tiffinfo=tags)

    assert ImageUtils.camera_details(str(tiff)) == pytest.approx(
        {
            "make": "PixlCam",
            "model": "PixlCam T1",
            "lens": "Example 35mm",
            "exposure_time": 1 / 60,
            "f_number": 5.6,
            "iso": 400,
            "focal_length": 35.0,
        }
    )
    # Where IFD0 and the sub-IFD disagree, the sub-IFD's value is the one read.
    exif = Image.Exif()
    exif[0x829A] = IFDRational(1, 30)
    exif.get_ifd(EXIF_IFD)[0x829A] = IFDRational(1, 250)
    both = tmp_path / "both.jpg"
    Image.new("RGB", (8, 8)).save(both, format="JPEG", exif=exif)
    assert ImageUtils.camera_details(str(both)) == {"exposure_time": 0.004}


def test_a_comfyui_webp_shows_no_camera(tmp_path):
    """ComfyUI's Save WebP keeps its graphs in Make and Model. They are not a
    camera, so Info must not show a whole workflow in the Camera row."""
    exif = Image.Exif()
    exif[0x010F] = 'workflow:{"nodes": []}'  # Make
    exif[MODEL] = 'prompt:{"1": {"class_type": "KSampler"}}'
    webp = tmp_path / "generated.webp"
    Image.new("RGB", (8, 8)).save(webp, format="WEBP", exif=exif)
    assert ImageUtils.camera_details(str(webp)) == {}


def test_unreadable_exif_gives_no_camera_details(tmp_path):
    """An EXIF block Pillow cannot parse, or none at all, answers ``{}``."""
    corrupt = tmp_path / "corrupt.jpg"
    Image.new("RGB", (8, 8)).save(
        corrupt, format="JPEG", exif=b"Exif\x00\x00II*\x00\xff\xff\xff\x7f"
    )
    plain = tmp_path / "plain.jpg"
    Image.new("RGB", (8, 8)).save(plain, format="JPEG")
    assert ImageUtils.camera_details(str(corrupt)) == {}
    assert ImageUtils.camera_details(str(plain)) == {}
    assert ImageUtils.camera_details(str(tmp_path / "missing.jpg")) == {}
