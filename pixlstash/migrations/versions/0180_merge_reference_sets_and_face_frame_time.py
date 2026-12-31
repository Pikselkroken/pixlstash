"""Merge the reference-set revisions with develop's line, up to the face frame time.

The two reference-set revisions also ship on the 2.1 line, so they keep their
ids and parent. The grey rebuild, the A1111 rescan and the face frame time came
to develop from the same parent. Joining the two lines, rather than renumbering
either, upgrades a library stamped on either side.

Revision ID: 0180_merge_reference_sets_and_face_frame_time
Revises: 0179_add_face_frame_ms, 0178_add_character_reference_cluster_set
Create Date: 2026-12-30
"""

revision = "0180_merge_reference_sets_and_face_frame_time"
down_revision = (
    "0179_add_face_frame_ms",
    "0178_add_character_reference_cluster_set",
)
branch_labels = None
depends_on = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
