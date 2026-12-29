"""Reviewer checklist (throughput plan §8) and stage-boundary regressions.

Mechanical checks that the row-granular pipeline kept its invariants: one GPU
worker, every CUDA ORT session bounded by the budget, the two maintenance
finders still gated on a global barrier - plus what happens at a stage boundary
when the upstream task raises or its rows have not landed yet. No Server, no
GPU, no model: these run on a bare ``Vault`` and on the source tree.
"""

from __future__ import annotations

import io
import logging
import os
import re
import tokenize
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image
from sqlmodel import Session, select

from pixlstash.database import DBPriority
from pixlstash.db_models import Face, Picture, Tag
from pixlstash.db_models.tag import make_tag_sentinel
from pixlstash.tasks import missing_face_extraction_finder as face_finder_module
from pixlstash.tasks.face_extraction_task import FaceExtractionTask
from pixlstash.tasks.layout_move_finder import LayoutMoveFinder
from pixlstash.tasks.missing_face_extraction_finder import MissingFaceExtractionFinder
from pixlstash.tasks.missing_face_model_refresh_finder import (
    MissingFaceModelRefreshFinder,
)
from pixlstash.tasks.missing_prompt_match_finder import MissingPromptMatchFinder
from pixlstash.tasks.missing_smart_score_finder import MissingSmartScoreFinder
from pixlstash.tasks.missing_source_face_likeness_finder import (
    MissingSourceFaceLikenessCharacterFinder,
)
from pixlstash.tasks.missing_tag_finder import MissingTagFinder
from pixlstash.tasks.missing_tag_prediction_finder import MissingTagPredictionFinder
from pixlstash.tasks.missing_text_embedding_finder import MissingTextEmbeddingFinder
from pixlstash.tasks.tag_task import TagTask
from pixlstash.tasks.task_type import TaskType
from pixlstash.utils.image_processing.video_utils import VideoUtils
from pixlstash.utils.unprocessable_image_registry import UnprocessableImageRegistry
from pixlstash.vault import Vault

PACKAGE = Path(__file__).resolve().parent.parent / "pixlstash"


def _code_lines(path: Path):
    """``(line_number, text)`` for every line of *path* with comments and
    string literals (docstrings included) blanked out."""
    source = path.read_text()
    masked = list(source)
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type not in (tokenize.COMMENT, tokenize.STRING):
            continue
        (start_row, start_col), (end_row, end_col) = token.start, token.end
        lines = source.splitlines(keepends=True)
        offset = sum(len(ln) for ln in lines[: start_row - 1]) + start_col
        end = sum(len(ln) for ln in lines[: end_row - 1]) + end_col
        for index in range(offset, end):
            if masked[index] != "\n":
                masked[index] = " "
    return list(enumerate("".join(masked).splitlines(), 1))


# ── §8: the single GPU worker ───────────────────────────────────────────────


def test_task_runner_starts_exactly_one_gpu_worker(tmp_path):
    with Vault(image_root=str(tmp_path)) as vault:
        runner = vault._task_runner
        runner.start()
        try:
            gpu_threads = [t for t in runner._threads if t.name.endswith("-gpu")]
            assert len(gpu_threads) == 1, [t.name for t in runner._threads]
            # A second start() must not add another.
            runner.start()
            assert [
                t for t in runner._threads if t.name.endswith("-gpu")
            ] == gpu_threads
        finally:
            runner.stop()


def test_no_task_module_reaches_cuda_outside_the_insightface_init():
    """Only the InsightFace initialiser - documented to run on the GPU worker -
    names CUDA in ``pixlstash/tasks``. Every other task reaches the device
    through the engine's workflows, which the single GPU worker serialises."""
    hits = {}
    for path in sorted((PACKAGE / "tasks").glob("*.py")):
        for number, line in _code_lines(path):
            if re.search(
                r"torch\.cuda\.|\.cuda\(\)|CUDAExecutionProvider|available_accelerator\(",
                line,
            ):
                hits.setdefault(path.name, []).append(number)
    assert set(hits) == {"face_extraction_task.py"}, hits
    source = (PACKAGE / "tasks" / "face_extraction_task.py").read_text()
    init_start = source.index("def get_or_init_insightface")
    init_end = source.index("def _init_insightface_app")
    for number in hits["face_extraction_task.py"]:
        offset = sum(len(ln) + 1 for ln in source.splitlines()[: number - 1])
        assert init_start <= offset < init_end, (
            f"face_extraction_task.py:{number} touches CUDA outside get_or_init_insightface"
        )


# ── §8: every ORT CUDA session is budget-bounded ────────────────────────────


def test_every_cuda_ort_session_site_is_built_from_the_budget():
    """Lists the creation sites rather than trusting a grep: a CPU-only site
    needs no cap, and every CUDA site must take its options from
    ``VramBudget.ort_cuda_provider_options`` (which `test_vram_batch_budget`
    proves carries ``gpu_mem_limit`` whenever a budget is set).

    WD14 used to be three sites here - a CPU one, an OpenVINO one and a CUDA
    one - written as an inline provider chain that knew about OpenVINO, CUDA
    and ROCm and therefore fell through to the CPU on a host advertising
    CoreML. It is now one site whose providers come from
    ``accelerator.onnx_execution_providers``. The invariant did not move, but
    the evidence for it did: the budget is no longer visible in the six lines
    around the session, so it is checked where it now lives - the ladder is
    what picks the providers, it is handed the budget's CUDA options, and it
    puts them on the CUDA provider rather than losing them in the indirection.
    """
    sites = []
    for path in sorted(PACKAGE.rglob("*.py")):
        lines = path.read_text().splitlines()
        for number, line in _code_lines(path):
            if re.search(r"\b(InferenceSession|FaceAnalysis)\(", line):
                window = [line]
                # Up to six lines, but stop before the next session call, so
                # one call's providers never vouch for its neighbour's.
                for following in lines[number : number + 5]:
                    if re.search(r"\b(InferenceSession|FaceAnalysis)\(", following):
                        break
                    window.append(following)
                window = "\n".join(window)
                sites.append((path.relative_to(PACKAGE).as_posix(), number, window))
    by_file = {}
    for rel, number, window in sites:
        by_file.setdefault(rel, []).append((number, window))
    assert set(by_file) == {
        "inference/anime_face_detector.py",
        "inference/depth.py",
        "inference/graphs/builder.py",
        "inference/graphs/quantize.py",
        "studio_figures/figures.py",
        "studio_figures/swap.py",
        "tagger_plugins/clip_service.py",
        "tagger_plugins/florence2_runtime.py",
        "tagger_plugins/sbert.py",
        "tagger_plugins/wd14.py",
        "tasks/face_extraction_task.py",
        "utils/insightface_landmarks.py",
    }, sorted(by_file)

    def classify(window: str) -> str:
        if 'providers=["CPUExecutionProvider"]' in window:
            return "cpu"
        if "ort_cuda_provider_options" in window or "cuda_options" in window:
            return "cuda-budgeted"
        if "provider_options=provider_options" in window:
            return "cuda-budgeted"
        if "OpenVINO" in window:
            return "openvino"
        if "providers=providers" in window or "providers=text_providers" in window:
            # Handed a list the shared ladder built. Checked below, at the
            # ladder, rather than guessed at from these six lines.
            return "ladder"
        return "UNBOUNDED"

    kinds = {
        rel: sorted(classify(w) for _n, w in entries)
        for rel, entries in by_file.items()
    }
    assert kinds["tagger_plugins/wd14.py"] == ["ladder"], kinds
    # Search's two encoders: each half of CLIP is a session, SBERT is one.
    assert kinds["tagger_plugins/clip_service.py"] == ["ladder", "ladder"], kinds
    assert kinds["tagger_plugins/sbert.py"] == ["ladder"], kinds
    assert kinds["inference/anime_face_detector.py"] == ["ladder"], kinds
    assert kinds["tasks/face_extraction_task.py"] == ["cpu", "cuda-budgeted"], kinds
    assert kinds["utils/insightface_landmarks.py"] == ["cpu"], kinds
    # The Studio's 3D-figure route reads faces on the CPU, as the research did.
    assert kinds["studio_figures/figures.py"] == ["cpu"], kinds
    assert kinds["studio_figures/swap.py"] == ["cpu"], kinds
    # Florence-2 opens its four graphs at one site, with the list florence2.py
    # builds.
    assert kinds["tagger_plugins/florence2_runtime.py"] == ["ladder"], kinds
    florence_source = (PACKAGE / "tagger_plugins" / "florence2.py").read_text()
    assert "providers = onnx_execution_providers(" in florence_source
    assert "cuda_options=VramBudget(device).ort_cuda_provider_options(" in (
        florence_source
    )
    assert 'ORT_ARENA_SHARE["florence"]' in florence_source
    # The depth models and the graphs built from weights (SegFormer, BiSeNet)
    # take their providers from their callers: each caller asks for the CPU,
    # or for the ladder with the budget's options.
    assert kinds["inference/depth.py"] == ["ladder", "ladder"], kinds
    assert kinds["inference/graphs/builder.py"] == ["ladder"], kinds
    # One small multiplication that says how this processor adds int8 products.
    assert kinds["inference/graphs/quantize.py"] == ["cpu"], kinds
    callers = re.compile(
        r"(DepthAnything\.from_hub|DepthPro\.from_hub|Segformer\.from_hub"
        r"|= session)\("
    )
    budgeted = set()
    for path in sorted(PACKAGE.rglob("*.py")):
        lines = path.read_text().splitlines()
        for number, line in _code_lines(path):
            if not callers.search(line) or "def " in line:
                continue
            call = "\n".join(lines[number - 1 : number + 5])
            rel = path.relative_to(PACKAGE).as_posix()
            if '["CPUExecutionProvider"]' not in call:
                budgeted.add(rel)
    assert budgeted == {
        "image_plugins/built-in/saturation_match.py",
        "inference/graphs/dinov3.py",
        "inference/graphs/segformer.py",
    }, sorted(budgeted)
    # segformer.py and dinov3.py pass on what their callers gave; Saturation
    # match and the PixlStash tagger build their lists through the ladder with
    # the budget.
    tagger_source = (PACKAGE / "tagger_plugins" / "pixlstash_tagger.py").read_text()
    assert "return onnx_execution_providers(" in tagger_source
    assert "cuda_options=VramBudget(device).ort_cuda_provider_options(" in (
        tagger_source
    )
    assert 'ORT_ARENA_SHARE["pixlstash_tagger"]' in tagger_source
    saturation_source = (
        PACKAGE / "image_plugins" / "built-in" / "saturation_match.py"
    ).read_text()
    assert "onnx_execution_providers(" in saturation_source
    assert "cuda_options=VramBudget(device).ort_cuda_provider_options(" in (
        saturation_source
    )
    assert 'ORT_ARENA_SHARE["saturation_match"]' in saturation_source
    # And the CUDA FaceAnalysis site's options really come from the budget.
    face_source = (PACKAGE / "tasks" / "face_extraction_task.py").read_text()
    assert "engine.vram_budget.ort_cuda_provider_options(" in face_source

    # WD14's one site, in three steps, because a shared ladder can drop the
    # budget in a place no per-site window would show.
    wd14_source = (PACKAGE / "tagger_plugins" / "wd14.py").read_text()
    assert "providers = onnx_execution_providers(" in wd14_source, (
        "WD14 must pick its providers through the shared ladder, not an inline "
        "chain - an inline one has already fallen through to the CPU on a host "
        "whose ONNX Runtime advertised a provider the chain did not name."
    )
    assert "cuda_options = self._vram_budget.ort_cuda_provider_options(" in wd14_source
    assert "cuda_options=cuda_options" in wd14_source, (
        "the budget's options have to reach the ladder, or WD14's arena is "
        "unbounded with nothing at the session to show it"
    )
    # CLIP and SBERT pick through the ladder too, handed the budget's options
    # for their (uncapped) share, so a cap set there reaches them.
    for rel, share in (("clip_service.py", "clip"), ("sbert.py", "sbert")):
        source = (PACKAGE / "tagger_plugins" / rel).read_text()
        assert "providers = onnx_execution_providers(" in source, rel
        assert "cuda_options=VramBudget(device).ort_cuda_provider_options(" in source
        assert f'ORT_ARENA_SHARE["{share}"]' in source, rel
    # The drawn-face detector's one site goes through the same ladder, handed
    # the engine's budget.
    anime_source = (PACKAGE / "inference" / "anime_face_detector.py").read_text()
    assert "providers = onnx_execution_providers(" in anime_source
    assert "cuda_options=engine.vram_budget.ort_cuda_provider_options(" in anime_source
    # And the ladder puts them on the CUDA provider rather than swallowing them.
    from pixlstash.utils.accelerator import onnx_execution_providers

    built = onnx_execution_providers(
        "cuda", ["CUDAExecutionProvider", "CPUExecutionProvider"], {"gpu_mem_limit": 7}
    )
    assert built[0][0] == "CUDAExecutionProvider"
    assert built[0][1]["gpu_mem_limit"] == 7


def test_the_wd14_session_says_so_when_it_did_not_get_the_accelerator(monkeypatch):
    """#1206 item 3b: only the session knows which provider actually loaded.

    ``ort.get_available_providers()`` reports what the onnxruntime build
    supports. A provider whose shared libraries are missing - the CUDA one
    needs ``libcublasLt`` - is listed there, is requested, and is then dropped
    without an error, so the old check passed while every tag ran on the CPU.
    """
    from pixlstash.tagger_plugins import wd14 as wd14_module

    service = wd14_module.WD14Service(
        device="cuda", model_dir="/nonexistent", batch_size_fn=lambda: 1
    )
    warnings: list[tuple] = []
    monkeypatch.setattr(
        wd14_module.logger, "warning", lambda *args, **_kw: warnings.append(args)
    )

    # The session asked for CUDA and got CPU: that must be said out loud.
    monkeypatch.setattr(wd14_module, "is_amd_gpu_host", lambda: False)
    service._ort_sess = SimpleNamespace(get_providers=lambda: ["CPUExecutionProvider"])
    service._warn_if_the_session_fell_back_to_cpu()
    assert len(warnings) == 1, warnings
    assert "CPUExecutionProvider" in warnings[0]
    assert "onnxruntime-gpu" in warnings[0][-1]
    assert "nvidia-cudnn-cu13" in warnings[0][-1]

    # ROCm also says "cuda": an AMD host must not be sent to the NVIDIA wheel.
    monkeypatch.setattr(wd14_module, "is_amd_gpu_host", lambda: True)
    service._warn_if_the_session_fell_back_to_cpu()
    assert "onnxruntime-migraphx" in warnings[-1][-1], warnings[-1]
    assert "onnxruntime-gpu" not in warnings[-1][-1]
    monkeypatch.setattr(wd14_module, "is_amd_gpu_host", lambda: False)
    warnings.pop()

    # The positive control: a session that did get CUDA stays quiet, or the
    # warning is noise every GPU box learns to ignore.
    service._ort_sess = SimpleNamespace(
        get_providers=lambda: ["CUDAExecutionProvider", "CPUExecutionProvider"]
    )
    service._warn_if_the_session_fell_back_to_cpu()
    assert len(warnings) == 1, warnings

    # And a service that asked for the CPU has nothing to complain about.
    service._device = "cpu"
    service._ort_sess = SimpleNamespace(get_providers=lambda: ["CPUExecutionProvider"])
    service._warn_if_the_session_fell_back_to_cpu()
    assert len(warnings) == 1, warnings


# ── §8: the maintenance finders keep their global gate ──────────────────────


def test_the_two_maintenance_finders_still_declare_depends_on():
    refresh = MissingFaceModelRefreshFinder(database=None, engine_getter=lambda: None)
    backfill = MissingTagPredictionFinder(database=None, engine_getter=lambda: None)
    assert refresh.depends_on() == [TaskType.FACE_EXTRACTION]
    assert backfill.depends_on() == [TaskType.FACE_EXTRACTION, TaskType.TAGGER]


# ── stage boundaries ────────────────────────────────────────────────────────


def _seed_pending(vault, tmp_path, names: list[str]) -> list[int]:
    """Pictures with a pending-tag sentinel and no Face row: fresh imports."""

    def seed(session: Session):
        ids = []
        for name in names:
            Image.fromarray(np.zeros((30, 40, 3), dtype=np.uint8), "RGB").save(
                tmp_path / name
            )
            picture = Picture(file_path=name, format="png", width=40, height=30)
            session.add(picture)
            session.flush()
            session.add(Tag(picture_id=picture.id, tag=make_tag_sentinel()))
            ids.append(picture.id)
        session.commit()
        return ids

    return vault.db.run_task(seed)


def _tag_candidates(vault) -> set[int]:
    rows = vault.db.run_immediate_read_task(
        lambda s: MissingTagFinder.fetch_missing_tags(s, 64)
    )
    return {p.id for p in rows}


def _face_rows(vault, picture_id: int) -> list[Face]:
    return vault.db.run_immediate_read_task(
        lambda s: s.exec(select(Face).where(Face.picture_id == picture_id)).all()
    )


class _Engine:
    keep_models_in_memory = True


def test_a_face_task_that_raises_leaves_its_pictures_to_the_face_stage(
    tmp_path, monkeypatch
):
    """The tag stage keys on a Face row - real or the ``face_index=-1``
    sentinel - because that row is the only thing that means "face extraction
    has run". A task that raises writes neither, so its pictures are not tagged
    on an unknown face state; they are re-offered to the face stage once its
    pause ends (the claims come back on the failure path), and - the part the
    old global barrier got wrong - a sibling whose faces are known is tagged
    meanwhile."""
    with Vault(image_root=str(tmp_path)) as vault:
        broken_a, broken_b, sibling = _seed_pending(
            vault, tmp_path, ["a.png", "b.png", "c.png"]
        )
        finder = MissingFaceExtractionFinder(vault.db, _Engine)

        def boom(self):
            raise RuntimeError("model pack download failed")

        monkeypatch.setattr(FaceExtractionTask, "_run_task", boom)
        task = finder.find_task()
        assert task is not None
        assert set(task.params["picture_ids"]) == {broken_a, broken_b, sibling}
        with pytest.raises(RuntimeError):
            task.run()
        finder.on_task_complete(task, RuntimeError("model pack download failed"))

        for pid in (broken_a, broken_b, sibling):
            assert _face_rows(vault, pid) == [], "a raise writes no sentinel"
        assert _tag_candidates(vault) == set(), "unknown faces are not tagged"

        # The face stage owns the retry: it pauses, since a raise means the
        # model did not load, and then the same pictures come back.
        assert finder.find_task() is None
        later = time.monotonic() + face_finder_module.RETRY_AFTER_FAILURE_S + 1
        monkeypatch.setattr(
            face_finder_module, "time", SimpleNamespace(monotonic=lambda: later)
        )
        retry = finder.find_task()
        assert retry is not None
        assert set(retry.params["picture_ids"]) == {broken_a, broken_b, sibling}
        finder.on_task_complete(retry, RuntimeError("still failing"))

        # A sibling whose faces ARE known is not held hostage by the failure.
        vault.db.run_task(
            lambda s: (s.add(Face(picture_id=sibling, face_index=-1)), s.commit())
        )
        assert _tag_candidates(vault) == {sibling}


def test_a_finished_face_batch_is_not_re_selected_while_its_rows_are_in_flight(
    tmp_path, monkeypatch
):
    with Vault(image_root=str(tmp_path)) as vault:
        ids = _seed_pending(vault, tmp_path, ["a.png", "b.png"])
        finder = MissingFaceExtractionFinder(vault.db, _Engine)
        task = finder.find_task()
        assert task is not None and set(task.params["picture_ids"]) == set(ids)

        # Skip InsightFace: hand back one sentinel row per picture, the same
        # shape the real extractor produces for a faceless image.
        def fake_extract(self, pics, **_kwargs):
            faces = [Face(picture_id=p.id, face_index=-1) for p in pics]
            return [(Picture, p.id, "faces", None) for p in pics], faces, []

        monkeypatch.setattr(FaceExtractionTask, "_extract_features", fake_extract)

        # Occupy the single writer thread with a LOW-priority write that is
        # already running, so the task's HIGH-priority flush has to queue.
        started = threading.Event()
        release = threading.Event()

        def slow_write(_session):
            started.set()
            release.wait(10)

        blocker = vault.db.submit_task(slow_write, priority=DBPriority.LOW)
        assert started.wait(5)
        try:
            task.run()
            finder.on_task_complete(task, None)  # what TaskRunner does next
            resubmitted = finder.find_task()
            re_selected = (
                set(resubmitted.params["picture_ids"]) if resubmitted else set()
            )
        finally:
            release.set()
            blocker.result(timeout=10)

        if resubmitted is not None:
            finder.on_task_complete(resubmitted, None)
        # And once the rows have landed the claims are let go - the deferred
        # release must not turn into a permanent one.
        deadline = time.monotonic() + 5
        while finder._claimed_picture_ids and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not finder._claimed_picture_ids, "claims held after the write landed"
        assert re_selected & set(ids) == set(), (
            f"pictures {sorted(re_selected & set(ids))} were offered to a second "
            "face task before their rows had landed"
        )


def test_a_full_card_is_never_recorded_as_no_faces():
    """An ORT allocation failure must propagate to the runner's OOM retry.

    Swallowed, it returned "no faces" for the whole batch, and inside
    FaceExtractionTask that is a sentinel row per picture - permanent, because
    sentinels are never re-scanned. Seen 2026-08-27 with another process
    holding the card: 70 pictures in four batches, all reported faceless.
    """
    import numpy as np

    from pixlstash.tasks.face_extraction_task import FaceExtractionTask

    class _FullCardApp:
        pass

    class _Runner:
        def __init__(self, _app, **_kwargs):
            pass

        def run_batch(self, _images):
            raise RuntimeError(
                "[ONNXRuntimeError] : 1 : FAIL : Failed to allocate memory for "
                "requested buffer of size 64241920"
            )

    import pixlstash.tasks.face_extraction_task as module

    original = module.BatchedFaceRunner
    module.BatchedFaceRunner = _Runner
    try:
        image = np.zeros((256, 256, 3), dtype=np.uint8)
        with pytest.raises(RuntimeError, match="Failed to allocate memory"):
            FaceExtractionTask.detect_faces_in_images(_FullCardApp(), [image, image])
    finally:
        module.BatchedFaceRunner = original


def test_a_non_memory_detector_failure_still_degrades_to_no_faces():
    """The swallow stays for what it was written for: a genuinely bad image."""
    import numpy as np

    from pixlstash.tasks.face_extraction_task import FaceExtractionTask
    import pixlstash.tasks.face_extraction_task as module

    class _Runner:
        def __init__(self, _app, **_kwargs):
            pass

        def run_batch(self, _images):
            raise ValueError("cv2 could not resize a degenerate frame")

    original = module.BatchedFaceRunner
    module.BatchedFaceRunner = _Runner
    try:
        image = np.zeros((256, 256, 3), dtype=np.uint8)
        assert FaceExtractionTask.detect_faces_in_images(object(), [image]) == [[]]
    finally:
        module.BatchedFaceRunner = original


def test_an_image_the_detector_fails_on_costs_only_that_image_its_faces():
    """The "no faces" verdict is the bad image's alone. A still chunk is up to
    100 pictures in one call, and each empty result becomes a sentinel row
    that is never scanned again."""

    class _Detector:
        def detect(self, img):
            if img[0, 0, 0] == 255:
                raise ValueError("fake: the detector cannot read this image")
            return np.array([[8, 8, 40, 40, 0.9]], dtype=np.float32), None

    good = np.zeros((64, 64, 3), dtype=np.uint8)
    bad = np.full((64, 64, 3), 255, dtype=np.uint8)
    app = SimpleNamespace(det_model=_Detector(), models={})

    results = FaceExtractionTask.detect_faces_in_images(app, [good, bad, good])

    assert [len(faces) for faces in results] == [1, 0, 1], (
        "one image the detector failed on cost the whole batch its faces"
    )


# ── the video path is the still path ────────────────────────────────────────


class _RecordingDetector:
    """Stands in for RetinaFace and records every frame handed to it."""

    def __init__(self):
        self.seen = []

    def detect(self, img):
        self.seen.append(img.shape)
        return np.empty((0, 5), dtype=np.float32), None


def _clip_task(tmp_path, frames, detector=None):
    """A FaceExtractionTask wired to run one preloaded clip and nothing else.

    Built by hand rather than through a Server: the assertion is about which
    detection entry point ``_extract_features`` reaches for a video, which
    needs neither a database nor a real file. ``_preloaded_images`` is keyed by
    resolved path and holds ``(frames, inv_scale)`` for a clip, so the frames
    go straight in and ``_read_video_frames`` never runs.
    """
    task = FaceExtractionTask.__new__(FaceExtractionTask)
    task._db = SimpleNamespace(
        image_root=str(tmp_path),
        # What decides ``need_faces`` when the relationship is not loaded.
        run_immediate_read_task=lambda _fetch: False,
    )
    task._engine = SimpleNamespace(insightface_model_pack="buffalo_l")
    task._stop_event = threading.Event()
    task._insightface_app = SimpleNamespace(det_model=detector, models={})
    task._init_insightface_app = lambda: None
    task._preloaded_images = {str(tmp_path / "clip.mp4"): (frames, 1.0)}
    return task


def test_a_video_frame_below_the_minimum_dimension_never_reaches_the_detector(
    tmp_path,
):
    """The min-dimension guard is the still path's, and a clip needs it too.

    A 1x512 frame makes RetinaFace compute ``new_width = int(det_size /
    aspect_ratio) == 0`` and its cv2.resize raises - proved against the real
    models in ``test_face_detection_extreme_aspect_ratio.py``. The video branch
    called ``BatchedFaceRunner.run_batch`` directly, so the guard in
    ``detect_faces_in_images`` never ran and the raise escaped the whole chunk:
    every picture batched with the clip loses its Face rows and the finder
    re-offers exactly the same batch on the next sweep, for ever.
    """
    detector = _RecordingDetector()
    task = _clip_task(
        tmp_path, [(0, np.zeros((512, 1, 3), dtype=np.uint8))], detector=detector
    )
    pic = SimpleNamespace(id=1, file_path="clip.mp4", description="tiny clip")

    _updates, bulk_faces, _crops = task._extract_features([pic])

    assert detector.seen == [], "an undetectable frame was handed to RetinaFace"
    # A sentinel row, exactly as a 1x512 still produces: undetectable, done.
    assert [(f.picture_id, f.face_index, f.bbox) for f in bulk_faces] == [(1, -1, None)]


def test_a_normal_video_frame_still_reaches_the_detector(tmp_path):
    """The positive control: the guard must not swallow a usable frame."""
    detector = _RecordingDetector()
    task = _clip_task(
        tmp_path, [(0, np.zeros((64, 64, 3), dtype=np.uint8))], detector=detector
    )
    pic = SimpleNamespace(id=3, file_path="clip.mp4", description="ordinary clip")

    task._extract_features([pic])

    assert detector.seen == [(64, 64, 3)]


def _clip_with_failing_runner(tmp_path, monkeypatch, exc, picture_id):
    """One clip whose detector raises *exc*; returns ``(task, picture)``."""

    class _FailingRunner:
        def __init__(self, _app, **_kwargs):
            pass

        def run_batch(self, _images):
            raise exc

    monkeypatch.setattr(
        "pixlstash.tasks.face_extraction_task.BatchedFaceRunner", _FailingRunner
    )
    task = _clip_task(tmp_path, [(0, np.zeros((64, 64, 3), dtype=np.uint8))])
    pic = SimpleNamespace(id=picture_id, file_path="clip.mp4", description="clip")
    return task, pic


def test_a_non_memory_detector_failure_on_a_video_degrades_to_no_faces(
    tmp_path, monkeypatch
):
    """The OOM classifier is the still path's, and a clip needs it too.

    ``detect_faces_in_images`` splits detector failures in two: a VRAM OOM is
    re-raised so the runner retries it, anything else is a bad frame and
    degrades to "no faces". The video branch had neither half, so a decoder
    error on ONE clip escaped ``_extract_features`` and cost the whole chunk -
    up to 100 pictures - their Face rows, on every sweep, for ever.
    """
    task, pic = _clip_with_failing_runner(
        tmp_path, monkeypatch, ValueError("cv2 could not resize a degenerate frame"), 2
    )

    _updates, bulk_faces, _crops = task._extract_features([pic])

    assert [(f.picture_id, f.face_index, f.bbox) for f in bulk_faces] == [(2, -1, None)]


def test_a_full_card_on_a_video_is_never_recorded_as_no_faces(tmp_path, monkeypatch):
    """The other half of the same split, and the reason it is a split.

    Written as a sentinel a full card would mark the clip permanently faceless;
    the runner's OOM retry only sees it if it propagates.
    """
    task, pic = _clip_with_failing_runner(
        tmp_path,
        monkeypatch,
        RuntimeError("[ONNXRuntimeError] : 1 : FAIL : CUDA failure: out of memory"),
        4,
    )

    with pytest.raises(RuntimeError, match="out of memory"):
        task._extract_features([pic])


def _still_task(tmp_path, monkeypatch):
    """A FaceExtractionTask over one preloaded still; returns ``(task, detected)``.

    *detected* records the size of every batch handed to
    ``detect_faces_in_images``.
    """
    pic = SimpleNamespace(id=6, file_path="still.png", description="still")
    task = FaceExtractionTask(
        database=SimpleNamespace(
            image_root=str(tmp_path), run_immediate_read_task=lambda _fetch: False
        ),
        engine=SimpleNamespace(
            insightface_model_pack="buffalo_l", keep_models_in_memory=True
        ),
        pictures=[pic],
    )
    task._preloaded_images = {
        str(tmp_path / "still.png"): (np.zeros((64, 64, 3), dtype=np.uint8), 1.0)
    }
    detected = []

    def _detect(_app, images, **_kwargs):
        detected.append(len(images))
        return [[] for _ in images]

    monkeypatch.setattr(
        FaceExtractionTask, "detect_faces_in_images", staticmethod(_detect)
    )
    return task, detected


def test_a_stop_during_model_init_skips_the_chunk_detection(tmp_path, monkeypatch):
    """A process's first detection call can take a minute on a GPU, and the
    picture loop discards its result once the task is stopped."""
    task, detected = _still_task(tmp_path, monkeypatch)
    monkeypatch.setattr(task, "_init_insightface_app", task.on_cancel)

    task._run_task()
    assert detected == []


def test_a_stop_before_the_first_chunk_skips_model_init(tmp_path, monkeypatch):
    task, _ = _still_task(tmp_path, monkeypatch)
    inits = []
    monkeypatch.setattr(task, "_init_insightface_app", lambda: inits.append(1))
    task.on_cancel()

    task._run_task()
    assert inits == []


# ── an animated GIF is sampled like a clip (#1487) ─────────────────────────


_GIF_COLOURS = [(255, 0, 0), (0, 255, 0), (0, 0, 255)]


def _write_gif(path, n_frames):
    """A 64x64 GIF with one solid colour per frame, so every frame differs."""
    frames = [Image.new("RGB", (64, 64), c) for c in _GIF_COLOURS[:n_frames]]
    frames[0].save(path, save_all=True, append_images=frames[1:], duration=100)
    return str(path)


def test_only_a_gif_with_more_than_one_frame_is_animated(tmp_path, monkeypatch):
    animated = _write_gif(tmp_path / "anim.gif", 3)
    still = _write_gif(tmp_path / "still.gif", 1)

    assert VideoUtils.is_animated_gif(animated)
    assert not VideoUtils.is_animated_gif(still)
    assert VideoUtils.is_multiframe_file(animated)
    assert not VideoUtils.is_multiframe_file(still)

    # A non-GIF is decided by its extension and never opened.
    monkeypatch.setattr(
        "pixlstash.utils.image_processing.video_utils.Image.open",
        lambda *_a, **_k: pytest.fail("a .png was opened to ask if it is animated"),
    )
    assert not VideoUtils.is_animated_gif(str(tmp_path / "x.png"))


def test_the_video_sampler_reads_distinct_frames_from_a_gif(tmp_path):
    """The fact the routing rests on: cv2 opens a GIF and seeks it."""
    frames = VideoUtils.extract_representative_video_frames(
        _write_gif(tmp_path / "anim.gif", 3), count=3
    )

    assert len(frames) == 3
    assert [f.convert("RGB").getpixel((32, 32)) for f in frames] == _GIF_COLOURS


def test_an_animated_gif_takes_the_video_face_path(tmp_path):
    """An animated GIF gets frame 0 plus later frames, as a clip does.

    ``.gif`` is an image extension, so the multi-frame test must come before
    the image branch; after it, every GIF reads as one still and the detector
    sees one frame.
    """
    _write_gif(tmp_path / "anim.gif", 3)
    pic = SimpleNamespace(id=5, file_path="anim.gif", description="animated gif")
    detector = _RecordingDetector()
    task = _clip_task(tmp_path, [], detector=detector)
    task._pictures = [pic]
    task._preload_cancel = threading.Event()
    task._preload_lock = threading.Lock()
    task._preload_started_at = None

    task._preload_images()
    frames, _inv_scale = task._preloaded_images[str(tmp_path / "anim.gif")]
    assert [index for index, _frame in frames] == [0, 1, 2]
    task._extract_features([pic])
    assert detector.seen == [(64, 64, 3)] * 3

    detector.seen.clear()
    task._preloaded_images = {}  # the synchronous read, when preload missed it
    task._extract_features([pic])
    assert detector.seen == [(64, 64, 3)] * 3


def test_face_export_crops_only_faces_measured_on_frame_0(tmp_path):
    """Export crops from the decoded first frame, so a later frame's box is skipped.

    Before #1487 every GIF face was on frame 0; now an animated GIF also has
    faces on later frames, whose boxes would crop the wrong region.
    """
    import zipfile

    from pixlstash.utils.service.export_utils import ExportUtils

    faces = [
        SimpleNamespace(id=1, face_index=0, frame_index=0, bbox=[0, 0, 8, 8]),
        SimpleNamespace(id=2, face_index=1, frame_index=2, bbox=[8, 8, 16, 16]),
    ]
    with zipfile.ZipFile(tmp_path / "out.zip", "w") as zf:
        ExportUtils._export_features_to_zip(
            Image.new("RGB", (32, 32)), "image_00001", faces, {}, "face", zf
        )
        names = zf.namelist()

    assert names == ["image_00001_face_001.png"]


# ── the tag window ──────────────────────────────────────────────────────────


class _StubWorkflow:
    """A tagger that behaves like the real one for a file it cannot open.

    `tag_images` returns an entry only for a path it could actually read -
    exactly what every real full pass does, whether the path was dropped by
    the loader\'s `continue`, or the whole batch by a plugin that raised.
    """

    is_pixlstash_tagger_enabled = False

    @staticmethod
    def suggested_task_size():
        return 1

    def ensure_active_plugin_ready(self, engine_override=None):
        return True

    def active_plugin_name(self, engine_override=None):
        return engine_override or "wd14"

    def full_pass_input(self, image, engine_override=None):
        return None

    def active_model_version(self, engine_override=None):
        return "wd14:v3"

    def whole_face_crop(self):
        return True

    def pixlstash_tagger_image_size_quality_crop(self):
        return 32

    def tag_images(self, image_paths, out_raw_scores=None, **_kwargs):
        return {p: ["a tag"] for p in image_paths if os.path.exists(p)}

    def tag_quality_crops(self, items, out_raw_scores=None, **_kwargs):
        return {}


class _TagEngine:
    """Enough of an engine for MissingTagFinder: one picture per task."""

    tagger_settings = {"active_tag_plugin": "wd14"}
    tagging_workflow = _StubWorkflow()


class _FailingWorkflow(_StubWorkflow):
    """Simulate a transient plugin/inference failure for the whole batch."""

    def tag_images(self, image_paths, out_raw_scores=None, **_kwargs):
        return {}


class _FailingTagEngine:
    tagger_settings = {"active_tag_plugin": "wd14"}
    tagging_workflow = _FailingWorkflow()


def test_a_scrapheaped_picture_leaves_the_tag_window_and_the_tag_count(tmp_path):
    """#1206 item 3: the count and the selection disagreed about the scrapheap.

    ``TagTask.count_missing_tags`` excluded soft-deleted pictures; the query
    the planner acts on did not. So "awaiting tagging" could read zero while
    the GPU went on tagging pictures the owner had deleted. Both sides now come
    from ``taggable_picture_clauses``, so they cannot drift apart again.
    """
    with Vault(image_root=str(tmp_path)) as vault:
        live, scrapheaped = _seed_pending(vault, tmp_path, ["live.png", "gone.png"])

        def add_faces_and_scrapheap(session: Session):
            for pid in (live, scrapheaped):
                session.add(Face(picture_id=pid, face_index=-1))
            session.get(Picture, scrapheaped).deleted = True
            session.commit()

        vault.db.run_task(add_faces_and_scrapheap)

        # Negative and positive control in one assertion: the deleted picture
        # is gone from the window and the live one is still in it.
        assert _tag_candidates(vault) == {live}
        assert (
            vault.db.run_immediate_read_task(lambda s: TagTask.count_missing_tags(s))
            == 1
        )


def test_undecodable_pictures_do_not_crowd_the_tag_candidate_window(tmp_path):
    """Tagging must not starve behind a run of corrupt files.

    A picture TagTask cannot decode is marked unprocessable and keeps its
    pending-tag sentinel for ever - nothing writes tags for it, so nothing
    clears the sentinel. ``_filter_and_claim`` refuses to claim it, but the
    candidate window is ordered by ``Picture.id`` and bounded, so once enough
    of them sit below the pictures that still need tagging every sweep reads
    only corrupt rows, claims none and returns None. The planner reads that as
    "no work" and backs off. The face, thumbnail and embedding finders all
    exclude the suppressed set at the query; this one did not.
    """
    with Vault(image_root=str(tmp_path)) as vault:
        names = [f"c{index}.png" for index in range(6)]
        ids = _seed_pending(vault, tmp_path, names)

        def add_face_rows(session: Session):
            for pid in ids:
                session.add(Face(picture_id=pid, face_index=-1))
            session.commit()

        vault.db.run_task(add_face_rows)

        # Every picture but the last is undecodable. The window is
        # suggested_task_size * (TAGGER_MAX_INFLIGHT + 1) = 4 rows, so the
        # five suppressed ones fill it completely.
        for pid, name in zip(ids[:-1], names[:-1]):
            assert vault.db.unprocessable_images.mark_unprocessable(
                pid, str(tmp_path / name), reason="test-corrupt fixture"
            )
        good = ids[-1]

        finder = MissingTagFinder(vault.db, _TagEngine)
        task = finder.find_task()

        assert task is not None, (
            "tagging returned no work while a taggable picture was waiting "
            "behind the suppressed rows"
        )
        assert task.params["picture_ids"] == [good]


def test_held_pictures_do_not_crowd_the_face_refresh_window(tmp_path, monkeypatch):
    """The pack refresh reads a bounded window ordered by ``Picture.id`` and
    ``_filter_and_claim`` refuses held pictures, so held pictures that fill the
    window must be left out at the query, or the refresh finds no work."""
    monkeypatch.setattr(
        "pixlstash.tasks.missing_face_model_refresh_finder.FACE_EXTRACTION_BATCH_LIMIT",
        4,
    )
    with Vault(image_root=str(tmp_path)) as vault:
        names = [f"r{index}.png" for index in range(6)]
        ids = _seed_pending(vault, tmp_path, names)

        def add_stale_faces(session: Session):
            for pid in ids:
                session.add(
                    Face(
                        picture_id=pid,
                        face_index=0,
                        features=np.ones(512, dtype="float32").tobytes(),
                        model_pack="buffalo_l",
                    )
                )
            session.commit()

        vault.db.run_task(add_stale_faces)
        for pid, name in zip(ids[:-1], names[:-1]):
            assert vault.db.unprocessable_images.mark_unprocessable(
                pid, str(tmp_path / name), reason="test-corrupt fixture"
            )
        good = ids[-1]

        finder = MissingFaceModelRefreshFinder(
            vault.db, lambda: SimpleNamespace(insightface_model_pack="auraface")
        )
        task = finder.find_task()

        assert task is not None, (
            "the refresh returned no work while a stale picture was waiting "
            "behind the held rows"
        )
        assert task.params["picture_ids"] == [good]


class _PredictionWorkflow(_StubWorkflow):
    """The PixlStash tagger, as far as the prediction backfill asks."""

    is_pixlstash_tagger_enabled = True


def _give_an_embedding(session: Session, picture_id: int):
    session.get(Picture, picture_id).image_embedding = b"embedding"


def _give_a_prompt(session: Session, picture_id: int):
    picture = session.get(Picture, picture_id)
    picture.image_embedding = b"embedding"
    picture.comfyui_positive_prompt = "a fox"


def _give_a_tag(session: Session, picture_id: int):
    session.add(Tag(picture_id=picture_id, tag="fox"))


def _give_a_source_face(session: Session, picture_id: int):
    session.get(Picture, picture_id).source_picture_id = picture_id
    session.add(Face(picture_id=picture_id, face_index=0, features=b"features"))


def _make_layout_due(session: Session, picture_id: int):
    # Due long ago, and in id order, so the held run comes first.
    session.get(Picture, picture_id).layout_check_due_at = float(picture_id)


# Each finder that reads a bounded window, with what a picture needs to be its
# work. The text embedding finder needs nothing: a new picture has none.
_WINDOWED_FINDERS = [
    pytest.param(MissingSmartScoreFinder, _give_an_embedding, id="smart-score"),
    pytest.param(
        lambda vault: MissingTextEmbeddingFinder(
            vault.db,
            lambda: SimpleNamespace(tagger_settings={}, text_embedding_workflow=None),
        ),
        lambda session, picture_id: None,
        id="text-embedding",
    ),
    pytest.param(
        lambda vault: MissingPromptMatchFinder(
            vault.db, lambda: SimpleNamespace(clip_service=None)
        ),
        _give_a_prompt,
        id="prompt-match",
    ),
    pytest.param(
        lambda vault: MissingTagPredictionFinder(
            vault.db,
            lambda: SimpleNamespace(
                tagger_settings={"active_tag_plugin": "pixlstash_tagger"},
                tagging_workflow=_PredictionWorkflow(),
            ),
        ),
        _give_a_tag,
        id="tag-predictions",
    ),
    pytest.param(
        lambda vault: MissingSourceFaceLikenessCharacterFinder(vault.db),
        _give_a_source_face,
        id="source-face-likeness",
    ),
    pytest.param(
        lambda vault: LayoutMoveFinder(vault.db), _make_layout_due, id="layout-move"
    ),
]


@pytest.mark.parametrize("make_finder, make_work", _WINDOWED_FINDERS)
def test_held_pictures_do_not_crowd_a_finder_window(
    tmp_path, caplog, make_finder, make_work
):
    """A finder reads a window of ``batch * (inflight + 1)`` rows and
    ``_filter_and_claim`` refuses held pictures. A held run as long as the
    window must be left out at the query, or the finder finds no work while a
    picture waits behind it, for as long as the drive stays unplugged."""
    with Vault(image_root=str(tmp_path)) as vault:
        finder = make_finder(vault)
        window = finder._batch_size() * (max(1, finder.max_inflight_tasks()) + 1)

        def seed(session: Session) -> list[int]:
            ids = []
            for index in range(window + 1):
                picture = Picture(file_path=f"{index}.png", format="png")
                session.add(picture)
                session.flush()
                make_work(session, picture.id)
                ids.append(picture.id)
            session.commit()
            return ids

        *held, waiting = vault.db.run_task(seed)
        # Each mark logs a warning: up to 400 lines a case.
        caplog.set_level(logging.ERROR, logger=UnprocessableImageRegistry.__module__)
        # Outside the image root: a folder missing below it is a deletion.
        unplugged = tmp_path.with_name(tmp_path.name + "-unplugged")
        for pid in held:
            assert vault.db.unprocessable_images.mark_unreachable(
                pid, str(unplugged / f"{pid}.png")
            )

        task = finder.find_task()

        assert task is not None, (
            f"{finder.finder_name()} returned no work while a picture was "
            f"waiting behind {len(held)} held rows"
        )
        assert finder._claimed_picture_ids == {waiting}


def test_an_unreachable_picture_is_held_out_of_the_window_not_retired(tmp_path):
    """The second door into the same starvation - closed WITHOUT deleting.

    Suppression only covers pictures TagTask classes as *undecodable*. A file
    that is merely unreachable - drive unplugged, share down - raises
    ``FileNotFoundError``, which carries ``errno`` 2 and is therefore classed
    *transient*: nothing marks it, the full pass drops the path, no update
    payload is built and the pending sentinel survives, so the finder claims
    it again on every sweep.

    The fix must hold it out of the finders, never retire it. Deleting the
    sentinel would be permanent - only import and an explicit retag ever write
    one - and nothing would put it back: ``MissingFilePurgeTask`` deliberately
    skips a picture whose location is unreachable, and the library scan
    re-adds a sentinel only for a newly inserted row. Suppression is
    reversible, and this state ends by itself when the volume returns.
    """
    with Vault(image_root=str(tmp_path)) as vault:
        names = [f"u{index}.png" for index in range(6)]
        ids = _seed_pending(vault, tmp_path, names)

        def add_face_rows(session: Session):
            for pid in ids:
                session.add(Face(picture_id=pid, face_index=-1))
            session.commit()

        vault.db.run_task(add_face_rows)

        # A whole directory goes away, taking the first five pictures with it.
        # The window is suggested_task_size * (TAGGER_MAX_INFLIGHT + 1) = 4
        # rows, so they fill it completely and the sixth is never reached.
        # Outside the image root: a folder missing below it is a deletion.
        gone = tmp_path.with_name(tmp_path.name + "-unplugged")
        gone.mkdir()
        for name in names[:-1]:
            (tmp_path / name).rename(gone / name)

        def repoint(session: Session):
            for pid, name in zip(ids[:-1], names[:-1]):
                session.get(Picture, pid).file_path = str(gone / name)
            session.commit()

        vault.db.run_task(repoint)
        for name in names[:-1]:
            (gone / name).unlink()
        gone.rmdir()
        good = ids[-1]

        finder = MissingTagFinder(vault.db, _TagEngine)
        offered = set()
        for _sweep in range(6):
            task = finder.find_task()
            if task is None:
                break
            offered.update(task.params["picture_ids"])
            task._tag_pictures_batch()
            finder.on_task_complete(task, None)

        assert good in offered, (
            "the taggable picture was never offered: unreachable files still "
            "own the candidate window"
        )

        # Nothing was deleted. Every unreachable picture keeps its pending
        # sentinel, so remounting the volume returns it to the tag stage.
        def sentinels(session: Session) -> set:
            rows = session.exec(
                select(Tag.picture_id).where(Tag.tag == make_tag_sentinel())
            ).all()
            return set(rows)

        held = vault.db.run_immediate_read_task(sentinels)
        assert set(ids[:-1]) <= held, (
            "an unreachable picture lost its pending sentinel; nothing would "
            "ever put it back and its tags are gone for good"
        )

        # And the hold lifts by itself once the location is back. The set is
        # reused for `ACTIVE_CACHE_TTL_S` (#1206 item 9b: six callers a sweep,
        # and each stat of an unreachable file waits on the dead mount), so the
        # lift lands on the next full re-validation rather than on the next
        # call. Closing the window here rather than sleeping through it.
        registry = vault.db.unprocessable_images
        gone.mkdir()
        for name in names[:-1]:
            Image.fromarray(np.zeros((30, 40, 3), dtype=np.uint8), "RGB").save(
                gone / name
            )
        registry.ACTIVE_CACHE_TTL_S = 0.0
        assert set(ids[:-1]).isdisjoint(registry.active_suppressed_ids()), (
            "the hold did not lift when the directory came back"
        )


def test_the_tag_finder_captures_the_reset_generation_before_its_read(
    tmp_path, monkeypatch
):
    """#1361: a retag landing just after the finder's read must make the task
    older than the reset. Captured after the read, the task would count as
    newer and its output would overwrite the retag."""
    with Vault(image_root=str(tmp_path)) as vault:
        (pid,) = _seed_pending(vault, tmp_path, ["r.png"])

        def add_face_row(session: Session):
            session.add(Face(picture_id=pid, face_index=-1))
            session.commit()

        vault.db.run_task(add_face_row)
        fetch = MissingTagFinder.fetch_missing_tags

        def fetch_then_retag(session, *args):
            pictures = fetch(session, *args)
            vault.db.tag_resets.mark_reset([pid])
            return pictures

        monkeypatch.setattr(
            MissingTagFinder, "fetch_missing_tags", staticmethod(fetch_then_retag)
        )
        task = MissingTagFinder(vault.db, _TagEngine).find_task()

        assert task is not None and task.params["picture_ids"] == [pid]
        assert task._reset_since_capture([pid]) == {pid}


def test_a_whole_batch_transient_failure_deletes_nothing(tmp_path):
    """The trigger that makes retiring an unresolved picture unsafe.

    `wd14.tag_images` returns ``{}`` for the WHOLE batch when its DataLoader
    fails, and `_run_batch` swallows any ONNX exception other than running
    out of GPU memory and returns ``None``. Every picture in the batch is then
    unresolved through no fault of its own. Retiring them would delete their
    pending sentinels permanently, because only import and an explicit retag
    ever write one; the batch must simply be retried instead.
    """
    with Vault(image_root=str(tmp_path)) as vault:
        ids = _seed_pending(vault, tmp_path, ["t0.png", "t1.png"])

        def add_face_rows(session: Session):
            for pid in ids:
                session.add(Face(picture_id=pid, face_index=-1))
            session.commit()

        vault.db.run_task(add_face_rows)

        engine = _TagEngine()
        stalled = _StubWorkflow()
        stalled.tag_images = lambda image_paths, out_raw_scores=None, **_k: {}
        engine.tagging_workflow = stalled

        finder = MissingTagFinder(vault.db, lambda: engine)
        for _sweep in range(3):
            task = finder.find_task()
            assert task is not None, "a transient stall must not retire the batch"
            task._tag_pictures_batch()
            finder.on_task_complete(task, None)

        def sentinels(session: Session) -> set:
            return set(
                session.exec(
                    select(Tag.picture_id).where(Tag.tag == make_tag_sentinel())
                ).all()
            )

        assert vault.db.run_immediate_read_task(sentinels) == set(ids), (
            "a stalled DataLoader deleted the batch's pending sentinels; "
            "nothing would ever put them back"
        )

        # And the work is still there once the stall clears.
        engine.tagging_workflow = _StubWorkflow()
        recovered = finder.find_task()
        assert recovered is not None
        assert set(recovered.params["picture_ids"]) & set(ids)


def test_transient_batch_failures_keep_pending_tag_sentinels_for_retry(tmp_path):
    """A transient plugin failure must not retire retryable pictures."""
    with Vault(image_root=str(tmp_path)) as vault:
        (pid,) = _seed_pending(vault, tmp_path, ["retry.png"])

        def add_face_row(session: Session):
            session.add(Face(picture_id=pid, face_index=-1))
            session.commit()

        vault.db.run_task(add_face_row)

        finder = MissingTagFinder(vault.db, _FailingTagEngine)
        task = finder.find_task()
        assert task is not None
        assert task.params["picture_ids"] == [pid]

        task._tag_pictures_batch()
        finder.on_task_complete(task, None)

        nxt = finder.find_task()
        assert nxt is not None, "transient failure should leave the picture pending"
        assert nxt.params["picture_ids"] == [pid]
