import base64
import hashlib
import json
import sys
import numpy as np

from dataclasses import dataclass
from datetime import datetime

from enum import Enum, auto, IntEnum
from sqlalchemy import Float, Index, Select, String, desc, func, or_, text
from sqlalchemy.orm import aliased, load_only, selectinload
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.types import LargeBinary
from sqlmodel import (
    Boolean,
    Column,
    Field,
    Integer,
    Relationship,
    exists,
    select,
    Session,
    UTCDateTime,
)
from typing import ClassVar, Optional, List, Union, TYPE_CHECKING

from .character import Character
from .entity_project import (
    character_in_no_project,
    character_in_project,
    picture_set_in_no_project,
    picture_set_in_project,
)
from .face import Face
from .picture_project import PictureProjectMember
from .picture_set import PictureSet, PictureSetMember
from .picture_stack import PictureStack
from .quality import Quality
from .guest_score import GuestScore
from .tag import Tag
from .tag_prediction import TagPrediction

from pixlstash.pixl_logging import get_logger
from pixlstash.utils.sql_chunking import SQLITE_ID_CHUNK, chunked
from .library import LibraryScoped

if TYPE_CHECKING:
    from .character import Character
    from .detection import Detection
    from .picture_likeness import PictureLikeness
    from .project import Project
    from .reference_folder import ReferenceFolder


# Configure logging for the module
logger = get_logger(__name__)


# Class for sorting mechanisms (replaces Enum)
class SortMechanism:
    class Keys(Enum):
        DATE = auto()
        IMPORTED_AT = auto()
        SCORE = auto()
        CHARACTER_LIKENESS = auto()
        LIKENESS_GROUPS = auto()
        IMAGE_SIZE = auto()
        SMART_SCORE = auto()
        TEXT_CONTENT = auto()
        STACK_UPDATED_AT = auto()
        RANDOM = auto()

    # The random order works mod this prime (2**31 - 1), so every product
    # stays below 2**62 and SQLite keeps integer arithmetic.
    RANDOM_PRIME = 2_147_483_647

    MECHANISMS = {
        Keys.DATE: {
            "field": "created_at",
            "description": "Date Created",
        },
        Keys.IMPORTED_AT: {
            "field": "imported_at",
            "description": "Date Imported",
        },
        Keys.SCORE: {
            "field": "score",
            "description": "Score",
        },
        Keys.SMART_SCORE: {
            "field": "smart_score",
            "description": "Smart Score",
        },
        Keys.IMAGE_SIZE: {
            "field": None,  # Special case, not a direct field
            "description": "Image Size",
        },
        Keys.TEXT_CONTENT: {
            "field": None,  # Special case, requires Quality join
            "description": "Text Content",
        },
        Keys.STACK_UPDATED_AT: {
            "field": None,  # Special case, orders through PictureStack
            "description": "Recently changed stacks",
        },
        Keys.RANDOM: {
            "field": None,  # Special case, a seeded hash of the picture id
            "description": "Random",
        },
        Keys.CHARACTER_LIKENESS: {
            "field": "character_likeness",
            "description": "Similarity to ...",
        },
        Keys.LIKENESS_GROUPS: {
            "field": "id",
            "description": "Likeness Groups ...",
        },
    }

    def __init__(self, key, descending: bool = True, seed: int = 0):
        self.key = key
        self.descending = descending
        self.seed = seed

    @property
    def field(self):
        return self.MECHANISMS[self.key]["field"]

    def random_key(self, id_column) -> ColumnElement:
        """The random order's sort key for *id_column*, fixed by the seed.

        A random cubic polynomial over the integers mod a prime: a 4-wise
        independent hash (Carter and Wegman), written with Horner's rule so
        SQL can compute it. The same seed gives the same order on every page
        and reload; another seed gives an unrelated order. Two ids can share
        a key, so callers break ties by id.
        """
        digest = hashlib.blake2b(str(self.seed).encode(), digest_size=32).digest()
        prime = self.RANDOM_PRIME
        a0, a1, a2, a3 = (
            int.from_bytes(digest[i : i + 8], "little") % prime for i in range(0, 32, 8)
        )
        x = id_column % prime
        return ((((a3 * x + a2) % prime) * x + a1) % prime * x + a0) % prime

    @classmethod
    def all(cls):
        mechanisms = []
        for key, data in cls.MECHANISMS.items():
            data = {"key": str(key.name), **data}
            mechanisms.append(data)
        return mechanisms

    @classmethod
    def from_string(
        cls, key_string: str, descending: bool = True, seed: int = 0
    ) -> "SortMechanism":
        # Try by name
        if key_string in cls.Keys.__members__:
            return SortMechanism(cls.Keys[key_string], descending=descending, seed=seed)

        raise ValueError(f"{key_string!r} is not a valid SortMechanism")


class LikenessParameter(IntEnum):
    SIZE_BIN = 0
    BRIGHTNESS = 1
    CONTRAST = 2
    EDGE_DENSITY = 3
    NOISE_LEVEL = 4
    ASPECT_RATIO = 5
    PHASH_PREFIX = 6
    DATE = 7
    COLORFULNESS = 8
    LUMINANCE_ENTROPY = 9
    DOMINANT_HUE = 10


LIKENESS_PARAMETER_SENTINEL = -1.0

# The way a picture file is read into colours. 1: a CMYK file through its
# profile, a transparent one over white, 16-bit grey scaled to 8 bits. Raise it
# only with a migration that sets ``decode_version`` to NULL where it matters.
DECODE_VERSION = 1

# Sentinel marking "no project_id filter supplied" in Picture.find, so a real
# project_id of None (the unassigned scope) can be told apart from absence.
_NO_PROJECT_SCOPE = object()


def _default_likeness_parameters() -> np.ndarray:
    return np.full(
        len(LikenessParameter), LIKENESS_PARAMETER_SENTINEL, dtype=np.float32
    )


class ExportType(Enum):
    FULL = "full"
    FACE = "face"

    @classmethod
    def from_string(cls, value: str) -> "ExportType":
        d = (value or "").lower()
        for member in cls:
            if member.value == d:
                return member
        return cls.FULL


def _scope_predicates_for_leaders(
    *,
    file_path_prefix: Optional[str] = None,
    face_filter: Optional[str] = None,
    favourite_only: bool = False,
    colour_filter: Optional[List[str]] = None,
    created_from: Optional[datetime] = None,
    created_before: Optional[datetime] = None,
) -> list:
    """The intrinsic narrowings a stack-leader collapse has to know about.

    Compiled from :class:`~pixlstash.utils.query.predicate_filter.PredicateFilter`
    rather than restated, so the clause that decides which member represents the
    stack is character-for-character the clause that decides which members show.
    A second spelling is how the leader and the members get to disagree.

    Only the predicates that can hide a stack's global position-0 member belong
    here. A score range or a tag filter can too, in principle - they are left
    out deliberately, because both are already applied to every member and a
    stack whose every member fails them has no row to show either way. A FOLDER
    and a FACE facet are different: they are *where the picture is* and *what is
    in it*, and a stack routinely straddles both. "Favourites only" is the same
    kind: the heart is often on a variant, not the cover, and that stack must
    still show, represented by its favourite.
    """
    from pixlstash.utils.query.predicate_filter import PredicateFilter

    predicates: list = []
    if file_path_prefix is not None:
        predicates += PredicateFilter(
            file_path_prefix=file_path_prefix
        ).file_path_prefix_predicates()
    if face_filter in ("with_face", "without_face"):
        predicates += PredicateFilter(face_filter=face_filter).face_predicates()
    if favourite_only:
        predicates += PredicateFilter(favourite_only=True).favourite_predicates()
    if colour_filter:
        # The same kind as the heart: the blue picture of a stack is often a
        # variant, and its stack must still show, represented by it (#2151).
        predicates += PredicateFilter(colour_filter=colour_filter).colour_predicates()
    # The same kind again: a stack's members are often made on different days,
    # and a stack with one inside the range must show, represented by it.
    predicates += PredicateFilter(
        created_from=created_from, created_before=created_before
    ).created_predicates()
    return predicates


def _picture_id_filter(session, ids, *, repeated: bool):
    """Return an ``id`` filter value one statement can test for any number of ids.

    A list, tuple or set becomes a list of ints; an entry that is not an
    integer is dropped, since it matches no picture. A list longer than
    ``SQLITE_ID_CHUNK`` would pass SQLite's bound-variable limit, so it is
    written to a temp table and a SELECT over that table is returned.
    ``repeated`` says the statement tests the ids more than once (the
    stack-leader and ComfyUI member tests repeat the scope), so the ids always
    go to the table then. A scalar id or a SELECT is returned unchanged.
    """
    if not isinstance(ids, (list, tuple, set, frozenset)):
        return ids
    id_list: list[int] = []
    for raw in ids:
        try:
            id_list.append(int(raw))
        except (TypeError, ValueError):
            logger.warning(
                "Ignoring picture id %r in an id filter: it is not an integer, "
                "so it matches no picture",
                raw,
            )
    if not repeated and len(id_list) <= SQLITE_ID_CHUNK:
        return id_list
    # Imported lazily: pixlstash.utils.service imports the export utilities,
    # which import this module.
    from pixlstash.utils.service.scope_table import scope_id_subquery

    return scope_id_subquery(session, id_list, name="_pixlstash_find_id_scope")


@dataclass(frozen=True)
class AssignmentScope:
    """What a scoped token can see of the assignments behind "unassigned".

    Whether a picture is in No character, In no set or the Inbox is decided by
    its named faces, its set memberships and those of its stack mates. For a
    resource-scoped token each of those counts only when the token can see it,
    so the views cannot tell the token about a person, a set or a picture
    outside its scope. ``None`` in place of a scope (the owner, a whole-library
    token) keeps the unrestricted rule.

    Attributes:
        picture_ids: The token's pictures. Only these stack members can make a
            stack assigned.
        set_ids: The sets the token can see. Membership of any other set does
            not count; empty means the token sees no set at all.
        character_ids: The characters the token can see. A face named as any
            other character does not count.
    """

    picture_ids: frozenset[int]
    set_ids: frozenset[int]
    character_ids: frozenset[int]


class Picture(LibraryScoped, table=True):
    ExportType: ClassVar[type["ExportType"]] = ExportType
    # Left out of ``metadata_fields()`` (#1197): a screenshot's words and boxes
    # run to kilobytes, which every metadata and search row would carry.
    # ``GET /pictures/{id}/text`` serves them shaped; the generic
    # ``GET /pictures/{id}/{field}`` reader still returns the raw columns, under
    # the same picture scope.
    OCR_FIELDS: ClassVar[frozenset] = frozenset({"ocr_text", "ocr_words"})
    # The import confirm's private cache (``import_dedup_service``), not a
    # fact about the picture: left out of ``metadata_fields()`` so it rides no
    # listing or metadata payload. The raw by-name field reader still serves
    # it, like every column (``utils/field_allowlist.py``).
    FULL_SHA_FIELDS: ClassVar[frozenset] = frozenset({"full_sha", "full_sha_stat"})
    id: int = Field(default=None, primary_key=True)
    file_path: Optional[str] = None
    description: Optional[str] = None
    format: Optional[str] = None
    # RAW, un-rotated pixel dimensions as stored in the file. They do NOT swap
    # when the EXIF orientation changes - an in-place rotate rewrites one tag and
    # copies every pixel byte through, so the stored bitmap keeps its shape.
    width: Optional[int] = None
    height: Optional[int] = None
    # The EXIF orientation (1-8) the file on disk currently carries, mirrored
    # here so it can be read without opening the file. It is a *mirror*, not the
    # source of truth: the file is. The column exists because
    # ``capture_state_in_session`` runs for every recorded operation, and reading
    # the tag off disk there would make a 2,700-row tag edit do 5,400 file opens
    # on the single DB writer thread. NULL means "not yet read" -
    # ``MissingOrientationFinder`` backfills it.
    orientation: Optional[int] = Field(default=None)
    size_bytes: Optional[int] = None
    size_bin_index: Optional[int] = Field(default=None, index=True)
    created_at: Optional[datetime] = Field(
        default=None, sa_column=Column("created_at", type_=UTCDateTime(), nullable=True)
    )
    imported_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column("imported_at", type_=UTCDateTime(), nullable=True, index=True),
    )
    text_embedding: Optional[np.ndarray] = Field(
        sa_column=Column("text_embedding", LargeBinary, default=None, nullable=True)
    )
    image_embedding: Optional[np.ndarray] = Field(
        sa_column=Column("image_embedding", LargeBinary, default=None, nullable=True)
    )
    likeness_parameters: Optional[np.ndarray] = Field(
        default_factory=_default_likeness_parameters,
        sa_column=Column(
            "likeness_parameters", LargeBinary, default=None, nullable=True
        ),
    )
    perceptual_hash: Optional[str] = Field(
        default=None,
        sa_column=Column("perceptual_hash", String, default=None, nullable=True),
    )
    # A thumbnail is ONE aspect-ratio-preserving bitmap of the whole frame.
    # ``thumbnail_width`` / ``thumbnail_height`` are its stored pixel dimensions
    # on disk; the frontend lays out a justified grid from them and the
    # batch-thumbnail endpoint maps face/detection overlays into this bitmap
    # space. NULL until the picture is processed.
    thumbnail_width: Optional[int] = Field(default=None)
    thumbnail_height: Optional[int] = Field(default=None)
    # The face-weighted SQUARE crop rectangle WITHIN the bitmap, in bitmap
    # pixels (origin top-left). ``square_crop_side == min(thumbnail_width,
    # thumbnail_height)`` except for extreme panoramas. The frontend crops the
    # bitmap to this rectangle to render a square cell, so mode switching is
    # instant and never re-generates the bitmap.
    square_crop_x: Optional[int] = Field(default=None)
    square_crop_y: Optional[int] = Field(default=None)
    square_crop_side: Optional[int] = Field(default=None)
    score: Optional[int] = None
    # The owner's heart beside the score. Stored with the picture rather than
    # in the hub's ``favourite`` table (models and workflows) because the grid
    # is paged by the server: "Favourites only" has to run in this query.
    favourite: bool = Field(
        default=False,
        sa_column=Column("favourite", Boolean, nullable=False, server_default="0"),
    )
    aesthetic_score: Optional[float] = None
    smart_score: Optional[float] = Field(default=None, index=True)
    text_score: Optional[float] = Field(default=None, index=True)
    # Whether the picture looks like its prompt AT ALL: the fraction of a fixed
    # bank of unrelated texts its CLIP image embedding is less similar to than
    # to ``comfyui_positive_prompt`` (``pixlstash/scoring/prompt_match.py``).
    # A sanity check for total failures, never a quality score. NULL when there
    # is no prompt or it is not computed yet; -1.0 when it could not be.
    prompt_match: Optional[float] = Field(default=None)
    # Text read out of the picture (#1197), words joined by spaces and lines by
    # newlines. NULL means not read; "" means read and nothing found. Kept out
    # of ``description`` so the caption embedding stays about meaning, and out
    # of tags so the tag board and review queue never see it.
    ocr_text: Optional[str] = Field(default=None)
    # The same words with their boxes, as JSON lines of words:
    # ``[[{"text": str, "box": [x, y, w, h]}, ...], ...]``, the box in fractions
    # of the picture as displayed (orientation applied). NULL whenever
    # ``ocr_text`` is.
    ocr_words: Optional[str] = Field(default=None)
    # The colour summary (#2151): a JSON array of 12 percentages in the swatch
    # order of ``pixlstash.utils.image_processing.colour_shares.SWATCHES``, each
    # to one decimal, summing to 100. NULL = not computed yet (``MissingColourSharesFinder``);
    # A thumbnail that cannot be read leaves it NULL and the picture in the
    # unprocessable-image registry until that file changes.
    colour_shares: Optional[str] = Field(default=None)
    pixel_sha: Optional[str] = Field(default=None, index=True)
    # Full-file SHA-256, cached so an import confirming a ``pixel_sha`` candidate
    # need not re-read the library file. Trusted only while the file's
    # ``full_sha_stat`` (``size:mtime_ns:ctime_ns:inode``, taken before the
    # read) still matches; filled lazily, NULL means "read the file".
    full_sha: Optional[str] = Field(default=None)
    full_sha_stat: Optional[str] = Field(default=None)
    # The drawn-face pass (``MissingDrawnFaceFinder``): the version of the anime
    # face detector that has looked at this picture's faces, NULL = not yet.
    # Set on videos too, which the pass skips.
    drawn_faces_checked: Optional[int] = Field(default=None)
    # The reading of the file (``DECODE_VERSION``) that the thumbnail and the
    # measured columns were made with. NULL = added by a build from before the
    # column, so ``MissingDecodeCheckFinder`` still has to look at the file. An
    # explicit column, because SQLModel would give it the default too and a row
    # merged from an old snapshot would then be stored as read right.
    decode_version: Optional[int] = Field(
        default=DECODE_VERSION, sa_column=Column("decode_version", Integer)
    )
    deleted: bool = Field(default=False, index=True)
    # When the picture was soft-deleted to the scrapheap (UTC). Stamped on the
    # False -> True transition and cleared on restore, so it always describes the
    # CURRENT stay in the scrapheap. It is the clock the retention auto-purge
    # runs on (see pixlstash/services/scrapheap_service.py); a soft-deleted row
    # with deleted_at IS NULL is never auto-purged (fail-closed).
    deleted_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column("deleted_at", type_=UTCDateTime(), nullable=True, index=True),
    )
    # Set to ``deleted_at`` when a sweep moved the picture to the scrapheap
    # because its file vanished from a folder that could be read (see
    # ``scrapheap_vanished_pictures_in_session``). While the two still match,
    # the scan restores the picture once its file is back at its path, so the
    # retention purge never removes a file the owner put back. A later restore
    # clears it; an older build that does not clear it leaves a stale value
    # that no longer equals ``deleted_at``, which reads as "not vanished".
    vanished_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column("vanished_at", type_=UTCDateTime(), nullable=True),
    )
    stack_id: Optional[int] = Field(
        default=None, foreign_key="picturestack.id", index=True
    )
    stack_position: Optional[int] = Field(default=None, index=True)
    original_file_name: Optional[str] = Field(
        default=None,
        sa_column=Column("original_file_name", String, default=None, nullable=True),
    )
    comfyui_positive_prompt: Optional[str] = Field(
        default=None,
        sa_column=Column(
            "comfyui_positive_prompt", String, default=None, nullable=True
        ),
    )
    # JSON-serialised list[str] of checkpoint / UNET names used at generation time.
    # NULL means this picture has never been checked for ComfyUI metadata;
    # "[]" is the sentinel meaning checked but no models found.
    comfyui_models: Optional[str] = Field(
        default=None,
        sa_column=Column("comfyui_models", String, default=None, nullable=True),
    )
    # JSON-serialised list[str] of LoRA names used at generation time.
    # NULL means this picture has never been checked for ComfyUI metadata;
    # "[]" is the sentinel meaning checked but no LoRAs found.
    comfyui_loras: Optional[str] = Field(
        default=None,
        sa_column=Column("comfyui_loras", String, default=None, nullable=True),
    )
    # The two workflow-library keys (``services/workflow_hash.py``), stored as
    # plain text because the rows they name live in the HUB: content-addressed,
    # so there is no foreign key across the database boundary and a hash the
    # attached hub has never seen is reported as unknown rather than as an error.
    workflow_topology_hash: Optional[str] = Field(
        default=None,
        sa_column=Column(
            "workflow_topology_hash", String, default=None, nullable=True, index=True
        ),
    )
    workflow_structural_hash: Optional[str] = Field(
        default=None,
        sa_column=Column(
            "workflow_structural_hash", String, default=None, nullable=True, index=True
        ),
    )
    # The third tier: that recipe with ONE set of parameters, the prompt
    # included and the seed excluded (a generation is an instance plus a seed).
    # Two pictures share an instance exactly when they share this value, which
    # is what "Partially" asks, and the join to the hub's per-library
    # ``workflow_recipe_instance`` row and this picture's ``generation``.
    workflow_instance_hash: Optional[str] = Field(
        default=None,
        sa_column=Column(
            "workflow_instance_hash", String, default=None, nullable=True, index=True
        ),
    )
    # The workflow a run of which made this picture, or NULL: a MANUAL one
    # (``manual:<uuid>``, a hub row), or an automatic one the owner has saved
    # over (``auto:<digest>`` with a ``workflow_version``, #1849). Written
    # once, by the import of that run's outputs; filing is exclusive, so such
    # a picture counts on that workflow and not on the automatic one its
    # graph is in - while the workflow lives. Delete it and the picture falls
    # back, with no write here (the reads take the hub's list of live ids).
    run_workflow_id: Optional[str] = Field(
        default=None,
        sa_column=Column(
            "run_workflow_id", String, default=None, nullable=True, index=True
        ),
    )
    # Which version of ``run_workflow_id``'s document made it (hub
    # ``workflow_version.version``): the one a PixlStash Run submitted, or for
    # a picture made in ComfyUI the version its embedded editor workflow equals
    # by content. NULL is "not known": an automatic workflow, an older picture,
    # or a ComfyUI graph with edits no version holds. Written once. The version
    # may since have been pruned from the hub; the number still says which.
    run_workflow_version: Optional[int] = Field(default=None)
    # The scanned-marker, and the re-hash selector when the rule changes.
    # NULL means never scanned; set means scanned, with ALL THREE
    # `workflow_*_hash` columns above NULL when the picture carried no
    # executable graph -- which is the ordinary case for
    # roughly a third of a real library, so without this third state the
    # backfill re-reads that third on every run, forever. Same convention as
    # `comfyui_models` above, but a magic string is the wrong sentinel for a
    # hash column.
    workflow_hash_version: Optional[str] = Field(
        default=None,
        sa_column=Column("workflow_hash_version", String, default=None, nullable=True),
    )
    project_id: Optional[int] = Field(
        default=None, foreign_key="project.id", index=True
    )
    tag_uncertainty: Optional[float] = Field(default=None, index=True)
    anomaly_tag_uncertainty: Optional[float] = Field(default=None, index=True)
    # Set by the character-assignment endpoint when picture_ids are provided but
    # face extraction has not yet run.  Cleared (and the best face assigned) when
    # FaceExtractionTask completes for the picture.
    pending_character_id: Optional[int] = Field(default=None, index=True)
    # Set on T2I-generated pictures when the prompt was associated with a source
    # picture.  SourceFaceLikenessTask compares face embeddings against the source
    # faces and assigns character IDs where cosine similarity >= 0.7, then clears
    # this field to mark the picture as processed.
    source_picture_id: Optional[int] = Field(
        default=None, foreign_key="picture.id", index=True
    )
    reference_folder_id: Optional[int] = Field(
        default=None, foreign_key="reference_folder.id", index=True
    )
    # When the layout engine should next ask whether this picture's folder is
    # still true (a Unix timestamp), or NULL for "there is nothing to ask".
    # Written by the assignment-change hook in ``database.py`` and cleared by
    # ``LayoutMoveTask``; the debounce IS this column, because a second change
    # pushes the stamp out again and a remove-then-add therefore settles into
    # one move rather than two via the unfiled folder. Indexed because the
    # finder's only query is "anything due yet?" against a table where the
    # answer is almost always no.
    layout_check_due_at: Optional[float] = Field(default=None, index=True)
    # Absolute path to the import-folder root that produced this picture.
    # NULL for pictures imported through other workflows.
    import_source_folder: Optional[str] = Field(
        default=None,
        sa_column=Column(
            "import_source_folder",
            String,
            default=None,
            nullable=True,
            index=True,
        ),
    )
    # Absolute path to the tags sidecar file (comma-separated tags) tracked for
    # this reference-folder picture.  NULL when no tags sidecar exists / applies.
    tags_file: Optional[str] = Field(
        default=None,
        sa_column=Column("tags_file", String, default=None, nullable=True),
    )
    # Unix timestamp (float) of the tags sidecar's mtime when it was last read or
    # written.  Used to detect external changes on subsequent scans without
    # reading file content, and to avoid re-importing our own write-back.
    tags_file_mtime: Optional[float] = Field(
        default=None,
        sa_column=Column("tags_file_mtime", Float, default=None, nullable=True),
    )
    # Absolute path to the description sidecar file (free-form text) tracked for
    # this reference-folder picture.  NULL when none exists / applies.
    description_file: Optional[str] = Field(
        default=None,
        sa_column=Column("description_file", String, default=None, nullable=True),
    )
    # Unix timestamp (float) of the description sidecar's mtime when last read or
    # written.
    description_file_mtime: Optional[float] = Field(
        default=None,
        sa_column=Column("description_file_mtime", Float, default=None, nullable=True),
    )
    # SHA-256 hex digest of the picture's user-visible metadata (column values
    # + sorted tag strings).  Recomputed automatically via an after_flush hook
    # in database.py whenever Picture/Tag rows change.  NULL means the hash
    # has not been computed yet.  Used for fast checkpoint-identity comparisons
    # in the context-menu submenu.
    metadata_hash: Optional[str] = Field(
        default=None,
        sa_column=Column("metadata_hash", String, default=None, nullable=True),
    )
    # Whether this picture is a video. Replaces the CASE over five
    # ``file_path ILIKE '%.ext'`` tests that ``fetch_best_picture_id`` used to
    # sort on. That is a constant-factor win (five LIKEs per row, not one column
    # read) and NOT a sargability fix: the ordering still needs a temp B-tree,
    # because that query drives from ``face`` while the ordering key lives on
    # ``picture``, so no index on ``picture`` alone can serve it. Measured on
    # 200k pictures, 45k faces on one character: 82 ms to 48 ms, temp B-tree in
    # both plans. Do not read this column as having made that endpoint O(1).
    #
    # NOT NULL with a server default is load-bearing, not tidiness. SQLite sorts
    # NULL FIRST, so a NULL here would outrank ``False`` and hand the character
    # thumbnail to a row of unknown type ahead of a genuine still image, which
    # the CASE it replaces could never do since it only ever yielded 0 or 1. A
    # NULL would also be invisible to the ``= 0`` backfill guard in 0096 and so
    # never repaired.
    #
    # Best-effort, and deliberately not one definition. Three writers disagree
    # at the edges: the main import path (``create_picture_from_bytes``) sets it
    # when PIL fails to decode the bytes, the reference-folder scan sets it from
    # the extension, and 0096's backfill used the extension list of the day. So
    # a ``.wmv`` is True on import and False from a scan, and a HEIC that PIL
    # cannot open is True. Read it as "the decode path treated this as a video",
    # not as a content-type. Fine for ordering preference; check before relying
    # on it for anything that must be exact.
    is_video: bool = Field(
        default=False,
        sa_column=Column(
            "is_video", Boolean, nullable=False, server_default="0", index=False
        ),
    )

    # Relationships
    quality: Optional["Quality"] = Relationship(
        back_populates="picture",
        sa_relationship_kwargs={
            "foreign_keys": "[Quality.picture_id]",
        },
    )
    faces: List["Face"] = Relationship(
        back_populates="picture",
        sa_relationship_kwargs={
            "overlaps": "characters",
            "cascade": "all, delete-orphan",
            "passive_deletes": True,
        },
    )
    detections: List["Detection"] = Relationship(
        back_populates="picture",
        sa_relationship_kwargs={
            "cascade": "all, delete-orphan",
            "passive_deletes": True,
        },
    )
    tags: List["Tag"] = Relationship(
        back_populates="picture",
        sa_relationship_kwargs={
            "cascade": "all, delete-orphan",
            "passive_deletes": True,
            "foreign_keys": "[Tag.picture_id]",
        },
    )
    tag_predictions: List["TagPrediction"] = Relationship(
        back_populates="picture",
        sa_relationship_kwargs={
            "cascade": "all, delete-orphan",
            "passive_deletes": True,
            "foreign_keys": "[TagPrediction.picture_id]",
        },
    )
    characters: List["Character"] = Relationship(  # Many-to-many via Face
        back_populates="pictures",
        link_model=Face,
        sa_relationship_kwargs={"overlaps": "faces,picture,character"},
    )
    picture_sets: List["PictureSet"] = Relationship(
        back_populates="members", link_model=PictureSetMember
    )
    stack: Optional["PictureStack"] = Relationship(back_populates="pictures")
    projects: List["Project"] = Relationship(
        back_populates="pictures", link_model=PictureProjectMember
    )
    reference_folder: Optional["ReferenceFolder"] = Relationship(
        back_populates="pictures"
    )

    likeness_a: List["PictureLikeness"] = Relationship(
        back_populates="picture_a",
        sa_relationship_kwargs={
            "primaryjoin": "Picture.id==PictureLikeness.picture_id_a",
            "cascade": "all, delete-orphan",
            "passive_deletes": True,
        },
    )
    likeness_b: List["PictureLikeness"] = Relationship(
        back_populates="picture_b",
        sa_relationship_kwargs={
            "primaryjoin": "Picture.id==PictureLikeness.picture_id_b",
            "cascade": "all, delete-orphan",
            "passive_deletes": True,
        },
    )

    # Partial indexes for the two hottest idle work probes (issue #651). The
    # WorkPlanner sweeps every finder on a short interval, so both of these run
    # continuously even on a fully-processed library, where they match nothing.
    # Without them SQLite serves both from ``ix_picture_deleted`` and walks EVERY
    # non-deleted row to prove there is no work; scoped to the matching rows the
    # probe is O(rows that actually need work), i.e. free when idle.
    #
    # Column order is load-bearing, not cosmetic. A partial index only wins when
    # it can claim MORE equality terms than the index it competes with. Leading
    # with the nullable column makes ``<col> IS NULL`` a usable equality term
    # (SQLite treats ``IS NULL`` as one), and ``deleted`` a second, which beats
    # single-term ``ix_picture_deleted`` outright. The obvious ``(id)``-only form
    # claims no extra term, so it ties and loses on a creation-order tie-break:
    # measured without statistics it is not chosen at all and the probe falls
    # back to ``ix_picture_deleted`` at 80 ms, against 0.003 ms here. This does
    # not rest on PixlStash never running ``ANALYZE`` (it does not, but a user
    # can run it from any SQLite client): the order above is the one that wins
    # both with and without ``sqlite_stat1``.
    # Trailing ``id`` keeps ``ORDER BY picture.id`` free (no temp B-tree).
    # Measured on 200k rows with 3 matching: 17.9 ms -> under 0.01 ms per probe.
    __table_args__ = (
        # MissingThumbnailFinder: thumbnail_width IS NULL AND deleted IS 0.
        Index(
            "ix_picture_thumbnail_missing",
            "thumbnail_width",
            "deleted",
            "id",
            sqlite_where=text("thumbnail_width IS NULL"),
        ),
        # MissingSmartScoreFinder: smart_score IS NULL AND deleted IS 0.
        Index(
            "ix_picture_smart_score_missing",
            "smart_score",
            "deleted",
            "id",
            sqlite_where=text("smart_score IS NULL"),
        ),
        # MissingOrientationFinder: orientation IS NULL AND deleted IS 0. Same
        # idle-probe shape and the same column order for the same reason.
        Index(
            "ix_picture_orientation_missing",
            "orientation",
            "deleted",
            "id",
            sqlite_where=text("orientation IS NULL"),
        ),
        # MissingComfyUIExtractionFinder: workflow_hash_version IS NULL AND
        # deleted IS 0. Same idle-probe shape and the same column order for the
        # same reason -- the planner sweeps this finder several times a second
        # on a library where it matches nothing.
        Index(
            "ix_picture_workflow_unscanned",
            "workflow_hash_version",
            "deleted",
            "id",
            sqlite_where=text("workflow_hash_version IS NULL"),
        ),
        # MissingTextEmbeddingFinder: text_embedding IS NULL. No ``deleted``
        # term because that probe does not filter on it; trailing ``id`` keeps
        # its ORDER BY free.
        Index(
            "ix_picture_text_embedding_missing",
            "text_embedding",
            "id",
            sqlite_where=text("text_embedding IS NULL"),
        ),
        # ImageEmbeddingTask.fetch_work: image_embedding IS NULL OR
        # aesthetic_score IS NULL. One partial index per arm; SQLite takes a
        # MULTI-INDEX OR over the pair. Same shape as the text-embedding one.
        Index(
            "ix_picture_image_embedding_missing",
            "image_embedding",
            "id",
            sqlite_where=text("image_embedding IS NULL"),
        ),
        Index(
            "ix_picture_aesthetic_score_missing",
            "aesthetic_score",
            "id",
            sqlite_where=text("aesthetic_score IS NULL"),
        ),
        # MissingOcrFinder: ocr_text IS NULL AND deleted IS 0 AND text_score >=
        # the threshold, most text first. The two equality terms lead, as above;
        # the range on text_score comes last so the index also serves the ORDER
        # BY. Without it the probe range-scans every qualifying picture, read or
        # not, on ``ix_picture_text_score``.
        Index(
            "ix_picture_ocr_unread",
            "ocr_text",
            "deleted",
            "text_score",
            sqlite_where=text("ocr_text IS NULL"),
        ),
        # MissingPromptMatchFinder: prompt_match IS NULL AND deleted IS 0 among
        # pictures with a prompt. The prompt term is in the WHERE so the many
        # pictures with no prompt, whose score stays NULL for good, are not in
        # the index for the probe to walk.
        Index(
            "ix_picture_prompt_match_missing",
            "prompt_match",
            "deleted",
            "id",
            sqlite_where=text(
                "prompt_match IS NULL AND comfyui_positive_prompt IS NOT NULL"
            ),
        ),
        # MissingColourSharesFinder: colour_shares IS NULL AND deleted IS 0. Same
        # idle-probe shape and column order as the other ``*_missing`` indexes.
        Index(
            "ix_picture_colour_shares_missing",
            "colour_shares",
            "deleted",
            "id",
            sqlite_where=text("colour_shares IS NULL"),
        ),
        # MissingDrawnFaceFinder: drawn_faces_checked IS NULL AND deleted IS 0.
        Index(
            "ix_picture_drawn_faces_missing",
            "drawn_faces_checked",
            "deleted",
            "id",
            sqlite_where=text("drawn_faces_checked IS NULL"),
        ),
        # MissingDecodeCheckFinder: decode_version IS NULL AND deleted IS 0.
        Index(
            "ix_picture_decode_unchecked",
            "decode_version",
            "deleted",
            "id",
            sqlite_where=text("decode_version IS NULL"),
        ),
        # Match the grid's default date order. The trailing columns cover
        # the unscored id list and count without reading wide picture rows.
        Index(
            "ix_picture_unscored",
            "deleted",
            "created_at",
            "id",
            "score",
            "imported_at",
            "stack_id",
            "stack_position",
            sqlite_where=text("score IS NULL OR score = 0"),
        ),
        # "Favourites only": a few hundred rows out of tens of thousands, so
        # only the favourites are in the index.
        Index(
            "ix_picture_favourite",
            "favourite",
            "id",
            # ``IS 1``, the form the filter compiles to: SQLite only uses a
            # partial index whose WHERE matches the query's term.
            sqlite_where=text("favourite IS 1"),
        ),
    )

    class Config:
        arbitrary_types_allowed = True

    def __hash__(self):
        # Use the unique id for hashing
        return hash(self.id)

    def __eq__(self, other):
        # Compare by id for equality
        if isinstance(other, Picture):
            return self.id == other.id
        return False

    def text_embedding_data(self):
        """
        Returns a structured dict for embedding: description, tags, character info,
        and ComfyUI generation metadata (positive prompt, models, LoRAs) when stored.
        """
        data = {
            "description": self.description or None,
            "tags": [
                tag.tag
                for tag in getattr(self, "tags", [])
                if getattr(tag, "tag", None)
            ],
            "characters": [],
        }
        for character in getattr(self, "characters", []):
            char_info = {
                "name": getattr(character, "name", None),
                "description": getattr(character, "description", None),
            }
            data["characters"].append(char_info)
        # comfyui_models is NULL when not yet checked; "[]" is the sentinel for
        # "checked, no models".  Only add the comfyui key when there is actually
        # something useful to embed.
        comfyui_models_list = (
            json.loads(self.comfyui_models) if self.comfyui_models else []
        )
        comfyui_loras_list = (
            json.loads(self.comfyui_loras) if self.comfyui_loras else []
        )
        if self.comfyui_positive_prompt or comfyui_models_list or comfyui_loras_list:
            data["comfyui"] = {
                "positive_prompt": self.comfyui_positive_prompt or None,
                "models": comfyui_models_list,
                "loras": comfyui_loras_list,
            }
        return data

    @classmethod
    def semantic_search(
        cls: "Picture",
        session: Session,
        query: str,
        query_words: List[str],
        query_embedding: Optional[np.ndarray],
        clip_query_embedding: Optional[np.ndarray] = None,
        fuzzy_weight: float = 0.5,
        embedding_weight: float = 0.5,
        text_match_weight: float = 0.0,
        match_prompts: bool = False,
        match_floors: Optional[dict[str, float]] = None,
        threshold: float = 0.0,
        offset: int = 0,
        limit: int = sys.maxsize,
        format: Optional[List[str]] = None,
        select_fields: Optional[List[str]] = None,
        include_deleted: bool = False,
        only_deleted: bool = False,
        include_unimported: bool = True,
        candidate_ids: Optional[List[int]] = None,
        min_score: Optional[int] = None,
        max_score: Optional[int] = None,
        unscored: bool = False,
        favourite_only: bool = False,
        colour_filter: Optional[List[str]] = None,
        created_from: Optional[datetime] = None,
        created_before: Optional[datetime] = None,
        smart_score_bucket: Optional[str] = None,
        resolution_bucket: Optional[str] = None,
        comfyui_models_filter: Optional[List[str]] = None,
        comfyui_loras_filter: Optional[List[str]] = None,
        tags_filter: Optional[List[str]] = None,
        tags_rejected_filter: Optional[List[str]] = None,
        stack_state: Optional[str] = None,
        stack_scope: Optional[ColumnElement] = None,
    ) -> List["Picture"]:
        """
        Hybrid semantic search: combines fuzzy tag search (levenshtein SQL function) and embedding similarity (cosine_similarity SQL function).
        Orders by combined score in SQL.

        Text read out of a picture adds ``text_match_weight`` when every query
        word appears in it (``ocr_text_match``), and nothing otherwise, so a
        picture full of words gains nothing on searches its words do not answer.
        So does a description that holds every query word
        (``description_text_match``) and, with ``match_prompts``, a prompt that
        does (``prompt_text_match``). The search route passes
        ``database.OCR_TEXT_MATCH_WEIGHT``, and ``match_prompts`` for a request
        that may read the prompt: a match tells which words it holds.

        ``match_floors`` keeps only the pictures that answer the query: a row
        stays when its CLIP cosine, SBERT cosine or tag match reaches that
        signal's floor, or its text, description or prompt words match. No
        floor on the combined score can do this, because a tagged or captioned
        picture scores more for nonsense than an untagged one does for a true
        visual match. The search route passes ``database.SEARCH_MATCH_FLOORS``.

        The query embeddings come in as values, not as encoder callables,
        because this runs inside a database task: an encode here would hold the
        single DB writer thread, and every write, for the length of a model
        call. Callers encode on their own thread before queuing the search.
        ``query_embedding`` is the SBERT embedding compared with
        ``Picture.text_embedding``; ``clip_query_embedding`` the CLIP text
        embedding compared with ``Picture.image_embedding``. ``None`` leaves
        that half out of the score.
        """
        if candidate_ids is not None and not candidate_ids:
            return []
        # Imported lazily to avoid a circular import (predicate_filter imports Picture).
        from pixlstash.utils.query.predicate_filter import PredicateFilter

        # The statement tests the candidates twice (tags and pictures).
        candidate_scope = (
            _picture_id_filter(session, candidate_ids, repeated=True)
            if candidate_ids
            else None
        )

        # 1. SBERT embedding for tag search (Text-to-Text)
        if query_embedding is None:
            logger.warning("Semantic search: Failed to generate SBERT embedding.")
            query_embedding_bytes = None
        else:
            query_embedding_bytes = query_embedding.tobytes()

        # 2. CLIP embedding for visual search (Text-to-Image)
        clip_query_embedding_bytes = (
            clip_query_embedding.tobytes() if clip_query_embedding is not None else None
        )

        logger.debug(
            f"Performing semantic search for query='{query}' and query_words={query_words} with fuzzy_weight={fuzzy_weight}, embedding_weight={embedding_weight}"
        )

        query_str = " ".join(query_words)
        # Subquery: calculate levenshtein distance for all tags of each picture
        tag_query = select(
            Tag.picture_id,
            func.levenshtein_with_id(
                func.group_concat(Tag.tag, " "), query_str, Tag.picture_id
            ).label("min_tag_dist"),
        ).group_by(Tag.picture_id)

        if candidate_scope is not None:
            tag_query = tag_query.where(Tag.picture_id.in_(candidate_scope))

        tag_subq = tag_query.subquery()

        # Calculate cosine similarity for both text (tags) and image (visuals) embeddings
        if query_embedding_bytes:
            text_cos = func.coalesce(
                func.cosine_similarity(cls.text_embedding, query_embedding_bytes),
                0.0,
            )
            text_sim = text_cos * 2.0
        else:
            text_sim = 0.0

        if clip_query_embedding_bytes:
            # Boost logic: CLIP similarity for unrelated text-image pairs is low (0.1-0.2).
            # A good match is often 0.25-0.35.
            # Fuzzy match is 0.0 to 1.0 (usually 1.0 for matches).
            # To make CLIP comparable and impactful, we multiply by a factor (e.g., 2.5).
            # This brings 0.3 -> 0.75, which can rival a messy tag match.
            image_cos = func.coalesce(
                func.cosine_similarity(cls.image_embedding, clip_query_embedding_bytes),
                0.0,
            )
            image_sim = image_cos * 2.5
        else:
            image_sim = 0.0

        # Combined embedding score: average of text and image similarity to capture both explicit tags and visual concepts
        embedding_score_raw = (text_sim + image_sim) / 2.0
        embedding_score = func.sqrt(func.max(0.0, embedding_score_raw))

        raw_fuzzy_score = func.max(
            0.0, 1.0 - func.coalesce(tag_subq.c.min_tag_dist, 1.0)
        )
        fuzzy_score = func.pow(raw_fuzzy_score, 1.5)
        # Skipped outright at weight 0 rather than evaluated and multiplied away.
        text_matches = [
            func.ocr_text_match(cls.ocr_text, query),
            func.description_text_match(cls.description, query),
        ]
        if match_prompts:
            text_matches.append(
                func.prompt_text_match(cls.comfyui_positive_prompt, query)
            )
        text_match_score = func.max(*text_matches) if text_match_weight else 0.0

        # Main query: join pictures with tag_subq, compute combined score
        stmt = (
            select(
                cls,
                (
                    fuzzy_weight * fuzzy_score
                    + embedding_weight * embedding_score
                    + text_match_weight * text_match_score
                ).label("combined_score"),
                fuzzy_score.label("fuzzy_score"),
                embedding_score.label("embedding_score"),
                tag_subq.c.min_tag_dist.label(
                    "min_tag_dist"
                ),  # Explicitly include min_tag_dist
            )
            .outerjoin(tag_subq, cls.id == tag_subq.c.picture_id)
            .order_by(desc("combined_score"))
            .offset(offset)
            .limit(limit)
        )
        if match_floors:
            answers = [raw_fuzzy_score >= match_floors["tags"]]
            if clip_query_embedding_bytes:
                answers.append(image_cos >= match_floors["clip"])
            if query_embedding_bytes:
                answers.append(text_cos >= match_floors["sbert"])
            if text_match_weight:
                answers.append(text_match_score > 0)
            stmt = stmt.where(or_(*answers))

        # The deleted / unimported lifecycle predicates are applied exactly once,
        # by the PredicateFilter compiler below (it receives only_deleted /
        # include_deleted / include_unimported). The previously-inline copy here
        # was redundant (idempotent AND, no row drift) and is removed so the
        # filter has a single owner.

        # Apply select_fields logic (like in find)
        if select_fields:
            select_fields = list(set(select_fields) | {"id"})

            # Use load_only for scalar fields
            scalar_attrs = [
                getattr(cls, field)
                for field in cls.scalar_fields().intersection(select_fields)
            ]
            if scalar_attrs:
                stmt = stmt.options(load_only(*scalar_attrs))
            # Use selectinload for relationships present in select_fields
            rel_attrs = [
                getattr(cls, field)
                for field in cls.relationship_fields().intersection(select_fields)
            ]
            for rel_attr in rel_attrs:
                stmt = stmt.options(selectinload(rel_attr))

        if candidate_scope is not None:
            stmt = stmt.where(cls.id.in_(candidate_scope))

        # Lifecycle + intrinsic predicates via the shared compiler.  semantic_search
        # carries a subset of the vocabulary (no hidden-tags / confidence / face /
        # file-path); unset fields are no-ops.  ComfyUI here is AND-of-EXISTS (no
        # stack expansion), which PredicateFilter emits directly.
        stmt = PredicateFilter(
            format=format,
            min_score=min_score,
            max_score=max_score,
            unscored=unscored,
            favourite_only=favourite_only,
            colour_filter=colour_filter,
            created_from=created_from,
            created_before=created_before,
            smart_score_bucket=smart_score_bucket,
            resolution_bucket=resolution_bucket,
            comfyui_models_filter=comfyui_models_filter,
            comfyui_loras_filter=comfyui_loras_filter,
            tags_filter=tags_filter,
            tags_rejected_filter=tags_rejected_filter,
            stack_state=stack_state,
            only_deleted=only_deleted,
            include_deleted=include_deleted,
            include_unimported=include_unimported,
        ).apply(stmt, stack_scope)

        results = session.exec(stmt).all()

        if results:
            top_rows = results[:20]
            header = f"{'rank':>4} {'id':>6} {'combined':>9} {'fuzzy':>7} {'embed':>7} {'min_tag':>8}"
            lines = [header]
            for idx, row in enumerate(top_rows, start=1):
                pic = row[0]
                combined_score = row[1] if row[1] is not None else 0.0
                fuzzy_val = row[2] if row[2] is not None else 0.0
                embed_val = row[3] if row[3] is not None else 0.0
                min_tag_val = row[4] if row[4] is not None else 0.0
                pic_id = getattr(pic, "id", None)
                lines.append(
                    f"{idx:>4} {pic_id:>6} {float(combined_score):>9.4f} {float(fuzzy_val):>7.4f} {float(embed_val):>7.4f} {float(min_tag_val):>8.4f}"
                )
            # DEBUG, not INFO: this carries the search text, which has no
            # business in the log at the default level.
            logger.debug(
                "Semantic search score breakdown (top %d) query=%r:\n%s",
                len(top_rows),
                query,
                "\n".join(lines),
            )

        output = []
        for row in results:
            pic, combined_score, _, _ = (
                row[0],
                row[1],
                row[2],
                row[3],
            )
            if combined_score and combined_score >= threshold:
                output.append((pic, combined_score))
        return output

    @classmethod
    def ids_matching_text(
        cls, session: Session, query: str, picture_ids: List[int]
    ) -> set[int]:
        """Return which of *picture_ids* have read text matching every query word.

        Only the ids given are looked at, by primary key, so the cost follows
        the rows a search returned rather than the size of the library.

        Args:
            session: Open database session.
            query: The search text.
            picture_ids: The pictures to check, typically one search's rows.

        Returns:
            The subset of *picture_ids* for which ``ocr_text_match`` is 1.
        """
        matched: set[int] = set()
        for chunk in chunked(list(picture_ids)):
            matched.update(
                session.exec(
                    select(cls.id).where(
                        cls.id.in_(chunk),
                        cls.ocr_text.is_not(None),
                        cls.ocr_text != "",
                        func.ocr_text_match(cls.ocr_text, query) > 0,
                    )
                ).all()
            )
        return matched

    @staticmethod
    def serialize_with_likeness(picture_and_score):
        pic, score = picture_and_score
        d = pic.to_serializable_dict()
        d["likeness_score"] = max(0.0, score)
        return d

    @classmethod
    def _get_stack_leader_ids(cls, session, only_deleted: bool = False) -> set[int]:
        """Return the set of picture IDs that are the leader of their stack.

        Uses a single window-function query (ROW_NUMBER OVER PARTITION BY stack_id)
        so cost is O(N) over stacked pictures rather than a correlated subquery
        that runs once per row. Matches the JS compareStackOrder ranking:
        lowest stack_position (NULLs last) → highest score → newest created_at → lowest id.
        """
        deleted_val = 1 if only_deleted else 0
        sql = text("""
            SELECT id FROM (
                SELECT id,
                       ROW_NUMBER() OVER (
                           PARTITION BY stack_id
                           ORDER BY COALESCE(stack_position, 999999) ASC,
                                    COALESCE(score, 0) DESC,
                                    created_at DESC,
                                    id ASC
                       ) AS rn
                FROM picture
                WHERE stack_id IS NOT NULL
                  AND deleted = :deleted
            ) WHERE rn = 1
        """)
        rows = session.execute(sql.bindparams(deleted=deleted_val)).all()
        return {row[0] for row in rows}

    @classmethod
    def find(
        cls,
        session,
        *,
        sort_mech: Optional[SortMechanism] = None,
        offset: int = 0,
        limit: int = sys.maxsize,
        select_fields: Optional[List[str]] = None,
        format: Optional[List[str]] = None,
        include_deleted: bool = False,
        only_deleted: bool = False,
        include_unimported: bool = True,
        stack_leaders_only: bool = False,
        comfyui_models_filter: Optional[List[str]] = None,
        comfyui_loras_filter: Optional[List[str]] = None,
        workflow_structural_hashes: Optional[List[str]] = None,
        tags_filter: Optional[List[str]] = None,
        tags_rejected_filter: Optional[List[str]] = None,
        tags_confidence_above_filter: Optional[List[str]] = None,
        tags_confidence_below_filter: Optional[List[str]] = None,
        hidden_tags_filter: Optional[List[str]] = None,
        face_filter: Optional[str] = None,
        stack_state: Optional[str] = None,
        stack_scope: Optional[ColumnElement] = None,
        impossible_sources: Optional[List[str]] = None,
        min_score: Optional[int] = None,
        max_score: Optional[int] = None,
        unscored: bool = False,
        favourite_only: bool = False,
        colour_filter: Optional[List[str]] = None,
        created_from: Optional[datetime] = None,
        created_before: Optional[datetime] = None,
        smart_score_bucket: Optional[str] = None,
        resolution_bucket: Optional[str] = None,
        file_path_prefix: Optional[str] = None,
        guest_session_id: Optional[str] = None,
        guest_token_public_id: Optional[str] = None,
        count_only: bool = False,
        **search,
    ) -> Union[List["Picture"], int]:
        """
        Find pictures based on provided filters.

        When count_only=True, returns the integer count of matching pictures
        instead of the picture objects.  Sort, offset, and limit are ignored.
        """
        # Imported lazily: predicate_filter imports Picture, so a module-level
        # import here would be circular.
        from pixlstash.utils.query.predicate_filter import PredicateFilter

        query = select(func.count(cls.id)) if count_only else select(cls)

        logger.debug("Got search parameters: %s", search)
        if select_fields and not count_only:
            # Always include 'id' in select_fields
            select_fields = list(set(select_fields) | {"id"})
            # Use load_only for scalar fields
            scalar_attrs = [
                getattr(cls, field)
                for field in cls.scalar_fields().intersection(select_fields)
            ]
            if scalar_attrs:
                query = query.options(load_only(*scalar_attrs))
            # Use selectinload for relationships present in select_fields
            rel_attrs = [
                getattr(cls, field)
                for field in cls.relationship_fields().intersection(select_fields)
            ]
            for rel_attr in rel_attrs:
                query = query.options(selectinload(rel_attr))

        # The deleted / unimported lifecycle predicates are applied exactly once,
        # by the PredicateFilter compiler below (it receives only_deleted /
        # include_deleted / include_unimported). The previously-inline copy here
        # was redundant (idempotent AND, no row drift) and is removed so the
        # filter has a single owner.

        if "id" in search:
            search["id"] = _picture_id_filter(
                session, search["id"], repeated=stack_leaders_only
            )

        for attr, value in search.items():
            if attr == "project_id":
                membership_query = select(PictureProjectMember.picture_id).where(
                    PictureProjectMember.picture_id == cls.id
                )
                if value is None:
                    query = query.where(~exists(membership_query))
                elif isinstance(value, list):
                    query = query.where(
                        exists(
                            membership_query.where(
                                PictureProjectMember.project_id.in_(value)
                            )
                        )
                    )
                else:
                    query = query.where(
                        exists(
                            membership_query.where(
                                PictureProjectMember.project_id == value
                            )
                        )
                    )
                continue
            if hasattr(cls, attr):
                if isinstance(value, (list, Select)):
                    query = query.where(getattr(cls, attr).in_(value))
                else:
                    query = query.where(getattr(cls, attr) == value)

        # All lifecycle + intrinsic-attribute predicates are compiled by the shared
        # PredicateFilter (the single source of truth for the WHERE logic that used
        # to be duplicated across the builder sites).  ComfyUI membership is the one
        # leaf find() does NOT delegate: it expands the match across stack members
        # (an OR over the whole stack), so it is applied separately below.
        predicate_filter = PredicateFilter(
            format=format,
            min_score=min_score,
            max_score=max_score,
            unscored=unscored,
            favourite_only=favourite_only,
            colour_filter=colour_filter,
            created_from=created_from,
            created_before=created_before,
            smart_score_bucket=smart_score_bucket,
            resolution_bucket=resolution_bucket,
            tags_filter=tags_filter,
            tags_rejected_filter=tags_rejected_filter,
            hidden_tags_filter=hidden_tags_filter,
            tags_confidence_above_filter=tags_confidence_above_filter,
            tags_confidence_below_filter=tags_confidence_below_filter,
            face_filter=face_filter,
            stack_state=stack_state,
            impossible_sources=impossible_sources,
            file_path_prefix=file_path_prefix,
            workflow_structural_hashes=workflow_structural_hashes,
            only_deleted=only_deleted,
            include_deleted=include_deleted,
            include_unimported=include_unimported,
        )
        query = predicate_filter.apply(query, stack_scope)

        # A stack leader is either an unstacked picture or the picture with
        # stack_position == 0 in its stack.  This inline condition replaces the
        # former _get_stack_leader_ids() round-trip + IN(ids) approach, which
        # was unacceptably slow on large libraries.
        leader_scope: list = []
        if stack_leaders_only:
            project_scope = search.get("project_id", _NO_PROJECT_SCOPE)

            # Every narrowing that can hide a stack's global position-0 member,
            # collected in ONE list and answered by ONE rule
            # (`stack_leader_filter`). Written out as a list rather than a
            # branch per scope because the failure mode is a scope nobody added
            # to the branch: `file_path_prefix` was such a scope, and a folder
            # grid silently dropped every stack whose cover sat in a sibling
            # folder. The predicates must be the same ones the outer query
            # applies, so each is compiled from the same source.
            if isinstance(search.get("id"), Select):
                # An id filter (a picture set, a share token's scope, a split).
                # A single id is a lookup, not a scope, so it does not narrow.
                leader_scope.append(cls.id.in_(search["id"]))
            if project_scope is not _NO_PROJECT_SCOPE and not isinstance(
                project_scope, (list, tuple)
            ):
                project_members = select(PictureProjectMember.picture_id).where(
                    PictureProjectMember.picture_id == cls.id
                )
                leader_scope.append(
                    ~exists(project_members)
                    if project_scope is None
                    else exists(
                        project_members.where(
                            PictureProjectMember.project_id == project_scope
                        )
                    )
                )
            leader_scope += _scope_predicates_for_leaders(
                file_path_prefix=file_path_prefix,
                face_filter=face_filter,
                favourite_only=favourite_only,
                colour_filter=colour_filter,
                created_from=created_from,
                created_before=created_before,
            )

            if not leader_scope:
                # Unscoped (or multi-project) grid: fast path - the leader is
                # the global stack_position == 0, backed by the partial leader
                # index. Left untouched so the common grid stays fast.
                query = query.where(
                    or_(cls.stack_id.is_(None), cls.stack_position == 0)
                )
            else:
                query = query.where(cls.stack_leader_filter(leader_scope))
        for clause in cls.comfyui_filter_clauses(
            comfyui_models_filter,
            comfyui_loras_filter,
            stack_leaders_only,
            leader_scope,
        ):
            query = query.where(clause)

        if sort_mech and not count_only:
            if sort_mech.key == SortMechanism.Keys.IMAGE_SIZE:
                # Sort by width * height
                if sort_mech.descending:
                    query = query.order_by(
                        (cls.width * cls.height).desc(), cls.id.desc()
                    )
                else:
                    query = query.order_by((cls.width * cls.height).asc(), cls.id.asc())
            elif sort_mech.key == SortMechanism.Keys.TEXT_CONTENT:
                if sort_mech.descending:
                    query = query.order_by(cls.text_score.desc(), cls.id.desc())
                else:
                    query = query.order_by(cls.text_score.asc(), cls.id.asc())
            elif sort_mech.key == SortMechanism.Keys.STACK_UPDATED_AT:
                # A stack-level sort: every member shares the stack timestamp,
                # while the collapsed grid contributes one leader row. Keep
                # loose pictures after real stacks if a client deep-links this
                # mechanism outside the stacked-only view where the UI offers
                # it. The PK join is one-to-one and cannot duplicate pictures.
                stack_join = PictureStack.id == cls.stack_id
                loose = cls.stack_id.is_(None)
                changed_at = PictureStack.updated_at
                if stack_scope is not None:
                    # For a link, only a stack it sees ranks as one. Imported
                    # here because stack_membership imports this module.
                    from pixlstash.services.stack_membership import in_a_live_stack

                    stack_join &= in_a_live_stack(stack_scope)
                    loose = PictureStack.id.is_(None)
                    # updated_at also moves for members outside the link's
                    # grant; created_at is fixed when the stack is made.
                    changed_at = PictureStack.created_at
                query = query.outerjoin(PictureStack, stack_join)
                query = query.order_by(
                    loose.asc(),
                    changed_at.desc() if sort_mech.descending else changed_at.asc(),
                    cls.id.desc() if sort_mech.descending else cls.id.asc(),
                )
            elif sort_mech.key == SortMechanism.Keys.RANDOM:
                random_key = sort_mech.random_key(cls.id)
                if sort_mech.descending:
                    query = query.order_by(random_key.desc(), cls.id.desc())
                else:
                    query = query.order_by(random_key.asc(), cls.id.asc())
            elif sort_mech.key == SortMechanism.Keys.SCORE and guest_session_id:
                # Guest session: sort by the guest's own score, falling back to
                # picture.score when no guest_score row exists for this picture.
                gs_alias = aliased(GuestScore)
                join_cond = (gs_alias.picture_id == cls.id) & (
                    gs_alias.session_id == guest_session_id
                )
                if guest_token_public_id is not None:
                    join_cond = join_cond & (
                        gs_alias.token_public_id == guest_token_public_id
                    )
                query = query.outerjoin(gs_alias, join_cond)
                score_expr = func.coalesce(gs_alias.score, cls.score)
                if sort_mech.descending:
                    query = query.order_by(score_expr.desc(), cls.id.desc())
                else:
                    query = query.order_by(score_expr.asc(), cls.id.asc())
            else:
                field_name = sort_mech.field
                field = (
                    getattr(cls, field_name, None)
                    if isinstance(field_name, str)
                    else None
                )
                if field is not None:
                    if sort_mech.descending:
                        query = query.order_by(field.desc(), cls.id.desc())
                    else:
                        query = query.order_by(field.asc(), cls.id.asc())
        if not count_only and (offset > 0 or limit != sys.maxsize):
            query = query.offset(offset).limit(limit)

        if count_only:
            return session.execute(query).scalar_one()

        return session.exec(query).all()

    @classmethod
    def metadata_fields(cls):
        """
        Return a list of simple scalar fields
        """
        # colour_shares is left out for the same reason as the OCR columns: it is a
        # raw JSON string here, and the metadata route serves it shaped as a list.
        # drawn_faces_checked and decode_version are background passes' own
        # bookkeeping, and library_id the vault's (pixlstash/library_scope.py).
        return (
            cls.scalar_fields()
            - cls.large_binary_fields()
            - cls.OCR_FIELDS
            - cls.FULL_SHA_FIELDS
            - {
                "colour_shares",
                "decode_version",
                "drawn_faces_checked",
                "library_id",
            }
        )

    @classmethod
    def grid_fields(cls):
        """
        Return a minimal set of fields for grid listing.
        """
        return {
            "id",
            "width",
            "height",
            "format",
            "score",
            "favourite",
            "smart_score",
            "created_at",
            "imported_at",
            "stack_id",
            "stack_position",
            "tag_uncertainty",
            "anomaly_tag_uncertainty",
            "text_score",
            "reference_folder_id",
            "file_path",
            # The full-size media URL's `?v=` token (`mediaVersion` in
            # frontend/src/utils/media.js). An in-place rotate rewrites only the
            # EXIF orientation tag, so nothing else in this projection moves when
            # a picture is turned - without it the lightbox, the grid's
            # full-image prefetch and the neighbour preloads all build the same
            # unchanged URL and the browser repaints the pre-rotate bytes.
            "orientation",
        }

    @classmethod
    def scalar_fields(cls):
        """
        Return a list of simple scalar fields
        """
        return set(cls.__table__.columns.keys())

    @classmethod
    def relationship_fields(cls):
        """
        Return a list of relationship fields
        """
        return set(Picture.__mapper__.relationships.keys())

    @classmethod
    def large_binary_fields(cls):
        """
        Return a list of LargeBinary fields
        """
        return {
            field.name
            for field in cls.__table__.columns
            if isinstance(field.type, LargeBinary)
        }

    def to_serializable_dict(self):
        """
        Returns a dict suitable for JSON serialization, encoding all large binary fields as base64 if present.
        """
        d = self.model_dump()
        for field in self.large_binary_fields():
            val = d.get(field, None)
            if val is not None:
                try:
                    if isinstance(val, np.ndarray):
                        val_bytes = val.tobytes()
                    elif isinstance(val, (bytes, bytearray)):
                        val_bytes = val
                    else:
                        val_bytes = bytes(val)
                    d[field] = base64.b64encode(val_bytes).decode("utf-8")
                except Exception:
                    d[field] = None
        return d

    @classmethod
    def clear_field(cls, session, picture_ids, field_name: str):
        pictures = cls.find(session=session, id=picture_ids, select_fields=[field_name])
        for pic in pictures:
            if hasattr(pic, field_name):
                setattr(pic, field_name, None)
        session.add_all(pictures)
        session.commit()

    @classmethod
    def find_unassigned(
        cls,
        session,
        sort_mech: Optional[SortMechanism] = None,
        offset: int = 0,
        limit: int = sys.maxsize,
        format: list[str] | None = None,
        metadata_fields: list[str] | None = None,
        stack_leaders_only: bool = False,
        min_score: Optional[int] = None,
        max_score: Optional[int] = None,
        unscored: bool = False,
        favourite_only: bool = False,
        colour_filter: Optional[List[str]] = None,
        created_from: Optional[datetime] = None,
        created_before: Optional[datetime] = None,
        smart_score_bucket: Optional[str] = None,
        resolution_bucket: Optional[str] = None,
        project_id: Optional[int] = None,
        only_unassigned_project: bool = False,
        unassigned_by: Optional[str] = None,
        tags_filter: Optional[List[str]] = None,
        tags_rejected_filter: Optional[List[str]] = None,
        tags_confidence_above_filter: Optional[List[str]] = None,
        tags_confidence_below_filter: Optional[List[str]] = None,
        hidden_tags_filter: Optional[List[str]] = None,
        face_filter: Optional[str] = None,
        stack_state: Optional[str] = None,
        stack_scope: Optional[ColumnElement] = None,
        impossible_sources: Optional[List[str]] = None,
        file_path_prefix: Optional[str] = None,
        import_source_folder: Optional[str] = None,
        imported_since: Optional[datetime] = None,
        comfyui_models_filter: Optional[List[str]] = None,
        comfyui_loras_filter: Optional[List[str]] = None,
        workflow_structural_hashes: Optional[List[str]] = None,
        picture_ids: Optional[List[int]] = None,
        assignment_scope: Optional[AssignmentScope] = None,
        guest_session_id: Optional[str] = None,
        guest_token_public_id: Optional[str] = None,
        count_only: bool = False,
    ):
        # Imported lazily to avoid a circular import (predicate_filter imports Picture).
        from pixlstash.utils.query.predicate_filter import PredicateFilter

        query = select(func.count(cls.id)) if count_only else select(Picture)
        unassigned_conditions = cls.build_unassigned_conditions(
            enforce_stack_assignment=True,
            assignment_project_id=project_id,
            assignment_unassigned_project=only_unassigned_project,
            unassigned_by=unassigned_by,
            session=session,
            assignment_scope=assignment_scope,
        )
        query = query.where(
            *unassigned_conditions,
            Picture.deleted.is_(False),
        )

        if picture_ids is not None:
            picture_ids = _picture_id_filter(
                session, picture_ids, repeated=stack_leaders_only
            )
            query = query.where(Picture.id.in_(picture_ids))

        project_membership_query = select(PictureProjectMember.picture_id).where(
            PictureProjectMember.picture_id == Picture.id
        )
        if only_unassigned_project:
            query = query.where(~exists(project_membership_query))
        elif project_id is not None:
            query = query.where(
                exists(
                    project_membership_query.where(
                        PictureProjectMember.project_id == project_id
                    )
                )
            )

        # Intrinsic-attribute predicates via the shared compiler.  The unassigned /
        # project / deleted scoping is applied above; stack-leader collapsing stays
        # below.  ComfyUI membership is applied after it, the same way `find`
        # applies it. Import-excluded is not filtered here; the import source
        # and the Inbox's period are, so "No character" narrows them rather
        # than replacing them.
        #
        # ``file_path_prefix`` IS honoured, on the same children-only semantics
        # ``find()`` uses, so "the unassigned pictures in one folder" is one
        # query rather than two views that cannot be combined. It is what the
        # "About your library" unsorted-pile finding opens on: without it the
        # grid answered with every unassigned picture in the library under a
        # header naming one folder.
        query = PredicateFilter(
            format=format,
            min_score=min_score,
            max_score=max_score,
            unscored=unscored,
            favourite_only=favourite_only,
            colour_filter=colour_filter,
            created_from=created_from,
            created_before=created_before,
            smart_score_bucket=smart_score_bucket,
            resolution_bucket=resolution_bucket,
            tags_filter=tags_filter,
            tags_rejected_filter=tags_rejected_filter,
            hidden_tags_filter=hidden_tags_filter,
            tags_confidence_above_filter=tags_confidence_above_filter,
            tags_confidence_below_filter=tags_confidence_below_filter,
            face_filter=face_filter,
            stack_state=stack_state,
            impossible_sources=impossible_sources,
            file_path_prefix=file_path_prefix,
            import_source_folder=import_source_folder,
            imported_since=imported_since,
            workflow_structural_hashes=workflow_structural_hashes,
            apply_deleted_filter=False,
        ).apply(query, stack_scope)

        leader_scope: list = []
        if stack_leaders_only:
            # Same rule and same implementation as `find` - see
            # `stack_leader_filter`. This branch used to be a fourth private
            # copy of it, and the copy was the slow shape.
            if picture_ids is not None:
                leader_scope.append(cls.id.in_(picture_ids))
            if project_id is not None or only_unassigned_project:
                project_members = select(PictureProjectMember.picture_id).where(
                    PictureProjectMember.picture_id == cls.id
                )
                leader_scope.append(
                    ~exists(project_members)
                    if only_unassigned_project
                    else exists(
                        project_members.where(
                            PictureProjectMember.project_id == project_id
                        )
                    )
                )
            leader_scope += _scope_predicates_for_leaders(
                file_path_prefix=file_path_prefix,
                face_filter=face_filter,
                favourite_only=favourite_only,
                colour_filter=colour_filter,
                created_from=created_from,
                created_before=created_before,
            )

            if not leader_scope:
                query = query.where(
                    or_(Picture.stack_id.is_(None), Picture.stack_position == 0)
                )
            else:
                query = query.where(cls.stack_leader_filter(leader_scope))
        for clause in cls.comfyui_filter_clauses(
            comfyui_models_filter,
            comfyui_loras_filter,
            stack_leaders_only,
            leader_scope,
        ):
            query = query.where(clause)

        select_fields = metadata_fields or cls.metadata_fields()
        if count_only:
            return session.execute(query).scalar_one()
        if select_fields:
            select_fields = list(set(select_fields) | {"id"})
            scalar_attrs = [
                getattr(Picture, field)
                for field in Picture.scalar_fields().intersection(select_fields)
            ]
            if scalar_attrs:
                query = query.options(load_only(*scalar_attrs))
            rel_attrs = [
                getattr(Picture, field)
                for field in Picture.relationship_fields().intersection(select_fields)
            ]
            for rel_attr in rel_attrs:
                query = query.options(selectinload(rel_attr))

        if sort_mech:
            if sort_mech.key == SortMechanism.Keys.IMAGE_SIZE:
                order_expr = Picture.width * Picture.height
                query = query.order_by(
                    order_expr.desc() if sort_mech.descending else order_expr.asc(),
                    Picture.id.desc() if sort_mech.descending else Picture.id.asc(),
                )
            elif sort_mech.key == SortMechanism.Keys.TEXT_CONTENT:
                query = query.order_by(
                    Picture.text_score.desc()
                    if sort_mech.descending
                    else Picture.text_score.asc(),
                    Picture.id.desc() if sort_mech.descending else Picture.id.asc(),
                )
            elif sort_mech.key == SortMechanism.Keys.STACK_UPDATED_AT:
                stack_join = PictureStack.id == Picture.stack_id
                loose = Picture.stack_id.is_(None)
                changed_at = PictureStack.updated_at
                if stack_scope is not None:
                    from pixlstash.services.stack_membership import in_a_live_stack

                    stack_join &= in_a_live_stack(stack_scope)
                    loose = PictureStack.id.is_(None)
                    changed_at = PictureStack.created_at
                query = query.outerjoin(PictureStack, stack_join)
                query = query.order_by(
                    loose.asc(),
                    changed_at.desc() if sort_mech.descending else changed_at.asc(),
                    Picture.id.desc() if sort_mech.descending else Picture.id.asc(),
                )
            elif sort_mech.key == SortMechanism.Keys.RANDOM:
                random_key = sort_mech.random_key(Picture.id)
                query = query.order_by(
                    random_key.desc() if sort_mech.descending else random_key.asc(),
                    Picture.id.desc() if sort_mech.descending else Picture.id.asc(),
                )
            elif sort_mech.key == SortMechanism.Keys.SCORE and guest_session_id:
                # Guest session: sort by the guest's own score, falling back to
                # picture.score when no guest_score row exists for this picture.
                gs_alias = aliased(GuestScore)
                join_cond = (gs_alias.picture_id == Picture.id) & (
                    gs_alias.session_id == guest_session_id
                )
                if guest_token_public_id is not None:
                    join_cond = join_cond & (
                        gs_alias.token_public_id == guest_token_public_id
                    )
                query = query.outerjoin(gs_alias, join_cond)
                score_expr = func.coalesce(gs_alias.score, Picture.score)
                query = query.order_by(
                    score_expr.desc() if sort_mech.descending else score_expr.asc(),
                    Picture.id.desc() if sort_mech.descending else Picture.id.asc(),
                )
            else:
                field = getattr(Picture, sort_mech.field, None)
                if field is not None:
                    query = query.order_by(
                        field.desc() if sort_mech.descending else field.asc(),
                        Picture.id.desc() if sort_mech.descending else Picture.id.asc(),
                    )

        if offset > 0 or limit != sys.maxsize:
            query = query.offset(offset).limit(limit)

        return session.exec(query).all()

    @classmethod
    def comfyui_filter_clauses(
        cls,
        models_filter: Optional[List[str]],
        loras_filter: Optional[List[str]],
        stack_leaders_only: bool,
        leader_scope: list,
    ) -> list:
        """WHERE clauses for the ComfyUI checkpoint and LoRA filters.

        One clause per list, ANDed by the caller: ticking a checkpoint and a
        LoRA narrows to pictures made with both. Within one list the names are
        ORed, since a picture records one checkpoint and "either of these" is
        the only useful reading of two. Both list-reading paths (`find` and
        `find_unassigned`) take them from here, so a scope cannot drop them.

        With ``stack_leaders_only`` a leader also matches when a live member of
        its stack does, not only when the leader row itself does. Only members
        inside ``leader_scope``, the predicates the caller hands
        `stack_leader_filter`, count: under a share link a member outside it
        would tell the link what a picture it cannot see was made with.
        """
        # Imported lazily: predicate_filter imports Picture.
        from pixlstash.utils.query.predicate_filter import comfyui_leaf_parts

        clauses = []
        for models, loras in ((models_filter, None), (None, loras_filter)):
            self_parts, bind_params = comfyui_leaf_parts(models, loras)
            if not self_parts:
                continue
            # ``text()`` is opaque, so SQLAlchemy adds no parentheses of its
            # own, and SQL ``AND`` binds tighter than ``OR``.
            self_match = text(f"({' OR '.join(self_parts)})").bindparams(**bind_params)
            if not stack_leaders_only:
                clauses.append(self_match)
                continue
            # Uncorrelated, so SQLite lists the matching stacks once rather
            # than probing the scope again for every candidate row; inside it,
            # ``self_match`` and the scope test the member rows, not the leader.
            matching_stacks = (
                select(cls.stack_id)
                .where(
                    cls.stack_id.is_not(None),
                    cls.deleted.is_(False),
                    self_match,
                    *leader_scope,
                )
                .correlate(None)
            )
            clauses.append(or_(self_match, cls.stack_id.in_(matching_stacks)))
        return clauses

    @classmethod
    def stack_leader_filter(cls, scope_predicates: list):
        """Collapse a NARROWED grid to one row per stack, correctly.

        The leaders-only fast path represents a stack by its **global**
        ``stack_position == 0`` member. That is right only for an unnarrowed
        grid: any predicate that can hide that member - a project, an id list, a
        folder, a face facet - drops the whole stack from a grid whose own
        pictures are right there. The owner reported it as a set showing 5 tiles
        for its 6 members and no stack at all (#670/#1746).

        The rule is one sentence: **represent each stack by its best-ranked
        member that is itself in scope.** This is the single implementation of
        it. Before this there were three - the id-list branch here, the
        project branch here, and a fourth written for `find_unassigned` - and
        only the first had been made fast. The likeness sort's stack collapse
        (`_scoped_stack_leader_clause`) was a fifth, and now delegates here too:
        its correlated copy cost 4.96 s for an Unassigned count on 12k pictures,
        0.01 s through this filter (#2869).

        **The shape is the measured one, not the obvious one.** Comparing each
        candidate row against an aliased sibling re-evaluates the scope for
        every member of every stack: on a 19,822-picture vault a 6,641-id set
        view spent 102 ms on the COUNT(*) every grid load runs (4.6 ms for the
        unscoped fast path), and seconds once most rows in scope were stacked.
        Ranking is the same operation for every member of a stack, so it belongs
        in one pass: the derived table below resolves it once, SQLite
        materialises it and probes through an automatic index, and the same set
        view costs 9.7 ms for an identical id set. Do not "simplify" this back
        into a correlated sibling EXISTS.

        Re-measured when the folder and face scopes were added, on a
        20,000-picture vault with half its rows stacked across two folders:
        unscoped fast path **2.0 ms**, folder-scoped through this filter
        **9.1 ms**, folder-scoped on the unassigned view **13.8 ms**. The
        previous behaviour for a folder scope was the 2.0 ms fast path and it
        was wrong - it dropped every stack whose cover sat in another folder -
        so the ~7 ms is the price of the grid agreeing with itself, not a
        regression against a correct baseline.

        Args:
            scope_predicates: The narrowing clauses, against ``Picture`` itself.
                Must be the SAME predicates the outer query applies - two
                spellings of "in scope" is how the leader and the members get
                to disagree about which stack is showing.

        Returns:
            A clause for ``query.where(...)``: unstacked pictures, plus the
            in-scope leader of each stack.
        """
        cur_pos = func.coalesce(cls.stack_position, 999999)
        # One row per (stack, in-scope member), ranked by the SAME ordering the
        # correlated form compared on: NULL positions sort last, ties by id.
        ranked_members = (
            select(
                cls.stack_id.label("stack_id"),
                cls.id.label("member_id"),
                func.coalesce(cls.stack_position, 999999).label("member_pos"),
                func.row_number()
                .over(
                    partition_by=cls.stack_id,
                    order_by=(func.coalesce(cls.stack_position, 999999), cls.id),
                )
                .label("member_rank"),
            )
            .where(
                cls.stack_id.is_not(None),
                cls.deleted.is_(False),
                *scope_predicates,
            )
            .subquery("scoped_stack_members")
        )
        scoped_leader = (
            select(
                ranked_members.c.stack_id,
                ranked_members.c.member_id,
                ranked_members.c.member_pos,
            )
            .where(ranked_members.c.member_rank == 1)
            .subquery("scoped_stack_leader")
        )
        # Testing the one leader row is equivalent to "does ANY sibling outrank
        # me": if any member outranks this row, the best-ranked one does, and a
        # row never outranks itself. A stack with no in-scope, non-deleted
        # member at all (the trash view) has no leader row, so nothing outranks
        # the candidate and it is kept.
        leader_outranks_candidate = exists(
            select(scoped_leader.c.member_id).where(
                scoped_leader.c.stack_id == cls.stack_id,
                or_(
                    scoped_leader.c.member_pos < cur_pos,
                    (scoped_leader.c.member_pos == cur_pos)
                    & (scoped_leader.c.member_id < cls.id),
                ),
            )
        )
        return or_(cls.stack_id.is_(None), ~leader_outranks_candidate)

    @classmethod
    def build_unassigned_conditions(
        cls,
        *,
        enforce_stack_assignment: bool = False,
        assignment_project_id: Optional[int] = None,
        assignment_unassigned_project: bool = False,
        unassigned_by: Optional[str] = None,
        session: Optional[Session] = None,
        assignment_scope: Optional[AssignmentScope] = None,
    ) -> list:
        """Build SQL predicates for pictures that should count as unassigned.

        Unassigned means no named face and no set membership. ``unassigned_by``
        narrows it to one half: ``"character"`` (no named face, sets ignored)
        or ``"set"`` (in no set, faces ignored). ``None`` keeps both.

        When enforce_stack_assignment is enabled, any stack with at least one
        live assigned member (character face or set membership) is treated as
        assigned, so all pictures in that stack are excluded from unassigned
        queries.

        ``assignment_scope`` is what a scoped token can see (``None`` for the
        owner and a whole-library token, which keeps the rule unrestricted):
        only a face named as one of its characters, a membership of one of
        its sets and, for the stack rule, one of its pictures can make a
        picture assigned. A token therefore cannot learn that its picture is
        in a set it cannot see, or that a picture outside its scope is named
        or in a set. The ids go into temp tables on ``session`` rather than
        bound parameters, so a scope of any size stays under SQLite's limit.

        When assignment project scope is provided, assignment is evaluated only
        against characters/sets in that same project scope. Since issue #125 a
        character or set may belong to several projects, so the scope predicates
        read the membership join tables rather than the primary-project FK.
        """
        if assignment_scope is not None and session is None:
            raise ValueError(
                "build_unassigned_conditions needs a session to apply an "
                "assignment_scope"
            )
        check_faces = unassigned_by != "set"
        check_sets = unassigned_by != "character"
        visible_characters = visible_sets = None
        if assignment_scope is not None:
            # Imported lazily: the service package imports db_models.
            from pixlstash.utils.service.scope_table import scope_id_subquery

            if check_faces:
                visible_characters = scope_id_subquery(
                    session,
                    assignment_scope.character_ids,
                    name="_pixlstash_visible_character_ids",
                )
            if check_sets:
                visible_sets = scope_id_subquery(
                    session,
                    assignment_scope.set_ids,
                    name="_pixlstash_visible_set_ids",
                )

        if assignment_unassigned_project:
            project_scope = character_in_no_project()
            set_scope = picture_set_in_no_project()
        elif assignment_project_id is not None:
            project_scope = character_in_project(assignment_project_id)
            set_scope = picture_set_in_project(assignment_project_id)
        else:
            project_scope = None
            set_scope = None

        assigned_face_query = select(Face.id).where(
            Face.picture_id == cls.id,
            Face.character_id.is_not(None),
        )
        if project_scope is not None:
            assigned_face_query = assigned_face_query.join(
                Character, Character.id == Face.character_id
            ).where(project_scope)
        if visible_characters is not None:
            assigned_face_query = assigned_face_query.where(
                Face.character_id.in_(visible_characters)
            )

        assigned_set_query = select(PictureSetMember.picture_id).where(
            PictureSetMember.picture_id == cls.id
        )
        if set_scope is not None:
            assigned_set_query = assigned_set_query.join(
                PictureSet,
                PictureSet.id == PictureSetMember.set_id,
            ).where(set_scope)
        if visible_sets is not None:
            assigned_set_query = assigned_set_query.where(
                PictureSetMember.set_id.in_(visible_sets)
            )

        conditions = []
        if check_faces:
            conditions.append(~exists(assigned_face_query))
        if check_sets:
            conditions.append(~exists(assigned_set_query))

        if not enforce_stack_assignment:
            return conditions

        # ``IS NOT 1``, not ``IS 0``: an indexable ``deleted`` term can tie with
        # ``ix_picture_stack_id`` for these correlated lookups and win.
        stack_picture = aliased(cls)
        stack_assigned_face_query = (
            select(Face.id)
            .join(stack_picture, stack_picture.id == Face.picture_id)
            .where(
                stack_picture.stack_id.is_not(None),
                stack_picture.stack_id == cls.stack_id,
                stack_picture.deleted.is_not(True),
                Face.character_id.is_not(None),
            )
        )
        if project_scope is not None:
            stack_assigned_face_query = stack_assigned_face_query.join(
                Character, Character.id == Face.character_id
            ).where(project_scope)
        if visible_characters is not None:
            stack_assigned_face_query = stack_assigned_face_query.where(
                Face.character_id.in_(visible_characters)
            )

        stack_assigned_set_query = (
            select(PictureSetMember.picture_id)
            .join(
                stack_picture,
                stack_picture.id == PictureSetMember.picture_id,
            )
            .where(
                stack_picture.stack_id.is_not(None),
                stack_picture.stack_id == cls.stack_id,
                stack_picture.deleted.is_not(True),
            )
        )
        if set_scope is not None:
            stack_assigned_set_query = stack_assigned_set_query.join(
                PictureSet,
                PictureSet.id == PictureSetMember.set_id,
            ).where(set_scope)
        if visible_sets is not None:
            stack_assigned_set_query = stack_assigned_set_query.where(
                PictureSetMember.set_id.in_(visible_sets)
            )
        if assignment_scope is not None:
            mates = scope_id_subquery(
                session,
                assignment_scope.picture_ids,
                name="_pixlstash_stack_mate_ids",
            )
            stack_assigned_face_query = stack_assigned_face_query.where(
                stack_picture.id.in_(mates)
            )
            stack_assigned_set_query = stack_assigned_set_query.where(
                stack_picture.id.in_(mates)
            )

        if check_faces:
            conditions.append(~exists(stack_assigned_face_query))
        if check_sets:
            conditions.append(~exists(stack_assigned_set_query))
        return conditions

    @staticmethod
    def fetch_features(session, picture_ids):
        """
        Fetch faces for a list of picture IDs.
        Returns:
            faces_by_pic: dict[picture_id, list[Face]]
        """
        id_scope = _picture_id_filter(session, picture_ids, repeated=False)
        faces = session.exec(select(Face).where(Face.picture_id.in_(id_scope))).all()

        faces_by_pic = {}
        for face in faces:
            faces_by_pic.setdefault(face.picture_id, []).append(face)

        return (
            faces_by_pic,
            {},
            {},
            {},
        )
