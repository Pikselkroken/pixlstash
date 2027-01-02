"""One blocklist, three routes that put files somewhere: #1206 item 1.

``POST /pictures/export/folder`` grew the complete list of directories this
installation reads or writes - ``image_root``, the reference folders, the watch
folders, every registered library - while its two siblings kept partial copies
of it:

* ``POST /import-folders`` knew only the active vault's ``image_root``, so a
  watch folder could be pointed at a reference folder or at another registered
  library. It then imports that folder's contents into the active library, and
  one carrying ``delete_after_import`` unlinks each source file afterwards
  (``pixlstash/tasks/watch_folder_import_task.py``), leaving the library that
  owns those pictures with rows pointing at files that are gone.
* The reference-folder create/update/relocate routes knew ``image_root`` and
  the other reference-folder rows. ``POST /reference-folders/{id}/relocate``
  physically ``shutil.move``s every file below the old root, so its destination
  is the one that can move pictures into another library or into a folder a
  watcher then eats.

Both siblings sit on a *wider* authorization tier than the export
(``LOCAL_OWNER_ONLY`` vs ``LOOPBACK_OWNER_ONLY``) and they *move* files where
the export only copies, so the partial copies were the more dangerous two.

Every negative here has its positive control beside it in the same environment:
over-blocking would break import folders and reference folders outright and
would look exactly like the fix working.
"""

import gc
import json
import os
import sqlite3
import tempfile
import threading
from unittest import mock

import pytest
from fastapi.testclient import TestClient

from pixlstash.cli import EXIT_OK
from pixlstash.cli import main as cli_main

from pixlstash.db_models.import_folder import ImportFolder
from pixlstash.hub.registry import LibraryError
from pixlstash.server import Server
from pixlstash.services import folder_structure_commit_service as svc
from pixlstash.tasks.missing_watch_folder_import_finder import (
    MissingWatchFolderImportFinder,
)
from pixlstash.utils.path_utils import LibraryRootsUnavailable


@pytest.fixture(scope="module")
def _env():
    """One logged-in Server + TestClient shared by every test in this module.

    No pictures are imported anywhere in this file - every assertion is about a
    folder registration being accepted or refused - so there is no background
    sweep to fight and nothing to reset between tests. Isolation comes from
    each test using its own directories under the shared temp dir and asserting
    on *which* path was refused rather than on any count.
    """
    temp_dir = tempfile.TemporaryDirectory()
    try:
        os.makedirs(os.path.join(temp_dir.name, "images"), exist_ok=True)
        server_config_path = os.path.join(temp_dir.name, "server-config.json")
        with open(server_config_path, "w") as fh:
            fh.write(json.dumps({"port": 8000}))
        with Server(server_config_path) as server:
            client = TestClient(server.api)
            resp = client.post(
                "/login", json={"username": "testuser", "password": "testpassword"}
            )
            assert resp.status_code == 200
            yield client, server, temp_dir.name
    finally:
        temp_dir.cleanup()
        gc.collect()


@pytest.fixture
def client(_env):
    return _env[0]


@pytest.fixture
def server(_env):
    return _env[1]


@pytest.fixture
def workspace(_env):
    return _env[2]


def _mkdir(*parts):
    path = os.path.join(*parts)
    os.makedirs(path, exist_ok=True)
    return path


def _add_reference_folder(client, folder, label):
    return client.post("/reference-folders", json={"folder": folder, "label": label})


def _add_import_folder(client, folder, label, *, delete_after_import=False):
    return client.post(
        "/import-folders",
        json={
            "folder": folder,
            "label": label,
            "delete_after_import": delete_after_import,
        },
    )


def test_watch_and_reference_folders_refuse_overlapping_another_library(
    client, server, workspace
):
    """A watch folder pointed at a second registered library empties it.

    The watcher copies every file it finds into the *active* library and, with
    ``delete_after_import``, unlinks the original - so the other library's
    ``Picture`` rows end up pointing at files that no longer exist. A watch
    folder *containing* that library reaches the same files (#1223).
    """
    parent = _mkdir(workspace, "parent-of-watched-second-library")
    other = server.library_registry.create(
        os.path.join(parent, "watched-second-library"), "WatchedSecond"
    )
    inside_other = _mkdir(other.path, "photos")

    refused = _add_import_folder(
        client, inside_other, "into-another-library", delete_after_import=True
    )
    assert refused.status_code == 409, refused.text
    assert "overlaps a library" in refused.json().get("detail", "")
    # Named, so the owner can tell which library is in the way (#1986).
    assert other.path in refused.json().get("detail", "")

    around = _add_import_folder(client, parent, "around-another-library")
    assert around.status_code == 409, around.text
    assert "overlaps a library" in around.json().get("detail", "")
    assert other.path in around.json().get("detail", "")

    # The reference-folder routes apply the same rule, both ways round.
    for folder in (_mkdir(other.path, "ref-photos"), parent):
        refused = _add_reference_folder(client, folder, "ref-over-another-library")
        assert refused.status_code == 409, refused.text
        assert "overlaps a library" in refused.json().get("detail", "")
    repointable = _mkdir(workspace, "repoint-toward-another-library")
    added = _add_reference_folder(client, repointable, "repoint-toward")
    assert added.status_code == 200, added.text
    repointed = client.patch(
        f"/reference-folders/{added.json()['id']}",
        json={"folder": _mkdir(other.path, "repointed")},
    )
    assert repointed.status_code == 409, repointed.text
    assert "overlaps a library" in repointed.json().get("detail", "")

    # Positive control: a folder in no library is still accepted, with the same
    # `delete_after_import` flag. Refusing every watch folder would satisfy the
    # assertions above and break the feature.
    free = _mkdir(workspace, "free-watch-folder")
    accepted = _add_import_folder(client, free, "free", delete_after_import=True)
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["folder"] == free


def test_watch_and_reference_folders_refuse_overlapping_each_other(
    client, server, workspace
):
    """Two roots over one file is duplicate, destroy or no-op (#1223).

    The allowance shipped for one release and bought nothing. Whichever worker
    reaches a shared file first decides: ``WatchFolderImportTask`` copies it
    into ``image_root`` while ``ReferenceFolderScanTask`` indexes the original
    in place under its own row (its ``existing_by_path`` is keyed on that
    folder's own rows, so the second copy is not recognised), and a watch
    folder carrying ``delete_after_import`` unlinks a file the owner asked to
    have indexed where it lies. The third outcome is the scan winning and the
    import skipping on hash, i.e. nothing.

    Every direction, because a rule enforced one way round is the containment
    bug #1223 item 1 was written about.
    """
    detail = "watch folders or reference folders"

    # A reference folder first, then a watch folder inside it and around it.
    parent = _mkdir(workspace, "parent-of-overlapped-reference")
    reference = _mkdir(parent, "reference-with-watch-inside")
    assert _add_reference_folder(client, reference, "ref-outer").status_code == 200
    inside = _add_import_folder(
        client,
        _mkdir(reference, "incoming"),
        "watch-inside-ref",
        delete_after_import=True,
    )
    assert inside.status_code == 409, inside.text
    assert detail in inside.json().get("detail", "")
    around = _add_import_folder(client, parent, "watch-around-ref")
    assert around.status_code == 409, around.text
    assert detail in around.json().get("detail", "")

    # A watch folder first, then a reference folder inside it and around it.
    watch_parent = _mkdir(workspace, "parent-of-overlapped-watch")
    watched = _mkdir(watch_parent, "watch-with-reference-inside")
    assert _add_import_folder(client, watched, "watch-outer").status_code == 200
    for folder in (_mkdir(watched, "pictures"), watch_parent):
        refused = _add_reference_folder(client, folder, "ref-over-watch")
        assert refused.status_code == 409, refused.text
        assert detail in refused.json().get("detail", "")

    # The two routes that repoint an existing row apply it too.
    repointable = _mkdir(workspace, "repoint-toward-a-watch-folder")
    added = _add_reference_folder(client, repointable, "repoint-toward-watch")
    assert added.status_code == 200, added.text
    repointed = client.patch(
        f"/reference-folders/{added.json()['id']}",
        json={"folder": _mkdir(watched, "repointed")},
    )
    assert repointed.status_code == 409, repointed.text
    assert detail in repointed.json().get("detail", "")
    relocated = client.post(
        f"/reference-folders/{added.json()['id']}/relocate",
        json={"destination_folder": os.path.join(watched, "relocated")},
    )
    assert relocated.status_code == 409, relocated.text
    assert detail in relocated.json().get("detail", "")
    assert not os.path.exists(os.path.join(watched, "relocated")), (
        "nothing may be created on a refusal"
    )

    # And so does the folder-structure commit, which does not use the route.
    with pytest.raises(svc.CommitError, match=detail):
        svc.register_reference_folder(server, _mkdir(watched, "committed"))

    # Positive controls, in this same environment: the row being repointed is
    # not a conflict with itself, and folders in no other root are still free.
    # Refusing everything would satisfy every assertion above.
    elsewhere = _mkdir(workspace, "repointed-somewhere-free")
    moved = client.patch(
        f"/reference-folders/{added.json()['id']}", json={"folder": elsewhere}
    )
    assert moved.status_code == 200, moved.text
    free_watch = _mkdir(workspace, "free-watch-beside-the-refusals")
    assert _add_import_folder(client, free_watch, "free-beside").status_code == 200


def test_relocating_a_reference_folder_into_another_library_is_refused(
    client, server, workspace
):
    """The worst of the three: relocation MOVES the files.

    ``_validate_relocation_destination`` refused a destination nested with the
    old root and one clashing with ``image_root`` or another reference-folder
    row, and nothing else - so relocating into a second registered library
    physically moved the pictures into a folder that library indexes as its own.
    """
    source = _mkdir(workspace, "relocatable-folder")
    with open(os.path.join(source, "a-file.txt"), "w") as fh:
        fh.write("relocate me")
    added = _add_reference_folder(client, source, "relocatable")
    assert added.status_code == 200, added.text
    folder_id = added.json()["id"]

    other = server.library_registry.create(
        os.path.join(workspace, "relocate-target-library"), "RelocateTarget"
    )
    into_other = os.path.join(other.path, "moved-here")

    refused = client.post(
        f"/reference-folders/{folder_id}/relocate",
        json={"destination_folder": into_other},
    )
    assert refused.status_code == 409, refused.text
    assert "overlaps a library" in refused.json().get("detail", "")
    # The refusal must come before the first move, not after some of them.
    assert os.path.isfile(os.path.join(source, "a-file.txt")), (
        "nothing may be moved on a refusal"
    )
    assert not os.path.exists(into_other), "no destination may be created either"

    # Positive control: relocating to an ordinary folder still works, in the
    # same environment and for the same row.
    good = os.path.join(workspace, "relocated-somewhere-free")
    accepted = client.post(
        f"/reference-folders/{folder_id}/relocate",
        json={"destination_folder": good},
    )
    assert accepted.status_code == 200, accepted.text
    assert os.path.isfile(os.path.join(good, "a-file.txt"))
    assert not os.path.exists(os.path.join(source, "a-file.txt"))


def test_relocating_a_reference_folder_into_the_data_folder_names_it(
    client, server, workspace
):
    """Relocation checks ``image_root`` before the library-overlap rule, so its
    refusal is the one the owner reads - and it must say which folder (#1986)."""
    source = _mkdir(workspace, "relocatable-toward-the-data-folder")
    added = _add_reference_folder(client, source, "toward-data-folder")
    assert added.status_code == 200, added.text
    image_root = server.vault.image_root
    into_root = os.path.join(image_root, "issue-1986-relocated")

    refused = client.post(
        f"/reference-folders/{added.json()['id']}/relocate",
        json={"destination_folder": into_root},
    )
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"] == (
        f"This folder is inside the PixlStash data folder ({image_root})."
    ), refused.text
    assert not os.path.exists(into_root), "nothing may be created on a refusal"


def test_repointing_a_reference_folder_into_its_own_subfolder_still_works(
    client, workspace
):
    """The over-blocking regression this check could most easily cause.

    ``PATCH /reference-folders/{id}`` repoints a row without moving anything,
    and repointing it *into its own subtree* is legitimate - the row is its own
    root, not a conflict with itself. A blocklist that forgot to exclude the
    row being edited would refuse it, and the refusal would look identical to
    the fix working.
    """
    root = _mkdir(workspace, "repointable-folder")
    deeper = _mkdir(root, "2026")
    added = _add_reference_folder(client, root, "repointable")
    assert added.status_code == 200, added.text
    folder_id = added.json()["id"]

    moved = client.patch(f"/reference-folders/{folder_id}", json={"folder": deeper})
    assert moved.status_code == 200, moved.text
    # The route stores the resolved path; on macOS /var is /private/var.
    assert moved.json()["folder"] == os.path.realpath(deeper)


def test_import_folder_refuses_when_the_library_list_cannot_be_read(
    client, server, workspace
):
    """A blocklist that cannot be read must refuse, not permit (#1177 item 59).

    ``[]`` and "we do not know" are the same value with opposite safety here,
    so the shared helper raises and every caller answers 503. This is the
    registry half of that rule, which had no test on either route: the folder
    export's two 503 branches covered the reference-folder and watch-folder
    reads only.
    """
    destination = _mkdir(workspace, "unreadable-registry-watch-folder")

    with mock.patch.object(
        server.library_registry,
        "list_libraries",
        side_effect=RuntimeError("test-induced library registry read failure"),
    ):
        refused = _add_import_folder(client, destination, "unreadable")
    assert refused.status_code == 503, refused.text

    # Positive control: the same folder is accepted once the registry reads.
    accepted = _add_import_folder(client, destination, "readable-again")
    assert accepted.status_code == 200, accepted.text


def test_library_content_roots_wraps_every_read_failure(server):
    """The helper's single failure shape, asserted directly.

    ``LibraryRootsUnavailable`` from the folder reads and a plain exception from
    the registry both have to reach the caller as the one type it maps to 503;
    the export route used to carry two separate ``except`` branches for that and
    only one of them was tested.
    """
    from pixlstash.utils import library_roots

    with mock.patch.object(
        server.library_registry,
        "list_libraries",
        side_effect=RuntimeError("test-induced registry failure"),
    ):
        with pytest.raises(LibraryRootsUnavailable):
            library_roots.library_content_roots(server, server.vault)

    with mock.patch.object(
        server.vault,
        "reference_folder_roots",
        side_effect=LibraryRootsUnavailable("test-induced folder read failure"),
    ):
        with pytest.raises(LibraryRootsUnavailable):
            library_roots.library_content_roots(server, server.vault)

    # Positive control: it returns the roots when everything reads, and
    # `image_root` is among them - an empty list would pass both negatives.
    roots = library_roots.library_content_roots(server, server.vault)
    assert server.vault.image_root in roots


def test_detached_libraries_are_still_in_the_blocklist(server, workspace):
    """``list_libraries()`` defaults to attached libraries only.

    A detached library is not being read *today*, but re-attaching it is one
    click and everything written into it then imports as new pictures, so the
    shared list passes ``include_detached=True``.
    """
    from pixlstash.utils import library_roots

    detached = server.library_registry.create(
        os.path.join(workspace, "detached-library"), "Detached"
    )
    server.library_registry.detach(detached.id)

    assert detached.path in library_roots.library_content_roots(server, server.vault)


def _insert_folder_row(vault_db, table, folder):
    """Record *folder* in another library's *table*, its other columns filled.

    Raw SQL because that library's vault is not open; every NOT NULL column
    without a default gets 0 or "".
    """
    conn = sqlite3.connect(vault_db)
    try:
        values = {"folder": folder}
        for _cid, name, kind, notnull, default, pk in conn.execute(
            f"PRAGMA table_info({table})"
        ):
            if notnull and default is None and not pk and name not in values:
                values[name] = 0 if kind.upper() in {"INTEGER", "BOOLEAN"} else ""
        conn.execute(
            f"INSERT INTO {table} ({', '.join(values)}) "
            f"VALUES ({', '.join('?' * len(values))})",
            list(values.values()),
        )
        conn.commit()
    finally:
        conn.close()


def test_a_folder_export_refuses_another_librarys_watch_and_reference_folders(
    client, server, workspace
):
    """#4574: the folder export may write into a folder that is not empty, so
    the empty-folder rule no longer stands in front of another library's
    reference folder (which is never empty). Copies written there come back as
    duplicates on that library's next scan; in its watch folder they are
    imported there, or deleted after import.
    """
    other = server.library_registry.create(
        os.path.join(workspace, "library-with-folders-of-its-own"), "OtherFolders"
    )
    vault_db = os.path.join(other.path, "vault.db")
    their_reference = _mkdir(workspace, "referenced-by-another-library")
    their_watch = _mkdir(workspace, "export-target-watched-by-another-library")
    _insert_folder_row(vault_db, "reference_folder", their_reference)
    _insert_folder_row(vault_db, "import_folder", their_watch)

    for destination in (
        their_reference,
        _mkdir(their_reference, "deeper"),
        their_watch,
    ):
        refused = client.post(
            "/pictures/export/folder", params={"destination": destination}
        )
        assert refused.status_code == 400, (destination, refused.text)
        assert "part of your library" in refused.json().get("detail", "")

    # Positive control: a folder beside them is accepted, so the check is not
    # simply refusing everything under the workspace.
    beside = _mkdir(workspace, "beside-another-librarys-folders")
    with mock.patch(
        "pixlstash.utils.service.export_utils.open_in_file_manager",
        return_value=True,
    ):
        accepted = client.post(
            "/pictures/export/folder", params={"destination": beside}
        )
    assert accepted.status_code == 200, accepted.text

    # A vault that cannot be read just now leaves its folders unknown, and an
    # unknown blocklist refuses.
    with mock.patch(
        "pixlstash.utils.library_roots.read_vault_folder_roots",
        side_effect=LibraryError("test-induced vault read failure"),
    ):
        unknown = client.post("/pictures/export/folder", params={"destination": beside})
    assert unknown.status_code == 503, unknown.text


def test_a_deleting_watch_folder_leaves_another_librarys_reference_folder_alone(
    client, server, workspace, monkeypatch
):
    """Another library shows the files of its reference folder from where they
    are. Wrong if a watch folder that deletes after import is scanned at, inside
    or around such a folder, or if its row does not say why it is not; or if the
    same folder is refused without deleting, or a deleting one elsewhere is."""
    other = server.library_registry.create(
        os.path.join(workspace, "library-with-originals"), "WithOriginals"
    )
    around = _mkdir(workspace, "holds-originals")
    originals = _mkdir(around, "originals")
    inside = _mkdir(originals, "2024")
    elsewhere = _mkdir(workspace, "camera-card")
    _insert_folder_row(
        os.path.join(other.path, "vault.db"), "reference_folder", originals
    )
    for folder in (originals, inside, elsewhere):
        with open(os.path.join(folder, "own.png"), "wb") as fh:
            fh.write(b"png")

    def scanned(folder, *, delete_after_import):
        finder = MissingWatchFolderImportFinder(None, vault=server.vault)
        monkeypatch.setattr(finder, "SETTLE_SECONDS", 0)
        monkeypatch.setattr(finder, "_persist_db_last_checked", lambda updates: None)
        rows = [
            ImportFolder(
                id=1,
                folder=folder,
                label="watched",
                delete_after_import=delete_after_import,
            )
        ]
        tasks = [finder._find_task_from_db(rows) for _ in range(2)]
        return any(task is not None for task in tasks)

    for folder in (originals, inside, around):
        assert not scanned(folder, delete_after_import=True), folder
        assert scanned(folder, delete_after_import=False), folder
    assert scanned(elsewhere, delete_after_import=True)

    # While that library cannot be read, its folders are unknown.
    with mock.patch(
        "pixlstash.utils.library_roots.read_vault_folder_roots",
        side_effect=LibraryError("test-induced vault read failure"),
    ):
        assert not scanned(elsewhere, delete_after_import=True)
        assert scanned(elsewhere, delete_after_import=False)

    # Its row says why. Deleting is turned on after the add, which the add's
    # check cannot see, and the folder is empty, so nothing is imported here.
    empty = _mkdir(originals, "empty")
    added = _add_import_folder(client, empty, "over-originals")
    assert added.status_code == 200, added.text

    def reason():
        rows = client.get("/import-folders").json()["folders"]
        return next(row["refused"] for row in rows if row["folder"] == empty)

    assert reason() is None
    changed = client.patch(
        f"/import-folders/{added.json()['id']}", json={"delete_after_import": True}
    )
    assert changed.status_code == 200, changed.text
    assert "Another library shows the pictures in this folder" in reason()


def test_other_libraries_folders_skip_the_open_library(server, workspace):
    """The open library's folders come from its open vault, so its vault file
    is not read a second time: a library's folder is its image_root, which is
    what the skip compares. Another library's vault file is read."""
    from pixlstash.utils import library_roots

    other = server.library_registry.create(
        os.path.join(workspace, "library-read-from-its-file"), "ReadFromFile"
    )
    with mock.patch.object(
        library_roots, "read_vault_folder_roots", return_value=[]
    ) as reader:
        library_roots.other_libraries_watch_and_reference_folders(
            server.library_registry, server.vault
        )
    read = {os.path.realpath(call.args[0]) for call in reader.call_args_list}
    assert os.path.realpath(server.vault.image_root) not in read
    assert os.path.realpath(other.path) in read


def test_a_reference_commit_refuses_a_folder_overlapping_a_library(
    client, server, workspace
):
    """#1223 item 2: the folder-structure commit registers reference folders
    through ``register_reference_folder``, not the route, and so skipped the
    route's refusal of a folder overlapping another registered library.
    """
    parent = _mkdir(workspace, "parent-of-commit-target-library")
    other = server.library_registry.create(
        os.path.join(parent, "commit-target-library"), "CommitTarget"
    )
    with pytest.raises(svc.CommitError, match="overlaps a library"):
        svc.register_reference_folder(server, _mkdir(other.path, "photos"))
    with pytest.raises(svc.CommitError, match="overlaps a library"):
        svc.register_reference_folder(server, parent)

    # Positive control: a folder in no other root is still registered.
    free = _mkdir(workspace, "free-commit-folder")
    assert svc.register_reference_folder(server, free).folder == os.path.realpath(free)


def test_a_library_may_not_overlap_a_watch_or_reference_folder(client, workspace):
    """The reverse rule (#1223): ``POST /libraries`` refuses a library inside,
    or around, one of this library's watch or reference folders, and the
    picker's inspection says so before the Add button is offered."""
    watched = _mkdir(workspace, "watch-holding-a-library")
    assert _add_import_folder(client, watched, "watch-holding").status_code == 200
    reference = _mkdir(workspace, "reference-holding-a-library")
    assert _add_reference_folder(client, reference, "ref-holding").status_code == 200

    around = _mkdir(workspace, "around-a-watch-folder")
    assert (
        _add_import_folder(
            client, _mkdir(around, "incoming"), "watch-in-around"
        ).status_code
        == 200
    )

    for folder in (
        _mkdir(watched, "library"),
        _mkdir(reference, "library"),
        around,
    ):
        inspected = client.get("/libraries/inspect", params={"path": folder})
        assert inspected.status_code == 200, inspected.text
        assert inspected.json()["can_add"] is False, inspected.json()
        refused = client.post("/libraries", json={"path": folder})
        assert refused.status_code == 409, refused.text
        assert "watch or reference folder" in refused.json().get("detail", "")

    # Positive control: a free folder is still added.
    free = _mkdir(workspace, "free-library-folder")
    assert client.post("/libraries", json={"path": free}).status_code == 201


def test_the_cli_library_verbs_apply_the_same_rule(client, server, workspace):
    """``libraries create`` and ``libraries attach`` call the registry directly,
    so the rule lives there rather than in ``POST /libraries`` (#1223)."""
    hub = server.hub.path
    unregistered_vault = _mkdir(workspace, "watched-parent-of-a-vault", "vault")
    made = server.library_registry.create(unregistered_vault)
    with server.hub.transaction() as conn:
        conn.execute("DELETE FROM library WHERE id = ?", (made.id,))
    watched = os.path.dirname(unregistered_vault)
    assert _add_import_folder(client, watched, "cli-watched").status_code == 200

    nested = os.path.join(watched, "created-by-the-cli")
    assert cli_main(["--hub", hub, "libraries", "create", nested]) != EXIT_OK
    assert not os.path.exists(os.path.join(nested, "vault.db"))
    assert cli_main(["--hub", hub, "libraries", "attach", unregistered_vault]) != (
        EXIT_OK
    )

    # Positive control: the CLI still creates a library in a free folder.
    free = os.path.join(workspace, "created-by-the-cli-freely")
    assert cli_main(["--hub", hub, "libraries", "create", free]) == EXIT_OK


def test_a_watch_folder_of_another_library_blocks_a_library_too(
    client, server, workspace
):
    """Every registered library's watch and reference folders count, read from
    its vault file, not only the active library's: a switch must not open a
    way around the rule, and the check must not depend on which vault is open.
    """
    other = server.library_registry.create(
        os.path.join(workspace, "library-with-its-own-watch-folder"), "OwnWatch"
    )
    their_watch = _mkdir(workspace, "watched-by-another-library")
    conn = sqlite3.connect(os.path.join(other.path, "vault.db"))
    try:
        conn.execute(
            "INSERT INTO import_folder (folder, label, delete_after_import) "
            "VALUES (?, ?, 0)",
            (their_watch, "theirs"),
        )
        conn.commit()
    finally:
        conn.close()

    refused = client.post("/libraries", json={"path": _mkdir(their_watch, "a-library")})
    assert refused.status_code == 409, refused.text
    assert "OwnWatch" in refused.json().get("detail", "")


def test_a_library_and_a_watch_folder_added_at_once_cannot_both_land(
    client, server, workspace, monkeypatch
):
    """The check and the write are one step (#1223). A library add paused just
    after its check, inside ``create``, must keep a watch folder around it
    waiting, and that watch folder must then be refused rather than accepted
    against the snapshot it read before the library existed."""
    watched = _mkdir(workspace, "raced-watch-folder")
    nested = _mkdir(watched, "raced-library")
    registry = server.library_registry
    original = registry.refuse_overlapping_watch_or_reference_folder
    checked, release = threading.Event(), threading.Event()
    calls = []

    def pausing_check(folder):
        original(folder)
        calls.append(folder)
        # The first call is the picker inspection, outside the lock; the second
        # is `create`'s own, under it.
        if len(calls) == 2:
            checked.set()
            release.wait(10)

    monkeypatch.setattr(
        registry, "refuse_overlapping_watch_or_reference_folder", pausing_check
    )
    results = {}
    adding_library = threading.Thread(
        target=lambda: results.update(
            library=client.post("/libraries", json={"path": nested})
        )
    )
    adding_watch = threading.Thread(
        target=lambda: results.update(
            watch=_add_import_folder(client, watched, "raced-watch")
        )
    )
    adding_library.start()
    try:
        assert checked.wait(10), "the library add never reached its check"
        adding_watch.start()
        adding_watch.join(0.5)
        assert adding_watch.is_alive(), (
            "the watch folder was written while a library add held its check"
        )
    finally:
        release.set()
        adding_library.join(10)
        if adding_watch.ident is not None:
            adding_watch.join(10)

    assert results["library"].status_code == 201, results["library"].text
    assert results["watch"].status_code == 409, results["watch"].text
