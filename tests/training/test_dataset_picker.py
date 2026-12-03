"""The character training-set picker, on synthetic candidates (no server)."""

import numpy as np

from pixlstash.training import dataset_picker as dp
from pixlstash.training.dataset_picker import Candidate, rank


def _emb(seed):
    rng = np.random.default_rng(seed)
    return rng.standard_normal(16).astype(np.float32)


def _cand(pid, **kw):
    kw.setdefault("rating", 4)
    kw.setdefault("smart_score", 3.0)
    kw.setdefault("likeness", 0.8)
    kw.setdefault("tags", ("portrait",))
    return Candidate(picture_id=pid, **kw)


def _ids(ranking):
    return [p.picture_id for p in ranking.picks]


def _library(n=40):
    framings = ("close-up", "portrait", "upper body", "full body")
    faces = ("smile", "open mouth", "closed eyes", "")
    return [
        _cand(
            i,
            rating=(i * 7) % 6,
            smart_score=(i * 13) % 50 / 10,
            likeness=0.5 + (i * 11) % 40 / 100,
            tags=(framings[i % 4], faces[(i // 4) % 4]),
            embedding=_emb(i),
        )
        for i in range(1, n + 1)
    ]


def test_a_shorter_ranking_is_a_prefix_of_a_longer_one(monkeypatch):
    lib = _library()
    monkeypatch.setattr(dp, "MAX_PICKS", 20)
    top20 = _ids(rank(lib)["stills"])
    monkeypatch.setattr(dp, "MAX_PICKS", 15)
    top15 = _ids(rank(lib)["stills"])
    assert len(top20) == 20 and len(top15) == 15
    assert top15 == top20[:15]


def test_an_uncovered_framing_beats_a_slightly_better_repeat():
    same = _emb(1)
    lib = [
        _cand(1, rating=5, tags=("portrait",), embedding=same),
        _cand(2, rating=5, likeness=0.79, tags=("portrait",), embedding=same),
        _cand(3, rating=5, likeness=0.70, tags=("full body",), embedding=same),
    ]
    assert _ids(rank(lib)["stills"])[:2] == [1, 3]


def test_a_missing_framing_beats_any_better_repeat():
    # The only close-up is the weakest picture that passed; it still comes
    # second, before every better upper-body repeat.
    lib = [_cand(i, rating=5, face_room=2.5) for i in range(1, 6)]
    lib.append(_cand(6, rating=3, likeness=0.35, face_room=1.2))
    assert _ids(rank(lib)["stills"])[:2] == [1, 6]


def test_each_exclusion_sets_aside_and_its_toggle_lets_back_in():
    lib = [
        _cand(1, rating=5),
        _cand(2, face_count_max=2),
        _cand(3, rating=2),
        _cand(4, rating=0, smart_score=dp.SCORE_FLOOR - 0.5),
        _cand(5, likeness=dp.LIKENESS_FLOOR - 0.05),
        _cand(6, likeness=None),
        _cand(7, rating=4),
        _cand(8, rating=3),
    ]
    pairs = [(7, 8)]
    out = rank(lib, pairs)["stills"]
    assert sorted(_ids(out)) == [1, 7]
    assert out.excluded == {
        "other_people": 1,
        "near_duplicates": 1,
        "low_quality": 2,
        "low_likeness": 2,
    }
    assert out.would_add == {
        "other_people": 1,
        "near_duplicates": 1,
        "low_quality": 2,
        "low_likeness": 2,
    }
    for reason, back in (
        ("other_people", {2}),
        ("near_duplicates", {8}),
        ("low_quality", {3, 4}),
        ("low_likeness", {5, 6}),
    ):
        wider = rank(lib, pairs, include={reason: True})["stills"]
        assert set(_ids(wider)) == {1, 7} | back, reason
        assert wider.would_add[reason] == 0


def test_would_add_counts_only_what_that_toggle_alone_lets_in():
    # Picture 2 fails two filters, so neither toggle alone lets it in.
    lib = [_cand(1), _cand(2, face_count_max=3, rating=1), _cand(3, rating=1)]
    out = rank(lib)["stills"]
    assert out.excluded["other_people"] == 1 and out.excluded["low_quality"] == 2
    assert out.would_add["other_people"] == 0
    assert out.would_add["low_quality"] == 1


def test_the_floors_move_what_is_set_aside():
    lib = [
        _cand(1, rating=5),
        _cand(2, rating=3),
        _cand(3, rating=0, smart_score=3.4),
        _cand(4, rating=0, smart_score=None),
        _cand(5, likeness=0.5),
        _cand(6, likeness=None),
    ]
    assert sorted(_ids(rank(lib)["stills"])) == [1, 2, 3, 4, 5]
    # The rating where there is one, the smart score where not; a picture
    # with neither has no score to fail.
    out = rank(lib, min_score=3.5)["stills"]
    assert sorted(_ids(out)) == [1, 4, 5] and out.excluded["low_quality"] == 2
    assert out.would_add["low_quality"] == 2
    out = rank(lib, min_likeness=0.6)["stills"]
    assert sorted(_ids(out)) == [1, 2, 3, 4] and out.excluded["low_likeness"] == 2
    # At 0 the likeness floor is off, a picture with no likeness included.
    out = rank(lib, min_likeness=0.0, min_score=1.0)["stills"]
    assert len(out.picks) == 6 and out.excluded["low_likeness"] == 0


def test_floor_limits_are_the_best_values_rounded_down_to_a_step():
    lib = [
        _cand(1, rating=0, smart_score=4.3, likeness=0.579),
        _cand(2, rating=4, smart_score=4.9, likeness=None),
        _cand(3, rating=0, smart_score=None, likeness=0.2),
    ]
    # Picture 2's score is its rating, not its better smart score.
    assert dp.floor_limits(lib) == {"min_likeness": 57, "min_score": 4.0}
    at_limit = rank(lib, min_likeness=0.57, min_score=1.0)["stills"]
    assert _ids(at_limit) == [1]
    assert dp.floor_limits([_cand(1, rating=0, smart_score=None)])["min_score"] == 5.0
    assert dp.floor_limits([]) == {"min_likeness": 0, "min_score": 5.0}
    # What each position would leave: picture 2 has no likeness (0), picture 3
    # no score, so no score floor sets it aside; 4.3 and 4 both fall at 4.5.
    kept = dp.floor_kept(lib)
    assert len(kept["min_likeness"]) == 101 and len(kept["min_score"]) == 9
    assert [kept["min_likeness"][n] for n in (0, 1, 20, 21, 57, 58)] == [
        3,
        2,
        2,
        1,
        1,
        0,
    ]
    assert kept["min_score"] == [3, 3, 3, 3, 3, 3, 3, 1, 1]
    # A floor at its limit still leaves a picture; one step on, none.
    assert kept["min_likeness"][dp.floor_limits(lib)["min_likeness"]] == 1
    # Every whole step is its own limit, 0.29 (28.999... as a product) too,
    # and the picture still passes there.
    for n in range(101):
        one = [_cand(1, likeness=n / 100)]
        assert dp.floor_limits(one)["min_likeness"] == n
        assert _ids(rank(one, min_likeness=n / 100, min_score=1.0)["stills"]) == [1]


def test_variety_counts_as_much_as_its_importance_says():
    # One portrait already picked. The full body fills a framing gap; the
    # other portrait is 1.5x (then 1.7x) its value and fills none.
    same = _emb(1)

    def second(variety, repeat_likeness):
        lib = [
            _cand(1, likeness=0.9, tags=("portrait",), embedding=same),
            _cand(2, likeness=repeat_likeness, tags=("portrait",), embedding=same),
            _cand(3, likeness=0.4, tags=("full body",), embedding=same),
        ]
        # Expression never differs here; keep it out of the gain.
        return _ids(
            rank(lib, variety={"framing": variety, "expression": "unimportant"})[
                "stills"
            ]
        )[1]

    assert second("important", 0.8) == 3
    assert second("somewhat", 0.6) == 3  # 1.5x better: within the 60%
    assert second("somewhat", 0.68) == 2  # 1.7x better: the repeat wins
    assert second("unimportant", 0.6) == 2


def test_a_near_duplicate_group_keeps_its_best_member():
    lib = [_cand(1, rating=3), _cand(2, rating=5), _cand(3, rating=4)]
    out = rank(lib, [(1, 2), (2, 3)])["stills"]
    assert _ids(out) == [2]


def test_references_take_five_stars_then_four_then_smart_score():
    vec = _emb(0).tobytes()
    faces = [
        (10, 1, 0, 9.0, vec),
        (11, 2, 4, 1.0, vec),
        (12, 3, 5, 0.5, vec),
        (13, 4, 0, 4.0, vec),
        (14, 3, 5, 0.5, vec),  # a second face on picture 3
        (15, 5, 5, 3.0, None),  # no features
    ]
    refs = dp.pick_references(faces)
    assert [r[0] for r in refs] == [12, 11, 10, 13]


def test_a_reference_face_does_not_score_itself():
    axes = np.eye(3, dtype=np.float32)
    refs = [(i + 1, axes[i].tobytes()) for i in range(3)]
    scores = dp.face_likeness(refs, refs + [(4, axes[0].tobytes())])
    # Against itself face 1 would score as face 4 does; against the others, 0.
    assert scores[4] > 0.9
    assert scores[1] < 0.1


def test_tags_are_case_folded():
    c = Candidate(picture_id=1, tags=("Full Body", " SMILE "))
    assert c.framing == "full body"
    assert c.expressions == ("smile",)


def test_a_picture_is_framed_by_the_room_below_its_face():
    # Stored-box face heights from the face's top to the frame's bottom.
    for room, label in (
        (1.0, "close-up"),
        (1.9, "portrait"),  # chest-up
        (2.5, "upper body"),  # waist-up
        (3.3, "upper body"),  # thigh-up
        (5.0, "full body"),  # a standing figure
    ):
        assert Candidate(picture_id=1, face_room=room).framing == label, room
    assert Candidate(picture_id=1).framing is None
    assert Candidate(picture_id=1).expressions == ("neutral",)
    # Teeth showing is an open mouth, beside the smile it often comes with.
    assert Candidate(picture_id=1, tags=("teeth",)).expressions == ("open mouth",)
    assert Candidate(picture_id=1, tags=("Smile", "Teeth")).expressions == (
        "smile",
        "open mouth",
    )


def test_face_room_measures_the_picture_as_shown():
    box = (10, 20, 50, 60)  # 40 rows tall, top at row 20
    assert dp.face_room(box, 200, 100, None, None) == 2.0
    # A quarter turn: the 200-wide file is shown 200 tall.
    for turned in (5, 6, 7, 8):
        assert dp.face_room(box, 200, 100, turned, "JPEG") == 4.5, turned
    assert dp.face_room(box, 200, 100, 3, "JPEG") == 2.0
    # A TIFF's stored size is already as shown: Pillow turns it on open.
    assert dp.face_room(box, 100, 200, 6, "TIFF") == 4.5
    # A box above the frame's top counts from the top.
    assert dp.face_room((10, -20, 50, 20), 200, 100, None, None) == 2.5
    assert dp.face_room(box, 200, None, None, None) is None
    assert dp.face_room((10, 60, 50, 60), 200, 100, None, None) is None


def test_a_face_box_outranks_a_framing_tag():
    # The tagger calls a waist-up shot a close-up; the face box says otherwise.
    c = Candidate(picture_id=1, tags=("close-up",), face_room=2.5)
    assert c.framing == "upper body"
    assert Candidate(picture_id=1, tags=("close-up",)).framing == "close-up"


def test_a_caption_that_never_mentions_smiling_vetoes_a_smile_tag():
    serious = "An elderly man with a serious expression on his face."
    assert Candidate(
        picture_id=1, tags=("smile", "open mouth"), description=serious
    ).expressions == ("open mouth",)
    assert Candidate(
        picture_id=2, tags=("smile",), description=serious
    ).expressions == ("neutral",)
    for caption in (
        "He has a big smile on his face.",
        "She is Smiling.",
        "A wide grin.",
        "They are laughing.",
        None,
        " ",
    ):
        c = Candidate(picture_id=3, tags=("smile",), description=caption)
        assert c.expressions == ("smile",), caption


def test_stills_and_clips_rank_separately():
    lib = [_cand(1), _cand(2, is_clip=True), _cand(3, is_clip=True)]
    out = rank(lib, [(1, 2)])
    assert _ids(out["stills"]) == [1]
    assert sorted(_ids(out["clips"])) == [2, 3]
    assert out["clips"].excluded["near_duplicates"] == 0


def test_available_counts_the_passing_pool_by_label():
    lib = [
        _cand(1, tags=("close-up", "smile")),
        _cand(2, tags=("close-up",)),
        _cand(3, tags=("full body",), face_count_max=2),
    ]
    out = rank(lib)["stills"]
    assert out.available["framing"]["close-up"] == 2
    assert out.available["framing"]["full body"] == 0
    assert out.available["expression"] == {
        "smile": 1,
        "neutral": 1,
        "open mouth": 0,
        "closed eyes": 0,
    }


def test_targets_scale_with_the_set_and_never_drop_below_one():
    assert dp.target("framing", "close-up", 15) == 3
    assert dp.target("framing", "full body", 15) == 2
    assert dp.target("expression", "closed eyes", 15) == 1
    assert dp.target("expression", "closed eyes", 5) == 1
    assert dp.target("framing", "close-up", 30) == 6


def test_a_stack_is_set_aside_when_any_member_is():
    # A set takes a whole stack, so the clean member cannot pass alone.
    lib = [
        _cand(1, rating=5, stack_id=9),
        _cand(2, face_count_max=2, stack_id=9),
        _cand(3, rating=4),
    ]
    out = rank(lib, [(1, 2)])["stills"]
    assert _ids(out) == [3]
    assert out.excluded["other_people"] == 2
    assert out.would_add["other_people"] == 1


def test_a_lone_reference_keeps_a_likeness():
    vec = _emb(1).tobytes()
    assert dp.face_likeness([(1, vec)], [(1, vec)])[1] > 0.9


def test_variety_still_counts_when_the_best_pick_has_no_embedding():
    near, far = _emb(1), -_emb(1)
    lib = [
        _cand(1, rating=5, likeness=0.9, embedding=None),
        _cand(2, embedding=near),
        _cand(3, embedding=near),
        _cand(4, likeness=0.75, embedding=far),
    ]
    # 2 is picked second (lowest id among equals); 4, far from it, beats 3.
    assert _ids(rank(lib)["stills"])[:3] == [1, 2, 4]


def test_embeddings_of_another_size_are_skipped_not_fatal():
    lib = [
        _cand(1, rating=5, embedding=_emb(1)),
        _cand(2, embedding=np.ones(8, dtype=np.float32)),
    ]
    assert _ids(rank(lib)["stills"]) == [1, 2]


def test_a_stack_reason_reaches_across_stills_and_clips():
    # The clip drags the still in when the set is filled, and the reverse.
    lib = [
        _cand(1, rating=5, stack_id=9),
        _cand(2, is_clip=True, face_count_max=2, stack_id=9),
        _cand(3, rating=4),
    ]
    out = rank(lib)
    assert _ids(out["stills"]) == [3]
    assert out["stills"].excluded["other_people"] == 1
    assert _ids(out["clips"]) == []


def _identity_faces():
    """Faces of two people: A rated 5 stars, B unrated. Rows as the route gives."""
    rng = np.random.default_rng(11)
    a, b = rng.standard_normal(64), rng.standard_normal(64)

    def face(fid, pid, person, rating, spread=0.4):
        vec = (person + rng.standard_normal(64) * spread).astype(np.float32)
        return (fid, pid, rating, 3.0, vec.tobytes())

    faces = [face(100 + i, i, a, 5) for i in range(1, 7)]
    faces += [face(200 + i, 10 + i, b, None) for i in range(1, 7)]
    # B's most typical face: the identity itself.
    faces.append((300, 30, None, 3.0, b.astype(np.float32).tobytes()))
    return faces, a, b


def test_a_reference_cluster_gives_its_most_central_faces_over_five_stars():
    faces, _a, _b = _identity_faces()
    cluster = {11, 12, 13, 14, 15, 16, 30}
    refs = dp.pick_references(faces, cluster)
    assert {r[1] for r in refs} == cluster
    assert refs[0][1] == 30
    # Without one, the 5-star pictures of A lead as before.
    assert {r[1] for r in dp.pick_references(faces)[:6]} == {1, 2, 3, 4, 5, 6}
    # A cluster none of whose pictures has a face falls back too.
    assert dp.pick_references(faces, {999}) == dp.pick_references(faces)


def test_the_floor_measures_against_the_chosen_identity():
    faces, _a, b = _identity_faces()
    cluster = {11, 12, 13, 14, 15}
    refs = dp.pick_references(faces, cluster)
    rng = np.random.default_rng(5)
    good_profile = (b + rng.standard_normal(64) * 0.5).astype(np.float32)
    scores = dp.face_likeness(
        [(r[0], r[4]) for r in refs],
        [(f[0], f[4]) for f in faces] + [(400, good_profile.tobytes())],
    )
    # The other identity falls under the default floor; a good picture of the
    # chosen one outside the cluster still clears it.
    assert all(scores[100 + i] < dp.LIKENESS_FLOOR for i in range(1, 7))
    assert scores[400] > dp.LIKENESS_FLOOR


def test_a_reference_picture_counts_by_its_lowest_usable_face():
    """As the cluster view does: the order rows arrive in does not decide it."""
    faces, _a, b = _identity_faces()
    good = b.astype(np.float32).tobytes()
    flat = np.zeros(64, dtype=np.float32).tobytes()
    other = (-b).astype(np.float32).tobytes()
    # Picture 40 carries the person three times, listed out of id order: a
    # directionless face (the lowest id), then a later face, then the usable
    # face with the lower id of the two.
    faces += [
        (503, 40, None, 3.0, other),
        (501, 40, None, 3.0, flat),
        (502, 40, None, 3.0, good),
    ]
    refs = dp.pick_references(faces, {40})
    assert [r[0] for r in refs] == [502]
