"""Text embedding workflow: SBERT sentence embeddings and CLIP text embeddings."""

from __future__ import annotations

from collections import OrderedDict
from typing import TYPE_CHECKING, Callable, Optional

import numpy as np

from pixlstash.pixl_logging import get_logger
from pixlstash.utils.model_utils import clean_asset_name
from pixlstash.utils.service.caption_utils import filter_texts

if TYPE_CHECKING:
    from pixlstash.inference.engine import InferenceEngine

logger = get_logger(__name__)

# How many vectors of search texts are kept, about 2 KB each.
QUERY_VECTORS_KEPT = 128


class TextEmbeddingWorkflow:
    """Encodes pictures and free-form queries into dense vector embeddings.

    Two embedding models are exposed:

    * **SBERT** (``encode``, ``encode_query``): an all-MiniLM-L6-v2 style
      sentence-transformer that embeds the structured text metadata
      (description, character names/descriptions, ComfyUI prompts, …)
      associated with a picture.  Used for semantic search and deduplication.
    * **CLIP** (``encode_clip_query``): the OpenCLIP ViT-B-32 text encoder.
      Used to find visually similar images via natural-language queries.

    Args:
        engine: The :class:`~pixlstash.inference.engine.InferenceEngine` that
            holds the already-constructed service instances.
    """

    def __init__(self, engine: "InferenceEngine") -> None:
        self._engine = engine
        # Read and written only inside ``query_services``, one search at a time.
        self._query_vectors: OrderedDict[tuple, np.ndarray] = OrderedDict()

    def encode(self, pictures: list) -> list:
        """Generate SBERT embeddings for a list of picture-like objects.

        Each element must implement ``text_embedding_data() -> dict``.  The
        output list preserves the input order.

        Args:
            pictures: Sequence of ORM ``Picture`` objects (or any object that
                exposes ``text_embedding_data()``).

        Returns:
            A list of ``np.ndarray`` embeddings, one per input picture.  An
            empty list is returned when *pictures* is empty or all text
            representations are blank.
        """
        texts = []
        for picture in pictures:
            text = picture.text_embedding_data()
            flat_text = self._flatten_texts(text)
            filtered_text = filter_texts(flat_text)
            full_text = ". ".join(filtered_text).lower()
            texts.append(full_text)
        if not texts:
            return []
        return self._engine.sbert_service.encode(texts)

    def encode_query(self, query: str) -> list:
        """Generate a SBERT embedding for a free-form query string.

        Through ``InferenceEngine.query_services``: on Metal that is the CPU
        copies, because this runs on the thread handling the search while the
        GPU worker is busy, and two threads on Metal take the process down.

        Args:
            query: Search query.  Lower-cased before encoding.

        Returns:
            A one-element list containing the query embedding, or an empty
            list if *query* is blank.
        """
        if not query:
            return []
        with self._engine.query_services() as (_clip, sbert):
            return sbert.encode([query.lower()])

    def encode_clip_query(self, query: str) -> Optional[np.ndarray]:
        """Generate a CLIP text embedding for a free-form query string.

        Off the inference device on Metal; see :meth:`encode_query`.

        Args:
            query: Search query.

        Returns:
            A normalised ``np.ndarray`` (shape ``[D]``) or ``None`` on failure.
        """
        with self._engine.query_services() as (clip, _sbert):
            return clip.encode_text(query)

    def query_vectors(
        self, query: str, *, sentence: bool = True, link: Optional[str] = None
    ) -> tuple[Optional[np.ndarray], Optional[np.ndarray]]:
        """Return the SBERT and the CLIP vector of a search text.

        The latest ones are kept in memory, so the next page or another order
        of the same search runs no model. Two searches for the same new text
        encode it once: the second waits for the engine's query lock and then
        finds the vector. Each link has its own: a kept text answers sooner,
        so a shared one would show what somebody else has searched for.

        Args:
            query: Search query.
            sentence: Whether the SBERT vector is needed.
            link: The public id of the token that asks; None for the owner.

        Returns:
            Read-only vectors; None for one that is not needed, that failed,
            or of a blank query.
        """
        if not query.strip():
            return None, None
        with self._engine.query_services() as (clip, sbert):
            return (
                self._query_vector(
                    sbert, link, query.lower(), lambda q: sbert.encode([q])[0]
                )
                if sentence
                else None,
                self._query_vector(clip, link, query, clip.encode_text),
            )

    def _query_vector(
        self,
        service,
        link: Optional[str],
        text: str,
        encode: Callable[[str], Optional[np.ndarray]],
    ) -> Optional[np.ndarray]:
        """Return the kept vector of ``text``, or make and keep it.

        The model and its revision are fixed for a process. The device is not:
        a service moves to the CPU when the GPU fails, and there the numbers
        differ in the last digits.
        """
        kept = self._query_vectors
        key = (type(service), service.device, link, text)
        if (vector := kept.get(key)) is not None:
            kept.move_to_end(key)
            return vector
        vector = encode(text)
        if vector is None:
            return None
        vector = np.array(vector, dtype=np.float32)
        vector.setflags(write=False)
        kept[type(service), service.device, link, text] = vector
        if len(kept) > QUERY_VECTORS_KEPT:
            kept.popitem(last=False)
        return vector

    @staticmethod
    def _flatten_texts(texts: dict) -> list[str]:
        """Flatten a ``text_embedding_data()`` dict into a list of strings.

        The returned list is later joined with ``". "`` and lower-cased before
        encoding.  Order matters: prominent identifiers (character names,
        caption) come first so the sentence-transformer can weight them
        appropriately.

        Args:
            texts: Mapping returned by ``Picture.text_embedding_data()``.

        Returns:
            Ordered list of non-empty text fragments.
        """
        flat: list[str] = []

        characters = texts.get("characters") or []

        if characters:
            if len(characters) == 1:
                flat.append(f"A picture of {characters[0]['name']}. ")
            else:
                prefix = "A picture of "
                prefix += ", ".join([char["name"] for char in characters[:-1]])
                prefix += f" and {characters[-1]['name']}. "
                flat.append(prefix)

        if texts.get("description"):
            flat.append(str(texts["description"]))

        for char in characters:
            if char.get("description"):
                flat.append(str(char["description"]))

        comfyui = texts.get("comfyui") or {}
        if comfyui.get("positive_prompt"):
            flat.append(str(comfyui["positive_prompt"]))
        models = [clean_asset_name(m) for m in (comfyui.get("models") or []) if m]
        if models:
            flat.append(", ".join(models))
        loras = [clean_asset_name(lf) for lf in (comfyui.get("loras") or []) if lf]
        if loras:
            flat.append(", ".join(loras))

        return flat
