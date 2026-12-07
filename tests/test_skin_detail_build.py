"""Building a skin-detail freckle map and placing blemishes. Pure numpy and OpenCV: no Server, no ComfyUI.

The full freckle build runs its patch fill over the whole map, which takes minutes on CPU, so these tests replace
the two fills with a pass-through. The unwrap, the difference, the colour cap, the scale and the hairline growth
still run. The fill's arithmetic was checked byte for byte against the code it was ported from when it was ported.
"""

from __future__ import annotations

from unittest import mock

import cv2
import numpy as np
import pytest

from pixlstash.services import comfyui_service as CS
from pixlstash.skin_detail import build as B
from pixlstash.skin_detail import geometry as G
from pixlstash.skin_detail import master as M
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
from tests.test_skin_detail import _landmarks, _picture

# Landmarks the blemishes must keep clear of.
FEATURE_VERTICES = (33, 133, 263, 362, 159, 386, 61, 291, 13, 14, 98, 327)


def _map_mm_per_px():
    return float(np.median(SM.mm_per_map_px()[SM.skin_mask() > 0.5]))


def _no_fill(raw, known, target, *args, **kwargs):
    return raw


PAD = (
    150  # the picture is padded this much so there is picture outside the face to check
)


@pytest.fixture(scope="module")
def scene():
    """The synthetic posed face, its picture, and the same picture with dark dots on skin (a master redraw)."""
    lm0 = _landmarks()
    img0 = _picture(G.fit_face(lm0.lm68, lm0.lm106))
    img = np.pad(img0, ((PAD, PAD), (PAD, PAD), (0, 0)), mode="edge")
    lm = FaceLandmarks(
        lm68=lm0.lm68 + [PAD, PAD, 0], lm106=lm0.lm106 + [PAD, PAD], ref="synthetic"
    )
    face = G.fit_face(lm.lm68, lm.lm106)
    master = img.copy()
    ys, xs = np.where(SM.skin_mask() > 0.9)
    rng = np.random.default_rng(1)
    dots = []
    for i in rng.choice(len(xs), 60, replace=False):
        x, y, _, vis = G.project(
            np.array([[float(xs[i]), float(ys[i])]]), face, img.shape
        )[0]
        if vis and 20 < x < img.shape[1] - 20 and 20 < y < img.shape[0] - 20:
            dots.append((x, y))
            cv2.circle(master, (int(round(x)), int(round(y))), 2, (60, 80, 120), -1)
    # The fills are replaced for speed (see the module docstring); the rest of the build is real.
    with (
        mock.patch.object(B, "_fill", _no_fill),
        mock.patch.object(B, "_extension_fill", _no_fill),
    ):
        lab, ext, fields = B.freckle_maps(img, master, lm, 5)
    return dict(
        lm=lm,
        face=face,
        img=img,
        master=master,
        dots=dots,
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
    for seed in range(4):
        for r in B.place_blemishes(seed, 8, []):
            assert mole_skin[int(r["v"]), int(r["u"])] > 0.5, r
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
    f = scene["fields"]
    assert f["amount"] == 0.24 and f["nose"] == 0.3
    assert set(f["seeds"]) == {"nose", "face", "face_thin", "map_thin"}
    assert all(isinstance(v, int) and v >= 0 for v in f["seeds"].values())
    assert (
        set(f["map"]) == {"master_blur_map_px"} and f["map"]["master_blur_map_px"] > 0
    )


def test_freckle_map_scale_hits_the_reference(scene):
    # idea 112: the map's mean |dL*| on skin is 0.934 (the map is stored as float16, so allow its rounding).
    skin = SM.skin_mask() > 0.5
    assert abs(float(np.abs(scene["lab"][..., 0][skin]).mean()) - 0.934) < 2e-3


def test_freckle_map_colour_is_capped_per_unit_of_darkening(scene):
    # idea 55: each pixel's chroma change is at most 0.19 of its lightness change.
    lab = scene["lab"]
    skin = SM.skin_mask() > 0.5
    chroma = np.hypot(lab[..., 1], lab[..., 2])
    limit = 0.19 * np.abs(lab[..., 0]) + 2e-3
    assert (chroma[skin] <= limit[skin]).all()


def _applied(scene, tmp_path):
    """The scene's picture with its freckle maps saved, reloaded and applied the way the plugin applies them."""
    path = tmp_path / "freckles.npz"
    sha = save_maps(path, scene["lab"], scene["ext"])
    f = scene["fields"]
    layer = new_layer(
        "freckles",
        amount=f["amount"],
        nose=f["nose"],
        seeds=f["seeds"],
        map=dict(sha256=sha, master_blur_map_px=f["map"]["master_blur_map_px"]),
    )
    return apply(
        scene["img"], [scene["lm"]], [StackEntry(layer, 1.0, load_maps(path, sha))]
    )


def test_freckle_maps_darken_where_the_dots_were(scene, tmp_path):
    img = scene["img"]
    out, report = _applied(scene, tmp_path)
    assert len(report.drawn) == 1 and not report.skipped
    gray_out = cv2.cvtColor(out, cv2.COLOR_BGR2GRAY).astype(np.float32)
    gray_in = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY).astype(np.float32)
    darker = 0
    for x, y in scene["dots"]:
        x, y = int(round(x)), int(round(y))
        win = (slice(y - 1, y + 2), slice(x - 1, x + 2))
        if gray_out[win].mean() < gray_in[win].mean():
            darker += 1
    assert darker >= 0.8 * len(scene["dots"]), (darker, len(scene["dots"]))


def test_freckle_maps_change_nothing_far_from_the_face(scene, tmp_path):
    img, face = scene["img"], scene["face"]
    out, _ = _applied(scene, tmp_path)
    # The hairline growth reaches about 0.3 map forehead-chin heights (~0.3 face width) past the outline.
    region = G.face_region(face, img.shape).astype(np.uint8)
    far = cv2.distanceTransform(1 - region, cv2.DIST_L2, 5) > 0.35 * face.width
    assert far.sum() > 1000, far.sum()
    assert np.array_equal(out[far], img[far])


def test_freckle_maps_refuses_a_redraw_that_changed_no_skin(scene):
    img, lm = scene["img"], scene["lm"]
    with (
        mock.patch.object(B, "_fill", _no_fill),
        mock.patch.object(B, "_extension_fill", _no_fill),
    ):
        with pytest.raises(ValueError, match="changed no skin"):
            B.freckle_maps(img, img.copy(), lm, 5)


def test_freckle_maps_refuses_pictures_of_different_sizes(scene):
    lm = scene["lm"]
    with pytest.raises(ValueError, match="redraw is"):
        B.freckle_maps(scene["img"], scene["img"][:100], lm, 5)


def test_freckle_maps_refuses_a_bad_seed(scene):
    with pytest.raises(ValueError, match="seed"):
        B.freckle_maps(scene["img"], scene["master"], scene["lm"], -2)


def test_the_line_detector_finds_a_line_and_not_dots():
    # A dark line is found; a row of dots and freckle discs are not.
    n = 400
    lum = np.zeros((n, n), np.float32)
    cv2.line(lum, (50, 100), (250, 110), -6.0, 3)
    for k in range(12):
        cv2.circle(lum, (40 + 25 * k, 250), 3, -6.0, -1)
    lum = cv2.GaussianBlur(lum, (0, 0), 1.0)
    mask = B._line_mask(lum, np.ones_like(lum, bool))
    assert mask[100:111, 60:240].any()
    assert not mask[240:260, :].any()


# ---- the redraw's graph -------------------------------------------------------------------------------------


def test_master_graph_shape_and_models():
    g = M.master_graph("picture.png", (800, 600), [100, 80, 300, 320], seed=1)
    types = {v["class_type"] for v in g.values()}
    assert {
        "UNETLoader",
        "CLIPLoader",
        "VAELoader",
        "ModelSamplingAuraFlow",
        "KSampler",
    } <= types
    # The redraw never saves into the library: its only output is a preview, and no saver node is present.
    outputs = [k for k, v in g.items() if v["class_type"] == "PreviewImage"]
    assert outputs == [M.OUTPUT_NODE]
    assert not {"SaveImage", "PixlStashSaveImage"} & types
    assert not any(t.startswith("PixlStash") and "Saver" in t for t in types)
    assert g["unet"]["inputs"]["unet_name"] == M.UNET
    assert g["clip"]["inputs"] == {
        "clip_name": M.CLIP,
        "type": "lumina2",
        "device": "default",
    }
    assert g["vae"]["inputs"]["vae_name"] == M.VAE
    assert g["shift"]["inputs"]["shift"] == 3.0
    ks = g["ks"]["inputs"]
    assert (
        ks["steps"],
        ks["cfg"],
        ks["sampler_name"],
        ks["scheduler"],
        ks["denoise"],
    ) == (9, 1.0, "euler", "simple", 0.65)
    assert ks["seed"] == 1


def test_master_graph_box_follows_the_face_box():
    g = M.master_graph("picture.png", (800, 600), [100, 80, 300, 320], seed=1)
    assert g["box"]["inputs"]["width"] == 200 and g["box"]["inputs"]["height"] == 240
    assert g["mask"]["inputs"]["x"] == 100 and g["mask"]["inputs"]["y"] == 80
    assert (
        g["mask0"]["inputs"]["width"] == 800 and g["mask0"]["inputs"]["height"] == 600
    )


def test_master_graph_prompt_is_generic_without_a_description():
    g = M.master_graph("picture.png", (800, 600), [100, 80, 300, 320], seed=1)
    text = g["pos"]["inputs"]["text"]
    assert text.startswith("Close-up photograph of the face of the person")
    assert "their nose" in text and "freckle" in text and "n0ra" not in text
    described = M.master_graph(
        "picture.png",
        (800, 600),
        [100, 80, 300, 320],
        seed=1,
        who="a woman in her thirties",
        pronoun="her",
    )
    assert "a woman in her thirties" in described["pos"]["inputs"]["text"]


@pytest.mark.parametrize(
    "bbox, seed",
    [
        ([100, 80, 900, 320], 1),
        ([300, 80, 100, 320], 1),
        ([-1, 0, 10, 10], 1),
        ([1, 2, 3], 1),
        ([1, 1, 5, 5], -1),
    ],
)
def test_master_graph_refuses_a_box_outside_the_picture_or_a_bad_seed(bbox, seed):
    with pytest.raises(ValueError):
        M.master_graph("picture.png", (800, 600), bbox, seed=seed)


def test_redraw_refuses_a_missing_model_without_uploading(monkeypatch):
    uploaded = []
    monkeypatch.setattr(M, "_comfyui_url", lambda server: "http://127.0.0.1:1")
    monkeypatch.setattr(
        M,
        "_picture_array",
        lambda server, pid: ("/x.png", np.zeros((60, 60, 3), np.uint8)),
    )
    monkeypatch.setattr(M, "_missing_models", lambda base: [M.UNET])
    monkeypatch.setattr(
        CS, "_upload_image_to_comfyui", lambda *a, **k: uploaded.append(a) or "x.png"
    )
    with pytest.raises(M.MasterError, match=M.UNET):
        M.redraw_face(None, 1, [1, 1, 20, 20], 1, 1)
    assert uploaded == []


@pytest.mark.parametrize(
    "bbox, says",
    [
        ([100, 80, 300], "must be"),
        ([100, 80, 300, 320, 5], "must be"),
        ([100, "x", 300, 320], "not numbers"),
    ],
)
def test_master_graph_refuses_a_malformed_face_box_in_plain_words(bbox, says):
    with pytest.raises(ValueError, match=f"face box .*{says}"):
        M.master_graph("picture.png", (800, 600), bbox, seed=1)
