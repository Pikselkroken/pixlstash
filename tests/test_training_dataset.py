"""Tests for the ai-toolkit training dataset builder (ExportUtils.build_training_dataset).

These mirror the export-API test fixtures (real server + real uploads) but call
the dataset builder directly, since it is a trusted server-side helper with no
HTTP route of its own.
"""

import gc
import glob
import hashlib
import json
import os
import shutil
import tempfile

from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlmodel import select

from pixlstash.db_models import Face, Picture, Tag, make_description_sentinel
from pixlstash.server import Server
from pixlstash.utils.service.export_utils import ExportUtils
from tests.utils import quiesce_background_work, upload_pictures_and_wait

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


def _upload(client, filename):
    img_path = os.path.join(PICTURES_DIR, filename)
    with open(img_path, "rb") as f:
        result = upload_pictures_and_wait(
            client, [("file", (filename, f, "image/png"))]
        )
    assert result["status"] == "completed", result
    return result["results"][0]["picture_id"]


def _create_set(client, name):
    resp = client.post("/picture_sets", json={"name": name})
    assert resp.status_code == 200, resp.text
    return resp.json()["picture_set"]["id"]


def _add_to_set(client, set_id, pic_id):
    resp = client.post(f"/picture_sets/{set_id}/members/{pic_id}")
    assert resp.status_code == 200, resp.text


def _write_bytes(path, data):
    with open(path, "wb") as fh:
        fh.write(data)


def _assert_pairs(dest_dir, expected_count, trigger_word=None):
    """Assert one .txt per image, contiguous image_NNNNN naming, trigger leading."""
    files = sorted(os.listdir(dest_dir))
    images = [f for f in files if not f.endswith(".txt")]
    captions = [f for f in files if f.endswith(".txt")]

    assert len(images) == expected_count, (
        f"Expected {expected_count} images, got {images}"
    )
    assert len(captions) == expected_count, (
        f"Expected {expected_count} captions, got {captions}"
    )

    for img in images:
        stem = os.path.splitext(img)[0]
        assert f"{stem}.txt" in captions, f"Missing sidecar for {img}"
        # Naming is image_00001, image_00002, ... (the folder export writer)
        assert stem.startswith("image_"), f"Unexpected stem {stem}"

    if trigger_word is not None:
        for cap in captions:
            with open(os.path.join(dest_dir, cap), encoding="utf-8") as fh:
                text = fh.read().strip()
            assert text.split(",")[0].strip() == trigger_word, (
                f"Caption {cap!r} did not lead with trigger word: {text!r}"
            )


@pytest.fixture(scope="module")
def env():
    """One server for the module: sets and characters are per test, so they never clash."""
    temp_dir, client, server = _setup()
    yield client, server
    server.close()
    temp_dir.cleanup()
    gc.collect()


def test_build_training_dataset_from_set(env):
    client, server = env
    set_id = _create_set(client, "TrainSet")
    pic_ids = [
        _upload(client, "Bad1.png"),
        _upload(client, "Bad2.png"),
    ]
    for pid in pic_ids:
        _add_to_set(client, set_id, pid)

    with tempfile.TemporaryDirectory() as dest_dir:
        manifest = ExportUtils.build_training_dataset(
            server,
            dest_dir=dest_dir,
            set_id=set_id,
            trigger_word="mychar",
        )

        assert manifest["image_count"] == 2
        assert manifest["caption_mode"] == "tags"
        assert manifest["trigger_word"] == "mychar"
        assert manifest["dest_dir"] == dest_dir
        assert set(manifest["picture_ids"]) == set(pic_ids)

        _assert_pairs(dest_dir, expected_count=2, trigger_word="mychar")

        # The snapshot items (#2123) are the files written, read back: each
        # picture's own file, the sha256 of its bytes and its caption.
        items = manifest["items"]
        assert [item["picture_id"] for item in items] == manifest["picture_ids"]
        for item in items:
            path = os.path.join(dest_dir, item["file_name"])
            with open(path, "rb") as fh:
                assert item["sha256"] == hashlib.sha256(fh.read()).hexdigest()
            stem = os.path.splitext(item["file_name"])[0]
            with open(os.path.join(dest_dir, f"{stem}.txt"), encoding="utf-8") as fh:
                assert item["caption"] == fh.read().rstrip("\n")
            assert item["caption"].startswith("mychar")


def test_build_training_dataset_from_character(env):
    client, server = env
    resp = client.post("/characters", json={"name": "Alice"})
    assert resp.status_code == 200, resp.text
    char_id = int(resp.json()["character"]["id"])

    pic_id = _upload(client, "Reference1.png")
    other_id = _upload(client, "Reference2.png")  # NOT assigned to the character

    # Assign a face on pic_id to the character.
    server.vault.db.run_task(
        lambda session: (
            session.add(
                Face(
                    picture_id=pic_id,
                    # Background face extraction may already hold index 0.
                    face_index=99,
                    bbox=[1, 2, 3, 4],
                    character_id=char_id,
                )
            ),
            session.commit(),
        )
    )

    with tempfile.TemporaryDirectory() as dest_dir:
        manifest = ExportUtils.build_training_dataset(
            server,
            dest_dir=dest_dir,
            character_id=char_id,
            trigger_word="alicelora",
        )

        assert manifest["image_count"] == 1
        assert manifest["picture_ids"] == [pic_id]
        assert other_id not in manifest["picture_ids"]

        _assert_pairs(dest_dir, expected_count=1, trigger_word="alicelora")


def test_build_training_dataset_skips_videos(env):
    client, server = env
    set_id = _create_set(client, "VideoSet")

    # One real image in the set.
    img_id = _upload(client, "Bad1.png")
    _add_to_set(client, set_id, img_id)

    # One on-disk video file + a Picture row pointing at it, added to the set.
    image_root = server.vault.image_root
    video_rel = "fake_clip.mp4"
    video_abs = os.path.join(image_root, video_rel)
    with open(video_abs, "wb") as fh:
        fh.write(b"\x00\x00\x00\x18ftypmp42")  # minimal bytes; ext drives skip

    def _insert_video(session):
        pic = Picture(
            file_path=video_rel,
            imported_at=datetime.now(timezone.utc),
        )
        session.add(pic)
        session.commit()
        session.refresh(pic)
        return pic.id

    video_pic_id = server.vault.db.run_task(_insert_video)
    _add_to_set(client, set_id, video_pic_id)

    with tempfile.TemporaryDirectory() as dest_dir:
        manifest = ExportUtils.build_training_dataset(
            server,
            dest_dir=dest_dir,
            set_id=set_id,
            trigger_word="mychar",
        )

        # Video is skipped: only the single image is written, and the count
        # a job is resolved against at enqueue skips it the same way.
        assert manifest["image_count"] == 1
        assert ExportUtils.count_training_pictures(server, set_id=set_id) == 1
        assert manifest["picture_ids"] == [img_id]
        assert video_pic_id not in manifest["picture_ids"]

        _assert_pairs(dest_dir, expected_count=1, trigger_word="mychar")
        # No .mp4 leaked into the dataset.
        assert not glob.glob(os.path.join(dest_dir, "*.mp4"))

    # A recipe that trains on clips gets the clip as it is, captioned like a
    # still, and the count it resolves against includes it.
    with tempfile.TemporaryDirectory() as dest_dir:
        manifest = ExportUtils.build_training_dataset(
            server,
            dest_dir=dest_dir,
            set_id=set_id,
            trigger_word="mychar",
            clips=True,
        )
        assert manifest["picture_ids"] == [img_id, video_pic_id]
        assert (
            ExportUtils.count_training_pictures(server, set_id=set_id, clips=True) == 2
        )
        [clip] = glob.glob(os.path.join(dest_dir, "*.mp4"))
        with open(clip, "rb") as fh:
            assert fh.read() == b"\x00\x00\x00\x18ftypmp42"
        with open(os.path.splitext(clip)[0] + ".txt", encoding="utf-8") as fh:
            assert fh.read().startswith("mychar")
        assert [i["picture_id"] for i in manifest["items"]] == [img_id, video_pic_id]

    # The Train dialog's facts count the stills and say how many clips a
    # clip recipe would add.
    facts = ExportUtils.training_facts(server, set_id=set_id)
    assert (facts["count"], facts["clips"]) == (1, 1)
    assert ExportUtils.training_counts(server, set_id=set_id) == (1, 1)


def test_build_training_dataset_converts_what_ai_toolkit_would_skip(env):
    """#2290: ai-toolkit lists only jpg/jpeg/png/webp and trains alpha as black.

    Every other still is written as an RGB PNG, alpha is flattened onto grey,
    a picture the trainer already reads is copied byte for byte, and one that
    cannot be decoded is left out of the files, the count and the snapshot.
    """
    client, server = env
    set_id = _create_set(client, "FormatSet")
    image_root = server.vault.image_root
    red = (200, 10, 10)
    transparent = Image.new("RGBA", (8, 8), (0, 0, 0, 0))
    transparent.paste((*red, 255), (0, 0, 4, 8))
    sources = {
        "photo.jpg": lambda path: Image.new("RGB", (8, 8), red).save(path),
        "photo.heic": lambda path: Image.new("RGB", (8, 8), red).save(path),
        "photo.avif": lambda path: Image.new("RGB", (8, 8), red).save(path),
        "photo.bmp": lambda path: Image.new("RGB", (8, 8), red).save(path),
        "photo.tiff": lambda path: Image.new("RGB", (8, 8), red).save(path),
        "cutout.png": lambda path: transparent.save(path),
        "cutout.gif": lambda path: transparent.save(path),
        "grey16.tiff": lambda path: Image.new("I;16", (8, 8), 40000).save(path),
        "grey16.png": lambda path: Image.new("I;16", (8, 8), 40000).save(path),
        "broken.bmp": lambda path: _write_bytes(path, b"not a bitmap"),
    }
    ids = {}
    for name, write in sources.items():
        write(os.path.join(image_root, name))

        def insert(session, name=name):
            pic = Picture(file_path=name, imported_at=datetime.now(timezone.utc))
            session.add(pic)
            session.commit()
            session.refresh(pic)
            return pic.id

        ids[name] = server.vault.db.run_task(insert)
        _add_to_set(client, set_id, ids[name])

    with tempfile.TemporaryDirectory() as dest_dir:
        manifest = ExportUtils.build_training_dataset(
            server, dest_dir=dest_dir, set_id=set_id, trigger_word="fmt"
        )
        by_id = {item["picture_id"]: item["file_name"] for item in manifest["items"]}
        written = {name: by_id.get(pic_id) for name, pic_id in ids.items()}

        assert written.pop("broken.bmp") is None
        assert ids["broken.bmp"] not in manifest["picture_ids"]
        assert manifest["image_count"] == len(written) == len(manifest["items"])
        assert sorted(manifest["picture_ids"]) == sorted(ids[name] for name in written)
        _assert_pairs(dest_dir, expected_count=len(written), trigger_word="fmt")

        assert written["photo.jpg"].endswith(".jpg")
        with open(os.path.join(image_root, "photo.jpg"), "rb") as fh:
            original = fh.read()
        with open(os.path.join(dest_dir, written["photo.jpg"]), "rb") as fh:
            assert fh.read() == original
        for name in ("photo.heic", "photo.avif", "photo.bmp", "photo.tiff"):
            assert written[name].endswith(".png"), written[name]
            with Image.open(os.path.join(dest_dir, written[name])) as img:
                assert img.mode == "RGB"
                r, g, b = img.getpixel((4, 4))
                assert abs(r - red[0]) < 16 and g < 40 and b < 40, (name, r, g, b)
        for name in ("grey16.tiff", "grey16.png"):
            with Image.open(os.path.join(dest_dir, written[name])) as img:
                # Scaled to 8-bit, not clipped to white by convert("RGB").
                assert img.getpixel((4, 4)) == (156, 156, 156), name
        for name in ("cutout.png", "cutout.gif"):
            assert written[name].endswith(".png"), written[name]
            with Image.open(os.path.join(dest_dir, written[name])) as img:
                assert img.mode == "RGB"
                assert img.getpixel((1, 4)) == red
                assert img.getpixel((6, 4)) == (128, 128, 128)


def test_build_training_dataset_no_trigger_word(env):
    client, server = env
    set_id = _create_set(client, "NoTriggerSet")
    pic_id = _upload(client, "Bad1.png")
    _add_to_set(client, set_id, pic_id)

    with tempfile.TemporaryDirectory() as dest_dir:
        manifest = ExportUtils.build_training_dataset(
            server,
            dest_dir=dest_dir,
            set_id=set_id,
        )

        assert manifest["image_count"] == 1
        assert manifest["trigger_word"] is None
        # One pair, and no trigger assertion (no leading token required).
        _assert_pairs(dest_dir, expected_count=1)


def test_training_captions_reads_each_pictures_caption_and_tags(env):
    """The sample-prompt generator reads what the dataset holds: one caption
    and one tag list per picture, in id order, "" for a picture with none.

    Last in the module: it takes the finders out so the captioner and the
    tagger cannot rewrite the rows it places.
    """
    client, server = env
    set_id = _create_set(client, "CaptionSet")
    pic_ids = sorted([_upload(client, "Bad1.png"), _upload(client, "Bad2.png")])
    for pid in pic_ids:
        _add_to_set(client, set_id, pid)
    quiesce_background_work(server)

    def place(session):
        first, second = (session.get(Picture, pid) for pid in pic_ids)
        first.description = "An elderly man reading in a garden."
        second.description = None
        for tag in session.exec(select(Tag).where(Tag.picture_id.in_(pic_ids))):
            session.delete(tag)
        session.add(Tag(picture_id=second.id, tag="old man"))
        session.add(Tag(picture_id=second.id, tag="beard"))
        session.commit()

    server.vault.db.run_task(place)

    captions, tags = ExportUtils.training_captions(server, set_id=set_id)
    assert captions == ["An elderly man reading in a garden.", ""]
    assert tags[0] == []
    assert sorted(tags[1]) == ["beard", "old man"]


def test_a_description_still_pending_is_no_caption(env):
    """While a picture waits to be described its description column holds
    PixlStash's marker, not text: a description-captioned dataset falls back
    to its tags, the sample prompts read no caption, and the Train dialog
    counts it undescribed."""
    client, server = env
    quiesce_background_work(server)
    set_id = _create_set(client, "PendingDescriptionSet")

    def place(session):
        rel = "pending_description.png"
        shutil.copy(
            os.path.join(PICTURES_DIR, "Bad1.png"),
            os.path.join(server.vault.image_root, rel),
        )
        pic = Picture(
            file_path=rel,
            imported_at=datetime.now(timezone.utc),
            description=make_description_sentinel("test-describer"),
        )
        session.add(pic)
        session.commit()
        session.refresh(pic)
        session.add(Tag(picture_id=pic.id, tag="beard"))
        session.commit()
        return pic.id

    _add_to_set(client, set_id, server.vault.db.run_task(place))

    captions = ExportUtils.training_captions(server, set_id=set_id)[0]
    undescribed = ExportUtils.training_facts(server, set_id=set_id)["undescribed"]
    with tempfile.TemporaryDirectory() as dest_dir:
        ExportUtils.build_training_dataset(
            server, dest_dir=dest_dir, set_id=set_id, caption_mode="description"
        )
        with open(os.path.join(dest_dir, "image_00001.txt"), encoding="utf-8") as fh:
            written = fh.read().strip()

    assert captions == [""]
    assert undescribed == 1
    assert written == "beard"


def test_training_facts_count_untagged_near_copies_and_other_people(env):
    """The Train dialog's checks: a picture with no tags trains on the trigger
    word alone, two pictures with the same perceptual hash are near copies,
    and a face named as somebody else is another person in the dataset.

    It takes the finders out itself, so nothing rewrites the rows it places,
    and it places its pictures as rows rather than uploading them, so it works
    whichever test ran before it on this module's server.
    """
    client, server = env
    quiesce_background_work(server)
    set_id = _create_set(client, "FactsSet")

    def insert(session):
        made = []
        for n, source in enumerate(("Bad1.png", "Bad2.png", "Reference1.png")):
            rel = f"facts_{n}.png"
            shutil.copy(
                os.path.join(PICTURES_DIR, source),
                os.path.join(server.vault.image_root, rel),
            )
            pic = Picture(file_path=rel, imported_at=datetime.now(timezone.utc))
            session.add(pic)
            session.commit()
            session.refresh(pic)
            made.append(pic.id)
        return made

    *pic_ids, third = server.vault.db.run_task(insert)
    for pid in [*pic_ids, third]:
        _add_to_set(client, set_id, pid)
    ids = []
    for name in ("FactsGrandad", "FactsNan"):
        resp = client.post("/characters", json={"name": name})
        assert resp.status_code == 200, resp.text
        ids.append(int(resp.json()["character"]["id"]))
    grandad, nan = ids

    def place(session):
        for tag in session.exec(
            select(Tag).where(Tag.picture_id.in_([*pic_ids, third]))
        ):
            session.delete(tag)
        session.add(Tag(picture_id=pic_ids[1], tag="beard"))
        session.add(Tag(picture_id=third, tag="garden"))
        for pid in pic_ids:
            session.get(Picture, pid).perceptual_hash = "00ff00ff00ff00ff"
        session.get(Picture, third).perceptual_hash = "ff00ff00ff00ff00"
        # Captioned by description: one has it, one falls back to its tag,
        # one has neither and trains on the trigger word alone.
        session.get(Picture, pic_ids[0]).description = None
        session.get(Picture, pic_ids[1]).description = None
        session.get(Picture, third).description = "an old man in a garden"
        for face in session.exec(select(Face).where(Face.picture_id == third)):
            face.character_id = None
        session.add(
            Face(picture_id=third, face_index=98, bbox=[1, 2, 3, 4], character_id=nan)
        )
        session.commit()

    server.vault.db.run_task(place)

    facts = ExportUtils.training_facts(server, set_id=set_id, character_id=grandad)
    assert facts == {
        "count": 3,
        "clips": 0,
        "untagged": 1,
        "undescribed": 2,
        "uncaptioned": 1,
        "near_duplicates": 2,
        "other_people": 1,
    }
    # Without a character nobody is "somebody else".
    assert ExportUtils.training_facts(server, set_id=set_id)["other_people"] == 0


def test_a_stack_trains_its_cover():
    from types import SimpleNamespace as P

    early, late = "2026-01-01", "2026-06-01"
    pics = [
        P(id=1, stack_id=7, stack_position=1, created_at=late),
        P(id=2, stack_id=7, stack_position=0, created_at=early),
        P(id=3, stack_id=8, stack_position=None, created_at=early),
        P(id=4, stack_id=8, stack_position=None, created_at=late),
        P(id=5, stack_id=None, stack_position=None, created_at=early),
    ]
    kept = {p.id for p in ExportUtils._deduplicate_stacks(pics)}
    # The cover, not the newest; with no positions, the newest.
    assert kept == {2, 4, 5}
