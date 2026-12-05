"""Compose read-only fixture planning against a fenced feature environment."""

import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from ..domain.fixture.application import ApplicationPlan, ApplicationRefusal, Document, Intention, plan_application
from ..domain.fixture.shell import ShellHandler, ShellSnapshot
from .fixture_environment import FixtureEnvironment, resolve_environment
from .fixture_forge import FixtureForge
from .fixture_hub import HubRefusal, HubSnapshot, read_hub, read_hub_ids, write_hub
from .fixture_ledger import LedgerEntry, acknowledge, read_ledger
from .fixture_loader import FixtureRefusal, parse_fixture
from .fixture_locations import fixture_locations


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
    def __init__(self, environment: FixtureEnvironment) -> None:
        self.environment = environment
        self.hub: HubSnapshot | None = None
        self.identities: dict[tuple[str, str], str] = {}
        self.ledger: dict[tuple[str, str, str], LedgerEntry] = {}

    def snapshot(self, keys: frozenset[tuple[str, str]]) -> ShellSnapshot:
        hub = read_hub(self.environment.hub_url)
        self.hub = hub
        for forge in cast(list[dict[str, object]], hub.config.get("forges", [])):
            for field in ("api_base", "web_base"):
                value = forge.get(field)
                if isinstance(value, str) and value:
                    self.environment.validate_forge_url(value)
        ledger = read_ledger(self.environment.hub_runtime)
        self.ledger = ledger
        if keys:
            kinds = {kind for kind, _ in keys}
            if "project" in kinds:
                kinds.add("source")
            self.identities = read_hub_ids(self.environment.hub_url, hub.tenant_id, kinds)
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


def _prepare(paths: Sequence[Path], env: str, workspace: Path, prefix: str) -> _Prepared:
    environment = resolve_environment(env, workspace)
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
    reader = _Reader(environment)
    plan = plan_application(documents, {"shell": ShellHandler(reader)}, prefix)
    repositories: list[tuple[Intention, bool, bool]] = []
    if prefix:
        forge = FixtureForge(environment, environment.forge_url)
        for item in plan.intentions:
            if item.kind == "repository" and item.action != "unreconciled":
                found = forge.lookup(str(item.context["owner"]), str(item.context["repo"]))
                entry = reader.ledger.get(("repository", item.key, "forge"))
                repositories.append(
                    (
                        item,
                        found is not None,
                        entry is not None
                        and entry.state == "done"
                        and found is not None
                        and entry.minted_id == found.full_name,
                    )
                )
    assert reader.hub is not None
    return _Prepared(environment, plan, reader.hub.tenant_id, reader.identities, tuple(repositories))


def check_fixtures(paths: Sequence[Path], env: str, workspace: Path, prefix: str = "") -> ApplicationPlan:
    """Parse the complete input and build a plan without any write capability."""
    return _prepare(paths, env, workspace, prefix).plan


class ApplyFailure(RuntimeError):
    """A remote effect or its durable acknowledgement failed."""


def apply_fixtures(
    paths: Sequence[Path],
    env: str,
    workspace: Path,
    prefix: str = "",
    *,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> ApplicationPlan:
    """Finish all read-only planning before sending any effects."""
    prepared = _prepare(paths, env, workspace, prefix)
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
            if item.kind == "secret":
                if item.action == "create":
                    write_hub(environment.hub_url, tenant, "/api/secrets", dict(item.value))
                if item.action in {"create", "adopt"}:
                    acknowledge(environment.hub_runtime, item.kind, item.key, timestamp, minted_id=item.key)
            elif item.action == "adopt":
                identity = prepared.identities.get((item.kind, item.key))
                if identity is None:
                    raise HubRefusal(f"hub identity missing for {item.kind} {item.key}")
                acknowledge(environment.hub_runtime, item.kind, item.key, timestamp, minted_id=identity)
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
            write_hub(environment.hub_url, tenant, "/api/config/apply", document)
            identities = read_hub_ids(environment.hub_url, tenant, {item.kind for item in config_items})
            for item in config_items:
                identity = identities.get((item.kind, item.key))
                if identity is None:
                    raise HubRefusal(f"hub identity missing for {item.kind} {item.key}")
                acknowledge(environment.hub_runtime, item.kind, item.key, timestamp, minted_id=identity)
        if prepared.repositories:
            forge = FixtureForge(environment, environment.forge_url)
            for item, exists, acknowledged in prepared.repositories:
                if not exists:
                    forge.create(
                        str(item.context["owner"]),
                        str(item.context["repo"]),
                        str(item.context["base_branch"]),
                        at=instant,
                    )
                if not exists or not acknowledged:
                    acknowledge(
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
