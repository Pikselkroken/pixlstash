"""The library a vault row belongs to.

Every library-scoped table carries ``library_id``, naming a row of ``library``.
Which tables those are is decided in :mod:`pixlstash.library_scope`; this module
only holds the column and the table it points at.

**One library per vault, for now.** Until vaults are merged, a vault holds
exactly one library, always ``id = 1``: the ``CHECK`` on ``library.id`` makes
that a database fact, and it is what makes the column's server default of 1
correct rather than a guess. The default is what lets every existing insert,
ORM or raw SQL, keep working unchanged. The merged vault is built fresh from the
models, so the step that lets a second library in drops the ``CHECK`` and the
default together, and from then on an insert has to name its library.
"""

from typing import Optional

from sqlalchemy import CheckConstraint, text
from sqlmodel import Field, SQLModel

SINGLE_LIBRARY_ID = 1


class VaultLibrary(SQLModel, table=True):
    """One library whose rows live in this vault.

    Attributes:
        id: Primary key; what every ``library_id`` names. Always 1 while a vault
            holds one library. The hub's uuid for the library joins it when
            vaults merge; until then ``library_settings`` holds the vault's
            fingerprint and the hub its registry row.
    """

    __tablename__ = "library"
    __table_args__ = (
        CheckConstraint(f"id = {SINGLE_LIBRARY_ID}", name="ck_library_single"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)


class LibraryScoped(SQLModel):
    """Base for a table whose rows belong to one library.

    Attributes:
        library_id: The ``library`` row this row belongs to. Left unset, the
            database fills in the vault's one library. Deliberately no Python
            default: a default would put the attribute in every new instance,
            and ``session.merge`` copies what an instance holds onto the
            stored row, so a merged row lost its library. Not a declared
            foreign key: SQLite cannot add a ``REFERENCES`` column with a
            non-NULL default to an existing table while foreign keys are
            enforced.
    """

    library_id: Optional[int] = Field(
        nullable=False,
        index=True,
        sa_column_kwargs={"server_default": text(str(SINGLE_LIBRARY_ID))},
    )
