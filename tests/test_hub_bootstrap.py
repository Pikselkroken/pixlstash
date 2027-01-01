"""Tests for hub-aware startup and the first-run identity migration.

The invariants here are the ones an upgrading user feels directly: the same
login still works, share links survive, the library they already had becomes
library 1, and a lost hub costs preferences rather than pictures.
"""

from contextlib import closing
import json
import logging
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import threading
import time
from types import SimpleNamespace

import pytest

from fastapi.testclient import TestClient
from passlib.hash import bcrypt
from sqlalchemy.exc import NoSuchTableError, OperationalError

from pixlstash import app as app_module
from pixlstash import startup_checks as startup_checks_module
from pixlstash.hub import bootstrap as bootstrap_module
from pixlstash.hub import registry as registry_module
from pixlstash.hub.bootstrap import (
    LIBRARY_REPLACE_ENV,
    VAULT_RECREATE_ENV,
    HubBootstrapError,
    LibraryUnavailableError,
    UnusableVaultError,
    bootstrap_hub,
    finalize_opened_library,
    prepare_legacy_identity,
    prevalidate_library_fingerprint,
    registered_vault_path,
    unusable_vault_from_open_failure,
)
from pixlstash.hub.db import HubDatabase
from pixlstash.server import Server
from pixlstash.hub.registry import LibraryError, LibraryRegistry, read_vault_uuid
from pixlstash.startup_checks import StartupCheckError
from pixlstash.trusted_sqlite import TrustedSQLiteLocation
from pixlstash.vault import Vault
from pixlstash.database import VaultDatabase
from pixlstash.db_models import User, UserToken
from pixlstash.services.portable_identity import PortableIdentityScrubError
from pixlstash import trusted_sqlite as trusted_sqlite_module
from tests.windows_acl_vectors import (
    AUTHENTICATED_USERS,
    ME,
    SOMEONE_ELSE,
    allow,
    install_fake_windows_security,
    profile_default_dacl,
    security,
)


def make_vault(folder, *, username="owner", password_hash="a-real-hash", tokens=1):
    """Build a vault shaped like one a 1.9 install would leave behind."""
    os.makedirs(folder, exist_ok=True)
    os.chmod(folder, 0o700)
    conn = sqlite3.connect(os.path.join(folder, "vault.db"))
    conn.execute("CREATE TABLE alembic_version (version_num TEXT NOT NULL)")
    conn.execute("INSERT INTO alembic_version VALUES ('0098_add_library_settings')")
    conn.execute("CREATE TABLE picture (id INTEGER PRIMARY KEY, file_path TEXT)")
    conn.execute(
        "CREATE TABLE user (id INTEGER PRIMARY KEY, username TEXT, "
        "password_hash TEXT, theme_mode TEXT, public_url TEXT, max_vram_gb REAL)"
    )
    conn.execute(
        "INSERT INTO user (id, username, password_hash, theme_mode, public_url, "
        "max_vram_gb) VALUES (1, ?, ?, 'dark', 'https://example.test', 8.0)",
        (username, password_hash),
    )
    conn.execute(
        "CREATE TABLE usertoken (id INTEGER PRIMARY KEY, user_id INTEGER, "
        "public_id TEXT, token_hash TEXT, token_prefix TEXT, description TEXT, "
        "scope TEXT, resource_type TEXT, resource_id INTEGER, created_at TEXT, "
        "last_used_at TEXT, expires_at TEXT, include_attachments INTEGER, "
        "watermark INTEGER)"
    )
    for index in range(tokens):
        conn.execute(
            "INSERT INTO usertoken (user_id, public_id, token_hash, token_prefix, "
            "description, scope, created_at, include_attachments, watermark) "
            "VALUES (1, ?, ?, ?, ?, 'ALL', '2026-07-01T00:00:00', 0, 1)",
            (f"public-{index}", f"hash-{index}", f"prefix{index}", f"token {index}"),
        )
    conn.execute(
        "CREATE TABLE library_settings (id INTEGER PRIMARY KEY, library_uuid TEXT, "
        "stack_strictness REAL)"
    )
    conn.execute("INSERT INTO library_settings (id, stack_strictness) VALUES (1, 0.92)")
    conn.commit()
    conn.close()
    return folder


def vault_query(folder, sql):
    """Run a read against a test vault."""
    conn = sqlite3.connect(os.path.join(folder, "vault.db"))
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def bootstrap_upgrade(library_folder, hub_path, *, finalize=True):
    preparer_hub = HubDatabase(hub_path)
    prepare_legacy_identity(preparer_hub, library_folder)
    preparer_hub.close()
    result = bootstrap_hub(
        library_folder,
        hub_path,
    )
    if finalize:
        finalize_opened_library(result)
    return result


@pytest.fixture
def paths(tmp_path):
    """A hub path and an existing library folder."""
    return str(tmp_path / "hub.db"), make_vault(str(tmp_path / "library"))


class TestFirstRun:
    def test_the_existing_vault_becomes_library_one_and_is_active(self, paths):
        hub_path, library_folder = paths

        result = bootstrap_upgrade(library_folder, hub_path)

        assert result.library.is_active
        assert result.library.path == os.path.realpath(library_folder)
        assert result.image_root == os.path.realpath(library_folder)
        result.hub.close()

    def test_the_owner_and_preferences_move_into_the_hub(self, paths):
        hub_path, library_folder = paths

        result = bootstrap_upgrade(library_folder, hub_path)

        row = result.hub.connection.execute(
            "SELECT username, password_hash, theme_mode, public_url, max_vram_gb, "
            "is_admin FROM user"
        ).fetchone()
        assert row["username"] == "owner"
        assert row["password_hash"] == "a-real-hash"
        assert row["theme_mode"] == "dark"
        assert row["public_url"] == "https://example.test"
        assert row["is_admin"] == 1
        result.hub.close()

    def test_tokens_move_across_unchanged_and_stamped(self, tmp_path):
        hub_path = str(tmp_path / "hub.db")
        library_folder = make_vault(str(tmp_path / "three-tokens"), tokens=3)

        result = bootstrap_upgrade(library_folder, hub_path)

        rows = result.hub.connection.execute(
            "SELECT token_hash, library_uuid FROM usertoken ORDER BY token_hash"
        ).fetchall()
        assert [row["token_hash"] for row in rows] == ["hash-0", "hash-1", "hash-2"]
        # Every token belongs to the library it was minted against.
        assert {row["library_uuid"] for row in rows} == {result.library.uuid}
        result.hub.close()

    def test_the_vaults_credentials_are_blanked_afterwards(self, paths):
        hub_path, library_folder = paths

        result = bootstrap_upgrade(library_folder, hub_path)
        result.hub.close()

        assert vault_query(library_folder, "SELECT COUNT(*) FROM user") == [(0,)]
        assert vault_query(library_folder, "SELECT COUNT(*) FROM usertoken") == [(0,)]

    def test_credentials_are_only_blanked_after_a_successful_copy(self, paths):
        """Ordering, asserted: the hub holds the copy before the vault loses it."""
        hub_path, library_folder = paths

        result = bootstrap_upgrade(library_folder, hub_path)

        in_hub = result.hub.connection.execute(
            "SELECT password_hash FROM user"
        ).fetchone()[0]
        in_vault = vault_query(library_folder, "SELECT COUNT(*) FROM user")[0][0]
        assert in_hub == "a-real-hash"
        assert in_vault == 0
        result.hub.close()

    def test_the_library_is_fingerprinted(self, paths):
        hub_path, library_folder = paths

        result = bootstrap_upgrade(library_folder, hub_path)

        assert read_vault_uuid(library_folder) == result.library.uuid
        result.hub.close()

    def test_migration_reports_that_it_ran(self, paths):
        hub_path, library_folder = paths
        assert bootstrap_upgrade(library_folder, hub_path).migrated is True


class TestSubsequentRuns:
    def test_the_second_run_migrates_nothing(self, paths):
        hub_path, library_folder = paths
        bootstrap_upgrade(library_folder, hub_path).hub.close()

        second = bootstrap_hub(library_folder, hub_path)

        assert second.migrated is False
        assert (
            second.hub.connection.execute("SELECT COUNT(*) FROM user").fetchone()[0]
            == 1
        )
        second.hub.close()

    def test_the_registry_is_not_duplicated(self, paths):
        hub_path, library_folder = paths
        bootstrap_upgrade(library_folder, hub_path).hub.close()

        second = bootstrap_hub(library_folder, hub_path)
        assert len(LibraryRegistry(second.hub).list_libraries()) == 1
        second.hub.close()

    def test_the_active_library_is_honoured_over_the_configured_path(
        self, paths, tmp_path
    ):
        """Once libraries exist, the hub decides, not server config."""
        hub_path, library_folder = paths
        first = bootstrap_upgrade(library_folder, hub_path)
        registry = LibraryRegistry(first.hub)
        other = make_vault(str(tmp_path / "other"))
        second_library = registry.attach(other, "Second")
        registry.set_active(second_library.id)
        first.hub.close()

        result = bootstrap_hub(library_folder, hub_path)

        assert result.image_root == os.path.realpath(other)
        result.hub.close()


class TestFreshInstall:
    def test_a_folder_without_a_vault_is_registered_anyway(self, tmp_path):
        """The server creates the vault moments later, so this cannot require one."""
        hub_path = str(tmp_path / "hub.db")
        image_root = str(tmp_path / "brand-new")

        result = bootstrap_hub(image_root, hub_path)

        assert result.library.is_active
        assert result.migrated is False
        assert os.path.isdir(image_root)
        result.hub.close()

    def test_hub_directory_is_created_private_under_a_group_writable_umask(
        self, tmp_path, monkeypatch
    ):
        """A stock Ubuntu umask must not lock the very first run out of its hub.

        umask 002 is the Debian/Ubuntu default (every user has their own group).
        Creating the config directory under it yields 0775, and
        ``TrustedSQLiteLocation`` refuses a group-writable ancestor, so the hub
        would refuse to open the directory it had just created. Every missing
        component must be 0700, not only the leaf: the guard walks the whole
        chain, so an intermediate created by ``parents=True`` fails it too.
        """
        monkeypatch.setattr(os, "umask", lambda _mask: 0o002)
        os.umask(0o002)
        try:
            os.chmod(tmp_path, 0o700)
            # Two missing components, so the leaf-only mode of
            # Path.mkdir(parents=True, mode=...) would leave "fresh" at 0775.
            hub_path = tmp_path / "fresh" / "nested" / "hub.db"

            hub = HubDatabase(str(hub_path))

            for directory in (hub_path.parent.parent, hub_path.parent):
                mode = stat.S_IMODE(directory.stat().st_mode)
                assert mode == 0o700, f"{directory} is {oct(mode)}, expected 0o700"
            hub.close()
        finally:
            os.umask(0o022)

    @pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits")
    def test_fresh_image_root_and_vault_db_are_private_under_a_group_umask(
        self, tmp_path
    ):
        """A fresh unregistered vault must be private under umask 002.

        Two creations under one umask: ``Vault.__init__`` makes the image_root
        (0775 with the default makedirs mode), and - via the unguarded
        no-hub branch - a ``VaultDatabase`` whose file SQLite would otherwise
        create at 0664. Both must come out owner-only.
        """
        old_umask = os.umask(0o002)
        try:
            image_root = tmp_path / "fresh-root"
            with Vault(str(image_root), disable_background_workers=True):
                pass
        finally:
            os.umask(old_umask)

        assert stat.S_IMODE(os.lstat(image_root).st_mode) == 0o700
        assert stat.S_IMODE(os.lstat(image_root / "vault.db").st_mode) == 0o600

    @pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits")
    def test_an_existing_loose_image_root_keeps_its_mode(self, tmp_path):
        """Creation-only: the user's own shared folder is never tightened.

        A deliberately group-accessible image_root (shared with a media server
        or sync agent) must keep its mode across ``Vault.__init__``; only
        directories the vault actually creates are 0700.
        """
        image_root = tmp_path / "shared-root"
        image_root.mkdir()
        os.chmod(image_root, 0o775)

        with Vault(str(image_root), disable_background_workers=True):
            pass

        assert stat.S_IMODE(os.lstat(image_root).st_mode) == 0o775
        # The database inside it is still ours alone.
        assert stat.S_IMODE(os.lstat(image_root / "vault.db").st_mode) == 0o600

    @pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits")
    def test_a_deep_fresh_image_root_is_private_at_every_created_component(
        self, tmp_path
    ):
        """W21: ``makedirs(mode=)`` reaches only the leaf since Python 3.7.

        A two-level-deep new image_root under umask 002 used to leave the
        intermediate at 0775, and ``_validate_namespace`` then refused the
        namespace the app itself had just created. Every created component
        must be 0700 and the guarded open must accept the result.
        """
        old_umask = os.umask(0o002)
        try:
            os.chmod(tmp_path, 0o700)
            image_root = tmp_path / "deep" / "nested"
            with Vault(str(image_root), disable_background_workers=True):
                pass
        finally:
            os.umask(old_umask)

        for directory in (image_root.parent, image_root):
            mode = stat.S_IMODE(os.lstat(directory).st_mode)
            assert mode == 0o700, f"{directory} is {oct(mode)}, expected 0o700"
        TrustedSQLiteLocation.open(str(image_root / "vault.db")).close()

    @pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits")
    def test_bootstrap_keeps_an_existing_image_roots_mode(self, tmp_path):
        """The same creation-only rule, at the registration that runs first.

        `Vault.__init__` has left an existing image_root alone for releases
        (see the test above); `_register_first_library` runs before it and was
        still chmodding the folder 0700, so pointing a first run at a picture
        folder the owner already had took read access to it away from the rest
        of their machine.
        """
        image_root = tmp_path / "my-pictures"
        image_root.mkdir()
        os.chmod(image_root, 0o755)

        result = bootstrap_hub(str(image_root), str(tmp_path / "hub.db"))
        result.hub.close()

        assert stat.S_IMODE(os.lstat(image_root).st_mode) == 0o755

    def test_a_hub_already_holding_library_1_still_starts(self, tmp_path):
        """A name collision is not a reason to refuse to bring a library back.

        `_register_first_library` passes its own hardcoded label, so the hub
        deciding it is taken is a nuisance the owner cannot even see, and used
        to be a server that would not boot.
        """
        hub_path = str(tmp_path / "hub.db")
        occupied = make_vault(str(tmp_path / "occupied"))
        wanted = make_vault(str(tmp_path / "wanted"))
        hub = HubDatabase(hub_path)
        LibraryRegistry(hub).attach(occupied, "Library 1")
        # The state this needs is "attached rows, none of them active": a hub
        # restored or edited outside PixlStash, since `detach` refuses the
        # active library and nothing else clears the flag.
        with hub.transaction() as conn:
            conn.execute("UPDATE library SET is_active = 0")
        hub.close()

        result = bootstrap_hub(wanted, hub_path)
        try:
            assert result.library.path == os.path.realpath(wanted)
            assert result.library.name == "Library 1"
        finally:
            result.hub.close()

    @pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits")
    def test_a_loose_existing_ancestor_is_kept_and_still_reported(
        self, tmp_path, caplog
    ):
        """Creation only: the fix never chmods a directory the owner already had.

        The loose ancestor keeps its mode (owner's folder, owner's business),
        and the guarded open goes on warning about the namespace, asserted here
        so the fix cannot drift into repairing directories it did not create.

        World-writable, not the 0775 this asserted originally: group-write alone
        is no longer an exposure when the group is the owner's own one-member
        group, which is exactly what a developer box and a GitHub runner both
        have, so 0775 stopped being refused and this asserted the opposite of
        the behaviour it names.
        """
        os.chmod(tmp_path, 0o700)
        loose = tmp_path / "loose"
        loose.mkdir()
        os.chmod(loose, 0o777)

        old_umask = os.umask(0o002)
        try:
            image_root = loose / "new-library"
            with Vault(str(image_root), disable_background_workers=True):
                pass
        finally:
            os.umask(old_umask)

        assert stat.S_IMODE(os.lstat(loose).st_mode) == 0o777
        assert stat.S_IMODE(os.lstat(image_root).st_mode) == 0o700
        TrustedSQLiteLocation.open(str(image_root / "vault.db")).close()
        assert any(
            "group/world-writable" in record.message and record.levelname == "WARNING"
            for record in caplog.records
        )

    def test_existing_loose_hub_directory_is_reported_not_silently_repaired(
        self, tmp_path, caplog
    ):
        """A permission someone else loosened is an event the operator must see.

        Same rule ``check_file_mode`` follows for the hub file: the server
        warns rather than tightening in place, because silently fixing it hides
        that it ever happened.
        """
        os.chmod(tmp_path, 0o700)
        parent = tmp_path / "loose"
        parent.mkdir()
        # chmod, not mkdir(mode=): the mode argument is masked by the process
        # umask, so the mode lands short wherever the umask is 022 - which is
        # the GitHub runner default. The directory then is not group-writable,
        # nothing is loose, and the test failed with "DID NOT RAISE" for the
        # one reason that is not a defect in the code under test.
        #
        # World-writable, where this used to say 0o775: group-write alone is no
        # longer an exposure when the group is the owner's own one-member group
        # (``_is_private_group``), which is what a developer box has, so 0o775
        # would make this pass there and fail nothing.
        os.chmod(parent, 0o777)

        HubDatabase(str(parent / "hub.db")).close()

        assert any(
            "group/world-writable" in record.message and record.levelname == "WARNING"
            for record in caplog.records
        )
        assert stat.S_IMODE(parent.stat().st_mode) == 0o777

    def test_existing_foreign_vault_is_not_an_implicit_identity_source(self, tmp_path):
        hub_path = str(tmp_path / "hub.db")
        folder = make_vault(str(tmp_path / "foreign"), username="donor", tokens=2)

        result = bootstrap_hub(folder, hub_path)

        assert (
            result.hub.connection.execute("SELECT COUNT(*) FROM user").fetchone()[0]
            == 0
        )
        assert vault_query(folder, "SELECT username, password_hash FROM user") == [
            ("donor", "a-real-hash")
        ]
        assert vault_query(folder, "SELECT COUNT(*) FROM usertoken") == [(2,)]
        result.engine.close()
        result.hub.close()


class TestExplicitLegacyPreparation:
    def test_preparation_records_path_digest_and_paired_pending_state(self, paths):
        from pixlstash.hub.db import HubDatabase

        hub_path, folder = paths
        hub = HubDatabase(hub_path)
        library = prepare_legacy_identity(hub, folder)

        operation = hub.fetchone(
            "SELECT source_path, length(payload_digest), state "
            "FROM identity_migration_operation WHERE library_uuid=?",
            (library.uuid,),
        )
        assert tuple(operation) == (os.path.realpath(folder), 64, "pending")
        assert (
            hub.fetchone(
                "SELECT identity_migration_state FROM library WHERE uuid=?",
                (library.uuid,),
            )[0]
            == "pending"
        )
        hub.close()

    def test_changed_identity_payload_is_not_imported(self, paths):
        from pixlstash.hub.db import HubDatabase

        hub_path, folder = paths
        hub = HubDatabase(hub_path)
        library = prepare_legacy_identity(hub, folder)
        hub.close()
        conn = sqlite3.connect(os.path.join(folder, "vault.db"))
        conn.execute("UPDATE user SET password_hash='substituted'")
        conn.commit()
        conn.close()

        with pytest.raises(HubBootstrapError, match="changed after approval"):
            bootstrap_hub(folder, hub_path)

        reopened = HubDatabase(hub_path)
        assert reopened.fetchone("SELECT COUNT(*) FROM user")[0] == 0
        assert (
            reopened.fetchone(
                "SELECT identity_migration_state FROM library WHERE uuid=?",
                (library.uuid,),
            )[0]
            == "pending"
        )
        assert (
            reopened.fetchone(
                "SELECT state FROM identity_migration_operation WHERE library_uuid=?",
                (library.uuid,),
            )[0]
            == "pending"
        )
        reopened.close()

    def test_missing_approved_source_remains_pending(self, paths):
        from pixlstash.hub.db import HubDatabase

        hub_path, folder = paths
        hub = HubDatabase(hub_path)
        library = prepare_legacy_identity(hub, folder)
        hub.close()
        os.remove(os.path.join(folder, "vault.db"))

        with pytest.raises(HubBootstrapError, match="missing.*remains pending"):
            bootstrap_hub(folder, hub_path)

        reopened = HubDatabase(hub_path)
        assert (
            reopened.fetchone(
                "SELECT identity_migration_state FROM library WHERE uuid=?",
                (library.uuid,),
            )[0]
            == "pending"
        )
        assert (
            reopened.fetchone(
                "SELECT state FROM identity_migration_operation WHERE library_uuid=?",
                (library.uuid,),
            )[0]
            == "pending"
        )
        reopened.close()

    def test_completed_operation_cannot_be_reauthorized(self, paths):
        hub_path, folder = paths
        result = bootstrap_upgrade(folder, hub_path)
        library_uuid = result.library.uuid
        result.engine.close()
        result.hub.close()

        from pixlstash.hub.db import HubDatabase

        hub = HubDatabase(hub_path)
        with pytest.raises(HubBootstrapError, match="already complete"):
            prepare_legacy_identity(hub, folder)
        assert (
            hub.fetchone(
                "SELECT state FROM identity_migration_operation WHERE library_uuid=?",
                (library_uuid,),
            )[0]
            == "complete"
        )
        assert (
            hub.fetchone(
                "SELECT identity_migration_state FROM library WHERE uuid=?",
                (library_uuid,),
            )[0]
            == "complete"
        )
        hub.close()

    def test_invalid_preparation_does_not_create_a_registry_row(self, tmp_path):
        from pixlstash.hub.db import HubDatabase

        hub = HubDatabase(str(tmp_path / "hub.db"))
        folder = make_vault(str(tmp_path / "ownerless"), username=None)
        conn = sqlite3.connect(os.path.join(folder, "vault.db"))
        conn.execute("DELETE FROM user")
        conn.commit()
        conn.close()

        with pytest.raises(HubBootstrapError, match="no legacy owner"):
            prepare_legacy_identity(hub, folder)
        assert LibraryRegistry(hub).list_libraries() == []
        hub.close()

    def test_existing_hub_owner_refusal_does_not_attach_source(self, tmp_path):
        from pixlstash.hub.db import HubDatabase

        hub = HubDatabase(str(tmp_path / "hub.db"))
        with hub.transaction() as conn:
            conn.execute("INSERT INTO user (username, is_admin) VALUES ('owner', 1)")
        folder = make_vault(str(tmp_path / "legacy"))

        with pytest.raises(HubBootstrapError, match="already has an owner"):
            prepare_legacy_identity(hub, folder)
        assert LibraryRegistry(hub).list_libraries() == []
        hub.close()

    def test_preparation_read_failure_does_not_attach_source(
        self, tmp_path, monkeypatch
    ):
        import pixlstash.hub.bootstrap as bootstrap_module
        from pixlstash.hub.db import HubDatabase

        hub = HubDatabase(str(tmp_path / "hub.db"))
        folder = make_vault(str(tmp_path / "unreadable-identity"))

        def fail_payload(_vault):
            raise HubBootstrapError("injected preparation read failure")

        monkeypatch.setattr(bootstrap_module, "_identity_payload", fail_payload)
        with pytest.raises(HubBootstrapError, match="preparation read failure"):
            prepare_legacy_identity(hub, folder)
        assert LibraryRegistry(hub).list_libraries() == []
        hub.close()

    def test_token_digest_input_is_stably_ordered_by_id(self, tmp_path):
        import pixlstash.hub.bootstrap as bootstrap_module

        folder = make_vault(str(tmp_path / "ordered"), tokens=0)
        conn = sqlite3.connect(os.path.join(folder, "vault.db"))
        conn.row_factory = sqlite3.Row
        for token_id in (10, 2):
            conn.execute(
                "INSERT INTO usertoken (id, user_id, public_id, token_hash, scope, "
                "created_at, include_attachments, watermark) VALUES (?, 1, ?, ?, "
                "'ALL', '2026-07-01T00:00:00', 0, 1)",
                (token_id, f"public-{token_id}", f"hash-{token_id}"),
            )
        conn.commit()
        _user, tokens, _digest = bootstrap_module._identity_payload(conn)
        conn.close()
        assert [token["id"] for token in tokens] == [2, 10]


class TestInteractiveLegacyPreparation:
    """Baking `prepare-legacy-identity` into startup via a Y/n callback."""

    def test_an_accepted_prompt_authorizes_and_migrates_in_one_call(self, paths):
        hub_path, library_folder = paths
        asked = []

        def prompt(library):
            asked.append(library.path)
            return True

        result = bootstrap_hub(library_folder, hub_path, legacy_identity_prompt=prompt)
        finalize_opened_library(result)

        assert asked == [os.path.realpath(library_folder)]
        assert result.migrated is True
        row = result.hub.connection.execute(
            "SELECT username, password_hash FROM user"
        ).fetchone()
        assert (row["username"], row["password_hash"]) == ("owner", "a-real-hash")
        assert vault_query(library_folder, "SELECT COUNT(*) FROM user") == [(0,)]
        result.hub.close()

    def test_a_declined_prompt_leaves_the_vault_untouched(self, paths):
        hub_path, library_folder = paths

        result = bootstrap_hub(
            library_folder, hub_path, legacy_identity_prompt=lambda library: False
        )

        assert result.migrated is False
        assert (
            result.hub.connection.execute("SELECT COUNT(*) FROM user").fetchone()[0]
            == 0
        )
        assert vault_query(library_folder, "SELECT username FROM user") == [("owner",)]
        assert result.library.identity_migration_state == "not_required"
        result.hub.close()

    def test_no_prompt_is_offered_without_a_legacy_owner(self, tmp_path):
        """A fresh install's empty vault must never trigger the callback."""
        hub_path = str(tmp_path / "hub.db")
        image_root = str(tmp_path / "brand-new")
        calls = []

        result = bootstrap_hub(
            image_root, hub_path, legacy_identity_prompt=lambda library: calls.append(1)
        )

        assert calls == []
        assert result.migrated is False
        result.hub.close()

    def test_omitting_the_prompt_keeps_the_prior_default_behaviour(self, paths):
        """No callback at all must behave exactly like before this feature."""
        hub_path, library_folder = paths

        result = bootstrap_hub(library_folder, hub_path)

        assert result.migrated is False
        assert (
            result.hub.connection.execute("SELECT COUNT(*) FROM user").fetchone()[0]
            == 0
        )
        result.hub.close()

    def test_a_concurrent_preparation_during_the_prompt_is_not_reattempted(self, paths):
        """The callback can block on a human for as long as it likes, so
        another process - e.g. someone running the CLI command in a second
        terminal while this prompt is still awaiting an answer - can record
        the same preparation first. The belated "yes" must not try to record
        it again, only pick up the state that is already there.
        """
        hub_path, library_folder = paths

        def prompt(library):
            concurrent_hub = HubDatabase(hub_path)
            prepare_legacy_identity(concurrent_hub, library_folder)
            concurrent_hub.close()
            return True

        result = bootstrap_hub(library_folder, hub_path, legacy_identity_prompt=prompt)
        finalize_opened_library(result)

        assert result.migrated is True
        assert result.library.identity_migration_state == "complete"
        result.hub.close()

    def test_a_concurrent_full_migration_during_the_prompt_does_not_abort_startup(
        self, paths
    ):
        """The tighter case: another process finishes the *entire* migration
        (prepare, copy and finalize) before the belated "yes" comes back.
        `prepare_legacy_identity` then refuses ("hub already has an owner"),
        and that refusal must be swallowed rather than raised out of
        `bootstrap_hub`, since the only thing wrong is that this startup asked
        for something already done.
        """
        hub_path, library_folder = paths

        def prompt(library):
            concurrent = bootstrap_hub(
                library_folder, hub_path, legacy_identity_prompt=lambda lib: True
            )
            finalize_opened_library(concurrent)
            concurrent.hub.close()
            return True

        result = bootstrap_hub(library_folder, hub_path, legacy_identity_prompt=prompt)

        assert result.migrated is False
        assert result.library.identity_migration_state == "complete"
        result.hub.close()


class TestCrashSafeOrdering:
    def test_legacy_select_helpers_fail_closed_on_sqlite_errors(self):
        import pixlstash.hub.bootstrap as bootstrap_module

        class BrokenConnection:
            def execute(self, *_args, **_kwargs):
                raise sqlite3.OperationalError("injected SELECT error")

        with pytest.raises(HubBootstrapError, match="legacy user"):
            bootstrap_module._read_user(BrokenConnection())
        with pytest.raises(HubBootstrapError, match="legacy tokens"):
            bootstrap_module._read_tokens(BrokenConnection(), 1)

    def test_copy_commits_before_any_vault_credential_is_blanked(self, paths):
        hub_path, library_folder = paths

        first = bootstrap_upgrade(library_folder, hub_path, finalize=False)

        assert tuple(
            first.hub.connection.execute(
                "SELECT username, password_hash FROM user"
            ).fetchone()
        ) == ("owner", "a-real-hash")
        assert vault_query(
            library_folder, "SELECT username, password_hash FROM user"
        ) == [("owner", "a-real-hash")]
        assert first.library.identity_migration_state == "copied"
        assert (
            first.hub.fetchone(
                "SELECT state FROM identity_migration_operation WHERE library_uuid=?",
                (first.library.uuid,),
            )[0]
            == "copied"
        )
        first.engine.close()
        first.hub.close()

        # Simulate restart after copy and before blank. No copy is repeated;
        # finalization resumes from the durable state and is idempotent.
        second = bootstrap_hub(library_folder, hub_path)
        finalize_opened_library(second)
        finalize_opened_library(second)
        assert (
            vault_query(library_folder, "SELECT username, password_hash FROM user")
            == []
        )
        assert second.library.identity_migration_state == "complete"
        assert (
            second.hub.fetchone(
                "SELECT state FROM identity_migration_operation WHERE library_uuid=?",
                (second.library.uuid,),
            )[0]
            == "complete"
        )
        second.engine.close()
        second.hub.close()

    def test_copied_resume_rejects_a_replaced_vault_before_stamp_or_blank(
        self, paths, tmp_path
    ):
        hub_path, library_folder = paths
        result = bootstrap_upgrade(library_folder, hub_path, finalize=False)
        original = str(tmp_path / "approved-original")
        os.rename(library_folder, original)
        make_vault(library_folder, username="foreign", password_hash="foreign-hash")

        with pytest.raises(HubBootstrapError, match="changed after it was copied"):
            finalize_opened_library(result)

        assert read_vault_uuid(library_folder) is None
        assert vault_query(
            library_folder, "SELECT username, password_hash FROM user"
        ) == [("foreign", "foreign-hash")]
        result.engine.close()
        result.hub.close()

    def test_copied_resume_accepts_already_blanked_matching_vault(self, paths):
        hub_path, library_folder = paths
        result = bootstrap_upgrade(library_folder, hub_path, finalize=False)
        conn = sqlite3.connect(os.path.join(library_folder, "vault.db"))
        conn.execute(
            "UPDATE library_settings SET library_uuid=?", (result.library.uuid,)
        )
        conn.execute("UPDATE user SET username=NULL, password_hash=NULL")
        conn.execute("DELETE FROM usertoken")
        conn.commit()
        conn.close()

        finalize_opened_library(result)

        assert result.library.identity_migration_state == "complete"
        result.engine.close()
        result.hub.close()

    def test_owner_winning_prepare_race_leaves_no_library_or_operation(self, tmp_path):
        from pixlstash.hub.db import HubDatabase

        hub_path = str(tmp_path / "hub.db")
        folder = make_vault(str(tmp_path / "legacy"))
        preparer = HubDatabase(hub_path)
        owner = HubDatabase(hub_path)
        errors = []

        owner.connection.execute("BEGIN IMMEDIATE")
        owner.connection.execute(
            "INSERT INTO user (username, is_admin) VALUES ('winner', 1)"
        )

        def attempt_prepare():
            try:
                prepare_legacy_identity(preparer, folder)
            except Exception as exc:  # pragma: no cover - asserted below
                errors.append(exc)

        thread = threading.Thread(target=attempt_prepare)
        thread.start()
        time.sleep(0.1)
        owner.connection.commit()
        thread.join(timeout=10)

        assert not thread.is_alive()
        assert len(errors) == 1
        assert "already has an owner" in str(errors[0])
        assert preparer.fetchone("SELECT COUNT(*) FROM library")[0] == 0
        assert (
            preparer.fetchone("SELECT COUNT(*) FROM identity_migration_operation")[0]
            == 0
        )
        owner.close()
        preparer.close()

    def test_a_never_opened_registration_adopts_the_fingerprint_it_finds(self, paths):
        """Two installations sharing one folder must not wedge each other.

        The desktop build keeps its hub in a different config directory from
        the terminal build. Whichever registers the folder while it is still
        unstamped records no fingerprint, and if the other one stamps it first
        the loser used to fail every later startup with no way back.
        """
        hub_path, library_folder = paths
        foreign_uuid = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
        conn = sqlite3.connect(os.path.join(library_folder, "vault.db"))
        conn.execute("UPDATE library_settings SET library_uuid = ?", (foreign_uuid,))
        conn.commit()
        conn.close()

        result = bootstrap_hub(library_folder, hub_path)
        assert result.library.vault_uuid == foreign_uuid
        # The library keeps its own identity; only the fingerprint is adopted.
        assert result.library.uuid != foreign_uuid

        finalize_opened_library(result)

        assert read_vault_uuid(library_folder) == foreign_uuid
        result.engine.close()
        result.hub.close()

    def test_a_library_holding_tokens_never_adopts_a_foreign_fingerprint(self, paths):
        """A share link must not come back pointing at content it never saw."""
        hub_path, library_folder = paths
        result = bootstrap_upgrade(library_folder, hub_path)
        library_uuid = result.library.uuid
        assert result.hub.fetchone(
            "SELECT COUNT(*) FROM usertoken WHERE library_uuid = ?", (library_uuid,)
        )[0]
        result.engine.close()
        result.hub.close()

        # Forget the fingerprint the way a registration that never opened the
        # vault would have left it, then let something else stamp the folder.
        hub = HubDatabase(hub_path)
        with hub.transaction() as conn:
            conn.execute("UPDATE library SET vault_uuid = NULL")
        hub.close()
        foreign_uuid = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
        conn = sqlite3.connect(os.path.join(library_folder, "vault.db"))
        conn.execute("UPDATE library_settings SET library_uuid = ?", (foreign_uuid,))
        conn.commit()
        conn.close()

        result = bootstrap_hub(library_folder, hub_path)
        assert result.library.vault_uuid is None
        with pytest.raises(HubBootstrapError, match="fingerprint conflict"):
            finalize_opened_library(result)
        result.engine.close()
        result.hub.close()

    def test_fingerprint_conflict_stops_before_blanking(self, paths):
        hub_path, library_folder = paths
        result = bootstrap_upgrade(library_folder, hub_path, finalize=False)
        foreign_uuid = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        conn = sqlite3.connect(os.path.join(library_folder, "vault.db"))
        conn.execute("UPDATE library_settings SET library_uuid = ?", (foreign_uuid,))
        conn.commit()
        conn.close()

        with pytest.raises(HubBootstrapError, match="fingerprint conflict"):
            finalize_opened_library(result)

        assert read_vault_uuid(library_folder) == foreign_uuid
        assert vault_query(
            library_folder, "SELECT username, password_hash FROM user"
        ) == [("owner", "a-real-hash")]
        result.engine.close()
        result.hub.close()

    def test_user_select_error_keeps_migration_pending_and_vault_untouched(
        self, paths, monkeypatch
    ):
        import pixlstash.hub.bootstrap as bootstrap_module
        from pixlstash.hub.db import HubDatabase

        hub_path, library_folder = paths
        preparer = HubDatabase(hub_path)
        prepare_legacy_identity(preparer, library_folder)
        preparer.close()

        def fail_user_read(_vault):
            raise HubBootstrapError("injected user SELECT failure")

        monkeypatch.setattr(bootstrap_module, "_read_user", fail_user_read)
        with pytest.raises(HubBootstrapError, match="injected user SELECT"):
            bootstrap_hub(
                library_folder,
                hub_path,
            )

        hub = HubDatabase(hub_path)
        try:
            assert (
                hub.fetchone("SELECT identity_migration_state FROM library")[0]
                == "pending"
            )
            assert hub.fetchone("SELECT COUNT(*) FROM user")[0] == 0
        finally:
            hub.close()
        assert vault_query(
            library_folder, "SELECT username, password_hash FROM user"
        ) == [("owner", "a-real-hash")]
        assert vault_query(library_folder, "SELECT COUNT(*) FROM usertoken") == [(1,)]

    def test_token_select_error_keeps_migration_pending_and_vault_untouched(
        self, paths, monkeypatch
    ):
        import pixlstash.hub.bootstrap as bootstrap_module
        from pixlstash.hub.db import HubDatabase

        hub_path, library_folder = paths
        preparer = HubDatabase(hub_path)
        prepare_legacy_identity(preparer, library_folder)
        preparer.close()

        def fail_token_read(_vault, _user_id):
            raise HubBootstrapError("injected token SELECT failure")

        monkeypatch.setattr(bootstrap_module, "_read_tokens", fail_token_read)
        with pytest.raises(HubBootstrapError, match="injected token SELECT"):
            bootstrap_hub(
                library_folder,
                hub_path,
            )

        hub = HubDatabase(hub_path)
        try:
            assert (
                hub.fetchone("SELECT identity_migration_state FROM library")[0]
                == "pending"
            )
            assert hub.fetchone("SELECT COUNT(*) FROM user")[0] == 0
        finally:
            hub.close()
        assert vault_query(
            library_folder, "SELECT username, password_hash FROM user"
        ) == [("owner", "a-real-hash")]
        assert vault_query(library_folder, "SELECT COUNT(*) FROM usertoken") == [(1,)]

    def test_startup_refuses_a_foreign_stamped_vault_before_alembic(self, tmp_path):
        from pixlstash.server import Server

        config_path = tmp_path / "server-config.json"
        config_path.write_text(
            json.dumps(
                {
                    "image_root": str(tmp_path / "library"),
                    "disable_background_workers": True,
                }
            )
        )
        with Server(str(config_path)) as server:
            vault_path = server.library_registry.active_library().vault_path

        conn = sqlite3.connect(vault_path)
        conn.execute("DROP TABLE library_settings")
        conn.execute(
            "CREATE TABLE library_settings (id INTEGER PRIMARY KEY, library_uuid TEXT)"
        )
        conn.execute(
            "INSERT INTO library_settings VALUES "
            "(1, '00000000-0000-4000-8000-000000000099')"
        )
        conn.execute("CREATE TABLE startup_sentinel (payload TEXT)")
        conn.execute("INSERT INTO startup_sentinel VALUES ('untouched')")
        conn.execute(
            "UPDATE alembic_version SET version_num = "
            "'0100_add_pending_score_invalidation'"
        )
        conn.commit()
        conn.close()

        with pytest.raises(HubBootstrapError, match="not opened or migrated"):
            Server(str(config_path))

        conn = sqlite3.connect(vault_path)
        try:
            assert conn.execute(
                "SELECT version_num FROM alembic_version"
            ).fetchone() == ("0100_add_pending_score_invalidation",)
            assert {
                row[1] for row in conn.execute("PRAGMA table_info(library_settings)")
            } == {"id", "library_uuid"}
            assert conn.execute("SELECT payload FROM startup_sentinel").fetchone() == (
                "untouched",
            )
        finally:
            conn.close()

    def test_recorded_fingerprint_read_errors_fail_closed(self, tmp_path):
        hub_path = str(tmp_path / "hub.db")
        library_folder = make_vault(str(tmp_path / "library"))
        result = bootstrap_upgrade(library_folder, hub_path)
        library = result.library
        result.engine.close()
        result.hub.close()
        conn = sqlite3.connect(library.vault_path)
        conn.execute("DROP TABLE library_settings")
        conn.commit()
        conn.close()

        with pytest.raises(HubBootstrapError, match="Could not verify"):
            prevalidate_library_fingerprint(library)

    def test_unstamped_malformed_fingerprint_table_fails_before_alembic(self, tmp_path):
        from pixlstash.server import Server

        folder = str(tmp_path / "library")
        config_path = tmp_path / "server-config.json"
        config_path.write_text(
            json.dumps(
                {
                    "image_root": folder,
                    "disable_background_workers": True,
                }
            )
        )
        with Server(str(config_path)):
            pass

        # Simulate hub loss: the replacement registry has no recorded
        # fingerprint and must not therefore treat a malformed *present* table
        # as an old vault whose table is genuinely absent.
        hub_path = tmp_path / "hub.db"
        for suffix in ("-wal", "-shm", "-journal", ""):
            candidate = str(hub_path) + suffix
            if os.path.exists(candidate):
                os.remove(candidate)
        vault_path = os.path.join(folder, "vault.db")
        conn = sqlite3.connect(vault_path)
        conn.execute("DROP TABLE library_settings")
        conn.execute("CREATE TABLE library_settings (id INTEGER, wrong TEXT)")
        conn.execute("INSERT INTO library_settings VALUES (1, 'do-not-migrate')")
        conn.execute("CREATE TABLE malformed_fingerprint_sentinel (payload TEXT)")
        conn.execute("INSERT INTO malformed_fingerprint_sentinel VALUES ('untouched')")
        conn.execute(
            "UPDATE alembic_version SET version_num = "
            "'0100_add_pending_score_invalidation'"
        )
        conn.commit()
        conn.close()

        with pytest.raises(HubBootstrapError, match="Could not verify"):
            Server(str(config_path))

        conn = sqlite3.connect(vault_path)
        try:
            assert conn.execute(
                "SELECT version_num FROM alembic_version"
            ).fetchone() == ("0100_add_pending_score_invalidation",)
            assert {
                row[1] for row in conn.execute("PRAGMA table_info(library_settings)")
            } == {"id", "wrong"}
            assert conn.execute(
                "SELECT payload FROM malformed_fingerprint_sentinel"
            ).fetchone() == ("untouched",)
        finally:
            conn.close()

    def test_vault_open_runs_alembic_before_direct_finalization(self, tmp_path):
        from pixlstash.database import VaultDatabase
        from pixlstash.db_models import User

        folder = str(tmp_path / "real-ordering")
        os.makedirs(folder)
        os.chmod(folder, 0o700)
        vault_path = os.path.join(folder, "vault.db")
        db = VaultDatabase(vault_path)
        db.run_task(
            lambda session: (
                session.add(User(username="owner", password_hash="hash-before-open")),
                session.commit(),
            )
        )
        db.close()
        conn = sqlite3.connect(vault_path)
        conn.execute("DROP TABLE library_settings")
        conn.execute(
            "UPDATE alembic_version SET version_num = '0097_add_usertoken_library_uuid'"
        )
        conn.commit()
        conn.close()

        result = bootstrap_upgrade(folder, str(tmp_path / "hub.db"), finalize=False)
        assert read_vault_uuid(folder) is None
        assert vault_query(folder, "SELECT password_hash FROM user") == [
            ("hash-before-open",)
        ]

        opened = VaultDatabase(vault_path)
        finalize_opened_library(result, opened)
        assert read_vault_uuid(folder) == result.library.uuid
        assert vault_query(folder, "SELECT username, password_hash FROM user") == []
        opened.close()
        result.engine.close()
        result.hub.close()

    def test_server_startup_wires_upgrade_copy_migrate_stamp_and_blank(self, tmp_path):
        from fastapi.testclient import TestClient
        from passlib.hash import bcrypt

        from pixlstash.database import VaultDatabase
        from pixlstash.db_models import User, UserToken
        from pixlstash.server import Server

        folder = str(tmp_path / "production-ordering")
        os.makedirs(folder)
        os.chmod(folder, 0o700)
        vault_path = os.path.join(folder, "vault.db")
        raw_token = "legacy-token-secret"
        password = "legacy-password"
        db = VaultDatabase(vault_path)

        def seed_legacy_identity(session):
            user = User(
                username="legacy-owner",
                password_hash=bcrypt.hash(password),
                stack_strictness=0.81,
                smart_score_penalised_tags='["watermark"]',
                hidden_tags='["private"]',
                apply_tag_filter=False,
            )
            session.add(user)
            session.commit()
            session.refresh(user)
            session.add(
                UserToken(
                    user_id=user.id,
                    token_hash=bcrypt.hash(raw_token),
                    token_prefix=raw_token[:8],
                    description="legacy token",
                    scope="ALL",
                )
            )
            session.commit()

        db.run_task(seed_legacy_identity)
        db.close()
        conn = sqlite3.connect(vault_path)
        conn.execute("DROP TABLE library_settings")
        conn.execute("DROP INDEX IF EXISTS ix_usertoken_library_uuid")
        conn.execute("ALTER TABLE usertoken DROP COLUMN library_uuid")
        conn.execute(
            "UPDATE alembic_version SET version_num = '0090_add_usertoken_public_id'"
        )
        conn.commit()
        conn.close()

        config_path = tmp_path / "server-config.json"
        config_path.write_text(
            json.dumps(
                {
                    "image_root": folder,
                    "disable_background_workers": True,
                }
            )
        )

        from pixlstash.hub.db import HubDatabase

        prepared_hub = HubDatabase(str(tmp_path / "hub.db"))
        prepare_legacy_identity(prepared_hub, folder)
        prepared_hub.close()

        def assert_upgraded_server(server):
            library = server.library_registry.active_library()
            assert read_vault_uuid(folder) == library.uuid
            assert vault_query(folder, "SELECT username, password_hash FROM user") == []
            assert vault_query(folder, "SELECT COUNT(*) FROM usertoken") == [(0,)]
            row = server.hub.connection.execute(
                "SELECT username, password_hash, stack_strictness, "
                "smart_score_penalised_tags, hidden_tags, apply_tag_filter "
                "FROM user"
            ).fetchone()
            assert row["username"] == "legacy-owner"
            assert bcrypt.verify(password, row["password_hash"])
            assert row["stack_strictness"] == pytest.approx(0.81)
            assert row["smart_score_penalised_tags"] == '["watermark"]'
            assert row["hidden_tags"] == '["private"]'
            assert row["apply_tag_filter"] == 0
            token_row = server.hub.connection.execute(
                "SELECT token_hash, library_uuid FROM usertoken"
            ).fetchone()
            assert bcrypt.verify(raw_token, token_row["token_hash"])
            assert token_row["library_uuid"] == library.uuid
            assert (
                server.hub.connection.execute(
                    "SELECT identity_migration_state FROM library WHERE uuid = ?",
                    (library.uuid,),
                ).fetchone()[0]
                == "complete"
            )
            client = TestClient(server.api)
            assert (
                client.post(
                    "/login",
                    json={"username": "legacy-owner", "password": password},
                ).status_code
                == 200
            )
            token_client = TestClient(server.api)
            assert (
                token_client.post("/login", json={"token": raw_token}).status_code
                == 200
            )
            assert token_client.get("/api/v1/pictures").status_code == 200

        with Server(str(config_path)) as first:
            original_uuid = first.library_registry.active_library().uuid
            assert_upgraded_server(first)

        # Production constructor rerun: no duplicate copy, token, user or UUID.
        with Server(str(config_path)) as second:
            assert second.library_registry.active_library().uuid == original_uuid
            assert_upgraded_server(second)
            assert (
                second.hub.connection.execute("SELECT COUNT(*) FROM user").fetchone()[0]
                == 1
            )
            assert (
                second.hub.connection.execute(
                    "SELECT COUNT(*) FROM usertoken"
                ).fetchone()[0]
                == 1
            )


class TestAVanishedVault:
    """The active library's vault deleted from under a still-stamped hub.

    A desktop install and a source install keep separate hubs but share one
    library folder, so removing a vault in one leaves the other's registration
    pointing at nothing.
    """

    @staticmethod
    def _stamped(folder, fingerprint):
        make_vault(folder)
        conn = sqlite3.connect(os.path.join(folder, "vault.db"))
        conn.execute("UPDATE library_settings SET library_uuid = ?", (fingerprint,))
        conn.commit()
        conn.close()
        return folder

    @pytest.fixture
    def two_libraries(self, tmp_path):
        """A hub whose active library's vault has just been deleted."""
        hub_path = str(tmp_path / "hub.db")
        kept = self._stamped(
            str(tmp_path / "kept"), "00000000-0000-4000-8000-0000000000aa"
        )
        gone = self._stamped(
            str(tmp_path / "gone"), "00000000-0000-4000-8000-0000000000bb"
        )
        hub = HubDatabase(hub_path)
        registry = LibraryRegistry(hub)
        registry.attach(kept, "Kept")
        registry.attach(gone, "Gone")
        registry.set_active("Gone")
        hub.close()
        os.remove(os.path.join(gone, "vault.db"))
        return hub_path, kept, gone

    def test_the_deleted_vault_is_not_recreated_and_the_alternative_is_named(
        self, two_libraries
    ):
        hub_path, kept, gone = two_libraries

        with pytest.raises(HubBootstrapError) as raised:
            bootstrap_hub(kept, hub_path)

        assert "Kept" in str(raised.value) and kept in str(raised.value)
        # The whole point of validating read-only first: an empty vault.db here
        # would turn a missing database into an unrecognisable one for good.
        assert not os.path.exists(os.path.join(gone, "vault.db"))

    def test_the_offered_library_becomes_active(self, two_libraries):
        hub_path, kept, gone = two_libraries
        offered = []

        def prompt(library, reason, alternatives):
            offered.append((library.name, [lib.name for lib in alternatives]))
            return alternatives[0]

        result = bootstrap_hub(kept, hub_path, library_switch_prompt=prompt)
        try:
            assert offered == [("Gone", ["Kept"])]
            assert result.library.path == kept
            assert result.library.is_active
        finally:
            result.engine.close()
            result.hub.close()

    def test_declining_the_offer_keeps_the_active_library(self, two_libraries):
        hub_path, kept, gone = two_libraries

        with pytest.raises(HubBootstrapError):
            bootstrap_hub(kept, hub_path, library_switch_prompt=lambda *_: None)

        hub = HubDatabase(hub_path)
        try:
            assert LibraryRegistry(hub).active_library().path == gone
        finally:
            hub.close()

    def test_a_populated_folder_without_its_vault_starts_fresh(self, two_libraries):
        """A restored picture folder is an import folder, not a dead end.

        The desktop has no terminal to offer alternatives in, and the folder
        the owner restored their pictures into is the library they want: start
        a fresh vault there, so the app opens on an empty library whose folder
        is full of pictures to import. Contrast the empty folder above, which
        is what an unmounted drive looks like and stays refused.
        """
        hub_path, kept, gone = two_libraries
        with open(os.path.join(gone, "holiday.jpg"), "wb") as picture:
            picture.write(b"not really a jpeg")

        result = bootstrap_hub(kept, hub_path, library_switch_prompt=lambda *_: None)
        try:
            assert result.library.path == gone
            assert result.library.vault_uuid is None
            with Vault(
                registered_vault_path(result.hub, result.library, result),
                disable_background_workers=True,
            ):
                pass
            assert read_vault_uuid(gone) == result.library.uuid
            assert LibraryRegistry(result.hub).by_uuid(
                result.library.uuid
            ).vault_uuid == (result.library.uuid)
        finally:
            result.engine.close()
            result.hub.close()

    def test_an_unreadable_alternative_is_never_offered(self, two_libraries):
        hub_path, kept, gone = two_libraries
        os.remove(os.path.join(kept, "vault.db"))

        with pytest.raises(HubBootstrapError) as raised:
            bootstrap_hub(kept, hub_path, library_switch_prompt=lambda *_: "no")

        assert "Kept" not in str(raised.value)


GONE_UUID = "00000000-0000-4000-8000-0000000000bb"


class TestStartupChecksTheLibraryThatOpens:
    """``image_root`` keeps naming the first library after a switch to another."""

    @pytest.fixture
    def two_libraries(self, tmp_path):
        """A config whose first library is on a drive, and a second at home."""
        drive = tmp_path / "drive"
        drive.mkdir()
        config_path = tmp_path / "server-config.json"
        config_path.write_text(
            json.dumps(
                {
                    "image_root": str(drive / "first"),
                    "disable_background_workers": True,
                    "default_device": "cpu",
                }
            )
        )
        with Server(str(config_path)) as server:
            server.library_registry.create(str(tmp_path / "second"), "Second")
        yield config_path, drive
        drive.chmod(0o700)

    @staticmethod
    def _activate(config_path, name):
        hub = HubDatabase(str(config_path.parent / "hub.db"))
        try:
            LibraryRegistry(hub).set_active(name)
        finally:
            hub.close()

    def test_an_unplugged_first_library_does_not_stop_the_second(self, two_libraries):
        config_path, drive = two_libraries
        self._activate(config_path, "Second")
        shutil.rmtree(drive / "first")

        with Server(str(config_path)) as server:
            assert server.library_registry.active_library().name == "Second"
        assert not (drive / "first").exists()

    @pytest.mark.parametrize("unreadable", ["locked", "refused"])
    def test_a_hub_that_cannot_be_read_is_not_a_first_start(
        self, two_libraries, monkeypatch, unreadable
    ):
        """The mount folder of an unplugged drive is still there, so the first
        library's folder would be made on the system disk."""
        config_path, drive = two_libraries
        self._activate(config_path, "Second")
        shutil.rmtree(drive / "first")
        hub_path = config_path.parent / "hub.db"
        connect = sqlite3.connect
        monkeypatch.setattr(
            sqlite3, "connect", lambda *a, **kw: connect(*a, **{**kw, "timeout": 0})
        )
        with closing(connect(hub_path)) as other:
            if unreadable == "locked":
                other.execute("PRAGMA locking_mode=EXCLUSIVE")
                other.execute("BEGIN EXCLUSIVE")
            else:
                hub_path.rename(hub_path.with_name("moved.db"))
                hub_path.symlink_to("moved.db")
            report = startup_checks_module.StartupChecks(
                json.loads(config_path.read_text()),
                str(config_path),
                logging.getLogger("test"),
            ).run()

        assert not (drive / "first").exists()
        assert any("hub.db" in warning for warning in report["warnings"])

    def test_the_database_check_leaves_no_trace_in_a_folder_without_one(
        self, two_libraries, monkeypatch
    ):
        config_path, drive = two_libraries
        (drive / "first" / "vault.db").unlink()
        (drive / "first" / "kept.txt").write_text("a picture")
        removed = []
        remove = os.remove
        monkeypatch.setattr(
            os, "remove", lambda path: (removed.append(str(path)), remove(path))
        )

        startup_checks_module.StartupChecks(
            json.loads(config_path.read_text()),
            str(config_path),
            logging.getLogger("test"),
        ).run()

        assert not [path for path in removed if path.endswith("vault.db")]

    @pytest.mark.skipif(os.name == "nt", reason="chmod does not lock a folder there")
    def test_an_unplugged_active_library_reaches_the_recovery_report(
        self, two_libraries
    ):
        config_path, drive = two_libraries
        shutil.rmtree(drive / "first")
        drive.chmod(0o500)

        with pytest.raises(LibraryUnavailableError) as raised:
            Server(str(config_path))

        assert raised.value.kind == LibraryUnavailableError.FOLDER_MISSING
        assert [lib.name for lib in raised.value.alternatives] == ["Second"]

    @pytest.mark.skipif(os.name == "nt", reason="chmod does not lock a file there")
    @pytest.mark.parametrize("locked", ["first/vault.db", "first"])
    def test_an_unreadable_active_library_reaches_the_recovery_report(
        self, two_libraries, locked
    ):
        config_path, drive = two_libraries
        (drive / locked).chmod(0o000)
        try:
            with pytest.raises(LibraryUnavailableError) as raised:
                Server(str(config_path))
        finally:
            (drive / locked).chmod(0o700)

        assert [lib.name for lib in raised.value.alternatives] == ["Second"]

    def test_the_open_library_is_the_one_checked_for_space(
        self, two_libraries, monkeypatch
    ):
        config_path, drive = two_libraries
        self._activate(config_path, "Second")
        full = shutil.disk_usage(drive)._replace(free=0)
        usage = shutil.disk_usage
        monkeypatch.setattr(
            startup_checks_module.shutil,
            "disk_usage",
            lambda path: full if Path(path).name == "second" else usage(path),
        )

        with pytest.raises(StartupCheckError, match="Insufficient disk space"):
            Server(str(config_path))


class TestTheRecoveryReport:
    """Every way the active library can fail to open reaches the recovery path.

    The desktop's recovery screen can only offer a way out of a failure it can
    recognise, so each case has to arrive as a ``LibraryUnavailableError`` that
    says which case it is - and none of them may leave a vault behind where
    the library used to be, which is what the fingerprint check prevents.
    """

    @pytest.fixture
    def hub_with_two(self, tmp_path):
        hub_path = str(tmp_path / "hub.db")
        kept = TestAVanishedVault._stamped(
            str(tmp_path / "kept"), "00000000-0000-4000-8000-0000000000aa"
        )
        gone = TestAVanishedVault._stamped(str(tmp_path / "gone"), GONE_UUID)
        hub = HubDatabase(hub_path)
        registry = LibraryRegistry(hub)
        registry.attach(kept, "Kept")
        gone_library = registry.attach(gone, "Gone")
        registry.set_active("Gone")
        hub.close()
        return hub_path, kept, gone, gone_library.uuid

    @staticmethod
    def _active_path(hub_path):
        hub = HubDatabase(hub_path)
        try:
            return LibraryRegistry(hub).active_library().path
        finally:
            hub.close()

    def test_a_missing_folder(self, hub_with_two):
        hub_path, kept, gone, _uuid = hub_with_two
        shutil.rmtree(gone)

        with pytest.raises(LibraryUnavailableError) as raised:
            bootstrap_hub(kept, hub_path)

        report = raised.value
        assert report.kind == LibraryUnavailableError.FOLDER_MISSING
        assert report.library.name == "Gone"
        assert [lib.name for lib in report.alternatives] == ["Kept"]
        assert not os.path.exists(gone)
        assert self._active_path(hub_path) == gone

    def test_a_deleted_vault(self, hub_with_two):
        hub_path, kept, gone, _uuid = hub_with_two
        os.remove(os.path.join(gone, "vault.db"))

        with pytest.raises(LibraryUnavailableError) as raised:
            bootstrap_hub(kept, hub_path)

        assert raised.value.kind == LibraryUnavailableError.VAULT_MISSING
        assert os.listdir(gone) == []

    def test_a_vault_of_a_different_library(self, hub_with_two):
        hub_path, kept, gone, _uuid = hub_with_two
        conn = sqlite3.connect(os.path.join(gone, "vault.db"))
        conn.execute(
            "UPDATE library_settings SET library_uuid = ?",
            ("00000000-0000-4000-8000-0000000000cc",),
        )
        conn.commit()
        conn.close()

        with pytest.raises(LibraryUnavailableError) as raised:
            bootstrap_hub(kept, hub_path)

        assert raised.value.kind == LibraryUnavailableError.FOREIGN
        assert "fingerprint conflict" in raised.value.reason
        # Not opened, so not migrated or re-stamped.
        assert vault_query(gone, "SELECT library_uuid FROM library_settings") == [
            ("00000000-0000-4000-8000-0000000000cc",)
        ]

    @pytest.mark.skipif(
        os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
        reason="needs POSIX file modes and a non-root user to make a file unreadable",
    )
    def test_an_unreadable_vault(self, hub_with_two):
        hub_path, kept, gone, _uuid = hub_with_two
        vault_path = os.path.join(gone, "vault.db")
        os.chmod(vault_path, 0)
        try:
            with pytest.raises(LibraryUnavailableError) as raised:
                bootstrap_hub(kept, hub_path)
        finally:
            os.chmod(vault_path, 0o600)

        assert raised.value.kind == LibraryUnavailableError.UNREADABLE
        # A permissions glitch is never offered "start over": the file is kept.
        assert os.listdir(gone) == ["vault.db"]

    def test_a_vault_that_is_not_a_database_still_asks_first(self, hub_with_two):
        """Garbage where the vault was is the start-over question, never an
        automatic new vault."""
        hub_path, kept, gone, _uuid = hub_with_two
        with open(os.path.join(gone, "vault.db"), "wb") as handle:
            handle.write(b"this is not a database at all" * 64)

        with pytest.raises(UnusableVaultError):
            bootstrap_hub(kept, hub_path)

        assert os.listdir(gone) == ["vault.db"]
        with open(os.path.join(gone, "vault.db"), "rb") as handle:
            assert handle.read().startswith(b"this is not a database")

    def test_starting_a_new_library_detaches_the_missing_one(
        self, hub_with_two, tmp_path, monkeypatch
    ):
        hub_path, kept, gone, gone_uuid = hub_with_two
        shutil.rmtree(gone)
        fresh = str(tmp_path / "fresh")
        monkeypatch.setenv(LIBRARY_REPLACE_ENV, gone_uuid)

        result = bootstrap_hub(fresh, hub_path)
        try:
            assert result.library.path == os.path.realpath(fresh)
            assert result.library.is_active
            assert result.library.name == "fresh"
            old = LibraryRegistry(result.hub).by_uuid(gone_uuid)
            # Detached, not forgotten: attaching it later revives its links.
            assert old is not None and not old.attached and not old.is_active
        finally:
            result.engine.close()
            result.hub.close()
        assert not os.path.exists(gone)

    def test_a_new_library_is_never_started_where_the_missing_one_was(
        self, hub_with_two, monkeypatch
    ):
        hub_path, kept, gone, gone_uuid = hub_with_two
        os.remove(os.path.join(gone, "vault.db"))
        monkeypatch.setenv(LIBRARY_REPLACE_ENV, gone_uuid)

        with pytest.raises(LibraryUnavailableError) as raised:
            bootstrap_hub(gone, hub_path)

        assert "Choose a different folder" in raised.value.reason
        assert os.listdir(gone) == []
        assert self._active_path(hub_path) == gone

    @pytest.mark.parametrize("where", ["inside", "parent", "other-library"])
    def test_a_new_library_never_overlaps_another(
        self, hub_with_two, tmp_path, monkeypatch, where
    ):
        """Inside or around the missing library, or around another one: refused
        before anything is created."""
        hub_path, kept, gone, gone_uuid = hub_with_two
        shutil.rmtree(gone)
        target = {
            "inside": os.path.join(gone, "sub"),
            "parent": str(tmp_path),
            "other-library": os.path.join(kept, "nested"),
        }[where]
        monkeypatch.setenv(LIBRARY_REPLACE_ENV, gone_uuid)

        with pytest.raises(LibraryUnavailableError) as raised:
            bootstrap_hub(target, hub_path)

        assert "Not starting a new library" in raised.value.reason
        assert not os.path.exists(gone)
        assert not os.path.exists(os.path.join(kept, "nested"))
        assert self._active_path(hub_path) == gone

    def test_a_replacement_folder_with_a_broken_vault_comes_back_to_the_screen(
        self, hub_with_two, tmp_path, monkeypatch
    ):
        hub_path, kept, gone, gone_uuid = hub_with_two
        shutil.rmtree(gone)
        fresh = tmp_path / "fresh"
        fresh.mkdir()
        (fresh / "vault.db").write_bytes(b"not a database" * 64)
        monkeypatch.setenv(LIBRARY_REPLACE_ENV, gone_uuid)

        with pytest.raises(LibraryUnavailableError) as raised:
            bootstrap_hub(str(fresh), hub_path)

        assert "Could not start a new library" in raised.value.reason
        assert (fresh / "vault.db").read_bytes().startswith(b"not a database")
        assert self._active_path(hub_path) == gone

    def test_the_desktop_record_fits_the_shells_output_tail(self, hub_with_two):
        hub_path, kept, gone, _uuid = hub_with_two
        shutil.rmtree(gone)
        with pytest.raises(LibraryUnavailableError) as raised:
            bootstrap_hub(kept, hub_path)
        long = raised.value.alternatives[0]
        raised.value.alternatives = [
            SimpleNamespace(id=n, uuid=long.uuid, name=f"lib {n}", path="x" * 900)
            for n in range(8)
        ]
        raised.value.reason = "r" * 3000

        line = app_module._library_unavailable_signal(raised.value)

        assert len(line) <= 3000
        record = json.loads(line.split("=", 1)[1])
        assert record["library"]["path"] == gone

    def test_a_new_library_in_a_folder_of_pictures_is_a_pending_import(
        self, hub_with_two, tmp_path, monkeypatch
    ):
        """As on first run: the pictures are offered for import, not a failure."""
        hub_path, kept, gone, gone_uuid = hub_with_two
        shutil.rmtree(gone)
        fresh = tmp_path / "pictures"
        fresh.mkdir()
        (fresh / "holiday.jpg").write_bytes(b"not really a jpeg")
        monkeypatch.setenv(LIBRARY_REPLACE_ENV, gone_uuid)

        result = bootstrap_hub(str(fresh), hub_path)
        try:
            assert result.library.path == os.path.realpath(fresh)
            assert result.library.is_active
            assert result.library.pending_import_at is not None
            assert not LibraryRegistry(result.hub).by_uuid(gone_uuid).attached
        finally:
            result.engine.close()
            result.hub.close()

    def test_a_replacement_that_fails_its_check_leaves_the_missing_one_active(
        self, hub_with_two, tmp_path, monkeypatch
    ):
        """The screen that comes back must still describe the registry as it is."""
        hub_path, kept, gone, gone_uuid = hub_with_two
        shutil.rmtree(gone)
        fresh = str(tmp_path / "fresh")
        monkeypatch.setenv(LIBRARY_REPLACE_ENV, gone_uuid)
        real_check = bootstrap_module.prevalidate_library_fingerprint

        def check(library):
            if library.path == os.path.realpath(fresh):
                raise HubBootstrapError("simulated: the new vault would not verify")
            return real_check(library)

        monkeypatch.setattr(bootstrap_module, "prevalidate_library_fingerprint", check)

        with pytest.raises(LibraryUnavailableError) as raised:
            bootstrap_hub(fresh, hub_path)

        assert "simulated" in raised.value.reason
        hub = HubDatabase(hub_path)
        try:
            registry = LibraryRegistry(hub)
            assert registry.active_library().uuid == gone_uuid
            assert registry.by_uuid(gone_uuid).attached
            # Rolled back, so it cannot block the next attempt as an overlap.
            assert not any(
                lib.path == os.path.realpath(fresh) for lib in registry.list_libraries()
            )
        finally:
            hub.close()

        monkeypatch.setattr(
            bootstrap_module, "prevalidate_library_fingerprint", real_check
        )
        result = bootstrap_hub(fresh, hub_path)
        try:
            assert result.library.path == os.path.realpath(fresh)
            assert result.library.is_active
        finally:
            result.engine.close()
            result.hub.close()

    def test_a_failure_after_switching_puts_the_missing_one_back(
        self, hub_with_two, tmp_path, monkeypatch
    ):
        """Detaching the old library is the last step; if it fails, nothing moved."""
        hub_path, kept, gone, gone_uuid = hub_with_two
        shutil.rmtree(gone)
        fresh = str(tmp_path / "fresh")
        monkeypatch.setenv(LIBRARY_REPLACE_ENV, gone_uuid)
        real_detach = LibraryRegistry.detach

        def detach(self, name_or_id):
            if self.get(name_or_id).uuid == gone_uuid:
                raise LibraryError("simulated: the hub refused the detach")
            return real_detach(self, name_or_id)

        monkeypatch.setattr(LibraryRegistry, "detach", detach)

        with pytest.raises(LibraryUnavailableError) as raised:
            bootstrap_hub(fresh, hub_path)

        assert "simulated" in raised.value.reason
        hub = HubDatabase(hub_path)
        try:
            registry = LibraryRegistry(hub)
            assert registry.active_library().uuid == gone_uuid
            assert not any(
                lib.path == os.path.realpath(fresh) for lib in registry.list_libraries()
            )
        finally:
            hub.close()

    def test_an_oversized_record_is_still_emitted_rather_than_hanging(
        self, hub_with_two
    ):
        """A library path too long to ever fit must not loop truncating the reason."""
        hub_path, kept, gone, _uuid = hub_with_two
        shutil.rmtree(gone)
        with pytest.raises(LibraryUnavailableError) as raised:
            bootstrap_hub(kept, hub_path)
        raised.value.library = SimpleNamespace(
            id=1,
            uuid=_uuid,
            name="Gone",
            path="p" * 4000,
            vault_path="p" * 4000 + "/vault.db",
        )
        raised.value.reason = "r" * 3000

        line = app_module._library_unavailable_signal(raised.value)

        # Whole, so the shell still finds the prefix in its 4000-character tail.
        assert len(line) <= 3000
        record = json.loads(line.split("=", 1)[1])
        assert record["alternatives"] == []
        assert record["reason"] == "r" * 200 + "…"
        assert record["library"]["uuid"] == _uuid

    def test_a_refused_new_library_changes_nothing_and_says_why(
        self, hub_with_two, monkeypatch
    ):
        """Picking a folder that is already a library leaves the registry as it was."""
        hub_path, kept, gone, gone_uuid = hub_with_two
        shutil.rmtree(gone)
        monkeypatch.setenv(LIBRARY_REPLACE_ENV, gone_uuid)

        with pytest.raises(LibraryUnavailableError) as raised:
            bootstrap_hub(kept, hub_path)

        assert 'overlaps the library "Kept"' in raised.value.reason
        hub = HubDatabase(hub_path)
        try:
            registry = LibraryRegistry(hub)
            assert registry.active_library().uuid == gone_uuid
            assert registry.by_uuid(gone_uuid).attached
        finally:
            hub.close()

    def test_the_replacement_names_one_library_only(
        self, hub_with_two, tmp_path, monkeypatch
    ):
        """A value meant for another library - or left in a shell - acts on nothing."""
        hub_path, kept, gone, _uuid = hub_with_two
        shutil.rmtree(gone)
        monkeypatch.setenv(LIBRARY_REPLACE_ENV, "1")

        with pytest.raises(LibraryUnavailableError):
            bootstrap_hub(str(tmp_path / "fresh"), hub_path)

        assert not os.path.exists(tmp_path / "fresh")
        assert self._active_path(hub_path) == gone

    def test_the_desktop_record_carries_what_the_screen_needs(self, hub_with_two):
        hub_path, kept, gone, gone_uuid = hub_with_two
        shutil.rmtree(gone)
        with pytest.raises(LibraryUnavailableError) as raised:
            bootstrap_hub(kept, hub_path)

        line = app_module._library_unavailable_signal(raised.value)
        assert line.startswith("PIXLSTASH_LIBRARY_UNAVAILABLE=")
        assert "\n" not in line
        record = json.loads(line.split("=", 1)[1])
        assert record["version"] == 1
        assert record["kind"] == "folder_missing"
        assert record["library"]["uuid"] == gone_uuid
        assert record["library"]["path"] == gone
        assert [alt["name"] for alt in record["alternatives"]] == ["Kept"]

        text = app_module._format_library_unavailable(raised.value)
        assert "libraries relocate" in text and "--same-library" in text
        assert "libraries activate" in text
        assert "Nothing was created or changed" in text


class TestLosingTheHub:
    def test_a_deleted_hub_is_recreated_and_the_server_still_starts(self, paths):
        """Hub loss must degrade, never block startup.

        What is lost is the password, the tokens and the preferences. What
        survives is every picture, tag, score and snapshot, because those live
        in the library.
        """
        hub_path, library_folder = paths
        bootstrap_upgrade(library_folder, hub_path).hub.close()
        os.remove(hub_path)

        result = bootstrap_hub(
            library_folder,
            hub_path,
        )

        assert result.library.is_active
        assert result.image_root == os.path.realpath(library_folder)
        # The vault's credentials were blanked by the first run, so there is
        # nothing left to re-migrate: the owner re-registers, as on a new install.
        assert (
            result.hub.connection.execute("SELECT COUNT(*) FROM user").fetchone()[0]
            == 0
        )
        assert vault_query(library_folder, "SELECT COUNT(*) FROM picture") == [(0,)]
        result.hub.close()

    def test_a_recreated_hub_mints_a_fresh_identity(self, paths):
        hub_path, library_folder = paths
        first = bootstrap_upgrade(library_folder, hub_path)
        original_uuid = first.library.uuid
        first.hub.close()
        os.remove(hub_path)

        second = bootstrap_hub(
            library_folder,
            hub_path,
        )

        # Hub loss is not import or recovery authority. The stamped value is
        # recorded only as an advisory vault fingerprint; a fresh hub mints a
        # fresh registry identity and never reads credentials from the vault.
        assert second.library.uuid != original_uuid
        assert second.library.vault_uuid == original_uuid
        assert (
            second.hub.connection.execute("SELECT COUNT(*) FROM usertoken").fetchone()[
                0
            ]
            == 0
        )
        second.hub.close()


def _make_portable_identity_db(path, marker):
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        PRAGMA journal_mode=WAL;
        CREATE TABLE user (
            id INTEGER PRIMARY KEY,
            username TEXT,
            password_hash TEXT,
            hidden_tags TEXT
        );
        CREATE TABLE usertoken (
            id INTEGER PRIMARY KEY,
            user_id INTEGER,
            token_hash TEXT
        );
        CREATE TABLE guest_session (
            id INTEGER PRIMARY KEY,
            cookie_token TEXT,
            user_token_id INTEGER
        );
        CREATE TABLE guest_score (
            id INTEGER PRIMARY KEY,
            guest_session_id INTEGER,
            score REAL
        );
        """
    )
    connection.execute(
        "INSERT INTO user VALUES (1, ?, ?, ?)",
        (f"user-{marker}", f"password-{marker}", f'tags-["{marker}"]'),
    )
    connection.execute("INSERT INTO usertoken VALUES (1, 1, ?)", (f"token-{marker}",))
    connection.execute(
        "INSERT INTO guest_session VALUES (1, ?, 1)", (f"cookie-{marker}",)
    )
    connection.execute("INSERT INTO guest_score VALUES (1, 1, 0.7)")
    connection.commit()
    return connection


def _assert_portable_identity_absent(path, marker):
    connection = sqlite3.connect(path)
    try:
        for table in ("user", "usertoken", "guest_session", "guest_score"):
            assert connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone() == (
                0,
            )
    finally:
        connection.close()
    for suffix in ("", "-wal", "-shm", "-journal"):
        candidate = str(path) + suffix
        if os.path.exists(candidate):
            assert marker.encode() not in Path(candidate).read_bytes()


class TestPortableIdentityScrub:
    def test_every_fsynced_fd_is_opened_with_write_access(self, tmp_path, monkeypatch):
        """Windows refuses to fsync a read-only handle (EBADF).

        CommitFileBuffers requires write access, so an ``O_RDONLY`` fd that is
        later fsynced works on Linux and fails on Windows - which is how the
        read-only opens in this module took down every test in backend-windows
        shard 2, through ``finalize_library_connection`` on every registered
        vault open. Linux cannot reproduce the EBADF, but it can assert the
        invariant that prevents it: any fd this module fsyncs must have been
        opened with write access. (Directory fds are exempt; those helpers
        already return early on ``nt``.)
        """
        from pixlstash.services import portable_identity

        marker = "FSYNC-FLAGS-PROBE"
        path = tmp_path / "vault.db"
        connection = _make_portable_identity_db(path, marker)

        readonly_fds = set()
        real_open = os.open

        def observing_open(target, flags, *args, **kwargs):
            fd = real_open(target, flags, *args, **kwargs)
            if not os.path.isdir(target) and (flags & os.O_ACCMODE) == os.O_RDONLY:
                readonly_fds.add(fd)
            return fd

        fsynced_readonly = []
        real_fsync = os.fsync

        def observing_fsync(fd):
            if fd in readonly_fds:
                fsynced_readonly.append(fd)
            return real_fsync(fd)

        monkeypatch.setattr(os, "open", observing_open)
        monkeypatch.setattr(os, "fsync", observing_fsync)

        portable_identity.sanitize_vault_connection(connection, str(path))
        connection.close()

        assert fsynced_readonly == [], "fsync on a read-only fd raises EBADF on Windows"
        # The scrub itself must still have done its job (the other direction).
        _assert_portable_identity_absent(path, marker)

    def test_live_scrub_erases_rows_wal_and_plaintext_markers(self, tmp_path):
        from pixlstash.services.portable_identity import sanitize_vault_connection

        marker = "LIVE-PORTABLE-SECRET-7f39"
        path = tmp_path / "vault.db"
        connection = _make_portable_identity_db(path, marker)
        sanitize_vault_connection(connection, str(path))
        connection.close()

        _assert_portable_identity_absent(path, marker)

    @pytest.mark.parametrize("compressed", [False, True])
    def test_historical_plain_and_compressed_0664_archives_are_scrubbed(
        self, tmp_path, compressed
    ):
        from pixlstash.services.portable_identity import sanitize_historical_snapshots
        from pixlstash.utils.snapshot_compression import (
            compress_snapshot,
            materialize_snapshot,
        )

        marker = f"HISTORICAL-SECRET-{compressed}-8a12"
        root = tmp_path / "library"
        snapshots = root / "snapshots"
        snapshots.mkdir(parents=True)
        source = tmp_path / "source.sqlite"
        _make_portable_identity_db(source, marker).close()
        suffix = ".sqlite.zst" if compressed else ".sqlite"
        archive = snapshots / f"archive{suffix}"
        if compressed:
            compress_snapshot(str(source), str(archive))
        else:
            archive.write_bytes(source.read_bytes())
        archive.chmod(0o664)

        live = sqlite3.connect(root / "vault.db")
        live.execute(
            "CREATE TABLE snapshot (id INTEGER PRIMARY KEY, relative_path TEXT, "
            "byte_size INTEGER)"
        )
        live.execute(
            "INSERT INTO snapshot VALUES (1, ?, 0)",
            (os.path.join("snapshots", archive.name),),
        )
        live.commit()
        sanitize_historical_snapshots(live, str(root))
        recorded_size = live.execute(
            "SELECT byte_size FROM snapshot WHERE id=1"
        ).fetchone()[0]
        live.close()

        assert recorded_size == archive.stat().st_size
        assert archive.stat().st_mode & 0o777 == 0o600
        materialized = tmp_path / "verified.sqlite"
        materialize_snapshot(str(archive), str(materialized))
        _assert_portable_identity_absent(materialized, marker)

    @pytest.mark.parametrize("registered", ["../../outside.sqlite", "ABSOLUTE"])
    def test_registered_snapshot_escape_is_refused_and_external_file_preserved(
        self, tmp_path, registered
    ):
        from pixlstash.services.portable_identity import (
            PortableIdentityScrubError,
            sanitize_historical_snapshots,
        )

        root = tmp_path / "library"
        (root / "snapshots").mkdir(parents=True)
        outside = tmp_path / "outside.sqlite"
        original = b"external-target-must-survive"
        outside.write_bytes(original)
        value = str(outside) if registered == "ABSOLUTE" else registered
        live = sqlite3.connect(root / "vault.db")
        live.execute(
            "CREATE TABLE snapshot (id INTEGER PRIMARY KEY, relative_path TEXT, "
            "byte_size INTEGER)"
        )
        live.execute("INSERT INTO snapshot VALUES (1, ?, 0)", (value,))
        live.commit()

        with pytest.raises(PortableIdentityScrubError, match="unsafe|escapes"):
            sanitize_historical_snapshots(live, str(root))
        live.close()
        assert outside.read_bytes() == original

    def test_archive_and_stale_scrub_symlinks_are_refused(self, tmp_path):
        from pixlstash.services.portable_identity import (
            PortableIdentityScrubError,
            sanitize_historical_snapshots,
        )

        root = tmp_path / "library"
        snapshots = root / "snapshots"
        snapshots.mkdir(parents=True)
        outside = tmp_path / "outside.sqlite"
        original = b"external-symlink-target"
        outside.write_bytes(original)
        (snapshots / "linked.sqlite").symlink_to(outside)
        live = sqlite3.connect(root / "vault.db")
        live.execute(
            "CREATE TABLE snapshot (id INTEGER PRIMARY KEY, relative_path TEXT, "
            "byte_size INTEGER)"
        )
        live.execute("INSERT INTO snapshot VALUES (1, 'snapshots/linked.sqlite', 0)")
        live.commit()
        with pytest.raises(PortableIdentityScrubError, match="symlink"):
            sanitize_historical_snapshots(live, str(root))

        (snapshots / "linked.sqlite").unlink()
        (snapshots / ".pixlstash_identity_scrub_evil").symlink_to(tmp_path)
        with pytest.raises(PortableIdentityScrubError, match="symlinked stale"):
            sanitize_historical_snapshots(live, str(root))
        live.close()
        assert outside.read_bytes() == original

    def test_corrupt_recompression_preserves_original_archive(
        self, tmp_path, monkeypatch
    ):
        import pixlstash.services.portable_identity as portable
        from pixlstash.utils.snapshot_compression import compress_snapshot

        source = tmp_path / "source.sqlite"
        _make_portable_identity_db(source, "CORRUPT-REWRITE-SECRET").close()
        archive = tmp_path / "archive.sqlite.zst"
        compress_snapshot(str(source), str(archive))
        original = archive.read_bytes()

        def corrupt_compression(_source, destination):
            with open(destination, "wb") as handle:
                handle.write(b"not-a-zstd-or-sqlite-file")
            return os.path.getsize(destination)

        monkeypatch.setattr(portable, "compress_snapshot", corrupt_compression)
        with pytest.raises(portable.PortableIdentityScrubError):
            portable.sanitize_snapshot_archive(str(archive))
        assert archive.read_bytes() == original

    def test_an_interrupted_scrub_resumes_instead_of_restarting(
        self, tmp_path, monkeypatch
    ):
        """Each archive records its own completion, so a restart skips it.

        Without this the whole loop was all-or-nothing: interrupting it (which
        is what a user does when a silent multi-minute startup looks like a
        hang) discarded every finished archive, so a large snapshot history
        could never get through the migration.
        """
        import pixlstash.services.portable_identity as portable

        root = tmp_path / "library"
        snapshots = root / "snapshots"
        snapshots.mkdir(parents=True)
        live = sqlite3.connect(root / "vault.db")
        live.execute(
            "CREATE TABLE snapshot (id INTEGER PRIMARY KEY, relative_path TEXT, "
            "byte_size INTEGER, identity_scrubbed_at TIMESTAMP)"
        )
        for index in range(3):
            archive = snapshots / f"archive{index}.sqlite"
            _make_portable_identity_db(archive, f"RESUME-SECRET-{index}").close()
            live.execute(
                "INSERT INTO snapshot (id, relative_path, byte_size) VALUES (?, ?, 0)",
                (index + 1, os.path.join("snapshots", archive.name)),
            )
        live.commit()

        real = portable.sanitize_snapshot_archive
        calls = []

        def fail_on_the_third(path):
            calls.append(path)
            if len(calls) == 3:
                raise portable.PortableIdentityScrubError("injected interruption")
            return real(path)

        monkeypatch.setattr(portable, "sanitize_snapshot_archive", fail_on_the_third)
        with pytest.raises(portable.PortableIdentityScrubError, match="injected"):
            portable.sanitize_historical_snapshots(live, str(root))

        marks = dict(
            live.execute("SELECT id, identity_scrubbed_at FROM snapshot").fetchall()
        )
        assert marks[1] is not None and marks[2] is not None, (
            "finished archives must record their own completion"
        )
        assert marks[3] is None, "the interrupted archive must stay unmarked"

        # Second run: only the unfinished archive is touched.
        resumed = []

        def track(path):
            resumed.append(path)
            return real(path)

        monkeypatch.setattr(portable, "sanitize_snapshot_archive", track)
        portable.sanitize_historical_snapshots(live, str(root))

        assert len(resumed) == 1, f"expected only the leftover archive, got {resumed}"
        assert resumed[0].endswith("archive2.sqlite")
        assert all(
            value is not None
            for value in dict(
                live.execute("SELECT id, identity_scrubbed_at FROM snapshot").fetchall()
            ).values()
        )
        live.close()

    def test_attached_library_scrubs_the_vault_and_defers_its_archives(self, tmp_path):
        """Startup scrubs the live vault; archives are left to the background.

        Rewriting every archive inline is minutes of work ahead of the listening
        socket, and serving does not depend on it: restore paths scrub whatever
        they materialize. So finalize must clear the vault's own identity rows
        and mark the library complete, while leaving the archive untouched and
        still claimed by ``identity_scrubbed_at IS NULL``.
        """
        folder = make_vault(str(tmp_path / "attached"), username="secondary")
        snapshots = tmp_path / "attached" / "snapshots"
        snapshots.mkdir()
        marker = "SECONDARY-LIBRARY-HISTORY-51ce"
        archive = snapshots / "legacy.sqlite"
        _make_portable_identity_db(archive, marker).close()
        before = archive.read_bytes()
        connection = sqlite3.connect(os.path.join(folder, "vault.db"))
        connection.execute(
            "CREATE TABLE snapshot (id INTEGER PRIMARY KEY, relative_path TEXT, "
            "byte_size INTEGER, identity_scrubbed_at TIMESTAMP)"
        )
        connection.execute(
            "INSERT INTO snapshot (id, relative_path, byte_size) "
            "VALUES (1, 'snapshots/legacy.sqlite', 0)"
        )
        connection.commit()
        connection.close()

        result = bootstrap_hub(folder, str(tmp_path / "hub.db"))
        assert result.library.identity_migration_state == "not_required"
        finalize_opened_library(result)
        assert result.library.identity_migration_state == "complete"

        # The live vault is clean...
        assert vault_query(folder, "SELECT COUNT(*) FROM user") == [(0,)]
        assert vault_query(folder, "SELECT COUNT(*) FROM usertoken") == [(0,)]
        # ...and the archive is untouched, still owed to the background finder.
        assert archive.read_bytes() == before
        assert vault_query(
            folder, "SELECT COUNT(*) FROM snapshot WHERE identity_scrubbed_at IS NULL"
        ) == [(1,)]
        result.engine.close()
        result.hub.close()


def make_unopenable_vault(folder):
    """A ``vault.db`` that is present and is not a database we can open.

    The shape that ended a first run on a traceback: the file exists, so
    ``register_pending`` is not used, and it does not validate, so ``attach``
    refuses. Bytes rather than SQLite, because "unopenable" has to cover a
    truncated or foreign file and not only an old schema.
    """
    os.makedirs(folder, exist_ok=True)
    vault = os.path.join(folder, "vault.db")
    with open(vault, "wb") as handle:
        handle.write(b"not a database, not even close")
    return vault


def make_pre_alembic_vault(folder):
    """A real vault from before Alembic: openable, upgradable, no version table."""
    os.makedirs(folder, exist_ok=True)
    conn = sqlite3.connect(os.path.join(folder, "vault.db"))
    for table in (
        "picture",
        "character",
        "face",
        "tag",
        "quality",
        "metadata",
        "pictureset",
    ):
        conn.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY)")
    conn.commit()
    conn.close()
    return os.path.join(folder, "vault.db")


class TestAVaultThatWillNotOpen:
    """Start-up asks a question about it rather than dying on it."""

    def test_bootstrap_raises_a_typed_error_and_touches_nothing(self, tmp_path):
        folder = str(tmp_path / "library")
        vault = make_unopenable_vault(folder)
        before = Path(vault).read_bytes()

        with pytest.raises(UnusableVaultError) as caught:
            bootstrap_hub(folder, str(tmp_path / "hub.db"))

        assert caught.value.folder == os.path.realpath(folder)
        assert caught.value.vault_path == vault
        assert "vault.db" in caught.value.reason
        assert Path(vault).read_bytes() == before, "refusing must not edit the file"

    def test_it_is_a_hub_bootstrap_error_so_existing_callers_report_it(self, tmp_path):
        """`app.main` already prints HubBootstrapError concisely; inherit that."""
        folder = str(tmp_path / "library")
        make_unopenable_vault(folder)

        with pytest.raises(HubBootstrapError):
            bootstrap_hub(folder, str(tmp_path / "hub.db"))

    def test_recreation_moves_the_old_file_aside_rather_than_deleting_it(
        self, tmp_path, monkeypatch
    ):
        folder = str(tmp_path / "library")
        vault = make_unopenable_vault(folder)
        before = Path(vault).read_bytes()
        # Sidecars travel with the database; a stale -wal beside a new vault is
        # its own bug report.
        for suffix in ("-wal", "-shm"):
            with open(f"{vault}{suffix}", "wb") as handle:
                handle.write(b"stale")
        monkeypatch.setenv("PIXLSTASH_RECREATE_VAULT", "1")

        result = bootstrap_hub(folder, str(tmp_path / "hub.db"))
        try:
            assert result.library.path == os.path.realpath(folder)
            assert not os.path.exists(vault), "the new vault is created on open"

            moved = [
                name
                for name in os.listdir(folder)
                if name.startswith("vault.db.unusable-")
            ]
            assert len(moved) == 3, f"database and both sidecars, got {sorted(moved)}"
            kept = next(name for name in moved if not name.endswith(("-wal", "-shm")))
            assert Path(os.path.join(folder, kept)).read_bytes() == before
        finally:
            result.engine.close()
            result.hub.close()

    def test_nothing_is_moved_without_the_explicit_authorisation(self, tmp_path):
        """An inherited '0' - or no variable at all - is not a yes."""
        folder = str(tmp_path / "library")
        make_unopenable_vault(folder)

        with pytest.raises(UnusableVaultError):
            bootstrap_hub(folder, str(tmp_path / "hub.db"))

        assert os.listdir(folder) == ["vault.db"]

    def test_a_pre_alembic_vault_is_opened_rather_than_recreated(self, tmp_path):
        """The regression itself: this vault upgrades, so it must never be offered
        the recovery that abandons it."""
        folder = str(tmp_path / "library")
        vault = make_pre_alembic_vault(folder)
        before = Path(vault).read_bytes()

        result = bootstrap_hub(folder, str(tmp_path / "hub.db"))
        try:
            assert result.library.path == os.path.realpath(folder)
            assert Path(vault).read_bytes() == before, "registration must not migrate"
            assert not any(
                name.startswith("vault.db.unusable-") for name in os.listdir(folder)
            )
        finally:
            result.engine.close()
            result.hub.close()


unreadable_files_work = pytest.mark.skipif(
    os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="needs POSIX mode bits and an account they apply to",
)


class TestAVaultThisMachineCannotRead:
    """A vault that will not open because of the machine, not its content.

    `validate_vault_folder` reports "not a PixlStash vault" and "this account
    cannot read the file" as the same `NotAVaultError`, so a vault left mode
    0000 by a bad restore - or held by another process, or on a full disk -
    used to be offered the one recovery that renames it away.
    """

    @staticmethod
    def _stamped(folder, fingerprint):
        make_vault(folder)
        vault = os.path.join(folder, "vault.db")
        conn = sqlite3.connect(vault)
        conn.execute("UPDATE library_settings SET library_uuid = ?", (fingerprint,))
        conn.commit()
        conn.close()
        return vault

    @unreadable_files_work
    def test_the_first_run_reports_it_instead_of_offering_to_start_over(self, tmp_path):
        folder = str(tmp_path / "library")
        make_vault(folder)
        vault = os.path.join(folder, "vault.db")
        os.chmod(vault, 0o000)

        try:
            with pytest.raises(HubBootstrapError) as raised:
                bootstrap_hub(folder, str(tmp_path / "hub.db"))

            assert not isinstance(raised.value, UnusableVaultError), (
                "a locked or unreadable vault must never be offered 'start over'"
            )
            assert "could not be read" in str(raised.value)
            assert sorted(os.listdir(folder)) == ["vault.db"], (
                "nothing may be moved aside"
            )
        finally:
            # In the `finally` because a failing assertion above would otherwise
            # leave a 0000 file behind for whatever runs next in this shard.
            os.chmod(vault, 0o600)

    @unreadable_files_work
    def test_a_later_run_does_not_rename_it_even_once_authorised(
        self, tmp_path, monkeypatch
    ):
        """The authorisation was given for a *different* diagnosis.

        `PIXLSTASH_RECREATE_VAULT=1` says yes to the question about a file this
        build cannot make sense of. A vault nobody could read was never that
        question, so the yes must not reach `set_aside_unusable_vault`.
        """
        folder = str(tmp_path / "library")
        hub_path = str(tmp_path / "hub.db")
        vault = self._stamped(folder, "00000000-0000-4000-8000-0000000000aa")
        hub = HubDatabase(hub_path)
        LibraryRegistry(hub).attach(folder, "Library 1")
        hub.close()
        os.chmod(vault, 0o000)
        monkeypatch.setenv("PIXLSTASH_RECREATE_VAULT", "1")

        try:
            with pytest.raises(HubBootstrapError) as raised:
                bootstrap_hub(folder, hub_path)

            assert not isinstance(raised.value, UnusableVaultError)
            assert sorted(os.listdir(folder)) == ["vault.db"]
        finally:
            os.chmod(vault, 0o600)


def sqlalchemy_operational_error(message):
    """An OperationalError shaped the way SQLAlchemy actually raises one."""
    return OperationalError("SELECT 1", {}, sqlite3.OperationalError(message))


class TestAVaultThatRegistersButWillNotMigrate:
    """Validation reads `sqlite_master`; the migration chain reads much more."""

    def _library(self, tmp_path):
        folder = str(tmp_path / "library")
        make_pre_alembic_vault(folder)
        registry = LibraryRegistry(HubDatabase(str(tmp_path / "hub.db")))
        return registry.attach(folder, "Library 1")

    def test_a_schema_failure_becomes_the_same_offer(self, tmp_path):
        library = self._library(tmp_path)

        unusable = unusable_vault_from_open_failure(library, NoSuchTableError("user"))

        assert unusable is not None
        assert unusable.vault_path == library.vault_path
        # "NoSuchTableError: user" alone reads as the word "user".
        assert "could not be upgraded" in unusable.reason
        assert "NoSuchTableError" in unusable.reason

    @pytest.mark.parametrize(
        "message",
        [
            "database is locked",
            "unable to open database file",
            "attempt to write a readonly database",
            "disk I/O error",
            "database disk image is malformed",
            # SQLITE_FULL says it in SQLite's words, ENOSPC in the OS's. A
            # full disk answered by abandoning the library is the worst
            # outcome this classification exists to prevent.
            "database or disk is full",
            "no space left on device",
            "out of memory",
        ],
    )
    def test_a_failure_about_the_machine_is_never_offered_a_recreate(
        self, tmp_path, message
    ):
        """A full disk must not be answered by abandoning a good library."""
        library = self._library(tmp_path)

        assert (
            unusable_vault_from_open_failure(
                library, sqlalchemy_operational_error(message)
            )
            is None
        )

    def test_a_file_that_is_not_a_database_is_still_offered_the_recovery(
        self, tmp_path
    ):
        """SQLITE_NOTADB is a statement about the file, not about the machine."""
        library = self._library(tmp_path)

        unusable = unusable_vault_from_open_failure(
            library, sqlalchemy_operational_error("file is not a database")
        )

        assert unusable is not None


class TestOpeningTheRegisteredVault:
    """`Server._open_registered_vault`'s branches, without standing up a Server."""

    def _server_double(self, tmp_path, failure, *, opened=None):
        folder = str(tmp_path / "library")
        make_pre_alembic_vault(folder)
        hub = HubDatabase(str(tmp_path / "hub.db"))
        registry = LibraryRegistry(hub)
        library = registry.attach(folder, "Library 1")
        attempts = []

        def build_vault(image_root):
            attempts.append(image_root)
            if len(attempts) == 1:
                raise failure
            return opened

        return SimpleNamespace(
            hub=hub,
            library_registry=registry,
            _hub_bootstrap=SimpleNamespace(library=library),
            build_vault=build_vault,
        ), attempts

    def test_a_schema_failure_raises_the_typed_error(self, tmp_path):
        double, attempts = self._server_double(tmp_path, NoSuchTableError("user"))

        with pytest.raises(UnusableVaultError):
            Server._open_registered_vault(double)

        assert len(attempts) == 1, "nothing is retried without authorisation"

    def test_an_environmental_failure_is_re_raised_untouched(self, tmp_path):
        double, _ = self._server_double(
            tmp_path, sqlalchemy_operational_error("database is locked")
        )

        with pytest.raises(OperationalError):
            Server._open_registered_vault(double)

    def test_an_authorised_retry_sets_the_old_file_aside_and_reopens(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("PIXLSTASH_RECREATE_VAULT", "1")
        sentinel = object()
        double, attempts = self._server_double(
            tmp_path, NoSuchTableError("user"), opened=sentinel
        )
        vault_path = double._hub_bootstrap.library.vault_path
        before = Path(vault_path).read_bytes()

        assert Server._open_registered_vault(double) is sentinel
        assert len(attempts) == 2

        folder = os.path.dirname(vault_path)
        moved = [n for n in os.listdir(folder) if n.startswith("vault.db.unusable-")]
        assert len(moved) == 1
        assert Path(os.path.join(folder, moved[0])).read_bytes() == before
        assert not os.path.exists(vault_path), "the replacement is made by the open"
        # Without this the new vault would be refused for carrying no fingerprint.
        assert double._hub_bootstrap.library.vault_uuid is None


class TestALibraryThisStartRegisteredThatWillNotOpen:
    """The failed start takes its own registration back.

    Left active, it won over the folder chosen next: every later start opened
    the same broken library again, whatever the config said.
    """

    @staticmethod
    def _config(tmp_path, folder):
        """Point the one config beside the hub at *folder*, as setup does."""
        config_path = tmp_path / "server-config.json"
        config_path.write_text(
            json.dumps({"image_root": str(folder), "disable_background_workers": True})
        )
        return str(config_path)

    @staticmethod
    def _rows(tmp_path):
        hub = HubDatabase(str(tmp_path / "hub.db"))
        try:
            return {
                library.path: (library.attached, library.is_active)
                for library in LibraryRegistry(hub).list_libraries(
                    include_detached=True
                )
            }
        finally:
            hub.close()

    def test_the_next_start_opens_the_folder_chosen_instead(self, tmp_path):
        broken = str(tmp_path / "broken")
        chosen = str(tmp_path / "chosen")
        vault = make_pre_alembic_vault(broken)
        with pytest.raises(UnusableVaultError):
            Server(self._config(tmp_path, broken))

        with Server(self._config(tmp_path, chosen)) as server:
            assert server.vault.image_root == chosen
            assert server.library_registry.active_library().path == chosen

        assert os.path.exists(vault), "the folder keeps its database"

    def test_a_first_start_that_ran_out_of_disk_can_be_repeated(
        self, tmp_path, monkeypatch
    ):
        """It leaves a database without a table, and that holds nothing to keep."""
        folder = str(tmp_path / "library")
        config_path = self._config(tmp_path, folder)

        def disk_full(*_args, **_kwargs):
            raise OperationalError(
                "CREATE TABLE", {}, sqlite3.OperationalError("disk is full")
            )

        with monkeypatch.context() as patched:
            patched.setattr("alembic.command.upgrade", disk_full)
            with pytest.raises(Exception, match="disk is full"):
                Server(config_path)
        with closing(sqlite3.connect(os.path.join(folder, "vault.db"))) as left:
            assert left.execute("SELECT 1 FROM sqlite_master").fetchone() is None

        with Server(config_path) as server:
            assert server.library_registry.active_library().path == folder

        assert not any(n.startswith("vault.db.unusable-") for n in os.listdir(folder))

    def test_an_empty_database_beside_pictures_is_not_in_the_way_of_their_import(
        self, tmp_path
    ):
        """The import builds its own database and then gives it this name."""
        folder = tmp_path / "library"
        folder.mkdir()
        (folder / "holiday.jpg").write_bytes(b"not really a jpeg")
        (folder / "vault.db").touch()

        with Server(self._config(tmp_path, folder)) as server:
            library = server.library_registry.active_library()
            assert library.pending_import_at is not None

        assert not (folder / "vault.db").exists()
        assert any(n.startswith("vault.db.unusable-") for n in os.listdir(folder))

    def test_starting_over_in_the_same_folder_still_works(self, tmp_path, monkeypatch):
        """The other answer to the same question: a new database there."""
        folder = str(tmp_path / "broken")
        make_pre_alembic_vault(folder)
        config_path = self._config(tmp_path, folder)
        with pytest.raises(UnusableVaultError):
            Server(config_path)
        monkeypatch.setenv(VAULT_RECREATE_ENV, "1")

        with Server(config_path) as server:
            assert server.vault.image_root == folder
            # Revived by this start, so it has to be made active again.
            assert server.library_registry.active_library().path == folder

        assert self._rows(tmp_path) == {folder: (True, True)}
        assert any(n.startswith("vault.db.unusable-") for n in os.listdir(folder))

    def test_the_same_folder_again_finishes_an_approved_identity_import(
        self, tmp_path, monkeypatch
    ):
        """The first start copied the tokens and stamped the vault, then failed.

        A new registration for the folder would leave them bound to the old one.
        """
        folder = str(tmp_path / "library")
        os.makedirs(folder, mode=0o700)
        vault = VaultDatabase(os.path.join(folder, "vault.db"))
        vault.run_task(
            lambda session: (
                session.add(User(id=1, username="owner", password_hash="a-hash")),
                session.flush(),
                session.add(
                    UserToken(
                        user_id=1,
                        token_hash=bcrypt.hash("test-old-token"),
                        token_prefix="test-old",
                        scope="ALL",
                    )
                ),
                session.commit(),
            )
        )
        vault.close()
        config_path = self._config(tmp_path, folder)

        def fail(connection, path, **kwargs):
            """As a full disk does: the rows are gone, the VACUUM fails."""
            connection.exec_driver_sql("DELETE FROM usertoken")
            connection.exec_driver_sql("DELETE FROM user")
            connection.commit()
            raise PortableIdentityScrubError("simulated: disk is full")

        with monkeypatch.context() as patched:
            patched.setattr(bootstrap_module, "sanitize_vault_connection", fail)
            with pytest.raises(PortableIdentityScrubError):
                Server(config_path, legacy_identity_prompt=lambda library: True)
        assert self._rows(tmp_path) == {folder: (False, False)}
        stamped = read_vault_uuid(folder)
        assert stamped

        with Server(config_path, legacy_identity_prompt=lambda library: True) as server:
            library = server.library_registry.active_library()
            assert (library.path, library.uuid) == (folder, stamped)
            assert library.identity_migration_state == "complete"
            client = TestClient(server.api)
            login = client.post("/login", json={"token": "test-old-token"})
            assert login.status_code == 200
            assert client.get("/api/v1/pictures").status_code == 200

    def test_a_library_registered_before_this_start_is_kept(self, tmp_path):
        folder = str(tmp_path / "library")
        make_pre_alembic_vault(folder)
        hub = HubDatabase(str(tmp_path / "hub.db"))
        LibraryRegistry(hub).attach(folder, "Mine")
        hub.close()

        with pytest.raises(UnusableVaultError):
            Server(self._config(tmp_path, tmp_path / "elsewhere"))

        assert self._rows(tmp_path) == {folder: (True, True)}

    def test_a_library_that_opened_is_kept_when_start_up_fails_later(
        self, tmp_path, monkeypatch
    ):
        opened = []
        open_vault = Server._open_registered_vault

        def remember(self):
            opened.append(open_vault(self))
            return opened[-1]

        def fail(self, *args, **kwargs):
            raise RuntimeError("simulated: a later step failed")

        monkeypatch.setattr(Server, "_open_registered_vault", remember)
        monkeypatch.setattr("pixlstash.server.AuthService.__init__", fail)
        folder = str(tmp_path / "library")

        with pytest.raises(RuntimeError, match="a later step failed"):
            Server(self._config(tmp_path, folder))

        # The constructor raised, so nobody else can close it.
        [vault] = opened
        vault.close()
        assert self._rows(tmp_path) == {folder: (True, True)}

    def test_an_unfinished_first_import_is_left_for_the_next_start_to_clear(
        self, tmp_path, monkeypatch
    ):
        """That start removes its temporary database, which needs the row."""
        pictures = tmp_path / "pictures"
        pictures.mkdir()
        (pictures / "holiday.jpg").write_bytes(b"not really a jpeg")

        def fail(self, *args, **kwargs):
            raise sqlalchemy_operational_error("database or disk is full")

        with monkeypatch.context() as patched:
            patched.setattr(Server, "build_vault", fail)
            with pytest.raises(OperationalError):
                Server(self._config(tmp_path, pictures))
        (pictures / registry_module.TEMP_VAULT_FILENAME).write_bytes(b"half written")
        chosen = str(tmp_path / "chosen")

        result = bootstrap_hub(chosen, str(tmp_path / "hub.db"))
        try:
            assert result.library.path == chosen
        finally:
            result.engine.close()
            result.hub.close()

        assert os.listdir(pictures) == ["holiday.jpg"]
        assert self._rows(tmp_path) == {chosen: (True, True)}

    @staticmethod
    def _stop_while_importing(tmp_path, library_folder):
        """Leave the hub as closing the app during another folder's import does."""
        pictures = tmp_path / "pictures"
        pictures.mkdir()
        (pictures / "holiday.jpg").write_bytes(b"not really a jpeg")
        hub = HubDatabase(str(tmp_path / "hub.db"))
        registry = LibraryRegistry(hub)
        registry.attach(library_folder, "Library 1")
        importing = registry.create(str(pictures), "Pictures", pending_import=True)
        registry.set_active(importing.id)
        hub.close()
        return str(pictures)

    def test_an_unfinished_import_gives_way_to_the_library_it_was_added_beside(
        self, tmp_path
    ):
        """The library of ``image_root`` is registered already, so it is opened."""
        folder = make_vault(str(tmp_path / "library"))
        pictures = self._stop_while_importing(tmp_path, folder)

        # The second start finds the unfinished import gone and nothing else.
        for _start in range(2):
            result = bootstrap_hub(folder, str(tmp_path / "hub.db"))
            try:
                assert (result.library.path, result.library.name) == (
                    folder,
                    "Library 1",
                )
                assert not result.registered_now
            finally:
                result.engine.close()
                result.hub.close()

            assert self._rows(tmp_path) == {folder: (True, True)}
            assert os.listdir(pictures) == ["holiday.jpg"]

    def test_an_unfinished_import_beside_a_missing_library_reports_it(self, tmp_path):
        """An unplugged drive reaches the recovery report, not a traceback."""
        folder = make_vault(str(tmp_path / "library"))
        # A library that was opened before carries its own id.
        conn = sqlite3.connect(os.path.join(folder, "vault.db"))
        conn.execute("UPDATE library_settings SET library_uuid = ?", (GONE_UUID,))
        conn.commit()
        conn.close()
        self._stop_while_importing(tmp_path, folder)
        shutil.rmtree(folder)

        with pytest.raises(LibraryUnavailableError) as raised:
            Server(self._config(tmp_path, folder))

        assert raised.value.kind == LibraryUnavailableError.FOLDER_MISSING
        assert not os.path.exists(folder)

    def test_a_replacement_gives_way_to_the_missing_library_again(
        self, tmp_path, monkeypatch
    ):
        """The recovery screen says nothing was changed, and offers it again."""
        missing = make_vault(str(tmp_path / "missing"))
        conn = sqlite3.connect(os.path.join(missing, "vault.db"))
        conn.execute("UPDATE library_settings SET library_uuid = ?", (GONE_UUID,))
        conn.commit()
        conn.close()
        hub = HubDatabase(str(tmp_path / "hub.db"))
        missing_uuid = LibraryRegistry(hub).attach(missing, "Missing").uuid
        hub.close()
        shutil.rmtree(missing)
        broken = str(tmp_path / "broken")
        make_pre_alembic_vault(broken)
        monkeypatch.setenv(LIBRARY_REPLACE_ENV, missing_uuid)

        with pytest.raises(UnusableVaultError):
            Server(self._config(tmp_path, broken))

        assert self._rows(tmp_path) == {
            missing: (True, True),
            broken: (False, False),
        }
        chosen = str(tmp_path / "chosen")
        with Server(self._config(tmp_path, chosen)) as server:
            assert server.vault.image_root == chosen


class TestLegacyAndRegistryReadsAreChecked:
    """Every short read of a vault goes through the same checks as its open.

    These readers used to call ``sqlite3.connect`` on the path directly, so a
    vault the guarded open would refuse - here one owned by another account -
    still had its owner, tokens, fingerprint and folders read, and its identity
    copied into the hub. Each now opens through ``checked_read_connection``.
    The foreign owner is faked on the vault's own ``lstat`` (the attacker's
    artifact), not via ``os.geteuid``, so the directory checks are untouched
    and only the file check can refuse. Every refusal is paired with the
    ordinary read still working.
    """

    @staticmethod
    def _foreign_owned(monkeypatch, vault_path):
        real_lstat = os.lstat
        target = os.path.realpath(vault_path)

        class _ForeignOwnerStat:
            def __init__(self, info):
                self._info = info
                self.st_uid = info.st_uid + 1

            def __getattr__(self, name):
                return getattr(self._info, name)

        monkeypatch.setattr(
            os,
            "lstat",
            lambda p, *a, **k: (
                _ForeignOwnerStat(real_lstat(p, *a, **k))
                if str(p) == target
                else real_lstat(p, *a, **k)
            ),
        )

        def no_connect(*_args, **_kwargs):
            raise AssertionError("sqlite3.connect ran before the location check")

        monkeypatch.setattr(sqlite3, "connect", no_connect)

    def test_a_legacy_owner_is_found_in_an_ordinary_vault(self, paths):
        _hub_path, folder = paths

        assert bootstrap_module._legacy_owner_present(os.path.join(folder, "vault.db"))

    def test_a_foreign_owned_legacy_vault_is_not_offered(self, paths, monkeypatch):
        _hub_path, folder = paths
        vault_path = os.path.join(folder, "vault.db")
        self._foreign_owned(monkeypatch, vault_path)

        assert not bootstrap_module._legacy_owner_present(vault_path)

    def test_a_foreign_owned_legacy_vault_cannot_be_prepared(self, paths, monkeypatch):
        hub_path, folder = paths
        hub = HubDatabase(hub_path)
        try:
            self._foreign_owned(monkeypatch, os.path.join(folder, "vault.db"))
            with pytest.raises(HubBootstrapError, match="not this user"):
                prepare_legacy_identity(hub, folder)
        finally:
            monkeypatch.undo()
            hub.close()

    def test_preparation_reads_the_owner_through_the_checks_itself(
        self, paths, monkeypatch
    ):
        """Not only through ``validate_vault_folder`` ahead of it: the read that
        hashes the owner and tokens is checked on its own account."""
        hub_path, folder = paths
        vault_path = os.path.join(os.path.realpath(folder), "vault.db")
        hub = HubDatabase(hub_path)
        try:
            monkeypatch.setattr(
                bootstrap_module, "validate_vault_folder", lambda _folder: vault_path
            )
            self._foreign_owned(monkeypatch, vault_path)
            with pytest.raises(HubBootstrapError, match="not this user"):
                prepare_legacy_identity(hub, folder)
        finally:
            monkeypatch.undo()
            hub.close()

    def test_a_vault_that_turns_foreign_after_approval_is_not_copied(
        self, paths, monkeypatch
    ):
        hub_path, folder = paths
        hub = HubDatabase(hub_path)
        prepare_legacy_identity(hub, folder)
        hub.close()

        real_connect = sqlite3.connect
        self._foreign_owned(monkeypatch, os.path.join(folder, "vault.db"))
        # bootstrap_hub opens the hub itself; only the vault read must not run.
        monkeypatch.setattr(sqlite3, "connect", real_connect)
        with pytest.raises(HubBootstrapError, match="not this user"):
            bootstrap_hub(folder, hub_path)
        monkeypatch.undo()

        with HubDatabase(hub_path) as reopened:
            assert reopened.fetchone("SELECT COUNT(*) FROM user")[0] == 0

    def test_an_ordinary_legacy_migration_still_copies_the_owner(self, paths):
        hub_path, folder = paths

        result = bootstrap_upgrade(folder, hub_path)
        try:
            assert result.migrated
            assert result.hub.fetchone("SELECT username FROM user")[0] == "owner"
        finally:
            result.engine.close()
            result.hub.close()

    def test_a_fingerprint_is_checked_only_on_a_vault_that_passes(
        self, paths, monkeypatch
    ):
        hub_path, folder = paths
        result = bootstrap_upgrade(folder, hub_path)
        library = result.library
        result.engine.close()
        result.hub.close()

        prevalidate_library_fingerprint(library)

        self._foreign_owned(monkeypatch, library.vault_path)
        with pytest.raises(HubBootstrapError, match="not this user"):
            prevalidate_library_fingerprint(library)

    def test_registry_readers_go_through_the_checks(self, paths, monkeypatch):
        from pixlstash.hub import registry as registry_module
        from pixlstash.trusted_sqlite import TrustedSQLiteLocationError

        _hub_path, folder = paths
        conn = sqlite3.connect(os.path.join(folder, "vault.db"))
        conn.execute("UPDATE library_settings SET library_uuid = 'fp-1'")
        conn.execute("CREATE TABLE import_folder (id INTEGER PRIMARY KEY, folder TEXT)")
        conn.execute("INSERT INTO import_folder (folder) VALUES ('/home/me/inbox')")
        conn.commit()
        conn.close()

        assert registry_module.validate_vault_folder(folder)
        assert read_vault_uuid(folder) == "fp-1"
        assert registry_module.read_vault_folder_roots(folder) == ["/home/me/inbox"]

        self._foreign_owned(monkeypatch, os.path.join(folder, "vault.db"))
        with pytest.raises(registry_module.UntrustedVaultError) as raised:
            registry_module.validate_vault_folder(folder)
        assert isinstance(raised.value, LibraryError)
        assert isinstance(raised.value, TrustedSQLiteLocationError)
        assert not isinstance(raised.value, registry_module.NotAVaultError)
        assert read_vault_uuid(folder) is None
        assert registry_module.read_vault_folder_roots(folder) == []


class TestAWindowsLegacyLoginIsImportedOnlyFromThisAccountsFiles:
    """R2-4: location is the user's choice; importing a login is not.

    On Windows other accounts' write access is reported and the open goes
    ahead. Copying a password hash and tokens into the hub is refused when the
    legacy vault or a sidecar is owned by another account: a replacement is
    always the planter's, a real legacy vault on this computer is this user's.
    Simulated on Linux with the vector reader. Only the guard module sees
    ``os.name == "nt"``: the registry and the hub use ``pathlib``, which
    cannot build a Windows path on Linux.
    """

    @pytest.fixture
    def windows(self, monkeypatch):
        class _WindowsOs:
            name = "nt"

            def __getattr__(self, attribute):
                return getattr(os, attribute)

        def install(overrides=None):
            monkeypatch.setattr(trusted_sqlite_module, "os", _WindowsOs())
            return install_fake_windows_security(monkeypatch, overrides)

        return install

    def test_a_foreign_owned_legacy_vault_is_not_prepared(self, paths, windows):
        hub_path, folder = paths
        vault_path = os.path.join(os.path.realpath(folder), "vault.db")
        with HubDatabase(hub_path) as hub:
            windows({vault_path: security(owner=SOMEONE_ELSE)})
            with pytest.raises(HubBootstrapError, match="does not import a login"):
                prepare_legacy_identity(hub, folder)

    @pytest.mark.parametrize("suffix", ["-wal", "-journal"])
    def test_a_foreign_owned_sidecar_is_not_imported_from(self, paths, windows, suffix):
        hub_path, folder = paths
        vault_path = os.path.join(os.path.realpath(folder), "vault.db")
        with open(vault_path + suffix, "wb"):
            pass
        with HubDatabase(hub_path) as hub:
            windows({vault_path + suffix: security(owner=SOMEONE_ELSE)})
            with pytest.raises(HubBootstrapError, match="does not import a login"):
                prepare_legacy_identity(hub, folder)

    def test_a_vault_of_ours_in_a_folder_others_can_write_is_prepared(
        self, paths, windows, caplog
    ):
        """The other direction: an ordinary ``D:\\\\`` folder must still upgrade."""
        hub_path, folder = paths
        resolved = os.path.realpath(folder)
        with HubDatabase(hub_path) as hub:
            modify = profile_default_dacl() + (
                allow(AUTHENTICATED_USERS, 0x001301BF, flags=0x03),
            )
            windows(
                {
                    resolved: security(dacl=modify),
                    os.path.join(resolved, "vault.db"): security(dacl=modify),
                }
            )
            library = prepare_legacy_identity(hub, folder)

        assert library.identity_migration_state == "pending"
        assert any(
            "Authenticated Users" in r.getMessage() and r.levelname == "WARNING"
            for r in caplog.records
        )

    def test_a_vault_that_turns_foreign_after_approval_is_not_copied(
        self, paths, windows
    ):
        hub_path, folder = paths
        vault_path = os.path.join(os.path.realpath(folder), "vault.db")
        with HubDatabase(hub_path) as hub:
            windows()
            library = prepare_legacy_identity(hub, folder)
            windows({vault_path: security(owner=SOMEONE_ELSE)})
            with pytest.raises(HubBootstrapError, match="does not import a login"):
                bootstrap_module._copy_legacy_identity_if_needed(hub, library)
            assert hub.fetchone("SELECT COUNT(*) FROM user")[0] == 0

    def test_a_vault_of_ours_is_copied(self, paths, windows):
        hub_path, folder = paths
        with HubDatabase(hub_path) as hub:
            windows()
            library = prepare_legacy_identity(hub, folder)
            assert bootstrap_module._copy_legacy_identity_if_needed(hub, library)
            assert hub.fetchone("SELECT username FROM user")[0] == "owner"

    def test_a_vault_swapped_right_after_its_owner_was_read_is_not_imported(
        self, paths, windows, monkeypatch
    ):
        """R3-1, the reviewer's reproduction: the owner check and the read must
        be about one object. A planted, foreign-owned copy is renamed over the
        vault right after the third look at its owner - on the old code, just
        after the separate pre-check passed on the legitimate file."""
        hub_path, folder = paths
        resolved = os.path.realpath(folder)
        vault_path = os.path.join(resolved, "vault.db")
        planted = os.path.join(resolved, "planted.db")
        shutil.copyfile(vault_path, planted)
        conn = sqlite3.connect(planted)
        conn.execute("UPDATE user SET password_hash = 'attackers-hash'")
        conn.commit()
        conn.close()
        foreign_inode = os.stat(planted).st_ino
        looks = 0

        def read(path):
            nonlocal looks
            inode = os.lstat(path).st_ino
            answer = security(owner=SOMEONE_ELSE if inode == foreign_inode else ME)
            if path == vault_path:
                looks += 1
                if looks == 3:
                    os.replace(planted, vault_path)
            return answer

        with HubDatabase(hub_path) as hub:
            windows()
            monkeypatch.setattr(trusted_sqlite_module, "_read_windows_security", read)
            with pytest.raises(HubBootstrapError):
                prepare_legacy_identity(hub, folder)
            assert looks >= 3, "the swap never happened"
            assert (
                hub.fetchone("SELECT COUNT(*) FROM identity_migration_operation")[0]
                == 0
            )
