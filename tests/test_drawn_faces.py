"""The drawn-face pass: the anime detector's decode, the merge rule, and the task.

The task runs against a stubbed detector so each case states exactly which box
the model "found"; one optional test runs the real model when it is on disk.
"""

import os
import tempfile

import numpy as np
import pytest
from PIL import Image
from sqlalchemy import event
from sqlmodel import Session, delete, select

from pixlstash.database import _compute_picture_metadata_hashes
from pixlstash.db_models import Character, Face, Picture
from pixlstash.inference import anime_face_detector
from pixlstash.inference.anime_face_detector import (
    ANIME_FACE_MODEL_PACK,
    DRAWN_FACE_DETECTOR_VERSION,
    AnimeFaceDetector,
    decode,
    input_size,
    merge,
)
from pixlstash.server import Server
from pixlstash.tasks.base_task import TaskCancelledError
from pixlstash.tasks.drawn_face_task import DrawnFaceTask
from pixlstash.tasks.face_extraction_task import FaceExtractionTask
from pixlstash.tasks.missing_drawn_face_finder import MissingDrawnFaceFinder
from pixlstash.utils.image_processing.image_utils import ImageUtils
from tests.utils import quiesce_background_work

# ── the merge rule ───────────────────────────────────────────────────────────


def test_merge_keeps_every_existing_box_and_adds_only_new_faces():
    existing = [[100, 100, 200, 200]]
    same_face_bigger = [80, 70, 230, 240, 0.6]  # IoU under 0.5, smaller covered
    other_face = [400, 100, 480, 180, 0.5]
    added = merge(existing, [same_face_bigger, other_face])
    assert same_face_bigger not in added, "the same face was counted twice"
    assert added == [other_face], "a face only the anime detector found was lost"
    # Nothing existing comes back, so nothing existing can be dropped.
    assert merge(existing, []) == []


def test_merge_drops_a_box_more_than_half_inside_an_existing_one():
    existing = [[100, 100, 200, 200]]
    shifted = [140, 100, 240, 200, 0.8]  # 60% of the smaller box
    assert merge(existing, [shifted]) == []


def test_merge_adds_a_box_that_only_grazes_an_existing_one():
    existing = [[0, 0, 100, 100]]
    grazing = [80, 0, 180, 100, 0.9]  # 20% of the smaller box
    assert merge(existing, [grazing]) == [grazing]


def test_merge_with_no_existing_box_adds_everything():
    boxes = [[0, 0, 10, 10, 0.9], [5, 5, 15, 15, 0.8]]
    assert merge([], boxes) == boxes


# ── the YOLO decode ──────────────────────────────────────────────────────────


def _raw(rows):
    """``(5, N)`` raw output from ``[cx, cy, w, h, score]`` rows."""
    return np.array(rows, dtype=np.float32).T


@pytest.mark.parametrize("layout", ["5xN", "Nx5"])
def test_decode_reads_both_output_layouts(layout):
    rows = [
        [100, 100, 40, 40, 0.9],  # kept
        [102, 101, 40, 40, 0.8],  # overlaps the first: suppressed
        [300, 200, 20, 60, 0.5],  # kept
        [50, 50, 10, 10, 0.2],  # under the cut-off
    ]
    raw = _raw(rows) if layout == "5xN" else _raw(rows).T
    # Network input 640x320 for an image of 1280x640: everything doubles.
    boxes = decode(raw, 1280, 640, 640, 320)
    assert len(boxes) == 2
    assert boxes[0] == pytest.approx([160, 160, 240, 240, 0.9])
    assert boxes[1] == pytest.approx([580, 340, 620, 460, 0.5])


def test_decode_clamps_to_the_image():
    boxes = decode(_raw([[5, 5, 40, 40, 0.9]]), 64, 64, 64, 64)
    assert boxes[0][:4] == pytest.approx([0, 0, 25, 25])


def test_decode_of_nothing_is_nothing():
    assert decode(_raw([[5, 5, 4, 4, 0.1]]), 64, 64, 64, 64) == []


def test_input_size_shrinks_the_long_side_and_rounds_up_to_32():
    assert input_size(1280, 640) == (640, 320)
    assert input_size(100, 50) == (128, 64)  # never enlarged, only aligned
    assert input_size(1000, 333) == (640, 224)  # 213.1 rounds up


# ── the task, against a stubbed detector ─────────────────────────────────────

# Every picture here is 800x600, loaded at 640x480 (inv_scale 1.25).
SRC_W, SRC_H = 800, 600


@pytest.fixture(scope="module")
def server():
    with tempfile.TemporaryDirectory() as temp_dir:
        with Server(f"{temp_dir}/server-config.json") as srv:
            # Every sweep goes, not just the face ones: any worker that cannot
            # read a fixture picture (colour shares finds no thumbnail for any
            # of them) suppresses it, and the drawn-face finder skips
            # suppressed pictures.
            quiesce_background_work(srv)
            yield srv


@pytest.fixture
def stub(monkeypatch):
    """Detection returns ``found`` (loaded-pixel boxes) for every picture."""
    found: list = []
    monkeypatch.setattr(
        AnimeFaceDetector, "session", classmethod(lambda cls, engine, cpu=False: None)
    )
    monkeypatch.setattr(
        AnimeFaceDetector, "detect", staticmethod(lambda session, img: list(found))
    )
    return found


def _write(server, rel: str, data: bytes | None = None) -> None:
    path = ImageUtils.resolve_picture_path(server.vault.image_root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if data is not None:
        with open(path, "wb") as handle:
            handle.write(data)
    else:
        Image.new("RGB", (SRC_W, SRC_H), (200, 180, 160)).save(path, format="PNG")


@pytest.fixture
def pictures(server):
    """Named pictures with the face rows they start with; removed afterwards."""
    for rel in ("drawn/cartoon.png", "drawn/photo.png", "drawn/done.png"):
        _write(server, rel)
    _write(server, "drawn/broken.png", b"not an image")
    gif = ImageUtils.resolve_picture_path(server.vault.image_root, "drawn/anim.gif")
    frames = [Image.new("RGB", (SRC_W, SRC_H), c) for c in ((0, 0, 0), (255, 0, 0))]
    frames[0].save(gif, save_all=True, append_images=frames[1:], duration=100)

    crop = dict(
        thumbnail_width=400,
        thumbnail_height=300,
        square_crop_x=50,
        square_crop_y=0,
        square_crop_side=300,
    )

    def create(session: Session):
        character = Character(name="drawn-faces-test")
        session.add(character)
        made = {
            "cartoon": Picture(file_path="drawn/cartoon.png", **crop),
            "photo": Picture(file_path="drawn/photo.png", **crop),
            "video": Picture(file_path="drawn/clip.mp4", **crop),
            "gif": Picture(file_path="drawn/anim.gif", **crop),
            "broken": Picture(file_path="drawn/broken.png", **crop),
            "done": Picture(
                file_path="drawn/done.png",
                drawn_faces_checked=DRAWN_FACE_DETECTOR_VERSION,
                **crop,
            ),
            "deleted": Picture(file_path="drawn/photo.png", deleted=True, **crop),
            "unextracted": Picture(file_path="drawn/photo.png", **crop),
        }
        session.add_all(made.values())
        session.flush()
        for name in ("cartoon", "video", "gif", "broken", "done", "deleted"):
            session.add(
                Face(picture_id=made[name].id, face_index=-1, bbox=None, model_pack="x")
            )
        # The photo: one SCRFD face on the left with an embedding, and a box the
        # owner drew on the right, assigned to a character.
        session.add(
            Face(
                picture_id=made["photo"].id,
                face_index=0,
                bbox=[100, 100, 300, 300],
                features=b"\0" * 16,
                model_pack="buffalo_l",
            )
        )
        session.add(
            Face(
                picture_id=made["photo"].id,
                face_index=1,
                bbox=[600, 100, 700, 200],
                character_id=character.id,
            )
        )
        session.commit()
        return {name: pic.id for name, pic in made.items()}, character.id

    ids, character_id = server.vault.db.run_task(create)
    yield ids | {"character": character_id}

    def remove(session: Session):
        pids = list(ids.values())
        session.exec(delete(Face).where(Face.picture_id.in_(pids)))
        session.exec(delete(Picture).where(Picture.id.in_(pids)))
        session.exec(delete(Character).where(Character.id == character_id))
        session.commit()

    server.vault.db.run_task(remove)
    # SQLite reuses ids after the delete: no suppression may outlive the rows.
    for pid in ids.values():
        server.vault.db.unprocessable_images.discard(pid)


def _run(server, ids, *names):
    pics = [
        Picture(id=ids[name], file_path=fp)
        for name, fp in (
            ("cartoon", "drawn/cartoon.png"),
            ("photo", "drawn/photo.png"),
            ("video", "drawn/clip.mp4"),
            ("gif", "drawn/anim.gif"),
            ("broken", "drawn/broken.png"),
            ("done", "drawn/done.png"),
        )
        if name in names
    ]
    return DrawnFaceTask(server.vault.db, server.vault._engine, pics)._run_task()


def _state(server, picture_id):
    def read(session: Session):
        pic = session.get(Picture, picture_id)
        faces = session.exec(
            select(Face).where(Face.picture_id == picture_id).order_by(Face.face_index)
        ).all()
        return {
            "checked": pic.drawn_faces_checked,
            "crop": (pic.square_crop_x, pic.square_crop_y, pic.square_crop_side),
            "faces": [
                {
                    "index": f.face_index,
                    "bbox": f.bbox,
                    "detail_bbox": f.detail_bbox,
                    "character_id": f.character_id,
                    "features": f.features,
                    "pack": f.model_pack,
                }
                for f in faces
            ],
        }

    return server.vault.db.run_immediate_read_task(read)


def test_a_cartoon_gains_its_face_and_loses_the_sentinel(server, pictures, stub):
    # A face high on the right, in loaded pixels (x1.25 to source).
    stub.append([480, 40, 600, 160, 0.9])
    before = _state(server, pictures["cartoon"])
    result = _run(server, pictures, "cartoon")
    after = _state(server, pictures["cartoon"])

    assert result["picture_ids"] == [pictures["cartoon"]]
    assert after["checked"] == DRAWN_FACE_DETECTOR_VERSION
    assert len(after["faces"]) == 1, "the sentinel should be gone"
    face = after["faces"][0]
    assert face["index"] == 0
    assert face["features"] is None
    assert face["pack"] == ANIME_FACE_MODEL_PACK
    # Widened and quantised in loaded pixels, then to source: it contains the
    # detected box in source pixels.
    x1, y1, x2, y2 = face["bbox"]
    assert x1 <= 600 and y1 <= 50 and x2 >= 750 and y2 >= 200
    assert x2 <= SRC_W and y2 <= SRC_H
    # The face detailer's box: widened 1.25x about (540, 100) without the
    # round-up, then to source, so no detection is needed to redraw it.
    assert face["detail_bbox"] == [581.25, 31.25, 768.75, 218.75]
    # The square crop moved toward the face on the right.
    assert after["crop"] != before["crop"]
    assert after["crop"][0] > before["crop"][0]


def test_a_photo_keeps_every_row_it_had(server, pictures, stub):
    """The check that matters most: never delete or move a row we did not write."""
    stub.append([90, 90, 230, 230, 0.9])  # the SCRFD face again (x1.25 = 112-287)
    stub.append([240, 300, 320, 380, 0.7])  # a face nobody had found
    before = _state(server, pictures["photo"])
    _run(server, pictures, "photo")
    after = _state(server, pictures["photo"])

    assert after["faces"][:2] == before["faces"], "an existing row changed"
    assert after["faces"][1]["character_id"] == pictures["character"]
    assert len(after["faces"]) == 3, "the overlapping box was counted twice"
    added = after["faces"][2]
    assert added["index"] == 2
    assert added["pack"] == ANIME_FACE_MODEL_PACK
    assert added["character_id"] is None


def test_a_picture_with_nothing_new_is_marked_and_untouched(server, pictures, stub):
    stub.append([90, 90, 230, 230, 0.9])  # only the SCRFD face
    before = _state(server, pictures["photo"])
    result = _run(server, pictures, "photo")
    after = _state(server, pictures["photo"])
    assert result["picture_ids"] == []
    assert after["faces"] == before["faces"]
    assert after["crop"] == before["crop"]
    assert after["checked"] == DRAWN_FACE_DETECTOR_VERSION


@pytest.mark.parametrize("name", ["video", "gif"])
def test_a_video_or_animated_gif_is_marked_and_skipped(server, pictures, stub, name):
    stub.append([10, 10, 100, 100, 0.9])
    before = _state(server, pictures[name])
    _run(server, pictures, name)
    after = _state(server, pictures[name])
    assert after["faces"] == before["faces"]
    assert after["checked"] == DRAWN_FACE_DETECTOR_VERSION


def test_an_unreadable_picture_is_left_unchecked_and_suppressed(server, pictures, stub):
    stub.append([10, 10, 100, 100, 0.9])
    _run(server, pictures, "broken")
    after = _state(server, pictures["broken"])
    assert after["checked"] is None
    assert server.vault.db.unprocessable_images.is_suppressed(pictures["broken"])
    # Still unchecked, so only the held set keeps it out of the finder's query.
    finder = MissingDrawnFaceFinder(server.vault.db, lambda: None)
    offered = server.vault.db.run_immediate_read_task(
        lambda session: {p.id for p in finder._fetch_candidates(session, 1000)}
    )
    assert pictures["broken"] not in offered


def test_one_picture_that_fails_detection_does_not_hold_back_the_rest(
    server, pictures, monkeypatch
):
    calls = {"n": 0}

    def detect(session, img):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("one bad picture")
        return [[240, 300, 320, 380, 0.7]]  # a new face on the photo

    monkeypatch.setattr(
        AnimeFaceDetector, "session", classmethod(lambda cls, engine, cpu=False: None)
    )
    monkeypatch.setattr(AnimeFaceDetector, "detect", staticmethod(detect))
    _run(server, pictures, "cartoon", "photo")  # the cartoon runs first, and fails
    assert _state(server, pictures["cartoon"])["checked"] is None
    assert server.vault.db.unprocessable_images.is_suppressed(pictures["cartoon"])
    photo = _state(server, pictures["photo"])
    assert photo["checked"] == DRAWN_FACE_DETECTOR_VERSION
    assert photo["faces"][-1]["pack"] == ANIME_FACE_MODEL_PACK


def test_a_picture_whose_detection_always_runs_out_of_memory_is_held(
    server, pictures, monkeypatch
):
    """The picture decodes every time, so only detection's misses are counted."""

    def detect(session, img):
        raise MemoryError("detection")

    monkeypatch.setattr(
        AnimeFaceDetector, "session", classmethod(lambda cls, engine, cpu=False: None)
    )
    monkeypatch.setattr(AnimeFaceDetector, "detect", staticmethod(detect))
    registry = server.vault.db.unprocessable_images
    held = []
    for _ in range(registry.TRANSIENT_MISS_LIMIT):
        _run(server, pictures, "cartoon")
        held.append(registry.is_suppressed(pictures["cartoon"]))
    assert held == [False] * (registry.TRANSIENT_MISS_LIMIT - 1) + [True]


def test_a_picture_already_checked_is_never_written_again(server, pictures, stub):
    stub.append([10, 10, 100, 100, 0.9])
    before = _state(server, pictures["done"])
    _run(server, pictures, "done")
    assert _state(server, pictures["done"]) == before


def test_the_finder_offers_unchecked_pictures_that_have_faces(server, pictures):
    finder = MissingDrawnFaceFinder(server.vault.db, lambda: server.vault._engine)

    def candidates(session: Session):
        return {p.id for p in finder._fetch_candidates(session, 1000)}

    offered = server.vault.db.run_immediate_read_task(candidates)
    assert {pictures[n] for n in ("cartoon", "photo", "video", "gif")} <= offered
    assert pictures["done"] not in offered
    assert pictures["deleted"] not in offered
    # No face rows yet: face extraction has not run, so neither may this pass.
    assert pictures["unextracted"] not in offered


def test_a_failed_task_pauses_the_finder(server):
    engine = object()  # any engine: the guard only asks that there is one
    finder = MissingDrawnFaceFinder(server.vault.db, lambda: engine)
    assert finder._guard()
    task = DrawnFaceTask(server.vault.db, None, [])
    # Neither says anything about the detector.
    finder.on_task_complete(task, TaskCancelledError("fake: ComfyUI took the GPU"))
    finder.on_task_complete(task, RuntimeError("CUDA out of memory"))
    assert finder._guard(), "a stop or a full GPU paused the pass"
    finder.on_task_complete(task, OSError("x"))
    assert not finder._guard()


# ── face extraction's write, after a face was drawn ──────────────────────────


def test_a_face_drawn_or_a_purge_during_detection_costs_the_batch_nothing(
    server, pictures
):
    """A face drawn or a picture purged mid-batch costs the batch none of its faces.

    Detection read "photo" and the purged picture as faceless. The detections
    would take the face's slot on the one and name a picture that is gone, and
    either failure rolls back every picture's faces in the write. "photo" also
    keeps its square crop: the batch's crop frames faces that were not stored.
    """

    def purge(session: Session):
        picture = Picture(file_path="drawn/purged.png")
        session.add(picture)
        session.commit()
        picture_id = picture.id
        session.delete(picture)
        session.commit()
        return picture_id

    purged = server.vault.db.run_task(purge)
    before = _state(server, pictures["photo"])
    detected = [5, 5, 25, 25]
    crop = {"width": 400, "height": 300, "x": 100, "y": 0, "side": 300}
    FaceExtractionTask(server.vault.db, None, [])._flush_to_db(
        [
            Face(picture_id=pid, frame_index=0, face_index=0, bbox=detected)
            for pid in (pictures["photo"], purged, pictures["unextracted"])
        ],
        [(pictures["photo"], crop), (pictures["unextracted"], crop)],
    ).result()

    assert _state(server, pictures["photo"]) == before
    unextracted = _state(server, pictures["unextracted"])
    assert [f["bbox"] for f in unextracted["faces"]] == [detected]
    assert unextracted["crop"] == (100, 0, 300)
    assert not server.vault.db.run_immediate_read_task(
        lambda session: session.exec(
            select(Face).where(Face.picture_id == purged)
        ).all()
    )


CROP = {"width": 400, "height": 300, "x": 100, "y": 0, "side": 300}


@pytest.fixture
def faceless(server):
    """``faceless(n)`` adds n pictures without a face row; removed afterwards."""
    made: list[int] = []

    def add(count: int) -> list[int]:
        def create(session: Session):
            pics = [Picture(file_path=f"drawn/new-{i}.png") for i in range(count)]
            session.add_all(pics)
            session.commit()
            return [pic.id for pic in pics]

        ids = server.vault.db.run_task(create)
        made.extend(ids)
        return ids

    yield add

    def remove(session: Session):
        session.exec(delete(Face).where(Face.picture_id.in_(made)))
        session.exec(delete(Picture).where(Picture.id.in_(made)))
        session.commit()

    server.vault.db.run_task(remove)


def _store_faces(server, ids, faces_of=lambda pid: (0,)):
    """Save one detected batch the way the task does; returns the write's future."""
    return FaceExtractionTask(server.vault.db, None, [])._flush_to_db(
        [
            Face(picture_id=pid, frame_index=0, face_index=index, bbox=[5, 5, 25, 25])
            for pid in ids
            for index in faces_of(pid)
        ],
        [(pid, CROP) for pid in ids],
    )


def test_faces_and_square_crops_are_stored_in_one_commit(server, faceless):
    """The crops cost one statement, however many pictures the batch has.

    Only the faces are inserted one by one. A crop is no part of the metadata
    hash, so that is worked out once, for the faces.
    """
    engine = server.vault.db._engine
    statements: list[str] = []
    commits: list[int] = []

    def on_statement(conn, cursor, statement, *_rest):
        if not statement.startswith("INSERT INTO face "):
            statements.append(statement)

    def on_commit(conn):
        commits.append(1)

    seen = {}
    for count in (2, 12):
        ids = faceless(count)
        event.listen(engine, "before_cursor_execute", on_statement)
        event.listen(engine, "commit", on_commit)
        try:
            _store_faces(server, ids).result()
        finally:
            event.remove(engine, "before_cursor_execute", on_statement)
            event.remove(engine, "commit", on_commit)
        updates = [s for s in statements if s.startswith("UPDATE picture ")]
        seen[count] = len(statements)
        assert len(commits) == 1
        assert sum("square_crop_side=" in s for s in updates) == 1
        assert sum("metadata_hash=" in s for s in updates) == 1
        statements.clear()
        commits.clear()

        assert [_state(server, pid)["crop"] for pid in ids] == [(100, 0, 300)] * count

        def hashes(session: Session, ids=ids):
            stored = session.exec(
                select(Picture.id, Picture.metadata_hash).where(Picture.id.in_(ids))
            ).all()
            return dict(stored), _compute_picture_metadata_hashes(session, ids)

        stored, computed = server.vault.db.run_immediate_read_task(hashes)
        assert stored == computed
    assert seen[2] == seen[12], "the work grows with the pictures in the batch"


def test_a_batch_whose_faces_clash_stores_no_crop_either(server, faceless):
    """Two detections in one slot roll the write back; no crop outlives its faces."""
    ids = faceless(3)
    clash = ids[1]
    _store_faces(server, ids, lambda pid: (0, 0) if pid == clash else (0,)).result()
    for pid in ids:
        state = _state(server, pid)
        assert (state["faces"], state["crop"]) == ([], (None, None, None))


def test_a_crop_that_cannot_be_stored_leaves_the_pictures_to_be_offered_again(
    server, faceless
):
    """The faces go with the crop, so the next sweep still finds the pictures.

    Stored faces would take them out of face extraction for good, and the
    crop with them.
    """
    ids = faceless(2)
    engine = server.vault.db._engine

    def refuse(conn, cursor, statement, *_rest):
        if "square_crop_side=" in statement:
            raise RuntimeError("test: the crop cannot be stored")

    event.listen(engine, "before_cursor_execute", refuse)
    try:
        with pytest.raises(RuntimeError, match="the crop cannot be stored"):
            _store_faces(server, ids).result()
    finally:
        event.remove(engine, "before_cursor_execute", refuse)
    assert [_state(server, pid)["faces"] for pid in ids] == [[], []]

    _store_faces(server, ids).result()
    assert [len(_state(server, pid)["faces"]) for pid in ids] == [1, 1]


# ── the real model, when it is on disk ───────────────────────────────────────


@pytest.mark.skipif(
    not os.path.exists(anime_face_detector.model_path()),
    reason="the drawn-face model has not been downloaded on this machine",
)
def test_the_real_model_finds_the_reference_face():
    """End to end through the real ONNX graph: decode, layout and scaling."""
    import onnxruntime as ort

    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = os.path.join(repo, "pictures", "Reference1.png")
    img, inv_scale = ImageUtils.load_image_bgr_reduced(path, 640)
    session = ort.InferenceSession(
        anime_face_detector.model_path(), providers=["CPUExecutionProvider"]
    )
    boxes = AnimeFaceDetector.detect(session, img)
    assert len(boxes) == 1
    x1, y1, x2, y2, score = boxes[0]
    # The face sits around x 330-570, y 160-430 in the 896x1152 source.
    centre = ((x1 + x2) / 2 * inv_scale, (y1 + y2) / 2 * inv_scale)
    assert 400 < centre[0] < 500 and 250 < centre[1] < 350
    assert score > 0.5
