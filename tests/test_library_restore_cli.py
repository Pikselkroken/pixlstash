"""End-to-end cover for `pixlstash-cli libraries restore`.

Backs a library up and restores it, because the two halves only mean anything
together: the archive's ``images/`` prefix, the hub-versus-server-config
question and the preserved pair are all round-trip properties. A test that
asserted against a hand-built tar would be asserting against this file's idea of
a backup rather than against what ``backup`` writes.

The environment is module-scoped per the repository's fixture policy: a restore
is filesystem work, so the cost here is the vault and hub each case needs, not a
server. Every case gets its own config dir and destination inside one shared
temp root, which keeps them independent without rebuilding anything expensive.
"""

from __future__ import annotations

import errno
import io
import json
import ntpath
import os
import shutil
import sqlite3
import stat
import tarfile
import logging
import tempfile
from datetime import datetime, timezone

import pytest

from sqlmodel import select

from pixlstash.auth import AuthService
from pixlstash.cli import main
from pixlstash.db_models.user_token import UserToken
from pixlstash.hub.engine import HubEngine
from pixlstash.hub.db import HubDatabase
from pixlstash.hub.registry import VAULT_FILENAME, LibraryRegistry
from pixlstash.server_config_io import RETIRED_RENDER_SWEEP_KEY, SHARE_LINK_RESET_KEY
from pixlstash.services import library_restore_service as restore_module
from pixlstash.services.library_restore_service import (
    SERVER_CONFIG_FILENAME,
    RestoreError,
    _extract,
    _safe_member_target,
    plan_restore,
)
from pixlstash.services.snapshot_service import _copy_skin_detail_maps
from pixlstash.utils.service.share_copies import make_share_copies, share_links_root

_VAULT_SCHEMA = (
    "CREATE TABLE picture (id INTEGER PRIMARY KEY, file_path TEXT)",
    "CREATE TABLE tag (id INTEGER PRIMARY KEY)",
    "CREATE TABLE alembic_version (version_num TEXT)",
    "CREATE TABLE library_settings (library_uuid TEXT)",
)


@pytest.fixture(scope="module")
def temp_root():
    """One temp root for the module; each case gets a subdirectory of it."""
    with tempfile.TemporaryDirectory(prefix="pixlstash_restore_tests_") as root:
        yield root


def _make_library(folder: str, *, pictures: int, revision: str) -> str:
    """Create a minimal but genuine library folder, returning its uuid."""
    os.makedirs(folder, exist_ok=True)
    os.chmod(folder, 0o700)
    conn = sqlite3.connect(os.path.join(folder, VAULT_FILENAME))
    try:
        for statement in _VAULT_SCHEMA:
            conn.execute(statement)
        library_uuid = f"uuid-for-{os.path.basename(folder)}"
        conn.execute("INSERT INTO alembic_version VALUES (?)", (revision,))
        conn.execute("INSERT INTO library_settings VALUES (?)", (library_uuid,))
        for index in range(pictures):
            name = f"picture-{index}.jpg"
            with open(os.path.join(folder, name), "wb") as handle:
                handle.write(b"\xff\xd8\xff" + bytes([index]))
            conn.execute("INSERT INTO picture (file_path) VALUES (?)", (name,))
        conn.commit()
    finally:
        conn.close()
    return library_uuid


def _current_revision() -> str:
    """A revision the backup's validation will accept."""
    from pixlstash.services.library_switch_service import known_vault_revisions

    return sorted(known_vault_revisions())[0]


def _install(root: str, name: str, *, pictures: int = 3) -> dict:
    """Build a config dir with a hub and one registered, active library."""
    config_dir = os.path.join(root, name, "config")
    library_dir = os.path.join(root, name, "images")
    # 0700 on every level: HubDatabase refuses a group/world-writable directory
    # *or ancestor*, because another account could swap the database or its WAL
    # out from under it. makedirs applies its mode only to the leaf.
    os.makedirs(config_dir, exist_ok=True)
    os.chmod(os.path.join(root, name), 0o700)
    os.chmod(config_dir, 0o700)
    _make_library(library_dir, pictures=pictures, revision=_current_revision())

    hub_path = os.path.join(config_dir, "hub.db")
    hub = HubDatabase(hub_path)
    try:
        registry = LibraryRegistry(hub)
        library = registry.attach(library_dir, name)
        registry.set_active(library.id)
    finally:
        hub.close()

    with open(os.path.join(config_dir, SERVER_CONFIG_FILENAME), "w") as handle:
        json.dump({"image_root": library_dir, "port": 9999}, handle)

    return {
        "config_dir": config_dir,
        "hub_path": hub_path,
        "library_dir": library_dir,
        "name": name,
    }


def _backup(install: dict, destination: str) -> int:
    return main(
        [
            "--hub",
            install["hub_path"],
            "libraries",
            "backup",
            install["name"],
            destination,
        ]
    )


def _restore(install: dict, archive: str, folder: str, *, yes: bool = True) -> int:
    argv = ["--hub", install["hub_path"], "libraries", "restore", archive, folder]
    if yes:
        argv.append("--yes")
    return main(argv)


def _scratch_dirs(root: str) -> set[str]:
    """Staging directories currently under *root*, so a leak can be attributed."""
    return {
        entry for entry in os.listdir(root) if entry.startswith(".pixlstash-restore-")
    }


def _active_library(hub_path: str):
    hub = HubDatabase(hub_path)
    try:
        return LibraryRegistry(hub).active_library()
    finally:
        hub.close()


def test_restore_round_trip_publishes_library_and_preserves_the_old_pair(
    temp_root, capsys
):
    """The core promise: pictures land, the restored library opens, the old one survives."""
    # A space in the name on purpose: it reaches the printed launch commands,
    # which are useless if they cannot be pasted.
    source = _install(temp_root, "round trip", pictures=4)
    archive = os.path.join(temp_root, "round-trip.tar.zst")
    assert _backup(source, archive) == 0
    capsys.readouterr()

    # Read through a context manager: the restore MOVES hub.db, and on Windows
    # an open handle blocks the rename, which would fail here and nowhere else.
    with open(source["hub_path"], "rb") as handle:
        original_hub_bytes = handle.read()
    destination = os.path.join(temp_root, "round-trip-restored")
    assert _restore(source, archive, destination) == 0
    out = capsys.readouterr().out

    # The library files sit beside vault.db, not under an images/ subfolder.
    assert os.path.isfile(os.path.join(destination, VAULT_FILENAME))
    assert not os.path.isdir(os.path.join(destination, "images"))
    assert sorted(
        name for name in os.listdir(destination) if name.endswith(".jpg")
    ) == [f"picture-{index}.jpg" for index in range(4)]

    # The restored hub is live and its library points at the new folder.
    active = _active_library(source["hub_path"])
    assert active is not None
    assert active.path == os.path.realpath(destination)

    # The previous pair is preserved, intact, and launchable on its own.
    preserved = [
        os.path.join(source["config_dir"], entry)
        for entry in os.listdir(source["config_dir"])
        if entry.startswith("pre-restore-")
    ]
    assert len(preserved) == 1
    preserved_dir = preserved[0]
    with open(os.path.join(preserved_dir, "hub.db"), "rb") as handle:
        assert handle.read() == original_hub_bytes
    preserved_active = _active_library(os.path.join(preserved_dir, "hub.db"))
    assert preserved_active is not None
    assert preserved_active.path == os.path.realpath(source["library_dir"])

    # Both launch commands are printed, labelled, and shell-safe.
    assert "RESTORED" in out and "PREVIOUS" in out
    restored_config = os.path.join(source["config_dir"], SERVER_CONFIG_FILENAME)
    previous_config = os.path.join(preserved_dir, SERVER_CONFIG_FILENAME)
    assert f'--server-config "{restored_config}"' in out
    assert f'--server-config "{previous_config}"' in out

    # The original library folder was not touched.
    assert os.path.isfile(os.path.join(source["library_dir"], VAULT_FILENAME))

    # image_root follows the restored library; machine settings are carried over.
    with open(os.path.join(source["config_dir"], SERVER_CONFIG_FILENAME)) as handle:
        config = json.load(handle)
    assert config["image_root"] == destination
    assert config["port"] == 9999


def _share_a_set(hub_path: str, library_uuid: str) -> None:
    """Store a set share link in the hub, as a build before the reset made it."""
    engine = HubEngine(hub_path)
    try:
        user = AuthService(engine, {}, None, logging.getLogger("test")).ensure_user()

        def add(session):
            session.add(
                UserToken(
                    user_id=user.id,
                    library_uuid=library_uuid,
                    token_hash="example-not-a-real-hash",
                    token_prefix="example-",
                    description="old set link",
                    scope="READ",
                    resource_type="picture_set",
                    resource_id=1,
                    created_at=datetime.now(timezone.utc),
                )
            )
            session.commit()

        engine.run_task(add)
    finally:
        engine.close()


def test_a_restored_hub_runs_the_set_and_person_link_reset_again(temp_root, capsys):
    """The config marker vouches for the hub it was written beside. A restore
    brings an older hub back, possibly with set links from before the reset,
    while carrying the config forward: the marker goes, and the next open
    revokes the old link."""
    source = _install(temp_root, "reset marker", pictures=1)
    library_uuid = _active_library(source["hub_path"]).uuid
    _share_a_set(source["hub_path"], library_uuid)
    config_path = os.path.join(source["config_dir"], SERVER_CONFIG_FILENAME)
    with open(config_path) as handle:
        config = json.load(handle)
    config[SHARE_LINK_RESET_KEY] = [library_uuid]
    config[RETIRED_RENDER_SWEEP_KEY] = [library_uuid]
    with open(config_path, "w") as handle:
        json.dump(config, handle)
    archive = os.path.join(temp_root, "reset-marker.tar.zst")
    assert _backup(source, archive) == 0
    assert _restore(source, archive, os.path.join(temp_root, "reset-restored")) == 0
    capsys.readouterr()

    with open(config_path) as handle:
        restored_config = json.load(handle)
    assert SHARE_LINK_RESET_KEY not in restored_config
    assert RETIRED_RENDER_SWEEP_KEY not in restored_config
    assert restored_config["port"] == 9999, "the machine's settings are kept"

    restored_uuid = _active_library(source["hub_path"]).uuid
    engine = HubEngine(source["hub_path"])
    try:
        auth = AuthService(
            engine, restored_config, config_path, logging.getLogger("test")
        )
        assert auth.revoke_set_and_person_links_once(restored_uuid) == 1
        left = engine.run_task(
            lambda session: session.exec(
                select(UserToken).where(UserToken.description == "old set link")
            ).all()
        )
        assert left == []
    finally:
        engine.close()


class _FakeTerminal(io.StringIO):
    """A stderr that claims to be a terminal, so the bar is not auto-suppressed."""

    def isatty(self) -> bool:
        return True


def test_progress_is_drawn_on_a_terminal_and_silent_off_one(temp_root, monkeypatch):
    """Both directions, because either failure is invisible.

    A bar that never draws looks like a hung command; one that draws into a cron
    log fills the mail with redraw escapes. Neither shows up in a test that only
    checks the command succeeded.
    """
    from pixlstash.services import library_restore_service as restore

    source = _install(temp_root, "progress")
    archive = os.path.join(temp_root, "progress.tar.zst")
    assert _backup(source, archive) == 0

    terminal = _FakeTerminal()
    monkeypatch.setattr("sys.stderr", terminal)
    assert restore.progress_disabled() is False
    # Cleaned up explicitly: restore_scratch stages beside the destination, so a
    # leaked one lands in the shared temp_root and shows up as another test's
    # leftover.
    scratch = restore.restore_scratch(os.path.join(temp_root, "p1"))
    try:
        restore._extract(archive, scratch)
    finally:
        restore.remove_scratch(scratch)
    assert "Restoring" in terminal.getvalue(), "no progress bar on a terminal"

    # Backup draws one too, from the same decision.
    backup_terminal = _FakeTerminal()
    monkeypatch.setattr("sys.stderr", backup_terminal)
    assert _backup(source, os.path.join(temp_root, "progress-2.tar.zst")) == 0
    assert "Archiving" in backup_terminal.getvalue(), "no progress bar on backup"

    quiet = io.StringIO()  # a plain buffer is not a tty
    monkeypatch.setattr("sys.stderr", quiet)
    assert restore.progress_disabled() is True
    scratch = restore.restore_scratch(os.path.join(temp_root, "p2"))
    try:
        restore._extract(archive, scratch)
    finally:
        restore.remove_scratch(scratch)
    assert quiet.getvalue() == "", "progress bar drawn into a non-terminal"


def test_restore_warns_about_space_in_the_one_prompt_it_already_asks(
    temp_root, capsys, monkeypatch
):
    """A shortfall is a warning beside the existing question, not a second one.

    Two prompts about one decision is how people learn to hold down `y`. It also
    has to appear *before* anything is unpacked - the whole reason planning
    reads only the front of the archive.
    """
    from pixlstash.services import library_restore_service as restore

    source = _install(temp_root, "no-room")
    archive = os.path.join(temp_root, "no-room.tar.zst")
    assert _backup(source, archive) == 0
    capsys.readouterr()

    # Pretend the filesystem is nearly full, whatever it actually is.
    monkeypatch.setattr(restore, "space_shortfall", lambda path, needed: (needed, 1024))
    destination = os.path.join(temp_root, "no-room-restored")
    scratch_before = _scratch_dirs(temp_root)

    asked: list[str] = []

    def decline(prompt: str) -> str:
        asked.append(prompt)
        return "n"

    monkeypatch.setattr("builtins.input", decline)
    assert _restore(source, archive, destination, yes=False) == 1

    captured = capsys.readouterr()
    assert "may not have room" in captured.err
    assert "is free" in captured.err
    # Exactly one question, and it is the ordinary one.
    assert len(asked) == 1, asked
    assert "Restore it?" in asked[0]

    assert "Cancelled" in captured.out
    assert not os.path.exists(destination)
    assert not any(
        entry.startswith("pre-restore-") for entry in os.listdir(source["config_dir"])
    )
    assert scratch_before == _scratch_dirs(temp_root), (
        "a declined restore staged something anyway"
    )


def test_restore_survives_scratch_and_config_on_different_filesystems(
    temp_root, capsys, monkeypatch
):
    """The reported crash: ~/Pictures and ~/.config on separate mounts.

    Staging happens beside the restored library so publishing it is a rename;
    the hub has to reach the config directory, which is routinely a different
    filesystem, and ``os.replace`` across one raises EXDEV. Simulated by making
    ``os.replace`` refuse exactly the cross-directory hub move, because a real
    second filesystem is not available in the gate.
    """
    source = _install(temp_root, "cross-device")
    archive = os.path.join(temp_root, "cross-device.tar.zst")
    assert _backup(source, archive) == 0
    capsys.readouterr()

    real_replace = os.replace
    config_dir = source["config_dir"]

    def refuse_cross_device(src, dst, *args, **kwargs):
        # Exactly the reported shape: the config directory is its own mount, so
        # anything renamed *into* it from elsewhere fails. Renames within one
        # directory, and the library publication inside the temp root, are
        # ordinary same-filesystem moves and must still work.
        entering_config = os.path.dirname(str(dst)) == config_dir
        from_elsewhere = os.path.dirname(str(src)) != config_dir
        if entering_config and from_elsewhere:
            raise OSError(errno.EXDEV, "Invalid cross-device link", str(src))
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", refuse_cross_device)
    destination = os.path.join(temp_root, "cross-device-restored")
    assert _restore(source, archive, destination) == 0, capsys.readouterr().err

    # The hub really did land, and the restored library is the active one.
    active = _active_library(source["hub_path"])
    assert active is not None
    assert active.path == os.path.realpath(destination)


@pytest.fixture
def empty_drive(monkeypatch):
    """Make an empty folder that is a drive of its own: no rename enters or leaves it.

    Simulated, because the gate has no second filesystem to mount.
    """

    def make(folder: str) -> str:
        os.makedirs(folder, mode=0o700)
        real_replace, real_ismount = os.replace, os.path.ismount

        def on_drive(path) -> bool:
            return os.path.abspath(path).startswith(folder + os.sep)

        def replace(src, dst, *args, **kwargs):
            if on_drive(src) != on_drive(dst):
                raise OSError(errno.EXDEV, "Invalid cross-device link", str(src))
            return real_replace(src, dst, *args, **kwargs)

        monkeypatch.setattr(os, "replace", replace)
        monkeypatch.setattr(
            os.path, "ismount", lambda path: path == folder or real_ismount(path)
        )
        return folder

    return make


def _assert_only_the_library_is_in(folder: str) -> None:
    """The three pictures and the vault, and no staging folder left behind."""
    assert sorted(os.listdir(folder)) == sorted(
        [VAULT_FILENAME, "picture-0.jpg", "picture-1.jpg", "picture-2.jpg"]
    )


def test_restore_fills_an_empty_drive(temp_root, capsys, monkeypatch, empty_drive):
    """Unpacked beside the drive, the library could not be renamed onto it, and the
    restore said so only after the whole archive was unpacked."""
    source = _install(temp_root, "to-drive")
    archive = os.path.join(temp_root, "to-drive.tar.zst")
    assert _backup(source, archive) == 0
    capsys.readouterr()
    drive = empty_drive(os.path.join(temp_root, "drive"))
    beside = set(os.listdir(temp_root))
    measured = []
    monkeypatch.setattr(
        restore_module,
        "space_shortfall",
        lambda path, needed: measured.append(path),
    )

    assert _restore(source, archive, drive) == 0, capsys.readouterr().err

    _assert_only_the_library_is_in(drive)
    assert set(os.listdir(temp_root)) == beside
    assert _active_library(source["hub_path"]).path == os.path.realpath(drive)
    # The room that counts is the drive's own.
    assert measured == [drive]


@pytest.mark.skipif(
    os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="needs a folder this user may not write to",
)
def test_restore_fills_an_empty_folder_below_one_it_may_not_write_to(temp_root, capsys):
    """The owner's folder below a mount root that belongs to the system."""
    source = _install(temp_root, "to-owned-folder")
    archive = os.path.join(temp_root, "to-owned-folder.tar.zst")
    assert _backup(source, archive) == 0
    capsys.readouterr()
    parent = os.path.join(temp_root, "system-folder")
    folder = os.path.join(parent, "mine")
    os.makedirs(folder, mode=0o700)
    os.chmod(parent, 0o500)
    try:
        assert _restore(source, archive, folder) == 0, capsys.readouterr().err
        assert os.listdir(parent) == ["mine"]
        _assert_only_the_library_is_in(folder)
    finally:
        os.chmod(parent, 0o700)


def test_a_folder_on_the_same_drive_is_still_unpacked_beside_it(temp_root):
    """A restore that is killed leaves its staging folder. Beside the destination it
    does not stop the next try; inside, the folder would no longer be empty."""
    existing = os.path.join(temp_root, "empty-folder")
    os.makedirs(existing)
    for folder in (existing, os.path.join(temp_root, "not-made-yet")):
        scratch = restore_module.restore_scratch(folder)
        try:
            assert os.path.dirname(scratch) == temp_root
        finally:
            restore_module.remove_scratch(scratch)


def test_a_restore_that_fails_leaves_an_empty_drive_empty(
    temp_root, capsys, monkeypatch, empty_drive
):
    source = _install(temp_root, "drive-withdrawn")
    archive = os.path.join(temp_root, "drive-withdrawn.tar.zst")
    assert _backup(source, archive) == 0
    capsys.readouterr()
    drive = empty_drive(os.path.join(temp_root, "drive-withdrawn-to"))

    def refuse(hub_copy, plan):
        assert VAULT_FILENAME in os.listdir(drive), "nothing was published yet"
        raise RestoreError("test-hub-refused")

    monkeypatch.setattr(restore_module, "_point_hub_at", refuse)
    assert _restore(source, archive, drive) == 1
    assert "test-hub-refused" in capsys.readouterr().err
    assert os.listdir(drive) == []


def test_an_empty_drive_of_another_user_stays_empty(
    temp_root, capsys, monkeypatch, empty_drive
):
    """Open to everyone but not this user's: its mode cannot be made private."""
    source = _install(temp_root, "drive-of-another")
    archive = os.path.join(temp_root, "drive-of-another.tar.zst")
    assert _backup(source, archive) == 0
    capsys.readouterr()
    drive = empty_drive(os.path.join(temp_root, "drive-of-another-to"))
    real_chmod = os.chmod

    def chmod(path, mode, *args, **kwargs):
        if path == drive:
            raise PermissionError(errno.EPERM, "Operation not permitted", drive)
        return real_chmod(path, mode, *args, **kwargs)

    monkeypatch.setattr(os, "chmod", chmod)
    assert _restore(source, archive, drive) == 1
    assert "Operation not permitted" in capsys.readouterr().err
    assert os.listdir(drive) == []


def test_a_file_put_on_the_drive_meanwhile_stops_the_restore_and_stays(
    temp_root, capsys, monkeypatch, empty_drive
):
    """Only the restore's own staging folder is overlooked in the second check."""
    source = _install(temp_root, "drive-in-use")
    archive = os.path.join(temp_root, "drive-in-use.tar.zst")
    assert _backup(source, archive) == 0
    capsys.readouterr()
    drive = empty_drive(os.path.join(temp_root, "drive-in-use-to"))
    extract = restore_module._extract

    def extract_while_someone_copies(archive, scratch):
        count = extract(archive, scratch)
        with open(os.path.join(drive, "keep-me.txt"), "w") as handle:
            handle.write("not yours")
        return count

    monkeypatch.setattr(restore_module, "_extract", extract_while_someone_copies)
    assert _restore(source, archive, drive) == 1
    assert "already has contents, such as keep-me.txt" in capsys.readouterr().err
    assert os.listdir(drive) == ["keep-me.txt"]


def test_a_config_write_cut_short_leaves_no_half_written_config(
    temp_root, capsys, monkeypatch
):
    """The next start cannot parse a half-written server-config.json and stops.

    The disk filling up part-way through the write stands in for a kill or a
    power cut, which a test cannot stage.
    """
    source = _install(temp_root, "config-cut-short")
    archive = os.path.join(temp_root, "config-cut-short.tar.zst")
    assert _backup(source, archive) == 0
    capsys.readouterr()

    def fill_the_disk_half_way(obj, handle, *args, **kwargs):
        text = json.dumps(obj, *args, **kwargs)
        handle.write(text[: len(text) // 2])
        handle.flush()
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(json, "dump", fill_the_disk_half_way)
    destination = os.path.join(temp_root, "config-cut-short-restored")
    assert _restore(source, archive, destination) == 1
    assert "Could not write" in capsys.readouterr().err

    restored_config = os.path.join(source["config_dir"], SERVER_CONFIG_FILENAME)
    assert not os.path.exists(restored_config)


def test_backup_announces_itself_before_the_bar(temp_root, capsys):
    """The bar appears with no context otherwise: say what and where first."""
    source = _install(temp_root, "announce", pictures=4)
    destination = os.path.join(temp_root, "announce.tar.zst")
    assert _backup(source, destination) == 0
    err = capsys.readouterr().err
    assert "Archiving" in err and "file(s)" in err
    assert destination in err


@pytest.mark.parametrize(
    ("given", "compress", "expected"),
    [
        ("monday", True, "monday.tar.zst"),
        ("monday", False, "monday.tar"),
        ("monday.tar.zst", True, "monday.tar.zst"),
        ("monday.tar", False, "monday.tar"),
        # The suffix must not lie about the contents: --no-compress on a name
        # ending .tar.zst swaps rather than appends.
        ("monday.tar.zst", False, "monday.tar"),
        ("monday.tar", True, "monday.tar.zst"),
    ],
)
def test_backup_gives_the_file_the_right_ending(temp_root, given, compress, expected):
    """An explicit filename used to keep whatever the user typed, extension or not."""
    from pixlstash.services.library_backup_service import _resolve_destination

    class _Library:
        name = "whatever"

    resolved = _resolve_destination(
        _Library(), os.path.join(temp_root, given), compress
    )
    assert os.path.basename(resolved) == expected


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_restored_files_are_owner_only(temp_root, capsys):
    """Extraction must not widen what the backup kept private.

    hub.db is 0600 by contract and snapshot archives are chmodded 0600 on the
    way in, so writing them back at the process umask would undo that for the
    files that carry credentials.
    """
    source = _install(temp_root, "modes")
    archive = os.path.join(temp_root, "modes.tar.zst")
    assert _backup(source, archive) == 0
    capsys.readouterr()

    destination = os.path.join(temp_root, "modes-restored")
    assert _restore(source, archive, destination) == 0

    for entry in sorted(os.listdir(destination)):
        mode = stat.S_IMODE(os.stat(os.path.join(destination, entry)).st_mode)
        assert mode == 0o600, f"{entry} is {oct(mode)}, not owner-only"
    hub_mode = stat.S_IMODE(os.stat(source["hub_path"]).st_mode)
    assert hub_mode == 0o600, f"restored hub is {oct(hub_mode)}"


def test_restore_refuses_a_destination_with_contents(temp_root, capsys):
    """A non-empty destination is the one way a restore could destroy data."""
    source = _install(temp_root, "occupied")
    archive = os.path.join(temp_root, "occupied.tar.zst")
    assert _backup(source, archive) == 0
    capsys.readouterr()

    destination = os.path.join(temp_root, "occupied-restored")
    os.makedirs(destination)
    with open(os.path.join(destination, "keep-me.txt"), "w") as handle:
        handle.write("not yours")

    assert _restore(source, archive, destination) == 1
    assert "already has contents" in capsys.readouterr().err
    # Nothing moved: the refusal is before any publication.
    assert os.path.isfile(os.path.join(destination, "keep-me.txt"))
    assert not any(
        entry.startswith("pre-restore-") for entry in os.listdir(source["config_dir"])
    )


def test_declining_the_prompt_changes_nothing(temp_root, capsys, monkeypatch):
    """Answering no must leave both the destination and the config dir alone."""
    source = _install(temp_root, "declined")
    archive = os.path.join(temp_root, "declined.tar.zst")
    assert _backup(source, archive) == 0
    capsys.readouterr()

    monkeypatch.setattr("builtins.input", lambda _prompt: "n")
    destination = os.path.join(temp_root, "declined-restored")
    assert _restore(source, archive, destination, yes=False) == 1

    assert "Cancelled" in capsys.readouterr().out
    assert not os.path.exists(destination)
    assert not any(
        entry.startswith("pre-restore-") for entry in os.listdir(source["config_dir"])
    )


@pytest.mark.parametrize(
    "damage",
    ["bad-header", "cut-short", "zeroed-header", "zeroed-tail", "zeroed-last-record"],
)
def test_a_damaged_archive_is_refused_rather_than_partly_restored(
    temp_root, capsys, damage
):
    """Past the first member, tarfile ends the member list quietly at a damaged
    header, where a file cut short between members ends, or at an all-zero
    block, which it reads as the end-of-archive marker. Taken for the end of
    the archive, that restored the pictures before it and exited 0. A zeroed
    tail no longer than one record reads exactly like the marker and its
    padding; the file count in the manifest tells the two apart."""
    source = _install(temp_root, f"damaged-{damage}")
    archive = os.path.join(temp_root, f"damaged-{damage}.tar")
    argv = ["--hub", source["hub_path"], "libraries", "backup", source["name"]]
    assert main([*argv, archive, "--no-compress"]) == 0
    with tarfile.open(archive) as tar:
        pictures = [m for m in tar.getmembers() if m.name.startswith("images/")]
    offset = pictures[-1].offset  # where the last picture's header starts
    with open(archive, "r+b") as handle:
        if damage == "bad-header":
            handle.seek(offset + 148)  # the header's checksum field
            digit = handle.read(1)[0]
            handle.seek(offset + 148)
            handle.write(bytes([digit ^ 1]))
        elif damage == "cut-short":
            handle.truncate(offset)
        elif damage == "zeroed-header":
            handle.seek(offset)
            handle.write(bytes(tarfile.BLOCKSIZE))
        elif damage == "zeroed-last-record":
            handle.seek(offset)
            handle.write(bytes(tarfile.RECORDSIZE))
            handle.truncate()
        else:
            # Longer than any end-of-archive padding, as when a file was
            # allocated in full and the end of it never written.
            handle.seek(offset)
            handle.write(bytes(2 * tarfile.RECORDSIZE))
    capsys.readouterr()
    scratch_before = _scratch_dirs(temp_root)

    destination = os.path.join(temp_root, f"damaged-{damage}-restored")
    assert _restore(source, archive, destination) == 1
    assert "Could not read the archive" in capsys.readouterr().err
    assert _scratch_dirs(temp_root) == scratch_before
    assert not os.path.exists(destination)


def test_a_compressed_archive_with_a_changed_byte_is_refused(temp_root, capsys):
    """Tar keeps no checksum of a file's contents, so a byte changed inside a
    picture restored that picture wrong and exited 0."""
    source = _install(temp_root, "corrupted")
    picture = os.urandom(64 * 1024)
    with open(os.path.join(source["library_dir"], "picture-1.jpg"), "wb") as fh:
        fh.write(picture)
    archive = os.path.join(temp_root, "corrupted.tar.zst")
    assert _backup(source, archive) == 0
    with open(archive, "rb") as fh:
        data = bytearray(fh.read())
    # Random bytes do not compress, so zstd stores them as they are.
    at = data.find(picture[32768:32832])
    assert at > 0, "zstd no longer stores incompressible bytes as they are"
    data[at] ^= 1
    with open(archive, "wb") as fh:
        fh.write(data)
    capsys.readouterr()
    scratch_before = _scratch_dirs(temp_root)

    destination = os.path.join(temp_root, "corrupted-restored")
    assert _restore(source, archive, destination) == 1
    assert "Could not read the archive" in capsys.readouterr().err
    assert _scratch_dirs(temp_root) == scratch_before
    assert not os.path.exists(destination)


# A map of the live library and its hard-linked second names in two snapshots.
_FRECKLE_MAP = os.path.join("skin_detail", "7", "ab12.npz")
_SNAPSHOT_MAPS = [
    os.path.join("snapshots", day, "s1.skin_detail", "7", "ab12.npz")
    for day in ("2026-10-01", "2026-10-02")
]
# Not ASCII, so both the name and a link to it travel in an extended tar header.
_LONG_NAME = "é" * 60 + ".jpg"


def _library_with_linked_files(root: str, name: str) -> tuple[dict, dict[str, bytes]]:
    """An install whose library holds files under two names, and their contents."""
    source = _install(root, name)
    library = source["library_dir"]
    os.makedirs(os.path.join(library, "skin_detail", "7"))
    with open(os.path.join(library, _FRECKLE_MAP), "wb") as handle:
        handle.write(b"freckle map")
    for snapshot_map in _SNAPSHOT_MAPS:
        maps = os.path.dirname(os.path.dirname(snapshot_map))
        os.makedirs(os.path.join(library, os.path.dirname(maps)))
        _copy_skin_detail_maps(library, maps)
    with open(os.path.join(library, _LONG_NAME), "wb") as handle:
        handle.write(b"long name")
    os.link(os.path.join(library, _LONG_NAME), os.path.join(library, "twin.jpg"))
    # Without links there would be nothing to prove here.
    assert os.stat(os.path.join(library, _FRECKLE_MAP)).st_nlink == 3
    return source, {
        _FRECKLE_MAP: b"freckle map",
        **dict.fromkeys(_SNAPSHOT_MAPS, b"freckle map"),
        _LONG_NAME: b"long name",
        "twin.jpg": b"long name",
        "picture-0.jpg": b"\xff\xd8\xff\x00",
    }


def _assert_restored_as_separate_files(folder: str, expected: dict[str, bytes]) -> None:
    for relative, content in expected.items():
        path = os.path.join(folder, relative)
        with open(path, "rb") as handle:
            assert handle.read() == content, relative
        info = os.stat(path)
        assert info.st_nlink == 1, relative
        if os.name != "nt":
            assert stat.S_IMODE(info.st_mode) == 0o600, relative


@pytest.mark.parametrize(
    ("case", "suffix", "flags"),
    [("linked", ".tar.zst", []), ("linked-plain", ".tar", ["--no-compress"])],
)
def test_a_library_with_a_freckle_map_in_a_snapshot_is_restored(
    temp_root, capsys, case, suffix, flags
):
    """A snapshot hard-links the library's freckle maps, and tar stores the second
    name of a file as a link, which the restore refused: the backup was reported
    as successful and could not be read back."""
    source, expected = _library_with_linked_files(temp_root, case)
    archive = os.path.join(temp_root, f"{case}{suffix}")
    argv = ["--hub", source["hub_path"], "libraries", "backup", source["name"]]
    assert main([*argv, archive, "--yes", *flags]) == 0
    capsys.readouterr()

    destination = os.path.join(temp_root, f"{case}-restored")
    assert _restore(source, archive, destination) == 0, capsys.readouterr().err
    _assert_restored_as_separate_files(destination, expected)


def test_an_archive_that_stores_linked_files_as_links_is_restored(
    temp_root, capsys, monkeypatch
):
    """The archives v2.1.1 and older already wrote are restored in full."""
    source, expected = _library_with_linked_files(temp_root, "old-format")
    archive = os.path.join(temp_root, "old-format.tar")
    argv = ["--hub", source["hub_path"], "libraries", "backup", source["name"]]
    real_open = tarfile.open
    with monkeypatch.context() as patch:
        # What those versions did: a file's second name is stored as a link.
        patch.setattr(
            tarfile,
            "open",
            lambda *args, **kwargs: real_open(
                *args, **{**kwargs, "dereference": False}
            ),
        )
        assert main([*argv, archive, "--yes", "--no-compress"]) == 0
    with tarfile.open(archive) as tar:
        members = tar.getmembers()
    assert sum(member.islnk() for member in members) == 3
    capsys.readouterr()

    destination = os.path.join(temp_root, "old-format-restored")
    assert _restore(source, archive, destination) == 0, capsys.readouterr().err
    assert f"({len(members)} file(s))" in capsys.readouterr().out
    _assert_restored_as_separate_files(destination, expected)


def test_a_library_whose_pictures_were_dragged_out_is_restored(temp_root, capsys):
    """Dragging or copying a picture out hard-links it into a folder of the
    library that a later share empties; a backup leaves that folder out."""
    source = _install(temp_root, "dragged")
    library = source["library_dir"]
    shared = make_share_copies(
        [{"id": 1, "file_path": "picture-0.jpg"}],
        library,
        os.path.join(source["config_dir"], "share-copies"),
        link_originals=True,
        link_root=share_links_root(library),
        resolve_source=lambda path: os.path.join(library, path),
    )
    assert shared["files"][0]["path"].startswith(share_links_root(library))
    assert os.stat(os.path.join(library, "picture-0.jpg")).st_nlink == 2
    archive = os.path.join(temp_root, "dragged.tar.zst")
    assert _backup(source, archive) == 0
    capsys.readouterr()

    destination = os.path.join(temp_root, "dragged-restored")
    assert _restore(source, archive, destination) == 0, capsys.readouterr().err
    _assert_restored_as_separate_files(
        destination, {"picture-0.jpg": b"\xff\xd8\xff\x00"}
    )
    assert not os.path.exists(share_links_root(destination))


def test_restore_refuses_an_archive_it_did_not_write(temp_root, capsys):
    """A foreign tar is refused whole rather than partially unpacked."""
    source = _install(temp_root, "foreign")
    archive = os.path.join(temp_root, "foreign.tar")
    payload = os.path.join(temp_root, "payload.txt")
    with open(payload, "w") as handle:
        handle.write("not a backup")
    with tarfile.open(archive, "w") as tar:
        tar.add(payload, arcname="somewhere/else.txt")

    destination = os.path.join(temp_root, "foreign-restored")
    assert _restore(source, archive, destination) == 1
    assert "not a PixlStash backup" in capsys.readouterr().err
    assert not os.path.exists(destination)


@pytest.mark.parametrize(
    ("case", "manifest", "reason"),
    [
        ("no-uuid", b"{}", "without a library uuid"),
        # Nested past the interpreter's recursion limit: json.load raises
        # RecursionError, not a ValueError.
        ("nested", b"[" * 100_000, "unreadable manifest.json"),
        ("count", b'{"library_uuid": "u", "picture_count": "x"}', "malformed"),
        ("huge", b'{"library_uuid": "u", "picture_count": 1e400}', "malformed"),
        ("folders", b'{"library_uuid": "u", "reference_folders": 5}', "malformed"),
        # A value of the wrong type is refused, not converted.
        (
            "text-count",
            b'{"library_uuid": "u", "picture_count": "12"}',
            "picture_count",
        ),
        (
            "true-count",
            b'{"library_uuid": "u", "picture_count": true}',
            "picture_count",
        ),
        ("fraction", b'{"library_uuid": "u", "picture_count": 3.9}', "picture_count"),
        ("negative", b'{"library_uuid": "u", "picture_count": -1}', "picture_count"),
        (
            "text-folders",
            b'{"library_uuid": "u", "reference_folders": "abc"}',
            "reference_folders",
        ),
        (
            "folder-entry",
            b'{"library_uuid": "u", "reference_folders": [5]}',
            "reference_folders",
        ),
        (
            "text-flag",
            b'{"library_uuid": "u", "metadata_only": "false"}',
            "metadata_only",
        ),
        ("text-files", b'{"library_uuid": "u", "file_count": "6"}', "file_count"),
    ],
)
def test_a_refused_manifest_leaves_no_copy_of_the_hub_behind(
    temp_root, capsys, monkeypatch, case, manifest, reason
):
    """The manifest is checked after the archive's hub.db, with its users and
    tokens, is copied to a temporary directory; a refusal removes that copy."""
    source = _install(temp_root, case)
    system_tmp = os.path.join(temp_root, f"{case}-tmp")
    os.makedirs(system_tmp)
    monkeypatch.setattr(tempfile, "tempdir", system_tmp)
    archive = os.path.join(temp_root, f"{case}.tar")
    with tarfile.open(archive, "w") as tar:
        for name, data in (("manifest.json", manifest), ("hub.db", b"hub")):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))

    destination = os.path.join(temp_root, f"{case}-restored")
    assert _restore(source, archive, destination) == 1
    assert reason in capsys.readouterr().err
    assert [
        entry
        for entry in os.listdir(system_tmp)
        if entry.startswith("pixlstash-restore-peek-")
    ] == []


def test_a_manifest_without_the_optional_fields_reads_their_defaults(temp_root):
    """An absent picture count, folder list or metadata-only flag reads as 0,
    [] and false rather than being refused."""
    source = _install(temp_root, "defaults")
    archive = os.path.join(temp_root, "defaults.tar")
    manifest = b'{"library_uuid": "u"}'
    with tarfile.open(archive, "w") as tar:
        info = tarfile.TarInfo("manifest.json")
        info.size = len(manifest)
        tar.addfile(info, io.BytesIO(manifest))
        tar.add(source["hub_path"], arcname="hub.db")

    plan = plan_restore(
        archive, os.path.join(temp_root, "defaults-restored"), source["hub_path"]
    )
    assert (plan.picture_count, plan.reference_folders, plan.metadata_only) == (
        0,
        [],
        False,
    )


def test_a_backup_whose_manifest_has_no_file_count_restores(temp_root):
    """Backups made before the manifest recorded its file count restore whole,
    without the count check."""
    source = _install(temp_root, "uncounted")
    written = os.path.join(temp_root, "uncounted-written.tar")
    argv = ["--hub", source["hub_path"], "libraries", "backup", source["name"]]
    assert main([*argv, written, "--no-compress"]) == 0
    archive = os.path.join(temp_root, "uncounted.tar")
    with tarfile.open(written) as old, tarfile.open(archive, "w") as new:
        for member in old.getmembers():
            data = old.extractfile(member).read()
            if member.name == "manifest.json":
                manifest = json.loads(data)
                del manifest["file_count"]
                data = json.dumps(manifest).encode()
                member.size = len(data)
            new.addfile(member, io.BytesIO(data))

    destination = os.path.join(temp_root, "uncounted-restored")
    assert _restore(source, archive, destination) == 0
    assert sorted(
        name for name in os.listdir(destination) if name.startswith("picture-")
    ) == ["picture-0.jpg", "picture-1.jpg", "picture-2.jpg"]


def test_an_interrupted_peek_leaves_no_copy_of_the_hub_behind(
    temp_root, capsys, monkeypatch
):
    """Ctrl-C just after the peek copies the archive's hub.db raises
    KeyboardInterrupt, which no refusal names; the copy goes all the same."""
    source = _install(temp_root, "interrupted")
    archive = os.path.join(temp_root, "interrupted.tar.zst")
    assert _backup(source, archive) == 0
    system_tmp = os.path.join(temp_root, "interrupted-tmp")
    os.makedirs(system_tmp)
    monkeypatch.setattr(tempfile, "tempdir", system_tmp)
    copy = shutil.copyfileobj

    def copy_then_interrupt_after_the_hub(src, dst, *args):
        copy(src, dst, *args)
        if dst.name.endswith("hub.db"):
            raise KeyboardInterrupt

    monkeypatch.setattr(shutil, "copyfileobj", copy_then_interrupt_after_the_hub)
    capsys.readouterr()
    destination = os.path.join(temp_root, "interrupted-restored")
    assert _restore(source, archive, destination) == 1
    assert "Stopped." in capsys.readouterr().err
    assert os.listdir(system_tmp) == []


@pytest.mark.parametrize("case", ["peek", "unpack"])
def test_an_archive_with_a_malformed_header_is_refused(
    temp_root, capsys, monkeypatch, case
):
    """tarfile raises ValueError, not a TarError, on a malformed pax sparse
    header, which escaped as a traceback whether met while peeking or while
    unpacking."""
    source = _install(temp_root, f"sparse-{case}")
    system_tmp = os.path.join(temp_root, f"sparse-{case}-tmp")
    os.makedirs(system_tmp)
    monkeypatch.setattr(tempfile, "tempdir", system_tmp)
    backup = os.path.join(temp_root, f"sparse-{case}-good.tar")
    argv = ["--hub", source["hub_path"], "libraries", "backup", source["name"]]
    assert main([*argv, backup, "--no-compress"]) == 0

    bad = tarfile.TarInfo("images/bad.png")
    bad.pax_headers = {"GNU.sparse.size": "x"}
    archive = os.path.join(temp_root, f"sparse-{case}.tar")
    with (
        tarfile.open(backup) as good,
        tarfile.open(archive, "w", format=tarfile.PAX_FORMAT) as tar,
    ):
        members = good.getmembers()
        if case == "peek":
            members.sort(key=lambda member: member.name != "hub.db")
            members.insert(1, bad)
        else:
            members.append(bad)
        for member in members:
            tar.addfile(member, None if member is bad else good.extractfile(member))
    capsys.readouterr()
    scratch_before = _scratch_dirs(temp_root)

    destination = os.path.join(temp_root, f"sparse-{case}-restored")
    assert _restore(source, archive, destination) == 1
    assert "Could not read the archive" in capsys.readouterr().err
    assert os.listdir(system_tmp) == []
    assert _scratch_dirs(temp_root) == scratch_before
    assert not os.path.exists(destination)


def test_an_archive_with_a_damaged_hub_is_refused(temp_root, capsys):
    """sqlite3 raises UnicodeDecodeError, not a DatabaseError, when its message
    quotes schema text that is not UTF-8, so such a hub escaped as a traceback."""
    source = _install(temp_root, "damaged-hub")
    backup = os.path.join(temp_root, "damaged-hub-good.tar")
    argv = ["--hub", source["hub_path"], "libraries", "backup", source["name"]]
    assert main([*argv, backup, "--no-compress"]) == 0
    hub_copy = os.path.join(temp_root, "damaged-hub.db")
    with (
        tarfile.open(backup) as good,
        good.extractfile("hub.db") as src,
        open(hub_copy, "wb") as dst,
    ):
        shutil.copyfileobj(src, dst)
    conn = sqlite3.connect(hub_copy)
    try:
        conn.execute("PRAGMA writable_schema=ON")
        conn.execute(
            "UPDATE sqlite_master SET sql = sql || ' ' || CAST(x'd4' AS TEXT) "
            "WHERE name = 'library'"
        )
        conn.commit()
    finally:
        conn.close()
    archive = os.path.join(temp_root, "damaged-hub.tar")
    with (
        tarfile.open(backup) as good,
        tarfile.open(archive, "w", format=tarfile.PAX_FORMAT) as tar,
        open(hub_copy, "rb") as damaged,
    ):
        for member in good.getmembers():
            if member.name == "hub.db":
                member.size = os.path.getsize(hub_copy)
                tar.addfile(member, damaged)
            else:
                tar.addfile(member, good.extractfile(member))
    capsys.readouterr()

    destination = os.path.join(temp_root, "damaged-hub-restored")
    assert _restore(source, archive, destination) == 1
    assert "The archived hub is not readable" in capsys.readouterr().err
    assert not os.path.exists(destination)


@pytest.mark.parametrize(
    "member_name",
    [
        "images/../../escaped.txt",
        "../escaped.txt",
        "/etc/escaped.txt",
    ],
)
def test_archive_member_cannot_escape_the_restore_directory(member_name):
    """Every path that leaves the staging root is refused, not sanitised."""
    from pixlstash.services.library_restore_service import (
        RestoreError,
        _safe_member_target,
    )

    member = tarfile.TarInfo(member_name)
    member.type = tarfile.REGTYPE
    member.size = 1
    with pytest.raises(RestoreError):
        _safe_member_target(member, os.path.join(os.sep, "scratch", "root"))


class _WindowsOs:
    """``os`` with the names and the path rules Windows has."""

    name = "nt"
    sep = "\\"
    path = ntpath

    def __getattr__(self, name):
        return getattr(os, name)


@pytest.mark.parametrize(
    "member_name",
    [
        "images/../../escaped.txt",
        "../escaped.txt",
        "/etc/escaped.txt",
        "\\etc\\escaped.txt",
        "images/..\\..\\escaped.txt",
        "images\\..\\..\\escaped.txt",
        "images/\\\\server\\share\\escaped.txt",
        "\\\\server\\share\\escaped.txt",
        # os.path.join discards the root when a component carries a drive
        # letter, so such a name passes every check that reads the string as a
        # path and still lands outside the staging directory.
        "images/C:escaped.txt",
        "images/C:/Windows/escaped.txt",
        "images/C:\\Windows\\escaped.txt",
        "images/a/9:16/escaped.txt",
        "C:\\escaped.txt",
    ],
)
def test_archive_member_cannot_escape_the_restore_directory_on_windows(
    monkeypatch, member_name
):
    """A backslash and a drive letter steer a path on Windows only, so the rule is
    asked of the system's own path module; here that is the Windows one."""
    monkeypatch.setattr(restore_module, "os", _WindowsOs())
    with pytest.raises(RestoreError, match="unsafe name|outside|drive-qualified"):
        _safe_member_target(_member(member_name), "C:\\scratch\\root")


def test_archive_member_is_placed_by_windows_rules_on_windows(monkeypatch):
    """The other direction: ordinary names are still unpacked there."""
    monkeypatch.setattr(restore_module, "os", _WindowsOs())
    for name in ("images/a/b.jpg", "images/a\\b.jpg"):
        target = _safe_member_target(_member(name), "C:\\scratch\\root")
        assert target == "C:\\scratch\\root\\library\\a\\b.jpg"


# Ordinary file names on Linux and macOS. Finder stores "9/16" as "9:16", and an
# archive unpacked with the wrong tool leaves backslashes in names.
_ODD_NAMES = [
    "9:16/a.png",
    "1:1 crop.png",
    "C:evil.png",
    "a\\b.png",
    "folder\\",
    "..\\..\\up.png",
    "\\\\server\\share\\x.png",
    "9:16\\..\\x.png",
]


@pytest.mark.skipif(os.name == "nt", reason="Windows cannot hold these names")
@pytest.mark.parametrize("name", _ODD_NAMES)
def test_a_colon_or_backslash_is_part_of_the_name_elsewhere(name):
    """They steer no path outside Windows: the file stays in the staging folder,
    under exactly the name it had."""
    root = os.path.join(os.sep, "scratch", "root")
    target = _safe_member_target(_member(f"images/{name}"), root)
    assert target == f"{root}/library/{name}"


@pytest.mark.skipif(os.name == "nt", reason="Windows cannot hold these names")
def test_a_library_with_colons_and_backslashes_in_names_is_restored(temp_root, capsys):
    """One such file made the whole archive unreadable, or came back under a name
    the library does not know."""
    source = _install(temp_root, "odd-names")
    library = source["library_dir"]
    conn = sqlite3.connect(os.path.join(library, VAULT_FILENAME))
    try:
        for name in _ODD_NAMES:
            os.makedirs(os.path.dirname(os.path.join(library, name)), exist_ok=True)
            with open(os.path.join(library, name), "wb") as handle:
                handle.write(name.encode())
            conn.execute("INSERT INTO picture (file_path) VALUES (?)", (name,))
        conn.commit()
    finally:
        conn.close()
    archive = os.path.join(temp_root, "odd-names.tar.zst")
    assert _backup(source, archive) == 0
    capsys.readouterr()
    beside = set(os.listdir(temp_root))

    destination = os.path.join(temp_root, "odd-names-restored")
    assert _restore(source, archive, destination) == 0, capsys.readouterr().err
    _assert_restored_as_separate_files(
        destination, {name: name.encode() for name in _ODD_NAMES}
    )
    assert set(os.listdir(temp_root)) == beside | {"odd-names-restored"}


def test_containment_backstop_refuses_a_target_outside_the_root():
    """Asserted directly: on POSIX no name reaching it can escape, so nothing else covers it.

    The check exists for the Windows join behaviour the name checks cannot see.
    Without a direct test it would be unfalsifiable on the Linux gate - a guard
    that no test can fail is indistinguishable from one that does nothing.
    """
    from pixlstash.services.library_restore_service import RestoreError, _contained

    member = tarfile.TarInfo("images/whatever.jpg")
    root = os.path.join(os.sep, "scratch", "root")
    assert _contained(os.path.join(root, "library", "a.jpg"), root, member)
    with pytest.raises(RestoreError, match="outside the restore directory"):
        _contained(os.path.join(os.sep, "elsewhere", "a.jpg"), root, member)


def test_archive_symlink_members_are_refused():
    """A symlink member could redirect a later write outside the library."""
    from pixlstash.services.library_restore_service import (
        RestoreError,
        _safe_member_target,
    )

    member = tarfile.TarInfo("images/evil.jpg")
    member.type = tarfile.SYMTYPE
    member.linkname = "/etc/passwd"
    with pytest.raises(RestoreError, match="non-regular"):
        _safe_member_target(member, os.path.join(os.sep, "scratch", "root"))


def _member(name: str, kind: bytes = tarfile.REGTYPE, linkname: str = ""):
    member = tarfile.TarInfo(name)
    member.type = kind
    member.linkname = linkname
    return member


@pytest.mark.parametrize(
    "members",
    [
        pytest.param([_member("images/b", tarfile.SYMTYPE, "a")], id="symlink"),
        pytest.param([_member("images/b", tarfile.CHRTYPE)], id="character-device"),
        pytest.param([_member("images/b", tarfile.BLKTYPE)], id="block-device"),
        pytest.param([_member("images/b", tarfile.FIFOTYPE)], id="fifo"),
        *(
            pytest.param(
                [_member("images/b", tarfile.LNKTYPE, target)], id=f"to-{case}"
            )
            for case, target in [
                ("nothing", ""),
                ("a-missing-member", "images/missing"),
                ("a-traversing-path", "images/../../../secret"),
                ("a-parent-path", "../secret"),
                ("an-absolute-path", "{secret}"),
                ("the-same-file-spelled-otherwise", "images/./a"),
                ("the-same-file-through-the-parent", "images/x/../a"),
                ("a-name-without-its-folder", "a"),
                ("the-staged-path", "library/a"),
                ("the-hub", "hub.db"),
                ("the-vault", "vault.db"),
                ("the-manifest", "manifest.json"),
                ("itself", "images/b"),
                ("a-later-member", "images/later"),
            ]
        ),
        pytest.param(
            [_member("images/a", tarfile.LNKTYPE, "images/a")], id="over-its-target"
        ),
        pytest.param(
            [
                _member("images/b", tarfile.LNKTYPE, "images/a"),
                _member("images/c", tarfile.LNKTYPE, "images/b"),
            ],
            id="to-another-link",
        ),
        *(
            pytest.param(
                [_member(name, tarfile.LNKTYPE, "images/a")], id=f"named-{case}"
            )
            for case, name in [
                ("as-the-hub", "hub.db"),
                ("as-the-vault", "vault.db"),
                ("as-the-manifest", "manifest.json"),
                ("outside-the-images", "somewhere/b"),
                ("with-a-traversal", "images/../../b"),
                ("with-a-parent-path", "../b"),
                ("with-an-absolute-path", "/b"),
            ]
        ),
    ],
)
def test_a_member_that_is_no_file_of_the_archive_is_refused(temp_root, members):
    """A hard link is accepted only between two library files of the archive, the
    named one already unpacked. Its target is never followed as a path."""
    case = tempfile.mkdtemp(dir=temp_root)
    secret = os.path.join(case, "secret")
    with open(secret, "wb") as handle:
        handle.write(b"secret")
    staging = os.path.join(case, "staging")
    os.mkdir(staging)
    archive = os.path.join(case, "hostile.tar")
    with tarfile.open(archive, "w") as tar:
        for name in ("manifest.json", "vault.db", "hub.db", "images/a"):
            info = _member(name)
            info.size = 4
            tar.addfile(info, io.BytesIO(b"good"))
        for member in members:
            member = member.replace(linkname=member.linkname.format(secret=secret))
            tar.addfile(member)
        tar.addfile(_member("images/later"))

    with pytest.raises(RestoreError, match="Refusing|are the same file"):
        _extract(archive, staging)
    left = {
        os.path.relpath(os.path.join(folder, name), case): os.path.join(folder, name)
        for folder, _, names in os.walk(case)
        for name in names
    }
    allowed = {"secret", "hostile.tar"} | {
        os.path.join("staging", *parts)
        for parts in [
            ("manifest.json",),
            ("vault.db",),
            ("hub.db",),
            ("library", "a"),
            ("library", "b"),
        ]
    }
    assert set(left) <= allowed
    for path in left.values():
        assert not os.path.islink(path)
    with open(left[os.path.join("staging", "library", "a")], "rb") as handle:
        assert handle.read() == b"good"


def test_a_backup_with_an_outside_link_restores_nothing(temp_root, capsys):
    """The refusal reaches the owner, and nothing unpacked before it is kept."""
    source = _install(temp_root, "outside-link")
    backup = os.path.join(temp_root, "outside-link-good.tar")
    argv = ["--hub", source["hub_path"], "libraries", "backup", source["name"]]
    assert main([*argv, backup, "--no-compress"]) == 0
    with tarfile.open(backup, "a") as tar:
        tar.addfile(_member("images/b.jpg", tarfile.LNKTYPE, source["hub_path"]))
    capsys.readouterr()
    scratch_before = _scratch_dirs(temp_root)

    destination = os.path.join(temp_root, "outside-link-restored")
    assert _restore(source, backup, destination) == 1
    assert "Refusing hard link images/b.jpg" in capsys.readouterr().err
    assert _scratch_dirs(temp_root) == scratch_before
    assert not os.path.exists(destination)


def test_restore_warns_that_the_archive_supplies_the_credentials(temp_root, capsys):
    """The reassuring output must not bury who ends up owning the install."""
    source = _install(temp_root, "credential-warning")
    archive = os.path.join(temp_root, "credential-warning.tar.zst")
    assert _backup(source, archive) == 0
    capsys.readouterr()

    destination = os.path.join(temp_root, "credential-warning-restored")
    assert _restore(source, archive, destination) == 0
    out = capsys.readouterr().out
    assert "owner access to this machine" in out
    assert "archive you made yourself" in out


def test_restore_refuses_while_the_hub_is_locked(temp_root, capsys):
    """A held write lock means the server is running, and moving hub.db would lose data."""
    source = _install(temp_root, "locked")
    archive = os.path.join(temp_root, "locked.tar.zst")
    assert _backup(source, archive) == 0
    capsys.readouterr()

    holder = sqlite3.connect(source["hub_path"], timeout=0.5)
    try:
        holder.execute("BEGIN IMMEDIATE")
        destination = os.path.join(temp_root, "locked-restored")
        assert _restore(source, archive, destination) == 1
        assert "PixlStash is running" in capsys.readouterr().err
        assert not os.path.exists(destination)
    finally:
        holder.rollback()
        holder.close()


def test_restore_refuses_while_an_idle_server_has_the_hub_open(temp_root, capsys):
    """A running server keeps the hub open between writes, without a write lock."""
    source = _install(temp_root, "idle-server")
    archive = os.path.join(temp_root, "idle-server.tar.zst")
    assert _backup(source, archive) == 0
    capsys.readouterr()

    destination = os.path.join(temp_root, "idle-server-restored")
    # Opened as the server opens it at start-up, then left idle.
    holder = HubDatabase(source["hub_path"])
    try:
        assert not holder.connection.in_transaction
        assert _restore(source, archive, destination) == 1
        assert "PixlStash is running" in capsys.readouterr().err
        assert not os.path.exists(destination)
    finally:
        holder.close()

    # Once the server has stopped, the same restore goes ahead.
    assert _restore(source, archive, destination) == 0
    assert _active_library(source["hub_path"]).path == os.path.realpath(destination)


def test_restore_refuses_a_server_started_while_the_prompt_waited(
    temp_root, capsys, monkeypatch
):
    """The check before the prompt says nothing about the minutes after it."""
    source = _install(temp_root, "late-server")
    archive = os.path.join(temp_root, "late-server.tar.zst")
    assert _backup(source, archive) == 0
    capsys.readouterr()

    holders = []

    def start_the_server_then_answer(_question):
        holders.append(HubDatabase(source["hub_path"]))
        return "y"

    monkeypatch.setattr("builtins.input", start_the_server_then_answer)
    destination = os.path.join(temp_root, "late-server-restored")
    try:
        assert _restore(source, archive, destination, yes=False) == 1
        assert "PixlStash is running" in capsys.readouterr().err
        assert not os.path.exists(destination)
        assert not [
            entry
            for entry in os.listdir(source["config_dir"])
            if entry.startswith("pre-restore-")
        ]
    finally:
        for holder in holders:
            holder.close()
