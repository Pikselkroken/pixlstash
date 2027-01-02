"""Regression tests for the stack position-0 leader invariant.

The grid selects each stack's leader purely in SQL with
``deleted = 0 AND (stack_id IS NULL OR stack_position = 0)``. For that to be
correct, every stack must always have a *non-deleted* member at
``stack_position == 0``. These tests pin that invariant for the shared
``normalize_stack_positions`` helper and the write paths that rely on it.
"""

from sqlalchemy import event
from sqlalchemy.pool import NullPool
from sqlmodel import SQLModel, Session, create_engine, select

from pixlstash.db_models import Picture, PictureStack
from pixlstash.stacking import (
    normalize_stack_positions,
    place_at_stack_front,
)
from pixlstash.vault import Vault


def _engine(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'stack-invariant.db'}",
        echo=False,
        poolclass=NullPool,
    )

    @event.listens_for(engine, "connect")
    def _enable_fk(dbapi_connection, _record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    SQLModel.metadata.create_all(engine)
    return engine


def _new_stack(session):
    stack = PictureStack(name="s")
    session.add(stack)
    session.commit()
    session.refresh(stack)
    return stack.id


def _add_picture(session, stack_id, position, *, deleted=False):
    pic = Picture(
        file_path=f"p{position}.jpg",
        stack_id=stack_id,
        stack_position=position,
        deleted=deleted,
    )
    session.add(pic)
    session.commit()
    session.refresh(pic)
    return pic


def _positions(session, stack_id):
    """Return ``{picture_id: (stack_position, deleted)}`` for a stack."""
    pics = session.exec(select(Picture).where(Picture.stack_id == stack_id)).all()
    return {p.id: (p.stack_position, p.deleted) for p in pics}


def test_normalize_fixes_all_null_positions(tmp_path):
    with Session(_engine(tmp_path)) as session:
        stack_id = _new_stack(session)
        for _ in range(3):
            _add_picture(session, stack_id, None)

        normalize_stack_positions(session, stack_id)
        session.commit()

        positions = sorted(p for p, _ in _positions(session, stack_id).values())
        assert positions == [0, 1, 2]


def test_normalize_fixes_nonzero_minimum_preserving_order(tmp_path):
    with Session(_engine(tmp_path)) as session:
        stack_id = _new_stack(session)
        a = _add_picture(session, stack_id, 3)
        b = _add_picture(session, stack_id, 7)
        c = _add_picture(session, stack_id, 9)

        normalize_stack_positions(session, stack_id)
        session.commit()

        pos = {pid: p for pid, (p, _) in _positions(session, stack_id).items()}
        # Lowest position is now 0, relative order (a<b<c) preserved.
        assert pos[a.id] == 0
        assert pos[b.id] == 1
        assert pos[c.id] == 2


def test_normalize_promotes_live_member_over_deleted_leader(tmp_path):
    with Session(_engine(tmp_path)) as session:
        stack_id = _new_stack(session)
        leader = _add_picture(session, stack_id, 0, deleted=True)
        live_b = _add_picture(session, stack_id, 1)
        live_c = _add_picture(session, stack_id, 2)

        normalize_stack_positions(session, stack_id)
        session.commit()

        info = _positions(session, stack_id)
        # The position-0 member must be a live (non-deleted) picture.
        leaders_at_zero = [pid for pid, (p, deleted) in info.items() if p == 0]
        assert leaders_at_zero == [live_b.id]
        assert info[live_b.id] == (0, False)
        assert info[live_c.id] == (1, False)
        # The soft-deleted former leader is pushed to the back.
        assert info[leader.id] == (2, True)


def test_place_at_stack_front_leads_with_the_new_pictures_in_order(tmp_path):
    with Session(_engine(tmp_path)) as session:
        stack_id = _new_stack(session)
        # Pathological pre-existing state: a member with a NULL position, and
        # a deleted one at the front.
        scrapped = _add_picture(session, stack_id, 0, deleted=True)
        kept = _add_picture(session, stack_id, 5)
        loose = _add_picture(session, stack_id, None)
        first = Picture(file_path="first.jpg")
        second = Picture(file_path="second.jpg")
        session.add_all([first, second])
        session.commit()

        place_at_stack_front(session, stack_id, [first.id, second.id])
        session.commit()

        info = _positions(session, stack_id)
        assert info[first.id] == (0, False)
        assert info[second.id] == (1, False)
        assert info[kept.id] == (2, False)
        assert info[loose.id] == (3, False)
        assert info[scrapped.id] == (4, True)


def test_place_at_stack_front_leaves_the_stack_a_picture_came_from_a_cover(tmp_path):
    with Session(_engine(tmp_path)) as session:
        target = _new_stack(session)
        source = _add_picture(session, target, 0)
        old = _new_stack(session)
        moved = _add_picture(session, old, 0)
        second = _add_picture(session, old, 1)
        third = _add_picture(session, old, 2)
        emptied = _new_stack(session)
        alone = _add_picture(session, emptied, 0)

        place_at_stack_front(session, target, [moved.id, alone.id])
        session.commit()

        assert _positions(session, target) == {
            moved.id: (0, False),
            alone.id: (1, False),
            source.id: (2, False),
        }
        assert _positions(session, old) == {
            second.id: (0, False),
            third.id: (1, False),
        }
        assert session.get(PictureStack, emptied) is None


def test_opening_a_library_brings_back_a_stack_without_a_cover(tmp_path):
    """An older version left stacks without a live member at position 0. Such a
    stack gets one from the member next in line; every other stack keeps its
    positions, gaps included. A picture that got a new position gets a new
    metadata hash, which covers the position; the others keep theirs."""
    # picture id: (stack, position, deleted) before, and the position after
    pictures = {
        1: ((1, 2, False), 1),
        2: ((1, 1, False), 0),
        3: ((1, 0, True), 3),
        4: ((1, None, False), 2),
        5: ((2, None, False), 0),
        6: ((3, 0, False), 0),
        7: ((3, 5, False), 5),
        8: ((4, 3, True), 3),
        9: ((None, 4, False), 4),
        10: ((1, 4, True), 4),
    }

    def hide(session):
        session.add_all(PictureStack(id=stack_id) for stack_id in (1, 2, 3, 4))
        session.flush()
        for picture_id, ((stack_id, position, deleted), _) in pictures.items():
            session.add(
                Picture(
                    id=picture_id,
                    file_path=f"{picture_id}.png",
                    stack_id=stack_id,
                    stack_position=position,
                    deleted=deleted,
                )
            )
        session.commit()

    def read(session):
        return {
            row.id: (row.stack_position, row.metadata_hash)
            for row in session.exec(
                select(Picture.id, Picture.stack_position, Picture.metadata_hash)
            )
        }

    def open_library():
        return Vault(image_root=str(tmp_path), disable_background_workers=True)

    with open_library() as vault:
        vault.db.run_task(hide)
        before = vault.db.run_task(read)
    with open_library() as vault:
        after = vault.db.run_task(read)

    assert {picture_id: position for picture_id, (position, _) in after.items()} == {
        picture_id: want for picture_id, (_, want) in pictures.items()
    }
    assert None not in {metadata_hash for _, metadata_hash in before.values()}
    assert {
        picture_id
        for picture_id in after
        if after[picture_id][1] != before[picture_id][1]
    } == {picture_id for picture_id, (old, want) in pictures.items() if old[1] != want}
