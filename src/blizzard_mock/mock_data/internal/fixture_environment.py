"""Resolve and fence the feature environment used by fixture application."""

from __future__ import annotations

import re
import shlex
import subprocess
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from urllib.parse import urlsplit

from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError


class EnvironmentRefusal(ValueError):
    """The selected environment does not describe safe fixture targets."""


@dataclass(frozen=True)
class FixtureEnvironment:
    variables: Mapping[str, str]
    hub_url: str
    forge_url: str
    hub_runtime: Path
    runner_runtime: Path

    def transcripts_root(self, declared: str) -> Path:
        """Fence the runner host file's ``transcripts_root`` to the env's own scratch directory: it is where session
        files are written, and a blank one means the developer's own ``~/.claude/projects``."""
        scratch = self.variables.get("BLIZZARD_MOCK_SCRATCH_ROOT", "")
        if not scratch or not Path(scratch).is_absolute():
            raise EnvironmentRefusal("environment has no BLIZZARD_MOCK_SCRATCH_ROOT to hold transcripts")
        root = Path(scratch).resolve() / self.variables["WINTER_ENV"]
        if not declared:
            raise EnvironmentRefusal("the runner host file names no transcripts_root")
        if not Path(declared).is_absolute() or not Path(declared).resolve().is_relative_to(root):
            raise EnvironmentRefusal(f"transcripts_root {declared} is not inside {root}")
        return Path(declared).resolve()

    def validate_forge_url(self, url: str) -> None:
        """Fence an endpoint supplied by a fixture or existing configuration."""
        _validate_origin(url, int(self.variables["BZ_FORGE_PORT"]), "forge")

    def validate_runner_url(self, url: str) -> None:
        """Fence the runner host's address against the environment's own runner port."""
        try:
            port = int(self.variables["BZ_RUNNER_PORT"])
        except (KeyError, ValueError):
            raise EnvironmentRefusal("environment has no valid runner port") from None
        _validate_origin(url, port, "runner")


def _validate_origin(url: str, port: int, target: str) -> None:
    try:
        parsed = urlsplit(url)
        valid = (
            parsed.scheme == "http"
            and parsed.hostname in {"127.0.0.1", "localhost", "::1"}
            and parsed.port == port
            and parsed.username is None
            and parsed.password is None
            and not parsed.query
            and not parsed.fragment
        )
    except ValueError:
        valid = False
    if not valid:
        raise EnvironmentRefusal(f"{target} endpoint is not the environment's loopback port")


def _inside(path: Path, root: Path, label: str) -> Path:
    resolved = path.resolve()
    if not resolved.is_relative_to(root.resolve()):
        raise EnvironmentRefusal(f"{label} is outside the environment runtime: {path}")
    return resolved


def _store(runtime: Path, filename: str, default: str, override: str | None = None) -> None:
    config = runtime / filename
    _inside(config, runtime, filename)
    _inside(runtime / "data" / default, runtime, "store")
    raw: object = override
    if raw is None and config.exists():
        try:
            with config.open("rb") as file:
                document = tomllib.load(file)
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise EnvironmentRefusal(f"cannot inspect {config}") from exc
        raw = document.get("db_url")
    if raw is None:
        return
    if not isinstance(raw, str):
        raise EnvironmentRefusal(f"invalid db_url in {config}")
    try:
        url = make_url(raw)
    except ArgumentError as exc:
        raise EnvironmentRefusal(f"invalid db_url in {config}") from exc
    if url.get_backend_name() != "sqlite" or not url.database or url.database == ":memory:":
        raise EnvironmentRefusal(f"store in {config} is not an environment SQLite file")
    _inside(Path(url.database), runtime, "store")


def environment_from_values(env: str, workspace: Path, values: Mapping[str, str]) -> FixtureEnvironment:
    """Validate values obtained from winter, without consulting process environment."""
    if not env or env == "workspace" or not re.fullmatch(r"[A-Za-z0-9_-]+", env):
        raise EnvironmentRefusal("a feature environment is required")
    if values.get("WINTER_ENV") != env:
        raise EnvironmentRefusal(f"winter did not resolve feature environment {env}")
    try:
        hub_port = int(values["BZ_HUB_PORT"])
        forge_port = int(values["BZ_FORGE_PORT"])
        hub_url = values["BZ_HUB_URL"]
        hub_runtime = Path(values["BZ_HUB_RUNTIME"])
        runner_runtime = Path(values["BZ_RUNNER_RUNTIME"])
    except (KeyError, ValueError) as exc:
        raise EnvironmentRefusal(f"environment {env} is missing valid target values") from exc
    if not (1 <= hub_port <= 65535 and 1 <= forge_port <= 65535):
        raise EnvironmentRefusal("invalid environment port")
    _validate_origin(hub_url, hub_port, "hub")
    state = workspace.resolve() / env / ".winter" / "state"
    if state.resolve() != state:
        raise EnvironmentRefusal("environment state path contains a symlink")
    for runtime, name in ((hub_runtime, "hub"), (runner_runtime, "runner")):
        if not runtime.is_absolute() or runtime.resolve() != (state / name).absolute():
            raise EnvironmentRefusal(f"{name} runtime is not the environment's own runtime")
    _store(hub_runtime, "blizzard-hub.toml", "hub.db", values.get("BZ_HUB_DB_URL"))
    _store(runner_runtime, "blizzard-host.toml", "host.db")
    _inside(hub_runtime / "fixtures" / "ledger.db", hub_runtime, "ledger")
    return FixtureEnvironment(
        MappingProxyType(dict(values)), hub_url, f"http://127.0.0.1:{forge_port}", hub_runtime, runner_runtime
    )


def resolve_environment(env: str, workspace: Path) -> FixtureEnvironment:
    """Resolve the named feature using winter's shell-safe export output."""
    result = subprocess.run(
        ["winter", "env", "--resolve", env], cwd=workspace, capture_output=True, text=True, check=False
    )
    if result.returncode:
        raise EnvironmentRefusal(f"cannot resolve environment {env}")
    values: dict[str, str] = {}
    for line in result.stdout.splitlines():
        try:
            words = shlex.split(line)
        except ValueError as exc:
            raise EnvironmentRefusal("invalid winter environment output") from exc
        if len(words) != 2 or words[0] != "export" or "=" not in words[1]:
            raise EnvironmentRefusal("invalid winter environment output")
        name, value = words[1].split("=", 1)
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) or name in values:
            raise EnvironmentRefusal("invalid winter environment output")
        values[name] = value
    return environment_from_values(env, workspace, values)
