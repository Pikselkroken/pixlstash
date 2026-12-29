"""The benchmark's quantization stage: which bits each layer can take.

For one model, on the CPU:

1. Calibration: the mean squared activation of each input channel of each
   linear layer, over a few test pictures.
2. Sensitivity: each layer alone at 4 bits, the rest at full precision, and
   how far the model's output moves on a few other pictures.
3. Settings: whole-model plans, from today's 8-bit to mixes that keep the
   most sensitive layers at 8 bits, judged on more pictures by what a user
   would see: tags that change for the tagger, search order for CLIP.

The pictures are the repository's test pictures, split so that no picture is
both calibrated on and judged on. No file names are recorded.

Imported by ``bench_apple_silicon.py``, which runs :func:`study` in a child
process and :func:`report_lines` in the parent.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import numpy as np
import onnx
import onnxruntime as ort
from huggingface_hub import hf_hub_download
from PIL import Image
from safetensors.numpy import load_file

from pixlstash.inference.graphs import quantize as qz
from pixlstash.inference.graphs.dinov3 import (
    build_dinov3_tagger,
    pixel_values,
    rope_tables,
)
from pixlstash.tagger_plugins import clip_service
from pixlstash.tagger_plugins import pixlstash_tagger as tagger
from pixlstash.tagger_plugins.clip_service import ClipService, preprocess_image
from pixlstash.utils.model_utils import hub_files_local_first

REPO = Path(__file__).resolve().parents[1]
PICTURES = REPO / "test-data" / "images"
MODELS = ("tagger", "clip_image")

#: Calibration, sensitivity and judging pictures: disjoint, in that order.
CALIBRATION = 8
SENSITIVITY = 4
JUDGED = 32
JUDGED_QUICK = 16

#: Searches a user might type, for CLIP's search order.
QUERIES = (
    "a photo of a dog",
    "a cat",
    "a person smiling",
    "a group of people",
    "a portrait",
    "a landscape with mountains",
    "the sea",
    "a city street at night",
    "a building",
    "food on a plate",
    "a car",
    "a flower",
    "a drawing",
    "an anime character",
    "text on a sign",
    "a forest",
    "snow",
    "a sunset",
    "a child",
    "an indoor room",
)

#: The plan the sensitivity pass gives each layer in turn.
PROBE = qz.LayerPlan(bits=4, block=32, symmetric=False, search=True)
EIGHT = qz.LayerPlan(bits=8, block=32, symmetric=True, search=False)


def study(model_name: str, quick: bool, repeats: int) -> dict:
    """The whole stage for *model_name*; see the module docstring."""
    model = _load(model_name)
    proto = model["proto"]
    qz.name_nodes(proto)
    layers = qz.linears(proto)
    paths = sorted(PICTURES.glob("*.jpg"))
    judged_count = JUDGED_QUICK if quick else JUDGED
    needed = CALIBRATION + SENSITIVITY + judged_count
    if len(paths) < needed:
        raise FileNotFoundError(f"need {needed} test pictures, found {len(paths)}")
    calibration = paths[:CALIBRATION]
    probe = paths[CALIBRATION : CALIBRATION + SENSITIVITY]
    judged = paths[CALIBRATION + SENSITIVITY : needed]

    def feeds(chosen):
        return [model["feed"](Image.open(p).convert("RGB")) for p in chosen]

    calibration_feeds, probe_feeds, judged_feeds = (
        feeds(calibration),
        feeds(probe),
        feeds(judged),
    )
    data: dict = {
        "layers": len(layers),
        "pictures": {
            "calibration": len(calibration),
            "sensitivity": len(probe),
            "judged": len(judged),
        },
    }

    started = time.perf_counter()
    importance = _importance(proto, layers, calibration_feeds)
    data["calibration_s"] = round(time.perf_counter() - started, 1)

    full = _session(proto)
    probe_want = [_output(full, f) for f in probe_feeds]
    judged_want = [_output(full, f) for f in judged_feeds]
    del full

    started = time.perf_counter()
    sensitivity = {}
    for layer in layers:
        session = _session(_planned(proto, {layer.node: PROBE}, importance))
        got = [_output(session, f) for f in probe_feeds]
        sensitivity[layer.node] = model["distance"](probe_want, got)
    data["sensitivity_s"] = round(time.perf_counter() - started, 1)
    ranked = sorted(layers, key=lambda layer: -sensitivity[layer.node])
    names = {layer.node: model["describe"](i, layer) for i, layer in enumerate(layers)}
    data["most_sensitive"] = [
        {
            "layer": names[layer.node],
            "shape": list(layer.rows.shape),
            "moves_output": float(f"{sensitivity[layer.node]:.3g}"),
        }
        for layer in ranked[:8]
    ]
    data["least_sensitive"] = [
        {
            "layer": names[layer.node],
            "moves_output": float(f"{sensitivity[layer.node]:.3g}"),
        }
        for layer in ranked[-3:]
    ]

    def everywhere(plan):
        return {layer.node: plan for layer in layers}

    def mixed(share: float):
        keep = {layer.node for layer in ranked[: round(len(ranked) * share)]}
        return {layer.node: EIGHT if layer.node in keep else PROBE for layer in layers}

    settings = {
        "float32": ({}, False),
        "8-bit (today)": (everywhere(EIGHT), False),
        "4-bit plain (today's q4)": (
            everywhere(qz.LayerPlan(4, 32, symmetric=True, search=False)),
            False,
        ),
        "4-bit, zero points": (
            everywhere(qz.LayerPlan(4, 32, symmetric=False, search=False)),
            False,
        ),
        "4-bit, best range": (everywhere(PROBE), False),
        "4-bit, best range for the activations": (everywhere(PROBE), True),
        "4-bit, blocks of 64, for the activations": (
            everywhere(qz.LayerPlan(4, 64, symmetric=False, search=True)),
            True,
        ),
        "mix: top 1/8 of layers at 8-bit": (mixed(1 / 8), True),
        "mix: top 1/4 of layers at 8-bit": (mixed(1 / 4), True),
        "mix: top 1/2 of layers at 8-bit": (mixed(1 / 2), True),
    }
    linear_weights = sum(layer.rows.size for layer in layers)
    results = {}
    for label, (plans, aware) in settings.items():
        started = time.perf_counter()
        planned = _planned(proto, plans, importance if aware else None)
        size = qz.weight_bytes(planned)
        session = _session(planned)
        got = [_output(session, f) for f in judged_feeds]
        result = {
            "mb": round(size / 2**20, 1),
            "bits_per_linear_weight": round(
                _linear_bits(planned, plans, layers) / linear_weights, 2
            )
            if plans
            else 32.0,
            **model["judge"](judged_want, got),
        }
        del session
        result["ms_per_picture_1_thread"] = _timed(planned, judged_feeds[:2], repeats)
        result["prepare_s"] = round(time.perf_counter() - started, 1)
        results[label] = result
        print(f"    {label}: {json.dumps(result)}", flush=True)
    data["settings"] = results
    return data


def report_lines(run: dict) -> list[str]:
    """The Markdown for the stage's results."""
    lines = []
    for model_name, data in run.items():
        lines += [f"## Quantization: {model_name} on the CPU", ""]
        if "settings" not in data:
            lines += [f"{json.dumps(data)[:300]}", ""]
            continue
        counts = data["pictures"]
        lines.append(
            f"{data['layers']} linear layers. Pictures: {counts['calibration']} to "
            f"calibrate, {counts['sensitivity']} to rank layers, "
            f"{counts['judged']} to judge."
        )
        lines.append("")
        columns = [k for k in next(iter(data["settings"].values())) if k != "mb"]
        lines.append("| setting | MB | " + " | ".join(columns) + " |")
        lines.append("|---" * (len(columns) + 2) + "|")
        for label, result in data["settings"].items():
            cells = " | ".join(str(result[c]) for c in columns)
            lines.append(f"| {label} | {result['mb']} | {cells} |")
        lines += ["", "Most sensitive layers at 4 bits (output moved):", ""]
        for row in data["most_sensitive"]:
            lines.append(
                f"- {row['layer']} {tuple(row['shape'])}: {row['moves_output']}"
            )
        least = ", ".join(
            f"{row['layer']} {row['moves_output']}" for row in data["least_sensitive"]
        )
        lines += [f"- least: {least}", ""]
    return lines


# --------------------------------------------------------------------------- #
# Models
# --------------------------------------------------------------------------- #


def _load(name: str) -> dict:
    """``proto``, ``feed(picture)``, ``distance(want, got)``, ``judge``."""
    if name == "tagger":
        revision = tagger.PIXLSTASH_TAGGER_REVISION
        repo = tagger.PIXLSTASH_TAGGER_HF_REPO
        weights = hf_hub_download(
            repo, tagger.PIXLSTASH_TAGGER_FILENAME, revision=revision
        )
        config = json.loads(
            Path(
                hf_hub_download(
                    repo, tagger.PIXLSTASH_TAGGER_HF_CONFIG_FILENAME, revision=revision
                )
            ).read_text()
        )
        meta = json.loads(
            Path(
                hf_hub_download(
                    repo, tagger.PIXLSTASH_TAGGER_META_FILENAME, revision=revision
                )
            ).read_text()
        )
        side = tagger.PIXLSTASH_TAGGER_IMAGE_SIZE_FULL
        cos, sin = rope_tables(config, side, side)
        labels = meta["labels"]
        given = meta.get("label_thresholds", {})
        thresholds = np.array(
            [
                max(
                    0.01,
                    float(given.get(label, tagger.PIXLSTASH_TAGGER_DEFAULT_THRESHOLD))
                    + tagger.PIXLSTASH_TAGGER_LABEL_THRESHOLD_BIAS,
                )
                for label in labels
            ]
        )

        def feed(picture):
            return {
                "pixel_values": pixel_values([picture], (side, side)),
                "rope_cos": cos,
                "rope_sin": sin,
            }

        def probabilities(outputs):
            return 1.0 / (1.0 + np.exp(-np.concatenate(outputs).astype(np.float64)))

        def distance(want, got):
            return float(np.abs(probabilities(want) - probabilities(got)).mean())

        def judge(want, got):
            p_want, p_got = probabilities(want), probabilities(got)
            tags_want = p_want >= thresholds
            changed = tags_want != (p_got >= thresholds)
            return {
                "tags_changed": int(changed.sum()),
                "of_tags": int(tags_want.sum()),
                "pictures_with_a_change": int(changed.any(axis=1).sum()),
                "max_score_change": round(float(np.abs(p_want - p_got).max()), 4),
            }

        def describe(index: int, layer) -> str:
            # Each block's linears in graph order: three projections, the
            # attention output, then the MLP's two.
            blocks = int(config["num_hidden_layers"])
            if index < 6 * blocks:
                role = ("query", "key", "value", "attention out", "MLP up", "MLP down")
                return f"block {index // 6} {role[index % 6]}"
            return f"head {index - 6 * blocks}"

        return {
            "proto": build_dinov3_tagger(config, load_file(weights)),
            "describe": describe,
            "feed": feed,
            "distance": distance,
            "judge": judge,
        }
    if name == "clip_image":
        (path,) = hub_files_local_first(
            clip_service.CLIP_ONNX_REPO,
            [clip_service.CLIP_VISUAL_FILE],
            clip_service.CLIP_ONNX_REVISION,
        )
        service = ClipService("cpu")
        queries = service.encode_texts(list(QUERIES))
        service.unload()
        if queries is None:
            raise RuntimeError("CLIP could not encode the search queries; see the log")
        queries = queries.astype(np.float64)

        def feed(picture):
            return {"image": preprocess_image(picture)[None].astype(np.float32)}

        def unit(outputs):
            vectors = np.concatenate(outputs).astype(np.float64)
            return vectors / np.linalg.norm(vectors, axis=1, keepdims=True)

        def distance(want, got):
            return float(1.0 - (unit(want) * unit(got)).sum(axis=1).mean())

        def judge(want, got):
            a, b = unit(want), unit(got)
            order_want = np.argsort(-(queries @ a.T), axis=1)
            order_got = np.argsort(-(queries @ b.T), axis=1)
            top5 = np.mean(
                [
                    len(set(order_want[q, :5]) & set(order_got[q, :5])) / 5
                    for q in range(len(queries))
                ]
            )
            near_want = np.argsort(-(a @ a.T), axis=1)[:, 1]
            near_got = np.argsort(-(b @ b.T), axis=1)[:, 1]
            return {
                "min_cosine": round(float((a * b).sum(axis=1).min()), 5),
                "same_first_result": f"{int((order_want[:, 0] == order_got[:, 0]).sum())}/{len(queries)}",
                "top5_overlap": round(float(top5), 3),
                "same_nearest_picture": f"{int((near_want == near_got).sum())}/{len(a)}",
            }

        def describe(index: int, layer) -> str:
            # The export keeps PyTorch's names on most weights.
            name = layer.weight
            return _short(name) if not name.startswith("onnx::") else f"linear {index}"

        return {
            "proto": onnx.load(path),
            "describe": describe,
            "feed": feed,
            "distance": distance,
            "judge": judge,
        }
    raise ValueError(f"no quantization study for {name!r}")


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _session(proto: onnx.ModelProto, threads: int = 0):
    options = ort.SessionOptions()
    if threads:
        options.intra_op_num_threads = threads
        options.inter_op_num_threads = 1
    return ort.InferenceSession(
        proto.SerializeToString(), options, providers=["CPUExecutionProvider"]
    )


def _output(session, feed: dict) -> np.ndarray:
    return session.run(None, feed)[0]


def _planned(proto, plans: dict, importance: dict | None) -> onnx.ModelProto:
    copy = onnx.ModelProto()
    copy.CopyFrom(proto)
    if plans:
        qz.quantize_graph(copy, plans, importance)
    return copy


def _importance(proto, layers, calibration_feeds) -> dict[str, np.ndarray]:
    """Mean squared activation per input channel of each layer's input."""
    inputs = list(dict.fromkeys(layer.input for layer in layers))
    sums: dict[str, np.ndarray] = {}
    counts: dict[str, int] = {}
    for start in range(0, len(inputs), 12):
        chunk = inputs[start : start + 12]
        exposed = onnx.ModelProto()
        exposed.CopyFrom(proto)
        known = {o.name for o in exposed.graph.output}
        for name in chunk:
            if name not in known:
                exposed.graph.output.append(
                    onnx.helper.make_tensor_value_info(
                        name, onnx.TensorProto.FLOAT, None
                    )
                )
        session = _session(exposed)
        del exposed
        for feed in calibration_feeds:
            for name, value in zip(chunk, session.run(chunk, feed)):
                flat = np.asarray(value, np.float64).reshape(-1, value.shape[-1])
                sums[name] = sums.get(name, 0.0) + (flat**2).sum(axis=0)
                counts[name] = counts.get(name, 0) + flat.shape[0]
        del session
    return {name: (sums[name] / counts[name]).astype(np.float32) for name in sums}


def _linear_bits(planned, plans: dict, layers) -> int:
    """Bits the planned layers' weights take, scales and zero points included."""
    sizes = {init.name: len(init.raw_data) for init in planned.graph.initializer}
    total = 0
    for layer in layers:
        if layer.node not in plans:
            total += layer.rows.size * 32
            continue
        stem = layer.node
        total += 8 * sum(
            sizes.get(f"{stem}{suffix}", 0)
            for suffix in ("__q", "__q_scales", "__q_zero")
        )
    return total


def _timed(proto, feeds: list, repeats: int) -> float:
    """Milliseconds per picture on one thread, as the app runs each picture."""
    session = _session(proto, threads=1)
    session.run(None, feeds[0])
    times = []
    for _ in range(max(1, repeats)):
        for feed in feeds:
            started = time.perf_counter()
            session.run(None, feed)
            times.append(time.perf_counter() - started)
    return round(1000 * float(np.median(times)), 1)


def _short(node: str) -> str:
    """A node name short enough for the report."""
    return node if len(node) <= 48 else "..." + node[-45:]
