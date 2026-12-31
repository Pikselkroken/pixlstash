"""Hand back every WebP whose generation columns are empty.

ComfyUI puts the graphs of a WebP in its EXIF, and the extraction did not look
there, so the picture was stored with no prompt, model or LoRA and stamped
scanned. It is read now (``ImageUtils._comfyui_exif_graphs``), and nothing
re-reads a scanned picture in place: the finder selects on
``workflow_hash_version IS NULL``, or on ``comfyui_models IS NULL`` where there
is no hub. So both markers are cleared, the pattern 0129 and 0130 used.

The vault does not record which WebPs came from ComfyUI, so one that carries no
graph is read once too and stamped again with the same empty values.

Data only: no schema change, so ``SCHEMA_FLOOR`` stays where it is.

Revision ID: 0181_rescan_webps_for_comfyui_graphs
Revises: 0180_merge_reference_sets_and_face_frame_time
Create Date: 2026-12-28
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0181_rescan_webps_for_comfyui_graphs"
down_revision: Union[str, None] = "0180_merge_reference_sets_and_face_frame_time"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if "picture" not in inspector.get_table_names():
        # Partial databases used by migration tests carry no picture table.
        return
    columns = {col["name"] for col in inspector.get_columns("picture")}
    needed = {
        "file_path",
        "workflow_hash_version",
        "comfyui_models",
        "comfyui_loras",
        "comfyui_positive_prompt",
    }
    if not needed <= columns:
        return
    op.execute(
        "UPDATE picture SET workflow_hash_version = NULL, comfyui_models = NULL "
        "WHERE lower(file_path) LIKE '%.webp' "
        "AND comfyui_positive_prompt IS NULL "
        "AND comfyui_models = '[]' "
        "AND comfyui_loras = '[]'"
    )


def downgrade() -> None:
    # Nothing to restore: an older build's extraction re-reads a cleared
    # picture and stamps it again, with the empty columns it wrote before.
    return
