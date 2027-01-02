"""Colour shares (#2151): the bucketing, transparent pictures, the stored column, the colour filter and the metadata."""

import errno
import io
import json
import os
import re
import tempfile
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from PIL import Image
from sqlmodel import Session, delete, select

from pixlstash.db_models import Picture, PictureStack, Quality
from pixlstash.inference.workflows.tagging import tagger_items
from pixlstash.server import Server
from pixlstash.services.smart_sets import SmartFilterError, normalise_filter
from pixlstash.tagger_plugins.florence2 import Florence2Service
from pixlstash.tagger_plugins.joycaption import JoyCaptionPlugin
from pixlstash.tasks.colour_shares_task import ColourSharesTask
from pixlstash.tasks.missing_colour_shares_finder import MissingColourSharesFinder
from pixlstash.tasks.missing_decode_check_finder import MissingDecodeCheckFinder
from pixlstash.tasks.missing_thumbnail_finder import MissingThumbnailFinder
from pixlstash.tasks.task_type import TaskType
from pixlstash.utils.image_processing.colour_shares import (
    SWATCHES,
    SWATCH_NAMES,
    shares_from_bytes,
    shares_from_column,
    shares_from_rgb,
)
from pixlstash.utils.image_processing.image_utils import ImageUtils
from pixlstash.utils.image_processing.transparency import opaque_rgb
from pixlstash.utils.query.predicate_filter import PredicateFilter, parse_colour_entry
from pixlstash.utils.watermark import apply_watermark
from pixlstash.vault import Vault
from tests.cmyk_vectors import assert_shows_through_profile, cmyk_picture, cmyk_profile

BLUE = "#3c66ae"


def _shares_row(**named: float) -> str:
    """A stored value: the given shares by name, the rest zero."""
    return json.dumps([float(named.get(name, 0.0)) for name in SWATCH_NAMES])


# ── the bucketing ────────────────────────────────────────────────────────────


def test_pure_red_is_all_red():
    shares = shares_from_rgb(np.full((8, 8, 3), (255, 0, 0), np.uint8))
    assert shares[SWATCH_NAMES.index("red")] == 100.0
    assert sum(shares) == pytest.approx(100.0)


def test_half_white_half_black_is_split_evenly():
    rgb = np.zeros((10, 10, 3), np.uint8)
    rgb[:5] = 255
    shares = shares_from_rgb(rgb)
    assert shares[SWATCH_NAMES.index("white")] == 50.0
    assert shares[SWATCH_NAMES.index("black")] == 50.0
    assert sum(shares) == pytest.approx(100.0)


def test_noise_still_sums_to_exactly_one_hundred():
    rng = np.random.default_rng(7)
    shares = shares_from_rgb(rng.integers(0, 256, size=(37, 41, 3), dtype=np.uint8))
    assert len(shares) == 12
    assert sum(shares) == pytest.approx(100.0, abs=1e-9)
    # Every value is a tenth of a percent.
    assert all(round(v * 10) == pytest.approx(v * 10) for v in shares)


def test_a_blue_patch_counts_as_blue():
    rgb = np.full(
        (6, 6, 3), tuple(int(BLUE[i : i + 2], 16) for i in (1, 3, 5)), np.uint8
    )
    shares = shares_from_rgb(rgb)
    assert shares[SWATCH_NAMES.index("blue")] == 100.0


def test_transparent_pixels_read_as_white_not_black():
    buffer = io.BytesIO()
    Image.new("RGBA", (4, 4), (0, 0, 0, 0)).save(buffer, format="PNG")
    shares = shares_from_bytes(buffer.getvalue())
    assert shares[SWATCH_NAMES.index("white")] == 100.0


def test_a_cmyk_thumbnail_shows_the_colours_its_profile_gives():
    """The shares are read from the thumbnail, so a CMYK picture's thumbnail
    must show it through its embedded profile, as the lightbox does, not in
    Pillow's plain ink inversion."""
    profile = cmyk_profile()
    data = cmyk_picture(profile)
    with Image.open(io.BytesIO(data)) as img:
        thumbnail, _w, _h, _crop = ImageUtils.render_thumbnail(img)
    with Image.open(io.BytesIO(thumbnail)) as thumb:
        assert "icc_profile" not in thumb.info
        assert_shows_through_profile(thumb, data, profile)


def test_column_reader_treats_sentinel_and_null_as_no_summary():
    assert shares_from_column(None) is None
    assert shares_from_column("[]") is None
    assert shares_from_column(_shares_row(blue=14)) == [
        0.0 if n != "blue" else 14.0 for n in SWATCH_NAMES
    ]
    # Malformed values a hand edit could leave read as none, never raise.
    assert shares_from_column("not json") is None
    assert shares_from_column("[1, 2]") is None
    assert shares_from_column(json.dumps(["a"] * len(SWATCH_NAMES))) is None
    assert shares_from_column(json.dumps([None] * len(SWATCH_NAMES))) is None


# ── transparent pictures ─────────────────────────────────────────────────────
# Each picture here hides pure red under its transparent half, as an editor or a
# matte node can leave it. Every reader that turns a picture into plain RGB lays
# it over white instead: the thumbnail, the colour summary taken from it, the
# loaders the tagger, captioner, quality and face tasks use, and the watermarked
# render a share link serves.

BLUE_RGB = tuple(int(BLUE[i : i + 2], 16) for i in (1, 3, 5))
HIDDEN_RED = (255, 0, 0)
SIZE = (64, 64)
MODES = ("RGBA", "P", "RGB")


def _hidden_red(mode: str) -> Image.Image:
    """Left half opaque blue, right half clear with red stored under it.

    ``RGBA`` uses an alpha channel, ``P`` a transparent palette entry and
    ``RGB`` a tRNS colour key, the three ways a PNG says "see-through".
    """
    w, h = SIZE
    if mode == "RGBA":
        img = Image.new("RGBA", SIZE, HIDDEN_RED + (0,))
        img.paste(BLUE_RGB + (255,), (0, 0, w // 2, h))
        return img
    if mode == "P":
        img = Image.new("P", SIZE, 0)
        img.putpalette(list(HIDDEN_RED) + list(BLUE_RGB))
        img.paste(1, (0, 0, w // 2, h))
        img.info["transparency"] = 0
        return img
    img = Image.new("RGB", SIZE, HIDDEN_RED)
    img.paste(BLUE_RGB, (0, 0, w // 2, h))
    img.info["transparency"] = HIDDEN_RED
    return img


@pytest.fixture(params=MODES)
def png_path(request, tmp_path):
    mode = request.param
    path = tmp_path / f"clear-{mode}.png"
    img = _hidden_red(mode)
    if mode == "RGBA":
        img.save(path)
    else:
        img.save(path, transparency=img.info["transparency"])
    return str(path)


def _assert_white_not_red(rgb: np.ndarray) -> None:
    """The clear half reads as white, and no pixel anywhere is the hidden red."""
    rgb = np.asarray(rgb).astype(int)
    reds = (rgb[..., 0] > 150) & (rgb[..., 1] < 100) & (rgb[..., 2] < 100)
    assert not reds.any(), f"{int(reds.sum())} pixels show the hidden red"
    clear_half = rgb[:, rgb.shape[1] * 3 // 4 :]
    assert clear_half.min() > 240, "the clear half is not white"


@pytest.mark.parametrize("mode", MODES)
def test_opaque_rgb_lays_a_clear_pixel_over_white(mode):
    out = opaque_rgb(_hidden_red(mode))
    assert out.mode == "RGB"
    _assert_white_not_red(np.asarray(out))
    assert out.getpixel((0, 0)) == BLUE_RGB


def test_opaque_rgb_ignores_a_transparent_grey_of_a_16_bit_picture():
    # The PNG's transparent grey is the 16-bit value 117, which no pixel holds;
    # 30000 becomes 117 on the scaled picture and must stay visible.
    buffer = io.BytesIO()
    Image.new("I;16", (4, 4), 30000).save(buffer, "PNG", transparency=117)
    out = opaque_rgb(Image.open(buffer))
    assert out.getpixel((0, 0)) == (117, 117, 117)


def test_opaque_rgb_leaves_an_opaque_picture_as_it_is():
    img = Image.new("RGB", SIZE, HIDDEN_RED)
    out = opaque_rgb(img)
    assert out is not img
    assert out.getpixel((0, 0)) == HIDDEN_RED


def test_the_thumbnail_and_its_colours_show_white_not_the_hidden_red(png_path):
    with Image.open(png_path) as img:
        thumbnail_bytes, *_ = ImageUtils.render_thumbnail(img)
    with Image.open(io.BytesIO(thumbnail_bytes)) as thumb:
        _assert_white_not_red(np.asarray(thumb.convert("RGB")))
    shares = shares_from_bytes(thumbnail_bytes)
    assert shares[SWATCH_NAMES.index("red")] == 0.0
    assert shares[SWATCH_NAMES.index("white")] >= 45.0


def test_the_thumbnail_task_input_shows_white_not_the_hidden_red(png_path):
    # The thumbnail task and route load the file to an array first.
    arr = ImageUtils.load_image_or_video(png_path)
    # An array is taken as BGR, as OpenCV hands it over.
    thumbnail_bytes, *_ = ImageUtils.render_thumbnail(arr[..., ::-1].copy())
    with Image.open(io.BytesIO(thumbnail_bytes)) as thumb:
        _assert_white_not_red(np.asarray(thumb.convert("RGB")))


# Each as RGB: the quality, plugin, face and scoring tasks read through these.
LOADERS = {
    "load_image_or_video": ImageUtils.load_image_or_video,
    "load_image_reduced": lambda p: ImageUtils.load_image_reduced(p, 32),
    "load_image_bgr_reduced": lambda p: ImageUtils.load_image_bgr_reduced(p, 32)[0][
        ..., ::-1
    ],
    "load_image_or_video_bgr": lambda p: ImageUtils.load_image_or_video_bgr(p)[
        ..., ::-1
    ],
}


@pytest.mark.parametrize("loader", LOADERS)
def test_the_ml_loaders_show_white_not_the_hidden_red(png_path, loader):
    _assert_white_not_red(LOADERS[loader](png_path))


def test_the_tagger_input_shows_white_not_the_hidden_red(png_path):
    ((_key, image),) = tagger_items(png_path)
    _assert_white_not_red(np.asarray(image))


def _florence(fed: list) -> Florence2Service:
    """Florence-2 without its model: it records each picture it is given."""
    service = Florence2Service(device="cpu")
    service._model = object()

    def processor(images, **_):
        fed.extend(images)
        raise RuntimeError("the pictures are read, nothing more is needed")

    service._processor = processor
    service._infer_single = fed.append
    return service


def _joycaption(fed: list) -> JoyCaptionPlugin:
    """JoyCaption without its model: it records each picture it is given."""
    plugin = JoyCaptionPlugin()
    plugin._service = SimpleNamespace(
        generate_caption=lambda image, *_: fed.append(image),
        generate_captions_batch=lambda images, *_: fed.extend(images) or [""],
    )
    return plugin


CAPTIONERS = {
    "florence, one picture": lambda path, fed: _florence(fed).generate_caption(path),
    "florence, a batch": lambda path, fed: _florence(fed).generate_captions_batch(
        [path]
    ),
    "florence, find an object": lambda path, fed: _florence(fed)._run_batch(
        [path],
        "",
        None,
        what="objects",
        num_beams=1,
        max_new_tokens=1,
        max_dim=64,
    ),
    "joycaption, tags": lambda path, fed: _joycaption(fed).tag_images([path], {}),
    "joycaption, description": lambda path, fed: _joycaption(fed).generate_descriptions(
        [path], {}
    ),
}


@pytest.mark.parametrize("captioner", CAPTIONERS)
def test_the_captioner_input_shows_white_not_the_hidden_red(png_path, captioner):
    fed: list = []
    CAPTIONERS[captioner](png_path, fed)
    assert fed
    for image in fed:
        _assert_white_not_red(np.asarray(image))


@pytest.mark.parametrize("mode", MODES)
def test_a_watermarked_render_shows_white_not_the_hidden_red(mode):
    mark = io.BytesIO()
    Image.new("RGBA", (16, 16), (0, 0, 0, 0)).save(mark, format="PNG")
    out = apply_watermark(_hidden_red(mode), mark.getvalue())
    assert out.mode == "RGB"
    _assert_white_not_red(np.asarray(out))


def test_a_picture_laid_over_white_keeps_its_colour_profile():
    """The colours are still the profile's, so a render that lost it would show
    them too dull."""
    img = _hidden_red("RGBA")
    img.info["icc_profile"] = b"a wide-gamut profile"
    assert opaque_rgb(img).info == {"icc_profile": b"a wide-gamut profile"}


# ── the query parameter ──────────────────────────────────────────────────────


def test_a_well_formed_entry_parses_to_its_index_and_bound():
    assert parse_colour_entry("blue:10") == (SWATCH_NAMES.index("blue"), 10.0)
    assert parse_colour_entry("Grey:0") == (SWATCH_NAMES.index("grey"), 0.0)


@pytest.mark.parametrize(
    "entry",
    ["mauve:10", "blue", "blue:", "blue:lots", "blue:101", "blue:-1", "blue:nan"],
)
def test_a_malformed_entry_is_a_422(entry):
    with pytest.raises(HTTPException) as caught:
        parse_colour_entry(entry)
    assert caught.value.status_code == 422


# ── the server: finder, task, filter, metadata ───────────────────────────────


@pytest.fixture(scope="module")
def server():
    with tempfile.TemporaryDirectory() as temp_dir:
        with Server(f"{temp_dir}/server-config.json") as srv:
            # The real sweep would fill these rows under the test.
            srv.vault._work_planner.detach_finders([TaskType.COLOUR_SHARES])
            yield srv


@pytest.fixture(scope="module")
def client(server):
    client = TestClient(server.api)
    response = client.post(
        "/login", json={"username": "testuser", "password": "testpassword"}
    )
    assert response.status_code == 200, response.text
    return client


def _write_thumbnail(server, file_path: str, image: Image.Image) -> None:
    thumb = ImageUtils.get_thumbnail_path(server.vault.image_root, file_path)
    os.makedirs(os.path.dirname(thumb), exist_ok=True)
    image.save(thumb, format="WEBP")


@pytest.fixture
def pictures(server):
    red = Image.new("RGB", (16, 16), (255, 0, 0))
    _write_thumbnail(server, "colour/red.webp", red)
    with open(
        ImageUtils.get_thumbnail_path(server.vault.image_root, "colour/garbage.webp"),
        "wb",
    ) as handle:
        handle.write(b"not an image")
    # A source with no thumbnail: the failure is pinned to it.
    source = ImageUtils.resolve_picture_path(
        server.vault.image_root, "colour/missing.webp"
    )
    os.makedirs(os.path.dirname(source), exist_ok=True)
    red.save(source, format="WEBP")
    rows = {
        "blue14": dict(colour_shares=_shares_row(blue=14.0, grey=86.0)),
        "blue5_grey20": dict(colour_shares=_shares_row(blue=5.0, grey=20.0)),
        "blue12_grey12": dict(colour_shares=_shares_row(blue=12.0, grey=12.0)),
        "null": dict(),
        "sentinel": dict(colour_shares="[]"),
        "deleted": dict(colour_shares=_shares_row(blue=90.0), deleted=True),
        "todo_red": dict(
            file_path="colour/red.webp", thumbnail_width=16, thumbnail_height=16
        ),
        "todo_garbage": dict(
            file_path="colour/garbage.webp", thumbnail_width=16, thumbnail_height=16
        ),
        "todo_missing": dict(
            file_path="colour/missing.webp", thumbnail_width=16, thumbnail_height=16
        ),
    }

    def create(session: Session):
        made = {name: Picture(**values) for name, values in rows.items()}
        session.add_all(made.values())
        session.commit()
        return {name: pic.id for name, pic in made.items()}

    ids = server.vault.db.run_task(create)
    yield ids

    def remove(session: Session):
        session.exec(delete(Picture).where(Picture.id.in_(ids.values())))
        session.commit()

    server.vault.db.run_task(remove)
    # SQLite reuses ids after the delete: no suppression may outlive the rows.
    for pid in ids.values():
        server.vault.db.unprocessable_images.discard(pid)


def _matching(server, ids, *entries):
    def query(session: Session):
        stmt = PredicateFilter(colour_filter=list(entries)).apply(select(Picture.id))
        return set(session.exec(stmt).all())

    found = server.vault.db.run_immediate_read_task(query)
    return {name for name, pid in ids.items() if pid in found}


def test_a_colour_entry_compares_the_stored_share(server, pictures):
    assert _matching(server, pictures, "blue:10") == {"blue14", "blue12_grey12"}
    assert _matching(server, pictures, "blue:20") == set()


def test_entries_are_anded(server, pictures):
    assert _matching(server, pictures, "blue:10", "grey:10") == {
        "blue14",
        "blue12_grey12",
    }
    assert _matching(server, pictures, "blue:10", "grey:50") == {"blue14"}


def test_null_and_sentinel_never_match(server, pictures):
    matched = _matching(server, pictures, "blue:0")
    assert "null" not in matched
    assert "sentinel" not in matched


def test_the_route_rejects_a_bad_swatch_with_422(client):
    response = client.get("/api/v1/pictures", params={"colour": "mauve:10"})
    assert response.status_code == 422, response.text


def test_finder_and_task_fill_the_column_and_stop_selecting(server, pictures):
    finder = MissingColourSharesFinder(server.vault.db)

    def candidates(session: Session):
        return {p.id for p in finder._fetch_candidates(session, 1000)}

    before = server.vault.db.run_immediate_read_task(candidates)
    assert {
        pictures["todo_red"],
        pictures["todo_garbage"],
        pictures["todo_missing"],
    } <= before
    # No thumbnail yet, so the finder leaves it for MissingThumbnailFinder.
    assert pictures["null"] not in before
    assert pictures["sentinel"] not in before

    todo = [
        Picture(id=pictures[name], file_path=file_path)
        for name, file_path in (
            ("todo_red", "colour/red.webp"),
            ("todo_garbage", "colour/garbage.webp"),
            ("todo_missing", "colour/missing.webp"),
        )
    ]
    ColourSharesTask(server.vault.db, todo)._run_task()

    def read(session: Session):
        return {
            p.id: p.colour_shares
            for p in session.exec(
                select(Picture).where(Picture.id.in_(pictures.values()))
            ).all()
        }

    stored = server.vault.db.run_immediate_read_task(read)
    red = shares_from_column(stored[pictures["todo_red"]])
    assert red[SWATCH_NAMES.index("red")] == 100.0
    # A failure writes nothing durable: the picture stays NULL and is skipped
    # until its file changes (or the server restarts), never stamped empty.
    assert stored[pictures["todo_garbage"]] is None
    assert stored[pictures["todo_missing"]] is None

    after = server.vault.db.run_immediate_read_task(candidates)
    assert pictures["todo_red"] not in after
    assert pictures["todo_garbage"] not in after
    assert pictures["todo_missing"] not in after


def test_metadata_serves_the_list_and_null(client, pictures):
    response = client.get(f"/api/v1/pictures/{pictures['blue14']}/metadata")
    assert response.status_code == 200, response.text
    shares = response.json()["colour_shares"]
    assert isinstance(shares, list) and len(shares) == 12
    assert shares[SWATCH_NAMES.index("blue")] == 14.0

    for name in ("null", "sentinel"):
        body = client.get(f"/api/v1/pictures/{pictures[name]}/metadata").json()
        assert body["colour_shares"] is None


def test_the_task_never_overwrites_a_value_already_stored(server, pictures):
    # blue14 has a value; handed a readable red thumbnail, the task would write
    # all-red over it if it did not check that the column is still NULL.
    ColourSharesTask(
        server.vault.db,
        [Picture(id=pictures["blue14"], file_path="colour/red.webp")],
    )._run_task()

    def read(session: Session):
        return session.get(Picture, pictures["blue14"]).colour_shares

    assert server.vault.db.run_immediate_read_task(read) == _shares_row(
        blue=14.0, grey=86.0
    )


def test_a_stack_shows_by_its_member_holding_the_colour(server):
    # The cover has no blue; a variant does. The stack must still show, by it.
    def create(session: Session):
        stack = PictureStack()
        session.add(stack)
        session.flush()
        cover = Picture(
            stack_id=stack.id,
            stack_position=0,
            colour_shares=_shares_row(grey=100.0),
        )
        variant = Picture(
            stack_id=stack.id,
            stack_position=1,
            colour_shares=_shares_row(blue=30.0, grey=70.0),
        )
        session.add_all([cover, variant])
        session.commit()
        return stack.id, cover.id, variant.id

    stack_id, cover_id, variant_id = server.vault.db.run_task(create)
    try:

        def leaders(session: Session):
            return {
                p.id
                for p in Picture.find(
                    session,
                    stack_leaders_only=True,
                    colour_filter=["blue:10"],
                    id=[cover_id, variant_id],
                )
            }

        assert server.vault.db.run_immediate_read_task(leaders) == {variant_id}
    finally:

        def remove(session: Session):
            session.exec(delete(Picture).where(Picture.stack_id == stack_id))
            session.exec(delete(PictureStack).where(PictureStack.id == stack_id))
            session.commit()

        server.vault.db.run_task(remove)


def test_the_frontend_draws_the_same_swatches_in_the_same_order():
    # The grid's swatches are these buckets' fills: tuning one side alone
    # would show a colour the filter does not search for.
    path = os.path.join(
        os.path.dirname(__file__), "..", "frontend", "src", "utils", "colourSwatches.js"
    )
    with open(path, encoding="utf-8") as handle:
        source = handle.read()
    drawn = re.findall(r'id: "(\w+)", label: "\w+", fill: "(#[0-9a-f]{6})"', source)
    assert drawn == [(name, hex_) for name, hex_ in SWATCHES]


def test_the_tasks_tab_counts_what_is_left(server, pictures):
    count = server.vault._count_missing_colour_shares
    held = server.vault.db.unprocessable_images.active_suppressed_ids()
    left = server.vault.db.run_immediate_read_task(count, held)
    # The three thumbnails waiting to be read; "null" has no thumbnail yet.
    assert left >= 3
    ColourSharesTask(
        server.vault.db,
        [Picture(id=pictures["todo_red"], file_path="colour/red.webp")],
    )._run_task()
    assert server.vault.db.run_immediate_read_task(count, held) == left - 1


def test_a_smart_set_keeps_a_colour_rule_and_refuses_a_bad_one():
    assert normalise_filter("colour=blue%3A10&sort=DATE") == "colour=blue%3A10"
    with pytest.raises(SmartFilterError):
        normalise_filter("colour=mauve%3A10")


# ---------------------------------------------------------------------------
# Pictures added before their kind of file was read with its right colours
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def old_vault(tmp_path_factory):
    """A library whose background work only runs when a test asks for it."""
    with Vault(image_root=str(tmp_path_factory.mktemp("old"))) as vault:
        yield vault


def _save(vault, name: str, image: Image.Image | bytes) -> None:
    path = ImageUtils.resolve_picture_path(vault.image_root, name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if isinstance(image, Image.Image):
        image.save(path)
    else:
        with open(path, "wb") as handle:
            handle.write(image)


def _add_measured(vault, name: str, **columns) -> int:
    """A picture row with everything measured, as an older build left it."""

    def add(session: Session) -> int:
        pic = Picture(
            file_path=name,
            **{
                "decode_version": None,
                "thumbnail_width": 7,
                "colour_shares": "[]",
                "image_embedding": b"old",
                "smart_score": 0.5,
                "description": "kept",
            }
            | columns,
        )
        session.add(pic)
        session.flush()
        session.add(Quality(picture_id=pic.id, sharpness=0.5))
        session.commit()
        return pic.id

    return vault.db.run_task(add)


def _decode_check_finder(vault) -> MissingDecodeCheckFinder:
    return MissingDecodeCheckFinder(vault.db, vault.library_picture_path)


def _check_old_pictures(vault) -> None:
    _decode_check_finder(vault).find_task()._run_task()


def _measured(vault, picture_id: int) -> tuple:
    def read(session: Session):
        pic = session.get(Picture, picture_id)
        sharpness = session.exec(
            select(Quality.sharpness).where(Quality.picture_id == picture_id)
        ).one()
        return (
            pic.decode_version,
            pic.description,
            {
                value is None
                for value in (
                    pic.thumbnail_width,
                    pic.colour_shares,
                    pic.image_embedding,
                    pic.smart_score,
                    sharpness,
                )
            },
        )

    return vault.db.run_immediate_read_task(read)


_RED = Image.new("RGB", (8, 8), (255, 0, 0))


@pytest.mark.parametrize(
    "name, image, read_again",
    [
        ("cmyk.jpg", cmyk_picture(cmyk_profile()), True),
        ("grey16.png", Image.new("I;16", (8, 8), 30000), True),
        ("clear.png", _hidden_red("RGBA"), True),
        ("clear-palette.png", _hidden_red("P"), True),
        ("opaque-alpha.png", _RED.convert("RGBA"), False),
        ("plain.png", _RED, False),
        ("broken.png", b"not a picture", False),
        ("clip.mp4", b"not a video", False),
        ("gone.png", None, False),
    ],
)
def test_an_old_picture_is_read_again_only_if_its_colours_were_wrong(
    old_vault, name, image, read_again
):
    _save(old_vault, "old/keeps-the-folder-in-use.txt", b"")
    if image is not None:
        _save(old_vault, f"old/{name}", image)
    picture_id = _add_measured(old_vault, f"old/{name}")

    _check_old_pictures(old_vault)

    assert _measured(old_vault, picture_id) == (1, "kept", {read_again})
    assert _decode_check_finder(old_vault).find_task() is None


def test_an_old_picture_gets_a_thumbnail_with_its_right_colours(old_vault):
    data, profile = cmyk_picture(cmyk_profile()), cmyk_profile()
    name = "old/redraw.jpg"
    _save(old_vault, name, data)
    thumb = ImageUtils.get_thumbnail_path(old_vault.image_root, name)
    os.makedirs(os.path.dirname(thumb), exist_ok=True)
    with Image.open(io.BytesIO(data)) as img:
        img.convert("RGB").save(thumb, format="WEBP")
    picture_id = _add_measured(old_vault, name)

    _check_old_pictures(old_vault)
    task = MissingThumbnailFinder(
        old_vault.db, old_vault.library_picture_path
    ).find_task()
    task._run_task()

    assert picture_id in task.params["picture_ids"]
    with Image.open(thumb) as img:
        assert_shows_through_profile(img.convert("RGB"), data, profile)


def test_a_picture_added_now_is_not_checked(old_vault):
    _save(old_vault, "old/new.png", _hidden_red("RGBA"))

    def add(session: Session) -> None:
        session.add(Picture(file_path="old/new.png", thumbnail_width=7))
        session.commit()

    old_vault.db.run_task(add)

    assert _decode_check_finder(old_vault).find_task() is None


@pytest.mark.parametrize(
    "error", [OSError(errno.EIO, "the drive does not answer"), MemoryError()]
)
def test_an_old_picture_that_cannot_be_read_for_now_is_checked_later(old_vault, error):
    _save(old_vault, "old/busy.png", _hidden_red("RGBA"))
    picture_id = _add_measured(old_vault, "old/busy.png")

    def busy(path):
        raise error

    finder = MissingDecodeCheckFinder(
        old_vault.db, old_vault.library_picture_path, open_picture=busy
    )
    finder.find_task()._run_task()
    assert _measured(old_vault, picture_id) == (None, "kept", {False})

    _check_old_pictures(old_vault)
    assert _measured(old_vault, picture_id) == (1, "kept", {True})


def test_an_old_picture_the_disk_refuses_waits_for_a_restart(old_vault):
    _save(old_vault, "old/refused.png", _hidden_red("RGBA"))
    picture_id = _add_measured(old_vault, "old/refused.png")
    registry = old_vault.db.unprocessable_images

    def refused(path):
        raise OSError(errno.EIO, "the drive does not answer", path)

    def find_task():
        return MissingDecodeCheckFinder(
            old_vault.db, old_vault.library_picture_path, open_picture=refused
        ).find_task()

    try:
        for _ in range(registry.TRANSIENT_MISS_LIMIT):
            find_task()._run_task()
        assert _measured(old_vault, picture_id) == (None, "kept", {False})
        assert find_task() is None
    finally:
        registry.discard(picture_id)

    _check_old_pictures(old_vault)
    assert _measured(old_vault, picture_id) == (1, "kept", {True})


def test_an_old_picture_without_a_path_for_now_waits_for_a_restart(old_vault):
    _save(old_vault, "old/unlisted.png", _hidden_red("RGBA"))
    picture_id = _add_measured(old_vault, "old/unlisted.png")
    finder = MissingDecodeCheckFinder(old_vault.db, lambda stored: None)

    task = finder.find_task()
    task._run_task()
    finder.on_task_complete(task, None)

    assert _measured(old_vault, picture_id) == (None, "kept", {False})
    assert finder.find_task() is None
    _check_old_pictures(old_vault)
    assert _measured(old_vault, picture_id) == (1, "kept", {True})


def test_colours_of_a_thumbnail_thrown_away_meanwhile_are_not_kept(
    old_vault, monkeypatch
):
    def forget_other_pictures(session: Session) -> None:
        session.exec(delete(Picture))
        session.commit()

    old_vault.db.run_task(forget_other_pictures)
    name = "old/meanwhile.png"
    _save(old_vault, name, _hidden_red("RGBA"))
    thumb = ImageUtils.get_thumbnail_path(old_vault.image_root, name)
    os.makedirs(os.path.dirname(thumb), exist_ok=True)
    _RED.save(thumb, format="WEBP")
    picture_id = _add_measured(old_vault, name, colour_shares=None)
    colours = MissingColourSharesFinder(old_vault.db).find_task()

    def read_while_checked(data):
        _check_old_pictures(old_vault)
        MissingThumbnailFinder(
            old_vault.db, old_vault.library_picture_path
        ).find_task()._run_task()
        return shares_from_bytes(data)

    with monkeypatch.context() as patch:
        patch.setattr(
            "pixlstash.tasks.colour_shares_task.shares_from_bytes", read_while_checked
        )
        colours._run_task()
    MissingColourSharesFinder(old_vault.db).find_task()._run_task()

    stored = old_vault.db.run_immediate_read_task(
        lambda session: session.get(Picture, picture_id).colour_shares
    )
    shares = dict(zip(SWATCH_NAMES, shares_from_column(stored)))
    assert shares["red"] == 0
    assert shares["white"] == pytest.approx(50, abs=5)
