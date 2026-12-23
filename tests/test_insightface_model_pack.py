"""Tests for the configurable InsightFace model pack feature.

These tests never hit the network or load real models: ``FaceAnalysis`` and
``snapshot_download`` are mocked throughout.
"""

import errno
import os
import threading
import time
import types
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

import numpy as np
import pytest
from sqlalchemy import event
from sqlalchemy.pool import NullPool
from sqlmodel import SQLModel, Session, create_engine, select

from pixlstash.db_models.character import Character
from pixlstash.db_models.face import FRAME_SAMPLER_BY_TIME, Face
from pixlstash.db_models.picture import Picture
from pixlstash.event_types import EventType
from pixlstash.scoring.likeness_ranking_cache import LikenessRankingCache
from pixlstash.tasks.base_task import TaskStatus
from pixlstash.tasks.face_extraction_task import FaceExtractionTask
from pixlstash.tasks.face_model_refresh_task import FaceModelRefreshTask, _bbox_iou
from pixlstash.tasks import missing_face_extraction_finder as extraction_finder_module
from pixlstash.tasks import missing_face_model_refresh_finder as refresh_finder_module
from pixlstash.tasks.base_task import TaskCancelledError
from pixlstash.tasks.missing_face_extraction_finder import MissingFaceExtractionFinder
from pixlstash.tasks.missing_face_model_refresh_finder import (
    MissingFaceModelRefreshFinder,
)
from pixlstash.utils.insightface_batched import BatchedFaceRunner
from pixlstash.utils.unprocessable_image_registry import UnprocessableImageRegistry
import pixlstash.utils.insightface_model_utils as model_utils
from pixlstash.vault import Vault


@pytest.fixture(autouse=True)
def _clear_download_backoff():
    """Reset the per-process download-failure backoff so it cannot leak between tests."""
    model_utils._download_failures.clear()
    yield
    model_utils._download_failures.clear()


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _make_engine(model_pack: str, force_cpu: bool = True):
    """Return a minimal stand-in engine exposing only what the face code reads."""
    return types.SimpleNamespace(
        insightface_model_pack=model_pack,
        force_cpu=force_cpu,
        keep_models_in_memory=True,
    )


class _FakeDetection:
    """Stand-in for insightface FaceResult: only bbox + embedding are read."""

    def __init__(self, bbox, embedding):
        self.bbox = np.asarray(bbox, dtype="float32")
        self.embedding = np.asarray(embedding, dtype="float32")


def _reset_face_globals():
    FaceExtractionTask._global_insightface_app = None
    FaceExtractionTask._global_cpu_insightface_app = None


# --------------------------------------------------------------------------- #
# §2 - get_or_init_insightface passes the configured name on both paths
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("pack", ["buffalo_l", "auraface"])
@pytest.mark.parametrize("cpu_spillover", [False, True])
def test_get_or_init_passes_model_pack_name(pack, cpu_spillover):
    _reset_face_globals()
    engine = _make_engine(pack)

    fake_app = mock.MagicMock(name="FaceAnalysisInstance")
    with (
        mock.patch.object(model_utils, "ensure_model_pack_available") as ensure,
        mock.patch(
            "pixlstash.tasks.face_extraction_task.ensure_model_pack_available"
        ) as ensure_in_task,
        # FaceAnalysis is imported inside get_or_init_insightface (the ML libs
        # are function-local so the server does not pay for them at import -
        # backend_architecture §3), so the source module is the patch target.
        mock.patch(
            "insightface.app.FaceAnalysis",
            return_value=fake_app,
        ) as fa,
        mock.patch("torch.cuda.is_available", return_value=False),
    ):
        FaceExtractionTask.get_or_init_insightface(engine, cpu_spillover=cpu_spillover)

    # The task imports ensure_model_pack_available by name, so that is the patch
    # that must have fired; the module-level patch is just belt-and-braces.
    assert ensure_in_task.called or ensure.called
    fa.assert_called_once()
    _, kwargs = fa.call_args
    assert kwargs.get("name") == pack
    # The root is passed explicitly rather than left to FaceAnalysis's own
    # `~/.insightface` default, which is what makes it relocatable at all.
    assert kwargs.get("root") == model_utils.insightface_root()
    _reset_face_globals()


def test_get_or_init_bounds_every_cuda_session_by_the_budget():
    """Five ORT sessions, one options dict each: the CUDA one carries the
    budget-derived arena cap so the pack can stay resident for a pass."""
    from pixlstash.inference.vram_budget import ORT_ARENA_SHARE, VramBudget

    _reset_face_globals()
    budget = VramBudget.__new__(VramBudget)
    budget._device = "cuda"
    budget._max_vram_usage_mb = 8192
    engine = _make_engine("buffalo_l", force_cpu=False)
    engine.vram_budget = budget
    with (
        mock.patch("pixlstash.tasks.face_extraction_task.ensure_model_pack_available"),
        mock.patch("insightface.app.FaceAnalysis") as fa,
        mock.patch("torch.cuda.is_available", return_value=True),
        mock.patch(
            "onnxruntime.get_available_providers",
            return_value=["CUDAExecutionProvider", "CPUExecutionProvider"],
        ),
    ):
        FaceExtractionTask.get_or_init_insightface(engine)
    kwargs = fa.call_args.kwargs
    assert kwargs["providers"] == ["CUDAExecutionProvider", "CPUExecutionProvider"]
    assert fa.return_value.prepare.call_args.kwargs["ctx_id"] == 0
    cuda_options, cpu_options = kwargs["provider_options"]
    assert cuda_options == budget.ort_cuda_provider_options(
        ORT_ARENA_SHARE["insightface_session"]
    )
    # Never capped: a capped detector failed in the field the evening it
    # shipped. HEURISTIC stays - det_size never changes, EXHAUSTIVE only cost
    # seconds per reload.
    assert "gpu_mem_limit" not in cuda_options
    assert "arena_extend_strategy" not in cuda_options
    assert cuda_options["cudnn_conv_algo_search"] == "HEURISTIC"
    assert cpu_options == {}
    _reset_face_globals()


@pytest.mark.parametrize(
    "available, expected, ctx_id",
    [
        # A ROCm torch beside the bundled CPU ORT: no CUDA provider ORT cannot
        # load, and ctx_id=-1 so InsightFace does not pretend it is on a GPU.
        (["CPUExecutionProvider"], ["CPUExecutionProvider"], -1),
        # The AMD ORT build (#458): the GPU, and ctx_id=0 so prepare() keeps it.
        (
            ["MIGraphXExecutionProvider", "CPUExecutionProvider"],
            ["MIGraphXExecutionProvider", "CPUExecutionProvider"],
            0,
        ),
        # OpenVINO stays out of face extraction: unmeasured on det_10g.
        (
            ["OpenVINOExecutionProvider", "CPUExecutionProvider"],
            ["CPUExecutionProvider"],
            -1,
        ),
    ],
)
def test_get_or_init_on_a_rocm_host_uses_what_ort_offers(available, expected, ctx_id):
    from pixlstash.inference.vram_budget import VramBudget

    _reset_face_globals()
    budget = VramBudget.__new__(VramBudget)
    budget._device = "cuda"
    budget._max_vram_usage_mb = 8192
    engine = _make_engine("buffalo_l", force_cpu=False)
    engine.vram_budget = budget
    with (
        mock.patch("pixlstash.tasks.face_extraction_task.ensure_model_pack_available"),
        mock.patch("insightface.app.FaceAnalysis") as fa,
        # ROCm torch answers through the CUDA API.
        mock.patch("torch.cuda.is_available", return_value=True),
        mock.patch("onnxruntime.get_available_providers", return_value=available),
    ):
        FaceExtractionTask.get_or_init_insightface(engine)
    kwargs = fa.call_args.kwargs
    assert kwargs["providers"] == expected
    # The CUDA arena options never reach an AMD or CPU provider.
    assert kwargs["provider_options"] == [{}] * len(expected)
    assert fa.return_value.prepare.call_args.kwargs["ctx_id"] == ctx_id
    _reset_face_globals()


def test_get_or_init_says_so_when_the_gpu_provider_did_not_load():
    """An advertised provider whose libraries are missing loads as CPU silently."""
    from pixlstash.inference.vram_budget import VramBudget
    from pixlstash.tasks import face_extraction_task

    budget = VramBudget.__new__(VramBudget)
    budget._device = "cuda"
    budget._max_vram_usage_mb = 8192
    engine = _make_engine("buffalo_l", force_cpu=False)
    engine.vram_budget = budget
    for loaded, warned in (
        (["CPUExecutionProvider"], True),
        (["MIGraphXExecutionProvider", "CPUExecutionProvider"], False),
    ):
        _reset_face_globals()
        with (
            mock.patch.object(face_extraction_task, "ensure_model_pack_available"),
            mock.patch("insightface.app.FaceAnalysis") as fa,
            mock.patch("torch.cuda.is_available", return_value=True),
            mock.patch(
                "onnxruntime.get_available_providers",
                return_value=["MIGraphXExecutionProvider", "CPUExecutionProvider"],
            ),
            mock.patch.object(face_extraction_task.logger, "warning") as warning,
        ):
            fa.return_value.det_model.session.get_providers.return_value = loaded
            FaceExtractionTask.get_or_init_insightface(engine)
        assert warning.called is warned, loaded
    _reset_face_globals()


def test_the_recogniser_is_called_in_chunks_that_fit_its_arena_cap():
    """One call for every face in a hundred stills is unbounded; a face-dense
    batch would push the capped recognition session over its limit."""
    from pixlstash.utils.insightface_batched import (
        RECOGNITION_CHUNK,
        BatchedFaceRunner,
    )

    calls = []

    class _Rec:
        input_size = (112, 112)

        def get_feat(self, crops):
            calls.append(len(crops))
            return np.tile(np.arange(len(crops), dtype="float32")[:, None], (1, 512))

    class _Det:
        def detect(self, img):
            n = int(img[0, 0, 0])
            return np.zeros((n, 5), "float32"), np.zeros((n, 5, 2), "float32")

    app = types.SimpleNamespace(det_model=_Det(), models={"recognition": _Rec()})
    faces_per_image = [RECOGNITION_CHUNK, 1, RECOGNITION_CHUNK + 2]
    images = [np.full((8, 8, 3), n, "uint8") for n in faces_per_image]
    with mock.patch(
        "insightface.utils.face_align.norm_crop",
        side_effect=lambda img, landmark, image_size: img,
    ):
        results = BatchedFaceRunner(app).run_batch(images)

    total = sum(faces_per_image)
    assert calls == [RECOGNITION_CHUNK] * (total // RECOGNITION_CHUNK) + [
        total % RECOGNITION_CHUNK
    ]
    assert [len(r) for r in results] == faces_per_image
    # Every face got its own row, in order, across the chunk boundaries.
    got = [f.embedding[0] for r in results for f in r]
    assert got == [i % RECOGNITION_CHUNK for i in range(total)]


@pytest.mark.parametrize("override", [None, 0.1])
def test_a_threshold_override_holds_for_its_own_run_only(override):
    """A sensitive run detects at its threshold and puts the app's back."""
    seen = []

    class _Det:
        det_thresh = 0.25

        def detect(self, img):
            seen.append(self.det_thresh)
            return np.zeros((0, 5), "float32"), None

    det = _Det()
    app = types.SimpleNamespace(det_model=det, models={})
    BatchedFaceRunner(app, det_thresh=override).run_batch([np.zeros((8, 8, 3))])

    assert seen == [override or 0.25]
    assert det.det_thresh == 0.25


@pytest.mark.parametrize("cpu_spillover", [False, True])
def test_get_or_init_loads_from_the_recorded_root(tmp_path, monkeypatch, cpu_spillover):
    """A relocated root is where the packs are downloaded to *and* loaded from.

    The two have to agree or the relocation is worse than not offering one: the
    shelf would report the packs on the new drive while ``FaceAnalysis`` quietly
    re-downloaded them to the old one. Both go through
    ``insightface_model_utils.insightface_root()``, so this asserts the one
    recorded root reaches both callers.

    The record itself is stubbed rather than written: ``set_insightface_root``
    writes a real file in the platform user data directory, which a unit test
    has no business touching.
    """
    _reset_face_globals()
    relocated = str(tmp_path / "big-drive" / ".insightface")
    monkeypatch.setattr(model_utils, "_configured_root", lambda: relocated)
    try:
        assert model_utils._pack_dir("buffalo_l") == os.path.join(
            relocated, "models", "buffalo_l"
        )
        with (
            mock.patch(
                "pixlstash.tasks.face_extraction_task.ensure_model_pack_available"
            ),
            mock.patch("insightface.app.FaceAnalysis") as fa,
            mock.patch("torch.cuda.is_available", return_value=False),
        ):
            FaceExtractionTask.get_or_init_insightface(
                _make_engine("buffalo_l"), cpu_spillover=cpu_spillover
            )
        assert fa.call_args.kwargs.get("root") == relocated
    finally:
        _reset_face_globals()


# --------------------------------------------------------------------------- #
# §2 - unknown pack fails closed
# --------------------------------------------------------------------------- #


def test_unknown_pack_fails_closed(caplog):
    with pytest.raises(ValueError, match="Unknown InsightFace model pack"):
        model_utils.validate_model_pack("definitely_not_a_pack")
    assert any("Unknown InsightFace model pack" in r.message for r in caplog.records)


def test_get_or_init_unknown_pack_raises():
    _reset_face_globals()
    engine = _make_engine("bogus_pack")
    with (
        # Patch the source module: the import is function-local (see above).
        mock.patch("insightface.app.FaceAnalysis") as fa,
        mock.patch("torch.cuda.is_available", return_value=False),
    ):
        with pytest.raises(ValueError, match="Unknown InsightFace model pack"):
            FaceExtractionTask.get_or_init_insightface(engine)
    fa.assert_not_called()
    _reset_face_globals()


# --------------------------------------------------------------------------- #
# §3 - auto-download behaviour
# --------------------------------------------------------------------------- #


def test_auraface_downloads_when_absent(tmp_path, monkeypatch):
    # Point the insightface root at a temp dir so nothing exists yet.
    monkeypatch.setattr(model_utils, "_configured_root", lambda: str(tmp_path))

    # Fake snapshot dir containing the .onnx files at its root.
    snapshot_dir = tmp_path / "hf_snapshot"
    snapshot_dir.mkdir()
    for name in ("scrfd_10g_bnkps.onnx", "glintr100.onnx"):
        (snapshot_dir / name).write_bytes(b"onnx")

    fake_snapshot = mock.MagicMock(return_value=str(snapshot_dir))
    with mock.patch.dict(
        "sys.modules",
        {"huggingface_hub": types.SimpleNamespace(snapshot_download=fake_snapshot)},
    ):
        model_utils.ensure_model_pack_available("auraface")

    fake_snapshot.assert_called_once()
    _, kwargs = fake_snapshot.call_args
    assert kwargs.get("revision") == model_utils._AURAFACE_REVISION

    dest = tmp_path / "models" / "auraface"
    assert (dest / "scrfd_10g_bnkps.onnx").exists()
    assert (dest / "glintr100.onnx").exists()


def test_auraface_not_downloaded_when_present(tmp_path, monkeypatch):
    monkeypatch.setattr(model_utils, "_configured_root", lambda: str(tmp_path))
    dest = tmp_path / "models" / "auraface"
    dest.mkdir(parents=True)
    for name in ("scrfd_10g_bnkps.onnx", "glintr100.onnx"):
        (dest / name).write_bytes(b"onnx")

    fake_snapshot = mock.MagicMock()
    with mock.patch.dict(
        "sys.modules",
        {"huggingface_hub": types.SimpleNamespace(snapshot_download=fake_snapshot)},
    ):
        model_utils.ensure_model_pack_available("auraface")

    fake_snapshot.assert_not_called()


def test_buffalo_l_never_downloads(tmp_path, monkeypatch):
    monkeypatch.setattr(model_utils, "_configured_root", lambda: str(tmp_path))
    fake_snapshot = mock.MagicMock()
    with mock.patch.dict(
        "sys.modules",
        {"huggingface_hub": types.SimpleNamespace(snapshot_download=fake_snapshot)},
    ):
        model_utils.ensure_model_pack_available("buffalo_l")
    fake_snapshot.assert_not_called()


def test_auraface_download_failure_raises_with_manual_hint(tmp_path, monkeypatch):
    monkeypatch.setattr(model_utils, "_configured_root", lambda: str(tmp_path))

    def _boom(*a, **k):
        raise OSError("network down")

    with mock.patch.dict(
        "sys.modules",
        {"huggingface_hub": types.SimpleNamespace(snapshot_download=_boom)},
    ):
        with pytest.raises(RuntimeError, match="place the pack manually"):
            model_utils.ensure_model_pack_available("auraface")


def test_auraface_download_backoff_suppresses_repeated_attempts(tmp_path, monkeypatch):
    monkeypatch.setattr(model_utils, "_configured_root", lambda: str(tmp_path))

    calls = {"n": 0}

    def _boom(*a, **k):
        calls["n"] += 1
        raise OSError("network down")

    with mock.patch.dict(
        "sys.modules",
        {"huggingface_hub": types.SimpleNamespace(snapshot_download=_boom)},
    ):
        # First attempt reaches the network and fails (records the failure time).
        with pytest.raises(RuntimeError, match="place the pack manually"):
            model_utils.ensure_model_pack_available("auraface")
        assert calls["n"] == 1

        # A second attempt inside the backoff window is short-circuited: no extra
        # network call, and the error explains it is in backoff (not re-logged loud).
        with pytest.raises(RuntimeError, match="backoff"):
            model_utils.ensure_model_pack_available("auraface")
        assert calls["n"] == 1


def test_auraface_download_backoff_expires_then_retries(tmp_path, monkeypatch):
    monkeypatch.setattr(model_utils, "_configured_root", lambda: str(tmp_path))
    # Simulate a failure that happened longer ago than the backoff window.
    model_utils._download_failures["auraface"] = (
        time.monotonic() - model_utils._DOWNLOAD_BACKOFF_SECONDS - 1.0
    )

    snapshot_dir = tmp_path / "hf_snapshot"
    snapshot_dir.mkdir()
    (snapshot_dir / "glintr100.onnx").write_bytes(b"onnx")
    fake_snapshot = mock.MagicMock(return_value=str(snapshot_dir))

    with mock.patch.dict(
        "sys.modules",
        {"huggingface_hub": types.SimpleNamespace(snapshot_download=fake_snapshot)},
    ):
        # Window elapsed → it retries, succeeds, and clears the failure record.
        model_utils.ensure_model_pack_available("auraface")

    fake_snapshot.assert_called_once()
    assert "auraface" not in model_utils._download_failures


def test_auraface_copy_stopped_part_way_is_downloaded_again(tmp_path, monkeypatch):
    # A pack folder holding only the files copied before the disk filled would
    # load without the rest (without the recogniser, every face is stored with
    # no embedding). It must not count as installed, here or on the shelf.
    monkeypatch.setattr(model_utils, "_configured_root", lambda: str(tmp_path))
    dest = tmp_path / "models" / "auraface"
    snapshot_dir = tmp_path / "hf_snapshot"
    snapshot_dir.mkdir()
    for name in ("scrfd_10g_bnkps.onnx", "glintr100.onnx"):
        (snapshot_dir / name).write_bytes(b"onnx")
    fake_snapshot = mock.MagicMock(return_value=str(snapshot_dir))
    real_copy = model_utils.shutil.copy2
    copies = {"n": 0}

    def _disk_full_on_second_file(src, dst):
        copies["n"] += 1
        if copies["n"] == 2:
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_copy(src, dst)

    with mock.patch.dict(
        "sys.modules",
        {"huggingface_hub": types.SimpleNamespace(snapshot_download=fake_snapshot)},
    ):
        with mock.patch.object(model_utils.shutil, "copy2", _disk_full_on_second_file):
            with pytest.raises(RuntimeError, match="place the pack manually"):
                model_utils.ensure_model_pack_available("auraface")
        assert not dest.exists()
        model_utils._download_failures.clear()  # the backoff window has passed

        model_utils.ensure_model_pack_available("auraface")
        assert sorted(os.listdir(dest)) == ["glintr100.onnx", "scrfd_10g_bnkps.onnx"]

        # The complete pack is taken as installed: no third download.
        model_utils.ensure_model_pack_available("auraface")
    assert fake_snapshot.call_count == 2


def test_auraface_pack_appears_whole_or_not_at_all(tmp_path, monkeypatch):
    # The process can stop between any two moves, and what the pack folder
    # holds at that point is what the next start takes as installed.
    monkeypatch.setattr(model_utils, "_configured_root", lambda: str(tmp_path))
    dest = tmp_path / "models" / "auraface"
    dest.mkdir(parents=True)  # left empty by an earlier failed download
    snapshot_dir = tmp_path / "hf_snapshot"
    snapshot_dir.mkdir()
    pack = ["glintr100.onnx", "scrfd_10g_bnkps.onnx"]
    for name in pack:
        (snapshot_dir / name).write_bytes(b"onnx")
    real_replace = os.replace
    seen = []

    def _replace_then_look(src, dst):
        real_replace(src, dst)
        seen.append(sorted(os.listdir(dest)))

    hub = types.SimpleNamespace(snapshot_download=lambda *_a, **_k: str(snapshot_dir))
    with mock.patch.dict("sys.modules", {"huggingface_hub": hub}):
        with mock.patch.object(model_utils.os, "replace", _replace_then_look):
            model_utils.ensure_model_pack_available("auraface")
    assert seen == [pack]


def test_a_pack_an_older_copy_left_half_done_is_completed(tmp_path, monkeypatch):
    # Before packs were copied in whole, a copy that stopped part-way left its
    # first files in the pack folder, here beside a file of the user's. The pack
    # must be taken as missing and completed, and the user's file kept.
    monkeypatch.setattr(model_utils, "_configured_root", lambda: str(tmp_path))
    dest = tmp_path / "models" / "auraface"
    dest.mkdir(parents=True)
    (dest / "scrfd_10g_bnkps.onnx").write_bytes(b"part")
    (dest / "README.md").write_text("notes")
    snapshot_dir = tmp_path / "hf_snapshot"
    snapshot_dir.mkdir()
    pack = ["glintr100.onnx", "scrfd_10g_bnkps.onnx"]
    for name in pack:
        (snapshot_dir / name).write_bytes(b"onnx")
    fake_snapshot = mock.MagicMock(return_value=str(snapshot_dir))
    with mock.patch.dict(
        "sys.modules",
        {"huggingface_hub": types.SimpleNamespace(snapshot_download=fake_snapshot)},
    ):
        model_utils.ensure_model_pack_available("auraface")
    fake_snapshot.assert_called_once()
    assert sorted(os.listdir(dest)) == ["README.md", *pack]
    assert (dest / "scrfd_10g_bnkps.onnx").read_bytes() == b"onnx"
    assert (dest / "README.md").read_text() == "notes"


def test_a_linked_pack_folder_is_filled_where_it_points(tmp_path, monkeypatch):
    monkeypatch.setattr(model_utils, "_configured_root", lambda: str(tmp_path))
    real_dir = tmp_path / "elsewhere" / "auraface"
    real_dir.mkdir(parents=True)
    (real_dir / "notes.txt").write_text("the user's")
    dest = tmp_path / "models" / "auraface"
    dest.parent.mkdir()
    try:
        os.symlink(real_dir, dest, target_is_directory=True)
    except OSError as exc:  # Windows without the symlink right
        pytest.skip(f"cannot make a symlink here: {exc}")
    snapshot_dir = tmp_path / "hf_snapshot"
    snapshot_dir.mkdir()
    pack = ["glintr100.onnx", "scrfd_10g_bnkps.onnx"]
    for name in pack:
        (snapshot_dir / name).write_bytes(b"onnx")
    hub = types.SimpleNamespace(snapshot_download=lambda *_a, **_k: str(snapshot_dir))
    with mock.patch.dict("sys.modules", {"huggingface_hub": hub}):
        model_utils.ensure_model_pack_available("auraface")
    assert dest.is_symlink()
    assert sorted(os.listdir(real_dir)) == sorted([*pack, "notes.txt"])
    assert (real_dir / "notes.txt").read_text() == "the user's"


def test_a_linked_pack_file_on_another_drive_is_replaced_not_written_through(
    tmp_path, monkeypatch
):
    # The pack folder holds a link to a file outside it, and the detector is
    # missing. A move across drives copies; the copy must not overwrite the
    # file the link points at.
    monkeypatch.setattr(model_utils, "_configured_root", lambda: str(tmp_path))
    outside = tmp_path / "elsewhere" / "mine.onnx"
    outside.parent.mkdir()
    outside.write_bytes(b"keep")
    dest = tmp_path / "models" / "auraface"
    dest.mkdir(parents=True)
    try:
        os.symlink(outside, dest / "glintr100.onnx")
    except OSError as exc:  # Windows without the symlink right
        pytest.skip(f"cannot make a symlink here: {exc}")
    snapshot_dir = tmp_path / "hf_snapshot"
    snapshot_dir.mkdir()
    for name in ("glintr100.onnx", "scrfd_10g_bnkps.onnx"):
        (snapshot_dir / name).write_bytes(b"onnx")
    staging = str(dest) + model_utils.PARTIAL_SUFFIX
    real_rename = os.rename

    def _rename_across_drives(src, dst):
        if str(src).startswith(staging + os.sep):
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        real_rename(src, dst)

    hub = types.SimpleNamespace(snapshot_download=lambda *_a, **_k: str(snapshot_dir))
    with mock.patch.dict("sys.modules", {"huggingface_hub": hub}):
        with mock.patch.object(model_utils.os, "rename", _rename_across_drives):
            model_utils.ensure_model_pack_available("auraface")
    assert outside.read_bytes() == b"keep"
    assert not (dest / "glintr100.onnx").is_symlink()
    assert (dest / "glintr100.onnx").read_bytes() == b"onnx"


def test_a_copy_to_another_drive_cut_short_leaves_the_pack_missing(
    tmp_path, monkeypatch
):
    # An older copy left a short detector in the pack folder, which is on
    # another drive, so the repair copies both files in. The disk fills
    # part-way through the detector. Both names holding a file, the short one
    # among them, would count as installed and never be repaired.
    monkeypatch.setattr(model_utils, "_configured_root", lambda: str(tmp_path))
    dest = tmp_path / "models" / "auraface"
    dest.mkdir(parents=True)
    (dest / "scrfd_10g_bnkps.onnx").write_bytes(b"on")
    snapshot_dir = tmp_path / "hf_snapshot"
    snapshot_dir.mkdir()
    pack = ["glintr100.onnx", "scrfd_10g_bnkps.onnx"]
    for name in pack:
        (snapshot_dir / name).write_bytes(b"onnx")
    staging = str(dest) + model_utils.PARTIAL_SUFFIX
    real_rename = os.rename
    real_copyfile = model_utils.shutil.copyfile

    def _rename_across_drives(src, dst):
        if str(src).startswith(staging + os.sep):
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        real_rename(src, dst)

    def _disk_full_part_way(src, dst, **kwargs):
        if str(src) != os.path.join(staging, "scrfd_10g_bnkps.onnx"):
            return real_copyfile(src, dst, **kwargs)
        with open(dst, "wb") as out:
            out.write(b"on")
        raise OSError(errno.ENOSPC, "No space left on device")

    hub = types.SimpleNamespace(snapshot_download=lambda *_a, **_k: str(snapshot_dir))
    with mock.patch.dict("sys.modules", {"huggingface_hub": hub}):
        with (
            mock.patch.object(model_utils.os, "rename", _rename_across_drives),
            mock.patch.object(model_utils.shutil, "copyfile", _disk_full_part_way),
        ):
            with pytest.raises(RuntimeError, match="place the pack manually"):
                model_utils.ensure_model_pack_available("auraface")
        assert not model_utils._pack_is_present("auraface")
        model_utils._download_failures.clear()  # the backoff window has passed

        model_utils.ensure_model_pack_available("auraface")
    assert sorted(os.listdir(dest)) == pack
    assert (dest / "scrfd_10g_bnkps.onnx").read_bytes() == b"onnx"


def test_a_refused_rename_leaves_the_pack_missing(tmp_path, monkeypatch):
    # An older copy left a short detector and no recogniser. Of the two
    # renames into place, the second is refused, as Windows refuses one while
    # another program has the file open. The new recogniser beside the old
    # short detector would count as installed and never be repaired.
    monkeypatch.setattr(model_utils, "_configured_root", lambda: str(tmp_path))
    dest = tmp_path / "models" / "auraface"
    dest.mkdir(parents=True)
    (dest / "scrfd_10g_bnkps.onnx").write_bytes(b"on")
    snapshot_dir = tmp_path / "hf_snapshot"
    snapshot_dir.mkdir()
    pack = ["glintr100.onnx", "scrfd_10g_bnkps.onnx"]
    for name in pack:
        (snapshot_dir / name).write_bytes(b"onnx")
    real_replace = os.replace
    renames = []

    def _second_rename_refused(src, dst):
        renames.append(dst)
        if len(renames) == 2:
            raise PermissionError(errno.EACCES, "The file is in use")
        real_replace(src, dst)

    hub = types.SimpleNamespace(snapshot_download=lambda *_a, **_k: str(snapshot_dir))
    with mock.patch.dict("sys.modules", {"huggingface_hub": hub}):
        with mock.patch.object(model_utils.os, "replace", _second_rename_refused):
            with pytest.raises(RuntimeError, match="place the pack manually"):
                model_utils.ensure_model_pack_available("auraface")
        assert not model_utils._pack_is_present("auraface")
        model_utils._download_failures.clear()  # the backoff window has passed

        model_utils.ensure_model_pack_available("auraface")
    assert sorted(os.listdir(dest)) == pack
    assert (dest / "scrfd_10g_bnkps.onnx").read_bytes() == b"onnx"


def test_two_callers_at_once_get_the_pack_from_one_download(tmp_path, monkeypatch):
    # Face extraction's GPU and CPU workers can both ask for the pack on the
    # first run. The second must wait for the first one's download rather than
    # copy into the same staging folder.
    monkeypatch.setattr(model_utils, "_configured_root", lambda: str(tmp_path))
    dest = tmp_path / "models" / "auraface"
    snapshot_dir = tmp_path / "hf_snapshot"
    snapshot_dir.mkdir()
    pack = ["glintr100.onnx", "scrfd_10g_bnkps.onnx"]
    for name in pack:
        (snapshot_dir / name).write_bytes(b"onnx")
    errors = []

    def _ask_for_the_pack():
        try:
            model_utils.ensure_model_pack_available("auraface")
        except RuntimeError as exc:
            errors.append(exc)

    other_worker = threading.Thread(target=_ask_for_the_pack)
    # Set when the other worker reaches the lock, or, with no lock, once it
    # has looked for the pack. Either way the first download then goes on.
    reached = threading.Event()
    real_lock = model_utils._provision_lock
    real_is_present = model_utils._pack_is_present

    class _Lock:
        def __enter__(self):
            if threading.current_thread() is other_worker:
                reached.set()
            return real_lock.__enter__()

        def __exit__(self, *exc_info):
            return real_lock.__exit__(*exc_info)

    def _is_present(model_pack):
        present = real_is_present(model_pack)
        if threading.current_thread() is other_worker:
            reached.set()
        return present

    monkeypatch.setattr(model_utils, "_provision_lock", _Lock())
    monkeypatch.setattr(model_utils, "_pack_is_present", _is_present)
    downloads = []

    def _download(*_args, **_kwargs):
        downloads.append(threading.current_thread())
        if len(downloads) == 1:
            # The other worker asks while this download is still running.
            other_worker.start()
            assert reached.wait(timeout=10)
        return str(snapshot_dir)

    hub = types.SimpleNamespace(snapshot_download=_download)
    with mock.patch.dict("sys.modules", {"huggingface_hub": hub}):
        _ask_for_the_pack()
        other_worker.join()
    assert errors == []
    assert len(downloads) == 1
    assert sorted(os.listdir(dest)) == pack


# --------------------------------------------------------------------------- #
# §4 - migration backfill (helper SQL on a temp SQLite DB)
# --------------------------------------------------------------------------- #


def _make_sqlite(tmp_path, name="t.db"):
    db_path = tmp_path / name
    engine = create_engine(f"sqlite:///{db_path}", echo=False, poolclass=NullPool)

    @event.listens_for(engine, "connect")
    def _fk(dbapi_connection, _record):
        cur = dbapi_connection.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    SQLModel.metadata.create_all(engine)
    return engine


def test_migration_backfill_sets_buffalo_l(tmp_path):
    engine = _make_sqlite(tmp_path)
    with Session(engine) as session:
        pic = Picture(file_path="p.jpg")
        session.add(pic)
        session.commit()
        session.refresh(pic)
        # Simulate pre-migration rows: model_pack NULL.
        f1 = Face(picture_id=pic.id, frame_index=0, face_index=0, bbox=[0, 0, 4, 4])
        f1.model_pack = None
        f2 = Face(picture_id=pic.id, frame_index=0, face_index=1, bbox=[5, 5, 9, 9])
        f2.model_pack = None
        session.add(f1)
        session.add(f2)
        session.commit()

    # Apply the migration's backfill SQL (mirrors 0052 upgrade()).
    from sqlalchemy import String, column, table, update

    face_tbl = table("face", column("model_pack", String))
    with engine.begin() as conn:
        conn.execute(
            update(face_tbl)
            .where(face_tbl.c.model_pack.is_(None))
            .values(model_pack="buffalo_l")
        )

    with Session(engine) as session:
        packs = session.exec(select(Face.model_pack)).all()
    assert set(packs) == {"buffalo_l"}


# --------------------------------------------------------------------------- #
# §4 - model_pack recorded on newly-written faces (incl. sentinel)
# --------------------------------------------------------------------------- #


class _FakeDB:
    """Minimal DB shim: runs submitted writes synchronously on a real session."""

    def __init__(self, engine, image_root):
        self._engine = engine
        self.image_root = image_root

    def submit_task(self, fn, *args, priority=None, **kwargs):
        with Session(self._engine) as session:
            fn(session, *args, **kwargs)

    def run_immediate_read_task(self, fn, *args, **kwargs):
        with Session(self._engine) as session:
            return fn(session, *args, **kwargs)


def test_model_pack_set_on_written_faces_including_sentinel(tmp_path, monkeypatch):
    engine = _make_sqlite(tmp_path)
    img_root = tmp_path / "imgs"
    img_root.mkdir()

    # Two pictures: one with a detected face, one with none (sentinel path).
    with Session(engine) as session:
        pic_face = Picture(file_path="has_face.jpg")
        pic_none = Picture(file_path="no_face.jpg")
        session.add(pic_face)
        session.add(pic_none)
        session.commit()
        session.refresh(pic_face)
        session.refresh(pic_none)
        pic_face_id, pic_none_id = pic_face.id, pic_none.id

    db = _FakeDB(engine, str(img_root))
    inf_engine = _make_engine("auraface")

    with Session(engine) as session:
        pics = session.exec(select(Picture)).all()

    task = FaceExtractionTask(database=db, engine=inf_engine, pictures=list(pics))

    # Stub the InsightFace init and the per-image loader/detector so no models or
    # files are needed. The "has_face" picture returns one detection; the other
    # returns none → sentinel.
    monkeypatch.setattr(task, "_init_insightface_app", lambda: None)
    # _extract_features builds a BatchedFaceRunner(app) unconditionally (only used
    # for the video path); give the stub a det_model so construction succeeds.
    task._insightface_app = mock.MagicMock(name="FaceAnalysisStub")
    monkeypatch.setattr(
        FaceExtractionTask,
        "_has_faces",
        lambda self, pid: False,
    )

    fake_img = np.zeros((64, 64, 3), dtype="uint8")

    def _fake_load(path, max_side):
        return fake_img, 1.0

    monkeypatch.setattr(
        "pixlstash.tasks.face_extraction_task.ImageUtils.load_image_bgr_reduced",
        _fake_load,
    )

    # The task preloads images; emulate the preloaded dict so detection runs on
    # the chunk via batched_detections keyed by resolved path.
    def _resolve(image_root, file_path):
        return os.path.join(image_root, file_path)

    monkeypatch.setattr(
        "pixlstash.tasks.face_extraction_task.ImageUtils.resolve_picture_path",
        _resolve,
    )

    # Preload both images so the batched-detection branch is exercised.
    task._preloaded_images = {
        os.path.join(str(img_root), "has_face.jpg"): (fake_img, 1.0),
        os.path.join(str(img_root), "no_face.jpg"): (fake_img, 1.0),
    }

    def _detect_by_path(app, images):
        # has_face.jpg is added to the batch first (insertion order of dict).
        results = []
        for idx, _ in enumerate(images):
            if idx == 0:
                results.append([_FakeDetection([10, 10, 30, 30], np.ones(512))])
            else:
                results.append([])
        return results

    monkeypatch.setattr(
        FaceExtractionTask, "detect_faces_in_images", staticmethod(_detect_by_path)
    )
    # The face-extraction thumbnail step is now pure geometry (no image encode or
    # file write), so no thumbnail I/O needs to be stubbed out here.

    changed, bulk_faces, _crops = task._extract_features(list(pics))
    # Persist via the fake DB.
    task._flush_to_db(bulk_faces, [])

    with Session(engine) as session:
        faces = session.exec(select(Face)).all()
        by_pic = {}
        for f in faces:
            by_pic.setdefault(f.picture_id, []).append(f)

    # Every written face (real or sentinel) carries the configured pack.
    assert faces, "expected faces to be written"
    assert all(f.model_pack == "auraface" for f in faces)
    # The no-face picture got a sentinel row (face_index == -1).
    assert any(f.face_index == -1 for f in by_pic.get(pic_none_id, []))
    # The detected face keeps the face detailer's box: widened 1.25x about its
    # centre, without the round-up, so Detail face need not detect again.
    (found,) = by_pic[pic_face_id]
    assert found.detail_bbox == [7.5, 7.5, 32.5, 32.5]


# --------------------------------------------------------------------------- #
# §6 - stale-pack finder selection
# --------------------------------------------------------------------------- #


def test_finder_selects_only_stale_pack_pictures(tmp_path):
    engine = _make_sqlite(tmp_path)
    with Session(engine) as session:
        stale = Picture(file_path="stale.jpg")
        current = Picture(file_path="current.jpg")
        session.add(stale)
        session.add(current)
        session.commit()
        session.refresh(stale)
        session.refresh(current)
        stale_id, current_id = stale.id, current.id

        fa = Face(picture_id=stale_id, frame_index=0, face_index=0, bbox=[0, 0, 4, 4])
        fa.model_pack = "buffalo_l"
        fa.features = np.zeros(512, dtype="float32").tobytes()
        fb = Face(picture_id=current_id, frame_index=0, face_index=0, bbox=[0, 0, 4, 4])
        fb.model_pack = "auraface"
        fb.features = np.zeros(512, dtype="float32").tobytes()
        session.add(fa)
        session.add(fb)
        session.commit()

    db = _FakeDB(engine, str(tmp_path))
    finder = MissingFaceModelRefreshFinder(
        database=db, engine_getter=lambda: _make_engine("auraface")
    )

    with Session(engine) as session:
        selected = finder._fetch_stale_pack_pictures(session, "auraface")

    selected_ids = {p.id for p in selected}
    assert stale_id in selected_ids
    assert current_id not in selected_ids


def test_finder_yields_to_face_extraction():
    from pixlstash.tasks.task_type import TaskType

    finder = MissingFaceModelRefreshFinder(database=None, engine_getter=lambda: None)
    assert finder.depends_on() == [TaskType.FACE_EXTRACTION]


# --------------------------------------------------------------------------- #
# §5 - in-place refresh preserves character_id
# --------------------------------------------------------------------------- #


def test_refresh_updates_in_place_preserving_character(tmp_path):
    engine = _make_sqlite(tmp_path)
    with Session(engine) as session:
        char = Character(name="Alice")
        session.add(char)
        session.commit()
        session.refresh(char)

        pic = Picture(file_path="p.jpg")
        session.add(pic)
        session.commit()
        session.refresh(pic)
        pic_id, char_id = pic.id, char.id

        old = Face(
            picture_id=pic_id,
            frame_index=0,
            face_index=0,
            bbox=[10, 10, 30, 30],
            features=np.zeros(512, dtype="float32").tobytes(),
        )
        old.model_pack = "buffalo_l"
        old.character_id = char_id
        session.add(old)
        session.commit()
        old_face_id = old.id

    # New detection from the new pack at the same position with a new embedding.
    new_face = Face(
        picture_id=pic_id,
        frame_index=0,
        face_index=0,
        bbox=[10, 10, 30, 30],
        detail_bbox=[12.5, 12.5, 27.5, 27.5],
        features=np.ones(512, dtype="float32").tobytes(),
        model_pack="auraface",
    )

    with Session(engine) as session:
        FaceModelRefreshTask._refresh_picture_faces(
            session, pic_id, [new_face], "auraface"
        )

    with Session(engine) as session:
        faces = session.exec(select(Face).where(Face.picture_id == pic_id)).all()

    assert len(faces) == 1
    refreshed = faces[0]
    # Same row (identity preserved), embedding + pack updated, character kept.
    assert refreshed.id == old_face_id
    assert refreshed.model_pack == "auraface"
    assert refreshed.character_id == char_id
    assert refreshed.features == np.ones(512, dtype="float32").tobytes()
    assert refreshed.detail_bbox == [12.5, 12.5, 27.5, 27.5]


def test_refresh_handles_new_detection_and_removal(tmp_path):
    engine = _make_sqlite(tmp_path)
    with Session(engine) as session:
        pic = Picture(file_path="p.jpg")
        session.add(pic)
        session.commit()
        session.refresh(pic)
        pic_id = pic.id

        # Two old faces; the second will disappear in the new run.
        keep = Face(
            picture_id=pic_id, frame_index=0, face_index=0, bbox=[10, 10, 30, 30]
        )
        keep.model_pack = "buffalo_l"
        keep.features = np.zeros(512, dtype="float32").tobytes()
        gone = Face(
            picture_id=pic_id, frame_index=0, face_index=1, bbox=[100, 100, 130, 130]
        )
        gone.model_pack = "buffalo_l"
        gone.features = np.zeros(512, dtype="float32").tobytes()
        session.add(keep)
        session.add(gone)
        session.commit()

    # New run: face 0 matches "keep"; a brand-new face appears at a new spot.
    new_faces = [
        Face(
            picture_id=pic_id,
            frame_index=0,
            face_index=0,
            bbox=[10, 10, 30, 30],
            features=np.ones(512, dtype="float32").tobytes(),
            model_pack="auraface",
        ),
        Face(
            picture_id=pic_id,
            frame_index=0,
            face_index=1,
            bbox=[200, 200, 230, 230],
            features=np.full(512, 2, dtype="float32").tobytes(),
            model_pack="auraface",
        ),
    ]

    with Session(engine) as session:
        FaceModelRefreshTask._refresh_picture_faces(
            session, pic_id, new_faces, "auraface"
        )

    with Session(engine) as session:
        faces = session.exec(select(Face).where(Face.picture_id == pic_id)).all()

    # The vanished face (at 100,100) is gone; two faces remain, both auraface.
    boxes = sorted(f.bbox[0] for f in faces if f.bbox)
    assert boxes == [10, 200]
    assert all(f.model_pack == "auraface" for f in faces)


# --------------------------------------------------------------------------- #
# §5b - manually-drawn faces (no embedding) survive the refresh sweep
# --------------------------------------------------------------------------- #


def _add_manual_face(session, pic_id, bbox, face_index, character_id=None):
    """Mirror create_picture_face(): a human-drawn bbox, no embedding, no pack."""
    face = Face(picture_id=pic_id, frame_index=0, face_index=face_index, bbox=bbox)
    face.character_id = character_id
    # create_picture_face leaves features + model_pack unset; assert that premise.
    assert face.features is None
    assert face.model_pack is None
    session.add(face)
    return face


def test_finder_ignores_manual_face_without_embedding(tmp_path):
    """A picture whose only face is a manual box (no embedding) is never stale.

    Regression: the manual row has model_pack NULL, which the finder previously
    read as "stale pack" and scheduled a destructive re-detect that wiped the box.
    """
    engine = _make_sqlite(tmp_path)
    with Session(engine) as session:
        pic = Picture(file_path="manual.jpg")
        session.add(pic)
        session.commit()
        session.refresh(pic)
        pic_id = pic.id
        _add_manual_face(session, pic_id, [10, 10, 40, 40], face_index=0)
        session.commit()

    finder = MissingFaceModelRefreshFinder(database=None, engine_getter=lambda: None)
    with Session(engine) as session:
        selected = finder._fetch_stale_pack_pictures(session, "buffalo_l")

    assert pic_id not in {p.id for p in selected}


def test_refresh_preserves_manual_face_alongside_stale_detection(tmp_path):
    """A legitimately-scheduled refresh (stale *detected* face) must not delete or
    move a manual annotation sharing the picture, and must preserve its bbox and
    character_id.
    """
    engine = _make_sqlite(tmp_path)
    with Session(engine) as session:
        char = Character(name="Alice")
        session.add(char)
        session.commit()
        session.refresh(char)

        pic = Picture(file_path="p.jpg")
        session.add(pic)
        session.commit()
        session.refresh(pic)
        pic_id, char_id = pic.id, char.id

        # A stale detected face (buffalo_l embedding) + a manual box the user drew
        # elsewhere, tagged with a character.
        detected = Face(
            picture_id=pic_id,
            frame_index=0,
            face_index=0,
            bbox=[10, 10, 30, 30],
            features=np.zeros(512, dtype="float32").tobytes(),
        )
        detected.model_pack = "buffalo_l"
        session.add(detected)
        _add_manual_face(
            session, pic_id, [200, 200, 240, 240], face_index=1, character_id=char_id
        )
        session.commit()

    # New pack re-detects only the real face (at the same spot, new embedding).
    new_faces = [
        Face(
            picture_id=pic_id,
            frame_index=0,
            face_index=0,
            bbox=[10, 10, 30, 30],
            features=np.ones(512, dtype="float32").tobytes(),
            model_pack="auraface",
        )
    ]

    with Session(engine) as session:
        FaceModelRefreshTask._refresh_picture_faces(
            session, pic_id, new_faces, "auraface"
        )

    with Session(engine) as session:
        faces = session.exec(select(Face).where(Face.picture_id == pic_id)).all()

    manual = [f for f in faces if f.features is None]
    detected_after = [f for f in faces if f.features is not None]
    # The manual box survived untouched: same bbox, same character, still no pack.
    assert len(manual) == 1
    assert manual[0].bbox == [200, 200, 240, 240]
    assert manual[0].character_id == char_id
    assert manual[0].model_pack is None
    # The detected face was refreshed to the new pack in place.
    assert len(detected_after) == 1
    assert detected_after[0].model_pack == "auraface"


def test_refresh_new_detection_does_not_collide_with_manual_slot(tmp_path):
    """A brand-new detection must not be written into a slot a manual face holds.

    The manual box sits at face_index 1; the new run finds two faces (indices 0
    and 1 by sorted bbox). Without the reserved-slot renumbering the second
    insert would collide with the manual row on the unique constraint and the
    whole refresh would roll back, leaving the picture stuck stale.
    """
    engine = _make_sqlite(tmp_path)
    with Session(engine) as session:
        pic = Picture(file_path="p.jpg")
        session.add(pic)
        session.commit()
        session.refresh(pic)
        pic_id = pic.id

        detected = Face(
            picture_id=pic_id,
            frame_index=0,
            face_index=0,
            bbox=[10, 10, 30, 30],
            features=np.zeros(512, dtype="float32").tobytes(),
        )
        detected.model_pack = "buffalo_l"
        session.add(detected)
        # Manual box occupies index 1.
        _add_manual_face(session, pic_id, [300, 300, 340, 340], face_index=1)
        session.commit()

    # New run finds the original face plus a genuinely new one.
    new_faces = [
        Face(
            picture_id=pic_id,
            frame_index=0,
            face_index=0,
            bbox=[10, 10, 30, 30],
            features=np.ones(512, dtype="float32").tobytes(),
            model_pack="auraface",
        ),
        Face(
            picture_id=pic_id,
            frame_index=0,
            face_index=1,
            bbox=[500, 500, 530, 530],
            features=np.full(512, 2, dtype="float32").tobytes(),
            model_pack="auraface",
        ),
    ]

    with Session(engine) as session:
        FaceModelRefreshTask._refresh_picture_faces(
            session, pic_id, new_faces, "auraface"
        )

    with Session(engine) as session:
        faces = session.exec(select(Face).where(Face.picture_id == pic_id)).all()

    # All three faces coexist (2 detected refreshed + 1 manual preserved); the
    # manual box is intact and no unique-constraint collision occurred.
    manual = [f for f in faces if f.features is None]
    detected_after = [f for f in faces if f.features is not None]
    assert len(manual) == 1
    assert manual[0].bbox == [300, 300, 340, 340]
    assert len(detected_after) == 2
    assert {tuple(f.bbox) for f in detected_after} == {
        (10, 10, 30, 30),
        (500, 500, 530, 530),
    }
    # Unique constraint held: no two faces share a (frame, index) slot.
    keys = [(f.frame_index, f.face_index) for f in faces]
    assert len(keys) == len(set(keys))


def test_refresh_no_detection_preserves_manual_face(tmp_path):
    """When the new pack detects nothing, stale detected rows are removed but a
    manual annotation is kept (it was never detector output)."""
    engine = _make_sqlite(tmp_path)
    with Session(engine) as session:
        pic = Picture(file_path="p.jpg")
        session.add(pic)
        session.commit()
        session.refresh(pic)
        pic_id = pic.id

        detected = Face(
            picture_id=pic_id,
            frame_index=0,
            face_index=0,
            bbox=[10, 10, 30, 30],
            features=np.zeros(512, dtype="float32").tobytes(),
        )
        detected.model_pack = "buffalo_l"
        session.add(detected)
        _add_manual_face(session, pic_id, [200, 200, 240, 240], face_index=1)
        session.commit()

    with Session(engine) as session:
        FaceModelRefreshTask._refresh_picture_faces(session, pic_id, [], "auraface")

    with Session(engine) as session:
        faces = session.exec(select(Face).where(Face.picture_id == pic_id)).all()

    # Detected row gone; manual box preserved; no sentinel added (picture still
    # holds a real face).
    assert all(f.face_index != -1 for f in faces)
    assert len(faces) == 1
    assert faces[0].features is None
    assert faces[0].bbox == [200, 200, 240, 240]


def test_a_refresh_that_cannot_read_the_file_keeps_its_faces(tmp_path, monkeypatch):
    """A file on an unplugged drive, or one in a folder that is there but that
    cannot be opened, is not a picture with no faces: recording it as one would
    delete its faces and the person on them. Both are held, so they cannot fill
    the refresh's bounded window either."""
    unplugged = str(tmp_path / "unplugged" / "p.jpg")
    # A directory under a picture's name: its folder is there, but opening it
    # fails on every platform.
    unreadable = tmp_path / "reachable" / "q.jpg"
    unreadable.mkdir(parents=True)
    paths = [unplugged, str(unreadable)]
    # Both folders are outside the image root: a folder missing below it is a
    # deletion, not an unplugged drive.
    with Vault(image_root=str(tmp_path / "library")) as vault:

        def seed(session):
            char = Character(name="Alice")
            session.add(char)
            pics = [Picture(file_path=path) for path in paths]
            session.add_all(pics)
            session.flush()
            for pic in pics:
                session.add(
                    Face(
                        picture_id=pic.id,
                        frame_index=0,
                        face_index=0,
                        bbox=[10, 10, 30, 30],
                        features=np.ones(512, dtype="float32").tobytes(),
                        model_pack="buffalo_l",
                        character_id=char.id,
                    )
                )
            session.commit()
            return [pic.id for pic in pics], char.id

        pic_ids, char_id = vault.db.run_task(seed)
        task = FaceModelRefreshTask(
            vault.db,
            _make_engine("auraface"),
            [
                types.SimpleNamespace(id=pid, file_path=path)
                for pid, path in zip(pic_ids, paths)
            ],
        )
        monkeypatch.setattr(task, "_init_insightface_app", lambda: None)
        task._run_task()

        for pic_id in pic_ids:
            faces = vault.db.run_immediate_read_task(
                lambda s: s.exec(select(Face).where(Face.picture_id == pic_id)).all()
            )
            assert [(f.character_id, f.model_pack) for f in faces] == [
                (char_id, "buffalo_l")
            ]
            assert vault.db.unprocessable_images.is_suppressed(pic_id)


def test_a_refresh_that_runs_out_of_file_handles_does_not_hold_the_picture(
    tmp_path, monkeypatch
):
    """EMFILE is the machine failing, not the file, so the picture is neither
    held nor stripped of its faces."""
    path = tmp_path / "a.jpg"
    path.write_bytes(b"a")

    def _no_handles(*_args, **_kwargs):
        raise OSError(errno.EMFILE, "Too many open files")

    with Vault(image_root=str(tmp_path)) as vault:

        def seed(session):
            char = Character(name="Alice")
            pic = Picture(file_path=str(path))
            session.add(char)
            session.add(pic)
            session.flush()
            session.add(
                Face(
                    picture_id=pic.id,
                    frame_index=0,
                    face_index=0,
                    bbox=[10, 10, 30, 30],
                    features=np.ones(512, dtype="float32").tobytes(),
                    model_pack="buffalo_l",
                    character_id=char.id,
                )
            )
            session.commit()
            return pic.id, char.id

        pic_id, char_id = vault.db.run_task(seed)
        task = FaceModelRefreshTask(
            vault.db,
            _make_engine("auraface"),
            [types.SimpleNamespace(id=pic_id, file_path=str(path))],
        )
        monkeypatch.setattr(task, "_init_insightface_app", lambda: None)
        monkeypatch.setattr(
            "pixlstash.utils.image_processing.image_utils.open",
            _no_handles,
            raising=False,
        )
        task._run_task()

        faces = vault.db.run_immediate_read_task(
            lambda s: s.exec(select(Face).where(Face.picture_id == pic_id)).all()
        )
        assert [(f.character_id, f.model_pack) for f in faces] == [
            (char_id, "buffalo_l")
        ]
        assert not vault.db.unprocessable_images.is_suppressed(pic_id)


# --------------------------------------------------------------------------- #
# §5c - "Detect faces again" (redetect=True) never takes a person off a picture
# --------------------------------------------------------------------------- #


def _unit(index, dim=512):
    """A unit embedding pointing along one axis: orthogonal per index."""
    vec = np.zeros(dim, dtype="float32")
    vec[index] = 1.0
    return vec.tobytes()


def _picture_with_person_face(engine, bbox, features, face_index=0):
    """One picture holding one detected face assigned to a person."""
    with Session(engine) as session:
        char = Character(name="Alice")
        pic = Picture(file_path="p.jpg")
        session.add(char)
        session.add(pic)
        session.commit()
        face = Face(
            picture_id=pic.id,
            frame_index=0,
            face_index=face_index,
            bbox=bbox,
            features=features,
            model_pack="buffalo_l",
            character_id=char.id,
        )
        session.add(face)
        session.commit()
        return pic.id, char.id, face.id


def _detected(pic_id, bbox, features, face_index=0):
    return Face(
        picture_id=pic_id,
        frame_index=0,
        face_index=face_index,
        bbox=bbox,
        features=features,
        model_pack="buffalo_l",
    )


def _faces(engine, pic_id):
    with Session(engine) as session:
        return session.exec(select(Face).where(Face.picture_id == pic_id)).all()


def test_redetect_matches_a_turned_face_by_embedding(tmp_path):
    """After a turn the box moves but the face embeds alike: the row and its
    person carry over to the new box."""
    engine = _make_sqlite(tmp_path)
    pic_id, char_id, face_id = _picture_with_person_face(
        engine, [10, 10, 30, 30], _unit(0)
    )
    turned = _detected(pic_id, [300, 300, 320, 320], _unit(0))

    with Session(engine) as session:
        added = FaceModelRefreshTask._refresh_picture_faces(
            session, pic_id, [turned], "buffalo_l", True
        )

    # Nothing new: this is the run that offers "Try more sensitive".
    assert added == 0

    assert [(f.id, f.character_id, f.bbox) for f in _faces(engine, pic_id)] == [
        (face_id, char_id, [300, 300, 320, 320])
    ]


def test_redetect_keeps_an_unmatched_face_that_names_a_person(tmp_path):
    """A different face found elsewhere is added; the person's face is kept."""
    engine = _make_sqlite(tmp_path)
    pic_id, char_id, face_id = _picture_with_person_face(
        engine, [10, 10, 30, 30], _unit(0)
    )
    other = _detected(pic_id, [300, 300, 320, 320], _unit(1))

    with Session(engine) as session:
        added = FaceModelRefreshTask._refresh_picture_faces(
            session, pic_id, [other], "buffalo_l", True
        )

    assert added == 1

    faces = {f.id: f for f in _faces(engine, pic_id)}
    assert faces[face_id].character_id == char_id
    assert faces[face_id].bbox == [10, 10, 30, 30]
    assert len(faces) == 2
    indices = sorted((f.frame_index, f.face_index) for f in faces.values())
    assert len(set(indices)) == 2


def test_redetect_finding_nothing_keeps_the_persons_face(tmp_path):
    engine = _make_sqlite(tmp_path)
    pic_id, char_id, face_id = _picture_with_person_face(
        engine, [10, 10, 30, 30], _unit(0)
    )

    with Session(engine) as session:
        FaceModelRefreshTask._refresh_picture_faces(
            session, pic_id, [], "buffalo_l", True
        )

    faces = _faces(engine, pic_id)
    assert [(f.id, f.character_id) for f in faces] == [(face_id, char_id)]


def test_a_new_face_above_does_not_take_the_persons_row(tmp_path):
    """Index 0 goes to a face found above the person's; the index match must not
    pair the two, or the person moves onto a stranger."""
    engine = _make_sqlite(tmp_path)
    pic_id, char_id, face_id = _picture_with_person_face(
        engine, [100, 100, 130, 130], _unit(0)
    )
    above = _detected(pic_id, [10, 10, 30, 30], _unit(1), face_index=0)
    same = _detected(pic_id, [100, 100, 130, 130], _unit(0), face_index=1)

    with Session(engine) as session:
        FaceModelRefreshTask._refresh_picture_faces(
            session, pic_id, [above, same], "buffalo_l", True
        )

    by_box = {tuple(f.bbox): f for f in _faces(engine, pic_id)}
    assert by_box[(100, 100, 130, 130)].id == face_id
    assert by_box[(100, 100, 130, 130)].character_id == char_id
    assert by_box[(10, 10, 30, 30)].character_id is None


def test_redetect_lets_two_named_faces_trade_places(tmp_path):
    """Two people side by side, turned: each keeps their person although their
    face_index values swap (the unique key must not trip mid-update)."""
    engine = _make_sqlite(tmp_path)
    pic_id, alice_id, alice_face = _picture_with_person_face(
        engine, [10, 10, 30, 30], _unit(0), face_index=0
    )
    with Session(engine) as session:
        bob = Character(name="Bob")
        session.add(bob)
        session.commit()
        bob_face = Face(
            picture_id=pic_id,
            frame_index=0,
            face_index=1,
            bbox=[10, 100, 30, 120],
            features=_unit(1),
            model_pack="buffalo_l",
            character_id=bob.id,
        )
        session.add(bob_face)
        session.commit()
        bob_id, bob_face_id = bob.id, bob_face.id
    # After the turn Bob is on top (index 0) and Alice below (index 1).
    new = [
        _detected(pic_id, [300, 10, 320, 30], _unit(1), face_index=0),
        _detected(pic_id, [300, 200, 320, 220], _unit(0), face_index=1),
    ]

    with Session(engine) as session:
        FaceModelRefreshTask._refresh_picture_faces(
            session, pic_id, new, "buffalo_l", True
        )

    by_id = {f.id: f for f in _faces(engine, pic_id)}
    assert len(by_id) == 2
    assert (by_id[bob_face_id].character_id, by_id[bob_face_id].face_index) == (
        bob_id,
        0,
    )
    assert (by_id[alice_face].character_id, by_id[alice_face].face_index) == (
        alice_id,
        1,
    )


@pytest.mark.parametrize("found", ["a stranger", "nothing"])
def test_a_pack_refresh_keeps_a_named_face_on_a_later_video_frame(tmp_path, found):
    """A face stored on frame 10 of a phone clip was found on the frame an
    OpenCV frame-number seek landed on; the refresh reads frame 10 by time,
    which can be another moment. The person must not move onto the face found
    there now, nor be taken off the clip because nothing is found there."""
    engine = _make_sqlite(tmp_path)
    with Session(engine) as session:
        char = Character(name="Alice")
        pic = Picture(file_path="clip.mp4")
        session.add(char)
        session.add(pic)
        session.commit()
        face = Face(
            picture_id=pic.id,
            frame_index=10,
            face_index=0,
            bbox=[10, 10, 30, 30],
            features=_unit(0),
            model_pack="buffalo_l",
            character_id=char.id,
        )
        session.add(face)
        session.commit()
        pic_id, char_id, face_id = pic.id, char.id, face.id
    new = []
    if found == "a stranger":
        new = [
            Face(
                picture_id=pic_id,
                frame_index=10,
                face_index=0,
                bbox=[300, 300, 330, 330],
                features=_unit(1),
                model_pack="auraface",
            )
        ]

    with Session(engine) as session:
        FaceModelRefreshTask._refresh_picture_faces(session, pic_id, new, "auraface")

    by_id = {f.id: f for f in _faces(engine, pic_id)}
    kept = by_id.pop(face_id)
    assert (kept.character_id, kept.bbox) == (char_id, [10, 10, 30, 30])
    # The old pack's embedding cannot stay beside the new pack's, and left in
    # place it would keep the picture stale for the sweep.
    assert (kept.features, kept.model_pack) == (None, None)
    assert [(f.character_id, f.bbox) for f in by_id.values() if f.face_index >= 0] == (
        [(None, [300, 300, 330, 330])] if found == "a stranger" else []
    )
    with Session(engine) as session:
        assert (
            MissingFaceModelRefreshFinder._fetch_stale_pack_pictures(
                session, "auraface"
            )
            == []
        )


@pytest.mark.parametrize("redetect", [False, True], ids=["pack refresh", "redetect"])
@pytest.mark.parametrize("moved", [True, False], ids=["read elsewhere", "same frame"])
def test_a_named_face_moves_by_position_only_on_the_same_frame(
    tmp_path, redetect, moved
):
    """On a phone clip, frame 10 read by time can be another moment than the
    frame-number seek the face was found on, and another person can sit where
    the named one sat. There the overlapping face must not take the person;
    the named face stays apart. On the same frame it is the same face."""
    engine = _make_sqlite(tmp_path)
    pack = "buffalo_l" if redetect else "auraface"
    with Session(engine) as session:
        char = Character(name="Alice")
        pic = Picture(file_path="clip.mp4")
        session.add(char)
        session.add(pic)
        session.commit()
        face = Face(
            picture_id=pic.id,
            frame_index=10,
            face_index=0,
            bbox=[10, 10, 30, 30],
            features=_unit(0),
            model_pack="buffalo_l",
            character_id=char.id,
        )
        session.add(face)
        session.commit()
        pic_id, char_id = pic.id, char.id
    stranger = Face(
        picture_id=pic_id,
        frame_index=10,
        face_index=0,
        bbox=[12, 12, 32, 32],
        features=_unit(1),
        model_pack=pack,
        frame_sampler=FRAME_SAMPLER_BY_TIME,
    )

    with Session(engine) as session:
        FaceModelRefreshTask._refresh_picture_faces(
            session, pic_id, [stranger], pack, redetect, {10} if moved else set()
        )

    faces = {
        tuple(f.bbox): (f.character_id, f.frame_sampler) for f in _faces(engine, pic_id)
    }
    if moved:
        # The kept face is still the one found on the old read.
        assert faces == {
            (10, 10, 30, 30): (char_id, None),
            (12, 12, 32, 32): (None, FRAME_SAMPLER_BY_TIME),
        }
    else:
        assert faces == {(12, 12, 32, 32): (char_id, FRAME_SAMPLER_BY_TIME)}


def test_a_named_face_read_by_time_is_refreshed_in_place_on_a_phone_clip(tmp_path):
    """A face stored since frames were read by time was found on the frame
    read now, so a pack refresh re-embeds it in place even where the old
    frame-number read gives another frame: it keeps its person and gets the
    new embedding, with no second, unnamed row beside it."""
    engine = _make_sqlite(tmp_path)
    with Session(engine) as session:
        char = Character(name="Alice")
        pic = Picture(file_path="clip.mp4")
        session.add(char)
        session.add(pic)
        session.commit()
        face = Face(
            picture_id=pic.id,
            frame_index=10,
            face_index=0,
            bbox=[10, 10, 30, 30],
            features=_unit(0),
            model_pack="buffalo_l",
            character_id=char.id,
            frame_sampler=FRAME_SAMPLER_BY_TIME,
        )
        session.add(face)
        session.commit()
        pic_id, char_id, face_id = pic.id, char.id, face.id
    found = Face(
        picture_id=pic_id,
        frame_index=10,
        face_index=0,
        bbox=[10, 10, 30, 30],
        features=_unit(1),
        model_pack="auraface",
        frame_sampler=FRAME_SAMPLER_BY_TIME,
    )

    with Session(engine) as session:
        FaceModelRefreshTask._refresh_picture_faces(
            session, pic_id, [found], "auraface", False, {10}
        )

    assert [
        (f.id, f.character_id, f.features, f.model_pack, f.frame_sampler)
        for f in _faces(engine, pic_id)
    ] == [(face_id, char_id, _unit(1), "auraface", FRAME_SAMPLER_BY_TIME)]


@pytest.mark.parametrize("frame_index", [0, 10], ids=["still", "clip read by time"])
def test_a_face_read_by_time_is_matched_as_a_still_face_is(tmp_path, frame_index):
    """A pack refresh pairs a still's face with the detection of the same
    index even where the box shifted. A clip's later frame read by time is
    the frame read now, so its named face is paired the same way: it keeps
    its person and gets the new embedding, with no unnamed row beside it."""
    engine = _make_sqlite(tmp_path)
    with Session(engine) as session:
        char = Character(name="Alice")
        pic = Picture(file_path="clip.mp4")
        session.add_all([char, pic])
        session.commit()
        face = Face(
            picture_id=pic.id,
            frame_index=frame_index,
            face_index=0,
            bbox=[10, 10, 30, 30],
            features=_unit(0),
            model_pack="buffalo_l",
            character_id=char.id,
            frame_sampler=FRAME_SAMPLER_BY_TIME if frame_index else None,
        )
        session.add(face)
        session.commit()
        pic_id, char_id, face_id = pic.id, char.id, face.id
    found = Face(
        picture_id=pic_id,
        frame_index=frame_index,
        face_index=0,
        bbox=[25, 25, 45, 45],
        features=_unit(1),
        model_pack="auraface",
        frame_sampler=FRAME_SAMPLER_BY_TIME if frame_index else None,
    )

    with Session(engine) as session:
        FaceModelRefreshTask._refresh_picture_faces(
            session, pic_id, [found], "auraface", False, set()
        )

    assert [
        (f.id, f.character_id, f.bbox, f.features, f.model_pack)
        for f in _faces(engine, pic_id)
    ] == [(face_id, char_id, [25, 25, 45, 45], _unit(1), "auraface")]


def test_only_clips_with_a_named_face_read_by_frame_number_get_the_old_read(
    tmp_path,
):
    """The old frame-number read runs only for a clip with a named, embedded
    face on a later frame that was stored before frames were read by time."""
    engine = _make_sqlite(tmp_path)
    with Session(engine) as session:
        char = Character(name="Alice")
        pics = {
            name: Picture(file_path=f"{name}.mp4")
            for name in ("legacy", "by_time", "unnamed", "first", "manual")
        }
        session.add_all([char, *pics.values()])
        session.commit()
        rows = {
            "legacy": (10, char.id, _unit(0), None),
            "by_time": (10, char.id, _unit(0), FRAME_SAMPLER_BY_TIME),
            "unnamed": (10, None, _unit(0), None),
            "first": (0, char.id, _unit(0), None),
            "manual": (10, char.id, None, None),
        }
        for name, (frame, person, features, sampler) in rows.items():
            session.add(
                Face(
                    picture_id=pics[name].id,
                    frame_index=frame,
                    face_index=0,
                    bbox=[10, 10, 30, 30],
                    features=features,
                    model_pack="buffalo_l",
                    character_id=person,
                    frame_sampler=sampler,
                )
            )
        session.commit()
        ids = {name: pic.id for name, pic in pics.items()}

        assert FaceModelRefreshTask._pictures_with_legacy_named_faces(
            session, list(ids.values())
        ) == {ids["legacy"]}


def test_a_redetect_still_finds_the_named_person_on_a_frame_read_elsewhere(
    tmp_path,
):
    """Where the frame changed, the same person embeds alike, so a redetect
    moves the named face onto them wherever they are now."""
    engine = _make_sqlite(tmp_path)
    pic_id, char_id, face_id = _picture_with_person_face(
        engine, [10, 10, 30, 30], _unit(0)
    )
    with Session(engine) as session:
        face = session.get(Face, face_id)
        face.frame_index = 10
        session.add(face)
        session.commit()
    found = _detected(pic_id, [300, 300, 320, 320], _unit(0))
    found.frame_index = 10

    with Session(engine) as session:
        FaceModelRefreshTask._refresh_picture_faces(
            session, pic_id, [found], "buffalo_l", True, {10}
        )

    assert [(f.id, f.character_id, f.bbox) for f in _faces(engine, pic_id)] == [
        (face_id, char_id, [300, 300, 320, 320])
    ]


@pytest.mark.parametrize("redetect", [False, True])
def test_only_a_redetect_announces_its_faces(redetect):
    """The owner's redetect tells the grid its face boxes changed; the
    background pack sweep stays as quiet as it always was."""
    events = []
    vault = types.SimpleNamespace(
        notify=lambda *args: events.append(args),
        likeness_rankings=LikenessRankingCache(),
    )
    task = types.SimpleNamespace(
        type="FaceModelRefreshTask",
        status=TaskStatus.COMPLETED,
        result={"changed_count": 1, "picture_ids": [7], "new_faces": 0},
        params={"redetect": redetect, "origin_client_id": "tab-1"},
    )

    Vault._on_task_completed(vault, task, None)

    if redetect:
        assert events == [
            (
                EventType.CHANGED_PICTURES,
                {
                    "picture_ids": [7],
                    "change_kind": "updated",
                    "fields": ["faces"],
                    "origin_client_id": "tab-1",
                    "new_faces": 0,
                },
            ),
            (EventType.CHANGED_FACES,),
        ]
    else:
        assert events == []


def test_bbox_iou_basics():
    assert _bbox_iou([0, 0, 10, 10], [0, 0, 10, 10]) == 1.0
    assert _bbox_iou([0, 0, 10, 10], [20, 20, 30, 30]) == 0.0
    assert _bbox_iou(None, [0, 0, 1, 1]) == 0.0


# --------------------------------------------------------------------------- #
# §7 - claim-vs-commit timing and commit-failure handling (B2)
# --------------------------------------------------------------------------- #
#
# The synchronous _FakeDB above masks the async behaviour that caused B2: it
# commits inside submit_task before the call even returns. _AsyncFakeDB runs the
# write on a real background thread (with a deliberate delay) and returns a real
# Future, so a fire-and-forget _run_task would return BEFORE the commit landed -
# exactly the bug. _run_task must block on the write futures.


class _AsyncFakeDB:
    """DB shim that runs each submitted write on a background thread.

    submit_task returns a real ``concurrent.futures.Future``; the write does not
    commit until ``commit_delay_s`` has elapsed on the worker thread. This makes
    "claim released / run() returned before the write committed" observable.
    """

    def __init__(self, engine, image_root, commit_delay_s=0.2):
        self._engine = engine
        self.image_root = image_root
        self._commit_delay_s = commit_delay_s
        self._executor = ThreadPoolExecutor(max_workers=2)
        self.unprocessable_images = UnprocessableImageRegistry()

    def submit_task(self, fn, *args, priority=None, **kwargs):
        def _work():
            time.sleep(self._commit_delay_s)
            with Session(self._engine) as session:
                return fn(session, *args, **kwargs)

        return self._executor.submit(_work)

    def run_immediate_read_task(self, fn, *args, **kwargs):
        with Session(self._engine) as session:
            return fn(session, *args, **kwargs)

    def shutdown(self):
        self._executor.shutdown(wait=True)


def _seed_stale_picture(engine, file_path="p.jpg"):
    with Session(engine) as session:
        pic = Picture(file_path=file_path)
        session.add(pic)
        session.commit()
        session.refresh(pic)
        pic_id = pic.id
        face = Face(
            picture_id=pic_id, frame_index=0, face_index=0, bbox=[10, 10, 30, 30]
        )
        face.model_pack = "buffalo_l"
        face.features = np.zeros(512, dtype="float32").tobytes()
        session.add(face)
        session.commit()
    return pic_id


def _patch_detection(monkeypatch, task):
    """Stub init + load + detect so the refresh runs without models or files."""
    monkeypatch.setattr(task, "_init_insightface_app", lambda: None)
    task._insightface_app = mock.MagicMock(name="FaceAnalysisStub")
    fake_img = np.zeros((64, 64, 3), dtype="uint8")
    monkeypatch.setattr(
        "pixlstash.tasks.face_model_refresh_task.ImageUtils.resolve_picture_path",
        lambda image_root, file_path: os.path.join(image_root, file_path),
    )
    monkeypatch.setattr(
        "pixlstash.tasks.face_model_refresh_task.ImageUtils.load_image_bgr_reduced",
        lambda path, max_side: (fake_img, 1.0),
    )
    monkeypatch.setattr(
        FaceExtractionTask,
        "detect_faces_in_images",
        staticmethod(
            lambda app, images, det_thresh=None: [
                [_FakeDetection([10, 10, 30, 30], np.ones(512))] for _ in images
            ]
        ),
    )


def test_run_task_blocks_until_writes_commit(tmp_path, monkeypatch):
    """C1: run() must not return before the model_pack writes have committed.

    With the old fire-and-forget code, _run_task returned while the write was
    still queued, so the still-stale row would be re-selected. The fix blocks on
    the submit futures, so by the time run() returns the new pack is persisted.
    """
    engine = _make_sqlite(tmp_path)
    img_root = tmp_path / "imgs"
    img_root.mkdir()
    pic_id = _seed_stale_picture(engine)

    db = _AsyncFakeDB(engine, str(img_root), commit_delay_s=0.3)
    inf_engine = _make_engine("auraface")

    with Session(engine) as session:
        pics = list(session.exec(select(Picture)).all())

    task = FaceModelRefreshTask(database=db, engine=inf_engine, pictures=pics)
    _patch_detection(monkeypatch, task)

    try:
        result = task.run()

        # The instant run() returns, the write MUST already be committed: the
        # finder's claim is released here, so a still-stale row would be
        # re-selected for redundant GPU detection.
        with Session(engine) as session:
            packs = session.exec(select(Face.model_pack)).all()
        assert set(packs) == {"auraface"}, (
            "run() returned before the model_pack write committed (claim-vs-commit "
            f"race): {packs}"
        )
        assert result["changed_count"] == 1
        assert result["picture_ids"] == [pic_id]
    finally:
        db.shutdown()


def test_a_stop_between_detection_chunks_keeps_the_faces_it_did_not_reach(
    tmp_path, monkeypatch
):
    """A refresh asked to stop between chunks (the GPU taken for another job, a
    restore) writes the pictures it detected and leaves the others as they
    were, still stale for the finder: a picture it never ran detection on is
    not a picture with no faces."""
    engine = _make_sqlite(tmp_path)
    img_root = tmp_path / "imgs"
    img_root.mkdir()
    pic_ids = [_seed_stale_picture(engine, f"p{i}.jpg") for i in range(3)]
    db = _AsyncFakeDB(engine, str(img_root), commit_delay_s=0.0)
    with Session(engine) as session:
        pics = list(session.exec(select(Picture).order_by(Picture.id)).all())
    task = FaceModelRefreshTask(
        database=db, engine=_make_engine("auraface"), pictures=pics
    )
    _patch_detection(monkeypatch, task)
    monkeypatch.setattr(task, "_DETECT_BATCH_IMAGES", 1)
    detect = FaceExtractionTask.detect_faces_in_images

    def _detect_then_stop(app, images, det_thresh=None):
        task.on_cancel()
        return detect(app, images, det_thresh=det_thresh)

    monkeypatch.setattr(
        FaceExtractionTask, "detect_faces_in_images", staticmethod(_detect_then_stop)
    )

    try:
        result = task.run()
    finally:
        db.shutdown()

    detected = _faces(engine, pic_ids[0])
    assert [(f.face_index, f.model_pack) for f in detected] == [(0, "auraface")]
    for pic_id in pic_ids[1:]:
        kept = _faces(engine, pic_id)
        assert [(f.face_index, f.model_pack) for f in kept] == [(0, "buffalo_l")]
    assert result["picture_ids"] == [pic_ids[0]]


def test_a_stop_while_frames_load_keeps_the_faces_of_loaded_pictures(
    tmp_path, monkeypatch
):
    """A stop that lands while frames are loading ends the refresh before any
    detection, so no picture's faces change."""
    engine = _make_sqlite(tmp_path)
    img_root = tmp_path / "imgs"
    img_root.mkdir()
    pic_id = _seed_stale_picture(engine)
    db = _AsyncFakeDB(engine, str(img_root), commit_delay_s=0.0)
    with Session(engine) as session:
        pics = list(session.exec(select(Picture)).all())
    task = FaceModelRefreshTask(
        database=db, engine=_make_engine("auraface"), pictures=pics
    )
    _patch_detection(monkeypatch, task)
    fake_img = np.zeros((64, 64, 3), dtype="uint8")

    def _load_then_stop(path, max_side):
        task.on_cancel()
        return fake_img, 1.0

    monkeypatch.setattr(
        "pixlstash.tasks.face_model_refresh_task.ImageUtils.load_image_bgr_reduced",
        _load_then_stop,
    )

    try:
        result = task.run()
    finally:
        db.shutdown()

    kept = _faces(engine, pic_id)
    assert [(f.face_index, f.model_pack) for f in kept] == [(0, "buffalo_l")]
    assert result["picture_ids"] == []


def test_commit_failure_surfaces_and_excludes_picture(tmp_path, monkeypatch):
    """C2: a persistent commit failure is logged and NOT counted as changed.

    The previous code swallowed the generic exception and ran dead no-op code,
    so the failure was invisible and the row stayed stale forever with no signal.
    Now _commit re-raises, the failure surfaces on the future, and _run_task
    excludes the picture from changed_ids (the row stays stale, so the finder
    re-selects it - a genuine retry, not silent masking).
    """
    engine = _make_sqlite(tmp_path)
    img_root = tmp_path / "imgs"
    img_root.mkdir()
    pic_id = _seed_stale_picture(engine)

    db = _AsyncFakeDB(engine, str(img_root), commit_delay_s=0.0)
    inf_engine = _make_engine("auraface")

    with Session(engine) as session:
        pics = list(session.exec(select(Picture)).all())

    task = FaceModelRefreshTask(database=db, engine=inf_engine, pictures=pics)
    _patch_detection(monkeypatch, task)

    # Force a persistent (non-Integrity) commit failure.
    def _boom(session, picture_id):
        raise RuntimeError("simulated persistent DB write failure")

    monkeypatch.setattr(FaceModelRefreshTask, "_commit", staticmethod(_boom))

    try:
        result = task.run()
        # The failing picture is not counted as changed.
        assert result["changed_count"] == 0, result
        assert result["picture_ids"] == [], result
        # The row stays stale (old pack), so the finder will re-select it.
        with Session(engine) as session:
            packs = session.exec(select(Face.model_pack)).all()
        assert "buffalo_l" in packs, packs
        _ = pic_id
    finally:
        db.shutdown()


def test_commit_reraises_on_unexpected_error(tmp_path):
    """C2 (unit): _commit re-raises a non-Integrity failure instead of swallowing it."""
    engine = _make_sqlite(tmp_path)
    pic_id = _seed_stale_picture(engine)

    class _ExplodingSession:
        def commit(self):
            raise RuntimeError("boom")

        def rollback(self):
            pass

    with pytest.raises(RuntimeError, match="boom"):
        FaceModelRefreshTask._commit(_ExplodingSession(), pic_id)


@pytest.mark.parametrize(
    "finder_cls, finder_module",
    [
        (MissingFaceExtractionFinder, extraction_finder_module),
        (MissingFaceModelRefreshFinder, refresh_finder_module),
    ],
)
def test_a_face_model_that_cannot_load_pauses_its_finder(
    tmp_path, monkeypatch, finder_cls, finder_module
):
    """A face model that cannot load pauses the finder instead of handing the
    same batch out again on every planner sweep; the pause ends on its timer,
    and a stop or a full GPU is no pause."""
    engine = _make_sqlite(tmp_path)
    with Session(engine) as session:
        pic = Picture(file_path="missing-on-disk.jpg")
        session.add(pic)
        session.commit()
        session.refresh(pic)
        if finder_cls is MissingFaceModelRefreshFinder:
            face = Face(
                picture_id=pic.id, frame_index=0, face_index=0, bbox=[0, 0, 4, 4]
            )
            face.model_pack = "buffalo_l"
            face.features = np.zeros(512, dtype="float32").tobytes()
            session.add(face)
            session.commit()
    db = _FakeDB(engine, str(tmp_path))
    db.unprocessable_images = UnprocessableImageRegistry()
    finder = finder_cls(database=db, engine_getter=lambda: _make_engine("auraface"))

    def _cannot_load(cls, *_args, **_kwargs):
        raise RuntimeError("test-insightface model pack could not be loaded")

    monkeypatch.setattr(
        FaceExtractionTask, "get_or_init_insightface", classmethod(_cannot_load)
    )

    task = finder.find_task()
    assert task is not None
    with pytest.raises(RuntimeError, match="could not be loaded"):
        task.run()
    assert task.status == TaskStatus.FAILED
    finder.on_task_complete(task, RuntimeError(task.error))
    assert finder.find_task() is None, "the same batch is handed out again"

    # The finder module's clock only, not the process's.
    later = time.monotonic() + finder_module.RETRY_AFTER_FAILURE_S + 1
    monkeypatch.setattr(
        finder_module, "time", types.SimpleNamespace(monotonic=lambda: later)
    )
    retry = finder.find_task()
    assert retry is not None, "tried again once the pause ends"

    # A stop to make room on the GPU, or a GPU that was full for a moment,
    # says nothing about the model.
    finder.on_task_complete(retry, TaskCancelledError("stopped"))
    again = finder.find_task()
    assert again is not None, "a stopped task is no pause"
    finder.on_task_complete(again, RuntimeError("CUDA out of memory"))
    assert finder.find_task() is not None, (
        "a GPU that was full for a moment is no pause"
    )
