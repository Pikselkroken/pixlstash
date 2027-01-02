"""Bring an ai-toolkit run onto the shelf, one checkpoint at a time.

A ``kind='source'`` folder is an ai-toolkit output root: the scanner never
catalogues it, because a run's steps are working output rather than a library of
models. Importing is how a run's files stop being working output - they are
brought into a folder the shelf *does* catalogue, and become ``model`` rows with
a stack over them so the whole run reads as one shelf row with an expandable step
strip.

**The move invariant applies unchanged**, because an import is a move with one
extra step: copy → verify by SHA-256 → register the row and commit → then unlink.
The helpers are :mod:`pixlstash.services.model_mover`'s, not copies of them, so
there is one implementation of the ordering and one place to get it wrong. The
only difference is which row is written: a move *repoints* an existing
``model_file``, an import *creates* the ``model`` and the ``model_file`` together,
because the source was never catalogued and so has no row to repoint.

``delete_after_import`` on the source folder decides whether the last step runs.
Off (the default) the run's files stay where the trainer left them and the shelf
holds a second copy; on, the run folder is emptied of the files that were taken.
Either way the unlink is last, so an interruption leaves a duplicate.

**Provenance is ``trained``, not ``external``.** Every other row on the shelf was
found on disk by the scanner and says so; a run PixlStash imported from a trainer
it can read is the one case where the shelf knows where the file came from.

An import none of whose files lands in the stack it made (each failed, was
cancelled, or was already in another stack) deletes that stack at the end. One
stopped by an exception or a crash can still leave an ``adapter_stack`` row with
no members. It is inert - nothing reads a stack except through a
``model.stack_id`` pointing at it - so it is left rather than cleaned up by a
rollback the rest of this module deliberately does not have.

The stack mirrors ``PictureStack`` exactly, so nothing new is invented for
presentation: ``stack_position`` 0 is the cover and is the **final** checkpoint
when the run has a bare no-step file, or the highest step when it does not.

**The samples stay behind.** A run's ``samples/`` are the trainer's working
output, read in place by the Training runs view; importing copies the weights
only. Earlier imports copied each checkpoint's previews into ``<stem>_samples/``
beside it, and a move or a delete still carries or removes such a directory
where one exists.
"""

from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Optional

from pixlstash.hub.db import HubDatabase
from pixlstash.pixl_logging import get_logger
from pixlstash.services.model_folder_scanner import STATE_PRESENT, TAKEN_FROM_KINDS
from pixlstash.services.model_mover import (
    PARTIAL_SUFFIX,
    STATUS_CANCELLED,
    STATUS_FAILED,
    MoveRefused,
    copy_and_digest,
    discard_partial,
    discard_publication,
    file_digest,
    file_signature,
    make_folders,
    publish_no_clobber,
    require_as_planned,
    require_space,
    unlink_source,
)
from pixlstash.services.portable_identity import _fsync_directory
from pixlstash.utils.adapter_header import FILE_ADAPTER, describe_adapter
from pixlstash.utils.path_utils import real_path, resolve_path_within
from pixlstash.utils.training_run_folder import Checkpoint, read_run

logger = get_logger(__name__)

# What an imported file's ``model.provenance`` says. The one value the scanner
# never writes: it only ever finds files somebody else put there.
PROVENANCE_TRAINED = "trained"

STATUS_IMPORTED = "imported"


@dataclass
class ImportOutcome:
    """What happened to one checkpoint of the run."""

    filename: str
    step: Optional[int]
    status: str
    model_id: Optional[int] = None
    detail: Optional[str] = None


@dataclass
class ImportReport:
    """What happened to the run."""

    run_name: str
    stack_id: Optional[int] = None
    outcomes: list[ImportOutcome] = field(default_factory=list)
    cancelled: bool = False


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _cover_first(checkpoints: list[Checkpoint]) -> list[Checkpoint]:
    """Order a run's files so ``stack_position`` 0 is the right cover.

    The bare no-step file is what the trainer wrote last and is the one a user
    means by "the LoRA", so it leads. Without one - the run the fixtures call
    *the unconfirmed cover* - the highest step is the best available answer, and
    the rest follow newest first so expanding the strip reads backwards in time.
    """
    finals = [c for c in checkpoints if c.is_final]
    stepped = sorted(
        (c for c in checkpoints if not c.is_final),
        key=lambda c: c.step or 0,
        reverse=True,
    )
    return finals + stepped


class RunImporter:
    """Copy a run's checkpoints into a catalogued folder and register them."""

    def __init__(self, hub: HubDatabase) -> None:
        """Bind the importer to an open hub.

        Args:
            hub: The hub database. Only the model-shelf tables are touched.
        """
        self._hub = hub

    def import_run(
        self,
        run_dir: str,
        destination_folder_id: int,
        *,
        steps: Optional[list[Optional[int]]] = None,
        delete_source: bool = False,
        subfolder: Optional[str] = None,
        should_cancel: Optional[Callable[[], bool]] = None,
        on_progress: Optional[Callable[[ImportOutcome], None]] = None,
        training_run_id: Optional[int] = None,
        stack_id: Optional[int] = None,
        first_position: int = 0,
    ) -> ImportReport:
        """Import the selected checkpoints of one run.

        Args:
            run_dir: The run folder, i.e. a child of a registered ``source``
                folder. Contained against that folder by the caller.
            destination_folder_id: A registered folder the shelf catalogues.
            steps: Which checkpoints to take, by step, with ``None`` meaning the
                bare final. Omit for every checkpoint in the run.
            delete_source: Whether to unlink each file after its row is durably
                committed. Comes from the source folder's
                ``delete_after_import``; the unlink is always last.
            subfolder: A folder inside the destination to write into, e.g.
                ``loras``, or ``None`` for the destination's root. The caller
                decides it; containment is still checked against the root.
            should_cancel: Consulted between files. Nothing is rolled back.
            on_progress: Called with each :class:`ImportOutcome`.
            training_run_id: The hub ``training_run`` row that made the run, when
                PixlStash trained it. Written into each new ``model`` row, so a
                trained model names the run it came from. None for a run
                trained elsewhere.
            stack_id: An existing stack to add the checkpoints to (a run
                trained longer), instead of a new one.
            first_position: The ``stack_position`` the first file takes;
                after an existing stack's members, so its cover stays.

        Returns:
            An :class:`ImportReport`, with the stack the run landed in, or
            None when no file joined it.

        Raises:
            MoveRefused: The destination is unusable, the run holds nothing to
                import, a filename collides, or the copy would not fit. Nothing
                has been written when this is raised.
        """
        destination = self._destination(destination_folder_id)
        run = read_run(run_dir)
        listed_run_dir = real_path(run_dir)
        wanted = self._select(run.checkpoints, steps)
        if not wanted:
            raise MoveRefused(
                f"{run.name} has no checkpoint to import"
                + (f" at step(s) {steps}." if steps else "."),
                status_code=404,
            )

        targets = self._resolve_targets(
            wanted, destination, destination_folder_id, subfolder
        )
        require_space(destination, sum(os.path.getsize(c.path) for c in wanted))
        if subfolder:
            # Containment was checked against the destination above, so this
            # cannot create a folder outside it. Made only after every check has
            # passed, so a refused batch leaves nothing behind.
            make_folders(os.path.join(destination, subfolder), run_dir)

        report = ImportReport(run_name=run.name)
        report.stack_id = stack_id or self._create_stack(run.name)
        for position, checkpoint in enumerate(_cover_first(wanted), first_position):
            if should_cancel is not None and should_cancel():
                report.cancelled = True
                report.outcomes.append(
                    ImportOutcome(
                        checkpoint.filename, checkpoint.step, STATUS_CANCELLED
                    )
                )
                continue
            target, relpath = targets[checkpoint.path]
            outcome = self._import_one(
                checkpoint,
                target,
                relpath=relpath,
                run=run,
                stack_id=report.stack_id,
                position=position,
                destination_folder_id=destination_folder_id,
                delete_source=delete_source,
                training_run_id=training_run_id,
                listed_run_dir=listed_run_dir,
            )
            report.outcomes.append(outcome)
            if on_progress is not None:
                on_progress(outcome)

        with self._hub.transaction() as conn:
            emptied = conn.execute(
                "DELETE FROM adapter_stack WHERE id = ? AND NOT EXISTS "
                "(SELECT 1 FROM model WHERE stack_id = adapter_stack.id)",
                (report.stack_id,),
            ).rowcount
        if emptied:
            report.stack_id = None

        logger.info(
            "Imported %s into folder %s: %d file(s), stack %s%s.",
            run.name,
            destination_folder_id,
            sum(1 for o in report.outcomes if o.status == STATUS_IMPORTED),
            report.stack_id,
            " (cancelled)" if report.cancelled else "",
        )
        return report

    # -- planning ---------------------------------------------------------

    def _destination(self, destination_folder_id: int) -> str:
        row = self._hub.fetchone(
            "SELECT path, kind FROM model_folder WHERE id = ?",
            (destination_folder_id,),
        )
        if row is None:
            raise MoveRefused("No such destination folder.", status_code=404)
        if row["kind"] in TAKEN_FROM_KINDS:
            raise MoveRefused(
                "That folder is taken from, never a place to import runs into: "
                "an ai-toolkit output root or the Downloads folder."
            )
        if not os.path.isdir(row["path"]):
            raise MoveRefused(
                f"Destination folder {row['path']} is not a readable directory "
                "right now, so nothing was imported.",
                status_code=409,
            )
        return row["path"]

    @staticmethod
    def _select(
        checkpoints: list[Checkpoint], steps: Optional[list[Optional[int]]]
    ) -> list[Checkpoint]:
        if steps is None:
            return list(checkpoints)
        wanted = set(steps)
        return [c for c in checkpoints if c.step in wanted]

    def _resolve_targets(
        self,
        checkpoints: list[Checkpoint],
        destination: str,
        destination_folder_id: int,
        subfolder: Optional[str] = None,
    ) -> dict[str, tuple[str, str]]:
        """Contain and collision-check every destination before the first byte.

        Same rule as the mover: refuse the batch rather than import half a run
        and stop, because there is no undo for shelf operations.

        Returns:
            ``{source checkpoint path: (file target, file relpath)}``. The
            relpath is the one the shelf row records - the basename, under
            ``subfolder`` when there is one.
        """
        targets: dict[str, tuple[str, str]] = {}
        for checkpoint in checkpoints:
            name = os.path.basename(checkpoint.filename)
            relpath = f"{subfolder}/{name}" if subfolder else name
            try:
                # Containment (#776) on the write path, and **reachable**:
                # ``basename`` flattens the name and ``training_run_folder`` only ever
                # yields ``scandir`` entry names, but ``resolve_path_within``
                # calls ``realpath``, so a *symlink standing at the destination
                # filename* is refused here. A dangling one is refused **only**
                # here with a 4xx naming the run - ``os.path.exists`` below is
                # False for it, so the collision check waves it through, and
                # publication then refuses it as a taken name on the worker
                # thread. Asserted in ``tests/test_model_run_import.py``.
                target = resolve_path_within(destination, relpath)
            except ValueError as exc:
                raise MoveRefused(
                    f"{relpath!r} would be written outside the destination folder."
                ) from exc
            if any(target == planned for planned, _ in targets.values()):
                raise MoveRefused(
                    f"Two files in {os.path.dirname(checkpoint.path)} would both "
                    f"land on {relpath!r}."
                )
            if os.path.exists(target):
                raise MoveRefused(
                    f"{relpath} already exists in the destination folder. "
                    "Nothing was imported."
                )
            if self._hub.fetchone(
                "SELECT 1 FROM model_file WHERE model_folder_id = ? AND relpath = ?",
                (destination_folder_id, relpath),
            ):
                raise MoveRefused(
                    f"{relpath} is already registered in the destination folder. "
                    "Try again once its next scan has caught up."
                )
            targets[checkpoint.path] = (target, relpath)
        return targets

    def _create_stack(self, name: str) -> int:
        now = _utcnow()
        with self._hub.transaction() as conn:
            return int(
                conn.execute(
                    "INSERT INTO adapter_stack (name, created_at, updated_at) "
                    "VALUES (?, ?, ?)",
                    (name, now, now),
                ).lastrowid
            )

    # -- one file ---------------------------------------------------------

    def _import_one(
        self,
        checkpoint: Checkpoint,
        target: str,
        *,
        relpath: str,
        run,
        stack_id: int,
        position: int,
        destination_folder_id: int,
        delete_source: bool,
        training_run_id: Optional[int] = None,
        listed_run_dir: str,
    ) -> ImportOutcome:
        """copy → verify → register and commit → then unlink. No other order."""
        partial = target + PARTIAL_SUFFIX
        copied = file_signature(checkpoint.path)
        try:
            # The run folder, or a folder above it, swapped for a link since the
            # listing would bring the file of that name behind the link.
            run_dir = os.path.dirname(checkpoint.path)
            if real_path(run_dir) != listed_run_dir:
                raise ValueError(f"{run_dir} leads elsewhere since the run was listed.")
            # Resolved again here: the run was listed when the import was asked
            # for, and a link in it may lead outside the run by now.
            source = resolve_path_within(
                os.path.dirname(checkpoint.path), checkpoint.filename
            )
            written = copy_and_digest(source, partial)
            if file_digest(partial) != written:
                raise OSError(
                    f"Copy of {checkpoint.path} did not verify; the copy was "
                    "discarded and the original is untouched."
                )
            # Published rather than replaced, for the same reason the mover
            # publishes: the plan ran in the POST and this runs minutes later on
            # the worker thread, and a check followed by ``os.replace`` still
            # has a gap between them to lose a file in (#1012). ``SHELF_IO_LOCK``
            # keeps the other shelf operation out of that gap; the owner,
            # ComfyUI or a trainer is under no lock of ours. A symlink that
            # appeared at the name is refused too: publication never replaces an
            # existing name, whatever kind of thing is standing at it.
            published = os.lstat(partial)
            publish_no_clobber(partial, target)
            try:
                _fsync_directory(os.path.dirname(target))
            except OSError as exc:
                if discard_publication(target, published):
                    raise
                raise OSError(
                    f"{exc}. The copy at {target} could not be removed."
                ) from exc
        except (OSError, ValueError) as exc:
            discard_partial(partial)
            logger.error(
                "Importing %s into %s failed: %s. The run's file is untouched.",
                checkpoint.path,
                target,
                exc,
                exc_info=True,
            )
            return ImportOutcome(
                checkpoint.filename, checkpoint.step, STATUS_FAILED, detail=str(exc)
            )

        try:
            model_id = self._register(
                target,
                written,
                relpath=relpath,
                checkpoint=checkpoint,
                run=run,
                stack_id=stack_id,
                position=position,
                destination_folder_id=destination_folder_id,
                training_run_id=training_run_id,
            )
        except sqlite3.IntegrityError as exc:
            # The destination key was registered between ``_resolve_targets``
            # and this commit - a rescan, which is deliberately not under
            # ``SHELF_IO_LOCK``. Fail closed, exactly as the mover does: the
            # alternative repoints somebody else's location row at this file,
            # which is a silent overwrite of bookkeeping rather than of bytes.
            # Their row is left for the rescan that owns it; the copy discarded
            # here is unambiguously ours, because publication refuses a name
            # anything else was standing at.
            logger.error(
                "The destination key (folder %s, %r) was registered between the "
                "check and the commit; discarding the copy at %s and failing "
                "this file.",
                destination_folder_id,
                os.path.basename(target),
                target,
                exc_info=True,
            )
            discard_partial(target)
            return ImportOutcome(
                checkpoint.filename, checkpoint.step, STATUS_FAILED, detail=str(exc)
            )
        if delete_source:
            try:
                # The row names the copy by path: a folder on the way to it
                # swapped for a link to the run folder since the publication has
                # the row naming the run's file.
                require_as_planned(os.path.dirname(target))
            except OSError as exc:
                logger.error(
                    "Imported %s to %s, but the run keeps it: %s",
                    checkpoint.path,
                    target,
                    exc,
                )
            else:
                if not unlink_source(checkpoint.path, copied):
                    logger.warning(
                        "%s changed while it was being imported to %s; the run "
                        "keeps it, and the copy is on the shelf.",
                        checkpoint.path,
                        target,
                    )
        return ImportOutcome(
            checkpoint.filename, checkpoint.step, STATUS_IMPORTED, model_id=model_id
        )

    def _register(
        self,
        target: str,
        digest: str,
        *,
        relpath: str,
        checkpoint: Checkpoint,
        run,
        stack_id: int,
        position: int,
        destination_folder_id: int,
        training_run_id: Optional[int] = None,
    ) -> int:
        """Write the content row and the location row in one transaction.

        The header is parsed from the *destination* copy, which is the one the
        row will name. ``ON CONFLICT(sha256)`` because a run imported twice, or a
        file already on the shelf from somewhere else, is one model with two
        locations - the shelf's whole content/location split. On that path the
        curation already on the row is kept and only the run facts are filled in,
        ``training_run_id`` included: the first run to make the file keeps it.

        The run's own config supplies what the header often does not: 37 % of
        real adapters record no base model at all, and ai-toolkit's
        ``config.yaml`` names it exactly.
        """
        info = describe_adapter(target)
        size = os.path.getsize(target)
        mtime = os.stat(target).st_mtime_ns
        now = _utcnow()
        base_model = (info.base_model if info else None) or run.base_model
        # The other way round from the base model: `trigger_word` in the config
        # is the word the trainer was told to use, while the header's are every
        # tag in its frequency table.
        triggers = run.trigger_words or (info.trigger_words if info else None)
        with self._hub.transaction() as conn:
            conn.execute(
                "INSERT INTO model (file_kind, kind, sha256, display_name, "
                "filename, base_model, trigger_words, provenance, training_step, "
                "param_count, file_size, stack_id, stack_position, run_key, "
                "training_run_id, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(sha256) DO UPDATE SET "
                "display_name = COALESCE(model.display_name, excluded.display_name), "
                "base_model = COALESCE(model.base_model, excluded.base_model), "
                "trigger_words = COALESCE(model.trigger_words, excluded.trigger_words), "
                "training_step = COALESCE(model.training_step, excluded.training_step), "
                "stack_id = COALESCE(model.stack_id, excluded.stack_id), "
                "stack_position = COALESCE(model.stack_position, excluded.stack_position), "
                "run_key = COALESCE(model.run_key, excluded.run_key), "
                "training_run_id = COALESCE(model.training_run_id, excluded.training_run_id), "
                "file_size = excluded.file_size",
                (
                    # An adapter, always: a training run's output is what it
                    # trained, and the CHECK constraints demand a kind with it.
                    FILE_ADAPTER,
                    (info.kind if info else None) or "unknown",
                    digest,
                    run.name,
                    os.path.basename(target),
                    base_model,
                    json.dumps(triggers) if triggers else None,
                    PROVENANCE_TRAINED,
                    checkpoint.step,
                    info.param_count if info else None,
                    size,
                    stack_id,
                    position,
                    run.name,
                    training_run_id,
                    now,
                ),
            )
            model_id = int(
                conn.execute(
                    "SELECT id FROM model WHERE sha256 = ?", (digest,)
                ).fetchone()[0]
            )
            # **No ``ON CONFLICT`` on the location row.** ``ON CONFLICT(sha256)``
            # above is the content/location split doing its job - one model, two
            # places. This one is not: the destination key is checked free in
            # ``_resolve_targets``, so a conflict here can only mean a racing
            # writer took it, and ``DO UPDATE`` would repoint *their* row at
            # this file. Let the UNIQUE raise and let ``_import_one`` fail the
            # file closed.
            conn.execute(
                "INSERT INTO model_file (model_id, model_folder_id, relpath, "
                "state, seen_at, file_mtime) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    model_id,
                    destination_folder_id,
                    relpath,
                    STATE_PRESENT,
                    now,
                    mtime,
                ),
            )
        return model_id
