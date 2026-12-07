"""The env's own runner, as ``self`` reads and writes it: its host file, its store, and its session files."""

from __future__ import annotations

import os
import tempfile
import tomllib
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from blizzard_mock.claude_session import session_path

from ..domain.facts import FactRow
from ..domain.fixture.activity.self_runner import (
    HeldMirror,
    SelfIdentity,
    SelfRunnerReader,
    SelfRunnerUnavailable,
    SelfRunnerWriter,
)
from .fixture_environment import EnvironmentRefusal, FixtureEnvironment
from .reflected_store import ReflectedStore, create_seed_engine
from .runtime_config import RuntimeConfigError, resolve_db_url, resolve_runner_id


def _at(value: object) -> datetime:
    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


class EnvSelfRunner:
    """A :class:`SelfRunnerReader` and :class:`SelfRunnerWriter` over the env's runner runtime, whose host file and
    store are read only once something asks. ``writable`` opens the store for an apply."""

    def __init__(self, environment: FixtureEnvironment, writable: bool = False) -> None:
        self._environment = environment
        self._writable = writable
        self._store: ReflectedStore | None = None
        self._identity: SelfIdentity | None = None
        self._declared_root = ""

    def identity(self) -> SelfIdentity:
        if self._identity is not None:
            return self._identity
        runtime = self._environment.runner_runtime
        try:
            runner_id = resolve_runner_id(runtime)
            self._database()
            document = tomllib.loads((runtime / "blizzard-host.toml").read_text())
        except (RuntimeConfigError, OSError) as exc:
            raise SelfRunnerUnavailable(f"self names no runner: {exc}") from None
        runner = cast("list[dict[str, object]]", document["runner"])[0]
        workspaces = cast("list[dict[str, object]]", document.get("workspace", []))
        first = str(workspaces[0].get("id", "")) if workspaces else ""
        bound: dict[str, str] = {}
        for entry in cast("list[object]", runner.get("projects") or []):
            binding = cast("dict[str, object]", entry) if isinstance(entry, dict) else {"project": entry}
            workspace = str(binding.get("workspace") or first)
            if workspace:
                bound.setdefault(str(binding.get("project")), workspace)
        self._declared_root = str(runner.get("transcripts_root") or document.get("transcripts_root") or "")
        self._identity = SelfIdentity(runner_id, bound)
        return self._identity

    def _database(self) -> Path:
        url = resolve_db_url(self._environment.runner_runtime, store="runner")
        path = Path(url.removeprefix("sqlite:///"))
        if not path.is_file():
            raise RuntimeConfigError(f"the runner store {path} does not exist")
        return path.resolve()

    def _opened(self) -> ReflectedStore:
        if self._store is None:
            runner_id = self.identity().runner_id
            mode = "rw" if self._writable else "ro"
            engine = create_seed_engine(f"sqlite:///{self._database().as_uri()}?mode={mode}&uri=true")
            self._store = ReflectedStore(engine, runner=runner_id).prepare()
        return self._store

    def _root(self) -> Path:
        self.identity()
        return self._environment.transcripts_root(self._declared_root)

    def transcripts_refusal(self) -> str | None:
        try:
            self._root()
        except EnvironmentRefusal as exc:
            return str(exc)
        return None

    def paused(self) -> bool:
        facts = self._opened().query_keyed(
            "local_pause_facts", "runner_id", {self.identity().runner_id}, {"id", "paused"}
        )
        newest = max(facts, key=lambda row: int(str(row["id"])), default=None)
        return newest is not None and bool(newest["paused"])

    def mirrors(self, leases: Mapping[str, str]) -> Mapping[str, HeldMirror]:
        store = self._opened()
        present = {str(row["lease_id"]) for row in store.query_keyed("leases", "lease_id", leases, {"lease_id"})}
        if not present:
            return {}
        takeovers = store.query_keyed("takeovers", "lease_id", present, {"takeover_id", "opened_at"})
        ended = {
            str(row["takeover_id"])
            for row in store.query_keyed(
                "takeover_ends", "takeover_id", {str(row["takeover_id"]) for row in takeovers}, {"takeover_id"}
            )
        }
        opened = {
            str(row["lease_id"]): _at(row["opened_at"]) for row in takeovers if str(row["takeover_id"]) not in ended
        }
        segments = {
            str(row["lease_id"]): row["finalized_at"] is not None
            for row in store.query_keyed("transcript_segments", "lease_id", present, {"finalized_at"})
        }
        return {
            lease: HeldMirror(
                opened.get(lease),
                lease in segments,
                segments.get(lease, False),
                self._session(leases[lease]) if lease in segments else None,
            )
            for lease in present
        }

    def _session(self, session_id: str) -> str | None:
        try:
            return session_path(self._root(), session_id).read_text(encoding="utf-8")
        except (EnvironmentRefusal, FileNotFoundError):
            return None

    def validate_rows(self, rows: Sequence[FactRow]) -> None:
        self._opened().validate_runner_rows(rows)

    def write(self, rows: Sequence[FactRow]) -> None:
        self._opened().write(rows)

    def write_session(self, session_id: str, content: str) -> None:
        root = self._root()
        path = session_path(root, session_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.parent.resolve().is_relative_to(root):
            raise EnvironmentRefusal(f"session directory {path.parent} is not inside {root}")
        descriptor, staged = tempfile.mkstemp(dir=path.parent, suffix=".partial")
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as file:
                file.write(content)
            os.replace(staged, path)
        finally:
            Path(staged).unlink(missing_ok=True)

    def close(self) -> None:
        if self._store is not None:
            self._store.dispose()
            self._store = None


# Typecheck-time Protocol/adapter conformance sentinels (bzh:dependency-inversion).
def _conforms_reader(x: EnvSelfRunner) -> SelfRunnerReader:  # pyright: ignore[reportUnusedFunction]
    return x


def _conforms_writer(x: EnvSelfRunner) -> SelfRunnerWriter:  # pyright: ignore[reportUnusedFunction]
    return x
