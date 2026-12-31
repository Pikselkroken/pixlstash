"""Which vault tables belong to a library, and how that is kept consistent.

Every vault table is in exactly one class:

* ``OWNED``: the library's own data. Carries an indexed ``library_id`` and
  travels when the library is exported.
* ``EXCLUDED``: library-scoped history, caches and in-flight job state. Carries
  ``library_id`` like ``OWNED`` but never travels in an export.
* ``IDENTITY``: credentials and guest state, scrubbed from every vault and never
  exported. No ``library_id``.
* ``GLOBAL``: shared by every library, each with its reason in
  :data:`GLOBAL_REASONS`. No ``library_id``.

``tests/test_architecture_guardrails.py::test_every_vault_table_is_library_classified``
fails the build on an unclassified table and on a scoped table whose
``library_id`` is missing, nullable or unindexed.

**A row may only point at rows of its own library.** For every declared
foreign key between two scoped tables (:func:`scope_edges`), the migration that
added it creates three triggers, named by :func:`scope_trigger_names`, that
refuse a mismatch: an insert or update of the child naming a parent in another
library, and a change of the parent's library that would leave a child behind.
Migration 0155 holds the SQL; a later migration adding an edge copies it.
``guest_score.picture_id`` is a declared foreign key from an ``IDENTITY``
table, which carries no ``library_id``, so it has none. References kept in plain columns rather than declared
foreign keys (``character.thumbnail_picture_id``,
``character.reference_set_link_id``, ``character.reference_cluster_set_id``,
``character_reference_member.picture_id``, ``studio_favourite.item_id``,
``adapter_attachment.entity_id``, ``library_settings.similarity_character``,
``picture_move.picture_id``, ``external_move_review.picture_id``, id lists in
JSON text) are not covered: they get no trigger, and whatever renumbers ids
between libraries has to list them itself.

Still single-library: unique keys that do not include ``library_id`` (for
example ``project.name``, ``tag_group_member.tag``, ``tag_health.tag``,
``tag_count.tag``, ``dedupgroup.signature``) would collide once two libraries
share a vault, and must be widened before that happens.
"""

from sqlalchemy import MetaData

OWNED = "owned"
EXCLUDED = "excluded"
IDENTITY = "identity"
GLOBAL = "global"

SCOPED = frozenset({OWNED, EXCLUDED})

TABLE_CLASSES: dict[str, str] = {
    "adapter_attachment": OWNED,
    "character": OWNED,
    "character_reference_member": OWNED,
    "characterprojectmember": OWNED,
    "dedupgroup": OWNED,
    "dedupgroupmember": OWNED,
    "dedupscan": EXCLUDED,
    "dedupverdict": OWNED,
    "deleted_file_log": OWNED,
    "detection": OWNED,
    "external_move_review": EXCLUDED,
    "face": OWNED,
    "folder_mapping_commit": EXCLUDED,
    "generation": OWNED,
    "generation_input": OWNED,
    "guest_score": IDENTITY,
    "guest_session": IDENTITY,
    "import_folder": OWNED,
    "library": GLOBAL,
    "library_settings": OWNED,
    "metadata": GLOBAL,
    "mixedstackdismissal": OWNED,
    "operation": EXCLUDED,
    "pending_score_invalidation": GLOBAL,
    "picture": OWNED,
    "picture_move": EXCLUDED,
    "picture_pending_person": OWNED,
    "picturelikeness": OWNED,
    "picturelikenessfrontier": OWNED,
    "picturelikenessqueue": OWNED,
    "pictureprojectmember": OWNED,
    "pictureset": OWNED,
    "picturesetmember": OWNED,
    "picturesetprojectmember": OWNED,
    "picturestack": OWNED,
    "project": OWNED,
    "projectattachment": OWNED,
    "quality": OWNED,
    "reference_folder": OWNED,
    "review": OWNED,
    "saved_recipe": OWNED,
    "scene": OWNED,
    "scene_take": OWNED,
    "snapshot": EXCLUDED,
    "stackcohesion": OWNED,
    "studio_favourite": OWNED,
    "studio_item": OWNED,
    "skin_detail_applied": OWNED,
    "skin_detail_layer": OWNED,
    "skin_detail_paint": OWNED,
    "skin_detail_set": OWNED,
    "skin_detail_set_layer": OWNED,
    "skin_detail_render": OWNED,
    "tag": OWNED,
    "tag_count": EXCLUDED,
    "tag_group": OWNED,
    "tag_group_member": OWNED,
    "tag_health": EXCLUDED,
    "tag_prediction": OWNED,
    "tag_suggestion": OWNED,
    "tagger_run": GLOBAL,
    "user": IDENTITY,
    "usertoken": IDENTITY,
    "video_copy": OWNED,
}

GLOBAL_REASONS: dict[str, str] = {
    "library": "The scope root itself: the rows library_id names.",
    "metadata": "The file's own schema marker, not anybody's data.",
    "pending_score_invalidation": (
        "Penalty weights are the owner's, not a library's, so a weight change "
        "invalidates scores in every library."
    ),
    "tagger_run": (
        "Evaluation reports about the shared tagger model; they describe no "
        "library's pictures."
    ),
}


def scoped_tables() -> list[str]:
    """Return the tables that carry ``library_id``, sorted."""
    return sorted(t for t, c in TABLE_CLASSES.items() if c in SCOPED)


def scope_edges(metadata: MetaData) -> list[tuple[str, str, str, str]]:
    """Return every declared foreign key between two scoped tables.

    Args:
        metadata: The vault's model metadata.

    Returns:
        ``(child, column, parent, parent_column)`` tuples, sorted.
    """
    scoped = set(scoped_tables())
    return sorted(
        (table.name, fk.parent.name, fk.column.table.name, fk.column.name)
        for table in metadata.tables.values()
        if table.name in scoped
        for fk in table.foreign_keys
        if fk.column.table.name in scoped
    )


def scope_trigger_names(child: str, column: str) -> list[str]:
    """Return the names of the triggers guarding ``child.column``."""
    stem = f"lib_{child}_{column}"
    return [f"{stem}_ins", f"{stem}_upd", f"{stem}_parent"]
