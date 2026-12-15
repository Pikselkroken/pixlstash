"""Where a picture's hair is, from a small face parser, for the freckle layer's hairline fade.

The parser is BiSeNet trained on CelebAMask-HQ (19 classes; 17 is hair, 18 a hat), as facexlib ships it: about
53 MB, under a second a face on the CPU. Research idea 66 found the hairline with it on 252 of 276 library
faces; the app's own skin-colour test calls brown and red hair skin, so it cannot.

The network below is facexlib's ``parsing/bisenet.py`` and ``parsing/resnet.py`` (Apache-2.0, after
zllrunning/face-parsing.PyTorch, MIT), trimmed to what inference reads: the auxiliary heads are kept so the
weights load strictly, but only the main head runs. The weights are downloaded once into PixlStash's own model
folder from facexlib's release, checked against their SHA-256 and loaded with ``weights_only``.

Imported only when a freckle layer fades to the hairline (``apply.parse_hair``): torch stays out of start-up.
"""

from __future__ import annotations

import hashlib
import io
import os
import threading

import cv2
import numpy as np
import requests
import torch
import torch.nn as nn
import torch.nn.functional as F

from pixlstash.pixl_logging import get_logger
from pixlstash.services.builtin_models import builtin_model_dir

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


def model_path() -> str:
    return os.path.join(builtin_model_dir(), PARSER_FILENAME)


def _download(path: str) -> None:
    logger.info("Downloading the face parser from %s into %s", PARSER_URL, path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with requests.get(PARSER_URL, timeout=60, stream=True) as response:
        response.raise_for_status()
        # One byte past the cap tells a larger body from one at it.
        body = response.raw.read(PARSER_MAX_BYTES + 1, decode_content=True)
    if len(body) > PARSER_MAX_BYTES:
        raise ValueError(f"{PARSER_URL} sent more than {PARSER_MAX_BYTES} bytes")
    # Renamed into place, so a cut-off write never leaves a short file under the parser's name.
    partial = f"{path}.partial"
    try:
        with open(partial, "wb") as fh:
            fh.write(body)
        os.replace(partial, path)
    except OSError:
        if os.path.exists(partial):
            os.remove(partial)
        raise


def _net() -> BiSeNet:
    """The loaded parser, downloading it the first time. ValueError when it cannot be had."""
    if _NET:
        return _NET[0]
    path = model_path()
    try:
        if not os.path.exists(path):
            _download(path)
        with open(path, "rb") as fh:
            weights = fh.read()
        got = hashlib.sha256(weights).hexdigest()
        if got != PARSER_SHA256:
            os.remove(path)
            raise ValueError(
                f"{path} has SHA-256 {got}, not the pinned {PARSER_SHA256}; it is deleted and downloaded again"
            )
        net = BiSeNet(19)
        # Loaded from the bytes that were checked, not from the path again.
        net.load_state_dict(
            torch.load(io.BytesIO(weights), map_location="cpu", weights_only=True),
            strict=True,
        )
    except (OSError, ValueError, RuntimeError, requests.RequestException) as exc:
        logger.error("Face parser %s could not be loaded: %s", path, exc)
        raise ValueError(f"the hair finder could not be loaded: {exc}") from exc
    _NET.append(net.eval())
    return _NET[0]


# ---- parsing ---------------------------------------------------------------------------------------------------


def parse_hair(img, face, classes):
    """(H, W) bool: the picture's pixels the parser gives one of ``classes``, in a square of CROP x the face's
    forehead-to-chin height around it (False outside the square and off the picture)."""
    p = face.pts
    h = float(np.linalg.norm(p[10, :2] - p[152, :2]))
    c = (p[10, :2] + p[152, :2]) / 2 + (p[152, :2] - p[10, :2]) * 0.15
    side = max(int(round(CROP * h)), 1)
    x0, y0 = int(round(c[0] - side / 2)), int(round(c[1] - side / 2))
    H, W = img.shape[:2]
    sx0, sy0, sx1, sy1 = max(x0, 0), max(y0, 0), min(x0 + side, W), min(y0 + side, H)
    out = np.zeros((H, W), bool)
    if sx1 <= sx0 or sy1 <= sy0:
        return out
    canvas = np.zeros((side, side, 3), np.uint8)
    canvas[sy0 - y0 : sy1 - y0, sx0 - x0 : sx1 - x0] = img[sy0:sy1, sx0:sx1]
    small = cv2.resize(canvas, (PARSER_SIZE, PARSER_SIZE), interpolation=cv2.INTER_AREA)
    rgb = cv2.cvtColor(small, cv2.COLOR_BGR2RGB).astype(np.float32) / 255.0
    x = ((rgb - MEAN) / STD).astype(np.float32).transpose(2, 0, 1)[None]
    with _LOCK:
        net = _net()
        with torch.no_grad():
            prob = torch.softmax(net(torch.from_numpy(x)), 1)[0].numpy()
    keep = np.zeros(len(prob), bool)
    keep[list(classes)] = True
    # One channel is scaled up rather than all 19: the hair's margin over the likeliest other class.
    margin = prob[keep].max(0) - prob[~keep].max(0)
    big = cv2.resize(margin, (side, side), interpolation=cv2.INTER_LINEAR)
    out[sy0:sy1, sx0:sx1] = big[sy0 - y0 : sy1 - y0, sx0 - x0 : sx1 - x0] > 0
    return out
