"""Compose read-only fixture planning against a fenced feature environment."""

import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol, cast

from ..domain.fixture.application import ApplicationPlan, ApplicationRefusal, Document, Intention, plan_application
from ..domain.fixture.shell import ShellHandler, ShellSnapshot
from .fixture_environment import FixtureEnvironment, resolve_environment
from .fixture_forge import FixtureForge, ForgeRepository
from .fixture_forge_plan import plan_forge_repositories
from .fixture_hub import HubRefusal, HubSnapshot, read_hub, read_hub_ids, write_hub
from .fixture_ledger import LedgerEntry, acknowledge, read_ledger
from .fixture_loader import FixtureRefusal, parse_fixture
from .fixture_locations import fixture_locations


class ReadForge(Protocol):
    def lookup(self, owner: str, name: str) -> ForgeRepository | None: ...


class Forge(ReadForge, Protocol):
    def create(self, owner: str, name: str, branch: str, *, at: datetime) -> None: ...


class Acknowledge(Protocol):
    def __call__(
        self, hub_runtime: Path, kind: str, key: str, created_at: str, store: str = "hub", *, minted_id: str
    ) -> None: ...


@dataclass(frozen=True)
class ReadCollaborators:
    resolve_environment: Callable[[str, Path], FixtureEnvironment]
    read_hub: Callable[[str], HubSnapshot]
    read_hub_ids: Callable[[str, str, set[str]], dict[tuple[str, str], str]]
    read_ledger: Callable[[Path], dict[tuple[str, str, str], LedgerEntry]]
    forge: Callable[[FixtureEnvironment, str], ReadForge]


@dataclass(frozen=True)
class Collaborators:
    resolve_environment: Callable[[str, Path], FixtureEnvironment]
    read_hub: Callable[[str], HubSnapshot]
    read_hub_ids: Callable[[str, str, set[str]], dict[tuple[str, str], str]]
    write_hub: Callable[[str, str, str, object], None]
    read_ledger: Callable[[Path], dict[tuple[str, str, str], LedgerEntry]]
    acknowledge: Acknowledge
    forge: Callable[[FixtureEnvironment, str], Forge]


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
    def __init__(self, environment: FixtureEnvironment, collaborators: ReadCollaborators) -> None:
        self.environment = environment
        self.collaborators = collaborators
        self.hub: HubSnapshot | None = None
        self.identities: dict[tuple[str, str], str] = {}
        self.ledger: dict[tuple[str, str, str], LedgerEntry] = {}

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
            kinds = {kind for kind, _ in keys}
            if "project" in kinds:
                kinds.add("source")
            self.identities = self.collaborators.read_hub_ids(self.environment.hub_url, hub.tenant_id, kinds)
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
                and self.identities.get((entry.kind, entry.key)) == entry.minted_id
                and entry.minted_id is not None
            ),
            frozenset(name for name, retired in hub.secrets.items() if retired),
            frozenset({"hub"} if ("source", "hub") in self.identities else ()),
        )


@dataclass(frozen=True)
class _Prepared:
    environment: FixtureEnvironment
    plan: ApplicationPlan
    tenant: str
    identities: dict[tuple[str, str], str]
    repositories: tuple[tuple[Intention, bool, bool], ...]


def _prepare(
    paths: Sequence[Path], env: str, workspace: Path, prefix: str, collaborators: ReadCollaborators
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
    reader = _Reader(environment, collaborators)
    plan = plan_application(documents, {"shell": ShellHandler(reader)}, prefix)
    repositories: tuple[tuple[Intention, bool, bool], ...] = ()
    if prefix:
        forge = collaborators.forge(environment, environment.forge_url)
        plan, repositories = plan_forge_repositories(plan, forge.lookup, reader.ledger)
    assert reader.hub is not None
    return _Prepared(environment, plan, reader.hub.tenant_id, reader.identities, tuple(repositories))


def check_fixtures(
    paths: Sequence[Path],
    env: str,
    workspace: Path,
    prefix: str = "",
    *,
    collaborators: ReadCollaborators | None = None,
) -> ApplicationPlan:
    """Parse the complete input and build a plan without any write capability."""
    return _prepare(paths, env, workspace, prefix, collaborators or _read_collaborators()).plan


class ApplyFailure(RuntimeError):
    """A remote effect or its durable acknowledgement failed."""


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
    prepared = _prepare(paths, env, workspace, prefix, _reads(collaborators))
    environment, plan, tenant = prepared.environment, prepared.plan, prepared.tenant
    instant = now()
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
        for item in plan.intentions:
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
    except (ValueError, OSError, sqlite3.Error) as exc:
        raise ApplyFailure(str(exc)) from None
    return plan
