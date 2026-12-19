"""Fast tests for the Studio's 3D figure builder: geometry, the turn rule, the sideways nudge, the hair rules
and the depth guide. No model is loaded and anny is not needed, so these run in CI without the optional extra."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import pytest
from PIL import Image

from pixlstash.studio_figures import figures as F


def _cam(w: int = 400, h: int = 1000) -> F._Camera:
    return F._Camera(vp_x=w / 2, vp_y=100.0, f_px=1000.0, eye_m=1.5)


def _room(
    w: int = 400, h: int = 1000, floor_cols_from: int | None = None
) -> SimpleNamespace:
    """A synthetic room with the camera of _cam(): depth is the floor's distance on each row."""
    cam = _cam(w, h)
    rows = np.arange(h)[:, None] * np.ones((1, w))
    with np.errstate(divide="ignore"):
        depth = np.where(rows > cam.vp_y, cam.f_px * cam.eye_m / (rows - cam.vp_y), 1e3)
    floor = np.ones((h, w), bool)
    if floor_cols_from is not None:
        floor[:, :floor_cols_from] = False
    return SimpleNamespace(
        width=w, height=h, vp_x=cam.vp_x, vp_y=cam.vp_y, f_px=cam.f_px, eye_m=cam.eye_m,
        floor=floor, depth_m=depth.astype(np.float32), depth_rel=np.full((h, w), 40, np.float32),
        floor_a=0.5, floor_b=10.0, steps=[],
    )  # fmt: skip


def test_projection_puts_the_horizon_point_at_the_vanishing_point():
    cam = _cam()
    uv, depth = F._project(np.array([[0.0, 5.0, cam.eye_m]]), cam)
    assert uv[0] == pytest.approx([cam.vp_x, cam.vp_y])
    assert depth[0] == pytest.approx(5.0)


def test_floor_point_projects_back_to_the_same_pixel():
    cam = _cam()
    floor = F._floor_point(cam, col=300.0, row=400.0)
    assert floor == pytest.approx(
        [0.5, 5.0]
    )  # rows 300 below the horizon at f 1000 and eye 1.5 m: 5 m away
    uv, _ = F._project(np.array([[floor[0], floor[1], 0.0]]), cam)
    assert uv[0] == pytest.approx([300.0, 400.0])


@pytest.mark.parametrize(
    ("other", "expected_clamped"),
    [
        ((0.0, 4.0), 0.0),  # straight towards the camera
        ((1.0, 5.0), 35.0),  # far to the image right: clamped
        ((-1.0, 5.0), -35.0),  # far to the left: clamped
        ((0.364, 4.0), 20.0),  # about 20 degrees right: not clamped
    ],
)
def test_turn_rule_faces_the_other_person_and_clamps_to_35_degrees(
    other, expected_clamped
):
    full, turn = F._turn_towards(np.array([0.0, 5.0]), np.array(other))
    assert turn == pytest.approx(expected_clamped, abs=0.2)
    assert abs(turn) <= F.MAX_TURN_DEG
    assert abs(full) >= abs(turn) - 1e-9


def _ctx(room) -> dict:
    return dict(Z=room.depth_m.astype(np.float64), floor=room.floor, w=room.width, h=room.height, hip_z=1.0)  # fmt: skip


# A sole, a head and a low point: enough body for the spot checks.
_BODY = np.array([[0.0, 0.0, 0.0], [0.0, 0.0, 1.7], [0.0, 0.0, 0.5]])


def _with_furniture(room, cols: slice, metres: float = 5.0) -> None:
    """A piece of furniture over *cols*, *metres* away, above the floor."""
    room.depth_m[: 300 + 1, cols] = (
        metres  # rows above the 5 m floor row: the low point's rows
    )
    room.floor[: 300 + 1, cols] = False


def test_a_clipping_figure_is_nudged_sideways_to_the_nearest_free_spot():
    room = _room()
    # Furniture at 5 m beside the planned spot (X 0): columns 170 to 230 are X -0.15 to 0.15 m at 5 m.
    _with_furniture(room, slice(170, 231))
    cam, ctx = _cam(), _ctx(room)
    spot = np.array([0.0, 5.0])
    assert F._check_spot(_BODY, spot, ctx, cam)["clips"]
    found, check = F._nudge(_BODY, spot, ctx, cam, others=[])
    assert not check["clips"]
    assert found == pytest.approx(
        [0.2, 5.0]
    )  # sideways only; 0.1 m still clips; right is tried first


def test_a_nudge_never_goes_further_than_half_a_metre():
    room = _room()
    _with_furniture(room, slice(0, 400))  # furniture right across the room
    assert F._nudge(_BODY, np.array([0.0, 5.0]), _ctx(room), _cam(), others=[]) == (
        None,
        None,
    )


def test_a_nudge_never_puts_a_person_behind_another():
    room = _room()
    _with_furniture(room, slice(170, 231))
    cam, ctx = _cam(), _ctx(room)
    # Someone nearer the camera, to the right: 0.2 m right would put this person behind them.
    nearer = np.array([0.45, 3.0])
    assert F._behind(np.array([0.2, 5.0]), [nearer], cam)
    found, _ = F._nudge(_BODY, np.array([0.0, 5.0]), ctx, cam, others=[nearer])
    assert found == pytest.approx([-0.2, 5.0])
    # Someone further away is never in front.
    assert not F._behind(np.array([0.2, 5.0]), [np.array([0.2, 8.0])], cam)


def test_a_nudge_never_leaves_the_floor_or_hides_someone():
    room = _room(floor_cols_from=225)  # floor only from X 0.125 m at 5 m
    _with_furniture(room, slice(170, 231))
    cam, ctx = _cam(), _ctx(room)
    # Left is off the floor, so only the right is left.
    found, _ = F._nudge(_BODY, np.array([0.0, 5.0]), ctx, cam, others=[])
    assert found == pytest.approx([0.2, 5.0])
    # Someone further back on the right: standing at 0.2 m would hide them.
    further = np.array([0.4, 8.0])
    assert F._behind(further, [np.array([0.2, 5.0])], cam)
    assert F._nudge(_BODY, np.array([0.0, 5.0]), ctx, cam, others=[further]) == (
        None,
        None,
    )


def test_a_figure_that_covers_no_pixel_has_an_empty_box():
    room = _guide_room(depth_rel=np.full((200, 200), 10, np.float32))
    off_frame = _flat_figure()
    off_frame.verts = off_frame.verts + [100.0, 0.0, 0.0]  # 100 m to the right
    guide = F.depth_guide(room, [off_frame], size=(200, 200))
    assert guide.boxes == [[0.0, 0.0, 0.0, 0.0]] and not guide.masks[0].any()
    assert np.all(np.asarray(guide.image)[..., 0] == 10)


def test_two_people_planned_side_by_side_inside_each_other_are_pulled_apart():
    room = _room()  # no furniture anywhere
    cam, ctx = _cam(), _ctx(room)
    spot, other = np.array([0.0, 5.0]), np.array([0.25, 5.0])  # level, 0.25 m apart
    assert F._inside_someone(spot, [other])
    # Level with someone and overlapping across the picture counts as behind them.
    assert F._behind(spot, [other], cam)
    found, check = F._nudge(_BODY, spot, ctx, cam, others=[other])
    assert found == pytest.approx(
        [-0.3, 5.0]
    )  # the nearest spot clear of the other body
    assert not F._inside_someone(found, [other])


def test_a_spot_with_no_floor_under_it_is_reported():
    room = _room(
        floor_cols_from=10_000
    )  # no floor anywhere: on a stool, a shelf or a door
    check = F._check_spot(_BODY, np.array([0.0, 5.0]), _ctx(room), _cam())
    assert not check["on_floor"] and not check["clips"]


@pytest.mark.parametrize(
    ("hair", "kind", "side", "crown"),
    [
        (None, "short", 1.0, 2.0),  # no parse: the stated default
        (
            {"amount": 0.1, "side_cm": 3.0, "top_cm": 9.0, "below_cm": 2.0},
            "none",
            0.3,
            0.3,
        ),
        (
            {"amount": 0.5, "side_cm": 10.0, "top_cm": 20.0, "below_cm": 2.0},
            "short",
            6.0,
            8.0,
        ),  # both clipped
        (
            {"amount": 0.5, "side_cm": 1.0, "top_cm": 1.0, "below_cm": 9.5},
            "long",
            1.0,
            0.5,
        ),  # crown floor 0.5
        (
            {"amount": 0.5, "side_cm": 1.0, "top_cm": 6.0, "below_cm": 8.0},
            "short",
            1.0,
            1.5,
        ),  # 8 is not 'long'
    ],
)
def test_hair_style_rules(hair, kind, side, crown):
    style = F._hair_style(hair)
    assert style["kind"] == kind
    assert style["side_cm"] == pytest.approx(side)
    assert style["crown_cm"] == pytest.approx(crown)


def test_the_gender_vote_is_the_person_s_own_face_in_a_group_picture(
    monkeypatch, tmp_path: Path
):
    """Someone else's bigger face is on the left; the person's stored face box
    says theirs is the small one on the right."""
    path = tmp_path / "group.png"
    cv2.imwrite(str(path), np.zeros((600, 1000, 3), np.uint8))
    faces = [
        SimpleNamespace(bbox=np.array([100.0, 100.0, 300.0, 300.0]), sex="M", age=40),
        SimpleNamespace(bbox=np.array([800.0, 200.0, 860.0, 260.0]), sex="F", age=30),
    ]
    monkeypatch.setattr(F, "_face_app", lambda: SimpleNamespace(get=lambda im: faces))
    boxes = {path: [[768.0, 128.0, 896.0, 320.0]]}
    assert F._gender_votes([path], boxes) == [("f", 30)]
    assert F._gender_votes([path], {}) == [("m", 40)]
    # Their face was not detected (a box drawn by hand): no vote, not a neighbour's.
    assert F._gender_votes([path], {path: [[384.0, 384.0, 512.0, 512.0]]}) == []


def test_the_body_is_read_around_the_person_s_own_face_in_a_group_picture(
    monkeypatch, tmp_path: Path
):
    """Someone else in red fills the left of the picture; the person, in blue,
    stands on the right. Their keypoints and colours come from the area around
    their stored face box, not from the whole picture. The picture is stored on
    its side, as a camera's portrait is, and the box is where it is shown."""
    shown = np.zeros((600, 1000, 3), np.uint8)
    shown[:, :600] = (255, 0, 0)  # red, the bigger share of the picture
    shown[:, 600:] = (0, 0, 255)  # blue
    path = tmp_path / "group.png"
    exif = Image.Exif()
    exif[0x0112] = 6  # Orientation: turn 90 degrees clockwise to show
    Image.fromarray(shown).transpose(Image.Transpose.ROTATE_90).save(
        path, exif=exif.tobytes()
    )
    seen = []

    def pose(img, bboxes):
        seen.append(bboxes)
        return np.zeros((1, 17, 2)), np.zeros((1, 17))

    monkeypatch.setattr(F, "_pose_model", lambda: pose)
    monkeypatch.setattr(
        F, "_parse_clothes", lambda im: np.full(im.size[::-1], F.UPPER_CLASSES[0])
    )
    boxes = {path: [[768.0, 128.0, 896.0, 320.0]]}
    skel = F._skeleton(path, boxes[path])
    assert seen == [[[0, 0, 360, 568]]]  # x 640-1000, y 32-600
    colour, _, _ = F._read_reference({"group": path}, {"group": skel}, boxes)
    assert colour["upper"] == ((0, 0, 255), "rule")


def test_a_stored_face_box_outside_the_picture_reads_the_whole_picture():
    """A face box drawn by hand on a picture stored on its side is checked
    against its longer side, so it can lie past the picture as shown."""
    im = Image.new("RGB", (100, 200))
    assert F._own_area(im, [[150.0, 10.0, 160.0, 20.0]]).size == (100, 200)
    assert F._own_area(im, [[10.0, 250.0, 20.0, 260.0]]).size == (100, 200)


def test_unique_refs_drops_a_repeated_path_and_refuses_two_names_alike(tmp_path: Path):
    a = tmp_path / "a" / "ann_ref.png"
    b = tmp_path / "b" / "ann_ref.png"
    assert list(F._unique_refs([a, a, tmp_path / "c.png"])) == ["ann_ref", "c"]
    with pytest.raises(ValueError, match="both named"):
        F._unique_refs([a, b])


def _flat_figure(metres: float = 5.0) -> F.Figure:
    """A flat triangle *metres* in front of the camera, standing on the floor."""
    tri = np.array([[-1.0, metres, 0.0], [1.0, metres, 0.0], [0.0, metres, 2.0]])
    return F.Figure(name="A", verts=tri, tris=np.array([[0, 1, 2]]))


def _guide_room(**kw):
    room = _room(w=200, h=200)
    room.vp_x, room.vp_y, room.f_px = 100.0, 100.0, 100.0
    for k, v in kw.items():
        setattr(room, k, v)
    return room


def test_depth_guide_is_the_room_depth_outside_and_the_floor_line_inside_a_figure():
    room = _guide_room(depth_rel=np.full((200, 200), 10, np.float32))
    guide = F.depth_guide(room, [_flat_figure()], size=(200, 200))
    mask = guide.masks[0]
    assert mask.any()
    ys, xs = np.nonzero(mask)
    assert guide.boxes[0] == pytest.approx([xs.min() / 200, ys.min() / 200, (xs.max() + 1 - xs.min()) / 200,
                                            (ys.max() + 1 - ys.min()) / 200])  # fmt: skip
    arr = np.asarray(guide.image)[..., 0]
    # floor_a * f * eye / Z + floor_b at Z = 5 m: 25, already 15 lighter than the room's 10 but not 35.
    assert np.all(arr[mask] == 10 + F.NEAR_LEVELS)
    assert np.all(arr[~mask] == 10)  # outside the silhouette nothing is touched


def test_a_figure_already_lighter_than_the_room_keeps_its_floor_line_value():
    room = _guide_room(depth_rel=np.zeros((200, 200), np.float32), floor_b=60.0)
    guide = F.depth_guide(room, [_flat_figure()], size=(200, 200))
    arr = np.asarray(guide.image)[..., 0]
    assert np.all(arr[guide.masks[0]] == round(0.5 * 100.0 * 1.5 / 5.0 + 60.0))


def test_the_lift_is_measured_against_the_brighter_side():
    rel = np.full((200, 200), 10, np.float32)
    rel[:, 121:] = (
        100  # the room just right of the figure (columns 80 to 120) is much nearer
    )
    room = _guide_room(depth_rel=rel)
    guide = F.depth_guide(room, [_flat_figure()], size=(200, 200))
    arr = np.asarray(guide.image)[..., 0]
    assert np.median(arr[guide.masks[0]]) >= 100 + F.NEAR_LEVELS


_TRUSTED = [{"step": "1c room depth", "status": "rule"}]


def _furniture_in_front(room, cols: slice) -> None:
    room.depth_m = np.full((200, 200), 50.0, np.float32)
    room.depth_m[:, cols] = 3.0  # 3 m: in front of the figure at 5 m
    room.depth_rel = np.full((200, 200), 10, np.float32)
    room.depth_rel[:, cols] = 200


def test_furniture_in_front_stays_in_front_where_the_room_depth_is_trusted():
    room = _guide_room(steps=_TRUSTED)
    _furniture_in_front(room, slice(95, 106))
    guide = F.depth_guide(room, [_flat_figure()], size=(200, 200))
    arr = np.asarray(guide.image)[..., 0]
    mask = guide.masks[0]
    covered = mask.copy()
    covered[:, :95] = covered[:, 106:] = False
    assert covered.any() and np.all(arr[covered] == 200)
    assert np.all(arr[mask & ~covered] == 10 + F.NEAR_LEVELS)
    # Not trusted (the floor line was not fitted): the person is drawn over it.
    room.steps = [{"step": "1c room depth", "status": "failed"}]
    arr = np.asarray(F.depth_guide(room, [_flat_figure()], size=(200, 200)).image)[
        ..., 0
    ]
    assert np.all(arr[covered] == 10 + F.NEAR_LEVELS)


def test_a_person_furniture_would_hide_entirely_is_drawn_over_it():
    room = _guide_room(steps=_TRUSTED)
    _furniture_in_front(room, slice(0, 200))
    guide = F.depth_guide(room, [_flat_figure()], size=(200, 200))
    arr = np.asarray(guide.image)[..., 0]
    mask = guide.masks[0]
    # The room is 200 everywhere, so the person is lifted past it and shows.
    assert np.all(arr[mask] == min(255, 200 + F.NEAR_LEVELS))


def test_two_guides_with_different_cameras_do_not_share_state():
    tri = np.array([[-1.0, 5.0, 0.0], [1.0, 5.0, 0.0], [0.0, 5.0, 2.0]])
    fig = F.Figure(name="A", verts=tri, tris=np.array([[0, 1, 2]]))
    first = _room(w=200, h=200)
    first.vp_x, first.vp_y, first.f_px = 100.0, 100.0, 100.0
    before = np.asarray(F.depth_guide(first, [fig], size=(200, 200)).image).copy()
    other = _room(w=200, h=200)
    other.vp_x, other.vp_y, other.f_px = (
        60.0,
        80.0,
        300.0,
    )  # a different camera, built in between
    F.depth_guide(other, [fig], size=(200, 200))
    after = np.asarray(F.depth_guide(first, [fig], size=(200, 200)).image)
    assert np.array_equal(before, after)


def test_check_spot_reports_the_floor_and_depth_tests_with_their_names():
    room = _room()
    check = F._check_spot(_BODY, np.array([0.0, 5.0]), _ctx(room), _cam())
    assert {
        "in_frame",
        "sole_floor",
        "sole_depth",
        "inside",
        "front",
        "on_floor",
        "clips",
    } <= set(check)
    assert check["on_floor"] and not check["clips"]
    assert check["sole_floor"] == 1.0 and check["sole_depth"] == 1.0


def test_an_uncut_picture_s_coat_wins_over_a_cut_one():
    cut = {"picture": "a", "below_hips": 0.9, "cut_by_edge": True}
    whole = {"picture": "b", "below_hips": 0.4, "cut_by_edge": False}
    assert F._stronger_coat(None, 0.1, True)
    assert F._stronger_coat(cut, 0.4, False)  # shorter, but it shows the hem
    assert not F._stronger_coat(whole, 0.9, True)
    assert F._stronger_coat(whole, 0.5, False) and not F._stronger_coat(
        whole, 0.3, False
    )


def test_a_reference_stored_on_its_side_is_read_upright(monkeypatch, tmp_path: Path):
    """A camera's portrait, or one turned with Rotate, keeps its pixels on their
    side and an EXIF tag that turns them: 200 x 100 stored, 100 x 200 shown."""
    path = tmp_path / "turned.jpg"
    exif = Image.Exif()
    exif[0x0112] = 6  # Orientation: turn 90 degrees clockwise to show
    Image.new("RGB", (200, 100)).save(path, exif=exif.tobytes())
    seen = {}

    def pose(img, bboxes):
        seen["pose"] = (img.shape[:2], bboxes)
        return np.zeros((1, 17, 2)), np.zeros((1, 17))

    def parse(im):
        seen["parse"] = im.size
        return np.zeros(im.size[::-1], int)

    monkeypatch.setattr(F, "_pose_model", lambda: pose)
    monkeypatch.setattr(F, "_parse_clothes", parse)
    F._read_reference({"a": path}, {"a": F._skeleton(path, None)}, {})
    assert seen["pose"] == ((200, 100), [[0, 0, 100, 200]])
    assert seen["parse"] == (100, 200)
