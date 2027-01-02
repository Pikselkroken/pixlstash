"""Tell which pictures were turned while a background task was reading them."""

from collections.abc import Iterable

from sqlmodel import Session, select

from pixlstash.db_models.picture import Picture
from pixlstash.pixl_logging import get_logger
from pixlstash.utils.service.scope_table import scope_id_subquery

logger = get_logger(__name__)


def stored_orientations(db, picture_ids: Iterable[int]) -> dict[int, int | None]:
    """``Picture.orientation`` by id, for :func:`turned_since`.

    For a run a person starts: nothing repeats it, so a turn made while it
    waited in the queue must not drop its result. Call it right before the
    files are read. A rotate writes the file before the row, so a turn in
    between is taken for a later one and never missed.
    """
    return dict(
        db.run_immediate_read_task(
            lambda session: session.exec(
                select(Picture.id, Picture.orientation).where(
                    Picture.id.in_(scope_id_subquery(session, picture_ids))
                )
            ).all()
        )
    )


def turned_since(
    session: Session, orientations: dict[int, int | None], what: str
) -> set[int]:
    """The pictures whose orientation is no longer the one in *orientations*.

    A rotate turns the stored face and object boxes and clears what has to be
    computed again, but it cannot reach a result a task still holds in memory.
    Boxes, text and thumbnail sizes belong to the picture as displayed, so one
    computed before the turn is wrong after it and must not be stored.

    Call it on the writer thread, in the transaction that stores the result: a
    rotate runs there too, so none can land between this check and the write.

    A picture loaded with no orientation, from a library older than the column,
    never counts as turned: filling the column in changes it too.

    Args:
        session: The writer's session.
        orientations: ``Picture.orientation`` by picture id, as loaded before
            the file was read.
        what: The result being dropped, for the log.
    """
    rows = session.exec(
        select(Picture.id, Picture.orientation).where(
            Picture.id.in_(scope_id_subquery(session, orientations))
        )
    ).all()
    turned = {
        pid for pid, orientation in rows if orientations[pid] not in (None, orientation)
    }
    if turned:
        logger.info(
            "Picture(s) %s were turned while they were being read; their %s "
            "from before the turn are not stored.",
            sorted(turned),
            what,
        )
    return turned
