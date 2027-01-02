"""The smart score's resolution term reads the main face, not the file (#2570).

A face crop and the picture it was cut from share the face's pixels, so they must
get the same resolution credit; a change to a picture's face boxes must clear its
stored score; and a score computed before a face change must not be written over it.
The last two hold for the quality metrics, the text score and the aesthetic score as
well: a new picture gets them from tasks that run beside the scorer.
"""

import json
import os
import tempfile

import numpy as np
import pytest
from sqlmodel import select

from pixlstash.db_models import Face, Picture, Quality
from pixlstash.scoring import fetch_main_face_mpx
from pixlstash.scoring.smart_score import _STORED_FACE_BOX_SCALE
from pixlstash.server import Server
from pixlstash.tasks import smart_score_task
from pixlstash.tasks.face_extraction_task import CROP_EXPAND_SCALE
from pixlstash.tasks.image_embedding_task import ImageEmbeddingTask
from pixlstash.tasks.smart_score_task import SmartScoreTask
from pixlstash.tasks.text_score_task import TextScoreTask
from pixlstash.utils.quality.quality_utils import QualityUtils
from pixlstash.utils.quality.smart_score_utils import SmartScoreUtils


def _candidate(pid, **overrides):
    emb = np.ones(512, dtype=np.float32) / np.sqrt(512)
    base = {
        "id": pid,
        "embedding": emb,
        "aesthetic_score": 6.0,
        "width": 1920,
        "height": 1280,
        "sharpness": 0.8,
        "edge_density": 0.1,
        "luminance_entropy": 0.7,
        "anomaly_probs": {},
        "anomaly_human": frozenset(),
    }
    base.update(overrides)
    return base


def _scores(*candidates):
    return SmartScoreUtils.calculate_smart_score_batch_numpy(list(candidates), [], [])


def test_a_face_crop_scores_like_its_source():
    """Same face, different file sizes: the resolution term must not tell them apart."""
    source = _candidate(1, width=1920, height=1280, face_mpx=0.06)
    crop = _candidate(2, width=456, height=489, face_mpx=0.06)
    source_score, crop_score = _scores(source, crop)
    assert abs(source_score - crop_score) < 1e-9

    # Control: on file megapixels the same pair is far apart (the reported bias).
    source_old, crop_old = _scores(
        {**source, "face_mpx": None}, {**crop, "face_mpx": None}
    )
    assert source_old - crop_old > 0.3


def test_a_small_face_gets_little_credit_in_a_big_file():
    big_face, small_face, no_face = _scores(
        _candidate(1, width=2048, height=2048, face_mpx=0.15),
        _candidate(2, width=2048, height=2048, face_mpx=0.005),
        _candidate(3, width=2048, height=2048),
    )
    # A ~390 px face earns full credit, as a 4 MP file does.
    assert big_face == pytest.approx(no_face)
    assert no_face - small_face > 0.3


def test_a_picture_without_a_face_keeps_the_file_resolution():
    small, large = _scores(
        _candidate(1, width=512, height=512), _candidate(2, width=2048, height=2048)
    )
    assert large > small


def test_stored_box_scale_matches_face_extraction():
    assert _STORED_FACE_BOX_SCALE == CROP_EXPAND_SCALE


@pytest.fixture(scope="module")
def server():
    temp_dir = tempfile.TemporaryDirectory()
    config_path = os.path.join(temp_dir.name, "server-config.json")
    os.makedirs(os.path.join(temp_dir.name, "images"), exist_ok=True)
    with open(config_path, "w") as f:
        f.write(json.dumps({"port": 0}))
    srv = Server(config_path)
    # Nothing here wants background work: the scorer would race the assertions.
    srv.vault._work_planner.stop()
    try:
        yield srv
    finally:
        srv.close()
        temp_dir.cleanup()


def _make_picture(server, name, score=3.5, **fields):
    def insert(session):
        pic = Picture(
            file_path=name,
            image_embedding=np.random.rand(512).astype(np.float32).tobytes(),
            smart_score=score,
            **{"width": 1920, "height": 1280, **fields},
        )
        session.add(pic)
        session.commit()
        return pic.id

    return server.vault.db.run_task(insert)


def _smart_score(server, pic_id):
    return server.vault.db.run_task(lambda s: s.get(Picture, pic_id).smart_score)


def _set_score(server, pic_id, score=3.5):
    def apply(session):
        session.get(Picture, pic_id).smart_score = score
        session.commit()

    server.vault.db.run_task(apply)


def _add_face(server, pic_id, bbox, face_index=0):
    def insert(session):
        session.add(
            Face(picture_id=pic_id, frame_index=0, face_index=face_index, bbox=bbox)
        )
        session.commit()

    server.vault.db.run_task(insert)


def test_main_face_is_the_largest_box_shrunk_back(server):
    pic_id = _make_picture(server, "largest.png")
    _add_face(server, pic_id, [100, 100, 200, 200], face_index=0)
    _add_face(server, pic_id, [100, 100, 600, 500], face_index=1)
    faces = server.vault.db.run_task(lambda s: fetch_main_face_mpx(s, [pic_id]))
    assert faces[pic_id] == pytest.approx(500 * 400 / 1.25**2 / 1e6)


@pytest.mark.parametrize("orientation", [5, 6, 7, 8])
def test_a_box_clamped_at_an_edge_is_taken_as_stored(server, orientation):
    """Extraction clamps a box at the edge instead of growing it there."""
    left = _make_picture(server, "edge-left.png")
    _add_face(server, left, [0, 100, 300, 400])
    # 1280 wide as shown once a quarter turn (EXIF 5-8) swaps the 1920x1280 file.
    turned = _make_picture(server, "edge-turned.png", orientation=orientation)
    _add_face(server, turned, [980, 100, 1280, 400])
    upright = _make_picture(server, "inside.png")
    _add_face(server, upright, [980, 100, 1280, 400])
    # A TIFF's stored size is already as shown: Pillow turns it on open.
    tiff = _make_picture(
        server,
        "edge-turned.tif",
        width=1280,
        height=1920,
        orientation=6,
        format="TIFF",
    )
    _add_face(server, tiff, [980, 100, 1280, 400])
    faces = server.vault.db.run_task(
        lambda s: fetch_main_face_mpx(s, [left, turned, upright, tiff])
    )
    assert faces[left] == pytest.approx(0.09)
    assert faces[turned] == pytest.approx(0.09)
    assert faces[tiff] == pytest.approx(0.09)
    assert faces[upright] == pytest.approx(0.09 / 1.25**2)


def test_face_box_changes_clear_the_stored_score(server):
    pic_id = _make_picture(server, "hook.png")

    # A sentinel (no box) says only "no faces": the score stands.
    def add_sentinel(session):
        session.add(Face(picture_id=pic_id, frame_index=0, face_index=-1, bbox=None))
        session.commit()

    server.vault.db.run_task(add_sentinel)
    assert _smart_score(server, pic_id) == 3.5

    _add_face(server, pic_id, [10, 10, 300, 300])
    assert _smart_score(server, pic_id) is None

    def first_face(session):
        return session.exec(
            select(Face).where(Face.picture_id == pic_id, Face.bbox_.is_not(None))
        ).one()

    def move(session):
        first_face(session).bbox = [10, 10, 600, 600]
        session.commit()

    _set_score(server, pic_id)
    server.vault.db.run_task(move)
    assert _smart_score(server, pic_id) is None

    def unrelated_edit(session):
        first_face(session).character_id = None
        first_face(session).model_pack = "buffalo_l"
        session.commit()

    _set_score(server, pic_id)
    server.vault.db.run_task(unrelated_edit)
    assert _smart_score(server, pic_id) == 3.5

    def delete(session):
        session.delete(first_face(session))
        session.commit()

    server.vault.db.run_task(delete)
    assert _smart_score(server, pic_id) is None


def test_a_score_computed_before_a_face_change_is_not_written(server):
    pic_id = _make_picture(server, "cas.png", score=None)
    before = server.vault.db.run_task(
        lambda s: SmartScoreTask._input_signature(s, [pic_id])
    )
    _add_face(server, pic_id, [0, 0, 400, 400])
    persisted = server.vault.db.run_task(
        SmartScoreTask._persist_scores, {pic_id: 4.0}, before
    )
    assert persisted == []
    assert _smart_score(server, pic_id) is None

    # Control: with no change in between, the same write goes through.
    before = server.vault.db.run_task(
        lambda s: SmartScoreTask._input_signature(s, [pic_id])
    )
    persisted = server.vault.db.run_task(
        SmartScoreTask._persist_scores, {pic_id: 4.0}, before
    )
    assert persisted == [pic_id]
    assert _smart_score(server, pic_id) == 4.0


def _measure_quality(session, *pic_ids):
    pics = [session.get(Picture, pic_id) for pic_id in pic_ids]
    QualityUtils(None).update_quality(
        session, pics, [Quality(sharpness=0.1) for _ in pics]
    )


def _measure_text(session, *pic_ids):
    TextScoreTask._persist_text_scores(session, [(pic_id, 0.9) for pic_id in pic_ids])


def _embed(session, *pic_ids):
    embeddings = [session.get(Picture, pic_id).image_embedding for pic_id in pic_ids]
    ImageEmbeddingTask._save_results(
        session, [(*pair, 2.0, None) for pair in zip(pic_ids, embeddings)]
    )


def _replace_embedding(session, pic_id):
    """The embedding moves alone: the aesthetic scorer gave no value."""
    embedding = np.random.rand(512).astype(np.float32).tobytes()
    ImageEmbeddingTask._save_results(session, [(pic_id, embedding, None, None)])


_METRIC_WRITERS = pytest.mark.parametrize(
    "write_metric", [_measure_quality, _measure_text, _embed, _replace_embedding]
)


@_METRIC_WRITERS
def test_a_metric_stored_after_the_score_clears_it(server, write_metric):
    pic_id = _make_picture(server, f"late{write_metric.__name__}.png")
    server.vault.db.run_task(write_metric, pic_id)
    assert _smart_score(server, pic_id) is None


@_METRIC_WRITERS
def test_a_score_computed_before_a_metric_was_stored_is_not_written(
    server, write_metric
):
    pic_id = _make_picture(server, f"cas{write_metric.__name__}.png", score=None)
    before = server.vault.db.run_task(
        lambda s: SmartScoreTask._input_signature(s, [pic_id])
    )
    server.vault.db.run_task(write_metric, pic_id)
    persisted = server.vault.db.run_task(
        SmartScoreTask._persist_scores, {pic_id: 4.0}, before
    )
    assert (persisted, _smart_score(server, pic_id)) == ([], None)


@pytest.mark.parametrize("write_metric", [_measure_quality, _measure_text, _embed])
def test_the_same_metric_stored_again_keeps_the_score(server, write_metric):
    """Two tasks can measure one picture. The second one moves no input."""
    pic_id = _make_picture(server, f"again{write_metric.__name__}.png")
    server.vault.db.run_task(write_metric, pic_id)
    _set_score(server, pic_id)
    before = server.vault.db.run_task(
        lambda s: SmartScoreTask._input_signature(s, [pic_id])
    )
    # The second batch also holds a picture that is measured for the first time.
    new_id = _make_picture(server, f"again{write_metric.__name__}-new.png")
    server.vault.db.run_task(write_metric, pic_id, new_id)
    assert (_smart_score(server, pic_id), _smart_score(server, new_id)) == (3.5, None)

    # A scorer that ran meanwhile still stores its result.
    persisted = server.vault.db.run_task(
        SmartScoreTask._persist_scores, {pic_id: 4.0}, before
    )
    assert persisted == [pic_id]


def test_a_metric_stored_while_the_scorer_reads_its_inputs_is_not_missed(
    server, monkeypatch
):
    pic_id = _make_picture(server, "midread.png", score=None)
    builtin_anchors = smart_score_task._load_builtin_anchors

    def measure_then_load():
        server.vault.db.run_task(_measure_text, pic_id)
        return builtin_anchors()

    # The scorer asks for these after it has read the picture.
    monkeypatch.setattr(smart_score_task, "_load_builtin_anchors", measure_then_load)
    SmartScoreTask(server.vault, [Picture(id=pic_id)])._run_task()
    assert _smart_score(server, pic_id) is None


def test_a_picture_loaded_in_the_session_sees_the_cleared_score(server):
    """The reset is a Core UPDATE; the hook must expire the in-session copy."""
    pic_id = _make_picture(server, "loaded.png")

    def add_face_to_loaded_picture(session):
        pic = session.get(Picture, pic_id)
        assert pic.smart_score == 3.5
        session.add(
            Face(picture_id=pic_id, frame_index=0, face_index=0, bbox=[1, 1, 99, 99])
        )
        session.flush()
        score = pic.smart_score
        session.commit()
        return score

    assert server.vault.db.run_task(add_face_to_loaded_picture) is None
