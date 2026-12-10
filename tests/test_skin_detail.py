"""The skin-detail drawing core: freckle, mole and blemish layers applied to a face.

The fixture is synthetic: the canonical face posed at a known turn (so the landmarks are exact), painted as
flat skin with dark features to measure its blur on, and a seeded freckle map. No real face is involved.
Byte-identity with the research renders was checked when the core was ported (6 research faces x 3 dial
settings, each layer alone and combined, 0 pixels different); these tests hold the properties that make a
saved layer trustworthy: it redraws the same bytes, switching a layer off touches nothing it never drew,
the approved limits are enforced, and every stored drawing number is read.
"""

import copy
import json

import cv2
import numpy as np
import pytest

from pixlstash.skin_detail import apply as A
from pixlstash.skin_detail import geometry as G
from pixlstash.skin_detail import layers as L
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

SIZE = 420
YAW_DEG = 20.0
SCALE = 22.0  # px per cm of the canonical face


def _posed(points, yaw_deg=YAW_DEG):
    a = np.radians(yaw_deg)
    ry = np.array([[np.cos(a), 0, np.sin(a)], [0, 1, 0], [-np.sin(a), 0, np.cos(a)]])
    flip = np.diag([1.0, -1.0, -1.0])  # canonical y up, z out -> picture y down, z away
    return (SCALE * (flip @ ry @ points.T)).T + [SIZE / 2, SIZE / 2 - 10, 0]


def _landmarks(yaw_deg=YAW_DEG):
    lm68 = _posed(G.A68, yaw_deg)
    lm106 = np.zeros((106, 2))
    lm106[G.NOSE106] = _posed(G.N106, yaw_deg)[:, :2]
    return FaceLandmarks(lm68=lm68, lm106=lm106, ref="synthetic")


def _picture(face):
    """Flat skin lit from the left, with dark eyes, brows and lips so the face has edges to measure."""
    rng = np.random.default_rng(7)
    img = np.empty((SIZE, SIZE, 3), np.float32)
    img[:] = (150, 172, 214)  # BGR skin
    img *= np.linspace(1.08, 0.92, SIZE)[None, :, None]
    for loop in SM.LOOPS.values():
        cv2.fillPoly(img, [np.round(face.pts[loop]).astype(np.int32)], (60, 60, 90))
    img += rng.normal(0, 1.5, img.shape)
    return np.clip(cv2.GaussianBlur(img, (0, 0), 0.8), 0, 255).astype(np.uint8)


def _freckle_maps():
    """A seeded freckle map: brown spots on the map's skin, grown to the padded canvas unchanged."""
    rng = np.random.default_rng(11)
    lab = np.zeros((G.MAP, G.MAP, 3), np.float32)
    ys, xs = np.where(SM.skin_mask() > 0.9)
    for i in rng.choice(len(xs), 400, replace=False):
        spot = np.zeros((G.MAP, G.MAP), np.float32)
        cv2.circle(spot, (int(xs[i]), int(ys[i])), int(rng.integers(3, 7)), 1.0, -1)
        spot = cv2.GaussianBlur(spot, (0, 0), 1.5)
        lab += spot[..., None] * np.array([-rng.uniform(3, 7), 1.0, 2.0], np.float32)
    ext = np.zeros((G.EXT_N, G.EXT_N, 3), np.float32)
    ext[G.PAD : G.PAD + G.MAP, G.PAD : G.PAD + G.MAP] = lab
    return lab, ext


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
    lm = _landmarks()
    face = G.fit_face(lm.lm68, lm.lm106)
    img = _picture(face)
    path = tmp_path_factory.mktemp("skin_detail") / "freckles.npz"
    sha = save_maps(path, *_freckle_maps())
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
    assert np.allclose(face.pts[:468], _posed(G.V)[:, :2], atol=1e-6)
    assert abs(abs(face.yaw) - YAW_DEG) < 1e-6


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
        ("freckles", 1.01),
        ("freckles", -0.1),
        ("moles", 0.39),
        ("moles", 0.66),
        ("blemishes", 1.5),
        ("moles", True),
    ],
)
def test_strength_outside_the_approved_range_is_refused(kind, strength):
    with pytest.raises(ValueError):
        check_strength(kind, strength)


def test_strength_at_the_approved_limits_is_accepted():
    for kind, lo, hi in (
        ("freckles", 0.0, 1.0),
        ("moles", 0.40, 0.65),
        ("blemishes", 0.0, 1.0),
    ):
        check_strength(kind, lo)
        check_strength(kind, hi)


@pytest.mark.parametrize(
    "kind, path, value",
    [
        ("freckles", ("amount",), 1.11),
        ("freckles", ("nose",), 1.2),
        ("freckles", ("seeds", "nose"), 1.5),
        ("freckles", ("size",), 1.01),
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
    return SIZE - 0.25 - face.pts[:468][vis, 1].max()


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
        small.max() <= 1.5
        and large.max() > 3.5
        and np.median(large) > 1.3 * np.median(small)
    )

    # Uneven takes away the 2.5 mm minimum gap, so freckles now sit closer than 1.5 mm, where none did.
    mm = SM.mm_per_map_px()

    def close(m):
        d = np.hypot(*(m[:, None, :2] - m[None, :, :2]).transpose(2, 0, 1))
        np.fill_diagonal(d, np.inf)
        near_mm = d.min(1) * mm[m[:, 1].astype(int), m[:, 0].astype(int)]
        return float((near_mm < 1.5).mean())

    assert close(face_marks(1.10, 96, 98, rule, dials)) == 0.0
    assert close(face_marks(1.10, 96, 98, rule, dict(dials, uneven=1.0))) > 0.2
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

    grey, warm = lab(swatches[0]), lab(swatches[-1])
    # OpenCV's 8-bit a* and b* are offset by 128; colour 1 is more colourful and more yellow than colour 0.
    assert (
        np.hypot(warm[1] - 128, warm[2] - 128)
        > np.hypot(grey[1] - 128, grey[2] - 128) + 3
    )
    assert warm[2] > grey[2] + 3
    # A layer's own stored numbers set its swatches: colour 0 is the marks' colour, colour 1 the dial rule's.
    rule["dials"]["colour"]["hue_deg"] = 30.0
    other = L.freckle_swatches(rule)
    assert other[0] == swatches[0] and other[-1] != swatches[-1]


def test_every_freckle_part_has_skin_to_place_marks_on():
    """The program freckles spread each part's count over its area; the parts are fixed regions of the
    face map (not of a picture), so none may be empty."""
    area = SM.area()
    for masks in (SM.nose_part_masks(), SM.part_masks()):
        for name, mask in masks.items():
            assert float(area[mask].sum()) > 1.0, name
