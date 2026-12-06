"""Compose read-only fixture planning against a fenced feature environment."""

import hashlib
import random
import secrets
import sqlite3
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol, cast

from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError

from blizzard_mock.clock import SystemClock

from ..domain.facts import FactRow
from ..domain.fixture.application import ApplicationPlan, ApplicationRefusal, Document, Intention, plan_application
from ..domain.fixture.persistence import ReadFixtureStore, StoreBatch, WriteFixtureStore
from ..domain.fixture.records import compose_store_batch, entropy_requests
from ..domain.fixture.shell import ShellHandler, ShellSnapshot
from ..domain.ids import mint
from ..domain.schema_contract import SchemaDriftError
from ..domain.seeding import SeedIntegrityError
from .fixture_environment import FixtureEnvironment, resolve_environment
from .fixture_forge import FixtureForge, ForgeRepository
from .fixture_forge_plan import plan_forge_repositories
from .fixture_hub import HubRefusal, HubSnapshot, read_hub, read_hub_ids, write_hub
from .fixture_ledger import LedgerEntry, acknowledge, read_ledger
from .fixture_loader import FixtureRefusal, parse_fixture
from .fixture_locations import fixture_locations
from .fixture_persistence import write_fixture_batch
from .reflected_store import ReflectedStore, create_seed_engine


class ReadForge(Protocol):
    def lookup(self, owner: str, name: str) -> ForgeRepository | None: ...


class Forge(ReadForge, Protocol):
    def create(self, owner: str, name: str, branch: str, *, at: datetime) -> None: ...


class Acknowledge(Protocol):
    def __call__(
        self, hub_runtime: Path, kind: str, key: str, created_at: str, store: str = "hub", *, minted_id: str
    ) -> None: ...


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

    def query_latest_memberships(self) -> list[Mapping[str, object]]:
        return self._store.query_latest_memberships()

    def has_column(self, table: str, column: str) -> bool:
        return self._store.has_column(table, column)

    def validate_fixture_rows(self, rows: Sequence[FactRow]) -> None:
        self._store.validate_fixture_rows(rows)


def _open_store(environment: FixtureEnvironment, tenant: str, writable: bool) -> ReflectedStore:
    runtime = environment.hub_runtime
    raw = environment.variables.get("BZ_HUB_DB_URL")
    config = runtime / "blizzard-hub.toml"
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
    read_hub: Callable[[str], HubSnapshot]
    read_hub_ids: Callable[[str, str, set[str]], dict[tuple[str, str], str]]
    read_ledger: Callable[[Path], dict[tuple[str, str, str], LedgerEntry]]
    forge: Callable[[FixtureEnvironment, str], ReadForge]
    open_store: Callable[[FixtureEnvironment, str], ReadStoreAccess] = _open_read_store


@dataclass(frozen=True)
class Collaborators:
    resolve_environment: Callable[[str, Path], FixtureEnvironment]
    read_hub: Callable[[str], HubSnapshot]
    read_hub_ids: Callable[[str, str, set[str]], dict[tuple[str, str], str]]
    write_hub: Callable[[str, str, str, object], None]
    read_ledger: Callable[[Path], dict[tuple[str, str, str], LedgerEntry]]
    acknowledge: Acknowledge
    forge: Callable[[FixtureEnvironment, str], Forge]
    after_pending: Callable[[], None] = lambda: None
    after_store_commit: Callable[[], None] = lambda: None
    open_store: Callable[[FixtureEnvironment, str], ReadStoreAccess] = _open_read_store
    open_write_store: Callable[[FixtureEnvironment, str], StoreAccess] = _open_write_store
    write_batch: WriteBatch = write_fixture_batch


def _collaborators() -> Collaborators:
    return Collaborators(resolve_environment, read_hub, read_hub_ids, write_hub, read_ledger, acknowledge, FixtureForge)


def _read_collaborators() -> ReadCollaborators:
    return ReadCollaborators(resolve_environment, read_hub, read_hub_ids, read_ledger, FixtureForge)


def _reads(collaborators: Collaborators) -> ReadCollaborators:
    return ReadCollaborators(
        collaborators.resolve_environment,
        collaborators.read_hub,
        collaborators.read_hub_ids,
        collaborators.read_ledger,
        collaborators.forge,
        collaborators.open_store,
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
    def __init__(self, environment: FixtureEnvironment, collaborators: ReadCollaborators, instant: datetime) -> None:
        self.environment = environment
        self.collaborators = collaborators
        self.hub: HubSnapshot | None = None
        self.identities: dict[tuple[str, str], str] = {}
        self.ledger: dict[tuple[str, str, str], LedgerEntry] = {}
        self.store: ReadStoreAccess | None = None
        self.instant = instant

    def snapshot(self, keys: frozenset[tuple[str, str]]) -> ShellSnapshot:
        hub = self.collaborators.read_hub(self.environment.hub_url)
        self.hub = hub
        for forge in cast(list[dict[str, object]], hub.config.get("forges", [])):
            for field in ("api_base", "web_base"):
                value = forge.get(field)
                if isinstance(value, str) and value:
                    self.environment.validate_forge_url(value)
        ledger = self.collaborators.read_ledger(self.environment.hub_runtime)
        self.ledger = ledger
        if keys:
            kinds = {kind for kind, _ in keys} - {"person", "invitation"}
            if "project" in kinds:
                kinds.add("source")
            if kinds:
                self.identities = self.collaborators.read_hub_ids(self.environment.hub_url, hub.tenant_id, kinds)
        store_ids = {
            (entry.kind, entry.key): entry.minted_id
            for entry in ledger.values()
            if entry.store == "hub" and entry.minted_id and entry.kind in {"person", "invitation"}
        }
        users: list[Mapping[str, object]] = []
        memberships: list[Mapping[str, object]] = []
        invitations: list[Mapping[str, object]] = []
        if any(kind in {"person", "invitation"} for kind, _ in keys):
            self.store = self.collaborators.open_store(self.environment, hub.tenant_id)
            store = self.store.reader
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
            elif any(entry.kind == "person" and entry.state == "pending" for entry in ledger.values()) and (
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
                                "tenant_id": hub.tenant_id,
                                "user_id": "",
                                "role": "",
                                "set_at": placeholder,
                                "set_by": "operator",
                            },
                        ),
                    ]
                )
            if any(kind == "invitation" for kind, _ in keys):
                shapes.append(
                    FactRow(
                        "invitations",
                        {
                            "invitation_id": "",
                            "tenant_id": hub.tenant_id,
                            "email": "",
                            "role": "",
                            "token_hash": "",
                            "created_by": "operator",
                            "created_at": placeholder,
                            "expires_at": placeholder,
                        },
                    )
                )
            store.validate_fixture_rows(shapes)
        present_ids = {str(row["id"]) for row in users} | {str(row["invitation_id"]) for row in invitations}
        self.identities.update({("secret", name): name for name, retired in hub.secrets.items() if not retired})
        return ShellSnapshot(
            hub.config,
            frozenset(str(item["slug"]) for item in hub.credentials if not item.get("retired", False)),
            frozenset(name for name, retired in hub.secrets.items() if not retired),
            frozenset(
                (entry.kind, entry.key)
                for entry in ledger.values()
                if entry.state == "done"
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
            {(entry.kind, entry.key): entry.created_at for entry in ledger.values() if entry.store == "hub"},
            {
                (entry.kind, entry.key): entry.minted_id
                for entry in ledger.values()
                if entry.store == "hub" and entry.state == "pending" and entry.minted_id is not None
            },
            self.instant,
        )


@dataclass(frozen=True)
class _Prepared:
    environment: FixtureEnvironment
    plan: ApplicationPlan
    tenant: str
    identities: dict[tuple[str, str], str]
    repositories: tuple[tuple[Intention, bool, bool], ...]
    store: ReadStoreAccess | None
    writer: WriteFixtureStore | None
    ledger: dict[tuple[str, str, str], LedgerEntry]


def _prepare(
    paths: Sequence[Path],
    env: str,
    workspace: Path,
    prefix: str,
    collaborators: ReadCollaborators,
    instant: datetime,
    *,
    open_write_store: Callable[[FixtureEnvironment, str], StoreAccess] | None = None,
) -> _Prepared:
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
    writers: list[WriteFixtureStore] = []
    if open_write_store is not None:

        def open_for_apply(environment: FixtureEnvironment, tenant: str) -> ReadStoreAccess:
            access = open_write_store(environment, tenant)
            writers.append(access.writer)
            return ReadStoreAccess(access.reader, access.close)

        from dataclasses import replace

        collaborators = replace(collaborators, open_store=open_for_apply)
    reader = _Reader(environment, collaborators, instant)
    try:
        plan = plan_application(documents, {"shell": ShellHandler(reader)}, prefix)
        repositories: tuple[tuple[Intention, bool, bool], ...] = ()
        if prefix:
            forge = collaborators.forge(environment, environment.forge_url)
            plan, repositories = plan_forge_repositories(plan, forge.lookup, reader.ledger)
        assert reader.hub is not None
        return _Prepared(
            environment,
            plan,
            reader.hub.tenant_id,
            reader.identities,
            tuple(repositories),
            reader.store,
            writers[0] if writers else None,
            reader.ledger,
        )
    except BaseException:
        if reader.store is not None:
            reader.store.close()
        raise


def check_fixtures(
    paths: Sequence[Path],
    env: str,
    workspace: Path,
    prefix: str = "",
    *,
    collaborators: ReadCollaborators | None = None,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> ApplicationPlan:
    """Parse the complete input and build a plan without any write capability."""
    try:
        prepared = _prepare(paths, env, workspace, prefix, collaborators or _read_collaborators(), now())
        try:
            return prepared.plan
        finally:
            if prepared.store is not None:
                prepared.store.close()
    except (SchemaDriftError, SQLAlchemyError) as exc:
        raise ApplicationRefusal(str(exc)) from None


class ApplyFailure(RuntimeError):
    """A remote effect or its durable acknowledgement failed."""


class FixtureExit(Exception):
    """A fixture operation's failure as its exit code: 2 refused before any write, 4 failed after writes began."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


FixtureOperation = Callable[[Sequence[Path], str, Path, str], ApplicationPlan]


def run_fixture_operation(
    operation: FixtureOperation, paths: Sequence[Path], env: str, workspace: Path, prefix: str = ""
) -> ApplicationPlan:
    """Run a check or an apply, mapping each failure it raises to :class:`FixtureExit`."""
    try:
        return operation(paths, env, workspace, prefix)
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
    *,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    collaborators: Collaborators | None = None,
) -> ApplicationPlan:
    """Finish all read-only planning before sending any effects."""
    collaborators = collaborators or _collaborators()
    instant = now()
    try:
        prepared = _prepare(
            paths,
            env,
            workspace,
            prefix,
            _reads(collaborators),
            instant,
            open_write_store=collaborators.open_write_store,
        )
    except (SchemaDriftError, SQLAlchemyError) as exc:
        raise ApplicationRefusal(str(exc)) from None
    try:
        return _apply_prepared(prepared, collaborators, instant)
    finally:
        if prepared.store is not None:
            prepared.store.close()


def _apply_prepared(prepared: _Prepared, collaborators: Collaborators, instant: datetime) -> ApplicationPlan:
    environment, plan, tenant = prepared.environment, prepared.plan, prepared.tenant
    timestamp = instant.isoformat()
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
    try:
        requests = entropy_requests(plan.intentions, prepared.ledger)
        identities = {
            (kind, key): mint(prefix, SystemClock(), random.SystemRandom())
            for kind, key, prefix, _ in requests
            if prefix
        }
        token_hashes = {
            (kind, key): hashlib.sha256(secrets.token_bytes(32)).hexdigest()
            for kind, key, _, needs_token in requests
            if needs_token
        }
        batch = compose_store_batch(
            plan.intentions,
            prepared.ledger,
            tenant,
            instant,
            identities,
            token_hashes,
        )
        if batch.entries:
            assert prepared.writer is not None
            collaborators.write_batch(
                environment.hub_runtime,
                prepared.writer,
                batch,
                after_pending=collaborators.after_pending,
                after_store_commit=collaborators.after_store_commit,
            )
        for item in plan.intentions:
            if item.kind in {"person", "invitation"}:
                continue
            if item.kind == "forge_repository":
                continue
            if item.kind == "secret":
                if item.action == "create":
                    collaborators.write_hub(environment.hub_url, tenant, "/api/secrets", dict(item.value))
                if item.action in {"create", "adopt"}:
                    collaborators.acknowledge(
                        environment.hub_runtime, item.kind, item.key, timestamp, minted_id=item.key
                    )
            elif item.action == "adopt":
                identity = prepared.identities.get((item.kind, item.key))
                if identity is None:
                    raise HubRefusal(f"hub identity missing for {item.kind} {item.key}")
                collaborators.acknowledge(environment.hub_runtime, item.kind, item.key, timestamp, minted_id=identity)
            elif item.action in {"create", "adopt-default"} and item.kind in sections:
                section = sections[item.kind]
                value = dict(item.value)
                if item.kind == "project" and item.action == "create" and "name" not in value:
                    value["name"] = item.key
                cast(list[object], document.setdefault(section, [])).append(value)
                config_items.append(item)
            elif item.action == "edit" and item.kind == "settings":
                document["settings"] = dict(item.value)
            elif item.action == "edit" and item.kind == "urgency_order":
                document.update(item.value)
        if len(document) > 1:
            collaborators.write_hub(environment.hub_url, tenant, "/api/config/apply", document)
            identities = collaborators.read_hub_ids(environment.hub_url, tenant, {item.kind for item in config_items})
            for item in config_items:
                identity = identities.get((item.kind, item.key))
                if identity is None:
                    raise HubRefusal(f"hub identity missing for {item.kind} {item.key}")
                collaborators.acknowledge(environment.hub_runtime, item.kind, item.key, timestamp, minted_id=identity)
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
                    collaborators.acknowledge(
                        environment.hub_runtime,
                        "repository",
                        item.key,
                        timestamp,
                        store="forge",
                        minted_id=f"{item.context['owner']}/{item.context['repo']}",
                    )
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
    return plan
