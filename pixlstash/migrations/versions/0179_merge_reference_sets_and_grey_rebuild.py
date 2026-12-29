"""Merge the reference-set revisions with the 16-bit grey rebuild.

The two reference-set revisions also ship on the 2.1 line, so they keep their
ids and parent. The grey rebuild came to develop at the same number. Joining
them, rather than renumbering either, upgrades a library stamped on either
side.

Revision ID: 0179_merge_reference_sets_and_grey_rebuild
Revises: 0177_rebuild_16_bit_grey_picture_data, 0178_add_character_reference_cluster_set
Create Date: 2026-12-29
"""

revision = "0179_merge_reference_sets_and_grey_rebuild"
down_revision = (
    "0177_rebuild_16_bit_grey_picture_data",
    "0178_add_character_reference_cluster_set",
)
branch_labels = None
depends_on = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
