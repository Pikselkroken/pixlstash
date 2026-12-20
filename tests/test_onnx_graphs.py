"""The hand-built ONNX graphs compute what the PyTorch models computed.

SegFormer and BiSeNet are built from their weights by
``pixlstash.inference.graphs``. These tests fill both networks with seeded
random weights, so they need no download, and compare the graphs' logits to
the outputs ``transformers``' SegFormer and facexlib's BiSeNet gave for the
same weights and input. Those outputs are stored in
``regression/onnx_graphs_reference.json``, with each network's weight names,
shapes and seeds. They were made once with ``transformers`` 5.27 (through a
saved checkpoint, so the weights carry the names Hub checkpoints use) and with
the PyTorch BiSeNet ``skin_detail/face_parser.py`` held before it moved to
ONNX Runtime, filled by :func:`seeded_weights` below.

The rest covers what runs around the models: the float16 to float32 rewrite
Depth Pro needs on the CPU, its cached copy, and the pre- and post-processing
of both depth models, with a stand-in session where a model would run.
"""

from __future__ import annotations

import json
from pathlib import Path

import cv2
import numpy as np
import onnx
import pytest
from onnx import TensorProto, helper, numpy_helper
from PIL import Image

from pixlstash.inference import depth
from pixlstash.inference.graphs import float16
from pixlstash.inference.graphs.bisenet import build_bisenet
from pixlstash.inference.graphs.builder import session
from pixlstash.inference.graphs.segformer import build_segformer, upsample_argmax

REFERENCE = Path(__file__).parent / "regression" / "onnx_graphs_reference.json"
CPU = ["CPUExecutionProvider"]


@pytest.fixture(scope="module")
def reference() -> dict:
    return json.loads(REFERENCE.read_text())


def seeded_weights(shapes: dict[str, list[int]], seed: int) -> dict[str, np.ndarray]:
    """Random weights that keep activations in a sane range, the same on every
    machine: batch-norm statistics and scales near one, small biases, and
    weights scaled by their fan-in."""
    rng = np.random.default_rng(seed)
    tensors = {}
    for name in sorted(shapes):
        shape = tuple(shapes[name])
        if name.endswith("num_batches_tracked"):
            tensors[name] = np.zeros(shape, dtype=np.int64)
        elif name.endswith("running_var"):
            tensors[name] = rng.uniform(0.5, 1.5, shape)
        elif name.endswith("running_mean") or name.endswith("bias"):
            tensors[name] = rng.normal(0.0, 0.1, shape)
        elif len(shape) == 1:
            tensors[name] = rng.uniform(0.5, 1.5, shape)
        else:
            fan_in = int(np.prod(shape[1:]))
            tensors[name] = rng.normal(0.0, 1.0, shape) / np.sqrt(fan_in)
    return {
        name: array if array.dtype == np.int64 else array.astype(np.float32)
        for name, array in tensors.items()
    }


def seeded_input(shape: list[int], seed: int) -> np.ndarray:
    return np.random.default_rng(seed).normal(0.0, 1.0, shape).astype(np.float32)


def _assert_logits_match(got: np.ndarray, expected: np.ndarray) -> None:
    scale = float(np.abs(expected).max())
    assert np.abs(got - expected).max() <= 1e-4 * scale


# SegFormer ---------------------------------------------------------------


def test_segformer_logits_match_transformers(reference):
    case = reference["segformer"]
    tensors = seeded_weights(case["shapes"], case["weight_seed"])
    net = session(build_segformer(case["config"], tensors), CPU)
    x = seeded_input(case["input_shape"], case["input_seed"])

    logits = net.run(["logits"], {"pixel_values": x})[0]

    assert list(logits.shape) == case["logits_shape"]
    _assert_logits_match(logits, np.array(case["logits"], dtype=np.float32))


def test_a_segformer_checkpoint_with_a_weight_left_over_is_refused(reference):
    """Like ``load_state_dict(strict=True)``: a weight the graph never reads
    means the graph is not the network the checkpoint was trained as."""
    case = reference["segformer"]
    tensors = seeded_weights(case["shapes"], case["weight_seed"])
    tensors["decode_head.extra.weight"] = np.zeros((2, 2), np.float32)

    with pytest.raises(ValueError, match="decode_head.extra.weight"):
        build_segformer(case["config"], tensors)


def test_a_segformer_checkpoint_missing_a_weight_is_refused(reference):
    case = reference["segformer"]
    tensors = seeded_weights(case["shapes"], case["weight_seed"])
    del tensors["decode_head.classifier.weight"]

    with pytest.raises(KeyError, match="decode_head.classifier.weight"):
        build_segformer(case["config"], tensors)


def test_upsample_argmax_matches_a_full_upsample_and_the_first_class_wins_a_tie():
    rng = np.random.default_rng(3)
    logits = rng.normal(0.0, 1.0, (5, 6, 7)).astype(np.float32)
    logits[3] = logits[1]  # a tie everywhere between classes 1 and 3

    got = upsample_argmax(logits, (13, 17))

    full = np.stack(
        [cv2.resize(c, (17, 13), interpolation=cv2.INTER_LINEAR) for c in logits]
    )
    assert np.array_equal(got, full.argmax(0))
    assert not (got == 3).any()


# BiSeNet -----------------------------------------------------------------


def test_bisenet_logits_match_facexlib(reference):
    case = reference["bisenet"]
    tensors = seeded_weights(case["shapes"], case["weight_seed"])
    net = session(build_bisenet(tensors), CPU)
    x = seeded_input(case["input_shape"], case["input_seed"])

    logits = net.run(["logits"], {"pixel_values": x})[0]

    assert list(logits.shape) == case["logits_shape"]
    step = case["sample_step"]
    _assert_logits_match(
        logits[:, :, ::step, ::step], np.array(case["logits_sample"], np.float32)
    )
    assert np.array_equal(logits.argmax(1)[0], np.array(case["argmax"]))


# float16 -----------------------------------------------------------------


def _float16_model() -> tuple[onnx.ModelProto, dict[str, np.ndarray]]:
    """``y = Cast<float16>(x @ W) + c``, then an ``If`` whose branches add a
    float16 weight of their own: every place a float16 type can hide."""
    w = np.random.default_rng(5).normal(0.0, 1.0, (3, 4)).astype(np.float16)
    c = np.array([0.5, -1.0, 2.0, 0.25], dtype=np.float16)
    b = np.array([10.0, 20.0, 30.0, 40.0], dtype=np.float16)

    def branch(name, sign):
        return helper.make_graph(
            [helper.make_node("Mul", ["bias", "sign"], [f"{name}_out"])],
            name,
            [],
            [helper.make_tensor_value_info(f"{name}_out", TensorProto.FLOAT16, [4])],
            [
                numpy_helper.from_array(b, "bias"),
                numpy_helper.from_array(np.array(sign, np.float16), "sign"),
            ],
        )

    nodes = [
        helper.make_node("MatMul", ["x", "w"], ["xw"]),
        helper.make_node("Cast", ["xw"], ["xw16"], to=TensorProto.FLOAT16),
        helper.make_node(
            "Constant", [], ["c"], value=numpy_helper.from_array(c, "c_value")
        ),
        helper.make_node("Add", ["xw16", "c"], ["y"]),
        helper.make_node(
            "If",
            ["flag"],
            ["shift"],
            then_branch=branch("then", 1.0),
            else_branch=branch("else", -1.0),
        ),
        helper.make_node("Add", ["y", "shift"], ["out"]),
    ]
    graph = helper.make_graph(
        nodes,
        "float16",
        [
            helper.make_tensor_value_info("x", TensorProto.FLOAT16, [2, 3]),
            helper.make_tensor_value_info("flag", TensorProto.BOOL, []),
        ],
        [helper.make_tensor_value_info("out", TensorProto.FLOAT16, [2, 4])],
        [numpy_helper.from_array(w, "w")],
    )
    model = helper.make_model(graph, opset_imports=[helper.make_opsetid("", 17)])
    model.ir_version = 8
    onnx.checker.check_model(model)
    return model, {"w": w, "c": c, "b": b}


def test_run_in_float32_computes_in_float32_with_the_float16_weights():
    model, values = _float16_model()
    x = np.random.default_rng(6).normal(0.0, 1.0, (2, 3)).astype(np.float32)

    float16.run_in_float32(model)
    onnx.checker.check_model(model)
    net = session(model, CPU)
    then_out = net.run(None, {"x": x, "flag": np.array(True)})[0]
    else_out = net.run(None, {"x": x, "flag": np.array(False)})[0]

    w, c, b = (values[k].astype(np.float32) for k in ("w", "c", "b"))
    assert then_out.dtype == np.float32
    # In float16 x @ W would round to about three digits; this is float32.
    np.testing.assert_allclose(then_out, x @ w + c + b, rtol=1e-6, atol=1e-6)
    np.testing.assert_allclose(else_out, x @ w + c - b, rtol=1e-6, atol=1e-6)


def test_run_in_float32_keeps_the_weights_in_float16():
    """The model stays the size of its float16 file: protobuf cannot hold a
    model past 2 GB, which Depth Pro's float32 copy would be."""
    model, _ = _float16_model()

    float16.run_in_float32(model)

    stored = {i.name: i.data_type for i in model.graph.initializer}
    assert stored == {"w__float16": TensorProto.FLOAT16}


def test_float32_copy_converts_once_and_reads_the_cached_copy(tmp_path, monkeypatch):
    monkeypatch.setattr(float16, "user_cache_dir", lambda app: str(tmp_path / app))
    model, _ = _float16_model()
    source = tmp_path / "model_fp16.onnx"
    onnx.save(model, source)
    conversions = []
    convert = float16.run_in_float32
    monkeypatch.setattr(
        float16, "run_in_float32", lambda m: conversions.append(1) or convert(m)
    )

    first = float16.float32_copy(str(source), "example-0123.onnx")
    second = float16.float32_copy(str(source), "example-0123.onnx")

    assert first == second
    assert Path(first).name == f"v{float16.CONVERSION_VERSION}-example-0123.onnx"
    assert conversions == [1]
    graph = onnx.load(first).graph
    assert graph.input[0].type.tensor_type.elem_type == TensorProto.FLOAT
    assert sorted(p.name for p in Path(first).parent.iterdir()) == [Path(first).name]


@pytest.mark.parametrize(
    "error",
    [OSError(28, "No space left on device"), ValueError("Message too large")],
    ids=["full-disk", "over-2-GB"],
)
def test_a_failed_float32_copy_leaves_no_file(error, tmp_path, monkeypatch):
    """Wrong if a short file is left under the copy's name, which every later
    load would read, or a partial file is left to fill the cache folder."""
    monkeypatch.setattr(float16, "user_cache_dir", lambda app: str(tmp_path / app))
    model, _ = _float16_model()
    source = tmp_path / "model_fp16.onnx"
    onnx.save(model, source)

    def _fail(model, path):
        Path(path).write_bytes(b"partial")
        raise error

    monkeypatch.setattr(float16.onnx, "save", _fail)

    with pytest.raises(type(error)):
        float16.float32_copy(str(source), "example-0123.onnx")

    assert list((tmp_path / "pixlstash" / "onnx-float32").iterdir()) == []


@pytest.mark.parametrize("name", ["../example.onnx", "sub/example.onnx", "", ".."])
def test_a_float32_copy_name_with_a_folder_is_refused(name, tmp_path, monkeypatch):
    monkeypatch.setattr(float16, "user_cache_dir", lambda app: str(tmp_path / app))

    with pytest.raises(ValueError, match="bare file name"):
        float16.float32_copy(str(tmp_path / "model.onnx"), name)


def test_a_damaged_depth_pro_copy_is_converted_again(tmp_path, monkeypatch):
    """Wrong if a copy cut short on disk fails every Depth Pro load for good."""
    monkeypatch.setattr(float16, "user_cache_dir", lambda app: str(tmp_path / app))
    model, _ = _float16_model()
    source = tmp_path / "model_fp16.onnx"
    onnx.save(model, source)
    monkeypatch.setattr(depth, "hub_files_local_first", lambda *a: [str(source)])
    name = f"depthpro-{depth.DEPTH_PRO_REVISION[:12]}.onnx"
    folder = tmp_path / "pixlstash" / "onnx-float32"
    folder.mkdir(parents=True)
    damaged = folder / f"v{float16.CONVERSION_VERSION}-{name}"
    damaged.write_bytes(b"cut off")

    loaded = depth.DepthPro.from_hub(CPU)

    assert loaded._input == "x"
    assert onnx.load(damaged).graph.input[0].type.tensor_type.elem_type == (
        TensorProto.FLOAT
    )


# Depth -------------------------------------------------------------------


class _Session:
    """Records what a model was fed and returns fixed outputs."""

    def __init__(self, outputs):
        self.fed = []
        self._outputs = outputs

    def run(self, names, feeds):
        self.fed.append(feeds)
        return self._outputs


def _stand_in(cls, outputs):
    model = cls.__new__(cls)
    model._session = _Session(outputs)
    model._input = "pixel_values"
    return model


@pytest.mark.parametrize(
    "hw, expected",
    [
        ((512, 683), (518, 686)),
        ((867, 1280), (518, 770)),
        ((1350, 1080), (644, 518)),
        ((518, 518), (518, 518)),
        ((100, 3000), (14, 518)),
        ((40, 60), (350, 518)),
    ],
)
def test_depth_anything_input_size_follows_the_dpt_processor(hw, expected):
    """Values from ``DPTImageProcessor`` with ``keep_aspect_ratio`` and
    ``ensure_multiple_of=14``, as the checkpoint configures it."""
    assert depth.model_input_size(*hw) == expected


def test_depth_anything_map_is_min_max_scaled_at_the_picture_size():
    raw = np.linspace(2.0, 6.0, 37 * 49, dtype=np.float32).reshape(1, 37, 49)
    model = _stand_in(depth.DepthAnything, [raw])
    image = Image.new("RGB", (60, 40), (255, 0, 0))

    result = model.depth_map(image)

    fed = model._session.fed[0]["pixel_values"]
    assert depth.model_input_size(40, 60) == (350, 518)
    assert fed.shape == (1, 3, 350, 518)
    assert np.allclose(
        fed[0, :, 0, 0], (np.array([1.0, 0, 0]) - depth._MEAN) / depth._STD
    )
    assert result.shape == (40, 60) and result.dtype == np.uint8
    assert result.min() == 0 and result.max() == 255


def test_depth_pro_turns_its_output_into_metres_and_scales_the_focal_length():
    side = depth._DEPTH_PRO_SIDE
    metric = np.full((1, side, side), 4.0, dtype=np.float32)
    # Columns up to 768 are 2 m away; 769 on are 4 m.
    metric[0, :, :769] = 2.0
    model = _stand_in(depth.DepthPro, [metric, np.array([1200.0], np.float32)])
    image = Image.new("RGB", (768, 300), (0, 128, 255))

    got, focal = model.predict(image)

    fed = model._session.fed[0]["pixel_values"]
    assert fed.shape == (1, 3, side, side)
    assert np.allclose(fed[0, :, 0, 0], [-1.0, 128 / 255 * 2 - 1, 1.0], atol=1e-6)
    assert got.shape == (300, 768)
    assert np.isclose(got[0, 0], 2.0) and np.isclose(got[0, -1], 4.0)
    # Column 384 samples source columns 768 and 769 half and half. transformers
    # resizes the inverse depth, so it is 1 / mean(1/2, 1/4), not mean(2, 4).
    assert got[0, 384] == pytest.approx(1 / 0.375)
    assert focal == pytest.approx(1200.0 * 768 / side)


def test_depth_pro_clamps_a_zero_depth_rather_than_dividing_by_it():
    side = depth._DEPTH_PRO_SIDE
    metric = np.zeros((1, side, side), dtype=np.float32)
    model = _stand_in(depth.DepthPro, [metric, np.array([1000.0], np.float32)])

    got, _ = model.predict(Image.new("RGB", (32, 32)))

    assert np.all(np.isfinite(got))
    assert np.allclose(got, depth._INVERSE_DEPTH_RANGE[0])
