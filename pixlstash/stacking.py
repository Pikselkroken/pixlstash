import json
import os
import re
from datetime import datetime, timezone
from typing import Optional, Tuple

from sqlalchemy import case
from sqlmodel import Session, select

from pixlstash.db_models import Picture, PictureStack
from pixlstash.pixl_logging import get_logger
from pixlstash.utils.workflow_ids import AUTO_PREFIX, MANUAL_PREFIX

logger = get_logger(__name__)

STACK_TAG_PREFIX = "stack_"
SOURCE_TAG_PREFIX = "src_"
STACK_TAG_SEPARATOR = "__"
WORKFLOW_TAG_PREFIX = "wf_"


def build_stack_filename_prefix(base_prefix: str, stack_id: int, source_id: int) -> str:
    """Tag a save node's filename so the watch-folder importer can place its output.

    ``POST /workflows/run`` writes it on a stacked run's save nodes (#1457); its reader,
    :func:`parse_stack_tags_from_filename`, is on the import path.
    """
    parts = []
    if base_prefix:
        parts.append(base_prefix)
    parts.append(f"{STACK_TAG_PREFIX}{stack_id}")
    parts.append(f"{SOURCE_TAG_PREFIX}{source_id}")
    return STACK_TAG_SEPARATOR.join(parts)


def build_workflow_filename_prefix(base_prefix: str, workflow_id: str) -> str:
    """Tag a save node's filename with the workflow whose run saves it.

    ``POST /workflows/run`` writes it on the save nodes of a workflow whose
    runs file on it (a manual one, or an automatic one saved over, #1849) so a
    watch folder that imports the output before the run's own poll still files
    it on that workflow (#1688); its reader is
    :func:`parse_workflow_tag_from_filename`. Only the id's hex rides along:
    32 digits name a manual workflow, 64 an automatic one.
    """
    tag = WORKFLOW_TAG_PREFIX + workflow_id.removeprefix(MANUAL_PREFIX).removeprefix(
        AUTO_PREFIX
    )
    base = strip_workflow_tags(base_prefix)
    return STACK_TAG_SEPARATOR.join(part for part in (base, tag) if part)


def strip_workflow_tags(prefix: str) -> str:
    """*prefix* without any workflow tag an earlier run left in it.

    A graph replayed from a run's output carries that run's tagged prefix, and
    the tag must name the workflow running now, or nothing.
    """
    return STACK_TAG_SEPARATOR.join(
        part
        for part in prefix.split(STACK_TAG_SEPARATOR)
        if not _WORKFLOW_TAG_RE.match(part)
    )


def parse_workflow_tag_from_filename(filename: str) -> Optional[str]:
    """The workflow id a run's output filename was tagged with, or ``None``.

    ComfyUI appends its counter to the prefix (``…__wf_<hex>_00001_.png``), so
    the hex is matched at the start of its part rather than as the whole part.
    """
    stem = os.path.splitext(os.path.basename(filename or ""))[0]
    for part in stem.split(STACK_TAG_SEPARATOR):
        match = _WORKFLOW_TAG_RE.match(part)
        if match:
            digits = match.group(1)
            return (AUTO_PREFIX if len(digits) == 64 else MANUAL_PREFIX) + digits
    return None


# 64 hex digits first: an automatic id's first 32 are not a manual id.
_WORKFLOW_TAG_RE = re.compile(
    rf"{WORKFLOW_TAG_PREFIX}([0-9a-f]{{64}}|[0-9a-f]{{32}})(?![0-9a-f])"
)


def parse_stack_tags_from_filename(
    filename: str,
) -> Tuple[Optional[int], Optional[int]]:
    base_name = os.path.basename(filename or "")
    stem = os.path.splitext(base_name)[0]
    if not stem:
        return None, None

    stack_id = None
    source_id = None
    for part in stem.split(STACK_TAG_SEPARATOR):
        if part.startswith(STACK_TAG_PREFIX):
            value = part[len(STACK_TAG_PREFIX) :]
            if value.isascii() and value.isdigit():
                stack_id = int(value)
        elif part.startswith(SOURCE_TAG_PREFIX):
            value = part[len(SOURCE_TAG_PREFIX) :]
            if value.isascii() and value.isdigit():
                source_id = int(value)

    return stack_id, source_id


def normalize_stack_positions(session: Session, stack_id: int) -> None:
    """Renumber a stack's members to contiguous, 0-based ``stack_position``.

    Enforces the invariant that every non-empty stack has a *non-deleted* member
    at ``stack_position == 0``. The grid's fast SQL leader filter
    (``deleted = 0 AND (stack_id IS NULL OR stack_position = 0)``) depends on
    this - a stack whose position-0 member is missing or soft-deleted would
    silently vanish from the grid even when it still has visible members.

    Ordering (and therefore which member becomes the position-0 leader):

    1. non-deleted members rank before soft-deleted ones, so deleting the leader
       promotes the next live member to position 0;
    2. within each group, members with an explicit position rank first
       (ascending), then NULL-position members;
    3. ties broken by ``id``.

    Does not commit; the caller is responsible for committing.

    Args:
        session: Active DB session.
        stack_id: The stack to renumber. A ``None`` value is a no-op.
    """
    if stack_id is None:
        return
    pics = session.exec(
        select(Picture)
        .where(Picture.stack_id == stack_id)
        .order_by(
            Picture.deleted,
            case((Picture.stack_position.is_(None), 1), else_=0),
            Picture.stack_position,
            Picture.id,
        )
    ).all()
    for idx, pic in enumerate(pics):
        if pic.stack_position != idx:
            pic.stack_position = idx
            session.add(pic)


# The default order a new stack is sorted in, so its first member is the cover
# (#3318). The date signal is spelled by its direction, ``newest`` or ``oldest``.
DEFAULT_STACK_COVER_ORDER = (
    "favourite",
    "stars",
    "smart_score",
    "resolution",
    "newest",
)
_STACK_COVER_DATE_SIGNALS = ("newest", "oldest")


def normalize_stack_cover_order(value) -> Optional[list[str]]:
    """*value* as a stack cover order, or ``None`` when it is not one.

    A valid order names each signal of :data:`DEFAULT_STACK_COVER_ORDER` exactly
    once, the date as either ``newest`` or ``oldest``.
    """
    if not isinstance(value, (list, tuple)) or not all(
        isinstance(signal, str) for signal in value
    ):
        return None
    canonical = sorted(
        "newest" if signal in _STACK_COVER_DATE_SIGNALS else signal for signal in value
    )
    if canonical != sorted(DEFAULT_STACK_COVER_ORDER):
        return None
    return list(value)


def load_stack_cover_order(raw: Optional[str]) -> list[str]:
    """The stored ``user.stack_cover_order`` as a list, the default when unset.

    A stored value that is not a valid order is logged and read as the default,
    so a damaged row still sorts new stacks sensibly.
    """
    if not raw:
        return list(DEFAULT_STACK_COVER_ORDER)
    try:
        order = normalize_stack_cover_order(json.loads(raw))
    except (json.JSONDecodeError, TypeError) as exc:
        logger.warning("Stored stack_cover_order %r is not JSON (%s)", raw, exc)
        order = None
    if order is None:
        logger.warning(
            "Stored stack_cover_order %r is not an order; using default", raw
        )
        return list(DEFAULT_STACK_COVER_ORDER)
    return order


def stack_cover_sort_key(
    pic: Picture, order, smart_score_by_id: dict[int, float]
) -> tuple:
    """Sort key putting the best member first under the cover *order*.

    Live members always rank ahead of soft-deleted ones, so a Scrapheaped
    picture never becomes the cover however well it scores.
    """
    key = [bool(pic.deleted)]
    for signal in order:
        if signal == "favourite":
            key.append(0 if pic.favourite else 1)
        elif signal == "stars":
            key.append(-(pic.score or 0))
        elif signal == "smart_score":
            key.append(-smart_score_by_id.get(pic.id, 0.0))
        elif signal == "resolution":
            key.append(-((pic.width or 0) * (pic.height or 0)))
        elif signal in _STACK_COVER_DATE_SIGNALS:
            created = pic.created_at
            ts = created.timestamp() if isinstance(created, datetime) else 0.0
            key.append(-ts if signal == "newest" else ts)
    key.append(int(pic.id or 0))
    return tuple(key)


def sort_stack_by_cover_order(
    session: Session, stack_id: Optional[int], order, smart_score_by_id: dict
) -> None:
    """Renumber a stack in the cover *order*, so its best member leads.

    Only called when a stack is made: afterwards the order belongs to whoever
    reorders it. Does not commit.
    """
    if stack_id is None:
        return
    members = session.exec(select(Picture).where(Picture.stack_id == stack_id)).all()
    members.sort(key=lambda pic: stack_cover_sort_key(pic, order, smart_score_by_id))
    for idx, pic in enumerate(members):
        if pic.stack_position != idx:
            pic.stack_position = idx
            session.add(pic)
    session.flush()
    normalize_stack_positions(session, stack_id)


def move_to_stack_front(session: Session, picture_ids) -> list[dict]:
    """Make each live, stacked picture in *picture_ids* the cover of its stack.

    When several land in one stack they lead it in the order they already had,
    so the cover is the one that was furthest forward. Does not commit.

    Returns:
        One ``{"stack_id", "picture_id", "previous_cover_id"}`` per stack whose
        cover changed.
    """
    if not picture_ids:
        return []
    # Imported lazily: pixlstash.utils.service imports the export utilities,
    # which import this module.
    from pixlstash.utils.service.scope_table import scope_id_subquery

    targets = session.exec(
        select(Picture).where(
            Picture.id.in_(scope_id_subquery(session, picture_ids)),
            Picture.deleted.is_(False),
            Picture.stack_id.is_not(None),
        )
    ).all()
    stack_ids = sorted({pic.stack_id for pic in targets})
    target_ids = {pic.id for pic in targets}
    changed = []
    for stack_id in stack_ids:
        members = session.exec(
            select(Picture)
            .where(Picture.stack_id == stack_id)
            .order_by(
                Picture.deleted,
                case((Picture.stack_position.is_(None), 1), else_=0),
                Picture.stack_position,
                Picture.id,
            )
        ).all()
        if not members:
            continue
        previous_cover = members[0]
        ordered = [pic for pic in members if pic.id in target_ids] + [
            pic for pic in members if pic.id not in target_ids
        ]
        for idx, pic in enumerate(ordered):
            if pic.stack_position != idx:
                pic.stack_position = idx
                session.add(pic)
        if ordered[0].id != previous_cover.id:
            stack = session.get(PictureStack, stack_id)
            if stack is not None:
                stack.updated_at = datetime.now(timezone.utc)
                session.add(stack)
            changed.append(
                {
                    "stack_id": stack_id,
                    "picture_id": ordered[0].id,
                    "previous_cover_id": previous_cover.id,
                }
            )
    return changed


def _still_behind_a_video_leader(
    session: Session, stack_id: Optional[int]
) -> Optional[Picture]:
    """The stack's first live still when a video leads it, else ``None``."""
    if stack_id is None:
        return None
    members = session.exec(
        select(Picture)
        .where(Picture.stack_id == stack_id, Picture.deleted.is_(False))
        .order_by(
            case((Picture.stack_position.is_(None), 1), else_=0),
            Picture.stack_position,
            Picture.id,
        )
    ).all()
    if not members or not members[0].is_video:
        return None
    return next((pic for pic in members if not pic.is_video), None)


def video_leads_a_still(session: Session, stack_id: Optional[int]) -> bool:
    """Whether a video already leads this stack with a still behind it.

    Read before a stacking gesture: such a leader was put in front of a still
    on purpose (a reorder), so :func:`lead_with_a_still` must leave it alone.
    """
    return _still_behind_a_video_leader(session, stack_id) is not None


def lead_with_a_still(session: Session, stack_id: Optional[int]) -> None:
    """Move the first still to the front of a stack a video leads.

    A camera that records a photo and a short clip of the same moment gives a
    stack of both, and its face should be the photo. The other members keep
    their order. Call after :func:`normalize_stack_positions`; does not commit.
    """
    still = _still_behind_a_video_leader(session, stack_id)
    if still is None:
        return
    still.stack_position = -1
    session.add(still)
    session.flush()
    normalize_stack_positions(session, stack_id)


def get_or_create_stack_for_picture(
    session: Session, picture_id: int, name: Optional[str] = None
) -> Optional[int]:
    if picture_id is None:
        return None

    pic = session.get(Picture, picture_id)
    if pic is None:
        return None

    if pic.stack_id is not None:
        return pic.stack_id

    stack = PictureStack(name=name)
    session.add(stack)
    session.commit()
    session.refresh(stack)

    pic.stack_id = stack.id
    pic.stack_position = 0
    session.add(pic)
    session.commit()

    return stack.id


def place_at_stack_front(session: Session, stack_id: int, picture_ids) -> None:
    """Put *picture_ids* first in the stack, in that order, so the first is its
    cover. The other members keep their order behind them.

    Every edit's result lands here, whichever path imports it: a filter, a
    ComfyUI run, or a watch folder that picks up a run's tagged file first.
    A result whose original a locked set froze stays out of the stack: there it
    would be frozen too, and would stand in for the original in that set.
    Does not commit.
    """
    if not stack_id or not picture_ids:
        return
    stack = session.get(PictureStack, stack_id)
    if stack is None:
        logger.warning(
            "Stack %s is gone; pictures %s stay out of any stack",
            stack_id,
            list(picture_ids),
        )
        return
    # Imported here: set_lock_service reaches this module through
    # pixlstash.utils.service, so a top-level import is circular.
    from pixlstash.services.set_lock_service import locked_sets_a_stacking_would_grow

    locked_sets, _ = locked_sets_a_stacking_would_grow(session, picture_ids, stack_id)
    if locked_sets:
        logger.info(
            "Stack %s holds pictures of locked set(s) %s; new pictures %s stay "
            "out of it, so they are not frozen with the set",
            stack_id,
            [locked["name"] for locked in locked_sets],
            list(picture_ids),
        )
        return
    ids = list(picture_ids)
    for idx, pic_id in enumerate(ids):
        pic = session.get(Picture, pic_id)
        if pic is None:
            continue
        pic.stack_id = stack_id
        # Negative: ahead of every member; renumbered from 0 below.
        pic.stack_position = idx - len(ids)
        session.add(pic)
    session.flush()
    normalize_stack_positions(session, stack_id)
    stack.updated_at = datetime.now(timezone.utc)
    session.add(stack)
