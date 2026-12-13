"""The 3D-figure route's pure parts: words, graphs, swap geometry, install pins."""

import numpy as np
import pytest
from PIL import Image

from pixlstash.studio_figures import extra, graphs, prompt, shoot, swap


def test_the_words_are_the_three_parts_and_the_fixed_glue():
    people = [
        prompt.Person(
            "Bernhard", "A light blue shirt with a dark blue bowtie.", "with glasses"
        ),
        prompt.Person("William", "A casual navy blazer"),
    ]
    scene = prompt.scene_words(
        ["Bernhard", "William"],
        "an office",
        {"Bernhard": "talking", "William": ""},
        {"time": "evening", "happening": "rain on the windows"},
    )
    assert scene == (
        "Bernhard and William in an office. Bernhard, talking. Evening. "
        "Around them: rain on the windows."
    )
    words = prompt.texts(scene, people, "The light comes from behind the people.")
    assert words["main"] == (
        f"{scene} Bernhard is the person in <Picture 2>. William is the person in "
        "<Picture 3>. Bernhard wears a light blue shirt with a dark blue bowtie. "
        "William wears a casual navy blazer. The light comes from behind the people."
    )
    assert words["background"].startswith(prompt.BACKGROUND)
    # Each region's head is its own <Picture 2>.
    assert words["person1"].startswith("William is the person in <Picture 2>.")
    assert prompt.head_swap_words(people[0]) == prompt.HEAD_SWAP
    assert prompt.head_swap_words(people[1]).endswith(prompt.NO_GLASSES)
    assert prompt.clause("Ann", "") == ""


def test_the_render_graph_has_a_region_per_person_for_the_first_two_steps():
    base = graphs.template(graphs.RENDER)
    words = {"main": "M", "background": "B", "person0": "P0", "person1": "P1"}
    g = graphs.render_graph(
        base,
        canvas="c.png",
        guide="g.png",
        heads=["h0.png", "h1.png"],
        words=words,
        boxes=[[0.1, 0.2, 0.1, 0.5], [0.9, 0.1, 0.2, 0.9]],
        size=(1920, 1088),
        seed=7,
    )
    assert g["canvas"]["inputs"]["image"] == "c.png"
    assert g["cn_image"]["inputs"]["image"] == "g.png"
    assert g["q_enc"]["inputs"]["images.image_3"] == ["hs1", 0]
    assert g["enc_p1"]["inputs"]["prompt"] == "P1"
    assert g["enc_p1"]["inputs"]["images.image_2"] == ["hs1", 0]
    # The box grows by 24 px and stays in the frame.
    assert (
        g["rm_p0"]["inputs"]["x"] == 192 - 24 and g["rm_p0"]["inputs"]["y"] == 218 - 24
    )
    assert g["rmb_p1"]["inputs"]["width"] == 1920 - (1728 - 24)
    early, late = g["ks_early"]["inputs"], g["ks"]["inputs"]
    assert (early["start_at_step"], early["end_at_step"]) == (0, 2)
    assert early["positive"] == ["cc1", 0] and early["latent_image"] == ["enc_bg", 2]
    assert late["latent_image"] == ["ks_early", 0] and late["add_noise"] == "disable"
    assert late["start_at_step"] == 2 and early["noise_seed"] == late["noise_seed"] == 7
    assert g["save"]["class_type"] == "PreviewImage"
    assert "h0" in g and base["q_enc"]["inputs"]["prompt"] != "M"  # base untouched
    with pytest.raises(ValueError):
        graphs.render_graph(
            base,
            canvas="c",
            guide="g",
            heads=[],
            words=words,
            boxes=[],
            size=(16, 16),
            seed=1,
        )


def test_the_head_swap_graph_fills_its_two_pictures_and_words():
    g = graphs.swap_graph(
        graphs.template(graphs.HEAD_SWAP), crop="a.png", ref="b.png", words="W", seed=3
    )
    assert (
        g["crop"]["inputs"]["image"] == "a.png"
        and g["ref"]["inputs"]["image"] == "b.png"
    )
    assert g["enc"]["inputs"]["prompt"] == "W" and g["ks"]["inputs"]["seed"] == 3
    assert g["save"]["class_type"] == "PreviewImage"


def test_the_swap_crop_stays_in_the_picture_and_the_mask_is_soft():
    face = [0.95, 0.02, 0.99, 0.08]
    crop = swap.crop_box(face, 1920, 1088)
    assert crop[2] <= 1920 and crop[1] >= 0 and crop[2] - crop[0] == crop[3] - crop[1]
    mask = swap.blend_mask(face, 1920, 1088, crop)
    assert mask.shape == (swap.SIDE, swap.SIDE)
    assert mask.max() == pytest.approx(1.0, abs=1e-3) and mask.min() == 0
    assert 0 < ((mask > 0) & (mask < 1)).mean()
    det = swap.figure_det([0.5, 0.05, 0.6, 0.9])
    assert det == pytest.approx([0.47, 0.0, 1.0, 0.95])
    im = Image.new("RGB", (1920, 1088), (10, 20, 30))
    same = swap.paste(
        im, [(face, crop, Image.new("RGB", (swap.SIDE, swap.SIDE), (10, 20, 30)))]
    )
    assert np.array_equal(np.asarray(same), np.asarray(im))


def test_the_canvas_keeps_the_frame_s_shape_at_the_research_size():
    assert shoot.canvas_size(2560, 1440) == (1920, 1088)
    assert shoot.canvas_size(1440, 2560) == (1088, 1920)
    w, h = shoot.canvas_size(1000, 1000)
    assert w == h == 1920


def test_the_install_is_hashed_wheels_into_a_folder_per_pin_set(monkeypatch, tmp_path):
    lines = extra.requirements().splitlines()
    assert len(lines) == len(extra.PACKAGES)
    assert all("==" in line and "--hash=sha256:" in line for line in lines)
    monkeypatch.setattr(extra, "target_dir", lambda: tmp_path / "pins")
    monkeypatch.setattr(extra, "_in_app_env", lambda: False)
    assert extra.activate() is False
    (tmp_path / "pins").mkdir()
    (tmp_path / "pins" / ".complete").write_text("done")
    monkeypatch.setattr("sys.path", list(__import__("sys").path))
    assert extra.activate() is True
    assert str(tmp_path / "pins") == __import__("sys").path[-1]
