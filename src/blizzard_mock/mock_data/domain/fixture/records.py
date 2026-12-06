"""Merge every kind's store contribution into one batch per store."""

from collections.abc import Mapping, Sequence

from ..facts import FactRow
from .application import Intention
from .persistence import EntropyNeed, LedgerEntry, StoreBatch, StoreContributor, StoreInputs


def entropy_requests(
    contributors: Sequence[StoreContributor],
    intentions: Sequence[Intention],
    tenant: str,
    ledger: Mapping[tuple[str, str, str, str], LedgerEntry],
) -> tuple[EntropyNeed, ...]:
    return tuple(need for contributor in contributors for need in contributor.entropy(intentions, tenant, ledger))


def compose_store_batch(
    contributors: Sequence[StoreContributor],
    intentions: Sequence[Intention],
    ledger: Mapping[tuple[str, str, str, str], LedgerEntry],
    inputs: StoreInputs,
) -> StoreBatch:
    rows: list[FactRow] = []
    entries: list[LedgerEntry] = []
    for contributor in contributors:
        batch = contributor.compose(intentions, ledger, inputs)
        rows.extend(batch.rows)
        entries.extend(batch.entries)
    return StoreBatch(rows, entries)
