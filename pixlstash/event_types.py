from enum import auto, Enum


class EventType(Enum):
    CHANGED_PICTURES = auto()
    PICTURE_IMPORTED = auto()
    PLUGIN_PROGRESS = auto()
    CHANGED_TAGS = auto()
    CHANGED_CHARACTERS = auto()
    CHANGED_DESCRIPTIONS = auto()
    CHANGED_FACES = auto()
    QUALITY_UPDATED = auto()
    CLEARED_TAGS = auto()
    SNAPSHOT_CREATED = auto()
    SNAPSHOT_DELETED = auto()
    RESTORE_STARTED = auto()
    RESTORE_COMPLETED = auto()
    RESTORE_FAILED = auto()
    # The active library changed underneath every connected client. Their view
    # now describes a library the server is no longer serving, and picture ids
    # do not carry across, so the only honest response is a full reload.
    LIBRARY_SWITCHED = auto()
    # A GPU task ran out of VRAM and is being retried (or has given up). The
    # only event here that carries no picture ids: it describes the machine,
    # not the library, and the SPA renders it as a warning toast.
    VRAM_OOM = auto()
    # A reference-folder scan queued one or more moves the owner made outside
    # PixlStash for reconciliation (v1.11 Phase 5). The sidebar strip listens
    # for this to appear a few seconds after the moves stop, rather than
    # polling; the count itself is re-fetched from GET /moves/pending, this
    # event only says "look again".
    EXTERNAL_MOVES_PENDING = auto()
    # A workflow changed: imported, edited, merged or split, or a saved recipe
    # written (v1.12 B4, #1623). A "look again" signal like
    # EXTERNAL_MOVES_PENDING - it names the workflow ids it touched and why,
    # and the client re-fetches GET /workflows rather than trusting a card
    # carried on the wire.
    CHANGED_WORKFLOWS = auto()
    # Models were moved onto the shelf from the watched Downloads folder. A
    # "look again" nudge for the shelf and the sidebar's `new` tag on Models;
    # it names the model ids and carries no row.
    MODELS_ARRIVED = auto()
    # A VRAM lease changed state (waiting, granted, released), PixlStash work
    # was paused to make room, or a lease carries a new warning. Machine-level
    # like VRAM_OOM; the SPA re-reads ``resources`` on GET /workers/progress.
    RESOURCE_LEASE = auto()
    # Delete forever purged pictures whose files it did not confirm removed, so
    # those files may still be on disk. Sent after the removal, which runs once
    # the response has gone; carries a count, and the server log names the
    # files and why each stayed.
    PURGE_FILES_KEPT = auto()
