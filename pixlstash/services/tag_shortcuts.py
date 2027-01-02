"""The tags the lightbox's Q and R keys switch on and off, per user (#3898).

Stored in the hub beside the user row (hub rule: new tables, no new ``user``
columns) and served in ``/users/me/config`` as ``tag_shortcuts``: two lists of
tags, Q's and then R's, empty when the key has none. They are the owner's own
preference, so they are the same in every library, like ``hidden_tags``.

A key with one tag is stored as that string, as before keys held several, so an
older build sharing the hub still reads the row while no key holds several. It
refuses a row that does (it shows neither key's tags), and a key it saves then
replaces the row.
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
MAX_TAGS_PER_KEY = 50


def read(hub, user_id: Optional[int]) -> list[list[str]]:
    """The stored tags, Q's and then R's; empty for a key with none."""
    unset = [[] for _ in range(KEY_COUNT)]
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


def validate(tags) -> list[list[str]]:
    """Return each key's tags trimmed, blanks and repeats dropped.

    A key is a list of tags, or a string: one tag, or none when blank.

    Raises:
        ValueError: It is not a list of exactly two keys, or a key is not a
            string or a list of strings, holds too many tags, or a tag is too
            long or an internal marker rather than a tag.
    """
    if not isinstance(tags, list) or len(tags) != KEY_COUNT:
        raise ValueError("tag_shortcuts must be a list of two keys: Q's and R's tags")
    keys = []
    for key in tags:
        if isinstance(key, str):
            key = [key]
        if not isinstance(key, list) or not all(isinstance(tag, str) for tag in key):
            raise ValueError("A key in tag_shortcuts must be a tag or a list of tags")
        kept = []
        # lower(), not casefold(): the same fold as the frontend's toLowerCase.
        seen = set()
        for tag in (tag.strip() for tag in key):
            if len(tag) > MAX_TAG_LENGTH:
                raise ValueError(
                    f"A tag in tag_shortcuts can be at most {MAX_TAG_LENGTH} characters"
                )
            if is_tag_sentinel(tag):
                raise ValueError("tag_shortcuts cannot hold an internal marker tag")
            if tag and tag.lower() not in seen:
                seen.add(tag.lower())
                kept.append(tag)
                # Checked as it grows, so a huge list is refused early.
                if len(kept) > MAX_TAGS_PER_KEY:
                    raise ValueError(
                        f"A key in tag_shortcuts can hold at most {MAX_TAGS_PER_KEY} tags"
                    )
        keys.append(kept)
    return keys


def write(hub, user_id: int, tags) -> None:
    """Store the two keys' tags.

    Raises:
        ValueError: :func:`validate` refuses them.
    """
    # One tag (or none) as a string, the shape older builds read.
    tags = [key if len(key) > 1 else "".join(key) for key in validate(tags)]
    with hub.transaction() as conn:
        conn.execute(
            "INSERT INTO user_tag_shortcut (user_id, tags) VALUES (?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET tags = excluded.tags",
            (user_id, json.dumps(tags)),
        )
