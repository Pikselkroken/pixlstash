"""Which picture a skin-detail result was drawn from.

A skin-detail Apply makes a new picture. Its row here names the original it was drawn on, so the next Apply,
from the original or from the result, draws on the original again. A layer hidden or changed since then is
therefore gone from, or changed on, the new result instead of being drawn over the old marks. The earlier results
stay, and the rows of one original are its versions. See ``services/skin_detail_service.py`` (``originals_of``,
``record_renders``, ``versions_view``).
"""

from typing import Optional

from sqlmodel import Column, Field, ForeignKey, Integer, Text

from .library import LibraryScoped


class SkinDetailRender(LibraryScoped, table=True):
    """A skin-detail result and the original picture it was drawn on."""

    __tablename__ = "skin_detail_render"

    picture_id: int = Field(
        sa_column=Column(
            Integer,
            ForeignKey("picture.id", ondelete="CASCADE"),
            primary_key=True,
        )
    )
    original_id: int = Field(
        sa_column=Column(
            Integer,
            ForeignKey("picture.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        )
    )
    # The people spec the result was drawn with (the skin_detail plugin's ``people``: each person's set, strengths,
    # hidden layers and body freckles), so the Edit tab shows the result's own skin detail. NULL for a result made before it was kept.
    people_json: Optional[str] = Field(sa_column=Column(Text, nullable=True))


__all__ = ["SkinDetailRender"]
