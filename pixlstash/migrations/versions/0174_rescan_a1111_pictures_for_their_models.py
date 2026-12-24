"""Hand back the A1111 and Forge pictures, so their models and prompt are stored.

The generation columns (``comfyui_positive_prompt``, ``comfyui_models``,
``comfyui_loras``) were read from a ComfyUI graph only, so a picture made in
A1111 or Forge was filed on its recipe with all three empty: no Model row in
Info, nothing in the model and LoRA filters, and no prompt in the text search.
Both writers read the A1111 text now (``extract_generation_columns`` in
``utils/comfyui_utilities.py``), and nothing re-reads a scanned picture in
place: the finder selects on ``workflow_hash_version IS NULL``, or on
``comfyui_models IS NULL`` where there is no hub. So both markers are cleared,
the pattern 0129 and 0130 used.

Only pictures whose three columns are empty, and of those only two kinds. One
is filed on a recipe. The other was never scanned (``workflow_hash_version IS
NULL``): it was checked once with no hub, and with a hub the scan fills only
columns that are NULL, so it would keep the empty values. A picture scanned on
no recipe, such as a photo, is left alone. The vault does not record whether a
recipe came from A1111, so a ComfyUI picture whose graph names no prompt, model
or LoRA is handed back too. Its revisit reads the same graph and writes the
same empty values, and keeps its workflow keys when its file cannot be read
(``tasks/comfyui_extraction_task.py``).

Data only: no schema change, so ``SCHEMA_FLOOR`` stays where it is.

Revision ID: 0174_rescan_a1111_pictures_for_their_models
Revises: 0173_rescore_text_where_it_scored_zero
Create Date: 2026-12-18
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0174_rescan_a1111_pictures_for_their_models"
down_revision: Union[str, None] = "0173_rescore_text_where_it_scored_zero"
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
        "workflow_instance_hash",
        "workflow_hash_version",
        "comfyui_models",
        "comfyui_loras",
        "comfyui_positive_prompt",
    }
    if not needed <= columns:
        return
    op.execute(
        "UPDATE picture SET workflow_hash_version = NULL, comfyui_models = NULL "
        "WHERE (workflow_instance_hash IS NOT NULL "
        "OR workflow_hash_version IS NULL) "
        "AND comfyui_positive_prompt IS NULL "
        "AND comfyui_models = '[]' "
        "AND comfyui_loras = '[]'"
    )


def downgrade() -> None:
    # Nothing to restore: an older build's extraction re-reads a cleared
    # picture and stamps it again, with the empty columns it wrote before.
    return
