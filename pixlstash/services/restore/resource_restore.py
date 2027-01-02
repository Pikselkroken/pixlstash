"""Per-resource and batch restore: the upsert paths.

Restores a single resource (picture / picture_set / character) or a batch of
them from a snapshot: resolves the affected pictures, honours the
permanent-deletion ledger, collects rows plus referenced parents from the
snapshot, and upserts them into the live database inside one writer
transaction (restoring missing parents first when the caller confirms).
"""

import os
import shutil
from collections.abc import Collection
from datetime import datetime, timezone

from sqlmodel import Session, select
from sqlalchemy import (
    case,
    delete as sa_delete,
    inspect as sa_inspect,
    not_,
    or_,
    select as sa_select,
    update as sa_update,
)
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from pixlstash.db_models import (
    Character,
    CharacterProjectMember,
    Face,
    Picture,
    PictureProjectMember,
    PictureSet,
    PictureSetMember,
    PictureSetProjectMember,
    PictureStack,
    Project,
    Tag,
    TagPrediction,
)
from pixlstash.event_types import EventType
from pixlstash.pixl_logging import get_logger
from pixlstash.services.scrapheap_service import picture_file_is_gone
from pixlstash.services.set_lock_service import (
    enforce_pictures_not_locked,
    enforce_set_not_locked,
    locked_set_ids,
    locked_sets_for_pictures,
)
from pixlstash.utils.path_utils import resolve_path_within
from pixlstash.utils.service.label_ledger import MANUAL_MODEL_VERSION, UNKNOWN
from pixlstash.utils.service.smart_score_invalidation import (
    anomaly_state_signature,
    invalidate_changed_anomaly_scores,
)
from pixlstash.utils.sql_chunking import chunked

from ._models import (
    MissingDependenciesError,
    RestoreInProgressError,
    RestoreReport,
    ReusedIdError,
    _SUPPORTED_RESOURCE_TYPES,
    failure_detail,
)
from .schema_upgrade import PICTURE_IDENTITY_FIELDS, snapshot_engine

logger = get_logger(__name__)

# Transport key for an entity's project membership on a candidate-parent dict.
# Not a column: it is popped before the row is turned back into a model, and it
# exists only so the join rows travel with the parent from the snapshot session
# to the live one (issue #125).
_PROJECT_IDS_KEY = "__project_ids"

# The same for a person's reference set, which is deleted along with them.
_REFERENCE_SET_KEY = "__reference_set"

# What tells a snapshot row from a different live row that took its id (SQLite
# reuses a deleted row's id), first field both sides carry wins. Only projects
# and pictures record when their row was created; sets and people record
# nothing that survives a rename, so they are handled by
# ``_live_sets_and_people_to_unshare`` instead of being refused.
_IDENTITY_FIELDS = {
    Project: ("created_at",),
    Picture: PICTURE_IDENTITY_FIELDS,
}


def _comparable(value):
    """A timestamp as naive UTC (one side may read back naive), else as is."""
    if isinstance(value, datetime) and value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _find_reused_ids(
    session: Session, snap_rows: dict, candidate_parents: dict[str, list[dict]]
) -> dict[str, list[int]]:
    """Project and picture ids the restore would write that a different live
    object now holds: the root, every picture, and every project they are
    filed under."""
    project_rows: dict[int, dict] = {
        int(p["id"]): p for p in candidate_parents.get("projects", [])
    }
    root = snap_rows.get("project")
    if root is not None:
        project_rows[int(root.id)] = {"created_at": root.created_at}
    picture_rows = {
        int(pic.id): {f: getattr(pic, f) for f in _IDENTITY_FIELDS[Picture]}
        for pic in snap_rows.get("pictures", [])
    }

    reused: dict[str, list[int]] = {}
    for plural, model, rows in (
        ("projects", Project, project_rows),
        ("pictures", Picture, picture_rows),
    ):
        if not rows:
            continue
        fields = _IDENTITY_FIELDS[model]
        live_rows = [
            live
            for chunk in chunked(sorted(rows))
            for live in session.execute(
                sa_select(model.id, *(getattr(model, f) for f in fields)).where(
                    model.id.in_(chunk)
                )
            ).all()
        ]
        for live in live_rows:
            snap = rows[int(live[0])]
            for field, live_value in zip(fields, live[1:]):
                snap_value = snap.get(field)
                if snap_value is None or live_value is None:
                    continue
                if _comparable(snap_value) != _comparable(live_value):
                    reused.setdefault(plural, []).append(int(live[0]))
                break
    return {plural: sorted(ids) for plural, ids in reused.items()}


def _live_sets_and_people_to_unshare(
    session: Session, snap_rows: dict, valid_picture_ids: list[int]
) -> dict[str, set[int]]:
    """Live sets and people whose share links the restore must end.

    Neither records anything that tells a newer object holding a reused id from
    the one in the snapshot, so a restore that writes over one, or files
    pictures into one they are not in now, may be handing a stranger's link
    the restored content. Read before the upsert. Returns ``{resource_type:
    ids}`` keyed the way share tokens name them.
    """
    targets: dict[str, set[int]] = {"picture_set": set(), "character": set()}
    for key, model in (("picture_set", PictureSet), ("character", Character)):
        root = snap_rows.get(key)
        if root is not None and session.get(model, root.id) is not None:
            targets[key].add(int(root.id))
    if not valid_picture_ids:
        return targets
    live_filings = {
        row
        for chunk in chunked(valid_picture_ids)
        for row in session.execute(
            sa_select(PictureSetMember.set_id, PictureSetMember.picture_id).where(
                PictureSetMember.picture_id.in_(chunk)
            )
        ).all()
    }
    live_faces = {
        row
        for chunk in chunked(valid_picture_ids)
        for row in session.execute(
            sa_select(Face.character_id, Face.picture_id).where(
                Face.picture_id.in_(chunk)
            )
        ).all()
    }
    new_sets = {
        int(m.set_id)
        for m in snap_rows.get("picture_set_members", [])
        if (m.set_id, m.picture_id) not in live_filings
    }
    new_people = {
        int(f.character_id)
        for f in snap_rows.get("faces", [])
        if f.character_id is not None
        and (f.character_id, f.picture_id) not in live_faces
    }
    for key, model, ids in (
        ("picture_set", PictureSet, new_sets),
        ("character", Character, new_people),
    ):
        if ids:
            targets[key].update(
                int(i)
                for chunk in chunked(sorted(ids))
                for i in session.execute(
                    sa_select(model.id).where(model.id.in_(chunk))
                ).scalars()
            )
    return targets


def _refuse_changes_to_locked_sets(
    session: Session,
    snap_rows: dict,
    valid_picture_ids: list[int],
    restored_set_ids: Collection[int],
) -> None:
    """Raise ``423`` if the upsert would change what a live locked set freezes:
    the set's own row, a picture it holds, or its membership.

    A set in *restored_set_ids* was brought back from this snapshot before the
    upsert, so its lock is the snapshot's own and does not count.
    """
    restored = {int(sid) for sid in restored_set_ids}
    root = snap_rows.get("picture_set")
    if root is not None and int(root.id) not in restored:
        enforce_set_not_locked(
            session, session.get(PictureSet, root.id), "restore a locked set"
        )
    frozen = locked_sets_for_pictures(session, valid_picture_ids)
    enforce_pictures_not_locked(
        session,
        [
            pid
            for pid, sets in frozen.items()
            if any(s["id"] not in restored for s in sets)
        ],
        "restore a locked picture",
    )
    # The picture guard sees only the sets a picture is in now; the snapshot
    # may put it back into a set that was locked since.
    joined = {int(m.set_id) for m in snap_rows.get("picture_set_members", [])}
    locked = {
        int(sid)
        for chunk in chunked(sorted(joined - restored))
        for sid in locked_set_ids(session, chunk)
    }
    for set_id in sorted(locked):
        enforce_set_not_locked(
            session, session.get(PictureSet, set_id), "add pictures to a locked set"
        )


def _restore_tag_labels(
    session: Session, predictions: list[dict], picture_ids: list[int]
) -> None:
    """Make the accepts and rejects of *picture_ids* those of the snapshot.

    Only the label is replaced. The score on a row that is still there belongs
    to the tagger, which may have run since the snapshot, so it stays (the rule
    undo follows too). The pictures' ``Tag`` rows must be restored and flushed
    first. Does not commit.

    Args:
        session: Live writer session.
        predictions: Rows from :meth:`ResourceRestoreMixin._collect_tag_predictions`.
        picture_ids: Pictures being restored.
    """
    applied = (
        sa_select(Tag.id)
        .where(Tag.picture_id == TagPrediction.picture_id, Tag.tag == TagPrediction.tag)
        .exists()
    )
    for chunk in chunked(picture_ids):
        # Only a person's decision creates a manual row, so one the snapshot
        # does not put back below was made after it.
        session.execute(
            sa_delete(TagPrediction).where(
                TagPrediction.picture_id.in_(chunk),
                TagPrediction.model_version == MANUAL_MODEL_VERSION,
            )
        )
        session.execute(
            sa_update(TagPrediction)
            .where(
                TagPrediction.picture_id.in_(chunk),
                TagPrediction.label_source.is_not(None),
            )
            .values(
                # What the tagger writes on a row nobody has decided about.
                status=case((applied, "CONFIRMED"), else_="REJECTED"),
                label_state=UNKNOWN,
                label_source=None,
                labeled_at=None,
                label_model_version=None,
                label_confidence=None,
            )
            .execution_options(synchronize_session=False)
        )
    if not predictions:
        return
    insert = sqlite_insert(TagPrediction.__table__)
    session.execute(
        insert.on_conflict_do_update(
            index_elements=["picture_id", "tag"],
            set_={
                name: insert.excluded[name]
                for name in (
                    "status",
                    "label_state",
                    "label_source",
                    "labeled_at",
                    "label_model_version",
                    "label_confidence",
                )
            },
        ),
        predictions,
    )


def _column_values(obj) -> dict | None:
    """Return the columns of *obj* as a dict, or None for no object."""
    if obj is None:
        return None
    return {
        col.key: getattr(obj, col.key) for col in sa_inspect(type(obj)).column_attrs
    }


def _reference_set_fields(snap_session: Session, character: Character) -> dict | None:
    """Return the columns of *character*'s reference set, or None for no set."""
    if character.reference_picture_set_id is None:
        return None
    return _column_values(
        snap_session.get(PictureSet, character.reference_picture_set_id)
    )


def _restore_reference_set(session: Session, person_id: int, fields: dict) -> int:
    """Bring back a person's reference set when it was deleted with them.

    The person's row names it, so without it that row cannot be written. The
    set the live person already names is theirs, renamed or not, as long as no
    other person has it. The snapshot's id may belong to somebody else's set by
    now, so a set holding that id is used only if its name and description are
    the snapshot's and no other person has it.

    Args:
        session: Live writer session.
        person_id: The person being restored.
        fields: The set's columns in the snapshot.

    Returns:
        The id the person's row has to name.
    """
    person = session.get(Character, person_id)
    own = person.reference_picture_set_id if person is not None else None
    for set_id in (own, fields["id"]):
        live = session.get(PictureSet, set_id) if set_id is not None else None
        if live is None:
            continue
        if set_id != own and (live.name, live.description) != (
            fields["name"],
            fields["description"],
        ):
            continue
        taken = select(Character.id).where(
            Character.reference_picture_set_id == set_id, Character.id != person_id
        )
        if session.exec(taken).first() is None:
            return set_id
    # Its project may be gone as well, and nothing asked about that one.
    restored = PictureSet(**{**fields, "project_id": None})
    if session.get(PictureSet, fields["id"]) is not None:
        restored.id = None
    session.add(restored)
    session.flush()
    if restored.id != fields["id"]:
        logger.info(
            "RestoreService: set %s now belongs to somebody else; the reference "
            "set of person %s is restored as set %s",
            fields["id"],
            person_id,
            restored.id,
        )
    return restored.id


def _reference_set_owners(snap_session: Session, set_ids: Collection[int]) -> dict:
    """Return ``{set_id: person_id}`` for the sets in *set_ids* that were a
    person's reference set in the snapshot."""
    return {
        int(set_id): int(person_id)
        for chunk in chunked(sorted(set_ids))
        for person_id, set_id in snap_session.execute(
            sa_select(Character.id, Character.reference_picture_set_id).where(
                Character.reference_picture_set_id.in_(chunk)
            )
        ).all()
    }


def _moved_reference_sets(session: Session, owners: dict) -> dict[int, int | None]:
    """Map snapshot reference set ids to the set their person has now.

    A restored person may get a new reference set (the old id now belongs to
    somebody else's set), so a reference picture filed under the old id would
    land in that other set. Call after the people are written.

    Args:
        session: Live writer session.
        owners: Output of :func:`_reference_set_owners`.

    Returns:
        ``{old_set_id: new_set_id}`` for every set that moved, with ``None``
        when the person has no reference set and another person holds the old
        id, so the membership must be dropped. Sets that did not move are left
        out.
    """
    moved: dict[int, int | None] = {}
    for set_id, person_id in owners.items():
        person = session.get(Character, person_id)
        own = person.reference_picture_set_id if person is not None else None
        if own == set_id:
            continue
        if own is not None:
            moved[set_id] = own
            continue
        holder = session.exec(
            select(Character.id).where(
                Character.reference_picture_set_id == set_id,
                Character.id != person_id,
            )
        ).first()
        if holder is not None:
            moved[set_id] = None
    return moved


def _drop_links_to_removed_rows(session: Session, picture: Picture) -> None:
    """Make a snapshot picture's plain links fit the live library.

    The stack or source picture it names may have been removed since, and a row
    naming it could not be written. A picture whose stack is gone keeps the
    stack it has now, if any.

    Args:
        session: Live writer session.
        picture: The detached snapshot row, changed in place.
    """
    if (
        picture.stack_id is not None
        and session.get(PictureStack, picture.stack_id) is None
    ):
        live = session.get(Picture, picture.id)
        logger.info(
            "RestoreService: stack %s of picture %s was removed since the "
            "snapshot; the picture is restored without it",
            picture.stack_id,
            picture.id,
        )
        picture.stack_id = live.stack_id if live else None
        picture.stack_position = live.stack_position if live else None
    if (
        picture.source_picture_id is not None
        and session.get(Picture, picture.source_picture_id) is None
    ):
        picture.source_picture_id = None


class ResourceRestoreMixin:
    """Per-resource and batch restore behaviour.

    Mixed into :class:`~pixlstash.services.restore.RestoreService`.
    """

    def restore_resource(
        self,
        snapshot_id: int,
        resource_type: str,
        resource_id: int,
        confirm_restore_dependencies: bool = False,
    ) -> RestoreReport:
        """Restore a single resource from a snapshot snapshot.

        Supported *resource_type* values:
        - ``'picture'``  - restores the Picture row plus Face, Tag,
          PictureSetMember, and PictureProjectMember dependents, and the
          accepts and rejects recorded for its tags.
        - ``'picture_set'`` - restores the PictureSet row and all member
          pictures (recursive picture restore).
        - ``'character'`` - restores the Character row only. **Does not
          re-attach faces**: if a character was deleted live, the cascading
          ``Face.character_id = NULL`` is not reversed by this path. Use the
          full restore for a faithful character revert.

        ``'project'`` is **not** supported in this release - use the full
        restore. See ``_SUPPORTED_RESOURCE_TYPES`` for the reasoning.

        Args:
            snapshot_id: ID of the snapshot to restore from.
            resource_type: One of the strings in ``_SUPPORTED_RESOURCE_TYPES``.
            resource_id: Primary key of the resource to restore.
            confirm_restore_dependencies: If the snapshot rows reference
                parents (Character / PictureSet / Project) that have been
                deleted from live since the snapshot, ``False`` (the
                default) raises ``MissingDependenciesError`` without
                writing anything; ``True`` re-inserts the missing parents
                from the snapshot before upserting the requested
                resource.

        Returns:
            A ``RestoreReport`` summarising the operation.

        Raises:
            ValueError: If the snapshot is not found or ``resource_type`` is
                unsupported.
            RestoreInProgressError: If another restore is already running.
            MissingDependenciesError: If parents are missing in live and
                ``confirm_restore_dependencies`` is False.
            HTTPException: ``423`` when the restore would change what a live
                locked set freezes. Nothing is written.
        """
        if not self._restore_lock.acquire(blocking=False):
            raise RestoreInProgressError(
                "Another restore operation is already in progress; "
                "see GET /snapshots/status."
            )
        try:
            vault_root = self._vault.image_root
            cp = self._get_snapshot_or_raise(snapshot_id)
            abs_snapshot = resolve_path_within(vault_root, cp.relative_path)
            if not os.path.exists(abs_snapshot):
                raise ValueError(f"Snapshot file not found on disk: {abs_snapshot}")

            if resource_type not in _SUPPORTED_RESOURCE_TYPES:
                raise ValueError(
                    f"Unsupported resource_type '{resource_type}'. "
                    f"Supported: {', '.join(_SUPPORTED_RESOURCE_TYPES)}. "
                    "Use the full restore for project-level recovery."
                )

            started_payload = {
                "snapshot_id": snapshot_id,
                "resource_type": resource_type,
                "resource_id": resource_id,
            }
            self._emit_lifecycle(EventType.RESTORE_STARTED, started_payload)
            try:
                upgraded_snapshot = self._upgrade_snapshot_schema(abs_snapshot)
                if upgraded_snapshot is None:
                    raise RuntimeError("Schema upgrade failed; aborting restore.")

                try:
                    taken_ids = self._follow_live_files(upgraded_snapshot)
                    report = self._restore_resource_from_snapshot(
                        upgraded_snapshot,
                        snapshot_id,
                        resource_type,
                        resource_id,
                        vault_root,
                        taken_ids,
                        confirm_restore_dependencies=confirm_restore_dependencies,
                    )
                finally:
                    # Remove the whole mkdtemp dir, not just the file, so the
                    # empty scratch directory isn't leaked.
                    shutil.rmtree(
                        os.path.dirname(upgraded_snapshot), ignore_errors=True
                    )

                self._emit_lifecycle(
                    EventType.RESTORE_COMPLETED,
                    {
                        **started_payload,
                        "missing_files_count": report.missing_files_count,
                        "upserted_count": report.upserted_count,
                    },
                )
                return report
            except Exception as exc:
                self._emit_lifecycle(
                    EventType.RESTORE_FAILED,
                    {**started_payload, "error": failure_detail(exc)},
                )
                raise
        finally:
            self._restore_lock.release()

    def restore_batch(
        self,
        snapshot_id: int,
        resources: list[dict],
        confirm_restore_dependencies: bool = False,
    ) -> RestoreReport:
        """Restore a batch of resources from a snapshot.

        Args:
            snapshot_id: ID of the snapshot.
            resources: List of ``{"type": str, "id": int}`` dicts.
            confirm_restore_dependencies: If any item in the batch
                references parents (Character / PictureSet / Project)
                that have been deleted from live since the snapshot,
                ``False`` (the default) raises ``MissingDependenciesError``
                with the *union* of missing parents across the whole
                batch - no items are restored. ``True`` re-inserts the
                missing parents from the snapshot first and then runs
                the batch.

        Returns:
            A ``RestoreReport`` with aggregate counts.

        Raises:
            ValueError: If the snapshot/snapshot is not found.
            RestoreInProgressError: If another restore is already running.
            MissingDependenciesError: If any batch item has parents
                missing in live and ``confirm_restore_dependencies`` is
                False. ``missing`` carries the union across the batch.
        """
        if not self._restore_lock.acquire(blocking=False):
            raise RestoreInProgressError(
                "Another restore operation is already in progress; "
                "see GET /snapshots/status."
            )
        try:
            vault_root = self._vault.image_root
            cp = self._get_snapshot_or_raise(snapshot_id)
            abs_snapshot = resolve_path_within(vault_root, cp.relative_path)
            if not os.path.exists(abs_snapshot):
                raise ValueError(f"Snapshot file not found on disk: {abs_snapshot}")

            if not resources:
                return RestoreReport(
                    snapshot_id=snapshot_id,
                    resource_type="batch",
                )

            started_payload = {"snapshot_id": snapshot_id, "resource_type": "batch"}
            self._emit_lifecycle(EventType.RESTORE_STARTED, started_payload)
            try:
                # Upgrade schema once for the whole batch.
                upgraded_snapshot = self._upgrade_snapshot_schema(abs_snapshot)
                if upgraded_snapshot is None:
                    raise RuntimeError("Schema upgrade failed; aborting batch restore.")

                total = RestoreReport(snapshot_id=snapshot_id, resource_type="batch")
                try:
                    taken_ids = self._follow_live_files(upgraded_snapshot)
                    # Pre-flight: compute the union of parents referenced by
                    # any item in the batch but missing from live. Raise once
                    # for the whole batch if the caller hasn't confirmed -
                    # avoids the "restore item 1, fail on item 2, leave
                    # partial state" trap.
                    union_candidates = self._collect_batch_candidate_parents(
                        upgraded_snapshot, resources, vault_root, taken_ids
                    )
                    batch_missing = self._vault.db.run_immediate_read_task(
                        lambda session: self._find_missing_parent_ids(
                            session, union_candidates
                        )
                    )
                    if batch_missing and not confirm_restore_dependencies:
                        raise MissingDependenciesError(batch_missing)
                    if batch_missing:
                        # Confirmed - restore parents once for the whole batch.
                        def _restore_confirmed_parents(session):
                            self._restore_parent_rows(
                                session, union_candidates, batch_missing
                            )
                            session.commit()

                        self._vault.db.run_task(_restore_confirmed_parents, priority=0)

                    for item in resources:
                        rtype = item.get("type", "")
                        rid = int(item.get("id", 0))
                        if rtype not in _SUPPORTED_RESOURCE_TYPES:
                            total.errors.append(
                                f"Skipped unsupported resource type '{rtype}' "
                                f"(supported: {', '.join(_SUPPORTED_RESOURCE_TYPES)})."
                            )
                            continue
                        try:
                            # The pre-flight restored every parent the caller
                            # confirmed, so a parent missing now was deleted
                            # after it: the item fails rather than bring it back.
                            sub = self._restore_resource_from_snapshot(
                                upgraded_snapshot,
                                snapshot_id,
                                rtype,
                                rid,
                                vault_root,
                                taken_ids,
                                restored_set_ids=batch_missing.get("picture_sets", ()),
                            )
                            total.missing_files_count += sub.missing_files_count
                            total.upserted_count += sub.upserted_count
                            total.errors.extend(sub.errors)
                        except Exception as exc:
                            msg = f"{rtype}/{rid}: {exc}"
                            logger.error(
                                "RestoreService: batch item restore failed: %s",
                                msg,
                                exc_info=True,
                            )
                            total.errors.append(f"{rtype}/{rid}: {failure_detail(exc)}")
                finally:
                    try:
                        os.remove(upgraded_snapshot)
                        shutil.rmtree(
                            os.path.dirname(upgraded_snapshot), ignore_errors=True
                        )
                    except Exception:
                        logger.warning(
                            "RestoreService: failed to remove temp upgraded snapshot and dir: %s",
                            upgraded_snapshot,
                        )

                self._emit_lifecycle(
                    EventType.RESTORE_COMPLETED,
                    {
                        **started_payload,
                        "upserted_count": total.upserted_count,
                        "missing_files_count": total.missing_files_count,
                    },
                )
                return total
            except Exception as exc:
                self._emit_lifecycle(
                    EventType.RESTORE_FAILED,
                    {**started_payload, "error": failure_detail(exc)},
                )
                raise
        finally:
            self._restore_lock.release()

    def _restore_resource_from_snapshot(
        self,
        abs_snapshot: str,
        snapshot_id: int,
        resource_type: str,
        resource_id: int,
        vault_root: str,
        taken_ids: set[int],
        confirm_restore_dependencies: bool = False,
        restored_set_ids: Collection[int] = (),
    ) -> RestoreReport:
        """Upsert resource rows from the snapshot into the live database.

        Args:
            abs_snapshot: Absolute path to the upgraded snapshot.
            snapshot_id: Original snapshot ID.
            resource_type: Resource type string.
            resource_id: Primary key.
            vault_root: Vault root directory for file existence checks.
            taken_ids: Pictures whose file is another's now
                (:meth:`_follow_live_files`); they count as missing.
            restored_set_ids: Sets a batch restored from this snapshot before
                this item; their locks do not refuse it.

        Returns:
            RestoreReport with counts.
        """
        from pixlstash.utils.image_processing.image_utils import ImageUtils

        report = RestoreReport(
            snapshot_id=snapshot_id,
            resource_type=resource_type,
            resource_id=resource_id,
        )

        roots = (vault_root, *self._vault.reference_folder_roots())
        mounts = self._vault.reference_folder_mount_points()
        snap_engine = snapshot_engine(abs_snapshot)
        try:
            with Session(snap_engine) as snap_session:
                if resource_type == "picture":
                    picture_ids = [resource_id]
                elif resource_type == "picture_set":
                    members = snap_session.exec(
                        select(PictureSetMember).where(
                            PictureSetMember.set_id == resource_id
                        )
                    ).all()
                    picture_ids = [m.picture_id for m in members]
                elif resource_type == "project":
                    # Collect all picture_set_ids in the project.
                    from pixlstash.db_models.picture_project import (
                        PictureProjectMember as PPM,
                    )

                    ppm_rows = snap_session.exec(
                        select(PPM).where(PPM.project_id == resource_id)
                    ).all()
                    picture_ids = [p.picture_id for p in ppm_rows]
                elif resource_type == "character":
                    picture_ids = []
                else:
                    picture_ids = []

                # Filter to pictures whose files exist on disk.
                valid_picture_ids: list[int] = []
                for pid in picture_ids:
                    pic = snap_session.get(Picture, pid)
                    if pic is None:
                        continue
                    if pic.file_path:
                        try:
                            resolved = ImageUtils.resolve_picture_path(
                                vault_root, pic.file_path
                            )
                            if pid in taken_ids or picture_file_is_gone(
                                resolved, roots, mounts
                            ):
                                report.missing_files_count += 1
                                logger.info(
                                    "RestoreService: skipping picture id=%d "
                                    "(file missing: %s)",
                                    pid,
                                    pic.file_path,
                                )
                                continue
                        except Exception:
                            report.missing_files_count += 1
                            continue
                    valid_picture_ids.append(pid)

                # Honor the permanent-deletion ledger: never resurrect a
                # picture whose file or content hash was permanently deleted,
                # even if its file still happens to be on disk. Filter here,
                # before collecting rows, so the deleted pictures' parents are
                # not pulled in either.
                path_shas, pixel_shas = self._load_deleted_file_index()
                if path_shas or pixel_shas:
                    blocked = self._match_deleted_picture_ids(
                        snap_session, path_shas, pixel_shas
                    )
                    if blocked:
                        kept = [pid for pid in valid_picture_ids if pid not in blocked]
                        skipped = len(valid_picture_ids) - len(kept)
                        if skipped:
                            report.permanently_deleted_count += skipped
                            report.errors.append(
                                f"Skipped {skipped} permanently-deleted "
                                "picture(s); they cannot be restored."
                            )
                            logger.info(
                                "RestoreService: skipping %d permanently-deleted "
                                "picture(s) during %s restore.",
                                skipped,
                                resource_type,
                            )
                        valid_picture_ids = kept

                # Collect all rows to upsert.
                snap_rows = self._collect_rows_for_upsert(
                    snap_session,
                    resource_type,
                    resource_id,
                    valid_picture_ids,
                )
                # The tag state the snapshot's smart scores were computed from.
                snap_rows["anomaly_state"] = anomaly_state_signature(
                    snap_session, valid_picture_ids
                )
                # Materialise referenced parents (Characters / PictureSets /
                # Projects) so the live session can either reject the restore
                # with a structured 409 (if the user hasn't confirmed) or
                # re-insert the missing ones before upserting children.
                candidate_parents = self._collect_candidate_parents(
                    snap_session, snap_rows
                )
        finally:
            snap_engine.dispose()

        # Upsert in the live DB.
        # Inside the writer task we first check for parents missing in live
        # and either short-circuit with ``MissingDependenciesError`` (the
        # caller has not opted in) or restore them from the snapshot first.
        # The whole sequence runs in one writer-session transaction so a
        # mid-flight failure rolls back both the parent inserts and the
        # subsequent upsert.
        def _check_deps_and_upsert(session):
            # Before anything is written: a different object holding one of
            # the ids would be overwritten, and its share links would open
            # what is restored.
            reused = _find_reused_ids(session, snap_rows, candidate_parents)
            if reused:
                logger.warning(
                    "RestoreService: refusing to restore %s %s from snapshot "
                    "%s - its ids now belong to different live objects: %s",
                    resource_type,
                    resource_id,
                    snapshot_id,
                    reused,
                )
                raise ReusedIdError(reused)
            _refuse_changes_to_locked_sets(
                session, snap_rows, valid_picture_ids, restored_set_ids
            )
            unshare = _live_sets_and_people_to_unshare(
                session, snap_rows, valid_picture_ids
            )
            missing = self._find_missing_parent_ids(session, candidate_parents)
            if missing:
                if not confirm_restore_dependencies:
                    raise MissingDependenciesError(missing)
                self._restore_parent_rows(session, candidate_parents, missing)
            snap_rows["tag_predictions"] = self._collect_tag_predictions(
                session, abs_snapshot, valid_picture_ids
            )
            return (
                self._upsert_rows(session, snap_rows, valid_picture_ids, unshare),
                unshare,
            )

        upserted, unshare = self._vault.db.run_task(_check_deps_and_upsert, priority=0)
        for share_type, ids in unshare.items():
            self._vault.revoke_share_links(share_type, ids)
        report.upserted_count = upserted
        return report

    def _collect_batch_candidate_parents(
        self,
        upgraded_snapshot: str,
        resources: list[dict],
        vault_root: str,
        taken_ids: set[int],
    ) -> dict[str, list[dict]]:
        """Open the snapshot once and union the candidate parents from
        every item in the batch.

        Args:
            upgraded_snapshot: Path to the alembic-upgraded snapshot file.
            resources: Batch items ``[{"type": ..., "id": ...}, ...]``.
            vault_root: Vault image root (used to skip pictures whose
                file is missing on disk - those will be dropped by the
                per-item restore, so their FK refs don't matter).
            taken_ids: Pictures whose file is another's now, skipped likewise.

        Returns:
            ``{"characters": [{...}, ...], "picture_sets": [...],
              "projects": [...]}``, deduplicated by parent id.
        """
        from pixlstash.utils.image_processing.image_utils import ImageUtils

        seen_ids: dict[str, set] = {
            "characters": set(),
            "picture_sets": set(),
            "projects": set(),
        }
        union: dict[str, list[dict]] = {
            "characters": [],
            "picture_sets": [],
            "projects": [],
        }

        roots = (vault_root, *self._vault.reference_folder_roots())
        mounts = self._vault.reference_folder_mount_points()
        snap_engine = snapshot_engine(upgraded_snapshot)
        try:
            with Session(snap_engine) as snap_session:
                for item in resources:
                    rtype = item.get("type", "")
                    rid = int(item.get("id", 0))
                    if rtype not in _SUPPORTED_RESOURCE_TYPES:
                        continue
                    # Resolve picture_ids for this item.
                    if rtype == "picture":
                        picture_ids = [rid]
                    elif rtype == "picture_set":
                        members = snap_session.exec(
                            select(PictureSetMember).where(
                                PictureSetMember.set_id == rid
                            )
                        ).all()
                        picture_ids = [m.picture_id for m in members]
                    else:
                        picture_ids = []

                    # Filter to pictures whose files exist on disk.
                    valid_pids: list[int] = []
                    for pid in picture_ids:
                        pic = snap_session.get(Picture, pid)
                        if pic is None:
                            continue
                        if pic.file_path:
                            try:
                                resolved = ImageUtils.resolve_picture_path(
                                    vault_root, pic.file_path
                                )
                                if pid in taken_ids or picture_file_is_gone(
                                    resolved, roots, mounts
                                ):
                                    continue
                            except Exception as exc:
                                logger.debug(
                                    "Restore: skipping picture %s with "
                                    "unresolvable path %r: %s",
                                    pid,
                                    pic.file_path,
                                    exc,
                                )
                                continue
                        valid_pids.append(pid)

                    snap_rows = self._collect_rows_for_upsert(
                        snap_session, rtype, rid, valid_pids
                    )
                    candidates = self._collect_candidate_parents(
                        snap_session, snap_rows
                    )
                    for key in ("characters", "picture_sets", "projects"):
                        for parent in candidates.get(key, []):
                            pid = parent["id"]
                            if pid not in seen_ids[key]:
                                seen_ids[key].add(pid)
                                union[key].append(parent)
        finally:
            snap_engine.dispose()

        return union

    def _collect_candidate_parents(
        self, snap_session: Session, snap_rows: dict
    ) -> dict[str, list[dict]]:
        """Snapshot the parent rows referenced by ``snap_rows`` so we can
        re-attach them later in the live session if needed.

        We materialise the parent ORM objects as plain dicts here - the
        snap session closes before the live work runs, and a detached
        SQLModel object isn't always portable across sessions.

        Args:
            snap_session: Read session on the snapshot DB.
            snap_rows: Output of ``_collect_rows_for_upsert``.

        Returns:
            ``{"characters": [{...}, ...], "picture_sets": [...],
              "projects": [...]}`` - one dict per parent referenced
            anywhere in ``snap_rows``. Character and picture-set dicts carry an
            extra :data:`_PROJECT_IDS_KEY` entry holding the entity's project
            membership from the snapshot; :meth:`_restore_parent_rows` pops it
            and rebuilds the join rows. Without it a restored entity would come
            back with its scalar ``project_id`` set but no membership row, i.e.
            invisible to every project-scoped read (issue #125: the join is the
            read model).
        """

        char_ids = {
            f.character_id
            for f in snap_rows.get("faces", [])
            if f.character_id is not None
        }
        set_ids = {m.set_id for m in snap_rows.get("picture_set_members", [])}
        proj_ids = {m.project_id for m in snap_rows.get("picture_project_members", [])}
        # Root entity memberships are authoritative snapshot collections too.
        # Their projects must participate in dependency preflight before the
        # live join rows are replaced, otherwise the exact replacement can fail
        # late (or be silently narrowed) when a referenced project was deleted.
        proj_ids.update(snap_rows.get("character_project_ids", []))
        proj_ids.update(snap_rows.get("picture_set_project_ids", []))

        def _with_project_ids(row, membership_model, id_column, entity_id):
            if row is None:
                return None
            row[_PROJECT_IDS_KEY] = sorted(
                int(pid)
                for pid in snap_session.execute(
                    sa_select(membership_model.project_id).where(id_column == entity_id)
                )
                .scalars()
                .all()
                if pid is not None
            )
            return row

        characters = []
        for cid in sorted(char_ids):
            character = snap_session.get(Character, cid)
            if character is None:
                continue
            row = _with_project_ids(
                _column_values(character),
                CharacterProjectMember,
                CharacterProjectMember.character_id,
                cid,
            )
            row[_REFERENCE_SET_KEY] = _reference_set_fields(snap_session, character)
            characters.append(row)
        picture_sets = [
            _with_project_ids(
                _column_values(snap_session.get(PictureSet, sid)),
                PictureSetProjectMember,
                PictureSetProjectMember.set_id,
                sid,
            )
            for sid in sorted(set_ids)
            if snap_session.get(PictureSet, sid) is not None
        ]
        projects = [
            _column_values(snap_session.get(Project, pid))
            for pid in sorted(proj_ids)
            if snap_session.get(Project, pid) is not None
        ]
        return {
            "characters": characters,
            "picture_sets": [s for s in picture_sets if s is not None],
            "projects": [p for p in projects if p is not None],
        }

    @staticmethod
    def _find_missing_parent_ids(
        live_session: Session, candidate_parents: dict[str, list[dict]]
    ) -> dict[str, list[int]]:
        """Return the subset of candidate parent IDs that don't exist in live.

        Args:
            live_session: Read session on the live DB.
            candidate_parents: Output of ``_collect_candidate_parents``.

        Returns:
            ``{"characters": [missing_ids...], ...}`` - only keys with at
            least one missing parent are included.
        """
        missing: dict[str, list[int]] = {}

        for plural, model in (
            ("characters", Character),
            ("picture_sets", PictureSet),
            ("projects", Project),
        ):
            wanted = {p["id"] for p in candidate_parents.get(plural, [])}
            if not wanted:
                continue
            live_ids: set[int] = set()
            for chunk in chunked(sorted(wanted)):
                live_ids.update(
                    live_session.execute(sa_select(model.id).where(model.id.in_(chunk)))
                    .scalars()
                    .all()
                )
            gone = sorted(wanted - live_ids)
            if gone:
                missing[plural] = gone
        return missing

    @staticmethod
    def _restore_parent_rows(
        live_session: Session,
        candidate_parents: dict[str, list[dict]],
        missing_ids: dict[str, list[int]],
    ) -> int:
        """Re-insert the missing parent rows from the snapshot into live.

        Only rows whose ID is in ``missing_ids`` for their resource type
        are merged; existing live parents (with the same ID) are not
        touched.

        A restored character or picture set also gets its project-membership
        join rows rebuilt from the snapshot (issue #125). The join is the read
        model, so merging the row alone would restore an entity that is
        unreachable from the project it belongs to. Only memberships whose
        project actually exists live are re-created - a project the user did not
        restore would violate the foreign key.

        Args:
            live_session: Live writer session.
            candidate_parents: Output of ``_collect_candidate_parents``.
            missing_ids: Output of ``_find_missing_parent_ids``.

        Returns:
            Number of parent rows restored.
        """
        restored = 0
        pending_memberships: list[tuple[type, str, int, list[int]]] = []
        # Projects first: adding a reference set writes the people before it too,
        # and their rows name a project.
        for plural, model in (
            ("projects", Project),
            ("characters", Character),
            ("picture_sets", PictureSet),
        ):
            wanted = set(missing_ids.get(plural, ()))
            if not wanted:
                continue
            for parent in candidate_parents.get(plural, []):
                if parent["id"] not in wanted:
                    continue
                fields = dict(parent)
                project_ids = fields.pop(_PROJECT_IDS_KEY, None)
                reference_set = fields.pop(_REFERENCE_SET_KEY, None)
                if reference_set is not None:
                    fields["reference_picture_set_id"] = _restore_reference_set(
                        live_session, fields["id"], reference_set
                    )
                live_session.merge(model(**fields))
                restored += 1
                if project_ids:
                    if model is Character:
                        pending_memberships.append(
                            (
                                CharacterProjectMember,
                                "character_id",
                                int(fields["id"]),
                                project_ids,
                            )
                        )
                    elif model is PictureSet:
                        pending_memberships.append(
                            (
                                PictureSetProjectMember,
                                "set_id",
                                int(fields["id"]),
                                project_ids,
                            )
                        )

        if pending_memberships:
            # Flush the parents first so the membership FKs resolve, and only
            # link projects that exist live.
            live_session.flush()
            wanted_projects = {
                pid for _m, _c, _e, pids in pending_memberships for pid in pids
            }
            live_project_ids: set[int] = set()
            for chunk in chunked(sorted(wanted_projects)):
                live_project_ids.update(
                    live_session.execute(
                        sa_select(Project.id).where(Project.id.in_(chunk))
                    )
                    .scalars()
                    .all()
                )
            for (
                membership_model,
                id_field,
                entity_id,
                project_ids,
            ) in pending_memberships:
                for project_id in project_ids:
                    if project_id not in live_project_ids:
                        logger.warning(
                            "Restore: skipping %s membership %s=%s project_id=%s - "
                            "the project does not exist in the live database, so "
                            "the entity comes back without that membership",
                            membership_model.__name__,
                            id_field,
                            entity_id,
                            project_id,
                        )
                        continue
                    live_session.merge(
                        membership_model(
                            **{id_field: entity_id, "project_id": project_id}
                        )
                    )
        return restored

    def _collect_rows_for_upsert(
        self,
        snap_session: Session,
        resource_type: str,
        resource_id: int,
        valid_picture_ids: list[int],
    ) -> dict:
        """Collect rows from the snapshot for all tables we need to upsert.

        Args:
            snap_session: Read session on the snapshot.
            resource_type: The resource type being restored.
            resource_id: Primary key of the resource.
            valid_picture_ids: Filtered list of picture IDs to restore.

        Returns:
            Dict mapping table name → list of row dicts.
        """
        rows: dict = {
            "pictures": [],
            "faces": [],
            "tags": [],
            "picture_set_members": [],
            "picture_project_members": [],
            "character_project_ids": [],
            "picture_set_project_ids": [],
            "reference_set_owners": {},
            "character": None,
            "reference_set": None,
            "picture_set": None,
            "project": None,
        }

        # Pictures and their dependents.
        for pid in valid_picture_ids:
            pic = snap_session.get(Picture, pid)
            if pic:
                rows["pictures"].append(pic)
            faces = snap_session.exec(select(Face).where(Face.picture_id == pid)).all()
            rows["faces"].extend(faces)
            tags = snap_session.exec(select(Tag).where(Tag.picture_id == pid)).all()
            rows["tags"].extend(tags)
            psms = snap_session.exec(
                select(PictureSetMember).where(PictureSetMember.picture_id == pid)
            ).all()
            rows["picture_set_members"].extend(psms)
            ppms = snap_session.exec(
                select(PictureProjectMember).where(
                    PictureProjectMember.picture_id == pid
                )
            ).all()
            rows["picture_project_members"].extend(ppms)
        rows["reference_set_owners"] = _reference_set_owners(
            snap_session, {m.set_id for m in rows["picture_set_members"]}
        )

        if resource_type == "picture_set":
            ps = snap_session.get(PictureSet, resource_id)
            rows["picture_set"] = ps
            rows["picture_set_project_ids"] = sorted(
                int(project_id)
                for project_id in snap_session.exec(
                    select(PictureSetProjectMember.project_id).where(
                        PictureSetProjectMember.set_id == resource_id
                    )
                ).all()
                if project_id is not None
            )
        elif resource_type == "project":
            proj = snap_session.get(Project, resource_id)
            rows["project"] = proj
        elif resource_type == "character":
            char = snap_session.get(Character, resource_id)
            rows["character"] = char
            if char is not None:
                rows["reference_set"] = _reference_set_fields(snap_session, char)
            rows["character_project_ids"] = sorted(
                int(project_id)
                for project_id in snap_session.exec(
                    select(CharacterProjectMember.project_id).where(
                        CharacterProjectMember.character_id == resource_id
                    )
                ).all()
                if project_id is not None
            )

        return rows

    @staticmethod
    def _collect_tag_predictions(
        session: Session, abs_snapshot: str, picture_ids: list[int]
    ) -> list[dict]:
        """Collect the snapshot's prediction rows a restore has to put back.

        These are the rows a person has decided about. A picture that has no
        other score left in the live library gets all of its rows: the backfill
        skips a picture that has any, so with only the decided ones back it
        would never score the others again. Call it in the write that applies
        the rows, before the live labels change: a retag that comes first
        clears scores.

        Args:
            session: Live writer session.
            abs_snapshot: Absolute path to the upgraded snapshot.
            picture_ids: Pictures being restored.

        Returns:
            Column values per row, without the ones the database assigns.
        """
        decided = or_(
            TagPrediction.label_source.is_not(None),
            TagPrediction.model_version == MANUAL_MODEL_VERSION,
        )
        scored = {
            pid
            for chunk in chunked(picture_ids)
            for pid in session.exec(
                select(TagPrediction.picture_id)
                .where(TagPrediction.picture_id.in_(chunk), not_(decided))
                .distinct()
            ).all()
        }
        unscored = [pid for pid in picture_ids if pid not in scored]
        columns = [
            column
            for column in TagPrediction.__table__.columns
            if column.name not in ("id", "library_id")
        ]
        snap_engine = snapshot_engine(abs_snapshot)
        try:
            with Session(snap_engine) as snap_session:
                return [
                    dict(row)
                    for ids, wanted in (
                        (picture_ids, decided),
                        (unscored, not_(decided)),
                    )
                    for chunk in chunked(ids)
                    for row in snap_session.execute(
                        sa_select(*columns).where(
                            TagPrediction.picture_id.in_(chunk), wanted
                        )
                    ).mappings()
                ]
        finally:
            snap_engine.dispose()

    def _upsert_rows(
        self,
        session: Session,
        snap_rows: dict,
        valid_picture_ids: list[int],
        unshare: dict[str, set[int]] | None = None,
    ) -> int:
        """Upsert all collected snapshot rows into the live session.

        Args:
            session: Live writer session.
            snap_rows: Collected rows from the snapshot.
            valid_picture_ids: Picture IDs being restored; their picture-scoped
                dependents (Face/Tag/PSM/PPM) are deleted and re-inserted so
                the restored pictures mirror the snapshot exactly, and their
                tag labels are set to the snapshot's.
            unshare: Output of ``_live_sets_and_people_to_unshare``; a reference
                set a membership moves to is added to it.

        Returns:
            Total number of objects upserted.
        """

        count = 0

        def _merge(obj):
            nonlocal count
            if obj is None:
                return
            # Detach from the snapshot session by expunging and merging.
            session.merge(obj)
            count += 1

        if snap_rows.get("project"):
            _merge(snap_rows["project"])
        if snap_rows.get("picture_set"):
            _merge(snap_rows["picture_set"])
        if snap_rows.get("character"):
            person = snap_rows["character"]
            if snap_rows["reference_set"] is not None:
                person.reference_picture_set_id = _restore_reference_set(
                    session, person.id, snap_rows["reference_set"]
                )
            _merge(person)

        # Character/PictureSet project membership is a snapshot-owned
        # collection for root restores, just like a picture's Face/Tag rows.
        # Use the canonical write-both helpers so the join rows are replaced
        # exactly and the legacy scalar project_id is re-derived consistently.
        from pixlstash.services.project_membership_service import (
            set_character_projects,
            set_picture_set_projects,
        )

        root_character = snap_rows.get("character")
        if root_character is not None:
            merged_character = session.get(Character, root_character.id)
            if merged_character is None:
                session.flush()
                merged_character = session.get(Character, root_character.id)
            set_character_projects(
                session,
                merged_character,
                snap_rows.get("character_project_ids", []),
            )

        root_picture_set = snap_rows.get("picture_set")
        if root_picture_set is not None:
            merged_picture_set = session.get(PictureSet, root_picture_set.id)
            if merged_picture_set is None:
                session.flush()
                merged_picture_set = session.get(PictureSet, root_picture_set.id)
            set_picture_set_projects(
                session,
                merged_picture_set,
                snap_rows.get("picture_set_project_ids", []),
            )

        # Scrapheap rows carry the snapshot's ORIGINAL ``deleted_at``. Merging
        # that verbatim hands the retention auto-purge an already-expired
        # deadline, so restoring a snapshot older than the window would let the
        # next 15-minute sweep permanently destroy the very scrapheap the user
        # just restored (and write ``file_removed=True``, making a re-restore
        # unable to bring it back). Re-stamp to now, for the same reason
        # migration 0079 backfills to the migration time: a restore is a fresh
        # start for the retention clock, never a resumed one.
        restore_stamp = datetime.now(timezone.utc)
        # Oldest first: a picture is made after the one it was made from.
        for pic in sorted(snap_rows.get("pictures", []), key=lambda p: p.id):
            _drop_links_to_removed_rows(session, pic)
            merged = session.merge(pic)
            count += 1
            if getattr(merged, "deleted", False):
                merged.deleted_at = restore_stamp
                session.add(merged)

        # Picture-scoped dependents (Face, Tag, PictureSetMember,
        # PictureProjectMember): replace, don't merge. Merging by the snapshot
        # row's PK is wrong here because:
        #   1. Face has a surrogate PK shared across all pictures - a snapshot
        #      Face.id can land on an unrelated live face that reused that id.
        #   2. Rows present in live but absent from the snapshot must vanish,
        #      or the picture isn't really reverted to its snapshot state.
        #   3. Tag has UNIQUE(picture_id, tag) which bare merge by snapshot PK
        #      can violate (the original reason this branch existed for tags).
        # Bulk-delete by picture_id, then insert fresh rows. Faces/PSMs/PPMs
        # are constructed without a PK so the DB assigns one.
        if valid_picture_ids:
            for child_model in (Face, Tag, PictureSetMember, PictureProjectMember):
                for chunk in chunked(valid_picture_ids):
                    session.execute(
                        sa_delete(child_model).where(child_model.picture_id.in_(chunk))
                    )
            session.flush()
        for face in snap_rows.get("faces", []):
            session.add(
                Face(
                    picture_id=face.picture_id,
                    frame_index=face.frame_index,
                    face_index=face.face_index,
                    character_id=face.character_id,
                    bbox=face.bbox,
                    detail_bbox=face.detail_bbox,
                    features=face.features,
                    model_pack=face.model_pack,
                    frame_ms=face.frame_ms,
                )
            )
            count += 1
        for tag in snap_rows.get("tags", []):
            session.add(Tag(picture_id=tag.picture_id, tag=tag.tag, source=tag.source))
            count += 1
        moved_sets = _moved_reference_sets(
            session, snap_rows.get("reference_set_owners", {})
        )
        # The share links read before the upsert saw the snapshot's ids, so
        # the set a membership moves to is added here.
        if unshare is not None:
            unshare.setdefault("picture_set", set()).update(
                s for s in moved_sets.values() if s is not None
            )
        filed: set[tuple[int, int]] = set()
        for psm in snap_rows.get("picture_set_members", []):
            set_id = moved_sets.get(psm.set_id, psm.set_id)
            if (set_id, psm.picture_id) in filed:
                continue
            filed.add((set_id, psm.picture_id))
            if set_id is None:
                logger.warning(
                    "RestoreService: set %s was the reference set of person %s "
                    "and now belongs to another person; picture %s is "
                    "restored without that membership",
                    psm.set_id,
                    snap_rows["reference_set_owners"][psm.set_id],
                    psm.picture_id,
                )
                continue
            session.add(
                PictureSetMember(
                    set_id=set_id,
                    picture_id=psm.picture_id,
                    # A smart set's rule row stays the rule's (#2148); a snapshot
                    # from before the flag has none, and its rows are the owner's.
                    smart_auto=bool(getattr(psm, "smart_auto", False)),
                )
            )
            count += 1
        for ppm in snap_rows.get("picture_project_members", []):
            session.add(
                PictureProjectMember(
                    project_id=ppm.project_id, picture_id=ppm.picture_id
                )
            )
            count += 1

        if valid_picture_ids:
            session.flush()
            _restore_tag_labels(
                session, snap_rows["tag_predictions"], valid_picture_ids
            )
            # A restored smart score is right for the snapshot's tag state. The
            # state differs when the tagger has scored the picture since.
            invalidate_changed_anomaly_scores(
                session,
                valid_picture_ids,
                snap_rows["anomaly_state"],
                context="item restore",
            )

        # Derived columns (embeddings + scores) are intentionally NOT reset:
        # the merged snapshot Picture rows already carry them, so the restored
        # resource comes back fully populated with no regeneration pass.

        session.commit()
        # A tagger still at work on the replaced tags drops what it found.
        self._vault.db.tag_resets.mark_reset(valid_picture_ids)
        return count
