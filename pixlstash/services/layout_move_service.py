"""The move engine: place a new picture, and move an existing one when it must.

v1.11 Phase 4b (``docs/plans/v1.11.0-existing-library.md`` §4). The layout model
in ``utils/library_layout.py`` decides *where*; this decides *whether*, and then
does it.

**Two jobs, one primitive.** ``render`` says where a picture with no folder yet
belongs, and ``relocate`` says where one with a folder has to go - and returns
``None``, which is the answer almost every time, for every case the rule calls
still true. Adding a second project or a second person changes nothing here:
the folder said "this is a 2024 Shoots picture" and it still is.

**Opt-in by construction.** A root with no ``layout`` is not laid out, and
:func:`layout_roots` simply does not return it. That is why pointing PixlStash
at somebody's curated library moves nothing: there is no layout until the owner
picks one, and even then the paths that produced the assignments are true the
moment they are written.

**Every move is recorded** in ``picture_move`` before anything walks the tree
again, so the reference-folder scan can tell PixlStash's own write from the
owner's. Without that record Phase 5 reads our move back as intent, unfiles the
picture, and the two flip each other forever over real files.

**An emptied folder is kept.** Nothing here calls ``rmdir``. A folder the owner
made is theirs, and one PixlStash made is a place they may already have put
something we cannot see.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Iterable, Optional

from sqlalchemy import and_, func, or_
from sqlmodel import Session, delete, select

from pixlstash.db_models import (
    Character,
    Face,
    Picture,
    PictureProjectMember,
    PictureSet,
    PictureSetMember,
    Project,
    ReferenceFolder,
    Tag,
)
from pixlstash.db_models.library_settings import LibrarySettings
from pixlstash.db_models.picture_move import (
    REASON_FOLDER,
    REASON_LAYOUT,
    REASON_RENAME,
    RETENTION_S,
    PictureMove,
)
from pixlstash.database import DBPriority
from pixlstash.pixl_logging import get_logger
from pixlstash.services.model_mover import publish_no_clobber
from pixlstash.utils.caption_file_utils import (
    xmp_files_beside,
    xmp_is_ambiguous,
    xmp_sidecars,
)
from pixlstash.utils.image_processing.image_utils import THUMBNAIL_EXTENSION, ImageUtils
from pixlstash.utils.path_mapper import PathMapper
from pixlstash.utils.path_utils import (
    may_be_file,
    path_is_within,
    resolve_path_within,
)
from pixlstash.utils.sql_chunking import SQLITE_ID_CHUNK, chunked
from pixlstash.utils.library_layout import (
    DEFAULT_LAYOUT,
    Facet,
    # The component-level fold, deliberately not ``folder_match_key``: an
    # on-disk name is already a folder name, and running ``folder_name`` over it
    # again would read the real directory ``A:B`` as the entity ``A_B``.
    _match_key,
    folder_match_key,
    format_layout,
    match_destination,
    FacetVocabulary,
    Layout,
    folder_name,
    parse_layout,
    name_index,
    read_components,
    relocate,
    render,
)

logger = get_logger(__name__)

#: The operation type the frontend keys its undo affordance off. Named like its
#: siblings (``pictures.scrapheap.move``, ``pictures.rotate``) because the
#: string is part of the API contract.
OP_LAYOUT_MOVE = "pictures.layout.move"

#: How many pictures one pass of the engine plans and moves. Small because the
#: unit of work is a file move on the owner's disk, and because the count that
#: is reported and the undo that reverses it should describe something a person
#: can still hold in their head.
BATCH_SIZE: int = 200


@dataclass(frozen=True)
class LayoutRoot:
    """A folder tree that has a layout, and the layout it has.

    Attributes:
        path: Absolute path to the root.
        layout: The parsed layout.
        reference_folder_id: The reference folder this is, or ``None`` for the
            library's own picture root. The two differ in exactly one way that
            matters here - a reference picture stores an absolute ``file_path``
            and a library one stores a path relative to the root - and
            :func:`relative_folder` is where that difference lives.
    """

    path: str
    layout: Layout
    reference_folder_id: Optional[int]


@dataclass
class PlannedMove:
    """One file the engine intends to move, resolved down to absolute paths."""

    picture_id: int
    root: LayoutRoot
    source_path: str
    destination_path: str
    #: What goes into ``Picture.file_path``: relative for a library picture,
    #: absolute for a reference-folder one.
    stored_path: str
    #: What ``Picture.file_path`` held before the move - the journal's ``old_path``
    #: and the thumbnail's old key. Optional because a row can carry no path at
    #: all, in which case callers fall back to the resolved source.
    old_stored_path: Optional[str]
    sidecars: list[tuple[str, str, str]] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Reading the library
# ---------------------------------------------------------------------------


def layout_roots(session: Session, image_root: Optional[str]) -> dict:
    """Return every root that has a layout, keyed by reference-folder id.

    ``None`` keys the library's own picture root. A root whose stored layout
    cannot be parsed is left out and logged rather than guessed at: a layout
    with a segment silently dropped would move files somewhere nobody chose.
    """
    roots: dict = {}

    settings = session.exec(select(LibrarySettings)).first()
    if settings is not None and settings.layout and image_root:
        layout = _parse(settings.layout, settings.layout_unfiled, "this library")
        if layout is not None:
            roots[None] = LayoutRoot(
                path=os.path.abspath(image_root),
                layout=layout,
                reference_folder_id=None,
            )

    for folder in session.exec(
        select(ReferenceFolder).where(ReferenceFolder.layout.is_not(None))
    ).all():
        if folder.id is None or not folder.folder:
            continue
        layout = _parse(folder.layout, folder.layout_unfiled, folder.folder)
        if layout is not None:
            roots[folder.id] = LayoutRoot(
                path=os.path.abspath(folder.folder),
                layout=layout,
                reference_folder_id=folder.id,
            )
    return roots


def _parse(text: str, unfiled: Optional[str], where: str) -> Optional[Layout]:
    """Parse a stored layout, or log why it was ignored and return ``None``."""
    try:
        return parse_layout(text, unfiled or DEFAULT_LAYOUT.unfiled)
    except ValueError as exc:
        logger.error(
            "Layout for %s is not usable (%r, unfiled %r): %s. Nothing will be "
            "placed or moved there until it is corrected.",
            where,
            text,
            unfiled,
            exc,
        )
        return None


def library_vocabulary(session: Session, layouts: Iterable[Layout]) -> FacetVocabulary:
    """Return every entity name in the library, per facet the layouts use.

    Only the facets some layout actually names are loaded. The tag facet is the
    reason: a library has a handful of projects and thousands of distinct tags,
    and reading them all to answer a question no layout asked would be the most
    expensive part of a pass that usually decides nothing.

    **This is the language the folder names are read in**, and it is what
    separates "names a project this picture has left" (false, it moves) from
    "names nothing PixlStash knows about" (unreadable, it never moves). Deleting
    an entity therefore takes its name out of the language and freezes every
    folder named after it, which is the safe direction.
    """
    wanted = {
        facet for layout in layouts for segment in layout.segments for facet in segment
    }
    vocabulary: dict = {}
    if Facet.PROJECT in wanted:
        vocabulary[Facet.PROJECT] = [
            name for name in session.exec(select(Project.name)).all() if name
        ]
    if Facet.SET in wanted:
        vocabulary[Facet.SET] = [
            name for name in session.exec(select(PictureSet.name)).all() if name
        ]
    if Facet.PERSON in wanted:
        vocabulary[Facet.PERSON] = [
            name for name in session.exec(select(Character.name)).all() if name
        ]
    if Facet.TAG in wanted:
        vocabulary[Facet.TAG] = [
            tag for tag in session.exec(select(Tag.tag).distinct()).all() if tag
        ]
    return vocabulary


def picture_facets(session: Session, picture_ids: Iterable[int]) -> dict:
    """Return ``{picture_id: {facet: [name, ...]}}`` for *picture_ids*.

    Names are ordered most-preferred first, and the order is fixed rather than
    chosen: ``Picture.project_id`` (the picture's primary project) leads, then
    every other membership by ascending row id, and sets and people likewise.
    A picture in three projects therefore renders into the same folder today and
    tomorrow - which matters because an unstable choice would make the engine
    move files back and forth for no change at all.
    """
    ids = sorted({int(pid) for pid in picture_ids})
    if not ids:
        return {}
    facets: dict = {
        pid: {Facet.PROJECT: [], Facet.SET: [], Facet.PERSON: [], Facet.TAG: []}
        for pid in ids
    }

    primary: dict = {}
    for picture_id, project_id in session.exec(
        select(Picture.id, Picture.project_id).where(Picture.id.in_(ids))
    ).all():
        if project_id is not None:
            primary[int(picture_id)] = int(project_id)

    for picture_id, name, project_id in session.exec(
        select(PictureProjectMember.picture_id, Project.name, Project.id)
        .join(Project, Project.id == PictureProjectMember.project_id)
        .where(PictureProjectMember.picture_id.in_(ids))
        .order_by(Project.id)
    ).all():
        if name:
            bucket = facets[int(picture_id)][Facet.PROJECT]
            if primary.get(int(picture_id)) == int(project_id):
                bucket.insert(0, name)
            else:
                bucket.append(name)

    for picture_id, name in session.exec(
        select(PictureSetMember.picture_id, PictureSet.name)
        .join(PictureSet, PictureSet.id == PictureSetMember.set_id)
        .where(PictureSetMember.picture_id.in_(ids))
        .order_by(PictureSet.id)
    ).all():
        if name:
            facets[int(picture_id)][Facet.SET].append(name)

    seen_people: dict = {}
    for picture_id, name, character_id in session.exec(
        select(Face.picture_id, Character.name, Character.id)
        .join(Character, Character.id == Face.character_id)
        .where(Face.picture_id.in_(ids))
        .order_by(Character.id)
    ).all():
        if not name:
            continue
        key = (int(picture_id), int(character_id))
        if key in seen_people:
            continue
        seen_people[key] = True
        facets[int(picture_id)][Facet.PERSON].append(name)

    for picture_id, tag in session.exec(
        select(Tag.picture_id, Tag.tag).where(Tag.picture_id.in_(ids)).order_by(Tag.tag)
    ).all():
        if tag:
            facets[int(picture_id)][Facet.TAG].append(tag)

    return facets


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------


def absolute_path(picture: Picture, root: LayoutRoot) -> Optional[str]:
    """Return the picture's file as an absolute path under *root*, or ``None``.

    ``None`` when the stored path resolves outside the root. That is not a
    tidiness check: everything below moves a file, and a row whose path escaped
    its root is exactly the row a move must not act on.
    """
    stored = picture.file_path
    if not stored:
        return None
    resolved = os.path.abspath(
        stored if os.path.isabs(stored) else os.path.join(root.path, stored)
    )
    # ``path_is_within`` rather than a hand-rolled prefix test: it is what every
    # other read path in the product uses, it normalises case on Windows, and it
    # accepts a root reached through a different alias of the same directory,
    # which a hand-rolled ``startswith`` refuses. Its documented lenience - a
    # symlink planted *inside* the root pointing out of it - is closed one step
    # later, at the only place it could matter here: ``_prepare_move`` declines
    # a source that is a link at all.
    if not path_is_within(resolved, root.path):
        return None
    return resolved


def relative_folder(absolute: str, root: LayoutRoot) -> str:
    """Return the folder the picture is in, relative to the root, ``/``-joined."""
    relative = os.path.relpath(os.path.dirname(absolute), root.path)
    if relative in (".", os.curdir):
        return ""
    return relative.replace(os.sep, "/")


def stored_form(absolute: str, root: LayoutRoot) -> str:
    """Return the value ``Picture.file_path`` should hold for *absolute*.

    Absolute for a reference-folder picture, relative for a library one - the
    two conventions the rest of the product already reads (``get_thumbnail_path``
    branches on exactly this).
    """
    if root.reference_folder_id is not None:
        return absolute
    return os.path.relpath(absolute, root.path).replace(os.sep, "/")


def destination_folder(facets, root: LayoutRoot) -> str:
    """Return the folder a *new* picture belongs in, relative to the root."""
    return render(facets, root.layout)


def placement_subfolder(
    session: Session,
    image_root: Optional[str],
    *,
    project_id: Optional[int] = None,
    set_id: Optional[int] = None,
) -> str:
    """Return where a picture being imported belongs, relative to the root.

    Job one of the engine, and the cheap half: a picture that has never had a
    folder cannot have a false one, so this is ``render`` and nothing else.

    ``""`` when the library root has no layout - every library today - and the
    import writes where it always did.

    **Only the assignments that are already true are used.** A drop-to-person
    import carries a *pending* character id: the picture has no faces yet, so
    it is not that person's until face extraction says so, and writing it into
    their folder now would make the folder false the moment anything read it.
    It lands unfiled instead and leaves on its own when the face lands - which
    is exactly what the unfiled folder is drawn as doing.
    """
    root = layout_roots(session, image_root).get(None)
    if root is None:
        return ""
    facets: dict = {Facet.PROJECT: [], Facet.SET: [], Facet.PERSON: [], Facet.TAG: []}
    if project_id is not None:
        project = session.get(Project, int(project_id))
        if project is not None and project.name:
            facets[Facet.PROJECT].append(project.name)
    if set_id is not None:
        picture_set = session.get(PictureSet, int(set_id))
        if picture_set is not None and picture_set.name:
            facets[Facet.SET].append(picture_set.name)
    return destination_folder(facets, root)


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------


def plan_moves(
    session: Session,
    picture_ids: Iterable[int],
    image_root: Optional[str],
) -> tuple[list, list]:
    """Work out which of *picture_ids* have to move, and where to.

    Nothing is touched. This is the "counted before it happens" half: the caller
    reports ``len(plan)`` and can show it before a single file is renamed.

    Returns:
        ``(plan, skipped)`` - the moves to make, and ``(picture_id, reason)``
        for every candidate that was considered and left alone for a reason
        worth naming. A picture whose folder is simply still true is in
        neither: that is the ordinary answer, not an exception.
    """
    ids = sorted({int(pid) for pid in picture_ids})
    if not ids:
        return [], []
    roots = layout_roots(session, image_root)
    if not roots:
        return [], []

    vocabulary = library_vocabulary(session, [root.layout for root in roots.values()])
    facets_by_id = picture_facets(session, ids)
    pictures = session.exec(select(Picture).where(Picture.id.in_(ids))).all()

    plan: list = []
    skipped: list = []
    claimed: set = set()
    listed: dict = {}
    for picture in pictures:
        if picture.id is None or picture.deleted:
            continue
        root = roots.get(picture.reference_folder_id)
        if root is None:
            continue
        source = absolute_path(picture, root)
        if source is None:
            skipped.append((picture.id, "path_outside_root"))
            continue
        facets = facets_by_id.get(int(picture.id), {})
        destination = relocate(
            relative_folder(source, root), facets, root.layout, vocabulary
        )
        if destination is None:
            continue
        move, reason = _prepare_move(
            picture, root, source, destination, claimed, listed
        )
        if move is None:
            skipped.append((picture.id, reason))
            continue
        plan.append(move)
    return plan, skipped


def _destination_stays_inside(root_path: str, destination_path: str) -> bool:
    """Whether writing *destination_path* actually lands inside *root_path*.

    The rendered components cannot escape lexically - ``folder_name`` strips
    every separator and refuses ``..`` - but a **directory that already exists
    inside the root can be a symlink**, and ``os.makedirs(exist_ok=True)``
    traverses one happily. Without this a project folder linked to another
    volume, or one planted there, would take the write out of the library and
    the row would go on naming a path inside it.

    Resolved, not lexical, and applied to the **deepest ancestor that exists**:
    that is the only part a link can be hiding in, and everything below it is
    created here as a plain directory. ``resolve_path_within`` is the same
    strict primitive the rotate sink uses (#1024).

    **The price is deliberate and it is small.** A picture whose destination
    folder is a symlinked subfolder is declined and stays exactly where it is -
    which is this engine's default answer to almost everything anyway, not a
    feature the owner loses. That is why the strict form is affordable here and
    was contentious for rotate, where refusing meant a photo that could not be
    turned at all.
    """
    ancestor = os.path.dirname(destination_path)
    while ancestor and not os.path.exists(ancestor):
        parent = os.path.dirname(ancestor)
        if parent == ancestor:
            break
        ancestor = parent
    try:
        resolve_path_within(root_path, ancestor)
    except ValueError as exc:
        logger.error(
            "Layout move: %s resolves through to somewhere outside the library "
            "root %r (%s), so the picture is left where it is. A folder inside "
            "the library is a symbolic link to another location; move it back "
            "or take that folder out of the layout's levels.",
            ancestor,
            root_path,
            exc,
        )
        return False
    return True


def _sidecar_plan(
    picture: Picture,
    source: str,
    destination: str,
    root: LayoutRoot,
    xmp_files: Iterable[str],
) -> list:
    """Return ``(field, source, destination)`` for each sidecar that travels.

    A tags or description sidecar is *this file's* metadata written beside it,
    so leaving it behind would strand the owner's captions in a folder the
    picture has left and let the next scan read them as somebody else's.

    A layout move normally changes the folder and never the file name, so the
    sidecar keeps its own name too and only its folder changes. **The one
    exception is Phase 4c's collision suffix**, which does change the picture's
    name - and a sidecar pairs with its picture by *stem*, so it has to carry
    the same suffix or it lands beside a picture it no longer names (and
    collides with the sidecar of whatever file was already there). Only a
    sidecar inside the same root is carried: one pointed anywhere else is not
    this tree's to rearrange.

    The *xmp_files* of other photo programs travel too, and so do caption files
    no row names. Their field is ``None``.
    """
    carried = []
    destination_dir = os.path.dirname(destination)
    source_stem = os.path.splitext(os.path.basename(source))[0]
    destination_stem = os.path.splitext(os.path.basename(destination))[0]
    recorded = {
        "tags_file": picture.tags_file,
        "description_file": picture.description_file,
    }
    others = [(None, path) for path in xmp_files if path not in recorded.values()]
    for attribute, sidecar in [*recorded.items(), *others]:
        if not sidecar or not os.path.isfile(sidecar):
            continue
        sidecar_abs = os.path.abspath(sidecar)
        if not path_is_within(sidecar_abs, root.path):
            continue
        if os.path.dirname(sidecar_abs) != os.path.dirname(source):
            # Not a sibling of the picture. Leave it where it is rather than
            # relocating a file the move has no claim on.
            continue
        name = os.path.basename(sidecar_abs)
        if destination_stem != source_stem and name.startswith(source_stem):
            name = destination_stem + name[len(source_stem) :]
        carried.append((attribute, sidecar_abs, os.path.join(destination_dir, name)))
    return carried


# ---------------------------------------------------------------------------
# Doing it
# ---------------------------------------------------------------------------


def apply_moves(
    session: Session,
    plan: list,
    *,
    image_root: Optional[str],
    reason: str = REASON_LAYOUT,
    applied: Optional[list] = None,
) -> list:
    """Move the planned files and repoint their rows. Returns the moved ids.

    Ordering per picture: **claim the destination, drop the source name, carry
    the thumbnail and sidecars, then write the row.** The claim is
    ``publish_no_clobber``, the same single-syscall primitive the model shelf
    uses, so a name that appeared since the plan was made is refused rather than
    overwritten - this walks the owner's own library and there is no file here
    it is entitled to destroy.

    A picture that cannot be moved is skipped and logged; the rest of the batch
    still goes.

    **The caller owns the rollback, and must have one.** Every move this makes
    is appended to *applied* as it happens, so a failure anywhere in the
    caller's transaction - not only inside this function - can put the files
    back with :func:`rollback_applied_moves`. That is not tidiness: the writer
    thread rolls the session back on any exception, and a row left naming a path
    where no file is does not merely look wrong, it is purged by
    ``MissingFilePurgeFinder`` within the hour, taking the picture's tags, sets
    and score with it. A caller that passes no *applied* list gets a local
    rollback covering this function alone, which is strictly weaker.

    **This single-transaction form does the filesystem work on whatever thread
    the session belongs to**, which for the writer thread means the renames run
    inside its open transaction. Production callers run the three phases
    separately instead - :func:`journal_moves` and commit, then
    :func:`move_planned_files` off the writer, then :func:`record_moves` - and
    only that ordering survives a power loss: the committed journal names both
    paths, so ``MissingFilePurgeTask`` repairs the row rather than deleting the
    picture. This form is kept for callers already inside a short transaction of
    their own, and for the tests that drive one batch end to end.

    Args:
        applied: Appended to, in order, with every move that reached the disk.
            The caller passes its own list and reverses it on failure.
    """
    done: list = applied if applied is not None else []
    try:
        landed = move_planned_files(plan, applied=done)
        journal_moves(session, [move for move, _ in landed], reason=reason)
        return record_moves(session, landed, image_root=image_root)
    except BaseException:
        rollback_applied_moves(done, image_root)
        raise


def move_planned_files(
    plan: list,
    *,
    applied: Optional[list] = None,
    should_stop=None,
) -> list:
    """Do the filesystem half of a move. **No session, no writer thread.**

    Returns one ``(move, carried_sidecars)`` pair per file that reached its
    destination, in the order they landed.

    Separating this from the row writes is the point. Up to ``BATCH_SIZE``
    renames used to run inside the serialised writer's own open transaction, so
    a shutdown or a library switch could dispose the engine part way through:
    the writer finished its remaining renames, its ``commit()`` then raised, and
    the rollback meant to save it is best-effort by construction. Doing the I/O
    on the calling thread leaves the writer two short bursts either side of it,
    neither of which outlives a shutdown join.

    Args:
        applied: Appended to, in order, with every move that reached the disk,
            so the caller can reverse them with :func:`rollback_applied_moves`.
        should_stop: Optional predicate polled between files. What has already
            moved stays moved and is still recorded by the caller.
    """
    done: list = applied if applied is not None else []
    landed: list = []
    xmp_files: list = []
    for move in plan:
        if should_stop is not None and should_stop():
            logger.info(
                "Layout move: stopped after %d of %d file(s); what moved stays "
                "moved and is recorded.",
                len(landed),
                len(plan),
            )
            break
        others = [sidecar for sidecar in move.sidecars if sidecar[0] is None]
        move.sidecars = [sidecar for sidecar in move.sidecars if sidecar[0]]
        carried = _move_one_file(move)
        if carried is None:
            continue
        done.append(move)
        landed.append((move, carried))
        xmp_files.append((move, others))
    # Last, when every picture has its new name.
    listed: dict = {}
    for move, others in xmp_files:
        _carry_sidecars(
            move,
            [
                sidecar
                for sidecar in others
                if not xmp_is_ambiguous(sidecar[2], move.destination_path, listed)
            ],
        )
    return landed


def journal_moves(
    session: Session, moves: list, *, reason: str = REASON_LAYOUT
) -> None:
    """Write one :class:`PictureMove` row per move in *moves*.

    Callers that run the phases separately journal the **whole plan and commit
    it before a single file moves**, which is what turns a crash between the
    rename and the row write from permanent loss into a repair:
    ``MissingFilePurgeTask`` finds the row, sees the file sitting at
    ``new_path``, and repoints the picture instead of deleting it. Rows for
    files that then did not move are dropped again by
    :func:`drop_unlanded_journal`.
    """
    for move in moves:
        session.add(
            PictureMove(
                picture_id=move.picture_id,
                old_path=move.old_stored_path or move.source_path,
                new_path=move.stored_path,
                reason=reason,
            )
        )


def open_folder_moves(
    session: Session, moves: list[tuple[int, str, str]]
) -> dict[int, tuple[str, str]]:
    """Journal the moves a route is about to make, and commit.

    Takes ``(picture_id, old_path, new_path)`` for each file. Returns the paths
    by journal row id, for :func:`close_folder_moves`.
    """
    rows = [
        PictureMove(
            picture_id=picture_id,
            old_path=old_path,
            new_path=new_path,
            reason=REASON_FOLDER,
        )
        for picture_id, old_path, new_path in moves
    ]
    session.add_all(rows)
    session.flush()
    opened = {row.id: (row.old_path, row.new_path) for row in rows}
    session.commit()
    return opened


def repoint_moved_pictures(
    session: Session,
    landed: list[tuple[Picture, str]],
    path_mapper: Optional[PathMapper],
) -> None:
    """Point each picture at the path its file has now. The caller commits.

    A reference folder's picture changes its folder with its path: removing the
    folder it left would otherwise delete it. A path in no reference folder,
    where a relocation stopped half way, leaves the folder as it is.
    """
    path_mapper = path_mapper or PathMapper()
    # By spelling alone: this runs on the writer, and a look at a path on a
    # hung share would hold up every other write.
    folders = [
        (folder.id, os.path.join(path_mapper.resolve(folder.folder), ""))
        for folder in session.exec(select(ReferenceFolder)).all()
    ]
    for picture, path in landed:
        picture.file_path = path
        if picture.reference_folder_id is not None:
            picture.original_file_name = os.path.basename(path)
            for folder_id, root in folders:
                if os.path.normcase(path).startswith(os.path.normcase(root)):
                    picture.reference_folder_id = folder_id
                    break
        session.add(picture)


def close_folder_moves(
    session: Session,
    journal_ids: list[int],
    path_mapper: PathMapper,
    *,
    stayed: bool = False,
) -> list[tuple[str, str]]:
    """End the moves :func:`open_folder_moves` journalled. The caller commits.

    A scan that ran meanwhile may have pointed a picture at its new path. That
    is taken back, so the caller finds every picture as it was before the move.
    With *stayed* the files are at their new paths for good, and the pictures
    still at the old ones are pointed there instead. Returns ``(from, to)`` for
    each picture changed: the scan carried their thumbnails along.
    """
    here, there = PictureMove.new_path, PictureMove.old_path
    if stayed:
        here, there = there, here
    changed = []
    for chunk in chunked(journal_ids):
        repointed = session.exec(
            select(Picture, there)
            .join(PictureMove, PictureMove.picture_id == Picture.id)
            .where(PictureMove.id.in_(chunk))
            .where(Picture.file_path == here)
        ).all()
        changed.extend((picture.file_path, path) for picture, path in repointed)
        repoint_moved_pictures(session, repointed, path_mapper)
        session.exec(delete(PictureMove).where(PictureMove.id.in_(chunk)))
    return changed


def drop_unlanded_journal(session: Session, plan: list, landed: list) -> int:
    """Delete the intent rows for planned moves that never reached the disk.

    A row naming a move that did not happen would let a later, genuine
    owner-made move between the same two paths be dismissed as ours - the exact
    thing ``RETENTION_S`` exists to bound. Returns how many were dropped.
    """
    landed_ids = {move.picture_id for move, _ in landed}
    stale = [move for move in plan if move.picture_id not in landed_ids]
    if not stale:
        return 0
    dropped = 0
    for move in stale:
        old_path = move.old_stored_path or move.source_path
        rows = session.exec(
            select(PictureMove)
            .where(PictureMove.old_path == old_path)
            .where(PictureMove.new_path == move.stored_path)
        ).all()
        for row in rows:
            session.delete(row)
            dropped += 1
    return dropped


def record_moves(session: Session, landed: list, *, image_root: Optional[str]) -> list:
    """Point each moved picture's row at where its file now is.

    Takes the ``(move, carried_sidecars)`` pairs :func:`move_planned_files`
    returned, so only sidecars that genuinely arrived are written into the row.
    """
    moved: list = []
    # Every file has landed, so what sits at each old path's render names is
    # final, and one lookup settles which of them are pictures.
    pictures = pictures_at_renders(
        session,
        image_root,
        [move.old_stored_path or move.source_path for move, _ in landed],
        [move.stored_path for move, _ in landed],
    )
    for move, carried in landed:
        picture = session.get(Picture, move.picture_id)
        if picture is None:
            logger.warning(
                "Layout move: picture %d vanished before its move to %s could "
                "be recorded; the file is at the new path and the next scan "
                "will re-import it.",
                move.picture_id,
                move.destination_path,
            )
            continue
        picture.file_path = move.stored_path
        if not _carry_thumbnail(
            image_root,
            move.old_stored_path or move.source_path,
            move.stored_path,
            lambda stored: stored.casefold() in pictures,
        ):
            # Nothing to carry, or it could not be carried. Point
            # MissingThumbnailFinder at the picture instead of leaving the
            # row claiming a bitmap that is not at the new name.
            picture.thumbnail_width = None
            picture.thumbnail_height = None
        for attribute, _, destination in move.sidecars:
            if attribute and attribute in carried:
                setattr(picture, attribute, destination)
        # The debounce stamp is spent either way: the question has been
        # asked and answered.
        picture.layout_check_due_at = None
        session.add(picture)
        moved.append(move.picture_id)
    return moved


def rollback_applied_moves(applied: list, image_root: Optional[str] = None) -> None:
    """Put every already-moved file back, newest first. Best effort.

    Runs while an error is already on its way to the caller and must not replace
    it, so every failure here is logged and swallowed. A file that cannot be put
    back is named in the log, because that one is the residue somebody has to
    know about.
    """
    for move in reversed(applied):
        _undo_one_file(move, image_root)
    applied.clear()


def _move_one_file(move: PlannedMove) -> Optional[list]:
    """Move one picture and its sidecars.

    Returns the sidecar **attribute names that actually reached their
    destination**, or ``None`` when the picture itself was left alone. The
    distinction is load-bearing: a sidecar that could not be carried must not be
    written into the row, or the row names a caption file that is still sitting
    at the old path and the owner's text is lost to the UI.
    """
    try:
        os.makedirs(os.path.dirname(move.destination_path), exist_ok=True)
        publish_no_clobber(move.source_path, move.destination_path)
    except OSError as exc:
        logger.error(
            "Layout move: could not move %s to %s (%s); the file is left exactly "
            "where it is and the picture keeps its current folder.",
            move.source_path,
            move.destination_path,
            exc,
        )
        return None
    sidecars, move.sidecars = move.sidecars, []
    return _carry_sidecars(move, sidecars)


def _carry_sidecars(move: PlannedMove, sidecars: list) -> list:
    """Move *sidecars* of a picture that has moved; return the fields of those
    that arrived. Only these are added to ``move.sidecars``, so an undo takes
    only what this move brought."""
    carried: list = []
    for attribute, source, destination in sidecars:
        try:
            publish_no_clobber(source, destination)
        except OSError as exc:
            # The picture has already moved. A sidecar left behind is visible
            # and repairable; refusing the whole move now is not, because the
            # image is at the new name. The row keeps naming the old path,
            # which is exactly where the sidecar still is.
            logger.warning(
                "Layout move: moved %s but could not carry its sidecar %s to %s "
                "(%s); the sidecar is still at the old path and the row keeps "
                "naming it there.",
                move.destination_path,
                source,
                destination,
                exc,
            )
            continue
        move.sidecars.append((attribute, source, destination))
        carried.append(attribute)
    return carried


def _undo_one_file(move: PlannedMove, image_root: Optional[str] = None) -> None:
    """Put one already-moved file back, best effort, while an error is in flight.

    The thumbnail comes back with it. ``_carry_thumbnail`` renamed the bitmap to
    a name derived from the new path, and leaving it there would strand it where
    nothing ever looks while the row - restored to its old path - still claims a
    non-NULL ``thumbnail_width``, so ``MissingThumbnailFinder`` would not
    regenerate one either.
    """
    for _, source, destination in move.sidecars:
        _restore_file(destination, source)
    _restore_file(move.destination_path, move.source_path)
    _carry_thumbnail(
        image_root, move.stored_path, move.old_stored_path or move.source_path
    )


def _restore_file(current: str, original: str) -> None:
    try:
        if os.path.exists(current):
            os.makedirs(os.path.dirname(original), exist_ok=True)
            publish_no_clobber(current, original)
    except OSError as exc:
        logger.error(
            "Layout move: could not put %s back at %s (%s). The file is at the "
            "new path with no row naming it; the next scan re-imports it.",
            current,
            original,
            exc,
        )


def _carry_thumbnail(
    image_root: Optional[str],
    old_stored: str,
    new_stored: str,
    is_picture: Optional[Callable[[str], bool]] = None,
) -> bool:
    """Move a moved picture's thumbnail (and derived files) to its new name.

    **Both arguments are the STORED form of the path**; see
    ``ImageUtils.carry_thumbnail``, which does the work and, given
    *is_picture*, drops the renders cached beside the old path.
    """
    return ImageUtils.carry_thumbnail(image_root, old_stored, new_stored, is_picture)


def pictures_at_renders(
    session: Session,
    image_root: Optional[str],
    old_paths: Iterable[str],
    landing: Iterable[str] = (),
) -> set[str]:
    """Which renders cached beside *old_paths* are pictures; casefolded stored names.

    The legacy thumbnail beside a library picture (``<stem>_thumb.webp``) is
    asked about too, since ``ImageUtils.remove_thumbnail`` removes it with the
    renders. A file at one of these names is a picture when one of this pass
    lands there (*landing*, stored paths), when a row names it (ASCII letters
    compared caselessly, as SQLite's ``lower`` does), or when it holds an
    indexed picture's bytes: the owner renamed a picture there and no scan has
    followed it, or the scan could not because the picture has a copy or the
    scan never indexes the name. A render or a thumbnail is re-encoded, so it
    never holds a picture's bytes. A file that cannot be read is kept.

    A caller passes a whole batch of old paths: ``lower(file_path)`` has no
    index, so each query reads the whole table, and there is one query per
    few hundred renders (three bound lists each, under SQLite's cap).
    """
    landing_names = {path.casefold() for path in landing}
    pictures: set[str] = set()
    candidates: list[tuple[str, str, int]] = []
    for old_path in old_paths:
        cached = ImageUtils.cached_renders(image_root, old_path)
        if old_path and not os.path.isabs(old_path):
            stem, _ = os.path.splitext(old_path)
            cached += [
                (f"{stem}_thumb{THUMBNAIL_EXTENSION}", path)
                for path in ImageUtils.legacy_thumbnail_paths(image_root, old_path)
                if may_be_file(path)
            ]
        for stored, path in cached:
            if stored.casefold() in landing_names:
                pictures.add(stored.casefold())
                continue
            try:
                key = ImageUtils.calculate_hash_from_file_path(path)
                size = os.path.getsize(path)
            except OSError as exc:
                logger.warning(
                    "Could not read %s to tell a cached render from a picture "
                    "renamed there (%s); the file is kept.",
                    path,
                    exc,
                )
                pictures.add(stored.casefold())
                continue
            candidates.append((stored, key, size))
    names: set[str] = set()
    sized: set[tuple[str, int]] = set()
    unsized: set[str] = set()
    unhashed: set[int] = set()
    for chunk in chunked(candidates, SQLITE_ID_CHUNK // 3):
        rows = session.exec(
            select(Picture.file_path, Picture.pixel_sha, Picture.size_bytes).where(
                or_(
                    func.lower(Picture.file_path).in_(
                        [func.lower(stored) for stored, _, _ in chunk]
                    ),
                    Picture.pixel_sha.in_(sorted({key for _, key, _ in chunk})),
                    # A row not hashed yet could hold any file of its size.
                    and_(
                        Picture.pixel_sha.is_(None),
                        Picture.size_bytes.in_(sorted({size for _, _, size in chunk})),
                    ),
                )
            )
        ).all()
        for file_path, row_key, row_size in rows:
            if file_path:
                names.add(file_path.casefold())
            if row_key is None:
                if row_size is not None:
                    unhashed.add(row_size)
            elif row_size is None:
                unsized.add(row_key)
            else:
                sized.add((row_key, row_size))
    for stored, key, size in candidates:
        if (
            stored.casefold() in names
            or (key, size) in sized
            or key in unsized
            or size in unhashed
        ):
            pictures.add(stored.casefold())
    return pictures


def describe_drift(
    session: Session, picture_ids: Iterable[int], image_root: Optional[str]
) -> dict:
    """Report, per picture, where the layout would put it if it were asked.

    Backs the **Move to match** offer. A picture whose folder has drifted is
    still filed truthfully; nothing here moves anything, and nothing here calls
    it wrong. ``suggested_folder`` is ``None`` for every picture the offer does
    not apply to - no layout, not in a laid-out root, off-layout, or already
    where ``render`` would put it.
    """
    ids = sorted({int(pid) for pid in picture_ids})
    if not ids:
        return {}
    roots = layout_roots(session, image_root)
    if not roots:
        return {pid: None for pid in ids}
    vocabulary = library_vocabulary(session, [root.layout for root in roots.values()])
    facets_by_id = picture_facets(session, ids)

    report: dict = {pid: None for pid in ids}
    for picture in session.exec(select(Picture).where(Picture.id.in_(ids))).all():
        root = roots.get(picture.reference_folder_id)
        if root is None or picture.id is None:
            continue
        source = absolute_path(picture, root)
        if source is None:
            continue
        current = relative_folder(source, root)
        facets = facets_by_id.get(int(picture.id), {})
        report[int(picture.id)] = {
            "current_folder": current,
            "suggested_folder": match_destination(
                current, facets, root.layout, vocabulary
            ),
            "layout": format_layout(root.layout),
        }
    return report


def plan_match_moves(
    session: Session, picture_ids: Iterable[int], image_root: Optional[str]
) -> tuple[list, list]:
    """Plan the **offered** moves for *picture_ids*, one per drifted picture.

    The same planning as :func:`plan_moves`, against
    :func:`~pixlstash.utils.library_layout.match_destination` instead of the
    truth check - because this is the owner asking, not the rule deciding. Every
    refusal the automatic path makes is made here too: a source outside its
    root, a symlink, a name already taken at the destination.
    """
    ids = sorted({int(pid) for pid in picture_ids})
    if not ids:
        return [], []
    roots = layout_roots(session, image_root)
    if not roots:
        return [], []
    vocabulary = library_vocabulary(session, [root.layout for root in roots.values()])
    facets_by_id = picture_facets(session, ids)

    plan: list = []
    skipped: list = []
    claimed: set = set()
    listed: dict = {}
    for picture in session.exec(select(Picture).where(Picture.id.in_(ids))).all():
        if picture.id is None or picture.deleted:
            continue
        root = roots.get(picture.reference_folder_id)
        if root is None:
            skipped.append((picture.id, "no_layout"))
            continue
        source = absolute_path(picture, root)
        if source is None:
            skipped.append((picture.id, "path_outside_root"))
            continue
        destination = match_destination(
            relative_folder(source, root),
            facets_by_id.get(int(picture.id), {}),
            root.layout,
            vocabulary,
        )
        if destination is None:
            skipped.append((picture.id, "already_matches"))
            continue
        move, reason = _prepare_move(
            picture, root, source, destination, claimed, listed
        )
        if move is None:
            skipped.append((picture.id, reason))
            continue
        plan.append(move)
    return plan, skipped


def _free_name(destination_path: str, claimed: set) -> Optional[str]:
    """The first unused spelling of *destination_path*, suffixing ``-2``, ``-3``...

    **The suffix rule, decided once** (v1.11 Phase 4c). Two pictures of the same
    name from two different folders render into one path when a library is
    migrated onto a layout, and the migration is the owner asking for every file
    to move - declining the second one would leave the tree half-arranged for a
    reason nobody can see from looking at it.

    What is suffixed is the file *being moved*, never the file already sitting
    at the destination: renaming somebody else's file to make room is the
    liberty this module does not take, and the automatic path still does not
    take it either (``uniquify=False`` keeps refusing outright).

    Returns ``None`` rather than looping forever if a thousand spellings are all
    taken; the caller declines that picture as ``destination_taken``.
    """
    stem, extension = os.path.splitext(destination_path)
    for suffix in range(2, 1001):
        candidate = f"{stem}-{suffix}{extension}"
        if candidate not in claimed and not os.path.exists(candidate):
            return candidate
    return None


def _prepare_move(
    picture: Picture,
    root: LayoutRoot,
    source: str,
    destination: str,
    claimed: set,
    listed: dict,
    *,
    uniquify: bool = False,
) -> tuple:
    """Turn a decided destination folder into a move, or say why there is none.

    Shared by the rule's own moves and the offered ones so the refusals cannot
    drift apart - the offer must be exactly as careful as the automatic path,
    not less.

    Args:
        listed: What :func:`xmp_sidecars` found in each folder during this pass.
        uniquify: Apply :func:`_free_name` to a taken destination instead of
            declining the picture. Phase 4c's whole-library migration only - see
            that function for why the two callers differ.

    Returns:
        ``(PlannedMove, None)`` or ``(None, reason)``.
    """
    if not os.path.isfile(source):
        return None, "source_file_missing"
    if os.path.islink(source):
        # A symlink standing inside the library is not a file the library owns.
        # Same answer as #1024 gave for the rotate sink: decline the picture and
        # change nothing about it.
        return None, "source_is_symlink"
    destination_path = os.path.join(
        root.path, *destination.split("/"), os.path.basename(source)
    )
    if not _destination_stays_inside(root.path, destination_path):
        return None, "destination_outside_root"
    # Two pictures of the same name from two folders can render into one. The
    # claim set catches the pair inside this batch; ``publish_no_clobber``
    # catches everything else, including a file that appeared while the plan was
    # being made.
    #
    # **The rule's own moves refuse rather than uniquify**, because renaming a
    # file to make room for one the owner did not ask to have moved is a bigger
    # liberty than declining to move it. Phase 4c's migration - which the owner
    # asked for, previewed and consented to - passes ``uniquify`` and gets the
    # suffix instead. Either way the containment check above still holds: the
    # suffix changes the basename and never the folder.
    if destination_path in claimed or os.path.exists(destination_path):
        renamed = _free_name(destination_path, claimed) if uniquify else None
        if renamed is None:
            return None, "destination_taken"
        destination_path = renamed
    claimed.add(destination_path)
    return (
        PlannedMove(
            picture_id=int(picture.id),
            root=root,
            source_path=source,
            destination_path=destination_path,
            stored_path=stored_form(destination_path, root),
            old_stored_path=picture.file_path,
            sidecars=_sidecar_plan(
                picture, source, destination_path, root, xmp_sidecars(source, listed)
            ),
        ),
        None,
    )


# ---------------------------------------------------------------------------
# What the routes call
# ---------------------------------------------------------------------------


def resolve_placement(
    vault_db,
    dest_folder: Optional[str] = None,
    *,
    project_id: Optional[int] = None,
    set_id: Optional[int] = None,
) -> Optional[str]:
    """Where a picture about to be written belongs, or ``None`` to write flat.

    The one call every creation site makes. It answers ``None`` - write where
    you always did - for the two cases placement must not touch:

    * the library root has no layout, which is every library until its owner
      picks one;
    * the file is not going into the library's own root at all. A ComfyUI edit
      written beside its original in a reference folder, or a plugin output in
      one, is where the owner's own tree already put it, and that tree is not
      this root's to arrange.

    A site that knows nothing about the picture's assignments still calls this
    and still gets an answer: the unfiled folder. That is not a fallback, it is
    the drawn behaviour - *"they land here, and leave on their own the moment
    you give them one"* - and the assignment that follows a few milliseconds
    later stamps the picture, so the engine files it inside one debounce.
    """
    image_root = getattr(vault_db, "image_root", None)
    if not image_root:
        return None
    # ``normcase`` as well as ``abspath``, the pair ``path_is_within`` uses:
    # Windows and macOS hand back the same directory spelled differently often
    # enough that a bare string compare would answer "this is not the library
    # root" for the library root, and silently write every picture flat.
    if dest_folder and not _same_path(dest_folder, image_root):
        return None
    subfolder = vault_db.run_immediate_read_task(
        placement_subfolder,
        image_root,
        project_id=project_id,
        set_id=set_id,
    )
    return subfolder or None


def _same_path(left: str, right: str) -> bool:
    """Whether two paths name the same directory, as this platform reads them."""
    return os.path.normcase(os.path.abspath(left)) == os.path.normcase(
        os.path.abspath(right)
    )


def picture_layout(vault, picture_id: int) -> Optional[dict]:
    """Return one picture's current folder and the layout's offer for it.

    ``None`` when the picture is not in a root that has a layout - including
    when it does not exist, which the caller tells apart for itself.
    """
    report = vault.db.run_immediate_read_task(
        describe_drift, [int(picture_id)], vault.image_root
    )
    return report.get(int(picture_id))


def picture_exists(vault, picture_id: int) -> bool:
    """Whether the picture is in this library at all."""
    return bool(
        vault.db.run_immediate_read_task(
            lambda session: session.get(Picture, int(picture_id)) is not None
        )
    )


def filed_folders(session: Session, root_path: str, *, with_deleted: bool = False):
    """Each library picture filed in a folder of *root_path*, as ``(id, parts)``.

    ``parts`` are the folder's names from the root down. Read from the stored
    paths, never the disk. Reference-folder pictures are left out, deleted ones
    too unless *with_deleted*, and so is a picture at the root itself or one
    that reaches the root only through a symlink.
    """
    query = select(Picture.id, Picture.file_path).where(
        Picture.reference_folder_id.is_(None)
    )
    if not with_deleted:
        query = query.where(Picture.deleted.is_(False))
    for picture_id, stored in session.exec(query).all():
        if not stored:
            continue
        absolute = os.path.abspath(
            stored if os.path.isabs(stored) else os.path.join(root_path, stored)
        )
        if not path_is_within(absolute, root_path):
            continue
        relative = os.path.relpath(os.path.dirname(absolute), root_path)
        parts = relative.replace(os.sep, "/").split("/")
        # The root itself, or a path that reached the root only through a
        # symlink and so climbs out of it relatively: neither is a folder.
        if relative in (".", os.curdir) or ".." in parts:
            continue
        yield picture_id, parts


def library_folder_tree(session: Session, image_root: Optional[str]) -> list:
    """The folders of the library root that pictures are filed in (#2458).

    Backs the Media sidebar's Folders tree, which draws where files are rather
    than where assignments say they should be: a set whose pictures were all
    filed under a person is inside that person's folder, and a set with nothing
    filed under its own name is no folder at all. Read from each picture's
    stored path, never by walking the disk, so a folder that holds no picture
    is not drawn and every folder drawn exists (it holds the files counted).

    Each level is read through the library's layout (``DEFAULT_LAYOUT`` when it
    has none), so a level naming a project, person or set carries that entity's
    id and its row keeps the entity's menu. A level the layout cannot read is a
    plain folder, and so is everything below it: the owner's own tree.

    Returns:
        One dict per folder, sorted by path: ``path`` (``/``-joined, relative
        to the library root, as given back to open it), ``name`` (the folder's
        own name on disk), ``kind`` (``project``, ``character``, ``set``,
        ``global``, ``unassigned`` or ``folder``), ``entity_id`` (the project,
        person or set a level names, else None), ``project_id`` (the nearest
        project level at or above it, else None) and ``count`` (the pictures
        filed in it and below it).
    """
    if not image_root:
        return []
    root_path = os.path.abspath(image_root)
    library_root = layout_roots(session, image_root).get(None)
    layout = library_root.layout if library_root is not None else DEFAULT_LAYOUT
    vocabulary = library_vocabulary(session, [layout])

    counts: dict = {}
    for _, parts in filed_folders(session, root_path):
        for depth in range(1, len(parts) + 1):
            path = "/".join(parts[:depth])
            counts[path] = counts.get(path, 0) + 1

    ids: dict = {}
    for facet, model in (
        (Facet.PROJECT, Project),
        (Facet.PERSON, Character),
        (Facet.SET, PictureSet),
    ):
        by_name: dict = {}
        for entity_id, name in session.exec(select(model.id, model.name)).all():
            by_name.setdefault(name, []).append(int(entity_id))
        ids[facet] = by_name
    kinds = {Facet.PROJECT: "project", Facet.PERSON: "character", Facet.SET: "set"}
    unfiled_key = _match_key(layout.unfiled)
    index = name_index(vocabulary)

    folders = []
    for path in sorted(counts):
        parts = path.split("/")
        readings = read_components(parts, layout, vocabulary, index)
        kind, entity_id, project_id = "folder", None, None
        for depth, reading in enumerate(readings[: len(parts)], start=1):
            if reading is None:
                # Only a top-level Global is "in no project"; one below a
                # project (``Nordvik/Global/Beach``) is that project's.
                kind, entity_id = ("global" if depth == 1 else "folder"), None
                continue
            facet, name = reading
            matches = ids.get(facet, {}).get(name, [])
            # Two people (or sets) of one name share a folder; the row cannot
            # say which it is, so it is a plain folder rather than a guess.
            entity_id = matches[0] if len(matches) == 1 else None
            kind = kinds.get(facet, "folder") if entity_id is not None else "folder"
            if kind == "project":
                project_id = entity_id
        if len(readings) < len(parts):
            # Below the layout's reach: the owner's own folder.
            kind, entity_id = "folder", None
            if len(parts) == 1 and _match_key(parts[0]) == unfiled_key:
                kind = "unassigned"
        folders.append(
            {
                "path": path,
                "name": parts[-1],
                "kind": kind,
                "entity_id": entity_id,
                "project_id": project_id,
                "count": counts[path],
            }
        )
    return folders


def library_folders(vault) -> list:
    """:func:`library_folder_tree` for the open library."""
    return vault.db.run_immediate_read_task(library_folder_tree, vault.image_root)


def library_folder_picture_ids(
    session: Session, image_root: Optional[str], path: str
) -> list:
    """The pictures filed in the Folders-tree folder *path* and below it (#3831).

    The same pictures the folder's count in :func:`library_folder_tree` counts.
    *path* is a ``path`` from that tree, ``/``-joined and relative to the
    library root.

    Returns:
        The picture ids, sorted. Empty when nothing is filed there.
    """
    if not image_root or not path:
        return []
    wanted = path.split("/")
    return sorted(
        picture_id
        for picture_id, parts in filed_folders(session, os.path.abspath(image_root))
        if parts[: len(wanted)] == wanted
    )


def library_folder_pictures(vault, path: str) -> list:
    """:func:`library_folder_picture_ids` for the open library."""
    return vault.db.run_immediate_read_task(
        library_folder_picture_ids, vault.image_root, path
    )


def move_to_match(vault, picture_ids: Iterable[int], **operation_context) -> tuple:
    """Take the **Move to match** offer for *picture_ids*.

    The owner asking, not the rule deciding, so it moves pictures whose folder
    is still perfectly true. Everything else is the automatic path's: the same
    planner, the same refusals, one operation-log row for the whole request so
    one undo puts every file back, and no folder is ever deleted for being left
    empty.

    Returns:
        ``(moved_ids, skipped, operation_id)``.
    """
    # Local import: ``operation_log_service`` imports ``restore_location`` from
    # this module for its location applier, so the two cannot see each other at
    # module load. Nothing else in here needs the log.
    from pixlstash.services.operation_log_service import (
        add_xmp_files,
        capture_state_in_session,
        enforce_batch_is_latest,
        record_operation_in_session,
    )

    image_root = vault.image_root
    ids = list(picture_ids)

    def _move(session: Session):
        plan, skipped = plan_match_moves(session, ids, image_root)
        if not plan:
            return [], skipped, None
        enforce_batch_is_latest(session, operation_context.get("batch_id"))
        # Counted before it happens, in the log as well as in the response.
        logger.info(
            "Move to match: moving %d file(s) at the owner's request.", len(plan)
        )
        applied: list = []
        targets = [move.picture_id for move in plan]
        try:
            before = capture_state_in_session(session, targets)
            moved = apply_moves(session, plan, image_root=image_root, applied=applied)
            after = capture_state_in_session(session, targets)
            add_xmp_files(before, after, applied)
            operation = record_operation_in_session(
                session,
                op_type=OP_LAYOUT_MOVE,
                before=before,
                after=after,
                summary=_match_summary,
                undoable=True,
                commit=False,
                **operation_context,
            )
            session.commit()
        except BaseException:
            # Covers the whole transaction, not just the move loop - see
            # :func:`apply_moves`. A row naming a path with no file at it is
            # purged within the hour, and the picture's metadata with it.
            rollback_applied_moves(applied, image_root)
            raise
        return moved, skipped, (operation.id if operation is not None else None)

    return vault.db.run_task(_move, priority=DBPriority.IMMEDIATE)


def _match_summary(before_delta: dict, after_delta: dict) -> str:
    """The sentence the undo toast shows for an offered move."""
    count = len(after_delta)
    return (
        "Moved 1 picture to match the layout"
        if count == 1
        else f"Moved {count} pictures to match the layout"
    )


# ---------------------------------------------------------------------------
# Renaming an entity renames its folder
# ---------------------------------------------------------------------------


def rename_entity_folders(
    session: Session,
    facet: Facet,
    old_name: str,
    new_name: str,
    *,
    entity_id: int,
    image_root: Optional[str],
) -> int:
    """Rename the folders named after an entity. **Moves no files.**

    Renaming a project renames one directory and repoints the rows under it. It
    must not move anything, and it is not a nicety that it does not: a project
    with three thousand pictures would otherwise rewrite three thousand paths
    on disk to say the same thing in different words.

    It is also not optional. The layout reads a folder against the library's
    *current* vocabulary, so a folder still carrying the old name names nothing
    PixlStash knows about - unreadable, permanently frozen, and quietly outside
    the layout from then on. The rename is what keeps those pictures inside the
    language.

    Only directories at a depth some segment of the root's layout could put this
    facet at are considered, so a folder of the owner's own that happens to
    share the name is left alone.

    **A folder name the library cannot attribute is left alone.** A folder is
    only a name, and the name says nothing about which facet wrote it: under the
    default ``Project / Person or Set`` a person and a set both live one level
    down, so renaming a person called *Summer* would otherwise rename the *set*
    Summer's folder, drag its pictures' rows with it, and leave the engine
    planning a second move to put them back - two file operations on the owner's
    disk for a change to an entity that was not touched. Character names are
    only unique *within a project*, so the same collision arises between two
    people of the same name in different projects. :func:`_name_is_ambiguous`
    refuses those, which costs those folders their place in the layout's
    language and costs nobody a moved file - the direction this whole design
    errs in.

    Args:
        entity_id: The primary key of the entity being renamed, so its own row
            can be told apart from a genuine second entity of the same name.
            Two people really can be called Mira.

    Raises:
        ValueError: If ``entity_id`` is ``None``. Without it there is no way to
            tell this entity's own row from a second entity of the same name,
            and the function would silently fall back to the name comparison
            this replaced - which either renames the other entity's folder or
            refuses a rename that was fine, depending on flush state. A caller
            that cannot name the row it is renaming has a bug, and a loud one is
            worth more than a rename that quietly goes to the wrong folder.

    **The caller must not commit before this returns**, and this commits for
    them: the directory renames and the ``file_path`` rewrites that describe
    them have to land together, or a failed commit leaves every picture under a
    renamed folder naming a path that no longer exists - which
    ``MissingFilePurgeFinder`` purges within the hour, taking their metadata.
    On any failure the directories are renamed back.

    Returns:
        How many directories were renamed.
    """
    if entity_id is None:
        raise ValueError(
            "rename_entity_folders needs the entity_id of the entity being "
            f"renamed ({facet}, {old_name!r} -> {new_name!r}); without it its "
            "own row cannot be told apart from a second entity of the same name"
        )

    old_folder = folder_name(old_name)
    new_folder = folder_name(new_name)
    if old_folder == new_folder:
        return 0

    roots = layout_roots(session, image_root)
    renamed: list = []
    try:
        for root in roots.values():
            if _name_is_ambiguous(
                session, facet, old_name, root.layout, entity_id=entity_id
            ):
                logger.warning(
                    "Layout rename: %r names more than one thing this layout "
                    "could put at the same depth, so its folders under %s are "
                    "left under the old name. Their pictures read as off-layout "
                    "until the folder is renamed by hand, and no file is moved.",
                    old_name,
                    root.path,
                )
                continue
            for depth, segment in enumerate(root.layout.segments):
                if facet not in segment:
                    continue
                for parent in _directories_at_depth(root.path, depth):
                    # The directory as it is REALLY spelled, not as the layout
                    # spells it - see :func:`_entry_matching`.
                    source = _entry_matching(parent, old_folder)
                    if source is None or not os.path.isdir(source):
                        continue
                    destination = os.path.join(parent, new_folder)
                    # "Is the destination taken" is the same match question, not
                    # ``os.path.exists``: an entry that IS the source (a rename
                    # that only changes case) is not a collision, and a sibling
                    # spelled differently is one even where ``exists`` says no.
                    # Asked exact-first, because here the exactly-spelled entry
                    # is the collision even when the source also matches the key
                    # - see :func:`_entry_matching`.
                    taken = _entry_matching(parent, new_folder, prefer_exact=True)
                    if taken is not None and taken != source:
                        logger.warning(
                            "Layout rename: %s already exists, so %s keeps its "
                            "old name. Its pictures read as off-layout until "
                            "one of the two folders is renamed by hand.",
                            taken,
                            source,
                        )
                        continue
                    # Read before the rename: afterwards the disk can no longer
                    # say which spellings were this folder.
                    under = _pictures_under(session, root, source)
                    try:
                        os.rename(source, destination)
                    except OSError as exc:
                        logger.error(
                            "Layout rename: could not rename %s to %s (%s); the "
                            "folder keeps its old name.",
                            source,
                            destination,
                            exc,
                        )
                        continue
                    renamed.append((source, destination))
                    _repoint_under(session, root, under, destination, image_root)
        if renamed:
            session.commit()
    except BaseException:
        for source, destination in reversed(renamed):
            try:
                if os.path.isdir(destination) and not os.path.exists(source):
                    os.rename(destination, source)
            except OSError as exc:
                logger.error(
                    "Layout rename: could not put %s back at %s (%s). Its "
                    "pictures now name a path that does not exist.",
                    destination,
                    source,
                    exc,
                )
        raise
    return len(renamed)


def _name_is_ambiguous(
    session: Session,
    facet: Facet,
    name: str,
    layout: Layout,
    *,
    entity_id: Optional[int],
) -> bool:
    """Whether another entity would write the same folder name at the same depth.

    Compared as folder names rather than as entity names, because that is what
    is on disk: ``A/B`` and ``A:B`` both become ``A_B``, and both would claim
    the same directory. Only the facets sharing a *segment* with this one are
    considered - a project and a person of the same name sit at different
    depths and never collide.
    """
    wanted = {
        other for segment in layout.segments if facet in segment for other in segment
    }
    key = folder_match_key(name)
    for other in wanted:
        for candidate_id, candidate in _entity_names(session, other):
            if folder_match_key(candidate) != key:
                continue
            if other is facet and candidate_id == entity_id:
                # The row that IS the entity being renamed, told apart by
                # primary key rather than by name. By name it could not be:
                # two people really can be called Mira, and skipping every row
                # holding the name would skip the second one too - so renaming
                # one Mira would rename the other Mira's folder.
                continue
            return True
    return False


def _entity_names(session: Session, facet: Facet) -> list:
    """Every ``(id, name)`` in the library for one facet."""
    model = {
        Facet.PROJECT: Project,
        Facet.SET: PictureSet,
        Facet.PERSON: Character,
    }.get(facet)
    if model is None:
        return []
    return [
        (entity_id, name)
        for entity_id, name in session.exec(select(model.id, model.name)).all()
        if name
    ]


def _entry_matching(
    parent: str, folder: str, *, prefer_exact: bool = False
) -> Optional[str]:
    """The real on-disk path in *parent* that the layout reads as *folder*.

    ``os.path.isdir(os.path.join(parent, folder))`` is not enough, and the
    difference destroys pictures. On a case-insensitive filesystem it answers
    yes for a directory really spelled ``summer`` when the layout spells it
    ``Summer`` - ``is_true`` attributes it, so the rename is right to claim it -
    and ``os.rename`` then renames that real directory. A rename that went on
    under the layout's spelling would match none of the rows that carry the real
    one, and leave those pictures naming a path with no file at it, which
    ``MissingFilePurgeFinder`` purges within the hour along with their metadata.

    So resolve the entry the way the truth check compares, and hand back the
    name as it is actually written.

    **The two questions this answers rank the candidates the opposite way, and
    that is the whole reason for the flag.** Looking for the entity's own folder
    (``prefer_exact=False``) a *directory* wins, because a stray file sharing an
    entity's match key must not stand in for the folder and make the rename
    silently not happen. Asking whether the destination is taken
    (``prefer_exact=True``) the *exact spelling* wins, because the question is
    "is something already sitting where I am about to write" - and a file named
    exactly like the destination is a collision even when the source directory
    also matches the key. Ranking that one directory-first hands back the source
    itself, which reads as "not taken" and sends a case-only rename into an
    ``os.rename`` that cannot succeed. Within each question the other property
    breaks the tie, so a case-sensitive filesystem holding both ``Summer`` and
    ``summer`` still renames the one that was asked for.

    Args:
        parent: The directory to look in.
        folder: The folder name as the layout writes it.
        prefer_exact: Rank an exactly-spelled entry above a directory. Use it
            for the destination, not for the source.

    Returns:
        The path of the best-matching entry, or ``None`` if nothing matches.
    """
    key = _match_key(folder)
    best = None
    best_rank = None
    try:
        with os.scandir(parent) as entries:
            for entry in entries:
                if _match_key(entry.name) != key:
                    continue
                exact, is_dir = entry.name == folder, entry.is_dir()
                rank = (exact, is_dir) if prefer_exact else (is_dir, exact)
                if best_rank is None or rank > best_rank:
                    best, best_rank = entry.path, rank
                if best_rank == (True, True):
                    break
    except OSError as exc:
        logger.warning("Layout rename: cannot list %s (%s)", parent, exc)
    return best


def _directories_at_depth(root: str, depth: int) -> list:
    """Return the directories that are *depth* levels below *root*.

    ``depth`` 0 is the root itself. Walked level by level rather than with
    ``os.walk`` so a deep library costs the levels the layout actually has,
    which is two.
    """
    level = [root]
    for _ in range(depth):
        children = []
        for parent in level:
            try:
                with os.scandir(parent) as entries:
                    children.extend(
                        entry.path
                        for entry in entries
                        if entry.is_dir(follow_symlinks=False)
                    )
            except OSError as exc:
                logger.warning("Layout rename: cannot list %s (%s)", parent, exc)
        level = children
    return level


def _tail_under(path: str, directory: str, same: dict) -> Optional[str]:
    """Return *path* relative to *directory*, or ``None`` if it is not inside.

    Compared the way the disk compares. A row written by a move carries the
    entity's spelling, and on a case-insensitive filesystem that move may have
    landed in a folder already there under another one: the row says ``Summer``
    and the folder is ``summer``. Both paths must be absolute and normalised.

    Args:
        same: Cache of the spellings already looked up on disk.
    """
    if path.startswith(directory + os.sep):
        return path[len(directory) + 1 :]
    parts = path.split(os.sep)
    depth = len(directory.split(os.sep))
    if len(parts) <= depth:
        return None
    spelled = os.sep.join(parts[:depth])
    if spelled not in same:
        same[spelled] = _match_key(spelled) == _match_key(
            directory
        ) and _is_same_directory(spelled, directory)
    return os.sep.join(parts[depth:]) if same[spelled] else None


def _is_same_directory(left: str, right: str) -> bool:
    """Whether two spellings reach one directory on this filesystem."""
    try:
        return os.path.samefile(left, right)
    except FileNotFoundError:
        # The ordinary answer on a case-sensitive filesystem.
        return False
    except OSError as exc:
        logger.warning(
            "Layout rename: cannot tell whether %s and %s are one folder (%s); "
            "pictures stored under the first are not repointed.",
            left,
            right,
            exc,
        )
        return False


def _pictures_under(session: Session, root: LayoutRoot, directory: str) -> list:
    """Return ``(picture, tail, sidecar_tails)`` for every picture in *directory*.

    Each tail is relative to *directory*. Asked before the directory is
    renamed, because :func:`_tail_under` needs it on disk under its old name.
    """
    # Narrowed on the paths alone: for the library's own root "every picture in
    # this root" is the whole table, and loading all of it would touch 28,000
    # rows for the handful under one folder. Compared here and not with LIKE,
    # because SQLite folds case for ASCII only and knows nothing of composed
    # accents, so a pattern leaves out rows the disk would find. Both
    # separators count as one, since an older row may carry the other.
    # ``_tail_under`` decides.
    key = _match_key(stored_form(directory, root).replace("\\", "/")) + "/"
    picture_ids = [
        picture_id
        for picture_id, stored in session.exec(
            select(Picture.id, Picture.file_path).where(
                Picture.reference_folder_id == root.reference_folder_id
            )
        )
        if stored and _match_key(stored.replace("\\", "/")).startswith(key)
    ]
    pictures = [
        picture
        for chunk in chunked(picture_ids)
        for picture in session.exec(
            select(Picture).where(Picture.id.in_(list(chunk)))
        ).all()
    ]
    same: dict = {}
    under = []
    for picture in pictures:
        source = absolute_path(picture, root)
        tail = _tail_under(source, directory, same) if source else None
        if tail is None:
            continue
        sidecars = {}
        for attribute in ("tags_file", "description_file"):
            sidecar = getattr(picture, attribute, None)
            if not sidecar:
                continue
            sidecar_tail = _tail_under(os.path.abspath(sidecar), directory, same)
            if sidecar_tail is not None:
                sidecars[attribute] = sidecar_tail
        under.append((picture, tail, sidecars))
    return under


def _repoint_under(
    session: Session,
    root: LayoutRoot,
    under: list,
    new_dir: str,
    image_root: Optional[str],
) -> None:
    """Rewrite the ``file_path`` of every picture in a renamed directory.

    The rows are journalled for the same reason a move is: the scan sees every
    one of these files at a new path and would otherwise read a rename as the
    owner reorganising their library by hand.

    Args:
        under: What :func:`_pictures_under` returned before the rename.
        new_dir: Where the directory is now.
    """
    for picture, tail, sidecars in under:
        old_stored = picture.file_path
        picture.file_path = stored_form(os.path.join(new_dir, tail), root)
        if not _carry_thumbnail(image_root, old_stored, picture.file_path):
            picture.thumbnail_width = None
            picture.thumbnail_height = None
        for attribute, sidecar_tail in sidecars.items():
            setattr(picture, attribute, os.path.join(new_dir, sidecar_tail))
        session.add(picture)
        session.add(
            PictureMove(
                picture_id=picture.id,
                old_path=old_stored,
                new_path=picture.file_path,
                reason=REASON_RENAME,
            )
        )


def restore_location(
    session: Session,
    picture_id: int,
    stored_path: Optional[str],
    *,
    image_root: Optional[str],
    applied: Optional[list] = None,
    xmp_files: Collection[str] = (),
) -> bool:
    """Put a picture's file back at *stored_path*. The undo half of a move.

    **Absolute, not a delta**, for the reason ``apply_orientation`` is: applying
    the same recorded path twice is a no-op, so an undo is idempotent and a file
    something else has since moved converges instead of drifting.

    It refuses anything it cannot prove is a move *within one root*: no root, a
    path that resolves outside it, a symlink, a destination that is already
    taken. Every refusal leaves the file exactly where it is and says so - this
    walks the owner's own library and there is no file in it that an undo is
    entitled to destroy.

    The move is journalled like any other, because it is one: without the row
    the reference-folder scan reads the undo as the owner moving the file back
    by hand.

    Args:
        applied: Appended to with the move if it reaches the disk, so the caller
            can put it back with :func:`rollback_applied_moves` when anything
            later in its transaction raises. An undo renames the file before the
            transaction commits, and a row left naming a path with no file at it
            is what ``MissingFilePurgeTask`` deletes a picture over.
        xmp_files: The stored paths of the XMP and caption files no row names
            that go back with the picture: those the recorded move carried. Any
            other stays.

    Returns:
        Whether the file was actually moved.
    """
    if not stored_path:
        logger.warning(
            "Layout undo: picture %s has no recorded location, so this restore "
            "cannot move its file.",
            picture_id,
        )
        return False
    picture = session.get(Picture, picture_id)
    if picture is None:
        return False

    root_path = _root_path_for(session, picture, image_root)
    if not root_path:
        logger.error(
            "Layout undo: picture %s has no library root to resolve %r against; "
            "the file is not touched.",
            picture_id,
            stored_path,
        )
        return False
    # The layout is a placeholder and is never consulted: an undo goes to the
    # path that was recorded, not to one this function renders. What the root is
    # actually for here is the pair of path conventions it carries -
    # ``absolute_path`` and ``stored_form`` - and the containment they give.
    root = LayoutRoot(
        path=root_path,
        layout=DEFAULT_LAYOUT,
        reference_folder_id=picture.reference_folder_id,
    )

    source = absolute_path(picture, root)
    destination = os.path.abspath(
        stored_path
        if os.path.isabs(stored_path)
        else os.path.join(root_path, stored_path)
    )
    if source is None or not path_is_within(destination, root_path):
        logger.error(
            "Layout undo: picture %s would move between %r and %r, at least one "
            "of which is outside its root %r; the file is not touched.",
            picture_id,
            picture.file_path,
            stored_path,
            root_path,
        )
        return False
    if not _destination_stays_inside(root_path, destination):
        # The lexical check above cannot see a symlinked directory already
        # sitting inside the root, and ``os.makedirs(exist_ok=True)`` traverses
        # one happily. The forward path has always refused those; an undo that
        # did not would be a write the move engine itself declines to make.
        logger.error(
            "Layout undo: picture %s would be written through a link out of its "
            "root %r to reach %r; the file is not touched.",
            picture_id,
            root_path,
            destination,
        )
        return False
    if source == destination:
        return False
    if not os.path.isfile(source) or os.path.islink(source):
        logger.error(
            "Layout undo: picture %s does not have a plain file at %r, so it "
            "cannot be moved back to %r.",
            picture_id,
            source,
            destination,
        )
        return False

    sidecars = _sidecar_plan(
        picture, source, destination, root, xmp_files_beside(source)
    )
    move = PlannedMove(
        picture_id=picture_id,
        root=root,
        source_path=source,
        destination_path=destination,
        stored_path=stored_form(destination, root),
        old_stored_path=picture.file_path,
        sidecars=[
            sidecar
            for sidecar in sidecars
            if sidecar[0] or stored_form(sidecar[2], root) in xmp_files
        ],
    )
    carried = _move_one_file(move)
    if carried is None:
        return False
    if applied is not None:
        applied.append(move)
    picture.file_path = move.stored_path
    pictures = pictures_at_renders(
        session, image_root, [move.old_stored_path or source], [move.stored_path]
    )
    if not _carry_thumbnail(
        image_root,
        move.old_stored_path or source,
        move.stored_path,
        lambda stored: stored.casefold() in pictures,
    ):
        picture.thumbnail_width = None
        picture.thumbnail_height = None
    for attribute, _, sidecar_destination in move.sidecars:
        if attribute and attribute in carried:
            setattr(picture, attribute, sidecar_destination)
    picture.layout_check_due_at = None
    session.add(picture)
    session.add(
        PictureMove(
            picture_id=picture_id,
            old_path=move.old_stored_path or source,
            new_path=move.stored_path,
            reason=REASON_LAYOUT,
        )
    )
    return True


def _root_path_for(
    session: Session, picture: Picture, image_root: Optional[str]
) -> Optional[str]:
    """Return the root a picture's paths are resolved against."""
    if picture.reference_folder_id is None:
        return os.path.abspath(image_root) if image_root else None
    folder = session.get(ReferenceFolder, picture.reference_folder_id)
    if folder is None or not folder.folder:
        return None
    return os.path.abspath(folder.folder)


# ---------------------------------------------------------------------------
# The journal
# ---------------------------------------------------------------------------


def claim_own_moves(session: Session, pairs: Iterable[tuple]) -> set:
    """Return the ``(old_path, new_path)`` pairs PixlStash made itself.

    Called by the reference-folder scan once it has paired a vanished path with
    an arrived one. A claimed pair is marked consumed so a *second*, genuine
    move of the same file between the same two folders is not waved through as
    ours as well.
    """
    wanted = [(str(old), str(new)) for old, new in pairs]
    if not wanted:
        return set()
    olds = {old for old, _ in wanted}
    rows = session.exec(
        select(PictureMove)
        .where(PictureMove.old_path.in_(olds))
        .where(PictureMove.consumed.is_(False))
        .order_by(PictureMove.id)
    ).all()
    by_pair: dict = {}
    for row in rows:
        by_pair.setdefault((row.old_path, row.new_path), []).append(row)

    claimed = set()
    for pair in wanted:
        candidates = by_pair.get(pair)
        if not candidates:
            continue
        row = candidates.pop(0)
        row.consumed = True
        session.add(row)
        claimed.add(pair)
    return claimed


def prune_move_journal(session: Session, older_than: Optional[datetime] = None) -> int:
    """Drop journal rows past the retention window. Returns how many went.

    Retention is what stops an old row excusing a new move: the pair
    ``(old_path, new_path)`` is not unique over time, and a row kept forever
    would let a genuine owner move between the same two folders next month be
    read as PixlStash's own.
    """
    cutoff = older_than or (datetime.now(timezone.utc) - timedelta(seconds=RETENTION_S))
    stale = session.exec(select(PictureMove).where(PictureMove.moved_at < cutoff)).all()
    for row in stale:
        session.delete(row)
    return len(stale)
