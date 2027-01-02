"""One state of the library for a search, and what changed since an older one.

Triggers write ``picture_change`` (migration 0177), one row per changed picture.
A copy of picture data that was made at change N is right for every picture that
is not in ``changed_since(session, N)``.
"""

import numpy as np
from sqlalchemy import text
from sqlmodel import Session

TRIGGERS = (
    "trg_picture_change_insert",
    "trg_picture_change_delete",
    "trg_picture_change_update",
)
_LATEST = text(
    "SELECT CASE WHEN (SELECT count(*) FROM sqlite_master WHERE type = 'trigger'"
    f" AND name IN {TRIGGERS}) = {len(TRIGGERS)}"
    " THEN (SELECT coalesce(max(seq), 0) FROM picture_change) END"
)
_SINCE = text("SELECT group_concat(picture_id) FROM picture_change WHERE seq > :seq")


def hold_snapshot(session: Session) -> None:
    """Let all statements of this session read the same state.

    The driver opens no transaction for a SELECT, so an import between two of
    them would otherwise show up in half a search. Closing the session ends it.
    """
    connection = session.connection()
    if not connection.connection.dbapi_connection.in_transaction:
        connection.exec_driver_sql("BEGIN")


def latest_change(session: Session) -> int | None:
    """Return the number of the newest change, or None when none are recorded.

    A migration that rebuilds ``picture`` takes its triggers away. A copy may
    then be out of date without a sign of it.
    """
    return session.execute(_LATEST).scalar()


def changed_since(session: Session, seq: int) -> np.ndarray:
    """Return the sorted ids of the pictures changed after ``seq``.

    Deleted pictures are among them.
    """
    listed = session.execute(_SINCE, {"seq": seq}).scalar()
    return np.sort(np.fromstring(listed or "", dtype=np.int64, sep=","))
