from datetime import datetime, timezone

from sqlalchemy import Column, ForeignKey, Index, bindparam, text
from sqlmodel import (
    CheckConstraint,
    Field,
    Relationship,
    Session,
    select,
    delete,
    UTCDateTime,
)
from typing import List, Optional

from .picture import Picture
from .library import LibraryScoped


class PictureLikeness(LibraryScoped, table=True):
    """
    Database model for the picture_likeness table.
    Stores likeness scores for each (picture, picture) combination.
    Note, this is NOT face likeness, but overall picture likeness.
    """

    picture_id_a: int = Field(
        sa_column=Column(
            "picture_id_a",
            ForeignKey("picture.id", ondelete="CASCADE"),
            primary_key=True,
            index=True,
        )
    )
    picture_id_b: int = Field(
        sa_column=Column(
            "picture_id_b",
            ForeignKey("picture.id", ondelete="CASCADE"),
            primary_key=True,
            index=True,
        )
    )
    likeness: float = Field(default=None)
    metric: str = Field(default=None)

    # Relationships
    picture_a: Optional["Picture"] = Relationship(
        back_populates="likeness_a",
        sa_relationship_kwargs={"foreign_keys": "[PictureLikeness.picture_id_a]"},
    )
    picture_b: Optional["Picture"] = Relationship(
        back_populates="likeness_b",
        sa_relationship_kwargs={"foreign_keys": "[PictureLikeness.picture_id_b]"},
    )

    # Table-level constraints and indexes
    __table_args__ = (
        # Enforce canonical ordering: a must be < b
        CheckConstraint("picture_id_a < picture_id_b", name="ck_picture_pair_order"),
        # Optional covering index to accelerate range lookups by a
        Index("ix_picture_likeness_a", "picture_id_a"),
        # Optional index by b if you often query by b
        Index("ix_picture_likeness_b", "picture_id_b"),
    )

    @staticmethod
    def canon_pair(pic_id_1: int, pic_id_2: int) -> tuple[int, int]:
        """Return (a, b) ordered pair for given picture IDs."""
        return (pic_id_1, pic_id_2) if pic_id_1 < pic_id_2 else (pic_id_2, pic_id_1)

    @classmethod
    def find(
        cls,
        session,
        picture_id_a: Optional[int] = None,
        picture_id_b: Optional[int] = None,
    ):
        """
        Flexible search:
        - If both picture_id_a and picture_id_b are None: return all entries
        - If only one is present: return all pairs containing that picture as a or b
        - If both are present: return the specific pair or None
        """
        query = select(cls)
        if picture_id_a and picture_id_b:
            # Always order so a < b
            a, b = sorted([picture_id_a, picture_id_b])
            query = query.where((cls.picture_id_a == a) & (cls.picture_id_b == b))
            return session.exec(query).first()
        if picture_id_a:
            query = query.where(
                (cls.picture_id_a == picture_id_a) | (cls.picture_id_b == picture_id_a)
            )
            return session.exec(query).all()
        if picture_id_b:
            query = query.where(
                (cls.picture_id_a == picture_id_b) | (cls.picture_id_b == picture_id_b)
            )
            return session.exec(query).all()
        return session.exec(query).all()

    @classmethod
    def exists(cls, session, picture_id_a: int, picture_id_b: int) -> bool:
        """
        Check if a likeness entry exists for the given picture ID pair.
        """
        a, b = cls.canon_pair(picture_id_a, picture_id_b)
        query = select(cls).where((cls.picture_id_a == a) & (cls.picture_id_b == b))
        result = session.exec(query).first()
        return result is not None

    @classmethod
    def bulk_insert_ignore(cls, session, likeness_results):
        """
        Bulk insert PictureLikeness rows, ignoring duplicates (SQLite only).
        likeness_results: list of PictureLikeness objects or dicts.

        A pair naming a picture that no longer exists is skipped. The pairs
        come from candidates read when the sweep started, and ``OR IGNORE``
        does not cover a foreign key failure: one such pair would fail the
        whole insert.
        """
        if not likeness_results:
            return
        # Prepare rows as dicts
        rows = [
            {
                "picture_id_a": r.picture_id_a
                if hasattr(r, "picture_id_a")
                else r["picture_id_a"],
                "picture_id_b": r.picture_id_b
                if hasattr(r, "picture_id_b")
                else r["picture_id_b"],
                "likeness": r.likeness if hasattr(r, "likeness") else r["likeness"],
                "metric": r.metric if hasattr(r, "metric") else r["metric"],
            }
            for r in likeness_results
        ]
        session.exec(
            text("""
                INSERT OR IGNORE INTO picturelikeness (picture_id_a, picture_id_b, likeness, metric)
                SELECT :picture_id_a, :picture_id_b, :likeness, :metric
                WHERE EXISTS (SELECT 1 FROM picture WHERE id = :picture_id_a)
                AND EXISTS (SELECT 1 FROM picture WHERE id = :picture_id_b)
            """),
            params=rows,
        )

    @classmethod
    def bulk_prune_below_top_k(
        cls, session: Session, picture_ids: List[int], top_k: int
    ) -> None:
        """Prune top-k for all given ``picture_id_a`` values in a single SQL pass.

        Replaces the per-picture loop with one CTE DELETE that processes all
        picture_ids atomically, eliminating up to 256 separate write-queue
        round-trips per task cycle.
        """
        if not picture_ids:
            return
        # Ensure picture_ids is a list for consistent behavior with expanding parameter
        picture_ids = list(picture_ids)
        session.exec(
            text("""
                WITH ranked AS (
                    SELECT
                        picture_id_a,
                        picture_id_b,
                        ROW_NUMBER() OVER (
                            PARTITION BY picture_id_a
                            ORDER BY likeness DESC, picture_id_b ASC
                        ) AS rn
                    FROM picturelikeness
                    WHERE picture_id_a IN :picture_ids
                )
                DELETE FROM picturelikeness
                WHERE rowid IN (
                    SELECT p.rowid
                    FROM picturelikeness p
                    JOIN ranked r
                        ON r.picture_id_a = p.picture_id_a
                        AND r.picture_id_b = p.picture_id_b
                    WHERE r.rn > :top_k
                )
            """).bindparams(
                bindparam("picture_ids", expanding=True),
                bindparam("top_k"),
            ),
            params={"picture_ids": picture_ids, "top_k": top_k},
        )


class PictureLikenessQueue(LibraryScoped, table=True):
    """
    Queue for pictures that need likeness pair recalculation.
    """

    picture_id: int = Field(
        sa_column=Column(
            "picture_id",
            ForeignKey("picture.id", ondelete="CASCADE"),
            primary_key=True,
            index=True,
        )
    )
    queued_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc), index=True
    )

    __table_args__ = (Index("ix_picture_likeness_queue_queued_at", "queued_at"),)

    @classmethod
    def enqueue(cls, session: Session, picture_ids: List[int]) -> None:
        """Queue pictures for likeness pairs, skipping ids whose picture no
        longer exists (a caller's ids can predate a delete for good, and a
        foreign key failure would fail the whole insert). A picture already
        queued gets the new time, so the batch it is in does not dequeue it."""
        if not picture_ids:
            return
        rows = [
            {"picture_id": int(pid), "queued_at": datetime.now(timezone.utc)}
            for pid in picture_ids
            if pid is not None
        ]
        if not rows:
            return
        session.exec(
            text(
                """
                INSERT INTO picturelikenessqueue (picture_id, queued_at)
                SELECT :picture_id, :queued_at
                WHERE EXISTS (SELECT 1 FROM picture WHERE id = :picture_id)
                ON CONFLICT (picture_id) DO UPDATE SET queued_at = excluded.queued_at
                """
            ).bindparams(bindparam("queued_at", type_=UTCDateTime())),
            params=rows,
        )

    @classmethod
    def dequeue(
        cls, session: Session, picture_ids: List[int], queued_until: datetime
    ) -> None:
        """Take pictures off the queue, except one queued after ``queued_until``."""
        if not picture_ids:
            return
        ids = [int(pid) for pid in picture_ids if pid is not None]
        if not ids:
            return
        session.exec(
            delete(cls)
            .where(cls.picture_id.in_(ids))
            .where(cls.queued_at <= queued_until)
        )


class PictureLikenessFrontier(LibraryScoped, table=True):
    """
    Database model for the picture_likeness_frontier table.
    Stores the current frontier of picture pairs to compute likeness for.
    """

    picture_id_a: int = Field(
        sa_column=Column(
            "picture_id_a",
            ForeignKey("picture.id", ondelete="CASCADE"),
            primary_key=True,
        ),
    )
    j_max: int = Field(default=None)

    __table_args__ = (
        CheckConstraint("j_max >= picture_id_a", name="ck_frontier_order"),
        Index("ix_picture_frontier_a", "picture_id_a"),
    )

    @classmethod
    def ensure_all(cls, session: Session) -> None:
        """
        Ensure every Picture has a frontier row.
        ORM variant: loads missing ids then bulk-adds.
        For very large N, a single INSERT...SELECT raw SQL is faster,
        but at your scale ORM is fine.
        """
        # Get all picture ids
        picture_ids = [
            row.id for row in session.exec(select(Picture).order_by(Picture.id))
        ]
        # Existing frontier ids
        existing = set(session.exec(select(PictureLikenessFrontier.picture_id_a)))
        # Compute missing
        missing = [pid for pid in picture_ids if pid not in existing]
        if not missing:
            return
        # Create frontier rows with j_max = picture_id_a
        for pid in missing:
            session.add(PictureLikenessFrontier(picture_id_a=pid, j_max=pid))
        session.commit()

    @classmethod
    def max_picture_id(cls, session: Session) -> int:
        res = session.exec(
            select(Picture.id).order_by(Picture.id.desc()).limit(1)
        ).first()
        return int(res) if res is not None else 0

    @classmethod
    def update(cls, session: Session, a: int, new_jmax: int) -> None:
        pf = session.get(PictureLikenessFrontier, a)
        if pf is None:
            # Create if missing, respecting invariant j_max >= a
            session.add(PictureLikenessFrontier(picture_id_a=a, j_max=max(a, new_jmax)))
        else:
            pf.j_max = max(a, new_jmax)
            session.add(pf)
        session.commit()
