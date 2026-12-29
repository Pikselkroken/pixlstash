"""Bake the Anny body arrays the Studio's 3D figures read.

The Studio builds one body: Anny's full-body model at fixed age, muscle,
weight and proportions (``figures.PHENO``), with gender 0 or 1 and a height
it searches for. For a fixed gender the rest body is linear in the height
phenotype (checked below to 1e-12), so each gender is stored as the body at
height 0 and its change per unit of height. With the rig, the skinning
weights and the faces, that is everything ``studio_figures/body.py`` needs to
pose the body in numpy, without Anny, PyTorch or roma.

This script needs Anny, roma, trimesh, warp-lang and PyTorch, which the app
does not install. Install the pinned versions below into a folder of their
own, with PyTorch in the Python that runs the script, and point it there::

    python scripts/bake_anny_body.py --print-requirements > anny.txt
    pip install --target ~/anny-bake --no-deps --require-hashes -r anny.txt
    python scripts/bake_anny_body.py --anny-path ~/anny-bake

Anny's code is Apache-2.0 (NAVER Corp.); its body data comes from MakeHuman's
MPFB2 assets, CC0. The output is written to
``pixlstash/data/studio_figures/anny_body.npz``.
"""

from __future__ import annotations

import argparse
import json
import sys
import warnings
from pathlib import Path

import numpy as np

REPO = Path(__file__).resolve().parent.parent
OUTPUT = REPO / "pixlstash" / "data" / "studio_figures" / "anny_body.npz"
#: Must match ``figures.PHENO``; ``tests/test_studio_figures_body_model.py``
#: fails on a file baked for others.
PHENO = dict(age=0.5, muscle=0.5, weight=0.5, proportions=0.5)
GENDERS = (0.0, 1.0)
#: The versions the file in the repository was baked with, by wheel SHA-256.
REQUIREMENTS = """\
anny==0.6.2 --hash=sha256:bad70bdc2be0dfa9880d60129c3a1339678f08f493184f637dc2825c3e27b8d2
roma==1.8.0 --hash=sha256:5096d77f807da25537d570714bdb5d6cc93b247f95f332abe2836600b1ddf8e8
trimesh==5.2.5 --hash=sha256:4e0bc8cfa393a2367d3a08a442f9f41e2de36537cb9f258ce7d7cba2d523f503
warp-lang==1.20.1 \\
    --hash=sha256:92aa47ad5a797b7484747a058e613a2fb019a2a3748ea907f7c0b155d509833a \\
    --hash=sha256:6b04a0f2bdba5a6ec3dac2339a5ed3b54ee5339daf14713d9a56ca667c2b0d72 \\
    --hash=sha256:4bd7497f08bed7325592193a65bb5b8d07c522f3750adc3abbe8afa9326d82dd \\
    --hash=sha256:685b615e5b2c484042fe0f803c98dbe92bea2cac1f3d600af227009cdbc37a22 \\
    --hash=sha256:aa50a5756953a39a829b479728c72689b4a0b6a8859e9c29f216b8826a4d2075
"""


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--anny-path", help="where Anny is installed")
    parser.add_argument("--output", default=str(OUTPUT))
    parser.add_argument("--print-requirements", action="store_true")
    args = parser.parse_args()
    if args.print_requirements:
        print(REQUIREMENTS, end="")
        return
    if not args.anny_path:
        parser.error("--anny-path is required")
    sys.path.append(args.anny_path)
    warnings.simplefilter("ignore", DeprecationWarning)
    import anny  # noqa: E402 - installed outside the app, on purpose
    import torch  # noqa: E402

    model = anny.create_fullbody_model(skinning_method="lbs", local_changes="none")
    assert model.pose_parameterization == "local-bone"
    assert model.bone_orientation == "blender"
    assert model.root_identity_orientation
    assert model.reference_bone_orientations is None

    def rest(gender: float, height: float) -> dict[str, np.ndarray]:
        with torch.no_grad():
            out = model(
                phenotype_kwargs=dict(PHENO, gender=gender, height=height),
                return_bone_ends=True,
            )
        return {
            key: out[f"rest_{key}"][0].numpy()
            for key in ("vertices", "bone_heads", "bone_tails")
        }

    arrays: dict[str, np.ndarray] = {}
    for index, gender in enumerate(GENDERS):
        low, high = rest(gender, 0.0), rest(gender, 1.0)
        for height in (0.21, 0.64):
            mid = rest(gender, height)
            for key, value in mid.items():
                linear = low[key] + height * (high[key] - low[key])
                assert np.abs(value - linear).max() < 1e-12, (gender, height, key)
        for key in low:
            arrays[f"{key}_{index}"] = low[key].astype(np.float32)
            arrays[f"{key}_per_height_{index}"] = (high[key] - low[key]).astype(
                np.float32
            )

    parents = model.kinematic_chain_indices[3].numpy().astype(np.int16)
    parents[0] = -1
    arrays.update(
        bone_labels=np.array(model.bone_labels),
        bone_parents=parents,
        bone_rolls=model.bone_rolls_rotmat[0].numpy(),
        y_axis=model.y_axis.numpy(),
        degenerate_rotation=model.degenerate_rotation.numpy(),
        faces=model.faces.numpy().astype(np.int32),
        vertex_bone_indices=model.vertex_bone_indices.numpy().astype(np.int16),
        vertex_bone_weights=model.vertex_bone_weights.numpy().astype(np.float32),
        meta=np.array(
            json.dumps(
                dict(
                    anny_version="0.6.2",
                    phenotype=PHENO,
                    genders=GENDERS,
                )
            )
        ),
    )
    Path(args.output).parent.mkdir(parents=True, exist_ok=True)
    # The app reads this file with allow_pickle=False: no object arrays.
    assert all(a.dtype.kind in "fiU" for a in arrays.values())
    np.savez_compressed(args.output, **arrays)
    print(f"wrote {args.output}: {Path(args.output).stat().st_size / 1e6:.2f} MB")


if __name__ == "__main__":
    main()
