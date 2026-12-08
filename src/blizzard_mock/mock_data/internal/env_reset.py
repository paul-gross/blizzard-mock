"""Return a feature environment to what a fresh ``up`` gives it: the steps of ``reset --env``.

Each step runs through one collaborator, in order; every step is idempotent, so rerunning after a
failure finishes the reset. A refusal before any write raises :class:`EnvResetFailure` with exit
code 2, naming the service or target; a failed step raises exit code 4, naming the step.
"""

from __future__ import annotations

import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

import httpx2 as httpx
from sqlalchemy.exc import SQLAlchemyError

from blizzard_mock.fixture_workspace.errors import FixtureError
from blizzard_mock.fixture_workspace.internal.subprocess_git import SubprocessGit
from blizzard_mock.fixture_workspace.internal.subprocess_winter import SubprocessWinterCli
from blizzard_mock.fixture_workspace.service import FixtureWorkspaceService
from blizzard_mock.harness.engine import write_fence_marker
from blizzard_mock.mock_data.domain.fixture.application import ApplicationPlan
from blizzard_mock.mock_data.domain.schema_contract import SchemaDriftError
from blizzard_mock.mock_data.domain.seeding import hub_reset_boundary

from .fixture_application import FixtureExit, apply_fixtures, run_fixture_operation
from .fixture_environment import FixtureEnvironment, resolve_environment
from .fixture_forge import FixtureForge
from .fixture_hub import GraphSync, read_hub, read_identity, sync_graphs
from .fixture_ledger import delete_ledger
from .reflected_store import ReflectedStore, create_seed_engine, hub_global_tables, is_runner_registered
from .runtime_config import RuntimeConfigError, resolve_db_url, resolve_runner_id

#: How long step 6 waits for the restarted runner to register before failing.
REGISTRATION_TIMEOUT_SECONDS = 120.0
_POLL_SECONDS = 1.0

#: The env shell step 5 applies, from this package's own checkout.
SHELL_FIXTURE = Path(__file__).resolve().parents[4] / "fixtures" / "env" / "shell.yaml"
#: The library ``starter`` applies after a reset, from the same checkout.
STARTER_LIBRARY = SHELL_FIXTURE.parents[1] / "starter"

_SCRATCH_ROOT = "BLIZZARD_MOCK_SCRATCH_ROOT"
_WINTER_SOURCE = "BZ_WORKSPACE_DIR"
_FIXTURE_WORKSPACE = "BZ_WORKSPACE_ROOT"


class EnvResetFailure(Exception):
    """A ``reset --env`` that did not finish, as its exit code: 2 refused before any write, 4 a step failed."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


def _refused(target: str, reason: object) -> EnvResetFailure:
    return EnvResetFailure(2, f"refused: {target}: {reason}")


def _failed(step: int, name: str, reason: object) -> EnvResetFailure:
    return EnvResetFailure(4, f"step {step} ({name}) failed: {reason}")


@dataclass(frozen=True)
class Collaborators:
    resolve_environment: Callable[[str, Path], FixtureEnvironment]
    read_hub: Callable[[str], object]
    probe_forge: Callable[[FixtureEnvironment], None]
    probe_runner: Callable[[FixtureEnvironment], None]
    reset_hub_store: Callable[[FixtureEnvironment], None]
    delete_ledger: Callable[[Path], None]
    mint_origins: Callable[[str, FixtureEnvironment], None]
    reset_forge: Callable[[FixtureEnvironment], None]
    sync_graphs: Callable[[str], GraphSync]
    apply_shell: Callable[[Sequence[Path], str, Path], ApplicationPlan]
    restart_runner: Callable[[str, Path], None]
    read_runner_id: Callable[[Path], str | None]
    is_registered: Callable[[FixtureEnvironment, str], bool]
    monotonic: Callable[[], float]
    sleep: Callable[[float], None]


def reset_env(
    env: str, workspace: Path, *, shell: Path = SHELL_FIXTURE, collaborators: Collaborators | None = None
) -> int:
    """Reset ``env`` per spec Reset's steps 0 to 6. Returns 0, or 3 when the env shell left records
    unreconciled; raises :class:`EnvResetFailure` otherwise."""
    c = collaborators or _collaborators()
    environment = _target(env, workspace, shell, c)

    try:
        c.reset_hub_store(environment)
        c.delete_ledger(environment.hub_runtime)
    except (SchemaDriftError, SQLAlchemyError, RuntimeConfigError, OSError) as exc:
        raise _failed(1, "stores", exc) from None

    try:
        c.mint_origins(env, environment)
    except (FixtureError, OSError) as exc:
        raise _failed(2, "origins", exc) from None

    try:
        c.reset_forge(environment)
    except ValueError as exc:
        raise _failed(3, "forge", exc) from None

    try:
        sync = c.sync_graphs(environment.hub_url)
    except ValueError as exc:
        raise _failed(4, "graphs", exc) from None
    if not sync.ok:
        raise _failed(4, "graphs", f"graph sync failed for {', '.join(sync.failed) or 'an unnamed graph'}")

    try:
        plan = c.apply_shell([shell], env, workspace)
    except FixtureExit as exc:
        raise EnvResetFailure(exc.code, f"step 5 (env shell): {exc}") from None
    outcome = 3 if plan.differences else 0

    try:
        c.restart_runner(env, workspace)
    except (subprocess.SubprocessError, OSError) as exc:
        raise _failed(6, "runner", exc) from None
    _await_registration(environment, c)
    return outcome


def _target(env: str, workspace: Path, shell: Path, c: Collaborators) -> FixtureEnvironment:
    """Step 0: refuse, before any write, unless every target is the env's own and every service answers."""
    try:
        environment = c.resolve_environment(env, workspace)
    except ValueError as exc:
        raise _refused("environment", exc) from None
    variables = environment.variables
    missing = [name for name in (_WINTER_SOURCE, _SCRATCH_ROOT, _FIXTURE_WORKSPACE) if not variables.get(name)]
    if missing:
        raise _refused("environment", f"{env} does not set {', '.join(missing)}")
    expected = Path(variables[_SCRATCH_ROOT]) / env / "workspace"
    if Path(variables[_FIXTURE_WORKSPACE]) != expected:
        raise _refused("environment", f"{_FIXTURE_WORKSPACE} is not {expected}")
    if not shell.is_file():
        raise _refused("env shell", f"{shell} does not exist")
    for service, check in (
        ("hub", lambda: c.read_hub(environment.hub_url)),
        ("forge", lambda: c.probe_forge(environment)),
        ("runner", lambda: c.probe_runner(environment)),
    ):
        try:
            check()
        except ValueError as exc:
            raise _refused(service, exc) from None
    return environment


def _await_registration(environment: FixtureEnvironment, c: Collaborators) -> None:
    """Step 6's wait: the host file is rewritten on restart, so its id is read again on every poll."""
    deadline = c.monotonic() + REGISTRATION_TIMEOUT_SECONDS
    awaited: str | None = None
    while True:
        awaited = c.read_runner_id(environment.runner_runtime) or awaited
        if awaited is not None:
            try:
                if c.is_registered(environment, awaited):
                    return
            except (SQLAlchemyError, RuntimeConfigError) as exc:
                raise _failed(6, "runner", exc) from None
        if c.monotonic() >= deadline:
            named = f"runner {awaited}" if awaited else "the runner its host file names"
            raise _failed(6, "runner", f"{named} did not register within {REGISTRATION_TIMEOUT_SECONDS:.0f} s")
        c.sleep(_POLL_SECONDS)


def _probe_forge(environment: FixtureEnvironment) -> None:
    FixtureForge(environment, environment.forge_url).probe()


def _probe_runner(environment: FixtureEnvironment) -> None:
    url = f"http://127.0.0.1:{environment.variables.get('BZ_RUNNER_PORT', '')}"
    environment.validate_runner_url(url)
    try:
        with httpx.Client(base_url=url, trust_env=False, follow_redirects=False) as client:
            status = client.get("/api/health").status_code
    except httpx.HTTPError:
        raise ValueError("runner health request failed") from None
    if status != 200:
        raise ValueError(f"runner health failed (HTTP {status})")


def _hub_store_url(environment: FixtureEnvironment) -> str:
    return resolve_db_url(environment.hub_runtime, store="hub")


def _reset_hub_store(environment: FixtureEnvironment) -> None:
    store = ReflectedStore(create_seed_engine(_hub_store_url(environment)))
    store.reset_hub_env(hub_reset_boundary(hub_global_tables()))


def _mint_origins(env: str, environment: FixtureEnvironment) -> None:
    variables = environment.variables
    FixtureWorkspaceService(
        git=SubprocessGit(),
        winter=SubprocessWinterCli(),
        scratch_root=Path(variables[_SCRATCH_ROOT]),
        winter_source=Path(variables[_WINTER_SOURCE]),
    ).reset(env)
    write_fence_marker(Path(variables[_FIXTURE_WORKSPACE]))


def _reset_forge(environment: FixtureEnvironment) -> None:
    FixtureForge(environment, environment.forge_url).reset()


def _apply_shell(paths: Sequence[Path], env: str, workspace: Path) -> ApplicationPlan:
    return run_fixture_operation(apply_fixtures, paths, env, workspace)


def _restart_runner(env: str, workspace: Path) -> None:
    result = subprocess.run(
        ["winter", "service", "restart", f"{env}/runner"], cwd=workspace, capture_output=True, text=True, check=False
    )
    if result.returncode:
        tail = (result.stderr or result.stdout).strip()[-500:]
        raise subprocess.SubprocessError(f"winter service restart {env}/runner exited {result.returncode}: {tail}")


def _read_runner_id(runner_runtime: Path) -> str | None:
    """The host file's runner id; absent, or holding no id, while the restarted runner re-joins."""
    try:
        return resolve_runner_id(runner_runtime)
    except RuntimeConfigError:
        return None


def _is_registered(environment: FixtureEnvironment, runner_id: str) -> bool:
    engine = create_seed_engine(_hub_store_url(environment))
    try:
        return is_runner_registered(engine, runner_id)
    finally:
        engine.dispose()


def _read_first_tenant(hub_url: str) -> object:
    """Read the hub as its first tenant, the tenant a reset restores."""
    return read_hub(hub_url, read_identity(hub_url)[0].tenant_id)


def _collaborators() -> Collaborators:
    return Collaborators(
        resolve_environment=resolve_environment,
        read_hub=_read_first_tenant,
        probe_forge=_probe_forge,
        probe_runner=_probe_runner,
        reset_hub_store=_reset_hub_store,
        delete_ledger=delete_ledger,
        mint_origins=_mint_origins,
        reset_forge=_reset_forge,
        sync_graphs=sync_graphs,
        apply_shell=_apply_shell,
        restart_runner=_restart_runner,
        read_runner_id=_read_runner_id,
        is_registered=_is_registered,
        monotonic=time.monotonic,
        sleep=time.sleep,
    )
