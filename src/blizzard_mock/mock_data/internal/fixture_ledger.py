"""Read the fixture tool's ledger without initializing it."""

import sqlite3
from collections.abc import Sequence
from pathlib import Path

from ..domain.fixture.persistence import LedgerEntry as LedgerEntry


def read_ledger(hub_runtime: Path) -> dict[tuple[str, str, str], LedgerEntry]:
    """Read all identities in one query; an absent ledger is empty."""
    path = hub_runtime / "fixtures" / "ledger.db"
    if not path.exists():
        return {}

    with sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True) as connection:
        rows = connection.execute(
            "SELECT kind, key, store, minted_id, after_ref, state, created_at FROM fixture_keys"
        ).fetchall()
    entries = [LedgerEntry(*row) for row in rows]
    return {(entry.kind, entry.key, entry.store): entry for entry in entries}


def delete_ledger(hub_runtime: Path) -> None:
    """Delete the ledger file; an absent ledger is already deleted."""
    (hub_runtime / "fixtures" / "ledger.db").unlink(missing_ok=True)


def acknowledge(hub_runtime: Path, kind: str, key: str, created_at: str, store: str = "hub", *, minted_id: str) -> None:
    """Record one confirmed effect, in a transaction separate from the remote call."""
    record_entries(hub_runtime, [LedgerEntry(kind, key, store, minted_id, None, "done", created_at)])


def record_entries(hub_runtime: Path, entries: Sequence[LedgerEntry]) -> None:
    """Commit a batch of pending or confirmed identities independently of the target store."""
    if not entries:
        return
    path = hub_runtime / "fixtures" / "ledger.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as connection:
        connection.execute(
            """CREATE TABLE IF NOT EXISTS fixture_keys (
            kind TEXT NOT NULL, key TEXT NOT NULL, store TEXT NOT NULL,
            minted_id TEXT, after_ref INTEGER, state TEXT NOT NULL CHECK (state IN ('pending', 'done')),
            created_at TEXT NOT NULL, PRIMARY KEY (kind, key, store))"""
        )
        connection.executemany(
            """INSERT INTO fixture_keys VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(kind, key, store) DO UPDATE SET minted_id=excluded.minted_id,
            after_ref=excluded.after_ref, state=excluded.state, created_at=excluded.created_at""",
            [(e.kind, e.key, e.store, e.minted_id, e.after_ref, e.state, e.created_at) for e in entries],
        )
