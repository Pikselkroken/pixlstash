"""The link from a generated picture to the picture it was made from."""

from collections.abc import Iterable

from sqlalchemy import update
from sqlmodel import Session

from pixlstash.db_models import Picture
from pixlstash.utils.service.scope_table import scope_id_subquery


def clear_links_to_source_pictures(
    session: Session, picture_ids: Iterable[int]
) -> None:
    """Clear ``source_picture_id`` on every picture that names one of *picture_ids*.

    Call it before deleting picture rows, in the same transaction. The column is
    a foreign key with no ``ON DELETE`` action, so one picture still naming a
    deleted row fails the whole delete. A picture without a face keeps its link
    for good, because only ``SourceFaceLikenessTask`` clears it. The metadata
    hash covers the link and the flush hook never sees this write, so the hash
    is cleared too.
    """
    sources = scope_id_subquery(session, picture_ids, name="_pixlstash_source_ids")
    session.execute(
        update(Picture)
        .where(Picture.source_picture_id.in_(sources))
        .values(source_picture_id=None, metadata_hash=None)
        .execution_options(synchronize_session=False)
    )
