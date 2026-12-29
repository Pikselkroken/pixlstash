"""The Studio's body model: Anny's full body, posed in numpy.

The Studio builds one body: Anny's full-body model (NAVER, Apache-2.0, on
MakeHuman's CC0 MPFB2 assets) at fixed age, muscle, weight and proportions,
for gender 0 or 1 at any height. ``scripts/bake_anny_body.py`` stores that
body in ``data/studio_figures/anny_body.npz``: for each gender the rest body
at height 0 and its change per unit of height (it is linear in the height),
the rig, the skinning weights and the faces.

This module poses it as Anny does with ``pose_parameterization="local-bone"``,
``bone_orientation="blender"`` and the root's rest orientation the identity:
each bone's rest pose from its head, its tail and its roll, forward
kinematics over the chain with one rotation per bone, and linear blend
skinning. ``tests/test_studio_figures_body_model.py`` holds it to Anny's own
output.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

import numpy as np

DATA_PATH = (
    Path(__file__).resolve().parent.parent / "data" / "studio_figures" / "anny_body.npz"
)


def rotvec_to_rotmat(rotvecs: np.ndarray) -> np.ndarray:
    """Rotation vectors ``(..., 3)`` to matrices ``(..., 3, 3)`` (Rodrigues)."""
    rotvecs = np.asarray(rotvecs, dtype=np.float64)
    angle = np.linalg.norm(rotvecs, axis=-1)[..., None, None]
    x, y, z = np.moveaxis(rotvecs, -1, 0)
    zero = np.zeros_like(x)
    cross = np.stack(
        [
            np.stack([zero, -z, y], -1),
            np.stack([z, zero, -x], -1),
            np.stack([-y, x, zero], -1),
        ],
        -2,
    )
    small = angle < 1e-8
    safe = np.where(small, 1.0, angle)
    # sin(a)/a and (1-cos(a))/a^2, by their series where a is tiny.
    a = np.where(small, 1.0 - angle**2 / 6.0, np.sin(safe) / safe)
    b = np.where(small, 0.5 - angle**2 / 24.0, (1.0 - np.cos(safe)) / safe**2)
    return np.eye(3) + a * cross + b * (cross @ cross)


class Body:
    """Anny's body for the Studio, as baked by ``scripts/bake_anny_body.py``.

    Attributes:
        bone_labels: The bone names, in Anny's order.
        faces: ``(F, 4)`` quads of vertex indices.
        vertex_bone_indices: ``(V, 9)`` the bones each vertex follows.
        vertex_bone_weights: ``(V, 9)`` how much it follows each; rows sum to 1.
        phenotype: The phenotype the file was baked at, less gender and height.
    """

    def __init__(self, path: Path | str = DATA_PATH) -> None:
        with np.load(path, allow_pickle=False) as data:
            arrays = {name: data[name] for name in data.files}
        meta = json.loads(str(arrays.pop("meta", "{}")))
        _check(arrays, meta, path)
        self.phenotype = dict(meta["phenotype"])
        self._genders = tuple(float(g) for g in meta["genders"])
        self.bone_labels = [str(label) for label in arrays.pop("bone_labels")]
        self.faces = arrays.pop("faces").astype(np.int64)
        self.vertex_bone_indices = arrays.pop("vertex_bone_indices").astype(np.int64)
        self.vertex_bone_weights = arrays.pop("vertex_bone_weights").astype(np.float64)
        self._parents = arrays.pop("bone_parents").astype(np.int64)
        self._rolls = arrays.pop("bone_rolls").astype(np.float64)
        self._y_axis = arrays.pop("y_axis").astype(np.float64)
        self._degenerate = arrays.pop("degenerate_rotation").astype(np.float64)
        self._rest = {k: v.astype(np.float64) for k, v in arrays.items()}
        self._levels = _levels(self._parents)

    def rest(self, gender: float, height: float) -> dict[str, np.ndarray]:
        """The unposed body: ``vertices``, ``bone_heads``, ``bone_tails`` and
        ``bone_poses`` (``(B, 4, 4)``, each bone's rest frame)."""
        index = self._genders.index(float(gender))
        out = {
            key: self._rest[f"{key}_{index}"]
            + height * self._rest[f"{key}_per_height_{index}"]
            for key in ("vertices", "bone_heads", "bone_tails")
        }
        out["bone_poses"] = self._bone_poses(out["bone_heads"], out["bone_tails"])
        return out

    def pose(
        self,
        gender: float,
        height: float,
        rotvecs: np.ndarray | None = None,
        vertices: np.ndarray | slice = slice(None),
    ) -> dict[str, np.ndarray]:
        """The body posed by one local rotation per bone.

        Args:
            gender: 0 or 1, as baked.
            height: Anny's height phenotype, 0 to 1.
            rotvecs: ``(B, 3)`` rotation vectors, each bone's rotation from
                its rest orientation in its own frame; the root's is its
                world rotation. None is the rest pose with the root at the
                origin.
            vertices: Which vertices to skin, for a caller that needs few.

        Returns:
            ``vertices`` (the selected ones) and ``bone_heads``.
        """
        return self.pose_rest(self.rest(gender, height), rotvecs, vertices)

    def pose_rest(
        self,
        rest: dict[str, np.ndarray],
        rotvecs: np.ndarray | None = None,
        vertices: np.ndarray | slice = slice(None),
    ) -> dict[str, np.ndarray]:
        """:meth:`pose` from a :meth:`rest` already made, for a fit that poses
        one body many times."""
        if rotvecs is None:
            rotvecs = np.zeros((len(self.bone_labels), 3))
        transforms, heads = self._forward_kinematics(
            rest["bone_poses"], rotvec_to_rotmat(rotvecs)
        )
        return {
            "vertices": self._skin(rest["vertices"], transforms, vertices),
            "bone_heads": heads,
        }

    def _bone_poses(self, heads: np.ndarray, tails: np.ndarray) -> np.ndarray:
        """Anny's ``kinematics.get_bone_poses``: each bone's y axis turned onto
        head-to-tail by the smallest rotation, then its roll."""
        y = tails - heads
        y = y / np.linalg.norm(y, axis=-1, keepdims=True)
        cross = np.cross(y, self._y_axis)
        dot = (y * self._y_axis).sum(-1)
        norm = np.linalg.norm(cross, axis=-1)
        angle = np.arctan2(norm, dot)
        axis = cross / np.where(norm > 0, norm, 1.0)[:, None]
        rotation = rotvec_to_rotmat(-angle[:, None] * axis)
        valid = np.abs((axis**2).sum(-1) - 1.0) < 0.1
        rotation = np.where(valid[:, None, None], rotation, self._degenerate)
        rotation = rotation @ self._rolls
        poses = np.zeros((len(heads), 4, 4))
        poses[:, :3, :3] = rotation
        poses[:, :3, 3] = heads
        poses[:, 3, 3] = 1.0
        poses[0, :3, :3] = np.eye(3)  # the root's rest orientation
        return poses

    def _forward_kinematics(
        self, rest_poses: np.ndarray, rotations: np.ndarray
    ) -> tuple[np.ndarray, np.ndarray]:
        """``local-bone`` forward kinematics with no reference orientations.

        A bone c of parent p, rest pose [R_c | h_c] and rotation D_c, is posed
        as W_c = W_p [R_p^T R_c D_c | R_p^T (h_c - h_p)], and the root as
        W_0 = [D_0 | 0]. Returns the skinning transforms W_c P_c^-1 and the
        posed heads.
        """
        parents = self._parents
        R, h = rest_poses[:, :3, :3], rest_poses[:, :3, 3]
        parent_t = R[np.maximum(parents, 0)].transpose(0, 2, 1)
        local_rotation = parent_t @ R @ rotations
        local_offset = np.einsum("bij,bj->bi", parent_t, h - h[np.maximum(parents, 0)])
        W_rot = np.empty_like(R)
        W_pos = np.empty_like(h)
        W_rot[0], W_pos[0] = rotations[0], 0.0
        for level in self._levels[1:]:
            p = parents[level]
            W_rot[level] = W_rot[p] @ local_rotation[level]
            W_pos[level] = W_pos[p] + np.einsum(
                "bij,bj->bi", W_rot[p], local_offset[level]
            )
        T = np.zeros_like(rest_poses)
        T[:, :3, :3] = W_rot @ R.transpose(0, 2, 1)
        T[:, :3, 3] = W_pos - np.einsum("bij,bj->bi", T[:, :3, :3], h)
        T[:, 3, 3] = 1.0
        return T, W_pos

    def _skin(
        self, rest_vertices: np.ndarray, transforms: np.ndarray, which
    ) -> np.ndarray:
        """Linear blend skinning of the vertices *which*."""
        indices = self.vertex_bone_indices[which]
        weights = self.vertex_bone_weights[which]
        blend = np.einsum("vk,vkij->vij", weights, transforms[indices, :3, :])
        return (
            np.einsum("vij,vj->vi", blend[:, :, :3], rest_vertices[which])
            + blend[:, :, 3]
        )


def _check(arrays: dict[str, np.ndarray], meta: dict, path: Path | str) -> None:
    """Refuse a body file whose arrays do not fit together.

    The file ships inside the package, so this guards against a damaged
    install. Without it a loop in the bone parents would hang the first
    figure build, and a bad index would pick the wrong bone without a word.

    Raises:
        ValueError: Naming the file and what is wrong with it.
    """

    def refuse(reason: str) -> None:
        raise ValueError(f"Studio body file {path} is damaged: {reason}")

    genders = meta.get("genders")
    if not isinstance(meta.get("phenotype"), dict) or not genders:
        refuse("its meta entry lacks the phenotype or the genders")
    per_gender = ("vertices", "bone_heads", "bone_tails")
    needed = {
        "bone_labels",
        "bone_parents",
        "bone_rolls",
        "y_axis",
        "degenerate_rotation",
        "faces",
        "vertex_bone_indices",
        "vertex_bone_weights",
    }
    for index in range(len(genders)):
        for key in per_gender:
            needed |= {f"{key}_{index}", f"{key}_per_height_{index}"}
    if needed - set(arrays):
        refuse(f"it lacks {sorted(needed - set(arrays))}")
    for name, array in arrays.items():
        if array.dtype.kind not in "fiU":
            refuse(f"{name} has dtype {array.dtype}")
    bones = len(arrays["bone_labels"])
    count = len(arrays["vertices_0"])
    shapes = {
        "bone_labels": (bones,),
        "bone_parents": (bones,),
        "bone_rolls": (bones, 3, 3),
        "y_axis": (3,),
        "degenerate_rotation": (3, 3),
        "vertex_bone_indices": (count, arrays["vertex_bone_indices"].shape[-1]),
        "vertex_bone_weights": arrays["vertex_bone_indices"].shape,
    }
    for index in range(len(genders)):
        shapes |= {
            f"vertices_{index}": (count, 3),
            f"vertices_per_height_{index}": (count, 3),
            f"bone_heads_{index}": (bones, 3),
            f"bone_heads_per_height_{index}": (bones, 3),
            f"bone_tails_{index}": (bones, 3),
            f"bone_tails_per_height_{index}": (bones, 3),
        }
    for name, shape in shapes.items():
        if arrays[name].shape != shape:
            refuse(f"{name} has shape {arrays[name].shape}, not {shape}")
    if arrays["faces"].ndim != 2:
        refuse(f"faces has shape {arrays['faces'].shape}")
    # Each bone's parent comes before it, so the chain has no loop.
    parents = arrays["bone_parents"].astype(np.int64)
    if bones == 0 or parents[0] != -1:
        refuse("its first bone is not the root")
    if np.any((parents[1:] < 0) | (parents[1:] >= np.arange(1, bones))):
        refuse("a bone's parent does not come before it")
    for name, limit in (("vertex_bone_indices", bones), ("faces", count)):
        values = arrays[name]
        if values.size and (values.min() < 0 or values.max() >= limit):
            refuse(f"{name} holds an index outside 0 to {limit - 1}")
    for name, array in arrays.items():
        if array.dtype.kind == "f" and not np.all(np.isfinite(array)):
            refuse(f"{name} holds a value that is not finite")


def _levels(parents: np.ndarray) -> list[np.ndarray]:
    """The bones by depth below the root, so a level's parents are all posed."""
    depth = np.zeros(len(parents), dtype=np.int64)
    for bone in range(1, len(parents)):
        node, d = bone, 0
        while parents[node] >= 0:
            node, d = parents[node], d + 1
        depth[bone] = d
    return [np.flatnonzero(depth == d) for d in range(depth.max() + 1)]


_BODY: list[Body] = []
_BODY_LOCK = threading.Lock()


def body() -> Body:
    """The process's one :class:`Body`, read on first use."""
    with _BODY_LOCK:
        if not _BODY:
            _BODY.append(Body())
        return _BODY[0]
