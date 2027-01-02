"""Backfill ``Picture.metadata_hash`` on rows that have none.

A row's hash is NULL when it was reset (a migration that changes what the hash
covers resets the whole column) and no write has stamped it since. A snapshot
stores such rows' hashes too, but all of them in its one writer transaction;
storing them here, a batch at a time at low priority, keeps that work out of
the first snapshot after an upgrade.

The hashes are computed inside the write transaction, on the writer thread, so
they are of the rows as stored when they land: one computed in a read session
could be overtaken by an edit before it was written.
"""

from sqlalchemy import bindparam, update

from pixlstash.database import DBPriority, _compute_picture_metadata_hashes
from pixlstash.db_models.picture import Picture
from pixlstash.tasks.base_task import BaseTask, TaskPriority


class MetadataHashBackfillTask(BaseTask):
    """Compute and store ``metadata_hash`` for a batch of pictures."""

    # One call of the batched helper, which holds every picture it reads
    # (embedding blobs included) until it returns; the same bound the snapshot
    # manifest uses.
    BATCH_SIZE = 500

    @property
    def priority(self) -> TaskPriority:
        return TaskPriority.LOW

    def __init__(self, database, picture_ids: list[int]):
        super().__init__(
            task_type="MetadataHashBackfillTask",
            params={"picture_ids": picture_ids, "batch_size": len(picture_ids)},
        )
        self._db = database

    def _run_task(self):
        written = self._db.run_task(
            MetadataHashBackfillTask._persist_hashes,
            self.params["picture_ids"],
            priority=DBPriority.LOW,
        )
        return {"changed_count": written}

    @staticmethod
    def _persist_hashes(session, picture_ids: list[int]) -> int:
        """Hash *picture_ids* and store each digest, in one transaction."""
        hashes = _compute_picture_metadata_hashes(session, picture_ids)
        if not hashes:
            return 0
        # Core table, not the ORM mapper: the after-flush hook does not fire
        # again, and the explicit WHERE bindparam stays out of the ORM's
        # bulk-by-primary-key path (as the hook itself writes).
        table = Picture.__table__
        session.execute(
            update(table)
            .where(table.c.id == bindparam("_pid"))
            .values(metadata_hash=bindparam("_hash")),
            [{"_pid": pid, "_hash": digest} for pid, digest in hashes.items()],
        )
        session.commit()
        return len(hashes)
