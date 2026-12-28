from sqlalchemy import exists as sa_exists
from sqlalchemy.orm import aliased
from sqlmodel import Session, select

from pixlstash.db_models import Face, Picture
from pixlstash.utils.service.scope_table import without_ids
from .base_task_finder import SimpleMissingFinder
from .source_face_likeness_task import SourceFaceLikenessTask


class MissingSourceFaceLikenessCharacterFinder(SimpleMissingFinder):
    """Find T2I pictures with source_picture_id set and extracted face embeddings.

    A picture is eligible once:
    - ``source_picture_id`` is not NULL (set during T2I import), and
    - at least one of its faces has a non-NULL ``features`` embedding (face
      extraction has completed), and
    - no named face of the source has an embedding of another model than its
      own faces. Those do not compare, and the task clears
      ``source_picture_id`` either way, so the picture waits until the face
      model refresh has reached both.
    """

    def finder_name(self) -> str:
        return "MissingSourceFaceLikenessCharacterFinder"

    def _batch_size(self) -> int:
        return SourceFaceLikenessTask.BATCH_SIZE

    @staticmethod
    def candidate_filter() -> tuple:
        """The eligible pictures, as WHERE terms; the Tasks row counts the
        same ones."""
        source_face = aliased(Face)
        # A NULL pack among them makes the NOT IN below NULL, so nothing waits
        # for a face without a pack.
        own_packs = (
            select(Face.model_pack)
            .where(Face.picture_id == Picture.id, Face.features.is_not(None))
            .correlate(Picture)
        )
        return (
            Picture.source_picture_id.is_not(None),
            sa_exists(
                select(Face.id).where(
                    Face.picture_id == Picture.id,
                    Face.features.is_not(None),
                )
            ),
            ~sa_exists(
                select(source_face.id).where(
                    source_face.picture_id == Picture.source_picture_id,
                    source_face.character_id.is_not(None),
                    source_face.features.is_not(None),
                    source_face.model_pack.not_in(own_packs),
                )
            ),
        )

    def _fetch_candidates(self, session: Session, limit: int) -> list:
        stmt = select(Picture).where(*self.candidate_filter())
        # A held picture (an unplugged drive) must not fill the window ahead
        # of ones that can be matched now.
        suppressed_ids = self._db.unprocessable_images.active_suppressed_ids()
        stmt = without_ids(stmt, session, suppressed_ids, Picture.id)
        return session.exec(stmt.limit(limit)).all()

    def _create_task(self, pictures: list):
        return SourceFaceLikenessTask(
            database=self._db,
            batch=[p.id for p in pictures],
        )
