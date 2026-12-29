"""Quantization of linear layers: weight-only ``MatMulNBits``, and int8.

The packed weights must mean what :func:`quantize_rows` says they mean: ONNX
Runtime's own operator is the judge, so a wrong nibble order or zero point
shows as a large error rather than a small one. The int8 multiply is checked
against the arithmetic it stands for, done in numpy.
"""

from __future__ import annotations

import numpy as np
import onnx
import onnxruntime as ort
import pytest
from onnx import TensorProto, helper, numpy_helper

from pixlstash.inference.graphs import quantize as qz
from pixlstash.inference.graphs.builder import GraphBuilder
from pixlstash.inference.graphs.dinov3_rotation import orthogonal_keeping_ones

CPU = ["CPUExecutionProvider"]


def _linear_model(k: int, n: int, rank: int = 2, seed: int = 0):
    rng = np.random.default_rng(seed)
    g = GraphBuilder()
    shape = ["b", k] if rank == 2 else ["b", 3, k]
    x = g.input("x", shape)
    weight = rng.standard_normal((n, k)).astype(np.float32)
    bias = rng.standard_normal(n).astype(np.float32)
    g.output(g.linear(x, weight, bias), "y", shape[:-1] + [n])
    proto = g.model("linear")
    qz.name_nodes(proto)
    return proto, weight, bias


def _run(proto, x: np.ndarray) -> np.ndarray:
    session = ort.InferenceSession(proto.SerializeToString(), providers=CPU)
    return session.run(None, {"x": x})[0]


@pytest.mark.parametrize(
    "plan",
    [
        qz.LayerPlan(bits=4, block=32, symmetric=False, search=True),
        qz.LayerPlan(bits=4, block=16, symmetric=True, search=False),
        qz.LayerPlan(bits=4, block=64, symmetric=False, search=False),
        qz.LayerPlan(bits=8, block=32, symmetric=False, search=True),
        qz.LayerPlan(bits=8, block=64, symmetric=True, search=False),
    ],
    ids=lambda p: f"{p.bits}bit-{p.block}-{'sym' if p.symmetric else 'asym'}",
)
@pytest.mark.parametrize("k", [80, 96, 768])
def test_onnx_runtime_computes_what_the_packed_weight_stands_for(plan, k):
    """K = 80 leaves the last block part full, and with 32 makes an odd
    number of blocks, whose zero points share a byte with padding."""
    proto, weight, bias = _linear_model(k, 24)
    (layer,) = qz.linears(proto)
    done = qz.quantize_rows(layer.rows, plan)
    qz.quantize_graph(proto, {layer.node: plan})
    x = np.random.default_rng(1).standard_normal((5, k)).astype(np.float32)

    got = _run(proto, x)

    want = x @ done.approx.T + bias
    # The operator also rounds activations to 8 bits per block.
    assert np.abs(got - want).max() <= 0.02 * np.abs(want).max()
    assert "MatMulNBits" in {node.op_type for node in proto.graph.node}
    full = x @ weight.T + bias
    limit = 0.15 if plan.bits == 4 else 0.02
    assert np.abs(got - full).max() <= limit * np.abs(full).max()


def test_a_three_dimensional_input_and_a_transposed_gemm_are_both_handled():
    proto, weight, bias = _linear_model(64, 16, rank=3)
    rng = np.random.default_rng(2)
    gemm_weight = rng.standard_normal((8, 16)).astype(np.float32)  # (N, K)
    proto.graph.initializer.append(numpy_helper.from_array(gemm_weight, "gw"))
    flat = helper.make_node("Reshape", ["y", "shape"], ["flat"], name="flat")
    proto.graph.initializer.append(
        numpy_helper.from_array(np.array([-1, 16], np.int64), "shape")
    )
    gemm = helper.make_node("Gemm", ["flat", "gw"], ["z"], name="gemm", transB=1)
    proto.graph.node.extend([flat, gemm])
    proto.graph.output.append(
        helper.make_tensor_value_info(
            "z", proto.graph.output[0].type.tensor_type.elem_type, None
        )
    )
    plan = qz.LayerPlan(bits=8, block=16)
    layers = {layer.node: layer for layer in qz.linears(proto)}
    assert set(layers) == {proto.graph.node[0].name, "gemm"}
    np.testing.assert_array_equal(layers["gemm"].rows, gemm_weight)

    qz.quantize_graph(proto, {name: plan for name in layers})
    x = rng.standard_normal((2, 3, 64)).astype(np.float32)
    session = ort.InferenceSession(proto.SerializeToString(), providers=CPU)
    y, z = session.run(["y", "z"], {"x": x})

    want_y = x @ weight.T + bias
    assert np.abs(y - want_y).max() <= 0.02 * np.abs(want_y).max()
    want_z = want_y.reshape(-1, 16) @ gemm_weight.T
    assert np.abs(z - want_z).max() <= 0.03 * np.abs(want_z).max()
    assert "Gemm" not in {node.op_type for node in proto.graph.node}


def test_a_layer_without_a_plan_keeps_its_float_weight():
    proto, weight, _ = _linear_model(64, 16)
    before = {init.name for init in proto.graph.initializer}

    qz.quantize_graph(proto, {})

    assert {init.name for init in proto.graph.initializer} == before
    assert "MatMulNBits" not in {node.op_type for node in proto.graph.node}


def _weighted_error(rows, approx, importance) -> float:
    return float((((approx - rows) ** 2) * importance[None]).sum())


def test_the_range_search_never_does_worse_than_the_full_range():
    """A block with one outlier wastes most of its levels on the full range;
    a smaller range clips the outlier and fits the rest."""
    rng = np.random.default_rng(3)
    rows = rng.standard_normal((32, 128)).astype(np.float32)
    rows[::4, 5] = 40.0
    ones = np.ones(128, np.float32)

    plain = qz.quantize_rows(rows, qz.LayerPlan(search=False))
    searched = qz.quantize_rows(rows, qz.LayerPlan(search=True))

    assert _weighted_error(rows, searched.approx, ones) < _weighted_error(
        rows, plain.approx, ones
    )


def test_the_search_weighs_each_channel_by_its_activations():
    """With most activation energy in a few channels, those channels' error
    is what the weighted search makes small."""
    rng = np.random.default_rng(4)
    rows = rng.standard_normal((32, 128)).astype(np.float32)
    rows[:, 3] *= 6.0
    importance = np.full(128, 1e-3, np.float32)
    importance[64:80] = 10.0

    blind = qz.quantize_rows(rows, qz.LayerPlan())
    aware = qz.quantize_rows(rows, qz.LayerPlan(), importance)

    assert _weighted_error(rows, aware.approx, importance) < _weighted_error(
        rows, blind.approx, importance
    )


@pytest.mark.parametrize("bits, block", [(3, 32), (4, 8), (8, 48)])
def test_a_plan_the_operator_cannot_run_is_refused(bits, block):
    with pytest.raises(ValueError):
        qz.LayerPlan(bits=bits, block=block)


def _graph_model(nodes, inputs, outputs, initializers):
    graph = helper.make_graph(nodes, "g", inputs, outputs, initializers)
    proto = helper.make_model(graph, opset_imports=[helper.make_opsetid("", 17)])
    proto.ir_version = 8
    return proto


def _value(name, shape):
    return helper.make_tensor_value_info(name, TensorProto.FLOAT, shape)


def test_a_gemm_with_its_weight_not_transposed_and_a_bias():
    rng = np.random.default_rng(5)
    weight = rng.standard_normal((32, 8)).astype(np.float32)  # (K, N)
    bias = rng.standard_normal(8).astype(np.float32)
    proto = _graph_model(
        [helper.make_node("Gemm", ["x", "w", "c"], ["y"], name="gemm")],
        [_value("x", ["b", 32])],
        [_value("y", ["b", 8])],
        [numpy_helper.from_array(weight, "w"), numpy_helper.from_array(bias, "c")],
    )
    qz.quantize_graph(proto, {"gemm": qz.LayerPlan(bits=8, block=16)})
    x = rng.standard_normal((4, 32)).astype(np.float32)

    want = x @ weight + bias
    assert np.abs(_run(proto, x) - want).max() <= 0.02 * np.abs(want).max()


def test_a_gemm_with_an_empty_bias_name_has_no_bias():
    rng = np.random.default_rng(6)
    weight = rng.standard_normal((8, 32)).astype(np.float32)
    proto = _graph_model(
        [helper.make_node("Gemm", ["x", "w", ""], ["y"], name="gemm", transB=1)],
        [_value("x", ["b", 32])],
        [_value("y", ["b", 8])],
        [numpy_helper.from_array(weight, "w")],
    )
    qz.quantize_graph(proto, {"gemm": qz.LayerPlan(bits=8, block=16)})
    x = rng.standard_normal((4, 32)).astype(np.float32)

    want = x @ weight.T
    assert np.abs(_run(proto, x) - want).max() <= 0.02 * np.abs(want).max()


def test_a_scaled_gemm_is_left_alone():
    """MatMulNBits has no alpha, beta or transA."""
    weight = np.ones((8, 16), np.float32)
    proto = _graph_model(
        [helper.make_node("Gemm", ["x", "w"], ["y"], name="gemm", alpha=2.0)],
        [_value("x", ["b", 8])],
        [_value("y", ["b", 16])],
        [numpy_helper.from_array(weight, "w")],
    )

    assert qz.linears(proto) == []


@pytest.mark.parametrize("also", ["unplanned layer", "graph output"])
def test_a_weight_still_read_elsewhere_is_kept(also):
    rng = np.random.default_rng(7)
    weight = rng.standard_normal((32, 8)).astype(np.float32)
    nodes = [helper.make_node("MatMul", ["x", "w"], ["y"], name="planned")]
    outputs = [_value("y", ["b", 8])]
    if also == "unplanned layer":
        nodes.append(helper.make_node("MatMul", ["x", "w"], ["z"], name="other"))
        outputs.append(_value("z", ["b", 8]))
    else:
        outputs.append(_value("w", [32, 8]))
    proto = _graph_model(
        nodes, [_value("x", ["b", 32])], outputs, [numpy_helper.from_array(weight, "w")]
    )
    qz.quantize_graph(proto, {"planned": qz.LayerPlan(bits=8, block=16)})
    x = rng.standard_normal((4, 32)).astype(np.float32)

    session = ort.InferenceSession(proto.SerializeToString(), providers=CPU)
    second = session.run([outputs[1].name], {"x": x})[0]
    want = x @ weight if also == "unplanned layer" else weight
    np.testing.assert_allclose(second, want, rtol=1e-5, atol=1e-5)


def test_an_importance_of_the_wrong_length_names_the_layer():
    proto, _, _ = _linear_model(64, 16)
    (layer,) = qz.linears(proto)

    with pytest.raises(ValueError, match=f"{layer.node}.*takes 64 input channels"):
        qz.quantize_graph(
            proto, {layer.node: qz.LayerPlan()}, {layer.input: np.ones(10)}
        )


# Int8 multiplies ------------------------------------------------------------


def _int8_reference(x: np.ndarray, weight: np.ndarray) -> np.ndarray:
    """``x @ weight.T`` as the int8 nodes compute it: the activation as uint8
    with one scale and zero point for the whole tensor, the weight as int8
    with one scale per output."""
    low, high = min(0.0, float(x.min())), max(0.0, float(x.max()))
    x_scale = (high - low) / 255.0
    x_zero = np.clip(np.rint(-low / x_scale), 0, 255)
    x_q = np.clip(np.rint(x / x_scale) + x_zero, 0, 255)
    w_scale = np.abs(weight).max(axis=1) / 127.0
    w_q = np.clip(np.rint(weight / w_scale[:, None]), -127, 127)
    return ((x_q - x_zero) @ w_q.T) * x_scale * w_scale


def test_an_int8_layer_computes_what_its_integers_stand_for():
    """The weight's scale is per output: one large row must not cost the
    others their precision."""
    proto, weight, bias = _linear_model(96, 24, rank=3)
    weight_rows = weight.copy()
    rng = np.random.default_rng(8)
    x = rng.standard_normal((2, 3, 96)).astype(np.float32)
    (layer,) = qz.linears(proto)

    qz.dynamic_int8(proto, [layer.node])

    ops = [node.op_type for node in proto.graph.node]
    assert "MatMulInteger" in ops and "MatMul" not in ops
    got = _run(proto, x)
    want = _int8_reference(x.reshape(-1, 96), weight_rows).reshape(2, 3, 24) + bias
    np.testing.assert_allclose(got, want, rtol=1e-4, atol=1e-4)
    full = x @ weight.T + bias
    assert np.abs(got - full).max() <= 0.03 * np.abs(full).max()


class _CpuStandIn:
    """Runs the CPU check's ``MatMulInteger`` in place of ONNX Runtime. It adds
    each pair of products first, as x86 does; without VNNI in 16 bits."""

    vnni = True

    def __init__(self, model, **_):
        (weight,) = onnx.load_from_string(model).graph.initializer
        self._weight = numpy_helper.to_array(weight).astype(int)

    def run(self, _, feeds):
        (x,) = feeds.values()
        products = x.astype(int)[:, :, None] * self._weight
        pairs = products[:, ::2] + products[:, 1::2]
        if not self.vnni:
            pairs = pairs.clip(-(2**15), 2**15 - 1)
        return [pairs.sum(axis=1)]


@pytest.mark.parametrize(
    "vnni, dtype, zero", [(True, np.int8, 0), (False, np.uint8, 128)]
)
def test_an_int8_weight_has_the_type_this_cpu_multiplies_exactly(
    monkeypatch, vnni, dtype, zero
):
    """x86 without VNNI cuts off the sum of two large uint8 x int8 products, so
    two large weights side by side gave wrong scores there. uint8 x uint8 is
    exact on every CPU, but slower with VNNI from ONNX Runtime 1.25 on."""
    proto, _, _ = _linear_model(96, 24)
    (layer,) = qz.linears(proto)
    monkeypatch.setattr(_CpuStandIn, "vnni", vnni)
    monkeypatch.setattr(ort, "InferenceSession", _CpuStandIn)
    # Ask again: the answer for this process's real CPU is kept.
    ask = qz._cpu_multiplies_int8_exactly.__wrapped__
    monkeypatch.setattr(qz, "_cpu_multiplies_int8_exactly", ask)

    qz.dynamic_int8(proto, [layer.node])

    (multiply,) = [n for n in proto.graph.node if n.op_type == "MatMulInteger"]
    values = {i.name: numpy_helper.to_array(i) for i in proto.graph.initializer}
    weight, zero_point = values[multiply.input[1]], values[multiply.input[3]]
    assert weight.dtype == zero_point.dtype == dtype
    assert (zero_point == zero).all()
    # The largest weight of each output still uses the full 8-bit range.
    assert (np.abs(weight.astype(int) - zero).max(axis=0) == 127).all()


def test_layers_that_share_an_input_quantize_it_once():
    rng = np.random.default_rng(9)
    first = rng.standard_normal((32, 8)).astype(np.float32)
    second = rng.standard_normal((32, 4)).astype(np.float32)
    proto = _graph_model(
        [
            helper.make_node("MatMul", ["x", "w1"], ["y"], name="first"),
            helper.make_node("MatMul", ["x", "w2"], ["z"], name="second"),
        ],
        [_value("x", ["b", 32])],
        [_value("y", ["b", 8]), _value("z", ["b", 4])],
        [numpy_helper.from_array(first, "w1"), numpy_helper.from_array(second, "w2")],
    )

    qz.dynamic_int8(proto, ["first", "second"])

    ops = [node.op_type for node in proto.graph.node]
    assert ops.count("DynamicQuantizeLinear") == 1
    assert {init.name for init in proto.graph.initializer}.isdisjoint({"w1", "w2"})
    x = rng.standard_normal((4, 32)).astype(np.float32)
    session = ort.InferenceSession(proto.SerializeToString(), providers=CPU)
    y, z = session.run(None, {"x": x})
    np.testing.assert_allclose(y, _int8_reference(x, first.T), rtol=1e-4, atol=1e-4)
    np.testing.assert_allclose(z, _int8_reference(x, second.T), rtol=1e-4, atol=1e-4)


def test_an_int8_weight_still_read_elsewhere_is_kept():
    rng = np.random.default_rng(10)
    weight = rng.standard_normal((32, 8)).astype(np.float32)
    proto = _graph_model(
        [helper.make_node("MatMul", ["x", "w"], ["y"], name="planned")],
        [_value("x", ["b", 32])],
        [_value("y", ["b", 8]), _value("w", [32, 8])],
        [numpy_helper.from_array(weight, "w")],
    )

    qz.dynamic_int8(proto, ["planned"])

    session = ort.InferenceSession(proto.SerializeToString(), providers=CPU)
    kept = session.run(["w"], {"x": np.zeros((1, 32), np.float32)})[0]
    np.testing.assert_array_equal(kept, weight)


@pytest.mark.parametrize("name", ["missing", "gemm"])
def test_int8_refuses_a_node_it_cannot_convert(name):
    weight = np.ones((16, 8), np.float32)
    proto = _graph_model(
        [helper.make_node("Gemm", ["x", "w"], ["y"], name="gemm")],
        [_value("x", ["b", 16])],
        [_value("y", ["b", 8])],
        [numpy_helper.from_array(weight, "w")],
    )

    with pytest.raises(ValueError, match="MatMul"):
        qz.dynamic_int8(proto, [name])


def test_a_rotation_lets_int8_survive_one_large_channel():
    """Why the tagger is rotated: one channel 100 times the others makes one
    activation scale too coarse for the rest. Rotated, the same layer gives
    the same result in float and a small error in int8."""
    rng = np.random.default_rng(11)
    k, n = 256, 64
    x = rng.standard_normal((40, k))
    x[:, 7] *= 100.0
    weight = rng.standard_normal((n, k)) / np.sqrt(k)
    q = orthogonal_keeping_ones(k, rng)
    full = x @ weight.T

    plain = _int8_reference(x, weight)
    rotated = _int8_reference(x @ q, weight @ q)

    assert np.allclose((x @ q) @ (weight @ q).T, full)
    plain_error = np.abs(plain - full).max()
    rotated_error = np.abs(rotated - full).max()
    assert rotated_error * 3 < plain_error
