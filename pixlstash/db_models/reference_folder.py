import json
from typing import Optional, List, TYPE_CHECKING

from sqlalchemy import Boolean, Column
from sqlmodel import Field, Relationship

from pixlstash.pixl_logging import get_logger
from .library import LibraryScoped

if TYPE_CHECKING:
    from .picture import Picture

logger = get_logger(__name__)


class ReferenceFolderStatus:
    PENDING_MOUNT = "pending_mount"
    ACTIVE = "active"
    MOUNT_ERROR = "mount_error"


class ReferenceFolder(LibraryScoped, table=True):
    """A user-configured external folder indexed in place by PixlStash.

    Attributes:
        id: Primary key.
        folder: Absolute host-side path to the folder root.
        host_path: Host-side bind source for Docker helpers.
            For Docker installs this should be the real host folder that is
            mounted to ``folder`` inside the container.
        label: User-visible name; defaults to the last path component.
        allow_delete_file: When True, deleting a picture via the UI also
            removes the source file from disk.
        sync_descriptions: When True, description changes made in PixlStash are
            written back to a description sidecar file next to each image (and
            external edits are read back in).
        sync_tags: When True, tag changes made in PixlStash are written back to
            a tags sidecar file next to each image (and external edits are read
            back in).
        description_suffix: Filename suffix for description sidecars, applied to
            the image stem (e.g. ``_description.txt`` → ``image_description.txt``).
            NULL means "not explicitly configured"; callers fall back to the
            module default and legacy detection.
        tags_suffix: Filename suffix for tags sidecars (e.g. ``_tags.txt``).
            NULL means "not explicitly configured".
        status: Lifecycle state - pending_mount, active, or mount_error.
        last_scanned: Unix timestamp of the last completed scan pass.
        pending_reimport: One-shot flag marking a *deliberate* folder (re-)add.
            Set to True only by the reference-folder create endpoint; the next
            scan that completes treats this folder as an explicit re-import -
            overriding the permanent-deletion ledger for files found on disk and
            clearing their ``deleted_file_log`` rows so restore can resurface
            them - then clears the flag. No routine path (sync-toggle, rename,
            relocate, mount-recovery, watcher, periodic re-scan) ever sets it, so
            a routine scan can never trigger the ledger override. Defaults to
            False, so every pre-existing folder is inert.
        mount_points: JSON list of the mount points the scan has seen at or
            below the folder, relative to it (``"."`` is the folder itself).
            An unplugged drive leaves its mount point looking like an ordinary
            folder, so this record is what tells "the drive is away" from "its
            files were deleted". Only ever added to. NULL until a scan finds one.
    """

    __tablename__ = "reference_folder"

    id: Optional[int] = Field(default=None, primary_key=True)
    folder: str = Field(index=True)
    host_path: Optional[str] = Field(default=None)
    label: str = Field(default="")
    allow_delete_file: bool = Field(default=False)
    # When True, description/tag changes made in PixlStash are written back to
    # the picture's sidecar files so the folder stays in sync with the database.
    # The two types are independent: each has its own toggle and filename suffix.
    sync_descriptions: bool = Field(default=False)
    sync_tags: bool = Field(default=False)
    description_suffix: Optional[str] = Field(default=None)
    tags_suffix: Optional[str] = Field(default=None)
    status: str = Field(default=ReferenceFolderStatus.PENDING_MOUNT, index=True)
    last_scanned: Optional[float] = Field(default=None)
    pending_reimport: bool = Field(
        default=False,
        sa_column=Column(
            "pending_reimport",
            Boolean,
            nullable=False,
            server_default="0",
        ),
    )

    layout: Optional[str] = Field(default=None)
    layout_unfiled: Optional[str] = Field(default=None)
    mount_points: Optional[str] = Field(default=None)

    pictures: List["Picture"] = Relationship(back_populates="reference_folder")


def parse_mount_points(value: Optional[str]) -> set[str]:
    """The relative paths a ``ReferenceFolder.mount_points`` value records.

    A value that does not parse records nothing, and is logged: the column is
    only ever written by the scan, so a bad one came from somewhere else.
    """
    if not value:
        return set()
    try:
        parsed = json.loads(value)
    except ValueError as exc:
        logger.warning("Ignoring unreadable mount_points %r: %s", value, exc)
        return set()
    if not isinstance(parsed, list):
        logger.warning("Ignoring mount_points %r: not a list", value)
        return set()
    # A path with a NUL names nothing, and looking it up raises.
    return {p for p in parsed if isinstance(p, str) and p and "\x00" not in p}
