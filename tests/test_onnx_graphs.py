"""The hand-built ONNX graphs compute what the PyTorch models computed.

SegFormer, BiSeNet and the PixlStash tagger's DINOv3 ViT are built from their
weights by ``pixlstash.inference.graphs``. These tests fill the networks with
seeded random weights, so they need no download, and compare the graphs'
outputs to what ``transformers``' SegFormer, facexlib's BiSeNet and the
PyTorch tagger gave for the same weights and input. Those outputs are stored
in ``regression/onnx_graphs_reference.json``, with each network's weight
names, shapes and seeds. They were made once with ``transformers`` 5.27
(SegFormer through a saved checkpoint, so the weights carry the names Hub
checkpoints use), with the PyTorch BiSeNet ``skin_detail/face_parser.py`` held
before it moved to ONNX Runtime, and with the tagger's own PyTorch module
(``DINOv3ViTModel`` plus its head), filled by :func:`seeded_weights` below.
The tagger's Grad-CAM maps in that file came from autograd.

The rest covers what runs around the models: the float16 to float32 rewrite
Depth Pro needs on the CPU, its cached copy, and the pre- and post-processing
of both depth models, with a stand-in session where a model would run.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import onnx
import onnxruntime as ort
import pytest
from onnx import TensorProto, helper, numpy_helper
from PIL import Image

from pixlstash.inference import depth
from pixlstash.inference.graphs import float16
from pixlstash.inference.graphs import dinov3
from pixlstash.inference.graphs.dinov3_rotation import (
    orthogonal_keeping_ones,
    rotated_weights,
)
from pixlstash.inference.graphs.bisenet import build_bisenet
from pixlstash.inference.graphs import builder as graph_builder
from pixlstash.inference.graphs.builder import (
    FixedShapeSessions,
    GraphBuilder,
    session,
)
from pixlstash.inference.graphs.segformer import build_segformer, upsample_argmax
from pixlstash.inference.vram_budget import ORT_ARENA_SHARE, VramBudget
from pixlstash.tagger_plugins import wd14
from pixlstash.utils.accelerator import (
    COREML_DISABLED_OPTIMIZERS,
    MPS,
    ShapeCompileError,
    onnx_execution_providers,
)

REFERENCE = Path(__file__).parent / "regression" / "onnx_graphs_reference.json"
CPU = ["CPUExecutionProvider"]
#: CoreML first. Linux has no CoreML, so ONNX Runtime runs these sessions on
#: the CPU and warns; what is tested is what the tagger asks CoreML for.
COREML = [
    ("CoreMLExecutionProvider", {"MLComputeUnits": "CPUAndGPU"}),
    "CPUExecutionProvider",
]
NO_COREML_HERE = pytest.mark.filterwarnings(
    "ignore:Specified provider 'CoreMLExecutionProvider'"
)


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


# DINOv3 (the PixlStash tagger) -----------------------------------------


def _dinov3(reference) -> tuple[dict, dict[str, np.ndarray]]:
    case = reference["dinov3_tagger"]
    return case, seeded_weights(case["shapes"], case["weight_seed"])


def test_dinov3_tagger_logits_and_tokens_match_pytorch(reference):
    """Two inputs, one of them not square: the rotary embedding's grid and the
    row-major patch order must both be right for the tokens to match."""
    case, tensors = _dinov3(reference)
    net = session(dinov3.build_dinov3_tagger(case["config"], tensors), CPU)
    for expected in case["cases"]:
        x = seeded_input(expected["input_shape"], expected["input_seed"])
        cos, sin = dinov3.rope_tables(case["config"], *x.shape[-2:])

        logits, tokens = net.run(
            ["logits", "tokens"],
            {"pixel_values": x, "rope_cos": cos, "rope_sin": sin},
        )

        _assert_logits_match(logits, np.array(expected["logits"], np.float32))
        assert list(tokens.shape) == expected["tokens_shape"]
        _assert_logits_match(
            tokens[:, ::3, ::5], np.array(expected["tokens_sample"], np.float32)
        )


def test_dinov3_tagger_has_no_node_coreml_leaves_on_the_cpu(reference):
    """CoreML has no Neg. Each one in the rotary step went back to the CPU and
    split the tagger into 13 Core ML models, which a Mac loads on every start.
    """
    case, tensors = _dinov3(reference)
    model = dinov3.build_dinov3_tagger(case["config"], tensors)

    assert "Neg" not in {node.op_type for node in model.graph.node}


def test_coreml_s_disabled_optimizers_keep_a_layer_a_matmul(tmp_path):
    """With a fixed batch, ONNX Runtime merges MatMul and Add into a Gemm,
    whose weight CoreML then stores as text. The disabled list must stop it."""
    rng = np.random.default_rng(0)
    g = GraphBuilder()
    x = g.input("x", ["batch", 12, 16])
    weight = rng.standard_normal((8, 16)).astype(np.float32)
    bias = rng.standard_normal(8).astype(np.float32)
    g.output(g.linear(x, weight, bias), "y", ["batch", 12, 8])
    source = tmp_path / "linear.onnx"
    onnx.save(g.model("linear"), source)

    def optimized(**arguments) -> set[str]:
        options = ort.SessionOptions()
        options.add_free_dimension_override_by_name("batch", 1)
        options.optimized_model_filepath = str(tmp_path / "optimized.onnx")
        ort.InferenceSession(str(source), options, providers=CPU, **arguments)
        return {
            n.op_type for n in onnx.load(options.optimized_model_filepath).graph.node
        }

    assert "Gemm" in optimized()  # the merge this guards against still happens
    kept = optimized(disabled_optimizers=list(COREML_DISABLED_OPTIMIZERS))
    assert "Gemm" not in kept and "MatMul" in kept


def test_dinov3_tagger_gradcam_matches_autograd(reference):
    """The closed-form gradient gives the map PyTorch's backward pass gave."""
    case, tensors = _dinov3(reference)
    expected = case["gradcam"]
    tagger = dinov3.Dinov3Tagger(case["config"], tensors, CPU, int8=False)
    x = seeded_input(expected["input_shape"], expected["input_seed"])

    for label, cam in expected["maps"].items():
        got = tagger.cam(x, int(label))
        assert got.shape == (3, 5)  # 48 x 80 pixels in 16 px patches
        _assert_logits_match(got, np.array(cam))


def test_dinov3_tagger_drops_the_padding_it_adds(reference):
    """A provider that compiles per shape gets full batches; the padded rows'
    logits never reach the caller."""
    case, tensors = _dinov3(reference)
    tagger = dinov3.Dinov3Tagger(case["config"], tensors, CPU)
    x = seeded_input([2, 3, 64, 64], 21)

    padded = tagger.logits(x, pad_to=5)

    assert padded.shape == (2, tagger.num_labels)
    assert np.allclose(padded, tagger.logits(x), atol=1e-5)


def test_dinov3_tagger_runs_the_cpu_in_pairs_without_the_arena_or_prepacking(
    reference, monkeypatch
):
    """On the CPU a batch of eight held 1.3 GB of attention scores, the arena
    kept it, and prepacking copied every weight. Pairs give the same logits."""
    case, tensors = _dinov3(reference)
    tagger = dinov3.Dinov3Tagger(case["config"], tensors, CPU)
    assert not tagger.int8  # full precision stays the default
    options = tagger._session.get_session_options()
    assert options.enable_cpu_mem_arena is False
    assert options.get_session_config_entry("session.disable_prepacking") == "1"

    x = seeded_input([5, 3, 64, 64], 22)
    (whole,) = tagger._session.run(["logits"], tagger._feed(x))
    run = tagger._session.run
    batches = []

    def recording(names, feed, options):
        batches.append(len(feed["pixel_values"]))
        return run(names, feed, options)

    monkeypatch.setattr(tagger._session, "run", recording)
    logits = tagger.logits(x)

    assert batches == [2, 2, 1]
    assert np.allclose(logits, whole, atol=1e-5)


def _sizes(case, height: int, width: int) -> dict[str, int]:
    patches = dinov3.rope_tables(case["config"], height, width)[0].shape[0]
    return {"batch": 1, "height": height, "width": width, "patches": patches}


@NO_COREML_HERE
def test_a_coreml_tagger_runs_each_picture_alone_at_a_fixed_size(
    reference, monkeypatch
):
    """CoreML could not build the tagger with its sizes open ("error code:
    -14" on an M1). Wrong if a session is asked for with more than one picture
    or for another size, or if the batch is padded."""
    case, tensors = _dinov3(reference)
    tagger = dinov3.Dinov3Tagger(case["config"], tensors, COREML)
    built = []
    real_build = tagger._fixed._build
    monkeypatch.setattr(
        tagger._fixed, "_build", lambda sizes: built.append(sizes) or real_build(sizes)
    )
    runs = []
    real_run = tagger._run
    monkeypatch.setattr(
        tagger, "_run", lambda names, v: runs.append(len(v)) or real_run(names, v)
    )
    x = seeded_input([3, 3, 64, 64], 21)

    logits = tagger.logits(x, pad_to=5)

    assert built == [_sizes(case, 64, 64)]
    assert runs == [1, 1, 1]
    # What a Mac's session reports; here ONNX Runtime fell back to the CPU.
    tagger._fixed_providers = ["CoreMLExecutionProvider", "CPUExecutionProvider"]
    assert not tagger.compiles_per_shape
    expected = dinov3.Dinov3Tagger(case["config"], tensors, CPU).logits(x)
    assert logits.shape == expected.shape
    assert np.allclose(logits, expected, atol=1e-2)  # float16 weights


@NO_COREML_HERE
def test_a_coreml_tagger_has_float16_weights_and_float32_attention_scores(reference):
    """One score reached about 120,000, past float16's 65,504, and the softmax
    gave NaN. Wrong if a weight matrix stays float32 or a softmax runs in
    float16."""
    case, tensors = _dinov3(reference)
    tagger = dinov3.Dinov3Tagger(case["config"], tensors, COREML)
    model = onnx.shape_inference.infer_shapes(tagger._fixed._model)
    types = {v.name: v.type.tensor_type.elem_type for v in model.graph.value_info}

    matrices = {t.data_type for t in model.graph.initializer if len(t.dims) == 2}
    assert matrices == {TensorProto.FLOAT16}
    softmaxes = [n for n in model.graph.node if n.op_type == "Softmax"]
    assert softmaxes
    for node in softmaxes:
        assert types[node.input[0]] == TensorProto.FLOAT, node.name
    for value in [*model.graph.input, *model.graph.output]:
        assert value.type.tensor_type.elem_type == TensorProto.FLOAT, value.name


@NO_COREML_HERE
def test_a_coreml_tagger_holds_two_sizes_and_drops_the_oldest_first(
    reference, monkeypatch
):
    """Each session holds a compiled copy of the weights. Wrong if a third
    size is held, or if a build starts while two are still held."""
    case, tensors = _dinov3(reference)
    tagger = dinov3.Dinov3Tagger(case["config"], tensors, COREML)
    held_at_build = []
    real_build = tagger._fixed._build
    monkeypatch.setattr(
        tagger._fixed,
        "_build",
        lambda sizes: (
            # ``held`` takes the lock ``get`` holds while it builds.
            held_at_build.append(len(tagger._fixed._sessions)) or real_build(sizes)
        ),
    )

    for side in (64, 48, 64, 32):
        tagger.logits(seeded_input([1, 3, side, side], side))

    assert [dict(key)["height"] for key in tagger._fixed.held] == [64, 32]
    assert held_at_build == [0, 1, 1]


@NO_COREML_HERE
def test_fixed_shape_sessions_key_the_coreml_cache_by_weights_and_size(reference):
    """ONNX Runtime keys CoreML's cache, for a graph built in memory, on its
    names. Wrong if two checkpoints of one network, or two sizes, share a key:
    the second would load the first's compiled model."""
    case, tensors = _dinov3(reference)
    changed = dict(tensors)
    changed["classifier.2.weight"] = tensors["classifier.2.weight"] * 2
    first = FixedShapeSessions(
        dinov3.build_dinov3_tagger(case["config"], tensors), COREML
    )
    second = FixedShapeSessions(
        dinov3.build_dinov3_tagger(case["config"], changed), COREML
    )
    square, wide = _sizes(case, 64, 64), _sizes(case, 48, 80)

    keys = {first.cache_key(square), second.cache_key(square), first.cache_key(wide)}

    assert len(keys) == 3
    assert all(key.isalnum() and len(key) < 64 for key in keys)
    for sizes in (square, wide):
        built = first.get(sizes).get_modelmeta().custom_metadata_map
        assert built["COREML_CACHE_KEY"] == first.cache_key(sizes)
    coreml_options = {"MLComputeUnits": "CPUAndGPU", "RequireStaticInputShapes": "1"}
    assert first._providers[0] == ("CoreMLExecutionProvider", coreml_options)
    assert COREML[0][1] == {"MLComputeUnits": "CPUAndGPU"}  # the caller's own


@pytest.mark.skipif(
    "CoreMLExecutionProvider" not in ort.get_available_providers(),
    reason="CoreML exists only on a Mac; the macOS CI job runs this",
)
def test_coreml_compiles_the_tagger_and_scores_as_the_cpu_does(reference, tmp_path):
    """The real thing, not a stand-in. Wrong if CoreML refuses the graph (it
    did with open sizes: "error code: -14" on an M1), compiles nothing, or if
    float16 moves the scores."""
    case, tensors = _dinov3(reference)
    # What the app hands the tagger on a Mac.
    providers = onnx_execution_providers(
        MPS, ort.get_available_providers(), coreml_cache=str(tmp_path)
    )
    x = seeded_input([2, 3, 64, 64], 7)

    tagger = dinov3.Dinov3Tagger(case["config"], tensors, providers)
    logits = tagger.logits(x)

    assert tagger.providers[0] == "CoreMLExecutionProvider"
    assert any(tmp_path.iterdir()), "CoreML compiled nothing into its cache"
    expected = dinov3.Dinov3Tagger(case["config"], tensors, CPU).logits(x)
    assert np.allclose(logits, expected, atol=1e-2)  # float16 weights


def test_a_size_the_provider_cannot_build_is_a_shape_compile_error(
    reference, monkeypatch
):
    """The tagger moves to the CPU on this error. Wrong if the provider's own
    error escapes as something else, or a failed build is held."""
    case, tensors = _dinov3(reference)
    fixed = FixedShapeSessions(
        dinov3.build_dinov3_tagger(case["config"], tensors), COREML
    )
    refusal = RuntimeError("Failed to create MLModel, error code: -14")

    def refuse(*args, **kwargs):
        raise refusal

    monkeypatch.setattr(graph_builder, "session", refuse)

    with pytest.raises(ShapeCompileError, match="error code: -14") as raised:
        fixed.get(_sizes(case, 64, 64))
    assert raised.value.__cause__ is refusal
    assert fixed.held == []


def test_a_rotation_keeps_the_ones_vector_and_every_length():
    """Then a layer norm of a rotated row is the rotated layer norm."""
    q = orthogonal_keeping_ones(48, np.random.default_rng(5))

    assert np.allclose(q @ q.T, np.eye(48), atol=1e-12)
    assert np.allclose(q @ np.ones(48), np.ones(48), atol=1e-12)
    x = np.random.default_rng(6).standard_normal((4, 48))

    def norm(v):
        return (v - v.mean(-1, keepdims=True)) / v.std(-1, keepdims=True)

    assert np.allclose(norm(x @ q), norm(x) @ q, atol=1e-12)


def test_dinov3_tagger_with_rotated_weights_gives_the_same_logits_and_tokens(
    reference,
):
    """The rotations are folded into the weights and must change nothing,
    the tokens Grad-CAM reads included."""
    case, tensors = _dinov3(reference)
    weights, rotation = rotated_weights(case["config"], tensors)
    plain = session(dinov3.build_dinov3_tagger(case["config"], tensors), CPU)
    rotated = session(
        dinov3.build_dinov3_tagger(case["config"], weights, stream_rotation=rotation),
        CPU,
    )
    for expected in case["cases"]:
        x = seeded_input(expected["input_shape"], expected["input_seed"])
        cos, sin = dinov3.rope_tables(case["config"], *x.shape[-2:])
        feed = {"pixel_values": x, "rope_cos": cos, "rope_sin": sin}

        want = plain.run(["logits", "tokens"], feed)
        got = rotated.run(["logits", "tokens"], feed)

        _assert_logits_match(got[0], want[0])
        _assert_logits_match(got[1], want[1])
    # The weights did change: every layer that reads or writes the stream.
    for name in (
        "features.embeddings.cls_token",
        "features.model.layer.0.attention.k_proj.weight",
        "features.model.layer.0.attention.v_proj.weight",
        "features.model.layer.1.mlp.down_proj.weight",
    ):
        assert not np.allclose(weights[name], tensors[name]), name
    assert set(tensors) <= set(weights)


def test_the_int8_tagger_multiplies_in_int8_and_stays_close(reference):
    case, tensors = _dinov3(reference)
    proto = dinov3.build_int8_tagger(case["config"], tensors)
    ops = [node.op_type for node in proto.graph.node]
    layers = int(case["config"]["num_hidden_layers"])

    # q, k and v share one quantized input; o and MLP up have their own.
    assert ops.count("MatMulInteger") == 5 * layers
    assert ops.count("DynamicQuantizeLinear") == 3 * layers
    assert ops.count("MatMulNBits") == layers + 1  # MLP down and the head
    plain = session(dinov3.build_dinov3_tagger(case["config"], tensors), CPU)
    int8 = session(proto, CPU)
    for expected in case["cases"]:
        x = seeded_input(expected["input_shape"], expected["input_seed"])
        cos, sin = dinov3.rope_tables(case["config"], *x.shape[-2:])
        feed = {"pixel_values": x, "rope_cos": cos, "rope_sin": sin}
        want = plain.run(["logits"], feed)[0]

        got = int8.run(["logits"], feed)[0]

        # A 32-wide random model checks the wiring only; the tag changes on
        # real pictures are measured by scripts/bench_quant.py.
        assert np.abs(got - want).max() <= 0.1 * np.abs(want).max()


def test_the_int8_tagger_scores_each_picture_alone(reference, monkeypatch):
    """An int8 multiply scales its input by the whole batch's range, so the
    tagger runs one picture per call: a picture's logits never depend on the
    pictures it came with."""
    case, tensors = _dinov3(reference)
    tagger = dinov3.Dinov3Tagger(case["config"], tensors, CPU, int8=True)
    x = seeded_input([3, 3, 64, 64], 23)
    x[1] *= 40.0  # a picture with a much wider range than its neighbours
    run = tagger._session.run
    batches = []

    def recording(names, feed, options):
        batches.append(len(feed["pixel_values"]))
        return run(names, feed, options)

    monkeypatch.setattr(tagger._session, "run", recording)
    together = tagger.logits(x)

    assert batches == [1, 1, 1]
    alone = tagger.logits(x[2:3])
    assert np.array_equal(together[2], alone[0])


class _SessionWithAnArena:
    """A session on the provider it is asked for first, on any machine. It keeps
    what it is told about that provider's memory."""

    def __init__(self, _model, providers, sess_options=None, **_kwargs):
        self.provider = providers[0]
        self.session_options = sess_options
        self.repeats_a_failed_run_on_the_cpu = True

    def get_providers(self):
        return [self.provider if isinstance(self.provider, str) else self.provider[0]]

    def get_inputs(self):
        return [SimpleNamespace(name="input", shape=["batch", 448, 448, 3])]

    def disable_fallback(self):
        self.repeats_a_failed_run_on_the_cpu = False

    def run(self, _names, _feeds, options=None):
        self.options = options
        return [np.zeros((1, 5), np.float32)]


@pytest.mark.parametrize("device", ["cuda", "cpu"])
def test_a_tagger_gives_its_gpu_memory_back_after_each_run(
    reference, monkeypatch, tmp_path, device
):
    """With both taggers loaded, a batch of nine pictures filled a 4 GB card and
    took a minute, because each kept the most memory it had ever used."""
    monkeypatch.setattr(ort, "InferenceSession", _SessionWithAnArena)
    monkeypatch.setattr(
        ort, "get_available_providers", lambda: ["CUDAExecutionProvider"]
    )
    monkeypatch.setattr(wd14, "coreml_cache_dir", lambda: str(tmp_path))
    case, tensors = _dinov3(reference)
    options = VramBudget(device).ort_cuda_provider_options(
        ORT_ARENA_SHARE["pixlstash_tagger"]
    )
    providers = onnx_execution_providers(device, ["CUDAExecutionProvider"], options)
    tagger = dinov3.Dinov3Tagger(case["config"], tensors, providers)
    tagger.logits(seeded_input([1, 3, 64, 64], 24))

    service = wd14.WD14Service(device, str(tmp_path), lambda: 1)
    model = Path(service._model_location, "model.onnx")
    model.parent.mkdir()
    model.touch()
    service._init_onnx_session()
    service._general_tags = ["cat"]
    service._run_batch([("a.png", np.zeros((448, 448, 3)))])

    for used in (tagger._session, service._ort_sess):
        if device == "cpu":
            assert used.options is None
            assert used.repeats_a_failed_run_on_the_cpu
            continue
        assert used.provider[1]["arena_extend_strategy"] == "kSameAsRequested"
        assert used.options is not None
        shrink = used.options.get_run_config_entry(
            "memory.enable_memory_arena_shrinkage"
        )
        assert shrink == "gpu:0"
        # The CPU refuses that option, so the repeat would fail as well.
        assert not used.repeats_a_failed_run_on_the_cpu


def test_face_crops_do_not_take_the_memory_of_full_pictures_on_a_card(
    reference, monkeypatch
):
    """ONNX Runtime gives every square size the memory pattern of the first one."""
    monkeypatch.setattr(ort, "InferenceSession", _SessionWithAnArena)
    case, tensors = _dinov3(reference)
    providers = [("CUDAExecutionProvider", {}), "CPUExecutionProvider"]

    tagger = dinov3.Dinov3Tagger(case["config"], tensors, providers)

    assert not tagger._session.session_options.enable_mem_pattern


def test_a_dinov3_checkpoint_with_a_weight_left_over_is_refused(reference):
    case, tensors = _dinov3(reference)
    tensors["classifier.1.weight"] = np.zeros((2,), np.float32)

    with pytest.raises(ValueError, match="classifier.1.weight"):
        dinov3.build_dinov3_tagger(case["config"], tensors)


def test_a_dinov3_checkpoint_missing_a_weight_is_refused(reference):
    case, tensors = _dinov3(reference)
    del tensors["features.model.layer.1.layer_scale2.lambda1"]

    with pytest.raises(KeyError, match="layer_scale2"):
        dinov3.build_dinov3_tagger(case["config"], tensors)


@pytest.mark.parametrize(
    "change", [{"use_gated_mlp": True}, {"hidden_act": "silu"}], ids=str
)
def test_a_dinov3_variant_the_graph_does_not_build_is_refused(reference, change):
    case, tensors = _dinov3(reference)

    with pytest.raises(ValueError, match="not supported"):
        dinov3.build_dinov3_tagger({**case["config"], **change}, tensors)


def test_dinov3_pixel_values_are_normalised_rgb_in_channel_order():
    """The trainer's transform: RGB, scaled to [0, 1], then ImageNet's mean and
    deviation per channel. An RGBA picture loses its alpha, not its colour."""
    colour = (200, 90, 40)
    image = Image.new("RGBA", (30, 20), colour + (128,))

    values = dinov3.pixel_values([image], (16, 32))

    assert values.shape == (1, 3, 16, 32)
    assert values.dtype == np.float32
    expected = (np.array(colour) / 255.0 - dinov3.IMAGE_MEAN) / dinov3.IMAGE_STD
    assert np.allclose(values[0, :, 7, 11], expected, atol=1e-6)


# The builder ---------------------------------------------------------------


def test_the_builder_hands_over_its_one_copy_of_the_weights():
    """The builder writes each weight into the model once and keeps none."""
    g = GraphBuilder()
    x = g.input("x", [1, 2])
    weight = g.const(np.array([[1.0, 2.0], [3.0, 4.0]], np.float32))
    g.output(g.op("MatMul", x, weight), "y", [1, 2])

    model = g.model("matmul")

    assert [t.name for t in model.graph.initializer] == [weight]
    assert len(g._model.graph.initializer) == 0
    (y,) = session(model, CPU).run(None, {"x": np.ones((1, 2), np.float32)})
    assert y.tolist() == [[4.0, 6.0]]


def test_the_builder_still_checks_a_graph_it_checks_without_the_weights():
    """The checker sees each weight as an input of its shape, so a node that
    reads a value nothing defines still fails before ONNX Runtime sees it."""
    g = GraphBuilder()
    x = g.input("x", [1, 2])
    g.const(np.ones((2, 2), np.float32))
    g.output(g.op("MatMul", x, "nowhere"), "y", [1, 2])

    with pytest.raises(onnx.checker.ValidationError, match="nowhere"):
        g.model("broken")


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
