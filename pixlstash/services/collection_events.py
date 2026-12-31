"""Telling the app's other windows that the list of sets or projects changed.

A person has ``CHANGED_CHARACTERS`` for this. The picture events do not cover
a set or a project: a new one holds no picture, and a rename changes none.
"""

from typing import Optional

from pixlstash.event_types import EventType


def announce_changed_collections(server, origin_client_id: Optional[str]) -> None:
    """Announce that a picture set or a project was created, edited or deleted.

    Call it once the change has committed: a window that hears it reads the
    lists again.

    Args:
        server: The running server, whose vault carries the event.
        origin_client_id: The ``X-Client-Id`` of the window that asked, or
            ``None`` for a caller that sent none.
    """
    server.vault.notify(
        EventType.CHANGED_COLLECTIONS,
        {
            "source": "ui" if origin_client_id else "external",
            "origin_client_id": origin_client_id,
        },
    )
