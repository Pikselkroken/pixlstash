"""Florence-2 on ONNX Runtime: preprocessing, generation and parsing.

The weights are the ``onnx-community`` exports of Microsoft's Florence-2
checkpoints, split into four graphs: the vision encoder, the token embedding,
the text encoder and the decoder (with and without a key/value cache, merged
into one file). They hold the weights in float16, as Microsoft published them.
CUDA runs them so; every other provider gets a graph that computes in float32.

Everything ``transformers`` did around them is here, step for step: the prompt
each task token stands for, the 768 x 768 bicubic resize, greedy and beam
search with the checkpoint's own generation settings, and the parsing of
``<loc_N>`` tokens into boxes. ``tests/regression/`` holds the token ids the
torch version generated, and the tests check against them.

Nothing here imports torch. onnxruntime and tokenizers are imported when a
model is loaded, not when the module is.
"""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

import numpy as np
from PIL import Image

from pixlstash.utils.accelerator import (
    coreml_session_arguments,
    exact_arena_growth,
    on_cuda,
    runs_on_cpu,
    shrink_after_run,
)

if TYPE_CHECKING:
    import onnx

logger = logging.getLogger(__name__)

#: The files one variant needs, in the order :class:`Florence2Onnx` takes them.
#: CI's model cache is keyed on ``florence2.py``, where the revisions are, not
#: on this file: a change here must come with a revision bump or a new key in
#: ``.github/actions/model-cache/action.yml``.
ONNX_FILES = (
    "onnx/vision_encoder_fp16.onnx",
    "onnx/embed_tokens_fp16.onnx",
    "onnx/encoder_model_fp16.onnx",
    "onnx/decoder_model_merged_fp16.onnx",
    "tokenizer.json",
)

IMAGE_SIZE = 768
# DaViT halves the token grid at each stage after a stride-4 stem: 192, 96, 48
# and 24 tokens a side for a 768-pixel picture.
_STEM_STRIDE = 4
IMAGE_MEAN = np.array([0.485, 0.456, 0.406], dtype=np.float32)
IMAGE_STD = np.array([0.229, 0.224, 0.225], dtype=np.float32)
RESCALE_FACTOR = 0.00392156862745098

# The text encoder's learned position table: picture tokens and prompt tokens
# together must fit in it. A 768-pixel picture takes 577 of them.
MAX_ENCODER_POSITIONS = 1024

# The checkpoint's generation_config.json, which generate() applied on top of
# the arguments the plugin passed.
BOS_TOKEN_ID = 0
PAD_TOKEN_ID = 1
EOS_TOKEN_ID = 2
DECODER_START_TOKEN_ID = 2
NO_REPEAT_NGRAM_SIZE = 3
LENGTH_PENALTY = 1.0

# The processor's preprocessor_config.json: the prompt each task token stands
# for, and how each task's answer is parsed.
TASK_PROMPTS_WITHOUT_INPUTS = {
    "<OCR>": "What is the text in the image?",
    "<OCR_WITH_REGION>": "What is the text in the image, with regions?",
    "<CAPTION>": "What does the image describe?",
    "<DETAILED_CAPTION>": "Describe in detail what is shown in the image.",
    "<MORE_DETAILED_CAPTION>": "Describe with a paragraph what is shown in the image.",
    "<OD>": "Locate the objects with category name in the image.",
    "<DENSE_REGION_CAPTION>": "Locate the objects in the image, with their descriptions.",
    "<REGION_PROPOSAL>": "Locate the region proposals in the image.",
}
TASK_PROMPTS_WITH_INPUT = {
    "<CAPTION_TO_PHRASE_GROUNDING>": "Locate the phrases in the caption: {input}",
    "<REFERRING_EXPRESSION_SEGMENTATION>": "Locate {input} in the image with mask",
    "<REGION_TO_SEGMENTATION>": "What is the polygon mask of region {input}",
    "<OPEN_VOCABULARY_DETECTION>": "Locate {input} in the image.",
    "<REGION_TO_CATEGORY>": "What is the region {input}?",
    "<REGION_TO_DESCRIPTION>": "What does the region {input} describe?",
    "<REGION_TO_OCR>": "What text is in the region {input}?",
}
ANSWER_TYPES = {
    "<OCR>": "pure_text",
    "<OCR_WITH_REGION>": "ocr",
    "<CAPTION>": "pure_text",
    "<DETAILED_CAPTION>": "pure_text",
    "<MORE_DETAILED_CAPTION>": "pure_text",
    "<OD>": "description_with_bboxes",
    "<DENSE_REGION_CAPTION>": "description_with_bboxes",
    "<OPEN_VOCABULARY_DETECTION>": "description_with_bboxes_or_polygons",
    "<REGION_PROPOSAL>": "bboxes",
}

_QUANTIZE_BINS = 1000
_OCR_PATTERN = re.compile(
    r"(.+?)<loc_(\d+)><loc_(\d+)><loc_(\d+)><loc_(\d+)>"
    r"<loc_(\d+)><loc_(\d+)><loc_(\d+)><loc_(\d+)>"
)
_PHRASE_PATTERN = re.compile(r"([^<]+(?:<loc_\d+>){4,})")
_EMPTY_PHRASE_PATTERN = re.compile(r"(?:(?:<loc_\d+>){4,})")
_PHRASE_TEXT_PATTERN = re.compile(
    r"^\s*(.*?)(?=<od>|</od>|<box>|</box>|<bbox>|</bbox>|<loc_)"
)
_BOX_PATTERN = re.compile(r"<loc_(\d+)><loc_(\d+)><loc_(\d+)><loc_(\d+)>")
_SPECIAL_TEXT = ("<s>", "</s>", "<pad>")


def channel_attention_scales(stage_depths: tuple[int, ...]) -> dict[str, float]:
    """The vision encoder constants the ``onnx-community`` exports get wrong.

    DaViT's channel attention scales by ``1 / sqrt(tokens)``. The export fixed
    that as a constant for the 224 x 224 image it was traced with (1/56 in the
    first stage), but the model always sees 768 x 768 pictures (1/192). With
    the export's constant every caption, box and text read differs from
    Microsoft's model. :func:`corrected_vision_encoder` writes the right ones.

    Args:
        stage_depths: Blocks per DaViT stage, ``(1, 1, 9, 1)`` for both
            Florence-2 sizes.

    Returns:
        ``{initializer name: scale}`` for every channel-attention block.
    """
    side = IMAGE_SIZE // _STEM_STRIDE
    scales = {}
    for stage, depth in enumerate(stage_depths):
        for block in range(depth):
            name = (
                f"/blocks.{stage}/blocks.{stage}.{block}/channel_block/"
                "channel_attn/fn/Constant_6_output_0"
            )
            scales[name] = 1.0 / (side >> stage)
    return scales


def construct_prompt(text: str) -> str:
    """Return the sentence the model was trained on for a task token.

    ``"<OD>"`` becomes ``"Locate the objects with category name in the
    image."``; ``"<OPEN_VOCABULARY_DETECTION>dog"`` becomes ``"Locate dog in
    the image."``. Anything else is passed through, as the processor did.

    Raises:
        ValueError: A task token that takes no input was given some.
    """
    for task_token, task_prompt in TASK_PROMPTS_WITHOUT_INPUTS.items():
        if task_token in text:
            if text != task_token:
                raise ValueError(
                    f"Task token {task_token} should be the only content in the prompt."
                )
            return task_prompt
    for task_token, task_prompt in TASK_PROMPTS_WITH_INPUT.items():
        if task_token in text:
            return task_prompt.format(input=text.replace(task_token, "").strip())
    return text


def corrected_vision_encoder(
    path: str, stage_depths: tuple[int, ...]
) -> onnx.ModelProto:
    """The vision encoder at *path* with the right channel-attention scales.

    The constants are changed in the graph, before ONNX Runtime sees it. Its
    own way to replace one, ``SessionOptions.add_initializer``, does not hold
    on every provider and version, and says little or nothing when it fails:

    * before 1.28 the optimizer has already copied the constant into another
      node by the time a replacement is looked up;
    * CUDA drops a replacement that is not in the card's own memory;
    * CoreML and MIGraphX compile the constants that the graph holds.

    The file on disk is not touched, so the shared download cache keeps the
    bytes HuggingFace published.

    Args:
        path: The export's vision encoder.
        stage_depths: As for :func:`channel_attention_scales`.

    Returns:
        The graph and its weights.

    Raises:
        ValueError: The graph lacks one of the constants. Without it every
            caption would read well and be wrong, so the model must not load.
    """
    # Local imports: see backend_architecture §3, "ML import discipline".
    import onnx
    from onnx import helper, numpy_helper

    from pixlstash.inference.graphs.builder import FixedShapeSessions, set_metadata

    scales = channel_attention_scales(stage_depths)
    # CoreML's cache of compiled models needs a key for a graph opened from
    # memory (see FixedShapeSessions). The path holds the pinned revision.
    key = hashlib.sha256(repr((path, scales)).encode()).hexdigest()[:32]
    model = onnx.load(path)
    for tensor in model.graph.initializer:
        scale = scales.pop(tensor.name, None)
        if scale is not None:
            dtype = helper.tensor_dtype_to_np_dtype(tensor.data_type)
            value = np.array(scale, dtype=dtype)
            tensor.CopyFrom(numpy_helper.from_array(value, tensor.name))
    if scales:
        raise ValueError(
            f"{path} is not the Florence-2 vision encoder this version knows: "
            f"it has no constant {', '.join(scales)}"
        )
    set_metadata(model, FixedShapeSessions.CACHE_KEY, key)
    return model


def corrected_decoder(path: str) -> onnx.ModelProto:
    """The decoder at *path*, made to open and to reorder its own cache.

    The graph is one ``If``: a branch for the first token and one that reads
    the cache. The tool that turned the export into float16 gave what both
    branches make a new name, and left the old names in their lists of
    outputs. ONNX Runtime does not open such a file: "Subgraph output (logits)
    is an outer scope value being returned directly". The ``If`` node lists the
    new names in the same order, so they are copied from there.

    Beam search needs the cache of the last step in another order of rows. A
    new input, ``cache_order``, holds the row to take for each new row, and
    the graph takes them before it does anything else. So the cache never has
    to leave the card.

    Args:
        path: The export's merged decoder.

    Returns:
        The graph and its weights.

    Raises:
        ValueError: The file is not wrong in exactly this way, or an input of
            the cache is not read in exactly one place. A new export needs a
            look before anything in it is changed.
    """
    # Local imports: see backend_architecture §3, "ML import discipline".
    import onnx
    from onnx import helper

    model = onnx.load(path)
    names = [output.name for output in model.graph.output]
    choices = [node for node in model.graph.node if node.op_type == "If"]
    branches = [attribute.g for node in choices for attribute in node.attribute]
    made = [name for node in choices for name in node.output]
    casts = {n.input[0]: n.output[0] for n in model.graph.node if n.op_type == "Cast"}
    cache = [value.name for value in model.graph.input if ".decoder." in value.name]
    nodes = [*model.graph.node, *(node for branch in branches for node in branch.node)]
    readers = [node for node in nodes if {*cache} & {*node.input}]
    if (
        len(branches) != 2
        or [casts.get(name) for name in made] != names
        or any(
            [output.name for output in branch.output] != names
            or not {*made} <= {name for node in branch.node for name in node.output}
            for branch in branches
        )
        or not cache
        or sorted(node.input[0] for node in readers) != sorted(cache)
    ):
        raise ValueError(
            f"{path} is not the Florence-2 decoder this version knows: its two "
            "branches do not declare their outputs, or it does not read its cache, "
            "the way the published file does"
        )
    for branch in branches:
        for output, name in zip(branch.output, made, strict=True):
            output.name = name
            output.type.tensor_type.elem_type = onnx.TensorProto.FLOAT16
    for node in readers:
        node.input[0] += ".picked"
    for name in cache:
        pick = helper.make_node("Gather", [name, "cache_order"], [f"{name}.picked"])
        model.graph.node.insert(0, pick)
    model.graph.input.append(
        helper.make_tensor_value_info("cache_order", onnx.TensorProto.INT64, [None])
    )
    return model


def preprocess_image(image: Image.Image) -> np.ndarray:
    """Return the ``(3, 768, 768)`` float32 array the vision encoder takes.

    The same steps as the checkpoint's ``CLIPImageProcessor``: a bicubic resize
    to 768 x 768 regardless of aspect ratio, scale to 0..1, then normalise with
    the ImageNet mean and standard deviation.
    """
    resized = image.convert("RGB").resize(
        (IMAGE_SIZE, IMAGE_SIZE), Image.Resampling.BICUBIC
    )
    array = np.asarray(resized, dtype=np.float32) * np.float32(RESCALE_FACTOR)
    array = (array - IMAGE_MEAN) / IMAGE_STD
    return np.ascontiguousarray(array.transpose(2, 0, 1), dtype=np.float32)


def _strip_special(text: str) -> str:
    for token in _SPECIAL_TEXT:
        text = text.replace(token, "")
    return text


def _dequantize(bins: list[int], size: tuple[int, int]) -> list[int]:
    """Turn ``[x, y, x, y, ...]`` bin indices into pixels, as integers.

    Each bin is a thousandth of the axis, and the coordinate is the bin's
    centre. The processor truncated the result to an integer; so does this.
    """
    per_bin_w = size[0] / _QUANTIZE_BINS
    per_bin_h = size[1] / _QUANTIZE_BINS
    out = []
    for index, value in enumerate(bins):
        per_bin = per_bin_w if index % 2 == 0 else per_bin_h
        out.append(int((value + 0.5) * per_bin))
    return out


def _parse_ocr(text: str, size: tuple[int, int]) -> dict:
    quad_boxes, labels = [], []
    for content, *quad in _OCR_PATTERN.findall(_strip_special(text)):
        quad_boxes.append(_dequantize([int(v) for v in quad], size))
        labels.append(content.strip())
    return {"quad_boxes": quad_boxes, "labels": labels}


def _parse_boxes(
    text: str, size: tuple[int, int], allow_empty_phrase: bool = False
) -> list[tuple[str, list[int]]]:
    """``[(label, [x1, y1, x2, y2]), ...]`` from ``label<loc_..>x4`` runs."""
    pattern = _EMPTY_PHRASE_PATTERN if allow_empty_phrase else _PHRASE_PATTERN
    instances = []
    for phrase_text in pattern.findall(_strip_special(text)):
        phrase_text = phrase_text.replace("<ground>", "", 1).replace("<obj>", "", 1)
        if not phrase_text and not allow_empty_phrase:
            continue
        match = _PHRASE_TEXT_PATTERN.search(phrase_text)
        if not match:
            continue
        phrase = match.group().strip().encode("ascii", "ignore").decode("ascii")
        for box in _BOX_PATTERN.finditer(phrase_text):
            bins = [int(box.group(j)) for j in range(1, 5)]
            instances.append((phrase, _dequantize(bins, size)))
    return instances


def post_process_generation(
    text: str, task: str, image_size: tuple[int, int] | None = None
) -> dict:
    """Parse one generated text the way the processor did for *task*.

    Args:
        text: The decoded output, special tokens included.
        task: The task token the prompt was built from, such as ``"<OD>"``.
        image_size: ``(width, height)`` the boxes are given in.

    Returns:
        ``{task: answer}``. A caption task's answer is a string; ``<OD>`` and
        ``<DENSE_REGION_CAPTION>`` give ``{"bboxes", "labels"}``,
        ``<OPEN_VOCABULARY_DETECTION>`` gives ``{"bboxes", "bboxes_labels",
        "polygons", "polygons_labels"}`` and ``<OCR_WITH_REGION>`` gives
        ``{"quad_boxes", "labels"}``.

    Raises:
        ValueError: A task whose answer this module does not parse
            (segmentation polygons and phrase grounding are not used by
            PixlStash).
    """
    answer_type = ANSWER_TYPES.get(task, "pure_text")
    if answer_type == "pure_text":
        return {task: _strip_special(text).strip()}
    if answer_type == "ocr":
        return {task: _parse_ocr(text, image_size)}
    if answer_type in ("description_with_bboxes", "bboxes"):
        instances = _parse_boxes(text, image_size, answer_type == "bboxes")
        return {
            task: {
                "bboxes": [box for _, box in instances],
                "labels": [label for label, _ in instances],
            }
        }
    if answer_type == "description_with_bboxes_or_polygons":
        if "<poly>" in text:
            raise ValueError(f"Polygon answers are not parsed: {task}")
        instances = _parse_boxes(text, image_size)
        return {
            task: {
                "bboxes": [box for _, box in instances],
                "bboxes_labels": [label for label, _ in instances],
                "polygons": [],
                "polygons_labels": [],
            }
        }
    raise ValueError(f"Unknown answer type {answer_type!r} for {task}")


def _log_softmax(logits: np.ndarray) -> np.ndarray:
    shifted = logits - logits.max(axis=-1, keepdims=True)
    return shifted - np.log(np.exp(shifted).sum(axis=-1, keepdims=True))


def _ban_repeated_ngrams(sequences: np.ndarray, scores: np.ndarray) -> None:
    """Forbid any token that would repeat a 3-gram already in its row.

    *sequences* is ``(rows, length)``. Mirrors ``NoRepeatNGramLogitsProcessor``:
    the last two tokens are matched against every earlier window, and the token
    that followed each match is set to ``-inf``.
    """
    rows, length = sequences.shape
    n = NO_REPEAT_NGRAM_SIZE
    if length < n:
        return
    windows = np.lib.stride_tricks.sliding_window_view(sequences, n, axis=1)
    prefix = sequences[:, length + 1 - n :]
    matches = (windows[:, :, :-1] == prefix[:, None, :]).all(axis=-1)
    row_index, window_index = np.nonzero(matches)
    scores[row_index, windows[row_index, window_index, -1]] = -np.inf


def _process_scores(
    sequences: np.ndarray, scores: np.ndarray, max_length: int
) -> np.ndarray:
    """Apply the checkpoint's logits processors, in generate()'s order.

    No repeated 3-grams; the first token is forced to ``<s>``; the last token
    the length allows is forced to ``</s>``.
    """
    cur_len = sequences.shape[1]
    _ban_repeated_ngrams(sequences, scores)
    if cur_len == 1:
        scores[:] = -np.inf
        scores[:, BOS_TOKEN_ID] = 0.0
    if cur_len == max_length - 1:
        scores[:] = -np.inf
        scores[:, EOS_TOKEN_ID] = 0.0
    return scores


@dataclass
class _Encoded:
    """What the decoder reads at every step for one batch."""

    hidden: np.ndarray
    mask: np.ndarray


class Florence2Onnx:
    """One Florence-2 variant loaded into ONNX Runtime sessions.

    Args:
        paths: Local paths to :data:`ONNX_FILES`, in that order.
        providers: The ONNX Runtime provider list for the vision encoder.
        stage_depths: Blocks per DaViT stage, for
            :func:`channel_attention_scales`.
        text_providers: The provider list for the text encoder and the
            decoder; *providers* when not given. The token embedding is one
            table lookup, so it always stays on the CPU.
    """

    def __init__(
        self,
        paths: list[str],
        providers: list,
        stage_depths: tuple[int, ...],
        text_providers: list | None = None,
    ) -> None:
        # Local imports: see backend_architecture §3, "ML import discipline".
        import onnx
        import onnxruntime as ort
        from tokenizers import Tokenizer

        from pixlstash.inference.graphs.float16 import run_in_float32

        def open_session(model: str | onnx.ModelProto, providers: list):
            if not isinstance(model, str):
                # Only CUDA can compute all of it in float16.
                if providers[0][0] != "CUDAExecutionProvider":
                    run_in_float32(model)
                model = model.SerializeToString()
            session = ort.InferenceSession(
                model,
                sess_options=_session_options(ort, providers),
                providers=providers,
                **coreml_session_arguments(providers),
            )
            # ONNX Runtime would repeat a failed run on the CPU and only print
            # that. The service moves to the CPU itself, and logs it.
            session.disable_fallback()
            # Its Python class keeps a model opened from memory only for that
            # fallback: up to 0.7 GB, next to ONNX Runtime's own copy.
            session._model_bytes = None
            return session

        vision, embed, encoder, decoder, tokenizer = paths
        text_providers = text_providers or providers
        self._vision = open_session(
            corrected_vision_encoder(vision, stage_depths),
            exact_arena_growth(providers),
        )
        self._embed = open_session(embed, ["CPUExecutionProvider"])
        self._encoder = open_session(
            onnx.load(encoder), exact_arena_growth(text_providers)
        )
        # Not the decoder: its cache is a little larger at every step, so an
        # exact block never fits the next one, and a long answer fills the card.
        self._decoder = open_session(corrected_decoder(decoder), text_providers)
        self._tokenizer = Tokenizer.from_file(tokenizer)
        names = [i.name for i in self._decoder.get_inputs()]
        self._past_names = [n for n in names if n.startswith("past_key_values.")]
        self._layers = len(self._past_names) // 4
        sample = next(
            i for i in self._decoder.get_inputs() if i.name == self._past_names[0]
        )
        self._heads, self._head_dim = int(sample.shape[1]), int(sample.shape[3])
        self._decoder_memory = "cuda" if on_cuda(self._decoder) else "cpu"
        self._vision_run = shrink_after_run(ort, self._vision)
        self._encoder_run = shrink_after_run(ort, self._encoder)
        self._decoder_run = shrink_after_run(ort, self._decoder)

    @property
    def providers(self) -> list[str]:
        """The providers the vision encoder actually got."""
        return self._vision.get_providers()

    def generate(
        self,
        images: list[Image.Image],
        prompt: str,
        *,
        max_new_tokens: int,
        num_beams: int = 1,
    ) -> list[str]:
        """Run one task over *images* and return the decoded text for each.

        Args:
            images: RGB pictures, already resized as the caller wants.
            prompt: A task token, optionally followed by its input.
            max_new_tokens: Most tokens to generate after the start token.
            num_beams: 1 for greedy search, more for beam search.

        Returns:
            One string per image, with special tokens kept, as
            ``batch_decode(skip_special_tokens=False)`` gave them.
        """
        if not images:
            return []
        encoded = self._encode(images, construct_prompt(prompt))
        if num_beams > 1:
            sequences = self._beam_search(encoded, max_new_tokens, num_beams)
        else:
            sequences = self._greedy(encoded, max_new_tokens)
        if self._decoder_run is not None:
            # A run gives back only what nothing holds any more, and at the end
            # of the last one its results were still held. This short run has
            # next to none, so the card gets that memory back.
            tiny = _Encoded(hidden=encoded.hidden[:1, :1], mask=encoded.mask[:1, :1])
            self._step(tiny, np.zeros(1, np.int64), None, np.arange(1))
        return [
            self._tokenizer.decode(row.tolist(), skip_special_tokens=False)
            for row in sequences
        ]

    def _encode(self, images: list[Image.Image], prompt: str) -> _Encoded:
        ids = np.asarray(self._tokenizer.encode(prompt).ids, dtype=np.int64)
        image_tokens = (IMAGE_SIZE // 32) ** 2 + 1
        if image_tokens + len(ids) > MAX_ENCODER_POSITIONS:
            raise ValueError(
                f"Florence-2 prompt is {len(ids)} tokens; at most "
                f"{MAX_ENCODER_POSITIONS - image_tokens} fit beside the picture"
            )
        ids = np.repeat(ids[None, :], len(images), axis=0)
        # One picture per run. On an NVIDIA card each further picture in a run
        # needs about 950 MB more and saves almost no time.
        image_features = np.concatenate(
            [
                self._vision.run(
                    None,
                    {"pixel_values": preprocess_image(image)[None]},
                    self._vision_run,
                )[0]
                for image in images
            ]
        )
        text_embeds = self._embed.run(None, {"input_ids": ids})[0]
        embeds = np.concatenate([image_features, text_embeds], axis=1)
        mask = np.ones(embeds.shape[:2], dtype=np.int64)
        hidden = self._encoder.run(
            None, {"inputs_embeds": embeds, "attention_mask": mask}, self._encoder_run
        )[0]
        return _Encoded(hidden=hidden, mask=mask)

    def _step(
        self,
        encoded: _Encoded,
        tokens: np.ndarray,
        past: dict | None,
        order: np.ndarray,
    ) -> tuple[np.ndarray, dict]:
        """Run the decoder over one new token per row.

        Args:
            encoded: The pictures and prompts the decoder reads.
            tokens: The last token of each row.
            past: The cache the last step returned, ``None`` at the first.
            order: For each row, the row of *past* that it goes on from.

        Returns:
            ``(logits, past)``: the next-token logits ``(rows, vocab)`` and the
            key/value cache to pass back in. The cache stays on the device the
            decoder runs on, in the session's own memory, which is given back
            when the last ``OrtValue`` of it is gone and the session runs again.
        """
        # Local imports: see backend_architecture §3, "ML import discipline".
        from onnxruntime import OrtValue
        from onnxruntime.capi.onnxruntime_pybind11_state import RuntimeException

        first = past is None
        if first:
            empty = np.zeros((len(tokens), self._heads, 0, self._head_dim), np.float32)
            past = dict.fromkeys(self._past_names, OrtValue.ortvalue_from_numpy(empty))
        # The first step makes the keys and values of the picture and the
        # prompt. They never change, and nothing reads the picture after it.
        made = [name for name in self._past_names if first or ".encoder." not in name]
        hidden = encoded.hidden if first else encoded.hidden[:, :0]
        embeds = self._embed.run(None, {"input_ids": tokens[:, None]})[0]

        run = self._decoder.io_binding()
        run.bind_cpu_input("inputs_embeds", embeds)
        run.bind_cpu_input("encoder_hidden_states", hidden)
        run.bind_cpu_input("encoder_attention_mask", encoded.mask)
        run.bind_cpu_input("use_cache_branch", np.array([not first]))
        run.bind_cpu_input("cache_order", order)
        for name, value in past.items():
            run.bind_ortvalue_input(name, value)
        run.bind_output("logits", "cpu")
        for name in made:
            output = name.replace("past_key_values.", "present.")
            run.bind_output(output, self._decoder_memory)
        try:
            self._decoder.run_with_iobinding(run, self._decoder_run)
        except RuntimeError as error:
            # ONNX Runtime reports a failed run this way only here. The service
            # knows its own type, and moves the model to the CPU for it.
            raise RuntimeException(str(error)) from error
        logits, *values = run.get_outputs()
        # The new cache keeps this run alive, and the run keeps its inputs:
        # without this, the cache of the step before stays on the card too.
        run.clear_binding_inputs()
        past = {**past, **dict(zip(made, values, strict=True))}
        return logits.numpy()[:, -1, :].astype(np.float32), past

    def _greedy(self, encoded: _Encoded, max_new_tokens: int) -> np.ndarray:
        rows = encoded.hidden.shape[0]
        max_length = max_new_tokens + 1
        sequences = np.full((rows, 1), DECODER_START_TOKEN_ID, dtype=np.int64)
        finished = np.zeros(rows, dtype=bool)
        past = None
        while sequences.shape[1] < max_length:
            logits, past = self._step(encoded, sequences[:, -1], past, np.arange(rows))
            scores = _process_scores(sequences, logits, max_length)
            next_tokens = scores.argmax(axis=-1)
            next_tokens = np.where(finished, PAD_TOKEN_ID, next_tokens)
            sequences = np.concatenate([sequences, next_tokens[:, None]], axis=1)
            finished |= next_tokens == EOS_TOKEN_ID
            if finished.all():
                break
        return sequences

    def _beam_search(
        self, encoded: _Encoded, max_new_tokens: int, num_beams: int
    ) -> np.ndarray:
        """Beam search as ``transformers`` 5 runs it with ``early_stopping=False``.

        Ported from ``GenerationMixin._beam_search``: keep the top
        ``2 * num_beams`` continuations, carry the best ``num_beams`` that did
        not end, and keep the best ``num_beams`` that did, scored by summed log
        probability over generated length. Stops when no running beam can beat
        the worst finished one, or when every continuation ends.
        """
        batch = encoded.hidden.shape[0]
        k = num_beams
        keep = 2 * k
        decoder_prompt_len = 1
        max_length = max_new_tokens + decoder_prompt_len
        hidden = np.repeat(encoded.hidden, k, axis=0)
        mask = np.repeat(encoded.mask, k, axis=0)
        beam_encoded = _Encoded(hidden=hidden, mask=mask)

        running = np.full((batch, k, max_length), PAD_TOKEN_ID, dtype=np.int64)
        running[:, :, 0] = DECODER_START_TOKEN_ID
        sequences = running.copy()
        running_scores = np.zeros((batch, k), dtype=np.float32)
        running_scores[:, 1:] = -1e9
        beam_scores = np.full((batch, k), -1e9, dtype=np.float32)
        finished = np.zeros((batch, k), dtype=bool)
        generated = np.zeros((batch, k), dtype=np.int64)
        running_generated = np.zeros((batch, k), dtype=np.int64)
        improvable = np.ones(batch, dtype=bool)
        top_k_mask = np.arange(keep) < k
        batch_offset = (np.arange(batch) * k)[:, None]
        past = None
        cache_order = np.arange(batch * k)
        cur_len = decoder_prompt_len

        while True:
            flat = running[:, :, :cur_len].reshape(batch * k, cur_len)
            logits, past = self._step(beam_encoded, flat[:, -1], past, cache_order)
            log_probs = _process_scores(flat, _log_softmax(logits), max_length)
            vocab = log_probs.shape[-1]
            log_probs = log_probs.reshape(batch, k, vocab) + running_scores[:, :, None]
            log_probs = log_probs.reshape(batch, k * vocab)

            # top-k, highest first (torch.topk's order).
            top = np.argpartition(-log_probs, keep - 1, axis=1)[:, :keep]
            top_scores = np.take_along_axis(log_probs, top, axis=1)
            order = np.argsort(-top_scores, axis=1, kind="stable")
            top = np.take_along_axis(top, order, axis=1)
            top_scores = np.take_along_axis(top_scores, order, axis=1)
            source = top // vocab
            token = top % vocab
            top_sequences = np.take_along_axis(running, source[:, :, None], axis=1)
            top_sequences[:, :, cur_len] = token
            top_generated = np.take_along_axis(running_generated, source, axis=1) + 1
            hits = (token == EOS_TOKEN_ID) | (cur_len + 1 >= max_length)

            # Beams that carry on.
            carry_scores = top_scores + hits.astype(np.float32) * -1e9
            carry = np.argsort(-carry_scores, axis=1, kind="stable")[:, :k]
            running = np.take_along_axis(top_sequences, carry[:, :, None], axis=1)
            running_scores = np.take_along_axis(carry_scores, carry, axis=1)
            running_generated = np.take_along_axis(top_generated, carry, axis=1)
            # Beams only trade places within their picture. Its fixed keys and
            # values are the same for all of them, so they need no new order.
            cache_order = (
                np.take_along_axis(source, carry, axis=1) + batch_offset
            ).reshape(-1)

            # Beams that ended.
            just_finished = hits & top_k_mask[None, :]
            ended_scores = top_scores / (
                (cur_len + 1 - decoder_prompt_len) ** LENGTH_PENALTY
            )
            ended_scores = ended_scores + (~improvable[:, None]) * -1e9
            ended_scores = ended_scores + (~just_finished) * -1e9
            merged_seq = np.concatenate([sequences, top_sequences], axis=1)
            merged_scores = np.concatenate([beam_scores, ended_scores], axis=1)
            merged_finished = np.concatenate([finished, just_finished], axis=1)
            merged_generated = np.concatenate([generated, top_generated], axis=1)
            best = np.argsort(-merged_scores, axis=1, kind="stable")[:, :k]
            sequences = np.take_along_axis(merged_seq, best[:, :, None], axis=1)
            beam_scores = np.take_along_axis(merged_scores, best, axis=1)
            finished = np.take_along_axis(merged_finished, best, axis=1)
            generated = np.take_along_axis(merged_generated, best, axis=1)

            cur_len += 1

            best_possible = running_scores[:, 0] / (
                (cur_len - decoder_prompt_len) ** LENGTH_PENALTY
            )
            worst_finished = np.where(
                finished, beam_scores.min(axis=1, keepdims=True), -1e9
            )
            improvable &= (best_possible[:, None] > worst_finished).any(axis=1)
            if not improvable.any() or hits.all():
                break

        # The best finished beam per picture, cut to the longest of them.
        length = decoder_prompt_len + int(generated[:, 0].max())
        return sequences[:, 0, :length]


def _session_options(ort, providers: list):
    """``SessionOptions`` for one Florence-2 session over *providers*.

    On the CPU the session runs without ONNX Runtime's memory arena and its
    memory pattern. Both keep memory sized for every shape seen so far, and
    the decoder sees a new shape at every step. With them, the base model
    took 9.5 GB for a batch of eight pictures; without them, 4.3 GB, at about
    the same speed.

    On an accelerator the weights stay out of the arena. It grows in doubling
    blocks, so with the weights inside, 180 MB more is taken and never used.

    An accelerator also computes in a fixed order. On CUDA, ONNX Runtime's fast
    average adds partial sums in the order the card finishes them, and in
    float16 that order changes the result. The same picture could then get
    another answer. The fixed order takes about the same time and memory.
    CoreML, MIGraphX and OpenVINO do not read this option.

    Args:
        ort: The ``onnxruntime`` module, which the caller imports.
        providers: The session's provider list.
    """
    options = ort.SessionOptions()
    if runs_on_cpu(providers):
        options.enable_cpu_mem_arena = False
        options.enable_mem_pattern = False
    else:
        options.add_session_config_entry(
            "session.use_device_allocator_for_initializers", "1"
        )
        options.use_deterministic_compute = True
    return options
