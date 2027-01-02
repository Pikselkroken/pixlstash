"""Renders cached under suffixes the picture route no longer reads are removed
once per library, and nothing else is."""

import json
import os

from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from pixlstash.db_models import Picture
from pixlstash.server_config_io import RETIRED_RENDER_SWEEP_KEY
from pixlstash.services.retired_render_sweep import (
    RETIRED_RENDER_SUFFIXES,
    remove_retired_renders,
    sweep_retired_renders_once,
)
from pixlstash.utils.image_processing.image_utils import (
    ORIENTED_CACHE_SUFFIX,
    RENDER_CACHE_SUFFIXES,
    WATERMARK_CACHE_SUFFIX,
)


def _touch(path) -> str:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(b"x")
    return str(path)


def test_only_retired_names_beside_a_library_picture_go(tmp_path):
    root = tmp_path / "library"
    _touch(root / "Mira" / "a.png")
    # Every name after the two the picture route still reads.
    retired = [_touch(root / "Mira" / f"a{s}.png") for s in RENDER_CACHE_SUFFIXES[2:]]
    current = [
        _touch(root / "Mira" / f"a{s}.png")
        for s in (WATERMARK_CACHE_SUFFIX, ORIENTED_CACHE_SUFFIX)
    ]
    # Indexed as a picture by an older scan: its row may carry tags.
    indexed = _touch(root / "Mira" / "b_oriented.png")
    _touch(root / "Mira" / "b.png")
    # A reference-folder picture's neighbours are the owner's files.
    reference = tmp_path / "refs"
    _touch(reference / "c.png")
    owners = _touch(reference / "c_watermarked.png")
    # A stored path that leaves the library reaches nothing outside it, nor
    # does one through a folder in the library that links outside it.
    outside = _touch(tmp_path / "d_oriented.png")
    linked = tmp_path / "linked"
    _touch(linked / "e.png")
    through_link = _touch(linked / "e_oriented.png")
    os.symlink(linked, root / "Link")
    # A row spelled in another case still keeps its file.
    other_case = _touch(root / "Mira" / "f_oriented.png")
    _touch(root / "Mira" / "f.png")
    # Nothing was cached beside a video.
    _touch(root / "Mira" / "g.mp4")
    video = _touch(root / "Mira" / "g_oriented.mp4")

    removed = remove_retired_renders(
        str(root),
        [
            "Mira/a.png",
            "Mira/b.png",
            "Mira/b_oriented.png",
            str(reference / "c.png"),
            "../d.png",
            "Link/e.png",
            "Mira/f.png",
            "Mira/F_Oriented.png",
            "Mira/g.mp4",
            None,
        ],
    )

    assert removed == len(retired)
    assert [p for p in retired if os.path.exists(p)] == []
    kept = [*current, indexed, owners, outside, through_link, other_case, video]
    assert [p for p in kept if not os.path.exists(p)] == []


class _Db:
    def __init__(self, engine):
        self._engine = engine

    def run_immediate_read_task(self, func):
        with Session(self._engine) as session:
            return func(session)


def test_the_sweep_runs_once_per_library_and_records_it(tmp_path):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(Picture(file_path="a.png"))
        session.commit()
    root = tmp_path / "library"
    _touch(root / "a.png")
    config_path = str(tmp_path / "server-config.json")
    config = {"port": 9999}

    def sweep(uuid):
        return sweep_retired_renders_once(
            _Db(engine), str(root), uuid, config, config_path
        )

    first = _touch(root / "a_watermarked-v2.png")
    assert sweep("lib-1") == 1
    assert not os.path.exists(first)
    with open(config_path) as fh:
        assert json.load(fh) == {
            "port": 9999,
            RETIRED_RENDER_SWEEP_KEY: [f"lib-1:{RETIRED_RENDER_SUFFIXES[0]}"],
        }

    # Recorded, so a second open does not walk the library again.
    again = _touch(root / "a_watermarked-v2.png")
    assert sweep("lib-1") == 0
    assert os.path.exists(again)
    # Another library has its own sweep.
    assert sweep("lib-2") == 1
    assert config[RETIRED_RENDER_SWEEP_KEY] == [
        f"lib-1:{RETIRED_RENDER_SUFFIXES[0]}",
        f"lib-2:{RETIRED_RENDER_SUFFIXES[0]}",
    ]


def test_a_library_swept_before_a_name_was_retired_is_swept_again(tmp_path):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(Picture(file_path="a.png"))
        session.commit()
    root = tmp_path / "library"
    _touch(root / "a.png")
    # Swept by a build that did not retire the newest name yet: the plain id
    # an older build writes, and an id with an older newest name.
    config = {RETIRED_RENDER_SWEEP_KEY: ["lib-1", "lib-1:_older", "lib-2"]}
    newest = _touch(root / f"a{RETIRED_RENDER_SUFFIXES[0]}.png")

    removed = sweep_retired_renders_once(
        _Db(engine), str(root), "lib-1", config, str(tmp_path / "config.json")
    )

    assert removed == 1
    assert not os.path.exists(newest)
    assert config[RETIRED_RENDER_SWEEP_KEY] == [
        "lib-2",
        f"lib-1:{RETIRED_RENDER_SUFFIXES[0]}",
    ]
