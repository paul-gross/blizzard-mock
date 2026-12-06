import sqlite3
from pathlib import Path

import pytest

from blizzard_mock.mock_data.internal.fixture_ledger import LedgerEntry, delete_ledger, read_ledger


def test_missing_ledger_does_not_create_anything(tmp_path: Path) -> None:
    runtime = tmp_path / "hub"

    assert read_ledger(runtime) == {}
    assert not runtime.exists()


def test_reads_all_identities_and_pending_rows_without_changing_ledger(tmp_path: Path) -> None:
    runtime = tmp_path / "hub"
    path = runtime / "fixtures" / "ledger.db"
    path.parent.mkdir(parents=True)
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE fixture_keys (kind TEXT, key TEXT, store TEXT, minted_id TEXT, "
            "after_ref INTEGER, state TEXT, created_at TEXT, PRIMARY KEY (kind, key, store))"
        )
        connection.executemany(
            "INSERT INTO fixture_keys VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                ("project", "default", "hub", "p_1", None, "done", "2026-01-01"),
                ("issue", "ticket", "forge", "12", None, "done", "2026-01-02"),
                ("hub-item", "ticket", "hub", None, 4, "pending", "2026-01-03"),
            ],
        )
    before = path.read_bytes()

    assert read_ledger(runtime) == {
        ("project", "default", "hub"): LedgerEntry("project", "default", "hub", "p_1", None, "done", "2026-01-01"),
        ("issue", "ticket", "forge"): LedgerEntry("issue", "ticket", "forge", "12", None, "done", "2026-01-02"),
        ("hub-item", "ticket", "hub"): LedgerEntry("hub-item", "ticket", "hub", None, 4, "pending", "2026-01-03"),
    }
    assert path.read_bytes() == before


def test_invalid_existing_ledger_is_not_treated_as_empty(tmp_path: Path) -> None:
    runtime = tmp_path / "hub"
    path = runtime / "fixtures" / "ledger.db"
    path.parent.mkdir(parents=True)
    path.write_text("not a database")
    with pytest.raises(sqlite3.DatabaseError):
        read_ledger(runtime)
    assert path.read_text() == "not a database"


def test_delete_ledger_removes_an_existing_ledger_and_accepts_an_absent_one(tmp_path: Path) -> None:
    runtime = tmp_path / "hub"
    path = runtime / "fixtures" / "ledger.db"
    path.parent.mkdir(parents=True)
    path.write_text("ledger")
    delete_ledger(runtime)
    assert not path.exists()
    delete_ledger(runtime)
