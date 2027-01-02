"""Fast checks for the Studio figure room, light and grain helpers. No model is downloaded here."""

from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import pytest
from PIL import Image
from scipy.ndimage import gaussian_filter

from pixlstash.studio_figures import extra, figures, graphs, light, restore, shoot, swap
from pixlstash.studio_figures.grain import add_grain, spectrum
from pixlstash.studio_figures.light import SOFT_MAX, combine, lobe, profile
from pixlstash.studio_figures import room as room_mod
from pixlstash.studio_figures.room import (
    Room,
    load_room,
    ransac_line,
    save_room,
    vanishing_point,
    with_layout_camera,
)


def _converging_lines_picture(vp, size=(640, 480)):
    """A grey picture with straight lines that all run to the point vp."""
    img = np.full((size[1], size[0]), 128, np.uint8)
    for x0 in range(0, size[0], 80):
        cv2.line(img, (x0, size[1] - 1), (int(vp[0]), int(vp[1])), 0, 3)
    return img


def test_vanishing_point_finds_where_the_lines_meet():
    vp = (320.0, 100.0)
    v, inliers, tilt, nvert = vanishing_point(_converging_lines_picture(vp))
    assert v is not None
    assert np.hypot(v[0] - vp[0], v[1] - vp[1]) < 5.0
    assert inliers >= 6


def test_vanishing_point_on_a_blank_picture_gives_none():
    v, inliers, _, _ = vanishing_point(np.full((200, 300), 128, np.uint8))
    assert v is None
    assert inliers == 0


def test_ransac_line_recovers_the_line_and_rejects_outliers():
    x = np.arange(60, dtype=float)
    y = 0.6 * x - 20.0
    y[::7] += 50.0  # outliers
    a, b, inl = ransac_line(x, y, tol=1.0)
    assert a == pytest.approx(0.6, abs=0.01)
    assert b == pytest.approx(-20.0, abs=0.5)
    assert not inl[::7].any()
    assert inl[1::7].all()


def _room(with_depth: bool) -> Room:
    rng = np.random.default_rng(3)
    return Room(
        width=8,
        height=6,
        vp_x=4.0,
        vp_y=2.5,
        f_px=12.0,
        eye_m=1.4,
        floor=rng.random((6, 8)) > 0.5,
        depth_m=rng.random((6, 8)).astype(np.float32) if with_depth else None,
        depth_rel=(rng.random((6, 8)) * 255).astype(np.float32),
        floor_a=0.6,
        floor_b=-3.0,
        steps=[
            {
                "step": "1a horizon",
                "item": "vanishing point",
                "status": "default",
                "detail": "d",
                "seconds": 0.1,
            }
        ],
    )


@pytest.mark.parametrize("with_depth", [True, False])
def test_room_round_trip(tmp_path, with_depth):
    room = _room(with_depth)
    path = tmp_path / "room.npz"
    save_room(room, path)
    assert not (tmp_path / "room.npz.tmp").exists()
    back = load_room(path)
    assert back is not None
    assert (back.width, back.height, back.vp_x, back.vp_y, back.f_px, back.eye_m) == (
        8,
        6,
        4.0,
        2.5,
        12.0,
        1.4,
    )
    assert back.floor_a == 0.6 and back.floor_b == -3.0
    assert np.array_equal(back.floor, room.floor)
    assert np.array_equal(back.depth_rel, room.depth_rel)
    if with_depth:
        assert np.array_equal(back.depth_m, room.depth_m)
    else:
        assert back.depth_m is None
    assert back.steps == room.steps


def test_load_room_missing_or_corrupt_is_none(tmp_path):
    assert load_room(tmp_path / "absent.npz") is None
    bad = tmp_path / "bad.npz"
    bad.write_bytes(b"not a zip file")
    assert load_room(bad) is None


def _noise_picture(seed=0, size=(512, 512)):
    rng = np.random.default_rng(seed)
    return Image.fromarray(rng.integers(0, 256, (size[1], size[0], 3), dtype=np.uint8))


def test_spectrum_shape_and_json_able():
    spec = spectrum(_noise_picture())
    assert spec["tiles"] > 0
    assert len(spec["rbins"]) == 30
    assert np.array(spec["power"]).shape == (3, 29)
    assert np.isfinite(np.array(spec["power"])).all()


def test_spectrum_of_a_flat_picture_raises():
    with pytest.raises(ValueError):
        spectrum(Image.new("RGB", (256, 256), (120, 120, 120)))


def test_add_grain_is_deterministic_by_seed_and_keeps_shape():
    pic = _noise_picture(seed=1, size=(256, 192))
    spec = spectrum(_noise_picture(seed=2))
    a = add_grain(pic, spec, seed=7)
    b = add_grain(pic, spec, seed=7)
    c = add_grain(pic, spec, seed=8)
    assert a.size == pic.size and a.mode == "RGB"
    assert np.asarray(a).dtype == np.uint8
    assert np.array_equal(np.asarray(a), np.asarray(b))
    assert not np.array_equal(np.asarray(a), np.asarray(c))


def test_add_grain_leaves_out_what_where_leaves_out():
    pic = _noise_picture(seed=4, size=(128, 96))
    where = np.ones((96, 128))
    where[:, :64] = 0  # the left half: a face oval
    out = np.asarray(
        add_grain(pic, spectrum(_noise_picture(seed=5)), seed=1, where=where)
    )
    before = np.asarray(pic)
    assert np.array_equal(out[:, :64], before[:, :64])
    assert not np.array_equal(out[:, 64:], before[:, 64:])


def test_add_grain_with_zero_strength_gives_the_same_picture():
    pic = _noise_picture(seed=4, size=(128, 96))
    out = add_grain(pic, spectrum(_noise_picture(seed=5)), seed=1, k=0.0)
    assert np.array_equal(np.asarray(out), np.asarray(pic))


def _readings(main, rb=0.0, contrast=0.1):
    win = dict(
        main=main,
        counts={},
        bright_share=0.02,
        red_minus_blue=rb,
        people_x=[0.1, 0.8],
        feet_depth=0.5,
    )
    return win, dict(contrast_log=contrast, bases=10, source="test")


@pytest.mark.parametrize(
    "main, rb, contrast, sentence",
    [
        (
            "behind",
            30.0,
            0.2,
            "The light comes from behind the people, soft, warm; each person casts a soft shadow on the floor that falls towards the camera.",
        ),  # fmt: skip
        (
            "left",
            0.0,
            0.5,
            "The light comes from the left, fairly direct; each person casts a clear but soft-edged shadow on the floor that falls to the right.",
        ),  # fmt: skip
        (
            "front",
            -12.0,
            0.1,
            "The light comes from in front of the people, soft, cool; each person casts a soft shadow on the floor that falls away from the camera.",
        ),  # fmt: skip
        (
            "above",
            0.0,
            0.1,
            "The light comes from above, soft; each person casts a soft shadow on the floor around their feet.",
        ),
    ],
)
def test_combine_builds_the_template_from_hand_made_readings(
    main, rb, contrast, sentence
):
    win, sh = _readings(main, rb=rb, contrast=contrast)
    out = combine(win, sh)
    assert out["sentence"] == sentence
    assert out["side_from"] in ("window", "none")
    assert out["softness"] in ("soft", "clear but soft-edged")


class _FlatFloor:
    """A floor seen straight from above: one floor metre is 100 px, the foot at (50, 50)."""

    def to_floor(self, u, v):
        return 0.0, 2.0

    def to_image(self, xs, zs):
        return 50 + 100 * xs, 50 + 100 * (zs - 2.0)


def _ring_reading(dark=(), unseen=()):
    """Read one foot's ring on a 0.40 floor. *dark* and *unseen* are (from, to) degree spans:
    darker floor (0.0), and floor no sample reaches (NaN, as off the floor)."""
    yy, xx = np.mgrid[0:101, 0:101]
    deg = np.rad2deg(np.arctan2(yy - 50, xx - 50)) % 360
    s = np.full((101, 101), 0.40)
    for lo, hi in dark:
        s[(deg >= lo) & (deg <= hi)] = 0.0
    for lo, hi in unseen:
        s[(deg >= lo) & (deg <= hi)] = np.nan
    prof, _ = profile(s, np.array([[50.0, 50.0]]), _FlatFloor())
    return lobe(prof)


def test_an_evenly_lit_floor_reads_as_soft_light():
    reading = _ring_reading()
    assert reading["contrast_log"] == pytest.approx(0.0, abs=1e-9)


def test_floor_the_camera_cannot_see_is_not_read_as_a_shadow():
    # Before the fix, the unseen side counted as 0 (dark): a 90 degree shadow, contrast 0.40.
    reading = _ring_reading(unseen=[(65, 115)])
    assert reading["contrast_log"] == pytest.approx(0.0, abs=1e-9)
    assert reading["contrast_log"] < SOFT_MAX


def test_a_real_shadow_is_still_found_beside_unseen_floor():
    reading = _ring_reading(dark=[(180, 220)], unseen=[(65, 115)])
    assert reading["contrast_log"] > SOFT_MAX
    assert 180 <= reading["argmin_deg"] <= 220


def test_a_dark_side_whose_opposite_side_is_unseen_is_not_a_direction():
    # 250-290 is dark, but 70-110 opposite it was never seen: no contrast to read there.
    reading = _ring_reading(dark=[(250, 290)], unseen=[(65, 115)])
    assert reading["contrast_log"] < SOFT_MAX
    assert not 250 <= reading["argmin_deg"] <= 290


def test_a_ring_with_no_floor_on_opposite_sides_has_no_direction():
    reading = _ring_reading(unseen=[(0, 179)])
    assert reading["paired_bins"] == 0
    assert reading["contrast_log"] == 0.0
    assert reading["azimuth_deg"] is None


def _camera_room(eye_m: float, f_px: float, with_depth: bool = True) -> Room:
    room = _room(with_depth)
    room.width, room.height, room.vp_y = 2000, 1000, 400.0
    room.eye_m, room.f_px = eye_m, f_px
    return room


# A box from row 600 to row 900, horizon at 400: a 1.7 m person seen from 1.7 * 500 / 300 m.
_BOXES = [(600.0, 900.0)]


def test_a_believable_camera_is_kept():
    room = _camera_room(eye_m=1.6, f_px=1400.0)  # 71 degrees across
    assert with_layout_camera(room, _BOXES) == (room, None)


@pytest.mark.parametrize(
    ("eye_m", "f_px", "f_after"),
    [
        (4.2, 1400.0, 1400.0),  # too high: only the height is replaced
        (0.6, 1400.0, 1400.0),  # too low
        (1.6, 500.0, room_mod.FOCAL_PER_WIDTH * 2000),  # 127 degrees: the focal too
        (1.6, 3000.0, room_mod.FOCAL_PER_WIDTH * 2000),  # 37 degrees
    ],
)
def test_an_unbelievable_camera_is_read_from_the_layout_boxes(eye_m, f_px, f_after):
    room = _camera_room(eye_m=eye_m, f_px=f_px)
    after, note = with_layout_camera(room, _BOXES)
    assert after.eye_m == pytest.approx(room_mod.LAYOUT_HEIGHT_M * 500 / 300)
    assert after.f_px == pytest.approx(f_after)
    assert note and "people's boxes" in note
    # Depth Pro's depth belongs to the camera it measured: it goes with it.
    assert after.depth_m is None and room.depth_m is not None
    assert room.eye_m == eye_m  # the cached room is not changed


def test_a_camera_height_from_odd_boxes_is_held_to_a_person_s_range():
    room = _camera_room(eye_m=4.2, f_px=1400.0)
    low, _ = with_layout_camera(
        room, [(880.0, 900.0)]
    )  # a tiny box far below the horizon
    high, _ = with_layout_camera(
        room, [(100.0, 410.0)]
    )  # a giant box with its feet at the horizon
    assert (
        low.eye_m == room_mod.EYE_RANGE_M[1] and high.eye_m == room_mod.EYE_RANGE_M[0]
    )


def test_no_measured_camera_is_read_from_the_layout_boxes():
    room = _camera_room(eye_m=1.5, f_px=1400.0, with_depth=False)
    after, note = with_layout_camera(room, _BOXES + [(500.0, 700.0)])
    assert after.eye_m == pytest.approx(np.median([1.7 * 500 / 300, 1.7 * 300 / 200]))
    assert "no camera was measured" in note


def test_boxes_above_the_horizon_say_nothing_about_the_camera():
    room = _camera_room(eye_m=4.2, f_px=1400.0)
    assert with_layout_camera(room, [(100.0, 300.0)]) == (room, None)


# The real room put back around the people (studio_figures/restore.py).
W, H = 640, 400
BOX = [0.4, 0.3, 0.15, 0.5]  # x 256-352, y 120-320
PERSON = (slice(120, 320), slice(256, 352))
SHADOW = (slice(300, 346), slice(256, 430))


def _room_photo() -> np.ndarray:
    """A textured wall over a plain, bright floor, with things to match on."""
    rng = np.random.default_rng(3)
    px = np.full((H, W, 3), 150.0)
    for x, y, w, h in rng.integers((0, 0, 8, 8), (W, 250, 60, 50), (160, 4)):
        px[y : min(y + h, 260), x : x + w] = rng.integers(40, 230, 3)
    px[260:] = (200, 190, 170)
    px += gaussian_filter(rng.normal(0, 50, (H, W, 1)), (1, 1, 0))
    return np.clip(px, 0, 255).round().astype(np.uint8)


def _floor() -> np.ndarray:
    floor = np.zeros((H, W), bool)
    floor[260:] = True
    return floor


def _drawn(photo: np.ndarray) -> np.ndarray:
    """The photo as a render gives it back: softer, brighter, with one person
    in it, what they hold beside them, and their shadow on the floor."""
    px = gaussian_filter(photo.astype(float), (0.8, 0.8, 0)) + 4
    px[SHADOW] *= 0.6
    px[PERSON] = (30, 40, 160)
    px[180:200, 352:362] = (250, 30, 30)
    return np.clip(px, 0, 255).round().astype(np.uint8)


def _find(im, box) -> np.ndarray:
    mask = np.zeros((H, W), bool)
    mask[PERSON] = True
    return mask


def _put_back(render, photo, find=_find, name="Ann"):
    return restore.put_room_back(
        Image.fromarray(render),
        Image.fromarray(photo),
        [restore.Subject(name, BOX, _find(None, None))],
        _floor(),
        find,
    )


def test_the_photo_comes_back_around_the_people_and_only_they_are_grained():
    photo = _room_photo()
    render = _drawn(photo)
    picture, drawn = _put_back(render, photo)
    out = np.asarray(picture)
    inside = (slice(124, 316), slice(260, 348))
    assert np.array_equal(out[inside], render[inside])
    assert np.array_equal(out[184:196, 354:359], render[184:196, 354:359])  # held
    room = drawn == 0
    room[260:] = False  # the shadow is on the floor
    assert room.mean() > 0.4
    assert np.array_equal(out[room], photo[room])
    assert np.array_equal(out[380:, :100], photo[380:, :100])  # floor in the light

    # Grain on the people, not on the faces, not on the room.
    face = [0.45, 0.35, 0.5, 0.42]
    edits = [(face, swap.crop_box(face, W, H), None, swap.BIG)]
    ovals = swap.ovals((W, H), edits)
    grained = np.asarray(
        add_grain(picture, spectrum(picture), 1, where=drawn * (1 - ovals))
    )
    changed = (grained != out).any(-1)
    assert not changed[drawn == 0].any()
    assert not changed[ovals == 1].any()
    assert changed[(drawn > 0.99) & (ovals == 0)].mean() > 0.5


def test_the_floor_shadow_darkens_the_photo_with_no_bright_rim_at_the_feet():
    photo = _room_photo()
    render = _drawn(photo)
    picture, drawn = _put_back(render, photo)
    out = np.asarray(picture).astype(float)
    # Beside the feet the shadow is darkening, not something they hold.
    assert drawn[303:317, 364:374].max() == 0
    under = (slice(332, 340), slice(290, 400))
    ratio = out[under].mean() / photo[under].mean()
    assert 0.5 < ratio < 0.75
    # The floor's own texture, not the render's softer one.
    fine = [
        x - gaussian_filter(x, (1, 1, 0))
        for x in (out[under], photo[under].astype(float), render[under].astype(float))
    ]
    assert fine[0].std() > 1.3 * fine[2].std()
    assert np.corrcoef(fine[0].ravel(), fine[1].ravel())[0, 1] > 0.9
    # Straight below the feet nothing is lighter than the shadow further out.
    rows = out[321:336, 280:330].mean((1, 2))
    assert rows.max() < rows[-4:].mean() + 8


@pytest.mark.parametrize("shift", (0, 20))
def test_a_render_that_is_off_the_photo_or_lost_the_room_is_refused(shift):
    photo = _room_photo()
    if shift:
        render = np.roll(_drawn(photo), shift, axis=1)
        why = "line"
    else:
        render = np.full_like(photo, 245)
        render[PERSON] = (30, 40, 160)
        why = "keep the room"
    with pytest.raises(restore.NotRestored, match=why):
        if shift:
            restore.line_up(
                Image.fromarray(render), Image.fromarray(photo), _find(None, None)
            )
        else:
            _put_back(render, photo)


def test_a_person_who_is_not_found_is_never_painted_over():
    photo = _room_photo()
    empty = np.zeros((H, W), bool)
    elsewhere = empty.copy()
    elsewhere[:, 450:] = True
    for mask in (empty, elsewhere, ~empty):
        with pytest.raises(restore.NotRestored, match="Ann could not be found"):
            _put_back(_drawn(photo), photo, lambda im, box: mask)


def test_a_bag_at_their_feet_is_kept_and_its_shadow_is_not_copied():
    photo = _room_photo()
    render = _drawn(photo)
    bag = (slice(290, 326), slice(352, 374))
    render[bag] = (40, 120, 60)
    picture, drawn = _put_back(render, photo)
    inside = (slice(296, 320), slice(355, 369))
    assert np.array_equal(np.asarray(picture)[inside], render[inside])
    assert drawn[332:344, 270:420].max() == 0


def test_a_render_a_little_off_the_photo_is_moved_back_to_the_planned_boxes():
    # The boxes are planned on the photo, so they fit the render once it is moved.
    # Unmoved, a room this finely textured scores as lost.
    photo = _room_photo()
    render = _drawn(photo)
    prompted = []

    def find(im, box):
        prompted.append(np.asarray(im).astype(int))
        return _find(im, box)

    picture, _ = _put_back(np.roll(render, 5, axis=1), photo, find)
    edge = (slice(130, 250), slice(256, 258))  # where the shift would show
    assert abs(prompted[0][edge] - render[edge]).mean() < 15
    assert abs(np.asarray(picture)[edge].astype(int) - render[edge]).mean() < 15


def test_a_person_found_only_in_part_does_not_lose_the_rest():
    photo = _room_photo()
    waist_up = _find(None, None)
    waist_up[250:] = False
    render = _drawn(photo)
    render[250:320, 256:352] = (8, 8, 8)  # dark legs on the floor, as a shadow is
    with pytest.raises(restore.NotRestored, match="only partly found"):
        _put_back(render, photo, lambda im, box: waist_up)


def test_a_prop_found_only_in_part_is_not_cut_but_its_shadow_is_no_loss():
    photo = _room_photo()
    render = _drawn(photo)
    lamp = (slice(200, 300), slice(450, 520))
    box = [450 / W, 200 / H, 80 / W, 130 / H]  # with floor beside and below it
    render[280:330, 450:530] = (photo[280:330, 450:530] * 0.55).astype(np.uint8)
    render[lamp] = (210, 40, 40)

    def put_back(found):
        mask = np.zeros((H, W), bool)
        mask[found] = True
        return restore.put_room_back(
            Image.fromarray(render),
            Image.fromarray(photo),
            [
                restore.Subject("Ann", BOX, _find(None, None)),
                restore.Subject("A lamp", box),
            ],
            _floor(),
            lambda im, b: mask if b == box else _find(im, b),
        )

    picture, _ = put_back(lamp)
    inside = (slice(205, 295), slice(455, 515))
    assert np.array_equal(np.asarray(picture)[inside], render[inside])
    # Its other half was drawn as a piece of its own, so nothing joins it on.
    render[200:340, 475:491] = photo[200:340, 475:491]
    with pytest.raises(restore.NotRestored, match="A lamp was only partly found"):
        put_back((slice(200, 300), slice(450, 475)))


def test_sam_s_best_of_three_masks_is_read_at_its_place(monkeypatch):
    """The real SAM classes, tiny and untrained, with three known answers."""
    import torch
    from transformers import SamConfig, SamImageProcessor, SamModel, SamProcessor

    small = dict(hidden_size=16, num_hidden_layers=1, num_attention_heads=2)
    model = SamModel(
        SamConfig(
            vision_config=dict(
                small,
                output_channels=32,
                num_pos_feats=16,
                mlp_dim=16,
                global_attn_indexes=[],
            ),
            prompt_encoder_config=dict(hidden_size=32),
            mask_decoder_config=dict(
                small, hidden_size=32, mlp_dim=16, iou_head_hidden_dim=16
            ),
        )
    ).eval()

    def answered(**inputs):
        found = model(**inputs)
        assert found.pred_masks.shape[:3] == found.iou_scores.shape == (1, 1, 3)
        found.pred_masks[:] = -10
        found.pred_masks[0, 0, 0] = 10  # everything
        found.pred_masks[0, 0, 1, :, :128] = 10  # the left half: the best
        found.iou_scores[0, 0] = torch.tensor([0.2, 0.9, 0.1])
        return found

    monkeypatch.setattr(
        restore, "_sam", lambda: (SamProcessor(SamImageProcessor()), answered)
    )
    found = restore.segment(Image.fromarray(_room_photo()), [0.25, 0.25, 0.5, 0.5])
    rows, cols = np.nonzero(found)
    # The part SAM reads: 128-512 by 84-332. Its left half, two-dimensional.
    assert (rows.min(), rows.max()) == (84, 331)
    assert cols.min() == 128 and 315 <= cols.max() <= 325
    assert found[84:332, 128:310].all()


def _plan(**changes):
    member = shoot.CastPlan(name="Ann", reference_paths=[Path("a.png")], box=BOX)
    base = dict(
        scene_id=1,
        location_path=Path("room.png"),
        where="a room",
        aspect=None,
        setting={},
        cast=[member],
        seed=5,
    )
    return shoot.Plan(**{**base, **changes})


@pytest.mark.parametrize(
    ("changes", "why"),
    (
        ({"setting": {"time": "evening"}}, "weather, time"),
        ({"props": [shoot.PropPlan("A lamp", None)]}, "no holder and no place"),
        ({}, "server's log"),
    ),
)
def test_what_the_photo_would_undo_keeps_the_render(monkeypatch, changes, why):
    def broken(*a):
        raise OSError("the model could not be downloaded")

    monkeypatch.setattr(restore, "put_room_back", broken)
    photo = _room_photo()
    render = Image.fromarray(_drawn(photo))
    guide = SimpleNamespace(boxes=[BOX], masks=[_find(None, None)])
    kept, drawn, said = restore.real_room(
        _plan(**changes), render, Image.fromarray(photo), guide, _floor()
    )
    assert kept is render and drawn is None and why in said


def test_a_placed_prop_keeps_its_pixels_and_a_held_one_goes_with_its_holder(
    monkeypatch,
):
    seen = {}
    monkeypatch.setattr(
        restore,
        "put_room_back",
        lambda r, p, subjects, floor: (
            seen.update(names=[s.name for s in subjects], floor=floor.shape),
            (r, floor),
        )[1],
    )
    im = Image.fromarray(_room_photo())
    guide = SimpleNamespace(boxes=[BOX], masks=[_find(None, None)])
    props = [
        shoot.PropPlan("A lamp", None, box=[0.7, 0.5, 0.1, 0.2]),
        shoot.PropPlan("A cup", None, holder=0),
    ]
    small = _floor()[::2, ::2]
    _, _, why = restore.real_room(_plan(props=props), im, im, guide, small)
    assert why is None
    assert seen == {"names": ["Ann", "A lamp"], "floor": (H, W)}


@pytest.mark.parametrize("lost", (False, True))
def test_a_shoot_puts_the_room_back_before_the_grain(monkeypatch, tmp_path, lost):
    """The job itself, with the models and ComfyUI stood in for."""
    photo = _room_photo()
    render = np.full_like(photo, 245) if lost else _drawn(photo)
    render[PERSON] = (30, 40, 160)
    frame = Image.fromarray(photo)
    room = SimpleNamespace(
        steps=[], floor_a=1.0, floor_b=1.0, vp_y=50.0, floor=_floor()
    )
    cached = tmp_path / "room.npz"
    cached.touch()
    guide = SimpleNamespace(image=frame, boxes=[BOX], masks=[_find(None, None)])
    for where, name, value in (
        (extra, "activate", lambda: True),
        (shoot, "_face_reference", lambda m: m.reference_paths[0]),
        (shoot, "frame_of", lambda path, aspect: frame),
        (shoot, "room_cache_path", lambda f: cached),
        (shoot, "canvas_size", lambda w, h: (W, H)),
        (room_mod, "load_room", lambda path: room),
        (room_mod, "with_layout_camera", lambda r, boxes: (r, None)),
        (figures, "build_figures", lambda r, cast: ([], [])),
        (figures, "depth_guide", lambda r, built, size: guide),
        (light, "light_sentence", lambda *a: ("", {})),
        (swap, "head_picture", lambda *a, **k: frame),
        (swap, "face_in", lambda *a: None),
        (graphs, "render_graph", lambda *a, **k: {}),
        (shoot, "_upload_image_to_comfyui", lambda url, path, name: name),
        (shoot, "_run_graph", lambda *a: Image.fromarray(render)),
        (shoot, "_file_take", lambda server, scene, data: data),
        (restore.put_room_back, "__defaults__", (_find,)),
    ):
        monkeypatch.setattr(where, name, value)
    monkeypatch.setitem(shoot._jobs, "j", {"notes": []})
    data = shoot._shoot("j", None, _plan(), "http://127.0.0.1:1", {}, {})
    out = np.asarray(Image.open(shoot.io.BytesIO(data)))
    notes = " ".join(shoot.job("j")["notes"])
    assert ("The real room was not put back" in notes) is lost
    wall = (slice(0, 100), slice(0, 200))
    person = (slice(150, 300), slice(270, 340))
    assert (out[person] != render[person]).any()  # grained either way
    if lost:
        assert abs(out[wall].astype(int) - render[wall]).mean() < 15
        assert (out[wall] != render[wall]).any()
    else:
        assert np.array_equal(out[wall], photo[wall])
