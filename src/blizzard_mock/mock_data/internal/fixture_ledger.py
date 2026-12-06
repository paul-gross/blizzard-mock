"""Read and write the fixture tool's ledger of keys it has applied, each row scoped to the tenant that owns it.

Rows no tenant scopes — forge-store rows and the ``tenant`` rows themselves — carry the tenant id ``''``.
"""

import sqlite3
from collections.abc import Sequence
from pathlib import Path

from ..domain.fixture.persistence import LedgerEntry as LedgerEntry

#: The tenant id of rows that belong to the environment rather than to one tenant.
ENV_GLOBAL = ""

_TABLE = """CREATE TABLE IF NOT EXISTS fixture_keys (
    tenant_id TEXT NOT NULL, kind TEXT NOT NULL, key TEXT NOT NULL, store TEXT NOT NULL,
    minted_id TEXT, after_ref INTEGER, state TEXT NOT NULL CHECK (state IN ('pending', 'done')),
    created_at TEXT NOT NULL, PRIMARY KEY (tenant_id, kind, key, store))"""


LedgerKey = tuple[str, str, str, str]


def _path(hub_runtime: Path) -> Path:
    return hub_runtime / "fixtures" / "ledger.db"


def _legacy(connection: sqlite3.Connection) -> bool:
    columns = {row[1] for row in connection.execute("PRAGMA table_info(fixture_keys)").fetchall()}
    return bool(columns) and "tenant_id" not in columns


def read_ledger(hub_runtime: Path, legacy_tenant: str) -> dict[LedgerKey, LedgerEntry]:
    """Read all identities in one query; an absent ledger is empty.

    A ledger written before rows carried a tenant is read as it stands: its hub rows belong to ``legacy_tenant``
    (the env's first tenant) and its forge rows to no tenant.
    """
    path = _path(hub_runtime)
    if not path.exists():
        return {}

    with sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True) as connection:
        if _legacy(connection):
            rows = connection.execute(
                "SELECT CASE store WHEN 'forge' THEN ? ELSE ? END, kind, key, store, minted_id, after_ref, state, "
                "created_at FROM fixture_keys",
                (ENV_GLOBAL, legacy_tenant),
            ).fetchall()
        else:
            rows = connection.execute(
                "SELECT tenant_id, kind, key, store, minted_id, after_ref, state, created_at FROM fixture_keys"
            ).fetchall()
    entries = [LedgerEntry(*row) for row in rows]
    return {(entry.tenant_id, entry.kind, entry.key, entry.store): entry for entry in entries}


def delete_ledger(hub_runtime: Path) -> None:
    """Delete the ledger file; an absent ledger is already deleted."""
    (hub_runtime / "fixtures" / "ledger.db").unlink(missing_ok=True)


def migrate_ledger(hub_runtime: Path, legacy_tenant: str) -> None:
    """Give a ledger written before rows carried a tenant its tenant column, in one transaction; otherwise a no-op."""
    path = _path(hub_runtime)
    if not path.exists():
        return
    connection = sqlite3.connect(path, isolation_level=None)
    try:
        connection.execute("BEGIN IMMEDIATE")
        try:
            if _legacy(connection):
                connection.execute("ALTER TABLE fixture_keys RENAME TO fixture_keys_legacy")
                connection.execute(_TABLE)
                connection.execute(
                    "INSERT INTO fixture_keys SELECT CASE store WHEN 'forge' THEN ? ELSE ? END, kind, key, store, "
                    "minted_id, after_ref, state, created_at FROM fixture_keys_legacy",
                    (ENV_GLOBAL, legacy_tenant),
                )
                connection.execute("DROP TABLE fixture_keys_legacy")
            connection.execute("COMMIT")
        except BaseException:
            connection.execute("ROLLBACK")
            raise
    finally:
        connection.close()


def acknowledge(
    hub_runtime: Path,
    tenant_id: str,
    kind: str,
    key: str,
    created_at: str,
    store: str = "hub",
    *,
    minted_id: str | None,
    after_ref: int | None = None,
) -> None:
    """Record one effect, in a transaction separate from the remote call: confirmed under ``minted_id``, or, with
    none, ``pending`` under the hub counter ``after_ref`` read before a hub item's POST."""
    state = "done" if minted_id is not None else "pending"
    record_entries(hub_runtime, [LedgerEntry(tenant_id, kind, key, store, minted_id, after_ref, state, created_at)])


def record_entries(hub_runtime: Path, entries: Sequence[LedgerEntry]) -> None:
    """Commit a batch of pending or confirmed identities independently of the target store."""
    if not entries:
        return
    path = _path(hub_runtime)
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as connection:
        connection.execute(_TABLE)
        connection.executemany(
            """INSERT INTO fixture_keys VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(tenant_id, kind, key, store) DO UPDATE SET minted_id=excluded.minted_id,
            after_ref=excluded.after_ref, state=excluded.state, created_at=excluded.created_at""",
            [(e.tenant_id, e.kind, e.key, e.store, e.minted_id, e.after_ref, e.state, e.created_at) for e in entries],
        )
