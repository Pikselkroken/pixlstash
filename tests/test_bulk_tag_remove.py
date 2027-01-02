"""Tests for the bulk tag add and remove and the tag summary (#3323).

In-memory DB. The API, undo and authz sides are in ``test_operation_log.py`` and
``test_picture_mutation_scope.py``, which already build a server.
"""

from datetime import datetime, timezone

from pixlstash.db_models import Picture, PictureSet, PictureSetMember, Tag
from pixlstash.db_models.tag_prediction import TagPrediction
from pixlstash.services.bulk_tag_remove_service import (
    add_tag_in_session,
    remove_tag_in_session,
    summarise_tags,
)
from sqlmodel import Session, SQLModel, create_engine, select


def _session() -> Session:
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    return Session(engine)


def _add(session: Session, n: int, tags: list[str]) -> int:
    pic = Picture(file_path=f"/{n}.jpg", pixel_sha=f"sha{n}", format="JPEG")
    session.add(pic)
    session.flush()
    for t in tags:
        session.add(Tag(picture_id=pic.id, tag=t))
    session.flush()
    return pic.id


def _tags(session: Session, pid: int) -> set[str]:
    return set(session.exec(select(Tag.tag).where(Tag.picture_id == pid)).all())


def _label(session: Session, pid: int, tag: str):
    row = session.exec(
        select(TagPrediction).where(
            TagPrediction.picture_id == pid, TagPrediction.tag == tag
        )
    ).first()
    return None if row is None else (row.label_state, row.label_source)


def _lock(session: Session, pid: int) -> None:
    locked = PictureSet(name="frozen", locked=True)
    session.add(locked)
    session.flush()
    session.add(PictureSetMember(set_id=locked.id, picture_id=pid))
    session.flush()


def test_removes_the_tag_from_every_picture_past_the_old_cap_and_records_a_neg():
    with _session() as s:
        ids = [_add(s, n, ["output", "portrait"]) for n in range(150)]
        s.commit()

        touched, skipped = remove_tag_in_session(s, ids, "output")
        s.commit()

        assert touched == sorted(ids)
        assert skipped == []
        for pid in ids:
            assert _tags(s, pid) == {"portrait"}
            assert _label(s, pid, "output") == ("NEG", "human")
            # Only the removed tag is adjudicated.
            assert _label(s, pid, "portrait") is None


def test_pictures_without_the_tag_are_neither_touched_nor_counted():
    with _session() as s:
        tagged = _add(s, 1, ["output"])
        untagged = _add(s, 2, ["portrait"])
        s.commit()

        touched, _ = remove_tag_in_session(s, [tagged, untagged], "output")
        s.commit()

        assert touched == [tagged]
        assert _tags(s, untagged) == {"portrait"}
        assert _label(s, untagged, "output") is None


def test_a_locked_picture_keeps_its_tag_and_is_reported():
    with _session() as s:
        free = _add(s, 1, ["output"])
        frozen = _add(s, 2, ["output"])
        _lock(s, frozen)
        s.commit()

        touched, skipped = remove_tag_in_session(s, [free, frozen], "output")
        s.commit()

        assert touched == [free]
        assert skipped == [frozen]
        assert _tags(s, frozen) == {"output"}
        assert _label(s, frozen, "output") is None


def test_summary_counts_every_picture_and_the_locked_ones_and_skips_sentinels():
    with _session() as s:
        ids = [_add(s, n, ["output"]) for n in range(250)]
        ids += [_add(s, 1000 + n, ["output", "night"]) for n in range(3)]
        sentinel = _add(s, 2000, ["__tag"])
        _lock(s, ids[-1])
        s.commit()

        summary = summarise_tags(s, [*ids, sentinel])

        assert [(t["tag"], t["count"], t["locked"]) for t in summary] == [
            ("output", 253, 1),
            ("night", 3, 1),
        ]
        # One spelling each, so the count over every spelling is the same.
        for t in summary:
            assert (t["any_spelling"], t["any_spelling_locked"]) == (
                t["count"],
                t["locked"],
            )


def test_summary_counts_a_picture_with_two_spellings_of_a_tag_once():
    with _session() as s:
        both = _add(s, 1, ["Cat", "cat"])
        old = _add(s, 2, ["Cat"])
        new = _add(s, 3, ["cat"])
        other = _add(s, 4, ["dog"])
        _lock(s, both)
        s.commit()

        summary = {t.pop("tag"): t for t in summarise_tags(s, [both, old, new, other])}

        for spelling in ("Cat", "cat"):
            assert summary[spelling] == {
                "count": 2,
                "locked": 1,
                "any_spelling": 3,
                "any_spelling_locked": 1,
            }
        assert summary["dog"]["any_spelling"] == 1


def test_removing_a_penalised_tag_recomputes_the_anomaly_uncertainty():
    with _session() as s:
        pid = _add(s, 1, ["malformed hand"])
        s.add(
            TagPrediction(
                picture_id=pid,
                tag="malformed hand",
                confidence=0.9,
                model_version="test-v1",
                predicted_at=datetime.now(timezone.utc),
            )
        )
        pic = s.get(Picture, pid)
        # Applied and predicted at 0.9: the stored disagreement is 1 - 0.9.
        pic.anomaly_tag_uncertainty = 0.1
        pic.smart_score = 3.5
        s.commit()

        remove_tag_in_session(s, [pid], "malformed hand")
        s.commit()
        s.refresh(pic)

        # No longer applied: the disagreement is the model's 0.9 itself.
        assert pic.anomaly_tag_uncertainty == 0.9
        # Its anomaly inputs moved, so the cached smart score is dropped.
        assert pic.smart_score is None


def _predict(session: Session, pid: int, tag: str, confidence: float) -> None:
    session.add(
        TagPrediction(
            picture_id=pid,
            tag=tag,
            confidence=confidence,
            model_version="test-v1",
            predicted_at=datetime.now(timezone.utc),
        )
    )


def test_adds_the_tag_to_every_picture_lacking_it_and_drops_the_sentinel():
    with _session() as s:
        ids = [_add(s, n, ["portrait", "__tag"]) for n in range(150)]
        carrier = _add(s, 1000, ["output"])
        _predict(s, ids[0], "output", 0.4)
        s.commit()

        touched, skipped = add_tag_in_session(s, [*ids, carrier], "output")
        s.commit()

        assert touched == sorted(ids)
        assert skipped == []
        for pid in ids:
            assert _tags(s, pid) == {"portrait", "output"}
        assert _tags(s, carrier) == {"output"}
        # A content tag is labelled only where the tagger predicted it.
        assert _label(s, ids[0], "output") == ("POS", "human")
        assert _label(s, ids[1], "output") is None


def test_a_locked_picture_does_not_gain_the_tag_and_is_reported():
    with _session() as s:
        free = _add(s, 1, ["portrait"])
        frozen = _add(s, 2, ["portrait"])
        _lock(s, frozen)
        s.commit()

        touched, skipped = add_tag_in_session(s, [free, frozen], "output")
        s.commit()

        assert touched == [free]
        assert skipped == [frozen]
        assert _tags(s, frozen) == {"portrait"}


def test_a_picture_holding_an_older_spelling_of_the_tag_does_not_gain_it_again():
    with _session() as s:
        # Stored before typed tags were normalised.
        legacy = _add(s, 1, ["UPPERx", "café"])
        fresh = _add(s, 2, ["portrait"])
        s.commit()

        touched, _ = add_tag_in_session(s, [legacy, fresh], "upperx")
        s.commit()
        assert touched == [fresh]
        assert _tags(s, legacy) == {"UPPERx", "café"}

        touched, _ = add_tag_in_session(s, [legacy, fresh], "café")
        s.commit()
        assert touched == [fresh]
        assert _tags(s, fresh) == {"portrait", "upperx", "café"}


def test_adding_a_tag_predicted_in_an_older_spelling_records_a_pos():
    with _session() as s:
        pid = _add(s, 1, ["portrait"])
        _predict(s, pid, "Raw Shots", 0.4)
        s.commit()

        add_tag_in_session(s, [pid], "raw shots")
        s.commit()

        assert _label(s, pid, "raw shots") == ("POS", "human")


def test_adding_a_penalised_tag_records_a_pos_and_recomputes_the_uncertainty():
    with _session() as s:
        pid = _add(s, 1, ["portrait"])
        _predict(s, pid, "malformed hand", 0.9)
        pic = s.get(Picture, pid)
        # Predicted at 0.9 but not applied: the disagreement is the 0.9 itself.
        pic.anomaly_tag_uncertainty = 0.9
        pic.smart_score = 3.5
        s.commit()

        add_tag_in_session(s, [pid], "malformed hand")
        s.commit()
        s.refresh(pic)

        assert _label(s, pid, "malformed hand") == ("POS", "human")
        # Applied and predicted at 0.9: the disagreement is 1 - 0.9.
        assert pic.anomaly_tag_uncertainty == 1 - 0.9
        assert pic.smart_score is None
