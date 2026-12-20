"""Add library_settings.tagger_adds_to_captions.

Whether the tagger also runs on a picture that got its tags from a caption
file on import. Off by default, which is what every library did before.

Schema-only and additive.

Revision ID: 0171_add_tagger_adds_to_captions
Revises: 0170_add_skin_detail_paint
Create Date: 2026-12-19
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0171_add_tagger_adds_to_captions"
down_revision: Union[str, None] = "0170_add_skin_detail_paint"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_cols = {col["name"] for col in inspector.get_columns("library_settings")}
    if "tagger_adds_to_captions" not in existing_cols:
        op.add_column(
            "library_settings",
            sa.Column(
                "tagger_adds_to_captions",
                sa.Boolean(),
                nullable=False,
                server_default="0",
            ),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_cols = {col["name"] for col in inspector.get_columns("library_settings")}
    if "tagger_adds_to_captions" in existing_cols:
        with op.batch_alter_table("library_settings") as batch:
            batch.drop_column("tagger_adds_to_captions")
