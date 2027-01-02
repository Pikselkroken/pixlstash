"""SQLite connection settings on the vault engine (issue #651, tier 1).

These assert the settings on a *real* connection handed out by
``VaultDatabase._engine``, not that some function was called. Every test here
fails against the pre-fix code, which built the engine with no ``connect_args``
(sqlite3's 5 s busy timeout) and set no ``cache_size`` (SQLite's 2 MiB default).

See docs/backend_architecture.md §13.
"""

import os
import shutil
import sqlite3
import sys
import threading
import time
from concurrent.futures import wait
from contextlib import closing
from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError

from pixlstash import database
from pixlstash.database import (
    SQLITE_BUSY_TIMEOUT_S,
    SQLITE_CACHE_SIZE_KIB,
    SQLITE_JOURNAL_SIZE_LIMIT_BYTES,
    SQLITE_POOL_MAX_OVERFLOW,
    SQLITE_POOL_SIZE,
    VaultDatabase,
    create_configured_engine,
)
from pixlstash.services.restore import schema_upgrade
from pixlstash.services.restore.schema_upgrade import _alembic_config
from pixlstash.utils.sqlite_uri import sqlite_url
from tests.utils import URI_HOSTILE_FOLDER


@pytest.fixture
def vault_db(tmp_path):
    """A real VaultDatabase (engine + migrations) on a throwaway file."""
    db = VaultDatabase(str(tmp_path / "vault.db"))
    try:
        yield db
    finally:
        db.close()


def _pragma(engine, name):
    with engine.connect() as conn:
        return conn.exec_driver_sql(f"PRAGMA {name}").scalar()


def test_busy_timeout_is_configured_on_a_real_connection(vault_db):
    """The pool hands out connections with the 30 s busy timeout, not 5 s."""
    assert _pragma(vault_db._engine, "busy_timeout") == SQLITE_BUSY_TIMEOUT_S * 1000
    # Guard against the constant being lowered back to sqlite3's default.
    assert SQLITE_BUSY_TIMEOUT_S > 5


def test_cache_size_is_configured_on_a_real_connection(vault_db):
    """``init_database`` raises the page cache above SQLite's 2 MiB default."""
    cache_size = _pragma(vault_db._engine, "cache_size")
    assert cache_size == SQLITE_CACHE_SIZE_KIB
    # Negative means KiB rather than pages; -2000 (2 MiB) is the default we
    # are moving off, so anything at or above it is a no-op.
    assert cache_size < -2000


def test_wal_size_limit_is_configured_on_a_real_connection(vault_db):
    """A WAL that a long read grew is cut back when it next resets."""
    assert (
        _pragma(vault_db._engine, "journal_size_limit")
        == SQLITE_JOURNAL_SIZE_LIMIT_BYTES
    )


def test_settings_apply_to_every_pooled_connection(vault_db):
    """Not just the first connection: the pool opens up to 15 of them."""
    conns = [vault_db._engine.connect() for _ in range(5)]
    try:
        for conn in conns:
            assert (
                conn.exec_driver_sql("PRAGMA busy_timeout").scalar()
                == SQLITE_BUSY_TIMEOUT_S * 1000
            )
            assert (
                conn.exec_driver_sql("PRAGMA cache_size").scalar()
                == SQLITE_CACHE_SIZE_KIB
            )
    finally:
        for conn in conns:
            conn.close()


def test_existing_pragmas_are_untouched(vault_db):
    """Regression guard: WAL, synchronous and FK enforcement still applied."""
    assert _pragma(vault_db._engine, "journal_mode") == "wal"
    assert _pragma(vault_db._engine, "synchronous") == 1  # NORMAL
    assert _pragma(vault_db._engine, "foreign_keys") == 1


def test_writer_waits_past_the_sqlite_default_instead_of_failing(vault_db):
    """Behavioural proof, not a PRAGMA readback.

    A competing connection holds the write lock for longer than sqlite3's 5 s
    default busy timeout. With the default the engine's write raises
    "database is locked"; with the configured 30 s it waits and succeeds.
    """
    hold_seconds = 6.0
    assert hold_seconds > 5, "must outlast sqlite3's default timeout to be a test"
    assert SQLITE_BUSY_TIMEOUT_S > hold_seconds, "must not outlast ours"

    db_path = vault_db._db_path
    assert os.path.exists(db_path)

    lock_taken = threading.Event()
    lock_failed = []

    def hold_write_lock():
        blocker = sqlite3.connect(db_path, timeout=1)
        try:
            blocker.execute("BEGIN EXCLUSIVE")
            lock_taken.set()
            time.sleep(hold_seconds)
            blocker.rollback()
        except Exception as exc:  # pragma: no cover - surfaced via lock_failed
            lock_failed.append(exc)
            lock_taken.set()
        finally:
            blocker.close()

    holder = threading.Thread(target=hold_write_lock, daemon=True)
    holder.start()
    try:
        assert lock_taken.wait(timeout=10), "blocker never acquired the write lock"
        assert not lock_failed, f"blocker failed to take the lock: {lock_failed}"

        started = time.perf_counter()
        with vault_db._engine.begin() as conn:
            # No-op write that still needs the write lock, on a table every
            # migrated vault has.
            conn.exec_driver_sql("UPDATE alembic_version SET version_num=version_num")
        elapsed = time.perf_counter() - started
    finally:
        holder.join(timeout=hold_seconds + 10)

    assert elapsed >= 5.0, (
        f"write returned after {elapsed:.2f}s; it cannot have waited out the "
        f"{hold_seconds}s lock, so the busy timeout is not in effect"
    )


# ---------------------------------------------------------------------------
# create_configured_engine: the single way engines are built (issue #709)
# ---------------------------------------------------------------------------


def test_configured_engine_defaults_match_the_vault_engine(tmp_path, vault_db):
    """A default helper engine is indistinguishable from the vault engine.

    Both halves of the configuration (``connect_args`` and the connect
    listener) have to arrive together; asserting them side by side is what
    catches one of the two being dropped.
    """
    engine = create_configured_engine(tmp_path / "configured.db")
    try:
        for name in ("journal_mode", "synchronous", "foreign_keys", "cache_size"):
            assert _pragma(engine, name) == _pragma(vault_db._engine, name), name
        assert _pragma(engine, "busy_timeout") == SQLITE_BUSY_TIMEOUT_S * 1000
        assert _pragma(engine, "journal_mode") == "wal"
        assert _pragma(engine, "foreign_keys") == 1
    finally:
        engine.dispose()


def test_non_wal_engine_keeps_every_other_setting(tmp_path):
    """``wal=False`` is the snapshot deviation and must deviate in that alone.

    The busy timeout, the page cache and FK enforcement still apply; only the
    journal changes, and ``synchronous`` falls back to FULL because NORMAL is
    only crash-safe under WAL.
    """
    engine = create_configured_engine(tmp_path / "snapshot.sqlite", wal=False)
    try:
        assert _pragma(engine, "journal_mode") == "delete"
        assert _pragma(engine, "synchronous") == 2  # FULL
        assert _pragma(engine, "foreign_keys") == 1
        assert _pragma(engine, "cache_size") == SQLITE_CACHE_SIZE_KIB
        assert _pragma(engine, "busy_timeout") == SQLITE_BUSY_TIMEOUT_S * 1000
    finally:
        engine.dispose()


def test_non_wal_engine_writes_leave_no_wal_sidecar(tmp_path):
    """The reason ``wal=False`` exists: the DB must stay a single file.

    A ``-wal``/``-shm`` companion is invisible to the snapshot paths that copy
    or compress the main file by name, so anything it still held would be lost.
    """
    db_path = tmp_path / "single-file.sqlite"
    engine = create_configured_engine(db_path, wal=False)
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql("CREATE TABLE t (x INTEGER)")
            conn.exec_driver_sql("INSERT INTO t VALUES (1)")
    finally:
        engine.dispose()

    for suffix in ("-wal", "-shm"):
        companion = tmp_path / (db_path.name + suffix)
        assert not companion.exists(), f"{companion} must not exist"

    # And the committed row really is in the main file. ``closing`` because
    # sqlite3's context manager commits but does not close the handle.
    with closing(sqlite3.connect(db_path)) as probe:
        assert probe.execute("SELECT x FROM t").fetchall() == [(1,)]


def test_foreign_key_enforcement_can_be_waived_explicitly(tmp_path):
    """The knob exists so a deviation is spelled out, never inherited."""
    engine = create_configured_engine(tmp_path / "no-fk.sqlite", foreign_keys=False)
    try:
        assert _pragma(engine, "foreign_keys") == 0
        assert _pragma(engine, "cache_size") == SQLITE_CACHE_SIZE_KIB
    finally:
        engine.dispose()


def _failed_insert_text(engine, value):
    """The error text of inserting *value* twice into a unique column."""
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE probe (value TEXT UNIQUE)")
        conn.exec_driver_sql("INSERT INTO probe VALUES (?)", (value,))
    with pytest.raises(IntegrityError) as caught:
        with engine.begin() as conn:
            conn.exec_driver_sql("INSERT INTO probe VALUES (?)", (value,))
    return str(caught.value)


def test_a_failed_statement_names_the_failure_but_not_its_values(vault_db):
    """A database error's text reaches the log and, through handlers that pass
    an exception's text on, the client; the values bound to the statement can
    be file paths and labels."""
    path = "/home/me/private/holiday.png"
    message = _failed_insert_text(vault_db._engine, path)
    assert path not in message
    assert "UNIQUE constraint failed: probe.value" in message


def test_the_migration_engine_keeps_bound_values_out_too(tmp_path):
    """A library downgrade and a snapshot upgrade hand Alembic a URL, so env.py
    builds its own engine, and a downgrade's failure text reaches the client."""
    engines = []

    def _record(conn):
        engines.append(conn.engine)

    event.listen(Engine, "engine_connect", _record)
    try:
        command.upgrade(_alembic_config(sqlite_url(tmp_path / "snap.sqlite")), "head")
    finally:
        event.remove(Engine, "engine_connect", _record)
    (engine,) = set(engines)
    try:
        path = "/home/me/private/holiday.png"
        message = _failed_insert_text(engine, path)
    finally:
        engine.dispose()
    assert path not in message
    assert "UNIQUE constraint failed: probe.value" in message


@pytest.mark.parametrize("kwargs", [{}, {"wal": False}, {"foreign_keys": False}])
def test_custom_sql_functions_are_registered_on_every_variant(tmp_path, kwargs):
    """The custom SQL functions are part of the configuration, not a side effect
    of the vault engine's listener."""
    engine = create_configured_engine(tmp_path / "fns.sqlite", **kwargs)
    try:
        with engine.connect() as conn:
            # An unregistered function raises "no such function" here; the
            # returned score itself is the search code's business, not ours.
            for sql in (
                "SELECT levenshtein('kitten sitting', 'sitting')",
                "SELECT levenshtein_with_id('kitten sitting', 'sitting', 1)",
            ):
                assert isinstance(conn.exec_driver_sql(sql).scalar(), float), sql
    finally:
        engine.dispose()


def test_vault_opens_and_migrates_in_a_folder_with_uri_characters(tmp_path):
    """A raw path was cut at ``?``: the vault was created beside the folder,
    under a truncated name, and the real file was left without Alembic."""
    folder = tmp_path / URI_HOSTILE_FOLDER
    folder.mkdir()
    db = VaultDatabase(str(folder / "vault.db"))
    try:
        assert _pragma(db._engine, "journal_mode") == "wal"
    finally:
        db.close()

    assert os.listdir(tmp_path) == [URI_HOSTILE_FOLDER]
    with closing(sqlite3.connect(folder / "vault.db")) as probe:
        assert probe.execute("SELECT version_num FROM alembic_version").fetchone()


def test_snapshot_upgrade_url_survives_uri_characters(tmp_path):
    """The snapshot upgrader hands Alembic a URL, which env.py builds an engine
    from; both the ConfigParser and SQLAlchemy's URL parser must pass it intact."""
    folder = tmp_path / URI_HOSTILE_FOLDER
    folder.mkdir()
    snapshot = folder / "snapshot.sqlite"

    command.upgrade(_alembic_config(sqlite_url(snapshot)), "head")

    assert os.listdir(tmp_path) == [URI_HOSTILE_FOLDER]
    with closing(sqlite3.connect(snapshot)) as probe:
        assert probe.execute("SELECT version_num FROM alembic_version").fetchone()


@pytest.fixture
def installed_in_a_percent_folder(tmp_path, monkeypatch):
    """Run the migrations from an install folder with a ``%`` in its name."""
    source = Path(database.__file__).parent
    package = tmp_path / "100% app" / "pixlstash"
    ini, migrations = package / "alembic.ini", package / "migrations"
    shutil.copytree(source / "migrations", migrations)
    shutil.copy(source / "alembic.ini", ini)
    monkeypatch.setattr(database, "__file__", str(package / "database.py"))
    # Not through __file__: this function caches its answer for the process.
    monkeypatch.setattr(schema_upgrade, "_alembic_paths", lambda: (ini, migrations))
    # env.py puts the folder it runs from on sys.path.
    monkeypatch.setattr(sys, "path", [*sys.path])


@pytest.mark.usefixtures("installed_in_a_percent_folder")
def test_vault_opens_when_the_install_folder_has_a_percent_sign(tmp_path):
    db = VaultDatabase(str(tmp_path / "vault.db"))
    try:
        assert _pragma(db._engine, "journal_mode") == "wal"
    finally:
        db.close()


@pytest.mark.usefixtures("installed_in_a_percent_folder")
def test_snapshot_upgrades_when_the_install_folder_has_a_percent_sign(tmp_path):
    snapshot = tmp_path / "snapshot.sqlite"

    command.upgrade(_alembic_config(sqlite_url(snapshot)), "head")

    with closing(sqlite3.connect(snapshot)) as probe:
        assert probe.execute("SELECT version_num FROM alembic_version").fetchone()


def test_a_write_proceeds_while_immediate_reads_fill_the_pool(vault_db):
    """Slow reads on every pooled connection still leave the writer one."""
    capacity = SQLITE_POOL_SIZE + SQLITE_POOL_MAX_OVERFLOW
    entered, release = threading.Semaphore(0), threading.Event()

    def slow_read(session):
        session.connection().exec_driver_sql("SELECT 1")
        entered.release()
        release.wait(timeout=30)

    def write_row(session):
        session.connection().exec_driver_sql(
            "UPDATE alembic_version SET version_num=version_num"
        )
        session.commit()
        return "written"

    readers = [
        threading.Thread(
            target=vault_db.run_immediate_read_task, args=(slow_read,), daemon=True
        )
        for _ in range(capacity)
    ]
    for reader in readers:
        reader.start()
    try:
        for _ in range(capacity - 1):
            assert entered.acquire(timeout=10), "a read never took its connection"
        # Time for the last read to take the last connection, if it may.
        entered.acquire(timeout=1)
        write = vault_db.submit_task(write_row)
        done, _ = wait([write], timeout=5)
        assert write in done, "the write waited on a connection the reads held"
    finally:
        release.set()
        for reader in readers:
            reader.join(timeout=10)
    assert write.result(timeout=5) == "written"


def test_slow_writer_tasks_are_named_with_what_held_them(vault_db, monkeypatch):
    """A task that holds the writer, and one stuck behind it, are both logged.

    The holder is named as having *run* long and the one behind it as having
    *waited* long, each by its defining module, name and line, so a create
    that times out behind the queue can be traced to what held it.
    """
    warnings = []
    monkeypatch.setattr("pixlstash.database.SLOW_DB_TASK_S", 0.2)
    monkeypatch.setattr(
        "pixlstash.database.logger.warning",
        lambda msg, *args: warnings.append(msg % args),
    )

    def hold_the_writer(session):
        time.sleep(0.4)

    def quick_write(session):
        return "done"

    holder = vault_db.submit_task(hold_the_writer)
    behind = vault_db.submit_task(quick_write)
    holder.result(timeout=5)
    assert behind.result(timeout=5) == "done"
    # The worker logs after setting the result: give it the moment it needs.
    deadline = time.monotonic() + 2
    while len(warnings) < 2 and time.monotonic() < deadline:
        time.sleep(0.01)

    held = [w for w in warnings if "hold_the_writer" in w]
    waited = [w for w in warnings if "quick_write" in w]
    assert len(held) == 1 and len(waited) == 1, warnings
    assert "test_database_engine_config" in held[0]
    assert float(held[0].split("ran ")[1].split("s")[0]) >= 0.2
    assert float(waited[0].split("waited ")[1].split("s")[0]) >= 0.2
    assert float(waited[0].split("ran ")[1].split("s")[0]) < 0.2

    # A quick task with nothing ahead of it is not logged.
    warnings.clear()
    vault_db.submit_task(quick_write).result(timeout=5)
    time.sleep(0.05)
    assert warnings == []
