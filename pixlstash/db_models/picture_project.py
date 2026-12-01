from sqlmodel import Column, Field, ForeignKey, Integer
from .library import LibraryScoped


class PictureProjectMember(LibraryScoped, table=True):
    """Many-to-many membership link between pictures and projects."""

    picture_id: int = Field(
        default=None,
        sa_column=Column(
            Integer,
            ForeignKey("picture.id", ondelete="CASCADE"),
            primary_key=True,
            index=True,
        ),
    )
    project_id: int = Field(
        default=None,
        sa_column=Column(
            Integer,
            ForeignKey("project.id", ondelete="CASCADE"),
            primary_key=True,
            index=True,
        ),
    )
