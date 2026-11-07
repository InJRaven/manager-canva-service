"""Tests for app/db: schema, migration runner, connection/transaction layer.

No business logic under test here (no stock math/scheduler/reconcile) --
just the access primitives: schema creation, PRAGMAs, BEGIN IMMEDIATE
write transactions, inventory_revision bump, and api_nonces cleanup.
"""

import sqlite3

import pytest

from app.db.connection import (
    bump_inventory_revision,
    cleanup_expired_nonces,
    connect,
    write_txn,
)
from app.db.migrate import apply_schema

EXPECTED_TABLES = {
    "accounts",
    "teams",
    "member_allowlist",
    "order_reservations",
    "invites",
    "inventory_meta",
    "events",
    "audit",
    "api_nonces",
    "event_cursor",
    "schema_version",
}


def _table_names(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()
    return {row[0] for row in rows}


@pytest.fixture
def db_conn(tmp_path):
    """Fresh schema-applied connection backed by a tmp file (so WAL applies)."""
    conn = connect(tmp_path / "test.db")
    apply_schema(conn)
    yield conn
    conn.close()


def test_apply_schema_creates_every_table(db_conn):
    names = _table_names(db_conn)
    missing = EXPECTED_TABLES - names
    assert not missing, f"missing tables: {missing}"


def test_wal_and_foreign_keys_pragmas_set(tmp_path):
    # :memory: silently falls back to "memory" journal mode, so use a real
    # file to actually exercise WAL.
    conn = connect(tmp_path / "pragma.db")
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    finally:
        conn.close()


def test_write_txn_commits_on_success(db_conn):
    with write_txn(db_conn) as conn:
        conn.execute(
            "INSERT INTO accounts (label, storage_state) VALUES (?, ?)",
            ("acc1", "enc-state"),
        )
    rows = db_conn.execute("SELECT label FROM accounts").fetchall()
    assert [r[0] for r in rows] == ["acc1"]


def test_write_txn_rolls_back_on_exception(db_conn):
    with pytest.raises(RuntimeError):
        with write_txn(db_conn) as conn:
            conn.execute(
                "INSERT INTO accounts (label, storage_state) VALUES (?, ?)",
                ("acc_doomed", "enc-state"),
            )
            raise RuntimeError("boom")
    rows = db_conn.execute("SELECT * FROM accounts").fetchall()
    assert rows == []


def test_begin_immediate_atomic_across_connections(tmp_path):
    db_path = tmp_path / "txn.db"
    writer = connect(db_path)
    apply_schema(writer)
    reader = connect(db_path)
    try:
        with pytest.raises(RuntimeError):
            with write_txn(writer) as conn:
                conn.execute(
                    "INSERT INTO accounts (label, storage_state) VALUES (?, ?)",
                    ("acc_doomed", "enc-state"),
                )
                raise RuntimeError("boom")
        # A second, independent connection must see no trace of the
        # rolled-back write -- proves the write_txn was atomic, not just
        # that the same connection's cursor forgot about it.
        count = reader.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]
        assert count == 0
    finally:
        writer.close()
        reader.close()


def test_inventory_revision_bump_increments_monotonically(db_conn):
    values = []
    for _ in range(3):
        with write_txn(db_conn) as conn:
            values.append(bump_inventory_revision(conn))
    assert values == [1, 2, 3]


def test_api_nonces_cleanup_removes_expired_keeps_fresh(db_conn):
    with write_txn(db_conn) as conn:
        conn.execute(
            "INSERT INTO api_nonces (nonce, expires_at) VALUES (?, ?)",
            ("expired-nonce", "2000-01-01T00:00:00+00:00"),
        )
        conn.execute(
            "INSERT INTO api_nonces (nonce, expires_at) VALUES (?, ?)",
            ("fresh-nonce", "2999-01-01T00:00:00+00:00"),
        )
    deleted = cleanup_expired_nonces(db_conn, now="2100-01-01T00:00:00+00:00")
    assert deleted == 1
    remaining = {r[0] for r in db_conn.execute("SELECT nonce FROM api_nonces")}
    assert remaining == {"fresh-nonce"}


def test_foreign_key_violation_raises(db_conn):
    with pytest.raises(sqlite3.IntegrityError):
        with write_txn(db_conn) as conn:
            conn.execute(
                "INSERT INTO teams (account_id, team_name) VALUES (?, ?)",
                (9999, "ghost-team"),
            )


def test_apply_schema_is_idempotent(db_conn):
    # db_conn already had apply_schema run once by the fixture (now ends
    # at version 4 -- MIGRATIONS plus the Python migrations 3 and 4).
    apply_schema(db_conn)
    versions = db_conn.execute("SELECT version FROM schema_version").fetchall()
    assert [v[0] for v in versions] == [1, 2, 3, 4]
