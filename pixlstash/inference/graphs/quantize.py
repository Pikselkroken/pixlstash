"""Weight-only quantization of an ONNX graph's linear layers.

Each ``MatMul`` (or plain ``Gemm``) with a constant two-dimensional weight
becomes ONNX Runtime's ``MatMulNBits``: the weight in blocks of
:attr:`LayerPlan.block` values along its input axis, each block with one
float32 scale and, when asymmetric, a zero point. Activations stay float32;
``accuracy_level=4`` quantizes them per block inside the multiply only.

Every layer can get its own plan, so the layers that a measurement shows to be
sensitive keep 8 bits while the rest take 4. A block's range is chosen to
make its weights' error smallest, optionally weighted by how large each input
channel's activations are on calibration pictures: an error in a channel that
is usually near zero costs little.

Only numpy and onnx are used; this runs once, after a model is downloaded.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import onnx
from onnx import numpy_helper

#: The range shrink factors tried for each block, largest first.
CLIP_GRID = tuple(np.round(np.linspace(1.0, 0.5, 21), 3))


@dataclass(frozen=True)
class LayerPlan:
    """How to quantize one layer's weight.

    Attributes:
        bits: 4 or 8.
        block: Weights per block along the input axis, a power of two of at
            least 16.
        symmetric: A block's range is centred on zero, with no zero point.
        search: Try each factor in :data:`CLIP_GRID` and keep the one with the
            smallest error, rather than using the block's full range.
    """

    bits: int = 4
    block: int = 32
    symmetric: bool = False
    search: bool = True

    def __post_init__(self) -> None:
        if self.bits not in (4, 8):
            raise ValueError(f"bits must be 4 or 8, not {self.bits}")
        if self.block < 16 or self.block & (self.block - 1):
            raise ValueError(f"block must be a power of two >= 16, not {self.block}")


@dataclass(frozen=True)
class Linear:
    """One quantizable layer.

    Attributes:
        node: The ``MatMul`` or ``Gemm`` node's name.
        weight: Its weight initializer's name.
        input: The name of the activation it multiplies.
        rows: The weight as ``(N, K)``, one row per output.
    """

    node: str
    weight: str
    input: str
    rows: np.ndarray


@dataclass(frozen=True)
class Quantized:
    """A weight as ``MatMulNBits`` takes it.

    Attributes:
        packed: ``uint8`` ``(N, blocks, block * bits / 8)``.
        scales: ``float32`` ``(N, blocks)``.
        zero_points: ``uint8``, packed as the operator wants, or ``None`` for
            a symmetric plan, which uses the operator's default zero point.
        approx: The weight the packed values stand for, ``(N, K)``.
    """

    packed: np.ndarray
    scales: np.ndarray
    zero_points: np.ndarray | None
    approx: np.ndarray


def name_nodes(proto: onnx.ModelProto) -> None:
    """Name each unnamed node after its first output, so plans can refer to it."""
    for node in proto.graph.node:
        if not node.name:
            node.name = node.output[0]


def linears(proto: onnx.ModelProto) -> list[Linear]:
    """The layers :func:`quantize_graph` can quantize, in graph order.

    Call :func:`name_nodes` first; a node without a name is skipped.
    """
    weights = {init.name: init for init in proto.graph.initializer}
    found = []
    for node in proto.graph.node:
        weight = weights.get(node.input[1]) if len(node.input) > 1 else None
        if (
            not node.name
            or weight is None
            or len(weight.dims) != 2
            or weight.data_type != onnx.TensorProto.FLOAT
        ):
            continue
        attrs = {a.name: onnx.helper.get_attribute_value(a) for a in node.attribute}
        if node.op_type == "Gemm":
            if (
                attrs.get("alpha", 1.0) != 1.0
                or attrs.get("beta", 1.0) != 1.0
                or attrs.get("transA", 0)
            ):
                continue
            w = numpy_helper.to_array(weight).astype(np.float32)
            rows = w if attrs.get("transB", 0) else w.T
        elif node.op_type == "MatMul":
            rows = numpy_helper.to_array(weight).astype(np.float32).T
        else:
            continue
        found.append(
            Linear(node.name, weight.name, node.input[0], np.ascontiguousarray(rows))
        )
    return found


def quantize_rows(
    rows: np.ndarray, plan: LayerPlan, importance: np.ndarray | None = None
) -> Quantized:
    """Quantize a ``(N, K)`` weight by *plan*.

    Args:
        rows: The weight, one row per output.
        plan: The bits, block, range and search to use.
        importance: Optional ``(K,)`` mean squared activation of each input
            channel. A block's error is weighted by it when *plan* searches.

    Returns:
        The packed weight, its scales and zero points, and what it stands for.
    """
    n, k = rows.shape
    block = plan.block
    blocks = -(-k // block)
    padded = np.zeros((n, blocks * block), np.float32)
    padded[:, :k] = rows
    w = padded.reshape(n, blocks, block)
    weight = np.ones(blocks * block, np.float32)
    if importance is not None:
        importance = np.asarray(importance, np.float32)
        if importance.shape != (k,):
            raise ValueError(
                f"importance has shape {importance.shape}; this weight takes "
                f"{k} input channels"
            )
        weight[:k] = np.maximum(importance, 1e-12)
    weight[k:] = 0.0
    weight = weight.reshape(blocks, block)
    levels = (1 << plan.bits) - 1

    def fit(factor: float):
        if plan.symmetric:
            top = (1 << (plan.bits - 1)) - 1
            scale = np.abs(w).max(axis=2) * factor / top
            scale[scale == 0] = 1.0
            zero = np.full(scale.shape, 1 << (plan.bits - 1), np.float32)
        else:
            low = np.minimum(w.min(axis=2), 0.0) * factor
            high = np.maximum(w.max(axis=2), 0.0) * factor
            scale = (high - low) / levels
            scale[scale == 0] = 1.0
            zero = np.clip(np.rint(-low / scale), 0, levels)
        q = np.clip(np.rint(w / scale[..., None]) + zero[..., None], 0, levels)
        approx = (q - zero[..., None]) * scale[..., None]
        error = (((approx - w) ** 2) * weight[None]).sum(axis=2)
        return q, scale, zero, approx, error

    q, scale, zero, approx, error = fit(1.0)
    if plan.search:
        for factor in CLIP_GRID[1:]:
            q2, scale2, zero2, approx2, error2 = fit(float(factor))
            better = error2 < error
            q[better], scale[better], zero[better] = (
                q2[better],
                scale2[better],
                zero2[better],
            )
            approx[better], error[better] = approx2[better], error2[better]
    q = q.astype(np.uint8)
    packed = q if plan.bits == 8 else (q[..., 0::2] | (q[..., 1::2] << 4))
    zero_points = None
    if not plan.symmetric:
        zero = zero.astype(np.uint8)
        if plan.bits == 4:
            if blocks % 2:
                zero = np.concatenate([zero, np.zeros((n, 1), np.uint8)], axis=1)
            zero = zero[:, 0::2] | (zero[:, 1::2] << 4)
        zero_points = np.ascontiguousarray(zero.reshape(-1))
    return Quantized(
        packed=np.ascontiguousarray(packed),
        scales=scale.astype(np.float32),
        zero_points=zero_points,
        approx=approx.reshape(n, blocks * block)[:, :k],
    )


def quantize_graph(
    proto: onnx.ModelProto,
    plans: dict[str, LayerPlan],
    importance: dict[str, np.ndarray] | None = None,
) -> onnx.ModelProto:
    """Replace each planned layer of *proto* with ``MatMulNBits``, in place.

    Args:
        proto: The model; its nodes must be named (:func:`name_nodes`).
        plans: Node name to plan. Layers without a plan stay float32.
        importance: Activation name to its ``(K,)`` mean squared value, from
            calibration pictures, for the plans that search.

    Returns:
        *proto*, changed.
    """
    importance = importance or {}
    graph = proto.graph
    layers = {layer.node: layer for layer in linears(proto)}
    uses = _uses(graph)
    # A weight the graph also takes as an input or gives as an output stays.
    for value in list(graph.input) + list(graph.output):
        uses[value.name] = uses.get(value.name, 0) + 1
    nodes, dropped, added = [], set(), []
    for node in graph.node:
        plan = plans.get(node.name)
        layer = layers.get(node.name)
        if plan is None or layer is None:
            nodes.append(node)
            continue
        n, k = layer.rows.shape
        try:
            done = quantize_rows(layer.rows, plan, importance.get(layer.input))
        except ValueError as exc:
            raise ValueError(f"layer {node.name}: {exc}") from exc
        stem = node.name
        names = [node.input[0], f"{stem}__q", f"{stem}__q_scales"]
        added += [
            numpy_helper.from_array(done.packed, names[1]),
            numpy_helper.from_array(done.scales, names[2]),
        ]
        if done.zero_points is not None:
            names.append(f"{stem}__q_zero")
            added.append(numpy_helper.from_array(done.zero_points, names[3]))
        # Gemm's bias is optional, and may be given as an empty name.
        bias = node.input[2] if node.op_type == "Gemm" and len(node.input) > 2 else ""
        product = f"{stem}__q_out" if bias else node.output[0]
        nodes.append(
            onnx.helper.make_node(
                "MatMulNBits",
                names,
                [product],
                name=f"{stem}__q_matmul",
                domain="com.microsoft",
                K=k,
                N=n,
                bits=plan.bits,
                # Multiply in int8, each block of activations scaled on its
                # own. The default turns the weights back into float32 on
                # every call, 2 to 4 times slower on x86-64.
                accuracy_level=4,
                block_size=plan.block,
            )
        )
        if product != node.output[0]:
            nodes.append(
                onnx.helper.make_node(
                    "Add",
                    [product, bias],
                    [node.output[0]],
                    name=f"{stem}__q_bias",
                )
            )
        uses[layer.weight] -= 1
        if uses[layer.weight] == 0:
            dropped.add(layer.weight)
    del graph.node[:]
    graph.node.extend(nodes)
    kept = [init for init in graph.initializer if init.name not in dropped]
    del graph.initializer[:]
    graph.initializer.extend(kept + added)
    if not any(o.domain == "com.microsoft" for o in proto.opset_import):
        proto.opset_import.append(onnx.helper.make_opsetid("com.microsoft", 1))
    return proto


def _uses(graph: onnx.GraphProto) -> dict[str, int]:
    """How many times each name is read in *graph*, its subgraphs included."""
    uses: dict[str, int] = {}
    for node in graph.node:
        for name in node.input:
            uses[name] = uses.get(name, 0) + 1
        for attribute in node.attribute:
            bodies = list(attribute.graphs)
            if attribute.HasField("g"):
                bodies.append(attribute.g)
            for body in bodies:
                for name, count in _uses(body).items():
                    uses[name] = uses.get(name, 0) + count
                for value in body.output:
                    uses[value.name] = uses.get(value.name, 0) + 1
    return uses


def weight_bytes(proto: onnx.ModelProto) -> int:
    """The bytes of all of *proto*'s initializers."""
    return sum(
        numpy_helper.to_array(init).nbytes if not init.raw_data else len(init.raw_data)
        for init in proto.graph.initializer
    )
