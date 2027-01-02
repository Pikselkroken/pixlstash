"""Backing a library up, and the honesty the output owes the user.

Three properties carry this feature: the copy is consistent even while the
library is open, the archive contains the hub and says so, and it does **not**
contain reference folders and says that too. The last one is the failure users
would otherwise discover only when restoring.
"""

import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import tarfile

import pytest
import zstandard

from pixlstash import trusted_sqlite
from pixlstash.hub.db import HubDatabase
from pixlstash.hub.registry import LibraryRegistry
from pixlstash.services import library_backup_service as backup_module
from pixlstash.services import model_mover as mover_module
from pixlstash.services.library_backup_service import BackupError, create_backup
from pixlstash.utils.service.share_copies import SHARE_LINKS_DIRNAME


def make_vault(folder, *, pictures=3, reference_folders=()):
    """Build a vault-shaped database with some images beside it."""
    os.makedirs(folder, exist_ok=True)
    os.chmod(folder, 0o700)
    conn = sqlite3.connect(os.path.join(folder, "vault.db"))
    conn.execute("CREATE TABLE alembic_version (version_num TEXT NOT NULL)")
    conn.execute(
        "INSERT INTO alembic_version VALUES ('0100_add_pending_score_invalidation')"
    )
    conn.execute("CREATE TABLE picture (id INTEGER PRIMARY KEY, file_path TEXT)")
    for index in range(pictures):
        conn.execute("INSERT INTO picture (file_path) VALUES (?)", (f"{index}.png",))
    conn.execute("CREATE TABLE referencefolder (id INTEGER PRIMARY KEY, folder TEXT)")
    for path in reference_folders:
        conn.execute("INSERT INTO referencefolder (folder) VALUES (?)", (path,))
    conn.commit()
    conn.close()

    for index in range(pictures):
        with open(os.path.join(folder, f"{index}.png"), "wb") as handle:
            handle.write(b"not really a png")
    return folder


def add_project_upload(folder, name="projects/3/attachments/brief.png"):
    """Upload a file to a project, beside a web link, which has no file."""
    path = Path(folder, name)
    path.parent.mkdir(parents=True)
    path.write_bytes(b"the owner's")
    conn = sqlite3.connect(os.path.join(folder, "vault.db"))
    conn.execute(
        "CREATE TABLE projectattachment (id INTEGER PRIMARY KEY, stored_path TEXT)"
    )
    conn.executemany(
        "INSERT INTO projectattachment (stored_path) VALUES (?)", [(name,), ("",)]
    )
    conn.commit()
    conn.close()


@pytest.fixture
def registry(tmp_path):
    hub = HubDatabase(str(tmp_path / "hub.db"))
    yield LibraryRegistry(hub)
    hub.close()


@pytest.fixture
def library(registry, tmp_path):
    return registry.attach(make_vault(str(tmp_path / "library")), "Family Photos")


def read_archive(path):
    """Return ``{arcname: bytes}`` for a .tar.zst or .tar archive."""
    if path.endswith(".zst"):
        with open(path, "rb") as raw:
            data = zstandard.ZstdDecompressor().stream_reader(raw).read()
        import io

        fileobj = io.BytesIO(data)
        tar = tarfile.open(fileobj=fileobj, mode="r")
    else:
        tar = tarfile.open(path, "r")
    try:
        return {
            member.name: tar.extractfile(member).read()
            for member in tar.getmembers()
            if member.isfile()
        }
    finally:
        tar.close()


class TestWhatIsInTheArchive:
    def test_it_holds_the_database_the_images_and_the_hub(
        self, registry, library, tmp_path
    ):
        result = create_backup(
            library, str(tmp_path / "out.tar.zst"), registry.hub_path
        )

        entries = read_archive(result.path)
        assert "vault.db" in entries
        assert "hub.db" in entries, "credentials must be recoverable with the pictures"
        assert "manifest.json" in entries
        assert sum(1 for name in entries if name.startswith("images/")) == 3

    def test_the_manifest_records_what_this_is(self, registry, library, tmp_path):
        result = create_backup(
            library, str(tmp_path / "out.tar.zst"), registry.hub_path
        )

        manifest = json.loads(read_archive(result.path)["manifest.json"])
        assert manifest["library_uuid"] == library.uuid
        assert manifest["library_name"] == "Family Photos"
        assert manifest["picture_count"] == 3
        assert manifest["vault_revision"] == "0100_add_pending_score_invalidation"
        assert manifest["contains_hub"] is True

    def test_a_prepositioned_writable_wal_sidecar_is_reported(
        self, registry, library, tmp_path, caplog
    ):
        """A loose-mode sidecar is warned about; the backup still runs."""
        Path(os.path.join(library.path, "vault.db-wal")).write_bytes(b"junk")
        os.chmod(os.path.join(library.path, "vault.db-wal"), 0o666)
        destination = tmp_path / "out.tar.zst"

        create_backup(library, str(destination), registry.hub_path)

        assert any(
            "group/world-writable" in record.message and record.levelname == "WARNING"
            for record in caplog.records
        )
        assert destination.exists()

    def test_a_real_live_wal_is_captured_but_not_archived_raw(
        self, registry, library, tmp_path
    ):
        vault_path = os.path.join(library.path, "vault.db")
        writer = sqlite3.connect(vault_path)
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute(
            "INSERT INTO picture (file_path) VALUES ('committed-in-wal.png')"
        )
        with open(os.path.join(library.path, "committed-in-wal.png"), "wb") as image:
            image.write(b"committed image")
        writer.commit()
        wal_path = vault_path + "-wal"
        assert os.path.exists(wal_path)
        os.chmod(wal_path, 0o600)
        try:
            result = create_backup(
                library, str(tmp_path / "live-wal.tar.zst"), registry.hub_path
            )
        finally:
            writer.close()

        entries = read_archive(result.path)
        assert not any("vault.db-wal" in name for name in entries)
        assert not any(name == "images/vault.db" for name in entries)
        extracted = tmp_path / "live-wal-vault.db"
        extracted.write_bytes(entries["vault.db"])
        conn = sqlite3.connect(extracted)
        try:
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM picture "
                    "WHERE file_path='committed-in-wal.png'"
                ).fetchone()[0]
                == 1
            )
        finally:
            conn.close()

    def test_metadata_only_skips_the_images(self, registry, library, tmp_path):
        result = create_backup(
            library,
            str(tmp_path / "meta.tar.zst"),
            registry.hub_path,
            metadata_only=True,
        )

        entries = read_archive(result.path)
        assert "vault.db" in entries
        assert not any(name.startswith("images/") for name in entries)
        assert result.metadata_only is True

    def test_an_uncompressed_archive_is_a_plain_tar(self, registry, library, tmp_path):
        result = create_backup(
            library, str(tmp_path / "plain.tar"), registry.hub_path, compress=False
        )

        assert tarfile.is_tarfile(result.path)
        assert "vault.db" in read_archive(result.path)

    @pytest.mark.parametrize("compress", [True, False])
    def test_a_file_with_two_names_is_stored_under_both(
        self, registry, library, tmp_path, compress
    ):
        """tar stores a second name as a link, which no released restore reads."""
        original = os.path.join(library.path, "0.png")
        os.link(original, os.path.join(library.path, "twin.png"))
        result = create_backup(
            library, str(tmp_path / "out"), registry.hub_path, compress=compress
        )

        # ``read_archive`` holds the regular members only.
        entries = read_archive(result.path)
        assert entries["images/0.png"] == b"not really a png"
        assert entries["images/twin.png"] == b"not really a png"

    def test_the_folder_of_dragged_pictures_is_left_out(
        self, registry, library, tmp_path
    ):
        """It holds second names of the originals, for up to one whole view."""
        assert backup_module._SHARE_LINKS_DIR == SHARE_LINKS_DIRNAME
        batch = os.path.join(library.path, SHARE_LINKS_DIRNAME, "ab" * 16)
        os.makedirs(batch)
        os.link(
            os.path.join(library.path, "0.png"), os.path.join(batch, "PixlStash.png")
        )
        result = create_backup(library, str(tmp_path / "out"), registry.hub_path)

        assert not [name for name in read_archive(result.path) if "share" in name]


class TestLegacySnapshotIdentity:
    """A backup must never carry pre-hub credentials out of the machine.

    ``_library_files`` packages ``snapshots/**`` verbatim and ``_DATABASE_FILES``
    excludes only the root-level vault, so an archive that still holds the old
    ``user`` / ``usertoken`` rows would travel inside the tarball. The
    restore-path scrub cannot help: nothing materializes these archives here,
    they are copied as bytes. Now that the scrub runs in the background rather
    than before the listening socket, a backup can genuinely race it.
    """

    @staticmethod
    def _legacy_snapshot(library, marker):
        """Register one unscrubbed legacy archive containing *marker*."""
        snapshots = os.path.join(library.path, "snapshots")
        os.makedirs(snapshots, exist_ok=True)
        archive = os.path.join(snapshots, "legacy.sqlite")
        conn = sqlite3.connect(archive)
        conn.execute("CREATE TABLE user (id INTEGER PRIMARY KEY, password_hash TEXT)")
        conn.execute("INSERT INTO user (password_hash) VALUES (?)", (marker,))
        conn.execute("CREATE TABLE usertoken (id INTEGER PRIMARY KEY, token_hash TEXT)")
        conn.execute("INSERT INTO usertoken (token_hash) VALUES (?)", (marker,))
        conn.commit()
        conn.close()

        vault = sqlite3.connect(os.path.join(library.path, "vault.db"))
        vault.execute(
            "CREATE TABLE snapshot (id INTEGER PRIMARY KEY, relative_path TEXT, "
            "byte_size INTEGER, identity_scrubbed_at TIMESTAMP)"
        )
        vault.execute(
            "INSERT INTO snapshot (id, relative_path, byte_size) "
            "VALUES (1, 'snapshots/legacy.sqlite', 0)"
        )
        vault.commit()
        vault.close()
        return archive

    def test_backup_scrubs_outstanding_archives_before_packaging_them(
        self, registry, library, tmp_path
    ):
        marker = b"BACKUP-MUST-NOT-CARRY-THIS-4f21"
        self._legacy_snapshot(library, marker.decode())

        result = create_backup(
            library, str(tmp_path / "out.tar.zst"), registry.hub_path
        )

        entries = read_archive(result.path)
        packaged = [name for name in entries if "snapshots/" in name]
        assert packaged, "the archive should still be included, just scrubbed"
        for name in packaged:
            assert marker not in entries[name], (
                f"{name} carried pre-hub credentials out of the machine"
            )
        # The scrub is recorded, so the background finder does not redo it.
        vault = sqlite3.connect(os.path.join(library.path, "vault.db"))
        outstanding = vault.execute(
            "SELECT COUNT(*) FROM snapshot WHERE identity_scrubbed_at IS NULL"
        ).fetchone()[0]
        vault.close()
        assert outstanding == 0

    def test_a_failed_scrub_refuses_to_publish(
        self, registry, library, tmp_path, monkeypatch
    ):
        """Better no backup than one holding credentials."""
        import pixlstash.services.library_backup_service as backup_module
        from pixlstash.services.portable_identity import PortableIdentityScrubError

        self._legacy_snapshot(library, "UNSCRUBBABLE-9c02")
        destination = tmp_path / "refused.tar.zst"

        def explode(*_args, **_kwargs):
            raise PortableIdentityScrubError("injected scrub failure")

        monkeypatch.setattr(backup_module, "sanitize_historical_snapshots", explode)

        with pytest.raises(BackupError, match="stale owner credentials"):
            create_backup(library, str(destination), registry.hub_path)

        assert not destination.exists()


class TestConsistencyAndSafety:
    def test_missing_internal_picture_refuses_to_publish(
        self, registry, library, tmp_path
    ):
        os.remove(os.path.join(library.path, "1.png"))
        destination = tmp_path / "missing.tar.zst"

        with pytest.raises(BackupError, match="missing from the backup payload"):
            create_backup(library, str(destination), registry.hub_path)

        assert not destination.exists()

    @pytest.mark.parametrize(
        "purged",
        [
            pytest.param(["1.png"], id="picture"),
            pytest.param(["projects/3/attachments/brief.png"], id="project-upload"),
            pytest.param(
                ["training/run.safetensors", "vault.db"],
                id="unplugged",
                marks=pytest.mark.skipif(
                    os.name == "nt", reason="Windows does not delete an open database"
                ),
            ),
        ],
    )
    def test_picture_purged_between_collection_and_stream_refuses_to_publish(
        self, registry, library, tmp_path, monkeypatch, purged
    ):
        import pixlstash.services.library_backup_service as backup_module

        add_project_upload(library.path)
        os.mkdir(os.path.join(library.path, "training"))
        Path(library.path, "training", "run.safetensors").write_bytes(b"a checkpoint")
        destination = tmp_path / "purged-during-backup.tar.zst"
        real_write = backup_module._write_archive

        def purge_then_write(*args):
            for name in purged:
                os.remove(os.path.join(library.path, name))
            return real_write(*args)

        monkeypatch.setattr(backup_module, "_write_archive", purge_then_write)
        with pytest.raises(BackupError, match="Could not read backup payload"):
            create_backup(library, str(destination), registry.hub_path)

        assert not destination.exists()
        assert not list(tmp_path.glob(".pixlstash-backup-*.tmp"))

    @pytest.mark.parametrize(
        ("step", "gone"),
        [
            pytest.param("_library_files", "projects/3", id="before-the-walk"),
            pytest.param("_validate_regular_directory", "projects/3", id="project"),
            pytest.param("_validate_regular_directory", "projects", id="projects"),
        ],
    )
    def test_a_project_deleted_after_the_catalogue_was_copied_refuses_to_publish(
        self, registry, library, tmp_path, monkeypatch, step, gone
    ):
        """The copied catalogue still names the upload the archive would lack."""
        add_project_upload(library.path)
        gone = os.path.join(library.path, *gone.split("/"))
        real_step = getattr(backup_module, step)

        def step_after_the_delete(path, *args, **kwargs):
            if path in (gone, library.path):
                shutil.rmtree(gone)
            return real_step(path, *args, **kwargs)

        monkeypatch.setattr(backup_module, step, step_after_the_delete)
        destination = tmp_path / "project-deleted.tar.zst"
        with pytest.raises(BackupError, match="missing from the backup payload"):
            create_backup(library, str(destination), registry.hub_path)

        assert not destination.exists()

    @pytest.mark.parametrize(
        ("remove_at", "after_check"),
        [
            pytest.param("library payload", False, id="while-listing"),
            pytest.param("backup payload", False, id="before-its-turn"),
            pytest.param("backup payload", True, id="on-its-turn"),
        ],
    )
    def test_a_file_pixlstash_removes_meanwhile_is_left_out(
        self, registry, library, tmp_path, monkeypatch, caplog, remove_at, after_check
    ):
        """An open library still drops old snapshots, caches and temp files."""
        removed = [
            os.path.join(library.path, *name.split("/"))
            for name in (
                ".thumb-x1.webp",
                "snapshots/old.sqlite.zst",
                ".pixlstash-thumbnails/7.webp",
                "tmp/face_thumbnails/1.png",
            )
        ]
        for path in removed:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            Path(path).write_bytes(b"PixlStash's own")
        real_check = backup_module._validate_regular_file

        def check_while_pixlstash_works(path, *, label):
            due = path in removed and label == remove_at
            if due and not after_check:
                os.remove(path)
            info = real_check(path, label=label)
            if due:
                os.remove(path)
            return info

        monkeypatch.setattr(
            backup_module, "_validate_regular_file", check_while_pixlstash_works
        )

        result = create_backup(
            library, str(tmp_path / "out.tar.zst"), registry.hub_path
        )

        entries = read_archive(result.path)
        assert sorted(entries) == [
            "hub.db",
            "images/0.png",
            "images/1.png",
            "images/2.png",
            "manifest.json",
            "vault.db",
        ]
        assert result.file_count == len(entries)
        for path in removed:
            assert f"Backup leaves out {path}" in caplog.text

    def test_stream_failure_leaves_no_final_and_retry_succeeds(
        self, registry, library, tmp_path, monkeypatch
    ):
        destination = tmp_path / "retryable.tar.zst"
        real_add = tarfile.TarFile.add
        calls = 0

        def fail_midstream(tar, *args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("injected archive read failure")
            return real_add(tar, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(tarfile.TarFile, "add", fail_midstream)
            with pytest.raises(BackupError, match="injected archive read failure"):
                create_backup(library, str(destination), registry.hub_path)

        assert not destination.exists()
        assert not list(tmp_path.glob(".pixlstash-backup-*.tmp"))
        assert create_backup(library, str(destination), registry.hub_path).path == str(
            destination
        )

    def test_publication_fsync_failure_removes_final_and_allows_retry(
        self, registry, library, tmp_path, monkeypatch
    ):
        import pixlstash.services.library_backup_service as backup_module

        destination = tmp_path / "publication-fsync.tar.zst"
        real_fsync_directory = backup_module._fsync_directory
        failed = False

        def fail_first(directory):
            nonlocal failed
            if not failed:
                failed = True
                raise BackupError("injected directory fsync failure")
            return real_fsync_directory(directory)

        with monkeypatch.context() as patch:
            patch.setattr(backup_module, "_fsync_directory", fail_first)
            with pytest.raises(BackupError, match="injected directory fsync"):
                create_backup(library, str(destination), registry.hub_path)

        assert not destination.exists()
        assert create_backup(library, str(destination), registry.hub_path).path == str(
            destination
        )

    def test_symlinked_payload_is_refused(self, registry, library, tmp_path):
        target = tmp_path / "outside.png"
        target.write_bytes(b"outside")
        os.remove(os.path.join(library.path, "1.png"))
        os.symlink(target, os.path.join(library.path, "1.png"))
        destination = tmp_path / "symlink-payload.tar.zst"

        with pytest.raises(BackupError, match="symlinked library payload"):
            create_backup(library, str(destination), registry.hub_path)

        assert not destination.exists()

    def test_the_archived_database_is_readable_and_complete(
        self, registry, library, tmp_path
    ):
        """VACUUM INTO gives a real database, not a byte copy of a live file."""
        result = create_backup(
            library, str(tmp_path / "out.tar.zst"), registry.hub_path
        )

        extracted = tmp_path / "extracted.db"
        extracted.write_bytes(read_archive(result.path)["vault.db"])
        conn = sqlite3.connect(str(extracted))
        try:
            assert conn.execute("SELECT COUNT(*) FROM picture").fetchone()[0] == 3
            assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        finally:
            conn.close()

    def test_backing_up_does_not_modify_the_library(self, registry, library, tmp_path):
        vault = os.path.join(library.path, "vault.db")
        before = Path(vault).read_bytes()

        create_backup(library, str(tmp_path / "out.tar.zst"), registry.hub_path)

        assert Path(vault).read_bytes() == before

    def test_the_archive_is_owner_readable_only(self, registry, library, tmp_path):
        """It contains the hub, so it contains the password and token hashes."""
        import stat

        result = create_backup(
            library, str(tmp_path / "out.tar.zst"), registry.hub_path
        )

        assert stat.S_IMODE(os.stat(result.path).st_mode) == 0o600

    def test_a_system_without_fchmod_writes_a_private_backup(
        self, registry, library, tmp_path, monkeypatch
    ):
        """Windows has no ``os.fchmod`` before Python 3.13.

        ``mkstemp`` does not make a file private there either, so the archive
        has to come from the helper that does.
        """
        monkeypatch.delattr(os, "fchmod", raising=False)
        created = []
        real_create = trusted_sqlite.create_private_file

        def record(path, **kwargs):
            created.append(os.path.dirname(path))
            return real_create(path, **kwargs)

        monkeypatch.setattr(trusted_sqlite, "create_private_file", record)

        result = create_backup(
            library, str(tmp_path / "out.tar.zst"), registry.hub_path
        )

        assert "vault.db" in read_archive(result.path)
        assert str(tmp_path) in created

    def test_a_system_whose_link_takes_no_follow_symlinks_publishes_the_backup(
        self, registry, library, tmp_path, monkeypatch
    ):
        """Windows ``os.link`` raises if it is given ``follow_symlinks``."""
        real_link = os.link

        def windows_link(src, dst, **kwargs):
            if "follow_symlinks" in kwargs:
                raise NotImplementedError(
                    "link: follow_symlinks unavailable on this platform"
                )
            return real_link(src, dst)

        monkeypatch.setattr(os, "link", windows_link)

        result = create_backup(
            library, str(tmp_path / "out.tar.zst"), registry.hub_path
        )

        assert "vault.db" in read_archive(result.path)

    def test_a_backup_that_cannot_be_made_private_writes_nothing(
        self, registry, library, tmp_path, monkeypatch
    ):
        """The archive carries the hub, so its temp file must be private or absent.

        ``create_private_temp_file`` refuses in strict mode when Windows cannot
        build the owner-only DACL (tested over a fake API in
        ``test_trusted_sqlite_windows_acl``). Here the backup must ask for
        strict mode and turn the refusal into an error, leaving nothing behind.
        """
        from pixlstash.services import library_backup_service

        asked = []

        def refuse(directory, *, prefix, suffix, strict=False):
            asked.append(strict)
            raise PermissionError(13, "Could not make the file private", directory)

        monkeypatch.setattr(library_backup_service, "create_private_temp_file", refuse)
        out = tmp_path / "out"
        out.mkdir()

        with pytest.raises(BackupError):
            create_backup(library, str(out / "lib.tar.zst"), registry.hub_path)

        assert asked == [True]
        assert list(out.iterdir()) == [], "no archive and no temp file"

    def test_hub_path_swap_cannot_replace_the_validated_backup_source(
        self, registry, library, tmp_path, monkeypatch
    ):
        import pixlstash.services.library_backup_service as backup_module

        with registry._hub.transaction() as conn:
            conn.execute("INSERT INTO user (username, is_admin) VALUES ('real', 1)")
        decoy_path = str(tmp_path / "decoy-hub.db")
        decoy = HubDatabase(decoy_path)
        with decoy.transaction() as conn:
            conn.execute("INSERT INTO user (username, is_admin) VALUES ('decoy', 1)")
        decoy.close()
        held_real = str(tmp_path / "held-real-hub.db")
        held_decoy = str(tmp_path / "held-decoy-hub.db")
        real_copy = backup_module._vacuum_connection_into
        swapped = False

        def swap_then_copy(source, destination, source_label):
            nonlocal swapped
            if source_label == registry.hub_path and not swapped:
                swapped = True
                os.rename(registry.hub_path, held_real)
                os.rename(decoy_path, registry.hub_path)
            return real_copy(source, destination, source_label)

        monkeypatch.setattr(backup_module, "_vacuum_connection_into", swap_then_copy)
        try:
            result = create_backup(
                library, str(tmp_path / "out.tar.zst"), registry.hub_path
            )
            extracted = tmp_path / "archived-hub.db"
            extracted.write_bytes(read_archive(result.path)["hub.db"])
            conn = sqlite3.connect(extracted)
            try:
                assert conn.execute("SELECT username FROM user").fetchone()[0] == "real"
            finally:
                conn.close()
        finally:
            if os.path.exists(registry.hub_path):
                os.rename(registry.hub_path, held_decoy)
            if os.path.exists(held_real):
                os.rename(held_real, registry.hub_path)

    def test_an_unreadable_library_is_refused_with_a_usable_message(
        self, registry, library, tmp_path
    ):
        os.remove(os.path.join(library.path, "vault.db"))

        with pytest.raises(BackupError) as excinfo:
            create_backup(library, str(tmp_path / "out.tar.zst"), registry.hub_path)

        assert "not readable" in str(excinfo.value)

    @pytest.mark.parametrize(
        "hub_kind", ["missing", "symlink", "directory", "not-sqlite"]
    )
    def test_an_invalid_hub_fails_closed_without_an_archive(
        self, registry, library, tmp_path, hub_kind
    ):
        hub_path = tmp_path / f"{hub_kind}.db"
        if hub_kind == "symlink":
            target = tmp_path / "real-target.db"
            target.write_bytes(b"not the configured hub")
            hub_path.symlink_to(target)
        elif hub_kind == "directory":
            hub_path.mkdir()
        elif hub_kind == "not-sqlite":
            hub_path.write_bytes(b"not sqlite")
        destination = tmp_path / f"{hub_kind}.tar.zst"

        with pytest.raises(BackupError, match="[Hh]ub"):
            create_backup(library, str(destination), str(hub_path))

        assert not destination.exists()


class TestReferenceFolders:
    def test_external_folders_are_reported_and_not_included(self, registry, tmp_path):
        """The failure a user would otherwise find only when restoring."""
        folder = make_vault(
            str(tmp_path / "with-refs"),
            reference_folders=["/mnt/external/shoot-a", "/mnt/external/shoot-b"],
        )
        library = registry.attach(folder, "With refs")

        result = create_backup(
            library, str(tmp_path / "out.tar.zst"), registry.hub_path
        )

        assert result.has_external_folders
        assert len(result.reference_folders) == 2
        manifest = json.loads(read_archive(result.path)["manifest.json"])
        assert manifest["reference_folders"] == result.reference_folders

    def test_a_library_without_reference_folders_says_nothing(
        self, registry, library, tmp_path
    ):
        result = create_backup(
            library, str(tmp_path / "out.tar.zst"), registry.hub_path
        )
        assert not result.has_external_folders


class TestOrphanedFiles:
    """Picture files no catalogue row names: counted, asked about, honoured."""

    @staticmethod
    def _drop_orphan(folder, name="stray.png"):
        with open(os.path.join(folder, name), "wb") as handle:
            handle.write(b"nobody catalogued me")
        # Not pictures, so never counted: our own thumbnail and cache files.
        with open(os.path.join(folder, "0_thumb.webp"), "wb") as handle:
            handle.write(b"thumb")
        with open(os.path.join(folder, "0_oriented-v2.png"), "wb") as handle:
            handle.write(b"render")
        os.makedirs(os.path.join(folder, "tmp"), exist_ok=True)
        with open(os.path.join(folder, "tmp", "cache.png"), "wb") as handle:
            handle.write(b"cache")
        # Nor is a file that belongs to a project or a training run.
        for data in ("projects/3/attachments", f"training/{'0a' * 16}/probe"):
            os.makedirs(os.path.join(folder, data), exist_ok=True)
            with open(os.path.join(folder, data, "kept.png"), "wb") as handle:
                handle.write(b"not a picture of the library")

    def test_orphans_are_counted_and_included_by_default(
        self, registry, library, tmp_path
    ):
        self._drop_orphan(library.path)

        result = create_backup(
            library, str(tmp_path / "out.tar.zst"), registry.hub_path
        )

        assert result.orphan_count == 1
        assert result.orphans_included
        archive = read_archive(result.path)
        assert "images/stray.png" in archive
        assert "images/0_oriented-v2.png" in archive, "with the renders"
        manifest = json.loads(archive["manifest.json"])
        assert manifest["orphan_count"] == 1 and manifest["orphans_included"]

    def test_the_owner_is_asked_and_a_no_leaves_them_out(
        self, registry, library, tmp_path
    ):
        self._drop_orphan(library.path)
        asked: list[str] = []

        def decline(message):
            asked.append(message)
            return False

        result = create_backup(
            library,
            str(tmp_path / "out.tar.zst"),
            registry.hub_path,
            ask_orphans=decline,
        )

        assert asked and "1 picture file(s)" in asked[0]
        assert result.orphan_count == 1 and not result.orphans_included
        archive = read_archive(result.path)
        assert "images/stray.png" not in archive
        assert "images/0_oriented-v2.png" not in archive, "nor the renders"
        assert "images/projects/3/attachments/kept.png" in archive
        assert f"images/training/{'0a' * 16}/probe/kept.png" in archive
        assert "images/0.png" in archive, "catalogued pictures are untouched"
        assert not json.loads(archive["manifest.json"])["orphans_included"]

    def test_a_decided_answer_is_not_asked_again(self, registry, library, tmp_path):
        self._drop_orphan(library.path)

        def never(message):
            raise AssertionError("include_orphans was given; nothing to ask")

        result = create_backup(
            library,
            str(tmp_path / "out.tar.zst"),
            registry.hub_path,
            include_orphans=False,
            ask_orphans=never,
        )
        assert "images/stray.png" not in read_archive(result.path)

    def test_a_no_leaves_out_the_renders_when_there_are_no_orphans(
        self, registry, library, tmp_path
    ):
        """A render goes where the orphans go, though it is not counted as one;
        a catalogued picture with a render's name is the owner's and stays."""
        for name in ("0_oriented-v2.png", "1_oriented-v2.png"):
            with open(os.path.join(library.path, name), "wb") as handle:
                handle.write(b"render")
        conn = sqlite3.connect(os.path.join(library.path, "vault.db"))
        conn.execute("INSERT INTO picture (file_path) VALUES ('1_oriented-v2.png')")
        conn.commit()
        conn.close()

        result = create_backup(
            library,
            str(tmp_path / "out.tar.zst"),
            registry.hub_path,
            include_orphans=False,
        )

        assert result.orphan_count == 0 and not result.orphans_included
        archive = read_archive(result.path)
        assert "images/0_oriented-v2.png" not in archive
        assert "images/1_oriented-v2.png" in archive, "a catalogued picture stays"
        assert not json.loads(archive["manifest.json"])["orphans_included"]

    def test_a_clean_library_asks_nothing(self, registry, library, tmp_path):
        def never(message):
            raise AssertionError("no orphans, nothing to ask")

        result = create_backup(
            library, str(tmp_path / "out.tar.zst"), registry.hub_path, ask_orphans=never
        )
        assert result.orphan_count == 0

    def test_the_cli_reports_and_skips_on_request(self, tmp_path, capsys):
        from pixlstash.cli import main as cli_main

        hub_path = str(tmp_path / "hub.db")
        folder = make_vault(str(tmp_path / "cli-orphans"))
        self._drop_orphan(folder)
        assert cli_main(["--hub", hub_path, "libraries", "attach", folder]) == 0
        capsys.readouterr()

        code = cli_main(
            [
                "--hub",
                hub_path,
                "libraries",
                "backup",
                "cli-orphans",
                str(tmp_path / "out.tar.zst"),
                "--skip-orphans",
            ]
        )

        captured = capsys.readouterr()
        assert code == 0
        assert (
            "1 picture file(s) in the library folder have no PixlStash record"
            in captured.err
        )
        assert "NOT included" in captured.err
        assert (
            "1 file(s) named like a picture's cached render are NOT in the archive"
            in captured.err
        )
        assert "images/stray.png" not in read_archive(str(tmp_path / "out.tar.zst"))


class TestDestinationHandling:
    def test_a_directory_destination_gets_a_dated_name(
        self, registry, library, tmp_path
    ):
        out = tmp_path / "backups"
        out.mkdir()

        result = create_backup(library, str(out), registry.hub_path)

        assert result.path.startswith(str(out))
        assert result.path.endswith(".tar.zst")
        assert "Family-Photos" in os.path.basename(result.path)

    def test_existing_destination_is_never_overwritten(
        self, registry, library, tmp_path
    ):
        destination = tmp_path / "existing.tar.zst"
        destination.write_bytes(b"keep me")

        with pytest.raises(BackupError, match="already exists"):
            create_backup(library, str(destination), registry.hub_path)

        assert destination.read_bytes() == b"keep me"

    def test_destination_symlink_is_refused(self, registry, library, tmp_path):
        target = tmp_path / "target.tar.zst"
        target.write_bytes(b"do not overwrite")
        destination = tmp_path / "linked.tar.zst"
        destination.symlink_to(target)

        with pytest.raises(BackupError, match="symlink"):
            create_backup(library, str(destination), registry.hub_path)

        assert target.read_bytes() == b"do not overwrite"

    def test_a_destination_without_hard_links_still_gets_the_archive(
        self, registry, library, tmp_path, monkeypatch
    ):
        """exFAT and FAT, the usual formats of a USB drive, have no hard links."""

        def no_hard_links(*args, **kwargs):
            raise PermissionError("the destination filesystem has no hard links")

        monkeypatch.setattr(os, "link", no_hard_links)
        destination = tmp_path / "usb-drive.tar.zst"

        result = create_backup(library, str(destination), registry.hub_path)

        assert result.path == str(destination)
        assert read_archive(result.path)["vault.db"]
        assert stat.S_IMODE(os.stat(destination).st_mode) == 0o600
        assert not list(tmp_path.glob(".pixlstash-backup-*.tmp"))

    def test_a_windows_usb_drive_keeps_an_archive_the_rename_renumbered(
        self, registry, library, tmp_path, monkeypatch
    ):
        """Windows numbers a FAT or exFAT file by its directory entry.

        Only the mover sees Windows: the registry and the hub use ``pathlib``,
        which cannot build a Windows path on Linux.
        """

        class _WindowsOs:
            name = "nt"

            def __getattr__(self, attribute):
                return getattr(os, attribute)

            def rename(self, source, target):
                if os.path.exists(target):
                    raise FileExistsError(target)
                shutil.copy2(source, target)
                os.unlink(source)

        monkeypatch.setattr(mover_module, "os", _WindowsOs())
        destination = tmp_path / "usb-drive.tar.zst"

        result = create_backup(library, str(destination), registry.hub_path)

        assert read_archive(result.path)["vault.db"]
        assert not list(tmp_path.glob(".pixlstash-backup-*.tmp"))

    @pytest.mark.parametrize("compress", [True, False])
    def test_a_mac_usb_drive_keeps_an_archive_that_writing_renumbered(
        self, registry, library, tmp_path, monkeypatch, compress
    ):
        """macOS numbers a FAT file by its first cluster, so an empty one has
        another inode than the same file once it holds the archive."""

        def numbered_by_cluster(info):
            if info.st_size or not stat.S_ISREG(info.st_mode):
                return info
            return os.stat_result((info.st_mode, 999999999, *info[2:]))

        class _MacOs:
            def __getattr__(self, attribute):
                return getattr(os, attribute)

            def fstat(self, fd):
                return numbered_by_cluster(os.fstat(fd))

            def lstat(self, path):
                return numbered_by_cluster(os.lstat(path))

        monkeypatch.setattr(backup_module, "os", _MacOs())
        destination = tmp_path / "usb-drive.tar.zst"

        result = create_backup(
            library, str(destination), registry.hub_path, compress=compress
        )

        assert read_archive(result.path)["vault.db"]

    def test_a_temp_swapped_after_its_check_is_not_reported_as_the_backup(
        self, tmp_path, monkeypatch
    ):
        temp = tmp_path / "archive.tmp"
        temp.write_bytes(b"the archive")
        expected = os.stat(temp)
        other = tmp_path / "other"
        other.write_bytes(b"another file")
        real_lstat = os.lstat

        class _SwappingOs:
            def __getattr__(self, attribute):
                return getattr(os, attribute)

            def lstat(self, path):
                found = real_lstat(path)
                if path == str(temp) and other.exists():
                    os.replace(other, temp)
                return found

        monkeypatch.setattr(backup_module, "os", _SwappingOs())
        destination = tmp_path / "backup.tar.zst"

        with pytest.raises(BackupError, match="did not match"):
            backup_module._publish_private_temp(str(temp), str(destination), expected)

        assert not other.exists()
        assert not destination.exists()


class TestTheCli:
    def test_backup_reports_the_hub_and_the_external_folders(self, tmp_path, capsys):
        from pixlstash.cli import main as cli_main

        hub_path = str(tmp_path / "hub.db")
        folder = make_vault(
            str(tmp_path / "cli-library"), reference_folders=["/mnt/elsewhere"]
        )
        assert cli_main(["--hub", hub_path, "libraries", "attach", folder]) == 0
        capsys.readouterr()

        code = cli_main(
            [
                "--hub",
                hub_path,
                "libraries",
                "backup",
                "cli-library",
                str(tmp_path / "out.tar.zst"),
            ]
        )

        captured = capsys.readouterr()
        assert code == 0
        assert "login and tokens" in captured.out
        assert "NOT in the archive" in captured.err
        assert "/mnt/elsewhere" in captured.err

    def test_relocate_keeps_the_identity(self, tmp_path, capsys):
        import shutil

        from pixlstash.cli import main as cli_main

        hub_path = str(tmp_path / "hub.db")
        folder = make_vault(str(tmp_path / "movable"))
        assert cli_main(["--hub", hub_path, "libraries", "attach", folder]) == 0
        capsys.readouterr()

        moved = str(tmp_path / "moved")
        shutil.move(folder, moved)

        code = cli_main(["--hub", hub_path, "libraries", "relocate", "movable", moved])

        captured = capsys.readouterr()
        assert code == 0
        assert "keep working" in captured.out
        assert moved in captured.out
