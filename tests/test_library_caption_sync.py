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


def test_undo_and_redo_write_the_caption_files(env):
    """An undo or redo changes tags and descriptions as an edit in the app
    does, but it left the caption files with what it had just taken back."""
    server, owner = env["server"], env["owner"]
    root = server.vault.image_root
    names = ("a", "b", "c")
    for shade, name in enumerate(names):
        _make_image(os.path.join(root, "undo", f"{name}.png"), (shade, 99, 1))
    _set_sync(
        server,
        sync_tags=False,
        sync_descriptions=False,
        tags_suffix=None,
        description_suffix="_caption.txt",
    )
    _run_root_scan(server)
    a_id, b_id, c_id = (_picture(server, f"undo/{name}.png")[0] for name in names)
    for pic_id in (a_id, b_id, c_id):
        _give(server, pic_id, "square", description="before")
    _set_sync(server, sync_tags=True, sync_descriptions=True)

    def send(method, path, **kwargs):
        resp = owner.request(method, f"{API}{path}", **kwargs)
        assert resp.status_code == 200, resp.text
        assert "caption_edits" not in resp.json()
        return resp.json()

    def text(name):
        path = os.path.join(root, "undo", name)
        if not os.path.exists(path):
            return None
        with open(path, encoding="utf-8") as fh:
            return fh.read().strip()

    def tags(name):
        return sorted(text(name).split(", "))

    send(
        "POST",
        "/pictures/tags/bulk_add",
        json={"picture_ids": [a_id, b_id], "tag": "circle"},
        headers={"X-Operation-Batch-Id": "cli-caption-files"},
    )
    assert tags("a_tags.txt") == tags("b_tags.txt") == ["circle", "square"]
    send("POST", "/operations/batches/cli-caption-files/undo")
    assert tags("a_tags.txt") == tags("b_tags.txt") == ["square"]
    send("POST", "/operations/redo")
    assert tags("a_tags.txt") == tags("b_tags.txt") == ["circle", "square"]

    send("PATCH", f"/pictures/{a_id}", json={"description": "after"})
    assert text("a_caption.txt") == "after"
    undone = send("POST", "/operations/undo")
    assert text("a_caption.txt") == "before"
    send("POST", "/operations/redo")
    assert text("a_caption.txt") == "after"
    send("POST", f"/operations/{undone['operations'][0]['id']}/undo")
    assert text("a_caption.txt") == "before"

    # A tags file edited outside is merged, as an edit of the tag merges it:
    # left alone, the next scan would read the undone tag back in.
    _write(
        os.path.join(root, "undo", "a_tags.txt"),
        "circle, square, outside",
        when=time.time() + 5,
    )
    send("POST", "/operations/undo")
    assert tags("a_tags.txt") == ["outside", "square"]
    assert _picture(server, "undo/a.png")[3] == ["outside", "square"]

    # Neither tags nor description changed, so no file is written.
    send("PATCH", f"/pictures/{c_id}", json={"score": 3})
    for suffix in ("tags", "caption"):
        path = os.path.join(root, "undo", f"c_{suffix}.txt")
        if os.path.exists(path):
            os.remove(path)
    send("POST", "/operations/undo")
    assert text("c_tags.txt") is None and text("c_caption.txt") is None


def test_undo_of_a_regenerate_keeps_a_description_edited_in_its_file(env):
    """ "Regenerate description" clears the text for the captioner, so an undo
    puts the old one back over the captioner's. A text the owner wrote in the
    caption file since looked the same to the undo, which replaced it in the
    library and then in the file."""
    server, owner = env["server"], env["owner"]
    folder = os.path.join(server.vault.image_root, "regenerate")
    names = ("captioned", "by_hand")
    for shade, name in enumerate(names):
        _make_image(os.path.join(folder, f"{name}.png"), (shade, 98, 2))
    _set_sync(
        server,
        sync_tags=False,
        sync_descriptions=True,
        description_suffix="_caption.txt",
    )
    _run_root_scan(server)
    ids = {name: _picture(server, f"regenerate/{name}.png")[0] for name in names}

    def both(name):
        with open(os.path.join(folder, f"{name}_caption.txt"), encoding="utf-8") as fh:
            in_file = fh.read().strip()
        return _picture(server, f"regenerate/{name}.png")[1], in_file

    for name, pic_id in ids.items():
        for description in ("old", None):
            resp = owner.patch(
                f"{API}/pictures/{pic_id}", json={"description": description}
            )
            assert resp.status_code == 200, resp.text
        assert both(name) == (None, "")

        if name == "captioned":
            _give(server, pic_id, description="by the captioner")
        else:
            path = os.path.join(folder, "by_hand_caption.txt")
            _write(path, "by hand", when=time.time() + 5)
            _run_root_scan(server)
            assert both(name) == ("by hand", "by hand")

        undone = owner.post(f"{API}/operations/undo")
        assert undone.status_code == 200, undone.text
        if name == "captioned":
            assert undone.json()["skipped"] == []
            assert both(name) == ("old", "old")
        else:
            assert undone.json()["skipped"] == [
                {"kind": "description", "count": 1, "target_ids": []}
            ]
            assert both(name) == ("by hand", "by hand")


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
