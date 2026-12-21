"""The CLIP chain in Rust gives the vectors the image-embedding task stores.

``ClipImageModel.embed_files`` reads, decodes, preprocesses and runs the
CLIP visual model with ONNX Runtime, all in Rust. Here it is checked against
open_clip's own reference vectors and against the Python task path
(``Image.open(path).convert("RGB")`` and ``ClipService``) on the same files.
Vectors from ONNX Runtime are compared within 1e-5, as the backend's own
CLIP tests compare them.

The model is the pinned Immich export the backend downloads; the ONNX
Runtime library is the ``onnxruntime`` package's own copy.
"""

import json
import os
from pathlib import Path

import libpixlstash
import numpy as np
import onnx
import pytest
from onnx import TensorProto, helper
from PIL import Image

from pixlstash.tagger_plugins.clip_service import (
    CLIP_ONNX_REPO,
    CLIP_ONNX_REVISION,
    CLIP_TEXTUAL_FILE,
    CLIP_VISUAL_FILE,
    ClipService,
)
from pixlstash.utils.image_processing.orientation import exif_transposed
from pixlstash.utils.model_utils import hub_files_local_first
from tests.test_clip_text_embedding_similarity import clip_reference_images

from chain_support import onnxruntime_library, sample_files

REFERENCE = (
    Path(__file__).resolve().parents[2]
    / "tests"
    / "regression"
    / "clip_reference_vectors.json"
)
TOLERANCE = 1e-5


@pytest.fixture(scope="module")
def model() -> libpixlstash.ClipImageModel:
    libpixlstash.load_onnxruntime(onnxruntime_library())
    (visual,) = hub_files_local_first(
        CLIP_ONNX_REPO, [CLIP_VISUAL_FILE], CLIP_ONNX_REVISION
    )
    return libpixlstash.ClipImageModel(visual)


@pytest.fixture(scope="module")
def python_clip() -> ClipService:
    service = ClipService("cpu")
    service.ensure_ready()
    return service


def test_reference_pictures_give_open_clips_vectors(model, tmp_path):
    """The reference pictures the task would read as RGB already: saved
    losslessly, embedded from their files."""
    reference = json.loads(REFERENCE.read_text())["images"]
    pictures = clip_reference_images()
    names = ["landscape", "small_grey", "thin_strip", "square_224"]
    paths = []
    for name in names:
        path = tmp_path / f"{name}.png"
        pictures[name].save(path)
        paths.append(path)
    vectors, errors = model.embed_files(paths)
    assert errors == {}
    for name, vector in zip(names, vectors):
        np.testing.assert_allclose(
            vector, reference[name], atol=TOLERANCE, rtol=0, err_msg=name
        )


@pytest.mark.parametrize("upright", [False, True])
def test_files_give_the_python_task_paths_vectors(
    model, python_clip, tmp_path, upright
):
    paths = sample_files(tmp_path)

    def python_picture(path):
        with Image.open(path) as picture:
            if upright:
                return exif_transposed(picture).convert("RGB")
            return picture.convert("RGB")

    expected = python_clip.encode_image_batch([python_picture(p) for p in paths])
    vectors, errors = model.embed_files(paths, upright=upright)
    assert errors == {}
    for path, got, want in zip(paths, vectors, expected):
        np.testing.assert_allclose(got, want, atol=TOLERANCE, rtol=0, err_msg=path.name)
        assert abs(np.linalg.norm(got) - 1) < 1e-5


def test_one_bad_file_does_not_stop_the_others(model, tmp_path):
    good = sample_files(tmp_path)[0]
    damaged = tmp_path / "damaged.jpg"
    damaged.write_bytes(good.read_bytes()[:500])
    text = tmp_path / "notes.txt"
    text.write_text("not a picture")
    paths = [good, tmp_path / "missing.jpg", damaged, text, good]
    vectors, errors = model.embed_files(paths, workers=2)
    assert sorted(errors) == [1, 2, 3]
    assert isinstance(errors[1], FileNotFoundError)
    assert isinstance(errors[2], ValueError)
    assert isinstance(errors[3], ValueError)
    assert np.isnan(vectors[[1, 2, 3]]).all()
    assert np.isfinite(vectors[[0, 4]]).all()
    np.testing.assert_array_equal(vectors[0], vectors[4])


def test_the_number_of_workers_does_not_change_the_vectors(model, tmp_path):
    paths = sample_files(tmp_path)
    one, _ = model.embed_files(paths, workers=1)
    many, _ = model.embed_files(paths, workers=8)
    np.testing.assert_array_equal(one, many)


def test_an_empty_list_gives_an_empty_array(model):
    vectors, errors = model.embed_files([])
    assert vectors.shape == (0, 512) and errors == {}


def test_a_model_with_another_input_is_refused(model):
    (textual,) = hub_files_local_first(
        CLIP_ONNX_REPO, [CLIP_TEXTUAL_FILE], CLIP_ONNX_REVISION
    )
    with pytest.raises(RuntimeError, match="not a float32 tensor|not a 1 x 3"):
        libpixlstash.ClipImageModel(textual)


def _flatten_model(path: Path, input_shape: list[int]) -> Path:
    """A float32 model that only flattens its input, so its output is never
    a 512-value vector."""
    graph = helper.make_graph(
        [helper.make_node("Flatten", ["image"], ["embedding"], axis=1)],
        "flatten",
        [helper.make_tensor_value_info("image", TensorProto.FLOAT, input_shape)],
        [helper.make_tensor_value_info("embedding", TensorProto.FLOAT, None)],
    )
    model = helper.make_model(graph, opset_imports=[helper.make_opsetid("", 17)])
    model.ir_version = 8
    onnx.save(model, path)
    return path


def test_a_float_model_of_another_picture_size_is_refused(model, tmp_path):
    path = _flatten_model(tmp_path / "large.onnx", [1, 3, 256, 256])
    with pytest.raises(RuntimeError, match="not a 1 x 3 x 224 x 224"):
        libpixlstash.ClipImageModel(path)


def test_a_model_that_gives_no_512_value_vector_fails_each_file(model, tmp_path):
    """A model with the right input but another output opens, and each
    picture then fails on its own, rather than a wrong vector being stored."""
    flat = libpixlstash.ClipImageModel(
        _flatten_model(tmp_path / "flat.onnx", ["batch", 3, 224, 224])
    )
    picture = tmp_path / "one.png"
    Image.new("RGB", (10, 10), (200, 30, 30)).save(picture)
    vectors, errors = flat.embed_files([picture])
    assert np.isnan(vectors).all()
    assert isinstance(errors[0], RuntimeError) and "512" in str(errors[0])


def test_a_model_that_gives_nan_fails_the_picture_with_an_error(model, tmp_path):
    """A NaN row always comes with an error: a model whose output is not
    finite fails each picture rather than storing NaN silently."""
    zero = helper.make_node("Sub", ["image", "image"], ["zero"])
    nan = helper.make_node("Div", ["zero", "zero"], ["nan"])
    flat = helper.make_node("Flatten", ["nan"], ["flat"], axis=1)
    first = helper.make_node("Slice", ["flat", "start", "end", "axis"], ["embedding"])
    graph = helper.make_graph(
        [zero, nan, flat, first],
        "nan",
        [helper.make_tensor_value_info("image", TensorProto.FLOAT, [1, 3, 224, 224])],
        [helper.make_tensor_value_info("embedding", TensorProto.FLOAT, None)],
        [
            helper.make_tensor("start", TensorProto.INT64, [1], [0]),
            helper.make_tensor("end", TensorProto.INT64, [1], [512]),
            helper.make_tensor("axis", TensorProto.INT64, [1], [1]),
        ],
    )
    onnx_model = helper.make_model(graph, opset_imports=[helper.make_opsetid("", 17)])
    onnx_model.ir_version = 8
    onnx.save(onnx_model, tmp_path / "nan.onnx")
    picture = tmp_path / "one.png"
    Image.new("RGB", (10, 10), (200, 30, 30)).save(picture)
    vectors, errors = libpixlstash.ClipImageModel(tmp_path / "nan.onnx").embed_files(
        [picture]
    )
    assert np.isnan(vectors).all()
    assert isinstance(errors[0], RuntimeError) and "nan" in str(errors[0]).lower()


def test_onnxruntime_is_loaded_from_an_absolute_path_and_only_once(model):
    with pytest.raises(RuntimeError, match="absolute path"):
        libpixlstash.load_onnxruntime("libonnxruntime.so")
    # The same library again is fine; another one is refused.
    libpixlstash.load_onnxruntime(onnxruntime_library())
    with pytest.raises(RuntimeError, match="already loaded"):
        libpixlstash.load_onnxruntime(Path(os.sep) / "elsewhere" / "libonnxruntime.so")


def test_zero_threads_or_workers_are_value_errors(model, tmp_path):
    with pytest.raises(ValueError):
        model.embed_files([tmp_path / "x.jpg"], workers=0)
    (visual,) = hub_files_local_first(
        CLIP_ONNX_REPO, [CLIP_VISUAL_FILE], CLIP_ONNX_REVISION
    )
    with pytest.raises(ValueError):
        libpixlstash.ClipImageModel(visual, threads=0)
