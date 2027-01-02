import concurrent.futures
import os
import re
import uuid
from collections import defaultdict
from collections.abc import Callable, Iterable
from typing import Optional

from fastapi import (
    HTTPException,
    Request,
)
from sqlalchemy import (
    exists,
    false,
    func,
)
from sqlmodel import Session, select

from pixlstash.db_models import (
    Face,
    Picture,
    PictureSetMember,
    Tag,
)
from pixlstash.pixl_logging import get_logger
from pixlstash.services import face_clusters, import_dedup_service, scrapheap_service
from pixlstash.services.layout_move_service import resolve_placement
from pixlstash.services.library_settings_service import CaptionReadPlan
from pixlstash.services.tag_group_defaults import normalise_tag
from pixlstash.utils.caption_file_utils import (
    SIDECAR_TYPE_DESCRIPTION,
    SIDECAR_TYPE_TAGS,
    _looks_like_tags,
    known_sidecar_suffixes,
    parse_caption_tags,
)
from pixlstash.utils.image_processing.image_utils import ImageUtils
from pixlstash.utils.query.predicate_filter import (
    is_truthy_flag,
    parse_face_cluster,
)
from pixlstash.utils.service.caption_utils import (
    normalize_hidden_tags,
)
from pixlstash.utils.service.filter_helpers import project_membership_exists_clause
from pixlstash.utils.service.scope_table import scope_id_subquery


logger = get_logger(__name__)


# The largest `offset`/`limit` a picture listing accepts: SQLite binds LIMIT and
# OFFSET as signed 64-bit integers, so anything larger overflows the bind. Not a
# page-size cap: `/pictures` defaults to no limit, and callers (the smart-score
# plotting script among them) ask for tens of thousands of rows at once.
MAX_LISTING_PAGINATION = 2**63 - 1

_SIDECAR_TAG_PATTERN = re.compile(
    r"^[a-z0-9]+(?:[ _-][a-z0-9]+){0,2}$",
    re.IGNORECASE,
)

MEDIA_TYPE_BY_FORMAT = {
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "png": "image/png",
    "webp": "image/webp",
    "gif": "image/gif",
    "bmp": "image/bmp",
    "tiff": "image/tiff",
    "tif": "image/tiff",
    "avif": "image/avif",
    "mp4": "video/mp4",
    "webm": "video/webm",
    "mov": "video/quicktime",
    "avi": "video/x-msvideo",
    "mkv": "video/x-matroska",
    "m4v": "video/mp4",
}


def _face_cluster_ids(
    server, request: Request, character_id, cluster_raw, threshold_raw
):
    """The picture ids of the person's "Cluster N" (``face_cluster``), or
    ``None`` without one. A cluster past the last is an empty set.

    Owner only, as ``GET /face-clusters`` is: the grouping spans the person's
    whole library, so a scoped token could read it through the pictures it
    can see. *character_id* is an int for one person; anything else is a 422.
    """
    if cluster_raw is None:
        return None
    server.auth.require_unscoped_owner(request)
    character_id, number, threshold = parse_face_cluster(
        character_id, cluster_raw, threshold_raw
    )
    if threshold is None:
        threshold = face_clusters.SAME_PERSON
    clusters = face_clusters.person_cluster_ids(server.vault, character_id, threshold)
    if clusters is None or number > len(clusters):
        return set()
    return set(clusters[number - 1])


def _get_hidden_tags_from_request(server, request: Request) -> list[str]:
    # Only the owner may read the hidden tags (GET /users/me/config), so a
    # scoped token, a share link included, must not learn them by filtering.
    if not (
        is_truthy_flag(request.query_params.get("apply_tag_filter"))
        and server.auth.is_unscoped_owner_request(request)
    ):
        return []
    try:
        user = server.auth.get_user_for_request(request)
    except HTTPException:
        user = server.auth.get_user()
    if not user:
        return []
    normalized = normalize_hidden_tags(getattr(user, "hidden_tags", None))
    return normalized or []


def _fetch_hidden_picture_ids(server, request: Request, picture_ids: list[int]):
    hidden_tags = _get_hidden_tags_from_request(server, request)
    if not hidden_tags or not picture_ids:
        return set()
    hidden_tag_set = {str(tag).strip().lower() for tag in hidden_tags if tag}

    def fetch_hidden(session: Session, ids: list[int], tags: set[str]):
        id_scope = scope_id_subquery(session, ids, name="_pixlstash_hidden_check_ids")
        rows = session.exec(
            select(Tag.picture_id).where(
                Tag.picture_id.in_(id_scope),
                Tag.tag.is_not(None),
                func.lower(Tag.tag).in_(tags),
            )
        ).all()
        return {row for row in rows if row is not None}

    return server.vault.db.run_immediate_read_task(
        fetch_hidden, list(picture_ids), hidden_tag_set
    )


def _create_picture_imports(
    server, uploaded_files, dest_folder, progress_callback=None, on_file_failed=None
):
    """
    Given a list of (img_bytes, ext), create Picture objects for new images,
    skipping content already in the vault (live OR scrapheaped) by pixel_sha.
    Returns (fingerprints, existing_map, scrapheaped_map, new_picture_map)

    **A scrapheaped match is skipped too, and returned separately** for the
    caller to restore or report. This call
    site used to ask ``Picture.find(..., pixel_shas=shas)``, whose
    ``include_deleted`` defaults to False, so a soft-deleted picture was
    invisible here and its file imported again as a brand-new second row. The
    lookup now goes through :mod:`pixlstash.services.import_dedup_service`,
    which sees soft-deleted rows *for this query only*, ``Picture.find``'s
    default is unchanged, so no listing, search, count or dedup query gains
    deleted rows. See that module for the full rationale and for why a
    permanently purged file is correctly NOT a match.

    Args:
        server: The server instance.
        uploaded_files: List of (img_bytes, ext) tuples.
        dest_folder: Destination folder for images.
        progress_callback: Optional callable invoked after each image is written
            to disk. Receives no arguments. Used for incremental progress tracking.
        on_file_failed: Optional callable ``(index, exc)`` for a file that could
            not be written or read as a picture or a video. With it, the file is
            left out of ``new_picture_map`` and the batch goes on; without it,
            the error is raised.

    Returns:
        ``(fingerprints, existing_map, scrapheaped_map, new_picture_map)``.
        Maps use ``(sampled_sha, size_bytes, full_sha)`` keys, so sampled-hash
        collisions remain distinct throughout a batch. ``new_picture_map`` has
        one Picture per unique new file; repeated identical uploads share it.
    """

    def create_fingerprint(img_bytes):
        return (
            ImageUtils.calculate_hash_from_bytes(img_bytes),
            len(img_bytes),
            ImageUtils.calculate_full_hash_from_bytes(img_bytes),
        )

    with concurrent.futures.ThreadPoolExecutor() as executor:
        fingerprints = list(
            executor.map(
                create_fingerprint,
                (img_bytes for img_bytes, *_ in uploaded_files),
            )
        )

    candidates = server.vault.db.run_immediate_read_task(
        import_dedup_service.load_match_candidates_in_session,
        [(sampled, size) for sampled, size, _full in fingerprints],
    )
    learned: import_dedup_service.LearnedShas = {}
    existing_map, scrapheaped_map = import_dedup_service.partition_confirmed_matches(
        candidates, fingerprints, server.vault.image_root, learned
    )
    import_dedup_service.save_full_shas(server.vault.db, learned)

    # Placement on write (v1.11 Phase 4b). Resolved once for the batch: every
    # file in it goes to the same folder, and `None` means this library has no
    # layout - or the caller is writing somewhere that is not its root.
    subfolder = resolve_placement(server.vault.db, dest_folder)

    new_picture_map = {}
    for index, (file_entry, fingerprint) in enumerate(
        zip(uploaded_files, fingerprints)
    ):
        if (
            fingerprint in existing_map
            or fingerprint in scrapheaped_map
            or fingerprint in new_picture_map
        ):
            continue
        sampled_sha, _size_bytes, _full_sha = fingerprint
        img_bytes, ext, original_name = file_entry
        try:
            pic_uuid = str(uuid.uuid4()) + ext
            logger.debug(f"Importing picture from uploaded bytes as id={pic_uuid}")
            new_picture_map[fingerprint] = ImageUtils.create_picture_from_bytes(
                image_root_path=dest_folder,
                image_bytes=img_bytes,
                picture_uuid=pic_uuid,
                pixel_sha=sampled_sha,
                original_file_name=original_name,
                subfolder=subfolder,
            )
            import_dedup_service.stamp_full_sha(
                new_picture_map[fingerprint], fingerprint, dest_folder
            )
        except (OSError, ValueError) as exc:
            if on_file_failed is None:
                raise
            logger.warning(
                "Import of file %d of %d (%s) failed; importing the rest: %s",
                index + 1,
                len(uploaded_files),
                original_name,
                exc,
                exc_info=True,
            )
            on_file_failed(index, exc)
        else:
            if progress_callback is not None:
                progress_callback()

    return fingerprints, existing_map, scrapheaped_map, new_picture_map


def _normalise_sidecar_stem(filename: str) -> str:
    return os.path.splitext(os.path.basename(filename or ""))[0].strip().lower()


def _match_captions(
    media_keys: Iterable[tuple[str, str]],
    sidecar_text_by_key: dict[tuple[str, str], str],
    plan: CaptionReadPlan,
) -> tuple[
    dict[tuple[str, str], list[str]],
    dict[tuple[str, str], str],
    set[tuple[str, str]],
]:
    """The tags and the description each uploaded picture takes from the
    ``.txt`` files uploaded beside it.

    Keys are ``(folder, stem)``; a ``.txt`` is keyed by its own stem, so
    ``img_tags.txt`` is ``(folder, "img_tags")``. *plan* is the library's
    answer: for each kind a list names the files read, as on every other path,
    so with ``_tags.txt`` stored a ComfyUI prompt ``img.txt`` is not read as
    tags. ``None`` probes the known conventions in order, and ``[]``, a kind
    that is off, reads nothing. A file that gives nothing of the kind is
    passed over, and the next suffix is tried.

    Returns:
        The tags per picture key, the description per picture key, and the
        sidecar keys that were read.
    """
    media_keys = list(media_keys)
    read: set[tuple[str, str]] = set()

    def match(kind: str, suffixes: Optional[list[str]], parse: Callable) -> dict:
        if suffixes is None:
            suffixes = known_sidecar_suffixes(kind)
        # Only .txt files are uploaded as sidecars, so only a .txt suffix names
        # one.
        stem_tails = [
            suffix[: -len(".txt")].lower()
            for suffix in suffixes
            if suffix.lower().endswith(".txt")
        ]
        found = {}
        for folder, stem in media_keys:
            for tail in stem_tails:
                sidecar_key = (folder, stem + tail)
                raw_text = sidecar_text_by_key.get(sidecar_key)
                if raw_text is None:
                    continue
                read.add(sidecar_key)
                parsed = parse(raw_text, tail)
                if parsed:
                    found[(folder, stem)] = parsed
                    break
        return found

    def description(raw_text: str, tail: str) -> str:
        text = raw_text.strip()
        if plan.description_suffixes is None and (
            # The rule of `sniff_caption`: a generator's metadata, markup or a
            # binary file is not a caption, and a bare .txt is a description
            # only when it reads as prose.
            text[:1] in ("{", "[", "<")
            or "\x00" in text
            or (not tail and _looks_like_tags(text))
        ):
            return ""
        return text

    tags_by_key = match(
        SIDECAR_TYPE_TAGS,
        plan.tags_suffixes,
        lambda raw_text, _tail: _parse_sidecar_tags(raw_text),
    )
    descriptions_by_key = match(
        SIDECAR_TYPE_DESCRIPTION, plan.description_suffixes, description
    )
    return tags_by_key, descriptions_by_key, read


def _parse_sidecar_tags(raw_text: str) -> list[str]:
    text = (raw_text or "").strip()
    # A generator's metadata, markup or a binary file is not a caption; the same
    # rule as `sniff_caption`.
    if not text or text[0] in "{[<" or "\x00" in text:
        return []
    if _looks_like_tags(text):
        # The same file in a watched or reference folder gives these tags. One
        # tag alone counts: a LoRA caption is often only its trigger word.
        return parse_caption_tags(text)

    tags_raw = [part.strip() for part in text.replace("\n", ",").split(",")]
    tags_raw = [tag for tag in tags_raw if tag]
    if len(tags_raw) < 2:
        return []

    seen = set()
    parsed = []
    for raw_tag in tags_raw:
        # Reads as prose: keep only the parts that are plainly a tag, 1-3 words
        # using space/dash/underscore.
        compact_raw = " ".join(raw_tag.strip().split())
        if not _SIDECAR_TAG_PATTERN.fullmatch(compact_raw):
            continue
        # Preserve sidecar tag semantics (e.g. "1girl") while still
        # normalising separators/spacing for storage.
        candidate = normalise_tag(compact_raw)
        if not candidate:
            continue
        if candidate in seen:
            continue
        seen.add(candidate)
        parsed.append(candidate)
    return parsed


def _enrich_scrapheap_retention(server, pics: list[dict]) -> list[dict]:
    """Add ``purge_at``, ``auto_purge_exempt`` and ``auto_purge_exempt_reason``.

    All three are computed server-side so the countdown, the badge, and the
    retention grace maths have exactly one implementation. The values are read
    fresh from the DB (``deleted_at``, ``reference_folder_id``, locked-set
    membership) rather than from the request's field projection, so
    ``fields=grid`` gets them too.

    **The listing must agree with the sweep.** Both exemptions the sweep honours
    are applied here, through the same helpers the finder uses
    (``fetch_no_delete_folder_ids`` and ``locked_scrapheap_picture_ids``, the
    latter covering the live-stack-sibling freeze), so the two can never
    disagree. Omitting the lock check made the grid render a permanent, urgent
    "purges today" countdown on a locked picture the sweep would never touch.

    Args:
        server: The application server with vault access.
        pics: Scrapheap picture dicts to enrich (mutated in place).

    Returns:
        The same list, with all three keys set on every dict.
    """
    if not pics:
        return pics
    picture_ids = [
        int(p.get("id"))
        for p in pics
        if isinstance(p, dict) and p.get("id") is not None
    ]
    if not picture_ids:
        return pics

    rows = scrapheap_service.fetch_scrapheap_rows(server.vault, picture_ids)
    no_delete_folder_ids = scrapheap_service.fetch_no_delete_folder_ids(server.vault)
    locked_ids = scrapheap_service.locked_scrapheap_picture_ids(
        server.vault, picture_ids
    )
    retention_days = server.vault.scrapheap_retention_days
    reduced_at = server.vault.scrapheap_retention_reduced_at

    reason_by_id: dict[int, str | None] = {}
    purge_at_by_id: dict[int, str | None] = {}
    for row in rows:
        if row.id is None:
            continue
        row_id = int(row.id)
        is_protected = row.is_protected(no_delete_folder_ids)
        is_locked = row_id in locked_ids
        purge_at = scrapheap_service.compute_purge_at(
            row.deleted_at, retention_days, reduced_at, is_protected, is_locked
        )
        reason_by_id[row_id] = scrapheap_service.auto_purge_exemption(
            is_protected, is_locked
        )
        purge_at_by_id[row_id] = purge_at.isoformat() if purge_at else None

    for pic in pics:
        if not isinstance(pic, dict):
            continue
        pic_id = pic.get("id")
        pic_id = int(pic_id) if pic_id is not None else None
        if pic_id not in reason_by_id:
            # Vanished between the listing query and this enrichment: report it
            # as exempt with no deadline rather than advertising a countdown we
            # did not actually compute. The reason is null because we no longer
            # know which exemption would have applied.
            pic["purge_at"] = None
            pic["auto_purge_exempt"] = True
            pic["auto_purge_exempt_reason"] = None
            continue
        reason = reason_by_id[pic_id]
        pic["auto_purge_exempt"] = reason is not None
        pic["auto_purge_exempt_reason"] = reason
        pic["purge_at"] = purge_at_by_id.get(pic_id)
    return pics


def _token_scope_clause(request: Request):
    """Return the SQL test for a picture inside the request's token scope.

    The same rule as ``fetch_scope_allowed_picture_ids``, as a clause a query
    can filter on instead of an id set loaded first. ``None`` for an owner or
    unscoped token.
    """
    token_scope = getattr(request.state, "token_scope", None)
    if token_scope is None or token_scope.resource_type is None:
        return None
    resource_id = token_scope.resource_id
    if token_scope.resource_type == "picture_set":
        # Correlate only Picture: a set's member query already selects from
        # PictureSetMember, which this test must still read on its own.
        return (
            exists()
            .where(
                PictureSetMember.picture_id == Picture.id,
                PictureSetMember.set_id == resource_id,
            )
            .correlate(Picture)
        )
    if token_scope.resource_type == "character":
        # As above: a character's count queries already select from Face.
        return (
            exists()
            .where(
                Face.picture_id == Picture.id,
                Face.character_id == resource_id,
            )
            .correlate(Picture)
        )
    if token_scope.resource_type == "project":
        return project_membership_exists_clause(resource_id, Picture)
    if token_scope.resource_type == "picture":
        return Picture.id == int(resource_id)
    return false()


def _enrich_stack_counts(server, request: Request, pics: list[dict]) -> list[dict]:
    """Add stack_count field to each dict in pics by querying the DB.

    A resource-scoped token counts only the stack members inside its scope.

    Args:
        server: The application server with vault.db access.
        request: The current request, whose token scope bounds the count.
        pics: List of picture dicts to enrich.

    Returns:
        New list with a stack_count key added to every dict.
    """
    if not pics:
        return pics
    picture_ids = [
        int(p.get("id"))
        for p in pics
        if isinstance(p, dict) and p.get("id") is not None
    ]
    if not picture_ids:
        return pics
    scope_clause = _token_scope_clause(request)

    def fetch_stack_info(session: Session, ids: list[int]):
        id_scope = scope_id_subquery(session, ids, name="_pixlstash_stack_count_ids")
        id_stack_rows = session.exec(
            select(Picture.id, Picture.stack_id).where(
                Picture.id.in_(id_scope),
                Picture.deleted.is_(False),
            )
        ).all()
        stack_ids = sorted(
            {
                int(stack_id)
                for _pic_id, stack_id in id_stack_rows
                if stack_id is not None
            }
        )
        if not stack_ids:
            return id_stack_rows, []
        stack_scope = scope_id_subquery(
            session, stack_ids, name="_pixlstash_stack_count_stack_ids"
        )
        count_query = (
            select(Picture.stack_id, func.count(Picture.id))
            .where(
                Picture.stack_id.in_(stack_scope),
                Picture.deleted.is_(False),
            )
            .group_by(Picture.stack_id)
        )
        if scope_clause is not None:
            count_query = count_query.where(scope_clause)
        return id_stack_rows, session.exec(count_query).all()

    id_stack_rows, stack_count_rows = server.vault.db.run_immediate_read_task(
        fetch_stack_info, picture_ids
    )
    stack_id_by_picture_id = {
        int(pic_id): stack_id for pic_id, stack_id in id_stack_rows
    }
    stack_count_by_stack_id = {
        int(stack_id): int(count)
        for stack_id, count in stack_count_rows
        if stack_id is not None
    }
    enriched: list[dict] = []
    for pic in pics:
        if not isinstance(pic, dict):
            enriched.append(pic)
            continue
        picture_id = pic.get("id")
        if picture_id is None:
            enriched.append(pic)
            continue
        numeric_id = int(picture_id)
        stack_id = pic.get("stack_id")
        if stack_id is None:
            stack_id = stack_id_by_picture_id.get(numeric_id)
        stack_count = 0
        if stack_id is not None:
            stack_count = stack_count_by_stack_id.get(int(stack_id), 1)
        enriched.append(
            {
                **pic,
                "stack_id": stack_id,
                "stack_count": stack_count,
            }
        )
    return enriched


def _narrow_stack_fields(server, request: Request, pics: list[dict]) -> None:
    """Show a resource-scoped token only the stacks it holds two members of.

    ``stack_id`` and ``stack_position`` are global, so as stored they tell a
    share link that its picture is stacked with pictures outside its scope.
    For such a token a stack with fewer than two live members in scope reads
    as no stack (``stack_count`` 0), and positions number only the live
    members in scope, in stack order. Owner and unscoped rows are left as they
    are, without a query. Mutates *pics* in place.
    """
    scope_clause = _token_scope_clause(request)
    if scope_clause is None or not pics:
        return
    ids = [pic["id"] for pic in pics if pic.get("id") is not None]

    def fetch_visible_members(session: Session):
        row_stacks = select(Picture.stack_id).where(
            Picture.id.in_(scope_id_subquery(session, ids))
        )
        return session.exec(
            select(Picture.stack_id, Picture.id)
            .where(
                Picture.stack_id.in_(row_stacks),
                Picture.deleted.is_(False),
                scope_clause,
            )
            .order_by(
                Picture.stack_position.is_(None), Picture.stack_position, Picture.id
            )
        ).all()

    members = defaultdict(list)
    for stack_id, picture_id in server.vault.db.run_immediate_read_task(
        fetch_visible_members
    ):
        members[stack_id].append(picture_id)
    visible = {
        picture_id: (stack_id, position)
        for stack_id, picture_ids in members.items()
        if len(picture_ids) > 1
        for position, picture_id in enumerate(picture_ids)
    }
    for pic in pics:
        stack_id, position = visible.get(pic.get("id"), (None, None))
        if "stack_id" in pic:
            pic["stack_id"] = stack_id
        if "stack_position" in pic:
            pic["stack_position"] = position
        if "stack_count" in pic and stack_id is None:
            pic["stack_count"] = 0


# enforce_picture_scope and its private _picture_id_in_scoped_* helpers live in
# pixlstash/authz/membership.py - the single home for object-membership checks.
# The centralised authz gate calls them; handlers no longer do (Step 5).
