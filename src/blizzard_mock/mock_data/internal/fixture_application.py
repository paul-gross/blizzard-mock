"""Compose read-only fixture planning against a fenced feature environment."""

import hashlib
import json
import random
import re
import secrets
import sqlite3
import tomllib
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from dataclasses import field as default
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol, cast

from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError

from blizzard_mock.clock import SystemClock
from blizzard_mock.setting_names import HUB_CONFIG_FILE, HUB_DB_URL, SettingConflict

from ..domain.facts import FactRow
from ..domain.fixture.activity import (
    ActivityHandler,
    ActivityRecords,
    WorkRef,
    hub_item_chunks,
    issue_ids,
)
from ..domain.fixture.activity.self_runner import (
    MirrorInputs,
    SelfRunnerWriter,
    brake_rows,
    compose_mirrors,
    needs_brake,
)
from ..domain.fixture.application import (
    ApplicationPlan,
    ApplicationRefusal,
    Document,
    Intention,
    KindHandler,
    plan_application,
    validate_application,
)
from ..domain.fixture.backlog import (
    FORGE_KINDS,
    BacklogHandler,
    BacklogSnapshot,
    ForgeItem,
    HubItemSnapshot,
    HubWorkItem,
    SeedResult,
    shell_references,
)
from ..domain.fixture.codebase import CodebaseHandler, HistoryForge
from ..domain.fixture.garden_records import GardenRecords
from ..domain.fixture.garden_run_rows import (
    GARDEN_DELIVER,
    FindingPlacement,
    PlacedFact,
    RunPlacement,
    fact_rows,
    finding_row,
    link_rows,
    run_rows,
)
from ..domain.fixture.gardening import GardeningHandler, GardeningSnapshot
from ..domain.fixture.graph_structure import GraphEdge, GraphNode, GraphStructure
from ..domain.fixture.graphs import GraphHandler
from ..domain.fixture.models import ShellFixture
from ..domain.fixture.persistence import (
    ReadFixtureStore,
    StoreBatch,
    StoreContributor,
    StoreInputs,
    WriteFixtureStore,
)
from ..domain.fixture.prefix import prefix_fixtures
from ..domain.fixture.records import compose_store_batch, entropy_requests
from ..domain.fixture.runner_records import RunnersRecords
from ..domain.fixture.runners import RunnersHandler
from ..domain.fixture.shell import ShellHandler, ShellSnapshot
from ..domain.fixture.shell_records import ShellRecords
from ..domain.fixture.tenant import TenantRecord, TenantSelection, absent_tenant_snapshot, select_tenant
from ..domain.ids import mint
from ..domain.schema_contract import SchemaDriftError
from ..domain.seeding import ROLES_TABLE, SeedIntegrityError
from .fixture_activity import StoreActivityReader
from .fixture_backlog_writer import Confirmed, Record, write_forge_items, write_hub_items, write_pulls
from .fixture_environment import FixtureEnvironment, resolve_environment
from .fixture_forge import FixtureForge, ForgeRepository
from .fixture_forge_plan import plan_forge_repositories
from .fixture_hub import (
    HubRefusal,
    HubSnapshot,
    MintedHubItem,
    TenantNameRefused,
    create_tenant,
    list_open_tenants,
    post_hub_item,
    read_graph_structures,
    read_graphs,
    read_hub,
    read_hub_ids,
    read_identity,
    read_offline_cutoff,
    write_hub,
)
from .fixture_ledger import ENV_GLOBAL, LedgerEntry, LedgerKey, acknowledge, migrate_ledger, read_ledger, record_entries
from .fixture_loader import FixtureRefusal, parse_fixture
from .fixture_locations import fixture_locations
from .fixture_persistence import write_fixture_batch
from .fixture_runners import StoreRunnersReader
from .fixture_self_runner import (
    ReadSelfRunnerAccess,
    SelfRunnerAccess,
    open_read_self_runner,
    open_write_self_runner,
)
from .reflected_store import ReflectedStore, create_seed_engine

_STORE_CONTRIBUTORS: tuple[StoreContributor, ...] = (
    ShellRecords(),
    GardenRecords(),
    RunnersRecords(),
    ActivityRecords(),
)
_STORE_KINDS = frozenset(kind for contributor in _STORE_CONTRIBUTORS for kind in contributor.kinds)


class ReadForge(HistoryForge, Protocol):
    def lookup(self, owner: str, name: str) -> ForgeRepository | None: ...

    def seed_batch(self, items: Sequence[Mapping[str, object]], *, check: bool) -> Sequence[SeedResult]: ...


class Forge(ReadForge, Protocol):
    def create(self, owner: str, name: str, branch: str, *, at: datetime) -> None: ...


class Acknowledge(Protocol):
    def __call__(
        self,
        hub_runtime: Path,
        tenant_id: str,
        kind: str,
        key: str,
        created_at: str,
        store: str = "hub",
        *,
        minted_id: str | None,
        after_ref: int | None = None,
    ) -> None: ...


Ledger = dict[LedgerKey, LedgerEntry]


@dataclass(frozen=True)
class ReadStoreAccess:
    reader: ReadFixtureStore
    close: Callable[[], None]


@dataclass(frozen=True)
class StoreAccess:
    reader: ReadFixtureStore
    writer: WriteFixtureStore
    close: Callable[[], None]


class WriteBatch(Protocol):
    def __call__(
        self,
        runtime: Path,
        store: WriteFixtureStore,
        batch: StoreBatch,
        *,
        after_pending: Callable[[], None],
        after_store_commit: Callable[[], None],
    ) -> None: ...


class _ReadStore:
    def __init__(self, store: ReadFixtureStore) -> None:
        self._store = store

    def query_tables(self, columns: Mapping[str, set[str]]) -> dict[str, list[Mapping[str, object]]]:
        return self._store.query_tables(columns)

    def query_keyed(
        self, table: str, column: str, keys: Collection[str], required: set[str]
    ) -> list[Mapping[str, object]]:
        return self._store.query_keyed(table, column, keys, required)

    def query_latest_memberships(self) -> list[Mapping[str, object]]:
        return self._store.query_latest_memberships()

    def query_latest_facts(self, name: str, key: str, required: set[str]) -> list[Mapping[str, object]]:
        return self._store.query_latest_facts(name, key, required)

    def has_column(self, table: str, column: str) -> bool:
        return self._store.has_column(table, column)

    def validate_fixture_rows(self, rows: Sequence[FactRow]) -> None:
        self._store.validate_fixture_rows(rows)


def _open_store(environment: FixtureEnvironment, tenant: str, writable: bool) -> ReflectedStore:
    runtime = environment.hub_runtime
    try:
        raw = HUB_DB_URL.read(environment.variables)
        config = HUB_CONFIG_FILE.resolve(runtime)
    except SettingConflict as exc:
        raise ApplicationRefusal(str(exc)) from None
    if raw is None and config.exists():
        with config.open("rb") as file:
            raw = tomllib.load(file).get("db_url")
    database = make_url(raw).database if raw else str(runtime / "data" / "hub.db")
    if not database:
        raise ApplicationRefusal("invalid hub database path")
    path = Path(database)
    if not path.is_file():
        raise ApplicationRefusal(f"required hub database does not exist: {path}")
    mode = "rw" if writable else "ro"
    store = ReflectedStore(
        create_seed_engine(f"sqlite:///{path.resolve().as_uri()}?mode={mode}&uri=true"), tenant=tenant
    ).prepare()
    return store


def _open_read_store(environment: FixtureEnvironment, tenant: str) -> ReadStoreAccess:
    store = _open_store(environment, tenant, False)
    return ReadStoreAccess(_ReadStore(store), store.dispose)


def _open_write_store(environment: FixtureEnvironment, tenant: str) -> StoreAccess:
    store = _open_store(environment, tenant, True)
    return StoreAccess(_ReadStore(store), store, store.dispose)


@dataclass(frozen=True)
class ReadCollaborators:
    resolve_environment: Callable[[str, Path], FixtureEnvironment]
    read_identity: Callable[[str], list[TenantRecord]]
    list_tenants: Callable[[str], list[TenantRecord]]
    read_hub: Callable[[str, str], HubSnapshot]
    read_hub_ids: Callable[[str, str, set[str]], dict[tuple[str, str], str]]
    read_ledger: Callable[[Path, str], Ledger]
    forge: Callable[[FixtureEnvironment, str], ReadForge]
    open_store: Callable[[FixtureEnvironment, str], ReadStoreAccess] = _open_read_store
    read_graphs: Callable[[str, str, frozenset[str]], dict[str, str]] = read_graphs
    read_offline_cutoff: Callable[[str], int] = read_offline_cutoff
    read_graph_structures: Callable[[str, str, frozenset[str]], dict[str, GraphStructure]] = read_graph_structures
    open_self_runner: Callable[[FixtureEnvironment], ReadSelfRunnerAccess] = open_read_self_runner


@dataclass(frozen=True)
class Collaborators:
    resolve_environment: Callable[[str, Path], FixtureEnvironment]
    read_identity: Callable[[str], list[TenantRecord]]
    list_tenants: Callable[[str], list[TenantRecord]]
    read_hub: Callable[[str, str], HubSnapshot]
    read_hub_ids: Callable[[str, str, set[str]], dict[tuple[str, str], str]]
    create_tenant: Callable[[str, str], str]
    write_hub: Callable[[str, str, str, object], None]
    read_ledger: Callable[[Path, str], Ledger]
    migrate_ledger: Callable[[Path, str], None]
    acknowledge: Acknowledge
    forge: Callable[[FixtureEnvironment, str], Forge]
    after_pending: Callable[[], None] = lambda: None
    after_store_commit: Callable[[], None] = lambda: None
    open_store: Callable[[FixtureEnvironment, str], ReadStoreAccess] = _open_read_store
    open_write_store: Callable[[FixtureEnvironment, str], StoreAccess] = _open_write_store
    write_batch: WriteBatch = write_fixture_batch
    post_hub_item: Callable[[str, str, str, Mapping[str, object]], MintedHubItem] = post_hub_item
    read_graphs: Callable[[str, str, frozenset[str]], dict[str, str]] = read_graphs
    read_offline_cutoff: Callable[[str], int] = read_offline_cutoff
    read_graph_structures: Callable[[str, str, frozenset[str]], dict[str, GraphStructure]] = read_graph_structures
    open_self_runner: Callable[[FixtureEnvironment], ReadSelfRunnerAccess] = open_read_self_runner
    open_write_self_runner: Callable[[FixtureEnvironment], SelfRunnerAccess] = open_write_self_runner


def _collaborators() -> Collaborators:
    return Collaborators(
        resolve_environment,
        read_identity,
        list_open_tenants,
        read_hub,
        read_hub_ids,
        create_tenant,
        write_hub,
        read_ledger,
        migrate_ledger,
        acknowledge,
        FixtureForge,
    )


def _read_collaborators() -> ReadCollaborators:
    return ReadCollaborators(
        resolve_environment, read_identity, list_open_tenants, read_hub, read_hub_ids, read_ledger, FixtureForge
    )


def _reads(collaborators: Collaborators) -> ReadCollaborators:
    return ReadCollaborators(
        collaborators.resolve_environment,
        collaborators.read_identity,
        collaborators.list_tenants,
        collaborators.read_hub,
        collaborators.read_hub_ids,
        collaborators.read_ledger,
        collaborators.forge,
        collaborators.open_store,
        collaborators.read_graphs,
        collaborators.read_offline_cutoff,
        collaborators.read_graph_structures,
        collaborators.open_self_runner,
    )


def workspace_root(start: Path) -> Path:
    """Find the same workspace configuration that winter discovers from cwd."""
    for path in (start.resolve(), *start.resolve().parents):
        if (path / ".winter" / "config.toml").is_file():
            return path
    raise FixtureRefusal("no winter workspace found from current directory")


def _documents(paths: Sequence[Path], environment: FixtureEnvironment) -> list[Document]:
    files: list[Path] = []
    for path in paths:
        if path.is_dir():
            files.extend(sorted(path.glob("*.yaml")))
        else:
            files.append(path)
    if not files:
        raise FixtureRefusal("no fixture YAML files supplied")
    documents: list[Document] = []
    for path in files:
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            raise FixtureRefusal(f"{path}: cannot read fixture") from None
        fixture = parse_fixture(text, str(path), environment.variables)
        locations = fixture_locations(text, str(path))

        def line_for(parts: tuple[str | int, ...], lines: dict[tuple[str | int, ...], int] = locations.lines) -> int:
            while parts not in lines and parts:
                parts = parts[:-1]
            return lines.get(parts, 1)

        documents.append(Document(str(path), fixture, line_for))
    return documents


class _Reader:
    """Snapshots the selected tenant, or what an absent tenant would hold once created."""

    def __init__(
        self,
        environment: FixtureEnvironment,
        collaborators: ReadCollaborators,
        tenant_id: str | None,
        ledger: Ledger,
        instant: datetime,
    ) -> None:
        self.environment = environment
        self.collaborators = collaborators
        self.tenant_id = tenant_id
        self.ledger = ledger
        self.identities: dict[tuple[str, str], str] = {}
        self.store: ReadStoreAccess | None = None
        self.hub: HubSnapshot | None = None
        self.instant = instant
        #: The env's runner, which reads nothing until a chunk names ``self``.
        self.self_runner = collaborators.open_self_runner(environment)

    def read_hub(self) -> HubSnapshot:
        """The selected tenant's snapshot, read once per plan."""
        assert self.tenant_id is not None
        if self.hub is None:
            self.hub = self.collaborators.read_hub(self.environment.hub_url, self.tenant_id)
        return self.hub

    def open_store(self) -> ReadFixtureStore:
        """The selected tenant's store, opened once per plan and closed with it."""
        assert self.tenant_id is not None
        if self.store is None:
            self.store = self.collaborators.open_store(self.environment, self.tenant_id)
        return self.store.reader

    def graphs(self, names: frozenset[str] = frozenset()) -> Mapping[str, str]:
        if self.tenant_id is None:
            return {}
        return self.collaborators.read_graphs(self.environment.hub_url, self.tenant_id, names)

    def graph_structures(self, names: frozenset[str]) -> Mapping[str, GraphStructure]:
        """The structure of each named effective graph the tenant holds; none for an absent tenant."""
        if self.tenant_id is None:
            return {}
        return self.collaborators.read_graph_structures(self.environment.hub_url, self.tenant_id, names)

    def project_ids(self) -> dict[str, str]:
        """The tenant's project ids by slug, also kept for the store write's references."""
        assert self.tenant_id is not None
        found = self.collaborators.read_hub_ids(self.environment.hub_url, self.tenant_id, {"project"})
        self.identities.update(found)
        return {key: value for (kind, key), value in found.items() if kind == "project"}

    def offline_cutoff(self) -> int:
        return self.collaborators.read_offline_cutoff(self.environment.hub_url)

    def runners(self) -> StoreRunnersReader:
        return StoreRunnersReader(
            instant=self.instant,
            tenant=lambda: self.tenant_id,
            ledger=lambda: self.ledger,
            store=self.open_store,
            projects=self.project_ids,
            cutoff=self.offline_cutoff,
        )

    def activity(self) -> StoreActivityReader:
        def config() -> Mapping[str, object]:
            return self.read_hub().config

        def forge() -> ReadForge:
            return self.collaborators.forge(self.environment, self.environment.forge_url)

        def source_ids() -> Mapping[str, str]:
            assert self.tenant_id is not None
            found = self.collaborators.read_hub_ids(self.environment.hub_url, self.tenant_id, {"source"})
            return {key: value for (kind, key), value in found.items() if kind == "source"}

        return StoreActivityReader(
            instant=self.instant,
            tenant=lambda: self.tenant_id,
            ledger=lambda: self.ledger,
            store=self.open_store,
            config=config,
            graphs=self.graph_structures,
            sources=source_ids,
            forge=forge,
            projects=self.project_ids,
            self_runner=lambda: self.self_runner.reader,
        )

    def snapshot(self, keys: frozenset[tuple[str, str]]) -> ShellSnapshot:
        if self.tenant_id is None:
            return absent_tenant_snapshot()
        hub = self.read_hub()
        for forge in cast(list[dict[str, object]], hub.config.get("forges", [])):
            for field in ("api_base", "web_base"):
                value = forge.get(field)
                if isinstance(value, str) and value:
                    self.environment.validate_forge_url(value)
        if keys:
            kinds = {kind for kind, _ in keys} - {"person", "invitation"}
            if "project" in kinds:
                kinds.add("source")
            if kinds:
                self.identities.update(self.collaborators.read_hub_ids(self.environment.hub_url, self.tenant_id, kinds))
        store_ids = {
            (entry.kind, entry.key): entry.minted_id
            for entry in self.ledger.values()
            if entry.tenant_id == self.tenant_id
            and entry.store == "hub"
            and entry.minted_id
            and entry.kind in {"person", "invitation"}
        }
        users: list[Mapping[str, object]] = []
        role_ids: dict[str, str] = {}
        memberships: list[Mapping[str, object]] = []
        invitations: list[Mapping[str, object]] = []
        if any(kind in {"person", "invitation"} for kind, _ in keys):
            store = self.open_store()
            columns: dict[str, set[str]] = {}
            if any(kind == "person" for kind, _ in keys):
                columns["users"] = {"id", "username", "display_name", "email", "created_at"}
            if any(kind == "invitation" for kind, _ in keys):
                columns["invitations"] = {
                    "invitation_id",
                    "tenant_id",
                    "email",
                    "role",
                    "token_hash",
                    "created_by",
                    "created_at",
                    "expires_at",
                }
            elif any(entry.kind == "person" and entry.state == "pending" for entry in self.ledger.values()) and (
                store.has_column("invitations", "invitation_id")
            ):
                columns["invitations"] = {"invitation_id", "tenant_id"}
            rows = store.query_tables(columns)
            users = rows.get("users", [])
            invitations = rows.get("invitations", [])
            if "users" in columns:
                for column in ("role", "set_at", "set_by"):
                    if not store.has_column("membership_facts", column):
                        raise ApplicationRefusal(f"schema drift: membership_facts missing {column}")
                memberships = store.query_latest_memberships()
            placeholder = self.instant
            shapes: list[FactRow] = []
            if "users" in columns:
                shapes.extend(
                    [
                        FactRow(
                            "users",
                            {"id": "", "username": "", "display_name": "", "email": "", "created_at": placeholder},
                        ),
                        FactRow(
                            "membership_facts",
                            {
                                "tenant_id": self.tenant_id,
                                "user_id": "",
                                "role": "",
                                "set_at": placeholder,
                                "set_by": "operator",
                            },
                        ),
                    ]
                )
                if store.has_column("grant_facts", "role_id"):
                    shapes.append(
                        FactRow(
                            "grant_facts",
                            {
                                "tenant_id": self.tenant_id,
                                "holder_kind": "user",
                                "holder_id": "",
                                "project_id": None,
                                "role_id": "",
                                "set_at": placeholder,
                                "set_by": "operator",
                            },
                        )
                    )
            if any(kind == "invitation" for kind, _ in keys):
                shapes.append(
                    FactRow(
                        "invitations",
                        {
                            "invitation_id": "",
                            "tenant_id": self.tenant_id,
                            "email": "",
                            "role": "",
                            "token_hash": "",
                            "created_by": "operator",
                            "created_at": placeholder,
                            "expires_at": placeholder,
                            **({"role_id": ""} if store.has_column("invitations", "role_id") else {}),
                        },
                    )
                )
            store.validate_fixture_rows(shapes)
            if store.has_column(ROLES_TABLE, "builtin"):
                role_ids = {
                    str(row["builtin"]): str(row["role_id"])
                    for row in store.query_tables({ROLES_TABLE: {"role_id", "builtin"}}).get(ROLES_TABLE, [])
                    if row["builtin"] is not None
                }
        present_ids = {str(row["id"]) for row in users} | {str(row["invitation_id"]) for row in invitations}
        self.identities.update({("secret", name): name for name, retired in hub.secrets.items() if not retired})
        return ShellSnapshot(
            hub.config,
            frozenset(str(item["slug"]) for item in hub.credentials if not item.get("retired", False)),
            frozenset(name for name, retired in hub.secrets.items() if not retired),
            frozenset(
                (entry.kind, entry.key)
                for entry in self.ledger.values()
                if entry.tenant_id == self.tenant_id
                and entry.state == "done"
                and entry.store == "hub"
                and (
                    self.identities.get((entry.kind, entry.key)) == entry.minted_id
                    or ((entry.kind, entry.key) in store_ids and entry.minted_id in present_ids)
                )
                and entry.minted_id is not None
            ),
            frozenset(name for name, retired in hub.secrets.items() if retired),
            frozenset({"hub"} if ("source", "hub") in self.identities else ()),
            tuple(users),
            tuple(memberships),
            tuple(invitations),
            store_ids,
            {
                (entry.kind, entry.key): entry.created_at
                for entry in self.ledger.values()
                if entry.tenant_id == self.tenant_id and entry.store == "hub"
            },
            {
                (entry.kind, entry.key): entry.minted_id
                for entry in self.ledger.values()
                if entry.tenant_id == self.tenant_id
                and entry.store == "hub"
                and entry.state == "pending"
                and entry.minted_id is not None
            },
            self.instant,
            role_ids,
        )


@dataclass(frozen=True)
class _GardenHistory:
    """The runs, findings and proposal links the store holds for a gardening apply's recorded keys."""

    runs: Mapping[str, Mapping[str, object]] = default(default_factory=dict[str, Mapping[str, object]])
    findings: Mapping[str, Mapping[str, object]] = default(default_factory=dict[str, Mapping[str, object]])
    set_chunks: Mapping[str, str] = default(default_factory=dict[str, str])
    links: Mapping[str, Sequence[str]] = default(default_factory=dict[str, Sequence[str]])


def _history_skeleton(tenant: str, at: datetime) -> list[FactRow]:
    """One row of each table a run or finding writes, to preflight its shape against the live store."""
    placement = RunPlacement(
        key="",
        chunk_id="",
        graph=GraphStructure(
            "", "", "", (GraphNode("", "", "hub", "worker", (("", ""),), GARDEN_DELIVER),), (GraphEdge("", "", "done"),)
        ),
        project_id="",
        urgency_id="",
        scope_id="",
        scope_slug="",
        routine="",
        routine_name="",
        mode="full",
        measurement=None,
        at=at,
    )
    rows = [
        *run_rows(placement, ()),
        finding_row(FindingPlacement("", "", "", "", "", "", "", "")),
        *fact_rows([PlacedFact("", "add", at)]),
        *link_rows("", [""]),
    ]
    return [FactRow(row.table, {**row.values, "tenant_id": tenant}) for row in rows]


def _read_history(store: ReadFixtureStore, records: Sequence[LedgerEntry], proposals: set[str]) -> _GardenHistory:
    chunk_ids = {cast(str, entry.minted_id) for entry in records if entry.kind == "run"}
    finding_ids = {cast(str, entry.minted_id) for entry in records if entry.kind == "finding"}
    chunks = {str(row["chunk_id"]): row for row in store.query_keyed("chunks", "chunk_id", chunk_ids, {"minted_at"})}
    refs = {
        str(row["ref"]): str(row["chunk_id"])
        for row in store.query_keyed("chunk_work_refs", "chunk_id", set(chunks), {"source", "ref"})
        if row["source"] == "hub"
    }
    items = {
        refs[str(row["ref"])]: row
        for row in store.query_keyed(
            "work_items", "ref", set(refs), {"source", "routine_name", "scope_slug", "run_mode"}
        )
        if row["source"] == "hub"
    }
    held_sets = store.query_keyed("finding_sets", "chunk_id", set(chunks), {"finding_set_id", "measurement"})
    sets = {str(row["finding_set_id"]): str(row["chunk_id"]) for row in held_sets}
    set_facts = sorted(
        store.query_keyed("finding_facts", "finding_set_id", set(sets), {"id", "kind", "finding_id"}),
        key=lambda row: cast(int, row["id"]),
    )
    runs: dict[str, Mapping[str, object]] = {}
    for chunk_id, row in chunks.items():
        item = items.get(chunk_id, {})
        empty: Mapping[str, object] = {}
        held_set = next((held for held in held_sets if held["chunk_id"] == chunk_id), empty)
        runs[chunk_id] = {
            "routine": item.get("routine_name"),
            "scope": item.get("scope_slug"),
            "mode": item.get("run_mode"),
            "at": row["minted_at"],
            "measurement": held_set.get("measurement"),
            "operations": [
                (fact["kind"], fact["finding_id"])
                for fact in set_facts
                if fact["finding_set_id"] == held_set.get("finding_set_id")
            ],
        }
    columns = {"id", "kind", "recorded_at", "note", "actor", "proposal_id", "superseded_by", "finding_set_id"}
    chains = sorted(
        store.query_keyed("finding_facts", "finding_id", finding_ids, columns), key=lambda row: cast(int, row["id"])
    )
    named = {str(row["finding_set_id"]) for row in chains if row["finding_set_id"] is not None} - set(sets)
    sets.update(
        {
            str(row["finding_set_id"]): str(row["chunk_id"])
            for row in store.query_keyed("finding_sets", "finding_set_id", named, {"chunk_id"})
        }
    )
    findings = {
        str(row["finding_id"]): {
            "class": row["class"],
            "locus": row["locus"],
            "summary": row["summary"],
            "routine": row["routine_name"],
            "scope": row["scope_slug"],
            "facts": [fact for fact in chains if fact["finding_id"] == row["finding_id"]],
        }
        for row in store.query_keyed(
            "findings", "finding_id", finding_ids, {"class", "locus", "summary", "routine_name", "scope_slug"}
        )
    }
    links: dict[str, list[str]] = {}
    for row in store.query_keyed("garden_proposal_findings", "proposal_id", proposals, {"finding_id"}):
        links.setdefault(str(row["proposal_id"]), []).append(str(row["finding_id"]))
    return _GardenHistory(runs, findings, sets, links)


class _GardenReader:
    def __init__(self, reader: _Reader) -> None:
        self.reader = reader

    def snapshot(self, keys: frozenset[tuple[str, str]]) -> GardeningSnapshot:
        reader = self.reader
        tenant = reader.tenant_id
        config = reader.read_hub().config if tenant is not None else absent_tenant_snapshot().config
        projects = (
            reader.collaborators.read_hub_ids(reader.environment.hub_url, tenant, {"project"})
            if tenant is not None
            else {}
        )
        reader.identities.update(projects)
        entries = [entry for entry in reader.ledger.values() if entry.tenant_id == tenant and entry.store == "hub"]
        proposal_entries = [entry for entry in entries if entry.kind == "proposal" and entry.minted_id]
        people = {entry.key: entry.minted_id for entry in entries if entry.kind == "person" and entry.minted_id}
        proposals: dict[str, Mapping[str, object]] = {}
        closures: dict[str, Mapping[str, object]] = {}
        users: list[Mapping[str, object]] = []
        history = _GardenHistory()
        records = [entry for entry in entries if entry.kind in {"run", "finding"} and entry.minted_id]
        if tenant is not None and any(kind in {"proposal", "run", "finding"} for kind, _ in keys):
            store = reader.open_store()
            rows = store.query_tables(
                {
                    "garden_proposals": {
                        "proposal_id",
                        "tenant_id",
                        "project_id",
                        "routine_name",
                        "class",
                        "title",
                        "body",
                        "created_at",
                    },
                    "garden_proposal_closures": {
                        "proposal_id",
                        "tenant_id",
                        "closure",
                        "item_outcome",
                        "closed_by",
                        "closed_at",
                    },
                    "users": {"id", "username"},
                }
            )
            store.validate_fixture_rows(
                [
                    FactRow(
                        "garden_proposals",
                        {
                            "proposal_id": "",
                            "tenant_id": tenant,
                            "project_id": "",
                            "origin": "routine-run",
                            "routine_name": "",
                            "created_by": None,
                            "class": "",
                            "title": "",
                            "body": "",
                            "created_at": reader.instant,
                            "source_artifact_id": None,
                            "ref": None,
                        },
                    ),
                    FactRow(
                        "garden_proposal_closures",
                        {
                            "proposal_id": "",
                            "tenant_id": tenant,
                            "closure": "",
                            "reason": None,
                            "closed_by": "",
                            "closed_at": reader.instant,
                            "item_outcome": None,
                            "source": None,
                            "ref": None,
                        },
                    ),
                ]
            )
            proposals = {str(row["proposal_id"]): row for row in rows["garden_proposals"]}
            closures = {str(row["proposal_id"]): row for row in rows["garden_proposal_closures"]}
            if any(kind in {"run", "finding"} for kind, _ in keys):
                store.validate_fixture_rows(_history_skeleton(tenant, reader.instant))
                history = _read_history(store, records, set(proposals))
            users = rows["users"]
            user_ids = {str(row["id"]) for row in users}
            people = {key: value for key, value in people.items() if value in user_ids}
        graphs = reader.graphs()
        routines = cast(list[Mapping[str, object]], config.get("routines", []))
        return GardeningSnapshot(
            config=config,
            graphs=graphs,
            graph_structures=reader.graph_structures(
                frozenset(str(row["graph_name"]) for row in routines if row.get("graph_name") in graphs)
                | frozenset(name for kind, name in keys if kind == "routine-graph" and name in graphs)
            )
            if any(kind == "run" for kind, _ in keys)
            else {},
            record_ids={
                (entry.kind, entry.key): cast(str, entry.minted_id) for entry in records if entry.state == "done"
            },
            record_pending={
                (entry.kind, entry.key): cast(str, entry.minted_id) for entry in records if entry.state == "pending"
            },
            record_times={(entry.kind, entry.key): entry.created_at for entry in records},
            runs=history.runs,
            findings=history.findings,
            set_chunks=history.set_chunks,
            links=history.links,
            proposals=proposals,
            closures=closures,
            person_ids=people,
            project_ids={key: value for (kind, key), value in projects.items() if kind == "project"},
            ledger_ids={entry.key: cast(str, entry.minted_id) for entry in proposal_entries if entry.state == "done"},
            pending_ids={
                entry.key: cast(str, entry.minted_id) for entry in proposal_entries if entry.state == "pending"
            },
            ledger_times={entry.key: entry.created_at for entry in proposal_entries},
            instant=reader.instant,
            users=users,
            pending_routine_names={
                tuple(json.loads(entry.key)): entry.minted_id
                for entry in entries
                if entry.kind == "routine-name" and entry.state == "pending" and entry.minted_id is not None
            },
        )


class _BacklogReader:
    """Resolves a backlog's references through the same apply first, then the env, and checks it with the forge."""

    def __init__(self, reader: _Reader, documents: Sequence[Document], prefix: str) -> None:
        self._reader = reader
        self._documents = documents
        self._prefix = prefix
        self._forge: ReadForge | None = None

    def _client(self) -> ReadForge:
        if self._forge is None:
            environment = self._reader.environment
            self._forge = self._reader.collaborators.forge(environment, environment.forge_url)
        return self._forge

    def snapshot(self, repositories: frozenset[str], people: frozenset[str]) -> BacklogSnapshot:
        reader = self._reader
        declared_repositories, declared_people = shell_references(
            prefix_fixtures([document.fixture for document in self._documents], self._prefix)
        )
        resolved = {slug: declared_repositories[slug] for slug in repositories if slug in declared_repositories}
        usernames = {key: declared_people[key] for key in people if key in declared_people}
        if reader.tenant_id is not None and repositories - resolved.keys():
            for record in cast(list[dict[str, object]], reader.read_hub().config.get("repositories", [])):
                slug = str(record.get("slug"))
                if slug in repositories and slug not in resolved:
                    resolved[slug] = f"{record.get('owner')}/{record.get('repo')}"
        recorded = {
            entry.key: entry.minted_id
            for entry in reader.ledger.values()
            if reader.tenant_id is not None
            and entry.tenant_id == reader.tenant_id
            and entry.kind == "person"
            and entry.store == "hub"
            and entry.key in people - usernames.keys()
            and entry.minted_id is not None
        }
        if recorded:
            users = reader.open_store().query_tables({"users": {"id", "username"}})["users"]
            by_id = {str(row["id"]): str(row["username"]) for row in users}
            usernames.update({key: by_id[user] for key, user in recorded.items() if user in by_id})
        absent = frozenset(
            full
            for slug, full in resolved.items()
            if slug in declared_repositories and self._client().lookup(*full.split("/", 1)) is None
        )
        return BacklogSnapshot(
            resolved,
            usernames,
            {
                (entry.kind, entry.key): entry
                for entry in reader.ledger.values()
                if entry.tenant_id == ENV_GLOBAL and entry.store == "forge" and entry.kind in FORGE_KINDS
            },
            reader.instant,
            absent,
        )

    def check(self, items: Sequence[ForgeItem]) -> Sequence[SeedResult]:
        return self._client().seed_batch(items, check=True)

    def hub_items(self, keys: frozenset[str]) -> HubItemSnapshot:
        reader = self._reader
        fixtures = prefix_fixtures([document.fixture for document in self._documents], self._prefix)
        shells = [fixture for fixture in fixtures if isinstance(fixture, ShellFixture)]
        declared_projects = {record.slug for shell in shells for record in shell.projects}
        declared_urgencies = {record.slug for shell in shells for record in shell.urgencies}
        projects: dict[str, str | None] = {}
        urgencies: dict[str, str | None] = {}
        if reader.tenant_id is None:
            config = absent_tenant_snapshot().config
            declared_projects.update(str(item["slug"]) for item in cast(list[dict[str, object]], config["projects"]))
            declared_urgencies.update(str(item["slug"]) for item in cast(list[dict[str, object]], config["urgencies"]))
            ledger: dict[str, LedgerEntry] = {}
        else:
            ids = reader.collaborators.read_hub_ids(
                reader.environment.hub_url, reader.tenant_id, {"project", "urgency"}
            )
            projects.update({slug: identity for (kind, slug), identity in ids.items() if kind == "project"})
            urgencies.update({slug: identity for (kind, slug), identity in ids.items() if kind == "urgency"})
            ledger = {
                entry.key: entry
                for entry in reader.ledger.values()
                if entry.tenant_id == reader.tenant_id and entry.kind == "hub_item" and entry.store == "hub"
            }
        projects.update({slug: None for slug in declared_projects if slug not in projects})
        urgencies.update({slug: None for slug in declared_urgencies if slug not in urgencies})
        if not keys & ledger.keys():
            return HubItemSnapshot(projects, urgencies, ledger)
        rows = reader.open_store().query_tables(
            {
                "work_items": {"source", "ref", "project_id", "title", "body", "stated_priority"},
                "chunk_work_refs": {"chunk_id", "source", "ref"},
                "chunks": {"chunk_id", "urgency_id"},
            }
        )
        chunks = {str(row["ref"]): str(row["chunk_id"]) for row in rows["chunk_work_refs"] if row["source"] == "hub"}
        chunk_urgencies = {str(row["chunk_id"]): row["urgency_id"] for row in rows["chunks"]}
        items: list[HubWorkItem] = []
        for row in rows["work_items"]:
            if row["source"] != "hub":
                continue
            chunk = chunks.get(str(row["ref"]))
            urgency = chunk_urgencies.get(chunk) if chunk is not None else None
            priority = row["stated_priority"]
            items.append(
                HubWorkItem(
                    str(row["ref"]),
                    str(row["project_id"]),
                    str(row["title"]),
                    str(row["body"]),
                    str(priority) if priority is not None else None,
                    chunk,
                    str(urgency) if urgency is not None else None,
                )
            )
        return HubItemSnapshot(projects, urgencies, ledger, tuple(items))


def _next_hub_ref(store: ReadFixtureStore) -> int:
    """The ref the tenant's ``hub`` source mints next; a tenant that never minted one starts at 1."""
    rows = store.query_tables({"work_item_sequence": {"source", "next_ref"}})["work_item_sequence"]
    return next((int(cast(int, row["next_ref"])) for row in rows if row["source"] == "hub"), 1)


def _handlers(
    reader: _Reader,
    documents: Sequence[Document],
    prefix: str,
    environment: FixtureEnvironment,
    collaborators: ReadCollaborators,
    instant: datetime,
    seed: int = 1,
) -> dict[str, KindHandler]:
    """Every applied kind's handler, each reading through its own port over the one plan's reader."""
    people = {
        prefix + person.key: prefix + person.username
        for document in documents
        if document.fixture.kind == "shell"
        for person in document.fixture.people
    }
    handlers: dict[str, KindHandler] = {
        "shell": ShellHandler(reader),
        "runners": RunnersHandler(reader.runners()),
        "activity": ActivityHandler(reader.activity(), seed),
        "graphs": GraphHandler(reader, inventory_unknown=reader.tenant_id is None),
        "backlog": BacklogHandler(_BacklogReader(reader, documents, prefix)),
        "gardening": GardeningHandler(_GardenReader(reader), seed, graph_inventory_unknown=reader.tenant_id is None),
    }
    if any(document.fixture.kind == "codebase" for document in documents):
        handlers["codebase"] = CodebaseHandler(collaborators.forge(environment, environment.forge_url), people, instant)
    return handlers


@dataclass(frozen=True)
class _Loaded:
    """The parsed input and the env state every plan of one run is built from."""

    environment: FixtureEnvironment
    documents: list[Document]
    first: TenantRecord
    ledger: Ledger
    selection: TenantSelection


@dataclass(frozen=True)
class _Prepared:
    plan: ApplicationPlan
    identities: dict[tuple[str, str], str]
    repositories: tuple[tuple[Intention, bool, bool], ...]
    store: ReadStoreAccess | None
    writer: WriteFixtureStore | None
    runner: ReadSelfRunnerAccess
    #: The env runner's writer, which only an apply opens.
    runner_writer: SelfRunnerWriter | None

    def close(self) -> None:
        if self.store is not None:
            self.store.close()
        self.runner.close()


def _load(
    paths: Sequence[Path], env: str, workspace: Path, prefix: str, tenant: str | None, collaborators: ReadCollaborators
) -> _Loaded:
    environment = collaborators.resolve_environment(env, workspace)
    documents = _documents(paths, environment)
    for document in documents:
        if document.fixture.kind == "shell":
            fixture = document.fixture
            for index, forge in enumerate(fixture.forges):
                for field in ("api_base", "web_base"):
                    value = getattr(forge, field)
                    if value:
                        try:
                            environment.validate_forge_url(value)
                        except ValueError:
                            raise ApplicationRefusal(
                                f"{document.location(('forges', index, field))}: unsafe forge endpoint"
                            ) from None
    instant = datetime.now(UTC)
    validate_application(
        documents,
        _handlers(
            _Reader(environment, collaborators, None, {}, instant),
            documents,
            prefix,
            environment,
            collaborators,
            instant,
        ),
        prefix,
    )
    first = collaborators.read_identity(environment.hub_url)[0]
    ledger = collaborators.read_ledger(environment.hub_runtime, first.tenant_id)
    open_tenants = collaborators.list_tenants(environment.hub_url) if tenant is not None else []
    return _Loaded(environment, documents, first, ledger, select_tenant(tenant, first, open_tenants, ledger.values()))


def _plan(
    loaded: _Loaded,
    tenant_id: str | None,
    prefix: str,
    collaborators: ReadCollaborators,
    instant: datetime,
    *,
    seed: int = 1,
    open_write_store: Callable[[FixtureEnvironment, str], StoreAccess] | None = None,
    open_write_runner: Callable[[FixtureEnvironment], SelfRunnerAccess] | None = None,
) -> _Prepared:
    writers: list[WriteFixtureStore] = []
    runner_writers: list[SelfRunnerWriter] = []
    if open_write_runner is not None:

        def open_runner_for_apply(environment: FixtureEnvironment) -> ReadSelfRunnerAccess:
            access = open_write_runner(environment)
            runner_writers.append(access.writer)
            return ReadSelfRunnerAccess(access.reader, access.close)

        collaborators = replace(collaborators, open_self_runner=open_runner_for_apply)
    if open_write_store is not None:

        def open_for_apply(environment: FixtureEnvironment, tenant: str) -> ReadStoreAccess:
            access = open_write_store(environment, tenant)
            writers.append(access.writer)
            return ReadStoreAccess(access.reader, access.close)

        collaborators = replace(collaborators, open_store=open_for_apply)
    reader = _Reader(
        loaded.environment,
        collaborators,
        tenant_id,
        loaded.ledger,
        instant,
    )
    try:
        plan = plan_application(
            loaded.documents,
            _handlers(reader, loaded.documents, prefix, loaded.environment, collaborators, instant, seed),
            prefix,
        )
        repositories: tuple[tuple[Intention, bool, bool], ...] = ()
        if prefix:
            forge = collaborators.forge(loaded.environment, loaded.environment.forge_url)
            plan, repositories = plan_forge_repositories(plan, forge.lookup, loaded.ledger)
        tenant = loaded.selection.intention()
        if tenant is not None:
            plan = ApplicationPlan((tenant, *plan.intentions), plan.differences)
        return _Prepared(
            plan,
            reader.identities,
            tuple(repositories),
            reader.store,
            writers[0] if writers else None,
            reader.self_runner,
            runner_writers[0] if runner_writers else None,
        )
    except BaseException:
        if reader.store is not None:
            reader.store.close()
        reader.self_runner.close()
        raise


def check_fixtures(
    paths: Sequence[Path],
    env: str,
    workspace: Path,
    prefix: str = "",
    tenant: str | None = None,
    *,
    seed: int = 1,
    collaborators: ReadCollaborators | None = None,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> ApplicationPlan:
    """Parse the complete input and build a plan without any write capability; an absent tenant is planned as
    created, never created."""
    reads = collaborators or _read_collaborators()
    try:
        loaded = _load(paths, env, workspace, prefix, tenant, reads)
        prepared = _plan(loaded, loaded.selection.tenant_id, prefix, reads, now(), seed=seed)
        try:
            return prepared.plan
        finally:
            prepared.close()
    except (SchemaDriftError, SQLAlchemyError) as exc:
        raise ApplicationRefusal(str(exc)) from None


class ApplyFailure(RuntimeError):
    """A remote effect or its durable acknowledgement failed."""


class FixtureExit(Exception):
    """A fixture operation's failure as its exit code: 2 refused before any write, 4 failed after writes began."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


FixtureOperation = Callable[[Sequence[Path], str, Path, str, str | None], ApplicationPlan]


def run_fixture_operation(
    operation: FixtureOperation,
    paths: Sequence[Path],
    env: str,
    workspace: Path,
    prefix: str = "",
    tenant: str | None = None,
) -> ApplicationPlan:
    """Run a check or an apply, mapping each failure it raises to :class:`FixtureExit`."""
    try:
        return operation(paths, env, workspace, prefix, tenant)
    except ApplyFailure as exc:
        raise FixtureExit(4, str(exc)) from None
    except sqlite3.Error:
        raise FixtureExit(2, "cannot read fixture ledger") from None
    except (ValueError, OSError) as exc:
        raise FixtureExit(2, str(exc)) from None


def apply_fixtures(
    paths: Sequence[Path],
    env: str,
    workspace: Path,
    prefix: str = "",
    tenant: str | None = None,
    *,
    seed: int = 1,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    collaborators: Collaborators | None = None,
) -> ApplicationPlan:
    """Finish all read-only planning before sending any effects.

    An absent tenant is planned against its known initial state before creation. Its graph inventory is unknown until
    created and recorded, when it is planned again against the real tenant; that plan is the one written.
    """
    collaborators = collaborators or _collaborators()
    reads = _reads(collaborators)
    instant = now()
    try:
        loaded = _load(paths, env, workspace, prefix, tenant, reads)
        prepared = _plan(
            loaded,
            loaded.selection.tenant_id,
            prefix,
            reads,
            instant,
            seed=seed,
            open_write_store=collaborators.open_write_store,
            open_write_runner=collaborators.open_write_self_runner,
        )
    except (SchemaDriftError, SQLAlchemyError) as exc:
        raise ApplicationRefusal(str(exc)) from None
    environment, selection = loaded.environment, loaded.selection
    timestamp = instant.isoformat()
    migrated = False

    def migrate() -> None:
        nonlocal migrated
        if not migrated:
            collaborators.migrate_ledger(environment.hub_runtime, loaded.first.tenant_id)
            migrated = True

    def record(
        tenant_id: str, kind: str, key: str, store: str = "hub", *, minted_id: str | None, after_ref: int | None = None
    ) -> None:
        migrate()
        collaborators.acknowledge(
            environment.hub_runtime, tenant_id, kind, key, timestamp, store, minted_id=minted_id, after_ref=after_ref
        )

    try:
        target = selection.tenant_id
        if target is None:
            assert selection.name is not None
            try:
                target = collaborators.create_tenant(environment.hub_url, selection.name)
            except TenantNameRefused:
                raise
            except ValueError as exc:
                raise ApplyFailure(str(exc)) from None
        try:
            if selection.name is not None and selection.owes_row:
                record(ENV_GLOBAL, "tenant", selection.name, minted_id=target)
            if selection.action == "create":
                prepared = _plan(
                    loaded, target, prefix, reads, instant, seed=seed, open_write_store=collaborators.open_write_store
                )
            _write(prepared, loaded, target, instant, record, migrate, collaborators)
        except (
            ValueError,
            OSError,
            sqlite3.Error,
            SQLAlchemyError,
            SchemaDriftError,
            SeedIntegrityError,
            RuntimeError,
        ) as exc:
            raise ApplyFailure(str(exc)) from None
        return prepared.plan
    finally:
        prepared.close()


def _instant(value: object) -> datetime:
    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _store_inputs(
    base: StoreInputs,
    loaded: _Loaded,
    tenant: str,
    intentions: Sequence[Intention],
    written: Mapping[tuple[str, str], str],
    collaborators: Collaborators,
) -> StoreInputs:
    """``base`` with what the write phase learned for the chunks the plan writes: issue ids, hub items' chunks, graph
    structures, and the project and source-link instants a mint instant is held against; each read after
    ``config apply``."""
    held = loaded.ledger.values()
    issues = {key: ledger_id for key, ledger_id in issue_ids(held).items() if "#" in ledger_id}
    chunks = hub_item_chunks(held, tenant)
    for (kind, key), minted_id in written.items():
        (issues if kind == "issue" else chunks)[key] = minted_id
    writing = [item for item in intentions if item.kind == "chunk" and "graph" in item.context]
    runs = [item for item in intentions if item.kind == "run" and item.action == "create"]
    names = frozenset(str(item.context["graph"]) for item in [*writing, *runs])
    work = {ref.key for item in writing for ref in cast(Sequence[WorkRef], item.context["work"])}
    graphs = collaborators.read_graph_structures(loaded.environment.hub_url, tenant, names) if names else {}
    project_ids = {identity for (kind, _), identity in base.hub_ids.items() if kind == "project"}
    created: dict[str, datetime] = {}
    links: dict[tuple[str, str], datetime] = {}
    hub_refs: dict[str, str] = {}
    scopes: dict[tuple[str, str], str] = {}
    if names and project_ids:
        access = collaborators.open_store(loaded.environment, tenant)
        try:
            if runs:
                for row in access.reader.query_tables({"scopes": {"scope_id", "slug", "project_id"}})["scopes"]:
                    scopes[(str(row["project_id"]), str(row["slug"]))] = str(row["scope_id"])
            items = {chunk: key for key, chunk in chunks.items() if key in work}
            for row in access.reader.query_keyed(
                "chunk_work_refs", "chunk_id", set(items), {"chunk_id", "source", "ref"}
            ):
                if row["source"] == "hub":
                    hub_refs[items[str(row["chunk_id"])]] = str(row["ref"])
            for row in access.reader.query_keyed("projects", "project_id", project_ids, {"created_at"}):
                created[str(row["project_id"])] = _instant(row["created_at"])
            for row in access.reader.query_keyed(
                "project_source_link_facts", "project_id", project_ids, {"work_source_id", "linked", "set_at"}
            ):
                key = (str(row["project_id"]), str(row["work_source_id"]))
                at = _instant(row["set_at"])
                if row["linked"] and (key not in links or at < links[key]):
                    links[key] = at
        finally:
            access.close()
    if names:
        ids = collaborators.read_hub_ids(loaded.environment.hub_url, tenant, {"project", "source", "urgency"})
        base = replace(base, hub_ids={**base.hub_ids, **ids})
    return replace(
        base,
        issue_ids=issues,
        hub_item_chunks=chunks,
        hub_item_refs=hub_refs,
        graphs=graphs,
        project_created=created,
        source_links=links,
        scopes=scopes,
    )


def _write(
    prepared: _Prepared,
    loaded: _Loaded,
    tenant: str,
    instant: datetime,
    write_record: Record,
    migrate: Callable[[], None],
    collaborators: Collaborators,
) -> None:
    environment, plan = loaded.environment, prepared.plan
    written: dict[tuple[str, str], str] = {}
    # Ordered before every other effect; nothing waits for a runner tick already past its brake check.
    if needs_brake(plan.intentions) and not prepared.runner.reader.paused():
        assert prepared.runner_writer is not None
        prepared.runner_writer.write(brake_rows(instant))

    def record(
        tenant_id: str, kind: str, key: str, store: str = "hub", *, minted_id: str | None, after_ref: int | None = None
    ) -> None:
        write_record(tenant_id, kind, key, store, minted_id=minted_id, after_ref=after_ref)
        if minted_id is not None and kind == "hub_item":
            written[(kind, key)] = minted_id

    sections = {
        "forge": "forges",
        "credential": "credentials",
        "source": "work_sources",
        "repository": "repositories",
        "project": "projects",
        "urgency": "urgencies",
    }
    document: dict[str, object] = {"version": 3}
    config_items: list[Intention] = []
    requests = entropy_requests(_STORE_CONTRIBUTORS, plan.intentions, tenant, loaded.ledger)
    minted = {
        (need.kind, need.key): mint(need.id_prefix, SystemClock(), random.SystemRandom())
        for need in requests
        if need.id_prefix
    }
    token_hashes = {
        (need.kind, need.key): hashlib.sha256(secrets.token_bytes(32)).hexdigest() for need in requests if need.token
    }
    hub_ids = dict(prepared.identities)
    for item in plan.intentions:
        if item.kind in _STORE_KINDS or item.kind in {
            "forge_repository",
            "codebase",
            "tenant",
            "hub_item",
            "scope",
            "routine",
            "cadence",
            *FORGE_KINDS,
        }:
            continue
        if item.kind == "secret":
            if item.action == "create":
                collaborators.write_hub(environment.hub_url, tenant, "/api/secrets", dict(item.value))
            if item.action in {"create", "adopt"}:
                record(tenant, item.kind, item.key, minted_id=item.key)
        elif item.action == "adopt":
            identity = prepared.identities.get((item.kind, item.key))
            if identity is None:
                raise HubRefusal(f"hub identity missing for {item.kind} {item.key}")
            record(tenant, item.kind, item.key, minted_id=identity)
        elif item.action in {"create", "adopt-default"} and item.kind in sections:
            section = sections[item.kind]
            value = dict(item.value)
            if item.kind == "project" and item.action == "create" and "name" not in value:
                value["name"] = item.key
            cast(list[object], document.setdefault(section, [])).append(value)
            config_items.append(item)
        elif item.action == "edit" and item.kind == "settings":
            cast(dict[str, object], document.setdefault("settings", {})).update(item.value)
        elif item.action == "edit" and item.kind == "urgency_order":
            document.update(item.value)
    if len(document) > 1:
        collaborators.write_hub(environment.hub_url, tenant, "/api/config/apply", document)
        read_ids = collaborators.read_hub_ids(environment.hub_url, tenant, {item.kind for item in config_items})
        hub_ids.update(read_ids)
        for item in config_items:
            identity = read_ids.get((item.kind, item.key))
            if identity is None:
                raise HubRefusal(f"hub identity missing for {item.kind} {item.key}")
            record(tenant, item.kind, item.key, minted_id=identity)
    stood_in = [item for item in plan.intentions if item.kind == "codebase" and item.action == "create"]
    if stood_in:
        forge = collaborators.forge(environment, environment.forge_url)
        for item in stood_in:
            forge.seed_history(
                str(item.context["owner"]),
                str(item.context["repo"]),
                str(item.context["base_branch"]),
                cast(list[dict[str, object]], item.value["history"]),
            )
    for item in plan.intentions:
        if item.kind == "graph" and item.action == "create":
            collaborators.write_hub(environment.hub_url, tenant, "/api/graphs", dict(item.value))
    garden_document: dict[str, object] = {"version": 3}
    routine_repairs: list[Intention] = []
    for item in plan.intentions:
        if item.kind in {"scope", "routine", "cadence"} and item.action == "create":
            value = dict(item.value)
            value.setdefault("project", item.context["project"])
            if (
                item.kind == "routine"
                and item.context.get("synthetic_slug")
                and not re.fullmatch(r"[a-z0-9-]+", item.key)
            ):
                if value.get("name", item.key) != item.key:
                    routine_repairs.append(item)
                value.pop("slug")
                value["name"] = item.key
            cast(list[object], garden_document.setdefault(f"{item.kind}s", [])).append(value)
        elif item.kind == "routine" and item.action in {"recover", "acknowledge"}:
            routine_repairs.append(item)
    reservations = [
        LedgerEntry(
            tenant,
            "routine-name",
            json.dumps([item.context["project"], item.key]),
            "hub",
            str(item.value["name"]),
            None,
            "pending",
            instant.isoformat(),
        )
        for item in routine_repairs
        if item.action == "create"
    ]
    if reservations:
        migrate()
        record_entries(environment.hub_runtime, reservations)
    if len(garden_document) > 1:
        collaborators.write_hub(environment.hub_url, tenant, "/api/config/apply", garden_document)
    if routine_repairs:
        repairs: list[dict[str, object]] = []
        for item in routine_repairs:
            if item.action == "acknowledge":
                continue
            value = {
                "slug": item.key,
                "name": item.value["name"],
                "graph_name": item.value["graph_name"],
                "default_scope_slug": item.value["default_scope_slug"],
                "project": item.context["project"],
            }
            repairs.append(value)
        if repairs:
            collaborators.write_hub(
                environment.hub_url, tenant, "/api/config/apply", {"version": 3, "routines": repairs}
            )
        for item in routine_repairs:
            key = json.dumps([item.context["project"], item.key])
            record(tenant, "routine-name", key, minted_id=str(item.value["name"]))
    if prepared.repositories:
        forge = collaborators.forge(environment, environment.forge_url)
        for item, exists, acknowledged in prepared.repositories:
            if not exists:
                forge.create(
                    str(item.context["owner"]),
                    str(item.context["repo"]),
                    str(item.context["base_branch"]),
                    at=instant,
                )
            if not exists or not acknowledged:
                record(
                    ENV_GLOBAL,
                    "repository",
                    item.key,
                    store="forge",
                    minted_id=f"{item.context['owner']}/{item.context['repo']}",
                )

    def confirm(confirmed: Sequence[Confirmed]) -> None:
        migrate()
        record_entries(
            environment.hub_runtime,
            [
                # Forge rows belong to no tenant.
                LedgerEntry(ENV_GLOBAL, row.kind, row.key, "forge", row.minted_id, None, "done", instant.isoformat())
                for row in confirmed
            ],
        )
        written.update({(row.kind, row.key): row.minted_id for row in confirmed if row.kind == "issue"})

    write_forge_items(plan.intentions, lambda: collaborators.forge(environment, environment.forge_url), confirm)
    pulls = write_pulls(plan.intentions, lambda: collaborators.forge(environment, environment.forge_url))
    opened: list[ReadStoreAccess] = []

    def next_ref() -> int:
        if prepared.store is not None:
            return _next_hub_ref(prepared.store.reader)
        if not opened:
            opened.append(collaborators.open_store(environment, tenant))
        return _next_hub_ref(opened[0].reader)

    def post(project: str, body: Mapping[str, object]) -> str:
        return collaborators.post_hub_item(environment.hub_url, tenant, project, body).chunk_id

    try:
        write_hub_items(plan.intentions, tenant, next_ref, post, record)
    finally:
        for access in opened:
            access.close()

    proposals = [item for item in plan.intentions if item.kind in {"proposal", "finding"}]
    intentions = plan.intentions
    if proposals:
        project_ids = collaborators.read_hub_ids(environment.hub_url, tenant, {"project"})
        person_ids = {
            entry.key: entry.minted_id
            for entry in loaded.ledger.values()
            if entry.tenant_id == tenant and entry.kind == "person" and entry.store == "hub" and entry.minted_id
        }
        for item in plan.intentions:
            if item.kind == "person":
                identity = item.context.get("id") or person_ids.get(item.key) or minted.get(("person", item.key))
                if identity:
                    person_ids[item.key] = str(identity)
        resolved: list[Intention] = []
        for item in plan.intentions:
            if item.kind == "finding" and item.action == "create":
                actors: dict[str, str] = {}
                for key in cast(Sequence[str], item.context["actor_keys"]):
                    actor_id = person_ids.get(key) or cast(Mapping[str, str], item.context["actor_ids"]).get(key)
                    if actor_id is None:
                        raise HubRefusal(f"hub identity missing for person {key}")
                    actors[key] = actor_id
                resolved.append(replace(item, context={**item.context, "actor_ids": actors}))
                continue
            if item.kind != "proposal":
                resolved.append(item)
                continue
            context = dict(item.context)
            if item.action == "create":
                project = str(context["project"])
                project_id = project_ids.get(("project", project))
                if project_id is None:
                    raise HubRefusal(f"hub identity missing for project {project}")
                context["project_id"] = project_id
                actor = context.get("closure_actor_key")
                if actor is not None:
                    actor_id = person_ids.get(str(actor))
                    if actor_id is None:
                        raise HubRefusal(f"hub identity missing for person {actor}")
                    context["closure_actor_id"] = actor_id
            resolved.append(replace(item, context=context))
        intentions = tuple(resolved)
    # Store writes follow config writes, so a row may name a record the same apply created.
    inputs = _store_inputs(
        StoreInputs(tenant, instant, minted, token_hashes, hub_ids, pulls=pulls),
        loaded,
        tenant,
        plan.intentions,
        written,
        collaborators,
    )
    batch = compose_store_batch(_STORE_CONTRIBUTORS, intentions, loaded.ledger, inputs)
    if batch.entries:
        assert prepared.writer is not None
        migrate()
        collaborators.write_batch(
            environment.hub_runtime,
            prepared.writer,
            batch,
            after_pending=collaborators.after_pending,
            after_store_commit=collaborators.after_store_commit,
        )
    # The runner's mirrors follow the hub's rows; each session file lands before the rows naming it.
    mirrors = compose_mirrors(
        plan.intentions,
        MirrorInputs(tenant, instant, loaded.ledger, batch.rows, batch.entries, inputs.graphs, inputs.hub_ids),
    )
    if mirrors.entries:
        assert prepared.runner_writer is not None
        for session_id, content in mirrors.sessions.items():
            prepared.runner_writer.write_session(session_id, content)
        migrate()
        collaborators.write_batch(
            environment.hub_runtime,
            prepared.runner_writer,
            StoreBatch(mirrors.rows, mirrors.entries),
            after_pending=collaborators.after_pending,
            after_store_commit=collaborators.after_store_commit,
        )
