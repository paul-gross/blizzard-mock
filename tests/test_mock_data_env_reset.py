"""Exercise ``reset --env``'s step orchestration over recording fake collaborators — no service is touched."""

from __future__ import annotations

import dataclasses
import subprocess
from collections.abc import Callable, Mapping
from pathlib import Path

import pytest

from blizzard_mock.fixture_workspace.errors import FixtureError
from blizzard_mock.mock_data.domain.fixture.application import ApplicationPlan, Difference
from blizzard_mock.mock_data.domain.schema_contract import SchemaDriftError
from blizzard_mock.mock_data.internal.env_reset import (
    REGISTRATION_TIMEOUT_SECONDS,
    Collaborators,
    EnvResetFailure,
    reset_env,
)
from blizzard_mock.mock_data.internal.fixture_application import FixtureExit
from blizzard_mock.mock_data.internal.fixture_environment import FixtureEnvironment
from blizzard_mock.mock_data.internal.fixture_hub import GraphSync

_ENV = "feature"
_WRITE_SEAMS = (
    "reset_hub_store",
    "delete_ledger",
    "mint_origins",
    "reset_forge",
    "sync_graphs",
    "apply_shell",
    "restart_runner",
)
_CLEAN = ApplicationPlan(intentions=(), differences=())


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps = 0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps += 1
        self.now += seconds


def _variables(tmp_path: Path) -> dict[str, str]:
    scratch = tmp_path / "scratch"
    return {
        "BZ_WORKSPACE_DIR": str(tmp_path / "winter"),
        "BLIZZARD_MOCK_SCRATCH_ROOT": str(scratch),
        "BZ_WORKSPACE_ROOT": str(scratch / _ENV / "workspace"),
        "BZ_FORGE_PORT": "12346",
        "BZ_RUNNER_PORT": "12347",
    }


def _environment(variables: Mapping[str, str]) -> FixtureEnvironment:
    return FixtureEnvironment(
        variables, "http://127.0.0.1:12345", "http://127.0.0.1:12346", Path("/hub"), Path("/runner")
    )


def _recording[T](calls: list[str], name: str, result: T) -> Callable[..., T]:
    def record(*_args: object) -> T:
        calls.append(name)
        return result

    return record


def _raising(calls: list[str], name: str, error: BaseException) -> Callable[..., object]:
    def record(*_args: object) -> object:
        calls.append(name)
        raise error

    return record


def _collaborators(calls: list[str], clock: _Clock, variables: Mapping[str, str]) -> Collaborators:
    return Collaborators(
        resolve_environment=_recording(calls, "resolve_environment", _environment(variables)),
        read_hub=_recording(calls, "read_hub", None),
        probe_forge=_recording(calls, "probe_forge", None),
        probe_runner=_recording(calls, "probe_runner", None),
        reset_hub_store=_recording(calls, "reset_hub_store", None),
        delete_ledger=_recording(calls, "delete_ledger", None),
        mint_origins=_recording(calls, "mint_origins", None),
        reset_forge=_recording(calls, "reset_forge", None),
        sync_graphs=_recording(calls, "sync_graphs", GraphSync(ok=True, failed=())),
        apply_shell=_recording(calls, "apply_shell", _CLEAN),
        restart_runner=_recording(calls, "restart_runner", None),
        read_runner_id=_recording(calls, "read_runner_id", "r1"),
        is_registered=_recording(calls, "is_registered", True),
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )


@pytest.fixture
def shell(tmp_path: Path) -> Path:
    path = tmp_path / "shell.yaml"
    path.write_text("")
    return path


def _reset(collaborators: Collaborators, shell: Path) -> int:
    return reset_env(_ENV, Path("/workspace"), shell=shell, collaborators=collaborators)


def test_runs_every_step_in_order_and_returns_zero(tmp_path: Path, shell: Path) -> None:
    calls: list[str] = []
    collaborators = _collaborators(calls, _Clock(), _variables(tmp_path))

    assert _reset(collaborators, shell) == 0
    assert calls == [
        "resolve_environment",
        "read_hub",
        "probe_forge",
        "probe_runner",
        "reset_hub_store",
        "delete_ledger",
        "mint_origins",
        "reset_forge",
        "sync_graphs",
        "apply_shell",
        "restart_runner",
        "read_runner_id",
        "is_registered",
    ]


_Refusal = Callable[[Collaborators, list[str], dict[str, str], Path], Collaborators]


def _drop(name: str) -> _Refusal:
    def refuse(c: Collaborators, calls: list[str], variables: dict[str, str], _shell: Path) -> Collaborators:
        del variables[name]
        return dataclasses.replace(
            c, resolve_environment=_recording(calls, "resolve_environment", _environment(variables))
        )

    return refuse


def _misplaced_workspace(c: Collaborators, calls: list[str], variables: dict[str, str], _shell: Path) -> Collaborators:
    variables["BZ_WORKSPACE_ROOT"] = str(Path(variables["BLIZZARD_MOCK_SCRATCH_ROOT"]) / "other" / "workspace")
    return dataclasses.replace(c, resolve_environment=_recording(calls, "resolve_environment", _environment(variables)))


def _missing_shell(c: Collaborators, _calls: list[str], _variables: dict[str, str], shell: Path) -> Collaborators:
    shell.unlink()
    return c


def _failing(field: str) -> _Refusal:
    def refuse(c: Collaborators, calls: list[str], _variables: dict[str, str], _shell: Path) -> Collaborators:
        return dataclasses.replace(c, **{field: _raising(calls, field, ValueError("unreachable"))})

    return refuse


@pytest.mark.parametrize(
    ("refusal", "service"),
    [
        (_failing("resolve_environment"), "environment"),
        (_drop("BZ_WORKSPACE_DIR"), "environment"),
        (_drop("BLIZZARD_MOCK_SCRATCH_ROOT"), "environment"),
        (_drop("BZ_WORKSPACE_ROOT"), "environment"),
        (_misplaced_workspace, "environment"),
        (_missing_shell, "env shell"),
        (_failing("read_hub"), "hub"),
        (_failing("probe_forge"), "forge"),
        (_failing("probe_runner"), "runner"),
    ],
)
def test_step_zero_refuses_before_any_write(tmp_path: Path, shell: Path, refusal: _Refusal, service: str) -> None:
    calls: list[str] = []
    variables = _variables(tmp_path)
    collaborators = refusal(_collaborators(calls, _Clock(), variables), calls, variables, shell)

    with pytest.raises(EnvResetFailure, match=f"refused: {service}:") as excinfo:
        _reset(collaborators, shell)

    assert excinfo.value.code == 2
    assert not set(calls) & set(_WRITE_SEAMS)


def test_failed_graph_sync_names_each_graph_and_stops_before_the_shell(tmp_path: Path, shell: Path) -> None:
    calls: list[str] = []
    collaborators = _collaborators(calls, _Clock(), _variables(tmp_path))
    failing = dataclasses.replace(
        collaborators, sync_graphs=_recording(calls, "sync_graphs", GraphSync(ok=False, failed=("t / g1", "t / g2")))
    )

    with pytest.raises(EnvResetFailure, match=r"t / g1, t / g2") as excinfo:
        _reset(failing, shell)

    assert excinfo.value.code == 4
    assert "apply_shell" not in calls and "restart_runner" not in calls
    assert _reset(collaborators, shell) == 0


@pytest.mark.parametrize("code", [2, 4])
def test_env_shell_failure_keeps_its_code_and_skips_the_restart(tmp_path: Path, shell: Path, code: int) -> None:
    calls: list[str] = []
    collaborators = dataclasses.replace(
        _collaborators(calls, _Clock(), _variables(tmp_path)),
        apply_shell=_raising(calls, "apply_shell", FixtureExit(code, "shell broke")),
    )

    with pytest.raises(EnvResetFailure, match="shell broke") as excinfo:
        _reset(collaborators, shell)

    assert excinfo.value.code == code
    assert "restart_runner" not in calls


def test_unreconciled_env_shell_still_rejoins_the_runner_and_returns_three(tmp_path: Path, shell: Path) -> None:
    calls: list[str] = []
    plan = ApplicationPlan(intentions=(), differences=(Difference("project", "default", "slug", "a", "b"),))
    collaborators = dataclasses.replace(
        _collaborators(calls, _Clock(), _variables(tmp_path)), apply_shell=_recording(calls, "apply_shell", plan)
    )

    assert _reset(collaborators, shell) == 3
    assert calls[-3:] == ["restart_runner", "read_runner_id", "is_registered"]


def test_registration_wait_times_out_on_the_injected_clock(tmp_path: Path, shell: Path) -> None:
    calls: list[str] = []
    clock = _Clock()
    collaborators = dataclasses.replace(
        _collaborators(calls, clock, _variables(tmp_path)),
        read_runner_id=_recording(calls, "read_runner_id", "r9"),
        is_registered=_recording(calls, "is_registered", False),
    )

    with pytest.raises(EnvResetFailure, match=r"step 6 \(runner\).*runner r9") as excinfo:
        _reset(collaborators, shell)

    assert excinfo.value.code == 4
    assert clock.now >= REGISTRATION_TIMEOUT_SECONDS
    assert clock.sleeps == calls.count("is_registered") - 1


def test_registration_wait_rereads_an_absent_host_file(tmp_path: Path, shell: Path) -> None:
    calls: list[str] = []
    ids = iter([None, None, "r1"])

    def read_runner_id(_runtime: Path) -> str | None:
        calls.append("read_runner_id")
        return next(ids)

    clock = _Clock()
    collaborators = dataclasses.replace(
        _collaborators(calls, clock, _variables(tmp_path)), read_runner_id=read_runner_id
    )

    assert _reset(collaborators, shell) == 0
    assert calls[-4:] == ["read_runner_id", "read_runner_id", "read_runner_id", "is_registered"]
    assert clock.sleeps == 2


@pytest.mark.parametrize(
    ("field", "error", "step"),
    [
        ("reset_hub_store", SchemaDriftError("drift"), "step 1 (stores)"),
        ("mint_origins", FixtureError("mint"), "step 2 (origins)"),
        ("reset_forge", ValueError("forge down"), "step 3 (forge)"),
        ("restart_runner", subprocess.SubprocessError("exit 1"), "step 6 (runner)"),
    ],
)
def test_a_failed_step_exits_four_naming_it(
    tmp_path: Path, shell: Path, field: str, error: Exception, step: str
) -> None:
    calls: list[str] = []
    collaborators = dataclasses.replace(
        _collaborators(calls, _Clock(), _variables(tmp_path)), **{field: _raising(calls, field, error)}
    )

    with pytest.raises(EnvResetFailure) as excinfo:
        _reset(collaborators, shell)

    assert excinfo.value.code == 4
    assert str(excinfo.value).startswith(step)
