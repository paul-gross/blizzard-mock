"""Fixture store batches and their persistence ports."""

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Literal, NamedTuple, Protocol

from ..facts import FactRow
from .application import Intention
from .graph_structure import GraphStructure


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
    """A contributor's composing inputs: tenant, apply instant, the answers to its entropy needs (``identities``,
    ``token_hashes``), and ``hub_ids``, the hub's ids as read after config apply.

    What the write phase learned, for the kinds that name other kinds' records: ``issue_ids`` maps an issue key to its
    ledger id ``<owner>/<repo>#<number>``, ``hub_item_chunks`` a hub item key to the chunk the hub minted for it,
    ``hub_item_refs`` a hub item key to its ref in the ``hub`` work source, ``graphs`` a graph name to its effective
    structure, ``project_created`` a project id to its creation instant, and ``source_links`` a (project id, work
    source id) to the earliest instant the link was set. All are read after ``config apply``. ``pulls`` maps a pull
    request's seed key to the number and ``head_sha`` the forge returned as it wrote the pull request."""

    tenant: str
    instant: datetime
    identities: Mapping[tuple[str, str], str]
    token_hashes: Mapping[tuple[str, str], str]
    hub_ids: Mapping[tuple[str, str], str]
    issue_ids: Mapping[str, str] = field(default_factory=dict[str, str])
    hub_item_chunks: Mapping[str, str] = field(default_factory=dict[str, str])
    hub_item_refs: Mapping[str, str] = field(default_factory=dict[str, str])
    graphs: Mapping[str, GraphStructure] = field(default_factory=dict[str, GraphStructure])
    project_created: Mapping[str, datetime] = field(default_factory=dict[str, datetime])
    source_links: Mapping[tuple[str, str], datetime] = field(default_factory=dict[tuple[str, str], datetime])
    pulls: Mapping[str, tuple[int, str]] = field(default_factory=dict[str, tuple[int, str]])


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

    def query_keyed(
        self, table: str, column: str, keys: Collection[str], required: set[str]
    ) -> list[Mapping[str, object]]:
        """``column`` and ``required`` of the tenant's rows of ``table`` whose ``column`` is one of ``keys``, one query
        per batch of keys."""
        ...

    def query_latest_memberships(self) -> list[Mapping[str, object]]: ...

    def query_latest_facts(self, name: str, key: str, required: set[str]) -> list[Mapping[str, object]]: ...

    def has_column(self, table: str, column: str) -> bool: ...

    def validate_fixture_rows(self, rows: Sequence[FactRow]) -> None: ...


class WriteFixtureStore(Protocol):
    def write(self, rows: Sequence[FactRow]) -> None: ...


class ReadFixtureLedger(Protocol):
    def __call__(self, hub_runtime: Path, legacy_tenant: str) -> dict[tuple[str, str, str, str], LedgerEntry]: ...


class WriteFixtureLedger(Protocol):
    def __call__(self, hub_runtime: Path, entries: Sequence[LedgerEntry]) -> None: ...
