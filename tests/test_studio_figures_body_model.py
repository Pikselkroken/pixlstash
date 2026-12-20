"""The Studio's numpy body poses as Anny did, and the pose fit still meets its targets.

``regression/anny_body_reference.json`` holds what Anny 0.6.2 (with PyTorch
and roma) gave for the body the Studio builds: bone heads and every 97th
vertex at three phenotypes and poses, and the old Adam pose fit's height and
residuals for two people. The body data is in the app, so these need no
download.
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest
from scipy.spatial.transform import Rotation

from pixlstash.studio_figures import figures
from pixlstash.studio_figures.body import DATA_PATH, Body, body, rotvec_to_rotmat

REFERENCE = json.loads(
    (Path(__file__).parent / "regression" / "anny_body_reference.json").read_text()
)
#: The baked file stores float32: about 2e-7 m off Anny's float64.
POSITION_TOLERANCE_M = 1e-6


@pytest.mark.parametrize(
    "case", REFERENCE["forward"], ids=lambda c: f"g{c['gender']:.0f}-h{c['height']}"
)
def test_the_body_poses_as_anny_did(case):
    """Wrong if the rig, the rest frames, the chain or the skinning differ:
    the cases turn every fitted bone and the root at random."""
    posed = body().pose(case["gender"], case["height"], np.array(case["rotvecs"]))

    heads = np.array(case["bone_heads"])
    assert np.abs(posed["bone_heads"] - heads).max() < POSITION_TOLERANCE_M
    step = case["vertex_step"]
    vertices = np.array(case["vertices"])
    assert np.abs(posed["vertices"][::step] - vertices).max() < POSITION_TOLERANCE_M


def test_posing_a_few_vertices_gives_the_same_vertices():
    """The fit skins only the vertices it targets."""
    rng = np.random.default_rng(1)
    model = body()
    rotvecs = rng.normal(0.0, 0.3, (len(model.bone_labels), 3))
    which = np.array([5, 4000, 13000])

    full = model.pose(1.0, 0.4, rotvecs)["vertices"]
    some = model.pose(1.0, 0.4, rotvecs, vertices=which)["vertices"]

    assert np.allclose(some, full[which])


def test_rotation_vectors_turn_as_scipy_s_do():
    rng = np.random.default_rng(2)
    rotvecs = np.concatenate(
        [
            rng.normal(0.0, 1.5, (20, 3)),
            rng.normal(0.0, 1e-10, (3, 3)),
            np.zeros((1, 3)),
        ]
    )

    got = rotvec_to_rotmat(rotvecs)

    assert np.allclose(got, Rotation.from_rotvec(rotvecs).as_matrix(), atol=1e-12)


def test_the_baked_body_is_the_studio_s_build():
    """Wrong if the file was baked at another age, muscle, weight or
    proportions than the figures use: every figure would be that build."""
    model = Body()

    assert model.phenotype == figures.PHENO
    assert np.allclose(model.vertex_bone_weights.sum(1), 1.0, atol=1e-6)
    assert model.faces.max() < len(model.vertex_bone_weights)
    assert set(figures.OPT_BONES) <= set(model.bone_labels)


def _damaged(arrays):
    arrays["bone_parents"] = arrays["bone_parents"].copy()
    arrays["vertex_bone_indices"] = arrays["vertex_bone_indices"].copy()
    arrays["faces"] = arrays["faces"].copy()
    return arrays


def _loop(a):
    a["bone_parents"][1] = 5


def _negative_parent(a):
    a["bone_parents"][7] = -2


def _no_root(a):
    a["bone_parents"][0] = 0


def _bone_out_of_range(a):
    a["vertex_bone_indices"][10, 0] = len(a["bone_labels"])


def _negative_bone(a):
    a["vertex_bone_indices"][10, 0] = -1


def _face_out_of_range(a):
    a["faces"][3, 2] = len(a["vertices_0"])


def _missing(a):
    del a["bone_tails_per_height_1"]


def _short_weights(a):
    a["vertex_bone_weights"] = a["vertex_bone_weights"][:-1]


def _not_finite(a):
    a["vertices_1"] = a["vertices_1"].copy()
    a["vertices_1"][0, 0] = np.nan


@pytest.mark.parametrize(
    ("damage", "message"),
    [
        (_loop, "parent does not come before it"),
        (_negative_parent, "parent does not come before it"),
        (_no_root, "first bone is not the root"),
        (_bone_out_of_range, "vertex_bone_indices holds an index outside"),
        (_negative_bone, "vertex_bone_indices holds an index outside"),
        (_face_out_of_range, "faces holds an index outside"),
        (_missing, "lacks \\['bone_tails_per_height_1'\\]"),
        (_short_weights, "vertex_bone_weights has shape"),
        (_not_finite, "vertices_1 holds a value that is not finite"),
    ],
    ids=lambda v: getattr(v, "__name__", "")[1:] or None,
)
def test_a_damaged_body_file_is_refused(tmp_path, damage, message):
    """Wrong if a damaged install hangs the figure build (a loop in the
    bones) or poses with the wrong bone instead of saying the file is bad."""
    with np.load(DATA_PATH, allow_pickle=False) as data:
        arrays = _damaged({name: data[name] for name in data.files})
    damage(arrays)
    path = tmp_path / "anny_body.npz"
    np.savez(path, **arrays)

    with pytest.raises(ValueError, match=f"{path} is damaged: .*{message}"):
        Body(path)


@pytest.mark.parametrize(
    "fit", REFERENCE["fits"], ids=lambda f: "gender" + str(f["person"]["gender"])
)
def test_the_pose_fit_meets_its_targets_as_the_old_fit_did(fit):
    """The old fit ran 600 Adam steps through PyTorch's autograd; this one is
    least squares on the same terms. Wrong if any target ends further off
    than it did, by more than half a millimetre."""
    person = fit["person"]

    phenotype, rest_height = figures._phenotype(person)
    vertices, heads, residuals = figures._pose(person, phenotype)

    assert phenotype["height"] == pytest.approx(fit["phenotype_height"], abs=1e-9)
    assert rest_height == pytest.approx(fit["rest_h"], abs=1e-6)
    assert residuals.keys() == fit["resid"].keys()
    for bone, old in fit["resid"].items():
        assert residuals[bone] <= old + 5e-4, bone
    assert vertices[:, 2].min() == 0.0
    assert heads.shape == (len(body().bone_labels), 3)


@pytest.mark.parametrize(
    "fit", REFERENCE["fits"], ids=lambda f: "gender" + str(f["person"]["gender"])
)
def test_the_pose_fit_turns_the_head_towards_the_other_person(fit):
    """The nose is the fit's one vertex target. Wrong if the head stays
    straight: the stiff neck holds it to about two thirds of the turn asked."""
    person = fit["person"]
    phenotype, _ = figures._phenotype(person)
    rest = body().pose(phenotype["gender"], phenotype["height"])
    _, targets = figures._targets(person, rest["vertices"], rest["bone_heads"])
    (nose,) = targets
    neck = body().bone_labels.index("neck02")

    vertices, heads, _ = figures._pose(person, phenotype)

    def heading(nose_at, neck_at):
        x, y = (nose_at - neck_at)[:2]
        return np.degrees(np.arctan2(y, x))

    turn = heading(vertices[nose], heads[neck]) - heading(
        rest["vertices"][nose], rest["bone_heads"][neck]
    )
    turn = (turn + 180.0) % 360.0 - 180.0
    assert np.sign(turn) == np.sign(person["head"])
    assert 0.4 * abs(person["head"]) <= abs(turn) <= abs(person["head"])
