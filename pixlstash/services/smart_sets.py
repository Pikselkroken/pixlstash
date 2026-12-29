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

from bisect import bisect_left, bisect_right
from itertools import zip_longest
from typing import Iterable
from urllib.parse import parse_qsl, urlencode

from fastapi import HTTPException
from sqlalchemy import exists, literal_column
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
from pixlstash.utils.sql_chunking import chunked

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


def member_changes_in_session(
    session: Session,
    set_id: int,
    rule_ids: Iterable[int],
    project_ids: Iterable[int],
    portion: int,
) -> list[tuple[list[int], list[int], bool]]:
    """What a smart set needs to match its rule now, at most ``portion`` pictures
    that join and as many that leave at a time: the ones that join, the ones that
    leave, and the ``as_range`` of :func:`apply_members_in_session`.

    The rule's pictures join, whole stacks at a time like every set, less what
    the owner took out; a ``smart_auto`` row the rule no longer matches leaves.
    The owner's own rows never leave.

    ``project_ids`` are the projects ``rule_ids`` were matched in. When the set
    is in projects, a matched picture in none of them is left out, and its rule
    row leaves.
    """
    picture_set = session.get(PictureSet, set_id)
    if picture_set is None or not picture_set.smart:
        return []
    project_ids = list(project_ids)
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
    # Columns, not rows, and a part at a time: most refreshes change little or
    # nothing, and a set can hold most of the library.
    members = {
        pid: auto
        for pid, auto in session.exec(
            select(PictureSetMember.picture_id, PictureSetMember.smart_auto)
            .where(PictureSetMember.set_id == set_id)
            .execution_options(yield_per=1000)
        )
    }
    joining = sorted(wanted.difference(members))
    leaving = sorted(pid for pid, auto in members.items() if auto and pid not in wanted)
    held = sorted(members) if joining or leaving else []
    portions = []
    for join, leave in zip_longest(
        chunked(joining, portion), chunked(leaving, portion), fillvalue=[]
    ):
        first, last = min(join[:1] + leave[:1]), max(join[-1:] + leave[-1:])
        rows = bisect_right(held, last) - bisect_left(held, first)
        # The cheaper read, measured with 1 to 450 ids: looking up an id costs as
        # much as 1.2 rows of a range, and the table for the lookup as much as 35.
        portions.append((join, leave, rows <= 1.2 * len(join + leave) + 35))
    return portions


def _in_projects(session: Session, picture_ids, project_ids: list[int]) -> set[int]:
    """The live pictures of *picture_ids* (a subquery) that are in one of the
    projects, or whose stack has a live picture that is."""
    stacks = dict(
        session.exec(
            select(Picture.id, Picture.stack_id).where(
                Picture.id.in_(picture_ids), Picture.deleted.is_not(True)
            )
        ).all()
    )
    # The "+" keeps SQLite off the index on ``project_id``: it would read every
    # picture of the projects, where only these pictures and their stacks count.
    in_projects = literal_column("+pictureprojectmember.project_id").in_(project_ids)
    found = stacks.keys() & set(
        session.exec(
            select(PictureProjectMember.picture_id).where(
                PictureProjectMember.picture_id.in_(picture_ids), in_projects
            )
        ).all()
    )
    others = {
        stack_id
        for pid, stack_id in stacks.items()
        if stack_id is not None and pid not in found
    }
    if others:
        scope = scope_id_subquery(
            session, others, name="_pixlstash_smart_stack_ids"
        ).subquery()
        others = set(
            session.exec(
                select(scope.c.id).where(
                    exists().where(
                        Picture.stack_id == scope.c.id,
                        Picture.deleted.is_not(True),
                        PictureProjectMember.picture_id == Picture.id,
                        in_projects,
                    )
                )
            ).all()
        )
        found.update(pid for pid, stack_id in stacks.items() if stack_id in others)
    return found


def apply_members_in_session(
    session: Session,
    set_id: int,
    joining: Iterable[int],
    leaving: Iterable[int],
    project_ids: Iterable[int],
    as_range: bool = False,
) -> list[int]:
    """Write what :func:`member_changes_in_session` found, or a portion of it;
    returns the ids that joined or left, empty when nothing changed, and commits
    only then. ``as_range`` changes only how the set's rows are read: all from
    the first of these pictures to the last, or each one by its id.

    The read came before this write, so each change is checked again and the
    rest of the set is not: a picture added or taken out by hand since does not
    join, nor does one whose stack left the set's projects, and a row the owner
    has made their own stays. When the set is no longer in exactly
    ``project_ids``, nothing is written. A new member joins every project the
    set is in, as a hand add does.
    """
    picture_set = session.get(PictureSet, set_id)
    if picture_set is None or not picture_set.smart or picture_set.locked:
        return []
    project_ids = sorted(int(pid) for pid in project_ids)
    # The rule matched within the old projects; joining its pictures would put
    # them in the new ones.
    if picture_set_project_ids(session, set_id) != project_ids:
        return []
    joining, leaving = set(joining), list(leaving)
    ids = joining.union(leaving)
    if not ids:
        return []
    if not as_range or (joining and project_ids):
        changed = scope_id_subquery(session, ids, name="_pixlstash_smart_changed_ids")
    rows = (
        PictureSetMember.picture_id.between(min(ids), max(ids))
        if as_range
        else PictureSetMember.picture_id.in_(changed)
    )
    held = {
        int(m.picture_id): m
        for m in session.exec(
            select(PictureSetMember).where(PictureSetMember.set_id == set_id, rows)
        ).all()
    }
    joining -= held.keys() | set(picture_set.smart.get("removed") or [])
    if joining and project_ids:
        joining &= _in_projects(session, changed, project_ids)
    joining = sorted(joining)
    leaving = [pid for pid in leaving if pid in held and held[pid].smart_auto]
    if not joining and not leaving:
        return []
    for pid in leaving:
        session.delete(held[pid])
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
        len(leaving),
    )
    return joining + leaving
