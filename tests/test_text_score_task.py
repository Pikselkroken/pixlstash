"""``TextScoreTask`` scores a picture at the size its thresholds were set for.

No ``Server`` here: the task needs only an image root and a writer to hand its
scores to.
"""

from types import SimpleNamespace

from PIL import Image

from pixlstash.db_models.quality import Quality
from pixlstash.tasks.text_score_task import TextScoreTask


class _FakeDb:
    def __init__(self, image_root):
        self.image_root = str(image_root)

    def run_task(self, func, *args, **kwargs):
        return []


def test_a_large_photo_is_scored_at_512_px(tmp_path, monkeypatch):
    Image.new("RGB", (2048, 1536), (240, 240, 240)).save(tmp_path / "big.jpg", "JPEG")
    shapes = []
    monkeypatch.setattr(
        Quality,
        "_calculate_text_score",
        staticmethod(lambda image: shapes.append(image.shape) or 0.0),
    )
    picture = SimpleNamespace(id=1, file_path="big.jpg")

    TextScoreTask(_FakeDb(tmp_path), [picture]).run()

    assert shapes == [(384, 512, 3)]
