import sqlite3
from pathlib import Path

import pytest

from blizzard_mock.mock_data.internal.fixture_ledger import (
    LedgerEntry,
    acknowledge,
    delete_ledger,
    migrate_ledger,
    read_ledger,
)

_LEGACY_ROWS = [
    ("project", "default", "hub", "p_1", None, "done", "2026-01-01"),
    ("issue", "ticket", "forge", "12", None, "done", "2026-01-02"),
    ("hub-item", "ticket", "hub", None, 4, "pending", "2026-01-03"),
]

_LEGACY_ENTRIES = {
    ("first", "project", "default", "hub"): LedgerEntry(
        "first", "project", "default", "hub", "p_1", None, "done", "2026-01-01"
    ),
    ("", "issue", "ticket", "forge"): LedgerEntry("", "issue", "ticket", "forge", "12", None, "done", "2026-01-02"),
    ("first", "hub-item", "ticket", "hub"): LedgerEntry(
        "first", "hub-item", "ticket", "hub", None, 4, "pending", "2026-01-03"
    ),
}


def _legacy_ledger(runtime: Path) -> Path:
    """A ledger written before rows carried a tenant."""
    path = runtime / "fixtures" / "ledger.db"
    path.parent.mkdir(parents=True)
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE fixture_keys (kind TEXT NOT NULL, key TEXT NOT NULL, store TEXT NOT NULL, minted_id TEXT, "
            "after_ref INTEGER, state TEXT NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY (kind, key, store))"
        )
        connection.executemany("INSERT INTO fixture_keys VALUES (?, ?, ?, ?, ?, ?, ?)", _LEGACY_ROWS)
    connection.close()
    return path


def _schema(path: Path) -> tuple[list[str], list[str]]:
    """The ledger table's primary key columns, in key order, and every table name."""
    connection = sqlite3.connect(path)
    try:
        columns = connection.execute("PRAGMA table_info(fixture_keys)").fetchall()
        tables = [str(row[0]) for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    finally:
        connection.close()
    return [str(column[1]) for column in sorted(columns, key=lambda column: column[5]) if column[5]], tables


def test_missing_ledger_does_not_create_anything(tmp_path: Path) -> None:
    runtime = tmp_path / "hub"

    assert read_ledger(runtime, "first") == {}
    migrate_ledger(runtime, "first")
    assert not runtime.exists()


def test_reads_all_identities_and_pending_rows_without_changing_ledger(tmp_path: Path) -> None:
    runtime = tmp_path / "hub"
    path = runtime / "fixtures" / "ledger.db"
    path.parent.mkdir(parents=True)
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE fixture_keys (tenant_id TEXT, kind TEXT, key TEXT, store TEXT, minted_id TEXT, "
            "after_ref INTEGER, state TEXT, created_at TEXT, PRIMARY KEY (tenant_id, kind, key, store))"
        )
        connection.executemany(
            "INSERT INTO fixture_keys VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [("t_1", *_LEGACY_ROWS[0]), ("", *_LEGACY_ROWS[1]), ("t_1", *_LEGACY_ROWS[2])],
        )
    connection.close()
    before = path.read_bytes()

    assert read_ledger(runtime, "first") == {
        ("t_1", "project", "default", "hub"): LedgerEntry(
            "t_1", "project", "default", "hub", "p_1", None, "done", "2026-01-01"
        ),
        ("", "issue", "ticket", "forge"): LedgerEntry("", "issue", "ticket", "forge", "12", None, "done", "2026-01-02"),
        ("t_1", "hub-item", "ticket", "hub"): LedgerEntry(
            "t_1", "hub-item", "ticket", "hub", None, 4, "pending", "2026-01-03"
        ),
    }
    assert path.read_bytes() == before


def test_invalid_existing_ledger_is_not_treated_as_empty(tmp_path: Path) -> None:
    runtime = tmp_path / "hub"
    path = runtime / "fixtures" / "ledger.db"
    path.parent.mkdir(parents=True)
    path.write_text("not a database")
    with pytest.raises(sqlite3.DatabaseError):
        read_ledger(runtime, "first")
    assert path.read_text() == "not a database"


def test_same_key_in_two_tenants_coexists(tmp_path: Path) -> None:
    acknowledge(tmp_path, "t_1", "project", "default", "2026-01-01", minted_id="p_1")
    acknowledge(tmp_path, "t_2", "project", "default", "2026-01-02", minted_id="p_2")

    ledger = read_ledger(tmp_path, "t_1")
    assert ledger[("t_1", "project", "default", "hub")].minted_id == "p_1"
    assert ledger[("t_2", "project", "default", "hub")].minted_id == "p_2"


def test_legacy_ledger_reads_attributed_without_changing_ledger(tmp_path: Path) -> None:
    path = _legacy_ledger(tmp_path)
    before = path.read_bytes()

    assert read_ledger(tmp_path, "first") == _LEGACY_ENTRIES
    assert path.read_bytes() == before


def test_migrate_attributes_legacy_rows_under_tenant_key(tmp_path: Path) -> None:
    path = _legacy_ledger(tmp_path)

    migrate_ledger(tmp_path, "first")

    assert _schema(path) == (["tenant_id", "kind", "key", "store"], ["fixture_keys"])
    assert read_ledger(tmp_path, "ignored") == _LEGACY_ENTRIES


def test_migrate_rolls_back_as_one_transaction(tmp_path: Path) -> None:
    path = _legacy_ledger(tmp_path)
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE fixture_keys_legacy (blocker TEXT)")
    connection.close()
    before = read_ledger(tmp_path, "first")

    with pytest.raises(sqlite3.Error):
        migrate_ledger(tmp_path, "first")

    assert _schema(path) == (["kind", "key", "store"], ["fixture_keys", "fixture_keys_legacy"])
    assert read_ledger(tmp_path, "first") == before


def test_migrate_leaves_a_tenant_ledger_alone(tmp_path: Path) -> None:
    acknowledge(tmp_path, "t_1", "project", "default", "2026-01-01", minted_id="p_1")
    path = tmp_path / "fixtures" / "ledger.db"
    before = path.read_bytes()

    migrate_ledger(tmp_path, "first")

    assert path.read_bytes() == before


def test_delete_ledger_removes_an_existing_ledger_and_accepts_an_absent_one(tmp_path: Path) -> None:
    runtime = tmp_path / "hub"
    path = runtime / "fixtures" / "ledger.db"
    path.parent.mkdir(parents=True)
    path.write_text("ledger")
    delete_ledger(runtime)
    assert not path.exists()
    delete_ledger(runtime)
