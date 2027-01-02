"""Tests for the bulk impossible-tags clear/restore service.

In-memory DB. Verifies that clearing removes exactly the filter-implied tags, records a
human NEG per removed tag (durable training signal), is no-face-gated, and that restore
(undo) re-adds the tags and resets the ledger.
"""

import pixlstash.db_models  # noqa: F401  (register all models for create_all)
from pixlstash.db_models import Face, Picture, Tag
from pixlstash.db_models.tag_prediction import TagPrediction
from pixlstash.services.impossible_tag_clear_service import (
    clear_in_session,
    restore_in_session,
)
from sqlalchemy import event
from sqlmodel import Session, SQLModel, create_engine, select


def _session() -> Session:
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    return Session(engine)


def _add(
    session: Session,
    path: str,
    *,
    real_face: bool,
    tags: list[str],
    description: str | None = None,
    human_tags: tuple[str, ...] = (),
) -> int:
    pic = Picture(
        file_path=path, pixel_sha=path, format="JPEG", description=description
    )
    session.add(pic)
    session.commit()
    session.refresh(pic)
    session.add(Face(picture_id=pic.id, face_index=0 if real_face else -1))
    for t in tags:
        session.add(
            Tag(picture_id=pic.id, tag=t, source="human" if t in human_tags else None)
        )
    session.commit()
    return pic.id


def _tags(session: Session, pid: int) -> set[str]:
    return set(session.exec(select(Tag.tag).where(Tag.picture_id == pid)).all())


def _ledger(session: Session, pid: int, tag: str):
    return session.exec(
        select(TagPrediction).where(
            TagPrediction.picture_id == pid, TagPrediction.tag == tag
        )
    ).first()


def test_clear_records_neg_and_is_no_face_gated_and_undo():
    with _session() as s:
        # p1: no face + "no humans" + person tags → no_humans strips ALL person tags.
        p1 = _add(
            s,
            "/1.jpg",
            real_face=False,
            tags=["no humans", "brown hair", "face"],
            human_tags=("brown hair",),
        )
        # p2: a REAL face → no-face-gated, nothing removed.
        p2 = _add(s, "/2.jpg", real_face=True, tags=["no humans", "face"])
        # p3: no face but no meta-tag and no face-requiring tag → nothing fires.
        p3 = _add(s, "/3.jpg", real_face=False, tags=["brown hair"])

        removed = clear_in_session(s, [p1, p2, p3], ["no_face", "no_humans"])
        removed_set = set(removed)

        # p1: no_humans wins → both person tags gone; meta-tag itself kept.
        assert removed_set == {(p1, "brown hair", "human"), (p1, "face", None)}
        assert _tags(s, p1) == {"no humans"}
        # p2 untouched (real face); p3 untouched (nothing implied).
        assert _tags(s, p2) == {"no humans", "face"}
        assert _tags(s, p3) == {"brown hair"}

        # A human NEG was recorded for each removed tag.
        for tag in ("brown hair", "face"):
            led = _ledger(s, p1, tag)
            assert led is not None and led.label_state == "NEG"
            assert led.label_source == "human"

        # Undo restores the tags and resets the ledger to UNKNOWN.
        restore_in_session(s, removed)
        assert _tags(s, p1) == {"no humans", "brown hair", "face"}
        # The person typed "brown hair", so Reset tags must still keep it.
        sources = dict(
            s.exec(select(Tag.tag, Tag.source).where(Tag.picture_id == p1)).all()
        )
        assert sources["brown hair"] == "human"
        assert sources["face"] is None
        for tag in ("brown hair", "face"):
            led = _ledger(s, p1, tag)
            assert led.label_state == "UNKNOWN"
            assert led.label_source is None


def test_no_face_filter_keeps_hair():
    with _session() as s:
        p = _add(s, "/x.jpg", real_face=False, tags=["brown hair", "face", "nose"])
        removed = clear_in_session(s, [p], ["no_face"])
        # only the face-requiring tags go; hair stays
        assert set(removed) == {(p, "face", None), (p, "nose", None)}
        assert _tags(s, p) == {"brown hair"}


def test_object_filter_strips_all_person_tags_via_caption():
    with _session() as s:
        # no face + object caption + person tags → object signal strips ALL person tags
        p_obj = _add(
            s,
            "/obj.jpg",
            real_face=False,
            tags=["brown hair", "face", "hand", "wooden"],
            description="a wooden wardrobe with a mirror",
        )
        # no face but a real-person caption → object signal must NOT fire
        p_person = _add(
            s,
            "/person.jpg",
            real_face=False,
            tags=["brown hair", "face"],
            description="a woman with long brown hair",
        )
        removed = clear_in_session(s, [p_obj, p_person], ["object"])
        assert set(removed) == {
            (p_obj, "brown hair", None),
            (p_obj, "face", None),
            (p_obj, "hand", None),
        }
        assert _tags(s, p_obj) == {"wooden"}  # the bottle keeps only its object tag
        assert _tags(s, p_person) == {"brown hair", "face"}  # real person untouched
        for tag in ("brown hair", "face", "hand"):
            led = _ledger(s, p_obj, tag)
            assert led is not None and led.label_state == "NEG"


def test_a_large_selection_is_not_flushed_picture_by_picture():
    """Each flush rebuilds metadata hashes with its own queries, so a flush per
    picture held the one database writer for minutes on a large selection."""
    with _session() as s:
        ids = [
            _add(s, f"/{n}.jpg", real_face=False, tags=["face", "nose", "sky"])
            for n in range(20)
        ]
        flushes = []
        event.listen(s, "after_flush", lambda *_args: flushes.append(1))

        removed = clear_in_session(s, ids, ["no_face"])
        assert len(removed) == 40
        assert len(flushes) < len(ids)
        assert _tags(s, ids[-1]) == {"sky"}
        assert _ledger(s, ids[-1], "nose").label_state == "NEG"

        flushes.clear()
        restore_in_session(s, removed)
        assert len(flushes) < len(ids)
        assert _tags(s, ids[-1]) == {"face", "nose", "sky"}
        assert _ledger(s, ids[-1], "nose").label_state == "UNKNOWN"


def test_a_tag_sent_twice_is_put_back_once_with_its_first_source():
    """The undo's rows come from the client. A second row for the same tag must
    not fail the whole undo on the one-row-per-tag rule."""
    with _session() as s:
        pid = _add(s, "/twice.jpg", real_face=False, tags=[])
        assert restore_in_session(s, [(pid, "nose", "human"), (pid, "nose", None)]) == [
            pid
        ]
        [tag] = s.exec(select(Tag).where(Tag.picture_id == pid, Tag.tag == "nose"))
        assert tag.source == "human"
