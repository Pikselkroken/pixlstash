"""A person's skin-detail layers and sets (the skin-detail feature).

A **layer** is a saved thing: what is drawn (its freckle map, its moles or its blemishes), with the core's drawing
rule and dials stored in ``layer_json`` (see ``pixlstash/skin_detail/apply.py``). A freckle layer's map is a file
under the vault, named by ``map_file``; the file holds the CIELAB arrays, the sha256 is in ``layer_json``.

A **set** is a saved thing too: a name, a colour, and an ordered list of layer references, each with a strength.
A layer can be in several sets. The order of a set's layers is display order only: drawing is order-free.

A picture that skin detail was drawn on keeps which layers are on it (``skin_detail_applied``), so a later run
leaves those layers out unless the user asks to draw them again.

Every row belongs to one person (``character_id``), and a set's layer must belong to the same person. That is
checked in the routes, which return 404 or 422 for anything else.
"""

from datetime import datetime, timezone
from typing import Optional

from sqlmodel import Column, Field, ForeignKey, Integer, Text

from .library import LibraryScoped


def _now() -> datetime:
    return datetime.now(timezone.utc)


class SkinDetailLayer(LibraryScoped, table=True):
    """One saved layer of a person's skin detail."""

    __tablename__ = "skin_detail_layer"

    id: int = Field(default=None, primary_key=True)
    character_id: int = Field(
        sa_column=Column(
            Integer,
            ForeignKey("character.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        )
    )
    name: str = Field(nullable=False)
    kind: str = Field(nullable=False)
    # The core's layer dict (kind, schema, draw, and the kind's own fields), as JSON text.
    layer_json: str = Field(nullable=False)
    # Vault-relative path of a freckle layer's map file; NULL for moles and blemishes.
    map_file: Optional[str] = Field(default=None)
    created_at: datetime = Field(default_factory=_now, nullable=False)
    updated_at: datetime = Field(default_factory=_now, nullable=False)


class SkinDetailSet(LibraryScoped, table=True):
    """A named stack of a person's layers, with its own colour."""

    __tablename__ = "skin_detail_set"

    id: int = Field(default=None, primary_key=True)
    character_id: int = Field(
        sa_column=Column(
            Integer,
            ForeignKey("character.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        )
    )
    name: str = Field(nullable=False)
    colour: int = Field(default=0, nullable=False)
    created_at: datetime = Field(default_factory=_now, nullable=False)
    updated_at: datetime = Field(default_factory=_now, nullable=False)


class SkinDetailSetLayer(LibraryScoped, table=True):
    """A layer's place in a set, and the strength the set draws it at."""

    __tablename__ = "skin_detail_set_layer"

    set_id: int = Field(
        sa_column=Column(
            Integer,
            ForeignKey("skin_detail_set.id", ondelete="CASCADE"),
            primary_key=True,
        )
    )
    layer_id: int = Field(
        sa_column=Column(
            Integer,
            ForeignKey("skin_detail_layer.id", ondelete="CASCADE"),
            primary_key=True,
            index=True,
        )
    )
    position: int = Field(default=0, nullable=False)
    strength: float = Field(nullable=False)


class SkinDetailApplied(LibraryScoped, table=True):
    """A layer that is already drawn on a picture.

    Written when a skin-detail run makes the picture, and copied to a new picture filtered or edited from it
    (``import_derived_outputs(keep_skin_detail=True)``: any image plugin, an Open-with edit copy), since the
    marks are in its pixels too. A generated picture (a character sheet, a location shot) starts with none.
    """

    __tablename__ = "skin_detail_applied"

    picture_id: int = Field(
        sa_column=Column(
            Integer,
            ForeignKey("picture.id", ondelete="CASCADE"),
            primary_key=True,
        )
    )
    layer_id: int = Field(
        sa_column=Column(
            Integer,
            ForeignKey("skin_detail_layer.id", ondelete="CASCADE"),
            primary_key=True,
            index=True,
        )
    )


class SkinDetailPaint(LibraryScoped, table=True):
    """The body freckles of one person on one picture: an area marked with the Mark where tools, filled with
    freckles in the look of one of the person's freckle layers.

    They belong to this picture only: the area is in its pixels, and no other picture of the person draws them.
    ``selection_json`` is the Mark where document (``services/edit_selection.py``); see
    ``pixlstash/skin_detail/paint.py``. A deleted layer leaves the area with ``layer_id`` NULL.
    """

    __tablename__ = "skin_detail_paint"

    picture_id: int = Field(
        sa_column=Column(
            Integer,
            ForeignKey("picture.id", ondelete="CASCADE"),
            primary_key=True,
        )
    )
    character_id: int = Field(
        sa_column=Column(
            Integer,
            ForeignKey("character.id", ondelete="CASCADE"),
            primary_key=True,
            index=True,
        )
    )
    layer_id: Optional[int] = Field(
        sa_column=Column(
            Integer,
            ForeignKey("skin_detail_layer.id", ondelete="SET NULL"),
            nullable=True,
        )
    )
    selection_json: str = Field(sa_column=Column(Text, nullable=False))
    hidden: bool = Field(nullable=False)
    updated_at: datetime = Field(default_factory=_now, nullable=False)


__all__ = [
    "SkinDetailApplied",
    "SkinDetailPaint",
    "SkinDetailLayer",
    "SkinDetailSet",
    "SkinDetailSetLayer",
]
