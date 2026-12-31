"""Real, empty user stores for the account tests: the file store, and PostgreSQL on request.

Set ``REFINER_TEST_POSTGRES_DSN`` to a disposable database to run the tests on
PostgreSQL as well; its ``public`` schema is wiped before every test.
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from refiner import refiner_web
from refiner.runtime import central_store

STORES = ["file", "postgres"]


class Accounts:
    """A user store, a direct look at what it holds, and the audit entries written beside it."""

    def __init__(self, users, pool=None):
        self.users = users
        self.pool = pool
        self.audit = []

    def get(self, name):
        if self.pool:
            with self.pool.connection() as conn:
                row = conn.execute("SELECT * FROM nm_users WHERE username = %s", (name,)).fetchone()
            return dict(row) if row else None
        entry = self.users.users.get(name)
        return dict(entry) if entry else None

    def names(self):
        if self.pool:
            with self.pool.connection() as conn:
                rows = conn.execute("SELECT username FROM nm_users ORDER BY username").fetchall()
            return [row["username"] for row in rows]
        return sorted(self.users.users)

    def clear(self, name, field):
        if self.pool:
            with self.pool.connection() as conn:
                conn.execute(f"UPDATE nm_users SET {field} = NULL WHERE username = %s", (name,))
        else:
            del self.users.users[name][field]


@contextmanager
def open_accounts(kind, tmp_path):
    if kind == "file":
        yield Accounts(refiner_web.UserStore(str(tmp_path / "users.json")))
        return
    dsn = os.getenv("REFINER_TEST_POSTGRES_DSN", "").strip()
    if not dsn:
        pytest.skip("REFINER_TEST_POSTGRES_DSN is not set")
    from psycopg.rows import dict_row
    from psycopg_pool import ConnectionPool

    with ConnectionPool(dsn, min_size=2, max_size=4, kwargs={"row_factory": dict_row}, open=True) as pool:
        with pool.connection() as conn:
            conn.execute("DROP SCHEMA IF EXISTS public CASCADE")
            conn.execute("CREATE SCHEMA public")
            for statement in central_store.SCHEMA_STATEMENTS:
                if "TABLE IF NOT EXISTS nm_users (" in statement or "ALTER TABLE nm_users" in statement:
                    conn.execute(statement)
        yield Accounts(central_store.PostgresUserStore(SimpleNamespace(pool=pool)), pool)
