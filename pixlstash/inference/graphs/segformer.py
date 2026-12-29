"""SegFormer (a Mix Transformer encoder and an all-MLP decoder) as an ONNX graph.

Follows ``transformers``' ``SegformerForSemanticSegmentation`` in eval mode,
and reads its ``state_dict`` names, so any SegFormer checkpoint on the Hub
loads. The graph takes ``pixel_values`` of any size and returns ``logits`` at
a quarter of it, as the PyTorch model does. :func:`upsample_argmax` brings
the logits to the picture's size and picks a class per pixel without holding
every class at full size in memory.
"""

from __future__ import annotations

import json

import cv2
import numpy as np
import onnx
from PIL import Image

from pixlstash.inference.graphs.builder import GraphBuilder, Weights, session
from pixlstash.utils.model_utils import hub_files_local_first
from pixlstash.utils.torch_checkpoint import read_state_dict

#: ``SegformerImageProcessor``'s defaults, which every checkpoint we use keeps.
IMAGE_MEAN = np.array([0.485, 0.456, 0.406], dtype=np.float32)
IMAGE_STD = np.array([0.229, 0.224, 0.225], dtype=np.float32)


def build_segformer(config: dict, tensors: dict[str, np.ndarray]) -> onnx.ModelProto:
    """The graph for one SegFormer checkpoint.

    Args:
        config: The checkpoint's ``config.json``.
        tensors: Its ``state_dict``, as numpy arrays.

    Raises:
        KeyError: A weight the network needs is missing.
        ValueError: The file holds weights this network does not use.
    """
    weights = Weights(tensors)
    g = GraphBuilder()
    x = g.input("pixel_values", ["batch", 3, "height", "width"])

    stages = []
    for stage in range(config["num_encoder_blocks"]):
        hidden = config["hidden_sizes"][stage]
        embed = f"segformer.encoder.patch_embeddings.{stage}"
        x = g.conv(
            x,
            weights[f"{embed}.proj.weight"],
            weights[f"{embed}.proj.bias"],
            stride=config["strides"][stage],
            padding=config["patch_sizes"][stage] // 2,
        )
        shape = g.op("Shape", x)
        tokens = _to_tokens(g, x, hidden)
        tokens = g.layer_norm(tokens, *_norm(weights, f"{embed}.layer_norm"))
        for block in range(config["depths"][stage]):
            tokens = _block(
                g,
                weights,
                f"segformer.encoder.block.{stage}.{block}",
                tokens,
                shape,
                hidden=hidden,
                heads=config["num_attention_heads"][stage],
                reduction=config["sr_ratios"][stage],
                mlp_ratio=config["mlp_ratios"][stage],
            )
        tokens = g.layer_norm(
            tokens, *_norm(weights, f"segformer.encoder.layer_norm.{stage}")
        )
        x = g.op("Reshape", g.op("Transpose", tokens, perm=[0, 2, 1]), shape)
        stages.append(x)

    # The decoder: each stage to decoder_hidden_size, at the first stage's size.
    first_size = g.spatial_size(stages[0])
    projected = []
    for stage, features in enumerate(stages):
        proj = f"decode_head.linear_c.{stage}.proj"
        weight = weights[f"{proj}.weight"]
        out = g.conv(features, weight[:, :, None, None], weights[f"{proj}.bias"])
        if stage:
            out = g.resize_bilinear(out, first_size, align_corners=False)
        projected.append(out)
    fused = g.op("Concat", *reversed(projected), axis=1)
    fused = g.conv_bn(
        fused,
        weights["decode_head.linear_fuse.weight"],
        weights.batch_norm("decode_head.batch_norm"),
    )
    fused = g.op("Relu", fused)
    logits = g.conv(
        fused,
        weights["decode_head.classifier.weight"],
        weights["decode_head.classifier.bias"],
    )
    g.output(logits, "logits", ["batch", "classes", "height4", "width4"])
    weights.check_all_used()
    return g.model("segformer")


def load_weights(path: str) -> dict[str, np.ndarray]:
    """Read a checkpoint's weights, from ``.safetensors`` or a PyTorch ``.bin``.

    Neither reader runs code from the file: a ``.bin`` goes through
    :func:`read_state_dict`, which refuses anything but plain tensors.
    """
    if path.endswith(".safetensors"):
        # Local import: see backend_architecture §3, "ML import discipline".
        from safetensors.numpy import load_file

        return load_file(path)
    with open(path, "rb") as fh:
        return read_state_dict(fh.read())


class Segformer:
    """A loaded SegFormer checkpoint: its session and its labels.

    Attributes:
        size: The ``(height, width)`` the checkpoint's processor resizes to.
        id2label: Class names by id, from the checkpoint's config.
    """

    def __init__(
        self,
        config_path: str,
        preprocessor_path: str,
        weights_path: str,
        providers: list,
    ) -> None:
        with open(config_path, encoding="utf-8") as fh:
            config = json.load(fh)
        with open(preprocessor_path, encoding="utf-8") as fh:
            preprocessor = json.load(fh)
        size = preprocessor.get("size", 512)
        if isinstance(size, dict):
            size = (int(size["height"]), int(size["width"]))
        else:
            size = (int(size), int(size))
        self.size = size
        self.id2label = {int(k): v for k, v in config.get("id2label", {}).items()}
        model = build_segformer(config, load_weights(weights_path))
        self._session = session(model, providers)

    @classmethod
    def from_hub(
        cls, repo: str, revision: str, weights_file: str, providers: list
    ) -> "Segformer":
        """Load a checkpoint from the Hub cache, downloading it on a miss.

        Args:
            repo: The Hub model id.
            revision: The pinned commit.
            weights_file: ``model.safetensors`` or ``pytorch_model.bin``,
                whichever the repo publishes.
            providers: ONNX Runtime providers, best first.
        """
        paths = hub_files_local_first(
            repo, ["config.json", "preprocessor_config.json", weights_file], revision
        )
        return cls(*paths, providers)

    @property
    def providers(self) -> list[str]:
        """The providers the session runs on, best first."""
        return self._session.get_providers()

    def logits(self, pixel_values: np.ndarray) -> np.ndarray:
        """``(batch, classes, height / 4, width / 4)`` logits for normalised pixels."""
        return self._session.run(
            ["logits"], {"pixel_values": np.ascontiguousarray(pixel_values, np.float32)}
        )[0]

    def parse(self, image: Image.Image) -> np.ndarray:
        """The class of each pixel of *image*, at its own size.

        Resizes to the processor's square, as ``SegformerImageProcessor``
        does, then upsamples the logits back.
        """
        pixels = pixel_values(
            image.convert("RGB").resize(self.size[::-1], Image.BILINEAR)
        )
        return upsample_argmax(
            self.logits(pixels[None])[0], (image.height, image.width)
        )


def pixel_values(image: Image.Image) -> np.ndarray:
    """``(3, height, width)`` float32: rescaled to 0-1, then ImageNet-normalised."""
    array = np.asarray(image, dtype=np.float32) / 255.0
    return ((array - IMAGE_MEAN) / IMAGE_STD).transpose(2, 0, 1)


def upsample_argmax(logits: np.ndarray, out_hw: tuple[int, int]) -> np.ndarray:
    """``F.interpolate(logits, out_hw, mode="bilinear").argmax(0)``, one class at a time.

    PyTorch holds every class at the output size at once: 150 classes at
    24 megapixels is 14 GB. This upsamples one class at a time and keeps a
    running maximum, so it holds three maps of the output's size. OpenCV's
    bilinear samples as PyTorch's does with ``align_corners=False``; its
    rounding differs in the last bits, which moves about one pixel in a
    hundred thousand where two classes are nearly tied.

    Args:
        logits: ``(classes, height, width)``.
        out_hw: The output ``(height, width)``.

    Returns:
        ``(out_height, out_width)`` int64 class ids; the first class wins a tie.
    """
    out_h, out_w = out_hw
    logits = np.ascontiguousarray(logits, dtype=np.float32)
    best = cv2.resize(logits[0], (out_w, out_h), interpolation=cv2.INTER_LINEAR)
    classes = np.zeros((out_h, out_w), dtype=np.int64)
    for index in range(1, logits.shape[0]):
        candidate = cv2.resize(
            logits[index], (out_w, out_h), interpolation=cv2.INTER_LINEAR
        )
        classes[candidate > best] = index
        np.maximum(best, candidate, out=best)
    return classes


def _to_tokens(g: GraphBuilder, nchw: str, channels: int) -> str:
    """``(B, C, H, W)`` to ``(B, H*W, C)``."""
    return g.op(
        "Transpose", g.op("Reshape", nchw, g.ints(0, channels, -1)), perm=[0, 2, 1]
    )


def _norm(weights: Weights, prefix: str) -> tuple[np.ndarray, np.ndarray]:
    return weights[f"{prefix}.weight"], weights[f"{prefix}.bias"]


def _block(
    g: GraphBuilder,
    weights: Weights,
    prefix: str,
    tokens: str,
    shape: str,
    *,
    hidden: int,
    heads: int,
    reduction: int,
    mlp_ratio: int,
) -> str:
    """One ``SegformerLayer``: efficient self-attention, then Mix-FFN."""
    head_dim = hidden // heads
    normed = g.layer_norm(tokens, *_norm(weights, f"{prefix}.layer_norm_1"))
    attn = f"{prefix}.attention.self"
    query = g.linear(normed, *_norm(weights, f"{attn}.query"))
    kv = normed
    if reduction > 1:
        nchw = g.op("Reshape", g.op("Transpose", normed, perm=[0, 2, 1]), shape)
        reduced = g.conv(
            nchw,
            weights[f"{attn}.sr.weight"],
            weights[f"{attn}.sr.bias"],
            stride=reduction,
        )
        kv = g.layer_norm(
            _to_tokens(g, reduced, hidden), *_norm(weights, f"{attn}.layer_norm")
        )
    key = g.linear(kv, *_norm(weights, f"{attn}.key"))
    value = g.linear(kv, *_norm(weights, f"{attn}.value"))

    split = g.ints(0, 0, heads, head_dim)
    query = g.op("Transpose", g.op("Reshape", query, split), perm=[0, 2, 1, 3])
    key = g.op("Transpose", g.op("Reshape", key, split), perm=[0, 2, 3, 1])
    value = g.op("Transpose", g.op("Reshape", value, split), perm=[0, 2, 1, 3])
    scores = g.op(
        "Mul", g.op("MatMul", query, key), g.const(np.float32(head_dim**-0.5))
    )
    context = g.op("MatMul", g.op("Softmax", scores, axis=-1), value)
    context = g.op(
        "Reshape",
        g.op("Transpose", context, perm=[0, 2, 1, 3]),
        g.ints(0, 0, hidden),
    )
    attended = g.linear(context, *_norm(weights, f"{prefix}.attention.output.dense"))
    tokens = g.op("Add", tokens, attended)

    normed = g.layer_norm(tokens, *_norm(weights, f"{prefix}.layer_norm_2"))
    inner = hidden * mlp_ratio
    mlp = f"{prefix}.mlp"
    expanded = g.linear(normed, *_norm(weights, f"{mlp}.dense1"))
    inner_shape = g.op(
        "Concat",
        g.op("Slice", shape, g.ints(0), g.ints(1)),
        g.ints(inner),
        g.op("Slice", shape, g.ints(2), g.ints(4)),
        axis=0,
    )
    nchw = g.op("Reshape", g.op("Transpose", expanded, perm=[0, 2, 1]), inner_shape)
    mixed = g.conv(
        nchw,
        weights[f"{mlp}.dwconv.dwconv.weight"],
        weights[f"{mlp}.dwconv.dwconv.bias"],
        padding=1,
        groups=inner,
    )
    activated = g.gelu(_to_tokens(g, mixed, inner))
    return g.op("Add", tokens, g.linear(activated, *_norm(weights, f"{mlp}.dense2")))
