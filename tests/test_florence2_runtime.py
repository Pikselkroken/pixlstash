"""Florence-2 on ONNX Runtime reproduces what transformers and torch produced.

``tests/regression/florence2_reference.json`` holds transformers' own output
for five tasks on five pictures (base) and three pictures (large-ft). The
parser is checked against all of it without a model. The generation check
runs the base model, which CI caches, on a slice of the cases.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import onnx
import onnxruntime as ort
import pytest
from onnx import TensorProto, helper, numpy_helper
from PIL import Image
from tokenizers import Tokenizer
from tokenizers.models import WordLevel

from pixlstash.inference.graphs.float16 import run_in_float32
from pixlstash.tagger_plugins import florence2_runtime as runtime
from pixlstash.tagger_plugins.florence2 import (
    DEFAULT_FLORENCE_VARIANT,
    FLORENCE_MODEL_VARIANTS,
    _resize_to_max_dim,
)
from pixlstash.utils.accelerator import onnx_execution_providers, onnx_run_failures
from pixlstash.utils.model_utils import hub_files_local_first

REPO_ROOT = Path(__file__).resolve().parent.parent
REFERENCE = Path(__file__).parent / "regression" / "florence2_reference.json"
CASES = json.loads(REFERENCE.read_text(encoding="utf-8"))["cases"]
CPU = ["CPUExecutionProvider"]
CUDA = [("CUDAExecutionProvider", {}), "CPUExecutionProvider"]

# One of each task on the base model. Picked to stay near 20 s on a CPU.
GENERATED = [
    ("base", "8904d073-3720-43db-bb7d-d477e88f750a.jpg", "<MORE_DETAILED_CAPTION>"),
    ("base", "8904d073-3720-43db-bb7d-d477e88f750a.jpg", "<OD>"),
    ("base", "041514da-7779-4544-8e9b-e1dbe19540a4.jpg", "<DENSE_REGION_CAPTION>"),
    ("base", "13eec95b-8635-45c2-8a2d-4d44d23dafef.png", "<OPEN_VOCABULARY_DETECTION>"),
    ("base", "florence2_text_sign.png", "<OCR_WITH_REGION>"),
]


def _case(variant: str, image: str, task: str) -> dict:
    return next(
        c
        for c in CASES
        if (c["variant"], c["image"], c["task"]) == (variant, image, task)
    )


def _image_path(name: str) -> Path:
    if name.startswith("florence2_"):
        return Path(__file__).parent / "regression" / name
    return REPO_ROOT / "test-data" / "images" / name


@pytest.mark.parametrize(
    "case",
    CASES,
    ids=[f"{c['variant']}-{c['image'][:8]}-{c['task'].strip('<>')}" for c in CASES],
)
def test_parsing_matches_the_processor(case):
    """Wrong if a caption, box or text line differs from transformers' parse
    of the same generated text."""
    parsed = runtime.post_process_generation(
        case["text"], case["task"], tuple(case["image_size"])
    )
    assert json.loads(json.dumps(parsed)) == case["parsed"]


@pytest.mark.parametrize(
    "prompt, sentence",
    [
        ("<OD>", "Locate the objects with category name in the image."),
        ("<OPEN_VOCABULARY_DETECTION>dog", "Locate dog in the image."),
        ("<OPEN_VOCABULARY_DETECTION> red car ", "Locate red car in the image."),
        (
            "<MORE_DETAILED_CAPTION>",
            "Describe with a paragraph what is shown in the image.",
        ),
        ("plain text", "plain text"),
    ],
)
def test_task_tokens_become_the_trained_sentences(prompt, sentence):
    assert runtime.construct_prompt(prompt) == sentence


def test_a_task_without_input_refuses_one():
    with pytest.raises(ValueError):
        runtime.construct_prompt("<OD>cat")


def test_a_repeated_three_token_run_is_banned():
    """The checkpoint's no_repeat_ngram_size=3: after "5 6" in "5 6 7 ... 5 6",
    7 is banned, and only 7."""
    sequences = np.array([[2, 0, 5, 6, 7, 9, 5, 6]])
    scores = np.zeros((1, 12), dtype=np.float32)
    runtime._ban_repeated_ngrams(sequences, scores)
    assert np.isneginf(scores[0, 7])
    assert np.isfinite(np.delete(scores[0], 7)).all()


def test_the_first_and_last_tokens_are_forced():
    """``<s>`` comes first, and the last token the length allows is ``</s>``."""
    first = runtime._process_scores(
        np.array([[2]]), np.zeros((1, 5), np.float32), max_length=10
    )
    assert first.argmax() == runtime.BOS_TOKEN_ID and np.isneginf(first).sum() == 4
    last = runtime._process_scores(
        np.array([[2, 0, 3]]), np.zeros((1, 5), np.float32), max_length=4
    )
    assert last.argmax() == runtime.EOS_TOKEN_ID and np.isneginf(last).sum() == 4


def test_the_channel_attention_scales_are_for_768_pixel_pictures():
    """The export fixed 1/56 for a 224 px trace; a 768 px picture needs 1/192
    in the first stage, halving the token side at each stage after."""
    scales = runtime.channel_attention_scales((1, 1, 9, 1))
    assert len(scales) == 12
    assert (
        scales["/blocks.0/blocks.0.0/channel_block/channel_attn/fn/Constant_6_output_0"]
        == 1 / 192
    )
    assert (
        scales["/blocks.2/blocks.2.8/channel_block/channel_attn/fn/Constant_6_output_0"]
        == 1 / 48
    )
    assert (
        scales["/blocks.3/blocks.3.0/channel_block/channel_attn/fn/Constant_6_output_0"]
        == 1 / 24
    )


class _Opened(Exception):
    """Raised by the fake session, with what it was asked to open."""


def _open_vision_graph(
    path: Path, monkeypatch, names, providers: list = CUDA
) -> onnx.ModelProto:
    """The graph the vision session opens on *providers*, from an export at
    *path* that holds the constants *names*, each with the wrong value of the
    first stage."""
    names = list(names)
    wrong = np.array(1 / 56, dtype=np.float16)
    graph = helper.make_graph(
        [helper.make_node("Sum", names, ["out"])],
        "vision",
        [],
        [helper.make_tensor_value_info("out", TensorProto.FLOAT16, [])],
        [numpy_helper.from_array(wrong, name) for name in names],
    )
    onnx.save(helper.make_model(graph), path)

    def opened(source, *args, **kwargs):
        raise _Opened(source)

    monkeypatch.setattr(ort, "InferenceSession", opened)
    with pytest.raises(_Opened) as caught:
        runtime.Florence2Onnx([str(path), "", "", "", ""], providers, (1, 1, 9, 1))
    (source,) = caught.value.args
    return onnx.load_model_from_string(source)


def test_the_vision_session_opens_a_graph_that_holds_the_scales(tmp_path, monkeypatch):
    """Wrong if the graph still has the export's constants when a session
    opens it. A replacement handed to the session next to the graph is not
    enough: ONNX Runtime ignored it on CUDA, and on the CPU before 1.28."""
    want = runtime.channel_attention_scales((1, 1, 9, 1))
    path = tmp_path / "vision_encoder.onnx"

    graph = _open_vision_graph(path, monkeypatch, want).graph

    got = {t.name: numpy_helper.to_array(t) for t in graph.initializer}
    assert got == {name: np.float16(scale) for name, scale in want.items()}
    assert {value.dtype for value in got.values()} == {np.dtype(np.float16)}


@pytest.mark.parametrize(
    "providers, element, casts",
    [
        (CUDA, TensorProto.FLOAT16, 0),
        (CPU, TensorProto.FLOAT, 12),
        (
            [("CoreMLExecutionProvider", {}), "CPUExecutionProvider"],
            TensorProto.FLOAT,
            12,
        ),
    ],
    ids=["cuda", "cpu", "coreml"],
)
def test_only_cuda_computes_in_float16(
    tmp_path, monkeypatch, providers, element, casts
):
    """ONNX Runtime's CPU provider can compute few operators in float16, and
    CoreML gives it the ones it does not take."""
    names = runtime.channel_attention_scales((1, 1, 9, 1))
    path = tmp_path / "vision_encoder.onnx"

    graph = _open_vision_graph(path, monkeypatch, names, providers).graph

    assert graph.output[0].type.tensor_type.elem_type == element
    assert [node.op_type for node in graph.node].count("Cast") == casts


def test_coreml_compiles_each_vision_encoder_under_its_own_key(tmp_path, monkeypatch):
    """CoreML keys its cache of compiled models on the input and output names
    of a graph opened from memory, and those are the same for both sizes."""
    names = runtime.channel_attention_scales((1, 1, 9, 1))
    keys = []
    for variant in ("base", "large-ft"):
        path = tmp_path / f"{variant}.onnx"
        model = _open_vision_graph(path, monkeypatch, names)
        (entry,) = model.metadata_props
        assert entry.key == "COREML_CACHE_KEY"
        assert entry.value.isalnum() and len(entry.value) < 64
        keys.append(entry.value)
        monkeypatch.undo()

    assert keys[0] != keys[1]


def test_a_vision_graph_without_one_of_the_scales_is_refused(tmp_path, monkeypatch):
    """A new export that names a constant differently must not load: its
    captions would read well and be wrong."""
    first, *rest = runtime.channel_attention_scales((1, 1, 9, 1))

    with pytest.raises(ValueError, match=first):
        _open_vision_graph(tmp_path / "vision_encoder.onnx", monkeypatch, rest)


PAST = [
    f"past_key_values.0.{side}.{part}"
    for side in ("decoder", "encoder")
    for part in ("key", "value")
]
DECODER_OUTPUTS = [
    "logits",
    *(name.replace("past_key_values.", "present.") for name in PAST),
]


def _float16_decoder() -> onnx.ModelProto:
    """A decoder of one layer with no weights, wrong in the way the published
    float16 file is: both branches make ``graph_output_cast_N`` and still
    declare ``logits`` and the others as their outputs.

    A row's cache is the list of the embeddings it was fed, and its logits are
    the last of them. Its fixed keys and values are the picture's."""
    made = [f"graph_output_cast_{i}" for i in range(len(DECODER_OUTPUTS))]

    def branch(name: str, fixed: list) -> onnx.GraphProto:
        nodes = [
            helper.make_node("Unsqueeze", ["inputs_embeds.16", "one"], ["token"]),
            helper.make_node("Concat", [f"{PAST[0]}.16", "token"], [made[1]], axis=2),
            helper.make_node("Concat", [f"{PAST[1]}.16", "token"], [made[2]], axis=2),
            helper.make_node("Squeeze", [made[1], "one"], [made[0]]),
            *fixed,
        ]
        outputs = [
            helper.make_tensor_value_info(output, TensorProto.FLOAT, None)
            for output in DECODER_OUTPUTS
        ]
        return helper.make_graph(nodes, name, [], outputs)

    first = [
        helper.make_node("Unsqueeze", ["encoder_hidden_states.16", "one"], [output])
        for output in made[3:]
    ]
    cached = [
        helper.make_node("Identity", [f"{name}.16"], [output])
        for name, output in zip(PAST[2:], made[3:])
    ]
    floats = {
        "inputs_embeds": ["rows", "new", 2],
        "encoder_hidden_states": ["rows", "picture", 2],
        **{name: ["rows", 1, f"{name}.length", 2] for name in PAST},
    }
    graph = helper.make_graph(
        [
            *(
                helper.make_node("Cast", [n], [f"{n}.16"], to=TensorProto.FLOAT16)
                for n in floats
            ),
            helper.make_node(
                "If",
                ["use_cache_branch"],
                made,
                then_branch=branch("cached", cached),
                else_branch=branch("first", first),
            ),
            *(
                helper.make_node("Cast", [name], [output], to=TensorProto.FLOAT)
                for name, output in zip(made, DECODER_OUTPUTS)
            ),
        ],
        "decoder",
        [
            *(
                helper.make_tensor_value_info(name, TensorProto.FLOAT, shape)
                for name, shape in floats.items()
            ),
            helper.make_tensor_value_info(
                "encoder_attention_mask", TensorProto.INT64, ["rows", "picture"]
            ),
            helper.make_tensor_value_info("use_cache_branch", TensorProto.BOOL, [1]),
        ],
        [
            helper.make_tensor_value_info(output, TensorProto.FLOAT, None)
            for output in DECODER_OUTPUTS
        ],
        [numpy_helper.from_array(np.array([1]), "one")],
    )
    return helper.make_model(
        graph, ir_version=8, opset_imports=[helper.make_opsetid("", 14)]
    )


def test_the_published_decoder_opens_once_its_outputs_are_corrected(tmp_path):
    """Wrong if ONNX Runtime still refuses the file, or if a branch hands out
    its results in another order than the graph lists them."""
    path = tmp_path / "decoder.onnx"
    onnx.save(_float16_decoder(), path)
    with pytest.raises(Exception, match="outer scope value"):
        ort.InferenceSession(str(path), providers=CPU)

    model = runtime.corrected_decoder(str(path))
    # In float16, as CUDA gets it, then in float32, as it runs elsewhere.
    ort.InferenceSession(model.SerializeToString(), providers=CPU)
    model = run_in_float32(model)
    session = ort.InferenceSession(model.SerializeToString(), providers=CPU)

    empty = np.zeros((1, 1, 0, 2), np.float32)
    token = np.array([[[3, 4]]], np.float32)
    picture = np.array([[[5, 6], [7, 8]]], np.float32)
    logits, key, _, fixed, _ = session.run(
        None,
        {
            **dict.fromkeys(PAST, empty),
            "inputs_embeds": token,
            "encoder_hidden_states": picture,
            "encoder_attention_mask": np.ones((1, 2), np.int64),
            "use_cache_branch": np.array([False]),
            "cache_order": np.arange(1),
        },
    )
    assert np.array_equal(logits, token)
    assert np.array_equal(key, token[None])
    assert np.array_equal(fixed, picture[None])


def _name_the_outputs(choice: onnx.NodeProto) -> None:
    for attribute in choice.attribute:
        for output, name in zip(attribute.g.output, choice.output):
            output.name = name


def _swap_two_outputs(choice: onnx.NodeProto) -> None:
    choice.output[1], choice.output[2] = choice.output[2], choice.output[1]


def _make_another_output(choice: onnx.NodeProto) -> None:
    choice.attribute[0].g.node[1].output[0] = "other"


def _read_the_cache_in_a_branch(choice: onnx.NodeProto) -> None:
    choice.attribute[0].g.node[1].input[0] = PAST[0]


@pytest.mark.parametrize(
    "change",
    [
        _name_the_outputs,
        _swap_two_outputs,
        _make_another_output,
        _read_the_cache_in_a_branch,
    ],
)
def test_a_decoder_that_is_wrong_in_another_way_is_refused(tmp_path, change):
    """A new export must be looked at. Changed blindly, it could open and hand
    out keys as values, or mix the cache of two beams."""
    model = _float16_decoder()
    (choice,) = (node for node in model.graph.node if node.op_type == "If")
    change(choice)
    path = tmp_path / "decoder.onnx"
    onnx.save(model, path)

    with pytest.raises(ValueError, match="is not the Florence-2 decoder"):
        runtime.corrected_decoder(str(path))


def test_a_decoder_whose_cache_has_another_name_is_refused(tmp_path):
    """Its rows would not be put in order, so a beam would go on from the words
    of another one."""
    model = _float16_decoder()
    for value in model.graph.input:
        value.name = value.name.replace(".decoder.", ".self.")
    path = tmp_path / "decoder.onnx"
    onnx.save(model, path)

    with pytest.raises(ValueError, match="does not read its cache"):
        runtime.corrected_decoder(str(path))


def test_preprocessing_is_a_square_bicubic_resize_then_imagenet_normalising():
    image = Image.new("RGB", (300, 100), (255, 0, 128))
    array = runtime.preprocess_image(image)
    assert array.shape == (3, 768, 768) and array.dtype == np.float32
    want = (np.array([1.0, 0.0, 128 / 255]) - runtime.IMAGE_MEAN) / runtime.IMAGE_STD
    assert np.abs(array[:, 384, 384] - want).max() < 1e-5


def _base_model(providers: list):
    spec = FLORENCE_MODEL_VARIANTS[DEFAULT_FLORENCE_VARIANT]
    paths = hub_files_local_first(
        spec["model"], list(runtime.ONNX_FILES), spec["revision"]
    )
    return runtime.Florence2Onnx(paths, providers, spec["stage_depths"])


@pytest.fixture(scope="module")
def base_model():
    return _base_model(["CPUExecutionProvider"])


@pytest.fixture(scope="module")
def cuda_model():
    """The base model on an NVIDIA card, opened the way the app opens it."""
    providers = onnx_execution_providers("cuda", ort.get_available_providers())
    if providers[0][0] != "CUDAExecutionProvider":
        pytest.skip("this ONNX Runtime has no CUDA provider")
    model = _base_model(providers)
    if model._vision.get_providers()[0] != "CUDAExecutionProvider":
        pytest.skip("ONNX Runtime could not open a session on the card")
    return model


@pytest.mark.parametrize(
    "providers, lean",
    [
        (["CPUExecutionProvider"], True),
        ([("CUDAExecutionProvider", {}), "CPUExecutionProvider"], False),
        ([("CoreMLExecutionProvider", {}), "CPUExecutionProvider"], False),
    ],
    ids=["cpu", "cuda", "coreml"],
)
def test_cpu_sessions_run_without_the_arena_and_the_memory_pattern(providers, lean):
    """Both kept memory for every shape the decoder saw: 9.5 GB for eight
    pictures on the base model, against 4.3 GB without them."""
    options = runtime._session_options(ort, providers)

    assert options.enable_cpu_mem_arena is not lean
    assert options.enable_mem_pattern is not lean


def test_the_weights_stay_out_of_the_arena_on_a_card():
    """The arena grows in doubling blocks: 180 MB more was taken, unused."""
    options = runtime._session_options(ort, CUDA)

    key = "session.use_device_allocator_for_initializers"
    assert options.get_session_config_entry(key) == "1"


@pytest.mark.parametrize(
    "providers, fixed_order", [(CPU, False), (CUDA, True)], ids=["cpu", "cuda"]
)
def test_a_card_adds_in_a_fixed_order(providers, fixed_order):
    """Without the option, 3 of 25 answers of the base model changed from run
    to run on an NVIDIA card."""
    options = runtime._session_options(ort, providers)

    assert options.use_deterministic_compute is fixed_order


def test_every_session_of_a_cpu_model_is_lean(base_model):
    sessions = [
        base_model._vision,
        base_model._embed,
        base_model._encoder,
        base_model._decoder,
    ]
    for session in sessions:
        options = session.get_session_options()
        assert options.enable_cpu_mem_arena is False
        assert options.enable_mem_pattern is False


def _close_enough(got, want, size: tuple[int, int]) -> bool:
    """Boxes may move by two of Florence's 1000 location bins.

    torch's preprocessing resized with torchvision and this one with Pillow;
    the two differ by up to two levels on a few pixels.
    """
    if not isinstance(want, (list, dict)):
        return got == want
    if isinstance(want, dict):
        return got.keys() == want.keys() and all(
            _close_enough(got[k], want[k], size) for k in want
        )
    if len(got) != len(want):
        return False
    if want and all(isinstance(v, (int, float)) for v in want):
        tolerance = [2 * size[i % 2] / 1000 + 1 for i in range(len(want))]
        return all(abs(g - w) <= t for g, w, t in zip(got, want, tolerance))
    return all(_close_enough(g, w, size) for g, w in zip(got, want))


@pytest.mark.parametrize(
    "variant, image, task", GENERATED, ids=[t.strip("<>") for *_, t in GENERATED]
)
def test_generation_matches_torch(base_model, variant, image, task):
    """Wrong if a caption, label or text line differs from torch's, or a box
    is more than two location bins away."""
    _check_generation(base_model, variant, image, task)


@pytest.mark.parametrize("name", ["_vision", "_encoder", "_decoder"])
def test_a_session_lets_go_of_the_graph_it_opened(base_model, name):
    """Wrong if the graph handed to ONNX Runtime stays in RAM next to ONNX
    Runtime's own copy, 0.5 GB for Base and 1.5 GB for Large in all."""
    session = getattr(base_model, name)
    assert [v for v in vars(session).values() if isinstance(v, bytes)] == []


def test_no_session_repeats_a_failed_run_on_the_cpu_by_itself(base_model):
    """ONNX Runtime's Python class would, and only print that. The service has
    to see the failure to log it and to move the whole model."""
    for name in ("_vision", "_embed", "_encoder", "_decoder"):
        assert getattr(base_model, name)._enable_fallback is False, name


class _Binding:
    """One run of the stand-in session: what it was given and has to make."""

    def __init__(self):
        self.inputs, self.outputs, self.options = {}, {}, None

    def bind_cpu_input(self, name, value) -> None:
        self.inputs[name] = value

    bind_ortvalue_input = bind_cpu_input

    def bind_output(self, name, device) -> None:
        self.outputs[name] = device

    def clear_binding_inputs(self) -> None:
        """Keeps them: the tests read what each run was given."""

    def get_outputs(self) -> list:
        rows = len(self.inputs["inputs_embeds"])
        made = np.zeros((rows, 1, 40), np.float32)
        return [ort.OrtValue.ortvalue_from_numpy(made) for _ in self.outputs]


class _Session:
    """Stands in for an ONNX Runtime session, on the providers asked for."""

    def __init__(self, _model, sess_options, providers):
        self.asked = providers
        self.runs = []

    def run(self, _names, feeds) -> list:
        return [np.zeros((*feeds["input_ids"].shape, 2), np.float32)]

    def io_binding(self) -> _Binding:
        return _Binding()

    def run_with_iobinding(self, binding, options) -> None:
        binding.options = options
        self.runs.append(binding)

    def get_providers(self) -> list[str]:
        return [p if isinstance(p, str) else p[0] for p in self.asked]

    def get_inputs(self) -> list:
        return [SimpleNamespace(name=name, shape=["rows", 1, 0, 2]) for name in PAST]

    def disable_fallback(self) -> None:
        pass


def _small_model(folder: Path, providers: list) -> runtime.Florence2Onnx:
    """The runtime around graphs of a few nodes, in place of the real files."""
    scales = runtime.channel_attention_scales((1, 1, 9, 1))
    vision = helper.make_graph(
        [helper.make_node("Sum", list(scales), ["out"])],
        "vision",
        [],
        [helper.make_tensor_value_info("out", TensorProto.FLOAT16, [])],
        [numpy_helper.from_array(np.array(0, np.float16), name) for name in scales],
    )
    # Token t is embedded as [t, 10 t].
    table = np.arange(40, dtype=np.float32)[:, None] * np.float32([1, 10])
    embed = helper.make_graph(
        [helper.make_node("Gather", ["table", "input_ids"], ["inputs_embeds"])],
        "embed",
        [helper.make_tensor_value_info("input_ids", TensorProto.INT64, ["r", "n"])],
        [helper.make_tensor_value_info("inputs_embeds", TensorProto.FLOAT, None)],
        [numpy_helper.from_array(table, "table")],
    )
    encoder = helper.make_graph(
        [helper.make_node("Identity", ["inputs_embeds"], ["last_hidden_state"])],
        "encoder",
        [helper.make_tensor_value_info("inputs_embeds", TensorProto.FLOAT, None)],
        [helper.make_tensor_value_info("last_hidden_state", TensorProto.FLOAT, None)],
    )
    paths = []
    for graph in (vision, embed, encoder):
        paths.append(str(folder / f"{graph.name}.onnx"))
        model = helper.make_model(
            graph, ir_version=8, opset_imports=[helper.make_opsetid("", 14)]
        )
        onnx.save(model, paths[-1])
    paths.append(str(folder / "decoder.onnx"))
    onnx.save(_float16_decoder(), paths[-1])
    paths.append(str(folder / "tokenizer.json"))
    Tokenizer(WordLevel({"<unk>": 0}, unk_token="<unk>")).save(paths[-1])
    return runtime.Florence2Onnx(paths, providers, (1, 1, 9, 1))


def test_only_the_encoders_grow_their_arena_by_exact_blocks(tmp_path, monkeypatch):
    """The decoder's cache is a little larger at every step, so exact blocks
    never fit again and one long answer fills a 4 GB card. The token table is
    one lookup and stays off the card."""
    monkeypatch.setattr(ort, "InferenceSession", _Session)
    given = {"gpu_mem_limit": 7}

    model = _small_model(tmp_path, [("CUDAExecutionProvider", given), *CPU])

    exact = {**given, "arena_extend_strategy": "kSameAsRequested"}
    assert model._vision.asked == [("CUDAExecutionProvider", exact), *CPU]
    assert model._embed.asked == CPU
    assert model._encoder.asked == [("CUDAExecutionProvider", exact), *CPU]
    assert model._decoder.asked == [("CUDAExecutionProvider", given), *CPU]


def _encoded(rows: int, length: int) -> runtime._Encoded:
    """What the decoder of a small model reads: every number is different."""
    hidden = np.arange(rows * length * 2, dtype=np.float32).reshape(rows, length, 2)
    return runtime._Encoded(hidden=hidden, mask=np.ones((rows, length), np.int64))


def test_the_cache_stays_on_the_card(tmp_path, monkeypatch):
    """Copied to memory and back at every token, it was most of the time and
    the memory of a long answer. The picture is read at the first token only.
    Each run hands its workspace back. The last one is as small as can be: it
    is there to hand back the cache."""
    monkeypatch.setattr(ort, "InferenceSession", _Session)
    model = _small_model(tmp_path, CUDA)
    monkeypatch.setattr(model, "_encode", lambda images, prompt: _encoded(2, 4))

    model.generate([Image.new("RGB", (8, 8))] * 2, "<OD>", max_new_tokens=3)

    runs = model._decoder.runs
    first, second, third, _last = runs
    cache = dict.fromkeys(DECODER_OUTPUTS[1:], "cuda")
    assert first.outputs == {"logits": "cpu", **cache}
    assert second.outputs == {name: first.outputs[name] for name in DECODER_OUTPUTS[:3]}
    assert third.outputs == second.outputs
    pictures = [run.inputs["encoder_hidden_states"].shape for run in runs]
    assert pictures == [(2, 4, 2), (2, 0, 2), (2, 0, 2), (1, 1, 2)]
    key = "memory.enable_memory_arena_shrinkage"
    assert [run.options.get_run_config_entry(key) for run in runs] == ["gpu:0"] * 4


def test_a_step_goes_on_from_the_rows_it_is_given(tmp_path):
    """Wrong if a beam goes on from the words of another one."""
    model = _small_model(tmp_path, CPU)
    encoded = _encoded(2, 3)

    _, past = model._step(encoded, np.array([3, 4]), None, np.arange(2))
    logits, past = model._step(encoded, np.array([5, 6]), past, np.array([1, 0]))

    assert past[PAST[0]].numpy()[:, 0, :, 0].tolist() == [[4, 5], [3, 6]]
    assert logits.tolist() == [[5, 50], [6, 60]]
    assert np.array_equal(past[PAST[2]].numpy()[:, 0], encoded.hidden)


def test_a_finished_step_lets_go_of_what_it_was_given(tmp_path, monkeypatch):
    """The new cache keeps its run alive. A run that still has its inputs keeps
    the cache of the step before as well: 300 MB more for a page of text."""
    model = _small_model(tmp_path, CPU)
    runs, new_run = [], model._decoder.io_binding
    monkeypatch.setattr(
        model._decoder, "io_binding", lambda: runs.append(new_run()) or runs[-1]
    )

    model._step(_encoded(1, 3), np.array([3]), None, np.arange(1))

    with pytest.raises(RuntimeError, match="Missing Input"):
        model._decoder.run_with_iobinding(runs[0])


def test_a_failed_decoder_run_raises_an_error_the_service_knows(tmp_path):
    """It moves the model to the CPU for ONNX Runtime's own errors. ONNX Runtime
    raises a plain RuntimeError from a run with bound inputs."""
    model = _small_model(tmp_path, CPU)
    encoded = _encoded(1, 3)
    _, past = model._step(encoded, np.array([3]), None, np.arange(1))

    with pytest.raises(onnx_run_failures(), match="Gather"):
        model._step(encoded, np.array([4]), past, np.array([7]))


def test_the_vision_encoder_gets_one_picture_at_a_time(base_model, monkeypatch):
    """On an NVIDIA card each further picture in a run needs 950 MB more."""
    sizes = []

    class Vision:
        def run(self, names, feeds, options):
            sizes.append(len(feeds["pixel_values"]))
            return vision.run(names, feeds, options)

    vision = base_model._vision
    monkeypatch.setattr(base_model, "_vision", Vision())
    images = [Image.new("RGB", (64, 64), colour) for colour in ("red", "blue")]
    encoded = base_model._encode(images, runtime.construct_prompt("<OD>"))

    assert sizes == [1, 1]
    assert len(encoded.hidden) == 2


def test_the_fixed_keys_and_values_are_handed_over_once(base_model):
    """The picture's keys and values never change, and they are the larger part
    of the cache. Copied to the card again at every token, they cost time."""
    encoded = base_model._encode(
        [Image.new("RGB", (64, 64))], runtime.construct_prompt("<OD>")
    )
    _, first = base_model._step(encoded, np.array([2]), None, np.arange(1))
    _, second = base_model._step(encoded, np.array([0]), first, np.arange(1))

    fixed = [name for name in first if ".encoder." in name]
    assert fixed and all(isinstance(first[name], ort.OrtValue) for name in fixed)
    assert all(second[name] is first[name] for name in fixed)


@pytest.mark.parametrize(
    "variant, image, task", GENERATED, ids=[t.strip("<>") for *_, t in GENERATED]
)
def test_generation_on_cuda_matches_torch(cuda_model, variant, image, task):
    """The same answers on an NVIDIA card. CI has none, so it skips this."""
    _check_generation(cuda_model, variant, image, task)


def _check_generation(model, variant: str, image: str, task: str) -> None:
    case = _case(variant, image, task)
    original = Image.open(_image_path(image)).convert("RGB")
    fed = _resize_to_max_dim(original, case["max_dim"])
    (text,) = model.generate(
        [fed],
        case["prompt"],
        max_new_tokens=case["max_new_tokens"],
        num_beams=case["num_beams"],
    )
    parsed = runtime.post_process_generation(text, task, original.size)
    assert _close_enough(
        json.loads(json.dumps(parsed)), case["parsed"], original.size
    ), f"got {text!r}\nwant {case['text']!r}"


@pytest.mark.parametrize("num_beams", [1, 3])
def test_a_batch_generates_what_single_pictures_do(base_model, num_beams):
    """Two pictures at once give each the answer it gets alone, including
    the one that finishes first and is padded while the other runs on."""
    names = [
        "13eec95b-8635-45c2-8a2d-4d44d23dafef.png",  # three boxes
        "florence2_text_sign.png",  # one box, done first
    ]
    images = [
        _resize_to_max_dim(Image.open(_image_path(n)).convert("RGB"), 1024)
        for n in names
    ]
    batch = base_model.generate(
        images, "<OD>", max_new_tokens=1024, num_beams=num_beams
    )
    alone = [
        base_model.generate([image], "<OD>", max_new_tokens=1024, num_beams=num_beams)[
            0
        ]
        for image in images
    ]
    assert "<pad>" in batch[1], "the short answer was not padded"
    assert [t.replace("<pad>", "") for t in batch] == alone


def test_a_prompt_too_long_for_the_encoder_is_refused_by_name(base_model):
    """577 picture tokens and the prompt share 1024 positions. One token
    over raises a plain ValueError before any graph runs, not an ONNX
    Runtime error that could read as a device failure."""
    image = Image.new("RGB", (32, 32))

    def prompt(words: int) -> str:
        return runtime.construct_prompt(
            "<OPEN_VOCABULARY_DETECTION>" + " ".join(["dog"] * words)
        )

    assert len(base_model._tokenizer.encode(prompt(439)).ids) == 447
    base_model.generate([image], prompt(439), max_new_tokens=2)
    with pytest.raises(ValueError, match="448 tokens; at most 447"):
        base_model.generate([image], prompt(440), max_new_tokens=2)


def test_detection_labels_keep_only_ascii():
    """The processor dropped non-ASCII characters from box labels (not from
    text read off the picture)."""
    parsed = runtime.post_process_generation(
        "</s><s>café<loc_0><loc_0><loc_999><loc_999></s>", "<OD>", (1000, 1000)
    )
    assert parsed["<OD>"]["labels"] == ["caf"]


_FILLER_TOKENS = range(6, 40)


def _markov_model(table: dict[int | tuple, dict[int, float]]):
    """A Florence2Onnx whose decoder picks the next token from the last one, or
    from all the tokens in its cache if *table* has them. *table* gives the
    probability of each next token. What a row leaves over is spread over
    filler tokens that lead nowhere: from them every one of the 40 tokens is
    equally likely."""
    model = object.__new__(runtime.Florence2Onnx)
    vocab = 40

    def step(_encoded, tokens, past, order):
        logits = np.zeros((len(tokens), vocab), dtype=np.float32)
        past = past or [()] * len(tokens)
        past = [(*past[row], int(token)) for row, token in zip(order, tokens)]
        for row, history in enumerate(past):
            probs = table.get(history, table.get(history[-1]))
            if probs is None:
                continue
            rest = max(1.0 - sum(probs.values()), 1e-12) / len(_FILLER_TOKENS)
            logits[row, :] = -60.0
            logits[row, list(_FILLER_TOKENS)] = np.log(rest)
            for nxt, prob in probs.items():
                logits[row, nxt] = np.log(prob)
        return logits, past

    model._step = step
    return model


@pytest.mark.parametrize(
    "p_short, p_long, winner",
    [
        # sum logs -0.60 / 2 = -0.300 against -0.85 / 3 = -0.283: the long
        # answer wins. Divided by one more, the short one would.
        (np.exp(-0.60), np.exp(-0.85), [2, 0, 3, 2]),
        # -0.50 / 2 = -0.250 against -0.85 / 3 = -0.283: the short answer
        # wins. Divided by one less, the long one would.
        (np.exp(-0.50), np.exp(-0.85), [2, 0, 2]),
    ],
)
def test_beam_search_divides_by_the_generated_length(p_short, p_long, winner):
    """A finished answer scores its summed log probability over its length,
    end token included, as transformers does: "0 </s>" has length 2 and
    "0 3 </s>" length 3."""
    table = {0: {2: p_short, 3: p_long}, 3: {2: 1.0}}
    encoded = runtime._Encoded(
        hidden=np.zeros((1, 1, 1), np.float32), mask=np.ones((1, 1), np.int64)
    )
    sequences = _markov_model(table)._beam_search(
        encoded, max_new_tokens=6, num_beams=2
    )
    assert sequences[0].tolist() == winner


def test_a_beam_goes_on_from_the_cache_of_the_beam_it_came_from():
    """The beam "0 3" leads at first and "0 4 5" after it, so they trade places.
    Wrong if a beam is then continued from the cache of the other one."""
    table = {
        0: {3: 0.6, 4: 0.4},
        3: {5: 0.3},
        4: {5: 0.9},
        (2, 0, 4, 5): {2: 1.0},
        (2, 0, 3, 5): {3: 1.0},
    }

    sequences = _markov_model(table)._beam_search(
        _encoded(1, 1), max_new_tokens=6, num_beams=2
    )

    assert sequences[0].tolist() == [2, 0, 4, 5, 2]
