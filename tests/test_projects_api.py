"""Tests for the Projects API: CRUD, picture assignment, export, and attachments."""

import gc
import json
import os
import re
import tempfile
import tracemalloc
import zipfile
from io import BytesIO

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event

from pixlstash.database import DBPriority
from pixlstash.db_models import (
    Picture,
    PictureSet,
    PictureSetMember,
    PictureSetProjectMember,
    Project,
)
from pixlstash.db_models.project import ProjectAttachment
from pixlstash.server import Server
from tests.utils import (
    API_PREFIX,
    quiesce_background_work,
    upload_pictures_and_wait,
)

PICTURES_DIR = os.path.join(os.path.dirname(__file__), "..", "pictures")


def _setup():
    temp_dir = tempfile.TemporaryDirectory()
    image_root = os.path.join(temp_dir.name, "images")
    os.makedirs(image_root, exist_ok=True)
    server_config_path = os.path.join(temp_dir.name, "server-config.json")
    with open(server_config_path, "w") as f:
        f.write(json.dumps({"port": 8000}))
    server = Server(server_config_path)
    client = TestClient(server.api)
    resp = client.post(
        "/login", json={"username": "testuser", "password": "testpassword"}
    )
    assert resp.status_code == 200
    return temp_dir, client, server


def _upload_picture(client, filename="Bad1.png"):
    img_path = os.path.join(PICTURES_DIR, filename)
    with open(img_path, "rb") as f:
        result = upload_pictures_and_wait(
            client, [("file", (filename, f, "image/png"))]
        )
    assert result["status"] == "completed"
    return result["results"][0]["picture_id"]


def _attach(client, project_id, filename, content=b"attachment"):
    resp = client.post(
        f"/projects/{project_id}/attachments",
        files={"file": (filename, content, "text/plain")},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["id"]


def _project_dir(server, project_id):
    return os.path.join(server.vault.image_root, "projects", str(project_id))


def test_create_and_get_project():
    temp_dir, client, server = _setup()
    try:
        resp = client.post(
            "/projects", json={"name": "MyProject", "description": "Test"}
        )
        assert resp.status_code == 200
        project = resp.json()
        project_id = project["id"]
        assert project["name"] == "MyProject"

        resp = client.get(f"/projects/{project_id}")
        assert resp.status_code == 200
        assert resp.json()["id"] == project_id
        assert resp.json()["name"] == "MyProject"
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_list_projects():
    temp_dir, client, server = _setup()
    try:
        client.post("/projects", json={"name": "ListProject"})

        resp = client.get("/projects")
        assert resp.status_code == 200
        projects = resp.json()
        assert isinstance(projects, list)
        assert any(p["name"] == "ListProject" for p in projects)
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_update_project():
    temp_dir, client, server = _setup()
    try:
        resp = client.post("/projects", json={"name": "UpdateMe"})
        project_id = resp.json()["id"]

        resp = client.put(f"/projects/{project_id}", json={"name": "UpdatedName"})
        assert resp.status_code == 200
        assert resp.json()["name"] == "UpdatedName"

        resp = client.get(f"/projects/{project_id}")
        assert resp.status_code == 200
        assert resp.json()["name"] == "UpdatedName"
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_delete_project_pictures_survive():
    temp_dir, client, server = _setup()
    try:
        pic_id = _upload_picture(client)

        resp = client.post("/projects", json={"name": "DeleteMeProject"})
        project_id = resp.json()["id"]

        client.patch(
            "/pictures/project",
            json={"picture_ids": [pic_id], "project_id": project_id, "mode": "add"},
        )

        resp = client.delete(f"/projects/{project_id}")
        assert resp.status_code == 200

        resp = client.get(f"/projects/{project_id}")
        assert resp.status_code == 404

        resp = client.get(f"/pictures/{pic_id}/metadata")
        assert resp.status_code == 200
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_assign_pictures_to_project():
    temp_dir, client, server = _setup()
    try:
        pic_id = _upload_picture(client)

        resp = client.post("/projects", json={"name": "AssignProject"})
        project_id = resp.json()["id"]

        resp = client.patch(
            "/pictures/project",
            json={"picture_ids": [pic_id], "project_id": project_id, "mode": "add"},
        )
        assert resp.status_code == 200

        resp = client.get(f"/projects/{project_id}/summary")
        assert resp.status_code == 200
        assert resp.json()["image_count"] >= 1
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_project_export_is_valid_zip():
    temp_dir, client, server = _setup()
    try:
        resp = client.post("/projects", json={"name": "ExportProject"})
        project_id = resp.json()["id"]

        resp = client.get(f"/projects/{project_id}/export")
        assert resp.status_code == 200
        assert "zip" in resp.headers.get("content-type", "").lower()

        buf = BytesIO(resp.content)
        with zipfile.ZipFile(buf) as zf:
            names = zf.namelist()
        assert any("project.json" in n for n in names)

        # Header values are Latin-1: a name outside it is sent percent-encoded.
        other = client.post("/projects", json={"name": "写真"}).json()["id"]
        resp = client.get(f"/projects/{other}/export")
        assert resp.status_code == 200
        assert resp.headers["content-disposition"] == (
            "attachment; filename*=utf-8''%E5%86%99%E7%9C%9F.zip"
        )
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_project_export_member_names_stay_inside_the_archive_root():
    """Project and attachment names become member paths, and whoever extracts
    the archive resolves `..` in them, so each must be one plain component."""
    temp_dir, client, server = _setup()
    try:
        project_id = client.post("/projects", json={"name": ".."}).json()["id"]
        _attach(client, project_id, "../../../evil.txt")
        _attach(client, project_id, "..\\..\\..\\win.txt")
        _attach(client, project_id, "CON.txt")
        _attach(client, project_id, "Report (final).pdf")

        resp = client.get(f"/projects/{project_id}/export")
        assert resp.status_code == 200
        with zipfile.ZipFile(BytesIO(resp.content)) as zf:
            names = zf.namelist()
        for name in names:
            parts = re.split(r"[/\\]", name)
            assert not {"", ".", ".."} & set(parts), names
        assert {n.split("/")[0] for n in names} == {"unnamed"}, names
        assert {n.split("/attachments/")[1] for n in names if "/attachments/" in n} == {
            "evil.txt",
            "win.txt",
            "CON_.txt",
            "Report (final).pdf",
        }
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_project_export_does_not_hold_the_archive_in_memory():
    """The archive holds every picture the project reaches, so it is built on
    disk: memory stays far below its size. It is sent in blocks, not lines."""
    temp_dir, client, server = _setup()
    try:
        resp = client.post("/projects", json={"name": "LargeExport"})
        project_id = resp.json()["id"]
        size = 4 << 20
        _attach(client, project_id, "noise.bin", os.urandom(size))
        # The measurement covers the whole process, the first snapshot included.
        quiesce_background_work(server)

        received = chunks = 0
        tracemalloc.start()
        try:
            # The suite's TestClient adds API_PREFIX to get/post/..., not to stream.
            url = f"{API_PREFIX}/projects/{project_id}/export"
            with client.stream("GET", url) as resp:
                assert resp.status_code == 200
                for chunk in resp.iter_raw():
                    received += len(chunk)
                    chunks += 1
            _current, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert received > size
        assert peak < size // 2, f"{peak} bytes allocated for a {received}-byte zip"
        assert received / chunks >= 16 * 1024, f"{chunks} chunks for {received} bytes"
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_project_export_reads_a_sets_pictures_in_one_query(monkeypatch):
    temp_dir, client, server = _setup()
    try:
        with open(os.path.join(PICTURES_DIR, "Bad1.png"), "rb") as f:
            png = f.read()

        def seed(session):
            project, pset = Project(name="Sets"), PictureSet(name="Set")
            session.add_all([project, pset])
            session.flush()
            session.add(PictureSetProjectMember(set_id=pset.id, project_id=project.id))
            for i, deleted in enumerate([False, False, False, True]):
                with open(os.path.join(server.vault.image_root, f"{i}.png"), "wb") as f:
                    f.write(png)
                picture = Picture(file_path=f"{i}.png", deleted=deleted)
                session.add(picture)
                session.flush()
                session.add(PictureSetMember(set_id=pset.id, picture_id=picture.id))
            session.commit()
            return project.id

        project_id = server.vault.db.run_task(seed, priority=DBPriority.IMMEDIATE)

        # Only the export's own read: background workers share the engine and
        # run_immediate_read_task.
        statements = []
        read = server.vault.db.run_immediate_read_task

        def listened_read(func, *args, **kwargs):
            if "export_project.<locals>" not in func.__qualname__:
                return read(func, *args, **kwargs)

            def listened(session, *a, **kw):
                event.listen(
                    session.connection(),
                    "before_cursor_execute",
                    lambda *e: statements.append(e[2]),
                )
                return func(session, *a, **kw)

            return read(listened, *args, **kwargs)

        monkeypatch.setattr(server.vault.db, "run_immediate_read_task", listened_read)
        resp = client.get(f"/projects/{project_id}/export")
        assert resp.status_code == 200
        with zipfile.ZipFile(BytesIO(resp.content)) as zf:
            pictures = [n for n in zf.namelist() if "/pictures/" in n]
        assert len(pictures) == 3, pictures
        picture_reads = [s for s in statements if re.search(r"\bFROM picture\b", s)]
        assert len(picture_reads) == 1, picture_reads
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_project_attachment_upload_list_delete():
    temp_dir, client, server = _setup()
    try:
        resp = client.post("/projects", json={"name": "AttachProject"})
        project_id = resp.json()["id"]

        attachment_content = b"hello attachment"
        resp = client.post(
            f"/projects/{project_id}/attachments",
            files={"file": ("note.txt", attachment_content, "text/plain")},
        )
        assert resp.status_code == 200
        att_id = resp.json()["id"]

        resp = client.get(f"/projects/{project_id}/attachments")
        assert resp.status_code == 200
        attachments = resp.json()
        assert any(a["id"] == att_id for a in attachments)

        resp = client.get(f"/projects/{project_id}/attachments/{att_id}")
        assert resp.status_code == 200
        assert resp.headers["x-content-type-options"] == "nosniff"

        resp = client.delete(f"/projects/{project_id}/attachments/{att_id}")
        assert resp.status_code == 200

        resp = client.get(f"/projects/{project_id}/attachments")
        assert resp.status_code == 200
        assert not any(a["id"] == att_id for a in resp.json())

        # URL bookmarks: every viewer opens these, so only web links are stored.
        # Same server, to avoid paying for another environment.
        resp = client.post(
            f"/projects/{project_id}/attachments/url",
            json={"url": "https://example.com/ref", "title": "Ref"},
        )
        assert resp.status_code == 200
        assert resp.json()["url"] == "https://example.com/ref"
        for bad in (
            "javascript:alert(1)",
            " JavaScript:alert(1)",
            "java\tscript:alert(1)",
            "data:text/html,<script>alert(1)</script>",
            "//example.com/no-scheme",
            "http://[::1",  # urlsplit raises on this; must be a 400, not a 500
        ):
            resp = client.post(
                f"/projects/{project_id}/attachments/url", json={"url": bad}
            )
            assert resp.status_code == 400, bad
        resp = client.get(f"/projects/{project_id}/attachments")
        assert [a["url"] for a in resp.json() if a.get("url")] == [
            "https://example.com/ref"
        ]

        # An attachment row naming a file outside its own project's folder
        # (here: another project's) is refused, never read or deleted.
        victim_id = client.post("/projects", json={"name": "Victim"}).json()["id"]
        victim_att = _attach(client, victim_id, "victim.txt", b"victim's")
        rogue_att = _attach(client, project_id, "rogue.txt")

        def point_rogue_at_victim(session):
            victim = session.get(ProjectAttachment, victim_att)
            rogue = session.get(ProjectAttachment, rogue_att)
            own = rogue.stored_path
            rogue.stored_path = victim.stored_path
            session.add(rogue)
            session.commit()
            root = server.vault.image_root
            return os.path.join(root, victim.stored_path), os.path.join(root, own)

        victim_file, rogue_file = server.vault.db.run_task(point_rogue_at_victim)
        os.remove(rogue_file)  # no row names it now; the delete below must not
        url = f"/projects/{project_id}/attachments/{rogue_att}"
        assert client.get(url).status_code == 403
        export = client.get(f"/projects/{project_id}/export")
        assert export.status_code == 200
        names = zipfile.ZipFile(BytesIO(export.content)).namelist()
        assert not any(n.endswith("rogue.txt") for n in names), names
        deleted = client.delete(url)
        assert deleted.status_code == 200, deleted.text
        assert os.path.isfile(victim_file), "deleted another project's file"
        resp = client.get(f"/projects/{victim_id}/attachments/{victim_att}")
        assert resp.status_code == 200 and resp.content == b"victim's"

        # Deleting a project removes its files and its emptied folder, and
        # leaves a file no row of it names, with the folder holding it.
        other_id = client.post("/projects", json={"name": "Emptied"}).json()["id"]
        _attach(client, other_id, "own.txt")
        assert client.delete(f"/projects/{other_id}").status_code == 200
        assert not os.path.exists(_project_dir(server, other_id))

        _attach(client, project_id, "own.txt")
        att_dir = os.path.join(_project_dir(server, project_id), "attachments")
        with open(os.path.join(att_dir, "stray.txt"), "wb") as f:
            f.write(b"not this project's")
        assert client.delete(f"/projects/{project_id}").status_code == 200
        assert os.listdir(att_dir) == ["stray.txt"]
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_deleting_a_project_keeps_the_files_of_a_project_created_meanwhile():
    """A new project is created and uploads before the delete's file cleanup
    runs: it gets a fresh id (ids are never reused, #2909) and its file stays."""
    temp_dir, client, server = _setup()
    try:
        old_id = client.post("/projects", json={"name": "Old"}).json()["id"]
        _attach(client, old_id, "old.txt")
        real_run_task = server.vault.db.run_task
        reused = []

        def run_task(fn, *args, **kwargs):
            result = real_run_task(fn, *args, **kwargs)
            if fn.__name__ == "do_delete":
                new_id = client.post("/projects", json={"name": "New"}).json()["id"]
                reused.append((new_id, _attach(client, new_id, "new.txt", b"new")))
            return result

        server.vault.db.run_task = run_task
        try:
            assert client.delete(f"/projects/{old_id}").status_code == 200
        finally:
            del server.vault.db.run_task
        ((new_id, att_id),) = reused
        assert new_id != old_id, "a deleted project's id was reused"
        resp = client.get(f"/projects/{new_id}/attachments/{att_id}")
        assert resp.status_code == 200
        assert resp.content == b"new"
        att_dir = os.path.join(_project_dir(server, new_id), "attachments")
        assert len(os.listdir(att_dir)) == 1
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


@pytest.mark.parametrize("replaced", [False, True], ids=["deleted", "replaced"])
def test_an_attachment_whose_project_is_deleted_mid_upload_leaves_no_file(replaced):
    """The project is deleted after the file is written and before its row is
    inserted, and with *replaced* a new project is created meanwhile. The
    upload is refused, filed under neither, and its written file goes."""
    temp_dir, client, server = _setup()
    try:
        project_id = client.post("/projects", json={"name": "Gone"}).json()["id"]
        att_dir = os.path.join(_project_dir(server, project_id), "attachments")
        real_run_task = server.vault.db.run_task
        replacement = []

        def run_task(fn, *args, **kwargs):
            if fn.__name__ == "insert_record":
                assert len(os.listdir(att_dir)) == 1, "the file was not written"
                assert client.delete(f"/projects/{project_id}").status_code == 200
                if replaced:
                    replacement.append(
                        client.post("/projects", json={"name": "New"}).json()["id"]
                    )
            return real_run_task(fn, *args, **kwargs)

        server.vault.db.run_task = run_task
        try:
            resp = client.post(
                f"/projects/{project_id}/attachments",
                files={"file": ("late.txt", b"late", "text/plain")},
            )
        finally:
            del server.vault.db.run_task
        assert resp.status_code == 404, resp.text
        if replaced:
            (new_id,) = replacement
            assert new_id != project_id, "a deleted project's id was reused"
            listed = client.get(f"/projects/{new_id}/attachments")
            assert listed.status_code == 200
            assert listed.json() == []
        assert not os.path.exists(att_dir) or os.listdir(att_dir) == []
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_project_get_by_name():
    temp_dir, client, server = _setup()
    try:
        resp = client.post("/projects", json={"name": "NamedProject"})
        project_id = resp.json()["id"]

        resp = client.get("/projects/NamedProject")
        assert resp.status_code == 200
        assert resp.json()["id"] == project_id
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()


def test_project_duplicate_name_rejected():
    temp_dir, client, server = _setup()
    try:
        client.post("/projects", json={"name": "DupProject"})
        resp = client.post("/projects", json={"name": "DupProject"})
        assert resp.status_code == 409
    finally:
        server.close()
        temp_dir.cleanup()
        gc.collect()
