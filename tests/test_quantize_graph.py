"""Weight-only quantization of linear layers to ``MatMulNBits``.

The packed weights must mean what :func:`quantize_rows` says they mean: ONNX
Runtime's own operator is the judge, so a wrong nibble order or zero point
shows as a large error rather than a small one.
"""

from __future__ import annotations

import numpy as np
import onnxruntime as ort
import pytest
from onnx import TensorProto, helper, numpy_helper

from pixlstash.inference.graphs import quantize as qz
from pixlstash.inference.graphs.builder import GraphBuilder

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
