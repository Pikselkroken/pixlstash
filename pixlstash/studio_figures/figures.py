"""The automatic 3D figure builder of the Studio's Qwen 2.1 scene route (research ideas 117, 102, 89 and 94).

Each cast member becomes an Anny body of the default build (idea 242: fitting the build to the reference
pictures adds nothing on normal builds), posed in a relaxed stance turned towards the nearest other person,
or mid-stride when their own action says they walk (idea 243),
dressed in simple shells and stood on the floor at the planned spot. The spot is kept (the owner's decision,
ideas 226, 235 and 253): a spot with no floor under it is reported, not moved, and a figure that clips into
the furniture beside it is nudged sideways, at most NUDGE_M, never behind another person.

The depth guide is the room's depth with each body drawn in. Every body is at least NEAR_LEVELS grey levels
lighter than the room beside it, and furniture truly in front of a body stays in front where the room's depth
can be trusted (ideas 236, 237 and 261).

Everything is fixed code and measurement; no language model is used. Per-scene values (the camera, each
body's local changes) are passed in as arguments, never kept in module globals, so two builds never share
state. Only the loaded models are cached for the process.

The optional packages (anny, roma, rtmlib, insightface) are imported inside the functions that need them.
RTMW's keypoints still measure the hair and the coat; they no longer fit the build.
"""

from __future__ import annotations

import math
import re
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

import cv2
import numpy as np
import torch
from PIL import Image

from pixlstash.pixl_logging import get_logger
from pixlstash.studio_figures import swap
from pixlstash.utils.image_processing.orientation import exif_transposed
from pixlstash.utils.image_processing.pixel_depth import eight_bit
from pixlstash.utils.insightface_model_utils import (
    DEFAULT_MODEL_PACK,
    ensure_model_pack_available,
    insightface_root,
)
from pixlstash.utils.model_utils import from_pretrained_local_first, locked_ml_import

if TYPE_CHECKING:
    from pixlstash.studio_figures.room import Room

logger = get_logger(__name__)

RENDER_SIZE = (1920, 1088)  # the frame route's render size
CM = 0.01
DEFAULT_HEIGHT_M = {
    "m": 1.76,
    "f": 1.63,
}  # adult standing heights: the Studio has no height
GENDER_IF_NO_FACE = "m"
MAX_TURN_DEG = 35.0
HEAD_TURN_DEG = 10.0
# The walking pose (idea 243): the ankles' distance before and behind the body, how far the lead foot's toes
# and the back foot's heel tip up, and the turn from facing the camera towards the walking direction.
STRIDE_M, WALK_TOES_UP_DEG, WALK_HEEL_UP_DEG, WALK_TURN_DEG = 0.30, 12.0, 25.0, 60.0
WALK_SINK_M = 0.045  # the pelvis sinks so both legs reach the floor
SHELL_CM = {"upper": 2.5, "leg": 1.5}  # garment shells off the skin, by default
COLOUR_DEFAULT = {
    "skin": (200, 160, 135),
    "hair": (70, 55, 45),
    "upper": (120, 120, 125),
    "lower": (60, 60, 68),
    "shoes": (55, 42, 35),
}
MATERIALS = ("skin", "hair", "upper", "lower", "shoes")
EYE_CM = 6.3  # an adult's eye spacing: the ruler for the hair measures
FACE_M = 0.19  # hairline to chin: the ruler when the eyes are not both shown
SKULL_ABOVE_HAIRLINE_CM = 4.5
LONG_BELOW_CM = 8.0  # hair reaching this far below the face and neck: 'long'
AMOUNT_NONE = 0.15  # hair pixels per face pixel below which there is no hair shell
T_KEYPOINT = 4.0  # the keypoint score cut-off (research idea 61)
# Placing (ideas 226, 235, 253, q54 and q57): the furthest a clipping figure is nudged sideways, the step,
# and the half width of a body when telling whether one person stands behind another.
NUDGE_M, NUDGE_STEP_M, BODY_HALF_M = 0.5, 0.1, 0.25
# The depth guide (ideas 236, 237, 261 and q59): how much lighter a body is than the room beside it, how much
# nearer the room must be to count as in front of a body, and how much of a body hidden counts as all of it.
NEAR_LEVELS, IN_FRONT_M, HIDDEN_SHARE = 35.0, 0.25, 0.95

CLOTHES_MODEL = "sayeed99/segformer_b3_clothes"
HAIR_CLASSES = (2,)
FACE_CLASSES = (11,)
UPPER_CLASSES = (4, 7)
LOWER_CLASSES = (6, 5)
SHOE_CLASSES = (9, 10)
RTMW_URL = (
    "https://download.openmmlab.com/mmpose/v1/projects/rtmw/onnx_sdk/"
    "rtmw-dw-x-l_simcc-cocktail14_270e-384x288_20231122.zip"
)
COCO = [
    "nose", "l_eye", "r_eye", "l_ear", "r_ear", "l_sho", "r_sho", "l_elb", "r_elb", "l_wri", "r_wri",
    "l_hip", "r_hip", "l_knee", "r_knee", "l_ank", "r_ank",
]  # fmt: skip
TORSO = ("l_sho", "r_sho", "l_hip", "r_hip")

# Anny's pose and phenotype settings: idea 89's, with idea 94's normal weight (0.5, not 89's slim 0.4).
# The default build: no local changes (idea 242).
PHENO = dict(age=0.5, muscle=0.5, weight=0.5, proportions=0.5)
OPT_BONES = [
    "upperleg01.L", "upperleg01.R", "lowerleg01.L", "lowerleg01.R", "foot.L", "foot.R",
    "upperarm01.L", "upperarm01.R", "lowerarm01.L", "lowerarm01.R", "wrist.L", "wrist.R",
    "spine03", "neck02", "head",
]  # fmt: skip
STIFF_BONES = ("spine03", "neck02", "head")
SKIN_BARE = (
    "head", "jaw", "special", "oris", "tongue", "levator", "eye", "orbicularis", "temporalis", "oculi",
    "risorius", "wrist", "finger", "metacarpal",
)  # fmt: skip
SHOE = 1.5 * CM  # idea 94's shoes: 1.5 cm over the foot, 1.0 cm more under the sole
SOLE = 1.0 * CM
FLARE = (3.5 * CM, 6.5 * CM)  # idea 94's coat skirt: at the hips, at the hem

_MODELS: dict[str, object] = {}
_MODELS_LOCK = threading.Lock()


@dataclass
class CastMember:
    """One person to build: their reference pictures and the planned feet spot in frame pixels."""

    name: str
    reference_paths: list[Path]
    cx_px: float  # planned centre column, frame pixels
    feet_px: float  # planned feet row, frame pixels
    doing: str = ""  # their own action text, which picks the pose
    height_m: float | None = None  # None: the adult default by InsightFace gender
    # Their stored face boxes in each reference picture (``swap.own_face``).
    face_boxes: dict[Path, list[list[float]]] = field(default_factory=dict)


@dataclass
class Figure:
    """One placed body: world metres (X right, Y forward, Z up, floor at Z = 0) and its triangles."""

    name: str
    verts: np.ndarray  # (N, 3)
    tris: np.ndarray  # (M, 3) int
    meta: dict = field(
        default_factory=dict
    )  # JSON-able record of what was measured and decided


@dataclass
class Guide:
    """The depth guide at `size`, with each figure's box (fractions of the guide) and pixel mask."""

    image: Image.Image
    boxes: list[list[float]]
    masks: list[np.ndarray]


@dataclass(frozen=True)
class _Camera:
    """The room's camera, passed explicitly to every projection."""

    vp_x: float
    vp_y: float
    f_px: float
    eye_m: float


def _cached(key: str, factory):
    """Load a model once per process. A failed load raises to the caller and is not cached."""
    with _MODELS_LOCK:
        if key not in _MODELS:
            _MODELS[key] = factory()
        return _MODELS[key]


def _body_model():
    """Anny's full-body model with local changes, the one body model of the route."""

    def load():
        import anny  # optional extra, installed on demand

        return anny.create_fullbody_model(skinning_method="lbs", local_changes="all")

    return _cached("anny", load)


def _labels() -> list[str]:
    return _body_model().bone_labels


def _faces_tri() -> np.ndarray:
    f = _body_model().faces.numpy()
    return np.concatenate([f[:, [0, 1, 2]], f[:, [0, 2, 3]]])


def _forward(ph: dict, lc: dict, rv=None):
    """Anny forward pass with one body's local changes; rv (rotation vectors per bone) poses it."""
    m = _body_model()
    if rv is None:
        return m(phenotype_kwargs=ph, local_changes_kwargs=lc, return_bone_ends=True)
    import roma  # optional extra, installed on demand

    R = roma.rotvec_to_rotmat(rv)
    P = roma.Rigid(R, torch.zeros(len(R), 3, dtype=R.dtype))[None].to_homogeneous()
    return m(
        pose_parameters=P,
        phenotype_kwargs=ph,
        local_changes_kwargs=lc,
        return_bone_ends=True,
    )


def _phenotype(p: dict, lc: dict):
    """Anny's height phenotype, searched so the rest body is the person's height. Returns (phenotype, rest height)."""
    lo, hi = 0.0, 1.0
    h = 0.0
    for _ in range(18):
        mid = (lo + hi) / 2
        v = _forward(dict(PHENO, gender=p["gender"], height=mid), lc)["vertices"][0]
        h = float(v[:, 2].max() - v[:, 2].min())
        lo, hi = (mid, hi) if h < p["height_m"] else (lo, mid)
    return dict(PHENO, gender=p["gender"], height=(lo + hi) / 2), h


def _rotz(deg: float) -> np.ndarray:
    t = np.deg2rad(deg)
    return np.array([[np.cos(t), -np.sin(t), 0], [np.sin(t), np.cos(t), 0], [0, 0, 1]])


def _rotx(deg: float) -> np.ndarray:
    t = np.deg2rad(deg)
    return np.array([[1, 0, 0], [0, np.cos(t), -np.sin(t)], [0, np.sin(t), np.cos(t)]])


def _walk_turn(doing: str) -> float | None:
    """The walking body's turn (deg, + = towards image right), or None when no word of the action text starts
    with "walk". "right to left" turns it left, anything else right. A hyphenated word is one word, so
    "sleep-walking" does not walk."""
    if not re.search(r"(?<![\w-])walk", doing, re.IGNORECASE):
        return None
    leftwards = re.search(r"\bright[\s-]+to[\s-]+left\b", doing, re.IGNORECASE)
    return -WALK_TURN_DEG if leftwards else WALK_TURN_DEG


def _nose_target(p: dict, rest_v: np.ndarray, hd: dict) -> dict:
    """The nose vertex, turned about the neck by the head's own turn."""
    hv = rest_v[:, 2] > hd["head"][2] - 0.05
    nose = int(np.nonzero(hv)[0][rest_v[hv, 1].argmin()])
    piv = hd["neck02"]
    return {nose: (piv + _rotz(p["head"]) @ (rest_v[nose] - piv), 2.0)}


def _walk_targets(p: dict, rest_v: np.ndarray, heads: np.ndarray):
    """Joint and vertex targets of the walking pose (idea 243), in the body's own frame (-y is the front): the
    lead foot a stride forward on its heel, the other a stride behind on its toes, each arm swinging opposite
    its own leg."""
    lab = _labels()
    hd = {b: heads[lab.index(b)] for b in lab}
    floor = rest_v[:, 2].min() + WALK_SINK_M
    tb = {}
    for side, s in (("L", 1.0), ("R", -1.0)):
        ank, sh = hd[f"foot.{side}"], hd[f"upperarm01.{side}"]
        if side == p["lead"]:
            step, R = -STRIDE_M, _rotx(-WALK_TOES_UP_DEG)
            upper, fore = [s * 0.10, 0.32, -1.0], [s * 0.06, 0.22, -1.0]
        else:
            step, R = STRIDE_M, _rotx(WALK_HEEL_UP_DEG)
            upper, fore = [s * 0.10, -0.36, -1.0], [s * 0.03, -0.80, -1.0]
        # the ankle as high as puts the tipped foot's lowest point on the floor
        foot = rest_v[(rest_v[:, 2] < ank[2]) & (rest_v[:, 0] * s > 0)]
        low = ((foot - ank) @ R.T)[:, 2].min()
        new_ank = np.array([s * 0.09, ank[1] + step, floor - low])
        for b in (f"foot.{side}", f"toe1-1.{side}", f"toe5-1.{side}"):
            tb[b] = (new_ank + R @ (hd[b] - ank), 4.0)
        # the knee: half way from the hip to the ankle, as far forward as the leg's length asks
        hip, knee = hd[f"upperleg01.{side}"], hd[f"lowerleg01.{side}"]
        leg = np.linalg.norm(knee - hip) + np.linalg.norm(ank - knee)
        bend = math.sqrt(max(0.0, leg**2 - np.linalg.norm(new_ank - hip) ** 2)) / 2
        out = _unit(np.cross([-1.0, 0, 0], new_ank - hip))  # square to the leg, forward
        tb[f"lowerleg01.{side}"] = ((hip + new_ank) / 2 + bend * out, 0.5)
        l_up = np.linalg.norm(hd[f"lowerarm01.{side}"] - sh)
        l_fo = np.linalg.norm(hd[f"wrist.{side}"] - hd[f"lowerarm01.{side}"])
        elb = sh + l_up * _unit(upper)
        tb[f"lowerarm01.{side}"] = (elb, 1.0)
        tb[f"wrist.{side}"] = (elb + l_fo * _unit(fore), 2.0)
    return tb, _nose_target(p, rest_v, hd)


def _targets(p: dict, rest_v: np.ndarray, heads: np.ndarray):
    """Joint and vertex targets in the body's own frame: a relaxed stance (weight on one leg, the other foot a
    step forward, both soles flat), hands in the pockets, the head turned a little towards the other person,
    and the arms hanging loosely with the elbows a little bent (idea 109's 'hang')."""
    lab = _labels()
    hd = {b: heads[lab.index(b)].copy() for b in lab}
    stand = p["stand"]
    sgn = {"L": 1.0, "R": -1.0}  # the body's own left is +x
    sink = 0.015  # the pelvis sinks a little so the bent knee can reach the floor
    tb = {}
    for side in ("L", "R"):
        s = sgn[side]
        pts = [f"foot.{side}", f"toe1-1.{side}", f"toe5-1.{side}"]
        ank = hd[f"foot.{side}"]
        if side == stand:  # under the body, toes turned out 6 deg
            new_ank = np.array([s * 0.07, ank[1], ank[2] + sink])
            R = _rotz(s * 6.0)
        else:  # a short step forward and out, toes turned out 15 deg, the knee a little bent
            new_ank = np.array([s * 0.13, ank[1] - 0.10, ank[2] + sink])
            R = _rotz(s * 15.0)
            tb[f"lowerleg01.{side}"] = (
                np.array(
                    [
                        s * 0.12,
                        hd[f"lowerleg01.{side}"][1] - 0.09,
                        hd[f"lowerleg01.{side}"][2] + sink,
                    ]
                ),
                0.5,
            )
        for b in pts:
            tb[b] = (new_ank + R @ (hd[b] - ank), 4.0)
        # the hand in the pocket: the wrist at the front of the hip, just inside the surface, within reach
        sh = hd[f"upperarm01.{side}"]
        l_up = np.linalg.norm(hd[f"lowerarm01.{side}"] - sh)
        l_fo = np.linalg.norm(hd[f"wrist.{side}"] - hd[f"lowerarm01.{side}"])
        zp = hd[f"upperleg01.{side}"][2] - 0.04 - p["pocket_drop"]
        sel = (np.abs(rest_v[:, 2] - zp) < 0.02) & (
            np.abs(rest_v[:, 0] - s * 0.13) < 0.02
        )
        if not sel.any():
            # No hip surface there (a slim fit): leave the pocket out. The
            # 'hang' arms below set these two targets anyway.
            continue
        wr = np.array([s * 0.15, rest_v[sel, 1].min() + 0.03, zp])
        reach = 0.93 * (l_up + l_fo)
        if np.linalg.norm(wr - sh) > reach:
            wr = sh + (wr - sh) / np.linalg.norm(wr - sh) * reach
        tb[f"wrist.{side}"] = (wr, 2.0)
        d = np.array([s * 0.3, 0.25, -1.0])
        tb[f"lowerarm01.{side}"] = (sh + l_up * d / np.linalg.norm(d), 0.5)
    # the head turns a little further towards the other person: the nose rotates about the neck
    tv = _nose_target(p, rest_v, hd)
    # 'hang': both arms hanging loosely, elbows a little bent (idea 109)
    hd_rest = {b: heads[lab.index(b)] for b in lab}
    for side, s in (("L", 1.0), ("R", -1.0)):
        sh = hd_rest[f"upperarm01.{side}"]
        l_up = np.linalg.norm(hd_rest[f"lowerarm01.{side}"] - sh)
        l_fo = np.linalg.norm(hd_rest[f"wrist.{side}"] - hd_rest[f"lowerarm01.{side}"])
        elb = sh + l_up * _unit([s * 0.16, 0.03, -1.0])
        wr = elb + l_fo * _unit([s * 0.10, -0.22, -1.0])
        tb[f"lowerarm01.{side}"] = (elb, 1.0)
        tb[f"wrist.{side}"] = (wr, 2.0)
    return tb, tv


def _unit(v) -> np.ndarray:
    v = np.asarray(v, float)
    return v / np.linalg.norm(v)


def _pose(p: dict, ph: dict, lc: dict):
    """Fit the local rotations of OPT_BONES to the targets (Adam on linear-blend skinning). Returns the posed
    vertices and bone heads with the floor at Z = 0, and the residual of each target bone in metres."""
    lab = _labels()
    rest = _forward(ph, lc)
    rest_v = rest["vertices"][0].detach().numpy()
    heads = rest["bone_heads"][0].detach().numpy()
    pose_targets = _walk_targets if p["pose"] == "walking" else _targets
    tb, tv = pose_targets(p, rest_v, heads)
    idx = torch.tensor([lab.index(b) for b in OPT_BONES])
    x = torch.zeros(len(OPT_BONES), 3, dtype=torch.float64, requires_grad=True)
    bt = torch.tensor(np.stack([t for t, _ in tb.values()]))
    bw = torch.tensor([w for _, w in tb.values()], dtype=torch.float64)
    bi = torch.tensor([lab.index(b) for b in tb])
    vi = torch.tensor(list(tv))
    vt = torch.tensor(np.stack([t for t, _ in tv.values()]))
    vw = torch.tensor([w for _, w in tv.values()], dtype=torch.float64)
    reg = torch.tensor(
        [3e-2 if b in STIFF_BONES else 1e-4 for b in OPT_BONES], dtype=torch.float64
    )
    opt = torch.optim.Adam([x], lr=0.02)
    for _ in range(600):
        rv = torch.zeros(len(lab), 3, dtype=torch.float64).index_put((idx,), x)
        o = _forward(ph, lc, rv)
        e_b = ((o["bone_heads"][0][bi] - bt) ** 2).sum(1)
        e_v = ((o["vertices"][0][vi] - vt) ** 2).sum(1)
        loss = (bw * e_b).sum() + (vw * e_v).sum() + (reg[:, None] * x**2).sum()
        opt.zero_grad()
        loss.backward()
        opt.step()
    rv = torch.zeros(len(lab), 3, dtype=torch.float64).index_put((idx,), x.detach())
    o = _forward(ph, lc, rv)
    resid = {
        b: round(
            float(
                np.linalg.norm(o["bone_heads"][0][lab.index(b)].detach().numpy() - t)
            ),
            4,
        )
        for b, (t, _) in tb.items()
    }
    v = o["vertices"][0].detach().numpy().copy()
    hb = o["bone_heads"][0].detach().numpy().copy()
    z0 = v[:, 2].min()
    v[:, 2] -= z0
    hb[:, 2] -= z0
    return v, hb, resid


def _project(pw: np.ndarray, cam: _Camera):
    """World (X right, Y forward, Z up, camera at (0, 0, eye_m)) -> frame pixel coords and the distance Y."""
    X, Y, Z = pw[:, 0], pw[:, 1], pw[:, 2]
    return np.stack(
        [cam.vp_x + cam.f_px * X / Y, cam.vp_y - cam.f_px * (Z - cam.eye_m) / Y], 1
    ), Y


def _rasterise(
    meshes: list, cam: _Camera, w: int, h: int, sx: float = 1.0, sy: float = 1.0
):
    """Z-buffer over one (verts, tris) mesh per figure: per pixel the nearest distance and the figure index
    (-1 = no figure)."""
    zb = np.full((h, w), np.inf)
    who = np.full((h, w), -1, np.int16)
    for k, (pw, tri) in enumerate(meshes):
        uv, d = _project(pw, cam)
        uv = uv * [sx, sy] - 0.5
        for a, b, c in tri:
            pa, pb, pc = uv[a], uv[b], uv[c]
            x0 = max(int(np.floor(min(pa[0], pb[0], pc[0]))), 0)
            x1 = min(int(np.ceil(max(pa[0], pb[0], pc[0]))), w - 1)
            y0 = max(int(np.floor(min(pa[1], pb[1], pc[1]))), 0)
            y1 = min(int(np.ceil(max(pa[1], pb[1], pc[1]))), h - 1)
            if x1 < x0 or y1 < y0:
                continue
            xs, ys = np.meshgrid(np.arange(x0, x1 + 1), np.arange(y0, y1 + 1))
            den = (pb[1] - pc[1]) * (pa[0] - pc[0]) + (pc[0] - pb[0]) * (pa[1] - pc[1])
            if abs(den) < 1e-12:
                continue
            l1 = ((pb[1] - pc[1]) * (xs - pc[0]) + (pc[0] - pb[0]) * (ys - pc[1])) / den
            l2 = ((pc[1] - pa[1]) * (xs - pc[0]) + (pa[0] - pc[0]) * (ys - pc[1])) / den
            l3 = 1 - l1 - l2
            inside = (l1 >= 0) & (l2 >= 0) & (l3 >= 0)
            if not inside.any():
                continue
            z = 1.0 / (
                l1 / d[a] + l2 / d[b] + l3 / d[c]
            )  # perspective-correct distance
            yy, xx, zz = ys[inside], xs[inside], z[inside]
            closer = zz < zb[yy, xx]
            zb[yy[closer], xx[closer]] = zz[closer]
            who[yy[closer], xx[closer]] = k
    return zb, who


def _region(label: str) -> str:
    """Garment region of a skinning bone: bare, neck, torso, arm, leg or foot."""
    if label.startswith("neck"):
        return "neck"
    if label.startswith(SKIN_BARE):
        return "bare"
    if label.startswith(("foot", "toe")):
        return "foot"
    if label.startswith(("upperleg", "lowerleg")):
        return "leg"
    if label.startswith(("upperarm", "lowerarm")):
        return "arm"
    return "torso"


def _dominant_regions(nv: int) -> np.ndarray:
    m = _body_model()
    bi = m.vertex_bone_indices.numpy()[:nv]
    bw = m.vertex_bone_weights.numpy()[:nv]
    dom = bi[np.arange(nv), bw.argmax(1)]
    return np.array([_region(m.bone_labels[b]) for b in dom])


def _vertex_normals(v: np.ndarray, tri: np.ndarray) -> np.ndarray:
    n = np.zeros_like(v)
    fn = np.cross(v[tri[:, 1]] - v[tri[:, 0]], v[tri[:, 2]] - v[tri[:, 0]])
    for k in range(3):
        np.add.at(n, tri[:, k], fn)
    n /= np.linalg.norm(n, axis=1, keepdims=True) + 1e-12
    if np.mean(np.sum(n * (v - v.mean(0)), 1)) < 0:  # outward
        n = -n
    return n


def _skirt(v: np.ndarray, hb: np.ndarray, reg: np.ndarray, hands: bool = True):
    """A coat below the hips: a lofted tube from the hip joints down to the knee joints, each slice the convex
    hull of the hip slice and the legs at that height, grown by FLARE. A swinging hand (*hands* False) is
    left out of the hull. Returns (verts, tris, extra)."""
    lab = _labels()
    hip = (hb[lab.index("upperleg01.L"), 2] + hb[lab.index("upperleg01.R"), 2]) / 2
    knee = (hb[lab.index("lowerleg01.L"), 2] + hb[lab.index("lowerleg01.R"), 2]) / 2
    parts = ("torso", "leg", "bare") if hands else ("torso", "leg")
    keep = np.isin(reg, parts) & (v[:, 2] < hip + 0.1)
    na, ns = 96, 24
    th = np.linspace(0, 2 * np.pi, na, endpoint=False)
    dirs = np.stack([np.cos(th), np.sin(th)], 1)
    rings = []
    top = v[keep & (np.abs(v[:, 2] - hip) < 0.012), :2]
    for i, zz in enumerate(np.linspace(hip, knee, ns)):
        sl = np.concatenate([top, v[keep & (np.abs(v[:, 2] - zz) < 0.012), :2]])
        d = FLARE[0] + (FLARE[1] - FLARE[0]) * i / (ns - 1)
        sup = sl[
            np.argmax(sl @ dirs.T, 0)
        ]  # the hull point furthest along each direction
        ring = sup + d * dirs  # the convex hull grown by d (Minkowski sum with a disk)
        rings.append(np.c_[ring, np.full(na, zz)])
    sv = np.concatenate(rings)
    tris = []
    for i in range(ns - 1):
        for j in range(na):
            a, b = i * na + j, i * na + (j + 1) % na
            c, e = a + na, b + na
            tris += [(a, b, c), (b, e, c)]
    return (
        sv,
        np.array(tris),
        dict(hip_z=round(float(hip), 3), hem_z=round(float(knee), 3)),
    )


def _head_frame(v: np.ndarray, hb: np.ndarray, reg: np.ndarray):
    lab = _labels()
    eye = (hb[lab.index("eye.L")] + hb[lab.index("eye.R")]) / 2
    head = reg == "bare"
    head &= v[:, 2] > hb[lab.index("neck02"), 2]  # the head, not the hands
    c = v[head].mean(0)
    return eye, head, c


def _hair_long(v: np.ndarray, hb: np.ndarray, reg: np.ndarray):
    """Long hair: a scalp shell 2.5 cm off the head, and a hanging mass from the temples to 8 cm below the
    shoulder line, round the back and sides (open over the front 120 degrees, where the face is)."""
    lab = _labels()
    eye, head, _ = _head_frame(v, hb, reg)
    front = (
        v[:, 1] < eye[1] + 0.035
    )  # forward of a plane just behind the eyes (-y is the front)
    face = head & front & (v[:, 2] < eye[2] + 0.045)
    ear_z = eye[2] - 0.035
    off = np.zeros(len(v))
    off[head & ~face & (v[:, 2] > ear_z)] = 2.5 * CM
    sh_z = (hb[lab.index("upperarm01.L"), 2] + hb[lab.index("upperarm01.R"), 2]) / 2
    z_top, z_bot = eye[2] + 0.02, sh_z - 0.08
    sl = v[head & (np.abs(v[:, 2] - ear_z) < 0.01)]
    ctr = sl[:, :2].mean(0)
    fw = eye[:2] - ctr
    phi = np.arctan2(fw[0], -fw[1])  # the face's direction, 0 = the body's front (-y)
    na, ns = 72, 20
    rel = np.linspace(np.deg2rad(60), np.deg2rad(300), na)
    th = phi + rel
    dirs = np.stack([np.sin(th), -np.cos(th)], 1)
    rad = np.max(
        (sl[:, :2] - ctr) @ dirs.T, 0
    )  # the head's outline at ear level, along each direction
    edge = np.clip(
        np.minimum(rel - rel[0], rel[-1] - rel) / np.deg2rad(40), 0, 1
    )  # 0 at the open edges
    rings = []
    for i, zz in enumerate(np.linspace(z_top, z_bot, ns)):
        d = (
            0.5 * CM + (2.5 * CM + 3.0 * CM * i / (ns - 1)) * edge
        )  # 3 cm at the top to 6 cm at the ends
        rings.append(np.c_[ctr + (rad + d)[:, None] * dirs, np.full(na, zz)])
    hv = np.concatenate(rings)
    tris = []
    for i in range(ns - 1):
        for j in range(na - 1):
            a, b = i * na + j, i * na + j + 1
            tris += [(a, b, a + na), (b, b + na, a + na)]
    return off, (hv, np.array(tris))


def _hair_shell(style: dict, v: np.ndarray, hb: np.ndarray, reg: np.ndarray):
    """(per-vertex scalp offset, extra hair mesh or None). 'long' is the hanging hair; 'short' and 'none' are a
    crop with the measured side and crown thickness (the side at the ears rising to the crown)."""
    if style["kind"] == "long":
        return _hair_long(v, hb, reg)
    eye, head, c = _head_frame(v, hb, reg)
    top = v[head, 2].max()
    front = v[:, 1] < eye[1] + 0.035
    face = head & front & (v[:, 2] < eye[2] + 0.045)
    ear_z = eye[2] - 0.035
    scalp = head & ~face & (v[:, 2] > ear_z + 0.035)
    hh = np.clip((v[:, 2] - (ear_z + 0.035)) / (top - ear_z - 0.035), 0, 1)
    off = np.zeros(len(v))
    off[scalp] = (
        style["side_cm"] + (style["crown_cm"] - style["side_cm"]) * hh[scalp]
    ) * CM
    back = head & ~front & (v[:, 2] > ear_z - 0.05) & (v[:, 1] > c[1])
    off[back & ~scalp] = style["side_cm"] * 0.7 * CM
    return off, None


def _dress(
    v: np.ndarray,
    hb: np.ndarray,
    reg: np.ndarray,
    n: np.ndarray,
    style: dict,
    coat_skirt: bool,
    walking: bool = False,
):
    """The garment shells off the skin, the shoes and soles, the hair, and the coat skirt if any.
    Returns (verts, tris, extra) in the body's own frame."""
    off = np.zeros(len(v))
    off[reg == "foot"] = SHOE
    off[(reg == "foot") & (n[:, 2] < -0.5)] += SOLE
    off[reg == "leg"] = SHELL_CM["leg"] * CM
    off[np.isin(reg, ("torso", "arm"))] = SHELL_CM["upper"] * CM
    hoff, mass = _hair_shell(style, v, hb, reg)
    off = np.maximum(off, hoff)
    cv_ = v + n * off[:, None]
    verts, tris, extra = cv_, _faces_tri(), {}
    if coat_skirt:
        sv, st, extra = _skirt(cv_, hb, reg, hands=not walking)
        verts = np.concatenate([cv_, sv])
        tris = np.concatenate([tris, st + len(cv_)])
    if mass is not None:
        hv, ht = mass
        tris = np.concatenate([tris, ht + len(verts)])
        verts = np.concatenate([verts, hv])
    return verts, tris, extra


def _largest(mask: np.ndarray) -> np.ndarray:
    n, lab, st, _ = cv2.connectedComponentsWithStats(mask.astype(np.uint8), 8)
    if n <= 1:
        return np.zeros_like(mask, bool)
    return lab == 1 + int(np.argmax(st[1:, cv2.CC_STAT_AREA]))


def _clothes_parser():
    def load():
        with locked_ml_import():
            from transformers import (
                AutoImageProcessor,
                SegformerForSemanticSegmentation,
            )  # heavy: only when read

        proc = from_pretrained_local_first(AutoImageProcessor, CLOTHES_MODEL)
        model = from_pretrained_local_first(
            SegformerForSemanticSegmentation, CLOTHES_MODEL
        ).eval()
        return proc, model

    return _cached("segformer:clothes", load)


def _parse_clothes(im: Image.Image) -> np.ndarray:
    """The human-parsing class of every pixel of a picture, at the picture's own size."""
    proc, model = _clothes_parser()
    with torch.no_grad():
        lg = model(**proc(images=im, return_tensors="pt")).logits
        lg = torch.nn.functional.interpolate(
            lg, size=im.size[::-1], mode="bilinear", align_corners=False
        )
    return lg.argmax(1)[0].numpy()


def _pose_model():
    def load():
        from rtmlib import (
            RTMPose,
        )  # optional extra, installed on demand; rtmlib downloads from its own URL

        return RTMPose(
            RTMW_URL, model_input_size=(288, 384), backend="onnxruntime", device="cpu"
        )

    return _cached("rtmw", load)


def _face_app():
    def load():
        from insightface.app import FaceAnalysis  # optional extra, installed on demand

        ensure_model_pack_available(DEFAULT_MODEL_PACK)
        app = FaceAnalysis(
            name=DEFAULT_MODEL_PACK,
            root=insightface_root(),
            providers=["CPUExecutionProvider"],
            allowed_modules=["detection", "genderage"],
        )
        app.prepare(ctx_id=-1)
        return app

    return _cached("insightface:genderage", load)


def _gender_votes(
    paths: list[Path], face_boxes: dict[Path, list[list[float]]]
) -> list[tuple[str, int]]:
    """InsightFace's gender and age on the person's face in each reference picture (a CNN classifier): the one at
    their stored boxes in *face_boxes*, else the biggest (``swap.own_face``)."""
    app = _face_app()
    votes = []
    for path in paths:
        img = cv2.imread(str(path))
        if img is None:
            logger.warning(
                "Could not read reference picture %s for the gender check; it is not counted",
                path,
            )
            continue
        f = swap.own_face(app.get(img), face_boxes.get(path))
        if f is not None:
            votes.append((f.sex.lower(), int(f.age)))
    return votes


def _skeleton(path: Path) -> dict:
    """RTMW's 17 COCO keypoints of the whole picture: name -> [x, y, score] in the picture's pixels, upright."""
    pose = _pose_model()
    with Image.open(path) as src:
        im = eight_bit(exif_transposed(src)).convert("RGB")
    kp, sc = pose(
        np.asarray(im)[:, :, ::-1].copy(), bboxes=[[0, 0, im.width, im.height]]
    )
    kp, sc = kp[0], sc[0]
    return {
        COCO[i]: [float(kp[i][0]), float(kp[i][1]), float(sc[i])] for i in range(17)
    }


def _stronger_coat(coat: dict | None, ext: float, cut: bool) -> bool:
    """Whether a picture's coat measure (*ext* below the hips, *cut* by the
    picture's edge) beats the one kept so far. A garment cut by the edge shows
    no hem, so its length is only a floor: an uncut measure wins over it, and
    between two of a kind the longer one wins (the research's rule)."""
    if coat is None:
        return True
    if coat["cut_by_edge"] != cut:
        return not cut
    return ext > coat["below_hips"]


def _read_reference(paths: dict[str, Path], skels: dict[str, dict]):
    """The colours (median RGB per material over all references) and the hair and coat measures from the parse."""
    px = {m: [] for m in MATERIALS}
    hair, coat = None, None
    for key, path in paths.items():
        with Image.open(path) as src:
            im = eight_bit(exif_transposed(src)).convert("RGB")
        orig_w = im.width
        if max(im.size) > 1600:
            im = im.resize(
                (
                    round(im.width * 1600 / max(im.size)),
                    round(im.height * 1600 / max(im.size)),
                ),
                Image.LANCZOS,
            )
        k = im.width / orig_w
        lab = _parse_clothes(im)
        a = np.asarray(im)
        face = _largest(np.isin(lab, FACE_CLASSES))
        for m, cls in (("skin", FACE_CLASSES), ("hair", HAIR_CLASSES), ("upper", UPPER_CLASSES),
                       ("lower", LOWER_CLASSES), ("shoes", SHOE_CLASSES)):  # fmt: skip
            sel = face if m == "skin" else np.isin(lab, cls)
            if sel.sum() > 400:
                px[m].append(a[sel][:: max(1, sel.sum() // 20000)])
        if face.sum() > 2000:
            ys, xs = np.nonzero(face)
            ft, fb, fl, fr = ys.min(), ys.max(), xs.min(), xs.max()
            fhp, fwp = fb - ft + 1, fr - fl + 1
            near = (
                cv2.dilate(
                    face.astype(np.uint8), np.ones((int(0.6 * fhp),) * 2, np.uint8)
                )
                > 0
            )
            hm = np.isin(lab, HAIR_CLASSES)
            n, cl = cv2.connectedComponents(hm.astype(np.uint8), connectivity=8)
            keep = np.isin(cl, [c for c in range(1, n) if (near & (cl == c)).any()])
            # the unit: the parse's face class runs over the ears and down the neck, so the RTMW eye spacing is
            # the ruler when both eyes are shown
            b = skels[key]
            eye_px = (np.hypot(b["l_eye"][0] - b["r_eye"][0], b["l_eye"][1] - b["r_eye"][1]) * k
                      if min(b["l_eye"][2], b["r_eye"][2]) >= T_KEYPOINT else None)  # fmt: skip
            cmpp = EYE_CM / eye_px if eye_px else FACE_M * 100 / fhp
            meas = dict(picture=key, face_px=int(face.sum()), hair_px=int(keep.sum()),
                        amount=float(keep.sum() / face.sum()), cm_per_px=float(cmpp),
                        unit="eye spacing" if eye_px else "face height (default)")  # fmt: skip
            if keep.any():
                hy, hx = np.nonzero(keep)
                meas.update(
                    top_cm=float((ft - hy.min()) * cmpp),
                    side_cm=float(
                        max(0, (max(fr, hx.max()) - min(fl, hx.min()) + 1 - fwp) / 2)
                        * cmpp
                    ),
                    below_cm=float((hy.max() - fb) * cmpp),
                )
            else:
                meas.update(top_cm=0.0, side_cm=0.0, below_cm=-99.0)
            if (
                hair is None or face.sum() > hair["face_px"]
            ):  # the biggest face measures the hair
                hair = meas
        b = skels[key]
        if all(
            b[q][2] >= T_KEYPOINT for q in TORSO
        ):  # the coat: the upper garment's lowest row against the hips
            sh = (np.array(b["l_sho"][:2]) + np.array(b["r_sho"][:2])) / 2 * k
            hp = (np.array(b["l_hip"][:2]) + np.array(b["r_hip"][:2])) / 2 * k
            up = _largest(np.isin(lab, UPPER_CLASSES))
            if up.any():
                ext = (np.nonzero(up)[0].max() - hp[1]) / (hp[1] - sh[1])
                cut = (
                    np.nonzero(up)[0].max() >= im.height - 3
                )  # the garment runs off the picture's bottom edge
                if _stronger_coat(coat, float(ext), bool(cut)):
                    coat = dict(
                        picture=key, below_hips=float(ext), cut_by_edge=bool(cut)
                    )
    col = {}
    for m in MATERIALS:
        v = px[m]
        if v:
            col[m] = (tuple(int(c) for c in np.median(np.concatenate(v), 0)), "rule")
        else:
            col[m] = (COLOUR_DEFAULT[m], "default")
    return col, hair, coat


def _hair_style(hair: dict | None) -> dict:
    """The hair shell, from a fixed set (none, short, long), sized by the parse."""
    if hair is None:
        return dict(kind="short", side_cm=1.0, crown_cm=2.0, status="default")
    if hair["amount"] < AMOUNT_NONE:
        return dict(kind="none", side_cm=0.3, crown_cm=0.3, status="rule")
    side = float(np.clip(hair["side_cm"], 0.3, 6.0))
    crown = float(np.clip(hair["top_cm"] - SKULL_ABOVE_HAIRLINE_CM, 0.5, 8.0))
    kind = "long" if hair["below_cm"] > LONG_BELOW_CM else "short"
    return dict(
        kind=kind, side_cm=round(side, 2), crown_cm=round(crown, 2), status="rule"
    )


def _floor_point(cam: _Camera, col: float, row: float) -> np.ndarray:
    """The floor point (X right, Y forward, m) seen at a frame pixel, for the level camera."""
    Y = cam.f_px * cam.eye_m / (row - cam.vp_y)
    return np.array([(col - cam.vp_x) * Y / cam.f_px, Y])


def _place(p: dict, v: np.ndarray, hb: np.ndarray, cam: _Camera):
    """Turn the body, then stand it on the spot where its lowest image row is the planned feet row and its
    ankles' mid-point is on the planned centre column. Returns (verts, spot)."""
    lab = _labels()
    R = _rotz(p["turn"])
    mid = (hb[lab.index("foot.L")] + hb[lab.index("foot.R")]) / 2
    vb = (v - [mid[0], mid[1], 0]) @ R.T
    lo, hi = 0.5, 60.0
    for _ in range(60):
        Y0 = (lo + hi) / 2
        X0 = (p["cx_px"] - cam.vp_x) * Y0 / cam.f_px
        uv, _ = _project(vb + [X0, Y0, 0], cam)
        lo, hi = (Y0, hi) if uv[:, 1].max() > p["feet_px"] else (lo, Y0)
    return vb, np.array([X0, Y0])


def _check_spot(vb: np.ndarray, spot: np.ndarray, ctx: dict, cam: _Camera) -> dict:
    """The test of one spot against the room's metric depth and floor labels.

    on_floor  the sole vertices land on floor pixels, and the room there is within 0.30 m of the sole's distance
    clips     a room surface within 0.25 m of a body vertex's distance, below the hips (furniture beside the body)
    front     reported only: room surfaces in front of the body, below the hips
    """
    Z, floor, w, h = ctx["Z"], ctx["floor"], ctx["w"], ctx["h"]
    P = vb + [spot[0], spot[1], 0]
    uv, d = _project(P, cam)
    u, r = np.round(uv[:, 0]).astype(int), np.round(uv[:, 1]).astype(int)
    inside = (u >= 0) & (u < w) & (r >= 0) & (r < h)
    sole = (P[:, 2] < 0.03) & inside
    low = (P[:, 2] < ctx["hip_z"]) & inside & ~sole
    out = {"in_frame": float(inside.mean())}
    if sole.sum() == 0:
        out.update(sole_floor=0.0, sole_depth=0.0, inside=0.0, front=0.0)
    else:
        out["sole_floor"] = float(floor[r[sole], u[sole]].mean())
        out["sole_depth"] = float((np.abs(Z[r[sole], u[sole]] - d[sole]) < 0.30).mean())
        zr = Z[r[low], u[low]]
        if zr.size:
            out["inside"] = float(
                ((np.abs(zr - d[low]) < 0.25) & ~floor[r[low], u[low]]).mean()
            )
            out["front"] = float((zr < d[low] - 0.25).mean())
        else:  # nothing of the body below the hips is in the frame
            out["inside"] = out["front"] = 0.0
    out["on_floor"] = bool(out["sole_floor"] >= 0.8 and out["sole_depth"] >= 0.8)
    out["clips"] = bool(out["inside"] >= 0.03)
    return out


def _behind(spot: np.ndarray, others: list[np.ndarray], cam: _Camera) -> bool:
    """Whether a body at *spot* stands behind one at any of *others*: further from the camera, or level with
    it to within BODY_HALF_M, and the two BODY_HALF_M-wide bodies overlap across the picture."""
    for q in others:
        if q[1] > spot[1] + BODY_HALF_M:
            continue
        apart = abs(spot[0] / spot[1] - q[0] / q[1])
        if apart < BODY_HALF_M * (1 / spot[1] + 1 / q[1]):
            return True
    return False


def _inside_someone(spot: np.ndarray, others: list[np.ndarray]) -> bool:
    """Whether a body at *spot* would pass through one at any of *others*: their spots are closer than two
    BODY_HALF_M on the floor."""
    return any(np.linalg.norm(spot - q) < 2 * BODY_HALF_M for q in others)


def _nudge(
    vb: np.ndarray, spot: np.ndarray, ctx: dict, cam: _Camera, others: list[np.ndarray]
):
    """The nearest sideways spot, at most NUDGE_M away, still on the floor and in the frame, where the body
    clips into nothing, stands behind nobody and hides nobody (q54, q57). Returns (spot, check) or (None, None)."""
    steps = round(NUDGE_M / NUDGE_STEP_M)
    for k in range(1, steps + 1):
        for sign in (1.0, -1.0):
            s = spot + [sign * k * NUDGE_STEP_M, 0.0]
            if _behind(s, others, cam):
                continue
            if any(_behind(q, [s], cam) for q in others):
                continue
            c = _check_spot(vb, s, ctx, cam)
            if c["on_floor"] and not c["clips"] and c["in_frame"] > 0.95:
                return s, c
    return None, None


def _turn_towards(spot: np.ndarray, other: np.ndarray) -> tuple[float, float]:
    """The turn (deg, + = towards image right) that faces a person at spot towards one at other, and that turn
    clamped to MAX_TURN_DEG. Zero faces the camera; the full turn is returned as well, for the log."""
    dX, dY = np.asarray(other, float) - np.asarray(spot, float)
    full = math.degrees(math.atan2(dX, -dY))
    return full, float(np.clip(full, -MAX_TURN_DEG, MAX_TURN_DEG))


def _step(
    steps: list[dict], name: str, item: str, status: str, detail: str, t0: float
) -> None:
    rec = dict(
        step=name,
        item=item,
        status=status,
        detail=detail,
        seconds=round(time.time() - t0, 2),
    )
    steps.append(rec)
    # Not the detail or the person's name: a detail can carry InsightFace's
    # estimated sex and ages, which stay in the step record and off the log.
    logger.info("Figure step %s: %s (%s s)", name, status, rec["seconds"])


def _camera(room: Room) -> _Camera:
    return _Camera(
        vp_x=float(room.vp_x),
        vp_y=float(room.vp_y),
        f_px=float(room.f_px),
        eye_m=float(room.eye_m),
    )


def _unique_refs(paths: list[Path]) -> dict[str, Path]:
    """Each reference picture once, keyed by its file name without the extension. Two pictures with the same
    name would share a key, so that is refused."""
    out: dict[str, Path] = {}
    seen: set[Path] = set()
    for p in paths:
        p = Path(p)
        if p in seen:
            continue
        seen.add(p)
        if p.stem in out:
            raise ValueError(
                f"two reference pictures are both named {p.stem!r}: {out[p.stem]} and {p}"
            )
        out[p.stem] = p
    return out


def build_figures(
    room: Room, cast: list[CastMember]
) -> tuple[list[Figure], list[dict]]:
    """Steps 2 to 6: gender and height, turn, skeletons, hair and colours, pose and dress, place and check.

    Returns the figures in cast order and the step log (one record per decision: step, item, status, detail,
    seconds). Status is 'rule' when the measurements decided it, 'default' when a stated default did, and
    'failed' when the step could not run (the planned spot is then kept). A figure's ``meta`` says whether its
    spot has no floor under it (``no_floor``) and how far it was nudged (``moved_m``).
    """
    cam = _camera(room)
    steps: list[dict] = []
    people: list[dict] = []
    # step 2: gender, height and the planned spot
    for m in cast:
        t0 = time.time()
        paths = _unique_refs(m.reference_paths)
        votes = _gender_votes(list(paths.values()), m.face_boxes)
        if votes:
            counts = Counter(v[0] for v in votes)
            sex, gs = (
                counts.most_common(1)[0][0],
                "rule",
            )  # ties: the first picture's sex
        else:
            sex, gs = GENDER_IF_NO_FACE, "default"
        if m.height_m is None:
            height, hs = DEFAULT_HEIGHT_M[sex], "default"
            hd = f"no height in the Studio: adult {sex} default {height} m"
        else:
            height, hs = float(m.height_m), "given"
            hd = f"height {height} m from the Studio"
        p = dict(name=m.name, gender=0.0 if sex == "m" else 1.0, sex=sex, height_m=height, pocket_drop=0.0,
                 cx_px=float(m.cx_px), feet_px=float(m.feet_px), paths=paths, ages=[v[1] for v in votes])  # fmt: skip
        _step(steps, "2 gender", m.name, gs, f"InsightFace votes {votes} -> {sex}", t0)
        _step(steps, "2 height", m.name, hs, hd, t0)
        p["spot0"] = _floor_point(cam, p["cx_px"], p["feet_px"])
        people.append(p)
    # step 4 (rule): the pose. Someone who walks strides in their walking direction; everyone else stands,
    # turned towards the nearest other person, from the planned spots.
    for m, p in zip(cast, people):
        t0 = time.time()
        others = [q for q in people if q is not p]
        p.update(pose="standing", arms="hang")
        walk = _walk_turn(m.doing)
        if walk is not None:
            # The lead leg is the one further from the camera, so the stride shows.
            p.update(pose="walking", arms="swing", turn=walk, head=0.0, stand=None)
            p["lead"] = "L" if walk > 0 else "R"
            det = f"their action names walking: turned {walk:.0f} deg; lead leg {p['lead']}; arms swing"
            st = "rule"
        elif others:
            q = min(others, key=lambda q: np.linalg.norm(q["spot0"] - p["spot0"]))
            full, p["turn"] = _turn_towards(p["spot0"], q["spot0"])
            p["stand"] = "R" if p["turn"] > 0 else "L"
            p["head"] = math.copysign(HEAD_TURN_DEG, p["turn"])
            det = f"towards {q['name']} (full {full:.0f} deg, clamped to {p['turn']:.0f}); standing leg {p['stand']}"
            st = "rule"
        else:
            p.update(turn=0.0, stand="L", head=0.0)
            det, st = "nobody else: facing the camera", "default"
        if walk is None:
            det += "; arms 'hang' (stated default)"
        _step(steps, "4 stance", p["name"], st, det, t0)
    # step 3: skeletons, which measure the hair and the coat. The build is the default (idea 242).
    # Kept on each person, not by name: two cast members may share a name.
    for p in people:
        t0 = time.time()
        p["skels"] = {key: _skeleton(path) for key, path in p["paths"].items()}
        shown = {
            k: [q for q in COCO if b[q][2] >= T_KEYPOINT] for k, b in p["skels"].items()
        }
        _step(steps, "3 skeleton", p["name"], "rule", f"keypoints shown {shown}", t0)
    # step 5 (measures): hair, coat and colours
    for p in people:
        t0 = time.time()
        col, hair, coat = _read_reference(p["paths"], p["skels"])
        p["colour"] = {m: c for m, (c, _) in col.items()}
        p["hair"] = _hair_style(hair)
        p["coat"] = bool(coat and coat["below_hips"] > 0.35 and not coat["cut_by_edge"])
        p["hair_measure"], p["coat_measure"] = hair, coat
        _step(
            steps,
            "5 hair",
            p["name"],
            p["hair"]["status"],
            f"parse {hair} -> {p['hair']}",
            t0,
        )
        _step(steps, "5 colours", p["name"], "rule" if all(s == "rule" for _, s in col.values()) else "default",
              ", ".join(f"{m} {c} ({s})" for m, (c, s) in col.items()), t0)  # fmt: skip
        if coat:
            coat_txt = (
                f"upper garment {coat} -> {'coat skirt' if p['coat'] else 'no skirt'}"
            )
        else:
            coat_txt = "no reference shows the hips: no skirt"
        _step(
            steps,
            "5 coat",
            p["name"],
            "rule" if coat else "default",
            coat_txt,
            t0,
        )
    # steps 4 to 6: pose, dress, place and check, one person at a time
    room_ctx = None
    if room.depth_m is not None:
        room_ctx = dict(
            Z=np.asarray(room.depth_m, np.float64),
            floor=np.asarray(room.floor, bool),
            w=int(room.width),
            h=int(room.height),
        )
    else:
        logger.warning(
            "No metric depth for the room (Depth Pro failed): the floor check cannot run"
        )
    figures: list[Figure] = []
    for i, p in enumerate(people):
        t0 = time.time()
        ph, rest_h = _phenotype(p, {})
        v, hb, resid = _pose(p, ph, {})
        s = p["height_m"] / rest_h
        v, hb = v * s, hb * s
        reg = _dominant_regions(len(v))
        lab = _labels()
        bi = _body_model().vertex_bone_indices.numpy()[: len(v)]
        bw = _body_model().vertex_bone_weights.numpy()[: len(v)]
        dom = np.array([lab[b] for b in bi[np.arange(len(v)), bw.argmax(1)]])
        soles = {
            sd: float(
                v[
                    (reg == "foot") & np.char.endswith(dom.astype(str), f".{sd}"), 2
                ].min()
            )
            for sd in "LR"
        }
        _step(steps, "4 pose", p["name"], "rule" if max(soles.values()) < 0.01 else "failed",
              f"IK residual max {max(resid.values()):.3f} m; lowest point of each foot above the floor {soles} m", t0)  # fmt: skip
        t0 = time.time()
        n = _vertex_normals(v, _faces_tri())
        verts, tris, extra = _dress(
            v, hb, reg, n, p["hair"], p["coat"], walking=p["pose"] == "walking"
        )
        z0 = verts[:, 2].min()
        verts, hb = verts - [0, 0, z0], hb - [0, 0, z0]
        _step(steps, "5 dress", p["name"], "rule",
              f"shells upper {SHELL_CM['upper']} cm, legs {SHELL_CM['leg']} cm (defaults), shoes 1.5 cm + 1.0 cm sole; "
              f"hair '{p['hair']['kind']}'; coat skirt {p['coat']}; dressed top {verts[:, 2].max():.3f} m", t0)  # fmt: skip
        t0 = time.time()
        vb, spot = _place(p, verts, hb, cam)
        p["spot"] = spot
        moved, no_floor = 0.0, False
        ctx_hip = float(
            (hb[lab.index("upperleg01.L"), 2] + hb[lab.index("upperleg01.R"), 2]) / 2
        )
        if room_ctx is None:
            st, det, c0, c = "failed", "no metric depth from Depth Pro: the floor check cannot run; kept the planned spot", None, None  # fmt: skip
        else:
            ctx = dict(room_ctx, hip_z=ctx_hip)
            c0 = c = _check_spot(vb, spot, ctx, cam)
            if not c0["on_floor"]:
                # The spot is kept (the owner's decision): on a stool, a shelf or a door, the user decides.
                no_floor = True
                st, det = "rule", "no floor under the planned spot: kept, and reported"
            elif not c0["clips"] and not _inside_someone(
                spot, [q["spot"] for q in people[:i]]
            ):
                st, det = "rule", "clear where planned"
            else:
                # Clips into the room, or into someone placed already (the later one moves). Earlier people
                # where they ended up, later ones where they are planned.
                others = [q.get("spot", q["spot0"]) for q in people if q is not p]
                s2, c2 = _nudge(vb, spot, ctx, cam, others)
                if s2 is None:
                    st, det, c = "failed", f"clips into the room or another person and no free spot within {NUDGE_M} m sideways: kept where planned", c0  # fmt: skip
                else:
                    moved = float(np.linalg.norm(s2 - spot))
                    st, det, spot, c = "rule", f"clipped into the room or another person; nudged {moved:.2f} m sideways", s2, c2  # fmt: skip
                    p["spot"] = spot
        if c0 is not None:
            det += f"; planned {c0}"
        _step(steps, "6 check", p["name"], st, det, t0)
        vw = vb + [spot[0], spot[1], 0]
        figures.append(Figure(name=p["name"], verts=vw, tris=tris, meta=dict(
            name=p["name"], sex=p["sex"], insightface_ages=p["ages"], body_height_m=p["height_m"],
            phenotype=ph, pose=p["pose"], turn_deg=p["turn"], stand=p["stand"], head_deg=p["head"], arms=p["arms"],
            hair=p["hair"], hair_measure=p["hair_measure"], coat=p["coat"], coat_measure=p["coat_measure"],
            colour=p["colour"], dressed_top_m=round(float(vw[:, 2].max()), 4), sole_m=round(float(-z0), 4),
            planned_spot_m=[round(float(x), 3) for x in p["spot0"]], placed_spot_m=[round(float(x), 3) for x in spot],
            moved_m=moved, no_floor=no_floor, planned_feet_px=p["feet_px"], planned_cx_px=p["cx_px"],
            check_planned=c0, check_final=c, ik_residual_m=resid, soles_m=soles, check_status=st, **extra,
        )))  # fmt: skip
    return figures, steps


def _room_depth_trusted(room: Room) -> bool:
    """Whether the room's depth can say what stands in front of a body: Depth Pro measured it and the floor's
    depth line was fitted (q59)."""
    return room.depth_m is not None and any(
        st.get("step") == "1c room depth" and st.get("status") == "rule"
        for st in room.steps
    )


def depth_guide(
    room: Room, figures: list[Figure], size: tuple[int, int] = RENDER_SIZE
) -> Guide:
    """Step 7: the room's depth with each figure drawn in at its distance on the floor line (ideas 236, 237, 261).

    The room's relative depth is resized to `size` first, and the figures are rasterised at `size` from the
    room's own camera. Outside the silhouettes nothing is changed (no padding). Inside one:

    - the figure is lifted, if it has to be, so its median is at least NEAR_LEVELS grey levels lighter than the
      brighter of the room under it and the room just left and right of it;
    - where the room's depth is trusted, room surfaces at least IN_FRONT_M nearer than the figure stay, at
      least NEAR_LEVELS lighter than it: furniture in front stays in front. When that would hide nearly all of
      the figure (HIDDEN_SHARE), the person wins (q59).
    """
    cam = _camera(room)
    w, h = size
    sx, sy = w / room.width, h / room.height
    zb, who = _rasterise([(f.verts, f.tris) for f in figures], cam, w, h, sx, sy)
    e = np.asarray(
        Image.fromarray(np.asarray(room.depth_rel, np.float32)).resize(
            (w, h), Image.BICUBIC
        )
    )
    Z = None
    if _room_depth_trusted(room):
        Z = np.asarray(
            Image.fromarray(np.asarray(room.depth_m, np.float32)).resize(
                (w, h), Image.BILINEAR
            )
        )
    free = who < 0
    g = e.copy()
    boxes, masks = [], []
    for k, f in enumerate(figures):
        m = who == k
        masks.append(m)
        ys, xs = np.nonzero(m)
        if xs.size == 0:
            logger.warning(
                "Figure %s covers no pixel of the %dx%d depth guide", f.name, w, h
            )
            boxes.append([0.0, 0.0, 0.0, 0.0])
            continue
        x0, x1, y0, y1 = xs.min(), xs.max() + 1, ys.min(), ys.max() + 1
        boxes.append([x0 / w, y0 / h, (x1 - x0) / w, (y1 - y0) / h])
        val = room.floor_a * cam.f_px * cam.eye_m / zb[m] + room.floor_b
        pad = max(1, (x1 - x0) // 4)
        around = [float(np.median(e[m]))]
        for a, b in ((max(0, x0 - pad), x0), (x1, min(w, x1 + pad))):
            strip = e[y0:y1, a:b][free[y0:y1, a:b]]
            if strip.size:
                around.append(float(np.median(strip)))
        lift = max(0.0, max(around) + NEAR_LEVELS - float(np.median(val)))
        layer = np.zeros((h, w), np.float32)
        layer[m] = val + lift
        g[m] = layer[m]
        if Z is None:
            continue
        front = m & (Z < zb - IN_FRONT_M)
        if front.sum() >= HIDDEN_SHARE * m.sum():
            logger.info(
                "Figure %s would be hidden by the room in the depth guide; the person is drawn over it",
                f.name,
            )
            continue
        g[front] = np.maximum(e[front], layer[front] + NEAR_LEVELS)
    image = Image.fromarray(np.clip(g, 0, 255).round().astype(np.uint8)).convert("RGB")
    return Guide(image=image, boxes=boxes, masks=masks)
