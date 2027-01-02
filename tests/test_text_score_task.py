"""``TextScoreTask`` reads a smaller copy of a large picture, and still finds its text.

No ``Server`` here: the task needs only an image root and a writer to hand its
scores to.
"""

from types import SimpleNamespace

import pytest
from PIL import Image

from pixlstash.db_models.quality import Quality
from pixlstash.tasks.ocr_task import OCR_MIN_TEXT_SCORE
from pixlstash.tasks.text_score_task import TextScoreTask
from tests.test_ocr_text import _screenshot


class _FakeDb:
    def __init__(self, image_root):
        self.image_root = str(image_root)
        self.scores = {}

    def run_task(self, func, updates, **kwargs):
        self.scores.update(updates)
        return updates


def _score(tmp_path, image, **size):
    image.save(tmp_path / "picture.jpg", "JPEG", quality=92)
    width, height = image.size
    picture = SimpleNamespace(
        id=1, file_path="picture.jpg", **(size or {"width": width, "height": height})
    )
    db = _FakeDb(tmp_path)
    TextScoreTask(db, [picture]).run()
    return db.scores[1]


@pytest.fixture
def scored_shapes(monkeypatch):
    shapes = []
    monkeypatch.setattr(
        Quality,
        "_calculate_text_score",
        staticmethod(lambda image: shapes.append(image.shape) or 0.0),
    )
    return shapes


def test_a_large_photo_is_scored_on_a_smaller_copy(tmp_path, scored_shapes):
    _score(tmp_path, Image.new("RGB", (4000, 3000), (240, 240, 240)))
    assert scored_shapes == [(1440, 1920, 3)]


def test_a_picture_of_unknown_size_is_scored_whole(tmp_path, scored_shapes):
    photo = Image.new("RGB", (2400, 1800), (240, 240, 240))
    _score(tmp_path, photo, width=None, height=None)
    assert scored_shapes == [(1800, 2400, 3)]


@pytest.mark.parametrize(
    ("width", "height", "font_px"),
    [
        pytest.param(3840, 2160, 14, id="4k-screen"),
        pytest.param(1080, 20000, 30, id="long-page-capture"),
    ],
)
def test_text_on_a_large_screenshot_is_still_found(tmp_path, width, height, font_px):
    shot = Image.fromarray(_screenshot(width, height, font_px))
    assert _score(tmp_path, shot) >= OCR_MIN_TEXT_SCORE
