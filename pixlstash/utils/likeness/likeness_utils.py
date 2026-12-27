"""Likeness computation utilities for stacking near-identical images."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

import numpy as np
from sqlalchemy import func
from sqlmodel import Session, delete, select

from pixlstash.pixl_logging import get_logger
from pixlstash.db_models.picture import (
    LikenessParameter,
    Picture,
)
from pixlstash.db_models.picture_likeness import (
    PictureLikeness,
    PictureLikenessQueue,
)

logger = get_logger(__name__)


@dataclass
class BulkCandidateArrays:
    """Pre-decoded, cached candidate data passed to every LikenessTask in a sweep.

    Built once per sweep from ``build_bulk_arrays``; all arrays are read-only
    and can be shared safely across concurrent tasks.
    """

    ids: np.ndarray  # (N,) int64 - picture IDs
    param_matrix: np.ndarray  # (N, num_params) float32
    emb_norm: np.ndarray  # (N, emb_dim) float32 - L2-normalised
    phash_vec: np.ndarray  # (N,) uint64 - integer phash values for vectorised XOR
    id_to_idx: Dict[int, int]  # id → row index in the arrays
    read_at: datetime  # just before the rows were read


class LikenessUtils:
    """Speed-focused likeness utilities for stacking near-identical images."""

    BATCH_CANDIDATES = 1024
    MAX_A_PER_CYCLE = 2048
    YIELD_SLEEP_SECONDS = 0.0

    PHASH_PREFIX_LEN = 3
    PHASH_MIN_SIM = 0.45
    EMBEDDING_MIN_SIM = 0.82
    LIKENESS_GAMMA = 2.0

    PARAM_GAP_PERCENTILE = 80
    PARAM_THRESHOLD_SAMPLE_LIMIT = 5000

    MAX_DIM_RATIO_DIFF = 0.2
    MAX_ASPECT_RATIO_DIFF = 0.1
    MAX_SIZE_RATIO_DIFF = 0.3

    TOP_K = 200
    PHASH_BITS = 64

    # Queued pictures compared with every candidate at once. A block holds a
    # float32 cosine matrix of this many rows by the number of candidates.
    CANDIDATE_BLOCK_ROWS = 256

    def __init__(self, database):
        self._db = database

    @staticmethod
    def get_next_work_batch(session: Session, max_a: int) -> List[Tuple]:
        """Fetch the next batch of pictures from the likeness queue.

        The batch stays queued until ``write_results`` stores its pairs, so a
        batch that fails or is cut off is read again. Binned pictures leave
        the queue here without being returned: they are not likeness
        candidates.
        """
        rows = session.exec(
            select(
                PictureLikenessQueue.picture_id,
                Picture.perceptual_hash,
                Picture.width,
                Picture.height,
                Picture.size_bytes,
                Picture.likeness_parameters,
                Picture.created_at,
                Picture.image_embedding,
                Picture.deleted,
                PictureLikenessQueue.queued_at,
            )
            .join(Picture, Picture.id == PictureLikenessQueue.picture_id)
            .where(Picture.image_embedding.is_not(None))
            .where(Picture.likeness_parameters.is_not(None))
            .where(Picture.perceptual_hash.is_not(None))
            .order_by(PictureLikenessQueue.queued_at)
            .limit(max_a)
        ).all()
        if not rows:
            return []

        binned_ids = [int(row.picture_id) for row in rows if row.deleted]
        if binned_ids:
            session.exec(
                delete(PictureLikenessQueue).where(
                    PictureLikenessQueue.picture_id.in_(binned_ids)
                )
            )
            session.commit()

        batch = []
        for row in rows:
            (
                pic_id,
                phash_a,
                width_a,
                height_a,
                size_a,
                params_blob,
                created_at,
                emb_blob,
                deleted,
                queued_at,
            ) = row
            if deleted:
                continue
            batch.append(
                (
                    int(pic_id),
                    None,
                    None,
                    phash_a,
                    width_a,
                    height_a,
                    size_a,
                    params_blob,
                    created_at,
                    emb_blob,
                    queued_at,
                )
            )

        return batch

    @staticmethod
    def fetch_bulk_candidate_data(session: Session) -> List[Tuple]:
        """Fetch all candidate pictures for bulk likeness computation."""
        return session.exec(
            select(
                Picture.id,
                Picture.likeness_parameters,
                Picture.image_embedding,
                Picture.perceptual_hash,
            )
            .where(Picture.deleted.is_(False))
            .where(Picture.image_embedding.is_not(None))
            .where(Picture.likeness_parameters.is_not(None))
            .where(Picture.perceptual_hash.is_not(None))
        ).all()

    @staticmethod
    def build_bulk_arrays(session: Session) -> Optional["BulkCandidateArrays"]:
        """Fetch and decode all candidates into pre-computed numpy arrays.

        Called once per sweep by the finder and cached.  Decoding the 28k
        embedding blobs (2 KB each) takes ~200-500 ms; caching removes this
        cost from every subsequent task in the same sweep.
        """
        read_at = datetime.now(timezone.utc)
        rows = LikenessUtils.fetch_bulk_candidate_data(session)
        return LikenessUtils._decode_bulk_rows(rows, read_at)

    @staticmethod
    def _decode_bulk_rows(
        rows: List[Tuple], read_at: datetime
    ) -> Optional["BulkCandidateArrays"]:
        """Decode raw DB rows into a ``BulkCandidateArrays`` struct."""
        if not rows:
            return None
        num_params = len(LikenessParameter)
        ids_list: List[int] = []
        param_rows: List[np.ndarray] = []
        emb_rows: List[np.ndarray] = []
        phash_list: List[int] = []

        for row in rows:
            pic_id = int(row[0])
            vec = LikenessUtils._decode_likeness_parameters(row[1], num_params)
            emb = LikenessUtils._decode_embedding(row[2])
            phash_str = str(row[3]) if row[3] else None
            if vec is None or emb is None or not phash_str:
                continue
            try:
                phash_val = int(phash_str, 16)
            except ValueError:
                continue
            ids_list.append(pic_id)
            param_rows.append(vec)
            emb_rows.append(emb)
            phash_list.append(phash_val)

        if not ids_list:
            return None

        ids_arr = np.array(ids_list, dtype=np.int64)
        param_matrix = np.stack(param_rows)  # (N, num_params)
        emb_matrix = np.stack(emb_rows)  # (N, emb_dim)
        norms = np.linalg.norm(emb_matrix, axis=1, keepdims=True)
        safe_norms = np.where(norms > 0, norms, 1.0)
        emb_norm = emb_matrix / safe_norms
        emb_norm[norms.ravel() == 0] = 0.0
        phash_vec = np.array(phash_list, dtype=np.uint64)
        id_to_idx = {pid: i for i, pid in enumerate(ids_list)}

        return BulkCandidateArrays(
            ids=ids_arr,
            param_matrix=param_matrix,
            emb_norm=emb_norm,
            phash_vec=phash_vec,
            id_to_idx=id_to_idx,
            read_at=read_at,
        )

    def compute_bulk_likeness(
        self,
        queued_ids: List[int],
        bulk: "BulkCandidateArrays",
    ) -> List[PictureLikeness]:
        """Compute bulk likeness relationships using vectorised numpy operations.

        Takes pre-decoded ``BulkCandidateArrays`` (built once per sweep by the
        finder) so blobs are never re-decoded per task.  Every queued picture
        is compared with every candidate by embedding cosine, a block of
        ``CANDIDATE_BLOCK_ROWS`` queued pictures at a time; of the pairs that
        reach the likeness threshold and pass the hash filter, each queued
        picture keeps its ``TOP_K`` closest.
        """
        if bulk is None or not queued_ids:
            return []

        ids_arr = bulk.ids
        emb_norm = bulk.emb_norm
        phash_vec = bulk.phash_vec

        queued_ids_arr = np.array(list(queued_ids), dtype=np.int64)
        queued_rows = np.nonzero(np.isin(ids_arr, queued_ids_arr))[0]
        # The likeness threshold as a cosine: likeness is
        # (0.5 * (cosine + 1)) ** LIKENESS_GAMMA.
        min_cosine = 2.0 * self.EMBEDDING_MIN_SIM ** (1.0 / self.LIKENESS_GAMMA) - 1.0

        # Each pair is one int64: high 32 bits = max(a, b), low 32 bits = min(a, b).
        pair_chunks: List[np.ndarray] = []
        cosine_chunks: List[np.ndarray] = []
        for start in range(0, len(queued_rows), self.CANDIDATE_BLOCK_ROWS):
            rows = queued_rows[start : start + self.CANDIDATE_BLOCK_ROWS]
            block = emb_norm[rows] @ emb_norm.T
            for row, cosines in zip(rows.tolist(), block):
                cols = np.nonzero(cosines >= min_cosine)[0]
                hamming = np.bitwise_count(phash_vec[cols] ^ phash_vec[row])
                phash_sim = 1.0 - hamming / float(self.PHASH_BITS)
                cols = cols[(cols != row) & (phash_sim >= self.PHASH_MIN_SIM)]
                sims = cosines[cols]
                # Only the TOP_K closest per queued picture, so a batch holds at
                # most MAX_A_PER_CYCLE * TOP_K pairs however many pictures look
                # alike.
                if cols.size > self.TOP_K:
                    closest = np.argpartition(sims, -self.TOP_K)[-self.TOP_K :]
                    cols, sims = cols[closest], sims[closest]
                a_id = ids_arr[row]
                b_ids = ids_arr[cols]
                pair_chunks.append(
                    (np.maximum(a_id, b_ids) << 32) | np.minimum(a_id, b_ids)
                )
                cosine_chunks.append(sims)
            # Free this block before the next one is computed.
            del block, cosines

        if not pair_chunks:
            return []

        # Two queued pictures find each other twice.
        keep, first = np.unique(np.concatenate(pair_chunks), return_index=True)
        if keep.size == 0:
            return []
        sims = np.concatenate(cosine_chunks)[first]

        cand_a_f = keep & np.int64(0xFFFFFFFF)  # low 32 bits
        cand_b_f = (keep >> 32) & np.int64(0xFFFFFFFF)  # high 32 bits

        sims = np.clip(sims, -1.0, 1.0)
        likeness_vals = 0.5 * (sims + 1.0)
        if self.LIKENESS_GAMMA != 1.0:
            likeness_vals = np.power(
                np.maximum(likeness_vals, 0.0), self.LIKENESS_GAMMA
            )
        likeness_vals = np.clip(likeness_vals, 0.0, 1.0)

        likeness_filter = likeness_vals >= self.EMBEDDING_MIN_SIM

        results: List[PictureLikeness] = [
            PictureLikeness(
                picture_id_a=int(a),
                picture_id_b=int(b),
                likeness=float(lv),
                metric="image_embedding",
            )
            for a, b, lv in zip(
                cand_a_f[likeness_filter].tolist(),
                cand_b_f[likeness_filter].tolist(),
                likeness_vals[likeness_filter].tolist(),
            )
        ]
        return results

    @staticmethod
    def write_results(
        session: Session,
        likeness_results: List[PictureLikeness],
        top_k: int,
        queued_ids: List[int],
        queued_until: datetime,
    ) -> None:
        """Persist likeness results, prune below top-k and dequeue the batch.

        One transaction: ``queued_ids`` leave the queue only with their pairs
        stored. A picture queued again after ``queued_until`` stays queued.
        """
        logger.debug(
            "LikenessTask: writing %d candidate pairs (top_k=%d, unique_a=%d)",
            len(likeness_results),
            top_k,
            len({pl.picture_id_a for pl in likeness_results}),
        )
        PictureLikeness.bulk_insert_ignore(session, likeness_results)
        processed_as = list({pl.picture_id_a for pl in likeness_results})
        if processed_as:
            PictureLikeness.bulk_prune_below_top_k(session, processed_as, top_k)
        PictureLikenessQueue.dequeue(session, queued_ids, queued_until)
        session.commit()

    @staticmethod
    def seed_queue(session: Session) -> None:
        """Seed the likeness queue with all pictures if it is empty."""
        queued_count = session.exec(
            select(func.count()).select_from(PictureLikenessQueue)
        ).one()
        if queued_count and int(queued_count) > 0:
            return
        likeness_count = session.exec(
            select(func.count()).select_from(PictureLikeness)
        ).one()
        if likeness_count and int(likeness_count) > 0:
            return
        rows = session.exec(select(Picture.id)).all()
        ids = [
            int(row[0]) if isinstance(row, (tuple, list)) else int(row) for row in rows
        ]
        logger.debug("LikenessTask: seeding queue with %d pictures", len(ids))
        PictureLikenessQueue.enqueue(session, ids)
        session.commit()

    @staticmethod
    def decode_embedding(blob) -> Optional[np.ndarray]:
        """Decode a raw embedding blob to a numpy array."""
        return LikenessUtils._decode_embedding(blob)

    @staticmethod
    def _decode_embedding(blob) -> Optional[np.ndarray]:
        if blob is None:
            return None
        if isinstance(blob, (memoryview, bytearray)):
            blob = bytes(blob)
        if isinstance(blob, np.ndarray):
            arr = np.asarray(blob, dtype=np.float32)
            return arr if arr.size else None
        if not isinstance(blob, (bytes, bytearray)):
            try:
                blob = bytes(blob)
            except Exception as exc:
                logger.debug("Could not coerce embedding blob to bytes (%s).", exc)
                return None
        try:
            arr = np.frombuffer(blob, dtype=np.float32)
            if arr.size == 0:
                return None
            return arr.copy()
        except Exception as exc:
            logger.debug("Could not decode embedding blob to float32 vector (%s).", exc)
            return None

    @staticmethod
    def _decode_likeness_parameters(
        blob: Optional[object], length: int
    ) -> Optional[np.ndarray]:
        if blob is None:
            return None
        if isinstance(blob, np.ndarray):
            if blob.size == length:
                return blob.astype(np.float32, copy=False)
            return None
        if isinstance(blob, (bytes, bytearray, memoryview)):
            data = np.frombuffer(blob, dtype=np.float32)
            if data.size == length:
                return data.copy()
            return None
        return None

    @classmethod
    def _phash_similarity(cls, hash_a: str, hash_b: str) -> float:
        """Return the normalised perceptual hash similarity between two hex hashes."""
        try:
            int_a = int(hash_a, 16)
            int_b = int(hash_b, 16)
        except Exception as exc:
            logger.debug(
                "Could not parse perceptual hash pair (%r, %r): %s.",
                hash_a,
                hash_b,
                exc,
            )
            return 0.0
        distance = (int_a ^ int_b).bit_count()
        return 1.0 - (distance / float(cls.PHASH_BITS))
