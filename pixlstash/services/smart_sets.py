"""Smart picture sets (#2148): a set whose members come from a saved filter.

A smart set is an ordinary ``PictureSet`` with ``smart`` set:
``{"filter": <query string>, "summary": <text>, "removed": [ids]}``, the
summary being the filter in the screen's words, for its row and editor.

- **The rule is the grid's own filter**, stored as the query string the grid
  sends to ``GET /pictures``, so a smart set holds what that view showed.
  :func:`normalise_filter` keeps only the keys that say which pictures (no
  sort, paging, search or per-viewer key) and drops ``project_id``: a smart
  set's own projects scope its rule instead.
- **Members are ordinary rows.** :func:`apply_members_in_session` writes the
  rule's pictures as ``PictureSetMember`` rows marked ``smart_auto``, so share
  links, export, training and the Run popup read a smart set as any other.
- **The owner's own edits win** (the workflow-set pattern, #1972). A row added
  any other way (a drag, an import into the set, a run's output, a plugin's) is
  the owner's and the refresh never takes it away; a picture the owner took out
  is kept in ``removed`` and the rule does not put it back. A set with either is
  *Custom*; *Reset to automatic* (:func:`reset_to_automatic_in_session`) drops
  both.
- **A locked set is a snapshot**: the refresh skips it.

The query that evaluates a rule lives with the picture listing, outside
``services/`` (``utils/service/smart_set_refresher.py``); everything here works
on a session it is handed (§10.1 of the backend architecture).
"""

from typing import Iterable
from urllib.parse import parse_qsl, urlencode

from fastapi import HTTPException
from sqlalchemy import or_
from sqlalchemy.orm import aliased
from sqlmodel import Session, select

from pixlstash.db_models import (
    Picture,
    PictureProjectMember,
    PictureSet,
    PictureSetMember,
)
from pixlstash.pixl_logging import get_logger
from pixlstash.services.project_membership_service import (
    picture_set_project_ids,
    reconcile_entity_projects_change,
)
from pixlstash.services.stack_membership import expand_picture_ids_to_stacks
from pixlstash.utils.query.predicate_filter import (
    inbox_character_id,
    inbox_cutoff,
    is_truthy_flag,
    numeric_id,
    parse_colour_entry,
    parse_face_cluster,
    parse_instant,
    parse_tag_confidence_entry,
)
from pixlstash.utils.service.filter_helpers import normalize_set_mode
from pixlstash.utils.service.scope_table import scope_id_subquery

logger = get_logger(__name__)

# The `GET /pictures` keys a rule may keep: the ones that say which pictures,
# as `PictureListFilters` documents them. Left out on purpose: sort, paging,
# fields and search (`query`) describe a view, not a set of pictures;
# `project_id` is the set's own projects; `shared_only`, `apply_tag_filter`
# and `guest_session_id` read whoever is asking, and a rule has nobody asking;
# `only_deleted` would make a set of the Scrapheap.
RULE_KEYS = frozenset(
    {
        "character_id",
        "unassigned_by",
        "character_ids",
        "character_mode",
        "set_id",
        "set_ids",
        "set_mode",
        "base_set_id",
        "min_score",
        "max_score",
        "unscored",
        "favourite",
        "colour",
        "created_from",
        "created_before",
        "smart_score_bucket",
        "resolution_bucket",
        "file_path_prefix",
        "face_filter",
        "stack_state",
        "format",
        "tag",
        "rejected_tag",
        "tag_confidence_above",
        "tag_confidence_below",
        "comfyui_model",
        "comfyui_lora",
        "workflow",
        "workflow_lora",
        "reference_folder_id",
        "import_source_folder",
        "inbox",
        "id",
        "face_cluster",
        "face_cluster_threshold",
        "impossible_tag_source",
    }
)

# The keys of :data:`RULE_KEYS` whose pictures change when another set's
# members do: "Unassigned" and the inbox hold pictures that are in no set. A key
# that reads members and is missing here follows a change one refresh late.
MEMBER_KEYS = frozenset({"character_id", "set_id", "set_ids", "inbox"})

# The most a rule may hold, encoded: a few dozen chips fit in a few hundred
# bytes, and an id list in a few KB.
MAX_FILTER_CHARS = 64 * 1024
# The summary is a line of chips; anything past this is cut.
MAX_SUMMARY_CHARS = 500


class SmartFilterError(ValueError):
    """A rule that cannot be saved: empty, too large, or a value the listing refuses."""


def normalise_filter(query: str) -> str:
    """The rule a query string describes, as the query string that is stored.

    Keeps the :data:`RULE_KEYS` pairs in the order given and drops the rest.

    Raises:
        SmartFilterError: Nothing that narrows the library is left, the
            rule is larger than :data:`MAX_FILTER_CHARS`, or it holds a value
            the listing refuses: a ``colour`` or tag confidence entry, a date
            bound, a flag, a score, a ``character_ids`` person, an ``inbox``
            period, a ``set_mode`` or a ``face_cluster`` with its person and
            threshold (it would fail every refresh, quietly).
    """
    if not isinstance(query, str):
        raise SmartFilterError("smart_filter must be a query string")
    pairs = [
        (key, value)
        for key, value in parse_qsl(query.lstrip("?"), keep_blank_values=False)
        if key in RULE_KEYS
    ]
    if not pairs:
        raise SmartFilterError(
            "smart_filter has nothing a smart set can keep: pick a filter first"
        )
    # The listing reads the last value of a repeated key.
    rule = dict(pairs)
    for key, value in pairs:
        try:
            if key == "colour":
                parse_colour_entry(value)
            elif key in ("tag_confidence_above", "tag_confidence_below"):
                parse_tag_confidence_entry(value)
            elif key in ("created_from", "created_before"):
                parse_instant(key, value)
            elif key in ("unscored", "favourite"):
                is_truthy_flag(value)
            elif key in ("min_score", "max_score"):
                try:
                    int(value)
                except ValueError as exc:
                    raise SmartFilterError(
                        f"Invalid {key}: must be an integer"
                    ) from exc
            elif key == "character_ids":
                if not numeric_id(value):
                    raise SmartFilterError(
                        "Invalid character_ids: must be a person's id"
                    )
            elif key == "inbox":
                inbox_cutoff(value)
            elif key == "set_mode":
                normalize_set_mode(value)
            elif key == "face_cluster":
                parse_face_cluster(
                    inbox_character_id(rule.get("inbox"), rule.get("character_id")),
                    rule["face_cluster"],
                    rule.get("face_cluster_threshold"),
                )
        except HTTPException as exc:
            raise SmartFilterError(str(exc.detail)) from exc
    encoded = urlencode(pairs)
    if len(encoded) > MAX_FILTER_CHARS:
        raise SmartFilterError("smart_filter is too large")
    return encoded


def new_smart(query: str, summary=None) -> dict:
    """A new smart set's ``smart`` value: the rule, nothing taken out."""
    return {
        "filter": normalise_filter(query),
        "summary": str(summary or "").strip()[:MAX_SUMMARY_CHARS] or None,
        "removed": [],
    }


def record_hand_edit(
    picture_set: PictureSet,
    *,
    added: Iterable[int] = (),
    removed: Iterable[int] = (),
) -> None:
    """Remember what the owner took out of a smart set, or put back.

    A no-op for an ordinary set. Only removals need remembering: a row the
    owner added is already theirs (``smart_auto`` false).
    """
    smart = picture_set.smart
    if not smart:
        return
    kept = (set(smart.get("removed") or []) - {int(i) for i in added}) | {
        int(i) for i in removed
    }
    if kept != set(smart.get("removed") or []):
        # A new dict: the JSON column does not see an in-place change.
        picture_set.smart = {**smart, "removed": sorted(kept)}


def custom_smart_set_ids_in_session(
    session: Session, set_ids: Iterable[int]
) -> set[int]:
    """The smart sets among ``set_ids`` the owner has edited by hand.

    An ordinary set is never one: every row of it is the owner's.
    """
    smart = {
        int(s.id): s.smart
        for s in session.exec(
            select(PictureSet).where(
                PictureSet.id.in_(list(set_ids)), PictureSet.smart.is_not(None)
            )
        ).all()
    }
    if not smart:
        return set()
    ids = list(smart)
    custom = {sid for sid, value in smart.items() if (value or {}).get("removed")}
    custom.update(
        int(sid)
        for sid in session.exec(
            select(PictureSetMember.set_id)
            .where(
                PictureSetMember.set_id.in_(ids),
                PictureSetMember.smart_auto.is_(False),
            )
            .distinct()
        ).all()
    )
    return custom


def reset_to_automatic_in_session(session: Session, picture_set: PictureSet) -> bool:
    """Drop the owner's own edits; True when there were any.

    The owner's rows go and nothing stays taken out; the refresh that follows
    puts back what the rule matches. Does not commit. An ordinary set is left
    alone: all its rows are the owner's.
    """
    if not picture_set.smart:
        return False
    changed = bool((picture_set.smart or {}).get("removed"))
    if changed:
        picture_set.smart = {**picture_set.smart, "removed": []}
    for member in session.exec(
        select(PictureSetMember).where(
            PictureSetMember.set_id == picture_set.id,
            PictureSetMember.smart_auto.is_(False),
        )
    ).all():
        session.delete(member)
        changed = True
    return changed


def claim_rows_in_session(
    session: Session, picture_set: PictureSet, picture_ids: Iterable[int]
) -> None:
    """Make the owner's own any rule rows among ``picture_ids`` (a hand add).

    A picture added by hand stays when the rule stops matching it, also when
    the rule had already put it in. A no-op for an ordinary set.
    """
    if not picture_set.smart:
        return
    claimed = scope_id_subquery(
        session, picture_ids, name="_pixlstash_smart_claimed_ids"
    )
    for member in session.exec(
        select(PictureSetMember).where(
            PictureSetMember.set_id == picture_set.id,
            PictureSetMember.picture_id.in_(claimed),
            PictureSetMember.smart_auto.is_(True),
        )
    ).all():
        member.smart_auto = False
        session.add(member)


def smart_sets_to_refresh_in_session(
    session: Session, set_ids: Iterable[int] | None = None
) -> list[tuple[int, str, list[int]]]:
    """Every unlocked smart set as ``(id, filter, project ids)``.

    A locked smart set is left out: locking freezes its members.
    """
    query = select(PictureSet).where(
        PictureSet.smart.is_not(None), PictureSet.locked.is_(False)
    )
    if set_ids is not None:
        query = query.where(PictureSet.id.in_(list(set_ids)))
    return [
        (
            int(s.id),
            str((s.smart or {}).get("filter") or ""),
            picture_set_project_ids(session, int(s.id)),
        )
        for s in session.exec(query).all()
        if (s.smart or {}).get("filter")
    ]


def reads_members(query: str) -> bool:
    """Whether a change to a set's members can change what this rule matches."""
    return any(key in MEMBER_KEYS for key, _ in parse_qsl(query))


def _set_to_refresh_in_session(
    session: Session, set_id: int, project_ids: Iterable[int]
) -> PictureSet | None:
    """The set while a refresh may change it: smart, unlocked and in exactly
    ``project_ids``, the projects its rule was matched in; else None.

    A rule matched in the set's old projects would put its pictures in the new
    ones.
    """
    picture_set = session.get(PictureSet, set_id)
    if picture_set is None or not picture_set.smart or picture_set.locked:
        return None
    if picture_set_project_ids(session, set_id) != sorted(int(p) for p in project_ids):
        return None
    return picture_set


def member_changes_in_session(
    session: Session, set_id: int, rule_ids: Iterable[int], project_ids: Iterable[int]
) -> tuple[list[int], list[PictureSetMember]]:
    """What a smart set needs to match its rule now: the pictures that join,
    and the member rows that leave.

    The rule's pictures join, whole stacks at a time like every set, less what
    the owner took out; a ``smart_auto`` row the rule no longer matches leaves.
    The owner's own rows never leave.

    ``project_ids`` are the projects ``rule_ids`` were matched in. When the set
    is in projects, a matched picture in none of them is left out, and its rule
    row leaves.
    """
    project_ids = list(project_ids)
    picture_set = _set_to_refresh_in_session(session, set_id, project_ids)
    if picture_set is None:
        return [], []
    if project_ids:
        # A picture taken out of the set's projects since the rule matched it
        # would join the set and be put back in them.
        matched = scope_id_subquery(session, rule_ids, name="_pixlstash_smart_rule_ids")
        rule_ids = session.exec(
            select(PictureProjectMember.picture_id)
            .where(PictureProjectMember.picture_id.in_(matched))
            .where(PictureProjectMember.project_id.in_(project_ids))
            .distinct()
        ).all()
    wanted = set(expand_picture_ids_to_stacks(session, list(rule_ids)))
    wanted -= set(picture_set.smart.get("removed") or [])
    # Columns, not rows: most refreshes change little or nothing, and a set can
    # hold most of the library.
    members = dict(
        session.exec(
            select(PictureSetMember.picture_id, PictureSetMember.smart_auto).where(
                PictureSetMember.set_id == set_id
            )
        ).all()
    )
    joining = sorted(wanted.difference(members))
    leaving = [pid for pid, auto in members.items() if auto and pid not in wanted]
    if not leaving:
        return joining, []
    left = scope_id_subquery(session, leaving, name="_pixlstash_smart_leaving_ids")
    rows = session.exec(
        select(PictureSetMember)
        .where(PictureSetMember.set_id == set_id, PictureSetMember.picture_id.in_(left))
        .order_by(PictureSetMember.picture_id)
    ).all()
    return joining, list(rows)


def apply_members_in_session(
    session: Session,
    set_id: int,
    joining: Iterable[int],
    project_ids: Iterable[int],
    leaving: Iterable[PictureSetMember] = (),
) -> list[int]:
    """Write what :func:`member_changes_in_session` found; returns the ids that
    joined or left, empty when nothing changed, and commits only then.

    The read came before this write, so each change is checked again and the
    rest of the set is not: a picture added or taken out by hand since does not
    join, nor does one whose stack left the set's projects, and a row the owner
    has made their own stays. A new member joins every project the set is in,
    as a hand add does.
    """
    project_ids = list(project_ids)
    picture_set = _set_to_refresh_in_session(session, set_id, project_ids)
    if picture_set is None:
        return []
    joining, leaving = set(joining), list(leaving)
    changed = scope_id_subquery(
        session,
        joining.union(row.picture_id for row in leaving),
        name="_pixlstash_smart_changed_ids",
    )
    held = dict(
        session.exec(
            select(PictureSetMember.picture_id, PictureSetMember.smart_auto).where(
                PictureSetMember.set_id == set_id,
                PictureSetMember.picture_id.in_(changed),
            )
        ).all()
    )
    joining -= held.keys() | set(picture_set.smart.get("removed") or [])
    if joining and project_ids:
        mate = aliased(Picture)
        joining &= set(
            session.exec(
                select(Picture.id)
                .join(
                    mate,
                    or_(mate.id == Picture.id, mate.stack_id == Picture.stack_id),
                )
                .join(PictureProjectMember, PictureProjectMember.picture_id == mate.id)
                .where(
                    Picture.id.in_(changed),
                    mate.deleted.is_not(True),
                    PictureProjectMember.project_id.in_(project_ids),
                )
            ).all()
        )
    joining = sorted(joining)
    leaving = [row for row in leaving if held.get(row.picture_id)]
    if not joining and not leaving:
        return []
    left = [row.picture_id for row in leaving]
    # Through the session, so that the flush hooks see each row that goes.
    for row in leaving:
        session.delete(row)
    for pid in joining:
        session.add(PictureSetMember(set_id=set_id, picture_id=pid, smart_auto=True))
    reconcile_entity_projects_change(
        session,
        picture_ids=joining,
        ensure_project_ids=project_ids,
        remove_project_ids=[],
    )
    session.commit()
    logger.info(
        "Smart set %s: %d picture(s) joined, %d left",
        set_id,
        len(joining),
        len(left),
    )
    return joining + left
