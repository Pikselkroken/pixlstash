"""Fast tests for the Studio's 3D figure builder: geometry, the turn rule, the clear-spot search, the hair rules
and the depth guide. No model is loaded and anny is not needed, so these run in CI without the optional extra."""

from __future__ import annotations

import math
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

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


def test_nearest_clear_takes_the_nearest_clear_spot_not_the_spot_itself():
    room = _room(
        floor_cols_from=250
    )  # only floor from column 250 on: a sole at X >= 0.25 m is on the floor
    cam = _cam()
    vb = np.array(
        [[0.0, 0.0, 0.0], [0.0, 0.0, 1.7], [0.0, 0.0, 0.5]]
    )  # sole, head, a low point
    ctx = dict(Z=room.depth_m.astype(np.float64), floor=room.floor, w=room.width, h=room.height,
               taken=[], hip_z=1.0)  # fmt: skip
    spot = np.array([0.0, 5.0])
    assert not F._check_spot(vb, spot, ctx, cam)["clear"]
    found, check = F._nearest_clear(vb, spot, ctx, cam)
    assert check["clear"]
    assert found == pytest.approx(
        [0.3, 5.0], abs=1e-9
    )  # 0.2 m is still off the floor; 0.3 m is the nearest


def test_nearest_clear_returns_none_when_no_spot_is_clear():
    room = _room(floor_cols_from=10_000)  # no floor anywhere
    cam = _cam()
    vb = np.array([[0.0, 0.0, 0.0], [0.0, 0.0, 1.7], [0.0, 0.0, 0.5]])
    ctx = dict(Z=room.depth_m.astype(np.float64), floor=room.floor, w=room.width, h=room.height,
               taken=[], hip_z=1.0)  # fmt: skip
    assert F._nearest_clear(vb, np.array([0.0, 5.0]), ctx, cam) == (None, None)


def test_gap_to_a_placed_person_makes_a_spot_unclear():
    room = _room()
    cam = _cam()
    vb = np.array([[0.0, 0.0, 0.0], [0.0, 0.0, 1.7], [0.0, 0.0, 0.5]])
    ctx = dict(Z=room.depth_m.astype(np.float64), floor=room.floor, w=room.width, h=room.height,
               taken=[np.array([0.0, 5.3])], hip_z=1.0)  # fmt: skip
    check = F._check_spot(vb, np.array([0.0, 5.0]), ctx, cam)
    assert check["gap_m"] == pytest.approx(0.3)
    assert not check["clear"]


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


def test_lighting_keys_map_the_five_local_changes_to_anny_arguments():
    kw = F._lc_kwargs([0.1, 0.2, 0.3, 0.4, 0.5])
    assert kw["measure-shoulder-dist-incr"] == 0.1
    assert kw["hip-scale-horiz-incr"] == 0.2
    assert kw["measure-upperarm-length-incr"] == 0.3
    assert kw["measure-neck-height-incr"] == 0.4
    for k in F.HEAD_KEYS:  # the head value drives all three head scales
        assert kw[k] == 0.5
    assert len(kw) == 7


def test_unique_refs_drops_a_repeated_path_and_refuses_two_names_alike(tmp_path: Path):
    a = tmp_path / "a" / "ann_ref.png"
    b = tmp_path / "b" / "ann_ref.png"
    assert list(F._unique_refs([a, a, tmp_path / "c.png"])) == ["ann_ref", "c"]
    with pytest.raises(ValueError, match="both named"):
        F._unique_refs([a, b])


def test_depth_guide_is_the_room_depth_outside_and_the_floor_line_inside_a_figure():
    room = _room(w=200, h=200)
    # a flat triangle 5 m in front of the camera: its silhouette covers about 40 by 40 pixels around the centre
    tri = np.array([[-1.0, 5.0, 0.0], [1.0, 5.0, 0.0], [0.0, 5.0, 2.0]])
    fig = F.Figure(name="A", verts=tri, tris=np.array([[0, 1, 2]]))
    room.vp_x, room.vp_y, room.f_px = 100.0, 100.0, 100.0
    guide = F.depth_guide(room, [fig], size=(200, 200))
    mask = guide.masks[0]
    assert mask.any()
    ys, xs = np.nonzero(mask)
    assert guide.boxes[0] == pytest.approx([xs.min() / 200, ys.min() / 200, (xs.max() + 1 - xs.min()) / 200,
                                            (ys.max() + 1 - ys.min()) / 200])  # fmt: skip
    arr = np.asarray(guide.image)
    expected_inside = (
        0.5 * 100.0 * 1.5 / 5.0 + 10.0
    )  # floor_a * f * eye / Z + floor_b at Z = 5 m
    assert np.all(arr[mask] == round(expected_inside))
    assert np.all(arr[~mask] == 40)  # outside the silhouette nothing is touched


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
    cam = _cam()
    vb = np.array([[0.0, 0.0, 0.0], [0.0, 0.0, 1.7], [0.0, 0.0, 0.5]])
    ctx = dict(Z=room.depth_m.astype(np.float64), floor=room.floor, w=room.width, h=room.height,
               taken=[], hip_z=1.0)  # fmt: skip
    check = F._check_spot(vb, np.array([0.0, 5.0]), ctx, cam)
    assert {
        "in_frame",
        "sole_floor",
        "sole_depth",
        "inside",
        "front",
        "gap_m",
        "clear",
    } <= set(check)
    assert check["clear"]
    assert check["sole_floor"] == 1.0 and check["sole_depth"] == 1.0
    assert math.isfinite(check["gap_m"])


def test_an_uncut_picture_s_coat_wins_over_a_cut_one():
    cut = {"picture": "a", "below_hips": 0.9, "cut_by_edge": True}
    whole = {"picture": "b", "below_hips": 0.4, "cut_by_edge": False}
    assert F._stronger_coat(None, 0.1, True)
    assert F._stronger_coat(cut, 0.4, False)  # shorter, but it shows the hem
    assert not F._stronger_coat(whole, 0.9, True)
    assert F._stronger_coat(whole, 0.5, False) and not F._stronger_coat(
        whole, 0.3, False
    )
