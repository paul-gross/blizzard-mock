"""Fixture store batches and their persistence ports."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal, NamedTuple, Protocol

from ..facts import FactRow
from .application import Intention


@dataclass(frozen=True)
class LedgerEntry:
    tenant_id: str
    kind: str
    key: str
    store: str
    minted_id: str | None
    after_ref: int | None
    state: Literal["pending", "done"]
    created_at: str


@dataclass(frozen=True)
class StoreBatch:
    rows: Sequence[FactRow]
    entries: Sequence[LedgerEntry]


class EntropyNeed(NamedTuple):
    """A record's need for a minted id (``id_prefix``, empty when none) and a never-issued token hash."""

    kind: str
    key: str
    id_prefix: str
    token: bool


@dataclass(frozen=True)
class StoreInputs:
    """What the engine hands every contributor when composing: the tenant, apply instant, and resolved values.

    ``identities`` and ``token_hashes`` answer the contributors' entropy needs; ``hub_ids`` holds the hub's ids read
    after config apply, so a row may name a record created by the same apply.
    """

    tenant: str
    instant: datetime
    identities: Mapping[tuple[str, str], str]
    token_hashes: Mapping[tuple[str, str], str]
    hub_ids: Mapping[tuple[str, str], str]


class StoreContributor(Protocol):
    """A kind's share of the store write: the intention kinds it owns, its entropy needs, and its rows and ledger."""

    @property
    def kinds(self) -> frozenset[str]: ...

    def entropy(
        self,
        intentions: Sequence[Intention],
        tenant: str,
        ledger: Mapping[tuple[str, str, str, str], LedgerEntry],
    ) -> tuple[EntropyNeed, ...]: ...

    def compose(
        self,
        intentions: Sequence[Intention],
        ledger: Mapping[tuple[str, str, str, str], LedgerEntry],
        inputs: StoreInputs,
    ) -> StoreBatch: ...


class ReadFixtureStore(Protocol):
    def query_tables(self, columns: Mapping[str, set[str]]) -> dict[str, list[Mapping[str, object]]]: ...

    def query_latest_memberships(self) -> list[Mapping[str, object]]: ...

    def has_column(self, table: str, column: str) -> bool: ...

    def validate_fixture_rows(self, rows: Sequence[FactRow]) -> None: ...


class WriteFixtureStore(Protocol):
    def write(self, rows: Sequence[FactRow]) -> None: ...


class ReadFixtureLedger(Protocol):
    def __call__(self, hub_runtime: Path, legacy_tenant: str) -> dict[tuple[str, str, str, str], LedgerEntry]: ...


class WriteFixtureLedger(Protocol):
    def __call__(self, hub_runtime: Path, entries: Sequence[LedgerEntry]) -> None: ...
