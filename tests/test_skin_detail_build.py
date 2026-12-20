"""Making a skin-detail freckle map and placing blemishes. Pure numpy and OpenCV: no Server, no picture model.

The freckle map comes from stored numbers and a seed (research idea 139); the port was checked byte for byte
against the research generator when it was ported. These tests hold what a change could break without anyone
seeing it in one picture: the same seed gives the same bytes, the placement grid is the right way round, and an
applied map changes the face and nothing far from it.
"""

from __future__ import annotations

import cv2
import numpy as np
import pytest

from pixlstash.skin_detail import apply as A
from pixlstash.skin_detail import build as B
from pixlstash.skin_detail import geometry as G
from pixlstash.skin_detail import layers as L
from pixlstash.skin_detail import skin_map as SM
from pixlstash.skin_detail.apply import (
    FaceLandmarks,
    StackEntry,
    apply,
    check_layer,
    load_maps,
    new_layer,
    save_maps,
)
from pixlstash.skin_detail.layers import BLEMISH_KINDS, MAX_BLEMISHES
from tests.utils import synthetic_face_landmarks, synthetic_face_picture

# Landmarks the blemishes must keep clear of.
FEATURE_VERTICES = (33, 133, 263, 362, 159, 386, 61, 291, 13, 14, 98, 327)


def _map_mm_per_px():
    return float(np.median(SM.mm_per_map_px()[SM.skin_mask() > 0.5]))


PAD = (
    150  # the picture is padded this much so there is picture outside the face to check
)


@pytest.fixture(scope="module", autouse=True)
def _no_hair():
    """The face parser is a 53 MB download; the synthetic picture has no hair for it to find."""
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            A, "parse_hair", lambda img, face, classes: np.zeros(img.shape[:2], bool)
        )
        yield


@pytest.fixture(scope="module")
def scene():
    """The synthetic posed face and its picture, and a freckle map made for seed 5."""
    lm0 = synthetic_face_landmarks()
    img0 = synthetic_face_picture(G.fit_face(lm0.lm68, lm0.lm106))
    img = np.pad(img0, ((PAD, PAD), (PAD, PAD), (0, 0)), mode="edge")
    lm = FaceLandmarks(
        lm68=lm0.lm68 + [PAD, PAD, 0], lm106=lm0.lm106 + [PAD, PAD], ref="synthetic"
    )
    lab, ext, fields = B.freckle_maps(5)
    return dict(
        lm=lm,
        face=G.fit_face(lm.lm68, lm.lm106),
        img=img,
        lab=lab,
        ext=ext,
        fields=fields,
    )


# ---- blemish placement -----------------------------------------------------------------------------------------


def test_place_blemishes_is_deterministic_per_seed():
    a = B.place_blemishes(3, 8, [])
    assert a == B.place_blemishes(3, 8, [])
    assert a != B.place_blemishes(4, 8, [])


def test_place_blemishes_gives_count_records_with_unique_ids():
    assert B.place_blemishes(3, 0, []) == []
    for n in (1, 6, MAX_BLEMISHES):
        recs = B.place_blemishes(3, n, [])
        assert len(recs) == n
        assert len({r["id"] for r in recs}) == n
    # The full count still finds room with the most moles a person can have, one on each cheek and the chin.
    moles = [
        dict(u=300.0, v=600.0, d_mm=8.0),
        dict(u=700.0, v=600.0, d_mm=8.0),
        dict(u=500.0, v=880.0, d_mm=8.0),
    ]
    for seed in range(20):
        assert len(B.place_blemishes(seed, MAX_BLEMISHES, moles)) == MAX_BLEMISHES


def test_place_blemishes_refuses_a_count_outside_the_range():
    with pytest.raises(ValueError):
        B.place_blemishes(3, MAX_BLEMISHES + 1, [])
    with pytest.raises(ValueError):
        B.place_blemishes(3, -1, [])


def test_place_blemishes_keeps_clear_of_the_moles():
    # A mole sits where the first blemish of this seed would go: no blemish may land within 10 mm of it.
    mm = _map_mm_per_px()
    first = B.place_blemishes(0, 1, [])[0]
    avoid = [dict(u=first["u"], v=first["v"], d_mm=3.0)]
    recs = B.place_blemishes(0, 8, avoid)
    assert len(recs) == 8
    for r in recs:
        assert (
            np.hypot(r["u"] - avoid[0]["u"], r["v"] - avoid[0]["v"]) * mm >= 10.0 - 1e-6
        ), r


def test_place_blemishes_stays_on_skin_off_the_features():
    mm = _map_mm_per_px()
    uv = G.UV_PX
    mole_skin = SM.mole_skin()
    # 8 mm clear of the face outline too: the average face fits a real one worst there, so a blemish placed in it
    # lands on the hair, past the jaw or by the ear on another face.
    outline = cv2.convexHull(uv.astype(np.float32))
    for seed in range(4):
        for r in B.place_blemishes(seed, 8, []):
            assert mole_skin[int(r["v"]), int(r["u"])] > 0.5, r
            inside = cv2.pointPolygonTest(outline, (r["u"], r["v"]), True)
            assert inside * mm >= 8.0, r
            for i in FEATURE_VERTICES:
                assert np.hypot(*(uv[i] - [r["u"], r["v"]])) * mm >= 8.0 - 1e-6, (r, i)


def test_place_blemishes_spreads_over_both_sides_chin_and_forehead():
    masks = SM.part_masks()
    recs = B.place_blemishes(9, 8, [])
    zones = {"chin": 0, "forehead": 0, "left": 0, "right": 0}
    for r in recs:
        u, v = int(r["u"]), int(r["v"])
        if masks["chin"][v, u]:
            zones["chin"] += 1
        elif masks["forehead"][v, u]:
            zones["forehead"] += 1
        elif u > SM.REGION_MID:
            zones["left"] += 1
        else:
            zones["right"] += 1
    assert zones == {"chin": 2, "forehead": 2, "left": 2, "right": 2}, zones


def test_place_blemishes_passes_the_layer_check():
    recs = B.place_blemishes(5, 8, [dict(u=512.0, v=600.0, d_mm=3.0)])
    assert {r["kind"] for r in recs} <= set(BLEMISH_KINDS)
    assert all(
        1.7 <= r["d_mm"] <= 3.4 and isinstance(r["seed"], int) and r["seed"] >= 0
        for r in recs
    )
    layer = new_layer("blemishes", blemishes=recs)
    check_layer(layer)


def test_place_blemishes_refuses_a_bad_seed():
    with pytest.raises(ValueError):
        B.place_blemishes(-1, 2, [])


# ---- the freckle map ------------------------------------------------------------------------------------------


def test_freckle_maps_shapes_and_fields(scene):
    assert scene["lab"].shape == (G.MAP, G.MAP, 3)
    assert scene["ext"].shape == (G.EXT_N, G.EXT_N, 3)
    # lab is the middle of the grown map, not a second drawing of it
    assert np.array_equal(
        scene["lab"], scene["ext"][G.PAD : G.PAD + G.MAP, G.PAD : G.PAD + G.MAP]
    )
    f = scene["fields"]
    # A new layer starts at the Subtle look measured on real faces.
    subtle = L.FRECKLE_PRESETS["subtle"]
    assert {k: f[k] for k in subtle} == subtle
    # A new layer starts with the freckles' newer look: bigger and browner than a layer saved before, and no
    # clumping (it drew a repeating pattern of patches).
    assert (f["size"], f["uneven"], f["colour"]) == (0.4, 0.0, 0.6)
    assert set(f["seeds"]) == {"nose", "face", "face_thin", "map_thin"}
    assert all(isinstance(v, int) and v >= 0 for v in f["seeds"].values())
    assert f["map"] == {"master_blur_map_px": 1.422}


def test_the_same_seed_gives_the_same_bytes_and_another_seed_another_map(scene):
    lab, ext, _ = B.freckle_maps(5)
    assert np.array_equal(ext, scene["ext"]) and np.array_equal(lab, scene["lab"])
    other, _, _ = B.freckle_maps(6)
    assert not np.array_equal(other, scene["lab"])


def test_the_map_has_freckles_on_a_zero_mean_skin(scene):
    L = scene["lab"][..., 0]
    skin = SM.skin_mask() > 0.5
    assert abs(float(L[skin].mean())) < 0.1  # the high-pass leaves no overall shift
    assert (
        0.5 < float(np.abs(L[skin]).mean()) < 2.0
    )  # about the reference 0.93 the strength dial scales to
    assert float(L[skin].min()) < -5.0  # some dots are dark enough to read as freckles
    # outside the grown face the map is empty
    assert not scene["ext"][:8].any() and not scene["ext"][:, :8].any()


def test_the_maps_dots_sit_where_the_measured_density_says_per_cm2_of_skin():
    """A map pixel on the nose tip holds twice a cheek's skin: placed per pixel, the tip got half its freckles and the
    inner cheek a quarter too many. Upside down or per pixel, the densities below would not match."""
    w = SM.map_weight()
    pts, real = [], B._stamp
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(B, "_stamp", lambda out, x, y, *a: pts.append((x, y)) or real)
        for seed in range(1, 13):
            B._dots(np.random.default_rng(seed), B.program(), w)
    at = np.clip(np.round(np.array(pts) - G.PAD).astype(int), 0, G.MAP - 1)
    P, area, skin = G.PAD, SM.area(), SM.skin_mask() > 0.5
    field = L._density_field(L._density_key(L.FRECKLE_RULE))[
        P : P + G.MAP, P : P + G.MAP
    ]
    mean = float((field * area)[skin].sum() / area[skin].sum())
    drawn = skin[at[:, 1], at[:, 0]].sum() / area[skin].sum()
    for name in (
        "inner cheek",
        "outer cheek",
        "bridge",
        "upper side",
        "tip",
        "wing",
        "forehead",
        "chin",
    ):
        m = SM.part_masks()[name] & skin
        got = m[at[:, 1], at[:, 0]].sum() / area[m].sum() / drawn
        asked = float((field * area)[m].sum() / area[m].sum()) / mean
        assert abs(got / asked - 1.0) < 0.15, (name, got, asked)


def _applied(scene, tmp_path, amount=None, nose=None, texture_l=None):
    """The scene's picture with its freckle maps saved, reloaded and applied the way the plugin applies them.
    texture_l: None, or the haze's skin texture in its place."""
    path = tmp_path / "freckles.npz"
    sha = save_maps(path, scene["lab"], scene["ext"])
    f = scene["fields"]
    layer = new_layer(
        "freckles",
        amount=f["amount"] if amount is None else amount,
        nose=f["nose"] if nose is None else nose,
        seeds=f["seeds"],
        map=dict(sha256=sha, master_blur_map_px=f["map"]["master_blur_map_px"]),
    )
    if texture_l is not None:
        layer["draw"]["haze"]["texture_l"] = texture_l
    check_layer(layer)
    return apply(
        scene["img"], [scene["lm"]], [StackEntry(layer, 1.0, load_maps(path, sha))]
    )


def test_an_applied_map_changes_the_face_and_nothing_far_from_it(scene, tmp_path):
    img, face = scene["img"], scene["face"]
    out, report = _applied(scene, tmp_path)
    assert len(report.drawn) == 1 and not report.skipped
    region = G.face_region(face, img.shape).astype(bool)
    assert (out[region] != img[region]).any(axis=-1).mean() > 0.2
    # The hairline growth reaches about 0.3 map forehead-chin heights (~0.3 face width) past the outline.
    far = (
        cv2.distanceTransform((~region).astype(np.uint8), cv2.DIST_L2, 5)
        > 0.35 * face.width
    )
    assert far.sum() > 1000, far.sum()
    assert np.array_equal(out[far], img[far])


def test_a_freckle_layer_never_lightens_the_skin(scene, tmp_path):
    # The map is high-passed; drawn whole, its lighter half was a crust of pale flecks between the freckles. The
    # haze's skin texture once lightened a little too; it read as grey grain and is gone, saved layers' included.
    def lightened(texture_l):
        out, _ = _applied(scene, tmp_path, amount=40.0, texture_l=texture_l)
        lab = [
            cv2.cvtColor(x, cv2.COLOR_BGR2LAB)[..., 0].astype(int)
            for x in (out, scene["img"])
        ]
        return lab[0] - lab[1]

    assert lightened(0.0).max() <= 1
    assert lightened(None).max() <= 1  # a layer saved with the texture draws none


def test_a_freckle_layer_at_no_amount_leaves_the_skin_as_it_was(scene, tmp_path):
    # The map's grain between the dots once drew at every amount: a crust that came and went with the layer.
    out, report = _applied(scene, tmp_path, amount=0.0, nose=0.0)
    assert len(report.drawn) == 1 and not report.skipped
    assert np.array_equal(out, scene["img"])


@pytest.mark.parametrize("seed", [-2, 1.5, True, "3"])
def test_freckle_maps_refuses_a_bad_seed(seed):
    with pytest.raises(ValueError, match="seed"):
        B.freckle_maps(seed)
