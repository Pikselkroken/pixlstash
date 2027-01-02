"""The first import runs against a temporary vault, not against ``vault.db``.

A folder holds ``vault.db`` only once the owner's answer took: a brand new empty
library, or a first import that finished. Everything before that - the indexing,
an abort, a crash - happens under a hidden temporary name, so a folder the owner
backed out of is left exactly as PixlStash found it.

See ``business/plans/pixlstash-temp-vault-first-import-plan.md``.
"""

import os
from types import SimpleNamespace

import pytest
from sqlmodel import select

from pixlstash.db_models.picture import Picture
from pixlstash.hub.bootstrap import _sweep_unfinished_imports
from pixlstash.hub.db import HubDatabase
from pixlstash.hub.registry import (
    LIBRARY_MADE_ENTRIES,
    TEMP_VAULT_FILENAME,
    VAULT_FILENAME,
    LibraryRegistry,
    remove_library_made_entries,
)
from pixlstash.services.library_switch_service import (
    LibrarySwitchError,
    LibrarySwitchService,
)
from pixlstash.services.folder_structure_commit_service import (
    LIBRARY_OWN_FOLDERS,
)
from pixlstash.utils.image_processing.image_utils import THUMBNAIL_DIR_NAME
from pixlstash.vault import Vault


def _index(vault, file_path: str) -> None:
    """One indexed picture, the way an import leaves them behind."""

    def write(session):
        session.add(Picture(file_path=file_path, pixel_sha="a" * 40))
        session.commit()

    vault.db.run_task(write)


def _indexed(vault) -> list[str]:
    return vault.db.run_immediate_read_task(
        lambda session: list(session.exec(select(Picture.file_path)).all())
    )


def test_the_default_is_still_vault_db(tmp_path):
    image_root = tmp_path / "library"
    with Vault(str(image_root), disable_background_workers=True):
        pass

    assert (image_root / VAULT_FILENAME).is_file()


def test_a_temporary_vault_leaves_no_vault_db_behind(tmp_path):
    """The whole point: nothing in the folder says "library" yet."""
    image_root = tmp_path / "folder-of-pictures"
    with Vault(
        str(image_root),
        disable_background_workers=True,
        db_filename=TEMP_VAULT_FILENAME,
    ) as vault:
        assert (image_root / TEMP_VAULT_FILENAME).is_file()
        assert not (image_root / VAULT_FILENAME).exists()
        # Usable as any vault is: the server serves the whole import from it.
        _index(vault, "holiday/one.jpg")

    assert not (image_root / VAULT_FILENAME).exists()


def test_a_promoted_temporary_vault_opens_under_its_new_name(tmp_path):
    """Close, rename, reopen - the promotion, at its smallest."""
    image_root = tmp_path / "library"
    with Vault(
        str(image_root),
        disable_background_workers=True,
        db_filename=TEMP_VAULT_FILENAME,
    ) as vault:
        _index(vault, "holiday/one.jpg")

    # The promotion moves one file. A -wal left behind by the close would mean
    # renaming the main database away from transactions that live in it.
    assert sorted(p.name for p in image_root.iterdir()) == [TEMP_VAULT_FILENAME]

    os.replace(image_root / TEMP_VAULT_FILENAME, image_root / VAULT_FILENAME)

    with Vault(str(image_root), disable_background_workers=True) as vault:
        assert _indexed(vault) == ["holiday/one.jpg"]


class TestPendingImportRegistration:
    """The hub row that says "this library only exists if the import finishes"."""

    @pytest.fixture
    def registry(self, tmp_path):
        hub = HubDatabase(str(tmp_path / "hub.db"))
        yield LibraryRegistry(hub)
        hub.close()

    def test_creating_one_writes_no_vault_db(self, registry, tmp_path):
        folder = tmp_path / "folder-of-pictures"
        folder.mkdir()

        library = registry.create(str(folder), "Holiday", pending_import=True)

        assert library.pending_import_at is not None
        assert (folder / TEMP_VAULT_FILENAME).is_file()
        assert not (folder / VAULT_FILENAME).exists()
        # Everything that opens this library follows the mark to the right file.
        assert library.vault_path == str(folder / TEMP_VAULT_FILENAME)
        assert library.is_reachable

    def test_an_ordinary_create_is_unchanged(self, registry, tmp_path):
        folder = tmp_path / "empty-library"
        folder.mkdir()

        library = registry.create(str(folder), "Fresh")

        assert library.pending_import_at is None
        assert (folder / VAULT_FILENAME).is_file()
        assert not (folder / TEMP_VAULT_FILENAME).exists()

    def test_it_is_hidden_from_what_the_owner_is_shown(self, registry, tmp_path):
        folder = tmp_path / "folder-of-pictures"
        folder.mkdir()
        registry.create(str(folder), "Holiday", pending_import=True)

        assert registry.list_libraries(include_pending_import=False) == []
        # But not from the checks that ask whether a folder is spoken for: the
        # folder is as taken as any other library's while the import runs.
        assert [lib.name for lib in registry.list_libraries()] == ["Holiday"]
        inside = folder / "summer"
        assert [lib.name for lib in registry.overlapping(str(inside))] == ["Holiday"]

    def test_finishing_it_flips_the_row_to_the_permanent_name(self, registry, tmp_path):
        folder = tmp_path / "folder-of-pictures"
        folder.mkdir()
        library = registry.create(str(folder), "Holiday", pending_import=True)
        os.replace(folder / TEMP_VAULT_FILENAME, folder / VAULT_FILENAME)

        finished = registry.finish_pending_import(library.id)

        assert finished.pending_import_at is None
        assert finished.vault_path == str(folder / VAULT_FILENAME)
        assert [
            lib.name for lib in registry.list_libraries(include_pending_import=False)
        ] == ["Holiday"]

    def test_the_switch_opens_one_under_its_temporary_name(self, registry, tmp_path):
        """It must stay openable: it is the library the owner just pointed at.

        Hidden from the listings is the whole of "not switchable to". Refusing
        to *open* one would make a folder of pictures impossible to set up,
        because the import that promotes it runs against this very vault.

        Built on an uninitialised instance deliberately: `_revalidate` reads
        only `self._server.hub`, and a real Server costs 1.35 s to assert a
        path.
        """
        folder = tmp_path / "folder-of-pictures"
        folder.mkdir()
        library = registry.create(str(folder), "Holiday", pending_import=True)
        service = LibrarySwitchService.__new__(LibrarySwitchService)
        service._server = SimpleNamespace(hub=object())

        opened = service._revalidate(library)

        assert str(opened) == library.path
        assert opened.library.vault_filename == TEMP_VAULT_FILENAME

    def test_the_switch_still_refuses_one_whose_file_is_gone(self, registry, tmp_path):
        """So the check above is not passing for want of looking."""
        folder = tmp_path / "folder-of-pictures"
        folder.mkdir()
        library = registry.create(str(folder), "Holiday", pending_import=True)
        os.remove(folder / TEMP_VAULT_FILENAME)
        service = LibrarySwitchService.__new__(LibrarySwitchService)
        service._server = SimpleNamespace(hub=object())

        with pytest.raises(LibrarySwitchError, match="no longer looks like"):
            service._revalidate(library)


class TestTheStartupSweep:
    """A crash mid-import must end like the abort it effectively was."""

    @pytest.fixture
    def registry(self, tmp_path):
        hub = HubDatabase(str(tmp_path / "hub.db"))
        yield LibraryRegistry(hub)
        hub.close()

    def test_an_import_that_never_finished_gives_the_folder_back(
        self, registry, tmp_path
    ):
        folder = tmp_path / "folder-of-pictures"
        folder.mkdir()
        (folder / "beach.jpg").write_bytes(b"a picture")
        library = registry.create(str(folder), "Holiday", pending_import=True)
        (folder / THUMBNAIL_DIR_NAME).mkdir()
        (folder / "snapshots").mkdir()

        _sweep_unfinished_imports(registry)

        assert sorted(p.name for p in folder.iterdir()) == ["beach.jpg"]
        assert registry.by_uuid(library.uuid) is None

    def test_a_token_made_during_the_only_import_does_not_stop_the_start(
        self, registry, tmp_path
    ):
        """No other library is left to move it to, so it goes as well."""
        folder = tmp_path / "folder-of-pictures"
        folder.mkdir()
        library = registry.create(str(folder), "Holiday", pending_import=True)
        with registry._hub.transaction() as conn:
            conn.execute("INSERT INTO user (id, username) VALUES (1, 'owner')")
            conn.execute(
                "INSERT INTO usertoken (user_id, library_uuid, token_hash, "
                "description, scope, all_libraries, created_at) VALUES "
                "(1, ?, 'example-hash', 'covers all', 'ALL', 1, '2026-12-27')",
                (library.uuid,),
            )

        _sweep_unfinished_imports(registry)

        assert registry.by_uuid(library.uuid) is None

    def test_an_unfinished_row_naming_someone_elses_folder_deletes_nothing(
        self, registry, tmp_path
    ):
        """A row a restored archive carried in: no temporary database is in its
        folder, so the folder is not one this import made, and nothing in it is
        removed - the folders, the WAL and the pictures alike."""
        folder = tmp_path / "someone-elses"
        folder.mkdir()
        (folder / "beach.jpg").write_bytes(b"a picture")
        library = registry.create(str(folder), "Holiday", pending_import=True)
        os.remove(folder / TEMP_VAULT_FILENAME)
        owned_names = ("snapshots", "tmp", ".staging", THUMBNAIL_DIR_NAME)
        for name in owned_names:
            (folder / name).mkdir()
        # The WAL the sweep would delete for this row: named for the temporary
        # database, which is what a pending row's vault_filename is.
        (folder / f"{TEMP_VAULT_FILENAME}-wal").write_bytes(b"wal")

        _sweep_unfinished_imports(registry)

        for name in owned_names:
            assert (folder / name).is_dir(), name
        assert (folder / f"{TEMP_VAULT_FILENAME}-wal").read_bytes() == b"wal"
        assert (folder / "beach.jpg").is_file()
        assert registry.by_uuid(library.uuid) is None, "the row is still dropped"

    def test_the_cleanup_refuses_a_folder_without_the_temporary_database(
        self, registry, tmp_path
    ):
        """The chokepoint, called directly: the temporary database is the proof."""
        folder = tmp_path / "no-database-here"
        folder.mkdir()
        library = registry.create(str(folder), "Holiday", pending_import=True)
        os.remove(folder / TEMP_VAULT_FILENAME)
        (folder / "tmp").mkdir()

        remove_library_made_entries(library)

        assert (folder / "tmp").is_dir()

    def test_a_restore_registers_only_the_restored_library(self, registry, tmp_path):
        """A restore takes only the restored library's own registration. An
        archived row for another folder - here one holding a vault.db, which the
        sweep would mark finished - never reaches the live hub, so the sweep has
        nothing to act on in that folder."""
        from pixlstash.hub.db import HubDatabase as _Hub
        from pixlstash.hub.registry import LibraryRegistry as _Registry
        from pixlstash.services.library_restore_service import _point_hub_at

        archive_path = str(tmp_path / "archive-hub.db")
        archive_hub = _Hub(archive_path)
        archive = _Registry(archive_hub)
        restored_dir = tmp_path / "restored"
        restored_dir.mkdir()
        restored = archive.create(str(restored_dir), "Restored")
        foreign_dir = tmp_path / "foreign"
        foreign_dir.mkdir()
        archive.create(str(foreign_dir), "Foreign", pending_import=True)
        os.replace(foreign_dir / TEMP_VAULT_FILENAME, foreign_dir / VAULT_FILENAME)
        (foreign_dir / "snapshots").mkdir()
        archive_hub.close()

        _point_hub_at(
            archive_path,
            SimpleNamespace(
                library_uuid=restored.uuid,
                library_folder=str(restored_dir),
                config_dir=str(tmp_path / "no-live-hub-here"),
            ),
        )
        live = _Registry(_Hub(archive_path))
        assert [
            library.uuid for library in live.list_libraries(include_detached=True)
        ] == [restored.uuid], "the foreign registration is not carried over"
        assert live.by_uuid(restored.uuid).is_active

        _sweep_unfinished_imports(live)

        assert (foreign_dir / VAULT_FILENAME).is_file()
        assert (foreign_dir / "snapshots").is_dir()

    def test_a_restore_keeps_the_live_registrations_it_does_not_replace(
        self, registry, tmp_path
    ):
        """The live hub holds two libraries. Restoring a third from an archive
        leaves both exactly as they were, adds nothing from the archive beyond the
        restored library, and makes the restored one the active one."""
        from pixlstash.hub.db import HubDatabase as _Hub
        from pixlstash.hub.registry import LibraryRegistry as _Registry
        from pixlstash.services.library_restore_service import _point_hub_at

        live_a = registry.create(str(tmp_path / "live-a"), "Alpha")
        live_b = registry.create(str(tmp_path / "live-b"), "Beta")
        before = {
            lib.uuid: (lib.name, lib.path, lib.attached, lib.notes)
            for lib in (live_a, live_b)
        }

        archive_path = str(tmp_path / "archive-hub.db")
        archive_hub = _Hub(archive_path)
        archive = _Registry(archive_hub)
        restored_dir = tmp_path / "restored"
        restored_dir.mkdir()
        restored = archive.create(str(restored_dir), "Restored")
        foreign_dir = tmp_path / "foreign"
        foreign_dir.mkdir()
        foreign = archive.create(str(foreign_dir), "Foreign")
        archive_hub.close()

        _point_hub_at(
            archive_path,
            SimpleNamespace(
                library_uuid=restored.uuid,
                library_folder=str(restored_dir),
                config_dir=str(tmp_path),
            ),
        )

        live = _Registry(_Hub(archive_path))
        libraries = {
            lib.uuid: lib for lib in live.list_libraries(include_detached=True)
        }
        assert set(libraries) == {restored.uuid, *before}, (
            "only the restored one is added"
        )
        for uuid, (name, path, attached, notes) in before.items():
            kept = libraries[uuid]
            assert (kept.name, kept.path, kept.attached, kept.notes) == (
                name,
                path,
                attached,
                notes,
            ), "a live registration is unchanged"
            assert not kept.is_active
        assert libraries[restored.uuid].is_active
        assert foreign.uuid not in libraries, "no archive row beyond the restored one"

    def test_a_raw_sqlite_error_while_staging_the_hub_is_a_restore_error(
        self, tmp_path, monkeypatch
    ):
        """A raw database error inside the staged write must reach the caller as
        RestoreError, which is what makes perform_restore withdraw the folder it
        published. Injected here: the carry-over raises sqlite3.OperationalError."""
        import sqlite3

        from pixlstash.hub.db import HubDatabase as _Hub
        from pixlstash.hub.registry import LibraryRegistry as _Registry
        from pixlstash.services import library_restore_service as restore_module
        from pixlstash.services.library_restore_service import RestoreError

        archive_path = str(tmp_path / "archive-hub.db")
        archive_hub = _Hub(archive_path)
        restored_dir = tmp_path / "restored"
        restored_dir.mkdir()
        restored = _Registry(archive_hub).create(str(restored_dir), "Restored")
        archive_hub.close()

        def _broken(*args, **kwargs):
            raise sqlite3.OperationalError("injected write failure")

        monkeypatch.setattr(restore_module, "_carry_live_registrations", _broken)
        with pytest.raises(RestoreError, match="could not be written"):
            restore_module._point_hub_at(
                archive_path,
                SimpleNamespace(
                    library_uuid=restored.uuid,
                    library_folder=str(restored_dir),
                    config_dir=str(tmp_path / "no-live-hub-here"),
                ),
            )

    def test_a_restore_refuses_a_name_a_live_library_already_has(
        self, registry, tmp_path
    ):
        """Refused before anything is installed: the restored library cannot take
        a name a live registration already carries."""
        from pixlstash.hub.db import HubDatabase as _Hub
        from pixlstash.hub.registry import LibraryRegistry as _Registry
        from pixlstash.services.library_restore_service import (
            RestoreError,
            _point_hub_at,
        )

        registry.create(str(tmp_path / "live-clash"), "Restored")
        archive_path = str(tmp_path / "archive-hub.db")
        archive_hub = _Hub(archive_path)
        archive = _Registry(archive_hub)
        restored_dir = tmp_path / "restored"
        restored_dir.mkdir()
        restored = archive.create(str(restored_dir), "Restored")
        archive_hub.close()

        with pytest.raises(RestoreError, match="already registered"):
            _point_hub_at(
                archive_path,
                SimpleNamespace(
                    library_uuid=restored.uuid,
                    library_folder=str(restored_dir),
                    config_dir=str(tmp_path),
                ),
            )

    def test_a_previous_librarys_folders_survive_the_sweep(self, registry, tmp_path):
        folder = tmp_path / "restored"
        (folder / "snapshots").mkdir(parents=True)
        (folder / "snapshots" / "old.sqlite.zst").write_bytes(b"history")
        (folder / "beach.jpg").write_bytes(b"a picture")
        library = registry.create(str(folder), "Restored", pending_import=True)
        assert library.pending_import_kept == ("snapshots",)
        (folder / THUMBNAIL_DIR_NAME).mkdir()

        _sweep_unfinished_imports(registry)

        assert (folder / "snapshots" / "old.sqlite.zst").read_bytes() == b"history"
        assert not (folder / THUMBNAIL_DIR_NAME).exists(), "this one was ours"
        assert registry.by_uuid(library.uuid) is None

    def test_start_up_registration_records_them_too(self, registry, tmp_path):
        """The desktop's first run registers through start-up, not `create`."""
        folder = tmp_path / "restored"
        (folder / ".pixlstash-thumbnails").mkdir(parents=True)

        library = registry.register_pending(str(folder), pending_import=True)

        assert library.pending_import_kept == (".pixlstash-thumbnails",)

    def test_a_revived_row_takes_this_imports_pending_state(self, registry, tmp_path):
        """A pending folder has no fingerprint, so it revives any detached row
        without one; the row must describe this attempt, not the last."""
        registry.create(str(tmp_path / "first"), "First")  # stays active
        folder = tmp_path / "folder-of-pictures"
        folder.mkdir()
        earlier = registry.create(str(folder), "Holiday", pending_import=True)
        assert earlier.pending_import_kept == ()
        registry.detach(earlier.id)
        os.remove(folder / TEMP_VAULT_FILENAME)
        # Appeared after the first attempt: not this import's to delete either.
        (folder / "snapshots").mkdir()

        again = registry.create(str(folder), "Holiday", pending_import=True)

        assert again.uuid == earlier.uuid, "revived, not re-registered"
        assert again.pending_import_kept == ("snapshots",)
        assert again.is_reachable

    def test_a_revived_real_library_becomes_pending_when_imported_into(
        self, registry, tmp_path
    ):
        """Without the mark the row would name a vault.db that is not there."""
        registry.create(str(tmp_path / "first"), "First")  # stays active
        folder = tmp_path / "old-library"
        folder.mkdir()
        old = registry.create(str(folder), "Old")
        assert old.vault_uuid is None, "the revival needs a row with no fingerprint"
        registry.detach(old.id)
        os.remove(folder / VAULT_FILENAME)

        again = registry.create(str(folder), "Old", pending_import=True)

        assert again.uuid == old.uuid
        assert again.pending_import_at is not None
        assert again.vault_path == str(folder / TEMP_VAULT_FILENAME)
        assert again.is_reachable

    def test_a_row_that_never_recorded_them_keeps_everything(self, registry, tmp_path):
        """A pending row from before the record: nothing is assumed ours."""
        folder = tmp_path / "folder-of-pictures"
        folder.mkdir()
        library = registry.create(str(folder), "Holiday", pending_import=True)
        with registry._hub.transaction() as conn:
            conn.execute(
                "UPDATE library SET pending_import_kept = NULL WHERE id = ?",
                (library.id,),
            )
        (folder / "snapshots").mkdir()

        _sweep_unfinished_imports(registry)

        assert (folder / "snapshots").is_dir()
        assert not (folder / TEMP_VAULT_FILENAME).exists()

    def test_a_rename_that_landed_before_the_crash_is_just_finished(
        self, registry, tmp_path
    ):
        """The mark is stale, not the library: it is real and must be kept."""
        folder = tmp_path / "folder-of-pictures"
        folder.mkdir()
        library = registry.create(str(folder), "Holiday", pending_import=True)
        os.replace(folder / TEMP_VAULT_FILENAME, folder / VAULT_FILENAME)

        _sweep_unfinished_imports(registry)

        swept = registry.by_uuid(library.uuid)
        assert swept is not None, "a real library must never be swept away"
        assert swept.pending_import_at is None
        assert (folder / VAULT_FILENAME).is_file()

    def test_an_ordinary_library_is_left_alone(self, registry, tmp_path):
        folder = tmp_path / "library"
        folder.mkdir()
        (folder / "kept.jpg").write_bytes(b"a picture")
        library = registry.create(str(folder), "Real")
        (folder / THUMBNAIL_DIR_NAME).mkdir()

        _sweep_unfinished_imports(registry)

        assert registry.by_uuid(library.uuid) is not None
        assert (folder / VAULT_FILENAME).is_file()
        assert (folder / THUMBNAIL_DIR_NAME).is_dir(), "not ours to clean up"


def test_the_made_entries_list_agrees_with_the_thumbnail_cache_it_names():
    """`.pixlstash-thumbnails` is spelled out in two modules; they must match.

    `hub.registry` cannot import `image_utils` - that module pulls in OpenCV
    and PIL, and the registry is on the CLI's and start-up's path - so the name
    is repeated there deliberately. A rename that missed one copy would leave
    every discarded import's thumbnail cache sitting in the owner's folder,
    silently, with every test still green.
    """
    assert THUMBNAIL_DIR_NAME in LIBRARY_MADE_ENTRIES


def test_every_folder_a_walk_prunes_is_one_a_discard_removes():
    """The narrower list is derived, so this is a check that it stayed derived."""
    assert set(LIBRARY_OWN_FOLDERS) <= set(LIBRARY_MADE_ENTRIES)
