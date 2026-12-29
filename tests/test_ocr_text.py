"""Text read out of pictures (#1197): matching, search, the text routes, the task."""

import json
import tempfile
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw, ImageFont
from sqlmodel import Session, delete, select, text

from pixlstash.database import (
    OCR_TEXT_MATCH_WEIGHT,
    SEARCH_MATCH_FLOORS,
    description_text_match,
    ocr_query_terms,
    ocr_text_match,
    ocr_word_matches,
    prompt_text_match,
)
from pixlstash.db_models import Picture, Tag
from pixlstash.db_models.quality import Quality
from pixlstash.db_models.tag import make_description_sentinel
from pixlstash.inference.engine import InferenceEngine
from pixlstash.search.dense import Vectors
from pixlstash.server import Server
from pixlstash.tagger_plugins.clip_service import CLIP_MODEL_NAME, CLIP_MODEL_WEIGHTS
from pixlstash.tagger_plugins.sbert import SBERT_MODEL_NAME
from pixlstash.task_runner import TaskCancelledError
from pixlstash.tagger_plugins.florence2 import _words_from_ocr_regions
from pixlstash.tasks.base_task import TaskPriority
from pixlstash.tasks.missing_ocr_finder import MissingOcrFinder
from pixlstash.tasks.ocr_task import OCR_MIN_TEXT_SCORE, OcrTask
from pixlstash.tasks.task_type import TaskType
from pixlstash.utils.comfyui_utilities import extract_comfy_workflow_info
from pixlstash.utils.image_processing.image_utils import ImageUtils

RECEIPT = (
    "BAKERY No.4\nHARBOUR ST. 12\n14/09/2026 10:42\nSourdough 6.50\n"
    "Croissant x2 5.00\nC0FFEE 3.80\nFlat white 4.20\nRhubarb tart 4.80\n"
    "TOTAL 24.30\nCARD 24.30\nTHANK YOU!\nSEE YOU SOON"
)
MENU = "MENU\nEspresso 3.00\nCoffee 3.50\nTea 3.00\nCake 4.50"
SCREENSHOT = (
    "Settings\nNotifications\nAllow notifications from this application\n"
    "Show previews Always\nSound Default\nBadges On\nLock screen Show"
)

# Queries that must NOT match any of the known text-heavy pictures above. A
# regression that lets a page of words answer searches it has nothing to do
# with shows up here first: near misses of words they do carry ("cart" against
# CARD, "cafe" against CAKE), short words, and ordinary photo searches.
MUST_NOT_MATCH = [
    "cat",
    "cart",
    "cafe",
    "rake",
    "moon",
    "shank",
    "sound effects",
    "portrait of a woman",
    "red car",
    "coffee shop",
    "notification bell",
    "tea party",
]


def _lines(*rows):
    return [
        [
            {"text": word, "box": [0.1 * i, 0.1 * r, 0.05, 0.02]}
            for i, word in enumerate(row.split())
        ]
        for r, row in enumerate(rows)
    ]


# ── matching ─────────────────────────────────────────────────────────────────


def test_misread_word_matches_but_short_words_must_be_exact():
    assert ocr_word_matches("coffee", "C0FFEE")
    assert ocr_word_matches("thank", "THANK")
    assert ocr_word_matches("you", "YOU!")
    assert not ocr_word_matches("cart", "CARD")
    assert not ocr_word_matches("cafe", "Cake")
    assert not ocr_word_matches("coffee", "toffees")
    # One edit is allowed from five letters, but never on the first letter.
    assert ocr_word_matches("loose", "L0OSE")
    assert not ocr_word_matches("loose", "goose")
    assert not ocr_word_matches("shank", "THANK")


def test_query_terms_drop_stopwords_unless_nothing_is_left():
    assert ocr_query_terms("receipt from the bakery") == ("receipt", "bakery")
    assert ocr_query_terms("of") == ("of",)


def test_every_query_word_must_appear():
    assert ocr_text_match(RECEIPT, "coffee") == 1.0
    assert ocr_text_match(RECEIPT, "flat white") == 1.0
    assert ocr_text_match(RECEIPT, "flat espresso") == 0.0
    assert ocr_text_match(MENU, "espresso coffee") == 1.0
    assert ocr_text_match(None, "coffee") == 0.0
    assert ocr_text_match("", "coffee") == 0.0


def test_a_description_matches_on_its_exact_words():
    caption = "A male lion lying on dry grass in the savanna."
    assert description_text_match(caption, "savanna") == 1.0
    assert description_text_match(caption, "lion on the grass") == 1.0
    assert description_text_match(caption, "lion beach") == 0.0
    # No edits: a caption has no misread letters to forgive.
    assert description_text_match("A bench in a park.", "beach") == 0.0
    assert description_text_match(caption, "savannas") == 0.0
    assert (
        description_text_match(make_description_sentinel("joycaption"), "joycaption")
        == 0.0
    )
    assert description_text_match(None, "lion") == 0.0


@pytest.mark.parametrize("query", ["the", "in", "on the", "of a", "!"])
def test_a_query_of_common_words_matches_no_description(query):
    caption = "A male lion lying on top of the dry grass in a savanna."
    assert description_text_match(caption, query) == 0.0


def test_a_description_word_matches_in_either_unicode_form():
    composed, decomposed = "caf\u00e9", "cafe\u0301"
    assert description_text_match(f"A small {decomposed}.", composed) == 1.0
    assert description_text_match(f"A small {composed}.", decomposed) == 1.0
    assert description_text_match("A sign that says STRASSE.", "stra\u00dfe") == 1.0


PROMPT = (
    "masterpiece, 1girl, long_hair, (red umbrella:1.2), [harbour|old town] BREAK "
    "embedding:easynegative Embedding:badhands <lora:add_detail:0.8> rain"
)


@pytest.mark.parametrize(
    "query",
    ["umbrella", "Masterpiece", "town", "rain", "hair", "long hair", "red_umbrella"],
)
def test_a_prompt_matches_on_its_words(query):
    assert prompt_text_match(PROMPT, query) == 1.0


@pytest.mark.parametrize(
    "query",
    [
        "lora",
        "detail",
        "embedding",
        "easynegative",
        "badhands",
        "the",
        "blue umbrella",
        "umbrellas",
        "brella",
    ],
)
def test_a_prompt_does_not_match_on_file_names_or_other_words(query):
    assert prompt_text_match(PROMPT, query) == 0.0
    assert prompt_text_match(None, query) == 0.0


@pytest.mark.parametrize("query", MUST_NOT_MATCH)
def test_known_text_heavy_pictures_do_not_answer_unrelated_queries(query):
    for page in (RECEIPT, MENU, SCREENSHOT):
        assert ocr_text_match(page, query) == 0.0, (query, page.splitlines()[0])


# ── word boxes from Florence line regions ────────────────────────────────────


def test_line_regions_split_into_word_boxes_by_character_share():
    lines = _words_from_ocr_regions(
        quad_boxes=[
            [40, 246, 278, 246, 278, 282, 40, 282],
            [40, 47, 282, 47, 282, 81, 40, 81],
            [0, 0, 0, 0, 0, 0, 0, 0],
            [10, 10, 50, 10, 50, 20, 10, 20],
        ],
        labels=["  COFFEE 3.80 ", "</s>BAKERY No.4", "degenerate", "   "],
        image_size=(800, 600),
    )
    assert [[w["text"] for w in line] for line in lines] == [
        ["BAKERY", "No.4"],
        ["COFFEE", "3.80"],
    ]
    bakery, no4 = lines[0]
    # "BAKERY No.4" is 11 characters over 242 px: 22 px a character.
    assert bakery["box"] == [
        0.05,
        round(47 / 600, 4),
        round(132 / 800, 4),
        round(34 / 600, 4),
    ]
    assert no4["box"][0] == round((40 + 7 * 22) / 800, 4)
    assert no4["box"][2] == round(4 * 22 / 800, 4)
    # Padding around a label takes no width: "COFFEE 3.80" is 11 characters
    # over 238 px, starting at the box's left edge.
    coffee, _ = lines[1]
    assert coffee["box"][0] == 0.05
    assert coffee["box"][2] == round(6 * 238 / 11 / 800, 4)


# ── which pictures are worth reading ─────────────────────────────────────────

INVOICE_LINE = "Invoice 2026-114  Total due 1,284.50  Payment within 30 days"


def _page(width, height, font_px, line=INVOICE_LINE, two_tone=False):
    """A rendered page of black text on white, as a PDF export or scan gives."""
    page = Image.new("L", (width, height), 255)
    draw = ImageDraw.Draw(page)
    if two_tone:
        draw.fontmode = "1"  # no anti-aliasing: a 1-bit scan or fax
    font = ImageFont.load_default(size=font_px)
    y = int(height * 0.06)
    while y < height * 0.94:
        draw.text((int(width * 0.08), y), line, fill=0, font=font)
        y += int(font_px * 1.5)
    return np.array(page.convert("RGB"))


def _screenshot(width, height, font_px):
    """A settings window: dark title bar, grey sidebar, rows of text."""
    shot = Image.new("RGB", (width, height), (250, 250, 250))
    draw = ImageDraw.Draw(shot)
    font = ImageFont.load_default(size=font_px)
    draw.rectangle([0, 0, width, font_px * 3], fill=(32, 33, 36))
    draw.text((font_px, font_px), "Settings", fill=(230, 230, 230), font=font)
    sidebar = width // 5
    draw.rectangle([0, font_px * 3, sidebar, height], fill=(238, 240, 244))
    y = font_px * 4
    while y < height - font_px * 2:
        draw.text((font_px, y), "Notifications", fill=(40, 40, 40), font=font)
        draw.text(
            (sidebar + font_px * 2, y),
            "Allow notifications from this application",
            fill=(20, 20, 20),
            font=font,
        )
        y += font_px * 2
    return np.array(shot)


@pytest.mark.parametrize(
    "picture",
    [
        pytest.param(lambda: _page(512, 724, 12), id="page-512px"),
        pytest.param(lambda: _page(1024, 1448, 20), id="page-1024px"),
        pytest.param(lambda: _page(1240, 1754, 25), id="a4-150dpi-12pt"),
        pytest.param(lambda: _screenshot(1920, 1080, 14), id="screenshot-1080p"),
        pytest.param(lambda: _page(1240, 1754, 25, two_tone=True), id="a4-two-tone"),
        pytest.param(lambda: _page(1024, 1448, 90, line="OPEN"), id="large-text"),
    ],
)
def test_a_sharp_page_or_screenshot_is_worth_reading(picture):
    """Sharp letters are thin: their ink is a tiny share of a large page."""
    score = Quality._calculate_text_score(picture())
    assert score >= OCR_MIN_TEXT_SCORE


def _gradient(width, height):
    ramp = np.linspace(60, 240, width, dtype=np.float32)[None, :]
    grey = np.broadcast_to(ramp, (height, width)).astype(np.uint8)
    return np.dstack([grey, grey, grey])


def _photo(width, height):
    """Soft patches of colour with sensor noise, like an out-of-focus scene."""
    rng = np.random.default_rng(0)
    coarse = rng.integers(0, 256, (6, 8, 3), dtype=np.uint8)
    scene = Image.fromarray(coarse).resize((width, height), Image.BICUBIC)
    noisy = np.asarray(scene, dtype=np.float32) + rng.normal(0, 6, (height, width, 3))
    return np.clip(noisy, 0, 255).astype(np.uint8)


def _fine_grit(width, height):
    """Dark specks 5 px across on a bright surface, too small to be letters
    on a 12 MP picture: the speck floor grows with the picture."""
    yy, xx = np.mgrid[:24, :24] - 12
    tile = np.where(xx * xx + yy * yy <= 4, 60, 235).astype(np.uint8)
    grey = np.tile(tile, (height // 24 + 1, width // 24 + 1))[:height, :width]
    return np.dstack([grey, grey, grey])


@pytest.mark.parametrize(
    "picture",
    [
        pytest.param(lambda: _gradient(1024, 768), id="gradient"),
        pytest.param(
            lambda: np.random.default_rng(0).integers(
                0, 256, (512, 512, 3), dtype=np.uint8
            ),
            id="noise",
        ),
        pytest.param(lambda: _photo(1024, 768), id="photo"),
        pytest.param(lambda: _fine_grit(4000, 3000), id="fine-grit-12mp"),
        pytest.param(lambda: np.full((1754, 1240, 3), 245, np.uint8), id="blank"),
    ],
)
def test_a_picture_without_text_is_not_worth_reading(picture):
    score = Quality._calculate_text_score(picture())
    assert score < OCR_MIN_TEXT_SCORE


# ── the server: search, the text routes, the task ────────────────────────────


@pytest.fixture(scope="module")
def server():
    with tempfile.TemporaryDirectory() as temp_dir:
        with Server(f"{temp_dir}/server-config.json") as srv:
            # These sweeps hold a picture whose folder is missing (the paths
            # below) out of every finder, by id. Each test's pictures reuse the
            # last test's ids, so a hold from one test hid the next one's.
            srv.vault._work_planner.detach_finders(
                [
                    TaskType.QUALITY,
                    TaskType.IMAGE_EMBEDDING,
                    TaskType.TAGGER,
                    TaskType.DESCRIPTION,
                    TaskType.THUMBNAIL_GENERATION,
                    TaskType.COLOUR_SHARES,
                    TaskType.DRAWN_FACES,
                    TaskType.PIXEL_SHA,
                    TaskType.FACE_EXTRACTION,
                    TaskType.COMFYUI_EXTRACTION,
                    TaskType.ORIENTATION,
                ]
            )
            yield srv


@pytest.fixture(scope="module")
def client(server):
    client = TestClient(server.api)
    response = client.post(
        "/login", json={"username": "testuser", "password": "testpassword"}
    )
    assert response.status_code == 200, response.text
    return client


@pytest.fixture(autouse=True)
def pictures(server, monkeypatch):
    """Four pictures with no file, so no background finder picks them up.

    No embeddings either: search scores come from tags and text alone.
    """
    monkeypatch.setattr(server.vault, "generate_text_embedding", lambda q: None)
    monkeypatch.setattr(server.vault, "generate_clip_text_embedding", lambda q: None)

    def create(session: Session):
        rows = {
            "receipt": Picture(
                ocr_text=RECEIPT,
                ocr_words=json.dumps(_lines(*RECEIPT.splitlines())),
                text_score=0.8,
            ),
            "menu": Picture(
                ocr_text=MENU,
                ocr_words=json.dumps(_lines(*MENU.splitlines())),
                text_score=0.6,
            ),
            "photo": Picture(text_score=0.0),
            "unread": Picture(text_score=OCR_MIN_TEXT_SCORE),
        }
        for pic in rows.values():
            session.add(pic)
        session.commit()
        ids = {name: pic.id for name, pic in rows.items()}
        session.add(Tag(picture_id=ids["photo"], tag="coffee"))
        session.commit()
        return ids

    ids = server.vault.db.run_task(create)
    yield ids

    def remove(session: Session):
        session.exec(delete(Tag).where(Tag.picture_id.in_(ids.values())))
        session.exec(delete(Picture).where(Picture.id.in_(ids.values())))
        session.commit()

    server.vault.db.run_task(remove)


def _search(client, query):
    response = client.get(f"/pictures/search?query={query}&threshold=0.01")
    assert response.status_code == 200, response.text
    return {row["id"]: row for row in response.json()}


def test_search_flags_text_matches_and_counts_them_in_the_score(
    server, client, pictures
):
    rows = _search(client, "coffee")

    assert rows[pictures["receipt"]]["text_match"] is True
    assert rows[pictures["menu"]]["text_match"] is True
    assert rows[pictures["photo"]]["text_match"] is False
    # With no tags or embeddings, the receipt's whole score is the text weight.
    assert rows[pictures["receipt"]]["likeness_score"] == pytest.approx(
        OCR_TEXT_MATCH_WEIGHT
    )


def test_an_excluded_tag_does_not_hide_a_text_match(
    server, client, pictures, monkeypatch
):
    monkeypatch.setenv("PIXLSTASH_SEARCH_V2", "1")
    monkeypatch.setattr(
        server.vault, "query_vectors", lambda q, *, sentence=True: (None, None)
    )
    matched = {pictures["receipt"]: True, pictures["menu"]: True}

    def flags(query):
        return {pid: row["text_match"] for pid, row in _search(client, query).items()}

    assert flags("coffee") == {**matched, pictures["photo"]: False}
    assert flags("coffee -zebra") == flags("coffee")
    assert flags("coffee -coffee") == matched


@pytest.mark.parametrize("query", ["sunset beach", "cart", "notification bell"])
def test_search_does_not_return_text_heavy_pictures_for_unrelated_queries(
    server, client, pictures, query
):
    rows = _search(client, query)
    assert pictures["receipt"] not in rows
    assert pictures["menu"] not in rows
    assert not any(row["text_match"] for row in rows.values())


@pytest.mark.parametrize(
    ("tag", "query"),
    [("x-ray", "x-ray"), ("it's", "it's"), ("🐱", "🐱"), ("x-ray", "(x-ray),")],
)
def test_search_finds_a_tag_typed_as_it_is_written(
    server, client, pictures, tag, query
):
    """Tags are compared whole, so the query words must keep their punctuation.

    Split on punctuation, "x-ray" became "x" and "ray", "it's" became "it"
    and "s", and an emoji became no word at all, so none matched its own tag.
    Punctuation around a word, as in "(x-ray),", is not part of it.
    """

    def add_tag(session: Session):
        session.add(Tag(picture_id=pictures["photo"], tag=tag))
        session.commit()

    server.vault.db.run_task(add_tag)

    response = client.get("/pictures/search", params={"query": query})

    assert response.status_code == 200, response.text
    assert pictures["photo"] in {row["id"] for row in response.json()}


@pytest.mark.parametrize(
    "query",
    [
        "woman,beach",
        "woman;beach",
        "woman/beach",
        "woman, beach",
        "woman\uff0cbeach",  # full-width comma
        "woman\u3001beach",  # ideographic comma
        "woman\uff1bbeach",  # full-width semicolon
        "woman\u060cbeach",  # Arabic comma
    ],
)
def test_search_splits_words_joined_by_a_comma_semicolon_or_slash(
    server, client, pictures, query
):
    """A comma, semicolon or slash between two words separates them.

    Kept as one word, "woman,beach" is too far from both "woman" and "beach"
    for the tag match to find a picture tagged with the two. The same holds
    for the commas and semicolons of other scripts.
    """

    def add_tags(session: Session):
        session.add_all(
            Tag(picture_id=pictures["photo"], tag=tag)
            for tag in ("woman", "beach", "sunset", "sand", "sea", "summer")
        )
        session.commit()

    server.vault.db.run_task(add_tags)

    response = client.get("/pictures/search", params={"query": query})

    assert response.status_code == 200, response.text
    assert pictures["photo"] in {row["id"] for row in response.json()}


@pytest.fixture(scope="module")
def engine():
    """The real CLIP and SBERT models, on the CPU."""
    engine = InferenceEngine.create(force_cpu=True)
    yield engine
    engine.close()


@pytest.fixture
def described(server, pictures, engine, monkeypatch):
    """Five pictures embedded by the real models, searched with real queries.

    A flamingo known only by its look (CLIP), a lion known only by its caption
    (SBERT), a lighthouse known only by its tags, a whale with all three:
    look, caption and tags, and a generated picture of a person whose text
    embedding also holds the name, the prompt, the model and the LoRA, as the
    library builds it. The person is named here; the library takes the name
    from an assigned face.

    The engine is not handed to the vault, whose finders would then start
    work on this module's pictures; only the query encoders are.
    """
    workflow = engine.text_embedding_workflow
    monkeypatch.setattr(
        server.vault, "generate_text_embedding", lambda q: workflow.encode_query(q)[0]
    )
    monkeypatch.setattr(
        server.vault, "generate_clip_text_embedding", workflow.encode_clip_query
    )
    monkeypatch.setattr(server.vault, "query_vectors", workflow.query_vectors)
    good = Path(__file__).parent.parent / "pictures" / "good"
    rows = {
        "flamingo": (good / "Good4.jpg", None, []),
        "lion": (
            None,
            "A male lion lying on dry grass in the savanna, its mane golden in "
            "the evening sun.",
            [],
        ),
        "lighthouse": (
            None,
            None,
            ["lighthouse", "cliff", "fog", "outdoors", "no_humans"],
        ),
        "whale": (
            good / "Good6.jpg",
            "A humpback whale leaping out of the blue ocean with its fins spread.",
            ["whale", "ocean", "water", "splash", "outdoors", "no_humans"],
        ),
        "clementine": (
            good.parent / "Bad1.png",
            "A woman with short brown hair in a black leather jacket leaning "
            "against a wall covered in graffiti.",
            ["1girl", "solo", "brown_hair", "short_hair", "jacket"]
            + ["leather_jacket", "smile", "graffiti", "wall", "realistic"],
        ),
    }
    people = {"clementine": "Clementine"}
    pics = {}
    for name, (path, caption, _) in rows.items():
        pic = Picture(text_score=0.0, description=caption)
        if path:
            image = Image.open(path).convert("RGB")
            (embedding,) = engine.clip_service.encode_image_batch([image])
            pic.image_embedding = embedding.tobytes()
            metadata = ImageUtils.extract_embedded_metadata(path)
            info = extract_comfy_workflow_info(metadata) or {}
            pic.comfyui_positive_prompt = info.get("positive_prompt")
            pic.comfyui_models = json.dumps(info.get("models") or [])
            pic.comfyui_loras = json.dumps(info.get("loras") or [])
        if caption:
            data = pic.text_embedding_data()
            if name in people:
                data["characters"] = [{"name": people[name], "description": None}]
            (embedding,) = engine.text_embedding_workflow.encode(
                [SimpleNamespace(text_embedding_data=lambda data=data: data)]
            )
            pic.text_embedding = embedding.tobytes()
        pics[name] = pic

    def create(session: Session):
        session.add_all(pics.values())
        session.commit()
        ids = {name: pic.id for name, pic in pics.items()}
        for name, (_, _, tags) in rows.items():
            session.add_all(Tag(picture_id=ids[name], tag=tag) for tag in tags)
        session.commit()
        return ids

    ids = server.vault.db.run_task(create)
    yield ids

    def remove(session: Session):
        session.exec(delete(Tag).where(Tag.picture_id.in_(ids.values())))
        session.exec(delete(Picture).where(Picture.id.in_(ids.values())))
        session.commit()

    server.vault.db.run_task(remove)


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("flamingo", {"flamingo"}),
        ("lion", {"lion"}),
        ("lighthouse", {"lighthouse"}),
        # By the name and the prompt; the caption alone scores 0.04.
        ("clementine", {"clementine"}),
        # By its tag: the prompt takes the text cosine from 0.39 to 0.13.
        ("graffiti", {"clementine"}),
        # By one word of the caption that its embedding does not carry.
        ("savanna", {"lion"}),
        ("fins", {"whale"}),
        ("leaning", {"clementine"}),
        ("blorptastic wuzzle", set()),
        ("submarine", set()),
    ],
)
@pytest.mark.usefixtures("both_searches")
def test_search_returns_the_pictures_that_answer_the_query(
    server, client, pictures, described, query, expected
):
    """Searched with no threshold, as MCP searches.

    The flamingo scores less on the combined score than the whale does for
    "blorptastic wuzzle", and the lion less than the whale does for
    "submarine", so no floor on that score keeps both and drops the whale.
    """
    response = client.get("/pictures/search", params={"query": query})
    assert response.status_code == 200, response.text
    names = {id_: name for name, id_ in {**pictures, **described}.items()}
    found = {names[row["id"]] for row in response.json() if row["id"] in names}
    assert found == expected


def test_the_next_search_reads_no_embeddings(server, client, described, monkeypatch):
    monkeypatch.setenv("PIXLSTASH_SEARCH_V2", "1")
    monkeypatch.setenv("PIXLSTASH_SEARCH_V2_CACHE", "vectors")
    first = client.get("/pictures/search", params={"query": "lion"}).json()
    server.vault.vector_cache.renew((384, 512), 256)
    monkeypatch.setattr(Vectors, "from_blobs", None)
    assert client.get("/pictures/search", params={"query": "lion"}).json() == first
    assert described["lion"] in [row["id"] for row in first]


@pytest.mark.parametrize(
    ("query", "found"),
    [
        # The last word of a caption longer than the text embedding reads.
        ("heron", True),
        # Only in the prompt, which the embedding reads after the caption.
        ("breathtaking", True),
        # Only in the negative prompt: what the picture should not show.
        ("blurry", False),
    ],
)
def test_search_finds_a_word_however_long_the_description_is(
    server, client, pictures, query, found
):
    path = Path(__file__).parent.parent / "pictures" / "TaggerTestMulti1.png"
    info = extract_comfy_workflow_info(ImageUtils.extract_embedded_metadata(path))
    assert "breathtaking" in info["positive_prompt"]
    assert "blurry" in info["negative_prompt"]

    def describe(session: Session):
        photo = session.get(Picture, pictures["photo"])
        photo.description = "A cat sleeps on a chair. " * 60 + "Behind it is a heron."
        photo.comfyui_positive_prompt = info["positive_prompt"]
        session.commit()

    server.vault.db.run_task(describe)

    assert set(_search(client, query)) == ({pictures["photo"]} if found else set())


def test_the_match_floors_belong_to_the_search_models():
    """``SEARCH_MATCH_FLOORS`` are cosines of these two models. Another model
    needs its floors measured again, as the search tests above do."""
    assert (CLIP_MODEL_NAME, CLIP_MODEL_WEIGHTS, SBERT_MODEL_NAME) == (
        "ViT-B-32",
        "laion2b_s34b_b79k",
        "all-MiniLM-L6-v2",
    )
    assert SEARCH_MATCH_FLOORS == {"clip": 0.25, "sbert": 0.45, "tags": 0.45}


def test_search_in_the_scrapheap_returns_only_the_heap(server, client, pictures):
    """``only_deleted=true`` (what the Scrapheap view sends) searches the heap."""

    def bin_receipt(session: Session):
        session.get(Picture, pictures["receipt"]).deleted = True
        session.commit()

    server.vault.db.run_task(bin_receipt)

    # "1" is as true as "true" to the declared boolean parameter.
    for flag in ("true", "1"):
        response = client.get(
            "/pictures/search",
            params={"query": "coffee", "threshold": 0.01, "only_deleted": flag},
        )
        assert response.status_code == 200, response.text
        assert [row["id"] for row in response.json()] == [pictures["receipt"]]

    rows = _search(client, "coffee")
    assert pictures["receipt"] not in rows
    assert pictures["menu"] in rows


def test_search_and_metadata_rows_do_not_carry_the_text(server, client, pictures):
    row = _search(client, "coffee")[pictures["receipt"]]
    assert "ocr_text" not in row and "ocr_words" not in row
    meta = client.get(f"/pictures/{pictures['receipt']}/metadata").json()
    assert "ocr_text" not in meta and "ocr_words" not in meta


def test_text_route_states_and_matched_words(server, client, pictures):

    read = client.get(f"/pictures/{pictures['receipt']}/text?query=coffee").json()
    assert read["state"] == "read"
    words = [word for line in read["lines"] for word in line]
    assert [w["text"] for w in words if w["matched"]] == ["C0FFEE"]
    assert words[0] == {
        "text": "BAKERY",
        "box": [0.0, 0.0, 0.05, 0.02],
        "matched": False,
    }

    unmarked = client.get(f"/pictures/{pictures['receipt']}/text").json()
    assert not any(w["matched"] for line in unmarked["lines"] for w in line)

    assert client.get(f"/pictures/{pictures['unread']}/text").json() == {
        "state": "pending",
        "lines": [],
    }
    assert client.get(f"/pictures/{pictures['photo']}/text").json() == {
        "state": "none",
        "lines": [],
    }
    assert client.get("/pictures/999999999/text").status_code == 404


def test_read_again_keeps_the_text_and_queues_an_urgent_read(
    server, client, pictures, monkeypatch
):
    submitted = []
    monkeypatch.setattr(server.vault, "_engine", object(), raising=False)
    monkeypatch.setattr(
        server.vault, "submit_task", lambda task: submitted.append(task) or "t1"
    )
    _set_files(server, {pictures["receipt"]: "/home/me/receipt.png"})

    response = client.post(f"/pictures/{pictures['receipt']}/text/read")

    assert response.status_code == 200, response.text
    assert response.json() == {"state": "pending", "lines": []}
    assert [task.params["picture_ids"] for task in submitted] == [[pictures["receipt"]]]
    assert submitted[0].priority == TaskPriority.URGENT
    # Kept until the new read succeeds, so a failed read loses nothing.
    assert client.get(f"/pictures/{pictures['receipt']}/text").json()["state"] == "read"
    # No file, or no such picture: nothing to read.
    assert client.post(f"/pictures/{pictures['menu']}/text/read").status_code == 404


def test_task_stores_text_and_marks_unreadable_pictures_read(
    server, client, pictures, tmp_path
):
    lines = _lines("OPEN 8-18")
    # In a folder that is there: one on an unplugged drive is held.
    (tmp_path / "shop.png").write_bytes(b"a picture")

    class FakeEngine:
        def read_text(self, paths):
            return {path: lines for path in paths}

    def load(session: Session):
        pics = session.exec(
            select(Picture).where(
                Picture.id.in_([pictures["photo"], pictures["unread"]])
            )
        ).all()
        for pic in pics:
            pic.file_path = str(
                tmp_path / ("shop.png" if pic.id == pictures["photo"] else "clip.mp4")
            )
            session.add(pic)
        session.commit()
        return session.exec(
            select(Picture).where(
                Picture.id.in_([pictures["photo"], pictures["unread"]])
            )
        ).all()

    pics = server.vault.db.run_task(load)
    result = OcrTask(server.vault.db, FakeEngine(), list(pics))._run_task()

    assert result["changed_count"] == 2

    def fetch(session: Session):
        return {
            pic.id: (pic.ocr_text, pic.ocr_words)
            for pic in session.exec(
                select(Picture).where(
                    Picture.id.in_([pictures["photo"], pictures["unread"]])
                )
            ).all()
        }

    stored = server.vault.db.run_immediate_read_task(fetch)
    assert stored[pictures["photo"]] == ("OPEN 8-18", json.dumps(lines))
    assert stored[pictures["unread"]] == ("", None)


def test_a_picture_the_reader_skipped_in_a_good_batch_is_stored_empty(
    server, pictures, tmp_path
):
    lines = _lines("OPEN 8-18")
    shop = str(tmp_path / "shop.png")
    Path(shop).write_bytes(b"a picture")
    # In a folder that is there: one on an unplugged drive is held instead.
    bad = tmp_path / "bad.png"
    bad.write_bytes(b"not a picture")

    class PartialEngine:
        def read_text(self, paths):
            return {shop: lines}

    pics = _set_files(server, {pictures["photo"]: shop, pictures["unread"]: str(bad)})
    OcrTask(server.vault.db, PartialEngine(), list(pics))._run_task()

    def fetch(session: Session):
        return {
            pid: session.get(Picture, pid).ocr_text
            for pid in (pictures["photo"], pictures["unread"])
        }

    assert server.vault.db.run_immediate_read_task(fetch) == {
        pictures["photo"]: "OPEN 8-18",
        pictures["unread"]: "",
    }


def _set_files(server, ids_to_paths):
    def update(session: Session):
        for pid, path in ids_to_paths.items():
            pic = session.get(Picture, pid)
            pic.file_path = path
            session.add(pic)
        session.commit()
        return session.exec(select(Picture).where(Picture.id.in_(ids_to_paths))).all()

    return server.vault.db.run_task(update)


def test_words_are_marked_only_when_every_query_word_matched(client, pictures):
    partial = client.get(
        f"/pictures/{pictures['receipt']}/text?query=flat espresso"
    ).json()
    assert partial["state"] == "read"
    assert not any(w["matched"] for line in partial["lines"] for w in line)
    full = client.get(f"/pictures/{pictures['receipt']}/text?query=flat white").json()
    assert [w["text"] for line in full["lines"] for w in line if w["matched"]] == [
        "Flat",
        "white",
    ]


@pytest.mark.parametrize(
    "stored",
    [
        "not json",
        "[1]",
        '[[{"box": [0, 0, 1, 1]}]]',
        '[[{"text": "SALE", "box": [0, 0, 1]}]]',
    ],
)
def test_malformed_word_boxes_read_as_no_text(server, client, pictures, stored):
    def corrupt(session: Session):
        pic = session.get(Picture, pictures["menu"])
        pic.ocr_words = stored
        session.add(pic)
        session.commit()

    server.vault.db.run_task(corrupt)
    response = client.get(f"/pictures/{pictures['menu']}/text")
    assert response.status_code == 200
    assert response.json() == {"state": "none", "lines": []}


def test_a_deleted_picture_is_never_pending(server, client, pictures):
    def delete_unread(session: Session):
        pic = session.get(Picture, pictures["unread"])
        pic.deleted = True
        session.add(pic)
        session.commit()

    assert (
        client.get(f"/pictures/{pictures['unread']}/text").json()["state"] == "pending"
    )
    server.vault.db.run_task(delete_unread)
    assert client.get(f"/pictures/{pictures['unread']}/text").json()["state"] == "none"


def test_finder_selects_only_unread_pictures_that_look_like_text(server, pictures):
    _set_files(
        server,
        {
            pictures["unread"]: "/home/me/unread.png",
            pictures["photo"]: "/home/me/photo.png",
            pictures["receipt"]: "/home/me/receipt.png",
        },
    )
    found = server.vault.db.run_immediate_read_task(OcrTask.find_unread_pictures, 50)
    # photo scores 0, receipt is already read, menu has no file.
    assert {pic.id for pic in found} & set(pictures.values()) == {pictures["unread"]}


def test_a_batch_the_reader_returns_nothing_for_stays_unread(
    server, pictures, tmp_path
):
    class BrokenEngine:
        def read_text(self, paths):
            return {}

    # In a folder that is there: one on an unplugged drive is held, not read.
    unread = tmp_path / "unread.png"
    unread.write_bytes(b"a picture")
    pics = _set_files(server, {pictures["unread"]: str(unread)})
    with pytest.raises(RuntimeError):
        OcrTask(server.vault.db, BrokenEngine(), list(pics))._run_task()

    def fetch(session: Session):
        return session.get(Picture, pictures["unread"]).ocr_text

    assert server.vault.db.run_immediate_read_task(fetch) is None


def test_a_batch_of_only_deleted_files_is_stored_empty(server, pictures, tmp_path):
    class Engine:
        def read_text(self, paths):
            # The reader leaves out every file it cannot open.
            return {path: [] for path in paths if Path(path).exists()}

    # The folder is there and lists a file, so the picture's file was deleted.
    (tmp_path / "kept.png").write_bytes(b"a picture")
    pics = _set_files(server, {pictures["unread"]: str(tmp_path / "gone.png")})
    OcrTask(server.vault.db, Engine(), list(pics)).run()

    def fetch(session: Session):
        return session.get(Picture, pictures["unread"]).ocr_text

    assert server.vault.db.run_immediate_read_task(fetch) == ""


def _token(client, scope, picture_id):
    response = client.post(
        "/users/me/token",
        json={
            "description": "test-ocr",
            "scope": scope,
            "resource_type": "picture",
            "resource_id": picture_id,
        },
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['token']}"}


def test_text_routes_follow_the_token_scope(server, client, pictures):
    anon = TestClient(server.api)
    read = _token(client, "READ", pictures["receipt"])

    # In scope: served. Out of scope: refused.
    assert (
        anon.get(f"/pictures/{pictures['receipt']}/text", headers=read).status_code
        == 200
    )
    assert (
        anon.get(f"/pictures/{pictures['menu']}/text", headers=read).status_code == 403
    )
    # A READ token cannot start a read, even on its own picture.
    assert (
        anon.post(
            f"/pictures/{pictures['receipt']}/text/read", headers=read
        ).status_code
        == 403
    )


def test_a_failed_batch_is_deferred_but_a_cancelled_one_is_not(server, pictures):

    _set_files(server, {pictures["unread"]: "/home/me/unread.png"})
    finder = MissingOcrFinder(server.vault.db, engine_getter=object)
    task = SimpleNamespace(params={"picture_ids": [pictures["unread"]]})

    def candidate_ids():
        found = server.vault.db.run_immediate_read_task(finder._fetch_candidates, 50)
        return {pic.id for pic in found}

    finder.on_task_complete(task, TaskCancelledError("stopped"))
    assert pictures["unread"] in candidate_ids()
    finder.on_task_complete(task, RuntimeError("reader returned nothing"))
    assert pictures["unread"] not in candidate_ids()


def test_a_failed_batch_is_deferred_before_its_claims_are_released(server, pictures):
    # The planner can run find_task the instant a claim is let go, on another
    # thread, so an id released before its deferral is handed straight back.
    _set_files(server, {pictures["unread"]: "/home/me/unread.png"})
    finder = MissingOcrFinder(server.vault.db, engine_getter=object)
    task = SimpleNamespace(params={"picture_ids": [pictures["unread"]]})
    eligible_at_release = []

    def candidate_ids():
        found = server.vault.db.run_immediate_read_task(finder._fetch_candidates, 50)
        return {pic.id for pic in found}

    class Claims(set):
        def discard(self, picture_id):
            super().discard(picture_id)
            eligible_at_release.append(picture_id in candidate_ids())

    assert pictures["unread"] in candidate_ids()
    finder._claimed_picture_ids = Claims({pictures["unread"]})
    finder.on_task_complete(task, RuntimeError("reader returned nothing"))

    assert eligible_at_release == [False]


def test_text_match_flags_are_looked_up_only_for_the_ids_given(server, pictures):
    def lookup(session: Session, ids):
        return Picture.ids_matching_text(session, "coffee", ids)

    run = server.vault.db.run_immediate_read_task
    assert run(lookup, [pictures["receipt"], pictures["photo"]]) == {
        pictures["receipt"]
    }
    assert run(lookup, [pictures["photo"]]) == set()


def test_the_finder_probe_reads_the_partial_index(server):
    def plan(session: Session):
        statement = OcrTask._unread_query(select(Picture.id)).order_by(
            Picture.text_score.desc()
        )
        compiled = statement.compile(
            session.get_bind(), compile_kwargs={"literal_binds": True}
        )
        return session.exec(text(f"EXPLAIN QUERY PLAN {compiled}")).all()

    details = " ".join(
        str(row[-1]) for row in server.vault.db.run_immediate_read_task(plan)
    )
    assert "ix_picture_ocr_unread" in details, details
    assert "TEMP B-TREE" not in details, details


def test_reading_waits_for_scoring_only_and_runs_with_captioning_off(server, pictures):
    """Reading is neither queued behind captioning nor switched off with it.

    Both together stalled the sweep for good: the planner holds a finder until
    every finder it depends on reports no work left, so `DESCRIPTION` blocked
    reading while any picture was uncaptioned, and switching captioning off to
    clear that closed the guard instead.
    """

    assert (
        TaskType.DESCRIPTION
        not in MissingOcrFinder(
            server.vault.db, engine_getter=lambda: None
        ).depends_on()
    )

    _set_files(server, {pictures["unread"]: "/home/me/unread.png"})
    captioning_off = SimpleNamespace(tagger_settings={"active_description_plugin": ""})
    finder = MissingOcrFinder(server.vault.db, engine_getter=lambda: captioning_off)

    task = finder.find_task()
    assert task is not None
    assert task.params["picture_ids"] == [pictures["unread"]]

    # No engine is the one thing that does stop it: the task needs one to read.
    assert (
        MissingOcrFinder(server.vault.db, engine_getter=lambda: None).find_task()
        is None
    )


def test_the_bar_only_has_to_clear_zero():
    """Measured over a library of 12k pictures, not chosen by taste.

    98.1% of them score exactly 0.0: the scorer's hard gates, not this
    constant, are what select a picture for reading. Dense phone screenshots
    scored 0.16-0.36 (a screenful of chat text: 0.23), so at 0.25 two of 81
    screen-sized pictures qualified and a random sample of 1200 produced none.
    A bar just above zero admits about 1.9% of a library.
    """
    assert 0 < OCR_MIN_TEXT_SCORE <= 0.05
