import time
from collections import defaultdict

import numpy as np
from sqlalchemy.orm import aliased
from sqlmodel import exists, select

from pixlstash.database import DBPriority
from pixlstash.db_models import Face, Picture
from pixlstash.pixl_logging import get_logger
from pixlstash.services.face_clusters import comparable_faces
from pixlstash.tasks.base_task import BaseTask

logger = get_logger(__name__)


def _cosine_sim(a: np.ndarray, b: np.ndarray) -> float:
    """Compute cosine similarity between two 1-D embedding vectors."""
    a_norm = a / (np.linalg.norm(a) + 1e-8)
    b_norm = b / (np.linalg.norm(b) + 1e-8)
    return float(np.dot(a_norm, b_norm))


def awaits_face_refresh():
    """The pictures whose source is still to be read by their face model.

    A picture made during a face refresh can have faces of the new model pack
    while the named faces of its source all have the old one. Nothing compares
    until the refresh reaches the source, so the picture waits for it. A WHERE
    term on ``Picture``, for the finder and the task alike: a picture the task
    leaves is not handed out again before this has changed.
    """
    target = aliased(Face)

    def named_source_face(pack_matches):
        source = aliased(Face)
        return exists(
            select(source.id)
            .where(
                source.picture_id == Picture.source_picture_id,
                source.features.is_not(None),
                source.character_id.is_not(None),
                pack_matches(source.model_pack),
            )
            # Named: SQLAlchemy does not look past the enclosing query itself.
            .correlate(Picture, target)
        )

    return exists(
        select(target.id).where(
            target.picture_id == Picture.id,
            target.features.is_not(None),
            target.character_id.is_(None),
            named_source_face(lambda pack: pack != target.model_pack),
            ~named_source_face(lambda pack: pack == target.model_pack),
        )
    )


class SourceFaceLikenessTask(BaseTask):
    """Assign character IDs to generated images using face embedding similarity.

    For each picture with ``source_picture_id`` set and at least one face with
    an embedding, compares target face embeddings against the source picture's
    faces.  Characters are assigned where cosine similarity >=
    ``SIMILARITY_THRESHOLD``.  After processing (regardless of outcome),
    ``source_picture_id`` is cleared so the picture is not picked up again.
    Only a picture that :func:`awaits_face_refresh` keeps it, for later.

    Attributes:
        BATCH_SIZE: Maximum number of pictures processed per task run.
        SIMILARITY_THRESHOLD: Minimum cosine similarity required to inherit a
            character from a source face.
    """

    BATCH_SIZE = 32
    SIMILARITY_THRESHOLD = 0.7

    def __init__(self, database, batch: list):
        super().__init__(
            task_type="SourceFaceLikenessTask",
            params={"picture_ids": list(batch), "batch_size": len(batch)},
        )
        self._db = database
        self._batch = batch  # list[int] of picture_ids

    def _run_task(self):
        start = time.time()
        assigned_total = 0
        for picture_id in self._batch:
            assigned_total += self._process_picture(picture_id)
        logger.info(
            "SourceFaceLikenessTask: processed %s picture(s), assigned %s character(s) in %.2fs",
            len(self._batch),
            assigned_total,
            time.time() - start,
        )
        return {"processed": len(self._batch), "assigned": assigned_total}

    def _process_picture(self, picture_id: int) -> int:
        """Process one picture. Returns the number of character assignments made."""

        def fetch(session):
            pic = session.get(Picture, picture_id)
            if pic is None or pic.source_picture_id is None:
                return None, [], []
            if session.exec(
                select(Picture.id).where(
                    Picture.id == picture_id, awaits_face_refresh()
                )
            ).first():
                return None
            source_faces = session.exec(
                select(Face).where(
                    Face.picture_id == pic.source_picture_id,
                    Face.features.is_not(None),
                    Face.character_id.is_not(None),
                )
            ).all()
            target_faces = session.exec(
                select(Face).where(
                    Face.picture_id == picture_id,
                    Face.features.is_not(None),
                )
            ).all()
            return pic.source_picture_id, list(source_faces), list(target_faces)

        fetched = self._db.run_immediate_read_task(fetch)
        if fetched is None:
            return 0
        source_picture_id, source_faces, target_faces = fetched
        # Clear the marker whatever comes of it, so the picture is not retried.
        self._clear_source_picture_id(picture_id)

        if not source_faces or not target_faces:
            return 0

        # Build character_id -> list[Face] map from source faces.
        char_faces: dict = defaultdict(list)
        for face in source_faces:
            char_faces[face.character_id].append(face)

        assignments: dict = {}  # face_id -> character_id
        for target_face in target_faces:
            if target_face.character_id is not None:
                continue  # already assigned
            target_emb = np.frombuffer(target_face.features, dtype=np.float32).copy()
            best_char = None
            best_sim = self.SIMILARITY_THRESHOLD - 1e-9
            for char_id, faces in char_faces.items():
                # Embeddings of two packs are not comparable.
                for src_face in comparable_faces(faces, target_face.model_pack):
                    src_emb = np.frombuffer(src_face.features, dtype=np.float32)
                    sim = _cosine_sim(target_emb, src_emb)
                    if sim > best_sim:
                        best_sim = sim
                        best_char = char_id
            if best_char is not None:
                assignments[target_face.id] = best_char

        if assignments:

            def apply_assignments(session):
                for face_id, char_id in assignments.items():
                    face = session.get(Face, face_id)
                    if face is not None and face.character_id is None:
                        face.character_id = char_id
                        session.add(face)
                session.commit()

            self._db.run_task(apply_assignments)
            logger.info(
                "SourceFaceLikenessTask: assigned %s character(s) to picture %s from source %s",
                len(assignments),
                picture_id,
                source_picture_id,
            )

        return len(assignments)

    def _clear_source_picture_id(self, picture_id: int) -> None:
        def clear(session):
            pic = session.get(Picture, picture_id)
            if pic is not None and pic.source_picture_id is not None:
                pic.source_picture_id = None
                session.add(pic)
                session.commit()

        self._db.run_task(clear, priority=DBPriority.LOW)
