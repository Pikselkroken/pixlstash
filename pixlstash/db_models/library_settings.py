"""Settings that belong to a library rather than to the person using it.

One row per vault. The hub owns identity and preferences; this owns the handful
of values that are properties of *this* library and would be meaningless, or
actively wrong, applied to another one.

**The test for what belongs here** (multi-library plan §5): would two libraries
sharing this value feel wrong? Then it lives here. Would two *users* sharing it
feel wrong? Then it lives in the hub. Most view preferences fail the first test
and pass the second, which is why this table is deliberately small.

Decided 2026-08-02, after enumerating the candidates: only
``similarity_character`` moves. Hidden tags, the tag filter and the penalised-tag
weights are the user's own working preferences and stay in the hub even though
they name library vocabulary; the owner is the same person in every library and
wants the same defects penalised.
"""

from typing import Optional

from sqlalchemy import Boolean, Column, Integer, String
from sqlmodel import Field
from .library import LibraryScoped


class LibrarySettings(LibraryScoped, table=True):
    """The single settings row for the library this vault is.

    Attributes:
        id: Primary key. There is exactly one row.
        library_uuid: The fingerprint the hub stamps in when it registers this
            library, used to tell "the same library came back" from "a different
            library at the same path" when a detached folder is re-attached. It
            is never referenced by a token and never used to decide access: a
            library folder can arrive from anyone, so a value found here must
            not be able to claim an identity that tokens on this machine already
            carry.
        settings_fingerprint: An opaque, keyed hash of the owner's
            score-affecting settings as they were when this library was last
            opened. Compared on open to answer "did the penalty weights change
            while this library was closed?", which is the one question a dormant
            library cannot otherwise answer, since a weight change only
            invalidates the *active* library's cached scores.

            **It holds no settings, only a hash, and the key is not here.**
            Penalised tags and hidden tags are personal information: they say
            what someone collects and what they hide. A library folder is
            designed to be copied, moved and handed to other people, and a tag
            vocabulary is small and guessable, so even an unsalted hash would be
            recoverable from it by dictionary attack. The hash is therefore keyed
            by a per-library random salt that lives in the hub and never travels
            with the library.
        layout: How this library's own picture root is laid out, in the stored
            form ``utils/library_layout.format_layout`` writes
            (``"project/person,set"``). NULL means the root has no layout, which
            is every existing library: without one nothing is ever placed and
            nothing is ever moved. A property of the library because it
            describes the library's own folder tree.
        layout_unfiled: The folder a picture with nothing to file it by is
            written to under that layout. NULL means the model's default,
            ``Unassigned``. Kept out of ``layout`` on purpose - it is a name the
            owner types, and a free-text name has no business inside a
            separator-bearing format.
        mount_points: The mount points the scan has seen inside the library's
            own picture root, in the form ``ReferenceFolder.mount_points`` has.
            Never the root itself (``"."``): the vault lies in it, so a library
            whose own drive is away is not open. NULL until a scan finds one.
        similarity_character: The character the grid sorts "most like" against.
            A row id **in this vault's** character table, which is exactly why it
            cannot live in the hub: character 7 in one library and character 7 in
            another are different people, so a per-user value silently names the
            wrong person after a switch.
        tag_groups_seeded_version: The version of the default tag-group file this
            library was last seeded from. NULL means never seeded. Seeding runs
            on open when this is NULL or older than the file, and only ever adds
            filings that do not exist yet.
    """

    __tablename__ = "library_settings"

    id: Optional[int] = Field(default=None, primary_key=True)
    library_uuid: Optional[str] = Field(
        default=None, sa_column=Column(String, nullable=True)
    )
    similarity_character: Optional[int] = Field(
        default=None, sa_column=Column(Integer, nullable=True)
    )
    tag_groups_seeded_version: Optional[int] = Field(
        default=None, sa_column=Column(Integer, nullable=True)
    )
    settings_fingerprint: Optional[str] = Field(
        default=None, sa_column=Column(String, nullable=True)
    )
    layout: Optional[str] = Field(default=None, sa_column=Column(String, nullable=True))
    layout_unfiled: Optional[str] = Field(
        default=None, sa_column=Column(String, nullable=True)
    )
    mount_points: Optional[str] = Field(
        default=None, sa_column=Column(String, nullable=True)
    )
    # Caption-file sync for the library's own picture root: the same four
    # fields a ReferenceFolder carries, a toggle and a filename suffix per
    # kind. Off until the owner turns a kind on in Settings or confirms a
    # caption pattern on import.
    sync_tags: bool = Field(
        default=False,
        sa_column=Column(Boolean, nullable=False, server_default="0"),
    )
    sync_descriptions: bool = Field(
        default=False,
        sa_column=Column(Boolean, nullable=False, server_default="0"),
    )
    tags_suffix: Optional[str] = Field(
        default=None, sa_column=Column(String, nullable=True)
    )
    description_suffix: Optional[str] = Field(
        default=None, sa_column=Column(String, nullable=True)
    )
    # A picture that gets its tags from a caption file on import skips the
    # tagger unless this is on. Off keeps a curated caption the whole truth:
    # with tags sync on, whatever the tagger added would be written back into
    # the file.
    tagger_adds_to_captions: bool = Field(
        default=False,
        sa_column=Column(Boolean, nullable=False, server_default="0"),
    )
