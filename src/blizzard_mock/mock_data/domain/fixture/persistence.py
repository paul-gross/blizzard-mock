"""Fixture store batches and their persistence ports."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from ..facts import FactRow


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
