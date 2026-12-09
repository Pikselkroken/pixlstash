from sqlalchemy import exists as sa_exists
from sqlmodel import Session, select

from pixlstash.db_models import Face, Picture
from pixlstash.utils.service.scope_table import scope_id_subquery
from .base_task_finder import SimpleMissingFinder
from .source_face_likeness_task import SourceFaceLikenessTask


class MissingSourceFaceLikenessCharacterFinder(SimpleMissingFinder):
    """Find T2I pictures with source_picture_id set and extracted face embeddings.

    A picture is eligible once:
    - ``source_picture_id`` is not NULL (set during T2I import), and
    - at least one of its faces has a non-NULL ``features`` embedding (face
      extraction has completed).
    """

    def finder_name(self) -> str:
        return "MissingSourceFaceLikenessCharacterFinder"

    def _batch_size(self) -> int:
        return SourceFaceLikenessTask.BATCH_SIZE

    def _fetch_candidates(self, session: Session, limit: int) -> list:
        stmt = (
            select(Picture)
            # ``> 0``, not ``IS NOT NULL``, which SQLite cannot look up in
            # ix_picture_source_picture_id. Picture ids are positive, so both
            # select the same rows.
            .where(Picture.source_picture_id > 0)
            .where(
                sa_exists(
                    select(Face.id).where(
                        Face.picture_id == Picture.id,
                        Face.features.is_not(None),
                    )
                )
            )
        )
        # A held picture (an unplugged drive) must not fill the window ahead
        # of ones that can be matched now.
        suppressed_ids = self._db.unprocessable_images.active_suppressed_ids()
        if suppressed_ids:
            stmt = stmt.where(
                Picture.id.notin_(scope_id_subquery(session, suppressed_ids))
            )
        return session.exec(stmt.limit(limit)).all()

    def _create_task(self, pictures: list):
        return SourceFaceLikenessTask(
            database=self._db,
            batch=[p.id for p in pictures],
        )
