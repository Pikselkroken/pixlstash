"""Where a picture's hair is, from a small face parser, for the freckle layer's hairline fade.

The parser is BiSeNet trained on CelebAMask-HQ (19 classes; 17 is hair, 18 a hat), as facexlib ships it: about
53 MB, under a second a face on the CPU. Research idea 66 found the hairline with it on 252 of 276 library
faces; the app's own skin-colour test calls brown and red hair skin, so it cannot.

The network is facexlib's, written as an ONNX graph in ``pixlstash.inference.graphs.bisenet`` and run on the
CPU by ONNX Runtime. The weights are downloaded once into PixlStash's own model folder from facexlib's release,
checked against their SHA-256 and read by ``read_state_dict``, which runs no code from the file. They are in
torch's format from before 1.6, which ``torch.load(weights_only=True)`` no longer reads.

Imported only when a freckle layer fades to the hairline (``apply.parse_hair``).
"""

from __future__ import annotations

import hashlib
import os
import stat
import tempfile
import threading
import time

import cv2
import numpy as np
import requests

from pixlstash.inference.graphs.bisenet import build_bisenet
from pixlstash.inference.graphs.builder import session
from pixlstash.pixl_logging import get_logger
from pixlstash.services.builtin_models import builtin_model_dir
from pixlstash.utils.atomic_write import replace_file
from pixlstash.utils.torch_checkpoint import read_state_dict

from .colour import HairFinderError

logger = get_logger(__name__)

PARSER_FILENAME = "parsing_bisenet.pth"
PARSER_URL = (
    "https://github.com/xinntao/facexlib/releases/download/v0.2.0/parsing_bisenet.pth"
)
PARSER_SHA256 = "468e13ca13a9b43cc0881a9f99083a430e9c0a38abd935431d1c28ee94b26567"
PARSER_MAX_BYTES = 64 * 1024 * 1024  # the file is 53,289,463 bytes
PARSER_SIZE = 512  # the network's input side
CROP = 2.4  # the parsed square's side, x the face's forehead-to-chin height
MEAN, STD = (0.485, 0.456, 0.406), (0.229, 0.224, 0.225)


# ---- the weights -----------------------------------------------------------------------------------------------

_NET = []
_LOCK = threading.Lock()
# A parser that could not be had (offline, a failed download) is not asked for again until this many seconds have
# passed, so a preview of every face does not wait on the network again.
RETRY_AFTER_FAILURE_S = 300.0
_FAILED = {}  # "until": monotonic time, "reason": str


def model_path() -> str:
    return os.path.join(builtin_model_dir(), PARSER_FILENAME)


def _download(path: str) -> None:
    """Fetch the weights, check their SHA-256, and only then put them under the parser's name."""
    logger.info("Downloading the face parser from %s into %s", PARSER_URL, path)
    folder = os.path.dirname(path)
    os.makedirs(folder, exist_ok=True)
    with requests.get(PARSER_URL, timeout=60, stream=True) as response:
        response.raise_for_status()
        # One byte past the cap tells a larger body from one at it.
        body = response.raw.read(PARSER_MAX_BYTES + 1, decode_content=True)
    if len(body) > PARSER_MAX_BYTES:
        raise ValueError(f"{PARSER_URL} sent more than {PARSER_MAX_BYTES} bytes")
    got = hashlib.sha256(body).hexdigest()
    if got != PARSER_SHA256:
        raise ValueError(
            f"{PARSER_URL} sent SHA-256 {got}, not the pinned {PARSER_SHA256}"
        )
    # Written under a name of its own and renamed into place, so a cut-off write never leaves a short file under the
    # parser's name, and two servers downloading at once do not write the same file.
    fd, partial = tempfile.mkstemp(
        prefix=PARSER_FILENAME, suffix=".partial", dir=folder
    )
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(body)
        replace_file(partial, path)
    except OSError:
        if os.path.exists(partial):
            os.remove(partial)
        raise


def _net():
    """The parser's ONNX Runtime session, downloading the weights the first time.

    HairFinderError when it cannot be had."""
    if _NET:
        return _NET[0]
    if time.monotonic() < _FAILED.get("until", 0.0):
        raise HairFinderError(
            f"the hair finder could not be loaded: {_FAILED['reason']}"
        )
    path = model_path()
    try:
        if not os.path.exists(path):
            _download(path)
        # Only a regular file, and never more than the cap: a pipe or a huge file under the parser's name would
        # otherwise hang the read or fill the memory. One byte past the cap fails the hash below. Opened without
        # waiting and checked on the open file, so a pipe swapped in after a check by path cannot hang the open.
        fd = os.open(
            path,
            os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0),
        )
        with os.fdopen(fd, "rb") as fh:
            if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                raise ValueError(f"{path} is not a regular file")
            weights = fh.read(PARSER_MAX_BYTES + 1)
        got = hashlib.sha256(weights).hexdigest()
        if got != PARSER_SHA256:
            os.remove(path)
            raise ValueError(
                f"{path} has SHA-256 {got}, not the pinned {PARSER_SHA256}; it is deleted and downloaded again"
            )
        # Built from the bytes that were checked, not from the path again.
        net = session(build_bisenet(read_state_dict(weights)), ["CPUExecutionProvider"])
    except Exception as exc:
        # Broad on purpose: ONNX Runtime's errors derive from Exception, not
        # RuntimeError, and any failure here must start the retry wait rather
        # than repeat a full load on every face.
        _FAILED.update(until=time.monotonic() + RETRY_AFTER_FAILURE_S, reason=str(exc))
        logger.error(
            "Face parser %s could not be loaded (%s: %s); freckle layers that fade to the hairline skip their "
            "faces, and it is tried again in %.0f s",
            path,
            type(exc).__name__,
            exc,
            RETRY_AFTER_FAILURE_S,
        )
        raise HairFinderError(f"the hair finder could not be loaded: {exc}") from exc
    _NET.append(net)
    return _NET[0]


# ---- parsing ---------------------------------------------------------------------------------------------------


def parse_hair(img, face, classes):
    """(H, W) bool: the picture's pixels the parser gives one of ``classes``, in a square of CROP x the face's
    forehead-to-chin height around it (False outside the square and off the picture; the square is black there).

    Only the part of the square inside the picture is scaled, both ways, so the memory used is the picture's,
    however large the face. HairFinderError when the parser cannot be loaded or fails."""
    p = face.pts
    h = float(np.linalg.norm(p[10, :2] - p[152, :2]))
    c = (p[10, :2] + p[152, :2]) / 2 + (p[152, :2] - p[10, :2]) * 0.15
    side = max(int(round(CROP * h)), 1)
    x0, y0 = int(round(c[0] - side / 2)), int(round(c[1] - side / 2))
    H, W = img.shape[:2]
    sx0, sy0, sx1, sy1 = max(x0, 0), max(y0, 0), min(x0 + side, W), min(y0 + side, H)
    out = np.zeros((H, W), bool)
    s = PARSER_SIZE / side  # network px per picture px
    tx0, ty0 = int(round((sx0 - x0) * s)), int(round((sy0 - y0) * s))
    tx1, ty1 = int(round((sx1 - x0) * s)), int(round((sy1 - y0) * s))
    if tx1 <= tx0 or ty1 <= ty0:
        return out
    small = np.zeros((PARSER_SIZE, PARSER_SIZE, 3), np.uint8)
    small[ty0:ty1, tx0:tx1] = cv2.resize(
        img[sy0:sy1, sx0:sx1], (tx1 - tx0, ty1 - ty0), interpolation=cv2.INTER_AREA
    )
    rgb = cv2.cvtColor(small, cv2.COLOR_BGR2RGB).astype(np.float32) / 255.0
    x = ((rgb - MEAN) / STD).astype(np.float32).transpose(2, 0, 1)[None]
    with _LOCK:
        net = _net()
        try:
            logits = net.run(["logits"], {"pixel_values": x})[0][0]
        except Exception as exc:
            logger.error("Face parser failed on a %dx%d picture: %s", W, H, exc)
            raise HairFinderError(f"the hair finder failed: {exc}") from exc
    prob = np.exp(logits - logits.max(0, keepdims=True))
    prob /= prob.sum(0, keepdims=True)
    keep = np.zeros(len(prob), bool)
    keep[list(classes)] = True
    # One channel is scaled back rather than all 19: the hair's margin over the likeliest other class, read at
    # each picture pixel's centre in the network's square.
    margin = (prob[keep].max(0) - prob[~keep].max(0)).astype(np.float32)
    to_net = np.array(
        [[s, 0, (sx0 - x0 + 0.5) * s - 0.5], [0, s, (sy0 - y0 + 0.5) * s - 0.5]]
    )
    back = cv2.warpAffine(
        margin,
        to_net,
        (sx1 - sx0, sy1 - sy0),
        flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP,
        borderMode=cv2.BORDER_REPLICATE,
    )
    out[sy0:sy1, sx0:sx1] = back > 0
    return out
