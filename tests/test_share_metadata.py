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
import re
import tempfile
import time
import zipfile
from io import BytesIO
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageCms
from PIL.PngImagePlugin import PngInfo
from pillow_heif import register_heif_opener

from pixlstash.db_models import Picture
from pixlstash.server import Server
from pixlstash.utils.image_processing.generation_data import strip_or_convert
from pixlstash.utils.image_processing.image_utils import (
    ORIENTED_CACHE_SUFFIX,
    WATERMARK_CACHE_SUFFIX,
    ImageUtils,
)
from pixlstash.utils.service.export_utils import (
    ExportUtils,
    _StripGenerationDataSink,
)
from tests.utils import (
    API_PREFIX,
    bearer_client,
    mint_read_token,
    upload_pictures_and_wait,
)

ORIENTATION = 0x0112
DESCRIPTION = 0x010E
MODEL = 0x0110
GPS_IFD = 0x8825
GPS_LATITUDE_REF = 1
TURNED_COLOUR = (90, 120, 150)
SRGB = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()

# The server does this as well; the tests below that need no server do not start one.
register_heif_opener()


def _exif(orientation: int = 1) -> Image.Exif:
    exif = Image.Exif()
    exif[MODEL] = "PixlCam 9000"
    exif[DESCRIPTION] = "example-description"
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


def _sideways_cmyk_tiff() -> bytes:
    """A scan taken on its side, in a colour mode that no PNG holds."""
    buf = BytesIO()
    Image.new("CMYK", (40, 20), (0, 90, 30, 10)).save(
        buf, format="TIFF", exif=_exif(orientation=6)
    )
    return buf.getvalue()


def _photo(fmt: str, **fields) -> bytes:
    """A photo with a camera and a GPS position, in the format Pillow calls *fmt*."""
    buf = BytesIO()
    Image.new("RGB", (40, 20), (30, 10, 200)).save(
        buf, format=fmt, exif=_exif(), **fields
    )
    return buf.getvalue()


def _heic() -> bytes:
    return _photo("HEIF", icc_profile=SRGB)


def _mpo() -> bytes:
    """A JPEG that holds a second picture, as several phones and cameras write."""
    second = Image.new("RGB", (40, 20), (9, 9, 9))
    return _photo("MPO", save_all=True, append_images=[second])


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
            "description": exif.get(DESCRIPTION),
            "gps": dict(exif.get_ifd(GPS_IFD)) or None,
            "orientation": exif.get(ORIENTATION),
            "text": sorted(getattr(img, "text", {}) or {}),
        }


CLEAN = {
    "model": None,
    "description": None,
    "gps": None,
    "orientation": None,
    "text": [],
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
                "tiff": _sideways_cmyk_tiff(),
                "heic": _heic(),
                "mpo": _mpo(),
                "avif": _photo("AVIF"),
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
                "tiff": _upload(client, "scan.tif", files["tiff"], "image/tiff"),
                "heic": _upload(client, "phone.heic", files["heic"], "image/heic"),
                "mpo": _upload(client, "phone.jpg", files["mpo"], "image/jpeg"),
                "avif": _upload(client, "phone.avif", files["avif"], "image/avif"),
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
    return key if key in ("jpeg", "avif") else "png"


def _sent(r) -> bytes:
    """The picture in *r*, whose media type and suggested name have to fit it."""
    assert r.status_code == 200, r.text
    with Image.open(BytesIO(r.content)) as img:
        assert r.headers["content-type"] == img.get_format_mimetype()
    named = re.search(r'filename=".*([.].*)"', r.headers.get("content-disposition", ""))
    if named:
        assert Image.registered_extensions()[named[1]] == img.format
    return r.content


def _via_picture_route(env, key: str, **token) -> bytes:
    pid = env.ids[key]
    tok = mint_read_token(
        env.client, "picture route", resource_type="picture", resource_id=pid, **token
    )
    return _sent(
        bearer_client(env.server, tok).get(f"{API_PREFIX}/pictures/{pid}.{_ext(key)}")
    )


def _via_share_link(env, key: str, **token) -> bytes:
    pid = env.ids[key]
    tok = mint_read_token(
        env.client, "share link", resource_type="picture", resource_id=pid, **token
    )
    return _sent(
        TestClient(env.server.api).get(f"http://testserver/share/{tok}.{_ext(key)}")
    )


ROUTES = {"picture": _via_picture_route, "share": _via_share_link}


@pytest.mark.parametrize("route", sorted(ROUTES))
@pytest.mark.parametrize("watermark", [False, True])
@pytest.mark.parametrize("key", ["text_exif_png", "real_exif_png", "jpeg", "avif"])
def test_a_stripping_link_sends_no_location_and_no_generation_data(
    env, route, watermark, key
):
    served = _metadata(ROUTES[route](env, key, watermark=watermark))
    kept = {name: served[name] for name in CLEAN if name != "orientation"}
    assert kept == {name: CLEAN[name] for name in kept}
    if key == "jpeg" and not watermark:
        # As stored, the browser turns a JPEG; the orientation has to survive.
        assert (served["size"], served["orientation"]) == ((40, 20), 6)
    elif key == "jpeg":
        # Turned before the watermark is drawn, so no tag is needed.
        assert served["size"] == (20, 40)


@pytest.mark.parametrize("route", sorted(ROUTES))
@pytest.mark.parametrize("key", ["text_exif_png", "real_exif_png", "jpeg", "avif"])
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
        "description": "example-description",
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
    assert _metadata(stripped) == {"size": (40, 20), **CLEAN}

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


@pytest.mark.parametrize("route", ["picture", "share"])
def test_a_copy_kept_from_an_older_version_is_replaced_by_a_clean_one(env, route):
    """Its ETag is not confirmed with a 304."""
    pid = env.ids["avif"]
    tok = mint_read_token(
        env.client,
        "older copy",
        resource_type="picture",
        resource_id=pid,
        watermark=False,
    )
    client, url = {
        "picture": (bearer_client(env.server, tok), f"{API_PREFIX}/pictures/{pid}"),
        "share": (TestClient(env.server.api), f"http://testserver/share/{tok}"),
    }[route]
    etag = client.get(f"{url}.avif").headers["ETag"]
    older = re.sub(r'-[a-z]+"$', '-stripped"', etag)
    answer = client.get(f"{url}.avif", headers={"If-None-Match": older})
    assert _metadata(_sent(answer)) == {"size": (40, 20), **CLEAN}


def _set_with(env, key: str, **fields) -> int:
    r = env.client.post(
        f"{API_PREFIX}/picture_sets", json={"name": f"set {key}", **fields}
    )
    assert r.status_code == 200, r.text
    set_id = r.json()["picture_set"]["id"]
    r = env.client.post(f"{API_PREFIX}/picture_sets/{set_id}/members/{env.ids[key]}")
    assert r.status_code == 200, r.text
    return set_id


def _export_set(env, set_id: int, **token) -> dict[str, bytes]:
    """The files in the ZIP a link to the set gets, asking to keep metadata."""
    tok = mint_read_token(
        env.client, "set link", resource_type="picture_set", resource_id=set_id, **token
    )
    return _export(bearer_client(env.server, tok), {"set_id": set_id})


def _export(guest, params: dict) -> dict[str, bytes]:
    r = guest.get(
        f"{API_PREFIX}/pictures/export",
        params={"keep_generation_data": "true", **params},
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
    return _members(r.content)


def _members(archive: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(BytesIO(archive)) as zf:
        return {name: zf.read(name) for name in zf.namelist()}


def test_a_stripping_link_cannot_ask_its_export_to_keep_metadata(env):
    members = _export_set(env, _set_with(env, "text_exif_png"))
    pngs = [name for name in members if name.endswith(".png")]
    assert pngs
    for name in pngs:
        served = _metadata(members[name])
        assert (served["model"], served["text"]) == (None, [])


def _export_project(env, key: str, strip: bool) -> dict[str, bytes]:
    """The files in the ZIP a link to a new project with the picture gets."""
    r = env.client.post(
        f"{API_PREFIX}/projects", json={"name": f"project {key} {strip}"}
    )
    assert r.status_code == 200, r.text
    project_id = r.json()["id"]
    set_id = _set_with(env, key, project_id=project_id)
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
    return _members(r.content)


@pytest.mark.parametrize("strip", [True, False])
def test_a_project_link_export_follows_the_links_choice(env, strip):
    members = _export_project(env, "real_exif_png", strip)
    pngs = [name for name in members if name.endswith(".png")]
    assert pngs
    models = {_metadata(members[name])["model"] for name in pngs}
    assert models == ({None} if strip else {"PixlCam 9000"})


def _the_picture(members: dict[str, bytes]) -> tuple[str, bytes]:
    """The extension and the bytes of the one picture in an export."""
    pictures = [
        (os.path.splitext(name)[1], data)
        for name, data in members.items()
        if not name.endswith((".json", ".txt"))
    ]
    assert len(pictures) == 1, list(members)
    return pictures[0]


@pytest.mark.parametrize(
    "key, stored_ext, sent_ext, size",
    [
        ("tiff", ".tif", ".png", (20, 40)),
        ("heic", ".heic", ".jpg", (40, 20)),
        ("mpo", ".jpg", ".jpg", (40, 20)),
        ("avif", ".avif", ".png", (40, 20)),
    ],
)
@pytest.mark.parametrize("strip", [True, False])
@pytest.mark.parametrize("export", ["pictures", "project"])
def test_a_link_export_follows_the_links_choice_in_every_format(
    env, export, strip, key, stored_ext, sent_ext, size
):
    if export == "pictures":
        set_id = _set_with(env, key)
        members = _export_set(env, set_id, strip_metadata=strip, watermark=False)
    else:
        members = _export_project(env, key, strip)
    ext, data = _the_picture(members)
    if strip:
        assert (ext, _metadata(data)) == (sent_ext, {"size": size, **CLEAN})
    else:
        assert (ext, data) == (stored_ext, env.files[key])


@pytest.mark.parametrize("key", ["tiff", "heic", "avif"])
def test_a_watermarked_link_export_removes_metadata_in_every_format(env, key):
    ext, data = _the_picture(_export_set(env, _set_with(env, key), watermark=True))
    served = _metadata(data)
    assert {name: served[name] for name in CLEAN} == CLEAN, ext


def test_a_link_to_one_picture_exports_it_without_metadata(env):
    pid = env.ids["heic"]
    tok = mint_read_token(
        env.client,
        "one picture",
        resource_type="picture",
        resource_id=pid,
        watermark=False,
    )
    members = _export(bearer_client(env.server, tok), {"id": pid})
    ext, data = _the_picture(members)
    assert (ext, _metadata(data)) == (".jpg", {"size": (40, 20), **CLEAN})


VIDEO = b"\0\0\0\x18ftypmp42" + bytes(64)
TIFF = _photo("TIFF")
WEBP = _photo("WEBP")


@pytest.mark.parametrize(
    "name, data, sent_as",
    [
        ("phone.mpo", _mpo(), "phone.mpo"),
        ("a-jpeg.heic", _photo("JPEG"), "a-jpeg.heic"),
        ("a-webp.tif", WEBP, "a-webp.tif"),
        ("photo.avif", _photo("AVIF"), "photo.png"),
        ("phone.heic", _heic(), "phone.jpg"),
        ("a-heic.mov", _heic(), "a-heic.jpg"),
        ("scan.tif", TIFF, "scan.png"),
        ("a-tiff.jpg", TIFF, "a-tiff.png"),
        ("a-tiff.mp4", TIFF, "a-tiff.png"),
        # The byte order of the file with its version number in the other one,
        # which Pillow reads as well.
        ("other-order.tif", b"II\0*" + TIFF[4:], "other-order.png"),
        ("cut-short.tif", TIFF[:200], None),
        ("cut-short.jpg", _photo("JPEG")[:200], None),
        # Its first chunk, VP8X, says that it is empty.
        ("no-header.webp", WEBP[:12] + b"VP8X" + bytes(4) + WEBP[30:], None),
        ("unknown.heic", b"not a picture", None),
    ],
)
def test_a_link_export_judges_a_picture_by_its_content(tmp_path, name, data, sent_as):
    """Whatever it is called, on disk or in memory. One it cannot read is left out."""
    (tmp_path / name).write_bytes(data)
    for put in ("write", "writestr"):
        buffer = BytesIO()
        with zipfile.ZipFile(buffer, "w") as zf:
            sink = _StripGenerationDataSink(zf, convert=True)
            if put == "write":
                sink.write(str(tmp_path / name), arcname=name)
            else:
                sink.writestr(name, data)
        members = _members(buffer.getvalue())
        assert list(members) == ([sent_as] if sent_as else []), put
        for sent in members.values():
            assert _metadata(sent) == {"size": (40, 20), **CLEAN}, put


@pytest.mark.parametrize(
    "name, data",
    [
        ("clip.mp4", VIDEO),
        ("moving.gif", _photo("GIF")),
        ("caption.txt", "a caption\n"),
    ],
)
def test_a_link_export_sends_what_the_dialog_names_as_stored(tmp_path, name, data):
    stored = data.encode() if isinstance(data, str) else data
    (tmp_path / name).write_bytes(stored)
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        sink = _StripGenerationDataSink(zf, convert=True)
        if isinstance(data, bytes):
            sink.write(str(tmp_path / name), arcname=f"disk/{name}")
        sink.writestr(name, data)
    assert set(_members(buffer.getvalue()).values()) == {stored}


def test_a_heic_keeps_its_colours_when_a_link_export_makes_a_jpeg_of_it():
    clean, ext = strip_or_convert(BytesIO(_heic()), "phone.heic")
    with Image.open(BytesIO(clean)) as sent:
        assert (ext, sent.format, sent.info["icc_profile"]) == (".jpg", "JPEG", SRGB)


# A stand-in for a print profile: the colour space in its header says CMYK.
INK = SRGB[:16] + b"CMYK" + SRGB[20:]


@pytest.mark.parametrize(
    "mode, profile, kept",
    [("CMYK", INK, None), ("RGB", SRGB, SRGB), ("YCbCr", SRGB, SRGB)],
)
def test_a_tiff_sent_as_a_png_keeps_a_profile_that_fits_its_colours(
    mode, profile, kept
):
    scan = BytesIO()
    Image.new(mode, (40, 20)).save(scan, format="TIFF", icc_profile=profile)
    scan.seek(0)
    clean, _ext = strip_or_convert(scan, "scan.tif")
    with Image.open(BytesIO(clean)) as sent:
        assert (sent.format, sent.mode) == ("PNG", "RGB")
        assert sent.info.get("icc_profile") == kept


def test_an_mpo_is_sent_as_its_first_picture():
    clean, _ext = strip_or_convert(BytesIO(_mpo()), "phone.mpo")
    with Image.open(BytesIO(_mpo())) as stored, Image.open(BytesIO(clean)) as sent:
        assert (stored.n_frames, getattr(sent, "n_frames", 1)) == (2, 1)
        assert sent.tobytes() == stored.tobytes()
    assert clean.count(b"\xff\xd8\xff") == 1


def test_an_owners_export_cleans_only_what_it_can_clean_as_it_is(tmp_path):
    """It converts nothing: a HEIC and a TIFF stay the files the owner has."""
    files = {"phone.heic": _heic(), "scan.tif": TIFF, "a-jpeg.heic": _photo("JPEG")}
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        sink = _StripGenerationDataSink(zf)
        for name, data in files.items():
            (tmp_path / name).write_bytes(data)
            sink.write(str(tmp_path / name), arcname=name)
    members = _members(buffer.getvalue())
    cleaned = _metadata(members.pop("a-jpeg.heic"))
    assert cleaned == {"size": (40, 20), **CLEAN}
    assert members == {name: files[name] for name in ("phone.heic", "scan.tif")}


@pytest.fixture
def replace_stored_file(env):
    """Save a file over a picture's own, whose format on record stays; undone."""
    kept = {}

    def _replace(key: str, data: bytes) -> None:
        stored = env.server.vault.db.run_immediate_read_task(
            lambda session: session.get(Picture, env.ids[key]).file_path
        )
        path = env.server.vault.library_picture_path(stored)
        with open(path, "rb") as f:
            kept.setdefault(path, f.read())
        with open(path, "wb") as f:
            f.write(data)

    yield _replace
    for path, data in kept.items():
        with open(path, "wb") as f:
            f.write(data)


@pytest.mark.parametrize("route", sorted(ROUTES))
@pytest.mark.parametrize("data", [TIFF, _heic()], ids=["tiff", "heic"])
def test_a_stripping_link_goes_by_the_content_of_the_stored_file(
    env, replace_stored_file, route, data
):
    replace_stored_file("jpeg", data)
    served = ROUTES[route](env, "jpeg", watermark=False)
    assert _metadata(served) == {"size": (40, 20), **CLEAN}


@pytest.mark.parametrize("route", sorted(ROUTES))
def test_a_stripping_link_refuses_a_file_it_cannot_read(
    env, replace_stored_file, route
):
    replace_stored_file("jpeg", TIFF[:200])
    tok = mint_read_token(
        env.client,
        "unreadable",
        resource_type="picture",
        resource_id=env.ids["jpeg"],
        watermark=False,
    )
    client, url = {
        "picture": (
            bearer_client(env.server, tok),
            f"{API_PREFIX}/pictures/{env.ids['jpeg']}.jpeg",
        ),
        "share": (
            TestClient(env.server.api),
            f"http://testserver/share/{tok}.jpeg",
        ),
    }[route]
    assert client.get(url).status_code == 500


def _watermark() -> bytes:
    buf = BytesIO()
    Image.new("RGBA", (4, 4), (255, 255, 255, 128)).save(buf, format="PNG")
    return buf.getvalue()


@pytest.mark.parametrize(
    "params, whole, broken",
    [
        ({}, "image_00001.tif", "image_00002.tif"),
        (
            {"keep_generation_data": False, "convert_to_strip": True},
            "image_00001.png",
            None,
        ),
        ({"watermark_bytes": _watermark()}, "image_00001.png", None),
    ],
    ids=["as stored", "stripped", "watermarked"],
)
def test_a_detection_sidecar_names_the_file_in_the_zip(tmp_path, params, whole, broken):
    """Under the name it went out with. A picture left out has no sidecar and no
    caption."""
    (tmp_path / "whole.tif").write_bytes(_sideways_cmyk_tiff())
    (tmp_path / "broken.tif").write_bytes(_sideways_cmyk_tiff()[:200])
    server = SimpleNamespace(
        vault=SimpleNamespace(library_picture_path=lambda stored: tmp_path / stored)
    )
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        ExportUtils._write_export_pictures(
            zf,
            server,
            "t",
            {"t": {"processed": 0}},
            [
                SimpleNamespace(id=1, file_path="whole.tif", description="one"),
                SimpleNamespace(id=2, file_path="broken.tif", description="two"),
            ],
            {
                "export_type_d": Picture.ExportType.FULL,
                "caption_mode_d": "description",
                "include_character_name_enabled": False,
                "scale_factor": 1.0,
                "bbox_mode_d": "coco-json",
                **params,
            },
            {},
            {},
            {},
        )
    members = _members(buffer.getvalue())
    named = {
        name: json.loads(data)["image"]
        for name, data in members.items()
        if name.endswith(".json")
    }
    expected = {"image_00001.json": whole, "image_00002.json": broken}
    assert named == {name: image for name, image in expected.items() if image}
    captions = {name.replace(".json", ".txt") for name in named}
    assert set(members) == {*named, *named.values(), *captions}


def test_a_resized_animation_left_out_has_no_caption(tmp_path):
    """A watermark is not put on an animated picture, so the picture is left out,
    also at a smaller size. The still picture beside it goes out."""
    red, blue = (Image.new("RGB", (8, 8), c) for c in ("red", "blue"))
    red.save(tmp_path / "moving.gif", save_all=True, append_images=[blue])
    red.save(tmp_path / "still.png")
    server = SimpleNamespace(
        vault=SimpleNamespace(library_picture_path=lambda stored: tmp_path / stored)
    )
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        ExportUtils._write_export_pictures(
            zf,
            server,
            "t",
            {"t": {"processed": 0}},
            [
                SimpleNamespace(id=1, file_path="moving.gif", description="one"),
                SimpleNamespace(id=2, file_path="still.png", description="two"),
            ],
            {
                "export_type_d": Picture.ExportType.FULL,
                "caption_mode_d": "description",
                "include_character_name_enabled": False,
                "scale_factor": 0.5,
                "bbox_mode_d": "coco-json",
                "watermark_bytes": _watermark(),
            },
            {},
            {},
            {},
        )
    assert set(_members(buffer.getvalue())) == {
        "image_00002.png",
        "image_00002.txt",
        "image_00002.json",
    }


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
