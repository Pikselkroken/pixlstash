"""The 3D-figure route's pure parts: words, graphs, swap geometry, install pins."""

import subprocess
import threading
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image

from pixlstash.services import location_angles
from pixlstash.studio_figures import extra, graphs, light, prompt, shoot, swap
from tests.cmyk_vectors import (
    assert_shows_through_profile,
    cmyk_picture,
    cmyk_profile,
)


def test_the_words_are_the_three_parts_and_the_fixed_glue():
    people = [
        prompt.Person(
            "Ann", "A light blue shirt with a dark blue bowtie.", "with glasses"
        ),
        prompt.Person("Ben", "A casual navy blazer"),
    ]
    scene = prompt.scene_words(
        ["Ann", "Ben"],
        "an office",
        ["talking", ""],
        {"time": "evening", "happening": "rain on the windows"},
    )
    assert scene == (
        "Ann and Ben in an office. Ann, talking. Evening. "
        "Around them: rain on the windows."
    )
    words = prompt.texts(scene, people, "The light comes from behind the people.")
    assert words["main"] == (
        f"{scene} Ann is the person in <Picture 2>. Ben is the person in "
        "<Picture 3>. Ann wears a light blue shirt with a dark blue bowtie. "
        "Ben wears a casual navy blazer. The light comes from behind the people."
    )
    assert words["background"].startswith(prompt.BACKGROUND)
    # Each region's head is its own <Picture 2>.
    assert words["person1"].startswith("Ben is the person in <Picture 2>.")
    assert prompt.face_edit_words(people[0]) == prompt.FACE_EDIT
    assert prompt.face_edit_words(people[1]).endswith(prompt.NO_GLASSES)
    assert prompt.clause("Ann", "") == ""


def test_the_render_graph_has_a_region_per_person_for_the_first_15_steps():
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
    assert (early["start_at_step"], early["end_at_step"]) == (0, 15)
    assert early["positive"] == ["cc1", 0] and early["latent_image"] == ["enc_bg", 2]
    assert late["latent_image"] == ["ks_early", 0] and late["add_noise"] == "disable"
    assert (
        late["start_at_step"] == 15 and early["noise_seed"] == late["noise_seed"] == 7
    )
    assert late["steps"] == 25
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


def test_outfit_and_prop_pictures_are_cited_in_the_order_the_render_feeds_them():
    people = [
        prompt.Person("Ann", "A red coat", outfit_pictured=True),
        prompt.Person("Ben", "A grey suit"),
    ]
    things = [
        prompt.Thing("An umbrella", "open", holder=0, pictured=True),
        prompt.Thing("A green lamp.", pictured=True),
        prompt.Thing("A rug"),
    ]
    words = prompt.texts("S.", people, "L.", things)
    assert words["main"] == (
        "S. Ann is the person in <Picture 2>. Ben is the person in <Picture 3>. "
        "Ann wears a red coat (<Picture 4>). Ben wears a grey suit. "
        "An umbrella (<Picture 5>), open, held by Ann. A green lamp (<Picture 6>). "
        "A rug. L."
    )
    assert words["person0"] == (
        "Ann is the person in <Picture 2>. Ann wears a red coat (<Picture 3>). "
        "An umbrella (<Picture 4>), open, held by Ann. L."
    )
    assert (
        words["person1"]
        == "Ben is the person in <Picture 2>. Ben wears a grey suit. L."
    )
    assert words["prop1"] == "A green lamp (<Picture 2>). L."
    assert "prop0" not in words  # held: said in Ann's region

    g = graphs.render_graph(
        graphs.template(graphs.RENDER),
        canvas="c.png",
        guide="g.png",
        heads=["h0.png", "h1.png"],
        words=words,
        boxes=[[0.1, 0.2, 0.1, 0.5], [0.4, 0.1, 0.2, 0.9]],
        size=(1920, 1088),
        seed=7,
        outfits=["o0.png", None],
        props=[
            graphs.Prop("u.png", holder=0),
            graphs.Prop("l.png", box=[0.7, 0.5, 0.1, 0.2]),
            graphs.Prop(None),
        ],
    )

    def pictures(node):
        found = g[node]["inputs"]
        return [
            found[f"images.image_{n}"]
            for n in range(1, 11)
            if f"images.image_{n}" in found
        ]

    canvas = ["canvas", 0]
    assert pictures("q_enc") == [
        canvas,
        ["hs0", 0],
        ["hs1", 0],
        ["os0", 0],
        ["ts0", 0],
        ["ts1", 0],
    ]
    assert pictures("enc_p0") == [canvas, ["hs0", 0], ["os0", 0], ["ts0", 0]]
    assert pictures("enc_p1") == [canvas, ["hs1", 0]]
    assert (
        g["ts1"]["inputs"]["image"] == ["t1", 0]
        and g["t1"]["inputs"]["image"] == "l.png"
    )
    # The placed lamp has its own region, kept out of the background's.
    assert pictures("enc_t1") == [canvas, ["ts1", 0]]
    assert g["enc_t1"]["inputs"]["prompt"] == "A green lamp (<Picture 2>). L."
    assert g["rm_t1"]["inputs"]["x"] == round(0.7 * 1920) - graphs.CLEAR
    assert g["rm_bg"]["inputs"]["mask"] == ["ru_t1", 0]
    assert "enc_t0" not in g and "enc_t2" not in g


def test_outfit_and_prop_pictures_past_ten_drop_props_first():
    cast = [
        shoot.CastPlan(name, [], [0, 0, 1, 1], outfit_path=path)
        for name, path in [("A", "a"), ("B", None), ("C", "c"), ("D", "d")]
    ]
    props = [
        shoot.PropPlan(what, path)
        for what, path in [("P", "p"), ("Q", "q"), ("R", "r")]
    ]
    plan = shoot.Plan(1, None, "", None, {}, cast, props)
    # The canvas and four heads leave five: three outfits, then two props.
    assert shoot.pictures_kept(plan) == (["a", None, "c", "d"], ["p", "q", None])


def test_an_outfit_picture_whose_exif_does_not_parse_is_sent_shrunk(tmp_path):
    """The library imports such a picture as stored. Wrong if reading it for
    the render raises, or sends it bigger than a plain shot's reference."""
    path = tmp_path / "damaged.png"
    Image.new("RGB", (2048, 1024)).save(path, exif=b"XX*\x00\x08\x00\x00\x00")

    assert shoot._reference_picture(path).size == (1448, 724)


def test_the_face_edit_graph_fills_its_two_pictures_and_words_and_loads_no_lora():
    g = graphs.face_graph(
        graphs.template(graphs.FACE_EDIT), crop="a.png", ref="b.png", words="W", seed=3
    )
    assert not any(
        "Adapter" in node["class_type"] or "Lora" in node["class_type"]
        for node in g.values()
    )
    assert g["q_cache"]["inputs"]["model"] == ["q_unet", 0]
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
    edited = Image.new("RGB", (swap.SIDE, swap.SIDE), (250, 0, 0))
    out = np.asarray(swap.paste(im, [(face, crop, edited, swap.BIG)]))
    x0, y0, x1, y1 = crop
    inside = out[y0:y1, x0:x1]
    # The face's middle takes the swap; outside the crop nothing moves.
    fx, fy = (
        round((face[0] + face[2]) / 2 * 1920),
        round((face[1] + face[3]) / 2 * 1088),
    )
    assert tuple(out[fy, fx]) == (250, 0, 0)
    assert (inside[..., 0] > 10).any() and (inside[..., 0] == 10).any()
    rest = out.copy()
    rest[y0:y1, x0:x1] = (10, 20, 30)
    assert (rest == (10, 20, 30)).all()


def test_headwear_pastes_the_face_only_up_to_the_brows():
    face = [0.45, 0.40, 0.55, 0.60]
    crop = swap.crop_box(face, 1000, 1000)
    W = H = 1000
    big = swap.ovals((W, H), [(face, crop, None, swap.BIG)])
    brow = swap.ovals((W, H), [(face, crop, None, swap.BROW)])
    centre = (500, 500)  # the face's middle takes the face either way
    assert big[centre] == pytest.approx(1, abs=1e-3)
    assert brow[centre] == pytest.approx(1, abs=1e-3)
    forehead = (round(0.40 * H - 0.5 * 0.2 * H), 500)  # half a face above the box
    assert big[forehead] > 0.9 and brow[forehead] == 0
    assert not swap.ovals((W, H), []).any()


@pytest.mark.parametrize(
    ("outfit", "headwear"),
    [
        ("A red baseball cap and a grey hoodie", True),
        ("Black coat, wool hats", True),
        ("A long cape over a white dress", False),
        ("A raincoat with the hood up", True),
        ("A hoodie with the hood down", False),
        ("A dress with cap sleeves", False),
        ("", False),
    ],
)
def test_headwear_is_read_from_the_outfit_by_whole_words(outfit, headwear):
    assert prompt.wears_headwear(prompt.Person("Ann", outfit)) is headwear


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


def test_pip_installs_hashed_wheels_without_dependencies(monkeypatch, tmp_path):
    seen = {}

    def run(args, env, **_kw):
        seen.update(args=args, env=env)
        site = __import__("pathlib").Path(args[args.index("--target") + 1])
        (site / "anny").mkdir(parents=True)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(extra.subprocess, "run", run)
    monkeypatch.setenv("PYTHONPATH", "/somewhere")
    monkeypatch.setenv("PIXLSTASH_TEST_TOKEN", "test-token")
    (tmp_path / "olderpins").mkdir()
    (tmp_path / "olderpins" / ".complete").write_text("done")
    # Another process's pin set, still being made: never swept.
    (tmp_path / "halfmade").mkdir()
    # A live install's staging is kept; one older than any install can be is not.
    (tmp_path / ".installing-live").mkdir()
    old = tmp_path / ".installing-dead"
    old.mkdir()
    __import__("os").utime(old, (0, 0))
    folder = tmp_path / "newpins"
    assert extra._pip_install(folder) is None
    for flag in ("--no-deps", "--only-binary=:all:", "--require-hashes", "--target"):
        assert flag in seen["args"]
    assert "PYTHONPATH" not in seen["env"] and "PIXLSTASH_TEST_TOKEN" not in seen["env"]
    assert (folder / ".complete").is_file() and (folder / "anny").is_dir()
    assert not (tmp_path / "olderpins").exists()
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        ".installing-live",
        "halfmade",
        "newpins",
    ]

    monkeypatch.setattr(
        extra.subprocess,
        "run",
        lambda args, **_kw: subprocess.CompletedProcess(
            args, 1, "", "ERROR: hash mismatch"
        ),
    )
    assert (
        extra._pip_install(tmp_path / "other")
        == "The install failed: ERROR: hash mismatch"
    )
    assert not (tmp_path / "other").exists()


def test_one_shoot_runs_at_a_time(monkeypatch):
    go = threading.Event()
    monkeypatch.setattr(shoot, "_shoot", lambda *a: go.wait(5) and 42)
    plan = shoot.Plan(1, None, "", None, {}, [])
    first = shoot.start(None, plan, "http://comfy.invalid", {}, {})
    with pytest.raises(shoot.Busy):
        shoot.start(None, plan, "http://comfy.invalid", {}, {})
    assert shoot.running()
    go.set()
    for _ in range(100):
        if not shoot.running():
            break
        threading.Event().wait(0.05)
    assert shoot.job(first)["state"] == "done" and shoot.job(first)["picture_id"] == 42


def test_a_graph_is_waited_on_and_its_first_picture_read(monkeypatch):
    monkeypatch.setattr(shoot, "POLL_SECONDS", 0)
    histories = iter([("running", None), ("success", None)])
    monkeypatch.setattr(
        shoot, "_submit_comfyui_prompt", lambda url, g: {"prompt_id": "p1"}
    )
    monkeypatch.setattr(shoot, "_fetch_comfyui_history", lambda url, pid: {})
    monkeypatch.setattr(
        shoot, "_extract_history_status_and_error", lambda h, pid: next(histories)
    )
    monkeypatch.setattr(
        shoot,
        "_extract_history_entry",
        lambda h, pid: {"outputs": {"save": {"images": [{"filename": "a.png"}]}}},
    )
    png = shoot._png(Image.new("RGB", (4, 3), (1, 2, 3)))
    monkeypatch.setattr(shoot, "_download_comfyui_image", lambda url, e: (png, ".png"))
    assert shoot._run_graph("http://comfy.invalid", {}, "render").size == (4, 3)
    monkeypatch.setattr(
        shoot,
        "_extract_history_status_and_error",
        lambda h, pid: ("error", "Out of memory"),
    )
    with pytest.raises(RuntimeError, match="Out of memory"):
        shoot._run_graph("http://comfy.invalid", {}, "render")


def test_the_face_comes_from_the_first_reference_that_has_one(monkeypatch, tmp_path):
    a, b = tmp_path / "a.png", tmp_path / "b.png"

    def head(path, side=swap.HEAD_SIDE, *, near):
        if path == a:
            raise ValueError("No face found")
        return Image.new("RGB", (side, side))

    monkeypatch.setattr(swap, "head_picture", head)
    assert shoot._face_reference(shoot.CastPlan("Ann", [a, b], [0, 0, 1, 1])) == b
    with pytest.raises(RuntimeError, match="No face was found in any of Ann"):
        shoot._face_reference(shoot.CastPlan("Ann", [a], [0, 0, 1, 1]))


def test_the_head_is_the_person_s_own_face_in_a_group_picture(monkeypatch, tmp_path):
    """Someone else's bigger face is on the left; the person's stored face box
    says theirs is the small one on the right."""
    path = tmp_path / "group.png"
    im = Image.new("RGB", (1000, 600), (255, 0, 0))
    im.paste((0, 0, 255), (500, 0, 1000, 600))
    im.save(path)
    faces = [
        SimpleNamespace(bbox=np.array([100.0, 100.0, 300.0, 300.0])),
        SimpleNamespace(bbox=np.array([800.0, 200.0, 860.0, 260.0])),
    ]
    monkeypatch.setattr(swap, "face_app", lambda: SimpleNamespace(get=lambda a: faces))
    head = swap.head_picture(path, near=[[768.0, 128.0, 896.0, 320.0]])
    assert head.getpixel((head.width // 2, head.height // 2)) == (0, 0, 255)
    # Shown twice (a character sheet), their first box missed: the next one.
    head = swap.head_picture(
        path, near=[[384.0, 384.0, 512.0, 512.0], [768.0, 128.0, 896.0, 320.0]]
    )
    assert head.getpixel((head.width // 2, head.height // 2)) == (0, 0, 255)
    # With no stored box (a thumbnail standing in), the biggest face.
    head = swap.head_picture(path, near=None)
    assert head.getpixel((head.width // 2, head.height // 2)) == (255, 0, 0)
    # Their face was not detected (a box drawn by hand): no face, not a neighbour's.
    with pytest.raises(ValueError):
        swap.head_picture(path, near=[[384.0, 384.0, 512.0, 512.0]])


def _measured(**changes) -> swap.FaceMeasure:
    """A calm, clear face looking at the camera, with *changes*."""
    calm = dict(
        det_score=0.8, height=400.0, gap=0.0, turn=0.0, eyes=0.3, sharpness=300.0
    )
    return swap.FaceMeasure(**{**calm, **changes})


def test_the_calmest_clear_reference_face_wins():
    calm, laugh = _measured(), _measured(gap=0.11)
    assert swap.calmest({"laugh": laugh, "calm": calm}, 0.0) == "calm"
    # A turn like the drawn head's wins; the turn is signed.
    left, right = _measured(turn=-40.0), _measured(turn=40.0)
    assert swap.calmest({"left": left, "right": right}, 35.0) == "right"
    assert swap.calmest({"right": right, "left": left}, -35.0) == "left"
    # Open eyes, size and sharpness decide between faces alike in both.
    for worse in ({"eyes": 0.15}, {"height": 100.0}, {"sharpness": 5.0}):
        faces = {"worse": _measured(**worse), "calm": calm}
        assert swap.calmest(faces, 0.0) == "calm", worse


def test_an_unclear_reference_face_is_never_the_calmest():
    unsure, small = _measured(det_score=0.59), _measured(height=95.0)
    laugh = _measured(gap=0.11, turn=60.0, det_score=0.6, height=96.0)
    faces = {"unsure": unsure, "small": small, "laugh": laugh}
    assert swap.calmest(faces, 0.0) == "laugh"
    del faces["laugh"]
    assert swap.calmest(faces, 0.0) is None


def test_the_calmness_is_the_research_s_score():
    assert swap.calmness(_measured(height=512.0, sharpness=1000.0), 0.0) == (
        pytest.approx(1.0)
    )
    # Each at its first step down: 1/e of the mouth and turn shares, half the eyes.
    face = _measured(gap=0.03, turn=-10.0, eyes=0.225, height=256.0, sharpness=10**1.5)
    assert swap.calmness(face, 10.0) == pytest.approx(
        0.7 / np.e + 0.075 + 0.0375 + 0.0375
    )
    # Lips measured as crossed are closed, not better than closed.
    assert swap.calmness(_measured(gap=-0.05), 0.0) == swap.calmness(_measured(), 0.0)


def test_a_reference_face_is_measured_from_its_landmarks(monkeypatch, tmp_path):
    points = np.zeros((68, 3))
    for first in (36, 42):  # each eye 20 px wide and 5 px open
        points[first : first + 6, :2] = [
            (0, 0), (5, -2.5), (15, -2.5), (20, 0), (15, 2.5), (5, 2.5)
        ]  # fmt: skip
    points[[61, 62, 63], 1] = 150
    points[[67, 66, 65], 1] = 170
    own = SimpleNamespace(
        # Past the picture's right edge, as the detector gives a cut-off face.
        bbox=np.array([300.0, 100.0, 500.0, 300.0]),
        det_score=0.7,
        landmark_3d_68=points,
        pose=np.array([5.0, -30.0, 2.0]),  # pitch, turn, roll
    )
    other = SimpleNamespace(bbox=np.array([0.0, 0.0, 290.0, 290.0]))
    app = SimpleNamespace(get=lambda _: [other, own])
    monkeypatch.setattr(swap, "face_app", lambda: app)
    path = tmp_path / "ann.png"
    Image.new("RGB", (400, 400), (200, 200, 200)).save(path)

    face = swap.measure(path, near=[[300.0, 100.0, 500.0, 300.0]])
    assert (face.det_score, face.height, face.turn) == (0.7, 200.0, -30.0)
    assert face.gap == pytest.approx(0.1)
    assert face.eyes == pytest.approx(0.25)
    # A plain picture has no detail: the black past its edge is not counted.
    assert face.sharpness == 0.0
    noise = np.random.default_rng(0).integers(0, 255, (400, 400), np.uint8)
    Image.fromarray(noise).convert("RGB").save(path)
    assert swap.measure(path, near=[[300.0, 100.0, 500.0, 300.0]]).sharpness > 1000
    with pytest.raises(ValueError):
        swap.measure(path, near=[[0.0, 350.0, 50.0, 400.0]])


def test_only_the_person_s_readable_reference_faces_are_measured(monkeypatch):
    good, faceless, broken = "good.png", "faceless.png", "broken.png"
    boxes = {path: [[1, 2, 3, 4]] for path in (good, faceless, broken)}
    seen = []

    def measure(path, *, near):
        seen.append((path, near))
        if path == faceless:
            raise ValueError("No face found")
        if path == broken:
            raise OSError("cannot identify image file")
        return _measured()

    monkeypatch.setattr(swap, "measure", measure)
    member = shoot.CastPlan(
        "Ann", ["unboxed.png", faceless, broken, good], [0, 0, 1, 1], face_boxes=boxes
    )
    assert shoot._face_measures(member) == {good: _measured()}
    # With no stored box, the biggest face could be a bystander's.
    assert seen == list(zip((faceless, broken, good), [[[1, 2, 3, 4]]] * 3))


@pytest.mark.parametrize("side", [-1, 1])
def test_a_head_turned_away_keeps_the_face_the_render_drew(monkeypatch, side):
    """The turn is read off the drawn head, then decides whether it is edited."""
    pose = np.zeros(3)
    drawn = SimpleNamespace(bbox=np.array([100.0, 100.0, 200.0, 200.0]), pose=pose)
    monkeypatch.setattr(
        swap, "face_app", lambda: SimpleNamespace(get=lambda _: [drawn])
    )
    monkeypatch.setitem(shoot._jobs, "job", {"notes": []})
    ann = shoot.CastPlan("Ann", ["a"], [0, 0, 1, 1])

    def reference(turn):
        pose[1] = turn
        _box, seen = swap.face_in(Image.new("RGB", (640, 480)), [0.3, 0.2, 0.6, 0.9])
        return shoot._edit_reference("job", ann, seen, "a", {"a": _measured()})

    assert reference(side * 60.0) == "a"
    assert shoot.job("job")["notes"] == []
    assert reference(side * 80.0) is None
    assert shoot.job("job")["notes"] == [
        "Ann's head is turned away from the camera, so they kept the face the "
        "render drew."
    ]


def test_the_face_edit_is_given_the_calmest_reference_or_the_first():
    ann = shoot.CastPlan("Ann", ["first", "calm"], [0, 0, 1, 1])

    def reference(turn, first, calm):
        measures = {"first": first, "calm": calm}
        return shoot._edit_reference("job", ann, turn, "first", measures)

    assert reference(0.0, _measured(gap=0.11), _measured()) == "calm"
    # None is clear: the first picture with a face, as the render's head is.
    unclear = _measured(height=50.0, gap=0.11), _measured(det_score=0.5)
    assert reference(0.0, *unclear) == "first"


def test_a_picture_whose_exif_does_not_parse_is_framed_and_its_head_cut(
    monkeypatch, tmp_path
):
    """The library imports such a picture as stored. Wrong if reading it as a
    location or a reference picture raises."""
    path = tmp_path / "damaged.png"
    Image.new("RGB", (400, 300)).save(path, exif=b"XX*\x00\x08\x00\x00\x00")
    app = SimpleNamespace(get=lambda bgr: [SimpleNamespace(bbox=[150, 100, 250, 200])])
    monkeypatch.setattr(swap, "face_app", lambda: app)

    assert shoot.frame_of(path, None).size == (400, 300)
    assert swap.head_picture(path, near=None).size == (swap.HEAD_SIDE, swap.HEAD_SIDE)


def _turned_photo(monkeypatch, path) -> np.ndarray:
    """The photo ``turn_windows`` hands to the turn of the picture at *path*."""
    turned = []

    def turn_window(photo, focal, horizon, turn):
        turned.append(photo)
        return np.dstack([photo, np.full(photo.shape[:2], 255, np.uint8)])

    vault = SimpleNamespace(
        db=SimpleNamespace(
            run_immediate_read_task=lambda *_: [SimpleNamespace(file_path=path.name)]
        ),
        library_picture_path=lambda _: str(path),
    )
    monkeypatch.setattr(location_angles, "_room_camera", lambda _: (1000.0, 400.0))
    monkeypatch.setattr(location_angles, "turn_window", turn_window)
    monkeypatch.setattr(
        location_angles, "_import_output_images", lambda *_: ([], [], [7])
    )

    assert location_angles.turn_windows(SimpleNamespace(vault=vault), 1, ["left"]) == [
        7
    ]
    return turned[0]


def test_a_cmyk_location_is_framed_and_turned_in_the_colours_its_profile_gives(
    monkeypatch, tmp_path
):
    """The figure shoot's canvas and the turned windows are pictures a person
    gets, so a scan comes out as the lightbox shows it."""
    profile = cmyk_profile()
    data = cmyk_picture(profile)
    path = tmp_path / "scan.jpg"
    path.write_bytes(data)

    assert_shows_through_profile(shoot.frame_of(path, None), data, profile)
    assert_shows_through_profile(_turned_photo(monkeypatch, path), data, profile)


def test_a_transparent_picture_is_framed_turned_and_cut_over_white(
    monkeypatch, tmp_path
):
    """The three pictures made for ComfyUI are opaque, so the colour stored under
    a clear pixel would show in them."""
    path = tmp_path / "cut-out.png"
    Image.new("RGBA", (1200, 800), (255, 0, 0, 0)).save(path)
    found = SimpleNamespace(bbox=[400, 200, 800, 600])
    monkeypatch.setattr(swap, "face_app", lambda: SimpleNamespace(get=lambda _: []))
    monkeypatch.setattr(swap, "own_face", lambda *_: found)

    for made in (
        shoot.frame_of(path, None),
        _turned_photo(monkeypatch, path),
        swap.head_picture(path, near=None),
    ):
        assert np.asarray(made)[..., :3].min() == 255


def test_a_cmyk_reference_gives_a_head_in_the_colours_its_profile_gives(
    monkeypatch, tmp_path
):
    """The head goes to the face swap, so it has the reference's own colours."""
    profile = cmyk_profile()
    data = cmyk_picture(profile)
    path = tmp_path / "scan.jpg"
    path.write_bytes(data)
    found = SimpleNamespace(bbox=[400, 200, 800, 600])
    monkeypatch.setattr(swap, "face_app", lambda: SimpleNamespace(get=lambda _: []))
    monkeypatch.setattr(swap, "own_face", lambda *_: found)

    assert_shows_through_profile(swap.head_picture(path, near=None), data, profile)


def test_an_acronym_keeps_its_capitals_in_the_words():
    assert prompt.clause("Ann", "LED strip top") == "Ann wears LED strip top."
    assert prompt.clause("Ann", "LED-lit vest") == "Ann wears LED-lit vest."
    assert prompt.clause("Ann", "Denim jacket") == "Ann wears denim jacket."
    assert prompt.clause("Ann", "LEDs along the hem") == "Ann wears LEDs along the hem."
    assert prompt.clause("Ann", "PVC/leather jacket") == "Ann wears PVC/leather jacket."
    assert prompt.clause("Ann", "N95-grade mask") == "Ann wears N95-grade mask."
    assert prompt.clause("Ann", "Late-90s flannel") == "Ann wears late-90s flannel."
    assert prompt.clause("Ann", "Mid-30s, grey suit") == "Ann wears mid-30s, grey suit."
    assert prompt.clause("Ann", "B-52 bomber jacket") == "Ann wears B-52 bomber jacket."
    assert prompt.scene_words(["Ann"], "", [""], {"time": "LED-lit evening"}) == (
        "Ann. LED-lit evening."
    )


def test_a_time_after_the_weather_starts_lower_case_in_the_words():
    setting = {"weather": "Light rain", "time": "Late evening"}
    assert prompt.scene_words(["Ann"], "", [""], setting) == (
        "Ann. Light rain, late evening."
    )


def test_the_floor_is_read_at_the_frame_s_own_shape():
    assert light.floor_size(2560, 1440) == (2720, 1530)
    assert light.floor_size(1200, 1200) == (2720, 2720)


def test_feet_at_or_above_the_horizon_are_refused_by_name():
    below = shoot.CastPlan("Ann", [], [0.1, 0.5, 0.2, 0.4])  # feet at row 900 of 1000
    shoot.check_feet([below], 1000, 600.0)
    above = shoot.CastPlan("Ben", [], [0.5, 0.1, 0.2, 0.4])  # feet at row 500
    with pytest.raises(RuntimeError, match="Ben's feet are at or above the horizon"):
        shoot.check_feet([below, above], 1000, 600.0)


def test_two_people_with_one_name_each_keep_what_they_are_doing():
    assert prompt.scene_words(["Ann", "Ann"], "", ["reading", "waving"], {}) == (
        "Ann and Ann. Ann, reading. Ann, waving."
    )
