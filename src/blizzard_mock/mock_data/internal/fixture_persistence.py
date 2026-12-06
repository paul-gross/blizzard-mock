"""Persistence boundary for fixture batches."""

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from ..domain.fixture.persistence import StoreBatch, WriteFixtureLedger, WriteFixtureStore
from .fixture_ledger import record_entries


def write_fixture_batch(
    runtime: Path,
    store: WriteFixtureStore,
    batch: StoreBatch,
    *,
    ledger: WriteFixtureLedger = record_entries,
    after_pending: Callable[[], None] = lambda: None,
    after_store_commit: Callable[[], None] = lambda: None,
) -> None:
    """Persist reserved identities, then the store transaction, then its acknowledgements."""
    if not batch.rows:
        if batch.entries:
            ledger(runtime, [replace(entry, state="done") for entry in batch.entries])
        return
    ledger(runtime, [replace(entry, state="pending") for entry in batch.entries])
    after_pending()
    store.write(batch.rows)
    after_store_commit()
    ledger(runtime, [replace(entry, state="done") for entry in batch.entries])
