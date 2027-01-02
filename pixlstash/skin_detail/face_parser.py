"""Where a picture's hair is, from a small face parser, for the freckle layer's hairline fade; and whether a head
wears glasses, for the Studio's 3D-figure shoot.

The parser is BiSeNet trained on CelebAMask-HQ (19 classes; 17 is hair, 18 a hat), as facexlib ships it: about
53 MB, under a second a face on the CPU. Research idea 66 found the hairline with it on 252 of 276 library
faces; the app's own skin-colour test calls brown and red hair skin, so it cannot.

The network below is facexlib's ``parsing/bisenet.py`` and ``parsing/resnet.py`` (Apache-2.0, after
zllrunning/face-parsing.PyTorch, MIT), trimmed to what inference reads: the auxiliary heads are kept so the
weights load strictly, but only the main head runs. The weights are downloaded once into PixlStash's own model
folder from facexlib's release and checked against their SHA-256. They are in torch's format from before 1.6,
which ``torch.load(weights_only=True)`` no longer reads (torch 2.16), so ``read_state_dict`` reads them: it runs
no code from the file, the same promise ``weights_only`` makes.

Imported only when a freckle layer fades to the hairline (``apply.parse_hair``) or a shoot redraws a face:
torch stays out of start-up.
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
import torch
import torch.nn as nn
import torch.nn.functional as F
import urllib3
from PIL import Image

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
GLASSES_CLASS = 6
# The face itself: skin, brows, eyes, glasses, nose, mouth and lips.
FACE_CLASSES = [1, 2, 3, 4, 5, 6, 10, 11, 12, 13]
# A head wears glasses when they are more than this share of its face. On 79 reference pictures of ten people every
# head without them read 0 and every head with them at least 0.007.
GLASSES_SHARE = 0.005
MEAN, STD = (0.485, 0.456, 0.406), (0.229, 0.224, 0.225)


# ---- the network (facexlib, Apache-2.0) -----------------------------------------------------------------------


class _ConvBNReLU(nn.Module):
    def __init__(self, in_chan, out_chan, ks=3, stride=1, padding=1):
        super().__init__()
        self.conv = nn.Conv2d(in_chan, out_chan, ks, stride, padding, bias=False)
        self.bn = nn.BatchNorm2d(out_chan)

    def forward(self, x):
        return F.relu(self.bn(self.conv(x)))


class _Output(nn.Module):
    def __init__(self, in_chan, mid_chan, num_class):
        super().__init__()
        self.conv = _ConvBNReLU(in_chan, mid_chan)
        self.conv_out = nn.Conv2d(mid_chan, num_class, kernel_size=1, bias=False)

    def forward(self, x):
        return self.conv_out(self.conv(x))


class _Attention(nn.Module):
    def __init__(self, in_chan, out_chan):
        super().__init__()
        self.conv = _ConvBNReLU(in_chan, out_chan)
        self.conv_atten = nn.Conv2d(out_chan, out_chan, kernel_size=1, bias=False)
        self.bn_atten = nn.BatchNorm2d(out_chan)

    def forward(self, x):
        feat = self.conv(x)
        atten = torch.sigmoid(
            self.bn_atten(self.conv_atten(F.avg_pool2d(feat, feat.size()[2:])))
        )
        return feat * atten


class _Block(nn.Module):
    def __init__(self, in_chan, out_chan, stride=1):
        super().__init__()
        self.conv1 = nn.Conv2d(in_chan, out_chan, 3, stride, 1, bias=False)
        self.bn1 = nn.BatchNorm2d(out_chan)
        self.conv2 = nn.Conv2d(out_chan, out_chan, 3, 1, 1, bias=False)
        self.bn2 = nn.BatchNorm2d(out_chan)
        self.downsample = None
        if in_chan != out_chan or stride != 1:
            self.downsample = nn.Sequential(
                nn.Conv2d(in_chan, out_chan, 1, stride, bias=False),
                nn.BatchNorm2d(out_chan),
            )

    def forward(self, x):
        residual = self.bn2(self.conv2(F.relu(self.bn1(self.conv1(x)))))
        shortcut = x if self.downsample is None else self.downsample(x)
        return F.relu(shortcut + residual)


def _layer(in_chan, out_chan, stride):
    return nn.Sequential(_Block(in_chan, out_chan, stride), _Block(out_chan, out_chan))


class _ResNet18(nn.Module):
    def __init__(self):
        super().__init__()
        self.conv1 = nn.Conv2d(3, 64, kernel_size=7, stride=2, padding=3, bias=False)
        self.bn1 = nn.BatchNorm2d(64)
        self.maxpool = nn.MaxPool2d(kernel_size=3, stride=2, padding=1)
        self.layer1 = _layer(64, 64, 1)
        self.layer2 = _layer(64, 128, 2)
        self.layer3 = _layer(128, 256, 2)
        self.layer4 = _layer(256, 512, 2)

    def forward(self, x):
        x = self.layer1(self.maxpool(F.relu(self.bn1(self.conv1(x)))))
        feat8 = self.layer2(x)
        feat16 = self.layer3(feat8)
        return feat8, feat16, self.layer4(feat16)


class _ContextPath(nn.Module):
    def __init__(self):
        super().__init__()
        self.resnet = _ResNet18()
        self.arm16 = _Attention(256, 128)
        self.arm32 = _Attention(512, 128)
        self.conv_head32 = _ConvBNReLU(128, 128)
        self.conv_head16 = _ConvBNReLU(128, 128)
        self.conv_avg = _ConvBNReLU(512, 128, ks=1, padding=0)

    def forward(self, x):
        feat8, feat16, feat32 = self.resnet(x)
        avg = self.conv_avg(F.avg_pool2d(feat32, feat32.size()[2:]))
        feat32_sum = self.arm32(feat32) + F.interpolate(
            avg, feat32.size()[2:], mode="nearest"
        )
        feat32_up = self.conv_head32(
            F.interpolate(feat32_sum, feat16.size()[2:], mode="nearest")
        )
        feat16_sum = self.arm16(feat16) + feat32_up
        feat16_up = self.conv_head16(
            F.interpolate(feat16_sum, feat8.size()[2:], mode="nearest")
        )
        return feat8, feat16_up


class _FeatureFusion(nn.Module):
    def __init__(self, in_chan, out_chan):
        super().__init__()
        self.convblk = _ConvBNReLU(in_chan, out_chan, ks=1, padding=0)
        self.conv1 = nn.Conv2d(out_chan, out_chan // 4, 1, bias=False)
        self.conv2 = nn.Conv2d(out_chan // 4, out_chan, 1, bias=False)

    def forward(self, fsp, fcp):
        feat = self.convblk(torch.cat([fsp, fcp], dim=1))
        atten = F.avg_pool2d(feat, feat.size()[2:])
        atten = torch.sigmoid(self.conv2(F.relu(self.conv1(atten))))
        return feat * atten + feat


class BiSeNet(nn.Module):
    """facexlib's BiSeNet; ``forward`` returns the main head's class scores at the input's size."""

    def __init__(self, num_class=19):
        super().__init__()
        self.cp = _ContextPath()
        self.ffm = _FeatureFusion(256, 256)
        self.conv_out = _Output(256, 256, num_class)
        # The auxiliary heads are trained with the net and kept in its weights; inference does not run them.
        self.conv_out16 = _Output(128, 64, num_class)
        self.conv_out32 = _Output(128, 64, num_class)

    def forward(self, x):
        feat8, feat_cp8 = self.cp(x)
        out = self.conv_out(self.ffm(feat8, feat_cp8))
        return F.interpolate(out, x.size()[2:], mode="bilinear", align_corners=True)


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


def _net() -> BiSeNet:
    """The loaded parser, downloading it the first time. HairFinderError when it cannot be had."""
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
        net = BiSeNet(19)
        # Read from the bytes that were checked, not from the path again. A file the reader refuses raises
        # CheckpointError, a ValueError.
        state = {
            key: torch.from_numpy(array)
            for key, array in read_state_dict(weights).items()
        }
        net.load_state_dict(state, strict=True)
    except (
        OSError,
        ValueError,
        RuntimeError,
        requests.RequestException,
        # The body is read from urllib3's own response, so a cut connection raises urllib3's errors.
        urllib3.exceptions.HTTPError,
    ) as exc:
        _FAILED.update(until=time.monotonic() + RETRY_AFTER_FAILURE_S, reason=str(exc))
        logger.error(
            "Face parser %s could not be loaded: %s; freckle layers that fade to the hairline skip their faces, "
            "and it is tried again in %.0f s",
            path,
            exc,
            RETRY_AFTER_FAILURE_S,
        )
        raise HairFinderError(f"the hair finder could not be loaded: {exc}") from exc
    _NET.append(net.eval())
    return _NET[0]


# ---- parsing ---------------------------------------------------------------------------------------------------


def _class_probabilities(rgb, size):
    """(19, PARSER_SIZE, PARSER_SIZE): each class's probability in *rgb*, a uint8 square of PARSER_SIZE. *size*: the
    (width, height) of the picture it was cut from, for the log.

    HairFinderError when the parser cannot be loaded or fails."""
    x = ((rgb.astype(np.float32) / 255.0 - MEAN) / STD).astype(np.float32)
    x = x.transpose(2, 0, 1)[None]
    with _LOCK:
        net = _net()
        try:
            with torch.no_grad():
                return torch.softmax(net(torch.from_numpy(x)), 1)[0].numpy()
        except RuntimeError as exc:
            logger.error("Face parser failed on a %dx%d picture: %s", *size, exc)
            raise HairFinderError(f"the hair finder failed: {exc}") from exc


def shows_glasses(head: Image.Image) -> bool | None:
    """Whether the biggest face in *head*, a square picture of a head, wears glasses; None when the parser sees no
    face there. HairFinderError when the parser cannot be loaded or fails."""
    rgb = np.asarray(
        head.convert("RGB").resize((PARSER_SIZE, PARSER_SIZE), Image.LANCZOS)
    )
    seen = _class_probabilities(rgb, head.size).argmax(0)
    n, labels, stats, _ = cv2.connectedComponentsWithStats(
        np.isin(seen, FACE_CLASSES).astype(np.uint8)
    )
    if n < 2:
        return None
    # The biggest patch of face, not one in a photo on the wall behind.
    face = labels == 1 + int(stats[1:, cv2.CC_STAT_AREA].argmax())
    return bool((seen[face] == GLASSES_CLASS).mean() > GLASSES_SHARE)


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
    prob = _class_probabilities(cv2.cvtColor(small, cv2.COLOR_BGR2RGB), (W, H))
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
