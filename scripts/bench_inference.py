"""Time PixlStash's models the way the app runs them, one model per process.

Run it on two checkouts to compare them, for example ``develop`` (PyTorch)
against a branch that moved a model to ONNX Runtime::

    git archive origin/develop | tar -x -C /tmp/pixlstash-develop
    python scripts/bench_inference.py --out after.json
    python scripts/bench_inference.py --source /tmp/pixlstash-develop --out before.json
    python scripts/bench_inference.py --compare before.json after.json

``--source`` only chooses which ``pixlstash`` package is imported; the script
itself can come from either checkout. Each model runs in a fresh process, so
its import, load and memory are its own. The models come from the app's own
model folder and Hugging Face cache, and a model that is missing is
downloaded the way the app would download it.

For each model it records:

* ``import_s``: importing the service's module;
* ``load_s``: loading the model;
* ``first_s``: the first call, which includes any lazy compile (CoreML);
* ``per_item_ms``: the median over ``--repeats`` warm calls, per picture or text;
* ``peak_rss_mb``: the process's peak resident memory;
* ``gpu_peak_mb``: the process's peak memory on an NVIDIA card, from NVML.

Parity between the two implementations is tested elsewhere
(``tests/test_onnx_graphs.py`` and the per-model tests); this measures cost.
"""

from __future__ import annotations

import argparse
import inspect
import json
import os
import platform
import resource
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

REPO = Path(__file__).resolve().parent.parent

#: Run by default. ``depth_pro`` takes about a minute per picture on a CPU and
#: up to 7 GB, and ``florence_large`` downloads 3.3 GB, so they are opt-in.
DEFAULT_MODELS = (
    "clip_image",
    "clip_text",
    "sbert",
    "tagger",
    "florence_base",
    "segformer_ade",
    "depth_anything",
    "face_parser",
    "pose_fit",
)
OPTIONAL_MODELS = ("florence_large", "depth_pro")

TEXTS = [
    "a woman in a red coat walking a dog",
    "close-up portrait with soft window light",
    "two people sitting on a bench in a park",
    "a mountain lake at sunset",
    "blurry photo of a city street at night",
    "a cat sleeping on a sofa",
    "studio shot of a man in a black suit",
    "children playing football on a beach",
]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--source", type=Path, default=REPO, help="checkout to import pixlstash from"
    )
    parser.add_argument("--device", default="auto", help="cpu, cuda, mps or auto")
    parser.add_argument(
        "--models",
        nargs="+",
        default=list(DEFAULT_MODELS),
        help=f"any of {DEFAULT_MODELS + OPTIONAL_MODELS}",
    )
    parser.add_argument(
        "--pictures",
        type=Path,
        default=None,
        help="folder of .jpg/.png pictures (default: the checkout's test-data/images)",
    )
    parser.add_argument(
        "--count", type=int, default=8, help="pictures (or texts) per call"
    )
    parser.add_argument("--repeats", type=int, default=3, help="warm calls to time")
    parser.add_argument("--out", type=Path, help="write the results as JSON")
    parser.add_argument(
        "--compare",
        nargs=2,
        type=Path,
        metavar=("BEFORE", "AFTER"),
        help="print two result files side by side and exit",
    )
    parser.add_argument("--one", help=argparse.SUPPRESS)
    parser.add_argument("--result", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()

    if args.compare:
        print(_compare(*(json.loads(p.read_text()) for p in args.compare)))
        return
    if args.one:
        _run_one(args)
        return

    unknown = set(args.models) - set(DEFAULT_MODELS + OPTIONAL_MODELS)
    if unknown:
        parser.error(f"unknown models: {sorted(unknown)}")
    run = {
        "source": str(args.source.resolve()),
        "commit": _commit(args.source),
        "device": args.device,
        "host": f"{platform.system()} {platform.machine()}, {os.cpu_count()} CPUs",
        "count": args.count,
        "repeats": args.repeats,
        "results": {},
    }
    for name in args.models:
        print(f"... {name}", file=sys.stderr, flush=True)
        run["results"][name] = _in_fresh_process(args, name)
        print(f"    {json.dumps(run['results'][name])}", file=sys.stderr, flush=True)
    print(_table(run))
    if args.out:
        args.out.write_text(json.dumps(run, indent=1) + "\n")


def _in_fresh_process(args, name: str) -> dict:
    """Run one model in its own interpreter and return what it measured."""
    result = (
        Path(os.environ.get("TMPDIR", "/tmp"))
        / f"pixlstash-bench-{os.getpid()}-{name}.json"
    )
    command = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--one",
        name,
        "--source",
        str(args.source),
        "--device",
        args.device,
        "--count",
        str(args.count),
        "--repeats",
        str(args.repeats),
        "--result",
        str(result),
    ]
    if args.pictures:
        command += ["--pictures", str(args.pictures)]
    # The checkout first; anything already on PYTHONPATH (extra packages the
    # checkout needs) after it.
    path = [str(args.source.resolve()), os.environ.get("PYTHONPATH", "")]
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(p for p in path if p))
    completed = subprocess.run(
        command, env=env, cwd=str(args.source), capture_output=True, text=True
    )
    try:
        data = json.loads(result.read_text())
        result.unlink()
        return data
    except (OSError, json.JSONDecodeError) as exc:
        tail = (completed.stderr or completed.stdout).strip().splitlines()[-3:]
        return {"error": f"the run left no result ({exc}): {' | '.join(tail)}"}


def _run_one(args) -> None:
    """Measure one model in this process and write the result file."""
    pictures = _pictures(
        args.pictures or args.source / "test-data" / "images", args.count
    )
    gpu = _GpuPeak()
    data: dict = {}
    try:
        bench = BENCHES[args.one]
        started = time.perf_counter()
        load, call, items = bench(args, pictures)  # imports happen here
        data["import_s"] = round(time.perf_counter() - started, 2)
        gpu.start()
        started = time.perf_counter()
        load()
        data["load_s"] = round(time.perf_counter() - started, 2)
        started = time.perf_counter()
        call()
        data["first_s"] = round(time.perf_counter() - started, 2)
        times = []
        for _ in range(args.repeats):
            started = time.perf_counter()
            call()
            times.append(time.perf_counter() - started)
        data["per_item_ms"] = round(1000 * statistics.median(times) / items, 1)
        data["items"] = items
    except Exception as exc:
        data["error"] = f"{type(exc).__name__}: {exc}"[:300]
        print(f"{args.one} failed: {data['error']}", file=sys.stderr)
    finally:
        data["peak_rss_mb"] = _peak_rss_mb()
        peak = gpu.stop()
        if peak is not None:
            data["gpu_peak_mb"] = peak
    args.result.write_text(json.dumps(data))


# Each bench imports from the chosen checkout, so its imports are local, and
# returns (load, call, items per call).


def _device(args) -> str:
    from pixlstash.utils.accelerator import resolve_device

    return resolve_device(args.device)


def _bench_clip_image(args, pictures):
    from pixlstash.tagger_plugins.clip_service import ClipService

    service = ClipService(device=_device(args))
    images = [Image.open(p).convert("RGB") for p in pictures]
    return service.ensure_ready, lambda: service.encode_image_batch(images), len(images)


def _bench_clip_text(args, pictures):
    from pixlstash.tagger_plugins.clip_service import ClipService

    service = ClipService(device=_device(args))
    texts = TEXTS[: args.count]
    return service.ensure_ready, lambda: service.encode_texts(texts), len(texts)


def _bench_sbert(args, pictures):
    from pixlstash.tagger_plugins.sbert import SBertService

    service = SBertService(device=_device(args))
    texts = TEXTS[: args.count]
    return service.ensure_ready, lambda: service.encode(texts), len(texts)


def _bench_tagger(args, pictures):
    from pixlstash.services.builtin_models import builtin_model_dir
    from pixlstash.tagger_plugins.pixlstash_tagger import PixlStashTaggerService

    service = PixlStashTaggerService(
        device=_device(args),
        model_dir=builtin_model_dir(),
        batch_size_fn=lambda: args.count,
    )
    items = [(str(p), Image.open(p).convert("RGB")) for p in pictures]

    def load():
        if service.needs_download():
            service.download()
        service.init()

    return load, lambda: service.tag_and_score_items(items), len(items)


def _florence(variant):
    def bench(args, pictures):
        from pixlstash.tagger_plugins.florence2 import Florence2Service

        service = Florence2Service(device=_device(args))
        service.set_model_variant(variant)
        paths = [str(p) for p in pictures]
        return (
            service.ensure_ready,
            lambda: service.generate_captions_batch(paths),
            len(paths),
        )

    return bench


def _bench_segformer_ade(args, pictures):
    from pixlstash.studio_figures import room

    images = [Image.open(p).convert("RGB") for p in pictures]
    return (
        (lambda: room.parse(images[0], room.ADE_MODEL)),
        (lambda: [room.parse(i, room.ADE_MODEL) for i in images]),
        len(images),
    )


def _bench_depth_anything(args, pictures):
    from pixlstash.studio_figures import room

    images = [Image.open(p).convert("RGB") for p in pictures]
    return (
        (lambda: room.depth_rel(images[0])),
        (lambda: [room.depth_rel(i) for i in images]),
        len(images),
    )


def _bench_depth_pro(args, pictures):
    from pixlstash.studio_figures import room

    image = Image.open(pictures[0]).convert("RGB")
    return (lambda: room.depth_pro(image)), (lambda: room.depth_pro(image)), 1


class _Face:
    """A face with landmarks only where the hair finder reads them: the
    forehead (10) and the chin (152), centred in the picture."""

    def __init__(self, width: int, height: int) -> None:
        self.pts = np.zeros((478, 3), np.float32)
        self.pts[10, :2] = (width / 2, height * 0.35)
        self.pts[152, :2] = (width / 2, height * 0.6)


def _bench_face_parser(args, pictures):
    from pixlstash.skin_detail import face_parser

    images = [cv2.imread(str(p)) for p in pictures]
    faces = [_Face(i.shape[1], i.shape[0]) for i in images]
    hair = (17,)

    def call():
        for image, face in zip(images, faces):
            face_parser.parse_hair(image, face, hair)

    return (
        (lambda: face_parser.parse_hair(images[0], faces[0], hair)),
        call,
        len(images),
    )


def _bench_pose_fit(args, pictures):
    from pixlstash.studio_figures import figures

    # The people come from this script's checkout, so an older --source that
    # lacks the file still fits the same poses.
    reference = json.loads(
        (REPO / "tests" / "regression" / "anny_body_reference.json").read_text()
    )
    people = [fit["person"] for fit in reference["fits"]]
    # The torch version also took Anny's local changes, which the app always
    # passed empty.
    extra = ({},) if "lc" in inspect.signature(figures._phenotype).parameters else ()

    def call():
        for person in people:
            phenotype, _rest = figures._phenotype(person, *extra)
            figures._pose(person, phenotype, *extra)

    return (lambda: figures._phenotype(people[0], *extra)), call, len(people)


BENCHES = {
    "clip_image": _bench_clip_image,
    "clip_text": _bench_clip_text,
    "sbert": _bench_sbert,
    "tagger": _bench_tagger,
    "florence_base": _florence("base"),
    "florence_large": _florence("large-ft"),
    "segformer_ade": _bench_segformer_ade,
    "depth_anything": _bench_depth_anything,
    "depth_pro": _bench_depth_pro,
    "face_parser": _bench_face_parser,
    "pose_fit": _bench_pose_fit,
}


class _GpuPeak:
    """Samples this process's memory on NVIDIA cards every 50 ms, through NVML.
    Reports nothing on a host without NVML or a card."""

    def __init__(self) -> None:
        self._peak: int | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        try:
            import pynvml

            pynvml.nvmlInit()
            handles = [
                pynvml.nvmlDeviceGetHandleByIndex(i)
                for i in range(pynvml.nvmlDeviceGetCount())
            ]
        except Exception as exc:
            # pynvml is optional here: no NVML, no driver or no card.
            print(f"GPU memory not sampled: {exc}", file=sys.stderr)
            return
        if not handles:
            return
        self._peak = 0
        pid = os.getpid()

        def sample():
            while not self._stop.is_set():
                used = 0
                for handle in handles:
                    try:
                        for proc in pynvml.nvmlDeviceGetComputeRunningProcesses(handle):
                            if proc.pid == pid and proc.usedGpuMemory:
                                used += proc.usedGpuMemory
                    except pynvml.NVMLError as exc:
                        print(f"NVML sample failed: {exc}", file=sys.stderr)
                        return
                self._peak = max(self._peak, used // 2**20)
                self._stop.wait(0.05)

        self._thread = threading.Thread(target=sample, daemon=True)
        self._thread.start()

    def stop(self) -> int | None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1)
        return self._peak


def _peak_rss_mb() -> int:
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # Bytes on macOS, KiB elsewhere.
    return int(peak / 2**20) if sys.platform == "darwin" else int(peak / 1024)


def _pictures(folder: Path, count: int) -> list[Path]:
    found = sorted(
        p
        for p in folder.iterdir()
        if p.suffix.lower() in (".jpg", ".jpeg", ".png") and "_thumb" not in p.name
    )
    if not found:
        raise SystemExit(f"no pictures in {folder}")
    return (found * (count // len(found) + 1))[:count]


def _commit(source: Path) -> str:
    try:
        out = subprocess.run(
            ["git", "-C", str(source), "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        )
        return out.stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown (not a git checkout)"


_COLUMNS = (
    "import_s",
    "load_s",
    "first_s",
    "per_item_ms",
    "peak_rss_mb",
    "gpu_peak_mb",
)


def _table(run: dict) -> str:
    lines = [
        f"{run['source']} @ {run['commit']}, device {run['device']}, {run['host']}",
        "",
        "| model | " + " | ".join(_COLUMNS) + " |",
        "|---" * (len(_COLUMNS) + 1) + "|",
    ]
    for name, data in run["results"].items():
        if "error" in data and "per_item_ms" not in data:
            lines.append(
                f"| {name} | error: {data['error']} |" + " |" * (len(_COLUMNS) - 1)
            )
            continue
        lines.append(
            f"| {name} | " + " | ".join(str(data.get(c, "")) for c in _COLUMNS) + " |"
        )
    return "\n".join(lines)


def _compare(before: dict, after: dict) -> str:
    """One row per model: before, after, and after / before, per column."""
    lines = [
        f"before: {before['source']} @ {before['commit']} ({before['device']}, {before['host']})",
        f"after:  {after['source']} @ {after['commit']} ({after['device']}, {after['host']})",
        "",
        "| model | " + " | ".join(_COLUMNS) + " |",
        "|---" * (len(_COLUMNS) + 1) + "|",
    ]
    for name in after["results"]:
        old, new = before["results"].get(name, {}), after["results"][name]
        cells = []
        for column in _COLUMNS:
            a, b = old.get(column), new.get(column)
            if a is None and b is None:
                cells.append("")
            elif a is None or b is None:
                cells.append(
                    f"{a if a is not None else '-'} → {b if b is not None else '-'}"
                )
            else:
                ratio = f" ({b / a:.2f}x)" if a else ""
                cells.append(f"{a} → {b}{ratio}")
        if "error" in old:
            cells[0] = f"before failed: {old['error'][:60]}"
        lines.append(f"| {name} | " + " | ".join(cells) + " |")
    return "\n".join(lines)


if __name__ == "__main__":
    main()
