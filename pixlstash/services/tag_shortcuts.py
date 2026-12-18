"""The tags the lightbox's Q and R keys switch on and off, per user (#3898).

Stored in the hub beside the user row (hub rule: new tables, no new ``user``
columns) and served in ``/users/me/config`` as ``tag_shortcuts``: two strings,
Q's tag and then R's, blank when the key has none. They are the owner's own
preference, so they are the same in every library, like ``hidden_tags``.
"""

from __future__ import annotations

import json
from typing import Optional

from pixlstash.db_models.tag import is_tag_sentinel
from pixlstash.pixl_logging import get_logger

logger = get_logger(__name__)

#: The config key this module owns. The PATCH handler pops it before the
#: ``user`` row patch, which refuses keys it does not know.
CONFIG_KEY = "tag_shortcuts"

#: How many keys there are: Q and R.
KEY_COUNT = 2
MAX_TAG_LENGTH = 200


def read(hub, user_id: Optional[int]) -> list[str]:
    """The stored tags, Q's and then R's; blank for a key with none."""
    unset = [""] * KEY_COUNT
    if hub is None or user_id is None:
        return unset
    row = hub.fetchone(
        "SELECT tags FROM user_tag_shortcut WHERE user_id = ?", (user_id,)
    )
    if row is None or row["tags"] is None:
        return unset
    try:
        return validate(json.loads(row["tags"]))
    except ValueError as exc:
        logger.warning(
            "The stored tag keys of user %s are unreadable, so Q and R have no "
            "tag until they are chosen again: %r (%s)",
            user_id,
            row["tags"],
            exc,
        )
        return unset


def validate(tags) -> list[str]:
    """Return *tags* trimmed when it is one tag, or a blank, for each key.

    Raises:
        ValueError: It is not a list of exactly two strings, or one of them is
            too long or an internal marker rather than a tag.
    """
    if (
        not isinstance(tags, list)
        or len(tags) != KEY_COUNT
        or not all(isinstance(tag, str) for tag in tags)
    ):
        raise ValueError("tag_shortcuts must be a list of two strings: Q's and R's tag")
    trimmed = [tag.strip() for tag in tags]
    for tag in trimmed:
        if len(tag) > MAX_TAG_LENGTH:
            raise ValueError(
                f"A tag in tag_shortcuts can be at most {MAX_TAG_LENGTH} characters"
            )
        if is_tag_sentinel(tag):
            raise ValueError("tag_shortcuts cannot hold an internal marker tag")
    return trimmed


def write(hub, user_id: int, tags) -> None:
    """Store the two tags.

    Raises:
        ValueError: :func:`validate` refuses them.
    """
    tags = validate(tags)
    with hub.transaction() as conn:
        conn.execute(
            "INSERT INTO user_tag_shortcut (user_id, tags) VALUES (?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET tags = excluded.tags",
            (user_id, json.dumps(tags)),
        )
