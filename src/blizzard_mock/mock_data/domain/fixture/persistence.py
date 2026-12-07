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


class ForgePull(NamedTuple):
    """A pull request as the forge holds it; ``merge_commit_sha`` is the commit its merge put on the base."""

    number: int
    head_sha: str
    merge_commit_sha: str | None = None


@dataclass(frozen=True)
class StoreInputs:
    """A contributor's composing inputs: tenant, apply instant, the answers to its entropy needs (``identities``,
    ``token_hashes``), ``hub_ids`` as read after config apply, and what the write phase learned for the kinds that name
    other kinds' records."""

    tenant: str
    instant: datetime
    identities: Mapping[tuple[str, str], str]
    token_hashes: Mapping[tuple[str, str], str]
    hub_ids: Mapping[tuple[str, str], str]
    #: An issue key's ledger id ``<owner>/<repo>#<number>``.
    issue_ids: Mapping[str, str] = field(default_factory=dict[str, str])
    #: A hub item key's chunk, as the hub minted it.
    hub_item_chunks: Mapping[str, str] = field(default_factory=dict[str, str])
    #: A hub item key's ref in the ``hub`` work source.
    hub_item_refs: Mapping[str, str] = field(default_factory=dict[str, str])
    #: A graph name's effective structure.
    graphs: Mapping[str, GraphStructure] = field(default_factory=dict[str, GraphStructure])
    #: A project id's creation instant.
    project_created: Mapping[str, datetime] = field(default_factory=dict[str, datetime])
    #: The earliest instant a (project id, work source id) link was set.
    source_links: Mapping[tuple[str, str], datetime] = field(default_factory=dict[tuple[str, str], datetime])
    #: A pull request's seed key's forge answer, as the forge wrote it.
    pulls: Mapping[str, ForgePull] = field(default_factory=dict[str, ForgePull])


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
