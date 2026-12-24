"""SBERT sentence-embedding service for PixlStash.

Runs all-MiniLM-L6-v2 on ONNX Runtime to make the semantic text embeddings for
pictures and search queries. It reproduces what sentence-transformers made for
this model, so vectors already stored in a library stay comparable: the BERT
output, averaged over the real tokens, then scaled to unit length.
``tests/regression/sbert_reference_vectors.json`` holds that library's vectors
and the tests check against them.
"""

from __future__ import annotations

import logging
import threading

import numpy as np

from pixlstash.inference.vram_budget import ORT_ARENA_SHARE, VramBudget
from pixlstash.utils.accelerator import (
    MPS,
    coreml_session_arguments,
    is_accelerated,
    normalise_device,
    onnx_execution_providers,
)
from pixlstash.utils.model_utils import hub_files_local_first

logger = logging.getLogger(__name__)

SBERT_MODEL_NAME = "all-MiniLM-L6-v2"
SBERT_HF_REPO = f"sentence-transformers/{SBERT_MODEL_NAME}"
SBERT_MODEL_REVISION = "c9745ed1d9f207416be6d2e6f8de32d1f16199bf"
#: The fp32 export the model's own repo ships, and its tokenizer.
SBERT_ONNX_FILE = "onnx/model.onnx"
SBERT_TOKENIZER_FILE = "tokenizer.json"
#: ``max_seq_length`` in the repo's ``sentence_bert_config.json``. The repo's
#: ``tokenizer.json`` says 128 and pads every text to 128; both are overridden,
#: or a long caption gets a different vector from the one already stored.
SBERT_MAX_TOKENS = 256
#: sentence-transformers' default batch size.
SBERT_BATCH_SIZE = 32


def _load_encoder(device: str):
    """Build the ONNX Runtime session and the tokenizer for *device*.

    Args:
        device: Device string; ``"cpu"`` pins the CPU provider.

    Returns:
        ``(session, tokenizer)``.
    """
    # Local imports: see backend_architecture §3, "ML import discipline".
    import onnxruntime as ort
    from tokenizers import Tokenizer

    onnx_path, tokenizer_path = hub_files_local_first(
        SBERT_HF_REPO, [SBERT_ONNX_FILE, SBERT_TOKENIZER_FILE], SBERT_MODEL_REVISION
    )
    tokenizer = Tokenizer.from_file(tokenizer_path)
    padding = tokenizer.padding or {}
    tokenizer.enable_truncation(max_length=SBERT_MAX_TOKENS)
    tokenizer.enable_padding(
        pad_id=padding.get("pad_id", 0),
        pad_type_id=padding.get("pad_type_id", 0),
        pad_token=padding.get("pad_token", "[PAD]"),
    )
    if normalise_device(device) == MPS:
        # CoreML compiles a graph per input shape, and every batch of texts has
        # a new length. The model is 90 MB; the CPU is the safer place on a Mac.
        device = "cpu"
    providers = onnx_execution_providers(
        device,
        ort.get_available_providers(),
        cuda_options=VramBudget(device).ort_cuda_provider_options(
            ORT_ARENA_SHARE["sbert"]
        ),
    )
    session = ort.InferenceSession(
        onnx_path, providers=providers, **coreml_session_arguments(providers)
    )
    if is_accelerated(device) and session.get_providers()[0] == "CPUExecutionProvider":
        logger.warning(
            "SBERT asked for %s but ONNX Runtime gave it only the CPU (providers %s).",
            device,
            providers,
        )
    return session, tokenizer


def _embed(session, tokenizer, texts: list[str]) -> np.ndarray:
    """Return the unit-length SBERT vector of each text, in input order.

    Args:
        session: The model's ONNX Runtime session.
        tokenizer: Its tokenizer, truncating at :data:`SBERT_MAX_TOKENS`.
        texts: Texts to encode.

    Returns:
        ``float32`` array of shape ``(len(texts), 384)``.
    """
    wanted = {i.name for i in session.get_inputs()}
    # Longest first, as sentence-transformers batches, so a batch pads little.
    order = sorted(range(len(texts)), key=lambda i: -len(texts[i]))
    out = np.zeros((len(texts), 384), dtype=np.float32)
    for start in range(0, len(order), SBERT_BATCH_SIZE):
        batch = order[start : start + SBERT_BATCH_SIZE]
        encoded = tokenizer.encode_batch([texts[i] for i in batch])
        feeds = {
            "input_ids": np.array([e.ids for e in encoded], dtype=np.int64),
            "attention_mask": np.array(
                [e.attention_mask for e in encoded], dtype=np.int64
            ),
            "token_type_ids": np.array([e.type_ids for e in encoded], dtype=np.int64),
        }
        hidden = session.run(None, {k: v for k, v in feeds.items() if k in wanted})[0]
        mask = feeds["attention_mask"][..., None].astype(np.float32)
        pooled = (hidden * mask).sum(axis=1) / np.clip(mask.sum(axis=1), 1e-9, None)
        norms = np.linalg.norm(pooled, axis=1, keepdims=True)
        out[batch] = pooled / np.clip(norms, 1e-12, None)
    return out


class SBertService:
    """Manages the SBERT model for semantic text embedding.

    Lazy-loads the model on first use and falls back to CPU when the
    accelerator fails a run.

    Args:
        device: Initial inference device (``"cuda"`` or ``"cpu"``).
    """

    def __init__(self, device: str) -> None:
        self._device = device
        self._session = None
        self._tokenizer = None
        # Serialises loading against unloading. ``aggressive_unload`` runs from
        # the idle sweep and from shutdown, neither of which knows a load is in
        # flight, and dropping the model mid-load frees device memory the
        # loader is still writing into. See test_model_unload_race.py.
        self._load_lock = threading.RLock()

    def is_loaded(self) -> bool:
        """Return True when the model is ready for inference."""
        return self._session is not None

    def ensure_ready(self) -> None:
        """Load the model if not already loaded."""
        self._ready()

    def unload(self) -> None:
        """Release model memory, waiting for any in-flight load to finish."""
        with self._load_lock:
            self._session = None
            self._tokenizer = None

    def encode(self, texts: list[str]) -> list[np.ndarray]:
        """Encode a list of texts into SBERT embeddings.

        Args:
            texts: Pre-processed lowercase text strings to encode.

        Returns:
            List of numpy arrays, one per input text.
        """
        # Local import: see backend_architecture §3, "ML import discipline".
        from onnxruntime.capi.onnxruntime_pybind11_state import (
            EPFail,
            Fail,
            RuntimeException,
        )

        session, tokenizer = self._ready()
        logger.debug(
            "Generating SBERT embeddings for %d texts on %s",
            len(texts),
            session.get_providers()[0],
        )
        try:
            vectors = _embed(session, tokenizer, texts)
        except (EPFail, Fail, RuntimeException) as exc:
            if session.get_providers()[0] == "CPUExecutionProvider":
                logger.error("Failed to generate text embedding: %s", exc)
                raise
            logger.warning(
                "SBERT embedding failed on %s: %s. Falling back to CPU.",
                session.get_providers()[0],
                exc,
            )
            with self._load_lock:
                self._device = "cpu"
                self._session, self._tokenizer = _load_encoder("cpu")
                session, tokenizer = self._session, self._tokenizer
            logger.info("Falling back to CPU for SBERT embeddings.")
            vectors = _embed(session, tokenizer, texts)
        logger.debug("Done generating SBERT embeddings.")
        return [vectors[i] for i in range(len(texts))]

    def _ready(self):
        """Load the model if needed; return ``(session, tokenizer)``.

        Returned as a pair taken under the lock, so an unload between the load
        and the run cannot hand ``encode`` a half-cleared service.
        """
        with self._load_lock:
            if self._session is None:
                self._session, self._tokenizer = _load_encoder(self._device)
            return self._session, self._tokenizer
