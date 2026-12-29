"""facexlib's BiSeNet face parser as an ONNX graph.

The network is facexlib's ``parsing/bisenet.py`` and ``parsing/resnet.py``
(Apache-2.0, after zllrunning/face-parsing.PyTorch, MIT): a ResNet-18
context path with attention refinement, a feature fusion module and the main
output head. The two auxiliary heads are trained with it and kept in its
weights, but inference never runs them.

The graph takes normalised ``pixel_values`` and returns the main head's
``logits`` at the input's size, as facexlib's ``forward`` does.
"""

from __future__ import annotations

import numpy as np
import onnx

from pixlstash.inference.graphs.builder import GraphBuilder, Weights

#: ResNet-18's four stages: name and the stride of their first block.
_STAGES = (("layer1", 1), ("layer2", 2), ("layer3", 2), ("layer4", 2))


def build_bisenet(tensors: dict[str, np.ndarray]) -> onnx.ModelProto:
    """The graph for facexlib's ``parsing_bisenet.pth``.

    Raises:
        KeyError: A weight the network needs is missing.
        ValueError: The file holds weights this network does not use.
    """
    weights = Weights(tensors)
    g = GraphBuilder()
    x = g.input("pixel_values", ["batch", 3, "height", "width"])

    resnet = "cp.resnet"
    y = g.op(
        "Relu",
        g.conv_bn(
            x,
            weights[f"{resnet}.conv1.weight"],
            weights.batch_norm(f"{resnet}.bn1"),
            stride=2,
            padding=3,
        ),
    )
    y = g.op("MaxPool", y, kernel_shape=[3, 3], strides=[2, 2], pads=[1, 1, 1, 1])
    features = {}
    for stage, stride in _STAGES:
        y = _basic_block(g, weights, f"{resnet}.{stage}.0", y, stride)
        y = _basic_block(g, weights, f"{resnet}.{stage}.1", y, 1)
        features[stage] = y
    feat8, feat16, feat32 = features["layer2"], features["layer3"], features["layer4"]

    # The context path. Adding the pooled 1x1 map broadcasts it, which is
    # what its nearest upsample to feat32's size does.
    pooled = _conv_bn_relu(
        g, weights, "cp.conv_avg", g.op("GlobalAveragePool", feat32), padding=0
    )
    feat32_sum = g.op("Add", _attention(g, weights, "cp.arm32", feat32), pooled)
    feat32_up = _conv_bn_relu(
        g,
        weights,
        "cp.conv_head32",
        g.resize_nearest(feat32_sum, g.spatial_size(feat16)),
    )
    feat16_sum = g.op("Add", _attention(g, weights, "cp.arm16", feat16), feat32_up)
    feat16_up = _conv_bn_relu(
        g,
        weights,
        "cp.conv_head16",
        g.resize_nearest(feat16_sum, g.spatial_size(feat8)),
    )

    # The feature fusion module.
    fused = _conv_bn_relu(
        g,
        weights,
        "ffm.convblk",
        g.op("Concat", feat8, feat16_up, axis=1),
        padding=0,
    )
    gate = g.conv(g.op("GlobalAveragePool", fused), weights["ffm.conv1.weight"])
    gate = g.op("Sigmoid", g.conv(g.op("Relu", gate), weights["ffm.conv2.weight"]))
    fused = g.op("Add", g.op("Mul", fused, gate), fused)

    out = _conv_bn_relu(g, weights, "conv_out.conv", fused)
    out = g.conv(out, weights["conv_out.conv_out.weight"])
    out = g.resize_bilinear(out, g.spatial_size(x), align_corners=True)
    g.output(out, "logits", ["batch", "classes", "height", "width"])

    weights.skip("conv_out16.")
    weights.skip("conv_out32.")
    weights.check_all_used()
    return g.model("bisenet")


def _conv_bn_relu(
    g: GraphBuilder, weights: Weights, prefix: str, x: str, padding: int = 1
) -> str:
    """facexlib's ``ConvBNReLU``: ``prefix.conv`` without bias, ``prefix.bn``, ReLU."""
    return g.op(
        "Relu",
        g.conv_bn(
            x,
            weights[f"{prefix}.conv.weight"],
            weights.batch_norm(f"{prefix}.bn"),
            padding=padding,
        ),
    )


def _attention(g: GraphBuilder, weights: Weights, prefix: str, x: str) -> str:
    """The attention refinement module: features scaled by a pooled, gated copy."""
    features = _conv_bn_relu(g, weights, f"{prefix}.conv", x)
    gate = g.conv_bn(
        g.op("GlobalAveragePool", features),
        weights[f"{prefix}.conv_atten.weight"],
        weights.batch_norm(f"{prefix}.bn_atten"),
    )
    return g.op("Mul", features, g.op("Sigmoid", gate))


def _basic_block(
    g: GraphBuilder, weights: Weights, prefix: str, x: str, stride: int
) -> str:
    """ResNet's ``BasicBlock``, with its 1x1 downsample where the shape changes."""
    residual = g.op(
        "Relu",
        g.conv_bn(
            x,
            weights[f"{prefix}.conv1.weight"],
            weights.batch_norm(f"{prefix}.bn1"),
            stride=stride,
            padding=1,
        ),
    )
    residual = g.conv_bn(
        residual,
        weights[f"{prefix}.conv2.weight"],
        weights.batch_norm(f"{prefix}.bn2"),
        padding=1,
    )
    shortcut = x
    if f"{prefix}.downsample.0.weight" in weights:
        shortcut = g.conv_bn(
            x,
            weights[f"{prefix}.downsample.0.weight"],
            weights.batch_norm(f"{prefix}.downsample.1"),
            stride=stride,
        )
    return g.op("Relu", g.op("Add", shortcut, residual))
