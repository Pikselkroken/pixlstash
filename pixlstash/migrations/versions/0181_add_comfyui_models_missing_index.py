"""Add the ComfyUI-extraction partial index.

Schema-only, no data touched. ``ix_picture_comfyui_models_missing`` --
``picture (comfyui_models, deleted, id) WHERE comfyui_models IS NULL`` --
serves the two reads that filter ``comfyui_models IS NULL AND deleted IS 0``:
the probe of ``MissingComfyUIExtractionFinder`` when the vault has no hub, and
``Vault._count_missing_comfyui_extraction``, which the worker progress runs
with or without one. Same shape and column order as ``0095``. Declared on the
model too, so the create is guarded on the index name.

Revision ID: 0181_add_comfyui_models_missing_index
Revises: 0180_merge_reference_sets_and_face_frame_time
Create Date: 2026-12-10
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0181_add_comfyui_models_missing_index"
down_revision: Union[str, None] = "0180_merge_reference_sets_and_face_frame_time"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]

_INDEX = "ix_picture_comfyui_models_missing"


def _picture_indexes(inspector) -> set:
    if "picture" not in inspector.get_table_names():
        return set()
    return {ix["name"] for ix in inspector.get_indexes("picture")}


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if "picture" in inspector.get_table_names() and _INDEX not in _picture_indexes(
        inspector
    ):
        op.create_index(
            _INDEX,
            "picture",
            ["comfyui_models", "deleted", "id"],
            sqlite_where=sa.text("comfyui_models IS NULL"),
        )


def downgrade() -> None:
    if _INDEX in _picture_indexes(sa.inspect(op.get_bind())):
        op.drop_index(_INDEX, table_name="picture")
