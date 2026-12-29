"""The PixlStash anomaly tagger (a DINOv3 ViT with a linear head) as an ONNX graph.

Follows ``transformers``' ``DINOv3ViTModel`` in eval mode with the trainer's
head on top, and reads the trainer's ``state_dict`` names
(``features.embeddings.*``, ``features.model.layer.N.*``, ``features.norm.*``,
``classifier.{0,2}.*``). The head reads ``[CLS, mean patch token]`` of the
final layer norm's output.

The rotary position embedding depends only on the patch grid, so
:func:`rope_tables` computes it in numpy and the graph takes it as two inputs.
One graph then serves every input size.

:func:`build_int8_tagger` makes most layers int8 multiplies for the CPU, after
folding rotations into the weights (see :mod:`.dinov3_rotation`). It is not
the graph's default; the app turns it on with ``cpu_int8`` in
server-config.json, which is on unless set to false. At 448 px it changed 21 of
1,342 tags on 97 test pictures, all near their thresholds.

Grad-CAM needs no autograd here. It reads the final layer norm's patch tokens,
and between them and the logits there is only a mean, a layer norm and a
linear layer. So every patch token gets the same gradient, which
:func:`head_gradient` works out in closed form.
"""

from __future__ import annotations

import json
import math

import numpy as np
import onnx
from PIL import Image

from pixlstash.inference.graphs import float16, quantize
from pixlstash.inference.graphs.builder import (
    FixedShapeSessions,
    GraphBuilder,
    Weights,
    session,
)
from pixlstash.inference.graphs.dinov3_rotation import ROTATION_SEED, rotated_weights
from pixlstash.utils.accelerator import (
    SHAPE_COMPILING_PROVIDERS,
    exact_arena_growth,
    runs_on_cpu,
    shrink_after_run,
)

#: The trainer's normalisation (torchvision's ImageNet values).
IMAGE_MEAN = np.array([0.485, 0.456, 0.406], dtype=np.float32)
IMAGE_STD = np.array([0.229, 0.224, 0.225], dtype=np.float32)

#: ``nn.LayerNorm``'s default, which the trainer's head uses.
HEAD_LAYER_NORM_EPS = 1e-5

#: Pictures per run on the CPU. Each layer holds its attention scores for the
#: whole batch: 650 MB for eight 576 px pictures, twice over around the
#: softmax. The CPU runs two at a time no slower per picture than eight.
CPU_BATCH = 2

#: Fixed-size CoreML sessions a tagger holds: the full picture and one crop
#: size, the two a tag task runs in turn.
COREML_SESSIONS = 2


def prefix_tokens(config: dict) -> int:
    """The CLS token and the register tokens, which come before the patches."""
    return 1 + int(config.get("num_register_tokens", 0))


class Dinov3Tagger:
    """A loaded tagger checkpoint: its session and its head's weights.

    On the CPU the session runs without ONNX Runtime's memory arena and
    without prepacked weights. The arena keeps the largest batch's memory for
    good, and prepacking keeps a second copy of every weight. Neither made the
    tagger faster on the CPU; together they cost 1.8 GB.

    With ``int8`` the graph is :func:`build_int8_tagger`'s, and runs one
    picture per call: an int8 multiply scales its input by the whole tensor's
    range, so in a batch one picture's scores would depend on the others'.

    With CoreML first the graph has float16 weights and gets one session per
    picture size, each for one picture (:class:`FixedShapeSessions`). CoreML
    could not build it with the sizes left open. The attention scores stay
    float32 (:func:`~pixlstash.inference.graphs.float16.float16_copy`).

    Attributes:
        config: The checkpoint's config.
        num_labels: The width of the head.
        int8: Whether the session runs :func:`build_int8_tagger`'s graph.
    """

    def __init__(
        self,
        config: dict,
        tensors: dict[str, np.ndarray],
        providers: list,
        int8: bool = False,
    ) -> None:
        """Build the session.

        Args:
            config: The checkpoint's config.
            tensors: Its ``state_dict``.
            providers: ONNX Runtime's providers, in order.
            int8: Build :func:`build_int8_tagger`'s graph, for the CPU.
        """
        self.config = config
        self.int8 = int8
        self.num_labels = int(tensors["classifier.2.weight"].shape[0])
        # Kept for Grad-CAM: about 11 MB for 1876 labels.
        self._head = {
            "norm_weight": np.asarray(tensors["classifier.0.weight"], np.float32),
            "linear_weight": np.asarray(tensors["classifier.2.weight"], np.float32),
        }
        self._prefix = prefix_tokens(config)
        self._patch = int(config["patch_size"])
        self._rope: dict[tuple[int, int], tuple[np.ndarray, np.ndarray]] = {}
        build = build_int8_tagger if self.int8 else build_dinov3_tagger
        proto = build(config, tensors)
        self._session = None
        self._fixed: FixedShapeSessions | None = None
        self._fixed_providers: list[str] = []
        if _provider_name(providers[0]) == "CoreMLExecutionProvider":
            self._fixed = FixedShapeSessions(
                float16.float16_copy(proto), providers, COREML_SESSIONS
            )
            self._fixed_providers = [_provider_name(p) for p in providers]
        else:
            # Local import: see backend_architecture §3, "ML import discipline".
            import onnxruntime as ort

            self._session = session(
                proto, exact_arena_growth(providers), _options(providers)
            )
            self._run_options = shrink_after_run(ort, self._session)

    @classmethod
    def from_files(
        cls, weights_path: str, config_path: str, providers: list, int8: bool = False
    ) -> "Dinov3Tagger":
        """Load a checkpoint from its ``.safetensors`` file and its config."""
        # Local import: see backend_architecture §3, "ML import discipline".
        from safetensors.numpy import load_file

        with open(config_path, encoding="utf-8") as fh:
            config = json.load(fh)
        return cls(config, load_file(weights_path), providers, int8)

    @property
    def providers(self) -> list[str]:
        """The providers ONNX Runtime gave the session.

        With a session per size, those of the last one built, or the ones
        asked for before any is built.
        """
        if self._fixed is not None:
            return list(self._fixed_providers)
        return self._session.get_providers()

    @property
    def compiles_per_shape(self) -> bool:
        """Whether one session compiles once per batch shape.

        MIGraphX does. A caller can then pad its batches, so the provider sees
        one shape per picture size instead of one per batch size. CoreML gets
        a session per picture size that takes one picture, so padding would
        only add work.
        """
        return self._fixed is None and self.providers[0] in SHAPE_COMPILING_PROVIDERS

    def prepare(self, height: int, width: int) -> None:
        """Build the session for *height* x *width* pictures now.

        Does nothing where one session takes every size. Where a size needs
        its own session, a failure to build it then shows at load, not at the
        first picture.

        Raises:
            ShapeCompileError: The provider could not build that size.
        """
        if self._fixed is not None:
            self._fixed_session(height, width)

    def logits(self, values: np.ndarray, pad_to: int | None = None) -> np.ndarray:
        """The logits for a batch from :func:`pixel_values`.

        Args:
            values: ``(batch, 3, H, W)``.
            pad_to: Pad the batch with zeros to this many pictures first. The
                padding's logits are dropped.
        """
        count = len(values)
        # A session per picture size runs one picture per call: padding
        # would only be more calls.
        if self._fixed is None and pad_to is not None and pad_to > count:
            padding = np.zeros((pad_to - count, *values.shape[1:]), values.dtype)
            values = np.concatenate([values, padding])
        if self.int8 or self._fixed is not None:
            step = 1
        elif runs_on_cpu(self.providers):
            step = CPU_BATCH
        else:
            step = len(values)
        parts = [
            self._run(["logits"], values[start : start + step])[0]
            for start in range(0, len(values), step)
        ]
        return np.concatenate(parts)[:count]

    def cam(self, values: np.ndarray, label: int) -> np.ndarray:
        """The Grad-CAM map of one label for one picture, ``(rows, cols)``.

        Args:
            values: ``(1, 3, H, W)`` from :func:`pixel_values`.
            label: The label's index.
        """
        (tokens,) = self._run(["tokens"], values)
        height, width = values.shape[-2:]
        return gradcam(
            tokens[0],
            self._head,
            label,
            prefix=self._prefix,
            grid=(height // self._patch, width // self._patch),
        )

    def _run(self, outputs: list[str], values: np.ndarray) -> list[np.ndarray]:
        feed = self._feed(values)
        if self._fixed is None:
            return self._session.run(outputs, feed, self._run_options)
        height, width = values.shape[-2:]
        return self._fixed_session(height, width, len(values)).run(outputs, feed)

    def _fixed_session(self, height: int, width: int, batch: int = 1):
        patches = self._rope_for((int(height), int(width)))[0].shape[0]
        built = self._fixed.get(
            {"batch": batch, "height": height, "width": width, "patches": patches}
        )
        self._fixed_providers = built.get_providers()
        return built

    def _rope_for(self, size: tuple[int, int]) -> tuple[np.ndarray, np.ndarray]:
        tables = self._rope.get(size)
        if tables is None:
            tables = self._rope[size] = rope_tables(self.config, *size)
        return tables

    def _feed(self, values: np.ndarray) -> dict[str, np.ndarray]:
        tables = self._rope_for((int(values.shape[-2]), int(values.shape[-1])))
        return {"pixel_values": values, "rope_cos": tables[0], "rope_sin": tables[1]}


def build_dinov3_tagger(
    config: dict,
    tensors: dict[str, np.ndarray],
    stream_rotation: np.ndarray | None = None,
) -> onnx.ModelProto:
    """The graph for one tagger checkpoint.

    Inputs are ``pixel_values`` ``(batch, 3, H, W)`` and the ``rope_cos`` and
    ``rope_sin`` tables from :func:`rope_tables` for that ``H`` and ``W``.
    Outputs are ``logits`` ``(batch, labels)`` and ``tokens``, the final layer
    norm's output ``(batch, prefix + patches, hidden)``.

    Args:
        config: The checkpoint's ``dinov3_config.json``.
        tensors: Its ``state_dict``, as numpy arrays.
        stream_rotation: For weights that write a rotated residual stream, as
            :func:`~pixlstash.inference.graphs.dinov3_rotation.rotated_weights`
            makes them: the rotation ``Q``. The stream is multiplied by its
            transpose before the final layer norm.

    Raises:
        KeyError: A weight the network needs is missing.
        ValueError: The file holds weights this network does not use, or the
            config asks for a variant this graph does not build.
    """
    if config.get("use_gated_mlp"):
        raise ValueError("the gated MLP variant of DINOv3 is not supported")
    if config.get("hidden_act", "gelu") != "gelu":
        raise ValueError(f"activation {config.get('hidden_act')!r} is not supported")
    weights = Weights(tensors)
    hidden = int(config["hidden_size"])
    heads = int(config["num_attention_heads"])
    eps = float(config.get("layer_norm_eps", 1e-5))

    g = GraphBuilder()
    x = g.input("pixel_values", ["batch", 3, "height", "width"])
    cos = g.input("rope_cos", ["patches", hidden // heads])
    sin = g.input("rope_sin", ["patches", hidden // heads])

    embed = "features.embeddings"
    patch = int(config["patch_size"])
    patches = g.conv(
        x,
        weights[f"{embed}.patch_embeddings.weight"],
        weights[f"{embed}.patch_embeddings.bias"],
        stride=patch,
    )
    patches = g.op(
        "Transpose", g.op("Reshape", patches, g.ints(0, hidden, -1)), perm=[0, 2, 1]
    )
    # CLS and the registers, repeated for each picture in the batch.
    prefix = np.concatenate(
        [weights[f"{embed}.cls_token"], weights[f"{embed}.register_tokens"]], axis=1
    )
    weights.skip(f"{embed}.mask_token")  # pre-training only
    batch = g.op("Slice", g.op("Shape", x), g.ints(0), g.ints(1))
    expanded = g.op(
        "Expand",
        g.const(prefix),
        g.op("Concat", batch, g.ints(prefix.shape[1], hidden), axis=0),
    )
    tokens = g.op("Concat", expanded, patches, axis=1)

    for layer in range(int(config["num_hidden_layers"])):
        tokens = _layer(
            g,
            weights,
            tokens,
            f"features.model.layer.{layer}",
            hidden=hidden,
            heads=heads,
            prefix=prefix.shape[1],
            cos=cos,
            sin=sin,
            eps=eps,
        )
    if stream_rotation is not None:
        tokens = g.op(
            "MatMul", tokens, g.const(np.ascontiguousarray(stream_rotation.T))
        )
    normed = g.layer_norm(
        tokens, weights["features.norm.weight"], weights["features.norm.bias"], eps
    )

    cls = g.op(
        "Squeeze", g.op("Slice", normed, g.ints(0), g.ints(1), g.ints(1)), g.ints(1)
    )
    patch_mean = g.op(
        "ReduceMean",
        g.op("Slice", normed, g.ints(prefix.shape[1]), g.ints(2**62), g.ints(1)),
        axes=[1],  # an attribute until opset 18
        keepdims=0,
    )
    features = g.op("Concat", cls, patch_mean, axis=1)
    features = g.layer_norm(
        features,
        weights["classifier.0.weight"],
        weights["classifier.0.bias"],
        HEAD_LAYER_NORM_EPS,
    )
    logits = g.linear(
        features,
        weights["classifier.2.weight"],
        weights["classifier.2.bias"],
        name="classifier.2",
    )
    weights.check_all_used()
    g.output(logits, "logits", ["batch", "labels"])
    g.output(normed, "tokens", ["batch", "tokens", hidden])
    return g.model("dinov3_tagger")


def build_int8_tagger(
    config: dict, tensors: dict[str, np.ndarray], seed: int = ROTATION_SEED
) -> onnx.ModelProto:
    """The tagger's graph with int8 multiplies, for the CPU.

    The weights are rotated first (:func:`.dinov3_rotation.rotated_weights`),
    which spreads the few large activation channels over all of them. Query,
    key, value, attention output and MLP up then become int8 multiplies, which
    use the CPU's int8 instructions. MLP down and the head keep 8-bit weights
    with float activations: MLP down's input has its large values in a few
    tokens, which no rotation spreads, and the head reads two vectors per
    picture, so int8 would gain nothing there.

    Outputs and inputs are :func:`build_dinov3_tagger`'s. The weights take a
    quarter of the space.

    Args:
        config: The checkpoint's config.
        tensors: Its ``state_dict``; not changed.
        seed: Seed for the rotations.
    """
    weights, rotation = rotated_weights(config, tensors, seed)
    proto = build_dinov3_tagger(config, weights, stream_rotation=rotation)
    del weights
    int8, weight_only = [], []
    for layer in range(int(config["num_hidden_layers"])):
        block = f"features.model.layer.{layer}"
        int8 += [f"{block}.attention.{n}" for n in ("q_proj", "k_proj", "v_proj")]
        int8 += [f"{block}.attention.o_proj", f"{block}.mlp.up_proj"]
        weight_only.append(f"{block}.mlp.down_proj")
    weight_only.append("classifier.2")
    quantize.dynamic_int8(proto, int8)
    quantize.quantize_graph(
        proto, {name: quantize.WEIGHT_ONLY_8 for name in weight_only}
    )
    return proto


def rope_tables(config: dict, height: int, width: int) -> tuple[np.ndarray, np.ndarray]:
    """The rotary embedding's ``(cos, sin)``, each ``(patches, head_dim)``.

    As ``DINOv3ViTRotaryEmbedding`` in eval mode: patch centres in ``[-1, 1]``,
    one set of frequencies for rows and one for columns. The training-time
    shift, jitter and rescale do not apply.

    Args:
        config: The checkpoint's config.
        height: The input's height in pixels.
        width: Its width in pixels.
    """
    head_dim = int(config["hidden_size"]) // int(config["num_attention_heads"])
    patch = int(config["patch_size"])
    rows, cols = height // patch, width // patch
    inv_freq = 1.0 / float(config.get("rope_theta", 100.0)) ** np.arange(
        0, 1, 4 / head_dim, dtype=np.float32
    )
    coords_h = np.arange(0.5, rows, dtype=np.float32) / rows
    coords_w = np.arange(0.5, cols, dtype=np.float32) / cols
    grid = np.stack(np.meshgrid(coords_h, coords_w, indexing="ij"), axis=-1)
    coords = 2.0 * grid.reshape(-1, 2) - 1.0
    angles = (2 * math.pi * coords[:, :, None] * inv_freq[None, None, :]).reshape(
        len(coords), -1
    )
    angles = np.tile(angles, 2).astype(np.float32)
    return np.cos(angles), np.sin(angles)


def pixel_values(images: list[Image.Image], size: tuple[int, int]) -> np.ndarray:
    """The tagger's input for *images*, resized to ``(height, width)``.

    As the trainer's ``Resize``, ``ToTensor`` and ``Normalize``: Pillow's
    bilinear resize, which torchvision uses for a Pillow picture, then the
    ImageNet mean and deviation.
    """
    height, width = size
    batch = np.empty((len(images), 3, height, width), dtype=np.float32)
    for index, image in enumerate(images):
        resized = image.convert("RGB").resize((width, height), Image.BILINEAR)
        array = np.asarray(resized, dtype=np.float32) / 255.0
        batch[index] = ((array - IMAGE_MEAN) / IMAGE_STD).transpose(2, 0, 1)
    return batch


def head_gradient(
    features: np.ndarray, head: dict[str, np.ndarray], label: int
) -> np.ndarray:
    """The gradient of one label's logit with respect to the head's input.

    The head is ``Linear(LayerNorm(features))``. With ``u = gamma * w`` and
    ``z`` the normalised features, the gradient is
    ``(u - mean(u) - z * mean(u * z)) / sigma``.

    Args:
        features: ``[CLS, mean patch token]`` for one picture, ``(2 * hidden,)``.
        head: The head's ``norm_weight`` and ``linear_weight``.
        label: The label's index.

    Returns:
        The gradient, ``(2 * hidden,)``, in float64.
    """
    features = features.astype(np.float64)
    mean = features.mean()
    sigma = math.sqrt(float(((features - mean) ** 2).mean()) + HEAD_LAYER_NORM_EPS)
    normalised = (features - mean) / sigma
    u = head["norm_weight"].astype(np.float64) * head["linear_weight"][label].astype(
        np.float64
    )
    return (u - u.mean() - normalised * (u * normalised).mean()) / sigma


def gradcam(
    tokens: np.ndarray,
    head: dict[str, np.ndarray],
    label: int,
    *,
    prefix: int,
    grid: tuple[int, int],
) -> np.ndarray:
    """Grad-CAM on the final layer norm's patch tokens, for one picture.

    The same map the PyTorch hook gave: channel weights are the gradient
    averaged over the grid, and the map is ``relu(sum_c weight_c * token_c)``.

    Args:
        tokens: The graph's ``tokens`` output for one picture,
            ``(prefix + rows * cols, hidden)``.
        head: The head's weights, as for :func:`head_gradient`.
        label: The label's index.
        prefix: How many tokens come before the patches.
        grid: ``(rows, cols)`` of the patch grid.

    Returns:
        The unnormalised map, ``(rows, cols)``, in float64.
    """
    rows, cols = grid
    patches = tokens[prefix:].astype(np.float64)
    if len(patches) != rows * cols:
        raise ValueError(
            f"{len(patches)} patch tokens do not fill a {rows}x{cols} grid"
        )
    hidden = patches.shape[1]
    features = np.concatenate([tokens[0].astype(np.float64), patches.mean(0)])
    # Each patch's share of the mean: the mean half of the gradient over the
    # patch count. Every patch has the same gradient, so it is also the mean
    # over the grid that Grad-CAM weights the channels by.
    weights = head_gradient(features, head, label)[hidden:] / len(patches)
    cam = np.maximum(patches @ weights, 0.0)
    return cam.reshape(rows, cols)


def _layer(
    g: GraphBuilder,
    weights: Weights,
    tokens: str,
    prefix_name: str,
    *,
    hidden: int,
    heads: int,
    prefix: int,
    cos: str,
    sin: str,
    eps: float,
) -> str:
    """One ``DINOv3ViTLayer``: pre-norm attention and MLP, each layer-scaled."""
    head_dim = hidden // heads
    attn = f"{prefix_name}.attention"

    normed = g.layer_norm(
        tokens,
        weights[f"{prefix_name}.norm1.weight"],
        weights[f"{prefix_name}.norm1.bias"],
        eps,
    )
    split = g.ints(0, -1, heads, head_dim)

    def project(name: str) -> str:
        bias_name = f"{attn}.{name}.bias"
        bias = weights[bias_name] if bias_name in weights else None
        out = g.linear(
            normed, weights[f"{attn}.{name}.weight"], bias, name=f"{attn}.{name}"
        )
        return g.op("Transpose", g.op("Reshape", out, split), perm=[0, 2, 1, 3])

    query = _rotate(g, project("q_proj"), cos, sin, prefix, head_dim)
    key = _rotate(g, project("k_proj"), cos, sin, prefix, head_dim)
    value = project("v_proj")
    scores = g.op(
        "Mul",
        g.op("MatMul", query, g.op("Transpose", key, perm=[0, 1, 3, 2])),
        g.const(np.float32(head_dim**-0.5)),
    )
    context = g.op("MatMul", g.op("Softmax", scores, axis=-1), value)
    context = g.op(
        "Reshape",
        g.op("Transpose", context, perm=[0, 2, 1, 3]),
        g.ints(0, 0, hidden),
    )
    attended = g.linear(
        context,
        weights[f"{attn}.o_proj.weight"],
        weights[f"{attn}.o_proj.bias"] if f"{attn}.o_proj.bias" in weights else None,
        name=f"{attn}.o_proj",
    )
    attended = g.op(
        "Mul", attended, g.const(weights[f"{prefix_name}.layer_scale1.lambda1"])
    )
    tokens = g.op("Add", tokens, attended)

    normed = g.layer_norm(
        tokens,
        weights[f"{prefix_name}.norm2.weight"],
        weights[f"{prefix_name}.norm2.bias"],
        eps,
    )
    mlp = f"{prefix_name}.mlp"
    up = g.linear(
        normed,
        weights[f"{mlp}.up_proj.weight"],
        weights[f"{mlp}.up_proj.bias"] if f"{mlp}.up_proj.bias" in weights else None,
        name=f"{mlp}.up_proj",
    )
    down = g.linear(
        g.gelu(up),
        weights[f"{mlp}.down_proj.weight"],
        weights[f"{mlp}.down_proj.bias"]
        if f"{mlp}.down_proj.bias" in weights
        else None,
        name=f"{mlp}.down_proj",
    )
    down = g.op("Mul", down, g.const(weights[f"{prefix_name}.layer_scale2.lambda1"]))
    return g.op("Add", tokens, down)


def _rotate(
    g: GraphBuilder, x: str, cos: str, sin: str, prefix: int, head_dim: int
) -> str:
    """``apply_rotary_pos_emb`` on ``(batch, heads, tokens, head_dim)``: the
    patch tokens turn, the CLS and register tokens do not."""
    axis = g.ints(2)
    head = g.op("Slice", x, g.ints(0), g.ints(prefix), axis)
    patches = g.op("Slice", x, g.ints(prefix), g.ints(2**62), axis)
    last = g.ints(3)
    half = head_dim // 2
    first_half = g.op("Slice", patches, g.ints(0), g.ints(half), last)
    second_half = g.op("Slice", patches, g.ints(half), g.ints(head_dim), last)
    # A multiply by -1, not Neg: CoreML has no Neg, so each one went back to
    # the CPU and split the graph into 13 Core ML models. For floats the two
    # give the same bits.
    flipped = g.op("Mul", second_half, g.const(np.float32(-1.0)))
    rotated = g.op("Concat", flipped, first_half, axis=-1)
    turned = g.op("Add", g.op("Mul", patches, cos), g.op("Mul", rotated, sin))
    return g.op("Concat", head, turned, axis=2)


def _provider_name(provider) -> str:
    return provider if isinstance(provider, str) else provider[0]


def _options(providers: list):
    """``SessionOptions`` for the memory of the CPU or a CUDA card, else ``None``.

    On CUDA the memory pattern is off. ONNX Runtime looks a pattern up by the
    XOR of all input sizes, where a square picture's two sides cancel out. So
    the face crops got the full pictures' pattern and took its memory beside
    their own: 1488 MB for seven crops of 320 px, against 242 MB without it.
    The full pictures need the same memory and time either way.
    """
    cuda = _provider_name(providers[0]) == "CUDAExecutionProvider"
    if not (cuda or runs_on_cpu(providers)):
        return None
    # Local import: see backend_architecture §3, "ML import discipline".
    import onnxruntime as ort

    options = ort.SessionOptions()
    if cuda:
        options.enable_mem_pattern = False
        return options
    options.enable_cpu_mem_arena = False
    options.add_session_config_entry("session.disable_prepacking", "1")
    return options
