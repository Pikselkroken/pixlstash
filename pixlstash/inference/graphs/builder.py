"""A small helper for writing ONNX graphs by hand from numpy weights.

:class:`GraphBuilder` names every node and initializer for you and offers
the layers the architectures in this package use, each with the PyTorch
semantics they were trained with. :func:`session` turns the finished graph
into an ONNX Runtime session without writing it to disk.
"""

from __future__ import annotations

import itertools
import math
from typing import Sequence

import numpy as np

import onnx
from onnx import TensorProto, helper, numpy_helper

from pixlstash.utils.accelerator import coreml_session_arguments

#: Every graph is written for this opset; LayerNormalization needs 17.
OPSET = 17

_ELEMENT_TYPES = {
    np.dtype(np.float32): TensorProto.FLOAT,
    np.dtype(np.int64): TensorProto.INT64,
}


class GraphBuilder:
    """Collects nodes and initializers for one ONNX graph.

    Every method returns the name of the value it produced, so layers chain
    the way the PyTorch ``forward`` they copy does. Weights are numpy arrays
    in PyTorch's layout; each method converts them where ONNX wants another.

    The weights go straight into the model being built, so the builder holds
    one copy of them. A list of tensors handed to ``helper.make_graph`` and
    then ``helper.make_model`` would be copied twice more, and the checker
    a third time: for the 86M-parameter tagger, 1 GB on top of its 344 MB.

    Attributes:
        nodes: The graph's nodes, in order.
    """

    def __init__(self) -> None:
        self.nodes: list[onnx.NodeProto] = []
        self._model = onnx.ModelProto()
        self._inputs: list[onnx.ValueInfoProto] = []
        self._outputs: list[onnx.ValueInfoProto] = []
        self._ids = itertools.count()

    # ------------------------------------------------------------------
    # Plumbing
    # ------------------------------------------------------------------

    def input(self, name: str, shape: Sequence, dtype=np.float32) -> str:
        """Declare a graph input. ``None`` or a string in *shape* is dynamic."""
        self._inputs.append(
            helper.make_tensor_value_info(
                name, _ELEMENT_TYPES[np.dtype(dtype)], list(shape)
            )
        )
        return name

    def output(self, value: str, name: str, shape: Sequence, dtype=np.float32) -> None:
        """Make *value* a graph output called *name*, of rank ``len(shape)``."""
        self.nodes.append(helper.make_node("Identity", [value], [name]))
        self._outputs.append(
            helper.make_tensor_value_info(
                name, _ELEMENT_TYPES[np.dtype(dtype)], list(shape)
            )
        )

    def const(self, array, name: str | None = None) -> str:
        """Add *array* as an initializer and return its name."""
        array = np.asarray(array)
        if array.dtype == np.float64:
            array = array.astype(np.float32)
        name = name or f"c{next(self._ids)}"
        self._model.graph.initializer.add().CopyFrom(
            numpy_helper.from_array(array, name)
        )
        return name

    def op(self, op_type: str, *inputs: str, **attributes) -> str:
        """Add one node with a single output and return the output's name."""
        out = f"{op_type.lower()}{next(self._ids)}"
        self.nodes.append(helper.make_node(op_type, list(inputs), [out], **attributes))
        return out

    def model(self, name: str) -> onnx.ModelProto:
        """The finished model, checked by ONNX's own checker.

        The builder hands its model over and starts again empty, so call this
        once, after the last layer.
        """
        model, self._model = self._model, onnx.ModelProto()
        model.ir_version = 8
        model.opset_import.append(helper.make_opsetid("", OPSET))
        model.graph.name = name
        model.graph.node.extend(self.nodes)
        model.graph.input.extend(self._inputs)
        model.graph.output.extend(self._outputs)
        onnx.checker.check_model(_skeleton(model))
        return model

    # ------------------------------------------------------------------
    # Layers
    # ------------------------------------------------------------------

    def conv(
        self,
        x: str,
        weight: np.ndarray,
        bias: np.ndarray | None = None,
        *,
        stride: int = 1,
        padding: int = 0,
        groups: int = 1,
    ) -> str:
        """``nn.Conv2d`` with square kernels, stride and padding."""
        inputs = [x, self.const(weight)]
        if bias is not None:
            inputs.append(self.const(bias))
        return self.op(
            "Conv",
            *inputs,
            kernel_shape=list(weight.shape[2:]),
            strides=[stride, stride],
            pads=[padding] * 4,
            group=groups,
        )

    def conv_bn(
        self,
        x: str,
        weight: np.ndarray,
        bn: dict[str, np.ndarray],
        bias: np.ndarray | None = None,
        *,
        eps: float = 1e-5,
        **conv_args,
    ) -> str:
        """A convolution followed by an eval-mode ``nn.BatchNorm2d``, folded into one."""
        scale = bn["weight"] / np.sqrt(bn["running_var"] + eps)
        folded_weight = weight * scale[:, None, None, None]
        folded_bias = bn["bias"] - bn["running_mean"] * scale
        if bias is not None:
            folded_bias = folded_bias + bias * scale
        return self.conv(x, folded_weight, folded_bias, **conv_args)

    def linear(
        self,
        x: str,
        weight: np.ndarray,
        bias: np.ndarray | None,
        name: str | None = None,
    ) -> str:
        """``nn.Linear`` over the last axis.

        Args:
            x: The input.
            weight: PyTorch's ``(out, in)`` weight.
            bias: The bias, or ``None``.
            name: A name for the ``MatMul`` node, so a later step can find
                the layer, such as quantization.
        """
        out = f"matmul{next(self._ids)}"
        self.nodes.append(
            helper.make_node(
                "MatMul",
                [x, self.const(np.ascontiguousarray(weight.T))],
                [out],
                name=name or "",
            )
        )
        if bias is not None:
            out = self.op("Add", out, self.const(bias))
        return out

    def layer_norm(
        self, x: str, weight: np.ndarray, bias: np.ndarray, eps: float = 1e-5
    ) -> str:
        """``nn.LayerNorm`` over the last axis."""
        return self.op(
            "LayerNormalization",
            x,
            self.const(weight),
            self.const(bias),
            axis=-1,
            epsilon=eps,
        )

    def gelu(self, x: str) -> str:
        """The exact GELU, ``x * (1 + erf(x / sqrt 2)) / 2``, as ``nn.GELU()``."""
        erf = self.op(
            "Erf", self.op("Mul", x, self.const(np.float32(1 / math.sqrt(2))))
        )
        half = self.op("Mul", x, self.const(np.float32(0.5)))
        return self.op("Mul", half, self.op("Add", erf, self.const(np.float32(1.0))))

    def resize_bilinear(self, x: str, size: str, *, align_corners: bool) -> str:
        """``F.interpolate(mode="bilinear")`` to the ``(height, width)`` in *size*.

        Args:
            x: An NCHW value.
            size: An int64 value holding the target height and width.
            align_corners: PyTorch's flag of that name.
        """
        full = self.op(
            "Concat",
            self.op("Slice", self.op("Shape", x), *self._ints(0, 2)),
            size,
            axis=0,
        )
        return self.op(
            "Resize",
            x,
            "",
            "",
            full,
            mode="linear",
            coordinate_transformation_mode=(
                "align_corners" if align_corners else "half_pixel"
            ),
        )

    def resize_nearest(self, x: str, size: str) -> str:
        """``F.interpolate(mode="nearest")`` to the ``(height, width)`` in *size*.

        PyTorch's ``nearest`` takes ``floor(out_index * in / out)``: ONNX's
        ``asymmetric`` coordinates with ``floor`` rounding.
        """
        full = self.op(
            "Concat",
            self.op("Slice", self.op("Shape", x), *self._ints(0, 2)),
            size,
            axis=0,
        )
        return self.op(
            "Resize",
            x,
            "",
            "",
            full,
            mode="nearest",
            coordinate_transformation_mode="asymmetric",
            nearest_mode="floor",
        )

    def spatial_size(self, x: str) -> str:
        """The ``(height, width)`` of an NCHW value, as an int64 value."""
        return self.op("Slice", self.op("Shape", x), *self._ints(2, 4))

    def ints(self, *values: int) -> str:
        """An int64 constant, for shapes and axes."""
        return self.const(np.array(values, dtype=np.int64))

    def _ints(self, start: int, end: int) -> tuple[str, str]:
        return self.ints(start), self.ints(end)


class Weights:
    """A ``state_dict`` that remembers which tensors the graph read.

    :meth:`check_all_used` then refuses a file with tensors the graph never
    read, as ``load_state_dict(strict=True)`` does: a weight file for a
    slightly different network fails loudly instead of running half-loaded.
    """

    #: Buffers a ``state_dict`` carries that inference never reads.
    IGNORED_SUFFIXES = ("num_batches_tracked",)

    def __init__(self, tensors: dict[str, np.ndarray]) -> None:
        self._tensors = tensors
        self._used: set[str] = set()

    def __getitem__(self, name: str) -> np.ndarray:
        try:
            tensor = self._tensors[name]
        except KeyError:
            raise KeyError(f"the weight file has no tensor {name!r}") from None
        self._used.add(name)
        return np.asarray(tensor, dtype=np.float32)

    def __contains__(self, name: str) -> bool:
        return name in self._tensors

    def skip(self, prefix: str) -> None:
        """Count every tensor under *prefix* as read: weights that are trained
        with the network but never run at inference, such as auxiliary heads."""
        self._used.update(n for n in self._tensors if n.startswith(prefix))

    def batch_norm(self, prefix: str) -> dict[str, np.ndarray]:
        """The four tensors of the ``nn.BatchNorm2d`` at *prefix*."""
        return self.group(prefix, "weight", "bias", "running_mean", "running_var")

    def group(self, prefix: str, *names: str) -> dict[str, np.ndarray]:
        """``{name: self[prefix + "." + name]}`` for each of *names*."""
        return {name: self[f"{prefix}.{name}"] for name in names}

    def check_all_used(self) -> None:
        """Raise ``ValueError`` naming the tensors the graph never read."""
        unused = sorted(
            name
            for name in self._tensors
            if name not in self._used and not name.endswith(self.IGNORED_SUFFIXES)
        )
        if unused:
            raise ValueError(
                f"{len(unused)} tensor(s) in the weight file are not part of "
                f"this network, such as {unused[:3]}"
            )


def _skeleton(model: onnx.ModelProto) -> onnx.ModelProto:
    """*model* with each initializer turned into a graph input of its shape.

    The checker serialises the model it checks and parses it again in C++, two
    copies of every weight. The weights are written by ``from_array`` and
    cannot disagree with their own shapes, so it checks the graph without them.
    """
    skeleton = onnx.ModelProto()
    skeleton.ir_version = model.ir_version
    skeleton.opset_import.extend(model.opset_import)
    skeleton.graph.name = model.graph.name
    skeleton.graph.node.extend(model.graph.node)
    skeleton.graph.input.extend(model.graph.input)
    skeleton.graph.output.extend(model.graph.output)
    skeleton.graph.input.extend(
        helper.make_tensor_value_info(tensor.name, tensor.data_type, tensor.dims)
        for tensor in model.graph.initializer
    )
    return skeleton


def session(model: onnx.ModelProto, providers: list, options=None):
    """An ONNX Runtime session over *model*, built from memory.

    Args:
        model: A model from :meth:`GraphBuilder.model`.
        providers: The provider list, from ``onnx_execution_providers``.
        options: Optional ``SessionOptions``.
    """
    # Local import: see backend_architecture §3, "ML import discipline".
    import onnxruntime as ort

    return ort.InferenceSession(
        model.SerializeToString(),
        sess_options=options,
        providers=providers,
        **coreml_session_arguments(providers),
    )
