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
