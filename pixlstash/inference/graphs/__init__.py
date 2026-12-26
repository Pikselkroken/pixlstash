"""ONNX graphs PixlStash builds itself from a model's published weights.

Some models PixlStash runs have no ONNX export, or none from their authors.
For those, the network is written here once, as an ONNX graph, and filled in
from the original weight file at load time. Nothing is converted ahead of
time and nothing is downloaded but the authors' own weights.

Each module defines one architecture and checks it against the PyTorch
reference in ``tests/``. :mod:`.builder` holds the shared pieces.
"""
