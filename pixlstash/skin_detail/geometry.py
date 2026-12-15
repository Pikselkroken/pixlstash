"""The face map and the face fit: where a spot on the standard face map lands in a picture.

MediaPipe's canonical face model (``canonical_face_model.obj``, Apache-2.0, vendored as data) gives 468
vertices a 3D position and a fixed (u, v) on a flat 1024 px "standard face map", joined by 898 triangles.
MediaPipe itself is never run. A picture's face is fitted by posing the canonical face onto InsightFace's
3D 68 points (1k3d68) with a similarity and bending it onto those points and InsightFace-106's nose
outline (2d106) with a thin-plate spline bend. Wrapping a map-sized layer onto the picture is then a
triangle-by-triangle affine warp, far triangles first.

The mesh is also grown past its outline (``ExtFace``), so the freckle layer reaches the hairline and under
the chin.
"""

from __future__ import annotations

import copy
import functools
import hashlib
import json
import os
import threading
from collections import OrderedDict

import cv2
import numpy as np
from scipy.interpolate import RBFInterpolator

DATA_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "skin_detail"
)
MAP = 1024  # side of the standard face map, px

# InsightFace-106's nose points (bridge and nostril outline), bent onto alongside the 68.
NOSE106 = np.arange(72, 87)


def _load_obj(path):
    vs, uv_of_vt, tris, vt_of_v = [], [], [], {}
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            p = line.split()
            if not p:
                continue
            if p[0] == "v":
                vs.append([float(x) for x in p[1:4]])
            elif p[0] == "vt":
                uv_of_vt.append((float(p[1]), float(p[2])))
            elif p[0] == "f":
                tri = []
                for c in p[1:4]:
                    v, t = (int(x) - 1 for x in c.split("/")[:2])
                    vt_of_v[v] = t
                    tri.append(v)
                tris.append(tri)
    uv = np.array([uv_of_vt[vt_of_v[v]] for v in range(468)], np.float64)
    uv[:, 1] = 1 - uv[:, 1]  # obj v runs up; image rows run down
    return np.array(vs[:468], np.float64), uv, np.array(tris, np.int32)


V, UV, TRIS = _load_obj(
    os.path.join(DATA_DIR, "canonical_face_model.obj")
)  # V: cm, x right, y up, z out
UV_PX = UV * (MAP - 1)
TEMPLATE_W = float(np.linalg.norm(V[234] - V[454]))
FW = float(
    np.linalg.norm(UV_PX[234] - UV_PX[454])
)  # map px across the face (cheek to cheek)
MAP_H = float(np.linalg.norm(UV_PX[10] - UV_PX[152]))  # map px from forehead to chin

with open(os.path.join(DATA_DIR, "anchors.json"), encoding="utf-8") as _fh:
    _ANCHORS = json.load(_fh)
A68 = np.array(
    _ANCHORS["a68"], np.float64
)  # the 68 points' spots on the canonical face
N106 = np.array(
    _ANCHORS["n106"], np.float64
)  # the 106 nose points' spots on the canonical face


# ---- the fitted face -------------------------------------------------------------------------------------------


class Face:
    """One fitted face.

    Attributes:
        pts: (478, 2) picture px of the 468 mesh vertices (plus 10 unused iris rows).
        z: (478,) depth in picture px, smaller is nearer the camera.
        width: posed cheek-to-cheek width in px; a head turn does not shorten it.
        yaw: head turn in degrees.
        X: (468, 3) the rigidly posed (unbent) vertices in picture px.
        px_per_mm: picture px per mm of skin.
        box: (x0, y0, x1, y1) of the mesh in the picture.
    """

    def __init__(self, pts, z, width, yaw, X3, px_per_mm):
        self.pts = np.vstack([pts[:468], np.zeros((10, 2))])
        self.z = np.concatenate([z[:468], np.zeros(10)])
        self.width, self.yaw, self.X, self.x3, self.px_per_mm = (
            width,
            yaw,
            X3,
            X3,
            px_per_mm,
        )
        x0, y0 = pts[:468].min(0)
        x1, y1 = pts[:468].max(0)
        self.box = (float(x0), float(y0), float(x1), float(y1))


def umeyama(src, dst, w=None):
    """Similarity (s, R, t) minimising sum w |s R src + t - dst|^2, proper rotation only."""
    w = np.ones(len(src)) if w is None else np.asarray(w, float)
    w = w / w.sum()
    ms, md = w @ src, w @ dst
    a, b = src - ms, dst - md
    cov = (b * w[:, None]).T @ a
    u, d, vt = np.linalg.svd(cov)
    e = np.eye(3)
    e[2, 2] = np.sign(np.linalg.det(u @ vt))
    r = u @ e @ vt
    s = float(np.trace(np.diag(d) @ e) / (w * (a**2).sum(1)).sum())
    return s, r, md - s * r @ ms


def bend(pts, s, r, t, shape, anc, targets):
    """Thin-plate bend: move the posed mesh so the anchors land on the targets (picture px).

    A thin-plate spline does not overshoot between anchors. The Gaussian bend it replaced did, on a face whose
    expression is far from the canonical one (an open smile): a mole under the lip slid down to the chin."""
    res = targets - ((s * (r @ anc.T)).T + t)[:, :2]
    return pts + RBFInterpolator(anc, res, kernel="thin_plate_spline")(shape)


def fit_face(lm68, lm106, face_shape=None):
    """The canonical face (or a stored own face shape) posed onto InsightFace's 3D 68 points and bent onto
    them and onto the 106 detector's nose outline.

    Args:
        lm68: (68, 3) InsightFace 1k3d68 points, picture px.
        lm106: (106, 2) InsightFace 2d106 points, picture px.
        face_shape: optional dict with ``S`` (468, 3), ``a68`` (68, 3) and ``n106`` (15, 3), an own face
            shape in the canonical frame. None uses the average face.
    """
    lm68 = np.asarray(lm68, np.float64)
    lm106 = np.asarray(lm106, np.float64)
    if lm68.shape != (68, 3) or lm106.shape != (106, 2):
        raise ValueError(
            f"landmarks have shapes {lm68.shape} / {lm106.shape}, not (68, 3) / (106, 2)"
        )
    if not (np.isfinite(lm68).all() and np.isfinite(lm106[NOSE106]).all()):
        raise ValueError("landmarks are not finite")
    if face_shape is None:
        S, A2, NA = V, A68, N106
    else:
        if not isinstance(face_shape, dict) or not {"S", "a68", "n106"} <= set(
            face_shape
        ):
            raise ValueError("face_shape needs S, a68 and n106")
        S, A2, NA = (
            np.asarray(face_shape[k], np.float64) for k in ("S", "a68", "n106")
        )
        if S.shape != V.shape or A2.shape != A68.shape or NA.shape != N106.shape:
            raise ValueError(
                "face_shape arrays do not match the canonical face's shapes"
            )
    s, r, t = umeyama(A2, lm68)
    x = (s * (r @ S.T)).T + t
    anc = np.vstack([A2, NA])
    tg = np.vstack([lm68[:, :2], lm106[NOSE106]])
    pts = bend(x[:, :2], s, r, t, S, anc, tg)
    yaw = float(np.degrees(np.arcsin(np.clip(r[2, 0], -1, 1))))
    return Face(pts, x[:, 2], float(s * TEMPLATE_W), yaw, x, s / 10.0)


# ---- wrapping the map onto a picture ---------------------------------------------------------------------------


def _signed(p, tris):
    a, b, c = p[tris[:, 0]], p[tris[:, 1]], p[tris[:, 2]]
    return (b[:, 0] - a[:, 0]) * (c[:, 1] - a[:, 1]) - (b[:, 1] - a[:, 1]) * (
        c[:, 0] - a[:, 0]
    )


def front_facing(face):
    """Per triangle: True when it faces the camera (same winding in the picture as on the map)."""
    return np.sign(_signed(face.pts[:468], TRIS)) == np.sign(_signed(UV_PX, TRIS))


def _warp_tri(
    src, dst_img, dst_mask, s_tri, d_tri, value_mask=None, interp=cv2.INTER_LANCZOS4
):
    x, y, w, h = cv2.boundingRect(d_tri.astype(np.float32))
    H, W = dst_img.shape[:2]
    if w <= 0 or h <= 0 or x >= W or y >= H or x + w <= 0 or y + h <= 0:
        return
    m = cv2.getAffineTransform(
        s_tri.astype(np.float32), (d_tri - [x, y]).astype(np.float32)
    )
    patch = cv2.warpAffine(
        src, m, (w, h), flags=interp, borderMode=cv2.BORDER_REFLECT101
    )
    tri_mask = np.zeros((h, w), np.float32)
    cv2.fillConvexPoly(
        tri_mask, np.round((d_tri - [x, y]) * 16).astype(np.int32), 1.0, cv2.LINE_8, 4
    )
    if value_mask is not None:
        tri_mask *= cv2.warpAffine(value_mask, m, (w, h), flags=cv2.INTER_LINEAR)
    xa, ya, xb, yb = max(x, 0), max(y, 0), min(x + w, W), min(y + h, H)
    sl = (slice(ya - y, yb - y), slice(xa - x, xb - x))
    tm = tri_mask[sl]
    sel = tm > 0
    reg = dst_img[ya:yb, xa:xb]
    reg[sel] = patch[sl][sel]
    dst_mask[ya:yb, xa:xb][sel] = np.maximum(dst_mask[ya:yb, xa:xb][sel], tm[sel])


def wrap(tex, face, shape, tex_mask=None):
    """Standard face map (float32) -> a picture-sized layer, plus where it landed. Triangles are drawn far to
    near so the nearer side wins where a turned head overlaps itself; triangles facing away are skipped."""
    out = np.zeros(tuple(shape[:2]) + tex.shape[2:], np.float32)
    landed = np.zeros(shape[:2], np.float32)
    ok = front_facing(face)
    depth = face.z[:468][TRIS].mean(1)
    for i in np.argsort(-depth):
        if ok[i]:
            t = TRIS[i]
            _warp_tri(tex, out, landed, UV_PX[t], face.pts[t], value_mask=tex_mask)
    return out, landed


# wrap_fixed's results: the same fixed map wrapped onto the same face is reused, not warped again. Bounded by
# the bytes of the arrays held; the least recently used go first.
FIXED_WRAP_BYTES = 96 << 20
_fixed_wraps = OrderedDict()
_fixed_bytes = 0
_fixed_lock = threading.Lock()


def wrap_fixed(name, tex, face, shape):
    """wrap() of a map that never changes (named by ``name``), remembered per face and picture size. The arrays
    returned are read-only, as they are shared."""
    global _fixed_bytes
    h = hashlib.blake2b(digest_size=16)
    for a in (face.pts, face.z):
        h.update(np.ascontiguousarray(a, np.float64).data)
    key = (name, tuple(shape[:2]), h.hexdigest())
    with _fixed_lock:
        hit = _fixed_wraps.get(key)
        if hit is not None:
            _fixed_wraps.move_to_end(key)
    if hit is None:
        # Wrapped and kept within the mesh's box only: kept whole-picture sized, three maps on a large picture
        # outgrew the budget and pushed each other out on every draw. A whole-px shift draws the same pixels.
        H, W = shape[:2]
        x0, y0 = (int(max(np.floor(v) - 2, 0)) for v in face.pts[:468].min(0))
        x1 = int(min(np.ceil(face.pts[:468, 0].max()) + 3, W))
        y1 = int(min(np.ceil(face.pts[:468, 1].max()) + 3, H))
        x1, y1 = max(x1, x0 + 1), max(y1, y0 + 1)
        moved = copy.copy(face)
        moved.pts = face.pts - [x0, y0]
        win, wl = wrap(tex, moved, (y1 - y0, x1 - x0))
        win.setflags(write=False)
        wl.setflags(write=False)
        hit = (x0, y0, win, wl)
        size = win.nbytes + wl.nbytes
        with _fixed_lock:
            if key not in _fixed_wraps and size <= FIXED_WRAP_BYTES:
                _fixed_wraps[key] = hit
                _fixed_bytes += size
                while _fixed_bytes > FIXED_WRAP_BYTES:
                    _, (_, _, o, la) = _fixed_wraps.popitem(last=False)
                    _fixed_bytes -= o.nbytes + la.nbytes
    x0, y0, win, wl = hit
    out = np.zeros(tuple(shape[:2]) + win.shape[2:], np.float32)
    landed = np.zeros(shape[:2], np.float32)
    h, w = wl.shape
    out[y0 : y0 + h, x0 : x0 + w] = win
    landed[y0 : y0 + h, x0 : x0 + w] = wl
    out.setflags(write=False)
    landed.setflags(write=False)
    return out, landed


@functools.cache
def _uv_grid():
    """Every map px's own (u, v), the map project() wraps to see which spot lands where."""
    uu, vv = np.meshgrid(
        np.arange(MAP, dtype=np.float32), np.arange(MAP, dtype=np.float32)
    )
    grid = np.dstack([uu, vv])
    grid.setflags(write=False)
    return grid


def map_point(face, xy):
    """Picture px -> standard-map px, through the nearest front-facing triangle that contains it."""
    p = np.asarray(xy, np.float64)
    ok = front_facing(face)
    best = None
    for t, vis in zip(TRIS, ok):
        a, b, c = face.pts[t]
        m = np.array([b - a, c - a]).T
        if abs(np.linalg.det(m)) < 1e-9:
            continue
        l1, l2 = np.linalg.solve(m, p - a)
        l0 = 1 - l1 - l2
        if min(l0, l1, l2) >= -1e-6:
            depth = face.z[t].mean()
            if best is None or (vis and depth < best[0]):
                best = (depth, l0 * UV_PX[t[0]] + l1 * UV_PX[t[1]] + l2 * UV_PX[t[2]])
    return None if best is None else best[1]


@functools.cache
def tri_id():
    """Map px -> index of the mesh triangle under it (-1 off the mesh). First triangle wins on shared edges."""
    out = np.full((MAP, MAP), -1, np.int32)
    for k, t in enumerate(TRIS):
        m = np.zeros((MAP, MAP), np.uint8)
        cv2.fillConvexPoly(m, UV_PX[t].astype(np.int32), 1)
        out[(m > 0) & (out < 0)] = k
    out.setflags(write=False)
    return out


def tri_of(u, v):
    return tri_id()[
        int(np.clip(round(v), 0, MAP - 1)), int(np.clip(round(u), 0, MAP - 1))
    ]


def project(uvs, face, shape):
    """Per face-map point (u, v): picture centre (x, y), 2x2 local Jacobian (picture px per map px) and
    whether it is seen (front-facing, inside the picture and not hidden behind another part of the face)."""
    ok = front_facing(face)
    uvw, landed = wrap_fixed("uv", _uv_grid(), face, shape)
    scale = np.linalg.norm(UV_PX[234] - UV_PX[454]) / max(
        face.width, 1.0
    )  # map px per picture px
    H, W = shape[:2]
    ids = tri_id()
    out = []
    for u, v in np.asarray(uvs, np.float64).reshape(-1, 2):
        t = ids[int(np.clip(round(v), 0, MAP - 1)), int(np.clip(round(u), 0, MAP - 1))]
        if t < 0:
            out.append((np.nan, np.nan, None, False))
            continue
        a, b, c = UV_PX[TRIS[t]]
        M = np.array([b - a, c - a]).T
        l1, l2 = np.linalg.solve(M, np.array([u, v]) - a)
        q = face.pts[TRIS[t]]
        p = (1 - l1 - l2) * q[0] + l1 * q[1] + l2 * q[2]
        J = np.array([q[1] - q[0], q[2] - q[0]]).T @ np.linalg.inv(M)
        vis = bool(ok[t])
        xi, yi = int(round(p[0])), int(round(p[1]))
        if vis and 0 <= xi < W and 0 <= yi < H and landed[yi, xi] > 0.5:
            # hidden if the map spot rendered at this pixel is not this point's own (behind the nose, say)
            vis = np.hypot(uvw[yi, xi, 0] - u, uvw[yi, xi, 1] - v) < 2.5 * max(
                scale, 1.0
            )
        else:
            vis = False
        out.append((p[0], p[1], J, vis))
    return out


def face_region(face, shape):
    """The face mesh's hull in the picture (vertex positions truncated to whole px)."""
    m = np.zeros(shape[:2], np.uint8)
    cv2.fillConvexPoly(m, cv2.convexHull(face.pts[:468].astype(np.int32)), 1)
    return m > 0


def face_region_rounded(face, shape):
    """face_region with the vertex positions rounded, as the mole drawing measures the face's blur."""
    m = np.zeros(shape[:2], np.uint8)
    cv2.fillConvexPoly(m, cv2.convexHull(np.round(face.pts[:468]).astype(np.int32)), 1)
    return m > 0


# ---- the mesh grown to the hairline and under the chin ---------------------------------------------------------

OVAL = [10, 338, 297, 332, 284, 251, 389, 356, 454, 323, 361, 288, 397, 365, 379, 378, 400, 377, 152, 148, 176, 149,
        150, 136, 172, 58, 132, 93, 234, 127, 162, 21, 54, 103, 67, 109]  # fmt: skip
EXT_K = 4  # rings of new vertices
EXT_REACH = 0.30  # outer ring, in map forehead-chin heights outside the outline
EXT_FADE_START = 0.6  # share of the reach kept at full strength
PAD = 320  # the map is padded by this on each side to hold the rings
EXT_N = MAP + 2 * PAD


def _inner():
    nb = {v: set() for v in OVAL}
    ov = set(OVAL)
    for t in TRIS:
        for v in t:
            if v in ov:
                nb[v] |= {int(u) for u in t if u not in ov}
    return [sorted(nb[v]) for v in OVAL]


_INNER = _inner()


def _smooth(a):
    for _ in range(2):
        a = 0.25 * np.roll(a, 1, 0) + 0.5 * a + 0.25 * np.roll(a, -1, 0)
    return a


def _steps(p):
    """Outward step (b - c) per outline vertex for point array p (468, D), smoothed along the outline."""
    b = p[OVAL]
    c = np.array([p[list(ix)].mean(0) for ix in _INNER])
    return _smooth(b - c)


_T_OUT = EXT_REACH * MAP_H / np.linalg.norm(_steps(UV_PX), axis=1)


def _rings(p, step):
    b = p[OVAL]
    return [b + (k / EXT_K) * _T_OUT[:, None] * step for k in range(1, EXT_K + 1)]


def _ext_tris():
    n, nv = len(OVAL), 468
    idx = [np.array(OVAL)] + [nv + k * n + np.arange(n) for k in range(EXT_K)]
    out = []
    for k in range(EXT_K):
        a, b = idx[k], idx[k + 1]
        for i in range(n):
            j = (i + 1) % n
            out += [(a[i], a[j], b[i]), (a[j], b[j], b[i])]
    return np.vstack([TRIS, np.array(out, np.int32)])


EXT_TRIS = _ext_tris()
EXT_UV = np.vstack([UV_PX] + _rings(UV_PX, _steps(UV_PX))) + PAD


class ExtFace:
    """A fitted face with the rings added: pts (468 + K*36, 2), z."""

    def __init__(self, face):
        p3 = np.column_stack([face.pts[:468], face.z[:468]])
        r = np.vstack([p3] + _rings(p3, _steps(p3)))
        self.pts, self.z = r[:, :2], r[:, 2]
        self.base = face


def _wrap_ext_tris(tex, ef, shape):
    """wrap over the extended triangles, triangle by triangle (tex is the padded EXT_N x EXT_N map)."""
    out = np.zeros(tuple(shape[:2]) + tex.shape[2:], np.float32)
    landed = np.zeros(shape[:2], np.float32)
    ok = np.sign(_signed(ef.pts, EXT_TRIS)) == np.sign(_signed(EXT_UV, EXT_TRIS))
    depth = ef.z[EXT_TRIS].mean(1)
    for i in np.argsort(-depth):
        if ok[i]:
            t = EXT_TRIS[i]
            _warp_tri(tex, out, landed, EXT_UV[t], ef.pts[t])
    return out, landed


@functools.cache
def _ext_pixel_grid():
    """Every padded map px's own (x, y), the map ext_coords wraps."""
    yy, xx = np.mgrid[0:EXT_N, 0:EXT_N].astype(np.float32)
    grid = np.dstack([xx, yy])
    grid.setflags(write=False)
    return grid


# ext_coords' results, per grown face and picture size, bounded by bytes like wrap_fixed's.
EXT_COORD_BYTES = 96 << 20
_ext_coords = OrderedDict()
_ext_bytes = 0
_ext_lock = threading.Lock()


def ext_coords(ef, shape):
    """Within the grown mesh's box in the picture, per px: the padded map px it shows (x, y) and where the mesh
    landed. The extended triangles are wrapped once per face and picture size, then reused. Returns (x0, y0, xy,
    landed), read-only arrays, as they are shared; None when the box misses the picture."""
    global _ext_bytes
    H, W = shape[:2]
    x0, y0 = (int(max(np.floor(v) - 2, 0)) for v in ef.pts.min(0))
    x1 = int(min(np.ceil(ef.pts[:, 0].max()) + 3, W))
    y1 = int(min(np.ceil(ef.pts[:, 1].max()) + 3, H))
    if x1 <= x0 or y1 <= y0:
        return None
    h = hashlib.blake2b(digest_size=16)
    for a in (ef.pts, ef.z):
        h.update(np.ascontiguousarray(a, np.float64).data)
    key = (tuple(shape[:2]), h.hexdigest())
    with _ext_lock:
        hit = _ext_coords.get(key)
        if hit is not None:
            _ext_coords.move_to_end(key)
            return hit
    moved = copy.copy(ef)
    moved.pts = ef.pts - [x0, y0]
    xy, landed = _wrap_ext_tris(_ext_pixel_grid(), moved, (y1 - y0, x1 - x0))
    xy.setflags(write=False)
    landed.setflags(write=False)
    hit = (x0, y0, xy, landed)
    size = xy.nbytes + landed.nbytes
    with _ext_lock:
        if key not in _ext_coords and size <= EXT_COORD_BYTES:
            _ext_coords[key] = hit
            _ext_bytes += size
            while _ext_bytes > EXT_COORD_BYTES:
                _, (_, _, a, b) = _ext_coords.popitem(last=False)
                _ext_bytes -= a.nbytes + b.nbytes
    return hit


def wrap_ext(tex, ef, shape):
    """wrap over the extended triangles (tex is the padded EXT_N x EXT_N map): one remap through ext_coords, the
    same samples the triangle-by-triangle warp takes, without warping every triangle for every map."""
    out = np.zeros(tuple(shape[:2]) + tex.shape[2:], np.float32)
    landed = np.zeros(shape[:2], np.float32)
    hit = ext_coords(ef, shape)
    if hit is None:
        return out, landed
    x0, y0, xy, lw = hit
    win = cv2.remap(
        np.ascontiguousarray(tex, np.float32),
        xy[..., 0],
        xy[..., 1],
        cv2.INTER_LANCZOS4,
        borderMode=cv2.BORDER_REFLECT101,
    )
    if win.ndim < len(tex.shape):
        win = win[..., None]
    win[lw <= 0] = 0
    h, w = lw.shape
    out[y0 : y0 + h, x0 : x0 + w] = win
    landed[y0 : y0 + h, x0 : x0 + w] = lw
    return out, landed
