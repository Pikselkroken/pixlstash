"""Cosines between one query vector and many stored vectors."""

from collections.abc import Sequence
from typing import NamedTuple, Optional

import numpy as np


class Vectors(NamedTuple):
    """Stored vectors of one length, and where they belong.

    Attributes:
        rows: Position of each vector among the pictures.
        matrix: The vectors as float32, one per line.
        norms: Their lengths.
    """

    rows: np.ndarray
    matrix: np.ndarray
    norms: np.ndarray

    @classmethod
    def from_blobs(cls, blobs: Sequence[Optional[bytes]], dimensions: int) -> "Vectors":
        """Read the blobs that hold ``dimensions`` floats and leave out the rest."""
        size = dimensions * np.dtype(np.float32).itemsize
        rows = [
            i for i, blob in enumerate(blobs) if blob is not None and len(blob) == size
        ]
        joined = b"".join(blobs[i] for i in rows)
        matrix = np.frombuffer(joined, dtype=np.float32).reshape(-1, dimensions)
        return cls(np.array(rows, dtype=np.intp), matrix, lengths(matrix))


def lengths(matrix: np.ndarray) -> np.ndarray:
    """Return the length of each vector of ``matrix``."""
    with np.errstate(over="ignore", invalid="ignore"):
        return np.sqrt(np.vecdot(matrix, matrix))


def line_cosines(
    matrix: np.ndarray, norms: np.ndarray, query: np.ndarray
) -> np.ndarray:
    """Return the cosine of ``query`` with each vector of ``matrix``, 0 for none.

    The values are those of ``ImageUtils.cosine_similarity`` bit for bit and do
    not depend on which other vectors are in ``matrix``. A matrix product
    would be neither, and then two copies of a picture could change places
    between two searches.
    """
    with np.errstate(over="ignore", invalid="ignore", divide="ignore"):
        values = np.vecdot(matrix, query) / (norms * np.linalg.norm(query))
    return np.where(np.isfinite(values), values, np.float32(0))


def cosines(vectors: Vectors, query: np.ndarray, size: int) -> np.ndarray:
    """Return the cosine of ``query`` with the vector of each of ``size`` pictures.

    A picture without a usable vector gets 0.
    """
    found = np.zeros(size, dtype=np.float32)
    found[vectors.rows] = line_cosines(vectors.matrix, vectors.norms, query)
    return found
