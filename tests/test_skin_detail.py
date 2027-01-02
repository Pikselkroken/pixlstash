"""The skin-detail drawing core: freckle, mole and blemish layers applied to a face.

The fixture is synthetic: the canonical face posed at a known turn (so the landmarks are exact), painted as
flat skin with dark features to measure its blur on, and a seeded freckle map. No real face is involved.
Byte-identity with the research renders was checked when the core was ported (6 research faces x 3 dial
settings, each layer alone and combined, 0 pixels different); these tests hold the properties that make a
saved layer trustworthy: it redraws the same bytes, switching a layer off touches nothing it never drew,
the approved limits are enforced, and every stored drawing number is read.
"""

import copy
import hashlib
import io
import json
import os
import threading

import cv2
import numpy as np
import pytest
import torch
import urllib3
from PIL import Image

from pixlstash.skin_detail import apply as A
from pixlstash.skin_detail import colour as C
from pixlstash.skin_detail import face_parser as FP
from pixlstash.skin_detail import geometry as G
from pixlstash.skin_detail import layers as L
from pixlstash.skin_detail import paint as P
from pixlstash.skin_detail import skin_map as SM
from pixlstash.skin_detail.apply import (
    ArrayCache,
    FaceLandmarks,
    StackEntry,
    apply,
    check_layer,
    check_strength,
    compose,
    draw_face,
    load_maps,
    new_layer,
    save_maps,
)
from pixlstash.skin_detail.colour import (
    HairFinderError,
    apply_drop,
    bgr_to_lab,
    edge_sigma,
    lab_to_bgr255,
)
from pixlstash.skin_detail.layers import (
    blemish_shape_record,
    default_rule,
    draw_blemishes,
    draw_moles,
    face_marks,
    mole_shape_record,
)
from tests.utils import (
    SYNTHETIC_FACE_SIZE,
    SYNTHETIC_FACE_YAW_DEG,
    posed_face_points,
    seeded_freckle_maps,
    synthetic_face_landmarks,
    synthetic_face_picture,
)


def _layers(sha):
    uv = G.UV_PX
    freckles = new_layer(
        "freckles",
        amount=0.5,
        nose=0.3,
        seeds=dict(nose=82, face=96, face_thin=98, map_thin=120),
        map=dict(sha256=sha, master_blur_map_px=1.4),
    )
    moles = new_layer(
        "moles",
        moles=[
            dict(id="m1", u=float(uv[205, 0]), v=float(uv[205, 1]), d_mm=4.0),
            dict(id="m2", u=float(uv[425, 0]), v=float(uv[425, 1]), d_mm=3.2),
        ],
    )
    blemishes = new_layer(
        "blemishes",
        blemishes=[
            dict(id="b1", kind="faded", u=262.0, v=702.0, d_mm=3.4, seed=1),
            dict(id="b2", kind="red", u=592.0, v=232.0, d_mm=2.4, seed=2),
            dict(id="b3", kind="healed", u=792.0, v=762.0, d_mm=3.3, seed=3),
        ],
    )
    return freckles, moles, blemishes


@pytest.fixture(scope="module")
def scene(tmp_path_factory):
    lm = synthetic_face_landmarks()
    face = G.fit_face(lm.lm68, lm.lm106)
    img = synthetic_face_picture(face)
    path = tmp_path_factory.mktemp("skin_detail") / "freckles.npz"
    sha = save_maps(path, *seeded_freckle_maps())
    maps = load_maps(path, sha)
    freckles, moles, blemishes = _layers(sha)
    stack = [
        StackEntry(freckles, 1.0, maps),
        StackEntry(moles, 0.5),
        StackEntry(blemishes, 1.0),
    ]
    out, report = apply(img, [lm], stack)
    alone = {e.layer["kind"]: draw_face(img, face, [e])[0] for e in stack}
    return dict(lm=lm, face=face, img=img, path=path, sha=sha, maps=maps, stack=stack, out=out, report=report,
                alone=alone)  # fmt: skip


def test_the_fit_lands_on_the_posed_face(scene):
    face = scene["face"]
    assert np.allclose(face.pts[:468], posed_face_points(G.V)[:, :2], atol=1e-6)
    assert abs(abs(face.yaw) - SYNTHETIC_FACE_YAW_DEG) < 1e-6


def test_an_opened_jaw_moves_the_chin_with_it_not_past_it(scene):
    """A spot between the lower lip and the chin follows them when the jaw drops. The Gaussian bend this
    replaced overshot to about twice the drop, so a mole under the lip slid down to the chin on a smile."""
    lm = scene["lm"]
    d = 0.08 * scene["face"].width
    lm68 = lm.lm68.copy()
    lm68[[5, 6, 7, 8, 9, 10, 11, 55, 56, 57, 58, 59, 65, 66, 67], 1] += d
    opened = G.fit_face(lm68, lm.lm106)
    v = int(np.argmin(np.linalg.norm(G.V - (G.A68[57] + G.A68[8]) / 2, axis=1)))
    shift = (opened.pts[v] - scene["face"].pts[v]) / d
    assert 0.7 < shift[1] < 1.2
    assert abs(shift[0]) < 0.1


def test_every_layer_draws_and_only_on_the_face(scene):
    img = scene["img"]
    assert scene["report"].skipped == []
    hull = np.zeros(img.shape[:2], np.uint8)
    cv2.fillConvexPoly(
        hull, cv2.convexHull(np.round(G.ExtFace(scene["face"]).pts).astype(np.int32)), 1
    )
    hull = cv2.dilate(hull, np.ones((9, 9), np.uint8)) > 0
    for kind, out in scene["alone"].items():
        changed = (out != img).any(-1)
        assert changed.sum() > 30, kind
        assert not (changed & ~hull).any(), kind
    rec = {r["kind"]: r for r in scene["report"].drawn[0]["records"]}
    assert rec["moles"]["moles_drawn"] == 2
    assert rec["blemishes"]["blemishes_drawn"] == 3
    assert rec["freckles"]["program_marks_drawn"] > 0


def test_a_saved_layer_redraws_the_same_bytes(scene):
    """Layers read back from JSON and the map read back from disk draw the picture bit for bit."""
    stack = [
        StackEntry(
            json.loads(json.dumps(e.layer)),
            e.strength,
            load_maps(scene["path"], scene["sha"]) if e.maps else None,
        )
        for e in scene["stack"]
    ]
    out, _ = apply(scene["img"], [scene["lm"]], stack)
    assert np.array_equal(out, scene["out"])


def test_switching_a_layer_off_changes_no_pixel_it_never_drew(scene):
    img, alone = scene["img"], scene["alone"]
    drawn = [
        (k, alone[k], None if k == "freckles" else _cover_of(scene, k))
        for k in ("freckles", "moles", "blemishes")
    ]
    full = compose(img, drawn)
    assert np.array_equal(full, scene["out"])
    for i, (kind, out, _) in enumerate(drawn):
        untouched = (out == img).all(-1)
        rest = drawn[:i] + drawn[i + 1 :]
        assert np.array_equal(full[untouched], compose(img, rest)[untouched]), kind
        assert np.array_equal(compose(img, [drawn[i]]), out), kind


def test_a_cached_drawing_gives_the_same_bytes_and_redraws_only_what_changed(
    scene, monkeypatch
):
    """The preview keeps each layer's drawing: a repeat draws nothing again, and a changed strength redraws that
    layer alone, to the same bytes an uncached drawing gives."""
    cache = ArrayCache(1 << 30)
    first, _ = apply(scene["img"], [scene["lm"]], scene["stack"], cache=cache)
    assert np.array_equal(first, scene["out"])
    calls = []
    for name in ("draw_freckles", "draw_moles", "draw_blemishes"):
        real = getattr(A, name)
        monkeypatch.setattr(
            A,
            name,
            lambda *a, _real=real, _n=name, **k: calls.append(_n) or _real(*a, **k),
        )
    again, _ = apply(scene["img"], [scene["lm"]], scene["stack"], cache=cache)
    assert calls == [] and np.array_equal(again, scene["out"])
    stack = [StackEntry(e.layer, 0.6 if e.layer["kind"] == "moles" else e.strength, e.maps)
             for e in scene["stack"]]  # fmt: skip
    changed, _ = apply(scene["img"], [scene["lm"]], stack, cache=cache)
    assert calls == ["draw_moles"]
    assert not np.array_equal(changed, scene["out"])
    assert np.array_equal(changed, apply(scene["img"], [scene["lm"]], stack)[0])


def test_a_face_is_drawn_on_a_crop_to_the_bytes_of_the_whole_picture(scene):
    """apply draws only the part of the picture around the face. On a picture much larger than the face it gives
    the bytes draw_face gives on the whole picture, and leaves every pixel outside the crop as it was."""
    pad = 300
    img = cv2.copyMakeBorder(scene["img"], pad, pad, pad, pad, cv2.BORDER_REFLECT)
    lm = scene["lm"]
    moved = FaceLandmarks(lm68=lm.lm68 + [pad, pad, 0], lm106=lm.lm106 + pad)
    face = G.fit_face(moved.lm68, moved.lm106)
    x0, y0, x1, y1 = A._crop_box(face, img.shape)
    assert (x1 - x0) * (y1 - y0) < 0.6 * img.shape[0] * img.shape[1]
    measured = []
    real = A.edge_sigma

    def edge_sigma(picture, region, rule=None):
        measured.append(picture.shape)
        return real(picture, region, rule)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(A, "edge_sigma", edge_sigma)
        out, report = apply(img, [moved], scene["stack"], cache=ArrayCache(1 << 30))
    assert report.skipped == []
    # The blur is measured on the whole picture: its edge finder follows edges past any crop.
    assert measured and set(measured) == {img.shape}
    assert np.array_equal(out, draw_face(img, face, scene["stack"])[0])
    outside = np.ones(img.shape[:2], bool)
    outside[y0:y1, x0:x1] = False
    assert np.array_equal(out[outside], img[outside])
    assert not np.array_equal(out, img)


def _smeared(img, length, angle_deg):
    """img smeared along a straight line of length px at angle_deg: a motion blur."""
    k = np.zeros((length, length), np.float32)
    c = (length - 1) / 2
    dx, dy = c * np.cos(np.radians(angle_deg)), c * np.sin(np.radians(angle_deg))
    cv2.line(k, (round(c - dx), round(c - dy)), (round(c + dx), round(c + dy)), 1.0, 1)
    return cv2.filter2D(img, -1, k / k.sum(), borderType=cv2.BORDER_REFLECT)


@pytest.mark.parametrize("angle", [0, 90])
def test_a_motion_blurred_face_reads_as_blurred_as_it_looks(scene, angle):
    """A motion blur smears the edges across it and leaves the edges along it sharp. Read over all edges at once,
    the sharp ones set the reading and a smeared face read as nearly sharp, so freckles drawn to it looked painted
    on. Read per edge direction, the face reads at least most of the round blur with the smear's mean variance
    (length^2 / 24 per axis) added to its own."""
    img, face = scene["img"], scene["face"]
    region = G.face_region(face, img.shape)
    length = 25
    want = float(np.hypot(edge_sigma(img, region)[0], length / np.sqrt(24)))
    got = edge_sigma(_smeared(img, length, angle), region)[0]
    assert 0.8 * want <= got <= 1.5 * want, (angle, got, want)


@pytest.mark.parametrize("sigma", [2.0, 3.0, 6.0])
def test_a_round_blur_reads_its_size(scene, sigma):
    """A Gaussian blur reads its own size, added to the face's, within a fifth. At 6 px this face's edges are too
    faint for the edge finder at full size (it found none before), so they are read on a smaller copy."""
    img, face = scene["img"], scene["face"]
    region = G.face_region(face, img.shape)
    want = float(np.hypot(edge_sigma(img, region)[0], sigma))
    got = edge_sigma(cv2.GaussianBlur(img, (0, 0), sigma), region)[0]
    assert abs(got / want - 1) < 0.2, (sigma, got, want)


def test_a_sharp_face_reads_as_it_did_over_all_its_edges(scene):
    """Reading the edge directions apart changes little on a sharp face: within 0.05 px of the reading over all its
    edges at once (what a face with too few edges in every direction is still read by)."""
    img, face = scene["img"], scene["face"]
    region = G.face_region(face, img.shape)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(C, "BLUR_MIN_EDGES", 10**9)
        pooled = edge_sigma(img, region)[0]
    assert abs(edge_sigma(img, region)[0] - pooled) < 0.05


@pytest.mark.parametrize(
    "coarse, want_used",
    [((1.0, 10), 4 * 40), ((2.0, 10), 4 * 10)],
    ids=["full-size reading kept", "smaller-copy reading kept"],
)
def test_each_edge_direction_is_counted_once(coarse, want_used):
    """A direction that reads above BLUR_LEVEL_LIMITS is read again on a smaller copy and keeps the larger of its two
    readings. The edges it reports are those of the reading it keeps, not the sum of both levels."""
    levels = iter([[(2.0, 40)] * C.EDGE_BINS, [coarse] * C.EDGE_BINS])

    def fake_reads(g, region, rule):
        return next(levels), (1.0, 1), 1

    img = np.full((64, 64, 3), 128, np.uint8)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(C, "_edge_reads", fake_reads)
        _, used = edge_sigma(img, np.ones((64, 64), bool))
    assert used == want_used


def test_each_freckles_colour_is_blurred_with_its_darkness(scene):
    """On a blurred face each freckle's colour spreads with its darkness. Its colour fields held its own colour to
    its unblurred outline and the neutral colour past it, so on a blurred face the colour stopped in a hard ring
    round each soft freckle. Blurred by 4 px, no field steps by more than 0.3 of its range between neighbouring
    pixels where the freckles darken (it stepped by about 0.6 to 0.8 of it)."""
    img, face = scene["img"], scene["face"]
    r = default_rule("freckles")
    marks = face_marks(1.5, 96, 98, r)
    F = L.colour_fields(img.shape, 1.0)
    D, n = L.marks_darkness(marks, face, img.shape, 4.0, r, None, F, (0.5, 2.0))
    assert n > 100
    live = D > 0.05 * D.max()
    for name, f in zip(("chroma", "hue", "colour"), F):
        down = np.abs(np.diff(f, axis=0))[live[1:] & live[:-1]]
        across = np.abs(np.diff(f, axis=1))[live[:, 1:] & live[:, :-1]]
        spread = float(f[live].max() - f[live].min())
        assert spread > 0, name
        assert max(down.max(), across.max()) <= 0.3 * spread, name


def _toned(img, tint):
    """img as black and white, toned by a CIELAB (a*, b*) tint."""
    grey = cv2.cvtColor(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY), cv2.COLOR_GRAY2BGR)
    if tint == (0.0, 0.0):
        return grey
    lab = bgr_to_lab(grey).astype(np.float64)
    lab[..., 1:] += tint
    return np.clip(np.round(lab_to_bgr255(lab)), 0, 255).astype(np.uint8)


def _darkened(img, out):
    return bgr_to_lab(img)[..., 0] - bgr_to_lab(out)[..., 0] > 3


def test_a_black_and_white_picture_gets_no_colour_from_the_layers(scene):
    """On a black and white picture the layers change lightness only: the freckles drew brown on a grey face.
    Every pixel stays grey (its three channels equal) while the freckles, moles and blemishes still darken it."""
    grey = _toned(scene["img"], (0.0, 0.0))
    out, report = apply(grey, [scene["lm"]], scene["stack"])
    assert report.skipped == []
    assert _darkened(grey, out).sum() > 1000
    assert (out.max(axis=-1) == out.min(axis=-1)).all()


def test_a_slightly_toned_picture_keeps_its_own_tint(scene):
    """A black and white picture toned a little counts as grey: the layers keep each pixel's own a* and b*, within
    the rounding of 8-bit colour."""
    toned = _toned(scene["img"], (1.5, 4.0))
    out, _ = apply(toned, [scene["lm"]], scene["stack"])
    dark = _darkened(toned, out)
    assert dark.sum() > 1000
    shift = np.abs(bgr_to_lab(out)[..., 1:] - bgr_to_lab(toned)[..., 1:])[dark]
    assert shift.max() < 1.5


def test_a_colour_picture_still_gets_coloured_freckles(scene):
    """The plain skin of the drawn test face is one colour, but a colour: its freckles still gain chroma."""
    img, out = scene["img"], scene["alone"]["freckles"]
    dark = _darkened(img, out)
    a, b = bgr_to_lab(img), bgr_to_lab(out)
    gain = np.hypot(b[..., 1], b[..., 2]) - np.hypot(a[..., 1], a[..., 2])
    assert dark.sum() > 1000
    assert float(np.abs(gain[dark]).mean()) > 2.0


def test_a_drop_converts_only_its_box_and_gives_the_whole_pictures_bytes():
    """apply_drop works on the box where the drop is not zero; the bytes are those of converting every pixel."""
    rng = np.random.default_rng(3)
    img = rng.integers(0, 256, (90, 120, 3), dtype=np.uint8)
    D = np.zeros((90, 120), np.float32)
    D[20:50, 30:75] = rng.uniform(
        0.2, 0.9, (30, 45)
    )  # hard edges: every edge pixel changes
    tint = (0.2, -0.3)
    lab = bgr_to_lab(img).astype(np.float64)
    dL = (lab[..., 0] + 16.0) * (np.power(1.0 - D, 2.2 / 3.0) - 1.0)
    lab[..., 0] += dL
    lab[..., 1] += tint[0] * dL
    lab[..., 2] += tint[1] * dL
    whole = np.clip(np.round(lab_to_bgr255(lab)), 0, 255).astype(np.uint8)
    out = apply_drop(img, D, tint)
    assert np.array_equal(out, whole)
    assert (out != img).any(-1)[20:50, 30:75].all()
    assert np.array_equal(apply_drop(img, np.zeros_like(D), tint), img)


def test_the_crop_margin_holds_the_largest_marks_window(scene):
    """A mark whose drawing window runs off the picture is not drawn, so the crop must hold every window the
    picture holds. Marks sit on the mesh, inside the grown mesh's box, so the margin past that box must be wider
    than the largest window mark_layers opens: a mole or blemish of the largest size check_layer allows, at the
    largest blur, with its outline grown by its harmonics. Raising the size cap or narrowing the margin fails here.
    """
    face = scene["face"]
    margin = A.CROP_MARGIN * face.width + A.CROP_PAD
    rho = 0.5 * 20.0 * face.px_per_mm  # check_layer allows d_mm up to 20
    for kind in ("moles", "blemishes"):
        r = default_rule(kind)
        blur = max(r["face_blur"]["cal_true"])
        if kind == "moles":
            records = [mole_shape_record(f"m{i}", r) for i in range(50)]
        else:
            records = [blemish_shape_record(dict(kind=k, seed=i), r)
                       for k in r["kinds"] for i in range(50)]  # fmt: skip
        grow = max(1.0 + sum(abs(a) for a in rec["amps"]) for rec in records)
        window = r["window"] * rho * grow + r["window_pad"] + 3 * blur + 2
        assert window < margin, (kind, window, margin)
    # A raised blemish's grain is read in a ring round it. Only varied kinds are raised, and the variation caps
    # their size, so the ring of the largest one must fit too.
    lt = default_rule("blemishes")["light"]
    raised = {
        k for k, v in default_rule("blemishes")["kinds"].items() if v["height"] > 0
    }
    assert raised <= set(lt["soft"]["kinds"])
    rho = 0.5 * lt["soft"]["d_mm"][1] * face.px_per_mm
    s = lt["grain_face_px"] / face.width
    ring = lt["grain_ring"][1] * rho + (4 * lt["grain_blur"] + 2) / s + 2
    assert ring < margin, (ring, margin)


def test_a_large_mole_on_the_jaw_draws_the_bytes_of_the_whole_picture(scene):
    pad = 300
    img = cv2.copyMakeBorder(scene["img"], pad, pad, pad, pad, cv2.BORDER_REFLECT)
    lm = scene["lm"]
    moved = FaceLandmarks(lm68=lm.lm68 + [pad, pad, 0], lm106=lm.lm106 + pad)
    face = G.fit_face(moved.lm68, moved.lm106)
    jaw = [dict(id=f"j{i}", u=float(G.UV_PX[v, 0]), v=float(G.UV_PX[v, 1]), d_mm=20.0)
           for i, v in enumerate((172, 397))]  # fmt: skip
    stack = [StackEntry(new_layer("moles", moles=jaw), 0.65)]
    out, report = apply(img, [moved], stack)
    assert report.drawn[0]["records"][0]["moles_drawn"] >= 1
    assert np.array_equal(out, draw_face(img, face, stack)[0])


def test_layer_order_does_not_change_the_picture(scene):
    out, _ = apply(scene["img"], [scene["lm"]], list(reversed(scene["stack"])))
    assert np.array_equal(out, scene["out"])


def _cover_of(scene, kind):
    entry = next(e for e in scene["stack"] if e.layer["kind"] == kind)
    s = edge_sigma(
        scene["img"], G.face_region_rounded(scene["face"], scene["img"].shape)
    )[0]
    draw = draw_moles if kind == "moles" else draw_blemishes
    out, cover, _ = draw(scene["img"], scene["face"], entry.layer, entry.strength, s)
    assert np.array_equal(out, scene["alone"][kind])
    return cover


@pytest.mark.parametrize(
    "kind, strength",
    [
        ("freckles", 1.51),
        ("freckles", -0.1),
        ("moles", 0.39),
        ("moles", 0.86),
        ("blemishes", 1.5),
        ("moles", True),
    ],
)
def test_strength_outside_the_approved_range_is_refused(kind, strength):
    with pytest.raises(ValueError):
        check_strength(kind, strength)


def test_more_and_smaller_freckles_extend_the_original_pattern():
    rule = default_rule("freckles")
    old = L.face_marks(1.10, 96, 98, rule)
    more = L.face_marks(1.96, 96, 98, rule)
    assert len(more) > 1.9 * len(old)
    middle = L.face_marks(1.53, 96, 98, rule)
    assert len(old) < len(middle) < len(more)
    np.testing.assert_array_equal(middle[: len(old)], old)
    np.testing.assert_array_equal(more[: len(middle)], middle)
    # Past 1.96 a second pool adds more, keeping every lower amount's freckles unmoved.
    higher, top = L.face_marks(6.0, 96, 98, rule), L.face_marks(20.0, 96, 98, rule)
    assert len(more) < len(higher) < len(top) and len(top) > 4 * len(more)
    np.testing.assert_array_equal(higher[: len(more)], more)
    np.testing.assert_array_equal(top[: len(higher)], higher)
    assert len(L.nose_marks(82, 2, rule)) > len(L.nose_marks(82, 1, rule))
    small = L.face_marks(1.10, 96, 98, rule, dict(size=-0.1, uneven=0))
    np.testing.assert_allclose(small[:, 2], old[:, 2] * 0.9)


def test_larger_blemishes_cover_more_skin_without_changing_the_records(scene):
    layer = _layers("unused")[2]
    original = copy.deepcopy(layer)
    img, face = scene["img"], scene["face"]
    cover = draw_blemishes(img, face, layer, 1, 0)[1]
    enlarged = draw_blemishes(img, face, dict(layer, size_scale=1.75), 1, 0)[1]
    assert enlarged.sum() > 2 * cover.sum() > 0
    assert layer == original


def test_strength_at_the_approved_limits_is_accepted():
    for kind, lo, hi in (
        ("freckles", 0.0, 1.5),
        ("moles", 0.40, 0.85),
        ("blemishes", 0.0, 1.0),
    ):
        check_strength(kind, lo)
        check_strength(kind, hi)


@pytest.mark.parametrize(
    "kind, path, value",
    [
        ("freckles", ("amount",), 80.01),
        ("freckles", ("nose",), 2.01),
        ("freckles", ("seeds", "nose"), 1.5),
        ("freckles", ("size",), 1.01),
        ("freckles", ("size",), -0.61),
        ("blemishes", ("size_scale",), 1.76),
        ("blemishes", ("size_scale",), 0.99),
        ("freckles", ("uneven",), -0.01),
        ("freckles", ("colour",), "0.5"),
        ("freckles", ("draw", "dials", "colour", "chroma"), None),
        (
            "moles",
            ("moles",),
            [dict(id=f"m{i}", u=500.0, v=600.0, d_mm=3.0) for i in range(4)],
        ),
        ("moles", ("moles",), [dict(id="m1", u=500.0, v=600.0, d_mm=3.0)] * 2),
        ("moles", ("moles",), [dict(id="m1", u=1200.0, v=600.0, d_mm=3.0)]),
        (
            "blemishes",
            ("blemishes",),
            [dict(id="b", kind="scar", u=500.0, v=600.0, d_mm=3.0, seed=1)],
        ),
        ("blemishes", ("draw", "kinds"), None),
        ("blemishes", ("draw", "light", "lift_deg"), 40.5),
        ("blemishes", ("draw", "light", "lift_deg"), -1.0),
        ("blemishes", ("draw", "light", "highlight"), None),
        ("blemishes", ("draw", "light", "dark_k"), [1.0, 1.0]),
        ("moles", ("schema",), 2),
        ("moles", ("draw", "window"), "2.5"),
        ("freckles", ("draw", "marks", "chroma"), None),
        ("freckles", ("seeds", "face"), -1),
        (
            "blemishes",
            ("blemishes",),
            [dict(id="b", kind="red", u=500.0, v=600.0, d_mm=3.0, seed=-5)],
        ),
        ("moles", ("moles",), ["m1"]),
        (
            "blemishes",
            ("blemishes",),
            [dict(id="b", kind="red", u=500.0, v=600.0, d_mm=3.0, seed=1)] * 2,
        ),
        (
            "blemishes",
            ("blemishes",),
            [dict(id="", kind="red", u=500.0, v=600.0, d_mm=3.0, seed=1)],
        ),
        (
            "blemishes",
            ("blemishes",),
            [dict(kind="red", u=500.0, v=600.0, d_mm=3.0, seed=1)],
        ),
    ],
)
def test_a_layer_outside_what_was_approved_is_refused(scene, kind, path, value):
    layer = copy.deepcopy(
        next(e.layer for e in scene["stack"] if e.layer["kind"] == kind)
    )
    check_layer(layer)
    target = layer
    for k in path[:-1]:
        target = target[k]
    if value is None:
        del target[path[-1]]
    else:
        target[path[-1]] = value
    with pytest.raises(ValueError):
        check_layer(layer)
    entry = StackEntry(layer, 1.0 if kind != "moles" else 0.5, scene["maps"])
    with pytest.raises(ValueError):
        apply(scene["img"], [scene["lm"]], [entry])


@pytest.mark.parametrize(
    "kind, path, value",
    [
        ("freckles", ("marks", "chroma"), 0.12),
        ("freckles", ("reference_strength",), 0.5),
        ("moles", ("reference_drop",), 0.4),
        ("moles", ("colour", "gain"), 0.2),
        ("blemishes", ("kinds", "faded", "drop"), 0.1),
        ("blemishes", ("light", "soft", "edge"), 1.0),
    ],
)
def test_the_stored_drawing_numbers_are_the_ones_drawn_with(scene, kind, path, value):
    """Changing a number in a layer's stored rule changes the picture: the applier reads the rule it was
    saved with, not this version's defaults."""
    entry = next(e for e in scene["stack"] if e.layer["kind"] == kind)
    layer = copy.deepcopy(entry.layer)
    target = layer["draw"]
    for k in path[:-1]:
        target = target[k]
    target[path[-1]] = value
    out, _ = draw_face(
        scene["img"], scene["face"], [StackEntry(layer, entry.strength, entry.maps)]
    )
    assert not np.array_equal(out, scene["alone"][kind])


def test_a_face_with_no_edges_is_left_as_it_was_and_reported(scene):
    flat = np.full_like(scene["img"], 160)
    out, report = apply(flat, [scene["lm"]], scene["stack"])
    assert out is flat
    assert report.drawn == []
    assert [s["ref"] for s in report.skipped] == ["synthetic"]
    assert "edge" in report.skipped[0]["reason"]


def test_a_freckle_map_changed_on_disk_is_refused(scene, tmp_path):
    path = tmp_path / "freckles.npz"
    path.write_bytes(scene["path"].read_bytes() + b"\0")
    with pytest.raises(ValueError, match="changed on disk"):
        load_maps(path, scene["sha"])


def test_an_empty_stack_changes_nothing(scene):
    out, report = apply(scene["img"], [scene["lm"]], [])
    assert out is scene["img"] and report.drawn == [] and report.skipped == []


@pytest.mark.parametrize("kind", ["moles", "blemishes"])
def test_a_mark_hides_freckles_only_where_it_drew(scene, kind):
    """A mark's cover is zero wherever its own drawing left the pixel as it was (a faint skirt that rounds
    away must not hide the freckles under it), and where it fully covers, the freckles do not show."""
    img = scene["img"]
    cover = _cover_of(scene, kind)
    untouched = (scene["alone"][kind] == img).all(-1)
    assert cover.max() == 1.0
    assert not cover[untouched].any()
    drawn = [(kind, scene["alone"][kind], cover)]
    with_freckles = compose(
        img, drawn + [("freckles", scene["alone"]["freckles"], None)]
    )
    full = cover >= 1.0
    assert np.array_equal(with_freckles[full], compose(img, drawn)[full])


def _shifted(lm, dy):
    return FaceLandmarks(
        lm68=lm.lm68 + [0, dy, 0], lm106=lm.lm106 + [0, dy], ref=lm.ref
    )


@pytest.mark.parametrize(
    "faces, face_shape",
    [
        (
            [
                FaceLandmarks(
                    lm68=np.zeros((68, 3)), lm106=np.zeros((80, 2)), ref="synthetic"
                )
            ],
            None,
        ),
        (
            [
                FaceLandmarks(
                    lm68=np.full((68, 3), np.nan),
                    lm106=np.zeros((106, 2)),
                    ref="synthetic",
                )
            ],
            None,
        ),
        (None, {"S": [1, 2]}),
        (None, [1, 2]),
    ],
)
def test_malformed_landmarks_or_face_shape_are_skipped_and_reported(
    scene, faces, face_shape
):
    faces = faces or [scene["lm"]]
    out, report = apply(scene["img"], faces, scene["stack"], face_shape=face_shape)
    assert out is scene["img"]
    assert [s["ref"] for s in report.skipped] == ["synthetic"]


def _edge_shift(scene):
    """How far to move the face down so its lowest visible skin vertex sits 0.25 px above the picture's
    bottom edge, where rounding it to a pixel would read one row past the picture."""
    face = scene["face"]
    vis = np.zeros(468, bool)
    vis[np.unique(G.TRIS[G.front_facing(face)])] = True
    uv = np.round(G.UV_PX).astype(int)
    vis &= SM.mole_skin()[uv[:, 1], uv[:, 0]] >= 0.5
    return SYNTHETIC_FACE_SIZE - 0.25 - face.pts[:468][vis, 1].max()


@pytest.mark.parametrize("extra", [0.0, 40.0])
def test_a_face_running_off_the_picture_is_drawn_or_reported_never_raised(scene, extra):
    lm = _shifted(scene["lm"], _edge_shift(scene) + extra)
    _, report = apply(scene["img"], [lm], scene["stack"][1:])
    assert len(report.drawn) + len(report.skipped) == 1


def _freckles_with(scene, **dials):
    entry = next(e for e in scene["stack"] if e.layer["kind"] == "freckles")
    layer = copy.deepcopy(entry.layer)
    layer.update(dials)
    return draw_face(scene["img"], scene["face"], [StackEntry(layer, 1.0, entry.maps)])[
        0
    ]


def test_a_freckle_layer_saved_before_the_dials_draws_as_it_did(scene):
    """A layer stored without size, uneven, colour or their drawing numbers still checks, and draws the same
    bytes as the dials at 0."""
    entry = next(e for e in scene["stack"] if e.layer["kind"] == "freckles")
    old = copy.deepcopy(entry.layer)
    del old["draw"]["dials"]
    assert not {"size", "uneven", "colour"} & set(old)
    check_layer(old)
    out = draw_face(scene["img"], scene["face"], [StackEntry(old, 1.0, entry.maps)])[0]
    assert np.array_equal(out, scene["alone"]["freckles"])
    assert np.array_equal(_freckles_with(scene, size=0.0, uneven=0.0, colour=0.0), out)


def test_the_freckle_dials_grow_clump_and_warm_the_freckles(scene):
    img = scene["img"]
    base = scene["alone"]["freckles"]
    lab0 = cv2.cvtColor(img, cv2.COLOR_BGR2LAB).astype(np.float32)

    def darkened(out):
        return (lab0[..., 0] - cv2.cvtColor(out, cv2.COLOR_BGR2LAB)[..., 0]) > 4

    def warmth(out):
        """Mean yellow-red shift (a* + b*) per unit of darkening where the freckles darken the skin."""
        d = cv2.cvtColor(out, cv2.COLOR_BGR2LAB).astype(np.float32) - lab0
        m = darkened(out)
        return float((d[..., 1][m] + d[..., 2][m]).sum() / -d[..., 0][m].sum())

    assert darkened(_freckles_with(scene, size=1.0)).sum() > darkened(base).sum()
    dials = dict(amount=1.10, nose=1.0, size=0.0, uneven=0.0, colour=0.0)
    rule = default_rule("freckles")
    small = face_marks(1.10, 96, 98, rule, dials)[:, 2]
    large = face_marks(1.10, 96, 98, rule, dict(dials, size=1.0))[:, 2]
    assert (
        small.max()
        <= L.FRECKLE_RANGES["sizes_mm"][
            1
        ]  # a few pass the top end, none the slider's top
        and np.percentile(small, 95) <= 1.05 * rule["scatter"]["d250"][1]
        and large.max() > 3.5
        and np.median(large) > 1.3 * np.median(small)
        and (large / small).max() <= 2.0 + 1e-9  # no freckle grows past twice its size
    )

    # Uneven takes away the 2.5 mm minimum gap of a layer saved before the bunch entry, so freckles now sit
    # closer than 1.5 mm, where none did.
    rule = _without({"draw": rule}, "bunch")["draw"]
    mm = SM.mm_per_map_px()

    def close(m):
        d = np.hypot(*(m[:, None, :2] - m[None, :, :2]).transpose(2, 0, 1))
        np.fill_diagonal(d, np.inf)
        near_mm = d.min(1) * mm[m[:, 1].astype(int), m[:, 0].astype(int)]
        return float((near_mm < 1.5).mean())

    assert close(face_marks(1.10, 96, 98, rule, dials)) == 0.0
    assert close(face_marks(1.10, 96, 98, rule, dict(dials, uneven=1.0))) > 0.1
    assert warmth(_freckles_with(scene, colour=1.0)) > warmth(base) + 0.3
    uneven = _freckles_with(scene, uneven=1.0)
    assert not np.array_equal(uneven, base)
    # The dials read their numbers from the layer's stored rule.
    entry = next(e for e in scene["stack"] if e.layer["kind"] == "freckles")
    layer = copy.deepcopy(entry.layer)
    layer["colour"] = 1.0
    layer["draw"]["dials"]["colour"]["hue_deg"] = 30.0
    out = draw_face(img, scene["face"], [StackEntry(layer, 1.0, entry.maps)])[0]
    assert not np.array_equal(out, _freckles_with(scene, colour=1.0))


def test_the_colour_swatches_warm_with_the_dial_and_follow_the_stored_rule():
    rule = default_rule("freckles")
    swatches = L.freckle_swatches(rule)
    assert len(swatches) == 101
    hexdigits = set("0123456789abcdef")
    assert all(
        len(s) == 7 and s[0] == "#" and set(s[1:]) <= hexdigits for s in swatches
    )

    def lab(hex_):
        rgb = [int(hex_[i : i + 2], 16) for i in (1, 3, 5)]
        return cv2.cvtColor(np.uint8([[rgb[::-1]]]), cv2.COLOR_BGR2LAB)[0, 0].astype(
            float
        )

    # The slider's top (2.5), where its swatches end. OpenCV's 8-bit a* and b* are offset by 128; the top is more
    # colourful and more yellow than colour 0. (A swatch is deep, so its colour has levelled off by colour 1.)
    grey, warm = lab(swatches[0]), lab(L.freckle_swatches(rule, 2.5)[-1])
    assert (
        np.hypot(warm[1] - 128, warm[2] - 128)
        > np.hypot(grey[1] - 128, grey[2] - 128) + 3
    )
    assert warm[2] > grey[2] + 3
    # A layer's own stored numbers set its swatches: colour 0 is the marks' colour, colour 1 the dial rule's.
    rule["dials"]["colour"]["hue_deg"] = 30.0
    other = L.freckle_swatches(rule)
    assert other[0] == swatches[0] and other[-1] != swatches[-1]


def test_the_bottom_of_the_nose_takes_freckles():
    """Real faces have freckles under the nose (0.41 of a face's mean density, measured once only the nostril
    openings were masked); the mask once left out the whole bottom of the nose, tip vertex 1 to the lip."""
    under = SM.part_masks()["underside"]
    assert float(SM.area()[under].sum()) > 1.5
    skin = SM.skin_mask()
    # The tip's lowest point, down the strip between the nostrils, and the mesh's nostril openings: the mesh's
    # nostrils are not exact, so only what is dark on the picture is spared (fade_in_nostrils).
    for v in (1, 19, 94, 2, *SM.HOLES[0], *SM.HOLES[1]):
        x, y = np.round(SM.UV_PX[v]).astype(int)
        assert skin[y, x] > 0.5, v
    for loop in SM.HOLES:  # program freckles may land there too
        x, y = np.round(SM.UV_PX[loop].mean(0)).astype(int)
        assert under[y, x]
    rule = default_rule("freckles")
    dials = dict(L.FRECKLE_PRESETS["rich"], size=0.0, colour=0.6)
    marks = np.vstack(
        [face_marks(40.0, 5, 6, rule, dials), L.nose_marks(7, 3.0, rule, dials)]
    )
    assert (L._labels(marks) == "underside").sum() >= 20


def test_layers_fade_out_in_the_nostrils_dark_and_nowhere_else():
    """A layer's change is blended back to the picture where the bottom of the nose is dark against the skin round
    it (an opening), kept where it is skin or a broad shadow, and the rest of the face is not touched."""
    lm = synthetic_face_landmarks()
    face = G.fit_face(lm.lm68, lm.lm106)
    img = np.full(
        (SYNTHETIC_FACE_SIZE, SYNTHETIC_FACE_SIZE, 3), (150, 170, 205), np.uint8
    )
    hole = tuple(np.round(face.pts[SM.HOLES[0]].mean(0)).astype(int))
    shade = tuple(np.round(face.pts[SM.HOLES[1]].mean(0)).astype(int))
    cv2.circle(
        img, hole, 4, (25, 25, 30), -1
    )  # a nostril: far darker than the skin round it
    cv2.circle(img, shade, 9, (110, 125, 150), -1)  # broad shading: a little darker
    img = cv2.GaussianBlur(img, (0, 0), 1.0)
    out = np.clip(img.astype(int) - 30, 0, 255).astype(
        np.uint8
    )  # a layer that darkens everywhere
    res = L.fade_in_nostrils(img, out, face)
    assert np.abs(res[hole[::-1]].astype(int) - img[hole[::-1]]).max() <= 2
    assert np.array_equal(res[shade[::-1]], out[shade[::-1]])
    # Just outside the bottom of the nose (inside the box the fade reads), and the forehead: untouched.
    pad = max(int(round(L.NOSTRIL_FADE["pad"] * face.width)), 1)
    x0, y0 = np.floor(face.pts[SM.NOSE_BOTTOM].min(0)).astype(int) - pad - 1
    for x, y in ((x0, y0), tuple(np.round(face.pts[10]).astype(int))):
        assert np.array_equal(res[y, x], out[y, x]), (x, y)


def test_freckles_show_between_the_brow_hairs_and_not_on_them():
    """Real freckles carry on under the brows: over a brow a layer keeps its change on the skin between the hairs
    and gives the hairs back as they were; off the brows nothing changes. The parser no longer calls brows not
    skin."""
    assert 2 not in L.NOT_SKIN_CLASSES and 3 not in L.NOT_SKIN_CLASSES
    lm = synthetic_face_landmarks()
    face = G.fit_face(lm.lm68, lm.lm106)
    img = np.full(
        (SYNTHETIC_FACE_SIZE, SYNTHETIC_FACE_SIZE, 3), (150, 170, 205), np.uint8
    )
    brow = np.round(face.pts[SM.LOOPS["brow_l"], :2]).astype(np.int32)
    x0, y0 = brow.min(0)
    x1, y1 = brow.max(0)
    for x in range(x0, x1, 8):  # brow hairs: dark strokes with skin between them
        cv2.line(img, (x, y0), (x + 2, y1), (40, 45, 55), 1)
    out = np.clip(img.astype(int) - 30, 0, 255).astype(
        np.uint8
    )  # a layer that darkens everywhere
    res = L.fade_on_brow_hair(img, out, face)
    inside = np.zeros(img.shape[:2], np.uint8)
    cv2.fillPoly(inside, [brow], 1)
    hair = (inside > 0) & (img[..., 0] < 60)
    skin = (inside > 0) & (img[..., 0] == 150)
    # Away from the hairs' kept edge (a hair is kept a px wider than it is, then softened).
    skin &= cv2.erode(skin.astype(np.uint8), np.ones((7, 7), np.uint8)) > 0
    assert hair.sum() > 20 and skin.sum() > 20
    assert np.abs(res[hair].astype(int) - img[hair]).max() <= 3
    assert (res[skin].astype(int) - out[skin]).max() <= 2
    forehead = tuple(np.round(face.pts[10]).astype(int))
    assert np.array_equal(res[forehead[1], forehead[0]], out[forehead[1], forehead[0]])


def test_every_freckle_part_has_skin_to_place_marks_on():
    """The program freckles spread each part's count over its area; the parts are fixed regions of the
    face map (not of a picture), so none may be empty."""
    area = SM.area()
    for masks in (SM.nose_part_masks(), SM.part_masks()):
        for name, mask in masks.items():
            assert float(area[mask].sum()) > 1.0, name


# ---- blemish light -------------------------------------------------------------------------------------------


def _old_draw_blemishes(img, face, layer, strength, s_face):
    """The blemish drawing as it was before the light rule, copied: the bytes a layer saved then must keep."""
    r = layer["draw"]
    recs = layer["blemishes"]
    b, mean = L.light(img, face, r)
    extra = float(np.sqrt(max(s_face**2 - r["psf_px"] ** 2, 0.0)))
    proj, skin_px = L._skin_and_proj(recs, face, img.shape)
    drawn = []
    for rec, pr in zip(recs, proj):
        k = r["kinds"][rec["kind"]]
        m = dict(u=rec["u"], v=rec["v"], d_mm=rec["d_mm"], rec=blemish_shape_record(rec, r),
                 drop=k["drop"] * strength, height=k["height"], edge=r["edge"] * k["edge"])  # fmt: skip
        Di, Ti, seen = L.mark_layers(
            [m], face, img.shape, b, mean, extra, r, [pr], skin_px
        )
        if seen[0] and Di.max() > 0:
            drawn.append((rec, Di, Ti))
    Tt = sum((Ti for _, _, Ti in drawn), np.zeros(img.shape[:2], np.float32))
    out = np.clip(
        np.round(img.astype(np.float32) * (1.0 + Tt[..., None])), 0, 255
    ).astype(np.uint8)
    for rec, Di, _ in drawn:
        mode, val = r["kinds"][rec["kind"]]["colour"]
        tint = (
            L.target_tint(img, Di, val, r["colour"]["red"])
            if mode == "target"
            else tuple(val)
        )
        out = apply_drop(out, Di, tint, r["exponent"])
    return out


@pytest.fixture(scope="module")
def lit_scene(scene):
    """The synthetic face lit strongly from one side, with red blemishes on both cheeks, raised high enough
    (the stored dome height) for their shading to be measured."""
    img0, face = scene["img"], scene["face"]
    ramp = np.linspace(1.35, 0.65, img0.shape[1])[None, :, None]
    img = np.clip(img0.astype(np.float32) * ramp, 0, 255).astype(np.uint8)
    s_face = edge_sigma(img, G.face_region_rounded(face, img.shape))[0]
    uv = G.UV_PX
    recs = [dict(id=f"b{i}", kind="red", u=float(uv[v, 0]), v=float(uv[v, 1]), d_mm=4.0, seed=i)
            for i, v in enumerate((205, 425, 50, 280))]  # fmt: skip
    lt = default_rule("blemishes")["light"]
    rho = [
        0.5 * L.soft_variation(rec, L.BLEMISH_KINDS["red"], lt)[0] * face.px_per_mm
        for rec in recs
    ]
    proj = G.project([(rec["u"], rec["v"]) for rec in recs], face, img.shape)

    def draw(strength=1.0, red=None, **light):
        layer = new_layer("blemishes", blemishes=recs)
        layer["draw"]["kinds"]["red"].update({"height": 3.0, **(red or {})})
        layer["draw"]["light"].update(light)
        return draw_blemishes(img, face, layer, strength, s_face)[0]

    return dict(
        img=img, face=face, s_face=s_face, recs=recs, rho=rho, proj=proj, draw=draw
    )


def _brightening(img, out):
    """The largest share by which the drawing brightens a channel: the relief's bright side, T."""
    return float((out.astype(np.float64) / np.maximum(img, 1) - 1.0).max())


def _highlight_centroids(scene_, out):
    """Per mark (x, y) offsets in radii of the centroid of where the drawing lightens L*, and its total."""
    lab0 = bgr_to_lab(scene_["img"]).astype(np.float64)[..., 0]
    d = np.clip(bgr_to_lab(out).astype(np.float64)[..., 0] - lab0, 0, None)
    yy, xx = np.mgrid[: d.shape[0], : d.shape[1]]
    rows = []
    for (x, y, _, _), rho in zip(scene_["proj"], scene_["rho"]):
        w = d * (np.hypot(xx - x, yy - y) <= 2.5 * rho)
        t = w.sum()
        rows.append(((w * xx).sum() / t - x) / rho if t else 0.0)
        rows[-1] = (rows[-1], ((w * yy).sum() / t - y) / rho if t else 0.0, float(t))
    return rows


def test_a_blemish_layer_saved_before_the_light_rule_draws_its_old_bytes(
    scene, lit_scene
):
    """A layer stored without the rule's light block still checks, and draws exactly what it drew then."""
    entry = next(e for e in scene["stack"] if e.layer["kind"] == "blemishes")
    for img, face, s_face, recs in (
        (scene["img"], scene["face"], None, entry.layer["blemishes"]),
        (lit_scene["img"], lit_scene["face"], lit_scene["s_face"], lit_scene["recs"]),
    ):
        old = new_layer("blemishes", blemishes=recs)
        del old["draw"]["light"]
        check_layer(old)
        assert L.light_angle(old) is None
        if s_face is None:
            s_face = edge_sigma(img, G.face_region_rounded(face, img.shape))[0]
        for strength in (1.0, 0.4):
            out = draw_blemishes(img, face, old, strength, s_face)[0]
            assert np.array_equal(
                out, _old_draw_blemishes(img, face, old, strength, s_face)
            )
            new = new_layer("blemishes", blemishes=recs)
            assert not np.array_equal(
                out, draw_blemishes(img, face, new, strength, s_face)[0]
            )


def test_setting_the_light_angle_gives_an_old_layer_todays_rule():
    layer = new_layer("blemishes", blemishes=[])
    del layer["draw"]["light"]
    L.set_light_angle(layer, 12)
    assert layer["draw"]["light"] == dict(
        default_rule("blemishes")["light"], lift_deg=12.0
    )
    check_layer(layer)
    assert L.light_angle(layer) == 12.0


def test_the_light_is_the_side_light_lifted():
    """lifted keeps the fit's side part and replaces its "from above" part: level at 0 degrees, and at any angle
    above the mark (picture y points down), on the light's own side, with the side part's strength."""
    assert np.array_equal(L.lifted([0.3, -0.5, 0.2], 0.0)[[0, 2]], [0.3, 0.2])
    assert L.lifted([0.3, -0.5, 0.2], 0.0)[1] == 0.0
    for bx in (0.3, -0.3):
        b = L.lifted([bx, 0.4, 0.2], 20.0)
        assert (
            np.isclose(np.hypot(b[0], b[1]), 0.3)
            and b[1] < 0
            and np.sign(b[0]) == np.sign(bx)
        )
        assert np.isclose(np.degrees(np.arctan2(-b[1], abs(b[0]))), 20.0)
    lum = np.array([[10.0, 50.0, 90.0]])
    assert [L.lit_share(lum, x, 0, 10, 90) for x in (0, 1, 2, 5, -1)] == [
        0.0,
        0.5,
        1.0,
        0.0,
        0.0,
    ]


def test_blemish_highlights_sit_above_the_mark_and_on_the_lit_cheek(lit_scene):
    up = _highlight_centroids(
        lit_scene, lit_scene["draw"](red=dict(drop=1e-4), highlight=1.0)
    )
    level = _highlight_centroids(
        lit_scene, lit_scene["draw"](red=dict(drop=1e-4), highlight=1.0, lift_deg=0.0)
    )
    lit = [i for i, (_, _, t) in enumerate(up) if t > 100]
    assert len(lit) >= 2
    for i in lit:
        assert up[i][1] < -0.15 and abs(level[i][1]) < 0.05, (i, up[i], level[i])
    # The marks on the shadowed cheek get a small part of the lit cheek's highlight.
    lum, _, v = L._skin_light(
        lit_scene["img"], lit_scene["face"], default_rule("blemishes")
    )
    lo, hi = np.percentile(v, [10, 90])
    share = [L.lit_share(lum, x, y, lo, hi) for x, y, _, _ in lit_scene["proj"]]
    dark = [i for i in range(len(share)) if share[i] < 0.3]
    assert dark and all(share[i] > 0.7 for i in lit)
    assert max(up[i][2] for i in dark) < 0.2 * min(up[i][2] for i in lit)


def test_the_highlight_is_a_quarter_and_strength_fades_the_relief(lit_scene):
    img, draw = lit_scene["img"], lit_scene["draw"]
    full = _brightening(img, draw(red=dict(drop=1e-4), highlight=1.0))
    quarter = _brightening(img, draw(red=dict(drop=1e-4)))
    faded = _brightening(img, draw(strength=0.25, red=dict(drop=1e-4)))
    assert full > 0.05
    tol = 1.0 / 60  # one 8-bit step on the darkest skin channel the marks sit on
    assert quarter <= 0.25 * full + tol and quarter > 0.1 * full
    assert faded <= 0.25 * quarter + tol
    # The dark side stays whole at a quarter highlight.
    lab0 = bgr_to_lab(img).astype(np.float64)[..., 0]
    deepest = [float((bgr_to_lab(o).astype(np.float64)[..., 0] - lab0).min())
               for o in (draw(red=dict(drop=1e-4), highlight=1.0), draw(red=dict(drop=1e-4)))]  # fmt: skip
    assert deepest[0] < -5 and abs(deepest[0] - deepest[1]) < 0.5


def test_the_blemish_dark_side_is_brown_and_its_relief_stays_near_the_mark(lit_scene):
    img, draw = lit_scene["img"], lit_scene["draw"]
    lab0 = bgr_to_lab(img).astype(np.float64)
    brown = bgr_to_lab(draw(red=dict(drop=1e-4))).astype(np.float64)
    grey = bgr_to_lab(draw(red=dict(drop=1e-4), dark_k=[1.0, 1.0, 1.0])).astype(
        np.float64
    )
    dark = (grey[..., 0] - lab0[..., 0]) < -1.0
    assert dark.sum() > 50
    assert (brown[..., 2] - grey[..., 2])[dark].mean() > 1.5  # more yellow
    assert abs((brown[..., 0] - grey[..., 0])[dark].mean()) < 0.5  # as dark
    # Nothing the relief changes lies farther than 3 radii from a mark (its dome has sd 0.5 radii).
    full, flat = draw(), draw(red=dict(height=0.0))
    changed = (full != flat).any(-1)
    yy, xx = np.mgrid[: img.shape[0], : img.shape[1]]
    near = np.min([np.hypot(xx - x, yy - y) / rho
                   for (x, y, _, _), rho in zip(lit_scene["proj"], lit_scene["rho"])], axis=0)  # fmt: skip
    assert changed.sum() > 100 and near[changed].max() <= 3.0
    # The relief is softened on smooth skin: the synthetic skin is smooth, so the blur changes the picture.
    assert not np.array_equal(full, draw(relief_blur_max=0.0))


def test_only_the_varied_kinds_vary_and_always_the_same_way():
    lt = default_rule("blemishes")["light"]
    kinds = default_rule("blemishes")["kinds"]
    assert (
        L.soft_variation(dict(kind="faded", seed=3, d_mm=3.0), kinds["faded"], lt)
        is None
    )
    seen = set()
    for seed in range(200):
        rec = dict(kind="red", seed=seed, d_mm=3.0)
        d, f, tint, edge = L.soft_variation(rec, kinds["red"], lt)
        assert (d, f, tint, edge) == L.soft_variation(rec, kinds["red"], lt)
        assert 2.0 <= d <= 4.5 and 0.45 <= f <= 0.85 and edge == 2.0
        assert -2.2 * 1.1 <= tint[0] <= -2.2 * 0.7 and -0.6 <= tint[1] <= 0.1
        seen.add(round(d, 3))
    assert len(seen) > 100


def test_moles_never_take_the_blemish_light_rule(scene):
    """The light rule is the blemishes' alone: a mole layer carrying it is refused, so moles draw as before."""
    assert "light" not in default_rule("moles")
    layer = copy.deepcopy(
        next(e.layer for e in scene["stack"] if e.layer["kind"] == "moles")
    )
    layer["draw"]["light"] = default_rule("blemishes")["light"]
    with pytest.raises(ValueError):
        check_layer(layer)


# ---- the centre rule and the hairline fade (research ideas 64 and 66) -----------------------------------------

HAIR_ROW = -60.0  # the synthetic pictures' hairline, a face-map row: a high forehead
TALL_PAD = 260  # rows of skin added above the synthetic picture, so its forehead reaches the hairline


def _hair_above(row):
    """A stand-in for the face parser: hair wherever the grown mesh lands above face-map row ``row``."""

    def parse(img, face, classes):
        uv, landed = G.wrap_ext(L._coord_tex(), G.ExtFace(face), img.shape)
        return (landed > 0.5) & (uv[..., 1] < row)

    return parse


@pytest.fixture(scope="module", autouse=True)
def _synthetic_hair():
    """The parser is a 53 MB download and these faces are drawn, not photographed: hair is a fixed map row.
    The 420 px scene's forehead stops below it, so that scene has no hairline."""
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(A, "parse_hair", _hair_above(HAIR_ROW))
        yield


@pytest.fixture(scope="module")
def tall(scene):
    """The synthetic face with skin added above it, up past the hairline."""
    img = cv2.copyMakeBorder(scene["img"], TALL_PAD, 0, 0, 0, cv2.BORDER_REPLICATE)
    lm = _shifted(scene["lm"], TALL_PAD)
    face = G.fit_face(lm.lm68, lm.lm106)
    return dict(img=img, face=face, maps=scene["maps"], stack=scene["stack"])


def _freckle_layer(scene, **over):
    entry = next(e for e in scene["stack"] if e.layer["kind"] == "freckles")
    layer = copy.deepcopy(entry.layer)
    layer.update(over)
    return layer


def _without(layer, *keys):
    old = copy.deepcopy(layer)
    for k in keys:
        del old["draw"][k]
    return old


def _map_rows(img, face):
    uv, landed = G.wrap_ext(L._coord_tex(), G.ExtFace(face), img.shape)
    return uv, landed > 0.5


def _per_cm2(rule, parts, seeds=((96, 98), (11, 12), (5, 6))):
    """Program freckles per cm2 of each part at amount 1.96, over the seeds."""
    area, masks = SM.area(), SM.part_masks()
    labels = [L._labels(face_marks(1.96, a, b, rule)) for a, b in seeds]
    return {
        p: sum(np.sum(x == p) for x in labels)
        / float(area[masks[p]].sum())
        / len(seeds)
        for p in parts
    }


def test_the_measured_density_places_freckles_as_real_faces_have_them():
    """Real faces (44,288 freckles, 87 people): the side of the face holds about four fifths of the outer cheek's
    density. The centre rule had the side cheek at a third of it."""
    d = _per_cm2(
        default_rule("freckles"),
        ["outer cheek", "side cheek"],
        [(s, s + 1) for s in range(1, 26)],
    )
    assert d["side cheek"] > 0.6 * d["outer cheek"], d


def test_the_measured_sizes_are_log_normal_from_one_draw_each():
    """By the measured rule a freckle's size is log-normal with the Size ends its 5th and 95th percentiles, as real
    freckles' are; a layer saved before the measured entry draws log-uniform between them. Each size takes one draw
    either way, so the freckles after it keep their places."""
    rule = default_rule("freckles")
    old = _without({"draw": rule}, "measured")["draw"]

    def sizes(r):
        rng = np.random.default_rng(1)
        s = np.array([L.size_draw(rng, 0.3, 3.5, r) for _ in range(4000)])
        return s, rng.random()

    new, after_new = sizes(rule)
    flat, after_flat = sizes(old)
    # The lower end is the 5th percentile; nothing passes the top end (the few past it read as splats).
    assert (
        abs(np.percentile(new, 5) / 0.3 - 1) < 0.06
        and new.max() <= 3.5
        and new.max() > 3.3
    )
    assert flat.min() >= 0.3 and flat.max() <= 3.5 and after_new == after_flat


def test_equal_size_ends_draw_instead_of_dividing_by_zero():
    """Both ends of the Size slider on one value, with the size dial grown: every freckle takes that size."""
    r = default_rule("freckles")
    r["scatter"]["d250"] = [1.0, 1.0]
    dials = dict(
        amount=1.96, nose=0.3, size=0.4, uneven=0.0, colour=0.6, paler=0.0, edges=0.5
    )
    face_mk = face_marks(1.96, 96, 98, r, dials)
    up = L.outer_marks(face_mk, [7, 96], dials, r)
    assert len(face_mk) and len(up)
    assert np.allclose(
        np.r_[face_mk[:, 2], up[:, 2]], L.grown(1.0, 0.4, 0.0, L.dial_rule(r)["size"])
    )


def test_large_ones_paler_and_the_edges_dial():
    """Paler 1: a freckle twice the layer's middle size is half as dark and one half the size twice as dark; 0
    leaves them. Edges 0, 0.5 and 1 are the smooth look, today's and the frayed look."""
    r = default_rule("freckles")
    r["scatter"]["d250"] = [0.5, 2.0]  # middle (geometric) 1.0 mm
    marks = np.array(
        [
            [500, 500, 2.0, 1, 0, 0.2],
            [500, 500, 0.5, 1, 0, 0.2],
            [500, 500, 1.0, 1, 0, 0.2],
        ]
    )
    np.testing.assert_allclose(L.paler_depth(marks, 1.0, r)[:, 5], [0.1, 0.4, 0.2])
    np.testing.assert_array_equal(L.paler_depth(marks, 0.0, r), marks)
    # A tiny one at the far end of wide sizes is never made darker than the Darkness slider's top.
    r["scatter"]["d250"] = [0.2, 5.0]
    tiny = L.paler_depth(np.array([[500, 500, 0.2, 1, 0, 0.4]]), 1.0, r)[:, 5]
    assert tiny[0] == pytest.approx(L.FRECKLE_RANGES["darkness"][1])
    assert L.edge_look(0.5) == (L.EDGE_NOISE, L.EDGE_SOFT, L.MOTTLE)
    assert L.edge_look(0.0) == L.EDGE_ENDS[0] and L.edge_look(1.0) == L.EDGE_ENDS[2]


def test_a_layer_saved_before_the_measured_entry_keeps_drawing_and_takes_it_when_changed():
    new = (
        "measured",
        "haze",
        "bunch",
        "depth_top",
        "tone",
    )
    layer = _without(_layers("0" * 64)[0], *new)
    check_layer(layer)
    L.pin_freckle_rule(layer)
    today = default_rule("freckles")
    assert all(layer["draw"][k] == today[k] for k in new)
    check_layer(layer)


def test_a_layer_saved_before_the_tone_entry_draws_as_it_did_and_keeps_its_density():
    """It draws the same tint on every skin until it is changed. Then it takes the tone, but keeps its own
    density."""
    layer = _without(_layers("0" * 64)[0], "tone")
    layer["draw"]["measured"]["density"]["coef"][0] = -1.1294  # the first study's
    check_layer(layer)
    assert L.tone_colour(layer["draw"], 30.0) == 1.0
    L.pin_freckle_rule(layer)
    check_layer(layer)
    assert layer["draw"]["tone"] == default_rule("freckles")["tone"]
    assert layer["draw"]["measured"]["density"]["coef"][0] == -1.1294


def _shaded(img, gain):
    return np.clip(img.astype(np.float32) * gain, 0, 255).astype(np.uint8)


def test_freckles_gain_less_colour_on_darker_skin_and_darken_it_as_much(scene):
    """Measured on 93 people: level from about L* 55 up, falling below it. The darkening does not change with it."""
    rule = default_rule("freckles")
    assert [L.tone_colour(rule, x) for x in (20, 40, 60, 90)] == [0.0, 0.0, 1.0, 1.0]
    assert 0.2 < L.tone_colour(rule, 47.5) < 0.5 and L.tone_colour(rule, np.nan) == 1.0
    layer = _freckle_layer(scene, amount=12.0, colours=[1.5, 1.5])
    plain = _without(layer, "tone")

    def draw(img, lay):
        entry = StackEntry(lay, 1.0, scene["maps"])
        return apply(img, [scene["lm"]], [entry])[0]

    # Light skin: the same bytes as a layer without the entry.
    assert L.face_tone(scene["img"], scene["face"], rule["picture_skin"]) > 60
    assert np.array_equal(draw(scene["img"], layer), draw(scene["img"], plain))
    dark = _shaded(scene["img"], 0.58)
    assert 40 < L.face_tone(dark, scene["face"], rule["picture_skin"]) < 48
    base = bgr_to_lab(dark)
    toned, same = (bgr_to_lab(draw(dark, lay)) - base for lay in (layer, plain))
    at = same[..., 0] < -3.0
    assert at.sum() > 200
    chroma = [np.hypot(d[..., 1], d[..., 2])[at].mean() for d in (toned, same)]
    assert chroma[0] < 0.5 * chroma[1], chroma
    assert abs(toned[..., 0][at].mean() - same[..., 0][at].mean()) < 0.3


def test_the_skin_tone_is_measured_once_for_a_picture_however_often_freckles_are_drawn(
    scene, monkeypatch
):
    """Every slider move draws freckles again, on a picture that another face's freckles may have changed. The tone is
    read from the picture as it was, once; a new picture is measured again."""
    calls, real = [], A.face_tone
    monkeypatch.setattr(A, "face_tone", lambda *a: calls.append(1) or real(*a))
    cache = ArrayCache(1 << 30)

    def stack(**over):
        return [StackEntry(_freckle_layer(scene, **over), 1.0, scene["maps"])]

    outs = []
    for amount in (2.0, 5.0, 9.0):
        drawn = apply(scene["img"], [scene["lm"]], stack(amount=amount), cache=cache)[0]
        # The next person's turn: the picture now holds the first one's freckles.
        outs.append(apply(drawn, [scene["lm"]], stack(amount=amount, nose=0.0), cache=cache,
                          original=scene["img"])[0])  # fmt: skip
    assert len(calls) == 1
    # The same bytes as without a cache.
    assert np.array_equal(outs[-1], apply(drawn, [scene["lm"]], stack(amount=9.0, nose=0.0),
                                          original=scene["img"])[0])  # fmt: skip
    calls.clear()
    apply(_shaded(scene["img"], 0.6), [scene["lm"]], stack(amount=9.0), cache=cache)
    assert len(calls) == 1


def _bunching(rule, seeds=(1, 2, 3)):
    """Full's program freckles over seeds: the dense parts' density over the sparse parts' as a share of the
    measured density's, and the cheeks' Clark-Evans ratio (1 random, below 1 bunched)."""
    parts, area = SM.part_masks(), SM.area()
    yy, xx = np.mgrid[0 : G.MAP, 0 : G.MAP]
    w = L.face_weight(xx, yy, rule)

    def union(names):
        return np.any([parts[p] for p in names], axis=0)

    dense, sparse = (
        union(["inner cheek", "under eye"]),
        union(["wing", "lower side", "chin"]),
    )
    cheek = union(["inner cheek", "outer cheek", "cheek rest", "under eye"])

    def mean_w(m):
        return float((w * area)[m].sum() / area[m].sum())

    mm, cheek_mm2 = (
        float(np.median(SM.mm_per_map_px()[cheek])),
        100 * float(area[cheek].sum()),
    )
    dials = dict(
        L.FRECKLE_PRESETS["rich"], size=0.0, colour=0.6, uneven=0.5
    )  # the clumping at work
    n_dense = n_sparse = 0
    ce = []
    for seed in seeds:
        mk = face_marks(dials["amount"], seed, seed + 1, rule, dials)
        uv = np.clip(np.round(mk[:, :2]).astype(int), 0, G.MAP - 1)
        n_dense += dense[uv[:, 1], uv[:, 0]].sum()
        n_sparse += sparse[uv[:, 1], uv[:, 0]].sum()
        pts = mk[cheek[uv[:, 1], uv[:, 0]], :2] * mm
        d = np.hypot(*(pts[:, None] - pts[None]).transpose(2, 0, 1))
        np.fill_diagonal(d, np.inf)
        ce.append(d.min(1).mean() / (0.5 / np.sqrt(len(pts) / cheek_mm2)))
    got = (n_dense / area[dense].sum()) / (n_sparse / area[sparse].sum())
    return got / (mean_w(dense) / mean_w(sparse)), float(np.mean(ce))


def test_the_freckles_places_are_made_once_for_every_amount_and_colour(monkeypatch):
    """Only the sizes, darkness, size and uneven settings scatter the face's freckles again."""
    L._centre_pool.cache_clear()
    calls, real = [], L._scatter
    monkeypatch.setattr(L, "_scatter", lambda *a, **k: calls.append(1) or real(*a, **k))
    rule, dials = default_rule("freckles"), dict(size=0.0, uneven=0.0)
    made = [face_marks(x, 96, 98, rule, dials) for x in (25.0, 12.0, 60.0)]
    made[0][:] = 0.0  # a caller's own copy: the pool is not changed by it
    assert len(calls) == 2  # the pool and the second pool past it
    again = face_marks(60.0, 96, 98, rule, dict(dials, colour=1.0, edges=0.1))
    assert len(calls) == 2 and np.array_equal(again, made[2])
    assert np.array_equal(again[: len(made[1])], made[1])
    face_marks(25.0, 96, 98, rule, dict(dials, uneven=0.5))
    assert len(calls) == 4


def test_a_map_freckle_gets_a_wider_fainter_browner_halo():
    # Real freckles fade out over a wider, fainter, browner rim; ours ended where their core did.
    mm = float(np.median(SM.mm_per_map_px()[SM.skin_mask() > 0.5]))
    s0 = (
        L.HALO_W0_MM / 2.355 / mm
    )  # a freckle of the halo's reference width, sd in map px
    yy, xx = np.mgrid[0:121, 0:121] - 60.0
    core = np.exp(-0.5 * (xx**2 + yy**2) / s0**2)
    ext = np.stack([-10.0 * core, -2.0 * core, -4.0 * core], -1).astype(np.float32)
    out = L.map_halo(ext, np.zeros(2, np.float32))
    np.testing.assert_allclose(out[60, 60], ext[60, 60])  # the core is the darker there
    # Past the core the halo is drawn: HALO_WIDTH x as wide and, at its middle, HALO_DEPTH x as dark.
    x = int(3 * s0)
    want = -10.0 * L.HALO_DEPTH * np.exp(-0.5 * (x / (s0 * L.HALO_WIDTH)) ** 2)
    np.testing.assert_allclose(out[60, 60 + x, 0], want, rtol=0.05)
    assert out[60, 60 + x, 0] < 3 * ext[60, 60 + x, 0]
    out_ab = out[60, 60 + x]
    np.testing.assert_allclose(
        out_ab[1:] / out_ab[0], L.HALO_COLOUR * np.array([0.2, 0.4]), rtol=1e-4
    )
    # With the dial's colour step, which the caller adds to the whole map, the halo stays HALO_COLOUR x as coloured.
    step = np.array([0.3, 0.5], np.float32)
    tinted = L.map_halo(ext, step)[60, 60 + x]
    whole = tinted[1:] + step * tinted[0]
    np.testing.assert_allclose(
        whole / tinted[0], L.HALO_COLOUR * (np.array([0.2, 0.4]) + step), rtol=1e-4
    )


def test_draw_freckles_puts_the_halo_on_the_map(scene, monkeypatch):
    calls, real = [], L.map_halo
    monkeypatch.setattr(
        L, "map_halo", lambda e, st: calls.append(e.shape) or real(e, st)
    )
    layer = _freckle_layer(scene)
    layer["draw"].pop("hairline", None)
    L.draw_freckles(scene["img"], scene["face"], layer, scene["maps"], 1.0, 1.0)
    assert calls == [scene["maps"]["ext"].shape]


def test_the_map_darkens_in_proportion_to_the_skin_so_it_shows_on_a_bright_nose(scene):
    face, shape = scene["face"], scene["img"].shape
    _, landed = G.wrap_fixed("ones", np.ones((G.MAP, G.MAP), np.float32), face, shape)
    img = np.full(shape, 120, np.uint8)
    img[:, shape[1] // 2 :] = 190
    by = L.by_skin_light(img, landed, face, 1.0)[..., 0]
    light = cv2.cvtColor(img, cv2.COLOR_BGR2LAB)[..., 0] / 2.55 + 16.0
    row, left, right = shape[0] // 2, 5, shape[1] - 5
    ratio = light[row, right] / light[row, left]
    assert ratio > 1.3
    np.testing.assert_allclose(by[row, right] / by[row, left], ratio, rtol=0.01)
    assert np.all(L.by_skin_light(img, landed, face, 0.0) == 1.0)


def test_freckles_bunch_without_moving_the_measured_density():
    """Real heavily freckled faces bunch (Clark-Evans 0.64-0.67). The old 2.5 mm gap spaced freckles more evenly
    than random and, by refusing the crowded parts, cut the dense parts' share of the measured density (to under
    0.6 at the Amount slider's old top of 40; at Full's 80 to 0.67, Clark-Evans 1.11); the bunch entry has no
    gap and a clumping field that averages 1 over a few mm."""
    rule = default_rule("freckles")
    # Over 12 seeds: the sparse parts are small, and three seeds give the old rule anything from 0.77 to 0.98.
    seeds = range(1, 13)
    share, ce = _bunching(rule, seeds)
    assert share > 0.88 and ce < 0.95, (share, ce)
    old_share, old_ce = _bunching(_without({"draw": rule}, "bunch")["draw"], seeds)
    assert old_share < share - 0.06 and old_ce > 1.05, (old_share, old_ce)
    # The clumping field moves freckles only within a few mm: averaged over twice its spread it is about 1
    # everywhere (within 0.23 at the 95th percentile; 3.2 without the averaging).
    dials = dict(
        L.FRECKLE_PRESETS["rich"], size=0.0, colour=0.6, uneven=0.5
    )  # the clumping at work
    cluster = L._vary(7, dials, rule)["cluster"]
    mm = float(np.median(SM.mm_per_map_px()[SM.skin_mask() > 0.5]))
    local = cv2.GaussianBlur(cluster, (0, 0), 2 * rule["bunch"]["spread_mm"] / mm)
    inner = local[200:-200, 200:-200]
    assert (
        cluster.max() > 5 * cluster.min()
        and np.percentile(np.abs(inner - 1), 95) < 0.35
    )


def test_the_haze_only_darkens_grows_with_the_amount_and_reaches_as_far_as_the_map():
    rule = default_rule("freckles")
    drop, grain = L.haze_drop(7, 40.0, rule)
    half, half_grain = L.haze_drop(7, 20.0, rule)
    assert drop.min() >= 0.0 and drop.max() > 3.0
    np.testing.assert_allclose(half, drop / 2, rtol=1e-5, atol=1e-6)
    np.testing.assert_allclose(half_grain, grain / 2, rtol=1e-5, atol=1e-6)
    # The skin texture it once added read as a grey grain over the freckles: it is gone, saved layers' too.
    assert not grain.any()
    # It grows with the amount only up to HAZE_FULL_AMOUNT: Full's Amount 80 doubled it into a grey film.
    top, _ = L.haze_drop(7, 80.0, rule)
    np.testing.assert_array_equal(top, drop)
    # It stopped at the mesh's skin, halfway up the forehead, while the map's freckles went on to the hairline:
    # now it reaches as far as the map, above the mesh and below it alike, and no further.
    reach = SM.extension_weight()
    assert not drop[reach == 0].any() and not grain[reach == 0].any()
    top = (
        int(np.flatnonzero(SM.skin_mask().max(1) > 0.5)[0]) + G.PAD
    )  # the mesh skin's top row
    bottom = int(np.flatnonzero(SM.skin_mask().max(1) > 0.5)[-1]) + G.PAD
    for rows in (slice(top - 60, top - 20), slice(bottom + 20, bottom + 60)):
        past = reach[rows] > 0.9
        assert past.sum() > 1000
        assert drop[rows][past].mean() > 0.5 * drop[reach > 0.99].mean()


def test_a_freckles_colour_levels_off_as_it_darkens():
    """Real freckles gain chroma at about 0.56 per unit of darkening while faint and 0.35 at their darkest."""
    skin = np.full((1, 2, 3), (150, 170, 200), np.uint8)
    D = np.array([[0.04, 0.45]])
    tint = L.freckle_tint(default_rule("freckles"), 1.0)

    def chroma_per_dl(knee):
        lab0, lab1 = (
            cv2.cvtColor(x, cv2.COLOR_BGR2LAB).astype(float)[0]
            for x in (skin, apply_drop(skin, D, tint, knee=knee))
        )
        d = lab1 - lab0
        return np.hypot(d[:, 1], d[:, 2]) / -d[:, 0]

    straight, levelled = chroma_per_dl(None), chroma_per_dl(L.COLOUR_KNEE_L)
    assert abs(levelled[0] - straight[0]) < 0.15 * straight[0]  # faint: as before
    assert (
        levelled[1] < 0.6 * straight[1]
    )  # deep: much less colour per unit of darkening


def test_the_centre_rule_draws_todays_count_and_gathers_toward_the_middle():
    """Idea 64: as many program freckles as today's rule at every amount, a higher amount keeps every lower
    amount's freckles where they were, and the side of the face holds a smaller share than today's. A layer saved
    with the centre rule and before the measured density draws by it."""
    rule = _without({"draw": default_rule("freckles")}, "measured")["draw"]
    today = _without({"draw": rule}, "centre")["draw"]
    edge = ["temple", "side cheek", "jaw"]
    centre = ["bridge", "upper side", "lower side", "tip", "wing", "under eye", "inner cheek", "cheek rest"]  # fmt: skip
    prev = None
    for amount in (0.3, 0.47, 0.9, 1.5, 1.96):
        new = face_marks(amount, 96, 98, rule)
        assert abs(len(new) - len(face_marks(amount, 96, 98, today))) <= 3, amount
        if prev is not None:
            np.testing.assert_array_equal(new[: len(prev)], prev)
        prev = new
    for amount in (0.47, 1.5):
        new = L._labels(face_marks(amount, 96, 98, rule))
        old = L._labels(face_marks(amount, 96, 98, today))
        assert np.isin(new, edge).mean() < 0.6 * np.isin(old, edge).mean(), amount
        assert np.isin(new, centre).mean() > 0.2 and not np.isin(old, centre).any()
    assert len(face_marks(0.24, 96, 98, rule)) == 0


def test_a_freckle_layer_saved_before_the_centre_and_hairline_rules_draws_as_it_did(
    scene, monkeypatch
):
    """A layer stored without the two entries still checks and never asks for the picture's hair (only where its
    skin ends, which every freckle layer asks). Its program
    freckles are face_scatter's fixed counts, as they were. (Byte-identity with the drawing before this change
    was checked on real faces when it was made.)"""
    layer = _freckle_layer(scene)
    old = _without(layer, "centre", "hairline")
    check_layer(old)

    def refuse(img, face, classes):
        if list(classes) != L.NOT_SKIN_CLASSES:
            raise AssertionError("an old layer read the picture's hair")
        return np.zeros(img.shape[:2], bool)

    monkeypatch.setattr(A, "parse_hair", refuse)
    out = draw_face(scene["img"], scene["face"], [StackEntry(old, 1.0, scene["maps"])])[
        0
    ]
    r, s = old["draw"], old["seeds"]
    np.testing.assert_array_equal(
        face_marks(0.5, s["face"], s["face_thin"], r),
        face_marks(0.5, s["face"], s["face_thin"], _without(layer, "centre")["draw"]),
    )
    assert not np.array_equal(out, scene["alone"]["freckles"])
    for key in ("centre", "hairline"):
        L.pin_freckle_rule(old)
        assert old["draw"][key] == default_rule("freckles")[key]


def test_the_hairline_is_the_lowest_hair_over_the_forehead(tall):
    hl = default_rule("freckles")["hairline"]
    img, face = tall["img"], tall["face"]
    hair = A.parse_hair(img, face, hl["classes"])
    row = L.hairline_row(hair, face, img.shape, hl)
    assert abs(row - HAIR_ROW) <= 0.05 * (L.brow_row(hl) - HAIR_ROW)
    assert L.hairline_row(np.zeros_like(hair), face, img.shape, hl) is None
    assert L.fade_share(L.brow_row(hl), row, hl) == 1.0
    assert L.fade_share(row, row, hl) == 0.0


def test_turning_the_head_and_lowering_the_hairline_only_hides_freckles(
    tall, monkeypatch
):
    """A different hairline may hide marks but must preserve their map positions and shapes."""
    layer = _freckle_layer(tall, amount=1.5, uneven=0.5)
    img = tall["img"]
    hair = np.zeros(img.shape[:2], bool)
    captured = []

    def capture(marks, face, shape, *args):
        captured.append(marks.copy())
        return np.zeros(shape[:2], np.float32), 0

    monkeypatch.setattr(L, "outer_darkness", capture)
    for yaw, row in [(0, HAIR_ROW), (75, HAIR_ROW + 20)]:
        lm = _shifted(synthetic_face_landmarks(yaw), TALL_PAD)
        face = G.fit_face(lm.lm68, lm.lm106)
        L.draw_freckles(img, face, layer, tall["maps"], 1.0, 0.0, (hair, row))

    front, profile = captured
    visible = profile[:, 5] > 0
    assert visible.any()
    # Keep even hidden rows in place so the seeded outlines stay with their marks.
    np.testing.assert_array_equal(front[:, :5], profile[:, :5])
    np.testing.assert_array_equal(front[visible], profile[visible])


def test_freckles_fade_into_the_hairline_and_none_lands_on_hair(tall, monkeypatch):
    """Idea 66: freckles run up past the forehead part's top and thin out to almost none at the hairline,
    no pixel of hair changes (a strand across a freckled cheek included), and below the fade (and the part's
    top) the drawing is the centre rule's alone."""
    img, face = tall["img"], tall["face"]
    uv, cover = _map_rows(img, face)
    strand = cover & (np.abs(uv[..., 1] - 560) < 25) & (uv[..., 0] < 420)
    above = _hair_above(HAIR_ROW)

    def parse(
        i, f, c
    ):  # the strand is hair to the hairline rule; this test leaves the skin edge out
        if list(c) == L.NOT_SKIN_CLASSES:
            return np.zeros(i.shape[:2], bool)
        return above(i, f, c) | strand

    monkeypatch.setattr(A, "parse_hair", parse)
    hl = default_rule("freckles")["hairline"]
    layer = _freckle_layer(tall, amount=1.5)
    out, rec = draw_face(img, face, [StackEntry(layer, 1.0, tall["maps"])])
    rec = rec[0]
    assert abs(rec["hairline_row"] - HAIR_ROW) < 5 and rec["outer_marks"] > 0
    hair = A.parse_hair(img, face, hl["classes"])
    assert strand.any() and not (out != img).any(-1)[hair].any()
    vb, vh = L.brow_row(hl), rec["hairline_row"]
    t = (vb - uv[..., 1]) / (vb - vh)
    central = cover & (np.abs(uv[..., 0] - SM.REGION_MID) <= 150)
    dark = (bgr_to_lab(img)[..., 0].astype(float) - bgr_to_lab(out)[..., 0]) > 1.0

    def share(lo, hi):
        band = central & (t >= lo) & (t < hi)
        return dark[band].mean()

    lower = share(0.1, 0.5)
    assert lower > 0
    # They reach the upper forehead, tapering as the map's own freckles do (SM.extension_weight) and by the
    # fade: the band from 0.6 to 0.9 holds about 0.095 of the lower forehead's share, and none at all without the
    # outer freckles.
    assert share(0.6, 0.9) > 0.05 * lower
    assert share(0.92, 1.0) < 0.25 * lower  # and are nearly gone at the hairline

    centre_only = _without(layer, "hairline")
    plain = draw_face(img, face, [StackEntry(centre_only, 1.0, tall["maps"])])[0]
    v_full = vb - L.HAIRLINE_FADE_START * (vb - vh)
    below = cover & (uv[..., 1] > max(hl["top_row"], v_full) + 20)
    near = int(np.ceil(4 * hl["feather"] * face.width)) * 2 + 1  # the feather's reach
    below &= cv2.dilate(strand.astype(np.uint8), np.ones((near, near), np.uint8)) == 0
    # Off the mesh's skin the outer freckles reach down past the jaw too: compare well inside it.
    inner = cv2.erode(
        (SM.skin_mask() > 0.99).astype(np.uint8), np.ones((41, 41), np.uint8)
    )
    rows = np.clip(np.round(uv[..., 1]).astype(int), 0, G.MAP - 1)
    cols = np.clip(np.round(uv[..., 0]).astype(int), 0, G.MAP - 1)
    below &= inner[rows, cols] > 0
    assert below.sum() > 10000
    assert (plain != img).any(-1)[strand].any()  # the strand lies on freckles
    np.testing.assert_array_equal(out[below], plain[below])
    assert not np.array_equal(out, plain)


def test_freckles_keep_off_what_the_parser_says_is_not_skin(scene, monkeypatch):
    # On a turned face the mesh hangs past the cheek: map and program freckles landed on background and hair.
    img, face = scene["img"], scene["face"]
    base = scene["alone"]["freckles"]
    changed = (base != img).any(-1)
    band = np.zeros(img.shape[:2], bool)
    band[:, img.shape[1] // 2 :] = True  # the right half of the picture is not skin
    assert changed[band].any()
    monkeypatch.setattr(
        A,
        "parse_hair",
        lambda i, f, c: (
            band if list(c) == L.NOT_SKIN_CLASSES else np.zeros(i.shape[:2], bool)
        ),
    )
    layer = next(e for e in scene["stack"] if e.layer["kind"] == "freckles")
    out = draw_face(img, face, [layer])[0]
    assert not (out != img).any(-1)[band].any()
    inside = ~cv2.dilate(band.astype(np.uint8), np.ones((41, 41), np.uint8)).astype(
        bool
    )
    np.testing.assert_array_equal(out[inside], base[inside])


def test_a_picture_without_a_hairline_draws_every_outer_freckle_unfaded(scene):
    """The 420 px scene's forehead stops below the hair: no hairline, so no fade. The outer freckles still reach
    as far as the map does, as the map's own freckles do, every one of them drawn."""
    layer = _freckle_layer(scene)
    out, rec = draw_face(scene["img"], scene["face"], [StackEntry(layer, 1.0, scene["maps"])])  # fmt: skip
    r, dials, seeds = L.ranged_rule(layer), L.freckle_dials(layer), layer["seeds"]
    face_mk = face_marks(dials["amount"], seeds["face"], seeds["face_thin"], r, dials)
    outer = L.outer_marks(face_mk, [r["hairline"]["seeds"][0], seeds["face"]], dials, r)
    assert rec[0]["hairline_row"] is None
    assert rec[0]["outer_marks"] == int(np.sum(outer[:, 5] > 0)) > 0


def test_a_hairline_layer_without_the_pictures_hair_is_refused(scene):
    layer = _freckle_layer(scene)
    with pytest.raises(ValueError, match="hair"):
        L.draw_freckles(scene["img"], scene["face"], layer, scene["maps"], 1.0, 1.0)


def test_the_parser_reads_a_square_round_the_face_and_maps_hair_back(
    scene, monkeypatch
):
    """The network sees a square of CROP x the face's height round the face, scaled to 512 px; its answer is
    scaled back onto the picture. The stand-in network calls the square's top half hair."""
    assert sum(p.numel() for p in FP.BiSeNet(19).parameters()) == 13_300_416
    assert (
        len(FP.BiSeNet(19).state_dict()) == 191
    )  # facexlib's parsing_bisenet.pth, loaded strictly

    def net(x):
        out = torch.zeros((1, 19) + tuple(x.shape[2:]))
        out[:, 1] = 1.0  # skin
        out[:, 17, : x.shape[2] // 2] = 2.0  # hair over the top half
        return out

    monkeypatch.setattr(FP, "_net", lambda: net)
    face, img = scene["face"], scene["img"]
    hair = FP.parse_hair(img, face, [17, 18])
    p = face.pts
    h = float(np.linalg.norm(p[10, :2] - p[152, :2]))
    cy = ((p[10, :2] + p[152, :2]) / 2 + (p[152, :2] - p[10, :2]) * 0.15)[1]
    y0 = int(round(cy - round(FP.CROP * h) / 2))
    mid = y0 + int(round(FP.CROP * h)) // 2
    assert hair[max(y0, 0) : mid - 2].all()
    assert not hair[mid + 2 :].any()
    assert not FP.parse_hair(img, face, [16]).any()


def test_glasses_are_read_on_the_biggest_face(monkeypatch):
    def seen(paint):
        def net(x):
            out = torch.zeros((1, 19) + tuple(x.shape[2:]))
            out[:, 0] = 1.0  # background
            for label, rows, cols in paint:
                out[:, label, rows, cols] = 2.0 + label  # a later class wins
            return out

        monkeypatch.setattr(FP, "_net", lambda: net)
        return FP.shows_glasses(Image.new("RGB", (704, 704)))

    skin = (1, slice(100, 400), slice(100, 400))
    assert seen([skin, (6, slice(180, 220), slice(120, 380))]) is True
    assert seen([skin]) is False
    # A stray speck, or the glasses of a face in a photo on the wall.
    assert seen([skin, (6, slice(180, 190), slice(120, 140))]) is False
    wall = [(1, slice(0, 40), slice(440, 500)), (6, slice(10, 20), slice(445, 495))]
    assert seen([skin, *wall]) is False
    assert seen([]) is None


def test_the_hairline_fade_without_the_centre_rule_adds_upper_freckles_too(tall):
    """A rule may hold the hairline entry without the centre one: the upper freckles then take the forehead
    part's density by area alone."""
    layer = _without(_freckle_layer(tall, amount=1.5), "centre")
    check_layer(layer)
    out, rec = draw_face(
        tall["img"], tall["face"], [StackEntry(layer, 1.0, tall["maps"])]
    )
    assert rec[0]["outer_marks"] > 0 and abs(rec[0]["hairline_row"] - HAIR_ROW) < 5


def test_a_parser_that_cannot_be_had_is_not_fetched_again_at_once(
    tmp_path, monkeypatch
):
    """Offline, the first face waits for the download and is skipped; the next ones are skipped at once until
    RETRY_AFTER_FAILURE_S has passed."""
    calls = []

    def offline(path):
        calls.append(path)
        raise OSError("no network")

    monkeypatch.setattr(FP, "_NET", [])
    monkeypatch.setattr(FP, "_FAILED", {})
    monkeypatch.setattr(FP, "model_path", lambda: str(tmp_path / FP.PARSER_FILENAME))
    monkeypatch.setattr(FP, "_download", offline)
    for _ in range(3):
        with pytest.raises(ValueError, match="hair finder"):
            FP._net()
    assert len(calls) == 1
    monkeypatch.setattr(FP, "_FAILED", {"until": 0.0, "reason": "old"})
    with pytest.raises(ValueError):
        FP._net()
    assert len(calls) == 2


def test_a_parser_download_cut_short_is_a_parser_that_cannot_be_had(
    tmp_path, monkeypatch
):
    """The body is read from urllib3's response, whose errors are not requests' own."""

    def cut(_path):
        raise urllib3.exceptions.ProtocolError("Connection broken")

    monkeypatch.setattr(FP, "_NET", [])
    monkeypatch.setattr(FP, "_FAILED", {})
    monkeypatch.setattr(FP, "model_path", lambda: str(tmp_path / FP.PARSER_FILENAME))
    monkeypatch.setattr(FP, "_download", cut)
    with pytest.raises(FP.HairFinderError):
        FP.shows_glasses(Image.new("RGB", (64, 64)))


def _parser_file(tmp_path, monkeypatch, weights):
    """Serve weights as the parser's file, pinned to their own SHA-256, with nothing loaded or failed yet."""
    (tmp_path / FP.PARSER_FILENAME).write_bytes(weights)
    monkeypatch.setattr(FP, "_NET", [])
    monkeypatch.setattr(FP, "_FAILED", {})
    monkeypatch.setattr(FP, "model_path", lambda: str(tmp_path / FP.PARSER_FILENAME))
    monkeypatch.setattr(FP, "PARSER_SHA256", hashlib.sha256(weights).hexdigest())


def test_the_parsers_weights_load_in_torchs_format_from_before_1_6(
    tmp_path, monkeypatch
):
    """facexlib's parsing_bisenet.pth was saved before torch 1.6, a format torch 2.16 no longer loads with
    weights_only=True. The safe reader reads it, so the parser loads on any torch, with every tensor as saved."""
    torch.manual_seed(0)
    saved = FP.BiSeNet(19).state_dict()
    buf = io.BytesIO()
    torch.save(saved, buf, _use_new_zipfile_serialization=False)
    _parser_file(tmp_path, monkeypatch, buf.getvalue())
    loaded = FP._net().state_dict()
    assert loaded.keys() == saved.keys()
    for key, tensor in saved.items():
        assert loaded[key].dtype == tensor.dtype and torch.equal(loaded[key], tensor), (
            key
        )


def test_a_parser_file_that_is_not_the_pinned_one_is_deleted_unread(
    tmp_path, monkeypatch
):
    """A .pth can run code when it is loaded, so only the pinned file is read. Any other file under the parser's
    name (an edited one, or a new release put in its place) is deleted before a byte of it is unpickled."""
    path = tmp_path / FP.PARSER_FILENAME
    path.write_bytes(b"a parser file someone put in place of the pinned one")
    monkeypatch.setattr(FP, "_NET", [])
    monkeypatch.setattr(FP, "_FAILED", {})
    monkeypatch.setattr(FP, "model_path", lambda: str(path))
    monkeypatch.setattr(
        FP, "read_state_dict", lambda data: pytest.fail("an unpinned file was read")
    )
    with pytest.raises(HairFinderError, match="not the pinned"):
        FP._net()
    assert not path.exists()


def test_the_parser_file_is_read_only_up_to_its_size_cap(tmp_path, monkeypatch):
    """Wrong if a file larger than the cap is read whole: a huge file under the parser's name filled the memory.
    The cap's first extra byte fails the pin, so the file is deleted as any other that is not the pinned one."""
    weights = b"x" * 64
    _parser_file(tmp_path, monkeypatch, weights)
    monkeypatch.setattr(FP, "PARSER_MAX_BYTES", 16)
    with pytest.raises(HairFinderError, match="not the pinned"):
        FP._net()
    assert not (tmp_path / FP.PARSER_FILENAME).exists()


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="named pipes are POSIX only")
def test_a_pipe_under_the_parsers_name_is_refused_without_waiting(
    tmp_path, monkeypatch
):
    """Wrong if a pipe is opened: the read waits for a writer that never comes, and the drawing hangs."""
    path = tmp_path / FP.PARSER_FILENAME
    os.mkfifo(path)
    monkeypatch.setattr(FP, "_NET", [])
    monkeypatch.setattr(FP, "_FAILED", {})
    monkeypatch.setattr(FP, "model_path", lambda: str(path))
    outcome = []

    def load():
        try:
            FP._net()
        except HairFinderError as exc:
            outcome.append(str(exc))

    worker = threading.Thread(target=load, daemon=True)
    worker.start()
    worker.join(timeout=5)
    if worker.is_alive():
        # Let the stuck open return before failing, so the thread ends.
        os.close(os.open(path, os.O_RDWR | os.O_NONBLOCK))
        worker.join(timeout=5)
        pytest.fail("the parser waited on a pipe")
    assert outcome and "not a regular file" in outcome[0]


def test_a_download_that_is_not_the_pinned_parser_is_never_written(
    tmp_path, monkeypatch
):
    """The download is checked against the pin before it is written, so a changed file at the release URL never
    reaches the parser's name, nor leaves a partial file behind."""

    class _Raw:
        def read(self, n, decode_content=True):
            return b"a new release of the parser"

    class _Response:
        raw = _Raw()

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def raise_for_status(self):
            return None

    monkeypatch.setattr(FP.requests, "get", lambda *args, **kwargs: _Response())
    path = tmp_path / "models" / FP.PARSER_FILENAME
    with pytest.raises(ValueError, match="not the pinned"):
        FP._download(str(path))
    assert not path.parent.exists() or not any(path.parent.iterdir())


def test_a_parser_file_the_reader_refuses_skips_the_faces(tmp_path, monkeypatch):
    """A file the safe reader will not read is a load failure like any other: the faces are skipped with the
    hair finder's reason and it is tried again later, not an error out of the drawing."""
    _parser_file(tmp_path, monkeypatch, b"not a checkpoint")
    with pytest.raises(HairFinderError, match="hair finder could not be loaded"):
        FP._net()
    assert FP._FAILED["until"] > 0 and not FP._NET


def test_character_fade_survives_a_cropped_hairline_and_respects_local_hair(
    tall, monkeypatch
):
    img, face = tall["img"], tall["face"]
    layer = _freckle_layer(tall, amount=1.5, character_hairline=HAIR_ROW)
    stack = [StackEntry(layer, 1.0, tall["maps"])]
    mask = np.zeros(img.shape[:2], bool)
    monkeypatch.setattr(A, "parse_hair", lambda *args: mask)
    monkeypatch.setattr(A, "hairline_row", lambda *args: pytest.fail("remeasured"))
    clear, records = draw_face(img, face, stack)
    assert records[0]["hairline_row"] == HAIR_ROW
    assert records[0]["outer_marks"] > 0
    uv, cover = _map_rows(img, face)
    mask[:] = cover & (uv[..., 1] < 170)
    covered, records = draw_face(img, face, stack)
    assert records[0]["hairline_row"] == HAIR_ROW
    assert np.any(clear[mask] != img[mask])
    np.testing.assert_array_equal(covered[mask], img[mask])


def test_stamping_freckles_together_draws_what_stamping_them_one_by_one_does():
    # Stamping one at a time was most of a layer's drawing time; the batches must not change a pixel or a colour,
    # overlapping freckles of every window size included.
    m = default_rule("freckles")["marks"]
    rng = np.random.default_rng(4)
    n = 60
    xs, ys = rng.uniform(20, 280, n), rng.uniform(20, 280, n)
    Ss = []
    for _ in range(n):
        a, b, t = rng.uniform(0.6, 9, 2).tolist() + [rng.uniform(0, np.pi)]
        R = np.array([[np.cos(t), -np.sin(t)], [np.sin(t), np.cos(t)]])
        Ss.append(R @ np.diag([a * a, b * b]) @ R.T)
    looks = L.freckle_looks(rng, n, 0.3, (0.2, 0.9))
    deps = rng.uniform(0.02, 0.15, n)
    together = np.zeros((300, 300), np.float32)
    f_together = L.colour_fields(together.shape, 0.3)
    drawn = L._stamp_many(together, xs, ys, Ss, deps, m, looks, f_together)
    alone = np.zeros_like(together)
    f_alone = L.colour_fields(alone.shape, 0.3)
    count = sum(
        L._stamp(alone, x, y, S, d, m, lk, f_alone)
        for x, y, S, d, lk in zip(xs, ys, Ss, deps, looks)
    )
    assert drawn == count > 40
    np.testing.assert_array_equal(together, alone)
    for a, b in zip(f_together, f_alone):
        np.testing.assert_array_equal(a, b)


def test_a_stamped_freckle_covers_each_pixel_as_its_subsamples_do():
    # Only the pixels near a freckle's outline are subsampled and the blur is a matrix product: both must give what
    # testing every subsample of every pixel and blurring with OpenCV gives.
    m = default_rule("freckles")["marks"]
    S = np.array([[40.0, 12.0], [12.0, 18.0]])
    look = L.freckle_look(np.random.default_rng(2), 0.3)
    soft = 0.9
    D = np.zeros((61, 61), np.float32)
    assert L._stamp(
        D,
        30.3,
        29.8,
        S,
        0.1,
        m,
        look,
        None,
        (0.0, soft / np.sqrt(np.linalg.eigvalsh(S)[-1]), 0.0),
    )
    ss = m["subsamples"]
    o = (np.arange(ss) + 0.5) / ss - 0.5
    yy, xx = np.mgrid[0:61, 0:61].astype(np.float64)
    dx = (xx[..., None, None] + o[None, None, None, :]) - 30.3
    dy = (yy[..., None, None] + o[None, None, :, None]) - 29.8
    Si = np.linalg.inv(S)
    q = Si[0, 0] * dx * dx + 2 * Si[0, 1] * dx * dy + Si[1, 1] * dy * dy
    th = np.arctan2(yy - 29.8, xx - 30.3)
    edge = 1.0 + sum(a * np.cos(k * th + ph) for k, a, ph in zip(*look[:3]))
    cover = (q <= (edge**2)[..., None, None]).mean(axis=(2, 3))
    want = 0.1 * cv2.GaussianBlur(cover, (0, 0), soft)
    np.testing.assert_allclose(D, want, atol=2e-4)


def test_more_freckles_keep_the_looks_and_places_of_fewer():
    # Raising the amount must not restyle or move a freckle already drawn: looks and outer freckles are taken
    # from the front of one list.
    few = L.freckle_looks(np.random.default_rng(9), 5, 0.2, (0.1, 0.8))
    many = L.freckle_looks(np.random.default_rng(9), 50, 0.2, (0.1, 0.8))
    for a, b in zip(few, many):
        assert all(np.array_equal(x, y) for x, y in zip(a, b))
    r = default_rule("freckles")
    dials = dict(
        amount=0.0, nose=0.3, size=0.2, uneven=0.5, colour=0.6, paler=0.0, edges=0.5
    )
    seed = [7, 96]
    low = L.outer_marks(face_marks(12.0, 96, 98, r, dials), seed, dials, r)
    high = L.outer_marks(face_marks(30.0, 96, 98, r, dials), seed, dials, r)
    assert 0 < len(low) < len(high)
    np.testing.assert_array_equal(low, high[: len(low)])


def test_outer_freckles_reach_past_the_mesh_above_and_below_as_the_map_does():
    # They were only above the forehead: the map's own freckles reach past the jaw and the temples too.
    r = default_rule("freckles")
    dials = dict(
        amount=40.0, nose=0.3, size=0.0, uneven=0.5, colour=0.6, paler=0.0, edges=0.5
    )
    outer = L.outer_marks(face_marks(40.0, 96, 98, r, dials), [7, 96], dials, r)
    skin_rows = np.flatnonzero(SM.skin_mask().max(1) > 0.5)
    assert np.sum(outer[:, 1] < skin_rows[0]) > 100  # above the forehead
    assert np.sum(outer[:, 1] > skin_rows[-1]) > 100  # below the chin
    # ... and only as far as the map reaches.
    reach = SM.extension_weight()
    at = np.round(outer[:, :2]).astype(int) + G.PAD
    assert (reach[at[:, 1], at[:, 0]] > 0).all()


def test_freckles_are_not_cut_away_round_the_mesh_brows():
    # The mesh's brow outline is wider than a real brow and sits off it: cut out of the freckles' skin, it left a
    # bare band about 3 mm round the brows. The face parser keeps freckles off the brow hair itself.
    brows = np.zeros((G.MAP, G.MAP), np.uint8)
    for k in ("brow_l", "brow_r"):
        cv2.fillPoly(brows, [G.UV_PX[SM.LOOPS[k]].astype(np.int32)], 1)
    brows = brows > 0
    assert SM.skin_mask()[brows].mean() < 0.1  # moles and blemishes still keep off them
    assert SM.freckle_skin()[brows].mean() > 0.9 and L.face_ground()[brows].mean() > 0.9
    P = G.PAD
    assert SM.extension_weight()[P : P + G.MAP, P : P + G.MAP][brows].mean() > 0.9
    # The eyes stay cut out.
    eyes = np.zeros((G.MAP, G.MAP), np.uint8)
    cv2.fillPoly(eyes, [G.UV_PX[SM.LOOPS["eye_l"]].astype(np.int32)], 1)
    assert SM.freckle_skin()[eyes > 0].mean() < 0.1


def test_freckles_reach_onto_the_lips_but_not_into_the_mouth():
    # On freckled faces the spots run up to the lip line and some lie on the lips: the map cuts only the mouth
    # opening, and the face parser keeps freckles off the inside of the mouth but not off the lips.
    assert 11 in L.NOT_SKIN_CLASSES
    assert 12 not in L.NOT_SKIN_CLASSES and 13 not in L.NOT_SKIN_CLASSES
    lips = np.zeros((G.MAP, G.MAP), np.uint8)
    cv2.fillPoly(lips, [G.UV_PX[SM.LOOPS["lips"]].astype(np.int32)], 1)
    mouth = np.zeros((G.MAP, G.MAP), np.uint8)
    cv2.fillPoly(mouth, [G.UV_PX[SM.LOOPS["mouth"]].astype(np.int32)], 1)
    red = (lips > 0) & (cv2.dilate(mouth, np.ones((25, 25), np.uint8)) == 0)
    assert SM.freckle_skin()[red].mean() > 0.9 and L.face_ground()[red].mean() > 0.9
    P = G.PAD
    assert SM.extension_weight()[P : P + G.MAP, P : P + G.MAP][red].mean() > 0.9
    assert SM.freckle_skin()[mouth > 0].mean() < 0.5
    # Moles, blemishes and stored maps keep the whole lips cut, unchanged by the mouth loop.
    assert SM.skin_mask()[lips > 0].mean() < 0.1
    without_mouth = tuple(k for k in SM.LOOPS if k != "mouth")
    assert np.array_equal(SM.skin_mask(), SM.skin_mask(SM.EDGE_ERODE, without_mouth))
    assert np.array_equal(SM.map_weight(), SM.map_weight(without_mouth))


def test_face_freckles_reach_the_upper_eyelids():
    # Between brow and eye the skin belongs to no part: freckles stopped at the parts' edges, a bare band under
    # the brows and a hard line round the eyes.
    parts = np.any(list(SM.part_masks().values()), axis=0)
    lids = (SM.skin_mask() > 0.5) & ~parts
    assert lids.sum() > 10000
    r = default_rule("freckles")
    dials = dict(L.FRECKLE_PRESETS["medium"], size=0.0, colour=0.6)
    mk = face_marks(dials["amount"], 96, 98, r, dials)
    at = np.round(mk[:, :2]).astype(int)
    assert lids[at[:, 1], at[:, 0]].sum() >= 10


def test_below_full_on_sparse_parts_get_what_the_measured_density_asks():
    # The pool follows the density and a weighted reveal order counted it again: at Medium the nose wings got
    # 0.13 of the face's mean against the 0.41 measured, and the lower nose looked bare.
    r = default_rule("freckles")
    P, area, ground = G.PAD, SM.area(), L.face_ground()
    field = L._density_field(L._density_key(r))[P : P + G.MAP, P : P + G.MAP]
    parts = {**SM.part_masks(), **SM.nose_part_masks()}
    dials = dict(L.FRECKLE_PRESETS["medium"], size=0.0, colour=0.6)
    on, total = {"wing": 0, "underside": 0}, 0
    for seed in (96, 97, 98):
        at = np.round(
            face_marks(dials["amount"], seed, seed + 2, r, dials)[:, :2]
        ).astype(int)
        total += ground[at[:, 1], at[:, 0]].sum()
        for k in on:
            on[k] += parts[k][at[:, 1], at[:, 0]].sum()
    mean_drawn = total / area[ground].sum()
    mean_map = (field * area)[ground].sum() / area[ground].sum()
    for k, n in on.items():
        drawn = n / area[parts[k]].sum() / mean_drawn
        asked = (field * area)[parts[k]].sum() / area[parts[k]].sum() / mean_map
        assert 0.65 * asked < drawn < 1.5 * asked, (k, drawn, asked)


def test_the_measured_density_has_one_value_at_the_nose_tip_and_leaves_no_nose_part_bare():
    # The fit's cos(m theta) terms did not fade at the tip: one point read 1.4 sideways and -6.7 straight down, so
    # the tip, the wings' lower edge and the underside sat on the 0.1 floor and the nose ball was drawn bare.
    r = default_rule("freckles")
    d = r["measured"]["density"]
    cx, cy = G.UV_PX[d["vertex"]]
    mm = float(np.median(SM.mm_per_map_px()[SM.skin_mask() > 0.5]))
    th = np.linspace(0, 2 * np.pi, 36, endpoint=False)
    near = L.density_weight(cx + 0.05 / mm * np.sin(th), cy - 0.05 / mm * np.cos(th), d)
    assert near.max() - near.min() < 0.02 * near.mean(), (near.min(), near.max())
    P, area, ground = G.PAD, SM.area(), L.face_ground()
    field = L._density_field(L._density_key(r))[P : P + G.MAP, P : P + G.MAP]
    mean = (field * area)[ground].sum() / area[ground].sum()
    for k, m in SM.nose_part_masks().items():
        m = m & ground
        assert field[m].min() > 0.1, k
        share = (field * area)[m].sum() / area[m].sum() / mean
        assert share > 0.8, (k, share)


def test_the_nose_dial_spreads_its_freckles_evenly_over_the_nose():
    # The nose once had its own shares per part: the tip and the wings took fewer and the lower nose looked bare.
    r = default_rule("freckles")
    masks, area = SM.nose_part_masks(), SM.area()
    marks = np.vstack([L.nose_marks(s, 3.0, r) for s in range(6)])
    names = L._labels(marks)
    per_cm2 = {
        k: (names == k).sum() / float(area[masks[k]].sum())
        for k in (
            "bridge",
            "upper side",
            "lower side",
            "tip",
            "wing",
            "under eye",
            "inner cheek",
            "underside",
        )
    }
    mid = np.median(list(per_cm2.values()))
    for k, v in per_cm2.items():
        assert 0.8 * mid < v < 1.25 * mid, (k, v, mid)


def test_under_the_chin_the_reach_ends_just_below_the_jaw():
    # A third of the way down the neck the map's reach went from whole to nothing in a few picture px, a line; and
    # faded over the whole neck its fine texture still showed. It now fades evenly from the jaw and ends just below.
    w, P = SM.extension_weight(), G.PAD
    chin = int(round(G.UV_PX[152, 1])) + P
    reach = SM.CHIN_REACH * G.MAP_H
    col = w[chin : chin + int(G.EXT_REACH * G.MAP_H), 512 + P]
    assert col[0] > 0.95 and col[int(reach) + 2 :].max() == 0.0
    assert (
        np.abs(np.diff(col)).max() < 1.5 / reach
    )  # no step steeper than the even fade
    # Above the chin the reach is the freckles' own map weight.
    np.testing.assert_allclose(
        w[: P + 300], SM.map_weight(SM.FRECKLE_CUT)[: P + 300], atol=1e-6
    )


def test_a_stored_map_is_drawn_with_the_chin_taper(scene, monkeypatch):
    # The stored maps were made with the old reach; the taper is laid over them as they are drawn. With the map
    # whole, no program freckles (nose ones included) and no haze, the taper alone decides what is drawn.
    img, face = scene["img"], scene["face"]
    layer = _freckle_layer(
        scene, amount=default_rule("freckles")["map_amount"], nose=0.0
    )
    layer["draw"]["haze"].update(mottle_l=0.0, speck_l=0.0, texture_l=0.0)
    hair = (np.zeros(img.shape[:2], bool), None)
    drawn = L.draw_freckles(img, face, layer, scene["maps"], 1.0, 0.0, hair)[0]
    assert (drawn != img).any(-1).sum() > 1000
    monkeypatch.setattr(
        SM, "chin_taper", lambda: np.zeros((G.EXT_N, G.EXT_N), np.float32)
    )
    none = L.draw_freckles(img, face, layer, scene["maps"], 1.0, 0.0, hair)[0]
    np.testing.assert_array_equal(none, img)


def test_freckle_darkness_and_size_are_log_normal_between_the_slider_ends():
    # Real freckles' strength and size are log-normal (many faint, small ones and a few far stronger, larger ones;
    # a normal does not fit). Darkness was even between the Darkness ends, and size cut off at a skew.
    r = default_rule("freckles")
    u = np.random.default_rng(3).random(100000)
    ends = (0.01, 0.15)
    v = L._depth_at(u, ends, r)
    whole = np.percentile(v, [5 / 0.95, 50 / 0.95])  # of the whole log-normal, uncut
    np.testing.assert_allclose(whole, (ends[0], np.sqrt(ends[0] * ends[1])), rtol=0.03)
    assert v.max() <= ends[1]  # none darker than the top end: the few past it stood out
    # A layer saved before that cut keeps its few stronger ones, up to the slider's top.
    old = L._depth_at(u, ends, _without({"draw": r}, "depth_top")["draw"])
    assert 0.03 < (old > ends[1]).mean() < 0.07
    assert old.max() <= L.FRECKLE_RANGES["darkness"][1]
    # Sizes: the same log-normal, drawn only up to the top end (the few past it read as splats).
    v = L._size_at(u, 0.28, 3.7, r)
    assert abs(np.percentile(v, 5) / 0.28 - 1) < 0.03 and v.max() <= 3.7
    z = np.log(v / np.sqrt(0.28 * 3.7)) / (np.log(3.7 / 0.28) / (2 * 1.6449))
    assert (
        abs(np.std(z[(z > -1) & (z < 1)]) - 0.55) < 0.05
    )  # log-normal in the middle (a unit normal, cut at 1 sd)
    # A layer saved before the measured entry keeps its even draw.
    legacy = _without({"draw": r}, "measured")["draw"]
    v = L._depth_at(u, (0.01, 0.15), legacy)
    assert v.min() >= 0.01 and v.max() <= 0.15 and abs(np.median(v) - 0.08) < 0.005


def test_a_program_freckle_is_lopsided_frayed_mottled_and_its_own_colour():
    # They were flat-topped ellipses of one colour, all alike.
    m = default_rule("freckles")["marks"]
    S = np.diag([30.0**2, 22.0**2])
    looks = [L.freckle_look(np.random.default_rng(s), 0.1) for s in range(6)]
    for look in looks:
        D = np.zeros((161, 161), np.float32)
        fields = L.colour_fields(D.shape, 0.6)
        assert L._stamp(D, 80.0, 80.0, S, 0.2, m, look, fields)
        assert np.abs(D - D[::-1, ::-1]).sum() > 0.2 * D.sum()  # not point-symmetric
        core = D > 0.8 * D.max()
        assert (
            D[core].std() > 0.04 * D[core].mean()
        )  # not flat inside (a flat top: 0.023)
        top = D == D.max()
        assert np.isclose(fields[0][top].item(0), look[4], rtol=1e-6)
        assert np.isclose(fields[1][top].item(0), look[5], rtol=1e-6)
    assert len({round(lk[4], 3) for lk in looks}) == len(
        looks
    )  # each its own colour strength


def test_the_cached_wraps_draw_the_same_pixels_as_warping_every_triangle(scene):
    # The speed-ups wrap through cached coordinates and keep only the mesh's box; neither may change a pixel.
    face, shape = scene["face"], scene["img"].shape
    ef = G.ExtFace(face)
    tex = np.random.default_rng(3).random((G.EXT_N, G.EXT_N, 3)).astype(np.float32)
    want, want_landed = G._wrap_ext_tris(tex, ef, shape)
    got, got_landed = G.wrap_ext(tex, ef, shape)
    np.testing.assert_array_equal(got_landed, want_landed)
    np.testing.assert_allclose(got, want, atol=1e-5)
    m = np.random.default_rng(4).random((G.MAP, G.MAP)).astype(np.float32)
    plain, plain_landed = G.wrap(m, face, shape)
    fixed, fixed_landed = G.wrap_fixed("test-random", m, face, shape)
    np.testing.assert_array_equal(fixed, plain)
    np.testing.assert_array_equal(fixed_landed, plain_landed)


# ---- body freckles: a marked area filled in the face layer's look ------------------------------------------------

BODY_PAD = 300


@pytest.fixture(scope="module")
def body(scene):
    """The synthetic face with skin added below it, for a body, and a blue block of cloth on that skin."""
    img = cv2.copyMakeBorder(scene["img"], 0, BODY_PAD, 0, 0, cv2.BORDER_REPLICATE)
    H = img.shape[0]
    img[H - 120 : H - 40, 40:200] = (160, 90, 40)  # BGR blue cloth
    marked = np.zeros(img.shape[:2], np.float32)
    marked[H - 200 :, 20:400] = 1.0
    return dict(img=img, face=scene["face"], marked=marked, H=H)


def test_body_freckles_land_only_on_the_marked_skin(scene, body):
    img, H = body["img"], body["H"]
    layer = _freckle_layer(scene, amount=25.0)
    out, n = P.draw_filled(img, img, body["face"], layer, body["marked"], 1.0, 1.0)
    assert n > 20
    changed = np.abs(out.astype(int) - img.astype(int)).max(-1) > 0
    # Nothing outside the mark, the face included; a freckle on the mark's edge may reach a few px past it.
    assert not changed[: H - 200 - 12].any()
    assert changed[H - 200 :, 20:400].any()
    cloth = changed[H - 120 + 10 : H - 40 - 10, 40 + 10 : 200 - 10]
    assert not cloth.any()  # the cloth is not skin of the face's colour


def test_body_freckles_on_a_black_and_white_picture_stay_grey(scene, body):
    """On a picture with no colour (apply.picture_grey) the body freckles change lightness only."""
    grey = _toned(body["img"], (0.0, 0.0))
    assert A.picture_grey(grey, body["face"])
    layer = _freckle_layer(scene, amount=25.0)
    out, n = P.draw_filled(grey, grey, body["face"], layer, body["marked"], 1.0, 1.0, grey=True)  # fmt: skip
    assert n > 20
    assert _darkened(grey, out).any()
    assert (out.max(axis=-1) == out.min(axis=-1)).all()


def test_more_area_or_a_higher_amount_keeps_every_body_freckle(scene, body):
    H = body["H"]
    small = np.zeros_like(body["marked"])
    small[H - 200 :, 20:200] = 1.0

    def rows(amount, area):
        marks = P.fill_marks(_freckle_layer(scene, amount=amount), body["face"], area)
        return {tuple(np.round(m[:2], 6)) for m in marks}

    few, more = rows(12.0, body["marked"]), rows(25.0, body["marked"])
    assert few and few < more
    assert rows(25.0, small) < more
