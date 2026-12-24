"""Measure what makes PixlStash fast or slow on Apple Silicon, M1 with 8 GiB first.

One command runs every stage and writes ``bench-apple-silicon.json`` and
``bench-apple-silicon.md`` in the current folder::

    python scripts/bench_apple_silicon.py

It takes 30 to 60 minutes on an M1 and downloads the models the app uses
(about 2 GB) into the usual Hugging Face cache. For the cleanest numbers, plug
the machine in and close other apps. ``--quick`` runs fewer repeats.

The stages, each model or setting in a fresh process:

* ``providers``: each model under each ONNX Runtime setting: the CPU with its
  default and with 4 threads, and CoreML on the GPU (the app's setting), with
  low-precision accumulation, with fixed input shapes, and on the Neural
  Engine. Load time cold and from CoreML's cache, how much of the graph
  CoreML takes, time per picture, memory, and how far the outputs move from
  the CPU's. Each model is also tried with smaller weights: float16 under
  CoreML, and on the CPU 8-bit integers (weights and activations) and 8-bit
  and 4-bit weights with float activations. The copies are made from
  the downloaded model before the runs, and their outputs are compared with
  the full-precision CPU's on 8 pictures.
* ``parallel``: CLIP on the CPU, several pictures at once against more
  threads per picture, with full and 8-bit weights. Each picture at once has
  its own session, so their thread pools do not wait on each other.
* ``concurrency``: CLIP, WD14 and the PixlStash tagger at once, as the app
  runs them, with each session's thread count at the default, 4 and 2.
* ``decode``: Pillow against libpixlstash on 12 MP JPEG, PNG, WebP, HEIC and
  AVIF, one picture at a time and as the image embedding task's whole
  preparation. Without libpixlstash, Pillow alone is timed.
* ``app``: ``scripts/bench_inference.py`` on the default device, each model
  through the app's own service.

Memory is macOS's physical footprint, the figure Activity Monitor shows and
the one the system acts on, with the peak over the process's life. While each
run goes, the system's memory pressure level and swap use are sampled.

The results hold no paths and no file names, so they can be pasted as they
are.
"""

from __future__ import annotations

import argparse
import ctypes
import gc
import json
import os
import platform
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import onnx
import onnxruntime as ort
import pillow_heif
from huggingface_hub import hf_hub_download
from onnxruntime.quantization import QuantType, quantize_dynamic
from onnxruntime.transformers.float16 import convert_float_to_float16
from PIL import Image, features

import bench_quant

from pixlstash.utils.accelerator import coreml_session_arguments
from pixlstash.inference.graphs.dinov3 import (
    build_dinov3_tagger,
    pixel_values,
    rope_tables,
)
from pixlstash.tagger_plugins import clip_service, sbert, wd14
from pixlstash.tagger_plugins import pixlstash_tagger as tagger
from pixlstash.tagger_plugins.clip_service import _first_resize, preprocess_image
from pixlstash.utils.model_utils import hub_files_local_first

try:
    import libpixlstash
except ImportError as _exc:  # optional: the decode stage says it was skipped
    libpixlstash = None
    _LIBPIXLSTASH_MISSING = str(_exc)
else:
    _LIBPIXLSTASH_MISSING = None

REPO = Path(__file__).resolve().parent.parent
TEST_PICTURES = REPO / "test-data" / "images"

STAGES = ("providers", "parallel", "concurrency", "decode", "app", "quant")
MODELS = ("clip_image", "clip_text", "sbert", "wd14", "tagger", "face_detect")

#: The tagger's full-picture input side, as the app runs it.
TAGGER_SIDE = tagger.PIXLSTASH_TAGGER_IMAGE_SIZE_FULL
#: SBERT's token count per text; captions are about this long.
SBERT_TOKENS = 64
#: InsightFace's detector input side.
FACE_SIDE = 640

#: name -> settings. ``coreml_gpu`` is what the app uses today.
VARIANTS: dict[str, dict] = {
    "cpu": {"provider": "cpu"},
    "cpu_t4": {"provider": "cpu", "threads": 4},
    "coreml_gpu": {"provider": "coreml", "units": "CPUAndGPU"},
    "coreml_gpu_lowp": {
        "provider": "coreml",
        "units": "CPUAndGPU",
        "extra": {"AllowLowPrecisionAccumulationOnGPU": "1"},
    },
    "coreml_gpu_fast": {
        "provider": "coreml",
        "units": "CPUAndGPU",
        "extra": {"SpecializationStrategy": "FastPrediction"},
    },
    "coreml_gpu_static": {"provider": "coreml", "units": "CPUAndGPU", "static": True},
    "coreml_ane_static": {
        "provider": "coreml",
        "units": "CPUAndNeuralEngine",
        "static": True,
    },
    "coreml_all_static": {"provider": "coreml", "units": "ALL", "static": True},
    # Smaller weights. CoreML computes in float16 on the GPU and the Neural
    # Engine anyway; ONNX Runtime's CPU kernels gain from int8 and 4-bit.
    "coreml_gpu_fp16": {
        "provider": "coreml",
        "units": "CPUAndGPU",
        "precision": "fp16",
    },
    "coreml_gpu_static_fp16": {
        "provider": "coreml",
        "units": "CPUAndGPU",
        "static": True,
        "precision": "fp16",
    },
    "coreml_ane_fp16": {
        "provider": "coreml",
        "units": "CPUAndNeuralEngine",
        "static": True,
        "precision": "fp16",
    },
    "cpu_int8": {"provider": "cpu", "precision": "int8"},
    "cpu_q8": {"provider": "cpu", "precision": "q8"},
    "cpu_q4": {"provider": "cpu", "precision": "q4"},
}

#: Weights per scale in the 4-bit copy, as llama.cpp's Q4_0 and ONNX Runtime's
#: own 4-bit quantizer default to.
Q4_BLOCK = 32

#: (variant, intra-op threads per session) for the concurrency stage.
CONCURRENCY = (
    ("cpu", None),
    ("cpu", 4),
    ("cpu", 2),
    ("coreml_gpu", None),
    ("coreml_gpu", 2),
)

#: (pictures at once, threads per picture, one shared session) for the
#: parallel stage. 0 threads is ONNX Runtime's default, one per core. A
#: shared session holds one copy of the weights however many pictures are in
#: flight; with one thread per picture each call runs on its caller's thread,
#: so the calls share no thread pool.
PARALLEL = (
    (1, 0, False),
    (1, 4, False),
    (4, 1, False),
    (8, 1, False),
    (2, 1, True),
    (4, 1, True),
    (6, 1, True),
    (8, 1, True),
)
#: Weights for the parallel stage: the export's own, and 8-bit.
PARALLEL_PRECISIONS = (None, "q8")

#: The fields of ``struct rusage_info_v4`` after its 16-byte UUID, in order.
_RUSAGE_V4_FIELDS = (
    "user_time",
    "system_time",
    "pkg_idle_wkups",
    "interrupt_wkups",
    "pageins",
    "wired_size",
    "resident_size",
    "phys_footprint",
    "proc_start_abstime",
    "proc_exit_abstime",
    "child_user_time",
    "child_system_time",
    "child_pkg_idle_wkups",
    "child_interrupt_wkups",
    "child_pageins",
    "child_elapsed_abstime",
    "diskio_bytesread",
    "diskio_byteswritten",
    "cpu_time_qos_default",
    "cpu_time_qos_maintenance",
    "cpu_time_qos_background",
    "cpu_time_qos_utility",
    "cpu_time_qos_legacy",
    "cpu_time_qos_user_initiated",
    "cpu_time_qos_user_interactive",
    "billed_system_time",
    "serviced_system_time",
    "logical_writes",
    "lifetime_max_phys_footprint",
    "instructions",
    "cycles",
    "billed_energy",
    "serviced_energy",
    "interval_max_phys_footprint",
    "runnable_time",
)


class _RusageInfoV4(ctypes.Structure):
    _fields_ = [("uuid", ctypes.c_uint8 * 16)] + [
        (name, ctypes.c_uint64) for name in _RUSAGE_V4_FIELDS
    ]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--stages",
        nargs="+",
        # The quantization study takes about 20 minutes; ask for it by name.
        default=[s for s in STAGES if s != "quant"],
        choices=STAGES,
    )
    parser.add_argument(
        "--quant-models",
        nargs="+",
        default=list(bench_quant.MODELS),
        choices=bench_quant.MODELS,
        help="models for the quant stage (default: all)",
    )
    parser.add_argument("--models", nargs="+", default=list(MODELS), choices=MODELS)
    parser.add_argument(
        "--variants",
        nargs="+",
        # Not the Neural Engine by default: its compile runs in Apple's own
        # service, which the time limit cannot stop, and took over 30 minutes.
        default=[
            v for v in VARIANTS if VARIANTS[v].get("units") != "CPUAndNeuralEngine"
        ],
        choices=list(VARIANTS),
    )
    parser.add_argument("--repeats", type=int, default=5, help="timed calls")
    parser.add_argument(
        "--quick", action="store_true", help="2 repeats, 8 s concurrency runs"
    )
    parser.add_argument(
        "--pictures",
        type=Path,
        help="a folder of your own photos for the decode stage (default: "
        "12 MP pictures made from the test pictures); no names are recorded",
    )
    parser.add_argument("--decode-count", type=int, default=6)
    parser.add_argument("--concurrency-seconds", type=float, default=20.0)
    parser.add_argument(
        "--child-timeout",
        type=float,
        default=900.0,
        help="seconds one setting may take before it is stopped and recorded "
        "as timed out (default 900); a CoreML compile can hang",
    )
    parser.add_argument("--out", type=Path, default=Path("bench-apple-silicon.json"))
    parser.add_argument("--child", help=argparse.SUPPRESS)
    parser.add_argument("--work", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.quick:
        args.repeats = 2
        args.concurrency_seconds = 8.0

    if args.child:
        _run_child(args)
        return

    work = Path(tempfile.mkdtemp(prefix="pixlstash-bench-"))
    run: dict = {"system": _system(), "settings": _settings(args)}
    print(_system_line(run["system"]), file=sys.stderr, flush=True)
    try:
        if "providers" in args.stages:
            run["providers"] = _providers_stage(args, work)
        if "parallel" in args.stages:
            run["parallel"] = _parallel_stage(args, work)
        if "concurrency" in args.stages:
            run["concurrency"] = _concurrency_stage(args, work)
        if "decode" in args.stages:
            run["decode"] = _child(args, work, "decode")
        if "app" in args.stages:
            run["app"] = _app_stage(work)
        if "quant" in args.stages:
            run["quant"] = {
                model: _child(args, work, "quant", model=model, timeout=7200)
                for model in args.quant_models
            }
    finally:
        shutil.rmtree(work, ignore_errors=True)
    run = json.loads(_scrub(json.dumps(run)))
    report = _report(run)
    args.out.write_text(json.dumps(run, indent=1) + "\n")
    args.out.with_suffix(".md").write_text(report)
    print(report)
    print(
        f"Wrote {args.out} and {args.out.with_suffix('.md')}.",
        file=sys.stderr,
    )


# --------------------------------------------------------------------------- #
# Stages, run from the parent
# --------------------------------------------------------------------------- #


def _providers_stage(args, work: Path) -> dict:
    results: dict = {}
    # The CPU first: every other setting's outputs are compared with its.
    variants = sorted(args.variants, key=lambda v: v != "cpu")
    precisions = {VARIANTS[v].get("precision") for v in variants} - {None}
    for model in args.models:
        # Made here, so the conversion's memory is not in the runs' peaks.
        for precision in sorted(precisions):
            _precision_copy(model, precision, work)
        results[model] = {}
        for variant in variants:
            results[model][variant] = _child(
                args, work, "provider", model=model, variant=variant
            )
            if VARIANTS[variant]["provider"] == "coreml" and (
                "error" not in results[model][variant]
                and "skipped" not in results[model][variant]
            ):
                # The app's next start: a new process, CoreML's cache filled.
                results[model][variant]["reload"] = _child(
                    args, work, "reload", model=model, variant=variant
                )
                # The compiled model ONNX Runtime cached, loaded by Core ML
                # itself, twice in a row: what a start costs without ONNX
                # Runtime, and whether Core ML's own cache makes the second
                # one quick.
                results[model][variant]["direct"] = [
                    _child(args, work, "direct", model=model, variant=variant)
                    for _ in range(2)
                ]
    return results


def _parallel_stage(args, work: Path) -> dict:
    results = {}
    for precision in PARALLEL_PRECISIONS:
        if precision:
            _precision_copy("clip_image", precision, work)
        for workers, threads, shared in PARALLEL:
            name = (
                f"{precision or 'fp32'}/{workers}x{threads or 'default'}"
                f"{' shared' if shared else ''}"
            )
            results[name] = _child(
                args,
                work,
                "parallel",
                precision=precision,
                workers=workers,
                threads=threads,
                shared=shared,
            )
    return results


def _concurrency_stage(args, work: Path) -> dict:
    return {
        f"{variant}/threads={threads or 'default'}": _child(
            args, work, "concurrency", variant=variant, threads=threads
        )
        for variant, threads in CONCURRENCY
    }


def _app_stage(work: Path) -> dict:
    out = work / "app.json"
    print("... app: scripts/bench_inference.py", file=sys.stderr, flush=True)
    completed = subprocess.run(
        [sys.executable, str(REPO / "scripts" / "bench_inference.py"), "--out", out],
        cwd=str(REPO),
        capture_output=True,
        text=True,
    )
    try:
        data = json.loads(out.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        tail = (completed.stderr or completed.stdout).strip().splitlines()[-3:]
        return {"error": f"no result ({exc}): {' | '.join(tail)}"}
    data.pop("source", None)
    return data


def _child(args, work: Path, kind: str, **params) -> dict:
    """Run one measurement in a fresh interpreter, watching the system."""
    limit = params.pop("timeout", None) or args.child_timeout
    label = " ".join([kind] + [f"{k}={v}" for k, v in params.items()])
    print(f"... {label}", file=sys.stderr, flush=True)
    result = work / f"result-{os.getpid()}-{time.monotonic_ns()}.json"
    spec = {"kind": kind, **params}
    command = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--child",
        json.dumps(spec),
        "--work",
        str(work),
        "--repeats",
        str(args.repeats),
        "--decode-count",
        str(args.decode_count),
        "--concurrency-seconds",
        str(args.concurrency_seconds),
        "--out",
        str(result),
    ]
    if args.pictures:
        command += ["--pictures", str(args.pictures)]
    if args.quick:
        command.append("--quick")
    started = time.perf_counter()
    swap_before = _swap_used_mb()
    pressure = 0
    swap_max = swap_before
    with open(work / "child.log", "w") as log:
        process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT)
        timed_out = False
        try:
            while process.poll() is None:
                if time.perf_counter() - started > limit:
                    process.kill()
                    process.wait()
                    timed_out = True
                    break
                pressure = max(pressure, _pressure_level() or 0)
                swap = _swap_used_mb()
                if swap is not None and (swap_max is None or swap > swap_max):
                    swap_max = swap
                time.sleep(0.5)
        except KeyboardInterrupt:
            # Ctrl+C reaches the child too, but a child inside CoreML's
            # compiler only sees it when the native call returns, which can
            # be many minutes. Kill it, so it does not keep compiling.
            process.kill()
            process.wait()
            raise
    if timed_out:
        data = {"error": f"timed out after {limit:.0f} s; stopped"}
    else:
        try:
            data = json.loads(result.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            tail = (work / "child.log").read_text().strip().splitlines()[-4:]
            data = {"error": f"no result ({exc}): {' | '.join(tail)}"}
    data["wall_s"] = round(time.perf_counter() - started, 1)
    # 1 normal, 2 warning, 4 critical; 0 where the system does not say.
    data["max_memory_pressure"] = pressure
    if swap_before is not None and swap_max is not None:
        data["swap_grew_mb"] = round(swap_max - swap_before)
    print(f"    {_one_line(data)}", file=sys.stderr, flush=True)
    return data


# --------------------------------------------------------------------------- #
# Children
# --------------------------------------------------------------------------- #


def _run_child(args) -> None:
    spec = json.loads(args.child)
    data: dict = {}
    try:
        if spec["kind"] == "provider":
            data = _measure_provider(args, spec["model"], spec["variant"])
        elif spec["kind"] == "parallel":
            data = _measure_parallel(
                args,
                spec["precision"],
                spec["workers"],
                spec["threads"],
                spec["shared"],
            )
        elif spec["kind"] == "concurrency":
            data = _measure_concurrency(args, spec["variant"], spec["threads"])
        elif spec["kind"] == "quant":
            data = bench_quant.study(spec["model"], args.quick, args.repeats)
        elif spec["kind"] == "direct":
            data = _measure_direct(args, spec["model"], spec["variant"])
        elif spec["kind"] == "reload":
            data = _measure_reload(args, spec["model"], spec["variant"])
        elif spec["kind"] == "decode":
            data = _measure_decode(args)
    except Exception as exc:  # noqa: BLE001 - every failure is a result here
        data["error"] = f"{type(exc).__name__}: {exc}"
    args.out.write_text(json.dumps(data))


def _measure_provider(args, model_name: str, variant: str) -> dict:
    settings = VARIANTS[variant]
    if settings["provider"] == "coreml" and (
        "CoreMLExecutionProvider" not in ort.get_available_providers()
    ):
        return {"skipped": "CoreML is not in this ONNX Runtime"}
    model = _model(model_name)
    if settings.get("precision"):
        model["source"] = str(
            _precision_path(args.work, model_name, settings["precision"])
        )
    cache = args.work / f"coreml-{model_name}-{variant}"
    shutil.rmtree(cache, ignore_errors=True)
    cache.mkdir(parents=True)
    data: dict = {"batches": {}, "model_mb": _model_mb(model["source"])}
    batches = model["batches"]
    feeds = {b: model["feed"](b) for b in batches}

    started = time.perf_counter()
    session, coreml = _session(model, settings, feeds[batches[0]], cache, verbose=True)
    data["load_cold_s"] = round(time.perf_counter() - started, 2)
    data["providers"] = session.get_providers()
    data.update(coreml)
    data["coreml_cache_files"] = sum(1 for p in cache.rglob("*") if p.is_file())
    data["mb_after_load"] = _memory()["footprint_mb"]

    outputs = None
    for batch in batches:
        if batch != batches[0] and settings.get("static"):
            # A fixed shape is a session per batch size.
            del session
            gc.collect()
            started = time.perf_counter()
            session, _ = _session(model, settings, feeds[batch], cache)
            data["batches"].setdefault(batch, {})["load_s"] = round(
                time.perf_counter() - started, 2
            )
        entry = data["batches"].setdefault(batch, {})
        started = time.perf_counter()
        outputs = session.run(None, feeds[batch])
        entry["first_ms"] = round((time.perf_counter() - started) * 1000, 1)
        energy_before = _memory().get("billed_energy")
        times = []
        for _ in range(args.repeats):
            started = time.perf_counter()
            session.run(None, feeds[batch])
            times.append(time.perf_counter() - started)
        entry["per_item_ms"] = round(statistics.median(times) * 1000 / batch, 2)
        energy_after = _memory().get("billed_energy")
        if energy_before and energy_after and energy_after > energy_before:
            entry["energy_mj_per_item"] = round(
                (energy_after - energy_before) / 1e6 / (args.repeats * batch), 2
            )
    if "agreement_feeds" in model:
        # More pictures than one batch, for a fairer view of the drift.
        runs = [session.run(None, feed) for feed in model["agreement_feeds"]]
        outputs = [np.concatenate(parts) for parts in zip(*runs)]
    data["agreement"] = _agreement(args.work, model_name, variant, outputs)
    memory = _memory()
    data["mb_after_runs"] = memory["footprint_mb"]
    data["mb_peak"] = memory["peak_footprint_mb"]
    del session, outputs
    gc.collect()
    data["mb_after_release"] = _memory()["footprint_mb"]

    started = time.perf_counter()
    session, _ = _session(model, settings, feeds[batches[0]], cache)
    data["load_cached_s"] = round(time.perf_counter() - started, 2)
    return data


def _measure_reload(args, model_name: str, variant: str) -> dict:
    """Load *model_name* from the CoreML cache the provider run left, in a
    fresh process, and time the load and the first two calls.

    Says where a start's time goes: converting the graph, compiling it for
    the device, or the first call. The kinds of file in the cache say what
    ONNX Runtime keeps there.
    """
    settings = VARIANTS[variant]
    model = _model(model_name)
    if settings.get("precision"):
        model["source"] = str(
            _precision_path(args.work, model_name, settings["precision"])
        )
    cache = args.work / f"coreml-{model_name}-{variant}"
    feed = model["feed"](model["batches"][0])
    started = time.perf_counter()
    session, _ = _session(model, settings, feed, cache)
    data: dict = {"load_s": round(time.perf_counter() - started, 2)}
    for key in ("first_ms", "second_ms"):
        started = time.perf_counter()
        session.run(None, feed)
        data[key] = round((time.perf_counter() - started) * 1000, 1)
    files = [p for p in cache.rglob("*") if p.is_file()]
    data["cache_mb"] = round(sum(p.stat().st_size for p in files) / 2**20, 1)
    data["cache_kinds"] = sorted(
        {part for p in cache.rglob("*") for part in p.suffixes if part}
    )
    data["mb_peak"] = _memory()["peak_footprint_mb"]
    return data


def _measure_direct(args, model_name: str, variant: str) -> dict:
    """Load the Core ML models ONNX Runtime compiled for *variant* with Core
    ML itself (``coremltools``), and time the loads and two calls.

    ONNX Runtime splits a graph into one Core ML model per run of nodes it
    can hand over, with the rest on the CPU between them. Every part is
    loaded here, as ONNX Runtime loads them at a start; the largest is also
    called. Their inputs come from the model description ONNX Runtime keeps
    beside each compiled model, which carries no ``metadata.json``.
    """
    try:
        # Local import: an optional diagnostic, installed by hand on a Mac.
        import coremltools as ct  # noqa: PLC0415
    except ImportError:
        return {"skipped": "coremltools is not installed (pip install coremltools)"}
    cache = args.work / f"coreml-{model_name}-{variant}"
    compiled = list(cache.rglob("*.mlmodelc"))
    if not compiled:
        return {"skipped": "no compiled model in the cache"}
    # A fixed-shape setting has a folder per batch size: take the first
    # compiled, batch 1.
    first = min(compiled, key=lambda p: p.stat().st_mtime)
    group = [p for p in compiled if p.is_relative_to(_shape_folder(cache, first))]

    def size(p: Path) -> int:
        return sum(f.stat().st_size for f in p.rglob("*") if f.is_file())

    units = {
        "CPUAndGPU": ct.ComputeUnit.CPU_AND_GPU,
        "CPUAndNeuralEngine": ct.ComputeUnit.CPU_AND_NE,
        "ALL": ct.ComputeUnit.ALL,
    }[VARIANTS[variant]["units"]]
    data: dict = {
        "parts": len(group),
        "mlmodelc_mb": round(sum(size(p) for p in group) / 2**20, 1),
    }
    loads = []
    models = {}
    started = time.perf_counter()
    for path in group:
        one = time.perf_counter()
        models[path] = ct.models.CompiledMLModel(str(path), compute_units=units)
        loads.append(time.perf_counter() - one)
    data["load_s"] = round(time.perf_counter() - started, 2)
    data["slowest_part_load_s"] = round(max(loads), 2)
    largest = max(group, key=size)
    data["largest_part_mb"] = round(size(largest) / 2**20, 1)
    # What makes the compiled model big. The names are Core ML's own
    # (weights/weight.bin, model.mil, ...), relative to the model folder.
    files = sorted(
        (f for f in largest.rglob("*") if f.is_file()),
        key=lambda f: f.stat().st_size,
        reverse=True,
    )
    data["largest_files"] = {
        str(f.relative_to(largest)): round(f.stat().st_size / 2**20, 1)
        for f in files[:5]
    }
    # The inputs are in the signature of the compiled program's main
    # function: "func main<ios15>(tensor<fp32, [1, 3, 576, 576]> x, ...)".
    program = largest / "model.mil"
    signature = re.search(
        r"func main<[^>]*>\((.*?)\)\s*[\[{]", program.read_text(), re.S
    )
    if signature is None:
        data["skipped_calls"] = "no main function in the compiled program"
        data["mb_peak"] = _memory()["peak_footprint_mb"]
        return data
    dtypes = {"fp32": np.float32, "fp16": np.float16, "int32": np.int32}
    rng = np.random.default_rng(0)
    inputs = {}
    for dtype, shape, name in re.findall(
        r"tensor<(\w+), \[([\d, ]*)\]> (\w+)", signature.group(1)
    ):
        dims = [int(d) for d in shape.split(",") if d.strip()]
        inputs[name] = rng.standard_normal(dims).astype(dtypes.get(dtype, np.float32))
    for key in ("first_ms", "second_ms"):
        started = time.perf_counter()
        models[largest].predict(inputs)
        data[key] = round((time.perf_counter() - started) * 1000, 1)
    data["mb_peak"] = _memory()["peak_footprint_mb"]
    return data


def _shape_folder(cache: Path, path: Path) -> Path:
    """The ``shape-*`` folder under *cache* holding *path*, or *cache*."""
    for parent in path.parents:
        if parent.parent == cache and parent.name.startswith("shape-"):
            return parent
    return cache


def _measure_parallel(
    args, precision: str | None, workers: int, threads: int, shared: bool
) -> dict:
    """CLIP pictures per second with *workers* pictures in flight at once,
    on their own sessions or on one *shared* session."""
    model = _model("clip_image")
    if precision:
        model["source"] = str(_precision_path(args.work, "clip_image", precision))
    feed = model["feed"](1)
    sessions = []
    for _ in range(1 if shared else workers):
        options = ort.SessionOptions()
        if threads:
            options.intra_op_num_threads = threads
        options.inter_op_num_threads = 1
        session = ort.InferenceSession(
            model["source"], options, providers=["CPUExecutionProvider"]
        )
        session.run(None, feed)  # warm up before the clock starts
        sessions.append(session)
    if shared:
        sessions = sessions * workers
    counts = [0] * workers
    stop = threading.Event()

    def work(index: int) -> None:
        while not stop.is_set():
            sessions[index].run(None, feed)
            counts[index] += 1

    pool = [threading.Thread(target=work, args=(i,)) for i in range(workers)]
    started = time.perf_counter()
    for thread in pool:
        thread.start()
    time.sleep(args.concurrency_seconds)
    stop.set()
    for thread in pool:
        thread.join()
    elapsed = time.perf_counter() - started
    return {
        "items_per_s": round(sum(counts) / elapsed, 2),
        "mb_peak": _memory()["peak_footprint_mb"],
    }


def _measure_concurrency(args, variant: str, threads: int | None) -> dict:
    """CLIP, WD14 and the tagger, each on its own thread, for a fixed time."""
    settings = dict(VARIANTS[variant])
    if settings["provider"] == "coreml" and (
        "CoreMLExecutionProvider" not in ort.get_available_providers()
    ):
        return {"skipped": "CoreML is not in this ONNX Runtime"}
    if threads:
        settings["threads"] = threads
    plan = (("clip_image", 1), ("wd14", 4), ("tagger", 1))
    runners = []
    for name, batch in plan:
        model = _model(name)
        feed = model["feed"](batch)
        cache = args.work / f"coreml-{name}-{variant}"
        cache.mkdir(parents=True, exist_ok=True)
        session, _ = _session(model, settings, feed, cache)
        session.run(None, feed)  # compile and warm up before the clock starts
        runners.append((name, batch, session, feed))
    counts = {name: 0 for name, *_ in runners}
    stop = threading.Event()

    def work(name, batch, session, feed):
        while not stop.is_set():
            session.run(None, feed)
            counts[name] += batch

    pool = [threading.Thread(target=work, args=r) for r in runners]
    started = time.perf_counter()
    for thread in pool:
        thread.start()
    time.sleep(args.concurrency_seconds)
    stop.set()
    for thread in pool:
        thread.join()
    elapsed = time.perf_counter() - started
    memory = _memory()
    return {
        "items_per_s": {k: round(v / elapsed, 2) for k, v in counts.items()},
        "mb_peak": memory["peak_footprint_mb"],
    }


def _measure_decode(args) -> dict:
    pillow_heif.register_heif_opener()
    folder = args.work / "decode"
    shutil.rmtree(folder, ignore_errors=True)
    folder.mkdir()
    sources = _decode_sources(args)
    data: dict = {
        "pictures": len(sources),
        "megapixels": round(
            statistics.median(s.width * s.height for s in sources) / 1e6, 1
        ),
        "formats": {},
    }
    if libpixlstash is None:
        # Pillow and the Python preparation are still timed.
        data["libpixlstash"] = f"not installed ({_LIBPIXLSTASH_MISSING})"
    by_format: dict[str, list[Path]] = {}
    for fmt, suffix, options in (
        ("jpeg", ".jpg", {"quality": 90}),
        ("png", ".png", {}),
        ("webp", ".webp", {"quality": 85}),
        ("heic", ".heic", {"quality": 80}),
        ("avif", ".avif", {"quality": 75}),
    ):
        if fmt == "avif" and not features.check("avif"):
            data["formats"][fmt] = {"skipped": "this Pillow cannot write AVIF"}
            continue
        paths = []
        try:
            for i, picture in enumerate(sources):
                path = folder / f"{i}{suffix}"
                picture.save(path, **options)
                paths.append(path)
        except Exception as exc:  # noqa: BLE001 - recorded per format
            data["formats"][fmt] = {"error": f"could not write: {exc}"}
            continue
        by_format[fmt] = paths
        data["formats"][fmt] = {
            "pillow_ms": _median_ms(paths, args.repeats, _pillow_decode)
        }
        if libpixlstash is not None:
            data["formats"][fmt]["libpixlstash_ms"] = _median_ms(
                paths, args.repeats, lambda p: libpixlstash.read(str(p))
            )
    # The image embedding task's whole preparation, on every picture made.
    everything = [p for paths in by_format.values() for p in paths]
    cores = os.cpu_count() or 1
    performance = _sysctl_int("hw.perflevel0.physicalcpu") or cores
    prepare: dict = {}
    started = time.perf_counter()
    with ThreadPoolExecutor(4) as pool:  # the task's preload pool
        list(pool.map(_python_prepare, everything))
    prepare["python_4_threads_ms"] = round(
        (time.perf_counter() - started) * 1000 / len(everything), 1
    )
    for workers in sorted({4, performance, cores}) if libpixlstash else ():
        started = time.perf_counter()
        _, _, errors = libpixlstash.clip_prepare_files(
            [str(p) for p in everything], workers=workers
        )
        prepare[f"libpixlstash_{workers}_workers_ms"] = round(
            (time.perf_counter() - started) * 1000 / len(everything), 1
        )
        if errors:
            prepare[f"libpixlstash_{workers}_workers_errors"] = len(errors)
    data["clip_prepare_per_picture"] = prepare
    return data


# --------------------------------------------------------------------------- #
# Models
# --------------------------------------------------------------------------- #


def _model(name: str) -> dict:
    """``source`` (a path or serialized bytes), ``feed(batch)`` and ``batches``."""
    rng = np.random.default_rng(sum(map(ord, name)))
    pictures = _test_pictures(8)
    if name == "clip_image":
        (path,) = hub_files_local_first(
            clip_service.CLIP_ONNX_REPO,
            [clip_service.CLIP_VISUAL_FILE],
            clip_service.CLIP_ONNX_REVISION,
        )
        # The export takes one picture per call.
        images = [preprocess_image(p)[None].astype(np.float32) for p in pictures]
        return {
            "source": path,
            "batches": [1],
            "feed": lambda b: {"image": images[0]},
            "agreement_feeds": [{"image": image} for image in images],
        }
    if name == "clip_text":
        (path,) = hub_files_local_first(
            clip_service.CLIP_ONNX_REPO,
            [clip_service.CLIP_TEXTUAL_FILE],
            clip_service.CLIP_ONNX_REVISION,
        )
        tokens = np.zeros((1, 77), np.int32)
        tokens[0, 0] = 49406
        tokens[0, 1:13] = rng.integers(300, 40000, 12)
        tokens[0, 13] = 49407
        return {"source": path, "batches": [1], "feed": lambda b: {"text": tokens}}
    if name == "sbert":
        (path,) = hub_files_local_first(
            sbert.SBERT_HF_REPO, [sbert.SBERT_ONNX_FILE], sbert.SBERT_MODEL_REVISION
        )
        ids = rng.integers(1000, 29000, (8, SBERT_TOKENS)).astype(np.int64)
        ids[:, 0], ids[:, -1] = 101, 102

        def feed(b):
            return {
                "input_ids": ids[:b],
                "attention_mask": np.ones_like(ids[:b]),
                "token_type_ids": np.zeros_like(ids[:b]),
            }

        return {"source": path, "batches": [1, 8], "feed": feed}
    if name == "wd14":
        path = hf_hub_download(wd14.WD14_HF_REPO, "model.onnx")
        # 448 px, BGR, 0..255, as the tagger's input; padding is left out.
        images = np.stack(
            [
                np.asarray(p.resize((448, 448), Image.BICUBIC), np.float32)[..., ::-1]
                for p in pictures
            ]
        )
        return {
            "source": path,
            "batches": [1, 8],
            "feed": lambda b: {"input": np.ascontiguousarray(images[:b])},
        }
    if name == "tagger":
        from safetensors.numpy import load_file  # noqa: PLC0415 - only here

        weights = hf_hub_download(
            tagger.PIXLSTASH_TAGGER_HF_REPO,
            tagger.PIXLSTASH_TAGGER_FILENAME,
            revision=tagger.PIXLSTASH_TAGGER_REVISION,
        )
        config_path = hf_hub_download(
            tagger.PIXLSTASH_TAGGER_HF_REPO,
            tagger.PIXLSTASH_TAGGER_HF_CONFIG_FILENAME,
            revision=tagger.PIXLSTASH_TAGGER_REVISION,
        )
        config = json.loads(Path(config_path).read_text())
        proto = build_dinov3_tagger(config, load_file(weights))
        values = pixel_values(pictures[:4], (TAGGER_SIDE, TAGGER_SIDE))
        cos, sin = rope_tables(config, TAGGER_SIDE, TAGGER_SIDE)
        return {
            "source": proto.SerializeToString(),
            "batches": [1, 4],
            "feed": lambda b: {
                "pixel_values": values[:b],
                "rope_cos": cos,
                "rope_sin": sin,
            },
        }
    if name == "face_detect":
        path = _face_detector()
        picture = np.asarray(pictures[0].resize((FACE_SIDE, FACE_SIDE)), np.float32)
        blob = ((picture[..., ::-1] - 127.5) / 128.0).transpose(2, 0, 1)[None]
        input_name = onnx.load(path, load_external_data=False).graph.input[0].name
        return {
            "source": path,
            "batches": [1],
            "feed": lambda b: {input_name: np.ascontiguousarray(blob)},
        }
    raise ValueError(name)


def _precision_path(work: Path, model: str, precision: str) -> Path:
    return work / f"{model}-{precision}.onnx"


def _model_mb(source) -> float:
    size = len(source) if isinstance(source, bytes) else os.path.getsize(source)
    return round(size / 2**20, 1)


def _attention_scores(proto: onnx.ModelProto) -> list[str]:
    """The nodes that compute attention scores, to keep in float32.

    One score in the tagger reaches about 120,000 after scaling, past float16's
    65,504: it became infinity and the softmax NaN. The rest of the network
    stays under 7,000. A score is ``MatMul(query, Transpose(key))``; its
    scaling ``Mul`` and the ``Softmax`` after it are kept with it. Nodes
    without a name are named after their output, which the converter needs.
    """
    for node in proto.graph.node:
        if not node.name:
            node.name = node.output[0]
    made_by = {out: node for node in proto.graph.node for out in node.output}
    used_by: dict[str, list] = {}
    for node in proto.graph.node:
        for name in node.input:
            used_by.setdefault(name, []).append(node)
    keep = []
    for node in proto.graph.node:
        if node.op_type != "MatMul" or len(node.input) < 2:
            continue
        key = made_by.get(node.input[1])
        # The key turned on its last two axes; the values are turned on others.
        perm = (
            next((list(a.ints) for a in key.attribute if a.name == "perm"), None)
            if key is not None and key.op_type == "Transpose"
            else None
        )
        if perm is None or perm[-2:] != [len(perm) - 1, len(perm) - 2]:
            continue
        keep.append(node.name)
        frontier = used_by.get(node.output[0], [])
        while frontier:
            nxt = frontier.pop()
            if nxt.op_type in ("Mul", "Div", "Add", "Softmax"):
                keep.append(nxt.name)
                if nxt.op_type != "Softmax":
                    frontier.extend(used_by.get(nxt.output[0], []))
    return keep


def _precision_copy(model_name: str, precision: str, work: Path) -> None:
    """Write *model_name* with *precision* weights, once per run."""
    target = _precision_path(work, model_name, precision)
    if target.exists():
        return
    source = _model(model_name)["source"]
    proto = (
        onnx.load_model_from_string(source)
        if isinstance(source, bytes)
        else onnx.load(source)
    )
    started = time.perf_counter()
    if precision == "fp16":
        # Inputs and outputs stay float32, so the feeds and the comparison
        # with the CPU's outputs are unchanged.
        proto = convert_float_to_float16(
            proto, keep_io_types=True, node_block_list=_attention_scores(proto)
        )
        onnx.save(proto, target)
    elif precision == "int8":
        # 8-bit weights, one scale per output column; each activation is
        # quantized as it arrives.
        plain = work / f"{model_name}-fp32.onnx"
        onnx.save(proto, plain)
        quantize_dynamic(
            plain,
            target,
            weight_type=QuantType.QInt8,
            per_channel=True,
            op_types_to_quantize=["MatMul", "Gemm"],
            extra_options={"MatMulConstBOnly": True},
        )
        plain.unlink()
    elif precision in ("q8", "q4"):
        onnx.save(_nbit_matmuls(proto, int(precision[1:])), target)
    else:
        raise ValueError(precision)
    print(
        f"... made the {precision} copy of {model_name} in "
        f"{time.perf_counter() - started:.0f} s, {_model_mb(str(target))} MB",
        file=sys.stderr,
        flush=True,
    )


def _nbit_matmuls(proto: onnx.ModelProto, bits: int) -> onnx.ModelProto:
    """Each MatMul or plain Gemm with a constant 2-D weight as ``MatMulNBits``.

    Symmetric, weight-only: per block of :data:`Q4_BLOCK` weights along K,
    one float32 scale, and values around the operator's default zero point
    (8 for 4 bits, 128 for 8). Activations stay float32, so a model with a
    few huge activations, as CLIP's text side has, is not hurt by them.
    Everything else stays as it is.
    """
    top = (1 << (bits - 1)) - 1  # 7 or 127
    zero = 1 << (bits - 1)
    graph = proto.graph
    weights = {init.name: init for init in graph.initializer}
    uses: dict[str, int] = {}
    for node in graph.node:
        for name in node.input:
            uses[name] = uses.get(name, 0) + 1
    nodes, dropped = [], set()
    for node in graph.node:
        weight = weights.get(node.input[1]) if len(node.input) > 1 else None
        attrs = {a.name: onnx.helper.get_attribute_value(a) for a in node.attribute}
        plain_gemm = node.op_type == "Gemm" and (
            attrs.get("alpha", 1.0) == 1.0
            and attrs.get("beta", 1.0) == 1.0
            and not attrs.get("transA", 0)
        )
        if (
            weight is None
            or len(weight.dims) != 2
            or weight.data_type != onnx.TensorProto.FLOAT
            or not (node.op_type == "MatMul" or plain_gemm)
        ):
            nodes.append(node)
            continue
        w = onnx.numpy_helper.to_array(weight).astype(np.float32)
        # MatMulNBits holds the weight as (N, K): one row per output.
        rows = w if node.op_type == "Gemm" and attrs.get("transB", 0) else w.T
        n, k = rows.shape
        blocks = -(-k // Q4_BLOCK)
        padded = np.zeros((n, blocks * Q4_BLOCK), np.float32)
        padded[:, :k] = rows
        padded = padded.reshape(n, blocks, Q4_BLOCK)
        scales = np.abs(padded).max(axis=2) / top
        scales[scales == 0] = 1.0
        q = np.clip(np.rint(padded / scales[..., None]) + zero, 0, 2 * zero - 1)
        q = q.astype(np.uint8)
        packed = q if bits == 8 else (q[..., 0::2] | (q[..., 1::2] << 4))
        stem = node.name or weight.name
        b_name, s_name = f"{stem}__q", f"{stem}__q_scales"
        graph.initializer.extend(
            [
                onnx.numpy_helper.from_array(packed, b_name),
                onnx.numpy_helper.from_array(scales.astype(np.float32), s_name),
            ]
        )
        product = (
            node.output[0]
            if node.op_type == "MatMul" or len(node.input) < 3
            else f"{stem}__q_out"
        )
        nodes.append(
            onnx.helper.make_node(
                "MatMulNBits",
                [node.input[0], b_name, s_name],
                [product],
                name=f"{stem}__q_matmul",
                domain="com.microsoft",
                K=k,
                N=n,
                bits=bits,
                # Multiply in int8, each block of activations scaled on its
                # own. The default turns the weights back into float32 on
                # every call, which was 2 to 4 times slower on x86-64.
                accuracy_level=4,
                block_size=Q4_BLOCK,
            )
        )
        if product != node.output[0]:
            nodes.append(
                onnx.helper.make_node(
                    "Add",
                    [product, node.input[2]],
                    [node.output[0]],
                    name=f"{stem}__q_bias",
                )
            )
        uses[weight.name] -= 1
        if uses[weight.name] == 0:
            dropped.add(weight.name)
    del graph.node[:]
    graph.node.extend(nodes)
    kept = [init for init in graph.initializer if init.name not in dropped]
    del graph.initializer[:]
    graph.initializer.extend(kept)
    if not any(o.domain == "com.microsoft" for o in proto.opset_import):
        proto.opset_import.append(onnx.helper.make_opsetid("com.microsoft", 1))
    return proto


def _face_detector() -> str:
    """The detector of the default ``buffalo_l`` pack, fetched as the app does."""
    from insightface.app import FaceAnalysis  # noqa: PLC0415 - only here

    from pixlstash.utils.insightface_model_utils import (  # noqa: PLC0415
        insightface_root,
    )

    root = insightface_root()
    FaceAnalysis(
        name="buffalo_l",
        root=root,
        allowed_modules=["detection"],
        providers=["CPUExecutionProvider"],
    )
    found = sorted((Path(root) / "models" / "buffalo_l").glob("det_*.onnx"))
    if not found:
        raise FileNotFoundError("the buffalo_l pack has no detector")
    return str(found[0])


def _session(
    model: dict, settings: dict, feed: dict, cache: Path, verbose: bool = False
):
    """The session for *settings*, and what CoreML said it took of the graph."""
    options = ort.SessionOptions()
    if settings.get("threads"):
        options.intra_op_num_threads = settings["threads"]
    if settings["provider"] == "cpu":
        return (
            ort.InferenceSession(
                model["source"], options, providers=["CPUExecutionProvider"]
            ),
            {},
        )
    if settings.get("static"):
        # ONNX Runtime names its CoreML cache after the model, not the input
        # shapes, so each fixed shape needs its own folder. Sharing one, a
        # batch of 4 loaded the model compiled for 1 and failed.
        shapes = "_".join("x".join(map(str, np.shape(v))) for v in feed.values())
        cache = cache / f"shape-{shapes}"
        cache.mkdir(parents=True, exist_ok=True)
    coreml = {
        "ModelFormat": "MLProgram",
        "MLComputeUnits": settings["units"],
        "ModelCacheDirectory": str(cache),
        **settings.get("extra", {}),
    }
    if settings.get("static"):
        coreml["RequireStaticInputShapes"] = "1"
        for name, size in _free_dimensions(model["source"], feed).items():
            options.add_free_dimension_override_by_name(name, size)
    # CoreML reports how much of the graph it takes at INFO, on stderr, and
    # each node it refuses at VERBOSE.
    options.log_severity_level = 0 if verbose else 1
    with _captured_stderr() as captured:
        providers = [("CoreMLExecutionProvider", coreml), "CPUExecutionProvider"]
        session = ort.InferenceSession(
            model["source"],
            options,
            providers=providers,
            **coreml_session_arguments(providers),
        )
    return session, _coreml_coverage(captured.read())


def _free_dimensions(source, feed: dict) -> dict[str, int]:
    """Each named dimension of the inputs, set to its size in *feed*."""
    proto = (
        onnx.load_model_from_string(source)
        if isinstance(source, bytes)
        else onnx.load(source, load_external_data=False)
    )
    sizes = {}
    for graph_input in proto.graph.input:
        if graph_input.name not in feed:
            continue
        dims = graph_input.type.tensor_type.shape.dim
        for axis, dim in enumerate(dims):
            if dim.dim_param:
                sizes[dim.dim_param] = int(feed[graph_input.name].shape[axis])
    return sizes


def _coreml_coverage(log: str) -> dict:
    match = re.search(
        r"number of partitions supported by CoreML: (\d+).*?"
        r"number of nodes in the graph: (\d+).*?"
        r"number of nodes supported by CoreML: (\d+)",
        log,
        re.S,
    )
    refused: dict[str, int] = {}
    for op in re.findall(r"Operator type: \[(\w+)\][^\n]*supported: \[0\]", log):
        refused[op] = refused.get(op, 0) + 1
    if match:
        partitions, nodes, taken = map(int, match.groups())
        result = {"coreml_partitions": partitions, "coreml_nodes": f"{taken}/{nodes}"}
        if refused:
            result["coreml_refused"] = refused
        else:
            # The pattern above did not match this build's wording: keep the
            # raw lines about refused nodes, to read them by hand.
            result["coreml_refusal_lines"] = [
                line
                for line in log.splitlines()
                if re.search(r"(?i)not supported|supported: \[0\]|unsupported", line)
            ][:30]
        return result
    lines = [line for line in log.splitlines() if "CoreML" in line]
    return {"coreml_log": lines[:12]}


def _agreement(work: Path, model: str, variant: str, outputs) -> dict | None:
    """How far *outputs* are from the CPU's, on the same input."""
    reference = work / f"reference-{model}.npz"
    if variant == "cpu":
        np.savez(reference, *outputs)
        return None
    if not reference.exists():
        return None
    saved = np.load(reference)
    result = {}
    for i, out in enumerate(outputs):
        want = saved[f"arr_{i}"].astype(np.float64)
        got = np.asarray(out, np.float64)
        rows_want = want.reshape(len(want), -1)
        rows_got = got.reshape(len(got), -1)
        cos = (rows_want * rows_got).sum(1) / (
            np.linalg.norm(rows_want, axis=1) * np.linalg.norm(rows_got, axis=1) + 1e-12
        )
        result[f"out{i}"] = {
            "min_cosine": round(float(cos.min()), 6),
            "max_abs_diff": float(f"{np.abs(want - got).max():.3g}"),
        }
    if model == "wd14":
        # Tags the app would show differently at its 0.35 threshold.
        result["tag_flips_at_0.35"] = int(
            ((saved["arr_0"] >= 0.35) != (outputs[0] >= 0.35)).sum()
        )
    return result


class _captured_stderr:
    """Collect what native code writes to file descriptor 2."""

    def __enter__(self):
        sys.stderr.flush()
        self._file = tempfile.TemporaryFile(mode="w+")
        self._saved = os.dup(2)
        os.dup2(self._file.fileno(), 2)
        return self

    def __exit__(self, *exc):
        sys.stderr.flush()
        os.dup2(self._saved, 2)
        os.close(self._saved)
        return False

    def read(self) -> str:
        self._file.seek(0)
        text = self._file.read()
        self._file.close()
        return text


# --------------------------------------------------------------------------- #
# Pictures
# --------------------------------------------------------------------------- #


def _test_pictures(count: int) -> list[Image.Image]:
    """The largest test pictures, as RGB."""
    paths = sorted(TEST_PICTURES.glob("*.jpg"))
    sized = sorted(paths, key=lambda p: -Image.open(p).size[0] * Image.open(p).size[1])
    return [Image.open(p).convert("RGB") for p in sized[:count]]


def _decode_sources(args) -> list[Image.Image]:
    if args.pictures:
        found = [
            p
            for p in sorted(args.pictures.iterdir())
            if p.suffix.lower() in {".jpg", ".jpeg", ".png", ".heic", ".webp"}
        ][: args.decode_count]
        if not found:
            raise FileNotFoundError("no .jpg, .png, .heic or .webp in --pictures")
        return [Image.open(p).convert("RGB") for p in found]
    # A phone photo's size. Upscaled pictures are smooth and decode faster
    # than a photo, so some sensor-like grain is added.
    rng = np.random.default_rng(7)
    made = []
    for i, base in enumerate(_test_pictures(2) * args.decode_count):
        if len(made) == args.decode_count:
            break
        big = np.asarray(base.resize((4032, 3024), Image.LANCZOS), np.int16)
        big = big + rng.normal(0, 4, big.shape).astype(np.int16)
        picture = Image.fromarray(np.clip(big, 0, 255).astype(np.uint8))
        made.append(picture.transpose(Image.FLIP_LEFT_RIGHT) if i % 2 else picture)
    return made


def _pillow_decode(path: Path) -> None:
    with Image.open(path) as image:
        image.convert("RGB")


def _python_prepare(path: Path) -> None:
    """What the image embedding task did with each picture in Python, before
    libpixlstash: the decode, the perceptual hash and CLIP's preprocessing."""
    with Image.open(path) as image:
        rgb = image.convert("RGB")
    grey = rgb.convert("L").resize((9, 8), Image.Resampling.LANCZOS)
    pixels = np.asarray(grey, dtype=np.int16)
    (pixels[:, 1:] > pixels[:, :-1]).flatten()
    small = _first_resize(rgb)
    preprocess_image(
        rgb if small.width * small.height >= rgb.width * rgb.height else small
    )


def _median_ms(paths: list[Path], repeats: int, decode) -> float:
    times = []
    for _ in range(max(1, repeats // 2)):
        for path in paths:
            started = time.perf_counter()
            decode(path)
            times.append(time.perf_counter() - started)
    return round(statistics.median(times) * 1000, 1)


# --------------------------------------------------------------------------- #
# The system
# --------------------------------------------------------------------------- #


def _memory() -> dict:
    """The process's physical footprint, its peak, and the energy it was billed."""
    info = _rusage()
    if info is not None:
        return {
            "footprint_mb": round(info.phys_footprint / 2**20),
            "peak_footprint_mb": round(info.lifetime_max_phys_footprint / 2**20),
            "billed_energy": info.billed_energy or None,
        }
    import resource  # noqa: PLC0415 - the fallback off macOS

    peak_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    try:
        import psutil  # noqa: PLC0415

        rss = psutil.Process().memory_info().rss
    except ImportError:
        rss = peak_kb * 1024
    return {
        "footprint_mb": round(rss / 2**20),
        "peak_footprint_mb": round(peak_kb / 1024),
    }


def _rusage() -> _RusageInfoV4 | None:
    if sys.platform != "darwin":
        return None
    try:
        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        info = _RusageInfoV4()
        # RUSAGE_INFO_V4 = 4
        if libc.proc_pid_rusage(os.getpid(), 4, ctypes.byref(info)) != 0:
            return None
        return info
    except (OSError, AttributeError):
        return None


def _sysctl(name: str) -> str | None:
    if sys.platform != "darwin":
        return None
    try:
        out = subprocess.run(
            ["sysctl", "-n", name], capture_output=True, text=True, timeout=5
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() or None


def _sysctl_int(name: str) -> int | None:
    value = _sysctl(name)
    return int(value) if value and value.isdigit() else None


def _pressure_level() -> int | None:
    return _sysctl_int("kern.memorystatus_vm_pressure_level")


def _swap_used_mb() -> float | None:
    value = _sysctl("vm.swapusage")
    match = re.search(r"used = ([\d.]+)M", value or "")
    return float(match.group(1)) if match else None


def _system() -> dict:
    memsize = _sysctl_int("hw.memsize")
    return {
        "chip": _sysctl("machdep.cpu.brand_string") or platform.processor(),
        "memory_gb": round(memsize / 2**30, 1) if memsize else None,
        "performance_cores": _sysctl_int("hw.perflevel0.physicalcpu"),
        "efficiency_cores": _sysctl_int("hw.perflevel1.physicalcpu"),
        "cpus": os.cpu_count(),
        "os": f"macOS {platform.mac_ver()[0]}"
        if sys.platform == "darwin"
        else platform.platform(),
        "machine": platform.machine(),
        "python": platform.python_version(),
        "onnxruntime": ort.__version__,
        "providers": ort.get_available_providers(),
        "numpy": np.__version__,
        "pillow": Image.__version__,
        "libpixlstash": getattr(libpixlstash, "__version__", None),
        "commit": _commit(),
    }


def _settings(args) -> dict:
    return {
        "stages": args.stages,
        "models": args.models,
        "variants": args.variants,
        "repeats": args.repeats,
        "own_pictures": bool(args.pictures),
        "concurrency_seconds": args.concurrency_seconds,
    }


def _commit() -> str | None:
    try:
        out = subprocess.run(
            ["git", "-C", str(REPO), "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() or None


def _scrub(text: str) -> str:
    """Leave no home folder or temporary path in the results."""
    for path, name in (
        (tempfile.gettempdir(), "<tmp>"),
        (str(REPO), "<checkout>"),
        (str(Path.home()), "~"),
    ):
        text = text.replace(path, name)
    return text


# --------------------------------------------------------------------------- #
# Reporting
# --------------------------------------------------------------------------- #


def _system_line(system: dict) -> str:
    return (
        f"{system['chip']}, {system['memory_gb']} GB, "
        f"{system['performance_cores']}P+{system['efficiency_cores']}E, "
        f"{system['os']}, onnxruntime {system['onnxruntime']}"
    )


def _coreml_cell(data: dict) -> str:
    """CoreML's share of the graph: its nodes, the parts they make, and the
    node types it refused, which are what split the graph."""
    if "coreml_nodes" not in data:
        return ""
    cell = data["coreml_nodes"]
    if data.get("coreml_partitions"):
        cell += f" in {data['coreml_partitions']} parts"
    refused = data.get("coreml_refused")
    if refused:
        cell += "; CPU: " + ", ".join(
            f"{op} x{n}" for op, n in sorted(refused.items(), key=lambda kv: -kv[1])
        )
    return cell


def _one_line(data: dict) -> str:
    if "error" in data or "skipped" in data:
        return data.get("error") or data["skipped"]
    keys = (
        "model_mb",
        "load_s",
        "first_ms",
        "second_ms",
        "load_cold_s",
        "load_cached_s",
        "mb_peak",
        "items_per_s",
        "wall_s",
    )
    line = {k: data[k] for k in keys if k in data}
    if "batches" in data:
        line["ms_per_item"] = {
            batch: entry.get("per_item_ms") for batch, entry in data["batches"].items()
        }
    return json.dumps(line)


def _report(run: dict) -> str:
    lines = ["# PixlStash on Apple Silicon", "", _system_line(run["system"]), ""]
    for model, variants in run.get("providers", {}).items():
        lines += [
            f"## {model}",
            "",
            "| setting | cold load s | cached load s | ms/item (batch) | peak MB "
            "| CoreML nodes | min cosine vs CPU | pressure |",
            "|---|---|---|---|---|---|---|---|",
        ]
        for variant, data in variants.items():
            if "error" in data or "skipped" in data:
                reason = (data.get("error") or data["skipped"])[:90]
                lines.append(f"| {variant} | {reason} |||||||")
                continue
            per_item = ", ".join(
                f"{e.get('per_item_ms')} ({b})" for b, e in data["batches"].items()
            )
            agreement = data.get("agreement") or {}
            cosines = [
                v["min_cosine"] for v in agreement.values() if isinstance(v, dict)
            ]
            lines.append(
                f"| {variant} | {data['load_cold_s']} | {data['load_cached_s']} "
                f"| {per_item} | {data['mb_peak']} | {_coreml_cell(data)} "
                f"| {min(cosines) if cosines else ''} "
                f"| {data['max_memory_pressure']} |"
            )
        lines.append("")
    reloads = []
    for model, variants in run.get("providers", {}).items():
        for variant, data in variants.items():
            if isinstance(data.get("reload"), dict):
                reloads.append((f"{model}/{variant}", data["reload"]))
            for i, direct in enumerate(data.get("direct") or [], 1):
                reloads.append((f"{model}/{variant}, Core ML direct #{i}", direct))
    if reloads:
        lines += [
            "## CoreML on the next start (fresh process, cache filled)",
            "",
            "| model / setting | load s | first call ms | second call ms "
            "| cache MB | in the cache | peak MB |",
            "|---|---|---|---|---|---|---|",
        ]
        for label, data in reloads:
            if "load_s" not in data:
                lines.append(f"| {label} | {_one_line(data)[:90]} ||||||")
                continue
            kinds = " ".join(data.get("cache_kinds", []))
            if "parts" in data:
                kinds = (
                    f"{data['parts']} Core ML models, slowest "
                    f"{data['slowest_part_load_s']} s, largest "
                    f"{data['largest_part_mb']} MB"
                )
                if data.get("largest_files"):
                    kinds += ": " + ", ".join(
                        f"{name} {mb} MB" for name, mb in data["largest_files"].items()
                    )
            size = data.get("cache_mb", data.get("mlmodelc_mb", ""))
            lines.append(
                f"| {label} | {data['load_s']} "
                f"| {data.get('first_ms', data.get('skipped_calls', ''))} "
                f"| {data.get('second_ms', '')} | {size} | {kinds} | {data['mb_peak']} |"
            )
        lines.append("")
    if "quant" in run:
        lines += bench_quant.report_lines(run["quant"])
    if "parallel" in run:
        lines += [
            "## CLIP on the CPU: pictures at once x threads each",
            "",
            "| weights / setting | pictures per s | peak MB | pressure |",
            "|---|---|---|---|",
        ]
        for name, data in run["parallel"].items():
            if "items_per_s" not in data:
                lines.append(f"| {name} | {_one_line(data)[:90]} |||")
                continue
            lines.append(
                f"| {name} | {data['items_per_s']} | {data['mb_peak']} "
                f"| {data['max_memory_pressure']} |"
            )
        lines.append("")
    if "concurrency" in run:
        lines += [
            "## Three models at once (items/s)",
            "",
            "| setting | clip_image | wd14 | tagger | peak MB | pressure |",
            "|---|---|---|---|---|---|",
        ]
        for name, data in run["concurrency"].items():
            if "items_per_s" not in data:
                lines.append(f"| {name} | {_one_line(data)[:90]} |||||")
                continue
            rate = data["items_per_s"]
            lines.append(
                f"| {name} | {rate['clip_image']} | {rate['wd14']} | {rate['tagger']} "
                f"| {data['mb_peak']} | {data['max_memory_pressure']} |"
            )
        lines.append("")
    decode = run.get("decode")
    if decode:
        lines += ["## Decoding", ""]
        if "formats" in decode:
            lines += [
                f"{decode['pictures']} pictures, {decode['megapixels']} MP.",
                "",
                "| format | Pillow ms | libpixlstash ms |",
                "|---|---|---|",
            ]
            for fmt, data in decode["formats"].items():
                lines.append(
                    f"| {fmt} | {data.get('pillow_ms', data.get('skipped', data.get('error')))} "
                    f"| {data.get('libpixlstash_ms', '')} |"
                )
            lines += ["", "Embedding preparation, ms per picture:", ""]
            for name, value in decode.get("clip_prepare_per_picture", {}).items():
                lines.append(f"- {name}: {value}")
        else:
            lines.append(_one_line(decode))
        lines.append("")
    if "app" in run:
        lines += ["## App services", "", "```", json.dumps(run["app"], indent=1), "```"]
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    main()
