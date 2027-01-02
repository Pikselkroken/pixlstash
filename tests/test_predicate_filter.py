"""Unit tests for :class:`PredicateFilter`.

These run against a throwaway SQLite database (no Server needed): the predicate
compiler only relies on built-in SQLite features (``json_each``, ``LOWER``), so a bare
``SQLModel.metadata.create_all`` engine is enough.  Each test asserts the matching id
set for a field, that :meth:`PredicateFilter.matches` agrees with the set query for
every picture, and covers the documented tricky cases.
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi import HTTPException
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import event, func, or_
from sqlalchemy.pool import NullPool
from sqlmodel import Session, SQLModel, create_engine, select

# Importing the models registers them on SQLModel.metadata.
from pixlstash.db_models import (  # noqa: F401
    DedupGroup,
    DedupGroupMember,
    Face,
    Picture,
    PictureStack,
    Tag,
    TagPrediction,
)
from pixlstash.utils.query.predicate_filter import PredicateFilter, is_truthy_flag


@pytest.fixture
def session(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'predicate.db'}",
        echo=False,
        poolclass=NullPool,
    )

    @event.listens_for(engine, "connect")
    def _enable_fk(dbapi_connection, _record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        yield s


def _add_picture(session, **kwargs):
    kwargs.setdefault("file_path", f"pic_{id(kwargs)}.jpg")
    pic = Picture(**kwargs)
    session.add(pic)
    session.commit()
    session.refresh(pic)
    return pic


def _add_tag(session, picture_id, tag):
    session.add(Tag(picture_id=picture_id, tag=tag))
    session.commit()


def _add_prediction(session, picture_id, tag, confidence):
    session.add(
        TagPrediction(
            picture_id=picture_id,
            tag=tag,
            confidence=confidence,
            model_version="epoch-test",
        )
    )
    session.commit()


def _add_face(session, picture_id, face_index=0, character_id=None):
    session.add(
        Face(picture_id=picture_id, face_index=face_index, character_id=character_id)
    )
    session.commit()


def _matching_ids(session, flt: PredicateFilter) -> set[int]:
    stmt = flt.apply(select(Picture.id))
    return set(session.exec(stmt).all())


def _all_ids(session) -> list[int]:
    return list(session.exec(select(Picture.id)).all())


def _assert_matches_agrees(session, flt: PredicateFilter, expected: set[int]):
    """``matches()`` must agree with ``apply()`` for every picture in the DB."""
    via_set = _matching_ids(session, flt)
    assert via_set == expected
    for pid in _all_ids(session):
        assert flt.matches(session, pid) is (pid in expected)


# --------------------------------------------------------------------------- #
# Lifecycle flags
# --------------------------------------------------------------------------- #


def test_default_excludes_deleted(session):
    live = _add_picture(session, file_path="a.jpg")
    _add_picture(session, file_path="b.jpg", deleted=True)

    flt = PredicateFilter()
    _assert_matches_agrees(session, flt, {live.id})


def test_only_deleted(session):
    _add_picture(session, file_path="a.jpg")
    gone = _add_picture(session, file_path="b.jpg", deleted=True)

    flt = PredicateFilter(only_deleted=True)
    _assert_matches_agrees(session, flt, {gone.id})


def test_include_deleted(session):
    a = _add_picture(session, file_path="a.jpg")
    b = _add_picture(session, file_path="b.jpg", deleted=True)

    flt = PredicateFilter(include_deleted=True)
    _assert_matches_agrees(session, flt, {a.id, b.id})


def test_apply_deleted_filter_false_emits_no_deleted_clause(session):
    a = _add_picture(session, file_path="a.jpg")
    b = _add_picture(session, file_path="b.jpg", deleted=True)

    flt = PredicateFilter(apply_deleted_filter=False)
    _assert_matches_agrees(session, flt, {a.id, b.id})


def test_include_unimported_false_requires_imported_at(session):
    from datetime import datetime, timezone

    imported = _add_picture(
        session,
        file_path="a.jpg",
        imported_at=datetime(2020, 1, 1, tzinfo=timezone.utc),
    )
    _add_picture(session, file_path="b.jpg", imported_at=None)

    flt = PredicateFilter(include_unimported=False)
    _assert_matches_agrees(session, flt, {imported.id})


# --------------------------------------------------------------------------- #
# Scalar / bucket predicates
# --------------------------------------------------------------------------- #


def test_format_filter(session):
    png = _add_picture(session, file_path="a.png", format="PNG")
    _add_picture(session, file_path="b.jpg", format="JPEG")

    flt = PredicateFilter(format=["PNG"])
    _assert_matches_agrees(session, flt, {png.id})


def test_score_range(session):
    _add_picture(session, file_path="a.jpg", score=1)
    mid = _add_picture(session, file_path="b.jpg", score=5)
    _add_picture(session, file_path="c.jpg", score=9)

    flt = PredicateFilter(min_score=3, max_score=7)
    _assert_matches_agrees(session, flt, {mid.id})


def test_a_score_bound_past_64_bits_filters_without_overflowing(session):
    """The routes take any integer, but SQLite's INTEGER is 64-bit."""
    low = _add_picture(session, file_path="a.jpg", score=1)
    high = _add_picture(session, file_path="b.jpg", score=9)

    _assert_matches_agrees(session, PredicateFilter(min_score=2**63), set())
    _assert_matches_agrees(
        session,
        PredicateFilter(min_score=-(2**63) - 1, max_score=2**63),
        {low.id, high.id},
    )


def test_unscored_covers_null_and_zero(session):
    """Never-rated is both states, because both are reachable in production.

    A picture nobody touched keeps ``score IS NULL``; clicking the current star
    again writes a literal 0 that nothing normalises back. Narrowing the filter to
    either one alone hides half the pictures the user means.
    """
    never = _add_picture(session, file_path="never.jpg", score=None)
    cleared = _add_picture(session, file_path="cleared.jpg", score=0)
    _add_picture(session, file_path="one.jpg", score=1)
    _add_picture(session, file_path="five.jpg", score=5)

    flt = PredicateFilter(unscored=True)
    _assert_matches_agrees(session, flt, {never.id, cleared.id})


@pytest.mark.parametrize("count_only", [False, True])
@pytest.mark.parametrize("grid", [False, True])
def test_unscored_uses_partial_index(session, count_only, grid):
    # Keep bound parameters as the driver sees them. Inlining them for EXPLAIN
    # can make a partial index look usable when the actual query cannot use it.
    flt = PredicateFilter(unscored=True, include_unimported=grid)
    if count_only:
        stmt = flt.apply(select(func.count(Picture.id)))
    else:
        stmt = flt.apply(select(Picture.id)).order_by(
            Picture.created_at.desc(), Picture.id.desc()
        )
    if grid:
        stmt = stmt.where(or_(Picture.stack_id.is_(None), Picture.stack_position == 0))
    conn = session.connection()
    compiled = stmt.compile(dialect=conn.dialect)
    params = tuple(compiled.params[key] for key in compiled.positiontup)
    plan = conn.exec_driver_sql(f"EXPLAIN QUERY PLAN {compiled}", params).all()
    assert any("ix_picture_unscored" in row[3] for row in plan), plan


def test_unscored_off_by_default_filters_nothing(session):
    """The over-blocking direction: an unset flag must not touch the result."""
    never = _add_picture(session, file_path="never.jpg", score=None)
    cleared = _add_picture(session, file_path="cleared.jpg", score=0)
    rated = _add_picture(session, file_path="five.jpg", score=5)

    flt = PredicateFilter()
    _assert_matches_agrees(session, flt, {never.id, cleared.id, rated.id})


def test_score_range_still_excludes_the_unscored(session):
    """min/max drop NULL by SQL's semantics but treat 0 as a number, so they are
    not a substitute for ``unscored``: ``max_score=5`` keeps a cleared 0 in."""
    never = _add_picture(session, file_path="never.jpg", score=None)
    _add_picture(session, file_path="cleared.jpg", score=0)
    rated = _add_picture(session, file_path="three.jpg", score=3)

    _assert_matches_agrees(session, PredicateFilter(min_score=1), {rated.id})
    # max_score=5 is the "any rating" spelling the sidebar sends; NULL rows drop
    # out of it by SQL's NULL comparison, and score 0 is a real 0 <= 5 match.
    assert _matching_ids(session, PredicateFilter(max_score=5)) == {
        pid for pid in _all_ids(session) if pid != never.id
    }


def test_unscored_composes_with_another_predicate(session):
    """ANDed with the rest, not ORed: a wrapper bug here would leak every row."""
    match = _add_picture(session, file_path="m.png", format="PNG", score=0)
    _add_picture(session, file_path="wrong_format.jpg", format="JPEG", score=0)
    _add_picture(session, file_path="rated.png", format="PNG", score=4)

    flt = PredicateFilter(unscored=True, format=["PNG"])
    _assert_matches_agrees(session, flt, {match.id})


def test_unscored_with_a_range_adds_the_unrated_to_it(session):
    """The filter menu's "Score 3-4, include unscored": range OR unrated."""
    never = _add_picture(session, file_path="never.jpg", score=None)
    cleared = _add_picture(session, file_path="cleared.jpg", score=0)
    _add_picture(session, file_path="one.jpg", score=1)
    three = _add_picture(session, file_path="three.jpg", score=3)
    four = _add_picture(session, file_path="four.jpg", score=4)
    _add_picture(session, file_path="five.jpg", score=5)

    flt = PredicateFilter(min_score=3, max_score=4, unscored=True)
    _assert_matches_agrees(session, flt, {never.id, cleared.id, three.id, four.id})


def test_unscored_with_a_range_spanning_every_rating_is_everything(session):
    """Decided, not inherited: ``max_score=5`` (the sidebar's "any rating") or
    ``min_score=0`` beside ``unscored`` is "any rating or unrated", so no picture
    is left out. Under the old AND it was the score-0 pictures only."""
    never = _add_picture(session, file_path="never.jpg", score=None)
    cleared = _add_picture(session, file_path="cleared.jpg", score=0)
    three = _add_picture(session, file_path="three.jpg", score=3)
    five = _add_picture(session, file_path="five.jpg", score=5)
    everything = {never.id, cleared.id, three.id, five.id}

    _assert_matches_agrees(
        session, PredicateFilter(max_score=5, unscored=True), everything
    )
    _assert_matches_agrees(
        session, PredicateFilter(min_score=0, unscored=True), everything
    )


def test_smart_score_bucket_unscored(session):
    unscored = _add_picture(session, file_path="a.jpg", smart_score=None)
    _add_picture(session, file_path="b.jpg", smart_score=2.5)

    flt = PredicateFilter(smart_score_bucket="unscored")
    _assert_matches_agrees(session, flt, {unscored.id})


def test_smart_score_bucket_3_4_boundary(session):
    # 3-4 bucket is [3.0, 4.0): includes 3.0, excludes 4.0.
    low = _add_picture(session, file_path="lo.jpg", smart_score=2.99)
    at3 = _add_picture(session, file_path="at3.jpg", smart_score=3.0)
    mid = _add_picture(session, file_path="mid.jpg", smart_score=3.99)
    at4 = _add_picture(session, file_path="at4.jpg", smart_score=4.0)

    flt = PredicateFilter(smart_score_bucket="3-4")
    _assert_matches_agrees(session, flt, {at3.id, mid.id})
    assert low.id not in _matching_ids(session, flt)
    assert at4.id not in _matching_ids(session, flt)


def test_resolution_bucket_unknown(session):
    no_w = _add_picture(session, file_path="a.jpg", width=None, height=100)
    no_h = _add_picture(session, file_path="b.jpg", width=100, height=None)
    _add_picture(session, file_path="c.jpg", width=100, height=100)

    flt = PredicateFilter(resolution_bucket="unknown")
    _assert_matches_agrees(session, flt, {no_w.id, no_h.id})


def test_resolution_bucket_1_4mp(session):
    _add_picture(session, file_path="small.jpg", width=500, height=500)  # 0.25 MP
    one_mp = _add_picture(session, file_path="one.jpg", width=1000, height=1000)  # 1 MP
    _add_picture(session, file_path="big.jpg", width=3000, height=3000)  # 9 MP

    flt = PredicateFilter(resolution_bucket="1-4mp")
    _assert_matches_agrees(session, flt, {one_mp.id})


# --------------------------------------------------------------------------- #
# Tag / prediction predicates
# --------------------------------------------------------------------------- #


def test_tags_filter_requires_all_tags(session):
    a = _add_picture(session, file_path="a.jpg")
    b = _add_picture(session, file_path="b.jpg")
    _add_tag(session, a.id, "cat")
    _add_tag(session, a.id, "dog")
    _add_tag(session, b.id, "cat")

    flt = PredicateFilter(tags_filter=["cat", "dog"])
    _assert_matches_agrees(session, flt, {a.id})


def test_tags_rejected_filter(session):
    a = _add_picture(session, file_path="a.jpg")
    b = _add_picture(session, file_path="b.jpg")
    _add_tag(session, a.id, "cat")

    flt = PredicateFilter(tags_rejected_filter=["cat"])
    _assert_matches_agrees(session, flt, {b.id})


def test_hidden_tags_filter_is_case_insensitive(session):
    a = _add_picture(session, file_path="a.jpg")
    b = _add_picture(session, file_path="b.jpg")
    # Stored mixed-case; hidden filter passes lowercase and must still exclude.
    _add_tag(session, a.id, "NSFW")

    flt = PredicateFilter(hidden_tags_filter=["nsfw"])
    _assert_matches_agrees(session, flt, {b.id})


def test_confidence_above_standard(session):
    a = _add_picture(session, file_path="a.jpg")
    b = _add_picture(session, file_path="b.jpg")
    c = _add_picture(session, file_path="c.jpg")
    _add_prediction(session, a.id, "sunset", 0.9)  # predicted, not applied -> match
    _add_prediction(session, b.id, "sunset", 0.1)  # below threshold -> no match
    _add_prediction(session, c.id, "sunset", 0.9)
    _add_tag(session, c.id, "sunset")  # already applied -> excluded by NOT EXISTS tag

    flt = PredicateFilter(tags_confidence_above_filter=["sunset:0.5"])
    _assert_matches_agrees(session, flt, {a.id})


def test_confidence_above_zero_threshold_branch(session):
    """threshold <= 0.0 matches predicted-only OR applied-only (XOR-like)."""
    predicted_only = _add_picture(session, file_path="p.jpg")
    applied_only = _add_picture(session, file_path="ap.jpg")
    both = _add_picture(session, file_path="both.jpg")
    _add_picture(session, file_path="none.jpg")  # neither predicted nor applied

    _add_prediction(session, predicted_only.id, "sunset", 0.3)
    _add_tag(session, applied_only.id, "sunset")
    _add_prediction(session, both.id, "sunset", 0.3)
    _add_tag(session, both.id, "sunset")
    # neither: nothing

    flt = PredicateFilter(tags_confidence_above_filter=["sunset:0.0"])
    _assert_matches_agrees(session, flt, {predicted_only.id, applied_only.id})


def test_confidence_below(session):
    # below filter: a low-confidence prediction AND the tag is applied.
    a = _add_picture(session, file_path="a.jpg")
    b = _add_picture(session, file_path="b.jpg")
    _add_prediction(session, a.id, "sunset", 0.1)
    _add_tag(session, a.id, "sunset")
    _add_prediction(session, b.id, "sunset", 0.9)
    _add_tag(session, b.id, "sunset")

    flt = PredicateFilter(tags_confidence_below_filter=["sunset:0.5"])
    _assert_matches_agrees(session, flt, {a.id})


@pytest.mark.parametrize(
    ("field", "entry"),
    [
        ("tags_confidence_above_filter", "sunset"),
        ("tags_confidence_above_filter", "0.5"),
        ("tags_confidence_below_filter", "sunset:high"),
        ("tags_confidence_above_filter", "sunset:nan"),
        ("tags_confidence_above_filter", "sunset:-0.1"),
        ("tags_confidence_below_filter", "sunset:inf"),
        ("tags_confidence_below_filter", "sunset:1.5"),
    ],
)
def test_a_malformed_confidence_entry_is_a_422(field, entry):
    with pytest.raises(HTTPException) as caught:
        PredicateFilter(**{field: [entry]}).apply(select(Picture.id))
    assert caught.value.status_code == 422


def test_a_confidence_of_1_is_kept():
    """The range is inclusive at the top, as 0 is at the bottom."""
    PredicateFilter(tags_confidence_below_filter=["sunset:1"]).apply(select(Picture.id))


# --------------------------------------------------------------------------- #
# ComfyUI / face predicates
# --------------------------------------------------------------------------- #


def test_comfyui_models_filter_requires_all(session):
    a = _add_picture(
        session, file_path="a.jpg", comfyui_models=json.dumps(["m1", "m2"])
    )
    _add_picture(session, file_path="b.jpg", comfyui_models=json.dumps(["m1"]))

    flt = PredicateFilter(comfyui_models_filter=["m1", "m2"])
    _assert_matches_agrees(session, flt, {a.id})


def test_comfyui_loras_filter(session):
    a = _add_picture(session, file_path="a.jpg", comfyui_loras=json.dumps(["lora_x"]))
    _add_picture(session, file_path="b.jpg", comfyui_loras=json.dumps(["lora_y"]))

    flt = PredicateFilter(comfyui_loras_filter=["lora_x"])
    _assert_matches_agrees(session, flt, {a.id})


def _add_stack(session, stack_id):
    """A real ``picturestack`` row: the fixture runs with foreign keys ON, so a
    picture cannot carry a ``stack_id`` that does not exist."""
    stack = PictureStack(id=stack_id)
    session.add(stack)
    session.commit()
    return stack


def _add_dedup_group(session, picture_ids, *, signature, resolved):
    group = DedupGroup(
        signature=signature,
        tier="exact",
        confidence=1.0,
        member_count=len(picture_ids),
        resolved=resolved,
    )
    session.add(group)
    session.commit()
    session.refresh(group)
    for position, pid in enumerate(picture_ids):
        session.add(
            DedupGroupMember(group_id=group.id, picture_id=pid, position=position)
        )
    session.commit()
    return group


def test_face_filter(session):
    with_face = _add_picture(session, file_path="a.jpg")
    without_face = _add_picture(session, file_path="b.jpg")
    sentinel_only = _add_picture(session, file_path="c.jpg")
    _add_face(session, with_face.id, face_index=0)
    _add_face(session, sentinel_only.id, face_index=-1)  # -1 = "no face" sentinel

    with_flt = PredicateFilter(face_filter="with_face")
    _assert_matches_agrees(session, with_flt, {with_face.id})

    without_flt = PredicateFilter(face_filter="without_face")
    _assert_matches_agrees(session, without_flt, {without_face.id, sentinel_only.id})


# --------------------------------------------------------------------------- #
# Stack state
#
# The grid shipped this filter with no backend behind it: the frontend sent
# ``stack_state`` from 9b6aabc0 on, ``Picture.find`` swallowed it in the
# ``hasattr(cls, attr)`` fallthrough for unknown kwargs, and the grid returned
# every picture. These assert the predicate exists AND that it stops there;
# an over-broad "unresolved" would be just as wrong as no filter at all.
# --------------------------------------------------------------------------- #


def test_stack_state_stacked_and_unstacked(session):
    _add_stack(session, 7)
    leader = _add_picture(session, file_path="a.jpg", stack_id=7, stack_position=0)
    member = _add_picture(session, file_path="b.jpg", stack_id=7, stack_position=1)
    loose = _add_picture(session, file_path="c.jpg")

    # Every member of a stack, not only its leader: collapsing to one tile per
    # stack is the grid's job (``stack_leaders_only``), not the filter's.
    stacked = PredicateFilter(stack_state="stacked")
    _assert_matches_agrees(session, stacked, {leader.id, member.id})

    unstacked = PredicateFilter(stack_state="unstacked")
    _assert_matches_agrees(session, unstacked, {loose.id})


def test_stack_state_unresolved_is_group_membership_not_stack_membership(session):
    pending_a = _add_picture(session, file_path="a.jpg")
    pending_b = _add_picture(session, file_path="b.jpg")
    settled = _add_picture(session, file_path="c.jpg")
    untouched = _add_picture(session, file_path="d.jpg")

    _add_dedup_group(
        session, [pending_a.id, pending_b.id], signature="s1", resolved=False
    )
    _add_dedup_group(session, [settled.id], signature="s2", resolved=True)

    flt = PredicateFilter(stack_state="unresolved")
    _assert_matches_agrees(session, flt, {pending_a.id, pending_b.id})

    # Neither a ruled-on group nor a picture the detector never grouped counts as
    # waiting for a decision.
    assert flt.matches(session, settled.id) is False
    assert flt.matches(session, untouched.id) is False


def test_stack_state_unresolved_survives_a_second_resolved_group(session):
    # A picture can sit in more than one group. One unresolved group is enough
    # to keep it in the queue, so the predicate must be an EXISTS over the
    # picture's groups rather than a property of any single one.
    #
    # Both groups are seeded with TWO members, because that is the smallest
    # group the detector can produce and the predicate now requires a group to
    # still pose a decision (two live members) before it marks anything.
    pic = _add_picture(session, file_path="a.jpg")
    settled_partner = _add_picture(session, file_path="b.jpg")
    pending_partner = _add_picture(session, file_path="c.jpg")
    _add_dedup_group(
        session, [pic.id, settled_partner.id], signature="resolved-one", resolved=True
    )
    _add_dedup_group(
        session, [pic.id, pending_partner.id], signature="pending-one", resolved=False
    )

    _assert_matches_agrees(
        session,
        PredicateFilter(stack_state="unresolved"),
        {pic.id, pending_partner.id},
    )


def test_stack_state_unresolved_drops_a_group_thinned_by_the_scrapheap(session):
    """A scrapheaped partner must stop marking its survivor as unresolved.

    The group has already left the Duplicates queue and the sidebar badge the
    moment one of its two members is soft-deleted (``live_groups_filter``), so a
    grid that still called the survivor "unresolved" was quoting a decision that
    no longer exists. Both directions: the thinned group's survivor drops out,
    the intact group's members stay in.
    """
    thinned_survivor = _add_picture(session, file_path="a.jpg")
    scrapheaped = _add_picture(session, file_path="b.jpg", deleted=True)
    intact_a = _add_picture(session, file_path="c.jpg")
    intact_b = _add_picture(session, file_path="d.jpg")

    _add_dedup_group(
        session, [thinned_survivor.id, scrapheaped.id], signature="s1", resolved=False
    )
    _add_dedup_group(
        session, [intact_a.id, intact_b.id], signature="s2", resolved=False
    )

    flt = PredicateFilter(stack_state="unresolved")
    # `deleted` defaults to False on the filter, so the scrapheaped picture is
    # out of the listing anyway; the point is its SURVIVOR.
    _assert_matches_agrees(session, flt, {intact_a.id, intact_b.id})
    assert flt.matches(session, thinned_survivor.id) is False


def test_stack_state_absent_or_unrecognised_filters_nothing(session):
    # The positive direction of the bug: over-filtering is its own regression.
    # "All" is spelled as the absence of the param, and an unknown value must not
    # quietly empty the grid.
    _add_stack(session, 3)
    stacked = _add_picture(session, file_path="a.jpg", stack_id=3, stack_position=0)
    loose = _add_picture(session, file_path="b.jpg")
    everything = {stacked.id, loose.id}

    _assert_matches_agrees(session, PredicateFilter(), everything)
    _assert_matches_agrees(session, PredicateFilter(stack_state=None), everything)
    _assert_matches_agrees(session, PredicateFilter(stack_state="all"), everything)
    _assert_matches_agrees(session, PredicateFilter(stack_state="nonsense"), everything)


def test_stack_state_composes_with_another_predicate(session):
    # The compiler ANDs its predicates; a filter that ignored its neighbours
    # would widen the grid rather than narrow it.
    _add_stack(session, 1)
    keep = _add_picture(
        session, file_path="a.jpg", stack_id=1, stack_position=0, score=5
    )
    _add_picture(session, file_path="b.jpg", stack_id=1, stack_position=1, score=1)
    _add_picture(session, file_path="c.jpg", score=5)

    flt = PredicateFilter(stack_state="stacked", min_score=4)
    _assert_matches_agrees(session, flt, {keep.id})


# --------------------------------------------------------------------------- #
# File path / import source
# --------------------------------------------------------------------------- #


def test_file_path_prefix_children_only(session):
    direct = _add_picture(session, file_path="/ref/photos/a.jpg")
    _add_picture(session, file_path="/ref/photos/sub/b.jpg")  # sub-dir excluded
    _add_picture(session, file_path="/ref/photos2/c.jpg")  # sibling prefix excluded

    flt = PredicateFilter(file_path_prefix="/ref/photos")
    _assert_matches_agrees(session, flt, {direct.id})


def test_file_path_prefix_subtree(session):
    direct = _add_picture(session, file_path="/ref/photos/a.jpg")
    nested = _add_picture(session, file_path="/ref/photos/sub/b.jpg")
    _add_picture(session, file_path="/other/c.jpg")
    _add_picture(session, file_path="/ref/photos2/d.jpg")  # sibling prefix excluded

    flt = PredicateFilter(
        file_path_prefix="/ref/photos", file_path_prefix_children_only=False
    )
    _assert_matches_agrees(session, flt, {direct.id, nested.id})


def test_file_path_prefix_subtree_matches_an_underscore_literally(session):
    inside = _add_picture(session, file_path="/ref/ph_to/a.jpg")
    _add_picture(session, file_path="/ref/phXto/b.jpg")

    flt = PredicateFilter(
        file_path_prefix="/ref/ph_to", file_path_prefix_children_only=False
    )
    _assert_matches_agrees(session, flt, {inside.id})


def test_file_path_prefix_with_the_subtree_suffix_takes_sub_folders(session):
    # The Folders tree's click (#3830): a root-relative folder and everything
    # below it, even on the children-only default every listing uses.
    direct = _add_picture(session, file_path="Aphrodite/a.jpg")
    nested = _add_picture(session, file_path="Aphrodite/10_anime/b.jpg")
    # A row written by older code on Windows, `\` between its levels.
    windows = _add_picture(session, file_path="Aphrodite\\10_anime\\w\\e.jpg")
    _add_picture(session, file_path="Aphrodite2/c.jpg")  # sibling prefix excluded
    _add_picture(session, file_path="d.jpg")

    flt = PredicateFilter(file_path_prefix="Aphrodite/**")
    _assert_matches_agrees(session, flt, {direct.id, nested.id, windows.id})
    flt = PredicateFilter(file_path_prefix="Aphrodite/10_anime/**")
    _assert_matches_agrees(session, flt, {nested.id, windows.id})


def test_import_source_folder(session):
    a = _add_picture(session, file_path="a.jpg", import_source_folder="/inbox")
    _add_picture(session, file_path="b.jpg", import_source_folder="/elsewhere")

    flt = PredicateFilter(import_source_folder="/inbox")
    _assert_matches_agrees(session, flt, {a.id})


# --------------------------------------------------------------------------- #
# Combination
# --------------------------------------------------------------------------- #


def test_combined_predicates(session):
    match = _add_picture(session, file_path="m.png", format="PNG", score=5)
    _add_picture(session, file_path="wrong_format.jpg", format="JPEG", score=5)
    _add_picture(session, file_path="wrong_score.png", format="PNG", score=1)
    _add_tag(session, match.id, "keep")

    flt = PredicateFilter(format=["PNG"], min_score=3, tags_filter=["keep"])
    _assert_matches_agrees(session, flt, {match.id})


# --------------------------------------------------------------------------- #
# from_query_params parsing
# --------------------------------------------------------------------------- #


class _FakeRequest:
    def __init__(self, items):
        from starlette.datastructures import QueryParams

        self.query_params = QueryParams(items)


def test_from_query_params_full_vocabulary():
    req = _FakeRequest(
        [
            ("format", "PNG"),
            ("format", "JPEG"),
            ("min_score", "2"),
            ("max_score", "8"),
            ("unscored", "1"),
            ("smart_score_bucket", "3-4"),
            ("resolution_bucket", "1-4mp"),
            ("comfyui_model", "m1"),
            ("comfyui_lora", "l1"),
            ("tag", "cat"),
            ("tag", "dog"),
            ("rejected_tag", "blurry"),
            ("hidden_tag", "nsfw"),
            ("tag_confidence_above", "sunset:0.5"),
            ("tag_confidence_below", "noise:0.2"),
            ("face_filter", "with_face"),
            ("stack_state", "stacked"),
            ("file_path_prefix", "/ref/photos"),
            ("import_source_folder", "/inbox"),
        ]
    )
    flt = PredicateFilter.from_query_params(req)

    assert flt.format == ["PNG", "JPEG"]
    assert flt.min_score == 2
    assert flt.max_score == 8
    assert flt.unscored is True
    assert flt.smart_score_bucket == "3-4"
    assert flt.resolution_bucket == "1-4mp"
    assert flt.comfyui_models_filter == ["m1"]
    assert flt.comfyui_loras_filter == ["l1"]
    assert flt.tags_filter == ["cat", "dog"]
    assert flt.tags_rejected_filter == ["blurry"]
    assert flt.hidden_tags_filter == ["nsfw"]
    assert flt.tags_confidence_above_filter == ["sunset:0.5"]
    assert flt.tags_confidence_below_filter == ["noise:0.2"]
    assert flt.face_filter == "with_face"
    assert flt.stack_state == "stacked"
    assert flt.file_path_prefix == "/ref/photos"
    assert flt.import_source_folder == "/inbox"
    assert flt.file_path_prefix_children_only is True


@pytest.mark.parametrize(
    "item", [("tag_confidence_above", "sunset"), ("tag_confidence_below", "sunset:2")]
)
def test_from_query_params_refuses_a_malformed_tag_confidence(item):
    """Refused here, not by an export task that has already started."""
    with pytest.raises(HTTPException) as caught:
        PredicateFilter.from_query_params(_FakeRequest([item]))
    assert caught.value.status_code == 422


def test_from_query_params_empty_leaves_defaults():
    flt = PredicateFilter.from_query_params(_FakeRequest([]))
    assert flt.format is None
    assert flt.min_score is None
    assert flt.unscored is False
    assert flt.tags_filter is None
    assert flt.face_filter is None
    # Defaults describe the "live pictures" predicate.
    assert flt.apply_deleted_filter is True


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("1", True),
        ("true", True),
        ("True", True),
        ("t", True),
        ("y", True),
        ("0", False),
        ("false", False),
    ],
)
def test_from_query_params_unscored_flag_spellings(raw, expected):
    """``unscored=1`` is the contract; ``0``/``false`` must not switch it on."""
    flt = PredicateFilter.from_query_params(_FakeRequest([("unscored", raw)]))
    assert flt.unscored is expected


@pytest.mark.parametrize("raw", ["", "maybe"])
def test_from_query_params_refuses_a_flag_no_declared_bool_accepts(raw):
    with pytest.raises(HTTPException) as caught:
        PredicateFilter.from_query_params(_FakeRequest([("unscored", raw)]))
    assert caught.value.status_code == 422


@pytest.mark.parametrize(
    "raw",
    ["1", "0", "TRUE", "false", "t", "f", "Y", "n", "yes", "no", "on", "off"]
    + ["", " 1", "true ", "maybe", "2"],
)
def test_a_flag_reads_as_a_declared_bool_reads_it(raw):
    """The spellings a route's declared ``bool`` takes, and no others."""
    try:
        declared = TypeAdapter(bool).validate_python(raw)
    except ValidationError:
        with pytest.raises(HTTPException) as caught:
            is_truthy_flag(raw)
        assert caught.value.status_code == 422
    else:
        assert is_truthy_flag(raw) is declared


def test_from_query_params_children_only_override():
    flt = PredicateFilter.from_query_params(
        _FakeRequest([("file_path_prefix", "/x")]), children_only=False
    )
    assert flt.file_path_prefix == "/x"
    assert flt.file_path_prefix_children_only is False


def test_from_query_params_runs_against_db(session):
    """The parsed filter must compile and execute end-to-end."""
    a = _add_picture(session, file_path="a.png", format="PNG", score=5)
    _add_picture(session, file_path="b.jpg", format="JPEG", score=5)
    _add_tag(session, a.id, "keep")

    req = _FakeRequest([("format", "PNG"), ("min_score", "3"), ("tag", "keep")])
    flt = PredicateFilter.from_query_params(req)
    _assert_matches_agrees(session, flt, {a.id})


@pytest.mark.parametrize("param", ["min_score", "max_score"])
def test_from_query_params_malformed_score_raises_422_not_500(param):
    """A non-numeric min/max score is a client error (422), not an unhandled 500.

    Pre-fix, ``from_query_params`` ran a bare ``int(raw)`` so ``?min_score=abc``
    raised an unhandled ValueError and the route returned 500. It must raise an
    HTTPException with a 4xx status and a clear message instead.
    """
    req = _FakeRequest([(param, "abc")])
    with pytest.raises(HTTPException) as excinfo:
        PredicateFilter.from_query_params(req)
    assert excinfo.value.status_code == 422
    assert param in str(excinfo.value.detail)


def test_query_package_imports_first_in_a_fresh_interpreter():
    """``pixlstash.utils.query`` imports before anything else has.

    A subprocess, since this session has imported the package already.
    """
    proc = subprocess.run(
        [sys.executable, "-c", "import pixlstash.utils.query"],
        capture_output=True,
        text=True,
        cwd=str(Path(__file__).resolve().parents[1]),
        timeout=300,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
