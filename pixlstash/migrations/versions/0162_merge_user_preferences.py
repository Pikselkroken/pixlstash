"""Merge the set-tab and stack-cover preference revisions.

Revision ID: 0162_merge_user_preferences
Revises: 0161_add_show_set_tabs, 0161_add_stack_cover_order
Create Date: 2026-12-08
"""

revision = "0162_merge_user_preferences"
down_revision = ("0161_add_show_set_tabs", "0161_add_stack_cover_order")
branch_labels = None
depends_on = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
