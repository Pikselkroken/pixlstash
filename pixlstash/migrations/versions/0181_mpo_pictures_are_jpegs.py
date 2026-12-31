"""Call a stored "MPO" picture the JPEG it is, and let its faces and text be read.

Pillow names a JPEG that holds a second image "MPO". Such a picture was stored
with that as its ``format``, which the format tables do not know, and an upload
was saved as ``.mpo``, a name the face and text passes skipped. They marked it as
read all the same: a ``face`` row with ``face_index`` -1, and an empty
``ocr_text``. Those marks are taken off, so the passes read the picture.

A "no face" row without a ``model_pack`` stays: that is what is stored when a
person removes the last face. A found face and a text that was read stay too.
``metadata_hash`` covers the format and the face rows, so it is cleared.

Data-only. No file is renamed.

Revision ID: 0181_mpo_pictures_are_jpegs
Revises: 0180_merge_reference_sets_and_face_frame_time
Create Date: 2026-12-24
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0181_mpo_pictures_are_jpegs"
down_revision: Union[str, None] = "0180_merge_reference_sets_and_face_frame_time"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

__all__ = ["revision", "down_revision", "branch_labels", "depends_on"]

# The passes went by the file name: one stored as ``.jpg`` was read.
_SKIPPED = "upper(format) = 'MPO' AND lower(file_path) LIKE '%.mpo'"


def upgrade() -> None:
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    if not {"picture", "face"} <= tables:
        # Partial databases used by migration tests carry no picture table.
        return
    op.execute(
        "DELETE FROM face WHERE face_index = -1 AND model_pack IS NOT NULL "
        f"AND picture_id IN (SELECT id FROM picture WHERE {_SKIPPED})"
    )
    op.execute(
        "UPDATE picture SET ocr_text = NULL, ocr_words = NULL "
        f"WHERE ocr_text = '' AND {_SKIPPED}"
    )
    # Last: the two statements above find their pictures by the old format.
    op.execute(
        "UPDATE picture SET format = 'JPEG', metadata_hash = NULL "
        "WHERE upper(format) = 'MPO'"
    )


def downgrade() -> None:
    # Nothing to restore: an older build reads these pictures as JPEGs too.
    return
