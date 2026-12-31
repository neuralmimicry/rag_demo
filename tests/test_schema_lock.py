"""The schema step at start must not hold up other sessions that use the same tables.

The tests with a database need ``REFINER_TEST_POSTGRES_DSN``, a disposable database;
its ``public`` schema is wiped before every test.
"""

from __future__ import annotations

import os
import sys
from contextlib import contextmanager, nullcontext
from types import SimpleNamespace

import pytest

from refiner.runtime import central_store


def test_lock_timeout_is_set_before_the_first_step():
    done = []
    conn = SimpleNamespace(execute=done.append, transaction=nullcontext)
    store = SimpleNamespace(pool=SimpleNamespace(connection=lambda: nullcontext(conn)))

    central_store.PostgresCentralStore.ensure_schema(store)

    assert done[0] == "SET LOCAL lock_timeout = '5s'"
    assert done[1:] == list(central_store.SCHEMA_STATEMENTS)


@pytest.fixture
def database():
    dsn = os.getenv("REFINER_TEST_POSTGRES_DSN", "").strip()
    if not dsn:
        pytest.skip("REFINER_TEST_POSTGRES_DSN is not set")
    import psycopg

    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("DROP SCHEMA IF EXISTS public CASCADE")
        conn.execute("CREATE SCHEMA public")
        yield SimpleNamespace(dsn=dsn, conn=conn)


def with_statement_timeout(dsn):
    from psycopg.conninfo import make_conninfo

    # Without a lock timeout the step would wait for ever; this ends the test instead.
    return make_conninfo(dsn, options="-c statement_timeout=4000")


@contextmanager
def started(database):
    store = central_store.PostgresCentralStore(with_statement_timeout(database.dsn), max_size=1)
    try:
        yield store
    finally:
        store.close()


@contextmanager
def open_reader(database):
    """A session that has read the table and is still in its transaction."""
    import psycopg

    with psycopg.connect(database.dsn) as reader:
        reader.execute("SELECT count(*) FROM nm_users")
        yield


def has_issuer(database):
    return bool(
        database.conn.execute(
            "SELECT 1 FROM information_schema.columns WHERE table_name = 'nm_users' AND column_name = 'issuer'"
        ).fetchone()
    )


def test_missing_column_is_added_and_accounts_stay(database):
    with started(database):
        pass
    database.conn.execute("ALTER TABLE nm_users DROP COLUMN issuer")
    database.conn.execute("INSERT INTO nm_users (username) VALUES ('alice')")

    with started(database):
        pass

    assert has_issuer(database)
    assert database.conn.execute("SELECT username, issuer FROM nm_users").fetchall() == [("alice", None)]


def test_start_does_not_wait_for_a_reader_when_the_column_is_there(database):
    with started(database):
        pass

    with open_reader(database), started(database) as store:
        assert store.users.has_users() is False


def test_start_takes_no_exclusive_lock_when_the_column_is_there(database):
    with started(database) as store:
        with store.pool.connection() as conn, conn.transaction():
            for statement in central_store.SCHEMA_STATEMENTS:
                conn.execute(statement)
            held = conn.execute(
                "SELECT DISTINCT mode FROM pg_locks WHERE relation = 'nm_users'::regclass AND pid = pg_backend_pid()"
            ).fetchall()

    assert held
    assert "AccessExclusiveLock" not in {row["mode"] for row in held}


def test_start_gives_up_soon_when_the_column_is_missing(database, monkeypatch):
    from psycopg.errors import LockNotAvailable

    with started(database):
        pass
    database.conn.execute("ALTER TABLE nm_users DROP COLUMN issuer")
    monkeypatch.setattr(central_store, "SCHEMA_LOCK_TIMEOUT", "300ms")

    with open_reader(database):
        with pytest.raises(LockNotAvailable), started(database):
            pass
        database.conn.execute("SET lock_timeout = '1s'")
        assert database.conn.execute("SELECT count(*) FROM nm_users").fetchone() == (0,)
        assert not has_issuer(database)

    with started(database):
        pass
    assert has_issuer(database)


def test_a_later_attempt_succeeds_and_the_store_stays_in_use(database, monkeypatch):
    from psycopg.errors import LockNotAvailable

    with started(database):
        pass
    database.conn.execute("ALTER TABLE nm_users DROP COLUMN issuer")
    monkeypatch.setattr(central_store, "SCHEMA_LOCK_TIMEOUT", "300ms")
    monkeypatch.setenv("REFINER_AUTH_DB_DSN", with_statement_timeout(database.dsn))
    monkeypatch.setenv("REFINER_AUTH_DB_INIT_ATTEMPTS", "6")
    failed = []
    reader = open_reader(database)
    reader.__enter__()

    def pause(_seconds):
        failed.append(sys.exc_info()[0])
        if len(failed) == 2:
            reader.__exit__(None, None, None)

    monkeypatch.setattr(central_store, "time", SimpleNamespace(sleep=pause))
    store = central_store.create_central_store_from_env()
    try:
        assert failed == [LockNotAvailable, LockNotAvailable]
        assert has_issuer(database)
        store.users.create_user("alice", "a long password")
        assert store.users.verify("alice", "a long password")
    finally:
        store.close()


def test_all_attempts_fail_while_the_table_stays_open(database, monkeypatch):
    from psycopg.errors import LockNotAvailable

    with started(database):
        pass
    database.conn.execute("ALTER TABLE nm_users DROP COLUMN issuer")
    monkeypatch.setattr(central_store, "SCHEMA_LOCK_TIMEOUT", "100ms")
    monkeypatch.setenv("REFINER_AUTH_DB_DSN", with_statement_timeout(database.dsn))
    monkeypatch.setenv("REFINER_AUTH_DB_INIT_ATTEMPTS", "6")
    pauses = []
    monkeypatch.setattr(central_store, "time", SimpleNamespace(sleep=pauses.append))

    with open_reader(database), pytest.raises(LockNotAvailable):
        central_store.create_central_store_from_env()

    assert len(pauses) == 5
    assert not has_issuer(database)
