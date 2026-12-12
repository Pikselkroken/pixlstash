"""Which picture a skin-detail result was drawn from.

A skin-detail Apply makes a new picture. Its row here names the original it was drawn on, so the next Apply,
from the original or from the result, draws on the original again and replaces the result (the earlier result
goes to the Scrapheap). A layer hidden or changed since then is therefore gone from, or changed on, the new
result instead of being drawn over the old marks. See ``services/skin_detail_service.py`` (``original_of``,
``take_over_renders``).
"""

from sqlmodel import Column, Field, ForeignKey, Integer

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


__all__ = ["SkinDetailRender"]
