"""Caption, tag, and hidden-tag processing utilities."""

import json
import os
import re
from collections.abc import Collection, Mapping

from sqlalchemy import delete
from sqlmodel import Session, select

from pixlstash.database import DBPriority
from pixlstash.db_models.tag import (
    TAG_PENDING_SENTINEL,
    TAG_SOURCE_HUMAN,
    Tag,
    description_caption_content,
    is_description_sentinel,
    is_tag_sentinel,
)
from pixlstash.pixl_logging import get_logger
from pixlstash.services.tag_group_defaults import normalise_tag
from pixlstash.utils.caption_file_utils import (
    DEFAULT_DESCRIPTION_SUFFIX,
    DEFAULT_TAGS_SUFFIX,
    SIDECAR_TYPE_DESCRIPTION,
    SIDECAR_TYPE_TAGS,
    changed_since_recorded,
    get_sidecar_mtime,
    parse_caption_tags,
    read_caption_text,
    recorded_sidecar,
    write_sidecar,
    writeback_target,
)
from pixlstash.utils.path_utils import lexically_within
from pixlstash.utils.sql_chunking import chunked

_logger = get_logger(__name__)


class CaptionUtils:
    """Utility methods for building caption and tag strings from pictures."""

    @staticmethod
    def sanitise_tag(tag: str) -> str:
        """Return a human-readable form of a WD14 tag.

        Replaces underscores with spaces and strips surrounding whitespace,
        preserving the original tag vocabulary that diffusion users expect.

        Args:
            tag: Raw WD14 tag string, e.g. ``'1girl'`` or ``'open_mouth'``.

        Returns:
            Sanitised tag string, e.g. ``'open mouth'``.
        """
        return tag.replace("_", " ").strip().lower()

    @staticmethod
    def build_tag_caption(picture, tag_format: str = "spaces") -> str:
        """Build a comma-separated tag string from a picture's tags.

        Args:
            picture: Picture ORM object with a ``tags`` relationship.
            tag_format: ``"spaces"`` (default) keeps tags as-is;
                ``"underscores"`` replaces spaces with underscores.
        """
        tags = []
        for tag in getattr(picture, "tags", []) or []:
            tag_value = getattr(tag, "tag", None)
            if tag_value is None or is_tag_sentinel(tag_value):
                continue
            if tag_format == "underscores":
                tag_value = tag_value.replace(" ", "_")
            tags.append(tag_value)
        return ", ".join(tags)

    @staticmethod
    def build_character_caption(picture) -> str:
        """Build a comma-separated character name string from a picture's characters."""
        character_names = []
        for character in getattr(picture, "characters", []) or []:
            name_value = getattr(character, "name", None)
            if name_value:
                character_names.append(name_value)
        return ", ".join(character_names)

    @staticmethod
    def naturalize_tags(batch_result: dict) -> dict:
        """Sanitise all tags in a ``{path: [tag, ...]}`` batch result in-place."""
        for k, tags in batch_result.items():
            tags = [sanitise_tag(t) for t in tags]
            batch_result[k] = [t for t in tags if t]
        return batch_result

    @staticmethod
    def merge_video_frame_tags(frame_tags: dict) -> dict:
        """Merge per-frame tags into per-video tag sets.

        Frame paths are expected to contain a ``#frame`` marker that separates
        the base video path from the frame identifier.
        """
        merged: dict = {}
        for path, tags in frame_tags.items():
            if "#frame" in path:
                base_path = path.split("#frame")[0]
                if base_path not in merged:
                    merged[base_path] = set()
                merged[base_path].update(tags)
            else:
                merged[path] = set(tags)
        return {k: sorted(list(v)) for k, v in merged.items()}

    @staticmethod
    def filter_texts(texts: list) -> list:
        """Remove duplicates, empty strings, UUIDs, and ISO date strings."""
        uuid_re = re.compile(
            r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
        )
        date_re = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d+Z$")
        return [t for t in texts if t and not uuid_re.match(t) and not date_re.match(t)]


# Module-level alias so existing `from ... import sanitise_tag` call sites work
# without modification.
sanitise_tag = CaptionUtils.sanitise_tag
naturalize_tags = CaptionUtils.naturalize_tags
merge_video_frame_tags = CaptionUtils.merge_video_frame_tags
filter_texts = CaptionUtils.filter_texts


def serialize_tag_objects(tags: list | None, empty_sentinel: str = "") -> list[dict]:
    """Serialise a list of Tag ORM objects to plain dicts with id and tag fields."""
    items = []
    for tag in tags or []:
        if not tag or getattr(tag, "tag", None) in (None, empty_sentinel):
            continue
        items.append({"id": getattr(tag, "id", None), "tag": tag.tag})
    return items


def replace_tags_from_caption_file(
    session: Session,
    pic_id: int,
    tags: list[str],
    *,
    keep_own: bool = False,
    keep_pending: bool = False,
) -> None:
    """Make *tags*, read from a caption file, the picture's only tags.

    A caption file's tags count as added by a person, so Reset tags keeps them.
    PixlStash writes the picture's own tags to the same files, so a tag the
    picture already holds keeps its source: the tagger's, or none for a tag from
    before sources were recorded. An empty list leaves the picture waiting to be
    tagged.

    Args:
        session: The writer's session; not committed here.
        pic_id: The picture the caption file belongs to.
        tags: The file's tags.
        keep_own: Add the file's tags to the picture's own, which stay with
            their source. The pending-tag sentinel is not one of them: a file
            with tags still stands in for the tagger.
        keep_pending: Leave the picture waiting to be tagged as well, for a
            library whose tagger also runs on captioned pictures.
    """
    held = dict(
        session.exec(select(Tag.tag, Tag.source).where(Tag.picture_id == pic_id)).all()
    )
    sources = {}
    if keep_own:
        sources = {t: s for t, s in held.items() if t and not is_tag_sentinel(t)}
    for tag in tags:
        sources[tag] = held.get(tag, TAG_SOURCE_HUMAN)
    session.exec(delete(Tag).where(Tag.picture_id == pic_id))
    session.add_all(
        Tag(picture_id=pic_id, tag=tag, source=source)
        for tag, source in sources.items()
    )
    if keep_pending or not sources:
        session.add(Tag(picture_id=pic_id, tag=TAG_PENDING_SENTINEL))


def normalize_hidden_tags(value):
    """Parse and normalise a hidden-tags value to a lowercase de-duped list.

    Accepts a JSON string, list, or dict (keys used as tags).
    Returns an empty list for None/empty, None for unparseable input.
    """
    if value is None:
        return []

    if isinstance(value, str):
        try:
            tags = json.loads(value)
        except Exception:
            # Documented parse-reject: unparseable input yields None (see docstring).
            return None
    else:
        tags = value

    if isinstance(tags, dict):
        tags = list(tags.keys())
    if not isinstance(tags, list):
        return None

    cleaned = []
    seen = set()
    for tag in tags:
        if tag is None:
            continue
        clean = str(tag).strip().lower()
        if not clean or clean in seen:
            continue
        seen.add(clean)
        cleaned.append(clean)
    return cleaned


def normalize_undesired_tags(value):
    """Parse and normalise an undesired-tags value to a sorted de-duped list.

    Each tag is written the way tags are stored (:func:`normalise_tag`), so
    ``male_focus``, ``Male Focus`` and ``male  focus`` all become
    ``male focus`` and match the tag they name.

    Returns an empty list for None/empty, None for unparseable input.
    """
    tags = normalize_hidden_tags(value)
    if tags is None:
        return None
    return sorted({normalise_tag(tag) for tag in tags} - {""})


def stored_undesired_tags(raw) -> list[str]:
    """The undesired tags a stored ``User.undesired_tags`` value holds.

    A value that does not parse reads as none, and the next save replaces it.
    That is logged, so a list that seems to have vanished can be traced.
    """
    tags = normalize_undesired_tags(raw)
    if tags is None:
        _logger.warning(
            "Stored undesired_tags is not a JSON list; auto-tagging drops no "
            "tags until it is saved again. value=%r",
            raw,
        )
        return []
    return tags


def _sidecar_owner(server, session: Session, pic_db) -> tuple | None:
    """The settings a picture's sidecars follow, and the picture's file path.

    A reference picture follows its folder's toggles and suffixes; a managed
    picture follows the library's own (`LibrarySettings`).

    Returns:
        ``(owner, image_path, folder, tags_suffix, description_suffix)``, with
        *folder* the one its sidecars are read inside (the reference folder or
        the library's), or ``None`` when the picture has no file, both of the
        owner's toggles are off, or a managed picture's stored path leaves the
        library.
    """
    from pixlstash.db_models.library_settings import LibrarySettings
    from pixlstash.db_models.reference_folder import ReferenceFolder
    from pixlstash.utils.image_processing.image_utils import ImageUtils

    if not pic_db.file_path:
        return None
    if pic_db.reference_folder_id:
        rf = session.get(ReferenceFolder, pic_db.reference_folder_id)
        image_path = pic_db.file_path
        tags_suffix = rf.tags_suffix if rf else None
        description_suffix = rf.description_suffix if rf else None
    else:
        # A managed picture syncs by the library's own settings; its stored
        # path is root-relative. An unset suffix here means the default,
        # not a probe: the root has no convention to find, and probing
        # would open whatever .txt sits beside the picture.
        rf = session.exec(select(LibrarySettings)).first()
        # Normalised and contained like the legacy thumbnail: the sidecars go
        # beside the path checked, and a row climbing out with `..` has none.
        image_path = os.path.normpath(
            ImageUtils.resolve_picture_path(server.vault.image_root, pic_db.file_path)
        )
        if not lexically_within(image_path, (server.vault.image_root,)):
            return None
        tags_suffix = (rf.tags_suffix if rf else None) or DEFAULT_TAGS_SUFFIX
        description_suffix = (
            rf.description_suffix if rf else None
        ) or DEFAULT_DESCRIPTION_SUFFIX
    if rf is None or not (rf.sync_tags or rf.sync_descriptions):
        return None
    # An absent drive leaves its empty folder behind. A caption file written
    # there would take over the recorded time, and the next scan would read the
    # older file on the drive as an edit.
    if not os.path.isfile(image_path):
        return None
    # Under a path map the folder is saved by its host path, its pictures by
    # their container paths.
    folder = (
        server.path_mapper.resolve(rf.folder)
        if pic_db.reference_folder_id
        else server.vault.image_root
    )
    return rf, image_path, folder, tags_suffix, description_suffix


def read_in_outside_description(server, pic_id: int) -> bool:
    """Read in a description file edited outside PixlStash since it was recorded.

    A description edit leaves such a file for the folder scan
    (`writeback_target`), which would then replace the edit with it, so the
    edit reads the file in first. A locked picture is left alone, as the scan
    leaves it. The file's mtime is recorded even when its text matches the
    picture's, so the edit that follows writes over it.

    Args:
        server: The Server instance providing vault/db access.
        pic_id: Primary key of the Picture.

    Returns:
        Whether the picture's description changed.
    """
    from pixlstash.db_models import Picture
    from pixlstash.services.set_lock_service import locked_picture_ids

    def _read_in(session: Session, _pic_id: int) -> bool:
        pic_db = session.get(Picture, _pic_id)
        owner = _sidecar_owner(server, session, pic_db)
        if owner is None or not owner[0].sync_descriptions:
            return False
        recorded = recorded_sidecar(owner[1], pic_db.description_file)
        if not recorded or not changed_since_recorded(
            recorded, pic_db.description_file_mtime
        ):
            return False
        if locked_picture_ids(session, [_pic_id]):
            return False
        mtime = get_sidecar_mtime(recorded)
        raw = read_caption_text(recorded, owner[2])
        if raw is None:
            return False
        # An emptied file is a cleared description, which the captioner
        # leaves alone; NULL would ask it to caption the picture again.
        content = raw.strip()
        changed = content != description_caption_content(pic_db.description)
        if changed:
            pic_db.description = content
            # Its length, not its text: a description is the owner's own
            # text, and a log is what gets pasted into a bug report.
            _logger.info(
                "Picture %s: read in description file %s changed outside "
                "PixlStash: %d characters",
                _pic_id,
                recorded,
                len(content),
            )
        pic_db.description_file_mtime = mtime
        session.add(pic_db)
        session.commit()
        return changed

    return server.vault.db.run_task(_read_in, pic_id, priority=DBPriority.IMMEDIATE)


def sync_picture_sidecar(
    server,
    pic_id: int,
    *,
    edited_tags: Collection[str] = (),
    description_edited: bool = False,
    reset_generation: int | None = None,
) -> list[dict]:
    """Write current tags and description back to their sidecar files.

    Fetches all required data inside a single DB task so no detached-instance
    attribute access is needed by the caller.  Writes two independent sidecars,
    each gated on the owning reference folder's toggle (``sync_tags`` /
    ``sync_descriptions``):

    - Tags are written to the configured tags sidecar; descriptions to the
      configured description sidecar.
    - A new sidecar is **created** for content that has none yet, but an empty
      sidecar is never created (clearing content only empties a file that
      already exists).
    - A file beside the picture that is not the picture's *recorded* sidecar is
      never replaced: nothing has read it in yet, so it is left to the scan
      (`writeback_target`). Nor is a recorded sidecar edited outside PixlStash
      since it was last read or written: the scan reads that edit in. When
      the caller edited tags, such a tags file is read in first, as the scan
      reads it, and the edit is applied over it: the *edited_tags* follow the
      picture, every other tag follows the file. A picture that waits for the
      tagger goes on waiting.
    - The new mtime is persisted so the next folder scan does not re-import the
      write-back as an external change.
    - While a model has yet to fill in a cleared kind, its file is left alone.
      The task that stores the answer writes it; if none comes, the file
      still holds the old text rather than nothing.
    - Only an edit of the description empties its file. A picture the captioner
      gave no text has an empty one too, and the file may hold the last copy.

    A reference picture follows its folder's toggles and suffixes; a managed
    picture follows the library's own (`LibrarySettings`). Early-exits when
    both toggles of the owner are off.

    Args:
        server: The Server instance providing vault/db access.
        pic_id: Primary key of the Picture.
        edited_tags: The tags the caller added to or removed from the picture.
        description_edited: Whether the caller wrote or cleared the
            description. Asking for a new one is neither.
        reset_generation: ``tag_resets.current()`` as it was when the caller
            changed the tags. A picture cleared for the tagger since then can
            have lost that change, so its tags file waits. Read it before the
            change, or after a reset of the caller's own. The default is "now".

    Returns:
        List of ``{"id": ..., "tag": ...}`` dicts for all non-sentinel tags.
    """
    # Import here to avoid circular imports between db_models and utils.
    from pixlstash.db_models import Picture, Tag
    from pixlstash.services.set_lock_service import locked_picture_ids
    from pixlstash.utils.service.smart_score_invalidation import (
        invalidate_on_anomaly_change,
    )

    tag_resets = server.vault.db.tag_resets
    if reset_generation is None:
        reset_generation = tag_resets.current()

    def _read_tags(session: Session, _pic_id: int) -> tuple[list, list[dict]]:
        # Fetch tags via explicit query - avoids triggering the lazy relationship
        # on pic_db (which would interact with cascade="all, delete-orphan").
        tag_rows = session.exec(select(Tag).where(Tag.picture_id == _pic_id)).all()
        fresh_tags = [
            {"id": t.id, "tag": t.tag}
            for t in tag_rows
            if t.tag and not is_tag_sentinel(t.tag)
        ]
        return tag_rows, fresh_tags

    def _do_sync(session: Session, _pic_id: int) -> list[dict]:
        pic_db = session.get(Picture, _pic_id)
        if pic_db is None:
            return []
        tag_rows, fresh_tags = _read_tags(session, _pic_id)
        current_tags = [t["tag"] for t in fresh_tags]

        owner = _sidecar_owner(server, session, pic_db)
        if owner is None:
            return fresh_tags
        rf, image_path, folder, tags_suffix, description_suffix = owner

        dirty = False

        # A retag clears all tags but those a person added, or only those of the
        # face crops. A caller that edited tags has them written all the same,
        # unless the retag came after that edit.
        tags_pending = any(is_tag_sentinel(row.tag) for row in tag_rows) and (
            not edited_tags or bool(tag_resets.reset_since([_pic_id], reset_generation))
        )
        # The picture's recorded file wins while it exists; the configured
        # suffix only names a file that has to be created (`writeback_target`).
        if rf.sync_tags and not tags_pending:
            recorded = recorded_sidecar(image_path, pic_db.tags_file)
            if (
                edited_tags
                and recorded
                and changed_since_recorded(recorded, pic_db.tags_file_mtime)
                and not locked_picture_ids(session, [_pic_id])
            ):
                mtime = get_sidecar_mtime(recorded)
                raw = read_caption_text(recorded, folder)
                if raw is not None:
                    # The file's tags are read in `normalise_tag` form and the
                    # picture's keep the spelling they were added with, so
                    # both are compared in that form.
                    edited = {normalise_tag(t) for t in edited_tags}
                    merged = {t: t for t in parse_caption_tags(raw) if t not in edited}
                    for t in current_tags:
                        if normalise_tag(t) in edited:
                            merged.setdefault(normalise_tag(t), t)
                    present = {normalise_tag(t) for t in current_tags}
                    added = [t for key, t in merged.items() if key not in present]
                    # A picture that waits for the tagger goes on waiting.
                    gone = [
                        row
                        for row in tag_rows
                        if not is_tag_sentinel(row.tag)
                        and normalise_tag(row.tag) not in merged
                    ]
                    if added or gone:
                        _logger.info(
                            "Picture %s: read in tags file %s changed outside "
                            "PixlStash: added %s, removed %s",
                            _pic_id,
                            recorded,
                            added,
                            [row.tag for row in gone],
                        )
                        with invalidate_on_anomaly_change(
                            session, [_pic_id], context="sidecar tag merge"
                        ):
                            for row in gone:
                                session.delete(row)
                            session.add_all(
                                [
                                    Tag(
                                        picture_id=_pic_id,
                                        tag=t,
                                        source=TAG_SOURCE_HUMAN,
                                    )
                                    for t in added
                                ]
                            )
                            session.flush()
                        _, fresh_tags = _read_tags(session, _pic_id)
                        current_tags = [t["tag"] for t in fresh_tags]
                    pic_db.tags_file_mtime = mtime
                    dirty = True
            target = writeback_target(
                image_path,
                SIDECAR_TYPE_TAGS,
                tags_suffix,
                pic_db.tags_file,
                pic_db.tags_file_mtime,
                bool(current_tags),
            )
            new_mtime = (
                write_sidecar(target, ", ".join(current_tags), folder)
                if target is not None
                else None
            )
            if new_mtime is not None:
                pic_db.tags_file = target
                pic_db.tags_file_mtime = new_mtime
                dirty = True

        description = description_caption_content(pic_db.description)
        if (
            rf.sync_descriptions
            and not is_description_sentinel(pic_db.description)
            and (description or description_edited)
        ):
            target = writeback_target(
                image_path,
                SIDECAR_TYPE_DESCRIPTION,
                description_suffix,
                pic_db.description_file,
                pic_db.description_file_mtime,
                bool(description),
            )
            new_mtime = (
                write_sidecar(target, description, folder)
                if target is not None
                else None
            )
            if new_mtime is not None:
                pic_db.description_file = target
                pic_db.description_file_mtime = new_mtime
                dirty = True

        if dirty:
            session.add(pic_db)
            session.commit()

        return fresh_tags

    try:
        return server.vault.db.run_task(_do_sync, pic_id, priority=DBPriority.IMMEDIATE)
    except Exception as exc:
        _logger.warning("Sidecar write-back failed for picture %d: %s", pic_id, exc)
        return []


def sync_picture_sidecars(
    server,
    edited_tags: Mapping[int, Collection[str]],
    *,
    reset_generation: int | None = None,
) -> None:
    """Write the sidecars of every picture a bulk change touched.

    One read beside the writer leaves out the pictures whose owner syncs
    neither kind, so with sync off, as it is by default, no writer task runs.
    The others take one writer task each: other writes get their turn in
    between, and one that fails does not stop the rest. With sync on, a large
    change takes long, so it is best run after the response.

    Args:
        server: The Server instance providing vault/db access.
        edited_tags: The tags added to or removed from each picture, by
            picture id.
        reset_generation: As for `sync_picture_sidecar`. The default, "now",
            also covers a retag that lands while the files are being written.
    """
    from pixlstash.db_models import Picture
    from pixlstash.db_models.library_settings import LibrarySettings
    from pixlstash.db_models.reference_folder import ReferenceFolder

    if reset_generation is None:
        reset_generation = server.vault.db.tag_resets.current()

    def _synced_ids(session: Session) -> list[int]:
        synced_folders = set(
            session.exec(
                select(ReferenceFolder.id).where(
                    ReferenceFolder.sync_tags.is_(True)
                    | ReferenceFolder.sync_descriptions.is_(True)
                )
            ).all()
        )
        # A managed picture has no reference folder: ``None`` is the library.
        library = session.exec(select(LibrarySettings)).first()
        if library is not None and (library.sync_tags or library.sync_descriptions):
            synced_folders.add(None)
        if not synced_folders:
            return []
        return [
            pic_id
            for chunk in chunked(list(edited_tags))
            for pic_id, folder_id in session.exec(
                select(Picture.id, Picture.reference_folder_id).where(
                    Picture.id.in_(chunk)
                )
            ).all()
            if folder_id in synced_folders
        ]

    try:
        synced_ids = server.vault.db.run_immediate_read_task(_synced_ids)
    except Exception as exc:
        # The change itself is committed, so it is not reported as failed.
        _logger.warning(
            "Sidecar write-back failed for %d pictures: %s", len(edited_tags), exc
        )
        return
    for pic_id in synced_ids:
        sync_picture_sidecar(
            server,
            pic_id,
            edited_tags=edited_tags[pic_id],
            reset_generation=reset_generation,
        )
