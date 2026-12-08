"""The app's font size, per user.

Stored in the hub beside the user row (hub rule: new tables, no new ``user``
columns) and served in ``/users/me/config`` as ``font_size``. It is the
owner's own display preference, so it is the same in every library.

It replaced the tag chip size of #2139. An older hub still holds that size in
``user_tag_preference``. Nothing reads that table now, and the chip size is not
carried over: it sized only the tag chips, and this sizes all text.
"""

from __future__ import annotations

from typing import Optional

FONT_SIZES = ("small", "medium", "large")
DEFAULT_FONT_SIZE = "medium"

#: The config key this module owns. The PATCH handler pops it before the
#: ``user`` row patch, which refuses keys it does not know.
CONFIG_KEY = "font_size"


def read(hub, user_id: Optional[int]) -> str:
    """The stored font size, or the default when nothing is stored."""
    if hub is None or user_id is None:
        return DEFAULT_FONT_SIZE
    row = hub.fetchone(
        "SELECT font_size FROM user_display_preference WHERE user_id = ?",
        (user_id,),
    )
    if row is not None and row["font_size"] in FONT_SIZES:
        return row["font_size"]
    return DEFAULT_FONT_SIZE


def validate(font_size) -> str:
    """Return *font_size* when it is one of the three sizes.

    Raises:
        ValueError: It is not.
    """
    if font_size not in FONT_SIZES:
        raise ValueError(f"font_size must be one of {', '.join(FONT_SIZES)}")
    return font_size


def write(hub, user_id: int, font_size) -> None:
    """Store the font size.

    Raises:
        ValueError: It is not one of the three sizes.
    """
    font_size = validate(font_size)
    with hub.transaction() as conn:
        conn.execute(
            "INSERT INTO user_display_preference (user_id, font_size) VALUES (?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET font_size = excluded.font_size",
            (user_id, font_size),
        )
