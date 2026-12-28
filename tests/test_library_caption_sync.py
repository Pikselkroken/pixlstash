"""Caption-file sync for the library's own picture root.

A reference folder has had two-way sidecar sync since the split-caption work;
pictures imported in place got none of it. The same four fields now live on
``LibrarySettings`` and the same code paths serve them: the root scan's
reconcile pass, ``sync_picture_sidecar``'s write-back, and a settings route
that mirrors ``PATCH /reference-folders/{folder_id}``.
"""

import itertools
import json
import os
import tempfile
import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from PIL import Image
from sqlmodel import Session, select

from pixlstash.db_models import Picture, PictureStack, Tag
from pixlstash.db_models.dedup import DedupGroup, DedupGroupMember
from pixlstash.db_models.folder_mapping_commit import (
    STATE_DEFERRED,
    FolderMappingCommit,
)
from pixlstash.db_models.library_settings import LibrarySettings
from pixlstash.db_models.reference_folder import ReferenceFolder
from pixlstash.db_models.tag import (
    TAG_PENDING_SENTINEL,
    TAG_SOURCE_HUMAN,
    TAG_SOURCE_MODEL,
)
from pixlstash.routes import dedup as dedup_routes
from pixlstash.routes import stacks as stack_routes
from pixlstash.routes.pictures import _import as import_routes
from pixlstash.server import Server
from pixlstash.services import dedup_tier_service, folder_structure_commit_service
from pixlstash.services.dedup_tier_service import TierPolicy
from pixlstash.services.folder_structure_commit_service import (
    Assignment,
    apply_local_mapping,
    apply_mapping,
)
from pixlstash.services.library_settings_service import (
    caption_read_plan,
    get_caption_sync,
    seed_caption_suffixes,
)
from pixlstash.services.tag_prediction_service import reset_pictures_tags
from pixlstash.tasks import TaskType
from pixlstash.tasks.base_task import TaskStatus
from pixlstash.tasks.description_task import DescriptionTask
from pixlstash.tasks.reference_folder_scan_task import ReferenceFolderScanTask
from pixlstash.tasks.tag_task import TagTask
from pixlstash.utils.service import caption_utils
from pixlstash.utils.service.caption_utils import (
    sync_picture_sidecar,
    sync_picture_sidecars,
)
from tests.authz_guard import assert_real_route, no_spa_fallback  # noqa: F401
from tests.utils import authz_enforcing, remote_host_ops, wait_for_import_task

API = "/api/v1"
_CAPTIONS = f"{API}/server-config/captions"
_CONFLICTING_FINDERS = (
    TaskType.THUMBNAIL_GENERATION,
    TaskType.REFERENCE_FOLDER_SCAN,
    TaskType.MISSING_FILE_PURGE,
    TaskType.TAGGER,
    TaskType.DESCRIPTION,
)
# Green and blue of the pictures `_captioned` makes: no two are alike.
_shades = itertools.product(range(256), repeat=2)

pytestmark = pytest.mark.usefixtures("no_spa_fallback")


@pytest.fixture(scope="module")
def env():
    with tempfile.TemporaryDirectory() as temp_dir:
        config_path = os.path.join(temp_dir, "server-config.json")
        with open(config_path, "w") as fh:
            json.dump({"port": 8000, "trusted_proxies": ["testclient"]}, fh)
        with Server(config_path) as srv:
            for task_type in _CONFLICTING_FINDERS:
                srv.vault._planner_work_finders.pop(task_type)
            srv.vault._work_planner.detach_finders(_CONFLICTING_FINDERS)

            # The root scan waits for the first import offer to be answered;
            # this module runs scans by hand, so answer it once for all.
            def answer(session: Session):
                session.add(
                    FolderMappingCommit(
                        task_id="answered-by-test",
                        root_path=srv.vault.image_root,
                        mode="local_import",
                        state=STATE_DEFERRED,
                    )
                )
                session.commit()

            srv.vault.db.run_task(answer)
            from starlette.testclient import TestClient

            owner = TestClient(srv.api, raise_server_exceptions=True)
            login = owner.post(
                f"{API}/login",
                json={"username": "owner", "password": "example-owner-password"},
            )
            assert login.status_code == 200, login.text
            yield {"server": srv, "owner": owner}


def _settle(path):
    old = time.time() - 600
    os.utime(path, (old, old))


def _make_image(path, color):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    Image.new("RGB", (8, 8), color=color).save(path, format="PNG")
    _settle(path)


def _write(path, text, *, when=None):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    if when is None:
        _settle(path)
    else:
        os.utime(path, (when, when))


def _run_root_scan(server):
    root = server.vault.image_root
    return ReferenceFolderScanTask(
        database=server.vault.db, folder_id=None, folder_path=root, resolved_path=root
    )._run_task()


def _set_sync(server, **fields):
    def write(session: Session):
        row = session.exec(select(LibrarySettings)).first()
        for name, value in fields.items():
            setattr(row, name, value)
        session.add(row)
        session.commit()

    server.vault.db.run_task(write)


def _picture(server, rel):
    def read(session: Session):
        pic = session.exec(select(Picture).where(Picture.file_path == rel)).first()
        tags = sorted(
            session.exec(select(Tag.tag).where(Tag.picture_id == pic.id)).all()
        )
        return pic.id, pic.description, pic.tags_file, tags

    return server.vault.db.run_immediate_read_task(read)


def _give(server, pic_id, *tags, description=None, source=None):
    def write(session: Session):
        session.exec(Tag.__table__.delete().where(Tag.picture_id == pic_id))
        session.add_all(Tag(picture_id=pic_id, tag=t, source=source) for t in tags)
        if description is not None:
            session.get(Picture, pic_id).description = description
        session.commit()

    server.vault.db.run_task(write)


def test_every_route_this_file_names_is_a_real_route(env):
    assert_real_route(env["server"].api, "GET", _CAPTIONS)
    assert_real_route(env["server"].api, "PATCH", _CAPTIONS)


def test_the_root_scan_reads_and_exports_sidecars_once_sync_is_on(env):
    """Sync off: nothing is read, not even on a picture's first indexing (a
    ComfyUI prompt file is not a caption), nothing is exported, and the
    picture waits for the tagger. Sync on: an
    edited sidecar is read in, a picture with tags and no sidecar gets one
    under the confirmed suffix, and a stray empty file imports nothing."""
    server = env["server"]
    root = server.vault.image_root
    _make_image(os.path.join(root, "sync", "edited.png"), (10, 20, 30))
    _make_image(os.path.join(root, "sync", "exported.png"), (40, 50, 60))
    _make_image(os.path.join(root, "sync", "blank.png"), (1, 1, 1))
    _write(os.path.join(root, "sync", "edited.txt"), "cat, calm")
    _set_sync(server, sync_tags=False, sync_descriptions=False, tags_suffix=None)
    _run_root_scan(server)
    edited_id, _, _, edited_tags = _picture(server, "sync/edited.png")
    exported_id, _, _, _ = _picture(server, "sync/exported.png")
    blank_id, _, _, _ = _picture(server, "sync/blank.png")
    assert edited_tags == [TAG_PENDING_SENTINEL], "sync off reads no caption"

    _give(server, exported_id, "dog", "beach")
    _give(server, blank_id, "kept")
    _write(
        os.path.join(root, "sync", "edited.txt"),
        "cat, calm, sleeping",
        when=time.time() + 5,
    )
    _write(os.path.join(root, "sync", "blank.txt"), "")
    _run_root_scan(server)
    assert _picture(server, "sync/edited.png")[3] == [TAG_PENDING_SENTINEL], "sync off"
    assert not os.path.exists(os.path.join(root, "sync", "exported.txt"))

    _set_sync(server, sync_tags=True, tags_suffix=".txt")
    _run_root_scan(server)
    _, _, edited_file, edited_tags = _picture(server, "sync/edited.png")
    assert edited_tags == ["calm", "cat", "sleeping"], "the on-disk file is read in"
    assert edited_file == os.path.join(root, "sync", "edited.txt")
    with open(os.path.join(root, "sync", "exported.txt"), encoding="utf-8") as fh:
        assert fh.read().strip() == "beach, dog"
    assert not os.path.exists(os.path.join(root, "sync", "exported_tags.txt"))
    assert _picture(server, "sync/blank.png")[3] == ["kept"], (
        "an empty stray file imports nothing"
    )


def test_switching_tags_on_adds_a_files_tags_to_the_pictures_own(env):
    """A picture indexed while tags were off kept its tagger and manual tags.
    The ``.txt`` already beside it was never tracked, so when tags are
    switched on its tags join the picture's own rather than replace them.
    Once tracked, an edit to the file is read in as before."""
    server = env["server"]
    root = server.vault.image_root
    _make_image(os.path.join(root, "merge", "own.png"), (70, 80, 90))
    _write(os.path.join(root, "merge", "own.txt"), "cat, calm")
    _set_sync(server, sync_tags=False, sync_descriptions=False, tags_suffix=None)
    _run_root_scan(server)
    own_id, _, own_file, _ = _picture(server, "merge/own.png")
    assert own_file is None
    _give(server, own_id, "dog", "beach", source=TAG_SOURCE_MODEL)

    _set_sync(server, sync_tags=True, tags_suffix=".txt")
    _run_root_scan(server)
    _, _, own_file, own_tags = _picture(server, "merge/own.png")
    assert own_tags == ["beach", "calm", "cat", "dog"], (
        "the picture's own tags survive and the file's are added"
    )
    sources = server.vault.db.run_immediate_read_task(
        lambda session: dict(
            session.exec(
                select(Tag.tag, Tag.source).where(Tag.picture_id == own_id)
            ).all()
        )
    )
    assert sources == {
        "beach": TAG_SOURCE_MODEL,
        "dog": TAG_SOURCE_MODEL,
        "calm": TAG_SOURCE_HUMAN,
        "cat": TAG_SOURCE_HUMAN,
    }, "the tagger's tags stay the tagger's, the file's count as a person's"
    assert own_file == os.path.join(root, "merge", "own.txt")

    _write(
        os.path.join(root, "merge", "own.txt"), "cat, sleeping", when=time.time() + 5
    )
    _run_root_scan(server)
    assert _picture(server, "merge/own.png")[3] == ["cat", "sleeping"], (
        "a tracked file's edit replaces the tags, as before"
    )


def test_an_edit_in_pixlstash_is_written_beside_the_managed_picture(env):
    """The write-back returned early for any picture without a reference
    folder. A managed picture follows the library's settings, a pending
    description sentinel is never written out, and a file on disk the picture
    never recorded is left for the scan rather than overwritten."""
    server = env["server"]
    root = server.vault.image_root
    _make_image(os.path.join(root, "writeback", "b.png"), (7, 8, 9))
    _make_image(os.path.join(root, "writeback", "c.png"), (7, 8, 10))
    _set_sync(server, sync_tags=False, sync_descriptions=False, tags_suffix=None)
    _run_root_scan(server)
    b_id, _, _, _ = _picture(server, "writeback/b.png")
    c_id, _, _, _ = _picture(server, "writeback/c.png")
    _give(server, b_id, "square", description="A small blue square.")
    _give(server, c_id, "circle", description="__description::joycaption")
    _write(os.path.join(root, "writeback", "c_tags.txt"), "owner's own, unread")

    sync_picture_sidecar(server, b_id)
    assert not os.path.exists(os.path.join(root, "writeback", "b_tags.txt")), "both off"

    _set_sync(
        server,
        sync_tags=True,
        sync_descriptions=True,
        description_suffix="_caption.txt",
    )
    assert [t["tag"] for t in sync_picture_sidecar(server, b_id)] == ["square"]
    with open(os.path.join(root, "writeback", "b_tags.txt"), encoding="utf-8") as fh:
        assert fh.read().strip() == "square"
    with open(os.path.join(root, "writeback", "b_caption.txt"), encoding="utf-8") as fh:
        assert fh.read().strip() == "A small blue square."
    assert _picture(server, "writeback/b.png")[2] == os.path.join(
        root, "writeback", "b_tags.txt"
    )

    sync_picture_sidecar(server, c_id)
    with open(os.path.join(root, "writeback", "c_tags.txt"), encoding="utf-8") as fh:
        assert fh.read() == "owner's own, unread", "an unrecorded file is not replaced"
    assert not os.path.exists(os.path.join(root, "writeback", "c_caption.txt")), (
        "a pending sentinel is not a description"
    )


def test_a_bulk_tag_change_visits_only_the_pictures_that_are_synced(
    env, tmp_path, monkeypatch
):
    """A bulk add or remove queued one writer task per picture to look up its
    caption settings, also with sync off everywhere. A reference picture still
    follows its folder and a managed one the library."""
    server, owner = env["server"], env["owner"]
    db, root = server.vault.db, server.vault.image_root
    off = dict(sync_tags=False, sync_descriptions=False, tags_suffix=None)
    names = ("a", "b")
    for shade, name in enumerate(names):
        _make_image(os.path.join(root, "bulk", f"{name}.png"), (shade, 120, 3))
    _set_sync(server, **off)
    _run_root_scan(server)
    managed = [_picture(server, f"bulk/{name}.png")[0] for name in names]
    _make_image(str(tmp_path / "ref.png"), (9, 120, 3))

    def add_reference_picture(session: Session):
        folder = ReferenceFolder(folder=str(tmp_path), last_scanned=time.time())
        session.add(folder)
        session.flush()
        pic = Picture(
            file_path=str(tmp_path / "ref.png"), reference_folder_id=folder.id
        )
        session.add(pic)
        session.commit()
        return folder.id, pic.id

    folder_id, reference_id = db.run_task(add_reference_picture)

    def set_folder_sync(session: Session, on: bool):
        session.get(ReferenceFolder, folder_id).sync_tags = on
        session.commit()

    def drop(session: Session):
        session.exec(Tag.__table__.delete().where(Tag.picture_id == reference_id))
        session.delete(session.get(Picture, reference_id))
        session.delete(session.get(ReferenceFolder, folder_id))
        session.commit()

    visited = []
    submit_task = db.submit_task

    def record(func, *args, **kwargs):
        if func.__module__ == caption_utils.__name__:
            visited.append(args[0])
        return submit_task(func, *args, **kwargs)

    monkeypatch.setattr(db, "submit_task", record)

    def bulk(action):
        visited.clear()
        resp = owner.post(
            f"{API}/pictures/tags/bulk_{action}",
            json={"picture_ids": [*managed, reference_id], "tag": "square"},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["count"] == 3
        return sorted(visited)

    def written():
        beside = (os.path.join(root, "bulk"), str(tmp_path))
        return [
            sorted(name for name in os.listdir(folder) if name.endswith(".txt"))
            for folder in beside
        ]

    try:
        assert bulk("add") == [] and bulk("remove") == [], "sync is off everywhere"
        assert written() == [[], []]

        db.run_task(set_folder_sync, True)
        assert bulk("add") == [reference_id], "only the folder is synced"
        assert written() == [[], ["ref_tags.txt"]]
        db.run_task(set_folder_sync, False)

        _set_sync(server, sync_tags=True)
        assert bulk("remove") == sorted(managed), "only the library is synced"
        assert bulk("add") == sorted(managed)
        assert written()[0] == ["a_tags.txt", "b_tags.txt"]
    finally:
        _set_sync(server, **off)
        db.run_task(drop)


def test_nothing_is_written_beside_a_stored_path_that_leaves_the_library(env, tmp_path):
    """A managed picture's stored path is the database's word. One that leaves
    the library gets no sidecar written beside it."""
    server = env["server"]
    outside = tmp_path / "outside"
    _make_image(str(outside / "d.png"), (7, 8, 11))
    rel = os.path.relpath(str(outside / "d.png"), server.vault.image_root)

    def add(session: Session):
        pic = Picture(file_path=rel)
        session.add(pic)
        session.commit()
        return pic.id

    pic_id = server.vault.db.run_task(add)

    def drop(session: Session):
        session.exec(Tag.__table__.delete().where(Tag.picture_id == pic_id))
        session.delete(session.get(Picture, pic_id))
        session.commit()

    try:
        _give(server, pic_id, "square", description="A small blue square.")
        _set_sync(server, sync_tags=True, sync_descriptions=True)
        sync_picture_sidecar(server, pic_id)
        assert os.listdir(outside) == ["d.png"]
    finally:
        server.vault.db.run_task(drop)


def test_the_settings_route_reads_patches_and_refuses_bad_suffixes(env, monkeypatch):
    owner = env["owner"]
    server = env["server"]
    _set_sync(
        server,
        sync_tags=False,
        sync_descriptions=False,
        tags_suffix=None,
        description_suffix=None,
    )
    body = owner.get(_CAPTIONS).json()
    assert body["sync_tags"] is False and body["tags_suffix"] is None
    assert body["default_tags_suffix"] == "_tags.txt"

    rescans = []
    monkeypatch.setattr(server.vault, "rescan_library_root", lambda: rescans.append(1))
    saved = owner.patch(
        _CAPTIONS, json={"sync_tags": True, "tags_suffix": " .txt "}
    ).json()
    assert saved["sync_tags"] is True and saved["tags_suffix"] == ".txt"
    assert rescans == [1], "a kind coming on asks for the scan that reads files in"
    assert (
        owner.patch(_CAPTIONS, json={"sync_descriptions": None}).json()["sync_tags"]
        is True
    )
    assert rescans == [1], "no change, no scan"

    assert owner.patch(_CAPTIONS, json={"tags_suffix": "../x"}).status_code == 400
    assert owner.patch(_CAPTIONS, json={"tags_suffix": ".png"}).status_code == 400
    # A suffix for a kind that is off is only latent: stored, checked when the
    # kind comes on, when its field is on screen rather than hidden.
    assert (
        owner.patch(_CAPTIONS, json={"description_suffix": ".TXT"}).status_code == 200
    )
    shared = owner.patch(_CAPTIONS, json={"sync_descriptions": True})
    assert shared.status_code == 400 and "share a suffix" in shared.text
    assert owner.get(_CAPTIONS).json()["sync_descriptions"] is False, (
        "nothing stored on a 400"
    )

    assert body["tagger_adds_to_captions"] is False, "off by default"
    tagger = owner.patch(_CAPTIONS, json={"tagger_adds_to_captions": True})
    assert tagger.status_code == 200 and tagger.json()["tagger_adds_to_captions"]
    assert owner.get(_CAPTIONS).json()["tagger_adds_to_captions"] is True
    assert rescans == [1], "the tagger switch reads no file, so no scan"
    owner.patch(_CAPTIONS, json={"tagger_adds_to_captions": False})


def test_an_import_reads_only_the_caption_kinds_switched_on(env):
    """Every path that brings pictures into the library asks this one plan. A
    kind that is off reads no file at all; on, it reads its confirmed suffix,
    or probes the known conventions while none is confirmed. A picture with
    caption tags keeps the pending-tag sentinel only when the tagger also
    runs on captioned pictures."""
    server = env["server"]
    _set_sync(
        server,
        sync_tags=False,
        sync_descriptions=False,
        tags_suffix=".txt",
        description_suffix=None,
        tagger_adds_to_captions=False,
    )
    plan = caption_read_plan(server.vault.db)
    assert (plan.tags_suffixes, plan.description_suffixes) == ([], [])
    assert not plan.reads_tags and not plan.reads_descriptions
    assert plan.tags_to_write(None) == [TAG_PENDING_SENTINEL]

    _set_sync(server, sync_tags=True, sync_descriptions=True)
    plan = caption_read_plan(server.vault.db)
    assert (plan.tags_suffixes, plan.description_suffixes) == ([".txt"], None)
    assert plan.tags_to_write(["cat"]) == ["cat"], "the caption skips the tagger"

    _set_sync(server, tagger_adds_to_captions=True)
    plan = caption_read_plan(server.vault.db)
    assert plan.tags_to_write(["cat"]) == ["cat", TAG_PENDING_SENTINEL]
    assert plan.tags_to_write([]) == [TAG_PENDING_SENTINEL]
    _set_sync(
        server, sync_tags=False, sync_descriptions=False, tagger_adds_to_captions=False
    )


def test_the_route_is_refused_to_a_remote_owner(env):
    """§16.3 in both directions: a remote owner is refused unless
    allow_remote_host_ops is on; a loopback owner never is."""
    owner = env["owner"]
    server = env["server"]
    remote = {"X-Forwarded-For": "8.8.8.8"}
    with authz_enforcing(server), remote_host_ops(server, False):
        refused = owner.get(_CAPTIONS, headers=remote)
        assert refused.status_code == 403 and "restricted to local" in refused.text
        refused = owner.patch(_CAPTIONS, json={"sync_tags": False}, headers=remote)
        assert refused.status_code == 403 and "restricted to local" in refused.text
        assert owner.get(_CAPTIONS).status_code == 200
    with authz_enforcing(server), remote_host_ops(server, True):
        assert owner.get(_CAPTIONS, headers=remote).status_code == 200


def test_confirming_a_pattern_on_import_turns_that_sync_on(env):
    """The wizard's answer is the opt-in. A suffix already stored wins, a kind
    not confirmed is untouched, a colliding suffix is refused, and a repeat of
    a convention already on asks for no rescan."""
    server = env["server"]
    _set_sync(
        server,
        sync_tags=False,
        sync_descriptions=False,
        tags_suffix=".txt",
        description_suffix=None,
    )
    assert seed_caption_suffixes(server.vault.db, "_tags.txt", None) is True
    stored = get_caption_sync(server.vault.db)
    assert stored["sync_tags"] is True and stored["tags_suffix"] == ".txt"
    assert stored["sync_descriptions"] is False and stored["description_suffix"] is None

    assert seed_caption_suffixes(server.vault.db, None, ".txt") is False, (
        "collides with tags"
    )
    assert get_caption_sync(server.vault.db)["sync_descriptions"] is False
    assert seed_caption_suffixes(server.vault.db, None, "_caption.txt") is True
    assert get_caption_sync(server.vault.db)["description_suffix"] == "_caption.txt"
    assert seed_caption_suffixes(server.vault.db, ".txt", "_caption.txt") is False


def test_a_reference_folder_cannot_be_given_one_suffix_for_both(env):
    owner = env["owner"]
    with tempfile.TemporaryDirectory() as folder:
        made = owner.post(
            f"{API}/reference-folders",
            json={
                "folder": folder,
                "tags_suffix": ".txt",
                "description_suffix": ".txt",
            },
        )
        assert made.status_code == 400 and "share a suffix" in made.text


@contextmanager
def _captioned(server, where, pictures):
    """Pictures in *where* whose caption files PixlStash wrote, with sync on.

    *where* is a folder in the library, or the absolute path of a reference
    folder. *pictures* maps a name to its tags. Yields the folder, the ids by
    name and a scan of that folder.
    """
    db = server.vault.db
    folder = os.path.join(server.vault.image_root, where)
    for name in pictures:
        _make_image(os.path.join(folder, f"{name}.png"), (200, *next(_shades)))
    folder_id = None
    if os.path.isabs(where):

        def add_folder(session: Session):
            row = ReferenceFolder(folder=where, last_scanned=time.time())
            session.add(row)
            session.commit()
            return row.id

        folder_id = db.run_task(add_folder)

    def scan():
        if folder_id is None:
            return _run_root_scan(server)
        return ReferenceFolderScanTask(
            database=db, folder_id=folder_id, folder_path=where, resolved_path=where
        )._run_task()

    def set_sync(on):
        fields = dict(
            sync_tags=on,
            sync_descriptions=on,
            tags_suffix="_tags.txt",
            description_suffix="_caption.txt",
        )
        if folder_id is None:
            return _set_sync(server, **fields)

        def write(session: Session):
            row = session.get(ReferenceFolder, folder_id)
            for name, value in fields.items():
                setattr(row, name, value)
            session.commit()

        return db.run_task(write)

    set_sync(False)
    scan()
    ids = {}
    for name, tags in pictures.items():
        stored = os.path.join(where, f"{name}.png")
        ids[name] = _picture(server, stored)[0]
        _give(server, ids[name], *tags, description="An old text.")
    set_sync(True)
    try:
        for name, tags in pictures.items():
            sync_picture_sidecar(server, ids[name])
            assert _beside(folder, name) == (sorted(tags), "An old text.")
        yield SimpleNamespace(folder=folder, ids=ids, scan=scan, set_sync=set_sync)
    finally:
        set_sync(False)
        if folder_id is not None:

            def drop(session: Session):
                for pic_id in ids.values():
                    session.delete(session.get(Picture, pic_id))
                session.delete(session.get(ReferenceFolder, folder_id))
                session.commit()

            db.run_task(drop)


def _beside(folder, name):
    """What the caption files of picture *name* say: sorted tags, description."""
    with open(os.path.join(folder, f"{name}_tags.txt"), encoding="utf-8") as fh:
        tags = sorted(tag.strip() for tag in fh.read().split(",") if tag.strip())
    with open(os.path.join(folder, f"{name}_caption.txt"), encoding="utf-8") as fh:
        return tags, fh.read().strip()


def _stored(server, pic_id):
    """What the database says of a picture: sorted tags, description."""

    def read(session: Session):
        tags = session.exec(select(Tag.tag).where(Tag.picture_id == pic_id)).all()
        return sorted(tags), session.get(Picture, pic_id).description

    return server.vault.db.run_immediate_read_task(read)


class _Models:
    """Stands in for the tagger and the captioner. Answers by picture name."""

    is_pixlstash_tagger_enabled = False
    tagger_settings = {"active_description_plugin": "florence2"}

    def __init__(self, answers):
        self._answers = {f"{name}.png": answer for name, answer in answers.items()}

    def active_plugin_name(self, engine_override=None):
        return "acme_tagger"

    def active_model_version(self, engine_override=None):
        return "acme_tagger:v1"

    def full_pass_input(self, image, engine_override=None):
        return None

    def pixlstash_tagger_image_size_quality_crop(self):
        return 32

    def whole_face_crop(self):
        return False

    def tag_quality_crops(self, items, **_kwargs):
        return {}

    def tag_images(self, image_paths, **_kwargs):
        return {
            path: list(self._answers[os.path.basename(path)]) for path in image_paths
        }

    def generate_batch(self, pictures, **_kwargs):
        return {
            pic.id: self._answers[os.path.basename(pic.file_path)] for pic in pictures
        }

    def estimate_vram_mb(self, count, plugin_name=None):
        return 0


def _run_model(server, task_class, ids, answers, *, meanwhile=None):
    """Run one tagger or captioner batch and its completion, as the runner does.

    *meanwhile* runs after the answers are saved and before the completion."""

    def read(session: Session):
        rows = [session.get(Picture, ids[name]) for name in answers]
        return [
            SimpleNamespace(
                id=pic.id, file_path=pic.file_path, description=pic.description
            )
            for pic in rows
        ]

    pictures = server.vault.db.run_immediate_read_task(read)
    task = task_class(server.vault.db, _Models(answers), pictures)
    task.run()
    assert task.status == TaskStatus.COMPLETED, task.error
    if meanwhile is not None:
        meanwhile()
    server.vault._on_task_completed(task, None)


def test_an_edit_leaves_the_file_a_model_will_rewrite(env):
    """A retag clears the tags at once and the tagger fills them in later, and
    a new description works the same way. An edit of the other kind in between
    wrote the cleared one out as an empty file. A retag of the face crops
    clears only their tags, so that file lost those. A person who removes the
    last tag still empties the file."""
    server, owner = env["server"], env["owner"]
    pictures = {
        "retag": ["old"],
        "crops": ["face", "old"],
        "recaption": ["old"],
        "bare": ["old"],
    }
    with _captioned(server, "pending", pictures) as made:
        ids = made.ids
        reset_pictures_tags(server.vault, [ids["retag"]])
        edited = owner.patch(
            f"{API}/pictures/{ids['retag']}", json={"description": "A new text."}
        )
        assert edited.status_code == 200, edited.text
        assert _beside(made.folder, "retag") == (["old"], "A new text.")

        _give(server, ids["crops"], "old", TAG_PENDING_SENTINEL)
        edited = owner.patch(
            f"{API}/pictures/{ids['crops']}", json={"description": "A new text."}
        )
        assert edited.status_code == 200, edited.text
        assert _beside(made.folder, "crops") == (["face", "old"], "A new text.")

        server.vault.reset_descriptions([ids["recaption"]])
        edited = owner.post(
            f"{API}/pictures/{ids['recaption']}/tags", json={"tag": "added"}
        )
        assert edited.status_code == 200, edited.text
        assert _beside(made.folder, "recaption") == (
            ["added", "old"],
            "An old text.",
        )

        _give(server, ids["bare"], "old", TAG_PENDING_SENTINEL)
        edited = owner.post(
            f"{API}/pictures/tags/bulk_remove",
            json={"picture_ids": [ids["bare"]], "tag": "old"},
        )
        assert edited.status_code == 200, edited.text
        assert _beside(made.folder, "bare")[0] == []


def test_a_removed_tag_does_not_end_the_wait_for_the_tagger(env):
    """A picture that waits for the tagger, with a tags file changed outside.
    Removing one tag read that file in and dropped the pending mark with it,
    so the tagger never looked at the picture."""
    server, owner = env["server"], env["owner"]
    with _captioned(server, "waiting", {"cat": ["old", "other"]}) as made:
        cat = made.ids["cat"]
        _give(server, cat, "old", "other", TAG_PENDING_SENTINEL)
        _write(
            os.path.join(made.folder, "cat_tags.txt"),
            "old, other, by hand",
            when=time.time() + 5,
        )
        removed = owner.post(
            f"{API}/pictures/tags/bulk_remove",
            json={"picture_ids": [cat], "tag": "old"},
        )
        assert removed.status_code == 200, removed.text
        assert _beside(made.folder, "cat")[0] == ["by hand", "other"]
        assert _stored(server, cat)[0] == [TAG_PENDING_SENTINEL, "by hand", "other"]


@pytest.mark.parametrize("owner_kind", ["library", "reference folder"])
def test_the_taggers_answer_is_written_to_the_tags_file(env, tmp_path, owner_kind):
    """A retag changed the tags and the file kept the old ones. The file is
    written once the tagger has saved, and a scan then changes nothing. Tags
    typed into the file meanwhile are kept beside the tagger's."""
    server = env["server"]
    where = "retag" if owner_kind == "library" else str(tmp_path)
    pictures = {"cat": ["old"], "typed": ["old"], "nothing": ["old"]}
    with _captioned(server, where, pictures) as made:
        ids = made.ids
        reset_pictures_tags(server.vault, list(ids.values()))
        made.scan()
        assert _stored(server, ids["cat"])[0] == [TAG_PENDING_SENTINEL]
        assert _beside(made.folder, "cat")[0] == ["old"], "kept until the answer"

        _write(
            os.path.join(made.folder, "typed_tags.txt"),
            "old, by hand",
            when=time.time() + 5,
        )
        answers = {"cat": ["new"], "typed": ["new"], "nothing": []}
        _run_model(server, TagTask, ids, answers)
        expected = {
            "cat": ["new"],
            "typed": ["by hand", "new", "old"],
            "nothing": [],
        }
        assert {n: _beside(made.folder, n)[0] for n in ids} == expected
        made.scan()
        assert {n: _stored(server, i)[0] for n, i in ids.items()} == expected

        # A second retag between the tagger's save and the file still counts.
        def retag():
            reset_pictures_tags(server.vault, [ids["typed"]])

        retag()
        _write(
            os.path.join(made.folder, "typed_tags.txt"),
            "old, by hand",
            when=time.time() + 10,
        )
        _run_model(server, TagTask, ids, {"typed": ["new"]}, meanwhile=retag)
        assert TAG_PENDING_SENTINEL in _stored(server, ids["typed"])[0]

        made.set_sync(False)
        reset_pictures_tags(server.vault, [ids["cat"]])
        _run_model(server, TagTask, ids, {"cat": ["newer"]})
        assert _stored(server, ids["cat"])[0] == ["newer"]
        assert _beside(made.folder, "cat")[0] == ["new"], "sync is off"


def test_a_retag_that_overtakes_a_file_write_keeps_the_file(env, monkeypatch):
    """The tags were cleared again after a change to them was saved and before
    its files were written, and the files were emptied. They wait for the next
    answer, as after any retag."""
    server = env["server"]
    vault = server.vault
    pictures = {"model": ["old"], "bulk": ["old"], "typed": ["old"]}
    with _captioned(server, "overtaken", pictures) as made:
        ids = made.ids

        def retag(*names):
            reset_pictures_tags(vault, [ids[name] for name in names])

        # The tagger saved its answer.
        retag("model")
        _run_model(
            server,
            TagTask,
            ids,
            {"model": ["new"]},
            meanwhile=lambda: retag("model"),
        )
        assert _stored(server, ids["model"])[0] == [TAG_PENDING_SENTINEL]
        assert _beside(made.folder, "model")[0] == ["old"]

        # A bulk change is being written out, one picture after the other.
        _give(server, ids["bulk"], "old", "added")
        _give(server, ids["typed"], "old", "added")
        typed = os.path.join(made.folder, "typed_tags.txt")
        _write(typed, "old, by hand", when=time.time() + 5)
        read = vault.db.run_immediate_read_task

        def read_then_retag(*args, **kwargs):
            found = read(*args, **kwargs)
            monkeypatch.undo()
            retag("bulk", "typed")
            return found

        monkeypatch.setattr(vault.db, "run_immediate_read_task", read_then_retag)
        sync_picture_sidecars(server, {ids["bulk"]: ["added"], ids["typed"]: ["added"]})
        assert _stored(server, ids["bulk"])[0] == [TAG_PENDING_SENTINEL]
        assert _beside(made.folder, "bulk")[0] == ["old"]
        assert _stored(server, ids["typed"])[0] == [TAG_PENDING_SENTINEL]
        assert _beside(made.folder, "typed")[0] == ["by hand", "old"]

        _run_model(server, TagTask, ids, {name: ["newer"] for name in ids})
        assert {name: _beside(made.folder, name)[0] for name in ids} == {
            "model": ["newer"],
            "bulk": ["newer"],
            "typed": ["by hand", "newer", "old"],
        }


def test_the_captioners_answer_is_written_to_the_description_file(env):
    """The same for a new description, also one asked for in the app, which
    sends null. A file edited meanwhile is left as it is, and the scan reads it
    in. So is the file of a picture the captioner gave no text, also after a tag
    change, until a person clears the description."""
    server, owner = env["server"], env["owner"]
    names = ("cat", "asked", "typed", "nothing")
    with _captioned(server, "recaption", {n: ["kept"] for n in names}) as made:
        ids = made.ids
        server.vault.reset_descriptions([ids[n] for n in names if n != "asked"])
        asked = owner.patch(
            f"{API}/pictures/{ids['asked']}", json={"description": None}
        )
        assert asked.status_code == 200, asked.text
        made.scan()
        assert _stored(server, ids["cat"])[1].startswith("__description::")
        assert _stored(server, ids["asked"])[1] is None
        assert _beside(made.folder, "cat")[1] == "An old text."
        assert _beside(made.folder, "asked")[1] == "An old text."

        _write(
            os.path.join(made.folder, "typed_caption.txt"),
            "Typed by hand.",
            when=time.time() + 5,
        )
        answers = {n: "A new text." for n in names} | {"nothing": ""}
        _run_model(server, DescriptionTask, ids, answers)
        assert {n: _beside(made.folder, n)[1] for n in ids} == {
            "cat": "A new text.",
            "asked": "A new text.",
            "typed": "Typed by hand.",
            "nothing": "An old text.",
        }
        made.scan()
        assert {n: _stored(server, i)[1] for n, i in ids.items()} == {
            "cat": "A new text.",
            "asked": "A new text.",
            "typed": "Typed by hand.",
            "nothing": "",
        }

        nothing = f"{API}/pictures/{ids['nothing']}"
        added = owner.post(f"{nothing}/tags", json={"tag": "added"})
        assert added.status_code == 200, added.text
        assert _beside(made.folder, "nothing") == (["added", "kept"], "An old text.")
        cleared = owner.patch(nothing, json={"description": ""})
        assert cleared.status_code == 200, cleared.text
        assert _beside(made.folder, "nothing") == (["added", "kept"], "")


_STACK_ROUTES = (
    "/dedup/verdicts/stack",
    "/dedup/verdicts/batch",
    "/dedup/auto-stack",
    "/stacks/keep-cover-only",
)


def _stackable(server, route, ids):
    """Make pictures *ids* ready for *route* to stack. Returns the request body."""
    db = server.vault.db

    def pair_up(session: Session):
        stack = None
        if route.startswith("/stacks"):
            stack = PictureStack(name=None)
            session.add(stack)
            session.flush()
        for position, pic_id in enumerate(ids.values()):
            pic = session.get(Picture, pic_id)
            pic.pixel_sha, pic.size_bytes = f"same-pixels-{min(ids.values())}", 80
            if stack is not None:
                pic.stack_id, pic.stack_position = stack.id, position
        session.commit()
        return stack and stack.id

    stack_id = db.run_task(pair_up)
    if stack_id is not None:
        return {"stack_ids": [stack_id]}
    db.run_task(dedup_tier_service.run_scan_now_in_session, TierPolicy(), None)
    signature = db.run_immediate_read_task(
        lambda session: session.exec(
            select(DedupGroup.signature)
            .join(DedupGroupMember, DedupGroupMember.group_id == DedupGroup.id)
            .where(DedupGroupMember.picture_id == min(ids.values()))
        ).one()
    )
    return {
        "/dedup/verdicts/stack": {"signature": signature},
        "/dedup/verdicts/batch": {
            "actions": [{"verdict": "stacked", "signature": signature}]
        },
        "/dedup/auto-stack": {"dry_run": False},
    }[route]


def _import_again(owner, folder, name, tags):
    """Import a copy of picture *name* with a caption file that says *tags*."""
    with open(os.path.join(folder, f"{name}.png"), "rb") as fh:
        image = fh.read()
    sent = owner.post(
        f"{API}/pictures/import",
        files=[
            ("file", ("again.png", image, "image/png")),
            ("file", ("again_tags.txt", tags.encode(), "text/plain")),
        ],
    )
    assert sent.status_code == 200, sent.text
    status = wait_for_import_task(owner, sent.json()["task_id"])
    assert status["status"] == "completed" and status["duplicate_count"] == 1


def _tag_by_folder(server, ids, root):
    """Turn the name of the folder "mapped" under *root* into a tag."""
    folder_tag = [Assignment(relative_path="mapped", kind="tag")]
    folder_id = server.vault.db.run_immediate_read_task(
        lambda session: session.get(Picture, min(ids.values())).reference_folder_id
    )
    if folder_id is None:
        apply_local_mapping(server, list(ids.values()), folder_tag, root)
    else:
        apply_mapping(server, folder_id, folder_tag, root)


@pytest.mark.parametrize("route", _STACK_ROUTES)
def test_the_tags_a_stack_shares_are_written_to_each_members_file(env, route):
    """Stacking gives every member the tags of the others, and no member's
    file got them. A tag typed into one member's file is kept, and that member
    goes on waiting for the tagger."""
    server, owner = env["server"], env["owner"]
    where = route.strip("/").replace("/", "-")
    pictures = {"one": ["one"], "two": ["two"], "typed": ["three"]}
    with _captioned(server, where, pictures) as made:
        ids = made.ids
        body = _stackable(server, route, ids)
        _give(server, ids["typed"], "three", TAG_PENDING_SENTINEL)
        _write(
            os.path.join(made.folder, "typed_tags.txt"),
            "three, by hand",
            when=time.time() + 5,
        )

        done = owner.post(f"{API}{route}", json=body)
        assert done.status_code == 200, done.text
        assert "gained_tags" not in done.text, "for the caption files only"
        shared = ["one", "three", "two"]
        expected = {
            "one": shared,
            "two": shared,
            "typed": sorted([*shared, "by hand"]),
        }
        assert {n: _beside(made.folder, n)[0] for n in ids} == expected
        expected["typed"] = [TAG_PENDING_SENTINEL, *expected["typed"]]
        assert {n: _stored(server, i)[0] for n, i in ids.items()} == expected


def test_caption_tags_imported_onto_a_known_picture_reach_its_file(env):
    """An import with a caption file for a picture the library already has
    replaces that picture's tags. Its own file kept the old ones. A tag typed
    into that file is kept, and the replaced tag does not come back from it.
    With "the tagger adds to captions" on, the picture still gets the tagger."""
    server, owner = env["server"], env["owner"]
    with _captioned(server, "known", {"cat": ["old"]}) as made:
        _write(
            os.path.join(made.folder, "cat_tags.txt"),
            "old, by hand",
            when=time.time() + 5,
        )
        _set_sync(server, tagger_adds_to_captions=True)
        try:
            _import_again(owner, made.folder, "cat", "new, other")
        finally:
            _set_sync(server, tagger_adds_to_captions=False)
        expected = ["by hand", "new", "other"]
        assert _beside(made.folder, "cat")[0] == expected
        assert _stored(server, made.ids["cat"])[0] == [TAG_PENDING_SENTINEL, *expected]


@pytest.mark.parametrize("owner_kind", ["library", "reference folder"])
def test_a_folder_name_taken_as_a_tag_is_written_to_the_file(env, tmp_path, owner_kind):
    """The import can turn a folder's name into a tag. A picture that already
    had a caption file kept it without that tag. One that waits for the tagger
    goes on waiting, also when its file was changed outside."""
    server = env["server"]
    in_library = owner_kind == "library"
    root = server.vault.image_root if in_library else str(tmp_path)
    where = "mapped" if in_library else os.path.join(root, "mapped")
    with _captioned(server, where, {"cat": ["own"], "typed": ["own"]}) as made:
        ids = made.ids
        _give(server, ids["typed"], "own", TAG_PENDING_SENTINEL)
        _write(
            os.path.join(made.folder, "typed_tags.txt"),
            "own, by hand",
            when=time.time() + 5,
        )
        _tag_by_folder(server, ids, root)
        expected = {"cat": ["mapped", "own"], "typed": ["by hand", "mapped", "own"]}
        assert {n: _beside(made.folder, n)[0] for n in ids} == expected
        expected["typed"] = [TAG_PENDING_SENTINEL, *expected["typed"]]
        assert {n: _stored(server, i)[0] for n, i in ids.items()} == expected


@pytest.mark.parametrize(
    "change", [*_STACK_ROUTES, "import", "folder of the library", "reference folder"]
)
def test_a_retag_right_after_a_change_keeps_the_files(
    env, tmp_path, monkeypatch, change
):
    """A stack, an import and a folder's name as a tag are saved first, and the
    files are written after that. A retag in between cleared all tags but those
    a person added, and the files lost the cleared ones. They wait for the
    tagger, as after any retag."""
    server, owner = env["server"], env["owner"]
    writer = {
        "/stacks/keep-cover-only": stack_routes,
        "import": import_routes,
        "folder of the library": folder_structure_commit_service,
        "reference folder": folder_structure_commit_service,
    }.get(change, dedup_routes)
    base = tmp_path if change == "reference folder" else change.strip("/")
    retagged = []

    def retag_first(files_of, edited_tags, **kwargs):
        retagged.extend(reset_pictures_tags(server.vault, list(edited_tags)))
        sync_picture_sidecars(files_of, edited_tags, **kwargs)

    where = os.path.join(base, "mapped")
    with _captioned(server, where, {"one": ["one"], "two": ["two"]}) as made:
        ids = made.ids
        monkeypatch.setattr(writer, "sync_picture_sidecars", retag_first)
        by_a_person = []
        if change in _STACK_ROUTES:
            body = _stackable(server, change, ids)
            done = owner.post(f"{API}{change}", json=body)
            assert done.status_code == 200, done.text
        elif change == "import":
            by_a_person = ["new", "other"]
            _import_again(owner, made.folder, "one", ", ".join(by_a_person))
        else:
            by_a_person = ["mapped"]
            _tag_by_folder(server, ids, os.path.dirname(made.folder))
        assert ids["one"] in retagged
        assert _stored(server, ids["one"])[0] == [TAG_PENDING_SENTINEL, *by_a_person]
        assert {n: _beside(made.folder, n)[0] for n in ids} == {
            "one": ["one"],
            "two": ["two"],
        }
