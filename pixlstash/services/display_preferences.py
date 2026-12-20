"""The app's font size, the Random sort's seed and reduced motion, per user.

All are stored in the hub beside the user row (hub rule: new tables, no new ``user``
columns) and served in ``/users/me/config``, as ``font_size``,
``random_sort_seed`` and ``reduced_motion``. They are the owner's own display preferences, so they are
the same in every library.

A stored seed means the grid is sorted by Random (#3822). ``user.sort`` keeps
the last other sort, because an older build would refuse a stored ``RANDOM``.

The font size replaced the tag chip size of #2139. An older hub still holds that size in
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

#: The same for the Random sort's seed.
RANDOM_SORT_KEY = "random_sort_seed"
MAX_RANDOM_SORT_SEED = 2**31 - 1

#: The same for reduced motion.
REDUCED_MOTION_KEY = "reduced_motion"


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


def read_random_sort_seed(hub, user_id: Optional[int]) -> Optional[int]:
    """The Random sort's seed, or None when the sort is not Random."""
    if hub is None or user_id is None:
        return None
    row = hub.fetchone(
        "SELECT seed FROM user_random_sort WHERE user_id = ?", (user_id,)
    )
    return row["seed"] if row is not None else None


def validate_random_sort_seed(seed) -> Optional[int]:
    """Return *seed* when it is None or an integer in range.

    Raises:
        ValueError: It is neither.
    """
    if seed is None:
        return None
    if type(seed) is not int or not 0 <= seed <= MAX_RANDOM_SORT_SEED:
        raise ValueError(
            f"{RANDOM_SORT_KEY} must be null or an integer from 0 to "
            f"{MAX_RANDOM_SORT_SEED}"
        )
    return seed


def write_random_sort_seed(hub, user_id: int, seed: Optional[int]) -> None:
    """Store the Random sort's seed. None removes it: the sort is not Random.

    Raises:
        ValueError: It is neither None nor an integer in range.
    """
    seed = validate_random_sort_seed(seed)
    with hub.transaction() as conn:
        if seed is None:
            conn.execute("DELETE FROM user_random_sort WHERE user_id = ?", (user_id,))
            return
        conn.execute(
            "INSERT INTO user_random_sort (user_id, seed) VALUES (?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET seed = excluded.seed",
            (user_id, seed),
        )


def read_reduced_motion(hub, user_id: Optional[int]) -> bool:
    """Whether the owner turned reduced motion on."""
    if hub is None or user_id is None:
        return False
    row = hub.fetchone(
        "SELECT 1 FROM user_reduced_motion WHERE user_id = ?", (user_id,)
    )
    return row is not None


def validate_reduced_motion(value) -> bool:
    """Return *value* when it is a boolean.

    Raises:
        ValueError: It is not.
    """
    if not isinstance(value, bool):
        raise ValueError(f"{REDUCED_MOTION_KEY} must be true or false")
    return value


def write_reduced_motion(hub, user_id: int, value) -> None:
    """Store whether reduced motion is on.

    Raises:
        ValueError: It is not a boolean.
    """
    value = validate_reduced_motion(value)
    with hub.transaction() as conn:
        if value:
            conn.execute(
                "INSERT OR IGNORE INTO user_reduced_motion (user_id) VALUES (?)",
                (user_id,),
            )
        else:
            conn.execute(
                "DELETE FROM user_reduced_motion WHERE user_id = ?", (user_id,)
            )
