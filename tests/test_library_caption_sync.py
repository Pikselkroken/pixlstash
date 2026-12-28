"""Caption-file sync for the library's own picture root.

A reference folder has had two-way sidecar sync since the split-caption work;
pictures imported in place got none of it. The same four fields now live on
``LibrarySettings`` and the same code paths serve them: the root scan's
reconcile pass, ``sync_picture_sidecar``'s write-back, and a settings route
that mirrors ``PATCH /reference-folders/{folder_id}``.
"""

import json
import os
import tempfile
import time

import pytest
from PIL import Image
from sqlmodel import Session, select

from pixlstash.db_models import Picture, Tag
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
from pixlstash.server import Server
from pixlstash.services.library_settings_service import (
    caption_read_plan,
    get_caption_sync,
    seed_caption_suffixes,
)
from pixlstash.tasks import TaskType
from pixlstash.tasks.reference_folder_scan_task import ReferenceFolderScanTask
from pixlstash.utils.service.caption_utils import sync_picture_sidecar
from tests.authz_guard import assert_real_route, no_spa_fallback  # noqa: F401
from tests.utils import authz_enforcing, remote_host_ops

API = "/api/v1"
_CAPTIONS = f"{API}/server-config/captions"
_CONFLICTING_FINDERS = (
    TaskType.THUMBNAIL_GENERATION,
    TaskType.REFERENCE_FOLDER_SCAN,
    TaskType.MISSING_FILE_PURGE,
    TaskType.TAGGER,
    # These fill in values that a snapshot compare covers.
    TaskType.COMFYUI_EXTRACTION,
    TaskType.FACE_EXTRACTION,
    TaskType.ORIENTATION,
)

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
            _log_in(owner)
            yield {"server": srv, "owner": owner}


def _log_in(owner):
    login = owner.post(
        f"{API}/login",
        json={"username": "owner", "password": "example-owner-password"},
    )
    assert login.status_code == 200, login.text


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


@pytest.mark.parametrize("mode", ["picture", "batch", "full"])
def test_a_restore_writes_the_restored_captions_to_their_files(
    env, tmp_path, mode, monkeypatch
):
    """A restore put the older tags back, left the newer caption files as they
    were, and the next scan read those in over the restored tags. The files now
    follow the restore, in the library and in a reference folder. A file edited
    outside PixlStash and not read in yet still wins, as it does over an edit.
    A caption file PixlStash writes while the restore reads the snapshot, for an
    earlier edit or restore, is not taken for such an outside edit."""
    server, owner = env["server"], env["owner"]
    restorer = server.vault.restore_service
    root = os.path.join(server.vault.image_root, f"restored-{mode}")
    shade = {"picture": 100, "batch": 110, "full": 120}[mode]
    own = os.path.join(root, "own.png")
    edited = os.path.join(root, "edited.png")
    theirs = str(tmp_path / "theirs.png")
    for offset, path in enumerate((own, edited, theirs)):
        _make_image(path, (shade + offset, 5, 5))
    captions = {"sync_tags": True, "sync_descriptions": True}
    captions |= {"tags_suffix": ".txt", "description_suffix": ".caption"}
    _set_sync(server, **captions)

    def add_folder(session: Session):
        folder = ReferenceFolder(folder=str(tmp_path), status="active", **captions)
        session.add(folder)
        session.commit()
        return folder.id

    folder_id = server.vault.db.run_task(add_folder)

    def scan():
        _run_root_scan(server)
        ReferenceFolderScanTask(
            database=server.vault.db,
            folder_id=folder_id,
            folder_path=str(tmp_path),
            resolved_path=str(tmp_path),
        )._run_task()

    def drop_folder(session: Session):
        for pic in session.exec(
            select(Picture).where(Picture.reference_folder_id == folder_id)
        ).all():
            session.delete(pic)
        session.delete(session.get(ReferenceFolder, folder_id))
        session.commit()

    def captions_of(path):
        stem, texts = os.path.splitext(path)[0], []
        for suffix in (".txt", ".caption"):
            with open(stem + suffix, encoding="utf-8") as fh:
                texts.append(fh.read().strip())
        return texts

    stored = {
        path: os.path.relpath(path, server.vault.image_root) for path in (own, edited)
    }
    stored[theirs] = theirs
    try:
        scan()
        ids = {path: _picture(server, stored[path])[0] for path in stored}
        for pic_id in ids.values():
            _give(server, pic_id, "before", description="Before.")
            sync_picture_sidecar(server, pic_id)
        snapshot = server.vault.snapshot_service.create_snapshot("MANUAL")
        for path, pic_id in ids.items():
            _give(server, pic_id, "after", description="After.")
            sync_picture_sidecar(server, pic_id)
            assert captions_of(path) == ["after", "After."]
        for suffix in (".txt", ".caption"):
            _write(
                os.path.join(root, f"edited{suffix}"), "outside", when=time.time() + 5
            )
        for pic_id in ids.values():
            _give(server, pic_id, "later", description="Later.")

        def read_snapshot(*args, _read=restorer._upgrade_snapshot_schema, **kwargs):
            copy = _read(*args, **kwargs)
            for pic_id in ids.values():
                sync_picture_sidecar(server, pic_id)
            return copy

        monkeypatch.setattr(restorer, "_upgrade_snapshot_schema", read_snapshot)

        base = f"{API}/snapshots/{snapshot.id}/restore"
        if mode == "full":
            answers = [owner.post(base, json={"dry_run": False})]
        elif mode == "batch":
            picked = [{"type": "picture", "id": pic_id} for pic_id in ids.values()]
            answers = [owner.post(f"{base}/batch", json={"resources": picked})]
        else:
            answers = [
                owner.post(f"{base}/picture/{pic_id}", json={})
                for pic_id in ids.values()
            ]
        assert [answer.status_code for answer in answers] == [200] * len(answers), [
            answer.text for answer in answers
        ]
        scan()

        for path, words in ((own, "before"), (theirs, "before"), (edited, "outside")):
            text = words if words == "outside" else "Before."
            _, description, _, tags = _picture(server, stored[path])
            assert (tags, description) == ([words], text), path
            assert captions_of(path) == [words, text], path
        # The new times of the files do not make a restored picture "changed".
        compared = restorer.compare_hashes(snapshot.id, list(ids.values()))
        assert set(compared["identical_ids"]) == {ids[own], ids[theirs]}
    finally:
        server.vault.db.run_task(drop_folder)
        if mode == "full":
            _log_in(owner)


@pytest.mark.parametrize("mode", ["picture", "batch", "full"])
def test_a_restore_keeps_caption_files_the_snapshot_did_not_know(env, mode):
    """A caption file read in after the snapshot, such as one written by hand,
    has no text there. A restore wrote the empty tags and description over it.
    It now stays, and the next scan reads it in. One the snapshot had recorded
    follows the restore, also after the picture or the library moved."""
    server, owner = env["server"], env["owner"]
    image_root = server.vault.image_root
    folder = os.path.join(image_root, f"unknown-{mode}")
    shade = {"picture": 100, "batch": 110, "full": 120}[mode]
    captions = {"sync_tags": True, "sync_descriptions": True}
    captions |= {"tags_suffix": ".txt", "description_suffix": ".caption"}
    _set_sync(server, **captions)

    def stem(name):
        return os.path.join(folder, name)

    def stored(name):
        return os.path.relpath(stem(f"{name}.png"), image_root)

    def change(name, **fields):
        def write(session: Session):
            pic = session.exec(
                select(Picture).where(Picture.file_path == stored(name))
            ).one()
            for field, value in fields.items():
                setattr(pic, field, value)
            session.commit()

        server.vault.db.run_task(write)

    def text_of(name, suffix):
        with open(stem(name) + suffix, encoding="utf-8") as fh:
            return fh.read().strip()

    names = ("late", "late-moved", "half-moved", "old-root")
    for offset, name in enumerate(names):
        _make_image(stem(f"{name}.png"), (shade + offset, 9, 9))
    for name in ("half-moved", "old-root"):
        _write(stem(name) + ".txt", "before")
    _write(stem("old-root") + ".caption", "Before.")
    _run_root_scan(server)
    ids = {name: _picture(server, stored(name))[0] for name in names}
    # The library's folder was moved after the snapshot: it has the old place.
    change(
        "old-root",
        tags_file=os.path.join(os.sep, "old", "old-root.txt"),
        description_file=os.path.join(os.sep, "old", "old-root.caption"),
    )
    snapshot = server.vault.snapshot_service.create_snapshot("MANUAL")

    for name in names:
        words = "by hand" if name.startswith("late") else "after"
        _write(stem(name) + ".txt", words, when=time.time() - 300)
        _write(stem(name) + ".caption", "By hand.", when=time.time() - 300)
    _run_root_scan(server)
    for name in names:
        words = "by hand" if name.startswith("late") else "after"
        _, description, _, tags = _picture(server, stored(name))
        assert (tags, description) == ([words], "By hand."), name
    for name in ("late-moved", "half-moved"):
        for suffix in (".png", ".txt", ".caption"):
            os.replace(stem(name) + suffix, stem(f"now-{name}") + suffix)
        change(
            name,
            file_path=stored(f"now-{name}"),
            tags_file=stem(f"now-{name}") + ".txt",
            description_file=stem(f"now-{name}") + ".caption",
        )

    base = f"{API}/snapshots/{snapshot.id}/restore"
    try:
        if mode == "full":
            answers = [owner.post(base, json={"dry_run": False})]
        elif mode == "batch":
            picked = [{"type": "picture", "id": pic_id} for pic_id in ids.values()]
            answers = [owner.post(f"{base}/batch", json={"resources": picked})]
        else:
            answers = [
                owner.post(f"{base}/picture/{pic_id}", json={})
                for pic_id in ids.values()
            ]
    finally:
        if mode == "full":
            _log_in(owner)
    assert [answer.status_code for answer in answers] == [200] * len(answers), [
        answer.text for answer in answers
    ]

    expected = {
        "late": ("by hand", "By hand."),
        "now-late-moved": ("by hand", "By hand."),
        "now-half-moved": ("before", "By hand."),
        "old-root": ("before", "Before."),
    }
    files = {n: (text_of(n, ".txt"), text_of(n, ".caption")) for n in expected}
    assert files == expected
    _run_root_scan(server)
    rows = {name: _picture(server, stored(name)) for name in expected}
    assert {
        name: (", ".join(tags), description)
        for name, (_, description, _, tags) in rows.items()
    } == expected
