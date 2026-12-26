import secrets
from datetime import datetime, timezone
from typing import Optional, TYPE_CHECKING

from sqlalchemy import Boolean, Column, ForeignKey
from sqlmodel import SQLModel, Field, Integer, Relationship, UTCDateTime

if TYPE_CHECKING:
    from .user import User

# Bytes of randomness behind a token's ``public_id``. 16 bytes rendered as 32
# lowercase hex characters, which is exactly what the backfill in migration
# 0090 produces with ``lower(hex(randomblob(16)))`` - the two must agree, so a
# row minted by the application and a row minted by the migration are
# indistinguishable in shape.
PUBLIC_ID_BYTES = 16


def new_token_public_id() -> str:
    """Return a fresh, opaque public identifier for a token.

    128 bits of randomness as lowercase hex. Unlike the integer primary key
    this value is **never reused**, in this database or any other: SQLite hands
    out the lowest free ``INTEGER PRIMARY KEY``, so a deleted token's id is
    given to the next token created, and anything still holding that id then
    names a *different* token. A random public id has no such successor, so a
    stale reference either resolves to the same token or resolves to nothing.

    Not a secret and not a credential: it identifies a token row, it does not
    authenticate one. The secret is the token value itself, of which only a
    bcrypt hash is stored (``token_hash``).
    """
    return secrets.token_hex(PUBLIC_ID_BYTES)


class UserToken(SQLModel, table=True):
    """
    SQLModel for API tokens associated with a user.
    """

    id: int = Field(default=None, primary_key=True)
    # Stable, opaque, never-reused identity for this token; see
    # ``new_token_public_id``. Used by anything that can outlive the row - in
    # particular the in-memory session-to-token maps in ``AuthService``, where
    # a recycled integer id would let a surviving session come to name a token
    # it was never issued for. Nullable in the schema because SQLite cannot add
    # a NOT NULL column to a populated table without rebuilding it (0090 adds
    # the column, backfills every row, then adds the unique index); every row
    # written by the application gets a value from the default factory.
    public_id: Optional[str] = Field(
        default_factory=new_token_public_id, index=True, unique=True
    )
    user_id: int = Field(
        sa_column=Column(Integer, ForeignKey("user.id", ondelete="CASCADE"), index=True)
    )
    # The library this token grants access to. A token belongs to exactly one
    # unless the owner has said otherwise (``all_libraries`` below): an unpinned
    # token changes what it grants the moment the owner switches library, so a
    # share link would start serving different pictures and an automation would
    # silently write into the wrong place.
    #
    # Declared Optional because this model maps to two tables. In the hub
    # (``pixlstash/hub/schema.py``) the column is NOT NULL and is the live
    # binding; in the vault's legacy ``usertoken`` table it is nullable and
    # unused, that table being abandoned once identity moves to the hub. A hub
    # write that leaves it None is rejected by the database rather than silently
    # producing an unpinned token.
    library_uuid: Optional[str] = Field(default=None, index=True)
    token_hash: str = Field(index=True)
    token_prefix: Optional[str] = Field(default=None, index=True)
    description: Optional[str] = Field(default=None)
    scope: str = Field(default="ALL")
    resource_type: Optional[str] = Field(default=None)
    resource_id: Optional[int] = Field(default=None)
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc),
        sa_column=Column(UTCDateTime(), nullable=False),
    )
    last_used_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(UTCDateTime(), nullable=True),
    )
    expires_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(UTCDateTime(), nullable=True),
    )
    include_attachments: bool = Field(default=False)
    watermark: bool = Field(default=True)
    # Whether a picture leaves through this token without its metadata: EXIF
    # (camera, GPS), XMP and the ComfyUI / A1111 generation text (#3143). Only
    # a READ token is ever served this way. A server default of 0, as the hub's
    # column has, because every token made before the option keeps sending
    # what it always sent; a new share link is made with it on.
    strip_metadata: bool = Field(
        default=False,
        sa_column=Column(Boolean, nullable=False, server_default="0"),
    )
    # The one client address this token is good from, or None for any. The
    # ComfyUI link token is minted ``"pending"`` and bound to the address its
    # first (round-trip check) request came from; see ``AuthService``.
    bound_address: Optional[str] = Field(default=None)
    # The owner's opt-out from the library pin (#1787): the token works in
    # whichever library is active. Only ever honoured on a token with no
    # ``resource_type`` (a share link names ids that mean something else in the
    # next library) and, unless it is a ComfyUI-scope key, no
    # ``bound_address``; only set through ``AuthService.set_token_libraries``.
    # ``library_uuid`` keeps the library it was minted in; see
    # ``auth.token_covers_library``, the one place the two are read together.
    #
    # A server default, as the hub's own column has: this model also creates
    # the vault's legacy ``usertoken`` table, and a row written without the
    # column (an old vault's, or a snapshot's) is a pinned token, not an error.
    all_libraries: bool = Field(
        default=False,
        sa_column=Column(Boolean, nullable=False, server_default="0"),
    )

    user: Optional["User"] = Relationship(
        back_populates="tokens",
        sa_relationship_kwargs={"passive_deletes": True},
    )
