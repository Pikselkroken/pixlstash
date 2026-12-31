"""Switching the active library on a running server.

The property that matters is not that switching works. It is that **a switch
which cannot complete leaves the session exactly where it was**, because the
alternative is a server with no vault at all and a blank grid.

That is why the vault is constructed before the old one is closed: opening is
where the failures live (missing folder, corrupt database, a migration that will
not apply), and until it succeeds nothing has been given up.
"""

import contextlib
import io
import json
import os
import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path
import threading
import time

import pytest
from PIL import Image
from sqlmodel import delete, select

from pixlstash.auth import SHARE_LINK_RESET_KEY
from pixlstash.db_models import Picture
from pixlstash.event_types import EventType
from pixlstash.hub import training_runs
from pixlstash.utils.image_processing.image_utils import THUMBNAIL_DIR_NAME
from pixlstash.utils.snapshot_compression import (
    SNAPSHOT_SCRATCH_MAX_AGE_SECONDS,
    SNAPSHOT_SCRATCH_PREFIX,
)
from pixlstash.hub.registry import (
    TEMP_VAULT_FILENAME,
    VAULT_FILENAME,
    read_vault_uuid,
)
from pixlstash.server import Server
from pixlstash.services import comfyui_service, run_log, skin_detail_service
from pixlstash.services.library_switch_service import (
    LibrarySwitchError,
    SwitchState,
    assert_vault_not_newer,
    known_vault_revisions,
)
from pixlstash.hub.registry import LibraryNotFoundError
from pixlstash.services.library_downgrade import (
    LAST_RELEASE,
    LAST_RELEASE_REVISION,
    downgrade_target,
    downgrade_vault_file,
)
from pixlstash.services.restore.schema_upgrade import _alembic_config
from alembic.script import ScriptDirectory
from pixlstash.pixl_logging import get_logger

logger = get_logger(__name__)


@pytest.fixture(scope="module")
def server():
    """One Server for the module; building it runs migrations and vault startup."""
    with tempfile.TemporaryDirectory() as temp_dir:
        with Server(f"{temp_dir}/server-config.json") as srv:
            yield srv


@pytest.fixture
def second_library(server, tmp_path):
    """A real, attachable second library built by the same code the server uses."""
    folder = str(tmp_path / "second")
    library = server.library_registry.create(folder, "Second")
    yield library
    if not library.is_active:
        try:
            server.library_registry.detach(library.id)
        except Exception as exc:
            logger.warning(
                "Fixture teardown could not detach second library %s at %s: %s",
                library.id,
                folder,
                exc,
            )


def _picture_count(server) -> int:
    return server.vault.db.run_immediate_read_task(
        lambda session: len(session.exec(select(Picture)).all())
    )


class TestSwitching:
    def test_switching_changes_the_open_vault_and_the_registry(
        self, server, second_library
    ):
        original = server.library_registry.active_library()

        active = server.library_switch.switch_to(second_library.uuid)

        assert active.uuid == second_library.uuid
        assert server.vault.image_root == second_library.path
        assert server.library_registry.active_library().uuid == second_library.uuid

        # Put it back so the module's other tests start from the original.
        server.library_switch.switch_to(original.uuid)
        assert server.vault.image_root == original.path

    def test_a_library_a_newer_build_left_readable_opens_as_it_is(
        self, server, tmp_path
    ):
        """A newer build's library whose floor this build knows is switched to,
        and it is not migrated or restamped (pixlstash/schema_compat.py)."""
        folder = str(tmp_path / "from-a-newer-build")
        library = server.library_registry.create(folder, "Newer")
        vault_path = os.path.join(folder, "vault.db")
        with contextlib.closing(sqlite3.connect(vault_path)) as conn:
            conn.execute(
                "UPDATE alembic_version SET version_num = '9999_from_a_newer_build'"
            )
            conn.commit()
        original = server.library_registry.active_library()
        try:
            active = server.library_switch.switch_to(library.uuid)
            assert active.uuid == library.uuid
            assert server.vault.image_root == folder
        finally:
            server.library_switch.switch_to(original.uuid)
        with contextlib.closing(sqlite3.connect(vault_path)) as conn:
            assert conn.execute(
                "SELECT version_num FROM alembic_version"
            ).fetchall() == [("9999_from_a_newer_build",)]

    def test_the_auth_service_follows_the_vault(self, server, second_library):
        """Guest sessions are per-library, so auth's vault handle must move."""
        original = server.library_registry.active_library()
        try:
            server.library_switch.switch_to(second_library.uuid)
            assert server.auth.vault_db is server.vault.db
        finally:
            server.library_switch.switch_to(original.uuid)

    def test_identity_does_not_follow_the_vault(self, server, second_library):
        """The owner is the owner in every library. This is the whole point."""
        original = server.library_registry.active_library()
        before = server.auth.get_user()
        try:
            server.library_switch.switch_to(second_library.uuid)
            after = server.auth.get_user()
            assert after.id == before.id
        finally:
            server.library_switch.switch_to(original.uuid)

    def test_the_state_returns_to_ready(self, server, second_library):
        original = server.library_registry.active_library()
        try:
            server.library_switch.switch_to(second_library.uuid)
            assert server.library_switch.state is SwitchState.READY
            assert not server.library_switch.is_switching
        finally:
            server.library_switch.switch_to(original.uuid)

    def test_the_switched_to_vault_gets_its_inference_engine(
        self, server, second_library, monkeypatch
    ):
        """Without this the planner sweeps a library nothing ever queues work for:
        every engine-gated finder (tags, descriptions, faces, embeddings) short-
        circuits on a None engine."""
        from pixlstash.vault import Vault

        calls = []
        monkeypatch.setattr(
            Vault, "ensure_ready", lambda self: calls.append(self.image_root)
        )

        original = server.library_registry.active_library()
        try:
            server.library_switch.switch_to(second_library.uuid)
            assert second_library.path in calls, (
                "the incoming vault was started without an inference engine"
            )
        finally:
            server.library_switch.switch_to(original.uuid)

    def test_an_engine_that_cannot_be_built_does_not_fail_the_switch(
        self, server, second_library, monkeypatch
    ):
        """A library is usable without AI workers; rolling the user back is worse."""
        from pixlstash.vault import Vault

        def _boom(self):
            raise RuntimeError("no models on this machine")

        monkeypatch.setattr(Vault, "ensure_ready", _boom)

        original = server.library_registry.active_library()
        try:
            active = server.library_switch.switch_to(second_library.uuid)
            assert active.uuid == second_library.uuid
            assert server.vault.image_root == second_library.path
        finally:
            server.library_switch.switch_to(original.uuid)

    def test_switching_to_the_active_library_is_a_no_op(self, server):
        active = server.library_registry.active_library()
        before = server.vault
        assert server.library_switch.switch_to(active.uuid).uuid == active.uuid
        assert server.vault is before, "a no-op switch must not rebuild the vault"

    def test_switching_to_an_unknown_library_is_refused(self, server):
        with pytest.raises(LibraryNotFoundError):
            server.library_switch.switch_to("00000000-0000-4000-8000-000000000000")

    def test_switching_to_a_detached_library_is_refused(self, server, tmp_path):
        library = server.library_registry.create(str(tmp_path / "detached"), "Gone")
        server.library_registry.detach(library.id)

        with pytest.raises(LibraryNotFoundError):
            server.library_switch.switch_to(library.uuid)

    def test_switch_clears_every_library_derived_runtime_cache(
        self, server, tmp_path, monkeypatch
    ):
        from pixlstash.routes.pictures import _anomaly
        from pixlstash.utils.service import picture_stats

        library = server.library_registry.create(str(tmp_path / "cache-b"), "Cache B")
        original = server.library_registry.active_library()
        picture_stats._stats_cache["old-library"] = (0.0, {"count": 999})
        _anomaly._anomaly_region_cache[(1, "old", "model")] = {"boxes": []}
        thumbnail_cleared = []
        monkeypatch.setattr(
            server,
            "_clear_thumbnail_runtime_cache",
            lambda: thumbnail_cleared.append(True),
        )
        try:
            server.library_switch.switch_to(library.uuid)
            assert picture_stats._stats_cache == {}
            assert _anomaly._anomaly_region_cache == {}
            assert thumbnail_cleared == [True]
        finally:
            server.library_switch.switch_to(original.uuid)

    def test_switching_sweeps_the_opened_librarys_scratch(self, server, second_library):
        scratch = Path(second_library.path) / "snapshots" / ".tmp"
        scratch.mkdir(parents=True)
        old = tempfile.mkdtemp(prefix=SNAPSHOT_SCRATCH_PREFIX, dir=scratch)
        past = time.time() - SNAPSHOT_SCRATCH_MAX_AGE_SECONDS - 60
        os.utime(old, (past, past))
        original = server.library_registry.active_library()
        try:
            server.library_switch.switch_to(second_library.uuid)
            assert not os.path.exists(old)
        finally:
            server.library_switch.switch_to(original.uuid)


class TestFailingToSwitch:
    def test_a_missing_folder_leaves_the_session_where_it_was(self, server, tmp_path):
        """The failure the construct-then-swap ordering exists for."""
        folder = str(tmp_path / "removable")
        library = server.library_registry.create(folder, "Removable")
        before_vault = server.vault
        before_active = server.library_registry.active_library()

        # The drive goes away between attach and switch.
        os.rename(folder, folder + "-unplugged")

        with pytest.raises(LibrarySwitchError) as excinfo:
            server.library_switch.switch_to(library.uuid)

        assert "not where PixlStash left it" in str(excinfo.value)
        assert server.vault is before_vault, "the old vault must still be open"
        assert server.library_registry.active_library().uuid == before_active.uuid
        assert server.library_switch.state is SwitchState.READY
        # And the server still works.
        assert _picture_count(server) >= 0

    def test_a_folder_that_is_no_longer_a_vault_is_refused(self, server, tmp_path):
        folder = str(tmp_path / "emptied")
        library = server.library_registry.create(folder, "Emptied")
        before_vault = server.vault

        os.remove(os.path.join(folder, "vault.db"))

        with pytest.raises(LibrarySwitchError):
            server.library_switch.switch_to(library.uuid)
        assert server.vault is before_vault
        assert server.library_switch.state is SwitchState.READY

    def test_a_recorded_fingerprint_that_disappears_is_refused_before_open(
        self, server, tmp_path
    ):
        folder = str(tmp_path / "missing-fingerprint")
        target = server.library_registry.create(folder, "Missing fingerprint")
        original = server.library_registry.active_library()
        server.library_switch.switch_to(target.uuid)
        server.library_switch.switch_to(original.uuid)
        target = server.library_registry.by_uuid(target.uuid)
        assert target.vault_uuid is not None
        conn = sqlite3.connect(os.path.join(folder, "vault.db"))
        conn.execute("DROP TABLE library_settings")
        conn.commit()
        conn.close()

        with pytest.raises(
            LibrarySwitchError,
            match="Could not verify the registered library fingerprint",
        ):
            server.library_switch.switch_to(target.uuid)

        conn = sqlite3.connect(os.path.join(folder, "vault.db"))
        try:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            assert "library_settings" not in tables
        finally:
            conn.close()
        assert server.library_registry.active_library().uuid == original.uuid

    def test_switch_validates_recorded_vault_uuid_not_fresh_registry_uuid(
        self, server, tmp_path
    ):
        folder = str(tmp_path / "recovered-fingerprint")
        target = server.library_registry.create(folder, "Recovered fingerprint")
        original = server.library_registry.active_library()
        server.library_switch.switch_to(target.uuid)
        server.library_switch.switch_to(original.uuid)
        target = server.library_registry.by_uuid(target.uuid)
        recorded = target.vault_uuid
        recovered_uuid = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
        with server.hub.transaction() as conn:
            conn.execute(
                "INSERT INTO library_uuid_issued (uuid, issued_at, first_path) "
                "VALUES (?, '2026-08-02T00:00:00+00:00', ?)",
                (recovered_uuid, folder),
            )
            conn.execute(
                "UPDATE library SET uuid=? WHERE id=?", (recovered_uuid, target.id)
            )

        server.library_switch.switch_to(recovered_uuid)
        try:
            assert read_vault_uuid(folder) == recorded
            assert server.library_registry.active_library().uuid == recovered_uuid
        finally:
            server.library_switch.switch_to(original.uuid)

    def test_a_vault_from_a_newer_build_is_refused(self, server, tmp_path):
        """Better a clear message than this build migrating a future database.

        Refused because its floor is one this build does not know either; a
        known floor would open it as it is (tests/test_schema_compat.py).
        """
        folder = str(tmp_path / "from-the-future")
        library = server.library_registry.create(folder, "Future")
        before_vault = server.vault

        conn = sqlite3.connect(os.path.join(folder, "vault.db"))
        conn.execute("UPDATE alembic_version SET version_num = '9999_from_the_future'")
        conn.execute(
            "UPDATE schema_compat SET value = '9998_a_future_floor' WHERE key = 'floor'"
        )
        conn.commit()
        conn.close()

        with pytest.raises(LibrarySwitchError) as excinfo:
            server.library_switch.switch_to(library.uuid)

        assert "newer PixlStash" in str(excinfo.value)
        assert "releases/latest" in str(excinfo.value)
        assert "revision 9999;" in str(excinfo.value)
        assert server.vault is before_vault
        assert server.library_switch.state is SwitchState.READY

    def test_a_replaced_path_is_refused_before_alembic_touches_it(
        self, server, tmp_path, monkeypatch
    ):
        """A foreign fingerprint is decisive before build_vault can migrate it."""
        folder = str(tmp_path / "replaced-under-registry")
        library = server.library_registry.create(folder, "Replaced")
        vault_path = os.path.join(folder, "vault.db")
        foreign_uuid = "00000000-0000-4000-8000-000000000099"
        conn = sqlite3.connect(vault_path)
        conn.execute("DROP TABLE library_settings")
        conn.execute(
            "CREATE TABLE library_settings (id INTEGER PRIMARY KEY, library_uuid TEXT)"
        )
        conn.execute(
            "INSERT INTO library_settings (id, library_uuid) VALUES (1, ?)",
            (foreign_uuid,),
        )
        conn.execute("CREATE TABLE pre_migration_sentinel (payload TEXT NOT NULL)")
        conn.execute("INSERT INTO pre_migration_sentinel VALUES ('untouched')")
        conn.execute(
            "UPDATE alembic_version SET version_num = "
            "'0100_add_pending_score_invalidation'"
        )
        conn.commit()
        conn.close()

        build_calls = []
        real_build = server.build_vault

        def observed_build(image_root):
            build_calls.append(image_root)
            return real_build(image_root)

        monkeypatch.setattr(server, "build_vault", observed_build)
        with pytest.raises(LibrarySwitchError, match="fingerprint conflict"):
            server.library_switch.switch_to(library.uuid)

        assert len(build_calls) == 1, (
            "the decisive fingerprint check belongs inside the securely bound "
            "VaultDatabase open, immediately before Alembic"
        )
        conn = sqlite3.connect(vault_path)
        try:
            revision = conn.execute(
                "SELECT version_num FROM alembic_version"
            ).fetchone()
            columns = {
                row[1] for row in conn.execute("PRAGMA table_info(library_settings)")
            }
            sentinel = conn.execute(
                "SELECT payload FROM pre_migration_sentinel"
            ).fetchone()
        finally:
            conn.close()
        assert revision == ("0100_add_pending_score_invalidation",)
        assert columns == {"id", "library_uuid"}
        assert sentinel == ("untouched",)

    def test_failure_after_old_close_reopens_previous_vault(
        self, server, tmp_path, monkeypatch
    ):
        folder = str(tmp_path / "post-close-failure")
        library = server.library_registry.create(folder, "Post-close failure")
        before = server.library_registry.active_library()
        real_build = server.build_vault

        def build_with_failing_candidate(image_root):
            vault = real_build(image_root)
            if image_root == library.path:
                vault.start = lambda: (_ for _ in ()).throw(
                    RuntimeError("candidate start fault")
                )
            return vault

        monkeypatch.setattr(server, "build_vault", build_with_failing_candidate)
        with pytest.raises(LibrarySwitchError, match="still using the previous"):
            server.library_switch.switch_to(library.uuid)

        assert server.library_registry.active_library().uuid == before.uuid
        assert server.vault.image_root == before.path
        assert server.auth.vault_db is server.vault.db
        assert _picture_count(server) >= 0

    def test_close_that_releases_resources_then_raises_rebuilds_previous_vault(
        self, server, tmp_path, monkeypatch
    ):
        library = server.library_registry.create(
            str(tmp_path / "close-side-effect"), "Close side effect"
        )
        before_library = server.library_registry.active_library()
        retired = server.vault
        real_close = retired.close
        raised = False

        def close_then_raise():
            nonlocal raised
            real_close()  # real side effect: db is released and becomes None
            if not raised:
                raised = True
                raise RuntimeError("close fault after resources released")

        monkeypatch.setattr(retired, "close", close_then_raise)
        with pytest.raises(LibrarySwitchError, match="still using the previous"):
            server.library_switch.switch_to(library.uuid)

        assert retired.db is None
        assert server.vault is not retired
        assert server.library_registry.active_library().uuid == before_library.uuid
        assert server.vault.image_root == before_library.path
        assert server.auth.vault_db is server.vault.db
        assert server.handle_vault_event in server.vault._event_listeners
        assert _picture_count(server) >= 0

    def test_switch_waits_for_inflight_request_before_closing_old_vault(
        self, server, tmp_path
    ):
        library = server.library_registry.create(str(tmp_path / "drain"), "Drain")
        original = server.library_registry.active_library()
        finished = threading.Event()
        errors = []
        # Model one already-running active-library request. The switch route is
        # HUB_ONLY/SWITCH_WRITER and therefore does not hold a read lease that
        # would deadlock its own writer admission.
        lease = server.library_coordinator.acquire_read()
        assert lease is not None

        def do_switch():
            try:
                server.library_switch.switch_to(library.uuid)
            except Exception as exc:  # pragma: no cover - surfaced below
                errors.append(exc)
            finally:
                finished.set()

        thread = threading.Thread(target=do_switch)
        thread.start()
        deadline = time.monotonic() + 5
        while server.library_switch.state is not SwitchState.SWITCHING:
            assert time.monotonic() < deadline
            time.sleep(0.01)
        assert not finished.is_set()
        assert server.vault.image_root == original.path

        server.library_coordinator.release_read(lease)
        thread.join(timeout=20)
        assert not errors
        assert finished.is_set()
        assert server.vault.image_root == library.path
        server.library_switch.switch_to(original.uuid)

    def test_work_that_holds_the_library_refuses_before_the_drain(
        self, server, second_library, monkeypatch
    ):
        """A folder-mapping commit keeps its read lease for minutes, so the
        drain would only end in the same refusal after turning every request
        away. The switch is refused before the drain starts."""
        coordinator = server.library_coordinator
        real_begin_switch = coordinator.begin_switch
        drains = []

        def short_drain(timeout=30.0):
            drains.append(timeout)
            return real_begin_switch(timeout=0.2)

        monkeypatch.setattr(coordinator, "begin_switch", short_drain)
        before_vault = server.vault
        lease = coordinator.acquire_read()
        with server.folder_structure_commit_lock:
            server.folder_structure_commit = {"task_id": "held", "status": "running"}
        try:
            with pytest.raises(
                LibrarySwitchError, match="a folder mapping is still being organised"
            ):
                server.library_switch.switch_to(second_library.uuid)
        finally:
            with server.folder_structure_commit_lock:
                server.folder_structure_commit = None
            coordinator.release_read(lease)

        assert drains == []
        assert server.vault is before_vault

    def test_a_live_lora_run_holds_the_library_until_it_ends(
        self, server, second_library, monkeypatch
    ):
        """A LoRA run holds no read lease, so the drain does not wait for it,
        and closing the library stops watching a trainer that trains on. The
        switch is refused while the run is unfinished, naming it, and goes
        through once the run has ended."""
        coordinator = server.library_coordinator
        real_begin_switch = coordinator.begin_switch
        drains = []

        def counted_drain(timeout=30.0):
            drains.append(timeout)
            return real_begin_switch(timeout=timeout)

        monkeypatch.setattr(coordinator, "begin_switch", counted_drain)
        original = server.library_registry.active_library()
        run_uuid = "lora-run-during-switch"
        training_runs.create_run(
            server.hub,
            library_uuid=server.vault.library_uuid,
            uuid=run_uuid,
            name="Grandad",
            set_id=None,
            character_id=None,
            base_model=None,
            trigger_word=None,
        )
        training_runs.update_run(server.hub, run_uuid, status="running")
        try:
            with pytest.raises(
                LibrarySwitchError, match='LoRA training "Grandad" has not finished'
            ):
                server.library_switch.switch_to(second_library.uuid)
            assert drains == []
            assert server.library_registry.active_library().uuid == original.uuid

            training_runs.update_run(
                server.hub,
                run_uuid,
                status="completed",
                completed_at="2026-12-12T09:00:00+00:00",
            )
            server.library_switch.switch_to(second_library.uuid)
            assert server.library_registry.active_library().uuid == second_library.uuid
        finally:
            training_runs.update_run(server.hub, run_uuid, status="error")
            if server.library_registry.active_library().uuid != original.uuid:
                server.library_switch.switch_to(original.uuid)

    def test_a_queued_lora_run_holds_the_library(self, server, second_library):
        """The training worker claims a queued run while its row still says
        queued, and launches it after the library has closed."""
        service = server.vault.training_service
        service.stop()  # Its worker would claim the bare row and fail it.
        original = server.library_registry.active_library()
        run_uuid = "lora-run-queued-before-switch"
        training_runs.create_run(
            server.hub,
            library_uuid=server.vault.library_uuid,
            uuid=run_uuid,
            name="Grandma",
            set_id=None,
            character_id=None,
            base_model=None,
            trigger_word=None,
        )
        try:
            with pytest.raises(
                LibrarySwitchError, match='LoRA training "Grandma" has not finished'
            ):
                server.library_switch.switch_to(second_library.uuid)
            assert server.library_registry.active_library().uuid == original.uuid
        finally:
            training_runs.update_run(server.hub, run_uuid, status="stopped")
            if server.library_registry.active_library().uuid != original.uuid:
                server.library_switch.switch_to(original.uuid)
            else:
                service.start()

    def test_a_run_queued_during_the_drain_refuses_the_switch(
        self, server, second_library, monkeypatch
    ):
        """A request the drain waited for may have queued a run. The switch
        asks again once admission is closed, and reopens the library."""
        service = server.vault.training_service
        service.stop()  # Its worker would claim the bare row and fail it.
        coordinator = server.library_coordinator
        real_begin_switch = coordinator.begin_switch
        original = server.library_registry.active_library()
        run_uuid = "lora-run-queued-during-drain"

        def drain_then_queue(timeout=30.0):
            real_begin_switch(timeout=timeout)
            training_runs.create_run(
                server.hub,
                library_uuid=server.vault.library_uuid,
                uuid=run_uuid,
                name="Grandpa",
                set_id=None,
                character_id=None,
                base_model=None,
                trigger_word=None,
            )

        monkeypatch.setattr(coordinator, "begin_switch", drain_then_queue)
        try:
            with pytest.raises(
                LibrarySwitchError, match='LoRA training "Grandpa" has not finished'
            ):
                server.library_switch.switch_to(second_library.uuid)
            assert coordinator.state is SwitchState.READY
            assert server.library_registry.active_library().uuid == original.uuid
        finally:
            monkeypatch.undo()
            training_runs.update_run(server.hub, run_uuid, status="stopped")
            if server.library_registry.active_library().uuid != original.uuid:
                server.library_switch.switch_to(original.uuid)
            else:
                service.start()

    def test_a_run_the_worker_starts_during_the_check_refuses_the_switch(
        self, server, second_library, monkeypatch
    ):
        """The worker moves a claimed run from queued to running whenever it
        launches the trainer, so the check after the drain must see the run in
        one status or the other even when that happens while it reads."""
        service = server.vault.training_service
        service.stop()  # Its worker would claim the bare row and fail it.
        coordinator = server.library_coordinator
        real_begin_switch = coordinator.begin_switch
        hub = server.vault.hub
        original = server.library_registry.active_library()
        run_uuid = "lora-run-started-during-the-check"
        switching_thread = None

        def start_the_run_after_the_first_read(read):
            def wrapped(sql, params=()):
                nonlocal switching_thread
                rows = read(sql, params)
                if (
                    switching_thread == threading.get_ident()
                    and "FROM training_run" in sql
                ):
                    switching_thread = None
                    training_runs.update_run(hub, run_uuid, status="running")
                return rows

            return wrapped

        def drain_then_queue(timeout=30.0):
            nonlocal switching_thread
            real_begin_switch(timeout=timeout)
            training_runs.create_run(
                server.hub,
                library_uuid=server.vault.library_uuid,
                uuid=run_uuid,
                name="Grandpa",
                set_id=None,
                character_id=None,
                base_model=None,
                trigger_word=None,
            )
            switching_thread = threading.get_ident()

        for name in ("fetchall", "fetchone"):
            monkeypatch.setattr(
                hub, name, start_the_run_after_the_first_read(getattr(hub, name))
            )
        monkeypatch.setattr(coordinator, "begin_switch", drain_then_queue)
        try:
            with pytest.raises(
                LibrarySwitchError, match='LoRA training "Grandpa" has not finished'
            ):
                server.library_switch.switch_to(second_library.uuid)
            assert server.library_registry.active_library().uuid == original.uuid
        finally:
            monkeypatch.undo()
            training_runs.update_run(server.hub, run_uuid, status="stopped")
            if server.library_registry.active_library().uuid != original.uuid:
                server.library_switch.switch_to(original.uuid)
            else:
                service.start()

    def test_a_check_that_fails_after_the_drain_reopens_the_library(
        self, server, second_library, monkeypatch
    ):
        """Admission is closed by then. A hub error in the check must still
        reopen it, or every request gets 503 and every later switch is refused
        as not ready."""
        coordinator = server.library_coordinator
        real_begin_switch = coordinator.begin_switch
        hub = server.vault.hub
        original = server.library_registry.active_library()
        switching_thread = None

        def fail_after_the_drain(read):
            def wrapped(sql, params=()):
                if (
                    switching_thread == threading.get_ident()
                    and "FROM training_run" in sql
                ):
                    raise sqlite3.OperationalError("disk I/O error")
                return read(sql, params)

            return wrapped

        def drain(timeout=30.0):
            nonlocal switching_thread
            real_begin_switch(timeout=timeout)
            switching_thread = threading.get_ident()

        for name in ("fetchall", "fetchone"):
            monkeypatch.setattr(hub, name, fail_after_the_drain(getattr(hub, name)))
        monkeypatch.setattr(coordinator, "begin_switch", drain)
        try:
            with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
                server.library_switch.switch_to(second_library.uuid)
            assert coordinator.state is SwitchState.READY
            lease = coordinator.acquire_read()
            assert lease is not None
            coordinator.release_read(lease)
            assert server.library_registry.active_library().uuid == original.uuid
        finally:
            monkeypatch.undo()
            if coordinator.state is SwitchState.SWITCHING:
                coordinator.restore_ready()

    def test_stale_comfyui_failure_does_not_notify_new_library(
        self, server, tmp_path, monkeypatch
    ):
        library = server.library_registry.create(
            str(tmp_path / "comfy-stale-failure"), "Comfy stale failure"
        )
        original = server.library_registry.active_library()
        origin = server.library_coordinator.acquire_read()
        assert origin is not None
        server.library_coordinator.release_read(origin)
        failed = []
        monkeypatch.setattr(
            comfyui_service,
            "_wait_for_comfyui_outputs",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("failed")),
        )
        monkeypatch.setattr(
            comfyui_service,
            "_emit_comfyui_failure_progress",
            lambda *_args, **_kwargs: failed.append(True),
        )
        try:
            server.library_switch.switch_to(library.uuid)
            comfyui_service._process_comfyui_outputs(
                server,
                "http://comfy.invalid",
                "old-failure",
                None,
                None,
                None,
                origin_generation=origin.generation,
                origin_library_uuid=origin.library_uuid,
            )
            assert failed == []
        finally:
            server.library_switch.switch_to(original.uuid)

    def test_websockets_close_only_after_the_new_runtime_is_published(
        self, server, tmp_path, monkeypatch
    ):
        library = server.library_registry.create(
            str(tmp_path / "socket-publication"), "Socket publication"
        )
        original = server.library_registry.active_library()
        observed = []

        def observe_close(_clients):
            lease = server.library_coordinator.acquire_read()
            assert lease is not None, "a synchronous 1012 reload must be admitted"
            observed.append(
                (
                    server.library_coordinator.state,
                    server.library_registry.active_library().uuid,
                    server.vault.image_root,
                    server.auth.vault_db is server.vault.db,
                    lease.library_uuid,
                )
            )
            server.library_coordinator.release_read(lease)

        monkeypatch.setattr(
            server, "close_websocket_snapshot_for_switch", observe_close
        )
        try:
            server.library_switch.switch_to(library.uuid)
            assert observed[0] == (
                SwitchState.READY,
                library.uuid,
                library.path,
                True,
                library.uuid,
            )
        finally:
            server.library_switch.switch_to(original.uuid)

    def test_old_socket_snapshot_cannot_capture_new_generation_registration(
        self, server
    ):
        old_client = {"ws": object(), "loop": None}
        new_client = {"ws": object(), "loop": None}
        with server._ws_clients_lock:
            assert server._ws_clients == []
            server._ws_clients.append(old_client)

        snapshot = server.claim_websockets_for_switch()
        with server._ws_clients_lock:
            server._ws_clients.append(new_client)
        server.close_websocket_snapshot_for_switch(snapshot)

        with server._ws_clients_lock:
            assert server._ws_clients == [new_client]
            server._ws_clients.clear()


class TestSchemaGuard:
    def test_the_current_head_is_recognised(self, server):
        vault_path = os.path.join(server.vault.image_root, "vault.db")
        assert_vault_not_newer(vault_path)  # does not raise

    def test_every_migration_file_is_a_known_revision(self):
        known = known_vault_revisions()
        assert "0001_baseline" in known
        assert any(rev.startswith("0094") for rev in known)


class TestSwitchingCreatesAFingerprint:
    def test_a_library_created_by_the_cli_is_fingerprinted_on_first_switch(
        self, server, tmp_path
    ):
        """A library must be identifiable after a detach and re-attach."""
        folder = str(tmp_path / "fingerprinted")
        library = server.library_registry.create(folder, "Fingerprinted")
        original = server.library_registry.active_library()

        try:
            server.library_switch.switch_to(library.uuid)
            # The fingerprint is written by the bootstrap on first open, so a
            # library switched into for the first time should carry one or be
            # able to have one written. Either way it must not carry another
            # library's.
            observed = read_vault_uuid(folder)
            assert observed == library.uuid
        finally:
            server.library_switch.switch_to(original.uuid)


class TestRefusingRequestsMidSwap:
    def test_writer_waits_for_request_paused_inside_authentication(
        self, server, tmp_path, monkeypatch
    ):
        from fastapi.testclient import TestClient

        target = server.library_registry.create(
            str(tmp_path / "auth-pause"), "Auth pause"
        )
        original = server.library_registry.active_library()
        auth_entered = threading.Event()
        release_auth = threading.Event()
        request_done = threading.Event()
        switch_done = threading.Event()
        errors = []

        def paused_token_lookup(_value):
            auth_entered.set()
            assert release_auth.wait(timeout=10)
            return None

        monkeypatch.setattr(server.auth, "_token_from_value", paused_token_lookup)

        def request():
            try:
                TestClient(server.api).get(
                    "/api/v1/pictures", headers={"Authorization": "Bearer paused"}
                )
            except Exception as exc:  # pragma: no cover - surfaced below
                errors.append(exc)
            finally:
                request_done.set()

        def switch():
            try:
                server.library_switch.switch_to(target.uuid)
            except Exception as exc:  # pragma: no cover - surfaced below
                errors.append(exc)
            finally:
                switch_done.set()

        request_thread = threading.Thread(target=request)
        switch_thread = threading.Thread(target=switch)
        request_thread.start()
        try:
            try:
                assert auth_entered.wait(timeout=10)
                switch_thread.start()
                deadline = time.monotonic() + 5
                while server.library_coordinator.state is not SwitchState.SWITCHING:
                    assert time.monotonic() < deadline
                    time.sleep(0.01)
                assert not switch_done.is_set()
                assert server.vault.image_root == original.path
            finally:
                # Inside the try, so an assertion that fires still releases and
                # joins the paused handler instead of leaving it parked on
                # release_auth.wait(10) holding its authentication lease.
                release_auth.set()
                request_thread.join(timeout=10)
                if switch_thread.ident is not None:  # unstarted if the pause failed
                    switch_thread.join(timeout=20)
            assert request_done.is_set() and switch_done.is_set()
            assert errors == []
            assert server.vault.image_root == target.path
        finally:
            # Likewise for the library itself: a failure here used to skip the
            # restore and leave the rest of the module on the wrong library.
            if server.library_registry.active_library().uuid != original.uuid:
                server.library_switch.switch_to(original.uuid)

    def test_http_admission_refuses_before_authentication(self, server, monkeypatch):
        from fastapi.testclient import TestClient

        auth_calls = []

        def observed_auth(_value):
            auth_calls.append(True)
            return None

        monkeypatch.setattr(server.auth, "_token_from_value", observed_auth)
        server.library_coordinator.state = SwitchState.SWITCHING
        try:
            response = TestClient(server.api).get(
                "/api/v1/pictures",
                headers={"Authorization": "Bearer cannot-run"},
            )
        finally:
            server.library_coordinator.state = SwitchState.READY

        assert response.status_code == 503
        assert auth_calls == []

    def test_the_gate_returns_503_while_switching(self, server):
        """A request mid-swap must not be served against a half-swapped server."""
        from types import SimpleNamespace

        from fastapi import HTTPException

        from pixlstash.authz.gate import AuthzGate
        from pixlstash.authz.policy import AccessPolicy, RoutePolicy

        server.library_coordinator.state = SwitchState.SWITCHING
        try:
            with pytest.raises(HTTPException) as excinfo:
                AuthzGate._refuse_while_switching(
                    SimpleNamespace(_server=server),
                    SimpleNamespace(state=SimpleNamespace()),
                    RoutePolicy(AccessPolicy.OWNER_ONLY),
                )
            assert excinfo.value.status_code == 503
            assert excinfo.value.headers.get("Retry-After")
        finally:
            server.library_coordinator.state = SwitchState.READY

    def test_library_independent_routes_still_answer_mid_swap(self, server):
        """Otherwise a client could not ask what is happening."""
        from types import SimpleNamespace

        from pixlstash.authz.gate import AuthzGate
        from pixlstash.authz.policy import AccessPolicy, RoutePolicy

        server.library_coordinator.state = SwitchState.SWITCHING
        try:
            AuthzGate._refuse_while_switching(
                SimpleNamespace(_server=server),
                SimpleNamespace(state=SimpleNamespace()),
                RoutePolicy(AccessPolicy.OWNER_ONLY, library_independent=True),
            )
        finally:
            server.library_coordinator.state = SwitchState.READY

    def test_nothing_is_refused_when_not_switching(self, server):
        from types import SimpleNamespace

        from pixlstash.authz.gate import AuthzGate
        from pixlstash.authz.policy import AccessPolicy, RoutePolicy

        AuthzGate._refuse_while_switching(
            SimpleNamespace(_server=server),
            SimpleNamespace(state=SimpleNamespace()),
            RoutePolicy(AccessPolicy.OWNER_ONLY),
        )


def test_unrecoverable_post_retirement_failure_is_fatal_and_unavailable(
    tmp_path, monkeypatch
):
    """Never republish READY around a closed/mixed runtime tuple."""
    from types import SimpleNamespace

    from fastapi.testclient import TestClient

    with Server(str(tmp_path / "fatal-server.json")) as isolated:
        original = isolated.library_registry.active_library()
        target = isolated.library_registry.create(
            str(tmp_path / "fatal-target"), "Fatal target"
        )
        elsewhere = isolated.library_registry.create(
            str(tmp_path / "fatal-elsewhere"), "Elsewhere"
        )
        real_build = isolated.build_vault
        recovering = False

        def doomed_build(image_root):
            nonlocal recovering
            if image_root == original.path and recovering:
                raise RuntimeError("injected recovery build failure")
            vault = real_build(image_root)
            if image_root == target.path:
                real_start = vault.start

                def fail_after_retirement():
                    nonlocal recovering
                    recovering = True
                    # Keep the real method referenced so this remains clearly a
                    # candidate-start failure injection, not a build failure.
                    assert callable(real_start)
                    raise RuntimeError("injected candidate start failure")

                vault.start = fail_after_retirement
            return vault

        listener = SimpleNamespace(should_exit=False)
        isolated._uvicorn_servers = [listener]
        monkeypatch.setattr(isolated, "build_vault", doomed_build)

        with pytest.raises(LibrarySwitchError, match="Restart the server"):
            isolated.library_switch.switch_to(target.uuid)

        assert isolated.library_coordinator.state is SwitchState.UNAVAILABLE
        assert isolated.vault is None
        assert isolated.auth.vault_db is None
        assert isolated._fatal_shutdown_requested is True
        assert listener.should_exit is True
        # With no library open there is nothing to ask what holds it.
        with pytest.raises(LibrarySwitchError, match="not ready"):
            isolated.library_switch.switch_to(elsewhere.uuid)

        def auth_must_not_run(_value):
            raise AssertionError("authentication ran before unavailable admission")

        monkeypatch.setattr(isolated.auth, "_token_from_value", auth_must_not_run)
        response = TestClient(isolated.api).get(
            "/api/v1/pictures", headers={"Authorization": "Bearer irrelevant"}
        )
        assert response.status_code == 503
        assert "no verified open library" in response.text


def test_a_switched_vault_is_built_like_a_started_one(server, tmp_path):
    """Configuration must not diverge between boot and switch.

    A vault opened by a switch that differs from one opened at boot is a bug
    that only appears after the first switch, which is the hardest kind to find.
    """
    folder = str(tmp_path / "config-check")
    library = server.library_registry.create(folder, "ConfigCheck")
    original = server.library_registry.active_library()
    before = server.vault

    try:
        server.library_switch.switch_to(library.uuid)
        after = server.vault
        assert after is not before
        assert after._disable_background_workers == before._disable_background_workers
        assert after._force_cpu == before._force_cpu
        assert after._insightface_model_pack == before._insightface_model_pack
        assert after.auth_service is server.auth
    finally:
        server.library_switch.switch_to(original.uuid)


def test_wiping_state_between_modules(server):
    """Guard: the module leaves the original library active."""
    active = server.library_registry.active_library()
    assert active is not None
    assert server.vault.image_root == active.path


@pytest.fixture(autouse=True)
def _clean_pictures(server):
    yield
    server.vault.db.run_task(
        lambda session: (session.exec(delete(Picture)), session.commit())
    )


class TestPromotingAFirstImport:
    """A folder becomes a library when the import into it finishes.

    Until then its database sits under a temporary name, so an abort leaves
    the folder exactly as PixlStash found it - see
    business/plans/pixlstash-temp-vault-first-import-plan.md.
    """

    @pytest.fixture
    def pending_library(self, server, tmp_path):
        """A library mid-first-import, made active as the real flow makes it."""
        original = server.library_registry.active_library()
        folder = tmp_path / "holiday-snaps"
        folder.mkdir()
        library = server.library_registry.create(
            str(folder), f"Holiday {tmp_path.name}", pending_import=True
        )
        server.library_switch.switch_to(library.uuid)
        yield server.library_registry.by_uuid(library.uuid)
        server.library_switch.switch_to(original.uuid)

    def test_promoting_renames_the_database_and_keeps_what_was_indexed(
        self, server, pending_library
    ):
        folder = Path(pending_library.path)
        server.vault.db.run_task(
            lambda session: (
                session.add(Picture(file_path="beach.jpg", pixel_sha="b" * 40)),
                session.commit(),
            )
        )
        assert (folder / TEMP_VAULT_FILENAME).is_file()
        assert not (folder / VAULT_FILENAME).exists()

        promoted = server.library_switch.promote_pending_vault(pending_library)

        assert promoted.pending_import_at is None
        assert (folder / VAULT_FILENAME).is_file()
        assert not (folder / TEMP_VAULT_FILENAME).exists()
        # Reopened, serving, and carrying every row the import wrote.
        assert server.vault.image_root == pending_library.path
        assert server.auth.vault_db is server.vault.db
        assert _picture_count(server) == 1

    def test_a_promoted_library_is_one_the_owner_can_see(self, server, pending_library):
        assert pending_library.uuid not in [
            lib.uuid
            for lib in server.library_registry.list_libraries(
                include_pending_import=False
            )
        ]

        server.library_switch.promote_pending_vault(pending_library)

        assert pending_library.uuid in [
            lib.uuid
            for lib in server.library_registry.list_libraries(
                include_pending_import=False
            )
        ]

    def test_an_ordinary_library_has_nothing_to_promote(self, server):
        active = server.library_registry.active_library()

        with pytest.raises(LibrarySwitchError, match="already a library"):
            server.library_switch.promote_pending_vault(active)

    def test_it_refuses_to_rename_over_a_vault_that_is_already_there(
        self, server, pending_library
    ):
        """Nothing is promoted onto an existing library, whatever the mark says."""
        (Path(pending_library.path) / VAULT_FILENAME).write_bytes(b"not mine")

        with pytest.raises(LibrarySwitchError, match="already exists"):
            server.library_switch.promote_pending_vault(pending_library)

        # Refused before anything closed: the session is still serving.
        assert server.vault.image_root == pending_library.path
        assert (
            server.library_registry.by_uuid(pending_library.uuid).pending_import_at
            is not None
        )

    def test_a_failed_rename_leaves_the_import_where_it_was(
        self, server, pending_library, monkeypatch
    ):
        """The window between closing and reopening, with the rename lost.

        Windows makes this reachable for real: a scanner holding the file makes
        `os.replace` fail. The library must come back under the temporary name,
        still pending, still serving - not vanish because the mark said
        `vault.db` while the file was still the other one.
        """
        folder = Path(pending_library.path)
        real_replace = os.replace

        def refuse_this_one(src, dst, *args, **kwargs):
            if str(src) == str(folder / TEMP_VAULT_FILENAME):
                raise OSError("held by another process")
            return real_replace(src, dst, *args, **kwargs)

        monkeypatch.setattr(os, "replace", refuse_this_one)

        with pytest.raises(LibrarySwitchError, match="could not be finished|held by"):
            server.library_switch.promote_pending_vault(pending_library)

        monkeypatch.undo()
        still = server.library_registry.by_uuid(pending_library.uuid)
        assert still.pending_import_at is not None, "the import is not finished"
        assert (folder / TEMP_VAULT_FILENAME).is_file()
        assert not (folder / VAULT_FILENAME).exists()
        # Reopened under the name the file actually has: the session survives.
        assert server.vault.image_root == pending_library.path
        assert server.auth.vault_db is server.vault.db

    def test_a_failed_finish_after_the_rename_reopens_the_renamed_file(
        self, server, pending_library, monkeypatch
    ):
        """The rename happened and clearing the mark did not, so the hub row
        still names the temporary file the rename just removed."""
        folder = Path(pending_library.path)
        server.vault.db.run_task(
            lambda session: (
                session.add(Picture(file_path="beach.jpg", pixel_sha="b" * 40)),
                session.commit(),
            )
        )

        def hub_locked(_name_or_id):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(
            server.library_registry, "finish_pending_import", hub_locked
        )

        with pytest.raises(LibrarySwitchError, match="Restart PixlStash"):
            server.library_switch.promote_pending_vault(pending_library)

        monkeypatch.undo()
        assert not (folder / TEMP_VAULT_FILENAME).exists()
        assert (folder / VAULT_FILENAME).is_file()
        assert server.vault.image_root == pending_library.path
        assert server.auth.vault_db is server.vault.db
        assert _picture_count(server) == 1

    @pytest.mark.skipif(os.name == "nt", reason="Windows has no folder fsync")
    def test_the_rename_is_on_disk_before_the_mark_is_cleared(
        self, server, pending_library, monkeypatch
    ):
        """The hub can be on another drive than the folder, and once its row
        stops naming the temporary file, the rename is the only way to the
        database."""
        folder = os.stat(pending_library.path)
        permanent = Path(pending_library.path) / VAULT_FILENAME
        events: list[str] = []
        real_fsync = os.fsync
        real_finish = server.library_registry.finish_pending_import

        def recording_fsync(fd):
            info = os.fstat(fd)
            renamed = permanent.exists()
            if (info.st_dev, info.st_ino) == (folder.st_dev, folder.st_ino) and renamed:
                events.append("folder flushed")
            return real_fsync(fd)

        def recording_finish(library_id):
            events.append("mark cleared")
            return real_finish(library_id)

        monkeypatch.setattr(os, "fsync", recording_fsync)
        monkeypatch.setattr(
            server.library_registry, "finish_pending_import", recording_finish
        )

        server.library_switch.promote_pending_vault(pending_library)

        assert "folder flushed" in events[: events.index("mark cleared")], events


class TestDiscardingAFirstImport:
    """The answer was no, so the folder goes back to being the owner's."""

    @pytest.fixture
    def pending_library(self, server, tmp_path):
        original = server.library_registry.active_library()
        folder = tmp_path / "holiday-snaps"
        folder.mkdir()
        (folder / "beach.jpg").write_bytes(b"not really a jpeg, but a file")
        library = server.library_registry.create(
            str(folder), f"Holiday {tmp_path.name}", pending_import=True
        )
        server.library_switch.switch_to(library.uuid)
        yield server.library_registry.by_uuid(library.uuid)
        if server.library_registry.active_library().uuid != original.uuid:
            server.library_switch.switch_to(original.uuid)

    def test_discarding_leaves_the_folder_exactly_as_it_was(
        self, server, pending_library
    ):
        folder = Path(pending_library.path)
        (folder / THUMBNAIL_DIR_NAME).mkdir()
        (folder / THUMBNAIL_DIR_NAME / "beach_thumb.webp").write_bytes(b"thumb")

        server.library_switch.discard_pending_library(pending_library)

        assert sorted(p.name for p in folder.iterdir()) == ["beach.jpg"], (
            "the owner's picture, and nothing else PixlStash left behind"
        )
        assert (folder / "beach.jpg").read_bytes() == b"not really a jpeg, but a file"
        assert server.library_registry.by_uuid(pending_library.uuid) is None

    def test_a_previous_librarys_folders_are_not_this_imports_to_delete(
        self, server, tmp_path
    ):
        """A restored backup holds an old library's snapshots and caches."""
        original = server.library_registry.active_library()
        folder = tmp_path / "restored"
        (folder / "snapshots").mkdir(parents=True)
        (folder / "snapshots" / "old.sqlite.zst").write_bytes(b"history")
        (folder / "tmp").mkdir()
        (folder / "tmp" / "face.png").write_bytes(b"face")
        (folder / "beach.jpg").write_bytes(b"a picture")
        library = server.library_registry.create(
            str(folder), f"Restored {tmp_path.name}", pending_import=True
        )
        try:
            server.library_switch.switch_to(library.uuid)
            (folder / THUMBNAIL_DIR_NAME).mkdir(exist_ok=True)

            server.library_switch.discard_pending_library(
                server.library_registry.by_uuid(library.uuid)
            )

            assert (folder / "snapshots" / "old.sqlite.zst").read_bytes() == b"history"
            assert (folder / "tmp" / "face.png").read_bytes() == b"face"
            assert not (folder / THUMBNAIL_DIR_NAME).exists(), "this one was ours"
        finally:
            if server.library_registry.active_library().uuid != original.uuid:
                server.library_switch.switch_to(original.uuid)

    def test_the_session_lands_on_a_library_that_is_not_that_folder(
        self, server, pending_library
    ):
        landed = server.library_switch.discard_pending_library(pending_library)

        assert landed.path != pending_library.path
        assert server.vault.image_root == landed.path
        assert server.auth.vault_db is server.vault.db
        assert landed.pending_import_at is None

    def test_a_real_library_is_never_discarded(self, server):
        """Discarding one would delete something the owner kept."""
        active = server.library_registry.active_library()

        with pytest.raises(LibrarySwitchError, match="not an unfinished import"):
            server.library_switch.discard_pending_library(active)

    def test_adding_the_same_folder_again_offers_it_as_pictures(
        self, server, pending_library
    ):
        """The loop closes: no vault.db means it reads as a folder again."""
        folder = Path(pending_library.path)

        server.library_switch.discard_pending_library(pending_library)

        assert not (folder / VAULT_FILENAME).exists()
        assert not (folder / TEMP_VAULT_FILENAME).exists()
        again = server.library_registry.create(
            str(folder), f"Second go {folder.name}", pending_import=True
        )
        assert again.pending_import_at is not None
        server.library_registry.forget(again.id)


class TestShareLinksStayInTheirLibrary:
    """Ids repeat across libraries: project 1 here is not project 1 there.

    Deleting an object, "stop sharing" and the share badge must all act on the
    active library's links only, and leave another library's link for the same
    number working when that library is open.
    """

    @staticmethod
    def _owner(server):
        from fastapi.testclient import TestClient

        owner = TestClient(server.api, raise_server_exceptions=True)
        r = owner.post(
            "/api/v1/login",
            json={"username": "owner", "password": "example-owner-password"},
        )
        assert r.status_code == 200, r.text
        return owner

    @staticmethod
    def _project(owner, name):
        r = owner.post("/api/v1/projects", json={"name": name})
        assert r.status_code in {200, 201}, r.text
        return r.json()["id"]

    @staticmethod
    def _link(owner, resource_type, resource_id):
        r = owner.post(
            "/api/v1/users/me/token",
            json={
                "description": "library link",
                "scope": "READ",
                "resource_type": resource_type,
                "resource_id": resource_id,
            },
        )
        assert r.status_code == 200, r.text
        return r.json()["token"]

    @staticmethod
    def _opens(server, token, project_id):
        from fastapi.testclient import TestClient

        return (
            TestClient(server.api)
            .get(
                f"/api/v1/projects/{project_id}/summary",
                headers={"Authorization": f"Bearer {token}"},
            )
            .status_code
        )

    @staticmethod
    def _seed_picture(server):
        # A real file, or the live missing-file purge takes the row mid-test.
        Image.new("RGB", (4, 4), (90, 60, 30)).save(
            os.path.join(server.vault.image_root, "library-link.png")
        )

        def _do(session):
            picture = Picture(file_path="library-link.png")
            session.add(picture)
            session.commit()
            session.refresh(picture)
            return picture.id

        return server.vault.db.run_task(_do)

    def test_deletes_unsharing_and_the_badge_keep_to_the_active_library(
        self, server, second_library
    ):
        owner = self._owner(server)
        original = server.library_registry.active_library()
        a_first = self._project(owner, "A first")
        a_second = self._project(owner, "A second")
        a_picture = self._seed_picture(server)
        a_link = self._link(owner, "project", a_first)
        try:
            server.library_switch.switch_to(second_library.uuid)
            b_first = self._project(owner, "B first")
            b_second = self._project(owner, "B second")
            b_picture = self._seed_picture(server)
            assert (b_first, b_second, b_picture) == (a_first, a_second, a_picture), (
                "precondition: both libraries number their objects alike"
            )
            b_first_link = self._link(owner, "project", b_first)
            b_second_link = self._link(owner, "project", b_second)
            self._link(owner, "picture", b_picture)
            server.library_switch.switch_to(original.uuid)

            # The badge: only this library's link, not B's for the same ids.
            r = owner.get(
                "/api/v1/users/me/shared-resource-ids",
                params={"resource_type": "project"},
            )
            assert r.status_code == 200, r.text
            assert sorted(r.json()["ids"]) == [a_first]
            r = owner.post(
                "/api/v1/users/me/shared-picture-ids/batch",
                json={"picture_ids": [a_picture]},
            )
            assert r.status_code == 200, r.text
            assert r.json()["shared_ids"] == []

            # Stop sharing A's second project: B's link for that number stays.
            r = owner.delete(
                "/api/v1/users/me/tokens/by-resource",
                params={"resource_type": "project", "resource_id": a_second},
            )
            assert r.status_code == 200, r.text
            assert r.json()["deleted_count"] == 0

            # Deleting A's first project ends A's link only.
            assert self._opens(server, a_link, a_first) == 200
            deleted = owner.delete(f"/api/v1/projects/{a_first}")
            assert deleted.status_code == 200, deleted.text
            assert self._opens(server, a_link, a_first) == 401

            server.library_switch.switch_to(second_library.uuid)
            assert self._opens(server, b_first_link, b_first) == 200, (
                "a delete in library A revoked library B's link for the same id"
            )
            assert self._opens(server, b_second_link, b_second) == 200, (
                "stop sharing in library A revoked library B's link"
            )
        finally:
            server.library_switch.switch_to(original.uuid)
            owner.delete(f"/api/v1/projects/{a_second}")


class TestTheOneTimeSetAndPersonLinkReset:
    """Set and person links from before this version are revoked once per
    library, at its first open with this build. "Before this version" is
    simulated by taking the library off the reset list, which is exactly the
    state a library is in the first time this build opens it."""

    _owner = staticmethod(TestShareLinksStayInTheirLibrary._owner)
    _link = staticmethod(TestShareLinksStayInTheirLibrary._link)
    _seed_picture = staticmethod(TestShareLinksStayInTheirLibrary._seed_picture)

    @staticmethod
    def _forget_reset(server, library_uuid):
        done = server.auth._server_config.get(SHARE_LINK_RESET_KEY) or []
        assert library_uuid in done, "precondition: the open already ran the pass"
        server.auth._server_config[SHARE_LINK_RESET_KEY] = [
            uuid for uuid in done if uuid != library_uuid
        ]

    @staticmethod
    def _reopen(server):
        server.reconcile_library_settings(server.vault)

    @staticmethod
    def _status(server, token, path):
        from fastapi.testclient import TestClient

        return (
            TestClient(server.api)
            .get(path, headers={"Authorization": f"Bearer {token}"})
            .status_code
        )

    def _objects(self, owner, server, suffix):
        set_id = owner.post(
            "/api/v1/picture_sets", json={"name": f"Reset set {suffix}"}
        ).json()["picture_set"]["id"]
        person = owner.post(
            "/api/v1/characters", json={"name": f"Reset person {suffix}"}
        ).json()["character"]["id"]
        project = owner.post(
            "/api/v1/projects", json={"name": f"Reset project {suffix}"}
        ).json()["id"]
        return {
            "set": (f"/api/v1/picture_sets/{set_id}", "picture_set", set_id),
            "person": (f"/api/v1/characters/{person}", "character", person),
            "project": (f"/api/v1/projects/{project}/summary", "project", project),
        }

    def _cleanup(self, owner, objects):
        owner.delete(objects["set"][0])
        owner.delete(objects["person"][0])
        owner.delete(f"/api/v1/projects/{objects['project'][2]}")

    def test_it_revokes_set_and_person_links_once_and_nothing_else(self, server):
        owner = self._owner(server)
        library = server.library_registry.active_library()
        objects = self._objects(owner, server, "A")
        picture = self._seed_picture(server)
        try:
            links = {
                name: self._link(owner, rtype, rid)
                for name, (_path, rtype, rid) in objects.items()
            }
            picture_link = self._link(owner, "picture", picture)
            self._forget_reset(server, library.uuid)

            self._reopen(server)
            # Recorded on disk, so a restart does not run it again either.
            with open(server.server_config_path, encoding="utf-8") as fh:
                assert library.uuid in json.load(fh)[SHARE_LINK_RESET_KEY]
            for name in ("set", "person"):
                assert self._status(server, links[name], objects[name][0]) == 401, (
                    f"the {name} link from before this version survived the reset"
                )
            assert self._status(server, links["project"], objects["project"][0]) == 200
            picture_path = f"/api/v1/pictures/{picture}/metadata"
            assert self._status(server, picture_link, picture_path) == 200

            # Shared again after the reset: a reopen must leave it alone.
            again = self._link(owner, "picture_set", objects["set"][2])
            self._reopen(server)
            assert self._status(server, again, objects["set"][0]) == 200, (
                "the reset ran a second time and revoked a link made after it"
            )
        finally:
            self._cleanup(owner, objects)

    def test_a_library_opened_later_gets_its_own_reset(self, server, second_library):
        owner = self._owner(server)
        original = server.library_registry.active_library()
        objects = self._objects(owner, server, "A2")
        a_link = self._link(owner, "picture_set", objects["set"][2])
        try:
            server.library_switch.switch_to(second_library.uuid)
            b_set = owner.post(
                "/api/v1/picture_sets", json={"name": "Reset set B"}
            ).json()["picture_set"]["id"]
            b_link = self._link(owner, "picture_set", b_set)
            # B as a library this build has not opened yet; A already has.
            self._forget_reset(server, second_library.uuid)
            server.library_switch.switch_to(original.uuid)
            assert self._status(server, a_link, objects["set"][0]) == 200, (
                "reopening A ran its reset again"
            )
            server.library_switch.switch_to(second_library.uuid)
            assert (
                self._status(server, b_link, f"/api/v1/picture_sets/{b_set}") == 401
            ), "library B never got its own reset"
        finally:
            server.library_switch.switch_to(original.uuid)
            self._cleanup(owner, objects)


class TestDowngradingToTheLastRelease:
    """Every build after 2.0.4 takes the open library down for 2.0.4."""

    @pytest.mark.parametrize(
        ("version", "expected"),
        [
            ("2.1.0.dev.4", LAST_RELEASE),
            ("2.1.0-dev.4", LAST_RELEASE),
            ("2.1.0.dev4", LAST_RELEASE),
            ("9.0.0rc1", LAST_RELEASE),
            ("2.1.0", LAST_RELEASE),
            ("2.0.5", LAST_RELEASE),
            (LAST_RELEASE, None),
            (f"{LAST_RELEASE}rc1", None),
            ("2.0.3", None),
            ("unknown", None),
        ],
    )
    def test_every_build_after_the_release_offers_it(self, version, expected):
        assert downgrade_target(version) == expected

    def test_the_release_revision_is_an_ancestor_of_head(self):
        """A typo, or a revision from another branch, would fail every downgrade."""
        script = ScriptDirectory.from_config(_alembic_config())
        ancestors = {rev.revision for rev in script.walk_revisions()}
        assert LAST_RELEASE_REVISION in ancestors
        assert LAST_RELEASE_REVISION not in script.get_heads()

    def test_a_failed_downgrade_reopens_the_library(self, server, monkeypatch):
        def broken(vault_path):
            raise RuntimeError("injected downgrade failure")

        monkeypatch.setattr(
            "pixlstash.services.library_switch_service.downgrade_vault_file", broken
        )
        before = server.vault
        with pytest.raises(LibrarySwitchError, match="open again"):
            server.library_switch.downgrade_active_library()

        assert server.library_coordinator.state is SwitchState.READY
        assert server.vault is not before
        assert server.vault.db.is_open
        assert server.auth.vault_db is server.vault.db

    def test_an_earlier_backup_is_never_overwritten(self, tmp_path, monkeypatch):
        vault_path = str(tmp_path / VAULT_FILENAME)
        with contextlib.closing(sqlite3.connect(vault_path)) as conn:
            conn.execute("CREATE TABLE t (x)")
        monkeypatch.setattr(
            "pixlstash.services.library_downgrade.time.strftime",
            lambda _fmt: "20260101-000000",
        )
        earlier = Path(
            f"{vault_path}.before-downgrade-to-{LAST_RELEASE}-20260101-000000"
        )
        earlier.write_bytes(b"test-earlier-backup")

        with pytest.raises(FileExistsError):
            downgrade_vault_file(vault_path)

        assert earlier.read_bytes() == b"test-earlier-backup"

    def test_a_failed_backup_leaves_no_partial_copy(self, tmp_path, monkeypatch):
        # Not a database: SQLite opens it lazily, so the copy is created
        # first and backup() then fails.
        vault_path = str(tmp_path / VAULT_FILENAME)
        Path(vault_path).write_bytes(b"test-not-a-database" * 64)
        monkeypatch.setattr(
            "pixlstash.services.library_downgrade.time.strftime",
            lambda _fmt: "20260101-000000",
        )

        with pytest.raises(sqlite3.DatabaseError):
            downgrade_vault_file(vault_path)

        assert not list(tmp_path.glob("*.before-downgrade-to-*"))

    def test_the_library_is_downgraded_backed_up_and_left_closed(self, tmp_path):
        from fastapi.testclient import TestClient

        with Server(str(tmp_path / "downgrade-server.json")) as isolated:
            library = isolated.library_registry.active_library()
            vault_path = os.path.join(library.path, VAULT_FILENAME)

            downgraded, backup = isolated.library_switch.downgrade_active_library()

            assert downgraded.uuid == library.uuid
            assert isolated.library_coordinator.state is SwitchState.UNAVAILABLE
            assert isolated.vault is None
            assert isolated.auth.vault_db is None
            # Nothing may reopen it: this build would upgrade it again.
            response = TestClient(isolated.api).get("/api/v1/pictures")
            assert response.status_code == 503

            def revision_and_user_columns(path):
                with contextlib.closing(sqlite3.connect(path)) as conn:
                    revision = conn.execute(
                        "SELECT version_num FROM alembic_version"
                    ).fetchall()
                    columns = {
                        row[1] for row in conn.execute("PRAGMA table_info(user)")
                    }
                return revision, columns

            revision, columns = revision_and_user_columns(vault_path)
            assert revision == [(LAST_RELEASE_REVISION,)]
            # 0161 added it after the release; its downgrade dropped it.
            assert "show_set_tabs" not in columns

            # The backup is the library as it was, at this build's head.
            head = ScriptDirectory.from_config(_alembic_config()).get_current_head()
            backup_revision, backup_columns = revision_and_user_columns(backup)
            assert backup_revision == [(head,)]
            assert "show_set_tabs" in backup_columns


def _drawn(colour) -> bytes:
    """The bytes of a small PNG; another *colour* is another picture."""
    buffer = io.BytesIO()
    Image.new("RGB", (48, 48), colour).save(buffer, format="PNG")
    return buffer.getvalue()


def _pictures_beside(server, library) -> dict[int, bool]:
    """Each picture of a library that is not the open one, and whether its file
    is there."""

    def read(session):
        return {pic.id: pic.file_path for pic in session.exec(select(Picture)).all()}

    with server.library_switch.open_other_library(library.uuid) as (_library, vault):
        return {
            pid: os.path.isfile(os.path.join(vault.image_root, path))
            for pid, path in vault.db.run_immediate_read_task(read).items()
        }


class TestAFinishedRunAfterASwitch:
    """A ComfyUI run belongs to the library it was started in, which may no
    longer be the open one when its pictures are ready."""

    @pytest.fixture
    def libraries(self, server, tmp_path):
        """``(origin, other)``: *origin* is open, and is open again afterwards
        whatever the test switched to."""
        start = server.library_registry.active_library()
        origin, other = (
            server.library_registry.create(
                str(tmp_path / name), f"{name} {tmp_path.name}"
            )
            for name in ("origin", "other")
        )
        server.library_switch.switch_to(origin.uuid)
        try:
            yield origin, other
        finally:
            if server.library_registry.active_library().uuid != start.uuid:
                server.library_switch.switch_to(start.uuid)

    @pytest.fixture
    def comfyui_made(self, monkeypatch):
        """Say what every run has made: one picture of a colour, or none, and
        the ids a PixlStash saver node reported."""

        def made(colour, saver_ids=None):
            files = [{"filename": "result.png"}] if colour else []
            monkeypatch.setattr(
                comfyui_service,
                "_wait_for_comfyui_outputs",
                lambda *_args, **_kwargs: (files, saver_ids),
            )
            monkeypatch.setattr(
                comfyui_service,
                "_download_comfyui_image",
                lambda *_args, **_kwargs: (_drawn(colour), ".png"),
            )

        return made

    @pytest.fixture
    def finish_run(self, server, comfyui_made):
        """End a run that was started in the library that is open now.

        The returned function takes what happens before its pictures are ready,
        and returns the kept outcome.
        """

        def finish(
            prompt_id, meanwhile=None, *, colour="teal", saver_ids=None, **kwargs
        ):
            origin = server.library_coordinator.acquire_read()
            server.library_coordinator.release_read(origin)
            comfyui_made(colour, saver_ids)
            if meanwhile is not None:
                meanwhile()
            comfyui_service._process_comfyui_outputs(
                server,
                "http://comfy.invalid",
                prompt_id,
                None,
                None,
                kwargs.pop("source_picture_id", None),
                origin_generation=origin.generation,
                origin_library_uuid=origin.library_uuid,
                **kwargs,
            )
            return comfyui_service.run_outcome(prompt_id)

        return finish

    def test_its_pictures_go_into_its_own_library_not_the_open_one(
        self, server, libraries, finish_run, monkeypatch
    ):
        origin, other = libraries
        told = []

        def switch_away():
            server.library_switch.switch_to(other.uuid)
            monkeypatch.setattr(
                server, "handle_vault_event", lambda *event: told.append(event)
            )

        outcome = finish_run("beside", switch_away)
        assert outcome["status"] == "completed", outcome
        assert outcome["message"] is None
        assert _picture_count(server) == 0
        assert [event for event in told if "picture_ids" in str(event)] == []
        assert _pictures_beside(server, origin) == {
            pid: True for pid in outcome["picture_ids"]
        }
        assert len(outcome["picture_ids"]) == 1
        # The library is not left open: it can be switched to again.
        server.library_switch.switch_to(origin.uuid)
        assert _picture_count(server) == 1

    def test_switching_away_and_back_does_not_lose_them(
        self, server, libraries, finish_run
    ):
        origin, other = libraries

        def there_and_back():
            server.library_switch.switch_to(other.uuid)
            server.library_switch.switch_to(origin.uuid)

        outcome = finish_run("there-and-back", there_and_back)
        assert outcome["status"] == "completed", outcome
        assert _picture_count(server) == len(outcome["picture_ids"]) == 1

    def test_a_switch_back_while_it_waits_for_its_library(
        self, server, libraries, finish_run, monkeypatch
    ):
        origin, other = libraries
        open_other = server.library_switch.open_other_library

        def back_first(*args, **kwargs):
            server.library_switch.switch_to(origin.uuid)
            return open_other(*args, **kwargs)

        monkeypatch.setattr(server.library_switch, "open_other_library", back_first)
        outcome = finish_run(
            "back-meanwhile", lambda: server.library_switch.switch_to(other.uuid)
        )
        assert outcome["status"] == "completed", outcome
        assert _picture_count(server) == len(outcome["picture_ids"]) == 1

    def test_it_waits_for_a_switch_or_a_move_that_is_going(
        self, server, libraries, finish_run, monkeypatch
    ):
        origin, other = libraries
        lock = server.library_switch._lock
        waiting = threading.Event()
        open_other = server.library_switch.open_other_library

        def seen(*args, **kwargs):
            waiting.set()
            return open_other(*args, **kwargs)

        monkeypatch.setattr(server.library_switch, "open_other_library", seen)

        def switch_away_then_hold():
            server.library_switch.switch_to(other.uuid)
            lock.acquire()

            def let_go():
                waiting.wait(30)
                time.sleep(0.2)
                lock.release()

            threading.Thread(target=let_go, daemon=True).start()

        outcome = finish_run("waits", switch_away_then_hold)
        assert outcome["status"] == "completed", outcome
        assert list(_pictures_beside(server, origin)) == outcome["picture_ids"]

    def test_one_that_waited_too_long_ends_as_failed(
        self, server, libraries, finish_run, monkeypatch
    ):
        _origin, other = libraries
        monkeypatch.setattr(comfyui_service, "ORIGIN_LIBRARY_WAIT_S", 0.05)
        lock = server.library_switch._lock

        def switch_away_then_hold():
            server.library_switch.switch_to(other.uuid)
            lock.acquire()

        try:
            outcome = finish_run("waited-too-long", switch_away_then_hold)
        finally:
            lock.release()
        assert outcome["status"] == "failed"
        assert "could not be opened" in outcome["message"]
        assert _picture_count(server) == 0

    @pytest.mark.parametrize("gone", ["detached", "drive"])
    def test_a_library_that_cannot_be_opened_fails_the_run(
        self, server, libraries, finish_run, tmp_path, caplog, gone
    ):
        origin, other = libraries

        def switch_away_and_lose_it():
            server.library_switch.switch_to(other.uuid)
            if gone == "detached":
                server.library_registry.detach(origin.id)
            else:
                os.rename(tmp_path / "origin", tmp_path / "unplugged")

        outcome = finish_run(f"gone-{gone}", switch_away_and_lose_it)
        assert outcome["status"] == "failed"
        assert "could not be opened" in outcome["message"]
        # The folder is for the log: a remote owner can read the outcome.
        assert str(tmp_path) not in outcome["message"]
        why = "No attached library" if gone == "detached" else str(tmp_path)
        assert why in caplog.text
        assert _picture_count(server) == 0
        assert not server.library_switch._lock.locked()

    @pytest.mark.parametrize("back", [False, True], ids=["away", "away-and-back"])
    def test_picture_ids_a_saver_node_reports_are_not_used_after_a_switch(
        self, server, libraries, finish_run, back
    ):
        """The node uploaded into whichever library was open, so its ids may be
        another library's pictures."""
        origin, other = libraries
        [mine] = finish_run("saver-first")["picture_ids"]

        def switch():
            server.library_switch.switch_to(other.uuid)
            if back:
                server.library_switch.switch_to(origin.uuid)

        only_saver = finish_run("saver-only", switch, colour=None, saver_ids=[mine])
        assert only_saver["status"] == "failed"
        assert "PixlStash save node" in only_saver["message"]
        assert not only_saver["picture_ids"]

        server.library_switch.switch_to(origin.uuid)
        both = finish_run("saver-both", switch, colour="navy", saver_ids=[mine])
        assert both["status"] == "completed", both
        assert len(both["picture_ids"]) == 1 and mine not in both["picture_ids"]

    def test_without_a_switch_a_saver_nodes_ids_are_used(self, finish_run, libraries):
        [mine] = finish_run("saver-stay-first")["picture_ids"]
        outcome = finish_run("saver-stay", colour=None, saver_ids=[mine])
        assert outcome["status"] == "completed"
        assert outcome["picture_ids"] == [mine]

    @pytest.mark.parametrize("away", [False, True], ids=["stayed", "away"])
    def test_the_skin_detail_is_only_drawn_in_the_open_library(
        self, server, libraries, finish_run, monkeypatch, away
    ):
        _origin, other = libraries
        [source] = finish_run("skin-source")["picture_ids"]
        drawn = []
        monkeypatch.setattr(
            skin_detail_service,
            "then_on_outputs",
            lambda _server, _pinned, source_id, *_rest: drawn.append(source_id),
        )
        outcome = finish_run(
            f"skin-{away}",
            (lambda: server.library_switch.switch_to(other.uuid)) if away else None,
            colour="maroon",
            source_picture_id=source,
            skin_detail={"strength": 1},
        )
        assert outcome["status"] == "completed", outcome
        assert drawn == ([] if away else [source])
        assert ("skin detail was not applied" in (outcome["message"] or "")) is away

    @pytest.fixture
    def follow_after_restart(self, server, comfyui_made, monkeypatch):
        """Start PixlStash anew with a run that ComfyUI finished meanwhile.

        The returned function takes the run's id and what was noted of it, and
        returns the kept outcome.
        """
        # Another test's server, closed since, may be the one told of endings.
        monkeypatch.setattr(
            comfyui_service,
            "_ending_listener",
            lambda outcome: run_log.ended(server.hub, outcome),
        )

        def restart(run_id, *, colour="teal", saver_ids=None, library=None, **noted):
            library = library or server.library_registry.active_library()
            comfyui_made(colour, saver_ids)
            run_log.queued(server.hub, run_id, run_id, None, "Run", library.uuid)
            run_log.followed(
                server.hub,
                run_id,
                {
                    "base_url": "http://comfy.invalid",
                    "prompt_id": f"prompt-of-{run_id}",
                    "output_node_ids": None,
                    "stack_id": None,
                    "source_picture_id": None,
                    "origin_library_uuid": library.uuid,
                    "accepted": datetime.now(timezone.utc).isoformat(),
                    **noted,
                },
            )
            monkeypatch.setattr(
                run_log, "_STARTED", datetime.now(timezone.utc).isoformat()
            )
            run_log.follow_again(server)
            # The run has let go of its library only once its thread has ended.
            for thread in threading.enumerate():
                if thread.name == f"follow-{run_id}":
                    thread.join(60)
                    assert not thread.is_alive(), "the run never ended"
            return comfyui_service.run_outcome(run_id)

        return restart

    @pytest.mark.parametrize("away", [False, True], ids=["open", "beside"])
    def test_a_run_that_outlived_a_restart_goes_into_its_library(
        self, server, libraries, follow_after_restart, away
    ):
        origin, other = libraries
        if away:
            server.library_switch.switch_to(other.uuid)
        outcome = follow_after_restart(f"restart-{away}", library=origin)
        assert outcome["status"] == "completed", outcome
        assert len(outcome["picture_ids"]) == 1
        if away:
            assert _picture_count(server) == 0
            server.library_switch.switch_to(origin.uuid)
        assert _picture_count(server) == 1

    def test_a_run_that_cannot_be_followed_says_so_and_holds_up_no_other(
        self, server, libraries, follow_after_restart
    ):
        """One that a newer PixlStash noted, for example."""
        origin, _other = libraries
        run_log.queued(server.hub, "unknown", "unknown", None, "Run", origin.uuid)
        run_log.followed(server.hub, "unknown", {"from_a_newer_version": 1})
        assert follow_after_restart("after-unknown")["status"] == "completed"
        outcome = comfyui_service.run_outcome("unknown")
        assert outcome["status"] == "failed"
        assert outcome["message"] == run_log.LOST_MESSAGE

    @pytest.mark.parametrize("before", [False, True], ids=["by-the-run", "earlier"])
    def test_a_picture_added_before_the_restart_counts_as_the_runs_own(
        self, server, libraries, finish_run, follow_after_restart, before
    ):
        """PixlStash may have stopped between adding a picture and filing it."""
        accepted = datetime.now(timezone.utc)
        [added] = finish_run("added", colour="olive")["picture_ids"]
        if before:
            accepted = datetime.now(timezone.utc)
        outcome = follow_after_restart(
            f"added-{before}",
            colour="olive",
            accepted=accepted.isoformat(),
            run_workflow_id="made-by",
        )
        assert outcome["status"] == "completed", outcome
        assert ("already has" in (outcome["message"] or "")) is before
        assert outcome["picture_ids"] == ([] if before else [added])
        picture = server.vault.db.run_immediate_read_task(
            lambda session: session.get(Picture, added)
        )
        assert picture.run_workflow_id == (None if before else "made-by")

    def test_a_picture_added_before_the_restart_is_held_for_a_run_that_holds(
        self, server, libraries, finish_run, follow_after_restart, monkeypatch
    ):
        accepted = datetime.now(timezone.utc).isoformat()
        [added] = finish_run("to-hold", colour="purple")["picture_ids"]
        announced = []
        monkeypatch.setattr(
            server.vault,
            "notify",
            lambda event, *_data: announced.append(event),
        )
        outcome = follow_after_restart(
            "holds", colour="purple", accepted=accepted, hold=True
        )
        assert outcome["picture_ids"] == [added]
        picture = server.vault.db.run_immediate_read_task(
            lambda session: session.get(Picture, added)
        )
        assert picture.deleted
        assert EventType.PICTURE_IMPORTED not in announced

    def test_a_picture_another_run_made_is_not_the_followed_runs(
        self, server, libraries, finish_run, follow_after_restart
    ):
        """Two equal runs with one seed: the first had ended, so it is filed."""
        origin, _other = libraries
        accepted = datetime.now(timezone.utc).isoformat()
        [first] = finish_run("equal-first", colour="orange")["picture_ids"]
        run_log.queued(server.hub, "equal", "equal", None, "Run", origin.uuid)
        run_log.ended(
            server.hub,
            {"run_id": "equal", "status": "completed", "picture_ids": [first]},
        )
        outcome = follow_after_restart(
            "equal-second", colour="orange", accepted=accepted, hold=True
        )
        assert outcome["status"] == "completed", outcome
        assert outcome["picture_ids"] == []
        picture = server.vault.db.run_immediate_read_task(
            lambda session: session.get(Picture, first)
        )
        assert not picture.deleted

    def test_ids_a_saver_node_reported_are_not_used_after_a_restart(
        self, libraries, finish_run, follow_after_restart
    ):
        """Which library was open when the node uploaded is not known."""
        [mine] = finish_run("saver-before-restart")["picture_ids"]
        outcome = follow_after_restart("saver", colour=None, saver_ids=[mine])
        assert outcome["status"] == "failed"
        assert "PixlStash save node" in outcome["message"]
        assert not outcome["picture_ids"]
