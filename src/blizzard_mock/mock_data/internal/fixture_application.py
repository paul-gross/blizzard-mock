"""Compose read-only fixture planning against a fenced feature environment."""

from collections.abc import Sequence
from pathlib import Path
from typing import cast

from ..domain.fixture.application import ApplicationPlan, ApplicationRefusal, Document, plan_application
from ..domain.fixture.shell import ShellHandler, ShellSnapshot
from .fixture_environment import FixtureEnvironment, resolve_environment
from .fixture_hub import read_hub
from .fixture_ledger import read_ledger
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

    def snapshot(self, keys: frozenset[tuple[str, str]]) -> ShellSnapshot:
        hub = read_hub(self.environment.hub_url)
        for forge in cast(list[dict[str, object]], hub.config.get("forges", [])):
            for field in ("api_base", "web_base"):
                value = forge.get(field)
                if isinstance(value, str) and value:
                    self.environment.validate_forge_url(value)
        ledger = read_ledger(self.environment.hub_runtime)
        return ShellSnapshot(
            hub.config,
            frozenset(str(item["slug"]) for item in hub.credentials if not item.get("retired", False)),
            frozenset(name for name, retired in hub.secrets.items() if not retired),
            frozenset((entry.kind, entry.key) for entry in ledger.values() if entry.state == "done"),
        )


def check_fixtures(paths: Sequence[Path], env: str, workspace: Path, prefix: str = "") -> ApplicationPlan:
    """Parse the complete input and build a plan without any write capability."""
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
    return plan_application(documents, {"shell": ShellHandler(_Reader(environment))}, prefix)
