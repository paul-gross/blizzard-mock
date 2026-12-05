"""Read the fixture tool's ledger without initializing it."""

import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Literal


@dataclass(frozen=True)
class LedgerEntry:
    kind: str
    key: str
    store: str
    minted_id: str | None
    after_ref: int | None
    state: Literal["pending", "done"]
    created_at: str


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


def acknowledge(hub_runtime: Path, kind: str, key: str, created_at: str, store: str = "hub", *, minted_id: str) -> None:
    """Record one confirmed effect, in a transaction separate from the remote call."""
    path = hub_runtime / "fixtures" / "ledger.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as connection:
        connection.execute(
            """CREATE TABLE IF NOT EXISTS fixture_keys (
            kind TEXT NOT NULL, key TEXT NOT NULL, store TEXT NOT NULL,
            minted_id TEXT, after_ref INTEGER, state TEXT NOT NULL CHECK (state IN ('pending', 'done')),
            created_at TEXT NOT NULL, PRIMARY KEY (kind, key, store))"""
        )
        connection.execute(
            """INSERT INTO fixture_keys VALUES (?, ?, ?, ?, NULL, 'done', ?)
            ON CONFLICT(kind, key, store) DO UPDATE SET minted_id=excluded.minted_id,
            after_ref=NULL, state='done', created_at=excluded.created_at""",
            (kind, key, store, minted_id, created_at),
        )
