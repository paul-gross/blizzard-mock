"""The env's own runner, as ``self`` reads and writes it: its host file, its store, and its session files."""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from blizzard_mock.claude_session import session_path, sidecar_path, subagents_dir

from ..domain.facts import FactRow
from ..domain.fixture.activity.self_runner import (
    HeldMirror,
    SelfIdentity,
    SelfRunnerReader,
    SelfRunnerUnavailable,
    SelfRunnerWriter,
    SessionFiles,
)
from .fixture_environment import EnvironmentRefusal, FixtureEnvironment
from .reflected_store import ReflectedStore, create_seed_engine
from .runtime_config import (
    HostRunner,
    RuntimeConfigError,
    parse_bindings,
    parse_transcripts_root,
    read_host_runner,
    resolve_db_url,
)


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
        self._host: HostRunner | None = None
        self._identity: SelfIdentity | None = None

    def _declared(self) -> HostRunner:
        if self._host is None:
            try:
                host = read_host_runner(self._environment.runner_runtime)
                self._database()
            except (RuntimeConfigError, OSError) as exc:
                raise SelfRunnerUnavailable(f"self names no runner: {exc}") from None
            self._host = host
        return self._host

    def identity(self) -> SelfIdentity:
        """The host file's runner, its settings record replacing the file's projects and transcripts root once the
        runner keeps one, as the runner itself reads them."""
        if self._identity is None:
            host = self._declared()
            stored = self._settings(host.runner_id)
            if stored is None:
                self._identity = SelfIdentity(host.runner_id, host.bindings, host.transcripts_root)
            else:
                source = f"the settings record of runner {host.runner_id}"
                try:
                    self._identity = SelfIdentity(
                        host.runner_id,
                        parse_bindings(stored.get("projects"), source),
                        parse_transcripts_root(stored.get("transcripts_root"), source),
                    )
                except RuntimeConfigError as exc:
                    raise SelfRunnerUnavailable(f"self names no runner: {exc}") from None
        return self._identity

    def _settings(self, runner_id: str) -> Mapping[str, object] | None:
        """The values the runner's settings record sets, ``None`` while it keeps none; a key at its default is unset."""
        store = self._opened()
        records = store.query_keyed("runner_settings", "runner_id", {runner_id}, {"revision"})
        if not records or not int(str(records[0]["revision"])):
            return None
        entries = store.query_keyed("runner_setting_entries", "runner_id", {runner_id}, {"key", "value", "at_default"})
        return {
            str(row["key"]): json.loads(str(row["value"]))
            for row in entries
            if not row["at_default"] and row["value"] is not None
        }

    def _database(self) -> Path:
        url = resolve_db_url(self._environment.runner_runtime, store="runner")
        path = Path(url.removeprefix("sqlite:///"))
        if not path.is_file():
            raise RuntimeConfigError(f"the runner store {path} does not exist")
        return path.resolve()

    def _opened(self) -> ReflectedStore:
        if self._store is None:
            runner_id = self._declared().runner_id
            mode = "rw" if self._writable else "ro"
            engine = create_seed_engine(f"sqlite:///{self._database().as_uri()}?mode={mode}&uri=true")
            self._store = ReflectedStore(engine, runner=runner_id).prepare()
        return self._store

    def _root(self) -> Path:
        return self._environment.transcripts_root(self.identity().transcripts_root)

    def transcripts_refusal(self) -> str | None:
        try:
            self._root()
        except EnvironmentRefusal as exc:
            return str(exc)
        return None

    def paused(self) -> bool:
        facts = self._opened().query_keyed(
            "local_pause_facts", "runner_id", {self._declared().runner_id}, {"id", "paused"}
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

    def _session(self, session_id: str) -> SessionFiles | None:
        try:
            root = self._root()
            main = session_path(root, session_id).read_text(encoding="utf-8")
        except (EnvironmentRefusal, FileNotFoundError):
            return None
        directory = subagents_dir(root, session_id)
        sidecars = (
            {
                path.stem.removeprefix("agent-"): path.read_text(encoding="utf-8")
                for path in sorted(directory.glob("agent-*.jsonl"))
            }
            if directory.is_dir()
            else {}
        )
        return SessionFiles(main, sidecars)

    def validate_rows(self, rows: Sequence[FactRow]) -> None:
        self._opened().validate_runner_rows(rows)

    def write(self, rows: Sequence[FactRow]) -> None:
        self._opened().write(rows)

    def write_session(self, session_id: str, files: SessionFiles) -> None:
        root = self._root()
        for agent_id, content in files.sidecars.items():
            self._write_file(root, sidecar_path(root, session_id, agent_id), content)
        self._write_file(root, session_path(root, session_id), files.main)

    @staticmethod
    def _write_file(root: Path, path: Path, content: str) -> None:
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


@dataclass(frozen=True)
class ReadSelfRunnerAccess:
    reader: SelfRunnerReader
    close: Callable[[], None]


@dataclass(frozen=True)
class SelfRunnerAccess:
    reader: SelfRunnerReader
    writer: SelfRunnerWriter
    close: Callable[[], None]


def open_read_self_runner(environment: FixtureEnvironment) -> ReadSelfRunnerAccess:
    runner = EnvSelfRunner(environment)
    return ReadSelfRunnerAccess(runner, runner.close)


def open_write_self_runner(environment: FixtureEnvironment) -> SelfRunnerAccess:
    runner = EnvSelfRunner(environment, writable=True)
    return SelfRunnerAccess(runner, runner, runner.close)
