"""Commit an accepted folder-structure mapping. v1.11 Phase 3.

``docs/plans/v1.11.0-existing-library.md`` §4 Phase 3; wire contract
``docs/integration_architecture.md`` §20.2. The read (Phase 2,
``folder_structure_service.py``) only ever proposes; this module is the one
place anything from the mapping screen is written.

**No file is moved, renamed or copied, at any stage, in either commit mode.**

- ``mode="reference"`` (the default): the scanned root is registered as an
  ordinary :class:`~pixlstash.db_models.reference_folder.ReferenceFolder` -
  indexed in place by the existing, already-shipped
  :class:`~pixlstash.tasks.reference_folder_scan_task.ReferenceFolderScanTask`,
  which is the only filesystem-reading step here and writes nothing but the
  vault database and its own thumbnail cache. Right for a folder *external* to
  the library's own storage.
- ``mode="local_import"``: for a root that IS the active library's own
  ``image_root`` (or a folder inside it) - the "Add a library" flow's
  "pictures" verdict, where the folder a fresh vault was just created in
  already held loose files. Those pictures already live where the library
  keeps its own, so they become ordinary MANAGED pictures (relative
  ``file_path``, same shape as any other import) rather than reference-folder
  ones. Routing this case through ``mode="reference"`` instead is not merely
  wrong, it is refused: ``utils.reference_folder_validator``'s shared conflict
  rule, which both this module and the ``/reference-folders`` routes go
  through, says a reference folder may never equal, contain or sit inside
  ``image_root`` - which is the proof the two need to stay two commit modes,
  not one.
  ``local_import_pictures`` does the read this mode's own filesystem step
  (there is no already-shipped scan task for "index my own image_root in
  place"); ``apply_local_mapping`` then reuses the same entity-resolution code
  ``apply_mapping`` uses, via the shared ``_link_pictures`` helper, so the two
  modes cannot answer "who does this folder belong to" differently.

Once a mode's filesystem step has run, every newly-indexed picture is linked
to whichever accepted ancestor folder names it - a database row, never a
filesystem write.

An assignment names a folder, not a picture: two folders that resolve to the
same kind and the same name (a project called ``Mira`` appearing twice in the
tree, or a name the owner matched to an existing entity) become the *same*
row, exactly as `library_layout.folder_name` treats two on-disk spellings that
collapse to one path component as the same folder.
"""

from __future__ import annotations

import concurrent.futures
import io
import json
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

from PIL import Image
from fastapi import HTTPException
from sqlalchemy import func
from sqlmodel import Session, select

from pixlstash.database import DBPriority
from pixlstash.db_models.character import Character
from pixlstash.db_models.face import Face
from pixlstash.db_models.folder_mapping_commit import (
    FolderMappingCommit,
    STATE_DEFERRED,
    STATE_DONE,
    STATE_PENDING,
    STATE_SUPERSEDED,
)
from pixlstash.db_models.picture import Picture
from pixlstash.db_models.picture_project import PictureProjectMember
from pixlstash.db_models.picture_set import PictureSet, PictureSetMember
from pixlstash.db_models.project import Project
from pixlstash.db_models.reference_folder import ReferenceFolder, ReferenceFolderStatus
from pixlstash.db_models.tag import Tag, TAG_SOURCE_HUMAN, is_tag_sentinel
from pixlstash.pixl_logging import get_logger
from pixlstash.services.library_settings_service import (
    caption_read_plan,
    seed_caption_suffixes,
)
from pixlstash.services.project_membership_service import (
    set_character_projects,
    set_picture_set_projects,
)
from pixlstash.services.set_lock_service import (
    drop_locked_set_ids,
    locked_picture_ids,
)
from pixlstash.services.tag_group_defaults import normalise_tag
from pixlstash.utils.service.label_ledger import POS, record_human_labels
from pixlstash.utils.service.smart_score_invalidation import (
    invalidate_on_anomaly_change,
)
from pixlstash.utils.caption_file_utils import (
    SIDECAR_TYPE_DESCRIPTION,
    SIDECAR_TYPE_TAGS,
    attach_sidecars,
    is_safe_sidecar_suffix,
)
from pixlstash.utils.sql_chunking import chunked
from pixlstash.utils.image_processing.image_utils import ImageUtils
from pixlstash.utils.image_processing.video_utils import VideoUtils
from pixlstash.utils.library_layout import Facet
from pixlstash.utils.media_files import (
    LIBRARY_OWN_FOLDERS,
    is_cached_render,
    is_hidden_entry,
    is_supported_media_file,
    library_data_folders,
    walk_storable,
)
from pixlstash.utils.library_roots import (
    holding_folder_overlap_lock,
    refuse_overlapping_folder,
)
from pixlstash.utils.path_utils import path_is_within
from pixlstash.utils.reference_folder_validator import (
    canonical_path,
    validate_reference_folder_accessible,
    validate_reference_folder_conflicts,
    resolve_and_validate_folder_path,
)

logger = get_logger(__name__)

#: `local_import`'s own "hash + thumbnail many files" step - mirrors
#: `ReferenceFolderScanTask`'s `_BUILD_CHUNK_SIZE` / `_MAX_BUILD_WORKERS`,
#: the established shape for this exact piece of work, rather than a new one.
_BUILD_CHUNK_SIZE = 128
_MAX_BUILD_WORKERS = 8

#: How long the commit waits for the reference folder's first scan pass
#: before giving up. The release plan measured 28,412 files well inside this;
#: a scan that is still not done past it means something is actually stuck,
#: and the commit should fail rather than hang the screen forever.
INDEX_TIMEOUT_S = 30 * 60.0
_POLL_INTERVAL_S = 0.25

#: The facets a folder can be accepted as, plus "tag" which is a `Facet` value
#: too - every accepted `kind` the mapping screen sends is one of these.
_ACCEPTED_KINDS = frozenset(f.value for f in Facet)

#: What the owner can say a caption pattern is. ``ignore`` is an answer, not
#: the absence of one: an ignored ``.txt`` is never read, while a commit that
#: carries no answer at all probes the known conventions.
CAPTION_IGNORE = "ignore"
CAPTION_KINDS = frozenset({SIDECAR_TYPE_TAGS, SIDECAR_TYPE_DESCRIPTION, CAPTION_IGNORE})


class CommitError(Exception):
    """A refusal the route turns into an HTTP error."""


class CommitStopped(Exception):
    """The owner stopped a running commit; not a failure.

    Carries which stop it was, because the two settle the durable record
    differently: an abort abandons it, "organise later" finishes the indexing
    and records that the mapping was deliberately left undone.
    """

    def __init__(self, state: str):
        super().__init__(state)
        self.state = state


@dataclass(frozen=True)
class Assignment:
    """One accepted folder from the mapping screen.

    Attributes:
        relative_path: POSIX-separated, relative to the scanned root - the
            same handle the read's folder rows carry. ``""`` addresses the
            root folder itself.
        kind: One of `Facet`'s values (``project``, ``person``, ``set``,
            ``tag``). Rows the owner left as "just a folder" or undecided are
            not sent at all - there is nothing here for them to do.
        match_id: The existing entity to attach to, when the owner accepted a
            `name_match` (or picked one from `candidates` themselves) rather
            than starting a new one. ``None`` means "create one named after
            this folder." Meaningless for ``tag``: a tag is a string on a
            picture, not a row with an id of its own.
    """

    relative_path: str
    kind: str
    match_id: Optional[int] = None

    def as_dict(self) -> dict:
        """The wire form `parse_assignments` reads back, for the durable record."""
        return {
            "relative_path": self.relative_path,
            "kind": self.kind,
            "match_id": self.match_id,
        }


@dataclass(frozen=True)
class CaptionPattern:
    """The owner's answer for one caption-file pattern the read found.

    Attributes:
        suffix: What follows the picture's stem (``_tags.txt``, ``.caption``,
            ``.jpg.txt``), as the read reported it.
        kind: ``tags``, ``description`` or ``ignore``.
    """

    suffix: str
    kind: str

    def as_dict(self) -> dict:
        return {"suffix": self.suffix, "kind": self.kind}


def parse_captions(raw) -> Optional[list[CaptionPattern]]:
    """Validate the wire form of ``captions`` into `CaptionPattern` rows.

    ``None`` in, ``None`` out: no answer, and the import probes the known
    conventions. ``[]`` is an answer of nothing and reads no caption file.

    Raises:
        CommitError: A row is malformed, names an unknown kind, or carries a
            suffix that is not a bare filename fragment, the rule the
            reference-folder API enforces because the suffix is appended to
            a picture path to find the file to read.
    """
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise CommitError("captions must be a list")
    parsed: list[CaptionPattern] = []
    seen: set[str] = set()
    for index, row in enumerate(raw):
        if not isinstance(row, dict):
            raise CommitError(f"captions[{index}] must be an object")
        suffix, kind = row.get("suffix"), row.get("kind")
        if not isinstance(suffix, str) or not is_safe_sidecar_suffix(suffix):
            raise CommitError(
                f"captions[{index}].suffix must be a bare filename fragment"
            )
        if suffix.lower() in seen:
            raise CommitError(f"captions[{index}] repeats suffix {suffix!r}")
        if kind not in CAPTION_KINDS:
            raise CommitError(
                f"captions[{index}].kind must be one of {sorted(CAPTION_KINDS)}, got {kind!r}"
            )
        seen.add(suffix.lower())
        parsed.append(CaptionPattern(suffix, kind))
    return parsed


def caption_suffixes(captions) -> tuple[Optional[list[str]], Optional[list[str]]]:
    """``(tags_suffixes, description_suffixes)`` for `attach_sidecars`.

    ``(None, None)`` for no answer, which probes the known conventions. An
    empty answer gives ``([], [])``: read nothing. The order is the read's,
    most files first, so where two confirmed suffixes both sit beside one
    picture the library's main convention is the one read.
    """
    if captions is None:
        return None, None
    return (
        [c.suffix for c in captions if c.kind == SIDECAR_TYPE_TAGS],
        [c.suffix for c in captions if c.kind == SIDECAR_TYPE_DESCRIPTION],
    )


@dataclass
class CommitResult:
    #: ``None`` for a `local_import` commit - there is no reference folder;
    #: the pictures are managed ones, indexed directly under `image_root`.
    reference_folder_id: Optional[int] = None
    pictures_indexed: int = 0
    projects_created: int = 0
    projects_matched: int = 0
    people_created: int = 0
    people_matched: int = 0
    sets_created: int = 0
    sets_matched: int = 0
    tags_created: int = 0
    #: Existing sets a folder was matched to that are locked, so none of the
    #: folder's pictures were filed into them.
    skipped_locked_set_ids: list[int] = field(default_factory=list)

    def as_dict(self) -> dict:
        return dict(self.__dict__)


def parse_assignments(raw: list) -> list[Assignment]:
    """Validate the wire form of ``assignments`` into `Assignment` rows.

    Raises:
        CommitError: A row is malformed, or names a kind the read never
            proposes and the layout would not accept - "folder" included,
            since a row with nothing to do is simply absent from the list.
    """
    parsed: list[Assignment] = []
    seen: set[str] = set()
    for index, row in enumerate(raw or []):
        if not isinstance(row, dict):
            raise CommitError(f"assignments[{index}] must be an object")
        relative_path = row.get("relative_path")
        kind = row.get("kind")
        if not isinstance(relative_path, str):
            raise CommitError(f"assignments[{index}].relative_path must be a string")
        # Normalised exactly as the read's own `rel_path` is built: POSIX
        # separators, no leading/trailing slash, "" for the root.
        relative_path = relative_path.strip("/")
        if relative_path in seen:
            raise CommitError(f"assignments[{index}] repeats folder {relative_path!r}")
        if kind not in _ACCEPTED_KINDS:
            raise CommitError(
                f"assignments[{index}].kind must be one of "
                f"{sorted(_ACCEPTED_KINDS)}, got {kind!r}"
            )
        match_id = row.get("match_id")
        if match_id is not None:
            try:
                match_id = int(match_id)
            except (TypeError, ValueError):
                raise CommitError(
                    f"assignments[{index}].match_id must be an integer"
                ) from None
        seen.add(relative_path)
        parsed.append(Assignment(relative_path, kind, match_id))
    return parsed


def record_pending_commit(
    server,
    *,
    task_id: str,
    root_path: str,
    mode: str,
    label: Optional[str],
    expected_pictures: int,
    assignments: list[Assignment],
    captions: Optional[list[CaptionPattern]] = None,
) -> None:
    """Write the accepted mapping down before the commit thread starts.

    Before, deliberately. A record written afterwards would not exist for the
    window this whole mechanism is about - the crash that lands between "the
    owner pressed the button" and "the pictures are organised".

    Accepting a mapping also **supersedes** every older pending one: the newest
    record is the only resumable one. A failed commit deliberately leaves its
    record pending while clearing the in-memory slot, so a second mapping can
    legitimately be accepted over an unfinished first - and without this the
    older row survives its successor and is resumed at the next start-up,
    re-applying folders the owner has already replaced.
    """

    def write(session: Session) -> None:
        for stale in session.exec(
            select(FolderMappingCommit).where(
                FolderMappingCommit.state == STATE_PENDING
            )
        ).all():
            logger.info(
                "Folder-mapping commit %s superseded by the newly accepted %s; "
                "it will not be resumed.",
                stale.task_id,
                task_id,
            )
            stale.state = STATE_SUPERSEDED
            stale.updated_at = datetime.now(timezone.utc)
            session.add(stale)
        session.add(
            FolderMappingCommit(
                task_id=task_id,
                root_path=root_path,
                mode=mode,
                label=label,
                expected_pictures=expected_pictures,
                assignments=json.dumps([a.as_dict() for a in assignments]),
                # "null", not "[]": no answer probes, an empty answer reads
                # nothing, and a resume has to tell them apart.
                captions=json.dumps(
                    None if captions is None else [c.as_dict() for c in captions]
                ),
                stage="registering",
                state=STATE_PENDING,
            )
        )
        session.commit()

    server.vault.db.run_task(write, priority=DBPriority.IMMEDIATE)


def pending_commit(server) -> Optional[dict]:
    """The one unfinished commit for this library, or None.

    Returns the recorded arguments in the shape `_run_commit` takes, with
    ``assignments`` already parsed back into `Assignment` rows.

    Newest first, though `record_pending_commit` supersedes the older ones as
    it writes: the ordering is what makes a row left pending by a version
    without that rule resolve to the owner's latest intent rather than their
    oldest.
    """

    def read(session: Session) -> Optional[dict]:
        row = session.exec(
            select(FolderMappingCommit)
            .where(FolderMappingCommit.state == STATE_PENDING)
            .order_by(FolderMappingCommit.id.desc())
            .limit(1)
        ).first()
        if row is None:
            return None
        return {
            "task_id": row.task_id,
            "root_path": row.root_path,
            "mode": row.mode,
            "label": row.label,
            "expected_pictures": row.expected_pictures,
            "assignments": row.assignments,
            "captions": row.captions,
            "stage": row.stage,
        }

    record = server.vault.db.run_immediate_read_task(read)
    if record is None:
        return None
    try:
        record["assignments"] = parse_assignments(json.loads(record["assignments"]))
        record["captions"] = parse_captions(json.loads(record["captions"]))
    except (ValueError, CommitError) as exc:
        # Unreadable is not resumable, and a start-up that raises here would
        # be a library that cannot open at all. Say so and leave the row for
        # a person; the pictures already indexed are unaffected.
        logger.error(
            "Cannot resume the folder-mapping commit %s: its recorded "
            "assignments or captions are unreadable (%s). Nothing was changed.",
            record["task_id"],
            exc,
        )
        return None
    return record


def root_import_answered(session: Session) -> bool:
    """Whether the library root may be indexed by the root scan yet.

    An empty library over a folder that holds pictures is one whose owner has
    not been asked what those pictures are: the app asks when it loads (the
    first-run import offer). The boot-time root scan used to answer first, so
    a small library was indexed, tags and all, before the screen came up and
    the questions never appeared. The scan waits for the answer.

    The newest ``local_import`` record decides. ``done`` or ``deferred``
    ("organise later": index everything, map nothing) is an answer.
    ``pending`` is the commit still running and holds the scan off so the
    two do not build rows for the same files. ``abandoned`` and
    ``superseded`` are no answer, so the empty library keeps waiting for the
    offer; a library that already holds pictures is scanned as before, or an
    aborted import would switch its rescan off for good.

    Both facts come from one statement so they describe one snapshot: this
    read runs outside the writer queue.
    """
    newest = (
        select(FolderMappingCommit.state)
        .where(FolderMappingCommit.mode == "local_import")
        .order_by(FolderMappingCommit.id.desc())
        .limit(1)
        .scalar_subquery()
    )
    newest_state, has_picture = session.exec(
        select(newest, select(Picture.id).exists())
    ).one()
    if newest_state == STATE_PENDING:
        return False
    return newest_state in (STATE_DONE, STATE_DEFERRED) or has_picture


def settle_pending_commit(server, task_id: str, state: str) -> None:
    """Mark a recorded commit finished, abandoned or deferred, out of band.

    The success path does NOT come through here: it settles inside the
    assigning transaction (`_settle_in_session`) so that a crash between the
    two can never leave a committed mapping still marked pending, which would
    make the next start-up apply it a second time and duplicate every entity
    it created.
    """

    def write(session: Session) -> None:
        _settle_in_session(session, task_id, state)
        session.commit()

    server.vault.db.run_task(write, priority=DBPriority.IMMEDIATE)


def _settle_in_session(session: Session, task_id: str, state: str) -> None:
    """Settle the record on an open session, without committing it."""
    row = session.exec(
        select(FolderMappingCommit).where(FolderMappingCommit.task_id == task_id)
    ).first()
    if row is None:
        return
    row.state = state
    row.updated_at = datetime.now(timezone.utc)
    session.add(row)


def record_commit_stage(server, task_id: str, stage: str) -> None:
    """Note which phase a commit reached, for the record's own readability."""

    def write(session: Session) -> None:
        row = session.exec(
            select(FolderMappingCommit).where(FolderMappingCommit.task_id == task_id)
        ).first()
        if row is None or row.state != STATE_PENDING:
            return
        row.stage = stage
        row.updated_at = datetime.now(timezone.utc)
        session.add(row)
        session.commit()

    server.vault.db.run_task(write, priority=DBPriority.IMMEDIATE)


def _ancestors(relative_path: str) -> list[str]:
    """Nearest-first ancestor chain of *relative_path*, root last as ``""``."""
    if not relative_path:
        return [""]
    parts = relative_path.split("/")
    return ["/".join(parts[:i]) for i in range(len(parts), 0, -1)] + [""]


def _resolve_folder(
    folder_relative_path: str, by_path: dict[str, Assignment]
) -> tuple[
    Optional[Assignment], Optional[Assignment], Optional[Assignment], list[Assignment]
]:
    """Return the (project, person, set) ancestor and every tag ancestor.

    The nearest accepted ancestor of each exclusive kind wins - a folder is
    filed under the *closest* Project or Person or Set above it, mirroring
    ``library_layout``'s first-match-wins segments. Tags are not exclusive:
    every accepted Tag ancestor along the path applies, because a picture can
    carry more than one label at once.
    """
    project = person = set_ = None
    tags: list[Assignment] = []
    for ancestor in _ancestors(folder_relative_path):
        assignment = by_path.get(ancestor)
        if assignment is None:
            continue
        if assignment.kind == Facet.TAG.value:
            tags.append(assignment)
        elif assignment.kind == Facet.PROJECT.value and project is None:
            project = assignment
        elif assignment.kind == Facet.PERSON.value and person is None:
            person = assignment
        elif assignment.kind == Facet.SET.value and set_ is None:
            set_ = assignment
    return project, person, set_, tags


def _commit_owns_this_root(
    session: Session, task_id: Optional[str], root_path: str
) -> bool:
    """True when the pending record *task_id* already registered *root_path*.

    The one question that separates the two ways a fully-scanned reference
    folder can turn up under a commit's root:

    * a folder that was **already there** - an unrelated reference folder, or
      an earlier settled commit of this same path. Reusing it would apply this
      mapping to whatever happens to be indexed under it rather than to what
      the read found, so it is refused;
    * the row **this very commit** registered, whose scan then completed
      before the process died. The mapping provably did not run (assigning
      settles the record inside its own transaction, so a record still pending
      never got there), and finishing it is the entire purpose of the durable
      record - so the row is reused rather than refused.

    ``stage`` answers it without a column of its own: it leaves
    ``"registering"`` only once `register_reference_folder` has returned, so
    anything past that means the row at this root is this commit's own work.

    One earlier commit hands its row on: the newest one at this root, when
    the owner deferred it ("Organise later") after it registered. It applied
    none of its mapping, and "Finish organising…" is a new commit over the
    same folder. Removing or moving that folder withdraws the claim (see
    `withdraw_deferred_claims`), so a different folder added at the same path
    later is not adopted.
    """
    if not task_id:
        return False
    row = session.exec(
        select(FolderMappingCommit).where(FolderMappingCommit.task_id == task_id)
    ).first()
    # Both sides through `canonical_path`, the same spelling
    # `validate_reference_folder_conflicts` compares by. Comparing a
    # merely-normalised record path would make a resumed commit under a
    # symlinked root - or, on Windows, one whose root is spelled in another
    # case - fail to recognise its own row and refuse to finish.
    root = canonical_path(root_path)
    if (
        row is None
        or row.state != STATE_PENDING
        or canonical_path(row.root_path) != root
    ):
        return False
    if row.stage != "registering":
        return True
    earlier = session.exec(
        select(FolderMappingCommit)
        .where(
            FolderMappingCommit.mode == "reference",
            FolderMappingCommit.id < row.id,
        )
        .order_by(FolderMappingCommit.id.desc())
    ).all()
    previous = next((r for r in earlier if canonical_path(r.root_path) == root), None)
    return (
        previous is not None
        and previous.state == STATE_DEFERRED
        and previous.stage != "registering"
    )


def withdraw_deferred_claims(session: Session, folder_path: str) -> int:
    """Stop an "Organise later" record at *folder_path* from claiming a new row.

    `_commit_owns_this_root` lets "Finish organising…" adopt the reference
    folder a deferred commit registered. The record names a path, not a row,
    so once that folder is removed or moved away, a different folder later
    registered at the same path would match it too, and a mapping read for the
    old folder would be applied to the new one. Called in the same transaction
    that removes or moves the row: the deferred records at its old path are
    marked superseded, and a retry there is refused like any existing folder.

    Returns:
        How many records were withdrawn. The caller commits.
    """
    root = canonical_path(folder_path)
    withdrawn = 0
    for record in session.exec(
        select(FolderMappingCommit).where(
            FolderMappingCommit.mode == "reference",
            FolderMappingCommit.state == STATE_DEFERRED,
        )
    ).all():
        if canonical_path(record.root_path) != root:
            continue
        record.state = STATE_SUPERSEDED
        record.updated_at = datetime.now(timezone.utc)
        session.add(record)
        withdrawn += 1
    if withdrawn:
        logger.info(
            "Withdrew %d deferred folder-mapping record(s) at %s: the reference "
            "folder they registered was removed or moved.",
            withdrawn,
            folder_path,
        )
    return withdrawn


@holding_folder_overlap_lock
def register_reference_folder(
    server,
    root_path: str,
    *,
    label: Optional[str] = None,
    task_id: Optional[str] = None,
) -> ReferenceFolder:
    """Register *root_path* for in-place indexing, or return it if it already is.

    Idempotent by path so a commit resumed after "Cancel and organise later"
    (or a retry of a stalled one) does not fight the row it made last time.
    Mirrors ``routes.reference_folders.create_reference_folder``'s essential
    shape; kept separate rather than sharing that closure because the two
    entry points start from different places (that route re-derives
    accessibility from a caller-supplied path; this one starts from a path a
    settled folder-structure read already walked). The conflict rule is *not*
    one of the differences - both go through
    `validate_reference_folder_conflicts`, or this path accepts a root that
    contains ``image_root`` or overlaps another registered folder.

    Args:
        task_id: The durable record this registration belongs to, when there is
            one. It is what lets a resumed commit adopt the row it registered
            itself - see `_commit_owns_this_root`.
    """
    # Resolved, not merely normalised, for the reason
    # `routes.reference_folders.create_reference_folder` gives where it does the
    # same: the row is what the scan walks, so storing a link's own name would
    # leave the row naming one directory and the scan walking another, and
    # repointing the link afterwards would move the folder somewhere no check
    # ever saw. It also makes this row comparable with the ones that route
    # writes - `validate_reference_folder_conflicts` resolves both sides now,
    # but a row stored under an alias would still read back wrong everywhere
    # else.
    root_path, error = resolve_and_validate_folder_path(root_path)
    if error:
        raise CommitError(error)
    # The rule the "add a reference folder" route also applies: no overlap with
    # another registered library or a watch folder, neither of which the
    # conflict check below knows about (#1223). Before the DB task, because it
    # reads the registry. `exclude` is this path itself: registering is
    # idempotent by path, so the row a resumed commit made last time is not a
    # conflict with itself - whether it may be *reused* is decided below.
    try:
        refuse_overlapping_folder(root_path, server, server.vault, exclude=root_path)
    except HTTPException as exc:
        raise CommitError(exc.detail) from exc
    image_root = os.path.normpath(getattr(server.vault, "image_root", "") or "")

    def fetch_or_create(session: Session) -> ReferenceFolder:
        existing = session.exec(
            select(ReferenceFolder).where(ReferenceFolder.folder == root_path)
        ).first()
        conflict = validate_reference_folder_conflicts(
            session,
            root_path,
            image_root,
            # Its own row is not a conflict with itself; whether that row may
            # be reused is the separate question decided just below.
            exclude_id=existing.id if existing is not None else None,
        )
        if conflict:
            raise CommitError(conflict)
        if existing is not None:
            if existing.last_scanned is not None and not _commit_owns_this_root(
                session, task_id, root_path
            ):
                raise CommitError(
                    f"{root_path} is already a reference folder. Remove it "
                    "first, or edit its mapping from the sidebar instead of "
                    "committing this read."
                )
            # Either the first scan has not completed yet (a crash after
            # registering, nothing indexed a wait could miss), or this commit
            # registered the row itself and only the assigning step is left.
            return existing
        access_error = validate_reference_folder_accessible(root_path)
        status = (
            ReferenceFolderStatus.ACTIVE
            if access_error is None
            else ReferenceFolderStatus.MOUNT_ERROR
        )
        rf = ReferenceFolder(
            folder=root_path,
            label=label or os.path.basename(root_path) or root_path,
            status=status,
            pending_reimport=True,
        )
        session.add(rf)
        session.commit()
        session.refresh(rf)
        return rf

    rf = server.vault.db.run_task(fetch_or_create, priority=DBPriority.IMMEDIATE)
    if rf.status == ReferenceFolderStatus.ACTIVE:
        server.vault.watch_reference_folder(rf.id, rf.folder)
    return rf


def library_own_folders(image_root: str) -> set[str]:
    """Realpaths of the folders under *image_root* that no walk may index."""
    return {
        os.path.realpath(path)
        for path in (
            *(os.path.join(image_root, name) for name in LIBRARY_OWN_FOLDERS),
            *library_data_folders(image_root),
        )
    }


def validate_local_import_root(server, root_path: str) -> None:
    """Refuse a `local_import` commit whose root is not the library's own tree.

    `local_import` turns pictures already on disk into ordinary MANAGED
    pictures - the mirror image of `register_reference_folder`, which
    `validate_reference_folder_conflicts` refuses for exactly this path (a
    reference folder may never equal, contain or sit inside `image_root`).
    This is the same rule read the other way: a folder
    outside `image_root` must never be walked by `local_import`, only ever
    registered as a reference folder.

    Raises:
        CommitError: *root_path* is not `image_root` itself or a folder
            inside it.
    """
    image_root = os.path.normpath(getattr(server.vault, "image_root", "") or "")
    root_path = os.path.normpath(root_path)
    if not image_root or not path_is_within(root_path, image_root):
        raise CommitError(
            f"{root_path} is not this library's own folder ({image_root or 'unset'}) "
            "or inside it - local_import only applies to pictures the library "
            "already owns."
        )


def _build_managed_picture(
    abs_path: str,
    relative_path: str,
    image_root: str,
    tags_suffixes: Optional[list[str]] = None,
    description_suffixes: Optional[list[str]] = None,
) -> Picture:
    """Build a managed Picture for a file already sitting under *image_root*.

    Mirrors ``ReferenceFolderScanTask._build_picture`` - same hash, metadata
    and thumbnail steps - with the two differences that matter for a MANAGED
    picture: ``file_path`` is stored RELATIVE (to *image_root*) rather than
    absolute, and no ``reference_folder_id`` is set. No bytes are written or
    moved for the picture itself; only the thumbnail is generated, exactly as
    the reference-folder path does - the source file already lives where it
    is going to stay.

    *tags_suffixes* / *description_suffixes* are `caption_suffixes`' answer
    for the whole import, resolved once by the caller.
    """
    pixel_sha = ImageUtils.calculate_hash_from_file_path(abs_path)
    is_video = VideoUtils.is_video_file(abs_path)
    if is_video:
        created_at = VideoUtils.extract_created_at_from_file(
            abs_path
        ) or datetime.fromtimestamp(os.path.getmtime(abs_path), tz=timezone.utc)
    else:
        with open(abs_path, "rb") as fh:
            image_bytes = fh.read()
        created_at = ImageUtils.extract_created_at_from_metadata(
            image_bytes, fallback_file_path=abs_path
        )

    width = height = None
    img_format = None
    thumbnail_bytes = None
    thumb_cols: dict = {}
    # A video is not PIL's to open; MissingThumbnailFinder renders its frame
    # later. Trying anyway logged a WARNING per clip that read as a failure.
    if not is_video:
        try:
            with Image.open(io.BytesIO(image_bytes)) as img:
                img_format = img.format or "PNG"
                width, height = img.size
                rendered = ImageUtils.render_thumbnail(img)
                if rendered is not None:
                    thumbnail_bytes, bmp_w, bmp_h, crop = rendered
                    thumb_cols = {
                        "thumbnail_width": bmp_w,
                        "thumbnail_height": bmp_h,
                        "square_crop_x": crop["x"],
                        "square_crop_y": crop["y"],
                        "square_crop_side": crop["side"],
                    }
        except Exception as exc:
            # Not fatal: a corrupt image just means no thumbnail yet. Same
            # swallow reference_folder_scan_task makes - the Picture row is
            # still built and MissingThumbnailFinder can retry later.
            logger.warning(
                "Local import: could not decode %s for a thumbnail (%s: %s); "
                "the picture is indexed without one for now.",
                abs_path,
                type(exc).__name__,
                exc,
            )
    else:
        img_format = os.path.splitext(abs_path)[1].lstrip(".").upper()

    if thumbnail_bytes:
        ImageUtils.write_thumbnail_bytes(image_root, relative_path, thumbnail_bytes)

    pic = Picture(
        file_path=relative_path,
        pixel_sha=pixel_sha,
        format=img_format,
        width=width,
        height=height,
        size_bytes=os.path.getsize(abs_path),
        imported_at=datetime.now(timezone.utc),
        original_file_name=os.path.basename(abs_path),
        is_video=is_video,
        **thumb_cols,
    )
    if created_at:
        pic.created_at = created_at
    # A caption file the owner already has beside the picture beats the
    # tagger's guess: the same read the reference-folder scan does, at the
    # suffixes the owner confirmed (or the known conventions, unanswered).
    attach_sidecars(pic, abs_path, image_root, tags_suffixes, description_suffixes)
    return pic


def local_import_pictures(
    server,
    root_path: str,
    *,
    expected_pictures: int,
    on_progress=None,
    should_stop=None,
    captions: Optional[list[CaptionPattern]] = None,
) -> list[int]:
    """Import every supported file under *root_path* as a managed Picture.

    The `local_import` counterpart to `register_reference_folder` +
    `ReferenceFolderScanTask`'s scan pass: there is no already-shipped task
    for "index my own `image_root` in place", so this module does that one
    filesystem read itself.

    Idempotent by `file_path`, the same spirit as `register_reference_folder`
    checking for a row that already exists before creating one: a file
    already indexed (an overlapping earlier `local_import`, or an ordinary
    import that landed here independently) is reused by id, never
    reimported as a second row.

    Args:
        expected_pictures: The read's own count, shown as the progress total.
        on_progress: ``(processed, total) -> None``, called as files are
            resolved - both the already-indexed ones (counted immediately)
            and the newly-built ones (counted as each chunk commits).
        should_stop: ``() -> str | None``, checked at each chunk boundary. A
            returned state aborts the walk by raising `CommitStopped`.
            Checked *between* chunks and never inside one, so a stop can never
            tear a half-written chunk: every picture already inserted is
            complete and stays indexed.
        captions: The owner's answers to the read's caption patterns, read
            into tags and descriptions as each picture is built. ``None`` is
            no answer: the library's own caption switches decide
            (`CaptionReadPlan`), so with them off no file is read. ``[]`` is
            an answer of nothing and reads no file.

    Returns:
        Every matching file's Picture id, existing and newly-created alike.

    Raises:
        CommitStopped: The owner stopped it. Whatever was indexed remains.
    """
    image_root = os.path.normpath(server.vault.image_root)

    # Prune dot-folders exactly as the Phase 2 read does (`folder_structure_
    # service.py`): a vault's own caches - `.pixlstash-thumbnails/`, the
    # older `.ref_thumbs/` - sit *inside* image_root, and root_path is
    # commonly image_root itself. Without this prune, local_import would
    # re-import every thumbnail in there as if it were a picture of its own
    # (`.webp` is a supported extension).
    own = library_own_folders(image_root)
    file_paths: list[str] = []
    for dirpath, dirnames, filenames in walk_storable(root_path):
        dirnames[:] = [
            name
            for name in dirnames
            if not is_hidden_entry(name)
            and os.path.realpath(os.path.join(dirpath, name)) not in own
        ]
        for name in filenames:
            path = os.path.join(dirpath, name)
            # root_path is always in the library's own folder, where the
            # picture route caches its renders beside the pictures.
            if (
                not is_hidden_entry(name)
                and is_supported_media_file(name)
                and not is_cached_render(path)
            ):
                file_paths.append(path)
    rel_by_abs = {
        path: os.path.relpath(path, image_root).replace(os.sep, "/")
        for path in file_paths
    }
    total = expected_pictures or len(file_paths)

    def load_existing(session: Session) -> dict[str, int]:
        # Chunked: this list is every supported file in the import, so an
        # unchunked IN crosses SQLite's bound-parameter cap on any real library
        # and fails the whole commit at execution time.
        found: dict[str, int] = {}
        for chunk in chunked(list(rel_by_abs.values())):
            found.update(
                session.exec(
                    select(Picture.file_path, Picture.id).where(
                        Picture.file_path.in_(list(chunk))
                    )
                ).all()
            )
        return found

    existing_by_rel = server.vault.db.run_immediate_read_task(load_existing)

    picture_ids: list[int] = list(existing_by_rel.values())
    to_build = [path for path in file_paths if rel_by_abs[path] not in existing_by_rel]
    processed = len(picture_ids)
    if on_progress is not None:
        on_progress(processed, total)

    # One answer for the whole import, resolved once rather than per picture.
    # No answer from the owner leaves it to the library's switches; whether
    # the tagger also runs on a captioned picture is the library's either way.
    plan = caption_read_plan(server.vault.db)
    if captions is None:
        tags_suffixes = plan.tags_suffixes
        description_suffixes = plan.description_suffixes
    else:
        tags_suffixes, description_suffixes = caption_suffixes(captions)

    def _build(abs_path: str) -> Optional[Picture]:
        try:
            return _build_managed_picture(
                abs_path,
                rel_by_abs[abs_path],
                image_root,
                tags_suffixes,
                description_suffixes,
            )
        except Exception as exc:
            logger.warning(
                "Local import: failed to build picture for %s: %s", abs_path, exc
            )
            return None

    pass_started = time.monotonic()
    build_s = 0.0
    insert_s = 0.0
    for start in range(0, len(to_build), _BUILD_CHUNK_SIZE):
        stopped = should_stop() if should_stop is not None else None
        if stopped:
            logger.info(
                "Local import stopped by the owner (%s) after %d of %d picture(s); "
                "what is indexed stays indexed",
                stopped,
                processed,
                total,
            )
            raise CommitStopped(stopped)
        chunk = to_build[start : start + _BUILD_CHUNK_SIZE]
        max_workers = min(_MAX_BUILD_WORKERS, max(1, len(chunk)))
        chunk_started = time.monotonic()
        if max_workers <= 1:
            built = [pic for pic in (_build(path) for path in chunk) if pic is not None]
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as ex:
                built = [pic for pic in ex.map(_build, chunk) if pic is not None]
        build_s += time.monotonic() - chunk_started

        def insert(session: Session, built=built) -> list[int]:
            # Re-check inside the write transaction: the library-root scan
            # walks the same tree and `load_existing` above ran before it
            # inserted. A row that landed meanwhile is reused, not duplicated,
            # and its id still gets this commit's assignments.
            taken = dict(
                session.exec(
                    select(Picture.file_path, Picture.id).where(
                        Picture.file_path.in_([p.file_path for p in built])
                    )
                ).all()
            )
            if taken:
                logger.info(
                    "Local import: %d file(s) were indexed by the root scan "
                    "while this commit built them; reusing those rows.",
                    len(taken),
                )
                built = [p for p in built if p.file_path not in taken]
            session.add_all(built)
            # Flush, not commit: the picture rows and their tag rows land in
            # one transaction, since a resume reuses any picture already
            # indexed and would never read its sidecar again.
            session.flush()
            # Sidecar tags land as real tags; a picture without any waits for
            # the tagger under the sentinel, as the scan's `_insert_pictures`
            # does, and so does a captioned one when the library says so.
            for pic in built:
                session.add_all(
                    plan.tag_rows(pic.id, getattr(pic, "_sidecar_tags", None))
                )
            session.commit()
            return [pic.id for pic in built] + list(taken.values())

        insert_started = time.monotonic()
        picture_ids.extend(
            server.vault.db.run_task(insert, priority=DBPriority.IMMEDIATE)
        )
        insert_s += time.monotonic() - insert_started
        # The rows are visible to every finder now, but the WorkPlanner only
        # sweeps on a wake or when its backoff (up to MAX_INTERVAL_S) expires,
        # and an idle library has it parked at the maximum. Poke it per chunk
        # so faces, quality and the rest start on the first 128 pictures
        # rather than on the commit's end-of-run notify.
        server.vault.wake()
        processed += len(chunk)
        if on_progress is not None:
            on_progress(processed, total)

    # A confirmed convention is the owner saying the folder stores its captions
    # there: it becomes the root's own suffix and sync of that kind goes on, so
    # edits reach the files and the files reach the pictures without a second
    # setting to find. Settings can turn it off again. The rescan reads the
    # owner's files in before any write-back could replace one.
    if seed_caption_suffixes(
        server.vault.db,
        next(iter(tags_suffixes or ()), None),
        next(iter(description_suffixes or ()), None),
    ):
        server.vault.rescan_library_root()

    # The split that says where an import's time went: `build_s` is decode +
    # thumbnail + hash on the build pool (CPU and disk, contended by the
    # workers' preload pools), `insert_s` is the wait for the single DB writer
    # (contended by the workers' own write transactions). Same spirit as the
    # planner's [PIPELINE_PASS] line, and meant to be read next to it.
    wall_s = time.monotonic() - pass_started
    built_count = len(to_build)
    logger.info(
        "[IMPORT_PASS] pictures=%d reused=%d wall_s=%.1f img_per_s=%.1f "
        "build_s=%.1f insert_s=%.1f",
        built_count,
        len(file_paths) - built_count,
        wall_s,
        built_count / wall_s if wall_s > 0 else 0.0,
        build_s,
        insert_s,
    )

    return picture_ids


def wait_for_first_scan(
    server,
    reference_folder_id: int,
    *,
    expected_pictures: int,
    on_progress=None,
    should_stop=None,
    timeout_s: float = INDEX_TIMEOUT_S,
) -> None:
    """Block until the reference folder's first scan pass has completed.

    Args:
        expected_pictures: The read's own count, shown as the progress total
            while the scan is still running.
        on_progress: ``(processed, total) -> None``, called as pictures land.

    Raises:
        CommitError: The scan did not finish inside *timeout_s*, or the
            reference folder failed to mount.
        CommitStopped: The owner stopped waiting. Only the *wait* stops - the
            scan is an ordinary background task and carries on to the end,
            which is exactly what "organise later" is asking for.
    """

    def read_state(session: Session):
        rf = session.get(ReferenceFolder, reference_folder_id)
        if rf is None:
            return None, 0
        count = session.exec(
            select(Picture.id).where(Picture.reference_folder_id == reference_folder_id)
        ).all()
        return rf, len(count)

    deadline = time.monotonic() + timeout_s
    while True:
        stopped = should_stop() if should_stop is not None else None
        if stopped:
            logger.info(
                "Waiting on the first scan of reference folder %d stopped by the "
                "owner (%s); the scan itself continues",
                reference_folder_id,
                stopped,
            )
            raise CommitStopped(stopped)
        rf, indexed = server.vault.db.run_immediate_read_task(read_state)
        if rf is None:
            raise CommitError("The reference folder disappeared mid-scan.")
        if rf.status == ReferenceFolderStatus.MOUNT_ERROR:
            raise CommitError(f"{rf.folder} could not be mounted for scanning.")
        if on_progress is not None:
            on_progress(indexed, max(expected_pictures, indexed))
        if rf.last_scanned is not None:
            return
        if time.monotonic() >= deadline:
            raise CommitError(
                f"The initial scan of {rf.folder} did not finish within "
                f"{int(timeout_s)}s."
            )
        time.sleep(_POLL_INTERVAL_S)


def _link_pictures(
    session: Session,
    pictures: list[Picture],
    assignments: list[Assignment],
    root_path: str,
    image_root: str,
    result: CommitResult,
) -> None:
    """Create the accepted entities and link *pictures* to them.

    Shared by `apply_mapping` (a reference folder's indexed set, absolute
    `file_path`) and `apply_local_mapping` (`local_import_pictures`'s managed
    pictures, `file_path` relative to *image_root*) - the one place the
    Facet-handling (create-or-match project/person/set, nearest-ancestor-wins,
    every Tag ancestor) is written, so the two commit modes cannot answer "who
    does this folder belong to" differently.
    `ImageUtils.resolve_picture_path` normalises either `file_path` shape to
    an absolute path before the folder grouping below, which is the only
    place the two callers' pictures actually differ.
    """
    by_path = {a.relative_path: a for a in assignments}

    # `apply_local_mapping` is handed pictures that may already have been
    # indexed before the wizard ran, so some can sit in a locked set. Skip
    # those rather than failing the whole commit - the rest of the library
    # still gets filed. (`apply_mapping`'s pictures are new, so it is a no-op
    # there.)
    frozen = locked_picture_ids(session, [p.id for p in pictures if p.id is not None])
    if frozen:
        logger.info(
            "Folder-mapping commit skipping %d picture(s) frozen by a locked set",
            len(frozen),
        )
        pictures = [p for p in pictures if p.id not in frozen]

    # Group by containing folder first: every picture in the same folder
    # resolves to the same (project, person, set, tags), so the ancestor
    # walk runs once per folder rather than once per picture.
    by_folder: dict[str, list[Picture]] = {}
    for pic in pictures:
        absolute = ImageUtils.resolve_picture_path(image_root, pic.file_path) or ""
        folder_abs = os.path.dirname(absolute)
        rel = os.path.relpath(folder_abs, root_path).replace(os.sep, "/")
        rel = "" if rel == "." else rel
        by_folder.setdefault(rel, []).append(pic)

    def _free_name(model, name: str, project_id: Optional[int] = None) -> str:
        """A name no existing row already holds, in the scope its index covers.

        ``Project.name`` is unique case-insensitively across the library;
        ``Character`` and ``PictureSet`` are unique per ``(project_id,
        lower(name))``. Creating a second row with a taken name raises
        ``IntegrityError``, which is neither ``CommitError`` nor
        ``CommitStopped`` - so the route leaves the durable record *pending*,
        every start-up resumes it, re-walks and re-hashes the whole root, and
        fails the same way for ever.

        The owner asked for a new one, so the answer is a new one under a free
        name rather than silently reusing the row they declined to match. The
        suffix is the shape migrations 0010-0012 already use for exactly this
        collision.
        """
        taken = select(model).where(func.lower(model.name) == name.lower())
        if project_id is not None and model is not Project:
            taken = taken.where(model.project_id == project_id)
        if session.exec(taken).first() is None:
            return name
        counter = 2
        while True:
            candidate = f"{name} ({counter})"
            probe = select(model).where(func.lower(model.name) == candidate.lower())
            if project_id is not None and model is not Project:
                probe = probe.where(model.project_id == project_id)
            if session.exec(probe).first() is None:
                logger.info(
                    "Folder commit: %s %r already exists, creating %r instead.",
                    model.__name__,
                    name,
                    candidate,
                )
                return candidate
            counter += 1

    project_cache: dict[tuple[str, str], int] = {}
    character_cache: dict[tuple[str, str], int] = {}
    set_cache: dict[tuple[str, str], int] = {}

    def get_project(assignment: Assignment) -> int:
        name = os.path.basename(assignment.relative_path) or assignment.relative_path
        key = (
            ("id", str(assignment.match_id)) if assignment.match_id else ("name", name)
        )
        if key in project_cache:
            return project_cache[key]
        if assignment.match_id:
            project = session.get(Project, assignment.match_id)
            if project is None:
                raise CommitError(f"Project {assignment.match_id} not found")
            result.projects_matched += 1
        else:
            project = Project(name=_free_name(Project, name))
            session.add(project)
            session.flush()
            result.projects_created += 1
        project_cache[key] = project.id
        return project.id

    def get_character(assignment: Assignment, project_id: Optional[int]) -> int:
        name = os.path.basename(assignment.relative_path) or assignment.relative_path
        key = (
            ("id", str(assignment.match_id)) if assignment.match_id else ("name", name)
        )
        if key in character_cache:
            return character_cache[key]
        if assignment.match_id:
            character = session.get(Character, assignment.match_id)
            if character is None:
                raise CommitError(f"Person {assignment.match_id} not found")
            result.people_matched += 1
        else:
            character = Character(name=_free_name(Character, name, project_id))
            session.add(character)
            session.flush()
            if project_id is not None:
                set_character_projects(session, character, [project_id])
            result.people_created += 1
        character_cache[key] = character.id
        return character.id

    def get_set(assignment: Assignment, project_id: Optional[int]) -> int:
        name = os.path.basename(assignment.relative_path) or assignment.relative_path
        key = (
            ("id", str(assignment.match_id)) if assignment.match_id else ("name", name)
        )
        if key in set_cache:
            return set_cache[key]
        if assignment.match_id:
            picture_set = session.get(PictureSet, assignment.match_id)
            if picture_set is None:
                raise CommitError(f"Set {assignment.match_id} not found")
            result.sets_matched += 1
        else:
            picture_set = PictureSet(name=_free_name(PictureSet, name, project_id))
            session.add(picture_set)
            session.flush()
            if project_id is not None:
                set_picture_set_projects(session, picture_set, [project_id])
            result.sets_created += 1
        set_cache[key] = picture_set.id
        return picture_set.id

    # A second commit over a folder that already carries its assignments would
    # re-insert rows whose keys are already taken - PictureProjectMember and
    # PictureSetMember have composite primary keys and Tag a
    # (picture_id, tag) unique constraint - and that IntegrityError wedges the
    # durable record `pending` exactly as a taken name does: every start-up
    # resumes it, re-walks the whole root, and fails identically. Load what is
    # already there once and skip it.
    linked_ids = [pic.id for pic in pictures if pic.id is not None]
    existing_projects: set[tuple[int, int]] = set()
    existing_sets: set[tuple[int, int]] = set()
    # The spellings a picture already holds of each tag, by the tag's normal
    # form: a tag stored before folder tags were normalised keeps its spelling.
    stored_spellings: dict[tuple[int, str], set[str]] = {}
    for chunk in chunked(linked_ids):
        batch = list(chunk)
        existing_projects.update(
            (row.picture_id, row.project_id)
            for row in session.exec(
                select(PictureProjectMember).where(
                    PictureProjectMember.picture_id.in_(batch)
                )
            ).all()
        )
        existing_sets.update(
            (row.set_id, row.picture_id)
            for row in session.exec(
                select(PictureSetMember).where(PictureSetMember.picture_id.in_(batch))
            ).all()
        )
        for row in session.exec(select(Tag).where(Tag.picture_id.in_(batch))).all():
            if not is_tag_sentinel(row.tag):
                stored_spellings.setdefault(
                    (row.picture_id, normalise_tag(row.tag)), set()
                ).add(row.tag)

    tag_created: set[str] = set()

    # Resolve every folder first, then link. The order is what keeps the cost
    # of this step bounded: with the answers in hand the human-label ledger can
    # be written in one batched pass below rather than one round trip per
    # (picture, tag), which on a fresh import is one per picture.
    resolved: dict[str, tuple[Optional[int], Optional[int], Optional[int], list[str]]]
    resolved = {}
    for folder_relpath in by_folder:
        project_a, person_a, set_a, tag_as = _resolve_folder(folder_relpath, by_path)
        project_id = get_project(project_a) if project_a else None
        character_id = get_character(person_a, project_id) if person_a else None
        set_id = get_set(set_a, project_id) if set_a else None
        tag_names = []
        for tag_a in tag_as:
            # A folder name is typed by a person, so it gets the normal form a
            # typed tag gets: a macOS NFD "Café" is the same tag as an NFC one.
            tag_name = normalise_tag(
                os.path.basename(tag_a.relative_path) or tag_a.relative_path
            )
            if not tag_name:
                continue
            tag_names.append(tag_name)
            if tag_name not in tag_created:
                tag_created.add(tag_name)
                result.tags_created += 1
        resolved[folder_relpath] = (project_id, character_id, set_id, tag_names)
    # A folder matched to an existing set that is locked files into no set: a
    # locked set's membership cannot change.
    matched_set_ids = {
        set_id for _, _, set_id, _ in resolved.values() if set_id is not None
    }
    open_set_ids = set(
        drop_locked_set_ids(
            session, matched_set_ids, "file a folder's pictures into its set"
        )
    )
    result.skipped_locked_set_ids = sorted(matched_set_ids - open_set_ids)

    # The owner accepted these folders as tags, so every pair is a human POS and
    # belongs in the label ledger. Without it the tags do not survive: these
    # pictures still carry TAG_PENDING_SENTINEL, and when TagTask reaches one it
    # deletes every Tag row and rewrites the picture from
    # `model_tags | human_POS - human_NEG`. The general upsert, not
    # `record_human_label_if_relevant`: a folder tag is usually outside the
    # tagger's anomaly vocabulary, which is exactly the case that variant
    # declines to record. The label goes on the spelling the picture holds: the
    # tagger compares exact text, so a POS on any other spelling would add a
    # second tag, and would bring the tag back after its removal.
    record_human_labels(
        session,
        (
            (pic.id, spelling)
            for folder_relpath, (_, _, _, tag_names) in resolved.items()
            for tag_name in tag_names
            for pic in by_folder[folder_relpath]
            for spelling in stored_spellings.get((pic.id, tag_name), (tag_name,))
        ),
        POS,
    )

    for folder_relpath, folder_pictures in by_folder.items():
        project_id, character_id, set_id, tag_names = resolved[folder_relpath]
        for pic in folder_pictures:
            if project_id is not None:
                pic.project_id = project_id
                if (pic.id, project_id) not in existing_projects:
                    existing_projects.add((pic.id, project_id))
                    session.add(
                        PictureProjectMember(picture_id=pic.id, project_id=project_id)
                    )
            if character_id is not None:
                # Deferred, exactly as the character-assignment endpoint
                # defers when face extraction has not run yet for a
                # picture: FaceExtractionTask clears this and assigns the
                # best face once it has. A folder-derived person is not a
                # detection, so there is no face row to attach to yet.
                pic.pending_character_id = character_id
            if set_id in open_set_ids and (set_id, pic.id) not in existing_sets:
                existing_sets.add((set_id, pic.id))
                session.add(PictureSetMember(set_id=set_id, picture_id=pic.id))
            for tag_name in tag_names:
                # The ledger entry for this pair was written by the batched
                # pass above; this is only the Tag row itself.
                if (pic.id, tag_name) in stored_spellings:
                    continue
                stored_spellings[(pic.id, tag_name)] = {tag_name}
                session.add(
                    Tag(picture_id=pic.id, tag=tag_name, source=TAG_SOURCE_HUMAN)
                )
            session.add(pic)


def apply_mapping(
    server,
    reference_folder_id: int,
    assignments: list[Assignment],
    root_path: str,
    task_id: Optional[str] = None,
) -> CommitResult:
    """Create the accepted entities and link every indexed picture to them.

    Runs once the reference folder's first scan has completed, so every
    picture it will ever touch already has a `Picture.file_path`. Nothing here
    reads the filesystem again - folder membership is derived purely from that
    already-recorded path, which is what makes this step a pile of database
    writes and not a second walk.

    Args:
        task_id: The durable record to settle, in this same transaction. That
            is what makes the whole commit exactly-once: nothing here creates
            an entity twice, because a crash either rolls the entities back
            *and* leaves the record pending, or commits both together.
    """
    image_root = os.path.normpath(server.vault.image_root)

    linked_ids: list[int] = []

    def commit(session: Session) -> CommitResult:
        pictures = session.exec(
            select(Picture).where(Picture.reference_folder_id == reference_folder_id)
        ).all()
        result = CommitResult(
            reference_folder_id=reference_folder_id, pictures_indexed=len(pictures)
        )
        # The scorer can reach a picture during a long first scan, before this
        # runs; a folder tag may be a flaw tag.
        with invalidate_on_anomaly_change(
            session, [pic.id for pic in pictures], context="folder mapping tags"
        ):
            _link_pictures(
                session, pictures, assignments, root_path, image_root, result
            )
        linked_ids.extend(int(pic.id) for pic in pictures)
        if task_id:
            _settle_in_session(session, task_id, STATE_DONE)
        session.commit()
        return result

    result = server.vault.db.run_task(commit, priority=DBPriority.IMMEDIATE)
    resolve_pending_people_with_faces(server, linked_ids)
    return result


def apply_local_mapping(
    server,
    picture_ids: list[int],
    assignments: list[Assignment],
    root_path: str,
    task_id: Optional[str] = None,
) -> CommitResult:
    """The `local_import` counterpart to `apply_mapping`.

    Links the pictures `local_import_pictures` just imported (or found
    already indexed) to the accepted projects, people, sets and tags - same
    entity-resolution code as `apply_mapping` via `_link_pictures`, sourced
    from an explicit id list rather than a `reference_folder_id` foreign key,
    since a managed picture carries no such column.
    """
    image_root = os.path.normpath(server.vault.image_root)

    def commit(session: Session) -> CommitResult:
        # Chunked for the same reason `local_import_pictures` chunks its own
        # load: this id list is the whole import.
        pictures = [
            picture
            for chunk in chunked(picture_ids)
            for picture in session.exec(
                select(Picture).where(Picture.id.in_(list(chunk)))
            ).all()
        ]
        result = CommitResult(pictures_indexed=len(pictures))
        # Some of these pictures were indexed before the wizard ran and can
        # already carry a smart score; a folder tag may be a flaw tag.
        with invalidate_on_anomaly_change(
            session, picture_ids, context="folder mapping tags"
        ):
            _link_pictures(
                session, pictures, assignments, root_path, image_root, result
            )
        if task_id:
            _settle_in_session(session, task_id, STATE_DONE)
        session.commit()
        return result

    result = server.vault.db.run_task(commit, priority=DBPriority.IMMEDIATE)
    resolve_pending_people_with_faces(server, picture_ids)
    return result


def resolve_pending_people_with_faces(server, picture_ids: list[int]) -> int:
    """Attach the folder-derived person to pictures whose faces already exist.

    `_link_pictures` defers a person assignment into
    `Picture.pending_character_id`, which `FaceExtractionTask`'s completion
    hook resolves - but only for the pictures it just extracted. Since the
    workers start while the import is still indexing, extraction routinely
    finishes BEFORE the mapping runs, and a picture in that order was never
    revisited: pending set, faces present, nobody to join them. This runs the
    same resolver now for exactly those pictures. Pictures whose extraction
    has not run are left alone on purpose: the resolver treats "no face rows"
    as "extraction found nothing" and would discard the pending id.

    Returns:
        How many pictures were handed to the resolver.
    """
    if not picture_ids:
        return 0

    def fetch(session: Session) -> list[int]:
        found: list[int] = []
        # Chunked: SQLite bounds the number of bound parameters per statement.
        extracted = select(Face.id).where(Face.picture_id == Picture.id).exists()
        for chunk in chunked(picture_ids):
            found.extend(
                session.exec(
                    select(Picture.id).where(
                        Picture.id.in_(list(chunk)),
                        Picture.pending_character_id.is_not(None),
                        extracted,
                    )
                ).all()
            )
        return found

    ready = server.vault.db.run_task(fetch)
    if ready:
        logger.info(
            "Folder mapping: %d picture(s) had faces before their person was "
            "assigned; assigning now",
            len(ready),
        )
        # Waited for, so the mapping answers with the person on their faces.
        # The vault logs a failed write.
        concurrent.futures.wait(
            [server.vault._process_pending_character_assignments(ready)]
        )
    return len(ready)
