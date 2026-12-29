"""Fast unit tests for the Detection model and the COCO-subset export sidecar.

No inference engine or server is needed here - these exercise the bbox-as-JSON
round-trip, the FK cascade from Picture, which pictures a detection run
replaces, what Segment and text reading ask of the GPU and where they run when
it is full, and the export sidecar writer.
"""

import io
import json
import os
import time
import zipfile
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from PIL import Image, ImageOps
from sqlalchemy import event
from sqlmodel import Session, SQLModel, create_engine

from pixlstash.db_models import Detection, Picture
from pixlstash.task_runner import TaskRunner
from pixlstash.tasks.description_task import DescriptionTask
from pixlstash.tasks.detection_task import DetectionTask
from pixlstash.tasks.ocr_task import OcrTask
from pixlstash.tasks.orientation_task import OrientationTask
from pixlstash.utils.service.export_utils import ExportUtils
from tests.arbiter_fakes import make


def _make_engine(url="sqlite://"):
    """SQLite engine with FK enforcement on (as in production), in memory by default."""
    engine = create_engine(url)

    @event.listens_for(engine, "connect")
    def _fk_on(dbapi_con, _record):  # noqa: ANN001
        dbapi_con.execute("PRAGMA foreign_keys=ON")

    SQLModel.metadata.create_all(engine)
    return engine


def test_detection_table_columns():
    engine = _make_engine()
    cols = {c["name"] for c in sa.inspect(engine).get_columns("detection")}
    assert cols == {
        "id",
        "library_id",
        "picture_id",
        "frame_index",
        "detection_index",
        "label",
        "bbox",
        "score",
        "source",
        "attributes",
    }


def test_detection_bbox_round_trips():
    engine = _make_engine()
    with Session(engine) as session:
        pic = Picture(file_path="x.jpg", format="jpg", width=100, height=80)
        session.add(pic)
        session.commit()
        session.refresh(pic)

        det = Detection(
            picture_id=pic.id,
            detection_index=0,
            label="dog",
            bbox=[1, 2, 30, 40],
            score=None,
            source="florence2:od",
        )
        session.add(det)
        session.commit()

        got = Detection.find(session, picture_id=pic.id)[0]
        assert got.bbox == [1, 2, 30, 40]
        assert got.label == "dog"
        assert got.score is None
        assert got.source == "florence2:od"
        # Stored as JSON text under the "bbox" column.
        assert json.loads(got.bbox_) == [1, 2, 30, 40]


def test_detection_bbox_none_when_unset():
    engine = _make_engine()
    with Session(engine) as session:
        pic = Picture(file_path="x.jpg", format="jpg")
        session.add(pic)
        session.commit()
        session.refresh(pic)
        det = Detection(picture_id=pic.id, label="thing")
        session.add(det)
        session.commit()
        assert Detection.find(session, picture_id=pic.id)[0].bbox is None


def test_detection_cascade_deletes_with_picture():
    engine = _make_engine()
    with Session(engine) as session:
        pic = Picture(file_path="x.jpg", format="jpg")
        session.add(pic)
        session.commit()
        session.refresh(pic)
        pic_id = pic.id
        session.add(Detection(picture_id=pic_id, label="dog", bbox=[1, 2, 3, 4]))
        session.commit()

        session.delete(session.get(Picture, pic_id))
        session.commit()
        assert Detection.find(session, picture_id=pic_id) == []


def _runner(engine):
    """``VaultDatabase.run_task`` over *engine*, run in the calling thread."""

    def run_task(func, *args, priority=None):
        with Session(engine) as session:
            return func(session, *args)

    return run_task


def test_a_detection_run_replaces_only_the_boxes_of_pictures_it_answered_for():
    """A picture the detector answered with no boxes is cleared; a file it
    could not read, a chunk that failed and the pictures left after Stop
    keep the boxes an earlier run stored."""
    engine = _make_engine()
    names = ("answered", "unreadable", "failed", "after_stop")
    with Session(engine) as session:
        pics = [Picture(file_path=f"{name}.jpg", format="jpg") for name in names]
        session.add_all(pics)
        session.commit()
        ids = [pic.id for pic in pics]
        for pic_id in ids:
            session.add(Detection(picture_id=pic_id, label="dog", bbox=[1, 2, 3, 4]))
        session.commit()

    def detect_objects(paths, prompt=None):
        name = os.path.splitext(os.path.basename(paths[0]))[0]
        if name == "answered":
            return {paths[0]: []}
        if name == "unreadable":
            return {}
        task.on_cancel()
        raise RuntimeError("chunk failed")

    inference = SimpleNamespace(
        detect_objects=detect_objects,
        florence_service=SimpleNamespace(description_batch_size=lambda: 1),
    )
    task = DetectionTask(
        SimpleNamespace(image_root="/images", run_task=_runner(engine)),
        inference,
        [
            SimpleNamespace(id=i, file_path=f"{n}.jpg", orientation=1)
            for i, n in zip(ids, names)
        ],
    )

    assert task.run()["picture_ids"] == [ids[0]]
    with Session(engine) as session:
        kept = [i for i in ids if Detection.find(session, picture_id=i)]
    assert kept == ids[1:]


@pytest.mark.parametrize("task_class", [DetectionTask, OcrTask])
def test_a_picture_is_charged_for_each_beam(task_class):
    """Each of the three beams keeps an answer of its own on the card."""
    workflow = SimpleNamespace(
        estimate_vram_mb=lambda count, plugin_name, num_beams, reading=False: (
            count * num_beams
        )
    )
    task = task_class(
        None,
        SimpleNamespace(description_workflow=workflow),
        [SimpleNamespace(id=1), SimpleNamespace(id=2)],
    )
    assert task.estimated_vram_mb() == 6


@pytest.mark.parametrize("task_class", [DetectionTask, OcrTask])
def test_a_batch_over_the_vram_limit_runs_on_the_cpu(
    monkeypatch, tmp_path, caplog, task_class
):
    """Segment and text reading waited for ever when one picture needed more
    than the limit: Florence-2 Large on a card of up to 8 GB."""
    # A file: the GPU worker's thread would see an empty in-memory database.
    engine = _make_engine(f"sqlite:///{tmp_path / 'test.db'}")
    photo = _seed_photo(engine, tmp_path, 1)
    cpu_copy = SimpleNamespace(
        set_tagger_settings=lambda settings: None,
        florence_service=SimpleNamespace(description_batch_size=lambda: 1),
        detect_objects=lambda paths, prompt: {paths[0]: [("dog", [1, 2, 3, 4], None)]},
        read_text=lambda paths: {paths[0]: [[{"text": "OPEN", "box": [0, 0, 1, 1]}]]},
    )
    monkeypatch.setattr(DescriptionTask, "_cpu_spillover_engine", cpu_copy)
    # No detect_objects or read_text: the task's own engine is not to be used.
    own_engine = SimpleNamespace(
        device="cuda",
        tagger_settings={},
        description_workflow=SimpleNamespace(
            estimate_vram_mb=lambda count, plugin_name, num_beams, reading=False: 4850
        ),
    )
    arbiter, _fake, _usage = make()
    arbiter.set_pixlstash_cap_gb(4)
    runner = TaskRunner(name="spill-test", resource_arbiter=arbiter)
    runner.start()
    try:
        with caplog.at_level("INFO"):
            db = SimpleNamespace(image_root=str(tmp_path), run_task=_runner(engine))
            runner.submit_and_wait(task_class(db, own_engine, [photo]), timeout_s=10)
    finally:
        runner.stop()

    assert "moved to the CPU" in caplog.text
    with Session(engine) as session:
        if task_class is DetectionTask:
            assert [d.label for d in Detection.find(session)] == ["dog"]
        else:
            assert session.get(Picture, photo.id).ocr_text == "OPEN"


def test_a_segment_run_on_the_gpu_closes_an_idle_cpu_copy(monkeypatch):
    closed = []
    cpu_copy = SimpleNamespace(close=lambda: closed.append(True))
    monkeypatch.setattr(DescriptionTask, "_cpu_spillover_engine", cpu_copy)
    monkeypatch.setattr(
        DescriptionTask, "_cpu_spillover_last_used_at", time.perf_counter() - 3600
    )
    DetectionTask(None, SimpleNamespace(), []).run()
    assert closed == [True]


def test_a_long_run_on_the_cpu_copy_does_not_count_as_idle_time(monkeypatch):
    """Counted from its start, the next batch would close and reload the model."""
    closed = []
    cpu_copy = SimpleNamespace(
        set_tagger_settings=lambda settings: None, close=lambda: closed.append(True)
    )
    monkeypatch.setattr(DescriptionTask, "_cpu_spillover_engine", cpu_copy)
    own_engine = SimpleNamespace(device="cuda", tagger_settings={})
    task = DetectionTask(SimpleNamespace(image_root="/home/me"), own_engine, [])
    task.enable_cpu_spillover()
    with task._florence_engine() as used:
        assert used is cpu_copy
        monkeypatch.setattr(
            DescriptionTask, "_cpu_spillover_last_used_at", time.perf_counter() - 3600
        )
    DescriptionTask.release_idle_cpu_spillover_engine()
    assert closed == []


def _seed_photo(engine, folder, orientation, box=None, image_format="JPEG", width=40):
    """Save a 40x24 photo carrying *orientation* and add its row, with the
    orientation still unread and, if *box* is given, one Segment row."""
    name = f"o{orientation}-{width}.{image_format.lower()}"
    exif = Image.Exif()
    exif[0x0112] = orientation
    Image.new("RGB", (40, 24)).save(folder / name, format=image_format, exif=exif)
    with Session(engine) as session:
        pic = Picture(file_path=name, format=image_format, width=width, height=24)
        session.add(pic)
        session.commit()
        if box is not None:
            session.add(Detection(picture_id=pic.id, label="dog", bbox=box))
            session.commit()
        return SimpleNamespace(id=pic.id, file_path=name, orientation=None)


def _stored(engine, pic):
    """The stored orientation and Segment boxes of *pic*."""
    with Session(engine) as session:
        return (
            session.get(Picture, pic.id).orientation,
            [d.bbox for d in Detection.find(session, picture_id=pic.id)],
        )


def test_old_boxes_are_turned_when_the_orientation_is_first_read(tmp_path):
    """Migration 0164 cannot turn the boxes of a photo whose orientation is not
    known yet, so reading it later turns them. A TIFF, whose boxes were as shown
    already, and a photo with no stored size keep theirs."""
    engine = _make_engine()
    box = [5, 3, 17, 9]
    turned = {o: _seed_photo(engine, tmp_path, o, box) for o in range(1, 9)}
    tiff = _seed_photo(engine, tmp_path, 6, box, image_format="TIFF")
    unsized = _seed_photo(engine, tmp_path, 6, box, width=None)
    db = SimpleNamespace(image_root=str(tmp_path), run_task=_runner(engine))

    OrientationTask(db, [*turned.values(), tiff, unsized]).run()

    expected = {}
    for orientation in turned:
        stored = Image.new("L", (40, 24))
        stored.paste(255, box)
        stored.getexif()[0x0112] = orientation
        expected[orientation] = [list(ImageOps.exif_transpose(stored).getbbox())]
    assert {o: _stored(engine, pic) for o, pic in turned.items()} == {
        o: (o, boxes) for o, boxes in expected.items()
    }
    assert _stored(engine, tiff) == (6, [box])
    assert _stored(engine, unsized) == (6, [box])


def test_new_boxes_are_not_turned_when_the_orientation_is_first_read(tmp_path):
    """Segment draws its boxes on the photo as shown, also when it runs before
    the orientation was stored."""
    engine = _make_engine()
    pic = _seed_photo(engine, tmp_path, 6, [5, 3, 17, 9])
    db = SimpleNamespace(image_root=str(tmp_path), run_task=_runner(engine))
    inference = SimpleNamespace(
        detect_objects=lambda paths, prompt=None: {
            path: [("dog", [2, 4, 20, 30], None)] for path in paths
        },
        florence_service=SimpleNamespace(description_batch_size=lambda: 1),
    )

    DetectionTask(db, inference, [pic]).run()
    OrientationTask(db, [pic]).run()

    assert _stored(engine, pic) == (6, [[2, 4, 20, 30]])


def _read_zip_json(buf, name):
    with zipfile.ZipFile(io.BytesIO(buf.getvalue())) as zf:
        return json.loads(zf.read(name))


def test_export_sidecar_schema_and_scores():
    buf = io.BytesIO()
    pic = SimpleNamespace(width=1920, height=1080)
    dets = [
        SimpleNamespace(bbox=[10, 20, 110, 220], label="dog", score=None),
        SimpleNamespace(bbox=[0, 0, 50, 50], label="cat", score=0.9),
    ]
    with zipfile.ZipFile(buf, "w") as zf:
        ExportUtils._write_detection_sidecar(
            zf, "IMG_0001", "IMG_0001.jpg", pic, dets, 1.0
        )

    sidecar = _read_zip_json(buf, "IMG_0001.json")
    assert sidecar["image"] == "IMG_0001.jpg"
    assert sidecar["width"] == 1920 and sidecar["height"] == 1080
    assert sidecar["schema"] == "pixlstash.detections/v1"
    assert sidecar["bbox_format"] == "xyxy_px"
    # Nullable score serialises to 0.0 in the COCO-subset sidecar.
    assert sidecar["objects"][0] == {
        "label": "dog",
        "bbox": [10, 20, 110, 220],
        "score": 0.0,
    }
    assert sidecar["objects"][1]["score"] == 0.9


def test_export_sidecar_scales_with_resolution():
    """Downscaled exports scale both the dimensions and the box coordinates."""
    buf = io.BytesIO()
    pic = SimpleNamespace(width=1920, height=1080)
    dets = [SimpleNamespace(bbox=[10, 20, 110, 220], label="dog", score=None)]
    with zipfile.ZipFile(buf, "w") as zf:
        ExportUtils._write_detection_sidecar(
            zf, "IMG_0002", "IMG_0002.jpg", pic, dets, 0.5
        )

    sidecar = _read_zip_json(buf, "IMG_0002.json")
    assert sidecar["width"] == 960 and sidecar["height"] == 540
    assert sidecar["objects"][0]["bbox"] == [5, 10, 55, 110]


def test_ideogram_sidecar_schema_and_normalized_yxyx():
    """Ideogram-4 caption: normalized [ymin,xmin,ymax,xmax] 0-1000, fixed key order."""
    buf = io.BytesIO()
    pic = SimpleNamespace(width=2000, height=1000)
    dets = [
        SimpleNamespace(bbox=[100, 200, 1100, 800], label="dog", score=None),
        SimpleNamespace(bbox=[0, 0, 2000, 1000], label="cat", score=0.9),
    ]
    with zipfile.ZipFile(buf, "w") as zf:
        ExportUtils._write_ideogram_sidecar(
            zf, "IMG_0001", pic, dets, "a dog and a cat"
        )

    cap = _read_zip_json(buf, "IMG_0001.json")
    # Top-level key order matters for Ideogram-4.
    assert list(cap.keys()) == [
        "high_level_description",
        "compositional_deconstruction",
    ]
    assert cap["high_level_description"] == "a dog and a cat"
    cd = cap["compositional_deconstruction"]
    assert list(cd.keys()) == ["background", "elements"]
    elem = cd["elements"][0]
    assert list(elem.keys()) == ["type", "bbox", "desc"]
    assert elem["type"] == "obj" and elem["desc"] == "dog"
    # x1=100/2000*1000=50, y1=200/1000*1000=200, x2=1100/2000*1000=550, y2=800
    # → [ymin, xmin, ymax, xmax] = [200, 50, 800, 550]
    assert elem["bbox"] == [200, 50, 800, 550]
    assert cd["elements"][1]["bbox"] == [0, 0, 1000, 1000]
    assert "score" not in elem  # Ideogram elements carry no score


def test_ideogram_sidecar_handles_missing_caption_and_dims():
    buf = io.BytesIO()
    dets = [SimpleNamespace(bbox=[1, 2, 3, 4], label="x", score=None)]
    with zipfile.ZipFile(buf, "w") as zf:
        ExportUtils._write_ideogram_sidecar(
            zf, "IMG_0009", SimpleNamespace(width=0, height=0), dets, None
        )
    cap = _read_zip_json(buf, "IMG_0009.json")
    # No caption → no high_level_description; zero dims → no elements.
    assert "high_level_description" not in cap
    assert cap["compositional_deconstruction"]["elements"] == []


def test_ideogram_sidecar_is_compact_utf8_json():
    """Ideogram's prompting guide serialises captions with
    ``separators=(",", ":")`` and ``ensure_ascii=False``; its caption verifier
    warns on ``\\uXXXX`` escapes."""
    buf = io.BytesIO()
    dets = [SimpleNamespace(bbox=[0, 0, 10, 10], label="crème brûlée", score=None)]
    with zipfile.ZipFile(buf, "w") as zf:
        ExportUtils._write_ideogram_sidecar(
            zf, "IMG_0003", SimpleNamespace(width=10, height=10), dets, "Café"
        )
    with zipfile.ZipFile(buf) as zf:
        raw = zf.read("IMG_0003.json").decode("utf-8")
    assert raw == (
        '{"high_level_description":"Café","compositional_deconstruction":'
        '{"background":"","elements":[{"type":"obj","bbox":[0,0,1000,1000],'
        '"desc":"crème brûlée"}]}}'
    )
