"""Run a float16 ONNX export in float32, without rewriting its weights.

Some models are published as ONNX only in float16, or in a float32 copy
twice the size. ONNX Runtime's CPU provider has float16 kernels for few
operators, so such a graph cannot run there as it is.

:func:`run_in_float32` keeps each float16 weight and adds a ``Cast`` to
float32 after it, and turns every float16 type, ``Cast`` and constant in the
graph into float32. ONNX Runtime folds the casts of constant weights when
the session is built, so the session holds float32 weights while the model
stays the size of its float16 file. That matters past 1 GB of weights:
protobuf cannot hold a model over 2 GB, which the float32 copy would be.

:func:`float32_copy` writes the converted graph to the cache folder once, so
later loads read it by path. Converting in memory on every load costs twice
the model's size in extra memory while the session is built.

:func:`float16_copy` goes the other way, for a GPU that computes in float16.
CoreML runs an ML program in float16 on Apple's GPU however its weights are
stored, so a float32 graph there only doubles the weights it compiles: the
tagger's 338 MB became 169 MB, and ran in 216 ms a picture on an M1 against
238 ms. Its inputs and outputs stay float32, so callers feed and read the
same arrays.
"""

from __future__ import annotations

import os
import tempfile

import onnx
from onnx import AttributeProto, TensorProto, helper, numpy_helper
from platformdirs import user_cache_dir

from pixlstash.pixl_logging import get_logger
from pixlstash.utils.atomic_write import replace_file

logger = get_logger(__name__)

#: Bumped when :func:`run_in_float32` changes what it writes, so copies made
#: by an older version are not read.
CONVERSION_VERSION = 1

#: Appended to a float16 weight's name; its old name becomes the float32 cast.
_FLOAT16_SUFFIX = "__float16"


def run_in_float32(model: onnx.ModelProto) -> onnx.ModelProto:
    """Make *model* compute in float32 throughout. Changes *model* in place.

    Args:
        model: A graph whose weights, types and casts are float16 in places.

    Returns:
        The same model.
    """
    _convert(model.graph)
    return model


def float16_copy(proto: onnx.ModelProto) -> onnx.ModelProto:
    """*proto* with float16 weights, its attention scores kept in float32.

    Args:
        proto: A float32 graph. Nodes without a name are named after their
            first output, which the converter needs to keep a node in float32.

    Returns:
        A new graph with float32 inputs and outputs.
    """
    # Local import: see backend_architecture §3, "ML import discipline". The
    # converter is plain Python inside the onnxruntime wheel and needs nothing
    # past numpy, onnx and packaging, but importing it loads onnxruntime.
    from onnxruntime.transformers.float16 import convert_float_to_float16

    return convert_float_to_float16(
        proto, keep_io_types=True, node_block_list=attention_scores(proto)
    )


def attention_scores(proto: onnx.ModelProto) -> list[str]:
    """The nodes that compute attention scores, to keep in float32.

    One score in the tagger reaches about 120,000 after scaling, past float16's
    65,504: it became infinity and the softmax NaN. The rest of the network
    stays under 7,000. A score is ``MatMul(query, Transpose(key))``; its
    scaling ``Mul`` and the ``Softmax`` after it are kept with it. Nodes
    without a name are named after their output, which the converter needs.

    Args:
        proto: The graph. Unnamed nodes are named in place.

    Returns:
        The names of the score nodes, their scaling and their softmax.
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


def float32_copy(source: str, name: str, *, fresh: bool = False) -> str:
    """The path of *source* converted by :func:`run_in_float32`, made once.

    The copy lives in the platformdirs cache folder: deleting it loses
    nothing but the next load's conversion, about 20 s for a 2 GB model.

    Args:
        source: The float16 ``.onnx`` file.
        name: A file name that changes whenever *source* does, such as one
            that holds the repo and the pinned revision.
        fresh: Convert again even if a copy is there, as when the copy
            failed to load.

    Returns:
        The converted copy's path.

    Raises:
        ValueError: *name* is not a bare file name.
    """
    if not name or os.path.basename(name) != name or name in (".", ".."):
        raise ValueError(f"{name!r} is not a bare file name")
    folder = os.path.join(user_cache_dir("pixlstash"), "onnx-float32")
    target = os.path.join(folder, f"v{CONVERSION_VERSION}-{name}")
    if os.path.exists(target) and not fresh:
        return target
    os.makedirs(folder, exist_ok=True)
    logger.info("Converting %s to float32 into %s", source, target)
    model = run_in_float32(onnx.load(source))
    # Written under a name of its own, synced, and renamed into place, so a
    # cut-off write or a power cut never leaves a short file under the
    # target's name.
    fd, partial = tempfile.mkstemp(prefix=name, suffix=".partial", dir=folder)
    os.close(fd)
    try:
        onnx.save(model, partial)
        del model
        with open(partial, "rb+") as fh:
            os.fsync(fh.fileno())
        replace_file(partial, target)
    except BaseException:
        if os.path.exists(partial):
            os.remove(partial)
        raise
    return target


def _convert(graph: onnx.GraphProto) -> None:
    casts = []
    for initializer in graph.initializer:
        if initializer.data_type == TensorProto.FLOAT16:
            name = initializer.name
            initializer.name = name + _FLOAT16_SUFFIX
            casts.append(
                helper.make_node(
                    "Cast", [initializer.name], [name], to=TensorProto.FLOAT
                )
            )
    for node in graph.node:
        for attribute in node.attribute:
            if (
                node.op_type == "Cast"
                and attribute.name == "to"
                and attribute.i == TensorProto.FLOAT16
            ):
                attribute.i = TensorProto.FLOAT
            elif (
                attribute.type == AttributeProto.TENSOR
                and attribute.t.data_type == TensorProto.FLOAT16
            ):
                attribute.t.CopyFrom(
                    numpy_helper.from_array(
                        numpy_helper.to_array(attribute.t).astype("float32"),
                        attribute.t.name,
                    )
                )
            elif attribute.type == AttributeProto.GRAPH:
                _convert(attribute.g)
            elif attribute.type == AttributeProto.GRAPHS:
                for subgraph in attribute.graphs:
                    _convert(subgraph)
    for value in (*graph.input, *graph.output, *graph.value_info):
        tensor_type = value.type.tensor_type
        if tensor_type.elem_type == TensorProto.FLOAT16:
            tensor_type.elem_type = TensorProto.FLOAT
    if casts:
        nodes = casts + list(graph.node)
        del graph.node[:]
        graph.node.extend(nodes)
