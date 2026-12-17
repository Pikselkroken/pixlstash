"""The folder-mapping commit that has not finished, so a restart can finish it.

A commit has two phases and only one of them is atomic. Indexing writes a
picture row per file over many transactions; assigning creates the projects,
people, sets and tags and links every picture to them in a single one. Kill the
app between them - the owner quits, the machine sleeps, the desktop shell
restarts the backend - and the library is left half made: some pictures
indexed, nothing organised, and no record anywhere that the owner ever asked
for the rest. The screen that would ask again is gone with the process, because
the read and the accepted assignments only ever lived in server memory.

One row here is that record. It is written before the commit thread starts and
settled inside the assigning transaction itself, so the two cannot disagree:
either the assignments landed and this row says ``done`` in the same commit, or
neither happened and it still says ``pending`` for the next start-up to pick up.

**At most one row is ``pending``, and it is always the newest.** That is the
same single-slot rule the commit endpoint enforces in memory
(``server.folder_structure_commit``), but memory is not enough on its own: a
commit that FAILS leaves its record pending on purpose and clears the in-memory
slot, so the owner can accept a second mapping while the first is still on
file. `record_pending_commit` therefore marks every older pending row
:data:`STATE_SUPERSEDED` as it writes the new one. Without that the newest is
resumed first and the older one is resumed at the start-up after it, filing
pictures under the folders the owner has already re-mapped.

Settled rows are kept: they are the answer to "what happened to that import",
and there are only ever a handful.
"""

from datetime import datetime, timezone
from typing import Optional

from sqlmodel import Field
from .library import LibraryScoped

#: Written, not yet finished. The only state a start-up resumes.
STATE_PENDING = "pending"
#: The assigning transaction committed. Set inside that same transaction.
STATE_DONE = "done"
#: The owner aborted it. Never resumed; whatever was indexed stays indexed.
STATE_ABANDONED = "abandoned"
#: The owner chose "organise later": indexing ran to the end, the mapping was
#: deliberately not applied. Distinct from ``done`` because the library is
#: usable but unorganised, and from ``abandoned`` because nothing was refused.
STATE_DEFERRED = "deferred"
#: A newer mapping was accepted while this one was still unfinished, so this
#: one is not what the owner wants any more. Never resumed - see the
#: newest-wins rule below.
STATE_SUPERSEDED = "superseded"

SETTLED_STATES = (STATE_DONE, STATE_ABANDONED, STATE_DEFERRED, STATE_SUPERSEDED)


def _now() -> datetime:
    return datetime.now(timezone.utc)


class FolderMappingCommit(LibraryScoped, table=True):
    """One accepted folder mapping, durable from the moment it is accepted.

    Attributes:
        id: Primary key.
        task_id: The id the client polls. Kept across a resume so a client that
            remembers it can reattach to the resumed run.
        root_path: The folder that was read, absolute.
        mode: ``reference`` or ``local_import`` - which of the two commit paths
            this was, recorded because they index differently and a resume must
            take the same one.
        label: The reference folder's label, when the owner gave one.
        expected_pictures: The read's own count, the progress total.
        captions: The owner's answer to the read's caption-file patterns as
            JSON, in the wire form ``parse_captions`` reads. ``"null"`` is
            no answer at all (the import probes the known conventions);
            ``"[]"`` is an answer of nothing and reads no caption file.
        assignments: The accepted mapping as JSON, in the wire form
            ``folder_structure_commit_service.parse_assignments`` reads. Stored
            rather than re-derived: the read that produced it is gone after a
            restart, and re-running it would cost the same half hour again and
            could propose something else. ``[]`` is an "organise later" commit -
            index everything, decide what the folders mean another day.
        stage: Last stage reported (``registering`` / ``indexing`` /
            ``assigning``). Informational - a resume re-runs from the start of
            its phase, since indexing is idempotent by ``file_path`` and
            assigning is one transaction.
        state: :data:`STATE_PENDING`, :data:`STATE_DONE`,
            :data:`STATE_ABANDONED`, :data:`STATE_DEFERRED` or
            :data:`STATE_SUPERSEDED`.
        started_at: When the commit was first accepted.
        updated_at: When this row last changed.
    """

    __tablename__ = "folder_mapping_commit"

    id: Optional[int] = Field(default=None, primary_key=True)
    task_id: str = Field(index=True)
    root_path: str
    mode: str
    label: Optional[str] = None
    expected_pictures: int = 0
    assignments: str = "[]"
    captions: str = "null"
    stage: str = "registering"
    state: str = Field(default=STATE_PENDING, index=True)
    started_at: datetime = Field(default_factory=_now)
    updated_at: datetime = Field(default_factory=_now)
