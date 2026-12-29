"""Fast checks for the Studio figure room, light and grain helpers. No model is downloaded here."""

import cv2
import numpy as np
import pytest
import torch
from PIL import Image
from transformers import (
    DepthProConfig,
    DepthProForDepthEstimation,
    DepthProImageProcessorFast,
)

from pixlstash.resources import ledger
from pixlstash.studio_figures.grain import add_grain, spectrum
from pixlstash.studio_figures.light import combine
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


@pytest.mark.parametrize(
    "free_mb, dtype", [(16_000, torch.float32), (6_000, torch.float16)]
)
def test_depth_pro_runs_in_full_precision_when_the_ram_allows(
    tmp_path, monkeypatch, free_mb, dtype
):
    """Its files are stored in half precision, which a CPU computes slowly."""
    vit = {
        "model_type": "dinov2",
        "hidden_size": 16,
        "num_hidden_layers": 2,
        "num_attention_heads": 2,
        "mlp_ratio": 1,
        "image_size": 32,
        "patch_size": 8,
    }
    tiny = DepthProConfig(
        fusion_hidden_size=16,
        patch_size=32,
        intermediate_hook_ids=[1, 0],
        intermediate_feature_dims=[16, 16],
        scaled_images_ratios=[0.5, 1.0],
        scaled_images_overlap_ratios=[0.0, 0.2],
        scaled_images_feature_dims=[16, 16],
        image_model_config=vit,
        patch_model_config=vit,
        fov_model_config=vit,
    )
    DepthProForDepthEstimation(tiny).half().save_pretrained(tmp_path)
    DepthProImageProcessorFast().save_pretrained(tmp_path)
    monkeypatch.setattr(room_mod, "DEPTH_PRO_MODEL", str(tmp_path))
    monkeypatch.setattr(room_mod, "_models", {})
    monkeypatch.setattr(ledger, "ram", lambda: {"available_mb": free_mb})

    _, model = room_mod._depth_pro()

    assert {p.dtype for p in model.parameters()} == {dtype}
