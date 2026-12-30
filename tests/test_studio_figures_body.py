"""Fast tests for the Studio's 3D figure builder: geometry, the turn rule, the sideways nudge, the hair rules
and the depth guide. No model is loaded and anny is not needed, so these run in CI without the optional extra."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import pytest
import torch
from PIL import Image

from pixlstash.studio_figures import figures as F
from pixlstash.studio_figures import room as room_mod
from pixlstash.studio_figures import shoot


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
    F._read_reference({"a": path}, {"a": F._skeleton(path)})
    assert seen["pose"] == ((200, 100), [[0, 0, 100, 200]])
    assert seen["parse"] == (100, 200)


@pytest.mark.parametrize(
    ("doing", "turn"),
    [
        ("walking across the café from left to right", 60.0),
        ("Walks towards the bar", 60.0),
        ("smiling, walking from right to left", -60.0),
        ("walks Right-to-Left", -60.0),
        ("standing, looking from right to left", None),
        ("a sleepwalker in bed", None),
        ("sleep-walking", None),
        ("standing on the sidewalk", None),
        ("", None),
    ],
)
def test_a_word_starting_with_walk_picks_the_walking_direction(doing, turn):
    assert F._walk_turn(doing) == turn


# The default 1.63 m woman's rest skeleton as Anny gives it: bone -> (parent, head). Left side; the right mirrors it.
_SPINE = {
    "root": (None, (0.0, 0.0, 0.0)),
    "spine03": ("root", (0.0, -0.0558, 0.1406)),
    "neck02": ("spine03", (0.0, -0.0712, 0.5539)),
    "head": ("neck02", (0.0, -0.0942, 0.6187)),
}
_LEFT = {
    "upperleg01": ("root", (0.0959, -0.0799, 0.0005)),
    "lowerleg01": ("upperleg01", (0.1334, -0.1041, -0.4004)),
    "foot": ("lowerleg01", (0.1649, -0.0614, -0.7898)),
    "toe1-1": ("foot", (0.1376, -0.1953, -0.8363)),
    "toe5-1": ("foot", (0.2079, -0.178, -0.8391)),
    "upperarm01": ("spine03", (0.1515, -0.0767, 0.4304)),
    "lowerarm01": ("upperarm01", (0.3228, -0.0809, 0.2393)),
    "wrist": ("lowerarm01", (0.435, -0.2275, 0.125)),
}
# Skin: the nose, and the sole's tip, heel, inner and outer edge.
_NOSE = (0.0, -0.2129, 0.6226)
_SOLE = [
    (0.1434, -0.2465, -0.8518),
    (0.1803, -0.0154, -0.8521),
    (0.1253, -0.1831, -0.8523),
    (0.2189, -0.1573, -0.8522),
]


class _Skeleton:
    """A stand-in for the Anny body, which CI does not install: its real rest joints, a few skin points, and
    rigid skinning. `forward` replaces `figures._forward`, so the real pose fit runs on it."""

    def __init__(self):
        bones = dict(_SPINE)
        for side, sx in (("L", 1), ("R", -1)):
            for name, (parent, (x, y, z)) in _LEFT.items():
                parent = parent if parent in _SPINE else f"{parent}.{side}"
                bones[f"{name}.{side}"] = (parent, (sx * x, y, z))
        self.bone_labels = list(bones)
        at = self.bone_labels.index
        self.parents = [None if p is None else at(p) for p, _ in bones.values()]
        self.heads = torch.tensor([h for _, h in bones.values()], dtype=torch.float64)
        skin = [(at("head"), _NOSE)]
        skin += [(at("foot.L"), q) for q in _SOLE]
        skin += [(at("foot.R"), (-x, y, z)) for x, y, z in _SOLE]
        self.verts = torch.tensor([q for _, q in skin], dtype=torch.float64)
        self.vertex_bone_indices = torch.tensor([[b] for b, _ in skin])
        self.vertex_bone_weights = torch.ones(len(skin), 1)
        self.faces = torch.tensor([[1, 2, 3, 4], [5, 6, 7, 8]])

    def forward(self, ph, lc, rv=None):
        if rv is None:
            rv = torch.zeros(len(self.heads), 3, dtype=torch.float64)
        zero = torch.zeros(len(rv), dtype=torch.float64)
        x, y, z = rv.unbind(1)
        cross = torch.stack([zero, -z, y, z, zero, -x, -y, x, zero], 1)
        local = torch.matrix_exp(cross.reshape(-1, 3, 3))
        turn, head = [], []
        for i, parent in enumerate(self.parents):
            if parent is None:
                turn.append(local[i])
                head.append(self.heads[i])
                continue
            offset = self.heads[i] - self.heads[parent]
            head.append(head[parent] + turn[parent] @ offset)
            turn.append(turn[parent] @ local[i])
        owner = self.vertex_bone_indices[:, 0].tolist()
        verts = [
            head[b] + turn[b] @ (q - self.heads[b]) for b, q in zip(owner, self.verts)
        ]
        return {"vertices": torch.stack(verts)[None], "bone_heads": torch.stack(head)[None]}  # fmt: skip


@pytest.fixture
def skeleton(monkeypatch) -> _Skeleton:
    """`build_figures` on the stand-in body, with nothing read from the reference pictures."""
    body = _Skeleton()
    colours = {m: (c, "default") for m, c in F.COLOUR_DEFAULT.items()}
    monkeypatch.setattr(F, "_body_model", lambda: body)
    monkeypatch.setattr(F, "_forward", body.forward)
    monkeypatch.setattr(F, "_phenotype", lambda p, lc: ({}, p["height_m"]))
    monkeypatch.setattr(F, "_dress", lambda v, *_, **__: (v, F._faces_tri(), {}))
    monkeypatch.setattr(F, "_gender_votes", lambda *_: [("f", 30)])
    monkeypatch.setattr(F, "_skeleton", lambda _: {q: [0.0] * 3 for q in F.COCO})
    monkeypatch.setattr(F, "_read_reference", lambda *_: (colours, None, None))
    return body


def _build(*doings: str) -> list[F.Figure]:
    """One figure per action text, side by side from left to right."""
    cast = [
        F.CastMember(str(i), [], cx_px=100.0 + 200.0 * i, feet_px=400.0, doing=doing)
        for i, doing in enumerate(doings)
    ]
    return F.build_figures(_room(), cast)[0]


@pytest.mark.parametrize(
    ("doing", "turn", "lead"),
    [("walking", 60.0, "L"), ("walking from right to left", -60.0, "R")],
)
def test_a_walking_figure_strides_with_both_feet_on_the_floor(
    skeleton, doing, turn, lead
):
    [fig] = _build(doing)
    assert (fig.meta["pose"], fig.meta["turn_deg"]) == ("walking", turn)
    assert max(fig.meta["soles_m"].values()) < 0.01
    # Upright, not crouching: the nose is 4.5 cm lower than at rest (1.475 m).
    assert fig.verts[0, 2] == pytest.approx(1.43, abs=0.02)
    # Turned back, the body's front is -y again: tip, heel, inner and outer edge of each sole.
    v = fig.verts @ F._rotz(turn)
    soles = {"L": v[1:5], "R": v[5:9]}
    front, back = soles.pop(lead), soles.popitem()[1]
    assert back[:, 1].mean() - front[:, 1].mean() == pytest.approx(0.6, abs=0.06)
    # The front foot lands on its heel with the toes up 12 degrees; the back one is up on its toes.
    rise = front[0, 2] - front[1, 2]
    assert np.degrees(np.arcsin(rise / 0.234)) == pytest.approx(12.0, abs=3.0)
    assert back[1, 2] - back[0, 2] > 0.05
    # Walking right, the body faces image right: the front foot is on that side in the picture.
    side = {"L": fig.verts[1:5], "R": fig.verts[5:9]}
    other = "R" if lead == "L" else "L"
    assert np.sign(side[lead][:, 0].mean() - side[other][:, 0].mean()) == np.sign(turn)


def test_each_arm_of_a_walking_figure_swings_opposite_its_own_leg(skeleton):
    at = skeleton.bone_labels.index
    for lead, other in (("L", "R"), ("R", "L")):
        _, hb, _ = F._pose({"pose": "walking", "lead": lead, "head": 0.0}, {}, {})
        shoulder = hb[at(f"upperarm01.{lead}"), 1]
        assert hb[at(f"wrist.{lead}"), 1] > shoulder + 0.1
        assert hb[at(f"wrist.{other}"), 1] < shoulder - 0.1


def test_a_walking_figure_s_coat_does_not_wrap_the_swinging_hand(skeleton):
    hb = skeleton.heads.numpy()
    rows = np.linspace(-0.45, 0.05, 101)
    legs = np.array([[x, 0.0, z] for z in rows for x in (-0.15, 0.15)])
    hand = np.array([[0.2, -0.5, z] for z in rows])
    v = np.concatenate([legs, hand])
    reg = np.array(["leg"] * len(legs) + ["bare"] * len(hand))
    assert F._skirt(v, hb, reg)[0][:, 1].min() < -0.5
    assert F._skirt(v, hb, reg, hands=False)[0][:, 1].min() > -0.1


def test_one_person_walking_leaves_the_others_as_they_were(skeleton):
    before = _build("", "reading")
    after = _build("walking", "reading")
    assert [f.meta["pose"] for f in before] == ["standing", "standing"]
    assert [f.meta["pose"] for f in after] == ["walking", "standing"]
    assert np.array_equal(before[1].verts, after[1].verts)
    assert before[1].meta == after[1].meta
    assert before[1].meta["turn_deg"] == -F.MAX_TURN_DEG  # still turned to the other


def test_a_shoot_passes_each_person_s_action_to_their_figure(monkeypatch, tmp_path):
    class Built(Exception):
        pass

    def build(room, cast):
        raise Built([(m.name, m.doing) for m in cast])

    cache = tmp_path / "room"
    cache.touch()
    room = _room(w=100, h=100)
    room.vp_y = 10.0
    monkeypatch.setattr(shoot.extra, "activate", lambda: True)
    monkeypatch.setattr(shoot, "_update", lambda *a, **k: None)
    monkeypatch.setattr(shoot, "_face_reference", lambda m: None)
    monkeypatch.setattr(shoot, "frame_of", lambda *a: Image.new("RGB", (100, 100)))
    monkeypatch.setattr(shoot, "room_cache_path", lambda frame: cache)
    monkeypatch.setattr(room_mod, "load_room", lambda path: room)
    monkeypatch.setattr(room_mod, "with_layout_camera", lambda room, boxes: (room, ""))
    monkeypatch.setattr(F, "build_figures", build)
    cast = [
        shoot.CastPlan("Ann", [], [0.1, 0.4, 0.2, 0.5], doing="walking"),
        shoot.CastPlan("Ben", [], [0.6, 0.4, 0.2, 0.5], doing="reading"),
    ]
    plan = shoot.Plan(1, tmp_path / "room.png", "", None, {}, cast)
    with pytest.raises(Built) as built:
        shoot._shoot("job", None, plan, "", {}, {})
    assert built.value.args[0] == [("Ann", "walking"), ("Ben", "reading")]
